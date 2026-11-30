from __future__ import annotations

from dataclasses import dataclass


EMA_KEEP_FACTOR = 0.65
EMA_SAMPLE_FACTOR = 0.35
OVERLOAD_RATIO = 0.92
RECOVERY_RATIO = 1.08
OVERLOAD_STREAK_LIMIT = 2
RECOVERY_STREAK_LIMIT = 3
MIN_TARGET_FPS = 5
MIN_DET_STRIDE = 1
MAX_AUTO_SKIP_STRIDE = 6


@dataclass(frozen=True)
class AutoSkipSnapshot:
    enabled: bool
    target_fps: int
    base_det_stride: int
    effective_det_stride: int
    fps_ema: float | None
    overload_streak: int
    recovery_streak: int
    dynamic_skipped_total: int
    saturated: bool


class AutoSkipController:
    def __init__(self) -> None:
        self.enabled = False
        self.target_fps = 25
        self.base_det_stride = 1
        self.effective_det_stride = 1
        self.fps_ema: float | None = None
        self.overload_streak = 0
        self.recovery_streak = 0
        self.dynamic_skipped_total = 0
        self.saturated = False

    def reset(self, enabled: bool, target_fps: int, base_det_stride: int) -> None:
        self.enabled = bool(enabled)
        self.target_fps = max(MIN_TARGET_FPS, int(target_fps))
        self.base_det_stride = max(MIN_DET_STRIDE, int(base_det_stride))
        self.effective_det_stride = self.base_det_stride
        self.fps_ema = None
        self.overload_streak = 0
        self.recovery_streak = 0
        self.dynamic_skipped_total = 0
        self.saturated = False

    def update_sample(self, fps_sample: float) -> AutoSkipSnapshot:
        sample = max(0.0, float(fps_sample))
        if self.fps_ema is None:
            self.fps_ema = sample
        else:
            self.fps_ema = (EMA_KEEP_FACTOR * self.fps_ema) + (EMA_SAMPLE_FACTOR * sample)

        if not self.enabled:
            self.overload_streak = 0
            self.recovery_streak = 0
            self.saturated = False
            return self.snapshot()

        overload_threshold = float(self.target_fps) * OVERLOAD_RATIO
        recovery_threshold = float(self.target_fps) * RECOVERY_RATIO

        if self.fps_ema < overload_threshold:
            self.overload_streak += 1
            self.recovery_streak = 0
        elif self.fps_ema > recovery_threshold:
            self.recovery_streak += 1
            self.overload_streak = 0
        else:
            self.overload_streak = 0
            self.recovery_streak = 0

        if (
            self.overload_streak >= OVERLOAD_STREAK_LIMIT
            and self.effective_det_stride < MAX_AUTO_SKIP_STRIDE
        ):
            self.effective_det_stride += 1
            self.overload_streak = 0
            self.recovery_streak = 0
        elif (
            self.recovery_streak >= RECOVERY_STREAK_LIMIT
            and self.effective_det_stride > self.base_det_stride
        ):
            self.effective_det_stride -= 1
            self.overload_streak = 0
            self.recovery_streak = 0

        self.saturated = (
            self.enabled
            and self.effective_det_stride >= MAX_AUTO_SKIP_STRIDE
            and self.fps_ema < float(self.target_fps)
        )
        return self.snapshot()

    def get_effective_stride(self) -> int:
        return int(self.effective_det_stride)

    def register_dynamic_skip(self) -> None:
        if self.enabled and self.effective_det_stride > self.base_det_stride:
            self.dynamic_skipped_total += 1

    def snapshot(self) -> AutoSkipSnapshot:
        return AutoSkipSnapshot(
            enabled=bool(self.enabled),
            target_fps=int(self.target_fps),
            base_det_stride=int(self.base_det_stride),
            effective_det_stride=int(self.effective_det_stride),
            fps_ema=float(self.fps_ema) if self.fps_ema is not None else None,
            overload_streak=int(self.overload_streak),
            recovery_streak=int(self.recovery_streak),
            dynamic_skipped_total=int(self.dynamic_skipped_total),
            saturated=bool(self.saturated),
        )


def format_auto_skip_status(snapshot: AutoSkipSnapshot | None) -> str:
    if snapshot is None or not snapshot.enabled:
        return "Auto-skip: Off"
    if snapshot.saturated:
        return "Auto-skip: Al limite"
    if snapshot.effective_det_stride > snapshot.base_det_stride:
        return "Auto-skip: Activo"
    return "Auto-skip: Listo"
