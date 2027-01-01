"""Cellular CLI command: ``fractalpus crucible-gen4`` (Gen-4 Slim-Tablet BoN Crucible v2)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.crucible_gen4 import (
    CRUCIBLE_V2_SCHEMA_VERSION,
    DEFAULT_PRUNE_THRESHOLD_GEN4,
    GEN4_ACTIVATION_MECHANISM,
    GEN4_CONSUMER_ID,
    GEN4_ORGAN_ID,
    MAX_CAUSAL_SCARS,
    MAX_SLIM_CONTEXT_BYTES,
    CrucibleV2Harness,
    Gen4CanaryLeakError,
    HoldoutV2SealError,
    SlimTabletBonSolver,
    build_crucible_v2_corpus,
    compute_split_v2,
    run_lost_civ_canary_wipe_check,
    verify_holdout_v2_seal,
)
from fractalpus.octopus_ledger.emitter import (
    PROVENANCE_DRY_RUN,
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    VALID_PROVENANCES,
)


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=False))


def _load_text_file(raw_path: str | None, *, label: str) -> str:
    if not raw_path:
        return ""
    path = Path(raw_path)
    if not path.is_file():
        raise FileNotFoundError(f"{label} file not found: {path}")
    return path.read_text(encoding="utf-8")


def _load_scars_json(raw_path: str | None) -> list[Any]:
    if not raw_path:
        return []
    path = Path(raw_path)
    if not path.is_file():
        raise FileNotFoundError(f"scars JSON file not found: {path}")
    parsed = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict) and isinstance(parsed.get("scars"), list):
        return parsed["scars"]
    raise ValueError("scars JSON must be a list of scar objects/strings or {'scars': [...]}")


def _validate_provenance(raw: str | None) -> str:
    value = str(raw if raw is not None else PROVENANCE_SYNTHETIC).strip()
    if value not in VALID_PROVENANCES:
        allowed = ", ".join(VALID_PROVENANCES)
        raise ValueError(f"invalid provenance {value!r}; expected one of: {allowed}")
    return value


def _cmd_status(args: argparse.Namespace) -> int:
    corpus = build_crucible_v2_corpus()
    train_ids, holdout_ids = compute_split_v2(corpus)
    seal_ok = True
    seal_error: str | None = None
    seal_info: dict[str, Any]
    try:
        seal_info = verify_holdout_v2_seal()
    except HoldoutV2SealError as exc:
        seal_ok = False
        seal_error = str(exc)
        seal_info = {"verified": False, "error": seal_error}

    from fractalpus.crucibles.bus_scale_directory_crucible import (
        run_bus_scale_directory_crucible,
    )
    from fractalpus.crucibles.multi_project_stress import (
        run_multi_project_stress_crucible,
    )

    payload: dict[str, Any] = {
        "schema_version": CRUCIBLE_V2_SCHEMA_VERSION,
        "organ_id": GEN4_ORGAN_ID,
        "consumer_id": GEN4_CONSUMER_ID,
        "activation_mechanism": GEN4_ACTIVATION_MECHANISM,
        "max_slim_context_bytes": MAX_SLIM_CONTEXT_BYTES,
        "max_causal_scars": MAX_CAUSAL_SCARS,
        "default_prune_threshold": DEFAULT_PRUNE_THRESHOLD_GEN4,
        "corpus_size": len(corpus),
        "train_v2_size": len(train_ids),
        "holdout_v2_size": len(holdout_ids),
        "seal_status": "verified" if seal_ok else "mismatch",
        "seal": seal_info,
        "multi_project_stress_entry": run_multi_project_stress_crucible.__name__,
        "bus_scale_directory_entry": run_bus_scale_directory_crucible.__name__,
    }
    if seal_error is not None:
        payload["seal_error"] = seal_error

    if getattr(args, "json_out", False):
        _emit_json(payload)
    else:
        print(
            f"crucible-gen4 schema={CRUCIBLE_V2_SCHEMA_VERSION} "
            f"seal={payload['seal_status']} corpus={len(corpus)} "
            f"(train={len(train_ids)}/holdout={len(holdout_ids)}) "
            f"max_bytes={MAX_SLIM_CONTEXT_BYTES} max_scars={MAX_CAUSAL_SCARS} "
            f"organ={GEN4_ORGAN_ID} consumer={GEN4_CONSUMER_ID}"
        )
    return 0 if seal_ok else 2


def _cmd_solve(args: argparse.Namespace) -> int:
    task_prompt = str(getattr(args, "task", "") or "").strip()
    if not task_prompt:
        print("crucible-gen4 solve error: --task must be a non-empty prompt", file=sys.stderr)
        return 2

    try:
        raw_tablet = _load_text_file(getattr(args, "tablet_file", None), label="tablet")
        causal_scars = _load_scars_json(getattr(args, "scars_json", None))
        k_branches = int(getattr(args, "k_branches", 4))
        prune_threshold = float(getattr(args, "prune_threshold", DEFAULT_PRUNE_THRESHOLD_GEN4))
        seed = int(getattr(args, "seed", 42))
        provenance = _validate_provenance(getattr(args, "provenance", PROVENANCE_SYNTHETIC))
        if provenance == PROVENANCE_LIVE:
            print(
                "crucible-gen4 solve note: --provenance live_execution downgraded to synthetic_test "
                "because the offline built-in solver has no live caller runner/verifier attached.",
                file=sys.stderr,
            )

        solver = SlimTabletBonSolver(
            k_branches=k_branches,
            prune_threshold=prune_threshold,
            seed=seed,
        )
        result = solver.solve(
            task_prompt,
            raw_tablet=raw_tablet,
            causal_scars=causal_scars,
            k_branches=k_branches,
            prune_threshold=prune_threshold,
            seed=seed,
            provenance=provenance,
        )
    except (HoldoutV2SealError, Gen4CanaryLeakError, FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"crucible-gen4 solve error: {exc}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError, TypeError) as exc:
        print(f"crucible-gen4 solve error: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "json_out", False):
        _emit_json(result.to_dict())
    else:
        print(
            f"crucible-gen4 solve tournament={result.tournament_id} "
            f"winner={result.winner_branch_id or 'none'} "
            f"score={result.winning_score:.3f} "
            f"ctx_bytes={result.slim_context.emitted_bytes}/{MAX_SLIM_CONTEXT_BYTES} "
            f"steps={result.steps_executed}/{result.steps_budgeted} "
            f"saved={result.steps_saved} pruned={len(result.pruned_branch_ids)} "
            f"provenance={result.provenance}"
        )
    return 0


def _cmd_seal_check(args: argparse.Namespace) -> int:
    expected_seal = getattr(args, "expected_seal", None)
    run_canary = bool(getattr(args, "run_canary", False))

    try:
        seal_info = verify_holdout_v2_seal(expected_seal=expected_seal)
        payload: dict[str, Any] = {
            "schema_version": CRUCIBLE_V2_SCHEMA_VERSION,
            "seal_status": "verified",
            "seal": seal_info,
        }
        if run_canary:
            canary = run_lost_civ_canary_wipe_check()
            payload["canary_wipe"] = canary.to_dict()
    except (HoldoutV2SealError, Gen4CanaryLeakError, ValueError) as exc:
        if getattr(args, "json_out", False):
            _emit_json(
                {
                    "schema_version": CRUCIBLE_V2_SCHEMA_VERSION,
                    "seal_status": "failed",
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                }
            )
        else:
            print(f"crucible-gen4 seal-check error: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "json_out", False):
        _emit_json(payload)
    else:
        canary_msg = ""
        if run_canary:
            canary_msg = f" canary_passed={payload['canary_wipe']['passed']}"
        print(
            f"crucible-gen4 seal-check status=verified "
            f"schema={CRUCIBLE_V2_SCHEMA_VERSION}{canary_msg}"
        )
    return 0


def _cmd_ablate(args: argparse.Namespace) -> int:
    split = str(getattr(args, "split", "train_v2") or "train_v2").strip()
    if split not in ("train_v2", "holdout_v2"):
        print(
            f"crucible-gen4 ablate error: invalid --split {split!r}; expected train_v2 or holdout_v2",
            file=sys.stderr,
        )
        return 2

    expected_seal = getattr(args, "expected_seal", None)
    run_canary = not bool(getattr(args, "no_canary", False))

    try:
        k_branches = int(getattr(args, "k_branches", 4))
        seed = int(getattr(args, "seed", 42))
        harness = CrucibleV2Harness()
        report = harness.ablate(
            split=split,
            expected_seal=expected_seal,
            k_branches=k_branches,
            seed=seed,
            run_canary=run_canary,
            provenance=PROVENANCE_SYNTHETIC,
        )
    except (HoldoutV2SealError, Gen4CanaryLeakError, ValueError) as exc:
        if getattr(args, "json_out", False):
            _emit_json(
                {
                    "schema_version": CRUCIBLE_V2_SCHEMA_VERSION,
                    "split": split,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                }
            )
        else:
            print(f"crucible-gen4 ablate error: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "json_out", False):
        _emit_json(report)
    else:
        print(
            f"crucible-gen4 ablate split={report['split']} "
            f"clusters={report['cluster_count']} "
            f"schema={report['schema_version']}"
        )
        for arm_name, metrics in report.get("arms", {}).items():
            print(
                f"  arm={arm_name}: pass={metrics['passed']}/{metrics['total']} "
                f"({metrics['pass_rate']:.1%}) mean_bytes={metrics['mean_context_bytes']:.1f} "
                f"steps={metrics['steps_executed']} saved={metrics['steps_saved']}"
            )
    return 0


def _cmd_bus_scale(args: argparse.Namespace) -> int:
    from fractalpus.crucibles.bus_scale_directory_crucible import (
        run_bus_scale_directory_crucible,
    )

    try:
        result = run_bus_scale_directory_crucible(
            writer_processes=getattr(args, "writers", None),
            reader_processes=getattr(args, "readers", None),
            mutations_per_worker=int(getattr(args, "ops_per_worker", 8)),
            reads_per_worker=int(getattr(args, "reads_per_worker", 12)),
        )
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        if getattr(args, "json_out", False):
            _emit_json({"passed": False, "error_type": type(exc).__name__, "error": str(exc)})
        else:
            print(f"crucible-gen4 bus-scale error: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "json_out", False):
        _emit_json(result.to_dict())
    else:
        print(
            f"crucible-gen4 bus-scale passed={result.passed} "
            f"ops={result.total_operations} writers={result.writer_processes} "
            f"readers={result.reader_processes} corruption={result.corruption_count} "
            f"lost_updates={result.lost_updates_count} p50_ms={result.p50_ms:.2f} "
            f"p95_ms={result.p95_ms:.2f} max_ms={result.max_ms:.2f} "
            f"ops_per_sec={result.ops_per_sec:.2f}"
        )
    return 0 if result.passed else 2


def _cmd_goose_cockpit(args: argparse.Namespace) -> int:
    from fractalpus.crucibles.goose_cockpit_live_e2e_crucible import (
        run_goose_cockpit_live_e2e_crucible,
    )

    try:
        receipt = run_goose_cockpit_live_e2e_crucible(
            receipt_path=getattr(args, "receipt", None),
        )
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        if getattr(args, "json_out", False):
            _emit_json({"ok": False, "error_type": type(exc).__name__, "error": str(exc)})
        else:
            print(f"crucible-gen4 goose-cockpit error: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "json_out", False):
        _emit_json(receipt.to_dict())
    else:
        print(
            f"crucible-gen4 goose-cockpit ok={receipt.ok} "
            f"repos={receipt.repos_rendered} xss_neutralized={receipt.xss_neutralized} "
            f"cdn={receipt.external_cdn_tags} jargon_leaks={receipt.jargon_leaks} "
            f"xray_ok={receipt.xray_drilldown_ok} eta_8277_absent={receipt.eta_8277_absent}"
        )
    return 0 if receipt.ok else 2


def cmd_crucible_gen4(args: argparse.Namespace) -> int:
    sub = getattr(args, "crucible_gen4_subcommand", None) or "status"
    if sub == "status":
        return _cmd_status(args)
    if sub == "solve":
        return _cmd_solve(args)
    if sub == "seal-check":
        return _cmd_seal_check(args)
    if sub == "ablate":
        return _cmd_ablate(args)
    if sub == "bus-scale":
        return _cmd_bus_scale(args)
    if sub == "goose-cockpit":
        return _cmd_goose_cockpit(args)
    print(f"crucible-gen4 error: unknown subcommand {sub!r}", file=sys.stderr)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "crucible-gen4",
        help="Gen-4 slim-tablet BoN diversity solver and sealed #368-v2 crucible harness.",
    )
    sub = p.add_subparsers(dest="crucible_gen4_subcommand")

    p_status = sub.add_parser("status", help="Show Gen-4 Crucible v2 schema, seal, and limits status.")
    p_status.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON.")
    p_status.set_defaults(func=cmd_crucible_gen4)

    p_solve = sub.add_parser("solve", help="Run SlimTabletBonSolver on a task prompt and optional tablet/scars.")
    p_solve.add_argument("--task", required=True, help="Task prompt to solve.")
    p_solve.add_argument("--tablet-file", default=None, help="Optional path to raw tablet text file.")
    p_solve.add_argument("--scars-json", default=None, help="Optional path to JSON file listing causal scars.")
    p_solve.add_argument("--k-branches", type=int, default=4, help="Number of diverse speculative branches.")
    p_solve.add_argument(
        "--prune-threshold",
        type=float,
        default=DEFAULT_PRUNE_THRESHOLD_GEN4,
        help="Anytime-valid e-value threshold for pruning dominated branches.",
    )
    p_solve.add_argument("--seed", type=int, default=42, help="Deterministic tournament seed.")
    p_solve.add_argument(
        "--provenance",
        default=PROVENANCE_SYNTHETIC,
        choices=(PROVENANCE_LIVE, PROVENANCE_DRY_RUN, PROVENANCE_SYNTHETIC),
        help=(
            "Canonical provenance tag for DecisionEffectV1 emission. "
            "The offline built-in solver forces synthetic_test or dry_run and never emits "
            "live_execution without a live caller runner and verifier."
        ),
    )
    p_solve.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON.")
    p_solve.set_defaults(func=cmd_crucible_gen4)

    p_seal = sub.add_parser("seal-check", help="Verify holdout_v2 seal digest and optional canary wipe check.")
    p_seal.add_argument("--expected-seal", default=None, help="Expected HOLDOUT_V2_SEAL_SHA256 hex digest.")
    p_seal.add_argument("--run-canary", action="store_true", help="Run #365 lost-civilization canary wipe check.")
    p_seal.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON.")
    p_seal.set_defaults(func=cmd_crucible_gen4)

    p_ablate = sub.add_parser("ablate", help="Run matched ablation across #368-v2 split.")
    p_ablate.add_argument(
        "--split",
        default="train_v2",
        choices=("train_v2", "holdout_v2"),
        help="Split to evaluate (holdout_v2 requires --expected-seal).",
    )
    p_ablate.add_argument("--expected-seal", default=None, help="Expected seal digest (required for holdout_v2).")
    p_ablate.add_argument("--k-branches", type=int, default=4, help="Number of diverse branches for BoN/Gen4 arms.")
    p_ablate.add_argument("--seed", type=int, default=42, help="Deterministic seed.")
    p_ablate.add_argument("--no-canary", action="store_true", help="Skip #365 canary wipe check during ablation.")
    p_ablate.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON.")
    p_ablate.set_defaults(func=cmd_crucible_gen4)

    p_bus_scale = sub.add_parser(
        "bus-scale",
        help="Run concurrent multi-process bus-directory scale stress crucible.",
    )
    p_bus_scale.add_argument("--writers", type=int, default=None, help="Number of writer child processes.")
    p_bus_scale.add_argument("--readers", type=int, default=None, help="Number of reader child processes.")
    p_bus_scale.add_argument("--ops-per-worker", type=int, default=8, help="Mutations per writer process.")
    p_bus_scale.add_argument("--reads-per-worker", type=int, default=12, help="Iterations per reader process.")
    p_bus_scale.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON.")
    p_bus_scale.set_defaults(func=cmd_crucible_gen4)

    p_goose = sub.add_parser(
        "goose-cockpit",
        help="Run live multi-repo Goose cockpit E2E smoke crucible.",
    )
    p_goose.add_argument("--receipt", default=None, help="Optional path to write the atomic JSON receipt.")
    p_goose.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON.")
    p_goose.set_defaults(func=cmd_crucible_gen4)

    p.set_defaults(func=cmd_crucible_gen4)
    return p


COMMAND_SPEC = CommandSpec(
    name="crucible-gen4",
    help="Gen-4 slim-tablet BoN diversity solver and sealed #368-v2 crucible harness.",
    register_parser=register_parser,
    handler=cmd_crucible_gen4,
    group="verification",
)
