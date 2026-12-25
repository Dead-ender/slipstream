import asyncio
import time
from dataclasses import replace

import cv2
import numpy as np
import pytest

from slipstream.commands import Command
from slipstream.execute import CommandFailed, ControlDenied, ExecuteLoop
from slipstream.infer import Planned
from slipstream.metrics import Trace
from slipstream.state import Intent, LatestSlot

from .conftest import make_frame


def screen(seq, *buttons, scale=1.0):
    img = np.full((400, 600), 245, np.uint8)
    for x, y, text in buttons:
        cv2.rectangle(img, (x - 50, y - 15), (x + 50, y + 15), 90, -1)
        cv2.putText(img, text, (x - 30, y + 6), cv2.FONT_HERSHEY_SIMPLEX, 0.6, 255, 2)
    return make_frame(seq, img, scale)


class Driver:
    def __init__(self):
        self.sent = []
        self.times = []
        self.delay = 0

    async def send(self, cmd, x_pt, y_pt):
        await asyncio.sleep(self.delay)
        self.sent.append((cmd, x_pt, y_pt))
        self.times.append(time.monotonic())

    @property
    def typed(self):
        return "".join(c.text for c, *_ in self.sent if c.kind == "type")


class Rig:
    def __init__(self, cfg):
        self.queue, self.slot, self.intent = asyncio.Queue(), LatestSlot(), Intent()
        self.driver, self.trace = Driver(), Trace()
        self.asked, self.reinfers, self.cancels, self.executed = [], 0, 0, []
        self.answer: bool | None = True  # None: the user never answers
        self.ex = ExecuteLoop(
            self.queue,
            self.slot,
            self.intent,
            self.driver,
            cfg,
            self.trace,
            confirm=self.confirm,
            reinfer=self.reinfer,
            on_executed=self.executed.append,
            cancel=self.cancel,
        )
        self.intent.update("do it", True)
        self.seen = screen(1, (200, 200, "Save"))
        self.slot.put(self.seen)

    async def confirm(self, cmd):
        self.asked.append(cmd)
        if self.answer is None:
            await asyncio.Event().wait()
        return self.answer

    def reinfer(self):
        self.reinfers += 1

    def cancel(self):
        self.cancels += 1

    def plan(self, *cmds, age_s=0.0, version=None):
        for cmd in cmds:
            self.queue.put_nowait(
                Planned(
                    cmd,
                    self.seen,
                    self.intent.version if version is None else version,
                    False,
                    time.monotonic_ns() - int(age_s * 1e9),
                )
            )

    async def drain(self):
        await asyncio.wait_for(self.queue.join(), 3)

    @property
    def kinds(self):
        return [c.kind for c, *_ in self.driver.sent]


@pytest.fixture
async def rig(cfg):
    r = Rig(cfg)
    task = asyncio.create_task(r.ex.run())
    yield r
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


CLICK = Command("click", x=200, y=200, label="Save")


async def test_runs_in_order_and_reports_execution(rig):
    rig.plan(CLICK, Command("type", text="hi"), Command("key", text="tab"))
    await rig.drain()
    assert rig.kinds == ["click", "type", "key"]
    assert [c.kind for c in rig.executed] == ["click", "type", "key"]


async def test_old_intent_version_dropped(rig):
    rig.plan(CLICK, version=rig.intent.version - 1)
    await rig.drain()
    assert rig.driver.sent == [] and rig.reinfers == 0


async def test_command_older_than_5s_dropped(rig):
    rig.plan(CLICK, age_s=6)
    await rig.drain()
    assert rig.driver.sent == [] and rig.reinfers == 1


async def test_waiting_behind_a_slow_command_is_not_staleness(rig, monkeypatch):
    monkeypatch.setattr("slipstream.execute.MAX_AGE_S", 0.1)
    rig.driver.delay = 0.15
    rig.plan(Command("key", text="a"), Command("key", text="b"))
    await rig.drain()
    assert len(rig.driver.sent) == 2


async def test_moved_target_clicked_at_new_point(rig):
    rig.slot.put(screen(2, (200, 280, "Save")))
    rig.plan(CLICK)
    await rig.drain()
    [(_, x, y)] = rig.driver.sent
    assert abs(x - 200) <= 2 and abs(y - 280) <= 2


async def test_lost_target_calls_reinfer_and_flushes_queue(rig):
    rig.slot.put(screen(2))
    rig.plan(CLICK, Command("type", text="hi"))
    await rig.drain()
    assert rig.driver.sent == [] and rig.reinfers == 1 and rig.executed == []


