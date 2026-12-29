"""Arena baseline evaluator, Pareto bandit fallback, and evolution/autophagy steps."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from pathlib import Path
from typing import Any
import dataclasses
import tempfile

from fractalpus.consolidation.overlay_evolver import EXIT_REGRESSION
from fractalpus.consolidation.overlay_evolver import compare_release_receipts

ReleaseRunReceipt = dict[str, Any]
from fractalpus.consolidation.overlay_evolver import OverlayProposal
from fractalpus.economics.pareto_bandit import ArmSpec
from fractalpus.economics.pareto_bandit import ParetoBandit
from fractalpus.economics.pareto_bandit import TradeoffVector
EvolutionDaemonConfig = dict[str, Any]


def run_evolution_daemon(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("fractalpus.evolution.gepa_dgm_daemon was retired in v5.5.0 (see archive/frontier-2026-12-28).")

from ._common import (
    _facade,
    _iter_jsonl_safe,
    _read_json_safe,
    _slugify,
)
from .post_wave_stage4_autophagy import compute_wave_tagged_autophagy_candidates

def _is_valid_arena_receipt(parsed: Any) -> bool:
    return (
        isinstance(parsed, dict)
        and "domains" in parsed
        and "aggregate_pass_rate" in parsed
    )


def _load_latest_arena_baseline(ops_path: Path) -> ReleaseRunReceipt | dict[str, Any] | None:
    arena_dir = ops_path / "arena"
    if not arena_dir.is_dir():
        return None
    for path in sorted(arena_dir.glob("*.json"), reverse=True):
        parsed = _facade("_read_json_safe", _read_json_safe)(path)
        if _facade("_is_valid_arena_receipt", _is_valid_arena_receipt)(parsed):
            return parsed
    return None


def _load_candidate_arena_receipt(
    ops_path: Path,
    proposal: OverlayProposal,
) -> dict[str, Any] | None:
    """Locate a real candidate arena receipt matching this exact proposal."""
    candidates_dir = ops_path / "arena" / "candidates"
    if not candidates_dir.is_dir():
        return None
    expected_id = str(getattr(proposal, "overlay_id", "") or "").strip()
    expected_sha = str(getattr(proposal, "instructions_sha256", "") or "").strip().lower()
    if not expected_id or not expected_sha:
        return None

    preferred = candidates_dir / f"{expected_id}_{expected_sha[:12]}.json"
    if preferred.is_file():
        parsed = _facade("_read_json_safe", _read_json_safe)(preferred)
        if _facade("_is_valid_arena_receipt", _is_valid_arena_receipt)(parsed):
            rec_id = parsed.get("overlay_id")
            rec_sha = parsed.get("instructions_sha256")
            if (rec_id is None or str(rec_id).strip() == expected_id) and (
                rec_sha is None or str(rec_sha).strip().lower() == expected_sha
            ):
                return parsed

    for path in sorted(candidates_dir.glob("*.json"), reverse=True):
        if path == preferred:
            continue
        parsed = _facade("_read_json_safe", _read_json_safe)(path)
        if not _facade("_is_valid_arena_receipt", _is_valid_arena_receipt)(parsed):
            continue
        rec_id = str(parsed.get("overlay_id") or "").strip()
        rec_sha = str(parsed.get("instructions_sha256") or "").strip().lower()
        if rec_id == expected_id and rec_sha == expected_sha:
            return parsed

    return None


def _build_arena_evaluator(
    arena_mode: str,
    *,
    ops_path: Path,
) -> Callable[[OverlayProposal], Mapping[str, Any]] | None:
    if arena_mode == "skip":

        def _skip_eval(_proposal: OverlayProposal) -> Mapping[str, Any]:
            return {
                "baseline_pass_rate": 0.0,
                "candidate_pass_rate": 0.0,
                "regressed": False,
                "exit_code": 0,
                "evidence_class": "arena_skipped",
            }

        return _skip_eval

    if arena_mode == "full":
        baseline = _facade("_load_latest_arena_baseline", _load_latest_arena_baseline)(ops_path)

        def _full_eval(proposal: OverlayProposal) -> Mapping[str, Any]:
            candidate = _facade("_load_candidate_arena_receipt", _load_candidate_arena_receipt)(ops_path, proposal)
            if baseline is not None and candidate is not None:
                comparison = _facade("compare_release_receipts", compare_release_receipts)(baseline, candidate)
                b_rate = float(baseline.get("aggregate_pass_rate", 0.0))
                c_rate = float(candidate.get("aggregate_pass_rate", 0.0))
                return {
                    "baseline_pass_rate": b_rate,
                    "candidate_pass_rate": c_rate,
                    "regressed": bool(comparison.regressed),
                    "exit_code": int(comparison.exit_code),
                    "evidence_class": "arena_candidate_receipt_verified",
                }
            return {
                "baseline_pass_rate": (
                    float(baseline.get("aggregate_pass_rate", 0.0))
                    if isinstance(baseline, Mapping)
                    else 0.0
                ),
                "candidate_pass_rate": 0.0,
                "regressed": True,
                "exit_code": _facade("EXIT_REGRESSION", EXIT_REGRESSION),
                "evidence_class": "unverified_no_candidate_eval",
                "reason": (
                    "full_arena_unverified_no_candidate_eval: candidate proposal "
                    "was not evaluated against baseline in holdout arena"
                ),
            }

        return _full_eval

    # Default "fast": delegate to overlay_evolver's built-in singularity_arena holdout check.
    return None


# ---------------------------------------------------------------------------
# Unified Sleep Consolidation Engine
# ---------------------------------------------------------------------------


def _compute_pareto_bandit_fallback(radar_dict: Mapping[str, Any]) -> dict[str, Any]:
    """Compute a clean ParetoBandit summary from radar per_gear telemetry."""
    per_gear = radar_dict.get("per_gear")
    if not isinstance(per_gear, Mapping):
        return {
            "recommended_gear": None,
            "score": 0.0,
            "mixed_reward": 0.0,
            "lambda_t": 0.0,
            "frontier": [],
            "active_arms": [],
        }

    active_gears = [
        gear
        for gear, stats in per_gear.items()
        if isinstance(stats, Mapping) and int(stats.get("task_count") or 0) > 0
    ]
    if not active_gears:
        return {
            "recommended_gear": None,
            "score": 0.0,
            "mixed_reward": 0.0,
            "lambda_t": 0.0,
            "frontier": [],
            "active_arms": [],
        }

    bandit = ParetoBandit(tradeoff_vector=TradeoffVector.balanced())
    for gear in active_gears:
        stats = per_gear[gear]
        avg_cost = float(stats.get("avg_cost_usd") or 0.001)
        avg_wall = float(stats.get("avg_wall_seconds") or 1.0)
        pass_at_1 = stats.get("pass_at_1")
        bandit.register_arm(
            ArmSpec(
                arm_id=str(gear),
                initial_cost_usd=max(0.0, avg_cost),
                initial_latency_ms=max(1.0, avg_wall * 1000.0),
            )
        )
        bandit.update(
            str(gear),
            direct_reward=float(pass_at_1) if pass_at_1 is not None else 0.5,
            cost_usd=max(0.0, float(stats.get("avg_cost_usd") or 0.0)),
            latency_ms=max(1.0, avg_wall * 1000.0),
        )
    decision = bandit.select_arm()
    return {
        "recommended_gear": decision.arm_id,
        "score": round(decision.score, 6),
        "mixed_reward": round(decision.mixed_reward, 6),
        "lambda_t": round(decision.lambda_t, 6),
        "frontier": [p.to_dict() for p in bandit.pareto_frontier()],
        "active_arms": [str(g) for g in active_gears],
    }


def _has_nonempty_file(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        return bool(path.read_text(encoding="utf-8", errors="replace").strip())
    except OSError:
        return False


def _resolve_friction_candidates_path(ops_path: Path) -> Path:
    """Prefer ``ops_path/runtime/friction_candidates.jsonl`` when non-empty, else ``ops_path/friction_candidates.jsonl``."""
    runtime_cand = ops_path / "runtime" / "friction_candidates.jsonl"
    if _facade("_has_nonempty_file", _has_nonempty_file)(runtime_cand):
        return runtime_cand
    return ops_path / "friction_candidates.jsonl"


_ALLOWED_EVOLUTION_OVERRIDES: frozenset[str] = frozenset(
    {
        "evaluator",
        "baseline_receipt",
        "candidate_after_texts",
        "candidate_target_paths",
        "candidate_paired_samples",
        "e_value_threshold",
        "target_path",
        "artifact_kind",
        "holdout_instances",
        "holdout_texts",
        "state_dir",
        "ledger_path",
        "require_evalue_promote",
        "eval_firewall_hook",
        "rails_checker",
        "auto_revert_hook",
        "contamination_threshold",
        "live_jev",
        "no_jev",
    }
)


def _build_evolution_config(
    base_kwargs: Mapping[str, Any],
    overrides: Mapping[str, Any] | None,
) -> EvolutionDaemonConfig:
    """Build ``EvolutionDaemonConfig`` filtering kwargs to live dataclass fields."""
    valid_fields = {f.name for f in dataclasses.fields(EvolutionDaemonConfig)}
    merged: dict[str, Any] = {k: v for k, v in base_kwargs.items() if k in valid_fields}
    if overrides:
        for key, value in overrides.items():
            if key in _ALLOWED_EVOLUTION_OVERRIDES and key in valid_fields:
                merged[key] = value
    return EvolutionDaemonConfig(**merged)


def _run_autophagy_stagnation_step(
    ops_path: Path,
    *,
    enabled: bool,
    max_non_dominating_releases: int,
) -> dict[str, Any]:
    """Run autophagy stagnation composting for non-dominating overlays/organs."""
    if not enabled:
        return {
            "enabled": False,
            "status": "disabled",
            "stagnant_overlays": [],
            "stagnant_organs": [],
        }
    try:
        from fractalpus.consolidation import autophagy as _autophagy_mod

        detector = getattr(_autophagy_mod, "detect_stagnant_overlays_and_organs", None)
        if detector is None:
            return {
                "enabled": True,
                "status": "unavailable",
                "stagnant_overlays": [],
                "stagnant_organs": [],
            }
        result = detector(
            ops_path,
            max_non_dominating_releases=max_non_dominating_releases,
        )
        wave_autophagy = _facade("compute_wave_tagged_autophagy_candidates", compute_wave_tagged_autophagy_candidates)(ops_path, min_waves=2)
        payload = {"enabled": True, "status": "ok", **dict(result), "wave_autophagy": wave_autophagy}
        if wave_autophagy.get("quarantined"):
            raw_candidates = payload.get("stagnant_candidates")
            filtered_candidates = (
                [
                    item
                    for item in raw_candidates
                    if isinstance(item, dict)
                    and str(item.get("kind") or "").lower() != "organ"
                    and "organ_id" not in item
                ]
                if isinstance(raw_candidates, list)
                else []
            )
            payload["stagnant_candidates"] = filtered_candidates
            payload["stagnant_count"] = len(filtered_candidates)
            payload["compost_ids"] = [
                str(item["id"]) for item in filtered_candidates if isinstance(item.get("id"), str)
            ]
            payload["borax_shelfware_organs"] = []
            payload["borax_shelfware_count"] = 0
            payload["quarantined"] = True
            payload["quarantine_reason"] = wave_autophagy.get("quarantine_reason")
        return payload
    except Exception as exc:  # noqa: BLE001
        return {
            "enabled": True,
            "status": "warning",
            "warning": f"autophagy_stagnation_failed:{type(exc).__name__}:{exc}",
            "stagnant_overlays": [],
            "stagnant_organs": [],
        }


def _extract_trace_examples(traces_file: Path) -> list[Any]:
    """Extract distinct ``(exit_code, duration_ms) -> passed`` TraceExamples."""
    if not traces_file.is_file():
        return []
    from fractalpus.invention_synthesizer import TraceExample

    seen: set[tuple[int, int]] = set()
    examples: list[Any] = []
    for row in _facade("_iter_jsonl_safe", _iter_jsonl_safe)(traces_file):
        raw_exit = row.get("exit_code")
        if raw_exit is None or isinstance(raw_exit, bool):
            continue
        try:
            exit_code = int(raw_exit)
            duration_ms = int(float(row.get("duration_ms") or 0))
        except (TypeError, ValueError):
            continue
        key = (exit_code, duration_ms)
        if key in seen:
            continue
        seen.add(key)
        examples.append(
            TraceExample(
                inputs={"exit_code": exit_code, "duration_ms": duration_ms},
                output=(exit_code == 0),
            )
        )
    return examples


def _run_invention_synthesizer_step(
    ops_path: Path,
    *,
    traces_path: Path | str | None,
    enabled: bool,
    dry_run: bool,
    repo_id: str,
) -> dict[str, Any]:
    """Mine repeated trace/gate motifs into a verified Tier-2 SmartScript capsule."""
    if not enabled:
        return {
            "enabled": False,
            "status": "disabled",
            "examples_extracted": 0,
            "verified": False,
            "candidate": None,
        }
    traces_file = (
        Path(traces_path) if traces_path is not None else ops_path / "cognitive_traces.jsonl"
    )
    try:
        from fractalpus import invention_synthesizer as _inv_mod

        synth_fn = getattr(_inv_mod, "synthesize_tier2_smartscript_candidate", None)
        if synth_fn is None:
            return {
                "enabled": True,
                "status": "unavailable",
                "examples_extracted": 0,
                "verified": False,
                "candidate": None,
            }
        examples = _facade("_extract_trace_examples", _extract_trace_examples)(traces_file)
        if len(examples) < 2:
            return {
                "enabled": True,
                "status": "skipped_insufficient_examples",
                "examples_extracted": len(examples),
                "verified": False,
                "candidate": None,
            }
        safe_repo_id = _facade("_slugify", _slugify)(repo_id, 64) or "fractalpus"
        capsule_dir = None if dry_run else (ops_path / "evolution" / "capsules")
        result = synth_fn(
            examples,
            ("exit_code", "duration_ms"),
            name="sleep_trace_gate",
            repo_id=safe_repo_id,
            archive_dir=capsule_dir,
        )
        return {
            "enabled": True,
            "status": "ok" if result.get("verified") else "unverified",
            "examples_extracted": len(examples),
            **dict(result),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "enabled": True,
            "status": "warning",
            "warning": f"invention_synthesizer_failed:{type(exc).__name__}:{exc}",
            "examples_extracted": 0,
            "verified": False,
            "candidate": None,
        }


def _run_evolution_step(
    effective_repo: Path,
    ops_path: Path,
    *,
    dry_run: bool,
    shadow_active: bool,
    generations: int,
    overrides: Mapping[str, Any] | None = None,
    live_jev: bool = False,
    no_jev: bool | None = None,
) -> dict[str, Any]:
    """Run bounded GEPA+DGM evolution with optional shadow-worktree isolation."""
    bounded_generations = max(0, int(generations))
    use_shadow_wt = bool(shadow_active and not dry_run)
    effective_live_jev = bool(live_jev and not dry_run)
    effective_no_jev = bool((not live_jev) if no_jev is None else no_jev)
    try:
        if dry_run:
            with tempfile.TemporaryDirectory(prefix="fp_evo_") as tmp_dir:
                tmp_path = Path(tmp_dir)
                cfg = _facade("_build_evolution_config", _build_evolution_config)(
                    {
                        "repo_root": effective_repo,
                        "ops_dir": ops_path,
                        "state_dir": tmp_path / "state",
                        "ledger_path": tmp_path / "evolution_daemon_ledger.jsonl",
                        "generations": bounded_generations,
                        "dry_run": True,
                        "open_pr": False,
                        "live_jev": effective_live_jev,
                        "no_jev": effective_no_jev,
                        "shadow_mode": shadow_active,
                        "use_shadow_worktree": False,
                    },
                    overrides,
                )
                return _facade("run_evolution_daemon", run_evolution_daemon)(cfg).to_dict()
        cfg = _facade("_build_evolution_config", _build_evolution_config)(
            {
                "repo_root": effective_repo,
                "ops_dir": ops_path,
                "state_dir": ops_path / "evolution" / "state",
                "ledger_path": ops_path / "evolution_daemon_ledger.jsonl",
                "generations": bounded_generations,
                "dry_run": False,
                "open_pr": False,
                "live_jev": effective_live_jev,
                "no_jev": effective_no_jev,
                "shadow_mode": shadow_active,
                "use_shadow_worktree": use_shadow_wt,
            },
            overrides,
        )
        return _facade("run_evolution_daemon", run_evolution_daemon)(cfg).to_dict()
    except ValueError:
        if shadow_active and not dry_run:
            raise
        return {
            "enabled": True,
            "status": "warning",
            "error_type": "ValueError",
            "failed_closed": True,
            "generations_completed": 0,
            "promoted_count": 0,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "enabled": True,
            "status": "warning",
            "error_type": type(exc).__name__,
            "failed_closed": True,
            "warning": f"evolution_daemon_failed:{type(exc).__name__}:{exc}",
            "generations_completed": 0,
            "promoted_count": 0,
        }
