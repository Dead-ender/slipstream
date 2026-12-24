import json
import time
from pathlib import Path


class Trace:
    """Timestamped events, kept in memory and optionally appended to a JSON-lines file."""

    def __init__(self, path: Path | None = None) -> None:
        self.events: list[dict] = []
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(path, "a", buffering=1) if path else None

    def mark(self, name: str, **fields) -> None:
        event = {"t_ns": time.monotonic_ns(), "name": name, **fields}
        self.events.append(event)
        if self._file:
            self._file.write(json.dumps(event, ensure_ascii=False) + "\n")
