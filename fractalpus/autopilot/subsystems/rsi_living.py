"""Drop-in autopilot subsystem driving the living RSI tick.

Discovered automatically via ``SUBSYSTEM_SPEC`` with zero edits to
``daemon_supervisor.py``.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.quality import astra_scar_ingestor
from fractalpus.rsi._io import suppress_rsi_telemetry
from fractalpus.rsi.autonomous_loop_state import (
    DEFAULT_LOOP_STATE_REL_PATH,
    RSILoopPhase,
    advance_loop_state,
    is_scar_quarantined,
    load_loop_state,
    record_scar_oscillation,
)
from fractalpus.rsi.autopr import is_tier2_allowlisted
from fractalpus.rsi.daemon import ShadowRSIDaemon
from fractalpus.rsi.friction_gate_synthesizer import synthesize_pre_merge_gates
from fractalpus.rsi.pareto_evolver import (
    enforce_mutation_firewall,
    harvest_execution_traces,
)
from fractalpus.rsi.scar_artifact_resolver import (
    DEFAULT_COMPILED_GUARDS_LATEST_RELPATH,
    load_unified_scar_artifacts,
    resolve_scar_artifact_paths,
)
from fractalpus.rsi_propose_cells.borax_tournament import (
    _resolve_repo_root,
    run_borax_tournament,
)
from fractalpus.rsi_propose_cells.guard_compiler import (
    compile_code_guards,
    compile_wave_guards,
)
from fractalpus.rsi_propose_cells.ops_miner import mine_ops_dir
from fractalpus.rsi_propose_cells.pathology_detector import classify_findings
from fractalpus.rsi_propose_cells.scar_triage import build_scars, triage_scars
from fractalpus.rsi_propose_cells.wave_brief import (
    build_wave_plan,
    render_markdown_brief,
)

SUBSYSTEM_NAME = "rsi_living"
DEFAULT_CADENCE_SEC = 600.0
DEFAULT_TIMEOUT_SEC = 45.0

RSI_DIR_REL_PATH = Path(".ops") / "rsi"
LIVING_CYCLE_FILENAME = "living_cycle_latest.json"
COMPILED_GUARDS_FILENAME = Path(DEFAULT_COMPILED_GUARDS_LATEST_RELPATH).name
SCARS_TRIAGED_FILENAME = "scars_triaged_latest.json"
WAVE_BRIEF_FILENAME = "wave_brief_latest.md"
PENDING_TOURNAMENT_FILENAME = "borax_tournament_pending.json"
_FIREWALL_TARGET_PATH = "docs/rsi_living_overlay.md"


def _utc_iso() -> str:
    """Return an ISO-8601 UTC timestamp string ending in ``Z``."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_write_text(target: Path, content: str) -> str | None:
    """Atomically write UTF-8 text to ``target`` using temp file + ``os.replace``.

    Returns an error string on failure or ``None`` on success.
    """
    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
        os.replace(tmp_path, target)
        tmp_path = None
        return None
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _atomic_write_json(target: Path, payload: Any) -> str | None:
    """Atomically serialize ``payload`` as formatted JSON to ``target``."""
    try:
        text = json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n"
    except (TypeError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
    return _atomic_write_text(target, text)


def _ingest_astra_scars(repo_path: Path) -> dict[str, Any]:
    """Ingest verified Astra scars if ``ingest_astra_scars_from_ops`` is available."""
    ingest_fn = getattr(astra_scar_ingestor, "ingest_astra_scars_from_ops", None)
    if not callable(ingest_fn):
        return {
            "status": "pending_ingestor",
            "accepted_count": 0,
            "deduplicated_count": 0,
            "rejected_count": 0,
            "verified_count": 0,
        }
    report = ingest_fn(repo_path, strict=False)
    return {
        "status": "ok",
        "accepted_count": len(getattr(report, "accepted", ())),
        "deduplicated_count": int(getattr(report, "deduplicated_count", 0)),
        "rejected_count": len(getattr(report, "rejected", ())),
        "verified_count": int(getattr(report, "verified_count", 0)),
    }


def _maybe_run_pending_tournament(
    *,
    rsi_dir: Path,
    tournament_root: Path,
    brief_report: dict[str, Any],
    dry_run: bool,
) -> dict[str, Any]:
    """Run a queued Borax tournament when ``borax_tournament_pending.json`` exists."""
    pending_path = rsi_dir / PENDING_TOURNAMENT_FILENAME
    if dry_run or not pending_path.is_file():
        return {"status": "idle", "repo_root": str(tournament_root)}

    try:
        raw_spec = json.loads(pending_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return {
            "status": "error",
            "repo_root": str(tournament_root),
            "error": f"{type(exc).__name__}: {exc}",
        }
    if not isinstance(raw_spec, Mapping):
        return {
            "status": "error",
            "repo_root": str(tournament_root),
            "error": "pending_spec_not_mapping",
        }

    kwargs: dict[str, Any] = {}
    for key in (
        "mode",
        "k",
        "oracle_cmd",
        "challenger_cmd",
        "worktree_root",
        "timeout",
    ):
        if key in raw_spec:
            kwargs[key] = raw_spec[key]

    try:
        result = run_borax_tournament(
            brief_report,
            repo_root=tournament_root,
            **kwargs,
        )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        return {
            "status": "error",
            "repo_root": str(tournament_root),
            "error": f"{type(exc).__name__}: {exc}",
        }
    return {
        "status": "ran",
        "repo_root": str(tournament_root),
        "result": result,
    }


def _scar_identity(scar: Mapping[str, Any]) -> tuple[str, str]:
    """Extract ``(scar_fingerprint, touched_glob)`` from a triaged scar mapping."""
    fingerprint = str(
        scar.get("fingerprint")
        or scar.get("scar_id")
        or scar.get("id")
        or scar.get("signature")
        or "unknown"
    )
    globs = scar.get("target_globs") or scar.get("touched_globs") or ()
    if isinstance(globs, (list, tuple)) and globs:
        touched_glob = str(globs[0])
    else:
        touched_glob = str(scar.get("touched_glob") or scar.get("path") or "*")
    return fingerprint, touched_glob


def _select_disjoint_scar_batch(
    actionable_scars: list[Mapping[str, Any]],
) -> list[dict[str, str]]:
    """Select a deterministic disjoint batch of actionable scars."""
    batch: list[dict[str, str]] = []
    seen_fps: set[str] = set()
    seen_globs: set[str] = set()
    for scar in sorted(actionable_scars, key=_scar_identity):
        fp, touched_glob = _scar_identity(scar)
        if fp in seen_fps:
            continue
        if touched_glob != "*" and touched_glob in seen_globs:
            continue
        seen_fps.add(fp)
        if touched_glob != "*":
            seen_globs.add(touched_glob)
        batch.append({"fingerprint": fp, "touched_glob": touched_glob})
    return batch


def _maybe_emit_pending_tournament(
    *,
    rsi_dir: Path,
    repo_path: Path,
    actionable_scars: list[Mapping[str, Any]],
    disjointness_verified: bool,
    cycle_id: str,
    now_iso: str,
    dry_run: bool,
) -> tuple[dict[str, Any], str | None]:
    """Emit a bounded ``borax_tournament_pending.json`` trigger when disjoint scars exist."""
    rel_path = str((RSI_DIR_REL_PATH / PENDING_TOURNAMENT_FILENAME).as_posix())
    pending_path = rsi_dir / PENDING_TOURNAMENT_FILENAME
    if dry_run:
        return {"status": "skipped_dry_run", "path": rel_path, "emitted": False}, None
    if not actionable_scars:
        return {"status": "idle", "path": rel_path, "emitted": False}, None
    if pending_path.is_file():
        return {"status": "already_pending", "path": rel_path, "emitted": False}, None

    disjoint_batch = _select_disjoint_scar_batch(actionable_scars)
    if not disjoint_batch:
        return {"status": "no_disjoint_batch", "path": rel_path, "emitted": False}, None

    payload: dict[str, Any] = {
        "schema_version": 1,
        "created_utc": now_iso,
        "cycle_id": cycle_id,
        "repo_root": str(repo_path),
        "disjointness_verified": bool(disjointness_verified),
        "reason": "actionable_disjoint_scars",
        "scar_count": len(disjoint_batch),
        "scar_fingerprints": [item["fingerprint"] for item in disjoint_batch],
        "touched_globs": sorted({item["touched_glob"] for item in disjoint_batch}),
        "scars": disjoint_batch,
    }
    err = _atomic_write_json(pending_path, payload)
    if err is not None:
        return {
            "status": "error",
            "path": rel_path,
            "emitted": False,
            "error": err,
        }, err
    return {
        "status": "emitted",
        "path": rel_path,
        "emitted": True,
        "scar_count": len(disjoint_batch),
        "created_utc": now_iso,
    }, None


def _dispatch_actionable_scars(
    *,
    ops_dir: Path,
    actionable_scars: list[Mapping[str, Any]],
    dry_run: bool,
) -> dict[str, Any]:
    """Optionally synthesize pre-merge gates and check Tier-2 allowlist for actionable scars."""
    if dry_run or not actionable_scars:
        return {
            "status": "skipped" if dry_run else "idle",
            "actionable_count": len(actionable_scars),
            "tier2_allowlisted_targets": [],
            "synthesized_gates_count": 0,
        }

    allowlisted_targets: list[str] = []
    for scar in actionable_scars:
        _, touched_glob = _scar_identity(scar)
        if (
            touched_glob != "*"
            and is_tier2_allowlisted(touched_glob)
            and touched_glob not in allowlisted_targets
        ):
            allowlisted_targets.append(touched_glob)

    synthesized_gates_count = 0
    if ops_dir.is_dir():
        try:
            synth = synthesize_pre_merge_gates(
                [ops_dir],
                min_occurrences=2,
                ops_dir=ops_dir,
            )
            synthesized_gates_count = int(synth.get("synthesized_count", 0))
        except Exception:  # noqa: BLE001
            synthesized_gates_count = 0

    return {
        "status": "dispatched",
        "actionable_count": len(actionable_scars),
        "tier2_allowlisted_targets": allowlisted_targets,
        "synthesized_gates_count": synthesized_gates_count,
    }


def run_rsi_living_tick(
    repo_root: Path | str,
    config: Mapping[str, Any] | None = None,
    *,
    dry_run: bool | None = None,
    live_triage: bool | None = None,
) -> dict[str, Any]:
    """Execute one living RSI tick across mining, triage, guards, brief, and scars."""
    repo_path = Path(repo_root).resolve()
    ops_dir = repo_path / ".ops"
    rsi_dir = repo_path / RSI_DIR_REL_PATH
    loop_state_path = repo_path / DEFAULT_LOOP_STATE_REL_PATH
    now_iso = _utc_iso()
    cycle_id = f"rsi-{now_iso}"

    if dry_run is not None:
        effective_dry_run = bool(dry_run)
    elif isinstance(config, Mapping):
        effective_dry_run = bool(config.get("dry_run", False))
    else:
        effective_dry_run = False

    if live_triage is not None:
        effective_live_triage = bool(live_triage)
    elif isinstance(config, Mapping) and "live_triage" in config and config.get("live_triage") is not None:
        effective_live_triage = bool(config.get("live_triage"))
    else:
        effective_live_triage = not effective_dry_run

    loop_state, quarantine_receipt = load_loop_state(loop_state_path)
    if not effective_dry_run:
        loop_state = advance_loop_state(
            loop_state_path,
            next_phase=RSILoopPhase.OBSERVE,
            cycle_id=cycle_id,
            detail={"dry_run": effective_dry_run, "live_triage": effective_live_triage},
        )

    telemetry_ctx: contextlib.AbstractContextManager[Any] = (
        suppress_rsi_telemetry() if effective_dry_run else contextlib.nullcontext()
    )
    with telemetry_ctx:
        astra_result = _ingest_astra_scars(repo_path)

        daemon = ShadowRSIDaemon(repo_root=repo_path)
        daemon_ready = daemon.readiness()

        trace_bundle = harvest_execution_traces(repo_path, ops_dir=ops_dir)
        trace_summary = {
            "trace_count": int(trace_bundle.trace_count),
            "summary": str(trace_bundle.summary),
        }
        firewall_result = enforce_mutation_firewall(
            _FIREWALL_TARGET_PATH,
            before_text="",
            after_text="",
            repo_root=repo_path,
            ops_dir=ops_dir,
        )
        firewall_summary = {
            "target_path": _FIREWALL_TARGET_PATH,
            "allowed": bool(firewall_result.allowed),
            "violations": list(firewall_result.violations),
        }

        if ops_dir.is_dir():
            mined = mine_ops_dir(ops_dir)
        else:
            mined = {"events": [], "artifact_stats": {}, "warnings": []}

        classified = classify_findings(mined, min_frequency=1)
        findings = list(classified.get("findings") or [])

        scars = build_scars(findings, generated_utc=now_iso)
        triaged_scars = triage_scars(scars, live=effective_live_triage)

        if not effective_dry_run:
            loop_state = advance_loop_state(
                loop_state_path,
                next_phase=RSILoopPhase.DIAGNOSE,
                cycle_id=cycle_id,
                detail={
                    "findings_count": len(findings),
                    "scars_count": len(triaged_scars),
                    "live_triage": effective_live_triage,
                },
            )

        actionable_scars: list[Mapping[str, Any]] = []
        quarantined_scar_keys: list[str] = []
        for scar in triaged_scars:
            if not isinstance(scar, Mapping):
                continue
            fp, glob = _scar_identity(scar)
            if is_scar_quarantined(loop_state, scar_fingerprint=fp, touched_glob=glob):
                quarantined_scar_keys.append(f"{fp}::{glob}")
                continue
            if scar.get("oscillated") is True:
                osc = record_scar_oscillation(
                    loop_state,
                    scar_fingerprint=fp,
                    touched_glob=glob,
                )
                if osc.get("quarantined"):
                    quarantined_scar_keys.append(f"{fp}::{glob}")
                    continue
            actionable_scars.append(scar)

        dispatch_summary = _dispatch_actionable_scars(
            ops_dir=ops_dir,
            actionable_scars=actionable_scars,
            dry_run=effective_dry_run,
        )
        if not effective_dry_run and actionable_scars:
            loop_state = advance_loop_state(
                loop_state_path,
                next_phase=RSILoopPhase.DISPATCH,
                cycle_id=cycle_id,
                detail={
                    "actionable_scars_count": len(actionable_scars),
                    "quarantined_scars_count": len(quarantined_scar_keys),
                },
            )

        code_guards = compile_code_guards(
            findings,
            repo_root=repo_path,
            now_utc=now_iso,
        )
        wave_guards = compile_wave_guards(
            repo_root=repo_path,
            now_utc=now_iso,
        )
        prior_scar_paths = resolve_scar_artifact_paths(repo_path)
        prior_scar_entries = load_unified_scar_artifacts(repo_path, include_inactive=False)

        plan = build_wave_plan(
            findings,
            repo=repo_path.name,
            source_ops_dir=ops_dir.name,
            generated_utc=now_iso,
        )
        brief_report: dict[str, Any] = {
            "summary": {
                "generated_utc": now_iso,
                "min_frequency": 1,
                "total_raw_events": len(mined.get("events") or []),
                "total_raw_findings": len(findings),
                "total_filtered_findings": len(findings),
            },
            "artifact_stats": dict(mined.get("artifact_stats") or {}),
            "mast_breakdown": dict(classified.get("mast_breakdown") or {}),
            "findings": findings,
            "scars": triaged_scars,
            "plan": plan,
            "disjointness": {
                "verified": bool(plan.get("disjointness_verified", False)),
                "epic_overlaps": 0,
                "sub_issue_overlaps": 0,
            },
        }
        markdown_brief = render_markdown_brief(brief_report)

        tournament_root = _resolve_repo_root(repo_path)
        tournament_state = _maybe_run_pending_tournament(
            rsi_dir=rsi_dir,
            tournament_root=tournament_root,
            brief_report=brief_report,
            dry_run=effective_dry_run,
        )

    compiled_guards_payload: dict[str, Any] = {
        "generated_utc": now_iso,
        "repo_root": str(repo_path),
        "code_guards": code_guards,
        "wave_guards": wave_guards,
    }
    scars_triaged_payload: dict[str, Any] = {
        "generated_utc": now_iso,
        "repo_root": str(repo_path),
        "count": len(triaged_scars),
        "scars": triaged_scars,
    }

    receipt: dict[str, Any] = {
        "status": "ok",
        "subsystem": SUBSYSTEM_NAME,
        "timestamp_utc": now_iso,
        "dry_run": effective_dry_run,
        "repo_root": str(repo_path),
        "astra_scars": astra_result,
        "daemon_ready": daemon_ready,
        "traces": trace_summary,
        "firewall": firewall_summary,
        "mining": {
            "events_count": len(mined.get("events") or []),
            "findings_count": len(findings),
            "warnings_count": len(mined.get("warnings") or []),
        },
        "scars_count": len(triaged_scars),
        "guards": {
            "code_guards_count": len(code_guards),
            "wave_guards_count": len(wave_guards),
            "resolved_prior_artifacts_count": len(prior_scar_paths),
            "resolved_prior_scar_count": len(prior_scar_entries),
            "resolved_prior_artifact_files": [p.name for p in prior_scar_paths],
        },
        "plan": {
            "epics_count": len(plan.get("epics") or []),
            "disjointness_verified": bool(plan.get("disjointness_verified", False)),
        },
        "borax_tournament": tournament_state,
        "live_triage": effective_live_triage,
        "loop_state": {
            "path": DEFAULT_LOOP_STATE_REL_PATH.as_posix(),
            "phase": loop_state.phase,
            "generation": loop_state.generation,
            "cycle_id": loop_state.cycle_id,
            "quarantined_scars_count": len(quarantined_scar_keys),
            "corrupt_state_quarantined": quarantine_receipt is not None,
        },
        "dispatch": dispatch_summary,
        "persisted_files": [],
    }

    if not effective_dry_run:
        persist_errors: dict[str, str] = {}
        writes: tuple[tuple[str, str | None], ...] = (
            (
                COMPILED_GUARDS_FILENAME,
                _atomic_write_json(
                    rsi_dir / COMPILED_GUARDS_FILENAME, compiled_guards_payload
                ),
            ),
            (
                SCARS_TRIAGED_FILENAME,
                _atomic_write_json(
                    rsi_dir / SCARS_TRIAGED_FILENAME, scars_triaged_payload
                ),
            ),
            (
                WAVE_BRIEF_FILENAME,
                _atomic_write_text(rsi_dir / WAVE_BRIEF_FILENAME, markdown_brief),
            ),
        )
        persisted: list[str] = []
        for filename, err in writes:
            if err is not None:
                persist_errors[filename] = err
            else:
                persisted.append(str((RSI_DIR_REL_PATH / filename).as_posix()))

        pending_trigger, pending_err = _maybe_emit_pending_tournament(
            rsi_dir=rsi_dir,
            repo_path=repo_path,
            actionable_scars=actionable_scars,
            disjointness_verified=bool(plan.get("disjointness_verified", False)),
            cycle_id=cycle_id,
            now_iso=now_iso,
            dry_run=effective_dry_run,
        )
        receipt["borax_tournament_trigger"] = pending_trigger
        if pending_err is not None:
            persist_errors[PENDING_TOURNAMENT_FILENAME] = pending_err
        elif pending_trigger.get("emitted"):
            persisted.append(
                str((RSI_DIR_REL_PATH / PENDING_TOURNAMENT_FILENAME).as_posix())
            )

        living_cycle_rel = str((RSI_DIR_REL_PATH / LIVING_CYCLE_FILENAME).as_posix())
        receipt["persisted_files"] = [*persisted, living_cycle_rel]
        if persist_errors:
            receipt["persist_errors"] = dict(persist_errors)

        living_err = _atomic_write_json(rsi_dir / LIVING_CYCLE_FILENAME, receipt)
        if living_err is not None:
            persist_errors[LIVING_CYCLE_FILENAME] = living_err
            receipt["persisted_files"] = persisted
            receipt["persist_errors"] = persist_errors

    return receipt


SUBSYSTEM_SPEC: dict[str, Any] = {
    "name": SUBSYSTEM_NAME,
    "cadence_sec": DEFAULT_CADENCE_SEC,
    "timeout_sec": DEFAULT_TIMEOUT_SEC,
    "run": run_rsi_living_tick,
}

__all__ = [
    "COMPILED_GUARDS_FILENAME",
    "DEFAULT_CADENCE_SEC",
    "DEFAULT_TIMEOUT_SEC",
    "LIVING_CYCLE_FILENAME",
    "PENDING_TOURNAMENT_FILENAME",
    "RSI_DIR_REL_PATH",
    "SCARS_TRIAGED_FILENAME",
    "SUBSYSTEM_NAME",
    "SUBSYSTEM_SPEC",
    "WAVE_BRIEF_FILENAME",
    "run_rsi_living_tick",
]
