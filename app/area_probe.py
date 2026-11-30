from __future__ import annotations

import csv
import json
import math
import os
import time
from dataclasses import dataclass
from statistics import median
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

from area_utils import bbox_area_cm2


def _clamp01(value: float) -> float:
    return min(max(float(value), 0.0), 1.0)


def polygon_area_px(corners: list[tuple[float, float]] | tuple[tuple[float, float], ...]) -> float:
    pts = list(corners)
    if len(pts) < 3:
        return 0.0
    acc = 0.0
    for idx in range(len(pts)):
        x1, y1 = pts[idx]
        x2, y2 = pts[(idx + 1) % len(pts)]
        acc += float(x1) * float(y2) - float(x2) * float(y1)
    return abs(acc) * 0.5


def polygon_centroid_px(
    corners: list[tuple[float, float]] | tuple[tuple[float, float], ...]
) -> tuple[float, float]:
    pts = list(corners)
    if len(pts) < 3:
        if not pts:
            return 0.0, 0.0
        sx = sum(float(p[0]) for p in pts)
        sy = sum(float(p[1]) for p in pts)
        return sx / len(pts), sy / len(pts)

    signed_area = 0.0
    cx = 0.0
    cy = 0.0
    for idx in range(len(pts)):
        x0, y0 = float(pts[idx][0]), float(pts[idx][1])
        x1, y1 = float(pts[(idx + 1) % len(pts)][0]), float(pts[(idx + 1) % len(pts)][1])
        cross = x0 * y1 - x1 * y0
        signed_area += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross

    if abs(signed_area) < 1e-9:
        sx = sum(float(p[0]) for p in pts)
        sy = sum(float(p[1]) for p in pts)
        return sx / len(pts), sy / len(pts)

    signed_area *= 0.5
    cx /= 6.0 * signed_area
    cy /= 6.0 * signed_area
    return float(cx), float(cy)


def polygon_bbox_xyxy(
    corners: list[tuple[float, float]] | tuple[tuple[float, float], ...]
) -> tuple[float, float, float, float]:
    pts = list(corners)
    if not pts:
        return 0.0, 0.0, 0.0, 0.0
    xs = [float(p[0]) for p in pts]
    ys = [float(p[1]) for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def hit_test_corner(
    corners: list[tuple[float, float]] | tuple[tuple[float, float], ...],
    *,
    px: float,
    py: float,
    radius_px: float,
) -> int:
    r2 = float(radius_px) * float(radius_px)
    for idx, (cx, cy) in enumerate(corners):
        dx = float(px) - float(cx)
        dy = float(py) - float(cy)
        if dx * dx + dy * dy <= r2:
            return int(idx)
    return -1


def _point_in_polygon(px: float, py: float, pts: list[tuple[float, float]]) -> bool:
    if len(pts) < 3:
        return False
    inside = False
    j = len(pts) - 1
    x = float(px)
    y = float(py)
    for i in range(len(pts)):
        xi, yi = float(pts[i][0]), float(pts[i][1])
        xj, yj = float(pts[j][0]), float(pts[j][1])
        intersects = ((yi > y) != (yj > y)) and (
            x < ((xj - xi) * (y - yi) / max(1e-12, (yj - yi)) + xi)
        )
        if intersects:
            inside = not inside
        j = i
    return inside


def hit_test_inside(
    corners: list[tuple[float, float]] | tuple[tuple[float, float], ...],
    *,
    px: float,
    py: float,
) -> bool:
    return _point_in_polygon(float(px), float(py), list(corners))


def _distance_point_segment_sq(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
) -> float:
    abx = float(bx) - float(ax)
    aby = float(by) - float(ay)
    apx = float(px) - float(ax)
    apy = float(py) - float(ay)
    ab_len2 = abx * abx + aby * aby
    if ab_len2 <= 1e-12:
        return apx * apx + apy * apy
    t = (apx * abx + apy * aby) / ab_len2
    t = min(max(t, 0.0), 1.0)
    cx = float(ax) + t * abx
    cy = float(ay) + t * aby
    dx = float(px) - cx
    dy = float(py) - cy
    return dx * dx + dy * dy


def _point_near_polygon_edges(
    corners: list[tuple[float, float]] | tuple[tuple[float, float], ...],
    *,
    px: float,
    py: float,
    margin_px: float,
) -> bool:
    pts = list(corners)
    if len(pts) < 2:
        return False
    m2 = float(margin_px) * float(margin_px)
    for idx in range(len(pts)):
        ax, ay = pts[idx]
        bx, by = pts[(idx + 1) % len(pts)]
        if _distance_point_segment_sq(px, py, ax, ay, bx, by) <= m2:
            return True
    return False


def _idw_predict_norm(
    points: list[tuple[float, float, float]],
    *,
    target_x: float,
    target_y: float,
    power: float,
    k_neighbors: int,
    epsilon: float,
    exclude_idx: int | None = None,
) -> float | None:
    if not points:
        return None
    ranked: list[tuple[float, float]] = []
    tx = float(target_x)
    ty = float(target_y)
    eps = max(1e-12, float(epsilon))
    pwr = max(0.1, float(power))
    for idx, (x, y, factor) in enumerate(points):
        if exclude_idx is not None and int(idx) == int(exclude_idx):
            continue
        dx = float(x) - tx
        dy = float(y) - ty
        d2 = dx * dx + dy * dy
        if d2 <= eps * eps:
            return float(factor)
        dist = math.sqrt(d2)
        ranked.append((dist, float(factor)))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0])
    k = int(k_neighbors) if int(k_neighbors) > 0 else len(ranked)
    use = ranked[: min(len(ranked), k)]
    w_sum = 0.0
    wf_sum = 0.0
    for dist, factor in use:
        w = 1.0 / max(eps, dist) ** pwr
        w_sum += w
        wf_sum += w * factor
    if w_sum <= 1e-12:
        return None
    return wf_sum / w_sum


def _extract_idw_points(profile: dict) -> list[tuple[float, float, float]]:
    out: list[tuple[float, float, float]] = []
    raw_samples = profile.get("samples")
    samples: list[dict] = []
    if isinstance(raw_samples, list):
        samples = [s for s in raw_samples if isinstance(s, dict)]
    elif isinstance(raw_samples, dict):
        points = raw_samples.get("points")
        if isinstance(points, list):
            samples = [s for s in points if isinstance(s, dict)]

    frame_ref = profile.get("frame_ref") if isinstance(profile.get("frame_ref"), dict) else {}
    ref_w = float(frame_ref.get("width", 0.0) or 0.0)
    ref_h = float(frame_ref.get("height", 0.0) or 0.0)

    for sample in samples:
        try:
            if "x_norm" in sample and "y_norm" in sample:
                xn = _clamp01(float(sample.get("x_norm", 0.0)))
                yn = _clamp01(float(sample.get("y_norm", 0.0)))
            else:
                xp = float(sample.get("x_px", 0.0))
                yp = float(sample.get("y_px", 0.0))
                if ref_w <= 0.0 or ref_h <= 0.0:
                    continue
                xn = _clamp01(xp / ref_w)
                yn = _clamp01(yp / ref_h)
            factor = float(sample.get("factor", 1.0))
        except Exception:
            continue
        if factor <= 0.0:
            continue
        out.append((xn, yn, factor))
    return out


