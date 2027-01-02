"""Self-registering CLI cell for ``fractalpus done write``."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PRIORITY = 120

VALID_DONE_STATUSES: frozenset[str] = frozenset(
    {"completed", "blocked", "failed", "partial", "handoff"}
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON via a temp file in the same directory and ``os.replace``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def write_done_atomic(
    out_path: str | Path,
    *,
    status: str = "completed",
    conversation_id: str | None = None,
    slot: str | None = None,
    level: str = "L3",
    role: str = "builder",
    deliverable_path: str | None = None,
    completed_utc: str | None = None,
    gh_issue_updated: bool = False,
    delegation_mode: str = "mode_b",
    l3_subagents_count: int = 0,
    independent_verifier_used: bool = False,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and atomically write a ``DONE.json`` receipt."""
    norm_status = str(status or "").strip().lower()
    if norm_status not in VALID_DONE_STATUSES:
        allowed = ", ".join(sorted(VALID_DONE_STATUSES))
        raise ValueError(f"Invalid status {status!r}; expected one of: {allowed}")

    target = Path(out_path).expanduser().resolve()
    eff_cid = str(
        conversation_id
        or os.environ.get("FRACTALPUS_CID")
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        or ""
    ).strip()
    eff_slot = str(
        slot
        or os.environ.get("FRACTALPUS_SLOT")
        or target.parent.name
        or "default"
    ).strip()
    eff_utc = str(completed_utc or _utc_now_iso()).strip()

    eff_deliverable = str(deliverable_path or "").strip()
    if not eff_deliverable:
        sibling = target.parent / "deliverable.md"
        if sibling.is_file():
            eff_deliverable = str(sibling)

    payload: dict[str, Any] = {
        "schema_version": "2.0",
        "slot": eff_slot,
        "conversation_id": eff_cid,
        "level": str(level or "L3").strip(),
        "role": str(role or "builder").strip(),
        "status": norm_status,
        "deliverable_path": eff_deliverable,
        "completed_utc": eff_utc,
        "completed_at_utc": eff_utc,
        "gh_issue_updated": bool(gh_issue_updated),
        "delegation_mode": str(delegation_mode or "mode_b").strip(),
        "l3_subagents_count": int(l3_subagents_count),
        "independent_verifier_used": bool(independent_verifier_used),
    }
    if extra:
        for key, value in extra.items():
            if key not in payload:
                payload[key] = value

    from fractalpus.bus_cells.done_honesty_cell import write_done_json_atomic

    written = write_done_json_atomic(
        target,
        payload,
        validate_board=False,
        canonicalize=True,
    )
    return {"ok": True, "path": str(target), "payload": written["payload"]}


def _sync_board_status(
    *,
    issue: str,
    repo: str | None,
    status: str,
    comment: str | None,
) -> dict[str, Any]:
    board_status = "in-review" if status == "completed" else "blocked" if status == "blocked" else status
    cmd = [
        sys.executable,
        "-m",
        "fractalpus.cli",
        "board",
        "transition",
        "--issue",
        str(issue),
        "--status",
        board_status,
    ]
    if repo:
        cmd.extend(["--repo", str(repo)])
    if comment:
        cmd.extend(["--comment", str(comment)])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    return {
        "attempted": True,
        "returncode": proc.returncode,
        "board_status": board_status,
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
    }


