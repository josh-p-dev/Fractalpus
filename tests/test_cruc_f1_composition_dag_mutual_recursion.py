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


def _seed_live_4_node_9_cycle_dir(comp_dir: Path) -> Path:
    """Seed the exact K4 (4-node, 12-edge, 9-cycle) topology observed live on Windows."""
    health_path = _write_json(comp_dir / "health.json", {"status": "ok"})
    edges = [
        ("meta-ci-unblock-to-merge-closeout-caf5f47a", ["ci-unblock", "merge-closeout"], 3),
        ("meta-ci-unblock-to-retire-and-prune-e8d9b0e7", ["ci-unblock", "retire-and-prune"], 9),
        ("meta-ci-unblock-to-worktree-forge-bb49b8e5", ["ci-unblock", "worktree-forge"], 2),
        ("meta-merge-closeout-to-ci-unblock-852b6362", ["merge-closeout", "ci-unblock"], 4),
        ("meta-merge-closeout-to-retire-and-prune-240c5e0e", ["merge-closeout", "retire-and-prune"], 34),
        ("meta-merge-closeout-to-worktree-forge-c209f8ff", ["merge-closeout", "worktree-forge"], 8),
        ("meta-retire-and-prune-to-ci-unblock-7ba29cfa", ["retire-and-prune", "ci-unblock"], 5),
        ("meta-retire-and-prune-to-merge-closeout-73b473cd", ["retire-and-prune", "merge-closeout"], 32),
        ("meta-retire-and-prune-to-worktree-forge-e848e54e", ["retire-and-prune", "worktree-forge"], 389),
        ("meta-worktree-forge-to-ci-unblock-df45b3e8", ["worktree-forge", "ci-unblock"], 5),
        ("meta-worktree-forge-to-merge-closeout-1e471837", ["worktree-forge", "merge-closeout"], 11),
        ("meta-worktree-forge-to-retire-and-prune-908e2cab", ["worktree-forge", "retire-and-prune"], 385),
        # Acyclic companion manifests that must be preserved intact.
        ("meta-downstream-feedback-to-worktree-forge-65e6a30b", ["downstream-feedback", "worktree-forge"], 2),
        ("meta-pre-pr-verify-to-worktree-forge-0477e60c", ["pre-pr-verify", "worktree-forge"], 2),
    ]
    for slug, chain, occ in edges:
        _write_json(comp_dir / f"{slug}.smartscript.json", _meta_comp(slug, chain, occ))
    return health_path


