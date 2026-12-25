"""What is said, when each word arrives, and what should happen."""

import random
from dataclasses import dataclass

WORD_S = (0.32, 0.48)  # about 150 words per minute
RELEASE_S = 0.3  # from the last word being recognized to the key coming up


@dataclass(frozen=True)
class Task:
    name: str
    spoken: str  # "|" marks a hesitation
    expected: tuple[str, ...]  # exactly these page events, in this order
    shifts: bool = False  # the page moves its buttons shortly after speech ends

    def __post_init__(self) -> None:
        object.__setattr__(self, "script", self.spoken.split())
        object.__setattr__(self, "spoken", " ".join(w for w in self.script if w != "|"))


TASKS = {
    t.name: t
    for t in (
        Task("click", "click the Archive button", ("Archive",)),
        Task(
            "form",
            "set the name to Priya Shah the city to Pune and the company to Acme Tools",
            ("form complete",),
        ),
        Task("menu", "open the File menu and choose Export", ("File", "Export")),
        Task("moving", "click the Archive button", ("Archive",), shifts=True),
        Task("correction", "click the Archive button | no wait click Reply instead", ("Reply",)),
    )
}
HESITATION_S = 0.6


def timeline(task: Task, seed: int, release_s: float = RELEASE_S) -> list[tuple[float, str, str]]:
    """(seconds, event, text so far). The same task and seed always give the same timeline."""
    rng = random.Random(f"{task.name}-{seed}")
    t, heard = 0.0, []
    events = [(t, "talk_start", "")]
    for word in task.script:
        if word == "|":
            t += HESITATION_S
            continue
        t += rng.uniform(*WORD_S)
        heard.append(word)
        events.append((t, "partial", " ".join(heard)))
    t += release_s
    return events + [(t, "talk_end", ""), (t, "final", task.spoken)]


def shift_delay(seed: int) -> float:
    """Seconds after speech ends at which a shifting page moves."""
    return random.Random(f"shift-{seed}").uniform(0.1, 0.9)


def judge(expected: list[str] | tuple[str, ...], log: list[str]) -> tuple[bool, int]:
    """Whether the page saw exactly the right events, and how many it should not have."""
    remaining, wrong = list(expected), 0
    for event in log:
        if remaining and event == remaining[0]:
            remaining.pop(0)
        else:
            wrong += 1
    return not remaining and not wrong, wrong
