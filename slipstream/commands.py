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
        # 1000 is the far edge. Anything beyond it stays off screen and is refused later.
        x=width - 1 if cmd.x == 1000 else round(cmd.x * width / 1000),
        y=height - 1 if cmd.y == 1000 else round(cmd.y * height / 1000),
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


def _split_lines(text: str) -> list[str]:
    """Split at newlines, except inside a quoted string, where they are part of the text."""
    lines, start, quoted, escaped = [], 0, False, False
    for i, c in enumerate(text):
        if escaped:
            escaped = False
        elif quoted and c == "\\":
            escaped = True
        elif c == '"':
            quoted = not quoted
        elif c == "\n" and not quoted:
            lines.append(text[start:i])
            start = i + 1
    return [*lines, text[start:]]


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
        *lines, self._buffer = _split_lines(self._buffer + delta)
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
        if "\n" in rest:  # a string that was never closed swallowed the lines after it
            raise ParseError(f"unclosed string: {rest[:40]!r}")
        try:
            return self.feed(rest + "\n")
        except ParseError:
            return []


def _words(*words: str) -> re.Pattern:
    return re.compile(rf"\b({'|'.join(words)})\b", re.IGNORECASE)


_COMMITTING = (
    "send", "delete", "remove", "erase", "trash", "discard", "buy", "pay", "purchase", "order", "checkout",
    "submit", "post", "publish", "transfer", "confirm", "sign out", "log out", "uninstall",
)  # fmt: skip
_RISKY_LABEL = _words(*_COMMITTING)
_RISKY_REQUEST = _words(
    *_COMMITTING, "tell", "reply", "respond", "answer", "say", "message", "email", "text", "dm", "share",
    "forward", "comment", "invite", "book", "reserve",
)  # fmt: skip
_LOOKING_REQUEST = _words(
    "search", "google", "find", "look up", "look for", "open", "go to", "navigate", "visit", "show",
)  # fmt: skip
_WRITING_REQUEST = _words("write", "type", "chat", "note", "ask", "let", "leave", "add", "greet", "thank")
_ASKS_FOR_RETURN = re.compile(r"\b(press|hit|tap) (the )?(return|enter)\b|\bnew line\b", re.IGNORECASE)
# Parts of a window that only lead somewhere or take focus.
_NAVIGATION = _words(
    "menu", "tab", "field", "box", "input", "search", "inbox", "compose", "new", "file", "edit", "view",
    "back", "close", "cancel",
)  # fmt: skip
_KEY_NAMES = {
    "command": "cmd", "control": "ctrl", "option": "alt", "opt": "alt", "backspace": "delete",
    "forwarddelete": "delete", "enter": "return",
}  # fmt: skip


def is_risky(cmd: Command, intent_text: str) -> bool:
    """True when a command could send, delete or buy, so the user must confirm it.

    Pressing Return and clicking something unrecognized count as risky unless the request
    makes them clearly harmless: an extra tap is cheaper than a message sent by mistake.
    """
    risky_request = bool(_RISKY_REQUEST.search(intent_text))
    only_looking = bool(_LOOKING_REQUEST.search(intent_text) and not _WRITING_REQUEST.search(intent_text))
    may_press_return = not risky_request and (only_looking or bool(_ASKS_FOR_RETURN.search(intent_text)))
    match cmd.kind:
        case "click":
            if _RISKY_LABEL.search(cmd.label):
                return True
            asked_for = cmd.label.strip() and cmd.label.casefold() in intent_text.casefold()
            return risky_request and not asked_for and not _NAVIGATION.search(cmd.label)
        case "key":
            *modifiers, key = (_KEY_NAMES.get(k, k) for k in cmd.text.split("+"))
            if key == "delete":
                return "cmd" in modifiers or risky_request
            if key == "return":
                return not may_press_return
            return (key == "space" and risky_request) or (key == "q" and "cmd" in modifiers)
        case "type":
            return ("\n" in cmd.text or "\r" in cmd.text) and not may_press_return
        case _:
            return False
