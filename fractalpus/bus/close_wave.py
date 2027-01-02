"""Bus command cell: close-wave (thin SelfCleaningLease + fast_retire + post-wave consolidation caller)."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import math
import os
import pathlib
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from fractalpus.bus import BusCommandSpec, resolve_org_bus
from fractalpus.bus.self_cleaning_lease import LeaseManager, _atomic_write_json
from fractalpus.rsi.retire_safety_verifier import (
    verify_retire_batch,
    verify_retire_candidate,
)

_logger = logging.getLogger(__name__)


def _safe_slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "").strip()).strip("._-") or "unknown"


def _resolve_repo_and_ops(
    args: argparse.Namespace, *, repo_root: pathlib.Path | str | None = None, ops_dir: pathlib.Path | str | None = None,
) -> tuple[pathlib.Path, pathlib.Path]:
    from fractalpus.supervisor.lifecycle import resolve_lifecycle_ops_dir

    raw_repo = repo_root if repo_root is not None else getattr(args, "repo_root", "")
    resolved_repo = pathlib.Path(raw_repo).resolve() if str(raw_repo or "").strip() else pathlib.Path.cwd().resolve()
    return resolved_repo, resolve_lifecycle_ops_dir(resolved_repo, ops_dir if ops_dir is not None else getattr(args, "ops_dir", ""))


def _emit_bus_decision_effect(
    *, organ_id: str, action: str, consumer_id: str, activation_mechanism: str, before: Any, after: Any,
    receipt_id: str, effective: bool = True, ops_dir: pathlib.Path | str | None = None, detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
        return record_organ_activation(
            organ_id, phase=f"bus:{action}", invoked=True, effective=bool(effective), provenance="live_execution",
            decision_contract={"schema_version": "DecisionContractV1", "producer_id": organ_id, "identified_consumer": consumer_id, "activation_mechanism": activation_mechanism, "default_on": True},
            decision_effect={"schema_version": "DecisionEffectV1", "producer_id": organ_id, "claimed_state": "EFFECTIVE" if effective else "INVOKED", "provenance": "live_execution", "crash_count": 0 if effective else 1, "behavioral_delta": {"changed": bool(effective), "before": str(before), "after": str(after), "receipt_id": str(receipt_id)}},
            detail={"action": action, **(detail or {})}, ops_dir=None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir,
        )
    except (ImportError, OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        _logger.debug("close_wave decision effect emission failed: %s", exc)
        return None


def _safe_resolve_ops_for_telemetry(
    args: argparse.Namespace, *, repo_root: pathlib.Path | str | None = None, ops_dir: pathlib.Path | str | None = None,
) -> pathlib.Path | str | None:
    if os.environ.get("FRACTALPUS_OPS_DIR"):
        return None
    try:
        return _resolve_repo_and_ops(args, repo_root=repo_root, ops_dir=ops_dir)[1]
    except Exception:
        return (ops_dir if ops_dir is not None else getattr(args, "ops_dir", None)) or None


def teardown_wave_leases(
    ops_dir: pathlib.Path | str, *, shifts_dir: pathlib.Path | str | None = None, cids: Sequence[str] | None = None,
    archive: bool = True, dry_run: bool = False, call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Release active wave leases via SelfCleaningLease + fast_retire_conversation."""
    from fractalpus.bus.retire import fast_retire_conversation

    eff_ops, eff_shifts = pathlib.Path(ops_dir), pathlib.Path(shifts_dir) if shifts_dir else (pathlib.Path(ops_dir) / "shifts")
    mgr = LeaseManager(eff_ops, shifts_dir=eff_shifts, retire_callback=lambda cid: fast_retire_conversation(cid, archive=archive, shifts_dir=eff_shifts, ops_dir=eff_ops, call_cs_fn=call_cs_fn))
    targets = [
        str(c).strip()
        for c in (cids if cids is not None else [r.cid for r in mgr.list_active_leases() if not r.parent_cid])
        if str(c or "").strip()
    ]
    if dry_run or not targets:
        return {"ok": True, "dry_run": dry_run, "released": [], "targets": targets}
    return {"ok": True, "dry_run": False, "released": [mgr.release_lease(cid, cascade=True, retired_fields={"retired": True, "active": False}) for cid in targets], "targets": targets}


