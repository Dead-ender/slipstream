"""Turns speech and the latest screen into planned commands.

One utterance is one session:

    talk key down   warm the model with the current screen
    partial speech  once it holds still, infer speculatively and hold the commands
    speech ends     same words: release the held commands; otherwise infer again
    look            wait for the screen to settle, then infer with a new screenshot

New speech cancels the session. Nothing here runs unless the user has spoken.
"""

import asyncio
import re
import time
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass, field

from websockets.exceptions import WebSocketException

from .commands import Command, LineParser, ParseError, to_normalized, to_pixels
from .config import Config
from .metrics import Trace
from .model import BudgetExceeded, ModelClient, StreamInterrupted
from .state import Frame, Intent, LatestSlot
from .validate import visibly_different

MIN_WORDS = 3
REWARM_S = 0.5
WARM_WAIT_S = 0.5  # longest to wait for a warm-up already under way
SETTLE_QUIET_S = 0.12
SETTLE_MAX_S = 0.6
MAX_LOOKS = 12
MAX_FAILURES = 2
FIRST_FRAME_S = 2.0


class NoScreen(Exception):
    pass


@dataclass(frozen=True)
class Planned:
    cmd: Command
    frame: Frame  # what the model saw when it chose this
    version: int  # intent version it serves
    speculative: bool
    t_ready_ns: int


@dataclass
class _Warm:
    frame: Frame
    response_id: asyncio.Task


@dataclass(eq=False)
class _Generation:
    """One model response. Holds its commands until released."""

    text: str
    version: int
    released: bool
    frame: Frame | None = None
    held: list[Command] = field(default_factory=list)
    look: bool = False
    done: bool = False
    error: Exception | None = None
    task: asyncio.Task | None = None


def _normalize(text: str) -> str:
    """Ignores case, spacing and sentence punctuation, but not the dot in 1.5 or a minus sign."""
    return " ".join(re.sub(r"[.,?!;:]+(?=\s|$)", "", text.casefold()).split())


def _same_request(guess: _Generation, final: str) -> bool:
    if guess.text.strip() == final.strip():
        return True
    # Punctuation and capitals matter in dictated text, so the plan must be known not to type any.
    types_text = not guess.task.done() or any(c.kind == "type" for c in guess.held)
    return _normalize(guess.text) == _normalize(final) and not types_text


async def settle(slot: LatestSlot[Frame]) -> None:
    """Wait until the screen stops changing, but not forever: some never do."""
    try:
        async with asyncio.timeout(SETTLE_MAX_S):
            while True:
                frame = slot.get()
                try:
                    await asyncio.wait_for(slot.wait_newer(frame.seq if frame else -1), SETTLE_QUIET_S)
                except TimeoutError:
                    return
    except TimeoutError:
        pass


