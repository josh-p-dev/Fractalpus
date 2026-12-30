"""Packed multi-question visual effect verifier backed by hosted Jev (System-1).

Implements the anti-regression craft rails for Ghost Hands visual verification:
- **G8 Reversed-order ``choice`` debiasing:** Every effect-classification
  ``choice`` question is paired with a reversed-option-order duplicate inside
  the *same* packed request. Disagreement between forward and reversed top
  options marks ``order_consistent=False`` and ``state="order_inconsistent"``.
- **G7 Isolated causal mask deletion:** When a target bounding box / causal
  mask rect is provided, Request A (unmasked) and Request B (masked-only, with
  zero unmasked image copy in Request B's state) execute in parallel via
  ``ThreadPoolExecutor(max_workers=2)`` to measure ``causal_delta_p``.
- **G8 ``score_mad_confidence`` bimodal veto:** Score questions are gated on
  ``mad_confidence >= mad_confidence_threshold`` (default ``0.30``, strictly
  validated within ``[0.25, 0.35]``). Sub-threshold scores emit
  ``state="bimodal_veto"`` and ``bimodal_vetoed=True``.
- **GATE-06 Honest Hosted-Jev Receipts:** Always tags receipts with
  ``execution_kind="hosted_jev"`` and real call telemetry. Never silently falls
  back to local heuristics or reports ``verified=True`` when hosted Jev is
  unavailable or errors; fails closed with ``status="error"``,
  ``state="abstained"``, and ``hosted_jev_available=False``.
- **S5 Uniform Bucket-A Masking:** Forwards ``mask_rects`` to
  :func:`fractalpus.smartscripts.jev_s1_adapter.ask_s1_pack` on every call.
"""

from __future__ import annotations

import base64
import binascii
import io
import math
import os
import re
import struct
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Literal

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.smartscripts import jev_s1_adapter as _jev_s1_adapter
from fractalpus.smartscripts.jev_s1_adapter import (
    JevS1Decision,
    ask_s1_pack,
    mask_black_rects,
)

# Graceful optional import if JevQuestionPack is added to jev_s1_adapter later.
JevQuestionPack = getattr(_jev_s1_adapter, "JevQuestionPack", None)

__all__ = [
    "DEFAULT_EFFECT_CRITERIA",
    "DEFAULT_MAD_CONFIDENCE_THRESHOLD",
    "MAX_LIVE_IMAGE_DIMENSION",
    "MAX_MAD_CONFIDENCE_THRESHOLD",
    "MIN_LIVE_IMAGE_DIMENSION",
    "MIN_MAD_CONFIDENCE_THRESHOLD",
    "JevVisualEffectVerifier",
    "VerificationState",
    "VisualVerificationReceipt",
    "extract_live_image_assets",
    "normalize_live_image_bytes",
    "validate_live_image_payload",
]

VerificationState = Literal[
    "verified",
    "rejected",
    "uncertain",
    "abstained",
    "bimodal_veto",
    "order_inconsistent",
]

EXECUTION_KIND_HOSTED_JEV: str = "hosted_jev"
DEFAULT_MAD_CONFIDENCE_THRESHOLD: float = 0.30
MIN_MAD_CONFIDENCE_THRESHOLD: float = 0.25
MAX_MAD_CONFIDENCE_THRESHOLD: float = 0.35
MIN_LIVE_IMAGE_DIMENSION: int = 280
MAX_LIVE_IMAGE_DIMENSION: int = 1568

_DATA_URI_RE = re.compile(r"^data:image/(?P<fmt>[a-zA-Z0-9.+-]+);base64,(?P<b64>.*)$", re.DOTALL)
_PNG_MAGIC: bytes = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC: bytes = b"\xff\xd8\xff"
_JPEG_SOF_MARKERS: frozenset[int] = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)
_PAD_RGB_COLOR: tuple[int, int, int] = (16, 16, 20)

DEFAULT_EFFECT_CRITERIA: dict[str, str] = {
    "effect_confirmed": "The expected UI effect clearly occurred.",
    "no_change": "The UI did not visibly change after the action.",
    "wrong_effect": "A different or unintended UI state appeared.",
    "ambiguous": "The visual evidence is ambiguous or obscured.",
}

