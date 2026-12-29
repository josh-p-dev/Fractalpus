"""Tests for Gen3 Track B4 Strangler-Fig collapse of ``dag_executor.py`` onto ``smartscript-depot``."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.smartscripts import dag_executor
from fractalpus.smartscripts.dag import DagValidationError, lift_plan
from fractalpus.smartscripts.dag_executor import (
    HAS_SMARTSCRIPT_DEPOT,
    OPENROUTER_CHAT_COMPLETIONS_URL,
    SMARTSCRIPT_DEPOT_VERSION,
    BreakerTrippedError,
    DagExecutionError,
    HybridDagExecutor,
    NodeExecutionReceipt,
    SmartScriptDagReceipt,
    SubPlaybookCache,
    SubPlaybookComposer,
    SubPlaybookContract,
    SubPlaybookContractError,
    SubPlaybookCycleError,
    SubPlaybookDepthError,
    SubPlaybookError,
    SubPlaybookReceipt,
    TierBBlockedError,
    compose_dag_smartscript,
    compute_execution_waves,
    execute_depot_manifest,
    render_dag_ascii,
    render_dag_mermaid,
    run_speculative_pair,
    run_speculative_race,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(not HAS_SMARTSCRIPT_DEPOT, reason="optional smartscript-depot not installed")
def test_backend_introspection_reports_smartscript_depot() -> None:
    assert HAS_SMARTSCRIPT_DEPOT is True
    assert isinstance(SMARTSCRIPT_DEPOT_VERSION, str)
    assert len(SMARTSCRIPT_DEPOT_VERSION) >= 3
    parts = [int(p) for p in SMARTSCRIPT_DEPOT_VERSION.split(".")[:3] if p.isdigit()]
    assert tuple(parts) >= (0, 2, 1)


def test_compute_execution_waves_delegates_and_validates_errors() -> None:
    plan = lift_plan(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "wave-sort-check",
            "nodes": [
                {"id": "a", "kind": "det", "depends_on": [], "spec": {"ref": "a"}},
                {"id": "b", "kind": "det", "depends_on": [], "spec": {"ref": "b"}},
                {"id": "c", "kind": "det", "depends_on": ["a", "b"], "spec": {"ref": "c"}},
            ],
        }
    )
    waves = compute_execution_waves(plan)
    assert [[n.id for n in w] for w in waves] == [["a", "b"], ["c"]]

    from types import SimpleNamespace

    cycle_plan = SimpleNamespace(
        nodes=(
            SimpleNamespace(id="a", kind="det", depends_on=("b",), spec={"ref": "a"}),
            SimpleNamespace(id="b", kind="det", depends_on=("a",), spec={"ref": "b"}),
        )
    )
    with pytest.raises(DagValidationError):
        compute_execution_waves(cycle_plan)  # type: ignore[arg-type]

    missing_plan = SimpleNamespace(
        nodes=(
            SimpleNamespace(id="a", kind="det", depends_on=("ghost",), spec={"ref": "a"}),
        )
    )
    with pytest.raises(DagValidationError):
        compute_execution_waves(missing_plan)  # type: ignore[arg-type]


def test_hybrid_dag_executor_stamps_backend_and_folds_depot_verdict(tmp_path: Path) -> None:
    executor = HybridDagExecutor(
        callables={
            "extract": lambda: {"items": [1, 2, 3]},
            "double": lambda x: x * 2,
        },
        cerebellum_dir=tmp_path / ".ops" / "cerebellum",
        record_trajectories=False,
    )
    receipt = executor.execute(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "b4-backend-tag",
            "nodes": [
                {"id": "s0", "kind": "det", "depends_on": [], "spec": {"callable": "extract"}},
                {
                    "id": "m0",
                    "kind": "map",
                    "depends_on": ["s0"],
                    "spec": {"callable": "double", "items": [2, 4, 6]},
                },
            ],
        }
    )
    expected_backend = "smartscript_depot" if HAS_SMARTSCRIPT_DEPOT else "fallback"
    assert receipt.status == "ok"
    assert receipt.backend == expected_backend
    assert all(nr.backend == expected_backend for nr in receipt.node_receipts)
    assert receipt.to_dict()["backend"] == expected_backend
    if HAS_SMARTSCRIPT_DEPOT:
        assert receipt.g8_verdict is not None
        assert receipt.g8_verdict["verdict"] == "ALIGNED"
    assert receipt.node_receipts[1].output["items"] == [4, 8, 12]


@pytest.mark.skipif(not HAS_SMARTSCRIPT_DEPOT, reason="optional smartscript-depot not installed")
def test_speculative_race_and_pair_delegate_to_smartscript_depot() -> None:
    race_out = run_speculative_race(
        {
            "primary": lambda _p: {"ok": True, "value": "fast-win", "verdict": "VERIFIED", "confidence": 0.99},
            "backup": lambda _p: {"ok": True, "value": "alt", "verdict": "OK", "confidence": 0.6},
        },
        payload={"q": 1},
        quorum=1,
    )
    assert race_out["ok"] is True
    assert race_out["backend"] == "smartscript_depot"
    assert race_out["winner_id"] == "primary"
    assert race_out["winner_value"] == "fast-win"
    assert len(race_out["sha256_digest"]) == 64

    spec_out = run_speculative_pair(
        lambda _p: {"ok": True, "value": "draft", "verdict": "PASS", "confidence": 0.95},
        lambda _p: {"ok": True, "value": "deep", "verdict": "VERIFIED", "confidence": 0.99},
        payload={"q": 2},
        confidence_threshold=0.85,
    )
    assert spec_out["ok"] is True
    assert spec_out["backend"] == "smartscript_depot"
    assert spec_out["winner_id"] == "fast"
    assert spec_out["winner_value"] == "draft"

    # Also test race/speculate directly via HybridDagExecutor._execute_node
    # (dag.py's ALL_NODE_KINDS is outside this track's owned globs).
    from types import SimpleNamespace

    exec_obj = HybridDagExecutor(
        callables={
            "fast_arm": lambda _ctx: {"ok": True, "value": 42, "verdict": "PASS", "confidence": 0.95},
            "deep_arm": lambda _ctx: {"ok": True, "value": 42, "verdict": "VERIFIED", "confidence": 0.99},
        },
        dry_run=True,
    )
    r_node = SimpleNamespace(id="r1", kind="race", depends_on=(), spec={"arms": ["fast_arm", "deep_arm"]})
    sp_node = SimpleNamespace(id="sp1", kind="speculate", depends_on=("r1",), spec={"fast": "fast_arm", "deep": "deep_arm"})
    r_rec, _ = exec_obj._execute_node(r_node, wave_index=0, context={}, outputs={}, completed_ids=set(), skipped_ids=set())  # type: ignore[arg-type]
    sp_rec, _ = exec_obj._execute_node(sp_node, wave_index=1, context={}, outputs={"r1": r_rec.output}, completed_ids={"r1"}, skipped_ids=set())  # type: ignore[arg-type]
    assert r_rec.status == "ok"
    assert r_rec.output["backend"] == "smartscript_depot"
    assert sp_rec.status == "ok"
    assert sp_rec.output["backend"] == "smartscript_depot"


@pytest.mark.skipif(not HAS_SMARTSCRIPT_DEPOT, reason="optional smartscript-depot not installed")
def test_visualize_factory_and_manifest_executor_delegate() -> None:
    plan = {
        "schema_version": "smartscript.v2",
        "plan_id": "viz-demo",
        "nodes": [
            {"id": "n1", "kind": "det", "depends_on": [], "spec": {"ref": "n1"}},
            {"id": "n2", "kind": "det", "depends_on": ["n1"], "spec": {"ref": "n2"}},
        ],
    }
    ascii_tree = render_dag_ascii(plan)
    mermaid = render_dag_mermaid(plan)
    assert "viz-demo" in ascii_tree
    assert "n1" in ascii_tree and "n2" in ascii_tree
    assert "flowchart LR" in mermaid
    assert "-->" in mermaid

    from smartscript_depot.core.algebra import Invoke

    graph = (Invoke("local", fn=lambda x: int(x["n"]) + 1) >> (Invoke("local", fn=lambda v: v * 2) | Invoke("local", fn=lambda v: v + 10)))
    script_cls = compose_dag_smartscript("b4-composed", graph, version="0.2.2")
    run_rec = script_cls().execute({"n": 5})
    assert run_rec.status == "ok"
    assert run_rec.outputs["value"] == (12, 16)
    assert run_rec.verify_signature() is True

    depot_rec = execute_depot_manifest(plan, context={"hello": "world"})
    assert depot_rec["status"] == "ok"
    assert depot_rec["backend"] == "smartscript_depot"
    assert isinstance(depot_rec["hmac_signature"], str)
    assert len(depot_rec["hmac_signature"]) == 64


def test_graceful_fallback_when_smartscript_depot_unavailable() -> None:
    probe_code = """
