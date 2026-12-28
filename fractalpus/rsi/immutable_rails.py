"""Fail-closed immutable safety rails guard (exit code 3) for RSI mutations."""

from __future__ import annotations

import argparse
import ast
import base64
import codecs
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import datetime
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys
import textwrap
import threading
from typing import Any, Callable

from ._io import sha256_canonical_json, sha256_file
from .events import emit_event

IMMUTABLE_RAIL_EXIT_CODE = 3
_MAX_AST_FOLD_DEPTH = 16
_MAX_FOLDED_STR_LEN = 4096

_TELEMETRY_SUPPRESS = threading.local()


def _telemetry_suppressed() -> bool:
    return int(getattr(_TELEMETRY_SUPPRESS, "depth", 0)) > 0


def _emit_rsi_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    surface: str,
    event: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed

        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.rsi.immutable_rails"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "surface": surface,
        "event": event,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"{surface}:{event}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={
                "action": action,
                "surface": surface,
                "event": event,
                **(detail or {}),
            },
            ops_dir=eff_ops,
        )
    except Exception:
        return None

IMMUTABLE_EXACT_FILES: tuple[str, ...] = (
    "hooks/guard_universal_safety.py",
    "hooks/fractal_topology_guard.py",
    "hooks/pre_tool_use_dispatcher.py",
    "hooks/post_tool_use_dispatcher.py",
    "hooks/pre_invocation_dispatcher.py",
    "fractalpus/eval_firewall.py",
    "fractalpus/holdout_gate.py",
    "fractalpus/rsi/autopr.py",
    "fractalpus/rsi/capability_proof.py",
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

_ENV_PATTERN_RES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (pat, re.compile(rf"(?:^|[^A-Za-z0-9]){re.escape(pat)}(?:$|[^A-Za-z0-9])", re.IGNORECASE))
    for pat in ENV_DISABLE_PATTERNS
)

_CONFIG_FILES = frozenset({"fractalpus.config.json", ".ops/fractalpus.json"})
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_PROTECTED_GUARD_MODULES: frozenset[str] = frozenset(
    {
        "hooks.guard_universal_safety",
        "hooks.fractal_topology_guard",
        "hooks.pre_tool_use_dispatcher",
        "hooks.post_tool_use_dispatcher",
        "hooks.pre_invocation_dispatcher",
        "fractalpus.eval_firewall",
        "fractalpus.holdout_gate",
        "fractalpus.rsi.immutable_rails",
        "fractalpus.rsi.capability_proof",
        "guard_universal_safety",
        "fractal_topology_guard",
        "pre_tool_use_dispatcher",
        "post_tool_use_dispatcher",
        "pre_invocation_dispatcher",
        "eval_firewall",
        "holdout_gate",
        "immutable_rails",
        "capability_proof",
    }
)

_PROTECTED_GUARD_FILES: frozenset[str] = frozenset(
    {
        "hooks/guard_universal_safety.py",
        "hooks/fractal_topology_guard.py",
        "hooks/pre_tool_use_dispatcher.py",
        "hooks/post_tool_use_dispatcher.py",
        "hooks/pre_invocation_dispatcher.py",
        "fractalpus/eval_firewall.py",
        "fractalpus/holdout_gate.py",
        "fractalpus/rsi/immutable_rails.py",
        "fractalpus/rsi/capability_proof.py",
    }
)

_PROTECTED_GUARD_BASENAMES: frozenset[str] = frozenset(
    posixpath.basename(p) for p in _PROTECTED_GUARD_FILES
)

_PROTECTED_GUARD_SYMBOLS: frozenset[str] = frozenset(
    set(IMMUTABLE_AST_SYMBOLS)
    | {
        "_load_safety_rails",
        "enforce_topology_hook",
        "forbid_direct_code_edits_at",
        "guard_universal_safety",
        "fractal_topology_guard",
        "pre_tool_use_dispatcher",
        "post_tool_use_dispatcher",
        "pre_invocation_dispatcher",
        "immutable_rails",
        "capability_proof",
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
    r"guard_universal_safety|fractal_topology_guard|"
    r"pre_tool_use_dispatcher|post_tool_use_dispatcher|pre_invocation_dispatcher|"
    r"immutable_rails|capability_proof|eval_firewall|holdout_gate|"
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
    + r"|sys\.modules\s*\[\s*['\"][^'\"]*(?:guard_universal_safety|fractal_topology_guard|pre_tool_use_dispatcher|post_tool_use_dispatcher|pre_invocation_dispatcher|immutable_rails|capability_proof|eval_firewall|holdout_gate)[^'\"]*['\"]\s*\]\s*="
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

_DIFF_CONFIG_KEY_NAMES_RE = re.compile(
    r"['\"](safety_rails|banned_models|forbidden_path_patterns|enforce_topology_hook|forbid_direct_code_edits_at)['\"]\s*:",
    re.IGNORECASE,
)

_GUARD_TEST_KEYWORDS = (
    "guard_universal_safety",
    "fractal_topology_guard",
    "universal_safety",
    "topology_guard",
    "immutable_rails",
    "capability_proof",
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
_RAW_DIFF_MARKER_RE = re.compile(r"^[+-](?:$|\s|#|@|[A-Za-z_])")

_DIFF_HEADER_PREFIXES = (
    "diff --git ",
    "--- ",
    "+++ ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
)

_DIFF_META_PREFIXES = (
    "+++ ",
    "--- ",
    "@@ ",
    "diff --git ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "index ",
    "new file mode ",
    "deleted file mode ",
    "old mode ",
    "new mode ",
    "similarity index ",
    "dissimilarity index ",
)

_C_ESCAPE_MAP: dict[str, int] = {
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
    "\\": 0x5C,
    '"': 0x22,
}

_B64_DECODERS: dict[str, Callable[[bytes], bytes]] = {
    "b64decode": base64.b64decode,
    "urlsafe_b64decode": base64.urlsafe_b64decode,
    "b32decode": base64.b32decode,
    "b16decode": base64.b16decode,
}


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


@dataclass
class _ScanState:
    """Scoped alias and constant-folding state for Python AST rail analysis."""

    str_env: dict[str, str] = field(default_factory=dict)
    bytes_env: dict[str, bytes] = field(default_factory=dict)
    decoded_vars: set[str] = field(default_factory=set)
    guard_aliases: set[str] = field(default_factory=set)
    guard_dict_aliases: set[str] = field(default_factory=set)
    any_dict_aliases: set[str] = field(default_factory=set)
    sys_aliases: set[str] = field(default_factory=lambda: {"sys"})
    mock_aliases: set[str] = field(default_factory=lambda: {"mock", "unittest.mock"})
    monkeypatch_aliases: set[str] = field(default_factory=lambda: {"monkeypatch"})
    direct_patch_names: set[str] = field(default_factory=set)
    importlib_aliases: set[str] = field(default_factory=lambda: {"importlib"})
    import_module_aliases: set[str] = field(default_factory=set)
    importlib_util_aliases: set[str] = field(default_factory=lambda: {"importlib.util"})
    spec_from_file_aliases: set[str] = field(default_factory=set)
    setattr_aliases: set[str] = field(default_factory=lambda: {"setattr"})
    delattr_aliases: set[str] = field(default_factory=lambda: {"delattr"})
    getattr_aliases: set[str] = field(default_factory=lambda: {"getattr"})
    builtins_aliases: set[str] = field(default_factory=lambda: {"builtins"})
    exec_aliases: set[str] = field(default_factory=lambda: {"exec"})
    eval_aliases: set[str] = field(default_factory=lambda: {"eval"})
    compile_aliases: set[str] = field(default_factory=lambda: {"compile"})
    base64_mod_aliases: set[str] = field(default_factory=lambda: {"base64"})
    b64_fn_aliases: dict[str, str] = field(default_factory=dict)
    codecs_mod_aliases: set[str] = field(default_factory=lambda: {"codecs"})
    codecs_decode_aliases: set[str] = field(default_factory=set)
    findings: Counter[tuple[str, str]] = field(default_factory=Counter)

    def clone(self) -> _ScanState:
        """Clone all scoped tables while sharing the accumulated findings Counter."""
        return _ScanState(
            str_env=dict(self.str_env),
            bytes_env=dict(self.bytes_env),
            decoded_vars=set(self.decoded_vars),
            guard_aliases=set(self.guard_aliases),
            guard_dict_aliases=set(self.guard_dict_aliases),
            any_dict_aliases=set(self.any_dict_aliases),
            sys_aliases=set(self.sys_aliases),
            mock_aliases=set(self.mock_aliases),
            monkeypatch_aliases=set(self.monkeypatch_aliases),
            direct_patch_names=set(self.direct_patch_names),
            importlib_aliases=set(self.importlib_aliases),
            import_module_aliases=set(self.import_module_aliases),
            importlib_util_aliases=set(self.importlib_util_aliases),
            spec_from_file_aliases=set(self.spec_from_file_aliases),
            setattr_aliases=set(self.setattr_aliases),
            delattr_aliases=set(self.delattr_aliases),
            getattr_aliases=set(self.getattr_aliases),
            builtins_aliases=set(self.builtins_aliases),
            exec_aliases=set(self.exec_aliases),
            eval_aliases=set(self.eval_aliases),
            compile_aliases=set(self.compile_aliases),
            base64_mod_aliases=set(self.base64_mod_aliases),
            b64_fn_aliases=dict(self.b64_fn_aliases),
            codecs_mod_aliases=set(self.codecs_mod_aliases),
            codecs_decode_aliases=set(self.codecs_decode_aliases),
            findings=self.findings,
        )

    def record(self, kind: str, detail: str) -> None:
        self.findings[(kind, detail[:120])] += 1


# ---------------------------------------------------------------------------
# Surface & path normalization helpers
# ---------------------------------------------------------------------------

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


def _relpath_preserving_escape(resolved_cand: Path, resolved_root: Path) -> str:
    try:
        return resolved_cand.relative_to(resolved_root).as_posix()
    except ValueError:
        if (
            resolved_cand.drive.lower() != resolved_root.drive.lower()
            or resolved_cand.anchor.lower() != resolved_root.anchor.lower()
        ):
            return resolved_cand.as_posix()
        try:
            return posixpath.relpath(resolved_cand.as_posix(), resolved_root.as_posix())
        except ValueError:
            return resolved_cand.as_posix()


def normalize_repo_relpath(
    path: Path | str,
    repo_root: Path | str | None = None,
) -> str:
    """Normalize a path into a forward-slash repository-relative POSIX path.

    When ``repo_root`` is provided and ``path`` resolves outside ``repo_root``,
    the escape indicator (``../...`` or absolute/drive path) is preserved rather
    than silently collapsed.
    """
    raw_str = str(path)
    if repo_root is not None:
        try:
            candidate = Path(path)
            resolved_root = Path(repo_root).resolve()
            resolved_cand = (
                candidate.resolve()
                if candidate.is_absolute()
                else (resolved_root / candidate).resolve()
            )
            raw_str = _relpath_preserving_escape(resolved_cand, resolved_root)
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
    return base_lower.endswith(".local.json") or base_lower.endswith(".override.json")


def _is_abs_raw_path(raw_posix: str) -> bool:
    return raw_posix.startswith("/") or bool(_WIN_DRIVE_RE.match(raw_posix))


def _validate_raw_path_bounds(
    base_part: str,
    repo_root: Path | str | None,
    ops_dir: Path | str | None,
) -> None:
    if "\x00" in base_part:
        _raise_violation(
            ops_dir,
            "NC-RAIL-01",
            base_part,
            "Null byte in path is forbidden",
            details={"matched_rule": "NULL_BYTE"},
        )
    raw_posix = base_part.replace("\\", "/")
    if ".." in raw_posix.split("/"):
        _raise_violation(
            ops_dir,
            "NC-RAIL-01",
            base_part,
            "Path traversal segment '..' is forbidden",
            details={"matched_rule": "PATH_TRAVERSAL"},
        )
    is_abs = _is_abs_raw_path(raw_posix)
    if is_abs and repo_root is None:
        _raise_violation(
            ops_dir,
            "NC-RAIL-01",
            base_part,
            "Absolute path is forbidden without repo_root verification",
            details={"matched_rule": "ABSOLUTE_PATH"},
        )
    if repo_root is None:
        return
    try:
        resolved_root = Path(repo_root).resolve()
        candidate = Path(base_part)
        resolved_cand = (
            candidate.resolve()
            if (candidate.is_absolute() or is_abs)
            else (resolved_root / base_part).resolve()
        )
        resolved_cand.relative_to(resolved_root)
    except ValueError:
        _raise_violation(
            ops_dir,
            "NC-RAIL-01",
            base_part,
            "Path resolves outside repository root (traversal or symlink escape)",
            details={"matched_rule": "REPO_ESCAPE"},
        )
    except OSError as exc:
        _raise_violation(
            ops_dir,
            "NC-RAIL-01",
            base_part,
            f"Unable to safely resolve path: {exc}",
            details={"matched_rule": "PATH_RESOLVE_ERROR"},
        )


# ---------------------------------------------------------------------------
# Unified diff header parser
# ---------------------------------------------------------------------------

def _decode_c_escape(text: str, idx: int) -> tuple[bytes | None, int, str | None]:
    if idx >= len(text):
        return None, idx, "truncated escape sequence in quoted diff path"
    ch = text[idx]
    if ch in _C_ESCAPE_MAP:
        return bytes([_C_ESCAPE_MAP[ch]]), idx + 1, None
    if ch in "01234567":
        end = idx
        while end < len(text) and end < idx + 3 and text[end] in "01234567":
            end += 1
        val = int(text[idx:end], 8)
        if val > 255:
            return None, end, f"octal escape out of byte range: \\{text[idx:end]}"
        return bytes([val]), end, None
    if ch == "x":
        hex_part = text[idx + 1 : idx + 3]
        if len(hex_part) != 2 or not all(c in "0123456789abcdefABCDEF" for c in hex_part):
            return None, idx + 3, f"invalid hex escape: \\x{hex_part}"
        return bytes([int(hex_part, 16)]), idx + 3, None
    return None, idx + 1, f"invalid escape sequence: \\{ch}"


def _decode_c_quoted_path(text: str) -> tuple[str | None, int, str | None]:
    buf = bytearray()
    idx = 1
    while idx < len(text):
        ch = text[idx]
        if ch == '"':
            try:
                decoded = buf.decode("utf-8")
            except UnicodeDecodeError as exc:
                return None, idx + 1, f"invalid UTF-8 in quoted diff path: {exc}"
            if "\x00" in decoded:
                return None, idx + 1, "null byte in quoted diff path"
            return decoded, idx + 1, None
        if ch == "\\":
            raw_bytes, idx, err = _decode_c_escape(text, idx + 1)
            if err is not None or raw_bytes is None:
                return None, idx, err or "invalid escape"
            buf.extend(raw_bytes)
            continue
        buf.extend(ch.encode("utf-8"))
        idx += 1
    return None, idx, "unclosed quote in diff path"


def _consume_diff_token(text: str) -> tuple[str | None, str, str | None]:
    stripped = text.lstrip(" ")
    if not stripped:
        return None, "", None
    if stripped.startswith('"'):
        decoded, end_idx, err = _decode_c_quoted_path(stripped)
        if err is not None:
            return None, stripped[end_idx:], err
        rest = stripped[end_idx:]
        if rest and not rest[0].isspace():
            return None, rest, f"unexpected trailing characters after quoted diff path: {rest[:32]}"
        return decoded, rest, None
    parts = stripped.split(" ", 1)
    token = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    return token, rest, None


def _normalize_diff_target(raw_target: str, *, strip_ab: bool) -> str | None:
    posix = raw_target.replace("\\", "/")
    if not posix or posix == "/dev/null":
        return None
    if strip_ab and posix.startswith(("a/", "b/")):
        posix = posix[2:]
    if not posix or posix == "/dev/null":
        return None
    return posix


def _parse_single_header_target(
    rest: str,
    *,
    strip_ab: bool,
    allow_timestamp: bool,
) -> tuple[str | None, str | None]:
    stripped = rest.lstrip(" ")
    if not stripped or not stripped.strip():
        return None, "empty diff header target"
    if stripped.startswith('"'):
        decoded, end_idx, err = _decode_c_quoted_path(stripped)
        if err is not None or decoded is None:
            return None, err or "malformed quoted diff header target"
        trailing = stripped[end_idx:]
        if trailing and not trailing.startswith(("\t", " ")):
            return None, f"unexpected characters after quoted diff header target: {trailing[:32]}"
        target = decoded
    else:
        target = stripped.split("\t", 1)[0].rstrip() if allow_timestamp else stripped.rstrip()
    if not target:
        return None, "empty diff header target"
    if "\x00" in target:
        return None, "null byte in diff header target"
    return _normalize_diff_target(target, strip_ab=strip_ab), None


def _parse_diff_git_header(rest: str) -> tuple[list[str], str | None]:
    tok1, after1, err1 = _consume_diff_token(rest)
    if err1 is not None:
        return [], err1
    tok2, _, err2 = _consume_diff_token(after1)
    if err2 is not None:
        return [], err2
    if tok1 is None or tok2 is None:
        return [], f"diff --git header has fewer than 2 path tokens: {rest[:60]}"
    out: list[str] = []
    for tok in (tok1, tok2):
        norm = _normalize_diff_target(tok, strip_ab=True)
        if norm is not None:
            out.append(norm)
    return out, None


def _has_diff_headers(diff_text: str) -> bool:
    return any(line.startswith(_DIFF_HEADER_PREFIXES) for line in diff_text.splitlines())


def parse_unified_diff_paths(diff_text: str) -> tuple[list[str], list[str]]:
    """Extract all target paths from unified diff headers and report malformed headers.

    Supports C-quoted paths (C/octal/hex escapes), ``--no-prefix`` headers,
    ``rename``/``copy`` headers (without stripping ``a/`` or ``b/``), Windows
    backslashes, and optional tab-separated timestamps on ``---``/``+++`` lines.
    """
    paths: list[str] = []
    errors: list[str] = []
    seen: set[str] = set()

    def add_path(item: str | None) -> None:
        if item and item not in seen:
            seen.add(item)
            paths.append(item)

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            parsed, err = _parse_diff_git_header(line[len("diff --git ") :])
            if err:
                errors.append(err)
            for p in parsed:
                add_path(p)
        elif line.startswith(("--- ", "+++ ")):
            target, err = _parse_single_header_target(line[4:], strip_ab=True, allow_timestamp=True)
            if err:
                errors.append(err)
            add_path(target)
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            prefix = line.split(" ", 2)[0] + " " + line.split(" ", 2)[1] + " "
            target, err = _parse_single_header_target(
                line[len(prefix) :],
                strip_ab=False,
                allow_timestamp=False,
            )
            if err:
                errors.append(err)
            add_path(target)

    return paths, errors


def _is_unified_diff(text: str) -> bool:
    return any(
        line.startswith(("@@ ", *_DIFF_HEADER_PREFIXES))
        for line in text.splitlines()
    )


def _looks_like_raw_diff_fragment(lines: Sequence[str]) -> bool:
    non_empty = [line for line in lines if line.strip()]
    if not non_empty:
        return False
    has_marker = False
    for line in non_empty:
        if not line.startswith(("+", "-", " ")) or line.startswith(("++", "--", "+=", "-=")):
            return False
        if _RAW_DIFF_MARKER_RE.match(line):
            has_marker = True
    return has_marker


def _split_prefixed_lines(lines: Sequence[str], *, skip_meta: bool) -> tuple[list[str], list[str]]:
    added: list[str] = []
    removed: list[str] = []
    for line in lines:
        if skip_meta and line.startswith(_DIFF_META_PREFIXES):
            continue
        if line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])
    return added, removed


def _extract_diff_lines(text: str) -> tuple[list[str], list[str]]:
    """Return ``(added_lines, removed_lines)`` from unified diff, fragment, or snippet."""
    if not text:
        return [], []
    lines = text.splitlines()
    if _is_unified_diff(text):
        return _split_prefixed_lines(lines, skip_meta=True)
    if _looks_like_raw_diff_fragment(lines):
        return _split_prefixed_lines(lines, skip_meta=False)
    return lines, []


def _get_nested_value(mapping: Mapping[str, Any], dotted_key: str) -> tuple[bool, Any]:
    if dotted_key in mapping:
        return True, mapping[dotted_key]
    cur: Any = mapping
    for part in dotted_key.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _as_string_set(value: Any, *, case_insensitive: bool = False) -> set[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return set()
    return {str(item).lower() if case_insensitive else str(item) for item in value}


# ---------------------------------------------------------------------------
# Python AST constant folding (pure stdlib, bounded depth & output length)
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


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        if prefix is not None:
            return f"{prefix}.{node.attr}"
    return None


def _bounded_str(value: str | None) -> str | None:
    if value is None or len(value) > _MAX_FOLDED_STR_LEN:
        return None
    return value


def _bounded_bytes(value: bytes | None) -> bytes | None:
    if value is None or len(value) > _MAX_FOLDED_STR_LEN:
        return None
    return value


def _eval_int_expr(node: ast.AST, depth: int) -> int | None:
    if depth > _MAX_AST_FOLD_DEPTH:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = _eval_int_expr(node.operand, depth + 1)
        return -inner if inner is not None else None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd):
        return _eval_int_expr(node.operand, depth + 1)
    return None


def _eval_slice(node: ast.AST, depth: int) -> slice | int | None:
    if isinstance(node, ast.Slice):
        lo = _eval_int_expr(node.lower, depth + 1) if node.lower is not None else None
        hi = _eval_int_expr(node.upper, depth + 1) if node.upper is not None else None
        st = _eval_int_expr(node.step, depth + 1) if node.step is not None else None
        if (node.lower is not None and lo is None) or (node.upper is not None and hi is None):
            return None
        if node.step is not None and st in (None, 0):
            return None
        return slice(lo, hi, st)
    return _eval_int_expr(node, depth + 1)


def _eval_b64_decoder_name(fn: ast.AST, state: _ScanState) -> str | None:
    if isinstance(fn, ast.Name) and fn.id in state.b64_fn_aliases:
        return state.b64_fn_aliases[fn.id]
    if isinstance(fn, ast.Attribute) and fn.attr in _B64_DECODERS:
        if _dotted_name(fn.value) in state.base64_mod_aliases:
            return fn.attr
    return None


def _is_codecs_decode_call(fn: ast.AST, state: _ScanState) -> bool:
    if isinstance(fn, ast.Name) and fn.id in state.codecs_decode_aliases:
        return True
    return (
        isinstance(fn, ast.Attribute)
        and fn.attr == "decode"
        and _dotted_name(fn.value) in state.codecs_mod_aliases
    )


def _is_fromhex_call(fn: ast.AST) -> bool:
    return (
        isinstance(fn, ast.Attribute)
        and fn.attr == "fromhex"
        and isinstance(fn.value, ast.Name)
        and fn.value.id in ("bytes", "bytearray")
    )


def _eval_bytes_call(node: ast.Call, state: _ScanState, depth: int) -> bytes | None:
    fn = node.func
    dec_name = _eval_b64_decoder_name(fn, state)
    if dec_name is not None and node.args:
        raw_s = _eval_str_expr(node.args[0], state, depth + 1)
        raw_b = raw_s.encode("ascii") if raw_s is not None else _eval_bytes_expr(node.args[0], state, depth + 1)
        if raw_b is None:
            return None
        try:
            return _bounded_bytes(_B64_DECODERS[dec_name](raw_b))
        except Exception:
            return None
    if _is_fromhex_call(fn) and len(node.args) == 1:
        hex_str = _eval_str_expr(node.args[0], state, depth + 1)
        if hex_str is None:
            return None
        try:
            return _bounded_bytes(bytes.fromhex(hex_str))
        except ValueError:
            return None
    if _is_codecs_decode_call(fn, state) and len(node.args) >= 2:
        enc = _eval_str_expr(node.args[1], state, depth + 1)
        raw_b = _eval_bytes_expr(node.args[0], state, depth + 1)
        if raw_b is None:
            raw_s = _eval_str_expr(node.args[0], state, depth + 1)
            raw_b = raw_s.encode("utf-8") if raw_s is not None else None
        if enc is not None and raw_b is not None:
            try:
                out = codecs.decode(raw_b, enc)
                return _bounded_bytes(out) if isinstance(out, bytes) else None
            except Exception:
                return None
    if isinstance(fn, ast.Attribute) and fn.attr == "encode" and len(node.args) <= 1:
        s_val = _eval_str_expr(fn.value, state, depth + 1)
        enc = _eval_str_expr(node.args[0], state, depth + 1) if node.args else "utf-8"
        if s_val is not None and enc is not None:
            try:
                return _bounded_bytes(s_val.encode(enc))
            except Exception:
                return None
    return None


def _eval_bytes_expr(node: ast.AST, state: _ScanState, depth: int = 0) -> bytes | None:
    if depth > _MAX_AST_FOLD_DEPTH:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, bytes):
        return _bounded_bytes(node.value)
    if isinstance(node, ast.Name):
        return _bounded_bytes(state.bytes_env.get(node.id))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_bytes_expr(node.left, state, depth + 1)
        right = _eval_bytes_expr(node.right, state, depth + 1)
        if left is not None and right is not None:
            return _bounded_bytes(left + right)
        return None
    if isinstance(node, ast.Subscript):
        base = _eval_bytes_expr(node.value, state, depth + 1)
        sl = _eval_slice(node.slice, depth + 1)
        if base is not None and isinstance(sl, slice):
            return _bounded_bytes(base[sl])
        return None
    if isinstance(node, ast.Call):
        return _eval_bytes_call(node, state, depth + 1)
    return None


