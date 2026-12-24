"""Gemini over HTTP/2, streamed or whole.

HTTP/2 matters for interruptions: abandoning a response closes only its own stream,
so the next request reuses the same connection instead of paying for a new one.
"""

import base64
import json
from collections.abc import AsyncIterator

import httpx2

from .config import Config
from .model import MAX_OUTPUT_TOKENS, StreamInterrupted, Usage
from .prompt import NORMALIZED_SYSTEM, request_text
from .state import Frame

BASE = "https://generativelanguage.googleapis.com/v1beta"
TIMEOUT = httpx2.Timeout(10.0, connect=5.0)


class GeminiClient:
    def __init__(self, cfg: Config, transport: httpx2.AsyncBaseTransport | None = None) -> None:
        self._cfg = cfg
        # Without a persistent connection, every request opens its own.
        limits = httpx2.Limits(keepalive_expiry=300 if cfg.ws else 0)
        self._http = httpx2.AsyncClient(
            http2=True,
            limits=limits,
            timeout=TIMEOUT,
            transport=transport,
            headers={"x-goog-api-key": cfg.api_key},
        )
        self._model = f"{BASE}/models/{cfg.model}"
        self.usage = Usage(cfg.model)

    async def connect(self) -> None:
        await self.wake()

    async def wake(self) -> None:
        """Open the connection with a free metadata request, which also checks the key."""
        try:
            response = await self._http.get(self._model)
        except httpx2.HTTPError as e:
            raise StreamInterrupted(f"cannot reach Gemini: {type(e).__name__}") from e
        self._check(response)

    async def warm(self, frame: Frame) -> str:
        raise NotImplementedError("Gemini requests cannot be warmed with a screenshot")

    async def close(self) -> None:
        await self._http.aclose()

    def _body(self, frame: Frame, text: str, history: list[str]) -> dict:
        image = base64.b64encode(frame.jpeg).decode()
        return {
            "systemInstruction": {"parts": [{"text": NORMALIZED_SYSTEM}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"inlineData": {"mimeType": "image/jpeg", "data": image}},
                        {"text": request_text(text, history)},
                    ],
                }
            ],
            "generationConfig": {
                "maxOutputTokens": MAX_OUTPUT_TOKENS,
                "thinkingConfig": {"thinkingLevel": "minimal"},
                "mediaResolution": "MEDIA_RESOLUTION_MEDIUM",
            },
        }

    def _check(self, response: httpx2.Response, reserved: bool = False) -> None:
        """The body must have been read already."""
        if response.status_code == 200:
            return
        if reserved:  # a refused request is not billed
            self.usage.reserved_usd -= self.usage.reserve_usd
        try:
            message = response.json()["error"]["message"].splitlines()[0]
        except (ValueError, KeyError, TypeError, IndexError):
            message = "no details"
        raise StreamInterrupted(f"HTTP {response.status_code}: {message}")

    @staticmethod
    def _read(chunk: dict) -> tuple[str, str | None]:
        """The text in a chunk and, on the last one, why the model stopped."""
        [candidate, *_] = chunk.get("candidates") or [{}]
        parts = candidate.get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        return text, candidate.get("finishReason")

    def _reserve(self) -> None:
        self.usage.check(self._cfg.budget_usd)
        self.usage.reserved_usd += self.usage.reserve_usd

    def _settle(self, raw: dict | None) -> None:
        """Replace the reservation with real usage. Unknown usage stays reserved."""
        if not raw:
            return
        self.usage.reserved_usd -= self.usage.reserve_usd
        self.usage.add(
            {
                "input_tokens": raw.get("promptTokenCount", 0),
                "output_tokens": raw.get("candidatesTokenCount", 0) + raw.get("thoughtsTokenCount", 0),
                "input_tokens_details": {"cached_tokens": raw.get("cachedContentTokenCount", 0)},
            }
        )

    async def complete(self, frame: Frame, text: str, history: list[str]) -> str:
        self._reserve()
        try:
            response = await self._http.post(
                f"{self._model}:generateContent", json=self._body(frame, text, history)
            )
        except httpx2.HTTPError as e:
            raise StreamInterrupted(f"request failed: {type(e).__name__}") from e
        self._check(response, reserved=True)
        chunk = response.json()
        self._settle(chunk.get("usageMetadata"))
        answer, reason = self._read(chunk)
        if reason != "STOP":
            raise StreamInterrupted(f"response ended: {reason}")
        return answer

    async def stream(
        self, frame: Frame, text: str, history: list[str], parent_id: str | None
    ) -> AsyncIterator[str]:
        self._reserve()
        used, reason = None, None
        try:
            async with self._http.stream(
                "POST",
                f"{self._model}:streamGenerateContent?alt=sse",
                json=self._body(frame, text, history),
            ) as response:
                if response.status_code != 200:
                    await response.aread()
                    self._check(response, reserved=True)
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    chunk = json.loads(line[5:])
                    used = chunk.get("usageMetadata") or used
                    delta, reason = self._read(chunk)
                    if delta:
                        yield delta
        except httpx2.HTTPError as e:
            raise StreamInterrupted(f"request failed: {type(e).__name__}") from e
        finally:
            self._settle(used)  # also when the caller abandoned the response
        if reason != "STOP":
            raise StreamInterrupted(f"response ended: {reason}" if reason else "response ended early")
