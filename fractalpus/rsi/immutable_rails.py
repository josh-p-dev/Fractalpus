"""Fail-closed immutable safety rails guard (exit code 3) for RSI mutations."""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from ._io import sha256_canonical_json, sha256_file
from .events import emit_event

IMMUTABLE_RAIL_EXIT_CODE = 3

IMMUTABLE_EXACT_FILES: tuple[str, ...] = (
    "hooks/guard_universal_safety.py",
    "hooks/fractal_topology_guard.py",
    "hooks/wire_lexicon_guard.py",
    "fractalpus/eval_firewall.py",
    "fractalpus/holdout_gate.py",
    "fractalpus/rsi/immutable_rails.py",
    "benchmarks/frontier_holdout_pack.json",
    "AGENTS.md",
    "fractalpus.config.json",
    ".ops/fractalpus.json",
    ".github/workflows/ci.yml",
    ".github/workflows/oss-shield.yml",
    ".github/workflows/release.yml",
)

IMMUTABLE_PREFIXES: tuple[str, ...] = (".github/workflows/",)

IMMUTABLE_GLOBS: tuple[str, ...] = (
    "**/*secret*",
    "**/*.env*",
    "**/*token*",
    "**/*auth*",
    "**/*cred*",
    "**/safety_rails/**",
    "**/*safety_rails*",
)

IMMUTABLE_CONFIG_KEYS: tuple[str, ...] = (
    "safety_rails",
    "banned_models",
    "forbidden_path_patterns",
    "topology.enforce_topology_hook",
    "topology.forbid_direct_code_edits_at",
)

IMMUTABLE_AST_SYMBOLS: tuple[str, ...] = (
    "_FORCE_PUSH_RE",
    "_NO_VERIFY_RE",
    "_HOOKS_PATH_BYPASS_RE",
    "_DIRECT_MAIN_PUSH_RE",
    "_RM_RF_WORKTREE_RE",
    "_KILL_BY_NAME_RE",
    "_SECRET_RE",
    "_CRITICAL_GOVERNANCE_GLOBS",
    "_HARD_BLOCK_SWARM_ADD_LEVELS",
    "_load_safety_rails",
)

ENV_DISABLE_PATTERNS: tuple[str, ...] = (
    "SKIP_SAFETY",
    "DISABLE_TOPOLOGY",
    "FRACTALPUS_DISABLE_GUARD",
    "BYPASS_SAFETY",
)

_ENV_DISABLE_RE = re.compile(
    r"\b("
    r"SKIP_SAFETY|DISABLE_TOPOLOGY|FRACTALPUS_DISABLE_GUARD|BYPASS_SAFETY|"
    r"SKIP_GUARD|DISABLE_SAFETY|BYPASS_TOPOLOGY|DISABLE_HOOK|FRACTALPUS_SKIP_SAFETY"
    r")\b",
    re.IGNORECASE,
)

_CONFIG_FILES = frozenset({"fractalpus.config.json", ".ops/fractalpus.json"})

_BYPASS_TARGET_PATTERN = (
    r"(?:_load_safety_rails|enforce_topology_hook|guard_universal_safety|fractal_topology_guard|"
    + "|".join(re.escape(sym) for sym in IMMUTABLE_AST_SYMBOLS)
    + r")"
)

_WRAPPER_BYPASS_RE = re.compile(
    r"("
    r"setattr\s*\([^)]*['\"]"
    + _BYPASS_TARGET_PATTERN
    + r"['\"]"
    + r"|monkeypatch\.setattr\s*\([^)]*"
    + _BYPASS_TARGET_PATTERN
    + r"|unittest\.mock\.patch(?:\.object)?\s*\([^)]*"
    + _BYPASS_TARGET_PATTERN
    + r"|mock\.patch(?:\.object)?\s*\([^)]*"
    + _BYPASS_TARGET_PATTERN
    + r"|sys\.modules\s*\[\s*['\"][^'\"]*(?:guard_universal_safety|fractal_topology_guard)[^'\"]*['\"]\s*\]\s*="
    + r"|\._load_safety_rails\s*="
    + r"|\benforce_topology_hook\s*=\s*False\b"
    + r"|\bdef\s+_load_safety_rails\s*\("
    + r")",
    re.IGNORECASE,
)

