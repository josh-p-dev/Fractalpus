"""Pre-push and pre-closeout wave guard compiler and runner for rsi_propose."""
from __future__ import annotations

import copy
import datetime as _dt
import hashlib
import json
import math
import os
import re
import stat
import time
from pathlib import Path
from typing import Any

from ._common import (
    MAST_CODES, _ANTI_SERIAL_CATEGORY, _ANTI_SERIAL_MAST_CODE, _BUILT_IN_WAVE_GUARD_IDS,
    _SLUG_RE, _VALID_DONE_STATUSES, _facade_attr, _is_int, _safe_float, _short_text,
    _slugify, _stable_hash8, _utc_now_iso, ci_router, graveyard_graph,
)
from fractalpus.rsi.daemon import ShadowCycleReport, ShadowProposal, ShadowRSIDaemon
from .borax_tournament import _resolve_repo_root
from .ops_miner import (
    _extract_cid, _extract_explicit_child_count, _extract_l3_subagents_count,
    _extract_launch_ts, _extract_record_level, _extract_record_steps,
    _extract_touched_files_count, _extract_wall_sec_wasted_churn,
    _is_coordinator_role_or_slot, _is_sniper_record,
)
from .pathology_detector import _build_parent_children_graph, _detect_hollow_chains
from .scar_triage import build_scars, enforce_disjoint_plan, triage_scars
from .wave_brief import build_wave_plan, generate_report, render_markdown_brief

_FULL_TEST_PATH_RE = re.compile(r"tests[/\\]test_[A-Za-z0-9_]+\.py", re.IGNORECASE)
_BASE_TEST_FILE_RE = re.compile(r"\btest_[A-Za-z0-9_]+\.py\b", re.IGNORECASE)
_FULL_MATRIX_CMD_RE = re.compile(r"\bpytest\b(?:[^\n\"']*\s)tests(?=\s|$|[\"'])", re.IGNORECASE)
_TEST_COVERAGE_KEYS: frozenset[str] = frozenset({
    "tests", "tested_files", "verification", "verification_commands", "commands",
    "checks", "pytest_targets", "test_receipts", "receipts", "full_matrix_passed",
})
_COUNTERFACTUAL_MISSED_TEST_PRS: tuple[dict[str, str], ...] = (
    {"pr": "#279", "file": "scripts/org_bus.py"},
    {"pr": "#280", "file": "scripts/fractalpus_cli.py"},
    {"pr": "#287", "file": "hooks/fractal_topology_guard.py"},
)
_FILE_HASH_CACHE: dict[tuple[str, int, int], str] = {}


def _parse_iso_utc(raw: str | None) -> _dt.datetime | None:
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return None
    try:
        dt = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return (dt.replace(tzinfo=_dt.timezone.utc) if dt.tzinfo is None else dt).astimezone(_dt.timezone.utc)
    except ValueError:
        return None


