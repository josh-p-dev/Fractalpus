"""Cross-project swarm transfer using atomic handoff artifacts.

Platform law: ``send_message`` is strictly intra-project (cross-project messaging
is not allowed). Never call cross-project ``send_message`` or cross-project
``bus rebind``. Source children drain in place under fenced globs while the
target-project Pinned L0 begins next-wave disjoint work from the handoff capsule.
"""
from __future__ import annotations

import json
import os
import tempfile
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .launcher import launch_project_l0
from .mailbox import send_mailbox_capsule

SCHEMA_VERSION = "CrossProjectTransferV1"
DRAIN_POLICY = "source_children_drain_in_place"


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text via a sibling temp file and ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(path))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _render_handoff_markdown(
    *,
    transfer_id: str,
    from_l0_cid: str,
    to_project_id: str,
    target_repo_path: str,
    created_utc: str,
    summary: str,
    source_children: list[dict[str, Any]],
    disjoint_file_fences: list[str],
    inbox_message_path: str,
) -> str:
    """Render the target-project ``.ops/TRANSFER_HANDOFF.md`` handoff capsule."""
    lines: list[str] = [
        "# Cross-Project Swarm Transfer Handoff",
        "",
        f"- **Transfer ID:** `{transfer_id}`",
        f"- **Source L0 CID:** `{from_l0_cid}`",
        f"- **Target Project ID:** `{to_project_id}`",
        f"- **Target Repo Path:** `{target_repo_path}`",
        f"- **Created (UTC):** `{created_utc}`",
        f"- **Drain Policy:** `{DRAIN_POLICY}`",
        f"- **Inbox Envelope:** `{inbox_message_path}`",
        "- **Cross-Project `send_message` Used:** `false` (strictly intra-project platform law)",
        "",
        "## Summary",
        "",
        summary.strip() if summary.strip() else "_No additional transfer summary provided._",
        "",
        "## Locked / Fenced Paths (Source Children Drain in Place)",
        "",
    ]
    if disjoint_file_fences:
        for glob_pat in disjoint_file_fences:
            lines.append(f"- `{glob_pat}`")
    else:
        lines.append("- _None specified._")

    lines.extend(["", "## Active Source Children", ""])
    if source_children:
        for idx, child in enumerate(source_children, start=1):
            cid = str(
                child.get("conversation_id")
                or child.get("conversationId")
                or child.get("cid")
                or child.get("slot")
                or f"child-{idx}"
            )
            role = str(child.get("role") or child.get("level") or "worker")
            owned = child.get("owned_globs") or child.get("fences") or []
            if isinstance(owned, (list, tuple)) and owned:
                owned_str = ", ".join(f"`{g}`" for g in owned)
            else:
                owned_str = "_none recorded_"
            lines.append(f"- `{cid}` ({role}) — fenced paths: {owned_str}")
    else:
        lines.append("- _No active source children recorded._")

    lines.extend(
        [
            "",
            "## Next-Wave Disjoint Instructions",
            "",
            "1. Treat every path listed under **Locked / Fenced Paths** as read-only until the corresponding source child drains cleanly in place.",
            "2. Assign new L1/L2/L3/worker lanes strictly to **disjoint, unfenced** paths inside the target repo.",
            "3. Do NOT attempt cross-project `send_message` or cross-project `bus rebind` back to the source L0 CID; communicate only through repo-local `.ops/` artifacts and GitHub PR/issue state.",
            "",
        ]
    )
    return "\n".join(lines)


