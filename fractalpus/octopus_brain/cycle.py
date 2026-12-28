"""End-to-end 6-organ Self-Tooling & Evolutionary Brain cycle orchestrator.

Pure Python 3.10+ stdlib. Coordinates:
1. ``cognitive_profiler``
2. ``library_compressor``
3. ``invention_synthesizer``
4. ``promote_gate`` (fail-closed Tier-A shadow verify & Tier-B approval queue)
5. ``map_elites`` + ``evolution``
6. ``autophagy`` (observation-wave-protected ROI scoring from ledger)
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any
import uuid

from fractalpus.effective_work import (
    STATUS_ACTIVE_EFFECTIVE,
    STATUS_ACTIVE_LOW_EFFECT,
    STATUS_UNREALIZED_POTENTIAL,
    classify_organ_utilization,
)

from .ledger import (
    _emit_decision_effect_safe,
    _resolve_active_wave_id,
    record_organ_result,
    summarize_organ_ledger,
)
from .promote_gate import shadow_verify_and_promote

__all__ = ["arm_self_tooling_cycle_session_start", "run_self_tooling_cycle"]

_LAST_CYCLE_RELPATH = Path(".ops") / "octopus_tools" / "last_cycle.json"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write a JSON object to *path* using a same-directory temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_name = handle.name
            json.dump(payload, handle, indent=2, sort_keys=True, default=str)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def _read_jsonl_safe(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    records.append(parsed)
    except OSError:
        return []
    return records


def _load_outcomes(
    repo_path: Path, outcomes: Sequence[Mapping[str, Any]] | None
) -> list[dict[str, Any]]:
    if outcomes is not None:
        return [dict(item) for item in outcomes if isinstance(item, Mapping)]
    ops = repo_path / ".ops"
    return (
        _read_jsonl_safe(ops / "outcomes.jsonl")
        + _read_jsonl_safe(ops / "octopus_tools" / "outcomes.jsonl")
        + _read_jsonl_safe(ops / "cognitive_traces.jsonl")
    )


def arm_self_tooling_cycle_session_start(
    repo_root: Path | str,
    *,
    ops_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Emit verified 2-event session-start arming telemetry for the self-tooling cycle."""
    repo_path = Path(repo_root).resolve()
    exec_id = f"cycle-arm-{uuid.uuid4().hex[:12]}"
    organ_id = "fractalpus.octopus_brain.cycle"
    consumer_id = "session_start.self_tooling_consumer"
    activation_mechanism = "session_start:self_tooling_cycle_completed"
    phase = "session_start"
    receipt = _emit_decision_effect_safe(
        organ_id,
        consumer_id=consumer_id,
        activation_mechanism=activation_mechanism,
        phase=phase,
        before="cycle_unarmed",
        after="cycle_armed",
        receipt_id=exec_id,
        effective=True,
        ops_dir=ops_dir,
        repo_root=repo_path,
        execution_id=exec_id,
    )
    safe_receipt = json.loads(json.dumps(receipt, default=str)) if receipt is not None else None
    return {
        "ok": True,
        "armed": True,
        "organ_id": organ_id,
        "consumer_id": consumer_id,
        "activation_mechanism": activation_mechanism,
        "phase": phase,
        "execution_id": exec_id,
        "ledger_receipt": safe_receipt,
    }


