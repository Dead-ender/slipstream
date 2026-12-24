"""Gemini over a Live session: the screen goes in while the user is still speaking.

Each utterance gets its own session, so earlier requests cannot leak into it. Within a
session, requests are numbered and the model answers by calling `run(request, commands)`.
A newer request interrupts the older one on the server, and a late answer to an old
number is ignored here.

Calls are never acknowledged. The API allows a reply to each call, but the model takes it
as a new turn: it answers the same request again, bills for it, and treats commands from
abandoned guesses as already carried out.
"""

import asyncio
import base64
import itertools
import json
import time
from collections.abc import AsyncIterator

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from .config import Config
from .model import StreamInterrupted, Usage, _quiet
from .prompt import LIVE_SYSTEM, request_text
from .state import Frame

URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)
ANSWER_TIMEOUT_S = 6.0
OPEN_TIMEOUT_S = 5.0
AUDIO_OUT_USD = 12.00  # per million tokens, in case the model speaks anyway

_RUN = {
    "name": "run",
    "description": "Run commands on the Mac.",
    "parameters": {
        "type": "OBJECT",
        "properties": {"request": {"type": "INTEGER"}, "commands": {"type": "STRING"}},
        "required": ["request", "commands"],
    },
}


def _picture(frame: Frame) -> dict:
    return {"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(frame.jpeg).decode()}}


class _Session:
    def __init__(self, ws: ClientConnection, client: "GeminiLiveClient") -> None:
        self._ws, self._client = ws, client
        self.alive = True
        self.used = False
        self.last_sent = time.monotonic()
        self.answers: dict[int, asyncio.Future[str | None]] = {}  # None: no call was made
        self._reader = asyncio.create_task(self._read())

    async def send(self, parts: list[dict], ask: bool) -> None:
        """Add to the conversation. The model answers only when `ask` is true."""
        self.used = True
        self.last_sent = time.monotonic()
        turn = {"turns": [{"role": "user", "parts": parts}], "turnComplete": ask}
        try:
            await self._ws.send(json.dumps({"clientContent": turn}))
        except ConnectionClosed as e:
            self.alive = False
            raise StreamInterrupted("session closed") from e

    async def _read(self) -> None:
        reason = "session closed"
        called = interrupted = False  # during the current model turn
        try:
            async for raw in self._ws:
                message = json.loads(raw)
                if usage := message.get("usageMetadata"):
                    self._client._count(usage)
                for call in message.get("toolCall", {}).get("functionCalls", []):
                    args = call.get("args", {})
                    try:
                        number = int(args.get("request", 0))
                    except (TypeError, ValueError):
                        number = 0  # matches no request
                    answer = self.answers.pop(number, None)
                    if answer and not answer.done():
                        answer.set_result(str(args.get("commands", "")))
                    called = True
                content = message.get("serverContent", {})
                interrupted = interrupted or content.get("interrupted", False)
                if content.get("turnComplete"):
                    if not called and not interrupted:
                        self._nothing_to_do()
                    called = interrupted = False
        except ConnectionClosed as e:
            if e.rcvd and e.rcvd.reason:
                reason = e.rcvd.reason
        finally:
            self.alive = False
            for answer in self.answers.values():
                if not answer.done():
                    answer.set_exception(StreamInterrupted(reason))

    def _nothing_to_do(self) -> None:
        for answer in self.answers.values():
            if not answer.done():
                answer.set_result(None)

    async def close(self) -> None:
        self.alive = False
        await self._ws.close()
        await self._reader


class GeminiLiveClient:
    def __init__(self, cfg: Config, url: str = URL) -> None:
        self._cfg, self._url = cfg, url
        self._session: _Session | None = None
        self._opening = asyncio.Lock()
        self._numbers = itertools.count(1)
        self._closing: set[asyncio.Task] = set()
        self.usage = Usage(cfg.model)
        self.max_idle_s = 90  # the server closes sessions after 120 s without input

    async def connect(self) -> None:
        if self._cfg.ws:
            await self._current()

    async def wake(self) -> None:
        """A new utterance: start from a session that has heard nothing yet."""
        session = self._session
        if session and (session.used or time.monotonic() - session.last_sent > self.max_idle_s):
            self._retire()
        await self.connect()

    async def close(self) -> None:
        self._retire()
        await asyncio.gather(*self._closing, return_exceptions=True)

    def _retire(self) -> None:
        if self._session:
            task = asyncio.create_task(self._session.close())
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)
            self._session = None

    async def _current(self) -> _Session:
        async with self._opening:
            if self._session is None or not self._session.alive:
                self._session = await self._open()
            return self._session

    async def _open(self) -> _Session:
        setup = {
            "model": f"models/{self._cfg.model}",
            "generationConfig": {
                "responseModalities": ["AUDIO"],  # the only mode it accepts
                "mediaResolution": "MEDIA_RESOLUTION_MEDIUM",
            },
            "systemInstruction": {"parts": [{"text": LIVE_SYSTEM}]},
            "tools": [{"functionDeclarations": [_RUN]}],
        }
        ws = None
        try:
            async with asyncio.timeout(OPEN_TIMEOUT_S):
                ws = await connect(
                    self._url,
                    additional_headers={"x-goog-api-key": self._cfg.api_key},
                    max_size=None,
                    compression=None,
                    logger=_quiet,
                )
                await ws.send(json.dumps({"setup": setup}))
                await ws.recv()
        except ConnectionClosed as e:
            raise StreamInterrupted(e.rcvd.reason if e.rcvd else "session refused") from e
        except TimeoutError as e:
            if ws:
                await ws.close()
            raise StreamInterrupted("session did not open in time") from e
        except (OSError, WebSocketException) as e:
            raise StreamInterrupted(f"cannot reach Gemini: {type(e).__name__}") from e
        return _Session(ws, self)

    async def warm(self, frame: Frame) -> str:
        """Show the model the screen now, so the request itself is only a few words."""
        session = await self._current()
        await session.send([_picture(frame)], ask=False)
        return f"{id(session)}"

    async def stream(
        self, frame: Frame, text: str, history: list[str], parent_id: str | None
    ) -> AsyncIterator[str]:
        self.usage.check(self._cfg.budget_usd)
        if not self._cfg.ws:
            self._retire()
        session = await self._current()
        number = next(self._numbers)
        words = {"text": f"Request {number}: {request_text(text, history).removeprefix('Request: ')}"}
        seen = parent_id == f"{id(session)}"
        answer = session.answers[number] = asyncio.get_running_loop().create_future()
        try:
            await session.send([words] if seen else [_picture(frame), words], ask=True)
            async with asyncio.timeout(ANSWER_TIMEOUT_S):
                commands = await answer
        except TimeoutError as e:
            raise StreamInterrupted("no answer in time") from e
        finally:
            session.answers.pop(number, None)
        if commands is None:
            if not history:
                raise StreamInterrupted("the model did not answer")
            commands = "done"  # after earlier steps, silence means nothing is left
        yield commands.rstrip("\n") + "\n"

    async def complete(self, frame: Frame, text: str, history: list[str]) -> str:
        """Screenshot and request together, as a sequential loop sends them."""
        return "".join([part async for part in self.stream(frame, text, history, None)])

    def _count(self, raw: dict) -> None:
        details = raw.get("responseTokensDetails") or []
        audio = sum(d.get("tokenCount", 0) for d in details if d.get("modality") == "AUDIO")
        self.usage.add(
            {
                "input_tokens": raw.get("promptTokenCount", 0),
                "output_tokens": raw.get("responseTokenCount", 0) + raw.get("thoughtsTokenCount", 0),
                "input_tokens_details": {"cached_tokens": raw.get("cachedContentTokenCount", 0)},
            }
        )
        self.usage.cost_usd += audio * (AUDIO_OUT_USD - 4.50) / 1e6
