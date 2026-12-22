"""CLI entry point for Fractalpus (`fractalpus = fractalpus.cli:main`)."""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, is_dataclass
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
from typing import Any

from ._paths import load_plugin_script
from .invention_synthesizer import CapsuleArchive
from .stigmergy_compiler import PheromoneBlackboard, run_self_test

_cli_mod = load_plugin_script("fractalpus_cli")

find_plugin_root = _cli_mod.find_plugin_root
get_plugin_version = _cli_mod.get_plugin_version


def _add_evolve_subparser(parser: argparse.ArgumentParser) -> None:
    subparsers: argparse._SubParsersAction[Any] | None = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers = action
            break
    if subparsers is None:
        subparsers = parser.add_subparsers(dest="command")

    if "evolve" in subparsers.choices:
        return

    evolve_parser = subparsers.add_parser(
        "evolve",
        help="Governed self-evolution (propose, shadow-run, prune, status).",
    )
    evolve_sub = evolve_parser.add_subparsers(dest="evolve_command", required=True)

    # propose
    p_propose = evolve_sub.add_parser(
        "propose",
        help="Validate and optionally persist a mutation proposal.",
    )
    p_propose.add_argument("--proposal-file", default=None)
    p_propose.add_argument("--proposal-id", default=None)
    p_propose.add_argument("--target-surface", default=None)
    p_propose.add_argument("--reason", default=None)
    p_propose.add_argument("--expiry-utc", default=None)
    p_propose.add_argument("--max-waves", type=int, default=None)
    p_propose.add_argument("--patch-json", default=None)
    p_propose.add_argument("--rollback-pointer", default=None)
    p_propose.add_argument("--risk-tier", default=None)
    p_propose.add_argument("--created-utc", default=None)
    p_propose.add_argument("--created-wave", type=int, default=0)
    p_propose.add_argument("--tokens-delta", type=int, default=0)
    p_propose.add_argument("--state-dir", default=None)
    p_propose.add_argument("--dry-run", action="store_true")
    p_propose.add_argument("--json", action="store_true")

    # shadow-run
    p_shadow = evolve_sub.add_parser(
        "shadow-run",
        help="Run a paired shadow trial for a mutation proposal.",
    )
    p_shadow.add_argument("--proposal-file", required=True)
    p_shadow.add_argument("--outcomes-file", required=True)
    p_shadow.add_argument("--splits-file", default=None)
    p_shadow.add_argument("--manifest-file", default=None)
    p_shadow.add_argument(
        "--receipt",
        default=None,
        help="Path to verified EvaluationReceipt JSON file required for live promotion.",
    )
    p_shadow.add_argument(
        "--holdout-receipt",
        type=str,
        default=None,
        help="Path to verified HoldoutGateReceipt JSON for live promotion.",
    )
    p_shadow.add_argument(
        "--current-wave",
        type=int,
        default=None,
        help="Authoritative current wave number for wave-expiry checks.",
    )
    p_shadow.add_argument("--alpha", type=float, default=0.05)
    p_shadow.add_argument("--p1", type=float, default=0.75)
    p_shadow.add_argument("--state-dir", default=None)
    p_shadow.add_argument("--dry-run", action="store_true")
    p_shadow.add_argument("--json", action="store_true")

    # prune
    p_prune = evolve_sub.add_parser(
        "prune",
        help="Prune expired or dominated active rules.",
    )
    p_prune.add_argument("--rules-file", default=None)
    p_prune.add_argument("--rule-evals-file", default=None)
    p_prune.add_argument("--full-loss", type=float, default=0.0)
    p_prune.add_argument("--lambda-tokens", type=float, default=0.001)
    p_prune.add_argument("--current-wave", type=int, default=0)
    p_prune.add_argument("--now-utc", default=None)
    p_prune.add_argument("--protected-rule-id", action="append", default=[])
    p_prune.add_argument("--state-dir", default=None)
    p_prune.add_argument("--dry-run", action="store_true")
    p_prune.add_argument("--json", action="store_true")

    # status
    p_status = evolve_sub.add_parser(
        "status",
        help="Read-only status summary of self-evolution state.",
    )
    p_status.add_argument("--state-dir", default=None)
    p_status.add_argument("--current-wave", type=int, default=0)
    p_status.add_argument("--now-utc", default=None)
    p_status.add_argument("--dry-run", action="store_true")
    p_status.add_argument("--json", action="store_true")


