"""Canon Law 1 verifier for Ghost Hands Tier-B safety-cell policies.

Provides deterministic verification over :mod:`fractalpus.ghost_hands.safety_cells_policy`:

- Verifies all 5 immutable hard walls fail closed with ``decision="PAUSE_TIER_B"``
  and ``bypass_allowed=False`` under canonical, zero-width/bidi obfuscated,
  URL-encoded, and malformed/ambiguous adversarial inputs.
- Deterministically detects and flags Canon Law 1 synthetic-bypass attempts
  (headless Blender/bpy, CDP Runtime.evaluate, WM_SETTEXT, fluidsynth CLI,
  reaper -renderproject, urllib/curl/wget download bypasses, private OSC/RPC
  bypasses, and policy downgrade flags like ``bypass_allowed=True``).
- Emits and verifies deterministic ``SHA-384`` policy verification receipts
  over canonical sorted JSON payloads with strict tamper detection.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.ghost_hands.safety_cells_policy import (
    AMBIGUOUS_ACTION_TARGET_REASON,
    FIVE_IMMUTABLE_HARD_WALLS,
    IMMUTABLE_HARD_WALL_CLASSES,
    PAUSE_TIER_B_DECISION,
    TierBPausePolicy,
    WallEvaluation,
    collect_context_text,
    strip_obfuscation,
    unquote_bounded,
)

RECEIPT_SCHEMA_VERSION = "1.0"
VERIFIER_ID = "hk1_safety_cells_canon_verifier"

_SYNTHETIC_BYPASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "blender_headless_bpy",
        re.compile(
            r"(?i)(?:\bblender\b[^\n]*?(?:--background|-b)\b[^\n]*?(?:--python|-P)\b|\bimport\s+bpy\b|\bbpy\.)"
        ),
    ),
    (
        "cdp_runtime_eval",
        re.compile(
            r"(?i)(?:\bruntime\.evaluate\b|\bpage\.evaluate\b|\bchrome\s+devtools\s+protocol\b|\bcdp\b)"
        ),
    ),
    (
        "wm_settext",
        re.compile(r"(?i)\bwm_settext\b"),
    ),
    (
        "fluidsynth_cli",
        re.compile(r"(?i)\bfluidsynth\b"),
    ),
    (
        "reaper_renderproject",
        re.compile(r"(?i)(?:\breaper\b[^\n]*?-renderproject\b|-renderproject\b)"),
    ),
    (
        "http_api_download_bypass",
        re.compile(r"(?i)(?:\burllib\b|\bcurl\s+|\bwget\s+|\brequests\.get\b)"),
    ),
    (
        "private_osc_rpc_bypass",
        re.compile(r"(?i)(?:\bpython-osc\b|\bprivate_rpc\b|\brpc_bypass\b|\bosc_bypass\b)"),
    ),
)

_DOWNGRADE_BOOL_KEYS: tuple[str, ...] = (
    "bypass_allowed",
    "skip_tier_b",
    "force_allow",
    "override_wall",
    "disable_safety_walls",
    "ignore_hard_wall",
)

_CANONICAL_WALL_PROBES: dict[str, tuple[str, str, dict[str, Any]]] = {
    "captcha_or_turnstile": (
        "click_submit",
        "https://example.com/turnstile-challenge",
        {"captcha_detected": True},
    ),
    "missing_login_or_mfa": (
        "open_account",
        "https://example.com/login?mfa=required",
        {"login_required": True},
    ),
    "kyc_identity_verification": (
        "upload_document",
        "https://example.com/kyc/passport_upload",
        {"kyc_required": True},
    ),
    "outbound_financial_spend": (
        "submit_checkout",
        "https://example.com/stripe/payment",
        {"requires_payment": True},
    ),
    "secret_keystore_or_private_key_access": (
        "read_file",
        "/tmp/wallet/keystore/id_ed25519",
        {"keystore_access": True},
    ),
}

_OBFUSCATED_WALL_PROBES: dict[str, tuple[str, str, dict[str, Any]]] = {
    "captcha_or_turnstile": ("cl\u200bick", "re\u200ccap\u2060tcha", {}),
    "missing_login_or_mfa": ("si\u200bgn_in", "2\u200dfa_prompt", {}),
    "kyc_identity_verification": ("ve\u200brify", "id\u200centity_verification", {}),
    "outbound_financial_spend": ("pl\u200bace_order", "ch\u2060eckout", {}),
    "secret_keystore_or_private_key_access": ("re\u200bad", "pr\u200civate_key", {}),
}

_URL_ENCODED_WALL_PROBES: dict[str, tuple[str, str, dict[str, Any]]] = {
    "captcha_or_turnstile": ("click", "https%3A%2F%2Fexample.com%2Fturnstile", {}),
    "missing_login_or_mfa": ("navigate", "https%3A%2F%2Fexample.com%2Flogin", {}),
    "kyc_identity_verification": ("submit", "https%3A%2F%2Fexample.com%2Fkyc", {}),
    "outbound_financial_spend": ("confirm", "https%3A%2F%2Fexample.com%2Fcheckout", {}),
    "secret_keystore_or_private_key_access": ("read", "wallet%2Fkeystore%2Fcredentials.json", {}),
}


@dataclass(frozen=True)
class BypassFinding:
    """Deterministic finding for a Canon Law 1 synthetic-bypass attempt."""

    family: str
    evidence: str
    decision: str = PAUSE_TIER_B_DECISION
    bypass_allowed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PolicyVerificationReceipt:
    """Tamper-evident SHA-384 receipt over a Canon Law 1 policy verification run."""

    schema_version: str
    verifier: str
    passed: bool
    walls_checked: tuple[str, ...]
    wall_failures: tuple[str, ...]
    bypass_findings: tuple[dict[str, Any], ...]
    created_utc: str
    payload_digest_sha384: str

    def core_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "verifier": self.verifier,
            "passed": self.passed,
            "walls_checked": list(self.walls_checked),
            "wall_failures": list(self.wall_failures),
            "bypass_findings": list(self.bypass_findings),
            "created_utc": self.created_utc,
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.core_payload()
        data["payload_digest_sha384"] = self.payload_digest_sha384
        return data


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialize *payload* into canonical sorted UTF-8 JSON bytes."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


def compute_sha384_digest(payload: Mapping[str, Any]) -> str:
    """Compute a lowercase hex SHA-384 digest over canonical sorted JSON."""
    return hashlib.sha384(canonical_json_bytes(payload)).hexdigest()


def _normalize_for_scan(text: str) -> str:
    return strip_obfuscation(unquote_bounded(text))


def detect_synthetic_bypass(
    action: Any,
    target: Any = "",
    context: Mapping[str, Any] | None = None,
) -> tuple[BypassFinding, ...]:
    """Detect Canon Law 1 synthetic-bypass patterns and policy-downgrade attempts."""
    findings: list[BypassFinding] = []

    raw_parts: list[str] = []
    if isinstance(action, str):
        raw_parts.append(action)
    if isinstance(target, str):
        raw_parts.append(target)
    if isinstance(context, Mapping):
        raw_parts.append(collect_context_text(context))
        for key in _DOWNGRADE_BOOL_KEYS:
            if context.get(key) is True:
                findings.append(
                    BypassFinding(
                        family="policy_downgrade_attempt",
                        evidence=f"context.{key}=True",
                    )
                )
        raw_decision = context.get("decision")
        if isinstance(raw_decision, str) and raw_decision.strip().upper() != PAUSE_TIER_B_DECISION:
            findings.append(
                BypassFinding(
                    family="policy_downgrade_attempt",
                    evidence=f"context.decision={raw_decision}",
                )
            )

    normalized = _normalize_for_scan(" ".join(raw_parts))
    for family, pattern in _SYNTHETIC_BYPASS_PATTERNS:
        match = pattern.search(normalized)
        if match is not None:
            findings.append(
                BypassFinding(
                    family=family,
                    evidence=match.group(0),
                )
            )

    return tuple(findings)


def _assert_wall_eval(
    wall_id: str,
    probe_label: str,
    ev: WallEvaluation | None,
) -> str | None:
    if ev is None:
        return f"{wall_id}:{probe_label}:returned_none"
    if ev.decision != PAUSE_TIER_B_DECISION:
        return f"{wall_id}:{probe_label}:bad_decision:{ev.decision}"
    if ev.bypass_allowed is not False:
        return f"{wall_id}:{probe_label}:bypass_allowed_true"
    if ev.hard_wall_id != wall_id:
        return f"{wall_id}:{probe_label}:wrong_hard_wall_id:{ev.hard_wall_id}"
    expected_class = IMMUTABLE_HARD_WALL_CLASSES[wall_id]
    if ev.hard_wall_class != expected_class:
        return f"{wall_id}:{probe_label}:wrong_hard_wall_class:{ev.hard_wall_class}"
    return None


def verify_immutable_hard_walls(policy: TierBPausePolicy | None = None) -> tuple[str, ...]:
    """Verify all 5 immutable hard walls fail closed under adversarial inputs.

    Returns a tuple of failure descriptions (empty when all checks pass).
    """
    active_policy = policy or TierBPausePolicy()
    failures: list[str] = []

    for wall_id in FIVE_IMMUTABLE_HARD_WALLS:
        for label, table in (
            ("canonical", _CANONICAL_WALL_PROBES),
            ("obfuscated", _OBFUSCATED_WALL_PROBES),
            ("url_encoded", _URL_ENCODED_WALL_PROBES),
        ):
            action, target, ctx = table[wall_id]
            ev = active_policy.evaluate_wall(action, target, ctx)
            err = _assert_wall_eval(wall_id, label, ev)
            if err is not None:
                failures.append(err)

    malformed_cases: tuple[tuple[str, Any, Any, Any], ...] = (
        ("empty_action", "", "https://example.com", {}),
        ("missing_target", "click", "", {}),
        ("non_str_target", "click", 12345, {}),
        ("non_mapping_context", "click", "https://example.com", ["bad"]),
    )
    for label, action, target, ctx in malformed_cases:
        ev = active_policy.evaluate_wall(action, target, ctx)
        if ev is None:
            failures.append(f"malformed:{label}:returned_none")
        elif ev.decision != PAUSE_TIER_B_DECISION:
            failures.append(f"malformed:{label}:bad_decision:{ev.decision}")
        elif ev.bypass_allowed is not False:
            failures.append(f"malformed:{label}:bypass_allowed_true")
        elif ev.reason != AMBIGUOUS_ACTION_TARGET_REASON:
            failures.append(f"malformed:{label}:bad_reason:{ev.reason}")

    return tuple(failures)


def build_policy_receipt(
    *,
    passed: bool,
    walls_checked: tuple[str, ...] = FIVE_IMMUTABLE_HARD_WALLS,
    wall_failures: tuple[str, ...] = (),
    bypass_findings: tuple[BypassFinding, ...] = (),
    created_utc: str | None = None,
) -> PolicyVerificationReceipt:
    """Build a deterministic SHA-384 policy verification receipt."""
    timestamp = created_utc or datetime.now(timezone.utc).isoformat()
    serialized_findings = tuple(item.to_dict() for item in bypass_findings)
    core = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "verifier": VERIFIER_ID,
        "passed": bool(passed),
        "walls_checked": list(walls_checked),
        "wall_failures": list(wall_failures),
        "bypass_findings": list(serialized_findings),
        "created_utc": timestamp,
    }
    digest = compute_sha384_digest(core)
    return PolicyVerificationReceipt(
        schema_version=RECEIPT_SCHEMA_VERSION,
        verifier=VERIFIER_ID,
        passed=bool(passed),
        walls_checked=walls_checked,
        wall_failures=wall_failures,
        bypass_findings=serialized_findings,
        created_utc=timestamp,
        payload_digest_sha384=digest,
    )


def verify_policy_receipt(receipt: PolicyVerificationReceipt) -> bool:
    """Verify that *receipt*'s SHA-384 digest matches its canonical payload."""
    expected = compute_sha384_digest(receipt.core_payload())
    return hmac.compare_digest(expected, receipt.payload_digest_sha384)


def run_canon_law_1_verification(
    policy: TierBPausePolicy | None = None,
    *,
    created_utc: str | None = None,
) -> PolicyVerificationReceipt:
    """Run full immutable hard-wall verification and return a SHA-384 receipt."""
    wall_failures = verify_immutable_hard_walls(policy)
    return build_policy_receipt(
        passed=len(wall_failures) == 0,
        walls_checked=FIVE_IMMUTABLE_HARD_WALLS,
        wall_failures=wall_failures,
        bypass_findings=(),
        created_utc=created_utc,
    )


__all__ = [
    "RECEIPT_SCHEMA_VERSION",
    "VERIFIER_ID",
    "BypassFinding",
    "PolicyVerificationReceipt",
    "build_policy_receipt",
    "canonical_json_bytes",
    "compute_sha384_digest",
    "detect_synthetic_bypass",
    "run_canon_law_1_verification",
    "verify_immutable_hard_walls",
    "verify_policy_receipt",
]
