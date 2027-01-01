"""Canon Law 1 live perception roundtrip proof module (YW-1 / #7691).

Verifies end-to-end:
1. Live PNG capture integrity via ``validate_captured_frame``,
   ``decode_png``, pre-transport ``#000000`` redaction via
   ``redact_sensitive_regions``, and real pixel-delta computation via
   ``compute_pixel_delta``.
2. Read-only UIA/AX bounds extraction via ``extract_readonly_ax_elements``
   with fail-closed ``CanonLawViolationError`` rejection of any write/mutate
   action or flag.
3. Explicit hosted ``jev-1.16.0`` provenance receipt verification
   (``execution_kind="hosted_api"``, endpoint/model matching
   ``HOSTED_JEV_ENDPOINT`` / ``HOSTED_JEV_MODEL_ID``, SHA-256 integrity hash,
   and rejection of fake local-only or zero-cost claims).
"""

from __future__ import annotations

import hashlib
import json
import string
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT, HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.perception import (
    AxElement,
    FrameValidationResult,
    JevGroundingReceipt,
    PixelDeltaResult,
    SomAnnotationResult,
    build_som_index,
    compute_pixel_delta,
    decode_png,
    extract_readonly_ax_elements,
    ground_with_hosted_jev,
    redact_sensitive_regions,
    validate_captured_frame,
)
from fractalpus.ghost_hands.pixel_uia_crosscheck_arbiter import (
    PixelUiaCrosscheckReport,
    crosscheck_pixel_uia,
)
from fractalpus.ghost_hands.seat_runtime import CapturedFrame

_HEX_DIGITS: frozenset[str] = frozenset(string.hexdigits)
_FAKE_LOCAL_KEYS: tuple[str, ...] = ("local_only", "is_local", "offline_mock")
_FAKE_ZERO_COST_KEYS: tuple[str, ...] = ("zero_cost", "free_tier_spoof")

__all__ = [
    "PerceptionRoundtripProofReport",
    "ProvenanceVerificationResult",
    "RedactionVerificationResult",
    "run_perception_roundtrip_proof",
    "verify_jev_provenance",
    "verify_redaction_applied",
]


def _is_sha256_hex(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in _HEX_DIGITS for ch in value)
    )


def _clamp_region(
    region: tuple[int, int, int, int] | dict[str, int],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    if isinstance(region, dict):
        x1 = int(region.get("x1", region.get("left", region.get("x", 0))))
        y1 = int(region.get("y1", region.get("top", region.get("y", 0))))
        if "x2" in region or "right" in region:
            x2 = int(region.get("x2", region.get("right", x1)))
        else:
            x2 = x1 + int(region.get("width", region.get("w", 0)))
        if "y2" in region or "bottom" in region:
            y2 = int(region.get("y2", region.get("bottom", y1)))
        else:
            y2 = y1 + int(region.get("height", region.get("h", 0)))
    else:
        x1, y1, x2, y2 = (int(region[0]), int(region[1]), int(region[2]), int(region[3]))
    if x1 > x2:
        x1, x2 = x2, x1
    if y1 > y2:
        y1, y2 = y2, y1
    return (
        max(0, min(width, x1)),
        max(0, min(height, y1)),
        max(0, min(width, x2)),
        max(0, min(height, y2)),
    )


@dataclass(frozen=True)
class RedactionVerificationResult:
    """Result of verifying that sensitive regions are solid ``#000000``."""

    ok: bool
    reasons: tuple[str, ...]
    redacted_regions_count: int
    redacted_frame_sha256: str
    verified_black_pixels: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "ok": self.ok,
            "reasons": list(self.reasons),
            "redacted_regions_count": self.redacted_regions_count,
            "redacted_frame_sha256": self.redacted_frame_sha256,
            "verified_black_pixels": self.verified_black_pixels,
        }


@dataclass(frozen=True)
class ProvenanceVerificationResult:
    """Result of verifying hosted ``jev-1.16.0`` provenance on a receipt."""

    ok: bool
    reasons: tuple[str, ...]
    model: str
    execution_kind: str
    endpoint: str
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "ok": self.ok,
            "reasons": list(self.reasons),
            "model": self.model,
            "execution_kind": self.execution_kind,
            "endpoint": self.endpoint,
            "receipt_sha256": self.receipt_sha256,
        }


