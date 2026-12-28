"""Cellular CLI command: ``fractalpus gh-cerebellum``.

Provides ``status``, ``record-demo``, ``distill``, and ``replay`` subcommands
for the live Procedural Cerebellum Trajectory Recorder & <50ms Self-Healing
SmartScript Distiller daemon without modifying ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for key, value in payload.items():
            print(f"{key}: {value}")


def _build_demo_executor(*, simulate_drift: bool = False):
    drifted_once = {"done": False}

    def _exec(step, inputs, outputs):
        if step.modality == "browser":
            expected_hash = (
                step.browser_anchor.pixel_hash_anchor
                if step.browser_anchor is not None
                else "a1b2c3d4e5f60708"
            )
            if simulate_drift and not drifted_once["done"]:
                drifted_once["done"] = True
                return {
                    "ok": True,
                    "observed_url": step.browser_anchor.url_pattern if step.browser_anchor else "http://localhost:3000/items",
                    "observed_pixel_hash": "ffffffffffffffff",
                    "outputs": {"page_loaded": True},
                }
            return {
                "ok": True,
                "observed_url": step.browser_anchor.url_pattern if step.browser_anchor else "http://localhost:3000/items",
                "observed_pixel_hash": expected_hash,
                "outputs": {"page_loaded": True},
            }
        return {
            "ok": True,
            "exit_code": 0,
            "stdout": "status=ok",
            "outputs": {"status": "ok"},
        }

    return _exec


def _cmd_status(args: argparse.Namespace) -> int:
    from fractalpus.cul.cerebellum_daemon import CerebellumDistillerDaemon

    daemon = CerebellumDistillerDaemon(state_dir=args.state_dir)
    _emit(daemon.status(), as_json=bool(args.json))
    return 0


def _cmd_record_demo(args: argparse.Namespace) -> int:
    from fractalpus.cul.cerebellum_daemon import LiveTrajectoryRecorder
    from fractalpus.smartscripts.trajectory_cerebellum import BrowserAnchor, CliAnchor

    recorder = LiveTrajectoryRecorder(state_dir=args.state_dir)
    recorded_ids: list[str] = []
    repeats = max(1, int(args.repeats))
    workflow = str(args.workflow)

    for idx in range(repeats):
        query_val = f"item-{idx + 1}"
        tid = recorder.start_trajectory(
            workflow,
            inputs={"query": query_val},
            provenance="live_execution",
            source_tier="system2_llm",
        )
        recorder.record_step(
            tid,
            modality="browser",
            action="navigate",
            params={"url": f"http://localhost:3000/search?q={query_val}"},
            browser_anchor=BrowserAnchor(
                url_pattern=f"http://localhost:3000/search?q={query_val}",
                css_selector="#search-results",
                ax_role="region",
                ax_name="Search Results",
                pixel_hash_anchor="a1b2c3d4e5f60708",
                max_pixel_hamming=4,
            ),
            expected_outputs={"page_loaded": True},
            outputs={"page_loaded": True},
        )
        recorder.record_step(
            tid,
            modality="cli",
            action="exec",
            params={"command": "echo status=ok"},
            cli_anchor=CliAnchor(
                argv=["echo", "status=ok"],
                expected_exit_code=0,
                stdout_contains="status=ok",
            ),
            expected_outputs={"status": "ok"},
            outputs={"status": "ok"},
        )
        traj = recorder.finish_trajectory(tid, outputs={"status": "ok"}, verified=True)
        recorded_ids.append(traj.trajectory_id)

    payload = {
        "ok": True,
        "workflow": workflow,
        "recorded_count": len(recorded_ids),
        "trajectory_ids": recorded_ids,
        "log_path": str(recorder.log_path),
    }
    _emit(payload, as_json=bool(args.json))
    return 0


def _cmd_distill(args: argparse.Namespace) -> int:
    from fractalpus.cul.cerebellum_daemon import CerebellumDistillerDaemon

    daemon = CerebellumDistillerDaemon(
        state_dir=args.state_dir,
        min_support=int(args.min_support),
    )
    report = daemon.run_distillation_cycle()
    payload = report.to_dict()
    payload["ok"] = len(report.compile_errors) == 0
    _emit(payload, as_json=bool(args.json))
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    from fractalpus.cul.cerebellum_daemon import PlaybookStore, SelfHealingReplayRunner

    state_dir = Path(args.state_dir) if args.state_dir else None
    store_dir = (state_dir / "playbooks") if state_dir is not None else (Path(".ops") / "cerebellum" / "playbooks")
    store = PlaybookStore(store_dir)
    runner = SelfHealingReplayRunner(store=store)

    inputs: dict[str, Any] = {}
    if args.inputs:
        parsed = json.loads(args.inputs)
        if not isinstance(parsed, dict):
            raise ValueError("--inputs must decode to a JSON object")
        inputs = parsed

    receipt = runner.replay(
        str(args.playbook_id),
        inputs,
        step_executor=_build_demo_executor(simulate_drift=bool(args.simulate_drift)),
        auto_heal=not bool(args.no_heal),
    )
    _emit(receipt.to_dict(), as_json=bool(args.json))
    return 0 if receipt.verified else 1


def _cmd_ledger(args: argparse.Namespace) -> int:
    from fractalpus.cerebellum.evolution_ledger import EvolutionLedger

    state_dir = Path(args.state_dir) if args.state_dir else (Path(".ops") / "cerebellum")
    ledger = EvolutionLedger(ledger_path=state_dir / "evolution_ledger.jsonl")
    chain_ok, errors = ledger.verify_chain()
    payload: dict[str, Any] = {
        "ok": chain_ok,
        "ledger_path": str(ledger.ledger_path),
        "chain_valid": chain_ok,
        "errors": errors,
        "summary": ledger.summary(),
    }
    if getattr(args, "pack_id", None):
        payload["entries"] = [e.to_dict() for e in ledger.read_entries(pack_id=str(args.pack_id))]
    _emit(payload, as_json=bool(args.json))
    return 0 if chain_ok else 1


def cmd_gh_cerebellum(args: argparse.Namespace) -> int:
    handler = getattr(args, "cerebellum_func", None)
    if handler is None:
        return _cmd_status(args)
    return int(handler(args))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-cerebellum",
        help="Live Procedural Cerebellum trajectory recorder & <50ms self-healing distiller.",
    )
    p.add_argument("--state-dir", default=None, help="Private state directory (default: .ops/cerebellum).")
    p.add_argument("--json", action="store_true", help="Emit JSON output.")
    p.set_defaults(func=cmd_gh_cerebellum, cerebellum_func=_cmd_status)

    sub = p.add_subparsers(dest="cerebellum_command")

    p_status = sub.add_parser("status", help="Show daemon state and registered playbooks.")
    p_status.add_argument("--state-dir", default=argparse.SUPPRESS, help="Private state directory.")
    p_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")
    p_status.set_defaults(func=cmd_gh_cerebellum, cerebellum_func=_cmd_status)

    p_rec = sub.add_parser("record-demo", help="Record synthetic recurring local demo trajectories.")
    p_rec.add_argument("--state-dir", default=argparse.SUPPRESS, help="Private state directory.")
    p_rec.add_argument("--workflow", default="demo_search_verify", help="Workflow name.")
    p_rec.add_argument("--repeats", type=int, default=2, help="Number of recurring trajectories to record.")
    p_rec.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")
    p_rec.set_defaults(func=cmd_gh_cerebellum, cerebellum_func=_cmd_record_demo)

    p_distill = sub.add_parser("distill", help="Run one distillation cycle to compile recurring motifs.")
    p_distill.add_argument("--state-dir", default=argparse.SUPPRESS, help="Private state directory.")
    p_distill.add_argument("--min-support", type=int, default=2, help="Minimum recurrence support count.")
    p_distill.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")
    p_distill.set_defaults(func=cmd_gh_cerebellum, cerebellum_func=_cmd_distill)

    p_replay = sub.add_parser("replay", help="Replay a sealed playbook at $0 / <50ms.")
    p_replay.add_argument("--state-dir", default=argparse.SUPPRESS, help="Private state directory.")
    p_replay.add_argument("--playbook-id", required=True, help="Compiled playbook ID to replay.")
    p_replay.add_argument("--inputs", default="{}", help="JSON object of playbook inputs.")
    p_replay.add_argument("--simulate-drift", action="store_true", help="Inject UI pixel hash drift.")
    p_replay.add_argument("--no-heal", action="store_true", help="Disable drift healing escalation.")
    p_replay.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")
    p_replay.set_defaults(func=cmd_gh_cerebellum, cerebellum_func=_cmd_replay)

    p_ledger = sub.add_parser("ledger", help="Inspect and verify the tamper-evident cerebellum evolution ledger.")
    p_ledger.add_argument("--state-dir", default=argparse.SUPPRESS, help="Private state directory.")
    p_ledger.add_argument("--pack-id", default=None, help="Optional pack_id filter to include matching entries.")
    p_ledger.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")
    p_ledger.set_defaults(func=cmd_gh_cerebellum, cerebellum_func=_cmd_ledger)

    return p


COMMAND_SPEC = CommandSpec(
    name="gh-cerebellum",
    help="Live Procedural Cerebellum trajectory recorder & <50ms self-healing distiller.",
    register_parser=register_parser,
    handler=cmd_gh_cerebellum,
    group="automation",
)
