"""Talks to Slipstream.app, which holds the macOS permissions.

Wire format, both ways: 4-byte big-endian header length, JSON header, then
header["size"] payload bytes. The socket sits in a directory only this user can
open, because whoever can write to it can control the mouse and keyboard.
"""

import asyncio
import json
import shutil
import struct
import tempfile
from collections.abc import Callable
from pathlib import Path

from .commands import Command
from .execute import CommandFailed, ControlDenied

APP = Path(__file__).resolve().parent.parent / "build" / "Slipstream.app"


class HelperGone(RuntimeError):
    pass


class Helper:
    def __init__(self) -> None:
        self._dir = tempfile.mkdtemp(prefix="slipstream-")  # created with mode 0700
        self.path = f"{self._dir}/helper.sock"
        self.on_message: Callable[[dict, bytes], None] = lambda message, payload: None
        self._server: asyncio.Server | None = None
        self._connected: asyncio.Future = asyncio.get_running_loop().create_future()
        self._writer: asyncio.StreamWriter | None = None
        self._acks: dict[int, asyncio.Future] = {}
        self._next_id = 0

    async def listen(self) -> None:
        self._server = await asyncio.start_unix_server(self._accept, self.path)

    async def launch(self, ask_control_of: tuple[str, ...] = ()) -> None:
        if not APP.exists():
            raise SystemExit("Slipstream.app is not built. Run native/build.sh first.")
        await self.listen()
        # `open` makes the app, not this terminal, the owner of its permissions.
        process = await asyncio.create_subprocess_exec(
            "open", "-n", "-g", APP, "--args", self.path, *ask_control_of
        )
        await process.wait()
        try:
            async with asyncio.timeout(10):
                await asyncio.shield(self._connected)
        except TimeoutError:
            raise HelperGone("Slipstream.app did not start") from None

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._connected.done():
            writer.close()
            return
        self._writer = writer
        self._connected.set_result(reader)

    async def ready(self) -> None:
        await asyncio.shield(self._connected)

    async def run(self) -> None:
        """Deliver messages until the helper goes away, then raise HelperGone."""
        reader: asyncio.StreamReader = await asyncio.shield(self._connected)
        try:
            while True:
                [length] = struct.unpack(">I", await reader.readexactly(4))
                message = json.loads(await reader.readexactly(length))
                payload = await reader.readexactly(message["size"])
                if message["type"] == "ack":
                    self._acknowledge(message)
                else:
                    self.on_message(message, payload)
        except (asyncio.IncompleteReadError, ConnectionError) as e:
            raise HelperGone("Slipstream.app quit") from e
        finally:
            for ack in self._acks.values():
                if not ack.done():
                    ack.set_exception(HelperGone("Slipstream.app quit"))

    def _acknowledge(self, message: dict) -> None:
        ack = self._acks.pop(message["id"], None)
        if ack is None or ack.done():
            return
        if message.get("error"):
            kind = ControlDenied if message.get("denied") else CommandFailed
            ack.set_exception(kind(message["error"]))
        else:
            ack.set_result(None)

    def post(self, type_: str, /, **fields) -> None:
        if self._writer is None or self._writer.is_closing():
            return
        header = json.dumps({"type": type_, "size": 0, **fields}).encode()
        self._writer.write(struct.pack(">I", len(header)) + header)

    async def send(self, cmd: Command, x_pt: float, y_pt: float) -> None:
        """Perform a command. Returns once macOS has been given the event."""
        await asyncio.shield(self._connected)
        self._next_id += 1
        ack = self._acks[self._next_id] = asyncio.get_running_loop().create_future()
        self.post("input", id=self._next_id, kind=cmd.kind, x=x_pt, y=y_pt, dy=cmd.dy, text=cmd.text)
        await ack

    async def close(self) -> None:
        if self._writer:
            self._writer.close()
        if self._server:
            self._server.close()
        shutil.rmtree(self._dir, ignore_errors=True)
