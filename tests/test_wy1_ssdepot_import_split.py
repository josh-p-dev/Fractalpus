"""Behavioral tests verifying smartscript_depot.core.* imports are split from pruned v0.3.x namespaces."""

from __future__ import annotations

from pathlib import Path

from fractalpus.bridges import (
    ssdepot_v021_bridge,
    ssdepot_v030_optimizer,
    ssdepot_v030_studio,
)
from fractalpus.do_cells import context_freshness
from fractalpus.smartscripts import dag_executor
from fractalpus.smartscripts.dag import DagNode, DagPlan


def test_dag_executor_core_enabled_when_pruned_namespaces_missing() -> None:
    """Installed smartscript_depot 0.7.0 must enable core flag independently of pruned namespaces."""
    assert dag_executor.HAS_SMARTSCRIPT_DEPOT is True
    assert dag_executor.SMARTSCRIPT_DEPOT_VERSION is not None
    assert dag_executor.HAS_SMARTSCRIPT_DEPOT_FRONTIER is False
    assert dag_executor.HAS_SMARTSCRIPT_DEPOT_VISUALIZE is False
    assert dag_executor.HAS_SMARTSCRIPT_DEPOT_LEDGER is False


def test_dag_executor_fallback_visualizers_and_speculative_helpers_do_not_disable_core() -> None:
    """Pruned frontier/visualize helpers fall back cleanly while core remains active."""
    plan = DagPlan(
        plan_id="wy1.test.plan",
        nodes=(
            DagNode(id="a", kind="det", spec={"ref": "noop"}, depends_on=()),
            DagNode(id="b", kind="det", spec={"ref": "noop"}, depends_on=("a",)),
        ),
        topo_order=("a", "b"),
    )

    waves = dag_executor.compute_execution_waves(plan)
    assert len(waves) == 2

    ascii_out = dag_executor.render_dag_ascii(plan)
    assert "wy1.test.plan" in ascii_out
    assert "a" in ascii_out and "b" in ascii_out

    mermaid_out = dag_executor.render_dag_mermaid(plan)
    assert "flowchart LR" in mermaid_out
    assert "a --> b" in mermaid_out

    race_out = dag_executor.run_speculative_race(
        {"fast": lambda payload: {"seen": payload}},
        {"ok": True},
    )
    assert race_out["ok"] is True
    assert race_out["backend"] == "fallback"

    pair_out = dag_executor.run_speculative_pair(
        lambda payload: {"fast": payload},
        lambda payload: {"deep": payload},
        {"ok": True},
    )
    assert pair_out["ok"] is True
    assert pair_out["backend"] == "fallback"


def test_ssdepot_v021_bridge_distinguishes_core_from_pruned() -> None:
    """v0.2.1 bridge reports installed=True with core available and pruned namespaces unavailable."""
    probe = ssdepot_v021_bridge.probe_depot_capabilities()
    assert probe["installed"] is True
    assert probe["capabilities"]["pipe_fanout"]["available"] is True
    assert probe["capabilities"]["dag_core"]["available"] is True
    assert probe["capabilities"]["context_descend"]["available"] is False
    assert probe["capabilities"]["race_speculate"]["available"] is False
    assert probe["capabilities"]["distill"]["available"] is False
    assert probe["capabilities"]["visualize"]["available"] is False
    assert probe["v020_unlocked"] is False
    assert probe["capabilities"]["explain"]["available"] is True

    descend_res = ssdepot_v021_bridge.descend_context("test query")
    assert descend_res["installed"] is True
    assert descend_res["ok"] is False

    race_res = ssdepot_v021_bridge.run_race()
    assert race_res["installed"] is True
    assert race_res["ok"] is False
    assert race_res["verdict"] == "UNAVAILABLE"


def test_ssdepot_v030_optimizer_bridge_fails_closed_for_pruned() -> None:
    """v0.3.0 optimizer bridge keeps installed=True while marking pruned modules unavailable."""
    probe = ssdepot_v030_optimizer.probe_optimizer_replay_capabilities()
    assert probe["installed"] is True
    assert probe["available"] is False
    assert probe["ok"] is False
    assert probe["capabilities"]["optimizer"]["available"] is False
    assert probe["capabilities"]["ledger"]["available"] is False
    assert probe["capabilities"]["causal"]["available"] is False


def test_ssdepot_v030_studio_bridge_fails_closed_for_pruned() -> None:
    """v0.3.0 studio bridge keeps installed=True while marking pruned studio unavailable."""
    probe = ssdepot_v030_studio.probe_studio_capability()
    assert probe["installed"] is True
    assert probe["available"] is False
    assert probe["ok"] is False
    assert probe["module"] is None


def test_context_freshness_splits_core_kernel_and_pruned_context(tmp_path: Path) -> None:
    """context_freshness tracks core, kernel, and pruned context.descend flags separately."""
    assert context_freshness._DEPOT_CORE_ACTIVE is True
    assert context_freshness._DEPOT_KERNEL_ACTIVE is True
    assert context_freshness._DEPOT_CONTEXT_ACTIVE is False
    assert context_freshness._DEPOT_ACTIVE is False

    sample = tmp_path / "note.md"
    sample.write_text("hello world\n", encoding="utf-8")

    bundle = context_freshness.build_context_merkle([sample], repo_root=tmp_path, git_head_sha="abc123")
    assert bundle["depot_backend_active"] is False
    assert bundle["depot_version"] is not None

    verified = context_freshness.verify_context_freshness(bundle, repo_root=tmp_path, git_head_sha="abc123")
    assert verified["fresh"] is True
    assert verified["depot_backend_active"] is False
