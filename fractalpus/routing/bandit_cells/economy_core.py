"""Core routing economy primitives: Lagrangian dual, DiscountedLinUCB, and RoutingEconomy."""

from __future__ import annotations

import json
import math
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.routing.bandit_cells.economy_models import (
    DEFAULT_ARMS,
    ArmSpec,
    HarnessKind,
    build_config_driven_arms,
    filter_allowed_arms,
)

DEFAULT_MIN_CALIBRATION_SAMPLES: int = 3


class LagrangianBudgetDual:
    """Lightweight budget dual tracker for spend governance."""

    def __init__(self, total_budget: float = 10.0, *, step_size: float = 0.1, lambda_init: float = 0.0) -> None:
        self.total_budget: float = max(1e-6, float(total_budget))
        self.step_size: float = float(step_size)
        self.dual_var: float = max(0.0, float(lambda_init))
        self.spent_usd: float = 0.0

    @property
    def remaining_budget(self) -> float:
        return max(0.0, self.total_budget - self.spent_usd)

    def record_spend(self, amount_usd: float) -> float:
        amt = max(0.0, float(amount_usd))
        self.spent_usd += amt
        ratio = self.spent_usd / self.total_budget
        self.dual_var = max(0.0, self.dual_var + self.step_size * (ratio - 0.8))
        return self.dual_var

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_budget": self.total_budget,
            "step_size": self.step_size,
            "dual_var": self.dual_var,
            "spent_usd": self.spent_usd,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LagrangianBudgetDual:
        obj = cls(
            total_budget=float(data.get("total_budget", 10.0)),
            step_size=float(data.get("step_size", 0.1)),
            lambda_init=float(data.get("dual_var", 0.0)),
        )
        obj.spent_usd = max(0.0, float(data.get("spent_usd", 0.0)))
        return obj


class DiscountedLinUCB:
    """Pure-stdlib Discounted LinUCB kernel preserved for topology_router compatibility."""

    def __init__(
        self,
        *,
        dim: int,
        alpha: float = 1.0,
        l2_reg: float = 1.0,
        gamma: float = 1.0,
        arms: Sequence[str] = (),
    ) -> None:
        self.dim = int(dim)
        self.alpha = float(alpha)
        self.l2_reg = float(l2_reg)
        self.gamma = float(gamma)
        self._A: dict[str, list[list[float]]] = {}
        self._b: dict[str, list[float]] = {}
        self._A_inv: dict[str, list[list[float]]] = {}
        self._theta: dict[str, list[float]] = {}
        for arm in arms:
            self._init_arm(str(arm))

    def _init_arm(self, arm: str) -> None:
        d = self.dim
        self._A[arm] = [[self.l2_reg if i == j else 0.0 for j in range(d)] for i in range(d)]
        self._b[arm] = [0.0] * d
        self._recompute_cache(arm)

    @staticmethod
    def _invert_matrix(mat: list[list[float]]) -> list[list[float]]:
        n = len(mat)
        aug = [row[:] + [1.0 if i == j else 0.0 for j in range(n)] for i, row in enumerate(mat)]
        for col in range(n):
            pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
            aug[col], aug[pivot] = aug[pivot], aug[col]
            pv = aug[col][col]
            if abs(pv) < 1e-12:
                pv = 1e-12
            inv_pv = 1.0 / pv
            aug[col] = [v * inv_pv for v in aug[col]]
            for r in range(n):
                if r != col and aug[r][col] != 0.0:
                    fac = aug[r][col]
                    aug[r] = [aug[r][c] - fac * aug[col][c] for c in range(2 * n)]
        return [row[n:] for row in aug]

    def _recompute_cache(self, arm: str) -> None:
        inv = self._invert_matrix(self._A[arm])
        self._A_inv[arm] = inv
        b = self._b[arm]
        self._theta[arm] = [sum(inv[i][j] * b[j] for j in range(self.dim)) for i in range(self.dim)]

    def score(self, x: Sequence[float]) -> dict[str, float]:
        xv = [float(v) for v in x]
        out: dict[str, float] = {}
        for arm in self._A:
            theta = self._theta[arm]
            inv = self._A_inv[arm]
            mean = sum(theta[i] * xv[i] for i in range(self.dim))
            quad = 0.0
            for i in range(self.dim):
                row_dot = sum(inv[i][j] * xv[j] for j in range(self.dim))
                quad += xv[i] * row_dot
            out[arm] = mean + self.alpha * math.sqrt(max(0.0, quad))
        return out

    def update(self, arm_id: str, x: Sequence[float], reward: float) -> None:
        if arm_id not in self._A:
            self._init_arm(arm_id)
        xv = [float(v) for v in x]
        A = self._A[arm_id]
        b = self._b[arm_id]
        g = self.gamma
        for i in range(self.dim):
            b[i] = g * b[i] + float(reward) * xv[i]
            for j in range(self.dim):
                A[i][j] = g * A[i][j] + xv[i] * xv[j]
        self._recompute_cache(arm_id)


