from __future__ import annotations

import sys
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from sendtoplc_condition_tree import (  # noqa: E402
    convert_root_group_to_none_of,
    is_none_of_pattern,
    none_of_condition_payloads,
)


def make_condition(class_name: str) -> dict[str, object]:
    return {
        "kind": "vision",
        "class_name": class_name,
        "detection_only": True,
        "window_sec": 3,
        "min_count": 1,
        "max_count": None,
        "min_area": None,
        "max_area": None,
        "area_unit": "px",
        "min_conf": None,
        "sector_mode": "aggregate",
    }


def make_leaf(class_name: str, *, negated: bool = False) -> dict[str, object]:
    return {
        "type": "condition",
        "condition": make_condition(class_name),
        "negated": negated,
        "node_id": f"{class_name}-{int(negated)}",
    }


class SendToPLCConditionTreeTests(unittest.TestCase):
    def test_and_negated_root_is_treated_as_none_of(self) -> None:
        tree = {
            "type": "group",
            "operator": "and",
            "negated": True,
            "children": [make_leaf("Mojadura"), make_leaf("Subdecapado"), make_leaf("Soldadura")],
            "node_id": "root",
        }

        self.assertTrue(is_none_of_pattern(tree))
        self.assertEqual(
            [condition["class_name"] for condition in none_of_condition_payloads(tree) or []],
            ["Mojadura", "Subdecapado", "Soldadura"],
        )

    def test_single_child_negated_root_is_not_promoted_to_none_of_pattern(self) -> None:
        tree = {
            "type": "group",
            "operator": "and",
            "negated": True,
            "children": [make_leaf("Mojadura")],
            "node_id": "root",
        }

        self.assertFalse(is_none_of_pattern(tree))

    def test_none_of_pattern_detects_canonical_root_not_or(self) -> None:
        tree = {
            "type": "group",
            "operator": "or",
            "negated": True,
            "children": [make_leaf("Mojadura"), make_leaf("Subdecapado"), make_leaf("Soldadura")],
            "node_id": "root",
        }

        self.assertTrue(is_none_of_pattern(tree))
        self.assertEqual(
            [condition["class_name"] for condition in none_of_condition_payloads(tree) or []],
            ["Mojadura", "Subdecapado", "Soldadura"],
        )

    def test_none_of_pattern_detects_legacy_not_each_and(self) -> None:
        tree = {
            "type": "group",
            "operator": "and",
            "negated": False,
            "children": [
                make_leaf("Mojadura", negated=True),
                make_leaf("Subdecapado", negated=True),
                make_leaf("Soldadura", negated=True),
            ],
            "node_id": "root",
        }

        self.assertTrue(is_none_of_pattern(tree))
        self.assertEqual(
            [condition["class_name"] for condition in none_of_condition_payloads(tree) or []],
            ["Mojadura", "Subdecapado", "Soldadura"],
        )

    def test_convert_root_group_to_none_of_creates_canonical_tree(self) -> None:
        original = {
            "type": "group",
            "operator": "and",
            "negated": False,
            "children": [make_leaf("Mojadura"), make_leaf("Subdecapado"), make_leaf("Soldadura")],
            "node_id": "root",
        }

        converted = convert_root_group_to_none_of(original)

        self.assertIsNotNone(converted)
        self.assertEqual(converted["operator"], "or")
        self.assertTrue(converted["negated"])
        self.assertTrue(is_none_of_pattern(converted))
        self.assertTrue(all(not bool(child.get("negated")) for child in converted["children"]))
        self.assertEqual(original["operator"], "and")
        self.assertFalse(bool(original["negated"]))

    def test_convert_root_group_to_none_of_rejects_negated_children(self) -> None:
        tree = {
            "type": "group",
            "operator": "and",
            "negated": False,
            "children": [make_leaf("Mojadura", negated=True), make_leaf("Subdecapado")],
            "node_id": "root",
        }

        self.assertIsNone(convert_root_group_to_none_of(tree))


if __name__ == "__main__":
    unittest.main()
