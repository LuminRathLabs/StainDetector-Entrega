from __future__ import annotations

import os
import sys
from pathlib import Path


def _resolve_path(raw_path: str | Path) -> Path:
    path = Path(raw_path)
    try:
        return path.resolve(strict=False)
    except TypeError:
        return path.resolve()


def _iter_search_dirs(*roots: str | Path | None) -> list[Path]:
    seen: set[str] = set()
    dirs: list[Path] = []
    for raw_root in roots:
        if not raw_root:
            continue
        root = _resolve_path(raw_root)
        if root.suffix:
            root = root.parent
        for candidate in (root, *root.parents):
            key = os.path.normcase(str(candidate))
            if key in seen:
                continue
            seen.add(key)
            dirs.append(candidate)
    return dirs


def _editable_relative_parts(relative_path: str) -> list[str]:
    parts = [part for part in Path(relative_path).parts if part not in {"", "."}]
    while parts and parts[0] == "..":
        parts.pop(0)
    return parts


def resolve_resource_path(
    relative_path: str,
    *,
    is_config: bool = False,
    module_file: str | None = None,
    frozen: bool | None = None,
    executable_path: str | None = None,
    meipass: str | None = None,
    cwd: str | None = None,
) -> str:
    module_path = _resolve_path(module_file or __file__)
    frozen_flag = getattr(sys, "frozen", False) if frozen is None else bool(frozen)
    executable = _resolve_path(executable_path or sys.executable)
    meipass_path = _resolve_path(meipass) if meipass else None

    if not is_config:
        base_dir = meipass_path if frozen_flag and meipass_path else (
            executable.parent if frozen_flag else module_path.parent
        )
        return str(_resolve_path(base_dir / relative_path))

    parts = _editable_relative_parts(relative_path)
    anchor = parts[0] if parts else ""
    search_dirs = _iter_search_dirs(
        executable.parent if frozen_flag else None,
        module_path.parent,
        cwd or os.getcwd(),
    )

    if anchor:
        for base_dir in search_dirs:
            if (base_dir / "app").is_dir() and (base_dir / anchor).is_dir():
                return str(_resolve_path(base_dir.joinpath(*parts)))
        for base_dir in search_dirs:
            if (base_dir / anchor).is_dir():
                return str(_resolve_path(base_dir.joinpath(*parts)))

    base_dir = executable.parent if frozen_flag else module_path.parent
    return str(_resolve_path(base_dir / relative_path))
