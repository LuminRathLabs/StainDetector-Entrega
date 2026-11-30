from __future__ import annotations

import math

CALIBRATION_REQUIRED_KEYS = (
    "cam_height_cm",
    "visible_len_cm",
    "row_near_px",
    "row_far_px",
    "a4_dist_cm",
    "a4_real_cm",
    "a4_px",
)

DEFAULT_CALIBRATION = {
    "cam_height_cm": 110.0,
    "visible_len_cm": 105.0,
    "row_near_px": 320.0,
    "row_far_px": 980.0,
    "a4_dist_cm": 50.0,
    "a4_real_cm": 29.7,
    "a4_px": 400.0,
}

AREA_MODE_OFF = "off"
AREA_MODE_PX = "px"
AREA_MODE_CM2 = "cm2"
AREA_MODE_BOTH = "both"
AREA_MODE_INHERIT = "inherit"
_AREA_MODE_ALLOWED = {AREA_MODE_OFF, AREA_MODE_PX, AREA_MODE_CM2, AREA_MODE_BOTH, AREA_MODE_INHERIT}
AREA_MODE_DISPLAY = {
    AREA_MODE_OFF: "Sin etiqueta",
    AREA_MODE_PX: "px^2",
    AREA_MODE_CM2: "cm^2",
    AREA_MODE_BOTH: "px^2 + cm^2",
    AREA_MODE_INHERIT: "Heredar",
}
AREA_MODE_FROM_DISPLAY = {label: key for key, label in AREA_MODE_DISPLAY.items()}

AREA_MODE_CHOICES_GLOBAL = [AREA_MODE_DISPLAY[k] for k in (AREA_MODE_OFF, AREA_MODE_PX, AREA_MODE_CM2, AREA_MODE_BOTH)]
AREA_MODE_CHOICES_CLASS = [AREA_MODE_DISPLAY[k] for k in (AREA_MODE_INHERIT, AREA_MODE_OFF, AREA_MODE_PX, AREA_MODE_CM2)]

AREA_CM2_TO_M2_THRESHOLD = 100.0


def coerce_area_mode(value: object, default: str = AREA_MODE_CM2) -> str:
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return default
        if raw in AREA_MODE_FROM_DISPLAY:
            return AREA_MODE_FROM_DISPLAY[raw]
        key = raw.lower()
        if key in _AREA_MODE_ALLOWED:
            return key
        for label, mode in AREA_MODE_FROM_DISPLAY.items():
            if label.lower() == key:
                return mode
        compact = key.replace(" ", "")
        compact = compact.replace("^2", "2").replace("Â²", "2")
        compact = "".join(ch for ch in compact if ch.isascii() and (ch.isalnum() or ch in {"+", "_", "-"}))
        if compact in {"off", "none", "sinetiqueta", "sin_etiqueta", "sin-etiqueta"}:
            return AREA_MODE_OFF
        if compact in {"inherit", "heredar"}:
            return AREA_MODE_INHERIT
        if compact in {"px2", "px"}:
            return AREA_MODE_PX
        if compact in {"cm2", "cm"}:
            return AREA_MODE_CM2
        if compact in {"both", "px2+cm2", "px2+cm", "px+cm2", "px+cm"}:
            return AREA_MODE_BOTH
    if isinstance(value, bool):
        return AREA_MODE_CM2 if value else AREA_MODE_OFF
    return default


def area_enabled_from_value(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if value is None:
        return False
    if isinstance(value, str):
        key = value.strip().lower()
        if key in {"true", "1", "yes", "on"}:
            return True
        if key in {"false", "0", "no", "off"}:
            return False
    mode = coerce_area_mode(value, AREA_MODE_OFF)
    if mode == AREA_MODE_INHERIT:
        return False
    return mode != AREA_MODE_OFF


def resolve_area_mode(value: object, global_mode: str) -> str:
    mode = coerce_area_mode(value, AREA_MODE_INHERIT)
    if mode == AREA_MODE_INHERIT:
        return global_mode
    return mode


def format_area_cm_value(area_cm2: float) -> str:
    if area_cm2 >= AREA_CM2_TO_M2_THRESHOLD:
        area_m2 = area_cm2 / 10000.0
        return f"/[{area_m2:.2f} m^2]"
    return f"/[{area_cm2:.1f} cm^2]"


def normalize_calibration(raw: dict | None) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    normalized: dict[str, float] = {}
    for key in CALIBRATION_REQUIRED_KEYS:
        value = raw.get(key)
        if value is None:
            return None
        try:
            normalized[key] = float(value)
        except (TypeError, ValueError):
            return None
    return normalized


def bbox_area_cm2(
    bbox_xyxy: list[float] | tuple[float, float, float, float],
    cy: float,
    calib: dict[str, float],
    area_px: float | None = None,
    *,
    details: dict | None = None,
) -> float:
    x1, y1, x2, y2 = [float(v) for v in bbox_xyxy]
    width = max(0.0, x2 - x1)
    height = max(0.0, y2 - y1)
    px_area = area_px
    if px_area is None:
        px_area = width * height

    y0 = float(calib["row_near_px"])
    y1p = float(calib["row_far_px"])
    denom = float(y1p - y0)
    if abs(denom) < 1e-6:
        raise ValueError("Calibracion invalida: row_far_px y row_near_px son iguales")

    t = (float(cy) - y0) / denom
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0

    x_cm = t * float(calib["visible_len_cm"])

    cam_height = float(calib["cam_height_cm"])
    distance = math.sqrt(cam_height * cam_height + x_cm * x_cm)

    a4_px = float(calib["a4_px"])
    a4_dist = float(calib["a4_dist_cm"])
    a4_real = float(calib["a4_real_cm"])
    if abs(a4_real) < 1e-6 or abs(a4_px) < 1e-6:
        raise ValueError("Calibracion invalida: a4_real_cm o a4_px nulos")

    f_px = (a4_px * a4_dist) / a4_real
    cm_per_px = distance / f_px
    area_cm2 = px_area * (cm_per_px ** 2)

    if details is not None:
        details["t"] = t
        details["x_cm"] = x_cm
        details["distance_cm"] = distance
        details["cm_per_px"] = cm_per_px
        details["area_px"] = px_area

    return area_cm2
