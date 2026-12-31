"""Exact Equation 1 Normal-Mixture Confidence-Sequence BAI Racer (Makino & Sakai, arXiv:2612.11008v1).

Implements anytime-valid Best-Arm Identification (BAI) racing over ACTIVE arms
with zero SHADOW_EVAL purgatory, mandatory Placebo Arm support, strict
``(persona_pair_id, position_slot, task_family)`` keying (banning global
``(builder, general)`` outcome laundering), tamper-evident elimination receipts,
and automatic negative-ledger logging for Placebo-beaten arms.

Pure Python 3.10+ stdlib module with zero external dependencies.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ._storage import _get_path_lock, _storage_file_lock
from .negative_ledger import DEFAULT_NEGATIVE_LEDGER_REL, append_placebo_demotion


@contextmanager
def _cross_process_path_lock(path: Path) -> Iterator[None]:
    """Acquire both in-process thread lock and cross-process advisory file lock."""
    with _get_path_lock(path):
        if _storage_file_lock is not None:
            with _storage_file_lock(path):
                yield
        else:
            yield

DEFAULT_PLACEBO_ARM_ID: str = "+++++__+++++|a_2|placebo"
DEFAULT_BAI_RHO: float = 30.0
DEFAULT_BAI_ALPHA: float = 0.05
DEFAULT_RETIREMENT_TTL_DAYS: int = 14

_LAUNDERED_KEY_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("builder", "general"),
        ("worker", "general"),
        ("*", "*"),
        ("*", "general"),
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _add_days_iso(ts_utc: str, days: int) -> str:
    raw = str(ts_utc or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return (dt + timedelta(days=int(days))).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def validate_bai_context_key(
    persona_pair_id: str,
    position_slot: str,
    task_family: str,
) -> tuple[str, str, str]:
    """Validate strict (persona_pair_id, position_slot, task_family) keying.

    Bans global outcome laundering such as ``(builder, general)`` or blank/wildcard keys.
    """
    pair = str(persona_pair_id or "").strip()
    slot = str(position_slot or "").strip().lower()
    fam = str(task_family or "").strip().lower()

    if not pair or pair == "*":
        raise ValueError("persona_pair_id must be a concrete non-empty identifier (no wildcards)")
    if not slot or slot == "*":
        raise ValueError("position_slot must be a concrete non-empty identifier (e.g. 'a_1', 'a_2')")
    if not fam or fam == "*":
        raise ValueError("task_family must be a concrete non-empty identifier (no wildcards)")
    if (pair.lower(), fam) in _LAUNDERED_KEY_PAIRS:
        raise ValueError(
            f"Banned global outcome laundering key ({pair!r}, {fam!r}); "
            "key strictly by concrete (persona_pair_id, position_slot, task_family)."
        )
    return (pair, slot, fam)


def format_bai_arm_key(
    persona_pair_id: str,
    position_slot: str,
    task_family: str,
) -> str:
    """Format a validated canonical BAI arm key."""
    pair, slot, fam = validate_bai_context_key(persona_pair_id, position_slot, task_family)
    return f"{pair}|{slot}|{fam}"


def parse_bai_arm_key(arm_id: str) -> tuple[str, str, str]:
    """Parse ``persona_pair_id|position_slot|task_family`` if structured, else fallback tuple."""
    parts = [p.strip() for p in str(arm_id).split("|")]
    if len(parts) == 3 and all(parts):
        return (parts[0], parts[1], parts[2])
    return (str(arm_id).strip(), "unscoped", "unscoped")


def _validate_finite_reward(value: Any, *, field_name: str = "score") -> float:
    """Validate that a reward/score is a finite numeric value (rejecting bool/NaN/Inf)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(  # noqa: TRY004
            f"{field_name} must be a finite number (not bool), got {value!r}"
        )
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return val


def _validate_bai_hyperparams(
    *,
    alpha: Any,
    rho: Any,
    sigma: Any | None = None,
    epsilon: Any = 0.0,
) -> tuple[float, float, float | None, float]:
    """Fail-closed validation for BAI hyperparameters (rejecting bool/non-finite/out-of-range)."""
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)):
        raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")  # noqa: TRY004
    alpha_f = float(alpha)
    if not math.isfinite(alpha_f) or not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")

    if isinstance(rho, bool) or not isinstance(rho, (int, float)):
        raise ValueError(f"rho must be finite and > 0, got {rho!r}")  # noqa: TRY004
    rho_f = float(rho)
    if not math.isfinite(rho_f) or rho_f <= 0.0:
        raise ValueError(f"rho must be finite and > 0, got {rho!r}")

    sigma_f: float | None = None
    if sigma is not None:
        if isinstance(sigma, bool) or not isinstance(sigma, (int, float)):
            raise ValueError(f"sigma must be finite and > 0, got {sigma!r}")
        sigma_f = float(sigma)
        if not math.isfinite(sigma_f) or sigma_f <= 0.0:
            raise ValueError(f"sigma must be finite and > 0, got {sigma!r}")

    if isinstance(epsilon, bool) or not isinstance(epsilon, (int, float)):
        raise ValueError(f"epsilon must be finite and >= 0, got {epsilon!r}")  # noqa: TRY004
    epsilon_f = float(epsilon)
    if not math.isfinite(epsilon_f) or epsilon_f < 0.0:
        raise ValueError(f"epsilon must be finite and >= 0, got {epsilon!r}")

    return alpha_f, rho_f, sigma_f, epsilon_f


def normal_mixture_cs_width(
    n: int,
    *,
    sigma: float,
    rho: float = DEFAULT_BAI_RHO,
    delta_prime: float,
) -> float:
    """Exact Makino & Sakai (arXiv:2612.11008v1) Equation 1 Normal-Mixture CS half-width:

        w(n) = sigma * sqrt(((n + rho) / n^2) * ln((n + rho) / (rho * delta_prime^2)))
    """
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ValueError(f"n must be >= 1, got {n!r}")
    if isinstance(sigma, bool) or not isinstance(sigma, (int, float)) or not math.isfinite(float(sigma)) or float(sigma) <= 0.0:
        raise ValueError(f"sigma must be finite and > 0, got {sigma!r}")
    if isinstance(rho, bool) or not isinstance(rho, (int, float)) or not math.isfinite(float(rho)) or float(rho) <= 0.0:
        raise ValueError(f"rho must be finite and > 0, got {rho!r}")
    if (
        isinstance(delta_prime, bool)
        or not isinstance(delta_prime, (int, float))
        or not math.isfinite(float(delta_prime))
        or not (0.0 < float(delta_prime) < 1.0)
    ):
        raise ValueError(f"delta_prime must be in (0, 1), got {delta_prime!r}")

    n_f = float(n)
    sigma_f = float(sigma)
    rho_f = float(rho)
    dp_f = float(delta_prime)
    log_arg = (n_f + rho_f) / (rho_f * (dp_f * dp_f))
    if log_arg <= 1.0:
        return 0.0
    return sigma_f * math.sqrt(((n_f + rho_f) / (n_f * n_f)) * math.log(log_arg))