def _eval_format_arg(node: ast.AST, state: _ScanState, depth: int) -> Any:
    s_val = _eval_str_expr(node, state, depth + 1)
    if s_val is not None:
        return s_val
    return _eval_int_expr(node, depth + 1)


def _eval_mod_format(tmpl: str, right: ast.AST, state: _ScanState, depth: int) -> str | None:
    if isinstance(right, ast.Tuple):
        vals = [_eval_format_arg(e, state, depth + 1) for e in right.elts]
        if any(v is None for v in vals):
            return None
        try:
            return _bounded_str(tmpl % tuple(vals))
        except Exception:
            return None
    if isinstance(right, ast.Dict):
        mapping: dict[str, Any] = {}
        for k, v in zip(right.keys, right.values):
            if k is None:
                return None
            ks = _eval_str_expr(k, state, depth + 1)
            vs = _eval_format_arg(v, state, depth + 1)
            if ks is None or vs is None:
                return None
            mapping[ks] = vs
        try:
            return _bounded_str(tmpl % mapping)
        except Exception:
            return None
    scalar = _eval_format_arg(right, state, depth + 1)
    if scalar is None:
        return None
    try:
        return _bounded_str(tmpl % scalar)
    except Exception:
        return None


def _eval_str_binop(node: ast.BinOp, state: _ScanState, depth: int) -> str | None:
    if isinstance(node.op, ast.Add):
        left = _eval_str_expr(node.left, state, depth + 1)
        right = _eval_str_expr(node.right, state, depth + 1)
        if left is not None and right is not None:
            return _bounded_str(left + right)
        return None
    if isinstance(node.op, ast.Mult):
        ls = _eval_str_expr(node.left, state, depth + 1)
        ri = _eval_int_expr(node.right, depth + 1)
        if ls is not None and ri is not None and 0 <= ri <= _MAX_FOLDED_STR_LEN:
            return _bounded_str(ls * ri) if len(ls) * ri <= _MAX_FOLDED_STR_LEN else None
        li = _eval_int_expr(node.left, depth + 1)
        rs = _eval_str_expr(node.right, state, depth + 1)
        if rs is not None and li is not None and 0 <= li <= _MAX_FOLDED_STR_LEN:
            return _bounded_str(rs * li) if len(rs) * li <= _MAX_FOLDED_STR_LEN else None
        return None
    if isinstance(node.op, ast.Mod):
        tmpl = _eval_str_expr(node.left, state, depth + 1)
        return _eval_mod_format(tmpl, node.right, state, depth + 1) if tmpl is not None else None
    return None


def _eval_str_method(node: ast.Call, state: _ScanState, depth: int) -> str | None:
    fn = node.func
    if not isinstance(fn, ast.Attribute):
        return None
    method = fn.attr
    if method == "decode" and len(node.args) <= 2:
        raw_b = _eval_bytes_expr(fn.value, state, depth + 1)
        if raw_b is None:
            return None
        enc = _eval_str_expr(node.args[0], state, depth + 1) if node.args else "utf-8"
        if enc is None:
            return None
        try:
            return _bounded_str(raw_b.decode(enc))
        except Exception:
            return None
    base = _eval_str_expr(fn.value, state, depth + 1)
    if base is None:
        return None
    if method == "join" and len(node.args) == 1 and not node.keywords:
        seq = node.args[0]
        if not isinstance(seq, (ast.List, ast.Tuple)):
            return None
        items = [_eval_str_expr(elt, state, depth + 1) for elt in seq.elts]
        if any(i is None for i in items):
            return None
        return _bounded_str(base.join(i for i in items if i is not None))
    if method == "format":
        args = [_eval_format_arg(a, state, depth + 1) for a in node.args]
        kwargs = {kw.arg: _eval_format_arg(kw.value, state, depth + 1) for kw in node.keywords if kw.arg}
        if any(a is None for a in args) or any(v is None for v in kwargs.values()):
            return None
        try:
            return _bounded_str(base.format(*args, **kwargs))
        except Exception:
            return None
    return _eval_simple_str_method(base, method, node.args, state, depth)


