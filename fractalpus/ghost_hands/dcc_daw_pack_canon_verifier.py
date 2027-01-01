"""Canon Law 1 verifier for Ghost Hands DCC/DAW hardware workflow packs (HS-2, #9360).

Provides deterministic, tamper-evident verification over
:class:`fractalpus.ghost_hands.dcc_daw_hardware_pack.StudioWorkflowPack`:

- Strips zero-width/bidi obfuscation and applies bounded URL-unquoting before
  scanning step fields and nested metadata for hard-banned Canon Law 1 shortcuts
  (``bpy``, ``blender --background`` / ``-b ... --python``, ``fluidsynth``,
  ``reaper -renderproject``, CDP JS injection, ``WM_SETTEXT``, and private
  OSC/RPC/CLI bypasses).
- Enforces ``ALLOWED_HARDWARE_ACTIONS`` and ``SUPPORTED_STUDIO_APPS``.
- Computes canonical sorted-JSON ``SHA-384`` manifest and verification-receipt
  digests verified via :func:`hmac.compare_digest`.

Python 3.10+ pure stdlib only (uses ``datetime.timezone.utc``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from fractalpus.ghost_hands.closed_loop_agent import CanonLawViolationError

if TYPE_CHECKING:
    from fractalpus.ghost_hands.dcc_daw_hardware_pack import (
        StudioStep,
        StudioWorkflowPack,
    )

__all__ = [
    "RECEIPT_SCHEMA_VERSION",
    "VERIFIER_ID",
    "BypassFinding",
    "PackCanonVerificationReceipt",
    "canonical_json_bytes",
    "compute_pack_manifest_sha384",
    "compute_sha384_digest",
    "enforce_studio_pack_canon",
    "scan_step_canon_bypasses",
    "verify_pack_canon_receipt",
    "verify_studio_pack_canon",
]

RECEIPT_SCHEMA_VERSION = "1.0"
VERIFIER_ID = "hs2_dcc_daw_pack_canon_verifier"

_MAX_UNQUOTE_PASSES = 3
_MAX_METADATA_DEPTH = 6

_ZERO_WIDTH_CHARS: frozenset[str] = frozenset(
    {
        "\u200b",  # ZERO WIDTH SPACE
        "\u200c",  # ZERO WIDTH NON-JOINER
        "\u200d",  # ZERO WIDTH JOINER
        "\u200e",  # LEFT-TO-RIGHT MARK
        "\u200f",  # RIGHT-TO-LEFT MARK
        "\u202a",  # LRE
        "\u202b",  # RLE
        "\u202c",  # PDF
        "\u202d",  # LRO
        "\u202e",  # RLO
        "\u2060",  # WORD JOINER
        "\u2066",  # LRI
        "\u2067",  # RLI
        "\u2068",  # FSI
        "\u2069",  # PDI
        "\ufeff",  # BOM / ZWNBSP
    }
)

_BYPASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "bpy_bypass",
        re.compile(r"(?i)(?:\bimport\s+bpy\b|\bbpy\.|\bbpy\b)"),
    ),
    (
        "blender_headless_bypass",
        re.compile(
            r"(?i)(?:blender\s+--background|--background\b|(?:^|\s)-b\b[^\n]*?(?:--python|-P)\b)"
        ),
    ),
    (
        "fluidsynth_cli_bypass",
        re.compile(r"(?i)\bfluidsynth\b"),
    ),
    (
        "reaper_renderproject_bypass",
        re.compile(r"(?i)(?:reaper\s+-renderproject|-renderproject\b)"),
    ),
    (
        "cdp_js_injection",
        re.compile(
            r"(?i)(?:\bruntime\.evaluate\b|\bruntime_evaluate\b|\bpage\.evaluate\b|\bcdp_js\b|\bchrome\s+devtools\s+protocol\b)"
        ),
    ),
    (
        "wm_settext_bypass",
        re.compile(r"(?i)\bwm_settext\b"),
    ),
    (
        "private_osc_rpc_bypass",
        re.compile(
            r"(?i)(?:\bosc_bypass\b|\brpc_bypass\b|\bprivate_rpc\b|\bpython-osc\b|\bcli_bypass\b)"
        ),
    ),
)


def _strip_obfuscation(value: str) -> str:
    cleaned = "".join(ch for ch in value if ch not in _ZERO_WIDTH_CHARS)
    cleaned = unicodedata.normalize("NFKC", cleaned)
    return "".join(ch for ch in cleaned if ch not in _ZERO_WIDTH_CHARS)


def _normalize_for_scan(value: str) -> str:
    text = _strip_obfuscation(value)
    for _ in range(_MAX_UNQUOTE_PASSES):
        unquoted = unquote(text)
        if unquoted == text:
            break
        text = _strip_obfuscation(unquoted)
    return text


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize ``payload`` deterministically as UTF-8 canonical sorted JSON bytes."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def compute_sha384_digest(payload: Any) -> str:
    """Compute a deterministic lowercase hex ``SHA-384`` digest over ``payload``."""
    return hashlib.sha384(canonical_json_bytes(payload)).hexdigest()


@dataclass(frozen=True)
class BypassFinding:
    """Deterministic finding for a Canon Law 1 violation on a studio step or pack."""

    step_id: str
    family: str
    evidence: str
    field_name: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PackCanonVerificationReceipt:
    """Tamper-evident SHA-384 receipt over a studio pack Canon Law 1 verification."""

    schema_version: str
    verifier: str
    pack_id: str
    app: str
    passed: bool
    steps_checked: int
    bypass_findings: tuple[dict[str, Any], ...]
    manifest_digest_sha384: str
    created_utc: str
    payload_digest_sha384: str

    def core_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "verifier": self.verifier,
            "pack_id": self.pack_id,
            "app": self.app,
            "passed": bool(self.passed),
            "steps_checked": int(self.steps_checked),
            "bypass_findings": [dict(item) for item in self.bypass_findings],
            "manifest_digest_sha384": self.manifest_digest_sha384,
            "created_utc": self.created_utc,
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.core_payload()
        data["payload_digest_sha384"] = self.payload_digest_sha384
        return data


def _iter_metadata_strings(
    value: Any,
    prefix: str,
    depth: int = 0,
) -> list[tuple[str, str]]:
    if depth > _MAX_METADATA_DEPTH:
        return []
    out: list[tuple[str, str]] = []
    if isinstance(value, str):
        out.append((prefix, value))
    elif isinstance(value, Mapping):
        for key in sorted(value.keys(), key=str):
            key_str = str(key)
            child_prefix = f"{prefix}.{key_str}" if prefix else key_str
            out.append((f"{child_prefix}<key>", key_str))
            out.extend(_iter_metadata_strings(value[key], child_prefix, depth + 1))
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        for idx, item in enumerate(items):
            out.extend(_iter_metadata_strings(item, f"{prefix}[{idx}]", depth + 1))
    return out


def _scan_text_field(step_id: str, field_name: str, raw_value: str) -> list[BypassFinding]:
    normalized = _normalize_for_scan(raw_value)
    findings: list[BypassFinding] = []
    for family, pattern in _BYPASS_PATTERNS:
        match = pattern.search(normalized)
        if match is not None:
            findings.append(
                BypassFinding(
                    step_id=step_id,
                    family=family,
                    evidence=match.group(0),
                    field_name=field_name,
                )
            )
    return findings


def scan_step_canon_bypasses(step: StudioStep) -> tuple[BypassFinding, ...]:
    """Deterministically scan a :class:`StudioStep` for Canon Law 1 violations."""
    from fractalpus.ghost_hands.dcc_daw_hardware_pack import (
        ALLOWED_HARDWARE_ACTIONS,
        SUPPORTED_STUDIO_APPS,
    )

    findings: list[BypassFinding] = []
    step_id = str(step.step_id)

    app_norm = str(step.app).strip().lower()
    if app_norm not in SUPPORTED_STUDIO_APPS:
        findings.append(
            BypassFinding(
                step_id=step_id,
                family="unsupported_studio_app",
                evidence=str(step.app),
                field_name="app",
            )
        )

    if step.action_type not in ALLOWED_HARDWARE_ACTIONS:
        findings.append(
            BypassFinding(
                step_id=step_id,
                family="non_hardware_action",
                evidence=str(step.action_type),
                field_name="action_type",
            )
        )

    direct_fields: tuple[tuple[str, str | None], ...] = (
        ("action_type", step.action_type),
        ("intent", step.intent),
        ("command", step.command),
        ("text", step.text),
        ("expected_window_substring", step.expected_window_substring),
        ("expected_artifact_path", step.expected_artifact_path),
    )
    for field_name, value in direct_fields:
        if value:
            findings.extend(_scan_text_field(step_id, field_name, str(value)))

    if step.metadata:
        for meta_field, meta_val in _iter_metadata_strings(step.metadata, "metadata"):
            if meta_val:
                findings.extend(_scan_text_field(step_id, meta_field, meta_val))

    return tuple(findings)


def compute_pack_manifest_sha384(pack: StudioWorkflowPack) -> str:
    """Compute a deterministic SHA-384 digest over a pack's canonical manifest."""
    manifest = {
        "pack_id": pack.pack_id,
        "app": pack.app,
        "title": pack.title,
        "deliverable_path": pack.deliverable_path,
        "steps": [
            {
                "step_id": step.step_id,
                "app": step.app,
                "action_type": step.action_type,
                "intent": step.intent,
                "text": step.text,
                "command": step.command,
                "expected_window_substring": step.expected_window_substring,
                "expected_artifact_path": step.expected_artifact_path,
                "wall_signals": list(step.wall_signals),
                "require_pixel_delta": bool(step.require_pixel_delta),
                "metadata": step.metadata,
            }
            for step in pack.steps
        ],
    }
    return compute_sha384_digest(manifest)


