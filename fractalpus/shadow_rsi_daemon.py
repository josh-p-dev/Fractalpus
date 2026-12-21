"""Program-mutating Shadow RSI Daemon.

Mines sanitized telemetry bottlenecks, evolves candidate policy programs over
a 3D MAP-Elites archive, evaluates candidates against baselines on paired
historical traces using an anytime-valid symmetric e-process, and emits
PR-ready shadow proposals.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
import difflib
import inspect
import json
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any, Sequence
import uuid

from fractalpus.evolve_calibration import SymmetricEProcess, evaluate_paired_eprocess

if TYPE_CHECKING:
    from fractalpus.rsi.telemetry_miner import TraceBundle

__all__ = [
    "ShadowCycleReport",
    "ShadowProposal",
    "ShadowRSIDaemon",
    "main",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _to_jsonable(obj: Any) -> Any:
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    return obj


@dataclass(frozen=True)
class ShadowProposal:
    """PR-ready shadow RSI policy mutation proposal with e-process gate."""

    proposal_id: str
    surface: str
    program_id: str
    parent_id: str | None
    diff: str
    e_value: float
    p_anytime: float
    verdict: str
    effect_size: float
    ci_95: tuple[float, float]
    reason_and_expiry: str
    quality_lift: float
    cost_efficiency: float
    complexity_parsimony: float
    borax_ok: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "surface": self.surface,
            "program_id": self.program_id,
            "parent_id": self.parent_id,
            "diff": self.diff,
            "e_value": self.e_value,
            "p_anytime": self.p_anytime,
            "verdict": self.verdict,
            "effect_size": self.effect_size,
            "ci_95": [self.ci_95[0], self.ci_95[1]],
            "reason_and_expiry": self.reason_and_expiry,
            "quality_lift": self.quality_lift,
            "cost_efficiency": self.cost_efficiency,
            "complexity_parsimony": self.complexity_parsimony,
            "borax_ok": self.borax_ok,
        }


@dataclass(frozen=True)
class ShadowCycleReport:
    """Summary report for a single Shadow RSI Daemon evolution & gating cycle."""

    cycle_id: str
    bundle_id: str
    record_count: int
    bottlenecks: tuple[dict[str, Any], ...]
    archive_occupancy: dict[str, Any]
    proposals: tuple[ShadowProposal, ...]
    promoted_count: int
    rejected_count: int
    inconclusive_count: int
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cycle_id": self.cycle_id,
            "bundle_id": self.bundle_id,
            "record_count": self.record_count,
            "bottlenecks": list(self.bottlenecks),
            "archive_occupancy": dict(self.archive_occupancy),
            "proposals": [p.to_dict() for p in self.proposals],
            "promoted_count": self.promoted_count,
            "rejected_count": self.rejected_count,
            "inconclusive_count": self.inconclusive_count,
            "created_utc": self.created_utc,
        }


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _sanitize_json_payload(payload: Any, sanitize_fn: Any) -> Any:
    if isinstance(payload, str):
        return sanitize_fn(payload)
    if isinstance(payload, dict):
        return {
            sanitize_fn(str(k)): _sanitize_json_payload(v, sanitize_fn)
            for k, v in payload.items()
        }
    if isinstance(payload, list):
        return [_sanitize_json_payload(v, sanitize_fn) for v in payload]
    return payload


class ShadowRSIDaemon:
    """Runs offline shadow RSI cycles over sanitized telemetry bundles."""

    def run_cycle(
        self,
        bundle: TraceBundle,
        *,
        generations: int = 5,
        seed: int = 42,
        alpha: float = 0.05,
        output_dir: Path | None = None,
    ) -> ShadowCycleReport:
        from fractalpus.evolve_engine import ArchiveEntry3D, MapElitesArchive3D
        from fractalpus.rsi.policy_mutator import (
            PolicyMutator,
            replay_policy_on_trace,
            validate_policy_ast,
        )
        from fractalpus.rsi.telemetry_miner import TelemetryMiner

        cycle_id = f"shadow_{uuid.uuid4().hex[:12]}"
        created_utc = _utc_now_iso()

        raw_bottlenecks = getattr(bundle, "bottlenecks", ()) or ()
        bottlenecks = tuple(_to_jsonable(b) for b in raw_bottlenecks)

        mutator = PolicyMutator()
        baselines = mutator.default_baselines()
        archive = MapElitesArchive3D(bins_per_axis=4)

        records = tuple(getattr(bundle, "records", ()) or ())
        baseline_scores: dict[str, list[tuple[float, float, bool]]] = {}
        for surface, base_prog in baselines.items():
            surface_key = getattr(surface, "value", str(surface))
            baseline_scores[surface_key] = [
                replay_policy_on_trace(base_prog, rec) for rec in records
            ]

        candidates_by_id: dict[str, tuple[Any, float, float, float, bool]] = {}
        genealogy: list[dict[str, Any]] = []
        eprocesses_by_id: dict[str, SymmetricEProcess] = {}
        mutate_params = inspect.signature(mutator.mutate).parameters
        supports_bottlenecks = "bottlenecks" in mutate_params
        supports_partner = "partner" in mutate_params

        num_generations = max(1, int(generations))
        population = list(baselines.values())

        for gen in range(num_generations):
            if gen > 0:
                elite_entries = archive.best_entries(n=max(len(baselines), 8))
                elite_progs = [
                    candidates_by_id[e.program_id][0]
                    for e in elite_entries
                    if e.program_id in candidates_by_id
                ]
                if elite_progs:
                    population = elite_progs

            next_population: list[Any] = []
            for step_idx, parent in enumerate(population):
                partner = None
                if len(population) > 1:
                    partner = population[(step_idx + 1) % len(population)]
                    if getattr(partner, "program_id", None) == getattr(parent, "program_id", None):
                        partner = None

                mutate_kwargs: dict[str, Any] = {
                    "seed": seed + gen * 101,
                    "step": step_idx,
                }
                if supports_bottlenecks:
                    mutate_kwargs["bottlenecks"] = raw_bottlenecks
                if supports_partner and partner is not None:
                    mutate_kwargs["partner"] = partner

                children = mutator.mutate(parent, **mutate_kwargs)
                for child in children:
                    ok, _reason, node_count = validate_policy_ast(
                        child.source_code, child.function_name
                    )
                    if not ok:
                        continue
                    surface_key = getattr(child.surface, "value", str(child.surface))
                    base_results = baseline_scores.get(surface_key, [])
                    cand_results = [
                        replay_policy_on_trace(child, rec) for rec in records
                    ]

                    eproc = SymmetricEProcess(alpha=alpha)
                    for (b_q, b_c, _b_safe), (c_q, c_c, c_safe) in zip(
                        base_results, cand_results
                    ):
                        if not c_safe:
                            eproc.update(losses=1)
                            continue
                        b_net = b_q - 0.1 * b_c
                        c_net = c_q - 0.1 * c_c
                        if c_net > b_net + 1e-6:
                            eproc.update(wins=1)
                        elif b_net > c_net + 1e-6:
                            eproc.update(losses=1)
                        else:
                            eproc.update(ties=1)
                    eprocesses_by_id[child.program_id] = eproc

                    if records and base_results:
                        q_lifts = [
                            c_q - b_q
                            for (b_q, _, _), (c_q, _, _) in zip(base_results, cand_results)
                        ]
                        c_effs = [
                            (b_c - c_c) / max(b_c, 1e-6)
                            for (_, b_c, _), (_, c_c, _) in zip(base_results, cand_results)
                        ]
                        quality_lift = _clamp01(0.5 + sum(q_lifts) / len(q_lifts))
                        cost_efficiency = _clamp01(0.5 + sum(c_effs) / len(c_effs))
                    else:
                        quality_lift = 0.5
                        cost_efficiency = 0.5

                    complexity_parsimony = _clamp01(1.0 - (node_count / 200.0))
                    fitness = (quality_lift + cost_efficiency + complexity_parsimony) / 3.0

                    cell = archive.cell_for(
                        quality_lift, cost_efficiency, complexity_parsimony
                    )
                    archive.insert(
                        ArchiveEntry3D(
                            program_id=child.program_id,
                            surface=surface_key,
                            cell=cell,
                            fitness=fitness,
                            quality_lift=quality_lift,
                            cost_efficiency=cost_efficiency,
                            complexity_parsimony=complexity_parsimony,
                            parent_id=getattr(child, "parent_id", None),
                            generation=gen,
                        )
                    )
                    candidates_by_id[child.program_id] = (
                        child,
                        quality_lift,
                        cost_efficiency,
                        complexity_parsimony,
                        ok,
                    )
                    genealogy.append(
                        {
                            "program_id": child.program_id,
                            "parent_id": getattr(
                                child, "parent_id", getattr(parent, "program_id", None)
                            ),
                            "secondary_parent_id": getattr(
                                child,
                                "secondary_parent_id",
                                getattr(partner, "program_id", None)
                                if partner is not None
                                else None,
                            ),
                            "generation": gen,
                            "mutation_op": getattr(child, "mutation_op", "mutate"),
                            "e_value": eproc.promotion_e_value,
                        }
                    )
                    next_population.append(child)
            if next_population:
                population = next_population[: max(len(baselines), 8)]

        top_entries = archive.best_entries(n=5)
        proposals: list[ShadowProposal] = []
        for idx, entry in enumerate(top_entries, start=1):
            prog = getattr(entry, "payload", None)
            if prog is None and entry.program_id in candidates_by_id:
                prog = candidates_by_id[entry.program_id][0]
            if prog is None:
                continue

            surface_key = getattr(prog.surface, "value", str(prog.surface))
            base_prog = baselines.get(prog.surface)
            base_src = base_prog.source_code if base_prog is not None else ""
            base_results = baseline_scores.get(surface_key, [])
            cand_results = [replay_policy_on_trace(prog, rec) for rec in records]

            outcomes: list[tuple[bool, bool, bool]] = []
            for (b_q, b_c, b_safe), (c_q, c_c, c_safe) in zip(base_results, cand_results):
                if not c_safe:
                    outcomes.append((False, True, False))
                    continue
                b_net = b_q - 0.1 * b_c
                c_net = c_q - 0.1 * c_c
                if c_net > b_net + 1e-6:
                    outcomes.append((True, False, False))
                elif b_net > c_net + 1e-6:
                    outcomes.append((False, True, False))
                else:
                    outcomes.append((False, False, True))

            ev = evaluate_paired_eprocess(outcomes, alpha=alpha)
            borax_ok, borax_reason, _ = validate_policy_ast(
                prog.source_code, prog.function_name
            )

            diff_lines = difflib.unified_diff(
                base_src.splitlines(keepends=True),
                prog.source_code.splitlines(keepends=True),
                fromfile=f"baseline/{surface_key}.py",
                tofile=f"candidate/{prog.program_id}.py",
            )
            diff_text = "".join(diff_lines)

            meta = candidates_by_id.get(prog.program_id)
            q_lift = meta[1] if meta else float(getattr(entry, "quality_lift", 0.5))
            c_eff = meta[2] if meta else float(getattr(entry, "cost_efficiency", 0.5))
            c_pars = (
                meta[3]
                if meta
                else float(getattr(entry, "complexity_parsimony", 0.5))
            )

            proposals.append(
                ShadowProposal(
                    proposal_id=f"{cycle_id}_p{idx}",
                    surface=surface_key,
                    program_id=prog.program_id,
                    parent_id=getattr(prog, "parent_id", None),
                    diff=diff_text,
                    e_value=ev.e_value,
                    p_anytime=ev.p_anytime,
                    verdict=ev.verdict,
                    effect_size=ev.effect_size,
                    ci_95=ev.ci_95,
                    reason_and_expiry=(
                        f"Shadow RSI {surface_key} ({getattr(prog, 'mutation_op', 'mutate')}); "
                        f"borax={borax_reason}; expires_after_wave=w20"
                    ),
                    quality_lift=q_lift,
                    cost_efficiency=c_eff,
                    complexity_parsimony=c_pars,
                    borax_ok=borax_ok,
                )
            )

        promoted_count = sum(1 for p in proposals if p.verdict == "PROMOTE")
        rejected_count = sum(1 for p in proposals if p.verdict == "REJECT")
        inconclusive_count = sum(1 for p in proposals if p.verdict == "INCONCLUSIVE")

        report = ShadowCycleReport(
            cycle_id=cycle_id,
            bundle_id=str(getattr(bundle, "bundle_id", "unknown")),
            record_count=len(records),
            bottlenecks=bottlenecks,
            archive_occupancy=archive.occupancy(),
            proposals=tuple(proposals),
            promoted_count=promoted_count,
            rejected_count=rejected_count,
            inconclusive_count=inconclusive_count,
            created_utc=created_utc,
        )

        if output_dir is not None:
            out = Path(output_dir)
            proposals_dir = out / "proposals"
            proposals_dir.mkdir(parents=True, exist_ok=True)

            sanitize_fn = TelemetryMiner.sanitize_text
            report_payload = _sanitize_json_payload(report.to_dict(), sanitize_fn)
            bundle_payload = _sanitize_json_payload(_to_jsonable(bundle), sanitize_fn)

            (out / "shadow_cycle_report.json").write_text(
                json.dumps(report_payload, indent=2) + "\n", encoding="utf-8"
            )

            e_threshold = 1.0 / max(float(alpha), 1e-12)
            max_e_value = max((p.e_value for p in proposals), default=0.0)
            if promoted_count == 0:
                if len(records) == 0:
                    diag_reason = "no_trace_records_available_for_eprocess_validation"
                elif not proposals:
                    diag_reason = "no_valid_candidate_proposals_generated"
                else:
                    diag_reason = (
                        f"zero_candidates_exceeded_e_threshold "
                        f"(max_e={max_e_value:.4f} < threshold={e_threshold:.2f} over {len(records)} traces)"
                    )
            else:
                diag_reason = "promotions_verified_above_e_threshold"

            promotion_diagnosis = {
                "promoted_count": promoted_count,
                "e_threshold": e_threshold,
                "max_e_value": max_e_value,
                "record_count": len(records),
                "candidate_count": len(candidates_by_id),
                "rejected_count": rejected_count,
                "inconclusive_count": inconclusive_count,
                "reason": diag_reason,
            }
            v2_payload = {
                **report_payload,
                "version": "2.0",
                "generations": num_generations,
                "e_threshold": e_threshold,
                "genealogy": _sanitize_json_payload(genealogy, sanitize_fn),
                "promotion_diagnosis": _sanitize_json_payload(
                    promotion_diagnosis, sanitize_fn
                ),
            }
            (out / "shadow_v2_cycle_report.json").write_text(
                json.dumps(v2_payload, indent=2) + "\n", encoding="utf-8"
            )
            (out / "trace_bundle.json").write_text(
                json.dumps(bundle_payload, indent=2) + "\n", encoding="utf-8"
            )
            for prop in proposals:
                prop_payload = _sanitize_json_payload(prop.to_dict(), sanitize_fn)
                (proposals_dir / f"{prop.proposal_id}.json").write_text(
                    json.dumps(prop_payload, indent=2) + "\n", encoding="utf-8"
                )

        return report

    def run_meta_rsi_cycle(
        self,
        bundle: TraceBundle | None = None,
        *,
        config: Any | None = None,
        generations: int = 5,
        seed: int = 42,
        alpha: float = 0.05,
        output_dir: Path | None = None,
        **kwargs: Any,
    ) -> Any:
        """Run a closed-loop Meta-RSI cycle via ``fractalpus.meta_rsi_loop.MetaRSILoop``."""
        from fractalpus.meta_rsi_loop import MetaRSIConfig, MetaRSILoop

        if config is None:
            config = MetaRSIConfig(
                forge_generations=generations,
                seed=seed,
                alpha=alpha,
                **kwargs,
            )
        loop = MetaRSILoop(config=config)
        report = loop.run_cycle(bundle)

        if output_dir is not None:
            out = Path(output_dir)
            out.mkdir(parents=True, exist_ok=True)
            report_payload = _to_jsonable(report)
            (out / "meta_rsi_cycle_report.json").write_text(
                json.dumps(report_payload, indent=2) + "\n", encoding="utf-8"
            )

        return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus.shadow_rsi_daemon",
        description="Run offline Shadow RSI Daemon on sanitized telemetry runs.",
    )
    parser.add_argument(
        "--runs-dir",
        type=Path,
        required=True,
        help="Directory containing run folders to mine.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory to write shadow_cycle_report.json, trace_bundle.json, and proposals/.",
    )
    parser.add_argument(
        "--generations",
        type=int,
        default=5,
        help="Number of MAP-Elites mutation generations (default: 5).",
    )
    parser.add_argument(
        "--alpha",
        type=float,
        default=0.05,
        help="Anytime-valid e-process significance level (default: 0.05).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic PRNG seed (default: 42).",
    )
    parser.add_argument(
        "--max-records",
        type=int,
        default=500,
        help="Maximum trace records to mine (default: 500).",
    )
    parser.add_argument(
        "--meta-rsi",
        action="store_true",
        help="Run the closed-loop MetaRSILoop cycle instead of the legacy shadow cycle.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    from fractalpus.rsi.telemetry_miner import TelemetryMiner

    runs_dir: Path = args.runs_dir
    run_dirs = (
        [p for p in sorted(runs_dir.iterdir()) if p.is_dir()]
        if runs_dir.exists() and runs_dir.is_dir()
        else [runs_dir]
    )
    miner = TelemetryMiner()
    bundle = miner.mine_run_dirs(run_dirs, max_records=args.max_records)

    daemon = ShadowRSIDaemon()
    if args.meta_rsi:
        meta_report = daemon.run_meta_rsi_cycle(
            bundle,
            generations=args.generations,
            seed=args.seed,
            alpha=args.alpha,
            output_dir=args.output_dir,
        )
        print(json.dumps(_to_jsonable(meta_report)))
        return 0

    report = daemon.run_cycle(
        bundle,
        generations=args.generations,
        seed=args.seed,
        alpha=args.alpha,
        output_dir=args.output_dir,
    )
    print(
        json.dumps(
            {
                "cycle_id": report.cycle_id,
                "record_count": report.record_count,
                "proposals": len(report.proposals),
                "promoted": report.promoted_count,
                "rejected": report.rejected_count,
                "inconclusive": report.inconclusive_count,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
