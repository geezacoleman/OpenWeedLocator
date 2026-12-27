"""Offline tests for vegetation-index algorithms in utils/algorithms.py."""

import sys
import warnings
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from utils.algorithms import maxg


def _solid(bgr):
    return np.full((4, 4, 3), bgr, dtype=np.uint8)


class TestMaxg:
    def test_green_frame_is_bright(self):
        out = maxg(_solid((0, 255, 0)))
        assert out.dtype == np.uint8
        assert out.max() == 255

    def test_red_frame_is_not_vegetation(self):
        # Regression: dividing by a negative maximum flipped a purely
        # red (non-green) frame to 255, i.e. maximum vegetation response.
        out = maxg(_solid((0, 0, 255)))
        assert out.max() == 0

    def test_black_frame_no_divide_by_zero(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            out = maxg(_solid((0, 0, 0)))
        assert out.max() == 0

    def test_mixed_frame_scales_to_peak(self):
        img = _solid((0, 0, 255))
        img[0, 0] = (0, 255, 0)
        out = maxg(img)
        assert out[0, 0] == 255
        assert out[1, 1] == 0