def verify_studio_pack_canon(
    pack: StudioWorkflowPack,
    *,
    expected_manifest_sha384: str | None = None,
    created_utc: str | None = None,
) -> PackCanonVerificationReceipt:
    """Verify all steps in ``pack`` against Canon Law 1 and emit a SHA-384 receipt."""
    findings: list[BypassFinding] = []
    for step in pack.steps:
        findings.extend(scan_step_canon_bypasses(step))

    manifest_digest = compute_pack_manifest_sha384(pack)
    if expected_manifest_sha384 is not None and not hmac.compare_digest(
        manifest_digest,
        str(expected_manifest_sha384).strip().lower(),
    ):
        findings.append(
            BypassFinding(
                step_id="*",
                family="manifest_digest_mismatch",
                evidence=f"expected={expected_manifest_sha384}",
                field_name="manifest_digest_sha384",
            )
        )

    finding_dicts = tuple(item.to_dict() for item in findings)
    ts = created_utc if created_utc is not None else datetime.now(timezone.utc).isoformat()
    passed = len(finding_dicts) == 0

    core = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "verifier": VERIFIER_ID,
        "pack_id": pack.pack_id,
        "app": pack.app,
        "passed": passed,
        "steps_checked": len(pack.steps),
        "bypass_findings": [dict(item) for item in finding_dicts],
        "manifest_digest_sha384": manifest_digest,
        "created_utc": ts,
    }
    payload_digest = compute_sha384_digest(core)

    return PackCanonVerificationReceipt(
        schema_version=RECEIPT_SCHEMA_VERSION,
        verifier=VERIFIER_ID,
        pack_id=pack.pack_id,
        app=pack.app,
        passed=passed,
        steps_checked=len(pack.steps),
        bypass_findings=finding_dicts,
        manifest_digest_sha384=manifest_digest,
        created_utc=ts,
        payload_digest_sha384=payload_digest,
    )


