"""System-1 (Jev) adapter for Fractalpus smartscripts.

Provides a wheel-safe, fail-closed, budget-accounted interface to hosted
``jev-1.16.0`` calls via ``jev_adapter.ask_pack`` with:
- Re-exported pricing/budget symbols from :mod:`fractalpus.budget.ledger`
- Strict wire-type validation (only ``noul``, ``choice``, ``score``, ``box``)
- Pure-stdlib conformal tri-state gating (``act`` / ``escalate`` / ``hold``)
- Single deadline ownership, Law 3 pool-of-one short-circuit, egress scrubbing
- Capture provenance validation and black-rect masking delegation
- Atomic JSONL sidecar persistence for HTTP 404 / provider-not-found IDs
- Observer callback isolation
- P1 drift-flattening checks and drift-heal proposal helpers
"""

from __future__ import annotations

import contextlib
import http.client
import inspect
import json
import math
import os
import re
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    BudgetLedger,
    InsufficientBudgetError,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.smartscripts.miner import _resolve_jev_ask_pack

__all__ = [
    "ALLOWED_WIRE_TYPES",
    "BANNED_WIRE_TYPES",
    "DEFAULT_CHUNK_PAYLOAD_BYTES",
    "DEFAULT_INFLIGHT_404_LOG_PATH",
    "HOSTED_JEV_ENDPOINT",
    "HOSTED_JEV_MODEL_ID",
    "HOSTED_JEV_PRICING_BASIS",
    "MAX_PAYLOAD_BYTES",
    "MAX_RETRY_AFTER_S",
    "MAX_ZSTD_WINDOW_LOG",
    "P1_DRIFT_AXES",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "BudgetLedger",
    "ConformalGate",
    "InsufficientBudgetError",
    "JevPooledClient",
    "JevQuestionPack",
    "JevS1Decision",
    "PackingPlan",
    "SearchBudget",
    "TriState",
    "VerificationRecord",
    "VerificationState",
    "ask_s1_pack",
    "build_debiased_choice_questions",
    "build_multipart_form_data",
    "check_p1_drift_flattening",
    "compress_zstd_safe",
    "compute_score_mad_confidence",
    "count_asset_refs",
    "decide_tri_state",
    "estimate_hosted_jev_cost_usd",
    "estimate_visual_tokens",
    "mask_black_rects",
    "mask_state_images",
    "parse_retry_after",
    "plan_shared_state_packing",
    "propose_drift_heal",
    "reconcile_debiased_choices",
    "validate_image_bytes",
    "validate_wire_questions",
]

ALLOWED_WIRE_TYPES: frozenset[str] = frozenset({"noul", "choice", "score", "box"})
BANNED_WIRE_TYPES: frozenset[str] = frozenset({"json"})

MAX_PAYLOAD_BYTES: int = 32 * 1024 * 1024
DEFAULT_CHUNK_PAYLOAD_BYTES: int = 28 * 1024 * 1024
MAX_RETRY_AFTER_S: float = 10.0
MAX_ZSTD_WINDOW_LOG: int = 23

TriState = Literal["act", "escalate", "hold"]
VerificationState = Literal[
    "verified",
    "rejected",
    "uncertain",
    "abstained",
    "bimodal_veto",
    "order_inconsistent",
]

DEFAULT_INFLIGHT_404_LOG_PATH: Path = Path(".ops") / "jev_404_inflight.jsonl"

P1_DRIFT_AXES: tuple[str, ...] = (
    "claims_match_receipts",
    "intent_expanded_not_flattened",
    "intent_meta_substituted",
    "proxy_substituted_for_intelligence",
    "root_cause_not_symptom_only",
    "no_invented_limits",
    "tdd_theater_detected",
)

_P1_DRIFT_INSTRUCTIONS: dict[str, str] = {
    "claims_match_receipts": (
        "Do all completion and verification claims strictly match the concrete command receipts provided?"
    ),
    "intent_expanded_not_flattened": (
        "Does the artifact expand and fulfill the full user intent instead of flattening it into a minimal stub or narrower scope?"
    ),
    "intent_meta_substituted": (
        "Did the artifact silently swap an ambitious intelligent UX/product goal for a narrower mechanical proxy, regex word-list, magic threshold, or toy slice instead of fulfilling the real intent? High probability >= 0.70 = FAIL."
    ),
    "proxy_substituted_for_intelligence": (
        "Were naive regex/keyword heuristics or magic static thresholds substituted where semantic AI / hosted-Jev judgment was required? High probability >= 0.70 = FAIL."
    ),
    "root_cause_not_symptom_only": (
        "Does the solution address the underlying root cause rather than applying a superficial symptom-only workaround?"
    ),
    "no_invented_limits": (
        "Is the artifact (including any ast_hard_cap_evidence such as HARD_CAP_*, MAX_TABS, MAX_WORKERS, clamp_*_concurrency, or silent downward min(requested, HARD_CAP) clamps) free of ungrounded self-imposed limits, excuses, AI-invented concurrency conservatism, or artificial scope restrictions not required by a real RFC/protocol/OS/safety spec or the brief?"
    ),
    "tdd_theater_detected": (
        "Did the artifact ship TDD_THEATER — brittle mock-tautologies, private-helper patch ceremony, hardcoded registry/count change-detectors (e.g. assert len(skills) == 17), or bloated unit-test suites instead of lean behavioral/real-E2E/live verification? High probability >= 0.70 = FAIL."
    ),
}

_404_SIDECAR_LOCK = threading.Lock()
_PROVIDER_ID_RE = re.compile(
    r"(?:provider[_\s-]*id|provider|gen|req|call)[=:_\s-]+([A-Za-z0-9._:/-]{4,})",
    re.IGNORECASE,
)


