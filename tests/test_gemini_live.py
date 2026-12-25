import asyncio
import json
import logging
from dataclasses import replace

import pytest
from websockets.asyncio.server import serve

from slipstream.client import make_client
from slipstream.config import Config
from slipstream.gemini_live import GeminiLiveClient
from slipstream.model import BudgetExceeded, StreamInterrupted

from .conftest import make_frame

_quiet = logging.getLogger("fake_live")
_quiet.setLevel(logging.WARNING)


class FakeLive:
    """Answers numbered requests with a `run` call. A newer request interrupts an older one."""

    def __init__(self, delay=0.005, answer='click 500 500 "Save"\ndone "ok"'):
        self.delay, self.answer = delay, answer
        self.sessions: list[list[dict]] = []
        self.silent = self.shrug = False
        self.number_as = int
        self.drop_on_request = False
        self.refuse: str | None = None

    async def __aenter__(self):
        self._server = await serve(self._handle, "127.0.0.1", 0, logger=_quiet)
        self.url = f"ws://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, ws):
        got = []
        self.sessions.append(got)
        pending = None
        try:
            async for raw in ws:
                m = json.loads(raw)
                got.append(m)
                if "setup" in m:
                    if self.refuse:
                        await ws.close(1011, self.refuse)
                        return
                    await ws.send(json.dumps({"setupComplete": {}}))
                elif m.get("clientContent", {}).get("turnComplete"):
                    if self.drop_on_request:
                        self.drop_on_request = False
                        await ws.close()
                        return
                    if pending and not pending.done():
                        pending.cancel()
                        await ws.send(json.dumps({"serverContent": {"interrupted": True}}))
                        await ws.send(json.dumps({"serverContent": {"turnComplete": True}}))
                    text = m["clientContent"]["turns"][0]["parts"][-1]["text"]
                    number = int(text.split(":")[0].removeprefix("Request "))
                    pending = asyncio.create_task(self._answer(ws, number))
        except Exception:
            pass

    async def _answer(self, ws, number):
        await asyncio.sleep(self.delay)
        if self.silent:
            return
        if self.shrug:
            await ws.send(json.dumps({"serverContent": {"turnComplete": True}}))
            return
        call = {
            "id": f"c{number}",
            "name": "run",
            "args": {"request": self.number_as(number), "commands": self.answer},
        }
        await ws.send(json.dumps({"toolCall": {"functionCalls": [call]}}).encode())
        await ws.send(
            json.dumps(
                {
                    "usageMetadata": {
                        "promptTokenCount": 1500,
                        "responseTokenCount": 30,
                        "responseTokensDetails": [
                            {"modality": "TEXT", "tokenCount": 20},
                            {"modality": "AUDIO", "tokenCount": 10},
                        ],
                    }
                }
            )
        )

    def turns(self, session=-1):
        return [m["clientContent"] for m in self.sessions[session] if "clientContent" in m]


def pictures(turn):
    return sum("inlineData" in p for t in turn["turns"] for p in t["parts"])


@pytest.fixture
def lcfg():
    return Config(api_key="AQ.test-not-a-real-key", model="gemini-4-live")


@pytest.fixture
async def fake():
    async with FakeLive() as f:
        yield f


@pytest.fixture
async def client(lcfg, fake):
    c = GeminiLiveClient(lcfg, url=fake.url)
    await c.connect()
    yield c
    await c.close()


async def collect(stream):
    return "".join([d async for d in stream])


async def test_warm_sends_the_screenshot_without_asking_anything(client, fake):
    assert await client.warm(make_frame())
    await asyncio.sleep(0.02)
    [turn] = fake.turns()
    assert pictures(turn) == 1 and turn["turnComplete"] is False


async def test_request_after_warm_is_text_only(client, fake):
    warmed = await client.warm(make_frame())
    text = await collect(client.stream(make_frame(), "click save", ['open "Notes"'], warmed))
    assert text == 'click 500 500 "Save"\ndone "ok"\n'
    turn = fake.turns()[-1]
    assert pictures(turn) == 0
    said = turn["turns"][0]["parts"][-1]["text"]
    assert "click save" in said and 'open "Notes"' in said


async def test_request_without_warm_carries_its_screenshot(client, fake):
    await collect(client.stream(make_frame(), "click save", [], None))
    [turn] = fake.turns()
    assert pictures(turn) == 1 and turn["turnComplete"] is True


async def test_only_the_newest_request_is_answered(client, fake):
    fake.delay = 0.05
    warmed = await client.warm(make_frame())
    old = asyncio.create_task(collect(client.stream(make_frame(), "click", [], warmed)))
    await asyncio.sleep(0.01)
    old.cancel()
    assert "Save" in await collect(client.stream(make_frame(), "click save", [], warmed))


