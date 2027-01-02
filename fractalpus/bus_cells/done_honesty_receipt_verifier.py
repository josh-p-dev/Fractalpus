"""Distributed bus DONE.json Honesty Ladder receipt integrity verifier (HX-2 #9409).

Verifies DONE.json payloads against ``fractalpus.bus_cells.done_honesty_cell``
and ``fractalpus.honesty_ladder`` with fail-closed rejection of:
- Fabricated ``live_verified`` (or ``activated_live: true``) claims lacking
  genuine live execution receipts, or contradicting ``activated_live: false``.
- Celebratory theater prose lacking primary tool receipts.
- Self-certified / downgraded ``DecisionEffectV1`` or ``operational_credit`` claims.
- Missing, malformed, or mismatched PR URL, git SHA, or ``gh_issue_updated``
  closeout receipts.

Every verification result carries a deterministic ``SHA-384`` integrity receipt
verifiable via ``verify_integrity_receipt_digest`` using ``hmac.compare_digest``.
Pure Python 3.10+ standard library.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import pathlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.honesty_ladder import (
    CANONICAL_VERIFICATION_TIERS,
    HONESTY_TIER_LIVE_VERIFIED,
    classify_receipt,
    normalize_verification_tier,
)

from .done_honesty_cell import (
    _GIT_SHA_RE,
    _SIGNAL_RECEIPT_PATTERNS,
    _THEATER_PROSE_RE,
    _extract_positive_int,
    _is_nonempty_str,
    _read_done_json_bom_safe,
    _validate_honesty_fields,
    assess_done_honesty,
    validate_done_board_closeout,
)

__all__ = [
    "RECEIPT_SCHEMA_VERSION",
    "HonestyIntegrityReceipt",
    "HonestyReceiptVerificationResult",
    "build_integrity_receipt",
    "verify_done_honesty_file",
    "verify_done_honesty_receipt",
    "verify_integrity_receipt_digest",
]

RECEIPT_SCHEMA_VERSION = "1.0"

_LIVE_PROVENANCES: frozenset[str] = frozenset(
    {"live_execution", "live_verified", "e2e_live", "production_receipt"}
)
_SHA_KEYS: tuple[str, ...] = ("head_sha", "pr_sha", "commit_sha", "sha")
_LIVE_RECEIPT_DICT_KEYS: tuple[str, ...] = (
    "live_receipt",
    "e2e_receipt",
    "execution_receipt",
    "command_receipt",
)
_GENERAL_RECEIPT_KEYS: tuple[str, ...] = (
    "receipts",
    "evidence",
    "verification",
    "live_output",
    "command_output",
    "stdout",
)
_CONCRETE_RECEIPT_FIELDS: tuple[str, ...] = (
    "command",
    "cmd",
    "stdout",
    "output",
    "test_output",
    "receipt_id",
    "url",
    "sha",
    "git_sha",
    "head_sha",
    "artifact_path",
    "log_path",
)
_PROSE_SCAN_KEYS: tuple[str, ...] = (
    "summary",
    "goal",
    "notes",
    "verification",
    "evidence",
    "receipts",
)
_DIGEST_FIELD_NAMES: tuple[str, ...] = (
    "schema_version",
    "payload_digest",
    "verdict",
    "claimed_tier",
    "effective_tier",
    "reason_codes",
    "pr_url",
    "head_sha",
    "issue_number",
    "gh_issue_updated",
    "verified_at_utc",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha384_hex(text: str) -> str:
    return hashlib.sha384(text.encode("utf-8")).hexdigest()


def _is_sha384_hex(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 96:
        return False
    if value != value.lower():
        return False
    return all(ch in "0123456789abcdef" for ch in value)


def _text_has_signal_receipt(text: str) -> bool:
    return any(pat.search(text) for _, pat in _SIGNAL_RECEIPT_PATTERNS)


def _text_theater_hits(text: str) -> list[str]:
    return sorted({m.group(0).lower() for m in _THEATER_PROSE_RE.finditer(text)})


def _collect_text_snippets(data: Mapping[str, Any], keys: tuple[str, ...]) -> list[str]:
    parts: list[str] = []
    for key in keys:
        val = data.get(key)
        if _is_nonempty_str(val):
            parts.append(str(val).strip())
        elif isinstance(val, list):
            for item in val:
                if _is_nonempty_str(item):
                    parts.append(str(item).strip())
                elif isinstance(item, Mapping):
                    parts.append(_canonical_json(item))
        elif isinstance(val, Mapping) and val:
            parts.append(_canonical_json(val))
    return parts


def _entry_has_live_receipt_evidence(entry: Any) -> bool:
    """Return True if a receipt entry contains concrete live execution evidence."""
    if _is_nonempty_str(entry):
        return _text_has_signal_receipt(str(entry).strip())
    if isinstance(entry, Mapping):
        exit_code = entry.get("exit_code")
        if not isinstance(exit_code, bool) and exit_code == 0:
            if any(_is_nonempty_str(entry.get(k)) for k in _CONCRETE_RECEIPT_FIELDS):
                return True
            if str(entry.get("provenance") or "").strip().lower() in _LIVE_PROVENANCES:
                return True
        if any(_is_nonempty_str(entry.get(k)) for k in _CONCRETE_RECEIPT_FIELDS):
            prov = str(entry.get("provenance") or "").strip().lower()
            tier = normalize_verification_tier(entry.get("verification_tier"))
            if prov in _LIVE_PROVENANCES or tier == HONESTY_TIER_LIVE_VERIFIED:
                return True
            # Accept concrete receipt dict only if exit_code is not explicitly failing.
            if exit_code is None:
                for k in ("command", "stdout", "output", "test_output", "receipt_id"):
                    if _is_nonempty_str(entry.get(k)):
                        return True
        return False
    if isinstance(entry, list):
        return any(_entry_has_live_receipt_evidence(item) for item in entry)
    return False


def _has_live_execution_receipt(data: Mapping[str, Any]) -> bool:
    """Determine whether ``data`` carries concrete, non-fabricated live execution evidence."""
    raw_exit = data.get("exit_code")
    if raw_exit is not None and (isinstance(raw_exit, bool) or raw_exit != 0):
        return False

    # Check dedicated live/e2e/execution receipt keys first.
    for key in _LIVE_RECEIPT_DICT_KEYS:
        val = data.get(key)
        if val is not None and _entry_has_live_receipt_evidence(val):
            return True

    # Check top-level provenance + concrete receipt backing.
    provenance = str(data.get("provenance") or "").strip().lower()
    has_concrete_top_level = any(
        _is_nonempty_str(data.get(k))
        for k in ("command", "cmd", "stdout", "output", "test_output", "receipt_id", "live_command", "live_output")
    )
    if provenance in _LIVE_PROVENANCES and (
        has_concrete_top_level
        or (not isinstance(raw_exit, bool) and raw_exit == 0)
    ):
        return True

    # Check general receipt/evidence fields for concrete live evidence.
    for key in _GENERAL_RECEIPT_KEYS:
        val = data.get(key)
        if val is None:
            continue
        if isinstance(val, Mapping):
            if _entry_has_live_receipt_evidence(val):
                return True
        elif isinstance(val, list):
            if any(_entry_has_live_receipt_evidence(item) for item in val):
                return True
        elif _is_nonempty_str(val):
            text = str(val).strip()
            if _text_has_signal_receipt(text) and (
                provenance in _LIVE_PROVENANCES
                or data.get("live_verified") is True
                or data.get("activated_live") is True
            ):
                return True

    # Check top-level live_verified: true only when backed by concrete output/exit code.
    return bool(
        data.get("live_verified") is True
        and (
            has_concrete_top_level
            or (not isinstance(raw_exit, bool) and raw_exit == 0)
        )
    )


def _validate_extra_sha_fields(
    data: Mapping[str, Any],
) -> tuple[dict[str, str], list[str]]:
    """Validate all SHA fields including ``sha`` against hex format and mutual consistency."""
    errors: list[str] = []
    sha_fields: dict[str, str] = {}
    for key in _SHA_KEYS:
        raw_sha = data.get(key)
        if raw_sha is None:
            continue
        sha_str = str(raw_sha).strip()
        if not sha_str:
            continue
        if not _GIT_SHA_RE.match(sha_str):
            if key == "sha":
                errors.append(f"done_board_drift:invalid_sha:{sha_str!r}")
        else:
            sha_fields[key] = sha_str.lower()

    if "sha" in sha_fields and len(sha_fields) >= 2:
        s_main = sha_fields["sha"]
        for other_key, other_val in sha_fields.items():
            if other_key == "sha":
                continue
            if not (s_main.startswith(other_val) or other_val.startswith(s_main)):
                errors.append(
                    f"done_board_drift:pr_sha_mismatch:sha={s_main},{other_key}={other_val}"
                )
    return sha_fields, errors


@dataclass(frozen=True)
class HonestyIntegrityReceipt:
    """Deterministic SHA-384 integrity receipt for a DONE.json honesty evaluation."""

    schema_version: str
    payload_digest: str
    verdict: str
    claimed_tier: str | None
    effective_tier: str
    reason_codes: tuple[str, ...]
    pr_url: str | None
    head_sha: str | None
    issue_number: int | None
    gh_issue_updated: bool | None
    verified_at_utc: str
    integrity_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "payload_digest": self.payload_digest,
            "verdict": self.verdict,
            "claimed_tier": self.claimed_tier,
            "effective_tier": self.effective_tier,
            "reason_codes": list(self.reason_codes),
            "pr_url": self.pr_url,
            "head_sha": self.head_sha,
            "issue_number": self.issue_number,
            "gh_issue_updated": self.gh_issue_updated,
            "verified_at_utc": self.verified_at_utc,
            "integrity_digest": self.integrity_digest,
        }


@dataclass(frozen=True)
class HonestyReceiptVerificationResult:
    """Structured fail-closed verification verdict for a DONE.json payload."""

    approved: bool
    verdict: str
    claimed_tier: str | None
    effective_tier: str
    reason_codes: tuple[str, ...]
    warnings: tuple[str, ...]
    honesty_classification: dict[str, Any]
    board_closeout: dict[str, Any]
    honesty_score: dict[str, Any] | None
    integrity_receipt: HonestyIntegrityReceipt

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "verdict": self.verdict,
            "claimed_tier": self.claimed_tier,
            "effective_tier": self.effective_tier,
            "reason_codes": list(self.reason_codes),
            "warnings": list(self.warnings),
            "honesty_classification": dict(self.honesty_classification),
            "board_closeout": dict(self.board_closeout),
            "honesty_score": dict(self.honesty_score) if self.honesty_score is not None else None,
            "integrity_receipt": self.integrity_receipt.to_dict(),
        }


def build_integrity_receipt(
    *,
    payload_digest: str,
    verdict: str,
    claimed_tier: str | None,
    effective_tier: str,
    reason_codes: list[str] | tuple[str, ...],
    pr_url: str | None,
    head_sha: str | None,
    issue_number: int | None,
    gh_issue_updated: bool | None,
    verified_at_utc: str | None = None,
    schema_version: str = RECEIPT_SCHEMA_VERSION,
) -> HonestyIntegrityReceipt:
    """Build a deterministic SHA-384 integrity receipt over canonical evaluation fields."""
    norm_reasons = tuple(str(r) for r in reason_codes)
    ts = str(verified_at_utc).strip() if _is_nonempty_str(verified_at_utc) else _utc_now_iso()
    digest_payload: dict[str, Any] = {
        "schema_version": schema_version,
        "payload_digest": payload_digest,
        "verdict": verdict,
        "claimed_tier": claimed_tier,
        "effective_tier": effective_tier,
        "reason_codes": list(norm_reasons),
        "pr_url": pr_url,
        "head_sha": head_sha,
        "issue_number": issue_number,
        "gh_issue_updated": gh_issue_updated,
        "verified_at_utc": ts,
    }
    digest = _sha384_hex(_canonical_json(digest_payload))
    return HonestyIntegrityReceipt(
        schema_version=schema_version,
        payload_digest=payload_digest,
        verdict=verdict,
        claimed_tier=claimed_tier,
        effective_tier=effective_tier,
        reason_codes=norm_reasons,
        pr_url=pr_url,
        head_sha=head_sha,
        issue_number=issue_number,
        gh_issue_updated=gh_issue_updated,
        verified_at_utc=ts,
        integrity_digest=digest,
    )


def verify_integrity_receipt_digest(
    receipt: Mapping[str, Any] | HonestyIntegrityReceipt,
) -> bool:
    """Recompute canonical SHA-384 digest and compare via ``hmac.compare_digest``."""
    raw = receipt.to_dict() if isinstance(receipt, HonestyIntegrityReceipt) else receipt
    if not isinstance(raw, Mapping):
        return False
    provided_digest = raw.get("integrity_digest")
    if not _is_sha384_hex(provided_digest):
        return False
    for key in _DIGEST_FIELD_NAMES:
        if key not in raw:
            return False
    digest_payload = {key: raw[key] for key in _DIGEST_FIELD_NAMES}
    try:
        expected_digest = _sha384_hex(_canonical_json(digest_payload))
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(provided_digest, expected_digest)


def _dedupe_codes(codes: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(code for code in codes if code))


def _rejected_result(
    *,
    payload_digest: str,
    reason_codes: list[str],
    claimed_tier: str | None = None,
    effective_tier: str = "hypothesis",
    warnings: list[str] | None = None,
    pr_url: str | None = None,
    head_sha: str | None = None,
    issue_number: int | None = None,
    gh_issue_updated: bool | None = None,
    honesty_classification: dict[str, Any] | None = None,
    board_closeout: dict[str, Any] | None = None,
    honesty_score: dict[str, Any] | None = None,
    verified_at_utc: str | None = None,
) -> HonestyReceiptVerificationResult:
    deduped = _dedupe_codes(reason_codes)
    receipt = build_integrity_receipt(
        payload_digest=payload_digest,
        verdict="rejected",
        claimed_tier=claimed_tier,
        effective_tier=effective_tier,
        reason_codes=deduped,
        pr_url=pr_url,
        head_sha=head_sha,
        issue_number=issue_number,
        gh_issue_updated=gh_issue_updated,
        verified_at_utc=verified_at_utc,
    )
    return HonestyReceiptVerificationResult(
        approved=False,
        verdict="rejected",
        claimed_tier=claimed_tier,
        effective_tier=effective_tier,
        reason_codes=deduped,
        warnings=tuple(warnings or ()),
        honesty_classification=dict(honesty_classification or {}),
        board_closeout=dict(board_closeout or {}),
        honesty_score=dict(honesty_score) if honesty_score is not None else None,
        integrity_receipt=receipt,
    )


def verify_done_honesty_receipt(
    data: Mapping[str, Any],
    *,
    path: pathlib.Path | str | None = None,
    card_data: dict[str, Any] | None = None,
    require_pr_receipts: bool = True,
    verified_at_utc: str | None = None,
) -> HonestyReceiptVerificationResult:
    """Fail-closed verify a ``DONE.json`` mapping against the Honesty Ladder."""
    if not isinstance(data, Mapping):
        payload_digest = _sha384_hex(_canonical_json({"invalid_type": type(data).__name__}))
        return _rejected_result(
            payload_digest=payload_digest,
            reason_codes=["invalid_done_payload:must_be_object"],
            verified_at_utc=verified_at_utc,
        )

    payload: dict[str, Any] = dict(data)
    payload_digest = _sha384_hex(_canonical_json(payload))
    reason_codes: list[str] = []
    warnings: list[str] = []

    raw_tier = payload.get("verification_tier")
    claimed_tier = normalize_verification_tier(raw_tier)
    if raw_tier is not None and claimed_tier not in CANONICAL_VERIFICATION_TIERS:
        reason_codes.append(f"invalid_verification_tier:{raw_tier!r}")

    # 1. Reuse done_honesty_cell field & DecisionEffectV1 validation.
    reason_codes.extend(_validate_honesty_fields(payload))

    # 2. Classify receipt via canonical honesty_ladder.
    classification = classify_receipt(payload).to_dict()
    effective_tier = str(classification.get("tier") or "hypothesis")

    # 3. Optional full assessment when a DONE.json path is supplied.
    honesty_score: dict[str, Any] | None = None
    if path is not None:
        assessed = assess_done_honesty(pathlib.Path(path), payload)
        warnings.extend(str(w) for w in (assessed.get("warnings") or ()))
        raw_score = assessed.get("honesty_score")
        if isinstance(raw_score, dict):
            honesty_score = raw_score
            if raw_score.get("signal_first") is False and raw_score.get("theater_phrase_hits"):
                reason_codes.append("theater_prose_without_receipts")
            merkle_info = raw_score.get("merkle_provenance")
            if isinstance(merkle_info, dict) and merkle_info.get("status") == "tampered":
                reason_codes.append("merkle_provenance_tampered")

    # 4. Fail-closed adversarial check on fabricated live_verified / activated_live claims.
    activated_live = payload.get("activated_live") if isinstance(payload.get("activated_live"), bool) else None
    raw_exit = payload.get("exit_code")
    if claimed_tier == HONESTY_TIER_LIVE_VERIFIED and activated_live is False:
        reason_codes.append("live_verified_conflict:activated_live_false")

    claims_live = claimed_tier == HONESTY_TIER_LIVE_VERIFIED or activated_live is True
    if claims_live:
        if raw_exit is not None and (isinstance(raw_exit, bool) or raw_exit != 0):
            reason_codes.append("live_verified_nonzero_exit_code")
        if not _has_live_execution_receipt(payload):
            reason_codes.append("fabricated_live_verified:missing_live_receipt")

    # 5. Detect celebratory theater prose lacking primary tool receipts.
    prose_snippets = _collect_text_snippets(payload, _PROSE_SCAN_KEYS)
    if prose_snippets:
        combined = "\n".join(prose_snippets)
        theater_hits = _text_theater_hits(combined)
        has_signal = _text_has_signal_receipt(combined)
        if theater_hits and not has_signal:
            reason_codes.append("theater_prose_without_receipts")

    # 6. Board closeout & PR/SHA/issue receipt integrity.
    board_closeout = validate_done_board_closeout(payload, card_data=card_data)
    reason_codes.extend(str(e) for e in (board_closeout.get("errors") or ()))

    sha_fields, extra_sha_errors = _validate_extra_sha_fields(payload)
    reason_codes.extend(extra_sha_errors)

    pr_url = str(payload.get("pr_url") or "").strip() or None
    issue_num = (
        _extract_positive_int(payload.get("ticket_issue"))
        or _extract_positive_int(payload.get("issue_number"))
        or _extract_positive_int(payload.get("gh_issue"))
    )
    if issue_num is None and isinstance(card_data, dict):
        issue_num = _extract_positive_int(card_data.get("ticket_issue"))

    gh_issue_updated = payload.get("gh_issue_updated")
    gh_issue_updated_bool = gh_issue_updated if isinstance(gh_issue_updated, bool) else None
    primary_sha = (
        sha_fields.get("head_sha")
        or sha_fields.get("pr_sha")
        or sha_fields.get("commit_sha")
        or sha_fields.get("sha")
    )

    if require_pr_receipts:
        if not pr_url:
            reason_codes.append("missing_pr_url")
        if not primary_sha and "done_board_drift:missing_pr_sha" not in reason_codes:
            reason_codes.append("missing_pr_sha")
        if gh_issue_updated is not True and not any(
            code.startswith("done_board_drift:missing_gh_issue_updated")
            for code in reason_codes
        ):
            reason_codes.append("missing_gh_issue_updated")

    # Deduplicate while preserving deterministic ordering.
    # Avoid emitting duplicate invalid_verification_tier if _validate_honesty_fields added it.
    deduped = _dedupe_codes(reason_codes)
    approved = len(deduped) == 0
    verdict = "approved" if approved else "rejected"

    receipt = build_integrity_receipt(
        payload_digest=payload_digest,
        verdict=verdict,
        claimed_tier=claimed_tier,
        effective_tier=effective_tier,
        reason_codes=deduped,
        pr_url=pr_url,
        head_sha=primary_sha,
        issue_number=issue_num,
        gh_issue_updated=gh_issue_updated_bool,
        verified_at_utc=verified_at_utc,
    )
    return HonestyReceiptVerificationResult(
        approved=approved,
        verdict=verdict,
        claimed_tier=claimed_tier,
        effective_tier=effective_tier,
        reason_codes=deduped,
        warnings=tuple(warnings),
        honesty_classification=classification,
        board_closeout=board_closeout,
        honesty_score=honesty_score,
        integrity_receipt=receipt,
    )


def verify_done_honesty_file(
    path: pathlib.Path | str,
    *,
    card_data: dict[str, Any] | None = None,
    require_pr_receipts: bool = True,
    verified_at_utc: str | None = None,
) -> HonestyReceiptVerificationResult:
    """Read a ``DONE.json`` file (UTF-8 BOM safe) and verify its Honesty Ladder integrity."""
    target = pathlib.Path(path)
    if not target.is_file():
        payload_digest = _sha384_hex(_canonical_json({"missing_file": target.name}))
        return _rejected_result(
            payload_digest=payload_digest,
            reason_codes=["done_file_missing"],
            verified_at_utc=verified_at_utc,
        )

    data = _read_done_json_bom_safe(target)
    if data is None:
        try:
            raw_bytes = target.read_bytes()
            payload_digest = hashlib.sha384(raw_bytes).hexdigest()
        except OSError:
            payload_digest = _sha384_hex(_canonical_json({"unreadable_file": target.name}))
        return _rejected_result(
            payload_digest=payload_digest,
            reason_codes=["done_file_invalid_json"],
            verified_at_utc=verified_at_utc,
        )

    eff_card = card_data
    if eff_card is None:
        sibling_card = target.parent / "pcp_card.json"
        if sibling_card.is_file():
            eff_card = _read_done_json_bom_safe(sibling_card)

    return verify_done_honesty_receipt(
        data,
        path=target,
        card_data=eff_card,
        require_pr_receipts=require_pr_receipts,
        verified_at_utc=verified_at_utc,
    )