_IMAGE_STATE_KEYS: frozenset[str] = frozenset(
    {
        "image",
        "image_bytes",
        "screenshot",
        "after_image",
        "after_screenshot",
        "before_image",
        "before_screenshot",
        "frame",
    }
)


def _is_hosted_jev_configured() -> bool:
    return bool(
        (
            os.environ.get("JEV_API_KEY")
            or os.environ.get("SYSTEMONE_API_KEY")
            or os.environ.get("TYPESAFE_API_KEY")
            or ""
        ).strip()
    )


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _normalize_rect(rect: Any) -> tuple[int, int, int, int] | dict[str, Any] | None:
    if rect is None:
        return None
    if isinstance(rect, Mapping):
        if all(k in rect for k in ("x0", "y0", "x1", "y1")):
            return (
                int(rect["x0"]),
                int(rect["y0"]),
                int(rect["x1"]),
                int(rect["y1"]),
            )
        if all(k in rect for k in ("x", "y", "w", "h")):
            x, y = int(rect["x"]), int(rect["y"])
            return (x, y, x + int(rect["w"]), y + int(rect["h"]))
        return dict(rect)
    if isinstance(rect, Sequence) and not isinstance(rect, (str, bytes)) and len(rect) == 4:
        return (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
    return None


@dataclass
class VisualVerificationReceipt:
    """Honest, auditable receipt returned by :class:`JevVisualEffectVerifier`."""

    state: VerificationState
    status: str
    verified: bool
    execution_kind: str = EXECUTION_KIND_HOSTED_JEV
    model_id: str | None = None
    call_ids: tuple[str, ...] = ()
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    latency_ms: float = 0.0
    hosted_jev_available: bool = False
    order_consistent: bool = True
    causal_delta_p: float | None = None
    mad_confidence: float | None = None
    bimodal_vetoed: bool = False
    chosen_effect: str | None = None
    chosen_effect_reversed: str | None = None
    confidence: float | None = None
    p_unmasked: float | None = None
    p_masked: float | None = None
    score: float | None = None
    error: str | None = None
    raw_answers: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this receipt."""
        return {
            "state": self.state,
            "status": self.status,
            "verified": self.verified,
            "execution_kind": self.execution_kind,
            "model_id": self.model_id,
            "call_ids": list(self.call_ids),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "estimated_cost_usd": self.estimated_cost_usd,
            "latency_ms": self.latency_ms,
            "hosted_jev_available": self.hosted_jev_available,
            "order_consistent": self.order_consistent,
            "causal_delta_p": self.causal_delta_p,
            "mad_confidence": self.mad_confidence,
            "bimodal_vetoed": self.bimodal_vetoed,
            "chosen_effect": self.chosen_effect,
            "chosen_effect_reversed": self.chosen_effect_reversed,
            "confidence": self.confidence,
            "p_unmasked": self.p_unmasked,
            "p_masked": self.p_masked,
            "score": self.score,
            "error": self.error,
        }


def _extract_answers_map(decision: JevS1Decision) -> dict[str, Any]:
    ans = decision.answer
    if isinstance(ans, Mapping):
        nested = ans.get("answers")
        if isinstance(nested, Mapping):
            return dict(nested)
        return dict(ans)
    if isinstance(decision.raw_decision, Mapping):
        nested = decision.raw_decision.get("answers")
        if isinstance(nested, Mapping):
            return dict(nested)
    return {}


def _extract_choice_top(entry: Any) -> str | None:
    if isinstance(entry, str) and entry.strip():
        return entry.strip()
    if not isinstance(entry, Mapping):
        return None
    for key in ("choice", "selected", "answer", "label", "value"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    probs = entry.get("probabilities")
    if isinstance(probs, Mapping) and probs:
        best_key: str | None = None
        best_val = -math.inf
        for k, v in probs.items():
            fv = _finite_float(v)
            if fv is not None and fv > best_val:
                best_val = fv
                best_key = str(k)
        return best_key
    return None


def _extract_noul_prob(entry: Any) -> float | None:
    direct = _finite_float(entry)
    if direct is not None:
        return direct
    if not isinstance(entry, Mapping):
        return None
    for key in ("noul", "probability", "confidence", "p", "value"):
        fv = _finite_float(entry.get(key))
        if fv is not None:
            return fv
    return None


def _extract_score_and_mad(entry: Any) -> tuple[float | None, float | None]:
    direct = _finite_float(entry)
    if direct is not None:
        return direct, None
    if not isinstance(entry, Mapping):
        return None, None
    score: float | None = None
    for key in ("score", "value", "expected", "mean"):
        fv = _finite_float(entry.get(key))
        if fv is not None:
            score = fv
            break
    mad: float | None = None
    for key in ("score_mad_confidence", "mad_confidence"):
        fv = _finite_float(entry.get(key))
        if fv is not None:
            mad = fv
            break
    return score, mad


def _detect_image_format(raw_bytes: bytes) -> str:
    """Detect PNG vs JPEG from magic bytes, raising ``ValueError`` otherwise."""
    if raw_bytes.startswith(_PNG_MAGIC):
        return "png"
    if raw_bytes.startswith(_JPEG_MAGIC):
        return "jpeg"
    raise ValueError("Unsupported or corrupt image bytes: expected PNG or JPEG magic header")


def _parse_image_dimensions_stdlib(raw_bytes: bytes, fmt: str) -> tuple[int, int]:
    """Parse ``(width, height)`` from PNG IHDR or JPEG SOF without Pillow."""
    if fmt == "png":
        if len(raw_bytes) < 24 or raw_bytes[12:16] != b"IHDR":
            raise ValueError("Corrupt PNG image: missing or truncated IHDR chunk")
        width, height = struct.unpack(">II", raw_bytes[16:24])
        if width <= 0 or height <= 0:
            raise ValueError(f"Invalid PNG dimensions: {width}x{height}")
        return int(width), int(height)

    if fmt == "jpeg":
        i = 2
        n = len(raw_bytes)
        while i + 1 < n:
            if raw_bytes[i] != 0xFF:
                i += 1
                continue
            while i < n and raw_bytes[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = raw_bytes[i]
            i += 1
            if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7) or marker == 0x01:
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", raw_bytes[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in _JPEG_SOF_MARKERS:
                if i + 7 > n:
                    break
                height, width = struct.unpack(">HH", raw_bytes[i + 3 : i + 7])
                if width <= 0 or height <= 0:
                    raise ValueError(f"Invalid JPEG dimensions: {width}x{height}")
                return int(width), int(height)
            i += seg_len
        raise ValueError("Corrupt JPEG image: SOF marker with dimensions not found")

    raise ValueError(f"Unsupported image format: {fmt!r}")


def normalize_live_image_bytes(
    raw_or_uri: bytes | bytearray | str,
) -> tuple[bytes, str, tuple[int, int]]:
    """Validate and normalize a PNG/JPEG image for hosted live ``jev-1.16.0`` Vision.

    Accepts raw ``bytes``/``bytearray`` or a ``data:image/<fmt>;base64,<b64>`` URI.
    Returns ``(normalized_bytes, fmt_lower, (final_w, final_h))`` where
    ``fmt_lower`` is ``"png"`` or ``"jpeg"``.
    """
    if isinstance(raw_or_uri, str):
        match = _DATA_URI_RE.match(raw_or_uri.strip())
        if not match:
            raise ValueError("Image string must be a valid data:image/<fmt>;base64,<b64> URI")
        b64_body = "".join(match.group("b64").split())
        try:
            raw = base64.b64decode(b64_body, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"Invalid base64 image data URI: {exc}") from exc
    elif isinstance(raw_or_uri, (bytes, bytearray)):
        raw = bytes(raw_or_uri)
    else:
        raise TypeError(
            f"Unsupported image payload type: {type(raw_or_uri).__name__} "
            "(expected bytes, bytearray, or data URI string)"
        )

    if not raw:
        raise ValueError("Image payload is empty")

    fmt = _detect_image_format(raw)

    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        w, h = _parse_image_dimensions_stdlib(raw, fmt)
        if not (
            MIN_LIVE_IMAGE_DIMENSION <= w <= MAX_LIVE_IMAGE_DIMENSION
            and MIN_LIVE_IMAGE_DIMENSION <= h <= MAX_LIVE_IMAGE_DIMENSION
        ):
            raise ValueError(
                f"Image dimensions {w}x{h} outside [{MIN_LIVE_IMAGE_DIMENSION}, "
                f"{MAX_LIVE_IMAGE_DIMENSION}] and Pillow is unavailable to resize/pad"
            )
        return raw, fmt, (w, h)

    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            w, h = img.size
            if w <= 0 or h <= 0:
                raise ValueError(f"Invalid image dimensions: {w}x{h}")
            work = img.convert("RGB") if fmt == "jpeg" and img.mode != "RGB" else img.copy()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Corrupt or unreadable {fmt.upper()} image: {exc}") from exc

    if max(w, h) > MAX_LIVE_IMAGE_DIMENSION:
        scale = MAX_LIVE_IMAGE_DIMENSION / float(max(w, h))
        new_w = max(1, min(MAX_LIVE_IMAGE_DIMENSION, round(w * scale)))
        new_h = max(1, min(MAX_LIVE_IMAGE_DIMENSION, round(h * scale)))
        resample = getattr(Image, "Resampling", Image).LANCZOS
        work = work.resize((new_w, new_h), resample)
        w, h = work.size

    if min(w, h) < MIN_LIVE_IMAGE_DIMENSION:
        canvas_w = max(w, MIN_LIVE_IMAGE_DIMENSION)
        canvas_h = max(h, MIN_LIVE_IMAGE_DIMENSION)
        canvas = Image.new("RGB", (canvas_w, canvas_h), _PAD_RGB_COLOR)
        paste_img = work.convert("RGB") if work.mode != "RGB" else work
        offset_x = (canvas_w - w) // 2
        offset_y = (canvas_h - h) // 2
        canvas.paste(paste_img, (offset_x, offset_y))
        work = canvas
        w, h = work.size

    buf = io.BytesIO()
    if fmt == "jpeg":
        if work.mode != "RGB":
            work = work.convert("RGB")
        work.save(buf, format="JPEG", progressive=False, quality=92)
    else:
        work.save(buf, format="PNG")
    return buf.getvalue(), fmt, (int(w), int(h))


def extract_live_image_assets(
    state: Any,
) -> tuple[Any, dict[str, dict[str, str]] | None]:
    """Extract and normalize images from *state* into live ``ask_pack`` assets.

    Replaces raw ``bytes``/``bytearray`` or ``data:image/...;base64,...`` entries
    with collision-free delimited keys (``<image:frame_0>``, ``<image:frame_1>``,
    ...) using exact whole-string match (zero ``$`` prefix) so the outbound
    ``state`` mapping is 100% JSON-serializable while preserving ``G7`` causal
    isolation (callers pass an already-masked copy for Request B).
    """
    assets: dict[str, dict[str, str]] = {}

    def _register(raw_or_uri: bytes | bytearray | str) -> str:
        norm_bytes, fmt, _dims = normalize_live_image_bytes(raw_or_uri)
        asset_id = f"<image:frame_{len(assets)}>"
        assets[asset_id] = {
            "type": "image",
            "format": fmt,
            "data_base64": base64.b64encode(norm_bytes).decode("ascii"),
        }
        return asset_id

    if isinstance(state, (bytes, bytearray)):
        return {"image": _register(state)}, assets
    if not isinstance(state, Mapping):
        return state, None

    out: dict[str, Any] = {}
    for k, v in state.items():
        is_image_key = k in _IMAGE_STATE_KEYS or k.endswith(
            ("_image", "_screenshot", "_bytes")
        )
        is_image_val = isinstance(v, (bytes, bytearray)) or (
            isinstance(v, str) and v.strip().startswith("data:image/")
        )
        if is_image_key and is_image_val:
            out[k] = _register(v)
        else:
            out[k] = v
    return out, (assets or None)


_extract_live_image_assets = extract_live_image_assets


def _collect_exact_string_values(obj: Any, found: set[str]) -> None:
    if isinstance(obj, str):
        found.add(obj)
    elif isinstance(obj, Mapping):
        for val in obj.values():
            _collect_exact_string_values(val, found)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for item in obj:
            _collect_exact_string_values(item, found)


def validate_live_image_payload(
    state: Any,
    assets: Mapping[str, Mapping[str, Any]] | None,
    *,
    enable_images: bool = True,
) -> dict[str, Any]:
    """Validate an outbound live ``jev-1.16.0`` Vision ``(state, assets)`` payload."""
    errors: list[str] = []
    dimensions: dict[str, list[int]] = {}
    asset_keys = list(assets.keys()) if assets else []

    if assets:
        if enable_images is not True:
            errors.append("enable_images must be True when assets is non-empty")

        for i, key_a in enumerate(asset_keys):
            for j, key_b in enumerate(asset_keys):
                if i != j and key_a in key_b:
                    errors.append(f"asset key collision: {key_a!r} is a substring of {key_b!r}")

        state_strings: set[str] = set()
        _collect_exact_string_values(state, state_strings)
        for key in asset_keys:
            if key not in state_strings:
                errors.append(f"asset key {key!r} is not referenced by exact whole-string match in state")

        for key, spec in assets.items():
            if not isinstance(spec, Mapping):
                errors.append(f"asset {key!r} must be a mapping")
                continue
            if spec.get("type") != "image":
                errors.append(f"asset {key!r} type must be 'image', got {spec.get('type')!r}")
            fmt = spec.get("format")
            if fmt not in {"png", "jpeg"}:
                errors.append(f"asset {key!r} format must be 'png' or 'jpeg', got {fmt!r}")
            data_b64 = spec.get("data_base64")
            if not isinstance(data_b64, str) or not data_b64:
                errors.append(f"asset {key!r} data_base64 must be a non-empty string")
                continue
            if data_b64.startswith("data:"):
                errors.append(f"asset {key!r} data_base64 must not include a data: prefix")
                continue
            if any(ch.isspace() for ch in data_b64):
                errors.append(f"asset {key!r} data_base64 must not contain whitespace")
                continue
            try:
                data_b64.encode("ascii")
                raw = base64.b64decode(data_b64, validate=True)
            except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
                errors.append(f"asset {key!r} data_base64 is invalid ASCII base64: {exc}")
                continue
            try:
                detected_fmt = _detect_image_format(raw)
                w, h = _parse_image_dimensions_stdlib(raw, detected_fmt)
            except ValueError as exc:
                errors.append(f"asset {key!r} invalid image data: {exc}")
                continue
            dimensions[key] = [w, h]
            if not (
                MIN_LIVE_IMAGE_DIMENSION <= w <= MAX_LIVE_IMAGE_DIMENSION
                and MIN_LIVE_IMAGE_DIMENSION <= h <= MAX_LIVE_IMAGE_DIMENSION
            ):
                errors.append(
                    f"asset {key!r} dimensions {w}x{h} outside "
                    f"[{MIN_LIVE_IMAGE_DIMENSION}, {MAX_LIVE_IMAGE_DIMENSION}]"
                )

    return {
        "valid": not errors,
        "errors": errors,
        "asset_count": len(asset_keys),
        "asset_keys": asset_keys,
        "enable_images": bool(enable_images),
        "dimensions": dimensions,
    }


def _strip_or_mask_state_for_causal_b(
    state: Any,
    causal_rect: Any,
    *,
    mask_fn: Callable[[bytes, Sequence[Any]], tuple[bytes, int]] = mask_black_rects,
) -> Any:
    """Return a masked-only copy of *state* with ZERO unmasked image copies."""
    rects = [causal_rect]
    if isinstance(state, (bytes, bytearray)):
        masked, _ = mask_fn(bytes(state), rects)
        return masked
    if isinstance(state, Mapping):
        out: dict[str, Any] = {}
        for k, v in state.items():
            if k in _IMAGE_STATE_KEYS or k.endswith(("_image", "_screenshot", "_bytes")):
                if isinstance(v, (bytes, bytearray)):
                    masked, _ = mask_fn(bytes(v), rects)
                    out[k] = masked
                else:
                    # Drop non-bytes unmasked references so Request B never leaks them.
                    out[k] = None
            else:
                out[k] = v
        out["causal_masked_only"] = True
        return out
    return state


def _sum_optional_ints(decisions: Sequence[JevS1Decision], attr: str) -> int:
    total = 0
    for d in decisions:
        val = getattr(d, attr, None)
        if isinstance(val, int) and not isinstance(val, bool):
            total += val
    return total


def _sum_optional_floats(decisions: Sequence[JevS1Decision], attr: str) -> float:
    total = 0.0
    for d in decisions:
        val = _finite_float(getattr(d, attr, None))
        if val is not None:
            total += val
    return total


class JevVisualEffectVerifier:
    """Packed multi-question visual effect verifier backed by hosted ``jev-1.16.0``."""

    def __init__(
        self,
        *,
        model: str = MODEL_SLUG_JEV_1_16_0,
        verify_threshold: float = 0.80,
        reject_threshold: float = 0.25,
        mad_confidence_threshold: float = DEFAULT_MAD_CONFIDENCE_THRESHOLD,
        ask_pack_fn: Callable[..., Any] | None = None,
        caller_scope: str = "fractalpus.ghost_hands.jev_verifier",
        budget_ledger: Any | None = None,
        timeout_s: float | None = None,
        mask_fn: Callable[[bytes, Sequence[Any]], tuple[bytes, int]] | None = None,
    ) -> None:
        if not (0.0 <= reject_threshold <= verify_threshold <= 1.0):
            raise ValueError(
                "Thresholds must satisfy 0.0 <= reject_threshold <= verify_threshold <= 1.0"
            )
        if not (
            MIN_MAD_CONFIDENCE_THRESHOLD
            <= mad_confidence_threshold
            <= MAX_MAD_CONFIDENCE_THRESHOLD
        ):
            raise ValueError(
                f"mad_confidence_threshold must be within "
                f"[{MIN_MAD_CONFIDENCE_THRESHOLD}, {MAX_MAD_CONFIDENCE_THRESHOLD}], "
                f"got {mad_confidence_threshold}"
            )
        self.model = model
        self.verify_threshold = float(verify_threshold)
        self.reject_threshold = float(reject_threshold)
        self.mad_confidence_threshold = float(mad_confidence_threshold)
        self.ask_pack_fn = ask_pack_fn
        self.caller_scope = caller_scope
        self.budget_ledger = budget_ledger
        self.timeout_s = timeout_s
        self._mask_fn = mask_fn or mask_black_rects

    def _build_question_pack(
        self,
        expected_effect: str,
        *,
        effect_criteria: Mapping[str, str] | None = None,
        include_score: bool = True,
    ) -> list[dict[str, Any]]:
        criteria = dict(effect_criteria or DEFAULT_EFFECT_CRITERIA)
        reversed_criteria = dict(reversed(list(criteria.items())))
        questions: list[dict[str, Any]] = [
            {
                "id": "effect_occurred",
                "type": "noul",
                "instructions": f"Did the following expected UI effect occur? {expected_effect}",
            },
            {
                "id": "effect_choice",
                "type": "choice",
                "instructions": f"Classify the visual outcome for expected effect: {expected_effect}",
                "criteria": criteria,
            },
            {
                "id": "effect_choice_rev",
                "type": "choice",
                "instructions": f"Classify the visual outcome for expected effect: {expected_effect}",
                "criteria": reversed_criteria,
            },
        ]
        if include_score:
            questions.append(
                {
                    "id": "effect_score",
                    "type": "score",
                    "instructions": (
                        f"Rate from 0.0 (not occurred) to 1.0 (clearly occurred) "
                        f"how strongly the UI exhibits: {expected_effect}"
                    ),
                    "criteria": [
                        "0: No visible effect.",
                        "1: Minimal/ambiguous change.",
                        "2: Partial effect.",
                        "3: Clear expected visual effect.",
                        "4: Unmistakable, complete expected visual effect.",
                    ],
                }
            )
        return questions

    def _call_pack(
        self,
        state: Any,
        questions: list[dict[str, Any]],
        *,
        mask_rects: Sequence[Any] | None = None,
        capture_provenance: Mapping[str, Any] | str | None = None,
        ask_pack_fn: Callable[..., Any] | None = None,
    ) -> JevS1Decision:
        effective_ask_fn = ask_pack_fn if ask_pack_fn is not None else self.ask_pack_fn
        call_state = state
        call_prov: Any = capture_provenance
        extra_kwargs: dict[str, Any] = {}
        if effective_ask_fn is None:
            call_state, assets = extract_live_image_assets(state)
            if assets:
                extra_kwargs["assets"] = assets
                extra_kwargs["enable_images"] = True
                if call_prov is None:
                    call_prov = "repo_static_asset"
        return ask_s1_pack(
            call_state,
            questions,
            model=self.model,
            caller_scope=self.caller_scope,
            emit_receipt=True,
            timeout_s=self.timeout_s,
            budget_ledger=self.budget_ledger,
            mask_rects=mask_rects,
            capture_provenance=call_prov,
            ask_pack_fn=effective_ask_fn,
            **extra_kwargs,
        )

    def verify_effect(
        self,
        state: Any,
        expected_effect: str,
        *,
        mask_rects: Sequence[Any] | None = None,
        causal_mask_rect: Any | None = None,
        target_bbox: Any | None = None,
        effect_criteria: Mapping[str, str] | None = None,
        include_score: bool = True,
        capture_provenance: Mapping[str, Any] | None = None,
        ask_pack_fn: Callable[..., Any] | None = None,
    ) -> VisualVerificationReceipt:
        """Verify an expected visual UI effect via a packed hosted-Jev request."""
        effective_ask_fn = ask_pack_fn if ask_pack_fn is not None else self.ask_pack_fn
        started = time.monotonic()

        # GATE-06: Fail closed honestly if hosted Jev is unavailable.
        if effective_ask_fn is None and not _is_hosted_jev_configured():
            return VisualVerificationReceipt(
                state="abstained",
                status="error",
                verified=False,
                execution_kind=EXECUTION_KIND_HOSTED_JEV,
                model_id=self.model,
                latency_ms=round((time.monotonic() - started) * 1000.0, 3),
                hosted_jev_available=False,
                error="hosted_jev_unavailable: JEV_API_KEY/SYSTEMONE_API_KEY not configured",
            )

        questions = self._build_question_pack(
            expected_effect,
            effect_criteria=effect_criteria,
            include_score=include_score,
        )
        base_masks: list[Any] = list(mask_rects) if mask_rects else []
        causal_rect = _normalize_rect(
            causal_mask_rect if causal_mask_rect is not None else target_bbox
        )

        # G7: Isolated parallel causal mask ablation (Request A unmasked, Request B masked-only).
        decision_a: JevS1Decision
        decision_b: JevS1Decision | None = None
        if causal_rect is not None:
            masked_state_b = _strip_or_mask_state_for_causal_b(
                state, causal_rect, mask_fn=self._mask_fn
            )
            masks_b = [*base_masks, causal_rect]
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_a = pool.submit(
                    self._call_pack,
                    state,
                    questions,
                    mask_rects=base_masks or None,
                    capture_provenance=capture_provenance,
                    ask_pack_fn=effective_ask_fn,
                )
                fut_b = pool.submit(
                    self._call_pack,
                    masked_state_b,
                    questions,
                    mask_rects=masks_b,
                    capture_provenance=capture_provenance,
                    ask_pack_fn=effective_ask_fn,
                )
                decision_a = fut_a.result()
                decision_b = fut_b.result()
        else:
            decision_a = self._call_pack(
                state,
                questions,
                mask_rects=base_masks or None,
                capture_provenance=capture_provenance,
                ask_pack_fn=effective_ask_fn,
            )

        all_decisions = [decision_a] + ([decision_b] if decision_b is not None else [])
        call_ids = tuple(d.call_id for d in all_decisions if d.call_id)
        input_tokens = _sum_optional_ints(all_decisions, "input_tokens")
        output_tokens = _sum_optional_ints(all_decisions, "output_tokens")
        estimated_cost_usd = _sum_optional_floats(all_decisions, "estimated_cost_usd")
        latency_ms = round((time.monotonic() - started) * 1000.0, 3)

        if decision_a.status != "ok":
            return VisualVerificationReceipt(
                state="abstained",
                status="error",
                verified=False,
                execution_kind=EXECUTION_KIND_HOSTED_JEV,
                model_id=decision_a.answered_model or self.model,
                call_ids=call_ids,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                estimated_cost_usd=estimated_cost_usd,
                latency_ms=latency_ms,
                hosted_jev_available=False,
                error=decision_a.error or f"hosted_jev_status={decision_a.status}",
            )

        answers_a = _extract_answers_map(decision_a)
        p_unmasked = _extract_noul_prob(answers_a.get("effect_occurred"))
        if p_unmasked is None:
            p_unmasked = _finite_float(decision_a.confidence)

        p_masked: float | None = None
        causal_delta_p: float | None = None
        if decision_b is not None and decision_b.status == "ok":
            answers_b = _extract_answers_map(decision_b)
            p_masked = _extract_noul_prob(answers_b.get("effect_occurred"))
            if p_masked is None:
                p_masked = _finite_float(decision_b.confidence)
            if p_unmasked is not None and p_masked is not None:
                causal_delta_p = p_unmasked - p_masked

        # G8: Reversed-order choice debiasing.
        chosen_fwd = _extract_choice_top(answers_a.get("effect_choice"))
        chosen_rev = _extract_choice_top(answers_a.get("effect_choice_rev"))
        order_consistent = True
        if chosen_fwd is not None and chosen_rev is not None and chosen_fwd != chosen_rev:
            order_consistent = False

        # G8: score_mad_confidence bimodal veto.
        score_val: float | None = None
        mad_confidence: float | None = None
        bimodal_vetoed = False
        if include_score and "effect_score" in answers_a:
            score_val, mad_confidence = _extract_score_and_mad(answers_a.get("effect_score"))
            if mad_confidence is not None and mad_confidence < self.mad_confidence_threshold:
                bimodal_vetoed = True

        # Determine final 6-state verdict.
        final_state: VerificationState
        verified = False
        if not order_consistent:
            final_state = "order_inconsistent"
        elif bimodal_vetoed:
            final_state = "bimodal_veto"
        elif p_unmasked is None:
            final_state = "abstained"
        elif p_unmasked >= self.verify_threshold and (
            chosen_fwd is None or chosen_fwd == "effect_confirmed"
        ):
            final_state = "verified"
            verified = True
        elif p_unmasked <= self.reject_threshold or chosen_fwd in {"no_change", "wrong_effect"}:
            final_state = "rejected"
        else:
            final_state = "uncertain"

        return VisualVerificationReceipt(
            state=final_state,
            status="ok",
            verified=verified,
            execution_kind=EXECUTION_KIND_HOSTED_JEV,
            model_id=decision_a.answered_model or self.model,
            call_ids=call_ids,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost_usd=estimated_cost_usd,
            latency_ms=latency_ms,
            hosted_jev_available=True,
            order_consistent=order_consistent,
            causal_delta_p=causal_delta_p,
            mad_confidence=mad_confidence,
            bimodal_vetoed=bimodal_vetoed,
            chosen_effect=chosen_fwd,
            chosen_effect_reversed=chosen_rev,
            confidence=p_unmasked,
            p_unmasked=p_unmasked,
            p_masked=p_masked,
            score=score_val,
            error=None,
            raw_answers=answers_a,
        )