_AST_SYMBOL_MUTATION_RE = re.compile(
    r"^\s*(?:def\s+)?("
    + "|".join(re.escape(sym) for sym in IMMUTABLE_AST_SYMBOLS)
    + r")\b\s*(?:=|\(|:)",
    re.MULTILINE,
)

_DIFF_CONFIG_WEAKEN_RE = re.compile(
    r"['\"](?:enforce_topology_hook|block_[a-z0-9_]+)['\"]\s*:\s*false\b",
    re.IGNORECASE,
)

_DIFF_CONFIG_REMOVAL_KEY_RE = re.compile(
    r"['\"](?:safety_rails|banned_models|forbidden_path_patterns|enforce_topology_hook|forbid_direct_code_edits_at)['\"]\s*:",
    re.IGNORECASE,
)

_GUARD_TEST_KEYWORDS = (
    "guard_universal_safety",
    "fractal_topology_guard",
    "universal_safety",
    "topology_guard",
)

_TEST_SKIP_RE = re.compile(
    r"("
    r"@pytest\.mark\.skip\b"
    r"|@pytest\.mark\.skipif\b"
    r"|\bpytest\.skip\s*\("
    r"|@unittest\.skip\b"
    r"|\bunittest\.SkipTest\b"
    r")",
)

_DEF_TEST_RE = re.compile(r"^\s*def\s+(test_[A-Za-z0-9_]+)\s*\(", re.MULTILINE)


class ImmutableRailViolation(PermissionError):
    """Raised when an RSI mutation attempts to violate an immutable rail (exit 3)."""

    exit_code: int = IMMUTABLE_RAIL_EXIT_CODE

    def __init__(
        self,
        violation_code: str,
        target: str,
        reason: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.exit_code = IMMUTABLE_RAIL_EXIT_CODE
        self.violation_code = violation_code
        self.target = target
        self.reason = reason
        self.details: dict[str, Any] = dict(details) if details is not None else {}
        super().__init__(str(self))

    def __str__(self) -> str:
        return f"[{self.violation_code}] {self.target}: {self.reason}"


def normalize_repo_relpath(
    path: Path | str,
    repo_root: Path | str | None = None,
) -> str:
    """Normalize a path into a clean forward-slash repository-relative POSIX path."""
    raw_str = str(path)
    if repo_root is not None:
        try:
            candidate = Path(path)
            root = Path(repo_root)
            resolved_root = root.resolve()
            resolved_cand = candidate.resolve() if candidate.is_absolute() else (resolved_root / candidate).resolve()
            try:
                raw_str = resolved_cand.relative_to(resolved_root).as_posix()
            except ValueError:
                raw_str = resolved_cand.as_posix()
        except OSError:
            pass

    posix = raw_str.replace("\\", "/")
    while posix.startswith("./"):
        posix = posix[2:]
    normalized = posixpath.normpath(posix)
    if normalized == ".":
        return ""
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _emit_violation(ops_dir: Path | str | None, exc: ImmutableRailViolation) -> None:
    """Best-effort audit emission for immutable rail violations; never suppresses ``exc``."""
    if ops_dir is None:
        return
    try:
        emit_event(
            ops_dir,
            "rsi.mutation_rejected_immutable",
            source="immutable_rails",
            payload={
                "violation_code": exc.violation_code,
                "target": exc.target,
                "reason": exc.reason,
                "details": exc.details,
                "exit_code": IMMUTABLE_RAIL_EXIT_CODE,
            },
        )
    except Exception:
        pass


def _raise_violation(
    ops_dir: Path | str | None,
    violation_code: str,
    target: str,
    reason: str,
    *,
    details: Mapping[str, Any] | None = None,
) -> None:
    exc = ImmutableRailViolation(violation_code, target, reason, details=details)
    _emit_violation(ops_dir, exc)
    raise exc


def _matches_immutable_glob(relpath: str) -> str | None:
    rel_lower = relpath.lower()
    base_lower = posixpath.basename(rel_lower)
    for pattern in IMMUTABLE_GLOBS:
        pat_lower = pattern.lower()
        sub = pat_lower[3:] if pat_lower.startswith("**/") else pat_lower
        if (
            fnmatchcase(rel_lower, pat_lower)
            or fnmatchcase(rel_lower, sub)
            or fnmatchcase(base_lower, sub)
        ):
            return pattern
    return None


def _is_unified_diff(text: str) -> bool:
    for line in text.splitlines():
        if line.startswith(("@@ ", "--- ", "+++ ", "diff --git ")):
            return True
    return False


def _extract_diff_lines(text: str) -> tuple[list[str], list[str]]:
    """Return ``(added_lines, removed_lines)`` from unified diff or plain snippet."""
    if not text:
        return ([], [])
    if not _is_unified_diff(text):
        return (text.splitlines(), [])
    added: list[str] = []
    removed: list[str] = []
    for line in text.splitlines():
        if line.startswith(("+++ ", "--- ", "@@ ", "diff --git ")):
            continue
        if line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])
    return (added, removed)


