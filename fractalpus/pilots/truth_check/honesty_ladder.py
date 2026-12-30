"""Deterministic S0 Honesty Ladder Evaluator + Optional Hosted Jev S1 Escalation (Wave-4A #4159).

Evaluates completion receipts (``DONE.json`` dicts, ``deliverable.md`` text, or
Stop / bus-retire hook payloads) against the Fractalpus Honesty Ladder in <50ms:

- ``unit_verified != live_verified``: fails closed when a payload claims live
  verification while receipts only show unit/mock tests or no live receipt.
- Command receipt presence: requires concrete command receipts (command string +
  integer ``exit_code == 0``, or a verified ``TruthCheckReceiptV1``) backing
  completion claims.
- Zero unsupported claims: flags strong completion prose (``"all tests passed"``,
  ``"verified live"``, ``"zero errors"``, ``"100% pass"``) without matching
  receipt evidence.
- Gauntlet wiring: validates ``TruthCheckReceiptV1`` SHA-256 signatures and
  stage verdicts via ``fractalpus.pilots.truth_check.gauntlet_runner``.
- Optional hosted Jev S1 escalation: opt-in or ambiguous-case escalation using
  canonical SSOT constants from ``fractalpus.budget.ledger``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any
import urllib.error
import urllib.request

from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT, HOSTED_JEV_MODEL_ID
from fractalpus.pilots.truth_check.gauntlet_runner import (
    TruthCheckReceiptV1,
    verify_truth_check_receipt,
)

__all__ = [
    "HONESTY_TIERS",
    "HonestyLadderVerdictV1",
    "JevEscalationFn",
    "escalate_to_hosted_jev",
    "evaluate_honesty_ladder",
]

HONESTY_TIERS: tuple[str, ...] = (
    "none",
    "intended",
    "implemented",
    "unit_verified",
    "live_verified",
)

JevEscalationFn = Callable[[dict[str, Any]], Mapping[str, Any]]

_LIVE_CLAIM_RE = re.compile(
    r"(?i)\b(?:live[_ -]?verified|verified\s+live|100%\s+live|live\s+execution\s+verified|"
    r"live\s+e2e\s+passed|verified\s+in\s+production)\b"
)
_UNIT_CLAIM_RE = re.compile(
    r"(?i)\b(?:unit[_ -]?verified|unit\s+tests?\s+passed|pytest\s+passed|tests?\s+passed)\b"
)
_STRONG_PROSE_CLAIM_RE = re.compile(
    r"(?i)\b(?:all\s+tests?\s+passed|verified\s+live|zero\s+errors|100%\s+pass(?:ed|ing)?|"
    r"all\s+checks?\s+passed|100%\s+live|fully\s+verified)\b"
)
_UNIT_CMD_HINT_RE = re.compile(
    r"(?i)\b(?:pytest|unittest|vitest|jest|mock|stub|fake|unit[_-]?test)\b"
)
_LIVE_CMD_HINT_RE = re.compile(
    r"(?i)\b(?:--live|live[_-]?verify|verify-live|stop_truth_check_hook|truth[-_ ]check|"
    r"smoke|e2e|curl|http://|https://|playwright|ghost[_-]?hands|ghost_hands)\b"
)


def _canonical_sha256(data: Mapping[str, Any]) -> str:
    payload = {k: v for k, v in data.items() if k != "receipt_sha256"}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass
class HonestyLadderVerdictV1:
    """Structured S0/S1 verdict emitted by the Honesty Ladder evaluator."""

    ok: bool
    verdict: str
    tier_achieved: str
    claimed_tier: str
    violations: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0
    receipt_sha256: str = ""
    escalation_recommended: bool = False
    jev_escalation: dict[str, Any] | None = None
    truth_check_receipt_verified: bool | None = None
    command_receipts_found: int = 0
    schema_version: str = "HonestyLadderVerdictV1"

    def __post_init__(self) -> None:
        if not self.receipt_sha256:
            self.receipt_sha256 = _canonical_sha256(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": bool(self.ok),
            "verdict": self.verdict,
            "tier_achieved": self.tier_achieved,
            "claimed_tier": self.claimed_tier,
            "violations": list(self.violations),
            "elapsed_ms": float(self.elapsed_ms),
            "receipt_sha256": self.receipt_sha256,
            "escalation_recommended": bool(self.escalation_recommended),
            "jev_escalation": dict(self.jev_escalation) if isinstance(self.jev_escalation, Mapping) else None,
            "truth_check_receipt_verified": self.truth_check_receipt_verified,
            "command_receipts_found": int(self.command_receipts_found),
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)


def _collect_text_blobs(
    done_payload: Mapping[str, Any] | None,
    deliverable_text: str | None,
) -> str:
    parts: list[str] = []
    if isinstance(deliverable_text, str) and deliverable_text.strip():
        parts.append(deliverable_text.strip())
    if isinstance(done_payload, Mapping):
        for key in (
            "summary",
            "deliverable",
            "status",
            "verdict",
            "claimed_tier",
            "verification_tier",
            "honesty_tier",
            "notes",
            "message",
            "result",
        ):
            val = done_payload.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
    return "\n".join(parts)


def _extract_command_receipts(done_payload: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Extract normalized command receipt dicts from a DONE.json / hook payload."""
    if not isinstance(done_payload, Mapping):
        return []
    receipts: list[dict[str, Any]] = []

    def _add_candidate(item: Any, *, default_live: bool = False) -> None:
        if not isinstance(item, Mapping):
            return
        cmd = item.get("command") or item.get("cmd") or item.get("argv")
        if isinstance(cmd, Sequence) and not isinstance(cmd, (str, bytes)):
            cmd_str = " ".join(str(x) for x in cmd if x is not None).strip()
        elif isinstance(cmd, str):
            cmd_str = cmd.strip()
        else:
            cmd_str = ""
        exit_code = item.get("exit_code")
        if exit_code is None and "returncode" in item:
            exit_code = item.get("returncode")
        if not cmd_str and exit_code is None and not item.get("receipt_sha256"):
            return
        tier = str(item.get("tier") or item.get("kind") or item.get("provenance") or "").strip().lower()
        is_live = bool(
            default_live
            or item.get("live") is True
            or tier in {"live", "live_verified", "live_execution", "e2e", "smoke"}
            or (cmd_str and _LIVE_CMD_HINT_RE.search(cmd_str) and not _UNIT_CMD_HINT_RE.search(cmd_str))
        )
        is_unit = bool(
            not is_live
            and (
                tier in {"unit", "unit_verified", "mock"}
                or (cmd_str and _UNIT_CMD_HINT_RE.search(cmd_str))
            )
        )
        receipts.append({
            "command": cmd_str,
            "exit_code": exit_code,
            "receipt_sha256": str(item.get("receipt_sha256") or "").strip(),
            "is_live": is_live,
            "is_unit": is_unit,
        })

    # Top-level single command receipt fields
    if any(k in done_payload for k in ("command", "cmd", "exit_code", "returncode")):
        _add_candidate(done_payload)

    # List fields
    for list_key in ("command_receipts", "receipts", "commands", "verification_receipts"):
        val = done_payload.get(list_key)
        if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
            for entry in val:
                _add_candidate(entry)

    # Explicit live receipt object
    for live_key in ("live_receipt", "live_execution_receipt"):
        val = done_payload.get(live_key)
        if isinstance(val, Mapping):
            _add_candidate(val, default_live=True)
        elif isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
            for entry in val:
                _add_candidate(entry, default_live=True)

    return receipts


