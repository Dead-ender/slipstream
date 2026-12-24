"""Streaming inference over one persistent Responses WebSocket.

The API has no documented way to cancel a WebSocket response. Closing a stream
here therefore only stops delivery: the reader discards the rest, still counts its
usage, and keeps its lane out of use until the server finishes with it.
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass, field

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from .config import PRICES, Config
from .prompt import request_input, screen_input
from .state import Frame

URL = "wss://api.openai.com/v1/responses"
MAX_OUTPUT_TOKENS = 300
MAX_LANES = 32  # distinct stream_ids allowed per connection
RESERVE_INPUT_TOKENS = 3000  # budgeted per call until the real usage arrives

# websockets logs request headers, including the API key, at DEBUG.
_quiet = logging.getLogger("slipstream.websocket")
_quiet.setLevel(logging.WARNING)


class BudgetExceeded(RuntimeError):
    pass


class StreamInterrupted(RuntimeError):
    """The response ended early. Commands already yielded may have been executed."""


class _ParentNotFound(Exception):
    pass


@dataclass
class Usage:
    model: str
    input: int = 0
    cached: int = 0
    output: int = 0
    cost_usd: float = 0.0
    reserved_usd: float = 0.0

    @property
    def reserve_usd(self) -> float:
        return self._price(RESERVE_INPUT_TOKENS, MAX_OUTPUT_TOKENS)

    def _price(self, tokens_in: float, tokens_out: float) -> float:
        price_in, price_out = PRICES[self.model]
        return (tokens_in * price_in + tokens_out * price_out) / 1e6

    def check(self, budget_usd: float) -> None:
        if self.cost_usd + self.reserved_usd >= budget_usd:
            raise BudgetExceeded(f"session budget of ${budget_usd:.2f} reached")

    def add(self, raw: dict) -> None:
        """Upper estimate: cached input is priced as if it were uncached."""
        details = raw.get("input_tokens_details") or {}
        tokens_in, tokens_out = raw.get("input_tokens", 0), raw.get("output_tokens", 0)
        self.input += tokens_in
        self.cached += details.get("cached_tokens", 0)
        self.output += tokens_out
        written = details.get("cache_write_tokens") or 0
        self.cost_usd += self._price(tokens_in + 0.25 * written, tokens_out)


@dataclass
class _Call:
    lane: str
    events: asyncio.Queue = field(default_factory=asyncio.Queue)
    abandoned: bool = False


class _Connection:
    """One socket: its lanes, its in-flight calls and the task that reads it."""

    def __init__(self, ws: ClientConnection, usage: Usage) -> None:
        self.ws = ws
        self.opened = time.monotonic()
        self.alive = True
        self.calls: dict[str, _Call] = {}
        self._usage = usage
        self._free = asyncio.Queue()
        for i in range(MAX_LANES):
            self._free.put_nowait(f"lane-{i}")
        self._reader = asyncio.create_task(self._read())

    async def start(self, payload: dict) -> _Call:
        lane = await self._free.get()
        call = self.calls[lane] = _Call(lane)
        self._usage.reserved_usd += self._usage.reserve_usd
        try:
            await self.ws.send(json.dumps({"type": "response.create", "stream_id": lane, **payload}))
        except ConnectionClosed as e:
            raise StreamInterrupted("connection lost") from e
        return call

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                self._route(json.loads(raw))
        except ConnectionClosed:
            pass
        finally:
            # Reservations of unfinished calls stay: their cost is unknown.
            self.alive = False
            for call in self.calls.values():
                call.events.put_nowait({"type": "disconnected"})

    def _route(self, event: dict) -> None:
        call = self.calls.get(event.get("stream_id", ""))
        if call is None:
            return
        if event["type"] in {"response.completed", "response.incomplete", "response.failed", "error"}:
            usage = (event.get("response") or {}).get("usage")
            if usage or event["type"] == "error":
                self._usage.reserved_usd -= self._usage.reserve_usd
                self._usage.add(usage or {})
            del self.calls[call.lane]
            self._free.put_nowait(call.lane)
        if not call.abandoned:
            call.events.put_nowait(event)

    async def close(self) -> None:
        await self.ws.close()
        await self._reader


class ModelClient:
    def __init__(self, cfg: Config, url: str = URL) -> None:
        self._cfg = cfg
        self._url = url
        self._conn: _Connection | None = None
        self._connecting = asyncio.Lock()
        self.usage = Usage(cfg.model)
        self.max_age_s = 55 * 60  # the server closes sockets at 60 minutes

    async def connect(self) -> _Connection:
        async with self._connecting:
            old = self._conn
            if old and old.alive:
                expired = time.monotonic() - old.opened >= self.max_age_s
                if not expired or old.calls:
                    return old
                await old.close()
            ws = await connect(
                self._url,
                additional_headers={"Authorization": f"Bearer {self._cfg.api_key}"},
                max_size=None,
                compression=None,
                logger=_quiet,
            )
            self._conn = _Connection(ws, self.usage)
            return self._conn

    async def wake(self) -> None:
        """The user is about to ask something: make sure the connection is open."""
        await self.connect()

    async def close(self) -> None:
        if self._conn:
            await self._conn.close()

    async def _start(self, **payload) -> _Call:
        self.usage.check(self._cfg.budget_usd)
        conn = await self.connect()
        return await conn.start(
            {
                "model": self._cfg.model,
                "store": False,
                "reasoning": {"effort": "none"},
                "max_output_tokens": MAX_OUTPUT_TOKENS,
                **payload,
            }
        )

    async def warm(self, frame: Frame) -> str:
        """Have the server process the prompt and screenshot ahead of the request."""
        call = await self._start(generate=False, input=screen_input(frame))
        try:
            async for event in self._events(call):
                if event["type"] == "response.completed":
                    return event["response"]["id"]
        finally:
            call.abandoned = True
        raise StreamInterrupted("warm-up ended without a response")

    async def stream(
        self, frame: Frame, text: str, history: list[str], parent_id: str | None
    ) -> AsyncIterator[str]:
        """Yield the response text as it is generated. Raises StreamInterrupted if cut short."""
        ask = request_input(text, history)
        if parent_id:
            try:
                async with aclosing(self._deltas(input=ask, previous_response_id=parent_id)) as deltas:
                    async for delta in deltas:
                        yield delta
                return
            except _ParentNotFound:  # always arrives before any output
                pass
        async with aclosing(self._deltas(input=screen_input(frame) + ask)) as deltas:
            async for delta in deltas:
                yield delta

    async def _deltas(self, **payload) -> AsyncIterator[str]:
        call = await self._start(**payload)
        try:
            async for event in self._events(call):
                if event["type"] == "response.output_text.delta":
                    yield event["delta"]
        finally:
            call.abandoned = True

    async def _events(self, call: _Call) -> AsyncIterator[dict]:
        while True:
            event = await call.events.get()
            match event["type"]:
                case "error":
                    error = event.get("error") or {}
                    if error.get("code") == "previous_response_not_found":
                        raise _ParentNotFound
                    raise StreamInterrupted(f"{error.get('code')}: {error.get('message')}")
                case "disconnected" | "response.failed" | "response.incomplete":
                    raise StreamInterrupted(event["type"])
                case "response.completed":
                    yield event
                    return
                case _:
                    yield event
