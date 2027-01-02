"""Core vitals checks: config keys, Jev live receipts, showcase sync, backlog, guards, Ghost Hands, stubs."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.vitals.common import (
    HIGH_EFFORT_GEARS,
    KNOWN_LIVE_HOOK_KEYS,
    SEMVER_3_0_0,
    _ADVISORY_SEVERITY,
    _FEAT_FIX_RE,
    _INVALID_JEV_SOURCES,
    _INVALID_JEV_STATUSES,
    _MANUAL_ROUTING_EVENTS,
    _RECEIPT_TS_FIELDS,
    _SHOWCASE_STALE_THRESHOLD,
    _VALID_DONE_AUDIT_STATUSES,
    _VALID_JEV_STATUSES,
    _import_sibling_script,
    _read_json_object,
    _read_jsonl_objects,
    _run_git,
)

def _is_receipt_recent(
    rec: Mapping[str, Any],
    *,
    now_ts: float | None = None,
    max_age_s: float | None = None,
) -> bool:
    """Return True if ``rec`` has no timestamp field or its timestamp is within ``max_age_s``."""
    raw_ts: Any = None
    has_ts = False
    for field in _RECEIPT_TS_FIELDS:
        if field in rec and rec.get(field) is not None:
            raw_ts = rec.get(field)
            has_ts = True
            break
    if not has_ts or max_age_s is None:
        return True

    parsed_ts: float | None = None
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        parsed_ts = float(raw_ts)
    elif isinstance(raw_ts, str):
        text = raw_ts.strip()
        if not text:
            return False
        try:
            iso = text[:-1] + "+00:00" if text.endswith("Z") else text
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            parsed_ts = dt.timestamp()
        except ValueError:
            try:
                parsed_ts = float(text)
            except ValueError:
                return False
    else:
        return False

    now = float(now_ts) if now_ts is not None else time.time()
    return (now - parsed_ts) <= float(max_age_s)


def _is_valid_jev_routing_row(
    rec: Mapping[str, Any],
    *,
    now_ts: float,
    max_age_s: float,
) -> bool:
    """Return True only when a routing/Jev JSONL row represents real recent live Jev traffic."""
    if not _is_receipt_recent(rec, now_ts=now_ts, max_age_s=max_age_s):
        return False
    event = str(rec.get("event") or rec.get("type") or rec.get("action") or "").strip().lower()
    if event in _MANUAL_ROUTING_EVENTS:
        return False
    if rec.get("dry_run") is True or rec.get("skipped") is True or rec.get("offline") is True:
        return False
    status = str(rec.get("jev_status") or rec.get("status") or "").strip().lower()
    if status in _INVALID_JEV_STATUSES:
        return False
    result_obj = rec.get("result") if isinstance(rec.get("result"), Mapping) else {}
    nested_status = str(result_obj.get("jev_status") or result_obj.get("status") or "").strip().lower()
    if nested_status in _INVALID_JEV_STATUSES:
        return False
    source = str(rec.get("source") or "").strip().lower()
    if source in _INVALID_JEV_SOURCES:
        return False
    ranking_source = str(rec.get("ranking_source") or "").strip().lower()
    if ranking_source in _INVALID_JEV_SOURCES:
        return False
    schema_version = str(rec.get("schema_version") or "").strip()
    is_jev_event = bool(event) and (event.startswith("jev") or "jev_" in event)
    has_jev_provenance = (
        source == "jev"
        or ranking_source == "jev_live"
        or rec.get("llm_used") is True
        or rec.get("live") is True
        or is_jev_event
        or schema_version == SEMVER_3_0_0
    )
    if not has_jev_provenance:
        return False
    if (
        source == "jev"
        or ranking_source == "jev_live"
        or rec.get("llm_used") is True
        or rec.get("live") is True
        or schema_version == SEMVER_3_0_0
    ):
        return True
    return (
        is_jev_event
        and (
            not status
            or status in _VALID_JEV_STATUSES
            or nested_status in _VALID_JEV_STATUSES
        )
    )


def _count_jev_live_receipts(
    ops_dir: Path,
    *,
    now_ts: float | None = None,
    max_age_s: float = 86400.0,
) -> int:
    """Count validated, recent hosted Jev API live traffic receipts recorded under ``.ops``."""
    if not ops_dir.is_dir():
        return 0

    now = float(now_ts) if now_ts is not None else time.time()
    total = 0

    routing_ledger = ops_dir / "routing_ledger.jsonl"
    if routing_ledger.is_file():
        for rec in _read_jsonl_objects(routing_ledger):
            if _is_valid_jev_routing_row(rec, now_ts=now, max_age_s=max_age_s):
                total += 1

    try:
        for path in ops_dir.glob("jev_*.jsonl"):
            if path.is_file():
                for rec in _read_jsonl_objects(path):
                    if _is_valid_jev_routing_row(rec, now_ts=now, max_age_s=max_age_s):
                        total += 1
    except OSError:
        pass

    done_audit_dedup = ops_dir / "done_audit_dedup.jsonl"
    if done_audit_dedup.is_file():
        for rec in _read_jsonl_objects(done_audit_dedup):
            if not _is_receipt_recent(rec, now_ts=now, max_age_s=max_age_s):
                continue
            status = str(rec.get("status") or "").strip().lower()
            if status in _VALID_DONE_AUDIT_STATUSES:
                total += 1

    return total


def _emit_core_check_telemetry(
    *,
    check_name: str,
    status: str,
    effective: bool,
    ops_dir: Path | None = None,
    detail: Mapping[str, Any] | None = None,
) -> None:
    """Emit fail-open DecisionContractV1/DecisionEffectV1 telemetry for a core check."""
    if not (os.environ.get("FRACTALPUS_OPS_DIR") or (ops_dir is not None and ops_dir.is_dir())):
        return
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
        is_effective = bool(effective)
        organ_id = "fractalpus.vitals.checks_core"
        payload: dict[str, Any] = {
            "surface": "session_start",
            "event": "vitals.core_checks.completed",
            "check": check_name,
            "status": status,
        }
        if detail:
            payload.update(detail)
        decision_contract = {
            "schema_version": "DecisionContractV1",
            "default_on": True,
            "activation_mechanism": "session_start",
            "producer_id": organ_id,
            "consumer_id": "fractalpus.vitals.runner",
        }
        decision_effect = {
            "schema_version": "DecisionEffectV1",
            "claimed_state": "EFFECTIVE" if is_effective else "INVOKED",
            "behavioral_delta": (
                {"changed": True, "check": check_name, "status": status}
                if is_effective
                else {"changed": False, "check": check_name, "status": status}
            ),
        }
        record_organ_activation(
            organ_id,
            phase="session_start",
            invoked=True,
            effective=is_effective,
            detail=payload,
            ops_dir=eff_ops,
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "degraded",
            "degraded_reason": f"DEGRADED:{type(exc).__name__}: {exc}",
        }


def _check_config_keys(
    jev_cfg: Mapping[str, Any],
    *,
    ops_dir: Path | None = None,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Validate keys under ``jev.live_hooks`` against ``KNOWN_LIVE_HOOK_KEYS``."""
    raw_hooks = jev_cfg.get("live_hooks")
    if not isinstance(raw_hooks, Mapping):
        _emit_core_check_telemetry(
            check_name="config_keys",
            status="ok",
            effective=False,
            ops_dir=ops_dir,
            detail={"known_count": 0, "unknown_count": 0},
        )
        return {"status": "ok", "unknown_keys": [], "known_keys": []}, []

    unknown_keys: list[str] = []
    known_keys: list[str] = []
    alarms: list[dict[str, str]] = []

    for key in sorted(str(k) for k in raw_hooks.keys()):
        if key in KNOWN_LIVE_HOOK_KEYS:
            known_keys.append(key)
        else:
            unknown_keys.append(key)
            alarms.append(
                {
                    "code": "CONFIG_KEY_TYPO",
                    "severity": "warning",
                    "detail": f"Unknown jev.live_hooks key '{key}' (possible typo or unsupported alias).",
                }
            )

    status = "alarm" if unknown_keys else "ok"
    _emit_core_check_telemetry(
        check_name="config_keys",
        status=status,
        effective=bool(known_keys or unknown_keys),
        ops_dir=ops_dir,
        detail={"known_count": len(known_keys), "unknown_count": len(unknown_keys)},
    )
    return {"status": status, "unknown_keys": unknown_keys, "known_keys": known_keys}, alarms


