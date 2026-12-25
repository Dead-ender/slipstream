import asyncio
from dataclasses import replace

import numpy as np
import pytest

from slipstream.infer import InferLoop
from slipstream.metrics import Trace
from slipstream.model import ModelClient
from slipstream.state import Intent, LatestSlot

from .conftest import make_frame
from .fake_openai import FakeOpenAI, images, last_text


def distinct(seq):
    """Frames that visibly differ from their neighbors."""
    return make_frame(seq, np.full((40, 64), 40 + (seq * 60) % 200, np.uint8))


class Rig:
    """The inference loop with a scripted model, and an executor that just takes notes."""

    def __init__(self, cfg, fake):
        self.fake, self.cfg = fake, cfg
        self.slot, self.intent, self.out = LatestSlot(), Intent(), asyncio.Queue()
        self.client = ModelClient(cfg, url=fake.url)
        self.trace = Trace()
        self.statuses = []
        self.loop = InferLoop(self.slot, self.intent, self.client, self.out, cfg, self.trace)
        self.loop.on_status = self.statuses.append
        self.ran, self.early = [], []

    async def __aenter__(self):
        self.slot.put(make_frame(1))
        await self.client.connect()
        self._tasks = [asyncio.create_task(self.loop.run()), asyncio.create_task(self._drain())]
        return self

    async def __aexit__(self, *exc):
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.client.close()

    async def _drain(self):
        while True:
            p = await self.out.get()
            if p.speculative:
                self.early.append(p.cmd)
            elif p.version == self.intent.version:
                self.ran.append(p.cmd)
                self.loop.on_executed(p.cmd)
            self.out.task_done()

    def names(self):
        return [t["name"] for t in self.trace.events]

    @property
    def clicked(self):
        return [c.label for c in self.ran if c.kind == "click"]

    async def say(self, *partials, gap=0.02, hold=0.0, final=None):
        self.loop.on_talk_start()
        for p in partials:
            await asyncio.sleep(gap)
            self.intent.update(p, False)
        await asyncio.sleep(hold)
        self.loop.on_talk_end()
        self.intent.update(partials[-1] if final is None else final, True)

    async def until(self, predicate, timeout=2):
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(0.002)


def click_what_was_asked(payload):
    return f'click 5 5 "{last_text(payload).splitlines()[0].split()[-1]}"\ndone "ok"\n'


@pytest.fixture
async def fake():
    async with FakeOpenAI(click_what_was_asked) as f:
        yield f


@pytest.fixture
async def rig(cfg, fake):
    async with Rig(cfg, fake) as r:
        yield r


async def test_speech_becomes_commands(rig):
    await rig.say("click save")
    await rig.until(lambda: len(rig.ran) == 2)
    assert rig.clicked == ["save"]
    assert rig.ran[-1].kind == "done"


async def test_warms_on_talk_start(rig, fake):
    rig.loop.on_talk_start()
    await rig.until(lambda: fake.warms)
    rig.intent.update("click save", True)
    await rig.until(lambda: rig.clicked)
    assert images(fake.generations[0]) == 0


async def test_rewarm_limited_to_every_500ms(rig, fake):
    rig.loop.on_talk_start()
    for seq in range(2, 72):
        rig.slot.put(distinct(seq))
        await asyncio.sleep(0.01)
    assert len(fake.warms) == 2


async def test_no_rewarm_when_screen_looks_the_same(rig, fake):
    rig.loop.on_talk_start()
    for seq in range(2, 62):
        rig.slot.put(make_frame(seq))
        await asyncio.sleep(0.01)
    assert len(fake.warms) == 1


async def test_screen_changed_since_warm_sends_the_new_screenshot(rig, fake):
    rig.loop.on_talk_start()
    await rig.until(lambda: fake.warms)
    rig.slot.put(distinct(2))
    rig.intent.update("click save", True)
    await rig.until(lambda: rig.clicked)
    assert images(fake.generations[0]) == 1


