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
LOCAL_DIFF = 30.0  # mean difference in some 8x8 area that means different content, such as other text
CONTEXT_W, CONTEXT_H = 1000, 48  # the row around the target, which tells identical buttons apart
CONTEXT_CHANGED = 0.01  # share of the row that may differ


@dataclass(frozen=True)
class Verdict:
    status: Literal["same", "moved", "lost"]
    x: int
    y: int
    score: float


def _window(img: np.ndarray, x: int, y: int, half_w: int, half_h: int) -> tuple[np.ndarray, int, int]:
    """The rectangle around (x, y), clipped to the image, and its top-left corner."""
    h, w = img.shape
    left, top = max(0, x - half_w), max(0, y - half_h)
    return img[top : min(h, y + half_h), left : min(w, x + half_w)], left, top


def _local_diff(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return cv2.blur(cv2.absdiff(a, b), (8, 8))


def _looks_same(a: np.ndarray, b: np.ndarray) -> bool:
    return cv2.absdiff(a, b).mean() < SAME_DIFF and _local_diff(a, b).max() < LOCAL_DIFF


def _same_row(a: np.ndarray, b: np.ndarray) -> bool:
    return (_local_diff(a, b) > LOCAL_DIFF).mean() < CONTEXT_CHANGED


def _find(after: np.ndarray, template: np.ndarray, x: int, y: int) -> tuple[int, int, float] | None:
    """Where the template now is, near (x, y), if there is exactly one good place."""
    h, w = template.shape
    area, area_left, area_top = _window(after, x, y, SEARCH_RADIUS + w // 2, SEARCH_RADIUS)
    if area.shape[0] < h or area.shape[1] < w:
        return None
    scores = cv2.matchTemplate(area, template, cv2.TM_CCOEFF_NORMED)
    _, best, _, (bx, by) = cv2.minMaxLoc(scores)
    # Blank out the winner's own neighborhood, then see what else looks like it.
    scores[max(0, by - h // 2) : by + h // 2, max(0, bx - w // 2) : bx + w // 2] = -1
    if best < MIN_SCORE or best - float(scores.max()) < MIN_LEAD:
        return None
    return area_left + bx, area_top + by, best


def check_target(seen: Frame, now: Frame, x: int, y: int) -> Verdict:
    lost = Verdict("lost", x, y, 0.0)
    if not (0 <= x < seen.width and 0 <= y < seen.height):
        return lost
    if (seen.width, seen.height) != (now.width, now.height):
        return lost
    if seen.seq == now.seq:
        return Verdict("same", x, y, 1.0)
    before, after = seen.gray(), now.gray()

    patch, left, top = _window(before, x, y, PATCH // 2, PATCH // 2)
    if patch.std() < FLAT_STD:
        patch, left, top = _window(before, x, y, WIDE_PATCH // 2, WIDE_PATCH // 2)
    h, w = patch.shape
    if _looks_same(patch, after[top : top + h, left : left + w]):
        row, row_left, row_top = _window(before, x, y, CONTEXT_W // 2, CONTEXT_H // 2)
        rh, rw = row.shape
        if _same_row(row, after[row_top : row_top + rh, row_left : row_left + rw]):
            return Verdict("same", x, y, 1.0)
        # Same-looking button, different surroundings: it may now belong to another row.
        found = _find(after, row, x, y)
        if found is None or not _same_row(row, after[found[1] : found[1] + rh, found[0] : found[0] + rw]):
            return lost
        return Verdict("moved", found[0] + (x - row_left), found[1] + (y - row_top), found[2])
    if patch.std() < FLAT_STD:
        return lost
    found = _find(after, patch, x, y)
    if found is None or not _looks_same(patch, after[found[1] : found[1] + h, found[0] : found[0] + w]):
        return lost
    return Verdict("moved", found[0] + (x - left), found[1] + (y - top), found[2])


def visibly_different(a: Frame, b: Frame) -> bool:
    """Ignores compression noise and tiny changes such as a blinking caret."""
    if a.seq == b.seq:
        return False
    if (a.width, a.height) != (b.width, b.height):
        return True
    changed = np.count_nonzero(cv2.absdiff(a.gray(), b.gray()) > 16)
    return changed > a.width * a.height / 1000
