"""Cellular CLI command: ``fractalpus feature-bench``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.feature_bench.multi_commit_harness import (
    FeatureBenchSpec,
    build_demo_result,
    run_feature_bench,
)
from fractalpus.feature_bench.swe_lancer_economic_scorer import (
    EconomicTaskRecord,
    build_demo_economic_dataset,
    build_leaderboard,
    score_economic_records,
)


def _emit_feature_bench_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    provenance: str = "live_execution",
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    is_live_effective = bool(effective and provenance == "live_execution")
    organ_id = "fractalpus.feature_bench.cli"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if is_live_effective else "INVOKED",
        "provenance": provenance,
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": is_live_effective,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"feature_bench:{action}",
            invoked=True,
            effective=is_live_effective,
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
        )
    except Exception:
        return None


def _load_json_file(path_str: str, *, label: str) -> Any:
    path = Path(path_str)
    if not path.is_file():
        raise FileNotFoundError(f"{label} file not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_records_payload(payload: Any, *, label: str) -> list[EconomicTaskRecord]:
    if isinstance(payload, dict) and isinstance(payload.get("records"), list):
        raw_items = payload["records"]
    elif isinstance(payload, list):
        raw_items = payload
    else:
        raise ValueError(
            f"{label} must be a JSON list of record objects or {{'records': [...]}}"
        )
    records: list[EconomicTaskRecord] = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise ValueError(f"{label} entry at index {idx} must be a JSON object")
        records.append(EconomicTaskRecord.from_dict(item))
    return records


def _parse_runs_payload(
    payload: Any,
    *,
    label: str,
) -> dict[str, list[EconomicTaskRecord]] | list[EconomicTaskRecord]:
    if isinstance(payload, dict):
        runs: dict[str, list[EconomicTaskRecord]] = {}
        for system_id, raw_items in payload.items():
            if not isinstance(raw_items, list):
                raise ValueError(
                    f"{label}[{system_id!r}] must be a JSON list of record objects"
                )
            runs[str(system_id)] = [
                EconomicTaskRecord.from_dict(item)
                for item in raw_items
                if isinstance(item, dict)
            ]
            if len(runs[str(system_id)]) != len(raw_items):
                raise ValueError(
                    f"{label}[{system_id!r}] entries must all be JSON objects"
                )
        return runs
    if isinstance(payload, list):
        return _parse_records_payload(payload, label=label)
    raise ValueError(
        f"{label} must be a JSON object mapping system_id to record lists, "
        "or a flat JSON list of record objects"
    )


def _cmd_run(args: argparse.Namespace) -> int:
    is_demo = bool(getattr(args, "demo", False))
    try:
        if is_demo:
            result = build_demo_result()
        else:
            spec_path = getattr(args, "spec_json", None)
            base_ref = getattr(args, "base_ref", None)
            if not spec_path:
                raise ValueError("--spec-json is required unless --demo is set")
            if not base_ref:
                raise ValueError("--base-ref is required unless --demo is set")
            spec_data = _load_json_file(spec_path, label="spec")
            if not isinstance(spec_data, dict):
                raise ValueError("spec JSON must be an object")
            spec = FeatureBenchSpec.from_dict(spec_data)
            repo = str(getattr(args, "repo", ".") or ".")
            head_ref = str(getattr(args, "head_ref", "HEAD") or "HEAD")
            result = run_feature_bench(repo, base_ref, head_ref, spec)
    except Exception as exc:
        print(f"feature-bench run error: {exc}", file=sys.stderr)
        return 2

    _emit_feature_bench_decision_effect(
        action="run",
        consumer_id="fractalpus.feature_bench.cli.run",
        activation_mechanism="cli:fractalpus feature-bench run",
        before=result.base_ref,
        after=result.receipt_sha256[:12],
        receipt_id=result.receipt_sha256,
        effective=bool(result.overall_passed),
        provenance="synthetic_test" if is_demo else "live_execution",
        detail={
            "task_id": result.task_id,
            "demo": is_demo,
            "overall_passed": result.overall_passed,
            "overall_score": result.overall_score,
            "total_commits": result.total_commits,
            "green_commits": result.green_commits,
            "duration_ms": result.duration_ms,
        },
    )

    if getattr(args, "json_out", False):
        print(json.dumps(result.to_dict(), indent=2))
    else:
        status = "PASS" if result.overall_passed else "FAIL"
        print(
            f"FeatureBench [{status}] task={result.task_id} "
            f"score={result.overall_score:.3f} "
            f"commits={result.green_commits}/{result.total_commits} "
            f"bisect={result.bisection_greenness:.3f} "
            f"compat={result.backward_compat_ok} "
            f"api={result.api_contract_ok} "
            f"holdout={result.holdout_ok} "
            f"rotate={result.rotation_decision.should_rotate} "
            f"receipt={result.receipt_sha256[:16]}"
        )

    if is_demo:
        return 0
    return 0 if result.overall_passed else 1


def _cmd_score_roi(args: argparse.Namespace) -> int:
    is_demo = bool(getattr(args, "demo", False))
    try:
        if is_demo:
            records_by_system, baseline_records = build_demo_economic_dataset()
            primary_id = (
                "fractalpus-swarm"
                if "fractalpus-swarm" in records_by_system
                else next(iter(records_by_system))
            )
            records = records_by_system[primary_id]
            report = score_economic_records(
                records,
                baseline_records=baseline_records,
                system_id=primary_id,
            )
        else:
            records_path = getattr(args, "records_json", None)
            if not records_path:
                raise ValueError("--records-json is required unless --demo is set")
            records = _parse_records_payload(
                _load_json_file(records_path, label="records"),
                label="records",
            )
            baseline_records: list[EconomicTaskRecord] | None = None
            baseline_path = getattr(args, "baseline_json", None)
            if baseline_path:
                baseline_records = _parse_records_payload(
                    _load_json_file(baseline_path, label="baseline"),
                    label="baseline",
                )
            report = score_economic_records(records, baseline_records=baseline_records)
    except Exception as exc:
        print(f"feature-bench score-roi error: {exc}", file=sys.stderr)
        return 2

    e_val = report.dominance.e_value if report.dominance is not None else None
    dominant = report.dominance.dominant if report.dominance is not None else False
    _emit_feature_bench_decision_effect(
        action="score-roi",
        consumer_id="fractalpus.feature_bench.cli.score_roi",
        activation_mechanism="cli:fractalpus feature-bench score-roi",
        before=f"tasks={report.task_count}",
        after=f"net_roi={report.net_economic_roi_usd:.2f}",
        receipt_id=f"score-roi:{report.system_id}:{report.task_count}",
        effective=True,
        provenance="synthetic_test" if is_demo else "live_execution",
        detail={
            "system_id": report.system_id,
            "demo": is_demo,
            "task_count": report.task_count,
            "net_economic_roi_usd": report.net_economic_roi_usd,
            "e_value": e_val,
            "dominant": dominant,
        },
    )

    if getattr(args, "json_out", False):
        print(json.dumps(report.to_dict(), indent=2))
    else:
        dom_str = (
            f"e_value={report.dominance.e_value:.3f} dominant={report.dominance.dominant}"
            if report.dominance is not None
            else "e_value=n/a"
        )
        print(
            f"SWE-Lancer ROI system={report.system_id} "
            f"tasks={report.passed_count}/{report.task_count} "
            f"net_roi=${report.net_economic_roi_usd:.2f} "
            f"vpd={report.value_per_dollar:.3f} "
            f"sharpe={report.sharpe_ratio:.3f} "
            f"pf={report.profit_factor:.3f} "
            f"{dom_str}"
        )

    return 0


def _cmd_leaderboard(args: argparse.Namespace) -> int:
    is_demo = bool(getattr(args, "demo", False))
    try:
        if is_demo:
            records_by_system, baseline_records = build_demo_economic_dataset()
            baseline_system_id = getattr(args, "baseline_system", None)
            if baseline_system_id:
                entries = build_leaderboard(
                    records_by_system,
                    baseline_system_id=baseline_system_id,
                )
            else:
                entries = build_leaderboard(
                    records_by_system,
                    baseline_records=baseline_records,
                )
        else:
            runs_path = getattr(args, "runs_json", None)
            if not runs_path:
                raise ValueError("--runs-json is required unless --demo is set")
            runs_data = _parse_runs_payload(
                _load_json_file(runs_path, label="runs"),
                label="runs",
            )
            baseline_system_id = getattr(args, "baseline_system", None)
            entries = build_leaderboard(
                runs_data,
                baseline_system_id=baseline_system_id,
            )
    except Exception as exc:
        print(f"feature-bench leaderboard error: {exc}", file=sys.stderr)
        return 2

    leader = entries[0] if entries else None
    _emit_feature_bench_decision_effect(
        action="leaderboard",
        consumer_id="fractalpus.feature_bench.cli.leaderboard",
        activation_mechanism="cli:fractalpus feature-bench leaderboard",
        before=f"systems={len(entries)}",
        after=f"leader={leader.system_id}" if leader else "leader=none",
        receipt_id=f"leaderboard:{len(entries)}:{leader.system_id if leader else 'none'}",
        effective=True,
        provenance="synthetic_test" if is_demo else "live_execution",
        detail={
            "demo": is_demo,
            "system_count": len(entries),
            "leader": leader.system_id if leader else None,
        },
    )

    if getattr(args, "json_out", False):
        print(json.dumps({"entries": [e.to_dict() for e in entries]}, indent=2))
    else:
        for entry in entries:
            e_str = (
                f"{entry.e_value_vs_baseline:.3f}"
                if entry.e_value_vs_baseline is not None
                else "n/a"
            )
            print(
                f"#{entry.rank} {entry.system_id}: "
                f"net_roi=${entry.net_economic_roi_usd:.2f} "
                f"vpd={entry.value_per_dollar:.3f} "
                f"sharpe={entry.sharpe_ratio:.3f} "
                f"pf={entry.profit_factor:.3f} "
                f"pass={entry.pass_rate:.1%} "
                f"e={e_str} dominant={entry.dominant_vs_baseline}"
            )

    return 0


def cmd_feature_bench(args: argparse.Namespace) -> int:
    sub = getattr(args, "feature_bench_subcommand", None)
    if sub == "run":
        return _cmd_run(args)
    if sub == "score-roi":
        return _cmd_score_roi(args)
    if sub == "leaderboard":
        return _cmd_leaderboard(args)
    print(
        "feature-bench error: specify a subcommand (run, score-roi, leaderboard)",
        file=sys.stderr,
    )
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "feature-bench",
        help="FeatureBench multi-commit synthesis harness & SWE-Lancer economic-value frontier scorer.",
    )
    sub = p.add_subparsers(dest="feature_bench_subcommand")

    p_run = sub.add_parser(
        "run",
        help="Run the FeatureBench multi-commit synthesis harness.",
    )
    p_run.add_argument("--repo", default=".", help="Path to git repository.")
    p_run.add_argument("--base-ref", default=None, help="Git base ref for commit range.")
    p_run.add_argument("--head-ref", default="HEAD", help="Git head ref.")
    p_run.add_argument("--spec-json", default=None, help="Path to FeatureBenchSpec JSON file.")
    p_run.add_argument("--demo", action="store_true", help="Run built-in demo 3-commit benchmark.")
    p_run.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON output.")
    p_run.set_defaults(func=cmd_feature_bench)

    p_score = sub.add_parser(
        "score-roi",
        help="Score SWE-Lancer economic ROI and optional paired anytime e-value.",
    )
    p_score.add_argument(
        "--records-json",
        default=None,
        help="Path to JSON file containing a list of record dicts or {'records': [...]}.",
    )
    p_score.add_argument(
        "--baseline-json",
        default=None,
        help="Optional path to baseline records JSON file.",
    )
    p_score.add_argument("--demo", action="store_true", help="Score built-in demo economic dataset.")
    p_score.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON output.")
    p_score.set_defaults(func=cmd_feature_bench)

    p_lb = sub.add_parser(
        "leaderboard",
        help="Build an economic-value leaderboard across candidate systems.",
    )
    p_lb.add_argument(
        "--runs-json",
        default=None,
        help="Path to JSON file containing {'system_id': [...]} or flat list of records.",
    )
    p_lb.add_argument(
        "--baseline-system",
        default=None,
        help="Optional system_id to use as dominance baseline.",
    )
    p_lb.add_argument("--demo", action="store_true", help="Build leaderboard from built-in demo dataset.")
    p_lb.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON output.")
    p_lb.set_defaults(func=cmd_feature_bench)

    p.set_defaults(func=cmd_feature_bench)
    return p


COMMAND_SPEC = CommandSpec(
    name="feature-bench",
    help="FeatureBench multi-commit synthesis harness & SWE-Lancer economic-value frontier scorer.",
    register_parser=register_parser,
    handler=cmd_feature_bench,
    group="verification",
)
