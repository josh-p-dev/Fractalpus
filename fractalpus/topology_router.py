"""Adaptive Topology Router: AdaptOrch + AgentConductor + Symphony-Coord LinUCB + Jev System-1.

Pure Python stdlib implementation (compatible with `python -I`).
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import sys
import tempfile
import time
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, is_dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping

from fractalpus.jev_features import (
    extract_routing_feature_vector,
)
from fractalpus.routing_economy import DiscountedLinUCB

try:
    from fractalpus.routing_economy import RoutingEconomy
except ImportError:  # pragma: no cover
    RoutingEconomy = None  # type: ignore[assignment,misc]

try:
    from fractalpus import storage_io as _storage_io  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover
    _storage_io = None  # type: ignore[assignment]

ARMS: tuple[str, ...] = (
    "single_agent",
    "flat_peer_guild",
    "2tier_lean",
    "heterogeneous_4tier",
)

DAG_SHAPES: tuple[str, ...] = ("parallel", "sequential", "hierarchical", "hybrid")

DEFAULT_STATE_REL_PATH = Path(".ops") / "topology_bandit_state.json"

FEATURE_DIM = 5  # 4 normalized features + 1 bias term

from fractalpus.budget.ledger import (
    HOSTED_JEV_PRICING_BASIS,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)

# Honest hosted-Jev baseline constants (distinct from $0 offline deterministic heuristics in fractalpus.jev_features)
HOSTED_JEV_MODEL_ID = "jev-1.16.0"
HOSTED_JEV_LATENCY_BASELINE_MS = {
    "text_p50_ms": 134.5,
    "text_p95_ms": 220.7,
    "vision_p50_ms": 402.0,
    "vision_p95_ms": 2037.0,
}

# Dispatch-time topology router & calibration ledger constants
TOPOLOGIES: tuple[str, ...] = (
    "flat_dag_successor",
    "fractalpus_4tier",
    "heterarchy",
)

RIGHT_SIZED_TOPOLOGIES: tuple[str, ...] = (
    "1hop_sniper",
    "l1_to_l3",
)

_WRAPPER_TOPOLOGIES: frozenset[str] = frozenset(
    {
        "heterogeneous_4tier",
        "fractalpus_4tier",
        "2tier_lean",
    }
)

ALLOWED_FEATURE_FIELDS: frozenset[str] = frozenset(
    {
        "files",
        "shared_contracts",
        "prior_art_hit",
        "estimated_steps",
        "risk",
    }
)

FORBIDDEN_LEAKAGE_FIELDS: frozenset[str] = frozenset(
    {
        "elapsed_seconds",
        "winner",
        "rank",
        "outcomes",
        "pass_rate",
        "regret_seconds",
        "actual_topology",
        "duration_seconds",
        "latency_seconds",
        "oracle_winner",
        "oracle_elapsed_seconds",
        "score",
        "scores",
        "metrics",
        "results",
        "race_outcomes",
    }
)

VALID_RISKS: frozenset[str] = frozenset({"low", "medium", "high"})
MIN_CALIBRATED_SAMPLES = 10


class LeakageError(ValueError):
    """Raised when post-hoc outcome fields leak into dispatch-time features."""


@dataclass
class TopologyDecision:
    """Result of routing a task specification to an agent topology."""

    topology: str
    arm_id: str
    confidence: float
    ucb_scores: dict[str, float]
    dag_shape: str
    density_penalty: float
    jev_used: bool
    fallback_reason: str | None
    features: dict[str, float]
    economy_decision: dict[str, Any] | None = None
    propensity: float = 1.0
    feature_hash: str = ""
    feature_vector: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize decision to a JSON-compatible dictionary."""
        return asdict(self)


@contextlib.contextmanager
def _file_lock(path: Path, timeout_s: float = 5.0, stale_s: float = 30.0) -> Iterator[None]:
    """Cross-process exclusive lockfile with storage_io delegation and pure-stdlib fallback."""
    if _storage_io is not None and hasattr(_storage_io, "file_lock"):
        with _storage_io.file_lock(path, timeout_s=timeout_s):
            yield
        return
    lock_path = path.with_name(f"{path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {time.time():.6f}".encode("utf-8"))
            break
        except FileExistsError:
            try:
                if (time.time() - lock_path.stat().st_mtime) > stale_s:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out acquiring lock: {lock_path}")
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
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _atomic_write_json(target: Path, data: dict[str, Any]) -> None:
    """Write JSON atomically via storage_io or mkstemp+fsync+os.replace fallback."""
    if _storage_io is not None and hasattr(_storage_io, "atomic_write_json"):
        _storage_io.atomic_write_json(target, data)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _locked_append_jsonl(target: Path, record: dict[str, Any]) -> None:
    """Append a single JSONL record atomically under a cross-process lock."""
    if _storage_io is not None and hasattr(_storage_io, "locked_append_jsonl"):
        _storage_io.locked_append_jsonl(target, record)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"
    with _file_lock(target):
        with open(target, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())


