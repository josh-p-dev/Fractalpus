"""Behavioral tests for SmartScript v2 DAG executor and safe store GC (#6106)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from fractalpus.smartscripts import dag_executor, store_gc
from fractalpus.smartscripts.dag import DagNode, DagPlan, DagValidationError


def _make_plan(nodes: list[DagNode], plan_id: str = "test-plan") -> DagPlan:
    return DagPlan(plan_id=plan_id, nodes=tuple(nodes), topo_order=tuple(n.id for n in nodes))


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# DAG Executor: compute_execution_waves, cycles, missing deps, duplicates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("force_fallback", [False, True])
def test_compute_execution_waves_empty_and_diamond(monkeypatch: pytest.MonkeyPatch, force_fallback: bool) -> None:
    if force_fallback:
        monkeypatch.setattr(dag_executor, "HAS_SMARTSCRIPT_DEPOT", False)

    assert dag_executor.compute_execution_waves(_make_plan([])) == []

    diamond = _make_plan(
        [
            DagNode(id="root", kind="det", spec={"command": "true"}, depends_on=()),
            DagNode(id="left", kind="det", spec={"command": "true"}, depends_on=("root",)),
            DagNode(id="right", kind="det", spec={"command": "true"}, depends_on=("root",)),
            DagNode(id="join", kind="det", spec={"command": "true"}, depends_on=("left", "right")),
        ]
    )
    waves = dag_executor.compute_execution_waves(diamond)
    assert [[n.id for n in w] for w in waves] == [["root"], ["left", "right"], ["join"]]


@pytest.mark.parametrize("force_fallback", [False, True])
def test_compute_execution_waves_rejects_self_loop(monkeypatch: pytest.MonkeyPatch, force_fallback: bool) -> None:
    if force_fallback:
        monkeypatch.setattr(dag_executor, "HAS_SMARTSCRIPT_DEPOT", False)

    plan = _make_plan([DagNode(id="a", kind="det", spec={"command": "true"}, depends_on=("a",))])
    with pytest.raises(DagValidationError):
        dag_executor.compute_execution_waves(plan)


@pytest.mark.parametrize("force_fallback", [False, True])
def test_compute_execution_waves_rejects_two_node_cycle(monkeypatch: pytest.MonkeyPatch, force_fallback: bool) -> None:
    if force_fallback:
        monkeypatch.setattr(dag_executor, "HAS_SMARTSCRIPT_DEPOT", False)

    plan = _make_plan(
        [
            DagNode(id="a", kind="det", spec={"command": "true"}, depends_on=("b",)),
            DagNode(id="b", kind="det", spec={"command": "true"}, depends_on=("a",)),
        ]
    )
    with pytest.raises(DagValidationError):
        dag_executor.compute_execution_waves(plan)


@pytest.mark.parametrize("force_fallback", [False, True])
def test_compute_execution_waves_rejects_three_node_cycle(monkeypatch: pytest.MonkeyPatch, force_fallback: bool) -> None:
    if force_fallback:
        monkeypatch.setattr(dag_executor, "HAS_SMARTSCRIPT_DEPOT", False)

    plan = _make_plan(
        [
            DagNode(id="a", kind="det", spec={"command": "true"}, depends_on=("c",)),
            DagNode(id="b", kind="det", spec={"command": "true"}, depends_on=("a",)),
            DagNode(id="c", kind="det", spec={"command": "true"}, depends_on=("b",)),
        ]
    )
    with pytest.raises(DagValidationError):
        dag_executor.compute_execution_waves(plan)


@pytest.mark.parametrize("force_fallback", [False, True])
def test_compute_execution_waves_rejects_missing_dep(monkeypatch: pytest.MonkeyPatch, force_fallback: bool) -> None:
    if force_fallback:
        monkeypatch.setattr(dag_executor, "HAS_SMARTSCRIPT_DEPOT", False)

    plan = _make_plan([DagNode(id="a", kind="det", spec={"command": "true"}, depends_on=("ghost",))])
    with pytest.raises(DagValidationError):
        dag_executor.compute_execution_waves(plan)


@pytest.mark.parametrize("force_fallback", [False, True])
def test_compute_execution_waves_rejects_duplicate_node_id(monkeypatch: pytest.MonkeyPatch, force_fallback: bool) -> None:
    if force_fallback:
        monkeypatch.setattr(dag_executor, "HAS_SMARTSCRIPT_DEPOT", False)

    plan = _make_plan(
        [
            DagNode(id="dup", kind="det", spec={"command": "true"}, depends_on=()),
            DagNode(id="dup", kind="det", spec={"command": "true"}, depends_on=()),
        ]
    )
    with pytest.raises(DagValidationError, match="Duplicate node id"):
        dag_executor.compute_execution_waves(plan)


def test_call_graph_cycles_and_acyclic_depth() -> None:
    diamond_edges = {"root": ["left", "right"], "left": ["join"], "right": ["join"], "join": []}
    assert dag_executor.detect_call_graph_cycles(diamond_edges) == []
    assert dag_executor.compute_acyclic_depth("root", diamond_edges) == 2

    cyclic_edges = {"a": ["b"], "b": ["c"], "c": ["a"]}
    cycles = dag_executor.detect_call_graph_cycles(cyclic_edges)
    assert cycles == [("a", "b", "c", "a")]
    with pytest.raises(dag_executor.SubPlaybookCycleError):
        dag_executor.compute_acyclic_depth("a", cyclic_edges)


# ---------------------------------------------------------------------------
# Store GC: protection, eviction, dry_run, fail-closed on corrupt metadata
# ---------------------------------------------------------------------------


def test_store_gc_preserves_live_pinned_receipted_and_evicts_noise_and_expired(tmp_path: Path) -> None:
    store = tmp_path / "smartscripts"

    # Curated live skill (non-jit)
    live_dir = store / "curated-live-skill"
    _write_json(live_dir / "v1.manifest.json", {"skill_id": "curated-live-skill", "version": 1, "steps": []})

    # Pinned jit noise-named skill (must be preserved)
    pinned_dir = store / "jit-set-location-abc123"
    _write_json(pinned_dir / "v1.manifest.json", {"skill_id": pinned_dir.name, "version": 1, "pinned": True})

    # Receipted jit skill (must be preserved)
    receipted_dir = store / "jit-write-host-def456"
    _write_json(receipted_dir / "v1.manifest.json", {"skill_id": receipted_dir.name, "version": 1})
    _write_json(receipted_dir / "receipt.json", {"ok": True})

    # Unprotected noise skill (must be evicted)
    noise_dir = store / "jit-set-location-deadbe"
    _write_json(noise_dir / "v1.manifest.json", {"skill_id": noise_dir.name, "version": 1})

    # Expired ephemeral skill (must be evicted)
    expired_dir = store / "jit-old-helper-123456"
    _write_json(
        expired_dir / "v1.manifest.json",
        {
            "skill_id": expired_dir.name,
            "version": 1,
            "provenance": "ephemeral",
            "verified_run_count": 0,
            "compiled_at_utc": "2020-01-01T00:00:00Z",
        },
    )
    old_ts = time.time() - (60 * 86400)
    os.utime(expired_dir, (old_ts, old_ts))

    # Dry run must make zero mutations
    dry_report = store_gc.run_store_gc(store, ttl_days=14, dry_run=True, repair_hashes=False, rebuild_index=False)
    assert dry_report["ok"] is True
    assert dry_report["dry_run"] is True
    assert noise_dir.exists()
    assert expired_dir.exists()
    assert {item["skill_id"] for item in dry_report["noise_removed"]} == {noise_dir.name}
    assert {item["skill_id"] for item in dry_report["ttl_removed"]} == {expired_dir.name}

    # Live run evicts only noise and expired
    live_report = store_gc.run_store_gc(store, ttl_days=14, dry_run=False, repair_hashes=False, rebuild_index=False)
    assert live_report["ok"] is True
    assert live_dir.exists()
    assert pinned_dir.exists()
    assert receipted_dir.exists()
    assert not noise_dir.exists()
    assert not expired_dir.exists()


def test_store_gc_fails_closed_on_corrupt_active_json(tmp_path: Path) -> None:
    store = tmp_path / "smartscripts"
    entry = store / "jit-set-location-badact"
    entry.mkdir(parents=True)
    (entry / "active.json").write_text("{not valid json", encoding="utf-8")
    _write_json(entry / "v1.manifest.json", {"skill_id": entry.name, "version": 1})

    report = store_gc.run_store_gc(store, ttl_days=0, dry_run=False, repair_hashes=False, rebuild_index=False)
    assert report["ok"] is False
    assert entry.exists(), "Corrupt active.json must fail closed and preserve directory"
    assert report["noise_removed"] == []
    assert report["ttl_removed"] == []
    assert any(err.get("reason") == "fail_closed_unreadable_metadata" for err in report["errors"])


def test_store_gc_fails_closed_on_corrupt_manifest_json(tmp_path: Path) -> None:
    store = tmp_path / "smartscripts"
    entry = store / "jit-write-host-badman"
    entry.mkdir(parents=True)
    (entry / "v1.manifest.json").write_text("[1, 2, 3]", encoding="utf-8")

    report = store_gc.run_store_gc(store, ttl_days=0, dry_run=False, repair_hashes=False, rebuild_index=False)
    assert report["ok"] is False
    assert entry.exists(), "Non-object/corrupt manifest must fail closed and preserve directory"
    assert report["noise_removed"] == []
    assert report["ttl_removed"] == []
    assert any(err.get("reason") == "fail_closed_unreadable_metadata" for err in report["errors"])


def test_store_gc_reports_corrupt_capability_index_on_dry_run(tmp_path: Path) -> None:
    store = tmp_path / "smartscripts"
    store.mkdir(parents=True)
    index_path = store / "capability_index.json"
    index_path.write_text("{corrupt", encoding="utf-8")

    report = store_gc.run_store_gc(store, dry_run=True, repair_hashes=False, rebuild_index=True)
    assert report["ok"] is False
    assert index_path.read_text(encoding="utf-8") == "{corrupt"
    assert any(err.get("reason") == "fail_closed_corrupt_index" for err in report["errors"])