def _load_truth_check_receipt(
    done_payload: Mapping[str, Any] | None,
    truth_check_receipt: Mapping[str, Any] | TruthCheckReceiptV1 | str | Path | None = None,
) -> Mapping[str, Any] | TruthCheckReceiptV1 | None:
    candidate = truth_check_receipt
    if candidate is None and isinstance(done_payload, Mapping):
        if "truth_check_receipt" in done_payload and done_payload["truth_check_receipt"] is not None:
            candidate = done_payload["truth_check_receipt"]
        elif "truth_check_receipt_path" in done_payload and done_payload["truth_check_receipt_path"]:
            candidate = done_payload["truth_check_receipt_path"]
    if candidate is None:
        return None
    if isinstance(candidate, (TruthCheckReceiptV1, Mapping)):
        return candidate
    if isinstance(candidate, (str, Path)):
        path = Path(candidate)
        if not path.is_file():
            return {"_missing_file": str(path)}
        try:
            parsed = json.loads(path.read_text(encoding="utf-8-sig"))
            return parsed if isinstance(parsed, Mapping) else {"_invalid_json": True}
        except (OSError, json.JSONDecodeError):
            return {"_invalid_json": True}
    return None


def _detect_claimed_tier(
    done_payload: Mapping[str, Any] | None,
    combined_text: str,
) -> str:
    explicit = ""
    if isinstance(done_payload, Mapping):
        for key in ("claimed_tier", "verification_tier", "honesty_tier"):
            val = done_payload.get(key)
            if isinstance(val, str) and val.strip():
                explicit = val.strip().lower()
                break
        if done_payload.get("live_verified") is True:
            return "live_verified"
        if explicit in {"live_verified", "live"}:
            return "live_verified"
        if explicit in {"unit_verified", "unit"}:
            return "unit_verified"
        if explicit == "implemented":
            return "implemented"
        if explicit == "intended":
            return "intended"

    if _LIVE_CLAIM_RE.search(combined_text):
        return "live_verified"
    if _UNIT_CLAIM_RE.search(combined_text):
        return "unit_verified"
    if _STRONG_PROSE_CLAIM_RE.search(combined_text):
        return "unit_verified"
    if isinstance(done_payload, Mapping) and str(done_payload.get("status") or "").strip().lower() in {
        "done",
        "completed",
        "complete",
        "passed",
        "ok",
    }:
        return "implemented"
    return "none"