async def test_no_calls_when_idle_with_changing_frames(rig, fake):
    for seq in range(2, 102):
        rig.slot.put(distinct(seq))
        await asyncio.sleep(0.002)
    assert fake.requests == []


async def test_empty_speech_makes_no_generation(rig, fake):
    rig.loop.on_talk_start()
    await asyncio.sleep(0.05)
    rig.loop.on_talk_end()
    rig.intent.update("", True)
    await asyncio.sleep(0.1)
    assert fake.generations == []
    assert rig.ran == []


async def test_speculation_hit_releases_without_second_call(rig, fake):
    await rig.say("please click save", hold=0.4, final="Please click save.")
    await rig.until(lambda: rig.clicked)
    assert len(fake.generations) == 1
    assert "speculation_hit" in rig.names()


async def test_nothing_runs_before_speech_ends(rig, fake):
    rig.loop.on_talk_start()
    rig.intent.update("please click save", False)
    await rig.until(lambda: fake.generations)
    await asyncio.sleep(0.1)
    assert rig.ran == []


async def test_speculation_miss_discards_held_commands(rig, fake):
    await rig.say("please click save", hold=0.4, final="please click save as")
    await rig.until(lambda: rig.clicked)
    await asyncio.sleep(0.05)
    assert rig.clicked == ["as"]
    assert "speculation_miss" in rig.names()


async def test_correction_mid_sentence_runs_only_new_command(rig):
    await rig.say("please click save", hold=0.35)
    # New speech arrives before the first request has been acted on.
    await rig.say("no wait click cancel")
    await rig.until(lambda: rig.clicked)
    await asyncio.sleep(0.05)
    assert rig.clicked[-1] == "cancel"


async def test_new_speech_abandons_running_request(cfg):
    async with FakeOpenAI(click_what_was_asked, ttft_ms=150) as fake, Rig(cfg, fake) as rig:
        await rig.say("click save")
        await rig.until(lambda: fake.generations)
        await rig.say("click cancel")
        await rig.until(lambda: rig.clicked)
        await asyncio.sleep(0.2)
        assert rig.clicked == ["cancel"]


async def test_look_waits_for_settled_screen_then_infers(cfg):
    script = lambda p: (
        'click 5 5 "item"\ndone "ok"\n' if "Already done" in last_text(p) else 'click 5 5 "menu"\nlook\n'
    )
    async with FakeOpenAI(script) as fake, Rig(cfg, fake) as rig:
        await rig.say("open the menu item")
        await rig.until(lambda: rig.clicked == ["menu"])
        for seq in range(2, 7):  # menu animating
            rig.slot.put(distinct(seq))
            await asyncio.sleep(0.03)
            assert len(fake.generations) == 1
        await rig.until(lambda: rig.clicked == ["menu", "item"])
        assert images(fake.generations[1]) == 1
        assert 'click 5 5 "menu"' in last_text(fake.generations[1])


async def test_animated_screen_does_not_block_look_forever(cfg):
    script = lambda p: 'done "ok"\n' if "Already done" in last_text(p) else 'click 5 5 "menu"\nlook\n'
    async with FakeOpenAI(script) as fake, Rig(cfg, fake) as rig:
        await rig.say("open menu")
        for seq in range(2, 90):
            rig.slot.put(distinct(seq))
            await asyncio.sleep(0.01)
        assert len(fake.generations) == 2


async def test_look_steps_are_capped(cfg, monkeypatch):
    monkeypatch.setattr("slipstream.infer.SETTLE_QUIET_S", 0.001)
    async with FakeOpenAI("look\n") as fake, Rig(cfg, fake) as rig:
        await rig.say("go on")
        await rig.until(lambda: rig.statuses)
        assert len(fake.generations) == 13


