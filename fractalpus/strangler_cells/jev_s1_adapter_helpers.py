"""Extracted cohesive helper functions for ``fractalpus.smartscripts.jev_s1_adapter``.

Pure leaf strangler cell containing:
- Image / asset / HTTP helpers: ``validate_image_bytes``, ``count_asset_refs``,
  ``parse_retry_after``, ``compress_zstd_safe``, ``_sanitize_header_param``,
  ``build_multipart_form_data``
- Black-rect masking helpers: ``mask_black_rects``, ``_mask_image_path_item``,
  ``mask_state_images``
- Drift-flattening & drift-heal helpers: ``_extract_axis_score``,
  ``check_p1_drift_flattening``, ``propose_drift_heal``
"""

from __future__ import annotations

import json
import math
import os
import struct
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

MAX_PAYLOAD_BYTES: int = 32 * 1024 * 1024
MAX_RETRY_AFTER_S: float = 10.0
MAX_ZSTD_WINDOW_LOG: int = 23

_ASSET_REF_KEYS: tuple[str, ...] = ("$ref", "asset_id", "image_ref", "ref")
_IMAGE_PATH_STATE_KEYS: frozenset[str] = frozenset({"image_paths", "reference_images"})
_IMAGE_BYTES_STATE_KEYS: frozenset[str] = frozenset({"image_bytes", "images"})