def calibrate_sigma_from_pilot(samples: Sequence[float] | Mapping[str, Sequence[float]]) -> float:
    """Calibrate sub-Gaussian scale ``sigma`` from pilot observations.

    Accepts either a flat ``Sequence[float]`` or a mapping of group -> samples.
    Applies Makino & Sakai's kurtosis-adjusted conservative SD calibration so
    heavy-tailed pilot distributions widen the confidence sequence safely.
    """
    if isinstance(samples, Mapping):
        group_sds: list[float] = []
        flat: list[float] = []
        for vals in samples.values():
            clean = [float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))]
            flat.extend(clean)
            if len(clean) >= 2:
                mean_g = sum(clean) / len(clean)
                var_g = sum((x - mean_g) ** 2 for x in clean) / (len(clean) - 1)
                group_sds.append(math.sqrt(max(0.0, var_g)))
        if not flat or len(flat) < 2:
            return 1.0
        base_sd = max(group_sds) if group_sds else 0.0
        vals_all = flat
    else:
        vals_all = [
            float(v)
            for v in samples
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
        ]
        if len(vals_all) < 2:
            return 1.0
        mean_all = sum(vals_all) / len(vals_all)
        var_all = sum((x - mean_all) ** 2 for x in vals_all) / (len(vals_all) - 1)
        base_sd = math.sqrt(max(0.0, var_all))

    if base_sd <= 0.0:
        return 1e-3

    # Kurtosis stress inflation: if excess kurtosis > 0, inflate conservatively.
    mean_v = sum(vals_all) / len(vals_all)
    m2 = sum((x - mean_v) ** 2 for x in vals_all) / len(vals_all)
    if m2 <= 0.0:
        return max(1e-3, base_sd)
    m4 = sum((x - mean_v) ** 4 for x in vals_all) / len(vals_all)
    kurtosis = m4 / (m2 * m2)
    excess = max(0.0, kurtosis - 3.0)
    stress_factor = math.sqrt(1.0 + 0.25 * excess)
    return float(base_sd * stress_factor)


