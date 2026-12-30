"""Self-registering CLI cell for ``fractalpus replay-vault``."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from fractalpus.ghost_hands.replay_vault import (
    ReplayVault,
    ReplayVaultError,
    TimeTravelDebugger,
)


def _emit(payload: Any, *, as_json: bool, text_lines: list[str]) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        for line in text_lines:
            print(line)


def cmd_replay_vault(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    subcmd = str(getattr(args, "replay_vault_command", ""))
    vault_dir = getattr(args, "vault_dir", None)

    try:
        vault = ReplayVault(vault_dir=vault_dir)
        debugger = TimeTravelDebugger(vault)

        if subcmd == "list":
            sessions = vault.list_sessions()
            payload = {
                "ok": True,
                "vault_dir": str(vault.vault_dir),
                "sessions": [s.to_dict() for s in sessions],
            }
            lines = (
                [
                    f"{s.session_id}  frames={s.frame_count}  created={s.created_at}  head={s.head_hash[:12]}"
                    for s in sessions
                ]
                if sessions
                else ["No replay sessions recorded."]
            )
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0

        if subcmd == "frames":
            frames = debugger.list_frames(args.session_id)
            payload = {
                "ok": True,
                "session_id": args.session_id,
                "frames": [f.to_dict() for f in frames],
            }
            lines = [
                f"[{f.index:03d}] {f.timestamp}  {f.action_summary}  status={f.receipt_status}  hash={f.frame_hash[:12]}"
                for f in frames
            ] or [f"Session {args.session_id} has 0 frames."]
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0

        if subcmd == "inspect":
            frame = debugger.inspect_frame(args.session_id, int(args.index))
            payload = {"ok": True, "frame": frame.to_dict()}
            lines = [
                f"session={frame.session_id} index={frame.index} timestamp={frame.timestamp}",
                f"hash={frame.frame_hash}",
                f"action={json.dumps(frame.action, sort_keys=True)}",
                f"receipt={json.dumps(frame.receipt, sort_keys=True)}",
                f"state={json.dumps(frame.state, sort_keys=True)}",
            ]
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0

        if subcmd == "diff":
            diff = debugger.diff_frames(args.session_id, int(args.idx_a), int(args.idx_b))
            payload = {"ok": True, "diff": diff.to_dict()}
            lines = [
                f"diff {diff.session_id} [{diff.idx_a} -> {diff.idx_b}] delta_ms={diff.timing_delta_ms}",
                f"action_changed={diff.action_changed}",
                f"state_added={list(diff.state_added.keys())} state_removed={list(diff.state_removed.keys())} state_changed={list(diff.state_changed.keys())}",
                f"receipt_added={list(diff.receipt_added.keys())} receipt_removed={list(diff.receipt_removed.keys())} receipt_changed={list(diff.receipt_changed.keys())}",
            ]
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0

        if subcmd == "rebranch":
            override_raw = getattr(args, "override_action", None)
            override_action = json.loads(override_raw) if override_raw else None
            plan = debugger.rebranch_from(
                args.session_id,
                int(args.index),
                override_action=override_action,
                branch_label=getattr(args, "label", None),
            )
            payload = {"ok": True, "plan": plan.to_dict()}
            r = plan.receipt
            lines = [
                f"branch_id={r.branch_id} label={r.branch_label}",
                f"source={r.source_session_id}[{r.source_frame_index}] digest={r.source_frame_digest[:12]}",
            ]
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0

        if subcmd == "verify":
            sid = getattr(args, "session_id", None)
            results = [vault.verify_session(sid)] if sid else vault.verify_all()
            all_ok = all(r.ok for r in results)
            payload = {
                "ok": all_ok,
                "results": [r.to_dict() for r in results],
            }
            lines = [
                f"{r.session_id}: {'OK' if r.ok else 'FAIL'} ({r.frames_checked} frames)"
                + (f" errors={list(r.errors)}" if r.errors else "")
                for r in results
            ] or ["No replay sessions to verify."]
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0 if all_ok else 1

        return 2
    except (ReplayVaultError, ValueError, json.JSONDecodeError) as exc:
        err_payload = {
            "ok": False,
            "command": f"replay-vault {subcmd}".strip(),
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if as_json:
            print(json.dumps(err_payload, indent=2, sort_keys=True))
        else:
            sys.stderr.write(f"error (replay-vault {subcmd}): {type(exc).__name__}: {exc}\n")
        return 1


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--vault-dir",
        dest="vault_dir",
        default=None,
        help="Override encrypted vault directory (default: .ops/captures/vault).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> None:
    """Register ``fractalpus replay-vault`` subparser."""
    skip = set(skip_cmds or ())
    if "replay-vault" in skip:
        return

    p_rv = subparsers.add_parser(
        "replay-vault",
        help="Inspect, diff, verify, and re-branch encrypted Ghost Hands replay sessions.",
    )
    rv_sub = p_rv.add_subparsers(dest="replay_vault_command", required=True)

    p_list = rv_sub.add_parser("list", help="List recorded encrypted replay sessions.")
    _add_common_flags(p_list)
    p_list.set_defaults(func=cmd_replay_vault)

    p_frames = rv_sub.add_parser("frames", help="List frames in a replay session.")
    p_frames.add_argument("session_id", help="Replay session ID.")
    _add_common_flags(p_frames)
    p_frames.set_defaults(func=cmd_replay_vault)

    p_inspect = rv_sub.add_parser("inspect", help="Decrypt and inspect a specific frame.")
    p_inspect.add_argument("session_id", help="Replay session ID.")
    p_inspect.add_argument("index", type=int, help="0-based frame index.")
    _add_common_flags(p_inspect)
    p_inspect.set_defaults(func=cmd_replay_vault)

    p_diff = rv_sub.add_parser("diff", help="Diff two frames in a replay session.")
    p_diff.add_argument("session_id", help="Replay session ID.")
    p_diff.add_argument("idx_a", type=int, help="First frame index.")
    p_diff.add_argument("idx_b", type=int, help="Second frame index.")
    _add_common_flags(p_diff)
    p_diff.set_defaults(func=cmd_replay_vault)

    p_rebranch = rv_sub.add_parser("rebranch", help="Create a non-mutating re-branch plan from frame N.")
    p_rebranch.add_argument("session_id", help="Source replay session ID.")
    p_rebranch.add_argument("index", type=int, help="0-based source frame index.")
    p_rebranch.add_argument("--label", default=None, help="Optional human-readable branch label.")
    p_rebranch.add_argument(
        "--override-action",
        dest="override_action",
        default=None,
        help="Optional JSON object overriding the next action at the branch point.",
    )
    _add_common_flags(p_rebranch)
    p_rebranch.set_defaults(func=cmd_replay_vault)

    p_verify = rv_sub.add_parser("verify", help="Verify AEAD tags and hash chains for replay sessions.")
    p_verify.add_argument("session_id", nargs="?", default=None, help="Optional session ID (verifies all if omitted).")
    _add_common_flags(p_verify)
    p_verify.set_defaults(func=cmd_replay_vault)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_replay_vault",
    "register_parser",
)
