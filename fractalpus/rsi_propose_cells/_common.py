"""Shared constants, safety-rail loader, sibling loaders, and helpers for rsi_propose_cells.

Pure Python 3.10+ standard library, zero external dependencies, zero LLM tokens, cross-OS.
Extracted verbatim from scripts/rsi_propose.py.
"""
from __future__ import annotations

import collections
import datetime as _dt
import hashlib
import importlib.util as _ilu
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# Facade binding helpers so monkeypatches on scripts.rsi_propose propagate into cells.
_FACADE_MOD: Any = None


def set_facade_module(mod: Any) -> None:
    """Bind the facade module (e.g. scripts.rsi_propose) for monkeypatch propagation."""
    global _FACADE_MOD
    _FACADE_MOD = mod


def get_facade_module() -> Any:
    """Return the currently bound facade module, or None."""
    return _FACADE_MOD


def _facade_attr(name: str, default: Any) -> Any:
    mod = _FACADE_MOD
    return getattr(mod, name, default) if mod is not None else default


def _resolve_scripts_dir() -> Path:
    """Resolve bundled/checkout scripts dir cleanly in both checkouts and wheels."""
    try:
        from fractalpus._paths import get_plugin_root

        root = get_plugin_root()
        if (root / "scripts").is_dir():
            return root / "scripts"
    except Exception:
        pass
    pkg_dir = Path(__file__).resolve().parents[1]
    bundled = pkg_dir / "_plugin_root" / "scripts"
    if bundled.is_dir():
        return bundled
    return pkg_dir.parent / "scripts"


_SCRIPTS_DIR = _resolve_scripts_dir()
_sl_path = _SCRIPTS_DIR / "_sibling_loader.py"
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

    pkg_dir = Path(__file__).resolve().parents[1]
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
    _ci_router = _facade_attr("ci_router", ci_router)
    _ = _ci_router  # Preserve facade-resolved ci_router binding for monkeypatch compatibility.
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


__all__ = [
    "DETECTOR_CATEGORIES", "IMMUTABLE_RAIL_EXIT_CODE", "ImmutableRailViolation",
    "MAST_CODES", "MAX_SCAR_LINE_CHARS", "REQUIRED_DONE_KEYS",
    "_ANTI_SERIAL_CATEGORY", "_ANTI_SERIAL_MAST_CODE", "_BUILT_IN_WAVE_GUARD_IDS",
    "_CATEGORY_META", "_ERROR_TEXT_RE", "_HIGH_TURN_LIMIT", "_HOOK_BLOCK_RE",
    "_IMMUTABLE_RAIL_IMPORT_ERROR", "_MAST_CODE_RE", "_PAPERWORK_SIGNATURES",
    "_RESET_TEXT_RE", "_SCAR_SAFE_TARGET_CHARS", "_SLUG_RE",
    "_STALL_OR_ERROR_STATUSES", "_STALL_TEXT_RE", "_STEPS_REASON_RE",
    "_STEP_LIMIT_L0", "_STEP_LIMIT_L1", "_VALID_DONE_STATUSES", "_WS_RE",
    "_atomic_write_text", "_facade_attr", "_is_int", "_is_num",
    "_load_immutable_rails", "_norm_level", "_rel_posix", "_safe_float",
    "_safe_load_json", "_safe_load_jsonl", "_short_text", "_slugify",
    "_stable_hash8", "_utc_now_iso", "assert_mutation_allowed", "ci_router",
    "evaluate_ci_fail_loop_guard", "get_facade_module", "graveyard_graph",
    "load_sibling_module", "set_facade_module", "try_load_sibling_module",
]