@dataclass(frozen=True)
class BAIEliminationReceiptV1:
    """Tamper-evident receipt for an empirical ACTIVE -> ELIMINATED arm transition."""

    arm_id: str
    leader_arm_id: str
    arm_mean: float
    arm_n: int
    arm_width: float
    leader_mean: float
    leader_n: int
    leader_width: float
    beaten_by_placebo: bool
    placebo_arm_id: str | None
    persona_pair_id: str
    position_slot: str
    task_family: str
    ts_utc: str
    receipt_sha256: str
    previous_status: str = "ACTIVE"
    new_status: str = "ELIMINATED"
    schema_version: str = "bai_elimination_receipt_v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "arm_id": self.arm_id,
            "previous_status": self.previous_status,
            "new_status": self.new_status,
            "leader_arm_id": self.leader_arm_id,
            "arm_mean": round(self.arm_mean, 6),
            "arm_n": self.arm_n,
            "arm_width": round(self.arm_width, 6),
            "leader_mean": round(self.leader_mean, 6),
            "leader_n": self.leader_n,
            "leader_width": round(self.leader_width, 6),
            "beaten_by_placebo": bool(self.beaten_by_placebo),
            "placebo_arm_id": self.placebo_arm_id,
            "persona_pair_id": self.persona_pair_id,
            "position_slot": self.position_slot,
            "task_family": self.task_family,
            "ts_utc": self.ts_utc,
            "receipt_sha256": self.receipt_sha256,
        }

    @classmethod
    def create(
        cls,
        *,
        arm_id: str,
        leader_arm_id: str,
        arm_mean: float,
        arm_n: int,
        arm_width: float,
        leader_mean: float,
        leader_n: int,
        leader_width: float,
        beaten_by_placebo: bool,
        placebo_arm_id: str | None,
    ) -> BAIEliminationReceiptV1:
        pair_id, slot, fam = parse_bai_arm_key(arm_id)
        ts = _utc_now_iso()
        body = {
            "schema_version": "bai_elimination_receipt_v1",
            "arm_id": arm_id,
            "previous_status": "ACTIVE",
            "new_status": "ELIMINATED",
            "leader_arm_id": leader_arm_id,
            "arm_mean": round(float(arm_mean), 6),
            "arm_n": int(arm_n),
            "arm_width": round(float(arm_width), 6),
            "leader_mean": round(float(leader_mean), 6),
            "leader_n": int(leader_n),
            "leader_width": round(float(leader_width), 6),
            "beaten_by_placebo": bool(beaten_by_placebo),
            "placebo_arm_id": placebo_arm_id,
            "persona_pair_id": pair_id,
            "position_slot": slot,
            "task_family": fam,
            "ts_utc": ts,
        }
        digest = _canonical_sha256(body)
        return cls(
            arm_id=arm_id,
            leader_arm_id=leader_arm_id,
            arm_mean=float(arm_mean),
            arm_n=int(arm_n),
            arm_width=float(arm_width),
            leader_mean=float(leader_mean),
            leader_n=int(leader_n),
            leader_width=float(leader_width),
            beaten_by_placebo=bool(beaten_by_placebo),
            placebo_arm_id=placebo_arm_id,
            persona_pair_id=pair_id,
            position_slot=slot,
            task_family=fam,
            ts_utc=ts,
            receipt_sha256=digest,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BAIEliminationReceiptV1:
        return cls(
            arm_id=str(data["arm_id"]),
            leader_arm_id=str(data["leader_arm_id"]),
            arm_mean=float(data["arm_mean"]),
            arm_n=int(data["arm_n"]),
            arm_width=float(data["arm_width"]),
            leader_mean=float(data["leader_mean"]),
            leader_n=int(data["leader_n"]),
            leader_width=float(data["leader_width"]),
            beaten_by_placebo=bool(data.get("beaten_by_placebo", False)),
            placebo_arm_id=(
                str(data["placebo_arm_id"]) if data.get("placebo_arm_id") is not None else None
            ),
            persona_pair_id=str(data.get("persona_pair_id", "")),
            position_slot=str(data.get("position_slot", "")),
            task_family=str(data.get("task_family", "")),
            ts_utc=str(data.get("ts_utc", "")),
            receipt_sha256=str(data.get("receipt_sha256", "")),
            previous_status=str(data.get("previous_status", "ACTIVE")),
            new_status=str(data.get("new_status", "ELIMINATED")),
            schema_version=str(data.get("schema_version", "bai_elimination_receipt_v1")),
        )


@dataclass(frozen=True)
class BAIRetirementReceiptV1:
    """Tamper-evident retirement receipt with TTL expiry for an eliminated arm."""

    arm_id: str
    reason: str
    expiry_utc: str
    ttl_days: int
    leader_arm_id: str
    arm_mean: float
    arm_n: int
    arm_width: float
    leader_mean: float
    leader_n: int
    leader_width: float
    separation_margin: float
    alpha: float
    delta_prime: float
    sigma: float
    rho: float
    beaten_by_placebo: bool
    placebo_arm_id: str | None
    recorded_utc: str
    receipt_sha256: str
    schema_version: str = "bai_retirement_receipt_v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "arm_id": self.arm_id,
            "reason": self.reason,
            "expiry_utc": self.expiry_utc,
            "ttl_days": int(self.ttl_days),
            "leader_arm_id": self.leader_arm_id,
            "arm_mean": round(self.arm_mean, 6),
            "arm_n": int(self.arm_n),
            "arm_width": round(self.arm_width, 6),
            "leader_mean": round(self.leader_mean, 6),
            "leader_n": int(self.leader_n),
            "leader_width": round(self.leader_width, 6),
            "separation_margin": round(self.separation_margin, 6),
            "alpha": round(self.alpha, 6),
            "delta_prime": round(self.delta_prime, 6),
            "sigma": round(self.sigma, 6),
            "rho": round(self.rho, 6),
            "beaten_by_placebo": bool(self.beaten_by_placebo),
            "placebo_arm_id": self.placebo_arm_id,
            "recorded_utc": self.recorded_utc,
            "receipt_sha256": self.receipt_sha256,
        }

    @classmethod
    def create(
        cls,
        *,
        arm_id: str,
        reason: str,
        leader_arm_id: str,
        arm_mean: float,
        arm_n: int,
        arm_width: float,
        leader_mean: float,
        leader_n: int,
        leader_width: float,
        separation_margin: float,
        alpha: float,
        delta_prime: float,
        sigma: float,
        rho: float,
        beaten_by_placebo: bool = False,
        placebo_arm_id: str | None = None,
        ttl_days: int = DEFAULT_RETIREMENT_TTL_DAYS,
        now_utc: str | None = None,
        expiry_utc: str | None = None,
    ) -> BAIRetirementReceiptV1:
        recorded = str(now_utc).strip() if now_utc else _utc_now_iso()
        ttl = int(ttl_days)
        expiry = str(expiry_utc).strip() if expiry_utc else _add_days_iso(recorded, ttl)
        body = {
            "schema_version": "bai_retirement_receipt_v1",
            "arm_id": str(arm_id),
            "reason": str(reason),
            "expiry_utc": expiry,
            "ttl_days": ttl,
            "leader_arm_id": str(leader_arm_id),
            "arm_mean": round(float(arm_mean), 6),
            "arm_n": int(arm_n),
            "arm_width": round(float(arm_width), 6),
            "leader_mean": round(float(leader_mean), 6),
            "leader_n": int(leader_n),
            "leader_width": round(float(leader_width), 6),
            "separation_margin": round(float(separation_margin), 6),
            "alpha": round(float(alpha), 6),
            "delta_prime": round(float(delta_prime), 6),
            "sigma": round(float(sigma), 6),
            "rho": round(float(rho), 6),
            "beaten_by_placebo": bool(beaten_by_placebo),
            "placebo_arm_id": placebo_arm_id,
            "recorded_utc": recorded,
        }
        digest = _canonical_sha256(body)
        return cls(
            arm_id=str(arm_id),
            reason=str(reason),
            expiry_utc=expiry,
            ttl_days=ttl,
            leader_arm_id=str(leader_arm_id),
            arm_mean=float(arm_mean),
            arm_n=int(arm_n),
            arm_width=float(arm_width),
            leader_mean=float(leader_mean),
            leader_n=int(leader_n),
            leader_width=float(leader_width),
            separation_margin=float(separation_margin),
            alpha=float(alpha),
            delta_prime=float(delta_prime),
            sigma=float(sigma),
            rho=float(rho),
            beaten_by_placebo=bool(beaten_by_placebo),
            placebo_arm_id=placebo_arm_id,
            recorded_utc=recorded,
            receipt_sha256=digest,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BAIRetirementReceiptV1:
        return cls(
            arm_id=str(data["arm_id"]),
            reason=str(data["reason"]),
            expiry_utc=str(data["expiry_utc"]),
            ttl_days=int(data.get("ttl_days", DEFAULT_RETIREMENT_TTL_DAYS)),
            leader_arm_id=str(data["leader_arm_id"]),
            arm_mean=float(data["arm_mean"]),
            arm_n=int(data["arm_n"]),
            arm_width=float(data["arm_width"]),
            leader_mean=float(data["leader_mean"]),
            leader_n=int(data["leader_n"]),
            leader_width=float(data["leader_width"]),
            separation_margin=float(data["separation_margin"]),
            alpha=float(data["alpha"]),
            delta_prime=float(data["delta_prime"]),
            sigma=float(data["sigma"]),
            rho=float(data["rho"]),
            beaten_by_placebo=bool(data.get("beaten_by_placebo", False)),
            placebo_arm_id=(
                str(data["placebo_arm_id"]) if data.get("placebo_arm_id") is not None else None
            ),
            recorded_utc=str(data.get("recorded_utc", "")),
            receipt_sha256=str(data.get("receipt_sha256", "")),
            schema_version=str(data.get("schema_version", "bai_retirement_receipt_v1")),
        )


@dataclass(frozen=True)
class BAIPromotionVerdictV1:
    """Tamper-evident verdict for promoting an anytime-valid BAI racing winner."""

    winner_arm_id: str | None
    verified: bool
    reason: str
    winner_mean: float | None
    winner_n: int
    winner_width: float | None
    runner_up_arm_id: str | None
    runner_up_mean: float | None
    runner_up_n: int
    runner_up_width: float | None
    separation_margin: float | None
    active_arms: tuple[str, ...]
    eliminated_arms: tuple[str, ...]
    alpha: float
    delta_prime: float
    ts_utc: str
    receipt_sha256: str
    schema_version: str = "bai_promotion_verdict_v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "winner_arm_id": self.winner_arm_id,
            "verified": bool(self.verified),
            "reason": self.reason,
            "winner_mean": round(self.winner_mean, 6) if self.winner_mean is not None else None,
            "winner_n": int(self.winner_n),
            "winner_width": round(self.winner_width, 6) if self.winner_width is not None else None,
            "runner_up_arm_id": self.runner_up_arm_id,
            "runner_up_mean": (
                round(self.runner_up_mean, 6) if self.runner_up_mean is not None else None
            ),
            "runner_up_n": int(self.runner_up_n),
            "runner_up_width": (
                round(self.runner_up_width, 6) if self.runner_up_width is not None else None
            ),
            "separation_margin": (
                round(self.separation_margin, 6) if self.separation_margin is not None else None
            ),
            "active_arms": list(self.active_arms),
            "eliminated_arms": list(self.eliminated_arms),
            "alpha": round(self.alpha, 6),
            "delta_prime": round(self.delta_prime, 6),
            "ts_utc": self.ts_utc,
            "receipt_sha256": self.receipt_sha256,
        }

    @classmethod
    def create(
        cls,
        *,
        winner_arm_id: str | None,
        verified: bool,
        reason: str,
        winner_mean: float | None,
        winner_n: int,
        winner_width: float | None,
        runner_up_arm_id: str | None,
        runner_up_mean: float | None,
        runner_up_n: int,
        runner_up_width: float | None,
        separation_margin: float | None,
        active_arms: Sequence[str],
        eliminated_arms: Sequence[str],
        alpha: float,
        delta_prime: float,
        now_utc: str | None = None,
    ) -> BAIPromotionVerdictV1:
        ts = str(now_utc).strip() if now_utc else _utc_now_iso()
        active_t = tuple(str(a) for a in active_arms)
        eliminated_t = tuple(str(a) for a in eliminated_arms)
        w_mean = float(winner_mean) if winner_mean is not None else None
        w_width = float(winner_width) if winner_width is not None else None
        ru_mean = float(runner_up_mean) if runner_up_mean is not None else None
        ru_width = float(runner_up_width) if runner_up_width is not None else None
        sep = float(separation_margin) if separation_margin is not None else None
        body = {
            "schema_version": "bai_promotion_verdict_v1",
            "winner_arm_id": winner_arm_id,
            "verified": bool(verified),
            "reason": str(reason),
            "winner_mean": round(w_mean, 6) if w_mean is not None else None,
            "winner_n": int(winner_n),
            "winner_width": round(w_width, 6) if w_width is not None else None,
            "runner_up_arm_id": runner_up_arm_id,
            "runner_up_mean": round(ru_mean, 6) if ru_mean is not None else None,
            "runner_up_n": int(runner_up_n),
            "runner_up_width": round(ru_width, 6) if ru_width is not None else None,
            "separation_margin": round(sep, 6) if sep is not None else None,
            "active_arms": list(active_t),
            "eliminated_arms": list(eliminated_t),
            "alpha": round(float(alpha), 6),
            "delta_prime": round(float(delta_prime), 6),
            "ts_utc": ts,
        }
        digest = _canonical_sha256(body)
        return cls(
            winner_arm_id=winner_arm_id,
            verified=bool(verified),
            reason=str(reason),
            winner_mean=w_mean,
            winner_n=int(winner_n),
            winner_width=w_width,
            runner_up_arm_id=runner_up_arm_id,
            runner_up_mean=ru_mean,
            runner_up_n=int(runner_up_n),
            runner_up_width=ru_width,
            separation_margin=sep,
            active_arms=active_t,
            eliminated_arms=eliminated_t,
            alpha=float(alpha),
            delta_prime=float(delta_prime),
            ts_utc=ts,
            receipt_sha256=digest,
        )


