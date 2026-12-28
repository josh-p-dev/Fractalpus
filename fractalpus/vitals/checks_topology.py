"""Topology and parallelism anti-serial auditor for Fractalpus org vitals."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.vitals.checks_astra import (
    _discover_sibling_ops_runs_dirs,
)
from fractalpus.vitals.common import (
    _TOPO_CHILD_COUNT_KEYS,
    _TOPO_CHILD_REF_KEYS,
    _TOPO_COORDINATOR_TIERS,
    _TOPO_NON_BUILDER_ROLES,
    _TOPO_TOUCHED_COUNT_KEYS,
    _TOPO_TOUCHED_LIST_KEYS,
    _parse_iso_utc,
    _read_json_object,
    _safe_int,
)

def _is_retired_record(record: Mapping[str, Any]) -> bool:
    """Return True if a topology record marks a retired, archived, or inactive node."""
    if record.get("retired") is True or record.get("archived") is True or record.get("active") is False:
        return True
    status = str(record.get("status") or "").strip().lower()
    return status == "retired"


def _is_sniper_record(record: Mapping[str, Any]) -> bool:
    """Return True if a record is explicitly marked as a sniper slot/role."""
    if record.get("is_sniper") is True or record.get("sniper") is True:
        return True
    role = str(record.get("role") or "").strip().lower()
    mode = str(record.get("mode") or "").strip().lower()
    slot = str(record.get("slot") or record.get("name") or "").strip().lower()
    return role == "sniper" or mode == "sniper" or "sniper" in slot


def _has_real_leaf_fanout(
    rec: Mapping[str, Any] | None,
    cur_children: set[str],
) -> bool:
    """Return True only when the chain terminus fans out in parallel (>= 2 leaf subagents)."""
    if len(cur_children) >= 2:
        return True
    if not isinstance(rec, Mapping):
        return False
    for key in ("l3_subagents_count", "subagents_spawned", "subagent_spawns"):
        val = _safe_int(rec.get(key))
        if val is not None and val >= 2:
            return True
    return False


def _normalize_level(raw: Any) -> str:
    text = str(raw or "").strip().upper()
    if text in {"L0", "L1", "L2", "L3", "L4"}:
        return text
    return ""


def _record_cid(record: Mapping[str, Any]) -> str:
    for key in ("cid", "conversation_id", "agent_id"):
        val = str(record.get(key) or "").strip()
        if val:
            return val
    return ""


def _record_slot(record: Mapping[str, Any]) -> str:
    for key in ("slot", "name", "role", "id"):
        val = str(record.get(key) or "").strip()
        if val:
            return val
    return ""


def _extract_child_refs(record: Mapping[str, Any]) -> list[str]:
    refs: list[str] = []
    for key in ("children", "child_cids", "lanes"):
        raw = record.get(key)
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
            continue
        for item in raw:
            if isinstance(item, str) and item.strip():
                refs.append(item.strip())
            elif isinstance(item, Mapping):
                cid = _record_cid(item) or _record_slot(item)
                if cid:
                    refs.append(cid)
    return refs


def _extract_touched_files_count(record: Mapping[str, Any]) -> int:
    best = 0
    for key in _TOPO_TOUCHED_LIST_KEYS:
        raw = record.get(key)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            best = max(best, len(raw))
    for key in _TOPO_TOUCHED_COUNT_KEYS:
        val = _safe_int(record.get(key))
        if val is not None:
            best = max(best, val)
    return best


def _extract_child_count(record: Mapping[str, Any]) -> int | None:
    """Return explicit child count telemetry, or ``None`` when no child telemetry keys exist."""
    for key in _TOPO_CHILD_COUNT_KEYS:
        raw = record.get(key)
        val = _safe_int(raw)
        if val is not None:
            return val
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            return len(raw)
    if any(
        key in record
        and isinstance(record.get(key), Sequence)
        and not isinstance(record.get(key), (str, bytes))
        for key in _TOPO_CHILD_REF_KEYS
    ):
        return len(_extract_child_refs(record))
    return None


def _iter_bounded_json_files(
    roots: Sequence[Path],
    *,
    max_depth: int = 4,
    max_dirs: int = 200,
    max_files: int = 400,
    deadline: float | None = None,
    budget_hit: list[bool] | None = None,
) -> list[Path]:
    """Bounded BFS scan returning deduplicated JSON file paths without per-entry ``resolve()`` calls."""
    from collections import deque

    seen_dirs: set[str] = set()
    seen_files: set[str] = set()
    results: list[Path] = []
    queue: deque[tuple[Path, int]] = deque()
    for r in roots:
        if deadline is not None and time.perf_counter() >= deadline:
            if budget_hit is not None:
                budget_hit[0] = True
            return results
        if not r.is_dir():
            continue
        try:
            queue.append((r.resolve(), 0))
        except OSError:
            queue.append((r, 0))
    dirs_visited = 0

    while queue and dirs_visited < max_dirs and len(results) < max_files:
        if deadline is not None and time.perf_counter() >= deadline:
            if budget_hit is not None:
                budget_hit[0] = True
            break
        cur_dir, depth = queue.popleft()
        dir_key = os.path.normcase(str(cur_dir))
        if dir_key in seen_dirs:
            continue
        seen_dirs.add(dir_key)
        dirs_visited += 1

        subdirs: list[Path] = []
        files: list[Path] = []
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    if deadline is not None and time.perf_counter() >= deadline:
                        if budget_hit is not None:
                            budget_hit[0] = True
                        return results
                    if len(results) + len(files) >= max_files and depth >= max_depth:
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if depth < max_depth:
                                subdirs.append(Path(entry.path))
                        elif entry.name.lower().endswith(".json") and entry.is_file(follow_symlinks=False):
                            files.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue

        if files:
            files.sort(key=lambda p: p.name.lower())
            for f in files:
                if len(results) >= max_files:
                    break
                fkey = os.path.normcase(str(f))
                if fkey not in seen_files:
                    seen_files.add(fkey)
                    results.append(f)

        if depth < max_depth and subdirs:
            subdirs.sort(key=lambda p: p.name.lower())
            for sd in subdirs:
                queue.append((sd, depth + 1))
    return results


def _classify_topology_artifact(path: Path, shift_root_prefixes: Sequence[str]) -> str:
    name_low = path.name.lower()
    if name_low == "done.json":
        return "done"
    if name_low.startswith("manifest") and name_low.endswith(".json"):
        return "manifest"
    if shift_root_prefixes:
        norm_path = os.path.normcase(str(path))
        for prefix in shift_root_prefixes:
            if norm_path.startswith(prefix):
                return "shift"
    if "shifts" in {p.lower() for p in path.parts}:
        return "shift"
    return "other"


def _emit_topology_telemetry(
    *,
    target_ops: Path,
    status: str,
    artifacts_scanned: int,
    alarms_count: int,
    elapsed_ms: float,
) -> None:
    """Emit default-ON DecisionContractV1 + DecisionEffectV1 telemetry (fail-open)."""
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    if not (target_ops.is_dir() or env_ops):
        return
    eff_ops = None if env_ops else target_ops
    organ_id = "fractalpus.vitals.checks_topology"
    effective = artifacts_scanned > 0
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            organ_id,
            phase="session_start",
            invoked=True,
            effective=effective,
            provenance="live_execution",
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": organ_id,
                "identified_consumer": "fractalpus.vitals.runner",
                "activation_mechanism": "session_start:run_vitals",
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "producer_id": organ_id,
                "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                "provenance": "live_execution",
                "crash_count": 0,
                "behavioral_delta": {
                    "changed": effective,
                    "before": "unaudited",
                    "after": f"status={status}:artifacts={artifacts_scanned}:alarms={alarms_count}",
                    "receipt_id": f"topology:{status}:{artifacts_scanned}:{alarms_count}",
                },
            },
            detail={
                "surface": "session_start",
                "event": "vitals.topology_parallelism.audited",
                "status": status,
                "artifacts_scanned": artifacts_scanned,
                "alarms_count": alarms_count,
                "elapsed_ms": elapsed_ms,
            },
            ops_dir=eff_ops,
        )
    except Exception:
        return


def _check_topology_parallelism(
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    shifts_dir: Path | str | None = None,
    runs_dir: Path | str | None = None,
    extra_dirs: Sequence[Path | str] | None = None,
    max_depth: int = 4,
    max_dirs: int = 200,
    max_files: int = 400,
    max_elapsed_ms: float = 70.0,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Bounded local scan for anti-serial topology and coordinator churn alarms."""
    t0 = time.perf_counter()
    deadline = t0 + max(0.0, float(max_elapsed_ms)) / 1000.0
    budget_hit = [False]

    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    target_ops = Path(ops_dir).expanduser() if ops_dir is not None else (root / ".ops")

    explicit_mode = shifts_dir is not None or runs_dir is not None or bool(extra_dirs)
    scan_roots: list[Path] = []
    shift_roots: list[Path] = []

    if explicit_mode:
        if shifts_dir is not None:
            p = Path(shifts_dir).expanduser()
            scan_roots.append(p)
            shift_roots.append(p)
        if runs_dir is not None:
            scan_roots.append(Path(runs_dir).expanduser())
        if extra_dirs:
            for ed in extra_dirs:
                scan_roots.append(Path(ed).expanduser())
    else:
        default_shifts = target_ops / "shifts"
        if default_shifts.is_dir():
            scan_roots.append(default_shifts)
            shift_roots.append(default_shifts)
        default_runs = target_ops / "runs"
        if default_runs.is_dir():
            scan_roots.append(default_runs)
        for sib in _discover_sibling_ops_runs_dirs(target_ops):
            scan_roots.append(sib)

    shift_root_prefixes: list[str] = []
    for sr in shift_roots:
        try:
            sr_str = os.path.normcase(str(sr.resolve()))
        except OSError:
            continue
        if not sr_str.endswith(os.sep):
            sr_str += os.sep
        shift_root_prefixes.append(sr_str)

    candidate_files = _iter_bounded_json_files(
        scan_roots,
        max_depth=max_depth,
        max_dirs=max_dirs,
        max_files=max_files,
        deadline=deadline,
        budget_hit=budget_hit,
    )
    if not explicit_mode and not budget_hit[0] and target_ops.is_dir():
        seen_keys = {os.path.normcase(str(cf)) for cf in candidate_files}
        for tf in _iter_bounded_json_files(
            [target_ops],
            max_depth=0,
            max_dirs=1,
            max_files=max_files,
            deadline=deadline,
            budget_hit=budget_hit,
        ):
            tkey = os.path.normcase(str(tf))
            if tkey not in seen_keys:
                seen_keys.add(tkey)
                candidate_files.append(tf)

    alarm_counts: dict[str, int] = {
        "COORDINATOR_SERIAL_CHURN": 0,
        "HOLLOW_TELEPHONE_CHAIN": 0,
        "SERIAL_WATERFALL_WAVE": 0,
        "L3_SOLO_BUILDER": 0,
        "EXPIRED_CONSTRAINT": 0,
        "SUPERSEDED_CONSTRAINT": 0,
    }
    findings: list[dict[str, Any]] = []
    alarms: list[dict[str, str]] = []

    artifacts_scanned = 0
    manifests_scanned = 0
    shifts_scanned = 0
    done_scanned = 0

    records: list[dict[str, Any]] = []
    node_by_id: dict[str, dict[str, Any]] = {}
    retired_node_ids: set[str] = set()
    children_by_parent: dict[str, set[str]] = {}
    all_children_by_parent: dict[str, set[str]] = {}
    all_parents_by_child: dict[str, set[str]] = {}
    manifest_items: list[tuple[Path, dict[str, Any]]] = []

    def _register_node(rec: Mapping[str, Any], source_path: Path) -> None:
        node_id = _record_cid(rec) or _record_slot(rec)
        if node_id:
            parent_all = str(
                rec.get("parent_cid") or rec.get("parent_conversation_id") or ""
            ).strip()
            if parent_all:
                all_children_by_parent.setdefault(parent_all, set()).add(node_id)
                all_parents_by_child.setdefault(node_id, set()).add(parent_all)
            for cref in _extract_child_refs(rec):
                all_children_by_parent.setdefault(node_id, set()).add(cref)
                all_parents_by_child.setdefault(cref, set()).add(node_id)
        if _is_retired_record(rec):
            if node_id:
                retired_node_ids.add(node_id)
                node_by_id.pop(node_id, None)
            return
        if node_id and node_id in retired_node_ids:
            return
        if node_id:
            if node_id not in node_by_id:
                node_by_id[node_id] = dict(rec)
            parent = str(
                rec.get("parent_cid") or rec.get("parent_conversation_id") or ""
            ).strip()
            if parent and parent not in retired_node_ids:
                children_by_parent.setdefault(parent, set()).add(node_id)
            for cref in _extract_child_refs(rec):
                if cref not in retired_node_ids:
                    children_by_parent.setdefault(node_id, set()).add(cref)
        records.append({**dict(rec), "_source_path": str(source_path)})

    for path in candidate_files:
        if time.perf_counter() >= deadline:
            budget_hit[0] = True
            break
        kind = _classify_topology_artifact(path, shift_root_prefixes)
        if kind == "other":
            continue
        obj = _read_json_object(path)
        if obj is None:
            continue
        artifacts_scanned += 1
        if kind == "manifest":
            manifests_scanned += 1
            manifest_items.append((path, obj))
            raw_lanes = obj.get("lanes")
            if isinstance(raw_lanes, Sequence) and not isinstance(raw_lanes, (str, bytes)):
                for lane in raw_lanes:
                    if isinstance(lane, Mapping):
                        _register_node(lane, path)
            _register_node(obj, path)
        elif kind == "shift":
            shifts_scanned += 1
            _register_node(obj, path)
        elif kind == "done":
            done_scanned += 1
            _register_node(obj, path)

    partial_coverage = bool(budget_hit[0])
    if artifacts_scanned == 0:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        _emit_topology_telemetry(
            target_ops=target_ops,
            status="no_opportunity",
            artifacts_scanned=0,
            alarms_count=0,
            elapsed_ms=elapsed_ms,
        )
        return (
            {
                "status": "no_opportunity",
                "artifacts_scanned": 0,
                "manifests_scanned": 0,
                "shifts_scanned": 0,
                "done_scanned": 0,
                "alarm_counts": alarm_counts,
                "findings": [],
                "partial_coverage": partial_coverage,
                "elapsed_ms": elapsed_ms,
            },
            [],
        )

    def _emit_alarm(code: str, detail: str, finding: dict[str, Any]) -> None:
        alarm_counts[code] = alarm_counts.get(code, 0) + 1
        findings.append({"code": code, **finding})
        alarms.append({"code": code, "severity": "alarm", "detail": detail})

    # 1. COORDINATOR_SERIAL_CHURN
    seen_churn: set[tuple[str, str, str]] = set()
    for rec in records:
        level = _normalize_level(rec.get("level") or rec.get("tier"))
        if level not in _TOPO_COORDINATOR_TIERS:
            continue
        if _is_sniper_record(rec):
            continue
        steps = _safe_int(rec.get("steps")) or 0
        ops_steps = _safe_int(rec.get("ops_steps")) or 0
        child_count = _extract_child_count(rec)
        if child_count is None:
            continue
        is_churn = (steps > 35 and child_count <= 1) or (
            level == "L1" and ops_steps > 25 and child_count == 0
        )
        if not is_churn:
            continue
        slot = _record_slot(rec)
        cid = _record_cid(rec)
        dedup_key = (slot, cid, level)
        if dedup_key in seen_churn:
            continue
        seen_churn.add(dedup_key)
        _emit_alarm(
            "COORDINATOR_SERIAL_CHURN",
            (
                f"Coordinator serial churn detected (slot={slot}, cid={cid}, "
                f"level={level}, steps={steps}, child_count={child_count})."
            ),
            {
                "slot": slot,
                "cid": cid,
                "level": level,
                "steps": steps,
                "ops_steps": ops_steps,
                "child_count": child_count,
            },
        )

    # 2. HOLLOW_TELEPHONE_CHAIN
    def _is_sprint_or_research_record(rec: Mapping[str, Any] | None) -> bool:
        if not isinstance(rec, Mapping):
            return False
        if _is_sniper_record(rec):
            return True
        tier_mode = str(
            rec.get("execution_tier") or rec.get("tier_mode") or rec.get("mode") or ""
        ).strip().lower()
        if tier_mode in ("sprint", "sniper"):
            return True
        role = str(rec.get("role") or "").strip().lower()
        if role in ("researcher", "investigator", "skeptic"):
            return True
        return False

    seen_chains: set[tuple[str, ...]] = set()
    for node_id, rec in node_by_id.items():
        if (
            node_id in retired_node_ids
            or _is_retired_record(rec)
            or _is_sprint_or_research_record(rec)
        ):
            continue
        level = _normalize_level(rec.get("level") or rec.get("tier"))
        if level not in _TOPO_COORDINATOR_TIERS:
            continue
        # Track wave-wide fan-out width including cleanly retired siblings so
        # retiring completed parallel siblings never fires a false alarm.
        all_direct_children = all_children_by_parent.get(node_id, set())
        if len(all_direct_children) != 1:
            continue
        # Exempt a 1-child L2 whose parent L1 already fanned out >=2 parallel L2s
        # (e.g. strict l2_enforce_mode requiring L2 -> 1 L3 for a single-lane task).
        if level == "L2" and any(
            len(all_children_by_parent.get(pid, set())) >= 2
            for pid in all_parents_by_child.get(node_id, set())
        ):
            continue
        direct_children = {
            c for c in children_by_parent.get(node_id, set()) if c not in retired_node_ids
        }
        if len(direct_children) != 1:
            continue
        chain_ids = [node_id]
        chain_tiers = [level]
        widths = [1]
        cur_id = next(iter(direct_children))
        visited = {node_id}
        terminal_rec: Mapping[str, Any] | None = None
        terminal_children: set[str] = set()
        while cur_id not in visited:
            visited.add(cur_id)
            if cur_id in retired_node_ids:
                break
            cur_rec = node_by_id.get(cur_id)
            if (
                cur_rec is None
                or _is_retired_record(cur_rec)
                or _is_sprint_or_research_record(cur_rec)
            ):
                break
            cur_level = _normalize_level(cur_rec.get("level") or cur_rec.get("tier"))
            cur_all_children = all_children_by_parent.get(cur_id, set())
            cur_children = {
                c for c in children_by_parent.get(cur_id, set()) if c not in retired_node_ids
            }
            terminal_rec = cur_rec
            terminal_children = cur_children
            chain_ids.append(cur_id)
            chain_tiers.append(cur_level or "?")
            if (
                len(cur_all_children) == 1
                and len(cur_children) == 1
                and cur_level in _TOPO_COORDINATOR_TIERS
            ):
                widths.append(1)
                cur_id = next(iter(cur_children))
            else:
                break
        if len(widths) >= 2:
            if _has_real_leaf_fanout(terminal_rec, terminal_children):
                continue
            key = tuple(chain_ids)
            if key not in seen_chains:
                seen_chains.add(key)
                _emit_alarm(
                    "HOLLOW_TELEPHONE_CHAIN",
                    (
                        f"Hollow telephone chain detected (chain={'->'.join(chain_ids)}, "
                        f"tiers={'->'.join(chain_tiers)}, widths={widths})."
                    ),
                    {
                        "chain": chain_ids,
                        "tiers": chain_tiers,
                        "widths": widths,
                    },
                )

    # 2b. EXPIRED_CONSTRAINT / SUPERSEDED_CONSTRAINT (F-17 provenance)
    now_dt = datetime.now(timezone.utc)
    for cfg_rel in ("fractalpus.config.json", ".ops/fractalpus.json"):
        cfg_path = repo_root / cfg_rel
        if not cfg_path.is_file():
            continue
        try:
            cfg_obj = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(cfg_obj, Mapping):
            continue
        raw_constraints = cfg_obj.get("constraints")
        constraint_items: list[tuple[str, Mapping[str, Any]]] = []
        if isinstance(raw_constraints, list):
            for idx, item in enumerate(raw_constraints):
                if isinstance(item, Mapping):
                    cid = str(item.get("id") or item.get("name") or f"constraints[{idx}]")
                    constraint_items.append((cid, item))
        elif isinstance(raw_constraints, Mapping):
            for cid, item in raw_constraints.items():
                if isinstance(item, Mapping):
                    constraint_items.append((str(cid), item))
        for sec_name, sec_val in cfg_obj.items():
            if isinstance(sec_val, Mapping) and isinstance(sec_val.get("provenance"), Mapping):
                constraint_items.append((str(sec_name), sec_val))
        for cid, item in constraint_items:
            prov = item.get("provenance") if isinstance(item.get("provenance"), Mapping) else item
            if not isinstance(prov, Mapping):
                continue
            superseded_by = str(prov.get("superseded_by") or "").strip()
            if superseded_by:
                _emit_alarm(
                    "SUPERSEDED_CONSTRAINT",
                    f"Constraint '{cid}' in {cfg_rel} is superseded by '{superseded_by}'.",
                    {"constraint": cid, "file": cfg_rel, "superseded_by": superseded_by},
                )
            expiry_raw = str(prov.get("expiry") or "").strip()
            if expiry_raw:
                exp_ts = _parse_iso_utc(expiry_raw)
                if exp_ts is not None and exp_ts < now_dt.timestamp():
                    _emit_alarm(
                        "EXPIRED_CONSTRAINT",
                        f"Constraint '{cid}' in {cfg_rel} expired at {expiry_raw}.",
                        {"constraint": cid, "file": cfg_rel, "expiry": expiry_raw},
                    )

    # 3. SERIAL_WATERFALL_WAVE
    for mpath, mobj in manifest_items:
        raw_lanes = mobj.get("lanes")
        if not isinstance(raw_lanes, Sequence) or isinstance(raw_lanes, (str, bytes)):
            continue
        intervals: list[tuple[float, float]] = []
        for lane in raw_lanes:
            if not isinstance(lane, Mapping):
                continue
            launch_ts = None
            for k in ("launch_utc", "started_utc", "created_utc"):
                launch_ts = _parse_iso_utc(lane.get(k))
                if launch_ts is not None:
                    break
            completed_ts = None
            for k in ("completed_utc", "finished_utc"):
                completed_ts = _parse_iso_utc(lane.get(k))
                if completed_ts is not None:
                    break
            if launch_ts is not None and completed_ts is not None:
                intervals.append((launch_ts, completed_ts))
        if len(intervals) < 2:
            continue
        lane_walls = [max(0.0, c - launch_ts) for launch_ts, c in intervals]
        min_launch = min(launch_ts for launch_ts, _ in intervals)
        max_launch = max(launch_ts for launch_ts, _ in intervals)
        max_completed = max(c for _, c in intervals)
        wave_span_sec = max(0.0, max_completed - min_launch)
        launch_spread_sec = max(0.0, max_launch - min_launch)
        effective_concurrency = (
            (sum(lane_walls) / wave_span_sec) if wave_span_sec > 0 else 0.0
        )
        is_waterfall = (len(intervals) >= 3 and launch_spread_sec > 180.0) or (
            wave_span_sec > 0 and effective_concurrency < 1.25
        )
        if is_waterfall:
            wave_name = str(mobj.get("wave") or mobj.get("name") or mpath.name)
            _emit_alarm(
                "SERIAL_WATERFALL_WAVE",
                (
                    f"Serial waterfall wave detected (wave={wave_name}, lane_count={len(intervals)}, "
                    f"effective_concurrency={effective_concurrency:.2f}, "
                    f"launch_spread_sec={launch_spread_sec:.1f}, "
                    f"wave_span_sec={wave_span_sec:.1f})."
                ),
                {
                    "wave": wave_name,
                    "lane_count": len(intervals),
                    "effective_concurrency": round(effective_concurrency, 3),
                    "launch_spread_sec": round(launch_spread_sec, 3),
                    "wave_span_sec": round(wave_span_sec, 3),
                },
            )

    # 4. L3_SOLO_BUILDER
    seen_solo: set[tuple[str, str]] = set()
    for rec in records:
        if not str(rec.get("_source_path", "")).lower().endswith("done.json"):
            continue
        level = _normalize_level(rec.get("level") or rec.get("tier"))
        if level != "L3":
            continue
        role = str(rec.get("role") or "").strip().lower()
        if role in _TOPO_NON_BUILDER_ROLES:
            continue
        if "l3_subagents_count" not in rec:
            continue
        sub_count = _safe_int(rec.get("l3_subagents_count"))
        if sub_count != 0:
            continue
        touched_count = _extract_touched_files_count(rec)
        if touched_count < 3:
            continue
        slot = _record_slot(rec)
        cid = _record_cid(rec)
        dedup_key = (slot, cid)
        if dedup_key in seen_solo:
            continue
        seen_solo.add(dedup_key)
        _emit_alarm(
            "L3_SOLO_BUILDER",
            (
                f"L3 solo builder detected (slot={slot}, cid={cid}, "
                f"touched_files_count={touched_count}, l3_subagents_count={sub_count})."
            ),
            {
                "slot": slot,
                "cid": cid,
                "touched_files_count": touched_count,
                "l3_subagents_count": sub_count,
            },
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    status = "alarm" if alarms else "ok"
    _emit_topology_telemetry(
        target_ops=target_ops,
        status=status,
        artifacts_scanned=artifacts_scanned,
        alarms_count=len(alarms),
        elapsed_ms=elapsed_ms,
    )
    return (
        {
            "status": status,
            "artifacts_scanned": artifacts_scanned,
            "manifests_scanned": manifests_scanned,
            "shifts_scanned": shifts_scanned,
            "done_scanned": done_scanned,
            "alarm_counts": alarm_counts,
            "findings": findings,
            "partial_coverage": partial_coverage,
            "elapsed_ms": elapsed_ms,
        },
        alarms,
    )


def check_topology_parallelism(
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    shifts_dir: Path | str | None = None,
    runs_dir: Path | str | None = None,
    extra_dirs: Sequence[Path | str] | None = None,
    max_depth: int = 4,
    max_dirs: int = 200,
    max_files: int = 400,
    max_elapsed_ms: float = 70.0,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Public wrapper around :func:`_check_topology_parallelism`."""
    return _check_topology_parallelism(
        repo_root=repo_root,
        ops_dir=ops_dir,
        shifts_dir=shifts_dir,
        runs_dir=runs_dir,
        extra_dirs=extra_dirs,
        max_depth=max_depth,
        max_dirs=max_dirs,
        max_files=max_files,
        max_elapsed_ms=max_elapsed_ms,
    )
