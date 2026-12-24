"""Routing Economy: Discounted LinUCB + Lagrangian Budget Dual + DR-OPE Promotion Gate.

Pure Python 3.10+ standard library implementation (`python -I` compatible, `<1ms` per decision).
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from typing import Any, Callable, Iterator, Mapping, Sequence

logger = logging.getLogger(__name__)

LAST_CONTEXT_FALLBACK_REASON: str | None = None
CONTEXT_FALLBACK_COUNT: int = 0

try:
    from fractalpus.storage_io import (
        atomic_write_json as _sio_atomic_write_json,
        file_lock as _sio_file_lock,
        locked_append_jsonl as _sio_locked_append_jsonl,
        sha256_canonical as _sio_sha256_canonical,
    )
    _HAS_STORAGE_IO = True
except ImportError:
    _HAS_STORAGE_IO = False

try:
    from fractalpus.causal_replay import OPEResult
except ImportError:  # pragma: no cover
    @dataclass(frozen=True)
    class OPEResult:  # type: ignore[no-redef]
        value_estimate: float = 0.0
        ci_low: float = 0.0
        ci_high: float = 0.0
        ess: float = 0.0
        verdict: str = "REJECTED"


class HarnessKind(str, Enum):
    """Execution harness kind for a routing arm."""

    LOCAL_JEV = "local_jev"
    GEMINI = "gemini"
    ASTRA = "astra"


@dataclass(frozen=True)
class ArmSpec:
    """Specification of a routable model/tool arm."""

    arm_id: str
    harness: HarnessKind
    model_or_tool: str
    cost_units: float
    base_quality: float
    min_risk_floor: float
    max_risk_ceiling: float
    effort: str | None = None
    max_passes_per_pr: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "harness": self.harness.value,
            "model_or_tool": self.model_or_tool,
            "cost_units": float(self.cost_units),
            "base_quality": float(self.base_quality),
            "min_risk_floor": float(self.min_risk_floor),
            "max_risk_ceiling": float(self.max_risk_ceiling),
            "effort": self.effort,
            "max_passes_per_pr": int(self.max_passes_per_pr),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ArmSpec:
        return cls(
            arm_id=str(data["arm_id"]),
            harness=HarnessKind(str(data["harness"])),
            model_or_tool=str(data["model_or_tool"]),
            cost_units=float(data["cost_units"]),
            base_quality=float(data["base_quality"]),
            min_risk_floor=float(data["min_risk_floor"]),
            max_risk_ceiling=float(data["max_risk_ceiling"]),
            effort=str(data["effort"]) if data.get("effort") is not None else None,
            max_passes_per_pr=int(data.get("max_passes_per_pr", 1)),
        )


DEFAULT_ARMS: tuple[ArmSpec, ...] = (
    ArmSpec(
        arm_id="local_jev_rule",
        harness=HarnessKind.LOCAL_JEV,
        model_or_tool="local_jev_rule",
        cost_units=0.0,
        base_quality=0.55,
        min_risk_floor=0.0,
        max_risk_ceiling=0.45,
        effort=None,
        max_passes_per_pr=1,
    ),
    ArmSpec(
        arm_id="gemini_helium_low",
        harness=HarnessKind.GEMINI,
        model_or_tool="gemini-helium-low",
        cost_units=0.2,
        base_quality=0.68,
        min_risk_floor=0.0,
        max_risk_ceiling=0.70,
        effort="low",
        max_passes_per_pr=1,
    ),
    ArmSpec(
        arm_id="gemini_helium_medium",
        harness=HarnessKind.GEMINI,
        model_or_tool="gemini-helium-medium",
        cost_units=0.5,
        base_quality=0.78,
        min_risk_floor=0.10,
        max_risk_ceiling=0.85,
        effort="medium",
        max_passes_per_pr=1,
    ),
    ArmSpec(
        arm_id="gemini_helium_high",
        harness=HarnessKind.GEMINI,
        model_or_tool="gemini-helium-high",
        cost_units=0.9,
        base_quality=0.84,
        min_risk_floor=0.20,
        max_risk_ceiling=0.95,
        effort="high",
        max_passes_per_pr=1,
    ),
    ArmSpec(
        arm_id="gemini_neon_high",
        harness=HarnessKind.GEMINI,
        model_or_tool="gemini-4-neon-high",
        cost_units=1.5,
        base_quality=0.88,
        min_risk_floor=0.30,
        max_risk_ceiling=1.0,
        effort="high",
        max_passes_per_pr=1,
    ),
)

_DEFAULT_UNIVERSAL_BANNED: tuple[str, ...] = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
)
_DEFAULT_CHILD_ONLY_BANNED: tuple[str, ...] = ("carbon", "neon-xhigh")


def _load_banned_substrings_from_config(is_child: bool) -> list[str]:
    """Load banned model substrings from `.ops/fractalpus.json` or `fractalpus.config.json`."""
    candidates = (
        Path.cwd() / ".ops" / "fractalpus.json",
        Path.cwd() / "fractalpus.config.json",
        Path(__file__).resolve().parent.parent / ".ops" / "fractalpus.json",
        Path(__file__).resolve().parent.parent / "fractalpus.config.json",
    )
    universal: list[str] = list(_DEFAULT_UNIVERSAL_BANNED)
    child_only: list[str] = list(_DEFAULT_CHILD_ONLY_BANNED)
    for cfg_path in candidates:
        if not cfg_path.is_file():
            continue
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        banned = raw.get("banned_models")
        if isinstance(banned, Mapping):
            u_raw = banned.get("universal_substrings")
            c_raw = banned.get("child_only_substrings")
            if isinstance(u_raw, list):
                universal = [str(x).lower() for x in u_raw if str(x).strip()]
            if isinstance(c_raw, list):
                child_only = [str(x).lower() for x in c_raw if str(x).strip()]
            break
    if is_child:
        return list(dict.fromkeys(universal + child_only))
    return list(dict.fromkeys(universal))


def filter_allowed_arms(
    arms: Sequence[ArmSpec],
    banned_substrings: Sequence[str] | None = None,
    *,
    is_child: bool = True,
    max_astra_audits_per_pr: int = 1,
    astra_passes_used: int = 0,
) -> list[ArmSpec]:
    """Filter arms fail-closed against banned models and Astra per-PR pass caps."""
    if banned_substrings is None:
        banned = _load_banned_substrings_from_config(is_child=is_child)
    else:
        banned = [str(s).lower() for s in banned_substrings if str(s).strip()]

    allowed: list[ArmSpec] = []
    for arm in arms:
        arm_id_low = arm.arm_id.lower()
        model_low = arm.model_or_tool.lower()
        if any(sub in arm_id_low or sub in model_low for sub in banned):
            continue
        if arm.harness == HarnessKind.ASTRA:
            cap = min(int(max_astra_audits_per_pr), int(arm.max_passes_per_pr))
            if astra_passes_used >= cap:
                continue
        allowed.append(arm)
    return allowed


def _solve_linear(a: list[list[float]], b: list[float]) -> list[float]:
    """Solve A x = b for small dense systems using Gaussian elimination with partial pivoting."""
    n = len(b)
    aug = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        pivot_row = col
        max_val = abs(aug[col][col])
        for r in range(col + 1, n):
            val = abs(aug[r][col])
            if val > max_val:
                max_val = val
                pivot_row = r
        if pivot_row != col:
            aug[col], aug[pivot_row] = aug[pivot_row], aug[col]
        diag = aug[col][col]
        if abs(diag) < 1e-12:
            diag = 1e-12 if diag >= 0.0 else -1e-12
            aug[col][col] = diag
        inv_diag = 1.0 / diag
        for j in range(col, n + 1):
            aug[col][j] *= inv_diag
        for r in range(n):
            if r == col:
                continue
            factor = aug[r][col]
            if factor == 0.0:
                continue
            for j in range(col, n + 1):
                aug[r][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


def _dot(u: Sequence[float], v: Sequence[float]) -> float:
    return sum(ui * vi for ui, vi in zip(u, v))


def _sha256_canonical(payload: Any) -> str:
    if _HAS_STORAGE_IO:
        return _sio_sha256_canonical(payload)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@contextmanager
def _file_lock(path: Path, timeout_s: float = 10.0, stale_s: float = 60.0) -> Iterator[None]:
    """Cross-process Windows-safe lockfile using O_CREAT | O_EXCL with stale recovery."""
    if _HAS_STORAGE_IO:
        with _sio_file_lock(path, timeout_s=timeout_s, stale_s=stale_s):
            yield
        return

    path = Path(path)
    lock_path = path.with_name(f"{path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + float(timeout_s)
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()} {time.time():.6f}\n".encode("ascii"))
            except OSError:
                pass
            break
        except FileExistsError:
            try:
                stat = lock_path.stat()
                if (time.time() - stat.st_mtime) > float(stale_s):
                    try:
                        os.unlink(lock_path)
                    except OSError:
                        pass
                    continue
            except OSError:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for lock {lock_path}")
            time.sleep(0.01)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(lock_path)
        except OSError:
            pass


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    if _HAS_STORAGE_IO:
        _sio_atomic_write_json(path, payload)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _locked_append_jsonl(path: Path, payload: Mapping[str, Any]) -> None:
    if _HAS_STORAGE_IO:
        _sio_locked_append_jsonl(path, payload)
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
    with _file_lock(path):
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())


def _sqlite_write_state(path: Path, key: str, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS routing_state (key TEXT PRIMARY KEY, payload TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO routing_state (key, payload) VALUES (?, ?)",
            (key, json.dumps(payload, sort_keys=True)),
        )
        conn.commit()
    finally:
        conn.close()


def _sqlite_read_state(path: Path, key: str) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        row = conn.execute(
            "SELECT payload FROM routing_state WHERE key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        data = json.loads(str(row[0]))
        return dict(data) if isinstance(data, Mapping) else None
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()


class DiscountedLinUCB:
    """Pure-stdlib Discounted LinUCB contextual bandit (7x7 default)."""

    def __init__(
        self,
        dim: int = 7,
        alpha: float = 1.0,
        l2_reg: float = 1.0,
        gamma: float = 0.98,
        arms: Sequence[str | ArmSpec] | None = None,
    ) -> None:
        if dim <= 0:
            raise ValueError("dim must be positive")
        self.dim = int(dim)
        self.alpha = float(alpha)
        self.l2_reg = float(l2_reg)
        self.gamma = float(gamma)
        self._A: dict[str, list[list[float]]] = {}
        self._b: dict[str, list[float]] = {}
        self._A_inv: dict[str, list[list[float]]] = {}
        self._theta: dict[str, list[float]] = {}
        if arms is not None:
            for item in arms:
                arm_id = item.arm_id if isinstance(item, ArmSpec) else str(item)
                self._ensure_arm(arm_id)

    def _recompute_cache(self, arm_id: str) -> None:
        a_mat = self._A[arm_id]
        b_vec = self._b[arm_id]
        self._theta[arm_id] = _solve_linear(a_mat, b_vec)
        inv_cols: list[list[float]] = []
        for j in range(self.dim):
            e_j = [1.0 if i == j else 0.0 for i in range(self.dim)]
            inv_cols.append(_solve_linear(a_mat, e_j))
        self._A_inv[arm_id] = [
            [inv_cols[j][i] for j in range(self.dim)]
            for i in range(self.dim)
        ]

    def _ensure_arm(self, arm_id: str) -> None:
        if arm_id not in self._A:
            self._A[arm_id] = [
                [self.l2_reg if i == j else 0.0 for j in range(self.dim)]
                for i in range(self.dim)
            ]
            self._b[arm_id] = [0.0 for _ in range(self.dim)]
            inv_reg = 1.0 / self.l2_reg
            self._A_inv[arm_id] = [
                [inv_reg if i == j else 0.0 for j in range(self.dim)]
                for i in range(self.dim)
            ]
            self._theta[arm_id] = [0.0 for _ in range(self.dim)]

    def _normalize_x(self, x: Sequence[float]) -> list[float]:
        if len(x) != self.dim:
            raise ValueError(f"Expected context vector of dim {self.dim}, got {len(x)}")
        return [float(v) for v in x]

    def score_arm(self, arm_id: str, x: Sequence[float]) -> float:
        """Compute UCB score for a single arm."""
        self._ensure_arm(arm_id)
        xv = self._normalize_x(x)
        theta = self._theta[arm_id]
        a_inv = self._A_inv[arm_id]
        mean = _dot(theta, xv)
        var = 0.0
        for i in range(self.dim):
            xi = xv[i]
            if xi != 0.0:
                var += xi * _dot(a_inv[i], xv)
        return mean + self.alpha * math.sqrt(max(0.0, var))

    def score(self, x: Sequence[float]) -> dict[str, float]:
        """Compute UCB scores for all registered arms."""
        xv = self._normalize_x(x)
        return {arm_id: self.score_arm(arm_id, xv) for arm_id in self._A}

    def update(self, arm_id: str, x: Sequence[float], reward: float) -> None:
        """Update arm sufficient statistics with exponential discounting."""
        self._ensure_arm(arm_id)
        xv = self._normalize_x(x)
        r = float(reward)
        a_mat = self._A[arm_id]
        b_vec = self._b[arm_id]
        g = self.gamma
        reg_floor = (1.0 - g) * self.l2_reg
        for i in range(self.dim):
            xi = xv[i]
            b_vec[i] = g * b_vec[i] + r * xi
            row = a_mat[i]
            for j in range(self.dim):
                row[j] = g * row[j] + xi * xv[j]
                if i == j:
                    row[j] += reg_floor
        self._recompute_cache(arm_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dim": self.dim,
            "alpha": self.alpha,
            "l2_reg": self.l2_reg,
            "gamma": self.gamma,
            "arms": {
                arm_id: {
                    "A": [row[:] for row in self._A[arm_id]],
                    "b": self._b[arm_id][:],
                }
                for arm_id in sorted(self._A)
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DiscountedLinUCB:
        obj = cls(
            dim=int(data["dim"]),
            alpha=float(data["alpha"]),
            l2_reg=float(data["l2_reg"]),
            gamma=float(data["gamma"]),
        )
        arms_raw = data.get("arms", {})
        if isinstance(arms_raw, Mapping):
            for arm_id, state in arms_raw.items():
                if not isinstance(state, Mapping):
                    continue
                obj._A[str(arm_id)] = [[float(v) for v in row] for row in state["A"]]
                obj._b[str(arm_id)] = [float(v) for v in state["b"]]
                obj._recompute_cache(str(arm_id))
        return obj

    def save(self, path: str | Path) -> None:
        target = Path(path)
        payload = self.to_dict()
        if target.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
            _sqlite_write_state(target, "discounted_linucb", payload)
        else:
            with _file_lock(target):
                _atomic_write_json(target, payload)

    @classmethod
    def load(cls, path: str | Path) -> DiscountedLinUCB:
        target = Path(path)
        if target.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
            data = _sqlite_read_state(target, "discounted_linucb")
            if data is None:
                raise FileNotFoundError(f"No discounted_linucb state in {target}")
            return cls.from_dict(data)
        with _file_lock(target):
            data = json.loads(target.read_text(encoding="utf-8"))
        return cls.from_dict(data)

    def locked_update(
        self,
        path: str | Path,
        arm_id: str,
        x: Sequence[float],
        reward: float,
    ) -> None:
        """Atomically load, update, and persist bandit state under a cross-process lock."""
        target = Path(path)
        with _file_lock(target):
            if target.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
                data = _sqlite_read_state(target, "discounted_linucb")
                if data is not None:
                    loaded = self.from_dict(data)
                    self.dim = loaded.dim
                    self.alpha = loaded.alpha
                    self.l2_reg = loaded.l2_reg
                    self.gamma = loaded.gamma
                    self._A = loaded._A
                    self._b = loaded._b
                    self._A_inv = loaded._A_inv
                    self._theta = loaded._theta
                self.update(arm_id, x, reward)
                _sqlite_write_state(target, "discounted_linucb", self.to_dict())
            else:
                if target.is_file():
                    data = json.loads(target.read_text(encoding="utf-8"))
                    loaded = self.from_dict(data)
                    self.dim = loaded.dim
                    self.alpha = loaded.alpha
                    self.l2_reg = loaded.l2_reg
                    self.gamma = loaded.gamma
                    self._A = loaded._A
                    self._b = loaded._b
                    self._A_inv = loaded._A_inv
                    self._theta = loaded._theta
                self.update(arm_id, x, reward)
                _atomic_write_json(target, self.to_dict())


class LagrangianBudgetDual:
    """Dynamic Lagrangian dual variable with P0 risk-floor protection."""

    def __init__(
        self,
        total_budget: float,
        remaining_budget: float | None = None,
        lambda_init: float = 0.0,
        lr: float = 0.1,
        max_lambda: float = 10.0,
        p0_risk_threshold: float = 0.75,
    ) -> None:
        self.total_budget = max(1e-9, float(total_budget))
        self.remaining_budget = (
            self.total_budget
            if remaining_budget is None
            else max(0.0, float(remaining_budget))
        )
        self.lambda_dual = max(0.0, min(float(max_lambda), float(lambda_init)))
        self.lr = float(lr)
        self.max_lambda = float(max_lambda)
        self.p0_risk_threshold = float(p0_risk_threshold)

    def effective_lambda(self, risk: float = 0.0) -> float:
        """Return effective cost penalty, protecting P0 high-risk tasks from starvation."""
        if float(risk) >= self.p0_risk_threshold:
            return 0.0
        used_ratio = 1.0 - (self.remaining_budget / self.total_budget)
        used_ratio = max(0.0, min(1.0, used_ratio))
        dynamic = self.lambda_dual + used_ratio * (self.max_lambda * 0.25)
        return max(0.0, min(self.max_lambda, dynamic))

    def update_dual(self, cost_spent: float, target_cost: float | None = None) -> float:
        """Dual ascent step on budget constraint."""
        target = (self.total_budget * 0.05) if target_cost is None else float(target_cost)
        grad = float(cost_spent) - target
        self.lambda_dual = max(0.0, min(self.max_lambda, self.lambda_dual + self.lr * grad))
        return self.lambda_dual

    @property
    def total_budget_usd(self) -> float:
        return self.total_budget

    @property
    def spent_usd(self) -> float:
        return max(0.0, self.total_budget - self.remaining_budget)

    def record_spend(self, cost_units: float) -> float:
        """Record actual spend and update remaining budget + dual."""
        spent = max(0.0, float(cost_units))
        self.remaining_budget = max(0.0, self.remaining_budget - spent)
        return self.update_dual(spent)

    def record_spend_usd(self, actual_usd: float) -> float:
        """Record actual spend in USD and update remaining budget + dual."""
        return self.record_spend(actual_usd)

    def record_commit_receipt(self, receipt: Any) -> float:
        """Consume actual_usd from a CommitReceipt object or mapping and update dual."""
        if hasattr(receipt, "actual_usd"):
            raw = getattr(receipt, "actual_usd")
        elif isinstance(receipt, Mapping) and "actual_usd" in receipt:
            raw = receipt["actual_usd"]
        else:
            raise ValueError("receipt must provide an 'actual_usd' attribute or key")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError(f"receipt.actual_usd must be a finite number, got {raw!r}")
        actual = float(raw)
        if not math.isfinite(actual) or actual < 0.0:
            raise ValueError(f"receipt.actual_usd must be finite and >= 0, got {actual!r}")
        return self.record_spend_usd(actual)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_budget": self.total_budget,
            "remaining_budget": self.remaining_budget,
            "lambda_dual": self.lambda_dual,
            "lr": self.lr,
            "max_lambda": self.max_lambda,
            "p0_risk_threshold": self.p0_risk_threshold,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LagrangianBudgetDual:
        return cls(
            total_budget=float(data["total_budget"]),
            remaining_budget=float(data["remaining_budget"]),
            lambda_init=float(data["lambda_dual"]),
            lr=float(data.get("lr", 0.1)),
            max_lambda=float(data.get("max_lambda", 10.0)),
            p0_risk_threshold=float(data.get("p0_risk_threshold", 0.75)),
        )


@dataclass(frozen=True)
class RoutingDecision:
    """Result of a single routing decision."""

    arm_id: str
    harness: HarnessKind
    model_or_tool: str
    ucb_score: float
    lagrangian_utility: float
    expected_cost: float
    lambda_dual: float
    shadow_mode: bool
    fallback_reason: str | None
    context_vector: tuple[float, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "harness": self.harness.value,
            "model_or_tool": self.model_or_tool,
            "ucb_score": float(self.ucb_score),
            "lagrangian_utility": float(self.lagrangian_utility),
            "expected_cost": float(self.expected_cost),
            "lambda_dual": float(self.lambda_dual),
            "shadow_mode": bool(self.shadow_mode),
            "fallback_reason": self.fallback_reason,
            "context_vector": list(self.context_vector),
        }


@dataclass(frozen=True)
class PromotionDecision:
    """Result of evaluating a candidate routing policy via DR-OPE."""

    promoted: bool
    ope_result: OPEResult
    reason: str


class PromotionGate:
    """Fail-closed DR-OPE promotion gate for shadow -> active routing."""

    def evaluate_candidate(
        self,
        traces: Sequence[Mapping[str, Any]],
        candidate_policy: Callable[[Mapping[str, Any]], str],
        baseline_value: float = 0.0,
        min_ess: float = 20.0,
    ) -> PromotionDecision:
        try:
            from fractalpus.causal_replay import evaluate_routing_policy_dr_ope
        except ImportError as exc:
            return PromotionDecision(
                promoted=False,
                ope_result=OPEResult(verdict="REJECTED"),
                reason=f"causal_replay.evaluate_routing_policy_dr_ope unavailable: {exc}",
            )

        ope_result = evaluate_routing_policy_dr_ope(
            traces=traces,
            target_policy=candidate_policy,
            baseline_value=baseline_value,
            min_ess=min_ess,
        )
        if ope_result.verdict != "CONFIRMED":
            return PromotionDecision(
                promoted=False,
                ope_result=ope_result,
                reason=f"OPE verdict is {ope_result.verdict}, expected CONFIRMED",
            )
        if ope_result.ci_low <= baseline_value:
            return PromotionDecision(
                promoted=False,
                ope_result=ope_result,
                reason=(
                    f"OPE lower CI ({ope_result.ci_low:.4f}) <= baseline ({baseline_value:.4f})"
                ),
            )
        if ope_result.ess < min_ess:
            return PromotionDecision(
                promoted=False,
                ope_result=ope_result,
                reason=(
                    f"OPE ESS ({ope_result.ess:.2f}) < min_ess ({min_ess:.2f})"
                ),
            )
        return PromotionDecision(
            promoted=True,
            ope_result=ope_result,
            reason="CONFIRMED with ci_low > baseline_value and sufficient ESS",
        )


def _extract_context(task: Any, dim: int = 7) -> tuple[tuple[float, ...], float]:
    """Extract 7-dim context vector and risk score from task."""
    global LAST_CONTEXT_FALLBACK_REASON, CONTEXT_FALLBACK_COUNT
    if isinstance(task, (list, tuple)) and len(task) == dim:
        vec = tuple(float(v) for v in task)
        risk = max(0.0, min(1.0, vec[0]))
        return vec, risk

    try:
        from fractalpus.jev_features import extract_routing_context_vector

        vec_raw = extract_routing_context_vector(task)
        vec = tuple(float(v) for v in vec_raw[:dim])
        if len(vec) < dim:
            vec = vec + (0.0,) * (dim - len(vec))
        risk = float(task.get("risk", vec[0])) if isinstance(task, Mapping) else float(vec[0])
        return vec, max(0.0, min(1.0, risk))
    except Exception as exc:
        CONTEXT_FALLBACK_COUNT += 1
        LAST_CONTEXT_FALLBACK_REASON = f"{type(exc).__name__}: {exc}"
        logger.warning(
            "jev_features.extract_routing_context_vector failed; using fallback context: %s",
            LAST_CONTEXT_FALLBACK_REASON,
        )

    if isinstance(task, Mapping):
        risk = float(task.get("risk", 0.5))
        complexity = float(task.get("complexity", 0.5))
        size_norm = float(task.get("size_norm", 0.5))
        has_tests = 1.0 if task.get("has_tests", False) else 0.0
        is_security = 1.0 if task.get("is_security", False) else 0.0
        urgency = float(task.get("urgency", 0.5))
        vec = (
            max(0.0, min(1.0, risk)),
            max(0.0, min(1.0, complexity)),
            max(0.0, min(1.0, size_norm)),
            has_tests,
            is_security,
            max(0.0, min(1.0, urgency)),
            1.0,
        )
        return vec, max(0.0, min(1.0, risk))

    return (0.5, 0.5, 0.5, 0.0, 0.0, 0.5, 1.0), 0.5


class RoutingEconomy:
    """Top-level Routing Economy coordinator."""

    def __init__(
        self,
        arms: Sequence[ArmSpec] | None = None,
        total_budget: float = 100.0,
        mode: str = "shadow",
        state_path: str | Path | None = None,
        banned_substrings: Sequence[str] | None = None,
    ) -> None:
        self.arms: tuple[ArmSpec, ...] = tuple(arms) if arms is not None else DEFAULT_ARMS
        self.mode = str(mode)
        self.state_path = Path(state_path) if state_path is not None else None
        self.banned_substrings = list(banned_substrings) if banned_substrings is not None else None
        self._banned_cache: dict[bool, list[str]] = {}
        self.bandit = DiscountedLinUCB(dim=7, arms=self.arms)
        self.dual = LagrangianBudgetDual(total_budget=total_budget)
        self.promotion_gate = PromotionGate()
        if self.state_path is not None and self.state_path.is_file():
            self.load(self.state_path)

    def select_arm(
        self,
        task: Any,
        *,
        astra_passes_used: int = 0,
        is_child: bool = True,
        max_astra_audits_per_pr: int = 1,
    ) -> RoutingDecision:
        """Select the optimal allowed arm under Lagrangian budget dual."""
        ctx, risk = _extract_context(task, dim=self.bandit.dim)
        if self.banned_substrings is not None:
            banned = self.banned_substrings
        else:
            if is_child not in self._banned_cache:
                self._banned_cache[is_child] = _load_banned_substrings_from_config(is_child=is_child)
            banned = self._banned_cache[is_child]
        allowed = filter_allowed_arms(
            self.arms,
            banned,
            is_child=is_child,
            max_astra_audits_per_pr=max_astra_audits_per_pr,
            astra_passes_used=astra_passes_used,
        )
        if risk >= self.dual.p0_risk_threshold:
            risk_eligible = [
                a for a in allowed
                if a.harness != HarnessKind.LOCAL_JEV
                and a.min_risk_floor <= risk <= a.max_risk_ceiling
            ]
            if risk_eligible:
                allowed = risk_eligible
        lam = self.dual.effective_lambda(risk=risk)
        shadow = self.mode == "shadow"

        if not allowed:
            return RoutingDecision(
                arm_id="",
                harness=HarnessKind.LOCAL_JEV,
                model_or_tool="",
                ucb_score=0.0,
                lagrangian_utility=0.0,
                expected_cost=0.0,
                lambda_dual=lam,
                shadow_mode=shadow,
                fallback_reason="no_allowed_arms_fail_closed",
                context_vector=ctx,
            )

        best_arm = allowed[0]
        best_ucb = -math.inf
        best_util = -math.inf
        for arm in allowed:
            ucb = self.bandit.score_arm(arm.arm_id, ctx)
            util = ucb - lam * arm.cost_units
            if util > best_util:
                best_util = util
                best_ucb = ucb
                best_arm = arm

        return RoutingDecision(
            arm_id=best_arm.arm_id,
            harness=best_arm.harness,
            model_or_tool=best_arm.model_or_tool,
            ucb_score=best_ucb,
            lagrangian_utility=best_util,
            expected_cost=best_arm.cost_units,
            lambda_dual=lam,
            shadow_mode=shadow,
            fallback_reason=None,
            context_vector=ctx,
        )

    def record_outcome(
        self,
        task: Any,
        arm_id: str,
        quality: float,
        cost_units: float | None = None,
        *,
        actual_usd: float | None = None,
        propensity: float = 1.0,
    ) -> None:
        """Update bandit and Lagrangian dual with observed outcome."""
        del propensity  # Reserved for logged IPS/DR-OPE trace consumers.
        ctx, _ = _extract_context(task, dim=self.bandit.dim)
        self.bandit.update(arm_id, ctx, float(quality))
        spend = (
            actual_usd
            if actual_usd is not None
            else (cost_units if cost_units is not None else 0.0)
        )
        self.dual.record_spend_usd(float(spend))

    def try_promote_shadow(
        self,
        traces: Sequence[Mapping[str, Any]],
        candidate_policy: Callable[[Mapping[str, Any]], str],
        *,
        baseline_value: float = 0.0,
        min_ess: float = 20.0,
    ) -> PromotionDecision:
        """Evaluate candidate policy via DR-OPE and promote from shadow to active if confirmed."""
        decision = self.promotion_gate.evaluate_candidate(
            traces=traces,
            candidate_policy=candidate_policy,
            baseline_value=baseline_value,
            min_ess=min_ess,
        )
        if decision.promoted:
            self.mode = "active"
            if self.state_path is not None:
                self.save(self.state_path)
        return decision

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "arms": [arm.to_dict() for arm in self.arms],
            "bandit": self.bandit.to_dict(),
            "dual": self.dual.to_dict(),
        }

    def save(self, path: str | Path) -> None:
        target = Path(path)
        payload = self.to_dict()
        if target.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
            _sqlite_write_state(target, "routing_economy", payload)
        else:
            with _file_lock(target):
                _atomic_write_json(target, payload)

    def load(self, path: str | Path) -> None:
        target = Path(path)
        if target.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
            data = _sqlite_read_state(target, "routing_economy")
            if data is None:
                raise FileNotFoundError(f"No routing_economy state in {target}")
        else:
            with _file_lock(target):
                data = json.loads(target.read_text(encoding="utf-8"))
        self.mode = str(data.get("mode", self.mode))
        if "arms" in data and isinstance(data["arms"], list):
            self.arms = tuple(ArmSpec.from_dict(a) for a in data["arms"])
        if "bandit" in data and isinstance(data["bandit"], Mapping):
            self.bandit = DiscountedLinUCB.from_dict(data["bandit"])
        if "dual" in data and isinstance(data["dual"], Mapping):
            self.dual = LagrangianBudgetDual.from_dict(data["dual"])


@dataclass(frozen=True)
class RoutingDecisionReceiptV1:
    """Frozen schema receipt for a routing decision (arch_collective_iq.md §4.1)."""

    schema_version: str = "1.0"
    receipt_id: str = ""
    policy_version: str = ""
    policy_mode: str = "shadow"
    conversation_id: str = ""
    budget_reservation_id: str = ""
    input_features: dict[str, Any] = field(default_factory=dict)
    active_gear: str = "cruise"
    jev_signals: dict[str, Any] = field(default_factory=dict)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    selected: dict[str, Any] = field(default_factory=dict)
    reason_codes: list[str] = field(default_factory=list)
    peer_sniper_enabled: bool = False

    def __post_init__(self) -> None:
        if not self.peer_sniper_enabled:
            sel = dict(self.selected) if isinstance(self.selected, Mapping) else {}
            sel.setdefault("external_peer_sniper", False)
            object.__setattr__(self, "selected", sel)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "policy_version": self.policy_version,
            "policy_mode": self.policy_mode,
            "conversation_id": self.conversation_id,
            "budget_reservation_id": self.budget_reservation_id,
            "input_features": dict(self.input_features),
            "active_gear": self.active_gear,
            "jev_signals": dict(self.jev_signals),
            "candidates": [dict(c) for c in self.candidates],
            "selected": dict(self.selected),
            "reason_codes": list(self.reason_codes),
            "peer_sniper_enabled": bool(self.peer_sniper_enabled),
        }

    def content_sha256(self) -> str:
        return _sha256_canonical(self.to_dict())


@dataclass(frozen=True)
class TierOutcomeLedgerEntryV1:
    """Frozen schema entry for a routing tier outcome (arch_collective_iq.md §4.1)."""

    schema_version: str = "1.0"
    entry_id: str = ""
    receipt_id: str = ""
    conversation_id: str = ""
    budget_reservation_id: str = ""
    pr_number: int | None = None
    commit_sha: str = ""
    policy_version: str = ""
    active_gear: str = "cruise"
    model: str = ""
    level: str = ""
    role: str = ""
    risk_tier: str = "R1"
    modality: str = "cli_api"
    first_pass_ci: bool = False
    rework_rounds: int = 0
    merged: bool = False
    rolled_back: bool = False
    colmad_passed: bool = False
    holdout_passed: bool = False
    token_estimate: int = 0
    wall_seconds: float = 0.0
    actual_usd: float = 0.0
    cost_per_merged_pr_usd: float = 0.0
    context_vector: tuple[float, ...] = ()
    reward_scalar: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "entry_id": self.entry_id,
            "receipt_id": self.receipt_id,
            "conversation_id": self.conversation_id,
            "budget_reservation_id": self.budget_reservation_id,
            "pr_number": self.pr_number,
            "commit_sha": self.commit_sha,
            "policy_version": self.policy_version,
            "active_gear": self.active_gear,
            "model": self.model,
            "level": self.level,
            "role": self.role,
            "risk_tier": self.risk_tier,
            "modality": self.modality,
            "first_pass_ci": bool(self.first_pass_ci),
            "rework_rounds": int(self.rework_rounds),
            "merged": bool(self.merged),
            "rolled_back": bool(self.rolled_back),
            "colmad_passed": bool(self.colmad_passed),
            "holdout_passed": bool(self.holdout_passed),
            "token_estimate": int(self.token_estimate),
            "wall_seconds": float(self.wall_seconds),
            "actual_usd": float(self.actual_usd),
            "cost_per_merged_pr_usd": float(self.cost_per_merged_pr_usd),
            "context_vector": [float(v) for v in self.context_vector],
            "reward_scalar": float(self.reward_scalar),
        }

    def content_sha256(self) -> str:
        return _sha256_canonical(self.to_dict())


def emit_routing_decision_receipt(
    path: str | Path,
    receipt: RoutingDecisionReceiptV1,
) -> dict[str, Any]:
    """Append a RoutingDecisionReceiptV1 as a canonical JSONL line under a cross-process lock."""
    payload = receipt.to_dict()
    _locked_append_jsonl(Path(path), payload)
    return payload


def emit_tier_outcome_entry(
    path: str | Path,
    entry: TierOutcomeLedgerEntryV1,
) -> dict[str, Any]:
    """Append a TierOutcomeLedgerEntryV1 as a canonical JSONL line under a cross-process lock."""
    payload = entry.to_dict()
    _locked_append_jsonl(Path(path), payload)
    return payload