@dataclass
class _BAIArmStats:
    arm_id: str
    status: str = "ACTIVE"
    n: int = 0
    mean: float = 0.0
    m2: float = 0.0

    def update(self, score: float) -> None:
        self.n += 1
        delta = score - self.mean
        self.mean += delta / self.n
        delta2 = score - self.mean
        self.m2 += delta * delta2

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "status": self.status,
            "n": self.n,
            "mean": round(self.mean, 8),
            "m2": round(self.m2, 8),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> _BAIArmStats:
        status = str(data.get("status", "ACTIVE")).upper()
        if status not in {"ACTIVE", "ELIMINATED"}:
            status = "ACTIVE"
        return cls(
            arm_id=str(data["arm_id"]),
            status=status,
            n=int(data.get("n", 0)),
            mean=float(data.get("mean", 0.0)),
            m2=float(data.get("m2", 0.0)),
        )


def ensure_placebo_arm(
    arm_ids: Sequence[str],
    *,
    placebo_arm_id: str | None = DEFAULT_PLACEBO_ARM_ID,
    enforce_placebo: bool = True,
) -> tuple[list[str], str | None]:
    """Deduplicate ``arm_ids`` and optionally enforce/auto-inject a Placebo arm."""
    ordered: list[str] = []
    seen: set[str] = set()
    for raw_id in arm_ids:
        aid = str(raw_id or "").strip()
        if not aid:
            raise ValueError("arm_ids cannot contain empty strings")
        if aid not in seen:
            seen.add(aid)
            ordered.append(aid)

    cleaned_placebo = str(placebo_arm_id).strip() if placebo_arm_id is not None else ""
    if enforce_placebo:
        if not cleaned_placebo:
            raise ValueError("placebo_arm_id must be a non-empty string when enforce_placebo=True")
        if cleaned_placebo not in seen:
            seen.add(cleaned_placebo)
            ordered.append(cleaned_placebo)
        return (ordered, cleaned_placebo)

    if cleaned_placebo:
        if cleaned_placebo not in seen:
            seen.add(cleaned_placebo)
            ordered.append(cleaned_placebo)
        return (ordered, cleaned_placebo)
    return (ordered, None)


def _append_negative_ledger(path: Path, receipt: BAIEliminationReceiptV1) -> None:
    append_placebo_demotion(path=path, receipt=receipt)


