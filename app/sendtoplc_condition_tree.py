from __future__ import annotations

import copy


def _is_condition_node(node: object) -> bool:
    return isinstance(node, dict) and str(node.get("type", "")).strip().lower() in {"condition", "leaf"} and isinstance(
        node.get("condition"), dict
    )


def _group_children(node: object) -> list[dict[str, object]] | None:
    if not isinstance(node, dict):
        return None
    if str(node.get("type", "")).strip().lower() != "group":
        return None
    children = node.get("children")
    if not isinstance(children, list):
        return None
    normalized: list[dict[str, object]] = []
    for child in children:
        if not isinstance(child, dict):
            return None
        normalized.append(child)
    return normalized


def _flat_condition_children(node: object) -> list[dict[str, object]] | None:
    children = _group_children(node)
    if not children or len(children) <= 1:
        return None
    if not all(_is_condition_node(child) for child in children):
        return None
    return children


def is_none_of_shortcut(tree: object) -> bool:
    if not isinstance(tree, dict):
        return False
    children = _flat_condition_children(tree)
    if not children:
        return False
    return (
        str(tree.get("operator", "and")).strip().lower() == "and"
        and bool(tree.get("negated"))
        and all(not bool(child.get("negated")) for child in children)
    )


def is_none_of_pattern(tree: object) -> bool:
    if not isinstance(tree, dict):
        return False
    children = _flat_condition_children(tree)
    if not children:
        return False

    operator = str(tree.get("operator", "and")).strip().lower()
    root_negated = bool(tree.get("negated"))
    child_negated = [bool(child.get("negated")) for child in children]

    canonical = operator == "or" and root_negated and not any(child_negated)
    legacy = operator == "and" and not root_negated and all(child_negated)
    shortcut = is_none_of_shortcut(tree)
    return canonical or legacy or shortcut


def none_of_condition_payloads(tree: object) -> list[dict[str, object]] | None:
    children = none_of_condition_nodes(tree)
    if not children:
        return None
    payloads: list[dict[str, object]] = []
    for child in children:
        condition = child.get("condition")
        if not isinstance(condition, dict):
            return None
        payloads.append(condition)
    return payloads


def none_of_condition_nodes(tree: object) -> list[dict[str, object]] | None:
    if not is_none_of_pattern(tree):
        return None
    children = _flat_condition_children(tree)
    if not children:
        return None
    return children


def is_flat_positive_condition_group(tree: object) -> bool:
    children = _flat_condition_children(tree)
    if not children:
        return False
    return all(not bool(child.get("negated")) for child in children)


def convert_root_group_to_none_of(tree: object) -> dict[str, object] | None:
    if not is_flat_positive_condition_group(tree):
        return None

    converted = copy.deepcopy(tree)
    children = _group_children(converted)
    if not children:
        return None

    converted["operator"] = "or"
    converted["negated"] = True
    for child in children:
        child["negated"] = False
    return converted