class LinUCBBandit:
    """Online LinUCB contextual multi-armed bandit delegating to DiscountedLinUCB."""

    def __init__(
        self,
        *,
        alpha: float = 1.0,
        l2_reg: float = 1.0,
        arms: tuple[str, ...] = ARMS,
    ) -> None:
        self.alpha = float(alpha)
        self.l2_reg = float(l2_reg)
        self.arms = tuple(arms)
        self._kernel = DiscountedLinUCB(
            dim=FEATURE_DIM,
            alpha=self.alpha,
            l2_reg=self.l2_reg,
            gamma=1.0,
            arms=self.arms,
        )
        self.pulls: dict[str, int] = {arm: 0 for arm in self.arms}

    @property
    def A(self) -> dict[str, list[list[float]]]:
        return self._kernel._A

    @A.setter
    def A(self, value: dict[str, list[list[float]]]) -> None:
        self._kernel._A = value
        for arm in value:
            if arm in self._kernel._b:
                self._kernel._recompute_cache(arm)

    @property
    def b(self) -> dict[str, list[float]]:
        return self._kernel._b

    @b.setter
    def b(self, value: dict[str, list[float]]) -> None:
        self._kernel._b = value
        for arm in value:
            if arm in self._kernel._A:
                self._kernel._recompute_cache(arm)

    def score(self, x: list[float]) -> dict[str, float]:
        """Compute LinUCB score for each arm given feature vector x."""
        self._kernel.alpha = self.alpha
        scores = self._kernel.score(x)
        return {arm: scores[arm] for arm in self.arms if arm in scores}

    def update(self, arm_id: str, x: list[float], reward: float) -> None:
        """Update ridge regression parameters for the chosen arm."""
        if arm_id not in self._kernel._A:
            raise ValueError(f"Unknown arm_id: {arm_id!r}")
        self._kernel.update(arm_id, x, reward)
        self.pulls[arm_id] = self.pulls.get(arm_id, 0) + 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize bandit state to a JSON-compatible dictionary."""
        return {
            "alpha": self.alpha,
            "l2_reg": self.l2_reg,
            "arms": list(self.arms),
            "feature_schema": "rfv_v1",
            "A": {arm: [row[:] for row in self._kernel._A[arm]] for arm in self.arms if arm in self._kernel._A},
            "b": {arm: self._kernel._b[arm][:] for arm in self.arms if arm in self._kernel._b},
            "pulls": dict(self.pulls),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LinUCBBandit:
        """Restore bandit state from a dictionary (legacy or kernel schema)."""
        arms_raw = data.get("arms", ARMS)
        if isinstance(arms_raw, dict):
            arms = tuple(arms_raw.keys())
        else:
            arms = tuple(arms_raw)
        bandit = cls(
            alpha=float(data.get("alpha", 1.0)),
            l2_reg=float(data.get("l2_reg", 1.0)),
            arms=arms,
        )
        if "A" in data and isinstance(data["A"], dict):
            bandit._kernel._A = {
                arm: [[float(v) for v in row] for row in data["A"][arm]]
                for arm in arms
                if arm in data["A"]
            }
        elif isinstance(arms_raw, dict):
            bandit._kernel._A = {
                arm: [[float(v) for v in row] for row in arms_raw[arm]["A"]]
                for arm in arms
                if isinstance(arms_raw.get(arm), dict) and "A" in arms_raw[arm]
            }
        if "b" in data and isinstance(data["b"], dict):
            bandit._kernel._b = {
                arm: [float(v) for v in data["b"][arm]]
                for arm in arms
                if arm in data["b"]
            }
        elif isinstance(arms_raw, dict):
            bandit._kernel._b = {
                arm: [float(v) for v in arms_raw[arm]["b"]]
                for arm in arms
                if isinstance(arms_raw.get(arm), dict) and "b" in arms_raw[arm]
            }
        for arm in arms:
            if arm in bandit._kernel._A and arm in bandit._kernel._b:
                bandit._kernel._recompute_cache(arm)
        if "pulls" in data:
            bandit.pulls = {
                arm: int(data["pulls"].get(arm, 0)) for arm in arms
            }
        return bandit

    def save(self, path: str | Path) -> Path:
        """Persist bandit state to JSON file atomically under a cross-process lock."""
        target = Path(path)
        with _file_lock(target):
            _atomic_write_json(target, self.to_dict())
        return target

    @classmethod
    def load(cls, path: str | Path) -> LinUCBBandit:
        """Load bandit state from JSON file under a lock, or return fresh bandit if missing."""
        target = Path(path)
        if not target.is_file():
            return cls()
        with _file_lock(target):
            if not target.is_file():
                return cls()
            data = json.loads(target.read_text(encoding="utf-8"))
        return cls.from_dict(data)


def get_default_state_path(repo_root: str | Path | None = None) -> Path:
    """Return `.ops/topology_bandit_state.json` relative to repo_root or cwd."""
    base = Path(repo_root) if repo_root is not None else Path.cwd()
    return base / DEFAULT_STATE_REL_PATH


def _task_to_dict(task_spec: Any) -> dict[str, Any]:
    if isinstance(task_spec, dict):
        return dict(task_spec)
    if is_dataclass(task_spec):
        return asdict(task_spec)
    if hasattr(task_spec, "__dict__"):
        return dict(vars(task_spec))
    raise TypeError(f"Unsupported task_spec type: {type(task_spec).__name__}")


def _extract_dag(task: dict[str, Any]) -> tuple[list[str], list[tuple[str, str]]]:
    """Extract (nodes, edges) from task_spec."""
    raw_edges = task.get("edges") or task.get("dependencies") or []
    edges: list[tuple[str, str]] = []
    node_set: set[str] = set()

    raw_nodes = task.get("nodes") or task.get("vertices") or []
    for n in raw_nodes:
        s = str(n)
        node_set.add(s)

    for edge in raw_edges:
        if isinstance(edge, (list, tuple)) and len(edge) >= 2:
            u, v = str(edge[0]), str(edge[1])
            edges.append((u, v))
            node_set.add(u)
            node_set.add(v)
        elif isinstance(edge, dict) and "from" in edge and "to" in edge:
            u, v = str(edge["from"]), str(edge["to"])
            edges.append((u, v))
            node_set.add(u)
            node_set.add(v)

    if not node_set:
        file_count = max(1, int(task.get("file_count", 1) or 1))
        node_set = {f"n{i}" for i in range(file_count)}

    return sorted(node_set), edges


def classify_dag_shape(task_spec: Any) -> tuple[str, dict[str, float]]:
    """AdaptOrch O(|V| + |E|) task DAG shape classification.

    Returns (dag_shape, dag_metrics).
    """
    task = _task_to_dict(task_spec)
    nodes, edges = _extract_dag(task)
    v_count = len(nodes)
    e_count = len(edges)

    adj: dict[str, list[str]] = defaultdict(list)
    in_deg: dict[str, int] = {n: 0 for n in nodes}
    out_deg: dict[str, int] = {n: 0 for n in nodes}

    for u, v in edges:
        if u == v:
            continue
        adj[u].append(v)
        in_deg[v] = in_deg.get(v, 0) + 1
        out_deg[u] = out_deg.get(u, 0) + 1

    # Kahn's algorithm for topological order + longest-path level assignment
    queue: deque[str] = deque(n for n in nodes if in_deg[n] == 0)
    level: dict[str, int] = {n: 0 for n in nodes}
    visited = 0

    while queue:
        u = queue.popleft()
        visited += 1
        for v in adj[u]:
            if level[u] + 1 > level[v]:
                level[v] = level[u] + 1
            in_deg[v] -= 1
            if in_deg[v] == 0:
                queue.append(v)

    # If cycle exists, treat as hybrid
    has_cycle = visited < v_count
    max_depth = max(level.values(), default=0)
    level_counts: dict[int, int] = defaultdict(int)
    for n in nodes:
        level_counts[level[n]] += 1
    max_width = max(level_counts.values(), default=1)
    max_out = max(out_deg.values(), default=0)
    max_in = max(
        (sum(1 for u, v in edges if v == n and u != v) for n in nodes),
        default=0,
    )

    metrics = {
        "v_count": float(v_count),
        "e_count": float(e_count),
        "max_depth": float(max_depth),
        "max_width": float(max_width),
        "max_out": float(max_out),
        "max_in": float(max_in),
    }

    if has_cycle:
        return "hybrid", metrics
    if e_count == 0 or max_depth == 0:
        return "parallel", metrics
    if max_width == 1 and max_depth >= 1:
        return "sequential", metrics
    if max_depth >= 2 and max_out >= 2 and max_in <= 1:
        return "hierarchical", metrics
    if max_depth == 1 and max_out >= 2 and max_in <= 1:
        return "hierarchical", metrics
    return "hybrid", metrics


def _extract_features(task: dict[str, Any], dag_metrics: dict[str, float]) -> tuple[dict[str, float], list[float]]:
    """Extract normalized contextual features + bias for LinUCB."""
    file_count = float(task.get("file_count", dag_metrics["v_count"]) or 1.0)
    coupling_score = float(task.get("coupling_score", 0.0) or 0.0)
    cognitive_depth = float(task.get("cognitive_depth", 0.5) or 0.5)
    default_fanout = (
        dag_metrics["e_count"] / max(1.0, dag_metrics["v_count"])
        if dag_metrics["v_count"] > 0
        else 0.0
    )
    dependency_fanout = float(task.get("dependency_fanout", default_fanout) or 0.0)

    # Normalize to [0, 1]
    fc_norm = min(1.0, max(0.0, file_count / 20.0))
    cs_norm = min(1.0, max(0.0, coupling_score))
    cd_norm = min(1.0, max(0.0, cognitive_depth))
    df_norm = min(1.0, max(0.0, dependency_fanout / 5.0))

    features = {
        "file_count": fc_norm,
        "coupling_score": cs_norm,
        "cognitive_depth": cd_norm,
        "dependency_fanout": df_norm,
    }
    vec = [fc_norm, cs_norm, cd_norm, df_norm, 1.0]
    return features, vec


def _compute_density_penalty(
    features: dict[str, float],
    dag_metrics: dict[str, float],
) -> float:
    """AgentConductor density-aware layered DAG cost penalty.

    Higher penalty on small or tightly coupled tasks to discourage
    over-coordinated topologies (2tier_lean, heterogeneous_4tier).
    """
    v_count = max(1.0, dag_metrics["v_count"])
    e_count = dag_metrics["e_count"]
    max_possible_edges = max(1.0, v_count * (v_count - 1.0) / 2.0)
    dag_density = min(1.0, e_count / max_possible_edges) if v_count > 1.0 else 0.0

    small_task_factor = max(0.0, 1.0 - features["file_count"] * 2.0)
    coupling_factor = features["coupling_score"]
    penalty = 0.4 * small_task_factor + 0.35 * coupling_factor + 0.25 * dag_density
    return round(min(1.0, max(0.0, penalty)), 6)


def _try_jev_features(task: dict[str, Any]) -> tuple[dict[str, float] | None, str | None]:
    """Attempt $0 offline deterministic heuristic feature extraction via pure-stdlib jev_features (distinct from hosted jev-1.16.0 API)."""
    if "fractalpus.jev_adapter" in sys.modules and sys.modules["fractalpus.jev_adapter"] is None:
        return None, "jev_adapter_disabled"
    extractor = None
    try:
        from fractalpus.jev_features import extract_topology_features as _local_extractor

        extractor = _local_extractor
    except ImportError:
        try:
            from jev_features import extract_topology_features as _sibling_extractor  # type: ignore[import-not-found]

            extractor = _sibling_extractor
        except ImportError:
            try:
                from fractalpus._paths import load_plugin_script

                jev_adapter = load_plugin_script("jev_adapter")
                candidate = getattr(jev_adapter, "extract_topology_features", None)
                if callable(candidate):
                    extractor = candidate
            except Exception:
                extractor = None

    if not callable(extractor):
        return None, "jev_extractor_missing"

    try:
        result = extractor(task)
        if not isinstance(result, dict):
            return None, "jev_invalid_response"
        return {k: float(v) for k, v in result.items() if isinstance(v, (int, float))}, None
    except Exception as exc:
        return None, f"jev_runtime_error:{type(exc).__name__}"


def _resolve_bandit(bandit_state: LinUCBBandit | dict[str, Any] | str | Path | None) -> LinUCBBandit:
    if bandit_state is None:
        return LinUCBBandit()
    if isinstance(bandit_state, LinUCBBandit):
        return bandit_state
    if isinstance(bandit_state, dict):
        return LinUCBBandit.from_dict(bandit_state)
    if isinstance(bandit_state, (str, Path)):
        return LinUCBBandit.load(bandit_state)
    raise TypeError(f"Unsupported bandit_state type: {type(bandit_state).__name__}")


def route_topology(
    task_spec: Any,
    *,
    bandit_state: LinUCBBandit | dict[str, Any] | str | Path | None = None,
    use_jev: bool = False,
    use_economy: bool = False,
    economy: RoutingEconomy | None = None,
) -> TopologyDecision:
    """Route a task specification to an optimal agent topology."""
    task = _task_to_dict(task_spec)
    dag_shape, dag_metrics = classify_dag_shape(task)
    features, vec = _extract_features(task, dag_metrics)

    jev_used = False
    fallback_reason: str | None = None
    if use_jev:
        jev_feats, fallback_reason = _try_jev_features(task)
        if jev_feats is not None:
            jev_used = True
            for key in ("file_count", "coupling_score", "cognitive_depth", "dependency_fanout"):
                if key in jev_feats:
                    features[key] = min(1.0, max(0.0, float(jev_feats[key])))
            vec = [
                features["file_count"],
                features["coupling_score"],
                features["cognitive_depth"],
                features["dependency_fanout"],
                1.0,
            ]

    density_penalty = _compute_density_penalty(features, dag_metrics)
    rfv = extract_routing_feature_vector(task)
    vec = rfv.to_topology_vec()
    bandit = _resolve_bandit(bandit_state)
    raw_scores = bandit.score(vec)

    # Modulate UCB scores by DAG shape prior + AgentConductor density penalty
    shape_priors: dict[str, dict[str, float]] = {
        "parallel": {
            "single_agent": -0.1,
            "flat_peer_guild": 0.25,
            "2tier_lean": 0.1,
            "heterogeneous_4tier": -0.05,
        },
        "sequential": {
            "single_agent": 0.25,
            "flat_peer_guild": -0.05,
            "2tier_lean": 0.0,
            "heterogeneous_4tier": -0.2,
        },
        "hierarchical": {
            "single_agent": -0.1,
            "flat_peer_guild": 0.05,
            "2tier_lean": 0.25,
            "heterogeneous_4tier": 0.2,
        },
        "hybrid": {
            "single_agent": -0.05,
            "flat_peer_guild": 0.1,
            "2tier_lean": 0.2,
            "heterogeneous_4tier": 0.15,
        },
    }

    priors = shape_priors.get(dag_shape, shape_priors["hybrid"])
    modulated_scores: dict[str, float] = {}
    for arm in ARMS:
        score = raw_scores.get(arm, 0.0) + priors.get(arm, 0.0)
        if arm == "2tier_lean":
            score -= 0.5 * density_penalty
        elif arm == "heterogeneous_4tier":
            score -= 0.8 * density_penalty
        modulated_scores[arm] = round(score, 6)

    sorted_arms = sorted(ARMS, key=lambda a: modulated_scores[a], reverse=True)
    best_arm = sorted_arms[0]
    second_score = modulated_scores[sorted_arms[1]] if len(sorted_arms) > 1 else 0.0
    margin = max(0.0, modulated_scores[best_arm] - second_score)
    confidence = round(1.0 / (1.0 + math.exp(-3.0 * margin)), 6)
    # route_topology selects deterministically via argmax over modulated scores.
    propensity = 1.0

    economy_decision: dict[str, Any] | None = None
    if use_economy or economy is not None:
        if economy is not None:
            active_economy = economy
        elif RoutingEconomy is not None:
            active_economy = RoutingEconomy()
        else:
            raise ImportError("fractalpus.routing_economy is required when use_economy=True")
        economy_decision = active_economy.select_arm(task).to_dict()

    return TopologyDecision(
        topology=best_arm,
        arm_id=best_arm,
        confidence=confidence,
        ucb_scores=modulated_scores,
        dag_shape=dag_shape,
        density_penalty=density_penalty,
        jev_used=jev_used,
        fallback_reason=fallback_reason,
        features=features,
        economy_decision=economy_decision,
        propensity=propensity,
        feature_hash=rfv.feature_hash(),
        feature_vector=rfv.to_dict(),
    )


def update_bandit(
    bandit_state: LinUCBBandit | dict[str, Any] | str | Path | None,
    task_spec: Any,
    chosen_arm: str,
    reward: float,
    *,
    state_path: str | Path | None = None,
) -> LinUCBBandit:
    """Update LinUCB bandit with observed reward and optionally persist to state_path."""
    bandit = _resolve_bandit(bandit_state)
    task = _task_to_dict(task_spec)
    rfv = extract_routing_feature_vector(task)
    bandit.update(chosen_arm, rfv.to_topology_vec(), reward)
    if state_path is not None:
        bandit.save(state_path)
    return bandit


def _clamp_unit_float(value: Any) -> float | None:
    """Return finite float clamped to [0.0, 1.0], or None if invalid."""
    if value is None or isinstance(value, bool):
        return None
    try:
        fval = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fval):
        return None
    return max(0.0, min(1.0, fval))


def _extract_assessed_uncertainty(result: Any) -> float | None:
    """Extract and clamp epistemic uncertainty from any Contract B result shape."""
    if result is None or isinstance(result, bool):
        return None
    if isinstance(result, (int, float)):
        return _clamp_unit_float(result)
    if isinstance(result, Mapping):
        raw = result.get("epistemic_uncertainty")
        if raw is None:
            raw = result.get("uncertainty")
        return _clamp_unit_float(raw)
    raw = getattr(result, "epistemic_uncertainty", None)
    if raw is None:
        raw = getattr(result, "uncertainty", None)
    clamped = _clamp_unit_float(raw)
    if clamped is not None:
        return clamped
    to_dict_fn = getattr(result, "to_dict", None)
    if callable(to_dict_fn):
        as_dict = to_dict_fn()
        if isinstance(as_dict, Mapping):
            raw_d = as_dict.get("epistemic_uncertainty")
            if raw_d is None:
                raw_d = as_dict.get("uncertainty")
            return _clamp_unit_float(raw_d)
    return None


def _derive_epistemic_uncertainty(
    task: dict[str, Any],
    eff_ops_dir: Path | None,
) -> float | None:
    """Extract epistemic uncertainty from task_spec or fail-open calibration tracker."""
    direct = _clamp_unit_float(task.get("epistemic_uncertainty"))
    if direct is not None:
        return direct
    if eff_ops_dir is None:
        return None
    outcomes_path = eff_ops_dir / "calibration_outcomes.jsonl"
    if not outcomes_path.is_file():
        return None
    try:
        from fractalpus.calibration import brier_tracker as _bt

        load_fn = getattr(_bt, "load_outcomes", None)
        if not callable(load_fn):
            return None
        outcomes_raw = load_fn(outcomes_path)
        if (
            isinstance(outcomes_raw, tuple)
            and len(outcomes_raw) == 2
            and isinstance(outcomes_raw[0], (list, tuple))
        ):
            outcomes = outcomes_raw[0]
        else:
            outcomes = outcomes_raw
        if not outcomes:
            return None

        assess_fn = getattr(_bt, "assess_epistemic_uncertainty", None)
        if callable(assess_fn):
            assessed = assess_fn(outcomes=outcomes)
            clamped = _extract_assessed_uncertainty(assessed)
            if clamped is not None:
                return clamped

        compute_fn = getattr(_bt, "compute_colmad_weights", None)
        if callable(compute_fn):
            weights_summary = compute_fn(outcomes)
            reports = weights_summary.get("reports", {}) if isinstance(weights_summary, Mapping) else {}
            briers = [
                float(rep["brier_score"])
                for rep in reports.values()
                if isinstance(rep, Mapping)
                and not isinstance(rep.get("brier_score"), bool)
                and isinstance(rep.get("brier_score"), (int, float))
                and math.isfinite(float(rep["brier_score"]))
            ]
            if briers:
                return _clamp_unit_float(sum(briers) / len(briers))
    except Exception:
        return None
    return None


def _speculative_fork_k_from_uncertainty(epistemic_uncertainty: float | None) -> int:
    """Map epistemic uncertainty to algorithmic search-tree branching factor (1..3)."""
    if epistemic_uncertainty is None or epistemic_uncertainty < 0.35:
        return 1
    if epistemic_uncertainty < 0.65:
        return 2
    return 3


def _build_voi_summary(repo_root: Path | None) -> dict[str, Any]:
    """Fail-open optional Value-of-Information scout module summary."""
    try:
        from fractalpus import voi_planner as _voi

        summary: dict[str, Any] = {
            "available": True,
            "module": "fractalpus.voi_planner",
        }
        exports = getattr(_voi, "__all__", None)
        if isinstance(exports, (list, tuple)):
            summary["exports_count"] = len(exports)
        if repo_root is not None:
            summary["repo_root_present"] = repo_root.is_dir()
        return summary
    except Exception as exc:
        return {
            "available": False,
            "reason": f"{type(exc).__name__}: {exc}",
        }


def _compute_file_count(task: dict[str, Any], owned_globs: list[str]) -> int:
    """Compute task file count from explicit field, owned_globs, or files."""
    raw_fc = task.get("file_count")
    if raw_fc is not None and not isinstance(raw_fc, bool):
        try:
            return max(0, int(raw_fc))
        except (TypeError, ValueError):
            pass
    if owned_globs:
        return len(owned_globs)
    raw_files = task.get("files")
    if isinstance(raw_files, (list, tuple, set)):
        return len(raw_files)
    if raw_files is not None and not isinstance(raw_files, bool):
        try:
            return max(0, int(raw_files))
        except (TypeError, ValueError):
            pass
    return 1


def _transmission_to_dict(decision: Any) -> dict[str, Any]:
    if decision is None:
        return {}
    if isinstance(decision, dict):
        return dict(decision)
    if hasattr(decision, "to_dict") and callable(decision.to_dict):
        return dict(decision.to_dict())
    if is_dataclass(decision):
        return asdict(decision)
    return {}


def route_epistemic_compute(
    task_spec: Any,
    *,
    repo_root: str | Path | None = None,
    ops_dir: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
    use_jev: bool = False,
) -> dict[str, Any]:
    """Compose topology routing, epistemic uncertainty, auto-transmission, VoI, and partitioning."""
    task = _task_to_dict(task_spec)
    eff_repo_root = Path(repo_root) if repo_root is not None else None
    eff_ops_dir = (
        Path(ops_dir)
        if ops_dir is not None
        else (eff_repo_root / ".ops" if eff_repo_root is not None else None)
    )

    # 1) Topology classification
    topo_decision = route_topology(task, use_jev=use_jev)
    topology_dict = topo_decision.to_dict()

    # 2) Optional epistemic uncertainty derivation
    eff_uncertainty = _derive_epistemic_uncertainty(task, eff_ops_dir)

    # 3) Calibrated Auto-Transmission gear & model selection (lazy fail-open)
    owned_globs_raw = task.get("owned_globs") or []
    owned_globs = [str(g) for g in owned_globs_raw] if isinstance(owned_globs_raw, (list, tuple)) else []
    retry_count_raw = task.get("retry_count", 0)
    try:
        retry_count = int(retry_count_raw or 0)
    except (TypeError, ValueError):
        retry_count = 0

    transmission_dict: dict[str, Any] | None = None
    transmission_error: str | None = None
    try:
        from fractalpus.auto_transmission import select_transmission_gear_and_model

        tx_decision = select_transmission_gear_and_model(
            level=str(task.get("level") or "worker"),
            role=str(task.get("role") or "worker"),
            title=str(task.get("title") or ""),
            brief_text=str(task.get("brief_text") or task.get("brief") or ""),
            owned_globs=owned_globs,
            retry_count=retry_count,
            cfg=cfg,
            cwd=eff_repo_root,
            ops_dir=eff_ops_dir,
            use_jev=use_jev,
            emit_ledger=False,
            epistemic_uncertainty=eff_uncertainty,
        )
        transmission_dict = _transmission_to_dict(tx_decision)
    except Exception as exc:
        transmission_error = f"{type(exc).__name__}: {exc}"

    if eff_uncertainty is None and transmission_dict:
        eff_uncertainty = _clamp_unit_float(transmission_dict.get("epistemic_uncertainty"))

    # 4) Speculative fork trigger (algorithmic search-tree branching factor 1..3)
    raw_fork_k = transmission_dict.get("speculative_fork_k") if transmission_dict else None
    if isinstance(raw_fork_k, int) and not isinstance(raw_fork_k, bool) and 1 <= raw_fork_k <= 3:
        speculative_fork_k = raw_fork_k
    else:
        speculative_fork_k = _speculative_fork_k_from_uncertainty(eff_uncertainty)
    should_fork = speculative_fork_k > 1

    # 5) Optional VoI scout summary
    voi_summary = _build_voi_summary(eff_repo_root)

    # 6) Amdahl partition flag
    file_count = _compute_file_count(task, owned_globs)
    needs_partition = int(file_count) > 15
    recommended_partitioner = (
        "fractalpus.architect.wave_partitioner" if needs_partition else None
    )
    partitioner_available: bool | None = None
    if needs_partition and eff_repo_root is not None:
        try:
            import importlib

            importlib.import_module("fractalpus.architect.wave_partitioner")
            partitioner_available = True
        except Exception:
            partitioner_available = False

    # 7) Explicit receipt_kind
    tx_source = str(transmission_dict.get("source") or "") if transmission_dict else ""
    tx_jev_call_id = transmission_dict.get("jev_call_id") if transmission_dict else None
    if tx_source in ("jev_hosted", "thompson+jev_hosted") and tx_jev_call_id:
        receipt_kind = "measured_live"
    else:
        receipt_kind = "deterministic_offline_parity"

    result: dict[str, Any] = {
        "topology": topology_dict,
        "transmission": transmission_dict,
        "epistemic_uncertainty": eff_uncertainty,
        "speculative_fork_k": speculative_fork_k,
        "should_fork": should_fork,
        "voi_summary": voi_summary,
        "file_count": int(file_count),
        "needs_partition": needs_partition,
        "recommended_partitioner": recommended_partitioner,
        "receipt_kind": receipt_kind,
    }
    if transmission_error is not None:
        result["transmission_error"] = transmission_error
    if partitioner_available is not None:
        result["partitioner_available"] = partitioner_available
    return result


class EpistemicComputeRouter:
    """Unified epistemic compute router composing topology, uncertainty, gear, VoI, and partitioning."""

    def __init__(
        self,
        *,
        repo_root: str | Path | None = None,
        ops_dir: str | Path | None = None,
        cfg: dict[str, Any] | None = None,
        use_jev: bool = False,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else None
        self.ops_dir = Path(ops_dir) if ops_dir is not None else None
        self.cfg = cfg
        self.use_jev = bool(use_jev)

    def route(
        self,
        task_spec: Any,
        *,
        use_jev: bool | None = None,
        cfg: dict[str, Any] | None = None,
        ops_dir: str | Path | None = None,
        repo_root: str | Path | None = None,
    ) -> dict[str, Any]:
        """Route a task specification through the full epistemic compute pipeline."""
        return route_epistemic_compute(
            task_spec,
            repo_root=self.repo_root if repo_root is None else repo_root,
            ops_dir=self.ops_dir if ops_dir is None else ops_dir,
            cfg=self.cfg if cfg is None else cfg,
            use_jev=self.use_jev if use_jev is None else use_jev,
        )


def _run_self_test() -> int:
    """Run deterministic self-tests for topology_router."""
    # 1. Parallel DAG
    d_par = route_topology({"file_count": 6, "edges": [], "coupling_score": 0.1})
    assert d_par.dag_shape == "parallel", f"Expected parallel, got {d_par.dag_shape}"
    assert d_par.topology in ARMS

    # 2. Sequential DAG
    d_seq = route_topology(
        {
            "nodes": ["a", "b", "c"],
            "edges": [("a", "b"), ("b", "c")],
            "file_count": 3,
            "coupling_score": 0.7,
        }
    )
    assert d_seq.dag_shape == "sequential", f"Expected sequential, got {d_seq.dag_shape}"

    # 3. Hierarchical DAG
    d_hier = route_topology(
        {
            "nodes": ["root", "c1", "c2", "g1", "g2"],
            "edges": [("root", "c1"), ("root", "c2"), ("c1", "g1"), ("c2", "g2")],
            "file_count": 12,
            "coupling_score": 0.2,
            "cognitive_depth": 0.8,
        }
    )
    assert d_hier.dag_shape == "hierarchical", f"Expected hierarchical, got {d_hier.dag_shape}"

    # 4. Bandit update + serialization roundtrip
    bandit = LinUCBBandit()
    updated = update_bandit(bandit, {"file_count": 8, "coupling_score": 0.2}, "flat_peer_guild", 1.0)
    assert updated.pulls["flat_peer_guild"] == 1
    restored = LinUCBBandit.from_dict(updated.to_dict())
    assert restored.pulls["flat_peer_guild"] == 1

    # 5. $0 offline deterministic heuristic feature extraction (distinct from hosted jev-1.16.0 API; works offline without JEV_API_KEY)
    d_jev_small = route_topology({"file_count": 2, "title": "fix typo"}, use_jev=True)
    d_jev_large = route_topology(
        {
            "file_count": 14,
            "title": "distributed concurrency migration",
            "edges": [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")],
        },
        use_jev=True,
    )
    assert d_jev_small.jev_used is True, f"Expected jev_used=True, got {d_jev_small.fallback_reason}"
    assert d_jev_small.fallback_reason is None
    assert d_jev_large.jev_used is True
    assert d_jev_small.features != d_jev_large.features

    # 6. Dispatch-time predictor + zero-leakage validation + locked ledger roundtrip
    pred = predict_topology({"files": 1, "shared_contracts": 0, "risk": "low"})
    assert pred["topology"] == "flat_dag_successor"
    assert pred["sample_size_honesty"] == "low_confidence_few_samples"
    leaked_raised = False
    try:
        predict_topology({"files": 1, "winner": "flat_dag_successor"})
    except LeakageError:
        leaked_raised = True
    assert leaked_raised, "Expected LeakageError for forbidden post-hoc field"
    with tempfile.TemporaryDirectory() as tmpdir:
        ledger_file = Path(tmpdir) / "ledger.jsonl"
        record_outcome(
            ledger_file,
            task_id="self-test-1",
            features={"files": 1, "shared_contracts": 0, "risk": "low"},
            outcomes={
                "flat_dag_successor": {"elapsed_seconds": 12.0, "passed": True},
                "fractalpus_4tier": {"elapsed_seconds": 25.0, "passed": True},
            },
        )
        ev = evaluate_ledger(ledger_file)
        assert ev["total_races"] == 1
        assert ev["hit_rate"] == 1.0
        assert ev["avg_regret_seconds"] == 0.0

    print(
        json.dumps(
            {
                "status": "ok",
                "parallel_topology": d_par.topology,
                "sequential_topology": d_seq.topology,
                "hierarchical_topology": d_hier.topology,
                "jev_used": d_jev_small.jev_used,
                "jev_fallback_reason": d_jev_small.fallback_reason,
                "dispatch_topology": pred["topology"],
            },
            indent=2,
        )
    )
    return 0


# ---------------------------------------------------------------------------
# Dispatch-Time Topology Router & Calibration Ledger (consolidated from
# scripts/dispatch_topology_router.py — Addendum V / #368 / #1227)
# ---------------------------------------------------------------------------


def _validate_features(features: dict[str, Any], *, context: str) -> dict[str, Any]:
    """Strictly validate dispatch-time features and reject post-hoc leakage."""
    if not isinstance(features, dict):
        raise LeakageError(f"{context}: features must be a JSON object")

    leaked = sorted(k for k in features if k in FORBIDDEN_LEAKAGE_FIELDS)
    if leaked:
        raise LeakageError(
            f"{context}: zero-leakage violation; forbidden post-hoc fields in features: {leaked}"
        )

    unknown = sorted(k for k in features if k not in ALLOWED_FEATURE_FIELDS)
    if unknown:
        raise LeakageError(
            f"{context}: unexpected feature fields: {unknown}; allowed: {sorted(ALLOWED_FEATURE_FIELDS)}"
        )

    files = int(features.get("files", 1))
    shared_contracts = int(features.get("shared_contracts", 0))
    prior_art_hit = bool(features.get("prior_art_hit", False))
    estimated_steps = int(features.get("estimated_steps", 10))
    risk = str(features.get("risk", "low")).lower()

    if files < 0:
        raise ValueError(f"{context}: files must be >= 0, got {files}")
    if shared_contracts < 0:
        raise ValueError(f"{context}: shared_contracts must be >= 0, got {shared_contracts}")
    if estimated_steps < 0:
        raise ValueError(f"{context}: estimated_steps must be >= 0, got {estimated_steps}")
    if risk not in VALID_RISKS:
        raise ValueError(f"{context}: risk must be one of {sorted(VALID_RISKS)}, got {risk!r}")

    return {
        "files": files,
        "shared_contracts": shared_contracts,
        "prior_art_hit": prior_art_hit,
        "estimated_steps": estimated_steps,
        "risk": risk,
    }


def _sample_size_honesty(sample_count: int) -> str:
    if sample_count < MIN_CALIBRATED_SAMPLES:
        return "low_confidence_few_samples"
    return "calibrated_sufficient_samples"


def load_ledger(ledger_path: Path | str | None) -> list[dict[str, Any]]:
    """Load recorded race outcomes from an explicit JSONL ledger path under a lock."""
    if ledger_path is None:
        return []
    target = Path(ledger_path)
    if not target.exists():
        return []
    records: list[dict[str, Any]] = []
    with _file_lock(target):
        if not target.exists():
            return []
        with target.open("r", encoding="utf-8") as fh:
            for lineno, raw in enumerate(fh, start=1):
                line = raw.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Invalid JSON in ledger {target}:{lineno}: {exc}") from exc
                if not isinstance(rec, dict):
                    raise ValueError(f"Ledger record at {target}:{lineno} must be a JSON object")
                records.append(rec)
    return records


def _extract_outcome_map(outcomes: Any) -> dict[str, dict[str, Any]]:
    """Normalize outcomes list or dict into {topology: {elapsed_seconds, passed, rank}}."""
    out: dict[str, dict[str, Any]] = {}
    if isinstance(outcomes, dict):
        for topo, val in outcomes.items():
            if topo not in TOPOLOGIES:
                raise ValueError(f"Unknown topology in outcomes: {topo!r}")
            if isinstance(val, (int, float)):
                out[topo] = {"elapsed_seconds": float(val), "passed": True}
            elif isinstance(val, dict):
                if "elapsed_seconds" not in val:
                    raise ValueError(f"Outcome for {topo!r} missing 'elapsed_seconds'")
                out[topo] = {
                    "elapsed_seconds": float(val["elapsed_seconds"]),
                    "passed": bool(val.get("passed", True)),
                }
            else:
                raise ValueError(f"Invalid outcome value for {topo!r}: {val!r}")
    elif isinstance(outcomes, list):
        for item in outcomes:
            if not isinstance(item, dict) or "topology" not in item or "elapsed_seconds" not in item:
                raise ValueError(f"Invalid outcome entry: {item!r}")
            topo = str(item["topology"])
            if topo not in TOPOLOGIES:
                raise ValueError(f"Unknown topology in outcomes: {topo!r}")
            out[topo] = {
                "elapsed_seconds": float(item["elapsed_seconds"]),
                "passed": bool(item.get("passed", True)),
            }
    else:
        raise ValueError("outcomes must be a dict or list of outcome objects")

    if not out:
        raise ValueError("outcomes must not be empty")
    return out


def _oracle_winner(outcome_map: dict[str, dict[str, Any]]) -> tuple[str, float]:
    """Return (winner_topology, elapsed_seconds) preferring passing entries."""
    passing = [(t, v["elapsed_seconds"]) for t, v in outcome_map.items() if v.get("passed", True)]
    pool = passing if passing else [(t, v["elapsed_seconds"]) for t, v in outcome_map.items()]
    return min(pool, key=lambda pair: (pair[1], pair[0]))


def _compute_win_rates(records: list[dict[str, Any]]) -> dict[str, float]:
    wins = {t: 0 for t in TOPOLOGIES}
    total = 0
    for rec in records:
        outcomes = rec.get("outcomes")
        if not outcomes:
            continue
        omap = _extract_outcome_map(outcomes)
        winner, _ = _oracle_winner(omap)
        wins[winner] += 1
        total += 1
    if total == 0:
        return {t: 0.0 for t in TOPOLOGIES}
    return {t: wins[t] / total for t in TOPOLOGIES}


def right_size_topology(
    proposed_topology: str,
    *,
    width: int = 1,
    shared_contracts: int = 0,
    risk: str = "low",
    coupling_score: float = 0.0,
    cross_subsystem: bool = False,
    has_cross_module_edges: bool = False,
    disjoint: bool = True,
    is_sniper_eligible: bool | None = None,
) -> dict[str, Any]:
    """Right-size hollow width-1 disjoint wrappers strictly by coupling and risk.

    Never uses arbitrary file-count thresholds: a large disjoint low-risk codemod
    can still collapse a hollow 1:1 ``L2 -> L3`` wrapper, while a small tightly-
    coupled or high-risk slice strictly preserves 4-tier topology.
    """
    norm_risk = str(risk or "low").strip().lower()
    if norm_risk not in VALID_RISKS:
        raise ValueError(f"right_size_topology: risk must be one of {sorted(VALID_RISKS)}, got {risk!r}")
    norm_width = max(0, int(width))
    norm_shared = max(0, int(shared_contracts))
    norm_coupling = min(1.0, max(0.0, float(coupling_score)))

    signals = {
        "shared_contracts": norm_shared,
        "risk": norm_risk,
        "coupling_score": round(norm_coupling, 6),
        "cross_subsystem": bool(cross_subsystem),
        "has_cross_module_edges": bool(has_cross_module_edges),
        "disjoint": bool(disjoint),
    }

    if norm_width > 1:
        reason = "multi_slice_fanout_preserve"
        right_sized = proposed_topology
        eliminated = False
    elif norm_risk == "high":
        reason = "high_risk_preserve_topology"
        right_sized = proposed_topology
        eliminated = False
    elif norm_shared > 0:
        reason = "shared_contracts_preserve_topology"
        right_sized = proposed_topology
        eliminated = False
    elif cross_subsystem:
        reason = "cross_subsystem_preserve_topology"
        right_sized = proposed_topology
        eliminated = False
    elif has_cross_module_edges:
        reason = "cross_module_edges_preserve_topology"
        right_sized = proposed_topology
        eliminated = False
    elif not disjoint:
        reason = "non_disjoint_preserve_topology"
        right_sized = proposed_topology
        eliminated = False
    elif norm_coupling >= 0.5:
        reason = "high_coupling_preserve_topology"
        right_sized = proposed_topology
        eliminated = False
    elif proposed_topology not in _WRAPPER_TOPOLOGIES:
        reason = "already_lean_topology"
        right_sized = proposed_topology
        eliminated = False
    elif is_sniper_eligible is True or (
        is_sniper_eligible is None and norm_risk == "low" and norm_coupling <= 0.1
    ):
        reason = "width1_disjoint_low_risk_sniper"
        right_sized = "1hop_sniper"
        eliminated = True
    else:
        reason = "width1_disjoint_collapse_l2_wrapper"
        right_sized = "l1_to_l3"
        eliminated = True

    return {
        "original_topology": proposed_topology,
        "right_sized_topology": right_sized,
        "hollow_wrapper_eliminated": eliminated,
        "reason": reason,
        "width": norm_width,
        "signals": signals,
    }


def predict_topology(
    features: dict[str, Any],
    *,
    ledger_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Predict the best topology using ONLY dispatch-time features."""
    t0 = time.perf_counter()
    clean = _validate_features(features, context="predict")
    records = ledger_records if ledger_records is not None else []
    sample_count = len(records)
    honesty = _sample_size_honesty(sample_count)

    files = clean["files"]
    shared = clean["shared_contracts"]
    prior_art = clean["prior_art_hit"]
    steps = clean["estimated_steps"]
    risk = clean["risk"]

    # Deterministic, transparent rule hierarchy.
    if files <= 2 and shared == 0 and risk == "low":
        chosen = "flat_dag_successor"
        base_confidence = 0.78
        rule_id = "rule_low_coupling_flat"
        rationale = (
            f"{rule_id}: files={files} (<=2), shared_contracts={shared} (==0), risk={risk} "
            "favors minimal coordination overhead via flat_dag_successor."
        )
    elif shared >= 3 or (files >= 6 and shared >= 2):
        if risk == "high" or steps >= 40:
            chosen = "fractalpus_4tier"
            base_confidence = 0.74
            rule_id = "rule_high_coupling_high_risk_4tier"
            rationale = (
                f"{rule_id}: files={files}, shared_contracts={shared}, risk={risk}, "
                f"estimated_steps={steps} favors structured tier verification via fractalpus_4tier."
            )
        else:
            chosen = "heterarchy"
            base_confidence = 0.72
            rule_id = "rule_high_coupling_peer_heterarchy"
            rationale = (
                f"{rule_id}: files={files}, shared_contracts={shared}, risk={risk} "
                "favors peer coordination across coupled contracts via heterarchy."
            )
    elif shared >= 2 and risk != "high":
        chosen = "heterarchy"
        base_confidence = 0.65
        rule_id = "rule_multi_contract_heterarchy"
        rationale = (
            f"{rule_id}: shared_contracts={shared} (>=2) with risk={risk} "
            "favors heterarchy for cross-contract alignment."
        )
    elif risk == "high" or (files >= 4 and not prior_art) or steps >= 25:
        chosen = "fractalpus_4tier"
        base_confidence = 0.68
        rule_id = "rule_moderate_risk_or_scope_4tier"
        rationale = (
            f"{rule_id}: files={files}, prior_art_hit={prior_art}, risk={risk}, "
            f"estimated_steps={steps} favors fractalpus_4tier."
        )
    elif shared >= 1 and files >= 2 and risk == "medium":
        chosen = "fractalpus_4tier"
        base_confidence = 0.64
        rule_id = "rule_coupled_medium_risk_4tier"
        rationale = (
            f"{rule_id}: files={files} (>=2), shared_contracts={shared} (>=1), risk={risk} "
            "favors structured tier verification via fractalpus_4tier over flat_dag_successor."
        )
    else:
        chosen = "flat_dag_successor"
        base_confidence = 0.66 if prior_art else 0.60
        rule_id = "rule_default_low_overhead_flat"
        rationale = (
            f"{rule_id}: files={files}, shared_contracts={shared}, prior_art_hit={prior_art}, "
            f"estimated_steps={steps} favors flat_dag_successor."
        )

    # Calibrate confidence only when ledger has sufficient real outcomes.
    confidence = base_confidence
    if sample_count >= MIN_CALIBRATED_SAMPLES:
        win_rates = _compute_win_rates(records)
        emp = win_rates.get(chosen, 0.0)
        confidence = round(min(0.99, max(0.30, 0.6 * base_confidence + 0.4 * emp)), 4)
        rationale += (
            f" Calibrated against {sample_count} ledger races "
            f"(empirical win rate for {chosen}: {emp:.2%})."
        )
    else:
        confidence = round(min(0.65, base_confidence), 4)
        rationale += f" Ledger has {sample_count} (<{MIN_CALIBRATED_SAMPLES}) real races: {honesty}."

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "topology": chosen,
        "confidence": confidence,
        "rule_id": rule_id,
        "rationale": rationale,
        "prediction_overhead_ms": round(elapsed_ms, 4),
        "sample_size_honesty": honesty,
        "ledger_sample_count": sample_count,
        "features": clean,
    }


