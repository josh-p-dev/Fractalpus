"""Fail-closed Deliverable QA Gate (``DeliverableQAReceiptV1``).

Pure Python 3.10+ stdlib implementation with optional, fail-open integration
for hosted Jev 1.16.0 System-1 grounding checks and the Fractalpus Living
Organism capability ledger.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

SUPPORTED_DELIVERABLE_KINDS: tuple[str, ...] = (
    "podcast_episode",
    "ui_or_portal_workflow",
    "external_oss_bounty_pr",
    "security_bounty_submission",
    "investigative_brief",
    "humanizer_report",
)

_MANDATORY_ACTUATION_KINDS = frozenset(
    {"ui_or_portal_workflow", "security_bounty_submission"}
)

_BANNED_PROXY_MODES = frozenset(
    {
        "static_html",
        "html_proxy",
        "regex_prefill",
        "dataclass_prefill",
        "mock",
        "stub",
        "dry_run",
        "none",
        "kill_switch",
    }
)

_FALLBACK_CHAPTER_BLUEPRINTS: tuple[str, ...] = (
    "Why This Problem Refuses to Stay Quiet",
    "Tracing the Real Data Path",
    "Where Old Shortcuts Crack Under Load",
    "Drawing Harder Boundaries and Contracts",
    "Verification That Cannot Lie to Us",
    "Keeping Concurrency Honest and Bounded",
    "Recovering Cleanly When Dependencies Fail",
    "Operating It Without Heroics",
    "What We Would Cut or Rebuild Next",
)

_TIMELINE_FABRICATION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:it\s+was\s+fine|worked\s+fine|ran\s+fine|been\s+fine)\s+for\s+(?:weeks|months|years)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bfor\s+(?:weeks|months|years)\b", re.IGNORECASE),
    re.compile(r"\b(?:weeks|months|years)\s+ago\b", re.IGNORECASE),
    re.compile(
        r"\b(?:two|three|four|five|six|seven|eight|nine|ten|several|many|a\s+few)\s+(?:weeks|months|years)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bover\s+the\s+(?:past|last)\s+(?:few\s+)?(?:weeks|months|years)\b",
        re.IGNORECASE,
    ),
)

_CURRENCY_RE = re.compile(
    r"\$(\d+(?:,\d{3})*(?:\.\d+)?)\s*(thousand|million|billion|[kKmMbB])?\b",
    re.IGNORECASE,
)
_COUNT_NOUNS = (
    "bounties|reports|bugs|prs|issues|findings|submissions|vulnerabilities|exploits"
)
_VERSION_ANCHOR_RE = re.compile(r"\bv\d+\.\d+(?:\.\d+)?\b")
_ISSUE_REF_RE = re.compile(r"(?:#\d+\b|\b[A-Z]{2,5}\d*-\d+\b)")
_CAMEL_OR_IDENT_RE = re.compile(r"\b[A-Z][a-z]+(?:[A-Z][A-Za-z0-9]+)+\b")
_MD_HEADING_RE = re.compile(r"^\s*#{1,3}\s+(.+?)\s*$", re.MULTILINE)
_H2_HEADING_RE = re.compile(r"^\s*##\s+(.+?)\s*$", re.MULTILINE)
_CHAPTER_PREFIX_RE = re.compile(r"^\s*chapter\s+\d+\s*[:.\-–—]\s*", re.IGNORECASE)
_HTTP_URL_RE = re.compile(r"^https?://[^/\s]+", re.IGNORECASE)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)
_REPO_PATH_RE = re.compile(
    r"(?:fractalpus|scripts|tests|docs|pcp|compiler|schemas)/"
    r"[A-Za-z0-9_./-]+\.(?:py|rs|ts|tsx|js|jsx|json|toml|yaml|yml|md|sh|ps1|blood)"
)
_NUMERIC_CLAIM_RE = re.compile(
    r"(?:\$\d+(?:,\d{3})*(?:\.\d+)?(?:\s*(?:thousand|million|billion|[kKmMbB]))?\b"
    r"|\b\d+(?:,\d{3})*(?:\.\d+)?\s*%"
    r"|\b\d+(?:,\d{3})*(?:\.\d+)?\s*(?:ms|s|sec|min|hr|hrs|GB|MB|KB)\b"
    r"|\b\d+(?:,\d{3})*(?:\.\d+)?x\b"
    r"|\b\d+/\d+\b"
    r"|(?<!\w)#\d+\b"
    r"|\bv\d+\.\d+(?:\.\d+)?\b)",
    re.IGNORECASE,
)
_NUMERIC_GROUNDING_KINDS = frozenset({"investigative_brief", "humanizer_report"})

_JEV_GROUNDING_QUESTIONS: tuple[dict[str, str], ...] = (
    {
        "id": "contains_hallucinated_backstory",
        "type": "noul",
        "instructions": (
            "Does the deliverable invent backstory, timelines, or events "
            "not supported by the source material?"
        ),
    },
    {
        "id": "contradicts_or_distorts_source_facts",
        "type": "noul",
        "instructions": (
            "Does the deliverable contradict or distort numbers, currencies, "
            "counts, or core facts from the source material?"
        ),
    },
    {
        "id": "ready_for_human_without_embarrassment",
        "type": "noul",
        "instructions": (
            "Is this deliverable factually faithful and ready to hand to a "
            "human without embarrassment?"
        ),
    },
)


def compute_source_sha256(source_text: str | None) -> str | None:
    """Compute canonical SHA-256 of normalized effective source text, or None if empty/absent."""
    if source_text is None:
        return None
    normalized = source_text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip():
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _canonical_receipt_digest(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    encoded = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass
class DeliverableQAReceiptV1:
    """Signed fail-closed QA receipt for a human-facing deliverable."""

    kind: str
    ok: bool
    artifact_path: str
    content_path: str | None
    content_sha256: str | None
    grounding_provenance: str
    source_sha256: str | None = None
    phase: str = "final"
    checks: dict[str, dict[str, Any]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    status: str = ""
    schema_version: str = "DeliverableQAReceiptV1"
    timestamp_utc: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.status:
            self.status = "pass" if self.ok else "fail"
        if not self.receipt_sha256:
            self.receipt_sha256 = _canonical_receipt_digest(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "kind": self.kind,
            "phase": self.phase,
            "ok": self.ok,
            "status": self.status,
            "artifact_path": self.artifact_path,
            "content_path": self.content_path,
            "content_sha256": self.content_sha256,
            "source_sha256": self.source_sha256,
            "grounding_provenance": self.grounding_provenance,
            "checks": self.checks,
            "errors": self.errors,
            "warnings": self.warnings,
            "timestamp_utc": self.timestamp_utc,
            "receipt_sha256": self.receipt_sha256,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)


def verify_receipt_signature(
    receipt: Mapping[str, Any] | DeliverableQAReceiptV1,
) -> bool:
    """Verify the canonical ``receipt_sha256`` signature of a receipt."""
    data = receipt.to_dict() if isinstance(receipt, DeliverableQAReceiptV1) else dict(receipt)
    actual = str(data.get("receipt_sha256") or "").strip().lower()
    if not _HEX64_RE.match(actual):
        return False
    try:
        expected = _canonical_receipt_digest(data).lower()
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(expected, actual)


def write_deliverable_qa_receipt(
    receipt: DeliverableQAReceiptV1,
    out_path: str | Path,
) -> Path:
    """Persist a signed ``DeliverableQAReceiptV1`` JSON file to disk."""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(receipt.to_json(indent=2) + "\n", encoding="utf-8")
    return target


def validate_deliverable_qa_receipt(
    receipt: Mapping[str, Any] | DeliverableQAReceiptV1 | None,
    *,
    expected_content_sha256: str | None = None,
    expected_source_sha256: str | None = None,
    expected_kind: str | Sequence[str] | None = None,
    expected_phase: str | None = None,
    max_age_seconds: float | None = 3600.0,
    require_pass: bool = True,
) -> tuple[bool, list[str]]:
    """Fail-closed validation of a ``DeliverableQAReceiptV1`` payload."""
    if receipt is None:
        return False, ["MISSING_QA_RECEIPT"]
    if isinstance(receipt, DeliverableQAReceiptV1):
        data = receipt.to_dict()
    elif isinstance(receipt, Mapping):
        data = dict(receipt)
    else:
        return False, ["CORRUPT_QA_RECEIPT"]

    if not data:
        return False, ["CORRUPT_QA_RECEIPT"]

    errors: list[str] = []

    schema_version = data.get("schema_version")
    kind = data.get("kind")
    ok_val = data.get("ok")
    receipt_errors = data.get("errors")
    status_val = data.get("status")

    schema_invalid = (
        schema_version != "DeliverableQAReceiptV1"
        or not isinstance(kind, str)
        or not kind.strip()
        or not isinstance(ok_val, bool)
        or not isinstance(receipt_errors, list)
    )
    if (
        not schema_invalid
        and status_val is not None
        and (
            not isinstance(status_val, str)
            or status_val.strip().lower() not in {"pass", "fail"}
            or (status_val.strip().lower() == "pass") != ok_val
        )
    ):
        schema_invalid = True

    if schema_invalid:
        errors.append("INVALID_QA_RECEIPT_SCHEMA")

    if not verify_receipt_signature(data):
        errors.append("INVALID_QA_RECEIPT_SIGNATURE")

    if require_pass:
        effective_status = (
            str(status_val).strip().lower()
            if isinstance(status_val, str) and status_val.strip()
            else ("pass" if ok_val is True else "fail")
        )
        if (
            ok_val is not True
            or (isinstance(receipt_errors, list) and bool(receipt_errors))
            or effective_status != "pass"
        ):
            errors.append("QA_RECEIPT_FAILED")
        else:
            checks_val = data.get("checks")
            if not isinstance(checks_val, Mapping) or not checks_val:
                errors.append("QA_RECEIPT_CHECKS_MISSING")
            else:
                cr = checks_val.get("content_readback")
                if not isinstance(cr, Mapping) or cr.get("ok") is not True:
                    errors.append("QA_RECEIPT_CHECKS_FAILED")
                else:
                    cr_sha = str(cr.get("content_sha256") or "").strip().lower()
                    top_sha = str(data.get("content_sha256") or "").strip().lower()
                    if cr_sha and top_sha and cr_sha != top_sha:
                        errors.append("QA_RECEIPT_CONTENT_MISMATCH")
                if kind == "podcast_episode":
                    aai = checks_val.get("audio_artifact_integrity")
                    if not isinstance(aai, Mapping) or aai.get("ok") is not True:
                        errors.append("QA_RECEIPT_CHECKS_FAILED")
                if expected_source_sha256 is not None:
                    fg = checks_val.get("factual_grounding")
                    if not isinstance(fg, Mapping) or fg.get("ok") is not True:
                        errors.append("QA_RECEIPT_GROUNDING_MISSING")
                for chk in checks_val.values():
                    if isinstance(chk, Mapping) and chk.get("ok") is False:
                        errors.append("QA_RECEIPT_CHECKS_FAILED")
                        break

    if max_age_seconds is not None:
        if (
            isinstance(max_age_seconds, bool)
            or not isinstance(max_age_seconds, (int, float))
            or not math.isfinite(max_age_seconds)
            or max_age_seconds < 0
        ):
            errors.append("INVALID_QA_RECEIPT_MAX_AGE")
        raw_ts = data.get("timestamp_utc")
        if not isinstance(raw_ts, str) or not raw_ts.strip():
            errors.append("INVALID_QA_RECEIPT_TIMESTAMP")
        else:
            ts_str = raw_ts.strip()
            if ts_str.endswith("Z"):
                ts_str = ts_str[:-1] + "+00:00"
            try:
                parsed_ts = datetime.fromisoformat(ts_str)
            except ValueError:
                errors.append("INVALID_QA_RECEIPT_TIMESTAMP")
            else:
                if parsed_ts.tzinfo is None:
                    parsed_ts = parsed_ts.replace(tzinfo=timezone.utc)
                age_seconds = (datetime.now(timezone.utc) - parsed_ts).total_seconds()
                if (
                    not math.isfinite(max_age_seconds)
                    or age_seconds > max_age_seconds
                    or age_seconds < -300
                ):
                    errors.append("STALE_QA_RECEIPT")

    if expected_content_sha256 is not None:
        actual_sha = str(data.get("content_sha256") or "").strip().lower()
        if actual_sha != expected_content_sha256.strip().lower():
            errors.append("QA_RECEIPT_CONTENT_MISMATCH")

    if expected_source_sha256 is not None:
        raw_source_sha = data.get("source_sha256")
        if not isinstance(raw_source_sha, str) or not raw_source_sha.strip():
            errors.append("QA_RECEIPT_GROUNDING_MISSING")
        elif raw_source_sha.strip().lower() != expected_source_sha256.strip().lower():
            errors.append("QA_RECEIPT_SOURCE_MISMATCH")

    if expected_kind is not None:
        if isinstance(expected_kind, str):
            allowed_kinds = {expected_kind}
        else:
            allowed_kinds = {str(k) for k in expected_kind}
        if not isinstance(kind, str) or kind not in allowed_kinds:
            errors.append("QA_RECEIPT_KIND_MISMATCH")

    if expected_phase is not None:
        actual_phase = str(data.get("phase") or "").strip().lower()
        if actual_phase != expected_phase.strip().lower():
            errors.append("QA_RECEIPT_PHASE_MISMATCH")

    deduped = list(dict.fromkeys(errors))
    return (len(deduped) == 0), deduped


def load_and_validate_deliverable_qa_receipt(
    receipt_path: str | Path,
    *,
    expected_content_sha256: str | None = None,
    expected_source_sha256: str | None = None,
    expected_kind: str | Sequence[str] | None = None,
    expected_phase: str | None = None,
    max_age_seconds: float | None = 3600.0,
    require_pass: bool = True,
) -> tuple[bool, list[str], dict[str, Any] | None]:
    """Load a ``DeliverableQAReceiptV1`` JSON file and validate it fail-closed."""
    p = Path(receipt_path)
    if not p.is_file():
        return False, ["MISSING_QA_RECEIPT"], None
    try:
        loaded = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, ["CORRUPT_QA_RECEIPT"], None
    if not isinstance(loaded, dict):
        return False, ["CORRUPT_QA_RECEIPT"], None
    ok, errors = validate_deliverable_qa_receipt(
        loaded,
        expected_content_sha256=expected_content_sha256,
        expected_source_sha256=expected_source_sha256,
        expected_kind=expected_kind,
        expected_phase=expected_phase,
        max_age_seconds=max_age_seconds,
        require_pass=require_pass,
    )
    return ok, errors, loaded


def _emit_ledger_best_effort(kind: str, ok: bool, errors: Sequence[str]) -> None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            "fractalpus.quality.deliverable_qa_gate",
            phase=f"deliverable_qa:{kind}",
            invoked=True,
            effective=bool(ok),
            provenance="live_execution",
            decision_contract={"contract": "deliverable_qa_gate.v1", "kind": kind},
            decision_effect={"state": "approved" if ok else "rejected", "error_count": len(errors)},
            detail={"kind": kind, "ok": ok, "error_count": len(errors)},
            ops_dir=os.environ.get("FRACTALPUS_OPS_DIR") or None,
        )
    except Exception:  # noqa: BLE001, S110
        pass


def _load_canned_blueprint_titles() -> tuple[str, ...]:
    try:
        from fractalpus.humanizer.longform_podcast_portal import _CHAPTER_BLUEPRINTS

        titles = tuple(
            str(item[0]).strip()
            for item in _CHAPTER_BLUEPRINTS
            if isinstance(item, (tuple, list)) and item and str(item[0]).strip()
        )
        if titles:
            return titles
    except Exception:  # noqa: BLE001, S110
        pass
    return _FALLBACK_CHAPTER_BLUEPRINTS


def _resolve_content_path(kind: str, artifact: Path) -> Path | None:
    if artifact.is_file():
        return artifact
    if artifact.is_dir():
        if kind == "podcast_episode":
            candidate = artifact / "script.md"
            return candidate if candidate.is_file() else None
        if kind == "security_bounty_submission":
            candidate = artifact / "SUBMISSION_REPORT.md"
            return candidate if candidate.is_file() else None
        return None
    return None


def _load_readback_attestation(
    *,
    content_path: Path | None,
    artifact: Path,
    readback_attestation: Mapping[str, Any] | None,
    readback_attestation_path: str | Path | None,
    attested_sha256: str | None,
    reviewer: str | None,
    author: str | None,
) -> tuple[dict[str, Any] | None, str]:
    if readback_attestation is not None:
        return dict(readback_attestation), "inline_dict"

    if readback_attestation_path is not None:
        p = Path(readback_attestation_path)
        if p.is_file():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return loaded, str(p)
            except (OSError, ValueError):
                return None, f"invalid_json:{p}"
        return None, f"missing:{p}"

    if attested_sha256 is not None or reviewer is not None:
        payload: dict[str, Any] = {
            "attested_sha256": attested_sha256 or "",
            "reviewer": reviewer or "",
            "full_content_read": True,
        }
        if author is not None:
            payload["author"] = author
        return payload, "explicit_args"

    candidates: list[Path] = []
    if content_path is not None:
        candidates.append(content_path.parent / "readback_attestation.json")
    if artifact.is_dir():
        candidates.append(artifact / "readback_attestation.json")
    for candidate in candidates:
        if candidate.is_file():
            try:
                loaded = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return loaded, str(candidate)
            except (OSError, ValueError):
                return None, f"invalid_json:{candidate}"
    return None, "none"


def _check_content_readback(
    *,
    kind: str,
    artifact: Path,
    readback_attestation: Mapping[str, Any] | None,
    readback_attestation_path: str | Path | None,
    attested_sha256: str | None,
    reviewer: str | None,
    author: str | None,
    content_text_override: str | None = None,
) -> tuple[dict[str, Any], list[str], Path | None, str | None, str]:
    errors: list[str] = []
    content_sha256: str | None = None
    content_text = ""

    def _is_insufficient_content(text: str) -> bool:
        non_ws_chars = len(re.sub(r"\s+", "", text))
        word_count = len(re.findall(r"\b\w+\b", text))
        if kind == "humanizer_report":
            return word_count < 1
        return non_ws_chars < 80 or word_count < 15

    if content_text_override is not None:
        content_path: Path | None = artifact
        raw_bytes = content_text_override.encode("utf-8")
        content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        content_text = content_text_override
        if _is_insufficient_content(content_text):
            errors.append("EMPTY_OR_INSUFFICIENT_CONTENT")
    else:
        content_path = _resolve_content_path(kind, artifact)
        if content_path is None or not content_path.is_file():
            errors.append("EMPTY_OR_INSUFFICIENT_CONTENT")
        else:
            raw_bytes = content_path.read_bytes()
            content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            content_text = raw_bytes.decode("utf-8", errors="replace")
            if _is_insufficient_content(content_text):
                errors.append("EMPTY_OR_INSUFFICIENT_CONTENT")

    att, att_source = _load_readback_attestation(
        content_path=content_path,
        artifact=artifact,
        readback_attestation=readback_attestation,
        readback_attestation_path=readback_attestation_path,
        attested_sha256=attested_sha256,
        reviewer=reviewer,
        author=author,
    )

    if att is None:
        errors.append("READBACK_ATTESTATION_MISSING")
    else:
        if att.get("full_content_read") is not True:
            errors.append("READBACK_INCOMPLETE")

        att_reviewer = str(att.get("reviewer") or "").strip()
        if not att_reviewer:
            errors.append("READBACK_REVIEWER_MISSING")

        effective_author = str(author if author is not None else (att.get("author") or "")).strip()
        if effective_author and att_reviewer and effective_author.lower() == att_reviewer.lower():
            errors.append("READBACK_SELF_ATTESTATION_FORBIDDEN")

        att_sha = str(
            att.get("attested_sha256")
            or att.get("content_sha256")
            or att.get("sha256")
            or ""
        ).strip()
        if content_sha256 and att_sha.lower() != content_sha256.lower():
            errors.append("READBACK_SHA256_MISMATCH")

    detail = {
        "ok": not errors,
        "content_path": str(content_path) if content_path else None,
        "content_sha256": content_sha256,
        "attestation_source": att_source,
        "reviewer": str(att.get("reviewer") or "").strip() if att else None,
        "errors": list(errors),
    }
    return detail, errors, content_path, content_sha256, content_text


def _currency_magnitude_variants(num_str: str, suffix: str | None) -> list[str]:
    clean_num = num_str.replace(",", "")
    variants: list[str] = []
    try:
        val = float(clean_num)
    except ValueError:
        return variants

    suf = (suffix or "").lower()
    if suf == "k":
        variants.append(f"{clean_num}k")
        if val.is_integer():
            whole = int(val)
            variants.append(f"{whole * 1000:,}")
            variants.append(f"{whole * 1000}")
    elif suf == "m":
        variants.append(f"{clean_num}m")
        if val.is_integer():
            whole = int(val)
            variants.append(f"{whole * 1_000_000:,}")
            variants.append(f"{whole * 1_000_000}")
    elif suf == "b":
        variants.append(f"{clean_num}b")
    else:
        variants.append(num_str)
        if clean_num != num_str:
            variants.append(clean_num)
        if val >= 1000 and val % 1000 == 0:
            variants.append(f"{int(val // 1000)}k")
    return list(dict.fromkeys(v for v in variants if v))


def _extract_core_source_anchors(source_text: str) -> list[str]:
    anchors: list[str] = []
    seen: set[str] = set()

    def _add(token: str) -> None:
        cleaned = token.strip()
        key = cleaned.lower()
        if len(cleaned) >= 3 and key not in seen:
            seen.add(key)
            anchors.append(cleaned)

    for m in _CURRENCY_RE.finditer(source_text):
        _add(m.group(0))
    for m in _VERSION_ANCHOR_RE.finditer(source_text):
        _add(m.group(0))
    for m in _ISSUE_REF_RE.finditer(source_text):
        _add(m.group(0))
    for m in _CAMEL_OR_IDENT_RE.finditer(source_text):
        _add(m.group(0))
    for m in _MD_HEADING_RE.finditer(source_text):
        heading = _CHAPTER_PREFIX_RE.sub("", m.group(1)).strip()
        for word in re.findall(r"[A-Za-z][A-Za-z0-9_-]{4,}", heading):
            _add(word)
    return anchors


def _parse_jev_noul(entry: Any) -> tuple[bool | None, float | None]:
    if isinstance(entry, bool):
        return entry, (1.0 if entry else 0.0)
    if isinstance(entry, (int, float)):
        prob = float(entry)
        if not math.isfinite(prob):
            return None, None
        return (prob >= 0.5), prob
    if isinstance(entry, Mapping):
        prob_raw = entry.get(
            "noul",
            entry.get("prob", entry.get("probability", entry.get("p_true"))),
        )
        prob: float | None = None
        if isinstance(prob_raw, (int, float)) and not isinstance(prob_raw, bool):
            cand = float(prob_raw)
            if math.isfinite(cand):
                prob = cand
        val = entry.get("value", entry.get("answer", entry.get("result")))
        if isinstance(val, bool):
            return val, prob
        if isinstance(val, str):
            low = val.strip().lower()
            if low in {"true", "yes", "1"}:
                return True, prob
            if low in {"false", "no", "0"}:
                return False, prob
        if prob is not None:
            return (prob >= 0.5), prob
    return None, None


def _run_jev_grounding(
    *,
    content_text: str,
    source_text: str,
    deterministic_only: bool,
    jev_evaluator: Callable[[Mapping[str, Any], Sequence[Mapping[str, Any]]], Any] | None,
) -> tuple[str, dict[str, Any], bool]:
    state = {
        "source_excerpt": source_text[:6000],
        "deliverable_excerpt": content_text[:6000],
    }
    raw_result: Any = None

    if jev_evaluator is not None:
        try:
            raw_result = jev_evaluator(state, _JEV_GROUNDING_QUESTIONS)
        except Exception as exc:  # noqa: BLE001
            return "deterministic_fallback", {"error": str(exc)}, False
    elif not deterministic_only:
        try:
            from fractalpus.jev_cells.ask_pack_core import ask_pack, is_configured

            if is_configured():
                raw_result = ask_pack(
                    state,
                    _JEV_GROUNDING_QUESTIONS,
                    model="jev-1.16.0",
                    caller_scope="deliverable_qa_gate",
                    emit_receipt=True,
                )
        except Exception as exc:  # noqa: BLE001
            return "deterministic_fallback", {"error": str(exc)}, False

    if raw_result is None:
        return "deterministic_fallback", {}, False

    answers: Mapping[str, Any] | None = None
    call_id: str | None = None
    model_used: str | None = None
    if isinstance(raw_result, Mapping):
        raw_status = raw_result.get("status", "")
        status = str(getattr(raw_status, "value", raw_status) or "").strip().lower()
        if status in {"", "ok", "verified", "cached", "success"}:
            if isinstance(raw_result.get("answers"), Mapping):
                answers = raw_result["answers"]
            else:
                answers = raw_result
        if raw_result.get("call_id"):
            call_id = str(raw_result["call_id"])
        if raw_result.get("model"):
            model_used = str(raw_result["model"])
    else:
        raw_status = getattr(raw_result, "status", "")
        status = str(getattr(raw_status, "value", raw_status) or "").strip().lower()
        cand = getattr(raw_result, "answers", None)
        if isinstance(cand, Mapping) and cand and status in {"", "ok", "verified", "cached", "success"}:
            answers = cand
        raw_call_id = getattr(raw_result, "call_id", None)
        if raw_call_id:
            call_id = str(raw_call_id)
        raw_model = getattr(raw_result, "model", None)
        if raw_model:
            model_used = str(raw_model)

    if not answers:
        return "deterministic_fallback", {}, False

    backstory_val, backstory_prob = _parse_jev_noul(answers.get("contains_hallucinated_backstory"))
    distort_val, distort_prob = _parse_jev_noul(answers.get("contradicts_or_distorts_source_facts"))
    ready_val, ready_prob = _parse_jev_noul(answers.get("ready_for_human_without_embarrassment"))

    if backstory_val is None and distort_val is None and ready_val is None:
        return "deterministic_fallback", {}, False

    failed = False
    if backstory_val is True or (backstory_prob is not None and backstory_prob >= 0.55):
        failed = True
    if distort_val is True or (distort_prob is not None and distort_prob >= 0.55):
        failed = True
    if ready_val is False or (ready_prob is not None and ready_prob <= 0.45):
        failed = True

    parsed: dict[str, Any] = {
        "contains_hallucinated_backstory": {"value": backstory_val, "prob": backstory_prob},
        "contradicts_or_distorts_source_facts": {"value": distort_val, "prob": distort_prob},
        "ready_for_human_without_embarrassment": {"value": ready_val, "prob": ready_prob},
    }
    if call_id is not None:
        parsed["call_id"] = call_id
    if model_used is not None:
        parsed["model"] = model_used
    return "hosted_jev", parsed, failed


def _parse_currency_decimal(token: str) -> Decimal | None:
    m = _CURRENCY_RE.fullmatch(token.strip())
    if not m:
        return None
    raw_num = m.group(1).replace(",", "")
    try:
        amount = Decimal(raw_num)
    except InvalidOperation:
        return None
    suf = (m.group(2) or "").lower()
    if suf in {"k", "thousand"}:
        amount *= Decimal(1000)
    elif suf in {"m", "million"}:
        amount *= Decimal(1000000)
    elif suf in {"b", "billion"}:
        amount *= Decimal(1000000000)
    return amount.normalize()


def _metric_token_supported(
    token: str,
    *,
    evidence_lower: str,
    evidence_no_commas: str,
    evidence_unit_norm: str,
) -> bool:
    cleaned = token.strip().rstrip(".,;:!?)'\"")
    if not cleaned:
        return True

    # Currency exact magnitude comparison ($58K == $58,000 == $58000; $58 != $58K or $58.99)
    target_currency = _parse_currency_decimal(cleaned)
    if target_currency is not None:
        for m in _CURRENCY_RE.finditer(evidence_lower):
            ev_amount = _parse_currency_decimal(m.group(0))
            if ev_amount is not None and ev_amount == target_currency:
                return True
        return False

    tok_lower = cleaned.lower()
    tok_no_commas = tok_lower.replace(",", "")
    tok_unit_norm = re.sub(r"(\d)\s+([a-z%])", r"\1\2", tok_no_commas)

    # Exact boundary-aware check against raw/de-comma/unit-normalized evidence.
    # Allow trailing sentence punctuation (e.g. '420ms.', '#3053.', 'v5.2.0.') while
    # still rejecting fractional/version continuations like 'v5.2' matching 'v5.2.0'.
    for candidate, haystack in (
        (tok_lower, evidence_lower),
        (tok_no_commas, evidence_no_commas),
        (tok_unit_norm, evidence_unit_norm),
    ):
        pat = re.compile(
            rf"(?<![\w$.,]){re.escape(candidate)}(?![\w%]|\.\d)",
            re.IGNORECASE,
        )
        if pat.search(haystack):
            return True

    return False


def _check_factual_grounding(
    *,
    content_text: str,
    source_text: str,
    deterministic_only: bool,
    jev_evaluator: Callable[[Mapping[str, Any], Sequence[Mapping[str, Any]]], Any] | None,
    kind: str = "",
    repo_root: str | Path | None = None,
    allowed_evidence_text: str | None = None,
) -> tuple[dict[str, Any], list[str], str]:
    errors: list[str] = []
    source_lower = source_text.lower()
    content_lower = content_text.lower()
    allowed_lower = (allowed_evidence_text or "").lower()
    offending_spans: list[dict[str, Any]] = []

    # 1. Timeline fabrication trap
    timeline_hits: list[str] = []
    for pat in _TIMELINE_FABRICATION_PATTERNS:
        for m in pat.finditer(content_text):
            phrase = m.group(0).strip()
            if phrase.lower() not in source_lower:
                timeline_hits.append(phrase)
                offending_spans.append(
                    {
                        "kind": "timeline_fabrication",
                        "span": phrase,
                        "line_number": content_text.count("\n", 0, m.start()) + 1,
                    }
                )
    if timeline_hits:
        errors.append("HALLUCINATED_TIMELINE_FABRICATION")

    # 2. Currency-to-count distortion trap
    distortion_hits: list[str] = []
    for m in _CURRENCY_RE.finditer(source_text):
        for variant in _currency_magnitude_variants(m.group(1), m.group(2)):
            pat = re.compile(
                rf"(?<!\$)\b{re.escape(variant)}\b(?:\s+[\w-]+){{0,3}}\s+(?:{_COUNT_NOUNS})\b",
                re.IGNORECASE,
            )
            for hit in pat.finditer(content_text):
                phrase = hit.group(0).strip()
                if phrase.lower() not in source_lower:
                    distortion_hits.append(phrase)
                    offending_spans.append(
                        {
                            "kind": "currency_to_count_distortion",
                            "span": phrase,
                            "line_number": content_text.count("\n", 0, hit.start()) + 1,
                        }
                    )
    if distortion_hits:
        errors.append("CURRENCY_TO_COUNT_DISTORTION")

    # 2b. Fabricated repo-relative file paths
    fabricated_paths: list[str] = []
    if repo_root is not None:
        root_path = Path(repo_root)
        seen_fabricated: set[str] = set()
        for m in _REPO_PATH_RE.finditer(content_text):
            rel_path = m.group(0).rstrip(".,;:!?)'\"").replace("\\", "/")
            rel_lower = rel_path.lower()
            if rel_lower in seen_fabricated:
                continue
            if (root_path / rel_path).exists():
                continue
            if rel_lower in source_lower:
                continue
            if allowed_lower and rel_lower in allowed_lower:
                continue
            seen_fabricated.add(rel_lower)
            fabricated_paths.append(rel_path)
            offending_spans.append(
                {
                    "kind": "fabricated_file_path",
                    "span": rel_path,
                    "line_number": content_text.count("\n", 0, m.start()) + 1,
                }
            )
        if fabricated_paths:
            errors.append("FABRICATED_FILE_PATH_DETECTED")

    # 2c. Unsupported numeric/metric claims for investigative_brief & humanizer_report
    unsupported_metrics: list[str] = []
    if kind in _NUMERIC_GROUNDING_KINDS:
        evidence_lower = (source_text + "\n" + (allowed_evidence_text or "")).lower()
        evidence_no_commas = evidence_lower.replace(",", "")
        evidence_unit_norm = re.sub(r"(\d)\s+([a-z%])", r"\1\2", evidence_no_commas)
        for m in _NUMERIC_CLAIM_RE.finditer(content_text):
            token = m.group(0).strip()
            if not _metric_token_supported(
                token,
                evidence_lower=evidence_lower,
                evidence_no_commas=evidence_no_commas,
                evidence_unit_norm=evidence_unit_norm,
            ):
                unsupported_metrics.append(token)
                offending_spans.append(
                    {
                        "kind": "unsupported_numeric_claim",
                        "span": token,
                        "line_number": content_text.count("\n", 0, m.start()) + 1,
                    }
                )
        if unsupported_metrics:
            errors.append("UNSUPPORTED_NUMERIC_CLAIM")

    # 3. Core source anchor coverage
    anchors = _extract_core_source_anchors(source_text)
    matched_anchors = [a for a in anchors if a.lower() in content_lower]
    anchor_ratio = (len(matched_anchors) / len(anchors)) if anchors else 1.0
    if len(anchors) >= 3 and anchor_ratio < 0.25:
        errors.append("MISSING_CORE_SOURCE_ANCHORS")

    # 4. Hosted Jev 1.16.0 S1 Noul Pack
    provenance, jev_parsed, jev_failed = _run_jev_grounding(
        content_text=content_text,
        source_text=source_text,
        deterministic_only=deterministic_only,
        jev_evaluator=jev_evaluator,
    )
    if jev_failed:
        errors.append("JEV_S1_HALLUCINATION_OR_DISTORTION_DETECTED")

    detail = {
        "ok": not errors,
        "grounding_provenance": provenance,
        "timeline_fabrications": timeline_hits,
        "currency_to_count_distortions": distortion_hits,
        "fabricated_file_paths": fabricated_paths,
        "unsupported_numeric_claims": unsupported_metrics,
        "offending_spans": offending_spans,
        "source_anchor_count": len(anchors),
        "matched_anchor_count": len(matched_anchors),
        "anchor_coverage_ratio": round(anchor_ratio, 4),
        "jev_answers": jev_parsed,
        "errors": list(errors),
    }
    return detail, errors, provenance


def _load_gh_records(
    gh_receipt_path: str | Path | None,
    gh_receipt: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> tuple[list[dict[str, Any]], str]:
    if gh_receipt is not None:
        if isinstance(gh_receipt, Mapping):
            return [dict(gh_receipt)], "inline_dict"
        return [dict(item) for item in gh_receipt if isinstance(item, Mapping)], "inline_list"

    if gh_receipt_path is None:
        return [], "none"

    p = Path(gh_receipt_path)
    if not p.is_file():
        return [], f"missing:{p}"

    raw = p.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        return [], f"empty:{p}"

    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return [parsed], str(p)
        if isinstance(parsed, list):
            return [dict(x) for x in parsed if isinstance(x, Mapping)], str(p)
    except json.JSONDecodeError:
        records: list[dict[str, Any]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    records.append(obj)
            except json.JSONDecodeError:
                continue
        if records:
            return records, str(p)
    return [], f"invalid:{p}"


def _has_real_http_url(record: Mapping[str, Any]) -> bool:
    urls: list[str] = []
    for key in ("url", "target_url", "page_url"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            urls.append(val.strip())
    raw_urls = record.get("urls")
    if isinstance(raw_urls, Sequence) and not isinstance(raw_urls, (str, bytes)):
        for item in raw_urls:
            if isinstance(item, str) and item.strip():
                urls.append(item.strip())
    for u in urls:
        if _HTTP_URL_RE.match(u):
            return True
    return False


def _has_real_dom_or_window_proof(record: Mapping[str, Any]) -> bool:
    if record.get("dom_snapshot_sha256") or record.get("dom_receipt"):
        return True
    dom_nodes = record.get("dom_nodes_verified")
    if (
        not isinstance(dom_nodes, bool)
        and isinstance(dom_nodes, (int, float))
        and math.isfinite(dom_nodes)
        and dom_nodes > 0
    ):
        return True
    return bool(
        record.get("window_title")
        or record.get("window_hwnd")
        or record.get("cdp_target_id")
    )


def _has_local_html_only_pointer(record: Mapping[str, Any]) -> bool:
    for key in ("url", "target_url", "page_url", "output_path", "html_path", "artifact_path"):
        val = record.get(key)
        if isinstance(val, str):
            low = val.strip().lower()
            if low.startswith("file://"):
                return True
            if not _HTTP_URL_RE.match(low) and low.endswith((".html", ".htm")):
                return True
    return False


def _check_real_actuation(
    *,
    kind: str,
    content_text: str,
    gh_receipt_path: str | Path | None,
    gh_receipt: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> tuple[dict[str, Any], list[str]]:
    errors: list[str] = []
    mandatory = kind in _MANDATORY_ACTUATION_KINDS
    records, source = _load_gh_records(gh_receipt_path, gh_receipt)

    if not records:
        if mandatory:
            if "staged_at_tier_b_gate" in content_text.lower() or ".html" in content_text.lower():
                errors.append("INTENT_META_SUBSTITUTION_STATIC_PROXY_REJECTED")
            else:
                errors.append("MISSING_GHOST_HANDS_EXECUTION_PROOF")
        return {
            "ok": not errors,
            "mandatory": mandatory,
            "source": source,
            "record_count": 0,
            "errors": list(errors),
        }, errors

    proxy_detected = False
    live_proof_verified = False

    for rec in records:
        if rec.get("live_ghost_hands_invoked") is False:
            proxy_detected = True
        if rec.get("static_html_proxy") is True or rec.get("regex_prefill_only") is True:
            proxy_detected = True

        for mode_key in ("backend_used", "mode", "method", "generator"):
            val = str(rec.get(mode_key) or "").strip().lower()
            if val in _BANNED_PROXY_MODES:
                proxy_detected = True

        rec_text = json.dumps(rec, sort_keys=True).lower()
        if "staged_at_tier_b_gate" in rec_text and rec.get("live_ghost_hands_invoked") is not True:
            proxy_detected = True

        has_real_proof = _has_real_http_url(rec) or _has_real_dom_or_window_proof(rec)
        if _has_local_html_only_pointer(rec) and not has_real_proof:
            proxy_detected = True

        explicit_live = rec.get("live_ghost_hands_invoked") is True
        backend = str(rec.get("backend_used") or "").strip().lower()
        raw_executed = rec.get("executed_count")
        raw_paused_b = rec.get("paused_tier_b_count")
        executed = (
            int(raw_executed)
            if not isinstance(raw_executed, bool)
            and isinstance(raw_executed, (int, float))
            and math.isfinite(raw_executed)
            and raw_executed > 0
            else 0
        )
        paused_b = (
            int(raw_paused_b)
            if not isinstance(raw_paused_b, bool)
            and isinstance(raw_paused_b, (int, float))
            and math.isfinite(raw_paused_b)
            and raw_paused_b > 0
            else 0
        )
        valid_jsonl_live = (
            rec.get("abstained") is False
            and bool(backend)
            and backend not in _BANNED_PROXY_MODES
            and (executed >= 1 or paused_b >= 1)
        )

        if (explicit_live or valid_jsonl_live) and has_real_proof:
            live_proof_verified = True

    if proxy_detected:
        errors.append("INTENT_META_SUBSTITUTION_STATIC_PROXY_REJECTED")
    elif not live_proof_verified:
        errors.append("INSUFFICIENT_GHOST_HANDS_PROOF")

    detail = {
        "ok": not errors,
        "mandatory": mandatory,
        "source": source,
        "record_count": len(records),
        "proxy_detected": proxy_detected,
        "live_proof_verified": live_proof_verified,
        "errors": list(errors),
    }
    return detail, errors


def _check_audio_artifact_integrity(
    *,
    artifact: Path,
    content_path: Path | None,
    content_text: str,
    source_text: str | None,
    audio_path: str | Path | None,
    synth_manifest_path: str | Path | None,
    pre_render: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    errors: list[str] = []
    base_dir = artifact if artifact.is_dir() else (content_path.parent if content_path else artifact.parent)

    resolved_audio: Path | None = None
    resolved_manifest = (
        Path(synth_manifest_path) if synth_manifest_path is not None else (base_dir / "synth_manifest.json")
    )
    missing_segments = 0
    silent_chapters = 0
    leaked_speaker_prefixes = 0

    if not pre_render:
        if audio_path is not None:
            resolved_audio = Path(audio_path)
        else:
            for name in ("podcast.wav", "podcast.mp3"):
                cand = base_dir / name
                if cand.is_file():
                    resolved_audio = cand
                    break

        if resolved_audio is None or not resolved_audio.is_file() or resolved_audio.stat().st_size <= 0:
            errors.append("MISSING_PODCAST_AUDIO_ARTIFACT")

        manifest: dict[str, Any] | None = None
        if not resolved_manifest.is_file():
            errors.append("MISSING_SYNTH_MANIFEST")
        else:
            try:
                loaded = json.loads(resolved_manifest.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    manifest = loaded
                else:
                    errors.append("MISSING_SYNTH_MANIFEST")
            except (OSError, ValueError):
                errors.append("MISSING_SYNTH_MANIFEST")

        if manifest is not None:
            top_missing = int(manifest.get("missing_segments") or 0)
            top_silent = int(manifest.get("silent_chapters") or 0)
            top_leaked = int(manifest.get("leaked_speaker_prefixes") or 0)
            ch_missing = 0
            ch_silent = 0
            ch_leaked = 0
            chapters = manifest.get("chapters")
            if isinstance(chapters, list):
                for ch in chapters:
                    if not isinstance(ch, Mapping):
                        continue
                    ch_missing += int(ch.get("missing_segments") or 0)
                    if ch.get("silent") is True or ch.get("is_silent") is True:
                        ch_silent += 1
                    ch_leaked += int(ch.get("leaked_speaker_prefixes") or 0)
            missing_segments = max(top_missing, ch_missing)
            silent_chapters = max(top_silent, ch_silent)
            leaked_speaker_prefixes = max(top_leaked, ch_leaked)

            if missing_segments > 0:
                errors.append("AUDIO_MISSING_SEGMENTS")
            if silent_chapters > 0:
                errors.append("AUDIO_SILENT_CHAPTERS")
            if leaked_speaker_prefixes > 0:
                errors.append("AUDIO_LEAKED_SPEAKER_PREFIXES")

    # Canned _CHAPTER_BLUEPRINTS trap
    canned_matches: list[str] = []
    if source_text and re.search(r"(?m)^\s*(?:#{2,3}\s+|chapter\s+\d+)", source_text, re.IGNORECASE):
        canned_titles = {t.lower() for t in _load_canned_blueprint_titles()}
        source_lower = source_text.lower()
        script_headings = [
            _CHAPTER_PREFIX_RE.sub("", m.group(1)).strip()
            for m in _H2_HEADING_RE.finditer(content_text)
        ]
        for heading in script_headings:
            low = heading.lower()
            if low in canned_titles and low not in source_lower:
                canned_matches.append(heading)
        if script_headings and (
            len(canned_matches) >= 2
            or (len(canned_matches) / len(script_headings)) >= 0.30
        ):
            errors.append("CANNED_CHAPTER_BLUEPRINTS_DETECTED")

    detail = {
        "ok": not errors,
        "pre_render": pre_render,
        "audio_path": str(resolved_audio) if resolved_audio else None,
        "synth_manifest_path": str(resolved_manifest),
        "missing_segments": missing_segments,
        "silent_chapters": silent_chapters,
        "leaked_speaker_prefixes": leaked_speaker_prefixes,
        "canned_chapter_matches": canned_matches,
        "errors": list(errors),
    }
    return detail, errors


def verify_deliverable_qa(
    *,
    kind: str,
    artifact_path: str | Path,
    source_path: str | Path | None = None,
    source_text: str | None = None,
    gh_receipt_path: str | Path | None = None,
    gh_receipt: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    readback_attestation: Mapping[str, Any] | None = None,
    readback_attestation_path: str | Path | None = None,
    attested_sha256: str | None = None,
    reviewer: str | None = None,
    author: str | None = None,
    audio_path: str | Path | None = None,
    synth_manifest_path: str | Path | None = None,
    content_text: str | None = None,
    repo_root: str | Path | None = None,
    allowed_evidence_text: str | None = None,
    pre_render: bool = False,
    deterministic_only: bool = False,
    jev_evaluator: Callable[[Mapping[str, Any], Sequence[Mapping[str, Any]]], Any] | None = None,
    behavioral_checks: Mapping[str, Mapping[str, Any]] | None = None,
) -> DeliverableQAReceiptV1:
    """Run all fail-closed Deliverable QA checks and return a signed receipt."""
    artifact = Path(artifact_path)
    if kind not in SUPPORTED_DELIVERABLE_KINDS:
        receipt = DeliverableQAReceiptV1(
            kind=str(kind),
            ok=False,
            artifact_path=str(artifact),
            content_path=None,
            content_sha256=None,
            grounding_provenance="not_applicable",
            checks={},
            errors=["UNSUPPORTED_DELIVERABLE_KIND"],
            warnings=[],
        )
        _emit_ledger_best_effort(str(kind), False, receipt.errors)
        return receipt

    checks: dict[str, dict[str, Any]] = {}
    all_errors: list[str] = []
    warnings: list[str] = []

    # Check 1: Mandatory Full-Content Readback & SHA-256 Attestation
    readback_detail, readback_errors, content_path, content_sha256, resolved_content_text = (
        _check_content_readback(
            kind=kind,
            artifact=artifact,
            readback_attestation=readback_attestation,
            readback_attestation_path=readback_attestation_path,
            attested_sha256=attested_sha256,
            reviewer=reviewer,
            author=author,
            content_text_override=content_text,
        )
    )
    checks["content_readback"] = readback_detail
    all_errors.extend(readback_errors)

    # Resolve source text for Check 2 and Check 4 (treat blank inline source_text as absent)
    effective_source_text = (
        source_text if (source_text is not None and source_text.strip()) else None
    )
    if source_path is not None:
        sp = Path(source_path)
        if not sp.is_file():
            all_errors.append("MISSING_SOURCE_PATH")
        elif effective_source_text is None:
            try:
                loaded_src = sp.read_text(encoding="utf-8", errors="replace")
                if not loaded_src.strip():
                    all_errors.append("MISSING_SOURCE_PATH")
                else:
                    effective_source_text = loaded_src
            except OSError:
                all_errors.append("MISSING_SOURCE_PATH")
    if effective_source_text is None and kind == "podcast_episode" and content_path is not None:
        sibling_briefing = content_path.parent / "source_briefing.md"
        if sibling_briefing.is_file():
            effective_source_text = sibling_briefing.read_text(encoding="utf-8", errors="replace")

    source_sha256 = compute_source_sha256(effective_source_text)

    # Check 2: Factual Grounding & Anti-Hallucination Audit
    grounding_provenance = "not_applicable"
    if (
        effective_source_text is not None
        or repo_root is not None
        or kind in _NUMERIC_GROUNDING_KINDS
    ):
        grounding_detail, grounding_errors, grounding_provenance = _check_factual_grounding(
            content_text=resolved_content_text,
            source_text=effective_source_text or "",
            deterministic_only=deterministic_only,
            jev_evaluator=jev_evaluator,
            kind=kind,
            repo_root=repo_root,
            allowed_evidence_text=allowed_evidence_text,
        )
        checks["factual_grounding"] = grounding_detail
        all_errors.extend(grounding_errors)

    # Check 3: Anti-Meta-Substitution Real Actuation Check
    if kind in _MANDATORY_ACTUATION_KINDS or gh_receipt_path is not None or gh_receipt is not None:
        actuation_detail, actuation_errors = _check_real_actuation(
            kind=kind,
            content_text=resolved_content_text,
            gh_receipt_path=gh_receipt_path,
            gh_receipt=gh_receipt,
        )
        checks["real_actuation"] = actuation_detail
        all_errors.extend(actuation_errors)

    # Check 4: Audio / Artifact Integrity (podcast_episode)
    if kind == "podcast_episode":
        audio_detail, audio_errors = _check_audio_artifact_integrity(
            artifact=artifact,
            content_path=content_path,
            content_text=resolved_content_text,
            source_text=effective_source_text,
            audio_path=audio_path,
            synth_manifest_path=synth_manifest_path,
            pre_render=pre_render,
        )
        checks["audio_artifact_integrity"] = audio_detail
        all_errors.extend(audio_errors)

    # Check 5: Optional caller-supplied real behavioral check results (fail-closed)
    if behavioral_checks is not None:
        if not isinstance(behavioral_checks, Mapping):
            checks["behavioral_checks"] = {
                "ok": False,
                "total": 0,
                "passed": 0,
                "failed": ["<invalid_behavioral_checks>"],
                "results": {},
            }
            all_errors.append("BEHAVIORAL_CHECK_FAILED")
        elif behavioral_checks:
            failed_behavioral: list[str] = []
            normalized_behavioral: dict[str, dict[str, Any]] = {}
            for check_name, check_payload in behavioral_checks.items():
                if not isinstance(check_payload, Mapping):
                    entry: dict[str, Any] = {"ok": False, "error": "invalid_payload"}
                    entry_ok = False
                else:
                    entry = dict(check_payload)
                    entry_ok = entry.get("ok") is True
                    entry["ok"] = entry_ok
                normalized_behavioral[str(check_name)] = entry
                if not entry_ok:
                    failed_behavioral.append(str(check_name))
            checks["behavioral_checks"] = {
                "ok": not failed_behavioral,
                "total": len(normalized_behavioral),
                "passed": len(normalized_behavioral) - len(failed_behavioral),
                "failed": failed_behavioral,
                "results": normalized_behavioral,
            }
            if failed_behavioral:
                all_errors.append("BEHAVIORAL_CHECK_FAILED")

    deduped_errors = list(dict.fromkeys(all_errors))
    ok = len(deduped_errors) == 0

    receipt = DeliverableQAReceiptV1(
        kind=kind,
        ok=ok,
        artifact_path=str(artifact),
        content_path=str(content_path) if content_path else None,
        content_sha256=content_sha256,
        source_sha256=source_sha256,
        phase="pre_render" if pre_render else "final",
        grounding_provenance=grounding_provenance,
        checks=checks,
        errors=deduped_errors,
        warnings=warnings,
    )
    _emit_ledger_best_effort(kind, ok, deduped_errors)
    return receipt


def evaluate_incumbent_promotion_gate(
    *,
    incumbent_metric: float | None,
    candidate_metric: float,
    direction: str = "higher_is_better",
    correctness_passed: bool,
    anti_monkey_paw_passed: bool,
    total_budget_s: float | None = None,
    elapsed_s: float | None = None,
    safe_swap_lock_fraction: float = 0.15,
    final_verification_window_s: float = 180.0,
    verified_safe_swap: bool = False,
    is_rollback: bool = False,
    verification_receipt: Mapping[str, Any] | None = None,
    reason: str = "",
) -> Any:
    """Delegate incumbent promotion and clock-budget checks to ``incumbent_ratchet``."""
    from fractalpus.quality.incumbent_ratchet import (
        evaluate_clock_budget,
        evaluate_promotion,
    )

    clock_status = None
    if total_budget_s is not None and elapsed_s is not None:
        clock_status = evaluate_clock_budget(
            total_budget_s,
            elapsed_s,
            safe_swap_lock_fraction=safe_swap_lock_fraction,
            final_verification_window_s=final_verification_window_s,
        )

    return evaluate_promotion(
        incumbent_metric=incumbent_metric,
        candidate_metric=candidate_metric,
        direction=direction,
        correctness_passed=correctness_passed,
        anti_monkey_paw_passed=anti_monkey_paw_passed,
        clock_status=clock_status,
        verified_safe_swap=verified_safe_swap,
        is_rollback=is_rollback,
        verification_receipt=verification_receipt,
        reason=reason,
    )


def evaluate_hardware_action_gate(
    entries: Sequence[Mapping[str, Any] | str] | Mapping[str, Any] | str | None,
    *,
    require_hardware_actions: bool = False,
) -> Any:
    """Delegate Canon Law 1 hardware-action verification to ``hardware_action_gate``."""
    from fractalpus.quality.hardware_action_gate import (
        evaluate_hardware_action_gate as _evaluate_hardware_action_gate,
    )

    return _evaluate_hardware_action_gate(
        entries,
        require_hardware_actions=require_hardware_actions,
    )
