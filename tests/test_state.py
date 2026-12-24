import asyncio

from slipstream.state import Frame, Intent, LatestSlot


def frame(seq):
    return Frame(seq=seq, t_ns=seq, width=1, height=1, scale=1.0, jpeg=b"")


def test_slot_keeps_only_newest():
    slot = LatestSlot()
    for seq in (1, 2, 3):
        slot.put(frame(seq))
    assert slot.get().seq == 3
    assert slot.dropped == 2


def test_consumed_frame_is_not_counted_as_dropped():
    slot = LatestSlot()
    slot.put(frame(1))
    slot.get()
    slot.put(frame(2))
    assert slot.dropped == 0


async def test_wait_newer_skips_to_the_latest():
    slot = LatestSlot()
    slot.put(frame(1))
    waiter = asyncio.create_task(slot.wait_newer(1))
    await asyncio.sleep(0)
    assert not waiter.done()
    slot.put(frame(2))
    slot.put(frame(3))
    assert (await asyncio.wait_for(waiter, 1)).seq == 3


def test_intent_same_text_keeps_version():
    intent = Intent()
    intent.update("click save", False)
    v = intent.version
    intent.update("click save", False)
    assert intent.version == v
    intent.update("click save", True)
    assert intent.version == v + 1
    assert intent.final


async def test_intent_changed_wakes_waiter():
    intent = Intent()
    waiter = asyncio.create_task(intent.changed(intent.version))
    await asyncio.sleep(0)
    assert not waiter.done()
    intent.update("open mail", False)
    await asyncio.wait_for(waiter, 1)
