"""Self-registering cellular CLI command for `fractalpus tot-race`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.speculative_tot.racer import (
    BranchCandidate,
    SpeculativeToTRacer,
    VerificationProbe,
)


def _make_static_probe(name: str, value: float, metric: str = "score") -> VerificationProbe:
    def _fn(_cand: BranchCandidate, _step: int) -> float:
        return value

    return VerificationProbe(name=name, kind="callable", fn=_fn, metric=metric)


def _build_demo_candidates() -> list[BranchCandidate]:
    """Build a deterministic Box-A vs Box-Z demo race illustrating early e-value pruning."""
    box_z_scores = [0.95, 0.92, 0.96, 0.94, 0.98, 0.95, 0.97, 0.96, 0.95, 0.99, 0.97, 0.98]
    box_a_scores = [0.20, 0.15, 0.25, 0.10, 0.20, 0.15, 0.25, 0.18, 0.22, 0.15, 0.20, 0.12]
    box_b_scores = [0.85, 0.88, 0.84, 0.87, 0.86, 0.89, 0.85, 0.88, 0.86, 0.87, 0.88, 0.86]

    return [
        BranchCandidate(
            branch_id="box_z_cellular",
            label="Box-Z Cellular Architecture",
            probes=[
                _make_static_probe(f"stage_{i + 1}", val)
                for i, val in enumerate(box_z_scores)
            ],
        ),
        BranchCandidate(
            branch_id="box_a_minimal",
            label="Box-A Minimal Patch",
            probes=[
                _make_static_probe(f"stage_{i + 1}", val)
                for i, val in enumerate(box_a_scores)
            ],
        ),
        BranchCandidate(
            branch_id="box_b_hybrid",
            label="Box-B Hybrid Refactor",
            probes=[
                _make_static_probe(f"stage_{i + 1}", val)
                for i, val in enumerate(box_b_scores)
            ],
        ),
    ]


def _load_candidates_from_spec(spec_path: Path) -> list[BranchCandidate]:
    data = json.loads(spec_path.read_text(encoding="utf-8"))
    raw_candidates = data.get("candidates", [])
    candidates: list[BranchCandidate] = []
    for entry in raw_candidates:
        branch_id = str(entry["branch_id"])
        label = str(entry.get("label", branch_id))
        wt = Path(entry["worktree_path"]) if entry.get("worktree_path") else None
        git_branch = entry.get("git_branch")
        metadata = dict(entry.get("metadata") or {})
        probes: list[VerificationProbe] = []

        if "scores" in entry and isinstance(entry["scores"], list):
            for idx, score in enumerate(entry["scores"]):
                probes.append(_make_static_probe(f"stage_{idx + 1}", float(score)))
        for idx, p_entry in enumerate(entry.get("probes", [])):
            name = str(p_entry.get("name", f"probe_{idx + 1}"))
            metric = str(p_entry.get("metric", "score"))
            if "command" in p_entry:
                probes.append(
                    VerificationProbe(
                        name=name,
                        kind="command",
                        command=p_entry["command"],
                        timeout_s=float(p_entry.get("timeout_s", 30.0)),
                        metric=metric,
                    )
                )
            elif "score" in p_entry:
                probes.append(_make_static_probe(name, float(p_entry["score"]), metric=metric))

        candidates.append(
            BranchCandidate(
                branch_id=branch_id,
                label=label,
                worktree_path=wt,
                git_branch=git_branch,
                probes=probes,
                metadata=metadata,
            )
        )
    return candidates


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "tot-race",
        help="Run a Speculative Multi-Branch Tree-of-Thoughts coding race with early e-value pruning",
    )
    parser.add_argument(
        "--spec",
        type=str,
        default=None,
        help="Path to JSON race specification file describing candidates and probes",
    )
    parser.add_argument(
        "--alpha",
        type=float,
        default=0.05,
        help="Anytime-valid Type-I error budget for Ville e-value pruning (default: 0.05)",
    )
    parser.add_argument(
        "--min-steps",
        type=int,
        default=2,
        help="Minimum verification stages before a branch can be pruned (default: 2)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )
    parser.add_argument(
        "--no-jev",
        action="store_true",
        help="Disable hosted jev-1.16.0 semantic tie-breaking",
    )
    parser.add_argument(
        "--demo",
        "--simulate",
        action="store_true",
        dest="demo",
        help="Run a built-in deterministic Box-A vs Box-Z dry-run race",
    )
    parser.set_defaults(func=cmd_tot_race)
    return parser


def cmd_tot_race(args: argparse.Namespace) -> int:
    if args.demo:
        candidates = _build_demo_candidates()
    elif args.spec:
        spec_path = Path(args.spec)
        if not spec_path.is_file():
            print(f"Error: race spec file not found: {spec_path}")
            return 2
        candidates = _load_candidates_from_spec(spec_path)
    else:
        print("Error: specify either --spec <race_spec.json> or --demo/--simulate")
        return 2

    racer = SpeculativeToTRacer(
        alpha=float(args.alpha),
        min_steps=int(args.min_steps),
        use_jev=not bool(args.no_jev),
    )
    result = racer.race(candidates)

    if args.as_json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
        return 0

    print(
        f"[tot-race] winner={result.winner_id} ({result.winner_label}) "
        f"scoring_mode={result.scoring_mode} "
        f"probes={result.total_probes_executed}/{result.total_probes_planned} "
        f"saved={result.compute_saved_fraction * 100:.1f}%"
    )
    for info in result.pruned_branches:
        print(
            f"  PRUNED {info.branch_id} at step {info.pruned_at_step} "
            f"(E={info.e_value:.2f} >= {1.0 / result.alpha:.1f}, "
            f"dominated_by={info.dominated_by}, probes_saved={info.probes_saved})"
        )
    for cid in result.surviving_branches:
        traj = result.trajectories[cid]
        print(
            f"  SURVIVED {cid}: mean_score={traj.mean_score:.3f} "
            f"({traj.probes_executed}/{traj.probes_total} probes)"
        )
    return 0


COMMAND_SPEC = CommandSpec(
    name="tot-race",
    help="Speculative Multi-Branch Tree-of-Thoughts coding race with early e-value pruning",
    register_parser=register_parser,
    handler=cmd_tot_race,
    group="experiments",
)