def validate_image_bytes(data: bytes) -> dict[str, Any]:
    """Validate still PNG or baseline JPEG bytes and return format & dimensions.

    Rejects APNG (``acTL`` chunk) and progressive JPEG (``SOF2`` marker ``0xFF 0xC2``).
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) < 4:
        raise ValueError("image data must be non-empty bytes")
    buf = bytes(data)

    # PNG validation
    if buf.startswith(b"\x89PNG\r\n\x1a\n"):
        pos = 8
        width = 0
        height = 0
        saw_ihdr = False
        while pos + 8 <= len(buf):
            length, chunk_type = struct.unpack(">I4s", buf[pos : pos + 8])
            data_start = pos + 8
            data_end = data_start + length
            crc_end = data_end + 4
            if crc_end > len(buf):
                raise ValueError("Truncated PNG chunk")
            if chunk_type == b"acTL":
                raise ValueError("APNG images are not supported (detected acTL chunk)")
            if chunk_type == b"IHDR":
                if length < 13:
                    raise ValueError("Invalid PNG IHDR chunk length")
                width, height = struct.unpack(">II", buf[data_start : data_start + 8])
                saw_ihdr = True
            if chunk_type == b"IEND":
                break
            pos = crc_end
        if not saw_ihdr or width <= 0 or height <= 0:
            raise ValueError("PNG missing valid IHDR dimensions")
        return {"format": "png", "width": width, "height": height}

    # JPEG validation
    if buf[:2] == b"\xff\xd8":
        pos = 2
        n = len(buf)
        while pos < n:
            if buf[pos] != 0xFF:
                pos += 1
                continue
            while pos < n and buf[pos] == 0xFF:
                pos += 1
            if pos >= n:
                break
            marker = buf[pos]
            pos += 1
            if marker in (0xD9, 0xDA):  # EOI or SOS
                break
            if marker in (0x00, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if pos + 2 > n:
                raise ValueError("Truncated JPEG marker segment")
            seg_len = struct.unpack(">H", buf[pos : pos + 2])[0]
            if seg_len < 2 or pos + seg_len > n:
                raise ValueError("Invalid JPEG marker segment length")
            if marker == 0xC2:
                raise ValueError(
                    "Progressive JPEG (SOF2 marker 0xFF 0xC2) is not supported; use baseline JPEG"
                )
            if marker in (0xC0, 0xC1, 0xC3):  # Baseline / extended sequential / lossless SOF
                if seg_len < 7:
                    raise ValueError("Truncated JPEG SOF header")
                height, width = struct.unpack(">HH", buf[pos + 3 : pos + 7])
                if width <= 0 or height <= 0:
                    raise ValueError("Invalid JPEG dimensions")
                return {"format": "jpeg", "width": width, "height": height}
            pos += seg_len
        raise ValueError("JPEG missing baseline SOF0/SOF1 frame header")

    raise ValueError("Unsupported image format; expected still PNG or baseline JPEG")


def count_asset_refs(
    payload: Any,
    asset_ids: Sequence[str] | None = None,
    *,
    asset_sizes: Mapping[str, int] | None = None,
    max_payload_bytes: int = MAX_PAYLOAD_BYTES,
) -> dict[str, int]:
    """Recursively count asset references and enforce pre-flight byte caps.

    Verifies ``uses_by_ref >= 1`` for every declared id in ``asset_ids``.
    """
    declared: set[str] = {str(a) for a in asset_ids} if asset_ids is not None else set()
    counts: dict[str, int] = {a: 0 for a in declared}
    raw_bytes = 0

    def _norm_ref(val: str) -> str:
        if val.startswith("asset://"):
            return val[len("asset://") :]
        if val.startswith("ref://"):
            return val[len("ref://") :]
        return val

    def _walk(node: Any) -> None:
        nonlocal raw_bytes
        if isinstance(node, (bytes, bytearray)):
            raw_bytes += len(node)
            return
        if isinstance(node, Mapping):
            skip_keys: set[str] = set()
            for rk in _ASSET_REF_KEYS:
                rv = node.get(rk)
                if isinstance(rv, str) and rv:
                    aid = _norm_ref(rv)
                    counts[aid] = counts.get(aid, 0) + 1
                    skip_keys.add(rk)
            for k, v in node.items():
                if k in skip_keys:
                    continue
                _walk(v)
            return
        if isinstance(node, (list, tuple, set)):
            for item in node:
                _walk(item)
            return
        if isinstance(node, str):
            if node.startswith(("asset://", "ref://")):
                aid = _norm_ref(node)
                counts[aid] = counts.get(aid, 0) + 1
            elif declared and node in declared:
                counts[node] = counts.get(node, 0) + 1

    _walk(payload)

    for aid in declared:
        if counts.get(aid, 0) < 1:
            raise ValueError(f"Asset {aid!r} must be referenced at least once (uses_by_ref=0)")

    expanded_bytes = raw_bytes
    if asset_sizes is not None:
        for aid, size in asset_sizes.items():
            expanded_bytes += counts.get(str(aid), 0) * max(0, int(size))
    if raw_bytes > max_payload_bytes:
        raise ValueError(
            f"Raw payload size {raw_bytes} exceeds max_payload_bytes={max_payload_bytes}"
        )
    if expanded_bytes > max_payload_bytes:
        raise ValueError(
            f"Expanded ref payload size {expanded_bytes} exceeds max_payload_bytes={max_payload_bytes}"
        )
    return counts


def parse_retry_after(
    header_value: str | None,
    *,
    cap_s: float = MAX_RETRY_AFTER_S,
) -> float | None:
    """Parse an RFC 7231 ``Retry-After`` header (delta-seconds or HTTP-date)."""
    if header_value is None:
        return None
    text = str(header_value).strip()
    if not text:
        return None
    cap = max(0.0, float(cap_s))
    try:
        secs = float(text)
    except ValueError:
        secs = math.nan
    if math.isfinite(secs):
        return max(0.0, min(cap, secs))
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = (dt - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, min(cap, delta))


def compress_zstd_safe(
    data: bytes,
    *,
    window_log: int = 22,
) -> tuple[bytes, str]:
    """Compress bytes with zstd keeping ``window_log <= 23``.

    Falls back to uncompressed ``identity`` encoding when ``zstandard`` is unavailable.
    """
    if window_log > MAX_ZSTD_WINDOW_LOG:
        raise ValueError(
            f"zstd window_log={window_log} exceeds MAX_ZSTD_WINDOW_LOG={MAX_ZSTD_WINDOW_LOG}"
        )
    if window_log < 1:
        raise ValueError(f"zstd window_log must be >= 1, got {window_log}")
    raw = bytes(data)
    try:
        import zstandard as zstd  # type: ignore[import-not-found]
    except ImportError:
        return raw, "identity"
    params = zstd.ZstdCompressionParameters.from_level(3, window_log=window_log)
    compressor = zstd.ZstdCompressor(compression_params=params)
    return compressor.compress(raw), "zstd"


def _sanitize_header_param(value: str) -> str:
    return value.replace("\r", "").replace("\n", "").replace('"', "")


def build_multipart_form_data(
    json_body: Mapping[str, Any],
    binary_parts: Mapping[str, tuple[str, bytes, str]],
) -> tuple[bytes, str]:
    """Build a raw binary ``multipart/form-data`` payload using stdlib only."""
    boundary = f"----fractalpus-{uuid.uuid4().hex}"
    chunks: list[bytes] = []

    json_bytes = json.dumps(json_body, separators=(",", ":")).encode("utf-8")
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="payload"\r\n'
            f"Content-Type: application/json; charset=utf-8\r\n"
            f"\r\n"
        ).encode()
    )
    chunks.append(json_bytes)
    chunks.append(b"\r\n")

    for field_name, (filename, content, content_type) in binary_parts.items():
        safe_field = _sanitize_header_param(str(field_name))
        safe_file = _sanitize_header_param(str(filename))
        safe_ct = _sanitize_header_param(str(content_type))
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{safe_field}"; filename="{safe_file}"\r\n'
                f"Content-Type: {safe_ct}\r\n"
                f"\r\n"
            ).encode()
        )
        chunks.append(bytes(content))
        chunks.append(b"\r\n")

    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def mask_black_rects(
    image_bytes: bytes,
    mask_rects: Sequence[Any] | None,
    *,
    resolve_helper_fn: Callable[[str], Callable[..., Any] | None],
) -> tuple[bytes, int]:
    """Mask sensitive image rectangles with solid ``#000000`` fill via ``jev_adapter``."""
    if not mask_rects:
        return image_bytes, 0
    fn = resolve_helper_fn("mask_sensitive_image_rects")
    if fn is None:
        return image_bytes, 0
    result = fn(image_bytes, mask_rects)
    if isinstance(result, tuple) and len(result) == 2:
        return result[0], int(result[1])
    if isinstance(result, (bytes, bytearray)):
        return bytes(result), len(mask_rects)
    return image_bytes, 0