def test_auto_composer_write_guard_and_reconcile_break_all_9_cycles(tmp_path: Path) -> None:
    """Reproduce live 4-node / 9-cycle K4 topology and verify auto_composer wiring."""
    from fractalpus.smartscripts import auto_composer

    _seed_healthy_ops(tmp_path)
    store_dir = tmp_path / ".ops" / "smartscripts"
    comp_dir = store_dir / "compositions"
    health_path = _seed_live_4_node_9_cycle_dir(comp_dir)

    # Confirm exact live 9-cycle K4 failure before reconciliation.
    before = evaluate_compounding_vitality(tmp_path, strict=True)
    l1_before = before["loops"]["smartscript_adoption"]
    assert l1_before["healthy"] is False
    assert before["exit_code"] == 1
    assert any(c.startswith("cycle:") for c in l1_before["composition_cycles"])
    assert any(c.startswith("mutual_recursion:") for c in l1_before["composition_cycles"])
    assert "mutual_recursion:retire-and-prune<->worktree-forge" in l1_before["composition_cycles"]

    # Write a valid acyclic smartscript.v2 manifest via auto_composer.crystallize_composition.
    valid_manifest = {
        "schema_version": "smartscript.v2",
        "id": "valid-alpha-beta",
        "name": "valid-alpha-beta",
        "chain": ["alpha", "beta"],
        "steps": [
            {"id": "s1", "pack_id": "alpha", "sub_smartscript": "alpha", "depends_on": []},
            {"id": "s2", "pack_id": "beta", "sub_smartscript": "beta", "depends_on": ["s1"]},
        ],
    }
    saved = auto_composer.crystallize_composition(valid_manifest, "valid-alpha-beta", store_dir=store_dir)
    assert saved.is_file()

    # Loading via auto_composer.load_crystallized_composition triggers wired auto-reconciliation.
    loaded = auto_composer.load_crystallized_composition("valid-alpha-beta", store_dir=store_dir)
    assert loaded["id"] == "valid-alpha-beta"

    # Verify ALL cycles are broken deterministically down to 0, preserving health.json & acyclic files.
    assert detect_composition_cycles(comp_dir) == []
    assert health_path.is_file()
    assert (comp_dir / "meta-downstream-feedback-to-worktree-forge-65e6a30b.smartscript.json").is_file()
    assert (comp_dir / "meta-pre-pr-verify-to-worktree-forge-0477e60c.smartscript.json").is_file()
    quarantined_files = sorted(p.name for p in (comp_dir / QUARANTINE_DIRNAME).glob("*.json"))
    assert quarantined_files
    assert all(not (comp_dir / name).exists() for name in quarantined_files)

    after = evaluate_compounding_vitality(tmp_path, strict=True)
    assert after["loops"]["smartscript_adoption"]["composition_cycles"] == []
    assert after["healthy"] is True
    assert after["exit_code"] == 0

    # Strict DAG write guard on auto_composer.crystallize_composition rejects any new 2-node cycle.
    cyclic_manifest = {
        "schema_version": "smartscript.v2",
        "id": "beta-alpha",
        "name": "beta-alpha",
        "chain": ["beta", "alpha"],
        "steps": [
            {"id": "s1", "pack_id": "beta", "sub_smartscript": "beta", "depends_on": []},
            {"id": "s2", "pack_id": "alpha", "sub_smartscript": "alpha", "depends_on": ["s1"]},
        ],
    }
    with pytest.raises(CompositionCycleError) as exc_info:
        auto_composer.crystallize_composition(cyclic_manifest, "beta-alpha", store_dir=store_dir)
    assert "mutual_recursion:alpha<->beta" in exc_info.value.cycles
    assert not (comp_dir / "beta-alpha.smartscript.json").exists()


def test_compounding_vitality_probe_cli_reconcile_breaks_all_9_cycles(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify compounding_vitality_probe --reconcile --strict breaks all 9 cycles to 0."""
    from fractalpus.organ_probes.compounding_vitality_probe import main

    _seed_healthy_ops(tmp_path)
    comp_dir = tmp_path / ".ops" / "smartscripts" / "compositions"
    _seed_live_4_node_9_cycle_dir(comp_dir)

    # Without --reconcile, --strict remains read-only and fails with cycles.
    rc_before = main(["--repo-root", str(tmp_path), "--strict", "--json"])
    before_payload = json.loads(capsys.readouterr().out)
    assert rc_before == 1
    cycles_before = before_payload["loops"]["smartscript_adoption"]["composition_cycles"]
    assert any(c.startswith("cycle:") for c in cycles_before)
    assert any(c.startswith("mutual_recursion:") for c in cycles_before)

    # With --reconcile, all cycles are deterministically quarantined and probe exits 0.
    rc_after = main(["--repo-root", str(tmp_path), "--reconcile", "--strict", "--json"])
    after_payload = json.loads(capsys.readouterr().out)
    assert rc_after == 0
    l1_after = after_payload["loops"]["smartscript_adoption"]
    assert l1_after["composition_cycles"] == []
    assert l1_after["healthy"] is True
    recon = l1_after["composition_reconciliation"]
    assert recon["ok"] is True
    assert recon["cycles_before"] == len(cycles_before)
    assert recon["cycles_after"] == 0
    assert recon["quarantined"]
    assert sorted(p.name for p in (comp_dir / QUARANTINE_DIRNAME).glob("*.json")) == sorted(recon["quarantined"])
