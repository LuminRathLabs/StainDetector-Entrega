from __future__ import annotations

import sys
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from auto_skip_controller import (  # noqa: E402
    AutoSkipController,
    AutoSkipSnapshot,
    format_auto_skip_status,
)


class AutoSkipControllerTests(unittest.TestCase):
    def test_disabled_keeps_base_stride_and_ignores_skip_counter(self) -> None:
        controller = AutoSkipController()
        controller.reset(enabled=False, target_fps=25, base_det_stride=2)

        snapshot = controller.update_sample(8.0)
        controller.register_dynamic_skip()

        self.assertFalse(snapshot.enabled)
        self.assertEqual(controller.get_effective_stride(), 2)
        self.assertEqual(controller.snapshot().dynamic_skipped_total, 0)

    def test_overload_raises_stride_until_max(self) -> None:
        controller = AutoSkipController()
        controller.reset(enabled=True, target_fps=25, base_det_stride=1)

        snapshots = [controller.update_sample(0.0) for _ in range(10)]

        self.assertEqual(snapshots[1].effective_det_stride, 2)
        self.assertEqual(snapshots[3].effective_det_stride, 3)
        self.assertEqual(snapshots[5].effective_det_stride, 4)
        self.assertEqual(snapshots[7].effective_det_stride, 5)
        self.assertEqual(snapshots[9].effective_det_stride, 6)

    def test_recovery_drops_stride_back_to_base(self) -> None:
        controller = AutoSkipController()
        controller.reset(enabled=True, target_fps=25, base_det_stride=1)

        for _ in range(10):
            controller.update_sample(0.0)
        self.assertEqual(controller.get_effective_stride(), 6)

        for _ in range(15):
            snapshot = controller.update_sample(100.0)

        self.assertEqual(snapshot.effective_det_stride, 1)
        self.assertFalse(snapshot.saturated)

    def test_manual_floor_is_preserved_during_recovery(self) -> None:
        controller = AutoSkipController()
        controller.reset(enabled=True, target_fps=25, base_det_stride=3)

        for _ in range(10):
            controller.update_sample(0.0)
        self.assertEqual(controller.get_effective_stride(), 6)

        for _ in range(15):
            snapshot = controller.update_sample(100.0)

        self.assertEqual(snapshot.effective_det_stride, 3)

    def test_saturation_marks_snapshot_when_max_stride_is_still_not_enough(self) -> None:
        controller = AutoSkipController()
        controller.reset(enabled=True, target_fps=25, base_det_stride=1)

        for _ in range(10):
            snapshot = controller.update_sample(0.0)

        self.assertTrue(snapshot.saturated)
        self.assertEqual(snapshot.effective_det_stride, 6)

    def test_format_auto_skip_status_matches_expected_labels(self) -> None:
        self.assertEqual(format_auto_skip_status(None), "Auto-skip: Off")
        self.assertEqual(
            format_auto_skip_status(
                AutoSkipSnapshot(
                    enabled=True,
                    target_fps=25,
                    base_det_stride=1,
                    effective_det_stride=1,
                    fps_ema=24.0,
                    overload_streak=0,
                    recovery_streak=0,
                    dynamic_skipped_total=0,
                    saturated=False,
                )
            ),
            "Auto-skip: Listo",
        )
        self.assertEqual(
            format_auto_skip_status(
                AutoSkipSnapshot(
                    enabled=True,
                    target_fps=25,
                    base_det_stride=1,
                    effective_det_stride=3,
                    fps_ema=17.0,
                    overload_streak=1,
                    recovery_streak=0,
                    dynamic_skipped_total=12,
                    saturated=False,
                )
            ),
            "Auto-skip: Activo",
        )
        self.assertEqual(
            format_auto_skip_status(
                AutoSkipSnapshot(
                    enabled=True,
                    target_fps=25,
                    base_det_stride=1,
                    effective_det_stride=6,
                    fps_ema=12.0,
                    overload_streak=0,
                    recovery_streak=0,
                    dynamic_skipped_total=27,
                    saturated=True,
                )
            ),
            "Auto-skip: Al limite",
        )


if __name__ == "__main__":
    unittest.main()