def _mask_image_path_item(
    item: Any,
    mask_rects: Sequence[Any],
    *,
    mask_fn: Callable[[bytes, Sequence[Any] | None], tuple[bytes, int]],
) -> tuple[Any, int]:
    if isinstance(item, (bytes, bytearray)):
        return mask_fn(bytes(item), mask_rects)
    if isinstance(item, (str, Path)):
        p = Path(item)
        try:
            if p.is_file():
                raw = p.read_bytes()
                masked, count = mask_fn(raw, mask_rects)
                if count > 0:
                    suffix = p.suffix or ".png"
                    fd, tmp_name = tempfile.mkstemp(prefix="jev_masked_", suffix=suffix)
                    try:
                        os.write(fd, masked)
                    finally:
                        os.close(fd)
                    return (Path(tmp_name) if isinstance(item, Path) else tmp_name), count
        except OSError:
            pass
    return item, 0


def mask_state_images(
    state: Any,
    mask_rects: Sequence[Any] | None,
    *,
    mask_fn: Callable[[bytes, Sequence[Any] | None], tuple[bytes, int]],
) -> tuple[Any, int]:
    """Uniformly apply Bucket-A black-rect masking across raw bytes and dict states.

    Covers ``image_paths``, ``reference_images``, ``image_bytes``, ``images``, and
    nested dicts/lists so dict states never bypass black-rect redaction.
    """
    if not mask_rects:
        return state, 0

    def _walk(node: Any) -> tuple[Any, int]:
        if isinstance(node, (bytes, bytearray)):
            return mask_fn(bytes(node), mask_rects)
        if isinstance(node, Mapping):
            total = 0
            out: dict[Any, Any] = {}
            for k, v in node.items():
                key_str = str(k)
                if key_str in _IMAGE_PATH_STATE_KEYS or key_str in _IMAGE_BYTES_STATE_KEYS:
                    if isinstance(v, (list, tuple)):
                        items: list[Any] = []
                        for elem in v:
                            m_elem, cnt = _mask_image_path_item(elem, mask_rects, mask_fn=mask_fn)
                            items.append(m_elem)
                            total += cnt
                        out[k] = tuple(items) if isinstance(v, tuple) else items
                    else:
                        m_val, cnt = _mask_image_path_item(v, mask_rects, mask_fn=mask_fn)
                        out[k] = m_val
                        total += cnt
                else:
                    m_val, cnt = _walk(v)
                    out[k] = m_val
                    total += cnt
            return out, total
        if isinstance(node, list):
            total = 0
            out_list: list[Any] = []
            for elem in node:
                m_elem, cnt = _walk(elem)
                out_list.append(m_elem)
                total += cnt
            return out_list, total
        if isinstance(node, tuple):
            total = 0
            out_tuple: list[Any] = []
            for elem in node:
                m_elem, cnt = _walk(elem)
                out_tuple.append(m_elem)
                total += cnt
            return tuple(out_tuple), total
        return node, 0

    return _walk(state)


