"""Pure-stdlib System-1 topology feature extractor for Fractalpus.

Extracts normalized contextual features in [0.0, 1.0] from a task specification
dictionary without requiring network access or external dependencies.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import zlib
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

ROUTING_CONTEXT_DIM = 7

_HIGH_DEPTH_KEYWORDS = frozenset(
    {
        "architecture",
        "architect",
        "concurrency",
        "concurrent",
        "distributed",
        "security",
        "crypto",
        "protocol",
        "invariant",
        "migration",
        "migrate",
        "refactor",
        "algorithm",
        "debug",
        "root cause",
        "consensus",
        "scheduler",
        "compiler",
        "verification",
        "formal",
        "state machine",
    }
)

_LOW_DEPTH_KEYWORDS = frozenset(
    {
        "typo",
        "rename",
        "format",
        "lint",
        "docs",
        "docstring",
        "comment",
        "bump",
        "readme",
        "changelog",
    }
)

_COUPLING_KEYWORDS = frozenset(
    {
        "shared",
        "coupled",
        "coupling",
        "monolith",
        "schema",
        "global",
        "cross-cutting",
        "breaking",
        "interface",
        "contract",
        "transaction",
        "lock",
    }
)


def _clamp01(value: float) -> float:
    return round(min(1.0, max(0.0, float(value))), 6)


def _collect_text(task: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("title", "name", "description", "prompt", "summary", "goal", "task"):
        val = task.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip().lower())
    return " ".join(parts)


def _parse_graph(task: dict[str, Any]) -> tuple[list[str], list[tuple[str, str]]]:
    raw_edges = task.get("edges") or task.get("dependencies") or []
    edges: list[tuple[str, str]] = []
    node_set: set[str] = set()

    raw_nodes = task.get("nodes") or task.get("vertices") or []
    if isinstance(raw_nodes, (list, tuple, set)):
        for n in raw_nodes:
            node_set.add(str(n))

    if isinstance(raw_edges, (list, tuple)):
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

    return sorted(node_set), edges


def _longest_path_depth(nodes: list[str], edges: list[tuple[str, str]]) -> int:
    if not nodes or not edges:
        return 0
    adj: dict[str, list[str]] = defaultdict(list)
    in_deg: dict[str, int] = {n: 0 for n in nodes}
    for u, v in edges:
        if u != v:
            adj[u].append(v)
            in_deg[v] = in_deg.get(v, 0) + 1

    queue: deque[str] = deque(n for n in nodes if in_deg[n] == 0)
    level: dict[str, int] = {n: 0 for n in nodes}
    while queue:
        u = queue.popleft()
        for v in adj[u]:
            if level[u] + 1 > level[v]:
                level[v] = level[u] + 1
            in_deg[v] -= 1
            if in_deg[v] == 0:
                queue.append(v)
    return max(level.values(), default=0)


def _matches_keyword(kw: str, text: str, tokens: set[str]) -> bool:
    """Match a keyword as a whole word/phrase, never as a bare substring."""
    if " " in kw:
        return re.search(rf"\b{re.escape(kw)}\b", text) is not None
    return kw in tokens


def extract_topology_features(task: dict[str, Any]) -> dict[str, float]:
    """Extract normalized topology features in [0.0, 1.0] from a task spec.

    Returns a dict with keys:
      - file_count
      - coupling_score
      - cognitive_depth
      - dependency_fanout
    """
    if not isinstance(task, dict):
        raise TypeError(f"task must be a dict, got {type(task).__name__}")

    nodes, edges = _parse_graph(task)
    v_count = len(nodes)
    e_count = len(edges)
    text = _collect_text(task)
    tokens = set(re.findall(r"[a-z0-9_-]+", text))

    # 1. file_count
    raw_fc = task.get("file_count")
    if isinstance(raw_fc, (int, float)) and not isinstance(raw_fc, bool):
        file_count_val = float(raw_fc)
    elif isinstance(task.get("files"), (list, tuple, set)):
        file_count_val = float(len(task["files"]))
    elif isinstance(task.get("owned_globs"), (list, tuple, set)) and task["owned_globs"]:
        file_count_val = float(len(task["owned_globs"]))
    elif v_count > 0:
        file_count_val = float(v_count)
    else:
        file_count_val = 1.0
    fc_norm = _clamp01(math.log1p(max(0.0, file_count_val)) / math.log1p(1000.0))

    # 2. coupling_score
    raw_cs = task.get("coupling_score")
    if isinstance(raw_cs, (int, float)) and not isinstance(raw_cs, bool):
        cs_norm = _clamp01(float(raw_cs))
    else:
        if v_count > 1:
            max_edges = max(1.0, v_count * (v_count - 1.0) / 2.0)
            density = min(1.0, e_count / max_edges)
        else:
            density = 0.0
        coupling_hits = sum(1 for kw in _COUPLING_KEYWORDS if _matches_keyword(kw, text, tokens))
        keyword_coupling = min(0.6, coupling_hits * 0.15)
        cs_norm = _clamp01(max(density, keyword_coupling + 0.5 * density))

    # 3. cognitive_depth (strictly decoupled from file_count)
    raw_cd = task.get("cognitive_depth")
    if isinstance(raw_cd, (int, float)) and not isinstance(raw_cd, bool):
        cd_norm = _clamp01(float(raw_cd))
    else:
        base_depth = 0.35
        if v_count > 1 and e_count > 0:
            longest = _longest_path_depth(nodes, edges)
            depth_ratio = min(1.0, longest / max(1.0, float(v_count - 1)))
            base_depth = 0.3 + 0.35 * depth_ratio
        high_hits = sum(1 for kw in _HIGH_DEPTH_KEYWORDS if _matches_keyword(kw, text, tokens))
        low_hits = sum(1 for kw in _LOW_DEPTH_KEYWORDS if _matches_keyword(kw, text, tokens))
        text_adj = min(0.5, high_hits * 0.12) - min(0.25, low_hits * 0.12)
        cd_norm = _clamp01(base_depth + text_adj)

    # 4. dependency_fanout
    raw_df = task.get("dependency_fanout")
    if isinstance(raw_df, (int, float)) and not isinstance(raw_df, bool):
        df_norm = _clamp01(float(raw_df) / 5.0)
    else:
        if v_count > 0 and e_count > 0:
            out_deg: dict[str, int] = defaultdict(int)
            for u, v in edges:
                if u != v:
                    out_deg[u] += 1
            avg_out = e_count / max(1.0, float(v_count))
            max_out = float(max(out_deg.values(), default=0))
            fanout = 0.5 * avg_out + 0.5 * max_out
        else:
            fanout = 0.0
        df_norm = _clamp01(fanout / 5.0)

    return {
        "file_count": fc_norm,
        "coupling_score": cs_norm,
        "cognitive_depth": cd_norm,
        "dependency_fanout": df_norm,
    }


def _has_cycle(nodes: list[str], edges: list[tuple[str, str]]) -> bool:
    """Detect directed cycles using Kahn's algorithm residual check.

    Self-loops (u == v) count as a cycle.
    """
    if not edges:
        return False
    all_nodes: set[str] = set(nodes)
    adj: dict[str, list[str]] = defaultdict(list)
    in_deg: dict[str, int] = {n: 0 for n in all_nodes}
    for u, v in edges:
        if u == v:
            return True
        if u not in all_nodes:
            all_nodes.add(u)
            in_deg[u] = 0
        if v not in all_nodes:
            all_nodes.add(v)
            in_deg[v] = 0
        adj[u].append(v)
        in_deg[v] += 1

    queue: deque[str] = deque(n for n in all_nodes if in_deg[n] == 0)
    visited = 0
    while queue:
        u = queue.popleft()
        visited += 1
        for v in adj[u]:
            in_deg[v] -= 1
            if in_deg[v] == 0:
                queue.append(v)
    return visited < len(all_nodes)


def _risk_tier_from_score(risk_score: float) -> str:
    if risk_score >= 0.80:
        return "R3"
    if risk_score >= 0.55:
        return "R2"
    if risk_score >= 0.25:
        return "R1"
    return "R0"


@dataclass(frozen=True)
class RoutingFeatureVectorV1:
    """Versioned System-1 routing feature vector (schema v1.0)."""

    complexity_score: float
    risk_score: float
    risk_tier: str
    fan_in_norm: float
    fan_out_norm: float
    has_cycle: bool
    modality: str
    hist_first_pass_ci: float
    cost_per_merged_pr_usd: float
    failure_streak: int
    budget_headroom_ratio: float
    schema_version: str = "1.0"

    def to_dict(self) -> dict[str, Any]:
        """Serialize feature vector to a JSON-compatible dictionary."""
        return asdict(self)

    def to_context_vector(self) -> list[float]:
        """Return 7-dim normalized context vector for LinUCB."""
        return [
            self.risk_score,
            self.complexity_score,
            self.fan_in_norm,
            self.fan_out_norm,
            _clamp01(self.failure_streak / 5.0),
            self.budget_headroom_ratio,
            1.0,
        ]

    def to_topology_vec(self) -> list[float]:
        """Return 5-dim normalized feature vector + bias shared with topology LinUCB."""
        return [
            self.complexity_score,
            self.risk_score,
            self.fan_in_norm,
            self.fan_out_norm,
            1.0,
        ]

    def feature_hash(self) -> str:
        """Return deterministic SHA-256 hex digest of this canonical feature vector."""
        canonical = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_action_propensity(
    scores: Mapping[str, float] | Sequence[float],
    chosen: Any,
    *,
    temperature: float = 1.0,
    min_propensity: float = 1e-6,
) -> float:
    """Compute bounded action selection propensity ``pi(a|x)`` in ``(0.0, 1.0]``.

    Uses numerically stable softmax over finite candidate scores so downstream
    inverse-propensity weighting (IPW) stays unbiased and strictly positive.
    """
    floor = max(1e-12, min(1.0, float(min_propensity)))
    temp = float(temperature)
    if not math.isfinite(temp) or temp <= 0.0:
        temp = 1.0

    if isinstance(scores, Mapping):
        if not scores:
            return 1.0
        finite_items: list[tuple[Any, float]] = [
            (k, float(v))
            for k, v in scores.items()
            if not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v))
        ]
        if not finite_items:
            return max(floor, min(1.0, 1.0 / len(scores)))
        keys = [k for k, _ in finite_items]
        vals = [v for _, v in finite_items]
        if len(vals) == 1:
            return 1.0
        if chosen not in keys:
            return max(floor, min(1.0, 1.0 / len(vals)))
        idx = keys.index(chosen)
    else:
        raw_vals = list(scores)
        if not raw_vals:
            return 1.0
        vals = [
            float(v)
            if not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v))
            else 0.0
            for v in raw_vals
        ]
        if len(vals) == 1:
            return 1.0
        try:
            idx = int(chosen)
        except (TypeError, ValueError):
            return max(floor, min(1.0, 1.0 / len(vals)))
        if idx < 0 or idx >= len(vals):
            return max(floor, min(1.0, 1.0 / len(vals)))

    max_v = max(vals)
    exps = [math.exp(max(-60.0, min(60.0, (v - max_v) / temp))) for v in vals]
    total = sum(exps)
    if total <= 0.0 or not math.isfinite(total):
        return max(floor, min(1.0, 1.0 / len(vals)))
    prob = exps[idx] / total
    if not math.isfinite(prob):
        return max(floor, min(1.0, 1.0 / len(vals)))
    return max(floor, min(1.0, round(prob, 6)))


def _resolve_risk_score(task: dict[str, Any], topo: dict[str, float]) -> float:
    for key in ("risk", "risk_score"):
        raw = task.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return _clamp01(float(raw))
    risk_str = str(task.get("risk_level") or task.get("severity") or "").strip().lower()
    if risk_str == "critical":
        return 0.95
    if risk_str == "high":
        return 0.8
    if risk_str == "medium":
        return 0.5
    if risk_str == "low":
        return 0.2
    return _clamp01(0.5 * topo["coupling_score"] + 0.5 * topo["cognitive_depth"])


def extract_routing_feature_vector(task: dict[str, Any]) -> RoutingFeatureVectorV1:
    """Extract a versioned RoutingFeatureVectorV1 from a task specification dict."""
    if not isinstance(task, dict):
        raise TypeError(f"task must be a dict, got {type(task).__name__}")

    topo = extract_topology_features(task)
    nodes, edges = _parse_graph(task)

    # has_cycle (computed before complexity_score so structural cycles inform complexity)
    raw_cycle = task.get("has_cycle")
    if isinstance(raw_cycle, bool):
        has_cycle = raw_cycle
    else:
        has_cycle = _has_cycle(nodes, edges)

    # complexity_score (strictly decoupled from file_count; driven by structural depth, coupling, fanout & cycles)
    raw_cx = task.get("complexity_score")
    if raw_cx is None:
        raw_cx = task.get("complexity")
    if isinstance(raw_cx, (int, float)) and not isinstance(raw_cx, bool):
        complexity_score = _clamp01(float(raw_cx))
    elif isinstance(raw_cx, str) and raw_cx.strip().lower() in {
        "low": 0.25,
        "medium": 0.5,
        "high": 0.8,
        "critical": 0.95,
    }:
        complexity_score = {
            "low": 0.25,
            "medium": 0.5,
            "high": 0.8,
            "critical": 0.95,
        }[raw_cx.strip().lower()]
    else:
        cycle_bonus = 0.2 if has_cycle else 0.0
        complexity_score = _clamp01(
            0.5 * topo["cognitive_depth"]
            + 0.35 * topo["coupling_score"]
            + 0.15 * topo["dependency_fanout"]
            + cycle_bonus
        )

    # risk_score & risk_tier
    risk_score = _resolve_risk_score(task, topo)
    risk_tier = _risk_tier_from_score(risk_score)

    # fan_in_norm / fan_out_norm
    in_deg: dict[str, int] = defaultdict(int)
    out_deg: dict[str, int] = defaultdict(int)
    for u, v in edges:
        if u != v:
            out_deg[u] += 1
            in_deg[v] += 1

    raw_fi = task.get("fan_in_norm")
    if isinstance(raw_fi, (int, float)) and not isinstance(raw_fi, bool):
        fan_in_norm = _clamp01(float(raw_fi))
    else:
        max_in = float(max(in_deg.values(), default=0))
        fan_in_norm = _clamp01(max_in / 5.0)

    raw_fo = task.get("fan_out_norm")
    if isinstance(raw_fo, (int, float)) and not isinstance(raw_fo, bool):
        fan_out_norm = _clamp01(float(raw_fo))
    else:
        max_out = float(max(out_deg.values(), default=0))
        fan_out_norm = _clamp01(max_out / 5.0)

    # modality
    modality_raw = task.get("modality")
    modality = str(modality_raw).strip() if modality_raw else "cli_api"
    if not modality:
        modality = "cli_api"

    # hist_first_pass_ci
    raw_ci = task.get("hist_first_pass_ci")
    if isinstance(raw_ci, (int, float)) and not isinstance(raw_ci, bool):
        hist_first_pass_ci = _clamp01(float(raw_ci))
    else:
        hist_first_pass_ci = 0.8

    # cost_per_merged_pr_usd
    raw_cost = task.get("cost_per_merged_pr_usd")
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
        cost_per_merged_pr_usd = max(0.0, float(raw_cost))
    else:
        cost_per_merged_pr_usd = 0.0

    # failure_streak
    raw_fs = task.get("failure_streak")
    if raw_fs is None:
        raw_fs = task.get("failures", task.get("retries"))
    if isinstance(raw_fs, (int, float)) and not isinstance(raw_fs, bool):
        failure_streak = max(0, int(raw_fs))
    else:
        failure_streak = 0

    # budget_headroom_ratio
    raw_bh = task.get("budget_headroom_ratio")
    if isinstance(raw_bh, (int, float)) and not isinstance(raw_bh, bool):
        budget_headroom_ratio = _clamp01(float(raw_bh))
    else:
        budget_headroom_ratio = 1.0

    return RoutingFeatureVectorV1(
        complexity_score=complexity_score,
        risk_score=risk_score,
        risk_tier=risk_tier,
        fan_in_norm=fan_in_norm,
        fan_out_norm=fan_out_norm,
        has_cycle=has_cycle,
        modality=modality,
        hist_first_pass_ci=hist_first_pass_ci,
        cost_per_merged_pr_usd=cost_per_merged_pr_usd,
        failure_streak=failure_streak,
        budget_headroom_ratio=budget_headroom_ratio,
    )


def extract_routing_context_vector(task: dict[str, Any]) -> list[float]:
    """Return normalized [risk, file_count, diff_entropy, failure_streak, tier, domain_hash, 1.0] in <1ms (pure stdlib)."""
    if not isinstance(task, dict):
        raise TypeError(f"task must be a dict, got {type(task).__name__}")

    topo = extract_topology_features(task)

    # 1. risk
    raw_risk = task.get("risk")
    if isinstance(raw_risk, (int, float)) and not isinstance(raw_risk, bool):
        risk = _clamp01(float(raw_risk))
    else:
        risk_str = str(task.get("risk_level") or task.get("severity") or "").strip().lower()
        if risk_str == "critical":
            risk = 0.95
        elif risk_str == "high":
            risk = 0.8
        elif risk_str == "medium":
            risk = 0.5
        elif risk_str == "low":
            risk = 0.2
        else:
            risk = _clamp01(0.5 * topo["coupling_score"] + 0.5 * topo["cognitive_depth"])

    # 2. file_count
    file_count = topo["file_count"]

    # 3. diff_entropy
    raw_de = task.get("diff_entropy")
    if isinstance(raw_de, (int, float)) and not isinstance(raw_de, bool):
        diff_entropy = _clamp01(float(raw_de))
    else:
        raw_loc = task.get("diff_lines") or task.get("loc")
        if isinstance(raw_loc, (int, float)) and not isinstance(raw_loc, bool):
            diff_entropy = _clamp01(float(raw_loc) / 500.0)
        else:
            diff_entropy = topo["coupling_score"]

    # 4. failure_streak
    raw_fs = task.get("failure_streak")
    if raw_fs is None:
        raw_fs = task.get("failures", task.get("retries"))
    if isinstance(raw_fs, (int, float)) and not isinstance(raw_fs, bool):
        failure_streak = _clamp01(float(raw_fs) / 5.0)
    else:
        failure_streak = 0.0

    # 5. tier
    raw_tier = task.get("tier")
    if isinstance(raw_tier, (int, float)) and not isinstance(raw_tier, bool):
        tier_val = float(raw_tier)
        tier = _clamp01(tier_val / 3.0 if tier_val > 1.0 else tier_val)
    elif isinstance(raw_tier, str) and raw_tier.strip():
        t_str = raw_tier.strip().lower()
        tier_map = {"l0": 0.0, "l1": 0.333333, "l2": 0.666667, "l3": 1.0, "worker": 1.0}
        tier = tier_map.get(t_str, 0.5)
    else:
        tier = 0.5

    # 6. domain_hash
    raw_dh = task.get("domain_hash")
    if isinstance(raw_dh, (int, float)) and not isinstance(raw_dh, bool):
        domain_hash = _clamp01(float(raw_dh))
    else:
        domain = str(task.get("domain") or task.get("workstream") or task.get("category") or "general")
        domain_hash = _clamp01(zlib.crc32(domain.encode("utf-8")) / 4294967295.0)

    return [risk, file_count, diff_entropy, failure_streak, tier, domain_hash, 1.0]
