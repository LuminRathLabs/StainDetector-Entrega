from __future__ import annotations

import sys
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from sendtoplc_rule_refs import (  # noqa: E402
    build_rule_reference_catalog,
    get_condition_rule_label,
    get_rule_reference_label,
)


class SendToPLCRuleRefsTests(unittest.TestCase):
    def test_unique_name_is_shown_without_suffix(self) -> None:
        catalog = build_rule_reference_catalog(
            [
                {"rule_id": "49e0b34d77144693975e9b4628030581", "name": "Si_Mojadura"},
                {"rule_id": "8bc103d4f49f48dd8bb69974b0412794", "name": "Si_Subdecapado_Ligero"},
            ]
        )

        self.assertEqual(
            get_rule_reference_label("49e0b34d77144693975e9b4628030581", catalog),
            "Si_Mojadura",
        )

    def test_duplicated_name_adds_short_suffix(self) -> None:
        catalog = build_rule_reference_catalog(
            [
                {"rule_id": "49e0b34d77144693975e9b4628030581", "name": "Enviar_Alarma"},
                {"rule_id": "8bc103d4f49f48dd8bb69974b0412794", "name": "Enviar_Alarma"},
            ]
        )

        self.assertEqual(
            get_rule_reference_label("8bc103d4f49f48dd8bb69974b0412794", catalog),
            "Enviar_Alarma [8bc103]",
        )

    def test_missing_rule_falls_back_to_deleted_label(self) -> None:
        catalog = build_rule_reference_catalog([])

        self.assertEqual(
            get_rule_reference_label("49e0b34d77144693975e9b4628030581", catalog),
            "Regla eliminada [49e0b3]",
        )

    def test_condition_alias_is_only_used_when_requested(self) -> None:
        catalog = build_rule_reference_catalog(
            [
                {"rule_id": "49e0b34d77144693975e9b4628030581", "name": "Si_Mojadura"},
            ]
        )
        condition = {
            "kind": "rule",
            "rule_id": "49e0b34d77144693975e9b4628030581",
            "label": "Alias manual",
        }

        self.assertEqual(
            get_condition_rule_label(condition, catalog, prefer_alias=True),
            "Alias manual",
        )
        self.assertEqual(
            get_condition_rule_label(condition, catalog, prefer_alias=False),
            "Si_Mojadura",
        )


if __name__ == "__main__":
    unittest.main()
