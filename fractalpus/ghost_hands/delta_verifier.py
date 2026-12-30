"""Objective post-action behavioral delta verification for Ghost Hands.

Bans blind fire-and-forget clicking by verifying that an action produced an
observable change through one or more objective channels:

1. **Target-ROI Pixel Diff** (``$0`` local): crops optional ROI, computes
   SHA-256 hashes, dHash Hamming distance, and exact per-pixel RGB channel
   delta ratio using :mod:`fractalpus.ghost_hands.jev_vision_pyramid`.
2. **UIA State / Value / Title Delta** (``$0`` local): diffs structured
   accessibility snapshots (window title, control values, focus, enabled /
   checked states, child count).
3. **On-Disk Artifact Receipt** (``$0`` local): verifies file existence,
   non-zero size, SHA-256 digest, and magic-header / format validity.
4. **Optional Hosted ``jev-1.16.0`` ``score`` Verification** (honest paid API):
   privacy-redacts sensitive regions (``#000000``) *before* dispatching to
   ``HOSTED_JEV_ENDPOINT`` and tags ``execution_kind="hosted_api"`` with
   honest ``cost_usd`` (never fake ``$0`` local claims).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.jev_vision_pyramid import (
    compute_dhash_64,
    crop_png_bytes,
    dhash_hamming_distance,
    load_png_rgb,
    redact_png_regions,
)

__all__ = [
    "DeltaVerificationResult",
    "DeltaVerifier",
    "compute_uia_delta",
]

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_PDF_MAGIC = b"%PDF-"
_ZIP_MAGIC = b"PK\x03\x04"


def _to_png_bytes(image: bytes | bytearray | str | Path) -> bytes:
    if isinstance(image, (bytes, bytearray)):
        return bytes(image)
    return Path(image).read_bytes()


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_safe(value: Any) -> Any:
    """Recursively convert values into JSON-serializable primitives."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return f"<bytes:{len(value)}>"
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(item) for item in value]
    return repr(value)


def _normalize_uia_snapshot(snapshot: Mapping[str, Any] | None) -> dict[str, Any]:
    if not snapshot:
        return {}
    return {str(k): _json_safe(v) for k, v in snapshot.items()}