def _add_cockpit_subparser(parser: argparse.ArgumentParser) -> None:
    subparsers: argparse._SubParsersAction[Any] | None = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers = action
            break
    if subparsers is None:
        subparsers = parser.add_subparsers(dest="command")

    if "cockpit" in subparsers.choices:
        return

    cockpit_parser = subparsers.add_parser(
        "cockpit",
        help="Live loopback Swarm Cockpit server.",
    )
    cockpit_sub = cockpit_parser.add_subparsers(dest="cockpit_command", required=True)

    p_serve = cockpit_sub.add_parser(
        "serve",
        help="Start the loopback-only Swarm Cockpit HTTP/SSE server.",
    )
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=0)
    p_serve.add_argument("--shifts-dir", required=True)
    p_serve.add_argument("--runs-dir", default=None)
    p_serve.add_argument("--budget-ledger", default=None)
    p_serve.add_argument("--org-vitals", default=None)
    p_serve.add_argument("--poll-interval", type=float, default=1.0)
    p_serve.add_argument("--db-path", default=None)
    p_serve.add_argument("--events-path", default=None)
    p_serve.add_argument("--ready-file", default=None)


def _add_ci_local_subparser(parser: argparse.ArgumentParser) -> None:
    subparsers: argparse._SubParsersAction[Any] | None = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers = action
            break
    if subparsers is None:
        subparsers = parser.add_subparsers(dest="command")

    if "ci-local" in subparsers.choices:
        return

    subparsers.add_parser(
        "ci-local",
        help="Run local CI verification gates.",
    )


def _add_elegance_subparser(parser: argparse.ArgumentParser) -> None:
    subparsers: argparse._SubParsersAction[Any] | None = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers = action
            break
    if subparsers is None:
        subparsers = parser.add_subparsers(dest="command")

    if "elegance" in subparsers.choices:
        return

    subparsers.add_parser(
        "elegance",
        help="Run AST elegance gate checks.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _cli_mod.build_parser()
    _add_evolve_subparser(parser)
    _add_cockpit_subparser(parser)
    _add_ci_local_subparser(parser)
    _add_elegance_subparser(parser)
    return parser


def _to_jsonable(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if is_dataclass(obj) and not isinstance(obj, type):
        return _to_jsonable(asdict(obj))
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _to_jsonable(obj.to_dict())
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_to_jsonable(v) for v in obj]
    return str(obj)


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(_to_jsonable(payload), indent=2, sort_keys=True))


def _load_json(path_str: str) -> Any:
    return json.loads(Path(path_str).read_text(encoding="utf-8"))


def _count_json_or_jsonl(path: Path) -> int:
    if not path.exists() or not path.is_file():
        return 0
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return 0
    if path.suffix == ".jsonl":
        return sum(1 for line in text.splitlines() if line.strip())
    data = json.loads(text)
    if isinstance(data, (list, dict)):
        return len(data)
    return 0


def _build_proposal_dict(args: argparse.Namespace) -> dict[str, Any]:
    proposal: dict[str, Any] = {}
    if args.proposal_file:
        loaded = _load_json(args.proposal_file)
        if not isinstance(loaded, dict):
            raise ValueError("Proposal file must contain a JSON object.")
        proposal.update(loaded)

    field_map = {
        "proposal_id": args.proposal_id,
        "target_surface": args.target_surface,
        "reason": args.reason,
        "expiry_utc": args.expiry_utc,
        "max_waves": args.max_waves,
        "rollback_pointer": args.rollback_pointer,
        "risk_tier": args.risk_tier,
        "created_utc": args.created_utc,
    }
    for key, val in field_map.items():
        if val is not None:
            proposal[key] = val

    if args.patch_json is not None:
        proposal["diff_or_patch"] = json.loads(args.patch_json)
    if args.created_wave != 0 or "created_wave" not in proposal:
        proposal["created_wave"] = args.created_wave
    if args.tokens_delta != 0 or "tokens_delta" not in proposal:
        proposal["tokens_delta"] = args.tokens_delta

    return proposal