def _extract_axis_score(entry: Any) -> float | None:
    """Extract a finite float probability/score from a noul/score answer entry."""
    if isinstance(entry, (int, float)) and not isinstance(entry, bool):
        return float(entry)
    if isinstance(entry, str):
        try:
            return float(entry)
        except ValueError:
            return None
    if isinstance(entry, Mapping):
        for key in ("noul", "score", "probability", "p", "value"):
            val = entry.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
            if isinstance(val, str):
                try:
                    return float(val)
                except ValueError:
                    continue
    return None


def check_p1_drift_flattening(
    payload: Mapping[str, Any] | str,
    *,
    drift_axes: tuple[str, ...],
    drift_instructions: Mapping[str, str],
    ask_s1_pack_fn: Callable[..., Any],
    model: str,
    ask_pack_fn: Callable[..., Any] | None = None,
    emit_receipt: bool = True,
    carry_passages_verbatim: bool = True,
    brief_text: str = "",
    path: str = "<memory>",
    python_sources: Mapping[str, str] | Sequence[Path | str] | None = None,
    timeout_s: float | None = None,
    deadline_monotonic: float | None = None,
    budget_ledger: Any = None,
    observers: Sequence[Callable[[Any], Any]] = (),
    **kwargs: Any,
) -> dict[str, Any]:
    """Check P1 drift-flattening across the 7 ``evaluate_intent_expansion`` axes."""
    from fractalpus.anti_sandbag_auditor import evaluate_intent_expansion

    structural = evaluate_intent_expansion(
        payload,
        brief_text=brief_text,
        path=path,
        python_sources=python_sources,
    )
    questions = [
        {
            "id": axis,
            "type": "noul",
            "instructions": drift_instructions.get(
                axis,
                f"Evaluate whether the artifact satisfies axis '{axis}'.",
            ),
        }
        for axis in drift_axes
    ]
    state = payload if isinstance(payload, Mapping) else {"text": str(payload)}
    decision = ask_s1_pack_fn(
        state,
        questions,
        model=model,
        caller_scope="fractalpus.smartscripts.s1.p1_drift",
        emit_receipt=emit_receipt,
        timeout_s=timeout_s,
        deadline_monotonic=deadline_monotonic,
        budget_ledger=budget_ledger,
        observers=observers,
        ask_pack_fn=ask_pack_fn,
        **kwargs,
    )

    axis_scores: dict[str, float] = {}
    if isinstance(decision.answer, Mapping):
        raw_answers = decision.answer.get("answers", decision.answer)
        if isinstance(raw_answers, Mapping):
            for axis in drift_axes:
                extracted = _extract_axis_score(raw_answers.get(axis))
                if extracted is not None:
                    axis_scores[axis] = extracted
    max_score = max(axis_scores.values()) if axis_scores else 0.0

    return {
        "axes": list(drift_axes),
        "axis_scores": axis_scores,
        "max_score": max_score,
        "aggregation": "max",
        "carryPassagesVerbatim": bool(carry_passages_verbatim),
        "structural_eval": structural,
        "decision": decision,
        "tri_state": decision.tri_state,
        "status": decision.status,
    }