@dataclass(frozen=True)
class RoutingDecision:
    arm_id: str
    model_or_tool: str
    harness: str
    score: float
    shadow_mode: bool = False
    policy_mode: str = "active"
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "model_or_tool": self.model_or_tool,
            "harness": self.harness,
            "score": round(self.score, 6),
            "shadow_mode": bool(self.shadow_mode),
            "policy_mode": self.policy_mode,
            "reason": self.reason,
        }


class RoutingEconomy:
    """ACTIVE-by-default routing arm selector backed by NormalMixtureBAIRacer & fail-closed ban checks."""

    def __init__(
        self,
        *,
        arms: Sequence[ArmSpec] | None = None,
        mode: str = "active",
        total_budget: float = 10.0,
        banned_substrings: Sequence[str] | None = None,
        state_path: str | Path | None = None,
        config: Mapping[str, Any] | None = None,
        negative_ledger_path: str | Path | None = None,
    ) -> None:
        self.mode: str = str(mode or "active").strip().lower()
        self.banned_substrings = tuple(banned_substrings) if banned_substrings is not None else None
        self.config = dict(config) if isinstance(config, Mapping) else None
        if arms is not None:
            self.arms: tuple[ArmSpec, ...] = tuple(arms)
        elif self.config:
            built = build_config_driven_arms(self.config)
            self.arms = built if built else DEFAULT_ARMS
        else:
            self.arms = DEFAULT_ARMS
        self.dual = LagrangianBudgetDual(total_budget=total_budget)
        from fractalpus.specialization.bai_racing import NormalMixtureBAIRacer

        self._racer = NormalMixtureBAIRacer([a.arm_id for a in self.arms])
        self.negative_ledger_path: str | None = (
            str(negative_ledger_path).strip()
            if negative_ledger_path is not None and str(negative_ledger_path).strip()
            else None
        )
        self._state_path = Path(state_path) if state_path is not None else None
        if self._state_path is not None:
            if self._state_path.is_file():
                self._load_into_self(self._state_path)
            else:
                try:
                    self.save(self._state_path)
                except OSError:
                    pass

    def _load_into_self(self, path: Path) -> None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, Mapping):
            return
        if "mode" in raw:
            self.mode = str(raw["mode"] or "active").strip().lower()
        if raw.get("negative_ledger_path") and not self.negative_ledger_path:
            self.negative_ledger_path = str(raw["negative_ledger_path"]).strip() or None
        if isinstance(raw.get("dual"), Mapping):
            self.dual = LagrangianBudgetDual.from_dict(raw["dual"])
        if isinstance(raw.get("bai_racer"), Mapping):
            try:
                from fractalpus.specialization.bai_racing import (
                    NormalMixtureBAIRacer,
                    _BAIArmStats,
                )

                loaded_racer = NormalMixtureBAIRacer.from_dict(raw["bai_racer"])
                for arm in self.arms:
                    if arm.arm_id not in loaded_racer._arms:
                        loaded_racer._arms[arm.arm_id] = _BAIArmStats(arm_id=arm.arm_id)
                self._racer = loaded_racer
            except Exception:  # noqa: BLE001, S110
                pass

    def select_arm(
        self,
        context: Mapping[str, Any] | None = None,
        *,
        is_child: bool = True,
        level: str | None = None,
        allowed_models: Sequence[str] | None = None,
        allowed_harnesses: Sequence[str | HarnessKind] | None = None,
    ) -> RoutingDecision:
        _ = context
        allowed = filter_allowed_arms(
            self.arms,
            banned_substrings=self.banned_substrings,
            is_child=is_child,
            config=self.config,
            level=level,
            allowed_models=allowed_models,
            allowed_harnesses=allowed_harnesses,
        )
        if not allowed:
            raise ValueError("No allowed arms remain after fail-closed banned_models filtering")
        active_ids = set(self._racer.active_arms)
        live_pool = [a for a in allowed if a.arm_id in active_ids] or allowed
        best = max(
            live_pool,
            key=lambda a: (
                self._racer.arm_stats(a.arm_id)["mean"] if a.arm_id in self._racer._arms and self._racer.arm_stats(a.arm_id)["n"] > 0 else a.base_quality,
                -a.cost_units,
            ),
        )
        is_shadow = self.mode in {"shadow", "off"}
        return RoutingDecision(
            arm_id=best.arm_id,
            model_or_tool=best.model_or_tool,
            harness=best.harness.value,
            score=best.base_quality,
            shadow_mode=is_shadow,
            policy_mode=self.mode,
            reason=f"unified_active_bai:{best.arm_id}",
        )

    def total_observations(self) -> int:
        """Return total recorded outcome count across all arms."""
        return sum(
            int(self._racer.arm_stats(arm_key)["n"])
            for arm_key in self._racer._arms
        )

    def arm_observations(self, arm_id: str) -> int:
        """Return recorded outcome count for ``arm_id`` (0 if unknown)."""
        key = str(arm_id or "").strip()
        if key not in self._racer._arms:
            return 0
        return int(self._racer.arm_stats(key)["n"])

    def min_calibration_samples(self) -> int:
        """Resolve configured minimum calibration threshold (clamped >= 1)."""
        if isinstance(self.config, Mapping):
            for section_name in ("routing_economy", "routing"):
                section = self.config.get(section_name)
                if not isinstance(section, Mapping):
                    continue
                raw = section.get("min_calibration_samples")
                if raw is None or isinstance(raw, bool):
                    continue
                try:
                    return max(1, int(raw))
                except (TypeError, ValueError):
                    continue
        return DEFAULT_MIN_CALIBRATION_SAMPLES

    def is_calibrated(
        self,
        *,
        min_samples: int | None = None,
        arm_id: str | None = None,
    ) -> bool:
        """Return True once real outcome count meets the calibration threshold."""
        if min_samples is not None and not isinstance(min_samples, bool):
            threshold = max(1, int(min_samples))
        else:
            threshold = self.min_calibration_samples()
        if self.total_observations() < threshold:
            return False
        if arm_id is not None and str(arm_id).strip():
            return self.arm_observations(str(arm_id).strip()) > 0
        return True

    def ingest_negative_ledger(
        self,
        negative_ledger_path: Path | str,
        *,
        default_arm_id: str | None = None,
    ) -> int:
        """Read real failure/bounce entries from a JSONL negative ledger into the racer."""
        path = Path(negative_ledger_path)
        self.negative_ledger_path = str(path)
        if not path.is_file():
            return 0
        count = 0
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except OSError:
            return 0
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, Mapping):
                continue
            arm_id = str(entry.get("arm_id") or default_arm_id or "").strip()
            if not arm_id or arm_id not in self._racer._arms:
                continue
            raw_q = entry.get("quality", entry.get("reward_scalar", 0.0))
            if raw_q is None or isinstance(raw_q, bool):
                score = 0.0
            else:
                try:
                    score = float(raw_q)
                except (TypeError, ValueError):
                    score = 0.0
            self._racer.record(arm_id, score)
            count += 1
        return count

    def record_outcome(
        self,
        context: Mapping[str, Any] | None,
        arm_id: str,
        *,
        quality: float | None = None,
        verified: bool | None = None,
        actual_usd: float = 0.0,
        **_: Any,
    ) -> dict[str, Any]:
        _ = context
        self.dual.record_spend(actual_usd)
        if quality is None or verified is False:
            return {
                "arm_id": arm_id,
                "recorded": False,
                "skipped_reason": "unverified_or_missing_quality",
            }
        if arm_id in self._racer._arms:
            return self._racer.record(arm_id, float(quality))
        return {"arm_id": arm_id, "recorded": False}

    def save(self, path: str | Path | None = None) -> Path:
        target = Path(path) if path is not None else self._state_path
        if target is None:
            raise ValueError("state path must be provided to save RoutingEconomy")
        payload = {
            "schema_version": "unified_routing_economy_v2",
            "mode": self.mode,
            "dual": self.dual.to_dict(),
            "bai_racer": self._racer.to_dict(),
            "negative_ledger_path": self.negative_ledger_path,
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
                fh.flush()
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return target
