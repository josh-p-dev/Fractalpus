"""Adaptive Topology Router: AdaptOrch + AgentConductor + Symphony-Coord LinUCB + Jev System-1.

Pure Python stdlib implementation (compatible with `python -I`).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, is_dataclass
from pathlib import Path
from typing import Any

try:
    from fractalpus.routing_economy import RoutingEconomy
except ImportError:  # pragma: no cover
    RoutingEconomy = None  # type: ignore[assignment,misc]

ARMS: tuple[str, ...] = (
    "single_agent",
    "flat_peer_guild",
    "2tier_lean",
    "heterogeneous_4tier",
)

DAG_SHAPES: tuple[str, ...] = ("parallel", "sequential", "hierarchical", "hybrid")

DEFAULT_STATE_REL_PATH = Path(".ops") / "topology_bandit_state.json"

FEATURE_DIM = 5  # 4 normalized features + 1 bias term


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

    def to_dict(self) -> dict[str, Any]:
        """Serialize decision to a JSON-compatible dictionary."""
        return asdict(self)


def _solve_linear_system(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """Solve A * x = b using Gauss-Jordan elimination with partial pivoting."""
    n = len(rhs)
    aug = [list(matrix[i]) + [rhs[i]] for i in range(n)]

    for col in range(n):
        pivot_row = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot_row][col]) < 1e-12:
            aug[pivot_row][col] = 1e-12
        if pivot_row != col:
            aug[col], aug[pivot_row] = aug[pivot_row], aug[col]

        pivot = aug[col][col]
        for j in range(col, n + 1):
            aug[col][j] /= pivot

        for r in range(n):
            if r != col and aug[r][col] != 0.0:
                factor = aug[r][col]
                for j in range(col, n + 1):
                    aug[r][j] -= factor * aug[col][j]

    return [aug[i][n] for i in range(n)]


def _invert_matrix(matrix: list[list[float]]) -> list[list[float]]:
    """Invert a square matrix using Gauss-Jordan elimination."""
    n = len(matrix)
    aug = [
        list(matrix[i]) + [1.0 if i == j else 0.0 for j in range(n)]
        for i in range(n)
    ]

    for col in range(n):
        pivot_row = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot_row][col]) < 1e-12:
            aug[pivot_row][col] = 1e-12
        if pivot_row != col:
            aug[col], aug[pivot_row] = aug[pivot_row], aug[col]

        pivot = aug[col][col]
        for j in range(2 * n):
            aug[col][j] /= pivot

        for r in range(n):
            if r != col and aug[r][col] != 0.0:
                factor = aug[r][col]
                for j in range(2 * n):
                    aug[r][j] -= factor * aug[col][j]

    return [row[n:] for row in aug]


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _mat_vec(mat: list[list[float]], vec: list[float]) -> list[float]:
    return [_dot(row, vec) for row in mat]


def _identity(n: int, scale: float = 1.0) -> list[list[float]]:
    return [[scale if i == j else 0.0 for j in range(n)] for i in range(n)]


class LinUCBBandit:
    """Online LinUCB contextual multi-armed bandit (pure Python stdlib)."""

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
        self.A: dict[str, list[list[float]]] = {
            arm: _identity(FEATURE_DIM, self.l2_reg) for arm in self.arms
        }
        self.b: dict[str, list[float]] = {
            arm: [0.0] * FEATURE_DIM for arm in self.arms
        }
        self.pulls: dict[str, int] = {arm: 0 for arm in self.arms}

    def score(self, x: list[float]) -> dict[str, float]:
        """Compute LinUCB score for each arm given feature vector x."""
        scores: dict[str, float] = {}
        for arm in self.arms:
            a_inv = _invert_matrix(self.A[arm])
            theta = _solve_linear_system(self.A[arm], self.b[arm])
            mean = _dot(theta, x)
            ax = _mat_vec(a_inv, x)
            var = max(0.0, _dot(x, ax))
            scores[arm] = mean + self.alpha * math.sqrt(var)
        return scores

    def update(self, arm_id: str, x: list[float], reward: float) -> None:
        """Update ridge regression parameters for the chosen arm."""
        if arm_id not in self.A:
            raise ValueError(f"Unknown arm_id: {arm_id!r}")
        r = float(reward)
        a_mat = self.A[arm_id]
        b_vec = self.b[arm_id]
        for i in range(FEATURE_DIM):
            b_vec[i] += r * x[i]
            for j in range(FEATURE_DIM):
                a_mat[i][j] += x[i] * x[j]
        self.pulls[arm_id] = self.pulls.get(arm_id, 0) + 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize bandit state to a JSON-compatible dictionary."""
        return {
            "alpha": self.alpha,
            "l2_reg": self.l2_reg,
            "arms": list(self.arms),
            "A": self.A,
            "b": self.b,
            "pulls": self.pulls,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LinUCBBandit:
        """Restore bandit state from a dictionary."""
        arms = tuple(data.get("arms", ARMS))
        bandit = cls(
            alpha=float(data.get("alpha", 1.0)),
            l2_reg=float(data.get("l2_reg", 1.0)),
            arms=arms,
        )
        if "A" in data:
            bandit.A = {
                arm: [[float(v) for v in row] for row in data["A"][arm]]
                for arm in arms
                if arm in data["A"]
            }
        if "b" in data:
            bandit.b = {
                arm: [float(v) for v in data["b"][arm]]
                for arm in arms
                if arm in data["b"]
            }
        if "pulls" in data:
            bandit.pulls = {
                arm: int(data["pulls"].get(arm, 0)) for arm in arms
            }
        return bandit

    def save(self, path: str | Path) -> Path:
        """Persist bandit state to JSON file atomically."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2)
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
        return target

    @classmethod
    def load(cls, path: str | Path) -> LinUCBBandit:
        """Load bandit state from JSON file, or return fresh bandit if missing."""
        target = Path(path)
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
    """Attempt System-1 Router feature extraction via local jev_features or jev_adapter."""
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
    _, dag_metrics = classify_dag_shape(task)
    _, vec = _extract_features(task, dag_metrics)
    bandit.update(chosen_arm, vec, reward)
    if state_path is not None:
        bandit.save(state_path)
    return bandit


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

    # 5. Jev local System-1 feature extraction (works offline without JEV_API_KEY)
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

    print(
        json.dumps(
            {
                "status": "ok",
                "parallel_topology": d_par.topology,
                "sequential_topology": d_seq.topology,
                "hierarchical_topology": d_hier.topology,
                "jev_used": d_jev_small.jev_used,
                "jev_fallback_reason": d_jev_small.fallback_reason,
            },
            indent=2,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fractalpus Adaptive Topology Router")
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
    args = parser.parse_args(argv)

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
