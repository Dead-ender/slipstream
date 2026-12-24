"""The same model over ordinary HTTP requests, for the baselines and the no-WebSocket variant."""

from collections.abc import AsyncIterator

import httpx2
from openai import AsyncOpenAI, OpenAIError

from .config import Config
from .model import MAX_OUTPUT_TOKENS, StreamInterrupted, Usage
from .prompt import request_input, screen_input
from .state import Frame


def make_openai(cfg: Config, http_client: httpx2.AsyncClient | None = None) -> AsyncOpenAI:
    return AsyncOpenAI(api_key=cfg.api_key, http_client=http_client)


class HttpModelClient:
    def __init__(self, cfg: Config, sdk: AsyncOpenAI | None = None) -> None:
        self._cfg = cfg
        self._sdk = sdk or make_openai(cfg)
        self.usage = Usage(cfg.model)

    async def connect(self) -> None:
        """Open the pooled connection with a free request, so no trial pays for it."""
        await self._sdk.models.retrieve(self._cfg.model)

    async def wake(self) -> None: ...

    async def close(self) -> None:
        await self._sdk.close()

    def _request(self, frame: Frame, text: str, history: list[str]) -> dict:
        self.usage.check(self._cfg.budget_usd)
        return {
            "model": self._cfg.model,
            "store": False,
            "reasoning": {"effort": "none"},
            "max_output_tokens": MAX_OUTPUT_TOKENS,
            "input": screen_input(frame) + request_input(text, history),
        }

    def _finish(self, response) -> None:
        if response.usage:
            self.usage.add(response.usage.model_dump())
        if response.status != "completed":
            raise StreamInterrupted(f"response {response.status}")

    async def complete(self, frame: Frame, text: str, history: list[str]) -> str:
        """One request, one whole response: what a screenshot loop does."""
        try:
            response = await self._sdk.responses.create(**self._request(frame, text, history))
        except OpenAIError as e:
            raise StreamInterrupted(str(e)) from e
        self._finish(response)
        return response.output_text

    async def stream(
        self, frame: Frame, text: str, history: list[str], parent_id: str | None
    ) -> AsyncIterator[str]:
        request = self._request(frame, text, history)
        try:
            async with await self._sdk.responses.create(**request, stream=True) as events:
                async for event in events:
                    if event.type == "response.output_text.delta":
                        yield event.delta
                    elif event.type in {"response.completed", "response.incomplete", "response.failed"}:
                        self._finish(event.response)
                        return
        except OpenAIError as e:
            raise StreamInterrupted(str(e)) from e
        raise StreamInterrupted("connection closed early")
