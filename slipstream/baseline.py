"""The traditional loop: screenshot, request, wait for the whole response, act, repeat."""

from .commands import Command, LineParser, to_pixels
from .execute import Driver
from .infer import MAX_LOOKS, settle
from .metrics import Trace
from .client import WholeResponseClient
from .state import Frame, LatestSlot


def parse_response(text: str) -> list[Command]:
    parser = LineParser()
    return parser.feed(text) + parser.close()


async def run_baseline(
    client: WholeResponseClient,
    slot: LatestSlot[Frame],
    request: str,
    driver: Driver,
    trace: Trace,
    batched: bool,
    normalized: bool = False,
) -> None:
    """batched=False runs one command per screenshot; True runs the whole response."""
    history: list[str] = []
    for _ in range(MAX_LOOKS + 1):
        frame = slot.get() or await slot.wait_newer(-1)
        trace.mark("infer_start", warm=False, speculative=False)
        commands = parse_response(await client.complete(frame, request, history))
        trace.mark("infer_end", cost_usd=client.usage.cost_usd)
        for cmd in commands if batched else commands[:1]:
            if cmd.kind == "done":
                trace.mark("done", text=cmd.text)
                return
            if cmd.kind == "look":
                break
            as_written = str(cmd)
            if normalized:
                cmd = to_pixels(cmd, frame.width, frame.height)
            await driver.send(cmd, cmd.x / frame.scale, cmd.y / frame.scale)
            trace.mark("executed", kind=cmd.kind, label=cmd.label, x=cmd.x, y=cmd.y)
            history.append(as_written)
        else:
            if batched:  # everything ran and nothing asked for another look
                trace.mark("done", text="")
                return
        await settle(slot)
    trace.mark("status", message="stopped: too many steps")
