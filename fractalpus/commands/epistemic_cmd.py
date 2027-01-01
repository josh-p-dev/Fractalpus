"""Cellular CLI command: ``fractalpus epistemic`` (Rev-51 epistemic verification organs)."""

from __future__ import annotations

import argparse
import json
import math
import sys
import tempfile
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_UNIFIED_HELP = """\
usage: fractalpus epistemic <subcommand> [options]

Executable epistemic verification and collective-intelligence organs (Rev-51).

subcommands:
  tablets     Run <5ms C5 Executable Arrival Tablets against target files.
  null-work   Run the Null-Work Counterexample Gate against SmartScriptRuntime.
  radar       Inspect, match, or probe the Stigmergic Capability Radar.
  reopen      Inspect or probe the Decision Reopen-Trigger Registry.
  p3          Inspect, evaluate, or probe the Prediction P3 A/B trial harness.
  crucible    Inspect or calibrate the 5-arm generational crucible judge suite.
  tournament    Run or inspect speculative policy replay and blind decomposition.
  extinction    Evaluate belief records with the BeliefExtinctionTracker.
  scar-to-gate  Cluster recurring scars and synthesize ROI-ranked CI gate proposals.
  trace-validate  Validate a trace-v1 6-tuple epistemic capability chain NDJSON log.

Run `fractalpus epistemic <subcommand> --help` for subcommand options.
"""


def _repo_root() -> Path:
    cwd = Path.cwd().resolve()
    return next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), cwd)


def _repo_path(raw: str, *, base: Path | None = None) -> Path:
    root = _repo_root()
    path = Path(raw)
    if not raw or ".." in path.parts:
        raise argparse.ArgumentTypeError(f"expected a repository path without traversal: {raw!r}")
    try:
        resolved = ((base or Path.cwd()) / path).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"cannot resolve {raw!r}: {exc}") from exc
    if not resolved.is_relative_to(root):
        raise argparse.ArgumentTypeError(f"path outside repository: {raw!r}")
    return resolved


def _lane_file(raw: str) -> str:
    # Radar globs match repository-relative names.
    return _repo_path(raw).relative_to(_repo_root()).as_posix()