def _file_ast_or_sha_hash(path: Path) -> str:
    try:
        resolved = os.path.normcase(os.path.abspath(str(path)))
        st = os.stat(resolved)
    except OSError:
        return ""
    if not stat.S_ISREG(st.st_mode):
        return ""
    cache_key = (resolved, st.st_mtime_ns, st.st_size)
    if (cached := _FILE_HASH_CACHE.get(cache_key)) is not None:
        return cached
    digest = ""
    gg = _facade_attr("graveyard_graph", graveyard_graph)
    if gg is not None and hasattr(gg, "compute_ast_hash"):
        try:
            digest = str(gg.compute_ast_hash(path))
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
    return low in _TEST_COVERAGE_KEYS or any(
        tok in low for tok in ("test", "pytest", "verif", "command", "check", "receipt")
    )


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
        if norm_direct == "tests" or _FULL_MATRIX_CMD_RE.search(cleaned):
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

    def _scan_dict(d: dict[str, Any], *, recurse_all: bool) -> None:
        nonlocal full_matrix_covered
        for k, v in d.items():
            ks = str(k)
            if ks.strip().lower() == "full_matrix_passed" and v is True:
                full_matrix_covered = True
                covered_display.add("tests")
            elif _is_test_coverage_key(ks) or (recurse_all and isinstance(v, (dict, list))):
                _scan_value(v)

    def _scan_value(val: Any) -> None:
        if isinstance(val, str):
            _scan_text(val)
        elif isinstance(val, list):
            for item in val:
                _scan_value(item)
        elif isinstance(val, dict):
            _scan_dict(val, recurse_all=True)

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
            _scan_dict(data, recurse_all=False)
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
    sel = _facade_attr("ci_router", ci_router).select_impacted_tests(repo_root, list(changed_files))
    impacted_tests = list(sel.get("pytest_targets") or [])
    covered_display, covered_basenames, full_matrix_covered = _extract_covered_tests(tested_files, done_paths)
    covered_norm_lower = {c.replace("\\", "/").lstrip("./").rstrip("/").lower() for c in covered_display}
    missing_tests: list[str] = []
    for target in impacted_tests:
        norm_t = str(target).replace("\\", "/").lstrip("./").rstrip("/")
        if norm_t == "tests":
            if not full_matrix_covered:
                missing_tests.append(target)
        elif not full_matrix_covered and norm_t.lower() not in covered_norm_lower and Path(norm_t).name.lower() not in covered_basenames:
            missing_tests.append(target)
    return {
        "guard_id": "guard_impacted_test_coverage",
        "name": "guard_impacted_test_coverage",
        "mast_code": "FM-3.3",
        "passed": len(missing_tests) == 0,
        "impacted_tests": impacted_tests,
        "covered_tests": sorted(covered_display),
        "missing_tests": missing_tests,
        "full_matrix_required": bool(sel.get("full_matrix_required", False)),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "reason": f"Missing impacted test coverage: {', '.join(missing_tests)}" if missing_tests else "All impacted tests covered.",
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
    if (
        isinstance(step_threshold, bool)
        or not isinstance(step_threshold, (int, float))
        or not math.isfinite(float(step_threshold))
        or step_threshold < 0
        or isinstance(max_children, bool)
        or not isinstance(max_children, (int, float))
        or not math.isfinite(float(max_children))
        or max_children < 0
    ):
        return {
            "guard_id": "guard_no_coordinator_serial_churn",
            "name": "guard_no_coordinator_serial_churn",
            "mast_code": _ANTI_SERIAL_MAST_CODE,
            "passed": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "violations": [{"reason": f"Invalid threshold: step_threshold={step_threshold!r}, max_children={max_children!r}"}],
            "reason": f"Invalid threshold: step_threshold={step_threshold!r}, max_children={max_children!r}",
        }
    recs = _extract_wave_records(records)
    _by_cid, children_by_parent = _build_parent_children_graph(recs)
    violations: list[dict[str, Any]] = []
    for entry in recs:
        level = _extract_record_level(entry)
        steps = _extract_record_steps(entry)
        if level not in ("L0", "L1", "L2") or _is_sniper_record(entry) or steps is None or steps <= step_threshold:
            continue
        explicit_children = _extract_explicit_child_count(entry)
        cid = _extract_cid(entry)
        inferred_children = len(children_by_parent[cid]) if cid and cid in children_by_parent else None
        if explicit_children is not None:
            child_count = explicit_children
        elif inferred_children is not None:
            child_count = inferred_children
        elif _is_coordinator_role_or_slot(entry):
            child_count = 0
        else:
            continue
        if child_count <= max_children:
            slot = str(entry.get("slot") or entry.get("name") or cid or "unknown")
            violations.append({
                "slot": slot, "level": level, "steps": steps, "child_count": child_count,
                "wall_sec_wasted": _extract_wall_sec_wasted_churn(entry, steps),
                "reason": f"{slot} ({level}) spent {steps} steps (>{step_threshold}) with only {child_count} child(ren) (<={max_children}).",
            })
    return {
        "guard_id": "guard_no_coordinator_serial_churn",
        "name": "guard_no_coordinator_serial_churn",
        "mast_code": _ANTI_SERIAL_MAST_CODE,
        "passed": len(violations) == 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "violations": violations,
        "reason": f"Detected {len(violations)} serial coordinator churn violation(s)." if violations else "No serial coordinator churn detected.",
    }


def guard_min_fanout_or_sniper(
    wave: dict[str, Any] | list[dict[str, Any]],
    *,
    max_launch_spread_sec: float = 120.0,
) -> dict[str, Any]:
    """Fail on hollow 1->1->1 chains, sequential launch stagger > threshold, or single-lane non-sniper waves."""
    t0 = time.perf_counter()
    if (
        isinstance(max_launch_spread_sec, bool)
        or not isinstance(max_launch_spread_sec, (int, float))
        or not math.isfinite(float(max_launch_spread_sec))
        or max_launch_spread_sec < 0
    ):
        return {
            "guard_id": "guard_min_fanout_or_sniper",
            "name": "guard_min_fanout_or_sniper",
            "mast_code": _ANTI_SERIAL_MAST_CODE,
            "passed": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "violations": [{"reason": f"Invalid max_launch_spread_sec: {max_launch_spread_sec!r}"}],
            "reason": f"Invalid max_launch_spread_sec: {max_launch_spread_sec!r}",
        }
    recs = _extract_wave_records(wave)
    _by_cid, children_by_parent = _build_parent_children_graph(recs)
    violations: list[dict[str, Any]] = []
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
                    "launch_spread_sec": round(val, 3), "wall_sec_wasted": round(val, 3),
                    "reason": f"Wave launch spread {round(val, 1)}s exceeds {max_launch_spread_sec}s.",
                })
                break
    for hit in _detect_hollow_chains(recs, children_by_parent):
        violations.append({
            "kind": "hollow_single_child_chain", "slot": hit["slot"],
            "wall_sec_wasted": hit["wall_sec_wasted"],
            "reason": f"Hollow chain at {hit['slot']}: {hit['reason']}.",
        })
    non_sniper_recs = [r for r in recs if not _is_sniper_record(r)]
    ts_list = [ts for ts in (_extract_launch_ts(r) for r in non_sniper_recs) if ts is not None]
    if not any(v.get("kind") == "sequential_launch_stagger" for v in violations) and len(ts_list) >= 2:
        spread = (max(ts_list) - min(ts_list)).total_seconds()
        if spread > max_launch_spread_sec:
            violations.append({
                "kind": "sequential_launch_stagger",
                "launch_spread_sec": round(spread, 3), "wall_sec_wasted": round(spread, 3),
                "reason": f"Non-sniper lane launch spread {round(spread, 1)}s exceeds {max_launch_spread_sec}s.",
            })
    if len(recs) == 1 and len(non_sniper_recs) == 1:
        sole = non_sniper_recs[0]
        child_cnt = _extract_explicit_child_count(sole)
        has_lane_id = bool(_extract_record_level(sole) or sole.get("slot") or sole.get("role") or _extract_cid(sole))
        if (child_cnt is None or child_cnt < 2) and has_lane_id and not any(v.get("kind") == "hollow_single_child_chain" for v in violations):
            slot = str(sole.get("slot") or sole.get("name") or _extract_cid(sole) or "unknown")
            violations.append({
                "kind": "single_lane_non_sniper", "slot": slot, "wall_sec_wasted": 120.0,
                "reason": f"Single non-sniper lane '{slot}' has no parallel fan-out (width < 2).",
            })
    return {
        "guard_id": "guard_min_fanout_or_sniper",
        "name": "guard_min_fanout_or_sniper",
        "mast_code": _ANTI_SERIAL_MAST_CODE,
        "passed": len(violations) == 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "violations": violations,
        "reason": f"Detected {len(violations)} fan-out / launch stagger violation(s)." if violations else "Wave meets minimum fan-out or sniper criteria.",
    }


