from __future__ import annotations

import sys
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import tkinter as tk  # noqa: E402

from sendToPLC_service import _PlcPresetsDialog  # noqa: E402


class _StubPLCService:
    def __init__(self) -> None:
        self._presets = [
            {
                "preset_id": "factory_default",
                "name": "PLC principal",
                "description": "Preset inicial",
                "ip": "192.0.2.10",
                "rack": 0,
                "slot": 2,
                "area": "M",
                "db_number": None,
                "default_byte": 0,
                "default_bit": 0,
            }
        ]

    def list_plc_presets(self) -> list[dict[str, object]]:
        return [dict(item) for item in self._presets]


class SendToPLCPlcPresetsDialogTests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk no disponible en este entorno: {exc}")
        self.root.withdraw()
        self.dialog = _PlcPresetsDialog(self.root, _StubPLCService())
        self.dialog.window.update_idletasks()

    def tearDown(self) -> None:
        if hasattr(self, "dialog") and self.dialog.window.winfo_exists():
            self.dialog.window.destroy()
        if hasattr(self, "root") and self.root.winfo_exists():
            self.root.destroy()

    def test_new_adds_draft_row_immediately(self) -> None:
        initial_count = len(self.dialog.tree_presets.get_children(""))

        self.dialog._on_new()

        current_id = self.dialog._current_id
        self.assertIsNotNone(current_id)
        self.assertTrue(self.dialog._is_draft_preset_id(current_id))
        self.assertEqual(len(self.dialog.tree_presets.get_children("")), initial_count + 1)
        self.assertEqual(
            tuple(self.dialog.tree_presets.item(current_id, "values")),
            ("Nuevo preset", ""),
        )

    def test_duplicate_adds_draft_row_immediately(self) -> None:
        self.dialog._select_preset("factory_default")
        initial_count = len(self.dialog.tree_presets.get_children(""))

        self.dialog._on_duplicate()

        current_id = self.dialog._current_id
        self.assertIsNotNone(current_id)
        self.assertTrue(self.dialog._is_draft_preset_id(current_id))
        self.assertEqual(len(self.dialog.tree_presets.get_children("")), initial_count + 1)
        self.assertEqual(
            tuple(self.dialog.tree_presets.item(current_id, "values")),
            ("PLC principal (copia)", "192.0.2.10"),
        )


if __name__ == "__main__":
    unittest.main()