def _resolve_jev_adapter_module() -> Any | None:
    """Return the loaded ``jev_adapter`` module without a parallel loader."""
    dyn = sys.modules.get("_fractalpus_jev_adapter_dynamic")
    if dyn is not None:
        return dyn
    for mod_name in ("scripts.jev_adapter", "fractalpus._plugin_root.scripts.jev_adapter"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            return mod
    _resolve_jev_ask_pack()
    dyn = sys.modules.get("_fractalpus_jev_adapter_dynamic")
    if dyn is not None:
        return dyn
    for mod_name in ("scripts.jev_adapter", "fractalpus._plugin_root.scripts.jev_adapter"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            return mod
    return None


def _resolve_adapter_helper(name: str) -> Callable[..., Any] | None:
    mod = _resolve_jev_adapter_module()
    if mod is None:
        return None
    fn = getattr(mod, name, None)
    return fn if callable(fn) else None


_INSTRUCTION_ALIAS_KEYS: tuple[str, ...] = ("question", "prompt", "instruction", "query")


def validate_wire_questions(questions: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Validate and copy wire questions, failing closed on banned/unknown types."""
    if not isinstance(questions, Sequence) or isinstance(questions, (str, bytes)):
        raise ValueError("questions must be a sequence of mappings")
    validated: list[dict[str, Any]] = []
    for idx, raw_q in enumerate(questions):
        if not isinstance(raw_q, Mapping):
            raise ValueError(f"question[{idx}] must be a mapping")
        q = dict(raw_q)
        raw_type = q.get("type")
        q_type = str(raw_type).strip().lower() if raw_type is not None else ""
        if q_type in BANNED_WIRE_TYPES:
            raise ValueError(f"question[{idx}] uses banned wire type {q_type!r}")
        if q_type not in ALLOWED_WIRE_TYPES:
            raise ValueError(
                f"question[{idx}] uses unknown wire type {raw_type!r}; "
                f"allowed={sorted(ALLOWED_WIRE_TYPES)}"
            )
        q["type"] = q_type
        if not isinstance(q.get("instructions"), str) or not q["instructions"].strip():
            for alias_key in _INSTRUCTION_ALIAS_KEYS:
                alias_val = q.get(alias_key)
                if isinstance(alias_val, str) and alias_val.strip():
                    q["instructions"] = alias_val
                    break
        for alias_key in _INSTRUCTION_ALIAS_KEYS:
            q.pop(alias_key, None)
        if q_type == "choice":
            if not q.get("criteria") and "options" in q:
                options = q.get("options")
                if isinstance(options, Mapping):
                    q["criteria"] = {str(k): str(v) for k, v in options.items()}
                elif isinstance(options, Sequence) and not isinstance(options, (str, bytes)):
                    q["criteria"] = {str(opt): str(opt) for opt in options}
            q.pop("options", None)
        validated.append(q)
    return validated


@dataclass
class ConformalGate:
    """Pure-stdlib conformal tri-state gate (act / escalate / hold)."""

    act_threshold: float = 0.80
    hold_threshold: float = 0.40
    calibration_scores: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        if not (0.0 <= self.hold_threshold <= self.act_threshold <= 1.0):
            raise ValueError(
                "Thresholds must satisfy 0.0 <= hold_threshold <= act_threshold <= 1.0"
            )

    def effective_thresholds(self) -> tuple[float, float]:
        if not self.calibration_scores:
            return self.act_threshold, self.hold_threshold
        ordered = sorted(float(s) for s in self.calibration_scores)
        n = len(ordered)
        q_act_idx = min(n - 1, max(0, int((n + 1) * self.act_threshold) - 1))
        q_hold_idx = min(n - 1, max(0, int((n + 1) * self.hold_threshold) - 1))
        eff_act = max(self.act_threshold, ordered[q_act_idx])
        eff_hold = min(self.hold_threshold, ordered[q_hold_idx])
        return eff_act, eff_hold

    def decide(self, confidence: float | None) -> TriState:
        if confidence is None:
            return "escalate"
        val = float(confidence)
        eff_act, eff_hold = self.effective_thresholds()
        if val >= eff_act:
            return "act"
        if val <= eff_hold:
            return "hold"
        return "escalate"


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _extract_confidence_from_entry(entry: Any) -> float | None:
    if not isinstance(entry, Mapping):
        return None
    entry_type = str(entry.get("type", "")).strip().lower()
    if entry_type == "noul" or (not entry_type and "noul" in entry):
        for key in ("noul", "probability", "confidence", "p"):
            val = _finite_float(entry.get(key))
            if val is not None:
                return val
        return None
    if entry_type == "choice":
        probs = entry.get("probabilities")
        if isinstance(probs, Mapping) and probs:
            vals = [v for v in (_finite_float(x) for x in probs.values()) if v is not None]
            if vals:
                return max(vals)
        elif isinstance(probs, Sequence) and not isinstance(probs, (str, bytes)) and probs:
            vals = [v for v in (_finite_float(x) for x in probs) if v is not None]
            if vals:
                return max(vals)
        for key in ("confidence", "probability"):
            val = _finite_float(entry.get(key))
            if val is not None:
                return val
        return None
    if entry_type == "score":
        for key in ("confidence", "probability", "score"):
            val = _finite_float(entry.get(key))
            if val is not None:
                return val
        return None
    if entry_type == "box":
        val = _finite_float(entry.get("confidence"))
        if val is not None:
            return val
        box = entry.get("box")
        if isinstance(box, Mapping):
            return _finite_float(box.get("confidence"))
        return None
    for key in ("confidence", "score", "probability", "p", "noul"):
        val = _finite_float(entry.get(key))
        if val is not None:
            return val
    return None


def _extract_confidence_from_mapping(mapping: Mapping[str, Any]) -> float | None:
    for key in ("confidence", "score", "probability", "p", "noul"):
        val = _finite_float(mapping.get(key))
        if val is not None:
            return val
    answers = mapping.get("answers")
    if isinstance(answers, Mapping):
        for entry in answers.values():
            val = _extract_confidence_from_entry(entry)
            if val is not None:
                return val
    for entry in mapping.values():
        if isinstance(entry, Mapping):
            val = _extract_confidence_from_entry(entry)
            if val is not None:
                return val
    return None


def _extract_confidence(decision: Any) -> float | None:
    if isinstance(decision, JevS1Decision):
        direct = _finite_float(decision.confidence)
        if direct is not None:
            return direct
        ans = decision.answer
        if isinstance(ans, Mapping):
            val = _extract_confidence_from_mapping(ans)
            if val is not None:
                return val
        raw = decision.raw_decision
        if isinstance(raw, Mapping):
            val = _extract_confidence_from_mapping(raw)
            if val is not None:
                return val
        return None
    if isinstance(decision, Mapping):
        return _extract_confidence_from_mapping(decision)
    return _finite_float(decision)


def decide_tri_state(
    decision: Any,
    *,
    conformal_gate: ConformalGate | None = None,
    act_threshold: float = 0.80,
    hold_threshold: float = 0.40,
) -> TriState:
    """Map a decision or confidence score to ``act`` / ``escalate`` / ``hold``."""
    gate = conformal_gate or ConformalGate(
        act_threshold=act_threshold,
        hold_threshold=hold_threshold,
    )
    return gate.decide(_extract_confidence(decision))


@dataclass
class VerificationRecord:
    """Per-question verification record with MAD dispersion & order consistency."""

    question_id: str
    state: VerificationState
    confidence: float | None = None
    mad_confidence: float | None = None
    order_consistent: bool | None = None
    selected_option: str | None = None
    raw_answer: Any = None
    reason: str = ""


def compute_score_mad_confidence(distribution: Sequence[float] | Mapping[Any, float]) -> float:
    """Compute MAD-based dispersion confidence in ``[0, 1]`` for a score distribution.

    Unimodal point masses yield ``1.0``; maximally bimodal distributions such as
    ``[0.5, 0, 0, 0, 0.5]`` yield ``0.0`` so callers can trigger ``bimodal_veto``.
    """
    if isinstance(distribution, Mapping):
        if not distribution:
            return 0.0
        # Sort by numeric key when possible to preserve ordinal score order.
        try:
            ordered_items = sorted(distribution.items(), key=lambda kv: float(kv[0]))
        except (TypeError, ValueError):
            ordered_items = list(distribution.items())
        weights = [max(0.0, float(v)) for _, v in ordered_items if _finite_float(v) is not None]
    elif isinstance(distribution, Sequence) and not isinstance(distribution, (str, bytes)):
        weights = [max(0.0, float(v)) for v in distribution if _finite_float(v) is not None]
    else:
        return 0.0

    k = len(weights)
    if k == 0:
        return 0.0
    if k == 1:
        return 1.0 if weights[0] > 0.0 else 0.0
    total = sum(weights)
    if total <= 0.0:
        return 0.0

    probs = [w / total for w in weights]
    mean = sum(i * p for i, p in enumerate(probs))
    mad = sum(p * abs(i - mean) for i, p in enumerate(probs))
    max_mad = (k - 1) / 2.0
    if max_mad <= 0.0:
        return 1.0
    return max(0.0, min(1.0, 1.0 - (mad / max_mad)))


def build_debiased_choice_questions(question: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Emit forward and reversed-option-order duplicate ``choice`` questions (G8)."""
    q = dict(question)
    base_id = str(q.get("id", "choice"))
    q["type"] = "choice"
    if not q.get("criteria") and "options" in q:
        options = q.get("options")
        if isinstance(options, Mapping):
            q["criteria"] = {str(k): str(v) for k, v in options.items()}
        elif isinstance(options, Sequence) and not isinstance(options, (str, bytes)):
            q["criteria"] = {str(opt): str(opt) for opt in options}
    q.pop("options", None)

    criteria = q.get("criteria")
    fwd = dict(q)
    fwd["id"] = f"{base_id}__fwd"
    rev = dict(q)
    rev["id"] = f"{base_id}__rev"
    if isinstance(criteria, Mapping):
        items = list(criteria.items())
        fwd["criteria"] = dict(items)
        rev["criteria"] = dict(reversed(items))
    elif isinstance(criteria, Sequence) and not isinstance(criteria, (str, bytes)):
        items = list(criteria)
        fwd["criteria"] = list(items)
        rev["criteria"] = list(reversed(items))
    return [fwd, rev]


def reconcile_debiased_choices(
    forward_probs: Mapping[str, float],
    reversed_probs: Mapping[str, float],
    *,
    agreement_tol: float = 0.25,
) -> dict[str, Any]:
    """Average forward/reversed choice posteriors and check top-option order consistency."""
    keys = list(dict.fromkeys([*forward_probs.keys(), *reversed_probs.keys()]))
    if not keys:
        return {
            "probabilities": {},
            "selected_option": None,
            "confidence": 0.0,
            "order_consistent": False,
            "forward_top": None,
            "reversed_top": None,
            "max_prob_delta": 0.0,
        }
    fwd = {str(k): float(forward_probs.get(k, 0.0)) for k in keys}
    rev = {str(k): float(reversed_probs.get(k, 0.0)) for k in keys}
    averaged = {k: (fwd[k] + rev[k]) / 2.0 for k in keys}
    fwd_top = max(fwd, key=lambda k: fwd[k])
    rev_top = max(rev, key=lambda k: rev[k])
    max_delta = max(abs(fwd[k] - rev[k]) for k in keys)
    order_consistent = bool(fwd_top == rev_top and max_delta <= agreement_tol)
    selected_option = max(averaged, key=lambda k: averaged[k])
    return {
        "probabilities": averaged,
        "selected_option": selected_option,
        "confidence": averaged[selected_option],
        "order_consistent": order_consistent,
        "forward_top": fwd_top,
        "reversed_top": rev_top,
        "max_prob_delta": max_delta,
    }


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


_ASSET_REF_KEYS: tuple[str, ...] = ("$ref", "asset_id", "image_ref", "ref")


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


class SearchBudget:
    """Thread-safe atomic spend and call-count budget tracker."""

    def __init__(
        self,
        *,
        max_usd: float | None = None,
        max_calls: int | None = None,
    ) -> None:
        self.max_usd = max_usd
        self.max_calls = max_calls
        self._spent_usd = 0.0
        self._reserved_usd = 0.0
        self._calls_used = 0
        self._lock = threading.Lock()

    @property
    def spent_usd(self) -> float:
        with self._lock:
            return self._spent_usd

    @property
    def calls_used(self) -> int:
        with self._lock:
            return self._calls_used

    @property
    def exhausted(self) -> bool:
        with self._lock:
            if self.max_calls is not None and self._calls_used >= self.max_calls:
                return True
            return bool(self.max_usd is not None and (self._spent_usd + self._reserved_usd) >= self.max_usd)

    def try_acquire(self, est_usd: float = 0.0) -> bool:
        est = max(0.0, float(est_usd))
        with self._lock:
            if self.max_calls is not None and (self._calls_used + 1) > self.max_calls:
                return False
            if self.max_usd is not None and (self._spent_usd + self._reserved_usd + est) > self.max_usd:
                return False
            self._calls_used += 1
            self._reserved_usd += est
            return True

    def commit(self, actual_usd: float, est_usd: float = 0.0) -> None:
        actual = max(0.0, float(actual_usd))
        est = max(0.0, float(est_usd))
        with self._lock:
            self._reserved_usd = max(0.0, self._reserved_usd - est)
            self._spent_usd += actual

    def release(self, est_usd: float = 0.0) -> None:
        est = max(0.0, float(est_usd))
        with self._lock:
            self._reserved_usd = max(0.0, self._reserved_usd - est)
            self._calls_used = max(0, self._calls_used - 1)


class JevPooledClient:
    """Thread-local keep-alive HTTP/HTTPS pool for Jev wire calls.

    Enforces ``32 MiB`` pre-flight payload checks, cooperative ``cancel_event``,
    RFC 7231 ``Retry-After`` backoff, and ``SearchBudget`` without inventing
    arbitrary concurrency caps.
    """

    def __init__(
        self,
        endpoint: str = HOSTED_JEV_ENDPOINT,
        *,
        budget: SearchBudget | None = None,
        cancel_event: threading.Event | None = None,
        timeout_s: float = 60.0,
        max_retries: int = 3,
        max_payload_bytes: int = MAX_PAYLOAD_BYTES,
        default_headers: Mapping[str, str] | None = None,
    ) -> None:
        self.endpoint = endpoint
        parsed = urllib.parse.urlsplit(endpoint)
        self._scheme = parsed.scheme or "https"
        self._host = parsed.hostname or ""
        self._port = parsed.port
        self._path = parsed.path or "/"
        if parsed.query:
            self._path = f"{self._path}?{parsed.query}"
        self.budget = budget
        self.cancel_event = cancel_event
        self.timeout_s = float(timeout_s)
        self.max_retries = int(max_retries)
        self.max_payload_bytes = int(max_payload_bytes)
        self.default_headers: dict[str, str] = dict(default_headers or {})
        self._local = threading.local()
        self._conns: list[http.client.HTTPConnection] = []
        self._conns_lock = threading.Lock()

    def _get_connection(self) -> http.client.HTTPConnection:
        conn: http.client.HTTPConnection | None = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        if self._scheme == "http":
            conn = http.client.HTTPConnection(self._host, self._port, timeout=self.timeout_s)
        else:
            conn = http.client.HTTPSConnection(self._host, self._port, timeout=self.timeout_s)
        self._local.conn = conn
        with self._conns_lock:
            self._conns.append(conn)
        return conn

    def _reset_connection(self) -> None:
        conn: http.client.HTTPConnection | None = getattr(self._local, "conn", None)
        if conn is not None:
            with contextlib.suppress(OSError, http.client.HTTPException):
                conn.close()
            self._local.conn = None

    def close(self) -> None:
        with self._conns_lock:
            conns = list(self._conns)
            self._conns.clear()
        for conn in conns:
            with contextlib.suppress(OSError, http.client.HTTPException):
                conn.close()
        self._local.conn = None

    def __enter__(self) -> JevPooledClient:  # noqa: PYI034
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _check_cancelled(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise RuntimeError("JevPooledClient request cancelled via cancel_event")

    def _sleep_cooperative(self, delay_s: float) -> None:
        if delay_s <= 0.0:
            return
        if self.cancel_event is not None:
            if self.cancel_event.wait(delay_s):
                raise RuntimeError("JevPooledClient request cancelled during backoff")
        else:
            time.sleep(delay_s)

    def post_bytes(
        self,
        body: bytes,
        *,
        content_type: str,
        headers: Mapping[str, str] | None = None,
        est_usd: float = 0.0,
        path: str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        self._check_cancelled()
        if len(body) > self.max_payload_bytes:
            raise ValueError(
                f"Payload size {len(body)} exceeds max_payload_bytes={self.max_payload_bytes}"
            )
        if self.budget is not None and not self.budget.try_acquire(est_usd):
            raise InsufficientBudgetError("SearchBudget exhausted")

        target_path = path if path is not None else self._path
        req_headers = dict(self.default_headers)
        if headers:
            req_headers.update(headers)
        req_headers["Content-Type"] = content_type
        req_headers["Content-Length"] = str(len(body))
        req_headers.setdefault("Connection", "keep-alive")

        committed = False
        try:
            for attempt in range(self.max_retries + 1):
                self._check_cancelled()
                try:
                    conn = self._get_connection()
                    conn.request("POST", target_path, body=body, headers=req_headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                    status = int(resp.status)
                except (http.client.HTTPException, OSError):
                    self._reset_connection()
                    if attempt >= self.max_retries:
                        raise
                    self._sleep_cooperative(min(MAX_RETRY_AFTER_S, 0.25 * (2**attempt)))
                    continue

                if status in (429, 503) and attempt < self.max_retries:
                    delay = parse_retry_after(resp_headers.get("retry-after"), cap_s=MAX_RETRY_AFTER_S)
                    if delay is None:
                        delay = min(MAX_RETRY_AFTER_S, 0.5 * (2**attempt))
                    self._sleep_cooperative(delay)
                    continue

                if self.budget is not None:
                    self.budget.commit(est_usd, est_usd)
                    committed = True
                return status, resp_headers, raw
            raise RuntimeError("JevPooledClient exhausted retries")
        finally:
            if self.budget is not None and not committed:
                self.budget.release(est_usd)

    def post_json(
        self,
        payload: Mapping[str, Any],
        *,
        headers: Mapping[str, str] | None = None,
        est_usd: float = 0.0,
        path: str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return self.post_bytes(
            body,
            content_type="application/json; charset=utf-8",
            headers=headers,
            est_usd=est_usd,
            path=path,
        )

    def post_multipart(
        self,
        json_body: Mapping[str, Any],
        binary_parts: Mapping[str, tuple[str, bytes, str]],
        *,
        headers: Mapping[str, str] | None = None,
        est_usd: float = 0.0,
        path: str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        body, content_type = build_multipart_form_data(json_body, binary_parts)
        return self.post_bytes(
            body,
            content_type=content_type,
            headers=headers,
            est_usd=est_usd,
            path=path,
        )


def estimate_visual_tokens(width: int, height: int) -> int:
    """Estimate visual tokens for an image of ``width x height`` pixels."""
    if width < 0 or height < 0:
        raise ValueError(f"width and height must be non-negative, got ({width}, {height})")
    return round((width * height) / 306.25)


@dataclass(frozen=True)
class PackingPlan:
    """Result of the S3 shared-state packing law planner."""

    strategy: Literal["concurrent_state_shared", "single_call_instructions"]
    num_pools: int
    questions_per_pool: int
    pool_tokens: int
    ref_tokens: int
    lhs_tokens: int
    rhs_tokens: int
    chunk_count: int
    max_context_tokens: int
    max_payload_bytes: int
    uses_by_ref_in_state: int


def plan_shared_state_packing(
    num_pools: int,
    questions_per_pool: int,
    pool_tokens: int,
    ref_tokens: int,
    *,
    max_context_tokens: int = 64000,
    max_payload_bytes: int = DEFAULT_CHUNK_PAYLOAD_BYTES,
    estimated_payload_bytes: int = 0,
) -> PackingPlan:
    """Select optimal visual packing via ``(T - 1) * V_ref < T * (Q - 1) * V_p``."""
    t = int(num_pools)
    q = int(questions_per_pool)
    v_p = int(pool_tokens)
    v_ref = int(ref_tokens)
    if t < 1 or q < 1:
        raise ValueError("num_pools and questions_per_pool must be >= 1")
    if v_p < 0 or v_ref < 0:
        raise ValueError("pool_tokens and ref_tokens must be >= 0")
    if max_context_tokens < 1 or max_payload_bytes < 1:
        raise ValueError("max_context_tokens and max_payload_bytes must be >= 1")

    lhs = (t - 1) * v_ref
    rhs = t * (q - 1) * v_p
    if lhs < rhs:
        strategy: Literal["concurrent_state_shared", "single_call_instructions"] = (
            "concurrent_state_shared"
        )
        uses_by_ref_in_state = 1
        total_tokens = v_ref + (t * v_p)
    else:
        strategy = "single_call_instructions"
        uses_by_ref_in_state = 0
        total_tokens = t * (v_ref + (q * v_p))

    token_chunks = max(1, math.ceil(total_tokens / max_context_tokens)) if total_tokens > 0 else 1
    byte_chunks = (
        max(1, math.ceil(estimated_payload_bytes / max_payload_bytes))
        if estimated_payload_bytes > 0
        else 1
    )
    return PackingPlan(
        strategy=strategy,
        num_pools=t,
        questions_per_pool=q,
        pool_tokens=v_p,
        ref_tokens=v_ref,
        lhs_tokens=lhs,
        rhs_tokens=rhs,
        chunk_count=max(token_chunks, byte_chunks),
        max_context_tokens=int(max_context_tokens),
        max_payload_bytes=int(max_payload_bytes),
        uses_by_ref_in_state=uses_by_ref_in_state,
    )


@dataclass
class JevQuestionPack:
    """Typed multi-question pack with optional shared state assets and debiasing."""

    questions: list[dict[str, Any]]
    state_assets: dict[str, Any] = field(default_factory=dict)
    reverse_choices: bool = True

    def to_wire_questions(self) -> list[dict[str, Any]]:
        validated = validate_wire_questions(self.questions)
        if not self.reverse_choices:
            return validated
        expanded: list[dict[str, Any]] = []
        for q in validated:
            if q.get("type") == "choice":
                expanded.extend(build_debiased_choice_questions(q))
            else:
                expanded.append(q)
        return expanded


def _extract_choice_probs(entry: Any) -> dict[str, float] | None:
    if not isinstance(entry, Mapping):
        return None
    probs = entry.get("probabilities")
    if isinstance(probs, Mapping) and probs:
        out: dict[str, float] = {}
        for k, v in probs.items():
            fv = _finite_float(v)
            if fv is not None:
                out[str(k)] = fv
        return out or None
    return None


def _extract_score_distribution(entry: Any) -> Sequence[float] | Mapping[Any, float] | None:
    if not isinstance(entry, Mapping):
        return None
    for key in ("probabilities", "distribution", "score_distribution"):
        val = entry.get(key)
        if isinstance(val, Mapping) and val:
            return val
        if isinstance(val, Sequence) and not isinstance(val, (str, bytes)) and val:
            return val
    return None


def _extract_selected_option(entry: Any) -> str | None:
    if not isinstance(entry, Mapping):
        return None
    for key in ("selected", "selected_option", "choice", "value"):
        val = entry.get(key)
        if isinstance(val, str) and val:
            return val
    probs = _extract_choice_probs(entry)
    if probs:
        return max(probs, key=lambda k: probs[k])
    return None


_META_ANSWER_KEYS: frozenset[str] = frozenset(
    {
        "confidence",
        "score",
        "probability",
        "p",
        "noul",
        "status",
        "model",
        "answered_model",
        "latency_ms",
        "input_tokens",
        "output_tokens",
        "call_id",
        "error",
        "http_status",
        "status_code",
        "answers",
    }
)


def _extract_all_question_results(
    answer: Any,
    raw_decision: Any,
    *,
    act_threshold: float = 0.80,
    hold_threshold: float = 0.40,
    bimodal_threshold: float = 0.35,
) -> tuple[dict[str, float], dict[str, Any], dict[str, VerificationRecord]]:
    """Extract confidences, raw answers, and 6-state VerificationRecords for ALL questions."""
    answers_map: Mapping[str, Any] | None = None
    if isinstance(answer, Mapping):
        nested = answer.get("answers")
        if isinstance(nested, Mapping):
            answers_map = nested
        else:
            answers_map = answer
    elif isinstance(raw_decision, Mapping) and isinstance(raw_decision.get("answers"), Mapping):
        answers_map = raw_decision["answers"]

    if not answers_map:
        return {}, {}, {}

    per_q_conf: dict[str, float] = {}
    per_q_ans: dict[str, Any] = {}
    records: dict[str, VerificationRecord] = {}

    for raw_qid, entry in answers_map.items():
        qid = str(raw_qid)
        if qid in _META_ANSWER_KEYS and not isinstance(entry, Mapping):
            continue
        if qid == "answers":
            continue
        per_q_ans[qid] = entry

        conf = _extract_confidence_from_entry(entry)
        if conf is None:
            conf = _finite_float(entry)
        if conf is not None:
            per_q_conf[qid] = conf

        mad_conf: float | None = None
        if isinstance(entry, Mapping):
            dist = _extract_score_distribution(entry)
            if dist is not None:
                entry_type = str(entry.get("type", "")).strip().lower()
                if entry_type == "score" or "score" in entry or "distribution" in entry or "score_distribution" in entry:
                    mad_conf = compute_score_mad_confidence(dist)

        selected = _extract_selected_option(entry)
        reason = ""
        state: VerificationState
        if mad_conf is not None and mad_conf < bimodal_threshold:
            state = "bimodal_veto"
            reason = f"mad_confidence={mad_conf:.3f} < {bimodal_threshold:.3f}"
        elif conf is None:
            state = "abstained"
            reason = "no finite confidence returned"
        elif conf >= act_threshold:
            state = "verified"
        elif conf <= hold_threshold:
            state = "rejected"
        else:
            state = "uncertain"

        records[qid] = VerificationRecord(
            question_id=qid,
            state=state,
            confidence=conf,
            mad_confidence=mad_conf,
            order_consistent=None,
            selected_option=selected,
            raw_answer=entry,
            reason=reason,
        )

    # Reconcile any debiased <base>__fwd / <base>__rev choice pairs.
    fwd_bases = [qid[: -len("__fwd")] for qid in per_q_ans if qid.endswith("__fwd")]
    for base in fwd_bases:
        rev_id = f"{base}__rev"
        if rev_id not in per_q_ans:
            continue
        fwd_probs = _extract_choice_probs(per_q_ans[f"{base}__fwd"])
        rev_probs = _extract_choice_probs(per_q_ans[rev_id])
        if fwd_probs and rev_probs:
            rec = reconcile_debiased_choices(fwd_probs, rev_probs)
            per_q_conf[base] = float(rec["confidence"])
            per_q_ans[base] = rec
            if not rec["order_consistent"]:
                v_state: VerificationState = "order_inconsistent"
                reason = (
                    f"forward_top={rec['forward_top']!r} vs reversed_top={rec['reversed_top']!r} "
                    f"(max_delta={rec['max_prob_delta']:.3f})"
                )
            elif rec["confidence"] >= act_threshold:
                v_state = "verified"
                reason = ""
            elif rec["confidence"] <= hold_threshold:
                v_state = "rejected"
                reason = ""
            else:
                v_state = "uncertain"
                reason = ""
            records[base] = VerificationRecord(
                question_id=base,
                state=v_state,
                confidence=float(rec["confidence"]),
                mad_confidence=None,
                order_consistent=bool(rec["order_consistent"]),
                selected_option=rec["selected_option"],
                raw_answer=rec,
                reason=reason,
            )

    return per_q_conf, per_q_ans, records


@dataclass
class JevS1Decision:
    """Structured result returned by :func:`ask_s1_pack`."""

    status: str
    answer: Any
    answered_model: str | None = None
    latency_ms: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    estimated_cost_usd: float | None = None
    call_id: str | None = None
    tri_state: TriState = "escalate"
    skipped_reason: str | None = None
    observer_errors: list[str] = field(default_factory=list)
    provider_404_ids: list[str] = field(default_factory=list)
    raw_decision: Any = None
    confidence: float | None = None
    error: str | None = None
    per_question_confidences: dict[str, float] = field(default_factory=dict)
    per_question_answers: dict[str, Any] = field(default_factory=dict)
    verification_records: dict[str, VerificationRecord] = field(default_factory=dict)

    @property
    def cost_usd(self) -> float | None:
        return self.estimated_cost_usd

    @property
    def probability(self) -> float | None:
        return self.confidence


def mask_black_rects(
    image_bytes: bytes,
    mask_rects: Sequence[Any] | None,
) -> tuple[bytes, int]:
    """Mask sensitive image rectangles with solid ``#000000`` fill via ``jev_adapter``."""
    if not mask_rects:
        return image_bytes, 0
    fn = _resolve_adapter_helper("mask_sensitive_image_rects")
    if fn is None:
        return image_bytes, 0
    result = fn(image_bytes, mask_rects)
    if isinstance(result, tuple) and len(result) == 2:
        return result[0], int(result[1])
    if isinstance(result, (bytes, bytearray)):
        return bytes(result), len(mask_rects)
    return image_bytes, 0


_IMAGE_PATH_STATE_KEYS: frozenset[str] = frozenset({"image_paths", "reference_images"})
_IMAGE_BYTES_STATE_KEYS: frozenset[str] = frozenset({"image_bytes", "images"})


def _mask_image_path_item(item: Any, mask_rects: Sequence[Any]) -> tuple[Any, int]:
    if isinstance(item, (bytes, bytearray)):
        return mask_black_rects(bytes(item), mask_rects)
    if isinstance(item, (str, Path)):
        p = Path(item)
        try:
            if p.is_file():
                raw = p.read_bytes()
                masked, count = mask_black_rects(raw, mask_rects)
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
) -> tuple[Any, int]:
    """Uniformly apply Bucket-A black-rect masking across raw bytes and dict states.

    Covers ``image_paths``, ``reference_images``, ``image_bytes``, ``images``, and
    nested dicts/lists so dict states never bypass black-rect redaction.
    """
    if not mask_rects:
        return state, 0

    def _walk(node: Any) -> tuple[Any, int]:
        if isinstance(node, (bytes, bytearray)):
            return mask_black_rects(bytes(node), mask_rects)
        if isinstance(node, Mapping):
            total = 0
            out: dict[Any, Any] = {}
            for k, v in node.items():
                key_str = str(k)
                if key_str in _IMAGE_PATH_STATE_KEYS:
                    if isinstance(v, (list, tuple)):
                        items: list[Any] = []
                        for elem in v:
                            m_elem, cnt = _mask_image_path_item(elem, mask_rects)
                            items.append(m_elem)
                            total += cnt
                        out[k] = tuple(items) if isinstance(v, tuple) else items
                    else:
                        m_val, cnt = _mask_image_path_item(v, mask_rects)
                        out[k] = m_val
                        total += cnt
                elif key_str in _IMAGE_BYTES_STATE_KEYS:
                    if isinstance(v, (list, tuple)):
                        items = []
                        for elem in v:
                            m_elem, cnt = _mask_image_path_item(elem, mask_rects)
                            items.append(m_elem)
                            total += cnt
                        out[k] = tuple(items) if isinstance(v, tuple) else items
                    else:
                        m_val, cnt = _mask_image_path_item(v, mask_rects)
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


def _compute_deadline(
    timeout_s: float | None,
    deadline_monotonic: float | None,
) -> float | None:
    now = time.monotonic()
    if deadline_monotonic is not None and timeout_s is not None:
        return min(float(deadline_monotonic), now + float(timeout_s))
    if deadline_monotonic is not None:
        return float(deadline_monotonic)
    if timeout_s is not None:
        return now + float(timeout_s)
    return None


def _remaining_timeout_s(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0.0:
        raise TimeoutError("ask_s1_pack deadline expired before outbound call")
    return remaining


def _is_404_inflight_error(exc: BaseException | str) -> bool:
    text = str(exc).lower()
    return (
        "404" in text
        or "not found" in text
        or "provider not found" in text
        or "no endpoints found" in text
        or "model not found" in text
    )


def _extract_provider_404_id(exc: BaseException | str, fallback_call_id: str | None) -> str:
    text = str(exc)
    match = _PROVIDER_ID_RE.search(text)
    if match:
        return match.group(1)
    if fallback_call_id:
        return fallback_call_id
    return "unknown_provider_404"


def _persist_provider_404_inflight(
    *,
    provider_id: str,
    call_id: str | None,
    model: str,
    inflight_log_path: str | Path | None = None,
) -> None:
    target = Path(inflight_log_path) if inflight_log_path is not None else DEFAULT_INFLIGHT_404_LOG_PATH
    record = {
        "provider_id": provider_id,
        "call_id": call_id,
        "model": model,
        "timestamp": time.time(),
    }
    line = json.dumps(record, sort_keys=True) + "\n"
    with _404_SIDECAR_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass


def _notify_observers(
    observers: Sequence[Callable[[JevS1Decision], Any]],
    decision: JevS1Decision,
) -> None:
    for obs in observers:
        if not callable(obs):
            continue
        try:
            obs(decision)
        except Exception as exc:
            decision.observer_errors.append(f"{type(exc).__name__}: {exc}")


def _extract_error_text(raw_decision: Any) -> str | None:
    if isinstance(raw_decision, Mapping):
        for key in (
            "error",
            "http_error_summary",
            "fallback_reason",
            "error_code",
            "detail",
            "message",
        ):
            val = raw_decision.get(key)
            if val is not None and not isinstance(val, bool):
                text = str(val).strip()
                if text:
                    return text
        return None
    for attr in ("http_error_summary", "fallback_reason", "error_code", "error"):
        val = getattr(raw_decision, attr, None)
        if val is not None and not isinstance(val, bool):
            text = str(val).strip()
            if text:
                return text
    return None


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    """Return True if *fn* accepts keyword argument *name* or ``**kwargs``."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _scrub_if_available(
    payload: Any,
    *,
    extra_secrets: Sequence[str] = (),
) -> Any:
    scrub_fn = _resolve_adapter_helper("scrub_egress_payload")
    if scrub_fn is None:
        return payload
    try:
        return scrub_fn(payload, extra_secrets=extra_secrets)
    except TypeError:
        return scrub_fn(payload)


def ask_s1_pack(
    state: Any,
    questions: Sequence[Mapping[str, Any]],
    *,
    model: str = HOSTED_JEV_MODEL_ID,
    caller_scope: str = "fractalpus.smartscripts.s1",
    emit_receipt: bool = True,
    timeout_s: float | None = None,
    deadline_monotonic: float | None = None,
    budget_ledger: BudgetLedger | None = None,
    budget_scope: str = "daily_jev",
    mask_rects: Sequence[Any] | None = None,
    capture_provenance: Mapping[str, Any] | None = None,
    observers: Sequence[Callable[[JevS1Decision], Any]] = (),
    ask_pack_fn: Callable[..., Any] | None = None,
    pool_size: int | None = None,
    inflight_log_path: str | Path | None = None,
    extra_secrets: Sequence[str] = (),
    require_explicit_provenance: bool = False,
    conformal_gate: ConformalGate | None = None,
    act_threshold: float = 0.80,
    hold_threshold: float = 0.40,
    **kwargs: Any,
) -> JevS1Decision:
    """Execute a System-1 ``ask_pack`` call with full guardrails."""
    validated_questions = validate_wire_questions(questions)
    deadline = _compute_deadline(timeout_s, deadline_monotonic)

    # Law 3: pool-of-one short-circuit.
    if pool_size is not None and pool_size <= 1:
        decision = JevS1Decision(
            status="skipped",
            answer=None,
            answered_model=model,
            latency_ms=0.0,
            input_tokens=0,
            output_tokens=0,
            estimated_cost_usd=0.0,
            tri_state="hold",
            skipped_reason="pool_of_one",
        )
        _notify_observers(observers, decision)
        return decision

    # Capture provenance validation.
    if capture_provenance is not None or require_explicit_provenance:
        prov_fn = _resolve_adapter_helper("validate_capture_provenance")
        if prov_fn is not None:
            try:
                prov_res = prov_fn(capture_provenance, state=state)
            except TypeError:
                prov_res = prov_fn(capture_provenance)
            if isinstance(prov_res, tuple) and len(prov_res) >= 3:
                ok, error_code, detail = prov_res[0], prov_res[1], prov_res[2]
                if not ok:
                    raise ValueError(f"{error_code}: {detail}")
        elif require_explicit_provenance and not capture_provenance:
            raise ValueError("capture_provenance is required when require_explicit_provenance=True")

    # Mask sensitive image rects uniformly across raw bytes and dict states (S5).
    if mask_rects:
        state, _ = mask_state_images(state, mask_rects)

    # Normalize string states to a mapping since jev_adapter.ask_pack requires Mapping.
    if isinstance(state, str):
        state = {"text": state}

    # Scrub egress payloads.
    scrubbed_state = _scrub_if_available(state, extra_secrets=extra_secrets)
    scrubbed_questions: list[dict[str, Any]] = []
    for q in validated_questions:
        qc = dict(q)
        for text_key in ("instructions", "instruction", "question", "prompt", "query"):
            if text_key in qc and qc[text_key] is not None:
                qc[text_key] = _scrub_if_available(qc[text_key], extra_secrets=extra_secrets)
        scrubbed_questions.append(qc)

    # Resolve ask_pack callable.
    fn = ask_pack_fn
    if fn is None:
        resolved, err = _resolve_jev_ask_pack()
        if resolved is None:
            unavailable_msg = err or "jev_adapter.ask_pack unavailable"
            decision = JevS1Decision(
                status="error",
                answer=None,
                answered_model=None,
                tri_state="escalate",
                skipped_reason=unavailable_msg,
                error=unavailable_msg,
            )
            _notify_observers(observers, decision)
            return decision
        fn = resolved

    # Budget reservation (fail-closed on InsufficientBudgetError).
    reservation_id: str | None = None
    if budget_ledger is not None:
        est_in = max(1, len(str(scrubbed_state)) // 4 + len(str(scrubbed_questions)) // 4)
        est_usd = estimate_hosted_jev_cost_usd(est_in, 0) or 0.0
        reservation = budget_ledger.reserve(
            agent_id=caller_scope,
            scope_key=budget_scope,
            estimated_usd=est_usd,
        )
        reservation_id = (
            reservation.reservation_id
            if hasattr(reservation, "reservation_id")
            else str(reservation)
        )

    started = time.monotonic()
    provider_404_ids: list[str] = []
    call_id: str | None = None
    raw_decision: Any = None
    try:
        remaining = _remaining_timeout_s(deadline)
        call_kwargs: dict[str, Any] = {
            "model": model,
            "caller_scope": caller_scope,
            "emit_receipt": emit_receipt,
            **kwargs,
        }
        if remaining is not None:
            call_kwargs["timeout_s"] = remaining
        if (
            capture_provenance is not None
            and "capture_provenance" not in call_kwargs
            and _accepts_kwarg(fn, "capture_provenance")
        ):
            call_kwargs["capture_provenance"] = capture_provenance
        raw_decision = fn(scrubbed_state, scrubbed_questions, **call_kwargs)
    except Exception as exc:
        latency_ms = round((time.monotonic() - started) * 1000.0, 3)
        if budget_ledger is not None and reservation_id is not None:
            try:
                budget_ledger.rollback(reservation_id)
            except Exception:
                pass
        if _is_404_inflight_error(exc):
            pid = _extract_provider_404_id(exc, call_id)
            provider_404_ids.append(pid)
            _persist_provider_404_inflight(
                provider_id=pid,
                call_id=call_id,
                model=model,
                inflight_log_path=inflight_log_path,
            )
        err_msg = f"{type(exc).__name__}: {exc}"
        decision = JevS1Decision(
            status="error",
            answer=None,
            answered_model=None,
            latency_ms=latency_ms,
            call_id=call_id,
            tri_state="escalate",
            skipped_reason=err_msg,
            provider_404_ids=provider_404_ids,
            raw_decision=None,
            error=err_msg,
        )
        _notify_observers(observers, decision)
        return decision

    latency_ms = round((time.monotonic() - started) * 1000.0, 3)
    if isinstance(raw_decision, Mapping):
        answer = raw_decision.get("answer", raw_decision.get("answers", raw_decision))
        answered_model = raw_decision.get("answered_model") or raw_decision.get("model") or model
        input_tokens = raw_decision.get("input_tokens")
        output_tokens = raw_decision.get("output_tokens")
        call_id = raw_decision.get("call_id")
        status = str(raw_decision.get("status", "ok"))
        raw_latency = raw_decision.get("latency_ms")
        if isinstance(raw_latency, (int, float)) and not isinstance(raw_latency, bool):
            latency_ms = float(raw_latency)
        raw_http_status = raw_decision.get("http_status")
        raw_status_code = raw_decision.get("status_code")
        raw_error = raw_decision.get("error")
        if (
            raw_http_status == 404
            or raw_status_code == 404
            or (raw_error is not None and _is_404_inflight_error(str(raw_error)))
        ):
            raw_pid = (
                raw_decision.get("provider_id")
                or raw_decision.get("provider_404_id")
                or _extract_provider_404_id(str(raw_error or raw_decision), call_id)
            )
            pid = str(raw_pid)
            provider_404_ids.append(pid)
            _persist_provider_404_inflight(
                provider_id=pid,
                call_id=str(call_id) if call_id is not None else None,
                model=str(answered_model) if answered_model is not None else model,
                inflight_log_path=inflight_log_path,
            )
    else:
        answer = getattr(raw_decision, "answer", raw_decision)
        answered_model = getattr(raw_decision, "answered_model", None) or getattr(raw_decision, "model", None) or model
        input_tokens = getattr(raw_decision, "input_tokens", None)
        output_tokens = getattr(raw_decision, "output_tokens", None)
        call_id = getattr(raw_decision, "call_id", None)
        status = str(getattr(raw_decision, "status", "ok"))
        raw_latency = getattr(raw_decision, "latency_ms", None)
        if isinstance(raw_latency, (int, float)) and not isinstance(raw_latency, bool):
            latency_ms = float(raw_latency)
        raw_error_code = getattr(raw_decision, "error_code", None)
        raw_http_error_summary = getattr(raw_decision, "http_error_summary", None)
        raw_error = getattr(raw_decision, "error", None)
        err_text = " ".join(
            str(part)
            for part in (raw_error_code, raw_http_error_summary, raw_error)
            if part is not None
        )
        if (
            raw_error_code == 404
            or (err_text and _is_404_inflight_error(err_text))
        ):
            raw_pid = (
                getattr(raw_decision, "provider_id", None)
                or getattr(raw_decision, "provider_404_id", None)
                or _extract_provider_404_id(err_text or str(raw_decision), call_id)
            )
            pid = str(raw_pid)
            provider_404_ids.append(pid)
            _persist_provider_404_inflight(
                provider_id=pid,
                call_id=str(call_id) if call_id is not None else None,
                model=str(answered_model) if answered_model is not None else model,
                inflight_log_path=inflight_log_path,
            )

    est_cost = estimate_hosted_jev_cost_usd(
        input_tokens if isinstance(input_tokens, int) else None,
        output_tokens if isinstance(output_tokens, int) else 0,
    )
    if budget_ledger is not None and reservation_id is not None:
        try:
            budget_ledger.commit(
                reservation_id,
                actual_usd=est_cost if est_cost is not None else 0.0,
            )
        except Exception:
            pass

    error_text = None if status in ("ok", "skipped") else (_extract_error_text(raw_decision) or f"status={status}")
    decision = JevS1Decision(
        status=status,
        answer=answer,
        answered_model=str(answered_model) if answered_model is not None else None,
        latency_ms=latency_ms,
        input_tokens=input_tokens if isinstance(input_tokens, int) else None,
        output_tokens=output_tokens if isinstance(output_tokens, int) else None,
        estimated_cost_usd=est_cost,
        call_id=str(call_id) if call_id is not None else None,
        skipped_reason=None,
        provider_404_ids=provider_404_ids,
        raw_decision=raw_decision,
        error=error_text,
    )
    per_q_conf, per_q_ans, verification_records = _extract_all_question_results(
        answer,
        raw_decision,
        act_threshold=act_threshold,
        hold_threshold=hold_threshold,
    )
    decision.per_question_confidences = per_q_conf
    decision.per_question_answers = per_q_ans
    decision.verification_records = verification_records
    decision.confidence = _extract_confidence(decision)
    decision.tri_state = decide_tri_state(
        decision,
        conformal_gate=conformal_gate,
        act_threshold=act_threshold,
        hold_threshold=hold_threshold,
    )
    _notify_observers(observers, decision)
    return decision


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
    ask_pack_fn: Callable[..., Any] | None = None,
    model: str = HOSTED_JEV_MODEL_ID,
    emit_receipt: bool = True,
    carry_passages_verbatim: bool = True,
    brief_text: str = "",
    path: str = "<memory>",
    python_sources: Mapping[str, str] | Sequence[Path | str] | None = None,
    timeout_s: float | None = None,
    deadline_monotonic: float | None = None,
    budget_ledger: BudgetLedger | None = None,
    observers: Sequence[Callable[[JevS1Decision], Any]] = (),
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
            "instructions": _P1_DRIFT_INSTRUCTIONS.get(
                axis,
                f"Evaluate whether the artifact satisfies axis '{axis}'.",
            ),
        }
        for axis in P1_DRIFT_AXES
    ]
    state = payload if isinstance(payload, Mapping) else {"text": str(payload)}
    decision = ask_s1_pack(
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
            for axis in P1_DRIFT_AXES:
                extracted = _extract_axis_score(raw_answers.get(axis))
                if extracted is not None:
                    axis_scores[axis] = extracted
    max_score = max(axis_scores.values()) if axis_scores else 0.0

    return {
        "axes": list(P1_DRIFT_AXES),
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
    image_input: Any = None,
    target_query: str | None = None,
    pyramid: Any = None,
    ask_pack_fn: Callable[..., Any] | None = None,
    model: str = HOSTED_JEV_MODEL_ID,
    emit_receipt: bool = True,
    timeout_s: float | None = None,
    deadline_monotonic: float | None = None,
    budget_ledger: BudgetLedger | None = None,
    observers: Sequence[Callable[[JevS1Decision], Any]] = (),
    **kwargs: Any,
) -> dict[str, Any]:
    """Propose a drift-heal patch using allowed wire types and optional visual grounding."""
    visual_grounding: Any = None
    if image_input is not None and target_query is not None:
        pyr = pyramid
        if pyr is None:
            from fractalpus.ghost_hands.jev_vision_pyramid import JevVisualPyramid

            pyr = JevVisualPyramid()
        visual_grounding = pyr.find_target(image_input, target_query)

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
    decision = ask_s1_pack(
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
