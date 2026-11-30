from __future__ import annotations

import sys
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from sendToPLC_service import PLCPreset, ProfileManager  # noqa: E402


class SendToPLCPlcPresetsTests(unittest.TestCase):
    def test_from_payload_generates_id_when_missing(self) -> None:
        payload = {
            "preset_id": None,
            "name": "PLC nuevo",
            "description": "Alta manual",
            "ip": "192.168.0.10",
            "rack": 0,
            "slot": 2,
        }

        preset = PLCPreset.from_payload(payload)

        self.assertTrue(preset.preset_id)
        self.assertNotEqual(preset.preset_id, "None")

    def test_upsert_does_not_overwrite_when_new_or_duplicated(self) -> None:
        manager = ProfileManager(None)

        created = manager.upsert_plc_preset(
            {
                "preset_id": None,
                "name": "PLC A",
                "description": "Nuevo",
                "ip": "192.168.0.10",
                "rack": 0,
                "slot": 2,
                "area": "M",
                "db_number": None,
                "default_byte": 0,
                "default_bit": 0,
            }
        )
        duplicated = manager.upsert_plc_preset(
            {
                "preset_id": "",
                "name": "PLC A (copia)",
                "description": "Duplicado",
                "ip": "192.168.0.11",
                "rack": 0,
                "slot": 2,
                "area": "M",
                "db_number": None,
                "default_byte": 0,
                "default_bit": 0,
            }
        )

        presets = manager.list_plc_presets()

        self.assertNotEqual(created.preset_id, duplicated.preset_id)
        self.assertEqual({preset["name"] for preset in presets}, {"PLC A", "PLC A (copia)"})
        self.assertNotIn("None", {preset["preset_id"] for preset in presets})


if __name__ == "__main__":
    unittest.main()
