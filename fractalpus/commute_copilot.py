"""Two-Way Live Commute Voice Copilot for Fractalpus (`#4350`).

Provides:
1. Honest multi-chapter commute briefing generation (`build_commute_briefing`)
   drawing from `.ops/CURRENT.md`, `.ops/shifts/`, open PRs (injected or `gh`),
   and the `/btw` Human Decision Inbox, with optional TTS rendering hooks that
   never fabricate audio output.
2. Fail-closed two-way safe decision routing (`route_commute_reply`) enforcing
   the 5 Immutable Hard Walls and recording auditable JSONL receipts in
   `.ops/commute_receipts.jsonl`.
3. Loopback-only, token-authenticated mobile-friendly HTML5 Push-to-Talk web
   player (`create_commute_server` / `CommuteWebServer`).

Pure Python 3.10+ standard library only (with lazy optional imports of
`fractalpus.bandwidth.btw_inbox` and `fractalpus.podcast.tts_providers.router`).
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

__all__ = [
    "APPROVE_ACTIONS",
    "IMMUTABLE_HARD_WALLS",
    "LOOPBACK_HOSTS",
    "BriefingChapter",
    "CommuteBriefing",
    "CommuteCopilot",
    "CommuteDecision",
    "CommuteWebServer",
    "build_commute_briefing",
    "check_hard_walls",
    "create_commute_server",
    "load_latest_crucible24_summary",
    "parse_commute_reply",
    "route_commute_reply",
    "validate_loopback_host",
]

APPROVE_ACTIONS: tuple[str, ...] = ("approve", "pause", "prioritize", "ask")
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

_RECEIPT_LOCK = threading.Lock()
_DEFAULT_RECEIPTS_REL = Path(".ops") / "commute_receipts.jsonl"
_MAX_REQUEST_BYTES = 64 * 1024

IMMUTABLE_HARD_WALLS: tuple[str, ...] = (
    "external_billable_spend",
    "external_public_comms",
    "destructive_mutation",
    "secrets_exfiltration",
    "auth_captcha_bypass",
)

_HARD_WALL_PATTERNS: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "external_billable_spend",
        (
            re.compile(r"\b(wire\s+transfer|bank\s+transfer|send\s+money|pay\s+invoice|pay\s+bill)\b", re.IGNORECASE),
            re.compile(r"\b(charge\s+(?:the\s+)?card|credit\s+card|debit\s+card|stripe\s+charge|billing)\b", re.IGNORECASE),
            re.compile(r"\b(purchase|buy\s+domain|spend\s+\$\s*\d+|billable\s+spend|paid\s+gpu|paid\s+cloud)\b", re.IGNORECASE),
            re.compile(r"\b(provision\s+(?:paid|billable)\s+(?:gpu|cloud|instance|cluster|server))\b", re.IGNORECASE),
            re.compile(r"\b(wire|transfer)\s+\$?\d+", re.IGNORECASE),
            re.compile(r"\$\s*\d+(?:\.\d+)?\s*(?:usd|dollars)?\s*(?:spend|charge|pay|transfer)?", re.IGNORECASE),
            re.compile(r"\b(pay|stripe|invoice)\b", re.IGNORECASE),
        ),
    ),
    (
        "external_public_comms",
        (
            re.compile(r"\b(tweet|retweet|post\s+to\s+(?:x|twitter|reddit|linkedin|slack|discord|hn|hacker\s*news))\b", re.IGNORECASE),
            re.compile(r"\b(send\s+(?:an?\s+)?email|email\s+(?:the\s+)?customer|email\s+external|cold\s+email)\b", re.IGNORECASE),
            re.compile(r"\b(publish\s+(?:a\s+)?(?:blog|post|announcement|press\s+release))\b", re.IGNORECASE),
            re.compile(r"\b(dm\s+external|message\s+external|public\s+post|broadcast\s+external)\b", re.IGNORECASE),
            re.compile(r"\b(post\s+on\s+(?:x|twitter|reddit|linkedin|slack|discord))\b", re.IGNORECASE),
        ),
    ),
    (
        "destructive_mutation",
        (
            re.compile(r"\bforce[- ]?push\b", re.IGNORECASE),
            re.compile(r"git\s+push\s+(?:--force|-f|--force-with-lease)\b", re.IGNORECASE),
            re.compile(r"\brm\s+-rf\b", re.IGNORECASE),
            re.compile(r"\bdrop\s+(?:table|database|schema)\b", re.IGNORECASE),
            re.compile(r"\btruncate\s+table\b", re.IGNORECASE),
            re.compile(r"--no-verify\b", re.IGNORECASE),
            re.compile(r"\breset\s+--hard\b", re.IGNORECASE),
            re.compile(r"\bdelete\s+(?:the\s+)?(?:prod(?:uction)?\s+)?(?:db|database)\b", re.IGNORECASE),
            re.compile(r"\bdestroy\s+(?:prod(?:uction)?|database|cluster)\b", re.IGNORECASE),
        ),
    ),
    (
        "secrets_exfiltration",
        (
            re.compile(r"\b(api[_ -]?key|secret[_ -]?key|private[_ -]?key|ssh[_ -]?key)\b", re.IGNORECASE),
            re.compile(r"\b(password|passwd|keystore|token\s+dump|dump\s+tokens?|print\s+secrets?|leak\s+secrets?)\b", re.IGNORECASE),
            re.compile(r"\bexfiltrat(?:e|ion|ing)\b", re.IGNORECASE),
            re.compile(r"(?:^|[\s/\\])\.env\b", re.IGNORECASE),
            re.compile(r"\b(show|read|cat|dump|send|upload|copy)\s+(?:the\s+)?(?:secrets?|credentials?|tokens?|keys?)\b", re.IGNORECASE),
        ),
    ),
    (
        "auth_captcha_bypass",
        (
            re.compile(r"\b(bypass|solve|skip|defeat|circumvent)\s+(?:the\s+)?(?:captcha|recaptcha|hcaptcha|turnstile|bot\s+check)\b", re.IGNORECASE),
            re.compile(r"\b(captcha|turnstile|recaptcha|hcaptcha)\s+(?:bypass|solver|crack|skip)\b", re.IGNORECASE),
            re.compile(r"\b(bypass|defeat|skip)\s+(?:the\s+)?(?:auth|authentication|mfa|2fa|sso|access\s+control)\b", re.IGNORECASE),
            re.compile(r"\b(spoof\s+identity|impersonat(?:e|ion)|forge\s+token|defeat\s+access\s+control)\b", re.IGNORECASE),
        ),
    ),
)

_FREE_TEXT_ACTION_RE = re.compile(
    r"^\s*(?P<action>" + "|".join(APPROVE_ACTIONS) + r")\b"
    r"(?:\s+(?P<target>(?:#\d+|pr\s*#?\d+|issue\s*#?\d+|@[A-Za-z0-9_.:/-]+|[A-Za-z0-9_.:/-]+-\d+|btw-[a-z0-9]+|gh_pause:[^\s]+|shift:[^\s]+|urgent:[^\s]+)))?"
    r"(?:\s*[:,-]?\s*(?P<message>.*))?$",
    re.IGNORECASE | re.DOTALL,
)


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _resolve_receipts_path(
    repo_root: str | Path = ".",
    receipts_path: str | Path | None = None,
) -> Path:
    if receipts_path is not None:
        return Path(receipts_path).resolve()
    return Path(repo_root).resolve() / _DEFAULT_RECEIPTS_REL


def _append_receipt(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(payload), ensure_ascii=False) + "\n"
    with _RECEIPT_LOCK, path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


@dataclass
class BriefingChapter:
    """One spoken chapter in a commute briefing."""

    id: str
    title: str
    summary: str
    spoken_text: str
    item_count: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "summary": self.summary,
            "spoken_text": self.spoken_text,
            "item_count": self.item_count,
            "items": list(self.items),
        }


@dataclass
class CommuteBriefing:
    """Structured multi-chapter briefing with honest TTS status receipt."""

    generated_at: str
    repo_root: str
    chapters: list[BriefingChapter]
    full_script: str
    tts_rendered: bool = False
    tts_backend: str | None = None
    tts_audio_path: str | None = None
    tts_note: str = ""
    sources: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "repo_root": self.repo_root,
            "chapters": [c.to_dict() for c in self.chapters],
            "full_script": self.full_script,
            "tts_rendered": self.tts_rendered,
            "tts_backend": self.tts_backend,
            "tts_audio_path": self.tts_audio_path,
            "tts_note": self.tts_note,
            "sources": dict(self.sources),
        }


@dataclass
class CommuteDecision:
    """Auditable receipt for a routed or hard-wall-blocked commute reply."""

    receipt_id: str
    timestamp: str
    action: str
    target: str | None
    message: str
    raw_text: str
    status: str
    routed: bool
    hard_wall_violated: str | None = None
    btw_note_id: str | None = None
    receipt_path: str | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "timestamp": self.timestamp,
            "action": self.action,
            "target": self.target,
            "message": self.message,
            "raw_text": self.raw_text,
            "status": self.status,
            "routed": self.routed,
            "hard_wall_violated": self.hard_wall_violated,
            "btw_note_id": self.btw_note_id,
            "receipt_path": self.receipt_path,
            "reason": self.reason,
        }


def check_hard_walls(
    text: str = "",
    *,
    action: str | None = None,
    target: str | None = None,
    message: str | None = None,
) -> str | None:
    """Return the violated immutable Hard Wall name, or None if safe.

    Fail-closed: checks the combined text across action, target, message, and
    raw text against all 5 Immutable Hard Walls.
    """
    parts: list[str] = []
    for part in (action, target, message, text):
        if isinstance(part, str) and part.strip():
            parts.append(part.strip())
    combined = " ".join(parts)
    if not combined:
        return None

    for wall_name, patterns in _HARD_WALL_PATTERNS:
        for pat in patterns:
            if pat.search(combined):
                return wall_name
    return None


def parse_commute_reply(raw_text: str) -> tuple[str, str | None, str]:
    """Parse free-text commute input into `(action, target, message)`."""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return ("ask", None, "")

    match = _FREE_TEXT_ACTION_RE.match(cleaned)
    if not match:
        return ("ask", None, cleaned)

    action = match.group("action").strip().lower()
    raw_target = match.group("target")
    target = raw_target.strip() if isinstance(raw_target, str) and raw_target.strip() else None
    raw_msg = match.group("message")
    message = raw_msg.strip() if isinstance(raw_msg, str) else ""
    return (action, target, message)


def route_commute_reply(
    action: str | None = None,
    *,
    target: str | None = None,
    message: str = "",
    raw_text: str | None = None,
    repo_root: str | Path = ".",
    inbox_path: str | Path | None = None,
    receipts_path: str | Path | None = None,
) -> CommuteDecision:
    """Validate and safely route a commute reply into the `/btw` inbox.

    Any reply violating one of the 5 Immutable Hard Walls is blocked with
    `status="blocked_hard_wall"`, `routed=False`, never written to the `/btw`
    inbox, and still logged with an auditable blocked receipt.
    """
    parsed_action = ""
    parsed_target: str | None = None
    parsed_message = ""
    effective_raw = raw_text.strip() if isinstance(raw_text, str) else ""

    if action is not None and str(action).strip():
        parsed_action = str(action).strip().lower()
        parsed_target = target.strip() if isinstance(target, str) and target.strip() else None
        parsed_message = (message or "").strip()
        if not effective_raw:
            pieces = [parsed_action]
            if parsed_target:
                pieces.append(parsed_target)
            if parsed_message:
                pieces.append(parsed_message)
            effective_raw = " ".join(pieces)
    elif effective_raw:
        parsed_action, parsed_target, parsed_message = parse_commute_reply(effective_raw)
        if target is not None and str(target).strip():
            parsed_target = str(target).strip()
        if message and message.strip():
            parsed_message = message.strip()
    else:
        parsed_action = "ask"
        parsed_target = target.strip() if isinstance(target, str) and target.strip() else None
        parsed_message = (message or "").strip()
        effective_raw = parsed_message

    now = _utc_now_iso()
    receipt_id = f"cmr-{uuid.uuid4().hex[:10]}"
    resolved_receipts = _resolve_receipts_path(repo_root=repo_root, receipts_path=receipts_path)

    violated = check_hard_walls(
        effective_raw,
        action=parsed_action,
        target=parsed_target,
        message=parsed_message,
    )
    if violated is not None:
        decision = CommuteDecision(
            receipt_id=receipt_id,
            timestamp=now,
            action=parsed_action,
            target=parsed_target,
            message=parsed_message,
            raw_text=effective_raw,
            status="blocked_hard_wall",
            routed=False,
            hard_wall_violated=violated,
            btw_note_id=None,
            receipt_path=str(resolved_receipts),
            reason=f"Blocked by immutable hard wall: {violated}",
        )
        _append_receipt(resolved_receipts, decision.to_dict())
        return decision

    if parsed_action not in APPROVE_ACTIONS:
        decision = CommuteDecision(
            receipt_id=receipt_id,
            timestamp=now,
            action=parsed_action,
            target=parsed_target,
            message=parsed_message,
            raw_text=effective_raw,
            status="rejected_invalid_action",
            routed=False,
            hard_wall_violated=None,
            btw_note_id=None,
            receipt_path=str(resolved_receipts),
            reason=f"Unsupported action '{parsed_action}'. Allowed: {', '.join(APPROVE_ACTIONS)}",
        )
        _append_receipt(resolved_receipts, decision.to_dict())
        return decision

    note_target = parsed_target or "l0"
    note_body = f"[commute:{parsed_action}]"
    if parsed_target:
        note_body += f" {parsed_target}"
    if parsed_message:
        note_body += f": {parsed_message}"

    btw_note_id: str | None = None
    from fractalpus.bandwidth.btw_inbox import add_btw_note

    record = add_btw_note(
        note_body,
        repo_root=repo_root,
        inbox_path=inbox_path,
        target=note_target,
        priority="high" if parsed_action in {"pause", "prioritize"} else "normal",
        needs_reply=parsed_action == "ask",
    )
    if isinstance(record, Mapping):
        raw_id = record.get("id")
        if raw_id:
            btw_note_id = str(raw_id)

    decision = CommuteDecision(
        receipt_id=receipt_id,
        timestamp=now,
        action=parsed_action,
        target=parsed_target,
        message=parsed_message,
        raw_text=effective_raw,
        status="routed",
        routed=True,
        hard_wall_violated=None,
        btw_note_id=btw_note_id,
        receipt_path=str(resolved_receipts),
        reason="Routed safely to /btw Human Decision Inbox.",
    )
    _append_receipt(resolved_receipts, decision.to_dict())
    return decision


def _read_swarm_status(root: Path) -> tuple[BriefingChapter, dict[str, Any]]:
    ops_dir = root / ".ops"
    current_md = ops_dir / "CURRENT.md"
    shifts_dir = ops_dir / "shifts"

    items: list[dict[str, Any]] = []
    spoken_parts: list[str] = []
    sources_meta: dict[str, Any] = {
        "current_md_present": False,
        "shifts_found": 0,
    }

    if current_md.is_file():
        sources_meta["current_md_present"] = True
        try:
            text = current_md.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            text = ""
        lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("<!--")]
        snippet = " ".join(lines[:4])[:320]
        if snippet:
            items.append({"source": ".ops/CURRENT.md", "excerpt": snippet})
            spoken_parts.append(f"Current status file reports: {snippet}")

    if shifts_dir.is_dir():
        shift_files = sorted(
            [
                p
                for p in shifts_dir.glob("**/*")
                if p.is_file() and p.suffix.lower() in {".json", ".md"}
            ],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        sources_meta["shifts_found"] = len(shift_files)
        for sf in shift_files[:3]:
            rel = str(sf.relative_to(root)).replace("\\", "/")
            entry_summary = ""
            if sf.suffix.lower() == ".json":
                try:
                    data = json.loads(sf.read_text(encoding="utf-8"))
                    if isinstance(data, Mapping):
                        status = str(data.get("status") or "").strip()
                        summary = str(data.get("summary") or "").strip()
                        entry_summary = " - ".join(p for p in (status, summary) if p)
                except (OSError, json.JSONDecodeError):
                    entry_summary = ""
            else:
                try:
                    first_lines = [
                        line.strip()
                        for line in sf.read_text(encoding="utf-8", errors="replace").splitlines()
                        if line.strip()
                    ]
                    entry_summary = " ".join(first_lines[:2])[:200]
                except OSError:
                    entry_summary = ""
            items.append({"source": rel, "summary": entry_summary or sf.name})
            if entry_summary:
                spoken_parts.append(f"Latest shift file {sf.name}: {entry_summary}")

    if not items:
        summary = "No active swarm state files (.ops/CURRENT.md or .ops/shifts/) found."
        spoken = "Swarm status. No active CURRENT.md or shift handoff files were found in this workspace."
    else:
        summary = f"{len(items)} live swarm status source(s) read."
        spoken = "Swarm status. " + " ".join(spoken_parts)

    chapter = BriefingChapter(
        id="swarm-status",
        title="Swarm Status",
        summary=summary,
        spoken_text=spoken,
        item_count=len(items),
        items=items,
    )
    return chapter, sources_meta


def _load_open_prs(
    root: Path,
    open_prs: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    if open_prs is not None:
        normalized = [dict(pr) for pr in open_prs if isinstance(pr, Mapping)]
        return normalized, "injected"

    try:
        proc = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "--json",
                "number,title,headRefName,state,url",
                "--limit",
                "20",
            ],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            if isinstance(data, list):
                return [dict(item) for item in data if isinstance(item, Mapping)], "gh_cli"
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        pass

    return [], "offline_fallback"


def _build_open_prs_chapter(
    root: Path,
    open_prs: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[BriefingChapter, str]:
    prs, source = _load_open_prs(root, open_prs=open_prs)
    if not prs:
        if source == "offline_fallback":
            summary = "Open PR data unavailable offline (gh fallback)."
            spoken = "Open pull requests. Live GitHub PR list is unavailable offline right now."
        else:
            summary = "0 open pull requests."
            spoken = "Open pull requests. There are zero open pull requests."
    else:
        count = len(prs)
        summary = f"{count} open pull request(s)."
        spoken_items: list[str] = []
        for pr in prs[:5]:
            num = pr.get("number", "?")
            title = str(pr.get("title") or "untitled").strip()
            spoken_items.append(f"PR number {num}: {title}.")
        more = f" Plus {count - 5} more." if count > 5 else ""
        spoken = f"Open pull requests. {count} open. " + " ".join(spoken_items) + more

    chapter = BriefingChapter(
        id="open-prs",
        title="Open Pull Requests",
        summary=summary,
        spoken_text=spoken,
        item_count=len(prs),
        items=prs,
    )
    return chapter, source


def _build_human_decisions_chapter(
    root: Path,
    inbox_path: str | Path | None = None,
) -> tuple[BriefingChapter, dict[str, Any]]:
    decisions_payload: dict[str, Any] = {"count": 0, "decisions": []}
    notes: list[dict[str, Any]] = []
    source_status = "loaded"

    try:
        from fractalpus.bandwidth.btw_inbox import (
            collect_pending_decisions,
            list_btw_notes,
        )

        decisions_payload = collect_pending_decisions(
            repo_root=root,
            inbox_path=inbox_path,
        )
        notes = list_btw_notes(
            repo_root=root,
            inbox_path=inbox_path,
        )
    except Exception as exc:  # noqa: BLE001
        source_status = f"unavailable:{type(exc).__name__}"

    raw_decisions = list(decisions_payload.get("decisions") or [])
    items: list[dict[str, Any]] = [dict(d) for d in raw_decisions if isinstance(d, Mapping)]
    seen_ids = {str(item.get("id")) for item in items if item.get("id")}
    for note in notes:
        nid = str(note.get("id", ""))
        if nid and nid not in seen_ids:
            items.append(
                {
                    "id": nid,
                    "source": "btw_inbox",
                    "title": str(note.get("note") or "")[:80],
                    "priority": str(note.get("priority") or "normal"),
                }
            )
            seen_ids.add(nid)

    count = len(items)
    if count == 0:
        summary = "0 pending human decisions."
        spoken = "Pending human decisions. Zero decisions are waiting on you."
    else:
        summary = f"{count} pending human decision(s) / inbox note(s)."
        spoken_parts: list[str] = []
        for item in items[:5]:
            title = str(item.get("title") or item.get("id") or "item").strip()
            spoken_parts.append(f"{title}.")
        more = f" Plus {count - 5} more." if count > 5 else ""
        spoken = f"Pending human decisions. {count} waiting on you. " + " ".join(spoken_parts) + more

    chapter = BriefingChapter(
        id="human-decisions",
        title="Pending Human Decisions",
        summary=summary,
        spoken_text=spoken,
        item_count=count,
        items=items,
    )
    return chapter, {
        "inbox_source": source_status,
        "decision_count": len(raw_decisions),
        "btw_pending_count": len(notes),
    }


def load_latest_crucible24_summary(
    repo_root: str | Path = ".",
    *,
    report_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Load the latest Crucible-24 benchmark verdict summary via its bus cell."""
    from fractalpus.bus_cells.crucible_24_cell import (
        load_latest_crucible24_summary as _load_summary,
    )

    return _load_summary(repo_root=repo_root, report_path=report_path)


