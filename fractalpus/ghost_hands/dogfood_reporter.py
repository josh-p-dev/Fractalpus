"""Public-safe markdown rendering and triage queue helpers for Ghost Hands dogfood."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from fractalpus.ghost_hands.dogfood_browser_swarm import redact_defect_record

if TYPE_CHECKING:
    from fractalpus.ghost_hands.dogfood_redactor import RedactionResult

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")
_SEVERITIES: tuple[str, ...] = ("P0", "P1", "P2", "P3")


def _emit_organ_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.dogfood_reporter"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _safe_slug(slug: str, max_len: int = 48) -> str:
    cleaned = _SAFE_SLUG_RE.sub("-", slug.strip()).strip("-_").lower()
    if not cleaned:
        return "defect"
    return cleaned[:max_len]


def _fp16(payload: Mapping[str, Any]) -> str:
    fp16 = str(payload.get("fingerprint_16") or "").strip().lower()
    if len(fp16) >= 16:
        return fp16[:16]
    fp = str(payload.get("fingerprint") or "").strip().lower()
    if fp:
        return fp[:16]
    return "0000000000000000"


def render_public_issue_markdown(payload: Mapping[str, Any]) -> tuple[str, str]:
    """Render a sanitized ``(title, markdown_body)`` tuple for a public issue."""
    sanitized = redact_defect_record(payload)
    severity = str(sanitized.get("severity") or "P2").upper()
    defect_class = str(sanitized.get("defect_class") or "unknown_defect")
    fp16 = _fp16(sanitized)
    summary = str(sanitized.get("summary") or defect_class)
    raw_title = str(sanitized.get("title") or f"[Ghost Hands][{severity}] {summary}")
    title = raw_title.strip()

    lines: list[str] = [
        "## Summary",
        summary,
        "",
        "## Classification & Repro Metadata",
        f"- **Fingerprint:** `fingerprint:{fp16}`",
        f"- **Severity:** `{severity}`",
        f"- **Defect Class:** `{defect_class}`",
    ]

    optional_kv: list[tuple[str, str]] = [
        ("Track", "track"),
        ("Defect Domain", "defect_domain"),
        ("Normalized Target", "normalized_target"),
        ("Step / Action", "step_or_action"),
        ("Error Code Class", "error_code_class"),
        ("Redacted Selector", "redacted_selector"),
        ("Image SHA-256", "image_sha256"),
        ("Synthetic Fixture Repro", "synthetic_fixture_repro"),
        ("Jev Call ID", "jev_call_id"),
        ("Receipt Kind", "receipt_kind"),
        ("Honest Latency (ms)", "honest_latency_ms"),
        ("Recommended Ghost Hands v2 Target", "recommended_gh_v2_target"),
        ("Occurrence Count", "occurrence_count"),
        ("First Seen (UTC)", "first_seen_utc"),
        ("Last Seen (UTC)", "last_seen_utc"),
        ("Epic", "epic"),
    ]
    for label, key in optional_kv:
        value = sanitized.get(key)
        if value is None or value == "":
            continue
        lines.append(f"- **{label}:** `{value}`")

    observed = sanitized.get("observed_evidence")
    if observed:
        lines.extend(["", "## Observed Evidence", str(observed)])

    workaround = sanitized.get("workaround")
    if workaround:
        lines.extend(["", "## Workaround", str(workaround)])

    labels = sanitized.get("labels")
    if isinstance(labels, (list, tuple)) and labels:
        label_str = ", ".join(f"`{lbl}`" for lbl in labels if str(lbl).strip())
        if label_str:
            lines.extend(["", "## Labels", label_str])

    body = "\n".join(lines).strip() + "\n"
    _emit_organ_decision_effect(
        action="render_public_issue_markdown",
        consumer_id="fractalpus.ghost_hands.defect_board_filer",
        activation_mechanism="fractalpus/ghost_hands/dogfood_reporter.py:render_public_issue_markdown",
        before="raw_payload",
        after=f"markdown_len={len(body)}",
        receipt_id=f"issue_md:{fp16}",
        effective=bool(body.strip()),
        detail={"severity": severity, "defect_class": defect_class},
    )
    return title, body


def write_draft_or_blocked(
    result: RedactionResult,
    *,
    fingerprint: str,
    triage_root: Path,
    slug: str = "defect",
    metadata: Mapping[str, Any] | None = None,
) -> Path:
    """Write either a redacted public draft or a fail-closed blocked receipt."""
    fp16 = (fingerprint.strip().lower()[:16]) or "0000000000000000"
    safe = _safe_slug(slug)
    extra = redact_defect_record(metadata) if metadata else {}

    if result.ok:
        drafts_dir = triage_root / "drafts"
        drafts_dir.mkdir(parents=True, exist_ok=True)
        md_path = drafts_dir / f"{fp16}_{safe}.md"
        json_path = drafts_dir / f"{fp16}_{safe}.json"
        md_path.write_text(
            f"# {result.redacted_title}\n\n{result.redacted_body}",
            encoding="utf-8",
        )
        record = result.to_dict()
        record["fingerprint_16"] = fp16
        if extra:
            record["metadata"] = extra
        json_path.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
        _emit_organ_decision_effect(
            action="write_draft_or_blocked",
            consumer_id="fractalpus.ghost_hands.defect_board_filer",
            activation_mechanism="fractalpus/ghost_hands/dogfood_reporter.py:write_draft_or_blocked",
            before="redaction_result",
            after="drafted",
            receipt_id=f"draft:{fp16}:{md_path.name}",
            effective=True,
            detail={"status": "drafted", "fingerprint_16": fp16},
        )
        return md_path

    blocked_dir = triage_root / "blocked"
    blocked_dir.mkdir(parents=True, exist_ok=True)
    blocked_path = blocked_dir / f"{fp16}_{safe}.blocked.json"
    blocked_record: dict[str, Any] = {
        "ok": False,
        "status": "blocked",
        "fingerprint_16": fp16,
        "blocked_hits": list(result.blocked_hits),
        "dropped_keys": list(result.dropped_keys),
        "redactions": list(result.redactions),
        "payload_sha256": result.payload_sha256,
        "hygiene_exit_code": result.hygiene_exit_code,
    }
    if extra:
        blocked_record["metadata"] = extra
    blocked_path.write_text(
        json.dumps(blocked_record, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    _emit_organ_decision_effect(
        action="write_draft_or_blocked",
        consumer_id="fractalpus.ghost_hands.defect_board_filer",
        activation_mechanism="fractalpus/ghost_hands/dogfood_reporter.py:write_draft_or_blocked",
        before="redaction_result",
        after="blocked",
        receipt_id=f"blocked:{fp16}:{blocked_path.name}",
        effective=True,
        detail={"status": "blocked", "fingerprint_16": fp16},
    )
    return blocked_path


def summarize_triage_queue(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize triage queue counts, dedup stats, and severities."""
    total_input = len(records)
    by_severity: dict[str, int] = {sev: 0 for sev in _SEVERITIES}
    fingerprints: set[str] = set()
    drafted_count = 0
    blocked_count = 0

    for rec in records:
        fp16 = _fp16(rec)
        if fp16 != "0000000000000000":
            fingerprints.add(fp16)

        is_ok = rec.get("ok")
        status = str(rec.get("status") or "").lower()
        if is_ok is True or status == "drafted":
            drafted_count += 1
        elif is_ok is False or status == "blocked":
            blocked_count += 1

        sev = str(rec.get("severity") or "").upper()
        if not sev and isinstance(rec.get("redacted_payload"), Mapping):
            sev = str(rec["redacted_payload"].get("severity") or "").upper()
        if sev in by_severity:
            by_severity[sev] += 1

    unique_fingerprints = len(fingerprints)
    deduped_count = max(0, total_input - unique_fingerprints)

    summary = {
        "total_input": total_input,
        "unique_fingerprints": unique_fingerprints,
        "deduped_count": deduped_count,
        "drafted_count": drafted_count,
        "blocked_count": blocked_count,
        "by_severity": by_severity,
        "fingerprints": sorted(fingerprints),
    }
    _emit_organ_decision_effect(
        action="summarize_triage_queue",
        consumer_id="fractalpus.ghost_hands.dogfood_redactor",
        activation_mechanism="fractalpus/ghost_hands/dogfood_reporter.py:summarize_triage_queue",
        before=f"records={total_input}",
        after=f"unique={unique_fingerprints},drafted={drafted_count},blocked={blocked_count}",
        receipt_id=f"triage_summary:{total_input}:{unique_fingerprints}",
        effective=bool(total_input > 0),
        detail={
            "total_input": total_input,
            "unique_fingerprints": unique_fingerprints,
            "drafted_count": drafted_count,
            "blocked_count": blocked_count,
        },
    )
    return summary
