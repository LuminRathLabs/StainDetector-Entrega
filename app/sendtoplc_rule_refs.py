from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Iterable, Mapping


@dataclass(frozen=True)
class RuleReferenceCatalog:
    names_by_id: dict[str, str]
    duplicated_names: frozenset[str]


def _coerce_rule_id_name(rule: object) -> tuple[str, str]:
    if isinstance(rule, Mapping):
        return str(rule.get("rule_id", "") or "").strip(), str(rule.get("name", "") or "").strip()
    return (
        str(getattr(rule, "rule_id", "") or "").strip(),
        str(getattr(rule, "name", "") or "").strip(),
    )


def short_rule_id(rule_id: object, *, length: int = 6) -> str:
    text = str(rule_id or "").strip()
    if not text:
        return "?"
    return text[: max(1, int(length or 1))]


def build_rule_reference_catalog(rules: Iterable[object]) -> RuleReferenceCatalog:
    names_by_id: dict[str, str] = {}
    names: list[str] = []
    for rule in rules:
        rule_id, name = _coerce_rule_id_name(rule)
        if not rule_id:
            continue
        names_by_id[rule_id] = name
        if name:
            names.append(name)
    duplicates = frozenset(name for name, count in Counter(names).items() if count > 1)
    return RuleReferenceCatalog(names_by_id=names_by_id, duplicated_names=duplicates)


def get_rule_reference_label(
    rule_id: object,
    catalog: RuleReferenceCatalog | None = None,
    *,
    missing_prefix: str = "Regla eliminada",
) -> str:
    rid = str(rule_id or "").strip()
    if not rid:
        return missing_prefix
    if catalog is not None:
        name = str(catalog.names_by_id.get(rid, "") or "").strip()
        if name:
            if name in catalog.duplicated_names:
                return f"{name} [{short_rule_id(rid)}]"
            return name
    return f"{missing_prefix} [{short_rule_id(rid)}]"


def get_condition_rule_label(
    condition: Mapping[str, object] | None,
    catalog: RuleReferenceCatalog | None = None,
    *,
    prefer_alias: bool = True,
    missing_prefix: str = "Regla eliminada",
) -> str:
    payload = condition if isinstance(condition, Mapping) else {}
    alias = str(payload.get("label", "") or "").strip()
    if prefer_alias and alias:
        return alias

    raw_rule_id = payload.get("rule_id") or payload.get("target_rule_id")
    if isinstance(raw_rule_id, list):
        labels = [
            get_rule_reference_label(item, catalog, missing_prefix=missing_prefix)
            for item in raw_rule_id
            if str(item or "").strip()
        ]
        if labels:
            return ", ".join(labels)
        return missing_prefix

    return get_rule_reference_label(raw_rule_id, catalog, missing_prefix=missing_prefix)
