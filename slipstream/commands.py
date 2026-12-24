"""The line-based command language the model writes.

One command per line: the newline is what makes a command safe to run while the
rest of the response is still being generated.
"""

import json
import re
from dataclasses import dataclass, replace


POINTED = {"click", "move", "scroll"}


class ParseError(ValueError):
    pass


@dataclass(frozen=True)
class Command:
    kind: str
    x: int = 0
    y: int = 0
    dy: int = 0
    text: str = ""
    label: str = ""

    def __str__(self) -> str:
        """The command as the model writes it."""

        def quote(s: str) -> str:
            return json.dumps(s, ensure_ascii=False)

        match self.kind:
            case "move":
                return f"move {self.x} {self.y}"
            case "click":
                return f"click {self.x} {self.y}" + (f" {quote(self.label)}" if self.label else "")
            case "scroll":
                return f"scroll {self.x} {self.y} {self.dy}"
            case "key":
                return f"key {self.text}"
            case "look":
                return "look"
            case _:
                return f"{self.kind} {quote(self.text)}"


def to_pixels(cmd: Command, width: int, height: int) -> Command:
    """From the 0-1000 scale some models answer in to frame pixels."""
    if cmd.kind not in POINTED:
        return cmd
    return replace(
        cmd,
        x=min(round(cmd.x * width / 1000), width - 1),
        y=min(round(cmd.y * height / 1000), height - 1),
        dy=round(cmd.dy * height / 1000),
    )


def to_normalized(cmd: Command, width: int, height: int) -> Command:
    """The inverse of to_pixels, for telling the model what it has already done."""
    if cmd.kind not in POINTED:
        return cmd
    return replace(
        cmd,
        x=round(cmd.x * 1000 / width),
        y=round(cmd.y * 1000 / height),
        dy=round(cmd.dy * 1000 / height),
    )


_INT = r"(-?\d+)"
_STR = r'("(?:[^"\\]|\\.)*")'
_GRAMMAR = {
    "move": re.compile(rf"move {_INT} {_INT}"),
    "click": re.compile(rf"click {_INT} {_INT}(?: {_STR})?"),
    "scroll": re.compile(rf"scroll {_INT} {_INT} {_INT}"),
    "type": re.compile(rf"type {_STR}"),
    "open": re.compile(rf"open {_STR}"),
    "done": re.compile(r"done(?: (.*))?"),  # models often leave the quotes off
    "key": re.compile(r"key (\S+)"),
    "look": re.compile(r"look"),
}


def _string(token: str | None) -> str:
    if token is None:
        return ""
    try:
        return json.loads(token, strict=False)
    except json.JSONDecodeError as e:
        raise ParseError(f"bad string: {token!r}") from e


def parse_line(line: str) -> Command:
    kind = line.split(" ", 1)[0]
    pattern = _GRAMMAR.get(kind)
    match = pattern.fullmatch(line) if pattern else None
    if match is None:
        raise ParseError(f"not a command: {line!r}")
    a = match.groups()
    match kind:
        case "move":
            return Command(kind, x=int(a[0]), y=int(a[1]))
        case "click":
            return Command(kind, x=int(a[0]), y=int(a[1]), label=_string(a[2]))
        case "scroll":
            return Command(kind, x=int(a[0]), y=int(a[1]), dy=int(a[2]))
        case "key":
            return Command(kind, text=a[0].lower())
        case "look":
            return Command(kind)
        case "done":
            text = (a[0] or "").strip()
            return Command(kind, text=_string(text) if text.startswith('"') else text)
        case _:
            return Command(kind, text=_string(a[0]))


class LineParser:
    def __init__(self) -> None:
        self._buffer = ""
        self._error: ParseError | None = None

    def feed(self, delta: str) -> list[Command]:
        """Commands completed by this delta.

        Commands ahead of a malformed line are returned first; the error is raised
        by the following call, so the result does not depend on how text is chunked.
        """
        if self._error:
            raise self._error
        *lines, self._buffer = (self._buffer + delta).split("\n")
        commands: list[Command] = []
        for line in map(str.strip, lines):
            if not line or line.startswith("```"):
                continue
            try:
                commands.append(parse_line(line))
            except ParseError as e:
                self._error = e
                if not commands:
                    raise
                break
        return commands

    def close(self) -> list[Command]:
        """Call only after a complete response: its last line may lack a newline."""
        if self._error:
            raise self._error
        rest, self._buffer = self._buffer.strip(), ""
        try:
            return self.feed(rest + "\n")
        except ParseError:
            return []


_RISKY = re.compile(
    r"\b(send|delete|remove|erase|trash|buy|pay|purchase|order|checkout|submit|post|publish"
    r"|transfer|confirm|sign out|log out|uninstall)\b",
    re.IGNORECASE,
)
_COMMIT_KEYS = {"return", "enter", "space"}
_DESTRUCTIVE_KEYS = {"cmd+delete", "cmd+backspace", "cmd+shift+delete", "cmd+q"}


def is_risky(cmd: Command, intent_text: str) -> bool:
    """True when a command could send, delete or buy, so the user must confirm it."""
    risky_request = bool(_RISKY.search(intent_text))
    match cmd.kind:
        case "click":
            return bool(_RISKY.search(cmd.label)) or (risky_request and not cmd.label)
        case "key":
            commits = cmd.text.split("+")[-1] in _COMMIT_KEYS
            return cmd.text in _DESTRUCTIVE_KEYS or (risky_request and commits)
        case "type":
            return risky_request and "\n" in cmd.text
        case _:
            return False