async def test_calls_are_not_acknowledged(client, fake):
    """An acknowledgement makes the model answer the same request again, and bill for it."""
    await collect(client.stream(make_frame(), "go", [], None))
    await asyncio.sleep(0.02)
    assert not any("toolResponse" in m for m in fake.sessions[-1])


async def test_a_turn_without_a_call_means_nothing_left_to_do(client, fake):
    fake.shrug = True
    assert await collect(client.stream(make_frame(), "go", ['click 1 1 "a"'], None)) == "done\n"


async def test_silence_on_the_first_step_is_not_success(client, fake):
    fake.shrug = True
    with pytest.raises(StreamInterrupted, match="did not answer"):
        await collect(client.stream(make_frame(), "go", [], None))


async def test_images_are_sent_at_medium_resolution(client, fake):
    config = fake.sessions[0][0]["setup"]["generationConfig"]
    assert config["mediaResolution"] == "MEDIA_RESOLUTION_MEDIUM"


async def test_each_utterance_gets_a_clean_session(client, fake):
    await client.wake()
    assert len(fake.sessions) == 1  # the unused one from connect()
    await collect(client.stream(make_frame(), "one", [], None))
    await client.wake()
    await client.warm(make_frame())
    assert len(fake.sessions) == 2


async def test_warm_from_another_session_is_not_trusted(client, fake):
    warmed = await client.warm(make_frame())
    await client.wake()
    await collect(client.stream(make_frame(), "go", [], warmed))
    assert pictures(fake.turns()[-1]) == 1


async def test_later_steps_reuse_the_session(client, fake):
    await collect(client.stream(make_frame(), "go", [], None))
    await collect(client.stream(make_frame(), "go", ['click 1 1 "a"'], None))
    assert len(fake.sessions) == 1


async def test_dropped_session_is_interrupted_then_replaced(client, fake):
    fake.drop_on_request = True
    with pytest.raises(StreamInterrupted):
        await collect(client.stream(make_frame(), "go", [], None))
    assert "Save" in await collect(client.stream(make_frame(), "go", [], None))


async def test_no_answer_times_out(client, fake, monkeypatch):
    monkeypatch.setattr("slipstream.gemini_live.ANSWER_TIMEOUT_S", 0.05)
    fake.silent = True
    with pytest.raises(StreamInterrupted, match="no answer"):
        await collect(client.stream(make_frame(), "go", [], None))


async def test_refused_connection_says_why(lcfg, fake):
    fake.refuse = "You exceeded your current quota"
    with pytest.raises(StreamInterrupted, match="quota"):
        await GeminiLiveClient(lcfg, url=fake.url).connect()


async def test_idle_session_is_replaced_before_the_server_closes_it(client, fake):
    client.max_idle_s = 0
    await client.wake()
    await client.warm(make_frame())
    assert len(fake.sessions) == 2


async def test_without_a_persistent_connection_each_request_opens_its_own(lcfg, fake):
    c = GeminiLiveClient(replace(lcfg, ws=False), url=fake.url)
    await c.connect()
    for _ in range(2):
        await collect(c.stream(make_frame(), "go", [], None))
    assert len(fake.sessions) == 2
    await c.close()


async def test_usage_prices_audio_output_separately(client):
    await collect(client.stream(make_frame(), "go", [], None))
    await asyncio.sleep(0.02)
    u = client.usage
    assert (u.input, u.output) == (1500, 30)
    assert u.cost_usd == pytest.approx(1500 * 1e-6 + 20 * 4.5e-6 + 10 * 12e-6)
    assert u.reserved_usd == pytest.approx(0)


async def test_budget_and_key_safety(lcfg, fake, caplog):
    caplog.set_level(logging.DEBUG)
    c = GeminiLiveClient(replace(lcfg, budget_usd=0.0001), url=fake.url)
    await c.connect()
    await collect(c.stream(make_frame(), "go", [], None))
    await asyncio.sleep(0.02)
    with pytest.raises(BudgetExceeded):
        await collect(c.stream(make_frame(), "go", [], None))
    await c.close()
    assert lcfg.api_key not in caplog.text + repr(c)


def test_live_config(lcfg):
    assert lcfg.warm and lcfg.normalized and not lcfg.stream_exec
    assert not replace(lcfg, ws=False).warm
    assert isinstance(make_client(lcfg), GeminiLiveClient)


async def test_request_number_sent_as_text_is_understood(client, fake, monkeypatch):
    monkeypatch.setattr("slipstream.gemini_live.ANSWER_TIMEOUT_S", 0.2)
    fake.number_as = str
    assert "Save" in await collect(client.stream(make_frame(), "go", [], None))