class InferLoop:
    def __init__(
        self,
        slot: LatestSlot[Frame],
        intent: Intent,
        client: ModelClient,
        out: "asyncio.Queue[Planned]",
        cfg: Config,
        trace: Trace,
    ) -> None:
        self._slot, self._intent, self._client = slot, intent, client
        self._out, self._cfg, self._trace = out, cfg, trace
        self._session: asyncio.Task | None = None
        self._start = asyncio.Event()
        self._background: set[asyncio.Task] = set()  # owned by the current session
        self._warmed: _Warm | None = None
        self._current: _Generation | None = None
        self._relook = False
        self._history: list[str] = []
        self.on_status: Callable[[str], None] = lambda message: None
        self.on_busy: Callable[[bool], None] = lambda busy: None
        self.busy = False  # from the talk key going down until the request ends

    # Called by the listen and execute loops

    def on_talk_start(self) -> None:
        self._trace.mark("talk_start")
        self.stop()
        self._start.set()
        self._set_busy(True)

    def on_talk_end(self) -> None:
        self._trace.mark("talk_end")

    def on_executed(self, cmd: Command) -> None:
        frame = self._slot.get()
        if self._cfg.normalized and frame:
            cmd = to_normalized(cmd, frame.width, frame.height)
        self._history.append(str(cmd))

    def request_look(self) -> None:
        """The screen is not what the model saw: drop its remaining plan and look again."""
        self._relook = True
        if self._current and self._current.task:
            self._current.task.cancel()

    def stop(self) -> None:
        self._start.clear()
        if self._session:
            self._session.cancel()
        self._intent.update("", False)  # outdates everything already queued
        self._set_busy(False)

    def _set_busy(self, busy: bool) -> None:
        if busy != self.busy:
            self.busy = busy
            self.on_busy(busy)

    # The loop

    async def run(self) -> None:
        try:
            while True:
                await self._start.wait()
                self._start.clear()
                self._session = asyncio.create_task(self._run_session())
                await asyncio.wait({self._session})
                if not self._start.is_set():  # unless new speech has already taken over
                    self._set_busy(False)
                if not self._session.cancelled():
                    self._session.result()  # a bug must not disappear silently
        finally:
            if self._session:
                self._session.cancel()

    async def _run_session(self) -> None:
        self._history, self._warmed, self._current, self._relook = [], None, None, False
        try:
            await self._utterance()
        except BudgetExceeded as e:
            self._report(str(e))
        finally:
            for task in self._background:
                task.cancel()
            self._background.clear()

    def _report(self, message: str) -> None:
        self._trace.mark("status", message=message)
        self.on_status(message)

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def _utterance(self) -> None:
        self._spawn(self._wake())
        warming = self._spawn(self._keep_warm()) if self._cfg.warm else None
        guess = await self._listen()
        if warming:
            warming.cancel()
        self._trace.mark("speech_final", text=self._intent.text)
        if not self._intent.text.strip():
            return

        generation = self._settle_guess(guess)
        looks = failures = 0
        while True:
            self._current = generation
            await asyncio.wait({generation.task})
            await self._out.join()  # history and screen now reflect every command
            if generation.error:
                failures += 1
                if isinstance(generation.error, BudgetExceeded):
                    raise generation.error
                if isinstance(generation.error, NoScreen):
                    self._report("Cannot see the screen. Check the Screen Recording permission.")
                    return
                if failures == MAX_FAILURES:
                    self._report(f"model request failed: {generation.error}")
                    return
            elif self._relook or not generation.done:  # asked to look, or the plan just ended
                failures = 0
                looks += 1
                if looks > MAX_LOOKS:
                    self._report("stopped: too many steps")
                    return
            else:
                return
            self._relook = False
            await settle(self._slot)
            generation = self._generate(released=True, fresh=True)

    async def _listen(self) -> _Generation | None:
        """Wait for speech to end, guessing at the request whenever the words hold still."""
        guess = None
        while not self._intent.final:
            version, text = self._intent.version, self._intent.text
            worth_it = (
                self._cfg.speculate
                and len(text.split()) >= MIN_WORDS
                and (guess is None or _normalize(guess.text) != _normalize(text))
            )
            try:
                await asyncio.wait_for(
                    self._intent.changed(version), self._cfg.guess_after_s if worth_it else None
                )
            except TimeoutError:
                if guess:
                    guess.task.cancel()
                guess = self._generate(released=False)
        return guess

    def _settle_guess(self, guess: _Generation | None) -> _Generation:
        """Adopt the speculative response if the final words match, else start over."""
        if guess:
            hit = _same_request(guess, self._intent.text) and not guess.error
            self._trace.mark("speculation_hit" if hit else "speculation_miss")
            if hit:
                guess.version, guess.released = self._intent.version, True
                held, guess.held = guess.held, []
                for cmd in held:
                    self._emit(guess, cmd)
                return guess
            guess.task.cancel()
        return self._generate(released=True)

    # Generation

    def _generate(self, released: bool, fresh: bool = False) -> _Generation:
        g = _Generation(self._intent.text, self._intent.version, released)
        g.task = self._spawn(self._consume(g, fresh))
        return g

    async def _consume(self, g: _Generation, fresh: bool) -> None:
        parser = LineParser()
        buffered: list[Command] = []

        def accept(commands: list[Command]) -> None:
            for cmd in commands:
                if g.look:
                    return
                if self._cfg.normalized:
                    cmd = to_pixels(cmd, g.frame.width, g.frame.height)
                g.done = g.done or cmd.kind == "done"
                if cmd.kind == "look":
                    g.look = True
                elif self._cfg.stream_exec:
                    self._add(g, cmd)
                else:
                    buffered.append(cmd)

        try:
            g.frame, parent = await self._context(fresh)
            self._trace.mark("infer_start", warm=bool(parent), speculative=not g.released)
            first, answer = True, ""
            stream = self._client.stream(g.frame, g.text, list(self._history), parent)
            async with aclosing(stream) as deltas:
                async for delta in deltas:
                    if first:
                        self._trace.mark("first_token")
                        first = False
                    answer += delta
                    accept(parser.feed(delta))
                    if g.look and self._cfg.stream_exec:
                        return  # nothing after look can be used
            accept(parser.close())
            for cmd in buffered:
                self._add(g, cmd)
            self._trace.mark("answer", text=answer)
            self._trace.mark("infer_end", cost_usd=self._client.usage.cost_usd)
        except (
            StreamInterrupted, ParseError, BudgetExceeded, NoScreen, OSError, WebSocketException
        ) as e:  # fmt: skip
            self._trace.mark("infer_error", error=type(e).__name__, message=str(e))
            if isinstance(e, ParseError):  # the lines before the bad one were fine
                for cmd in buffered:
                    self._add(g, cmd)
            g.error = e

    def _add(self, g: _Generation, cmd: Command) -> None:
        if g.released:
            self._emit(g, cmd)
        elif cmd.kind == "move" and not g.held:
            self._emit(g, cmd, speculative=True)  # harmless, so no need to wait
        else:
            g.held.append(cmd)

    def _emit(self, g: _Generation, cmd: Command, speculative: bool = False) -> None:
        self._trace.mark("command", kind=cmd.kind, speculative=speculative)
        self._out.put_nowait(Planned(cmd, g.frame, g.version, speculative, time.monotonic_ns()))

    # Screen

    async def _context(self, fresh: bool) -> tuple[Frame, str | None]:
        """The frame to reason about, and the response that already processed it, if any."""
        try:
            async with asyncio.timeout(FIRST_FRAME_S):
                now = self._slot.get() or await self._slot.wait_newer(-1)
        except TimeoutError:
            raise NoScreen from None
        warm = self._warmed
        if fresh or warm is None or visibly_different(warm.frame, now):
            return now, None
        try:
            async with asyncio.timeout(WARM_WAIT_S):
                return warm.frame, await asyncio.shield(warm.response_id)
        except (TimeoutError, StreamInterrupted, OSError, WebSocketException):
            return now, None

    async def _wake(self) -> None:
        try:
            await self._client.wake()
        except (StreamInterrupted, OSError, WebSocketException) as e:
            self._trace.mark("wake_failed", message=str(e))  # the request itself will report it

    async def _keep_warm(self) -> None:
        seq = -1
        while True:
            frame = await self._slot.wait_newer(seq)
            seq = frame.seq
            if self._warmed is None or visibly_different(self._warmed.frame, frame):
                self._trace.mark("warm_start")
                task = self._spawn(self._client.warm(frame))
                task.add_done_callback(self._warm_done)
                self._warmed = _Warm(frame, task)
                await asyncio.sleep(REWARM_S)

    def _warm_done(self, task: asyncio.Task) -> None:
        if not task.cancelled():
            # Retrieved here because an unused warm-up may fail with nobody waiting.
            error = task.exception()
            self._trace.mark("warm_end", error=str(error) if error else None)
