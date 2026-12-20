"""Pure-stdlib adapter for batched structured evaluation API calls.

Provides request/response hygiene validation, deterministic state digesting,
retry/backoff semantics, optional choice-order verification, confidence helpers,
and a dry-run-by-default CLI. Uses only the Python 3.10+ standard library.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable, Literal
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "https://api.typesafe.ai"
DEFAULT_MODEL = "jev-1.16.0"
MAX_NESTING_DEPTH = 64
MAX_BODY_BYTES = 32 * 1024 * 1024

_NON_RETRYABLE_INVALID_STATUSES = frozenset({400, 413, 415, 422})
_RETRYABLE_STATUSES = frozenset({429, 529})

DecisionStatus = Literal["ok", "unavailable", "invalid", "stale"]


@dataclass(frozen=True)
class JevDecision:
    """Immutable result envelope for a batched API evaluation call."""

    status: DecisionStatus
    answer: dict[str, Any] | None
    requested_model: str
    answered_model: str | None
    state_digest: str
    latency_ms: int
    attempts: int
    input_tokens: int | None
    fallback_reason: str | None


LOCAL_CONFIG_PATH = Path(".ops") / "fractalpus.local.json"


def _strip_key_value(raw: str) -> str:
    """Strip UTF-8 BOM and surrounding whitespace from a key string."""
    return raw.replace("\ufeff", "").strip()


def _read_key_file(file_path: str | os.PathLike[str]) -> str | None:
    """Safely read and sanitize a key from a file path, returning None on failure."""
    try:
        path = Path(file_path)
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


def resolve_api_key(
    *,
    local_config_path: str | os.PathLike[str] = LOCAL_CONFIG_PATH,
) -> tuple[str | None, Literal["env", "env_file", "local_config", "winreg", "none"]]:
    """Resolve JEV_API_KEY in priority order: env > env_file > local_config > winreg > none."""
    env_key = _strip_key_value(os.environ.get("JEV_API_KEY", ""))
    if env_key:
        return env_key, "env"

    env_file = _strip_key_value(os.environ.get("JEV_API_KEY_FILE", ""))
    if env_file:
        file_key = _read_key_file(env_file)
        if file_key:
            return file_key, "env_file"

    cfg_path = Path(local_config_path)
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


def _get_api_key() -> str:
    """Read and sanitize the resolved API key without printing or logging."""
    key, _source = resolve_api_key()
    return key or ""


def is_configured() -> bool:
    """Return True if JEV_API_KEY resolves to a non-empty value."""
    key, _source = resolve_api_key()
    return key is not None


def _redact_secret(text: str, secret: str) -> str:
    """Redact any occurrence of the API key or Bearer header from text."""
    redacted = text
    if secret:
        redacted = redacted.replace(secret, "[REDACTED]")
    if "authorization" in redacted.lower() or "bearer " in redacted.lower():
        lines = []
        for line in redacted.splitlines():
            lower = line.lower()
            if "authorization" in lower or "bearer " in lower:
                lines.append("[REDACTED AUTH HEADER]")
            else:
                lines.append(line)
        redacted = "\n".join(lines)
    return redacted


def _check_depth_and_finiteness(obj: Any, depth: int = 0) -> None:
    """Validate nesting depth and ensure all numeric values are finite."""
    if depth > MAX_NESTING_DEPTH:
        raise ValueError(f"nesting depth exceeds {MAX_NESTING_DEPTH}")
    if isinstance(obj, bool) or obj is None or isinstance(obj, str):
        return
    if isinstance(obj, (int, float)):
        if not math.isfinite(obj):
            raise ValueError("non-finite numeric value")
        return
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise ValueError("mapping keys must be strings")
            _check_depth_and_finiteness(v, depth + 1)
        return
    if isinstance(obj, (list, tuple)):
        for item in obj:
            _check_depth_and_finiteness(item, depth + 1)
        return
    raise ValueError(f"unsupported value type: {type(obj).__name__}")


def compute_state_digest(state: Mapping[str, Any]) -> str:
    """Compute a canonical sorted-JSON SHA-256 hex digest for state."""
    canonical = json.dumps(
        state,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_request_payload(payload: Mapping[str, Any]) -> bytes:
    """Validate request hygiene and return UTF-8 JSON bytes without BOM."""
    _check_depth_and_finiteness(payload, depth=0)
    encoded_str = json.dumps(
        payload,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    if encoded_str.startswith("\ufeff"):
        raise ValueError("request payload must not start with UTF-8 BOM")
    raw_bytes = encoded_str.encode("utf-8")
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        raise ValueError("request payload must not contain UTF-8 BOM")
    if len(raw_bytes) > MAX_BODY_BYTES:
        raise ValueError(f"request body exceeds {MAX_BODY_BYTES} bytes")
    return raw_bytes


def _validate_probability_range(value: Any, label: str) -> None:
    """Ensure a probability or noul value is a finite number in [0.0, 1.0]."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a numeric value")
    if not math.isfinite(value):
        raise ValueError(f"{label} must be finite")
    if value < 0.0 or value > 1.0:
        raise ValueError(f"{label} must be within [0.0, 1.0]")


