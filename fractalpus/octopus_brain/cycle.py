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

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import importlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any
import uuid

from .ledger import ORGAN_CAPABILITY_IDS, emit_organ_event, summarize_organ_ledger
from .promote_gate import shadow_verify_and_promote

__all__ = ["run_self_tooling_cycle"]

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


def _load_optional_hook(module_name: str, attr_name: str) -> Any | None:
    """Import *module_name* and return callable *attr_name*, or None."""
    try:
        mod = importlib.import_module(module_name)
    except Exception:
        return None
    hook = getattr(mod, attr_name, None)
    return hook if callable(hook) else None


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


def _load_trajectories(
    repo_path: Path, trajectories: Sequence[Mapping[str, Any]] | None
) -> list[dict[str, Any]]:
    if trajectories is not None:
        return [dict(item) for item in trajectories if isinstance(item, Mapping)]
    ops_dir = repo_path / ".ops"
    for name in ("trajectories.jsonl", "traces.jsonl"):
        loaded = _read_jsonl_safe(ops_dir / name)
        if loaded:
            return loaded
    return []


def _load_outcomes(
    repo_path: Path, outcomes: Sequence[Mapping[str, Any]] | None
) -> list[dict[str, Any]]:
    if outcomes is not None:
        return [dict(item) for item in outcomes if isinstance(item, Mapping)]
    return _read_jsonl_safe(repo_path / ".ops" / "outcomes.jsonl")


def _extract_step_labels(trajectory: Mapping[str, Any]) -> list[str]:
    """Normalize step/action labels from a trajectory mapping."""
    raw_steps = (
        trajectory.get("steps")
        or trajectory.get("actions")
        or trajectory.get("tool_calls")
        or trajectory.get("events")
        or []
    )
    labels: list[str] = []
    if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)):
        return labels
    for step in raw_steps:
        if isinstance(step, str):
            text = step.strip()
            if text:
                labels.append(text)
        elif isinstance(step, Mapping):
            label = (
                step.get("action")
                or step.get("tool")
                or step.get("name")
                or step.get("kind")
                or step.get("op")
                or step.get("step")
            )
            if isinstance(label, str) and label.strip():
                labels.append(label.strip())
    return labels


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Local fallbacks for each of the 6 organs
# ---------------------------------------------------------------------------


