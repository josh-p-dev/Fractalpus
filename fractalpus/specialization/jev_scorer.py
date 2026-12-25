"""Standalone hosted Jev candidate scorer for polyglot specialization routing.

Pure Python 3.10+ standard library plus SSOT pricing import from
``fractalpus.budget.ledger`` (with safe fallback constants if unavailable).
Zero imports from ``scripts.*`` or other ``fractalpus.specialization.*`` modules.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

try:
    from fractalpus.budget.ledger import (
        HOSTED_JEV_ENDPOINT,
        HOSTED_JEV_MODEL_ID,
        HOSTED_JEV_PRICING_BASIS,
        TYPESAFE_STD_2027_INPUT_USD_PER_1M,
        TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
        estimate_hosted_jev_cost_usd,
    )
except ImportError:
    HOSTED_JEV_MODEL_ID = "jev-1.16.0"
    HOSTED_JEV_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
    HOSTED_JEV_PRICING_BASIS = "typesafe_std_2027_0.042_per_1M_in_0_out"
    TYPESAFE_STD_2027_INPUT_USD_PER_1M = 0.042
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M = 0.0

    def estimate_hosted_jev_cost_usd(
        input_tokens: int | None,
        output_tokens: int | None = 0,
        *,
        cache_hit: bool = False,
    ) -> float | None:
        """Fallback hosted jev-1.16.0 cost estimate under TypeSafe Std 2027 pricing."""
        if cache_hit:
            return 0.0
        if input_tokens is None and output_tokens is None:
            return None
        in_tok = 0 if input_tokens is None else max(0, int(input_tokens))
        out_tok = 0 if output_tokens is None else max(0, int(output_tokens))
        cost = (
            Decimal(in_tok) * Decimal(str(TYPESAFE_STD_2027_INPUT_USD_PER_1M)) / Decimal("1000000")
            + Decimal(out_tok) * Decimal(str(TYPESAFE_STD_2027_OUTPUT_USD_PER_1M)) / Decimal("1000000")
        )
        return round(float(cost), 10)


LOCAL_CONFIG_PATH = Path(".ops") / "fractalpus.local.json"
RECEIPTS_FILENAME = "jev_receipts.jsonl"
DEFAULT_CALLER_SCOPE = "specialization.jev_scorer"
_CANDIDATE_KEY_FIELDS: tuple[str, ...] = ("role_id", "candidate_key", "id", "name")
_MAX_TASK_TEXT_CHARS = 2000
_MAX_FIELD_CHARS = 400
_MAX_ERROR_CHARS = 240
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024

_AUTH_HEADER_RE = re.compile(r"(?i)authorization\s*(?::|%3a|=)[^\r\n]*")
_BEARER_TOKEN_RE = re.compile(r"(?i)\bbearer(?:\s+|%20|\+)[^\s\"'&;,\]\)]+")
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")

_UUIDV7_LOCK = threading.Lock()
_UUIDV7_LAST_MS = -1
_UUIDV7_SEQ = 0


@dataclass(frozen=True)
class JevCandidateScoreResult:
    """Immutable result envelope for hosted Jev candidate scoring."""

    scores: dict[str, float]
    backend: str
    fallback_reason: str | None
    call_id: str | None
    answered_model: str | None
    input_tokens: int | None
    latency_ms: float | None
    cost_usd: float
    cost_provenance: str
    raw_rationale: str | None = None


def _generate_uuidv7() -> str:
    """Generate a monotonic time-ordered RFC 9562 UUIDv7 string."""
    global _UUIDV7_LAST_MS, _UUIDV7_SEQ
    with _UUIDV7_LOCK:
        now_ms = int(time.time_ns() // 1_000_000)
        if now_ms > _UUIDV7_LAST_MS:
            _UUIDV7_LAST_MS = now_ms
            _UUIDV7_SEQ = 0
        else:
            _UUIDV7_SEQ += 1
            if _UUIDV7_SEQ >= 0x1000:
                _UUIDV7_LAST_MS += 1
                _UUIDV7_SEQ = 0
        ts_ms = _UUIDV7_LAST_MS
        seq = _UUIDV7_SEQ

    rand_b = int.from_bytes(os.urandom(8), "big")
    rand_b = (0b10 << 62) | (rand_b & ((1 << 62) - 1))
    value = ((ts_ms & ((1 << 48) - 1)) << 80) | (0x7 << 76) | (seq << 64) | rand_b
    hx = f"{value:032x}"
    return f"{hx[0:8]}-{hx[8:12]}-{hx[12:16]}-{hx[16:20]}-{hx[20:32]}"


def _strip_key_value(raw: str) -> str:
    """Strip UTF-8 BOM and surrounding whitespace from a key value."""
    return raw.replace("\ufeff", "").strip()


def _read_key_file(file_path: Path | str) -> str | None:
    """Safely read and sanitize an API key from a local file path."""
    path = Path(file_path)
    try:
        if not path.is_file():
            return None
        cleaned = _strip_key_value(path.read_text(encoding="utf-8-sig"))
        return cleaned if cleaned else None
    except OSError:
        return None


def _read_winreg_key(name: str = "JEV_API_KEY") -> str | None:
    """Safely read a user-scope environment variable from HKCU\\Environment on Windows."""
    if os.name != "nt":
        return None
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
            value, _reg_type = winreg.QueryValueEx(key, name)
        if isinstance(value, str):
            cleaned = _strip_key_value(value)
            return cleaned if cleaned else None
    except OSError:
        return None
    return None


def resolve_jev_api_key(local_config_path: Path | str | None = None) -> tuple[str | None, str]:
    """Resolve ``JEV_API_KEY`` in priority order: env > env_file > local_config > winreg > none.

    Explicitly setting ``JEV_API_KEY=""`` in the environment disables file and
    Windows registry fallbacks and returns ``(None, "none")``.
    """
    if "JEV_API_KEY" in os.environ:
        env_key = _strip_key_value(os.environ.get("JEV_API_KEY", ""))
        if env_key:
            return env_key, "env"
        return None, "none"

    env_file = _strip_key_value(os.environ.get("JEV_API_KEY_FILE", ""))
    if env_file:
        file_key = _read_key_file(env_file)
        if file_key:
            return file_key, "env_file"

    cfg_path = Path(LOCAL_CONFIG_PATH if local_config_path is None else local_config_path)
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(cfg, Mapping):
                pointer = cfg.get("jev_key_file")
                if isinstance(pointer, str) and pointer.strip():
                    local_key = _read_key_file(pointer.strip())
                    if local_key:
                        return local_key, "local_config"
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    reg_key = _read_winreg_key("JEV_API_KEY")
    if reg_key:
        return reg_key, "winreg"

    return None, "none"


def _redact_secrets(text: str, *, extra_secrets: Sequence[str] = ()) -> str:
    """Redact raw/URL-encoded secrets, Authorization headers, and Bearer tokens."""
    redacted = text
    variants: list[str] = []
    seen: set[str] = set()
    for secret in extra_secrets:
        if not secret:
            continue
        for candidate in (
            secret,
            urllib.parse.quote(secret, safe=""),
            urllib.parse.quote_plus(secret),
        ):
            if candidate and candidate not in seen:
                seen.add(candidate)
                variants.append(candidate)
    variants.sort(key=len, reverse=True)
    for variant in variants:
        redacted = redacted.replace(variant, "[REDACTED]")
    redacted = _AUTH_HEADER_RE.sub("[REDACTED AUTH HEADER]", redacted)
    redacted = _BEARER_TOKEN_RE.sub("Bearer [REDACTED]", redacted)
    redacted = _SK_KEY_RE.sub("[REDACTED]", redacted)
    return redacted[:_MAX_ERROR_CHARS]


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _canonical_sha256(obj: Any) -> str:
    canonical = json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _truncate_text(value: Any, limit: int) -> str:
    text = str(value).strip()
    if len(text) <= limit:
        return text
    return text[:limit]


def _extract_candidate_key(candidate: Mapping[str, Any]) -> str | None:
    for field in _CANDIDATE_KEY_FIELDS:
        raw = candidate.get(field)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _summarize_candidate(key: str, candidate: Mapping[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {"candidate_key": key}
    for field in ("role_id", "title", "description", "specialty", "domain"):
        val = candidate.get(field)
        if isinstance(val, str) and val.strip():
            summary[field] = _truncate_text(val, _MAX_FIELD_CHARS)
    for list_field in ("domains", "languages", "skills", "capabilities", "tags"):
        val = candidate.get(list_field)
        if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
            items = [_truncate_text(item, 80) for item in val[:16] if str(item).strip()]
            if items:
                summary[list_field] = items
    return summary


def _extract_non_negative_int(mapping: Mapping[str, Any] | None, keys: tuple[str, ...]) -> int | None:
    if not isinstance(mapping, Mapping):
        return None
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return None


def _coerce_score(value: Any) -> float | None:
    """Coerce a raw answer node into a finite float clamped to ``[0.0, 1.0]``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        if not math.isfinite(fval):
            return None
        return max(0.0, min(1.0, fval))
    if isinstance(value, Mapping):
        for field in ("noul", "score", "probability"):
            if field in value:
                coerced = _coerce_score(value[field])
                if coerced is not None:
                    return coerced
        probs = value.get("probabilities")
        if isinstance(probs, Mapping):
            for prob_key in ("yes", "true", "match", "fit", "1"):
                if prob_key in probs:
                    coerced = _coerce_score(probs[prob_key])
                    if coerced is not None:
                        return coerced
            numeric_vals = [
                _coerce_score(v)
                for v in probs.values()
                if not isinstance(v, bool) and isinstance(v, (int, float))
            ]
            valid_vals = [v for v in numeric_vals if v is not None]
            if valid_vals:
                return max(valid_vals)
        elif isinstance(probs, Sequence) and not isinstance(probs, (str, bytes)):
            valid_seq = [
                v for v in (_coerce_score(item) for item in probs) if v is not None
            ]
            if valid_seq:
                return valid_seq[-1]
    return None


