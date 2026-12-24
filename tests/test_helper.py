import asyncio
import json
import struct

import pytest

from slipstream.agent import Agent
from slipstream.commands import Command
from slipstream.execute import CommandFailed, ControlDenied
from slipstream.helper import Helper, HelperGone
from slipstream.metrics import Trace
from slipstream.model import ModelClient

from .conftest import make_frame
from .fake_openai import FakeOpenAI


def pack(kind, payload=b"", **fields):
    header = json.dumps({"type": kind, "size": len(payload), **fields}).encode()
    return struct.pack(">I", len(header)) + header + payload


def pack_frame(seq, img=None):
    f = make_frame(seq, img)
    return pack("frame", f.jpeg, seq=seq, t_ns=f.t_ns, width=f.width, height=f.height, scale=1.0)


class FakeMac:
    """The Swift helper's side of the socket."""

    def __init__(self, path, reject=False):
        self.path, self.reject, self.received = path, reject, []
        self.deny = False

    async def __aenter__(self):
        self.reader, self.writer = await asyncio.open_unix_connection(self.path)
        self._task = asyncio.create_task(self._read())
        return self

    async def __aexit__(self, *exc):
        self._task.cancel()
        self.writer.close()

    async def _read(self):
        while True:
            [n] = struct.unpack(">I", await self.reader.readexactly(4))
            msg = json.loads(await self.reader.readexactly(n))
            self.received.append(msg)
            if msg["type"] == "input":
                error = "unknown key" if self.reject else None
                self.writer.write(pack("ack", id=msg["id"], error=error, denied=self.deny))

    def send(self, data):
        self.writer.write(data)

    def of(self, kind):
        return [m for m in self.received if m["type"] == kind]


async def until(predicate, timeout=2):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.002)


@pytest.fixture
async def helper():
    h = Helper()
    await h.listen()
    yield h
    await h.close()


async def test_message_split_across_reads(helper):
    got = []
    helper.on_message = lambda m, payload: got.append((m["type"], payload))
    async with FakeMac(helper.path) as mac:
        reading = asyncio.create_task(helper.run())
        data = pack("partial", text="héllo") + pack("frame", b"abc", seq=1)
        for i in range(len(data)):
            mac.send(data[i : i + 1])
            await asyncio.sleep(0)
        await until(lambda: len(got) == 2)
        assert got == [("partial", b""), ("frame", b"abc")]
        reading.cancel()


async def test_send_waits_for_the_mac_to_acknowledge(helper):
    async with FakeMac(helper.path) as mac:
        reading = asyncio.create_task(helper.run())
        await helper.send(Command("click", x=1, y=2), 10.5, 20.0)
        [msg] = mac.of("input")
        assert (msg["kind"], msg["x"], msg["y"]) == ("click", 10.5, 20.0)
        reading.cancel()


async def test_rejected_command_raises(helper):
    async with FakeMac(helper.path, reject=True):
        reading = asyncio.create_task(helper.run())
        with pytest.raises(CommandFailed, match="unknown key"):
            await helper.send(Command("key", text="hyper+q"), 0, 0)
        reading.cancel()


async def test_denied_app_is_reported_as_such(helper):
    async with FakeMac(helper.path, reject=True) as mac:
        mac.deny = True
        reading = asyncio.create_task(helper.run())
        with pytest.raises(ControlDenied):
            await helper.send(Command("click", x=1, y=2), 0, 0)
        reading.cancel()


async def test_socket_is_private_to_the_user(helper):
    import os
    import stat

    assert stat.S_IMODE(os.stat(os.path.dirname(helper.path)).st_mode) == 0o700


class Live:
    def __init__(self, cfg, helper, fake):
        self.trace = Trace()
        self.agent = Agent(cfg, helper, ModelClient(cfg, url=fake.url), self.trace)
        self.task = asyncio.create_task(self.agent.run())


@pytest.fixture
async def live(cfg, helper):
    async with FakeOpenAI('click 5 5 "Save"\ndone "Saved"\n') as fake, FakeMac(helper.path) as mac:
        rig = Live(cfg, helper, fake)
        rig.mac, rig.fake = mac, fake
        yield rig
        rig.task.cancel()
        await asyncio.gather(rig.task, return_exceptions=True)


async def speak(mac, *partials):
    mac.send(pack("talk_start"))
    for p in partials:
        mac.send(pack("partial", text=p))
        await asyncio.sleep(0.01)
    mac.send(pack("talk_end"))
    mac.send(pack("final", text=partials[-1]))


async def test_four_loops_end_to_end(live):
    live.mac.send(pack_frame(1))
    await speak(live.mac, "click", "click save")
    await until(lambda: live.mac.of("input"))
    [msg] = live.mac.of("input")
    assert (msg["kind"], msg["x"], msg["y"]) == ("click", 5.0, 5.0)
    await until(lambda: any("Saved" in m["text"] for m in live.mac.of("overlay")))


