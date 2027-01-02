"""Standalone extracted helpers for ``fractalpus.sovereign.hyper_squad_runner``.

Pure Python 3.10+ stdlib helpers covering persona normalization/compilation,
sigma calibration, rate-limit/header/HTTP/route utilities, OS RAM detection,
task spec coercion, AIMD backpressure control, and Jev 3-outcome aggregation.
"""

from __future__ import annotations

import ctypes
import inspect
import json
import math
import os
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib import request as urllib_request

from fractalpus.intel.openrouter_client import (
    OPENROUTER_REFERER,
    OPENROUTER_TITLE,
)
from fractalpus.intel.provider_router import select_provider_route
from fractalpus.sovereign.ephemeral_mind import (
    EphemeralMindReceipt,
    EphemeralMindSpec,
    IndividualCartridge,
    _compile_persona_prompt_lazy,
)
from fractalpus.sovereign.yin_yang_portal import evaluate_perturbation_gate

_BIG_FIVE_ATTRS: tuple[str, ...] = (
    "extraversion",
    "agreeableness",
    "conscientiousness",
    "neuroticism",
    "openness",
)
_RETRYABLE_HTTP_CODES = frozenset({429, 502, 503, 504})
_VALID_OUTCOMES = frozenset({"act", "escalate", "hold"})
_UNCAPPED_BUDGET_TOKENS = frozenset(
    {"", "unlimited", "none", "null", "uncapped", "inf", "infinity"}
)


def compile_persona_prompt(
    pole_code: str,
    *,
    seat: str = "a_2",
    regime: str = "divergent",
    craft_lens: str = "",
) -> str:
    """Lazy defensive adapter to ``fractalpus.specialization.personas.compile_persona_prompt``."""
    return _compile_persona_prompt_lazy(
        pole_code,
        seat=seat,
        regime=regime,
        craft_lens=craft_lens,
    )


def _axis_val_to_sign(val: Any) -> str:
    if isinstance(val, str):
        cleaned = val.strip()
        if cleaned in ("+", "-"):
            return cleaned
        try:
            num = float(cleaned)
        except ValueError as exc:
            raise ValueError(f"Unsupported Big-Five axis value: {val!r}") from exc
        if not math.isfinite(num):
            raise ValueError(f"Non-finite Big-Five axis value: {val!r}")
        return "+" if num >= 0.0 else "-"
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"Unsupported Big-Five axis value: {val!r}")
    num = float(val)
    if not math.isfinite(num):
        raise ValueError(f"Non-finite Big-Five axis value: {val!r}")
    return "+" if num >= 0.0 else "-"


def normalize_persona_code(persona: Any) -> str:
    """Normalize a 5-char pole code or duck-typed ``BigFiveProfileV1`` object to ``'+-+-+'``."""
    if isinstance(persona, str):
        cleaned = persona.strip()
        if len(cleaned) == 5 and all(ch in "+-" for ch in cleaned):
            return cleaned
        raise ValueError(
            f"persona_code must be a 5-character string of '+'/'-' in (E,A,C,N,O) order, got {persona!r}"
        )
    pole_attr = getattr(persona, "pole_code", None)
    if isinstance(pole_attr, str):
        cleaned = pole_attr.strip()
        if len(cleaned) == 5 and all(ch in "+-" for ch in cleaned):
            return cleaned
    if all(hasattr(persona, attr) for attr in _BIG_FIVE_ATTRS):
        return "".join(_axis_val_to_sign(getattr(persona, attr)) for attr in _BIG_FIVE_ATTRS)
    raise ValueError(
        f"Cannot normalize persona {persona!r}: expected 5-char pole_code string or "
        "object with .pole_code or Big-Five attributes."
    )


