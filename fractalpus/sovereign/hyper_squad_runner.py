"""Hyper-parallel sovereign micro-mind squad runner (pure Python 3.10+ stdlib).

Executes 100-1,000+ concurrent ephemeral micro-minds over OpenRouter (or custom
sync/async transports) with:

- Zero invented concurrency caps: headroom derives strictly from OS RAM/CPU
  availability and dynamic AIMD HTTP 429/502/503/504 RFC 9110 ``Retry-After``
  backpressure.
- Pre-egress secret and local user-path redaction with tamper-evident SHA-256
  receipt chains via ``SovereignPortalSession``.
- Signature-defensive ``select_provider_route`` integration for price-sorted
  OpenRouter provider routing without ``max_price`` throttling in uncapped mode.
- Jev 3-outcome perturbation-gate aggregation (``act`` / ``escalate`` / ``hold``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import inspect
import json
import math
import os
from pathlib import Path
import time
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request
import uuid

from fractalpus.astra_pool.cli import dispatch_bus_manifest_to_astra
from fractalpus.budget.ledger import (
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    OPENROUTER_ENDPOINT,
    InsufficientBudgetError,
    estimate_openrouter_cost_usd,
)
from fractalpus.intel.openrouter_client import (
    OPENROUTER_REFERER,
    OPENROUTER_TITLE,
    resolve_openrouter_key,
)
from fractalpus.intel.provider_router import select_provider_route
from fractalpus.sovereign.ephemeral_mind import (
    EphemeralMindReceipt,
    EphemeralMindSpec,
    IndividualCartridge,
    _compile_persona_prompt_lazy,
    validate_output_schema,
)
from fractalpus.sovereign.yin_yang_portal import (
    SovereignPortalSession,
    evaluate_perturbation_gate,
    verify_receipt_chain,
)

__all__ = [
    "AIMDBackpressureController",
    "HyperSquadAccounting",
    "HyperSquadResult",
    "HyperSquadRunner",
    "NormalMixtureBAIRacer",
    "aggregate_jev_three_outcomes",
    "calibrate_sigma_from_pilot",
    "compile_persona_prompt",
    "normalize_persona_code",
]

_DEFAULT_A1_PERSONA_POOL: tuple[str, ...] = (
    "+++++",
    "-++++",
    "+-+-+",
    "+-+++",
)
_DEFAULT_A2_ORION_POLE = "+-+-+"
_BIG_FIVE_ATTRS: tuple[str, ...] = (
    "extraversion",
    "agreeableness",
    "conscientiousness",
    "neuroticism",
    "openness",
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


class _FallbackNormalMixtureBAIRacer:
    """Pure-stdlib Normal-Mixture Confidence Sequence BAI Racer (Makino & Sakai Eq. 1).

    For arm ``i`` among ``K`` arms after ``n`` live observations:
      - Bonferroni ``delta' = alpha / max(1, K - 1)``
      - Width ``w(n) = sigma * sqrt(((n + rho) / (n ** 2)) * ln((n + rho) / (rho * (delta' ** 2))))``
    """

    def __init__(
        self,
        arm_ids: Sequence[str],
        *,
        sigma: float = 1.0,
        rho: float = 30.0,
        alpha: float = 0.05,
        epsilon: float = 0.0,
    ) -> None:
        cleaned_ids = list(dict.fromkeys(str(a) for a in arm_ids))
        if not cleaned_ids:
            raise ValueError("NormalMixtureBAIRacer requires at least one arm_id")
        if not math.isfinite(float(sigma)) or float(sigma) <= 0.0:
            raise ValueError("sigma must be a finite float > 0")
        if not math.isfinite(float(rho)) or float(rho) <= 0.0:
            raise ValueError("rho must be a finite float > 0")
        if not math.isfinite(float(alpha)) or not (0.0 < float(alpha) < 1.0):
            raise ValueError("alpha must be a finite float in (0, 1)")
        if not math.isfinite(float(epsilon)) or float(epsilon) < 0.0:
            raise ValueError("epsilon must be a finite float >= 0")

        self.arm_ids: tuple[str, ...] = tuple(cleaned_ids)
        self.sigma: float = float(sigma)
        self.rho: float = float(rho)
        self.alpha: float = float(alpha)
        self.epsilon: float = float(epsilon)

        self._counts: dict[str, int] = {a: 0 for a in self.arm_ids}
        self._sums: dict[str, float] = {a: 0.0 for a in self.arm_ids}
        self._eliminated: set[str] = set()
        self._elimination_receipts: dict[str, dict[str, Any]] = {}

    @property
    def delta_prime(self) -> float:
        return self.alpha / max(1, len(self.arm_ids) - 1)

    def confidence_width(self, n: int) -> float:
        if n <= 0:
            return float("inf")
        dp = self.delta_prime
        term = (n + self.rho) / (self.rho * (dp * dp))
        return self.sigma * math.sqrt(((n + self.rho) / float(n * n)) * math.log(term))

    def mean(self, arm_id: str) -> float:
        n = self._counts[arm_id]
        return self._sums[arm_id] / n if n > 0 else 0.0

    @property
    def active_arms(self) -> tuple[str, ...]:
        return tuple(a for a in self.arm_ids if a not in self._eliminated)

    @property
    def eliminated_arms(self) -> tuple[str, ...]:
        return tuple(a for a in self.arm_ids if a in self._eliminated)

    @property
    def winner(self) -> str | None:
        active = self.active_arms
        if len(active) == 1:
            return active[0]
        observed_active = [a for a in active if self._counts[a] > 0]
        if len(observed_active) < len(active) or not observed_active:
            return None
        leader = max(observed_active, key=lambda a: self.mean(a))
        leader_mean = self.mean(leader)
        leader_w = self.confidence_width(self._counts[leader])
        if self.epsilon > 0.0 and all(
            (leader_mean - self.mean(a)) + max(leader_w, self.confidence_width(self._counts[a]))
            <= self.epsilon
            for a in active
        ):
            return leader
        return None

    def record(self, arm_id: str, score: float) -> dict[str, Any]:
        if arm_id not in self._counts:
            raise KeyError(f"Unknown arm_id: {arm_id!r}")
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(float(score)):
            raise ValueError(f"score must be a finite number, got {score!r}")
        fscore = float(score)
        self._counts[arm_id] += 1
        self._sums[arm_id] += fscore

        newly_eliminated: list[str] = []
        active_observed = [a for a in self.active_arms if self._counts[a] > 0]
        if len(active_observed) >= 2:
            # Asynchronous anytime-valid elimination:
            # max_{i in A} (mu_i - w_i) - (mu_j + w_j) > 0
            best_lcb_arm = max(
                active_observed,
                key=lambda a: self.mean(a) - self.confidence_width(self._counts[a]),
            )
            best_lcb = self.mean(best_lcb_arm) - self.confidence_width(self._counts[best_lcb_arm])
            for candidate in list(active_observed):
                if candidate == best_lcb_arm:
                    continue
                cand_ucb = self.mean(candidate) + self.confidence_width(self._counts[candidate])
                if best_lcb - cand_ucb > 0.0:
                    self._eliminated.add(candidate)
                    newly_eliminated.append(candidate)
                    self._elimination_receipts[candidate] = {
                        "eliminated_arm": candidate,
                        "eliminated_by": best_lcb_arm,
                        "n_eliminated": self._counts[candidate],
                        "n_leader": self._counts[best_lcb_arm],
                        "ucb_eliminated": round(cand_ucb, 8),
                        "lcb_leader": round(best_lcb, 8),
                        "delta_prime": self.delta_prime,
                    }

        n = self._counts[arm_id]
        return {
            "arm_id": arm_id,
            "n": n,
            "mean": self.mean(arm_id),
            "confidence_width": self.confidence_width(n),
            "delta_prime": self.delta_prime,
            "newly_eliminated": newly_eliminated,
            "active_arms": list(self.active_arms),
            "eliminated_arms": list(self.eliminated_arms),
            "winner": self.winner,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_ids": list(self.arm_ids),
            "sigma": self.sigma,
            "rho": self.rho,
            "alpha": self.alpha,
            "epsilon": self.epsilon,
            "counts": dict(self._counts),
            "sums": dict(self._sums),
            "eliminated": sorted(self._eliminated),
            "elimination_receipts": dict(self._elimination_receipts),
        }

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.to_dict(), sort_keys=True, indent=2), encoding="utf-8")
        return target

    @classmethod
    def load(cls, path: str | Path) -> _FallbackNormalMixtureBAIRacer:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        racer = cls(
            data["arm_ids"],
            sigma=float(data["sigma"]),
            rho=float(data["rho"]),
            alpha=float(data["alpha"]),
            epsilon=float(data.get("epsilon", 0.0)),
        )
        racer._counts = {str(k): int(v) for k, v in data["counts"].items()}
        racer._sums = {str(k): float(v) for k, v in data["sums"].items()}
        racer._eliminated = {str(a) for a in data.get("eliminated", ())}
        racer._elimination_receipts = dict(data.get("elimination_receipts") or {})
        return racer


NormalMixtureBAIRacer: type[Any] = _FallbackNormalMixtureBAIRacer


def _create_bai_racer(
    arm_ids: Sequence[str],
    *,
    sigma: float = 1.0,
    rho: float = 30.0,
    alpha: float = 0.05,
    epsilon: float = 0.0,
) -> Any:
    """Instantiate ``bai_racing.NormalMixtureBAIRacer`` if available, else fallback."""
    try:
        from fractalpus.specialization.bai_racing import (  # type: ignore[import-not-found]
            NormalMixtureBAIRacer as _ExtBAIRacer,
        )
    except Exception:
        _ExtBAIRacer = None
    if _ExtBAIRacer is not None:
        try:
            return _ExtBAIRacer(arm_ids, sigma=sigma, rho=rho, alpha=alpha, epsilon=epsilon)
        except Exception:
            pass
    return _FallbackNormalMixtureBAIRacer(
        arm_ids,
        sigma=sigma,
        rho=rho,
        alpha=alpha,
        epsilon=epsilon,
    )

_RETRYABLE_HTTP_CODES = frozenset({429, 502, 503, 504})
_VALID_OUTCOMES = frozenset({"act", "escalate", "hold"})
_UNCAPPED_BUDGET_TOKENS = frozenset(
    {"", "unlimited", "none", "null", "uncapped", "inf", "infinity"}
)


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
        if self._current_window > self._peak_window:
            self._peak_window = self._current_window
        return self._current_window

    def on_rate_limit(self, retry_after_s: float | None = None) -> tuple[int, float]:
        """Apply multiplicative decrease and compute effective Retry-After delay."""
        prev_events = self._rate_limit_events
        self._current_window = max(1, int(self._current_window * self.multiplicative_beta))
        if self._current_window < self._min_window:
            self._min_window = self._current_window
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


@dataclass(frozen=True, slots=True)
class HyperSquadAccounting:
    """Transparent token, USD cost, retry, and concurrency accounting for a squad run."""

    daily_budget_usd: float | None
    uncapped: bool
    total_requests: int
    succeeded: int
    failed: int
    retries_429: int
    total_input_tokens: int
    total_output_tokens: int
    total_cost_usd: float
    peak_in_flight: int
    wall_clock_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "daily_budget_usd": self.daily_budget_usd,
            "uncapped": self.uncapped,
            "total_requests": self.total_requests,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "retries_429": self.retries_429,
            "total_input_tokens": self.total_input_tokens,
            "total_output_tokens": self.total_output_tokens,
            "total_cost_usd": self.total_cost_usd,
            "peak_in_flight": self.peak_in_flight,
            "wall_clock_ms": round(self.wall_clock_ms, 3),
        }


@dataclass(frozen=True, slots=True)
class HyperSquadResult:
    """Structured result emitted at completion of a hyper-parallel squad run."""

    ok: bool
    run_id: str
    total_minds: int
    succeeded_minds: int
    failed_minds: int
    receipts: tuple[EphemeralMindReceipt, ...]
    outcome_counts: dict[str, int]
    per_mind_outcomes: dict[str, str]
    aggregate_outcome: str
    portal_redactions: dict[str, int]
    portal_chain_verified: bool
    accounting: HyperSquadAccounting
    backpressure_telemetry: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "run_id": self.run_id,
            "total_minds": self.total_minds,
            "succeeded_minds": self.succeeded_minds,
            "failed_minds": self.failed_minds,
            "receipts": [r.to_dict() for r in self.receipts],
            "outcome_counts": dict(self.outcome_counts),
            "per_mind_outcomes": dict(self.per_mind_outcomes),
            "aggregate_outcome": self.aggregate_outcome,
            "portal_redactions": dict(self.portal_redactions),
            "portal_chain_verified": self.portal_chain_verified,
            "accounting": self.accounting.to_dict(),
            "backpressure_telemetry": dict(self.backpressure_telemetry),
        }


class HyperSquadRunner:
    """Async hyper-parallel orchestrator for ephemeral micro-mind squads."""

    def __init__(
        self,
        *,
        endpoint: str = OPENROUTER_ENDPOINT,
        model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        api_key: str | None = None,
        daily_budget_usd: float | str | None = None,
        auto_provider_routing: bool = True,
        redact_egress: bool = True,
        timeout_seconds: float = 30.0,
        max_retries: int = 3,
        jev_aggregator_fn: Callable[..., Any] | None = None,
        budget_hook: Any | None = None,
    ) -> None:
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            raise ValueError("max_retries must be a non-negative integer")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(float(timeout_seconds))
            or float(timeout_seconds) <= 0.0
        ):
            raise ValueError("timeout_seconds must be a finite number > 0")

        self.endpoint = str(endpoint)
        self.model = str(model)
        self.api_key = api_key
        self.daily_budget_usd: float | None = _normalize_daily_budget_usd(daily_budget_usd)
        self.auto_provider_routing = bool(auto_provider_routing)
        self.redact_egress = bool(redact_egress)
        self.timeout_seconds = float(timeout_seconds)
        self.max_retries = max_retries
        self.jev_aggregator_fn = jev_aggregator_fn
        self.budget_hook = budget_hook

    async def run_async(
        self,
        tasks: Sequence[EphemeralMindSpec | Mapping[str, Any]],
        *,
        client_fn: Callable[[dict[str, Any]], Any] | None = None,
        sleep_fn: Callable[[float], Any] | None = None,
        os_cpu_count: int | None = None,
        available_ram_mb: int | None = None,
    ) -> HyperSquadResult:
        """Dispatch all micro-mind tasks concurrently under dynamic AIMD backpressure."""
        t0 = time.perf_counter()
        run_id = f"hsquad-{uuid.uuid4().hex[:12]}"
        task_list = list(tasks)
        # Pre-validate and normalize all task specs BEFORE spawning any async tasks.
        coerced_tasks: list[tuple[EphemeralMindSpec, Any]] = [
            _coerce_task_spec(
                raw_task,
                idx,
                default_model=self.model,
                default_endpoint=self.endpoint,
                default_timeout=self.timeout_seconds,
                default_retries=self.max_retries,
                default_redact=self.redact_egress,
            )
            for idx, raw_task in enumerate(task_list)
        ]
        controller = AIMDBackpressureController(
            requested_tasks=len(coerced_tasks),
            os_cpu_count=os_cpu_count,
            available_ram_mb=available_ram_mb,
        )

        if not coerced_tasks:
            agg = aggregate_jev_three_outcomes(
                (),
                secret_redacted_count=0,
                jev_aggregator_fn=self.jev_aggregator_fn,
            )
            accounting = HyperSquadAccounting(
                daily_budget_usd=self.daily_budget_usd,
                uncapped=self.daily_budget_usd is None,
                total_requests=0,
                succeeded=0,
                failed=0,
                retries_429=0,
                total_input_tokens=0,
                total_output_tokens=0,
                total_cost_usd=0.0,
                peak_in_flight=0,
                wall_clock_ms=(time.perf_counter() - t0) * 1000.0,
            )
            return HyperSquadResult(
                ok=True,
                run_id=run_id,
                total_minds=0,
                succeeded_minds=0,
                failed_minds=0,
                receipts=(),
                outcome_counts=agg["outcome_counts"],
                per_mind_outcomes=agg["per_mind_outcomes"],
                aggregate_outcome=agg["aggregate_outcome"],
                portal_redactions={
                    "secret_redacted_count": 0,
                    "local_path_redacted_count": 0,
                },
                portal_chain_verified=True,
                accounting=accounting,
                backpressure_telemetry=controller.telemetry(),
            )

        route_cache: dict[str, dict[str, Any]] = {}

        def _get_route(model_name: str) -> dict[str, Any]:
            cached = route_cache.get(model_name)
            if cached is None:
                cached = _select_hyper_squad_provider_route(
                    model=model_name,
                    daily_budget_usd=self.daily_budget_usd,
                    auto_provider_routing=self.auto_provider_routing,
                )
                route_cache[model_name] = cached
            return cached

        def _portal_prepare_handler(_sanitized_req: dict[str, Any]) -> Mapping[str, Any]:
            return {
                "status": "prepared",
                "confidence": 1.0,
                "disagreement": 0.0,
                "perturbation_delta": 0.0,
            }

        portal_session = SovereignPortalSession(
            handlers={"ephemeral_mind": _portal_prepare_handler},
            fail_open=True,
        )
        secret_redacted_total = 0
        local_path_redacted_total = 0
        portal_chain_verified = True

        # Pre-check API key only when using real HTTP transport.
        default_api_key: str | None = None
        if client_fn is None:
            default_api_key = (self.api_key or "").strip() or resolve_openrouter_key()

        client_is_async = client_fn is not None and inspect.iscoroutinefunction(client_fn)
        sleep_is_async = sleep_fn is not None and inspect.iscoroutinefunction(sleep_fn)

        async def _async_sleep(delay: float) -> None:
            if sleep_fn is None:
                await asyncio.sleep(delay)
            elif sleep_is_async:
                await sleep_fn(delay)
            else:
                maybe_awaitable = sleep_fn(delay)
                if inspect.isawaitable(maybe_awaitable):
                    await maybe_awaitable

        condition = asyncio.Condition()
        in_flight = 0
        peak_in_flight = 0

        total_requests = 0
        succeeded = 0
        failed = 0
        retries_429 = 0
        total_input_tokens = 0
        total_output_tokens = 0
        total_cost_usd = 0.0
        reserved_cost_usd = 0.0

        loop = asyncio.get_running_loop()
        needs_executor = client_fn is None or not client_is_async
        executor: ThreadPoolExecutor | None = (
            ThreadPoolExecutor(max_workers=max(1, controller.current_window))
            if needs_executor
            else None
        )

        async def _acquire_slot() -> None:
            nonlocal in_flight, peak_in_flight
            async with condition:
                while in_flight >= controller.current_window:
                    await condition.wait()
                in_flight += 1
                if in_flight > peak_in_flight:
                    peak_in_flight = in_flight

        async def _release_slot() -> None:
            nonlocal in_flight
            async with condition:
                in_flight = max(0, in_flight - 1)
                condition.notify_all()

        async def _execute_one(
            idx: int,
            spec: EphemeralMindSpec,
            task_input: Any,
        ) -> EphemeralMindReceipt:
            nonlocal secret_redacted_total, local_path_redacted_total, portal_chain_verified
            nonlocal total_requests, succeeded, failed, retries_429
            nonlocal total_input_tokens, total_output_tokens, total_cost_usd, reserved_cost_usd

            mind_t0 = time.perf_counter()
            mind_id = spec.mind_id or f"{run_id}-m{idx:04d}"
            resolved_model = spec.resolved_model()
            effective_redact = self.redact_egress and spec.redact_egress
            route = _get_route(resolved_model)

            system_text = spec.cartridge.render_system_prompt()
            user_payload: dict[str, Any] = {
                "context_slice": spec.context_slice,
            }
            if task_input is not None:
                user_payload["task_input"] = task_input
            if spec.output_schema is not None:
                user_payload["required_output_schema"] = dict(spec.output_schema)

            reasoning_cfg: dict[str, Any] | None = (
                {"effort": spec.cartridge.reasoning_effort}
                if spec.cartridge.reasoning_effort != "none"
                else (
                    dict(route["reasoning"])
                    if isinstance(route.get("reasoning"), Mapping)
                    else None
                )
            )

            provider_for_request = dict(route["provider"])
            if self.auto_provider_routing and (
                spec.output_schema is not None or reasoning_cfg is not None
            ):
                provider_for_request.setdefault("require_parameters", True)

            if effective_redact:
                # Redact structured user_payload BEFORE JSON serialization so
                # Windows backslashes in local paths match unescaped regexes.
                portal_res = portal_session.dispatch(
                    "ephemeral_mind",
                    {
                        "mind_id": mind_id,
                        "system_text": system_text,
                        "user_payload": user_payload,
                        "provider": provider_for_request,
                    },
                    fail_open=True,
                )
                secret_redacted_total += portal_res.secret_redacted_count
                local_path_redacted_total += portal_res.local_path_redacted_count
                portal_chain_verified = portal_chain_verified and portal_res.chain_verified
                sanitized_system = str(portal_res.sanitized_request.get("system_text") or "")
                sanitized_user_payload = portal_res.sanitized_request.get("user_payload")
                sanitized_provider = dict(
                    portal_res.sanitized_request.get("provider") or provider_for_request
                )
            else:
                sanitized_system = system_text
                sanitized_user_payload = user_payload
                sanitized_provider = provider_for_request

            user_text = json.dumps(
                sanitized_user_payload, sort_keys=True, ensure_ascii=False, default=str
            )
            sanitized_payload: dict[str, Any] = {
                "model": resolved_model,
                "messages": [
                    {"role": "system", "content": sanitized_system},
                    {"role": "user", "content": user_text},
                ],
                "temperature": spec.temperature,
                "provider": sanitized_provider,
            }
            if reasoning_cfg is not None:
                sanitized_payload["reasoning"] = reasoning_cfg
            if spec.max_tokens is not None:
                sanitized_payload["max_tokens"] = int(spec.max_tokens)
            if spec.output_schema is not None:
                sanitized_payload["response_format"] = {"type": "json_object"}

            effective_api_key = (spec.api_key or "").strip() or default_api_key
            if client_fn is None and not effective_api_key:
                failed += 1
                return EphemeralMindReceipt(
                    mind_id=mind_id,
                    cartridge_id=spec.cartridge.cartridge_id,
                    turns_used=0,
                    dissolved=True,
                    output=None,
                    output_schema_ok=False,
                    tokens_in=0,
                    tokens_out=0,
                    estimated_cost_usd=0.0,
                    latency_ms=(time.perf_counter() - mind_t0) * 1000.0,
                    lessons_extracted=("openrouter_key_missing",),
                    ok=False,
                    error="openrouter_key_missing",
                )

            est_in_tokens = max(1, len(json.dumps(sanitized_payload, ensure_ascii=False)) // 4)
            est_out_tokens = int(spec.max_tokens or 256)
            est_call_usd = float(
                estimate_openrouter_cost_usd(
                    est_in_tokens, est_out_tokens, model=resolved_model
                )
                or 0.0
            )
            effective_max_retries = spec.max_retries
            retries_used = 0
            raw_resp: dict[str, Any] | None = None
            last_error: str | None = None
            lessons: list[str] = []
            budget_token: Any = None

            try:
                for attempt in range(effective_max_retries + 1):
                    await _acquire_slot()
                    slot_held = True
                    reserved_this_attempt = 0.0
                    try:
                        if self.budget_hook is not None:
                            try:
                                budget_token = self.budget_hook.reserve(est_call_usd)
                            except InsufficientBudgetError as exc:
                                failed += 1
                                last_error = str(exc)
                                lessons.append("daily_budget_exceeded")
                                return EphemeralMindReceipt(
                                    mind_id=mind_id,
                                    cartridge_id=spec.cartridge.cartridge_id,
                                    turns_used=attempt,
                                    dissolved=True,
                                    output=None,
                                    output_schema_ok=False,
                                    tokens_in=0,
                                    tokens_out=0,
                                    estimated_cost_usd=0.0,
                                    latency_ms=(time.perf_counter() - mind_t0) * 1000.0,
                                    lessons_extracted=tuple(dict.fromkeys(lessons)),
                                    ok=False,
                                    error=last_error,
                                    retries_used=retries_used,
                                )
                        elif self.daily_budget_usd is not None:
                            if (
                                total_cost_usd + reserved_cost_usd + est_call_usd
                                > self.daily_budget_usd
                            ):
                                failed += 1
                                last_error = (
                                    f"daily_budget_exceeded:"
                                    f"{total_cost_usd + reserved_cost_usd:.8f}"
                                    f"+{est_call_usd:.8f}>{self.daily_budget_usd:.8f}"
                                )
                                lessons.append("daily_budget_exceeded")
                                return EphemeralMindReceipt(
                                    mind_id=mind_id,
                                    cartridge_id=spec.cartridge.cartridge_id,
                                    turns_used=attempt,
                                    dissolved=True,
                                    output=None,
                                    output_schema_ok=False,
                                    tokens_in=0,
                                    tokens_out=0,
                                    estimated_cost_usd=0.0,
                                    latency_ms=(time.perf_counter() - mind_t0) * 1000.0,
                                    lessons_extracted=tuple(dict.fromkeys(lessons)),
                                    ok=False,
                                    error=last_error,
                                    retries_used=retries_used,
                                )
                            reserved_cost_usd += est_call_usd
                            reserved_this_attempt = est_call_usd

                        total_requests += 1
                        if client_fn is not None:
                            if client_is_async:
                                resp_obj = await client_fn(sanitized_payload)
                            else:
                                assert executor is not None
                                resp_obj = await loop.run_in_executor(
                                    executor, client_fn, sanitized_payload
                                )
                                if inspect.isawaitable(resp_obj):
                                    resp_obj = await resp_obj
                        else:
                            assert executor is not None and effective_api_key is not None
                            resp_obj = await loop.run_in_executor(
                                executor,
                                lambda: _http_post_json(
                                    spec.endpoint,
                                    sanitized_payload,
                                    api_key=effective_api_key,
                                    timeout_seconds=spec.timeout_seconds,
                                ),
                            )

                        if not isinstance(resp_obj, Mapping):
                            raise ValueError("Chat completions response was not a JSON object")
                        raw_resp = dict(resp_obj)
                        controller.on_success()
                        break
                    except Exception as exc:
                        is_rl, retry_after_s = _extract_rate_limit_info(exc)
                        if isinstance(exc, urllib_error.HTTPError):
                            try:
                                exc.close()
                            except Exception:
                                pass
                            fp = getattr(exc, "fp", None)
                            if fp is not None:
                                try:
                                    fp.close()
                                except Exception:
                                    pass
                        if budget_token is not None and self.budget_hook is not None:
                            self.budget_hook.rollback(
                                budget_token,
                                reason="rate_limit_retry" if is_rl else "transport_error",
                            )
                            budget_token = None
                        if is_rl:
                            _new_window, delay = controller.on_rate_limit(retry_after_s)
                            if attempt < effective_max_retries:
                                retries_used += 1
                                retries_429 += 1
                                if reserved_this_attempt:
                                    reserved_cost_usd = max(
                                        0.0, reserved_cost_usd - reserved_this_attempt
                                    )
                                    reserved_this_attempt = 0.0
                                await _release_slot()
                                slot_held = False
                                await _async_sleep(delay)
                                continue
                        failed += 1
                        if retries_used > 0:
                            lessons.append(f"rate_limit_retries:{retries_used}")
                        lessons.append(f"transport_error:{type(exc).__name__}")
                        return EphemeralMindReceipt(
                            mind_id=mind_id,
                            cartridge_id=spec.cartridge.cartridge_id,
                            turns_used=attempt + 1,
                            dissolved=True,
                            output=None,
                            output_schema_ok=False,
                            tokens_in=0,
                            tokens_out=0,
                            estimated_cost_usd=0.0,
                            latency_ms=(time.perf_counter() - mind_t0) * 1000.0,
                            lessons_extracted=tuple(dict.fromkeys(lessons)),
                            ok=False,
                            error=f"hyper_squad_request_failed: {exc}",
                            retries_used=retries_used,
                        )
                    finally:
                        if reserved_this_attempt:
                            reserved_cost_usd = max(0.0, reserved_cost_usd - reserved_this_attempt)
                        if slot_held:
                            await _release_slot()

                assert raw_resp is not None
                usage = raw_resp.get("usage") if isinstance(raw_resp.get("usage"), Mapping) else {}
                tokens_in = int(usage.get("prompt_tokens") or 0)
                tokens_out = int(usage.get("completion_tokens") or 0)
                est_cost = float(
                    estimate_openrouter_cost_usd(tokens_in, tokens_out, model=resolved_model)
                    or 0.0
                )
                total_input_tokens += tokens_in
                total_output_tokens += tokens_out
                total_cost_usd += est_cost
                if budget_token is not None and self.budget_hook is not None:
                    self.budget_hook.settle(
                        budget_token,
                        actual_usd=est_cost,
                        input_tokens=tokens_in,
                        output_tokens=tokens_out,
                    )
                    budget_token = None
            finally:
                if budget_token is not None and self.budget_hook is not None:
                    self.budget_hook.rollback(budget_token, reason="cancelled_or_aborted")
                    budget_token = None

            provider_err = raw_resp.get("error")
            choices = raw_resp.get("choices")
            has_valid_choices = (
                isinstance(choices, list)
                and len(choices) > 0
                and isinstance(choices[0], Mapping)
            )
            if provider_err or not has_valid_choices:
                failed += 1
                if provider_err:
                    if isinstance(provider_err, Mapping):
                        err_detail = str(provider_err.get("message") or provider_err)
                    else:
                        err_detail = str(provider_err)
                    err_msg = f"provider_error: {err_detail}"
                    lessons.append("provider_error")
                else:
                    err_msg = "provider_error: missing_or_empty_choices"
                    lessons.append("missing_choices")
                if retries_used > 0:
                    lessons.append(f"rate_limit_retries:{retries_used}")
                return EphemeralMindReceipt(
                    mind_id=mind_id,
                    cartridge_id=spec.cartridge.cartridge_id,
                    turns_used=1 + retries_used,
                    dissolved=True,
                    output=None,
                    output_schema_ok=False,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    estimated_cost_usd=round(est_cost, 10),
                    latency_ms=(time.perf_counter() - mind_t0) * 1000.0,
                    lessons_extracted=tuple(dict.fromkeys(lessons)),
                    ok=False,
                    error=err_msg,
                    retries_used=retries_used,
                )

            assistant_msg = choices[0].get("message", {})
            raw_content = assistant_msg.get("content")
            text = (raw_content if isinstance(raw_content, str) else "").strip()
            parsed_output: Any = text
            schema_ok = True

            if spec.output_schema is not None:
                try:
                    parsed_output = json.loads(_strip_json_fences(text))
                except json.JSONDecodeError as exc:
                    schema_ok = False
                    lessons.append(f"invalid_json_output:{exc.msg}")
                else:
                    schema_ok, schema_errors = validate_output_schema(
                        parsed_output, spec.output_schema
                    )
                    if not schema_ok:
                        lessons.extend(schema_errors)
            else:
                try:
                    parsed_output = json.loads(_strip_json_fences(text))
                except json.JSONDecodeError:
                    parsed_output = text

            if retries_used > 0:
                lessons.append(f"rate_limit_retries:{retries_used}")

            if schema_ok:
                succeeded += 1
            else:
                failed += 1

            return EphemeralMindReceipt(
                mind_id=mind_id,
                cartridge_id=spec.cartridge.cartridge_id,
                turns_used=1 + retries_used,
                dissolved=True,
                output=parsed_output,
                output_schema_ok=schema_ok,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                estimated_cost_usd=round(est_cost, 10),
                latency_ms=(time.perf_counter() - mind_t0) * 1000.0,
                lessons_extracted=tuple(dict.fromkeys(lessons)),
                ok=schema_ok,
                error=None if schema_ok else "output_schema_validation_failed",
                retries_used=retries_used,
            )

        async_tasks = [
            asyncio.create_task(_execute_one(idx, spec, task_input))
            for idx, (spec, task_input) in enumerate(coerced_tasks)
        ]
        try:
            receipts = list(await asyncio.gather(*async_tasks))
        except BaseException:
            pending = [t for t in async_tasks if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            raise
        finally:
            if executor is not None:
                executor.shutdown(wait=True)

        if portal_session.receipts:
            portal_chain_verified = portal_chain_verified and verify_receipt_chain(
                portal_session.receipts
            )

        agg = aggregate_jev_three_outcomes(
            receipts,
            secret_redacted_count=secret_redacted_total,
            jev_aggregator_fn=self.jev_aggregator_fn,
        )
        wall_clock_ms = (time.perf_counter() - t0) * 1000.0
        accounting = HyperSquadAccounting(
            daily_budget_usd=self.daily_budget_usd,
            uncapped=self.daily_budget_usd is None,
            total_requests=total_requests,
            succeeded=succeeded,
            failed=failed,
            retries_429=retries_429,
            total_input_tokens=total_input_tokens,
            total_output_tokens=total_output_tokens,
            total_cost_usd=round(total_cost_usd, 10),
            peak_in_flight=peak_in_flight,
            wall_clock_ms=wall_clock_ms,
        )
        return HyperSquadResult(
            ok=(failed == 0 and portal_chain_verified),
            run_id=run_id,
            total_minds=len(receipts),
            succeeded_minds=succeeded,
            failed_minds=failed,
            receipts=tuple(receipts),
            outcome_counts=agg["outcome_counts"],
            per_mind_outcomes=agg["per_mind_outcomes"],
            aggregate_outcome=agg["aggregate_outcome"],
            portal_redactions={
                "secret_redacted_count": secret_redacted_total,
                "local_path_redacted_count": local_path_redacted_total,
            },
            portal_chain_verified=portal_chain_verified,
            accounting=accounting,
            backpressure_telemetry=controller.telemetry(),
        )

    def run(
        self,
        tasks: Sequence[EphemeralMindSpec | Mapping[str, Any]],
        **kwargs: Any,
    ) -> HyperSquadResult:
        """Synchronously execute ``run_async`` (using a worker thread if a loop is active)."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.run_async(tasks, **kwargs))

        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(lambda: asyncio.run(self.run_async(tasks, **kwargs))).result()

    def dispatch_astra_manifest(
        self,
        manifest_path: str | Path,
        *,
        repo_root: str | Path | None = None,
        dry_run: bool = False,
        effort: str = "high",
        slot: str = "",
        wave_id: str = "",
        max_concurrency: int | None = None,
    ) -> dict[str, Any]:
        """Dispatch a bus launch manifest through the standalone Astra pool CLI adapter."""
        report = dispatch_bus_manifest_to_astra(
            manifest_path,
            repo_root=repo_root,
            dry_run=dry_run,
            effort=effort,
            slot=slot,
            wave_id=wave_id,
            max_concurrency=max_concurrency,
        )
        return {
            **report,
            "runner_model": self.model,
            "daily_budget_usd": self.daily_budget_usd,
        }

    async def run_dyadic_hyper_squad_async(
        self,
        task_input: Any,
        *,
        a1_personas: Sequence[Any] | None = None,
        a2_persona_code: str = _DEFAULT_A2_ORION_POLE,
        rounds: int = 1,
        regime: str = "divergent",
        craft_lens: str = "",
        output_schema: Mapping[str, Any] | None = None,
        bai_racer: Any | None = None,
        reward_fn: Callable[[EphemeralMindReceipt, Mapping[str, Any]], float] | None = None,
        client_fn: Callable[[dict[str, Any]], Any] | None = None,
        sleep_fn: Callable[[float], Any] | None = None,
        os_cpu_count: int | None = None,
        available_ram_mb: int | None = None,
        context_slice: Any = "",
        max_tokens: int | None = None,
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        """Run positional dyadic hyper-squad topology (``a_1 -> a_2`` or multi-round alternating).

        Stage 0 fans out parallel ``a_1`` ephemeral proposers governed strictly by
        ``AIMDBackpressureController`` (zero invented concurrency caps). Stage 1 feeds
        Stage 0 proposals into ``a_2`` antagonistic-curious synthesizers gated by the
        Jev 3-outcome perturbation gate (``act`` / ``escalate`` / ``hold``).
        All arms run ``ACTIVE`` with live ``NormalMixtureBAIRacer`` updates and zero
        ``SHADOW_EVAL`` purgatory.
        """
        if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 1:
            raise ValueError("rounds must be an integer >= 1")

        run_id = f"dyadic-{uuid.uuid4().hex[:12]}"
        a2_code = normalize_persona_code(a2_persona_code)
        raw_a1_pool = list(a1_personas) if a1_personas is not None else list(_DEFAULT_A1_PERSONA_POOL)
        a1_codes = [normalize_persona_code(p) for p in raw_a1_pool]
        if not a1_codes:
            raise ValueError("a1_personas must contain at least one persona")

        pair_ids = [f"{a1_code}__{a2_code}" for a1_code in a1_codes]
        racer = bai_racer if bai_racer is not None else _create_bai_racer(pair_ids)

        if bai_racer is not None:
            active_set = set(racer.active_arms)
            filtered_a1 = [c for c in a1_codes if f"{c}__{a2_code}" in active_set]
            if filtered_a1:
                a1_codes = filtered_a1

        def _default_reward(receipt: EphemeralMindReceipt, agg_info: Mapping[str, Any]) -> float:
            if not receipt.ok:
                return 0.0
            conf = 1.0
            dis = 0.0
            if isinstance(receipt.output, Mapping):
                if _is_valid_unit_score(receipt.output.get("confidence")):
                    conf = float(receipt.output["confidence"])
                if _is_valid_unit_score(receipt.output.get("disagreement")):
                    dis = float(receipt.output["disagreement"])
            base = max(0.0, min(1.0, conf * (1.0 - dis)))
            outcome = agg_info.get("aggregate_outcome", "hold")
            if outcome == "act":
                return base
            if outcome == "escalate":
                return base * 0.5
            return base * 0.1

        effective_reward_fn = reward_fn or _default_reward

        round_history: list[dict[str, Any]] = []
        bai_updates: list[dict[str, Any]] = []
        total_requests = 0
        total_succeeded = 0
        total_failed = 0
        total_retries_429 = 0
        total_input_tokens = 0
        total_output_tokens = 0
        total_cost_usd = 0.0
        peak_in_flight = 0
        wall_clock_ms = 0.0

        last_a1_res: HyperSquadResult | None = None
        last_a2_res: HyperSquadResult | None = None
        last_backpressure: dict[str, Any] = {}
        prior_a2_outputs: list[Any] = []

        for round_idx in range(1, rounds + 1):
            a1_tasks: list[dict[str, Any]] = []
            for idx, a1_code in enumerate(a1_codes):
                lens_suffix = f"\n{craft_lens.strip()}" if craft_lens.strip() else ""
                a1_cartridge = IndividualCartridge(
                    cartridge_id=f"dyad_a1_{idx}_{a1_code}",
                    specialty="dyadic_proposer",
                    system_prompt=(
                        f"You are proposer a_1 (round {round_idx}/{rounds}) in a dyadic hyper-squad."
                        f"{lens_suffix}"
                    ),
                    routing_mode="fast",
                    persona_code=a1_code,
                    dyadic_seat="a_1",
                )
                a1_ctx: dict[str, Any] = {
                    "base_context": context_slice,
                    "round": round_idx,
                    "seat": "a_1",
                    "regime": regime,
                }
                if prior_a2_outputs:
                    a1_ctx["prior_a2_feedback"] = prior_a2_outputs
                task_entry: dict[str, Any] = {
                    "cartridge": a1_cartridge,
                    "context_slice": a1_ctx,
                    "task_input": task_input,
                    "output_schema": dict(output_schema) if output_schema is not None else None,
                    "temperature": temperature,
                    "mind_id": f"{run_id}-r{round_idx}-a1-{idx:04d}",
                }
                if max_tokens is not None:
                    task_entry["max_tokens"] = int(max_tokens)
                a1_tasks.append(task_entry)

            a1_res = await self.run_async(
                a1_tasks,
                client_fn=client_fn,
                sleep_fn=sleep_fn,
                os_cpu_count=os_cpu_count,
                available_ram_mb=available_ram_mb,
            )
            last_a1_res = a1_res

            a1_proposals = [
                {
                    "a1_persona_code": a1_codes[i],
                    "pair_id": f"{a1_codes[i]}__{a2_code}",
                    "mind_id": receipt.mind_id,
                    "ok": receipt.ok,
                    "output": receipt.output,
                }
                for i, receipt in enumerate(a1_res.receipts)
            ]

            a2_lens = f"\n{craft_lens.strip()}" if craft_lens.strip() else ""
            a2_cartridge = IndividualCartridge(
                cartridge_id=f"dyad_a2_{a2_code}",
                specialty="dyadic_synthesizer",
                system_prompt=(
                    f"You are synthesizer a_2 (round {round_idx}/{rounds}) in a dyadic hyper-squad. "
                    f"Stress-test every proposal from a_1 and synthesize the strongest final output."
                    f"{a2_lens}"
                ),
                routing_mode="fast",
                persona_code=a2_code,
                dyadic_seat="a_2",
            )
            a2_task: dict[str, Any] = {
                "cartridge": a2_cartridge,
                "context_slice": {
                    "base_context": context_slice,
                    "round": round_idx,
                    "seat": "a_2",
                    "regime": regime,
                    "a1_proposals": a1_proposals,
                },
                "task_input": task_input,
                "output_schema": dict(output_schema) if output_schema is not None else None,
                "temperature": temperature,
                "mind_id": f"{run_id}-r{round_idx}-a2-0000",
            }
            if max_tokens is not None:
                a2_task["max_tokens"] = int(max_tokens)

            a2_res = await self.run_async(
                [a2_task],
                client_fn=client_fn,
                sleep_fn=sleep_fn,
                os_cpu_count=os_cpu_count,
                available_ram_mb=available_ram_mb,
            )
            last_a2_res = a2_res
            last_backpressure = a2_res.backpressure_telemetry

            prior_a2_outputs = [r.output for r in a2_res.receipts]

            for stage_res in (a1_res, a2_res):
                acc = stage_res.accounting
                total_requests += acc.total_requests
                total_succeeded += acc.succeeded
                total_failed += acc.failed
                total_retries_429 += acc.retries_429
                total_input_tokens += acc.total_input_tokens
                total_output_tokens += acc.total_output_tokens
                total_cost_usd += acc.total_cost_usd
                peak_in_flight = max(peak_in_flight, acc.peak_in_flight)
                wall_clock_ms += acc.wall_clock_ms

            agg_for_reward = {
                "aggregate_outcome": a2_res.aggregate_outcome,
                "outcome_counts": a2_res.outcome_counts,
            }
            a2_receipt = a2_res.receipts[0] if a2_res.receipts else None
            for i, a1_code in enumerate(a1_codes):
                pair_id = f"{a1_code}__{a2_code}"
                if a2_receipt is not None:
                    score = float(effective_reward_fn(a2_receipt, agg_for_reward))
                else:
                    score = 0.0
                if pair_id in getattr(racer, "active_arms", (pair_id,)):
                    update = racer.record(pair_id, score)
                    bai_updates.append({"round": round_idx, "pair_id": pair_id, "score": score, "update": update})

            round_history.append(
                {
                    "round": round_idx,
                    "a1_outcome": a1_res.aggregate_outcome,
                    "a2_outcome": a2_res.aggregate_outcome,
                    "a1_count": a1_res.total_minds,
                    "a2_count": a2_res.total_minds,
                }
            )

        topology_str = "->".join(["a_1->a_2"] * rounds)
        final_output = (
            last_a2_res.receipts[0].output
            if (last_a2_res is not None and last_a2_res.receipts)
            else None
        )
        ok = bool(
            last_a1_res is not None
            and last_a2_res is not None
            and total_failed == 0
            and last_a1_res.portal_chain_verified
            and last_a2_res.portal_chain_verified
        )
        return {
            "ok": ok,
            "run_id": run_id,
            "rounds": rounds,
            "topology": topology_str,
            "a1_results": last_a1_res.to_dict() if last_a1_res is not None else None,
            "a2_results": last_a2_res.to_dict() if last_a2_res is not None else None,
            "round_history": round_history,
            "aggregate_outcome": last_a2_res.aggregate_outcome if last_a2_res is not None else "hold",
            "outcome_counts": dict(last_a2_res.outcome_counts) if last_a2_res is not None else {"act": 0, "escalate": 0, "hold": 0},
            "final_output": final_output,
            "bai_updates": bai_updates,
            "bai_active_arms": list(racer.active_arms),
            "bai_eliminated_arms": list(racer.eliminated_arms),
            "bai_winner": racer.winner,
            "shadow_eval_count": 0,
            "accounting": {
                "daily_budget_usd": self.daily_budget_usd,
                "uncapped": self.daily_budget_usd is None,
                "total_requests": total_requests,
                "succeeded": total_succeeded,
                "failed": total_failed,
                "retries_429": total_retries_429,
                "total_input_tokens": total_input_tokens,
                "total_output_tokens": total_output_tokens,
                "total_cost_usd": round(total_cost_usd, 10),
                "peak_in_flight": peak_in_flight,
                "wall_clock_ms": round(wall_clock_ms, 3),
            },
            "backpressure_telemetry": last_backpressure,
        }

    def run_dyadic_hyper_squad(
        self,
        task_input: Any,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Synchronously execute ``run_dyadic_hyper_squad_async`` (safe inside active loops)."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.run_dyadic_hyper_squad_async(task_input, **kwargs))

        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(
                lambda: asyncio.run(self.run_dyadic_hyper_squad_async(task_input, **kwargs))
            ).result()
