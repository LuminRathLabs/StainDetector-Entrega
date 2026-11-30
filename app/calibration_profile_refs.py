from __future__ import annotations

import copy
from typing import Any, Mapping


CALIBRATION_SOURCE_KEY = "calibration_source_profile_id"


def normalize_calibration_source_id(
    profile_id: str,
    raw_source_id: object,
    *,
    known_profile_ids: set[str] | None = None,
) -> str:
    source_id = str(raw_source_id or "").strip()
    if not profile_id or not source_id or source_id == profile_id:
        return ""
    if known_profile_ids is not None and source_id not in known_profile_ids:
        return ""
    return source_id


def get_profile_calibration_source_id(
    profile_id: str,
    settings: Mapping[str, Any] | None,
    *,
    known_profile_ids: set[str] | None = None,
) -> str:
    raw_source_id = ""
    if isinstance(settings, Mapping):
        raw_source_id = settings.get(CALIBRATION_SOURCE_KEY, "")
    return normalize_calibration_source_id(
        profile_id,
        raw_source_id,
        known_profile_ids=known_profile_ids,
    )


def resolve_profile_calibration_source_id(
    profile_id: str,
    settings: Mapping[str, Any] | None,
    *,
    known_profile_ids: set[str] | None = None,
) -> str:
    source_id = get_profile_calibration_source_id(
        profile_id,
        settings,
        known_profile_ids=known_profile_ids,
    )
    return source_id or profile_id


def apply_profile_own_calibration_fields(
    profile_id: str,
    target_settings: Mapping[str, Any] | None,
    own_settings: Mapping[str, Any] | None,
    *,
    known_profile_ids: set[str] | None = None,
) -> dict[str, Any]:
    result = dict(target_settings or {})
    result.pop("calibration", None)
    result.pop("area_correction_profile", None)
    result.pop(CALIBRATION_SOURCE_KEY, None)

    if not isinstance(own_settings, Mapping):
        return result

    if "calibration" in own_settings:
        result["calibration"] = copy.deepcopy(own_settings.get("calibration"))
    if "area_correction_profile" in own_settings:
        result["area_correction_profile"] = copy.deepcopy(
            own_settings.get("area_correction_profile")
        )

    source_id = get_profile_calibration_source_id(
        profile_id,
        own_settings,
        known_profile_ids=known_profile_ids,
    )
    if source_id:
        result[CALIBRATION_SOURCE_KEY] = source_id
    return result


def clear_deleted_calibration_source_refs(
    settings_by_profile_id: Mapping[str, Mapping[str, Any] | None],
    deleted_profile_id: str,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    updated: dict[str, dict[str, Any]] = {}
    changed: list[str] = []
    known_profile_ids = {pid for pid in settings_by_profile_id if pid != deleted_profile_id}

    for profile_id, settings in settings_by_profile_id.items():
        copied = copy.deepcopy(dict(settings or {}))
        raw_source_id = str(copied.get(CALIBRATION_SOURCE_KEY, "") or "").strip()
        if raw_source_id == deleted_profile_id:
            copied.pop(CALIBRATION_SOURCE_KEY, None)
            changed.append(profile_id)
        else:
            normalized = normalize_calibration_source_id(
                profile_id,
                raw_source_id,
                known_profile_ids=known_profile_ids,
            )
            if normalized:
                copied[CALIBRATION_SOURCE_KEY] = normalized
            else:
                copied.pop(CALIBRATION_SOURCE_KEY, None)
        updated[profile_id] = copied

    return updated, changed