async def test_overlay_reports_speech_end_to_first_action(live):
    live.mac.send(pack_frame(1))
    await speak(live.mac, "click save")
    await until(lambda: any(" ms" in m["text"] for m in live.mac.of("overlay")))


async def test_one_credit_per_consumed_frame(live):
    await until(lambda: len(live.mac.of("credit")) == 1)  # permission to send the first
    for seq in range(1, 6):
        live.mac.send(pack_frame(seq))
    await until(lambda: len(live.mac.of("credit")) == 6)
    await asyncio.sleep(0.05)
    assert len(live.mac.of("credit")) == 6


async def test_esc_stops_everything(live):
    live.fake.ttft = 0.1
    live.mac.send(pack_frame(1))
    await speak(live.mac, "click save")
    await until(lambda: live.fake.generations)
    live.mac.send(pack("esc"))
    await asyncio.sleep(0.25)
    assert live.mac.of("input") == []


async def test_tap_confirms_a_risky_click(live):
    live.fake.script = lambda p: 'click 5 5 "Send"\ndone "Sent"\n'
    live.mac.send(pack_frame(1))
    await speak(live.mac, "click send")
    await until(lambda: any(m["state"] == "confirm" for m in live.mac.of("overlay")))
    await asyncio.sleep(0.05)
    assert live.mac.of("input") == []
    live.mac.send(pack("tap"))
    await until(lambda: live.mac.of("input"))


async def test_helper_exit_stops_agent(live):
    await until(lambda: live.mac.of("credit"))
    live.mac.writer.close()
    with pytest.raises(HelperGone):
        await asyncio.wait_for(live.task, 2)


def shown(mac):
    return [(m["state"], m["text"]) for m in mac.of("overlay")]


async def test_esc_during_confirmation_leaves_it_stopped(live):
    live.fake.script = lambda p: 'click 5 5 "Send"\ndone "Sent"\n'
    live.mac.send(pack_frame(1))
    await speak(live.mac, "click send")
    await until(lambda: any(s == "confirm" for s, _ in shown(live.mac)))
    live.mac.send(pack("esc"))
    await until(lambda: shown(live.mac)[-1][1] == "Stopped")
    await asyncio.sleep(0.05)
    assert shown(live.mac)[-1] == ("idle", "Stopped")
    assert live.mac.of("active")[-1]["on"] is False


async def test_esc_while_talking_ignores_the_late_transcript(live):
    live.mac.send(pack_frame(1))
    live.mac.send(pack("talk_start"))
    live.mac.send(pack("partial", text="click"))
    live.mac.send(pack("esc"))
    live.mac.send(pack("final", text="click save"))
    await asyncio.sleep(0.1)
    assert shown(live.mac)[-1] == ("idle", "Stopped")
    assert live.mac.of("cancel_speech") and live.mac.of("input") == []


async def test_losing_the_screen_cancels_the_request(live):
    live.fake.ttft = 0.1
    live.mac.send(pack_frame(1))
    await speak(live.mac, "click save")
    await until(lambda: live.fake.generations)
    live.mac.send(pack("capture_lost", text="Screen capture stopped"))
    await asyncio.sleep(0.25)
    assert live.mac.of("input") == [] and live.agent.slot.get() is None
    assert shown(live.mac)[-1][0] == "error"


async def test_missing_permissions_are_named(live):
    live.mac.send(pack("permissions", **{"Screen Recording": False, "Microphone": True}))
    await until(lambda: any("Screen Recording" in t for s, t in shown(live.mac) if s == "error"))


async def test_helper_quitting_mid_command_is_reported_as_such(helper):
    async with FakeMac(helper.path) as mac:
        mac._task.cancel()  # the Mac never acknowledges
        reading = asyncio.create_task(helper.run())
        sending = asyncio.create_task(helper.send(Command("key", text="tab"), 0, 0))
        await asyncio.sleep(0.02)
        mac.writer.close()
        with pytest.raises(HelperGone):
            await asyncio.wait_for(sending, 1)
        await asyncio.gather(reading, return_exceptions=True)


async def test_silence_is_explained(live):
    live.mac.send(pack_frame(1))
    live.mac.send(pack("talk_start"))
    live.mac.send(pack("talk_end"))
    live.mac.send(pack("final", text=""))
    await until(lambda: ("idle", "Heard nothing") in shown(live.mac))


async def test_trace_does_not_grow_forever(live):
    live.mac.send(pack_frame(1))
    for _ in range(3):
        await speak(live.mac, "click save")
        await until(lambda: not live.agent.infer.busy)
    assert [e["name"] for e in live.trace.events].count("talk_start") == 1