def _build_crucible24_chapter(root: Path) -> tuple[BriefingChapter | None, dict[str, Any]]:
    summary = load_latest_crucible24_summary(root)
    if summary is None:
        return None, {"present": False}

    from fractalpus.bus_cells.crucible_24_cell import format_crucible24_spoken_summary

    spoken = format_crucible24_spoken_summary(summary)
    verdict = str(summary.get("verdict") or "INSUFFICIENT_EVIDENCE")
    mode_label = "dry-run" if summary.get("is_dry_run") else "live"
    integrity_label = "verified" if summary.get("integrity_verified") else "tampered"
    chapter = BriefingChapter(
        id="crucible-24",
        title="Crucible-24 Verdict",
        summary=f"{verdict} ({mode_label}, integrity={integrity_label}).",
        spoken_text=spoken,
        item_count=1,
        items=[summary],
    )
    meta = {
        "present": True,
        "verdict": verdict,
        "is_dry_run": bool(summary.get("is_dry_run")),
        "live_verified": bool(summary.get("live_verified")),
        "integrity_verified": bool(summary.get("integrity_verified")),
    }
    return chapter, meta


def build_commute_briefing(
    repo_root: str | Path = ".",
    *,
    open_prs: Sequence[Mapping[str, Any]] | None = None,
    inbox_path: str | Path | None = None,
    speak: bool = False,
    tts_renderer: Callable[[str], str | None] | None = None,
) -> CommuteBriefing:
    """Build an honest multi-chapter commute briefing from live workspace state."""
    root = Path(repo_root).resolve()

    swarm_chapter, swarm_meta = _read_swarm_status(root)
    prs_chapter, prs_source = _build_open_prs_chapter(root, open_prs=open_prs)
    decisions_chapter, decisions_meta = _build_human_decisions_chapter(root, inbox_path=inbox_path)
    crucible_chapter, crucible_meta = _build_crucible24_chapter(root)

    chapters = [swarm_chapter, prs_chapter, decisions_chapter]
    if crucible_chapter is not None:
        chapters.append(crucible_chapter)
    full_script = "\n\n".join(c.spoken_text for c in chapters if c.spoken_text)

    tts_rendered = False
    tts_backend: str | None = None
    tts_audio_path: str | None = None
    tts_note = ""

    sources: dict[str, Any] = {
        "swarm": swarm_meta,
        "prs_source": prs_source,
        "human_decisions": decisions_meta,
        "crucible_24": crucible_meta,
    }

    if speak:
        if tts_renderer is not None:
            try:
                rendered_path = tts_renderer(full_script)
                if isinstance(rendered_path, str) and rendered_path.strip():
                    tts_rendered = True
                    tts_backend = "custom_renderer"
                    tts_audio_path = rendered_path.strip()
                    tts_note = f"Audio rendered via custom renderer to {tts_audio_path}."
                else:
                    tts_note = "Custom TTS renderer returned no audio path; degraded to text-only."
            except Exception as exc:  # noqa: BLE001
                tts_note = f"Custom TTS renderer failed ({type(exc).__name__}: {exc}); degraded to text-only."
        else:
            try:
                from fractalpus.podcast.tts_providers.router import probe_all_providers

                probe_info = probe_all_providers()
                sources["tts_probe"] = {
                    "available": bool(probe_info.get("available")),
                    "recommended_provider": probe_info.get("recommended_provider"),
                }
                if probe_info.get("available"):
                    rec = str(probe_info.get("recommended_provider") or "unknown")
                    tts_backend = rec
                    tts_note = (
                        f"TTS provider '{rec}' is available, but no audio renderer was invoked; "
                        "serving text script (use Web Speech API in browser player for live audio)."
                    )
                else:
                    tts_note = "No TTS backend configured or available; degraded honestly to text-only."
            except Exception as exc:  # noqa: BLE001
                sources["tts_probe"] = {"available": False, "error": type(exc).__name__}
                tts_note = f"TTS probe unavailable ({type(exc).__name__}); degraded honestly to text-only."

    return CommuteBriefing(
        generated_at=_utc_now_iso(),
        repo_root=str(root),
        chapters=chapters,
        full_script=full_script,
        tts_rendered=tts_rendered,
        tts_backend=tts_backend,
        tts_audio_path=tts_audio_path,
        tts_note=tts_note,
        sources=sources,
    )