class NormalMixtureBAIRacer:
    """Anytime-valid Normal-Mixture Confidence Sequence BAI Racer (Makino & Sakai Eq. 1).

    All arms start ``ACTIVE`` (zero ``SHADOW_EVAL`` purgatory) and are eliminated
    empirically when separated by an anytime-valid confidence sequence.
    """

    def __init__(
        self,
        arm_ids: Sequence[str],
        *,
        sigma: float = 1.0,
        rho: float = DEFAULT_BAI_RHO,
        alpha: float = DEFAULT_BAI_ALPHA,
        epsilon: float = 0.0,
        placebo_arm_id: str | None = None,
        enforce_placebo: bool = False,
        negative_ledger_path: str | Path | None = None,
    ) -> None:
        alpha_f, rho_f, sigma_f, epsilon_f = _validate_bai_hyperparams(
            alpha=alpha,
            rho=rho,
            sigma=sigma,
            epsilon=epsilon,
        )
        assert sigma_f is not None

        if enforce_placebo:
            if placebo_arm_id is None:
                effective_placebo: str | None = DEFAULT_PLACEBO_ARM_ID
            elif str(placebo_arm_id).strip() == "":
                raise ValueError(
                    "placebo_arm_id cannot be blank when enforce_placebo=True"
                )
            else:
                effective_placebo = str(placebo_arm_id).strip()
        else:
            effective_placebo = placebo_arm_id

        ordered, resolved_placebo = ensure_placebo_arm(
            arm_ids,
            placebo_arm_id=effective_placebo,
            enforce_placebo=bool(enforce_placebo),
        )

        if not ordered:
            raise ValueError("arm_ids must contain at least one arm")

        self.sigma: float = sigma_f
        self.rho: float = rho_f
        self.alpha: float = alpha_f
        self.epsilon: float = epsilon_f
        self.enforce_placebo: bool = bool(enforce_placebo)
        self.placebo_arm_id: str | None = resolved_placebo
        self.negative_ledger_path: Path | None = (
            Path(negative_ledger_path)
            if negative_ledger_path is not None
            else (Path(DEFAULT_NEGATIVE_LEDGER_REL) if self.enforce_placebo else None)
        )
        self._arm_order: list[str] = ordered
        self._arms: dict[str, _BAIArmStats] = {aid: _BAIArmStats(arm_id=aid) for aid in ordered}
        self._receipts: list[BAIEliminationReceiptV1] = []
        self._winner: str | None = ordered[0] if len(ordered) == 1 else None

    @classmethod
    def with_mandatory_placebo(
        cls,
        arm_ids: Sequence[str],
        *,
        placebo_arm_id: str = DEFAULT_PLACEBO_ARM_ID,
        **kwargs: Any,
    ) -> NormalMixtureBAIRacer:
        """Construct a racer with mandatory Placebo arm enforcement."""
        if kwargs.get("enforce_placebo") is False:
            raise ValueError("enforce_placebo cannot be False in with_mandatory_placebo")
        if not str(placebo_arm_id or "").strip():
            raise ValueError("placebo_arm_id must be a non-empty string")
        kwargs.pop("enforce_placebo", None)
        return cls(
            arm_ids,
            placebo_arm_id=placebo_arm_id,
            enforce_placebo=True,
            **kwargs,
        )

    def register_arm(self, arm_id: str) -> str:
        """Register a new ACTIVE arm idempotently."""
        aid = str(arm_id or "").strip()
        if not aid:
            raise ValueError("arm_id must be a non-empty string")
        if aid in self._arms:
            return aid
        self._arm_order.append(aid)
        self._arms[aid] = _BAIArmStats(arm_id=aid)
        if len(self.active_arms) >= 2:
            self._winner = None
        return aid

    @property
    def k(self) -> int:
        return len(self._arms)

    @property
    def delta_prime(self) -> float:
        return self.alpha / float(max(1, self.k - 1))

    @property
    def active_arms(self) -> tuple[str, ...]:
        return tuple(aid for aid in self._arm_order if self._arms[aid].status == "ACTIVE")

    @property
    def eliminated_arms(self) -> tuple[str, ...]:
        return tuple(aid for aid in self._arm_order if self._arms[aid].status == "ELIMINATED")

    @property
    def winner(self) -> str | None:
        return self._winner

    @property
    def elimination_receipts(self) -> tuple[BAIEliminationReceiptV1, ...]:
        return tuple(self._receipts)

    def width_for(self, n: int) -> float:
        """Compute exact Eq. 1 confidence-sequence half-width w(n) for this racer."""
        return normal_mixture_cs_width(
            n,
            sigma=self.sigma,
            rho=self.rho,
            delta_prime=self.delta_prime,
        )

    def arm_stats(self, arm_id: str) -> dict[str, Any]:
        if arm_id not in self._arms:
            raise KeyError(f"Unknown arm_id: {arm_id!r}")
        st = self._arms[arm_id]
        w = self.width_for(st.n) if st.n >= 1 else math.inf
        return {
            "arm_id": st.arm_id,
            "status": st.status,
            "n": st.n,
            "mean": st.mean,
            "width": w,
        }

    def _is_separated(self, leader: _BAIArmStats, candidate: _BAIArmStats) -> bool:
        """Return True iff leader empirically dominates candidate under Eq. 1 CS."""
        if leader.n < 1 or candidate.n < 1:
            return False
        w_lead = self.width_for(leader.n)
        if leader.n == candidate.n:
            # Exact Makino & Sakai Eq. 1 synchronous block elimination:
            # (mu_leader(n) - mu_j(n)) - w(n) > 0
            return (leader.mean - candidate.mean) - w_lead > 0.0
        # Asynchronous anytime-valid CS separation:
        # (mu_leader - w(n_leader)) - (mu_j + w(n_j)) > 0
        w_cand = self.width_for(candidate.n)
        return (leader.mean - w_lead) - (candidate.mean + w_cand) > 0.0

    def _evaluate_eliminations(self) -> list[dict[str, Any]]:
        """Evaluate anytime-valid eliminations partitioned by (position_slot, task_family)."""
        newly_eliminated: list[dict[str, Any]] = []
        observed_active = [
            self._arms[aid]
            for aid in self._arm_order
            if self._arms[aid].status == "ACTIVE" and self._arms[aid].n >= 1
        ]
        if len(observed_active) < 2:
            return newly_eliminated

        placebo_pair = (
            parse_bai_arm_key(self.placebo_arm_id)[0]
            if self.placebo_arm_id
            else ""
        )
        global_placebo_stats = (
            self._arms[self.placebo_arm_id]
            if self.placebo_arm_id and self.placebo_arm_id in self._arms
            else None
        )
        global_placebo_active = (
            global_placebo_stats is not None
            and global_placebo_stats.status == "ACTIVE"
            and global_placebo_stats.n >= 1
        )
        global_placebo_key = (
            parse_bai_arm_key(self.placebo_arm_id)
            if self.placebo_arm_id
            else ("", "unscoped", "unscoped")
        )

        # Partition observed active arms by (position_slot, task_family) so
        # unrelated task families or seats never eliminate each other.
        partitions: dict[tuple[str, str], list[_BAIArmStats]] = {}
        for st in observed_active:
            _pair, slot, fam = parse_bai_arm_key(st.arm_id)
            partitions.setdefault((slot, fam), []).append(st)

        for (slot, fam), part_arms in partitions.items():
            # Skip the dedicated legacy placebo-only partition as a comparison group
            # unless multiple arms share it.
            part_placebo: _BAIArmStats | None = None
            for st in part_arms:
                st_pair, _, _ = parse_bai_arm_key(st.arm_id)
                if st.arm_id == self.placebo_arm_id or (
                    placebo_pair and st_pair == placebo_pair
                ):
                    part_placebo = st
                    break
            if (
                part_placebo is None
                and global_placebo_active
                and global_placebo_stats is not None
                and global_placebo_key[2] == "placebo"
                and (
                    global_placebo_key[1] == slot
                    or global_placebo_key[1] == "unscoped"
                    or slot == "unscoped"
                )
            ):
                part_placebo = global_placebo_stats

            if len(part_arms) < 2 and part_placebo is None:
                continue

            leader = max(
                part_arms,
                key=lambda s: (s.mean, s.n, -self._arm_order.index(s.arm_id)),
            )

            for cand in list(part_arms):
                if cand.status != "ACTIVE":
                    continue
                beaten_by_leader = (
                    len(part_arms) >= 2
                    and cand.arm_id != leader.arm_id
                    and self._is_separated(leader, cand)
                )
                beaten_by_placebo = bool(
                    part_placebo is not None
                    and part_placebo.status == "ACTIVE"
                    and part_placebo.n >= 1
                    and cand.arm_id != part_placebo.arm_id
                    and self._is_separated(part_placebo, cand)
                )
                if not (beaten_by_leader or beaten_by_placebo):
                    continue

                cand.status = "ELIMINATED"
                receipt_leader = leader if beaten_by_leader else part_placebo
                assert receipt_leader is not None
                receipt = BAIEliminationReceiptV1.create(
                    arm_id=cand.arm_id,
                    leader_arm_id=receipt_leader.arm_id,
                    arm_mean=cand.mean,
                    arm_n=cand.n,
                    arm_width=self.width_for(cand.n),
                    leader_mean=receipt_leader.mean,
                    leader_n=receipt_leader.n,
                    leader_width=self.width_for(receipt_leader.n),
                    beaten_by_placebo=beaten_by_placebo,
                    placebo_arm_id=part_placebo.arm_id if part_placebo is not None else self.placebo_arm_id,
                )
                self._receipts.append(receipt)
                newly_eliminated.append(receipt.to_dict())
                if beaten_by_placebo and self.negative_ledger_path is not None:
                    _append_negative_ledger(self.negative_ledger_path, receipt)

        return newly_eliminated

    def record(
        self,
        arm_id: str,
        score: float,
        *,
        observation_id: str | None = None,
    ) -> dict[str, Any]:
        """Record one live observation for ``arm_id`` and run anytime-valid elimination."""
        if arm_id not in self._arms:
            raise KeyError(f"Unknown arm_id: {arm_id!r}")
        val = _validate_finite_reward(score, field_name="score")

        obs_id = str(observation_id or "").strip()
        recorded_ids: set[str] = getattr(self, "_recorded_observation_ids", set())
        if obs_id and obs_id in recorded_ids:
            arm = self._arms[arm_id]
            return {
                "arm_id": arm.arm_id,
                "status": arm.status,
                "n": arm.n,
                "mean": arm.mean,
                "width": self.width_for(arm.n) if arm.n >= 1 else float("inf"),
                "delta_prime": self.delta_prime,
                "newly_eliminated": [],
                "active_arms": list(self.active_arms),
                "eliminated_arms": list(self.eliminated_arms),
                "winner": self._winner,
                "stopped": self._winner is not None,
                "deduplicated": True,
            }

        arm = self._arms[arm_id]
        arm.update(val)
        if obs_id:
            recorded_ids = set(recorded_ids)
            recorded_ids.add(obs_id)
            self._recorded_observation_ids = recorded_ids

        newly_eliminated = self._evaluate_eliminations()

        remaining = self.active_arms
        if len(remaining) == 1:
            self._winner = remaining[0]
        elif self.epsilon > 0.0 and remaining and all(self._arms[aid].n >= 1 for aid in remaining):
            rem_stats = [self._arms[aid] for aid in remaining]
            leader = max(rem_stats, key=lambda s: (s.mean, s.n, -self._arm_order.index(s.arm_id)))
            if all(
                (leader.mean - st.mean) + self.width_for(st.n) <= self.epsilon
                for st in rem_stats
            ):
                self._winner = leader.arm_id

        return {
            "arm_id": arm.arm_id,
            "status": arm.status,
            "n": arm.n,
            "mean": arm.mean,
            "width": self.width_for(arm.n),
            "delta_prime": self.delta_prime,
            "newly_eliminated": newly_eliminated,
            "active_arms": list(remaining),
            "eliminated_arms": list(self.eliminated_arms),
            "winner": self._winner,
            "stopped": self._winner is not None,
        }

    def verify_winner_promotion(
        self,
        *,
        min_observations: int = 1,
        now_utc: str | None = None,
    ) -> BAIPromotionVerdictV1:
        """Verify whether the current winner satisfies anytime-valid promotion criteria."""
        min_obs = max(1, int(min_observations))
        active = self.active_arms
        eliminated = self.eliminated_arms
        winner_id = self._winner

        if winner_id is None or winner_id not in self._arms:
            return BAIPromotionVerdictV1.create(
                winner_arm_id=None,
                verified=False,
                reason="no_statistically_verified_winner",
                winner_mean=None,
                winner_n=0,
                winner_width=None,
                runner_up_arm_id=None,
                runner_up_mean=None,
                runner_up_n=0,
                runner_up_width=None,
                separation_margin=None,
                active_arms=active,
                eliminated_arms=eliminated,
                alpha=self.alpha,
                delta_prime=self.delta_prime,
                now_utc=now_utc,
            )

        winner_st = self._arms[winner_id]
        winner_width = self.width_for(winner_st.n) if winner_st.n >= 1 else None
        winner_mean = winner_st.mean if winner_st.n >= 1 else None

        other_observed = [
            self._arms[aid]
            for aid in self._arm_order
            if aid != winner_id and self._arms[aid].n >= 1
        ]
        runner_up = (
            max(
                other_observed,
                key=lambda s: (s.mean, s.n, -self._arm_order.index(s.arm_id)),
            )
            if other_observed
            else None
        )
        runner_up_width = self.width_for(runner_up.n) if runner_up is not None else None

        separation_margin: float | None = None
        if (
            winner_st.n >= 1
            and winner_width is not None
            and runner_up is not None
            and runner_up_width is not None
        ):
            if winner_st.n == runner_up.n:
                separation_margin = (winner_st.mean - runner_up.mean) - winner_width
            else:
                separation_margin = (winner_st.mean - winner_width) - (
                    runner_up.mean + runner_up_width
                )

        verified = True
        reason = "anytime_valid_bai_verified"

        if winner_st.status != "ACTIVE":
            verified = False
            reason = "winner_not_active"
        elif self.placebo_arm_id is not None and winner_id == self.placebo_arm_id:
            verified = False
            reason = "winner_is_placebo"
        elif winner_st.n < min_obs:
            verified = False
            reason = "insufficient_observations"
        elif len(self._arms) >= 2:
            for aid in self._arm_order:
                if aid == winner_id:
                    continue
                other = self._arms[aid]
                if other.status == "ELIMINATED":
                    continue
                within_eps = (
                    self.epsilon > 0.0
                    and other.n >= 1
                    and (winner_st.mean - other.mean) + self.width_for(other.n) <= self.epsilon
                )
                if not within_eps:
                    verified = False
                    reason = "uneliminated_competitors_remain"
                    break

        return BAIPromotionVerdictV1.create(
            winner_arm_id=winner_id,
            verified=verified,
            reason=reason,
            winner_mean=winner_mean,
            winner_n=winner_st.n,
            winner_width=winner_width,
            runner_up_arm_id=runner_up.arm_id if runner_up is not None else None,
            runner_up_mean=runner_up.mean if runner_up is not None else None,
            runner_up_n=runner_up.n if runner_up is not None else 0,
            runner_up_width=runner_up_width,
            separation_margin=separation_margin,
            active_arms=active,
            eliminated_arms=eliminated,
            alpha=self.alpha,
            delta_prime=self.delta_prime,
            now_utc=now_utc,
        )

    def build_retirement_receipts(
        self,
        *,
        ttl_days: int = DEFAULT_RETIREMENT_TTL_DAYS,
        now_utc: str | None = None,
    ) -> list[BAIRetirementReceiptV1]:
        """Build tamper-evident retirement receipts with TTL expiry for all eliminated arms."""
        out: list[BAIRetirementReceiptV1] = []
        for r in self._receipts:
            reason = (
                "bai_beaten_by_placebo"
                if r.beaten_by_placebo
                else "bai_anytime_valid_dominated"
            )
            recorded = str(now_utc).strip() if now_utc else (r.ts_utc or _utc_now_iso())
            if r.leader_n == r.arm_n:
                sep = (r.leader_mean - r.arm_mean) - r.leader_width
            else:
                sep = (r.leader_mean - r.leader_width) - (r.arm_mean + r.arm_width)
            out.append(
                BAIRetirementReceiptV1.create(
                    arm_id=r.arm_id,
                    reason=reason,
                    leader_arm_id=r.leader_arm_id,
                    arm_mean=r.arm_mean,
                    arm_n=r.arm_n,
                    arm_width=r.arm_width,
                    leader_mean=r.leader_mean,
                    leader_n=r.leader_n,
                    leader_width=r.leader_width,
                    separation_margin=sep,
                    alpha=self.alpha,
                    delta_prime=self.delta_prime,
                    sigma=self.sigma,
                    rho=self.rho,
                    beaten_by_placebo=r.beaten_by_placebo,
                    placebo_arm_id=r.placebo_arm_id,
                    ttl_days=ttl_days,
                    now_utc=recorded,
                )
            )
        return out

    def to_dict(self) -> dict[str, Any]:
        recorded_ids = sorted(getattr(self, "_recorded_observation_ids", ()))
        return {
            "schema_version": "normal_mixture_bai_racer_v1",
            "sigma": self.sigma,
            "rho": self.rho,
            "alpha": self.alpha,
            "epsilon": self.epsilon,
            "placebo_arm_id": self.placebo_arm_id,
            "enforce_placebo": self.enforce_placebo,
            "negative_ledger_path": (
                str(self.negative_ledger_path) if self.negative_ledger_path is not None else None
            ),
            "arm_order": list(self._arm_order),
            "arms": {aid: self._arms[aid].to_dict() for aid in self._arm_order},
            "winner": self._winner,
            "receipts": [r.to_dict() for r in self._receipts],
            "recorded_observation_ids": recorded_ids,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NormalMixtureBAIRacer:
        arm_order = list(data.get("arm_order") or [])
        if not arm_order and isinstance(data.get("arms"), Mapping):
            arm_order = list(data["arms"].keys())
        racer = cls(
            arm_order,
            sigma=float(data.get("sigma", 1.0)),
            rho=float(data.get("rho", DEFAULT_BAI_RHO)),
            alpha=float(data.get("alpha", DEFAULT_BAI_ALPHA)),
            epsilon=float(data.get("epsilon", 0.0)),
            placebo_arm_id=data.get("placebo_arm_id"),
            enforce_placebo=bool(data.get("enforce_placebo", False)),
            negative_ledger_path=data.get("negative_ledger_path"),
        )
        raw_arms = data.get("arms")
        if isinstance(raw_arms, Mapping):
            for aid, st_data in raw_arms.items():
                if aid in racer._arms and isinstance(st_data, Mapping):
                    racer._arms[aid] = _BAIArmStats.from_dict(st_data)
        raw_winner = data.get("winner")
        racer._winner = str(raw_winner) if raw_winner else None
        raw_receipts = data.get("receipts")
        if isinstance(raw_receipts, Sequence):
            racer._receipts = [
                BAIEliminationReceiptV1.from_dict(r)
                for r in raw_receipts
                if isinstance(r, Mapping)
            ]
        raw_obs_ids = data.get("recorded_observation_ids")
        if isinstance(raw_obs_ids, Sequence) and not isinstance(raw_obs_ids, (str, bytes)):
            racer._recorded_observation_ids = {
                str(x).strip() for x in raw_obs_ids if str(x).strip()
            }
        return racer

    def _save_unlocked(self, target: Path) -> Path:
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=True) + "\n"
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return target

    @classmethod
    def _load_unlocked(cls, target: Path) -> NormalMixtureBAIRacer:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, Mapping):
            raise ValueError(  # noqa: TRY004
                f"Expected JSON object in {target}, got {type(raw).__name__}"
            )
        return cls.from_dict(raw)

    def save(self, path: str | Path) -> Path:
        """Atomically persist racer state to JSON."""
        target = Path(path)
        with _cross_process_path_lock(target):
            return self._save_unlocked(target)

    @classmethod
    def load(cls, path: str | Path) -> NormalMixtureBAIRacer:
        """Load persisted racer state from JSON."""
        target = Path(path)
        with _cross_process_path_lock(target):
            return cls._load_unlocked(target)

    @classmethod
    def update_atomic(
        cls,
        path: str | Path,
        updater: Any,
        *,
        create_if_missing: Any | None = None,
    ) -> tuple[NormalMixtureBAIRacer, Any]:
        """Atomically read, mutate, and persist racer state under a single cross-process lock.

        Only initializes a fresh racer when the state file is absent (``FileNotFoundError``).
        Lock timeouts or transient read errors propagate without overwriting existing history.
        """
        target = Path(path)
        with _cross_process_path_lock(target):
            try:
                racer = cls._load_unlocked(target)
            except FileNotFoundError:
                if not callable(create_if_missing):
                    raise
                racer = create_if_missing()
            result = updater(racer)
            racer._save_unlocked(target)
            return racer, result