@dataclass(frozen=True)
class PerceptionRoundtripProofReport:
    """Complete Canon Law 1 perception roundtrip proof report."""

    ok: bool
    reasons: tuple[str, ...]
    frame_validation: FrameValidationResult
    redaction_verification: RedactionVerificationResult
    pixel_delta: PixelDeltaResult | None
    ax_elements_count: int
    ax_readonly_enforced: bool
    som_marks_count: int
    jev_provenance: ProvenanceVerificationResult
    jev_receipt: JevGroundingReceipt | None
    proof_sha256: str
    pixel_uia_crosscheck: PixelUiaCrosscheckReport | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "ok": self.ok,
            "reasons": list(self.reasons),
            "frame_validation": self.frame_validation.to_dict(),
            "redaction_verification": self.redaction_verification.to_dict(),
            "pixel_delta": (
                {
                    "changed_ratio": self.pixel_delta.changed_ratio,
                    "changed_pixels": self.pixel_delta.changed_pixels,
                    "total_pixels": self.pixel_delta.total_pixels,
                    "changed_bbox": (
                        list(self.pixel_delta.changed_bbox)
                        if self.pixel_delta.changed_bbox is not None
                        else None
                    ),
                    "before_sha256": self.pixel_delta.before_sha256,
                    "after_sha256": self.pixel_delta.after_sha256,
                }
                if self.pixel_delta is not None
                else None
            ),
            "ax_elements_count": self.ax_elements_count,
            "ax_readonly_enforced": self.ax_readonly_enforced,
            "som_marks_count": self.som_marks_count,
            "jev_provenance": self.jev_provenance.to_dict(),
            "pixel_uia_crosscheck": (
                self.pixel_uia_crosscheck.to_dict()
                if self.pixel_uia_crosscheck is not None
                else None
            ),
            "proof_sha256": self.proof_sha256,
        }


def verify_redaction_applied(
    redacted_png: bytes,
    regions: Sequence[tuple[int, int, int, int] | dict[str, int]],
) -> RedactionVerificationResult:
    """Verify every pixel inside ``regions`` is solid ``#000000``."""
    redacted_sha = hashlib.sha256(bytes(redacted_png)).hexdigest()
    width, height, channels, pixels = decode_png(redacted_png)
    if not regions:
        return RedactionVerificationResult(
            ok=True,
            reasons=(),
            redacted_regions_count=0,
            redacted_frame_sha256=redacted_sha,
            verified_black_pixels=0,
        )

    stride = width * channels
    black_count = 0
    non_black_found = False
    for region in regions:
        x1, y1, x2, y2 = _clamp_region(region, width, height)
        for y in range(y1, y2):
            row_offset = y * stride
            for x in range(x1, x2):
                px = row_offset + x * channels
                if pixels[px] == 0 and pixels[px + 1] == 0 and pixels[px + 2] == 0:
                    black_count += 1
                else:
                    non_black_found = True

    reasons: tuple[str, ...] = ("unredacted_pixel_in_sensitive_region",) if non_black_found else ()
    return RedactionVerificationResult(
        ok=not reasons,
        reasons=reasons,
        redacted_regions_count=len(regions),
        redacted_frame_sha256=redacted_sha,
        verified_black_pixels=black_count,
    )


