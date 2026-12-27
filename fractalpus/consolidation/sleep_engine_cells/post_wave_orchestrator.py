"""Post-wave scorecard, octopus cycle wrapper, and orchestrator."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
import inspect
import json
import os
import subprocess
import tempfile
import threading
import time
import uuid

from fractalpus.eval.consequential_perturbation import canonical_semantic_state_digest
from fractalpus.eval.consequential_perturbation import score_intervention_outcome
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from ._common import (
    _facade,
    SCHEMA_VERSION,
    _atomic_write_json,
    _sha256_canonical,
    _slugify,
    _utc_now_iso,
)
from .post_wave_stage1 import (
    _append_jsonl_line,
    _stage1_trajectory_distillation,
)
from .post_wave_stage2_3 import (
    _stage2_routing_calibration,
    _stage3_worktree_and_blood_prune,
)
from .post_wave_stage4_autophagy import (
    _stage4_evolution_firewall,
    compute_wave_tagged_autophagy_candidates,
)

def _emit_post_wave_scorecard(
    repo_path: Path,
    ops_path: Path,
    *,
    wave_id: str,
    persist: bool,
) -> dict[str, Any]:
    """Emit ``.ops/rsi/wave_scorecard.jsonl`` when ``wave_scorecard.py`` is available (fail-open)."""
    try:
        from fractalpus.rsi import wave_scorecard as ws_mod
    except ImportError:
        return {"status": "unavailable", "written": False}
    try:
        if persist:
            scorecard, hist_path, latest_path = ws_mod.record_wave_scorecard(
                repo_path, wave_id=wave_id, ops_dir=ops_path, emit_ledger=False
            )
            return {
                "status": "ok",
                "written": True,
                "history_path": str(hist_path),
                "latest_path": str(latest_path),
                "scorecard": scorecard,
            }
        scorecard = ws_mod.compute_wave_scorecard(repo_path, wave_id=wave_id, ops_dir=ops_path)
        return {"status": "ok", "written": False, "scorecard": scorecard}
    except Exception as exc:
        return {"status": "error", "written": False, "error": f"{type(exc).__name__}: {exc}"}


def _stamp_octopus_cycle_ledger_elapsed_ms(
    repo_path: Path,
    *,
    execution_id: str,
    elapsed_ms: float,
    wave_id: str | None = None,
) -> None:
    """Backfill positive wall-clock ``elapsed_ms`` on rows emitted by *execution_id*.

    ``octopus_brain.ledger.record_organ_result`` omits ``detail.elapsed_ms``; stamping
    the measured cycle wall-clock duration on rows belonging to this exact ``execution_id``
    keeps ``.ops/capability_ledger.jsonl`` compliant with post-wave ``close-wave``
    invariants without mutating unrelated historical rows.
    """
    ledger_path = repo_path / ".ops" / "capability_ledger.jsonl"
    if not ledger_path.is_file():
        return
    try:
        raw_lines = ledger_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    changed = False
    updated_lines: list[str] = []
    safe_elapsed = max(0.001, round(float(elapsed_ms), 3))
    clean_wave = str(wave_id or "").strip()
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            updated_lines.append(line)
            continue
        try:
            row = json.loads(stripped)
        except json.JSONDecodeError:
            updated_lines.append(line)
            continue
        if isinstance(row, dict) and row.get("execution_id") == execution_id:
            detail = row.get("detail")
            if not isinstance(detail, dict):
                detail = {}
                row["detail"] = detail
            raw_el = detail.get("elapsed_ms")
            needs_el = True
            if isinstance(raw_el, (int, float)) and not isinstance(raw_el, bool) and float(raw_el) > 0.0:
                needs_el = False
            if needs_el:
                detail["elapsed_ms"] = safe_elapsed
                changed = True
            if clean_wave and not str(row.get("wave_id") or "").strip():
                row["wave_id"] = clean_wave
                if not str(detail.get("wave_id") or "").strip():
                    detail["wave_id"] = clean_wave
                changed = True
            updated_lines.append(json.dumps(row, sort_keys=True))
        else:
            updated_lines.append(line)
    if not changed:
        return
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=ledger_path.parent,
            prefix=f".{ledger_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_name = fh.name
            fh.write("\n".join(updated_lines) + "\n")
            fh.flush()
            _facade("os", os).fsync(fh.fileno())
        _facade("os", os).replace(tmp_name, ledger_path)
    except OSError:
        if tmp_name is not None:
            try:
                _facade("os", os).unlink(tmp_name)
            except OSError:
                pass


def _run_bounded_octopus_cycle(
    repo_path: Path,
    *,
    timeout_s: float,
    wave_id: str | None = None,
) -> dict[str, Any]:
    """Run ``octopus_brain.cycle.run_self_tooling_cycle()`` bounded & fail-open."""
    try:
        from fractalpus.octopus_brain.cycle import run_self_tooling_cycle
    except ImportError:
        return {"status": "unavailable", "ran": False}

    box: dict[str, Any] = {}
    done = threading.Event()
    exec_id = f"sleep-{uuid.uuid4().hex[:12]}"
    call_kwargs: dict[str, Any] = {"min_observation_waves": 2}
    try:
        params = inspect.signature(run_self_tooling_cycle).parameters
        if "execution_id" in params:
            call_kwargs["execution_id"] = exec_id
        if wave_id and "wave_id" in params:
            call_kwargs["wave_id"] = str(wave_id)
    except (TypeError, ValueError):
        pass
    t0 = _facade("time", time).perf_counter()

    def _target() -> None:
        try:
            box["report"] = run_self_tooling_cycle(repo_path, **call_kwargs)
        except Exception as exc:
            box["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            done.set()

    worker = threading.Thread(target=_target, name="sleep-octopus-cycle", daemon=True)
    worker.start()
    finished = done.wait(timeout=max(0.1, float(timeout_s)))
    elapsed_ms = max(0.001, round((_facade("time", time).perf_counter() - t0) * 1000.0, 2))
    if finished:
        _facade("_stamp_octopus_cycle_ledger_elapsed_ms", _stamp_octopus_cycle_ledger_elapsed_ms)(
            repo_path,
            execution_id=exec_id,
            elapsed_ms=elapsed_ms,
            wave_id=wave_id,
        )
    if not finished:
        return {
            "status": "timeout",
            "ran": True,
            "elapsed_ms": elapsed_ms,
            "timeout_s": round(float(timeout_s), 2),
        }
    if "error" in box:
        return {"status": "error", "ran": True, "elapsed_ms": elapsed_ms, "error": box["error"]}
    report = box.get("report")
    return {
        "status": "ok",
        "ran": True,
        "elapsed_ms": elapsed_ms,
        "execution_id": report.get("execution_id") if isinstance(report, Mapping) else exec_id,
        "promoted_count": len(report.get("promoted") or []) if isinstance(report, Mapping) else 0,
    }


def run_post_wave_consolidation(
    repo_root: Path | str,
    *,
    ops_dir: Path | str | None = None,
    wave_id: str = "wave",
    budget_seconds: float = 55.0,
    dry_run: bool = False,
    blood_bin: Path | str | None = None,
    min_motif_occurrences: int = 2,
    evalue_min_promote: float = 20.0,
    candidates: Sequence[Mapping[str, Any]] | None = None,
    enable_octopus_cycle: bool = True,
) -> dict[str, Any]:
    """Run the 4-stage post-wave sleep consolidation pipeline under a strict <60s budget."""
    repo_path = Path(repo_root)
    ops_path = Path(ops_dir) if ops_dir is not None else (repo_path / ".ops")
    effective_budget = max(0.05, min(59.0, float(budget_seconds)))
    t0 = _facade("time", time).perf_counter()
    deadline = _facade("time", time).monotonic() + effective_budget
    budget_exhausted = False

    # Validate before creating any output. Otherwise a write to the default
    # ops path can create a missing repo and Git may discover its parent.
    repo_error = None
    remaining = deadline - _facade("time", time).monotonic()
    if remaining > 0:
        try:
            root = _facade("subprocess", subprocess).run(
                ["git", "-C", str(repo_path), "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=min(10.0, remaining),
                check=False,
                **_facade("windows_silent_subprocess_kwargs", windows_silent_subprocess_kwargs)(),
            )
            if root.returncode:
                repo_error = f"git rev-parse failed: {root.stderr.strip()}"
            elif Path(root.stdout.rstrip("\r\n")).resolve() != repo_path.resolve():
                repo_error = f"Not a Git worktree root: {repo_path}"
        except (OSError, _facade("subprocess", subprocess).SubprocessError) as exc:
            repo_error = f"git rev-parse failed: {exc}"

    def _run_stage(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        nonlocal budget_exhausted
        if repo_error:
            return {"status": "error", "skipped": True, "error": repo_error, "elapsed_ms": 0.0}
        if (deadline - _facade("time", time).monotonic()) <= 0.0:
            budget_exhausted = True
            return {"status": "budget_exhausted", "skipped": True, "elapsed_ms": 0.0}
        st_t0 = _facade("time", time).perf_counter()
        try:
            return fn()
        except Exception as exc:
            return {
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "elapsed_ms": max(0.001, round((_facade("time", time).perf_counter() - st_t0) * 1000.0, 3)),
            }

    stage1 = _run_stage(
        lambda: _facade("_stage1_trajectory_distillation", _stage1_trajectory_distillation)(
            ops_path,
            dry_run=dry_run,
            min_motif_occurrences=min_motif_occurrences,
        )
    )
    stage2 = _run_stage(
        lambda: _facade("_stage2_routing_calibration", _stage2_routing_calibration)(
            ops_path,
            wave_id=wave_id,
            dry_run=dry_run,
        )
    )
    stage3 = _run_stage(
        lambda: _facade("_stage3_worktree_and_blood_prune", _stage3_worktree_and_blood_prune)(
            repo_path,
            ops_path=ops_path,
            wave_id=wave_id,
            dry_run=dry_run,
            blood_bin=blood_bin,
            deadline=deadline,
        )
    )
    stage4 = _run_stage(
        lambda: _facade("_stage4_evolution_firewall", _stage4_evolution_firewall)(
            ops_path,
            dry_run=dry_run,
            evalue_min_promote=evalue_min_promote,
            candidates=candidates,
        )
    )

    wall_clock_ms = max(0.001, round((_facade("time", time).perf_counter() - t0) * 1000.0, 3))
    stages = {
        "trajectory_distillation": stage1,
        "routing_calibration": stage2,
        "worktree_and_blood_prune": stage3,
        "evolution_firewall": stage4,
    }

    budget_exhausted = budget_exhausted or _facade("time", time).monotonic() >= deadline
    all_stages_ok = not budget_exhausted and all(s.get("status") == "ok" for s in stages.values())
    if repo_error:
        top_status = "error"
    elif budget_exhausted:
        top_status = "budget_exhausted"
    else:
        top_status = "ok" if all_stages_ok else "partial_error"

    persist = not dry_run and not repo_error and remaining > 0
    if persist:
        from fractalpus.smartscripts.recorder import emit_capability_ledger_event

        ledger_path = ops_path / "capability_ledger.jsonl"
        history_path = ops_path / "consolidation" / "organ_effectiveness_history.jsonl"
        ts_utc = _facade("_utc_now_iso", _utc_now_iso)()

        # Count the actual output of each stage. Runtime measures cost, and
        # scanning inputs or writing an empty posterior is not a benefit.
        outcomes = {
            "trajectory_distillation": {"skills_activated": stage1.get("activated_count", 0)},
            "routing_calibration": {
                "samples_ingested": stage2.get("samples_ingested", 0) if stage2.get("written") else 0,
            },
            "worktree_and_blood_prune": {"worktrees_pruned": len(stage3.get("pruned_worktrees", []))},
            "evolution_firewall": {"candidates_evaluated": stage4.get("evaluated_count", 0)},
        }
        outcomes["sleep_engine"] = {
            key: count for result in outcomes.values() for key, count in result.items() if count > 0
        }
        engine = {"status": top_status, "elapsed_ms": wall_clock_ms}
        for organ_id, stage in {"sleep_engine": engine, **stages}.items():
            if stage.get("skipped"):
                continue
            detail = {
                "wave_id": str(wave_id),
                "elapsed_ms": stage["elapsed_ms"],
                "status": stage["status"],
            }
            emit_capability_ledger_event(
                ledger_path,
                capability_id=organ_id,
                state="invoked",
                kind="organ",
                detail=detail,
            )
            effective = all_stages_ok and any(n > 0 for n in outcomes[organ_id].values())
            benefit = outcomes[organ_id] if effective else {}
            if effective:
                emit_capability_ledger_event(
                    ledger_path,
                    capability_id=organ_id,
                    state="effective",
                    kind="organ",
                    detail={**detail, "measured_benefit": benefit},
                )
            _facade("_append_jsonl_line", _append_jsonl_line)(
                history_path,
                {
                    "schema_version": _facade("SCHEMA_VERSION", SCHEMA_VERSION),
                    "wave_id": str(wave_id),
                    "timestamp_utc": ts_utc,
                    "organ_id": organ_id,
                    "invoked": 1,
                    "effective": 1 if effective else 0,
                    "measured_benefit": benefit,
                    "verdict": "EFFECTIVE" if effective else "INEFFECTIVE_SHELFWARE",
                },
            )

    wave_scorecard_receipt: dict[str, Any] = {"status": "skipped", "written": False}
    octopus_cycle_receipt: dict[str, Any] = {"status": "skipped", "ran": False}
    if not repo_error and (deadline - _facade("time", time).monotonic()) > 0.0:
        wave_scorecard_receipt = _facade("_emit_post_wave_scorecard", _emit_post_wave_scorecard)(
            repo_path, ops_path, wave_id=str(wave_id), persist=persist
        )
        rem_octo = deadline - _facade("time", time).monotonic()
        if persist and enable_octopus_cycle and rem_octo > 0.5:
            if ops_path.resolve() == (repo_path / ".ops").resolve():
                octopus_cycle_receipt = _facade("_run_bounded_octopus_cycle", _run_bounded_octopus_cycle)(
                    repo_path, timeout_s=min(10.0, rem_octo), wave_id=str(wave_id)
                )
            else:
                octopus_cycle_receipt = {
                    "status": "skipped_custom_ops_dir",
                    "ran": False,
                }
        elif dry_run:
            octopus_cycle_receipt = {"status": "skipped_dry_run", "ran": False}

    if repo_error:
        wave_autophagy: dict[str, Any] = {
            "quarantined": True,
            "quarantine_reason": "repo_error",
            "candidates": [],
            "compost_ids": [],
        }
    else:
        try:
            wave_autophagy = _facade("compute_wave_tagged_autophagy_candidates", compute_wave_tagged_autophagy_candidates)(ops_path, min_waves=2)
        except Exception as exc:  # noqa: BLE001
            wave_autophagy = {
                "quarantined": True,
                "quarantine_reason": f"wave_autophagy_error:{type(exc).__name__}:{exc}",
                "candidates": [],
                "compost_ids": [],
            }

    post_wave_semantic_digest = _facade("canonical_semantic_state_digest", canonical_semantic_state_digest)(
        {
            "wave_id": str(wave_id),
            "status": top_status,
            "all_stages_ok": all_stages_ok,
            "skills_activated": stage1.get("activated_count", 0),
            "samples_ingested": stage2.get("samples_ingested", 0),
            "candidates_evaluated": stage4.get("evaluated_count", 0),
        }
    )
    post_wave_intervention_credit = _facade("score_intervention_outcome", score_intervention_outcome)(
        predicted_risk=0.8 if (not dry_run and stage4.get("evaluated_count", 0) > 0) else 0.1,
        intervention_taken=bool(not dry_run and stage4.get("evaluated_count", 0) > 0),
        final_outcome="ok" if all_stages_ok else "failed",
    )
    post_wave_scoreboard = (
        f"LEGIBLE_NET_POST_WAVE | wave={wave_id} | digest={post_wave_semantic_digest[:12]} | "
        f"status={top_status} | ss31={post_wave_intervention_credit['credit_class']}"
    )

    receipt: dict[str, Any] = {
        "schema_version": _facade("SCHEMA_VERSION", SCHEMA_VERSION),
        "status": top_status,
        "wave_id": str(wave_id),
        "evaluated_utc": _facade("_utc_now_iso", _utc_now_iso)(),
        "dry_run": bool(dry_run),
        "budget_seconds": effective_budget,
        "budget_exhausted": bool(budget_exhausted),
        "wall_clock_ms": wall_clock_ms,
        "repo_root": str(repo_path),
        "ops_dir": str(ops_path),
        "stages": stages,
        "all_stages_ok": all_stages_ok,
        "wave_scorecard": wave_scorecard_receipt,
        "octopus_brain_cycle": octopus_cycle_receipt,
        "wave_autophagy": wave_autophagy,
        "semantic_state_digest": post_wave_semantic_digest,
        "intervention_credit": post_wave_intervention_credit,
        "legible_scoreboard_line": post_wave_scoreboard,
    }
    if repo_error:
        receipt["error"] = repo_error
    receipt["receipt_sha256"] = _facade("_sha256_canonical", _sha256_canonical)(receipt)

    if persist:
        safe_wave = _facade("_slugify", _slugify)(str(wave_id), max_len=48)
        receipt_path = ops_path / "consolidation" / f"post_wave_{safe_wave}_receipt.json"
        _facade("_atomic_write_json", _atomic_write_json)(receipt_path, receipt)
        _facade("_append_jsonl_line", _append_jsonl_line)(
            ops_path / "consolidation" / "post_wave_receipts.jsonl",
            {
                "schema_version": _facade("SCHEMA_VERSION", SCHEMA_VERSION),
                "wave_id": str(wave_id),
                "evaluated_utc": receipt["evaluated_utc"],
                "wall_clock_ms": wall_clock_ms,
                "budget_exhausted": bool(budget_exhausted),
                "all_stages_ok": receipt["all_stages_ok"],
                "receipt_sha256": receipt["receipt_sha256"],
                "receipt_path": str(receipt_path),
            },
        )

    return receipt
