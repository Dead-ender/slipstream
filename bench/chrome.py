"""A private headless Chrome that plays the Mac's part: frames out, input in.

Page has the same interface as slipstream.helper.Helper, so the real Agent runs on it.
"""

import asyncio
import base64
import itertools
import json
import shutil
import tempfile
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path

from websockets.asyncio.client import connect

from slipstream.commands import Command
from slipstream.execute import CommandFailed

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
TESTBED = Path(__file__).parent / "testbed" / "index.html"
WIDTH, HEIGHT = 1280, 800

_KEYS = {  # name: (key, code, Windows key code, text)
    "return": ("Enter", "Enter", 13, "\r"), "enter": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""), "escape": ("Escape", "Escape", 27, ""), "esc": ("Escape", "Escape", 27, ""),
    "space": (" ", "Space", 32, " "), "delete": ("Backspace", "Backspace", 8, ""),
    "backspace": ("Backspace", "Backspace", 8, ""), "down": ("ArrowDown", "ArrowDown", 40, ""),
    "up": ("ArrowUp", "ArrowUp", 38, ""), "left": ("ArrowLeft", "ArrowLeft", 37, ""),
    "right": ("ArrowRight", "ArrowRight", 39, ""),
}  # fmt: skip
_MODIFIERS = {"alt": 1, "option": 1, "ctrl": 2, "control": 2, "cmd": 4, "command": 4, "shift": 8}