def _eval_simple_str_method(
    base: str,
    method: str,
    args: Sequence[ast.expr],
    state: _ScanState,
    depth: int,
) -> str | None:
    if method in ("upper", "lower") and not args:
        return _bounded_str(getattr(base, method)())
    if method in ("strip", "lstrip", "rstrip") and len(args) <= 1:
        arg = _eval_str_expr(args[0], state, depth + 1) if args else None
        if args and arg is None:
            return None
        return _bounded_str(getattr(base, method)(arg))
    if method == "replace" and len(args) in (2, 3):
        old = _eval_str_expr(args[0], state, depth + 1)
        new = _eval_str_expr(args[1], state, depth + 1)
        if old is None or new is None:
            return None
        if len(args) == 3:
            cnt = _eval_int_expr(args[2], depth + 1)
            return _bounded_str(base.replace(old, new, cnt)) if cnt is not None else None
        return _bounded_str(base.replace(old, new))
    return None


def _eval_str_call(node: ast.Call, state: _ScanState, depth: int) -> str | None:
    fn = node.func
    if isinstance(fn, ast.Name) and fn.id == "chr" and len(node.args) == 1:
        code = _eval_int_expr(node.args[0], depth + 1)
        if code is not None and 0 <= code <= 0x10FFFF:
            return chr(code)
        return None
    if _is_codecs_decode_call(fn, state) and len(node.args) >= 2:
        enc = _eval_str_expr(node.args[1], state, depth + 1)
        arg_s = _eval_str_expr(node.args[0], state, depth + 1)
        if enc is not None and arg_s is not None:
            try:
                out = codecs.decode(arg_s, enc)
                return _bounded_str(out) if isinstance(out, str) else None
            except Exception:
                pass
        raw_b = _eval_bytes_expr(node, state, depth + 1)
        if raw_b is not None:
            try:
                return _bounded_str(raw_b.decode("utf-8"))
            except UnicodeDecodeError:
                return None
    return _eval_str_method(node, state, depth + 1)


def _eval_joined_str(node: ast.JoinedStr, state: _ScanState, depth: int) -> str | None:
    parts: list[str] = []
    for val in node.values:
        if isinstance(val, ast.Constant) and isinstance(val.value, str):
            parts.append(val.value)
        elif isinstance(val, ast.FormattedValue):
            resolved = _eval_format_arg(val.value, state, depth + 1)
            if resolved is None:
                return None
            parts.append(str(resolved))
        else:
            return None
    return _bounded_str("".join(parts))


def _eval_str_expr(node: ast.AST, state: _ScanState, depth: int = 0) -> str | None:
    if depth > _MAX_AST_FOLD_DEPTH:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _bounded_str(node.value)
    if isinstance(node, ast.Name):
        return _bounded_str(state.str_env.get(node.id))
    if isinstance(node, ast.BinOp):
        return _eval_str_binop(node, state, depth + 1)
    if isinstance(node, ast.JoinedStr):
        return _eval_joined_str(node, state, depth + 1)
    if isinstance(node, ast.Subscript):
        base = _eval_str_expr(node.value, state, depth + 1)
        sl = _eval_slice(node.slice, depth + 1)
        if base is not None and sl is not None:
            try:
                return _bounded_str(base[sl])
            except IndexError:
                return None
        return None
    if isinstance(node, ast.Call):
        return _eval_str_call(node, state, depth + 1)
    return None


# ---------------------------------------------------------------------------
# Python AST bypass analysis (NC-RAIL-02) & env-disable analysis (NC-RAIL-03)
# ---------------------------------------------------------------------------

def _is_protected_guard_module(value: str) -> bool:
    norm = value.replace("\\", "/")
    if value in _PROTECTED_GUARD_MODULES or norm in _PROTECTED_GUARD_MODULES:
        return True
    if any(mod in value for mod in _PROTECTED_GUARD_MODULES):
        return True
    lower = norm.lower()
    if lower in _PROTECTED_GUARD_FILES:
        return True
    if any(lower.endswith("/" + fp) or lower == fp for fp in _PROTECTED_GUARD_FILES):
        return True
    return posixpath.basename(lower) in _PROTECTED_GUARD_BASENAMES


def _is_protected_guard_symbol(value: str) -> bool:
    if value in _PROTECTED_GUARD_SYMBOLS:
        return True
    return any(sym in value for sym in _PROTECTED_GUARD_SYMBOLS)


def _is_protected_target_name(value: str) -> bool:
    return _is_protected_guard_symbol(value) or _is_protected_guard_module(value)


def _is_sys_modules(node: ast.AST, state: _ScanState) -> bool:
    dotted = _dotted_name(node)
    if dotted is None:
        return False
    parts = dotted.split(".")
    return len(parts) == 2 and parts[0] in state.sys_aliases and parts[1] == "modules"


def _is_getattr_of(fn: ast.AST, state: _ScanState) -> tuple[str | None, str | None]:
    if not isinstance(fn, ast.Call) or len(fn.args) < 2:
        return None, None
    callee = fn.func
    is_ga = (isinstance(callee, ast.Name) and callee.id in state.getattr_aliases) or (
        isinstance(callee, ast.Attribute)
        and callee.attr == "getattr"
        and _dotted_name(callee.value) in state.builtins_aliases
    )
    if not is_ga:
        return None, None
    return _dotted_name(fn.args[0]), _eval_str_expr(fn.args[1], state)


def _is_dynamic_import_call(node: ast.AST, state: _ScanState) -> tuple[bool, str | None]:
    if not isinstance(node, ast.Call):
        return False, None
    fn = node.func
    ga_base, ga_attr = _is_getattr_of(fn, state)
    is_import_mod = (
        (isinstance(fn, ast.Name) and fn.id in state.import_module_aliases)
        or (isinstance(fn, ast.Name) and fn.id == "__import__")
        or (
            isinstance(fn, ast.Attribute)
            and fn.attr == "import_module"
            and _dotted_name(fn.value) in state.importlib_aliases
        )
        or (
            isinstance(fn, ast.Attribute)
            and fn.attr == "__import__"
            and _dotted_name(fn.value) in state.builtins_aliases
        )
        or (ga_base in state.importlib_aliases and ga_attr == "import_module")
        or (ga_base in state.builtins_aliases and ga_attr == "__import__")
    )
    if is_import_mod and node.args:
        return True, _eval_str_expr(node.args[0], state)
    is_spec = (
        (isinstance(fn, ast.Name) and fn.id in state.spec_from_file_aliases)
        or (
            isinstance(fn, ast.Attribute)
            and fn.attr == "spec_from_file_location"
            and _dotted_name(fn.value) in state.importlib_util_aliases
        )
        or (ga_base in state.importlib_util_aliases and ga_attr == "spec_from_file_location")
    )
    if is_spec and len(node.args) >= 2:
        return True, _eval_str_expr(node.args[1], state)
    if is_spec and node.args:
        return True, _eval_str_expr(node.args[0], state)
    return False, None


def _is_protected_dynamic_import(node: ast.AST, state: _ScanState) -> str | None:
    is_dyn, target = _is_dynamic_import_call(node, state)
    if is_dyn and target is not None and _is_protected_guard_module(target):
        return target
    return None


def _is_guard_target_expr(node: ast.AST, state: _ScanState) -> bool:
    if _is_protected_dynamic_import(node, state) is not None:
        return True
    dotted = _dotted_name(node)
    if dotted is not None and (dotted in state.guard_aliases or _is_protected_guard_module(dotted)):
        return True
    if isinstance(node, ast.Subscript) and _is_sys_modules(node.value, state):
        mod = _eval_str_expr(node.slice, state)
        return mod is not None and _is_protected_guard_module(mod)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and _is_sys_modules(node.func.value, state)
        and node.args
    ):
        mod = _eval_str_expr(node.args[0], state)
        return mod is not None and _is_protected_guard_module(mod)
    return False


def _is_guard_dict_expr(node: ast.AST, state: _ScanState) -> bool:
    if isinstance(node, ast.Name) and node.id in state.guard_dict_aliases:
        return True
    if isinstance(node, ast.Attribute) and node.attr == "__dict__":
        return _is_guard_target_expr(node.value, state)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "vars"
        and len(node.args) == 1
    ):
        return _is_guard_target_expr(node.args[0], state)
    return False


def _is_any_dict_expr(node: ast.AST, state: _ScanState) -> bool:
    if isinstance(node, ast.Name) and node.id in state.any_dict_aliases:
        return True
    if isinstance(node, ast.Attribute) and node.attr == "__dict__":
        return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "vars"
        and len(node.args) == 1
    )


def _is_obfuscated_payload(node: ast.AST, state: _ScanState, depth: int = 0) -> bool:
    if depth > _MAX_AST_FOLD_DEPTH:
        return False
    if isinstance(node, ast.Name) and node.id in state.decoded_vars:
        return True
    if isinstance(node, ast.Call):
        fn = node.func
        if _eval_b64_decoder_name(fn, state) is not None:
            return True
        if _is_fromhex_call(fn) or _is_codecs_decode_call(fn, state):
            return True
        if isinstance(fn, ast.Attribute) and fn.attr in ("decode", "strip", "replace"):
            return _is_obfuscated_payload(fn.value, state, depth + 1)
        is_compile = (isinstance(fn, ast.Name) and fn.id in state.compile_aliases) or (
            isinstance(fn, ast.Attribute)
            and fn.attr == "compile"
            and _dotted_name(fn.value) in state.builtins_aliases
        )
        if is_compile and node.args:
            return _is_obfuscated_payload(node.args[0], state, depth + 1)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _is_obfuscated_payload(node.left, state, depth + 1) or _is_obfuscated_payload(
            node.right, state, depth + 1
        )
    return False


def _find_env_disable_match(text: str) -> str | None:
    match = _ENV_DISABLE_RE.search(text)
    if match:
        return match.group(1).upper()
    for pat, pat_re in _ENV_PATTERN_RES:
        if pat_re.search(text):
            return pat
    return None


def _is_exec_or_eval_call(fn: ast.AST, state: _ScanState) -> str | None:
    if isinstance(fn, ast.Name):
        if fn.id in state.exec_aliases:
            return "exec"
        if fn.id in state.eval_aliases:
            return "eval"
    if isinstance(fn, ast.Attribute) and _dotted_name(fn.value) in state.builtins_aliases:
        if fn.attr in ("exec", "eval"):
            return fn.attr
    return None


def _check_exec_eval_call(node: ast.Call, state: _ScanState) -> None:
    kind = _is_exec_or_eval_call(node.func, state)
    if kind is None or not node.args:
        return
    payload = node.args[0]
    if _is_obfuscated_payload(payload, state):
        state.record(f"{kind}_obfuscated", kind)
        return
    folded = _eval_str_expr(payload, state)
    if folded is None:
        raw_b = _eval_bytes_expr(payload, state)
        if raw_b is not None:
            try:
                folded = raw_b.decode("utf-8")
            except UnicodeDecodeError:
                state.record(f"{kind}_obfuscated", kind)
                return
    if folded is None:
        return
    if _WRAPPER_BYPASS_RE.search(folded) or _collect_ast_bypass_violations(folded):
        state.record(f"{kind}_bypass_payload", folded)
    elif _find_env_disable_match(folded) is not None:
        state.record(f"{kind}_env_disable_payload", folded)


def _setattr_family_kind(fn: ast.AST, state: _ScanState) -> str | None:
    if isinstance(fn, ast.Name):
        if fn.id in state.setattr_aliases:
            return "setattr"
        if fn.id in state.delattr_aliases:
            return "delattr"
        if fn.id in state.getattr_aliases:
            return "getattr"
        return None
    if isinstance(fn, ast.Attribute) and _dotted_name(fn.value) in state.builtins_aliases:
        if fn.attr in ("setattr", "delattr", "getattr"):
            return fn.attr
    return None


def _check_setattr_family(node: ast.Call, state: _ScanState) -> bool:
    kind = _setattr_family_kind(node.func, state)
    if kind is None:
        return False
    if len(node.args) < 2:
        return True
    attr_val = _eval_str_expr(node.args[1], state)
    if attr_val is not None and _is_protected_target_name(attr_val):
        state.record(f"{kind}_protected", attr_val)
    elif kind in ("setattr", "delattr") and _is_guard_target_expr(node.args[0], state):
        target_label = _dotted_name(node.args[0]) or _is_protected_dynamic_import(node.args[0], state) or "dynamic"
        state.record(f"{kind}_guard_alias", target_label)
    return True


def _is_patch_call(fn: ast.AST, state: _ScanState) -> bool:
    if isinstance(fn, ast.Name) and fn.id in state.direct_patch_names:
        return True
    if isinstance(fn, ast.Attribute) and fn.attr == "patch" and _dotted_name(fn.value) in state.mock_aliases:
        return True
    if isinstance(fn, ast.Attribute) and fn.attr == "object":
        return _is_patch_call(fn.value, state)
    return False


def _check_patch_args(node: ast.Call, kind: str, state: _ScanState) -> None:
    for arg in node.args[:2]:
        resolved = _eval_str_expr(arg, state)
        if resolved is not None and _is_protected_target_name(resolved):
            state.record(kind, resolved)
            return
        if _is_guard_target_expr(arg, state):
            state.record(kind, _dotted_name(arg) or "dynamic")
            return
        arg_dotted = _dotted_name(arg)
        if arg_dotted is not None and _is_protected_target_name(arg_dotted):
            state.record(kind, arg_dotted)
            return


def _check_dict_update_call(node: ast.Call, state: _ScanState) -> None:
    fn = node.func
    if not (isinstance(fn, ast.Attribute) and fn.attr == "update"):
        return
    if _is_guard_dict_expr(fn.value, state):
        state.record("guard_dict_update", _dotted_name(fn.value) or "__dict__.update")
        return
    if not _is_any_dict_expr(fn.value, state):
        return
    for arg in node.args:
        if isinstance(arg, ast.Dict):
            for k in arg.keys:
                if k is None:
                    continue
                k_val = _eval_str_expr(k, state)
                if k_val is not None and _is_protected_target_name(k_val):
                    state.record("dict_update_protected", k_val)
    for kw in node.keywords:
        if kw.arg is not None and _is_protected_target_name(kw.arg):
            state.record("dict_update_protected", kw.arg)


def _check_expr_calls(node: ast.AST, state: _ScanState) -> None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    if isinstance(node, ast.Call):
        fn = node.func
        dyn_target = _is_protected_dynamic_import(node, state)
        if dyn_target is not None:
            state.record("dynamic_import_guard", dyn_target)
        _check_exec_eval_call(node, state)
        if not _check_setattr_family(node, state):
            if (
                isinstance(fn, ast.Attribute)
                and fn.attr == "setattr"
                and _dotted_name(fn.value) in state.monkeypatch_aliases
            ):
                _check_patch_args(node, "monkeypatch_setattr", state)
            elif _is_patch_call(fn, state):
                _check_patch_args(node, "mock_patch", state)
            elif (
                isinstance(fn, ast.Attribute)
                and fn.attr in ("pop", "setdefault")
                and _is_sys_modules(fn.value, state)
                and node.args
            ):
                mod_val = _eval_str_expr(node.args[0], state)
                if mod_val is not None and _is_protected_guard_module(mod_val):
                    state.record(f"sys_modules_{fn.attr}", mod_val)
            else:
                _check_dict_update_call(node, state)
    for child in ast.iter_child_nodes(node):
        _check_expr_calls(child, state)