def evaluate_area_correction(
    profile: dict | None,
    y_px: float,
    frame_h: int | float,
    x_px: float | None = None,
    frame_w: int | float | None = None,
) -> float:
    if not isinstance(profile, dict):
        return 1.0

    model = str(profile.get("model") or "").strip().lower()
    method = str(profile.get("method") or "").strip().lower()

    if model == "idw_xy_norm" or method == "a4_corners":
        points = _extract_idw_points(profile)
        if points:
            idw_cfg = profile.get("idw") if isinstance(profile.get("idw"), dict) else {}
            power = float(idw_cfg.get("power", 2.0))
            k_neighbors = int(idw_cfg.get("k_neighbors", 8) or 8)
            epsilon = float(idw_cfg.get("epsilon", 1e-6))

            h = max(1.0, float(frame_h))
            w = float(frame_w) if frame_w is not None else 0.0
            if w <= 0.0:
                ref = profile.get("frame_ref") if isinstance(profile.get("frame_ref"), dict) else {}
                w = float(ref.get("width", 1.0) or 1.0)
            w = max(1.0, w)
            xn = 0.5 if x_px is None else _clamp01(float(x_px) / w)
            yn = _clamp01(float(y_px) / h)

            pred = _idw_predict_norm(
                points,
                target_x=xn,
                target_y=yn,
                power=power,
                k_neighbors=k_neighbors,
                epsilon=epsilon,
            )
            if pred is not None:
                try:
                    lo = float(idw_cfg.get("clamp_min", profile.get("clamp_min", 0.7)))
                    hi = float(idw_cfg.get("clamp_max", profile.get("clamp_max", 1.3)))
                except Exception:
                    lo, hi = 0.7, 1.3
                if hi < lo:
                    lo, hi = hi, lo
                return max(lo, min(hi, float(pred)))

    coeff = profile.get("coefficients")
    if not isinstance(coeff, dict):
        return 1.0
    try:
        a = float(coeff.get("a", 0.0))
        b = float(coeff.get("b", 0.0))
        c = float(coeff.get("c", 1.0))
    except Exception:
        return 1.0

    try:
        h = max(1.0, float(frame_h))
        yn = _clamp01(float(y_px) / h)
    except Exception:
        return 1.0

    val = (a * yn * yn) + (b * yn) + c
    try:
        lo = float(profile.get("clamp_min", 0.7))
        hi = float(profile.get("clamp_max", 1.3))
    except Exception:
        lo, hi = 0.7, 1.3
    if hi < lo:
        lo, hi = hi, lo
    return max(lo, min(hi, float(val)))


@dataclass
class ProbeMeasurement:
    timestamp: float
    shape: str
    size_px: float
    center_x_px: float
    center_y_px: float
    area_px: float
    area_cm2: float | None
    factor_top: float | None

    def to_csv_row(self) -> list[object]:
        return [
            f"{self.timestamp:.6f}",
            self.shape,
            f"{self.size_px:.2f}",
            f"{self.center_x_px:.2f}",
            f"{self.center_y_px:.2f}",
            f"{self.area_px:.4f}",
            "" if self.area_cm2 is None else f"{self.area_cm2:.6f}",
            "" if self.factor_top is None else f"{self.factor_top:.6f}",
        ]


@dataclass
class ProbeA4QuadSample:
    measurement: ProbeMeasurement
    corners_px: list[tuple[float, float]]
    sample_id: str
    created_ts: float