def record_outcome(
    ledger_path: Path | str,
    *,
    task_id: str,
    features: dict[str, Any],
    outcomes: Any,
    notes: str = "",
) -> dict[str, Any]:
    """Validate and atomically append a blind-eval race outcome record to the JSONL ledger."""
    clean_features = _validate_features(features, context="record.features")
    outcome_map = _extract_outcome_map(outcomes)
    winner, winner_elapsed = _oracle_winner(outcome_map)

    ranked = sorted(
        outcome_map.items(),
        key=lambda kv: (0 if kv[1].get("passed", True) else 1, kv[1]["elapsed_seconds"], kv[0]),
    )
    outcomes_with_rank: dict[str, dict[str, Any]] = {}
    for rank_idx, (topo, info) in enumerate(ranked, start=1):
        outcomes_with_rank[topo] = {
            "elapsed_seconds": round(info["elapsed_seconds"], 4),
            "passed": bool(info.get("passed", True)),
            "rank": rank_idx,
        }

    entry: dict[str, Any] = {
        "task_id": task_id,
        "features": clean_features,
        "outcomes": outcomes_with_rank,
        "winner": winner,
        "oracle_elapsed_seconds": round(winner_elapsed, 4),
    }
    if notes:
        entry["notes"] = notes

    _locked_append_jsonl(Path(ledger_path), entry)
    return entry


