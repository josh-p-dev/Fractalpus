"""Bus command cell: finish (1-command atomic BOM-less DONE.json closeout + optional board sync)."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fractalpus.bus import BusCommandSpec
from fractalpus.bus.self_cleaning_lease import _atomic_replace, _safe_unlink
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_VALID_URL_PREFIXES = ("https://", "http://")
LIVING_MEMORY_FIELDS = (
    "decisions_made",
    "surprises_and_scars",
    "behavioral_verification",
    "drift_check",
)
_BARE_CLOSEOUT_RE = re.compile(
    r"^\s*(?:pytest(?:\s+-q)?|pr\s*#?\d+|done|ok|pass(?:ed)?|lgtm|n/a|tbd|todo)\s*$",
    re.IGNORECASE,
)


def is_bare_closeout_value(value: Any, *, allow_none: bool = False) -> bool:
    """Return True if *value* is empty or a bare placeholder closeout string."""
    if not isinstance(value, str):
        return True
    cleaned = value.strip()
    if not cleaned:
        return True
    if allow_none and cleaned.lower() == "none":
        return False
    if cleaned.lower() == "none":
        return True
    return bool(_BARE_CLOSEOUT_RE.match(cleaned))


def validate_living_memory(living_memory: Any) -> list[str]:
    """Validate structured living_memory mapping fields; return list of error strings."""
    if not isinstance(living_memory, Mapping):
        return ["living_memory must be a mapping/object"]
    errors: list[str] = []
    for field in LIVING_MEMORY_FIELDS:
        val = living_memory.get(field)
        allow_none = field == "drift_check"
        if is_bare_closeout_value(val, allow_none=allow_none):
            errors.append(f"living_memory.{field} must be a non-empty descriptive string")
    return errors


def format_living_memory_markdown(
    *,
    living_memory: Mapping[str, Any] | None = None,
    pr_url: str = "",
    commit_sha: str = "",
) -> str:
    """Render structured ``## Living Memory Update`` markdown for GitHub issue closeout."""
    lm = living_memory if isinstance(living_memory, Mapping) else {}
    lines = ["## Living Memory Update"]
    for field in LIVING_MEMORY_FIELDS:
        raw_val = lm.get(field)
        val = str(raw_val).strip() if raw_val is not None else ""
        if not val:
            val = "none" if field == "drift_check" else "not recorded"
        lines.append(f"- **{field}:** {val}")
    if pr_url.strip():
        lines.append(f"- **PR:** {pr_url.strip()}")
    if commit_sha.strip():
        lines.append(f"- **SHA:** {commit_sha.strip()}")
    gear = str(lm.get("gear_used") or "").strip()
    if gear:
        lines.append(f"- **gear_used:** {gear}")
    return "\n".join(lines)