async def test_request_look_reinfers_after_target_lost(rig, fake):
    await rig.say("click save")
    await rig.until(lambda: fake.generations)
    rig.loop.request_look()
    await rig.until(lambda: len(fake.generations) == 2)


async def test_dropped_connection_continues_without_repeating(cfg):
    async with FakeOpenAI('click 5 5 "a"\nclick 6 6 "b"\ndone "ok"\n', tokens_per_s=100) as fake:
        async with Rig(cfg, fake) as rig:
            fake.drop_after_deltas = 6
            await rig.say("click a then b")
            await rig.until(lambda: len(fake.generations) == 2)
            assert 'click 5 5 "a"' in last_text(fake.generations[1])


async def test_repeated_failures_stop_and_tell_the_user(cfg):
    async with FakeOpenAI("gibberish\n") as fake, Rig(cfg, fake) as rig:
        await rig.say("click save")
        await rig.until(lambda: rig.statuses)
        await asyncio.sleep(0.2)
        assert len(fake.generations) == 2


async def test_budget_reached_is_reported_and_loop_survives(cfg, fake):
    async with Rig(replace(cfg, budget_usd=0.0), fake) as rig:
        await rig.say("click save")
        await rig.until(lambda: rig.statuses)
        assert "budget" in rig.statuses[0]
        rig.statuses.clear()
        await rig.say("click save")
        await rig.until(lambda: rig.statuses)


async def test_stop_prevents_further_commands(cfg):
    async with FakeOpenAI(click_what_was_asked, ttft_ms=80) as fake, Rig(cfg, fake) as rig:
        await rig.say("click save")
        await rig.until(lambda: fake.generations)
        rig.loop.stop()
        await asyncio.sleep(0.2)
        assert rig.ran == []


async def test_flags_off_disable_each_technique(cfg):
    off = replace(cfg, warm=False, speculate=False, stream_exec=False)
    script = 'click 5 5 "a"\n' + 'type "' + "x" * 100 + '"\ndone "ok"\n'
    async with FakeOpenAI(script, tokens_per_s=100) as fake, Rig(off, fake) as rig:
        await rig.say("please click save", hold=0.35)
        assert fake.requests == []  # no warm-up, no speculation
        await rig.until(lambda: rig.ran, timeout=3)
        await asyncio.sleep(0)
        assert len(rig.ran) == 3  # all at once, after the response ended


async def test_stream_exec_runs_first_command_before_response_ends(cfg):
    script = 'click 5 5 "a"\n' + 'type "' + "x" * 100 + '"\ndone "ok"\n'
    async with FakeOpenAI(script, tokens_per_s=100) as fake, Rig(cfg, fake) as rig:
        await rig.say("click a")
        await rig.until(lambda: rig.ran)
        assert len(rig.ran) == 1


async def test_look_acts_at_once_without_waiting_for_the_response_to_end(cfg):
    chatter = "look\n" + "x" * 400  # 100 deltas at 100/s: a full second
    script = lambda p: 'done "ok"\n' if fake.generations[1:] else chatter
    async with FakeOpenAI(script, tokens_per_s=100) as fake, Rig(cfg, fake) as rig:
        await rig.say("go on")
        await rig.until(lambda: len(fake.generations) == 2, timeout=0.7)


async def test_guessing_starts_as_soon_as_a_word_arrives(cfg):
    async with FakeOpenAI(click_what_was_asked) as fake, Rig(cfg, fake) as rig:
        rig.loop.on_talk_start()
        rig.intent.update("please click save", False)
        await rig.until(lambda: fake.generations, timeout=0.2)
        assert rig.ran == []


async def test_normalized_coordinates_become_pixels_and_go_back_in_history(cfg):
    script = lambda p: 'done "ok"\n' if "Already done" in last_text(p) else 'click 500 250 "menu"\nlook\n'
    gemini = replace(cfg, normalized=True)
    async with FakeOpenAI(script) as fake, Rig(gemini, fake) as rig:
        await rig.say("open menu")
        await rig.until(lambda: len(rig.ran) == 2)
        assert (rig.ran[0].x, rig.ran[0].y) == (32, 10)  # the frame is 64x40
        assert 'click 500 250 "menu"' in last_text(fake.generations[1])