def _parse_scores_from_response(
    response: Mapping[str, Any],
    qid_to_key: Mapping[str, str],
) -> dict[str, float]:
    """Extract candidate key -> clamped ``[0.0, 1.0]`` scores from a hosted response."""
    container: Any = response.get("answers")
    if container is None:
        container = response.get("results")
    if container is None:
        return {}

    scores: dict[str, float] = {}
    valid_keys = set(qid_to_key.values())

    if isinstance(container, Mapping):
        for raw_id, raw_val in container.items():
            id_str = str(raw_id)
            candidate_key = qid_to_key.get(id_str)
            if candidate_key is None and id_str in valid_keys:
                candidate_key = id_str
            if candidate_key is None:
                continue
            coerced = _coerce_score(raw_val)
            if coerced is not None:
                scores[candidate_key] = coerced
    elif isinstance(container, Sequence) and not isinstance(container, (str, bytes)):
        ordered_keys = list(qid_to_key.values())
        for idx, item in enumerate(container):
            if isinstance(item, Mapping):
                raw_id = item.get("id") or item.get("qid") or item.get("question_id")
                candidate_key: str | None = None
                if raw_id is not None:
                    id_str = str(raw_id)
                    candidate_key = qid_to_key.get(id_str)
                    if candidate_key is None and id_str in valid_keys:
                        candidate_key = id_str
                if candidate_key is None and idx < len(ordered_keys):
                    candidate_key = ordered_keys[idx]
                if candidate_key is None:
                    continue
                coerced = _coerce_score(item)
                if coerced is not None:
                    scores[candidate_key] = coerced
            elif idx < len(ordered_keys):
                coerced = _coerce_score(item)
                if coerced is not None:
                    scores[ordered_keys[idx]] = coerced
    return scores


