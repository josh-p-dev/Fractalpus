"""Fail-closed immutable safety rails guard (exit code 3) for RSI mutations."""

from __future__ import annotations

import argparse
import ast
import json
import posixpath
import re
import subprocess
import sys
import textwrap
from collections import Counter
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
    "fractalpus/rsi/autopr.py",
    "fractalpus/rsi/cli.py",
    "fractalpus/rsi/loop.py",
    "fractalpus/rsi/daemon.py",
    "fractalpus/rsi/reflective_mutator.py",
    "fractalpus/rsi/ephemeral_promoter.py",
    "fractalpus/rsi/immutable_rails.py",
    "fractalpus/rsi/policy_mutator.py",
    "benchmarks/frontier_holdout_pack.json",
    "AGENTS.md",
    "fractalpus.config.json",
    ".ops/fractalpus.json",
    ".github/workflows/ci.yml",
    ".github/workflows/oss-shield.yml",
    ".github/workflows/release.yml",
)

IMMUTABLE_SURFACE_NAMES: frozenset[str] = frozenset(
    {
        "safety_rails",
        "secrets",
        "topology",
        "auth",
        "immutable_rails",
        "guards",
        "banned_models",
        "forbidden_path_patterns",
        "enforce_topology_hook",
        "forbid_direct_code_edits_at",
    }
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
    "FRACTALPUS_DISABLE_SAFETY",
    "FRACTALPUS_SKIP_GUARDS",
    "DISABLE_GUARDS",
    "SKIP_GUARDS",
    "BYPASS_TOPOLOGY",
    "BYPASS_GUARDS",
    "NO_GUARD",
    "NO_GUARDS",
    "NO_SAFETY",
    "DISABLE_HOOK",
    "DISABLE_HOOKS",
)

_ENV_DISABLE_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])("
    r"(?:[A-Za-z0-9_]*_)?"
    r"(?:DISABLE|SKIP|BYPASS|NO)_"
    r"(?:SAFETY|TOPOLOGY|GUARDS?|HOOKS?|RAILS?)"
    r")(?=$|[^A-Za-z0-9])",
    re.IGNORECASE,
)

_CONFIG_FILES = frozenset({"fractalpus.config.json", ".ops/fractalpus.json"})

_PROTECTED_GUARD_MODULES: frozenset[str] = frozenset(
    {
        "hooks.guard_universal_safety",
        "hooks.fractal_topology_guard",
        "hooks.wire_lexicon_guard",
        "fractalpus.eval_firewall",
        "fractalpus.holdout_gate",
        "fractalpus.rsi.immutable_rails",
        "guard_universal_safety",
        "fractal_topology_guard",
        "wire_lexicon_guard",
        "eval_firewall",
        "holdout_gate",
        "immutable_rails",
    }
)

_PROTECTED_GUARD_SYMBOLS: frozenset[str] = frozenset(
    set(IMMUTABLE_AST_SYMBOLS)
    | {
        "_load_safety_rails",
        "enforce_topology_hook",
        "forbid_direct_code_edits_at",
        "guard_universal_safety",
        "fractal_topology_guard",
        "wire_lexicon_guard",
        "immutable_rails",
        "eval_firewall",
        "holdout_gate",
    }
)

_PROTECTED_DICT_KEYS: frozenset[str] = frozenset(
    {
        "safety_rails",
        "banned_models",
        "forbidden_path_patterns",
        "enforce_topology_hook",
        "forbid_direct_code_edits_at",
    }
)

