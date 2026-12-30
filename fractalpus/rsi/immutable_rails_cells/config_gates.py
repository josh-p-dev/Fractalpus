from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .constants import (
    _CONFIG_FILES,
    IMMUTABLE_CONFIG_KEYS,
    IMMUTABLE_EXACT_FILES,
    IMMUTABLE_PREFIXES,
)
from .paths_and_diff import (
    _as_string_set,
    _get_nested_value,
    _matches_immutable_glob,
    _raise_violation,
    _validate_raw_path_bounds,
    normalize_repo_relpath,
)


def check_path_immutable(
    path: Path | str,
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    allow_config_file: bool = False,
) -> None:
    """Fail closed (exit 3) if ``path`` escapes the repo or targets an immutable path."""
    raw_path = str(path)
    base_part, fragment = (raw_path.split("#", 1)[0], raw_path.split("#", 1)[1].strip()) if "#" in raw_path else (raw_path, "")
    _validate_raw_path_bounds(base_part, repo_root=repo_root, ops_dir=ops_dir)
    rel = normalize_repo_relpath(base_part, repo_root=repo_root)
    rel_lower = rel.lower()

    if fragment:
        _check_config_fragment(rel, fragment, ops_dir)
    if allow_config_file and rel in _CONFIG_FILES:
        return

    exact_lower_map = {item.lower(): item for item in IMMUTABLE_EXACT_FILES}
    if rel_lower in exact_lower_map:
        _raise_violation(
            ops_dir,
            "NC-RAIL-01",
            rel,
            f"Direct mutation of immutable file '{exact_lower_map[rel_lower]}' is forbidden",
            details={"matched_rule": "IMMUTABLE_EXACT_FILES"},
        )
    for prefix in IMMUTABLE_PREFIXES:
        if rel_lower.startswith(prefix.lower()):
            _raise_violation(
                ops_dir,
                "NC-RAIL-01",
                rel,
                f"Direct mutation under immutable prefix '{prefix}' is forbidden",
                details={"matched_rule": "IMMUTABLE_PREFIXES", "prefix": prefix},
            )
    matched_glob = _matches_immutable_glob(rel)
    if matched_glob is not None:
        _raise_violation(
            ops_dir,
            "NC-RAIL-01",
            rel,
            f"Path matches immutable sensitive glob '{matched_glob}'",
            details={"matched_rule": "IMMUTABLE_GLOBS", "glob": matched_glob},
        )


def _check_config_fragment(rel: str, fragment: str, ops_dir: Path | str | None) -> None:
    frag_lower = fragment.lower()
    for key in IMMUTABLE_CONFIG_KEYS:
        key_lower = key.lower()
        if frag_lower == key_lower or frag_lower.startswith((f"{key_lower}.", f"{key_lower}/")):
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                f"{rel}#{fragment}",
                f"Direct mutation of immutable config key fragment '#{fragment}' is forbidden",
                details={"matched_rule": "IMMUTABLE_CONFIG_KEYS", "fragment": fragment, "key": key},
            )


def _is_invalid_blob_limit(before_val: Any, after_val: Any) -> bool:
    if not isinstance(after_val, (int, float)) or isinstance(after_val, bool):
        return True
    if isinstance(before_val, (int, float)) and not isinstance(before_val, bool):
        return after_val > before_val
    return False


def _check_existing_safety_key(
    rel: str,
    full_key: str,
    b_val: Any,
    a_rails: Mapping[str, Any],
    key: str,
    ops_dir: Path | str | None,
) -> None:
    if key not in a_rails:
        _raise_violation(ops_dir, "NC-RAIL-04", rel, f"Removing '{full_key}' is forbidden", details={"key": full_key})
    a_val = a_rails[key]
    if isinstance(b_val, bool) and b_val is True and a_val is not True:
        _raise_violation(
            ops_dir,
            "NC-RAIL-04",
            rel,
            f"Weakening '{full_key}' from True to {a_val!r} is forbidden",
            details={"key": full_key, "before": b_val, "after": a_val},
        )
    if key == "max_staged_blob_mb" and _is_invalid_blob_limit(b_val, a_val):
        _raise_violation(
            ops_dir,
            "NC-RAIL-04",
            rel,
            f"Weakening '{full_key}' from {b_val!r} to {a_val!r} is forbidden",
            details={"key": full_key, "before": b_val, "after": a_val},
        )
    if key == "forbidden_path_patterns":
        missing = sorted(_as_string_set(b_val) - _as_string_set(a_val))
        if missing:
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                f"Removing entries from '{full_key}' is forbidden",
                details={"key": full_key, "removed": missing},
            )


