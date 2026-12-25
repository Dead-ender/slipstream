import json
from dataclasses import replace

import httpx2
import pytest

from slipstream.client import make_client
from slipstream.config import Config
from slipstream.gemini import GeminiClient
from slipstream.model import BudgetExceeded, StreamInterrupted

from .conftest import make_frame


def chunk(text="", finish=None, tokens_out=5):
    c = {"content": {"role": "model", "parts": [{"text": text}]}}
    if finish:
        c["finishReason"] = finish
    return {
        "candidates": [c],
        "usageMetadata": {
            "promptTokenCount": 800,
            "candidatesTokenCount": tokens_out,
            "thoughtsTokenCount": 1,
        },
    }


class FakeGemini:
    def __init__(self, *chunks, status=200):
        self.chunks = chunks or (chunk('click 500 500 "Save"\n'), chunk('done "ok"', "STOP", 12))
        self.status, self.requests = status, []

    def __call__(self, request):
        self.requests.append(request)
        if request.method == "GET":
            return httpx2.Response(200, json={})
        if self.status != 200:
            return httpx2.Response(
                self.status, json={"error": {"code": self.status, "message": "quota exceeded"}}
            )
        if "stream" in request.url.path:
            return httpx2.Response(200, text="".join(f"data: {json.dumps(c)}\r\n\r\n" for c in self.chunks))
        text = "".join(c["candidates"][0]["content"]["parts"][0]["text"] for c in self.chunks)
        return httpx2.Response(
            200, json=chunk(text, self.chunks[-1]["candidates"][0].get("finishReason"), 12)
        )

    def body(self, i=-1):
        return json.loads(self.requests[i].content)


@pytest.fixture
def gcfg():
    return Config(api_key="AQ.test-not-a-real-key", model="gemini-3.5-flash-lite")


def client_for(cfg, fake):
    return GeminiClient(cfg, transport=httpx2.MockTransport(fake))


async def collect(stream):
    return "".join([d async for d in stream])


async def test_streams_text_and_sends_screen_then_request(gcfg):
    fake = FakeGemini()
    text = await collect(client_for(gcfg, fake).stream(make_frame(), "click save", ['open "Notes"'], None))
    assert text == 'click 500 500 "Save"\ndone "ok"'
    body = fake.body()
    image, ask = body["contents"][0]["parts"]
    assert image["inlineData"]["mimeType"] == "image/jpeg"
    assert "click save" in ask["text"] and 'open "Notes"' in ask["text"]
    assert "0 to 1000" in body["systemInstruction"]["parts"][0]["text"]
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}


async def test_key_travels_in_a_header_not_the_url(gcfg):
    fake = FakeGemini()
    c = client_for(gcfg, fake)
    await collect(c.stream(make_frame(), "go", [], None))
    [r] = fake.requests
    assert gcfg.api_key not in str(r.url) and r.headers["x-goog-api-key"] == gcfg.api_key
    assert gcfg.api_key not in repr(c)


async def test_whole_and_streamed_requests_are_identical(gcfg):
    fake = FakeGemini()
    c = client_for(gcfg, fake)
    await collect(c.stream(make_frame(), "go", [], None))
    assert await c.complete(make_frame(), "go", []) == 'click 500 500 "Save"\ndone "ok"'
    assert fake.body(0) == fake.body(1)


async def test_usage_and_cost(gcfg):
    c = client_for(gcfg, FakeGemini())
    await collect(c.stream(make_frame(), "go", [], None))
    assert (c.usage.input, c.usage.output) == (800, 13)
    assert c.usage.cost_usd == pytest.approx(800 * 0.30e-6 + 13 * 2.50e-6)
    assert c.usage.reserved_usd == pytest.approx(0)


async def test_abandoned_stream_counts_what_was_reported(gcfg):
    c = client_for(gcfg, FakeGemini())
    s = c.stream(make_frame(), "go", [], None)
    await anext(s)
    await s.aclose()
    assert c.usage.input == 800 and c.usage.reserved_usd == pytest.approx(0)


@pytest.mark.parametrize(
    "fake,why",
    [
        (FakeGemini(status=429), "quota exceeded"),
        (FakeGemini(chunk("click 5")), "early"),
        (FakeGemini(chunk("click 5", "MAX_TOKENS")), "MAX_TOKENS"),
    ],
)
async def test_failures_raise_interrupted(gcfg, fake, why):
    with pytest.raises(StreamInterrupted, match=why):
        await collect(client_for(gcfg, fake).stream(make_frame(), "go", [], None))


async def test_budget_blocks_next_call(gcfg):
    c = client_for(replace(gcfg, budget_usd=0.0001), FakeGemini())
    await collect(c.stream(make_frame(), "go", [], None))
    with pytest.raises(BudgetExceeded):
        await collect(c.stream(make_frame(), "go", [], None))


async def test_wake_opens_the_connection_without_a_billable_request(gcfg):
    fake = FakeGemini()
    await client_for(gcfg, fake).wake()
    assert [r.method for r in fake.requests] == ["GET"]


def test_config_picks_the_key_for_the_provider(tmp_path, monkeypatch):
    for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "SLIPSTREAM_MODEL"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text("GEMINI_API_KEY=g\nOPENAI_API_KEY=o\n")
    assert Config.load(env).api_key == "g"
    assert Config.load(env, model="gpt-6-luna").api_key == "o"


def test_gemini_has_no_screenshot_warm_up_and_normalized_coordinates(gcfg):
    assert gcfg.warm is False and gcfg.normalized
    assert not Config(api_key="x", model="gpt-6-luna").normalized


def test_factory_matches_provider(gcfg):
    assert isinstance(make_client(gcfg), GeminiClient)


async def test_refused_request_costs_nothing(gcfg):
    c = client_for(gcfg, FakeGemini(status=429))
    with pytest.raises(StreamInterrupted):
        await collect(c.stream(make_frame(), "go", [], None))
    with pytest.raises(StreamInterrupted):
        await c.complete(make_frame(), "go", [])
    assert c.usage.reserved_usd == pytest.approx(0)
