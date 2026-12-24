"""Wires the four loops together: observe and listen (from the helper), infer, execute."""

import asyncio

from .commands import Command
from .config import Config
from .execute import ExecuteLoop
from .helper import Helper
from .infer import InferLoop
from .metrics import Trace
from .client import StreamingClient
from .state import Frame, Intent, LatestSlot

CONFIRM_TIMEOUT_S = 15


class Agent:
    def __init__(self, cfg: Config, helper: Helper, client: StreamingClient, trace: Trace) -> None:
        self._helper, self._client, self._trace = helper, client, trace
        self.slot: LatestSlot[Frame] = LatestSlot()
        self.intent = Intent()
        queue: asyncio.Queue = asyncio.Queue()
        self.infer = InferLoop(self.slot, self.intent, client, queue, cfg, trace)
        self.execute = ExecuteLoop(
            queue, self.slot, self.intent, helper, cfg, trace,
            confirm=self._confirm,
            reinfer=self.infer.request_look,
            on_executed=self._executed,
            cancel=self._declined,
        )
        self.infer.on_busy = lambda busy: helper.post("active", on=busy)
        self.infer.on_status = lambda message: self._show("error", message)
        self.execute.on_done = self._done
        self.execute.on_denied = lambda message: self._show("error", message)
        helper.on_message = self._receive
        self._confirming: asyncio.Future | None = None
        self._latency = ""

    async def run(self) -> None:
        await self._client.connect()
        self._helper_ready = asyncio.create_task(self._first_credit())
        loops = [
            asyncio.create_task(c)
            for c in (self._helper.run(), self.infer.run(), self.execute.run())
        ]
        try:
            finished, _ = await asyncio.wait(loops, return_when=asyncio.FIRST_COMPLETED)
            for task in finished:
                task.result()
        finally:
            for task in (*loops, self._helper_ready):
                task.cancel()
            await asyncio.gather(*loops, self._helper_ready, return_exceptions=True)
            await self._client.close()

    async def _first_credit(self) -> None:
        await self._helper.ready()
        self._helper.post("credit")
        self._show("idle", "Hold Control+Option+S and speak")

    # From the Mac

    def _receive(self, m: dict, payload: bytes) -> None:
        match m["type"]:
            case "frame":
                self.slot.put(
                    Frame(m["seq"], m["t_ns"], m["width"], m["height"], m["scale"], payload)
                )
                self._helper.post("credit")
            case "talk_start":
                self._latency = ""
                self._trace.events.clear()  # only this request's timings are needed from here on
                self.infer.on_talk_start()
                self._show("listening", "Listening")
            case "partial" | "final" if not self.infer.busy:
                pass  # recognized before Esc, delivered after it
            case "partial":
                self.intent.update(m["text"], False)
                self._show("listening", m["text"])
            case "talk_end":
                self.infer.on_talk_end()
            case "final":
                self.intent.update(m["text"], True)
                self._show(*(("working", m["text"]) if m["text"] else ("idle", "Heard nothing")))
            case "tap":
                if self._confirming and not self._confirming.done():
                    self._confirming.set_result(True)
            case "esc":
                self._stop()
                self._show("idle", "Stopped")
            case "capture_lost":
                self._stop()
                self.slot.clear()  # never act on a picture that no longer updates
                self._show("error", m["text"])
            case "permissions":
                missing = [k for k, v in m.items() if v is False]
                if missing:
                    self._show("error", "Missing permission: " + ", ".join(missing))
            case "error":
                self._trace.mark("helper_error", message=m["text"])
                self._show("error", m["text"])

    def _stop(self) -> None:
        self.infer.stop()
        self.execute.stop()
        self._helper.post("cancel_speech")

    # To the user

    def _show(self, state: str, text: str) -> None:
        self._helper.post("overlay", state=state, text=text + self._latency)

    async def _confirm(self, cmd: Command) -> bool:
        what = f"click “{cmd.label}”" if cmd.kind == "click" else str(cmd)
        self._show("confirm", f"Tap Control+Option+S to {what}, or Esc to stop")
        self._confirming = asyncio.get_running_loop().create_future()
        version = self.intent.version
        try:
            async with asyncio.timeout(CONFIRM_TIMEOUT_S):
                return await self._confirming
        except TimeoutError:
            return False
        finally:
            if version == self.intent.version:
                self._show("working", self.intent.text)

    def _declined(self) -> None:
        self.infer.stop()
        self._show("idle", "Not confirmed, so nothing was done")

    def _executed(self, cmd: Command) -> None:
        if not self._latency:
            ends = [e["t_ns"] for e in self._trace.events if e["name"] == "talk_end"]
            done = self._trace.events[-1]["t_ns"]
            if ends:
                self._latency = f"  ·  {(done - ends[-1]) / 1e6:.0f} ms"
        self.infer.on_executed(cmd)
        self._show("working", str(cmd))

    def _done(self, text: str) -> None:
        self._show("idle", text or "Done")