def run_self_tooling_cycle(
    repo_root: Path | str,
    *,
    trajectories: Sequence[Mapping[str, Any]] | None = None,
    outcomes: Sequence[Mapping[str, Any]] | None = None,
    extra_candidates: Sequence[Mapping[str, Any]] | None = None,
    min_observation_waves: int = 1,
    execution_id: str | None = None,
    wave_id: str | None = None,
    emit_cycle_receipt: bool = False,
) -> dict[str, Any]:
    """Run one complete 6-organ Octopus Brain self-tooling cycle."""
    from fractalpus.autophagy import score_organ_roi_from_ledger
    from fractalpus.cognitive_profiler import profile_repo_cognitive_state
    from fractalpus.evolution import evolve_repo_strategies
    from fractalpus.invention_synthesizer import synthesize_repo_inventions
    from fractalpus.library_compressor import compress_repo_trajectories
    from fractalpus.map_elites import update_archive_from_outcomes

    repo_path = Path(repo_root).resolve()
    exec_id = (execution_id or "").strip() or f"cycle-{uuid.uuid4().hex[:12]}"
    active_wave_id = _resolve_active_wave_id(repo_path, wave_id) or None
    loaded_outcomes = _load_outcomes(repo_path, outcomes)
    organs: dict[str, dict[str, Any]] = {}
    reported_totals = {"tokens_saved_est": 0, "ms_saved": 0.0}

    def run_organ(
        name: str,
        hook: Callable[..., dict[str, Any]],
        *,
        has_work: bool = True,
        credit_savings: bool = True,
        **kwargs: Any,
    ) -> dict[str, Any]:
        # The cycle owns all six receipts. Read ROI before recording its own invocation.
        t0 = time.perf_counter()
        try:
            result = hook(repo_path, execution_id=exec_id, emit_ledger=False, **kwargs)
        except Exception:
            record_organ_result(
                repo_path,
                capability_id=name,
                execution_id=exec_id,
                effective=False,
                detail={
                    "elapsed_ms": max(
                        0.01, round((time.perf_counter() - t0) * 1000.0, 3)
                    )
                },
                wave_id=active_wave_id,
            )
            raise
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
        result["source"] = f"{hook.__module__}.{hook.__name__}"
        result["effective"] = has_work and result["effective"] is True
        if credit_savings and result["effective"]:
            for key in reported_totals:
                reported_totals[key] += result[key]
        record_organ_result(
            repo_path,
            capability_id=name,
            execution_id=exec_id,
            effective=result["effective"],
            tokens_saved_est=result["tokens_saved_est"] if credit_savings else 0,
            ms_saved=result["ms_saved"] if credit_savings else 0.0,
            detail={"source": result["source"], "elapsed_ms": elapsed_ms},
            wave_id=active_wave_id,
        )
        organs[name] = result
        return result

    profile = run_organ("cognitive_profiler", profile_repo_cognitive_state)
    compression = run_organ(
        "library_compressor", compress_repo_trajectories, trajectories=trajectories
    )
    synthesis = run_organ(
        "invention_synthesizer",
        synthesize_repo_inventions,
        profile=profile,
        primitives=compression["primitives"],
        # Candidate estimates describe potential future work.
        credit_savings=False,
    )

    # 4. promote_gate
    all_candidates: list[dict[str, Any]] = list(synthesis["candidates"])
    if extra_candidates:
        for cand in extra_candidates:
            if isinstance(cand, Mapping):
                all_candidates.append(dict(cand))

    promoted: list[dict[str, Any]] = []
    pending_approval: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    toasts: list[str] = []

    for cand in all_candidates:
        receipt = shadow_verify_and_promote(
            cand, repo_path, execution_id=exec_id, emit_telemetry=False
        )
        status = receipt.get("status")
        cid = receipt.get("candidate_id", "unknown")
        if status == "promoted":
            promoted.append(receipt)
            toast = receipt.get("toast")
            if isinstance(toast, str) and toast:
                toasts.append(toast)
        elif status == "pending_approval":
            pending_approval.append(receipt)
            reasons = receipt.get("reasons", [])
            reason_count = len(reasons) if isinstance(reasons, list) else 0
            toasts.append(
                f"[Octopus Tier-B Pending] {cid} ({reason_count} safety trigger(s))"
            )
        else:
            rejected.append(receipt)
            toasts.append(f"[Octopus Rejected] {cid}")

    # MAP and evolution inspect the same receipts. Credit promoted outcomes once.
    run_organ(
        "map_elites",
        update_archive_from_outcomes,
        outcomes=loaded_outcomes,
        credit_savings=False,
    )
    run_organ(
        "evolution",
        evolve_repo_strategies,
        outcomes=loaded_outcomes,
        credit_archive=False,
    )
    # Re-reading historical totals or our own no-op invocations creates no savings.
    roi = run_organ(
        "autophagy",
        score_organ_roi_from_ledger,
        min_observation_waves=min_observation_waves,
        has_work=any(result["effective"] for result in organs.values()),
        credit_savings=False,
    )
    # The cycle report historically includes this run's raw estimates.
    # Leave the per-organ measurements and pruning decisions untouched.
    roi.update(reported_totals)

    ledger_summary = summarize_organ_ledger(repo_path)
    unrealized_potential: list[str] = []
    active_low_effect: list[str] = []
    active_effective: list[str] = []
    per_organ_utilization: dict[str, dict[str, Any]] = {}
    for cap_id, stats in sorted(ledger_summary.items()):
        util = classify_organ_utilization(
            invoked=int(stats.get("invoked", 0)),
            effective=int(stats.get("effective", 0)),
        )
        per_organ_utilization[cap_id] = {
            "utilization_state": util["status"],
            "recommended_action": util["recommended_action"],
            "compost_eligible": False,
            "diagnostic_checks": list(util["diagnostic_checks"]),
        }
        if util["status"] == STATUS_UNREALIZED_POTENTIAL:
            unrealized_potential.append(cap_id)
        elif util["status"] == STATUS_ACTIVE_LOW_EFFECT:
            active_low_effect.append(cap_id)
        elif util["status"] == STATUS_ACTIVE_EFFECTIVE:
            active_effective.append(cap_id)

    last_cycle_path = repo_path / _LAST_CYCLE_RELPATH
    report: dict[str, Any] = {
        "execution_id": exec_id,
        "timestamp_utc": _utc_now_iso(),
        "organs": organs,
        "promoted": promoted,
        "pending_approval": pending_approval,
        "rejected": rejected,
        "toasts": toasts,
        "ledger_summary": ledger_summary,
        "utilization_summary": {
            "unrealized_potential": unrealized_potential,
            "active_low_effect": active_low_effect,
            "active_effective": active_effective,
            "per_organ": per_organ_utilization,
        },
        "last_cycle_path": str(last_cycle_path),
    }
    _atomic_write_json(last_cycle_path, report)
    if emit_cycle_receipt:
        _emit_decision_effect_safe(
            "fractalpus.octopus_brain.cycle",
            consumer_id="session_start.self_tooling_consumer",
            activation_mechanism="session_start:self_tooling_cycle_completed",
            phase="session_start",
            before="cycle_idle",
            after=f"cycle_completed:{len(organs)}",
            receipt_id=exec_id,
            effective=True,
            repo_root=repo_path,
            execution_id=exec_id,
        )
    return report