def verify_jev_provenance(
    receipt: JevGroundingReceipt,
    *,
    endpoint: str = HOSTED_JEV_ENDPOINT,
    expected_model: str = HOSTED_JEV_MODEL_ID,
) -> ProvenanceVerificationResult:
    """Fail-closed provenance verification for a hosted ``jev-1.16.0`` receipt."""
    reasons: list[str] = []
    if receipt.execution_kind != "hosted_api":
        reasons.append(f"invalid_execution_kind:{receipt.execution_kind!r}")
    if receipt.model != expected_model:
        reasons.append(f"model_mismatch:{receipt.model!r}!={expected_model!r}")
    if endpoint != HOSTED_JEV_ENDPOINT:
        reasons.append(f"endpoint_mismatch:{endpoint!r}!={HOSTED_JEV_ENDPOINT!r}")
    if not _is_sha256_hex(receipt.frame_sha256):
        reasons.append("invalid_frame_sha256")
    if not _is_sha256_hex(receipt.redacted_frame_sha256):
        reasons.append("invalid_redacted_frame_sha256")

    raw = receipt.raw_response if isinstance(receipt.raw_response, dict) else {}
    for key in _FAKE_LOCAL_KEYS:
        if raw.get(key) is True:
            reasons.append(f"forbidden_local_only_claim:{key}")
    for key in _FAKE_ZERO_COST_KEYS:
        if raw.get(key) is True:
            reasons.append(f"forbidden_zero_cost_claim:{key}")
    raw_kind = raw.get("execution_kind")
    if raw_kind is not None and raw_kind != "hosted_api":
        reasons.append(f"raw_execution_kind_mismatch:{raw_kind!r}")

    canonical = json.dumps(
        {
            "model": receipt.model,
            "execution_kind": receipt.execution_kind,
            "endpoint": endpoint,
            "frame_sha256": receipt.frame_sha256,
            "redacted_frame_sha256": receipt.redacted_frame_sha256,
            "call_id": receipt.call_id,
            "cost_usd": receipt.cost_usd,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    receipt_sha = hashlib.sha256(canonical).hexdigest()

    return ProvenanceVerificationResult(
        ok=not reasons,
        reasons=tuple(reasons),
        model=receipt.model,
        execution_kind=receipt.execution_kind,
        endpoint=endpoint,
        receipt_sha256=receipt_sha,
    )


def run_perception_roundtrip_proof(
    before_frame: CapturedFrame,
    *,
    after_frame: CapturedFrame | None = None,
    ax_tree: dict[str, Any] | None = None,
    prompt: str = "Verify target element",
    sensitive_regions: Sequence[tuple[int, int, int, int] | dict[str, int]] = (),
    transport: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    api_key: str | None = None,
    endpoint: str = HOSTED_JEV_ENDPOINT,
    now_ns: int | None = None,
    max_age_ns: int | None = None,
    allow_write: bool = False,
    mutate: bool = False,
    expected_region_hashes: Mapping[str, str] | None = None,
    crosscheck_receipt_path: Path | str | None = None,
) -> PerceptionRoundtripProofReport:
    """Execute the Canon Law 1 live perception roundtrip proof.

    Raises ``CanonLawViolationError`` if the accessibility tree contains any
    forbidden write/mutate action or flag.
    """
    reasons: list[str] = []

    frame_validation = validate_captured_frame(
        before_frame,
        now_ns=now_ns,
        max_age_ns=max_age_ns,
        verify_png=True,
    )
    if not frame_validation.ok:
        reasons.extend(f"frame:{r}" for r in frame_validation.reasons)

    # Read-only AX extraction runs fail-closed and propagates CanonLawViolationError.
    ax_elements: list[AxElement] = []
    if ax_tree is not None:
        ax_elements = extract_readonly_ax_elements(
            ax_tree,
            allow_write=allow_write,
            mutate=mutate,
        )
    elif allow_write or mutate:
        extract_readonly_ax_elements({}, allow_write=allow_write, mutate=mutate)

    redacted_png = (
        redact_sensitive_regions(before_frame.png_bytes, sensitive_regions)
        if frame_validation.ok
        else b""
    )
    redaction_verification = (
        verify_redaction_applied(redacted_png, sensitive_regions)
        if frame_validation.ok
        else RedactionVerificationResult(
            ok=False,
            reasons=("frame_invalid",),
            redacted_regions_count=len(sensitive_regions),
            redacted_frame_sha256="",
            verified_black_pixels=0,
        )
    )
    if not redaction_verification.ok:
        reasons.extend(f"redaction:{r}" for r in redaction_verification.reasons)

    pixel_delta: PixelDeltaResult | None = None
    pixel_uia_crosscheck: PixelUiaCrosscheckReport | None = None
    if frame_validation.ok:
        compare_png = after_frame.png_bytes if after_frame is not None else redacted_png
        pixel_delta = compute_pixel_delta(before_frame.png_bytes, compare_png)
        pixel_uia_crosscheck = crosscheck_pixel_uia(
            before_frame.png_bytes,
            ax_elements,
            previous_frame_png=after_frame.png_bytes if after_frame is not None else None,
            expected_region_hashes=expected_region_hashes,
            allow_write=allow_write,
            mutate=mutate,
            receipt_path=crosscheck_receipt_path,
        )
        if not pixel_uia_crosscheck.ok:
            reasons.extend(f"crosscheck:{r}" for r in pixel_uia_crosscheck.reasons)

    som_result: SomAnnotationResult | None = (
        build_som_index(before_frame, ax_elements) if ax_elements else None
    )

    jev_receipt: JevGroundingReceipt | None = None
    jev_provenance: ProvenanceVerificationResult
    if frame_validation.ok:
        jev_receipt = ground_with_hosted_jev(
            before_frame,
            prompt,
            sensitive_regions=sensitive_regions,
            ax_elements=ax_elements,
            transport=transport,
            api_key=api_key,
            endpoint=endpoint,
        )
        jev_provenance = verify_jev_provenance(jev_receipt, endpoint=endpoint)
        if not jev_provenance.ok:
            reasons.extend(f"provenance:{r}" for r in jev_provenance.reasons)
    else:
        jev_provenance = ProvenanceVerificationResult(
            ok=False,
            reasons=("frame_invalid",),
            model=HOSTED_JEV_MODEL_ID,
            execution_kind="hosted_api",
            endpoint=endpoint,
            receipt_sha256="",
        )

    proof_payload = json.dumps(
        {
            "ok": not reasons,
            "frame_sha256": frame_validation.frame_sha256,
            "redacted_frame_sha256": redaction_verification.redacted_frame_sha256,
            "pixel_delta_changed": pixel_delta.changed_pixels if pixel_delta else 0,
            "ax_elements_count": len(ax_elements),
            "som_marks_count": len(som_result.marks) if som_result else 0,
            "receipt_sha256": jev_provenance.receipt_sha256,
            "pixel_uia_crosscheck_sha256": (
                pixel_uia_crosscheck.report_sha256
                if pixel_uia_crosscheck is not None
                else ""
            ),
            "reasons": reasons,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    proof_sha = hashlib.sha256(proof_payload).hexdigest()

    return PerceptionRoundtripProofReport(
        ok=not reasons,
        reasons=tuple(reasons),
        frame_validation=frame_validation,
        redaction_verification=redaction_verification,
        pixel_delta=pixel_delta,
        ax_elements_count=len(ax_elements),
        ax_readonly_enforced=True,
        som_marks_count=len(som_result.marks) if som_result else 0,
        jev_provenance=jev_provenance,
        jev_receipt=jev_receipt,
        proof_sha256=proof_sha,
        pixel_uia_crosscheck=pixel_uia_crosscheck,
    )
