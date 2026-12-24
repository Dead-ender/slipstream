"""Chooses a model client. Everything else sees only these two interfaces."""

from collections.abc import AsyncIterator
from typing import Protocol

from .config import Config
from .model import ModelClient, Usage
from .state import Frame


class _Client(Protocol):
    usage: Usage

    async def connect(self) -> object: ...
    async def close(self) -> None: ...


class StreamingClient(_Client, Protocol):
    async def wake(self) -> None: ...
    async def warm(self, frame: Frame) -> str: ...
    def stream(
        self, frame: Frame, text: str, history: list[str], parent_id: str | None
    ) -> AsyncIterator[str]: ...


class WholeResponseClient(_Client, Protocol):
    async def complete(self, frame: Frame, text: str, history: list[str]) -> str: ...


def make_client(cfg: Config, whole_responses: bool = False):
    if cfg.live:
        from .gemini_live import GeminiLiveClient

        return GeminiLiveClient(cfg)
    if cfg.gemini:
        from .gemini import GeminiClient

        return GeminiClient(cfg)
    if whole_responses or not cfg.ws:
        from .http_model import HttpModelClient

        return HttpModelClient(cfg)
    return ModelClient(cfg)
