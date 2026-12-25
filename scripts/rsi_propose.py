"""Deterministic post-wave RSI forensics miner and disjoint wave-plan proposer.

Pure Python 3.10+ standard library, zero external dependencies, zero LLM tokens, cross-OS.

CLI usage:
    python -B scripts/rsi_propose.py --ops-dir <dir> [--out-plan <path>] [--out-md <path>]
        [--out-scars <path>] [--min-frequency 1] [--repo <owner/repo>] [--json] [--summary]
    python -B scripts/rsi_propose.py --self-test [--summary]

Exit codes:
    0  Proposal generated (or --self-test passed).
    2  Invalid CLI arguments or missing/unreadable --ops-dir.
"""
from __future__ import annotations

import argparse
import collections
import datetime as _dt
import fnmatch
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

try:
    from _sibling_loader import load_sibling_module, try_load_sibling_module
except ImportError:
    if __package__:
        from ._sibling_loader import load_sibling_module, try_load_sibling_module
    else:
        import importlib.util as _ilu

        _sl_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        _sl_spec = _ilu.spec_from_file_location("_sibling_loader", _sl_path)
        assert _sl_spec is not None and _sl_spec.loader is not None
        _sl_mod = _ilu.module_from_spec(_sl_spec)
        _sl_spec.loader.exec_module(_sl_mod)
        load_sibling_module = _sl_mod.load_sibling_module
        try_load_sibling_module = _sl_mod.try_load_sibling_module

ci_router = load_sibling_module("ci_router")
graveyard_graph = try_load_sibling_module("graveyard_graph")

def _load_immutable_rails() -> Any:
    """Load fractalpus.rsi.immutable_rails via pure-stdlib importlib without sys.path mutation."""
    import importlib
    import importlib.util as _importlib_util

    full_name = "fractalpus.rsi.immutable_rails"
    if full_name in sys.modules:
        existing = sys.modules[full_name]
        if existing is None:
            raise ModuleNotFoundError(f"No module named '{full_name}'")
        return existing

    pkg_dir = Path(__file__).resolve().parents[1] / "fractalpus"
    rsi_dir = pkg_dir / "rsi"
    rails_path = rsi_dir / "immutable_rails.py"
    if rails_path.is_file():
        pkg_dir_str = str(pkg_dir)
        pkg_mod = sys.modules.get("fractalpus")
        if pkg_mod is None:
            init_path = pkg_dir / "__init__.py"
            if init_path.is_file():
                spec = _importlib_util.spec_from_file_location(
                    "fractalpus",
                    init_path,
                    submodule_search_locations=[pkg_dir_str],
                )
                if spec is not None and spec.loader is not None:
                    pkg_mod = _importlib_util.module_from_spec(spec)
                    sys.modules["fractalpus"] = pkg_mod
                    try:
                        spec.loader.exec_module(pkg_mod)
                    except Exception:
                        sys.modules.pop("fractalpus", None)
                        raise
        else:
            pkg_path = getattr(pkg_mod, "__path__", None)
            if pkg_path is not None and pkg_dir_str not in pkg_path:
                if isinstance(pkg_path, list):
                    pkg_path.insert(0, pkg_dir_str)
                else:
                    pkg_mod.__path__ = [pkg_dir_str, *pkg_path]

        rsi_dir_str = str(rsi_dir)
        rsi_mod = sys.modules.get("fractalpus.rsi")
        if rsi_mod is None:
            rsi_init_path = rsi_dir / "__init__.py"
            if rsi_init_path.is_file():
                rsi_spec = _importlib_util.spec_from_file_location(
                    "fractalpus.rsi",
                    rsi_init_path,
                    submodule_search_locations=[rsi_dir_str],
                )
                if rsi_spec is not None and rsi_spec.loader is not None:
                    rsi_mod = _importlib_util.module_from_spec(rsi_spec)
                    sys.modules["fractalpus.rsi"] = rsi_mod
                    try:
                        rsi_spec.loader.exec_module(rsi_mod)
                    except Exception:
                        sys.modules.pop("fractalpus.rsi", None)
                        raise
        else:
            rsi_path = getattr(rsi_mod, "__path__", None)
            if rsi_path is not None and rsi_dir_str not in rsi_path:
                if isinstance(rsi_path, list):
                    rsi_path.insert(0, rsi_dir_str)
                else:
                    rsi_mod.__path__ = [rsi_dir_str, *rsi_path]

        rails_spec = _importlib_util.spec_from_file_location(full_name, rails_path)
        if rails_spec is not None and rails_spec.loader is not None:
            rails_mod = _importlib_util.module_from_spec(rails_spec)
            sys.modules[full_name] = rails_mod
            try:
                rails_spec.loader.exec_module(rails_mod)
            except Exception:
                sys.modules.pop(full_name, None)
                raise
            return rails_mod

    return importlib.import_module(full_name)


IMMUTABLE_RAIL_EXIT_CODE: int = 3
_IMMUTABLE_RAIL_IMPORT_ERROR: Exception | None = None
try:
    _ir_mod = _load_immutable_rails()
    IMMUTABLE_RAIL_EXIT_CODE = _ir_mod.IMMUTABLE_RAIL_EXIT_CODE
    ImmutableRailViolation = _ir_mod.ImmutableRailViolation
    assert_mutation_allowed = _ir_mod.assert_mutation_allowed
except Exception as _imp_exc:  # fail-closed when validation runs
    _IMMUTABLE_RAIL_IMPORT_ERROR = _imp_exc

    class ImmutableRailViolation(PermissionError):  # type: ignore[no-redef]
        """Fallback violation type when immutable_rails import fails."""

    def assert_mutation_allowed(*args: Any, **kwargs: Any) -> None:  # type: ignore[no-redef]
        raise RuntimeError(
            f"immutable_rails module unavailable (fail-closed): {_IMMUTABLE_RAIL_IMPORT_ERROR}"
        )

# Canonical MAST failure taxonomy (FM-1.1 through FM-3.3).
MAST_CODES: dict[str, str] = {
    "FM-1.1": "Disobey Task Specification",
    "FM-1.2": "Disobey Role Specification",
    "FM-1.3": "Step Repetition",
    "FM-1.4": "Loss of Conversation History",
    "FM-1.5": "Unaware of Termination Conditions",
    "FM-2.1": "Conversation Reset",
    "FM-2.2": "Fail to Ask for Clarification",
    "FM-2.3": "Task Derailment",
    "FM-2.4": "Information Withholding",
    "FM-2.5": "Ignored Other Agent's Input",
    "FM-2.6": "Reasoning-Action Mismatch",
    "FM-3.1": "Premature Termination",
    "FM-3.2": "No or Incomplete Verification",
    "FM-3.3": "Incorrect Verification",
    "MAST-TOPO-SERIAL": "Serial Topology Bottleneck",
}

_ANTI_SERIAL_MAST_CODE: str = "MAST-TOPO-SERIAL"
_ANTI_SERIAL_CATEGORY: str = "ANTI_SERIAL_BOTTLENECK"
_BUILT_IN_WAVE_GUARD_IDS: tuple[str, ...] = (
    "guard_no_coordinator_serial_churn",
    "guard_min_fanout_or_sniper",
    "guard_l3_atomic_fanout",
)
_PAPERWORK_SIGNATURES: frozenset[str] = frozenset({
    "gh_issue_not_updated",
    "missing_meta",
    "MISSING_METADATA",
    "done:gh_issue_not_updated",
    "done:missing_required_keys",
})

DETECTOR_CATEGORIES: tuple[str, ...] = (
    "INVALID_DONE",
    "HOOK_FALSE_POSITIVE",
    "STEP_BUDGET_BLOWUP",
    "MISSING_METADATA",
    "STALL_OR_REPEATED_ERROR",
)

REQUIRED_DONE_KEYS: tuple[str, ...] = (
    "slot",
    "status",
    "conversation_id",
    "deliverable_path",
    "completed_utc",
)

_VALID_DONE_STATUSES: frozenset[str] = frozenset({
    "completed",
    "done",
    "succeeded",
    "success",
    "ok",
    "passed",
})

_STALL_OR_ERROR_STATUSES: frozenset[str] = frozenset({
    "blocked",
    "failed",
    "error",
    "timeout",
    "handoff_requested",
    "aborted",
    "cancelled",
    "canceled",
})

MAX_SCAR_LINE_CHARS: int = 800
_SCAR_SAFE_TARGET_CHARS: int = 790

_STEP_LIMIT_L0: int = 160
_STEP_LIMIT_L1: int = 30
_HIGH_TURN_LIMIT: int = 120

_STEPS_REASON_RE = re.compile(r"\bsteps\s*=\s*(\d+)\b", re.IGNORECASE)
_MAST_CODE_RE = re.compile(r"\b(FM-[1-3]\.[1-6])\b", re.IGNORECASE)
_HOOK_BLOCK_RE = re.compile(
    r"(?:false[-_ ]positive|guard[-_ ]block|impulse[-_ ]gate|hook[-_ ]block|policy[-_ ]block"
    r"|blocked\s+by\s+(?:hook|guard)|decision[\"']?\s*[:=]\s*[\"']?(?:block|deny))",
    re.IGNORECASE,
)
_STALL_TEXT_RE = re.compile(
    r"\b(?:stall(?:ed)?|timed?\s*out|deadlock(?:ed)?|hung|unresponsive|idle\s+timeout|max\s+retries)\b",
    re.IGNORECASE,
)
_ERROR_TEXT_RE = re.compile(
    r"(?:\b(?:traceback|exception|error|failed|fatal|non[- ]zero\s+exit)\b[:\s-]*([^\n]{6,100}))",
    re.IGNORECASE,
)
_RESET_TEXT_RE = re.compile(
    r"\b(?:conversation\s+reset|context\s+lost|compaction\s+loss|lost\s+history|forgot\s+prior)\b",
    re.IGNORECASE,
)
_WS_RE = re.compile(r"\s+")
_SLUG_RE = re.compile(r"[^a-z0-9]+")

# Default disjoint repository globs assigned per category/sub-issue domain.
_CATEGORY_META: dict[str, dict[str, Any]] = {
    "INVALID_DONE": {
        "title": "Harden DONE.json schema validation and closeout contracts",
        "priority": "P0",
        "epic_globs": ["scripts/org_bus.py", "schemas/done.schema.json"],
        "sub_glob_pool": [
            "scripts/org_bus.py",
            "schemas/done.schema.json",
            "tests/test_done_schema_rsi.py",
            "docs/contracts/done_closeout.md",
        ],
        "remediation": "Validate required DONE.json keys and gh_issue_updated=true before closeout.",
    },
    "HOOK_FALSE_POSITIVE": {
        "title": "Calibrate guard hooks and eliminate false-positive blocks",
        "priority": "P1",
        "epic_globs": ["hooks/"],
        "sub_glob_pool": [
            "hooks/pcp_recovery_hook.py",
            "hooks/impulse_gate.py",
            "tests/test_hook_false_positives_rsi.py",
            "docs/contracts/hook_guards.md",
        ],
        "remediation": "Add explicit allowlist fixtures and narrow regex scope on guard hooks.",
    },
    "STEP_BUDGET_BLOWUP": {
        "title": "Enforce L0/L1 step budgets and early shift-handoff triggers",
        "priority": "P1",
        "epic_globs": ["pcp/", "config/"],
        "sub_glob_pool": [
            "pcp/base.md",
            "pcp/roles/coordinator.md",
            "config/shift_budgets.json",
            "tests/test_step_budgets_rsi.py",
        ],
        "remediation": "Delegate bookkeeping to chief_of_staff and trigger handoff before budget breach.",
    },
    "MISSING_METADATA": {
        "title": "Backfill and enforce model, role, and conversation metadata",
        "priority": "P1",
        "epic_globs": ["scripts/pcp_engine.py", "scripts/config_loader.py"],
        "sub_glob_pool": [
            "scripts/pcp_engine.py",
            "scripts/config_loader.py",
            "tests/test_metadata_completeness_rsi.py",
            "docs/contracts/telemetry_metadata.md",
        ],
        "remediation": "Require explicit role, level, model, and conversation_id on launch and card write.",
    },
    "STALL_OR_REPEATED_ERROR": {
        "title": "Eliminate repeated error loops, stalls, and handoff deadlocks",
        "priority": "P0",
        "epic_globs": ["scripts/rsi_propose.py", "scripts/rsi_metrics.py"],
        "sub_glob_pool": [
            "scripts/rsi_propose.py",
            "scripts/rsi_metrics.py",
            "tests/test_stall_detection_rsi.py",
            "docs/contracts/error_recovery.md",
        ],
        "remediation": "Fail fast after 2 identical error signatures and escalate with primary receipt.",
    },
    "ANTI_SERIAL_BOTTLENECK": {
        "title": "Eliminate serial coordinator churn and enforce parallel fan-out",
        "priority": "P0",
        "epic_globs": ["scripts/org_vitals.py", "docs/contracts/antiserial_topology.md"],
        "sub_glob_pool": [
            "scripts/org_vitals.py",
            "docs/contracts/antiserial_topology.md",
            "tests/test_antiserial_guards.py",
            "docs/contracts/parallel_fanout.md",
        ],
        "remediation": (
            "Enforce parallel fan-out (width >= 2 or sniper), cap coordinator steps <= 30, "
            "launch sibling lanes within 120s, and require L3 atomic subagent fan-out for >= 3 files."
        ),
    },
}


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slugify(text: str, max_len: int = 32) -> str:
    slug = _SLUG_RE.sub("-", text.lower()).strip("-")
    if not slug:
        slug = "item"
    return slug[:max_len].strip("-") or "item"


def _stable_hash8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:8]


def _short_text(text: str, max_len: int) -> str:
    clean = _WS_RE.sub(" ", str(text or "")).strip()
    if max_len <= 0:
        return ""
    if len(clean) <= max_len:
        return clean
    if max_len <= 3:
        return clean[:max_len]
    return clean[: max_len - 3].rstrip() + "..."