def evaluate_ledger(ledger_path: Path | str) -> dict[str, Any]:
    """Evaluate router predictions against all recorded races in the JSONL ledger."""
    records = load_ledger(Path(ledger_path))
    total = len(records)
    per_topology_wins = {t: 0 for t in TOPOLOGIES}
    hits = 0
    total_regret = 0.0
    evaluated: list[dict[str, Any]] = []

    for rec in records:
        task_id = str(rec.get("task_id", "unknown"))
        features = rec.get("features", {})
        outcome_map = _extract_outcome_map(rec["outcomes"])
        oracle_topo, oracle_elapsed = _oracle_winner(outcome_map)
        per_topology_wins[oracle_topo] += 1

        # Strictly use ONLY dispatch-time features (zero leakage).
        pred = predict_topology(features, ledger_records=[])
        pred_topo = pred["topology"]
        hit = pred_topo == oracle_topo
        if hit:
            hits += 1

        if pred_topo in outcome_map:
            pred_elapsed = outcome_map[pred_topo]["elapsed_seconds"]
            regret = max(0.0, pred_elapsed - oracle_elapsed)
        else:
            pred_elapsed = None
            regret = 0.0
        total_regret += regret

        evaluated.append(
            {
                "task_id": task_id,
                "predicted": pred_topo,
                "oracle_winner": oracle_topo,
                "hit": hit,
                "oracle_elapsed_seconds": round(oracle_elapsed, 4),
                "predicted_elapsed_seconds": (
                    round(pred_elapsed, 4) if pred_elapsed is not None else None
                ),
                "regret_seconds": round(regret, 4),
            }
        )

    return {
        "total_races": total,
        "hit_rate": round(hits / total, 4) if total > 0 else 0.0,
        "avg_regret_seconds": round(total_regret / total, 4) if total > 0 else 0.0,
        "per_topology_wins": per_topology_wins,
        "sample_size_honesty": _sample_size_honesty(total),
        "records_evaluated": evaluated,
    }