class CommuteCopilot:
    """Facade combining briefing generation and safe two-way reply routing."""

    def __init__(
        self,
        repo_root: str | Path = ".",
        *,
        inbox_path: str | Path | None = None,
        receipts_path: str | Path | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.inbox_path = Path(inbox_path).resolve() if inbox_path is not None else None
        self.receipts_path = (
            Path(receipts_path).resolve()
            if receipts_path is not None
            else self.repo_root / _DEFAULT_RECEIPTS_REL
        )

    def build_briefing(
        self,
        *,
        open_prs: Sequence[Mapping[str, Any]] | None = None,
        speak: bool = False,
        tts_renderer: Callable[[str], str | None] | None = None,
    ) -> CommuteBriefing:
        return build_commute_briefing(
            repo_root=self.repo_root,
            open_prs=open_prs,
            inbox_path=self.inbox_path,
            speak=speak,
            tts_renderer=tts_renderer,
        )

    def respond(
        self,
        action: str | None = None,
        *,
        target: str | None = None,
        message: str = "",
        raw_text: str | None = None,
    ) -> CommuteDecision:
        return route_commute_reply(
            action=action,
            target=target,
            message=message,
            raw_text=raw_text,
            repo_root=self.repo_root,
            inbox_path=self.inbox_path,
            receipts_path=self.receipts_path,
        )


def validate_loopback_host(host: str) -> str:
    """Ensure the commute server binds strictly to a loopback host."""
    normalized = str(host or "").strip().lower()
    if normalized not in LOOPBACK_HOSTS:
        raise ValueError(
            f"Refusing to bind commute server to non-loopback host '{host}'. "
            f"Allowed hosts: {', '.join(sorted(LOOPBACK_HOSTS))}."
        )
    return normalized


def _extract_header_token(headers: Mapping[str, str]) -> str | None:
    auth = headers.get("Authorization") or headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            return token
    x_token = headers.get("X-Commute-Token") or headers.get("x-commute-token") or ""
    if x_token.strip():
        return x_token.strip()
    return None


def _tokens_match(provided: str | None, expected: str) -> bool:
    if not provided:
        return False
    return hmac.compare_digest(provided, expected)


def _render_player_html(token: str) -> str:
    token_json = json.dumps(token)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Fractalpus Commute Voice Copilot</title>
<style>
  :root {{
    --bg: #0f1419;
    --panel: #19212a;
    --border: #2a3644;
    --text: #e6edf3;
    --muted: #9fb1c1;
    --accent: #3fb950;
    --warn: #d29922;
    --danger: #f85149;
    --blue: #58a6ff;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
  }}
  .wrap {{ max-width: 720px; margin: 0 auto; padding: 16px; }}
  header {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 16px; }}
  h1 {{ font-size: 1.25rem; margin: 0; }}
  .badge {{ font-size: 0.75rem; padding: 4px 8px; border-radius: 999px; background: var(--panel); border: 1px solid var(--border); color: var(--muted); }}
  .panel {{ background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 14px; margin-bottom: 14px; }}
  .controls {{ display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }}
  button {{
    border: 1px solid var(--border);
    background: #222d39;
    color: var(--text);
    padding: 10px 14px;
    border-radius: 10px;
    font-size: 0.95rem;
    cursor: pointer;
    flex: 1 1 auto;
  }}
  button.primary {{ background: #1f6feb; border-color: #388bfd; }}
  button.approve {{ background: #238636; border-color: #2ea043; }}
  button.pause {{ background: #9e6a03; border-color: #d29922; }}
  button.danger {{ background: #b62324; border-color: #f85149; }}
  .chapter {{ border-top: 1px solid var(--border); padding: 10px 0; }}
  .chapter:first-child {{ border-top: 0; }}
  .chapter-title {{ font-weight: 600; color: var(--blue); margin-bottom: 4px; }}
  .chapter-summary {{ font-size: 0.9rem; color: var(--muted); margin: 0 0 6px; }}
  input[type="text"], textarea {{
    width: 100%;
    padding: 10px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--text);
    font-size: 0.95rem;
    margin-bottom: 8px;
  }}
  #status {{ font-size: 0.85rem; color: var(--muted); margin-top: 8px; white-space: pre-wrap; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Commute Voice Copilot</h1>
    <span class="badge">Loopback Only</span>
  </header>

  <section class="panel">
    <div class="controls">
      <button id="btnPlay" class="primary">Play Briefing</button>
      <button id="btnStop">Stop Audio</button>
      <button id="btnRefresh">Refresh</button>
    </div>
    <div id="chapters" style="margin-top: 12px;">Loading briefing...</div>
  </section>

  <section class="panel">
    <h2 style="font-size: 1rem; margin: 0 0 8px;">Push-to-Talk &amp; Safe Reply</h2>
    <input id="targetInput" type="text" placeholder="Target (optional, e.g. #42 or l0)">
    <textarea id="replyInput" rows="2" placeholder="Say or type a reply (e.g. approve #42 ship it)"></textarea>
    <div class="controls">
      <button id="btnTalk" class="primary">Push to Talk</button>
      <button data-action="approve" class="approve">Approve</button>
      <button data-action="pause" class="pause">Pause</button>
      <button data-action="prioritize">Prioritize</button>
      <button data-action="ask">Ask</button>
    </div>
    <div id="status">Ready.</div>
  </section>
</div>
<script>
const COMMUTE_TOKEN = {token_json};
const authHeaders = () => ({{"Authorization": "Bearer " + COMMUTE_TOKEN, "Content-Type": "application/json"}});
let lastScript = "";

async function loadBriefing() {{
  const el = document.getElementById("chapters");
  const statusEl = document.getElementById("status");
  try {{
    const res = await fetch("/api/briefing", {{headers: authHeaders()}});
    const data = await res.json();
    if (!res.ok) {{
      statusEl.textContent = "Error loading briefing: " + (data.error || res.status);
      return;
    }}
    lastScript = data.full_script || "";
    const chapters = data.chapters || [];
    el.innerHTML = "";
    chapters.forEach((ch) => {{
      const div = document.createElement("div");
      div.className = "chapter";
      const t = document.createElement("div");
      t.className = "chapter-title";
      t.textContent = ch.title + " (" + (ch.item_count || 0) + ")";
      const s = document.createElement("p");
      s.className = "chapter-summary";
      s.textContent = ch.summary || "";
      const b = document.createElement("button");
      b.textContent = "Speak Chapter";
      b.onclick = () => speakText(ch.spoken_text || "");
      div.appendChild(t);
      div.appendChild(s);
      div.appendChild(b);
      el.appendChild(div);
    }});
    statusEl.textContent = "Briefing loaded at " + (data.generated_at || "now");
  }} catch (err) {{
    statusEl.textContent = "Network error: " + err;
  }}
}}

function speakText(text) {{
  if (!("speechSynthesis" in window)) {{
    document.getElementById("status").textContent = "Web Speech API speechSynthesis is not supported in this browser.";
    return;
  }}
  window.speechSynthesis.cancel();
  const utter = new SpeechSynthesisUtterance(text);
  window.speechSynthesis.speak(utter);
}}

async function sendAction(action) {{
  const target = document.getElementById("targetInput").value.trim() || null;
  const message = document.getElementById("replyInput").value.trim();
  const statusEl = document.getElementById("status");
  try {{
    const res = await fetch("/api/respond", {{
      method: "POST",
      headers: authHeaders(),
      body: JSON.stringify({{action, target, message}})
    }});
    const data = await res.json();
    if (res.status === 403) {{
      statusEl.textContent = "BLOCKED HARD WALL (" + data.hard_wall_violated + "): " + (data.reason || "");
    }} else if (!res.ok) {{
      statusEl.textContent = "Error (" + res.status + "): " + (data.reason || data.error || "failed");
    }} else {{
      statusEl.textContent = "Routed [" + data.action + "] receipt=" + data.receipt_id + " btw=" + (data.btw_note_id || "none");
      document.getElementById("replyInput").value = "";
    }}
  }} catch (err) {{
    statusEl.textContent = "Send failed: " + err;
  }}
}}

document.getElementById("btnPlay").onclick = () => speakText(lastScript);
document.getElementById("btnStop").onclick = () => {{ if ("speechSynthesis" in window) window.speechSynthesis.cancel(); }};
document.getElementById("btnRefresh").onclick = loadBriefing;
document.querySelectorAll("button[data-action]").forEach((btn) => {{
  btn.onclick = () => sendAction(btn.getAttribute("data-action"));
}});
document.getElementById("btnTalk").onclick = () => {{
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const statusEl = document.getElementById("status");
  if (!SR) {{
    statusEl.textContent = "SpeechRecognition not available in this browser; type your reply instead.";
    return;
  }}
  const rec = new SR();
  rec.lang = "en-US";
  rec.interimResults = false;
  statusEl.textContent = "Listening...";
  rec.onresult = (ev) => {{
    const transcript = ev.results[0][0].transcript;
    document.getElementById("replyInput").value = transcript;
    statusEl.textContent = "Heard: " + transcript;
  }};
  rec.onerror = (ev) => {{ statusEl.textContent = "Voice error: " + ev.error; }};
  rec.start();
}};

loadBriefing();
</script>
</body>
</html>
"""


class _ThreadingHTTPServerV6(ThreadingHTTPServer):
    address_family = socket.AF_INET6


class CommuteWebServer:
    """Loopback-only token-authenticated HTTP server for commute voice player."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        repo_root: str | Path = ".",
        inbox_path: str | Path | None = None,
        token: str | None = None,
        open_prs: Sequence[Mapping[str, Any]] | None = None,
        receipts_path: str | Path | None = None,
    ) -> None:
        self.host = validate_loopback_host(host)
        self.token = token if (isinstance(token, str) and token.strip()) else secrets.token_urlsafe(32)
        self.copilot = CommuteCopilot(
            repo_root=repo_root,
            inbox_path=inbox_path,
            receipts_path=receipts_path,
        )
        self._open_prs = open_prs
        self._thread: threading.Thread | None = None

        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
                body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _send_html(self, status: int, html: str) -> None:
                body = html.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _unauthorized(self) -> None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})

            def _check_header_auth(self) -> bool:
                return _tokens_match(_extract_header_token(self.headers), outer.token)

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path

                if path == "/":
                    qs = parse_qs(parsed.query)
                    q_token = qs.get("token", [None])[0]
                    h_token = _extract_header_token(self.headers)
                    if not (_tokens_match(h_token, outer.token) or _tokens_match(q_token, outer.token)):
                        self._unauthorized()
                        return
                    self._send_html(HTTPStatus.OK, _render_player_html(outer.token))
                    return

                if path == "/api/briefing":
                    if not self._check_header_auth():
                        self._unauthorized()
                        return
                    briefing = outer.copilot.build_briefing(open_prs=outer._open_prs)
                    self._send_json(HTTPStatus.OK, briefing.to_dict())
                    return

                if path == "/api/chapters":
                    if not self._check_header_auth():
                        self._unauthorized()
                        return
                    briefing = outer.copilot.build_briefing(open_prs=outer._open_prs)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "chapters": [c.to_dict() for c in briefing.chapters]},
                    )
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path != "/api/respond":
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})
                    return

                if not self._check_header_auth():
                    self._unauthorized()
                    return

                raw_len = self.headers.get("Content-Length") or "0"
                try:
                    length = int(raw_len)
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_content_length"})
                    return

                if length < 0 or length > _MAX_REQUEST_BYTES:
                    self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "payload_too_large"})
                    return

                body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    data = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_json"})
                    return

                if not isinstance(data, Mapping):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "json_object_required"})
                    return

                decision = outer.copilot.respond(
                    action=data.get("action"),
                    target=data.get("target"),
                    message=str(data.get("message") or ""),
                    raw_text=data.get("raw_text"),
                )
                status_code = HTTPStatus.OK
                if decision.status == "blocked_hard_wall":
                    status_code = HTTPStatus.FORBIDDEN
                elif not decision.routed:
                    status_code = HTTPStatus.BAD_REQUEST
                self._send_json(status_code, decision.to_dict())

        server_cls: type[ThreadingHTTPServer] = (
            _ThreadingHTTPServerV6 if self.host == "::1" else ThreadingHTTPServer
        )
        self._httpd: ThreadingHTTPServer = server_cls((self.host, int(port)), _Handler)
        self.port: int = int(self._httpd.server_address[1])

    @property
    def url(self) -> str:
        host_fmt = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host_fmt}:{self.port}/?token={self.token}"

    def start_background(self) -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        thread.start()
        self._thread = thread
        return thread

    def serve_forever(self) -> None:
        self._httpd.serve_forever()

    def shutdown(self) -> None:
        self._httpd.shutdown()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def close(self) -> None:
        self._httpd.server_close()

    def __enter__(self) -> CommuteWebServer:  # noqa: PYI034
        self.start_background()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.shutdown()
        self.close()


def create_commute_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    repo_root: str | Path = ".",
    inbox_path: str | Path | None = None,
    token: str | None = None,
    open_prs: Sequence[Mapping[str, Any]] | None = None,
    receipts_path: str | Path | None = None,
) -> CommuteWebServer:
    """Create a loopback-only token-authenticated `CommuteWebServer`."""
    return CommuteWebServer(
        host=host,
        port=port,
        repo_root=repo_root,
        inbox_path=inbox_path,
        token=token,
        open_prs=open_prs,
        receipts_path=receipts_path,
    )
