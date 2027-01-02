"""Organ probe cell: Live Anti-Monkey-Paw COMPOUNDING_VITALITY Gate.

Pure Python 3.10+ stdlib-only module (``python -I`` safe, zero external deps,
zero secret reads). Auto-discovered via ``@register_organ_probe`` so it runs
automatically inside ``fractalpus capabilities --verify-live``,
``fractalpus/organ_activation_audit.py``, ``fractalpus/live_probes.py``, and
``fractalpus doctor`` / release gates without adding a vanity top-level CLI verb.

Inspects all 4 live compounding loops under ``<repo_root>/.ops/``:
1. SmartScript Adoption Cockpit & meta-composition cycle hygiene.
2. Specialization outcomes (both ``.ops/roles/outcomes.jsonl`` and
   ``.ops/specialization/role_outcomes.jsonl``), auto-evolve freshness, and
   stack-aware squad / glob hygiene (``.ops/specialization/squads.jsonl``).
3. Capability Ledger live hits (``kind == "smartscript"`` and specialization).
4. Native Routing Cutover hit-rate across live routing telemetry receipts.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import register_organ_probe
from ._common import (
    OrganProbeContext,
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
)

SCHEMA_VERSION = "1.0"
REPORT_TYPE = "COMPOUNDING_VITALITY"
DEFAULT_STALENESS_HOURS = 72.0
DEFAULT_MIN_NATIVE_HIT_RATE = 0.5
DEFAULT_NATIVE_ROUTING_WINDOW_HOURS = 24.0

_SKIP_SCAN_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".worktrees",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
    }
)

_TIMESTAMP_KEYS = (
    "last_tick_utc",
    "last_evolved_utc",
    "last_run_utc",
    "updated_utc",
    "generated_utc",
    "timestamp_utc",
    "ts_utc",
    "created_utc",
)

_POLLUTED_GLOB_TOKENS = (".worktrees", ".egg-info")


def _parse_iso_utc(raw: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _read_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, "missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return None, f"parse_error:{type(exc).__name__}"
    if not isinstance(data, dict):
        return None, "not_a_json_object"
    return data, None


def _iter_jsonl_dicts(path: Path) -> tuple[list[dict[str, Any]], int, str | None]:
    """Return ``(rows, parse_errors, error)`` for a JSONL file."""
    if not path.is_file():
        return [], 0, "missing"
    rows: list[dict[str, Any]] = []
    parse_errors = 0
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        return [], 0, f"read_error:{type(exc).__name__}"
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            parse_errors += 1
            continue
        if isinstance(obj, dict):
            rows.append(obj)
        else:
            parse_errors += 1
    return rows, parse_errors, None


def _latest_timestamp(rows: Sequence[dict[str, Any]], fallback_path: Path | None = None) -> datetime | None:
    latest: datetime | None = None
    for row in rows:
        for key in _TIMESTAMP_KEYS:
            dt = _parse_iso_utc(row.get(key))
            if dt is not None and (latest is None or dt > latest):
                latest = dt
                break
    if latest is None and fallback_path is not None:
        try:
            latest = datetime.fromtimestamp(fallback_path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            return None
    return latest


def _is_stale(ts: datetime | None, *, now_utc: datetime, staleness_hours: float) -> bool:
    if ts is None:
        return True
    return (now_utc - ts) > timedelta(hours=staleness_hours)


def _detect_repo_stacks(repo_root: Path) -> dict[str, Any]:
    """Detect active repository stacks dynamically from real repo markers."""
    counts: dict[str, int] = {
        "python": 0,
        "blood": 0,
        "godot": 0,
        "cloudflare_workers": 0,
        "rust": 0,
        "js_ts": 0,
    }
    if not repo_root.is_dir():
        return {"stacks": [], "marker_counts": counts}

    stack_dirs: list[Path] = [repo_root]
    while stack_dirs:
        current = stack_dirs.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if entry.is_dir():
                if name in _SKIP_SCAN_DIRS or name.endswith(".egg-info"):
                    continue
                if name.startswith(".ops"):
                    continue
                stack_dirs.append(entry)
                continue
            low = name.lower()
            if low in {"pyproject.toml", "setup.py", "setup.cfg"} or low.endswith(".py"):
                counts["python"] += 1
            if low in {"workspace.blood", "package.blood"} or low.endswith(".blood"):
                counts["blood"] += 1
            if low == "project.godot" or low.endswith(".gd"):
                counts["godot"] += 1
            if low.startswith("wrangler."):
                counts["cloudflare_workers"] += 1
            if low == "cargo.toml":
                counts["rust"] += 1
            if low == "package.json":
                counts["js_ts"] += 1

    active_stacks = sorted(k for k, v in counts.items() if v > 0)
    return {"stacks": active_stacks, "marker_counts": counts}


def _inspect_composition_cycles(comp_dir: Path) -> tuple[list[str], int]:
    """Detect mutual-recursion pairs and directed cycles in meta-compositions."""
    if not comp_dir.is_dir():
        return [], 0

    pairs_seen: dict[tuple[str, str], list[str]] = {}
    graph: dict[str, set[str]] = {}
    files_inspected = 0

    for path in sorted(comp_dir.glob("*.json")):
        if path.name.lower() == "health.json":
            continue
        data, err = _read_json_dict(path)
        if err or data is None:
            continue
        files_inspected += 1
        chain_raw = data.get("chain")
        chain: list[str] = []
        if isinstance(chain_raw, list):
            chain = [str(item).strip() for item in chain_raw if str(item).strip()]
        if not chain:
            steps = data.get("steps")
            if isinstance(steps, list):
                for step in steps:
                    if isinstance(step, dict):
                        sub = str(step.get("sub_smartscript") or "").strip()
                        if sub:
                            chain.append(sub)
        if len(chain) < 2:
            continue
        for idx in range(len(chain) - 1):
            src, dst = chain[idx], chain[idx + 1]
            if not src or not dst:
                continue
            graph.setdefault(src, set()).add(dst)
            pairs_seen.setdefault((src, dst), []).append(path.name)

    cycles: list[str] = []
    seen_pairs: set[tuple[str, str]] = set()

    # Check direct mutual-recursion pairs (meta-A-to-B <-> meta-B-to-A)
    for (src, dst) in sorted(pairs_seen.keys()):
        if src == dst:
            cycles.append(f"self_cycle:{src}->{dst}")
            continue
        if (dst, src) in pairs_seen:
            canon = (min(src, dst), max(src, dst))
            if canon not in seen_pairs:
                seen_pairs.add(canon)
                cycles.append(f"mutual_recursion:{canon[0]}<->{canon[1]}")

    # General DFS cycle detection for 3+ node cycles
    color: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    path_stack: list[str] = []

    def _dfs(node: str) -> None:
        color[node] = 1
        path_stack.append(node)
        for nxt in sorted(graph.get(node, ())):
            state = color.get(nxt, 0)
            if state == 1:
                cycle_slice = path_stack[path_stack.index(nxt) :]
                if len(cycle_slice) >= 3:
                    cycles.append(f"cycle:{'->'.join([*cycle_slice, nxt])}")
            elif state == 0:
                _dfs(nxt)
        path_stack.pop()
        color[node] = 2

    for node in sorted(graph.keys()):
        if color.get(node, 0) == 0:
            _dfs(node)

    return sorted(set(cycles)), files_inspected


def _evaluate_loop1_smartscript_adoption(ops_dir: Path) -> dict[str, Any]:
    cockpit_path = ops_dir / "smartscript_adoption_cockpit.json"
    comp_dir = ops_dir / "smartscripts" / "compositions"
    violations: list[str] = []

    data, err = _read_json_dict(cockpit_path)
    status_val = ""
    tier_mix = {"S0": 0, "S1": 0, "S2": 0}
    gear_mix_non_plumbing = {"S0": 0, "S1": 0, "S2": 0}
    tier_total = 0
    plumbing_runs = 0
    real_workflow_runs = 0
    newly_crystallized_count = 0
    api_keys_configured = bool(
        os.environ.get("JEV_API_KEY", "").strip()
        or os.environ.get("OPENROUTER_API_KEY", "").strip()
    )

    if err or data is None:
        violations.append(f"smartscript_adoption:cockpit_{err or 'missing'}")
    else:
        status_val = str(data.get("status") or "").strip().upper()
        if status_val != "MEASURED":
            violations.append(
                f"smartscript_adoption:status_not_measured(got={status_val or 'EMPTY'})"
            )
        raw_mix = data.get("tier_mix")
        if isinstance(raw_mix, dict):
            for tier in ("S0", "S1", "S2"):
                raw_n = raw_mix.get(tier, 0)
                if isinstance(raw_n, (int, float)) and not isinstance(raw_n, bool):
                    tier_mix[tier] = int(raw_n)
        tier_total = tier_mix["S0"] + tier_mix["S1"] + tier_mix["S2"]
        if tier_total <= 0:
            violations.append("smartscript_adoption:tier_mix_empty(S0+S1+S2==0)")

        raw_plumbing = data.get("plumbing_runs")
        if isinstance(raw_plumbing, (int, float)) and not isinstance(raw_plumbing, bool):
            plumbing_runs = int(raw_plumbing)

        raw_np_mix = data.get("gear_mix_non_plumbing")
        if isinstance(raw_np_mix, dict):
            for tier in ("S0", "S1", "S2"):
                raw_n = raw_np_mix.get(tier, 0)
                if isinstance(raw_n, (int, float)) and not isinstance(raw_n, bool):
                    gear_mix_non_plumbing[tier] = int(raw_n)
        else:
            gear_mix_non_plumbing = dict(tier_mix)

        raw_real = data.get("real_workflow_runs")
        if isinstance(raw_real, (int, float)) and not isinstance(raw_real, bool):
            real_workflow_runs = int(raw_real)
        else:
            real_workflow_runs = sum(gear_mix_non_plumbing.values())

        raw_cryst = data.get("newly_crystallized_count")
        if isinstance(raw_cryst, (int, float)) and not isinstance(raw_cryst, bool):
            newly_crystallized_count = int(raw_cryst)

        if real_workflow_runs <= 0:
            violations.append(
                "smartscript_adoption:zero_real_workflow_runs(real_workflow_runs==0)"
            )
        non_plumbing_s1_s2 = gear_mix_non_plumbing["S1"] + gear_mix_non_plumbing["S2"]
        if api_keys_configured and non_plumbing_s1_s2 == 0:
            violations.append(
                "smartscript_adoption:zero_s1_s2_with_api_keys(S1+S2==0)"
            )

    cycles, comp_count = _inspect_composition_cycles(comp_dir)
    for cyc in cycles:
        violations.append(f"smartscript_adoption:{cyc}")

    return {
        "healthy": len(violations) == 0,
        "status": "HEALTHY" if not violations else "UNHEALTHY",
        "cockpit_path": str(cockpit_path),
        "cockpit_status": status_val or None,
        "tier_mix": tier_mix,
        "tier_mix_total": tier_total,
        "plumbing_runs": plumbing_runs,
        "real_workflow_runs": real_workflow_runs,
        "gear_mix_non_plumbing": gear_mix_non_plumbing,
        "newly_crystallized_count": newly_crystallized_count,
        "api_keys_configured": api_keys_configured,
        "compositions_inspected": comp_count,
        "composition_cycles": cycles,
        "violations": violations,
    }


def _evaluate_loop2_specialization(
    repo_root: Path,
    ops_dir: Path,
    *,
    now_utc: datetime,
    staleness_hours: float,
) -> dict[str, Any]:
    violations: list[str] = []

    roles_outcomes_path = ops_dir / "roles" / "outcomes.jsonl"
    spec_dir = ops_dir / "specialization"
    spec_outcomes_path = spec_dir / "role_outcomes.jsonl"
    auto_evolve_path = spec_dir / ".auto_evolve_state.json"
    squads_path = spec_dir / "squads.jsonl"

    roles_rows, roles_parse_err, roles_err = _iter_jsonl_dicts(roles_outcomes_path)
    roles_count = len(roles_rows)
    roles_latest = _latest_timestamp(roles_rows, roles_outcomes_path if roles_err is None else None)
    if roles_err == "missing":
        violations.append("specialization:roles_outcomes_missing")
    elif roles_err:
        violations.append(f"specialization:roles_outcomes_{roles_err}")
    elif roles_count == 0:
        violations.append("specialization:roles_outcomes_empty")
    elif _is_stale(roles_latest, now_utc=now_utc, staleness_hours=staleness_hours):
        violations.append("specialization:roles_outcomes_stale")

    spec_rows, spec_parse_err, spec_err = _iter_jsonl_dicts(spec_outcomes_path)
    spec_count = len(spec_rows)
    spec_latest = _latest_timestamp(spec_rows, spec_outcomes_path if spec_err is None else None)
    if spec_err == "missing":
        violations.append("specialization:role_outcomes_missing")
    elif spec_err:
        violations.append(f"specialization:role_outcomes_{spec_err}")
    elif spec_count == 0:
        violations.append("specialization:role_outcomes_empty")
    elif _is_stale(spec_latest, now_utc=now_utc, staleness_hours=staleness_hours):
        violations.append("specialization:role_outcomes_stale")

    evolve_data, evolve_err = _read_json_dict(auto_evolve_path)
    evolve_latest: datetime | None = None
    if evolve_err or evolve_data is None:
        violations.append(f"specialization:auto_evolve_state_{evolve_err or 'missing'}")
    else:
        for key in _TIMESTAMP_KEYS:
            dt = _parse_iso_utc(evolve_data.get(key))
            if dt is not None:
                evolve_latest = dt
                break
        if evolve_latest is None:
            evolve_latest = _latest_timestamp([], auto_evolve_path)
        tick_count = evolve_data.get("tick_count")
        if isinstance(tick_count, int) and not isinstance(tick_count, bool) and tick_count <= 0:
            violations.append("specialization:auto_evolve_zero_ticks")
        if _is_stale(evolve_latest, now_utc=now_utc, staleness_hours=staleness_hours):
            violations.append("specialization:auto_evolve_state_stale")

    stack_info = _detect_repo_stacks(repo_root)
    markers = stack_info["marker_counts"]
    squad_rows, _squad_parse_err, squad_err = _iter_jsonl_dicts(squads_path)
    wrong_stack_squads: list[str] = []
    polluted_globs: list[str] = []

    if squad_err is None:
        for row in squad_rows:
            squad_id = str(row.get("squad_id") or row.get("id") or "").strip().lower()
            domain_sig = str(row.get("domain_signature") or "").strip().lower()
            label = squad_id or domain_sig
            if ("blood-native" in squad_id or "blood-native" in domain_sig) and markers["blood"] == 0:
                wrong_stack_squads.append(f"{label}(no_blood_markers)")
            if ("godot-gdscript" in squad_id or "godot-gdscript" in domain_sig) and markers["godot"] == 0:
                wrong_stack_squads.append(f"{label}(no_godot_markers)")
            if (
                "cloudflare-workers" in squad_id or "cloudflare-workers" in domain_sig
            ) and markers["cloudflare_workers"] == 0:
                wrong_stack_squads.append(f"{label}(no_wrangler_markers)")

            members = row.get("members")
            if isinstance(members, list):
                for member in members:
                    if not isinstance(member, dict):
                        continue
                    globs = member.get("owned_globs")
                    if not isinstance(globs, list):
                        continue
                    for glob_item in globs:
                        glob_str = str(glob_item).strip()
                        if any(tok in glob_str.lower() for tok in _POLLUTED_GLOB_TOKENS):
                            polluted_globs.append(f"{label}:{glob_str}")

            top_globs = row.get("owned_globs")
            if isinstance(top_globs, list):
                for glob_item in top_globs:
                    glob_str = str(glob_item).strip()
                    if any(tok in glob_str.lower() for tok in _POLLUTED_GLOB_TOKENS):
                        polluted_globs.append(f"{label}:{glob_str}")

    wrong_stack_squads = sorted(set(wrong_stack_squads))
    polluted_globs = sorted(set(polluted_globs))
    for item in wrong_stack_squads:
        violations.append(f"specialization:wrong_stack_squad({item})")
    for item in polluted_globs:
        violations.append(f"specialization:polluted_glob({item})")

    return {
        "healthy": len(violations) == 0,
        "status": "HEALTHY" if not violations else "UNHEALTHY",
        "roles_outcomes_count": roles_count,
        "roles_outcomes_parse_errors": roles_parse_err,
        "roles_outcomes_latest_utc": roles_latest.isoformat() if roles_latest else None,
        "spec_outcomes_count": spec_count,
        "spec_outcomes_parse_errors": spec_parse_err,
        "spec_outcomes_latest_utc": spec_latest.isoformat() if spec_latest else None,
        "auto_evolve_latest_utc": evolve_latest.isoformat() if evolve_latest else None,
        "detected_stacks": stack_info["stacks"],
        "marker_counts": markers,
        "squads_inspected": len(squad_rows),
        "wrong_stack_squads": wrong_stack_squads,
        "polluted_globs": polluted_globs,
        "violations": violations,
    }


def _evaluate_loop3_capability_ledger(ops_dir: Path) -> dict[str, Any]:
    ledger_path = ops_dir / "capability_ledger.jsonl"
    rows, parse_errors, err = _iter_jsonl_dicts(ledger_path)
    violations: list[str] = []

    ss_hits = 0
    spec_hits = 0
    if err:
        violations.append(f"capability_ledger:{err}")
    else:
        for row in rows:
            kind = str(row.get("kind") or "").strip().lower()
            ident = " ".join(
                str(row.get(k) or "")
                for k in ("organ", "organ_id", "capability_id")
            ).lower()
            if kind == "smartscript":
                ss_hits += 1
            if (
                kind == "specialization"
                or "specializ" in ident
                or "overlay" in ident
                or "squad" in ident
            ):
                spec_hits += 1
        if ss_hits == 0:
            violations.append("capability_ledger:zero_smartscript_hits(ss_hits==0)")
        if spec_hits == 0:
            violations.append("capability_ledger:zero_specialization_hits(spec_hits==0)")

    return {
        "healthy": len(violations) == 0,
        "status": "HEALTHY" if not violations else "UNHEALTHY",
        "ledger_path": str(ledger_path),
        "rows_inspected": len(rows),
        "parse_errors": parse_errors,
        "ss_hits": ss_hits,
        "spec_hits": spec_hits,
        "violations": violations,
    }


def _classify_routing_engine(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    val = raw.strip().lower()
    if not val:
        return None
    if any(tok in val for tok in ("python", "fallback", "legacy")):
        return "python_fallback"
    if any(tok in val for tok in ("native", "blood", "rust", "compiled", "s0_native")):
        return "native"
    return None


def _extract_routing_engine(row: dict[str, Any]) -> str | None:
    for key in ("routing_engine", "engine"):
        classified = _classify_routing_engine(row.get(key))
        if classified is not None:
            return classified
    detail = row.get("detail")
    if isinstance(detail, dict):
        for key in ("routing_engine", "engine"):
            classified = _classify_routing_engine(detail.get(key))
            if classified is not None:
                return classified
    return None


def _extract_row_timestamp(row: dict[str, Any]) -> datetime | None:
    for key in (*_TIMESTAMP_KEYS, "ts", "timestamp"):
        dt = _parse_iso_utc(row.get(key))
        if dt is not None:
            return dt
    detail = row.get("detail")
    if isinstance(detail, dict):
        for key in (*_TIMESTAMP_KEYS, "ts", "timestamp"):
            dt = _parse_iso_utc(detail.get(key))
            if dt is not None:
                return dt
    return None


def _evaluate_loop4_native_routing(
    ops_dir: Path,
    *,
    min_native_hit_rate: float,
    now_utc: datetime | None = None,
    window_hours: float | None = DEFAULT_NATIVE_ROUTING_WINDOW_HOURS,
) -> dict[str, Any]:
    candidates: list[Path] = []
    for name in (
        "capability_ledger.jsonl",
        "bus_routing_receipts.jsonl",
        "routing_ledger.jsonl",
    ):
        p = ops_dir / name
        if p.is_file():
            candidates.append(p)
    for p in sorted(ops_dir.glob("auto_transmission*.jsonl")):
        if p.is_file() and p not in candidates:
            candidates.append(p)
    telemetry_dir = ops_dir / "telemetry"
    if telemetry_dir.is_dir():
        for p in sorted(telemetry_dir.rglob("*.jsonl")):
            if p.is_file() and p not in candidates:
                candidates.append(p)

    now = now_utc or datetime.now(timezone.utc)
    use_window = window_hours is not None and float(window_hours) > 0.0
    cutoff = (now - timedelta(hours=float(window_hours))) if use_window else None

    native_hits = 0
    python_fallback_hits = 0
    historical_excluded_events = 0
    untimestamped_events = 0
    sources_scanned: list[str] = []

    for path in candidates:
        rows, _parse_err, err = _iter_jsonl_dicts(path)
        if err is not None:
            continue
        sources_scanned.append(path.name)
        for row in rows:
            cls = _extract_routing_engine(row)
            if cls is None:
                continue
            if cutoff is not None:
                row_ts = _extract_row_timestamp(row)
                if row_ts is None:
                    untimestamped_events += 1
                elif row_ts < cutoff:
                    historical_excluded_events += 1
                    continue
            if cls == "native":
                native_hits += 1
            elif cls == "python_fallback":
                python_fallback_hits += 1

    total = native_hits + python_fallback_hits
    hit_rate = round(native_hits / total, 4) if total > 0 else None
    violations: list[str] = []

    if total == 0:
        violations.append("native_routing:dormant(total_routing_events==0)")
    elif native_hits == 0:
        violations.append("native_routing:python_fallback_only(native_hits==0)")
    elif hit_rate is not None and hit_rate < min_native_hit_rate:
        violations.append(
            f"native_routing:hit_rate_below_threshold(rate={hit_rate}<{min_native_hit_rate})"
        )

    return {
        "healthy": len(violations) == 0,
        "status": "HEALTHY" if not violations else "UNHEALTHY",
        "sources_scanned": sources_scanned,
        "native_hits": native_hits,
        "python_fallback_hits": python_fallback_hits,
        "total_routing_events": total,
        "native_hit_rate": hit_rate,
        "min_native_hit_rate": min_native_hit_rate,
        "window_hours": float(window_hours) if use_window else None,
        "window_cutoff_utc": cutoff.isoformat() if cutoff is not None else None,
        "historical_excluded_events": historical_excluded_events,
        "untimestamped_events": untimestamped_events,
        "violations": violations,
    }


def format_scorecard(report: dict[str, Any]) -> str:
    """Render a concise human-readable COMPOUNDING_VITALITY scorecard."""
    loops = report.get("loops", {})
    l1 = loops.get("smartscript_adoption", {})
    l2 = loops.get("specialization_outcomes", {})
    l3 = loops.get("capability_ledger", {})
    l4 = loops.get("native_routing_cutover", {})
    np_mix = l1.get("gear_mix_non_plumbing") or {"S0": 0, "S1": 0, "S2": 0}
    mix_str = f"{np_mix.get('S0', 0)}/{np_mix.get('S1', 0)}/{np_mix.get('S2', 0)}"
    lines = [
        f"COMPOUNDING_VITALITY :: {report.get('overall_status', 'UNKNOWN')} ({report.get('repo_root', '')})",
        f"  [1] SmartScript Adoption   : {l1.get('status')} (status={l1.get('cockpit_status')}, tier_total={l1.get('tier_mix_total')}, plumbing={l1.get('plumbing_runs', 0)}, real_workflows={l1.get('real_workflow_runs', 0)}, non_plumbing_mix={mix_str}, crystallized={l1.get('newly_crystallized_count', 0)}, cycles={len(l1.get('composition_cycles', []))})",
        f"  [2] Specialization/Evolve  : {l2.get('status')} (roles={l2.get('roles_outcomes_count')}, spec={l2.get('spec_outcomes_count')}, wrong_stack={len(l2.get('wrong_stack_squads', []))}, bad_globs={len(l2.get('polluted_globs', []))})",
        f"  [3] Capability Ledger      : {l3.get('status')} (ss_hits={l3.get('ss_hits')}, spec_hits={l3.get('spec_hits')})",
        f"  [4] Native Routing Cutover : {l4.get('status')} (native={l4.get('native_hits')}, fallback={l4.get('python_fallback_hits')}, rate={l4.get('native_hit_rate')})",
    ]
    violations = report.get("violations") or []
    if violations:
        lines.append(f"  Violations ({len(violations)}):")
        for item in violations:
            lines.append(f"    - {item}")
    return "\n".join(lines)


def evaluate_compounding_vitality(
    repo_root: Path | str,
    *,
    strict: bool = False,
    staleness_hours: float = DEFAULT_STALENESS_HOURS,
    min_native_hit_rate: float = DEFAULT_MIN_NATIVE_HIT_RATE,
    native_routing_window_hours: float | None = DEFAULT_NATIVE_ROUTING_WINDOW_HOURS,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate all 4 live compounding loops for ``repo_root``."""
    root = Path(repo_root).resolve()
    ops_dir = root / ".ops"
    now = now_utc or datetime.now(timezone.utc)

    loop1 = _evaluate_loop1_smartscript_adoption(ops_dir)
    loop2 = _evaluate_loop2_specialization(
        root,
        ops_dir,
        now_utc=now,
        staleness_hours=staleness_hours,
    )
    loop3 = _evaluate_loop3_capability_ledger(ops_dir)
    loop4 = _evaluate_loop4_native_routing(
        ops_dir,
        min_native_hit_rate=min_native_hit_rate,
        now_utc=now,
        window_hours=native_routing_window_hours,
    )

    loops = {
        "smartscript_adoption": loop1,
        "specialization_outcomes": loop2,
        "capability_ledger": loop3,
        "native_routing_cutover": loop4,
    }
    violations: list[str] = []
    for loop_data in loops.values():
        violations.extend(loop_data["violations"])

    healthy = len(violations) == 0
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "report_type": REPORT_TYPE,
        "repo_root": str(root),
        "strict": bool(strict),
        "overall_status": "HEALTHY" if healthy else "UNHEALTHY",
        "healthy": healthy,
        "exit_code": 0 if (healthy or not strict) else 1,
        "loops": loops,
        "violations": violations,
    }
    report["scorecard_text"] = format_scorecard(report)
    return report


