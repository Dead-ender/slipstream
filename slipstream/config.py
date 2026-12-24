import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

# USD per million tokens (input, output), standard tier.
# https://developers.openai.com/api/docs/models, read 2026-12-24
PRICES = {"gpt-6-luna": (0.10, 0.50), "gpt-6.1-terra": (1.00, 5.00)}


@dataclass(frozen=True)
class Config:
    api_key: str = field(repr=False)
    model: str = "gpt-6-luna"
    budget_usd: float = 0.50
    # Latency techniques. Each can be switched off to measure what it contributes.
    ws: bool = True
    warm: bool = True
    speculate: bool = True
    stream_exec: bool = True
    guess_after_s: float = 0.25  # how long partial speech must hold still before guessing
    # Safety, not speed: re-check the click target just before clicking.
    validate: bool = True

    def __post_init__(self) -> None:
        if self.model not in PRICES:
            raise ValueError(f"no price known for model {self.model!r}")
        if not self.ws:  # warm-up exists only on the WebSocket
            object.__setattr__(self, "warm", False)

    @classmethod
    def load(cls, env_file: Path | str = ".env") -> "Config":
        env = {**dotenv_values(env_file), **os.environ}
        key = env.get("OPENAI_API_KEY")
        if not key:
            raise SystemExit("OPENAI_API_KEY is missing. Copy .env.example to .env and add your key.")
        return cls(
            api_key=key,
            model=env.get("SLIPSTREAM_MODEL") or cls.model,
            budget_usd=float(env.get("SLIPSTREAM_BUDGET_USD") or cls.budget_usd),
        )
