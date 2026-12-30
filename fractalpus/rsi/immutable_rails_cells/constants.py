"""Constants, compiled regexes, exception, and scan state for immutable rails."""

from __future__ import annotations

import base64
import posixpath
import re
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

IMMUTABLE_RAIL_EXIT_CODE = 3
_MAX_AST_FOLD_DEPTH = 16
_MAX_FOLDED_STR_LEN = 4096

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
