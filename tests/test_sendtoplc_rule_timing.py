from __future__ import annotations

import sys
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from sendtoplc_rule_timing import apply_deactivation_hold  # noqa: E402


class SendToPLCRuleTimingTests(unittest.TestCase):
    def test_level_rule_stays_active_until_hold_expires(self) -> None:
        hold_until_by_rule: dict[str, float] = {}

        self.assertTrue(
            apply_deactivation_hold(
                True,
                trigger_mode="level",
                hold_sec=2.0,
                now=10.0,
                rule_id="r1",
                hold_until_by_rule=hold_until_by_rule,
            )
        )
        self.assertTrue(
            apply_deactivation_hold(
                False,
                trigger_mode="level",
                hold_sec=2.0,
                now=11.5,
                rule_id="r1",
                hold_until_by_rule=hold_until_by_rule,
            )
        )
        self.assertFalse(
            apply_deactivation_hold(
                False,
                trigger_mode="level",
                hold_sec=2.0,
                now=12.1,
                rule_id="r1",
                hold_until_by_rule=hold_until_by_rule,
            )
        )

    def test_level_rule_without_hold_turns_off_immediately(self) -> None:
        hold_until_by_rule: dict[str, float] = {}

        self.assertFalse(
            apply_deactivation_hold(
                False,
                trigger_mode="level",
                hold_sec=0.0,
                now=10.0,
                rule_id="r1",
                hold_until_by_rule=hold_until_by_rule,
            )
        )

    def test_edge_rule_ignores_deactivation_hold(self) -> None:
        hold_until_by_rule: dict[str, float] = {}

        self.assertTrue(
            apply_deactivation_hold(
                True,
                trigger_mode="edge",
                hold_sec=2.0,
                now=10.0,
                rule_id="r1",
                hold_until_by_rule=hold_until_by_rule,
            )
        )
        self.assertFalse(
            apply_deactivation_hold(
                False,
                trigger_mode="edge",
                hold_sec=2.0,
                now=10.2,
                rule_id="r1",
                hold_until_by_rule=hold_until_by_rule,
            )
        )

    def test_level_rule_clears_stale_hold_when_disabled_by_mode(self) -> None:
        hold_until_by_rule: dict[str, float] = {"r1": 99.0}

        self.assertFalse(
            apply_deactivation_hold(
                False,
                trigger_mode="edge",
                hold_sec=2.0,
                now=10.0,
                rule_id="r1",
                hold_until_by_rule=hold_until_by_rule,
            )
        )
        self.assertNotIn("r1", hold_until_by_rule)


if __name__ == "__main__":
    unittest.main()