def _extract_rationale(response: Mapping[str, Any]) -> str | None:
    for field in ("rationale", "explanation", "summary"):
        val = response.get(field)
        if isinstance(val, str) and val.strip():
            return _truncate_text(val, 500)
    return None


def _default_http_post(
    url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    timeout_s: float,
) -> Mapping[str, Any]:
    """Perform a pure-stdlib HTTPS POST returning a parsed JSON object."""
    body_bytes = json.dumps(
        payload,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=body_bytes,
        headers=dict(headers),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ValueError("hosted Jev response exceeded maximum size")
    decoded = json.loads(raw.decode("utf-8"))
    if not isinstance(decoded, Mapping):
        raise ValueError("hosted Jev response must be a JSON object")
    return decoded


def _append_receipt_jsonl(ops_dir: Path | str, record: Mapping[str, Any]) -> None:
    """Append a single receipt record to ``<ops_dir>/jev_receipts.jsonl`` with fsync."""
    try:
        target_dir = Path(ops_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        receipt_path = target_dir / RECEIPTS_FILENAME
        line = json.dumps(
            dict(record),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ) + "\n"
        encoded = line.encode("utf-8")
        fd = os.open(
            str(receipt_path),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        try:
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
    except (OSError, TypeError, ValueError):
        return


def _make_fallback_result(
    reason: str,
    *,
    latency_ms: float | None = None,
    call_id: str | None = None,
) -> JevCandidateScoreResult:
    return JevCandidateScoreResult(
        scores={},
        backend="local_fallback",
        fallback_reason=reason,
        call_id=call_id,
        answered_model=None,
        input_tokens=None,
        latency_ms=latency_ms,
        cost_usd=0.0,
        cost_provenance="deterministic_rule",
        raw_rationale=None,
    )


def score_candidates_with_hosted_jev(
    task_family: str,
    task_text: str,
    candidates: Sequence[Mapping[str, Any]],
    *,
    timeout_s: float = 4.0,
    ops_dir: Path | str | None = None,
    local_config_path: Path | str | None = None,
    http_post: Callable[..., Mapping[str, Any]] | None = None,
) -> JevCandidateScoreResult:
    """Score specialist candidates via the hosted ``jev-1.16.0`` System-1 endpoint.

    Fails open cleanly to ``backend="local_fallback"`` with ``cost_usd=0.0`` and
    ``cost_provenance="deterministic_rule"`` whenever unkeyed, empty, timed out,
    or unable to parse valid scores. Never emits ``"jev_local"``.
    """
    valid_candidates: list[tuple[str, dict[str, Any]]] = []
    seen_keys: set[str] = set()
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        key = _extract_candidate_key(candidate)
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        valid_candidates.append((key, _summarize_candidate(key, candidate)))

    if not valid_candidates:
        return _make_fallback_result("no_candidates")

    api_key, _key_source = resolve_jev_api_key(local_config_path)
    if http_post is None and not api_key:
        return _make_fallback_result("jev_unkeyed")

    extra_secrets: tuple[str, ...] = (api_key,) if api_key else ()
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    qid_to_key: dict[str, str] = {}
    questions: dict[str, dict[str, str]] = {}
    for idx, (key, _summary) in enumerate(valid_candidates):
        qid = f"cand_{idx}"
        qid_to_key[qid] = key
        questions[qid] = {
            "type": "noul",
            "instructions": (
                f"Estimate the probability in [0, 1] that candidate '{key}' is a strong fit "
                f"for task_family '{_truncate_text(task_family, 120)}' given the task state."
            ),
        }

    state_payload: dict[str, Any] = {
        "task_family": _truncate_text(task_family, 120),
        "task_text": _truncate_text(task_text, _MAX_TASK_TEXT_CHARS),
        "candidates": [summary for _key, summary in valid_candidates],
    }
    state_digest = _canonical_sha256(state_payload)
    wire_payload: dict[str, Any] = {
        "model": HOSTED_JEV_MODEL_ID,
        "state": state_payload,
        "questions": questions,
    }

    post_fn = _default_http_post if http_post is None else http_post
    started_ns = time.perf_counter_ns()
    try:
        response = post_fn(HOSTED_JEV_ENDPOINT, headers, wire_payload, timeout_s)
    except urllib.error.HTTPError as exc:
        latency_ms = round((time.perf_counter_ns() - started_ns) / 1_000_000.0, 3)
        reason = _redact_secrets(
            f"http_error_{exc.code}",
            extra_secrets=extra_secrets,
        )
        if ops_dir is not None:
            _append_receipt_jsonl(
                ops_dir,
                {
                    "call_id": _generate_uuidv7(),
                    "ts_utc": _utc_now_iso(),
                    "provider": "typesafe",
                    "requested_model": HOSTED_JEV_MODEL_ID,
                    "answered_model": None,
                    "endpoint_url": HOSTED_JEV_ENDPOINT,
                    "caller_scope": DEFAULT_CALLER_SCOPE,
                    "input_tokens": None,
                    "output_tokens": None,
                    "cost_usd_est": 0.0,
                    "pricing_basis": HOSTED_JEV_PRICING_BASIS,
                    "cost_provenance": "deterministic_rule",
                    "latency_ms": latency_ms,
                    "cache_hit": False,
                    "status": "unavailable",
                    "fallback_reason": reason,
                    "candidate_count": len(valid_candidates),
                    "scores_count": 0,
                    "state_digest": state_digest,
                },
            )
        return _make_fallback_result(reason, latency_ms=latency_ms)
    except (TimeoutError, urllib.error.URLError) as exc:
        latency_ms = round((time.perf_counter_ns() - started_ns) / 1_000_000.0, 3)
        raw_detail = getattr(exc, "reason", exc)
        if isinstance(raw_detail, TimeoutError) or isinstance(exc, TimeoutError):
            reason = "timeout"
        else:
            reason = _redact_secrets(
                f"transport_error:{type(exc).__name__}:{raw_detail}",
                extra_secrets=extra_secrets,
            )
        if ops_dir is not None:
            _append_receipt_jsonl(
                ops_dir,
                {
                    "call_id": _generate_uuidv7(),
                    "ts_utc": _utc_now_iso(),
                    "provider": "typesafe",
                    "requested_model": HOSTED_JEV_MODEL_ID,
                    "answered_model": None,
                    "endpoint_url": HOSTED_JEV_ENDPOINT,
                    "caller_scope": DEFAULT_CALLER_SCOPE,
                    "input_tokens": None,
                    "output_tokens": None,
                    "cost_usd_est": 0.0,
                    "pricing_basis": HOSTED_JEV_PRICING_BASIS,
                    "cost_provenance": "deterministic_rule",
                    "latency_ms": latency_ms,
                    "cache_hit": False,
                    "status": "unavailable",
                    "fallback_reason": reason,
                    "candidate_count": len(valid_candidates),
                    "scores_count": 0,
                    "state_digest": state_digest,
                },
            )
        return _make_fallback_result(reason, latency_ms=latency_ms)
    except Exception as exc:
        latency_ms = round((time.perf_counter_ns() - started_ns) / 1_000_000.0, 3)
        reason = _redact_secrets(
            f"request_error:{type(exc).__name__}:{exc}",
            extra_secrets=extra_secrets,
        )
        if ops_dir is not None:
            _append_receipt_jsonl(
                ops_dir,
                {
                    "call_id": _generate_uuidv7(),
                    "ts_utc": _utc_now_iso(),
                    "provider": "typesafe",
                    "requested_model": HOSTED_JEV_MODEL_ID,
                    "answered_model": None,
                    "endpoint_url": HOSTED_JEV_ENDPOINT,
                    "caller_scope": DEFAULT_CALLER_SCOPE,
                    "input_tokens": None,
                    "output_tokens": None,
                    "cost_usd_est": 0.0,
                    "pricing_basis": HOSTED_JEV_PRICING_BASIS,
                    "cost_provenance": "deterministic_rule",
                    "latency_ms": latency_ms,
                    "cache_hit": False,
                    "status": "unavailable",
                    "fallback_reason": reason,
                    "candidate_count": len(valid_candidates),
                    "scores_count": 0,
                    "state_digest": state_digest,
                },
            )
        return _make_fallback_result(reason, latency_ms=latency_ms)

    latency_ms = round((time.perf_counter_ns() - started_ns) / 1_000_000.0, 3)
    if not isinstance(response, Mapping):
        reason = "invalid_response_type"
        return _make_fallback_result(reason, latency_ms=latency_ms)

    scores = _parse_scores_from_response(response, qid_to_key)
    raw_call_id = response.get("call_id") or response.get("id")
    call_id = (
        str(raw_call_id).strip()
        if isinstance(raw_call_id, str) and raw_call_id.strip()
        else _generate_uuidv7()
    )
    raw_model = response.get("answered_model") or response.get("model")
    answered_model = (
        str(raw_model).strip()
        if isinstance(raw_model, str) and raw_model.strip()
        else HOSTED_JEV_MODEL_ID
    )
    usage = response.get("usage") if isinstance(response.get("usage"), Mapping) else None
    input_tokens = _extract_non_negative_int(usage, ("input_tokens", "prompt_tokens"))
    output_tokens = _extract_non_negative_int(usage, ("output_tokens", "completion_tokens"))
    cache_hit = bool(response.get("cache_hit", False))

    if not scores:
        reason = "no_valid_scores"
        if ops_dir is not None:
            _append_receipt_jsonl(
                ops_dir,
                {
                    "call_id": call_id,
                    "ts_utc": _utc_now_iso(),
                    "provider": "typesafe",
                    "requested_model": HOSTED_JEV_MODEL_ID,
                    "answered_model": answered_model,
                    "endpoint_url": HOSTED_JEV_ENDPOINT,
                    "caller_scope": DEFAULT_CALLER_SCOPE,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cost_usd_est": 0.0,
                    "pricing_basis": HOSTED_JEV_PRICING_BASIS,
                    "cost_provenance": "deterministic_rule",
                    "latency_ms": latency_ms,
                    "cache_hit": cache_hit,
                    "status": "invalid",
                    "fallback_reason": reason,
                    "candidate_count": len(valid_candidates),
                    "scores_count": 0,
                    "state_digest": state_digest,
                },
            )
        return _make_fallback_result(reason, latency_ms=latency_ms, call_id=call_id)

    estimated_cost = estimate_hosted_jev_cost_usd(
        input_tokens,
        output_tokens,
        cache_hit=cache_hit,
    )
    cost_usd = float(estimated_cost) if estimated_cost is not None else 0.0
    raw_rationale = _extract_rationale(response)
    if raw_rationale:
        raw_rationale = _redact_secrets(raw_rationale, extra_secrets=extra_secrets)

    if ops_dir is not None:
        _append_receipt_jsonl(
            ops_dir,
            {
                "call_id": call_id,
                "ts_utc": _utc_now_iso(),
                "provider": "typesafe",
                "requested_model": HOSTED_JEV_MODEL_ID,
                "answered_model": answered_model,
                "endpoint_url": HOSTED_JEV_ENDPOINT,
                "caller_scope": DEFAULT_CALLER_SCOPE,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd_est": cost_usd,
                "pricing_basis": HOSTED_JEV_PRICING_BASIS,
                "cost_provenance": "hosted_api_receipt",
                "latency_ms": latency_ms,
                "cache_hit": cache_hit,
                "status": "ok",
                "candidate_count": len(valid_candidates),
                "scores_count": len(scores),
                "state_digest": state_digest,
            },
        )

    return JevCandidateScoreResult(
        scores=scores,
        backend="jev_hosted",
        fallback_reason=None,
        call_id=call_id,
        answered_model=answered_model,
        input_tokens=input_tokens,
        latency_ms=latency_ms,
        cost_usd=cost_usd,
        cost_provenance="hosted_api_receipt",
        raw_rationale=raw_rationale,
    )


__all__ = [
    "HOSTED_JEV_ENDPOINT",
    "HOSTED_JEV_MODEL_ID",
    "HOSTED_JEV_PRICING_BASIS",
    "JevCandidateScoreResult",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "estimate_hosted_jev_cost_usd",
    "resolve_jev_api_key",
    "score_candidates_with_hosted_jev",
]
