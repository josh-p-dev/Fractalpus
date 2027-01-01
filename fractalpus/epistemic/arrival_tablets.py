"""<5ms C5 Executable Arrival Tablets for recurring P0 failure families.

Pure Python 3.10+ stdlib, deterministic, zero external dependencies.
Compiles 6 recurring P0 failure families into fast executable probes with
explicit falsification assumptions, expiry timestamps, and firing/prevented
telemetry persistence.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Callable, Sequence
import contextvars
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, Literal

TabletVerdict = Literal["CONFIRMED", "FALSIFIED", "BLOCKED_P0", "NO_TABLETS_YET"]

_DEFAULT_EXPIRY_DAYS = 90
_DEFAULT_EXPIRY_UTC = (
    datetime.now(timezone.utc) + timedelta(days=_DEFAULT_EXPIRY_DAYS)
).strftime("%Y-%m-%dT%H:%M:%SZ")

_MAX_EVIDENCE_PER_TABLET = 12
COMPILED_TABLETS_RELPATH = Path(".ops/rsi/compiled_arrival_tablets.json")
MAX_TABLET_BYTES = 32_768
_COMPILED_LANG_SUFFIXES: dict[str, frozenset[str]] = {
    "python": frozenset({".py", ".pyw", ".pyi"}),
    "rust": frozenset({".rs"}),
    "typescript": frozenset({".ts", ".tsx", ".mts", ".cts"}),
    "javascript": frozenset({".js", ".jsx", ".mjs", ".cjs"}),
    "blood": frozenset({".blood", ".bld"}),
    "shell": frozenset({".sh", ".bash", ".zsh", ".ps1", ".cmd", ".bat"}),
    "generic": frozenset(),
}
_SKIP_WALK_DIRS = frozenset(
    {".git", ".ops", "node_modules", "__pycache__", "target", ".blood-cache", ".venv", "venv", "dist", "build"}
)
_AST_CALL_PRED_RE = re.compile(
    r"^ast:call:([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)(?::(missing_kwarg|kwarg_true):([A-Za-z_]\w*))?$"
)
_AST_IMPORT_PRED_RE = re.compile(r"^ast:import:([A-Za-z_]\w*)$")
_REQUIRED_COMPILED_FIELDS = (
    "tablet_id",
    "title",
    "severity",
    "falsifies_assumption",
    "expiry_utc",
    "language",
    "kind",
    "pattern_or_ast_predicate",
    "source_pr",
    "rule_id",
)

# Targeted hot-path defaults per tablet so default runs stay well under 5ms.
_DEFAULT_HOT_PATHS: dict[str, tuple[str, ...]] = {
    "T-P0-NULL-WORK-DRY-RUN": (
        "fractalpus/smartscripts/runtime.py",
        "fractalpus-native/smartscripts/executor.blood",
        "fractalpus-native/smartscripts/main.blood",
    ),
    "T-P0-BLOOD-RANDOM-FIXED-PROD": (
        "fractalpus-native/smartscripts/main.blood",
        "fractalpus-native/smartscripts/executor.blood",
        "fractalpus-native/hooks/main.blood",
        "fractalpus-native/bus_comms/main.blood",
    ),
    "T-P0-BLOOD-UNSCOPED-DB": (
        "fractalpus-native/toolchain/bootstrap_blood.py",
    ),
    "T-P0-BASH-SECRET-BYPASS": (
        "fractalpus/smartscripts/runtime.py",
        "fractalpus/mcp_server/tools.py",
        "fractalpus-native/smartscripts/executor.blood",
        "fractalpus-native/smartscripts/main.blood",
    ),
    "T-P0-MCP-PATH-TRAVERSAL": (
        "fractalpus/mcp_server/tools.py",
        "fractalpus/smartscripts/runtime.py",
    ),
    "T-P0-MISSING-REPO-FAKE-CREDITS": (
        "fractalpus/smartscripts/runtime.py",
        "fractalpus-native/smartscripts/main.blood",
        "fractalpus-native/smartscripts/executor.blood",
    ),
}

_SUFFIXES = {
    "T-P0-NULL-WORK-DRY-RUN": frozenset({".py", ".blood"}),
    "T-P0-BLOOD-RANDOM-FIXED-PROD": frozenset({".blood"}),
    "T-P0-BLOOD-UNSCOPED-DB": frozenset({".py", ".sh", ".ps1", ".yml", ".yaml"}),
    "T-P0-BASH-SECRET-BYPASS": frozenset({".py", ".blood", ".sh", ".ps1"}),
    "T-P0-MCP-PATH-TRAVERSAL": frozenset({".py", ".blood"}),
    "T-P0-MISSING-REPO-FAKE-CREDITS": frozenset({".py", ".blood"}),
}

# Precompiled patterns for <5ms probe execution.
_BLOOD_TOKENS_SAVED_INC_RE = re.compile(r"\btokens_saved\s*\+=")
_BLOOD_IF_DRY_RUN_RE = re.compile(r"\bif\s+(?:\(\s*)?dry_run\b")
_BLOOD_EFFECTIVE_NO_DRY_RE = re.compile(
    r"\blet\s+effective\s*(?::\s*u64)?\s*=\s*if\s+res\.exit_code\s*==\s*0\b"
)
_BLOOD_DRY_RUN_GUARD_RE = re.compile(r"!\s*res\.dry_run\b|!\s*dry_run\b|not\s+dry_run\b")

_BLOOD_RANDOM_FIXED_RE = re.compile(r"\bstd\.sys\.Random\.Fixed\b")
_BLOOD_TEST_BLOCK_RE = re.compile(r'^\s*test\s+"')
_BLOOD_BENCH_FN_RE = re.compile(r"\bfn\s+cmd_bench\b")

_BLOOD_CLI_CMD_RE = re.compile(r"\bblood\s+(?:check|lint|test|build)\b")
_BLOOD_CLI_ARGV_RE = re.compile(
    r'(?:["\']blood(?:\.exe)?["\']|\bblood_bin|\bresolved_bin)\s*,\s*["\'](?:check|lint|test|build)["\']'
)

_SECRET_TOKEN_RE = re.compile(
    r"(?:\.env\b|id_rsa\b|id_ed25519\b|\.aws[\\/]credentials|\.npmrc\b|\.netrc\b|secrets\.json\b|credentials\.json\b)",
    re.IGNORECASE,
)
_DIRECT_READ_CALL_RE = re.compile(
    r"(?:\bopen\s*\(|\.read_text\s*\(|\.read_bytes\s*\(|\bread_file\s*\(|\bFs\.read_text\s*\(|\bFile\.read\s*\(|\bcat\s+|\btype\s+|\bGet-Content\s+)",
    re.IGNORECASE,
)
_SHELL_C_RE = re.compile(
    r"""(?:\b(?:sh|bash)\s+-c\b|["'](?:sh|bash)["']\s*,\s*["']-c["'])"""
)
_GUARD_DEF_CONTEXT_RE = re.compile(
    r"(?:_FORBIDDEN_|forbidden|check_bucket_a_safe|is_forbidden_|_SECRET_PATTERNS|reject(?:ed|s|ing)?|block(?:ed|s|ing)?|deny|denied|re\.compile\(|contains\()",
    re.IGNORECASE,
)

_TRAVERSAL_JOIN_RE = re.compile(
    r"(?:(?:store_dir|repo_root|base_dir|skills_dir|root)\s*/\s*(?:skill_id|rel_path|user_path|path_arg|candidate|name|subpath)\b"
    r"|os\.path\.join\([^)]*\b(?:skill_id|rel_path|user_path|path_arg|candidate)\b)"
)
_TRAVERSAL_GUARD_RE = re.compile(
    r"""(?:\.\.|is_relative_to|relative_to\(|validate_safe_repo_path|commonpath|path\s+traversal)"""
)
_DEF_PY_OR_BLOOD_RE = re.compile(r"^\s*(?:async\s+)?(?:def|pub\s+fn|priv\s+fn|fn)\s+[A-Za-z_]")

_MISSING_REPO_TRIGGER_RE = re.compile(
    r"(?:missing_repo|repo_not_found|preflight_failed|load_failed|FileNotFoundError|not\s+[A-Za-z0-9_.]+\.(?:is_dir|exists)\(\)|!\s*SmartFs\.exists\()"
)
_FAKE_CREDIT_RE = re.compile(
    r"""(?:["']effective["']|\btokens_saved(?:_est)?\s*[:=]\s*[1-9]\d*|\bbaseline_tokens_saved\s*[:=]\s*[1-9]\d*|\btokens_saved\s*\+=|\beffective\s*(?::\s*u64)?\s*=\s*(?:1\b|1u64\b|True\b))"""
)

_SELF_GUARD_FILENAMES = frozenset(
    {
        "arrival_tablets.py",
        "anti_sandbag_auditor.py",
        "oss_shield.py",
        "policy_safety.blood",
    }
)


@dataclass(frozen=True)
class FalsificationDiff:
    """Result emitted by a single executable Arrival Tablet or probe."""

    tablet_id: str
    verdict: TabletVerdict
    falsifies_assumption: str
    evidence: list[str]
    elapsed_ms: float
    expiry_utc: str
    expired: bool
    firing_count: int
    prevented_count: int

    def to_dict(self) -> dict[str, Any]:
        safe_elapsed = round(max(0.0, self.elapsed_ms), 4) if math.isfinite(self.elapsed_ms) else 0.0
        return {
            "tablet_id": self.tablet_id,
            "verdict": self.verdict,
            "falsifies_assumption": self.falsifies_assumption,
            "evidence": list(self.evidence),
            "elapsed_ms": safe_elapsed,
            "expiry_utc": self.expiry_utc,
            "expired": self.expired,
            "firing_count": self.firing_count,
            "prevented_count": self.prevented_count,
        }


@dataclass
class ArrivalTablet:
    """Compiled executable tablet guarding a recurring P0 failure family."""

    tablet_id: str
    title: str
    severity: str
    falsifies_assumption: str
    expiry_utc: str
    probe: Callable[[Path, Sequence[Path] | None], tuple[TabletVerdict, list[str]]]
    firing_count: int = 0
    prevented_count: int = 0
    affected_globs: tuple[str, ...] = ()
    language: str = "generic"
    source_rule_id: str = ""
    source_pr: str = ""
    compiled: bool = False

    def is_eligible_path(self, rel: Path) -> bool:
        """Return True if ``rel`` (repo-relative) should be checked by this tablet."""
        if not self.compiled:
            return _eligible(self.tablet_id, rel)
        posix = rel.as_posix().replace("\\", "/").removeprefix("./")
        if posix == ".ops" or posix.startswith(".ops/") or _is_self_guard_file(rel):
            return False
        suffixes = _COMPILED_LANG_SUFFIXES.get(self.language, frozenset())
        if suffixes and rel.suffix.lower() not in suffixes:
            return False
        if self.affected_globs and not any(_tablet_glob_match(posix, g) for g in self.affected_globs):
            return False
        return True


@dataclass(frozen=True)
class TabletSuiteReport:
    """Aggregate report returned by :func:`run_arrival_tablets`."""

    verdict: TabletVerdict
    total_elapsed_ms: float
    checked: int
    confirmed: int
    falsified: int
    blocked_p0: int
    expired: int
    diffs: list[FalsificationDiff]
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        safe_total = (
            round(max(0.0, self.total_elapsed_ms), 4)
            if math.isfinite(self.total_elapsed_ms)
            else 0.0
        )
        return {
            "verdict": self.verdict,
            "total_elapsed_ms": safe_total,
            "checked": self.checked,
            "confirmed": self.confirmed,
            "falsified": self.falsified,
            "blocked_p0": self.blocked_p0,
            "expired": self.expired,
            "diffs": [d.to_dict() for d in self.diffs],
            "errors": list(self.errors),
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _emit_epistemic_decision_effect(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    provenance: str = "live_execution",
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": int(crash_count),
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
            phase=f"epistemic:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _parse_utc(ts: str) -> datetime:
    if not isinstance(ts, str):
        raise ValueError(f"UTC timestamp must be a string, got {type(ts).__name__}")
    cleaned = ts.strip()
    if not cleaned:
        raise ValueError("UTC timestamp must not be empty")
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


_Sources = tuple[tuple[Path, str], ...]
_Result = tuple[TabletVerdict, list[str]]
_Probe = Callable[[Path, Sequence[Path] | None], _Result]
_Scanner = Callable[[_Sources], _Result]
_RUN_FILE_CACHE: contextvars.ContextVar[dict[Path, bytes] | None] = contextvars.ContextVar(
    "_arrival_tablets_file_cache", default=None
)


def _eligible(tablet_id: str, rel: Path) -> bool:
    if tablet_id not in _SUFFIXES:
        return True  # custom probe
    if rel.suffix.lower() not in _SUFFIXES[tablet_id]:
        return False
    if tablet_id == "T-P0-BLOOD-RANDOM-FIXED-PROD":
        return not _is_blood_excluded_path(rel.as_posix())
    return not _is_self_guard_file(rel)


def _read_source(path: Path) -> bytes:
    cache = _RUN_FILE_CACHE.get()
    if cache is None:
        return path.read_bytes()
    if path not in cache:
        cache[path] = path.read_bytes()
    return cache[path]


def _file_probe(tablet_id: str) -> Callable[[_Scanner], _Probe]:
    """Cache only deterministic analysis, keyed by paths and actual source content."""

    def decorate(scan: _Scanner) -> _Probe:
        @lru_cache(maxsize=8)
        def cached(files: tuple[tuple[Path, bytes], ...]) -> _Result:
            return scan(tuple((path, data.decode("utf-8-sig")) for path, data in files))

        def probe(root: Path, targets: Sequence[Path] | None) -> _Result:
            paths = targets if targets is not None else _DEFAULT_HOT_PATHS[tablet_id]
            sources = []
            try:
                if targets is not None:
                    root = root.resolve(strict=True)
                for target in paths:
                    path = root / target
                    if targets is not None:
                        path = path.resolve(strict=True)
                    elif not path.exists():
                        continue
                    rel = path.relative_to(root)
                    if _eligible(tablet_id, rel):
                        sources.append((rel, _read_source(path)))
                if not sources:
                    if targets is None:
                        return "NO_TABLETS_YET", ["No eligible source files yet"]
                    return "BLOCKED_P0", ["No eligible source files"]
                verdict, evidence = cached(tuple(sources))
                return verdict, list(evidence)
            except (OSError, SyntaxError, ValueError, RecursionError) as exc:
                return "BLOCKED_P0", [f"Cannot inspect source: {exc}"]

        return probe

    return decorate


def _is_comment(line: str, suffix: str) -> bool:
    stripped = line.lstrip()
    if not stripped:
        return True
    if suffix == ".blood":
        return stripped.startswith("//")
    if suffix in {".py", ".sh", ".ps1", ".yml", ".yaml"}:
        return stripped.startswith("#")
    return stripped.startswith(("#", "//"))


def _is_self_guard_file(path: Path) -> bool:
    return path.name in _SELF_GUARD_FILENAMES


def _is_blood_excluded_path(rel_posix: str) -> bool:
    low = rel_posix.lower()
    if low.endswith("_tests.blood"):
        return True
    if "verify_proofs/" in low or "neg_compile_test/" in low:
        return True
    return False


def _counter(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def _load_stats(stats_path: Path | None) -> dict[str, dict[str, int]]:
    if stats_path is None or not stats_path.is_file():
        return {}
    try:
        raw = json.loads(stats_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    parsed: dict[str, dict[str, int]] = {}
    for key, val in raw.items():
        if isinstance(key, str) and isinstance(val, dict):
            parsed[key] = {
                "firing_count": _counter(val.get("firing_count")),
                "prevented_count": _counter(val.get("prevented_count")),
            }
    return parsed


def _save_stats(stats_path: Path, stats: dict[str, dict[str, int]]) -> None:
    stats_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(stats_path.parent),
        prefix=f".{stats_path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(stats, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, stats_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _aggregate_verdict(diffs: Sequence[FalsificationDiff]) -> TabletVerdict:
    if not diffs or any(d.expired or d.verdict == "BLOCKED_P0" for d in diffs):
        return "BLOCKED_P0"
    if any(d.verdict == "FALSIFIED" for d in diffs):
        return "FALSIFIED"
    if all(d.verdict == "NO_TABLETS_YET" for d in diffs):
        return "NO_TABLETS_YET"
    return "CONFIRMED"


# ---------------------------------------------------------------------------
# Six executable P0 Arrival Tablet probes
# ---------------------------------------------------------------------------


@lru_cache(maxsize=4)
def _python_tree(text: str) -> ast.Module:
    return ast.parse(text)


def _name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _name(node.slice)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _python_null_work(text: str, rel: str) -> list[str]:
    evidence = []
    dry_nodes: set[ast.AST] = set()
    for node in ast.walk(_python_tree(text)):
        if isinstance(node, ast.If) and _name(node.test) == "dry_run":
            dry_nodes.update(n for stmt in node.body for n in ast.walk(stmt))
            continue
        if isinstance(node, ast.Call):
            fields = {kw.arg: kw.value for kw in node.keywords}
        elif isinstance(node, ast.Dict):
            fields = {_name(k): v for k, v in zip(node.keys, node.values) if k}
        elif isinstance(node, ast.Assign):
            fields = {_name(t): node.value for t in node.targets}
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            fields = {_name(node.target): node.value}
        else:
            continue
        dry = node in dry_nodes or any(
            isinstance(fields.get(key), ast.Constant) and fields[key].value == marker
            for key, marker in (("execution_mode", "dry_run"), ("hit_or_miss", "dry_run"), ("dry_run", True))
        )
        for key in ("tokens_saved_est", "baseline_tokens_saved", "tokens_saved"):
            value = fields.get(key)
            if value is None:
                continue
            if (isinstance(value, ast.Call) and _name(value.func) == "max"
                    and value.args and isinstance(value.args[0], ast.Constant)
                    and value.args[0].value == 1):
                evidence.append(f"{rel}:{value.lineno}: fabricated {key} via max(1, ...)")
            if dry and not (isinstance(value, ast.Constant) and value.value == 0):
                evidence.append(f"{rel}:{value.lineno}: dry_run receipt assigns non-zero {key}")
            if len(evidence) >= _MAX_EVIDENCE_PER_TABLET:
                return evidence
    return evidence


@_file_probe("T-P0-NULL-WORK-DRY-RUN")
def _probe_null_work_dry_run(files: _Sources) -> _Result:
    evidence: list[str] = []
    for fpath, text in files:
        rel = fpath.as_posix()
        suffix = fpath.suffix.lower()
        lines = text.splitlines()

        if suffix == ".py":
            if "tokens_saved" not in text and "dry_run" not in text:
                continue
            evidence.extend(_python_null_work(text, rel))
        elif suffix == ".blood":
            if "tokens_saved" not in text and "effective" not in text:
                continue
            brace_depth = 0
            dry_run_depths: list[int] = []
            # Track (line_no, depth, text) for tokens_saved += inside current function.
            pending_increments: list[tuple[int, int, str]] = []
            for idx, line in enumerate(lines, start=1):
                if _is_comment(line, suffix):
                    continue
                code_part = line.split("//", 1)[0]
                stripped = code_part.strip()
                # Process leading closing braces first so `} else if ... {` exits the prior block.
                leading_closes = len(stripped) - len(stripped.lstrip("}"))
                if leading_closes:
                    brace_depth = max(0, brace_depth - leading_closes)
                    while dry_run_depths and brace_depth < dry_run_depths[-1]:
                        dry_run_depths.pop()
                    if brace_depth == 0:
                        pending_increments.clear()
                    code_after_lead = stripped[leading_closes:]
                else:
                    code_after_lead = stripped

                if _BLOOD_EFFECTIVE_NO_DRY_RE.search(code_part) and not _BLOOD_DRY_RUN_GUARD_RE.search(code_part):
                    evidence.append(
                        f"{rel}:{idx}: effective credit computed without !res.dry_run guard: {stripped}"
                    )
                if _BLOOD_IF_DRY_RUN_RE.search(code_part):
                    for inc_ln, inc_depth, inc_txt in pending_increments:
                        if inc_depth <= brace_depth:
                            evidence.append(
                                f"{rel}:{inc_ln}: unconditional tokens_saved += before dry_run check at line {idx}: {inc_txt}"
                            )
                    pending_increments.clear()
                    if "{" in code_after_lead:
                        dry_run_depths.append(brace_depth + 1)
                if _BLOOD_TOKENS_SAVED_INC_RE.search(code_part):
                    if dry_run_depths:
                        evidence.append(
                            f"{rel}:{idx}: tokens_saved += inside dry_run block: {stripped}"
                        )
                    else:
                        pending_increments.append((idx, brace_depth, stripped))

                for ch in code_after_lead:
                    if ch == "{":
                        brace_depth += 1
                    elif ch == "}":
                        brace_depth = max(0, brace_depth - 1)
                        while dry_run_depths and brace_depth < dry_run_depths[-1]:
                            dry_run_depths.pop()
                        if brace_depth == 0:
                            pending_increments.clear()
        if len(evidence) >= _MAX_EVIDENCE_PER_TABLET:
            break

    if evidence:
        return "BLOCKED_P0", evidence[:_MAX_EVIDENCE_PER_TABLET]
    return "CONFIRMED", []


@_file_probe("T-P0-BLOOD-RANDOM-FIXED-PROD")
def _probe_blood_random_fixed_prod(files: _Sources) -> _Result:
    evidence: list[str] = []
    for fpath, text in files:
        rel = fpath.as_posix()
        lines = text.splitlines()
        if "Random.Fixed" not in text:
            continue
        brace_depth = 0
        ignored_depth: int | None = None
        for idx, line in enumerate(lines, start=1):
            if _is_comment(line, ".blood"):
                continue
            code_part = line.split("//", 1)[0]
            entering_ignored = (
                ignored_depth is None
                and (
                    _BLOOD_TEST_BLOCK_RE.search(code_part) is not None
                    or _BLOOD_BENCH_FN_RE.search(code_part) is not None
                )
            )
            if entering_ignored:
                ignored_depth = brace_depth + 1
            if ignored_depth is None and _BLOOD_RANDOM_FIXED_RE.search(code_part):
                evidence.append(
                    f"{rel}:{idx}: std.sys.Random.Fixed in production Blood code: {code_part.strip()}"
                )
                if len(evidence) >= _MAX_EVIDENCE_PER_TABLET:
                    return "BLOCKED_P0", evidence
            brace_depth += code_part.count("{") - code_part.count("}")
            if brace_depth < 0:
                brace_depth = 0
            if ignored_depth is not None and brace_depth < ignored_depth:
                ignored_depth = None
    if evidence:
        return "BLOCKED_P0", evidence
    return "CONFIRMED", []


@_file_probe("T-P0-BLOOD-UNSCOPED-DB")
def _probe_blood_unscoped_db(files: _Sources) -> _Result:
    evidence: list[str] = []
    for fpath, text in files:
        rel = fpath.as_posix()
        suffix = fpath.suffix.lower()
        lines = text.splitlines()
        if "blood" not in text:
            continue
        for idx, line in enumerate(lines, start=1):
            if ("blood" not in line and "resolved_bin" not in line) or _is_comment(line, suffix):
                continue
            if _BLOOD_CLI_ARGV_RE.search(line):
                window = "\n".join(lines[idx - 1 : min(len(lines), idx + 8)])
                if "--db" not in window:
                    evidence.append(
                        f"{rel}:{idx}: blood argv invocation missing --db: {line.strip()}"
                    )
            elif _BLOOD_CLI_CMD_RE.search(line):
                stripped = line.strip()
                # Skip prose-only docstring/comment descriptions unless clearly a command.
                if "--db" in line:
                    continue
                if suffix == ".py" and stripped.startswith(('"""', "'''")):
                    continue
                # Check line continuations (`\` or `` ` ``).
                window_parts = [line]
                j = idx
                while j < len(lines) and window_parts[-1].rstrip().endswith(("\\", "`")):
                    window_parts.append(lines[j])
                    j += 1
                if "--db" not in " ".join(window_parts):
                    evidence.append(
                        f"{rel}:{idx}: blood CLI invocation missing --db: {stripped}"
                    )
            if len(evidence) >= _MAX_EVIDENCE_PER_TABLET:
                return "FALSIFIED", evidence
    if evidence:
        return "FALSIFIED", evidence
    return "CONFIRMED", []


@_file_probe("T-P0-BASH-SECRET-BYPASS")
def _probe_bash_secret_bypass(files: _Sources) -> _Result:
    evidence: list[str] = []
    for fpath, text in files:
        rel = fpath.as_posix()
        suffix = fpath.suffix.lower()
        lines = text.splitlines()
        text_low = text.lower()
        has_secret_candidate = any(
            tok in text_low
            for tok in (".env", "id_rsa", "id_ed25519", "credentials", ".npmrc", ".netrc", "secrets.json")
        )
        has_shell_candidate = "-c" in text and ("sh" in text or "bash" in text)
        if not has_secret_candidate and not has_shell_candidate:
            continue
        in_docstring = False
        for idx, line in enumerate(lines, start=1):
            if not in_docstring and ('"""' not in line and "'''" not in line):
                if "-c" not in line and "." not in line and "id_" not in line:
                    continue
            stripped = line.strip()
            if suffix == ".py" and stripped.startswith(('"""', "'''")):
                quotes = stripped[:3]
                if stripped.count(quotes) == 1:
                    in_docstring = not in_docstring
                continue
            if in_docstring or _is_comment(line, suffix):
                continue
            hit_secret = (
                has_secret_candidate
                and _SECRET_TOKEN_RE.search(line) is not None
                and _DIRECT_READ_CALL_RE.search(line) is not None
            )
            hit_shell = (
                (not hit_secret)
                and has_shell_candidate
                and ("-c" in line)
                and (_SHELL_C_RE.search(line) is not None)
            )
            if not hit_secret and not hit_shell:
                continue
            if _GUARD_DEF_CONTEXT_RE.search(line):
                continue
            if hit_secret:
                evidence.append(
                    f"{rel}:{idx}: direct secret/credential file read: {stripped}"
                )
            else:
                evidence.append(
                    f"{rel}:{idx}: unguarded sh -c / bash -c shell bypass: {stripped}"
                )
            if len(evidence) >= _MAX_EVIDENCE_PER_TABLET:
                return "BLOCKED_P0", evidence
    if evidence:
        return "BLOCKED_P0", evidence
    return "CONFIRMED", []


_PATH_ROOTS = {"store_dir", "repo_root", "base_dir", "skills_dir", "root"}
_PATH_INPUTS = {"skill_id", "rel_path", "user_path", "path_arg", "candidate", "name", "subpath"}


def _joined_input(node: ast.AST) -> str | None:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        if _name(node.left) in _PATH_ROOTS and _name(node.right) in _PATH_INPUTS:
            return _name(node.right)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "join" and _name(node.func.value) == "path":
            return next((_name(arg) for arg in node.args if _name(arg) in _PATH_INPUTS), None)
    return None


def _rejects_path(stmt: ast.stmt, name: str) -> bool:
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        call = stmt.value
        if _name(call.func) == "validate_safe_repo_path":
            return any(_name(arg) == name for arg in call.args)
        if isinstance(call.func, ast.Attribute) and call.func.attr == "relative_to":
            return _name(call.func.value) == name
    if not isinstance(stmt, ast.If) or not any(isinstance(s, (ast.Raise, ast.Return)) for s in stmt.body):
        return False
    for test in ast.walk(stmt.test):
        if (isinstance(test, ast.Compare) and _name(test.left) == ".."
                and isinstance(test.ops[0], (ast.In, ast.Eq))
                and any(_name(n) == name for n in ast.walk(test.comparators[0]))):
            return True
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            call = test.operand
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "is_relative_to" and _name(call.func.value) == name):
                return True
    return False


def _python_traversal(text: str, rel: str) -> list[str]:
    tree = _python_tree(text)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    evidence = []
    for node in parents:
        name = _joined_input(node)
        if not name:
            continue
        # Only executable guards in the same statement block can protect the join.
        stmt = node
        while not isinstance(stmt, ast.stmt):
            stmt = parents[stmt]
        block = next(
            body for _, body in ast.iter_fields(parents[stmt])
            if isinstance(body, list) and stmt in body
        )
        index = block.index(stmt)
        if any(_rejects_path(s, name) for s in block[:index]):
            continue
        if isinstance(stmt, ast.Assign) and index + 1 < len(block):
            result = _name(stmt.targets[0])
            if result and _rejects_path(block[index + 1], result):
                continue
        evidence.append(f"{rel}:{node.lineno}: path join without containment guard: {ast.unparse(node)}")
        if len(evidence) >= _MAX_EVIDENCE_PER_TABLET:
            break
    return evidence


@_file_probe("T-P0-MCP-PATH-TRAVERSAL")
def _probe_mcp_path_traversal(files: _Sources) -> _Result:
    evidence: list[str] = []
    for fpath, text in files:
        rel = fpath.as_posix()
        suffix = fpath.suffix.lower()
        lines = text.splitlines()
        if not lines:
            continue
        if "/" not in text and "os.path.join" not in text:
            continue
        if not any(
            k in text for k in ("skill_id", "rel_path", "user_path", "path_arg", "candidate", "subpath", "name")
        ):
            continue
        if suffix == ".py":
            evidence.extend(_python_traversal(text, rel))
            if len(evidence) >= _MAX_EVIDENCE_PER_TABLET:
                return "BLOCKED_P0", evidence[:_MAX_EVIDENCE_PER_TABLET]
            continue
        # Segment into enclosing function spans lazily only when a join actually hits.
        fn_starts: list[int] | None = None
        for idx, line in enumerate(lines, start=1):
            if "/" not in line and "os.path.join" not in line:
                continue
            if _is_comment(line, suffix):
                continue
            if not _TRAVERSAL_JOIN_RE.search(line):
                continue
            if fn_starts is None:
                fn_starts = [
                    i for i, ln in enumerate(lines) if _DEF_PY_OR_BLOOD_RE.search(ln)
                ]
            # Find enclosing function window.
            start = 0
            end = len(lines)
            for pos, fstart in enumerate(fn_starts):
                if fstart < idx:
                    start = fstart
                    end = fn_starts[pos + 1] if pos + 1 < len(fn_starts) else len(lines)
                else:
                    break
            fn_body = "\n".join(lines[start:end])
            if not _TRAVERSAL_GUARD_RE.search(fn_body):
                evidence.append(
                    f"{rel}:{idx}: path join without '..' / containment guard: {line.strip()}"
                )
                if len(evidence) >= _MAX_EVIDENCE_PER_TABLET:
                    return "BLOCKED_P0", evidence
    if evidence:
        return "BLOCKED_P0", evidence
    return "CONFIRMED", []


@_file_probe("T-P0-MISSING-REPO-FAKE-CREDITS")
def _probe_missing_repo_fake_credits(files: _Sources) -> _Result:
    evidence: list[str] = []
    for fpath, text in files:
        rel = fpath.as_posix()
        suffix = fpath.suffix.lower()
        lines = text.splitlines()
        if "effective" not in text and "tokens_saved" not in text:
            continue
        for idx, line in enumerate(lines, start=1):
            if (
                "missing_repo" not in line
                and "repo_not_found" not in line
                and "preflight_failed" not in line
                and "load_failed" not in line
                and "FileNotFoundError" not in line
                and "is_dir()" not in line
                and "exists()" not in line
            ):
                continue
            if _is_comment(line, suffix):
                continue
            if not _MISSING_REPO_TRIGGER_RE.search(line):
                continue
            trigger_indent = len(line) - len(line.lstrip())
            window_end = min(len(lines), idx + 15)
            for j in range(idx, window_end):
                wline = lines[j]
                if not wline.strip() or _is_comment(wline, suffix):
                    continue
                if suffix == ".py":
                    cur_indent = len(wline) - len(wline.lstrip())
                    if cur_indent <= trigger_indent and not wline.lstrip().startswith(
                        ("return", "raise", "pass")
                    ):
                        break
                elif suffix == ".blood" and wline.strip() == "}":
                    break
                if _FAKE_CREDIT_RE.search(wline):
                    evidence.append(
                        f"{rel}:{j + 1}: missing-repo/preflight-fail path emits credit: {wline.strip()}"
                    )
                    break
            if len(evidence) >= _MAX_EVIDENCE_PER_TABLET:
                return "BLOCKED_P0", evidence
    if evidence:
        return "BLOCKED_P0", evidence
    return "CONFIRMED", []


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


@lru_cache(maxsize=4096)
def _tablet_glob_match(path: str, glob: str) -> bool:
    """Segment-aware glob matcher where ``**`` may span zero or more directories."""
    head, _, rest = glob.removeprefix("./").partition("/")
    name, _, tail = path.partition("/")
    if head == "**":
        return not rest or _tablet_glob_match(path, rest) or bool(tail and _tablet_glob_match(tail, glob))
    return fnmatchcase(name, head) and (
        (not rest and not tail) or bool(rest and tail and _tablet_glob_match(tail, rest))
    )


def _ast_node_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _ast_node_name(node.value)
        return f"{base}.{node.attr}" if base else ""
    return ""


def _ast_eager_import_lines(node: ast.AST, module: str) -> list[int]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        return []
    hits: list[int] = []
    if isinstance(node, ast.Import) and any(a.name.split(".")[0] == module for a in node.names):
        hits.append(node.lineno)
    elif isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] == module:
        hits.append(node.lineno)
    children: Sequence[ast.AST] | Any = ast.iter_child_nodes(node)
    if isinstance(node, ast.If) and _ast_node_name(node.test) in ("TYPE_CHECKING", "typing.TYPE_CHECKING"):
        children = node.orelse
    elif isinstance(node, ast.Try) and any(
        h.type and any(_ast_node_name(t) in ("ImportError", "builtins.ImportError", "ModuleNotFoundError") for t in ast.walk(h.type))
        for h in node.handlers
    ):
        children = (*node.handlers, *node.orelse, *node.finalbody)
    for child in children:
        hits.extend(_ast_eager_import_lines(child, module))
    return hits


def _ast_predicate_lines(tree: ast.Module, predicate: str) -> list[int]:
    imp_match = _AST_IMPORT_PRED_RE.fullmatch(predicate)
    if imp_match:
        return sorted(set(_ast_eager_import_lines(tree, imp_match.group(1))))
    call_match = _AST_CALL_PRED_RE.fullmatch(predicate)
    if not call_match and predicate not in ("ast:bare_except", "ast:except_pass", "ast:assert_false"):
        raise ValueError(f"Unsupported AST predicate: {predicate}")
    hits: list[int] = []
    for node in ast.walk(tree):
        if call_match and isinstance(node, ast.Call):
            if _ast_node_name(node.func) != call_match.group(1):
                continue
            op, key = call_match.group(2), call_match.group(3)
            kwargs = {kw.arg: kw.value for kw in node.keywords}
            if (
                not op
                or (op == "missing_kwarg" and key not in kwargs and None not in kwargs)
                or (op == "kwarg_true" and isinstance(kwargs.get(key), ast.Constant) and kwargs[key].value is True)
            ):
                hits.append(node.lineno)
        elif isinstance(node, ast.ExceptHandler):
            if predicate == "ast:bare_except" and node.type is None:
                hits.append(node.lineno)
            elif predicate == "ast:except_pass" and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                hits.append(node.lineno)
        elif predicate == "ast:assert_false" and isinstance(node, ast.Assert):
            if isinstance(node.test, ast.Constant) and node.test.value is False:
                hits.append(node.lineno)
    return sorted(set(hits))


def serialize_compiled_tablet(spec: dict[str, Any]) -> dict[str, Any]:
    """Validate and compact a compiled ArrivalTablet spec to strictly <4KB JSON."""
    missing = [k for k in _REQUIRED_COMPILED_FIELDS if not str(spec.get(k) or "").strip()]
    if missing:
        raise ValueError(f"Missing required compiled tablet fields: {', '.join(missing)}")
    severity = str(spec["severity"]).upper()
    if severity not in ("BLOCKED_P0", "FALSIFIED"):
        raise ValueError(f"Invalid compiled tablet severity: {severity!r}")
    language = str(spec["language"]).lower()
    if language not in _COMPILED_LANG_SUFFIXES:
        raise ValueError(f"Invalid compiled tablet language: {language!r}")
    kind = str(spec["kind"])
    if kind not in ("ast_predicate", "regex"):
        raise ValueError(f"Invalid compiled tablet kind: {kind!r}")
    _parse_utc(str(spec["expiry_utc"]))
    pattern_or_pred = str(spec["pattern_or_ast_predicate"])
    if kind == "regex":
        re.compile(pattern_or_pred, re.MULTILINE)
    raw_wave_idx = spec.get("created_wave_index", 0)
    if isinstance(raw_wave_idx, bool) or raw_wave_idx is None:
        if isinstance(raw_wave_idx, bool):
            raise ValueError("created_wave_index must be a non-negative integer, not bool")
        created_wave_index = 0
    else:
        created_wave_index = int(raw_wave_idx)
    if created_wave_index < 0:
        raise ValueError(f"created_wave_index must be >= 0, got {created_wave_index}")
    raw_exp_waves = spec.get("expires_after_waves", 5)
    if isinstance(raw_exp_waves, bool) or raw_exp_waves is None:
        if isinstance(raw_exp_waves, bool):
            raise ValueError("expires_after_waves must be a positive integer, not bool")
        expires_after_waves = 5
    else:
        expires_after_waves = int(raw_exp_waves)
    if expires_after_waves < 1:
        raise ValueError(f"expires_after_waves must be >= 1, got {expires_after_waves}")
    globs = [str(g).replace("\\", "/").removeprefix("./") for g in (spec.get("affected_globs") or []) if str(g).strip()]
    clean: dict[str, Any] = {
        "tablet_id": str(spec["tablet_id"]).strip(),
        "title": " ".join(str(spec["title"]).split())[:200],
        "severity": severity,
        "falsifies_assumption": " ".join(str(spec["falsifies_assumption"]).split())[:320],
        "expiry_utc": str(spec["expiry_utc"]).strip(),
        "language": language,
        "kind": kind,
        "pattern_or_ast_predicate": pattern_or_pred,
        "affected_globs": globs,
        "source_pr": str(spec["source_pr"]).strip(),
        "rule_id": str(spec["rule_id"]).strip(),
        "wave_id": str(spec.get("wave_id") or "").strip(),
        "created_wave_index": created_wave_index,
        "expires_after_waves": expires_after_waves,
        "active": bool(spec.get("active", True)),
    }
    encoded = json.dumps(clean, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) >= MAX_TABLET_BYTES:
        clean["title"] = clean["title"][:80]
        clean["falsifies_assumption"] = clean["falsifies_assumption"][:120]
        encoded = json.dumps(clean, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) >= MAX_TABLET_BYTES:
        raise ValueError(f"Compiled tablet {clean['tablet_id']} exceeds {MAX_TABLET_BYTES} bytes ({len(encoded)})")
    _emit_epistemic_decision_effect(
        organ_id="fractalpus.epistemic.arrival_tablets",
        action="serialize_compiled_tablet",
        consumer_id="compiled_arrival_tablets_store",
        activation_mechanism="direct_call",
        effective=True,
        before="raw_tablet_spec",
        after=f"serialized:{clean['tablet_id']}:{len(encoded)}B",
        receipt_id=clean["tablet_id"],
        ops_dir=None,
        detail={
            "tablet_id": clean["tablet_id"],
            "severity": clean["severity"],
            "bytes": len(encoded),
        },
    )
    return clean


def format_tablet_card(tablet: ArrivalTablet | dict[str, Any]) -> str:
    """Format a compact (<4KB) single-block summary card for a tablet."""
    if isinstance(tablet, ArrivalTablet):
        tid, sev, exp = tablet.tablet_id, tablet.severity, tablet.expiry_utc
        assumption, src = tablet.falsifies_assumption, tablet.source_pr or "canonical"
        globs = ",".join(tablet.affected_globs) or "hot-paths"
    else:
        tid = str(tablet.get("tablet_id", ""))
        sev = str(tablet.get("severity", "BLOCKED_P0"))
        exp = str(tablet.get("expiry_utc", ""))
        assumption = str(tablet.get("falsifies_assumption", ""))
        src = str(tablet.get("source_pr") or "canonical")
        globs = ",".join(tablet.get("affected_globs") or ()) or "hot-paths"
    card = f"[{tid} | {sev} | src={src} | exp={exp}] scope={globs} — {' '.join(assumption.split())}"
    raw = card.encode("utf-8")
    if len(raw) >= MAX_TABLET_BYTES:
        card = raw[: MAX_TABLET_BYTES - 4].decode("utf-8", errors="ignore") + "..."
    return card


def _iter_matching_repo_files(
    root: Path, globs: tuple[str, ...], suffixes: frozenset[str], max_files: int = 256
) -> tuple[list[Path], bool]:
    """Return ``(matching_files, truncated)``, inspecting explicit literal paths first."""
    found: list[Path] = []
    seen: set[Path] = set()
    patterns = [g.replace("\\", "/").removeprefix("./") for g in globs] or ["**"]
    literals = [p for p in patterns if not any(c in p for c in "*?[")]
    wildcards = [p for p in patterns if any(c in p for c in "*?[")]
    for clean in literals:
        cand = root / clean
        if cand.is_file() and (not suffixes or cand.suffix.lower() in suffixes) and cand not in seen:
            seen.add(cand)
            found.append(cand)
    for clean in wildcards:
        prefix_parts = []
        for part in clean.split("/"):
            if any(c in part for c in "*?["):
                break
            prefix_parts.append(part)
        start = root.joinpath(*prefix_parts) if prefix_parts else root
        if not start.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(start):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_WALK_DIRS)
            for fname in sorted(filenames):
                cand = Path(dirpath) / fname
                rel = cand.relative_to(root)
                if suffixes and rel.suffix.lower() not in suffixes:
                    continue
                if (clean == "**" or _tablet_glob_match(rel.as_posix(), clean)) and cand not in seen:
                    if len(found) >= max_files:
                        return found, True
                    seen.add(cand)
                    found.append(cand)
    return found, False


def _build_compiled_tablet_probe(spec: dict[str, Any]) -> _Probe:
    pattern, kind = str(spec["pattern_or_ast_predicate"]), str(spec["kind"])
    severity: TabletVerdict = "BLOCKED_P0" if spec["severity"] == "BLOCKED_P0" else "FALSIFIED"
    suffixes = _COMPILED_LANG_SUFFIXES.get(str(spec["language"]).lower(), frozenset())
    globs = tuple(spec.get("affected_globs") or ())
    compiled_re = re.compile(pattern, re.MULTILINE) if kind == "regex" else None

    def probe(root: Path, targets: Sequence[Path] | None) -> _Result:
        evidence: list[str] = []
        resolved_root = root.resolve(strict=targets is not None)
        truncated = False
        if targets is not None:
            candidates = []
            for t in targets:
                p = (resolved_root / t).resolve(strict=True)
                rel = p.relative_to(resolved_root)
                posix = rel.as_posix()
                if posix == ".ops" or posix.startswith(".ops/") or _is_self_guard_file(rel):
                    continue
                if (suffixes and rel.suffix.lower() not in suffixes) or (
                    globs and not any(_tablet_glob_match(posix, g) for g in globs)
                ):
                    continue
                candidates.append(p)
            if not candidates:
                return "BLOCKED_P0", ["No eligible source files"]
        else:
            candidates, truncated = _iter_matching_repo_files(resolved_root, globs, suffixes)

        for path in candidates:
            rel = path.relative_to(resolved_root).as_posix()
            try:
                text = _read_source(path).decode("utf-8-sig", errors="replace")
            except OSError as exc:
                return "BLOCKED_P0", [f"{rel}: cannot inspect source: {exc}"]
            if kind == "ast_predicate":
                try:
                    lines = _ast_predicate_lines(_python_tree(text), pattern)
                except (SyntaxError, ValueError, RecursionError) as exc:
                    return "BLOCKED_P0", [f"{rel}: cannot parse for {pattern}: {exc}"]
                for ln in lines:
                    evidence.append(f"{rel}:{ln}: matched compiled Astra predicate {pattern}")
            else:
                assert compiled_re is not None
                for hit in compiled_re.finditer(text):
                    evidence.append(f"{rel}:{text.count(chr(10), 0, hit.start()) + 1}: matched compiled Astra regex {pattern}")
                    if len(evidence) >= _MAX_EVIDENCE_PER_TABLET:
                        break
            if len(evidence) >= _MAX_EVIDENCE_PER_TABLET:
                return severity, evidence[:_MAX_EVIDENCE_PER_TABLET]
        if evidence:
            return severity, evidence[:_MAX_EVIDENCE_PER_TABLET]
        if truncated:
            return "BLOCKED_P0", ["Compiled tablet scan exceeded 256 matching files (incomplete coverage)"]
        return "CONFIRMED", []

    return probe


def _invalid_store_tablet(tablet_id: str, reason: str) -> list[ArrivalTablet]:
    return [
        ArrivalTablet(
            tablet_id=tablet_id,
            title="Compiled arrival tablet store error",
            severity="BLOCKED_P0",
            falsifies_assumption="compiled arrival tablets store is readable and schema-valid",
            expiry_utc=_DEFAULT_EXPIRY_UTC,
            probe=lambda _r, _t, err=reason: ("BLOCKED_P0", [err]),
            compiled=True,
        )
    ]


def load_compiled_arrival_tablets(
    repo_root: Path | str,
    *,
    tablets_path: Path | str | None = None,
) -> list[ArrivalTablet]:
    """Load compiled Astra ArrivalTablets from ``.ops/rsi/compiled_arrival_tablets.json``."""
    path = Path(tablets_path) if tablets_path is not None else Path(repo_root) / COMPILED_TABLETS_RELPATH
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return []
    except OSError as exc:
        return _invalid_store_tablet("T-ASTRA-STORE-UNREADABLE", f"Cannot read {path.name}: {exc}")
    if not raw.strip():
        return _invalid_store_tablet("T-ASTRA-STORE-INVALID", f"Compiled tablets store {path.name} is empty")
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            entries = data
        elif isinstance(data, dict) and isinstance(data.get("tablets"), list):
            entries = data["tablets"]
        else:
            raise ValueError("Expected a list or {'tablets': [...]} object")
        tablets: list[ArrivalTablet] = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("Each compiled tablet entry must be a JSON object")
            if not entry.get("active", True):
                continue
            spec = serialize_compiled_tablet(entry)
            tablets.append(
                ArrivalTablet(
                    tablet_id=spec["tablet_id"],
                    title=spec["title"],
                    severity=spec["severity"],
                    falsifies_assumption=spec["falsifies_assumption"],
                    expiry_utc=spec["expiry_utc"],
                    probe=_build_compiled_tablet_probe(spec),
                    affected_globs=tuple(spec["affected_globs"]),
                    language=spec["language"],
                    source_rule_id=spec["rule_id"],
                    source_pr=spec["source_pr"],
                    compiled=True,
                )
            )
        return tablets
    except (ValueError, KeyError, TypeError, re.error) as exc:
        return _invalid_store_tablet("T-ASTRA-STORE-INVALID", f"Invalid compiled tablets: {exc}")


def default_arrival_tablets(
    repo_root: Path | str | None = None,
    *,
    include_compiled: bool = False,
    tablets_path: Path | str | None = None,
) -> list[ArrivalTablet]:
    """Return canonical C5 Arrival Tablets, optionally appending compiled Astra tablets."""
    base = [
        ArrivalTablet(
            tablet_id="T-P0-NULL-WORK-DRY-RUN",
            title="Null-work / dry-run tokens_saved fabrication guard",
            severity="BLOCKED_P0",
            falsifies_assumption=(
                "dry-run and null-work executions never fabricate tokens_saved > 0 "
                "or emit effective credits"
            ),
            expiry_utc=_DEFAULT_EXPIRY_UTC,
            probe=_probe_null_work_dry_run,
        ),
        ArrivalTablet(
            tablet_id="T-P0-BLOOD-RANDOM-FIXED-PROD",
            title="No std.sys.Random.Fixed in production Blood code",
            severity="BLOCKED_P0",
            falsifies_assumption=(
                "production Blood modules never rely on deterministic std.sys.Random.Fixed"
            ),
            expiry_utc=_DEFAULT_EXPIRY_UTC,
            probe=_probe_blood_random_fixed_prod,
        ),
        ArrivalTablet(
            tablet_id="T-P0-BLOOD-UNSCOPED-DB",
            title="All blood CLI invocations scope compiler state with --db",
            severity="FALSIFIED",
            falsifies_assumption=(
                "all blood check/lint/test/build invocations pass --db for isolated state"
            ),
            expiry_utc=_DEFAULT_EXPIRY_UTC,
            probe=_probe_blood_unscoped_db,
        ),
        ArrivalTablet(
            tablet_id="T-P0-BASH-SECRET-BYPASS",
            title="No direct secret reads or unguarded sh -c / bash -c bypasses",
            severity="BLOCKED_P0",
            falsifies_assumption=(
                "production code never directly reads credential/secret files or "
                "invokes unguarded sh -c / bash -c shells"
            ),
            expiry_utc=_DEFAULT_EXPIRY_UTC,
            probe=_probe_bash_secret_bypass,
        ),
        ArrivalTablet(
            tablet_id="T-P0-MCP-PATH-TRAVERSAL",
            title="MCP and skill_id path resolution rejects '..' traversal",
            severity="BLOCKED_P0",
            falsifies_assumption=(
                "MCP and skill_id path resolution validates and rejects '..' traversal"
            ),
            expiry_utc=_DEFAULT_EXPIRY_UTC,
            probe=_probe_mcp_path_traversal,
        ),
        ArrivalTablet(
            tablet_id="T-P0-MISSING-REPO-FAKE-CREDITS",
            title="Missing-repo / failed-preflight paths never emit fake credits",
            severity="BLOCKED_P0",
            falsifies_assumption=(
                "missing-repo and failed-preflight paths never emit 'effective' events "
                "or tokens_saved > 0"
            ),
            expiry_utc=_DEFAULT_EXPIRY_UTC,
            probe=_probe_missing_repo_fake_credits,
        ),
    ]
    if include_compiled and repo_root is not None:
        seen = {t.tablet_id for t in base}
        for compiled in load_compiled_arrival_tablets(repo_root, tablets_path=tablets_path):
            if compiled.tablet_id not in seen:
                seen.add(compiled.tablet_id)
                base.append(compiled)
    return base


def run_arrival_tablets(
    repo_root: Path | str,
    *,
    target_paths: Sequence[Path | str] | None = None,
    tablet_ids: Sequence[str] | None = None,
    now_utc: datetime | None = None,
    stats_path: Path | str | None = None,
    tablets: Sequence[ArrivalTablet] | None = None,
    include_compiled: bool = True,
    tablets_path: Path | str | None = None,
) -> TabletSuiteReport:
    """Execute Arrival Tablets against ``repo_root`` within the <5ms hot-path budget."""
    suite_start = time.perf_counter()
    root = Path(repo_root)
    now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    norm_targets: list[Path] | None = None
    errors: list[str] = []
    selected_ids = set(tablet_ids) if tablet_ids is not None else None
    active_tablets = (
        list(tablets)
        if tablets is not None
        else default_arrival_tablets(
            root if include_compiled else None,
            include_compiled=include_compiled,
            tablets_path=tablets_path,
        )
    )
    if selected_ids is not None:
        unknown = selected_ids.difference(t.tablet_id for t in active_tablets)
        if unknown:
            errors.append(f"Unknown tablet IDs: {', '.join(sorted(unknown))}")
        active_tablets = [t for t in active_tablets if t.tablet_id in selected_ids]
    if not active_tablets:
        errors.append("No tablets selected")

    if target_paths is not None:
        norm_targets = []
        try:
            root = root.resolve(strict=True)
            for raw in target_paths:
                path = (root / raw).resolve(strict=True)
                if not path.is_relative_to(root) or not path.is_file():
                    errors.append(f"Expected a file inside {root}: {raw}")
                else:
                    norm_targets.append(path)
        except (OSError, RuntimeError, ValueError) as exc:
            errors.append(f"Cannot resolve target: {exc}")
        if not target_paths:
            errors.append("No files supplied")
        if selected_ids is None:
            active_tablets = [
                t for t in active_tablets
                if any(t.is_eligible_path(path.relative_to(root)) for path in norm_targets)
            ]
            if not active_tablets:
                errors.append("No eligible checks for these files")

    if errors:
        report = TabletSuiteReport(
            verdict="BLOCKED_P0", total_elapsed_ms=(time.perf_counter() - suite_start) * 1000,
            checked=0, confirmed=0, falsified=0, blocked_p0=0, expired=0, diffs=[],
            errors=tuple(errors),
        )
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.arrival_tablets",
            action="run_arrival_tablets",
            consumer_id="arrival_tablets_gate",
            activation_mechanism="direct_call",
            effective=False,
            provenance="live_execution",
            before=f"targets={len(norm_targets) if norm_targets is not None else 'hot_paths'}:tablets={len(active_tablets)}",
            after=f"BLOCKED_P0:checked=0:errors={len(errors)}",
            receipt_id="arrival:BLOCKED_P0:0",
            ops_dir=(Path(stats_path).parent if stats_path is not None else root / ".ops"),
            detail={"verdict": "BLOCKED_P0", "checked": 0, "errors": list(errors)},
        )
        return report

    stats_file = Path(stats_path) if stats_path is not None else None
    persisted = _load_stats(stats_file)

    diffs: list[FalsificationDiff] = []
    confirmed = 0
    falsified = 0
    blocked_p0 = 0
    expired_count = 0

    token = _RUN_FILE_CACHE.set({})
    try:
        for tablet in active_tablets:
            t0 = time.perf_counter()
            entry = persisted.get(tablet.tablet_id)
            firing = entry["firing_count"] if entry is not None else _counter(tablet.firing_count)
            prevented = entry["prevented_count"] if entry is not None else _counter(tablet.prevented_count)

            try:
                expiry_dt = _parse_utc(tablet.expiry_utc)
            except (ValueError, TypeError, OverflowError) as exc:
                is_expired = True
                verdict, evidence = "BLOCKED_P0", [f"Invalid tablet expiry_utc {tablet.expiry_utc!r}: {exc}"]
                expired_count += 1
            else:
                is_expired = now >= expiry_dt
                if not is_expired:
                    verdict, evidence = tablet.probe(root, norm_targets)
                    if verdict != "NO_TABLETS_YET":
                        firing += 1
                else:
                    verdict, evidence = "BLOCKED_P0", [f"Tablet expired at {tablet.expiry_utc}"]
                    expired_count += 1
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            if verdict in ("BLOCKED_P0", "FALSIFIED"):
                prevented += 1

            tablet.firing_count = firing
            tablet.prevented_count = prevented
            persisted[tablet.tablet_id] = {
                "firing_count": firing,
                "prevented_count": prevented,
            }

            if verdict == "CONFIRMED":
                confirmed += 1
            elif verdict == "FALSIFIED":
                falsified += 1
            elif verdict == "BLOCKED_P0":
                blocked_p0 += 1

            diffs.append(
                FalsificationDiff(
                    tablet_id=tablet.tablet_id,
                    verdict=verdict,
                    falsifies_assumption=tablet.falsifies_assumption,
                    evidence=list(evidence),
                    elapsed_ms=elapsed_ms,
                    expiry_utc=tablet.expiry_utc,
                    expired=is_expired,
                    firing_count=firing,
                    prevented_count=prevented,
                )
            )
    finally:
        _RUN_FILE_CACHE.reset(token)

    if stats_file is not None:
        _save_stats(stats_file, persisted)

    total_elapsed_ms = (time.perf_counter() - suite_start) * 1000.0
    report = TabletSuiteReport(
        verdict=_aggregate_verdict(diffs),
        total_elapsed_ms=total_elapsed_ms,
        checked=len(diffs),
        confirmed=confirmed,
        falsified=falsified,
        blocked_p0=blocked_p0,
        expired=expired_count,
        diffs=diffs,
    )
    _emit_epistemic_decision_effect(
        organ_id="fractalpus.epistemic.arrival_tablets",
        action="run_arrival_tablets",
        consumer_id="arrival_tablets_gate",
        activation_mechanism="direct_call",
        effective=(report.checked > 0 and report.verdict != "NO_TABLETS_YET"),
        provenance="live_execution",
        before=f"targets={len(norm_targets) if norm_targets is not None else 'hot_paths'}:tablets={len(active_tablets)}",
        after=f"{report.verdict}:checked={report.checked}:confirmed={report.confirmed}:blocked={report.blocked_p0}:falsified={report.falsified}",
        receipt_id=f"arrival:{report.verdict}:{report.checked}",
        ops_dir=(stats_file.parent if stats_file is not None else root / ".ops"),
        detail={
            "verdict": report.verdict,
            "checked": report.checked,
            "confirmed": report.confirmed,
            "falsified": report.falsified,
            "blocked_p0": report.blocked_p0,
            "expired": report.expired,
        },
    )
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.epistemic.arrival_tablets",
        description="Run <5ms C5 Executable Arrival Tablets against target files.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory (default: current directory).",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        default=None,
        help="Optional subset of files to scan (defaults to targeted hot-path files).",
    )
    parser.add_argument(
        "--tablet-ids",
        nargs="*",
        help="Run only the specified tablet IDs (unknown or empty selections fail).",
    )
    parser.add_argument(
        "--stats-path",
        default=None,
        help="Optional JSON file persisting firing_count and prevented_count per tablet.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON report.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 on FALSIFIED verdicts (BLOCKED_P0 always exits 2).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(build_parser().parse_args(argv))


def run_cli(args: argparse.Namespace) -> int:
    report = run_arrival_tablets(
        args.repo_root,
        target_paths=args.files,
        tablet_ids=args.tablet_ids,
        stats_path=args.stats_path,
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"[arrival_tablets] {report.verdict} | checked={report.checked} "
            f"confirmed={report.confirmed} falsified={report.falsified} "
            f"blocked_p0={report.blocked_p0} expired={report.expired} "
            f"elapsed_ms={report.total_elapsed_ms:.3f}"
        )
        for error in report.errors:
            print(f"  - {error}")
        for diff in report.diffs:
            if diff.verdict != "CONFIRMED":
                print(f"  - {diff.tablet_id} ({diff.verdict}): {diff.falsifies_assumption}")
                for line in diff.evidence:
                    print(f"      {line}")

    if report.verdict == "BLOCKED_P0":
        return 2
    if report.verdict == "FALSIFIED" and args.strict:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