def auto_enrich_closeout(
    *,
    repo_root: Path | str | None = None,
    deliverable_path: Path | str | None = None,
    pr_body: str = "",
    receipts: Any = None,
    summary: str = "",
    verification_tier: str = "unit_verified",
) -> dict[str, Any]:
    """Enrich structured living_memory fields, failing open to honest S0 extraction.

    When ``OPENROUTER_API_KEY`` is absent or offline, extracts fields deterministically
    from ``git diff --stat``, PR body, ``deliverable.md``, and test receipts with
    ``gear_used="s0_deterministic"`` (never fakes S2 provenance).
    """
    diff_stat = ""
    if repo_root is not None:
        try:
            proc = subprocess.run(
                ["git", "diff", "--stat", "HEAD"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                diff_stat = (proc.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            diff_stat = ""

    deliverable_excerpt = ""
    if deliverable_path is not None and str(deliverable_path).strip():
        dp = Path(deliverable_path)
        if dp.is_file():
            try:
                text = dp.read_text(encoding="utf-8-sig", errors="replace").strip()
                deliverable_excerpt = " ".join(text.splitlines()[:6])[:400].strip()
            except OSError:
                deliverable_excerpt = ""

    decisions = summary.strip() or deliverable_excerpt or pr_body.strip()[:300]
    if not decisions and diff_stat:
        first_line = diff_stat.splitlines()[-1].strip()
        decisions = f"Scoped diff applied ({first_line})"
    if not decisions:
        decisions = "Completed scoped change within assigned owned_globs"

    surprises = "No unexpected runtime scars recorded during S0 extraction"
    if pr_body.strip():
        for line in pr_body.splitlines():
            low = line.lower()
            if any(tok in low for tok in ("surprise", "scar", "gotcha", "root cause")):
                surprises = line.strip()[:300]
                break

    if receipts:
        rec_text = json.dumps(receipts, ensure_ascii=False) if not isinstance(receipts, str) else receipts.strip()
        verification = f"{rec_text[:300]} ({verification_tier})"
    elif diff_stat:
        last_line = diff_stat.splitlines()[-1].strip()
        verification = f"git diff --stat verified: {last_line} ({verification_tier})"
    else:
        verification = f"Deterministic S0 closeout extraction ({verification_tier})"

    return {
        "decisions_made": decisions,
        "surprises_and_scars": surprises,
        "behavioral_verification": verification,
        "drift_check": "none",
        "gear_used": "s0_deterministic",
    }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_valid_iso_utc(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    raw = value.strip()
    if "T" not in raw and "t" not in raw:
        return False
    normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0)


def _contains_non_finite_float(value: Any) -> bool:
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, Mapping):
        return any(_contains_non_finite_float(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_non_finite_float(item) for item in value)
    return False


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def validate_done_payload(payload: Mapping[str, Any]) -> list[str]:
    """Validate required and optional DONE.json fields; return list of error messages."""
    if not isinstance(payload, Mapping):
        return ["payload must be a mapping/object"]

    errors: list[str] = []

    status = payload.get("status")
    if not isinstance(status, str) or not status.strip():
        errors.append("status must be a non-empty string (e.g. 'done', 'pr_ready', 'merged', 'blocked')")

    issue = payload.get("issue")
    if not _is_positive_int(issue):
        errors.append("issue must be a positive integer")

    pr_number = payload.get("pr_number")
    if not _is_positive_int(pr_number):
        errors.append("pr_number must be a positive integer")

    pr_url = payload.get("pr_url")
    pr_url_str = pr_url.strip() if isinstance(pr_url, str) else ""
    if (
        not pr_url_str
        or not pr_url_str.startswith(_VALID_URL_PREFIXES)
        or any(ch.isspace() for ch in pr_url_str)
        or not urlsplit(pr_url_str).netloc
    ):
        errors.append("pr_url must be a non-empty URL starting with 'https://' or 'http://' with a host and no whitespace")

    commit_sha = payload.get("commit_sha")
    if not isinstance(commit_sha, str) or not _HEX_SHA_RE.match(commit_sha.strip()):
        errors.append("commit_sha must be a non-empty hex string of at least 7 characters")

    gh_issue_updated = payload.get("gh_issue_updated")
    if not isinstance(gh_issue_updated, bool):
        errors.append("gh_issue_updated must be a boolean")

    completed_at_utc = payload.get("completed_at_utc")
    if not _is_valid_iso_utc(completed_at_utc):
        errors.append("completed_at_utc must be a valid ISO-8601 UTC timestamp (e.g. '2026-01-01T00:00:00Z')")

    if "epic" in payload and payload["epic"] is not None and not _is_positive_int(payload["epic"]):
        errors.append("epic must be a positive integer when provided")

    if (
        "l3_subagents_count" in payload
        and payload["l3_subagents_count"] is not None
        and not _is_non_negative_int(payload["l3_subagents_count"])
    ):
        errors.append("l3_subagents_count must be a non-negative integer when provided")

    if _contains_non_finite_float(payload):
        errors.append("payload must not contain non-finite float values (NaN/Infinity)")

    return errors


def normalize_done_payload(
    payload: Mapping[str, Any],
    *,
    output_path: Path | str | None = None,
) -> dict[str, Any]:
    """Normalize DONE.json payload and auto-populate missing required metadata keys."""
    data = dict(payload)

    completed_at = str(data.get("completed_at_utc") or "").strip()
    completed_u = str(data.get("completed_utc") or "").strip()
    if completed_at and not completed_u:
        completed_u = completed_at
    elif completed_u and not completed_at:
        completed_at = completed_u
    elif not completed_at and not completed_u:
        now_iso = _utc_now_iso()
        completed_at = now_iso
        completed_u = now_iso
    data["completed_at_utc"] = completed_at
    data["completed_utc"] = completed_u

    slot = str(data.get("slot") or "").strip()
    if not slot:
        env_slot = str(os.environ.get("FRACTALPUS_SLOT", "") or "").strip()
        issue = data.get("issue")
        slot = env_slot or (f"issue-{issue}" if _is_positive_int(issue) else "default")
    data["slot"] = slot

    conversation_id = str(data.get("conversation_id") or "").strip()
    if not conversation_id:
        env_cid = str(os.environ.get("FRACTALPUS_CONVERSATION_ID", "") or "").strip()
        conversation_id = env_cid or f"local-{slot}"
    data["conversation_id"] = conversation_id

    deliverable_path = str(data.get("deliverable_path") or "").strip()
    if not deliverable_path:
        deliverable_path = (
            str(Path(output_path).with_name("deliverable.md"))
            if output_path is not None and str(output_path).strip()
            else "deliverable.md"
        )
    data["deliverable_path"] = deliverable_path

    return data


def atomic_write_done_json(path: Path | str, payload: Mapping[str, Any]) -> Path:
    """Atomically write BOM-less UTF-8 LF JSON to *path* via temp file + os.replace."""
    target = Path(path)
    normalized = normalize_done_payload(payload, output_path=target)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(normalized, handle, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
            handle.write("\n")
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        _atomic_replace(tmp_path, target)
        tmp_path = None
        return target
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                _safe_unlink(tmp_path)
            except OSError:
                pass


def build_board_sync_command(
    *,
    issue: int,
    board_status: str = "in-review",
    pr_url: str = "",
    commit_sha: str = "",
    close: bool = False,
    repo: str = "",
    living_memory: Mapping[str, Any] | None = None,
) -> list[str]:
    """Construct the ``fractalpus board`` CLI invocation for issue transition."""
    target_status = "done" if close else (board_status.strip() or "in-review")
    cmd = [
        sys.executable,
        "-m",
        "fractalpus",
        "board",
        "transition",
        "--issue",
        str(issue),
        "--status",
        target_status,
    ]
    if repo.strip():
        cmd.extend(["--repo", repo.strip()])
    if living_memory or pr_url.strip() or commit_sha.strip():
        comment = format_living_memory_markdown(
            living_memory=living_memory,
            pr_url=pr_url,
            commit_sha=commit_sha,
        )
        cmd.extend(["--comment", comment])
    if close:
        cmd.append("--close")
    return cmd


def _run_board_sync(
    cmd: Sequence[str],
    *,
    cwd: Path | str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    exec_fn = runner or subprocess.run
    proc = exec_fn(
        list(cmd),
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "command": list(cmd),
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
    }


def _emit_finish_decision_effect(
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        organ_id = "fractalpus.bus.finish"
        return record_organ_activation(
            organ_id,
            phase=f"bus:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": organ_id,
                "identified_consumer": "fractalpus.cli.bus.finish",
                "activation_mechanism": "cli_command",
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "producer_id": organ_id,
                "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                "provenance": "live_execution",
                "crash_count": 0 if effective else 1,
                "behavioral_delta": {
                    "changed": bool(effective),
                    "before": str(before),
                    "after": str(after),
                    "receipt_id": str(receipt_id),
                },
            },
            detail={"action": action, **(detail or {})},
            ops_dir=None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir,
        )
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        return None


def _parse_receipts(raw: str | None) -> Any:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    try:
        return json.loads(text, parse_constant=_reject_non_finite_constant)
    except json.JSONDecodeError:
        return [item.strip() for item in text.split(",") if item.strip()]


def build_done_payload(args: argparse.Namespace) -> dict[str, Any]:
    """Assemble a DONE.json payload dictionary from CLI arguments."""
    completed_at = str(getattr(args, "completed_at_utc", "") or "").strip()
    completed_u = str(getattr(args, "completed_utc", "") or "").strip()
    payload: dict[str, Any] = {
        "status": str(getattr(args, "status", "") or "").strip(),
        "issue": getattr(args, "issue", None),
        "pr_number": getattr(args, "pr_number", None),
        "pr_url": str(getattr(args, "pr_url", "") or "").strip(),
        "commit_sha": str(getattr(args, "commit_sha", "") or "").strip(),
        "gh_issue_updated": bool(getattr(args, "gh_issue_updated", False)),
    }
    if completed_at:
        payload["completed_at_utc"] = completed_at
    if completed_u:
        payload["completed_utc"] = completed_u
    slot = str(getattr(args, "slot", "") or "").strip()
    if slot:
        payload["slot"] = slot
    conversation_id = str(getattr(args, "conversation_id", "") or "").strip()
    if conversation_id:
        payload["conversation_id"] = conversation_id
    deliverable_path = str(getattr(args, "deliverable_path", "") or "").strip()
    if deliverable_path:
        payload["deliverable_path"] = deliverable_path
    epic = getattr(args, "epic", None)
    if epic is not None:
        payload["epic"] = epic
    branch = str(getattr(args, "branch", "") or "").strip()
    if branch:
        payload["branch"] = branch
    summary = str(getattr(args, "summary", "") or "").strip()
    if summary:
        payload["summary"] = summary
    receipts = _parse_receipts(getattr(args, "receipts", None))
    if receipts is not None:
        payload["receipts"] = receipts
    l3_count = getattr(args, "l3_subagents_count", None)
    if l3_count is not None:
        payload["l3_subagents_count"] = l3_count
    raw_lm = getattr(args, "living_memory", None)
    if isinstance(raw_lm, Mapping):
        payload["living_memory"] = dict(raw_lm)
    elif isinstance(raw_lm, str) and raw_lm.strip():
        try:
            parsed_lm = json.loads(raw_lm, parse_constant=_reject_non_finite_constant)
            if isinstance(parsed_lm, Mapping):
                payload["living_memory"] = dict(parsed_lm)
        except json.JSONDecodeError:
            pass
    if getattr(args, "auto_enrich_closeout", False) and not payload.get("living_memory"):
        payload["living_memory"] = auto_enrich_closeout(
            repo_root=Path.cwd(),
            deliverable_path=payload.get("deliverable_path"),
            receipts=payload.get("receipts"),
            summary=str(payload.get("summary") or ""),
        )
    output_arg = getattr(args, "output", None)
    return normalize_done_payload(payload, output_path=output_arg)


def resolve_execution_mode(dry_run: bool) -> str:
    """Return explicit execution mode label: ``'dry_run'`` or ``'live'``."""
    return "dry_run" if bool(dry_run) else "live"


def build_terminal_push_marker(
    *,
    status: str,
    execution_mode: str,
    ok: bool,
) -> str:
    """Return the guaranteed terminal push marker for a closeout receipt."""
    normalized_status = str(status or "").strip().lower()
    if not ok or normalized_status == "blocked":
        return "[BLOCKED]"
    if execution_mode == "dry_run":
        return "[DRY_RUN_DONE]"
    return "[DONE]"


def build_terminal_push_payload(
    *,
    status: str,
    execution_mode: str,
    ok: bool,
    issue: Any = None,
    pr_number: Any = None,
    summary: str = "",
) -> dict[str, Any]:
    """Build structured terminal push metadata guaranteed on every closeout."""
    marker = build_terminal_push_marker(status=status, execution_mode=execution_mode, ok=ok)
    return {
        "marker": marker,
        "execution_mode": execution_mode,
        "status": str(status or "").strip(),
        "issue": issue,
        "pr_number": pr_number,
        "summary": str(summary or "").strip(),
        "guaranteed": True,
    }


def cmd_finish(
    args: argparse.Namespace,
    *,
    board_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> int:
    """Validate, optionally sync board, and atomically write BOM-less DONE.json."""
    t0 = time.perf_counter()
    output_path = Path(str(getattr(args, "output", "DONE.json") or "DONE.json"))
    dry_run = bool(getattr(args, "dry_run", False))
    execution_mode = resolve_execution_mode(dry_run)
    as_json = bool(getattr(args, "json", False))
    sync_board = bool(getattr(args, "sync_board", False)) or bool(getattr(args, "close", False))
    close_issue = bool(getattr(args, "close", False))
    board_status = str(getattr(args, "board_status", "in-review") or "in-review").strip()
    repo = str(getattr(args, "repo", "") or "").strip()
    ops_dir = getattr(args, "ops_dir", None) or None

    payload = build_done_payload(args)
    if sync_board and getattr(args, "gh_issue_updated", None) is None:
        payload["gh_issue_updated"] = True

    errors = validate_done_payload(payload)
    if errors:
        terminal_push = build_terminal_push_payload(
            status=str(payload.get("status") or "blocked"),
            execution_mode=execution_mode,
            ok=False,
            issue=payload.get("issue"),
            pr_number=payload.get("pr_number"),
            summary="DONE.json schema validation failed",
        )
        err_receipt = {
            "ok": False,
            "error": "DONE.json schema validation failed",
            "validation_errors": errors,
            "output_path": str(output_path),
            "dry_run": dry_run,
            "execution_mode": execution_mode,
            "terminal_push_marker": terminal_push["marker"],
            "terminal_push": terminal_push,
        }
        sys.stderr.write("fractalpus bus finish: validation failed:\n")
        for err in errors:
            sys.stderr.write(f"  - {err}\n")
        if as_json:
            print(json.dumps(err_receipt, indent=2), flush=True)
        _emit_finish_decision_effect(
            action="finish",
            before=f"done:{output_path.name}:absent",
            after="error:validation_failed",
            receipt_id=f"issue-{payload.get('issue', 'invalid')}",
            effective=False,
            ops_dir=ops_dir,
            detail={"errors": errors, "dry_run": dry_run},
        )
        return 2

    board_plan: dict[str, Any] | None = None
    if sync_board:
        cmd = build_board_sync_command(
            issue=int(payload["issue"]),
            board_status=board_status,
            pr_url=str(payload["pr_url"]),
            commit_sha=str(payload["commit_sha"]),
            close=close_issue,
            repo=repo,
            living_memory=payload.get("living_memory") if isinstance(payload.get("living_memory"), Mapping) else None,
        )
        if dry_run:
            board_plan = {
                "ok": True,
                "dry_run": True,
                "planned": True,
                "target_status": "done" if close_issue else board_status,
                "close": close_issue,
                "command": cmd,
            }
        else:
            board_plan = _run_board_sync(cmd, runner=board_runner)
            if not board_plan["ok"]:
                terminal_push = build_terminal_push_payload(
                    status="blocked",
                    execution_mode=execution_mode,
                    ok=False,
                    issue=payload.get("issue"),
                    pr_number=payload.get("pr_number"),
                    summary="GitHub board sync failed",
                )
                err_receipt = {
                    "ok": False,
                    "error": "GitHub board sync failed",
                    "board_sync": board_plan,
                    "output_path": str(output_path),
                    "dry_run": False,
                    "execution_mode": execution_mode,
                    "terminal_push_marker": terminal_push["marker"],
                    "terminal_push": terminal_push,
                }
                sys.stderr.write(
                    f"fractalpus bus finish: board sync failed (rc={board_plan['returncode']}): "
                    f"{board_plan['stderr'] or board_plan['stdout']}\n"
                )
                print(json.dumps(err_receipt, indent=2), flush=True)
                _emit_finish_decision_effect(
                    action="finish",
                    before=f"issue:{payload['issue']}:open",
                    after=f"error:board_sync_rc_{board_plan['returncode']}",
                    receipt_id=f"issue-{payload['issue']}",
                    effective=False,
                    ops_dir=ops_dir,
                    detail={"board_rc": board_plan["returncode"]},
                )
                return 1
            payload["gh_issue_updated"] = True

    written = False
    if not dry_run:
        atomic_write_done_json(output_path, payload)
        written = True

    elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
    terminal_push = build_terminal_push_payload(
        status=str(payload.get("status") or ""),
        execution_mode=execution_mode,
        ok=True,
        issue=payload.get("issue"),
        pr_number=payload.get("pr_number"),
        summary=str(payload.get("summary") or ""),
    )
    receipt: dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "execution_mode": execution_mode,
        "terminal_push_marker": terminal_push["marker"],
        "terminal_push": terminal_push,
        "written": written,
        "output_path": str(output_path),
        "done_payload": payload,
        "elapsed_ms": elapsed_ms,
    }
    if board_plan is not None:
        receipt["board_sync"] = board_plan

    print(json.dumps(receipt, indent=2), flush=True)
    _emit_finish_decision_effect(
        action="finish",
        before=f"issue:{payload['issue']}:in_progress",
        after=f"issue:{payload['issue']}:{'dry_run' if dry_run else payload['status']}",
        receipt_id=f"issue-{payload['issue']}-pr-{payload['pr_number']}",
        effective=not dry_run,
        ops_dir=ops_dir,
        detail={
            "issue": payload["issue"],
            "pr_number": payload["pr_number"],
            "dry_run": dry_run,
            "sync_board": sync_board,
            "elapsed_ms": elapsed_ms,
        },
    )
    return 0


def register_finish_commands(subparsers: Any, org_bus_mod: Any = None) -> None:
    """Register ``fractalpus bus finish`` on the bus subcommand parser."""
    del org_bus_mod
    p = subparsers.add_parser(
        "finish",
        allow_abbrev=False,
        help="Atomically write BOM-less DONE.json, validate schema, and optionally sync GitHub board",
    )
    p.add_argument("--output", default="DONE.json", help="Destination path for DONE.json")
    p.add_argument("--status", required=True, help="Closeout status (e.g. done, pr_ready, merged, blocked)")
    p.add_argument("--issue", type=int, required=True, help="Linked GitHub issue number")
    p.add_argument("--pr-number", dest="pr_number", type=int, required=True, help="Linked Pull Request number")
    p.add_argument("--pr-url", dest="pr_url", required=True, help="Linked Pull Request URL")
    p.add_argument("--commit-sha", dest="commit_sha", required=True, help="Head commit SHA (>=7 hex chars)")
    p.add_argument(
        "--gh-issue-updated",
        dest="gh_issue_updated",
        action="store_true",
        default=None,
        help="Mark gh_issue_updated=true in DONE.json",
    )
    p.add_argument(
        "--no-gh-issue-updated",
        dest="gh_issue_updated",
        action="store_false",
        help="Mark gh_issue_updated=false in DONE.json",
    )
    p.add_argument(
        "--completed-at-utc",
        dest="completed_at_utc",
        default="",
        help="ISO-8601 UTC timestamp (auto-populated if omitted)",
    )
    p.add_argument(
        "--completed-utc",
        dest="completed_utc",
        default="",
        help="ISO-8601 UTC timestamp alias (mirrored with completed_at_utc)",
    )
    p.add_argument("--slot", default="", help="Optional shift/slot name (auto-populated if omitted)")
    p.add_argument(
        "--conversation-id",
        dest="conversation_id",
        default="",
        help="Optional conversation ID (auto-populated if omitted)",
    )
    p.add_argument(
        "--deliverable-path",
        dest="deliverable_path",
        default="",
        help="Optional deliverable path (auto-populated if omitted)",
    )
    p.add_argument("--epic", type=int, default=None, help="Optional parent Epic issue number")
    p.add_argument("--branch", default="", help="Optional git branch name")
    p.add_argument("--summary", default="", help="Optional closeout summary")
    p.add_argument("--receipts", default="", help="Optional JSON or comma-separated verification receipts")
    p.add_argument(
        "--l3-subagents-count",
        dest="l3_subagents_count",
        type=int,
        default=None,
        help="Optional count of L3 subagents used",
    )
    p.add_argument("--sync-board", dest="sync_board", action="store_true", help="Transition GitHub board issue")
    p.add_argument(
        "--board-status",
        dest="board_status",
        default="in-review",
        help="Target board status when --sync-board is set (default: in-review)",
    )
    p.add_argument("--close", action="store_true", help="Close the GitHub issue on merge (implies --sync-board)")
    p.add_argument("--repo", default="", help="Optional GitHub owner/repo override for board sync")
    p.add_argument("--ops-dir", dest="ops_dir", default="", help="Optional .ops directory for telemetry")
    p.add_argument(
        "--living-memory",
        dest="living_memory",
        default="",
        help="Optional JSON object with structured living_memory fields",
    )
    p.add_argument(
        "--auto-enrich-closeout",
        dest="auto_enrich_closeout",
        action="store_true",
        help="Auto-populate living_memory fields (fails open to honest S0 extraction when offline)",
    )
    p.add_argument("--dry-run", dest="dry_run", action="store_true", help="Validate and print plan without mutating")
    p.add_argument("--json", action="store_true", help="Emit structured JSON output")
    p.set_defaults(func=cmd_finish)


register_finish_command = register_finish_commands
BUS_COMMAND_SPEC = BusCommandSpec(
    names=("finish",),
    register=register_finish_commands,
    help="Atomically write BOM-less DONE.json, validate schema, and optionally sync GitHub board",
)
