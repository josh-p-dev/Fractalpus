"""Behavioral parity & Strangler-Fig Phase 2 invariants (#4476).

Verifies all 4 decomposed Phase 2 god-files:
1. fractalpus/rsi/immutable_rails.py -> fractalpus/rsi/immutable_rails_cells/
2. benchmarks/topology_arena_l1.py -> benchmarks/topology_arena_cells/
3. benchmarks/recursion_matrix.py -> benchmarks/recursion_matrix_cells/
4. fractalpus/portal_composer.py -> fractalpus/portal_composer_cells/

Zero-cement invariants:
- No __all__ pinning, no exact internal cell filename or count pinning.
- Tests real <200 LOC facade criterion, cellular package structure,
  live entrypoint/downstream wiring, and deterministic behavioral parity.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
FACADE_MAX_LOC = 200

PHASE2_DECOMPOSITIONS: tuple[tuple[str, str], ...] = (
    ("fractalpus/rsi/immutable_rails.py", "fractalpus/rsi/immutable_rails_cells"),
    ("benchmarks/topology_arena_l1.py", "benchmarks/topology_arena_cells"),
    ("benchmarks/recursion_matrix.py", "benchmarks/recursion_matrix_cells"),
    ("fractalpus/portal_composer.py", "fractalpus/portal_composer_cells"),
)


def _line_count(path: Path) -> int:
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        return sum(1 for _ in fh)


# ---------------------------------------------------------------------------
# 1. Thin Facade (<200 LOC) & Cellular Package Invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("facade_rel", "cells_rel"), PHASE2_DECOMPOSITIONS)
def test_phase2_facade_under_200_loc_and_has_cellular_package(
    facade_rel: str,
    cells_rel: str,
) -> None:
    facade = REPO_ROOT / facade_rel
    cells_dir = REPO_ROOT / cells_rel

    assert facade.is_file(), f"Missing facade file: {facade_rel}"
    loc = _line_count(facade)
    assert loc < FACADE_MAX_LOC, (
        f"Facade {facade_rel} has {loc} LOC (must be < {FACADE_MAX_LOC} LOC)"
    )

    assert cells_dir.is_dir(), f"Missing cellular package directory: {cells_rel}"
    assert (cells_dir / "__init__.py").is_file(), f"Missing {cells_rel}/__init__.py"

    cell_modules = [
        p
        for p in cells_dir.glob("*.py")
        if p.is_file() and p.name != "__init__.py"
    ]
    assert len(cell_modules) >= 2, (
        f"Expected multiple cohesive cell modules in {cells_rel}, found {len(cell_modules)}"
    )


# ---------------------------------------------------------------------------
# 2. immutable_rails Behavioral Parity & Live Entrypoint Wiring
# ---------------------------------------------------------------------------


def test_immutable_rails_self_check_and_entrypoint_wiring(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.rsi import __main__ as rsi_main
    from fractalpus.rsi import immutable_rails

    assert callable(immutable_rails.main)

    rc = rsi_main.main(["--help"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "fractalpus rsi" in captured.out
    assert "status" in captured.out

    self_check = immutable_rails.run_self_check()
    assert isinstance(self_check, dict)
    assert self_check.get("ok") is True, (
        f"immutable_rails.run_self_check() failed: passed={self_check.get('passed')}/{self_check.get('total')}, "
        f"failed_probes={[p for p in self_check.get('probes', []) if not p.get('ok')]}"
    )


def test_immutable_rails_path_matching_and_synthetic_diff_guard() -> None:
    from fractalpus.rsi import immutable_rails

    norm = immutable_rails.normalize_repo_relpath(r".\fractalpus\rsi\immutable_rails.py")
    assert norm == "fractalpus/rsi/immutable_rails.py"

    protected_hit = immutable_rails.match_immutable_surface("fractalpus/rsi/immutable_rails.py")
    assert protected_hit is not None

    safe_hit = immutable_rails.match_immutable_surface("docs/example_notes.md")
    assert safe_hit is None

    synthetic_diff = (
        "diff --git a/fractalpus/rsi/immutable_rails.py b/fractalpus/rsi/immutable_rails.py\n"
        "--- a/fractalpus/rsi/immutable_rails.py\n"
        "+++ b/fractalpus/rsi/immutable_rails.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-# old\n"
        "+# tampered\n"
    )
    touched, _deleted = immutable_rails.parse_unified_diff_paths(synthetic_diff)
    assert "fractalpus/rsi/immutable_rails.py" in touched
    assert immutable_rails.match_immutable_surface(touched[0]) is not None


# ---------------------------------------------------------------------------
# 3. portal_composer Behavioral Parity & Live Entrypoint Wiring
# ---------------------------------------------------------------------------


def test_portal_composer_discovery_combos_and_report_on_tmp_repo(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus import cli, portal_composer

    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (tmp_path / ".ops").mkdir()

    graph = portal_composer.discover_live_organs(tmp_path)
    assert graph.repo_name
    assert isinstance(graph.organs, dict) and len(graph.organs) > 0
    assert isinstance(graph.summary, dict) and graph.summary.get("total_organs", 0) > 0

    findings = portal_composer.detect_dormant_portals(graph)
    assert isinstance(findings, list)

    combos = portal_composer.propose_portal_combos(
        graph,
        goal_context="accelerate CI verification and catch regressions",
    )
    assert isinstance(combos, list)

    report = portal_composer.format_portals_report(graph, findings, combos)
    assert "Think With Portals" in report
    assert graph.repo_name in report

    parser = portal_composer._build_arg_parser()
    ns = parser.parse_args(["--repo", str(tmp_path), "--json"])
    assert ns.repo == str(tmp_path)

    rc = cli.main(["portals", "--repo", str(tmp_path), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload.get("schema_version") == portal_composer.SCHEMA_VERSION
    assert payload["organ_graph"]["repo_name"] == graph.repo_name
    assert payload["organ_graph"]["summary"]["total_organs"] > 0
    assert isinstance(payload["dormancy_findings"], list)
    assert isinstance(payload["portal_combos"], list)

    seen_repos: list[Path] = []
    orig_discover = portal_composer.discover_live_organs

    def _spy_discover(
        repo: Path | str,
        ops_dir: Path | str | None = None,
        **kwargs: object,
    ) -> object:
        seen_repos.append(Path(repo))
        return orig_discover(repo, ops_dir, **kwargs)

    monkeypatch.setattr(portal_composer, "discover_live_organs", _spy_discover)
    rc_patched = portal_composer.main(["--repo", str(tmp_path), "--json"])
    assert rc_patched == 0
    capsys.readouterr()
    assert seen_repos == [tmp_path]


# ---------------------------------------------------------------------------
# 4. topology_arena_l1 Behavioral Parity & Downstream Wiring
# ---------------------------------------------------------------------------


def test_topology_arena_l1_self_test_and_downstream_parity() -> None:
    from benchmarks import topology_arena_l1 as arena
    from benchmarks import w22c_pareto_economics as pareto

    assert pareto.evaluate_code_submission_blind is arena.evaluate_code_submission_blind

    self_test = arena.run_self_test()
    assert isinstance(self_test, dict)
    assert self_test.get("self_test_passed") is True


def test_topology_arena_l1_regime_stats_and_budget_behavior() -> None:
    from benchmarks import topology_arena_l1 as arena

    selected = arena.select_topology_for_regime("R1")
    assert isinstance(selected, str) and selected

    tasks = arena.generate_regime_tasks("R1", n_tasks=2, seed=42)
    assert len(tasks) == 2

    p_val = arena.mcnemar_exact_p_value(10, 1)
    assert 0.0 <= p_val <= 1.0
    assert p_val < 0.05

    brier = arena.compute_brier_score(0.9, 1)
    assert brier == pytest.approx(0.01)

    spec = arena.BudgetSpec(max_tokens=1000, max_wall_clock_s=60.0, max_tool_calls=10)
    usage = arena.BudgetUsage()
    charged = arena._try_charge(usage, spec, tokens=250, wall_clock_s=5.0, tool_calls=2)
    assert charged is True
    over_charged = arena._try_charge(usage, spec, tokens=900, wall_clock_s=1.0, tool_calls=1)
    assert over_charged is False


# ---------------------------------------------------------------------------
# 5. recursion_matrix Behavioral Parity & Downstream Wiring
# ---------------------------------------------------------------------------


def test_recursion_matrix_snapshot_stats_and_downstream_parity() -> None:
    from benchmarks import recursion_matrix as rm
    from benchmarks import w22c_pareto_economics as pareto

    assert pareto.mcnemar_exact_test is rm.mcnemar_exact_test
    assert pareto.wilcoxon_signed_rank_test is rm.wilcoxon_signed_rank_test

    payload = {"gen": 0, "metrics": [0.5, 0.75], "nested": {"ok": True}}
    frozen = rm.deep_freeze(payload)
    assert rm._is_deep_frozen(frozen) is True
    assert rm.thaw(frozen) == payload

    canon = rm.canonical_json(payload)
    digest = rm.compute_digest(payload)
    assert isinstance(canon, str) and len(digest) == 64

    default_snaps = rm.build_default_snapshots()
    assert len(default_snaps) >= 2
    assert rm.verify_snapshot(default_snaps[0]) is True

    snap = rm.create_generation_snapshot(
        generation_id="gen0-test",
        label="Gen0 Parity Test",
        version="0.1.0",
        improver_spec={"mode": "baseline"},
        artifact_spec={"search": 0.6, "verify": 0.7},
    )
    assert rm.verify_snapshot(snap) is True

    q_vals, rejected = rm.benjamini_hochberg_fdr([0.001, 0.04, 0.5], q=0.05)
    assert len(q_vals) == 3
    assert rejected == [True, False, False]

    mc = rm.mcnemar_exact_test(
        [True, True, True, True, False, False],
        [False, False, False, True, False, False],
    )
    assert 0.0 <= mc <= 1.0

    wilcoxon = rm.wilcoxon_signed_rank_test(
        [0.4, 0.5, 0.6, 0.7, 0.8, 0.9],
        [0.1, 0.2, 0.3, 0.4, 0.5, 0.6],
    )
    assert isinstance(wilcoxon, (float, dict))

    fitness = rm.deceptive_landscape_fitness(0.5, 0.5)
    assert isinstance(fitness, float)

    parser = rm._build_parser()
    ns = parser.parse_args(["--self-test"])
    assert getattr(ns, "self_test", False) is True