def calibrate_sigma_from_pilot(samples: Sequence[float]) -> float:
    """Lazy defensive adapter to ``bai_racing.calibrate_sigma_from_pilot`` with stdlib SD fallback."""
    try:
        from fractalpus.specialization.bai_racing import (  # type: ignore[import-not-found]
            calibrate_sigma_from_pilot as _ext_calibrate,
        )
    except Exception:
        _ext_calibrate = None
    if callable(_ext_calibrate):
        try:
            val = float(_ext_calibrate(samples))
            if math.isfinite(val) and val > 0.0:
                return val
        except Exception:
            pass

    vals = [
        float(s)
        for s in samples
        if not isinstance(s, bool) and isinstance(s, (int, float)) and math.isfinite(float(s))
    ]
    if len(vals) < 2:
        return 1.0
    mean = sum(vals) / len(vals)
    var = sum((x - mean) ** 2 for x in vals) / (len(vals) - 1)
    sd = math.sqrt(max(0.0, var))
    return sd if (math.isfinite(sd) and sd > 0.0) else 1.0


class _MEMORYSTATUSEX(ctypes.Structure):
    """Windows MEMORYSTATUSEX struct for pure-stdlib RAM availability detection."""

    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def _detect_available_ram_mb() -> int:
    """Detect available physical RAM in MiB using pure Python stdlib."""
    if os.name == "nt":
        try:
            status = _MEMORYSTATUSEX()
            status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            kernel32 = getattr(ctypes, "windll", None)
            if kernel32 is not None and kernel32.kernel32.GlobalMemoryStatusEx(
                ctypes.byref(status)
            ):
                avail_bytes = int(status.ullAvailPhys)
                if avail_bytes > 0:
                    return max(1, avail_bytes // (1024 * 1024))
        except Exception:
            pass
    else:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            try:
                for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("MemAvailable:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            avail_kb = int(parts[1])
                            if avail_kb > 0:
                                return max(1, avail_kb // 1024)
            except (OSError, ValueError):
                pass
    return 4096


def _normalize_daily_budget_usd(value: float | str | None) -> float | None:
    """Normalize an optional daily USD budget ceiling.

    ``None`` and case-insensitive uncapped tokens normalize to ``None``.
    Positive finite numeric values (or numeric strings) normalize to ``float``.
    Booleans, non-positive values, ``NaN``, ``Inf``, and invalid values raise
    ``ValueError``.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("daily_budget_usd must be a positive finite number or None, not bool.")
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in _UNCAPPED_BUDGET_TOKENS:
            return None
        try:
            numeric = float(cleaned)
        except ValueError as exc:
            raise ValueError(f"Invalid daily_budget_usd string: {value!r}") from exc
    elif isinstance(value, (int, float)):
        try:
            numeric = float(value)
        except OverflowError as exc:
            raise ValueError(f"Invalid daily_budget_usd value: {value!r}") from exc
    else:
        raise ValueError(f"Unsupported daily_budget_usd type: {type(value).__name__}")

    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ValueError(f"daily_budget_usd must be a positive finite number, got {value!r}.")
    return numeric


def _is_valid_unit_score(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    fval = float(value)
    return math.isfinite(fval) and 0.0 <= fval <= 1.0


def _strip_json_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return stripped


def _parse_retry_after_header(
    header_value: str | None,
    *,
    now_utc: datetime | None = None,
) -> float | None:
    """Parse RFC 9110 ``Retry-After`` (delta-seconds or HTTP-date).

    Returns ``None`` if absent or unparseable/non-finite so callers can fall back
    to exponential backoff. Negative finite values are normalized to ``0.0``.
    """
    if header_value is None:
        return None
    raw = str(header_value).strip()
    if not raw:
        return None
    try:
        parsed = float(raw)
        if math.isfinite(parsed):
            return max(0.0, parsed)
        return None
    except ValueError:
        pass
    try:
        target_dt = parsedate_to_datetime(raw)
        if target_dt.tzinfo is None:
            target_dt = target_dt.replace(tzinfo=timezone.utc)
        ref_now = now_utc or datetime.now(timezone.utc)
        delta = (target_dt - ref_now).total_seconds()
        if math.isfinite(delta):
            return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return None
    return None


def _get_header_case_insensitive(headers: Any, target_name: str) -> str | None:
    if headers is None:
        return None
    target_lower = target_name.lower()
    getter = getattr(headers, "get", None)
    if callable(getter):
        val = getter(target_name)
        if val is not None:
            return str(val)
        val_lower = getter(target_lower)
        if val_lower is not None:
            return str(val_lower)
    items_fn = getattr(headers, "items", None)
    if callable(items_fn):
        for k, v in items_fn():
            if str(k).lower() == target_lower and v is not None:
                return str(v)
    return None


def _extract_rate_limit_info(exc: BaseException) -> tuple[bool, float | None]:
    """Identify retryable HTTP 429/502/503/504 errors and extract Retry-After."""
    code = getattr(exc, "code", None)
    if isinstance(code, bool) or not isinstance(code, int):
        return False, None
    if code not in _RETRYABLE_HTTP_CODES:
        return False, None
    headers = getattr(exc, "headers", None)
    raw_retry_after = _get_header_case_insensitive(headers, "Retry-After")
    return True, _parse_retry_after_header(raw_retry_after)


def _select_hyper_squad_provider_route(
    *,
    model: str,
    daily_budget_usd: float | None,
    auto_provider_routing: bool,
) -> dict[str, Any]:
    """Call ``select_provider_route`` defensively across concurrent interface updates."""
    sig = inspect.signature(select_provider_route)
    params = sig.parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    call_kwargs: dict[str, Any] = {"task_kind": "hyper_squad"}
    if accepts_var_kw or "model" in params:
        call_kwargs["model"] = model
    if accepts_var_kw or "daily_budget_usd" in params:
        call_kwargs["daily_budget_usd"] = daily_budget_usd
    if accepts_var_kw or "auto_provider_routing" in params:
        call_kwargs["auto_provider_routing"] = bool(auto_provider_routing)

    route = dict(select_provider_route(**call_kwargs))
    provider = dict(route.get("provider") or {})
    if auto_provider_routing:
        provider["sort"] = "price"
        provider["allow_fallbacks"] = True
    else:
        provider["allow_fallbacks"] = False
    if daily_budget_usd is None:
        provider.pop("max_price", None)
    route["provider"] = provider
    return route


def _build_default_cartridge(task: Mapping[str, Any], idx: int) -> IndividualCartridge:
    raw_cartridge = task.get("cartridge")
    if isinstance(raw_cartridge, IndividualCartridge):
        return raw_cartridge
    if isinstance(raw_cartridge, Mapping):
        allowed = raw_cartridge.get("allowed_tools") or ()
        scars = raw_cartridge.get("evolved_scars") or ()
        return IndividualCartridge(
            cartridge_id=str(raw_cartridge.get("cartridge_id") or f"hyper_squad_{idx}"),
            specialty=str(raw_cartridge.get("specialty") or "hyper_squad_worker"),
            system_prompt=str(
                raw_cartridge.get("system_prompt")
                or "Return strictly valid JSON matching the requested schema."
            ),
            allowed_tools=tuple(str(t) for t in allowed),
            reasoning_effort=str(raw_cartridge.get("reasoning_effort") or "none"),
            routing_mode=str(raw_cartridge.get("routing_mode") or "fast"),
            evolved_scars=tuple(str(s) for s in scars),
            version=str(raw_cartridge.get("version") or "1.0.0"),
            persona_code=(
                str(raw_cartridge["persona_code"])
                if raw_cartridge.get("persona_code") is not None
                else None
            ),
            dyadic_seat=str(raw_cartridge.get("dyadic_seat") or "flexible"),
        )
    allowed = task.get("allowed_tools") or ()
    scars = task.get("evolved_scars") or ()
    return IndividualCartridge(
        cartridge_id=str(task.get("cartridge_id") or f"hyper_squad_{idx}"),
        specialty=str(task.get("specialty") or "hyper_squad_worker"),
        system_prompt=str(
            task.get("system_prompt")
            or "Return strictly valid JSON matching the requested schema."
        ),
        allowed_tools=tuple(str(t) for t in allowed),
        reasoning_effort=str(task.get("reasoning_effort") or "none"),
        routing_mode=str(task.get("routing_mode") or "fast"),
        evolved_scars=tuple(str(s) for s in scars),
        version=str(task.get("version") or "1.0.0"),
        persona_code=(
            str(task["persona_code"]) if task.get("persona_code") is not None else None
        ),
        dyadic_seat=str(task.get("dyadic_seat") or "flexible"),
    )


def _coerce_task_spec(
    task: EphemeralMindSpec | Mapping[str, Any],
    idx: int,
    *,
    default_model: str,
    default_endpoint: str,
    default_timeout: float,
    default_retries: int,
    default_redact: bool,
) -> tuple[EphemeralMindSpec, Any]:
    if isinstance(task, EphemeralMindSpec):
        return task, None
    if not isinstance(task, Mapping):
        raise TypeError(
            f"Task at index {idx} must be EphemeralMindSpec or Mapping, got {type(task).__name__}"
        )
    cartridge = _build_default_cartridge(task, idx)
    context_slice = task.get("context_slice", "")
    task_input = task.get("task_input")
    raw_schema = task.get("output_schema")
    output_schema = dict(raw_schema) if isinstance(raw_schema, Mapping) else None
    spec = EphemeralMindSpec(
        cartridge=cartridge,
        context_slice=context_slice,
        max_turns=int(task.get("max_turns", 1)),
        output_schema=output_schema,
        model=str(task.get("model") or default_model),
        endpoint=str(task.get("endpoint") or default_endpoint),
        temperature=float(task.get("temperature", 0.0)),
        max_tokens=int(task["max_tokens"]) if task.get("max_tokens") is not None else None,
        timeout_seconds=float(task.get("timeout_seconds", default_timeout)),
        max_retries=int(task.get("max_retries", default_retries)),
        redact_egress=bool(task.get("redact_egress", default_redact)),
        api_key=task.get("api_key"),
        mind_id=str(task["mind_id"]) if task.get("mind_id") is not None else None,
    )
    return spec, task_input


def _http_post_json(
    endpoint: str,
    payload: Mapping[str, Any],
    *,
    api_key: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib_request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": OPENROUTER_REFERER,
            "X-Title": OPENROUTER_TITLE,
            "Content-Type": "application/json",
        },
    )
    with urllib_request.urlopen(req, timeout=timeout_seconds) as resp:
        raw = resp.read().decode("utf-8")
    decoded = json.loads(raw)
    if not isinstance(decoded, dict):
        raise ValueError("Chat completions response was not a JSON object")
    return decoded


class AIMDBackpressureController:
    """Adaptive AIMD concurrency controller governed by OS headroom and HTTP backpressure.

    Scales concurrent async I/O micro-minds directly from available RAM and
    requested task volume (zero invented static concurrency ceilings), shrinking
    multiplicatively on HTTP 429/502/503/504 responses and recovering additively
    on each completed request.
    """

    def __init__(
        self,
        *,
        requested_tasks: int,
        os_cpu_count: int | None = None,
        available_ram_mb: int | None = None,
        ram_mb_per_mind: float = 4.0,
        additive_step: int = 4,
        multiplicative_beta: float = 0.5,
    ) -> None:
        if isinstance(requested_tasks, bool) or not isinstance(requested_tasks, int) or requested_tasks < 0:
            raise ValueError("requested_tasks must be a non-negative integer")
        if (
            isinstance(ram_mb_per_mind, bool)
            or not isinstance(ram_mb_per_mind, (int, float))
            or not math.isfinite(float(ram_mb_per_mind))
            or float(ram_mb_per_mind) <= 0.0
        ):
            raise ValueError("ram_mb_per_mind must be a finite number > 0")
        if isinstance(additive_step, bool) or not isinstance(additive_step, int) or additive_step < 1:
            raise ValueError("additive_step must be an integer >= 1")
        if (
            isinstance(multiplicative_beta, bool)
            or not isinstance(multiplicative_beta, (int, float))
            or not math.isfinite(float(multiplicative_beta))
            or not (0.0 < float(multiplicative_beta) < 1.0)
        ):
            raise ValueError("multiplicative_beta must be a finite float in (0.0, 1.0)")

        self.requested_tasks = requested_tasks
        self.os_cpu_count = max(
            1, int(os_cpu_count if os_cpu_count is not None else (os.cpu_count() or 1))
        )
        self.available_ram_mb = max(
            1,
            int(available_ram_mb if available_ram_mb is not None else _detect_available_ram_mb()),
        )
        self.ram_mb_per_mind = float(ram_mb_per_mind)
        self.additive_step = additive_step
        self.multiplicative_beta = float(multiplicative_beta)

        self.ram_headroom = max(1, int(self.available_ram_mb / self.ram_mb_per_mind))
        self.target_ceiling = max(1, min(max(1, self.requested_tasks), self.ram_headroom))

        self._current_window: int = self.target_ceiling
        self._peak_window: int = self._current_window
        self._min_window: int = self._current_window
        self._rate_limit_events: int = 0
        self._success_events: int = 0
        self._retry_after_total_s: float = 0.0

    @property
    def current_window(self) -> int:
        return self._current_window

    @property
    def peak_window(self) -> int:
        return self._peak_window

    @property
    def min_window(self) -> int:
        return self._min_window

    @property
    def rate_limit_events(self) -> int:
        return self._rate_limit_events

    @property
    def retry_after_total_s(self) -> float:
        return self._retry_after_total_s

    def on_success(self) -> int:
        """Apply additive increase up to ``target_ceiling`` and return new window."""
        self._success_events += 1
        self._current_window = min(self.target_ceiling, self._current_window + self.additive_step)
        self._peak_window = max(self._peak_window, self._current_window)
        return self._current_window

    def on_rate_limit(self, retry_after_s: float | None = None) -> tuple[int, float]:
        """Apply multiplicative decrease and compute effective Retry-After delay."""
        prev_events = self._rate_limit_events
        self._current_window = max(1, int(self._current_window * self.multiplicative_beta))
        self._min_window = min(self._min_window, self._current_window)
        self._rate_limit_events += 1

        if (
            retry_after_s is not None
            and not isinstance(retry_after_s, bool)
            and isinstance(retry_after_s, (int, float))
            and math.isfinite(float(retry_after_s))
        ):
            delay = max(0.0, float(retry_after_s))
        else:
            delay = 0.25 * (2 ** min(prev_events, 6))

        self._retry_after_total_s += delay
        return self._current_window, delay

    def telemetry(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of controller state and headroom."""
        return {
            "requested_tasks": self.requested_tasks,
            "os_cpu_count": self.os_cpu_count,
            "available_ram_mb": self.available_ram_mb,
            "ram_mb_per_mind": self.ram_mb_per_mind,
            "ram_headroom": self.ram_headroom,
            "target_ceiling": self.target_ceiling,
            "current_window": self._current_window,
            "peak_window": self._peak_window,
            "min_window": self._min_window,
            "additive_step": self.additive_step,
            "multiplicative_beta": self.multiplicative_beta,
            "success_events": self._success_events,
            "rate_limit_events": self._rate_limit_events,
            "retry_after_total_s": round(self._retry_after_total_s, 6),
        }


def aggregate_jev_three_outcomes(
    receipts: Sequence[EphemeralMindReceipt],
    *,
    secret_redacted_count: int = 0,
    jev_aggregator_fn: Callable[[Sequence[Mapping[str, Any]]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Aggregate ephemeral mind receipts into Jev 3-outcome decisions (act/escalate/hold)."""
    outcome_counts: dict[str, int] = {"act": 0, "escalate": 0, "hold": 0}
    per_mind_outcomes: dict[str, str] = {}

    if not receipts:
        return {
            "outcome_counts": outcome_counts,
            "per_mind_outcomes": per_mind_outcomes,
            "aggregate_outcome": "hold",
            "mean_confidence": 0.0,
            "mean_disagreement": 0.0,
            "mean_perturbation_delta": 0.0,
            "aggregator_mode": (
                "jev_s1" if jev_aggregator_fn is not None else "deterministic_perturbation_gate"
            ),
        }

    sum_conf = 0.0
    sum_dis = 0.0
    sum_delta = 0.0
    summaries: list[dict[str, Any]] = []

    for receipt in receipts:
        out_obj = receipt.output if (receipt.ok and isinstance(receipt.output, Mapping)) else None
        raw_conf = out_obj.get("confidence") if out_obj is not None else None
        raw_dis = out_obj.get("disagreement") if out_obj is not None else None
        raw_delta = out_obj.get("perturbation_delta") if out_obj is not None else None

        scores_valid = (
            receipt.ok
            and out_obj is not None
            and _is_valid_unit_score(raw_conf)
            and _is_valid_unit_score(raw_dis)
            and _is_valid_unit_score(raw_delta)
        )
        if scores_valid:
            conf = float(raw_conf)
            dis = float(raw_dis)
            delta = float(raw_delta)
            mind_outcome = evaluate_perturbation_gate(
                conf, dis, delta, secret_redacted_count
            )
        else:
            conf = 0.0
            dis = 1.0
            delta = 1.0
            mind_outcome = "hold"

        outcome_counts[mind_outcome] = outcome_counts.get(mind_outcome, 0) + 1
        per_mind_outcomes[receipt.mind_id] = mind_outcome
        sum_conf += conf
        sum_dis += dis
        sum_delta += delta
        summaries.append(
            {
                "mind_id": receipt.mind_id,
                "cartridge_id": receipt.cartridge_id,
                "ok": receipt.ok,
                "outcome": mind_outcome,
                "confidence": conf,
                "disagreement": dis,
                "perturbation_delta": delta,
                "error": receipt.error,
            }
        )

    count = len(receipts)
    mean_conf = round(sum_conf / count, 6)
    mean_dis = round(sum_dis / count, 6)
    mean_delta = round(sum_delta / count, 6)

    if jev_aggregator_fn is not None:
        aggregator_mode = "jev_s1"
        try:
            jev_resp = jev_aggregator_fn(summaries)
        except Exception:
            aggregate_outcome = "hold"
        else:
            if isinstance(jev_resp, Mapping):
                candidate = jev_resp.get("aggregate_outcome", jev_resp.get("outcome"))
                aggregate_outcome = candidate if candidate in _VALID_OUTCOMES else "hold"
            else:
                aggregate_outcome = "hold"
    else:
        aggregator_mode = "deterministic_perturbation_gate"
        aggregate_outcome = evaluate_perturbation_gate(
            mean_conf, mean_dis, mean_delta, secret_redacted_count
        )
        if outcome_counts["act"] == 0 and outcome_counts["hold"] > 0:
            aggregate_outcome = "hold"

    return {
        "outcome_counts": outcome_counts,
        "per_mind_outcomes": per_mind_outcomes,
        "aggregate_outcome": aggregate_outcome,
        "mean_confidence": mean_conf,
        "mean_disagreement": mean_dis,
        "mean_perturbation_delta": mean_delta,
        "aggregator_mode": aggregator_mode,
    }