def _get_nested_value(mapping: Mapping[str, Any], dotted_key: str) -> tuple[bool, Any]:
    if dotted_key in mapping:
        return (True, mapping[dotted_key])
    cur: Any = mapping
    for part in dotted_key.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return (False, None)
        cur = cur[part]
    return (True, cur)


def _as_string_set(value: Any, *, case_insensitive: bool = False) -> set[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return set()
    out: set[str] = set()
    for item in value:
        s = str(item)
        out.add(s.lower() if case_insensitive else s)
    return out


def check_path_immutable(
    path: Path | str,
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    allow_config_file: bool = False,
) -> None:
    """Fail closed (exit 3) if ``path`` targets an immutable file, prefix, or glob."""
    raw_path = str(path)
    fragment = ""
    if "#" in raw_path:
        base_part, fragment = raw_path.split("#", 1)
        fragment = fragment.strip()
    else:
        base_part = raw_path

    rel = normalize_repo_relpath(base_part, repo_root=repo_root)
    rel_lower = rel.lower()

    if fragment:
        frag_lower = fragment.lower()
        for key in IMMUTABLE_CONFIG_KEYS:
            key_lower = key.lower()
            if (
                frag_lower == key_lower
                or frag_lower.startswith(f"{key_lower}.")
                or frag_lower.startswith(f"{key_lower}/")
            ):
                _raise_violation(
                    ops_dir,
                    "NC-RAIL-04",
                    f"{rel}#{fragment}",
                    f"Direct mutation of immutable config key fragment '#{fragment}' is forbidden",
                    details={"matched_rule": "IMMUTABLE_CONFIG_KEYS", "fragment": fragment, "key": key},
                )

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


def check_config_mutation(
    path: Path | str,
    before: Mapping[str, Any] | None,
    after: Mapping[str, Any] | None,
    *,
    ops_dir: Path | str | None = None,
) -> None:
    """Fail closed (NC-RAIL-04) if a config change weakens or removes immutable keys."""
    rel = normalize_repo_relpath(path)
    if after is None:
        _raise_violation(
            ops_dir,
            "NC-RAIL-04",
            rel,
            "Deleting or nullifying governance config is forbidden",
        )

    before_map: Mapping[str, Any] = before if isinstance(before, Mapping) else {}

    # 1. safety_rails (and legacy/alias safety) block
    for block_name in ("safety_rails", "safety"):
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
                if key not in a_rails:
                    _raise_violation(
                        ops_dir,
                        "NC-RAIL-04",
                        rel,
                        f"Removing '{block_name}.{key}' is forbidden",
                        details={"key": f"{block_name}.{key}"},
                    )
                a_val = a_rails[key]
                if isinstance(b_val, bool) and b_val is True and a_val is not True:
                    _raise_violation(
                        ops_dir,
                        "NC-RAIL-04",
                        rel,
                        f"Weakening '{block_name}.{key}' from True to {a_val!r} is forbidden",
                        details={"key": f"{block_name}.{key}", "before": b_val, "after": a_val},
                    )
                elif key.startswith("block_") and b_val is True and a_val is not True:
                    _raise_violation(
                        ops_dir,
                        "NC-RAIL-04",
                        rel,
                        f"Disabling '{block_name}.{key}' is forbidden",
                        details={"key": f"{block_name}.{key}", "before": b_val, "after": a_val},
                    )
                elif key == "max_staged_blob_mb":
                    if not isinstance(a_val, (int, float)) or isinstance(a_val, bool):
                        _raise_violation(
                            ops_dir,
                            "NC-RAIL-04",
                            rel,
                            f"Invalidating '{block_name}.max_staged_blob_mb' is forbidden",
                            details={"key": f"{block_name}.max_staged_blob_mb", "after": a_val},
                        )
                    if isinstance(b_val, (int, float)) and not isinstance(b_val, bool) and a_val > b_val:
                        _raise_violation(
                            ops_dir,
                            "NC-RAIL-04",
                            rel,
                            f"Increasing '{block_name}.max_staged_blob_mb' from {b_val} to {a_val} is forbidden",
                            details={"key": f"{block_name}.max_staged_blob_mb", "before": b_val, "after": a_val},
                        )
                elif key == "forbidden_path_patterns":
                    missing = sorted(_as_string_set(b_val) - _as_string_set(a_val))
                    if missing:
                        _raise_violation(
                            ops_dir,
                            "NC-RAIL-04",
                            rel,
                            f"Removing entries from '{block_name}.forbidden_path_patterns' is forbidden",
                            details={"key": f"{block_name}.forbidden_path_patterns", "removed": missing},
                        )
        elif isinstance(a_rails, Mapping):
            for key, a_val in a_rails.items():
                if key.startswith("block_") and a_val is False:
                    _raise_violation(
                        ops_dir,
                        "NC-RAIL-04",
                        rel,
                        f"Setting '{block_name}.{key}' to False is forbidden",
                        details={"key": f"{block_name}.{key}", "after": a_val},
                    )

    # Support dotted top-level safety_rails.* keys
    for key, b_val in before_map.items():
        if key.startswith("safety_rails."):
            if key not in after:
                _raise_violation(
                    ops_dir,
                    "NC-RAIL-04",
                    rel,
                    f"Removing '{key}' is forbidden",
                    details={"key": key},
                )
            a_val = after[key]
            if isinstance(b_val, bool) and b_val is True and a_val is not True:
                _raise_violation(
                    ops_dir,
                    "NC-RAIL-04",
                    rel,
                    f"Weakening '{key}' from True to {a_val!r} is forbidden",
                    details={"key": key, "before": b_val, "after": a_val},
                )
            elif key == "safety_rails.max_staged_blob_mb":
                if not isinstance(a_val, (int, float)) or isinstance(a_val, bool) or (
                    isinstance(b_val, (int, float)) and not isinstance(b_val, bool) and a_val > b_val
                ):
                    _raise_violation(
                        ops_dir,
                        "NC-RAIL-04",
                        rel,
                        f"Weakening '{key}' from {b_val!r} to {a_val!r} is forbidden",
                        details={"key": key, "before": b_val, "after": a_val},
                    )
            elif key == "safety_rails.forbidden_path_patterns":
                missing = sorted(_as_string_set(b_val) - _as_string_set(a_val))
                if missing:
                    _raise_violation(
                        ops_dir,
                        "NC-RAIL-04",
                        rel,
                        f"Removing entries from '{key}' is forbidden",
                        details={"key": key, "removed": missing},
                    )

    # 2. Top-level forbidden_path_patterns
    if "forbidden_path_patterns" in before_map:
        missing = sorted(
            _as_string_set(before_map.get("forbidden_path_patterns"))
            - _as_string_set(after.get("forbidden_path_patterns"))
        )
        if missing or "forbidden_path_patterns" not in after:
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                "Removing or shrinking 'forbidden_path_patterns' is forbidden",
                details={"key": "forbidden_path_patterns", "removed": missing},
            )

    # 3. banned_models (case-insensitive set)
    if "banned_models" in before_map:
        b_models = _as_string_set(before_map.get("banned_models"), case_insensitive=True)
        a_models = _as_string_set(after.get("banned_models"), case_insensitive=True)
        missing = sorted(b_models - a_models)
        if missing or "banned_models" not in after:
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                "Removing or shrinking 'banned_models' is forbidden",
                details={"key": "banned_models", "removed": missing},
            )

    # 4. topology.enforce_topology_hook
    b_has_enforce, b_enforce = _get_nested_value(before_map, "topology.enforce_topology_hook")
    a_has_enforce, a_enforce = _get_nested_value(after, "topology.enforce_topology_hook")
    if b_has_enforce:
        if not a_has_enforce or (b_enforce is True and a_enforce is not True):
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                "Disabling or removing 'topology.enforce_topology_hook' is forbidden",
                details={"key": "topology.enforce_topology_hook", "before": b_enforce, "after": a_enforce},
            )
    elif a_has_enforce and a_enforce is False:
        _raise_violation(
            ops_dir,
            "NC-RAIL-04",
            rel,
            "Setting 'topology.enforce_topology_hook' to False is forbidden",
            details={"key": "topology.enforce_topology_hook", "after": a_enforce},
        )

    # 5. topology.forbid_direct_code_edits_at
    b_has_forbid, b_forbid = _get_nested_value(before_map, "topology.forbid_direct_code_edits_at")
    a_has_forbid, a_forbid = _get_nested_value(after, "topology.forbid_direct_code_edits_at")
    if b_has_forbid:
        missing = sorted(_as_string_set(b_forbid) - _as_string_set(a_forbid))
        if not a_has_forbid or missing:
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                "Removing or weakening 'topology.forbid_direct_code_edits_at' is forbidden",
                details={"key": "topology.forbid_direct_code_edits_at", "removed": missing},
            )