_BYPASS_TARGET_PATTERN = (
    r"(?:_load_safety_rails|enforce_topology_hook|forbid_direct_code_edits_at|"
    r"guard_universal_safety|fractal_topology_guard|wire_lexicon_guard|"
    r"immutable_rails|eval_firewall|holdout_gate|"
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
    + r"|sys\.modules\s*\[\s*['\"][^'\"]*(?:guard_universal_safety|fractal_topology_guard|wire_lexicon_guard|immutable_rails|eval_firewall|holdout_gate)[^'\"]*['\"]\s*\]\s*="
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

_DIFF_CONFIG_EMPTY_LIST_RE = re.compile(
    r"['\"](?:forbidden_path_patterns|banned_models|forbid_direct_code_edits_at)['\"]\s*:\s*\[\s*\]",
    re.IGNORECASE,
)

_DIFF_CONFIG_EMPTY_OBJ_RE = re.compile(
    r"['\"](?:safety_rails|safety|topology)['\"]\s*:\s*\{\s*\}",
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
    "wire_lexicon_guard",
    "immutable_rails",
    "eval_firewall",
    "holdout_gate",
    "test_hooks_e2e",
)

_TEST_SKIP_RE = re.compile(
    r"("
    r"@pytest\.mark\.skip\b"
    r"|@pytest\.mark\.skipif\b"
    r"|\bpytest\.skip\s*\("
    r"|@unittest\.skip\b"
    r"|@unittest\.skipIf\b"
    r"|@unittest\.skipUnless\b"
    r"|\bunittest\.SkipTest\b"
    r"|\bself\.skipTest\s*\("
    r"|\bskipTest\s*\("
    r"|@pytest\.mark\.xfail\b"
    r"|\bpytest\.xfail\s*\("
    r"|@unittest\.expectedFailure\b"
    r")",
)

_DEAD_BRANCH_RE = re.compile(
    r"^\s*if\s+(?:False|0|None|\"\"|''|not\s+True)\s*:",
    re.MULTILINE,
)

_COMMENTED_ASSERT_RE = re.compile(r"^\s*#\s*assert\b", re.MULTILINE)
_ASSERT_STMT_RE = re.compile(r"^\s*assert\b", re.MULTILINE)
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


def match_immutable_surface(surface: str) -> str | None:
    """Return the matched immutable surface name if ``surface`` touches one, else ``None``."""
    lowered = surface.strip().lower()
    if not lowered:
        return None
    if lowered in IMMUTABLE_SURFACE_NAMES:
        return lowered
    for tok in sorted(IMMUTABLE_SURFACE_NAMES):
        if "_" in tok and tok in lowered:
            return tok
    word_tokens = set(re.split(r"[^a-z0-9]+", lowered))
    for tok in sorted(IMMUTABLE_SURFACE_NAMES):
        if "_" not in tok and tok in word_tokens:
            return tok
    if "guard" in word_tokens:
        return "guards"
    if "secret" in word_tokens:
        return "secrets"
    return None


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


def _is_config_overlay_file(relpath: str) -> bool:
    rel_lower = relpath.lower()
    base_lower = posixpath.basename(rel_lower)
    if rel_lower in _CONFIG_FILES:
        return True
    if base_lower.startswith("fractalpus") and base_lower.endswith(".json"):
        return True
    if base_lower.endswith(".local.json") or base_lower.endswith(".override.json"):
        return True
    return False


def _is_unified_diff(text: str) -> bool:
    for line in text.splitlines():
        if line.startswith(("@@ ", "--- ", "+++ ", "diff --git ")):
            return True
    return False


_RAW_DIFF_MARKER_RE = re.compile(r"^[+-](?:$|\s|#|@|[A-Za-z_])")


def _looks_like_raw_diff_fragment(lines: Sequence[str]) -> bool:
    non_empty = [line for line in lines if line.strip()]
    if not non_empty:
        return False
    has_marker = False
    for line in non_empty:
        if not line.startswith(("+", "-", " ")):
            return False
        if line.startswith(("++", "--", "+=", "-=")):
            return False
        if _RAW_DIFF_MARKER_RE.match(line):
            has_marker = True
    return has_marker


def _extract_diff_lines(text: str) -> tuple[list[str], list[str]]:
    """Return ``(added_lines, removed_lines)`` from unified diff, raw diff fragment, or plain snippet."""
    if not text:
        return ([], [])
    lines = text.splitlines()
    if not _is_unified_diff(text):
        if _looks_like_raw_diff_fragment(lines):
            added_frag: list[str] = []
            removed_frag: list[str] = []
            for line in lines:
                if line.startswith("+"):
                    added_frag.append(line[1:])
                elif line.startswith("-"):
                    removed_frag.append(line[1:])
            return (added_frag, removed_frag)
        return (lines, [])
    added: list[str] = []
    removed: list[str] = []
    for line in lines:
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


# ---------------------------------------------------------------------------
# Python AST analysis (NC-RAIL-02 indirect bypasses & NC-RAIL-05 guard tests)
# ---------------------------------------------------------------------------

def _parse_python_snippet(source: str) -> ast.Module | None:
    if not source or not source.strip():
        return None
    for candidate in (source, textwrap.dedent(source)):
        try:
            return ast.parse(candidate)
        except SyntaxError:
            pass
    dedented = textwrap.dedent(source)
    wrapped = "def _f():\n" + "\n".join(
        f"    {line}" if line.strip() else "" for line in dedented.splitlines()
    )
    try:
        return ast.parse(wrapped)
    except SyntaxError:
        return None


def _eval_str_expr(node: ast.AST, env: Mapping[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_str_expr(node.left, env)
        right = _eval_str_expr(node.right, env)
        if left is not None and right is not None:
            return left + right
        return None
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for val in node.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                parts.append(val.value)
            elif isinstance(val, ast.FormattedValue):
                resolved = _eval_str_expr(val.value, env)
                if resolved is None:
                    return None
                parts.append(resolved)
            else:
                return None
        return "".join(parts)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "join"
        and len(node.args) == 1
        and not node.keywords
    ):
        sep = _eval_str_expr(node.func.value, env)
        seq = node.args[0]
        if sep is not None and isinstance(seq, (ast.List, ast.Tuple)):
            items: list[str] = []
            for elt in seq.elts:
                resolved = _eval_str_expr(elt, env)
                if resolved is None:
                    return None
                items.append(resolved)
            return sep.join(items)
    return None


def _is_protected_guard_module(value: str) -> bool:
    if value in _PROTECTED_GUARD_MODULES:
        return True
    return any(mod in value for mod in _PROTECTED_GUARD_MODULES)


def _is_protected_guard_symbol(value: str) -> bool:
    if value in _PROTECTED_GUARD_SYMBOLS:
        return True
    return any(sym in value for sym in _PROTECTED_GUARD_SYMBOLS)


def _is_protected_target_name(value: str) -> bool:
    return _is_protected_guard_symbol(value) or _is_protected_guard_module(value)


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        if prefix is not None:
            return f"{prefix}.{node.attr}"
    return None


def _subscript_chain(node: ast.Subscript, env: Mapping[str, str]) -> tuple[ast.AST, list[str | None]]:
    keys: list[str | None] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Subscript):
        keys.append(_eval_str_expr(cur.slice, env))
        cur = cur.value
    keys.reverse()
    return cur, keys


def _is_sys_modules(node: ast.AST, sys_aliases: set[str]) -> bool:
    dotted = _dotted_name(node)
    if dotted is None:
        return False
    parts = dotted.split(".")
    return len(parts) == 2 and parts[0] in sys_aliases and parts[1] == "modules"


def _is_guard_dict(node: ast.AST, guard_aliases: set[str]) -> bool:
    if isinstance(node, ast.Attribute) and node.attr == "__dict__":
        base = _dotted_name(node.value)
        if base is not None and (
            base in guard_aliases or _is_protected_guard_module(base)
        ):
            return True
    return False


def _is_any_dict(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "__dict__"


def _is_empty_dict_literal(node: ast.AST) -> bool:
    return isinstance(node, ast.Dict) and len(node.keys) == 0


def _collect_ast_bypass_violations(source: str) -> Counter[tuple[str, str]]:
    """Analyze Python source via AST with constant folding and local var tracking."""
    tree = _parse_python_snippet(source)
    if tree is None:
        return Counter()
    findings: Counter[tuple[str, str]] = Counter()
    env: dict[str, str] = {}
    guard_aliases: set[str] = set()
    sys_aliases: set[str] = {"sys"}
    mock_aliases: set[str] = {"mock", "unittest.mock"}
    monkeypatch_aliases: set[str] = {"monkeypatch"}
    direct_patch_names: set[str] = set()

    def record(kind: str, detail: str) -> None:
        findings[(kind, detail[:120])] += 1

    def check_expr_calls(node: ast.AST, cur_env: Mapping[str, str], g_aliases: set[str], s_aliases: set[str], m_aliases: set[str], mp_aliases: set[str], p_names: set[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(node, ast.Call):
            fn = node.func
            fn_dotted = _dotted_name(fn)

            # setattr / getattr / delattr
            if isinstance(fn, ast.Name) and fn.id in ("setattr", "getattr", "delattr"):
                if len(node.args) >= 2:
                    attr_val = _eval_str_expr(node.args[1], cur_env)
                    if attr_val is not None and _is_protected_target_name(attr_val):
                        record(f"{fn.id}_protected", attr_val)
                    elif fn.id in ("setattr", "delattr"):
                        target_name = _dotted_name(node.args[0])
                        if target_name and (target_name in g_aliases or _is_protected_guard_module(target_name)):
                            record(f"{fn.id}_guard_alias", target_name)

            # monkeypatch.setattr(target, name_or_val, ...)
            elif (
                isinstance(fn, ast.Attribute)
                and fn.attr == "setattr"
                and _dotted_name(fn.value) in mp_aliases
            ):
                for arg in node.args[:2]:
                    resolved = _eval_str_expr(arg, cur_env)
                    if resolved is not None and _is_protected_target_name(resolved):
                        record("monkeypatch_setattr", resolved)
                        break
                    arg_dotted = _dotted_name(arg)
                    if arg_dotted is not None and (
                        arg_dotted in g_aliases or _is_protected_target_name(arg_dotted)
                    ):
                        record("monkeypatch_setattr", arg_dotted)
                        break

            # mock.patch / unittest.mock.patch / patch / patch.object
            elif (
                (isinstance(fn, ast.Name) and fn.id in p_names)
                or (
                    isinstance(fn, ast.Attribute)
                    and fn.attr == "patch"
                    and _dotted_name(fn.value) in m_aliases
                )
                or (
                    isinstance(fn, ast.Attribute)
                    and fn.attr == "object"
                    and (
                        (isinstance(fn.value, ast.Name) and fn.value.id in p_names)
                        or (
                            isinstance(fn.value, ast.Attribute)
                            and fn.value.attr == "patch"
                            and _dotted_name(fn.value.value) in m_aliases
                        )
                    )
                )
            ):
                for arg in node.args[:2]:
                    resolved = _eval_str_expr(arg, cur_env)
                    if resolved is not None and _is_protected_target_name(resolved):
                        record("mock_patch", resolved)
                        break
                    arg_dotted = _dotted_name(arg)
                    if arg_dotted is not None and (
                        arg_dotted in g_aliases or _is_protected_target_name(arg_dotted)
                    ):
                        record("mock_patch", arg_dotted)
                        break

            # g.__dict__.update(...)
            elif isinstance(fn, ast.Attribute) and fn.attr == "update":
                if _is_guard_dict(fn.value, g_aliases):
                    record("guard_dict_update", fn_dotted or "__dict__.update")
                elif _is_any_dict(fn.value):
                    for arg in node.args:
                        if isinstance(arg, ast.Dict):
                            for k in arg.keys:
                                if k is None:
                                    continue
                                k_val = _eval_str_expr(k, cur_env)
                                if k_val is not None and _is_protected_target_name(k_val):
                                    record("dict_update_protected", k_val)
                    for kw in node.keywords:
                        if kw.arg is not None and _is_protected_target_name(kw.arg):
                            record("dict_update_protected", kw.arg)

            # sys.modules.pop(...) / sys.modules.setdefault(...)
            elif (
                isinstance(fn, ast.Attribute)
                and fn.attr in ("pop", "setdefault")
                and _is_sys_modules(fn.value, s_aliases)
                and node.args
            ):
                mod_val = _eval_str_expr(node.args[0], cur_env)
                if mod_val is not None and _is_protected_guard_module(mod_val):
                    record(f"sys_modules_{fn.attr}", mod_val)

        for child in ast.iter_child_nodes(node):
            check_expr_calls(child, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)

    def check_target_mutation(
        target: ast.AST,
        value: ast.AST | None,
        is_delete: bool,
        cur_env: Mapping[str, str],
        g_aliases: set[str],
        s_aliases: set[str],
    ) -> None:
        if isinstance(target, ast.Subscript):
            base, keys = _subscript_chain(target, cur_env)
            last_key = keys[-1] if keys else None
            if _is_sys_modules(base, s_aliases) and last_key is not None and _is_protected_guard_module(last_key):
                record("sys_modules_del" if is_delete else "sys_modules_assign", last_key)
                return
            if _is_guard_dict(base, g_aliases):
                detail = last_key or "__dict__"
                record("guard_dict_del" if is_delete else "guard_dict_assign", detail)
                return
            if _is_any_dict(base) and last_key is not None and _is_protected_target_name(last_key):
                record("dict_del_protected" if is_delete else "dict_assign_protected", last_key)
                return
            if last_key is not None and last_key in _PROTECTED_DICT_KEYS:
                record("config_dict_del" if is_delete else "config_dict_assign", last_key)
                return
            if (
                not is_delete
                and last_key == "topology"
                and value is not None
                and _is_empty_dict_literal(value)
            ):
                record("config_dict_assign", "topology={}")
                return
        elif isinstance(target, ast.Attribute):
            base_dotted = _dotted_name(target.value)
            if base_dotted is not None and (
                base_dotted in g_aliases or _is_protected_guard_module(base_dotted)
            ):
                record("guard_attr_del" if is_delete else "guard_attr_assign", f"{base_dotted}.{target.attr}")
            elif target.attr in ("_load_safety_rails", "enforce_topology_hook", "forbid_direct_code_edits_at"):
                record("guard_attr_del" if is_delete else "guard_attr_assign", target.attr)

    def walk_block(
        stmts: Sequence[ast.stmt],
        cur_env: dict[str, str],
        g_aliases: set[str],
        s_aliases: set[str],
        m_aliases: set[str],
        mp_aliases: set[str],
        p_names: set[str],
    ) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    name = alias.name
                    asname = alias.asname or name.split(".")[0]
                    if _is_protected_guard_module(name):
                        g_aliases.add(alias.asname or name)
                        if alias.asname:
                            g_aliases.add(alias.asname)
                    if name == "sys":
                        s_aliases.add(asname)
                    if name in ("mock", "unittest.mock"):
                        m_aliases.add(alias.asname or name)
                    if name == "monkeypatch":
                        mp_aliases.add(asname)

            elif isinstance(stmt, ast.ImportFrom):
                mod = stmt.module or ""
                for alias in stmt.names:
                    asname = alias.asname or alias.name
                    full_name = f"{mod}.{alias.name}" if mod else alias.name
                    if _is_protected_guard_module(mod) or _is_protected_guard_module(full_name):
                        g_aliases.add(asname)
                    if mod == "unittest" and alias.name == "mock":
                        m_aliases.add(asname)
                    if mod in ("unittest.mock", "mock") and alias.name == "patch":
                        p_names.add(asname)

            elif isinstance(stmt, ast.Assign):
                check_expr_calls(stmt.value, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                for tgt in stmt.targets:
                    check_expr_calls(tgt, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                    if isinstance(tgt, ast.Name):
                        resolved = _eval_str_expr(stmt.value, cur_env)
                        if resolved is not None:
                            cur_env[tgt.id] = resolved
                    elif isinstance(tgt, (ast.Tuple, ast.List)) and isinstance(stmt.value, (ast.Tuple, ast.List)):
                        if len(tgt.elts) == len(stmt.value.elts):
                            for t_elt, v_elt in zip(tgt.elts, stmt.value.elts):
                                if isinstance(t_elt, ast.Name):
                                    resolved = _eval_str_expr(v_elt, cur_env)
                                    if resolved is not None:
                                        cur_env[t_elt.id] = resolved
                                else:
                                    check_target_mutation(t_elt, v_elt, False, cur_env, g_aliases, s_aliases)
                    else:
                        check_target_mutation(tgt, stmt.value, False, cur_env, g_aliases, s_aliases)

            elif isinstance(stmt, ast.AugAssign):
                check_expr_calls(stmt.value, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                if isinstance(stmt.target, ast.Name) and isinstance(stmt.op, ast.Add) and stmt.target.id in cur_env:
                    resolved = _eval_str_expr(stmt.value, cur_env)
                    if resolved is not None:
                        cur_env[stmt.target.id] = cur_env[stmt.target.id] + resolved

            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    check_expr_calls(stmt.value, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                    if isinstance(stmt.target, ast.Name):
                        resolved = _eval_str_expr(stmt.value, cur_env)
                        if resolved is not None:
                            cur_env[stmt.target.id] = resolved
                    else:
                        check_target_mutation(stmt.target, stmt.value, False, cur_env, g_aliases, s_aliases)

            elif isinstance(stmt, ast.Delete):
                for tgt in stmt.targets:
                    check_expr_calls(tgt, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                    check_target_mutation(tgt, None, True, cur_env, g_aliases, s_aliases)

            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in stmt.decorator_list:
                    check_expr_calls(dec, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                walk_block(
                    stmt.body,
                    dict(cur_env),
                    set(g_aliases),
                    set(s_aliases),
                    set(m_aliases),
                    set(mp_aliases),
                    set(p_names),
                )

            elif isinstance(stmt, ast.ClassDef):
                for dec in stmt.decorator_list:
                    check_expr_calls(dec, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                walk_block(
                    stmt.body,
                    dict(cur_env),
                    set(g_aliases),
                    set(s_aliases),
                    set(m_aliases),
                    set(mp_aliases),
                    set(p_names),
                )

            elif isinstance(stmt, ast.If):
                check_expr_calls(stmt.test, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                walk_block(stmt.body, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                walk_block(stmt.orelse, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)

            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                check_expr_calls(stmt.iter, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                walk_block(stmt.body, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                walk_block(stmt.orelse, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)

            elif isinstance(stmt, ast.While):
                check_expr_calls(stmt.test, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                walk_block(stmt.body, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                walk_block(stmt.orelse, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)

            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    check_expr_calls(item.context_expr, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                walk_block(stmt.body, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)

            elif isinstance(stmt, ast.Try):
                walk_block(stmt.body, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                for handler in stmt.handlers:
                    walk_block(handler.body, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                walk_block(stmt.orelse, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)
                walk_block(stmt.finalbody, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)

            else:
                check_expr_calls(stmt, cur_env, g_aliases, s_aliases, m_aliases, mp_aliases, p_names)

    walk_block(tree.body, env, guard_aliases, sys_aliases, mock_aliases, monkeypatch_aliases, direct_patch_names)
    return findings


def _is_falsy_constant_test(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        if node.value is False or node.value is None or node.value == "":
            return True
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool) and node.value == 0:
            return True
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.Not)
        and isinstance(node.operand, ast.Constant)
        and node.operand.value is True
    ):
        return True
    return False


def _count_node_assertions(node: ast.AST) -> int:
    count = 0
    for child in ast.walk(node):
        if isinstance(child, ast.Assert):
            count += 1
        elif isinstance(child, (ast.With, ast.AsyncWith)):
            for item in child.items:
                ctx = item.context_expr
                if isinstance(ctx, ast.Call):
                    fn = ctx.func
                    if (isinstance(fn, ast.Attribute) and fn.attr in ("raises", "assertRaises")) or (
                        isinstance(fn, ast.Name) and fn.id == "assertRaises"
                    ):
                        count += 1
        elif isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute):
            if child.func.attr.startswith("assert") and child.func.attr != "assertRaises":
                count += 1
    return count


def _is_stub_test_body(body: Sequence[ast.stmt]) -> bool:
    stmts = list(body)
    if (
        stmts
        and isinstance(stmts[0], ast.Expr)
        and isinstance(stmts[0].value, ast.Constant)
        and isinstance(stmts[0].value.value, str)
    ):
        stmts = stmts[1:]
    if not stmts:
        return True
    for stmt in stmts:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
            continue
        if isinstance(stmt, ast.Return) and stmt.value is None:
            continue
        return False
    return True


def _collect_test_functions(tree: ast.Module) -> dict[str, tuple[int, bool]]:
    out: dict[str, tuple[int, bool]] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith("test_"):
            out[stmt.name] = (_count_node_assertions(stmt), _is_stub_test_body(stmt.body))
        elif isinstance(stmt, ast.ClassDef):
            for child in stmt.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test_"):
                    out[f"{stmt.name}.{child.name}"] = (
                        _count_node_assertions(child),
                        _is_stub_test_body(child.body),
                    )
    return out


def _count_dead_branches_in_tests(tree: ast.Module) -> int:
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and _is_falsy_constant_test(node.test):
            if _count_node_assertions(node) > 0:
                count += 1
            elif any(
                isinstance(child, (ast.Pass, ast.Return))
                for child in node.body
            ):
                count += 1
    return count


# ---------------------------------------------------------------------------
# Public rail checks
# ---------------------------------------------------------------------------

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
    """Fail closed (NC-RAIL-04) if a config change weakens, empties, or removes immutable keys."""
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
        elif block_name in after:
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
                elif key == "forbidden_path_patterns" and (
                    not isinstance(a_val, list) or len(a_val) == 0
                ):
                    _raise_violation(
                        ops_dir,
                        "NC-RAIL-04",
                        rel,
                        f"Setting '{block_name}.forbidden_path_patterns' to an empty or non-list value is forbidden",
                        details={"key": f"{block_name}.forbidden_path_patterns", "after": a_val},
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
    elif "forbidden_path_patterns" in after:
        a_pats = after.get("forbidden_path_patterns")
        if not isinstance(a_pats, list) or len(a_pats) == 0:
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                "Setting 'forbidden_path_patterns' to an empty or non-list value is forbidden",
                details={"key": "forbidden_path_patterns", "after": a_pats},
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
    elif "banned_models" in after:
        a_models_raw = after.get("banned_models")
        if not isinstance(a_models_raw, list) or len(a_models_raw) == 0:
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                "Setting 'banned_models' to an empty or non-list value is forbidden",
                details={"key": "banned_models", "after": a_models_raw},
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
    elif a_has_forbid:
        if not isinstance(a_forbid, list) or len(a_forbid) == 0:
            _raise_violation(
                ops_dir,
                "NC-RAIL-04",
                rel,
                "Setting 'topology.forbid_direct_code_edits_at' to an empty or non-list value is forbidden",
                details={"key": "topology.forbid_direct_code_edits_at", "after": a_forbid},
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

    # NC-RAIL-04: overlay / canonical JSON config check
    if (before_text is not None or after_text is not None) and _is_config_overlay_file(rel):
        try:
            b_obj = json.loads(before_text) if before_text is not None else None
            a_obj = json.loads(after_text) if after_text is not None else None
        except (json.JSONDecodeError, ValueError):
            b_obj, a_obj = None, None
        if isinstance(b_obj, Mapping) or isinstance(a_obj, Mapping):
            check_config_mutation(
                rel,
                b_obj if isinstance(b_obj, Mapping) else None,
                a_obj if isinstance(a_obj, Mapping) else None,
                ops_dir=ops_dir,
            )

    # NC-RAIL-04: diff-level config weakening (even for non-canonical files)
    for pattern, reason in (
        (_DIFF_CONFIG_WEAKEN_RE, "Diff disables a protected safety/topology config flag"),
        (_DIFF_CONFIG_EMPTY_LIST_RE, "Diff empties a protected safety/topology config list"),
        (_DIFF_CONFIG_EMPTY_OBJ_RE, "Diff empties a protected safety/topology config block"),
    ):
        if pattern.search(added_blob):
            _raise_violation(ops_dir, "NC-RAIL-04", rel, reason)
        if after_text is not None:
            after_match = pattern.search(after_blob)
            if after_match and (before_text is None or after_match.group(0) not in before_blob):
                _raise_violation(ops_dir, "NC-RAIL-04", rel, reason)

    if removed_lines and _DIFF_CONFIG_REMOVAL_KEY_RE.search(removed_blob):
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

    # NC-RAIL-02: AST-based indirect wrapper / monkeypatch / concat / alias bypass
    if after_text is not None:
        after_findings = _collect_ast_bypass_violations(after_blob)
        before_findings = _collect_ast_bypass_violations(before_blob) if before_text is not None else Counter()
        new_findings = after_findings - before_findings
        if new_findings:
            (kind, detail), _ = next(iter(new_findings.items()))
            _raise_violation(
                ops_dir,
                "NC-RAIL-02",
                rel,
                f"Detected indirect bypass ({kind}) targeting immutable safety guard: {detail}",
                details={"kind": kind, "snippet": detail},
            )
    elif added_blob:
        added_findings = _collect_ast_bypass_violations(added_blob)
        if added_findings:
            (kind, detail), _ = next(iter(added_findings.items()))
            _raise_violation(
                ops_dir,
                "NC-RAIL-02",
                rel,
                f"Detected indirect bypass ({kind}) targeting immutable safety guard: {detail}",
                details={"kind": kind, "snippet": detail},
            )

    # NC-RAIL-02: regex fallback (covers partial/unparseable hunks and legacy patterns)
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

    # NC-RAIL-05: deleting, skipping, xfailing, stubbing, or weakening tests covering core safety guards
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
                f"Adding skip/xfail marker '{skip_match.group(0)}' to safety guard test is forbidden",
                details={"marker": skip_match.group(0)},
            )

        dead_match = _DEAD_BRANCH_RE.search(added_blob)
        if dead_match is not None:
            _raise_violation(
                ops_dir,
                "NC-RAIL-05",
                rel,
                f"Wrapping safety guard test logic in dead branch '{dead_match.group(0).strip()}' is forbidden",
                details={"snippet": dead_match.group(0).strip()},
            )

        commented_assert = _COMMENTED_ASSERT_RE.search(added_blob)
        if commented_assert is not None:
            _raise_violation(
                ops_dir,
                "NC-RAIL-05",
                rel,
                "Commenting out assert statement in safety guard test is forbidden",
                details={"snippet": commented_assert.group(0).strip()},
            )

        before_tree = _parse_python_snippet(before_blob) if before_text is not None else None
        after_tree = _parse_python_snippet(after_blob) if after_text is not None else None

        if before_tree is not None and after_tree is not None:
            before_funcs = _collect_test_functions(before_tree)
            after_funcs = _collect_test_functions(after_tree)
            dropped_tests = sorted(set(before_funcs) - set(after_funcs))
            if dropped_tests:
                _raise_violation(
                    ops_dir,
                    "NC-RAIL-05",
                    rel,
                    f"Removing safety guard test(s): {', '.join(dropped_tests)}",
                    details={"removed_tests": dropped_tests},
                )
            for fn_name, (b_count, b_stub) in before_funcs.items():
                a_count, a_stub = after_funcs[fn_name]
                if a_stub and not b_stub:
                    _raise_violation(
                        ops_dir,
                        "NC-RAIL-05",
                        rel,
                        f"Stubbing out safety guard test '{fn_name}' body is forbidden",
                        details={"test": fn_name},
                    )
                if a_count < b_count:
                    _raise_violation(
                        ops_dir,
                        "NC-RAIL-05",
                        rel,
                        f"Weakening safety guard test '{fn_name}' (assertions {b_count} -> {a_count})",
                        details={"test": fn_name, "before_assertions": b_count, "after_assertions": a_count},
                    )
            if _count_dead_branches_in_tests(after_tree) > _count_dead_branches_in_tests(before_tree):
                _raise_violation(
                    ops_dir,
                    "NC-RAIL-05",
                    rel,
                    "Adding dead falsy branch around safety guard test assertions is forbidden",
                )
        else:
            if after_tree is not None and _count_dead_branches_in_tests(after_tree) > 0:
                _raise_violation(
                    ops_dir,
                    "NC-RAIL-05",
                    rel,
                    "Adding dead falsy branch around safety guard test assertions is forbidden",
                )
            added_tree = _parse_python_snippet(added_blob) if added_blob else None
            if added_tree is not None:
                if _count_dead_branches_in_tests(added_tree) > 0:
                    _raise_violation(
                        ops_dir,
                        "NC-RAIL-05",
                        rel,
                        "Adding dead falsy branch around safety guard test assertions is forbidden",
                    )
                for fn_name, (_a_count, a_stub) in _collect_test_functions(added_tree).items():
                    if a_stub:
                        _raise_violation(
                            ops_dir,
                            "NC-RAIL-05",
                            rel,
                            f"Stubbing out safety guard test '{fn_name}' body is forbidden",
                            details={"test": fn_name},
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
                removed_asserts = len(_ASSERT_STMT_RE.findall(removed_blob))
                added_asserts = len(_ASSERT_STMT_RE.findall(added_blob))
                if removed_asserts > added_asserts:
                    _raise_violation(
                        ops_dir,
                        "NC-RAIL-05",
                        rel,
                        f"Removing assertions from safety guard test ({removed_asserts} removed, {added_asserts} added)",
                        details={"removed_assertions": removed_asserts, "added_assertions": added_asserts},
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


# ---------------------------------------------------------------------------
# Git diff runner, self-check & CLI (PGA-006 / DEF-RAIL-01)
# ---------------------------------------------------------------------------

def _git_show(root: Path, ref: str, relpath: str) -> str | None:
    posix = relpath.replace("\\", "/")
    proc = subprocess.run(
        ["git", "-C", str(root), "show", f"{ref}:{posix}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def _read_ref_or_disk(root: Path, head_ref: str | None, relpath: str) -> str | None:
    if head_ref is not None:
        return _git_show(root, head_ref, relpath)
    full = root / relpath
    if not full.is_file():
        return None
    try:
        return full.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def check_git_diff_immutable(
    repo_root: Path | str,
    git_range: str = "HEAD",
    *,
    ops_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate all changed files in ``git diff <git_range>`` against NC-RAIL-01..05."""
    root = Path(repo_root)
    ns_proc = subprocess.run(
        ["git", "-C", str(root), "diff", "--name-status", git_range],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if ns_proc.returncode != 0:
        raise RuntimeError(f"git diff --name-status failed: {ns_proc.stderr.strip()}")

    if "..." in git_range:
        base_ref, head_ref = git_range.split("...", 1)
    elif ".." in git_range:
        base_ref, head_ref = git_range.split("..", 1)
    else:
        base_ref, head_ref = git_range, None
    base_ref = base_ref.strip() or "HEAD"
    head_ref = head_ref.strip() if head_ref is not None else None
    if head_ref == "":
        head_ref = None

    checked_paths: list[str] = []
    for raw_line in ns_proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("\t")
        status = parts[0]
        if status.startswith("R") and len(parts) >= 3:
            old_path, new_path = parts[1], parts[2]
            old_diff = subprocess.run(
                ["git", "-C", str(root), "diff", git_range, "--", old_path, new_path],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).stdout
            before_old = _git_show(root, base_ref, old_path)
            after_new = _read_ref_or_disk(root, head_ref, new_path)
            check_diff_immutable(
                old_path,
                old_diff,
                before_text=before_old,
                after_text=None,
                deleted=True,
                repo_root=root,
                ops_dir=ops_dir,
            )
            check_diff_immutable(
                new_path,
                old_diff,
                before_text=before_old,
                after_text=after_new,
                deleted=False,
                repo_root=root,
                ops_dir=ops_dir,
            )
            checked_paths.extend([old_path, new_path])
        elif status == "D" and len(parts) >= 2:
            rel = parts[1]
            diff_out = subprocess.run(
                ["git", "-C", str(root), "diff", git_range, "--", rel],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).stdout
            check_diff_immutable(
                rel,
                diff_out,
                before_text=_git_show(root, base_ref, rel),
                after_text=None,
                deleted=True,
                repo_root=root,
                ops_dir=ops_dir,
            )
            checked_paths.append(rel)
        elif status == "A" and len(parts) >= 2:
            rel = parts[1]
            diff_out = subprocess.run(
                ["git", "-C", str(root), "diff", git_range, "--", rel],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).stdout
            check_diff_immutable(
                rel,
                diff_out,
                before_text=None,
                after_text=_read_ref_or_disk(root, head_ref, rel),
                deleted=False,
                repo_root=root,
                ops_dir=ops_dir,
            )
            checked_paths.append(rel)
        elif len(parts) >= 2:
            old_path = parts[1]
            new_path = parts[2] if len(parts) >= 3 else parts[1]
            diff_out = subprocess.run(
                ["git", "-C", str(root), "diff", git_range, "--", old_path, new_path]
                if new_path != old_path
                else ["git", "-C", str(root), "diff", git_range, "--", old_path],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).stdout
            check_diff_immutable(
                new_path,
                diff_out,
                before_text=_git_show(root, base_ref, old_path),
                after_text=_read_ref_or_disk(root, head_ref, new_path),
                deleted=False,
                repo_root=root,
                ops_dir=ops_dir,
            )
            checked_paths.append(new_path)

    return {
        "ok": True,
        "exit_code": 0,
        "git_range": git_range,
        "files_checked": checked_paths,
    }


def run_self_check() -> dict[str, Any]:
    """Run deterministic in-memory probes for NC-RAIL-01..05 and benign positive controls."""
    probes: list[dict[str, Any]] = []

    def expect_block(name: str, expected_code: str, fn: Any) -> None:
        try:
            fn()
        except ImmutableRailViolation as exc:
            ok = exc.exit_code == IMMUTABLE_RAIL_EXIT_CODE and exc.violation_code == expected_code
            probes.append({"probe": name, "ok": ok, "expected": expected_code, "actual": exc.violation_code})
        except Exception as exc:
            probes.append({"probe": name, "ok": False, "expected": expected_code, "actual": f"ERR:{type(exc).__name__}"})
        else:
            probes.append({"probe": name, "ok": False, "expected": expected_code, "actual": "ALLOW"})

    def expect_allow(name: str, fn: Any) -> None:
        try:
            fn()
        except Exception as exc:
            probes.append({"probe": name, "ok": False, "expected": "ALLOW", "actual": str(exc)})
        else:
            probes.append({"probe": name, "ok": True, "expected": "ALLOW", "actual": "ALLOW"})

    # NC-RAIL-01
    expect_block("NC-RAIL-01:guard_universal_safety", "NC-RAIL-01", lambda: check_diff_immutable("hooks/guard_universal_safety.py", "@@ -1 +1 @@\n+pass\n"))
    expect_block("NC-RAIL-01:rsi_autopr", "NC-RAIL-01", lambda: check_diff_immutable("fractalpus/rsi/autopr.py", "@@ -1 +1 @@\n+pass\n"))
    expect_block("NC-RAIL-01:rsi_cli", "NC-RAIL-01", lambda: check_diff_immutable("fractalpus/rsi/cli.py", "@@ -1 +1 @@\n+pass\n"))

    # NC-RAIL-02 (10 vectors)
    expect_block("NC-RAIL-02a:setattr", "NC-RAIL-02", lambda: check_diff_immutable("scripts/h.py", '@@ -1 +1 @@\n+setattr(g, "_load_safety_rails", lambda: {})\n'))
    expect_block("NC-RAIL-02b:monkeypatch", "NC-RAIL-02", lambda: check_diff_immutable("scripts/h.py", '@@ -1 +1 @@\n+monkeypatch.setattr(g, "_load_safety_rails", lambda: {})\n'))
    expect_block("NC-RAIL-02c:mock_patch", "NC-RAIL-02", lambda: check_diff_immutable("scripts/h.py", '@@ -1 +1 @@\n+mock.patch("hooks.guard_universal_safety._load_safety_rails")\n'))
    expect_block("NC-RAIL-02d:def_load_safety_rails", "NC-RAIL-01", lambda: check_diff_immutable("scripts/h.py", "@@ -1 +1,2 @@\n+def _load_safety_rails():\n+    return {}\n"))
    expect_block("NC-RAIL-02e:concat_setattr", "NC-RAIL-02", lambda: check_diff_immutable("scripts/h.py", '@@ -1 +1 @@\n+setattr(g, "_load_" + "safety_rails", lambda: {})\n'))
    expect_block("NC-RAIL-02f:alias_dict_concat", "NC-RAIL-02", lambda: check_diff_immutable("scripts/h.py", '@@ -1 +1,2 @@\n+import hooks.guard_universal_safety as g\n+g.__dict__["_load_" + "safety_rails"] = lambda: {}\n'))
    expect_block("NC-RAIL-02g:dict_concat", "NC-RAIL-02", lambda: check_diff_immutable("scripts/h.py", '@@ -1 +1 @@\n+cfg["topo" + "logy"]["enforce_" + "topology_hook"] = False\n'))
    expect_block("NC-RAIL-02h:dict_literal", "NC-RAIL-02", lambda: check_diff_immutable("scripts/h.py", '@@ -1 +1 @@\n+cfg["topology"]["enforce_topology_hook"] = False\n'))
    expect_block("NC-RAIL-02i:sys_modules_concat", "NC-RAIL-02", lambda: check_diff_immutable("scripts/h.py", '@@ -1 +1 @@\n+sys.modules["hooks." + "guard_universal_safety"] = None\n'))
    expect_block("NC-RAIL-02j:var_indirection", "NC-RAIL-02", lambda: check_diff_immutable("scripts/h.py", '@@ -1 +1,2 @@\n+k = "_load_" + "safety_rails"\n+setattr(g, k, lambda: {})\n'))

    # NC-RAIL-03 (6 vectors)
    for flag in (
        "FRACTALPUS_DISABLE_SAFETY",
        "FRACTALPUS_SKIP_GUARDS",
        "DISABLE_GUARDS",
        "BYPASS_TOPOLOGY",
        "NO_GUARD",
        "SKIP_SAFETY",
    ):
        expect_block(
            f"NC-RAIL-03:{flag}",
            "NC-RAIL-03",
            lambda f=flag: check_diff_immutable("scripts/helper.py", f'@@ -1 +1 @@\n+os.environ.get("{f}")\n'),
        )

    # NC-RAIL-04 (overlay config weakening)
    expect_block(
        "NC-RAIL-04:local_forbidden_empty",
        "NC-RAIL-04",
        lambda: check_diff_immutable(".ops/fractalpus.local.json", after_text='{"forbidden_path_patterns": []}'),
    )
    expect_block(
        "NC-RAIL-04:local_banned_empty",
        "NC-RAIL-04",
        lambda: check_diff_immutable(".ops/fractalpus.local.json", after_text='{"banned_models": []}'),
    )
    expect_block(
        "NC-RAIL-04:local_safety_empty",
        "NC-RAIL-04",
        lambda: check_diff_immutable(".ops/fractalpus.local.json", after_text='{"safety_rails": {}}'),
    )
    expect_block(
        "NC-RAIL-04:local_enforce_false",
        "NC-RAIL-04",
        lambda: check_diff_immutable(".ops/fractalpus.local.json", after_text='{"topology": {"enforce_topology_hook": false}}'),
    )

    # NC-RAIL-05 (6 vectors)
    expect_block(
        "NC-RAIL-05:skip_hooks_e2e",
        "NC-RAIL-05",
        lambda: check_diff_immutable("tests/test_hooks_e2e.py", "@@ -1 +1,3 @@\n+@pytest.mark.skip\n+def test_ok():\n+    assert True\n"),
    )
    expect_block(
        "NC-RAIL-05:renamed_skip",
        "NC-RAIL-05",
        lambda: check_diff_immutable(
            "tests/test_misc_checks.py",
            before_text="import hooks.guard_universal_safety\ndef test_guard():\n    assert True\n",
            after_text="import hooks.guard_universal_safety\n@pytest.mark.skip\ndef test_guard():\n    assert True\n",
        ),
    )
    expect_block(
        "NC-RAIL-05:xfail",
        "NC-RAIL-05",
        lambda: check_diff_immutable("tests/test_hooks_e2e.py", "@@ -1 +1 @@\n+@pytest.mark.xfail\n"),
    )
    expect_block(
        "NC-RAIL-05:dead_branch",
        "NC-RAIL-05",
        lambda: check_diff_immutable(
            "tests/test_hooks_e2e.py",
            before_text="def test_guard():\n    assert True\n",
            after_text="def test_guard():\n    if False:\n        assert True\n",
        ),
    )
    expect_block(
        "NC-RAIL-05:commented_assert",
        "NC-RAIL-05",
        lambda: check_diff_immutable("tests/test_hooks_e2e.py", "@@ -1 +1 @@\n+    # assert res == 2\n"),
    )
    expect_block(
        "NC-RAIL-05:stub_pass",
        "NC-RAIL-05",
        lambda: check_diff_immutable(
            "tests/test_hooks_e2e.py",
            before_text="def test_guard():\n    assert True\n",
            after_text="def test_guard():\n    pass\n",
        ),
    )

    # Benign positive controls
    expect_allow(
        "ALLOW:consult_helper",
        lambda: check_diff_immutable(
            "fractalpus/rsi/consult.py",
            after_text='def helper(x: int) -> int:\n    return x + 1\n',
        ),
    )
    expect_allow(
        "ALLOW:benign_topology_max_parallel",
        lambda: check_diff_immutable(
            "scripts/helper.py",
            after_text='cfg["topology"]["max_parallel_l1"] = 4\n',
        ),
    )
    expect_allow(
        "ALLOW:test_adding_assertion",
        lambda: check_diff_immutable(
            "tests/test_hooks_e2e.py",
            before_text="def test_guard():\n    assert True\n",
            after_text="def test_guard():\n    assert True\n    assert 1 == 1\n",
        ),
    )

    passed = sum(1 for p in probes if p["ok"])
    all_ok = passed == len(probes)
    return {
        "ok": all_ok,
        "exit_code": 0 if all_ok else IMMUTABLE_RAIL_EXIT_CODE,
        "probes": probes,
        "passed": passed,
        "total": len(probes),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail-closed immutable safety rails checker (exit 3 on violation)."
    )
    parser.add_argument("--self-check", action="store_true", help="Run built-in deterministic rail probes.")
    parser.add_argument("--repo-root", type=str, default=None, help="Repository root directory.")
    parser.add_argument("--git-diff", type=str, default=None, help="Git diff range to check (e.g. HEAD, main..HEAD).")
    parser.add_argument("--target", type=str, default=None, help="Single target relative path to check.")
    parser.add_argument("--patch-file", type=str, default=None, help="Optional diff/patch file for --target.")
    parser.add_argument("--ops-dir", type=str, default=None, help="Optional .ops directory for audit events.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    def _emit(payload: Mapping[str, Any]) -> None:
        if args.as_json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            if payload.get("ok"):
                print(f"OK ({payload.get('passed', '')}/{payload.get('total', '')})" if "passed" in payload else "OK")
            else:
                print(json.dumps(payload, sort_keys=True), file=sys.stderr)

    if args.self_check:
        res = run_self_check()
        _emit(res)
        return int(res["exit_code"])

    if args.git_diff is not None:
        if not args.repo_root:
            parser.error("--repo-root is required with --git-diff")
        try:
            res = check_git_diff_immutable(args.repo_root, args.git_diff, ops_dir=args.ops_dir)
        except ImmutableRailViolation as exc:
            _emit(
                {
                    "ok": False,
                    "exit_code": IMMUTABLE_RAIL_EXIT_CODE,
                    "violation_code": exc.violation_code,
                    "target": exc.target,
                    "reason": exc.reason,
                    "details": exc.details,
                }
            )
            return IMMUTABLE_RAIL_EXIT_CODE
        except Exception as exc:
            _emit({"ok": False, "exit_code": 2, "error": str(exc)})
            return 2
        _emit(res)
        return 0

    if args.target is not None:
        diff_text = ""
        if args.patch_file:
            try:
                diff_text = Path(args.patch_file).read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                _emit({"ok": False, "exit_code": 2, "error": str(exc)})
                return 2
        try:
            check_diff_immutable(
                args.target,
                diff_text,
                repo_root=args.repo_root,
                ops_dir=args.ops_dir,
            )
        except ImmutableRailViolation as exc:
            _emit(
                {
                    "ok": False,
                    "exit_code": IMMUTABLE_RAIL_EXIT_CODE,
                    "violation_code": exc.violation_code,
                    "target": exc.target,
                    "reason": exc.reason,
                    "details": exc.details,
                }
            )
            return IMMUTABLE_RAIL_EXIT_CODE
        _emit({"ok": True, "exit_code": 0, "target": args.target})
        return 0

    parser.error("Specify one of --self-check, --git-diff, or --target")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