async def test_talk_start_wakes_the_connection(rig):
    woken = []

    async def wake():
        woken.append(1)

    rig.client.wake = wake
    rig.loop.on_talk_start()
    await rig.until(lambda: woken)


async def test_guessing_can_wait_for_a_pause(cfg):
    async with FakeOpenAI(click_what_was_asked) as fake, Rig(replace(cfg, guess_after_s=0.2), fake) as rig:
        rig.loop.on_talk_start()
        rig.intent.update("please click save", False)
        await asyncio.sleep(0.1)
        assert fake.generations == []
        await rig.until(lambda: fake.generations)


async def test_plan_without_done_or_look_is_checked_with_another_look(cfg):
    script = lambda p: 'done "ok"\n' if "Already done" in last_text(p) else 'click 5 5 "menu"\n'
    async with FakeOpenAI(script) as fake, Rig(cfg, fake) as rig:
        await rig.say("click menu")
        await rig.until(lambda: [c.kind for c in rig.ran] == ["click", "done"])
        assert len(fake.generations) == 2


async def test_done_is_reported_once(rig):
    await rig.say("click save")
    await rig.until(lambda: rig.ran and rig.ran[-1].kind == "done")
    await asyncio.sleep(0.05)
    assert [c.kind for c in rig.ran].count("done") == 1


async def test_good_commands_before_a_bad_line_run_even_when_not_streaming(cfg):
    script = lambda p: 'done "ok"\n' if "Already done" in last_text(p) else 'click 5 5 "a"\nexplode\n'
    async with FakeOpenAI(script) as fake, Rig(replace(cfg, stream_exec=False), fake) as rig:
        await rig.say("click a")
        await rig.until(lambda: [c.kind for c in rig.ran] == ["click", "done"])
        assert len(fake.generations) == 2


async def test_changed_number_is_not_a_match(cfg):
    async with (
        FakeOpenAI(lambda p: f'type "{last_text(p).splitlines()[0].split()[-1]}"\ndone\n') as fake,
        Rig(cfg, fake) as rig,
    ):
        await rig.say("set amount to 15", hold=0.1, final="set amount to 1.5")
        await rig.until(lambda: any(c.kind == "type" for c in rig.ran))
        assert [c.text for c in rig.ran if c.kind == "type"] == ["1.5"]


async def test_dictated_text_needs_an_exact_match(cfg):
    async with (
        FakeOpenAI(lambda p: f'type "{last_text(p).splitlines()[0].split()[-1]}"\ndone\n') as fake,
        Rig(cfg, fake) as rig,
    ):
        await rig.say("please type hello", hold=0.1, final="please type Hello!")
        await rig.until(lambda: any(c.kind == "type" for c in rig.ran))
        assert [c.text for c in rig.ran if c.kind == "type"] == ["Hello!"]


async def test_no_screen_is_reported_instead_of_hanging(cfg, fake, monkeypatch):
    monkeypatch.setattr("slipstream.infer.FIRST_FRAME_S", 0.05)
    async with Rig(cfg, fake) as rig:
        rig.slot.clear()
        await rig.say("click save")
        await rig.until(lambda: rig.statuses)
        assert "screen" in rig.statuses[0].lower() and fake.generations == []


async def test_busy_only_while_a_request_is_alive(rig):
    seen = []
    rig.loop.on_busy = seen.append
    await rig.say("click save")
    assert rig.loop.busy
    await rig.until(lambda: not rig.loop.busy)
    await rig.say("click save")
    rig.loop.stop()
    assert not rig.loop.busy
    assert seen == [True, False, True, False]