def verify_wave_retire_safety(
    candidates: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    *,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Verify retire candidate(s) against active-lease and tombstone guards."""
    if isinstance(candidates, Mapping):
        return verify_retire_candidate(
            target=str(candidates.get("target") or ""),
            leases=candidates.get("leases") or (),
            tombstone=candidates.get("tombstone"),
            now_utc=candidates.get("now_utc", now_utc),
            candidate_id=str(candidates.get("candidate_id") or ""),
        )
    return verify_retire_batch(candidates, now_utc=now_utc)


def run_post_wave_consolidation(
    args: argparse.Namespace, *, repo_root: pathlib.Path | str | None = None, ops_dir: pathlib.Path | str | None = None,
    wave_id: str | None = None, budget_seconds: float | None = None, dry_run: bool | None = None, _force: bool = False,
) -> dict[str, Any]:
    """Run bounded post-wave sleep consolidation with idempotency and fail-safe guards."""
    t0 = time.perf_counter()
    resolved_wave = str((wave_id if wave_id is not None else getattr(args, "wave", "")) or "").strip()

    def _emit_cons(eff: bool, after: str, ops_hint: Any, detail: dict[str, Any]) -> None:
        _emit_bus_decision_effect(organ_id="fractalpus.bus.close_wave", action="run_post_wave_consolidation", consumer_id="fractalpus.consolidation.sleep_engine", activation_mechanism="post_wave_consolidation", before=f"wave:{resolved_wave or 'unknown'}:unconsolidated", after=after, receipt_id=resolved_wave or "wave-unknown", effective=eff, ops_dir=ops_hint, detail={"wave_id": resolved_wave, "elapsed_ms": max(0.01, round((time.perf_counter() - t0) * 1000.0, 3)), **detail})

    if not _force and getattr(args, "_consolidation_ran", False):
        _emit_cons(False, "skipped:already_ran", _safe_resolve_ops_for_telemetry(args, repo_root=repo_root, ops_dir=ops_dir), {"reason": "already_ran"})
        return {"skipped": True, "reason": "already_ran", "idempotent_skip": True}
    setattr(args, "_consolidation_ran", True)

    skip = "disabled_by_flag" if bool(getattr(args, "no_sleep", False)) else ("FRACTALPUS_DISABLE_POST_WAVE_SLEEP=1" if os.environ.get("FRACTALPUS_DISABLE_POST_WAVE_SLEEP", "").strip() == "1" else "")
    if skip:
        _emit_cons(False, f"skipped:{skip}", _safe_resolve_ops_for_telemetry(args, repo_root=repo_root, ops_dir=ops_dir), {"reason": skip})
        return {"skipped": True, "reason": skip, "ok": True}

    raw_budget = budget_seconds if budget_seconds is not None else getattr(args, "sleep_budget_seconds", 55.0)
    try:
        parsed_budget = float(raw_budget)
        if not math.isfinite(parsed_budget) or parsed_budget <= 0:
            raise ValueError("non-finite or non-positive budget")
        resolved_budget = max(0.05, min(59.0, parsed_budget))
    except (TypeError, ValueError):
        resolved_budget = 55.0
    resolved_dry_run = bool(dry_run) if dry_run is not None else bool(getattr(args, "dry_run", False))
    resolved_ops: pathlib.Path | str | None = None
    try:
        from fractalpus.consolidation import sleep_engine

        resolved_repo, resolved_ops = _resolve_repo_and_ops(args, repo_root=repo_root, ops_dir=ops_dir)
        result = sleep_engine.run_post_wave_consolidation(resolved_repo, ops_dir=resolved_ops, wave_id=resolved_wave, budget_seconds=resolved_budget, dry_run=resolved_dry_run)
        if not resolved_dry_run and resolved_ops is not None and pathlib.Path(resolved_ops).is_dir() and isinstance(result, dict):
            try:
                from fractalpus.bus_cells.s2_trace_distill_cell import (
                    run_s2_trace_distillation_closeout,
                )

                upd = {**result, "s2_trace_distill": run_s2_trace_distillation_closeout(resolved_repo, ops_dir=resolved_ops)}
                orig_sha = upd.get("receipt_sha256")
                if "receipt_sha256" in upd:
                    upd["receipt_sha256"] = sleep_engine._sha256_canonical({k: v for k, v in upd.items() if k != "receipt_sha256"})
                if orig_sha and upd.get("status") != "error" and not upd.get("error"):
                    rpath = pathlib.Path(str(upd["receipt_path"])) if upd.get("receipt_path") else (pathlib.Path(resolved_ops) / "consolidation" / f"post_wave_{sleep_engine._slugify(str(upd.get('wave_id') or resolved_wave), max_len=48)}_receipt.json")
                    if rpath.is_file() and json.loads(rpath.read_text(encoding="utf-8")).get("receipt_sha256") == orig_sha:
                        sleep_engine._atomic_write_json(rpath, upd)
                        sleep_engine._append_jsonl_line(rpath.parent / "post_wave_receipts.jsonl", {"schema_version": upd.get("schema_version", getattr(sleep_engine, "SCHEMA_VERSION", "1.0")), "wave_id": str(upd.get("wave_id", resolved_wave)), "evaluated_utc": upd.get("evaluated_utc"), "wall_clock_ms": upd.get("wall_clock_ms"), "budget_exhausted": bool(upd.get("budget_exhausted", False)), "all_stages_ok": upd.get("all_stages_ok"), "receipt_sha256": upd["receipt_sha256"], "supersedes_receipt_sha256": orig_sha, "receipt_path": str(rpath)})
                result = upd
            except (ImportError, OSError, json.JSONDecodeError, ValueError, TypeError, KeyError, RuntimeError) as exc:
                _logger.warning("s2_trace_distill closeout failed for wave=%s: %s", resolved_wave, exc)
        is_eff = isinstance(result, dict) and not resolved_dry_run and not bool(result.get("dry_run")) and not bool(result.get("skipped")) and result.get("ok", True) is not False and result.get("status") == "ok" and result.get("all_stages_ok") is True
        after = f"wave:{resolved_wave or 'unknown'}:{'consolidated' if is_eff else (str(result.get('status') or result.get('reason') or 'noop') if isinstance(result, dict) else 'noop')}"
        _emit_cons(is_eff, after, resolved_ops, {"dry_run": resolved_dry_run, "budget_seconds": resolved_budget, **({"measured_benefit": {"consolidation_completed": 1}} if is_eff else {})})
        return result
    except Exception as exc:
        err = {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {exc}", "wave_id": resolved_wave, "dry_run": resolved_dry_run}
        _emit_cons(False, f"error:{type(exc).__name__}", resolved_ops or _safe_resolve_ops_for_telemetry(args, repo_root=repo_root, ops_dir=ops_dir), {"dry_run": resolved_dry_run, "error": err["error"]})
        return err


def _record_wave_scorecard(
    args: argparse.Namespace, *, repo_root: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None, wave_id: str | None = None, dry_run: bool | None = None,
) -> dict[str, Any]:
    wave = str((wave_id if wave_id is not None else getattr(args, "wave", "")) or "").strip() or "wave-current"
    is_dry = bool(dry_run) if dry_run is not None else bool(getattr(args, "dry_run", False))
    try:
        from fractalpus.rsi.wave_scorecard import (
            compute_wave_scorecard,
            record_wave_scorecard,
        )

        repo, ops = _resolve_repo_and_ops(args, repo_root=repo_root, ops_dir=ops_dir)
        sc, extra = (compute_wave_scorecard(repo, wave_id=wave, ops_dir=ops), {}) if is_dry else ((r := record_wave_scorecard(repo, wave_id=wave, ops_dir=ops))[0], {"history_path": str(r[1]), "latest_path": str(r[2])})
        return {"ok": True, "dry_run": is_dry, "wave_id": wave, **extra, "organ_effective_ratio": sc.get("organ_effective_ratio"), "autophagy_due": sc.get("autophagy_due", []), "unrealized_potential": sc.get("unrealized_potential", [])}
    except Exception as exc:
        return {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {exc}", "wave_id": wave, "dry_run": is_dry}


def _verify_wave_harvest_evidence(
    args: argparse.Namespace, *, repo_root: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None, wave_id: str | None = None,
) -> dict[str, Any]:
    """Verify wave harvest snapshots for dedup, ordering, and SHA-384 digests (fail-open)."""
    wave = str((wave_id if wave_id is not None else getattr(args, "wave", "")) or "").strip() or "wave-current"
    try:
        from fractalpus.rsi.harvest_evidence_verifier import verify_harvest_evidence

        _, ops = _resolve_repo_and_ops(args, repo_root=repo_root, ops_dir=ops_dir)
        snap_path = ops / "rsi" / "wave_snapshots.jsonl"
        if not snap_path.is_file():
            return {"ok": True, "skipped": True, "reason": "no_wave_snapshots", "wave_id": wave}
        records: list[dict[str, Any]] = []
        for raw_line in snap_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            item = json.loads(line)
            if isinstance(item, dict):
                records.append(item)
        require_digests = any(isinstance(r.get("evidence_sha384"), str) and r.get("evidence_sha384") for r in records)
        report = verify_harvest_evidence(records, require_digests=require_digests)
        return {"ok": bool(report["ok"]), "wave_id": wave, "require_digests": require_digests, **report}
    except (OSError, json.JSONDecodeError, ValueError, TypeError, ImportError) as exc:
        return {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {exc}", "wave_id": wave}


def _run_wave_frontier_inquisition(
    args: argparse.Namespace, *, repo_root: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None, wave_id: str | None = None, dry_run: bool | None = None,
) -> dict[str, Any]:
    wave = str((wave_id if wave_id is not None else getattr(args, "wave", "")) or "").strip() or "wave-current"
    is_dry = bool(dry_run) if dry_run is not None else bool(getattr(args, "dry_run", False))
    if is_dry:
        return {"ok": True, "dry_run": True, "skipped": True, "wave_id": wave, "gate": "wave_closeout"}
    ops: pathlib.Path | None = None
    try:
        from fractalpus.quality.wave_inquisition_runner import run_wave_inquisition

        repo, ops = _resolve_repo_and_ops(args, repo_root=repo_root, ops_dir=ops_dir)
        r = run_wave_inquisition(repo, wave_id=wave, gate="wave_closeout", ops_dir=ops)
        return {"ok": r.ok, "status": r.status, "exit_code": r.exit_code, "p0_count": r.p0_count, "scanned_files": r.scanned_files, "intelligence_tier": r.intelligence_tier, "degraded": r.degraded, "wave_id": r.wave_id, "gate": r.gate, "sha256": r.sha256, "receipt_path": r.receipt_path}
    except Exception as exc:
        try:
            from fractalpus.bus_cells._deps import record_degraded_organ
            record_degraded_organ("fractalpus.quality.wave_inquisition_runner", exc, context=f"close_wave:{wave}", ops_dir=ops, emit_stderr=True)
        except (ImportError, OSError, ValueError, TypeError, RuntimeError) as de_exc:
            _logger.warning("record_degraded_organ failed for wave=%s: %s", wave, de_exc)
        return {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {exc}", "wave_id": wave, "gate": "wave_closeout", "dry_run": is_dry}


def _verify_synthesized_gates_determinism(
    args: argparse.Namespace, *, repo_root: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None, wave_id: str | None = None, dry_run: bool | None = None,
) -> dict[str, Any]:
    wave = str((wave_id if wave_id is not None else getattr(args, "wave", "")) or "").strip() or "wave-current"
    is_dry = bool(dry_run) if dry_run is not None else bool(getattr(args, "dry_run", False))
    try:
        from fractalpus.rsi.friction_gate_determinism_verifier import (
            verify_gate_outputs_determinism,
        )
        from fractalpus.rsi.friction_gate_synthesizer import load_gate_specs

        _, ops = _resolve_repo_and_ops(args, repo_root=repo_root, ops_dir=ops_dir)
        candidates = (ops / "rsi" / "synthesized_gates.json", ops / "synthesized_gates.json")
        gates_path = next((p for p in candidates if p.is_file()), None)
        if gates_path is None:
            return {"ok": True, "skipped": True, "reason": "no_synthesized_gates", "wave_id": wave, "dry_run": is_dry}
        gates = load_gate_specs(gates_path)
        report = verify_gate_outputs_determinism([gates])
        return {"ok": report.passed, "wave_id": wave, "dry_run": is_dry, "gates_path": str(gates_path), **report.to_dict()}
    except Exception as exc:
        return {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {exc}", "wave_id": wave, "dry_run": is_dry}


def _verify_causal_chains(
    args: argparse.Namespace, *, repo_root: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None, wave_id: str | None = None,
) -> dict[str, Any]:
    """Verify wave causal-chain records for broken links, cycles, and SHA-384 digests (fail-open)."""
    wave = str((wave_id if wave_id is not None else getattr(args, "wave", "")) or "").strip() or "wave-current"
    try:
        from fractalpus.rsi.causal_chain_collector_verifier import (
            DEFAULT_DIGEST_FIELD,
            verify_causal_chain_integrity,
        )

        _, ops = _resolve_repo_and_ops(args, repo_root=repo_root, ops_dir=ops_dir)
        chains_path = ops / "rsi" / "causal_chains.jsonl"
        if not chains_path.is_file():
            return {"ok": True, "skipped": True, "reason": "no_causal_chains", "wave_id": wave}
        records: list[dict[str, Any]] = []
        for raw_line in chains_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            item = json.loads(line)
            if isinstance(item, dict):
                records.append(item)
        require_digests = any(isinstance(r.get(DEFAULT_DIGEST_FIELD), str) and r.get(DEFAULT_DIGEST_FIELD) for r in records)
        report = verify_causal_chain_integrity(records, require_digests=require_digests)
        return {"ok": bool(report["ok"]), "wave_id": wave, "require_digests": require_digests, **report}
    except (OSError, json.JSONDecodeError, ValueError, TypeError, ImportError) as exc:
        return {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {exc}", "wave_id": wave}


def cmd_close_wave(args: argparse.Namespace) -> int:
    """Execute close-wave, release active SelfCleaningLeases, and run bounded post-wave consolidation."""
    t0 = time.perf_counter()
    raw_wave = str(getattr(args, "wave", "") or "").strip()
    if not raw_wave:
        print(json.dumps({"ok": False, "action": "close-wave", "error": "Provide a non-empty --wave identifier."}), file=sys.stderr, flush=True)
        return 2
    setattr(args, "_consolidation_ran", True)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = resolve_org_bus().cmd_close_wave(args)

    sleep_r = sc_r = inq_r = hv_r = gd_r = cc_r = lease_r = None
    if rc == 0:
        if not bool(getattr(args, "no_retire", False)) and not bool(getattr(args, "dry_run", False)):
            try:
                if ((resolved_ops := _resolve_repo_and_ops(args)[1]) / "leases").is_dir():
                    lease_r = teardown_wave_leases(resolved_ops, shifts_dir=getattr(args, "shifts_dir", "") or None, archive=bool(getattr(args, "archive", True)))
            except Exception as exc:
                lease_r = {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {exc}"}
        sleep_r, sc_r, inq_r = run_post_wave_consolidation(args, _force=True), _record_wave_scorecard(args), _run_wave_frontier_inquisition(args)
        hv_r = _verify_wave_harvest_evidence(args)
        gd_r = _verify_synthesized_gates_determinism(args)
        cc_r = _verify_causal_chains(args)

    raw_stdout = buf.getvalue()
    parsed = None
    if sleep_r is not None and raw_stdout.strip():
        try:
            parsed = json.loads(raw_stdout)
        except (json.JSONDecodeError, TypeError, ValueError):
            parsed = None
    if sleep_r is not None and isinstance(parsed, dict):
        parsed["post_wave_consolidation"] = sleep_r
        parsed.update({k: sleep_r[k] for k in ("legible_scoreboard_line", "semantic_state_digest") if isinstance(sleep_r, dict) and k in sleep_r})
        parsed.update({k: v for k, v in (("wave_scorecard", sc_r), ("frontier_inquisition", inq_r), ("harvest_evidence", hv_r), ("gate_determinism", gd_r), ("causal_chains", cc_r)) if v is not None})
        if lease_r and (lease_r.get("released") or lease_r.get("ok") is False):
            parsed["lease_teardown"] = lease_r
        print(json.dumps(parsed, indent=2), flush=True)
    else:
        sys.stdout.write(raw_stdout)
        sys.stdout.flush()
        if isinstance(sleep_r, dict) and sleep_r.get("status") == "error" and not bool(getattr(args, "dry_run", False)):
            try:
                _atomic_write_json(_resolve_repo_and_ops(args)[1] / "consolidation" / f"post_wave_{_safe_slug(str(getattr(args, 'wave', '') or ''))}_receipt.json", sleep_r)
            except (OSError, TypeError, ValueError, RuntimeError) as exc:
                _logger.warning("Failed to persist post-wave error receipt: %s", exc)

    raw_wave, is_eff = str(getattr(args, "wave", "") or "").strip(), rc == 0
    _emit_bus_decision_effect(organ_id="fractalpus.bus.close_wave", action="close_wave", consumer_id="fractalpus.cli.bus.close_wave", activation_mechanism="cli_command", before=f"wave:{raw_wave or 'unknown'}:open", after=f"wave:{raw_wave or 'unknown'}:{'closed' if is_eff else f'rc={rc}'}", receipt_id=raw_wave or "wave-unknown", effective=is_eff, ops_dir=_safe_resolve_ops_for_telemetry(args), detail={"wave_id": raw_wave, "rc": rc, "dry_run": bool(getattr(args, "dry_run", False)), "sleep_skipped": bool(isinstance(sleep_r, dict) and sleep_r.get("skipped")), "scorecard_ok": bool(isinstance(sc_r, dict) and sc_r.get("ok")), "inquisition_ok": bool(isinstance(inq_r, dict) and inq_r.get("ok")), "elapsed_ms": max(0.01, round((time.perf_counter() - t0) * 1000.0, 3)), **({"measured_benefit": {"wave_closed": 1}} if is_eff else {})})
    return rc


def register_close_wave_commands(subparsers, org_bus_mod=None):
    org_bus = resolve_org_bus(org_bus_mod)
    p = subparsers.add_parser("close-wave", allow_abbrev=False)
    p.add_argument("--wave", required=True)
    for flag in ("--manifest", "--repo-root", "--shifts-dir", "--ops-dir", "--current-md", "--handoff-out", "--intent"):
        p.add_argument(flag, default="")
    p.add_argument("--next-move", action="append", default=[])
    for flag in ("--no-retire", "--dry-run"):
        p.add_argument(flag, action="store_true")
    for name in ("archive", "recursive"):
        p.add_argument(f"--{name}", dest=name, action="store_true")
        p.add_argument(f"--no-{name}", dest=name, action="store_false")
    org_bus._add_telemetry_cli_args(p)
    p.add_argument("--no-sleep", dest="no_sleep", action="store_true", default=False)
    p.add_argument("--sleep-budget-seconds", dest="sleep_budget_seconds", type=float, default=55.0)
    p.set_defaults(func=cmd_close_wave, archive=True, recursive=True, no_sleep=False, sleep_budget_seconds=55.0)


register_close_wave_command = register_close_wave_commands
BUS_COMMAND_SPEC = BusCommandSpec(names=("close-wave",), register=register_close_wave_commands, help="Close a wave and run bounded post-wave sleep consolidation")
