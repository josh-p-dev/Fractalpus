"""Cellular CLI command: ``fractalpus frontier-jevception``.

Exposes the Wave-4A Autonomic Jev 1.16 Pack Optimizer (Jevception SS-04):
- ``autofix``: 9-jaggedness-mode craft linter & deterministic autofixer
- ``permute``: cyclic choice permutation & position-bias-free aggregator
- ``precrop``: deterministic multi-scale vision pre-crop & ROI planner
- ``dag-plan``: S0 semantic dependency invalidation DAG planner
- ``verify``: end-to-end self-verification across all 5 subsystems
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.jev_cells.cyclic_permutation import (
    debiased_choice_aggregate,
    generate_cyclic_permutations,
)
from fractalpus.jev_cells.semantic_dag import SemanticDependencyDAG
from fractalpus.jev_cells.tuner.node_eval_harness import (
    JAGGEDNESS_MODES,
    autofix_pack_jaggedness,
    evaluate_pack_blinded,
)
from fractalpus.jev_cells.tuner.outcome_collector import OutcomeCollector
from fractalpus.jev_cells.tuner.promotion_manager import PromotionManager
from fractalpus.jev_cells.vision_precrop import (
    NormalizedBox,
    generate_multiscale_tiles,
    map_frame_box_to_tile,
    map_tile_box_to_frame,
    verify_target_coverage,
)


def _load_input_json(raw: str | None) -> Any:
    """Cross-OS safe JSON loader (never calls ``Path.is_file`` on inline JSON)."""
    if raw is None:
        return {}
    stripped = raw.lstrip()
    if stripped.startswith(("{", "[")):
        return json.loads(raw)
    try:
        path = Path(raw)
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        pass
    return json.loads(raw)


def _emit(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, sort_keys=True, indent=2))
    else:
        print(json.dumps(payload, sort_keys=True))


def _cmd_autofix(args: argparse.Namespace) -> int:
    pack = _load_input_json(args.input_json)
    if not isinstance(pack, dict):
        raise ValueError("autofix --input-json must be a JSON object representing a Jev pack")
    result = autofix_pack_jaggedness(pack)
    _emit(result.to_dict(), as_json=bool(args.json))
    return 0


def _cmd_permute(args: argparse.Namespace) -> int:
    data = _load_input_json(args.input_json)
    if not isinstance(data, dict):
        raise ValueError("permute --input-json must be a JSON object")
    options = data.get("options", ["A", "B", "C"])
    perms = [p.to_dict() for p in generate_cyclic_permutations(options)]
    out: dict[str, Any] = {"permutations": perms}
    if "permuted_distributions" in data:
        mode = str(data.get("mode", "linear"))
        agg = debiased_choice_aggregate(options, data["permuted_distributions"], mode=mode)
        out["aggregation"] = agg.to_dict()
    _emit(out, as_json=bool(args.json))
    return 0


def _cmd_precrop(args: argparse.Namespace) -> int:
    data = _load_input_json(args.input_json)
    if not isinstance(data, dict):
        raise ValueError("precrop --input-json must be a JSON object")
    scales = tuple(int(s) for s in data.get("scales", [1, 2, 3]))
    overlap = float(data.get("overlap", 0.25))
    tiles = generate_multiscale_tiles(scales=scales, overlap=overlap)
    out: dict[str, Any] = {
        "tile_count": len(tiles),
        "tiles": [t.to_dict() for t in tiles],
    }
    if "targets" in data:
        targets = [NormalizedBox(**t) for t in data["targets"]]
        cov = verify_target_coverage(targets, tiles)
        out["coverage"] = cov.to_dict()
    _emit(out, as_json=bool(args.json))
    return 0


def _cmd_dag_plan(args: argparse.Namespace) -> int:
    data = _load_input_json(args.input_json)
    if not isinstance(data, dict):
        raise ValueError("dag-plan --input-json must be a JSON object")
    dag = SemanticDependencyDAG(default_project=str(data.get("project", "fractalpus")))
    for node in data.get("nodes", []):
        dag.register_node(
            str(node["node_id"]),
            state=node.get("state", {}),
            profile_rev=str(node.get("profile_rev", "v1")),
            cell_rev=str(node.get("cell_rev", "v1")),
            dependencies=node.get("dependencies", ()),
        )
    receipt = dag.execute(lambda nid, deps: {"node": nid, "deps": sorted(deps.keys())})
    _emit(receipt.to_dict(), as_json=bool(args.json))
    return 0


def _run_self_verify() -> dict[str, Any]:
    checks: dict[str, dict[str, Any]] = {}
    violations: list[str] = []

    # 1. 9-jaggedness autofix check
    jagged_pack = {
        "type": "score",
        "prompt": (
            "Obviously, is it not true that the above is valid and also does it pass "
            "all latency budgets?"
        ),
        "options": [
            "Yes",
            "Partial",
            "No, this option is intentionally bloated with far too many explanatory words to bias choice selection",
        ],
        "rubric": {"low": "0 to 5", "high": "4 to 10"},
    }
    af = autofix_pack_jaggedness(jagged_pack)
    ok_af = (
        set(af.before_report.modes_detected) == set(JAGGEDNESS_MODES)
        and af.rubric_score_after > af.rubric_score_before
        and len(af.after_report.modes_detected) == 0
    )
    checks["jaggedness_9mode_autofix"] = {
        "passed": ok_af,
        "modes_before": len(af.before_report.modes_detected),
        "modes_after": len(af.after_report.modes_detected),
        "score_before": af.rubric_score_before,
        "score_after": af.rubric_score_after,
    }
    if not ok_af:
        violations.append("jaggedness_9mode_autofix_failed")

    # 2. Cyclic permutation position-bias cancellation
    opts = ["opt_a", "opt_b", "opt_c", "opt_d"]
    true_probs = [0.15, 0.50, 0.25, 0.10]
    slot_bias = [0.35, -0.15, -0.10, -0.10]
    perms = generate_cyclic_permutations(opts)
    biased_dists = [
        [true_probs[p.slot_to_canonical[s]] + slot_bias[s] for s in range(len(opts))]
        for p in perms
    ]
    agg = debiased_choice_aggregate(opts, biased_dists, mode="linear")
    max_err = max(abs(a - b) for a, b in zip(agg.debiased_probs, true_probs))
    ok_perm = max_err < 1e-6 and agg.winner == "opt_b"
    checks["cyclic_permutation_debias"] = {
        "passed": ok_perm,
        "max_abs_err": max_err,
        "before_variance": agg.before_variance,
        "after_variance": agg.after_variance,
    }
    if not ok_perm:
        violations.append("cyclic_permutation_debias_failed")

    # 3. Vision pre-crop round-trip & coverage
    tiles = generate_multiscale_tiles(scales=(1, 2, 3), overlap=0.25)
    target = NormalizedBox(0.32, 0.41, 0.44, 0.53)
    tile_s2 = next(t for t in tiles if t.scale == 2 and map_frame_box_to_tile(target, t.bounds))
    local = map_frame_box_to_tile(target, tile_s2.bounds)
    assert local is not None
    restored = map_tile_box_to_frame(local, tile_s2.bounds)
    rt_err = max(
        abs(restored.x1 - target.x1),
        abs(restored.y1 - target.y1),
        abs(restored.x2 - target.x2),
        abs(restored.y2 - target.y2),
    )
    cov = verify_target_coverage([target], tiles)
    ok_vis = rt_err < 1e-6 and cov.coverage_ratio == 1.0
    checks["vision_precrop_roundtrip"] = {
        "passed": ok_vis,
        "roundtrip_max_abs_err": rt_err,
        "coverage_ratio": cov.coverage_ratio,
    }
    if not ok_vis:
        violations.append("vision_precrop_roundtrip_failed")

    # 4. S0 Semantic DAG exact cone invalidation
    dag = SemanticDependencyDAG()
    dag.register_node("root_a", state={"v": 1})
    dag.register_node("root_b", state={"v": 1})
    dag.register_node("child_a", state={"v": 1}, dependencies=("root_a",))
    dag.register_node("child_b", state={"v": 1}, dependencies=("root_b",))
    dag.execute(lambda nid, deps: f"{nid}:ok")
    dag.mutate_state("root_a", new_state={"v": 2})
    rec2 = dag.execute(lambda nid, deps: f"{nid}:ok2")
    ok_dag = set(rec2.recomputed) == {"root_a", "child_a"} and set(rec2.cache_hits) == {
        "root_b",
        "child_b",
    }
    checks["semantic_dag_invalidation"] = {
        "passed": ok_dag,
        "cache_hits": list(rec2.cache_hits),
        "recomputed": list(rec2.recomputed),
    }
    if not ok_dag:
        violations.append("semantic_dag_invalidation_failed")

    # 5. Outcome collector + shadow-canary promotion & atomic rollback
    collector = OutcomeCollector()
    collector.record_decision("d1", "node_1", 0.9, "PASS")
    collector.resolve_outcome("d1", "PASS", ground_truth_positive=True)
    reconciled = collector.auto_reconcile()

    holdout = [{"expected": True}, {"expected": False}]
    probes = [{"target_absent": True}]
    eval_good = evaluate_pack_blinded(af.fixed_pack, jagged_pack, holdout, probes)
    pm = PromotionManager(jagged_pack)
    promo = pm.evaluate_and_promote(af.fixed_pack, eval_good)
    rb = pm.rollback()
    ok_promo = (
        reconciled.resolved_count == 1
        and promo.promoted
        and rb.to_hash == pm.active_hash
    )
    checks["shadow_canary_promotion_rollback"] = {
        "passed": ok_promo,
        "promoted": promo.promoted,
        "rolled_back_to": rb.to_hash[:12],
    }
    if not ok_promo:
        violations.append("shadow_canary_promotion_rollback_failed")

    return {
        "ok": len(violations) == 0,
        "violations": violations,
        "checks": checks,
    }


def _cmd_verify(args: argparse.Namespace) -> int:
    report = _run_self_verify()
    _emit(report, as_json=bool(args.json))
    if args.fail_on_violation and not report["ok"]:
        return 1
    return 0


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "frontier-jevception",
        help="Autonomic Jev 1.16 Pack Optimizer (Jevception SS-04)",
    )
    sub = parser.add_subparsers(dest="jevception_subcmd", required=True)

    p_af = sub.add_parser("autofix", help="Detect and autofix 9 jaggedness modes")
    p_af.add_argument("--input-json", required=True, help="Inline JSON or path to JSON file")
    p_af.add_argument("--json", action="store_true", help="Pretty-print JSON output")
    p_af.set_defaults(func=_cmd_autofix)

    p_perm = sub.add_parser("permute", help="Generate cyclic permutations & debias choices")
    p_perm.add_argument("--input-json", required=True, help="Inline JSON or path to JSON file")
    p_perm.add_argument("--json", action="store_true", help="Pretty-print JSON output")
    p_perm.set_defaults(func=_cmd_permute)

    p_pre = sub.add_parser("precrop", help="Plan deterministic vision pre-crop tiles")
    p_pre.add_argument("--input-json", required=True, help="Inline JSON or path to JSON file")
    p_pre.add_argument("--json", action="store_true", help="Pretty-print JSON output")
    p_pre.set_defaults(func=_cmd_precrop)

    p_dag = sub.add_parser("dag-plan", help="Plan S0 semantic dependency DAG execution")
    p_dag.add_argument("--input-json", required=True, help="Inline JSON or path to JSON file")
    p_dag.add_argument("--json", action="store_true", help="Pretty-print JSON output")
    p_dag.set_defaults(func=_cmd_dag_plan)

    p_ver = sub.add_parser("verify", help="Run end-to-end Jevception SS-04 self-verification")
    p_ver.add_argument("--json", action="store_true", help="Pretty-print JSON output")
    p_ver.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit non-zero if any verification check fails",
    )
    p_ver.set_defaults(func=_cmd_verify)

    return parser


def cmd_frontier_jevception(args: argparse.Namespace) -> int:
    fn = getattr(args, "func", None)
    if callable(fn):
        return int(fn(args))
    return 1


COMMAND_SPEC = CommandSpec(
    name="frontier-jevception",
    help="Autonomic Jev 1.16 Pack Optimizer (Jevception SS-04)",
    register_parser=register_parser,
    handler=cmd_frontier_jevception,
    group="frontier",
)