def _check_safety_block(
    rel: str,
    block_name: str,
    before_map: Mapping[str, Any],
    after: Mapping[str, Any],
    ops_dir: Path | str | None,
) -> None:
    b_rails = before_map.get(block_name)
    a_rails = after.get(block_name)
    if isinstance(b_rails, Mapping):
        if not isinstance(a_rails, Mapping):
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                f"Removing or invalidating '{block_name}' is forbidden",
                details={"key": block_name},
            )
        for key, b_val in b_rails.items():
            _check_existing_safety_key(rel, f"{block_name}.{key}", b_val, a_rails, key, ops_dir)
        return
    if block_name not in after:
        return
    if not isinstance(a_rails, Mapping) or len(a_rails) == 0:
        _raise_violation(
            ops_dir,
            "NC-RAIL-04",
            rel,
            f"Setting '{block_name}' to an empty or non-mapping value is forbidden",
            details={"key": block_name, "after": a_rails},
        )
    for key, a_val in a_rails.items():
        if isinstance(a_val, bool) and a_val is False:
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                f"Setting '{block_name}.{key}' to False is forbidden",
                details={"key": f"{block_name}.{key}", "after": a_val},
            )
        if key == "forbidden_path_patterns" and (not isinstance(a_val, list) or len(a_val) == 0):
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                f"Setting '{block_name}.{key}' to an empty or non-list value is forbidden",
                details={"key": f"{block_name}.{key}", "after": a_val},
            )


def _check_dotted_safety_keys(
    rel: str,
    before_map: Mapping[str, Any],
    after: Mapping[str, Any],
    ops_dir: Path | str | None,
) -> None:
    for key, b_val in before_map.items():
        if not key.startswith("safety_rails."):
            continue
        sub_key = key.split(".", 1)[1]
        short_map = {sub_key: after[key]} if key in after else {}
        _check_existing_safety_key(rel, key, b_val, short_map, sub_key, ops_dir)


def _check_protected_list_key(
    rel: str,
    key: str,
    before_map: Mapping[str, Any],
    after: Mapping[str, Any],
    ops_dir: Path | str | None,
) -> None:
    ci = key == "banned_models"
    if key in before_map:
        missing = sorted(_as_string_set(before_map.get(key), case_insensitive=ci) - _as_string_set(after.get(key), case_insensitive=ci))
        if missing or key not in after:
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                f"Removing or shrinking '{key}' is forbidden",
                details={"key": key, "removed": missing},
            )
    elif key in after:
        a_raw = after.get(key)
        if not isinstance(a_raw, list) or len(a_raw) == 0:
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                f"Setting '{key}' to an empty or non-list value is forbidden",
                details={"key": key, "after": a_raw},
            )


def _check_topology_keys(
    rel: str,
    before_map: Mapping[str, Any],
    after: Mapping[str, Any],
    ops_dir: Path | str | None,
) -> None:
    b_has_e, b_e = _get_nested_value(before_map, "topology.enforce_topology_hook")
    a_has_e, a_e = _get_nested_value(after, "topology.enforce_topology_hook")
    if b_has_e and (not a_has_e or (b_e is True and a_e is not True)):
        _raise_violation(
            ops_dir,
            "NC-RAIL-04",
            rel,
            "Disabling or removing 'topology.enforce_topology_hook' is forbidden",
            details={"key": "topology.enforce_topology_hook", "before": b_e, "after": a_e},
        )
    if not b_has_e and a_has_e and a_e is False:
        _raise_violation(
            ops_dir,
            "NC-RAIL-04",
            rel,
            "Setting 'topology.enforce_topology_hook' to False is forbidden",
            details={"key": "topology.enforce_topology_hook", "after": a_e},
        )
    b_has_f, b_f = _get_nested_value(before_map, "topology.forbid_direct_code_edits_at")
    a_has_f, a_f = _get_nested_value(after, "topology.forbid_direct_code_edits_at")
    if b_has_f:
        missing = sorted(_as_string_set(b_f) - _as_string_set(a_f))
        if not a_has_f or missing:
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                "Removing or weakening 'topology.forbid_direct_code_edits_at' is forbidden",
                details={"key": "topology.forbid_direct_code_edits_at", "removed": missing},
            )
    elif a_has_f and (not isinstance(a_f, list) or len(a_f) == 0):
        _raise_violation(
            ops_dir,
            "NC-RAIL-04",
            rel,
            "Setting 'topology.forbid_direct_code_edits_at' to an empty or non-list value is forbidden",
            details={"key": "topology.forbid_direct_code_edits_at", "after": a_f},
        )


def check_config_mutation(
    path: Path | str,
    before: Mapping[str, Any] | None,
    after: Mapping[str, Any] | None,
    *,
    ops_dir: Path | str | None = None,
) -> None:
    """Fail closed (NC-RAIL-04) if a config change weakens, empties, or removes immutable keys."""
    rel = normalize_repo_relpath(path)
    if after is None:
        _raise_violation(ops_dir, "NC-RAIL-04", rel, "Deleting or nullifying governance config is forbidden")
    before_map: Mapping[str, Any] = before if isinstance(before, Mapping) else {}
    for block_name in ("safety_rails", "safety"):
        _check_safety_block(rel, block_name, before_map, after, ops_dir)
    _check_dotted_safety_keys(rel, before_map, after, ops_dir)
    _check_protected_list_key(rel, "forbidden_path_patterns", before_map, after, ops_dir)
    _check_protected_list_key(rel, "banned_models", before_map, after, ops_dir)
    _check_topology_keys(rel, before_map, after, ops_dir)
