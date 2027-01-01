"""Config loading, topology cap checks, text I/O, and target file discovery."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import re
from typing import Any

from fractalpus.auditor_cells._constants import (
    _CONCURRENCY_CAP_KEYS,
    _DEFAULT_HELPLESSNESS_SKIP_DIRS,
    _SKIP_DIRS,
    _TEXT_SUFFIXES,
    _facade_attr,
)


def _display_path(path: Path, repo_root: Path) -> str:
    try:
        return os.path.relpath(os.fspath(path), os.fspath(repo_root)).replace("\\", "/")
    except ValueError:
        return path.as_posix()


def _load_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def _merge_config_dicts(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, value in override.items():
        if key == "topology" and isinstance(value, Mapping) and isinstance(merged.get("topology"), Mapping):
            topo = dict(merged["topology"])
            topo.update(value)
            merged["topology"] = topo
        else:
            merged[key] = value
    return merged


def _load_effective_config(repo_root: Path) -> dict[str, Any]:
    base = _load_json_dict(repo_root / "fractalpus.config.json") or {}
    override = _load_json_dict(repo_root / ".ops" / "fractalpus.json") or {}
    return _merge_config_dicts(base, override)


def _is_cap_unlimited(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and value.strip().lower() == "unlimited":
        return True
    return False


def is_topology_unlimited(repo_root: Path | str, config: Mapping[str, Any] | None = None) -> bool:
    """Return True when all topology concurrency cap keys are unset, None, or 'unlimited'."""
    root = Path(repo_root)
    load_cfg = _facade_attr("_load_effective_config", _load_effective_config)
    effective: Mapping[str, Any] = config if config is not None else load_cfg(root)
    topology = effective.get("topology")
    topo_map: Mapping[str, Any] = topology if isinstance(topology, Mapping) else {}
    for key in _CONCURRENCY_CAP_KEYS:
        if key in topo_map:
            value = topo_map[key]
        elif key in effective:
            value = effective[key]
        else:
            value = None
        if not _is_cap_unlimited(value):
            return False
    return True


def _is_probably_text_file(path: Path) -> bool:
    if path.suffix.lower() in _TEXT_SUFFIXES:
        return True
    try:
        chunk = path.read_bytes()[:2048]
    except OSError:
        return False
    return b"\x00" not in chunk


def _read_text_safe(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data[:4096]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


_ABBREV_END_RE = re.compile(
    r"(?:^|[\s(\[])(?:e\.g|i\.e|vs|etc|cf|fig|no|approx)\.$",
    re.IGNORECASE,
)


def _sentence_for_span(line: str, start: int, end: int) -> str:
    """Extract the sentence within ``line`` enclosing ``[start, end)``.

    Preserves parenthetical spans and common abbreviations (e.g. ``e.g.``,
    ``i.e.``, ``vs.``) so framing negation is not severed from its example.
    """
    n = len(line)
    paren_depth = 0
    sent_start = 0
    i = 0
    while i < n:
        ch = line[i]
        if ch == "(":
            paren_depth += 1
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
        elif ch in ".!?" and paren_depth == 0:
            next_i = i + 1
            if next_i < n and line[next_i].isspace():
                prefix = line[sent_start : next_i]
                if not _ABBREV_END_RE.search(prefix):
                    # Found a real sentence boundary.
                    if sent_start <= start and end <= next_i:
                        return line[sent_start:next_i].strip()
                    if sent_start <= start < next_i:
                        return line[sent_start:next_i].strip()
                    while next_i < n and line[next_i].isspace():
                        next_i += 1
                    sent_start = next_i
                    i = next_i
                    continue
        i += 1
    return line[sent_start:].strip() if sent_start <= start else line


def _paragraph_bounds(lines: Sequence[str]) -> list[tuple[int, int]]:
    """Map each 0-based line index to its contiguous non-blank paragraph ``(start, end)``."""
    n = len(lines)
    bounds: list[tuple[int, int]] = [(0, 0)] * n
    i = 0
    while i < n:
        if not lines[i].strip():
            bounds[i] = (i, i + 1)
            i += 1
            continue
        start = i
        while i < n and lines[i].strip():
            i += 1
        for j in range(start, i):
            bounds[j] = (start, i)
    return bounds


def _iter_pruned_files(
    base_dir: Path,
    skip_dirs: frozenset[str],
    *,
    suffix: str | None = None,
    suffixes: frozenset[str] | None = None,
) -> list[Path]:
    """Walk ``base_dir`` with in-place ``dirnames`` pruning before descent.

    Never follows symlinks (``followlinks=False``) and never skips ``base_dir``
    itself even if its own name appears in ``skip_dirs``.
    """
    results: list[Path] = []
    suffix_lower = suffix.lower() if suffix is not None else None
    suffixes_lower = frozenset(s.lower() for s in suffixes) if suffixes is not None else None
    for dirpath, dirnames, filenames in os.walk(base_dir, topdown=True, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames if d not in skip_dirs and not d.endswith(".egg-info")
        )
        parent = Path(dirpath)
        for fname in sorted(filenames):
            candidate = parent / fname
            if suffix_lower is not None and candidate.suffix.lower() != suffix_lower:
                continue
            if suffixes_lower is not None and candidate.suffix.lower() not in suffixes_lower:
                continue
            results.append(candidate)
    return results


def _collect_cap_target_files(root: Path, target_paths: Sequence[Path | str] | None) -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()

    def _add_file(candidate: Path) -> None:
        if not candidate.is_file():
            return
        resolved = os.path.normcase(os.path.normpath(os.fspath(candidate)))
        if resolved in seen:
            return
        if _is_probably_text_file(candidate):
            seen.add(resolved)
            found.append(candidate)

    if target_paths is None:
        for rel in (".ops/MISSION.json", ".ops/CURRENT.md"):
            _add_file(root / rel)
        pcp_dir = root / "pcp"
        if pcp_dir.is_dir():
            for path in _iter_pruned_files(pcp_dir, _SKIP_DIRS, suffix=".md"):
                _add_file(path)
        templates_dir = root / "templates"
        if templates_dir.is_dir():
            for path in _iter_pruned_files(templates_dir, _SKIP_DIRS):
                _add_file(path)
        return found

    for item in target_paths:
        raw = Path(item)
        candidate = raw if raw.is_absolute() else (root / raw)
        if candidate.is_file():
            _add_file(candidate)
        elif candidate.is_dir():
            for path in _iter_pruned_files(candidate, _SKIP_DIRS):
                _add_file(path)
    return found


def _collect_python_target_files(
    root: Path,
    target_paths: Sequence[Path | str] | None,
) -> list[Path]:
    self_resolved = os.path.normcase(os.path.normpath(__file__))
    files: list[Path] = []
    seen: set[str] = set()

    def _add(candidate: Path) -> None:
        if not candidate.is_file() or candidate.suffix.lower() != ".py":
            return
        resolved = os.path.normcase(os.path.normpath(os.fspath(candidate)))
        if resolved == self_resolved or resolved in seen:
            return
        seen.add(resolved)
        files.append(candidate)

    if target_paths is None:
        for path in _iter_pruned_files(root, _DEFAULT_HELPLESSNESS_SKIP_DIRS, suffix=".py"):
            _add(path)
        return files

    for item in target_paths:
        raw = Path(item)
        candidate = raw if raw.is_absolute() else (root / raw)
        if candidate.is_file():
            _add(candidate)
        elif candidate.is_dir():
            for path in _iter_pruned_files(candidate, _SKIP_DIRS, suffix=".py"):
                _add(path)
    return files
