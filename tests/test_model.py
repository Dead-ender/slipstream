import asyncio
import logging
from dataclasses import replace

import pytest

from slipstream.model import BudgetExceeded, ModelClient, StreamInterrupted

from .conftest import make_frame
from .fake_openai import FakeOpenAI, images, last_text


async def collect(stream):
    return "".join([d async for d in stream])


@pytest.fixture
async def fake():
    async with FakeOpenAI() as f:
        yield f


@pytest.fixture
async def client(cfg, fake):
    c = ModelClient(cfg, url=fake.url)
    await c.connect()
    yield c
    await c.close()


async def test_warm_sends_generate_false_and_image(client, fake, cfg):
    rid = await client.warm(make_frame())
    [req] = fake.requests
    assert rid == "resp_1"
    assert req["type"] == "response.create"
    assert req["generate"] is False
    assert req["store"] is False
    assert req["model"] == cfg.model
    assert req["reasoning"] == {"effort": "none"}
    assert images(req) == 1


async def test_stream_after_warm_sends_only_text_and_parent(client, fake):
    rid = await client.warm(make_frame())
    text = await collect(client.stream(make_frame(), "click save", [], rid))
    req = fake.requests[-1]
    assert text == 'done "ok"\n'
    assert req["previous_response_id"] == rid
    assert images(req) == 0
    assert "click save" in last_text(req)


async def test_cold_stream_matches_warm_prefix_then_text(client, fake):
    rid = await client.warm(make_frame())
    await collect(client.stream(make_frame(), "click save", [], rid))
    await collect(client.stream(make_frame(), "click save", [], None))
    warm, warmed, cold = fake.requests
    assert cold["input"] == warm["input"] + warmed["input"]


async def test_history_is_included(client, fake):
    await collect(client.stream(make_frame(), "click save", ['open "Notes"'], None))
    assert 'open "Notes"' in last_text(fake.requests[-1])


async def test_abandoned_stream_events_not_delivered(cfg):
    script = lambda p: "A" * 400 if "first" in last_text(p) else "B" * 40
    async with FakeOpenAI(script, tokens_per_s=500) as fake:
        c = ModelClient(cfg, url=fake.url)
        await c.connect()
        a = c.stream(make_frame(), "first", [], None)
        assert set(await anext(a)) == {"A"}
        await a.aclose()
        assert set(await collect(c.stream(make_frame(), "second", [], None))) == {"B"}
        lanes = [r["stream_id"] for r in fake.requests]
        assert lanes[0] != lanes[1]
        await c.close()


async def test_lanes_reused_within_32(client, fake):
    for i in range(100):
        s = client.stream(make_frame(), f"r{i}", [], None)
        await anext(s)
        await s.aclose()
        await asyncio.sleep(0.003)
    assert len({r["stream_id"] for r in fake.requests}) <= 32
    assert fake.overlaps == 0


async def test_parent_not_found_retries_with_full_context(client, fake):
    rid = await client.warm(make_frame())
    fake.forget_parents = True
    assert await collect(client.stream(make_frame(), "go", [], rid)) == 'done "ok"\n'
    assert images(fake.requests[-1]) == 1
    assert not fake.requests[-1].get("previous_response_id")


async def test_drop_mid_stream_reconnects_and_raises_interrupted(client, fake):
    fake.drop_after_deltas = 1
    with pytest.raises(StreamInterrupted):
        await collect(client.stream(make_frame(), "go", [], None))
    assert await collect(client.stream(make_frame(), "go", [], None)) == 'done "ok"\n'
    assert fake.connections == 2


async def test_old_connection_is_replaced_before_the_hour_limit(client, fake):
    client.max_age_s = 0
    await collect(client.stream(make_frame(), "go", [], None))
    assert fake.connections == 2


async def test_truncated_response_raises_interrupted(client, fake):
    fake.incomplete = True
    with pytest.raises(StreamInterrupted):
        await collect(client.stream(make_frame(), "go", [], None))


async def test_budget_blocks_next_call(cfg, fake):
    c = ModelClient(replace(cfg, budget_usd=0.00001), url=fake.url)
    await c.connect()
    await collect(c.stream(make_frame(), "one", [], None))
    with pytest.raises(BudgetExceeded):
        await collect(c.stream(make_frame(), "two", [], None))
    assert len(fake.requests) == 1
    await c.close()


async def test_usage_cost_uses_model_prices(client):
    await collect(client.stream(make_frame(), "one", [], None))
    u = client.usage
    assert (u.input, u.output) == (1000, 20)
    assert u.cost_usd == pytest.approx(1000 * 0.10e-6 + 20 * 0.50e-6)


async def test_abandoned_stream_still_counts_usage(client):
    s = client.stream(make_frame(), "one", [], None)
    await anext(s)
    await s.aclose()
    await asyncio.sleep(0.05)
    assert client.usage.output == 20


async def test_key_absent_from_logs_and_repr(cfg, fake, caplog):
    caplog.set_level(logging.DEBUG)
    c = ModelClient(cfg, url=fake.url)
    await c.connect()
    await collect(c.stream(make_frame(), "go", [], None))
    await c.close()
    assert cfg.api_key not in caplog.text + repr(cfg) + repr(c)