def _fallback_cognitive_profiler(trajectories: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    total_steps = 0
    failure_count = 0
    failure_modes: Counter[str] = Counter()
    latencies: list[float] = []
    total_tokens = 0

    for traj in trajectories:
        steps = _extract_step_labels(traj)
        total_steps += len(steps)

        status = str(traj.get("status", "")).strip().lower()
        error = traj.get("error") or traj.get("failure_mode")
        if status in {"error", "failed", "failure", "timeout"} or error:
            failure_count += 1
            mode = str(error or status or "unknown").strip() or "unknown"
            failure_modes[mode] += 1

        if "latency_ms" in traj:
            latencies.append(_to_float(traj.get("latency_ms")))
        elif "duration_ms" in traj:
            latencies.append(_to_float(traj.get("duration_ms")))

        total_tokens += _to_int(traj.get("tokens", traj.get("total_tokens", 0)))

    count = len(trajectories)
    avg_latency_ms = round(sum(latencies) / len(latencies), 3) if latencies else 0.0
    failure_rate = round(failure_count / count, 4) if count else 0.0
    return {
        "source": "fallback",
        "trajectory_count": count,
        "total_steps": total_steps,
        "failure_count": failure_count,
        "failure_rate": failure_rate,
        "failure_modes": dict(failure_modes.most_common()),
        "avg_latency_ms": avg_latency_ms,
        "total_tokens": total_tokens,
    }


def _fallback_library_compressor(trajectories: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    ngram_counts: Counter[tuple[str, ...]] = Counter()
    single_counts: Counter[str] = Counter()
    total_steps = 0

    for traj in trajectories:
        labels = _extract_step_labels(traj)
        total_steps += len(labels)
        single_counts.update(labels)
        for width in (2, 3):
            if len(labels) >= width:
                for idx in range(len(labels) - width + 1):
                    ngram_counts[tuple(labels[idx : idx + width])] += 1

    motifs: list[dict[str, Any]] = [
        {"pattern": list(pattern), "count": count}
        for pattern, count in ngram_counts.most_common()
        if count >= 2
    ]
    if not motifs and single_counts:
        motifs = [
            {"pattern": [label], "count": count}
            for label, count in single_counts.most_common(5)
        ]

    unique_steps = len(single_counts)
    compression_ratio = (
        round(unique_steps / total_steps, 4) if total_steps > 0 else 1.0
    )
    return {
        "source": "fallback",
        "trajectory_count": len(trajectories),
        "total_steps": total_steps,
        "unique_steps": unique_steps,
        "compression_ratio": compression_ratio,
        "motifs": motifs,
    }


def _fallback_invention_synthesizer(
    trajectories: Sequence[Mapping[str, Any]],
    compressor_result: Mapping[str, Any],
) -> dict[str, Any]:
    motifs = compressor_result.get("motifs", [])
    motif_text_parts: list[str] = []
    if isinstance(motifs, Sequence) and not isinstance(motifs, (str, bytes)):
        for item in motifs:
            if isinstance(item, Mapping):
                pattern = item.get("pattern", [])
                if isinstance(pattern, Sequence) and not isinstance(pattern, (str, bytes)):
                    motif_text_parts.extend(str(p).lower() for p in pattern)
    motif_blob = " ".join(motif_text_parts)

    candidates: list[dict[str, Any]] = []
    if trajectories or motifs:
        candidates.append(
            {
                "candidate_id": "auto-dedupe-lines",
                "name": "auto-dedupe-lines",
                "kind": "tool",
                "transform": "dedupe_lines",
                "description": "Deterministic line deduplication helper synthesized from trajectory motifs.",
                "touches_network": False,
                "destructive": False,
                "requires_auth": False,
                "sample_input": "beta\nalpha\nbeta\ngamma\n",
            }
        )
    if (
        "sort" in motif_blob
        or "order" in motif_blob
        or len(trajectories) >= 2
    ):
        candidates.append(
            {
                "candidate_id": "auto-sort-lines",
                "name": "auto-sort-lines",
                "kind": "tool",
                "transform": "sort_lines",
                "description": "Deterministic line sorting helper synthesized from recurring patterns.",
                "touches_network": False,
                "destructive": False,
                "requires_auth": False,
                "sample_input": "cherry\napple\nbanana\n",
            }
        )

    return {
        "source": "fallback",
        "candidate_count": len(candidates),
        "candidates": candidates,
    }


def _extract_candidates_from_synth(result: Any) -> list[dict[str, Any]]:
    if isinstance(result, Mapping):
        raw = result.get("candidates") or result.get("inventions") or []
    elif isinstance(result, Sequence) and not isinstance(result, (str, bytes)):
        raw = result
    else:
        return []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _fallback_map_elites(outcomes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    archive: dict[str, dict[str, Any]] = {}
    for outcome in outcomes:
        domain = str(outcome.get("domain") or outcome.get("category") or "general").strip()
        complexity = str(outcome.get("complexity") or outcome.get("tier") or "default").strip()
        cell_key = str(outcome.get("cell") or f"{domain}:{complexity}").strip()
        fitness = _to_float(outcome.get("fitness", outcome.get("score", 0.0)))
        existing = archive.get(cell_key)
        if existing is None or fitness >= existing["fitness"]:
            archive[cell_key] = {
                "cell": cell_key,
                "fitness": fitness,
                "strategy": str(outcome.get("strategy", "default")),
                "id": str(outcome.get("id", "")),
            }

    best_fitness = max((entry["fitness"] for entry in archive.values()), default=0.0)
    return {
        "source": "fallback",
        "outcome_count": len(outcomes),
        "cells_filled": len(archive),
        "best_fitness": round(best_fitness, 4),
        "archive": archive,
    }


def _fallback_evolution(outcomes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    by_strategy: dict[str, list[float]] = {}
    all_scores: list[float] = []

    for outcome in outcomes:
        score = _to_float(outcome.get("fitness", outcome.get("score", 0.0)))
        strategy = str(outcome.get("strategy") or "default").strip() or "default"
        by_strategy.setdefault(strategy, []).append(score)
        all_scores.append(score)

    ranked = sorted(
        (
            {
                "strategy": strat,
                "count": len(scores),
                "mean_fitness": round(sum(scores) / len(scores), 4),
                "max_fitness": round(max(scores), 4),
            }
            for strat, scores in by_strategy.items()
        ),
        key=lambda item: (item["mean_fitness"], item["max_fitness"], item["count"]),
        reverse=True,
    )
    mean_fitness = round(sum(all_scores) / len(all_scores), 4) if all_scores else 0.0
    return {
        "source": "fallback",
        "outcome_count": len(outcomes),
        "mean_fitness": mean_fitness,
        "recommended_strategies": ranked,
    }


def _fallback_autophagy(
    ledger_snapshot: Mapping[str, Mapping[str, Any]],
    *,
    min_observation_waves: int,
) -> dict[str, Any]:
    min_waves = max(0, int(min_observation_waves))
    organ_ids: list[str] = list(ORGAN_CAPABILITY_IDS)
    for key in sorted(ledger_snapshot.keys()):
        if key not in organ_ids:
            organ_ids.append(key)

    scores: dict[str, dict[str, Any]] = {}
    prune_candidates: list[str] = []
    insufficient_data_organs: list[str] = []

    for organ_id in organ_ids:
        stats = ledger_snapshot.get(organ_id, {})
        waves = _to_int(stats.get("observation_waves", 0))
        invoked = _to_int(stats.get("invoked", 0))
        effective = _to_int(stats.get("effective", 0))
        tokens_saved = _to_int(stats.get("tokens_saved_est", 0))
        ms_saved = _to_float(stats.get("ms_saved", 0.0))

        if waves < min_waves:
            insufficient_data_organs.append(organ_id)
            scores[organ_id] = {
                "status": "insufficient_data",
                "protected": True,
                "prune_candidate": False,
                "observation_waves": waves,
                "min_observation_waves": min_waves,
                "invoked": invoked,
                "effective": effective,
                "tokens_saved_est": tokens_saved,
                "ms_saved": ms_saved,
                "roi_score": None,
            }
            continue

        effective_rate = effective / max(invoked, 1)
        roi_score = round(effective_rate + (tokens_saved / 1000.0) + (ms_saved / 1000.0), 4)
        should_prune = (
            invoked >= max(min_waves, 1)
            and effective == 0
            and tokens_saved <= 0
            and ms_saved <= 0.0
        )
        if should_prune:
            prune_candidates.append(organ_id)
        scores[organ_id] = {
            "status": "prune_candidate" if should_prune else "healthy",
            "protected": False,
            "prune_candidate": should_prune,
            "observation_waves": waves,
            "min_observation_waves": min_waves,
            "invoked": invoked,
            "effective": effective,
            "tokens_saved_est": tokens_saved,
            "ms_saved": ms_saved,
            "roi_score": roi_score,
        }

    return {
        "source": "fallback",
        "min_observation_waves": min_waves,
        "organs": scores,
        "insufficient_data": insufficient_data_organs,
        "prune_candidates": prune_candidates,
    }


def _invoke_with_fallback(
    module_name: str,
    attr_name: str,
    repo_path: Path,
    fallback_fn: Any,
    extra_kwargs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    hook = _load_optional_hook(module_name, attr_name)
    if hook is not None:
        try:
            raw = hook(repo_path, **(dict(extra_kwargs) if extra_kwargs else {}))
            if isinstance(raw, Mapping):
                result = dict(raw)
                result.setdefault("source", f"{module_name}.{attr_name}")
                return result
            return {"source": f"{module_name}.{attr_name}", "result": raw}
        except TypeError:
            try:
                raw = hook(repo_path)
                if isinstance(raw, Mapping):
                    result = dict(raw)
                    result.setdefault("source", f"{module_name}.{attr_name}")
                    return result
                return {"source": f"{module_name}.{attr_name}", "result": raw}
            except Exception as exc:
                fallback = fallback_fn()
                fallback["hook_error"] = str(exc)
                return fallback
        except Exception as exc:
            fallback = fallback_fn()
            fallback["hook_error"] = str(exc)
            return fallback
    return fallback_fn()


# ---------------------------------------------------------------------------
# Public orchestrator
# ---------------------------------------------------------------------------


def run_self_tooling_cycle(
    repo_root: Path | str,
    *,
    trajectories: Sequence[Mapping[str, Any]] | None = None,
    outcomes: Sequence[Mapping[str, Any]] | None = None,
    extra_candidates: Sequence[Mapping[str, Any]] | None = None,
    min_observation_waves: int = 1,
    execution_id: str | None = None,
) -> dict[str, Any]:
    """Run one complete 6-organ Octopus Brain self-tooling cycle."""
    repo_path = Path(repo_root).resolve()
    exec_id = execution_id or f"cycle-{uuid.uuid4().hex[:12]}"

    loaded_trajectories = _load_trajectories(repo_path, trajectories)
    loaded_outcomes = _load_outcomes(repo_path, outcomes)
    organs: dict[str, dict[str, Any]] = {}

    # 1. cognitive_profiler
    ev1 = emit_organ_event(
        repo_path,
        capability_id="cognitive_profiler",
        state="invoked",
        execution_id=exec_id,
        detail={"trajectory_count": len(loaded_trajectories)},
    )
    profiler_res = _invoke_with_fallback(
        "fractalpus.cognitive_profiler",
        "profile_repo_cognitive_state",
        repo_path,
        lambda: _fallback_cognitive_profiler(loaded_trajectories),
    )
    organs["cognitive_profiler"] = profiler_res
    emit_organ_event(
        repo_path,
        capability_id="cognitive_profiler",
        state="effective",
        execution_id=exec_id,
        parent_event_id=ev1["event_id"],
        detail={
            "source": profiler_res.get("source", "unknown"),
            "trajectory_count": profiler_res.get("trajectory_count", len(loaded_trajectories)),
        },
    )

    # 2. library_compressor
    ev2 = emit_organ_event(
        repo_path,
        capability_id="library_compressor",
        state="invoked",
        execution_id=exec_id,
        detail={"trajectory_count": len(loaded_trajectories)},
    )
    compressor_res = _invoke_with_fallback(
        "fractalpus.library_compressor",
        "compress_repo_trajectories",
        repo_path,
        lambda: _fallback_library_compressor(loaded_trajectories),
    )
    organs["library_compressor"] = compressor_res
    emit_organ_event(
        repo_path,
        capability_id="library_compressor",
        state="effective",
        execution_id=exec_id,
        parent_event_id=ev2["event_id"],
        detail={
            "source": compressor_res.get("source", "unknown"),
            "motif_count": len(compressor_res.get("motifs", []))
            if isinstance(compressor_res.get("motifs"), list)
            else 0,
        },
    )

    # 3. invention_synthesizer
    ev3 = emit_organ_event(
        repo_path,
        capability_id="invention_synthesizer",
        state="invoked",
        execution_id=exec_id,
    )
    synth_res = _invoke_with_fallback(
        "fractalpus.invention_synthesizer",
        "synthesize_repo_inventions",
        repo_path,
        lambda: _fallback_invention_synthesizer(loaded_trajectories, compressor_res),
    )
    synth_candidates = _extract_candidates_from_synth(synth_res)
    organs["invention_synthesizer"] = synth_res
    emit_organ_event(
        repo_path,
        capability_id="invention_synthesizer",
        state="effective",
        execution_id=exec_id,
        parent_event_id=ev3["event_id"],
        detail={
            "source": synth_res.get("source", "unknown"),
            "candidate_count": len(synth_candidates),
        },
    )

    # 4. promote_gate
    all_candidates: list[dict[str, Any]] = list(synth_candidates)
    if extra_candidates:
        for cand in extra_candidates:
            if isinstance(cand, Mapping):
                all_candidates.append(dict(cand))

    promoted: list[dict[str, Any]] = []
    pending_approval: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    toasts: list[str] = []

    for cand in all_candidates:
        receipt = shadow_verify_and_promote(cand, repo_path, execution_id=exec_id)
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

    # 5a. map_elites
    ev4 = emit_organ_event(
        repo_path,
        capability_id="map_elites",
        state="invoked",
        execution_id=exec_id,
        detail={"outcome_count": len(loaded_outcomes)},
    )
    map_elites_res = _invoke_with_fallback(
        "fractalpus.map_elites",
        "update_archive_from_outcomes",
        repo_path,
        lambda: _fallback_map_elites(loaded_outcomes),
    )
    organs["map_elites"] = map_elites_res
    emit_organ_event(
        repo_path,
        capability_id="map_elites",
        state="effective",
        execution_id=exec_id,
        parent_event_id=ev4["event_id"],
        detail={
            "source": map_elites_res.get("source", "unknown"),
            "cells_filled": map_elites_res.get("cells_filled", 0),
        },
    )

    # 5b. evolution
    ev5 = emit_organ_event(
        repo_path,
        capability_id="evolution",
        state="invoked",
        execution_id=exec_id,
        detail={"outcome_count": len(loaded_outcomes)},
    )
    evolution_res = _invoke_with_fallback(
        "fractalpus.evolution",
        "evolve_repo_strategies",
        repo_path,
        lambda: _fallback_evolution(loaded_outcomes),
    )
    organs["evolution"] = evolution_res
    emit_organ_event(
        repo_path,
        capability_id="evolution",
        state="effective",
        execution_id=exec_id,
        parent_event_id=ev5["event_id"],
        detail={
            "source": evolution_res.get("source", "unknown"),
            "outcome_count": len(loaded_outcomes),
        },
    )

    # 6. autophagy
    ev6 = emit_organ_event(
        repo_path,
        capability_id="autophagy",
        state="invoked",
        execution_id=exec_id,
        detail={"min_observation_waves": int(min_observation_waves)},
    )
    ledger_snapshot = summarize_organ_ledger(repo_path)
    autophagy_res = _invoke_with_fallback(
        "fractalpus.autophagy",
        "score_organ_roi_from_ledger",
        repo_path,
        lambda: _fallback_autophagy(
            ledger_snapshot, min_observation_waves=min_observation_waves
        ),
        extra_kwargs={"min_observation_waves": min_observation_waves},
    )
    organs["autophagy"] = autophagy_res
    emit_organ_event(
        repo_path,
        capability_id="autophagy",
        state="effective",
        execution_id=exec_id,
        parent_event_id=ev6["event_id"],
        detail={
            "source": autophagy_res.get("source", "unknown"),
            "min_observation_waves": int(min_observation_waves),
        },
    )

    ledger_summary = summarize_organ_ledger(repo_path)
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
        "last_cycle_path": str(last_cycle_path),
    }
    _atomic_write_json(last_cycle_path, report)
    return report