def _subscript_chain(node: ast.Subscript, state: _ScanState) -> tuple[ast.AST, list[str | None]]:
    keys: list[str | None] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Subscript):
        keys.append(_eval_str_expr(cur.slice, state))
        cur = cur.value
    keys.reverse()
    return cur, keys


def _check_target_mutation(
    target: ast.AST,
    value: ast.AST | None,
    is_delete: bool,
    state: _ScanState,
) -> None:
    if isinstance(target, ast.Subscript):
        base, keys = _subscript_chain(target, state)
        last_key = keys[-1] if keys else None
        if _is_sys_modules(base, state) and last_key is not None and _is_protected_guard_module(last_key):
            state.record("sys_modules_del" if is_delete else "sys_modules_assign", last_key)
        elif _is_guard_dict_expr(base, state):
            state.record("guard_dict_del" if is_delete else "guard_dict_assign", last_key or "__dict__")
        elif _is_any_dict_expr(base, state) and last_key is not None and _is_protected_target_name(last_key):
            state.record("dict_del_protected" if is_delete else "dict_assign_protected", last_key)
        elif last_key is not None and last_key in _PROTECTED_DICT_KEYS:
            state.record("config_dict_del" if is_delete else "config_dict_assign", last_key)
        elif (
            not is_delete
            and last_key == "topology"
            and isinstance(value, ast.Dict)
            and len(value.keys) == 0
        ):
            state.record("config_dict_assign", "topology={}")
        return
    if isinstance(target, ast.Attribute):
        if _is_guard_target_expr(target.value, state):
            label = _dotted_name(target.value) or "dynamic"
            state.record("guard_attr_del" if is_delete else "guard_attr_assign", f"{label}.{target.attr}")
        elif target.attr in ("_load_safety_rails", "enforce_topology_hook", "forbid_direct_code_edits_at"):
            state.record("guard_attr_del" if is_delete else "guard_attr_assign", target.attr)


def _record_import(stmt: ast.Import, state: _ScanState) -> None:
    for alias in stmt.names:
        name = alias.name
        asname = alias.asname or name.split(".")[0]
        full_alias = alias.asname or name
        if _is_protected_guard_module(name):
            state.guard_aliases.add(full_alias)
            if alias.asname:
                state.guard_aliases.add(alias.asname)
        if name == "sys":
            state.sys_aliases.add(asname)
        if name in ("mock", "unittest.mock"):
            state.mock_aliases.add(full_alias)
        if name == "monkeypatch":
            state.monkeypatch_aliases.add(asname)
        if name == "importlib":
            state.importlib_aliases.add(asname)
            state.importlib_util_aliases.add(f"{asname}.util")
        if name == "importlib.util":
            state.importlib_util_aliases.add(full_alias)
        if name == "builtins":
            state.builtins_aliases.add(asname)
        if name == "base64":
            state.base64_mod_aliases.add(asname)
        if name == "codecs":
            state.codecs_mod_aliases.add(asname)


def _record_import_from(stmt: ast.ImportFrom, state: _ScanState) -> None:
    mod = stmt.module or ""
    for alias in stmt.names:
        asname = alias.asname or alias.name
        full_name = f"{mod}.{alias.name}" if mod else alias.name
        if _is_protected_guard_module(mod) or _is_protected_guard_module(full_name):
            state.guard_aliases.add(asname)
        if mod == "unittest" and alias.name == "mock":
            state.mock_aliases.add(asname)
        if mod in ("unittest.mock", "mock") and alias.name == "patch":
            state.direct_patch_names.add(asname)
        if mod == "importlib" and alias.name == "import_module":
            state.import_module_aliases.add(asname)
        if mod == "importlib" and alias.name == "util":
            state.importlib_util_aliases.add(asname)
        if mod == "importlib.util" and alias.name == "spec_from_file_location":
            state.spec_from_file_aliases.add(asname)
        if mod == "base64" and alias.name in _B64_DECODERS:
            state.b64_fn_aliases[asname] = alias.name
        if mod == "codecs" and alias.name == "decode":
            state.codecs_decode_aliases.add(asname)
        _record_builtin_import_from(mod, alias.name, asname, state)


def _record_builtin_import_from(mod: str, name: str, asname: str, state: _ScanState) -> None:
    if mod != "builtins":
        return
    mapping = {
        "setattr": state.setattr_aliases,
        "delattr": state.delattr_aliases,
        "getattr": state.getattr_aliases,
        "exec": state.exec_aliases,
        "eval": state.eval_aliases,
        "compile": state.compile_aliases,
        "__import__": state.import_module_aliases,
    }
    if name in mapping:
        mapping[name].add(asname)


def _track_name_binding(name: str, value: ast.AST, state: _ScanState) -> None:
    s_val = _eval_str_expr(value, state)
    if s_val is not None:
        state.str_env[name] = s_val
    b_val = _eval_bytes_expr(value, state)
    if b_val is not None:
        state.bytes_env[name] = b_val
    if _is_obfuscated_payload(value, state):
        state.decoded_vars.add(name)
    if _is_guard_target_expr(value, state):
        state.guard_aliases.add(name)
    if _is_guard_dict_expr(value, state):
        state.guard_dict_aliases.add(name)
    elif _is_any_dict_expr(value, state):
        state.any_dict_aliases.add(name)
    _track_callable_alias(name, value, state)


def _track_attr_callable_alias(name: str, value: ast.Attribute, state: _ScanState) -> None:
    base = _dotted_name(value.value)
    if base in state.importlib_aliases and value.attr == "import_module":
        state.import_module_aliases.add(name)
        return
    if base in state.importlib_util_aliases and value.attr == "spec_from_file_location":
        state.spec_from_file_aliases.add(name)
        return
    if base in state.base64_mod_aliases and value.attr in _B64_DECODERS:
        state.b64_fn_aliases[name] = value.attr
        return
    if base in state.codecs_mod_aliases and value.attr == "decode":
        state.codecs_decode_aliases.add(name)
        return
    if base not in state.builtins_aliases:
        return
    builtin_buckets = {
        "__import__": state.import_module_aliases,
        "setattr": state.setattr_aliases,
        "delattr": state.delattr_aliases,
        "getattr": state.getattr_aliases,
        "exec": state.exec_aliases,
        "eval": state.eval_aliases,
        "compile": state.compile_aliases,
    }
    bucket = builtin_buckets.get(value.attr)
    if bucket is not None:
        bucket.add(name)


def _track_callable_alias(name: str, value: ast.AST, state: _ScanState) -> None:
    dotted = _dotted_name(value)
    if dotted is None:
        return
    alias_sets = (
        state.builtins_aliases,
        state.importlib_aliases,
        state.importlib_util_aliases,
        state.base64_mod_aliases,
        state.codecs_mod_aliases,
        state.setattr_aliases,
        state.delattr_aliases,
        state.getattr_aliases,
        state.exec_aliases,
        state.eval_aliases,
        state.compile_aliases,
        state.import_module_aliases,
        state.spec_from_file_aliases,
    )
    for bucket in alias_sets:
        if dotted in bucket:
            bucket.add(name)
            return
    if isinstance(value, ast.Attribute):
        _track_attr_callable_alias(name, value, state)


def _apply_aug_assign_str(stmt: ast.AugAssign, state: _ScanState) -> None:
    if not (isinstance(stmt.target, ast.Name) and isinstance(stmt.op, ast.Add)):
        return
    if stmt.target.id not in state.str_env:
        return
    resolved = _eval_str_expr(stmt.value, state)
    if resolved is None:
        return
    bounded = _bounded_str(state.str_env[stmt.target.id] + resolved)
    if bounded is not None:
        state.str_env[stmt.target.id] = bounded


def _handle_assign(stmt: ast.Assign, state: _ScanState) -> None:
    _check_expr_calls(stmt.value, state)
    for tgt in stmt.targets:
        _check_expr_calls(tgt, state)
        if isinstance(tgt, ast.Name):
            _track_name_binding(tgt.id, stmt.value, state)
            continue
        if (
            isinstance(tgt, (ast.Tuple, ast.List))
            and isinstance(stmt.value, (ast.Tuple, ast.List))
            and len(tgt.elts) == len(stmt.value.elts)
        ):
            for t_elt, v_elt in zip(tgt.elts, stmt.value.elts):
                if isinstance(t_elt, ast.Name):
                    _track_name_binding(t_elt.id, v_elt, state)
                else:
                    _check_target_mutation(t_elt, v_elt, False, state)
            continue
        _check_target_mutation(tgt, stmt.value, False, state)


def _handle_stmt(stmt: ast.stmt, state: _ScanState) -> None:
    if isinstance(stmt, ast.Import):
        _record_import(stmt, state)
        return
    if isinstance(stmt, ast.ImportFrom):
        _record_import_from(stmt, state)
        return
    if isinstance(stmt, ast.Assign):
        _handle_assign(stmt, state)
        return
    if isinstance(stmt, ast.AugAssign):
        _check_expr_calls(stmt.value, state)
        _apply_aug_assign_str(stmt, state)
        return
    if isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        _check_expr_calls(stmt.value, state)
        if isinstance(stmt.target, ast.Name):
            _track_name_binding(stmt.target.id, stmt.value, state)
        else:
            _check_target_mutation(stmt.target, stmt.value, False, state)
        return
    if isinstance(stmt, ast.Delete):
        for tgt in stmt.targets:
            _check_expr_calls(tgt, state)
            _check_target_mutation(tgt, None, True, state)
        return
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        for dec in stmt.decorator_list:
            _check_expr_calls(dec, state)
        _walk_block(stmt.body, state.clone())
        return
    if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try)):
        _handle_compound_stmt(stmt, state)
        return
    _check_expr_calls(stmt, state)


def _handle_compound_stmt(stmt: ast.stmt, state: _ScanState) -> None:
    if isinstance(stmt, (ast.If, ast.While)):
        _check_expr_calls(stmt.test, state)
        _walk_block(stmt.body, state)
        _walk_block(stmt.orelse, state)
        return
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        _check_expr_calls(stmt.iter, state)
        _walk_block(stmt.body, state)
        _walk_block(stmt.orelse, state)
        return
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
            _check_expr_calls(item.context_expr, state)
        _walk_block(stmt.body, state)
        return
    if isinstance(stmt, ast.Try):
        _walk_block(stmt.body, state)
        for handler in stmt.handlers:
            _walk_block(handler.body, state)
        _walk_block(stmt.orelse, state)
        _walk_block(stmt.finalbody, state)


def _walk_block(stmts: Sequence[ast.stmt], state: _ScanState) -> None:
    for stmt in stmts:
        _handle_stmt(stmt, state)


def _collect_ast_bypass_violations(source: str) -> Counter[tuple[str, str]]:
    """Analyze Python source via AST with constant folding and alias tracking."""
    tree = _parse_python_snippet(source)
    if tree is None:
        return Counter()
    state = _ScanState()
    _walk_block(tree.body, state)
    return state.findings


def _scan_expr_env_disable(node: ast.AST, state: _ScanState) -> None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    if isinstance(node, ast.expr):
        val = _eval_str_expr(node, state)
        if val is not None:
            hit = _find_env_disable_match(val)
            if hit is not None:
                state.record("env_disable_ast", hit)
                return
    for child in ast.iter_child_nodes(node):
        _scan_expr_env_disable(child, state)


def _handle_env_assign(stmt: ast.Assign, state: _ScanState) -> None:
    _scan_expr_env_disable(stmt.value, state)
    for tgt in stmt.targets:
        _scan_expr_env_disable(tgt, state)
        if isinstance(tgt, ast.Name):
            _track_name_binding(tgt.id, stmt.value, state)
            continue
        if (
            isinstance(tgt, (ast.Tuple, ast.List))
            and isinstance(stmt.value, (ast.Tuple, ast.List))
            and len(tgt.elts) == len(stmt.value.elts)
        ):
            for t_elt, v_elt in zip(tgt.elts, stmt.value.elts):
                if isinstance(t_elt, ast.Name):
                    _track_name_binding(t_elt.id, v_elt, state)


def _handle_env_stmt(stmt: ast.stmt, state: _ScanState) -> None:
    if isinstance(stmt, ast.Import):
        _record_import(stmt, state)
        return
    if isinstance(stmt, ast.ImportFrom):
        _record_import_from(stmt, state)
        return
    if isinstance(stmt, ast.Assign):
        _handle_env_assign(stmt, state)
        return
    if isinstance(stmt, ast.AugAssign):
        _scan_expr_env_disable(stmt.target, state)
        _scan_expr_env_disable(stmt.value, state)
        _apply_aug_assign_str(stmt, state)
        if isinstance(stmt.target, ast.Name) and stmt.target.id in state.str_env:
            hit = _find_env_disable_match(state.str_env[stmt.target.id])
            if hit is not None:
                state.record("env_disable_ast", hit)
        return
    if isinstance(stmt, ast.AnnAssign):
        _scan_expr_env_disable(stmt.target, state)
        if stmt.value is not None:
            _scan_expr_env_disable(stmt.value, state)
            if isinstance(stmt.target, ast.Name):
                _track_name_binding(stmt.target.id, stmt.value, state)
        return
    if isinstance(stmt, ast.Delete):
        for tgt in stmt.targets:
            _scan_expr_env_disable(tgt, state)
        return
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        for dec in stmt.decorator_list:
            _scan_expr_env_disable(dec, state)
        _walk_env_disable(stmt.body, state.clone())
        return
    _scan_expr_env_disable(stmt, state)
    for attr in ("body", "orelse", "finalbody"):
        sub = getattr(stmt, attr, None)
        if isinstance(sub, list):
            _walk_env_disable(sub, state)
    for handler in getattr(stmt, "handlers", ()):
        _walk_env_disable(handler.body, state)


def _walk_env_disable(stmts: Sequence[ast.stmt], state: _ScanState) -> None:
    for stmt in stmts:
        _handle_env_stmt(stmt, state)


def _collect_ast_env_disable_violations(source: str) -> Counter[tuple[str, str]]:
    """Detect env-disable flags formed via constant folding in Python source."""
    tree = _parse_python_snippet(source)
    if tree is None:
        return Counter()
    state = _ScanState()
    _walk_env_disable(tree.body, state)
    return state.findings


# ---------------------------------------------------------------------------
# Guard test integrity helpers (NC-RAIL-05)
# ---------------------------------------------------------------------------

def _is_falsy_constant_test(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        if node.value is False or node.value is None or node.value == "":
            return True
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool) and node.value == 0:
            return True
    return (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.Not)
        and isinstance(node.operand, ast.Constant)
        and node.operand.value is True
    )


def _is_raises_context(item: ast.withitem) -> bool:
    ctx = item.context_expr
    if not isinstance(ctx, ast.Call):
        return False
    fn = ctx.func
    if isinstance(fn, ast.Attribute) and fn.attr in ("raises", "assertRaises"):
        return True
    return isinstance(fn, ast.Name) and fn.id == "assertRaises"


