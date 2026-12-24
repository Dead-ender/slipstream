"""Runs planned commands, after checking that each one still makes sense."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Protocol

from .commands import POINTED, Command, is_risky
from .config import Config
from .infer import Planned
from .metrics import Trace
from .state import Frame, Intent, LatestSlot
from .validate import check_target

MAX_AGE_S = 5.0
TYPE_CHUNK = 8  # characters sent between checks that the user has not interrupted
ACTION_SETTLE_S = 0.06  # about two captured frames


class CommandFailed(RuntimeError):
    """The Mac could not perform a command, for example an unknown key name."""


class ControlDenied(CommandFailed):
    """macOS does not let us control that app. Looking again would not help."""


class Driver(Protocol):
    async def send(self, cmd: Command, x_pt: float, y_pt: float) -> None: ...


class ExecuteLoop:
    def __init__(
        self,
        queue: "asyncio.Queue[Planned]",
        slot: LatestSlot[Frame],
        intent: Intent,
        driver: Driver,
        cfg: Config,
        trace: Trace,
        confirm: Callable[[Command], Awaitable[bool]],
        reinfer: Callable[[], None],
        on_executed: Callable[[Command], None],
        cancel: Callable[[], None],
    ) -> None:
        self._queue, self._slot, self._intent = queue, slot, intent
        self._driver, self._cfg, self._trace = driver, cfg, trace
        self.confirm, self._reinfer = confirm, reinfer
        self._on_executed, self._cancel = on_executed, cancel
        self.on_done: Callable[[str], None] = lambda text: None
        self.on_denied: Callable[[str], None] = lambda message: None
        self._stops = 0
        self._idle_since_ns = 0  # when the previous command finished
        self._last_action = 0.0

    def stop(self) -> None:
        self._stops += 1
        self._flush()

    def _flush(self) -> None:
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()

    async def run(self) -> None:
        while True:
            planned = await self._queue.get()
            try:
                await self._handle(planned)
            except ControlDenied as e:
                self._drop(planned, f"denied: {e}")
                self._flush()
                self._cancel()
                self.on_denied(str(e))
            except CommandFailed as e:
                self._look_again(planned, f"failed: {e}")
            finally:
                self._idle_since_ns = time.monotonic_ns()
                self._queue.task_done()

    async def _handle(self, p: Planned) -> None:
        stops = self._stops

        def current() -> bool:
            return p.version == self._intent.version and stops == self._stops

        if not current():
            self._drop(p, "superseded")
            return
        runnable_since = max(p.t_ready_ns, self._idle_since_ns)
        if time.monotonic_ns() - runnable_since > MAX_AGE_S * 1e9:
            self._look_again(p, "too old")
            return
        if p.cmd.kind == "done":
            self._trace.mark("done", text=p.cmd.text)
            self.on_done(p.cmd.text)
            return

        if is_risky(p.cmd, self._intent.text):
            answer = await self._ask(p)
            if not current():
                self._drop(p, "superseded")
                return
            if not answer:
                self._drop(p, "declined")
                self._flush()
                self._cancel()
                return

        x, y = p.cmd.x, p.cmd.y
        if p.cmd.kind in POINTED and not (0 <= x < p.frame.width and 0 <= y < p.frame.height):
            self._look_again(p, "off screen")
            return
        if p.cmd.kind == "click" and self._cfg.validate:
            # The effect of the previous action may not be on the captured screen yet.
            await asyncio.sleep(self._last_action + ACTION_SETTLE_S - time.monotonic())
            if not current():
                self._drop(p, "superseded")
                return
            verdict = check_target(p.frame, self._slot.get() or p.frame, x, y)
            self._trace.mark("target", status=verdict.status, score=round(verdict.score, 3))
            if verdict.status == "lost":
                self._look_again(p, "target lost")
                return
            x, y = verdict.x, verdict.y

        x_pt, y_pt = x / p.frame.scale, y / p.frame.scale
        if p.cmd.kind == "type":
            for i in range(0, len(p.cmd.text), TYPE_CHUNK):
                if not current():
                    self._drop(p, "interrupted")
                    return
                await self._send(replace(p.cmd, text=p.cmd.text[i : i + TYPE_CHUNK]), x_pt, y_pt)
        else:
            await self._send(p.cmd, x_pt, y_pt)
        self._trace.mark("executed", kind=p.cmd.kind, label=p.cmd.label, x=x, y=y)
        if not p.speculative and current():
            self._on_executed(p.cmd)

    async def _send(self, cmd: Command, x_pt: float, y_pt: float) -> None:
        await self._driver.send(cmd, x_pt, y_pt)
        self._last_action = time.monotonic()

    async def _ask(self, p: Planned) -> bool:
        """Ask the user. New speech or a stop counts as no answer."""
        self._trace.mark("confirm", label=p.cmd.label)
        asking = asyncio.ensure_future(self.confirm(p.cmd))
        changed = asyncio.ensure_future(self._intent.changed(p.version))
        try:
            await asyncio.wait({asking, changed}, return_when=asyncio.FIRST_COMPLETED)
            return asking.done() and asking.result()
        finally:
            asking.cancel()
            changed.cancel()

    def _look_again(self, p: Planned, why: str) -> None:
        self._drop(p, why)
        self._flush()
        self._reinfer()

    def _drop(self, p: Planned, why: str) -> None:
        self._trace.mark("dropped", kind=p.cmd.kind, why=why)