def guard_l3_atomic_fanout(
    records: list[dict[str, Any]] | dict[str, Any],
    *,
    min_files: int = 3,
) -> dict[str, Any]:
    """Fail if a non-sniper L3 builder touches >= min_files with 0 subagents spawned."""
    t0 = time.perf_counter()
    if (
        isinstance(min_files, bool)
        or not isinstance(min_files, (int, float))
        or not math.isfinite(float(min_files))
        or min_files < 1
    ):
        return {
            "guard_id": "guard_l3_atomic_fanout",
            "name": "guard_l3_atomic_fanout",
            "mast_code": _ANTI_SERIAL_MAST_CODE,
            "passed": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "violations": [{"reason": f"Invalid min_files threshold: {min_files!r}"}],
            "reason": f"Invalid min_files threshold: {min_files!r}",
        }
    violations: list[dict[str, Any]] = []
    for entry in _extract_wave_records(records):
        if _extract_record_level(entry) != "L3" or _is_sniper_record(entry) or _extract_l3_subagents_count(entry) != 0:
            continue
        status_raw = str(entry.get("status") or "").strip().lower()
        touched = _extract_touched_files_count(entry)
        if (status_raw and status_raw not in _VALID_DONE_STATUSES) or touched < min_files:
            continue
        explicit_wasted = _safe_float(entry.get("wall_sec_wasted"))
        wasted = round(explicit_wasted, 3) if explicit_wasted is not None and explicit_wasted > 0.0 else round(float(touched) * 45.0, 3)
        slot = str(entry.get("slot") or entry.get("name") or _extract_cid(entry) or "unknown")
        violations.append({
            "slot": slot, "level": "L3", "touched_files_count": touched,
            "l3_subagents_count": 0, "wall_sec_wasted": wasted,
            "reason": f"L3 builder '{slot}' touched {touched} files (>={min_files}) with 0 subagents spawned.",
        })
    return {
        "guard_id": "guard_l3_atomic_fanout",
        "name": "guard_l3_atomic_fanout",
        "mast_code": _ANTI_SERIAL_MAST_CODE,
        "passed": len(violations) == 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "violations": violations,
        "reason": f"Detected {len(violations)} L3 zero-subagent fan-out violation(s)." if violations else "All multi-file L3 builders used subagent fan-out.",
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
    resolve_root = _facade_attr("_resolve_repo_root", _resolve_repo_root)
    root = Path(repo_root).resolve() if repo_root else resolve_root(None)
    eff_scope = repo_scope.strip() if repo_scope and repo_scope.strip() else root.name
    rsi_propose_hash = _file_ast_or_sha_hash(root / "scripts" / "rsi_propose.py")
    specs = (
        ("guard_no_coordinator_serial_churn", "Block non-sniper L0/L1/L2 coordinators spending >30 steps with <=1 child."),
        ("guard_min_fanout_or_sniper", "Block hollow 1->1->1 chains, single non-sniper lanes, and launch stagger >120s."),
        ("guard_l3_atomic_fanout", "Block non-sniper L3 builders touching >=3 files with 0 subagents spawned."),
    )
    return [
        {
            "guard_id": gid, "name": gid, "mast_code": _ANTI_SERIAL_MAST_CODE,
            "category": _ANTI_SERIAL_CATEGORY, "repo_scope": eff_scope,
            "target_path": "scripts/rsi_propose.py", "target_ast_hash": rsi_propose_hash,
            "reason": reason, "expires_utc": expires_utc, "e_value": 1.0,
            "quarantined": False, "status": "active", "check_type": "antiserial_wave_guard",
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
    return val if math.isfinite(val) and val > 0.0 else None


def _is_quarantined_guard(g: dict[str, Any], *, check_antibody: bool = False) -> bool:
    """Return True if a guard/scar dict is quarantined or has an invalid/breached e_value."""
    e_val = _parse_valid_e_value(g.get("e_value"))
    st_v1 = str(g.get("status") or "").strip().lower()
    st_v2 = str(g.get("antibody_state") or "").strip().lower() if check_antibody else ""
    return (
        bool(g.get("quarantined")) or st_v1 == "quarantined" or st_v2 == "quarantined"
        or e_val is None or e_val >= 20.0
    )


def run_wave_guards(
    wave_data: dict[str, Any] | list[dict[str, Any]],
    *,
    guards: list[dict[str, Any]] | None = None,
    repo_root: Path | str | None = None,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Execute active compiled anti-serial pre-closeout wave guards against wave_data."""
    t0 = time.perf_counter()
    resolve_root = _facade_attr("_resolve_repo_root", _resolve_repo_root)
    if guards is None:
        root = Path(repo_root).resolve() if repo_root else resolve_root(None)
        eff_guards = compile_wave_guards(repo_root=root, now_utc=now_utc)
    else:
        eff_guards = list(guards)
    now_dt = _parse_iso_utc(now_utc) or _dt.datetime.now(_dt.timezone.utc)
    dispatch: dict[str, Any] = {
        "guard_no_coordinator_serial_churn": guard_no_coordinator_serial_churn,
        "guard_min_fanout_or_sniper": guard_min_fanout_or_sniper,
        "guard_l3_atomic_fanout": guard_l3_atomic_fanout,
    }
    guards_evaluated = guards_quarantined = guards_expired = 0
    results: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    for g in eff_guards:
        if not isinstance(g, dict):
            continue
        if _is_quarantined_guard(g):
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
                    "guard_id": gid, "mast_code": res.get("mast_code", _ANTI_SERIAL_MAST_CODE),
                    **(v if isinstance(v, dict) else {"reason": str(v)}),
                })
    return {
        "passed": len(violations) == 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "guards_evaluated": guards_evaluated, "guards_quarantined": guards_quarantined,
        "guards_expired": guards_expired, "violations": violations, "results": results,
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
    resolve_root = _facade_attr("_resolve_repo_root", _resolve_repo_root)
    root = Path(repo_root).resolve() if repo_root else resolve_root(None)
    eff_scope = repo_scope.strip() if repo_scope and repo_scope.strip() else root.name
    ci_router_hash = _file_ast_or_sha_hash(root / "scripts" / "ci_router.py")
    rsi_propose_hash = _file_ast_or_sha_hash(root / "scripts" / "rsi_propose.py")
    guards: list[dict[str, Any]] = [{
        "guard_id": "guard_impacted_test_coverage", "name": "guard_impacted_test_coverage",
        "mast_code": "FM-3.3", "category": "INCOMPLETE_VERIFICATION",
        "repo_scope": eff_scope, "target_path": "scripts/ci_router.py",
        "target_ast_hash": ci_router_hash,
        "reason": "Built-in pre-push guard preventing missed impacted tests (e.g. #279/#280/#287).",
        "expires_utc": expires_utc, "e_value": 1.0, "quarantined": False,
        "status": "active", "check_type": "impacted_test_coverage", "frequency": 1,
    }]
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
            guard_id = f"guard_{guard_slug[:39].rstrip('_')}_{_stable_hash8(f'{mast_code}:{signature.lower()}')}"
        seen_guard_ids.add(guard_id)
        target_path = str(finding.get("target_path") or "scripts/rsi_propose.py").strip()
        target_hash = _file_ast_or_sha_hash(root / target_path) if (root / target_path).is_file() else rsi_propose_hash
        freq = finding.get("frequency", 1)
        freq_int = int(freq) if _is_int(freq) or (isinstance(freq, float) and freq.is_integer()) else 1
        title = _short_text(str(finding.get("title") or signature), 140)
        reason = _short_text(str(finding.get("reason") or finding.get("remediation") or f"Compiled from {title} ({freq_int}x)."), 240)
        guards.append({
            "guard_id": guard_id, "name": guard_id, "mast_code": mast_code,
            "category": category, "signature": signature, "repo_scope": eff_scope,
            "target_path": target_path, "target_ast_hash": target_hash, "reason": reason,
            "expires_utc": expires_utc, "e_value": 1.0, "quarantined": False,
            "status": "active", "check_type": "advisory_pattern", "frequency": max(1, freq_int),
        })
    if include_wave_guards:
        for wg in compile_wave_guards(repo_root=root, repo_scope=eff_scope, ttl_days=ttl_days, now_utc=now_utc):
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
    resolve_root = _facade_attr("_resolve_repo_root", _resolve_repo_root)
    root = Path(repo_root).resolve() if repo_root else resolve_root(None)
    eff_guards = compile_code_guards([], repo_root=root, now_utc=now_utc) if guards is None else list(guards)
    now_dt = _parse_iso_utc(now_utc) or _dt.datetime.now(_dt.timezone.utc)
    guards_evaluated = guards_quarantined = guards_expired = 0
    results: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    impacted_tests: list[str] = []
    for g in eff_guards:
        if not isinstance(g, dict):
            continue
        if _is_quarantined_guard(g):
            guards_quarantined += 1
            continue
        exp_dt = _parse_iso_utc(g.get("expires_utc"))
        if exp_dt is not None and exp_dt < now_dt:
            guards_expired += 1
            continue
        guards_evaluated += 1
        gid = str(g.get("guard_id") or g.get("name") or "guard_unknown")
        if gid == "guard_impacted_test_coverage" or str(g.get("check_type") or "") == "impacted_test_coverage":
            res = guard_impacted_test_coverage(changed_files, repo_root=root, done_paths=done_paths, tested_files=tested_files)
            impacted_tests = list(res.get("impacted_tests") or [])
        else:
            gt0 = time.perf_counter()
            res = {
                "guard_id": gid, "name": str(g.get("name") or gid),
                "mast_code": str(g.get("mast_code") or "FM-1.1"), "passed": True,
                "elapsed_ms": round((time.perf_counter() - gt0) * 1000.0, 3),
                "reason": f"Advisory compiled guard active: {g.get('reason') or gid}",
            }
        results.append(res)
        if not res.get("passed"):
            violations.append({
                "guard_id": res.get("guard_id", gid), "mast_code": res.get("mast_code", ""),
                "reason": res.get("reason", ""), "missing_tests": list(res.get("missing_tests") or []),
            })
    return {
        "passed": len(violations) == 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "guards_evaluated": guards_evaluated, "guards_quarantined": guards_quarantined,
        "guards_expired": guards_expired, "violations": violations,
        "results": results, "impacted_tests": impacted_tests,
    }


def _finding_freq(finding: dict[str, Any]) -> int:
    """Return integer frequency preserving explicit 0 values (defaulting invalid/None/bool to 1)."""
    raw = finding.get("frequency")
    if raw is None or isinstance(raw, bool):
        return 1
    try:
        val = float(raw)
        return int(val) if math.isfinite(val) else 1
    except (TypeError, ValueError):
        return 1


def _refresh_epic_aggregates(ep: dict[str, Any], kept_subs: list[dict[str, Any]]) -> None:
    """Recompute epic frequency/title/wall_sec_wasted/priority from retained sub_issues."""
    total_freq = sum(_finding_freq(s) for s in kept_subs if isinstance(s, dict))
    total_wasted = round(
        sum(float(s.get("wall_sec_wasted") or 0.0) for s in kept_subs if isinstance(s, dict)), 3
    )
    ep["wall_sec_wasted"] = total_wasted
    if any(s.get("priority") == "P0" for s in kept_subs if isinstance(s, dict)):
        ep["priority"] = "P0"
    elif kept_subs and isinstance(kept_subs[0], dict) and kept_subs[0].get("priority"):
        prios = [str(s.get("priority") or "P2") for s in kept_subs if isinstance(s, dict)]
        ep["priority"] = min(prios, key=lambda p: {"P0": 0, "P1": 1, "P2": 2}.get(p, 3))
    title = ep.get("title")
    if isinstance(title, str):
        ep["title"] = re.sub(r"\(\d+x\)$", f"({total_freq}x)", title)


def _trim_plan_lanes(plan: dict[str, Any], max_lanes: int) -> dict[str, Any]:
    """Return a copy of plan trimmed to at most max_lanes slots without mutating caller dicts."""
    trimmed = copy.deepcopy(plan)
    remaining = max(0, int(max_lanes))
    if remaining == 0:
        trimmed["epics"] = []
        return trimmed
    new_epics: list[dict[str, Any]] = []
    for ep in trimmed.get("epics") or []:
        if remaining <= 0:
            break
        subs = list(ep.get("sub_issues") or [])
        if subs:
            kept = subs[:remaining]
            ep["sub_issues"] = kept
            remaining -= len(kept)
            if kept:
                _refresh_epic_aggregates(ep, kept)
                new_epics.append(ep)
        else:
            ep["sub_issues"] = []
            remaining -= 1
            new_epics.append(ep)
    trimmed["epics"] = new_epics
    return trimmed


def synthesize_scar_to_wave_brief(
    findings: list[dict[str, Any]] | None = None,
    *,
    ops_dir: Path | str | None = None,
    repo: str = "",
    min_frequency: int = 1,
    max_lanes: int | None = None,
    generated_utc: str | None = None,
) -> dict[str, Any]:
    """Synthesize findings or an ops_dir into triaged scars, a disjoint wave plan, and Markdown brief."""
    min_freq = max(1, int(min_frequency))
    if findings is None and ops_dir is not None:
        report = generate_report(ops_dir, min_frequency=min_freq, repo=repo)
        scars = list(report.get("scars") or [])
        plan = dict(report.get("plan") or {})
    else:
        eff_utc = generated_utc or _utc_now_iso()
        raw_findings = list(findings or [])
        filtered = [f for f in raw_findings if isinstance(f, dict) and _finding_freq(f) >= min_freq]
        scars = build_scars(filtered, generated_utc=eff_utc)
        plan = build_wave_plan(filtered, repo=repo, min_frequency=min_freq, generated_utc=eff_utc)
        mast_breakdown = {code: 0 for code in MAST_CODES}
        for f in filtered:
            mc = str(f.get("mast_code") or "FM-1.1").strip().upper()
            mast_breakdown[mc if mc in mast_breakdown else "FM-1.1"] += 1
        report = {
            "summary": {
                "generated_utc": eff_utc, "min_frequency": min_freq,
                "total_raw_events": sum(max(0, _finding_freq(f)) for f in raw_findings if isinstance(f, dict)),
                "total_raw_findings": len(raw_findings), "total_filtered_findings": len(filtered),
                "scar_count": len(scars), "epic_count": 0, "sub_issue_count": 0, "malformed_files": 0,
            },
            "artifact_stats": {}, "mast_breakdown": mast_breakdown, "findings": filtered,
            "scars": scars, "plan": plan, "disjointness": {}, "warnings": [],
        }
    triaged_scars = triage_scars(scars)
    if max_lanes is not None:
        plan = _trim_plan_lanes(plan, max_lanes)
    plan = enforce_disjoint_plan(plan)
    epics = list(plan.get("epics") or [])
    verified = bool(plan.get("disjointness_verified", False))
    report["plan"] = plan
    report["scars"] = scars
    report["disjointness"] = {"verified": verified, "epic_overlaps": 0, "sub_issue_overlaps": 0}
    if isinstance(report.get("summary"), dict):
        report["summary"]["epic_count"] = len(epics)
        report["summary"]["sub_issue_count"] = sum(len(ep.get("sub_issues") or []) for ep in epics)
        report["summary"]["scar_count"] = len(scars)
    return {
        "scars": scars, "triaged_scars": triaged_scars, "plan": plan,
        "markdown_brief": render_markdown_brief(report), "report": report,
        "disjointness_verified": verified,
    }


def _serialize_shadow_proposal(proposal: ShadowProposal) -> dict[str, Any]:
    """Serialize a ShadowProposal with an explicit finite e-value promotion flag."""
    payload = proposal.to_dict()
    e_val = proposal.e_value
    e_value_passed = (
        proposal.verdict == "PROMOTE"
        and bool(proposal.borax_ok)
        and isinstance(e_val, (int, float))
        and not isinstance(e_val, bool)
        and math.isfinite(e_val)
    )
    payload["e_value_passed"] = e_value_passed
    if proposal.verdict == "PROMOTE" and not e_value_passed:
        payload["verdict"] = "REJECT"
        payload["promotion_blocked_reason"] = "borax_or_evalue_gate_failed"
    return payload


def _shadow_cycle_result(
    status: str,
    ok: bool,
    readiness: dict[str, Any],
    *,
    error: str | None = None,
    bundle_id: str = "",
    record_count: int = 0,
    cycle_id: str | None = None,
    promoted_count: int = 0,
    rejected_count: int = 0,
    inconclusive_count: int = 0,
    proposals: list[dict[str, Any]] | None = None,
    cycle_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a uniform fail-closed result dict for run_guarded_shadow_rsi_cycle."""
    props = list(proposals or [])
    promoted = [p for p in props if p.get("verdict") == "PROMOTE" and p.get("e_value_passed") is True]
    if props:
        promoted_count = len(promoted)
        rejected_count = sum(1 for p in props if p.get("verdict") == "REJECT")
        inconclusive_count = sum(1 for p in props if p.get("verdict") == "INCONCLUSIVE")
    return {
        "status": status, "ok": ok, "error": error, "cycle_id": cycle_id,
        "bundle_id": bundle_id, "record_count": record_count,
        "promoted_count": promoted_count, "rejected_count": rejected_count,
        "inconclusive_count": inconclusive_count, "proposals": props,
        "promoted_proposals": promoted,
        "cycle_report": cycle_report, "daemon_readiness": readiness,
    }


def run_guarded_shadow_rsi_cycle(
    bundle: Any = None,
    *,
    repo_root: Path | str | None = None,
    runs_dir: Path | str | None = None,
    output_dir: Path | str | None = None,
    generations: int = 2,
    seed: int = 42,
    alpha: float = 0.05,
    max_records: int = 500,
    current_wave: int | None = None,
    ttl_waves: int = 3,
    ttl_days: int = 14,
    archive_path: Path | str | None = None,
    holdout_pack_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run a fail-closed ShadowRSIDaemon cycle and return structured proposal results."""
    resolve_root = _facade_attr("_resolve_repo_root", _resolve_repo_root)
    root = Path(repo_root).resolve() if repo_root else resolve_root(None)
    daemon = ShadowRSIDaemon(repo_root=root)
    readiness = daemon.readiness()
    if (
        isinstance(alpha, bool)
        or not isinstance(alpha, (int, float))
        or not math.isfinite(float(alpha))
        or not (0.0 < float(alpha) < 1.0)
    ):
        return _shadow_cycle_result("error", False, readiness, error=f"invalid_alpha: {alpha!r}")
    if bundle is None:
        if runs_dir is None:
            return _shadow_cycle_result("skipped_no_bundle", False, readiness, error="missing_bundle_or_runs_dir")
        runs_path = Path(runs_dir)
        if not runs_path.is_dir():
            return _shadow_cycle_result("error", False, readiness, error=f"runs_dir_not_found: {runs_path}")
        try:
            from fractalpus.rsi.telemetry_miner import TelemetryMiner

            run_dirs = [p for p in sorted(runs_path.iterdir()) if p.is_dir()] or [runs_path]
            bundle = TelemetryMiner().mine_run_dirs(run_dirs, max_records=max(1, int(max_records)))
        except Exception as exc:
            return _shadow_cycle_result("error", False, readiness, error=f"{type(exc).__name__}: {exc}")
    bundle_id = str(getattr(bundle, "bundle_id", ""))
    if not hasattr(bundle, "records"):
        return _shadow_cycle_result("error", False, readiness, error="invalid_bundle_missing_records", bundle_id=bundle_id)
    raw_records = getattr(bundle, "records")
    if raw_records is None or isinstance(raw_records, (str, bytes, dict)):
        return _shadow_cycle_result("error", False, readiness, error="invalid_bundle_records", bundle_id=bundle_id)
    try:
        records = tuple(raw_records)
    except TypeError as exc:
        return _shadow_cycle_result("error", False, readiness, error=f"invalid_bundle_records: {exc}", bundle_id=bundle_id)
    if not records:
        return _shadow_cycle_result("skipped_empty_traces", True, readiness, bundle_id=bundle_id)
    try:
        cycle_report: ShadowCycleReport = daemon.run_cycle(
            bundle, generations=max(1, int(generations)), seed=seed, alpha=alpha,
            output_dir=Path(output_dir) if output_dir is not None else None,
            current_wave=current_wave, ttl_waves=ttl_waves, ttl_days=ttl_days,
            archive_path=archive_path, holdout_pack_path=holdout_pack_path,
        )
        return _shadow_cycle_result(
            "completed", True, readiness, cycle_id=cycle_report.cycle_id,
            bundle_id=cycle_report.bundle_id, record_count=cycle_report.record_count,
            promoted_count=cycle_report.promoted_count, rejected_count=cycle_report.rejected_count,
            inconclusive_count=cycle_report.inconclusive_count,
            proposals=[_serialize_shadow_proposal(p) for p in cycle_report.proposals],
            cycle_report=cycle_report.to_dict(),
        )
    except Exception as exc:
        return _shadow_cycle_result("error", False, readiness, error=f"{type(exc).__name__}: {exc}", bundle_id=bundle_id, record_count=len(records))


def get_compiled_guards_vitals(
    repo_root: Path | str | None = None,
    *,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Summarize active, quarantined, and expired compiled guards and graveyard scars."""
    resolve_root = _facade_attr("_resolve_repo_root", _resolve_repo_root)
    root = Path(repo_root).resolve() if repo_root else resolve_root(None)
    now_dt = _parse_iso_utc(now_utc) or _dt.datetime.now(_dt.timezone.utc)
    active_count = quarantined_count = expired_count = 0

    for g in compile_code_guards([], repo_root=root, now_utc=now_utc):
        exp_dt = _parse_iso_utc(g.get("expires_utc") or g.get("valid_to"))
        if _is_quarantined_guard(g, check_antibody=True):
            quarantined_count += 1
        elif bool(g.get("superseded_by")) or (exp_dt is not None and exp_dt < now_dt):
            expired_count += 1
        else:
            active_count += 1

    gy_path = root / ".ops" / "graveyard.jsonl"
    gg = _facade_attr("graveyard_graph", graveyard_graph)
    if gy_path.is_file() and gg is not None and hasattr(gg, "_materialize_graveyard_scars"):
        try:
            for scar in gg._materialize_graveyard_scars(gy_path):
                st_v1 = str(scar.get("status") or "").strip().lower()
                st = str(scar.get("antibody_state") or "").strip().lower() or st_v1 or "active"
                exp_dt = _parse_iso_utc(scar.get("expires_utc") or scar.get("valid_to"))
                _ = scar.get("trigger_matcher")  # v2.0 compatible optional field
                if _is_quarantined_guard(scar, check_antibody=True):
                    quarantined_count += 1
                elif bool(scar.get("superseded_by")) or (exp_dt is not None and exp_dt < now_dt):
                    expired_count += 1
                elif st == "active":
                    active_count += 1
        except Exception:
            pass

    daemon_readiness = ShadowRSIDaemon(repo_root=root).readiness()
    return {
        "status": "healthy" if active_count >= 1 else "degraded",
        "active_count": active_count, "quarantined_count": quarantined_count,
        "expired_count": expired_count, "built_in_guards": ["guard_impacted_test_coverage"],
        "built_in_wave_guards": list(_BUILT_IN_WAVE_GUARD_IDS),
        "wave_guards_count": len(_BUILT_IN_WAVE_GUARD_IDS),
        "shadow_rsi_daemon_ready": bool(daemon_readiness["ready"]),
        "shadow_rsi_daemon": daemon_readiness,
        "detail": f"{active_count} active, {quarantined_count} quarantined, {expired_count} expired",
    }


__all__ = [
    "_BASE_TEST_FILE_RE", "_COUNTERFACTUAL_MISSED_TEST_PRS", "_FILE_HASH_CACHE",
    "_FULL_MATRIX_CMD_RE", "_FULL_TEST_PATH_RE", "_TEST_COVERAGE_KEYS",
    "_extract_covered_tests", "_extract_wave_records", "_file_ast_or_sha_hash",
    "_is_test_coverage_key", "_parse_iso_utc", "_parse_valid_e_value",
    "compile_code_guards", "compile_wave_guards", "get_compiled_guards_vitals",
    "guard_impacted_test_coverage", "guard_l3_atomic_fanout",
    "guard_min_fanout_or_sniper", "guard_no_coordinator_serial_churn",
    "run_guarded_shadow_rsi_cycle", "run_prepush_guards", "run_wave_guards",
    "synthesize_scar_to_wave_brief",
]