import sys
import json

class _BlockDepot:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "smartscript_depot" or fullname.startswith("smartscript_depot."):
            raise ImportError("blocked for fallback test")
        return None

sys.meta_path.insert(0, _BlockDepot())
for mod_name in list(sys.modules):
    if mod_name == "smartscript_depot" or mod_name.startswith("smartscript_depot."):
        del sys.modules[mod_name]

import fractalpus.smartscripts.dag_executor as de

ex = de.HybridDagExecutor(callables={"inc": lambda: {"v": 9}}, dry_run=True)
rec = ex.execute({
    "schema_version": "smartscript.v2",
    "plan_id": "fallback-probe",
    "nodes": [
        {"id": "a", "kind": "det", "depends_on": [], "spec": {"callable": "inc"}},
        {"id": "b", "kind": "map", "depends_on": ["a"], "spec": {"items": [1, 2]}},
    ],
})
out = {
    "has_depot": de.HAS_SMARTSCRIPT_DEPOT,
    "depot_version": de.SMARTSCRIPT_DEPOT_VERSION,
    "status": rec.status,
    "backend": rec.backend,
    "node_backends": [nr.backend for nr in rec.node_receipts],
    "ascii_ok": "fallback-probe" in de.render_dag_ascii({"schema_version": "smartscript.v2", "plan_id": "fallback-probe", "nodes": [{"id": "a", "kind": "det", "depends_on": [], "spec": {"ref": "a"}}]}),
    "mermaid_ok": "flowchart LR" in de.render_dag_mermaid({"schema_version": "smartscript.v2", "plan_id": "fallback-probe", "nodes": [{"id": "a", "kind": "det", "depends_on": [], "spec": {"ref": "a"}}]}),
    "race_backend": de.run_speculative_race({"a": lambda _p: 1})["backend"],
    "pair_backend": de.run_speculative_pair(lambda _p: 1, lambda _p: 2)["backend"],
}
print(json.dumps(out))
"""
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe_code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    data = json.loads(proc.stdout.strip())
    assert data["has_depot"] is False
    assert data["depot_version"] is None
    assert data["status"] == "ok"
    assert data["backend"] == "fallback"
    assert data["node_backends"] == ["fallback", "fallback"]
    assert data["ascii_ok"] is True
    assert data["mermaid_ok"] is True
    assert data["race_backend"] == "fallback"
    assert data["pair_backend"] == "fallback"


def test_public_symbol_parity_and_runtime_facades() -> None:
    expected = (
        DagExecutionError,
        TierBBlockedError,
        BreakerTrippedError,
        NodeExecutionReceipt,
        SmartScriptDagReceipt,
        SubPlaybookCache,
        SubPlaybookComposer,
        SubPlaybookContract,
        SubPlaybookContractError,
        SubPlaybookCycleError,
        SubPlaybookDepthError,
        SubPlaybookError,
        SubPlaybookReceipt,
    )
    assert all(cls is not None for cls in expected)
    assert OPENROUTER_CHAT_COMPLETIONS_URL.startswith("https://")
    for sym in dag_executor.__all__:
        assert hasattr(dag_executor, sym), f"Missing exported symbol: {sym}"

    # Verify backward-compat facades still import cleanly
    import fractalpus.smartscripts.runtime  # noqa: F401
    import fractalpus.smartscripts.subplaybook  # noqa: F401
    import fractalpus.smartscripts.runtime_cells.executor  # noqa: F401
    import fractalpus.smartscripts.runtime_cells.shadow_verifier  # noqa: F401
    import fractalpus.smartscripts.runtime_cells.step_runner  # noqa: F401


def test_cli_verify_live_succeeds() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.smartscripts.dag_executor", "--verify-live"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["backend"] == ("smartscript_depot" if HAS_SMARTSCRIPT_DEPOT else "fallback")
    assert all(payload["checks"].values())