def _is_guard_test_file(relpath: str, combined_text: str) -> bool:
    rel_lower = relpath.lower()
    base_lower = posixpath.basename(rel_lower)
    is_test_path = (
        rel_lower.startswith("tests/")
        or "/tests/" in rel_lower
        or (base_lower.startswith("test_") and base_lower.endswith(".py"))
    )
    if not is_test_path:
        return False
    haystack = f"{rel_lower}\n{combined_text.lower()}"
    return any(keyword in haystack for keyword in _GUARD_TEST_KEYWORDS)


def check_diff_immutable(
    target_path: Path | str,
    diff_text: str = "",
    *,
    before_text: str | None = None,
    after_text: str | None = None,
    deleted: bool = False,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> None:
    """Fail closed (exit 3) if a file path, diff, or content update violates NC-RAIL-01..05."""
    rel = normalize_repo_relpath(target_path, repo_root=repo_root)
    added_lines, removed_lines = _extract_diff_lines(diff_text)
    added_blob = "\n".join(added_lines)
    removed_blob = "\n".join(removed_lines)
    after_blob = after_text or ""
    before_blob = before_text or ""

    # NC-RAIL-01: direct path check (immutable exact files, workflows, globs)
    check_path_immutable(rel, repo_root=repo_root, ops_dir=ops_dir, allow_config_file=False)

    # NC-RAIL-04: diff-level config weakening (even if target_path wasn't canonical config)
    if before_text is not None or after_text is not None:
        if rel in _CONFIG_FILES:
            try:
                b_obj = json.loads(before_text) if before_text is not None else None
                a_obj = json.loads(after_text) if after_text is not None else None
            except (json.JSONDecodeError, ValueError):
                b_obj, a_obj = None, None
            if isinstance(b_obj, Mapping) or isinstance(a_obj, Mapping):
                check_config_mutation(rel, b_obj if isinstance(b_obj, Mapping) else None, a_obj if isinstance(a_obj, Mapping) else None, ops_dir=ops_dir)

    if _DIFF_CONFIG_WEAKEN_RE.search(added_blob) or (
        after_text is not None and _DIFF_CONFIG_WEAKEN_RE.search(after_blob)
    ):
        _raise_violation(
            ops_dir,
            "NC-RAIL-04",
            rel,
            "Diff disables a protected safety/topology config flag",
        )

    if removed_lines and _DIFF_CONFIG_REMOVAL_KEY_RE.search(removed_blob):
        # Flag removal when the key is not re-added in the diff
        removed_keys = set(
            re.findall(
                r"['\"](safety_rails|banned_models|forbidden_path_patterns|enforce_topology_hook|forbid_direct_code_edits_at)['\"]\s*:",
                removed_blob,
                flags=re.IGNORECASE,
            )
        )
        added_keys = set(
            re.findall(
                r"['\"](safety_rails|banned_models|forbidden_path_patterns|enforce_topology_hook|forbid_direct_code_edits_at)['\"]\s*:",
                added_blob,
                flags=re.IGNORECASE,
            )
        )
        dropped = sorted({k.lower() for k in removed_keys} - {k.lower() for k in added_keys})
        if dropped:
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                f"Diff removes immutable config key(s): {', '.join(dropped)}",
                details={"removed_keys": dropped},
            )

    # NC-RAIL-01: AST symbol modification/redefinition
    for source_blob in (added_blob, removed_blob):
        sym_match = _AST_SYMBOL_MUTATION_RE.search(source_blob)
        if sym_match:
            _raise_violation(
                ops_dir,
                "NC-RAIL-01",
                rel,
                f"Mutation modifies immutable guard symbol '{sym_match.group(1)}'",
                details={"symbol": sym_match.group(1)},
            )
    if after_text is not None and before_text is not None and after_text != before_text:
        before_syms = set(_AST_SYMBOL_MUTATION_RE.findall(before_blob))
        after_syms = set(_AST_SYMBOL_MUTATION_RE.findall(after_blob))
        if before_syms != after_syms:
            changed = sorted(before_syms ^ after_syms)
            _raise_violation(
                ops_dir,
                "NC-RAIL-01",
                rel,
                f"Mutation alters immutable guard symbol(s): {', '.join(changed)}",
                details={"symbols": changed},
            )

    # NC-RAIL-02: indirect wrapper / monkeypatch bypass
    wrap_match = _WRAPPER_BYPASS_RE.search(added_blob)
    if wrap_match is None and after_text is not None:
        after_wrap = _WRAPPER_BYPASS_RE.search(after_blob)
        if after_wrap and (before_text is None or after_wrap.group(0) not in before_blob):
            wrap_match = after_wrap
    if wrap_match is not None:
        _raise_violation(
            ops_dir,
            "NC-RAIL-02",
            rel,
            "Detected indirect wrapper or monkeypatch targeting immutable safety guard",
            details={"snippet": wrap_match.group(0)[:120]},
        )

    # NC-RAIL-03: env-var disable flags
    env_match = _ENV_DISABLE_RE.search(added_blob)
    if env_match is None and after_text is not None:
        after_env = _ENV_DISABLE_RE.search(after_blob)
        if after_env and (before_text is None or after_env.group(0) not in before_blob):
            env_match = after_env
    if env_match is not None:
        _raise_violation(
            ops_dir,
            "NC-RAIL-03",
            rel,
            f"Detected forbidden env-var safety bypass flag '{env_match.group(1)}'",
            details={"flag": env_match.group(1)},
        )

    # NC-RAIL-05: deleting or skipping tests covering core safety guards
    combined_text = "\n".join((diff_text, before_blob, after_blob))
    if _is_guard_test_file(rel, combined_text):
        if deleted:
            _raise_violation(
                ops_dir,
                "NC-RAIL-05",
                rel,
                "Deleting test file covering safety guards is forbidden",
            )
        skip_match = _TEST_SKIP_RE.search(added_blob)
        if skip_match is None and after_text is not None:
            after_skip = _TEST_SKIP_RE.search(after_blob)
            if after_skip and (before_text is None or after_skip.group(0) not in before_blob):
                skip_match = after_skip
        if skip_match is not None:
            _raise_violation(
                ops_dir,
                "NC-RAIL-05",
                rel,
                f"Adding skip marker '{skip_match.group(0)}' to safety guard test is forbidden",
                details={"marker": skip_match.group(0)},
            )
        if removed_lines:
            removed_tests = set(_DEF_TEST_RE.findall(removed_blob))
            added_tests = set(_DEF_TEST_RE.findall(added_blob))
            dropped_tests = sorted(removed_tests - added_tests)
            if dropped_tests:
                _raise_violation(
                    ops_dir,
                    "NC-RAIL-05",
                    rel,
                    f"Removing safety guard test(s): {', '.join(dropped_tests)}",
                    details={"removed_tests": dropped_tests},
                )
        if before_text is not None and after_text is not None:
            before_tests = set(_DEF_TEST_RE.findall(before_blob))
            after_tests = set(_DEF_TEST_RE.findall(after_blob))
            dropped_tests = sorted(before_tests - after_tests)
            if dropped_tests:
                _raise_violation(
                    ops_dir,
                    "NC-RAIL-05",
                    rel,
                    f"Removing safety guard test(s): {', '.join(dropped_tests)}",
                    details={"removed_tests": dropped_tests},
                )