def race_specialist_variants(
    variant_scores: Mapping[str, Sequence[float]],
    *,
    sigma: float | None = None,
    rho: float = DEFAULT_BAI_RHO,
    alpha: float = DEFAULT_BAI_ALPHA,
    epsilon: float = 0.0,
    min_observations: int = 1,
    ttl_days: int = DEFAULT_RETIREMENT_TTL_DAYS,
    now_utc: str | None = None,
    placebo_arm_id: str | None = None,
    enforce_placebo: bool = False,
    negative_ledger_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run anytime-valid BAI racing across specialist variants with round-robin early stopping."""
    if not variant_scores:
        raise ValueError("variant_scores must contain at least one variant")

    alpha_f, rho_f, sigma_f, epsilon_f = _validate_bai_hyperparams(
        alpha=alpha,
        rho=rho,
        sigma=sigma,
        epsilon=epsilon,
    )

    score_lists: dict[str, list[float]] = {
        str(k): [
            _validate_finite_reward(v, field_name=f"variant_scores[{k!r}]")
            for v in seq
        ]
        for k, seq in variant_scores.items()
    }

    if sigma_f is None:
        calibrated = calibrate_sigma_from_pilot(score_lists)
        effective_sigma = (
            float(calibrated) if (math.isfinite(calibrated) and calibrated > 0.0) else 0.5
        )
    else:
        effective_sigma = sigma_f

    racer = NormalMixtureBAIRacer(
        list(score_lists.keys()),
        sigma=effective_sigma,
        rho=rho_f,
        alpha=alpha_f,
        epsilon=epsilon_f,
        placebo_arm_id=placebo_arm_id,
        enforce_placebo=enforce_placebo,
        negative_ledger_path=negative_ledger_path,
    )
    max_len = max((len(seq) for seq in score_lists.values()), default=0)
    evaluations_used = 0

    for idx in range(max_len):
        if racer.winner is not None:
            break
        for aid in racer._arm_order:
            if racer.winner is not None:
                break
            if racer._arms[aid].status != "ACTIVE":
                continue
            seq = score_lists.get(aid)
            if seq is None or idx >= len(seq):
                continue
            racer.record(aid, seq[idx])
            evaluations_used += 1

    verdict = racer.verify_winner_promotion(
        min_observations=min_observations,
        now_utc=now_utc,
    )
    receipts = racer.build_retirement_receipts(
        ttl_days=ttl_days,
        now_utc=now_utc,
    )

    return {
        "winner_arm_id": verdict.winner_arm_id if verdict.verified else None,
        "verified": verdict.verified,
        "promotion_verdict": verdict.to_dict(),
        "retirement_receipts": [r.to_dict() for r in receipts],
        "active_arms": list(racer.active_arms),
        "eliminated_arms": list(racer.eliminated_arms),
        "arm_stats": {aid: racer.arm_stats(aid) for aid in racer._arm_order},
        "stopped": racer.winner is not None,
        "evaluations_used": evaluations_used,
        "sigma": racer.sigma,
        "alpha": racer.alpha,
        "rho": racer.rho,
    }


def run_persona_oracle_probe(**kwargs: Any) -> dict[str, Any]:
    """Delegate to the live 4-arm divergent synthesis & anti-sycophancy oracle."""
    from .live_persona_oracle import run_persona_oracle_probe as _run_oracle

    return _run_oracle(**kwargs)


def run_table2_persona_sensitivity_pilot(**kwargs: Any) -> dict[str, Any]:
    """Delegate to the Table-II persona sensitivity pilot in live_persona_oracle."""
    from . import live_persona_oracle as _lpo

    fn = getattr(_lpo, "run_table2_persona_sensitivity_pilot", None)
    if callable(fn):
        return fn(**kwargs)
    return _lpo.run_persona_oracle_probe(**kwargs)


__all__ = [
    "DEFAULT_BAI_ALPHA",
    "DEFAULT_BAI_RHO",
    "DEFAULT_NEGATIVE_LEDGER_REL",
    "DEFAULT_PLACEBO_ARM_ID",
    "DEFAULT_RETIREMENT_TTL_DAYS",
    "BAIEliminationReceiptV1",
    "BAIPromotionVerdictV1",
    "BAIRetirementReceiptV1",
    "NormalMixtureBAIRacer",
    "calibrate_sigma_from_pilot",
    "ensure_placebo_arm",
    "format_bai_arm_key",
    "normal_mixture_cs_width",
    "parse_bai_arm_key",
    "race_specialist_variants",
    "run_persona_oracle_probe",
    "run_table2_persona_sensitivity_pilot",
    "validate_bai_context_key",
]