def cmd_done_write(args: argparse.Namespace) -> int:
    """Handle ``fractalpus done write``."""
    as_json = bool(getattr(args, "json", False))
    extra: dict[str, Any] = {}
    raw_extra = getattr(args, "extra_json", None)
    if raw_extra:
        try:
            parsed = json.loads(raw_extra)
        except json.JSONDecodeError as exc:
            err = {"ok": False, "command": "done write", "error": f"Invalid --extra-json: {exc}"}
            print(json.dumps(err, indent=2) if as_json else f"error: {err['error']}", file=sys.stderr if not as_json else sys.stdout)
            return 2
        if not isinstance(parsed, dict):
            err = {"ok": False, "command": "done write", "error": "--extra-json must be a JSON object"}
            print(json.dumps(err, indent=2) if as_json else f"error: {err['error']}", file=sys.stderr if not as_json else sys.stdout)
            return 2
        extra = parsed

    try:
        result = write_done_atomic(
            getattr(args, "out", "DONE.json"),
            status=getattr(args, "status", "completed"),
            conversation_id=getattr(args, "conversation_id", None),
            slot=getattr(args, "slot", None),
            level=getattr(args, "level", "L3"),
            role=getattr(args, "role", "builder"),
            deliverable_path=getattr(args, "deliverable_path", None),
            completed_utc=getattr(args, "completed_utc", None),
            gh_issue_updated=bool(getattr(args, "gh_issue_updated", False)),
            delegation_mode=getattr(args, "delegation_mode", "mode_b"),
            l3_subagents_count=int(getattr(args, "l3_subagents_count", 0)),
            independent_verifier_used=bool(getattr(args, "independent_verifier_used", False)),
            extra=extra,
        )
    except (ValueError, TypeError) as exc:
        err = {"ok": False, "command": "done write", "error_type": type(exc).__name__, "error": str(exc)}
        print(json.dumps(err, indent=2) if as_json else f"error: {exc}", file=sys.stderr if not as_json else sys.stdout)
        return 2
    except OSError as exc:
        err = {"ok": False, "command": "done write", "error_type": type(exc).__name__, "error": str(exc)}
        print(json.dumps(err, indent=2) if as_json else f"error: {exc}", file=sys.stderr if not as_json else sys.stdout)
        return 1

    if getattr(args, "sync_board", False) and getattr(args, "issue", None):
        result["board_sync"] = _sync_board_status(
            issue=str(args.issue),
            repo=getattr(args, "repo", None),
            status=result["payload"]["status"],
            comment=getattr(args, "comment", None),
        )

    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"DONE.json written: {result['path']} (status={result['payload']['status']})")
    return 0


def _find_or_create_done_subparsers(subparsers: Any) -> Any:
    choices = getattr(subparsers, "choices", None)
    p_done = choices.get("done") if isinstance(choices, dict) else None
    if p_done is None:
        p_done = subparsers.add_parser("done", help="Atomic DONE.json receipt helpers.")
    for action in getattr(p_done, "_actions", ()):
        if isinstance(action, argparse._SubParsersAction):
            return action
    return p_done.add_subparsers(dest="done_command", required=True)


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> set[str]:
    """Attach ``write`` to the ``fractalpus done`` subparser."""
    skip = set(skip_cmds or ())
    if "done" in skip:
        return set()

    done_sub = _find_or_create_done_subparsers(subparsers)
    sub_choices = getattr(done_sub, "choices", None)
    if isinstance(sub_choices, dict) and "write" in sub_choices:
        return set()

    p_write = done_sub.add_parser(
        "write",
        help="Atomically write a validated DONE.json receipt with auto-filled metadata.",
    )
    p_write.add_argument("--out", "--path", dest="out", default="DONE.json", help="Output DONE.json path.")
    p_write.add_argument("--status", default="completed", help=f"Status enum ({', '.join(sorted(VALID_DONE_STATUSES))}).")
    p_write.add_argument("--conversation-id", dest="conversation_id", default=None, help="Conversation ID (auto-filled from env).")
    p_write.add_argument("--slot", default=None, help="Lane slot name (auto-filled from env or parent dir).")
    p_write.add_argument("--level", default="L3", help="Org level (default: L3).")
    p_write.add_argument("--role", default="builder", help="Role overlay (default: builder).")
    p_write.add_argument("--deliverable-path", dest="deliverable_path", default=None, help="Deliverable path (auto-detects sibling deliverable.md).")
    p_write.add_argument("--completed-utc", dest="completed_utc", default=None, help="UTC ISO-8601 timestamp (auto-filled).")
    p_write.add_argument("--gh-issue-updated", dest="gh_issue_updated", action="store_true", help="Mark gh_issue_updated=true.")
    p_write.add_argument("--delegation-mode", dest="delegation_mode", default="mode_b", help="Delegation mode (default: mode_b).")
    p_write.add_argument("--l3-subagents-count", dest="l3_subagents_count", type=int, default=0, help="Count of L3 subagents used.")
    p_write.add_argument("--independent-verifier-used", dest="independent_verifier_used", action="store_true", help="Mark independent_verifier_used=true.")
    p_write.add_argument("--extra-json", dest="extra_json", default=None, help="Optional JSON object merged into non-reserved fields.")
    p_write.add_argument("--sync-board", dest="sync_board", action="store_true", help="Transition linked GitHub issue via fractalpus board.")
    p_write.add_argument("--issue", default=None, help="GitHub issue number for --sync-board.")
    p_write.add_argument("--repo", default=None, help="Optional owner/repo for --sync-board.")
    p_write.add_argument("--comment", default=None, help="Optional comment for --sync-board.")
    p_write.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_write.set_defaults(func=cmd_done_write)
    return {"done"}
