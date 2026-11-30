from __future__ import annotations

import sys
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from calibration_profile_refs import (  # noqa: E402
    CALIBRATION_SOURCE_KEY,
    apply_profile_own_calibration_fields,
    clear_deleted_calibration_source_refs,
    resolve_profile_calibration_source_id,
)


class CalibrationProfileRefsTests(unittest.TestCase):
    def test_resolve_profile_calibration_source_uses_other_profile_when_valid(self) -> None:
        resolved = resolve_profile_calibration_source_id(
            "perfil_a",
            {CALIBRATION_SOURCE_KEY: "perfil_b"},
            known_profile_ids={"perfil_a", "perfil_b"},
        )

        self.assertEqual(resolved, "perfil_b")

    def test_resolve_profile_calibration_source_falls_back_to_self_when_missing(self) -> None:
        resolved = resolve_profile_calibration_source_id(
            "perfil_a",
            {CALIBRATION_SOURCE_KEY: "perfil_inexistente"},
            known_profile_ids={"perfil_a", "perfil_b"},
        )

        self.assertEqual(resolved, "perfil_a")

    def test_apply_profile_own_calibration_fields_preserves_owned_bundle(self) -> None:
        target_settings = {
            "conf": 0.12,
            "calibration": {"cam_height_cm": 999.0},
            "area_correction_profile": {"fit": {"rmse": 9.9}},
        }
        own_settings = {
            "calibration": {"cam_height_cm": 110.0},
            "area_correction_profile": None,
            CALIBRATION_SOURCE_KEY: "perfil_fuente",
        }

        result = apply_profile_own_calibration_fields(
            "perfil_a",
            target_settings,
            own_settings,
            known_profile_ids={"perfil_a", "perfil_fuente"},
        )

        self.assertEqual(result["conf"], 0.12)
        self.assertEqual(result["calibration"], {"cam_height_cm": 110.0})
        self.assertIsNone(result["area_correction_profile"])
        self.assertEqual(result[CALIBRATION_SOURCE_KEY], "perfil_fuente")

    def test_clear_deleted_calibration_source_refs_detaches_dependents(self) -> None:
        updated, changed = clear_deleted_calibration_source_refs(
            {
                "perfil_a": {CALIBRATION_SOURCE_KEY: "perfil_b", "conf": 0.1},
                "perfil_c": {CALIBRATION_SOURCE_KEY: "perfil_c"},
                "perfil_d": {},
            },
            "perfil_b",
        )

        self.assertEqual(changed, ["perfil_a"])
        self.assertNotIn(CALIBRATION_SOURCE_KEY, updated["perfil_a"])
        self.assertNotIn(CALIBRATION_SOURCE_KEY, updated["perfil_c"])
        self.assertEqual(updated["perfil_d"], {})


if __name__ == "__main__":
    unittest.main()