def propose_drift_heal(
    payload: Mapping[str, Any] | str,
    *,
    modality: str,
    step_index: int,
    drift_kind: str,
    drift_reason: str,
    ask_s1_pack_fn: Callable[..., Any],
    model: str,
    image_input: Any = None,
    target_query: str | None = None,
    pyramid: Any = None,
    ask_pack_fn: Callable[..., Any] | None = None,
    emit_receipt: bool = True,
    timeout_s: float | None = None,
    deadline_monotonic: float | None = None,
    budget_ledger: Any = None,
    observers: Sequence[Callable[[Any], Any]] = (),
    **kwargs: Any,
) -> dict[str, Any]:
    """Propose a drift-heal patch using allowed wire types and optional visual grounding."""
    visual_grounding: Any = None
    if image_input is not None and target_query is not None and pyramid is not None:
        visual_grounding = pyramid.find_target(image_input, target_query)

    questions = [
        {
            "id": "heal_strategy",
            "type": "choice",
            "instructions": (
                f"Select the best heal strategy for {modality} step {step_index} "
                f"drift ({drift_kind}): {drift_reason}"
            ),
            "criteria": {
                "reanchor": "Re-anchor the target selector/coordinates to the relocated element and retry.",
                "retry": "Retry the same step unchanged (transient timing or focus issue).",
                "escalate": "Escalate to a higher-level reasoning agent because drift is ambiguous or structural.",
                "skip": "Skip this step safely if it is optional or already satisfied.",
            },
        },
        {
            "id": "heal_confidence",
            "type": "score",
            "instructions": "Score confidence that the proposed anchor heal resolves the drift.",
            "criteria": [
                "0: Very low confidence; drift cause is unknown or unrecoverable without escalation.",
                "1: Low confidence; speculative heal likely to fail.",
                "2: Moderate confidence; plausible heal that should be verified.",
                "3: High confidence; clear root cause and reliable anchor patch.",
                "4: Very high confidence; deterministic relocated target match.",
            ],
        },
    ]
    decision = ask_s1_pack_fn(
        {
            "payload": payload,
            "modality": modality,
            "step_index": step_index,
            "drift_kind": drift_kind,
            "drift_reason": drift_reason,
            "visual_grounding": visual_grounding,
        },
        questions,
        model=model,
        caller_scope="fractalpus.smartscripts.s1.drift_heal",
        emit_receipt=emit_receipt,
        timeout_s=timeout_s,
        deadline_monotonic=deadline_monotonic,
        budget_ledger=budget_ledger,
        observers=observers,
        ask_pack_fn=ask_pack_fn,
        **kwargs,
    )

    resolved = decision.status == "ok" and decision.tri_state == "act"
    anchor_patch = decision.answer if isinstance(decision.answer, Mapping) else {"raw": decision.answer}
    return {
        "resolved": resolved,
        "anchor_patch": anchor_patch,
        "input_tokens": decision.input_tokens,
        "output_tokens": decision.output_tokens,
        "latency_ms": decision.latency_ms,
        "call_id": decision.call_id,
        "model_id": decision.answered_model or model,
        "tri_state": decision.tri_state,
        "status": decision.status,
        "reason": decision.skipped_reason or drift_reason,
        "visual_grounding": visual_grounding,
    }