class Chrome:
    async def __aenter__(self) -> "Chrome":
        self._profile = tempfile.mkdtemp(prefix="slipstream-chrome-")
        self._process = await asyncio.create_subprocess_exec(
            CHROME, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={self._profile}",
            "--no-first-run", "--no-default-browser-check", "--hide-scrollbars", "--disable-gpu",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        port_file = Path(self._profile) / "DevToolsActivePort"
        async with asyncio.timeout(20):
            while not port_file.exists() or len(port_file.read_text().split()) < 2:
                await asyncio.sleep(0.05)
        port, path = port_file.read_text().split()
        self._ws = await connect(f"ws://127.0.0.1:{port}{path}", max_size=None, compression=None)
        self._ids = itertools.count(1)
        self._replies: dict[int, asyncio.Future] = {}
        self._pages: dict[str, Page] = {}
        self._reader = asyncio.create_task(self._read())
        return self

    async def __aexit__(self, *exc) -> None:
        await self._ws.close()
        await asyncio.gather(self._reader, return_exceptions=True)
        self._process.terminate()
        await self._process.wait()
        shutil.rmtree(self._profile, ignore_errors=True)

    async def _read(self) -> None:
        async for raw in self._ws:
            m = json.loads(raw)
            if "id" in m:
                reply = self._replies.pop(m["id"], None)
                if reply and not reply.done():
                    if "error" in m:
                        reply.set_exception(RuntimeError(m["error"]["message"]))
                    else:
                        reply.set_result(m["result"])
            elif page := self._pages.get(m.get("sessionId", "")):
                page.on_event(m["method"], m["params"])

    async def call(self, method: str, session: str | None = None, **params) -> dict:
        i = next(self._ids)
        reply = self._replies[i] = asyncio.get_running_loop().create_future()
        message = {"id": i, "method": method, "params": params}
        if session:
            message["sessionId"] = session
        await self._ws.send(json.dumps(message))
        return await reply

    async def page(self, seed: int, code: str) -> "Page":
        target = (await self.call("Target.createTarget", url="about:blank", newWindow=True))["targetId"]
        session = (await self.call("Target.attachToTarget", targetId=target, flatten=True))["sessionId"]
        page = self._pages[session] = Page(self, target, session)
        await page.open(seed, code)
        return page


class Page:
    def __init__(self, chrome: Chrome, target: str, session: str) -> None:
        self._chrome, self._target, self._session = chrome, target, session
        self.on_message: Callable[[dict, bytes], None] = lambda message, payload: None
        self.log: list[tuple[int, str]] = []  # ground truth: (time, event)
        self._seq = 0
        self.recording: list[tuple[int, bytes]] | None = None  # (time, JPEG), for the demo video
        self._loaded = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()

    async def call(self, method: str, **params) -> dict:
        return await self._chrome.call(method, self._session, **params)

    async def open(self, seed: int, code: str) -> None:
        await self.call("Page.enable")
        await self.call("Runtime.enable")
        await self.call("Runtime.addBinding", name="report")
        await self.call(
            "Emulation.setDeviceMetricsOverride",
            width=WIDTH,
            height=HEIGHT,
            deviceScaleFactor=1,
            mobile=False,
        )
        query = urllib.parse.urlencode({"seed": seed, "code": code})
        await self.call("Page.navigate", url=f"{TESTBED.as_uri()}?{query}")
        await asyncio.wait_for(self._loaded.wait(), 10)

    async def start_frames(self) -> None:
        await self.call("Page.startScreencast", format="jpeg", quality=80, maxWidth=WIDTH, maxHeight=HEIGHT)

    def on_event(self, method: str, params: dict) -> None:
        now = time.monotonic_ns()
        if method == "Page.loadEventFired":
            self._loaded.set()
        elif method == "Runtime.bindingCalled":
            self.log.append((now, params["payload"]))
        elif method == "Page.screencastFrame":
            self._seq += 1
            meta = {
                "type": "frame",
                "seq": self._seq,
                "t_ns": now,
                "width": WIDTH,
                "height": HEIGHT,
                "scale": 1.0,
            }
            jpeg = base64.b64decode(params["data"])
            if self.recording is not None:
                self.recording.append((now, jpeg))
            self.on_message(meta, jpeg)
            task = asyncio.create_task(self.call("Page.screencastFrameAck", sessionId=params["sessionId"]))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def evaluate(self, js: str) -> None:
        await self.call("Runtime.evaluate", expression=js)

    async def dispose(self) -> None:
        await self._chrome.call("Target.closeTarget", targetId=self._target)

    # The Helper interface

    async def ready(self) -> None: ...

    async def run(self) -> None:
        await asyncio.Event().wait()

    def post(self, type_: str, /, **fields) -> None: ...

    async def send(self, cmd: Command, x: float, y: float) -> None:
        match cmd.kind:
            case "move":
                await self._mouse("mouseMoved", x, y)
            case "click":
                await self._mouse("mouseMoved", x, y)
                await self._mouse("mousePressed", x, y, button="left", clickCount=1)
                await self._mouse("mouseReleased", x, y, button="left", clickCount=1)
            case "scroll":
                await self._mouse("mouseWheel", x, y, deltaX=0, deltaY=-cmd.dy)
            case "type":
                await self.call("Input.insertText", text=cmd.text)
            case "key":
                await self._key(cmd.text)
            case _:
                raise CommandFailed(f"{cmd.kind} is not available in the test page")

    async def _mouse(self, kind: str, x: float, y: float, **more) -> None:
        await self.call("Input.dispatchMouseEvent", type=kind, x=x, y=y, **more)

    async def _key(self, combo: str) -> None:
        *mods, name = combo.split("+")
        if any(m not in _MODIFIERS for m in mods):
            raise CommandFailed(f"unknown modifier in {combo}")
        flags = sum(_MODIFIERS[m] for m in mods)
        if name in _KEYS:
            key, code, number, text = _KEYS[name]
        elif len(name) == 1:
            key, code, number, text = name, f"Key{name.upper()}", ord(name.upper()), "" if flags else name
        else:
            raise CommandFailed(f"unknown key: {combo}")
        extra = {"commands": ["selectAll"]} if combo in ("cmd+a", "command+a") else {}
        common = {"key": key, "code": code, "windowsVirtualKeyCode": number, "modifiers": flags}
        await self.call("Input.dispatchKeyEvent", type="keyDown", text=text, **common, **extra)
        await self.call("Input.dispatchKeyEvent", type="keyUp", **common)
