"""CRUC-F1 (#10078): Strict SmartScript composition DAG hygiene & mutual recursion tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.organ_probes.compounding_vitality_probe import (
    _seed_healthy_ops,
    evaluate_compounding_vitality,
)
from fractalpus.smartscripts.composition_dag_hygiene import (
    QUARANTINE_DIRNAME,
    CompositionCycleError,
    assert_composition_acyclic,
    detect_composition_cycles,
    persist_composition_manifest,
    reconcile_compositions_dir,
)


def _write_json(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _meta_comp(slug: str, chain: list[str], occurrences: int) -> dict:
    return {
        "schema_version": "smartscript.v2",
        "kind": "meta_composition",
        "slug": slug,
        "chain": chain,
        "occurrences": occurrences,
        "steps": [
            {
                "step_id": f"s0_child_{idx + 1}",
                "step_kind": "sub_smartscript",
                "sub_smartscript": name,
                "tier": "S0",
            }
            for idx, name in enumerate(chain)
        ],
    }


def test_reconcile_breaks_retire_and_prune_worktree_forge_mutual_recursion(tmp_path: Path) -> None:
    """Reproduce live v5.21.86 mutual recursion and verify strict DAG reconciliation."""
    _seed_healthy_ops(tmp_path)
    comp_dir = tmp_path / ".ops" / "smartscripts" / "compositions"

    # Mirror live occurrence counts where retire-and-prune -> worktree-forge slightly leads.
    _write_json(
        comp_dir / "meta-retire-and-prune-to-worktree-forge-e848e54e.smartscript.json",
        _meta_comp("meta-retire-and-prune-to-worktree-forge-e848e54e", ["retire-and-prune", "worktree-forge"], 389),
    )
    _write_json(
        comp_dir / "meta-worktree-forge-to-retire-and-prune-908e2cab.smartscript.json",
        _meta_comp("meta-worktree-forge-to-retire-and-prune-908e2cab", ["worktree-forge", "retire-and-prune"], 385),
    )

    before = evaluate_compounding_vitality(tmp_path, strict=True)
    l1_before = before["loops"]["smartscript_adoption"]
    assert l1_before["healthy"] is False
    assert "mutual_recursion:retire-and-prune<->worktree-forge" in l1_before["composition_cycles"]
    assert "smartscript_adoption:mutual_recursion:retire-and-prune<->worktree-forge" in before["violations"]

    remediation = l1_before["composition_remediation"]
    assert remediation["required"] is True
    assert remediation["cycle_count"] == 1
    assert remediation["action"] == "reconcile_compositions_dir"
    assert "reconcile_compositions_dir" in remediation["command"]
    assert "Remediation (DAG cycles=1):" in before["scorecard_text"]

    # Preferred direction keeps worktree-forge -> retire-and-prune strictly acyclic.
    rec = reconcile_compositions_dir(
        comp_dir,
        preferred_edges=[("worktree-forge", "retire-and-prune")],
    )
    assert rec["ok"] is True
    assert rec["cycles_before"] == 1
    assert rec["cycles_after"] == 0
    assert rec["quarantined"] == ["meta-retire-and-prune-to-worktree-forge-e848e54e.smartscript.json"]
    assert rec["preserved"] == ["meta-worktree-forge-to-retire-and-prune-908e2cab.smartscript.json"]
    assert rec["pruned_edges"] == ["retire-and-prune->worktree-forge"]
    assert Path(rec["quarantine_dir"]) == comp_dir / QUARANTINE_DIRNAME
    assert (comp_dir / QUARANTINE_DIRNAME / "meta-retire-and-prune-to-worktree-forge-e848e54e.smartscript.json").is_file()
    assert (comp_dir / "meta-worktree-forge-to-retire-and-prune-908e2cab.smartscript.json").is_file()

    # Re-running reconciliation is an idempotent no-op.
    rec_second = reconcile_compositions_dir(comp_dir)
    assert rec_second["ok"] is True
    assert rec_second["idempotent_noop"] is True
    assert rec_second["cycles_after"] == 0

    after = evaluate_compounding_vitality(tmp_path, strict=True)
    l1_after = after["loops"]["smartscript_adoption"]
    assert l1_after["composition_cycles"] == []
    assert l1_after["composition_remediation"]["required"] is False
    assert l1_after["composition_remediation"]["cycle_count"] == 0
    assert l1_after["healthy"] is True
    assert after["healthy"] is True
    assert after["exit_code"] == 0


def test_persist_composition_manifest_fails_closed_on_2_node_n_node_and_self_cycles(
    tmp_path: Path,
) -> None:
    """Persisting any manifest that introduces a self, 2-node, or N-node cycle fails closed."""
    comp_dir = tmp_path / ".ops" / "smartscripts" / "compositions"

    # Seed valid acyclic chain: worktree-forge -> retire-and-prune -> ci-unblock.
    p1 = persist_composition_manifest(
        comp_dir,
        "meta-worktree-forge-to-retire-and-prune.smartscript.json",
        _meta_comp("meta-worktree-forge-to-retire-and-prune", ["worktree-forge", "retire-and-prune"], 1),
    )
    p2 = persist_composition_manifest(
        comp_dir,
        "meta-retire-and-prune-to-ci-unblock.smartscript.json",
        _meta_comp("meta-retire-and-prune-to-ci-unblock", ["retire-and-prune", "ci-unblock"], 1),
    )
    assert p1.is_file()
    assert p2.is_file()

    # 1. Reject 2-node reverse edge (retire-and-prune -> worktree-forge).
    reverse_name = "meta-retire-and-prune-to-worktree-forge.smartscript.json"
    with pytest.raises(CompositionCycleError) as exc_2:
        persist_composition_manifest(
            comp_dir,
            reverse_name,
            _meta_comp("meta-retire-and-prune-to-worktree-forge", ["retire-and-prune", "worktree-forge"], 1),
        )
    assert "mutual_recursion:retire-and-prune<->worktree-forge" in exc_2.value.cycles
    assert not (comp_dir / reverse_name).exists()

    # 2. Reject 3-node cycle (ci-unblock -> worktree-forge).
    tri_name = "meta-ci-unblock-to-worktree-forge.smartscript.json"
    with pytest.raises(CompositionCycleError) as exc_3:
        persist_composition_manifest(
            comp_dir,
            tri_name,
            _meta_comp("meta-ci-unblock-to-worktree-forge", ["ci-unblock", "worktree-forge"], 1),
        )
    assert any(c.startswith("cycle:") for c in exc_3.value.cycles)
    assert not (comp_dir / tri_name).exists()

    # 3. Reject self-loop (ci-unblock -> ci-unblock).
    self_name = "meta-self-loop.smartscript.json"
    with pytest.raises(CompositionCycleError) as exc_self:
        persist_composition_manifest(
            comp_dir,
            self_name,
            {"slug": "meta-self-loop", "source": "ci-unblock", "target": "ci-unblock"},
        )
    assert "self_cycle:ci-unblock->ci-unblock" in exc_self.value.cycles
    assert not (comp_dir / self_name).exists()

    # 4. Reject internal cycle inside a single candidate manifest.
    internal_name = "meta-internal-cycle.smartscript.json"
    with pytest.raises(CompositionCycleError) as exc_internal:
        assert_composition_acyclic(
            comp_dir,
            {"edges": [{"source": "alpha", "target": "beta"}, {"source": "beta", "target": "alpha"}]},
        )
    assert "mutual_recursion:alpha<->beta" in exc_internal.value.cycles
    assert not (comp_dir / internal_name).exists()

    # Existing valid DAG remains intact with zero leftover temp files.
    assert detect_composition_cycles(comp_dir) == []
    assert list(comp_dir.glob("*.tmp")) == []


def test_vitality_probe_detects_external_legacy_edge_cycle_and_ignores_quarantined(
    tmp_path: Path,
) -> None:
    """Probe shares DAG hygiene edge parsing across legacy/edges formats and respects quarantine flag."""
    _seed_healthy_ops(tmp_path)
    comp_dir = tmp_path / ".ops" / "smartscripts" / "compositions"

    _write_json(
        comp_dir / "meta-worktree-forge-to-retire-and-prune.json",
        {"source": "worktree-forge", "target": "retire-and-prune"},
    )
    injected = _write_json(
        comp_dir / "meta-external-reverse.json",
        {"edges": [{"from_node": "retire-and-prune", "to_node": "worktree-forge"}]},
    )

    report = evaluate_compounding_vitality(tmp_path, strict=True)
    l1 = report["loops"]["smartscript_adoption"]
    assert l1["healthy"] is False
    assert "mutual_recursion:retire-and-prune<->worktree-forge" in l1["composition_cycles"]
    assert l1["composition_remediation"]["required"] is True

    # Marking the injected manifest quarantined clears the probe violation.
    _write_json(
        injected,
        {"quarantined": True, "edges": [{"from_node": "retire-and-prune", "to_node": "worktree-forge"}]},
    )
    cleared = evaluate_compounding_vitality(tmp_path, strict=True)
    assert cleared["loops"]["smartscript_adoption"]["composition_cycles"] == []
    assert cleared["loops"]["smartscript_adoption"]["composition_remediation"]["required"] is False
    assert cleared["healthy"] is True
