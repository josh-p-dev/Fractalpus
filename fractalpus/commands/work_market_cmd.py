"""Cellular CLI command: ``fractalpus work-market`` (native work market portal)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.board_cells.native_work_market_portal import (
    WorkMarketEngine,
    WorkMarketError,
    emit_work_market_telemetry,
    replay_log,
    resolve_default_log_path,
    verify_log_chain,
)
from fractalpus.commands import CommandSpec


def _parse_owned_globs(raw_values: list[str] | None) -> list[str]:
    globs: list[str] = []
    for item in raw_values or []:
        for part in str(item).split(","):
            cleaned = part.strip()
            if cleaned:
                globs.append(cleaned)
    return globs


def _resolve_log_path(log_arg: str | None) -> Path:
    if log_arg:
        return Path(log_arg)
    return resolve_default_log_path()


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _with_telemetry(
    payload: dict[str, Any],
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool,
    log_path: Path,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    telemetry = emit_work_market_telemetry(
        action=action,
        consumer_id="fractalpus.commands.work_market_cmd.caller",
        activation_mechanism="fractalpus/commands/work_market_cmd.py:cmd_work_market",
        before=before,
        after=after,
        receipt_id=receipt_id,
        effective=effective,
        ops_dir=log_path.parent,
        detail=detail,
    )
    out = dict(payload)
    out["decision_contract"] = telemetry["decision_contract"]
    out["decision_effect"] = telemetry["decision_effect"]
    return out


def cmd_work_market(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "work_market_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))
    log_path = _resolve_log_path(getattr(args, "log", None))
    engine = WorkMarketEngine(log_path)

    try:
        if subcmd == "post":
            owned_globs = _parse_owned_globs(getattr(args, "owned_globs", None))
            event = engine.post_task(
                args.task_id,
                args.title,
                owned_globs,
                description=getattr(args, "description", "") or "",
                priority=getattr(args, "priority", 0),
                now=getattr(args, "now", None),
            )
            payload = _with_telemetry(
                {
                    "ok": True,
                    "command": "post",
                    "log_path": str(log_path),
                    "event": event,
                },
                action="post",
                before=f"task={args.task_id},exists=False",
                after=f"task={args.task_id},seq={event['seq']},status=OPEN",
                receipt_id=f"work_market:post:{args.task_id}:{event['seq']}",
                effective=True,
                log_path=log_path,
                detail={"task_id": args.task_id, "seq": event["seq"]},
            )
            _emit(payload, as_json=as_json)
            return 0

        if subcmd == "claim":
            result = engine.claim_task(
                args.task_id,
                args.worker_id,
                ttl_seconds=float(args.ttl_seconds),
                bid_score=args.bid_score,
                now=getattr(args, "now", None),
                reap_expired=True,
            )
            payload = _with_telemetry(
                {
                    "ok": True,
                    "command": "claim",
                    "log_path": str(log_path),
                    "fencing_token": result["fencing_token"],
                    "expires_at": result["expires_at"],
                    "backend": result["backend"],
                    "event": result,
                },
                action="claim",
                before=f"task={args.task_id},worker={args.worker_id}",
                after=f"task={args.task_id},fencing_token={result['fencing_token']},status=LEASED",
                receipt_id=f"work_market:claim:{args.task_id}:{result['fencing_token']}",
                effective=True,
                log_path=log_path,
                detail={
                    "task_id": args.task_id,
                    "worker_id": args.worker_id,
                    "fencing_token": result["fencing_token"],
                    "backend": result["backend"],
                },
            )
            _emit(payload, as_json=as_json)
            return 0

        if subcmd == "verify-sha":
            verify_event = engine.verify_head_sha_gate(
                args.task_id,
                args.approved_sha,
                args.current_sha,
                fencing_token=int(args.fencing_token),
                verifier_id=args.verifier_id,
                now=getattr(args, "now", None),
            )
            merge_event: dict[str, Any] | None = None
            if bool(getattr(args, "merge", False)):
                merge_event = engine.merge_task(
                    args.task_id,
                    args.current_sha,
                    fencing_token=int(args.fencing_token),
                    verifier_id=args.verifier_id,
                    now=getattr(args, "now", None),
                )
            after_state = (
                f"task={args.task_id},status=MERGED,sha={verify_event['payload']['current_head_sha']}"
                if merge_event is not None
                else f"task={args.task_id},head_sha_verified={verify_event['payload']['current_head_sha']}"
            )
            payload = _with_telemetry(
                {
                    "ok": True,
                    "command": "verify-sha",
                    "log_path": str(log_path),
                    "verified_event": verify_event,
                    "merged": merge_event is not None,
                    "merge_event": merge_event,
                },
                action="verify-sha",
                before=f"task={args.task_id},fencing_token={args.fencing_token}",
                after=after_state,
                receipt_id=f"work_market:verify_sha:{args.task_id}:{verify_event['seq']}",
                effective=True,
                log_path=log_path,
                detail={
                    "task_id": args.task_id,
                    "fencing_token": int(args.fencing_token),
                    "merged": merge_event is not None,
                },
            )
            _emit(payload, as_json=as_json)
            return 0

        if subcmd == "replay":
            verify_flag = bool(getattr(args, "verify_chain", False))
            chain = verify_log_chain(log_path, fail_closed=verify_flag)
            state = replay_log(log_path, verify_chain_integrity=verify_flag)
            chain_ok = bool(chain["ok"])
            payload = _with_telemetry(
                {
                    "ok": chain_ok,
                    "command": "replay",
                    "log_path": str(log_path),
                    "chain": chain,
                    "state": state,
                },
                action="replay",
                before=f"log={log_path},verify_chain={verify_flag}",
                after=f"event_count={state['event_count']},head_seq={state['head_seq']},chain_ok={chain_ok}",
                receipt_id=f"work_market:replay:{state['head_seq']}:{state['head_hash'][:12]}",
                effective=chain_ok,
                log_path=log_path,
                detail={"event_count": state["event_count"], "chain_ok": chain_ok},
            )
            _emit(payload, as_json=as_json)
            return 0

        if subcmd == "status":
            snap = engine.snapshot(now=getattr(args, "now", None), verify=True)
            payload = _with_telemetry(
                {
                    "ok": True,
                    "command": "status",
                    **snap,
                },
                action="status",
                before=f"log={log_path}",
                after=f"event_count={snap['event_count']},active_leases={len(snap['active_leases'])},backend={snap['backend']}",
                receipt_id=f"work_market:status:{snap['head_seq']}",
                effective=True,
                log_path=log_path,
                detail={"event_count": snap["event_count"], "backend": snap["backend"]},
            )
            _emit(payload, as_json=as_json)
            return 0

        raise WorkMarketError(
            f"Unknown work-market subcommand: {subcmd!r}",
            reason_code="UNKNOWN_SUBCOMMAND",
        )

    except WorkMarketError as exc:
        err_payload = _with_telemetry(
            {
                **exc.to_dict(),
                "command": subcmd,
                "log_path": str(log_path),
            },
            action=subcmd,
            before=f"command={subcmd}",
            after=f"error={exc.reason_code}",
            receipt_id=f"work_market:err:{subcmd}:{exc.reason_code}",
            effective=False,
            log_path=log_path,
            detail={"reason_code": exc.reason_code},
        )
        _emit(err_payload, as_json=as_json)
        return 1


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--log", help="Path to work market JSONL event log.")
    parser.add_argument("--now", help="Optional ISO-8601 UTC timestamp override.")
    parser.add_argument("--json", action="store_true", help="Pretty-print deterministic JSON output.")


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_wm = subparsers.add_parser(
        "work-market",
        help="Native work market portal with hash-chained log, TTL fencing, and HEAD-SHA gate.",
    )
    p_wm.add_argument("--log", default=argparse.SUPPRESS, help="Path to work market JSONL event log.")
    p_wm.add_argument("--now", default=argparse.SUPPRESS, help="Optional ISO-8601 UTC timestamp override.")
    p_wm.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Pretty-print deterministic JSON output.")
    p_wm.set_defaults(func=cmd_work_market, work_market_cmd="status")
    sub = p_wm.add_subparsers(dest="work_market_cmd")

    p_post = sub.add_parser("post", help="Post a new task to the work market event log.")
    p_post.add_argument("--task-id", required=True, help="Unique task identifier.")
    p_post.add_argument("--title", required=True, help="Short human-readable task title.")
    p_post.add_argument(
        "--owned-globs",
        required=True,
        action="append",
        help="Repo-relative owned glob (repeat flag or comma-separate).",
    )
    p_post.add_argument("--description", default="", help="Optional task description.")
    p_post.add_argument("--priority", type=float, default=0.0, help="Optional numeric priority.")
    _add_common_args(p_post)
    p_post.set_defaults(func=cmd_work_market, work_market_cmd="post")

    p_claim = sub.add_parser("claim", help="Claim a task with TTL fencing and glob-collision rejection.")
    p_claim.add_argument("--task-id", required=True, help="Task identifier to claim.")
    p_claim.add_argument("--worker-id", required=True, help="Worker identifier claiming the task.")
    p_claim.add_argument("--ttl-seconds", type=float, default=300.0, help="Lease TTL in seconds.")
    p_claim.add_argument("--bid-score", type=float, default=None, help="Optional bid score.")
    _add_common_args(p_claim)
    p_claim.set_defaults(func=cmd_work_market, work_market_cmd="claim")

    p_verify = sub.add_parser("verify-sha", help="Verify HEAD-SHA match gate and optionally merge.")
    p_verify.add_argument("--task-id", required=True, help="Task identifier.")
    p_verify.add_argument("--approved-sha", required=True, help="Approved git commit SHA.")
    p_verify.add_argument("--current-sha", required=True, help="Current HEAD git commit SHA.")
    p_verify.add_argument("--fencing-token", required=True, type=int, help="Active lease fencing token.")
    p_verify.add_argument("--verifier-id", default="verifier", help="Verifier identity.")
    p_verify.add_argument("--merge", action="store_true", help="Emit MERGED after successful HEAD-SHA gate.")
    _add_common_args(p_verify)
    p_verify.set_defaults(func=cmd_work_market, work_market_cmd="verify-sha")

    p_replay = sub.add_parser("replay", help="Replay work market state from JSONL event log.")
    p_replay.add_argument("--log", help="Path to work market JSONL event log.")
    p_replay.add_argument("--verify-chain", action="store_true", help="Fail closed on hash-chain errors.")
    p_replay.add_argument("--json", action="store_true", help="Pretty-print deterministic JSON output.")
    p_replay.set_defaults(func=cmd_work_market, work_market_cmd="replay")

    p_status = sub.add_parser("status", help="Show work market status and portal backend provenance.")
    _add_common_args(p_status)
    p_status.set_defaults(func=cmd_work_market, work_market_cmd="status")

    return p_wm


COMMAND_SPEC = CommandSpec(
    name="work-market",
    help="Native work market portal with hash-chained log, TTL fencing, and HEAD-SHA gate.",
    register_parser=register_parser,
    handler=cmd_work_market,
    group="board",
)