def _handle_evolve(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    dry_run = bool(getattr(args, "dry_run", False))
    cmd = getattr(args, "evolve_command", None)

    try:
        from fractalpus import evolve_engine as ee

        if cmd == "propose":
            proposal = _build_proposal_dict(args)
            validated = ee.validate_mutation_proposal(proposal)
            proposal_dict = (
                validated.to_dict()
                if hasattr(validated, "to_dict")
                else asdict(validated)
                if is_dataclass(validated) and not isinstance(validated, type)
                else dict(validated)
                if isinstance(validated, dict)
                else proposal
            )
            proposal_id = str(
                proposal_dict.get("proposal_id")
                or getattr(validated, "proposal_id", "")
                or args.proposal_id
                or ""
            )
            saved_path: str | None = None
            if not dry_run and args.state_dir:
                proposals_dir = Path(args.state_dir) / "proposals"
                proposals_dir.mkdir(parents=True, exist_ok=True)
                out_path = proposals_dir / f"{proposal_id}.json"
                out_path.write_text(
                    json.dumps(_to_jsonable(proposal_dict), indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                saved_path = str(out_path)

            payload = {
                "ok": True,
                "command": "evolve propose",
                "dry_run": dry_run,
                "proposal_id": proposal_id,
                "saved_path": saved_path,
                "proposal": proposal_dict,
            }
            if as_json:
                _emit_json(payload)
            else:
                state_msg = f" saved={saved_path}" if saved_path else ""
                print(f"propose ok proposal_id={proposal_id} dry_run={dry_run}{state_msg}")
            return 0

        if cmd == "shadow-run":
            proposal = _load_json(args.proposal_file)
            raw_outcomes = _load_json(args.outcomes_file)
            if not isinstance(raw_outcomes, list):
                raise ValueError("Outcomes file must contain a JSON list.")
            outcomes = [
                ee.PairedTaskOutcome.from_dict(item) if isinstance(item, dict) else item
                for item in raw_outcomes
            ]
            if not args.splits_file:
                raise ValueError("--splits-file is required for shadow-run.")
            split_spec = ee.HeldOutSplitSpec.from_dict(_load_json(args.splits_file))
            evaluator_manifest = (
                ee.EvaluatorManifest.load_json(args.manifest_file)
                if args.manifest_file
                else None
            )
            eval_receipt = (
                ee.load_evaluation_receipt(args.receipt)
                if args.receipt
                else None
            )
            current_wave: int | None = args.current_wave
            if current_wave is None and args.state_dir:
                active_rules_path = Path(args.state_dir) / "active_rules.json"
                if active_rules_path.exists() and active_rules_path.is_file():
                    active_rules_data = _load_json(str(active_rules_path))
                    if isinstance(active_rules_data, dict):
                        raw_wave = active_rules_data.get("current_wave")
                        if isinstance(raw_wave, int) and not isinstance(raw_wave, bool):
                            current_wave = raw_wave

            result = ee.run_paired_shadow_trial(
                proposal=proposal,
                outcomes=outcomes,
                split_spec=split_spec,
                evaluator_manifest=evaluator_manifest,
                eval_receipt=eval_receipt,
                current_wave=current_wave,
                negative_ledger=ee.NegativeResultLedger(args.state_dir) if args.state_dir else None,
                alpha=args.alpha,
                p1=args.p1,
            )
            result_dict = _to_jsonable(result)
            verdict = result.verdict
            action_taken: str | None = None
            if not dry_run and args.state_dir:
                if verdict == "promote":
                    if evaluator_manifest is None or eval_receipt is None:
                        raise ValueError(
                            "Live promotion requires both --manifest-file and a verified --receipt."
                        )
                    if not args.holdout_receipt:
                        raise ValueError("Live promotion requires --holdout-receipt.")
                    holdout_receipt = _load_json(args.holdout_receipt)
                    ee.promote_winner(
                        state_dir=args.state_dir,
                        proposal=proposal,
                        trial_receipt=result,
                        current_wave=current_wave,
                        holdout_receipt=holdout_receipt,
                    )
                    action_taken = "promote"
                elif verdict == "reject":
                    ledger = ee.NegativeResultLedger(args.state_dir)
                    ledger.record_negative(
                        proposal_id=result.proposal_id,
                        proposal_digest=result.proposal_digest,
                        reasons=result.reasons,
                        trial_id=result.trial_id,
                        trial_digest=result.trial_digest,
                        behavioral_digest=ee.compute_behavioral_digest(proposal),
                    )
                    action_taken = "record_negative"

            payload = {
                "ok": True,
                "command": "evolve shadow-run",
                "dry_run": dry_run,
                "verdict": verdict,
                "decision": verdict,
                "action_taken": action_taken,
                "result": result_dict,
            }
            if as_json:
                _emit_json(payload)
            else:
                print(f"shadow-run verdict={verdict} dry_run={dry_run} action={action_taken}")
            return 0

        if cmd == "prune":
            rules: dict[str, Any] = {}
            if args.rules_file:
                loaded_rules = _load_json(args.rules_file)
                if not isinstance(loaded_rules, dict):
                    raise ValueError("Rules file must contain a JSON object.")
                rules = loaded_rules
            elif args.state_dir:
                active_path = Path(args.state_dir) / "active_rules.json"
                if active_path.exists():
                    loaded_rules = _load_json(str(active_path))
                    if isinstance(loaded_rules, dict):
                        inner = loaded_rules.get("rules")
                        rules = inner if isinstance(inner, dict) else loaded_rules

            rule_evals: list[Any] = []
            if args.rule_evals_file:
                raw_evals = _load_json(args.rule_evals_file)
                if not isinstance(raw_evals, list):
                    raise ValueError("Rule evals file must contain a JSON list.")
                rule_evals = [
                    ee.RuleEval(**item) if isinstance(item, dict) else item
                    for item in raw_evals
                ]

            prune_result = ee.run_auto_prune(
                active_rules=rules,
                rule_evals=rule_evals,
                full_loss=args.full_loss,
                lambda_tokens=args.lambda_tokens,
                current_wave=args.current_wave,
                now_utc=args.now_utc,
                protected_rule_ids=set(args.protected_rule_id or []),
                dry_run=dry_run,
                state_dir=args.state_dir,
            )
            payload = {
                "ok": True,
                "command": "evolve prune",
                "dry_run": dry_run,
                "result": _to_jsonable(prune_result),
            }
            if as_json:
                _emit_json(payload)
            else:
                print(f"prune ok dry_run={dry_run}")
            return 0

        if cmd == "status":
            state_dir_str = args.state_dir
            active_rules_count = 0
            expired_count = 0
            negative_ledger_count = 0
            promotion_count = 0
            quarantined_count = 0

            if state_dir_str:
                sdir = Path(state_dir_str)
                if sdir.exists() and sdir.is_dir():
                    active_path = sdir / "active_rules.json"
                    has_quarantined_key = False
                    if active_path.exists():
                        active_data = _load_json(str(active_path))
                        rules_map: dict[str, Any] = {}
                        if isinstance(active_data, dict):
                            inner_rules = active_data.get("rules")
                            if isinstance(inner_rules, dict):
                                rules_map = inner_rules
                                inner_q = active_data.get("quarantined")
                                if isinstance(inner_q, (dict, list)):
                                    quarantined_count = len(inner_q)
                                    has_quarantined_key = True
                            else:
                                rules_map = active_data
                            active_rules_count = len(rules_map)
                            for rule in rules_map.values():
                                if not isinstance(rule, dict):
                                    continue
                                is_exp = False
                                if args.now_utc:
                                    expiry = rule.get("expiry_utc")
                                    if isinstance(expiry, str) and expiry and expiry <= args.now_utc:
                                        is_exp = True
                                if not is_exp and args.current_wave:
                                    max_w = rule.get("max_waves")
                                    created_w = rule.get("created_wave", 0)
                                    if (
                                        isinstance(max_w, int)
                                        and isinstance(created_w, int)
                                        and args.current_wave >= created_w + max_w
                                    ):
                                        is_exp = True
                                if is_exp:
                                    expired_count += 1
                        elif isinstance(active_data, list):
                            active_rules_count = len(active_data)

                    negative_ledger_count = _count_json_or_jsonl(sdir / "negative_ledger.jsonl")
                    if negative_ledger_count == 0:
                        negative_ledger_count = _count_json_or_jsonl(sdir / "negative_ledger.json")

                    promo_jsonl = sdir / "promotions.jsonl"
                    if promo_jsonl.exists() and promo_jsonl.is_file():
                        promo_lines = [
                            ln.strip()
                            for ln in promo_jsonl.read_text(encoding="utf-8").splitlines()
                            if ln.strip()
                        ]
                        tagged = 0
                        promote_hits = 0
                        for ln in promo_lines:
                            rec = json.loads(ln)
                            if isinstance(rec, dict) and "event_type" in rec:
                                tagged += 1
                                if rec.get("event_type") == "promote":
                                    promote_hits += 1
                        promotion_count = promote_hits if tagged > 0 else len(promo_lines)
                    else:
                        promotion_count = _count_json_or_jsonl(sdir / "promotions.json")

                    if not has_quarantined_key:
                        quarantined_count = _count_json_or_jsonl(sdir / "prune_receipts.jsonl")
                        if quarantined_count == 0:
                            quarantined_count = _count_json_or_jsonl(sdir / "quarantine.jsonl")
                        if quarantined_count == 0:
                            quarantined_count = _count_json_or_jsonl(sdir / "quarantine.json")

            payload = {
                "active_rules_count": active_rules_count,
                "expired_count": expired_count,
                "negative_ledger_count": negative_ledger_count,
                "promotion_count": promotion_count,
                "quarantined_count": quarantined_count,
                "state_dir": state_dir_str,
                "dry_run": dry_run,
            }
            if as_json:
                _emit_json(payload)
            else:
                print(
                    f"status active={active_rules_count} expired={expired_count} "
                    f"negative={negative_ledger_count} promoted={promotion_count} "
                    f"quarantined={quarantined_count} dry_run={dry_run}"
                )
            return 0

        raise ValueError(f"Unknown evolve command: {cmd}")
    except Exception as exc:
        err_payload = {
            "ok": False,
            "error": type(exc).__name__,
            "message": str(exc),
        }
        if as_json:
            _emit_json(err_payload)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


_ALLOWED_COCKPIT_HOSTS = frozenset({"127.0.0.1", "::1", "[::1]", "localhost"})


def _write_ready_file_atomic(path_str: str, content: str) -> None:
    target = Path(path_str)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


async def _run_cockpit_serve(args: argparse.Namespace, host: str) -> int:
    from fractalpus.cockpit.fleet_bridge import build_cockpit_stack

    stop_event = threading.Event()
    loop = asyncio.get_running_loop()
    async_stop = asyncio.Event()

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()
        try:
            loop.call_soon_threadsafe(async_stop.set)
        except RuntimeError:
            pass

    prev_handlers: dict[int, Any] = {}
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass

    stack = build_cockpit_stack(
        args.shifts_dir,
        host=host,
        port=args.port,
        runs_dir=args.runs_dir,
        budget_ledger_path=args.budget_ledger,
        org_vitals_path=args.org_vitals,
        poll_interval_s=args.poll_interval,
        db_path=args.db_path,
        events_path=args.events_path,
    )
    try:
        bound_host, bound_port = await stack.start()
        display_host = f"[{bound_host}]" if bound_host == "::1" else bound_host
        url = f"http://{display_host}:{bound_port}"
        readiness = {
            "status": "listening",
            "host": bound_host,
            "port": bound_port,
            "pid": os.getpid(),
            "url": url,
        }
        line = json.dumps(readiness, separators=(",", ":"))
        if args.ready_file:
            _write_ready_file_atomic(args.ready_file, line + "\n")
        print(line, flush=True)

        while not stop_event.is_set() and not async_stop.is_set():
            try:
                await asyncio.wait_for(async_stop.wait(), timeout=0.25)
            except asyncio.TimeoutError:
                continue
        return 0
    finally:
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError):
                pass
        await stack.stop()


def _handle_cockpit(args: argparse.Namespace) -> int:
    cmd = getattr(args, "cockpit_command", None)
    if cmd != "serve":
        print(f"error: unknown cockpit command: {cmd}", file=sys.stderr)
        return 2

    raw_host = (args.host or "").strip()
    if raw_host.lower() not in _ALLOWED_COCKPIT_HOSTS:
        print(
            f"error: cockpit serve must bind to a loopback host "
            f"(127.0.0.1, ::1, [::1], localhost); got {args.host!r}",
            file=sys.stderr,
        )
        return 2

    try:
        return asyncio.run(_run_cockpit_serve(args, raw_host.lower()))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    effective_argv = sys.argv[1:] if argv is None else argv
    if effective_argv and effective_argv[0] == "evolve":
        parser = build_parser()
        args = parser.parse_args(effective_argv)
        return _handle_evolve(args)
    if effective_argv and effective_argv[0] == "cockpit":
        parser = build_parser()
        args = parser.parse_args(effective_argv)
        return _handle_cockpit(args)
    if effective_argv and effective_argv[0] == "ci-local":
        from fractalpus import ci_local

        return int(ci_local.main(effective_argv[1:]))
    if effective_argv and effective_argv[0] == "elegance":
        from fractalpus import elegance_gate

        return int(elegance_gate.main(effective_argv[1:]))
    if effective_argv and effective_argv[0] == "capsules":
        cap_parser = argparse.ArgumentParser(prog="fractalpus capsules")
        cap_parser.add_argument("--store-dir", default=".ops/capsules")
        cap_parser.add_argument("--repo-id", default="Fractalpus")
        args = cap_parser.parse_args(effective_argv[1:])
        archive = CapsuleArchive(args.store_dir, args.repo_id)
        for cap in archive.list_capsules():
            print(f"{cap.capsule_id} {cap.name} {cap.sha256[:12]}")
        return 0
    if effective_argv and effective_argv[0] == "stigmergy":
        stig_parser = argparse.ArgumentParser(prog="fractalpus stigmergy")
        stig_sub = stig_parser.add_subparsers(dest="stig_command", required=True)
        stig_sub.add_parser("self-test", help="Run stigmergy_compiler self-test.")
        p_sense = stig_sub.add_parser("sense", help="Sense pheromone signal for a key.")
        p_sense.add_argument("key")
        p_sense.add_argument("--store-dir", default=".ops/pheromones")
        p_sense.add_argument("--repo-id", default="Fractalpus")
        args = stig_parser.parse_args(effective_argv[1:])
        if args.stig_command == "self-test":
            print(json.dumps(run_self_test(), sort_keys=True))
            return 0
        if args.stig_command == "sense":
            bb = PheromoneBlackboard(args.store_dir, args.repo_id)
            sig = bb.sense(args.key)
            print(json.dumps(asdict(sig), sort_keys=True))
            return 0
        return 2
    return int(_cli_mod.main(argv))


def __getattr__(name: str) -> Any:
    return getattr(_cli_mod, name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_cli_mod)))


if __name__ == "__main__":
    raise SystemExit(main())
