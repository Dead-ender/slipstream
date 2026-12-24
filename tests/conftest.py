import cv2
import numpy as np
import pytest

from slipstream.config import Config
from slipstream.state import Frame


def make_frame(seq=1, img=None, scale=1.0):
    if img is None:
        img = np.full((40, 64), 200, np.uint8)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
    assert ok
    return Frame(seq, seq, img.shape[1], img.shape[0], scale, buf.tobytes())


@pytest.fixture
def cfg():
    return Config(api_key="sk-test-not-a-real-key", model="gpt-6-luna")
