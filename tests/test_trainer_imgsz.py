from __future__ import annotations

import sys
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from trainer_gui import (  # noqa: E402
    _coerce_train_imgsz_for_mode,
    _format_train_imgsz,
    _resolve_ultralytics_train_imgsz,
)


class TrainerImgszTests(unittest.TestCase):
    def test_square_imgsz_stays_scalar(self) -> None:
        self.assertEqual(_coerce_train_imgsz_for_mode(1279, rect=False), 1280)

    def test_rect_imgsz_keeps_height_width_pair(self) -> None:
        self.assertEqual(_coerce_train_imgsz_for_mode([1080, 1920], rect=True), [1088, 1920])

    def test_rect_mode_promotes_legacy_scalar_to_square_pair(self) -> None:
        self.assertEqual(_coerce_train_imgsz_for_mode(1280, rect=True), [1280, 1280])

    def test_format_train_imgsz_uses_width_x_height(self) -> None:
        self.assertEqual(_format_train_imgsz([1088, 1920]), "1920 x 1088")

    def test_ultralytics_rect_uses_longest_side_and_fixed_shape(self) -> None:
        self.assertEqual(
            _resolve_ultralytics_train_imgsz([1080, 1920], rect=True),
            (1920, (1088, 1920)),
        )


if __name__ == "__main__":
    unittest.main()