def _load_json_arg(raw: str) -> Any:
    if raw == "-":
        return json.loads(sys.stdin.read())
    if raw.startswith("@"):
        return json.loads(Path(raw[1:]).read_text(encoding="utf-8"))
    return json.loads(raw)


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser for dispatch-time subcommands (`predict`, `record`, `evaluate`)."""
    parser = argparse.ArgumentParser(
        prog="topology_router",
        description="Dispatch-Time Topology Router & Calibration Ledger (pure stdlib).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_pred = sub.add_parser("predict", help="Predict topology from dispatch-time features only.")
    p_pred.add_argument("--files", type=int, default=1, help="Number of files in scope.")
    p_pred.add_argument(
        "--shared-contracts", type=int, default=0, help="Number of shared contracts/interfaces."
    )
    p_pred.add_argument(
        "--prior-art-hit", action="store_true", help="Whether prior art was found."
    )
    p_pred.add_argument(
        "--estimated-steps", type=int, default=10, help="Estimated implementation steps."
    )
    p_pred.add_argument(
        "--risk", choices=sorted(VALID_RISKS), default="low", help="Risk level."
    )
    p_pred.add_argument(
        "--features-json",
        type=str,
        default=None,
        help="Optional JSON object (or @path / -) of dispatch-time features.",
    )
    p_pred.add_argument(
        "--ledger", type=Path, default=None, help="Optional JSONL ledger of real race outcomes."
    )
    p_pred.add_argument("--json", action="store_true", help="Pretty-print JSON output.")

    p_rec = sub.add_parser("record", help="Append a race outcome record to a JSONL ledger.")
    p_rec.add_argument("--ledger", type=Path, required=True, help="Path to JSONL ledger.")
    p_rec.add_argument("--task-id", type=str, required=True, help="Race task/issue identifier.")
    p_rec.add_argument(
        "--features-json",
        type=str,
        required=True,
        help="JSON object (or @path / -) of dispatch-time features.",
    )
    p_rec.add_argument(
        "--outcomes-json",
        type=str,
        required=True,
        help="JSON dict or list (or @path / -) of topology elapsed_seconds outcomes.",
    )
    p_rec.add_argument("--notes", type=str, default="", help="Optional notes.")
    p_rec.add_argument("--json", action="store_true", help="Pretty-print JSON output.")

    p_eval = sub.add_parser("evaluate", help="Evaluate router against a JSONL ledger.")
    p_eval.add_argument("--ledger", type=Path, required=True, help="Path to JSONL ledger.")
    p_eval.add_argument("--json", action="store_true", help="Pretty-print JSON output.")

    return parser


def _main_dispatch_subcommand(raw_argv: list[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(raw_argv)

    try:
        if args.command == "predict":
            if args.features_json is not None:
                raw_features = _load_json_arg(args.features_json)
            else:
                raw_features = {
                    "files": args.files,
                    "shared_contracts": args.shared_contracts,
                    "prior_art_hit": args.prior_art_hit,
                    "estimated_steps": args.estimated_steps,
                    "risk": args.risk,
                }
            records = load_ledger(args.ledger)
            result = predict_topology(raw_features, ledger_records=records)
            _emit(result, as_json=args.json)
            return 0

        if args.command == "record":
            features = _load_json_arg(args.features_json)
            outcomes = _load_json_arg(args.outcomes_json)
            entry = record_outcome(
                args.ledger,
                task_id=args.task_id,
                features=features,
                outcomes=outcomes,
                notes=args.notes,
            )
            _emit(entry, as_json=args.json)
            return 0

        if args.command == "evaluate":
            report = evaluate_ledger(args.ledger)
            _emit(report, as_json=args.json)
            return 0

    except (LeakageError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2

    return 1


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:]) if argv is None else list(argv)
    if raw_argv and raw_argv[0] in {"predict", "record", "evaluate"}:
        return _main_dispatch_subcommand(raw_argv)

    parser = argparse.ArgumentParser(
        description="Fractalpus Adaptive Topology Router",
        epilog="Dispatch-time ledger subcommands: predict | record | evaluate (run `<cmd> --help`).",
    )
    parser.add_argument("--self-test", action="store_true", help="Run built-in self-tests")
    parser.add_argument(
        "--task-json",
        type=str,
        default=None,
        help="JSON string of task_spec, or '-' to read JSON from stdin",
    )
    parser.add_argument(
        "--task-file",
        type=str,
        default=None,
        help="Path to a JSON file containing task_spec",
    )
    parser.add_argument("--use-jev", action="store_true", help="Attempt Jev System-1 feature extraction")
    parser.add_argument("--economy", action="store_true", help="Enable RoutingEconomy arm selection")
    parser.add_argument("--budget", type=float, default=None, help="Total budget for RoutingEconomy (implies --economy)")
    parser.add_argument("--state-path", type=str, default=None, help="Path to bandit JSON state")
    args = parser.parse_args(raw_argv)

    if args.self_test:
        return _run_self_test()

    if args.task_file is not None and args.task_json is not None:
        print("Error: specify either --task-file or --task-json, not both.", file=sys.stderr)
        return 1

    if args.task_file is None and args.task_json is None:
        parser.print_help()
        return 1

    try:
        if args.task_file is not None:
            raw_json = Path(args.task_file).read_text(encoding="utf-8-sig")
        elif args.task_json == "-":
            raw_json = sys.stdin.read()
        else:
            raw_json = args.task_json
        task = json.loads(raw_json)
    except OSError as exc:
        print(f"Error reading task input: {exc}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(f"Error parsing task JSON: {exc}", file=sys.stderr)
        return 1

    use_economy = bool(args.economy or (args.budget is not None))
    economy: Any = None
    if use_economy:
        if RoutingEconomy is None:
            print("Error: fractalpus.routing_economy is not available.", file=sys.stderr)
            return 1
        economy = RoutingEconomy(total_budget=args.budget) if args.budget is not None else RoutingEconomy()

    decision = route_topology(
        task,
        bandit_state=args.state_path,
        use_jev=args.use_jev,
        use_economy=use_economy,
        economy=economy,
    )
    print(json.dumps(decision.to_dict(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
