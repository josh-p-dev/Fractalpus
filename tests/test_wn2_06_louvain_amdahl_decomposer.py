"""Behavioral tests for WN2-06 Louvain & Amdahl Swarm Decomposer.

Covers:
1. Louvain modularity invariants, determinism, aggregation invariance, and dominance
   over naive and random partitions.
2. Strangler split on an 850+ LOC synthetic monolith (>=40% cut-ratio reduction,
   0 import cycles, 100% __all__ preservation, parseable facade) plus real-repo
   monolith smoke checks and direct Tarjan cycle detection tests.
3. Exact Amdahl speedup formula, validation, optimal lane argmax, regime
   sensitivity, and zero invented static caps.
4. Swarm task decomposition: 0.00% symbol/glob overlap and coupling co-location
   on both synthetic graphs and real temporary Python repositories.
5. DecisionContractV1 / DecisionEffectV1 living ledger wiring, dry-run gating,
   and package-level re-exports from fractalpus.architect.
"""

from __future__ import annotations

import ast
import fnmatch
import json
import math
import random
from pathlib import Path
from typing import Any

import pytest

import fractalpus.architect as architect_pkg
from fractalpus.architect.ast_conflict_cones import _match_glob
from fractalpus.architect.louvain_amdahl_decomposer import (
    amdahl_speedup,
    build_cross_file_symbol_graph,
    build_python_symbol_graph,
    compute_cut_ratio,
    compute_modularity,
    decompose_swarm_tasks,
    default_coordination_cost,
    detect_cell_import_cycles,
    find_optimal_lane_count,
    louvain_communities,
    plan_louvain_strangler_split,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
ORGAN_ID = "fractalpus.architect.louvain_amdahl_decomposer"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_planted_partition_graph(
    *,
    num_clusters: int = 4,
    cluster_size: int = 6,
    intra_weight: float = 5.0,
    inter_weight: float = 0.4,
) -> tuple[dict[str, dict[str, float]], dict[str, int]]:
    """Build a symmetric weighted planted-partition graph and ground-truth labels."""
    adj: dict[str, dict[str, float]] = {}
    truth: dict[str, int] = {}

    for c in range(num_clusters):
        for i in range(cluster_size):
            node = f"c{c}_n{i}"
            adj[node] = {}
            truth[node] = c

    # Dense intra-cluster cliques.
    for c in range(num_clusters):
        members = [f"c{c}_n{i}" for i in range(cluster_size)]
        for i, u in enumerate(members):
            for v in members[i + 1 :]:
                adj[u][v] = intra_weight
                adj[v][u] = intra_weight

    # Sparse ring bridges between adjacent clusters.
    for c in range(num_clusters):
        nxt = (c + 1) % num_clusters
        u = f"c{c}_n0"
        v = f"c{nxt}_n0"
        adj[u][v] = inter_weight
        adj[v][u] = inter_weight

    return adj, truth


def _make_synthetic_monolith_source() -> tuple[str, list[str], dict[str, set[str]]]:
    """Generate an 850+ LOC Python monolith with 4 cohesive clusters + 1 bridge cycle."""
    lines: list[str] = [
        '"""Synthetic 850+ LOC monolith for Louvain strangler split tests."""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import Any",
        "",
    ]

    all_exports: list[str] = []
    cluster_symbols: dict[str, set[str]] = {
        "parser": set(),
        "planner": set(),
        "renderer": set(),
        "telemetry": set(),
    }

    cluster_specs = [
        ("parser", "PARSE", "parse"),
        ("planner", "PLAN", "plan"),
        ("renderer", "RENDER", "render"),
        ("telemetry", "TELEM", "telem"),
    ]

    for cluster, const_prefix, fn_prefix in cluster_specs:
        c1 = f"{const_prefix}_DEFAULT_MODE"
        c2 = f"{const_prefix}_DELIMITER"
        c3 = f"{const_prefix}_VERSION"
        lines.extend(
            [
                f'{c1} = "{cluster}"',
                f'{c2} = ":"',
                f"{c3} = 1",
                "",
            ]
        )
        cluster_symbols[cluster].update([c1, c2, c3])

        # 12 cohesive functions per cluster, richly calling each other and using
        # the cluster's own constants so intra-cluster weight dominates.
        for idx in range(12):
            fn_name = f"{fn_prefix}_step_{idx:02d}"
            cluster_symbols[cluster].add(fn_name)
            all_exports.append(fn_name)

            prev_1 = f"{fn_prefix}_step_{(idx - 1) % 12:02d}"
            prev_2 = f"{fn_prefix}_step_{(idx - 2) % 12:02d}"
            prev_3 = f"{fn_prefix}_step_{(idx - 3) % 12:02d}"

            lines.extend(
                [
                    f"def {fn_name}(payload: dict[str, Any], depth: int = 0) -> dict[str, Any]:",
                    f'    """{cluster} cohesive stage {idx}."""',
                    "    if depth > 0:",
                    "        return dict(payload)",
                    f"    mode = {c1}",
                    f"    delim = {c2}",
                    f"    ver = {c3}",
                    "    seed = str(payload.get('id', '')) + delim + mode + str(ver)",
                    f"    a = {prev_1}({{'id': seed, 'idx': {idx}}}, depth=1)",
                    f"    b = {prev_2}({{'id': seed, 'prev': a.get('tag', '')}}, depth=1)",
                    f"    c = {prev_3}({{'id': seed, 'prev': b.get('tag', '')}}, depth=1)",
                    "    merged: dict[str, Any] = {",
                    f"        'cluster': '{cluster}',",
                    f"        'step': {idx},",
                    "        'tag': f'{mode}:{ver}:{len(a) + len(b) + len(c)}',",
                    "        'ok': True,",
                    "    }",
                    "    if payload.get('extra'):",
                    "        merged['extra'] = str(payload['extra'])",
                    "    return merged",
                    "",
                ]
            )

    # Deliberate minimal cross-cluster bridge cycle: parser -> planner -> parser.
    bridge_names = [
        "parse_bridge_to_planner",
        "plan_bridge_to_parser",
        "render_bridge_from_planner",
        "telem_bridge_from_renderer",
    ]
    for name in bridge_names:
        all_exports.append(name)

    cluster_symbols["parser"].add("parse_bridge_to_planner")
    cluster_symbols["planner"].add("plan_bridge_to_parser")
    cluster_symbols["renderer"].add("render_bridge_from_planner")
    cluster_symbols["telemetry"].add("telem_bridge_from_renderer")

    lines.extend(
        [
            "def parse_bridge_to_planner(item: dict[str, Any]) -> dict[str, Any]:",
            '    """Minimal bridge from parser to planner."""',
            "    parsed = parse_step_00(item)",
            "    return plan_step_00(parsed)",
            "",
            "def plan_bridge_to_parser(item: dict[str, Any]) -> dict[str, Any]:",
            '    """Minimal bridge back from planner to parser (deliberate cycle)."""',
            "    planned = plan_step_01(item)",
            "    return parse_step_01(planned)",
            "",
            "def render_bridge_from_planner(item: dict[str, Any]) -> dict[str, Any]:",
            '    """Minimal bridge from renderer to planner."""',
            "    return render_step_00(plan_step_02(item))",
            "",
            "def telem_bridge_from_renderer(item: dict[str, Any]) -> dict[str, Any]:",
            '    """Minimal bridge from telemetry to renderer."""',
            "    return telem_step_00(render_step_02(item))",
            "",
        ]
    )

    lines.append("__all__ = [")
    for name in all_exports:
        lines.append(f'    "{name}",')
    lines.append("]")
    lines.append("")

    source = "\n".join(lines)
    assert len(source.splitlines()) >= 850
    return source, all_exports, cluster_symbols


def _read_ledger_entries(ops_dir: Path) -> list[dict[str, Any]]:
    ledger_path = ops_dir / "capability_ledger.jsonl"
    assert ledger_path.is_file(), f"Expected ledger file at {ledger_path}"
    entries = []
    for raw_line in ledger_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line:
            entries.append(json.loads(line))
    return entries


def _globs_overlap(glob_a: str, glob_b: str) -> bool:
    """Conservative overlap check between two POSIX path globs/literals."""
    if glob_a == glob_b:
        return True
    if fnmatch.fnmatchcase(glob_a, glob_b) or fnmatch.fnmatchcase(glob_b, glob_a):
        return True
    # Check recursive directory prefix containment like "pkg/**" vs "pkg/sub/a.py"
    for left, right in ((glob_a, glob_b), (glob_b, glob_a)):
        if left.endswith("/**"):
            prefix = left[:-2]
            if right.startswith(prefix):
                return True
    return False


# ---------------------------------------------------------------------------
# 1. Louvain Modularity Dominance
# ---------------------------------------------------------------------------


def test_modularity_invariants_and_input_validation() -> None:
    adj, _ = _make_planted_partition_graph(num_clusters=4, cluster_size=6)
    all_nodes = sorted(adj.keys())

    # All-in-one community with resolution=1.0 yields Q == 0.0.
    single_comm = {n: 0 for n in all_nodes}
    assert math.isclose(compute_modularity(adj, single_comm, resolution=1.0), 0.0, abs_tol=1e-9)

    # Same invariant via iterable-of-sets community format and wrapped graph dict.
    wrapped_graph = {"nodes": all_nodes, "adjacency": adj}
    assert math.isclose(
        compute_modularity(wrapped_graph, [set(all_nodes)], resolution=1.0),
        0.0,
        abs_tol=1e-9,
    )

    # Empty graph yields Q == 0.0.
    assert compute_modularity({}, {}) == 0.0
    assert compute_modularity({"nodes": [], "adjacency": {}}, []) == 0.0

    # Negative resolution raises ValueError.
    with pytest.raises(ValueError):
        compute_modularity(adj, single_comm, resolution=-0.1)
    with pytest.raises(ValueError):
        louvain_communities(adj, resolution=-0.5)


def test_louvain_dominates_naive_and_random_partitions() -> None:
    adj, _ = _make_planted_partition_graph(
        num_clusters=4,
        cluster_size=6,
        intra_weight=5.0,
        inter_weight=0.4,
    )
    all_nodes = sorted(adj.keys())

    result = louvain_communities(adj, resolution=1.0, seed=0)
    q_louvain = result["modularity"]
    comms = result["communities"]

    # Exact aggregation invariance: reported modularity equals modularity on original graph.
    q_recomputed = compute_modularity(adj, comms, resolution=1.0)
    assert math.isclose(q_louvain, q_recomputed, abs_tol=1e-9)
    assert q_louvain > 0.5

    # Naive interleaved even split (round-robin across clusters).
    interleaved = {n: idx % 4 for idx, n in enumerate(all_nodes)}
    q_interleaved = compute_modularity(adj, interleaved, resolution=1.0)
    assert q_louvain > q_interleaved

    # Naive shifted contiguous split (breaks every cluster boundary).
    shifted = {all_nodes[(idx + 3) % len(all_nodes)]: idx // 6 for idx in range(len(all_nodes))}
    q_shifted = compute_modularity(adj, shifted, resolution=1.0)
    assert q_louvain > q_shifted

    # Deterministic random partitions across multiple seeds.
    for seed in range(10):
        rng = random.Random(1000 + seed)
        rand_comm = {n: rng.randrange(4) for n in all_nodes}
        q_rand = compute_modularity(adj, rand_comm, resolution=1.0)
        assert q_louvain > q_rand, f"Louvain failed to beat random seed {seed}: {q_louvain} <= {q_rand}"


def test_louvain_determinism_same_seed() -> None:
    adj, _ = _make_planted_partition_graph(num_clusters=4, cluster_size=6)

    run_a = louvain_communities(adj, resolution=1.0, seed=42)
    run_b = louvain_communities(adj, resolution=1.0, seed=42)

    assert run_a["communities"] == run_b["communities"]
    assert run_a["clusters"] == run_b["clusters"]
    assert math.isclose(run_a["modularity"], run_b["modularity"], abs_tol=1e-12)


# ---------------------------------------------------------------------------
# 2. Strangler Split: >=40% Cut Reduction, 0 Cycles, 100% __all__ Preservation
# ---------------------------------------------------------------------------


def test_strangler_split_synthetic_monolith(tmp_path: Path) -> None:
    source, expected_exports, _ = _make_synthetic_monolith_source()
    monolith = tmp_path / "synthetic_monolith.py"
    monolith.write_text(source, encoding="utf-8")

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    plan = plan_louvain_strangler_split(
        monolith,
        repo_path=tmp_path,
        min_loc=800,
        ops_dir=ops_dir,
        dry_run=True,
        emit_ledger=False,
    )

    assert plan["total_loc"] >= 800
    assert plan["exceeds_monolith_threshold"] is True

    # Cut ratio reduction >= 40% over naive baseline and strictly lower cut ratio.
    assert plan["cut_ratio_reduction_pct"] >= 40.0
    baseline_even = plan["baseline_even_split"]
    assert plan["cut_ratio"] < baseline_even["cut_ratio"]
    assert plan["modularity_q"] > baseline_even["modularity_q"]

    # Zero import cycles reported AND independently verified via Tarjan SCC.
    assert plan["cycle_count"] == 0
    assert plan["import_cycles"] == []

    sym_graph = build_python_symbol_graph(monolith)
    cell_assignment: dict[str, int] = {}
    planned_symbols: set[str] = set()
    for cell_idx, cell in enumerate(plan["cells"]):
        for sym in cell["symbols"]:
            cell_assignment[sym] = cell_idx
            planned_symbols.add(sym)

    independent_cycles = detect_cell_import_cycles(cell_assignment, sym_graph["directed_edges"])
    assert independent_cycles == []

    # 100% __all__ preservation in both planned cells and facade_exports.
    assert plan["all_exports_preserved"] is True
    assert plan["all_export_preservation_ratio"] == 1.0
    facade_exports = set(plan["facade_exports"])
    for exp in expected_exports:
        assert exp in planned_symbols, f"Export {exp!r} missing from planned cells"
        assert exp in facade_exports, f"Export {exp!r} missing from facade_exports"

    # Facade preview must be valid Python syntax.
    facade_ast = ast.parse(plan["facade_source_preview"])
    assert isinstance(facade_ast, ast.Module)


@pytest.mark.parametrize(
    "rel_path",
    [
        "fractalpus/train_autopilot.py",
        "fractalpus/worktree_ops.py",
    ],
)
def test_strangler_split_real_repo_monoliths(rel_path: str) -> None:
    target = REPO_ROOT / rel_path
    if not target.is_file():
        pytest.skip(f"Target monolith not found: {target}")

    plan = plan_louvain_strangler_split(
        target,
        repo_path=REPO_ROOT,
        min_loc=800,
        dry_run=True,
        emit_ledger=False,
    )

    assert len(plan["cells"]) >= 1
    assert plan["cycle_count"] == 0
    assert plan["import_cycles"] == []
    assert plan["all_exports_preserved"] is True
    assert plan["all_export_preservation_ratio"] == 1.0
    assert plan["modularity_q"] > 0.0
    assert plan["cut_ratio"] <= plan["baseline_even_split"]["cut_ratio"]

    # Parseable facade preview.
    ast.parse(plan["facade_source_preview"])

    print(
        f"[WN2-06 smoke] {rel_path}: loc={plan['total_loc']} cells={len(plan['cells'])} "
        f"Q={plan['modularity_q']:.4f} cut={plan['cut_ratio']:.4f} "
        f"baseline_even={plan['baseline_even_split']['cut_ratio']:.4f} "
        f"reduction={plan['cut_ratio_reduction_pct']:.2f}%"
    )


def test_detect_cell_import_cycles_sccs_and_dag() -> None:
    # DAG: cell 0 -> cell 1 -> cell 2
    dag_assign = {"a": 0, "b": 1, "c": 2}
    dag_edges = [
        {"source": "a", "target": "b", "weight": 2.0, "kind": "call"},
        {"source": "b", "target": "c", "weight": 2.0, "kind": "call"},
    ]
    assert detect_cell_import_cycles(dag_assign, dag_edges) == []

    # 2-cell cycle: 0 <-> 1
    two_cycle_assign = {"a": 0, "b": 1, "c": 2}
    two_cycle_edges = [
        {"source": "a", "target": "b", "weight": 2.0, "kind": "call"},
        {"source": "b", "target": "a", "weight": 2.0, "kind": "call"},
        {"source": "b", "target": "c", "weight": 1.0, "kind": "load"},
    ]
    assert detect_cell_import_cycles(two_cycle_assign, two_cycle_edges) == [[0, 1]]

    # 3-cell cycle: 0 -> 1 -> 2 -> 0
    three_cycle_assign = {"a": 0, "b": 1, "c": 2, "d": 3}
    three_cycle_edges = [
        {"source": "a", "target": "b", "weight": 2.0, "kind": "call"},
        {"source": "b", "target": "c", "weight": 2.0, "kind": "call"},
        {"source": "c", "target": "a", "weight": 2.0, "kind": "call"},
        {"source": "c", "target": "d", "weight": 1.0, "kind": "load"},
    ]
    assert detect_cell_import_cycles(three_cycle_assign, three_cycle_edges) == [[0, 1, 2]]


# ---------------------------------------------------------------------------
# 3. Amdahl Formula & Zero Invented Static Caps
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("p", [0.0, 0.5, 0.8, 1.0])
@pytest.mark.parametrize("n", [1, 2, 4, 8, 16, 32])
def test_amdahl_speedup_exact_formula(p: float, n: int) -> None:
    # S(1) is always 1.0 even when a positive coord_cost is supplied.
    assert math.isclose(amdahl_speedup(p, 1, coord_cost=0.25), 1.0, abs_tol=1e-12)

    fixed_cost = 0.03
    expected = 1.0 / ((1.0 - p) + (p / n) + (0.0 if n == 1 else fixed_cost))
    actual = amdahl_speedup(p, n, coord_cost=fixed_cost)
    assert math.isclose(actual, expected, abs_tol=1e-12)

    # Callable coordination cost matches default_coordination_cost.
    c_val = default_coordination_cost(n, alpha=0.002, beta=0.0001)
    expected_fn = 1.0 / ((1.0 - p) + (p / n) + c_val)
    actual_fn = amdahl_speedup(
        p,
        n,
        coord_cost=lambda k: default_coordination_cost(k, alpha=0.002, beta=0.0001),
    )
    assert math.isclose(actual_fn, expected_fn, abs_tol=1e-12)


def test_amdahl_validation_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError):
        amdahl_speedup(-0.01, 4)
    with pytest.raises(ValueError):
        amdahl_speedup(1.01, 4)
    with pytest.raises(ValueError):
        amdahl_speedup(0.8, 0)
    with pytest.raises(ValueError):
        amdahl_speedup(0.8, 4, coord_cost=-0.1)
    with pytest.raises(ValueError):
        find_optimal_lane_count(0.8, 0)


def test_find_optimal_lane_count_matches_bruteforce_and_regimes() -> None:
    def cost_fn(n: int) -> float:
        return default_coordination_cost(n, alpha=0.005, beta=0.0005)

    p = 0.9
    k_max = 40
    res = find_optimal_lane_count(p, k_max, coord_cost_fn=cost_fn)

    # Brute-force argmax verification across 1..k_max.
    best_n = max(
        range(1, k_max + 1),
        key=lambda n: amdahl_speedup(p, n, coord_cost=cost_fn),
    )
    assert res["optimal_lanes"] == best_n
    assert math.isclose(
        res["max_speedup"],
        amdahl_speedup(p, best_n, coord_cost=cost_fn),
        abs_tol=1e-12,
    )
    assert len(res["speedup_curve"]) == k_max

    # Serial-dominated regime selects a small lane count.
    serial_res = find_optimal_lane_count(
        0.1,
        32,
        coord_cost_fn=lambda n: default_coordination_cost(n, alpha=0.01, beta=0.001),
    )
    # Parallel-dominated regime selects substantially more lanes.
    parallel_res = find_optimal_lane_count(
        0.98,
        32,
        coord_cost_fn=lambda n: default_coordination_cost(n, alpha=0.0005, beta=0.00001),
    )
    assert serial_res["optimal_lanes"] <= 3
    assert parallel_res["optimal_lanes"] > serial_res["optimal_lanes"]


def test_zero_invented_static_caps_above_16_lanes() -> None:
    # 32 and 40 independent nodes (no edges -> p == 1.0) with zero coordination cost.
    for count in (32, 40):
        adj_zero: dict[str, dict[str, float]] = {f"cone_{i:02d}": {} for i in range(count)}
        dec_zero = decompose_swarm_tasks(
            graph=adj_zero,
            coord_cost_fn=lambda _n: 0.0,
            dry_run=True,
            emit_ledger=False,
        )
        assert dec_zero["optimal_lanes"] == count
        assert dec_zero["disjoint_verified"] is True

    # Low default coordination cost alpha/beta on 32 independent cones still exceeds 16.
    adj_32: dict[str, dict[str, float]] = {f"cone_{i:02d}": {} for i in range(32)}
    dec_low = decompose_swarm_tasks(
        graph=adj_32,
        alpha=0.0001,
        beta=0.000005,
        dry_run=True,
        emit_ledger=False,
    )
    assert dec_low["optimal_lanes"] > 16
    assert dec_low["max_feasible_lanes"] == 32


# ---------------------------------------------------------------------------
# 4. Amdahl Cone Partitioning: 0.00% Overlap & Coupling Co-Location
# ---------------------------------------------------------------------------


def test_decompose_swarm_tasks_synthetic_disjoint_and_colocated() -> None:
    # 4 dense clusters of 5 nodes each (20 nodes) + 12 isolated nodes = 32 nodes.
    adj: dict[str, dict[str, float]] = {}
    cluster_members: list[list[str]] = []

    for c in range(4):
        members = [f"pkg{c}_sym{i}" for i in range(5)]
        cluster_members.append(members)
        for u in members:
            adj[u] = {}
        for i, u in enumerate(members):
            for v in members[i + 1 :]:
                adj[u][v] = 5.0
                adj[v][u] = 5.0

    for i in range(12):
        adj[f"iso_{i:02d}"] = {}

    result = decompose_swarm_tasks(
        graph=adj,
        coord_cost_fn=lambda _n: 0.0,
        dry_run=True,
        emit_ledger=False,
    )

    assert result["symbol_overlap_ratio"] == 0.0
    assert result["glob_overlap_ratio"] == 0.0
    assert result["overlap_count"] == 0
    assert result["disjoint_verified"] is True

    # Build node -> lane map and independently verify zero overlap and full coverage.
    node_to_lane: dict[str, int] = {}
    for lane_idx, lane in enumerate(result["lanes"]):
        lane_symbols = lane.get("symbols") or lane.get("nodes") or []
        for sym in lane_symbols:
            assert sym not in node_to_lane, f"Duplicate symbol {sym!r} across lanes"
            node_to_lane[sym] = lane_idx

    assert set(node_to_lane) == set(adj)

    # Each dense cluster must be completely co-located in the same lane.
    for members in cluster_members:
        lanes_for_cluster = {node_to_lane[m] for m in members}
        assert len(lanes_for_cluster) == 1, f"Cluster split across lanes: {members} -> {lanes_for_cluster}"


def test_decompose_swarm_tasks_temp_repo_integration(tmp_path: Path) -> None:
    # Build a small repo with 4 independent packages and 1 mutually coupled pair.
    for pkg_name in ("alpha", "beta", "gamma", "delta"):
        pkg_dir = tmp_path / "app" / pkg_name
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
        (pkg_dir / f"{pkg_name}_mod.py").write_text(
            f"def run_{pkg_name}(x: int) -> int:\n    return x + 1\n",
            encoding="utf-8",
        )

    coupled_dir = tmp_path / "app" / "coupled"
    coupled_dir.mkdir(parents=True)
    (coupled_dir / "__init__.py").write_text("", encoding="utf-8")
    (coupled_dir / "left.py").write_text(
        "from app.coupled.right import right_helper\n\n"
        "def left_main(x: int) -> int:\n    return right_helper(x) + 1\n\n"
        "def left_helper(x: int) -> int:\n    return x * 2\n",
        encoding="utf-8",
    )
    (coupled_dir / "right.py").write_text(
        "from app.coupled.left import left_helper\n\n"
        "def right_main(x: int) -> int:\n    return left_helper(x) + 3\n\n"
        "def right_helper(x: int) -> int:\n    return x + 5\n",
        encoding="utf-8",
    )

    cross_graph = build_cross_file_symbol_graph(tmp_path, exclude_tests=True, max_depth=3)
    assert "app/coupled/left.py" in cross_graph["nodes"]
    assert "app/coupled/right.py" in cross_graph["nodes"]

    result = decompose_swarm_tasks(
        tmp_path,
        coord_cost_fn=lambda _n: 0.0,
        exclude_tests=True,
        max_depth=3,
        dry_run=True,
        emit_ledger=False,
    )

    assert result["symbol_overlap_ratio"] == 0.0
    assert result["glob_overlap_ratio"] == 0.0
    assert result["overlap_count"] == 0
    assert result["disjoint_verified"] is True

    # Coupled modules must share the same lane.
    file_to_lane: dict[str, int] = {}
    all_globs: list[tuple[int, str]] = []
    for lane_idx, lane in enumerate(result["lanes"]):
        for sym in lane.get("symbols") or lane.get("nodes") or []:
            file_to_lane[sym] = lane_idx
        for g in lane.get("owned_globs") or []:
            all_globs.append((lane_idx, g))

    assert file_to_lane["app/coupled/left.py"] == file_to_lane["app/coupled/right.py"]

    # Independent glob overlap verification across distinct lanes.
    for i, (lane_a, glob_a) in enumerate(all_globs):
        for lane_b, glob_b in all_globs[i + 1 :]:
            if lane_a == lane_b:
                continue
            assert not _globs_overlap(glob_a, glob_b), (
                f"Overlapping globs across lanes {lane_a}/{lane_b}: {glob_a!r} vs {glob_b!r}"
            )


def test_decompose_swarm_tasks_escapes_glob_metacharacters_and_verifies_semantically() -> None:
    files = ["routes/[id].py", "routes/i.py", "routes/other.py"]
    adj: dict[str, dict[str, float]] = {f: {} for f in files}

    result = decompose_swarm_tasks(
        graph=adj,
        coord_cost_fn=lambda _n: 0.0,
        dry_run=True,
        emit_ledger=False,
    )

    assert result["disjoint_verified"] is True
    assert result["overlap_count"] == 0
    assert result["glob_overlap_ratio"] == 0.0

    # Verify each file matches EXACTLY 1 lane's owned_globs semantically.
    for target in files:
        matching_lanes = [
            lane["lane_id"]
            for lane in result["lanes"]
            if any(_match_glob(target, g) for g in lane["owned_globs"])
        ]
        assert len(matching_lanes) == 1, (
            f"File {target!r} matched lanes {matching_lanes!r}, expected exactly 1"
        )

    # Specifically confirm routes/i.py does NOT match the lane owning routes/[id].py.
    id_lane = next(
        lane for lane in result["lanes"] if "routes/[id].py" in lane["nodes"]
    )
    assert not any(_match_glob("routes/i.py", g) for g in id_lane["owned_globs"])
    assert any(_match_glob("routes/[id].py", g) for g in id_lane["owned_globs"])


def test_decompose_swarm_tasks_scoped_target_files_excludes_siblings(
    tmp_path: Path,
) -> None:
    alpha_dir = tmp_path / "app" / "alpha"
    beta_dir = tmp_path / "app" / "beta"
    alpha_dir.mkdir(parents=True)
    beta_dir.mkdir(parents=True)
    (alpha_dir / "alpha_mod.py").write_text(
        "def alpha() -> int:\n    return 1\n",
        encoding="utf-8",
    )
    (beta_dir / "beta_mod.py").write_text(
        "def beta() -> int:\n    return 2\n",
        encoding="utf-8",
    )

    result = decompose_swarm_tasks(
        tmp_path,
        target_files=["app/alpha/alpha_mod.py"],
        emit_ledger=False,
    )

    all_globs = [
        g for lane in result["lanes"] for g in lane["owned_globs"]
    ]
    assert "app/**" not in all_globs
    assert any(_match_glob("app/alpha/alpha_mod.py", g) for g in all_globs)
    assert not any(_match_glob("app/beta/beta_mod.py", g) for g in all_globs)


def test_decompose_swarm_tasks_mixed_coupled_and_isolated_parallelizes(
    tmp_path: Path,
) -> None:
    (tmp_path / "coupled_a.py").write_text(
        "from coupled_b import b_helper\n\n"
        "def a_main(x: int) -> int:\n    return b_helper(x) + 1\n\n"
        "def a_helper(x: int) -> int:\n    return x * 2\n",
        encoding="utf-8",
    )
    (tmp_path / "coupled_b.py").write_text(
        "from coupled_a import a_helper\n\n"
        "def b_main(x: int) -> int:\n    return a_helper(x) + 3\n\n"
        "def b_helper(x: int) -> int:\n    return x + 5\n",
        encoding="utf-8",
    )
    for i in range(9):
        (tmp_path / f"iso_{i:02d}.py").write_text(
            f"def run_iso_{i}(x: int) -> int:\n    return x + {i}\n",
            encoding="utf-8",
        )

    zero_cost = decompose_swarm_tasks(
        tmp_path,
        coord_cost_fn=lambda _n: 0.0,
        emit_ledger=False,
    )
    assert zero_cost["max_feasible_lanes"] == 10
    assert zero_cost["parallel_fraction"] > 0.5
    assert zero_cost["optimal_lanes"] == 10
    assert zero_cost["overlap_count"] == 0

    zero_file_to_lane = {
        sym: lane["lane_id"]
        for lane in zero_cost["lanes"]
        for sym in lane["nodes"]
    }
    assert zero_file_to_lane["coupled_a.py"] == zero_file_to_lane["coupled_b.py"]

    default_cost = decompose_swarm_tasks(
        tmp_path,
        emit_ledger=False,
    )
    assert default_cost["max_feasible_lanes"] == 10
    assert default_cost["parallel_fraction"] > 0.5
    assert default_cost["optimal_lanes"] > 1
    assert default_cost["overlap_count"] == 0

    default_file_to_lane = {
        sym: lane["lane_id"]
        for lane in default_cost["lanes"]
        for sym in lane["nodes"]
    }
    assert default_file_to_lane["coupled_a.py"] == default_file_to_lane["coupled_b.py"]


def test_plan_louvain_strangler_split_resolves_relative_cells_dir_against_repo_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    other_cwd = tmp_path / "other_cwd"
    repo.mkdir()
    other_cwd.mkdir()

    source, _, _ = _make_synthetic_monolith_source()
    monolith = repo / "monolith.py"
    monolith.write_text(source, encoding="utf-8")

    monkeypatch.chdir(other_cwd)
    plan = plan_louvain_strangler_split(
        monolith,
        repo_path=repo,
        cells_dir="custom_cells",
        emit_ledger=False,
    )

    assert plan["cells_dir"] == "custom_cells"


# ---------------------------------------------------------------------------
# 5. DecisionContractV1 / DecisionEffectV1 Living Wiring & Re-Exports
# ---------------------------------------------------------------------------


def test_decision_contract_and_effect_ledger_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    source, _, _ = _make_synthetic_monolith_source()
    monolith = tmp_path / "monolith.py"
    monolith.write_text(source, encoding="utf-8")

    # Dry-run must NOT create a ledger receipt file.
    dry_ops = tmp_path / "dry_ops"
    dry_ops.mkdir()
    plan_louvain_strangler_split(
        monolith,
        repo_path=tmp_path,
        ops_dir=dry_ops,
        dry_run=True,
        emit_ledger=True,
    )
    decompose_swarm_tasks(
        graph={"a": {"b": 2.0}, "b": {"a": 2.0}, "c": {}},
        ops_dir=dry_ops,
        dry_run=True,
        emit_ledger=True,
    )
    assert not (dry_ops / "capability_ledger.jsonl").exists()

    # Live run emits DecisionContractV1 and DecisionEffectV1 receipts for both entrypoints.
    live_ops = tmp_path / "live_ops"
    live_ops.mkdir()
    plan_louvain_strangler_split(
        monolith,
        repo_path=tmp_path,
        ops_dir=live_ops,
        dry_run=False,
        emit_ledger=True,
    )
    decompose_swarm_tasks(
        graph={"a": {"b": 2.0}, "b": {"a": 2.0}, "c": {}},
        ops_dir=live_ops,
        dry_run=False,
        emit_ledger=True,
    )

    entries = _read_ledger_entries(live_ops)
    organ_entries = [e for e in entries if e.get("organ_id") == ORGAN_ID]
    assert len(organ_entries) >= 2

    for entry in organ_entries:
        detail = entry.get("detail") or {}
        contract = detail.get("decision_contract") or {}
        effect = detail.get("decision_effect") or {}
        assert contract.get("schema_version") == "DecisionContractV1"
        assert contract.get("default_on") is True
        assert contract.get("identified_consumer")
        assert contract.get("activation_mechanism")

        assert effect.get("schema_version") == "DecisionEffectV1"
        delta = effect.get("behavioral_delta") or {}
        assert isinstance(delta.get("changed"), bool)
        assert "before" in delta
        assert "after" in delta
        assert delta.get("receipt_id")


def test_package_reexports_match_module_symbols() -> None:
    expected_exports = {
        "amdahl_speedup": amdahl_speedup,
        "build_cross_file_symbol_graph": build_cross_file_symbol_graph,
        "build_python_symbol_graph": build_python_symbol_graph,
        "compute_cut_ratio": compute_cut_ratio,
        "compute_modularity": compute_modularity,
        "decompose_swarm_tasks": decompose_swarm_tasks,
        "default_coordination_cost": default_coordination_cost,
        "detect_cell_import_cycles": detect_cell_import_cycles,
        "find_optimal_lane_count": find_optimal_lane_count,
        "louvain_communities": louvain_communities,
        "plan_louvain_strangler_split": plan_louvain_strangler_split,
    }
    for name, direct_fn in expected_exports.items():
        reexported = getattr(architect_pkg, name)
        assert reexported is direct_fn, f"Re-export mismatch for {name}"


def test_live_architect_cli_entrypoint_parity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.architect.__main__ import main as architect_main

    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    source, expected_exports, _ = _make_synthetic_monolith_source()
    monolith = tmp_path / "cli_monolith.py"
    monolith.write_text(source, encoding="utf-8")

    rc = architect_main(["plan", str(monolith), "--repo", str(tmp_path), "--json"])
    assert rc == 0

    stdout = capsys.readouterr().out
    cli_plan = json.loads(stdout)
    assert cli_plan.get("target_file")
    assert cli_plan.get("cells")

    louvain_plan = plan_louvain_strangler_split(
        monolith,
        repo_path=tmp_path,
        emit_ledger=False,
    )
    assert louvain_plan["cycle_count"] == 0
    assert louvain_plan["all_exports_preserved"] is True

    louvain_exports = set(louvain_plan["facade_exports"])
    for exp in expected_exports:
        assert exp in louvain_exports
    cli_exports = set(cli_plan.get("facade_exports") or [])
    if cli_exports:
        assert cli_exports.issubset(louvain_exports)
