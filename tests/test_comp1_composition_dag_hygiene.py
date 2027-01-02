"""Tests for COMP-1 (#9921): SmartScript composition DAG acyclicity & reconciliation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.organ_probes.compounding_vitality_probe import (
    _seed_healthy_ops,
    evaluate_compounding_vitality,
)
from fractalpus.smartscripts.auto_composer import crystallize_composition
from fractalpus.smartscripts.cerebellum_cells.compiler.auto_compiler import (
    _check_sequence_cycle_free,
)
from fractalpus.smartscripts.composition_dag_hygiene import (
    QUARANTINE_DIRNAME,
    detect_composition_cycles,
    extract_directed_edges,
    reconcile_compositions_dir,
    would_introduce_cycle,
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


def test_reconcile_live_shaped_mutual_recursion_and_preserves_health_and_acyclic(
    tmp_path: Path,
) -> None:
    comp_dir = tmp_path / ".ops" / "smartscripts" / "compositions"
    health_payload = {"status": "ok", "checked_at": "2027-01-01T00:00:00Z"}
    health_path = _write_json(comp_dir / "health.json", health_payload)

    _write_json(
        comp_dir / "meta-downstream-feedback-to-worktree-forge.smartscript.json",
        _meta_comp("meta-downstream-feedback-to-worktree-forge", ["downstream-feedback", "worktree-forge"], 2),
    )
    _write_json(
        comp_dir / "meta-worktree-forge-to-downstream-feedback.smartscript.json",
        _meta_comp("meta-worktree-forge-to-downstream-feedback", ["worktree-forge", "downstream-feedback"], 2),
    )
    _write_json(
        comp_dir / "meta-retire-and-prune-to-worktree-forge.smartscript.json",
        _meta_comp("meta-retire-and-prune-to-worktree-forge", ["retire-and-prune", "worktree-forge"], 11),
    )
    _write_json(
        comp_dir / "meta-worktree-forge-to-retire-and-prune.smartscript.json",
        _meta_comp("meta-worktree-forge-to-retire-and-prune", ["worktree-forge", "retire-and-prune"], 10),
    )
    acyclic_path = _write_json(
        comp_dir / "meta-alpha-to-beta.smartscript.json",
        _meta_comp("meta-alpha-to-beta", ["alpha", "beta"], 1),
    )

    before = detect_composition_cycles(comp_dir)
    assert before == [
        "mutual_recursion:downstream-feedback<->worktree-forge",
        "mutual_recursion:retire-and-prune<->worktree-forge",
    ]

    result = reconcile_compositions_dir(comp_dir)
    assert result["ok"] is True
    assert result["cycles_before"] == 2
    assert result["cycles_after"] == 0
    assert result["idempotent_noop"] is False
    assert set(result["quarantined"]) == {
        "meta-worktree-forge-to-downstream-feedback.smartscript.json",
        "meta-worktree-forge-to-retire-and-prune.smartscript.json",
    }

    # Higher occurrence and canonical tie-break edges preserved.
    assert (comp_dir / "meta-downstream-feedback-to-worktree-forge.smartscript.json").is_file()
    assert (comp_dir / "meta-retire-and-prune-to-worktree-forge.smartscript.json").is_file()
    assert acyclic_path.is_file()
    assert json.loads(health_path.read_text(encoding="utf-8")) == health_payload

    # Quarantined files moved intact under _quarantine/.
    for name in result["quarantined"]:
        assert not (comp_dir / name).exists()
        assert (comp_dir / QUARANTINE_DIRNAME / name).is_file()

    assert detect_composition_cycles(comp_dir) == []


def test_reconcile_is_idempotent(tmp_path: Path) -> None:
    comp_dir = tmp_path / "compositions"
    _write_json(
        comp_dir / "a-to-b.json",
        _meta_comp("a-to-b", ["skill-a", "skill-b"], 5),
    )
    _write_json(
        comp_dir / "b-to-a.json",
        _meta_comp("b-to-a", ["skill-b", "skill-a"], 3),
    )

    first = reconcile_compositions_dir(comp_dir)
    assert first["cycles_before"] == 1
    assert first["cycles_after"] == 0
    assert first["quarantined"] == ["b-to-a.json"]

    second = reconcile_compositions_dir(comp_dir)
    assert second["ok"] is True
    assert second["cycles_before"] == 0
    assert second["cycles_after"] == 0
    assert second["quarantined"] == []
    assert second["idempotent_noop"] is True


def test_extract_directed_edges_all_formats() -> None:
    assert extract_directed_edges({"chain": ["a", "b", "c"]}) == [("a", "b"), ("b", "c")]
    assert extract_directed_edges(
        {
            "steps": [
                {"sub_smartscript": "s1"},
                {"smartscript": "s2"},
                {"sub_smartscript": "s3"},
            ]
        }
    ) == [("s1", "s2"), ("s2", "s3")]
    assert extract_directed_edges({"source": "x", "target": "y"}) == [("x", "y")]
    assert extract_directed_edges({"from": "p", "to": "q"}) == [("p", "q")]
    assert extract_directed_edges(
        {"edges": [{"from_node": "__input__", "to_node": "a"}, {"from_node": "a", "to_node": "b"}]}
    ) == [("a", "b")]


def test_auto_compiler_rejects_mutual_and_three_node_cycles(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    comp_dir = store_dir / "compositions"

    # Existing chain a -> b -> c (and steps-only x -> y).
    _write_json(comp_dir / "a-to-b.json", {"chain": ["skill-a", "skill-b"]})
    _write_json(
        comp_dir / "b-to-c.json",
        {"steps": [{"sub_smartscript": "skill-b"}, {"sub_smartscript": "skill-c"}]},
    )
    _write_json(comp_dir / "x-to-y.json", {"source": "skill-x", "target": "skill-y"})

    # Self-loop rejected.
    ok, reason = _check_sequence_cycle_free("skill-z", (("skill-z", "--check"),), store_dir)
    assert ok is False
    assert reason == "self_loop_reference:skill-z"

    # Candidate closing a 2-node mutual recursion via legacy source/target rejected.
    ok, reason = _check_sequence_cycle_free("skill-y", (("skill-x",),), store_dir)
    assert ok is False
    assert reason.startswith("composition_cycle:")

    # Candidate closing a 3-node cycle (c -> a) rejected.
    ok, reason = _check_sequence_cycle_free("skill-c", (("skill-a",),), store_dir)
    assert ok is False
    assert reason.startswith("composition_cycle:")

    # Acyclic edge (c -> skill-d) allowed.
    ok, reason = _check_sequence_cycle_free("skill-c", (("skill-d",),), store_dir)
    assert ok is True
    assert reason == "ok"


def test_auto_composer_crystallize_rejects_2_and_3_node_cycles(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    comp_dir = store_dir / "compositions"
    _write_json(comp_dir / "a-to-b.smartscript.json", {"chain": ["pack-a", "pack-b"]})
    _write_json(comp_dir / "b-to-c.smartscript.json", {"chain": ["pack-b", "pack-c"]})

    # 2-node mutual recursion rejected before write.
    mutual_manifest = {
        "schema_version": "smartscript.v2",
        "id": "b-to-a",
        "name": "b-to-a",
        "chain": ["pack-b", "pack-a"],
        "steps": [
            {"id": "s1", "pack_id": "pack-b", "sub_smartscript": "pack-b", "depends_on": []},
            {"id": "s2", "pack_id": "pack-a", "sub_smartscript": "pack-a", "depends_on": ["s1"]},
        ],
    }
    with pytest.raises(ValueError, match="would introduce cycle"):
        crystallize_composition(mutual_manifest, "b-to-a", store_dir=store_dir)
    assert not (comp_dir / "b-to-a.smartscript.json").exists()

    # 3-node cycle (c -> a) rejected before write.
    tri_manifest = {
        "schema_version": "smartscript.v2",
        "id": "c-to-a",
        "name": "c-to-a",
        "chain": ["pack-c", "pack-a"],
        "steps": [
            {"id": "s1", "pack_id": "pack-c", "sub_smartscript": "pack-c", "depends_on": []},
            {"id": "s2", "pack_id": "pack-a", "sub_smartscript": "pack-a", "depends_on": ["s1"]},
        ],
    }
    with pytest.raises(ValueError, match="would introduce cycle"):
        crystallize_composition(tri_manifest, "c-to-a", store_dir=store_dir)
    assert not (comp_dir / "c-to-a.smartscript.json").exists()

    # Acyclic composition (c -> d) succeeds and writes to disk.
    acyclic_manifest = {
        "schema_version": "smartscript.v2",
        "id": "c-to-d",
        "name": "c-to-d",
        "chain": ["pack-c", "pack-d"],
        "steps": [
            {"id": "s1", "pack_id": "pack-c", "sub_smartscript": "pack-c", "depends_on": []},
            {"id": "s2", "pack_id": "pack-d", "sub_smartscript": "pack-d", "depends_on": ["s1"]},
        ],
    }
    out_path = crystallize_composition(acyclic_manifest, "c-to-d", store_dir=store_dir)
    assert out_path.is_file()
    has_cycle, _ = would_introduce_cycle(
        comp_dir,
        acyclic_manifest,
        exclude_filename="c-to-d.smartscript.json",
    )
    assert has_cycle is False


def test_compounding_vitality_probe_loop1_zero_cycles_after_reconcile(tmp_path: Path) -> None:
    _seed_healthy_ops(tmp_path)
    comp_dir = tmp_path / ".ops" / "smartscripts" / "compositions"
    _write_json(
        comp_dir / "meta-downstream-feedback-to-worktree-forge.smartscript.json",
        _meta_comp("meta-downstream-feedback-to-worktree-forge", ["downstream-feedback", "worktree-forge"], 2),
    )
    _write_json(
        comp_dir / "meta-worktree-forge-to-downstream-feedback.smartscript.json",
        _meta_comp("meta-worktree-forge-to-downstream-feedback", ["worktree-forge", "downstream-feedback"], 2),
    )
    _write_json(
        comp_dir / "meta-retire-and-prune-to-worktree-forge.smartscript.json",
        _meta_comp("meta-retire-and-prune-to-worktree-forge", ["retire-and-prune", "worktree-forge"], 11),
    )
    _write_json(
        comp_dir / "meta-worktree-forge-to-retire-and-prune.smartscript.json",
        _meta_comp("meta-worktree-forge-to-retire-and-prune", ["worktree-forge", "retire-and-prune"], 10),
    )

    before_report = evaluate_compounding_vitality(tmp_path, strict=True)
    assert before_report["loops"]["smartscript_adoption"]["healthy"] is False
    assert len(before_report["loops"]["smartscript_adoption"]["composition_cycles"]) == 2

    reconcile_compositions_dir(comp_dir)

    after_report = evaluate_compounding_vitality(tmp_path, strict=True)
    loop1 = after_report["loops"]["smartscript_adoption"]
    assert loop1["composition_cycles"] == []
    assert loop1["violations"] == []
    assert loop1["healthy"] is True
    assert after_report["healthy"] is True
    assert after_report["exit_code"] == 0