def compute_uia_delta(
    before_uia: Mapping[str, Any] | None,
    after_uia: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Compute a structured diff between two UIA accessibility snapshots.

    Returns ``{"changed_keys": [...], "before": {...}, "after": {...}}``
    where ``before`` and ``after`` contain only the keys that changed.
    """
    b_map = _normalize_uia_snapshot(before_uia)
    a_map = _normalize_uia_snapshot(after_uia)
    all_keys = sorted(set(b_map.keys()) | set(a_map.keys()))

    changed_keys: list[str] = []
    before_diff: dict[str, Any] = {}
    after_diff: dict[str, Any] = {}

    for key in all_keys:
        in_before = key in b_map
        in_after = key in a_map
        if in_before != in_after or b_map.get(key) != a_map.get(key):
            changed_keys.append(key)
            before_diff[key] = b_map.get(key)
            after_diff[key] = a_map.get(key)

    return {
        "changed_keys": changed_keys,
        "before": before_diff,
        "after": after_diff,
    }


def _extract_magic_header_validity(path: Path, data: bytes) -> tuple[str, bool, str]:
    """Validate basic magic header or structural validity for common formats.

    Returns ``(format_name, header_valid, detail)``.
    """
    suffix = path.suffix.lower()
    if suffix == ".png":
        valid = data.startswith(_PNG_MAGIC)
        return ("png", valid, "ok" if valid else "invalid_png_magic")
    if suffix == ".wav":
        valid = len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"
        return ("wav", valid, "ok" if valid else "invalid_wav_riff_wave_header")
    if suffix == ".pdf":
        valid = data.startswith(_PDF_MAGIC)
        return ("pdf", valid, "ok" if valid else "invalid_pdf_magic")
    if suffix == ".json":
        try:
            json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return ("json", False, f"invalid_json:{type(exc).__name__}")
        return ("json", True, "ok")
    if suffix in (".zip", ".docx", ".xlsx", ".pptx"):
        valid = data.startswith(_ZIP_MAGIC)
        return (suffix.lstrip("."), valid, "ok" if valid else "invalid_zip_magic")
    return ("generic", len(data) > 0, "ok" if data else "empty_file")


def _extract_score_value(raw_answer: Any) -> float | None:
    """Extract a numeric score from a JevDecision answer or mapping."""
    if raw_answer is None:
        return None
    if isinstance(raw_answer, (int, float)) and not isinstance(raw_answer, bool):
        return float(raw_answer)
    if isinstance(raw_answer, Mapping):
        for key in ("delta_score", "score", "value"):
            if key in raw_answer:
                candidate = raw_answer[key]
                if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                    return float(candidate)
                if isinstance(candidate, Mapping):
                    nested = _extract_score_value(candidate)
                    if nested is not None:
                        return nested
        if len(raw_answer) == 1:
            return _extract_score_value(next(iter(raw_answer.values())))
    return None


def _default_ask_pack(*args: Any, **kwargs: Any) -> Any:
    from fractalpus.jev_adapter import ask_pack

    return ask_pack(*args, **kwargs)


@dataclass(frozen=True)
class DeltaVerificationResult:
    """Structured receipt from a post-action behavioral delta check."""

    verified: bool
    method: str  # "pixel_diff" | "uia_delta" | "artifact_receipt" | "jev_score" | "combined" | "none"
    before_hash: str | None = None
    after_hash: str | None = None
    pixel_delta_ratio: float = 0.0
    uia_delta: dict[str, Any] | None = None
    artifact_receipt: dict[str, Any] | None = None
    jev_score: float | None = None
    cost_usd: float = 0.0
    execution_kind: str = "local_zero_cost"  # "local_zero_cost" | "hosted_api"
    reason: str = ""
    drift_heal_result: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        payload = {
            "verified": bool(self.verified),
            "method": str(self.method),
            "before_hash": self.before_hash,
            "after_hash": self.after_hash,
            "pixel_delta_ratio": float(self.pixel_delta_ratio),
            "uia_delta": _json_safe(self.uia_delta) if self.uia_delta is not None else None,
            "artifact_receipt": (
                _json_safe(self.artifact_receipt)
                if self.artifact_receipt is not None
                else None
            ),
            "jev_score": float(self.jev_score) if self.jev_score is not None else None,
            "cost_usd": float(self.cost_usd),
            "execution_kind": str(self.execution_kind),
            "reason": str(self.reason),
        }
        if self.drift_heal_result is not None:
            payload["drift_heal_result"] = _json_safe(self.drift_heal_result)
        return payload


class DeltaVerifier:
    """Objective post-action delta verifier with four composable channels.

    Evaluates ``$0`` local channels first (pixel diff, UIA delta, artifact
    receipt) and only escalates to optional hosted ``jev-1.16.0`` ``score``
    verification when explicitly enabled and local checks are inconclusive
    (or when forced).
    """

    def __init__(
        self,
        *,
        channel_threshold: int = 8,
        min_pixel_delta_ratio: float = 0.005,
        min_jev_score: float = 0.5,
        ask_pack_fn: Callable[..., Any] | None = None,
        endpoint: str = HOSTED_JEV_ENDPOINT,
        model_id: str = HOSTED_JEV_MODEL_ID,
        drift_healer: Any | None = None,
    ) -> None:
        self.channel_threshold = int(channel_threshold)
        self.min_pixel_delta_ratio = float(min_pixel_delta_ratio)
        self.min_jev_score = float(min_jev_score)
        self._ask_pack_fn = ask_pack_fn
        self.endpoint = endpoint
        self.model_id = model_id
        self.drift_healer = drift_healer

    # ------------------------------------------------------------------
    # (a) Target-ROI Pixel Diff ($0 local)
    # ------------------------------------------------------------------
    def verify_pixel_delta(
        self,
        before_png: bytes | bytearray | str | Path,
        after_png: bytes | bytearray | str | Path,
        *,
        roi_bbox_px: tuple[int, int, int, int] | None = None,
        channel_threshold: int | None = None,
        min_pixel_delta_ratio: float | None = None,
    ) -> DeltaVerificationResult:
        """Compare before/after PNGs (optionally cropped to ``roi_bbox_px``)."""
        threshold = self.channel_threshold if channel_threshold is None else int(channel_threshold)
        min_ratio = (
            self.min_pixel_delta_ratio
            if min_pixel_delta_ratio is None
            else float(min_pixel_delta_ratio)
        )

        before_raw = _to_png_bytes(before_png)
        after_raw = _to_png_bytes(after_png)

        if roi_bbox_px is not None:
            before_roi = crop_png_bytes(before_raw, roi_bbox_px)
            after_roi = crop_png_bytes(after_raw, roi_bbox_px)
        else:
            before_roi = before_raw
            after_roi = after_raw

        before_hash = _sha256_hex(before_roi)
        after_hash = _sha256_hex(after_roi)

        if before_hash == after_hash:
            return DeltaVerificationResult(
                verified=False,
                method="pixel_diff",
                before_hash=before_hash,
                after_hash=after_hash,
                pixel_delta_ratio=0.0,
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                reason="identical_roi_sha256",
            )

        bw, bh, b_rgb = load_png_rgb(before_roi)
        aw, ah, a_rgb = load_png_rgb(after_roi)

        dhash_note = ""
        try:
            b_dhash = compute_dhash_64(before_roi)
            a_dhash = compute_dhash_64(after_roi)
            hamming = dhash_hamming_distance(b_dhash, a_dhash)
            dhash_note = f",dhash_hamming={hamming}"
        except (ValueError, OSError):
            pass

        if (bw, bh) != (aw, ah):
            return DeltaVerificationResult(
                verified=True,
                method="pixel_diff",
                before_hash=before_hash,
                after_hash=after_hash,
                pixel_delta_ratio=1.0,
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                reason=f"roi_dimensions_changed:{bw}x{bh}->{aw}x{ah}{dhash_note}",
            )

        total_pixels = bw * bh
        if total_pixels <= 0:
            return DeltaVerificationResult(
                verified=False,
                method="pixel_diff",
                before_hash=before_hash,
                after_hash=after_hash,
                pixel_delta_ratio=0.0,
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                reason="empty_roi_image",
            )

        changed_pixels = 0
        for idx in range(0, total_pixels * 3, 3):
            dr = abs(b_rgb[idx] - a_rgb[idx])
            dg = abs(b_rgb[idx + 1] - a_rgb[idx + 1])
            db = abs(b_rgb[idx + 2] - a_rgb[idx + 2])
            if max(dr, dg, db) > threshold:
                changed_pixels += 1

        ratio = changed_pixels / total_pixels
        verified = ratio >= min_ratio
        reason = (
            f"pixel_delta_ratio={ratio:.6f}>={min_ratio:.6f}{dhash_note}"
            if verified
            else f"pixel_delta_below_threshold:{ratio:.6f}<{min_ratio:.6f}{dhash_note}"
        )
        return DeltaVerificationResult(
            verified=verified,
            method="pixel_diff",
            before_hash=before_hash,
            after_hash=after_hash,
            pixel_delta_ratio=ratio,
            cost_usd=0.0,
            execution_kind="local_zero_cost",
            reason=reason,
        )

    # ------------------------------------------------------------------
    # (b) UIA Value / State / Control / Window-Title Delta ($0 local)
    # ------------------------------------------------------------------
    def verify_uia_delta(
        self,
        before_uia: Mapping[str, Any] | None,
        after_uia: Mapping[str, Any] | None,
    ) -> DeltaVerificationResult:
        """Compare two UIA snapshots and report changed keys."""
        diff = compute_uia_delta(before_uia, after_uia)
        changed = diff["changed_keys"]
        verified = len(changed) > 0
        reason = (
            f"uia_changed_keys={','.join(changed)}"
            if verified
            else "no_uia_state_change"
        )
        return DeltaVerificationResult(
            verified=verified,
            method="uia_delta",
            uia_delta=diff,
            cost_usd=0.0,
            execution_kind="local_zero_cost",
            reason=reason,
        )

    # ------------------------------------------------------------------
    # (c) On-Disk Artifact Receipt ($0 local)
    # ------------------------------------------------------------------
    def verify_artifact(self, artifact_path: str | Path) -> DeltaVerificationResult:
        """Verify artifact existence, non-zero size, SHA-256, and magic header."""
        path = Path(artifact_path)
        if not path.is_file():
            receipt = {
                "path": str(path),
                "exists": False,
                "size_bytes": 0,
                "sha256": None,
                "format": path.suffix.lower().lstrip(".") or "generic",
                "header_valid": False,
                "error": "file_not_found",
            }
            return DeltaVerificationResult(
                verified=False,
                method="artifact_receipt",
                artifact_receipt=receipt,
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                reason="artifact_not_found",
            )

        data = path.read_bytes()
        size_bytes = len(data)
        sha256 = _sha256_hex(data)
        if size_bytes == 0:
            receipt = {
                "path": str(path),
                "exists": True,
                "size_bytes": 0,
                "sha256": sha256,
                "format": path.suffix.lower().lstrip(".") or "generic",
                "header_valid": False,
                "error": "empty_file",
            }
            return DeltaVerificationResult(
                verified=False,
                method="artifact_receipt",
                after_hash=sha256,
                artifact_receipt=receipt,
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                reason="artifact_empty",
            )

        fmt, header_valid, detail = _extract_magic_header_validity(path, data)
        receipt = {
            "path": str(path),
            "exists": True,
            "size_bytes": size_bytes,
            "sha256": sha256,
            "format": fmt,
            "header_valid": header_valid,
            "error": None if header_valid else detail,
        }
        reason = (
            f"artifact_verified:{fmt}:{size_bytes}B"
            if header_valid
            else f"artifact_invalid_header:{fmt}:{detail}"
        )
        return DeltaVerificationResult(
            verified=header_valid,
            method="artifact_receipt",
            after_hash=sha256,
            artifact_receipt=receipt,
            cost_usd=0.0,
            execution_kind="local_zero_cost",
            reason=reason,
        )

    # ------------------------------------------------------------------
    # (d) Optional Hosted jev-1.16.0 score Verification (honest paid API)
    # ------------------------------------------------------------------
    def verify_jev_score(
        self,
        after_png: bytes | bytearray | str | Path,
        *,
        expected_effect: str = "Did the intended UI state change occur after the action?",
        sensitive_regions: Sequence[tuple[int, int, int, int]] | None = None,
        min_score: float | None = None,
        ask_pack_fn: Callable[..., Any] | None = None,
        capture_provenance: str = "isolated_hdesk_hwnd",
    ) -> DeltaVerificationResult:
        """Privacy-redact ``after_png`` and query hosted ``jev-1.16.0`` ``score``."""
        raw_after = _to_png_bytes(after_png)
        redacted_png, redacted_count = redact_png_regions(
            raw_after,
            sensitive_regions,
            fill_rgb=(0, 0, 0),
        )
        after_hash = _sha256_hex(redacted_png)
        threshold = self.min_jev_score if min_score is None else float(min_score)

        caller = ask_pack_fn or self._ask_pack_fn or _default_ask_pack
        state = {
            "task": "ghost_hands_delta_verification",
            "expected_effect": str(expected_effect),
            "endpoint": self.endpoint,
            "redacted_regions": redacted_count,
            "after_sha256": after_hash,
        }
        questions = [
            {
                "id": "delta_score",
                "type": "score",
                "instructions": str(expected_effect),
            }
        ]

        decision = caller(
            state,
            questions,
            model=self.model_id,
            assets={"after.png": redacted_png},
            enable_images=True,
            capture_provenance=capture_provenance,
            caller_scope="fractalpus.ghost_hands.delta_verifier",
        )

        if isinstance(decision, Mapping):
            status = str(decision.get("status", "ok"))
            raw_answer = decision.get("answer")
            input_tokens = decision.get("input_tokens")
            output_tokens = decision.get("output_tokens")
            reported_cost = decision.get("cost_usd")
            error_msg = decision.get("error") or decision.get("http_error_summary")
        else:
            status = str(getattr(decision, "status", "ok"))
            raw_answer = getattr(decision, "answer", None)
            input_tokens = getattr(decision, "input_tokens", None)
            output_tokens = getattr(decision, "output_tokens", None)
            reported_cost = getattr(decision, "cost_usd", None)
            error_msg = (
                getattr(decision, "http_error_summary", None)
                or getattr(decision, "fallback_reason", None)
                or getattr(decision, "error_code", None)
            )

        if reported_cost is not None:
            cost_usd = float(reported_cost)
        else:
            estimated = estimate_hosted_jev_cost_usd(
                int(input_tokens or 0),
                int(output_tokens or 0),
            )
            cost_usd = float(estimated) if estimated is not None else 0.0

        score = _extract_score_value(raw_answer)
        verified = status == "ok" and score is not None and score >= threshold
        if status != "ok":
            reason = f"jev_score_failed:status={status},error={error_msg}"
        elif score is None:
            reason = "jev_score_missing_numeric_answer"
        elif verified:
            reason = (
                f"jev_score={score:.4f}>={threshold:.4f}"
                f",redacted={redacted_count}"
            )
        else:
            reason = (
                f"jev_score_below_threshold:{score:.4f}<{threshold:.4f}"
                f",redacted={redacted_count}"
            )

        return DeltaVerificationResult(
            verified=verified,
            method="jev_score",
            after_hash=after_hash,
            jev_score=score,
            cost_usd=cost_usd,
            execution_kind="hosted_api",
            reason=reason,
        )

    # ------------------------------------------------------------------
    # Unified Entrypoint
    # ------------------------------------------------------------------
    def verify(
        self,
        *,
        before_png: bytes | bytearray | str | Path | None = None,
        after_png: bytes | bytearray | str | Path | None = None,
        roi_bbox_px: tuple[int, int, int, int] | None = None,
        before_uia: Mapping[str, Any] | None = None,
        after_uia: Mapping[str, Any] | None = None,
        artifact_path: str | Path | None = None,
        use_jev_score: bool = False,
        force_jev_score: bool = False,
        expected_effect: str = "Did the intended UI state change occur after the action?",
        sensitive_regions: Sequence[tuple[int, int, int, int]] | None = None,
        min_jev_score: float | None = None,
        ask_pack_fn: Callable[..., Any] | None = None,
        capture_provenance: str = "isolated_hdesk_hwnd",
        drift_healer: Any | None = None,
        drift_context: Mapping[str, Any] | None = None,
    ) -> DeltaVerificationResult:
        """Evaluate ``$0`` local channels first; escalate to hosted Jev or drift healer if needed."""
        local_results: list[DeltaVerificationResult] = []

        if before_png is not None and after_png is not None:
            local_results.append(
                self.verify_pixel_delta(
                    before_png,
                    after_png,
                    roi_bbox_px=roi_bbox_px,
                )
            )

        if before_uia is not None or after_uia is not None:
            local_results.append(self.verify_uia_delta(before_uia, after_uia))

        if artifact_path is not None:
            local_results.append(self.verify_artifact(artifact_path))

        verified_local = [r for r in local_results if r.verified]
        all_results = list(local_results)

        should_call_jev = (
            after_png is not None
            and (force_jev_score or (use_jev_score and not verified_local))
        )
        if should_call_jev and after_png is not None:
            jev_res = self.verify_jev_score(
                after_png,
                expected_effect=expected_effect,
                sensitive_regions=sensitive_regions,
                min_score=min_jev_score,
                ask_pack_fn=ask_pack_fn,
                capture_provenance=capture_provenance,
            )
            all_results.append(jev_res)

        if not all_results:
            return DeltaVerificationResult(
                verified=False,
                method="none",
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                reason="no_verification_channels_supplied",
            )

        if len(all_results) == 1:
            base_result = all_results[0]
        else:
            verified_any = any(r.verified for r in all_results)
            verified_methods = [r.method for r in all_results if r.verified]
            if len(verified_methods) == 1:
                method = verified_methods[0]
            elif len(verified_methods) > 1:
                method = "combined"
            else:
                method = "combined"

            before_hash = next((r.before_hash for r in all_results if r.before_hash), None)
            after_hash = next((r.after_hash for r in all_results if r.after_hash), None)
            pixel_delta_ratio = max((r.pixel_delta_ratio for r in all_results), default=0.0)
            uia_delta = next((r.uia_delta for r in all_results if r.uia_delta is not None), None)
            artifact_receipt = next(
                (r.artifact_receipt for r in all_results if r.artifact_receipt is not None),
                None,
            )
            jev_score = next((r.jev_score for r in all_results if r.jev_score is not None), None)
            total_cost = sum(r.cost_usd for r in all_results)
            execution_kind = (
                "hosted_api"
                if any(r.execution_kind == "hosted_api" for r in all_results)
                else "local_zero_cost"
            )
            reason = "; ".join(f"{r.method}:{r.reason}" for r in all_results if r.reason)

            base_result = DeltaVerificationResult(
                verified=verified_any,
                method=method,
                before_hash=before_hash,
                after_hash=after_hash,
                pixel_delta_ratio=pixel_delta_ratio,
                uia_delta=uia_delta,
                artifact_receipt=artifact_receipt,
                jev_score=jev_score,
                cost_usd=total_cost,
                execution_kind=execution_kind,
                reason=reason,
            )

        active_healer = drift_healer or self.drift_healer
        if not base_result.verified and active_healer is not None and drift_context:
            from fractalpus.ghost_hands.layout_drift_healer import LayoutDriftHealer

            _ = LayoutDriftHealer
            heal_kwargs = dict(drift_context)
            heal_kwargs.setdefault("zero_delta_triggered", True)
            if "screenshot_png" not in heal_kwargs and after_png is not None:
                heal_kwargs["screenshot_png"] = after_png
            if "sensitive_regions" not in heal_kwargs and sensitive_regions is not None:
                heal_kwargs["sensitive_regions"] = sensitive_regions
            if "capture_provenance" not in heal_kwargs:
                heal_kwargs["capture_provenance"] = capture_provenance
            heal_outcome = active_healer.heal(**heal_kwargs)
            heal_dict = (
                heal_outcome.to_dict()
                if hasattr(heal_outcome, "to_dict")
                else dict(heal_outcome)
            )
            heal_cost = float(heal_dict.get("receipt", {}).get("cost_usd", 0.0) or 0.0)
            heal_exec = str(
                heal_dict.get("receipt", {}).get("execution_kind", "local_zero_cost")
            )
            return DeltaVerificationResult(
                verified=base_result.verified,
                method=base_result.method,
                before_hash=base_result.before_hash,
                after_hash=base_result.after_hash,
                pixel_delta_ratio=base_result.pixel_delta_ratio,
                uia_delta=base_result.uia_delta,
                artifact_receipt=base_result.artifact_receipt,
                jev_score=base_result.jev_score,
                cost_usd=base_result.cost_usd + heal_cost,
                execution_kind=(
                    "hosted_api"
                    if base_result.execution_kind == "hosted_api"
                    or heal_exec == "hosted_api"
                    else "local_zero_cost"
                ),
                reason=f"{base_result.reason}; drift_heal:{heal_dict.get('status', 'unknown')}",
                drift_heal_result=heal_dict,
            )

        return base_result
