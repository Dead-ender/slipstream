"""A local stand-in for the Responses WebSocket, emitting the documented events."""

import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import Callable

from websockets.asyncio.server import serve


_quiet = logging.getLogger("fake_openai")  # a server log would echo the client's key
_quiet.setLevel(logging.WARNING)


class FakeOpenAI:
    def __init__(self, script: Callable[[dict], str] | str = 'done "ok"\n', ttft_ms=1, tokens_per_s=5000):
        self.script = script if callable(script) else (lambda _payload: script)
        self.ttft = ttft_ms / 1000
        self.gap = 1 / tokens_per_s
        self.requests: list[dict] = []
        self.connections = 0
        self.known: set[str] = set()
        self.forget_parents = False
        self.drop_after_deltas: int | None = None
        self.incomplete = False
        self.overlaps = 0
        self._active: dict[str, int] = defaultdict(int)
        self._n = 0

    async def __aenter__(self):
        self._server = await serve(self._handle, "127.0.0.1", 0, logger=_quiet)
        self.url = f"ws://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        await self._server.wait_closed()

    @property
    def generations(self):
        return [r for r in self.requests if r.get("generate", True)]

    @property
    def warms(self):
        return [r for r in self.requests if r.get("generate") is False]

    async def _handle(self, ws):
        self.connections += 1
        async with asyncio.TaskGroup() as tg:
            async for raw in ws:
                payload = json.loads(raw)
                self.requests.append(payload)
                tg.create_task(self._respond(ws, payload))

    async def _respond(self, ws, p):
        lane = p["stream_id"]
        self.overlaps += self._active[lane] > 0
        self._active[lane] += 1
        try:
            await self._events(ws, p, lane)
        except Exception:  # the client went away
            pass
        finally:
            self._active[lane] -= 1

    async def _events(self, ws, p, lane):
        async def send(**event):
            await ws.send(json.dumps({"stream_id": lane, **event}))

        parent = p.get("previous_response_id")
        if parent and (self.forget_parents or parent not in self.known):
            await send(
                type="error", status=400, error={"code": "previous_response_not_found", "message": "gone"}
            )
            return
        self._n += 1
        rid = f"resp_{self._n}"
        usage = {"input_tokens": 1000, "output_tokens": 0, "input_tokens_details": {"cached_tokens": 0}}
        await send(type="response.created", response={"id": rid})
        if p.get("generate", True):
            await asyncio.sleep(self.ttft)
            text = self.script(p)
            for i, start in enumerate(range(0, len(text), 4)):
                if self.drop_after_deltas is not None and i >= self.drop_after_deltas:
                    self.drop_after_deltas = None
                    await ws.close()
                    return
                await send(type="response.output_text.delta", delta=text[start : start + 4])
                await asyncio.sleep(self.gap)
            usage["output_tokens"] = 20
        self.known.add(rid)
        kind = "incomplete" if self.incomplete else "completed"
        await send(type=f"response.{kind}", response={"id": rid, "usage": usage})


def images(payload: dict) -> int:
    return sum(part["type"] == "input_image" for item in payload["input"] for part in item["content"])


def last_text(payload: dict) -> str:
    return payload["input"][-1]["content"][-1]["text"]
