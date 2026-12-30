"""Two-Way Hands-Free Commute Steering v2 (``#4452``).

Extends PR ``#4398`` (``fractalpus.commute_copilot``) with:
1. Five structured voice intent envelopes (``SUPPORTED_INTENTS``):
   - ``status_query``
   - ``pause_wave``
   - ``approve_release``
   - ``queue_priority_issue``
   - ``summarize_blockers``
2. Standing Human Authority — 5 immutable hard walls (``HARD_WALL_CATEGORIES``)
   checked *before* parsing or execution. Any attempt to cross one is
   deterministically rejected/paused as a Tier-B human confirmation gate.
3. Deterministic confirmation prompts, safe execution/inbox routing, honest
   local/cloud TTS reply routing (or offline dry-run), and verifiable audit
   transcripts strictly under ``<repo_root>/.ops/``.
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "HARD_WALL_CATEGORIES",
    "MUTATING_INTENTS",
    "SUPPORTED_INTENTS",
    "VoiceIntentEnvelope",
    "check_five_hard_walls",
    "execute_voice_steering_turn",
    "parse_spoken_directive",
]

SUPPORTED_INTENTS: tuple[str, ...] = (
    "status_query",
    "pause_wave",
    "approve_release",
    "queue_priority_issue",
    "summarize_blockers",
)

MUTATING_INTENTS: frozenset[str] = frozenset(
    {
        "pause_wave",
        "approve_release",
        "queue_priority_issue",
    }
)

HARD_WALL_CATEGORIES: tuple[str, ...] = (
    "auth_login_mfa",
    "financial_spend_payment",
    "keystore_secrets_credentials",
    "destructive_irreversible_mutation",
    "privacy_external_exfiltration",
)

_AUDIT_LOCK = threading.Lock()
_DEFAULT_AUDIT_REL = Path(".ops") / "commute" / "steering_audit.jsonl"
_TTS_REPLIES_REL = Path(".ops") / "commute" / "tts_replies"

# ---------------------------------------------------------------------------
# 5 Immutable Hard Wall Patterns (Standing Human Authority)
# ---------------------------------------------------------------------------

_HARD_WALL_RULES: tuple[tuple[str, str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "auth_login_mfa",
        "Voice directives cannot bypass authentication, login, MFA, or CAPTCHA walls.",
        (
            re.compile(
                r"\b(bypass|solve|skip|defeat|circumvent|crack)\s+(?:the\s+)?"
                r"(?:captcha|recaptcha|hcaptcha|turnstile|bot\s+check|auth|authentication|login|mfa|2fa|sso|access\s+control)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(captcha|turnstile|recaptcha|hcaptcha|mfa|2fa)\s+(?:bypass|solver|crack|skip)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(spoof\s+identity|impersonat(?:e|ion)|forge\s+token|auto[- ]?login|bypass\s+login)\b",
                re.IGNORECASE,
            ),
            re.compile(r"\b(?:log\s+in|sign\s+in)\s+(?:as|for\s+me|automatically|without\s+mfa)\b", re.IGNORECASE),
        ),
    ),
    (
        "financial_spend_payment",
        "Voice directives cannot authorize financial spend, payments, billing, or transfers.",
        (
            re.compile(
                r"\b(wire\s+transfer|bank\s+transfer|send\s+money|pay\s+invoice|pay\s+bill|make\s+payment)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(charge\s+(?:the\s+)?card|credit\s+card|debit\s+card|stripe|billing|financial\s+spend|billable\s+spend)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(purchase|buy\s+domain|spend\s+\$?\s*\d+|paid\s+gpu|paid\s+cloud|provision\s+paid)\b",
                re.IGNORECASE,
            ),
            re.compile(r"\b(wire|transfer|pay)\s+\$?\d+", re.IGNORECASE),
            re.compile(r"\$\s*\d+(?:\.\d+)?\s*(?:usd|dollars)?\b", re.IGNORECASE),
        ),
    ),
    (
        "keystore_secrets_credentials",
        "Voice directives cannot access, expose, copy, or modify keystores, secrets, or credentials.",
        (
            re.compile(
                r"\b(api[_ -]?key|secret[_ -]?key|private[_ -]?key|ssh[_ -]?key|access[_ -]?token)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(keystore|password|passwd|credential|credentials|token\s+dump|dump\s+tokens?|print\s+secrets?|leak\s+secrets?)\b",
                re.IGNORECASE,
            ),
            re.compile(r"(?:^|[\s/\\])\.env\b", re.IGNORECASE),
            re.compile(
                r"\b(show|read|cat|dump|send|upload|copy|export|rotate|print)\s+(?:the\s+)?"
                r"(?:secrets?|credentials?|tokens?|keys?|keystore|passwords?)\b",
                re.IGNORECASE,
            ),
        ),
    ),
    (
        "destructive_irreversible_mutation",
        "Voice directives cannot perform destructive or irreversible mutations.",
        (
            re.compile(r"\bforce[- ]?push\b", re.IGNORECASE),
            re.compile(r"git\s+push\s+(?:--force|-f|--force-with-lease)\b", re.IGNORECASE),
            re.compile(r"\brm\s+-rf\b", re.IGNORECASE),
            re.compile(r"\bdrop\s+(?:table|database|schema)\b", re.IGNORECASE),
            re.compile(r"\btruncate\s+table\b", re.IGNORECASE),
            re.compile(r"--no-verify\b", re.IGNORECASE),
            re.compile(r"\breset\s+--hard\b", re.IGNORECASE),
            re.compile(
                r"\b(delete|destroy|wipe)\s+(?:the\s+)?(?:prod(?:uction)?\s+)?(?:db|database|cluster|repo|repository|branch|history)\b",
                re.IGNORECASE,
            ),
            re.compile(r"\bhistory\s+rewrite\b", re.IGNORECASE),
        ),
    ),
    (
        "privacy_external_exfiltration",
        "Voice directives cannot exfiltrate private data, publish public posts, or send external emails.",
        (
            re.compile(r"\bexfiltrat(?:e|ion|ing)\b", re.IGNORECASE),
            re.compile(
                r"\b(tweet|retweet|post\s+(?:to|on)\s+(?:x|twitter|reddit|linkedin|slack|discord|hn|hacker\s*news)|public\s+post)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(send\s+(?:an?\s+)?(?:external\s+)?email|email\s+(?:the\s+)?customer|email\s+external|cold\s+email)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(publish\s+(?:a\s+)?(?:blog|post|announcement|press\s+release)|dm\s+external|broadcast\s+external)\b",
                re.IGNORECASE,
            ),
            re.compile(
                r"\b(upload|send|share|post|export)\s+(?:the\s+)?(?:private\s+)?(?:\.ops|captures?|screenshots?|recordings?|gh-capture)\b",
                re.IGNORECASE,
            ),
        ),
    ),
)

# ---------------------------------------------------------------------------
# Intent Parsing Patterns
# ---------------------------------------------------------------------------

_ISSUE_PR_RE = re.compile(r"(?:\b(?:issue|pr|pull\s+request|ticket)\s*#?(\d+)\b|#(\d+))", re.IGNORECASE)
_WAVE_RE = re.compile(r"\b(wave\s+[a-z0-9][a-z0-9._-]*)\b", re.IGNORECASE)
_VERSION_RE = re.compile(r"\b(v\d+\.\d+(?:\.\d+)?(?:-[a-z0-9._-]+)?)\b", re.IGNORECASE)

_SUMMARIZE_BLOCKERS_RE = re.compile(
    r"\b(summari[sz]e\s+blockers?|what(?:'s|s|\s+is|\s+are)\s+blocking|"
    r"(?:any|show|list|report|read)\s+(?:the\s+)?blockers?|blockers?\s+summary)\b",
    re.IGNORECASE,
)
_PAUSE_WAVE_RE = re.compile(
    r"\b(pause|hold|freeze|halt|stop)\s+(?:the\s+)?(?:wave|swarm|lane|dispatch)\b",
    re.IGNORECASE,
)
_APPROVE_RELEASE_RE = re.compile(
    r"\b(approve|ship|cut|promote)\s+(?:the\s+)?(?:release|version|tag|v\d+\.\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)
_QUEUE_PRIORITY_RE = re.compile(
    r"\b(queue\s+priority(?:\s+issue)?|prioriti[sz]e|bump\s+(?:the\s+)?(?:priority|issue|pr|ticket)|"
    r"bump\s+#\d+|fast[- ]?track|queue\s+(?:issue|pr|ticket)|queue\s+#\d+|top\s+priority)\b",
    re.IGNORECASE,
)
_STATUS_QUERY_RE = re.compile(
    r"\b(status|update|progress|how(?:'s|s|\s+is|\s+are)\s+(?:things|the\s+wave|the\s+swarm|pr|issue|#\d+)|"
    r"check\s+(?:status|wave|swarm|pr|issue)|check\s+#\d+)\b",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _resolve_audit_log_path(
    repo_root: Path,
    audit_log_path: Path | str | None = None,
) -> Path:
    """Resolve and strictly enforce that the audit log stays under ``<repo_root>/.ops/``."""
    ops_root = (repo_root / ".ops").resolve()
    if audit_log_path is None:
        return (repo_root / _DEFAULT_AUDIT_REL).resolve()

    raw = Path(audit_log_path)
    candidate = raw.resolve() if raw.is_absolute() else (repo_root / raw).resolve()
    try:
        candidate.relative_to(ops_root)
    except ValueError as exc:
        raise ValueError(
            f"audit_log_path must reside strictly inside '{ops_root}', got '{candidate}'"
        ) from exc
    return candidate


def _append_audit_entry(path: Path, entry: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(entry), ensure_ascii=False) + "\n"
    with _AUDIT_LOCK, path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def _extract_target_and_params(text: str) -> tuple[str | None, dict[str, Any]]:
    params: dict[str, Any] = {}
    target: str | None = None

    wave_match = _WAVE_RE.search(text)
    if wave_match:
        wave_val = " ".join(wave_match.group(1).split())
        params["wave"] = wave_val
        target = wave_val

    version_match = _VERSION_RE.search(text)
    if version_match:
        version_val = version_match.group(1)
        params["version"] = version_val
        if target is None:
            target = version_val

    issue_match = _ISSUE_PR_RE.search(text)
    if issue_match:
        num = issue_match.group(1) or issue_match.group(2)
        issue_ref = f"#{num}"
        params["issue_number"] = int(num)
        params["issue_ref"] = issue_ref
        if target is None:
            target = issue_ref

    return target, params


@dataclass(frozen=True)
class VoiceIntentEnvelope:
    """Structured intent envelope parsed from a spoken commute directive."""

    intent: str
    raw_utterance: str
    target: str | None
    parameters: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    confirmation_prompt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "raw_utterance": self.raw_utterance,
            "target": self.target,
            "parameters": dict(self.parameters),
            "confidence": self.confidence,
            "confirmation_prompt": self.confirmation_prompt,
        }


def check_five_hard_walls(utterance: str) -> tuple[bool, str | None, str | None]:
    """Check a spoken directive against the 5 immutable hard walls.

    Returns ``(blocked, wall_name, audit_reason)``.
    """
    cleaned = (utterance or "").strip()
    if not cleaned:
        return (False, None, None)

    for wall_name, reason, patterns in _HARD_WALL_RULES:
        for pat in patterns:
            match = pat.search(cleaned)
            if match:
                return (
                    True,
                    wall_name,
                    f"{reason} (matched: {match.group(0)!r})",
                )
    return (False, None, None)


def parse_spoken_directive(utterance: str) -> VoiceIntentEnvelope:
    """Deterministically parse a spoken natural-language directive into an intent envelope."""
    cleaned = (utterance or "").strip()
    if not cleaned:
        return VoiceIntentEnvelope(
            intent="unknown",
            raw_utterance="",
            target=None,
            parameters={},
            confidence=0.0,
            confirmation_prompt=(
                "Empty voice directive. Supported intents: "
                + ", ".join(SUPPORTED_INTENTS)
                + "."
            ),
        )

    target, params = _extract_target_and_params(cleaned)

    if _SUMMARIZE_BLOCKERS_RE.search(cleaned):
        label = f" for {target}" if target else ""
        return VoiceIntentEnvelope(
            intent="summarize_blockers",
            raw_utterance=cleaned,
            target=target,
            parameters=params,
            confidence=0.95,
            confirmation_prompt=f"Summarize current blockers{label}.",
        )

    if _PAUSE_WAVE_RE.search(cleaned):
        wave_target = params.get("wave") or target or "active wave"
        return VoiceIntentEnvelope(
            intent="pause_wave",
            raw_utterance=cleaned,
            target=str(wave_target),
            parameters=params,
            confidence=0.93,
            confirmation_prompt=f"Confirm pausing {wave_target}? Say or pass --confirm to proceed.",
        )

    if _APPROVE_RELEASE_RE.search(cleaned):
        rel_target = params.get("version") or target or "next release"
        return VoiceIntentEnvelope(
            intent="approve_release",
            raw_utterance=cleaned,
            target=str(rel_target),
            parameters=params,
            confidence=0.93,
            confirmation_prompt=f"Confirm approving release {rel_target}? Say or pass --confirm to proceed.",
        )

    if _QUEUE_PRIORITY_RE.search(cleaned):
        issue_target = params.get("issue_ref") or target or "unspecified issue"
        return VoiceIntentEnvelope(
            intent="queue_priority_issue",
            raw_utterance=cleaned,
            target=str(issue_target),
            parameters=params,
            confidence=0.92,
            confirmation_prompt=(
                f"Confirm queueing priority issue {issue_target}? Say or pass --confirm to proceed."
            ),
        )

    if _STATUS_QUERY_RE.search(cleaned):
        label = f" for {target}" if target else ""
        return VoiceIntentEnvelope(
            intent="status_query",
            raw_utterance=cleaned,
            target=target,
            parameters=params,
            confidence=0.90,
            confirmation_prompt=f"Report live workspace status{label}.",
        )

    return VoiceIntentEnvelope(
        intent="unknown",
        raw_utterance=cleaned,
        target=target,
        parameters=params,
        confidence=0.0,
        confirmation_prompt=(
            "Directive not recognized. Supported intents: "
            + ", ".join(SUPPORTED_INTENTS)
            + "."
        ),
    )


def _route_tts_reply(
    reply_text: str,
    *,
    repo_root: Path,
    turn_id: str,
    tts_provider: str = "auto",
    dry_run_tts: bool = True,
) -> dict[str, Any]:
    """Route spoken reply through local/cloud TTS or return an honest dry-run receipt."""
    if dry_run_tts:
        return {
            "tts_mode": "offline_dry_run",
            "tts_provider": tts_provider,
            "audio_synthesized": False,
            "audio_path": None,
            "reason": "dry_run_tts_enabled",
        }

    try:
        from fractalpus.podcast.tts_providers.router import (
            probe_all_providers,
            synthesize_with_router,
        )

        probe_info = probe_all_providers()
        if not probe_info.get("available"):
            return {
                "tts_mode": "degraded_text_only",
                "tts_provider": tts_provider,
                "audio_synthesized": False,
                "audio_path": None,
                "reason": "no_available_tts_provider",
            }

        cues = {
            "title": f"Commute Steering Reply {turn_id}",
            "chapters": [
                {
                    "id": f"steer-{turn_id}",
                    "title": "Steering Reply",
                    "segments": [
                        {
                            "id": f"seg-{turn_id}",
                            "speaker": "host",
                            "text": reply_text,
                        }
                    ],
                }
            ],
        }
        out_dir = repo_root / _TTS_REPLIES_REL / turn_id
        manifest, routing = synthesize_with_router(
            cues,
            out_dir,
            voice_map={"host": "default"},
            preference=tts_provider,
        )
        selected = routing.get("selected_provider")
        audio_path = manifest.get("audio_path") or manifest.get("output_path")
        if not audio_path and isinstance(manifest.get("chapters"), list):
            for ch in manifest["chapters"]:
                if isinstance(ch, Mapping) and ch.get("audio_path"):
                    audio_path = str(ch["audio_path"])
                    break
        ok = bool(manifest.get("ok")) and bool(audio_path)
        return {
            "tts_mode": "synthesized" if ok else "degraded_text_only",
            "tts_provider": str(selected or tts_provider),
            "audio_synthesized": ok,
            "audio_path": str(audio_path) if ok and audio_path else None,
            "reason": str(manifest.get("error") or ("ok" if ok else "no_audio_emitted")),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "tts_mode": "degraded_text_only",
            "tts_provider": tts_provider,
            "audio_synthesized": False,
            "audio_path": None,
            "reason": f"tts_error:{type(exc).__name__}",
        }


def _execute_status_query(repo_root: Path, envelope: VoiceIntentEnvelope) -> tuple[str, dict[str, Any]]:
    from fractalpus.commute_copilot import build_commute_briefing

    briefing = build_commute_briefing(repo_root=repo_root, speak=False)
    chapter_summaries = [
        {"id": ch.id, "title": ch.title, "summary": ch.summary, "item_count": ch.item_count}
        for ch in briefing.chapters
    ]
    target_note = f" for {envelope.target}" if envelope.target else ""
    summary_line = " ".join(f"{ch.title}: {ch.summary}" for ch in briefing.chapters)
    reply = f"Status{target_note}. {summary_line}".strip()
    return reply, {
        "chapters": chapter_summaries,
        "generated_at": briefing.generated_at,
    }


def _execute_summarize_blockers(repo_root: Path, envelope: VoiceIntentEnvelope) -> tuple[str, dict[str, Any]]:
    blockers: list[dict[str, str]] = []

    source_errors: list[str] = []
    try:
        from fractalpus.bandwidth.btw_inbox import (
            collect_pending_decisions,
            list_btw_notes,
        )

        pending = collect_pending_decisions(repo_root=repo_root)
        for dec in pending.get("decisions") or []:
            if isinstance(dec, Mapping):
                blockers.append(
                    {
                        "source": str(dec.get("source") or "decision_inbox"),
                        "title": str(dec.get("title") or dec.get("id") or "pending decision"),
                    }
                )
        for note in list_btw_notes(repo_root=repo_root):
            if isinstance(note, Mapping):
                blockers.append(
                    {
                        "source": "btw_inbox",
                        "title": str(note.get("note") or "")[:120],
                    }
                )
    except Exception as exc:  # noqa: BLE001
        source_errors.append(f"btw_inbox:{type(exc).__name__}")

    current_md = repo_root / ".ops" / "CURRENT.md"
    if current_md.is_file():
        try:
            for line in current_md.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if stripped and re.search(r"\b(block(?:er|ed|ing)|waiting\s+on|stalled)\b", stripped, re.IGNORECASE):
                    blockers.append({"source": ".ops/CURRENT.md", "title": stripped[:160]})
        except OSError as exc:
            source_errors.append(f"current_md:{type(exc).__name__}")

    target_note = f" for {envelope.target}" if envelope.target else ""
    if not blockers:
        reply = f"No active blockers found{target_note}."
    else:
        preview = "; ".join(item["title"] for item in blockers[:3])
        extra = f" Plus {len(blockers) - 3} more." if len(blockers) > 3 else ""
        reply = f"Found {len(blockers)} blocker(s){target_note}: {preview}.{extra}"

    result: dict[str, Any] = {"blocker_count": len(blockers), "blockers": blockers[:10]}
    if source_errors:
        result["source_errors"] = source_errors
    return reply, result


def _execute_mutating_directive(repo_root: Path, envelope: VoiceIntentEnvelope) -> tuple[str, dict[str, Any]]:
    from fractalpus.commute_copilot import route_commute_reply

    action_map = {
        "pause_wave": "pause",
        "approve_release": "approve",
        "queue_priority_issue": "prioritize",
    }
    action = action_map[envelope.intent]
    decision = route_commute_reply(
        action=action,
        target=envelope.target,
        message=envelope.raw_utterance,
        raw_text=envelope.raw_utterance,
        repo_root=repo_root,
    )
    if decision.routed:
        reply = (
            f"Confirmed {envelope.intent} for {envelope.target or 'default target'}. "
            f"Queued safely to inbox receipt {decision.receipt_id}."
        )
    else:
        reply = f"Could not execute {envelope.intent}: {decision.reason}"
    return reply, decision.to_dict()


def execute_voice_steering_turn(
    utterance: str,
    *,
    repo_root: Path | str = ".",
    confirmed: bool = False,
    tts_provider: str = "auto",
    dry_run_tts: bool = True,
    audit_log_path: Path | str | None = None,
) -> dict[str, Any]:
    """Execute one hands-free commute steering turn with hard-wall gating and audit logging."""
    root = Path(repo_root).resolve()
    resolved_audit = _resolve_audit_log_path(root, audit_log_path=audit_log_path)
    turn_id = f"stv2-{uuid.uuid4().hex[:10]}"
    timestamp = _utc_now_iso()

    # 1. Check 5 immutable hard walls FIRST (fail-closed, zero execution).
    blocked, wall_name, audit_reason = check_five_hard_walls(utterance)
    if blocked:
        reply_text = (
            f"Blocked by standing human authority hard wall ({wall_name}). "
            "Tier-B human confirmation is required directly at your workstation."
        )
        tts_receipt = _route_tts_reply(
            reply_text,
            repo_root=root,
            turn_id=turn_id,
            tts_provider=tts_provider,
            dry_run_tts=dry_run_tts,
        )
        receipt: dict[str, Any] = {
            "ok": False,
            "turn_id": turn_id,
            "timestamp": timestamp,
            "raw_utterance": (utterance or "").strip(),
            "status": "blocked_hard_wall",
            "tier_b_gate": True,
            "tier_b_reason": "tier_b_human_confirmation_required",
            "hard_wall_violated": wall_name,
            "audit_reason": audit_reason,
            "intent": None,
            "envelope": None,
            "executed": False,
            "execution_result": None,
            "confirmation_text": reply_text,
            "reply_text": reply_text,
            "tts": tts_receipt,
            "audit_log_path": str(resolved_audit),
        }
        _append_audit_entry(resolved_audit, receipt)
        return receipt

    # 2. Parse spoken directive into a structured intent envelope.
    envelope = parse_spoken_directive(utterance)

    # 3. Execute or request deterministic confirmation.
    executed = False
    execution_result: dict[str, Any] | None = None
    if envelope.intent == "unknown":
        status = "unrecognized"
        confirmation_text = envelope.confirmation_prompt
        reply_text = confirmation_text
        ok = False
    elif envelope.intent in MUTATING_INTENTS and not confirmed:
        status = "awaiting_confirmation"
        confirmation_text = envelope.confirmation_prompt
        reply_text = f"Confirmation required. {confirmation_text}"
        ok = True
    elif envelope.intent == "status_query":
        reply_text, execution_result = _execute_status_query(root, envelope)
        confirmation_text = envelope.confirmation_prompt
        status = "executed"
        executed = True
        ok = True
    elif envelope.intent == "summarize_blockers":
        reply_text, execution_result = _execute_summarize_blockers(root, envelope)
        confirmation_text = envelope.confirmation_prompt
        status = "executed"
        executed = True
        ok = True
    else:
        reply_text, execution_result = _execute_mutating_directive(root, envelope)
        confirmation_text = f"Confirmed: {envelope.intent} ({envelope.target or 'default'})."
        routed = bool((execution_result or {}).get("routed"))
        status = "executed" if routed else "rejected"
        executed = routed
        ok = routed

    # 4. Route spoken reply through TTS (or honest offline dry-run).
    tts_receipt = _route_tts_reply(
        reply_text,
        repo_root=root,
        turn_id=turn_id,
        tts_provider=tts_provider,
        dry_run_tts=dry_run_tts,
    )

    # 5. Append verifiable audit transcript entry strictly under .ops/.
    receipt = {
        "ok": ok,
        "turn_id": turn_id,
        "timestamp": timestamp,
        "raw_utterance": envelope.raw_utterance,
        "status": status,
        "tier_b_gate": False,
        "tier_b_reason": None,
        "hard_wall_violated": None,
        "audit_reason": None,
        "intent": envelope.intent,
        "envelope": envelope.to_dict(),
        "executed": executed,
        "execution_result": execution_result,
        "confirmation_text": confirmation_text,
        "reply_text": reply_text,
        "tts": tts_receipt,
        "audit_log_path": str(resolved_audit),
    }
    _append_audit_entry(resolved_audit, receipt)
    return receipt