async def test_validation_can_be_switched_off(cfg):
    rig = Rig(replace(cfg, validate=False))
    task = asyncio.create_task(rig.ex.run())
    rig.slot.put(screen(2))
    rig.plan(CLICK)
    await rig.drain()
    task.cancel()
    assert rig.kinds == ["click"]


async def test_second_click_waits_for_the_first_ones_effect(rig):
    rig.plan(CLICK, CLICK)
    while not rig.driver.sent:
        await asyncio.sleep(0.001)
    await asyncio.sleep(0.03)  # the screen updates a moment after the click
    rig.slot.put(screen(2))
    await rig.drain()
    assert len(rig.driver.sent) == 1 and rig.reinfers == 1


async def test_risky_waits_for_confirm(rig):
    send = Command("click", x=200, y=200, label="Send")
    rig.plan(send)
    await rig.drain()
    assert rig.asked == [send] and rig.kinds == ["click"]


async def test_declined_not_run(rig):
    rig.answer = False
    rig.plan(Command("click", x=200, y=200, label="Send"), Command("key", text="tab"))
    await rig.drain()
    assert rig.driver.sent == [] and rig.cancels == 1


async def test_new_speech_ends_a_pending_confirmation(rig):
    rig.answer = None
    rig.plan(Command("click", x=200, y=200, label="Send"))
    while not rig.asked:
        await asyncio.sleep(0.001)
    rig.intent.update("never mind", False)
    await rig.drain()
    assert rig.driver.sent == []


async def test_target_rechecked_after_confirmation(rig):
    async def slow_yes(cmd):
        rig.slot.put(screen(2))
        return True

    rig.ex.confirm = slow_yes
    rig.plan(Command("click", x=200, y=200, label="Send"))
    await rig.drain()
    assert rig.driver.sent == [] and rig.reinfers == 1


async def test_frame_pixels_convert_to_points(rig):
    rig.seen = screen(1, (200, 200, "Save"), scale=0.8)
    rig.slot.put(rig.seen)
    rig.plan(CLICK)
    await rig.drain()
    [(_, x, y)] = rig.driver.sent
    assert (x, y) == (250.0, 250.0)


async def test_point_outside_screen_is_never_sent(rig):
    rig.plan(Command("scroll", x=9000, y=10, dy=-5))
    await rig.drain()
    assert rig.driver.sent == [] and rig.reinfers == 1


async def test_long_text_arrives_whole(rig):
    text = "नमस्ते, this is a longer sentence."
    rig.plan(Command("type", text=text))
    await rig.drain()
    assert rig.driver.typed == text


@pytest.mark.parametrize("how", ["stop", "speech"])
async def test_stop_during_long_type_halts_remaining_text(rig, how):
    rig.driver.delay = 0.01
    rig.plan(Command("type", text="x" * 400), Command("key", text="return"))
    while len(rig.driver.sent) < 3:
        await asyncio.sleep(0.001)
    rig.ex.stop() if how == "stop" else rig.intent.update("no wait", False)
    await rig.drain()
    assert len(rig.driver.typed) <= 40 and "key" not in rig.kinds


async def test_works_again_after_stop(rig):
    rig.ex.stop()
    rig.plan(CLICK)
    await rig.drain()
    assert rig.kinds == ["click"]


async def test_done_reaches_the_user_not_the_mac(rig):
    said = []
    rig.ex.on_done = said.append
    rig.plan(Command("done", text="Saved it"))
    await rig.drain()
    assert said == ["Saved it"] and rig.driver.sent == []


async def test_command_the_mac_rejects_leads_to_another_look(rig):
    async def refuse(cmd, x, y):
        raise CommandFailed("unknown key")

    rig.driver.send = refuse
    rig.plan(Command("key", text="hyper+q"), Command("key", text="tab"))
    await rig.drain()
    assert rig.reinfers == 1 and rig.executed == []


async def test_app_we_may_not_control_ends_the_request(rig):
    async def refuse(cmd, x, y):
        raise ControlDenied("Slipstream may not control Mail")

    told = []
    rig.ex.on_denied = told.append
    rig.driver.send = refuse
    rig.plan(CLICK, Command("key", text="tab"))
    await rig.drain()
    assert told == ["Slipstream may not control Mail"]
    assert rig.reinfers == 0 and rig.cancels == 1 and rig.executed == []