def verify_pack_canon_receipt(
    receipt: PackCanonVerificationReceipt | Mapping[str, Any],
) -> bool:
    """Verify the tamper-evident SHA-384 digest of a pack verification receipt."""
    try:
        if isinstance(receipt, PackCanonVerificationReceipt):
            core = receipt.core_payload()
            claimed = receipt.payload_digest_sha384
        elif isinstance(receipt, Mapping):
            claimed = receipt.get("payload_digest_sha384")
            if not isinstance(claimed, str) or not claimed:
                return False
            core = {
                "schema_version": receipt["schema_version"],
                "verifier": receipt["verifier"],
                "pack_id": receipt["pack_id"],
                "app": receipt["app"],
                "passed": bool(receipt["passed"]),
                "steps_checked": int(receipt["steps_checked"]),
                "bypass_findings": [dict(item) for item in receipt["bypass_findings"]],
                "manifest_digest_sha384": receipt["manifest_digest_sha384"],
                "created_utc": receipt["created_utc"],
            }
        else:
            return False
        if not isinstance(claimed, str) or len(claimed) != 96:
            return False
        expected = compute_sha384_digest(core)
        return hmac.compare_digest(expected, claimed)
    except (KeyError, TypeError, ValueError):
        return False


def enforce_studio_pack_canon(
    pack: StudioWorkflowPack,
    *,
    expected_manifest_sha384: str | None = None,
) -> PackCanonVerificationReceipt:
    """Verify ``pack`` and raise :class:`CanonLawViolationError` on any violation."""
    receipt = verify_studio_pack_canon(
        pack,
        expected_manifest_sha384=expected_manifest_sha384,
    )
    if not receipt.passed:
        first = receipt.bypass_findings[0]
        family = str(first.get("family", "canon_law_1_violation"))
        step_id = str(first.get("step_id", "*"))
        evidence = str(first.get("evidence", ""))
        raise CanonLawViolationError(
            family,
            (
                f"Canon Law 1 violation in pack {pack.pack_id!r} step {step_id!r}: "
                f"{family} ({evidence!r})"
            ),
        )
    return receipt