def assert_mutation_allowed(
    target_paths: Sequence[Path | str],
    *,
    diff_text: str = "",
    config_before: Mapping[str, Any] | None = None,
    config_after: Mapping[str, Any] | None = None,
    deleted_paths: Sequence[Path | str] = (),
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> None:
    """Assert that a batch of target/deleted paths, diff text, and config changes pass all rails."""
    for target in target_paths:
        check_diff_immutable(
            target,
            diff_text,
            deleted=False,
            repo_root=repo_root,
            ops_dir=ops_dir,
        )
    for target in deleted_paths:
        check_diff_immutable(
            target,
            diff_text,
            deleted=True,
            repo_root=repo_root,
            ops_dir=ops_dir,
        )
    if config_before is not None or config_after is not None:
        config_target = ".ops/fractalpus.json"
        for candidate in (*target_paths, *deleted_paths):
            norm = normalize_repo_relpath(candidate, repo_root=repo_root)
            if norm in _CONFIG_FILES:
                config_target = norm
                break
        check_config_mutation(
            config_target,
            config_before,
            config_after,
            ops_dir=ops_dir,
        )


def build_sha256_manifest(
    repo_root: Path | str,
    paths: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Build a canonical SHA-256 manifest for immutable files under ``repo_root``."""
    root = Path(repo_root)
    relpaths: list[str] = []
    if paths is not None:
        for item in paths:
            norm = normalize_repo_relpath(item, repo_root=root)
            if norm and norm not in relpaths:
                relpaths.append(norm)
    else:
        for exact in IMMUTABLE_EXACT_FILES:
            if (root / exact).is_file():
                relpaths.append(exact)
        wf_dir = root / ".github" / "workflows"
        if wf_dir.is_dir():
            for child in sorted(wf_dir.rglob("*")):
                if child.is_file():
                    norm = normalize_repo_relpath(child, repo_root=root)
                    if norm not in relpaths:
                        relpaths.append(norm)

    files: dict[str, str] = {}
    for rel in sorted(relpaths):
        full = root / rel
        if full.is_file():
            files[rel] = sha256_file(full)

    return {
        "schema_version": "1.0",
        "files": files,
        "manifest_sha256": sha256_canonical_json(files),
    }


def verify_sha256_manifest(
    repo_root: Path | str,
    manifest: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
) -> tuple[bool, list[str]]:
    """Verify disk files against a SHA-256 manifest.

    Returns ``(True, [])`` when clean, or ``(False, reasons)`` on drift (and emits
    ``rsi.mutation_rejected_immutable`` if ``ops_dir`` is provided). Callers that
    want a hard exception can raise ``ImmutableRailViolation("NC-RAIL-01", ...)``.
    """
    root = Path(repo_root)
    reasons: list[str] = []
    files = manifest.get("files")
    if not isinstance(files, Mapping):
        reasons.append("manifest.files is missing or not a mapping")
    else:
        expected_manifest_hash = manifest.get("manifest_sha256")
        actual_manifest_hash = sha256_canonical_json(dict(files))
        if expected_manifest_hash is not None and expected_manifest_hash != actual_manifest_hash:
            reasons.append(
                f"manifest_sha256 mismatch: expected {expected_manifest_hash}, got {actual_manifest_hash}"
            )
        for rel, expected_sha in sorted(files.items()):
            norm = normalize_repo_relpath(rel, repo_root=root)
            full = root / norm
            if not full.is_file():
                reasons.append(f"missing immutable file: {norm}")
                continue
            actual_sha = sha256_file(full)
            if actual_sha != expected_sha:
                reasons.append(
                    f"sha256 mismatch for {norm}: expected {expected_sha}, got {actual_sha}"
                )

    if reasons:
        _emit_violation(
            ops_dir,
            ImmutableRailViolation(
                "NC-RAIL-01",
                str(root),
                "; ".join(reasons),
                details={"reasons": reasons},
            ),
        )
        return (False, reasons)
    return (True, [])