def evaluate_ci_fail_loop_guard(
    error_history: list[dict[str, Any] | str],
    *,
    threshold: int = 2,
) -> dict[str, Any]:
    """2-strike fast-fail loop guard for repeated CI/error signatures (cures ci_failed 17x scar).

    Escalate with the primary receipt (FM-2.4) once the same normalized error signature
    has been seen ``threshold`` (default 2) or more times.
    """
    limit = max(1, int(threshold))
    counts: collections.Counter[str] = collections.Counter()
    primary_receipts: dict[str, str] = {}
    last_sig = ""
    for item in error_history:
        if isinstance(item, dict):
            raw_sig = str(item.get("signature") or item.get("error") or item.get("kind") or "").strip()
            receipt = str(item.get("receipt") or item.get("message") or raw_sig).strip()
        else:
            raw_sig = str(item or "").strip()
            receipt = raw_sig
        if not raw_sig:
            continue
        norm_sig = _slugify(raw_sig, max_len=48)
        counts[norm_sig] += 1
        primary_receipts.setdefault(norm_sig, _short_text(receipt, 240))
        last_sig = norm_sig

    if not last_sig:
        return {
            "action": "allow",
            "fast_fail": False,
            "signature": "",
            "count": 0,
            "threshold": limit,
            "primary_receipt": "",
            "mast_code": "",
            "message": "",
        }

    hit_count = counts[last_sig]
    receipt = primary_receipts[last_sig]
    if hit_count >= limit:
        return {
            "action": "escalate",
            "fast_fail": True,
            "signature": last_sig,
            "count": hit_count,
            "threshold": limit,
            "primary_receipt": receipt,
            "mast_code": "FM-1.3",
            "message": (
                f"[CI FAST-FAIL] Signature '{last_sig}' repeated {hit_count}x (limit={limit}). "
                f"Stop retrying and escalate with primary receipt (FM-2.4): {receipt}"
            ),
        }
    return {
        "action": "retry",
        "fast_fail": False,
        "signature": last_sig,
        "count": hit_count,
        "threshold": limit,
        "primary_receipt": receipt,
        "mast_code": "",
        "message": (
            f"[CI RETRY 1/{limit}] Signature '{last_sig}' seen {hit_count}x. "
            f"Fix root cause before re-running CI. Receipt: {receipt}"
        ),
    }


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.name


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via temp file in destination directory + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".rsi_propose_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        last_exc: Exception | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_name, path)
                return
            except PermissionError as exc:
                last_exc = exc
                time.sleep(0.05 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _norm_level(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return raw.strip().upper()


def _is_registry_or_manifest_name(name: str) -> bool:
    low = name.lower()
    return (
        fnmatch.fnmatchcase(low, "*registry*.json")
        or fnmatch.fnmatchcase(low, "manifest*.json")
    )


def _is_hook_telemetry_name(name: str) -> bool:
    low = name.lower()
    if low.endswith(".json"):
        return "hook" in low or ("telemetry" in low and not low.startswith("manifest_telemetry_"))
    if low.endswith(".jsonl"):
        return "hook" in low or "telemetry" in low
    return False


def _is_graveyard_name(path: Path) -> bool:
    low = path.name.lower()
    return low == "graveyard.jsonl"


def _is_transcript_name(path: Path) -> bool:
    low = path.name.lower()
    if low == "graveyard.jsonl":
        return False
    if _is_hook_telemetry_name(path.name):
        return False
    return low.endswith(".jsonl")


def _safe_load_json(path: Path, ops_dir: Path, malformed: list[str], warnings: list[str]) -> Any | None:
    rel = _rel_posix(path, ops_dir)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        malformed.append(rel)
        warnings.append(f"unreadable_file: {rel} ({exc.__class__.__name__})")
        return None
    if not text.strip():
        malformed.append(rel)
        warnings.append(f"empty_json: {rel}")
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        malformed.append(rel)
        warnings.append(f"malformed_json: {rel} (line {exc.lineno}, col {exc.colno})")
        return None


def _safe_load_jsonl(
    path: Path,
    ops_dir: Path,
    malformed: list[str],
    warnings: list[str],
) -> tuple[list[dict[str, Any]], int]:
    rel = _rel_posix(path, ops_dir)
    rows: list[dict[str, Any]] = []
    bad_lines = 0
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        malformed.append(rel)
        warnings.append(f"unreadable_file: {rel} ({exc.__class__.__name__})")
        return rows, 1
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            bad_lines += 1
            if bad_lines <= 3:
                warnings.append(f"malformed_jsonl_line: {rel}:{line_no}")
            continue
        if isinstance(obj, dict):
            rows.append(obj)
        else:
            bad_lines += 1
    if bad_lines > 0:
        malformed.append(rel)
    return rows, bad_lines


def _extract_mast_codes(obj: Any) -> list[str]:
    """Extract canonical FM-1.1..FM-3.3 codes from an artifact field or text."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(code_raw: str) -> None:
        code = code_raw.upper().strip()
        if code in MAST_CODES and code not in seen:
            seen.add(code)
            found.append(code)

    if isinstance(obj, str):
        for match in _MAST_CODE_RE.finditer(obj):
            _add(match.group(1))
    elif isinstance(obj, list):
        for item in obj:
            for c in _extract_mast_codes(item):
                _add(c)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            for c in _extract_mast_codes(str(k)):
                _add(c)
            if isinstance(v, (str, list)):
                for c in _extract_mast_codes(v):
                    _add(c)
    return found


def _new_event(
    *,
    category: str,
    mast_code: str,
    signature: str,
    title: str,
    receipt: str,
    source_file: str,
    severity: str = "P1",
    wall_sec_wasted: float = 0.0,
) -> dict[str, Any]:
    mc = mast_code if mast_code in MAST_CODES else "FM-1.1"
    wasted = 0.0
    if _is_num(wall_sec_wasted):
        try:
            fval = float(wall_sec_wasted)
            if fval > 0.0:
                wasted = round(fval, 3)
        except (TypeError, ValueError):
            wasted = 0.0
    return {
        "category": category,
        "mast_code": mc,
        "signature": signature,
        "title": _short_text(title, 120),
        "receipt": _short_text(receipt, 220),
        "source_file": source_file,
        "severity": severity if severity in ("P0", "P1", "P2") else "P1",
        "wall_sec_wasted": wasted,
    }


def _safe_float(val: Any) -> float | None:
    if not _is_num(val):
        return None
    try:
        fval = float(val)
    except (TypeError, ValueError):
        return None
    if fval != fval or fval in (float("inf"), float("-inf")):
        return None
    return fval


def _is_sniper_record(entry: dict[str, Any]) -> bool:
    if entry.get("is_sniper") or entry.get("sniper"):
        return True
    for k in ("role", "pcp_role", "composable_role"):
        val = str(entry.get(k) or "").strip().lower()
        if val == "sniper" or "sniper" in val:
            return True
    for k in ("slot", "name", "id"):
        val = str(entry.get(k) or "").strip().lower()
        if "sniper" in val:
            return True
    return False


def _is_coordinator_role_or_slot(entry: dict[str, Any]) -> bool:
    for k in ("role", "pcp_role", "composable_role"):
        val = str(entry.get(k) or "").strip().lower()
        if val in ("cos", "chief_of_staff", "coordinator"):
            return True
        if "coordinator" in val or "chief_of_staff" in val:
            return True
    for k in ("slot", "name"):
        val = str(entry.get(k) or "").strip().lower()
        if "chief_of_staff" in val or "coordinator" in val:
            return True
        tokens = [t for t in _SLUG_RE.split(val) if t]
        if "cos" in tokens:
            return True
    return False


def _extract_record_level(entry: dict[str, Any]) -> str:
    return _norm_level(entry.get("pcp_level") or entry.get("level") or entry.get("role_level"))


def _extract_record_steps(entry: dict[str, Any]) -> int | None:
    for k in ("steps", "step_count"):
        if _is_num(entry.get(k)):
            return int(entry[k])
    return None


def _extract_explicit_child_count(entry: dict[str, Any]) -> int | None:
    for k in ("child_count", "children_count", "l2_count", "l3_count"):
        if _is_num(entry.get(k)):
            return int(entry[k])
    children = entry.get("children")
    if isinstance(children, list):
        return len(children)
    if _is_num(children):
        return int(children)
    return None


def _extract_touched_files_count(entry: dict[str, Any]) -> int:
    explicit_counts: list[int] = []
    for k in ("touched_files_count", "files_count"):
        if _is_num(entry.get(k)):
            explicit_counts.append(int(entry[k]))
    for k in ("touched_files", "files_touched", "files_changed"):
        val = entry.get(k)
        if isinstance(val, list):
            explicit_counts.append(len(val))
    if explicit_counts:
        return max(explicit_counts)
    fallback_counts: list[int] = []
    for k in ("owned_files", "owned_globs"):
        val = entry.get(k)
        if isinstance(val, list):
            fallback_counts.append(len(val))
    return max(fallback_counts) if fallback_counts else 0


def _extract_l3_subagents_count(entry: dict[str, Any]) -> int | None:
    for k in ("l3_subagents_count", "subagents_count", "subagent_count"):
        if _is_num(entry.get(k)):
            return int(entry[k])
    return None


def _extract_launch_ts(entry: dict[str, Any]) -> _dt.datetime | None:
    for k in ("launch_utc", "started_utc", "created_utc"):
        raw = entry.get(k)
        if isinstance(raw, str) and raw.strip():
            dt = _parse_iso_utc(raw)
            if dt is not None:
                return dt
    return None


def _extract_cid(entry: dict[str, Any]) -> str:
    for k in ("conversation_id", "cid", "id"):
        val = str(entry.get(k) or "").strip()
        if val:
            return val
    return ""


def _extract_parent_cid(entry: dict[str, Any]) -> str:
    for k in ("parent_cid", "parent_conversation_id", "parent_id"):
        val = str(entry.get(k) or "").strip()
        if val:
            return val
    return ""


def _extract_wall_sec_wasted_churn(entry: dict[str, Any], steps: int) -> float:
    explicit = _safe_float(entry.get("wall_sec_wasted"))
    if explicit is not None and explicit > 0.0:
        return round(explicit, 3)
    wall_sec = _safe_float(entry.get("wall_sec"))
    if wall_sec is not None and wall_sec > 0.0:
        return round(max(60.0, wall_sec * 0.5), 3)
    return round(max(0.0, float(steps - 30) * 10.0), 3)


def _build_parent_children_graph(
    records: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    by_cid: dict[str, dict[str, Any]] = {}
    children_by_parent: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for rec in records:
        if not isinstance(rec, dict):
            continue
        cid = _extract_cid(rec)
        if cid and cid not in by_cid:
            by_cid[cid] = rec
        pcid = _extract_parent_cid(rec)
        if pcid:
            children_by_parent[pcid].append(rec)
    return by_cid, children_by_parent


def _has_nested_hollow_chain(node: Any) -> bool:
    if not isinstance(node, dict):
        return False
    lvl = _extract_record_level(node)
    children = node.get("children")
    if lvl == "L1" and isinstance(children, list) and len(children) == 1:
        child = children[0]
        if isinstance(child, dict) and _extract_record_level(child) == "L2":
            grandchildren = child.get("children")
            if isinstance(grandchildren, list) and len(grandchildren) == 1:
                grand = grandchildren[0]
                if isinstance(grand, dict) and _extract_record_level(grand) == "L3":
                    return True
    if isinstance(children, list):
        for ch in children:
            if _has_nested_hollow_chain(ch):
                return True
    return False


def _detect_hollow_chains(
    records: list[dict[str, Any]],
    children_by_parent: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    seen_cids: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        explicit_flag = rec.get("hollow_chain") is True or str(rec.get("chain_shape") or "").strip() == "1->1->1"
        nested_hit = _has_nested_hollow_chain(rec)
        graph_hit = False
        cid = _extract_cid(rec)
        lvl = _extract_record_level(rec)
        if cid and lvl == "L1":
            l1_children = children_by_parent.get(cid) or []
            if len(l1_children) == 1:
                c2 = l1_children[0]
                if _extract_record_level(c2) == "L2":
                    cid2 = _extract_cid(c2)
                    l2_children = children_by_parent.get(cid2) or [] if cid2 else []
                    if len(l2_children) == 1 and _extract_record_level(l2_children[0]) == "L3":
                        graph_hit = True
        if explicit_flag or nested_hit or graph_hit:
            dedup = cid or str(rec.get("slot") or rec.get("name") or id(rec))
            if dedup in seen_cids:
                continue
            seen_cids.add(dedup)
            wasted = _safe_float(rec.get("wall_sec_wasted"))
            hits.append({
                "slot": str(rec.get("slot") or rec.get("name") or cid or "unknown"),
                "cid": cid,
                "reason": (
                    "explicit hollow_chain/1->1->1"
                    if explicit_flag
                    else "nested 1->1->1 children tree"
                    if nested_hit
                    else "parent_cid 1->1->1 chain (L1->1 L2->1 L3)"
                ),
                "wall_sec_wasted": round(wasted, 3) if wasted is not None and wasted > 0.0 else 180.0,
            })
    return hits


_ANTISERIAL_SOURCE_PRIORITY: dict[str, int] = {
    "done": 4,
    "pcp_card": 3,
    "manifest_telemetry": 2,
    "manifest_shift": 2,
    "registry_entry": 1,
}


def _merge_antiserial_entry(
    base: dict[str, Any],
    overlay: dict[str, Any],
    base_prio: int,
    overlay_prio: int,
) -> dict[str, Any]:
    """Merge two telemetry dicts for the same (wave, cid), preferring higher-priority source."""
    if overlay_prio < base_prio:
        low, high = overlay, base
    else:
        low, high = base, overlay
    merged: dict[str, Any] = dict(low)
    for k, v in high.items():
        if v is None or v == "":
            if k not in merged:
                merged[k] = v
            continue
        merged[k] = v
    # Avoid stale lower-priority touch fields shadowing an explicit higher-priority report.
    explicit_touch_keys = (
        "touched_files",
        "files_touched",
        "files_changed",
        "touched_files_count",
        "files_count",
    )
    if any(k in high and high[k] is not None for k in explicit_touch_keys):
        for tk in explicit_touch_keys:
            if tk not in high or high[tk] is None:
                merged.pop(tk, None)
    # Take the maximum observed numeric step count across merged records.
    low_steps = _extract_record_steps(low)
    high_steps = _extract_record_steps(high)
    if low_steps is not None and high_steps is not None:
        max_steps = max(low_steps, high_steps)
        merged["steps"] = max_steps
        if "step_count" in merged:
            merged["step_count"] = max_steps
    # Keep the earliest valid launch timestamp so a single CID never inflates spread.
    ts_keys = ("launch_utc", "started_utc", "created_utc")
    low_ts = _extract_launch_ts(low)
    high_ts = _extract_launch_ts(high)
    if low_ts is not None and high_ts is not None:
        earliest_src = low if low_ts <= high_ts else high
        for tk in ts_keys:
            raw_ts = earliest_src.get(tk)
            if isinstance(raw_ts, str) and raw_ts.strip():
                merged["launch_utc"] = raw_ts
                break
    return merged


def _deduplicate_antiserial_records(
    record_tuples: list[tuple[dict[str, Any], str, str, str]],
) -> list[tuple[dict[str, Any], str, str, str]]:
    """Merge/deduplicate records sharing the same (wave/group, cid)."""
    out: list[tuple[dict[str, Any], str, str, str]] = []
    idx_by_key: dict[tuple[str, str], int] = {}
    for entry, rel, grp, source_kind in record_tuples:
        if not isinstance(entry, dict):
            continue
        cid = _extract_cid(entry)
        if not cid:
            out.append((entry, rel, grp, source_kind))
            continue
        key = (grp, cid)
        existing_idx = idx_by_key.get(key)
        if existing_idx is None:
            idx_by_key[key] = len(out)
            out.append((entry, rel, grp, source_kind))
            continue
        prev_entry, prev_rel, prev_grp, prev_kind = out[existing_idx]
        prev_prio = _ANTISERIAL_SOURCE_PRIORITY.get(prev_kind, 0)
        cur_prio = _ANTISERIAL_SOURCE_PRIORITY.get(source_kind, 0)
        merged_entry = _merge_antiserial_entry(prev_entry, entry, prev_prio, cur_prio)
        if cur_prio >= prev_prio:
            chosen_rel, chosen_kind = rel, source_kind
        else:
            chosen_rel, chosen_kind = prev_rel, prev_kind
        out[existing_idx] = (merged_entry, chosen_rel, prev_grp, chosen_kind)
    return out


def _check_antiserial_pathologies(
    record_tuples: list[tuple[dict[str, Any], str, str, str]],
    container_tuples: list[tuple[dict[str, Any], str, str]],
    events: list[dict[str, Any]],
) -> None:
    """Harvest MAST-TOPO-SERIAL pathologies across an ops directory."""
    if not record_tuples and not container_tuples:
        return

    record_tuples = _deduplicate_antiserial_records(record_tuples)
    all_records = [r for r, _rel, _grp, _kind in record_tuples]
    _by_cid, children_by_parent = _build_parent_children_graph(all_records)

    # 1. serial_coordinator_churn
    for entry, rel, _grp, source_kind in record_tuples:
        level = _extract_record_level(entry)
        if level not in ("L0", "L1", "L2"):
            continue
        if _is_sniper_record(entry):
            continue
        steps = _extract_record_steps(entry)
        if steps is None or steps <= 30:
            continue
        explicit_children = _extract_explicit_child_count(entry)
        cid = _extract_cid(entry)
        inferred_children = len(children_by_parent[cid]) if cid and cid in children_by_parent else None
        is_coord = _is_coordinator_role_or_slot(entry) if source_kind != "manifest_shift" else False
        if explicit_children is not None:
            child_count = explicit_children
            eligible = True
        elif inferred_children is not None:
            child_count = inferred_children
            eligible = True
        elif is_coord:
            child_count = 0
            eligible = True
        else:
            eligible = False
            child_count = 0
        if eligible and child_count <= 1:
            wasted = _extract_wall_sec_wasted_churn(entry, steps)
            slot = str(entry.get("slot") or entry.get("name") or cid or "unknown")
            events.append(
                _new_event(
                    category=_ANTI_SERIAL_CATEGORY,
                    mast_code=_ANTI_SERIAL_MAST_CODE,
                    signature=f"serial_coordinator_churn:{level}",
                    title=f"Serial coordinator churn at {level} ({slot}: {steps} steps, {child_count} child)",
                    receipt=f"{rel} slot={slot} level={level} steps={steps} child_count={child_count}",
                    source_file=rel,
                    severity="P0",
                    wall_sec_wasted=wasted,
                )
            )

    # 2. hollow_single_child_chain
    hollow_emitted_sources: set[str] = set()
    for data, rel, _grp in container_tuples:
        if data.get("hollow_chain") is True or str(data.get("chain_shape") or "").strip() == "1->1->1":
            wasted = _safe_float(data.get("wall_sec_wasted"))
            events.append(
                _new_event(
                    category=_ANTI_SERIAL_CATEGORY,
                    mast_code=_ANTI_SERIAL_MAST_CODE,
                    signature="hollow_single_child_chain",
                    title="Hollow width-1 multi-tier chain (L1->1 L2->1 L3)",
                    receipt=f"{rel} hollow_chain/1->1->1",
                    source_file=rel,
                    severity="P0",
                    wall_sec_wasted=wasted if wasted is not None and wasted > 0.0 else 180.0,
                )
            )
            hollow_emitted_sources.add(rel)

    record_src_by_id: dict[int, str] = {id(r): rel for r, rel, _grp, _kind in record_tuples}
    for rec in all_records:
        rec_rel = record_src_by_id.get(id(rec), "ops")
        if rec_rel in hollow_emitted_sources:
            continue
        explicit_flag = rec.get("hollow_chain") is True or str(rec.get("chain_shape") or "").strip() == "1->1->1"
        nested_hit = _has_nested_hollow_chain(rec)
        graph_hit = False
        cid = _extract_cid(rec)
        if cid and _extract_record_level(rec) == "L1":
            l1_children = children_by_parent.get(cid) or []
            if len(l1_children) == 1 and _extract_record_level(l1_children[0]) == "L2":
                cid2 = _extract_cid(l1_children[0])
                l2_children = children_by_parent.get(cid2) or [] if cid2 else []
                if len(l2_children) == 1 and _extract_record_level(l2_children[0]) == "L3":
                    graph_hit = True
        if explicit_flag or nested_hit or graph_hit:
            wasted = _safe_float(rec.get("wall_sec_wasted"))
            slot = str(rec.get("slot") or rec.get("name") or cid or "unknown")
            events.append(
                _new_event(
                    category=_ANTI_SERIAL_CATEGORY,
                    mast_code=_ANTI_SERIAL_MAST_CODE,
                    signature="hollow_single_child_chain",
                    title=f"Hollow width-1 multi-tier chain starting at {slot}",
                    receipt=f"{rec_rel} slot={slot} shape=1->1->1",
                    source_file=rec_rel,
                    severity="P0",
                    wall_sec_wasted=wasted if wasted is not None and wasted > 0.0 else 180.0,
                )
            )
            hollow_emitted_sources.add(rec_rel)

    # 3. sequential_launch_stagger
    stagger_emitted_groups: set[str] = set()
    for data, rel, grp in container_tuples:
        for key in ("launch_spread_sec", "launch_stagger_sec"):
            val = _safe_float(data.get(key))
            if val is not None and val > 120.0:
                if grp not in stagger_emitted_groups:
                    stagger_emitted_groups.add(grp)
                    events.append(
                        _new_event(
                            category=_ANTI_SERIAL_CATEGORY,
                            mast_code=_ANTI_SERIAL_MAST_CODE,
                            signature="sequential_launch_stagger",
                            title=f"Sequential launch stagger ({round(val, 1)}s > 120s)",
                            receipt=f"{rel} {key}={round(val, 3)}",
                            source_file=rel,
                            severity="P0",
                            wall_sec_wasted=round(val, 3),
                        )
                    )
                break

    ts_by_group: dict[str, list[tuple[_dt.datetime, str]]] = collections.defaultdict(list)
    for entry, rel, grp, _kind in record_tuples:
        if _is_sniper_record(entry):
            continue
        for key in ("launch_spread_sec", "launch_stagger_sec"):
            val = _safe_float(entry.get(key))
            if val is not None and val > 120.0 and grp not in stagger_emitted_groups:
                stagger_emitted_groups.add(grp)
                events.append(
                    _new_event(
                        category=_ANTI_SERIAL_CATEGORY,
                        mast_code=_ANTI_SERIAL_MAST_CODE,
                        signature="sequential_launch_stagger",
                        title=f"Sequential launch stagger ({round(val, 1)}s > 120s)",
                        receipt=f"{rel} {key}={round(val, 3)}",
                        source_file=rel,
                        severity="P0",
                        wall_sec_wasted=round(val, 3),
                    )
                )
        ts = _extract_launch_ts(entry)
        if ts is not None:
            ts_by_group[grp].append((ts, rel))

    for grp, pairs in sorted(ts_by_group.items()):
        if grp in stagger_emitted_groups or len(pairs) < 2:
            continue
        times = [t for t, _ in pairs]
        spread = (max(times) - min(times)).total_seconds()
        if spread > 120.0:
            stagger_emitted_groups.add(grp)
            first_rel = pairs[0][1]
            events.append(
                _new_event(
                    category=_ANTI_SERIAL_CATEGORY,
                    mast_code=_ANTI_SERIAL_MAST_CODE,
                    signature="sequential_launch_stagger",
                    title=f"Sequential launch stagger across {len(pairs)} lanes ({round(spread, 1)}s > 120s)",
                    receipt=f"{first_rel} lanes={len(pairs)} launch_spread_sec={round(spread, 3)}",
                    source_file=first_rel,
                    severity="P0",
                    wall_sec_wasted=round(spread, 3),
                )
            )

    # 4. l3_zero_subagent_fanout
    for entry, rel, _grp, source_kind in record_tuples:
        if _extract_record_level(entry) != "L3":
            continue
        if _is_sniper_record(entry):
            continue
        sub_cnt = _extract_l3_subagents_count(entry)
        if sub_cnt != 0:
            continue
        status_raw = str(entry.get("status") or "").strip().lower()
        if status_raw and status_raw not in _VALID_DONE_STATUSES:
            continue
        if not status_raw and source_kind not in ("pcp_card", "manifest_telemetry", "manifest_shift", "registry_entry", "done"):
            continue
        touched = _extract_touched_files_count(entry)
        if touched < 3:
            continue
        explicit_wasted = _safe_float(entry.get("wall_sec_wasted"))
        wasted = round(explicit_wasted, 3) if explicit_wasted is not None and explicit_wasted > 0.0 else round(float(touched) * 45.0, 3)
        slot = str(entry.get("slot") or entry.get("name") or _extract_cid(entry) or "unknown")
        events.append(
            _new_event(
                category=_ANTI_SERIAL_CATEGORY,
                mast_code=_ANTI_SERIAL_MAST_CODE,
                signature="l3_zero_subagent_fanout",
                title=f"L3 zero subagent fan-out ({slot}: {touched} files, 0 subagents)",
                receipt=f"{rel} slot={slot} touched_files_count={touched} l3_subagents_count=0",
                source_file=rel,
                severity="P0",
                wall_sec_wasted=wasted,
            )
        )


def _finding_rank_key(finding: dict[str, Any]) -> tuple[int, float, int, str]:
    """Throughput-first priority ranking: MAST-TOPO-SERIAL strictly precedes paperwork lints."""
    mc = str(finding.get("mast_code") or "").strip().upper()
    cat = str(finding.get("category") or "").strip().upper()
    sig = str(finding.get("signature") or "").strip()
    sev = str(finding.get("severity") or "P1").strip().upper()
    try:
        wall = float(finding.get("wall_sec_wasted") or 0.0)
    except (TypeError, ValueError):
        wall = 0.0
    try:
        freq = int(finding.get("frequency") or 1)
    except (TypeError, ValueError):
        freq = 1

    sig_low = sig.lower()
    is_antiserial = mc == _ANTI_SERIAL_MAST_CODE or cat == _ANTI_SERIAL_CATEGORY
    is_paperwork = (
        sig in _PAPERWORK_SIGNATURES
        or sig_low in _PAPERWORK_SIGNATURES
        or cat == "MISSING_METADATA"
        or sig_low.startswith("missing_meta:")
        or sig_low.startswith("done:missing_required_keys")
        or sig_low == "done:gh_issue_not_updated"
    )
    if is_antiserial:
        tier = 0
    elif is_paperwork:
        tier = 4
    elif sev == "P0":
        tier = 1
    elif sev == "P1":
        tier = 2
    else:
        tier = 3
    return (tier, -wall, -freq, sig)


def _check_missing_metadata(
    data: dict[str, Any],
    rel: str,
    kind: str,
    events: list[dict[str, Any]],
) -> None:
    missing: list[str] = []
    cid = str(data.get("conversation_id") or "").strip()
    if not cid:
        missing.append("conversation_id")
    if kind in ("registry_entry", "pcp_card"):
        model = str(data.get("effective_model_arg") or data.get("model") or data.get("requested_model") or "").strip()
        if not model:
            missing.append("model")
        role = str(data.get("pcp_role") or data.get("role") or data.get("composable_role") or "").strip()
        if not role:
            missing.append("role")
        level = str(data.get("pcp_level") or data.get("level") or "").strip()
        if not level:
            missing.append("level")
    if missing:
        for field in missing:
            events.append(
                _new_event(
                    category="MISSING_METADATA",
                    mast_code="FM-2.4",
                    signature=f"missing_meta:{kind}:{field}",
                    title=f"Missing '{field}' metadata in {kind}",
                    receipt=f"{rel} missing {field}",
                    source_file=rel,
                    severity="P1",
                )
            )


def _check_step_blowup(
    data: dict[str, Any],
    rel: str,
    events: list[dict[str, Any]],
) -> None:
    level = _norm_level(data.get("pcp_level") or data.get("level") or data.get("role_level"))
    steps_val: int | None = None
    if _is_num(data.get("steps")):
        steps_val = int(data["steps"])
    turns_val: int | None = None
    if _is_num(data.get("turns")):
        turns_val = int(data["turns"])
    elif _is_num(data.get("turn_count")):
        turns_val = int(data["turn_count"])

    reasons = data.get("trigger_reasons")
    if isinstance(reasons, list):
        for r in reasons:
            r_text = str(r)
            m = _STEPS_REASON_RE.search(r_text)
            if m:
                parsed = int(m.group(1))
                if steps_val is None or parsed > steps_val:
                    steps_val = parsed
            if "step" in r_text.lower() or "budget" in r_text.lower() or "blowup" in r_text.lower():
                events.append(
                    _new_event(
                        category="STEP_BUDGET_BLOWUP",
                        mast_code="FM-1.3",
                        signature=f"step_trigger:{level or 'UNKNOWN'}",
                        title=f"Shift handoff triggered by step budget at {level or 'UNKNOWN'}",
                        receipt=f"{rel}: {_short_text(r_text, 120)}",
                        source_file=rel,
                        severity="P1",
                    )
                )

    if steps_val is not None:
        if level == "L0" and steps_val > _STEP_LIMIT_L0:
            events.append(
                _new_event(
                    category="STEP_BUDGET_BLOWUP",
                    mast_code="FM-1.3",
                    signature="step_blowup:L0",
                    title=f"L0 step budget exceeded (>{_STEP_LIMIT_L0} steps)",
                    receipt=f"{rel} steps={steps_val} > {_STEP_LIMIT_L0}",
                    source_file=rel,
                    severity="P1",
                )
            )
        elif level == "L1" and steps_val > _STEP_LIMIT_L1:
            events.append(
                _new_event(
                    category="STEP_BUDGET_BLOWUP",
                    mast_code="FM-1.3",
                    signature="step_blowup:L1",
                    title=f"L1 step budget exceeded (>{_STEP_LIMIT_L1} steps)",
                    receipt=f"{rel} steps={steps_val} > {_STEP_LIMIT_L1}",
                    source_file=rel,
                    severity="P1",
                )
            )
        elif not level and steps_val > _STEP_LIMIT_L0:
            events.append(
                _new_event(
                    category="STEP_BUDGET_BLOWUP",
                    mast_code="FM-1.3",
                    signature="step_blowup:UNKNOWN_HIGH",
                    title=f"High step count exceeded (>{_STEP_LIMIT_L0} steps)",
                    receipt=f"{rel} steps={steps_val} > {_STEP_LIMIT_L0}",
                    source_file=rel,
                    severity="P1",
                )
            )

    if turns_val is not None and turns_val > _HIGH_TURN_LIMIT:
        events.append(
            _new_event(
                category="STEP_BUDGET_BLOWUP",
                mast_code="FM-1.3",
                signature=f"turn_blowup:{level or 'UNKNOWN'}",
                title=f"High turn count exceeded (>{_HIGH_TURN_LIMIT} turns)",
                receipt=f"{rel} turns={turns_val} > {_HIGH_TURN_LIMIT}",
                source_file=rel,
                severity="P1",
            )
        )


def _scan_text_signals(
    text: str,
    rel: str,
    events: list[dict[str, Any]],
    error_counts: collections.Counter[str],
    error_receipts: dict[str, str],
) -> None:
    if not text:
        return
    if _HOOK_BLOCK_RE.search(text):
        events.append(
            _new_event(
                category="HOOK_FALSE_POSITIVE",
                mast_code="FM-1.2",
                signature="hook_block:guard_or_false_positive",
                title="Hook guard block or false-positive reported",
                receipt=f"{rel}: {_short_text(text, 120)}",
                source_file=rel,
                severity="P1",
            )
        )
    if _STALL_TEXT_RE.search(text):
        events.append(
            _new_event(
                category="STALL_OR_REPEATED_ERROR",
                mast_code="FM-3.1",
                signature="stall:timeout_or_idle",
                title="Stall, idle timeout, or unresponsive run detected",
                receipt=f"{rel}: {_short_text(text, 120)}",
                source_file=rel,
                severity="P1",
            )
        )
    if _RESET_TEXT_RE.search(text):
        events.append(
            _new_event(
                category="STALL_OR_REPEATED_ERROR",
                mast_code="FM-2.1",
                signature="conversation_reset:history_loss",
                title="Conversation reset or context history loss detected",
                receipt=f"{rel}: {_short_text(text, 120)}",
                source_file=rel,
                severity="P1",
            )
        )
    err_match = _ERROR_TEXT_RE.search(text)
    if err_match:
        sig_raw = _slugify(err_match.group(1), max_len=40)
        sig = f"err:{sig_raw}"
        error_counts[sig] += 1
        error_receipts.setdefault(sig, f"{rel}: {_short_text(err_match.group(0), 120)}")


def mine_ops_dir(ops_dir: Path | str) -> dict[str, Any]:
    """Recursively mine an ops directory with zero LLM tokens and graceful malformed handling."""
    root = Path(ops_dir).resolve()
    warnings: list[str] = []
    malformed_files: list[str] = []
    events: list[dict[str, Any]] = []
    existing_scars: list[dict[str, Any]] = []
    error_counts: collections.Counter[str] = collections.Counter()
    error_receipts: dict[str, str] = {}
    antiserial_records: list[tuple[dict[str, Any], str, str, str]] = []
    antiserial_containers: list[tuple[dict[str, Any], str, str]] = []

    artifact_stats: dict[str, Any] = {
        "done_files": 0,
        "pcp_cards": 0,
        "transcript_files": 0,
        "graveyard_files": 0,
        "graveyard_entries": 0,
        "manifest_telemetry_files": 0,
        "registry_or_manifest_files": 0,
        "shift_handoff_files": 0,
        "hook_telemetry_files": 0,
        "malformed_files": 0,
        "malformed_paths": [],
    }

    all_json: list[Path] = []
    all_jsonl: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in {".git", "__pycache__", "node_modules"})
        base = Path(dirpath)
        for name in sorted(filenames):
            low = name.lower()
            p = base / name
            if low.endswith(".json"):
                all_json.append(p)
            elif low.endswith(".jsonl"):
                all_jsonl.append(p)

    # 1. Process JSON files.
    for path in all_json:
        name = path.name
        low = name.lower()
        rel = _rel_posix(path, root)

        if low == "done.json":
            artifact_stats["done_files"] += 1
            data = _safe_load_json(path, root, malformed_files, warnings)
            if not isinstance(data, dict):
                events.append(
                    _new_event(
                        category="INVALID_DONE",
                        mast_code="FM-3.2",
                        signature="done:malformed_json",
                        title="Malformed or non-object DONE.json",
                        receipt=f"{rel} failed JSON parse",
                        source_file=rel,
                        severity="P0",
                    )
                )
                continue

            missing_keys = [k for k in REQUIRED_DONE_KEYS if not str(data.get(k) or "").strip()]
            if missing_keys:
                events.append(
                    _new_event(
                        category="INVALID_DONE",
                        mast_code="FM-1.1",
                        signature="done:missing_required_keys:" + ",".join(sorted(missing_keys)),
                        title=f"DONE.json missing required keys: {', '.join(missing_keys)}",
                        receipt=f"{rel} missing={','.join(missing_keys)}",
                        source_file=rel,
                        severity="P0",
                    )
                )

            status_raw = str(data.get("status") or "").strip().lower()
            if status_raw in _STALL_OR_ERROR_STATUSES:
                events.append(
                    _new_event(
                        category="STALL_OR_REPEATED_ERROR",
                        mast_code="FM-3.1",
                        signature=f"done_status:{status_raw}",
                        title=f"Run ended with non-complete status '{status_raw}'",
                        receipt=f"{rel} status={status_raw}",
                        source_file=rel,
                        severity="P0" if status_raw in ("failed", "error") else "P1",
                    )
                )
            elif status_raw and status_raw not in _VALID_DONE_STATUSES:
                events.append(
                    _new_event(
                        category="INVALID_DONE",
                        mast_code="FM-1.5",
                        signature=f"done:invalid_status:{_slugify(status_raw, 20)}",
                        title=f"DONE.json has unrecognized status '{status_raw}'",
                        receipt=f"{rel} status={status_raw}",
                        source_file=rel,
                        severity="P1",
                    )
                )

            if data.get("gh_issue_updated") is False:
                events.append(
                    _new_event(
                        category="INVALID_DONE",
                        mast_code="FM-1.1",
                        signature="done:gh_issue_not_updated",
                        title="DONE.json reports gh_issue_updated=false",
                        receipt=f"{rel} gh_issue_updated=false",
                        source_file=rel,
                        severity="P1",
                    )
                )

            for field in ("validation_warnings", "validation_errors", "warnings", "errors"):
                vals = data.get(field)
                if isinstance(vals, list) and vals:
                    for item in vals[:5]:
                        txt = str(item)
                        if "done" in txt.lower() or "schema" in txt.lower() or "invalid" in txt.lower():
                            events.append(
                                _new_event(
                                    category="INVALID_DONE",
                                    mast_code="FM-3.3",
                                    signature=f"done:validation_issue:{_slugify(field, 20)}",
                                    title="DONE.json validation warning/error recorded",
                                    receipt=f"{rel} {field}: {_short_text(txt, 100)}",
                                    source_file=rel,
                                    severity="P1",
                                )
                            )
                        _scan_text_signals(txt, rel, events, error_counts, error_receipts)

            for t_key in ("open_tensions", "unresolved_tensions"):
                t_vals = data.get(t_key)
                if isinstance(t_vals, list):
                    for t_item in t_vals:
                        _scan_text_signals(str(t_item), rel, events, error_counts, error_receipts)

            for mc in _extract_mast_codes(
                {k: data.get(k) for k in ("mast_failure_buckets", "mast_tags", "failure_buckets", "mast_tag")}
            ):
                events.append(
                    _new_event(
                        category="STALL_OR_REPEATED_ERROR",
                        mast_code=mc,
                        signature=f"explicit_mast:{mc}",
                        title=f"Explicit MAST failure tag {mc} ({MAST_CODES[mc]})",
                        receipt=f"{rel} tagged {mc}",
                        source_file=rel,
                        severity="P1",
                    )
                )

            _check_step_blowup(data, rel, events)
            _check_missing_metadata(data, rel, "done", events)
            grp_done = str(data.get("wave") or data.get("wave_id") or "").strip() or Path(rel).parent.as_posix()
            antiserial_records.append((data, rel, grp_done, "done"))

        elif low == "pcp_card.json":
            artifact_stats["pcp_cards"] += 1
            data = _safe_load_json(path, root, malformed_files, warnings)
            if not isinstance(data, dict):
                continue
            _check_missing_metadata(data, rel, "pcp_card", events)
            _check_step_blowup(data, rel, events)
            grp_card = str(data.get("wave") or data.get("wave_id") or "").strip() or Path(rel).parent.as_posix()
            antiserial_records.append((data, rel, grp_card, "pcp_card"))

        elif low == "shift_handoff.json":
            artifact_stats["shift_handoff_files"] += 1
            data = _safe_load_json(path, root, malformed_files, warnings)
            if not isinstance(data, dict):
                continue
            _check_step_blowup(data, rel, events)
            for t_key in ("unresolved_tensions", "trigger_reasons"):
                vals = data.get(t_key)
                if isinstance(vals, list):
                    for item in vals:
                        _scan_text_signals(str(item), rel, events, error_counts, error_receipts)

        elif low.startswith("manifest_telemetry_") and low.endswith(".json"):
            artifact_stats["manifest_telemetry_files"] += 1
            data = _safe_load_json(path, root, malformed_files, warnings)
            if not isinstance(data, dict):
                continue
            grp_mt = str(data.get("wave") or data.get("wave_id") or rel)
            antiserial_containers.append((data, rel, grp_mt))
            convs = data.get("conversations")
            if isinstance(convs, list):
                for entry in convs:
                    if isinstance(entry, dict):
                        _check_step_blowup(entry, rel, events)
                        antiserial_records.append((entry, rel, grp_mt, "manifest_telemetry"))
                        if entry.get("ci_failed") is True:
                            error_counts["ci_failed"] += 1
                            error_receipts.setdefault("ci_failed", f"{rel} ci_failed=true")
            else:
                _check_step_blowup(data, rel, events)
                found_list = False
                for list_key, src_kind in (("entries", "manifest_telemetry"), ("lanes", "manifest_telemetry"), ("shifts", "manifest_shift")):
                    lst = data.get(list_key)
                    if isinstance(lst, list):
                        found_list = True
                        for entry in lst:
                            if isinstance(entry, dict):
                                antiserial_records.append((entry, rel, grp_mt, src_kind))
                if not found_list:
                    antiserial_records.append((data, rel, grp_mt, "manifest_telemetry"))

        elif _is_registry_or_manifest_name(name):
            artifact_stats["registry_or_manifest_files"] += 1
            data = _safe_load_json(path, root, malformed_files, warnings)
            if not isinstance(data, dict):
                continue
            grp_reg = str(data.get("wave") or data.get("wave_id") or rel)
            antiserial_containers.append((data, rel, grp_reg))
            convs = data.get("conversations")
            if isinstance(convs, list):
                for entry in convs:
                    if isinstance(entry, dict):
                        _check_missing_metadata(entry, rel, "registry_entry", events)
                        _check_step_blowup(entry, rel, events)
                        antiserial_records.append((entry, rel, grp_reg, "registry_entry"))
            else:
                for list_key in ("entries", "lanes", "shifts", "records"):
                    lst = data.get(list_key)
                    if isinstance(lst, list):
                        for entry in lst:
                            if isinstance(entry, dict):
                                antiserial_records.append((entry, rel, grp_reg, "registry_entry"))

        elif _is_hook_telemetry_name(name):
            artifact_stats["hook_telemetry_files"] += 1
            data = _safe_load_json(path, root, malformed_files, warnings)
            items: list[dict[str, Any]] = []
            if isinstance(data, dict):
                if isinstance(data.get("events"), list):
                    items = [x for x in data["events"] if isinstance(x, dict)]
                else:
                    items = [data]
            elif isinstance(data, list):
                items = [x for x in data if isinstance(x, dict)]
            for item in items:
                dec = str(item.get("decision") or item.get("action") or item.get("outcome") or "").lower()
                is_fp = bool(item.get("false_positive")) or dec in {"block", "deny", "blocked", "denied"}
                if is_fp:
                    hook_name = _slugify(str(item.get("hook") or item.get("guard") or "guard"), 24)
                    events.append(
                        _new_event(
                            category="HOOK_FALSE_POSITIVE",
                            mast_code="FM-1.2",
                            signature=f"hook_block:{hook_name}",
                            title=f"Hook '{hook_name}' blocked or flagged false positive",
                            receipt=f"{rel} decision={dec or 'flagged'} hook={hook_name}",
                            source_file=rel,
                            severity="P1",
                        )
                    )
                _scan_text_signals(json.dumps(item, ensure_ascii=False), rel, events, error_counts, error_receipts)

    # 2. Process JSONL files.
    for path in all_jsonl:
        rel = _rel_posix(path, root)
        if _is_graveyard_name(path):
            artifact_stats["graveyard_files"] += 1
            if graveyard_graph is not None and hasattr(graveyard_graph, "_materialize_graveyard_scars"):
                try:
                    rows = graveyard_graph._materialize_graveyard_scars(path)
                except Exception:
                    rows, _ = _safe_load_jsonl(path, root, malformed_files, warnings)
            else:
                rows, _ = _safe_load_jsonl(path, root, malformed_files, warnings)
            artifact_stats["graveyard_entries"] += len(rows)
            for row in rows:
                existing_scars.append(row)
                for mc in _extract_mast_codes(row.get("mast_code") or row.get("mast_tags") or ""):
                    events.append(
                        _new_event(
                            category="STALL_OR_REPEATED_ERROR",
                            mast_code=mc,
                            signature=f"graveyard_recurrence:{mc}",
                            title=f"Graveyard scar pattern {mc} ({MAST_CODES[mc]})",
                            receipt=f"{rel}: {_short_text(str(row.get('symptom_pattern') or row.get('title') or row.get('summary') or row.get('scar_id') or row.get('id') or ''), 100)}",
                            source_file=rel,
                            severity="P1",
                        )
                    )
        elif _is_hook_telemetry_name(path.name):
            artifact_stats["hook_telemetry_files"] += 1
            rows, _ = _safe_load_jsonl(path, root, malformed_files, warnings)
            for row in rows:
                dec = str(row.get("decision") or row.get("action") or row.get("outcome") or "").lower()
                if bool(row.get("false_positive")) or dec in {"block", "deny", "blocked", "denied"}:
                    hook_name = _slugify(str(row.get("hook") or row.get("guard") or "guard"), 24)
                    events.append(
                        _new_event(
                            category="HOOK_FALSE_POSITIVE",
                            mast_code="FM-1.2",
                            signature=f"hook_block:{hook_name}",
                            title=f"Hook '{hook_name}' blocked or flagged false positive",
                            receipt=f"{rel} decision={dec or 'flagged'} hook={hook_name}",
                            source_file=rel,
                            severity="P1",
                        )
                    )
                _scan_text_signals(json.dumps(row, ensure_ascii=False), rel, events, error_counts, error_receipts)
        elif _is_transcript_name(path):
            artifact_stats["transcript_files"] += 1
            rows, _ = _safe_load_jsonl(path, root, malformed_files, warnings)
            turn_count = len(rows)
            if turn_count > _HIGH_TURN_LIMIT:
                events.append(
                    _new_event(
                        category="STEP_BUDGET_BLOWUP",
                        mast_code="FM-1.3",
                        signature="turn_blowup:transcript",
                        title=f"Transcript exceeded high turn threshold (>{_HIGH_TURN_LIMIT})",
                        receipt=f"{rel} lines={turn_count}",
                        source_file=rel,
                        severity="P1",
                    )
                )
            for row in rows:
                row_text = " ".join(
                    str(row.get(k) or "")
                    for k in ("content", "message", "text", "error", "status", "event", "reason")
                )
                _scan_text_signals(row_text, rel, events, error_counts, error_receipts)
                for mc in _extract_mast_codes(row.get("mast_code") or row.get("mast_tags") or ""):
                    events.append(
                        _new_event(
                            category="STALL_OR_REPEATED_ERROR",
                            mast_code=mc,
                            signature=f"transcript_mast:{mc}",
                            title=f"Transcript MAST tag {mc} ({MAST_CODES[mc]})",
                            receipt=f"{rel} tagged {mc}",
                            source_file=rel,
                            severity="P1",
                        )
                    )

    # Harvest MAST-TOPO-SERIAL anti-serial pathologies across collected records & containers.
    _check_antiserial_pathologies(antiserial_records, antiserial_containers, events)

    # Promote repeated identical error signatures (>= 2 occurrences) to explicit events.
    for sig, cnt in sorted(error_counts.items()):
        if cnt >= 2:
            for _ in range(cnt):
                events.append(
                    _new_event(
                        category="STALL_OR_REPEATED_ERROR",
                        mast_code="FM-1.3",
                        signature=f"repeated_error:{sig}",
                        title=f"Repeated error signature '{sig}' ({cnt} occurrences)",
                        receipt=error_receipts.get(sig, sig),
                        source_file=error_receipts.get(sig, "").split(":")[0] or "ops",
                        severity="P0",
                    )
                )

    malformed_unique = sorted(set(malformed_files))
    artifact_stats["malformed_files"] = len(malformed_unique)
    artifact_stats["malformed_paths"] = malformed_unique[:25]

    return {
        "ops_dir": str(root),
        "artifact_stats": artifact_stats,
        "events": events,
        "existing_scars": existing_scars,
        "warnings": warnings,
    }


def classify_findings(mined: dict[str, Any], *, min_frequency: int = 1) -> dict[str, Any]:
    """Group raw mined events by signature, compute MAST/category breakdowns, and filter."""
    min_freq = max(1, int(min_frequency))
    events: list[dict[str, Any]] = list(mined.get("events") or [])

    grouped: dict[str, dict[str, Any]] = {}
    raw_mast: dict[str, int] = {code: 0 for code in MAST_CODES}
    raw_cat: dict[str, int] = {cat: 0 for cat in DETECTOR_CATEGORIES}

    for ev in events:
        cat = str(ev.get("category") or "STALL_OR_REPEATED_ERROR")
        mc = str(ev.get("mast_code") or "FM-1.1")
        if mc not in MAST_CODES:
            mc = "FM-1.1"
        raw_mast[mc] = raw_mast.get(mc, 0) + 1
        raw_cat[cat] = raw_cat.get(cat, 0) + 1

        sig = str(ev.get("signature") or f"{cat}:{mc}")
        if sig not in grouped:
            grouped[sig] = {
                "signature": sig,
                "category": cat,
                "mast_code": mc,
                "mast_label": MAST_CODES[mc],
                "severity": str(ev.get("severity") or "P1"),
                "title": str(ev.get("title") or sig),
                "frequency": 0,
                "wall_sec_wasted": 0.0,
                "receipts": [],
                "sources": [],
            }
        g = grouped[sig]
        g["frequency"] += 1
        g["wall_sec_wasted"] = round(float(g["wall_sec_wasted"]) + float(ev.get("wall_sec_wasted") or 0.0), 3)
        if str(ev.get("severity") or "P1") == "P0":
            g["severity"] = "P0"
        receipt = str(ev.get("receipt") or "").strip()
        if receipt and receipt not in g["receipts"] and len(g["receipts"]) < 5:
            g["receipts"].append(receipt)
        src = str(ev.get("source_file") or "").strip()
        if src and src not in g["sources"] and len(g["sources"]) < 5:
            g["sources"].append(src)

    all_findings = sorted(
        grouped.values(),
        key=_finding_rank_key,
    )
    filtered = [f for f in all_findings if int(f["frequency"]) >= min_freq]

    filtered_mast: dict[str, int] = {code: 0 for code in MAST_CODES}
    filtered_cat: dict[str, int] = {cat: 0 for cat in DETECTOR_CATEGORIES}
    for f in filtered:
        filtered_mast[f["mast_code"]] = filtered_mast.get(f["mast_code"], 0) + int(f["frequency"])
        filtered_cat[f["category"]] = filtered_cat.get(f["category"], 0) + int(f["frequency"])

    return {
        "min_frequency": min_freq,
        "total_raw_events": len(events),
        "total_raw_findings": len(all_findings),
        "total_filtered_findings": len(filtered),
        "raw_mast_breakdown": raw_mast,
        "raw_category_breakdown": raw_cat,
        "mast_breakdown": filtered_mast,
        "category_breakdown": filtered_cat,
        "all_findings": all_findings,
        "findings": filtered,
    }


def _scar_json_line(scar: dict[str, Any]) -> str:
    return json.dumps(scar, ensure_ascii=False, separators=(",", ":"))


def _bounded_scar(scar: dict[str, Any], limit: int = _SCAR_SAFE_TARGET_CHARS) -> dict[str, Any]:
    """Ensure serialized JSONL scar line is strictly below MAX_SCAR_LINE_CHARS (800)."""
    out = dict(scar)
    out["owned_globs"] = list(out.get("owned_globs") or [])
    while len(_scar_json_line(out)) >= limit or len(json.dumps(out, ensure_ascii=False)) >= MAX_SCAR_LINE_CHARS:
        if len(out.get("antibody_advice") or "") > 40:
            out["antibody_advice"] = _short_text(out["antibody_advice"], max(30, len(out["antibody_advice"]) - 25))
        elif len(out["remediation"]) > 40:
            out["remediation"] = _short_text(out["remediation"], max(30, len(out["remediation"]) - 25))
        elif len(out["falsifying_receipt"]) > 40:
            out["falsifying_receipt"] = _short_text(out["falsifying_receipt"], max(30, len(out["falsifying_receipt"]) - 25))
        elif len(out.get("symptom_pattern") or "") > 30:
            out["symptom_pattern"] = _short_text(out["symptom_pattern"], max(20, len(out["symptom_pattern"]) - 20))
        elif len(out["title"]) > 30:
            out["title"] = _short_text(out["title"], max(20, len(out["title"]) - 20))
        elif len(out["owned_globs"]) > 1:
            out["owned_globs"].pop()
        else:
            out["title"] = _short_text(out["title"], 20)
            if "symptom_pattern" in out:
                out["symptom_pattern"] = _short_text(str(out["symptom_pattern"]), 20)
            out["falsifying_receipt"] = _short_text(out["falsifying_receipt"], 20)
            out["remediation"] = _short_text(out["remediation"], 20)
            if "antibody_advice" in out:
                out["antibody_advice"] = _short_text(str(out["antibody_advice"]), 20)
            break
    if len(_scar_json_line(out)) >= MAX_SCAR_LINE_CHARS:
        raise ValueError(f"Unable to bound scar line below {MAX_SCAR_LINE_CHARS} chars: {out.get('id')}")
    return out


def build_scars(
    findings: list[dict[str, Any]],
    *,
    generated_utc: str | None = None,
) -> list[dict[str, Any]]:
    """Convert classified findings into bounded (<800 char) bi-temporal graveyard scar entries."""
    now_iso = generated_utc or _utc_now_iso()
    scars: list[dict[str, Any]] = []
    for f in findings:
        sig = str(f.get("signature") or "finding")
        cat = str(f.get("category") or "STALL_OR_REPEATED_ERROR")
        mc = str(f.get("mast_code") or "FM-1.1")
        if mc not in MAST_CODES:
            mc = "FM-1.1"
        meta = _CATEGORY_META.get(cat, _CATEGORY_META["STALL_OR_REPEATED_ERROR"])
        receipts = list(f.get("receipts") or [])
        first_receipt = receipts[0] if receipts else f"mined:{sig}"
        scar_id = f"scar-{_slugify(sig, 24)}-{_stable_hash8(sig + '|' + mc)}"
        title_txt = _short_text(str(f.get("title") or sig), 100)
        remediation_txt = _short_text(str(meta["remediation"]), 160)
        scar = {
            "id": scar_id,
            "scar_id": scar_id,
            "title": title_txt,
            "symptom_pattern": title_txt,
            "mast_code": mc,
            "receipt_verified": bool(receipts),
            "falsifying_receipt": _short_text(first_receipt, 160),
            "valid_from": now_iso,
            "valid_to": None,
            "superseded_by": None,
            "antibody_state": "active",
            "owned_globs": list(meta["epic_globs"])[:2],
            "remediation": remediation_txt,
            "antibody_advice": remediation_txt,
            "frequency": int(f.get("frequency") or 1),
        }
        scars.append(_bounded_scar(scar))
    return scars


def normalize_glob(pattern: str) -> str:
    """Normalize a repo-relative glob pattern to POSIX separators without leading './'."""
    s = str(pattern or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = re.sub(r"/+", "/", s)
    return s.strip()


def _segment_matches(pat_seg: str, lit_seg: str) -> bool:
    return fnmatch.fnmatchcase(lit_seg, pat_seg)


def _has_magic(seg: str) -> bool:
    return any(ch in seg for ch in ("*", "?", "["))


def _segments_overlap(a_seg: str, b_seg: str) -> bool:
    if a_seg == b_seg:
        return True
    if not _has_magic(a_seg) and not _has_magic(b_seg):
        return False
    if _has_magic(a_seg) and not _has_magic(b_seg):
        return _segment_matches(a_seg, b_seg)
    if _has_magic(b_seg) and not _has_magic(a_seg):
        return _segment_matches(b_seg, a_seg)
    # Both contain wildcards: conservative prefix/suffix intersection check.
    if "*" in a_seg or "*" in b_seg:
        a_pre = re.split(r"[*?\[\]]", a_seg, maxsplit=1)[0]
        b_pre = re.split(r"[*?\[\]]", b_seg, maxsplit=1)[0]
        a_suf = re.split(r"[*?\[\]]", a_seg[::-1], maxsplit=1)[0][::-1]
        b_suf = re.split(r"[*?\[\]]", b_seg[::-1], maxsplit=1)[0][::-1]
        pre_ok = a_pre.startswith(b_pre) or b_pre.startswith(a_pre)
        suf_ok = a_suf.endswith(b_suf) or b_suf.endswith(a_suf)
        return pre_ok and suf_ok
    return True


def _glob_to_segs(pattern: str) -> list[str]:
    norm = normalize_glob(pattern)
    if not norm:
        return []
    if norm.endswith("/"):
        return [s for s in norm.rstrip("/").split("/") if s] + ["**"]
    return [s for s in norm.split("/") if s]


def globs_overlap(a: str, b: str) -> bool:
    """Return True if two normalized glob patterns can match any common file path."""
    sa = _glob_to_segs(a)
    sb = _glob_to_segs(b)
    if not sa or not sb:
        return False

    memo: dict[tuple[int, int], bool] = {}

    def _dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == len(sa) and j == len(sb):
            res = True
        elif i < len(sa) and sa[i] == "**":
            res = _dp(i + 1, j) or (j < len(sb) and _dp(i, j + 1))
        elif j < len(sb) and sb[j] == "**":
            res = _dp(i, j + 1) or (i < len(sa) and _dp(i + 1, j))
        elif i == len(sa) or j == len(sb):
            res = False
        else:
            res = _segments_overlap(sa[i], sb[j]) and _dp(i + 1, j + 1)
        memo[key] = res
        return res

    return _dp(0, 0)


def find_glob_overlaps(items: list[tuple[str, list[str]]]) -> list[dict[str, Any]]:
    """Find all pairwise glob overlaps across named items [(key, [glob, ...]), ...]."""
    overlaps: list[dict[str, Any]] = []
    for idx in range(len(items)):
        key_a, globs_a = items[idx]
        for jdx in range(idx + 1, len(items)):
            key_b, globs_b = items[jdx]
            for ga in globs_a:
                for gb in globs_b:
                    if globs_overlap(ga, gb):
                        overlaps.append({
                            "item_a": key_a,
                            "glob_a": normalize_glob(ga),
                            "item_b": key_b,
                            "glob_b": normalize_glob(gb),
                        })
    return overlaps


def _claim_unique_glob(
    candidate: str,
    claimed: list[str],
    fallback_prefix: str,
    slug: str,
) -> str:
    norm = normalize_glob(candidate)
    if norm and not any(globs_overlap(norm, c) for c in claimed):
        claimed.append(norm)
        return norm
    base_slug = _slugify(slug, 28)
    for idx in range(1, 500):
        suffix = f"_{idx}" if idx > 1 else ""
        alt = normalize_glob(f"{fallback_prefix}/{base_slug}{suffix}.md")
        if not any(globs_overlap(alt, c) for c in claimed):
            claimed.append(alt)
            return alt
    raise RuntimeError(f"Unable to allocate disjoint glob for {slug!r}")


def enforce_disjoint_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Deterministically enforce 0% glob overlap across all epics and all sub-issues."""
    epics = list(plan.get("epics") or [])
    epic_claimed: list[str] = []
    sub_claimed: list[str] = []

    for ep in epics:
        ep_key = str(ep.get("key") or "epic")
        raw_ep_globs = [normalize_glob(g) for g in (ep.get("owned_globs") or []) if normalize_glob(g)]
        unique_ep_globs: list[str] = []
        for g in raw_ep_globs:
            if not any(globs_overlap(g, c) for c in epic_claimed):
                epic_claimed.append(g)
                unique_ep_globs.append(g)
        if not unique_ep_globs:
            unique_ep_globs.append(
                _claim_unique_glob("", epic_claimed, "docs/rsi_epics", ep_key)
            )
        ep["owned_globs"] = unique_ep_globs

        for sub in ep.get("sub_issues") or []:
            sub_key = str(sub.get("key") or "sub")
            raw_sub_globs = [normalize_glob(g) for g in (sub.get("owned_globs") or []) if normalize_glob(g)]
            unique_sub_globs: list[str] = []
            for g in raw_sub_globs:
                if not any(globs_overlap(g, c) for c in sub_claimed):
                    sub_claimed.append(g)
                    unique_sub_globs.append(g)
            if not unique_sub_globs:
                unique_sub_globs.append(
                    _claim_unique_glob("", sub_claimed, "docs/rsi_tasks", sub_key)
                )
            sub["owned_globs"] = unique_sub_globs

    epic_overlaps = find_glob_overlaps([(str(ep.get("key")), list(ep.get("owned_globs") or [])) for ep in epics])
    sub_items = [
        (str(sub.get("key")), list(sub.get("owned_globs") or []))
        for ep in epics
        for sub in (ep.get("sub_issues") or [])
    ]
    sub_overlaps = find_glob_overlaps(sub_items)
    if epic_overlaps or sub_overlaps:
        raise ValueError(
            f"Disjointness invariant violated: epic_overlaps={len(epic_overlaps)} sub_overlaps={len(sub_overlaps)}"
        )

    plan["disjointness_verified"] = True
    return plan


def build_wave_plan(
    findings: list[dict[str, Any]],
    *,
    repo: str = "",
    source_ops_dir: str = "",
    min_frequency: int = 1,
    generated_utc: str | None = None,
) -> dict[str, Any]:
    """Synthesize a gh_board-compatible disjoint next-wave plan from classified findings."""
    now_iso = generated_utc or _utc_now_iso()
    by_cat: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for f in findings:
        by_cat[str(f.get("category") or "STALL_OR_REPEATED_ERROR")].append(f)

    epics: list[dict[str, Any]] = []
    for cat in (_ANTI_SERIAL_CATEGORY, *DETECTOR_CATEGORIES):
        cat_findings = sorted(by_cat.get(cat) or [], key=_finding_rank_key)
        if not cat_findings:
            continue
        meta = _CATEGORY_META[cat]
        cat_slug = _slugify(cat, 24)
        ep_key = f"rsi-epic-{cat_slug}"
        total_freq = sum(int(f.get("frequency") or 1) for f in cat_findings)
        total_wall_wasted = round(sum(float(f.get("wall_sec_wasted") or 0.0) for f in cat_findings), 3)
        ep_prio = "P0" if any(f.get("severity") == "P0" for f in cat_findings) else str(meta["priority"])

        pool = list(meta["sub_glob_pool"])
        sub_issues: list[dict[str, Any]] = []
        for idx, f in enumerate(cat_findings):
            sig = str(f.get("signature") or f"{cat}-{idx}")
            mc = str(f.get("mast_code") or "FM-1.1")
            prio = str(f.get("severity") or ep_prio)
            if prio not in ("P0", "P1", "P2"):
                prio = "P1"
            f_wasted = round(float(f.get("wall_sec_wasted") or 0.0), 3)
            sub_key = f"rsi-{cat_slug}-{_slugify(sig, 20)}-{_stable_hash8(sig)}"
            sub_glob = pool[idx] if idx < len(pool) else f"docs/rsi_tasks/{_slugify(sub_key, 36)}.md"
            receipts = list(f.get("receipts") or [])
            receipt_lines = "\n".join(f"- `{r}`" for r in receipts[:3]) or "- *(none)*"
            body = (
                f"## RSI Finding (`{mc}` — {MAST_CODES.get(mc, '')})\n\n"
                f"- **Category:** `{cat}`\n"
                f"- **Signature:** `{sig}`\n"
                f"- **Frequency:** `{int(f.get('frequency') or 1)}`\n"
                f"- **Wall Sec Wasted:** `{f_wasted}`\n"
                f"- **Owned Globs:** `{sub_glob}`\n\n"
                f"### Evidence Receipts\n{receipt_lines}\n\n"
                f"### Proposed Remediation\n{meta['remediation']}\n"
            )
            sub_issues.append({
                "key": sub_key,
                "title": f"[{mc}] {_short_text(str(f.get('title') or sig), 84)}",
                "priority": prio,
                "labels": ["type:bug", f"priority:{prio}", "level:L2"],
                "status": "ready",
                "owned_globs": [sub_glob],
                "mast_code": mc,
                "category": cat,
                "frequency": int(f.get("frequency") or 1),
                "wall_sec_wasted": f_wasted,
                "body": body,
            })

        ep_body = (
            f"## RSI Next-Wave Epic — `{cat}`\n\n"
            f"- **Total Occurrences:** `{total_freq}` across `{len(sub_issues)}` finding(s)\n"
            f"- **Wall Sec Wasted:** `{total_wall_wasted}`\n"
            f"- **Primary Remediation:** {meta['remediation']}\n"
            f"- **Generated UTC:** `{now_iso}`\n"
        )
        epics.append({
            "key": ep_key,
            "title": f"[RSI] {meta['title']} ({total_freq}x)",
            "priority": ep_prio,
            "labels": ["type:epic", f"priority:{ep_prio}", "level:L1"],
            "status": "ready",
            "owned_globs": list(meta["epic_globs"]),
            "wall_sec_wasted": total_wall_wasted,
            "body": ep_body,
            "sub_issues": sub_issues,
        })

    plan: dict[str, Any] = {
        "schema_version": "1.0",
        "repo": repo,
        "generated_utc": now_iso,
        "source_ops_dir": source_ops_dir,
        "min_frequency": max(1, int(min_frequency)),
        "disjointness_verified": False,
        "epics": epics,
        "standalone_issues": [],
    }
    return enforce_disjoint_plan(plan)


def render_markdown_brief(report: dict[str, Any]) -> str:
    """Render a high-SNR Markdown executive RSI brief."""
    summary = report.get("summary") or {}
    stats = report.get("artifact_stats") or {}
    mast = report.get("mast_breakdown") or {}
    findings = report.get("findings") or []
    scars = report.get("scars") or []
    plan = report.get("plan") or {}
    disjoint = report.get("disjointness") or {}
    epics = plan.get("epics") or []

    lines: list[str] = [
        "# Post-Wave RSI Proposal Brief",
        "",
        f"- **Generated UTC:** `{summary.get('generated_utc', '')}`",
        f"- **Min Frequency Filter:** `{summary.get('min_frequency', 1)}`",
        f"- **Raw Events / Findings:** `{summary.get('total_raw_events', 0)}` events / `{summary.get('total_raw_findings', 0)}` distinct",
        f"- **Filtered Findings:** `{summary.get('total_filtered_findings', 0)}`",
        f"- **Disjointness Verified:** `{disjoint.get('verified', False)}` (`epic_overlaps={disjoint.get('epic_overlaps', 0)}`, `sub_issue_overlaps={disjoint.get('sub_issue_overlaps', 0)}`)",
        "",
        "## Mined Artifact Counts",
        "",
        "| Artifact Type | Count |",
        "| --- | ---: |",
        f"| `DONE.json` | {stats.get('done_files', 0)} |",
        f"| `pcp_card.json` | {stats.get('pcp_cards', 0)} |",
        f"| Transcript JSONL | {stats.get('transcript_files', 0)} |",
        f"| Graveyard JSONL (entries) | {stats.get('graveyard_files', 0)} ({stats.get('graveyard_entries', 0)}) |",
        f"| `manifest_telemetry_*.json` | {stats.get('manifest_telemetry_files', 0)} |",
        f"| Registry / Manifest JSON | {stats.get('registry_or_manifest_files', 0)} |",
        f"| `SHIFT_HANDOFF.json` | {stats.get('shift_handoff_files', 0)} |",
        f"| Hook Telemetry Files | {stats.get('hook_telemetry_files', 0)} |",
        f"| Malformed / Partial Files | {stats.get('malformed_files', 0)} |",
        "",
        "## MAST Failure Breakdown (`FM-1.1`..`FM-3.3`)",
        "",
        "| MAST Code | Description | Count |",
        "| --- | --- | ---: |",
    ]
    for code, desc in MAST_CODES.items():
        lines.append(f"| `{code}` | {desc} | {mast.get(code, 0)} |")

    lines.extend(["", "## Top Recurring Friction Items", ""])
    if not findings:
        lines.append("- *(none above min_frequency threshold)*")
    else:
        for f in findings[:15]:
            rec = (f.get("receipts") or [""])[0]
            wasted = round(float(f.get("wall_sec_wasted") or 0.0), 3)
            wasted_tag = f", wall_sec_wasted={wasted}s" if wasted > 0.0 or f.get("mast_code") == _ANTI_SERIAL_MAST_CODE else ""
            lines.append(
                f"- **[{f.get('severity', 'P1')}] `{f.get('mast_code')}` / `{f.get('category')}` ({f.get('frequency')}x{wasted_tag}):** "
                f"{f.get('title')} — receipt: `{rec}`"
            )

    lines.extend(["", f"## Candidate Bi-Temporal Graveyard Scars (`{len(scars)}`)", ""])
    if not scars:
        lines.append("- *(none)*")
    else:
        for s in scars[:15]:
            lines.append(
                f"- `{s.get('id')}` (`{s.get('mast_code')}`, `{s.get('frequency')}x`, verified=`{s.get('receipt_verified')}`): "
                f"{s.get('title')} -> `{s.get('remediation')}`"
            )

    lines.extend(["", f"## Proposed Disjoint Next-Wave Plan (`{len(epics)}` Epics)", ""])
    if not epics:
        lines.append("- *(no epics proposed)*")
    else:
        for ep in epics:
            globs = ", ".join(f"`{g}`" for g in (ep.get("owned_globs") or []))
            lines.append(f"### {ep.get('title')} (`{ep.get('priority')}` · {globs})")
            for sub in ep.get("sub_issues") or []:
                s_globs = ", ".join(f"`{g}`" for g in (sub.get("owned_globs") or []))
                lines.append(f"- `{sub.get('key')}` (`{sub.get('priority')}`, {s_globs}): {sub.get('title')}")
            lines.append("")

    bt = report.get("borax_tournament")
    if isinstance(bt, dict):
        lines.extend([
            "## Borax Hunt & Challenger Tournament",
            "",
            f"- **Mode:** `{bt.get('mode')}` | **Model:** `{bt.get('model')}` | **Effort:** `{bt.get('effort')}` | **k:** `{bt.get('k')}`",
            f"- **Base SHA:** `{bt.get('base_sha')}`",
            f"- **Verdict:** `{bt.get('verdict')}` | **Winner:** `{bt.get('winner_id')}` | **Leaked Worktrees:** `{bt.get('leaked_worktrees', 0)}` | **Leaked Refs:** `{bt.get('leaked_refs', 0)}`",
            "",
            "| Candidate | Challenger Exit | Oracle Exit | Diff Lines | Elapsed (s) | Eligible | Error |",
            "| --- | ---: | ---: | ---: | ---: | --- | --- |",
        ])
        for cand in bt.get("candidates") or []:
            lines.append(
                f"| `{cand.get('id')}` | {cand.get('challenger_exit')} | {cand.get('oracle_exit')} | "
                f"{cand.get('diff_lines')} | {cand.get('elapsed_s')} | `{cand.get('eligible')}` | `{cand.get('error') or ''}` |"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def generate_report(
    ops_dir: Path | str,
    *,
    min_frequency: int = 1,
    repo: str = "",
) -> dict[str, Any]:
    """Run full deterministic mining -> classification -> scars -> disjoint plan pipeline."""
    now_iso = _utc_now_iso()
    mined = mine_ops_dir(ops_dir)
    classified = classify_findings(mined, min_frequency=min_frequency)
    scars = build_scars(classified["findings"], generated_utc=now_iso)
    ops_label = Path(ops_dir).name or "ops"
    plan = build_wave_plan(
        classified["findings"],
        repo=repo,
        source_ops_dir=ops_label,
        min_frequency=min_frequency,
        generated_utc=now_iso,
    )
    epic_overlaps = find_glob_overlaps(
        [(str(ep.get("key")), list(ep.get("owned_globs") or [])) for ep in plan["epics"]]
    )
    sub_overlaps = find_glob_overlaps(
        [
            (str(sub.get("key")), list(sub.get("owned_globs") or []))
            for ep in plan["epics"]
            for sub in (ep.get("sub_issues") or [])
        ]
    )

    return {
        "summary": {
            "generated_utc": now_iso,
            "min_frequency": classified["min_frequency"],
            "total_raw_events": classified["total_raw_events"],
            "total_raw_findings": classified["total_raw_findings"],
            "total_filtered_findings": classified["total_filtered_findings"],
            "scar_count": len(scars),
            "epic_count": len(plan["epics"]),
            "sub_issue_count": sum(len(ep.get("sub_issues") or []) for ep in plan["epics"]),
            "malformed_files": mined["artifact_stats"]["malformed_files"],
        },
        "artifact_stats": mined["artifact_stats"],
        "mast_breakdown": classified["mast_breakdown"],
        "raw_mast_breakdown": classified["raw_mast_breakdown"],
        "category_breakdown": classified["category_breakdown"],
        "raw_category_breakdown": classified["raw_category_breakdown"],
        "findings": classified["findings"],
        "scars": scars,
        "plan": plan,
        "disjointness": {
            "verified": not epic_overlaps and not sub_overlaps,
            "epic_overlaps": len(epic_overlaps),
            "sub_issue_overlaps": len(sub_overlaps),
        },
        "warnings": mined["warnings"],
    }


def _import_gh_board() -> Any:
    return load_sibling_module("gh_board")


def run_self_test() -> dict[str, Any]:
    """Run standalone synthetic self-test covering mining, scars, disjointness, and gh_board."""
    with tempfile.TemporaryDirectory(prefix="rsi_propose_selftest_") as tmp:
        root = Path(tmp)
        (root / "wave1" / "slot_ok").mkdir(parents=True)
        (root / "wave1" / "slot_bad").mkdir(parents=True)
        (root / ".ops").mkdir(parents=True)

        # Valid DONE.json
        (root / "wave1" / "slot_ok" / "DONE.json").write_text(
            json.dumps({
                "slot": "slot_ok",
                "status": "completed",
                "conversation_id": "cid-ok-1",
                "deliverable_path": "wave1/slot_ok/deliverable.md",
                "completed_utc": "2026-01-01T00:00:00Z",
                "gh_issue_updated": True,
                "pcp_level": "L2",
                "pcp_role": "builder",
                "model": "test-model",
            }),
            encoding="utf-8",
        )
        # Invalid DONE.json (missing keys, bad status, gh_issue_updated=false)
        (root / "wave1" / "slot_bad" / "DONE.json").write_text(
            json.dumps({
                "slot": "slot_bad",
                "status": "mystery_state",
                "gh_issue_updated": False,
            }),
            encoding="utf-8",
        )
        # Malformed DONE.json
        (root / "wave1" / "DONE.json").write_text("{broken json", encoding="utf-8")

        # PCP card missing metadata
        (root / "wave1" / "slot_bad" / "pcp_card.json").write_text(
            json.dumps({"conversation_id": "cid-bad-1"}),
            encoding="utf-8",
        )
        # Registry with missing conversation_id & model
        (root / "wave1" / "l2_registry.json").write_text(
            json.dumps({"conversations": [{"slot": "orphan_slot"}]}),
            encoding="utf-8",
        )
        # Telemetry with L1 and L0 step blowups
        (root / "wave1" / "manifest_telemetry_demo.json").write_text(
            json.dumps({
                "conversations": [
                    {"conversation_id": "cid-l1", "pcp_level": "L1", "steps": 45},
                    {"conversation_id": "cid-l0", "pcp_level": "L0", "steps": 185},
                ]
            }),
            encoding="utf-8",
        )
        # SHIFT_HANDOFF.json
        (root / "wave1" / "SHIFT_HANDOFF.json").write_text(
            json.dumps({
                "conversation_id": "cid-l0",
                "role_level": "L0",
                "trigger_reasons": ["steps=170 >= 160"],
            }),
            encoding="utf-8",
        )
        # Hook telemetry with block/false_positive
        (root / "wave1" / "hook_telemetry.json").write_text(
            json.dumps({
                "events": [
                    {"hook": "impulse_gate", "decision": "block", "false_positive": True},
                ]
            }),
            encoding="utf-8",
        )
        # Transcript with repeated error, stall, and malformed line
        (root / "wave1" / "transcript.jsonl").write_text(
            "\n".join([
                json.dumps({"content": "Error: connection refused while fetching fixture"}),
                json.dumps({"content": "Error: connection refused while fetching fixture"}),
                json.dumps({"content": "Task stalled and timed out waiting for lock"}),
                "{partial json line",
            ])
            + "\n",
            encoding="utf-8",
        )
        # Existing graveyard scar
        (root / ".ops" / "graveyard.jsonl").write_text(
            json.dumps({"id": "scar-prev", "title": "Prior FM-3.2", "mast_code": "FM-3.2"}) + "\n",
            encoding="utf-8",
        )

        # Full run (min_frequency=1)
        report1 = generate_report(root, min_frequency=1, repo="acme/demo")
        cats1 = {f["category"] for f in report1["findings"]}
        missing_cats = set(DETECTOR_CATEGORIES) - cats1
        assert not missing_cats, f"Missing detector categories in self-test: {missing_cats}"
        assert report1["artifact_stats"]["malformed_files"] >= 2, "Expected malformed file tracking"
        assert report1["disjointness"]["verified"] is True, "Plan must be disjoint"

        # Verify scar bounds (< 800 chars)
        assert report1["scars"], "Expected candidate scars"
        for s in report1["scars"]:
            line = _scar_json_line(s)
            assert len(line) < MAX_SCAR_LINE_CHARS, f"Scar line too long ({len(line)})"
            assert s["valid_to"] is None
            assert s["mast_code"] in MAST_CODES

        # Verify min_frequency filtering drops singletons
        report2 = generate_report(root, min_frequency=2, repo="acme/demo")
        assert report2["summary"]["total_filtered_findings"] < report1["summary"]["total_filtered_findings"]
        assert all(f["frequency"] >= 2 for f in report2["findings"])

        # Negative test for glob overlap detector + enforce_disjoint_plan repair
        overlaps = find_glob_overlaps([("a", ["scripts/*.py"]), ("b", ["scripts/rsi_*.py"])])
        assert overlaps, "Expected glob overlap detector to catch scripts/*.py vs scripts/rsi_*.py"
        dirty_plan = {
            "epics": [
                {"key": "e1", "owned_globs": ["scripts/"], "sub_issues": [
                    {"key": "s1", "owned_globs": ["scripts/a.py"]},
                    {"key": "s2", "owned_globs": ["scripts/*.py"]},
                ]},
                {"key": "e2", "owned_globs": ["scripts/foo.py"], "sub_issues": []},
            ]
        }
        repaired = enforce_disjoint_plan(dirty_plan)
        assert repaired["disjointness_verified"] is True

        # Verify gh_board.py compatibility
        gh_board = _import_gh_board()
        errs = gh_board.validate_wave_plan(report1["plan"])
        assert not errs, f"gh_board.validate_wave_plan failed: {errs}"
        dry = gh_board.apply_wave_plan(report1["plan"], repo="acme/demo", dry_run=True)
        assert dry["dry_run"] is True and dry["repo"] == "acme/demo"

        # Verify markdown brief renders cleanly
        md = render_markdown_brief(report1)
        assert "MAST Failure Breakdown" in md and "Proposed Disjoint Next-Wave Plan" in md

        return {
            "self_test": "PASS",
            "categories_detected": sorted(cats1),
            "raw_events": report1["summary"]["total_raw_events"],
            "filtered_min1": report1["summary"]["total_filtered_findings"],
            "filtered_min2": report2["summary"]["total_filtered_findings"],
            "scar_count": len(report1["scars"]),
            "max_scar_line_len": max(len(_scar_json_line(s)) for s in report1["scars"]),
            "epic_count": len(report1["plan"]["epics"]),
            "gh_board_dry_run": True,
        }


_PRIORITY_WEIGHT: dict[str, float] = {"P0": 3.0, "P1": 2.0, "P2": 1.0}


def triage_scars(
    scars: list[dict[str, Any]],
    *,
    ledger_path: str | Path | None = None,
    live: bool = False,
    transport: Any = None,
    outcomes: dict[str, bool | int | float] | None = None,
) -> list[dict[str, Any]]:
    """Deterministically deduplicate, ROI-rank, and optionally Jev-triage RSI scars.

    Defaults to dry-run (zero network). When ``outcomes`` maps a scar signature
    or ``id`` to a ground-truth outcome, logs Brier calibration entries to
    ``.ops/routing_ledger.jsonl`` (or ``ledger_path``) via ``jev_gates``.
    """
    deduped: dict[str, dict[str, Any]] = {}
    for raw in scars:
        if not isinstance(raw, dict):
            continue
        sig = str(raw.get("signature") or raw.get("id") or raw.get("title") or "").strip()
        if not sig:
            continue
        norm_key = _slugify(sig, max_len=64)
        freq = int(raw.get("frequency") or 1) if _is_int(raw.get("frequency")) else 1
        sev = str(raw.get("severity") or raw.get("priority") or "P1").upper()
        if norm_key not in deduped:
            entry = dict(raw)
            entry["dedup_key"] = norm_key
            entry["frequency"] = max(1, freq)
            entry["severity"] = sev if sev in _PRIORITY_WEIGHT else "P1"
            deduped[norm_key] = entry
        else:
            existing = deduped[norm_key]
            existing["frequency"] = int(existing["frequency"]) + max(1, freq)
            if _PRIORITY_WEIGHT.get(sev, 0.0) > _PRIORITY_WEIGHT.get(existing["severity"], 0.0):
                existing["severity"] = sev

    ranked: list[dict[str, Any]] = []
    for entry in deduped.values():
        freq = int(entry["frequency"])
        sev_w = _PRIORITY_WEIGHT.get(entry["severity"], 1.0)
        roi_score = round(freq * sev_w, 4)
        entry["roi_score"] = roi_score
        pred_prob = min(0.95, round(0.4 + 0.1 * roi_score, 4))
        entry["predicted_actionable_prob"] = pred_prob
        entry["jev_invoked"] = False
        entry["jev_status"] = "unavailable"
        entry["fallback_reason"] = "dry_run" if not live and transport is None else None
        ranked.append(entry)

    ranked.sort(key=lambda s: (-float(s["roi_score"]), -int(s["frequency"]), s["dedup_key"]))

    if (live or transport is not None) and ranked:
        try:
            jev_adapter = load_sibling_module("jev_adapter")

            res = jev_adapter.shadow_judge(
                {"task": "rsi_scar_triage", "scar_count": len(ranked), "top_scars": [s["dedup_key"] for s in ranked[:10]]},
                kind="recommend",
                live=live,
                transport=transport,
            )
            for entry in ranked:
                entry["jev_invoked"] = bool(res.get("jev_invoked", False))
                entry["jev_status"] = str(res.get("jev_status", "unavailable"))
                entry["fallback_reason"] = res.get("fallback_reason")
        except Exception as exc:
            for entry in ranked:
                entry["jev_invoked"] = False
                entry["jev_status"] = "unavailable"
                entry["fallback_reason"] = f"jev_adapter error: {exc}"

    if outcomes:
        try:
            jev_gates = load_sibling_module("jev_gates")

            for entry in ranked:
                key = entry["dedup_key"]
                raw_id = str(entry.get("id") or "")
                raw_sig = str(entry.get("signature") or "")
                if key in outcomes:
                    y = outcomes[key]
                elif raw_id in outcomes:
                    y = outcomes[raw_id]
                elif raw_sig in outcomes:
                    y = outcomes[raw_sig]
                else:
                    continue
                jev_gates.log_brier_calibration(
                    ledger_path,
                    gate="rsi_scar_triage",
                    question_id=key,
                    predicted_prob=float(entry["predicted_actionable_prob"]),
                    outcome=y,
                )
        except Exception:
            pass

    return ranked


_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SEVERITY_KEYS: tuple[str, ...] = ("P0", "P1", "P2", "P3")


def _split_cmd(cmd: str) -> list[str]:
    """Parse a command string into an argv list without invoking a shell."""
    text = str(cmd or "").strip()
    if not text:
        return []
    if os.name == "nt":
        tokens = shlex.split(text, posix=False)
        cleaned: list[str] = []
        for tok in tokens:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                cleaned.append(tok[1:-1])
            else:
                cleaned.append(tok)
        return cleaned
    return shlex.split(text, posix=True)


def _run_git(repo_dir: Path, args: list[str], *, timeout: float = 60.0) -> tuple[int, str, str]:
    """Execute a git command in repo_dir using argv-list invocation."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return int(proc.returncode), proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "git_timeout"
    except OSError as exc:
        return 127, "", str(exc)


def _resolve_repo_root(repo_root: str | Path | None = None) -> Path:
    """Resolve git repository root for worktrees and trusted script resolution."""
    if repo_root is not None and str(repo_root).strip():
        return Path(repo_root).resolve()
    rc, out, _ = _run_git(Path.cwd(), ["rev-parse", "--show-toplevel"], timeout=15.0)
    if rc == 0 and out.strip():
        return Path(out.strip()).resolve()
    return Path(__file__).resolve().parent.parent


def _default_worktree_root(repo_root: Path) -> Path:
    """Return sibling worktree root directory matching merge_train convention."""
    return repo_root.parent / f"{repo_root.name}-rsi-challenger-wt"


def _resolve_challenger_model(repo_root: Path) -> str:
    """Resolve peer_sniper model from config_loader with safe fallback."""
    fallback = "gpt-6.3-astra"
    try:
        config_loader = load_sibling_module("config_loader")

        resolved = config_loader.resolve_model("peer_sniper", cwd=repo_root)
        if isinstance(resolved, str) and resolved.strip():
            return resolved.strip()
    except Exception:
        pass
    return fallback


def _build_default_challenger_cmd(
    repo_root: Path,
    wt_path: Path,
    meta_path: Path,
    out_path: Path,
    timeout: float,
    prompt: str,
) -> list[str]:
    """Build default challenger argv resolving invoke_astra_portable.py from repo_root ONLY."""
    resolved_root = Path(repo_root).resolve()
    invoker = resolved_root / "scripts" / "invoke_astra_portable.py"
    outer_int = int(timeout)
    if timeout > 10:
        inner_timeout = max(1, outer_int - 5)
    else:
        inner_timeout = max(1, outer_int - 1) if outer_int > 1 else 1
    return [
        sys.executable,
        "-B",
        str(invoker),
        "--mode",
        "challenger",
        "--effort",
        "xhigh",
        "--no-worktree",
        "--policy-root",
        str(resolved_root),
        "--cwd",
        str(wt_path),
        "--meta-json",
        str(meta_path),
        "-o",
        str(out_path),
        "--timeout",
        str(inner_timeout),
        "--prompt",
        prompt,
    ]


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate a spawned process and its children cross-OS."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=15.0,
                check=False,
            )
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def _run_argv(
    argv: list[str],
    *,
    cwd: Path,
    timeout: float,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str, str | None]:
    """Run an argv list with process-group isolation and hard timeout."""
    if not argv:
        return 127, "", "", "missing_executable: empty command"
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(argv, **popen_kwargs)
    except (FileNotFoundError, PermissionError, OSError) as exc:
        return 127, "", "", f"missing_executable: {exc}"
    try:
        out, err = proc.communicate(timeout=timeout)
        rc = int(proc.returncode if proc.returncode is not None else 1)
        return rc, out or "", err or "", None
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        out, err = "", ""
        try:
            out, err = proc.communicate(timeout=10.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=5.0)
            except Exception:
                pass
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
        return 124, out or "", err or "", "timeout"


def _count_diff_lines(wt_path: Path, base_sha: str | None = None) -> int:
    """Count modified lines in git diff <base_sha|HEAD> plus lines in untracked non-binary files."""
    diff_target = base_sha.strip() if isinstance(base_sha, str) and base_sha.strip() else "HEAD"
    total = 0
    rc_diff, diff_out, _ = _run_git(wt_path, ["diff", diff_target], timeout=60.0)
    if rc_diff == 0 and diff_out:
        for line in diff_out.splitlines():
            if (line.startswith("+") and not line.startswith("+++")) or (
                line.startswith("-") and not line.startswith("---")
            ):
                total += 1
    rc_untracked, untracked_out, _ = _run_git(
        wt_path,
        ["ls-files", "--others", "--exclude-standard"],
        timeout=60.0,
    )
    if rc_untracked == 0 and untracked_out:
        for rel in untracked_out.splitlines():
            rel_clean = rel.strip()
            if not rel_clean:
                continue
            fpath = wt_path / rel_clean
            try:
                if not fpath.is_file():
                    continue
                raw = fpath.read_bytes()
                if b"\x00" in raw:
                    continue
                if raw:
                    total += len(raw.decode("utf-8", errors="replace").splitlines())
            except OSError:
                continue
    return total


def _capture_candidate_patch(wt_path: Path, base_sha: str | None = None) -> str:
    """Capture tracked git diff plus untracked non-binary files as unified new-file diffs."""
    diff_target = base_sha.strip() if isinstance(base_sha, str) and base_sha.strip() else "HEAD"
    chunks: list[str] = []
    rc_diff, diff_out, _ = _run_git(wt_path, ["diff", diff_target], timeout=60.0)
    if rc_diff == 0 and diff_out:
        chunks.append(diff_out if diff_out.endswith("\n") else diff_out + "\n")

    rc_untracked, untracked_out, _ = _run_git(
        wt_path,
        ["ls-files", "--others", "--exclude-standard"],
        timeout=60.0,
    )
    if rc_untracked == 0 and untracked_out:
        for rel in sorted(r.strip() for r in untracked_out.splitlines() if r.strip()):
            rel_posix = rel.replace("\\", "/")
            fpath = wt_path / rel
            try:
                if not fpath.is_file():
                    continue
                raw = fpath.read_bytes()
                if b"\x00" in raw:
                    continue
                text = raw.decode("utf-8", errors="replace")
            except OSError:
                continue
            lines = text.splitlines()
            n_lines = len(lines)
            header = (
                f"diff --git a/{rel_posix} b/{rel_posix}\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                f"+++ b/{rel_posix}\n"
            )
            if n_lines > 0:
                body = "\n".join(f"+{ln}" for ln in lines) + "\n"
                hunk = f"@@ -0,0 +1,{n_lines} @@\n{body}"
            else:
                hunk = ""
            chunks.append(header + hunk)
    return "".join(chunks)


def _default_severity_counts() -> dict[str, int]:
    return {key: 0 for key in _SEVERITY_KEYS}


def _verify_challenger_receipt(
    challenger_exit: int,
    exec_error: str | None,
    meta_path: Path,
    stdout_text: str,
) -> tuple[dict[str, Any] | None, str | None, dict[str, int]]:
    """Fail-closed verification of challenger exit code, JSON receipt, and output_sha256."""
    sev = _default_severity_counts()
    if challenger_exit == 124:
        return None, "challenger_timeout", sev
    if challenger_exit != 0:
        return None, exec_error or f"challenger_exit_{challenger_exit}", sev

    raw_text = ""
    try:
        if meta_path.is_file():
            candidate_text = meta_path.read_text(encoding="utf-8", errors="replace")
            if candidate_text.strip():
                raw_text = candidate_text
    except OSError:
        raw_text = ""
    if not raw_text:
        raw_text = stdout_text or ""

    if not raw_text.strip():
        return None, "empty_challenger_output", sev

    try:
        receipt = json.loads(raw_text)
    except json.JSONDecodeError:
        return None, "invalid_challenger_json", sev
    if not isinstance(receipt, dict):
        return None, "invalid_challenger_json", sev

    raw_sev = receipt.get("severity_counts")
    if isinstance(raw_sev, dict):
        for key in _SEVERITY_KEYS:
            val = raw_sev.get(key)
            if _is_int(val) and val >= 0:
                sev[key] = int(val)

    if not receipt:
        return receipt, "empty_challenger_receipt", sev

    if "exit_code" not in receipt:
        return receipt, "missing_receipt_exit_code", sev

    if not (_is_int(receipt["exit_code"]) and receipt["exit_code"] == 0):
        return receipt, "receipt_nonzero_exit", sev

    status_val = receipt.get("status")
    if isinstance(status_val, str) and status_val.strip().lower() in {"error", "fail", "failed", "timeout"}:
        return receipt, "receipt_failure_status", sev

    verdict_val = receipt.get("verdict")
    if isinstance(verdict_val, str) and verdict_val.strip().lower() in {"fail", "error"}:
        return receipt, "receipt_failure_verdict", sev

    if receipt.get("ok") is False:
        return receipt, "receipt_ok_false", sev

    if receipt.get("error"):
        return receipt, "receipt_error_field", sev

    if "output_sha256" in receipt and receipt["output_sha256"] is not None:
        expected = receipt["output_sha256"]
        if not isinstance(expected, str) or not _HEX64_RE.match(expected):
            return receipt, "output_sha256_mismatch", sev
        payload: bytes | None = None
        out_path_val = receipt.get("output_path")
        if isinstance(out_path_val, str) and out_path_val.strip():
            out_file = Path(out_path_val)
            try:
                if out_file.is_file():
                    data = out_file.read_bytes()
                    if data:
                        payload = data
            except OSError:
                payload = None
        elif isinstance(receipt.get("output"), str):
            payload = receipt["output"].encode("utf-8")
        elif isinstance(receipt.get("content"), str):
            payload = receipt["content"].encode("utf-8")
        if payload is None:
            return receipt, "output_sha256_mismatch", sev
        actual = hashlib.sha256(payload).hexdigest().lower()
        if actual != expected.lower():
            return receipt, "output_sha256_mismatch", sev

    return receipt, None, sev


def _build_challenger_prompt(report: dict[str, Any], cand_id: str, base_sha: str) -> str:
    """Build a concise Borax hunt challenger prompt from top mined findings."""
    findings = list(report.get("findings") or [])[:5]
    lines = [
        f"Borax Hunt challenger candidate `{cand_id}` at base SHA `{base_sha}`.",
        "Hunt counterexamples/mutants and propose a minimal verified fix for top mined finding(s):",
    ]
    if not findings:
        lines.append("- (no mined findings provided)")
    else:
        for idx, item in enumerate(findings, start=1):
            lines.append(
                f"{idx}. [{item.get('severity', 'P1')}] {item.get('mast_code', '')} / "
                f"{item.get('category', '')} ({item.get('frequency', 1)}x): {item.get('title', '')}"
            )
    return "\n".join(lines)


def _execute_candidate(
    *,
    cand_id: str,
    repo_root: Path,
    wt_path: Path,
    base_sha: str,
    temp_dir: Path,
    oracle_cmd: str,
    challenger_cmd: str,
    timeout: float,
    prompt: str,
) -> dict[str, Any]:
    """Execute challenger and oracle inside a disposable candidate worktree."""
    t0 = time.monotonic()
    meta_path = temp_dir / "meta.json"
    out_path = temp_dir / "out.txt"
    prompt_path = temp_dir / "prompt.txt"
    prompt_path.write_text(prompt, encoding="utf-8")

    if challenger_cmd.strip():
        c_argv = _split_cmd(challenger_cmd)
    else:
        c_argv = _build_default_challenger_cmd(
            repo_root, wt_path, meta_path, out_path, timeout, prompt
        )

    env = os.environ.copy()
    env.update({
        "RSI_CANDIDATE_ID": cand_id,
        "RSI_WORKTREE": str(wt_path),
        "RSI_BASE_SHA": base_sha,
        "RSI_META_JSON": str(meta_path),
        "RSI_OUTPUT_PATH": str(out_path),
        "RSI_PROMPT_FILE": str(prompt_path),
    })

    c_exit, c_out, _c_err, c_exec_err = _run_argv(c_argv, cwd=wt_path, timeout=timeout, env=env)
    _receipt, error, sev = _verify_challenger_receipt(c_exit, c_exec_err, meta_path, c_out)

    diff_lines = _count_diff_lines(wt_path, base_sha=base_sha)
    if error is None and diff_lines <= 0:
        error = "empty_diff"

    oracle_exit: int | None = None
    if error is None:
        if not oracle_cmd.strip():
            error = "missing_oracle_cmd"
        else:
            o_argv = _split_cmd(oracle_cmd)
            o_exit, _o_out, _o_err, _o_exec_err = _run_argv(
                o_argv, cwd=wt_path, timeout=timeout, env=env
            )
            oracle_exit = o_exit

    elapsed_s = round(max(0.0, time.monotonic() - t0), 3)
    eligible = (error is None) and (c_exit == 0) and (oracle_exit == 0) and (diff_lines > 0)
    return {
        "id": cand_id,
        "worktree": str(wt_path),
        "challenger_exit": c_exit,
        "oracle_exit": oracle_exit,
        "diff_lines": diff_lines,
        "elapsed_s": elapsed_s,
        "eligible": eligible,
        "severity_counts": sev,
        "error": error,
    }


def _cleanup_temp_dir(temp_dir: Path) -> None:
    """Remove known per-candidate temp files and directory without recursive tree deletion."""
    for name in ("meta.json", "out.txt", "prompt.txt"):
        try:
            (temp_dir / name).unlink(missing_ok=True)
        except OSError:
            pass
    try:
        if temp_dir.is_dir():
            for child in list(temp_dir.iterdir()):
                if child.is_file() or child.is_symlink():
                    try:
                        child.unlink(missing_ok=True)
                    except OSError:
                        pass
            temp_dir.rmdir()
    except OSError:
        pass


def _count_leaks(
    repo_root: Path,
    run_token: str,
    created_worktrees: list[Path],
    created_refs: list[str],
) -> tuple[int | None, int | None, list[str]]:
    """Count any leaked worktrees or temp refs belonging to this tournament run."""
    errors: list[str] = []
    tracked_norm = {str(p.resolve()).lower() for p in created_worktrees}
    leaked_worktrees: int | None = 0
    try:
        rc_wt, out_wt, _ = _run_git(repo_root, ["worktree", "list", "--porcelain"], timeout=30.0)
        if rc_wt != 0:
            errors.append(f"worktree_list_failed:rc={rc_wt}")
            leaked_worktrees = None
        elif out_wt:
            for line in out_wt.splitlines():
                if not line.startswith("worktree "):
                    continue
                wt_str = line[len("worktree "):].strip()
                wt_norm = str(Path(wt_str).resolve()).lower()
                if run_token.lower() in wt_norm or wt_norm in tracked_norm:
                    leaked_worktrees += 1
    except Exception as exc:
        errors.append(f"worktree_list_exception:{exc}")
        leaked_worktrees = None

    tracked_refs = set(created_refs)
    leaked_refs: int | None = 0
    try:
        rc_ref, out_ref, _ = _run_git(
            repo_root, ["for-each-ref", "--format=%(refname)"], timeout=30.0
        )
        if rc_ref != 0:
            errors.append(f"for_each_ref_failed:rc={rc_ref}")
            leaked_refs = None
        elif out_ref:
            for line in out_ref.splitlines():
                ref = line.strip()
                if not ref:
                    continue
                if ref in tracked_refs or run_token in ref:
                    leaked_refs += 1
    except Exception as exc:
        errors.append(f"for_each_ref_exception:{exc}")
        leaked_refs = None

    return leaked_worktrees, leaked_refs, errors


def run_borax_tournament(
    report: dict[str, Any],
    *,
    repo_root: str | Path | None = None,
    mode: str = "challenger",
    k: int = 2,
    oracle_cmd: str = "",
    challenger_cmd: str = "",
    worktree_root: str | Path = "",
    timeout: float = 300.0,
    _run_candidate_hook: Any = None,
) -> dict[str, Any]:
    """Run a disposable k-worktree Borax hunt challenger tournament with zero-leak cleanup."""
    resolved_root = _resolve_repo_root(repo_root)
    model = _resolve_challenger_model(resolved_root)

    if not oracle_cmd.strip():
        return {
            "enabled": True,
            "mode": mode,
            "model": model,
            "effort": "xhigh",
            "k": k,
            "base_sha": "",
            "oracle_cmd": oracle_cmd,
            "candidates": [],
            "winner_id": None,
            "verdict": "error",
            "cleanup_verified": True,
            "cleanup_errors": [],
            "leaked_worktrees": 0,
            "leaked_refs": 0,
            "winner_patch": None,
            "winner_patch_path": None,
            "winner_patch_sha256": None,
            "error": "missing_oracle_cmd",
        }

    wt_root = (
        Path(worktree_root).resolve()
        if str(worktree_root or "").strip()
        else _default_worktree_root(resolved_root)
    )
    run_token = (
        f"{_dt.datetime.now(_dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_"
        f"{os.getpid()}_{secrets.token_hex(4)}"
    )

    rc_sha, sha_out, _ = _run_git(resolved_root, ["rev-parse", "HEAD"], timeout=15.0)
    base_sha = sha_out.strip() if rc_sha == 0 else ""
    if not base_sha:
        return {
            "enabled": True,
            "mode": mode,
            "model": model,
            "effort": "xhigh",
            "k": k,
            "base_sha": "",
            "oracle_cmd": oracle_cmd,
            "candidates": [],
            "winner_id": None,
            "verdict": "error",
            "cleanup_verified": True,
            "cleanup_errors": [],
            "leaked_worktrees": 0,
            "leaked_refs": 0,
            "winner_patch": None,
            "winner_patch_path": None,
            "winner_patch_sha256": None,
        }

    created_worktrees: list[Path] = []
    created_refs: list[str] = []
    created_temp_dirs: list[Path] = []
    created_root = False
    candidates: list[dict[str, Any]] = []
    patches_by_id: dict[str, str] = {}
    cleaned_once = False

    def _cleanup() -> tuple[int | None, int | None, list[str]]:
        nonlocal cleaned_once
        cleaned_once = True
        cleanup_errors: list[str] = []
        for wt_path in list(created_worktrees):
            try:
                rc_rm, _, _ = _run_git(
                    resolved_root, ["worktree", "remove", "--force", str(wt_path)], timeout=60.0
                )
            except Exception as exc:
                rc_rm = -1
                cleanup_errors.append(f"worktree_remove_exception:{wt_path.name}:{exc}")
            if rc_rm != 0:
                try:
                    _run_git(resolved_root, ["worktree", "prune"], timeout=30.0)
                except Exception as exc:
                    cleanup_errors.append(f"worktree_prune_exception:{exc}")
                try:
                    rc_rm2, _, _ = _run_git(
                        resolved_root, ["worktree", "remove", "--force", str(wt_path)], timeout=60.0
                    )
                except Exception as exc:
                    rc_rm2 = -1
                    cleanup_errors.append(f"worktree_remove_exception:{wt_path.name}:{exc}")
                if rc_rm2 != 0:
                    cleanup_errors.append(f"worktree_remove_failed:{wt_path.name}:rc={rc_rm2}")
        try:
            _run_git(resolved_root, ["worktree", "prune"], timeout=30.0)
        except Exception as exc:
            cleanup_errors.append(f"worktree_prune_exception:{exc}")
        for ref in list(created_refs):
            try:
                rc_ref, _, _ = _run_git(resolved_root, ["update-ref", "-d", ref], timeout=30.0)
                if rc_ref != 0:
                    cleanup_errors.append(f"ref_delete_failed:{ref}:rc={rc_ref}")
            except Exception as exc:
                cleanup_errors.append(f"ref_delete_exception:{ref}:{exc}")
        for td in list(created_temp_dirs):
            _cleanup_temp_dir(td)
        if created_root and wt_root.exists():
            try:
                wt_root.rmdir()
            except OSError:
                pass
        leaked_wt, leaked_rf, probe_errors = _count_leaks(
            resolved_root, run_token, created_worktrees, created_refs
        )
        cleanup_errors.extend(probe_errors)
        return leaked_wt, leaked_rf, cleanup_errors

    is_main = threading.current_thread() is threading.main_thread()
    prev_handlers: dict[int, Any] = {}

    def _on_signal(signum: int, _frame: Any) -> None:
        if not cleaned_once:
            _cleanup()
        if signum == getattr(signal, "SIGINT", -1):
            raise KeyboardInterrupt
        raise SystemExit(128 + signum)

    leaked_worktrees: int | None = 0
    leaked_refs: int | None = 0
    cleanup_errors: list[str] = []
    try:
        if is_main:
            for sig_name in ("SIGINT", "SIGTERM"):
                sig = getattr(signal, sig_name, None)
                if sig is None:
                    continue
                try:
                    prev_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, _on_signal)
                except (ValueError, OSError):
                    pass

        if not wt_root.exists():
            wt_root.mkdir(parents=True, exist_ok=True)
            created_root = True

        # Pre-create all candidate worktrees and register them before execution loop.
        cand_entries: list[tuple[str, Path, Path]] = []
        for idx in range(1, k + 1):
            cand_id = f"cand-{idx}"
            wt_path = wt_root / f"{run_token}_{cand_id}"
            temp_dir = Path(tempfile.mkdtemp(prefix=f"rsi_cand_{run_token}_{cand_id}_"))
            created_temp_dirs.append(temp_dir)
            rc_add, _, add_err = _run_git(
                resolved_root,
                ["worktree", "add", "--detach", str(wt_path), base_sha],
                timeout=60.0,
            )
            if rc_add == 0 or wt_path.exists():
                created_worktrees.append(wt_path)
            if rc_add != 0:
                candidates.append({
                    "id": cand_id,
                    "worktree": str(wt_path),
                    "challenger_exit": 127,
                    "oracle_exit": None,
                    "diff_lines": 0,
                    "elapsed_s": 0.0,
                    "eligible": False,
                    "severity_counts": _default_severity_counts(),
                    "error": f"worktree_add_failed: {add_err.strip()}",
                })
                continue
            cand_entries.append((cand_id, wt_path, temp_dir))

        runner = _run_candidate_hook if _run_candidate_hook is not None else _execute_candidate
        for cand_id, wt_path, temp_dir in cand_entries:
            prompt = _build_challenger_prompt(report, cand_id, base_sha)
            result = runner(
                cand_id=cand_id,
                repo_root=resolved_root,
                wt_path=wt_path,
                base_sha=base_sha,
                temp_dir=temp_dir,
                oracle_cmd=oracle_cmd,
                challenger_cmd=challenger_cmd,
                timeout=timeout,
                prompt=prompt,
            )
            candidates.append(result)
            if result.get("eligible") and wt_path.exists():
                patch_text = _capture_candidate_patch(wt_path, base_sha=base_sha)
                patches_by_id[cand_id] = patch_text
    finally:
        leaked_worktrees, leaked_refs, cleanup_errors = _cleanup()
        if is_main:
            for sig, handler in prev_handlers.items():
                try:
                    signal.signal(sig, handler)
                except (ValueError, OSError):
                    pass

    eligible = [
        c for c in candidates
        if c.get("eligible")
        and c.get("error") is None
        and c.get("challenger_exit") == 0
        and c.get("oracle_exit") == 0
        and (c.get("diff_lines") or 0) > 0
    ]
    eligible.sort(key=lambda c: (c["diff_lines"], c["elapsed_s"], c["id"]))

    has_infra_or_receipt_error = any(
        (c.get("error") is not None and c.get("error") != "empty_diff")
        or c.get("oracle_exit") in (124, 127)
        for c in candidates
    )

    if has_infra_or_receipt_error:
        winner_id: str | None = None
        verdict = "error"
    elif eligible:
        winner_id = eligible[0]["id"]
        verdict = "winner"
    else:
        winner_id = None
        verdict = "no_winner"

    cleanup_verified = (
        len(cleanup_errors) == 0
        and _is_int(leaked_worktrees)
        and leaked_worktrees == 0
        and _is_int(leaked_refs)
        and leaked_refs == 0
    )
    if not cleanup_verified:
        verdict = "error"
        winner_id = None

    winner_patch: str | None = None
    winner_patch_path: str | None = None
    winner_patch_sha256: str | None = None
    if verdict == "winner" and winner_id is not None and cleanup_verified:
        captured = patches_by_id.get(winner_id)
        if captured is not None:
            winner_patch = captured
            patch_dir = Path(tempfile.mkdtemp(prefix=f"rsi_winner_{run_token}_"))
            patch_file = patch_dir / f"{winner_id}.diff"
            patch_file.write_text(winner_patch, encoding="utf-8", newline="\n")
            winner_patch_path = str(patch_file)
            winner_patch_sha256 = hashlib.sha256(winner_patch.encode("utf-8")).hexdigest()

    return {
        "enabled": True,
        "mode": mode,
        "model": model,
        "effort": "xhigh",
        "k": k,
        "base_sha": base_sha,
        "oracle_cmd": oracle_cmd,
        "candidates": candidates,
        "winner_id": winner_id,
        "verdict": verdict,
        "cleanup_verified": cleanup_verified,
        "cleanup_errors": cleanup_errors,
        "leaked_worktrees": leaked_worktrees,
        "leaked_refs": leaked_refs,
        "winner_patch": winner_patch,
        "winner_patch_path": winner_patch_path,
        "winner_patch_sha256": winner_patch_sha256,
    }


_FULL_TEST_PATH_RE = re.compile(r"tests[/\\]test_[A-Za-z0-9_]+\.py", re.IGNORECASE)
_BASE_TEST_FILE_RE = re.compile(r"\btest_[A-Za-z0-9_]+\.py\b", re.IGNORECASE)
_FULL_MATRIX_CMD_RE = re.compile(r"\bpytest\b(?:[^\n\"']*\s)tests(?=\s|$|[\"'])", re.IGNORECASE)
_TEST_COVERAGE_KEYS: frozenset[str] = frozenset({
    "tests",
    "tested_files",
    "verification",
    "verification_commands",
    "commands",
    "checks",
    "pytest_targets",
    "test_receipts",
    "receipts",
    "full_matrix_passed",
})
_COUNTERFACTUAL_MISSED_TEST_PRS: tuple[dict[str, str], ...] = (
    {"pr": "#279", "file": "scripts/org_bus.py"},
    {"pr": "#280", "file": "scripts/fractalpus_cli.py"},
    {"pr": "#287", "file": "hooks/fractal_topology_guard.py"},
)


def _parse_iso_utc(raw: str | None) -> _dt.datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return dt.astimezone(_dt.timezone.utc)
    except ValueError:
        return None


_FILE_HASH_CACHE: dict[tuple[str, int, int], str] = {}


def _file_ast_or_sha_hash(path: Path) -> str:
    try:
        resolved = os.path.normcase(os.path.abspath(str(path)))
        st = os.stat(resolved)
    except OSError:
        return ""
    if not stat.S_ISREG(st.st_mode):
        return ""
    cache_key = (resolved, st.st_mtime_ns, st.st_size)
    cached = _FILE_HASH_CACHE.get(cache_key)
    if cached is not None:
        return cached
    digest = ""
    if graveyard_graph is not None and hasattr(graveyard_graph, "compute_ast_hash"):
        try:
            digest = str(graveyard_graph.compute_ast_hash(path))
        except Exception:
            digest = ""
    if not digest:
        try:
            digest = hashlib.sha256(Path(resolved).read_bytes()).hexdigest()
        except OSError:
            return ""
    _FILE_HASH_CACHE[cache_key] = digest
    return digest


def _is_test_coverage_key(key: str) -> bool:
    low = key.strip().lower()
    if low in _TEST_COVERAGE_KEYS:
        return True
    return any(tok in low for tok in ("test", "pytest", "verif", "command", "check", "receipt"))


def _extract_covered_tests(
    tested_files: list[str] | None,
    done_paths: list[Path | str] | None,
) -> tuple[set[str], set[str], bool]:
    covered_display: set[str] = set()
    covered_basenames: set[str] = set()
    full_matrix_covered = False

    def _scan_text(text: str) -> None:
        nonlocal full_matrix_covered
        cleaned = str(text or "").strip()
        if not cleaned:
            return
        norm_direct = cleaned.replace("\\", "/").lstrip("./").rstrip("/")
        if norm_direct == "tests":
            full_matrix_covered = True
            covered_display.add("tests")
        if _FULL_MATRIX_CMD_RE.search(cleaned):
            full_matrix_covered = True
            covered_display.add("tests")
        for m in _FULL_TEST_PATH_RE.finditer(cleaned):
            p = m.group(0).replace("\\", "/")
            covered_display.add(p)
            covered_basenames.add(Path(p).name.lower())
        for m in _BASE_TEST_FILE_RE.finditer(cleaned):
            base = m.group(0)
            covered_display.add(f"tests/{base}")
            covered_basenames.add(base.lower())
        if norm_direct.endswith(".py") and Path(norm_direct).name.lower().startswith("test_"):
            covered_display.add(norm_direct)
            covered_basenames.add(Path(norm_direct).name.lower())

    def _scan_value(val: Any) -> None:
        if isinstance(val, str):
            _scan_text(val)
        elif isinstance(val, list):
            for item in val:
                _scan_value(item)
        elif isinstance(val, dict):
            for k, v in val.items():
                ks = str(k)
                if ks.strip().lower() == "full_matrix_passed" and v is True:
                    nonlocal full_matrix_covered
                    full_matrix_covered = True
                    covered_display.add("tests")
                elif _is_test_coverage_key(ks):
                    _scan_value(v)
                elif isinstance(v, (dict, list)):
                    _scan_value(v)

    for raw in tested_files or []:
        _scan_text(raw)

    for dp in done_paths or []:
        p = Path(dp)
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            for k, v in data.items():
                ks = str(k)
                if ks.strip().lower() == "full_matrix_passed" and v is True:
                    full_matrix_covered = True
                    covered_display.add("tests")
                elif _is_test_coverage_key(ks):
                    _scan_value(v)

    return covered_display, covered_basenames, full_matrix_covered


def guard_impacted_test_coverage(
    changed_files: list[str],
    *,
    repo_root: Path | str,
    done_paths: list[Path | str] | None = None,
    tested_files: list[str] | None = None,
) -> dict[str, Any]:
    """Verify every ci_router-impacted test target is covered by tested_files or DONE receipts."""
    t0 = time.perf_counter()
    sel = ci_router.select_impacted_tests(repo_root, list(changed_files))
    impacted_tests = list(sel.get("pytest_targets") or [])
    covered_display, covered_basenames, full_matrix_covered = _extract_covered_tests(
        tested_files, done_paths
    )
    covered_norm_lower = {c.replace("\\", "/").lstrip("./").rstrip("/").lower() for c in covered_display}

    missing_tests: list[str] = []
    for target in impacted_tests:
        norm_t = str(target).replace("\\", "/").lstrip("./").rstrip("/")
        if norm_t == "tests":
            if not full_matrix_covered:
                missing_tests.append(target)
        else:
            base_t = Path(norm_t).name.lower()
            if not full_matrix_covered and norm_t.lower() not in covered_norm_lower and base_t not in covered_basenames:
                missing_tests.append(target)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "guard_id": "guard_impacted_test_coverage",
        "name": "guard_impacted_test_coverage",
        "mast_code": "FM-3.3",
        "passed": len(missing_tests) == 0,
        "impacted_tests": impacted_tests,
        "covered_tests": sorted(covered_display),
        "missing_tests": missing_tests,
        "full_matrix_required": bool(sel.get("full_matrix_required", False)),
        "elapsed_ms": elapsed_ms,
        "reason": (
            f"Missing impacted test coverage: {', '.join(missing_tests)}"
            if missing_tests
            else "All impacted tests covered."
        ),
    }


def _extract_wave_records(wave_data: Any) -> list[dict[str, Any]]:
    if isinstance(wave_data, list):
        return [r for r in wave_data if isinstance(r, dict)]
    if isinstance(wave_data, dict):
        for key in ("records", "lanes", "conversations", "shifts", "entries"):
            val = wave_data.get(key)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, dict)]
        return [wave_data]
    return []


def guard_no_coordinator_serial_churn(
    records: list[dict[str, Any]] | dict[str, Any],
    *,
    step_threshold: int = 30,
    max_children: int = 1,
) -> dict[str, Any]:
    """Fail if any non-sniper L0/L1/L2 coordinator exceeds step_threshold with <= max_children."""
    t0 = time.perf_counter()
    recs = _extract_wave_records(records)
    _by_cid, children_by_parent = _build_parent_children_graph(recs)
    violations: list[dict[str, Any]] = []

    for entry in recs:
        level = _extract_record_level(entry)
        if level not in ("L0", "L1", "L2"):
            continue
        if _is_sniper_record(entry):
            continue
        steps = _extract_record_steps(entry)
        if steps is None or steps <= step_threshold:
            continue
        explicit_children = _extract_explicit_child_count(entry)
        cid = _extract_cid(entry)
        inferred_children = len(children_by_parent[cid]) if cid and cid in children_by_parent else None
        is_coord = _is_coordinator_role_or_slot(entry)
        if explicit_children is not None:
            child_count = explicit_children
            eligible = True
        elif inferred_children is not None:
            child_count = inferred_children
            eligible = True
        elif is_coord:
            child_count = 0
            eligible = True
        else:
            eligible = False
            child_count = 0
        if eligible and child_count <= max_children:
            wasted = _extract_wall_sec_wasted_churn(entry, steps)
            slot = str(entry.get("slot") or entry.get("name") or cid or "unknown")
            violations.append({
                "slot": slot,
                "level": level,
                "steps": steps,
                "child_count": child_count,
                "wall_sec_wasted": wasted,
                "reason": (
                    f"{slot} ({level}) spent {steps} steps (>{step_threshold}) "
                    f"with only {child_count} child(ren) (<={max_children})."
                ),
            })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "guard_id": "guard_no_coordinator_serial_churn",
        "name": "guard_no_coordinator_serial_churn",
        "mast_code": _ANTI_SERIAL_MAST_CODE,
        "passed": len(violations) == 0,
        "elapsed_ms": elapsed_ms,
        "violations": violations,
        "reason": (
            f"Detected {len(violations)} serial coordinator churn violation(s)."
            if violations
            else "No serial coordinator churn detected."
        ),
    }


def guard_min_fanout_or_sniper(
    wave: dict[str, Any] | list[dict[str, Any]],
    *,
    max_launch_spread_sec: float = 120.0,
) -> dict[str, Any]:
    """Fail on hollow 1->1->1 chains, sequential launch stagger > threshold, or single-lane non-sniper waves."""
    t0 = time.perf_counter()
    recs = _extract_wave_records(wave)
    _by_cid, children_by_parent = _build_parent_children_graph(recs)
    violations: list[dict[str, Any]] = []

    # 1. Explicit hollow_chain / chain_shape on wave container
    if isinstance(wave, dict):
        if wave.get("hollow_chain") is True or str(wave.get("chain_shape") or "").strip() == "1->1->1":
            wasted = _safe_float(wave.get("wall_sec_wasted"))
            violations.append({
                "kind": "hollow_single_child_chain",
                "wall_sec_wasted": round(wasted, 3) if wasted is not None and wasted > 0.0 else 180.0,
                "reason": "Wave declares hollow width-1 chain (1->1->1).",
            })
        for key in ("launch_spread_sec", "launch_stagger_sec"):
            val = _safe_float(wave.get(key))
            if val is not None and val > max_launch_spread_sec:
                violations.append({
                    "kind": "sequential_launch_stagger",
                    "launch_spread_sec": round(val, 3),
                    "wall_sec_wasted": round(val, 3),
                    "reason": f"Wave launch spread {round(val, 1)}s exceeds {max_launch_spread_sec}s.",
                })
                break

    # 2. Graph/nested/record-level hollow chains
    for hit in _detect_hollow_chains(recs, children_by_parent):
        violations.append({
            "kind": "hollow_single_child_chain",
            "slot": hit["slot"],
            "wall_sec_wasted": hit["wall_sec_wasted"],
            "reason": f"Hollow chain at {hit['slot']}: {hit['reason']}.",
        })

    # 3. Timestamp spread across >= 2 non-sniper lanes
    non_sniper_recs = [r for r in recs if not _is_sniper_record(r)]
    ts_list = [ts for ts in (_extract_launch_ts(r) for r in non_sniper_recs) if ts is not None]
    already_staggered = any(v.get("kind") == "sequential_launch_stagger" for v in violations)
    if not already_staggered and len(ts_list) >= 2:
        spread = (max(ts_list) - min(ts_list)).total_seconds()
        if spread > max_launch_spread_sec:
            violations.append({
                "kind": "sequential_launch_stagger",
                "launch_spread_sec": round(spread, 3),
                "wall_sec_wasted": round(spread, 3),
                "reason": f"Non-sniper lane launch spread {round(spread, 1)}s exceeds {max_launch_spread_sec}s.",
            })

    # 4. Single non-sniper lane with no fan-out
    if len(recs) == 1 and len(non_sniper_recs) == 1:
        sole = non_sniper_recs[0]
        child_cnt = _extract_explicit_child_count(sole)
        if child_cnt is None or child_cnt < 2:
            # Skip if this is just a top-level wrapper dict without lane semantics
            has_lane_identity = bool(
                _extract_record_level(sole)
                or sole.get("slot")
                or sole.get("role")
                or _extract_cid(sole)
            )
            if has_lane_identity and not any(v.get("kind") == "hollow_single_child_chain" for v in violations):
                slot = str(sole.get("slot") or sole.get("name") or _extract_cid(sole) or "unknown")
                violations.append({
                    "kind": "single_lane_non_sniper",
                    "slot": slot,
                    "wall_sec_wasted": 120.0,
                    "reason": f"Single non-sniper lane '{slot}' has no parallel fan-out (width < 2).",
                })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "guard_id": "guard_min_fanout_or_sniper",
        "name": "guard_min_fanout_or_sniper",
        "mast_code": _ANTI_SERIAL_MAST_CODE,
        "passed": len(violations) == 0,
        "elapsed_ms": elapsed_ms,
        "violations": violations,
        "reason": (
            f"Detected {len(violations)} fan-out / launch stagger violation(s)."
            if violations
            else "Wave meets minimum fan-out or sniper criteria."
        ),
    }


def guard_l3_atomic_fanout(
    records: list[dict[str, Any]] | dict[str, Any],
    *,
    min_files: int = 3,
) -> dict[str, Any]:
    """Fail if a non-sniper L3 builder touches >= min_files with 0 subagents spawned."""
    t0 = time.perf_counter()
    recs = _extract_wave_records(records)
    violations: list[dict[str, Any]] = []

    for entry in recs:
        if _extract_record_level(entry) != "L3":
            continue
        if _is_sniper_record(entry):
            continue
        sub_cnt = _extract_l3_subagents_count(entry)
        if sub_cnt != 0:
            continue
        status_raw = str(entry.get("status") or "").strip().lower()
        if status_raw and status_raw not in _VALID_DONE_STATUSES:
            continue
        touched = _extract_touched_files_count(entry)
        if touched < min_files:
            continue
        explicit_wasted = _safe_float(entry.get("wall_sec_wasted"))
        wasted = round(explicit_wasted, 3) if explicit_wasted is not None and explicit_wasted > 0.0 else round(float(touched) * 45.0, 3)
        slot = str(entry.get("slot") or entry.get("name") or _extract_cid(entry) or "unknown")
        violations.append({
            "slot": slot,
            "level": "L3",
            "touched_files_count": touched,
            "l3_subagents_count": 0,
            "wall_sec_wasted": wasted,
            "reason": (
                f"L3 builder '{slot}' touched {touched} files (>={min_files}) "
                f"with 0 subagents spawned."
            ),
        })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "guard_id": "guard_l3_atomic_fanout",
        "name": "guard_l3_atomic_fanout",
        "mast_code": _ANTI_SERIAL_MAST_CODE,
        "passed": len(violations) == 0,
        "elapsed_ms": elapsed_ms,
        "violations": violations,
        "reason": (
            f"Detected {len(violations)} L3 zero-subagent fan-out violation(s)."
            if violations
            else "All multi-file L3 builders used subagent fan-out."
        ),
    }


def compile_wave_guards(
    *,
    repo_root: Path | str | None = None,
    repo_scope: str = "",
    ttl_days: int = 30,
    now_utc: str | None = None,
) -> list[dict[str, Any]]:
    """Compile the 3 built-in deterministic anti-serial pre-closeout wave guards."""
    now_dt = _parse_iso_utc(now_utc) or _dt.datetime.now(_dt.timezone.utc)
    expires_utc = (now_dt + _dt.timedelta(days=max(1, int(ttl_days)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    root = Path(repo_root).resolve() if repo_root else _resolve_repo_root(None)
    eff_scope = repo_scope.strip() if repo_scope and repo_scope.strip() else root.name
    rsi_propose_hash = _file_ast_or_sha_hash(root / "scripts" / "rsi_propose.py")

    specs = (
        (
            "guard_no_coordinator_serial_churn",
            "Block non-sniper L0/L1/L2 coordinators spending >30 steps with <=1 child.",
        ),
        (
            "guard_min_fanout_or_sniper",
            "Block hollow 1->1->1 chains, single non-sniper lanes, and launch stagger >120s.",
        ),
        (
            "guard_l3_atomic_fanout",
            "Block non-sniper L3 builders touching >=3 files with 0 subagents spawned.",
        ),
    )
    return [
        {
            "guard_id": gid,
            "name": gid,
            "mast_code": _ANTI_SERIAL_MAST_CODE,
            "category": _ANTI_SERIAL_CATEGORY,
            "repo_scope": eff_scope,
            "target_path": "scripts/rsi_propose.py",
            "target_ast_hash": rsi_propose_hash,
            "reason": reason,
            "expires_utc": expires_utc,
            "e_value": 1.0,
            "quarantined": False,
            "status": "active",
            "check_type": "antiserial_wave_guard",
        }
        for gid, reason in specs
    ]


def _parse_valid_e_value(raw_e: Any) -> float | None:
    """Parse a guard/scar e_value strictly. Returns None (fail-closed) when invalid."""
    if raw_e is None or isinstance(raw_e, bool):
        return None
    try:
        val = float(raw_e)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0.0:
        return None
    return val


def run_wave_guards(
    wave_data: dict[str, Any] | list[dict[str, Any]],
    *,
    guards: list[dict[str, Any]] | None = None,
    repo_root: Path | str | None = None,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Execute active compiled anti-serial pre-closeout wave guards against wave_data."""
    t0 = time.perf_counter()
    if guards is None:
        root = Path(repo_root).resolve() if repo_root else _resolve_repo_root(None)
        eff_guards = compile_wave_guards(repo_root=root, now_utc=now_utc)
    else:
        eff_guards = list(guards)
    now_dt = _parse_iso_utc(now_utc) or _dt.datetime.now(_dt.timezone.utc)

    dispatch: dict[str, Any] = {
        "guard_no_coordinator_serial_churn": guard_no_coordinator_serial_churn,
        "guard_min_fanout_or_sniper": guard_min_fanout_or_sniper,
        "guard_l3_atomic_fanout": guard_l3_atomic_fanout,
    }

    guards_evaluated = 0
    guards_quarantined = 0
    guards_expired = 0
    results: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []

    for g in eff_guards:
        if not isinstance(g, dict):
            continue
        e_val = _parse_valid_e_value(g.get("e_value"))

        is_quarantined = (
            bool(g.get("quarantined"))
            or str(g.get("status") or "").strip().lower() == "quarantined"
            or e_val is None
            or e_val >= 20.0
        )
        if is_quarantined:
            guards_quarantined += 1
            continue

        exp_dt = _parse_iso_utc(g.get("expires_utc"))
        if exp_dt is not None and exp_dt < now_dt:
            guards_expired += 1
            continue

        gid = str(g.get("guard_id") or g.get("name") or "guard_unknown")
        fn = dispatch.get(gid)
        if fn is None:
            continue
        guards_evaluated += 1
        res = fn(wave_data)
        results.append(res)
        if not res.get("passed"):
            for v in res.get("violations") or []:
                violations.append({
                    "guard_id": gid,
                    "mast_code": res.get("mast_code", _ANTI_SERIAL_MAST_CODE),
                    **(v if isinstance(v, dict) else {"reason": str(v)}),
                })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "passed": len(violations) == 0,
        "elapsed_ms": elapsed_ms,
        "guards_evaluated": guards_evaluated,
        "guards_quarantined": guards_quarantined,
        "guards_expired": guards_expired,
        "violations": violations,
        "results": results,
    }


def compile_code_guards(
    findings: list[dict[str, Any]] | None = None,
    *,
    repo_root: Path | str | None = None,
    repo_scope: str = "",
    ttl_days: int = 30,
    now_utc: str | None = None,
    include_wave_guards: bool = False,
) -> list[dict[str, Any]]:
    """Compile recurring RSI findings into deterministic provenance-bearing code guards."""
    now_dt = _parse_iso_utc(now_utc) or _dt.datetime.now(_dt.timezone.utc)
    expires_utc = (now_dt + _dt.timedelta(days=max(1, int(ttl_days)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    root = Path(repo_root).resolve() if repo_root else _resolve_repo_root(None)
    eff_scope = repo_scope.strip() if repo_scope and repo_scope.strip() else root.name
    ci_router_hash = _file_ast_or_sha_hash(root / "scripts" / "ci_router.py")
    rsi_propose_hash = _file_ast_or_sha_hash(root / "scripts" / "rsi_propose.py")

    guards: list[dict[str, Any]] = [
        {
            "guard_id": "guard_impacted_test_coverage",
            "name": "guard_impacted_test_coverage",
            "mast_code": "FM-3.3",
            "category": "INCOMPLETE_VERIFICATION",
            "repo_scope": eff_scope,
            "target_path": "scripts/ci_router.py",
            "target_ast_hash": ci_router_hash,
            "reason": "Built-in pre-push guard preventing missed impacted tests (e.g. #279/#280/#287).",
            "expires_utc": expires_utc,
            "e_value": 1.0,
            "quarantined": False,
            "status": "active",
            "check_type": "impacted_test_coverage",
            "frequency": 1,
        }
    ]

    seen_keys: set[tuple[str, str]] = set()
    seen_guard_ids: set[str] = {"guard_impacted_test_coverage"}
    for finding in findings or []:
        if not isinstance(finding, dict):
            continue
        mast_code = str(finding.get("mast_code") or "FM-1.1").strip().upper()
        if mast_code not in MAST_CODES:
            mast_code = "FM-1.1"
        category = str(finding.get("category") or "STALL_OR_REPEATED_ERROR").strip().upper()
        signature = str(finding.get("signature") or category).strip()
        dedup_key = (mast_code, signature.lower())
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        raw_slug = _SLUG_RE.sub("-", f"{mast_code}_{signature}".lower()).strip("-")
        guard_slug = _slugify(f"{mast_code}_{signature}", max_len=48).replace("-", "_")
        guard_id = f"guard_{guard_slug}"
        if len(raw_slug) > 48 or guard_id in seen_guard_ids:
            sig_hash = _stable_hash8(f"{mast_code}:{signature.lower()}")
            guard_id = f"guard_{guard_slug[:39].rstrip('_')}_{sig_hash}"
        seen_guard_ids.add(guard_id)
        target_path = str(finding.get("target_path") or "scripts/rsi_propose.py").strip()
        target_hash = (
            _file_ast_or_sha_hash(root / target_path)
            if (root / target_path).is_file()
            else rsi_propose_hash
        )
        freq = finding.get("frequency", 1)
        freq_int = int(freq) if _is_int(freq) or (isinstance(freq, float) and freq.is_integer()) else 1
        title = _short_text(str(finding.get("title") or signature), 140)
        reason = _short_text(
            str(finding.get("reason") or finding.get("remediation") or f"Compiled from {title} ({freq_int}x)."),
            240,
        )
        guards.append({
            "guard_id": guard_id,
            "name": guard_id,
            "mast_code": mast_code,
            "category": category,
            "signature": signature,
            "repo_scope": eff_scope,
            "target_path": target_path,
            "target_ast_hash": target_hash,
            "reason": reason,
            "expires_utc": expires_utc,
            "e_value": 1.0,
            "quarantined": False,
            "status": "active",
            "check_type": "advisory_pattern",
            "frequency": max(1, freq_int),
        })

    if include_wave_guards:
        for wg in compile_wave_guards(
            repo_root=root,
            repo_scope=eff_scope,
            ttl_days=ttl_days,
            now_utc=now_utc,
        ):
            if wg["guard_id"] not in seen_guard_ids:
                seen_guard_ids.add(wg["guard_id"])
                guards.append(wg)

    return guards


def run_prepush_guards(
    changed_files: list[str],
    *,
    repo_root: Path | str | None = None,
    done_paths: list[Path | str] | None = None,
    tested_files: list[str] | None = None,
    guards: list[dict[str, Any]] | None = None,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Execute active compiled code guards against changed files and optional DONE/test receipts."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve() if repo_root else _resolve_repo_root(None)
    eff_guards = compile_code_guards([], repo_root=root, now_utc=now_utc) if guards is None else list(guards)
    now_dt = _parse_iso_utc(now_utc) or _dt.datetime.now(_dt.timezone.utc)

    guards_evaluated = 0
    guards_quarantined = 0
    guards_expired = 0
    results: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    impacted_tests: list[str] = []

    for g in eff_guards:
        if not isinstance(g, dict):
            continue
        e_val = _parse_valid_e_value(g.get("e_value"))

        is_quarantined = (
            bool(g.get("quarantined"))
            or str(g.get("status") or "").strip().lower() == "quarantined"
            or e_val is None
            or e_val >= 20.0
        )
        if is_quarantined:
            guards_quarantined += 1
            continue

        exp_dt = _parse_iso_utc(g.get("expires_utc"))
        if exp_dt is not None and exp_dt < now_dt:
            guards_expired += 1
            continue

        guards_evaluated += 1
        gid = str(g.get("guard_id") or g.get("name") or "guard_unknown")
        check_type = str(g.get("check_type") or "")
        if gid == "guard_impacted_test_coverage" or check_type == "impacted_test_coverage":
            res = guard_impacted_test_coverage(
                changed_files,
                repo_root=root,
                done_paths=done_paths,
                tested_files=tested_files,
            )
            impacted_tests = list(res.get("impacted_tests") or [])
        else:
            gt0 = time.perf_counter()
            res = {
                "guard_id": gid,
                "name": str(g.get("name") or gid),
                "mast_code": str(g.get("mast_code") or "FM-1.1"),
                "passed": True,
                "elapsed_ms": round((time.perf_counter() - gt0) * 1000.0, 3),
                "reason": f"Advisory compiled guard active: {g.get('reason') or gid}",
            }

        results.append(res)
        if not res.get("passed"):
            violations.append({
                "guard_id": res.get("guard_id", gid),
                "mast_code": res.get("mast_code", ""),
                "reason": res.get("reason", ""),
                "missing_tests": list(res.get("missing_tests") or []),
            })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "passed": len(violations) == 0,
        "elapsed_ms": elapsed_ms,
        "guards_evaluated": guards_evaluated,
        "guards_quarantined": guards_quarantined,
        "guards_expired": guards_expired,
        "violations": violations,
        "results": results,
        "impacted_tests": impacted_tests,
    }


def harvest_friction_runs(
    ops_runs_dirs: list[Path | str],
    *,
    repo_root: Path | str | None = None,
    out_receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    """Mine real ops runs directories, compile code guards, and run counterfactual PR replays."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve() if repo_root else _resolve_repo_root(None)
    warnings: list[str] = []
    mast_counts: collections.Counter[str] = collections.Counter()
    sig_counts: collections.Counter[str] = collections.Counter()
    sig_meta: dict[str, dict[str, Any]] = {}
    total_events = 0
    total_wall_sec_wasted = 0.0
    anti_serial_events_count = 0

    for raw_dir in ops_runs_dirs:
        d = Path(raw_dir)
        if not d.exists() or not d.is_dir():
            warnings.append(f"ops_runs_dir_missing: {d}")
            continue
        mined = mine_ops_dir(d)
        events = list(mined.get("events") or [])
        total_events += len(events)
        for w in mined.get("warnings") or []:
            warnings.append(str(w))
        for ev in events:
            mc = str(ev.get("mast_code") or "FM-1.1")
            cat = str(ev.get("category") or "STALL_OR_REPEATED_ERROR")
            sig = str(ev.get("signature") or "unknown")
            sev = str(ev.get("severity") or "P1")
            wasted = float(ev.get("wall_sec_wasted") or 0.0)
            total_wall_sec_wasted += wasted
            if mc == _ANTI_SERIAL_MAST_CODE or cat == _ANTI_SERIAL_CATEGORY:
                anti_serial_events_count += 1
            mast_counts[mc] += 1
            sig_counts[sig] += 1
            if sig not in sig_meta:
                sig_meta[sig] = {
                    "mast_code": mc,
                    "category": cat,
                    "signature": sig,
                    "severity": sev,
                    "title": str(ev.get("title") or sig),
                    "receipt": str(ev.get("receipt") or ""),
                    "wall_sec_wasted": 0.0,
                }
            sig_meta[sig]["wall_sec_wasted"] = round(float(sig_meta[sig]["wall_sec_wasted"]) + wasted, 3)
            if sev == "P0":
                sig_meta[sig]["severity"] = "P0"

    recurring_signatures: list[dict[str, Any]] = []
    for sig, freq in sig_counts.items():
        meta = sig_meta[sig]
        entry = {
            **meta,
            "frequency": freq,
            "reason": f"Observed {freq}x across harvested ops runs: {meta['title']}",
        }
        recurring_signatures.append(entry)
    recurring_signatures.sort(key=_finding_rank_key)
    findings: list[dict[str, Any]] = list(recurring_signatures)

    compiled_guards = compile_code_guards(findings, repo_root=root)
    compiled_wave_guards = compile_wave_guards(repo_root=root)
    wave_guard_ids = [g["guard_id"] for g in compiled_wave_guards]

    counterfactual_replays: list[dict[str, Any]] = []
    for case in _COUNTERFACTUAL_MISSED_TEST_PRS:
        changed = [case["file"]]
        res = run_prepush_guards(
            changed,
            repo_root=root,
            done_paths=None,
            tested_files=[],
            guards=compiled_guards,
        )
        missing_tests: list[str] = []
        for v in res.get("violations") or []:
            for mt in v.get("missing_tests") or []:
                if mt not in missing_tests:
                    missing_tests.append(mt)
        counterfactual_replays.append({
            "pr": case["pr"],
            "changed_files": changed,
            "would_bounce": not bool(res.get("passed")),
            "elapsed_ms": res["elapsed_ms"],
            "under_50ms": res["elapsed_ms"] < 50.0,
            "impacted_tests": res["impacted_tests"],
            "missing_tests": missing_tests,
            "violations_count": len(res["violations"]),
        })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    receipt: dict[str, Any] = {
        "schema_version": "1.0",
        "generated_utc": _utc_now_iso(),
        "ops_runs_dirs": [str(Path(d)) for d in ops_runs_dirs],
        "total_events": total_events,
        "mast_buckets": dict(sorted(mast_counts.items())),
        "recurring_signatures": recurring_signatures,
        "compiled_guards_count": len(compiled_guards),
        "compiled_guards": compiled_guards,
        "compiled_wave_guards": compiled_wave_guards,
        "wave_guard_ids": wave_guard_ids,
        "total_wall_sec_wasted": round(total_wall_sec_wasted, 3),
        "anti_serial_events_count": anti_serial_events_count,
        "counterfactual_replays": counterfactual_replays,
        "all_under_50ms": all(r["under_50ms"] for r in counterfactual_replays),
        "all_would_bounce": all(r["would_bounce"] for r in counterfactual_replays),
        "elapsed_ms": elapsed_ms,
        "warnings": warnings,
    }
    if out_receipt_path:
        _atomic_write_text(Path(out_receipt_path), json.dumps(receipt, indent=2) + "\n")
    return receipt


def get_compiled_guards_vitals(
    repo_root: Path | str | None = None,
    *,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Summarize active, quarantined, and expired compiled guards and graveyard scars."""
    root = Path(repo_root).resolve() if repo_root else _resolve_repo_root(None)
    now_dt = _parse_iso_utc(now_utc) or _dt.datetime.now(_dt.timezone.utc)
    built_in = compile_code_guards([], repo_root=root, now_utc=now_utc)

    active_count = 0
    quarantined_count = 0
    expired_count = 0

    for g in built_in:
        exp_dt = _parse_iso_utc(g.get("expires_utc") or g.get("valid_to"))
        e_val = _parse_valid_e_value(g.get("e_value"))
        st_v1 = str(g.get("status") or "").strip().lower()
        st_v2 = str(g.get("antibody_state") or "").strip().lower()
        if (
            bool(g.get("quarantined"))
            or st_v1 == "quarantined"
            or st_v2 == "quarantined"
            or e_val is None
            or e_val >= 20.0
        ):
            quarantined_count += 1
        elif bool(g.get("superseded_by")) or (exp_dt is not None and exp_dt < now_dt):
            expired_count += 1
        else:
            active_count += 1

    gy_path = root / ".ops" / "graveyard.jsonl"
    if gy_path.is_file() and graveyard_graph is not None and hasattr(graveyard_graph, "_materialize_graveyard_scars"):
        try:
            scars = graveyard_graph._materialize_graveyard_scars(gy_path)
            for scar in scars:
                st_v1 = str(scar.get("status") or "").strip().lower()
                st_v2 = str(scar.get("antibody_state") or "").strip().lower()
                st = st_v2 or st_v1 or "active"
                e_val = _parse_valid_e_value(scar.get("e_value"))
                exp_dt = _parse_iso_utc(scar.get("expires_utc") or scar.get("valid_to"))
                superseded = bool(scar.get("superseded_by"))
                _ = scar.get("trigger_matcher")  # v2.0 compatible optional field
                if (
                    bool(scar.get("quarantined"))
                    or st == "quarantined"
                    or st_v1 == "quarantined"
                    or e_val is None
                    or e_val >= 20.0
                ):
                    quarantined_count += 1
                elif superseded or (exp_dt is not None and exp_dt < now_dt):
                    expired_count += 1
                elif st == "active":
                    active_count += 1
        except Exception:
            pass

    return {
        "status": "healthy" if active_count >= 1 else "degraded",
        "active_count": active_count,
        "quarantined_count": quarantined_count,
        "expired_count": expired_count,
        "built_in_guards": ["guard_impacted_test_coverage"],
        "built_in_wave_guards": list(_BUILT_IN_WAVE_GUARD_IDS),
        "wave_guards_count": len(_BUILT_IN_WAVE_GUARD_IDS),
        "detail": f"{active_count} active, {quarantined_count} quarantined, {expired_count} expired",
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Deterministic post-wave RSI forensics miner and disjoint wave-plan proposer.",
    )
    p.add_argument("--ops-dir", default="", help="Path to ops directory to mine recursively.")
    p.add_argument("--out-plan", default="", help="Optional output path for next_wave_plan.json.")
    p.add_argument("--out-md", default="", help="Optional output path for Markdown executive brief.")
    p.add_argument("--out-scars", default="", help="Optional output path for candidate scars JSONL.")
    p.add_argument("--min-frequency", type=int, default=1, help="Minimum finding frequency (default: 1).")
    p.add_argument("--repo", default="", help="Target owner/repo for generated wave plan.")
    p.add_argument("--json", action="store_true", help="Print full structured JSON report to stdout.")
    p.add_argument("--summary", action="store_true", help="Emit compact single-line summary output.")
    p.add_argument("--self-test", action="store_true", help="Run standalone synthetic self-test and exit 0.")
    p.add_argument(
        "--astra-borax-hunt",
        action="store_true",
        help="Enable cross-harness counterexample/mutant hunt and challenger tournament.",
    )
    p.add_argument(
        "--mode",
        choices=("report", "challenger"),
        default="report",
        help="Execution mode ('challenger' implies --astra-borax-hunt).",
    )
    p.add_argument("--challenger-k", type=int, default=2, help="Number of challenger worktree candidates (default: 2).")
    p.add_argument("--oracle-cmd", default="", help="Executable oracle command run inside each candidate worktree.")
    p.add_argument("--challenger-cmd", default="", help="Optional challenger command override for offline/CI stubs.")
    p.add_argument("--worktree-root", default="", help="Optional directory root for disposable challenger worktrees.")
    p.add_argument("--timeout", type=float, default=300.0, help="Per-command timeout in seconds (default: 300.0).")
    p.add_argument("--repo-root", default="", help="Optional git repository root for worktrees and script resolution.")
    p.add_argument("--run-guards", action="store_true", help="Run compiled pre-push code guards and exit 0/1.")
    p.add_argument("--run-wave-guards", action="store_true", help="Run compiled anti-serial pre-closeout wave guards and exit 0/1.")
    p.add_argument("--wave-file", default="", help="Path to wave JSON file for --run-wave-guards.")
    p.add_argument("--changed-files", nargs="*", default=[], help="Changed repo-relative files for --run-guards.")
    p.add_argument("--done-file", action="append", default=[], help="DONE.json path(s) to scan for test coverage.")
    p.add_argument("--tested-files", nargs="*", default=[], help="Explicitly tested file paths/targets for --run-guards.")
    p.add_argument("--harvest-friction", nargs="+", default=[], help="Ops run directory path(s) to harvest and replay.")
    p.add_argument("--out-receipt", default="", help="Optional output path for harvest friction JSON receipt.")
    return p


def _is_valid_wave_payload(wave_data: Any) -> bool:
    if isinstance(wave_data, list):
        return bool(wave_data) and all(isinstance(r, dict) for r in wave_data) and any(bool(r) for r in wave_data)
    if isinstance(wave_data, dict):
        if not wave_data:
            return False
        list_keys = ("records", "lanes", "conversations", "shifts", "entries")
        has_container_key = any(k in wave_data for k in list_keys)
        has_wave_flags = any(
            k in wave_data
            for k in ("hollow_chain", "chain_shape", "launch_spread_sec", "launch_stagger_sec")
        )
        if has_container_key:
            recs_found = 0
            for k in list_keys:
                if k in wave_data:
                    val = wave_data[k]
                    if not isinstance(val, list):
                        return False
                    if not all(isinstance(r, dict) for r in val):
                        return False
                    recs_found += sum(1 for r in val if r)
            return recs_found > 0 or has_wave_flags
        lane_keys = (
            "level",
            "tier",
            "slot",
            "name",
            "role",
            "conversation_id",
            "cid",
            "id",
            "steps",
            "step_count",
            "hollow_chain",
            "chain_shape",
            "launch_spread_sec",
            "launch_stagger_sec",
        )
        return any(k in wave_data for k in lane_keys)
    return False


def _collect_plan_target_paths(plan: dict[str, Any]) -> list[str]:
    targets: list[str] = []
    for ep in plan.get("epics") or []:
        if not isinstance(ep, dict):
            continue
        for g in ep.get("owned_globs") or []:
            if isinstance(g, str) and g.strip():
                targets.append(g.strip())
        for sub in ep.get("sub_issues") or []:
            if not isinstance(sub, dict):
                continue
            for g in sub.get("owned_globs") or []:
                if isinstance(g, str) and g.strip():
                    targets.append(g.strip())
    return targets


def _validate_proposal_immutable_rails(
    report: dict[str, Any],
    *,
    ops_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> None:
    if _IMMUTABLE_RAIL_IMPORT_ERROR is not None:
        raise RuntimeError(
            f"immutable_rails module unavailable (fail-closed): {_IMMUTABLE_RAIL_IMPORT_ERROR}"
        )
    plan = report.get("plan") if isinstance(report, dict) else None
    if not isinstance(plan, dict):
        return
    targets = _collect_plan_target_paths(plan)
    if targets:
        assert_mutation_allowed(
            targets,
            repo_root=repo_root,
            ops_dir=ops_dir,
        )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.self_test:
        result = run_self_test()
        if args.summary:
            print(json.dumps(result, separators=(",", ":"), sort_keys=True))
        else:
            print(json.dumps(result, indent=2))
        return 0

    if args.run_guards:
        res = run_prepush_guards(
            args.changed_files,
            repo_root=args.repo_root or None,
            done_paths=args.done_file or None,
            tested_files=args.tested_files or None,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["passed"] else 1

    if args.run_wave_guards:
        if not args.wave_file:
            sys.stderr.write("error: --wave-file is required when using --run-wave-guards\n")
            return 2
        wf = Path(args.wave_file)
        if not wf.is_file():
            sys.stderr.write(f"error: --wave-file does not exist: {wf}\n")
            return 2
        try:
            wave_data = json.loads(wf.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            sys.stderr.write(f"error: failed to parse --wave-file: {exc}\n")
            return 2
        if not _is_valid_wave_payload(wave_data):
            sys.stderr.write(
                "error: --wave-file must contain a non-empty wave object or list of lane records\n"
            )
            return 2
        res = run_wave_guards(wave_data, repo_root=args.repo_root or None)
        print(json.dumps(res, indent=2))
        return 0 if res["passed"] else 1

    if args.harvest_friction:
        receipt = harvest_friction_runs(
            args.harvest_friction,
            repo_root=args.repo_root or None,
            out_receipt_path=args.out_receipt or None,
        )
        if args.json:
            print(json.dumps(receipt, indent=2))
        else:
            summary = {
                "generated_utc": receipt["generated_utc"],
                "total_events": receipt["total_events"],
                "compiled_guards_count": receipt["compiled_guards_count"],
                "all_under_50ms": receipt["all_under_50ms"],
                "all_would_bounce": receipt["all_would_bounce"],
                "elapsed_ms": receipt["elapsed_ms"],
                "warnings_count": len(receipt["warnings"]),
            }
            print(json.dumps(summary, indent=2))
        return 0

    if not args.ops_dir:
        sys.stderr.write(
            "error: --ops-dir is required unless --self-test, --run-guards, or --harvest-friction is specified.\n"
        )
        return 2
    ops_path = Path(args.ops_dir)
    if not ops_path.exists() or not ops_path.is_dir():
        sys.stderr.write(f"error: --ops-dir does not exist or is not a directory: {ops_path}\n")
        return 2
    if args.min_frequency < 1:
        sys.stderr.write("error: --min-frequency must be >= 1.\n")
        return 2
    if args.challenger_k < 1:
        sys.stderr.write("error: --challenger-k must be >= 1.\n")
        return 2
    if not (args.timeout > 0):
        sys.stderr.write("error: --timeout must be > 0.\n")
        return 2
    hunt_enabled = bool(args.astra_borax_hunt or args.mode == "challenger")
    if hunt_enabled and not args.oracle_cmd.strip():
        sys.stderr.write("error: --oracle-cmd is required when --astra-borax-hunt or --mode challenger is specified.\n")
        return 2

    report = generate_report(ops_path, min_frequency=args.min_frequency, repo=args.repo)

    try:
        _validate_proposal_immutable_rails(
            report,
            ops_dir=ops_path,
            repo_root=args.repo_root or None,
        )
    except ImmutableRailViolation as exc:
        sys.stderr.write(f"error: immutable rail violation: {exc}\n")
        return IMMUTABLE_RAIL_EXIT_CODE
    except Exception as exc:
        sys.stderr.write(f"error: immutable rails validation failed (fail-closed): {exc}\n")
        return IMMUTABLE_RAIL_EXIT_CODE

    tournament_rc = 0
    if hunt_enabled:
        bt = run_borax_tournament(
            report,
            repo_root=args.repo_root or None,
            mode=args.mode,
            k=args.challenger_k,
            oracle_cmd=args.oracle_cmd,
            challenger_cmd=args.challenger_cmd,
            worktree_root=args.worktree_root,
            timeout=args.timeout,
        )
        report["borax_tournament"] = bt
        if not (
            bt.get("verdict") == "winner"
            and bt.get("cleanup_verified") is True
            and _is_int(bt.get("leaked_worktrees"))
            and bt.get("leaked_worktrees") == 0
            and _is_int(bt.get("leaked_refs"))
            and bt.get("leaked_refs") == 0
        ):
            tournament_rc = 1

    if args.out_plan:
        _atomic_write_text(Path(args.out_plan), json.dumps(report["plan"], indent=2) + "\n")
    if args.out_md:
        _atomic_write_text(Path(args.out_md), render_markdown_brief(report))
    if args.out_scars:
        scar_lines = [_scar_json_line(s) for s in report["scars"]]
        body = ("\n".join(scar_lines) + "\n") if scar_lines else ""
        _atomic_write_text(Path(args.out_scars), body)

    if args.summary:
        print(json.dumps(report["summary"], separators=(",", ":"), sort_keys=True))
    elif args.json:
        print(json.dumps(report, indent=2))
    elif not (args.out_plan or args.out_md or args.out_scars):
        print(render_markdown_brief(report), end="")
    else:
        print(json.dumps(report["summary"], indent=2))
    return tournament_rc if hunt_enabled else 0


if __name__ == "__main__":
    raise SystemExit(main())