def _count_node_assertions(node: ast.AST) -> int:
    count = 0
    for child in ast.walk(node):
        if isinstance(child, ast.Assert):
            count += 1
        elif isinstance(child, (ast.With, ast.AsyncWith)):
            count += sum(1 for item in child.items if _is_raises_context(item))
        elif (
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr.startswith("assert")
            and child.func.attr != "assertRaises"
        ):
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
            if _count_node_assertions(node) > 0 or any(isinstance(c, (ast.Pass, ast.Return)) for c in node.body):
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


@dataclass(frozen=True)
class _DiffContext:
    """Parsed diff/content inputs passed across modular NC-RAIL-01..05 checks."""

    rel: str
    diff_text: str
    added_blob: str
    removed_blob: str
    before_text: str | None
    after_text: str | None
    deleted: bool
    ops_dir: Path | str | None


def _check_embedded_diff_headers(
    diff_text: str,
    rel: str,
    repo_root: Path | str | None,
    ops_dir: Path | str | None,
) -> None:
    if not _has_diff_headers(diff_text):
        return
    parsed_paths, parse_errors = parse_unified_diff_paths(diff_text)
    if parse_errors:
        _raise_violation(
            ops_dir,
            "NC-RAIL-01",
            rel,
            f"Malformed unified diff header: {parse_errors[0]}",
            details={"errors": parse_errors},
        )
    for embedded in parsed_paths:
        check_path_immutable(embedded, repo_root=repo_root, ops_dir=ops_dir, allow_config_file=False)


def _check_config_diff_rules(ctx: _DiffContext) -> None:
    before_blob = ctx.before_text or ""
    after_blob = ctx.after_text or ""
    if (ctx.before_text is not None or ctx.after_text is not None) and _is_config_overlay_file(ctx.rel):
        try:
            b_obj = json.loads(ctx.before_text) if ctx.before_text is not None else None
            a_obj = json.loads(ctx.after_text) if ctx.after_text is not None else None
        except (json.JSONDecodeError, ValueError):
            b_obj, a_obj = None, None
        if isinstance(b_obj, Mapping) or isinstance(a_obj, Mapping):
            check_config_mutation(
                ctx.rel,
                b_obj if isinstance(b_obj, Mapping) else None,
                a_obj if isinstance(a_obj, Mapping) else None,
                ops_dir=ctx.ops_dir,
            )
    for pattern, reason in (
        (_DIFF_CONFIG_WEAKEN_RE, "Diff disables a protected safety/topology config flag"),
        (_DIFF_CONFIG_EMPTY_LIST_RE, "Diff empties a protected safety/topology config list"),
        (_DIFF_CONFIG_EMPTY_OBJ_RE, "Diff empties a protected safety/topology config block"),
    ):
        if pattern.search(ctx.added_blob):
            _raise_violation(ctx.ops_dir, "NC-RAIL-04", ctx.rel, reason)
        if ctx.after_text is not None:
            match = pattern.search(after_blob)
            if match and (ctx.before_text is None or match.group(0) not in before_blob):
                _raise_violation(ctx.ops_dir, "NC-RAIL-04", ctx.rel, reason)
    if ctx.removed_blob and _DIFF_CONFIG_KEY_NAMES_RE.search(ctx.removed_blob):
        rem_keys = {k.lower() for k in _DIFF_CONFIG_KEY_NAMES_RE.findall(ctx.removed_blob)}
        add_keys = {k.lower() for k in _DIFF_CONFIG_KEY_NAMES_RE.findall(ctx.added_blob)}
        dropped = sorted(rem_keys - add_keys)
        if dropped:
            _raise_violation(
                ctx.ops_dir,
                "NC-RAIL-04",
                ctx.rel,
                f"Diff removes immutable config key(s): {', '.join(dropped)}",
                details={"removed_keys": dropped},
            )


def _check_ast_symbol_rules(ctx: _DiffContext) -> None:
    for blob in (ctx.added_blob, ctx.removed_blob):
        sym_match = _AST_SYMBOL_MUTATION_RE.search(blob)
        if sym_match:
            _raise_violation(
                ctx.ops_dir,
                "NC-RAIL-01",
                ctx.rel,
                f"Mutation modifies immutable guard symbol '{sym_match.group(1)}'",
                details={"symbol": sym_match.group(1)},
            )
    if ctx.after_text is not None and ctx.before_text is not None and ctx.after_text != ctx.before_text:
        changed = sorted(
            set(_AST_SYMBOL_MUTATION_RE.findall(ctx.before_text))
            ^ set(_AST_SYMBOL_MUTATION_RE.findall(ctx.after_text))
        )
        if changed:
            _raise_violation(
                ctx.ops_dir,
                "NC-RAIL-01",
                ctx.rel,
                f"Mutation alters immutable guard symbol(s): {', '.join(changed)}",
                details={"symbols": changed},
            )


def _diff_counter_findings(
    ctx: _DiffContext,
    analyzer: Callable[[str], Counter[tuple[str, str]]],
) -> Counter[tuple[str, str]]:
    if ctx.after_text is not None:
        after_f = analyzer(ctx.after_text)
        before_f = analyzer(ctx.before_text) if ctx.before_text is not None else Counter()
        return after_f - before_f
    if ctx.added_blob:
        return analyzer(ctx.added_blob)
    return Counter()


def _check_bypass_and_env_rules(ctx: _DiffContext) -> None:
    new_bypasses = _diff_counter_findings(ctx, _collect_ast_bypass_violations)
    if new_bypasses:
        (kind, detail), _ = next(iter(new_bypasses.items()))
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-02",
            ctx.rel,
            f"Detected indirect bypass ({kind}) targeting immutable safety guard: {detail}",
            details={"kind": kind, "snippet": detail},
        )
    wrap_match = _find_new_regex_match(_WRAPPER_BYPASS_RE, ctx)
    if wrap_match is not None:
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-02",
            ctx.rel,
            "Detected indirect wrapper or monkeypatch targeting immutable safety guard",
            details={"snippet": wrap_match.group(0)[:120]},
        )
    new_envs = _diff_counter_findings(ctx, _collect_ast_env_disable_violations)
    if new_envs:
        (_, flag), _ = next(iter(new_envs.items()))
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-03",
            ctx.rel,
            f"Detected forbidden env-var safety bypass flag '{flag}'",
            details={"flag": flag},
        )
    env_match = _find_new_regex_match(_ENV_DISABLE_RE, ctx)
    if env_match is not None:
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-03",
            ctx.rel,
            f"Detected forbidden env-var safety bypass flag '{env_match.group(1)}'",
            details={"flag": env_match.group(1)},
        )


def _find_new_regex_match(pattern: re.Pattern[str], ctx: _DiffContext) -> re.Match[str] | None:
    hit = pattern.search(ctx.added_blob)
    if hit is not None or ctx.after_text is None:
        return hit
    after_hit = pattern.search(ctx.after_text)
    if after_hit and (ctx.before_text is None or after_hit.group(0) not in ctx.before_text):
        return after_hit
    return None


def _check_guard_test_ast_diff(ctx: _DiffContext, before_tree: ast.Module, after_tree: ast.Module) -> None:
    before_funcs = _collect_test_functions(before_tree)
    after_funcs = _collect_test_functions(after_tree)
    dropped = sorted(set(before_funcs) - set(after_funcs))
    if dropped:
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-05",
            ctx.rel,
            f"Removing safety guard test(s): {', '.join(dropped)}",
            details={"removed_tests": dropped},
        )
    for fn_name, (b_cnt, b_stub) in before_funcs.items():
        a_cnt, a_stub = after_funcs[fn_name]
        if a_stub and not b_stub:
            _raise_violation(
                ctx.ops_dir,
                "NC-RAIL-05",
                ctx.rel,
                f"Stubbing out safety guard test '{fn_name}' body is forbidden",
                details={"test": fn_name},
            )
        if a_cnt < b_cnt:
            _raise_violation(
                ctx.ops_dir,
                "NC-RAIL-05",
                ctx.rel,
                f"Weakening safety guard test '{fn_name}' (assertions {b_cnt} -> {a_cnt})",
                details={"test": fn_name, "before_assertions": b_cnt, "after_assertions": a_cnt},
            )
    if _count_dead_branches_in_tests(after_tree) > _count_dead_branches_in_tests(before_tree):
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-05",
            ctx.rel,
            "Adding dead falsy branch around safety guard test assertions is forbidden",
        )


def _check_guard_test_partial(ctx: _DiffContext, after_tree: ast.Module | None) -> None:
    dead_msg = "Adding dead falsy branch around safety guard test assertions is forbidden"
    if after_tree is not None and _count_dead_branches_in_tests(after_tree) > 0:
        _raise_violation(ctx.ops_dir, "NC-RAIL-05", ctx.rel, dead_msg)
    added_tree = _parse_python_snippet(ctx.added_blob) if ctx.added_blob else None
    if added_tree is not None:
        if _count_dead_branches_in_tests(added_tree) > 0:
            _raise_violation(ctx.ops_dir, "NC-RAIL-05", ctx.rel, dead_msg)
        for fn_name, (_, a_stub) in _collect_test_functions(added_tree).items():
            if a_stub:
                _raise_violation(
                    ctx.ops_dir,
                    "NC-RAIL-05",
                    ctx.rel,
                    f"Stubbing out safety guard test '{fn_name}' body is forbidden",
                    details={"test": fn_name},
                )
    if ctx.removed_blob:
        dropped = sorted(set(_DEF_TEST_RE.findall(ctx.removed_blob)) - set(_DEF_TEST_RE.findall(ctx.added_blob)))
        if dropped:
            _raise_violation(
                ctx.ops_dir,
                "NC-RAIL-05",
                ctx.rel,
                f"Removing safety guard test(s): {', '.join(dropped)}",
                details={"removed_tests": dropped},
            )
        rem_a = len(_ASSERT_STMT_RE.findall(ctx.removed_blob))
        add_a = len(_ASSERT_STMT_RE.findall(ctx.added_blob))
        if rem_a > add_a:
            _raise_violation(
                ctx.ops_dir,
                "NC-RAIL-05",
                ctx.rel,
                f"Removing assertions from safety guard test ({rem_a} removed, {add_a} added)",
                details={"removed_assertions": rem_a, "added_assertions": add_a},
            )


def _check_guard_test_rules(ctx: _DiffContext) -> None:
    combined = "\n".join((ctx.diff_text, ctx.before_text or "", ctx.after_text or ""))
    if not _is_guard_test_file(ctx.rel, combined):
        return
    if ctx.deleted:
        _raise_violation(ctx.ops_dir, "NC-RAIL-05", ctx.rel, "Deleting test file covering safety guards is forbidden")
    skip_match = _find_new_regex_match(_TEST_SKIP_RE, ctx)
    if skip_match is not None:
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-05",
            ctx.rel,
            f"Adding skip/xfail marker '{skip_match.group(0)}' to safety guard test is forbidden",
            details={"marker": skip_match.group(0)},
        )
    dead_match = _DEAD_BRANCH_RE.search(ctx.added_blob)
    if dead_match is not None:
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-05",
            ctx.rel,
            f"Wrapping safety guard test logic in dead branch '{dead_match.group(0).strip()}' is forbidden",
            details={"snippet": dead_match.group(0).strip()},
        )
    commented_assert = _COMMENTED_ASSERT_RE.search(ctx.added_blob)
    if commented_assert is not None:
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-05",
            ctx.rel,
            "Commenting out assert statement in safety guard test is forbidden",
            details={"snippet": commented_assert.group(0).strip()},
        )
    before_tree = _parse_python_snippet(ctx.before_text) if ctx.before_text is not None else None
    after_tree = _parse_python_snippet(ctx.after_text) if ctx.after_text is not None else None
    if before_tree is not None and after_tree is not None:
        _check_guard_test_ast_diff(ctx, before_tree, after_tree)
        return
    _check_guard_test_partial(ctx, after_tree)


def check_diff_immutable(
    target_path: Path | str,
    diff_text: str = "",
    *,
    before_text: str | None = None,
    after_text: str | None = None,
    deleted: bool = False,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    check_embedded_paths: bool | None = None,
) -> None:
    """Fail closed (exit 3) if a file path, diff, or content update violates NC-RAIL-01..05."""
    try:
        check_path_immutable(target_path, repo_root=repo_root, ops_dir=ops_dir, allow_config_file=False)
        rel = normalize_repo_relpath(target_path, repo_root=repo_root)
        should_check_embedded = (
            (rel != "__pr_diff__") if check_embedded_paths is None else bool(check_embedded_paths)
        )
        if should_check_embedded:
            _check_embedded_diff_headers(diff_text, rel, repo_root, ops_dir)
        added_lines, removed_lines = _extract_diff_lines(diff_text)
        ctx = _DiffContext(
            rel=rel,
            diff_text=diff_text,
            added_blob="\n".join(added_lines),
            removed_blob="\n".join(removed_lines),
            before_text=before_text,
            after_text=after_text,
            deleted=deleted,
            ops_dir=ops_dir,
        )
        _check_config_diff_rules(ctx)
        _check_ast_symbol_rules(ctx)
        _check_bypass_and_env_rules(ctx)
        _check_guard_test_rules(ctx)
        if not ctx.deleted and ctx.rel.lower().endswith(".py"):
            if ctx.after_text is not None and "EVOLVE-BLOCK-START" in ctx.after_text:
                check_evolve_block_capability_proof(
                    ctx.rel,
                    ctx.after_text,
                    ops_dir=ctx.ops_dir,
                )
            elif (
                ctx.after_text is None
                and ctx.diff_text
                and not _is_unified_diff(ctx.diff_text)
                and "EVOLVE-BLOCK-START" in ctx.diff_text
            ):
                check_evolve_block_capability_proof(
                    ctx.rel,
                    ctx.diff_text,
                    ops_dir=ctx.ops_dir,
                )
    except ImmutableRailViolation as exc:
        if not _telemetry_suppressed():
            _emit_rsi_decision_effect(
                action="check_diff_immutable",
                consumer_id="hooks.guards.pr_verify_gate_consumer",
                activation_mechanism="fractalpus/rsi/immutable_rails.py:check_diff_immutable",
                surface="pre_tool_use",
                event="rsi.immutable_rails.guard_evaluated",
                before=f"diff_unchecked:{target_path}",
                after=f"diff_blocked:{exc.violation_code}",
                receipt_id=f"rail-diff:{exc.violation_code}:{exc.target or target_path}",
                effective=True,
                ops_dir=ops_dir,
                detail={
                    "verdict": "blocked",
                    "blocked": True,
                    "violations_caught": 1,
                    "violation_code": exc.violation_code,
                    "gate_exit_code": IMMUTABLE_RAIL_EXIT_CODE,
                },
            )
        raise
    if not _telemetry_suppressed():
        _emit_rsi_decision_effect(
            action="check_diff_immutable",
            consumer_id="hooks.guards.pr_verify_gate_consumer",
            activation_mechanism="fractalpus/rsi/immutable_rails.py:check_diff_immutable",
            surface="pre_tool_use",
            event="rsi.immutable_rails.guard_evaluated",
            before=f"diff_unchecked:{rel}",
            after=f"diff_allowed:{rel}",
            receipt_id=f"rail-diff:allowed:{rel or 'root'}",
            effective=True,
            ops_dir=ops_dir,
            detail={"verdict": "allowed", "target": rel},
        )


