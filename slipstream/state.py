"""State shared by the four loops.

Everything here runs on one asyncio event loop, so plain attributes are safe.
"""

import asyncio
from dataclasses import dataclass
from functools import cached_property
from typing import Protocol

import cv2
import numpy as np


@dataclass(frozen=True)
class Frame:
    seq: int
    t_ns: int  # capture time on the time.monotonic_ns() clock
    width: int
    height: int
    scale: float  # frame pixels per screen point
    jpeg: bytes

    @cached_property
    def _gray(self) -> np.ndarray:
        img = cv2.imdecode(np.frombuffer(self.jpeg, np.uint8), cv2.IMREAD_GRAYSCALE)
        if img is None:
            raise ValueError(f"frame {self.seq} is not a decodable image")
        return img

    def gray(self) -> np.ndarray:
        return self._gray


class HasSeq(Protocol):
    seq: int


class _Signal:
    """Wakes every current waiter once."""

    def __init__(self) -> None:
        self._event = asyncio.Event()

    def fire(self) -> None:
        self._event.set()
        self._event = asyncio.Event()

    async def wait(self) -> None:
        await self._event.wait()


class LatestSlot[T: HasSeq]:
    """A one-item buffer. A new value replaces an unread one, so readers never lag."""

    def __init__(self) -> None:
        self._value: T | None = None
        self._read = True
        self._signal = _Signal()
        self.dropped = 0

    def put(self, value: T) -> None:
        if not self._read:
            self.dropped += 1
        self._value = value
        self._read = False
        self._signal.fire()

    def get(self) -> T | None:
        self._read = True
        return self._value

    def clear(self) -> None:
        self._value, self._read = None, True

    async def wait_newer(self, seq: int) -> T:
        while self._value is None or self._value.seq <= seq:
            await self._signal.wait()
        self._read = True
        return self._value


class Intent:
    """What the user is asking for. The version changes whenever the meaning may have."""

    def __init__(self) -> None:
        self.version = 0
        self.text = ""
        self.final = False
        self._signal = _Signal()

    def update(self, text: str, final: bool) -> None:
        if (text, final) == (self.text, self.final):
            return
        self.text, self.final = text, final
        self.version += 1
        self._signal.fire()

    async def changed(self, since: int) -> None:
        while self.version == since:
            await self._signal.wait()
