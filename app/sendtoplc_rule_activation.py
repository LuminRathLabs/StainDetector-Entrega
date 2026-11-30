from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping


CandidateToken = tuple[str, tuple, int | float]


@dataclass
class RuleEvalCandidateContext:
    candidates: list[CandidateToken] = field(default_factory=list)
    _candidate_keys: set[CandidateToken] = field(default_factory=set)

    def checkpoint(self) -> int:
        return len(self.candidates)

    def rollback(self, size: int) -> None:
        while len(self.candidates) > size:
            token = self.candidates.pop()
            self._candidate_keys.discard(token)

    def _add_candidate(self, kind: str, key: tuple, value: int | float) -> None:
        token: CandidateToken = (kind, key, value)
        if token in self._candidate_keys:
            return
        self._candidate_keys.add(token)
        self.candidates.append(token)

    def add_temporal_candidate(self, key: tuple, anchor_ts: float) -> None:
        self._add_candidate("temporal", key, float(anchor_ts))

    def add_activation_candidate(self, key: tuple[str, str], activation_seq: int) -> None:
        self._add_candidate("activation", key, int(activation_seq))


def make_activation_condition_key(owner_rule_id: object, node_id: object) -> tuple[str, str] | None:
    owner = str(owner_rule_id or "").strip()
    node = str(node_id or "").strip()
    if not owner or not node:
        return None
    return owner, node


def find_latest_unconsumed_activation(
    target_rule_ids: list[str],
    last_activation_seq_by_rule: Mapping[str, int],
    consumed_seq: int,
) -> tuple[str, int] | None:
    best_rule_id = ""
    best_seq = 0
    for target_rule_id in target_rule_ids:
        rid = str(target_rule_id or "").strip()
        if not rid:
            continue
        seq = int(last_activation_seq_by_rule.get(rid, 0) or 0)
        if seq > consumed_seq and seq > best_seq:
            best_rule_id = rid
            best_seq = seq
    if not best_rule_id or best_seq <= consumed_seq:
        return None
    return best_rule_id, best_seq