class AreaProbe:
    SHAPES = ("circle", "square", "ellipse", "a4")
    A4_LONG_CM = 30.0
    A4_SHORT_CM = 21.0
    A4_CM2 = A4_LONG_CM * A4_SHORT_CM
    A4_RATIO = A4_LONG_CM / A4_SHORT_CM

    def __init__(self, csv_path: str) -> None:
        self.csv_path = csv_path
        self.enabled = False
        self.frozen = False
        self.shape = "circle"
        self.size_px = 40.0
        self.min_size_px = 2.0
        self.max_size_px = 600.0
        self.ellipse_ratio = 0.65
        self.presets = (20.0, 40.0, 80.0)
        self._mouse_display_xy: tuple[float, float] | None = None
        self._frozen_frame_xy: tuple[float, float] | None = None
        self._font: ImageFont.ImageFont = ImageFont.load_default()
        self.last_measurement: ProbeMeasurement | None = None
        self.corrected_area_cm2: float | None = None
        self.correction_factor: float | None = None

        self.assistant_active = False
        self.assistant_method = "relative"
        self.assistant_phase = "reference"
        self.assistant_reference: list[ProbeMeasurement] = []
        self.assistant_curve: list[ProbeMeasurement] = []
        self.assistant_a4: list[ProbeA4QuadSample] = []
        self.assistant_a4_landscape = False
        self.assistant_a4_angle_deg = 0.0
        self.assistant_a4_angle_step_deg = 2.0
        self.assistant_a4_fill_alpha = 18
        self.assistant_a4_hover_idx = -1
        self.assistant_a4_hover_corner = -1
        self.assistant_a4_hover_handle = 0
        self.assistant_a4_hover_resize = 0
        self.assistant_a4_drag_idx = -1
        self.assistant_a4_drag_corner = -1
        self.assistant_a4_drag_mode = ""
        self.assistant_a4_drag_offset_px = (0.0, 0.0)
        self.assistant_a4_drag_moved = False
        self.assistant_a4_next_id = 1
        self.assistant_last_profile: dict | None = None
        self._feedback_until_ts = 0.0
        self._feedback_text = ""
        self._feedback_ok = True

    def _clear_hover_and_drag(self) -> None:
        self.assistant_a4_hover_idx = -1
        self.assistant_a4_hover_corner = -1
        self.assistant_a4_hover_handle = 0
        self.assistant_a4_hover_resize = 0
        self.assistant_a4_drag_idx = -1
        self.assistant_a4_drag_corner = -1
        self.assistant_a4_drag_mode = ""
        self.assistant_a4_drag_offset_px = (0.0, 0.0)
        self.assistant_a4_drag_moved = False

    def toggle_assistant(self) -> bool:
        if self.assistant_active:
            self.stop_assistant()
            return False
        self.start_assistant()
        return True

    def start_assistant(self) -> None:
        self.enabled = True
        self.frozen = False
        self._frozen_frame_xy = None
        self.assistant_active = True
        self.assistant_method = "a4"
        self.shape = "a4"
        self.assistant_phase = "reference"
        self.assistant_reference.clear()
        self.assistant_curve.clear()
        self.assistant_a4.clear()
        self.assistant_a4_angle_deg = 0.0
        self.assistant_a4_next_id = 1
        self._clear_hover_and_drag()
        self.assistant_last_profile = None

    def stop_assistant(self) -> None:
        self.assistant_active = False
        self.enabled = False
        self.frozen = False
        self._frozen_frame_xy = None
        self.last_measurement = None
        self.corrected_area_cm2 = None
        self.correction_factor = None
        self._clear_hover_and_drag()

    def reset_assistant(self) -> None:
        self.assistant_phase = "reference"
        self.assistant_reference.clear()
        self.assistant_curve.clear()
        self.assistant_a4.clear()
        self.assistant_a4_angle_deg = 0.0
        self.assistant_a4_next_id = 1
        self._clear_hover_and_drag()
        self.assistant_last_profile = None

    def undo_assistant_sample(self) -> int:
        if self.assistant_method == "a4":
            if self.assistant_a4:
                self.assistant_a4.pop()
            self._clear_hover_and_drag()
            return self.assistant_count
        if self.assistant_phase == "curve":
            if self.assistant_curve:
                self.assistant_curve.pop()
            elif self.assistant_reference:
                self.assistant_reference.pop()
        elif self.assistant_reference:
            self.assistant_reference.pop()
        return self.assistant_count

    def next_assistant_phase(self) -> str:
        if self.assistant_method == "a4":
            return self.assistant_phase
        self.assistant_phase = "curve" if self.assistant_phase == "reference" else "reference"
        return self.assistant_phase

    def toggle_assistant_method(self) -> str:
        self.assistant_method = "relative" if self.assistant_method == "a4" else "a4"
        if self.assistant_method == "a4":
            self.shape = "a4"
        return self.assistant_method

    def toggle_a4_orientation(self) -> bool:
        self.assistant_a4_landscape = not self.assistant_a4_landscape
        self.emit_feedback(
            "A4 horizontal" if self.assistant_a4_landscape else "A4 vertical",
            ok=True,
        )
        return self.assistant_a4_landscape

    def _rotate_quad(
        self,
        corners: list[tuple[float, float]],
        delta_deg: float,
    ) -> list[tuple[float, float]]:
        cx, cy = polygon_centroid_px(corners)
        t = math.radians(float(delta_deg))
        ct = math.cos(t)
        st = math.sin(t)
        out: list[tuple[float, float]] = []
        for x, y in corners:
            dx = float(x) - cx
            dy = float(y) - cy
            rx = (dx * ct) - (dy * st)
            ry = (dx * st) + (dy * ct)
            out.append((cx + rx, cy + ry))
        return out

    def rotate_hovered_a4_sample(
        self,
        direction: int,
        *,
        scale: float,
        frame_shape: tuple[int, int],
        step_multiplier: float = 1.0,
    ) -> bool:
        if not (self.assistant_active and self.assistant_method == "a4"):
            return False
        self._update_hover_state(scale=scale, frame_shape=frame_shape)
        idx = int(self.assistant_a4_hover_idx)
        if idx < 0 or idx >= len(self.assistant_a4):
            return False
        step = float(self.assistant_a4_angle_step_deg) * max(0.25, float(step_multiplier))
        delta = step if int(direction) >= 0 else -step
        sample = self.assistant_a4[idx]
        sample.corners_px = self._rotate_quad(sample.corners_px, delta)
        self.assistant_a4[idx] = sample
        self.assistant_a4_hover_resize = 0
        self.assistant_a4_hover_handle = 0
        self.emit_feedback(f"Muestra {idx + 1} rotada {delta:+.1f}deg", ok=True)
        return True

    def resize_hovered_a4_sample(
        self,
        wheel_steps: float,
        *,
        scale: float,
        frame_shape: tuple[int, int],
        fine: bool = False,
    ) -> bool:
        if not (self.assistant_active and self.assistant_method == "a4"):
            return False
        self._update_hover_state(scale=scale, frame_shape=frame_shape)
        idx = int(self.assistant_a4_hover_idx)
        if idx < 0 or idx >= len(self.assistant_a4):
            return False
        step = 0.02 if fine else 0.06
        factor = 1.0 + float(wheel_steps) * step
        factor = max(0.10, min(4.0, factor))

        sample = self.assistant_a4[idx]
        cx, cy = polygon_centroid_px(sample.corners_px)
        scaled = [
            (cx + (float(x) - cx) * factor, cy + (float(y) - cy) * factor)
            for x, y in sample.corners_px
        ]
        sample.corners_px = self._clamp_quad_to_frame(scaled, frame_shape)
        self.assistant_a4[idx] = sample
        self.assistant_a4_hover_handle = 0
        self.assistant_a4_hover_resize = 1
        self.emit_feedback(f"Muestra {idx + 1} escala x{factor:.2f}", ok=True)
        return True

    def get_a4_interaction_hint(self, *, scale: float, frame_shape: tuple[int, int]) -> str:
        if not (self.assistant_active and self.assistant_method == "a4"):
            return "none"
        self._update_hover_state(scale=scale, frame_shape=frame_shape)
        if self.assistant_a4_drag_mode == "corner":
            return "resize"
        if self.assistant_a4_drag_mode == "move":
            return "move"
        if self.assistant_a4_hover_corner >= 0:
            return "resize"
        if self.assistant_a4_hover_idx >= 0:
            return "move"
        return "none"

    def start_drag_hovered_a4_sample(
        self,
        *,
        scale: float,
        frame_shape: tuple[int, int],
    ) -> bool:
        if not (self.assistant_active and self.assistant_method == "a4"):
            return False
        self._update_hover_state(scale=scale, frame_shape=frame_shape)
        idx = int(self.assistant_a4_hover_idx)
        if idx < 0 or idx >= len(self.assistant_a4):
            return False
        point = self._resolve_frame_point(scale=scale, frame_shape=frame_shape)
        if point is None:
            return False

        self.assistant_a4_drag_idx = idx
        self.assistant_a4_drag_moved = False
        sample = self.assistant_a4[idx]
        if self.assistant_a4_hover_corner >= 0:
            self.assistant_a4_drag_mode = "corner"
            self.assistant_a4_drag_corner = int(self.assistant_a4_hover_corner)
            self.assistant_a4_drag_offset_px = (0.0, 0.0)
            self.assistant_a4_hover_resize = 1
        else:
            self.assistant_a4_drag_mode = "move"
            self.assistant_a4_drag_corner = -1
            cx, cy = polygon_centroid_px(sample.corners_px)
            self.assistant_a4_drag_offset_px = (cx - float(point[0]), cy - float(point[1]))
            self.assistant_a4_hover_resize = 0
        self.assistant_a4_hover_idx = idx
        self.assistant_a4_hover_handle = 0
        return True

    def _clamp_quad_to_frame(
        self,
        corners: list[tuple[float, float]],
        frame_shape: tuple[int, int],
    ) -> list[tuple[float, float]]:
        frame_h, frame_w = int(frame_shape[0]), int(frame_shape[1])
        max_x = max(0.0, float(frame_w - 1))
        max_y = max(0.0, float(frame_h - 1))
        return [
            (
                min(max(0.0, float(x)), max_x),
                min(max(0.0, float(y)), max_y),
            )
            for x, y in corners
        ]

    def drag_hovered_a4_sample(
        self,
        *,
        scale: float,
        frame_shape: tuple[int, int],
    ) -> bool:
        idx = int(self.assistant_a4_drag_idx)
        if idx < 0 or idx >= len(self.assistant_a4):
            return False
        point = self._resolve_frame_point(scale=scale, frame_shape=frame_shape)
        if point is None:
            return False

        sample = self.assistant_a4[idx]
        if self.assistant_a4_drag_mode == "corner" and self.assistant_a4_drag_corner >= 0:
            corners = list(sample.corners_px)
            cidx = int(self.assistant_a4_drag_corner)
            if cidx >= len(corners):
                return False
            nx = float(point[0])
            ny = float(point[1])
            ox, oy = corners[cidx]
            if abs(nx - float(ox)) > 0.05 or abs(ny - float(oy)) > 0.05:
                self.assistant_a4_drag_moved = True
            corners[cidx] = (nx, ny)
            sample.corners_px = self._clamp_quad_to_frame(corners, frame_shape)
            self.assistant_a4[idx] = sample
            self.assistant_a4_hover_idx = idx
            self.assistant_a4_hover_corner = cidx
            self.assistant_a4_hover_resize = 1
            return True

        if self.assistant_a4_drag_mode == "move":
            corners = list(sample.corners_px)
            cx, cy = polygon_centroid_px(corners)
            goal_x = float(point[0]) + float(self.assistant_a4_drag_offset_px[0])
            goal_y = float(point[1]) + float(self.assistant_a4_drag_offset_px[1])
            dx = goal_x - cx
            dy = goal_y - cy

            min_x, min_y, max_x, max_y = polygon_bbox_xyxy(corners)
            frame_h, frame_w = int(frame_shape[0]), int(frame_shape[1])
            dx = min(max(dx, -min_x), max(0.0, frame_w - 1.0) - max_x)
            dy = min(max(dy, -min_y), max(0.0, frame_h - 1.0) - max_y)
            if abs(dx) > 0.05 or abs(dy) > 0.05:
                self.assistant_a4_drag_moved = True
            moved = [(float(x) + dx, float(y) + dy) for x, y in corners]
            sample.corners_px = self._clamp_quad_to_frame(moved, frame_shape)
            self.assistant_a4[idx] = sample
            self.assistant_a4_hover_idx = idx
            self.assistant_a4_hover_corner = -1
            self.assistant_a4_hover_resize = 0
            return True

        return False

    def end_drag_a4_sample(self) -> tuple[bool, bool]:
        had_drag = self.assistant_a4_drag_idx >= 0
        moved = bool(self.assistant_a4_drag_moved)
        self.assistant_a4_drag_idx = -1
        self.assistant_a4_drag_corner = -1
        self.assistant_a4_drag_mode = ""
        self.assistant_a4_drag_offset_px = (0.0, 0.0)
        self.assistant_a4_drag_moved = False
        return had_drag, moved

    def handle_primary_click_for_assistant(
        self,
        *,
        scale: float,
        frame_shape: tuple[int, int],
    ) -> tuple[str, int, int]:
        if not self.assistant_active:
            return "none", len(self.assistant_reference), len(self.assistant_curve)
        if self.assistant_method != "a4":
            refs, curve = self.add_assistant_sample(scale=scale, frame_shape=frame_shape)
            return "sample", refs, curve

        self._update_hover_state(scale=scale, frame_shape=frame_shape)
        if self.assistant_a4_hover_idx >= 0:
            if self.start_drag_hovered_a4_sample(scale=scale, frame_shape=frame_shape):
                return "drag_start", 0, len(self.assistant_a4)

        refs, count = self.add_assistant_sample(scale=scale, frame_shape=frame_shape)
        return "sample", refs, count

    def emit_feedback(self, text: str, *, ok: bool = True, duration_sec: float = 0.65) -> None:
        self._feedback_text = str(text or "").strip()
        self._feedback_ok = bool(ok)
        self._feedback_until_ts = time.monotonic() + max(0.1, float(duration_sec))

    @property
    def assistant_count(self) -> int:
        if self.assistant_method == "a4":
            return len(self.assistant_a4)
        return len(self.assistant_reference) + len(self.assistant_curve)

    def _a4_half_extents(self, size: float, landscape: bool) -> tuple[float, float]:
        if landscape:
            return size * self.A4_RATIO, size
        return size, size * self.A4_RATIO

    def _a4_polygon_display(
        self,
        *,
        cx: float,
        cy: float,
        size_display: float,
        landscape: bool,
        angle_deg: float = 0.0,
    ) -> list[tuple[float, float]]:
        half_w, half_h = self._a4_half_extents(size_display, landscape)
        poly = [
            (cx - half_w, cy - half_h),
            (cx + half_w, cy - half_h),
            (cx + half_w, cy + half_h),
            (cx - half_w, cy + half_h),
        ]
        if abs(float(angle_deg)) <= 1e-9:
            return poly
        return self._rotate_quad(poly, float(angle_deg))

    def _default_a4_quad(
        self,
        *,
        cx: float,
        cy: float,
        size_px: float,
        landscape: bool,
    ) -> list[tuple[float, float]]:
        return self._a4_polygon_display(
            cx=float(cx),
            cy=float(cy),
            size_display=float(size_px),
            landscape=bool(landscape),
            angle_deg=0.0,
        )

    def add_assistant_sample(
        self,
        *,
        scale: float | None = None,
        frame_shape: tuple[int, int] | None = None,
    ) -> tuple[int, int]:
        m = self.last_measurement
        if m is None:
            return len(self.assistant_reference), len(self.assistant_curve)
        if m.area_cm2 is None or m.area_cm2 <= 0:
            return len(self.assistant_reference), len(self.assistant_curve)

        if self.assistant_method == "a4":
            cx = float(m.center_x_px)
            cy = float(m.center_y_px)
            if scale is not None and frame_shape is not None and float(scale) > 0:
                point = self._resolve_frame_point(scale=float(scale), frame_shape=frame_shape)
                if point is not None:
                    cx, cy = point
            corners = self._default_a4_quad(
                cx=float(cx),
                cy=float(cy),
                size_px=float(self.size_px),
                landscape=bool(self.assistant_a4_landscape),
            )
            if frame_shape is not None:
                corners = self._clamp_quad_to_frame(corners, frame_shape)
            sample = ProbeA4QuadSample(
                measurement=m,
                corners_px=list(corners),
                sample_id=f"A4-{self.assistant_a4_next_id}",
                created_ts=time.time(),
            )
            self.assistant_a4.append(sample)
            self.assistant_a4_next_id += 1
            self.emit_feedback("Muestra A4 anadida", ok=True)
            return 0, len(self.assistant_a4)

        if self.assistant_phase == "reference":
            self.assistant_reference.append(m)
        else:
            self.assistant_curve.append(m)
        self.emit_feedback("Muestra anadida", ok=True)
        return len(self.assistant_reference), len(self.assistant_curve)

    def build_assistant_profile(
        self,
        frame_h: int | float,
        frame_w: int | float | None = None,
        calibration: dict[str, float] | None = None,
    ) -> dict | None:
        if self.assistant_method == "a4":
            return self._build_assistant_profile_a4(frame_h, frame_w, calibration)
        return self._build_assistant_profile_relative(frame_h)

    def _build_assistant_profile_relative(self, frame_h: int | float) -> dict | None:
        refs = [m for m in self.assistant_reference if m.area_cm2 is not None and m.area_cm2 > 0]
        curve = [m for m in self.assistant_curve if m.area_cm2 is not None and m.area_cm2 > 0]
        if len(refs) < 3 or len(curve) < 6:
            return None

        baseline = sorted(float(m.area_cm2) for m in refs)[len(refs) // 2]
        h = max(1.0, float(frame_h))
        samples = refs + curve
        xy: list[tuple[float, float]] = []
        for m in samples:
            y_norm = _clamp01(float(m.center_y_px) / h)
            corr = baseline / float(m.area_cm2)
            xy.append((y_norm, corr))

        n = float(len(xy))
        s1 = sum(y for y, _ in xy)
        s2 = sum(y * y for y, _ in xy)
        s3 = sum(y * y * y for y, _ in xy)
        s4 = sum(y * y * y * y for y, _ in xy)
        t0 = sum(c for _, c in xy)
        t1 = sum(y * c for y, c in xy)
        t2 = sum(y * y * c for y, c in xy)

        mat = [
            [n, s1, s2, t0],
            [s1, s2, s3, t1],
            [s2, s3, s4, t2],
        ]
        try:
            c, b, a = self._solve_3x3(mat)
        except Exception:
            return None

        preds = [(a * y * y) + (b * y) + c for y, _ in xy]
        errs = [p - t for p, (_, t) in zip(preds, xy)]
        rmse = (sum(e * e for e in errs) / max(1, len(errs))) ** 0.5

        profile = {
            "version": 1,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "model": "quadratic_y_norm",
            "frame_height_ref": float(h),
            "baseline_cm2": float(baseline),
            "coefficients": {"a": float(a), "b": float(b), "c": float(c)},
            "clamp_min": 0.7,
            "clamp_max": 1.3,
            "samples": {
                "reference_count": len(refs),
                "curve_count": len(curve),
                "total_count": len(samples),
            },
            "fit": {"rmse": float(rmse)},
        }
        self.assistant_last_profile = profile
        return profile

    def _build_assistant_profile_a4(
        self,
        frame_h: int | float,
        frame_w: int | float | None,
        calibration: dict[str, float] | None,
    ) -> dict | None:
        if calibration is None or frame_w is None:
            return None

        h = max(1.0, float(frame_h))
        w = max(1.0, float(frame_w))
        sample_rows: list[dict[str, object]] = []
        points: list[tuple[float, float, float]] = []

        for sample in self.assistant_a4:
            corners = [(float(x), float(y)) for x, y in sample.corners_px]
            area_px = polygon_area_px(corners)
            if area_px <= 1e-9:
                continue
            cx, cy = polygon_centroid_px(corners)
            bbox = polygon_bbox_xyxy(corners)
            try:
                raw_cm2 = float(
                    bbox_area_cm2(
                        bbox_xyxy=bbox,
                        cy=float(cy),
                        calib=calibration,
                        area_px=float(area_px),
                    )
                )
            except Exception:
                continue
            if raw_cm2 <= 1e-9:
                continue

            factor = float(self.A4_CM2) / raw_cm2
            xn = _clamp01(float(cx) / w)
            yn = _clamp01(float(cy) / h)
            points.append((xn, yn, factor))
            sample_rows.append(
                {
                    "id": str(sample.sample_id),
                    "x_px": float(cx),
                    "y_px": float(cy),
                    "x_norm": float(xn),
                    "y_norm": float(yn),
                    "area_px": float(area_px),
                    "raw_cm2": float(raw_cm2),
                    "factor": float(factor),
                    "corners_px": [[float(x), float(y)] for x, y in corners],
                }
            )

        if len(sample_rows) < 6:
            return None

        power = 2.0
        k_neighbors = 8
        epsilon = 1e-6
        clamp_min = 0.7
        clamp_max = 1.3

        loo_diffs: list[float] = []
        loo_abs_pct: list[float] = []
        for idx, (xn, yn, factor) in enumerate(points):
            pred = _idw_predict_norm(
                points,
                target_x=xn,
                target_y=yn,
                power=power,
                k_neighbors=k_neighbors,
                epsilon=epsilon,
                exclude_idx=idx,
            )
            if pred is None:
                continue
            loo_diffs.append(float(pred) - float(factor))
            if abs(float(factor)) > 1e-9:
                loo_abs_pct.append(abs(float(pred) - float(factor)) / abs(float(factor)) * 100.0)

        rmse_factor = (
            (sum(d * d for d in loo_diffs) / max(1, len(loo_diffs))) ** 0.5
            if loo_diffs
            else 0.0
        )
        median_abs_pct = float(median(loo_abs_pct)) if loo_abs_pct else 0.0
        max_abs_pct = float(max(loo_abs_pct)) if loo_abs_pct else 0.0

        profile = {
            "version": 2,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "model": "idw_xy_norm",
            "method": "a4_corners",
            "frame_ref": {"width": float(w), "height": float(h)},
            "a4_target_cm2": float(self.A4_CM2),
            "idw": {
                "power": float(power),
                "k_neighbors": int(k_neighbors),
                "epsilon": float(epsilon),
                "clamp_min": float(clamp_min),
                "clamp_max": float(clamp_max),
            },
            "clamp_min": float(clamp_min),
            "clamp_max": float(clamp_max),
            "sample_count": int(len(sample_rows)),
            "samples": sample_rows,
            "fit": {
                "rmse_factor": float(rmse_factor),
                "median_abs_pct": float(median_abs_pct),
                "max_abs_pct": float(max_abs_pct),
            },
        }
        self.assistant_last_profile = profile
        return profile

    def _fit_quadratic(self, xy: list[tuple[float, float]]) -> tuple[float | None, float | None, float | None, float]:
        n = float(len(xy))
        s1 = sum(y for y, _ in xy)
        s2 = sum(y * y for y, _ in xy)
        s3 = sum(y * y * y for y, _ in xy)
        s4 = sum(y * y * y * y for y, _ in xy)
        t0 = sum(c for _, c in xy)
        t1 = sum(y * c for y, c in xy)
        t2 = sum(y * y * c for y, c in xy)
        mat = [
            [n, s1, s2, t0],
            [s1, s2, s3, t1],
            [s2, s3, s4, t2],
        ]
        try:
            c, b, a = self._solve_3x3(mat)
        except Exception:
            return None, None, None, 0.0
        preds = [(a * y * y) + (b * y) + c for y, _ in xy]
        errs = [p - t for p, (_, t) in zip(preds, xy)]
        rmse = (sum(e * e for e in errs) / max(1, len(errs))) ** 0.5
        return a, b, c, rmse

    @staticmethod
    def _solve_3x3(mat: list[list[float]]) -> tuple[float, float, float]:
        a = [[float(v) for v in row] for row in mat]
        for col in range(3):
            pivot = col
            for r in range(col + 1, 3):
                if abs(a[r][col]) > abs(a[pivot][col]):
                    pivot = r
            if abs(a[pivot][col]) < 1e-12:
                raise ValueError("singular")
            if pivot != col:
                a[col], a[pivot] = a[pivot], a[col]
            div = a[col][col]
            for k in range(col, 4):
                a[col][k] /= div
            for r in range(3):
                if r == col:
                    continue
                mul = a[r][col]
                for k in range(col, 4):
                    a[r][k] -= mul * a[col][k]
        return a[0][3], a[1][3], a[2][3]

    def save_profile_json(self, path: str, profile: dict) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(profile, fh, indent=2, ensure_ascii=False)

    def set_mouse_display(self, x: float, y: float) -> None:
        self._mouse_display_xy = (float(x), float(y))

    def cycle_shape(self) -> str:
        if self.assistant_active and self.assistant_method == "a4":
            self.shape = "a4"
            return self.shape
        idx = self.SHAPES.index(self.shape)
        self.shape = self.SHAPES[(idx + 1) % len(self.SHAPES)]
        return self.shape

    def set_preset(self, idx: int) -> float:
        if idx < 0 or idx >= len(self.presets):
            return self.size_px
        self.size_px = float(self.presets[idx])
        self._clamp_size()
        return self.size_px

    def adjust_size(self, wheel_steps: float, *, fine: bool = False) -> float:
        step = 1.0 if fine else 4.0
        self.size_px += float(wheel_steps) * step
        self._clamp_size()
        return self.size_px

    def toggle_freeze(self, *, scale: float, frame_shape: tuple[int, int]) -> bool:
        if not self.enabled:
            return False
        if self.frozen:
            self.frozen = False
            self._frozen_frame_xy = None
            return False
        point = self._resolve_frame_point(scale=scale, frame_shape=frame_shape)
        if point is None:
            return False
        self._frozen_frame_xy = point
        self.frozen = True
        return True

    def build_measurement(
        self,
        *,
        scale: float,
        frame_shape: tuple[int, int],
        calibration: dict[str, float] | None,
        correction_profile: dict | None = None,
    ) -> ProbeMeasurement | None:
        if not self.enabled:
            return None
        if scale <= 0:
            return None
        frame_h, frame_w = int(frame_shape[0]), int(frame_shape[1])
        if frame_h <= 0 or frame_w <= 0:
            return None

        point = self._resolve_frame_point(scale=scale, frame_shape=frame_shape)
        if point is None:
            return None
        cx, cy = point
        area_px, bbox = self._shape_area_and_bbox(cx, cy)

        area_cm2: float | None = None
        factor_top: float | None = None
        if calibration is not None:
            try:
                area_cm2 = float(
                    bbox_area_cm2(
                        bbox_xyxy=bbox,
                        cy=cy,
                        calib=calibration,
                        area_px=area_px,
                    )
                )
                ref_top = float(
                    bbox_area_cm2(
                        bbox_xyxy=bbox,
                        cy=0.0,
                        calib=calibration,
                        area_px=area_px,
                    )
                )
                if ref_top > 1e-9:
                    factor_top = area_cm2 / ref_top
                corr_factor = evaluate_area_correction(
                    correction_profile,
                    y_px=cy,
                    frame_h=frame_h,
                    x_px=cx,
                    frame_w=frame_w,
                )
                self.correction_factor = float(corr_factor)
                self.corrected_area_cm2 = area_cm2 * float(corr_factor)
            except Exception:
                area_cm2 = None
                factor_top = None
                self.corrected_area_cm2 = None
                self.correction_factor = None
        else:
            self.corrected_area_cm2 = None
            self.correction_factor = None

        measure = ProbeMeasurement(
            timestamp=time.time(),
            shape=self.shape,
            size_px=self.size_px,
            center_x_px=cx,
            center_y_px=cy,
            area_px=area_px,
            area_cm2=area_cm2,
            factor_top=factor_top,
        )
        self.last_measurement = measure
        return measure

    def draw_overlay(
        self,
        *,
        image: Image.Image,
        measurement: ProbeMeasurement,
        scale: float,
    ) -> Image.Image:
        if not self.enabled:
            return image

        base_rgba = image.convert("RGBA")
        overlay = Image.new("RGBA", base_rgba.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay, "RGBA")

        cx = measurement.center_x_px * scale
        cy = measurement.center_y_px * scale
        size = self.size_px * scale

        color = (255, 196, 0, 255)
        frozen_color = (0, 200, 255, 255)
        probe_color = frozen_color if self.frozen else color
        fill = (probe_color[0], probe_color[1], probe_color[2], 45)
        frame_h = max(1, int(round(image.height / max(scale, 1e-6))))
        frame_w = max(1, int(round(image.width / max(scale, 1e-6))))

        if self.assistant_active and self.assistant_method == "a4":
            self._update_hover_state(scale=scale, frame_shape=(frame_h, frame_w))

        suppress_live_probe = bool(
            self.assistant_active
            and self.assistant_method == "a4"
            and (self.assistant_a4_hover_idx >= 0 or self.assistant_a4_drag_idx >= 0)
        )

        bbox: tuple[float, float, float, float]
        if self.shape == "circle":
            bbox = (cx - size, cy - size, cx + size, cy + size)
        elif self.shape == "square":
            bbox = (cx - size, cy - size, cx + size, cy + size)
        elif self.shape == "a4":
            ghost_poly = self._a4_polygon_display(
                cx=float(cx),
                cy=float(cy),
                size_display=float(size),
                landscape=bool(self.assistant_a4_landscape),
                angle_deg=0.0,
            )
            bbox = polygon_bbox_xyxy(ghost_poly)
        else:
            ry = size * self.ellipse_ratio
            bbox = (cx - size, cy - ry, cx + size, cy + ry)

        if not suppress_live_probe:
            if self.shape in {"square", "a4"}:
                if self.shape == "a4":
                    poly = self._a4_polygon_display(
                        cx=float(cx),
                        cy=float(cy),
                        size_display=float(size),
                        landscape=bool(self.assistant_a4_landscape),
                        angle_deg=0.0,
                    )
                    draw.polygon(poly, outline=probe_color, fill=fill)
                else:
                    draw.rectangle(bbox, outline=probe_color, width=2, fill=fill)
            else:
                draw.ellipse(bbox, outline=probe_color, width=2, fill=fill)
            draw.line((cx - 8, cy, cx + 8, cy), fill=probe_color, width=2)
            draw.line((cx, cy - 8, cx, cy + 8), fill=probe_color, width=2)
        elif self._mouse_display_xy is not None:
            mx, my = self._mouse_display_xy
            draw.ellipse((mx - 3, my - 3, mx + 3, my + 3), fill=(255, 255, 255, 235))
            draw.line((mx - 10, my, mx + 10, my), fill=(255, 255, 255, 180), width=1)
            draw.line((mx, my - 10, mx, my + 10), fill=(255, 255, 255, 180), width=1)

        if self.assistant_active and self.assistant_method == "a4" and self.assistant_a4:
            for idx, sample in enumerate(self.assistant_a4):
                poly = [(float(x) * scale, float(y) * scale) for x, y in sample.corners_px]
                alpha = int(self.assistant_a4_fill_alpha)
                if idx == self.assistant_a4_hover_idx:
                    alpha = min(36, alpha + 6)
                draw.polygon(poly, outline=(255, 220, 40, 235), fill=(255, 210, 0, max(6, alpha)))

                tx, ty, _, _ = polygon_bbox_xyxy(poly)
                draw.rectangle((tx + 2, ty + 2, tx + 58, ty + 20), fill=(0, 0, 0, 170))
                draw.text((tx + 6, ty + 5), sample.sample_id, fill=(255, 255, 255, 245), font=self._font)

            if 0 <= self.assistant_a4_hover_idx < len(self.assistant_a4):
                hs = self.assistant_a4[self.assistant_a4_hover_idx]
                poly = [(float(x) * scale, float(y) * scale) for x, y in hs.corners_px]
                for cidx, (hx, hy) in enumerate(poly):
                    active = cidx == self.assistant_a4_hover_corner or (
                        self.assistant_a4_drag_idx == self.assistant_a4_hover_idx
                        and self.assistant_a4_drag_mode == "corner"
                        and cidx == self.assistant_a4_drag_corner
                    )
                    fill_col = (70, 140, 255, 235) if active else (0, 0, 0, 190)
                    draw.ellipse((hx - 11, hy - 11, hx + 11, hy + 11), fill=fill_col, outline=(255, 255, 255, 220), width=2)
                    draw.text((hx - 4, hy - 7), str(cidx + 1), fill=(255, 255, 255, 245), font=self._font)

                cxq, cyq = polygon_centroid_px(poly)
                draw.ellipse((cxq - 6, cyq - 6, cxq + 6, cyq + 6), fill=(0, 0, 0, 180), outline=(255, 255, 255, 220), width=1)

        lines = [
            f"AREA PROBE {'[FREEZE]' if self.frozen else '[LIVE]'}",
            f"shape={measurement.shape} size={measurement.size_px:.1f}px y={measurement.center_y_px:.1f}px",
            f"area_px={measurement.area_px:.2f}",
        ]
        if measurement.area_cm2 is None:
            lines.append("area_cm2=N/A (sin calibracion valida)")
        else:
            lines.append(f"area_cm2_raw={measurement.area_cm2:.4f}")
            if self.corrected_area_cm2 is not None and self.correction_factor is not None:
                lines.append(f"area_cm2_corr={self.corrected_area_cm2:.4f} (x{self.correction_factor:.4f})")
            if measurement.factor_top is not None:
                lines.append(f"factor_top_raw={measurement.factor_top:.4f}x")

        if self.assistant_active:
            if self.assistant_method == "a4":
                lines.extend(
                    [
                        "",
                        "ASISTENTE CALIBRACION ACTIVO [MODO A4-ESQUINAS]",
                        f"A4 orientacion={'HORIZONTAL' if self.assistant_a4_landscape else 'VERTICAL'}",
                        f"muestras a4={len(self.assistant_a4)}",
                        "Hover esquina: drag deforma | Hover interior: drag mueve",
                        "Rueda: escala muestra hover | Ctrl+Rueda: rota muestra hover",
                    ]
                )
            else:
                lines.extend(
                    [
                        "",
                        "ASISTENTE CALIBRACION ACTIVO [MODO RELATIVO]",
                        f"fase={'REFERENCIA' if self.assistant_phase == 'reference' else 'CURVA'}",
                        f"muestras ref={len(self.assistant_reference)} curva={len(self.assistant_curve)}",
                    ]
                )
        else:
            lines.extend(
                [
                    "P: asistente calibracion",
                    "Wheel:tamanio  Shift+Wheel:fino  Click der:forma  Click medio:freeze",
                    "Click izq:guardar CSV de muestras",
                ]
            )

        now = time.monotonic()
        if now <= self._feedback_until_ts and self._feedback_text:
            fb_color = (40, 200, 70, 220) if self._feedback_ok else (220, 70, 40, 220)
            draw.ellipse((cx - 16, cy - 16, cx + 16, cy + 16), outline=fb_color, width=3)
            by0 = max(8, image.height - 40)
            by1 = max(by0 + 24, image.height - 10)
            draw.rectangle((12, by0, 430, by1), fill=(0, 0, 0, 130))
            draw.text((20, by0 + 5), self._feedback_text, fill=(255, 255, 255, 255), font=self._font)

        self._draw_info_box(draw, lines, canvas_size=(image.width, image.height), avoid_rect=bbox)
        composed = Image.alpha_composite(base_rgba, overlay)
        return composed.convert("RGB")

    def save_last_measurement(self) -> str | None:
        if self.last_measurement is None:
            return None
        os.makedirs(os.path.dirname(self.csv_path), exist_ok=True)
        file_exists = os.path.exists(self.csv_path)
        with open(self.csv_path, "a", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            if not file_exists:
                writer.writerow(
                    [
                        "timestamp",
                        "shape",
                        "size_px",
                        "center_x_px",
                        "center_y_px",
                        "area_px",
                        "area_cm2",
                        "factor_top",
                    ]
                )
            writer.writerow(self.last_measurement.to_csv_row())
        return self.csv_path

    def _resolve_frame_point(self, *, scale: float, frame_shape: tuple[int, int]) -> tuple[float, float] | None:
        frame_h, frame_w = int(frame_shape[0]), int(frame_shape[1])
        if self.frozen and self._frozen_frame_xy is not None:
            x, y = self._frozen_frame_xy
        else:
            if self._mouse_display_xy is None:
                return None
            dx, dy = self._mouse_display_xy
            x = dx / max(scale, 1e-6)
            y = dy / max(scale, 1e-6)
        x = min(max(0.0, float(x)), max(0.0, frame_w - 1.0))
        y = min(max(0.0, float(y)), max(0.0, frame_h - 1.0))
        return x, y

    def _shape_area_and_bbox(self, cx: float, cy: float) -> tuple[float, tuple[float, float, float, float]]:
        if self.shape == "circle":
            radius = self.size_px
            area_px = math.pi * radius * radius
            return area_px, (cx - radius, cy - radius, cx + radius, cy + radius)
        if self.shape == "square":
            half = self.size_px
            side = half * 2.0
            area_px = side * side
            return area_px, (cx - half, cy - half, cx + half, cy + half)
        if self.shape == "a4":
            if self.assistant_a4_landscape:
                half_w = self.size_px * self.A4_RATIO
                half_h = self.size_px
            else:
                half_w = self.size_px
                half_h = self.size_px * self.A4_RATIO
            area_px = (half_w * 2.0) * (half_h * 2.0)
            return area_px, (cx - half_w, cy - half_h, cx + half_w, cy + half_h)
        rx = self.size_px
        ry = self.size_px * self.ellipse_ratio
        area_px = math.pi * rx * ry
        return area_px, (cx - rx, cy - ry, cx + rx, cy + ry)

    def _update_hover_state(self, *, scale: float, frame_shape: tuple[int, int]) -> None:
        self.assistant_a4_hover_idx = -1
        self.assistant_a4_hover_corner = -1
        self.assistant_a4_hover_handle = 0
        self.assistant_a4_hover_resize = 0
        if not (self.assistant_active and self.assistant_method == "a4" and self.assistant_a4):
            return

        if self.assistant_a4_drag_idx >= 0:
            if self.assistant_a4_drag_idx < len(self.assistant_a4):
                self.assistant_a4_hover_idx = int(self.assistant_a4_drag_idx)
                if self.assistant_a4_drag_mode == "corner":
                    self.assistant_a4_hover_corner = int(self.assistant_a4_drag_corner)
                    self.assistant_a4_hover_resize = 1
            return

        point = self._resolve_frame_point(scale=scale, frame_shape=frame_shape)
        if point is None:
            return
        mx, my = point

        corner_radius = 14.0 / max(scale, 1e-6)
        for idx in range(len(self.assistant_a4) - 1, -1, -1):
            sample = self.assistant_a4[idx]
            cidx = hit_test_corner(sample.corners_px, px=mx, py=my, radius_px=corner_radius)
            if cidx >= 0:
                self.assistant_a4_hover_idx = idx
                self.assistant_a4_hover_corner = cidx
                self.assistant_a4_hover_resize = 1
                return

        for idx in range(len(self.assistant_a4) - 1, -1, -1):
            sample = self.assistant_a4[idx]
            if hit_test_inside(sample.corners_px, px=mx, py=my):
                self.assistant_a4_hover_idx = idx
                return

        near_margin = 10.0 / max(scale, 1e-6)
        for idx in range(len(self.assistant_a4) - 1, -1, -1):
            sample = self.assistant_a4[idx]
            if _point_near_polygon_edges(sample.corners_px, px=mx, py=my, margin_px=near_margin):
                self.assistant_a4_hover_idx = idx
                return

    def _draw_info_box(
        self,
        draw: ImageDraw.ImageDraw,
        lines: list[str],
        *,
        canvas_size: tuple[int, int] | None = None,
        avoid_rect: tuple[float, float, float, float] | None = None,
    ) -> None:
        x = 12
        y = 12
        padding_x = 8
        padding_y = 6
        line_h = 16

        widths = []
        for line in lines:
            bbox = draw.textbbox((0, 0), line, font=self._font)
            widths.append(max(0, bbox[2] - bbox[0]))
        box_w = max(widths) + padding_x * 2 if widths else 260
        box_h = len(lines) * line_h + padding_y * 2

        if canvas_size is not None and avoid_rect is not None:
            cw, ch = int(canvas_size[0]), int(canvas_size[1])
            candidates = [
                (12, 12),
                (max(12, cw - box_w - 12), 12),
                (12, max(12, ch - box_h - 12)),
                (max(12, cw - box_w - 12), max(12, ch - box_h - 12)),
            ]

            def _intersects(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
                ax1, ay1, ax2, ay2 = a
                bx1, by1, bx2, by2 = b
                return not (ax2 < bx1 or bx2 < ax1 or ay2 < by1 or by2 < ay1)

            probe_rect = (
                float(min(avoid_rect[0], avoid_rect[2])),
                float(min(avoid_rect[1], avoid_rect[3])),
                float(max(avoid_rect[0], avoid_rect[2])),
                float(max(avoid_rect[1], avoid_rect[3])),
            )
            chosen = candidates[0]
            for cx, cy in candidates:
                info_rect = (float(cx), float(cy), float(cx + box_w), float(cy + box_h))
                if not _intersects(info_rect, probe_rect):
                    chosen = (cx, cy)
                    break
            x, y = chosen

        draw.rectangle((x, y, x + box_w, y + box_h), fill=(0, 0, 0, 35))

        ty = y + padding_y
        for line in lines:
            draw.text((x + padding_x, ty), line, fill=(255, 255, 255, 255), font=self._font)
            ty += line_h

    def _clamp_size(self) -> None:
        self.size_px = min(max(self.size_px, self.min_size_px), self.max_size_px)
