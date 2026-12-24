"""Is the thing the model aimed at still where the model saw it?

Compares pixels around the target in the frame the model was shown with the newest
frame. If the target moved, finds it again. Anything ambiguous counts as lost:
asking the model again costs a moment, clicking the wrong thing may not be undoable.
"""

from dataclasses import dataclass
from typing import Literal

import cv2
import numpy as np

from .state import Frame

PATCH = 48
WIDE_PATCH = 96
FLAT_STD = 4.0  # below this a patch has no features to search for
SAME_DIFF = 6.0  # mean absolute gray difference that still counts as unchanged
SEARCH_RADIUS = 250
MIN_SCORE = 0.92
MIN_LEAD = 0.05  # required margin over the next best place


@dataclass(frozen=True)
class Verdict:
    status: Literal["same", "moved", "lost"]
    x: int
    y: int
    score: float


def _window(img: np.ndarray, x: int, y: int, half: int) -> tuple[np.ndarray, int, int]:
    """The square around (x, y), clipped to the image, and its top-left corner."""
    h, w = img.shape
    left, top = max(0, x - half), max(0, y - half)
    return img[top : min(h, y + half), left : min(w, x + half)], left, top


def check_target(seen: Frame, now: Frame, x: int, y: int) -> Verdict:
    lost = Verdict("lost", x, y, 0.0)
    if not (0 <= x < seen.width and 0 <= y < seen.height):
        return lost
    if (seen.width, seen.height) != (now.width, now.height):
        return lost
    if seen.seq == now.seq:
        return Verdict("same", x, y, 1.0)
    before, after = seen.gray(), now.gray()

    patch, left, top = _window(before, x, y, PATCH // 2)
    if patch.std() < FLAT_STD:
        patch, left, top = _window(before, x, y, WIDE_PATCH // 2)
    h, w = patch.shape
    if cv2.absdiff(patch, after[top : top + h, left : left + w]).mean() < SAME_DIFF:
        return Verdict("same", x, y, 1.0)
    if patch.std() < FLAT_STD:
        return lost

    area, area_left, area_top = _window(after, x, y, SEARCH_RADIUS)
    scores = cv2.matchTemplate(area, patch, cv2.TM_CCOEFF_NORMED)
    _, best, _, (bx, by) = cv2.minMaxLoc(scores)
    # Blank out the winner's own neighborhood, then see what else looks like it.
    scores[max(0, by - h // 2) : by + h // 2, max(0, bx - w // 2) : bx + w // 2] = -1
    runner_up = float(scores.max())
    if best < MIN_SCORE or best - runner_up < MIN_LEAD:
        return lost
    return Verdict("moved", area_left + bx + (x - left), area_top + by + (y - top), best)


def visibly_different(a: Frame, b: Frame) -> bool:
    """Ignores compression noise and tiny changes such as a blinking caret."""
    if a.seq == b.seq:
        return False
    if (a.width, a.height) != (b.width, b.height):
        return True
    changed = np.count_nonzero(cv2.absdiff(a.gray(), b.gray()) > 16)
    return changed > a.width * a.height / 1000