def _check_jev_live(
    ops_dir: Path,
    jev_cfg: Mapping[str, Any],
    active_gear: str,
    *,
    cold_day1_repo: bool = False,
    ephemeral_worktree: bool = False,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Check whether enabled hosted Jev API engines have recorded any live traffic receipts under ``.ops``."""
    enabled_hooks: list[str] = []
    raw_hooks = jev_cfg.get("live_hooks")
    if isinstance(raw_hooks, Mapping):
        enabled_hooks = sorted(str(k) for k, v in raw_hooks.items() if v is True)

    explicitly_disabled = jev_cfg.get("enabled") is False
    required = (not explicitly_disabled) and (
        active_gear in HIGH_EFFORT_GEARS or bool(enabled_hooks)
    )

    if not required:
        _emit_core_check_telemetry(
            check_name="jev_live",
            status="ok",
            effective=False,
            ops_dir=ops_dir,
            detail={"active_gear": active_gear, "required": False, "receipt_count": 0},
        )
        return (
            {
                "status": "ok",
                "active_gear": active_gear,
                "required": False,
                "enabled_hooks": enabled_hooks,
                "receipt_count": 0,
            },
            [],
        )

    receipt_count = _count_jev_live_receipts(ops_dir)
    if receipt_count == 0:
        if cold_day1_repo:
            _emit_core_check_telemetry(
                check_name="jev_live",
                status="no_opportunity",
                effective=False,
                ops_dir=ops_dir,
                detail={"active_gear": active_gear, "required": False, "receipt_count": 0},
            )
            return (
                {
                    "status": "no_opportunity",
                    "active_gear": active_gear,
                    "required": False,
                    "enabled_hooks": enabled_hooks,
                    "receipt_count": 0,
                    "ephemeral_worktree": ephemeral_worktree,
                    "reason": "cold_day1_repo",
                },
                [],
            )
        hooks_summary = ", ".join(enabled_hooks) if enabled_hooks else "none"
        if ephemeral_worktree:
            alarm = {
                "code": "JEV_COVERAGE_ADVISORY",
                "severity": _ADVISORY_SEVERITY,
                "detail": (
                    f"Zero hosted Jev API live receipts recorded under .ops while active "
                    f"(gear={active_gear}, enabled_hooks=[{hooks_summary}]) "
                    f"(clean ephemeral worktree without .ops Jev receipt history)."
                ),
            }
            _emit_core_check_telemetry(
                check_name="jev_live",
                status="advisory",
                effective=True,
                ops_dir=ops_dir,
                detail={"active_gear": active_gear, "required": False, "receipt_count": 0},
            )
            return (
                {
                    "status": "advisory",
                    "active_gear": active_gear,
                    "required": False,
                    "enabled_hooks": enabled_hooks,
                    "receipt_count": 0,
                    "ephemeral_worktree": True,
                    "reason": "ephemeral_worktree",
                },
                [alarm],
            )
        alarm = {
            "code": "SUBSYSTEM_DORMANT",
            "severity": "alarm",
            "detail": (
                f"Zero hosted Jev API live receipts recorded under .ops while active "
                f"(gear={active_gear}, enabled_hooks=[{hooks_summary}])."
            ),
        }
        _emit_core_check_telemetry(
            check_name="jev_live",
            status="alarm",
            effective=True,
            ops_dir=ops_dir,
            detail={"active_gear": active_gear, "required": True, "receipt_count": 0},
        )
        return (
            {
                "status": "alarm",
                "active_gear": active_gear,
                "required": True,
                "enabled_hooks": enabled_hooks,
                "receipt_count": 0,
                "ephemeral_worktree": ephemeral_worktree,
            },
            [alarm],
        )

    _emit_core_check_telemetry(
        check_name="jev_live",
        status="ok",
        effective=True,
        ops_dir=ops_dir,
        detail={"active_gear": active_gear, "required": True, "receipt_count": receipt_count},
    )
    return (
        {
            "status": "ok",
            "active_gear": active_gear,
            "required": True,
            "enabled_hooks": enabled_hooks,
            "receipt_count": receipt_count,
        },
        [],
    )


def _check_showcase_sync(
    root: Path,
    *,
    fast_local_only: bool,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Check if README.md or assets/*.svg lag behind recent feat/fix commits."""
    if fast_local_only:
        return {"status": "skipped", "reason": "fast_local_only"}, []

    readme = root / "README.md"
    if not readme.is_file():
        return {"status": "skipped", "reason": "no_readme"}, []

    inside = _run_git(["rev-parse", "--is-inside-work-tree"], cwd=root)
    if inside is None or inside.returncode != 0 or inside.stdout.strip().lower() != "true":
        return {"status": "skipped", "reason": "not_git_repo"}, []

    pathspecs = ["README.md"]
    assets_dir = root / "assets"
    if assets_dir.is_dir():
        for svg in sorted(assets_dir.glob("*.svg")):
            if svg.is_file():
                try:
                    pathspecs.append(svg.relative_to(root).as_posix())
                except ValueError:
                    continue

    base_proc = _run_git(["log", "-n", "1", "--format=%H", "--", *pathspecs], cwd=root)
    if base_proc is None or base_proc.returncode != 0:
        return {"status": "skipped", "reason": "git_log_unavailable"}, []

    base_sha = base_proc.stdout.strip()
    if not base_sha:
        return {"status": "skipped", "reason": "no_showcase_history"}, []

    commits_proc = _run_git(["log", "--format=%s", f"{base_sha}..HEAD"], cwd=root)
    if commits_proc is None or commits_proc.returncode != 0:
        return {"status": "skipped", "reason": "git_log_unavailable"}, []

    feat_fix_count = sum(
        1
        for line in commits_proc.stdout.splitlines()
        if _FEAT_FIX_RE.match(line.strip())
    )

    if feat_fix_count >= _SHOWCASE_STALE_THRESHOLD:
        alarm = {
            "code": "SHOWCASE_STALE",
            "severity": _ADVISORY_SEVERITY,
            "detail": (
                f"{feat_fix_count} feat/fix commit(s) landed since README.md "
                f"or assets/*.svg was last updated."
            ),
        }
        return (
            {
                "status": "advisory",
                "feat_fix_commits_since_update": feat_fix_count,
                "base_commit": base_sha[:12],
            },
            [alarm],
        )

    return (
        {
            "status": "ok",
            "feat_fix_commits_since_update": feat_fix_count,
            "base_commit": base_sha[:12],
        },
        [],
    )


def _check_backlog_queue(
    ops_dir: Path,
    github_cfg: Mapping[str, Any],
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Check cached local backlog state without blocking on network calls."""
    repo = github_cfg.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        return {"status": "skipped", "reason": "no_github_repo"}, []

    cache_path: Path | None = None
    cache_data: dict[str, Any] | None = None
    for candidate_name in ("board_cache.json", "backlog_state.json"):
        candidate = ops_dir / candidate_name
        data = _read_json_object(candidate)
        if data is not None:
            cache_path = candidate
            cache_data = data
            break

    if cache_path is None or cache_data is None:
        return {"status": "skipped", "reason": "no_local_cache"}, []

    ready_raw = cache_data.get("ready_count")
    if isinstance(ready_raw, bool) or not isinstance(ready_raw, (int, float)):
        return {"status": "skipped", "reason": "no_ready_count"}, []
    ready_count = int(ready_raw)

    min_raw = cache_data.get("min_ready", github_cfg.get("min_ready", 1))
    if isinstance(min_raw, bool) or not isinstance(min_raw, (int, float)):
        min_ready = 1
    else:
        min_ready = int(min_raw)

    if ready_count < min_ready:
        alarm = {
            "code": "BACKLOG_STARVED",
            "severity": _ADVISORY_SEVERITY,
            "detail": (
                f"Local backlog cache ({cache_path.name}) reports ready_count="
                f"{ready_count} < min_ready={min_ready}."
            ),
        }
        return (
            {
                "status": "advisory",
                "ready_count": ready_count,
                "min_ready": min_ready,
                "source": cache_path.name,
            },
            [alarm],
        )

    return (
        {
            "status": "ok",
            "ready_count": ready_count,
            "min_ready": min_ready,
            "source": cache_path.name,
        },
        [],
    )


_COMPILED_GUARDS_CACHE_NAME = "vitals_compiled_code_guards.json"
_COMPILED_GUARDS_MEM_CACHE: dict[str, tuple[tuple[tuple[str, int, int], ...], dict[str, Any]]] = {}
def _iter_compiled_guards_fingerprint_paths(repo_root: Path) -> list[Path]:
    """Dynamically discover compiled-guard input files under ``repo_root``."""
    paths: list[Path] = [
        repo_root / "fractalpus.config.json",
        repo_root / "scripts" / "rsi_propose.py",
    ]
    ops_dir = repo_root / ".ops"
    if ops_dir.is_dir():
        paths.extend(
            sorted(
                p
                for p in ops_dir.iterdir()
                if p.is_file()
                and p.suffix in {".json", ".jsonl"}
                and p.name != _COMPILED_GUARDS_CACHE_NAME
            )
        )
    cells_dir = repo_root / "fractalpus" / "rsi_propose_cells"
    if cells_dir.is_dir():
        paths.extend(sorted(cells_dir.glob("*.py")))
    return paths


def _compiled_guards_fingerprint(repo_root: Path) -> list[list[Any]]:
    """Compute (relpath, mtime_ns, size) fingerprint for compiled-guard inputs."""
    fp: list[list[Any]] = []
    for p in _iter_compiled_guards_fingerprint_paths(repo_root):
        rel = p.relative_to(repo_root).as_posix()
        try:
            st = p.stat()
            fp.append([rel, int(st.st_mtime_ns), int(st.st_size)])
        except OSError:
            fp.append([rel, -1, -1])
    return fp


def _fp_key(fp: list[list[Any]]) -> tuple[tuple[str, int, int], ...]:
    return tuple((str(item[0]), int(item[1]), int(item[2])) for item in fp)


def _load_compiled_guards_cache(repo_root: Path, fp: list[list[Any]]) -> dict[str, Any] | None:
    """Load cached compiled-guards vitals if the input fingerprint matches."""
    root_key = str(repo_root.resolve())
    key = _fp_key(fp)
    mem_hit = _COMPILED_GUARDS_MEM_CACHE.get(root_key)
    if mem_hit is not None and mem_hit[0] == key:
        return dict(mem_hit[1])
    cache_path = repo_root / ".ops" / _COMPILED_GUARDS_CACHE_NAME
    try:
        if not cache_path.is_file():
            return None
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(cached, Mapping):
            cached_fp = cached.get("fingerprint")
            cached_result = cached.get("result")
            if cached_fp == fp and isinstance(cached_result, Mapping):
                out = dict(cached_result)
                _COMPILED_GUARDS_MEM_CACHE[root_key] = (key, dict(out))
                return out
    except (OSError, UnicodeDecodeError, ValueError, TypeError):
        # Cache read is best-effort; recompute live guards on cache miss or corruption.
        pass
    return None


def _save_compiled_guards_cache(repo_root: Path, fp: list[list[Any]], result: dict[str, Any]) -> None:
    """Persist compiled-guards vitals atomically keyed by input fingerprint."""
    root_key = str(repo_root.resolve())
    _COMPILED_GUARDS_MEM_CACHE[root_key] = (_fp_key(fp), dict(result))
    ops_dir = repo_root / ".ops"
    try:
        if not ops_dir.is_dir():
            return
        from fractalpus.fs_atomic import atomic_write_json

        target = ops_dir / _COMPILED_GUARDS_CACHE_NAME
        atomic_write_json(
            target,
            {"fingerprint": fp, "result": result},
            indent=2,
            sort_keys=False,
        )
    except (ImportError, OSError, TypeError, ValueError):
        # Cache write is best-effort; in-memory cache is already updated.
        pass


def _check_compiled_code_guards(repo_root: Path) -> dict[str, Any]:
    """Query ``rsi_propose.get_compiled_guards_vitals`` with fingerprint memoization."""
    fp = _compiled_guards_fingerprint(repo_root)
    cached = _load_compiled_guards_cache(repo_root, fp)
    if cached is not None:
        return cached
    try:
        rsi_propose = _import_sibling_script("rsi_propose")

        getter = getattr(rsi_propose, "get_compiled_guards_vitals")
        result = getter(repo_root=repo_root)
        if isinstance(result, Mapping):
            out = dict(result)
            out.setdefault("status", "healthy")
            _save_compiled_guards_cache(repo_root, fp, out)
            return out
        return {
            "status": "pending",
            "active_count": 0,
            "quarantined_count": 0,
            "expired_count": 0,
            "built_in_guards": [],
            "detail": "rsi_propose.get_compiled_guards_vitals returned non-mapping result.",
        }
    except (ImportError, AttributeError) as exc:
        return {
            "status": "pending",
            "active_count": 0,
            "quarantined_count": 0,
            "expired_count": 0,
            "built_in_guards": [],
            "detail": f"rsi_propose.get_compiled_guards_vitals unavailable ({type(exc).__name__}).",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "degraded",
            "degraded_reason": f"DEGRADED:{type(exc).__name__}: {exc}",
            "active_count": 0,
            "quarantined_count": 0,
            "expired_count": 0,
            "built_in_guards": [],
            "detail": f"rsi_propose.get_compiled_guards_vitals failed ({type(exc).__name__}: {exc}).",
        }


def _check_gh_outcomes(
    root: Path,
    ops_dir: Path,
    gh_cfg: Mapping[str, Any],
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Summarize Ghost Hands outcome JSONL telemetry without emitting false alarms."""
    enabled = bool(gh_cfg.get("enabled") is True)
    outcomes_rel = str(gh_cfg.get("outcomes_log_path") or ".ops/ghost_hands_outcomes.jsonl").strip() or ".ops/ghost_hands_outcomes.jsonl"
    if outcomes_rel == ".ops/ghost_hands_outcomes.jsonl" and not (root / outcomes_rel).is_file() and (root / ".ops/ghost_hands_outcomes.jsonl").is_file():
        outcomes_rel = ".ops/ghost_hands_outcomes.jsonl"
    outcomes_path = Path(outcomes_rel)
    if not outcomes_path.is_absolute():
        outcomes_path = root / outcomes_path

    exists = outcomes_path.is_file()
    records = _read_jsonl_objects(outcomes_path, max_tail_bytes=None) if exists else []
    count = len(records)

    success_count = 0
    non_abstained_success_count = 0
    dirty_rect_hits = 0
    preemption_count = 0
    abstention_count = 0
    latencies: list[float] = []

    for rec in records:
        success_val = rec.get("task_success")
        if success_val is None:
            success_val = rec.get("success")
        abstained = rec.get("abstained") is True
        if success_val is True:
            success_count += 1
            if not abstained:
                non_abstained_success_count += 1
        if rec.get("dirty_rect_hit") is True:
            dirty_rect_hits += 1
        if rec.get("preempted") is True:
            preemption_count += 1
        if abstained:
            abstention_count += 1
        lat = rec.get("action_latency_ms")
        if isinstance(lat, (int, float)) and not isinstance(lat, bool):
            latencies.append(float(lat))

    task_success_rate = round(success_count / count, 4) if count > 0 else None
    dirty_rect_hit_rate = round(dirty_rect_hits / count, 4) if count > 0 else None
    abstention_rate = round(abstention_count / count, 4) if count > 0 else None

    if latencies:
        latencies.sort()
        mid = len(latencies) // 2
        if len(latencies) % 2 == 1:
            latency_p50: float | None = round(latencies[mid], 3)
        else:
            latency_p50 = round((latencies[mid - 1] + latencies[mid]) / 2.0, 3)
    else:
        latency_p50 = None

    alarms: list[dict[str, str]] = []
    if count == 0:
        status = "disabled" if not enabled else "no_opportunity"
    elif non_abstained_success_count >= 1:
        status = "ok"
    else:
        status = "alarm"
        alarms.append(
            {
                "code": "GH_ALL_ABSTAINED" if abstention_count == count else "GH_NO_LIVE_SUCCESS",
                "severity": "alarm",
                "detail": (
                    f"Ghost Hands outcomes log has {count} row(s) but 0 non-abstained live successes "
                    f"(task_success_rate={task_success_rate}, abstention_rate={abstention_rate})."
                ),
            }
        )
    result: dict[str, Any] = {
        "status": status,
        "enabled": enabled,
        "outcomes_log_path": outcomes_rel,
        "outcomes_log_exists": exists,
        "gh_outcomes_count": count,
        "gh_live_success_count": non_abstained_success_count,
        "gh_task_success_rate": task_success_rate,
        "gh_action_latency_ms_p50": latency_p50,
        "gh_dirty_rect_hit_rate": dirty_rect_hit_rate,
        "gh_preemption_count": preemption_count,
        "gh_abstention_rate": abstention_rate,
    }
    _emit_core_check_telemetry(
        check_name="gh_outcomes",
        status=status,
        effective=count > 0,
        ops_dir=ops_dir,
        detail={
            "enabled": enabled,
            "gh_outcomes_count": count,
            "gh_live_success_count": non_abstained_success_count,
        },
    )
    return result, alarms


def _check_borax_stub_audit(root: Path) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Run Borax anti-stub and wiring audit and return (check_dict, alarms)."""
    _borax_stub_audit = _import_sibling_script("borax_stub_audit")

    try:
        report = _borax_stub_audit.run_borax_stub_audit(root)
    except Exception as exc:
        _emit_core_check_telemetry(
            check_name="borax_stub_audit",
            status="error",
            effective=False,
            ops_dir=root / ".ops",
            detail={"total_modules": 0, "p0_count": 0},
        )
        return (
            {
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "total_modules": 0,
                "wired_live": 0,
                "dead_shelfware": 0,
                "p0_count": 0,
                "p1_count": 0,
                "alarms_by_class": {},
            },
            [],
        )

    summary = dict(report.summary)
    p0_count = int(summary.get("p0_count", 0))
    p1_count = int(summary.get("p1_count", 0))
    check = {
        "status": "alarm" if p0_count > 0 else "ok",
        "total_modules": int(summary.get("total_modules", 0)),
        "wired_live": int(summary.get("wired_live", 0)),
        "dead_shelfware": int(summary.get("dead_shelfware", 0)),
        "p0_count": p0_count,
        "p1_count": p1_count,
        "alarms_by_class": dict(summary.get("alarms_by_class", {})),
    }
    alarms: list[dict[str, str]] = []
    if p0_count > 0:
        alarms.append(
            {
                "code": "BORAX_P0_STUB_DETECTED",
                "severity": "critical",
                "detail": (
                    f"Borax stub audit detected {p0_count} P0 stub/wiring alarm(s) "
                    f"({p1_count} P1, {check['dead_shelfware']}/{check['total_modules']} dead shelfware)."
                ),
            }
        )
    _emit_core_check_telemetry(
        check_name="borax_stub_audit",
        status=check["status"],
        effective=bool(check["total_modules"] > 0 or p0_count > 0),
        ops_dir=root / ".ops",
        detail={
            "total_modules": check["total_modules"],
            "p0_count": p0_count,
            "p1_count": p1_count,
        },
    )
    return check, alarms
