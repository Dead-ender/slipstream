import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

# USD per million tokens (input, output), standard paid tier, read 2026-12-24 from
# https://ai.google.dev/gemini-api/docs/pricing and https://developers.openai.com/api/docs/models
PRICES = {
    "gemini-4-live": (1.00, 4.50),  # image input; text input is 0.75
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gpt-6-luna": (0.10, 0.50),
    "gpt-6.1-terra": (1.00, 5.00),
}


@dataclass(frozen=True)
class Config:
    api_key: str = field(repr=False)
    model: str = "gemini-4-live"
    budget_usd: float = 0.50
    # Latency techniques. Each can be switched off to measure what it contributes.
    ws: bool = True  # keep one connection open; off means a new one per request
    warm: bool = True
    speculate: bool = True
    stream_exec: bool = True
    guess_after_s: float = 0.0  # how long partial speech must hold still before guessing
    # Safety, not speed: re-check the click target just before clicking.
    validate: bool = True
    normalized: bool | None = None  # model coordinates run 0-1000; None means by provider

    def __post_init__(self) -> None:
        if self.model not in PRICES:
            raise ValueError(f"no price known for model {self.model!r}")
        if self.normalized is None:
            object.__setattr__(self, "normalized", self.gemini)
        if self.live:  # commands arrive in one piece, so there is nothing to stream
            object.__setattr__(self, "stream_exec", False)
        if not self.ws or (self.gemini and not self.live):  # warm-up needs an open session
            object.__setattr__(self, "warm", False)

    @property
    def gemini(self) -> bool:
        return self.model.startswith("gemini-")

    @property
    def live(self) -> bool:
        return self.model == "gemini-4-live"

    @classmethod
    def load(cls, env_file: Path | str = ".env", model: str | None = None) -> "Config":
        env = {**dotenv_values(env_file), **os.environ}
        model = model or env.get("SLIPSTREAM_MODEL") or cls.model
        name = "GEMINI_API_KEY" if model.startswith("gemini-") else "OPENAI_API_KEY"
        key = (env.get(name) or "").strip()
        if not key:
            raise SystemExit(f"{name} is missing. Copy .env.example to .env and add your key.")
        return cls(
            api_key=key,
            model=model,
            budget_usd=float(env.get("SLIPSTREAM_BUDGET_USD") or cls.budget_usd),
        )
