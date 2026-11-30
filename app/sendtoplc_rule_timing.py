from __future__ import annotations


def apply_deactivation_hold(
    raw_match: bool,
    *,
    trigger_mode: str,
    hold_sec: float,
    now: float,
    rule_id: str,
    hold_until_by_rule: dict[str, float],
) -> bool:
    mode = str(trigger_mode or "level").strip().lower()
    hold_value = max(0.0, float(hold_sec or 0.0))

    if not rule_id or mode != "level" or hold_value <= 0.0:
        if rule_id:
            hold_until_by_rule.pop(rule_id, None)
        return bool(raw_match)

    if raw_match:
        hold_until_by_rule[rule_id] = now + hold_value
        return True

    until = float(hold_until_by_rule.get(rule_id, 0.0) or 0.0)
    if now < until:
        return True

    hold_until_by_rule.pop(rule_id, None)
    return False