def _seed_healthy_ops(root: Path, *, now_utc: datetime | None = None) -> None:
    now = (now_utc or datetime.now(timezone.utc)).isoformat()
    (root / "pyproject.toml").write_text("[project]\nname = 'smoke'\n", encoding="utf-8")
    ops = root / ".ops"
    (ops / "roles").mkdir(parents=True, exist_ok=True)
    (ops / "specialization").mkdir(parents=True, exist_ok=True)
    (ops / "smartscripts" / "compositions").mkdir(parents=True, exist_ok=True)

    (ops / "smartscript_adoption_cockpit.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "status": "MEASURED",
                "tier_mix": {"S0": 5, "S1": 2, "S2": 1},
            }
        ),
        encoding="utf-8",
    )
    (ops / "roles" / "outcomes.jsonl").write_text(
        json.dumps({"role": "builder", "outcome": "pass", "ts_utc": now}) + "\n",
        encoding="utf-8",
    )
    (ops / "specialization" / "role_outcomes.jsonl").write_text(
        json.dumps({"role": "builder", "outcome": "pass", "ts_utc": now}) + "\n",
        encoding="utf-8",
    )
    (ops / "specialization" / ".auto_evolve_state.json").write_text(
        json.dumps({"last_tick_utc": now, "tick_count": 1}),
        encoding="utf-8",
    )
    (ops / "specialization" / "squads.jsonl").write_text(
        json.dumps(
            {
                "squad_id": "core-squad",
                "domain_signature": "core-squad",
                "members": [{"owned_globs": ["src/**"]}],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (ops / "capability_ledger.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"kind": "smartscript", "organ": "pre-pr-verify", "routing_engine": "native_blood"}),
                json.dumps({"kind": "specialization", "organ": "specialization_selector", "routing_engine": "native_blood"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def _run_l2_smoke() -> tuple[bool, str, dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="fp_comp_vitality_") as tmp:
        dormant_dir = Path(tmp) / "dormant"
        dormant_dir.mkdir(parents=True, exist_ok=True)
        dormant_report = evaluate_compounding_vitality(dormant_dir, strict=True)

        healthy_dir = Path(tmp) / "healthy"
        healthy_dir.mkdir(parents=True, exist_ok=True)
        _seed_healthy_ops(healthy_dir)
        healthy_report = evaluate_compounding_vitality(healthy_dir, strict=True)

    ok = (
        dormant_report["healthy"] is False
        and dormant_report["exit_code"] == 1
        and healthy_report["healthy"] is True
        and healthy_report["exit_code"] == 0
    )
    detail = (
        "Compounding vitality L2 smoke passed (dormant fails strict, seeded healthy passes)."
        if ok
        else "Compounding vitality L2 smoke failed invariant check."
    )
    return ok, detail, {
        "dormant_exit_code": dormant_report["exit_code"],
        "dormant_violations": len(dormant_report["violations"]),
        "healthy_exit_code": healthy_report["exit_code"],
    }


def dogfood_compounding_vitality(
    sandbox_root: Path,
    package_root: Path,
    active_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Run zero-mock L2 smoke inside ``sandbox_root``."""
    del package_root, active_cfg
    ok, detail, evidence = _run_l2_smoke()
    return {
        "ok": ok,
        "detail": detail,
        "elapsed_ms": 0.0,
        "evidence": {**evidence, "sandbox_root": str(sandbox_root)},
    }


@register_organ_probe(
    id="compounding_vitality",
    name="Compounding Vitality Gate",
    required=True,
    optional_until_merged=False,
    order=85,
    dogfood_fn=dogfood_compounding_vitality,
)
def audit_compounding_vitality(ctx: OrganProbeContext) -> dict[str, Any]:
    """Evaluate the Compounding Vitality Gate across L1/L2/L3/L4."""
    probe_file = Path(__file__).resolve()
    l1 = _make_level(
        "pass",
        "Compounding vitality probe registered as required default-on organ probe.",
        {"probe_file": str(probe_file)},
    )
    l2_ok, l2_detail, l2_evidence = _run_l2_smoke()
    l2 = _make_level("pass" if l2_ok else "fail", l2_detail, l2_evidence)
    l3 = _l3_level_from_shared(ctx.init_res)

    live_report = evaluate_compounding_vitality(ctx.repo_root, strict=False)
    l4_status = "pass" if live_report["healthy"] else "warn"
    l4_detail = (
        "All 4 live compounding loops are healthy."
        if live_report["healthy"]
        else f"{len(live_report['violations'])} compounding vitality violation(s) detected."
    )
    l4 = _make_level(
        l4_status,
        l4_detail,
        {
            "report_type": REPORT_TYPE,
            "overall_status": live_report["overall_status"],
            "violations": live_report["violations"],
        },
    )

    return _rollup_organ(
        ctx.spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=ctx.has_prior_waves,
        reason_override=live_report["scorecard_text"] if not live_report["healthy"] else None,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="compounding_vitality_probe",
        description="Evaluate live anti-monkey-paw COMPOUNDING_VITALITY gate across .ops/.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Target repository root containing .ops/ (supports enrolled downstream repos).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Return exit code 1 if any compounding loop is missing, dormant, stale, fallback-dominated, or polluted.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="emit_json",
        help="Emit structured COMPOUNDING_VITALITY JSON instead of scorecard text.",
    )
    parser.add_argument(
        "--staleness-hours",
        type=float,
        default=DEFAULT_STALENESS_HOURS,
        help="Max age in hours before outcomes or auto-evolve state are flagged stale.",
    )
    parser.add_argument(
        "--min-native-hit-rate",
        type=float,
        default=DEFAULT_MIN_NATIVE_HIT_RATE,
        help="Minimum healthy ratio of native routing hits over total routing events.",
    )
    parser.add_argument(
        "--native-routing-window-hours",
        type=float,
        default=DEFAULT_NATIVE_ROUTING_WINDOW_HOURS,
        help="Trailing window in hours for Loop 4 native routing receipts (<=0 evaluates all-time history).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    report = evaluate_compounding_vitality(
        args.repo_root,
        strict=args.strict,
        staleness_hours=args.staleness_hours,
        min_native_hit_rate=args.min_native_hit_rate,
        native_routing_window_hours=args.native_routing_window_hours,
    )
    if args.emit_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(report["scorecard_text"])
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
