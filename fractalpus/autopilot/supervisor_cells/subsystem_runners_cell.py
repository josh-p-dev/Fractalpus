"""Coordinated subsystem execution runners extracted from ``daemon_supervisor``.

Extracted from ``fractalpus.autopilot.daemon_supervisor`` (SING-37A, #9931).
All patchable collaborators are resolved dynamically via ``get_facade()``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from fractalpus.autopilot.subsystems.doctrine_capture import run_doctrine_capture_tick
from fractalpus.autopilot.subsystems.rsi_living import run_rsi_living_tick
from fractalpus.autopilot.supervisor_cells import get_facade


def run_merge_train(sup: Any, *, dry_run: bool) -> dict[str, Any]:
    ds = get_facade()
    cancel_evt = ds.current_cancel_event()
    if cancel_evt is not None and cancel_evt.is_set():
        return {"status": "cancelled", "ok": True, "reason": "cancel_event_set"}
    if dry_run:
        return {
            "dry_run": True,
            "scanned_count": 0,
            "merged_prs": [],
            "planned_prs": [],
            "reason": "dry_run_fast_path",
        }
    daemon = ds.MergeTrainDaemonV2(
        repo_dir=sup.repo_dir,
        dry_run=False,
        interval_seconds=sup.cadences["merge_train"],
        force_merge_train=sup.force_merge_train,
        shifts_dir=sup.shifts_dir,
    )
    cycle = daemon.run_once()
    return cycle.to_dict()


def run_heartbeat(sup: Any, *, dry_run: bool) -> dict[str, Any]:
    ds = get_facade()
    cancel_evt = ds.current_cancel_event()
    if cancel_evt is not None and cancel_evt.is_set():
        return {"status": "cancelled", "ok": True, "reason": "cancel_event_set"}
    use_jev = False if sup._tick_count <= 1 else (not dry_run)
    cached = getattr(sup, "_heartbeat_daemon", None)
    if cached is None or type(cached) is not ds.HeartbeatSupervisorDaemon:
        cached = ds.HeartbeatSupervisorDaemon(
            repo_root=sup.repo_dir,
            shifts_dir=sup.shifts_dir,
            dry_run=dry_run,
            use_jev=use_jev,
            governor=sup.governor,
            clock=sup._clock,
        )
        sup._heartbeat_daemon = cached
    else:
        cached.repo_root = sup.repo_dir
        cached.shifts_dir = sup.shifts_dir
        cached.dry_run = dry_run
        cached.use_jev = use_jev
        cached.governor = sup.governor
        cached.clock = sup._clock
    t0 = ds.time.perf_counter()
    result = cached.run_once()
    elapsed_ms = round((ds.time.perf_counter() - t0) * 1000.0, 2)
    if isinstance(result, dict) and callable(ds.fast_heartbeat_check):
        try:
            active_lanes = int(
                result.get("active_lanes")
                or result.get("active_shifts")
                or result.get("scanned_shifts")
                or 0
            )
            raw_stalled = result.get("stalled_lanes")
            if raw_stalled is None:
                raw_stalled = result.get("stalled_count")
            if raw_stalled is None and isinstance(result.get("stalled"), (list, tuple)):
                raw_stalled = len(result["stalled"])
            stalled_lanes = int(raw_stalled or 0)
            result["fast_tick"] = ds.fast_heartbeat_check(
                elapsed_ms=elapsed_ms,
                active_lanes=active_lanes,
                stalled_lanes=stalled_lanes,
            )
        except Exception as exc:  # noqa: BLE001 - fail-open fast-tick telemetry
            logging.getLogger(__name__).debug("fast_heartbeat_check skipped: %s", exc)
    return result


def run_ci_triage(sup: Any, *, dry_run: bool) -> dict[str, Any]:
    ds = get_facade()
    if dry_run:
        return {
            "dry_run": True,
            "open_prs": 0,
            "dispatched": [],
            "reason": "dry_run_fast_path",
        }
    try:
        sniper = ds.CITriageSniperV2(
            repo_root=sup.repo_dir,
            dry_run=False,
            use_jev=True,
            governor=sup.governor,
            clock=sup._clock,
        )
    except TypeError:
        sniper = ds.CITriageSniperV2(
            repo_root=sup.repo_dir,
            dry_run=False,
            use_jev=True,
            clock=sup._clock,
        )
    return sniper.run_once()


def run_orphan_reaper(sup: Any, *, dry_run: bool) -> dict[str, Any]:
    from fractalpus.bus.reap_orphans import sweep_orphans

    try:
        result = sweep_orphans(
            repo_root=str(sup.repo_dir),
            shifts_dir=str(sup.shifts_dir),
            dry_run=dry_run,
            include_workspace_sweep=not dry_run,
        )
    except TypeError:
        result = sweep_orphans(
            repo_root=str(sup.repo_dir),
            shifts_dir=str(sup.shifts_dir),
            dry_run=dry_run,
        )
    if isinstance(result, dict):
        result.setdefault("unexpected_reap_notifications", [])
        result.setdefault("released_leases", [])

    now_ts = float(sup._clock())
    last_ts = getattr(sup, "_last_untitled_orphan_sweep_ts", None)
    if last_ts is None or (now_ts - float(last_ts)) >= 300.0:
        sup._last_untitled_orphan_sweep_ts = now_ts
        try:
            from fractalpus.bus.tidy import reap_empty_untitled_orphans

            untitled_receipt = reap_empty_untitled_orphans(
                repo_root=str(sup.repo_dir),
                dry_run=dry_run,
                min_age_seconds=120.0,
                now_ts=now_ts,
            )
            if isinstance(result, dict):
                result["untitled_orphan_sweep"] = untitled_receipt
        except Exception as exc:  # noqa: BLE001 - fail-open periodic sweep boundary
            if isinstance(result, dict):
                result["untitled_orphan_sweep"] = {
                    "ok": False,
                    "skipped": True,
                    "error": f"{type(exc).__name__}: {exc}",
                }
        try:
            from fractalpus.bus.tidy import reap_retired_bus_orphans

            retired_receipt = reap_retired_bus_orphans(
                repo_root=str(sup.repo_dir),
                shifts_dir=str(sup.shifts_dir),
                dry_run=dry_run,
            )
            if isinstance(result, dict):
                result["retired_orphan_sweep"] = retired_receipt
        except Exception as exc:  # noqa: BLE001 - fail-open periodic sweep boundary
            if isinstance(result, dict):
                result["retired_orphan_sweep"] = {
                    "ok": False,
                    "skipped": True,
                    "error": f"{type(exc).__name__}: {exc}",
                }
    return result


def run_stigmergic_reaper(sup: Any, *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {
            "dry_run": True,
            "removed": 0,
            "status": "skipped_dry_run",
        }
    from fractalpus.stigmergic_board import StigmergicBoard

    try:
        board = StigmergicBoard(repo_path=sup.repo_dir)
    except TypeError:
        board = StigmergicBoard(board_dir=sup.repo_dir / ".ops" / "stigmergy")
    removed = board.sweep_expired(now=sup._clock())
    return {
        "dry_run": False,
        "removed": removed,
        "board_dir": str(getattr(board, "board_dir", "")),
    }


def run_cerebellum(sup: Any, *, dry_run: bool) -> dict[str, Any]:
    _ = sup
    if dry_run:
        return {
            "dry_run": True,
            "status": "skipped_dry_run",
        }
    return {
        "dry_run": False,
        "status": "skipped_legacy_cerebellum_daemon_retired",
    }


def run_reopen_radar(sup: Any, *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {
            "dry_run": True,
            "status": "dry_run_fast_path",
            "organ": "reopen_radar",
            "reopened_count": 0,
        }
    from fractalpus.reopen_radar import evaluate as evaluate_reopen_radar
    from fractalpus.reopen_radar.autonomic_feedback import AutonomicFeedbackReport

    result = evaluate_reopen_radar(sup.repo_dir, dry_run=False)
    if isinstance(result, dict):
        result.setdefault("autonomic_feedback_schema", AutonomicFeedbackReport.__name__)
    return result


def run_blind_witness(sup: Any, *, dry_run: bool) -> dict[str, Any]:
    from fractalpus.eval.blind_witness_grader import (
        _should_use_live_clients,
        audit_contested_failure,
    )
    from fractalpus.eval.grader_quarantine import resolve_quarantine_ledger_path

    ledger_path = resolve_quarantine_ledger_path(repo_root=sup.repo_dir)
    contested_path = sup.repo_dir / ".ops" / "eval" / "contested_failures.jsonl"
    live_enabled = _should_use_live_clients("auto")
    if dry_run:
        return {
            "dry_run": True,
            "status": "dry_run_fast_path",
            "organ": "blind_witness",
            "live_clients_enabled": live_enabled,
            "quarantine_ledger": str(ledger_path),
            "quarantine_ledger_exists": ledger_path.is_file(),
            "contested_queue_exists": contested_path.is_file(),
        }

    quarantine_entries = 0
    ledger_error: str | None = None
    if ledger_path.is_file():
        try:
            for raw in ledger_path.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line:
                    continue
                json.loads(line)
                quarantine_entries += 1
        except (OSError, json.JSONDecodeError) as exc:
            ledger_error = f"{type(exc).__name__}: {exc}"

    checked = 0
    quarantined_count = 0
    verdicts: list[dict[str, Any]] = []
    if contested_path.is_file():
        for raw in contested_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            spec = item.get("original_spec") or item.get("spec")
            evidence = item.get("raw_observed_evidence") or item.get("evidence")
            if spec is None or not isinstance(evidence, dict):
                continue
            result = audit_contested_failure(
                original_spec=spec,
                raw_observed_evidence=evidence,
                failing_builder_cid=str(item.get("failing_builder_cid") or "unknown_builder"),
                test_targets=item.get("test_targets") or (),
                repo_root=sup.repo_dir,
                ledger_path=ledger_path,
                allow_live_clients="auto",
                emit_quarantine=True,
            )
            checked += 1
            if result.quarantined:
                quarantined_count += 1
            verdicts.append(
                {
                    "classification": result.classification,
                    "decision": result.decision,
                    "quarantined": result.quarantined,
                    "triage_path": result.triage_path,
                }
            )

    return {
        "dry_run": False,
        "status": "degraded" if ledger_error else "ok",
        "organ": "blind_witness",
        "live_clients_enabled": live_enabled,
        "quarantine_ledger": str(ledger_path),
        "quarantine_entries": quarantine_entries,
        "ledger_error": ledger_error,
        "contested_checked": checked,
        "quarantined_count": quarantined_count,
        "verdicts": verdicts,
    }


def run_faculty_formation(sup: Any, *, dry_run: bool) -> dict[str, Any]:
    from fractalpus.eval.faculty_registry import FacultyRegistry

    registry_path = sup.repo_dir / ".ops" / "eval" / "faculty_registry.jsonl"
    episodes_path = sup.repo_dir / ".ops" / "eval" / "faculty_episodes.jsonl"
    if dry_run:
        return {
            "dry_run": True,
            "status": "dry_run_fast_path",
            "organ": "faculty_formation",
            "registry_path": str(registry_path),
            "registry_exists": registry_path.is_file(),
            "episodes_queue_exists": episodes_path.is_file(),
        }

    registry = FacultyRegistry(path=registry_path)
    chain = registry.verify_chain()
    active_families = sorted(registry.list_active().keys()) if chain.get("ok") else []

    pending_by_family: dict[str, list[dict[str, Any]]] = {}
    clean_by_family: dict[str, list[dict[str, Any]]] = {}
    if episodes_path.is_file():
        for raw in episodes_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict) or not item.get("family"):
                continue
            fam = str(item["family"]).strip()
            if item.get("is_clean"):
                clean_by_family.setdefault(fam, []).append(item)
            else:
                pending_by_family.setdefault(fam, []).append(item)

    formed: list[dict[str, Any]] = []
    if pending_by_family and chain.get("ok"):
        from fractalpus.eval.faculty_formation import form_autonomous_faculty

        for fam, fail_eps in sorted(pending_by_family.items()):
            try:
                res = form_autonomous_faculty(
                    fam,
                    fail_eps,
                    clean_episodes=clean_by_family.get(fam, ()),
                    registry=registry,
                    allow_live_network=True,
                )
                formed.append(
                    {
                        "family": fam,
                        "status": res.faculty.status,
                        "faculty_id": res.faculty.faculty_id,
                        "registry_entry_id": res.registry_entry_id,
                    }
                )
            except Exception as exc:  # noqa: BLE001 - isolate per-family formation errors
                formed.append(
                    {
                        "family": fam,
                        "status": "error",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

    friction_proposal_status = "none"
    friction_episodes_path = sup.repo_dir / ".ops" / "eval" / "faculty_friction_episodes.jsonl"
    friction_registry_path = sup.repo_dir / ".ops" / "eval" / "faculty_friction_registry.json"
    if friction_episodes_path.is_file():
        try:
            from fractalpus.faculty_formation import (
                FrictionEpisode,
                evaluate_and_persist_faculty,
            )

            friction_episodes: list[FrictionEpisode] = []
            for raw in friction_episodes_path.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines():
                line = raw.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict) and item.get("episode_id") and item.get("signature"):
                    friction_episodes.append(FrictionEpisode.from_dict(item))
            if friction_episodes:
                gate_decision = evaluate_and_persist_faculty(
                    friction_episodes,
                    None,
                    friction_registry_path,
                )
                friction_proposal_status = gate_decision.status
        except Exception as exc:  # noqa: BLE001 - isolate friction faculty errors
            friction_proposal_status = f"error:{type(exc).__name__}"

    return {
        "dry_run": False,
        "status": "ok" if chain.get("ok") else "degraded",
        "organ": "faculty_formation",
        "registry_path": str(registry_path),
        "chain_ok": bool(chain.get("ok")),
        "entries": int(chain.get("entries") or 0),
        "chain_reason": str(chain.get("reason") or ""),
        "active_families": active_families,
        "formed_count": len(formed),
        "formed": formed,
        "friction_proposal_status": friction_proposal_status,
    }


def wrap_discovered_subsystem(
    sup: Any,
    name: str,
    run_fn: Callable[[Path, Mapping[str, Any]], Any],
) -> Callable[..., dict[str, Any]]:
    ds = get_facade()

    def _handler(*, dry_run: bool) -> dict[str, Any]:
        context: dict[str, Any] = {
            "dry_run": dry_run,
            "repo_dir": str(sup.repo_dir),
            "shifts_dir": str(sup.shifts_dir),
            "subsystem": name,
        }
        state = getattr(ds._CURRENT_IN_FLIGHT_STATE, "state", None)
        if name == "release_train" and not context.get("force"):
            try:
                from fractalpus.autopilot.subsystems.release_train import (
                    load_release_train_config,
                )

                rt_cfg = load_release_train_config(sup.repo_dir)
                if not rt_cfg.get("_config_error") and not rt_cfg.get("enabled"):
                    res = run_fn(sup.repo_dir, context)
                    return res if isinstance(res, dict) else {"status": "ok", "result": res}
            except ModuleNotFoundError as exc:
                missing = getattr(exc, "name", None) or ""
                if (
                    missing.startswith("fractalpus.benchmarks")
                    or "fractalpus.benchmarks" in str(exc)
                ):
                    return {
                        "ok": True,
                        "status": "skipped_optional_dependency",
                        "missing_module": missing or "fractalpus.benchmarks",
                        "error": str(exc),
                    }
                raise
        if (
            name in ds.SUBPROCESS_ISOLATED_SUBSYSTEMS
            and not dry_run
            and isinstance(state, dict)
        ):
            return sup._run_killable_subprocess(
                [
                    ds._resolve_windowless_executable(ds.sys.executable),
                    "-c",
                    ds._ISOLATED_SUBSYSTEM_WORKER_CODE,
                    run_fn.__module__,
                    run_fn.__name__,
                    str(sup.repo_dir),
                    json.dumps(context),
                ],
                cwd=sup.repo_dir,
            )
        try:
            res = run_fn(sup.repo_dir, context)
        except ModuleNotFoundError as exc:
            missing = getattr(exc, "name", None) or ""
            if name == "release_train" and (
                missing.startswith("fractalpus.benchmarks")
                or "fractalpus.benchmarks" in str(exc)
            ):
                return {
                    "ok": True,
                    "status": "skipped_optional_dependency",
                    "missing_module": missing or "fractalpus.benchmarks",
                    "error": str(exc),
                }
            raise
        out = res if isinstance(res, dict) else {"status": "ok", "result": res}
        if name == "smartscript_crystallizer" and callable(
            ds.fast_smartscript_crystallizer_prefilter
        ):
            try:
                raw_candidates = out.get("candidates")
                candidates = (
                    [c for c in raw_candidates if isinstance(c, dict)]
                    if isinstance(raw_candidates, list)
                    else []
                )
                out["fast_tick"] = ds.fast_smartscript_crystallizer_prefilter(
                    candidates=candidates
                )
            except Exception as exc:  # noqa: BLE001 - fail-open fast-tick telemetry
                logging.getLogger(__name__).debug(
                    "fast_smartscript_crystallizer_prefilter skipped: %s", exc
                )
        return out

    return _handler


def run_tick_organ_wiring(sup: Any, *, dry_run: bool) -> dict[str, Any]:
    ds = get_facade()
    if dry_run:
        return {"dry_run": True, "status": "dry_run_fast_path"}
    live_enabled = bool(ds.os.environ.get("OPENROUTER_API_KEY", "").strip())
    wiring_kwargs: dict[str, Any] = {}
    if live_enabled:

        def _live_s2_executor(workload: str, prompt: str, **_kw: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "workload": workload,
                "mode": "live",
                "prompt_chars": len(prompt),
            }

        wiring_kwargs["live"] = True
        wiring_kwargs["executor"] = _live_s2_executor
    try:
        receipt = ds.run_autopilot_tick_wiring(sup.repo_dir, **wiring_kwargs)
    except Exception as exc:  # noqa: BLE001 - fail-open: never crash daemon
        return {"status": "degraded", "error": f"{type(exc).__name__}: {exc}"}

    fleet_convergence: dict[str, Any] = {}
    try:
        fleet_convergence = ds.verify_fleet_convergence(
            repos=[sup.repo_dir],
            skip_cli_probe=True,
        )
    except Exception as exc:  # noqa: BLE001 - fail-open: never crash daemon
        fleet_convergence = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    s2_phase = (
        receipt.get("s2_floor_arbitrage")
        if isinstance(receipt.get("s2_floor_arbitrage"), Mapping)
        else {}
    )
    dispatches = s2_phase.get("dispatches")
    if isinstance(dispatches, list) and dispatches:
        provenance = (
            "live_execution" if receipt.get("execution_mode") == "live" else "dry_run"
        )
        ledger_path = sup.repo_dir / ".ops" / "capability_ledger.jsonl"
        try:
            ledger_path.parent.mkdir(parents=True, exist_ok=True)
            event = {
                "organ": "s2_deepseek_floor",
                "provenance": provenance,
                "ts_utc": ds._utc_iso(),
                "dispatch_count": len(dispatches),
                "execution_mode": receipt.get("execution_mode"),
            }
            with ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n")
        except OSError:
            pass

    heal_phase = (
        receipt.get("smartscript_auto_heal")
        if isinstance(receipt.get("smartscript_auto_heal"), Mapping)
        else {}
    )
    detected_raw = heal_phase.get("detected_skills")
    detected_skills = {str(s) for s in detected_raw} if isinstance(detected_raw, list) else set()
    outcomes_raw = heal_phase.get("outcomes")
    healed_skills: set[str] = set()
    if isinstance(outcomes_raw, list):
        for o in outcomes_raw:
            if isinstance(o, Mapping) and o.get("healed") and o.get("skill"):
                healed_skills.add(str(o["skill"]))

    smartscripts_dir = sup.repo_dir / ".ops" / "smartscripts"
    refreshed_health: list[str] = []
    if smartscripts_dir.is_dir():
        for child in sorted(smartscripts_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            health_path = child / "health.json"
            needs_write = False
            if not health_path.is_file():
                needs_write = True
            else:
                try:
                    existing = json.loads(health_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    needs_write = True
                else:
                    if not isinstance(existing, Mapping):
                        needs_write = True
                    else:
                        st = str(existing.get("status") or "").strip().lower()
                        hl = str(existing.get("health") or "").strip().lower()
                        if st in ("", "unknown") and hl in ("", "unknown"):
                            needs_write = True
            if needs_write:
                skill_status = (
                    "degraded"
                    if child.name in detected_skills and child.name not in healed_skills
                    else "healthy"
                )
                try:
                    ds._atomic_write_json(
                        health_path,
                        {
                            "skill": child.name,
                            "status": skill_status,
                            "health": skill_status,
                            "updated_utc": ds._utc_iso(),
                            "source": "tick_organ_wiring",
                        },
                    )
                    refreshed_health.append(child.name)
                except OSError:
                    pass

    return {
        "status": "ok" if receipt.get("ok") else "degraded",
        "execution_mode": receipt.get("execution_mode"),
        "verification_tier": receipt.get("verification_tier"),
        "s2_dispatch_count": len(dispatches) if isinstance(dispatches, list) else 0,
        "smartscript_health_refreshed": refreshed_health,
        "fleet_convergence_ok": bool(fleet_convergence.get("ok")),
        "fleet_drifted_count": int(fleet_convergence.get("drifted_count", 0) or 0),
        "receipt_path": receipt.get("receipt_path"),
    }


def build_subsystem_handlers(sup: Any) -> dict[str, Callable[..., dict[str, Any]]]:
    ds = get_facade()
    handlers: dict[str, Callable[..., dict[str, Any]]] = {
        "merge_train": sup._run_merge_train,
        "heartbeat": sup._run_heartbeat,
        "ci_triage": sup._run_ci_triage,
        "orphan_reaper": sup._run_orphan_reaper,
        "stigmergic_reaper": sup._run_stigmergic_reaper,
        "cerebellum": sup._run_cerebellum,
        "local_self_upgrade": sup._run_local_self_upgrade,
        "smartscript_canary": sup._run_smartscript_canary,
        "reopen_radar": sup._run_reopen_radar,
        "blind_witness": sup._run_blind_witness,
        "faculty_formation": sup._run_faculty_formation,
        "immortality": sup._run_immortality,
        "disk_worktree_watchdog": sup._run_disk_worktree_watchdog,
        "restart_reviver": sup._run_restart_reviver,
        "tick_organ_wiring": sup._run_tick_organ_wiring,
        "constitution_evolve": sup._wrap_discovered_subsystem(
            "constitution_evolve", ds.run_constitution_evolve_tick
        ),
        "doctrine_capture": sup._wrap_discovered_subsystem(
            "doctrine_capture",
            getattr(ds, "run_doctrine_capture_tick", run_doctrine_capture_tick),
        ),
        "rsi_living": sup._wrap_discovered_subsystem(
            "rsi_living",
            getattr(ds, "run_rsi_living_tick", run_rsi_living_tick),
        ),
    }
    for name, spec in sup._discovered_subsystems.items():
        if name not in handlers:
            handlers[name] = sup._wrap_discovered_subsystem(name, spec["run"])
    return handlers
