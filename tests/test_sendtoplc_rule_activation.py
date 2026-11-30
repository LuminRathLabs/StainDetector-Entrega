from __future__ import annotations

import sys
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from sendtoplc_rule_activation import (  # noqa: E402
    RuleEvalCandidateContext,
    find_latest_unconsumed_activation,
    make_activation_condition_key,
)


class SendToPLCRuleActivationTests(unittest.TestCase):
    def test_context_rolls_back_temporal_and_activation_candidates(self) -> None:
        ctx = RuleEvalCandidateContext()
        checkpoint = ctx.checkpoint()
        ctx.add_temporal_candidate(("rule_a", "node_1"), 12.5)
        ctx.add_activation_candidate(("rule_b", "node_2"), 7)

        self.assertEqual(len(ctx.candidates), 2)

        ctx.rollback(checkpoint)

        self.assertEqual(ctx.candidates, [])

    def test_make_activation_condition_key_requires_owner_and_node(self) -> None:
        self.assertEqual(
            make_activation_condition_key("owner_rule", "node_1"),
            ("owner_rule", "node_1"),
        )
        self.assertIsNone(make_activation_condition_key("", "node_1"))
        self.assertIsNone(make_activation_condition_key("owner_rule", ""))

    def test_find_latest_unconsumed_activation_picks_newest_rule_event(self) -> None:
        candidate = find_latest_unconsumed_activation(
            ["rule_a", "rule_b", "rule_c"],
            {
                "rule_a": 2,
                "rule_b": 9,
                "rule_c": 5,
            },
            consumed_seq=4,
        )

        self.assertEqual(candidate, ("rule_b", 9))

    def test_find_latest_unconsumed_activation_returns_none_when_all_are_consumed(self) -> None:
        candidate = find_latest_unconsumed_activation(
            ["rule_a", "rule_b"],
            {
                "rule_a": 2,
                "rule_b": 4,
            },
            consumed_seq=4,
        )

        self.assertIsNone(candidate)


if __name__ == "__main__":
    unittest.main()