def _validate_answers_node(node: Any) -> None:
    """Recursively validate probability and noul ranges in response answers."""
    if isinstance(node, Mapping):
        for k, v in node.items():
            if k == "noul":
                _validate_probability_range(v, "noul")
            elif k == "probabilities" and isinstance(v, Mapping):
                for opt, prob in v.items():
                    _validate_probability_range(prob, f"probabilities[{opt}]")
            elif k == "probabilities" and isinstance(v, Sequence) and not isinstance(v, (str, bytes)):
                for idx, prob in enumerate(v):
                    _validate_probability_range(prob, f"probabilities[{idx}]")
            elif k == "probability":
                _validate_probability_range(v, "probability")
            else:
                _validate_answers_node(v)
    elif isinstance(node, list):
        for item in node:
            _validate_answers_node(item)


def validate_response_payload(data: Any) -> dict[str, Any]:
    """Validate response structure, model field, finiteness, and probability bounds."""
    if not isinstance(data, Mapping):
        raise ValueError("response must be a JSON object")
    if "model" not in data or "answers" not in data:
        raise ValueError("response missing required keys: model, answers")
    model = data["model"]
    if not isinstance(model, str) or not model.strip():
        raise ValueError("response 'model' must be a non-empty string")
    _check_depth_and_finiteness(data, depth=0)
    _validate_answers_node(data["answers"])
    return dict(data)


def _extract_input_tokens(data: Mapping[str, Any]) -> int | None:
    """Extract input token count from common usage shapes if present."""
    usage = data.get("usage")
    if isinstance(usage, Mapping):
        for key in ("input_tokens", "prompt_tokens"):
            val = usage.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                return val
    return None


def _parse_retry_after(headers: Any) -> float | None:
    """Parse numeric Retry-After header seconds if present."""
    if headers is None:
        return None
    raw = None
    if hasattr(headers, "get"):
        raw = headers.get("Retry-After")
    if raw is None:
        return None
    try:
        delay = float(str(raw).strip())
        if math.isfinite(delay) and delay >= 0.0:
            return delay
    except ValueError:
        return None
    return None