def transfer_swarm(
    from_l0_cid: str,
    to_project_id: str,
    target_repo_path: str | Path,
    *,
    brief_file: str | Path | None = None,
    disjoint_file_fences: list[str] | None = None,
    source_children: list[dict[str, Any]] | None = None,
    summary: str = "",
    slot: str | None = None,
    title: str | None = None,
    dry_run: bool = False,
    launcher: Callable[..., dict[str, Any]] | None = None,
    signing_key: str | bytes | None = None,
    signed_mailbox: bool = False,
    from_project_id: str = "source-project",
    source_repo_path: str | Path | None = None,
) -> dict[str, Any]:
    """Transfer swarm orchestration to a target project without cross-project RPCs.

    Atomically writes ``.ops/TRANSFER_HANDOFF.md`` and
    ``.ops/cross_project_inbox/<transfer_id>.json`` inside ``target_repo_path``,
    then launches a pinned L0 in the target project.
    """
    norm_from_cid = from_l0_cid.strip() if isinstance(from_l0_cid, str) else ""
    if not norm_from_cid:
        return {
            "ok": False,
            "error": "invalid_from_l0_cid",
            "from_l0_cid": norm_from_cid,
            "to_project_id": to_project_id.strip() if isinstance(to_project_id, str) else "",
            "target_repo_path": str(target_repo_path),
            "cross_project_send_message_used": False,
        }

    norm_to_project = to_project_id.strip() if isinstance(to_project_id, str) else ""
    if not norm_to_project:
        return {
            "ok": False,
            "error": "invalid_to_project_id",
            "from_l0_cid": norm_from_cid,
            "to_project_id": norm_to_project,
            "target_repo_path": str(target_repo_path),
            "cross_project_send_message_used": False,
        }

    repo_p = Path(target_repo_path)
    if not repo_p.exists() or not repo_p.is_dir():
        return {
            "ok": False,
            "error": "repo_path_not_found",
            "from_l0_cid": norm_from_cid,
            "to_project_id": norm_to_project,
            "target_repo_path": str(target_repo_path),
            "cross_project_send_message_used": False,
        }

    resolved_repo = repo_p.resolve()
    fences = [str(f).strip() for f in (disjoint_file_fences or []) if str(f).strip()]
    children = [dict(c) for c in (source_children or []) if isinstance(c, dict)]

    now = datetime.now(timezone.utc)
    transfer_id = f"xfer-{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    created_utc = now.isoformat().replace("+00:00", "Z")

    ops_dir = resolved_repo / ".ops"
    handoff_md_path = ops_dir / "TRANSFER_HANDOFF.md"
    inbox_path = ops_dir / "cross_project_inbox" / f"{transfer_id}.json"

    handoff_md = _render_handoff_markdown(
        transfer_id=transfer_id,
        from_l0_cid=norm_from_cid,
        to_project_id=norm_to_project,
        target_repo_path=str(resolved_repo),
        created_utc=created_utc,
        summary=summary,
        source_children=children,
        disjoint_file_fences=fences,
        inbox_message_path=str(inbox_path),
    )
    _atomic_write_text(handoff_md_path, handoff_md)

    envelope: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "transfer_id": transfer_id,
        "from_l0_cid": norm_from_cid,
        "to_project_id": norm_to_project,
        "target_repo_path": str(resolved_repo),
        "disjoint_file_fences": fences,
        "source_children": children,
        "drain_policy": DRAIN_POLICY,
        "handoff_md_path": str(handoff_md_path),
        "created_utc": created_utc,
    }
    _atomic_write_text(inbox_path, json.dumps(envelope, indent=2) + "\n")

    use_signed_mailbox = bool(signed_mailbox or signing_key is not None)
    mailbox_receipt: dict[str, Any] | None = None
    if use_signed_mailbox:
        if signing_key is None:
            return {
                "ok": False,
                "error": "signing_key_required_for_signed_mailbox",
                "transfer_id": transfer_id,
                "from_l0_cid": norm_from_cid,
                "to_project_id": norm_to_project,
                "target_repo_path": str(resolved_repo),
                "cross_project_send_message_used": False,
            }
        src_repo = Path(source_repo_path).resolve() if source_repo_path is not None else resolved_repo
        mailbox_payload: dict[str, Any] = {
            "transfer_id": transfer_id,
            "drain_policy": DRAIN_POLICY,
            "disjoint_file_fences": fences,
            "source_children": children,
            "summary": summary.strip() if isinstance(summary, str) else "",
        }
        mailbox_receipt = send_mailbox_capsule(
            src_repo,
            resolved_repo,
            from_project_id=from_project_id,
            to_project_id=norm_to_project,
            from_l0_cid=norm_from_cid,
            payload=mailbox_payload,
            signing_key=signing_key,
            topic="swarm_transfer",
        )

    effective_brief: Path = Path(brief_file) if brief_file is not None else handoff_md_path
    launch_fn = launcher if launcher is not None else launch_project_l0
    launch_receipt = launch_fn(
        norm_to_project,
        resolved_repo,
        effective_brief,
        slot=slot,
        title=title,
        dry_run=dry_run,
    )

    result: dict[str, Any] = {
        "ok": bool(launch_receipt.get("ok")),
        "transfer_id": transfer_id,
        "from_l0_cid": norm_from_cid,
        "to_project_id": norm_to_project,
        "target_repo_path": str(resolved_repo),
        "handoff_md_path": str(handoff_md_path),
        "inbox_message_path": str(inbox_path),
        "disjoint_file_fences": fences,
        "drain_policy": DRAIN_POLICY,
        "launch_receipt": launch_receipt,
        "cross_project_send_message_used": False,
    }
    if mailbox_receipt is not None:
        result["signed_mailbox"] = True
        result["mailbox_receipt"] = mailbox_receipt
    return result


__all__ = ["DRAIN_POLICY", "SCHEMA_VERSION", "transfer_swarm"]
