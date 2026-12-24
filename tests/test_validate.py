import itertools
import statistics
import time

import cv2
import numpy as np
import pytest

from slipstream.validate import check_target

from .conftest import make_frame

H, W = 830, 1280
seqs = itertools.count(1)


def screen(*buttons, noise=()):
    """White page with labelled buttons centered at (x, y)."""
    img = np.full((H, W), 245, np.uint8)
    for x, y, text in buttons:
        cv2.rectangle(img, (x - 60, y - 18), (x + 60, y + 18), 90, -1)
        cv2.putText(img, text, (x - 40, y + 7), cv2.FONT_HERSHEY_SIMPLEX, 0.7, 255, 2)
    for x, y in noise:
        cv2.rectangle(img, (x, y), (x + 200, y + 100), 30, -1)
    return make_frame(next(seqs), img)


def test_same():
    v = check_target(screen((400, 300, "Save")), screen((400, 300, "Save")), 400, 300)
    assert (v.status, v.x, v.y) == ("same", 400, 300)


def test_moved_80px_returns_new_point():
    v = check_target(screen((400, 300, "Save")), screen((400, 380, "Save")), 400, 300)
    assert v.status == "moved"
    assert abs(v.x - 400) <= 2 and abs(v.y - 380) <= 2


def test_off_center_click_keeps_its_offset_when_moved():
    v = check_target(screen((400, 300, "Save")), screen((470, 300, "Save")), 385, 305)
    assert v.status == "moved"
    assert abs(v.x - 455) <= 2 and abs(v.y - 305) <= 2


def test_removed_is_lost():
    assert check_target(screen((400, 300, "Save")), screen(), 400, 300).status == "lost"


def test_replaced_by_another_button_is_lost():
    before, after = screen((400, 300, "Save")), screen((400, 300, "Wipe"))
    assert check_target(before, after, 400, 300).status == "lost"


def test_flat_patch_moved_is_lost():
    before, after = screen(), screen(noise=[(320, 260)])
    assert check_target(before, after, 400, 300).status == "lost"


def test_two_identical_candidates_is_lost():
    before = screen((400, 300, "Save"))
    after = screen((400, 400, "Save"), (400, 200, "Save"))
    assert check_target(before, after, 400, 300).status == "lost"


def test_change_elsewhere_is_same():
    before = screen((400, 300, "Save"))
    after = screen((400, 300, "Save"), noise=[(800, 600)])
    assert check_target(before, after, 400, 300).status == "same"


@pytest.mark.parametrize("x,y", [(0, 0), (W - 1, H - 1), (3, 500)])
def test_target_at_screen_edge(x, y):
    a, b = screen((400, 300, "Save")), screen((400, 300, "Save"))
    assert check_target(a, b, x, y).status == "same"


def test_point_outside_the_frame_is_lost():
    f = screen()
    assert check_target(f, f, W + 5, 10).status == "lost"


def test_resized_screen_is_lost():
    small = make_frame(next(seqs), np.full((400, 600), 245, np.uint8))
    assert check_target(screen(), small, 100, 100).status == "lost"


def test_under_10ms():
    a, b = screen((400, 300, "Save")), screen((400, 380, "Save"))
    times = []
    for _ in range(50):
        t = time.perf_counter()
        check_target(a, b, 400, 300)
        times.append(time.perf_counter() - t)
    assert statistics.median(times) < 0.010