def _rotate_choice_questions(questions: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """Cyclically rotate criteria order for choice questions."""
    rotated: list[dict[str, Any]] = []
    did_rotate = False
    for q in questions:
        q_copy = dict(q)
        if q_copy.get("type") == "choice" and isinstance(q_copy.get("criteria"), Sequence) and not isinstance(q_copy.get("criteria"), (str, bytes)):
            criteria = list(q_copy["criteria"])
            if len(criteria) > 1:
                q_copy["criteria"] = criteria[1:] + criteria[:1]
                did_rotate = True
        rotated.append(q_copy)
    return rotated, did_rotate


def _extract_choice_picks(answers: Any) -> dict[str, Any]:
    """Extract selected choice values per question id for order comparison."""
    picks: dict[str, Any] = {}
    if isinstance(answers, Mapping):
        for qid, val in answers.items():
            if isinstance(val, Mapping):
                if "choice" in val:
                    picks[str(qid)] = val["choice"]
                elif "answer" in val:
                    picks[str(qid)] = val["answer"]
                elif isinstance(val.get("probabilities"), Mapping) and val["probabilities"]:
                    picks[str(qid)] = max(val["probabilities"].items(), key=lambda kv: kv[1])[0]
    elif isinstance(answers, list):
        for idx, val in enumerate(answers):
            if isinstance(val, Mapping):
                key = str(val.get("id", idx))
                if "choice" in val:
                    picks[key] = val["choice"]
                elif "answer" in val:
                    picks[key] = val["answer"]
                elif isinstance(val.get("probabilities"), Mapping) and val["probabilities"]:
                    picks[key] = max(val["probabilities"].items(), key=lambda kv: kv[1])[0]
    return picks


def _send_json_request(
    req: urllib.request.Request,
    *,
    timeout_s: float,
    opener: Callable[..., Any] | None,
) -> tuple[dict[str, Any], Any]:
    """Execute an HTTP request and parse UTF-8 JSON without BOM."""
    open_fn = opener if opener is not None else urllib.request.urlopen
    with open_fn(req, timeout=timeout_s) as resp:
        raw_bytes = resp.read()
        headers = getattr(resp, "headers", None)
    if isinstance(raw_bytes, str):
        raw_text = raw_bytes
        raw_bytes = raw_text.encode("utf-8")
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        raise ValueError("response contains UTF-8 BOM")
    text = raw_bytes.decode("utf-8")
    if text.startswith("\ufeff"):
        raise ValueError("response contains UTF-8 BOM")
    parsed = json.loads(text)
    return parsed, headers


def _execute_post_with_retry(
    *,
    url: str,
    body_bytes: bytes,
    headers: dict[str, str],
    timeout_s: float,
    max_retries: int,
    secret: str,
    opener: Callable[..., Any] | None,
) -> tuple[dict[str, Any] | None, int, DecisionStatus, str | None]:
    """POST JSON payload with retry/backoff rules for 429 and 529."""
    attempts = 0
    max_attempts = max(1, max_retries + 1)

    while attempts < max_attempts:
        attempts += 1
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
        try:
            parsed, _resp_headers = _send_json_request(req, timeout_s=timeout_s, opener=opener)
            validated = validate_response_payload(parsed)
            return validated, attempts, "ok", None
        except urllib.error.HTTPError as exc:
            code = getattr(exc, "code", 0)
            if code in _NON_RETRYABLE_INVALID_STATUSES:
                return None, attempts, "invalid", f"http_{code}"
            if code == 401:
                return None, attempts, "unavailable", "auth_failed"
            if code in _RETRYABLE_STATUSES:
                if attempts < max_attempts:
                    retry_after = _parse_retry_after(getattr(exc, "headers", None))
                    backoff = retry_after if retry_after is not None else min(4.0, 0.25 * (2 ** (attempts - 1)))
                    if backoff > 0:
                        time.sleep(backoff)
                    continue
                return None, attempts, "unavailable", f"http_{code}"
            return None, attempts, "unavailable", f"http_{code}"
        except (TimeoutError, urllib.error.URLError, OSError):
            return None, attempts, "unavailable", "network_error"
        except (ValueError, json.JSONDecodeError) as exc:
            reason = _redact_secret(str(exc), secret)
            return None, attempts, "invalid", f"invalid_response: {reason[:120]}"

    return None, attempts, "unavailable", "retry_exhausted"


def ask_pack(
    state: Mapping[str, Any],
    questions: Sequence[Mapping[str, Any]],
    *,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 5.0,
    max_retries: int = 1,
    cache: MutableMapping[str, JevDecision] | None = None,
    long_context: bool = False,
    verify_order: bool = False,
    opener: Callable[..., Any] | None = None,
) -> JevDecision:
    """Send a single batched structured evaluation request.

    Checks cache by canonical state digest first, validates request/response
    hygiene, enforces retry semantics, and optionally verifies choice-order
    stability by re-querying with cyclically rotated criteria.
    """
    t0 = time.monotonic()

    try:
        state_digest = compute_state_digest(state)
    except (TypeError, ValueError) as exc:
        elapsed = int((time.monotonic() - t0) * 1000)
        return JevDecision(
            status="invalid",
            answer=None,
            requested_model=model,
            answered_model=None,
            state_digest="",
            latency_ms=elapsed,
            attempts=0,
            input_tokens=None,
            fallback_reason=f"invalid_state: {str(exc)[:120]}",
        )

    if cache is not None and state_digest in cache:
        return cache[state_digest]

    if not is_configured():
        elapsed = int((time.monotonic() - t0) * 1000)
        return JevDecision(
            status="unavailable",
            answer=None,
            requested_model=model,
            answered_model=None,
            state_digest=state_digest,
            latency_ms=elapsed,
            attempts=0,
            input_tokens=None,
            fallback_reason="missing_api_key",
        )

    secret = _get_api_key()
    questions_map: dict[str, dict[str, Any]] = {}
    for idx, q in enumerate(questions):
        q_copy = dict(q)
        qid = str(q_copy.pop("id", f"q_{idx}"))
        questions_map[qid] = q_copy
    payload: dict[str, Any] = {
        "model": model,
        "state": dict(state),
        "questions": questions_map,
    }

    try:
        body_bytes = validate_request_payload(payload)
    except (TypeError, ValueError) as exc:
        elapsed = int((time.monotonic() - t0) * 1000)
        return JevDecision(
            status="invalid",
            answer=None,
            requested_model=model,
            answered_model=None,
            state_digest=state_digest,
            latency_ms=elapsed,
            attempts=0,
            input_tokens=None,
            fallback_reason=f"invalid_request: {_redact_secret(str(exc), secret)[:120]}",
        )

    url = f"{base_url.rstrip('/')}/v1/systemone"
    headers: dict[str, str] = {
        "Authorization": f"Bearer {secret}",
        "Content-Type": "application/json",
    }
    if long_context:
        headers["TypeSafe-Danger-Zone-Long-Context"] = "true"

    validated, attempts, status, fallback_reason = _execute_post_with_retry(
        url=url,
        body_bytes=body_bytes,
        headers=headers,
        timeout_s=timeout_s,
        max_retries=max_retries,
        secret=secret,
        opener=opener,
    )

    if status != "ok" or validated is None:
        elapsed = int((time.monotonic() - t0) * 1000)
        return JevDecision(
            status=status,
            answer=None,
            requested_model=model,
            answered_model=None,
            state_digest=state_digest,
            latency_ms=elapsed,
            attempts=attempts,
            input_tokens=None,
            fallback_reason=fallback_reason,
        )

    answer_dict: dict[str, Any] = dict(validated)
    total_attempts = attempts
    total_tokens = _extract_input_tokens(validated)

    if verify_order:
        rotated_questions, did_rotate = _rotate_choice_questions(questions)
        if did_rotate:
            rot_questions_map: dict[str, dict[str, Any]] = {}
            for idx, q in enumerate(rotated_questions):
                q_copy = dict(q)
                qid = str(q_copy.pop("id", f"q_{idx}"))
                rot_questions_map[qid] = q_copy
            rot_payload: dict[str, Any] = {
                "model": model,
                "state": dict(state),
                "questions": rot_questions_map,
            }
            try:
                rot_bytes = validate_request_payload(rot_payload)
                rot_validated, rot_attempts, rot_status, _rot_err = _execute_post_with_retry(
                    url=url,
                    body_bytes=rot_bytes,
                    headers=headers,
                    timeout_s=timeout_s,
                    max_retries=max_retries,
                    secret=secret,
                    opener=opener,
                )
                total_attempts += rot_attempts
                if rot_status == "ok" and rot_validated is not None:
                    rot_tokens = _extract_input_tokens(rot_validated)
                    if total_tokens is not None and rot_tokens is not None:
                        total_tokens += rot_tokens
                    elif rot_tokens is not None:
                        total_tokens = rot_tokens
                    orig_picks = _extract_choice_picks(validated.get("answers"))
                    rot_picks = _extract_choice_picks(rot_validated.get("answers"))
                    if orig_picks != rot_picks:
                        answer_dict["review_needed"] = True
            except (TypeError, ValueError):
                answer_dict["review_needed"] = True

    elapsed = int((time.monotonic() - t0) * 1000)
    decision = JevDecision(
        status="ok",
        answer=answer_dict,
        requested_model=model,
        answered_model=str(validated["model"]),
        state_digest=state_digest,
        latency_ms=elapsed,
        attempts=total_attempts,
        input_tokens=total_tokens,
        fallback_reason=None,
    )

    if cache is not None:
        cache[state_digest] = decision
    return decision


def check_companion_noul(
    noul_value: float,
    *,
    high: float = 0.70,
    low: float = 0.30,
) -> str:
    """Classify a companion noul probability into yes, no, or uncertain."""
    _validate_probability_range(noul_value, "noul_value")
    if noul_value >= high:
        return "yes"
    if noul_value <= low:
        return "no"
    return "uncertain"


def choice_separation(probabilities: Mapping[str, float]) -> tuple[float, float | None]:
    """Return (p_max, p_max / p_second) when p_second > 0, else (p_max, None)."""
    if not probabilities:
        raise ValueError("probabilities mapping must not be empty")
    values = sorted((float(v) for v in probabilities.values()), reverse=True)
    for v in values:
        _validate_probability_range(v, "probability")
    p_max = values[0]
    if len(values) < 2 or values[1] <= 0.0:
        return (p_max, None)
    return (p_max, p_max / values[1])


def score_mad_confidence(probabilities: Mapping[str, float] | Sequence[float]) -> float:
    """Compute normalized MAD-from-mode confidence in [0.0, 1.0].

    Returns 1.0 for unimodal point-mass distributions like [1, 0, 0, 0, 0]
    and a low value for bimodal extremes like [0.5, 0, 0, 0, 0.5].
    """
    if isinstance(probabilities, Mapping):
        probs = [float(v) for v in probabilities.values()]
    else:
        probs = [float(v) for v in probabilities]

    n = len(probs)
    if n == 0:
        raise ValueError("probabilities must not be empty")
    for p in probs:
        _validate_probability_range(p, "probability")
    if n == 1:
        return 1.0

    total = sum(probs)
    if total <= 0.0:
        return 0.0
    weights = [p / total for p in probs]
    mode_idx = max(range(n), key=lambda i: weights[i])
    mad = sum(weights[i] * abs(i - mode_idx) for i in range(n))
    max_possible_mad = float(n - 1)
    confidence = 1.0 - (mad / max_possible_mad)
    return max(0.0, min(1.0, confidence))


def list_models(
    *,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 5.0,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Query GET {base_url}/v1/models and return parsed JSON."""
    url = f"{base_url.rstrip('/')}/v1/models"
    headers: dict[str, str] = {}
    if is_configured():
        headers["Authorization"] = f"Bearer {_get_api_key()}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    parsed, _resp_headers = _send_json_request(req, timeout_s=timeout_s, opener=opener)
    if not isinstance(parsed, Mapping):
        raise ValueError("models response must be a JSON object")
    _check_depth_and_finiteness(parsed, depth=0)
    return dict(parsed)


def classify_routing_fallback(
    decision: JevDecision,
    local_result: Mapping[str, Any],
) -> dict[str, Any]:
    """Deterministically merge a JevDecision with a local routing_bandit result.

    Preserves the local result unchanged whenever decision.status != "ok".
    """
    merged = dict(local_result)
    if decision.status != "ok" or decision.answer is None:
        merged["jev_status"] = decision.status
        merged["jev_fallback_reason"] = decision.fallback_reason
        merged["routing_source"] = "local"
        return merged

    merged["jev_status"] = "ok"
    merged["jev_model"] = decision.answered_model
    merged["jev_state_digest"] = decision.state_digest
    merged["jev_answer"] = decision.answer
    merged["routing_source"] = "jev"
    if decision.answer.get("review_needed"):
        merged["review_needed"] = True
    return merged


def _build_shadow_questions(kind: str) -> list[dict[str, Any]]:
    """Build anchored System-1 questions for routing or diff-risk shadow calls."""
    if kind == "recommend":
        return [
            {
                "id": "needs_escalation",
                "type": "noul",
                "instructions": "Does this task warrant escalating above the cheapest worker tier?",
            },
            {
                "id": "recommended_tier",
                "type": "choice",
                "instructions": "Select the safest minimal model tier for this task.",
                "criteria": {
                    "worker": "Routine, bounded edit with clear tests and low blast radius.",
                    "l2": "Elevated complexity, schema/config change, or multi-file contract.",
                    "peer_sniper": "Critical hooks, auth/secrets, safety rails, or high-risk change.",
                },
            },
        ]
    return [
        {
            "id": "is_high_risk",
            "type": "noul",
            "instructions": "Does this diff pose elevated or critical risk requiring extra review?",
        },
        {
            "id": "risk_band",
            "type": "choice",
            "instructions": "Classify the diff risk band.",
            "criteria": {
                "routine": "Docs, tests, or small isolated changes with low blast radius.",
                "elevated": "Schemas, config, packaging, or bus/orchestration changes.",
                "critical": "Hooks, secrets/auth, security boundaries, or core safety contracts.",
            },
        },
    ]


def _decision_to_shadow_dict(
    decision: JevDecision,
    *,
    kind: str,
    jev_invoked: bool,
) -> dict[str, Any]:
    """Convert a JevDecision into a normalized shadow telemetry dict."""
    return {
        "kind": kind,
        "status": decision.status,
        "jev_invoked": jev_invoked,
        "jev_status": decision.status,
        "fallback_reason": decision.fallback_reason,
        "reason": decision.fallback_reason,
        "requested_model": decision.requested_model,
        "answered_model": decision.answered_model,
        "state_digest": decision.state_digest,
        "latency_ms": decision.latency_ms,
        "attempts": decision.attempts,
        "input_tokens": decision.input_tokens,
        "answer": decision.answer,
    }


def shadow_judge(
    payload: Mapping[str, Any],
    *,
    kind: str = "recommend",
    live: bool | None = None,
    transport: Callable[..., Any] | None = None,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 5.0,
    max_retries: int = 1,
    cache: MutableMapping[str, JevDecision] | None = None,
    long_context: bool = False,
    verify_order: bool = False,
) -> dict[str, Any]:
    """Evaluate a routing or diff-risk payload in shadow mode with explicit telemetry.

    When ``live`` is ``False``, no network call or key read is attempted and
    ``jev_invoked=False`` is returned. When ``live`` is ``True`` (or ``transport``
    is provided), ``ask_pack`` is invoked with the given transport opener.
    """
    normalized_kind = "recommend" if kind == "recommend" else "diff_risk"
    if not isinstance(payload, Mapping):
        return {
            "kind": normalized_kind,
            "status": "invalid",
            "jev_invoked": False,
            "jev_status": "invalid",
            "fallback_reason": f"invalid_payload: expected mapping, got {type(payload).__name__}",
            "reason": f"invalid_payload: expected mapping, got {type(payload).__name__}",
            "requested_model": model,
            "answered_model": None,
            "state_digest": "",
            "latency_ms": 0,
            "attempts": 0,
            "input_tokens": None,
            "answer": None,
        }

    should_call = bool(live) if live is not None else (transport is not None or is_configured())
    if not should_call:
        reason = "dry_run" if live is False else "missing_api_key"
        return {
            "kind": normalized_kind,
            "status": "unavailable",
            "jev_invoked": False,
            "jev_status": "unavailable",
            "fallback_reason": reason,
            "reason": reason,
            "requested_model": model,
            "answered_model": None,
            "state_digest": "",
            "latency_ms": 0,
            "attempts": 0,
            "input_tokens": None,
            "answer": None,
        }

    questions = _build_shadow_questions(normalized_kind)
    decision = ask_pack(
        payload,
        questions,
        model=model,
        base_url=base_url,
        timeout_s=timeout_s,
        max_retries=max_retries,
        cache=cache,
        long_context=long_context,
        verify_order=verify_order,
        opener=transport,
    )
    invoked = decision.attempts > 0
    return _decision_to_shadow_dict(decision, kind=normalized_kind, jev_invoked=invoked)


def judge_routing(
    payload: Mapping[str, Any],
    *,
    live: bool | None = None,
    transport: Callable[..., Any] | None = None,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 5.0,
    max_retries: int = 1,
    cache: MutableMapping[str, JevDecision] | None = None,
    long_context: bool = False,
    verify_order: bool = False,
) -> dict[str, Any]:
    """Shadow-judge a routing recommendation payload via ``shadow_judge``."""
    return shadow_judge(
        payload,
        kind="recommend",
        live=live,
        transport=transport,
        model=model,
        base_url=base_url,
        timeout_s=timeout_s,
        max_retries=max_retries,
        cache=cache,
        long_context=long_context,
        verify_order=verify_order,
    )


def judge_diff_risk(
    payload: Mapping[str, Any],
    *,
    live: bool | None = None,
    transport: Callable[..., Any] | None = None,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 5.0,
    max_retries: int = 1,
    cache: MutableMapping[str, JevDecision] | None = None,
    long_context: bool = False,
    verify_order: bool = False,
) -> dict[str, Any]:
    """Shadow-judge a diff-risk payload via ``shadow_judge``."""
    return shadow_judge(
        payload,
        kind="diff_risk",
        live=live,
        transport=transport,
        model=model,
        base_url=base_url,
        timeout_s=timeout_s,
        max_retries=max_retries,
        cache=cache,
        long_context=long_context,
        verify_order=verify_order,
    )


DEFAULT_DONE_RECEIPT_KEYS = (
    "receipts",
    "tests",
    "live_jev_smoke",
    "pytest_summary",
    "pytest_exit_code",
    "test_command",
    "test_rc",
    "pr_url",
    "commit_sha",
    "head_sha",
    "commit",
    "live_smoke_receipt",
    "verification_receipt",
)


def build_done_audit_questions() -> list[dict[str, Any]]:
    """Return calibrated done_audit rubric with companion noul abstention."""
    return [
        {
            "id": "claims_match_receipts",
            "type": "noul",
            "instructions": (
                "Assess whether the completion claims in this DONE.json are supported "
                "by concrete structured fields included inside the payload (such as "
                "exit_code==0, test counts, PR URL, commit SHA, release URL, or smoke "
                "status=='ok'). Answer high when concrete receipts are present and "
                "consistent with the claimed status/summary; answer low when claims are "
                "unverified, exaggerated, missing receipts, or contradicted by fields."
            ),
        },
        {
            "id": "unit_only_claiming_live",
            "type": "noul",
            "instructions": (
                "Does this DONE.json explicitly claim live/production verification "
                "when only unit or mocked tests are present?"
            ),
        },
        {
            "id": "evidence_sufficient",
            "type": "noul",
            "instructions": (
                "Is enough receipt evidence present in DONE.json to make a confident "
                "pass/fail audit judgment without abstaining?"
            ),
        },
    ]


def mask_receipt_evidence(
    done_payload: Mapping[str, Any],
    *,
    keys: Sequence[str] = DEFAULT_DONE_RECEIPT_KEYS,
    mask_token: str = "[MASKED_RECEIPT]",
) -> dict[str, Any]:
    """Return a copy of done_payload with cited receipt fields masked out.

    Used for causal mask deletion checks: removing real receipt evidence should
    cause ``claims_match_receipts`` to drop sharply relative to the unmasked call.
    """
    masked = dict(done_payload)
    for k in keys:
        if k in masked and masked[k] is not None:
            masked[k] = mask_token
    return masked


def _extract_noul_from_answers(answers: Any, qid: str) -> float | None:
    """Safely extract a numeric noul probability from a response answers map."""
    if not isinstance(answers, Mapping):
        return None
    node = answers.get(qid)
    if isinstance(node, Mapping) and "noul" in node:
        val = node["noul"]
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
            return float(val)
    return None


def audit_done_receipt_payload(
    done_payload: Mapping[str, Any],
    *,
    live: bool = False,
    transport: Callable[..., Any] | None = None,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    verify_order: bool = False,
    check_causal_mask: bool = False,
    mask_drop_threshold: float = 0.25,
    high: float = 0.70,
    low: float = 0.30,
) -> dict[str, Any]:
    """Run calibrated done_audit on a DONE.json payload with optional causal mask check."""
    state: dict[str, Any] = {
        "task": "done_receipt_audit",
        "done_json": dict(done_payload),
    }
    questions = build_done_audit_questions()

    if not live and transport is None:
        return {
            "gate": "done_audit",
            "mode": "dry_run",
            "jev_invoked": False,
            "jev_status": "unavailable",
            "fallback_reason": "dry_run",
            "requested_model": model,
            "answered_model": None,
            "latency_ms": 0,
            "input_tokens": None,
            "state_digest": compute_state_digest(state),
            "verdicts": {},
            "claims_match_receipts": None,
            "claims_abstention": "uncertain",
            "evidence_sufficient": None,
            "causal_mask": None,
        }

    decision = ask_pack(
        state,
        questions,
        model=model,
        base_url=base_url,
        verify_order=verify_order,
        opener=transport,
    )
    invoked = decision.attempts > 0
    if decision.status != "ok" or decision.answer is None:
        return {
            "gate": "done_audit",
            "mode": "live" if live else "transport",
            "jev_invoked": invoked,
            "jev_status": decision.status,
            "fallback_reason": decision.fallback_reason,
            "requested_model": decision.requested_model,
            "answered_model": decision.answered_model,
            "latency_ms": decision.latency_ms,
            "input_tokens": decision.input_tokens,
            "state_digest": decision.state_digest,
            "verdicts": {},
            "claims_match_receipts": None,
            "claims_abstention": "uncertain",
            "evidence_sufficient": None,
            "causal_mask": None,
        }

    answers = decision.answer.get("answers", {})
    claims_p = _extract_noul_from_answers(answers, "claims_match_receipts")
    unit_live_p = _extract_noul_from_answers(answers, "unit_only_claiming_live")
    ev_suff_p = _extract_noul_from_answers(answers, "evidence_sufficient")

    verdicts: dict[str, float] = {}
    if claims_p is not None:
        verdicts["claims_match_receipts"] = claims_p
    if unit_live_p is not None:
        verdicts["unit_only_claiming_live"] = unit_live_p
    if ev_suff_p is not None:
        verdicts["evidence_sufficient"] = ev_suff_p

    abstention = (
        check_companion_noul(claims_p, high=high, low=low)
        if claims_p is not None
        else "uncertain"
    )
    if ev_suff_p is not None and ev_suff_p <= low:
        abstention = "uncertain"

    causal_mask: dict[str, Any] | None = None
    if check_causal_mask and claims_p is not None:
        masked_state: dict[str, Any] = {
            "task": "done_receipt_audit",
            "done_json": mask_receipt_evidence(done_payload),
        }
        masked_decision = ask_pack(
            masked_state,
            questions,
            model=model,
            base_url=base_url,
            verify_order=verify_order,
            opener=transport,
        )
        masked_answers = masked_decision.answer.get("answers", {}) if masked_decision.answer else {}
        masked_p = _extract_noul_from_answers(masked_answers, "claims_match_receipts")
        drop = (claims_p - masked_p) if masked_p is not None else None
        causal_mask = {
            "unmasked_claims": claims_p,
            "masked_claims": masked_p,
            "drop": drop,
            "passed": (drop is not None and drop >= mask_drop_threshold),
            "threshold": mask_drop_threshold,
            "masked_status": masked_decision.status,
        }

    return {
        "gate": "done_audit",
        "mode": "live" if live else "transport",
        "jev_invoked": invoked,
        "jev_status": decision.status,
        "fallback_reason": decision.fallback_reason,
        "requested_model": decision.requested_model,
        "answered_model": decision.answered_model,
        "latency_ms": decision.latency_ms,
        "input_tokens": decision.input_tokens,
        "state_digest": decision.state_digest,
        "verdicts": verdicts,
        "claims_match_receipts": (claims_p >= high) if claims_p is not None else None,
        "claims_abstention": abstention,
        "evidence_sufficient": (ev_suff_p >= high) if ev_suff_p is not None else None,
        "review_needed": bool(decision.answer.get("review_needed", False)),
        "causal_mask": causal_mask,
    }


def _cmd_status(*, local_config_path: str | os.PathLike[str] = LOCAL_CONFIG_PATH) -> int:
    """Print configuration status without ever revealing key contents."""
    key, source = resolve_api_key(local_config_path=local_config_path)
    out = {
        "configured": key is not None,
        "source": source,
        "default_model": DEFAULT_MODEL,
    }
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


def _update_local_config_pointer(
    key_file_path: Path,
    *,
    local_config_path: Path = LOCAL_CONFIG_PATH,
) -> None:
    """Store jev_key_file pointer in gitignored local config JSON."""
    data: dict[str, Any] = {}
    if local_config_path.is_file():
        try:
            loaded = json.loads(local_config_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, Mapping):
                data = dict(loaded)
        except (OSError, json.JSONDecodeError, ValueError):
            data = {}
    data["jev_key_file"] = str(key_file_path.resolve())
    local_config_path.parent.mkdir(parents=True, exist_ok=True)
    local_config_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _cmd_configure_key(
    from_file: str,
    *,
    persist_env: bool = False,
    local_config_path: str | os.PathLike[str] = LOCAL_CONFIG_PATH,
) -> int:
    """Validate and configure a key from a file without printing the secret."""
    key_path = Path(from_file)
    key = _read_key_file(key_path)
    if not key:
        print(json.dumps({"configured": False, "error": "missing_or_empty_key_file"}))
        return 1

    cfg_path = Path(local_config_path)
    _update_local_config_pointer(key_path, local_config_path=cfg_path)
    source = "local_config"

    if persist_env and os.name == "nt":
        subprocess.run(
            ["setx", "JEV_API_KEY_FILE", str(key_path.resolve())],
            check=False,
            capture_output=True,
            text=True,
        )
        source = "env_file"

    print(
        json.dumps(
            {
                "configured": True,
                "length": len(key),
                "source": source,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Batched structured evaluation API adapter")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Validate and emit planned request without network or key access (default).",
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="Execute a live API request (requires JEV_API_KEY).",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Model identifier to request.")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="API base URL.")
    parser.add_argument(
        "--verify-order",
        action="store_true",
        help="Re-query choice questions with rotated option order to check stability.",
    )
    parser.add_argument(
        "--long-context",
        action="store_true",
        help="Include long-context opt-in header.",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("status", help="Show key configuration status without revealing secrets.")
    cfg = sub.add_parser("configure-key", help="Configure key file pointer without printing secrets.")
    cfg.add_argument("--from-file", required=True, help="Path to file containing the API key.")
    cfg.add_argument(
        "--persist-env",
        action="store_true",
        help="Also persist JEV_API_KEY_FILE in user environment on Windows.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint; defaults to --dry-run (zero network, zero key reads)."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.command == "status":
        return _cmd_status()
    if args.command == "configure-key":
        return _cmd_configure_key(args.from_file, persist_env=bool(args.persist_env))

    sample_state: dict[str, Any] = {"task": "routing_probe"}
    sample_questions: list[dict[str, Any]] = [
        {"id": "route", "type": "choice", "criteria": ["local", "escalate"]}
    ]

    if not args.live:
        summary = {
            "mode": "dry_run",
            "model": args.model,
            "base_url": args.base_url,
            "verify_order": bool(args.verify_order),
            "long_context": bool(args.long_context),
            "state_digest": compute_state_digest(sample_state),
            "network_called": False,
        }
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0

    decision = ask_pack(
        sample_state,
        sample_questions,
        model=args.model,
        base_url=args.base_url,
        long_context=bool(args.long_context),
        verify_order=bool(args.verify_order),
    )
    out = {
        "status": decision.status,
        "requested_model": decision.requested_model,
        "answered_model": decision.answered_model,
        "state_digest": decision.state_digest,
        "latency_ms": decision.latency_ms,
        "attempts": decision.attempts,
        "input_tokens": decision.input_tokens,
        "fallback_reason": decision.fallback_reason,
        "answer": decision.answer,
    }
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if decision.status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