def _timestamp(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("expected finite, nonnegative seconds")
    return value


def _to_jsonable(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _to_jsonable(value.to_dict())
    if is_dataclass(value) and not isinstance(value, type):
        return {k: _to_jsonable(v) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_to_jsonable(v) for v in value]
    return str(value)


def _emit(payload: Any, *, as_json: bool, summary: str) -> None:
    if as_json:
        print(json.dumps(_to_jsonable(payload), indent=2, sort_keys=True))
    else:
        print(summary)


def _cmd_tablets(argv: list[str]) -> int:
    from fractalpus.epistemic import arrival_tablets

    args = arrival_tablets.build_parser().parse_args(argv)
    args.repo_root = _repo_path(args.repo_root)
    if not args.repo_root.is_dir():
        raise argparse.ArgumentTypeError("--repo-root must be an existing directory")
    if args.files is not None:
        args.files = [_repo_path(f, base=args.repo_root) for f in args.files]
    if args.stats_path is not None:
        args.stats_path = _repo_path(args.stats_path)
    return arrival_tablets.run_cli(args)


def _cmd_null_work(argv: list[str]) -> int:
    from fractalpus.epistemic import null_work_probe

    args = null_work_probe.build_parser().parse_args(argv)
    if args.work_dir is not None:
        args.work_dir = _repo_path(args.work_dir)
    return null_work_probe.run_cli(args)


def _cmd_radar(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus epistemic radar",
        description="Inspect, match, or probe the Stigmergic Capability Radar.",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="list",
        choices=("list", "match", "probe"),
        help="Radar action (default: list).",
    )
    parser.add_argument(
        "--store",
        type=_repo_path,
        default=".ops/capability_radar.jsonl",
        help="Path to capability radar JSONL store.",
    )
    parser.add_argument("--lane-id", default="cli", help="Lane ID for match action.")
    parser.add_argument("--file", dest="files", type=_lane_file, action="append", default=[], help="Open file path.")
    parser.add_argument("--domain", dest="domains", action="append", default=[], help="Open domain.")
    parser.add_argument("--tag", dest="tags", action="append", default=[], help="Abstraction tag.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    from fractalpus.epistemic import capability_radar

    if args.action == "probe":
        with tempfile.TemporaryDirectory(prefix="epistemic_radar_probe_") as tmp:
            result = capability_radar.run_null_work_falsification_probe(Path(tmp))
        passed = bool(result.get("passed"))
        _emit(
            result,
            as_json=args.json,
            summary=f"[epistemic radar probe] passed={passed} effective_count={result.get('effective_count')}",
        )
        return 0 if passed else 1

    radar = capability_radar.CapabilityRadar(Path(args.store))
    if args.action == "match":
        lane = capability_radar.ActiveLaneContext(
            lane_id=args.lane_id,
            open_files=tuple(args.files),
            open_domains=tuple(args.domains),
            abstraction_tags=tuple(args.tags),
        )
        pings, elapsed_ms = radar.match_lane(lane)
        payload = {"lane_id": args.lane_id, "elapsed_ms": round(elapsed_ms, 4), "pings": pings}
        _emit(
            payload,
            as_json=args.json,
            summary=f"[epistemic radar match] lane={args.lane_id} pings={len(pings)} elapsed_ms={elapsed_ms:.3f}",
        )
        return 0

    cards = radar.list_cards()
    payload = {"store": args.store, "count": len(cards), "cards": cards}
    _emit(
        payload,
        as_json=args.json,
        summary=f"[epistemic radar list] store={args.store} count={len(cards)}",
    )
    return 0


def _cmd_reopen(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus epistemic reopen",
        description="Inspect or probe the Decision Reopen-Trigger Registry.",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="list",
        choices=("list", "open", "challenges", "probe"),
        help="Reopen registry action (default: list).",
    )
    parser.add_argument(
        "--store",
        type=_repo_path,
        default=".ops/reopen_triggers.jsonl",
        help="Path to reopen triggers JSONL store.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    from fractalpus.epistemic import reopen_triggers

    if args.action == "probe":
        with tempfile.TemporaryDirectory(prefix="epistemic_reopen_probe_") as tmp:
            result = reopen_triggers.run_null_work_falsification_probe(Path(tmp))
        passed = bool(result.get("passed"))
        _emit(
            result,
            as_json=args.json,
            summary=f"[epistemic reopen probe] passed={passed} effective_count={result.get('effective_count')}",
        )
        return 0 if passed else 1

    registry = reopen_triggers.ReopenTriggerRegistry(Path(args.store))
    if args.action == "open":
        items = registry.list_open()
    elif args.action == "challenges":
        items = registry.list_challenges()
    else:
        items = registry.list_all()
    payload = {"store": args.store, "action": args.action, "count": len(items), "items": items}
    _emit(
        payload,
        as_json=args.json,
        summary=f"[epistemic reopen {args.action}] store={args.store} count={len(items)}",
    )
    return 0


def _cmd_p3(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus epistemic p3",
        description="Inspect, evaluate, or probe the Prediction P3 A/B trial harness.",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="evaluate",
        choices=("status", "evaluate", "probe"),
        help="P3 harness action (default: evaluate).",
    )
    parser.add_argument(
        "--ledger",
        type=_repo_path,
        default=".ops/p3_trial_ledger.jsonl",
        help="Path to P3 trial ledger JSONL.",
    )
    parser.add_argument("--min-n", type=int, default=10, help="Minimum samples per arm.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    from fractalpus.epistemic import p3_trial_harness

    if args.action == "probe":
        with tempfile.TemporaryDirectory(prefix="epistemic_p3_probe_") as tmp:
            result = p3_trial_harness.run_null_work_falsification_probe(Path(tmp))
        passed = bool(result.get("passed"))
        _emit(
            result,
            as_json=args.json,
            summary=f"[epistemic p3 probe] passed={passed} effective_count={result.get('effective_count')}",
        )
        return 0 if passed else 1

    harness = p3_trial_harness.P3TrialHarness(Path(args.ledger))
    if args.action == "status":
        payload = {
            "ledger": args.ledger,
            "arms": list(p3_trial_harness.ARMS),
            "assignments": len(harness.list_assignments()),
            "outcomes": len(harness.list_outcomes()),
        }
        _emit(
            payload,
            as_json=args.json,
            summary=(
                f"[epistemic p3 status] assignments={payload['assignments']} "
                f"outcomes={payload['outcomes']}"
            ),
        )
        return 0

    verdict = harness.evaluate_p3(min_n_per_arm=args.min_n)
    _emit(
        verdict,
        as_json=args.json,
        summary=(
            f"[epistemic p3 evaluate] verdict={verdict.verdict} "
            f"effective_total={verdict.effective_total} min_n={verdict.min_n_per_arm}"
        ),
    )
    return 0


def _cmd_crucible(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus epistemic crucible",
        description="Inspect or calibrate the 5-arm generational crucible judge suite.",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=("status", "calibrate"),
        help="Crucible action (default: status).",
    )
    parser.add_argument("--nonce", default="cli-calibration-nonce", help="Trial nonce.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    from fractalpus.epistemic import gen_crucible

    started_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    specimens = gen_crucible.default_calibration_suite(args.nonce, started_utc)
    if args.action == "status":
        payload = {
            "gen0_version": gen_crucible.GEN0_VERSION,
            "gen0_commit": gen_crucible.GEN0_COMMIT,
            "arms": [arm.value for arm in gen_crucible.ArmId],
            "mandatory_categories": sorted(gen_crucible.MANDATORY_SPECIMEN_CATEGORIES),
            "calibration_specimens": len(specimens),
            "components": [
                "five_arm_runner",
                "judge_qualifier",
                "lost_civ_canary",
                "niche_archive",
                "step8_ablation",
            ],
        }
        _emit(
            payload,
            as_json=args.json,
            summary=(
                f"[epistemic crucible status] arms={len(payload['arms'])} "
                f"gen0={payload['gen0_version']} specimens={len(specimens)}"
            ),
        )
        return 0

    qualifier = gen_crucible.JudgeQualifier()
    report = qualifier.qualify(
        gen_crucible.ReferenceStrictJudge(),
        judge_id="reference-strict",
        specimens=specimens,
        fail_closed=False,
    )
    _emit(
        report,
        as_json=args.json,
        summary=(
            f"[epistemic crucible calibrate] judge=reference-strict "
            f"qualified={report.qualified} specimens={len(specimens)}"
        ),
    )
    return 0 if report.qualified else 1


def _cmd_tournament(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus epistemic tournament",
        description="Inspect or run policy tournament replay and blind decomposition checks.",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=("status", "replay", "blind-check"),
        help="Tournament action (default: status).",
    )
    parser.add_argument(
        "--events",
        type=_repo_path,
        default=None,
        help="Optional JSON file containing OrgEvent records for replay.",
    )
    parser.add_argument(
        "--escalation-threshold",
        type=int,
        default=20,
        help="File escalation threshold for FlatLeaseDAGPolicy.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    from fractalpus.epistemic import policy_tournament
    from fractalpus.epistemic.policy_tournament import (
        blind_decomp_protocol,
        event_replay,
        flat_lease_challenger,
    )

    if args.action == "status":
        payload = {
            "null_baseline": event_replay.NULL_BASELINE_NAME,
            "strict_four_tier": flat_lease_challenger.STRICT_FOUR_TIER_NAME,
            "flat_lease_dag": flat_lease_challenger.FLAT_LEASE_DAG_NAME,
            "valid_event_types": sorted(event_replay.VALID_EVENT_TYPES),
            "forbidden_actions": sorted(event_replay.BUCKET_A_FORBIDDEN_ACTIONS),
            "modules": [
                "event_replay",
                "flat_lease_challenger",
                "blind_decomp_protocol",
                "extinction_tracker",
            ],
        }
        _emit(
            payload,
            as_json=args.json,
            summary=(
                f"[epistemic tournament status] event_types={len(payload['valid_event_types'])} "
                f"modules={len(payload['modules'])}"
            ),
        )
        return 0

    if args.action == "blind-check":
        payload = {
            "protocol": blind_decomp_protocol.BlindDecompProtocol.__name__,
            "seal_leak_error": blind_decomp_protocol.SealLeakError.__name__,
            "exports": sorted(policy_tournament.__all__),
        }
        _emit(
            payload,
            as_json=args.json,
            summary=f"[epistemic tournament blind-check] protocol=BlindDecompProtocol exports={len(payload['exports'])}",
        )
        return 0

    events: list[event_replay.OrgEvent] = []
    if args.events:
        raw = json.loads(Path(args.events).read_text(encoding="utf-8-sig"))
        for item in raw:
            events.append(event_replay.OrgEvent(**item))
    proposal = flat_lease_challenger.evaluate_flat_lease_challenge(
        events,
        file_escalation_threshold=args.escalation_threshold,
    )
    _emit(
        proposal,
        as_json=args.json,
        summary=(
            f"[epistemic tournament replay] events={len(events)} "
            f"approved={proposal.approved_for_adoption} champion={proposal.champion_policy}"
        ),
    )
    return 0


def _cmd_extinction(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus epistemic extinction",
        description="Evaluate belief records with the BeliefExtinctionTracker.",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="evaluate",
        choices=("evaluate",),
        help="Extinction tracker action (default: evaluate).",
    )
    parser.add_argument(
        "--beliefs",
        type=_repo_path,
        default=None,
        help="Optional JSON file containing BeliefRecord objects.",
    )
    parser.add_argument("--now-s", type=_timestamp, default=86400.0, help="Evaluation timestamp (seconds).")
    parser.add_argument(
        "--min-exposure-trials",
        type=int,
        default=5,
        help="Minimum randomized zero-hit exposure trials.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    from fractalpus.epistemic.policy_tournament import extinction_tracker

    beliefs: list[extinction_tracker.BeliefRecord] = []
    if args.beliefs:
        raw = json.loads(Path(args.beliefs).read_text(encoding="utf-8-sig"))
        for item in raw:
            beliefs.append(extinction_tracker.BeliefRecord(**item))

    tracker = extinction_tracker.BeliefExtinctionTracker(
        min_exposure_trials=args.min_exposure_trials
    )
    report = tracker.evaluate(beliefs, now_s=args.now_s)
    _emit(
        report,
        as_json=args.json,
        summary=(
            f"[epistemic extinction evaluate] total={len(beliefs)} "
            f"compost_now={len(report.compost_now_ids)}"
        ),
    )
    return 0


def _cmd_scar_to_gate(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus epistemic scar-to-gate",
        description="Cluster recurring scars and synthesize ROI-ranked CI gate proposals.",
    )
    parser.add_argument(
        "--input",
        type=_repo_path,
        default=None,
        help="Optional JSON, JSONL, or text file containing scar records.",
    )
    parser.add_argument(
        "--min-hits",
        type=int,
        default=1,
        help="Minimum cumulative hits per failure family to promote a gate proposal.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    from fractalpus.epistemic import scar_to_gate_synthesizer

    scars: list[scar_to_gate_synthesizer.ScarRecord] = []
    if args.input is not None:
        scars = scar_to_gate_synthesizer.load_scars_from_path(Path(args.input))
    else:
        default_store = _repo_root() / ".ops" / "scars.jsonl"
        if default_store.is_file():
            scars = scar_to_gate_synthesizer.load_scars_from_path(default_store)

    report = scar_to_gate_synthesizer.synthesize_scar_to_gate_proposals(
        scars,
        min_hits=args.min_hits,
    )
    _emit(
        report,
        as_json=args.json,
        summary=report.to_markdown(),
    )
    return 0


def _cmd_trace_validate(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus epistemic trace-validate",
        description="Validate a trace-v1 6-tuple epistemic capability chain NDJSON log.",
    )
    parser.add_argument(
        "path",
        type=_repo_path,
        help="Repository path to the trace-v1 NDJSON file to validate.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    from fractalpus.epistemic import capability_chain_trace

    result = capability_chain_trace.validate_trace_chain(Path(args.path))
    summary = (
        f"OK: {result.records_validated} records validated"
        if result.ok
        else f"FAIL: {result.error or 'trace validation failed'}"
    )
    _emit(result, as_json=args.json, summary=summary)
    return 0 if result.ok else 1


_SUBCOMMAND_HANDLERS = {
    "tablets": _cmd_tablets,
    "null-work": _cmd_null_work,
    "radar": _cmd_radar,
    "reopen": _cmd_reopen,
    "p3": _cmd_p3,
    "crucible": _cmd_crucible,
    "tournament": _cmd_tournament,
    "extinction": _cmd_extinction,
    "scar-to-gate": _cmd_scar_to_gate,
    "trace-validate": _cmd_trace_validate,
}


def _dispatch_epistemic(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help"):
        print(_UNIFIED_HELP, end="")
        return 0
    subcmd = forwarded[0]
    handler = _SUBCOMMAND_HANDLERS.get(subcmd)
    if handler is None:
        print(f"Unknown epistemic subcommand: {subcmd!r}\n{_UNIFIED_HELP}", end="")
        return 2
    try:
        return int(handler(forwarded[1:]))
    except (argparse.ArgumentTypeError, OSError, ValueError, OverflowError) as exc:
        argparse.ArgumentParser(prog=f"fractalpus epistemic {subcmd}").error(str(exc))


def cmd_epistemic(args: argparse.Namespace) -> int:
    return _dispatch_epistemic(list(getattr(args, "epistemic_args", []) or []))


def main(argv: list[str] | None = None) -> int:
    return _dispatch_epistemic(list(sys.argv[1:] if argv is None else argv))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_epistemic = subparsers.add_parser(
        "epistemic",
        add_help=False,
        help="Executable epistemic verification and collective-intelligence organs.",
    )
    p_epistemic.add_argument("epistemic_args", nargs=argparse.REMAINDER)
    p_epistemic.set_defaults(func=cmd_epistemic)
    return p_epistemic


COMMAND_SPEC = CommandSpec(
    name="epistemic",
    help="Executable epistemic verification and collective-intelligence organs.",
    register_parser=register_parser,
    handler=cmd_epistemic,
    passthrough=True,
    dispatch=_dispatch_epistemic,
    group="diagnostics",
)