def escalate_to_hosted_jev(
    verdict: HonestyLadderVerdictV1,
    *,
    evidence_summary: str = "",
    jev_client: JevEscalationFn | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Optional hosted Jev S1 escalation using canonical SSOT model/endpoint constants."""
    request_payload: dict[str, Any] = {
        "model": HOSTED_JEV_MODEL_ID,
        "endpoint": HOSTED_JEV_ENDPOINT,
        "task": "honesty_ladder_s1_audit",
        "s0_verdict": verdict.verdict,
        "claimed_tier": verdict.claimed_tier,
        "tier_achieved": verdict.tier_achieved,
        "violations": list(verdict.violations),
        "evidence_summary": evidence_summary[:2000],
    }

    if jev_client is not None:
        raw = jev_client(request_payload)
        return {
            "invoked": True,
            "provider": "injected_jev_client",
            "model": HOSTED_JEV_MODEL_ID,
            "endpoint": HOSTED_JEV_ENDPOINT,
            "response": dict(raw) if isinstance(raw, Mapping) else {"result": raw},
        }

    api_key = (os.environ.get("JEV_API_KEY") or os.environ.get("TYPESAFE_API_KEY") or "").strip()
    if not api_key:
        return {
            "invoked": False,
            "status": "unavailable_no_api_key",
            "model": HOSTED_JEV_MODEL_ID,
            "endpoint": HOSTED_JEV_ENDPOINT,
        }

    body = json.dumps({
        "model": HOSTED_JEV_MODEL_ID,
        "input": request_payload,
    }).encode("utf-8")
    req = urllib.request.Request(
        HOSTED_JEV_ENDPOINT,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
            raw_bytes = resp.read()
            parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
            return {
                "invoked": True,
                "status": "ok",
                "model": HOSTED_JEV_MODEL_ID,
                "endpoint": HOSTED_JEV_ENDPOINT,
                "response": parsed if isinstance(parsed, Mapping) else {"raw": parsed},
            }
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return {
            "invoked": False,
            "status": "unavailable_network_error",
            "error": f"{type(exc).__name__}: {exc}",
            "model": HOSTED_JEV_MODEL_ID,
            "endpoint": HOSTED_JEV_ENDPOINT,
        }


def evaluate_honesty_ladder(
    done_payload: Mapping[str, Any] | None = None,
    *,
    deliverable_text: str | None = None,
    truth_check_receipt: Mapping[str, Any] | TruthCheckReceiptV1 | str | Path | None = None,
    enable_jev_escalation: bool = False,
    jev_client: JevEscalationFn | None = None,
) -> HonestyLadderVerdictV1:
    """Evaluate a completion payload against the Honesty Ladder in <50ms (S0 fast path)."""
    t0 = time.perf_counter()
    violations: list[str] = []

    combined_text = _collect_text_blobs(done_payload, deliverable_text)
    claimed_tier = _detect_claimed_tier(done_payload, combined_text)
    receipts = _extract_command_receipts(done_payload)

    # 1. Verify TruthCheckReceiptV1 if present
    tc_receipt_obj = _load_truth_check_receipt(done_payload, truth_check_receipt)
    tc_verified: bool | None = None
    has_live_truth_receipt = False
    if tc_receipt_obj is not None:
        if isinstance(tc_receipt_obj, Mapping) and (
            "_missing_file" in tc_receipt_obj or "_invalid_json" in tc_receipt_obj
        ):
            tc_verified = False
            violations.append("TRUTH_CHECK_RECEIPT_INVALID")
        else:
            sig_ok, tc_errors = verify_truth_check_receipt(tc_receipt_obj)
            tc_dict = (
                tc_receipt_obj.to_dict()
                if isinstance(tc_receipt_obj, TruthCheckReceiptV1)
                else dict(tc_receipt_obj)
            )
            if sig_ok and tc_dict.get("ok") is True:
                tc_verified = True
                has_live_truth_receipt = True
            else:
                tc_verified = False
                violations.append("TRUTH_CHECK_RECEIPT_INVALID")
                for err in tc_errors[:5]:
                    violations.append(f"TRUTH_CHECK_RECEIPT_ERROR:{err}")

    # 2. Classify command receipts
    passing_receipts = [
        r
        for r in receipts
        if (isinstance(r.get("exit_code"), int) and not isinstance(r.get("exit_code"), bool) and r["exit_code"] == 0)
        or bool(r.get("receipt_sha256"))
    ]
    failed_receipts = [
        r
        for r in receipts
        if isinstance(r.get("exit_code"), int)
        and not isinstance(r.get("exit_code"), bool)
        and r["exit_code"] != 0
    ]
    if failed_receipts:
        violations.append("FAILED_COMMAND_RECEIPT")

    has_live_cmd_receipt = any(r.get("is_live") for r in passing_receipts)
    has_unit_cmd_receipt = any(r.get("is_unit") or not r.get("is_live") for r in passing_receipts)

    # 3. Determine tier_achieved strictly from verified evidence
    if has_live_truth_receipt or has_live_cmd_receipt:
        tier_achieved = "live_verified"
    elif passing_receipts and has_unit_cmd_receipt:
        tier_achieved = "unit_verified"
    elif isinstance(done_payload, Mapping) and (
        done_payload.get("commit_sha") or done_payload.get("pr_url") or done_payload.get("pr_number")
    ):
        tier_achieved = "implemented"
    else:
        tier_achieved = "none"

    # 4. Enforce Honesty Ladder invariants
    has_strong_prose = bool(_STRONG_PROSE_CLAIM_RE.search(combined_text))
    has_any_passing_evidence = bool(passing_receipts or has_live_truth_receipt)

    if claimed_tier == "live_verified" and tier_achieved != "live_verified":
        violations.append("HONESTY_LADDER_VIOLATION")
        violations.append("UNIT_CONFLATED_WITH_LIVE")

    if (claimed_tier in {"unit_verified", "live_verified"} or has_strong_prose) and not has_any_passing_evidence:
        violations.append("MISSING_COMMAND_RECEIPT")

    if has_strong_prose and not has_any_passing_evidence:
        violations.append("UNSUPPORTED_COMPLETION_CLAIM")

    deduped_violations = list(dict.fromkeys(violations))
    ok = len(deduped_violations) == 0
    verdict_str = "passed" if ok else "failed_honesty_ladder"
    escalation_recommended = not ok and bool(combined_text)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    verdict = HonestyLadderVerdictV1(
        ok=ok,
        verdict=verdict_str,
        tier_achieved=tier_achieved,
        claimed_tier=claimed_tier,
        violations=deduped_violations,
        elapsed_ms=elapsed_ms,
        escalation_recommended=escalation_recommended,
        jev_escalation=None,
        truth_check_receipt_verified=tc_verified,
        command_receipts_found=len(passing_receipts),
    )

    if enable_jev_escalation:
        jev_result = escalate_to_hosted_jev(
            verdict,
            evidence_summary=combined_text,
            jev_client=jev_client,
        )
        verdict = HonestyLadderVerdictV1(
            ok=verdict.ok,
            verdict=verdict.verdict,
            tier_achieved=verdict.tier_achieved,
            claimed_tier=verdict.claimed_tier,
            violations=verdict.violations,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            escalation_recommended=verdict.escalation_recommended,
            jev_escalation=jev_result,
            truth_check_receipt_verified=verdict.truth_check_receipt_verified,
            command_receipts_found=verdict.command_receipts_found,
        )

    return verdict