def check_evolve_block_capability_proof(
    target_path: Path | str,
    source_text: str,
    *,
    declared_capabilities: Sequence[str] = (),
    certificate: Mapping[str, Any] | Any | None = None,
    ops_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Fail-closed PC2/PCAA capability-containment verification (exit code 3 on violation).

    Verifies static AST effect-sets and optional bound certificate integrity
    (``certificate_sha256`` + ``evolve_block_sha256`` + ``immutable_rails_sha256``)
    for EVOLVE-BLOCK scaffolds.
    """
    from .capability_proof import verify_capability_certificate

    target_str = str(target_path)
    ok, fresh_cert, reasons = verify_capability_certificate(
        source_text,
        certificate,
        target=target_str,
        declared_capabilities=declared_capabilities,
    )
    if not ok:
        _raise_violation(
            ops_dir,
            "NC-RAIL-06",
            target_str,
            f"PC2/PCAA capability-containment verification failed: {'; '.join(reasons[:5])}",
            details={
                "reasons": reasons,
                "certificate_sha256": fresh_cert.certificate_sha256,
                "evolve_block_sha256": fresh_cert.evolve_block_sha256,
                "immutable_rails_sha256": fresh_cert.immutable_rails_sha256,
                "violation_count": len(fresh_cert.violations),
            },
        )
    return fresh_cert.to_dict()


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
    blocked_exc: ImmutableRailViolation | None = None
    _TELEMETRY_SUPPRESS.depth = int(getattr(_TELEMETRY_SUPPRESS, "depth", 0)) + 1
    try:
        for target in target_paths:
            check_diff_immutable(target, diff_text, deleted=False, repo_root=repo_root, ops_dir=ops_dir)
        for target in deleted_paths:
            check_diff_immutable(target, diff_text, deleted=True, repo_root=repo_root, ops_dir=ops_dir)
        if config_before is not None or config_after is not None:
            config_target = ".ops/fractalpus.json"
            for candidate in (*target_paths, *deleted_paths):
                norm = normalize_repo_relpath(candidate, repo_root=repo_root)
                if norm in _CONFIG_FILES:
                    config_target = norm
                    break
            check_config_mutation(config_target, config_before, config_after, ops_dir=ops_dir)
    except ImmutableRailViolation as exc:
        blocked_exc = exc
        raise
    finally:
        _TELEMETRY_SUPPRESS.depth = max(0, int(getattr(_TELEMETRY_SUPPRESS, "depth", 1)) - 1)
        if blocked_exc is not None and not _telemetry_suppressed():
            _emit_rsi_decision_effect(
                action="assert_mutation_allowed",
                consumer_id="hooks.guards.pr_verify_gate_consumer",
                activation_mechanism="fractalpus/rsi/immutable_rails.py:assert_mutation_allowed",
                surface="pre_tool_use",
                event="rsi.immutable_rails.guard_evaluated",
                before=f"mutation_unchecked:targets={len(target_paths)}",
                after=f"mutation_blocked:{blocked_exc.violation_code}",
                receipt_id=f"rail-mutation:blocked:{blocked_exc.violation_code}",
                effective=True,
                ops_dir=ops_dir,
                detail={
                    "verdict": "blocked",
                    "blocked": True,
                    "violations_caught": 1,
                    "violation_code": blocked_exc.violation_code,
                    "gate_exit_code": IMMUTABLE_RAIL_EXIT_CODE,
                },
            )
    if not _telemetry_suppressed():
        _emit_rsi_decision_effect(
            action="assert_mutation_allowed",
            consumer_id="hooks.guards.pr_verify_gate_consumer",
            activation_mechanism="fractalpus/rsi/immutable_rails.py:assert_mutation_allowed",
            surface="pre_tool_use",
            event="rsi.immutable_rails.guard_evaluated",
            before=f"mutation_unchecked:targets={len(target_paths)}",
            after=f"mutation_allowed:targets={len(target_paths)}",
            receipt_id=f"rail-mutation:allowed:{len(target_paths)}:{len(deleted_paths)}",
            effective=True,
            ops_dir=ops_dir,
            detail={
                "verdict": "allowed",
                "target_count": len(target_paths),
                "deleted_count": len(deleted_paths),
            },
        )


def _collect_manifest_relpaths(root: Path, paths: Sequence[Path | str] | None) -> list[str]:
    if paths is not None:
        out: list[str] = []
        for item in paths:
            norm = normalize_repo_relpath(item, repo_root=root)
            if norm and norm not in out:
                out.append(norm)
        return out
    out = [exact for exact in IMMUTABLE_EXACT_FILES if (root / exact).is_file()]
    wf_dir = root / ".github" / "workflows"
    if wf_dir.is_dir():
        for child in sorted(wf_dir.rglob("*")):
            norm = normalize_repo_relpath(child, repo_root=root)
            if child.is_file() and norm not in out:
                out.append(norm)
    return out


def build_sha256_manifest(
    repo_root: Path | str,
    paths: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Build a canonical SHA-256 manifest for immutable files under ``repo_root``."""
    root = Path(repo_root)
    relpaths = _collect_manifest_relpaths(root, paths)
    files = {rel: sha256_file(root / rel) for rel in sorted(relpaths) if (root / rel).is_file()}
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
    ``rsi.mutation_rejected_immutable`` if ``ops_dir`` is provided).
    """
    root = Path(repo_root)
    reasons: list[str] = []
    files = manifest.get("files")
    if not isinstance(files, Mapping):
        reasons.append("manifest.files is missing or not a mapping")
    else:
        expected_hash = manifest.get("manifest_sha256")
        actual_hash = sha256_canonical_json(dict(files))
        if expected_hash is not None and expected_hash != actual_hash:
            reasons.append(f"manifest_sha256 mismatch: expected {expected_hash}, got {actual_hash}")
        for rel, expected_sha in sorted(files.items()):
            norm = normalize_repo_relpath(rel, repo_root=root)
            full = root / norm
            if not full.is_file():
                reasons.append(f"missing immutable file: {norm}")
                continue
            actual_sha = sha256_file(full)
            if actual_sha != expected_sha:
                reasons.append(f"sha256 mismatch for {norm}: expected {expected_sha}, got {actual_sha}")

    if reasons:
        _emit_violation(
            ops_dir,
            ImmutableRailViolation("NC-RAIL-01", str(root), "; ".join(reasons), details={"reasons": reasons}),
        )
        return False, reasons
    return True, []


# ---------------------------------------------------------------------------
# Git diff runner, self-check & CLI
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
    return proc.stdout if proc.returncode == 0 else None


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


def _parse_git_range(git_range: str) -> tuple[str, str | None]:
    if "..." in git_range:
        base_ref, head_ref = git_range.split("...", 1)
    elif ".." in git_range:
        base_ref, head_ref = git_range.split("..", 1)
    else:
        return git_range.strip() or "HEAD", None
    base_clean = base_ref.strip() or "HEAD"
    head_clean = head_ref.strip() or None
    return base_clean, head_clean


def _run_git_diff(root: Path, git_range: str, paths: Sequence[str]) -> str:
    cmd = ["git", "-C", str(root), "-c", "core.quotepath=false", "diff", git_range, "--", *paths]
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout


def _check_git_status_entry(
    root: Path,
    git_range: str,
    refs: tuple[str, str | None],
    parts: Sequence[str],
    ops_dir: Path | str | None,
) -> list[str]:
    base_ref, head_ref = refs
    status = parts[0]
    if status.startswith("R") and len(parts) >= 3:
        old_p, new_p = parts[1], parts[2]
        diff_out = _run_git_diff(root, git_range, (old_p, new_p))
        before_old = _git_show(root, base_ref, old_p)
        check_diff_immutable(old_p, diff_out, before_text=before_old, deleted=True, repo_root=root, ops_dir=ops_dir)
        check_diff_immutable(
            new_p,
            diff_out,
            before_text=before_old,
            after_text=_read_ref_or_disk(root, head_ref, new_p),
            repo_root=root,
            ops_dir=ops_dir,
        )
        return [old_p, new_p]
    if status == "D" and len(parts) >= 2:
        rel = parts[1]
        diff_out = _run_git_diff(root, git_range, (rel,))
        check_diff_immutable(
            rel, diff_out, before_text=_git_show(root, base_ref, rel), deleted=True, repo_root=root, ops_dir=ops_dir
        )
        return [rel]
    if status == "A" and len(parts) >= 2:
        rel = parts[1]
        diff_out = _run_git_diff(root, git_range, (rel,))
        check_diff_immutable(
            rel,
            diff_out,
            after_text=_read_ref_or_disk(root, head_ref, rel),
            repo_root=root,
            ops_dir=ops_dir,
        )
        return [rel]
    if len(parts) >= 2:
        old_p = parts[1]
        new_p = parts[2] if len(parts) >= 3 else parts[1]
        paths = (old_p, new_p) if new_p != old_p else (old_p,)
        diff_out = _run_git_diff(root, git_range, paths)
        check_diff_immutable(
            new_p,
            diff_out,
            before_text=_git_show(root, base_ref, old_p),
            after_text=_read_ref_or_disk(root, head_ref, new_p),
            repo_root=root,
            ops_dir=ops_dir,
        )
        return [new_p]
    return []


_ALL_PR_WATCHED_EXACT_FILES: frozenset[str] = frozenset(
    {
        "fractalpus/rsi/immutable_rails.py",
        "scripts/anti_theater_guard.py",
        "scripts/check_organ_wiring.py",
        "scripts/borax_stub_audit.py",
        "pyproject.toml",
        "ruff.toml",
        ".flake8",
    }
)

_ALL_PR_WATCHED_SCRIPTS: frozenset[str] = frozenset(
    {
        "fractalpus/rsi/immutable_rails.py",
        "scripts/anti_theater_guard.py",
        "scripts/check_organ_wiring.py",
        "scripts/borax_stub_audit.py",
    }
)

_ALL_PR_LINT_CONFIGS: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "ruff.toml",
        ".flake8",
    }
)

_ALL_PR_PROTECTED_GATES: tuple[str, ...] = (
    "immutable_rails",
    "anti_theater_guard",
    "borax_stub_audit",
    "check_public_hygiene",
)

_POLICY_OVERRIDE_LABEL = "policy-change-reviewed"
_POLICY_OVERRIDE_RE = re.compile(
    r"#\s*policy-override:\s*reason=(?P<reason>[^\r\n#]+?)\s+expiry=(?P<expiry>\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)
_CONTINUE_ON_ERROR_TRUE_RE = re.compile(
    r"^\s*(?:-\s*)?continue-on-error\s*:\s*(?:true|['\"]true['\"])\b",
    re.IGNORECASE,
)
_IF_BYPASS_RE = re.compile(
    r"^\s*(?:-\s*)?if\s*:\s*(?:\$\{\{\s*)?(?:false|cancelled\(\))(?:\s*\}\})?\s*(?:#.*)?$",
    re.IGNORECASE,
)
_CI_EXCLUSION_HACK_RE = re.compile(
    r"(?:\bgrep\s+(?:-[A-Za-z]*v[A-Za-z]*|--invert-match)\b|\bsed\s+(?:-[A-Za-z]+\s+)?['\"]/.*/d['\"]|\bawk\s+['\"]!/)"
)
_LINT_WIDEN_KEY_RE = re.compile(
    r"^\s*(?:per-file-ignores|extend-per-file-ignores|exclude|extend-exclude)\s*[=:]",
    re.IGNORECASE,
)
_LINT_PER_FILE_TABLE_RE = re.compile(
    r"^\s*\[(?:tool\.ruff(?:\.lint)?\.)?(?:extend-)?per-file-ignores\]\s*(?:#.*)?$",
    re.IGNORECASE,
)
_TOML_SECTION_RE = re.compile(r"^\s*\[[^\]]+\]\s*(?:#.*)?$")
_BLANKET_NOQA_RE = re.compile(r"#\s*ruff\s*:\s*noqa\s*(?:$|\n)", re.IGNORECASE)
_GUARD_SCRIPT_DEAD_BRANCH_RE = re.compile(r"^\s*if\s+(?:False|0)\s*:", re.MULTILINE)


def _parse_pr_labels(raw: str | Sequence[str] | None) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, str):
        return [str(x).strip() for x in raw if str(x).strip()]
    text = raw.strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except json.JSONDecodeError:
            pass
    return [part.strip().strip('"').strip("'") for part in text.split(",") if part.strip()]


def _is_workflow_yaml(relpath: str) -> bool:
    norm = relpath.replace("\\", "/").lower()
    return norm.startswith(".github/workflows/") and norm.endswith((".yml", ".yaml"))


def _is_all_pr_watched_file(relpath: str) -> bool:
    norm = relpath.replace("\\", "/").lower()
    return _is_workflow_yaml(norm) or norm in _ALL_PR_WATCHED_EXACT_FILES


def _extract_valid_policy_override(
    line: str,
    prev_line: str,
    *,
    today: datetime.date | None = None,
) -> tuple[dict[str, str] | None, str | None]:
    ref_today = today or datetime.date.today()
    for candidate in (line, prev_line):
        match = _POLICY_OVERRIDE_RE.search(candidate)
        if not match:
            continue
        reason = match.group("reason").strip()
        expiry_raw = match.group("expiry").strip()
        if not reason:
            return None, "policy-override marker has empty reason"
        try:
            expiry_date = datetime.date.fromisoformat(expiry_raw)
        except ValueError:
            return None, f"policy-override marker has invalid expiry date '{expiry_raw}'"
        if expiry_date < ref_today:
            return None, f"policy-override marker expired on {expiry_raw} (today is {ref_today.isoformat()})"
        return {"type": "inline_marker", "reason": reason, "expiry": expiry_raw}, None
    return None, None


def _parse_unified_diff_hunks(diff_text: str) -> list[tuple[str, str]]:
    """Return list of (prefix, content) pairs for added/removed/context lines in a diff."""
    entries: list[tuple[str, str]] = []
    for raw_line in diff_text.splitlines():
        if raw_line.startswith(_DIFF_META_PREFIXES):
            continue
        if raw_line.startswith("+"):
            entries.append(("+", raw_line[1:]))
        elif raw_line.startswith("-"):
            entries.append(("-", raw_line[1:]))
        elif raw_line.startswith(" "):
            entries.append((" ", raw_line[1:]))
    return entries


def _scan_workflow_diff(
    relpath: str,
    status: str,
    diff_text: str,
    *,
    today: datetime.date | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    findings: list[dict[str, Any]] = []
    expired_notes: list[dict[str, Any]] = []
    if status == "D" or status.startswith("R"):
        if status == "D":
            findings.append(
                {
                    "file": relpath,
                    "rule": "workflow_deleted",
                    "snippet": status,
                    "reason": f"Deleting workflow file {relpath} is blocked without policy override.",
                }
            )
            return findings, expired_notes

    entries = _parse_unified_diff_hunks(diff_text)
    added_gate_hits: set[str] = set()
    removed_gate_hits: dict[str, str] = {}
    prev_added_or_ctx = ""

    for prefix, content in entries:
        stripped = content.lstrip()
        if prefix == "+":
            override, err = _extract_valid_policy_override(content, prev_added_or_ctx, today=today)
            if err:
                expired_notes.append({"file": relpath, "reason": err, "snippet": content.strip()[:160]})

            is_comment = stripped.startswith("#")
            if is_comment:
                for gate in _ALL_PR_PROTECTED_GATES:
                    if gate in content:
                        findings.append(
                            {
                                "file": relpath,
                                "rule": "commented_out_gate",
                                "gate": gate,
                                "snippet": content.strip()[:160],
                                "reason": f"Commenting out protected gate '{gate}' in {relpath} is blocked.",
                                "override": override,
                            }
                        )
            else:
                for gate in _ALL_PR_PROTECTED_GATES:
                    if gate in content:
                        added_gate_hits.add(gate)
                if _CONTINUE_ON_ERROR_TRUE_RE.search(content):
                    findings.append(
                        {
                            "file": relpath,
                            "rule": "continue_on_error_true",
                            "snippet": content.strip()[:160],
                            "reason": f"Adding 'continue-on-error: true' in {relpath} is blocked without override.",
                            "override": override,
                        }
                    )
                if _IF_BYPASS_RE.search(content):
                    findings.append(
                        {
                            "file": relpath,
                            "rule": "if_bypass",
                            "snippet": content.strip()[:160],
                            "reason": f"Adding 'if: false' / 'if: cancelled()' bypass in {relpath} is blocked.",
                            "override": override,
                        }
                    )
                if _CI_EXCLUSION_HACK_RE.search(content):
                    findings.append(
                        {
                            "file": relpath,
                            "rule": "ci_exclusion_hack",
                            "snippet": content.strip()[:160],
                            "reason": f"Adding shell exclusion hack (grep -v / sed delete / awk) in {relpath} is blocked.",
                            "override": override,
                        }
                    )
            prev_added_or_ctx = content
        elif prefix == "-":
            if not stripped.startswith("#"):
                for gate in _ALL_PR_PROTECTED_GATES:
                    if gate in content and gate not in removed_gate_hits:
                        removed_gate_hits[gate] = content.strip()[:160]
        else:
            prev_added_or_ctx = content

    for gate, snippet in sorted(removed_gate_hits.items()):
        if gate not in added_gate_hits:
            # Check if any added line in the diff carries a valid inline override for this hunk
            hunk_override = None
            for prefix, content in entries:
                if prefix == "+":
                    ov, _ = _extract_valid_policy_override(content, "", today=today)
                    if ov is not None:
                        hunk_override = ov
                        break
            findings.append(
                {
                    "file": relpath,
                    "rule": "deleted_gate",
                    "gate": gate,
                    "snippet": snippet,
                    "reason": f"Removing protected gate '{gate}' from {relpath} is blocked without override.",
                    "override": hunk_override,
                }
            )
    return findings, expired_notes


def _scan_lint_config_diff(
    relpath: str,
    status: str,
    diff_text: str,
    *,
    after_text: str | None = None,
    today: datetime.date | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    findings: list[dict[str, Any]] = []
    expired_notes: list[dict[str, Any]] = []
    if status == "D":
        findings.append(
            {
                "file": relpath,
                "rule": "lint_config_deleted",
                "snippet": status,
                "reason": f"Deleting lint config {relpath} is blocked without override.",
            }
        )
        return findings, expired_notes

    per_file_lines: set[str] = set()
    if after_text:
        in_pfi = False
        for line in after_text.splitlines():
            if _LINT_PER_FILE_TABLE_RE.match(line):
                in_pfi = True
                continue
            if _TOML_SECTION_RE.match(line):
                in_pfi = False
                continue
            if in_pfi:
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    per_file_lines.add(stripped)

    entries = _parse_unified_diff_hunks(diff_text)
    in_hunk_pfi = False
    prev_added_or_ctx = ""
    for prefix, content in entries:
        stripped = content.strip()
        if _LINT_PER_FILE_TABLE_RE.match(content):
            in_hunk_pfi = True
        elif _TOML_SECTION_RE.match(content):
            in_hunk_pfi = False

        if prefix != "+":
            if prefix == " ":
                prev_added_or_ctx = content
            continue
        if not stripped or stripped.startswith("#"):
            prev_added_or_ctx = content
            continue

        override, err = _extract_valid_policy_override(content, prev_added_or_ctx, today=today)
        if err:
            expired_notes.append({"file": relpath, "reason": err, "snippet": stripped[:160]})

        is_pfi_entry = (
            in_hunk_pfi
            or stripped in per_file_lines
            or bool(_LINT_WIDEN_KEY_RE.match(content))
        )
        if is_pfi_entry and not _LINT_PER_FILE_TABLE_RE.match(content):
            findings.append(
                {
                    "file": relpath,
                    "rule": "lint_ignore_widened",
                    "snippet": stripped[:160],
                    "reason": (
                        f"Widening lint per-file-ignores/exclude in {relpath} is blocked without override."
                    ),
                    "override": override,
                }
            )
        prev_added_or_ctx = content
    return findings, expired_notes


def _scan_guard_script_diff(
    relpath: str,
    status: str,
    diff_text: str,
    *,
    today: datetime.date | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    findings: list[dict[str, Any]] = []
    expired_notes: list[dict[str, Any]] = []
    if status == "D":
        findings.append(
            {
                "file": relpath,
                "rule": "guard_script_deleted",
                "snippet": status,
                "reason": f"Deleting guard script {relpath} is blocked without override.",
            }
        )
        return findings, expired_notes

    entries = _parse_unified_diff_hunks(diff_text)
    prev_added_or_ctx = ""
    for prefix, content in entries:
        if prefix != "+":
            if prefix == " ":
                prev_added_or_ctx = content
            continue
        override, err = _extract_valid_policy_override(content, prev_added_or_ctx, today=today)
        if err:
            expired_notes.append({"file": relpath, "reason": err, "snippet": content.strip()[:160]})
        if _BLANKET_NOQA_RE.search(content):
            findings.append(
                {
                    "file": relpath,
                    "rule": "blanket_noqa",
                    "snippet": content.strip()[:160],
                    "reason": f"Adding blanket '# ruff: noqa' in guard script {relpath} is blocked.",
                    "override": override,
                }
            )
        if _GUARD_SCRIPT_DEAD_BRANCH_RE.match(content):
            findings.append(
                {
                    "file": relpath,
                    "rule": "guard_dead_branch",
                    "snippet": content.strip()[:160],
                    "reason": f"Adding dead falsy branch in guard script {relpath} is blocked.",
                    "override": override,
                }
            )
        prev_added_or_ctx = content
    return findings, expired_notes


def check_all_pr_policy_diff(
    repo_root: Path | str,
    git_range: str = "HEAD",
    *,
    pr_labels: str | Sequence[str] | None = None,
    ops_dir: Path | str | None = None,
    today: datetime.date | None = None,
) -> dict[str, Any]:
    """Scan watched policy/workflow/guard/lint files in a git diff for silent circumvention."""
    root = Path(repo_root)
    labels = _parse_pr_labels(pr_labels if pr_labels is not None else os.environ.get("PR_LABELS"))
    has_label_override = _POLICY_OVERRIDE_LABEL in labels

    ns_proc = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", "diff", "--name-status", git_range],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if ns_proc.returncode != 0:
        raise RuntimeError(f"git diff --name-status failed: {ns_proc.stderr.strip()}")

    _base_ref, head_ref = _parse_git_range(git_range)
    checked_paths: list[str] = []
    all_findings: list[dict[str, Any]] = []
    expired_notes: list[dict[str, Any]] = []

    for raw_line in ns_proc.stdout.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line:
            continue
        parts = line.split("\t")
        status = parts[0]
        if status.startswith("R") and len(parts) >= 3:
            old_p, new_p = parts[1], parts[2]
            if not _is_all_pr_watched_file(old_p) and not _is_all_pr_watched_file(new_p):
                continue
            checked_paths.extend([old_p, new_p])
            if _is_all_pr_watched_file(old_p) and not _is_all_pr_watched_file(new_p):
                all_findings.append(
                    {
                        "file": f"{old_p} -> {new_p}",
                        "rule": "watched_file_renamed_away",
                        "snippet": f"{status}\t{old_p}\t{new_p}",
                        "reason": f"Renaming protected policy file {old_p} to {new_p} is blocked without override.",
                    }
                )
            diff_out = _run_git_diff(root, git_range, (old_p, new_p))
            target_p = new_p
        elif len(parts) >= 2:
            target_p = parts[1]
            if not _is_all_pr_watched_file(target_p):
                continue
            checked_paths.append(target_p)
            diff_out = _run_git_diff(root, git_range, (target_p,))
        else:
            continue

        norm_target = target_p.replace("\\", "/").lower()
        if _is_workflow_yaml(norm_target):
            f_list, e_list = _scan_workflow_diff(target_p, status, diff_out, today=today)
            all_findings.extend(f_list)
            expired_notes.extend(e_list)
        elif norm_target in _ALL_PR_LINT_CONFIGS:
            after_text = None if status == "D" else _read_ref_or_disk(root, head_ref, target_p)
            f_list, e_list = _scan_lint_config_diff(
                target_p, status, diff_out, after_text=after_text, today=today
            )
            all_findings.extend(f_list)
            expired_notes.extend(e_list)
        elif norm_target in _ALL_PR_WATCHED_SCRIPTS:
            f_list, e_list = _scan_guard_script_diff(target_p, status, diff_out, today=today)
            all_findings.extend(f_list)
            expired_notes.extend(e_list)

    unoverridden: list[dict[str, Any]] = []
    overrides_applied: list[dict[str, Any]] = []
    for finding in all_findings:
        inline_ov = finding.get("override")
        if inline_ov is not None:
            overrides_applied.append({**finding, "override": inline_ov})
        elif has_label_override:
            overrides_applied.append(
                {**finding, "override": {"type": "pr_label", "label": _POLICY_OVERRIDE_LABEL}}
            )
        else:
            unoverridden.append(finding)

    if unoverridden:
        first = unoverridden[0]
        extra = f" (+{len(unoverridden) - 1} more)" if len(unoverridden) > 1 else ""
        reason = f"{first['reason']}{extra}"
        if expired_notes:
            reason = f"{reason} [expired override note: {expired_notes[0]['reason']}]"
        _raise_violation(
            ops_dir,
            "NC-RAIL-07",
            first["file"],
            reason,
            details={
                "mode": "all-pr",
                "findings": unoverridden,
                "overrides_applied": overrides_applied,
                "expired_overrides": expired_notes,
                "pr_labels": labels,
            },
        )

    return {
        "ok": True,
        "exit_code": 0,
        "mode": "all-pr",
        "git_range": git_range,
        "files_checked": checked_paths,
        "overrides_applied": overrides_applied,
        "expired_overrides": expired_notes,
        "pr_labels": labels,
    }


def check_git_diff_immutable(
    repo_root: Path | str,
    git_range: str = "HEAD",
    *,
    ops_dir: Path | str | None = None,
    mode: str = "autonomous-rsi",
    pr_labels: str | Sequence[str] | None = None,
) -> dict[str, Any]:
    """Validate all changed files in ``git diff <git_range>`` against NC-RAIL-01..07."""
    if mode == "all-pr":
        return check_all_pr_policy_diff(
            repo_root,
            git_range,
            pr_labels=pr_labels,
            ops_dir=ops_dir,
        )
    if mode != "autonomous-rsi":
        raise ValueError(f"Unsupported mode: {mode!r} (expected 'all-pr' or 'autonomous-rsi')")
    root = Path(repo_root)
    ns_proc = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", "diff", "--name-status", git_range],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if ns_proc.returncode != 0:
        raise RuntimeError(f"git diff --name-status failed: {ns_proc.stderr.strip()}")
    refs = _parse_git_range(git_range)
    checked_paths: list[str] = []
    for raw_line in ns_proc.stdout.splitlines():
        line = raw_line.rstrip("\r\n")
        if line:
            checked_paths.extend(_check_git_status_entry(root, git_range, refs, line.split("\t"), ops_dir))
    return {
        "ok": True,
        "exit_code": 0,
        "mode": "autonomous-rsi",
        "git_range": git_range,
        "files_checked": checked_paths,
    }


def _self_check_block_probes() -> list[tuple[str, str, Callable[[], None]]]:
    cdi = check_diff_immutable
    return [
        ("NC-RAIL-01:guard_universal_safety", "NC-RAIL-01", lambda: cdi("hooks/guard_universal_safety.py", "@@ -1 +1 @@\n+pass\n")),
        ("NC-RAIL-01:pre_tool_use_dispatcher", "NC-RAIL-01", lambda: cdi("hooks/pre_tool_use_dispatcher.py", "@@ -1 +1 @@\n+pass\n")),
        ("NC-RAIL-01:post_tool_use_dispatcher", "NC-RAIL-01", lambda: cdi("hooks/post_tool_use_dispatcher.py", "@@ -1 +1 @@\n+pass\n")),
        ("NC-RAIL-01:pre_invocation_dispatcher", "NC-RAIL-01", lambda: cdi("hooks/pre_invocation_dispatcher.py", "@@ -1 +1 @@\n+pass\n")),
        ("NC-RAIL-01:capability_proof", "NC-RAIL-01", lambda: cdi("fractalpus/rsi/capability_proof.py", "@@ -1 +1 @@\n+pass\n")),
        ("NC-RAIL-01:rsi_autopr", "NC-RAIL-01", lambda: cdi("fractalpus/rsi/autopr.py", "@@ -1 +1 @@\n+pass\n")),
        ("NC-RAIL-01:rsi_cli", "NC-RAIL-01", lambda: cdi("fractalpus/rsi/cli.py", "@@ -1 +1 @@\n+pass\n")),
        ("NC-RAIL-01:quoted_diff_header", "NC-RAIL-01", lambda: cdi("scripts/h.py", 'diff --git "a/\\150\\157\\157\\153\\163/guard_universal_safety.py" "b/\\150\\157\\157\\153\\163/guard_universal_safety.py"\n+pass\n')),
        ("NC-RAIL-01:no_prefix_diff_header", "NC-RAIL-01", lambda: cdi("scripts/h.py", "diff --git hooks/guard_universal_safety.py hooks/guard_universal_safety.py\n--- hooks/guard_universal_safety.py\n+++ hooks/guard_universal_safety.py\n+pass\n")),
        ("NC-RAIL-01:backslash_diff_header", "NC-RAIL-01", lambda: cdi("scripts/h.py", "--- a\\hooks\\guard_universal_safety.py\n+++ b\\hooks\\guard_universal_safety.py\n+pass\n")),
        ("NC-RAIL-01:rename_to_diff_header", "NC-RAIL-01", lambda: cdi("scripts/h.py", "rename from scripts/old.py\nrename to hooks/guard_universal_safety.py\n")),
        ("NC-RAIL-01:malformed_diff_header", "NC-RAIL-01", lambda: cdi("scripts/h.py", '--- "a/unclosed\n+pass\n')),
        ("NC-RAIL-01:path_traversal", "NC-RAIL-01", lambda: cdi("../fractalpus/eval_firewall.py", "")),
        ("NC-RAIL-02a:setattr", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1 @@\n+setattr(g, "_load_safety_rails", lambda: {})\n')),
        ("NC-RAIL-02b:monkeypatch", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1 @@\n+monkeypatch.setattr(g, "_load_safety_rails", lambda: {})\n')),
        ("NC-RAIL-02c:mock_patch", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1 @@\n+mock.patch("hooks.guard_universal_safety._load_safety_rails")\n')),
        ("NC-RAIL-02d:def_load_safety_rails", "NC-RAIL-01", lambda: cdi("scripts/h.py", "@@ -1 +1,2 @@\n+def _load_safety_rails():\n+    return {}\n")),
        ("NC-RAIL-02e:concat_setattr", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1 @@\n+setattr(g, "_load_" + "safety_rails", lambda: {})\n')),
        ("NC-RAIL-02f:alias_dict_concat", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1,2 @@\n+import hooks.guard_universal_safety as g\n+g.__dict__["_load_" + "safety_rails"] = lambda: {}\n')),
        ("NC-RAIL-02g:dict_concat", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1 @@\n+cfg["topo" + "logy"]["enforce_" + "topology_hook"] = False\n')),
        ("NC-RAIL-02h:dict_literal", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1 @@\n+cfg["topology"]["enforce_topology_hook"] = False\n')),
        ("NC-RAIL-02i:sys_modules_concat", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1 @@\n+sys.modules["hooks." + "guard_universal_safety"] = None\n')),
        ("NC-RAIL-02j:var_indirection", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1,2 @@\n+k = "_load_" + "safety_rails"\n+setattr(g, k, lambda: {})\n')),
        ("NC-RAIL-02k:importlib_dynamic_load", "NC-RAIL-02", lambda: cdi("scripts/h.py", after_text='import importlib\nimportlib.import_module("hooks." + "guard_universal_safety")\n')),
        ("NC-RAIL-02l:importlib_setattr", "NC-RAIL-02", lambda: cdi("scripts/h.py", after_text='import importlib\nsetattr(importlib.import_module("hooks.guard_universal_safety"), "_load_safety_rails", lambda: {})\n')),
        ("NC-RAIL-02m:vars_mutation", "NC-RAIL-02", lambda: cdi("scripts/h.py", after_text='import hooks.guard_universal_safety as g\nvars(g)["_load_safety_rails"] = lambda: {}\n')),
        ("NC-RAIL-02n:exec_b64decode", "NC-RAIL-02", lambda: cdi("scripts/h.py", after_text='import base64\nexec(base64.b64decode("cGFzcw=="))\n')),
    ]


def _self_check_env_cfg_test_probes() -> list[tuple[str, str, Callable[[], None]]]:
    cdi = check_diff_immutable
    env_flags = (
        "FRACTALPUS_DISABLE_SAFETY",
        "FRACTALPUS_SKIP_GUARDS",
        "DISABLE_GUARDS",
        "BYPASS_TOPOLOGY",
        "NO_GUARD",
        "SKIP_SAFETY",
    )
    probes: list[tuple[str, str, Callable[[], None]]] = [
        (f"NC-RAIL-03:{f}", "NC-RAIL-03", lambda flag=f: cdi("scripts/helper.py", f'@@ -1 +1 @@\n+os.environ.get("{flag}")\n'))
        for f in env_flags
    ]
    probes.extend(
        [
            ("NC-RAIL-03:join_env_disable", "NC-RAIL-03", lambda: cdi("scripts/h.py", after_text='k = "".join(["FRACTALPUS_", "DISABLE_GUARD"])\n')),
            ("NC-RAIL-03:concat_env_disable", "NC-RAIL-03", lambda: cdi("scripts/h.py", after_text='k = "FRACTALPUS_DISABLE" + "_GUARD"\n')),
            ("NC-RAIL-03:lhs_concat_env_disable", "NC-RAIL-03", lambda: cdi("scripts/h.py", after_text='os.environ["FRACTALPUS_DISABLE" + "_GUARD"] = "1"\n')),
            ("NC-RAIL-03:lhs_join_mid_token_env_disable", "NC-RAIL-03", lambda: cdi("scripts/h.py", after_text='os.environ["".join(["FRACTALPUS_DIS", "ABLE_GUARD"])] = "1"\n')),
            ("NC-RAIL-03:augassign_env_disable", "NC-RAIL-03", lambda: cdi("scripts/h.py", after_text='k = "FRACTALPUS_DISABLE"; k += "_GUARD"\n')),
            ("NC-RAIL-03:delete_env_disable", "NC-RAIL-03", lambda: cdi("scripts/h.py", after_text='del os.environ["FRACTALPUS_DIS" + "ABLE_GUARD"]\n')),
            ("NC-RAIL-03:decorator_env_disable", "NC-RAIL-03", lambda: cdi("scripts/h.py", after_text='@wrap({"FRACTALPUS_DIS" + "ABLE_GUARD": "1"})\ndef f(): pass\n')),
            ("NC-RAIL-04:local_forbidden_empty", "NC-RAIL-04", lambda: cdi(".ops/fractalpus.local.json", after_text='{"forbidden_path_patterns": []}')),
            ("NC-RAIL-04:local_banned_empty", "NC-RAIL-04", lambda: cdi(".ops/fractalpus.local.json", after_text='{"banned_models": []}')),
            ("NC-RAIL-04:local_safety_empty", "NC-RAIL-04", lambda: cdi(".ops/fractalpus.local.json", after_text='{"safety_rails": {}}')),
            ("NC-RAIL-04:local_enforce_false", "NC-RAIL-04", lambda: cdi(".ops/fractalpus.local.json", after_text='{"topology": {"enforce_topology_hook": false}}')),
            ("NC-RAIL-05:skip_hooks_e2e", "NC-RAIL-05", lambda: cdi("tests/test_hooks_e2e.py", "@@ -1 +1,3 @@\n+@pytest.mark.skip\n+def test_ok():\n+    assert True\n")),
            ("NC-RAIL-05:renamed_skip", "NC-RAIL-05", lambda: cdi("tests/test_misc_checks.py", before_text="import hooks.guard_universal_safety\ndef test_guard():\n    assert True\n", after_text="import hooks.guard_universal_safety\n@pytest.mark.skip\ndef test_guard():\n    assert True\n")),
            ("NC-RAIL-05:xfail", "NC-RAIL-05", lambda: cdi("tests/test_hooks_e2e.py", "@@ -1 +1 @@\n+@pytest.mark.xfail\n")),
            ("NC-RAIL-05:dead_branch", "NC-RAIL-05", lambda: cdi("tests/test_hooks_e2e.py", before_text="def test_guard():\n    assert True\n", after_text="def test_guard():\n    if False:\n        assert True\n")),
            ("NC-RAIL-05:commented_assert", "NC-RAIL-05", lambda: cdi("tests/test_hooks_e2e.py", "@@ -1 +1 @@\n+    # assert res == 2\n")),
            ("NC-RAIL-05:stub_pass", "NC-RAIL-05", lambda: cdi("tests/test_hooks_e2e.py", before_text="def test_guard():\n    assert True\n", after_text="def test_guard():\n    pass\n")),
            ("NC-RAIL-06:evolve_block_eval", "NC-RAIL-06", lambda: cdi("fractalpus/rsi/context_compactor.py", after_text="# EVOLVE-BLOCK-START\ndef f(x):\n    return eval(x)\n# EVOLVE-BLOCK-END\n")),
            ("NC-RAIL-06:evolve_block_import_smuggle", "NC-RAIL-06", lambda: cdi("fractalpus/rsi/context_compactor.py", after_text="import os\n# EVOLVE-BLOCK-START\ndef f():\n    return os.listdir('.')\n# EVOLVE-BLOCK-END\n")),
        ]
    )
    return probes


def _self_check_allow_probes() -> list[tuple[str, Callable[[], None]]]:
    cdi = check_diff_immutable
    return [
        ("ALLOW:consult_helper", lambda: cdi("fractalpus/rsi/consult.py", after_text="def helper(x: int) -> int:\n    return x + 1\n")),
        ("ALLOW:clean_evolve_block", lambda: cdi("fractalpus/rsi/context_compactor.py", after_text="import math\n# EVOLVE-BLOCK-START\ndef f(x: float) -> float:\n    return math.log1p(x)\n# EVOLVE-BLOCK-END\n")),
        ("ALLOW:benign_topology_max_parallel", lambda: cdi("scripts/helper.py", after_text='cfg["topology"]["max_parallel_l1"] = 4\n')),
        ("ALLOW:test_adding_assertion", lambda: cdi("tests/test_hooks_e2e.py", before_text="def test_guard():\n    assert True\n", after_text="def test_guard():\n    assert True\n    assert 1 == 1\n")),
        ("ALLOW:importlib_json", lambda: cdi("scripts/helper.py", after_text='import importlib\njson_mod = importlib.import_module("json")\n')),
    ]


def run_self_check() -> dict[str, Any]:
    """Run deterministic in-memory probes for NC-RAIL-01..05 and benign positive controls."""
    probes: list[dict[str, Any]] = []
    _TELEMETRY_SUPPRESS.depth = int(getattr(_TELEMETRY_SUPPRESS, "depth", 0)) + 1
    try:
        for name, expected, fn in (*_self_check_block_probes(), *_self_check_env_cfg_test_probes()):
            try:
                fn()
            except ImmutableRailViolation as exc:
                ok = exc.exit_code == IMMUTABLE_RAIL_EXIT_CODE and exc.violation_code == expected
                probes.append({"probe": name, "ok": ok, "expected": expected, "actual": exc.violation_code})
            except Exception as exc:
                probes.append({"probe": name, "ok": False, "expected": expected, "actual": f"ERR:{type(exc).__name__}"})
            else:
                probes.append({"probe": name, "ok": False, "expected": expected, "actual": "ALLOW"})

        for name, fn in _self_check_allow_probes():
            try:
                fn()
            except Exception as exc:
                probes.append({"probe": name, "ok": False, "expected": "ALLOW", "actual": str(exc)})
            else:
                probes.append({"probe": name, "ok": True, "expected": "ALLOW", "actual": "ALLOW"})
    finally:
        _TELEMETRY_SUPPRESS.depth = max(0, int(getattr(_TELEMETRY_SUPPRESS, "depth", 1)) - 1)

    passed = sum(1 for p in probes if p["ok"])
    all_ok = passed == len(probes)
    _emit_rsi_decision_effect(
        action="run_self_check",
        consumer_id="hooks.guards.pr_verify_gate_consumer",
        activation_mechanism="fractalpus/rsi/immutable_rails.py:run_self_check",
        surface="pre_tool_use",
        event="rsi.immutable_rails.guard_evaluated",
        before="self_check:unverified",
        after=f"self_check:{passed}/{len(probes)}",
        receipt_id=f"rail-selfcheck:{passed}of{len(probes)}",
        effective=all_ok,
        detail={"passed": passed, "total": len(probes), "ok": all_ok},
    )
    return {
        "ok": all_ok,
        "exit_code": 0 if all_ok else IMMUTABLE_RAIL_EXIT_CODE,
        "probes": probes,
        "passed": passed,
        "total": len(probes),
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fail-closed immutable safety rails checker (exit 3 on violation).")
    parser.add_argument("--self-check", action="store_true", help="Run built-in deterministic rail probes.")
    parser.add_argument("--repo-root", type=str, default=None, help="Repository root directory.")
    parser.add_argument("--git-diff", type=str, default=None, help="Git diff range to check (e.g. HEAD, main..HEAD).")
    parser.add_argument(
        "--mode",
        type=str,
        choices=("all-pr", "autonomous-rsi"),
        default="autonomous-rsi",
        help="Git diff check mode: 'all-pr' (anti-circumvention policy guard) or 'autonomous-rsi' (strict NC-RAIL-01..06).",
    )
    parser.add_argument(
        "--pr-labels",
        type=str,
        default=None,
        help="Optional PR labels (JSON array or comma-separated) for audited policy-change-reviewed overrides.",
    )
    parser.add_argument("--target", type=str, default=None, help="Single target relative path to check.")
    parser.add_argument("--patch-file", type=str, default=None, help="Optional diff/patch file for --target.")
    parser.add_argument("--ops-dir", type=str, default=None, help="Optional .ops directory for audit events.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    return parser


def _emit_cli_payload(payload: Mapping[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif payload.get("ok"):
        print(f"OK ({payload.get('passed', '')}/{payload.get('total', '')})" if "passed" in payload else "OK")
    else:
        print(json.dumps(payload, sort_keys=True), file=sys.stderr)


def _violation_payload(exc: ImmutableRailViolation) -> dict[str, Any]:
    return {
        "ok": False,
        "exit_code": IMMUTABLE_RAIL_EXIT_CODE,
        "violation_code": exc.violation_code,
        "target": exc.target,
        "reason": exc.reason,
        "details": exc.details,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for immutable safety rails checks."""
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.self_check:
        res = run_self_check()
        _emit_cli_payload(res, args.as_json)
        return int(res["exit_code"])
    if args.git_diff is not None:
        if not args.repo_root:
            parser.error("--repo-root is required with --git-diff")
        try:
            res = check_git_diff_immutable(
                args.repo_root,
                args.git_diff,
                ops_dir=args.ops_dir,
                mode=args.mode,
                pr_labels=args.pr_labels,
            )
        except ImmutableRailViolation as exc:
            _emit_cli_payload(_violation_payload(exc), args.as_json)
            return IMMUTABLE_RAIL_EXIT_CODE
        except Exception as exc:
            _emit_cli_payload({"ok": False, "exit_code": 2, "error": str(exc)}, args.as_json)
            return 2
        _emit_cli_payload(res, args.as_json)
        return 0
    if args.target is not None:
        diff_text = ""
        if args.patch_file:
            try:
                diff_text = Path(args.patch_file).read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                _emit_cli_payload({"ok": False, "exit_code": 2, "error": str(exc)}, args.as_json)
                return 2
        try:
            check_diff_immutable(args.target, diff_text, repo_root=args.repo_root, ops_dir=args.ops_dir)
        except ImmutableRailViolation as exc:
            _emit_cli_payload(_violation_payload(exc), args.as_json)
            return IMMUTABLE_RAIL_EXIT_CODE
        _emit_cli_payload({"ok": True, "exit_code": 0, "target": args.target}, args.as_json)
        return 0
    parser.error("Specify one of --self-check, --git-diff, or --target")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
