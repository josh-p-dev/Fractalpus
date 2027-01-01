"""Behavioral tests for WS-1 (#7291) scar-to-gate compiler & 3-gear gates."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from fractalpus.rsi.causal_chain_collector import (
    collect_real_scar_causal_chains,
    link_root_cause_context,
    record_real_causal_chain_receipt,
)
from fractalpus.rsi.causal_memory import BiTemporalCausalGraph, CausalNode
from fractalpus.rsi.friction_gate_synthesizer import (
    build_three_gear_spec,
    compile_scar_to_gate_specs,
    run_gate_checks,
    sanitize_public_text,
    synthesize_pre_merge_gates,
)


def _valid_chain_kwargs(evidence_id: str, root_cause: str) -> dict[str, object]:
    return {
        "evidence_id": evidence_id,
        "normalized_root_cause": root_cause,
        "pre_fix_baseline": {"passed": False, "command": "pytest -q"},
        "disjoint_fix_pr": {
            "pr_number": 7291,
            "commit_sha": "abc1234def",
            "gate_test": "tests/test_ws1_scar_to_gate_compiler.py",
            "files": ["fractalpus/rsi/causal_memory.py"],
        },
        "ci_green": True,
        "post_fix_replay": {"passed": True, "command": "pytest -q"},
        "independent_regression_check": {"passed": True, "verifier": "ws1"},
    }


def test_build_three_gear_spec_models_s0_s1_s2() -> None:
    spec = build_three_gear_spec(check_kind="wheel_import_drift")
    assert spec["schema_version"] == "smartscript.3gear.v1"
    assert spec["s0"]["gear"] == "S0"
    assert spec["s0"]["max_runtime_ms"] <= 2000
    assert spec["s0"]["offline_deterministic"] is True
    assert spec["s1"]["gear"] == "S1"
    assert spec["s1"]["model"] == "jev-1.16.0"
    assert spec["s2"]["gear"] == "S2"
    assert "deepseek-v4.1" in spec["s2"]["model"]


def test_end_to_end_scar_memory_to_3gear_gate_execution(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    graph = BiTemporalCausalGraph(ops_dir)

    base_node = CausalNode(
        node_id="scar-wheel-001",
        kind="scar",
        claim="Forbidden from scripts.helper wheel import drift in fractalpus/pkg/mod.py",
        file_scope=("fractalpus/pkg/mod.py",),
        valid_from_utc="2026-12-01T00:00:00Z",
        valid_until_utc=None,
        recorded_utc="2026-12-01T00:00:00Z",
        supersedes_id=None,
        proven_on_commit="abc123",
        ttl_days=30,
        recurrence_count=1,
        causal_parent_ids=(),
        receipt_sha256="deadbeef",
    )
    graph.record_node(base_node, persist=True)
    # Single occurrence should NOT be promoted
    assert graph.get_recurring_scars(min_recurrence=2, as_of_valid="2026-12-02T00:00:00Z") == []

    # Second occurrence triggers recurrence promotion
    graph.record_node(base_node, persist=True)
    recurring = graph.get_recurring_scars(min_recurrence=2, as_of_valid="2026-12-02T00:00:00Z")
    assert len(recurring) == 1
    assert recurring[0].recurrence_count == 2

    # Compile into idempotent 3-gear gate specs
    gates_a = compile_scar_to_gate_specs(
        recurring, min_recurrence=2, now_utc="2026-12-02T00:00:00Z"
    )
    gates_b = compile_scar_to_gate_specs(
        recurring, min_recurrence=2, now_utc="2026-12-02T00:00:00Z"
    )
    assert [g.gate_id for g in gates_a] == [g.gate_id for g in gates_b]
    assert len(gates_a) == 1
    gate = gates_a[0]
    assert gate.check_kind == "wheel_import_drift"
    assert gate.source_scar_ids == ("scar-wheel-001",)
    assert gate.gear_spec["s0"]["gear"] == "S0"
    assert gate.gear_spec["s1"]["model"] == "jev-1.16.0"
    assert gate.gear_spec["s2"]["gear"] == "S2"

    # Run against failing file
    target_repo = tmp_path / "repo"
    mod_path = target_repo / "fractalpus" / "pkg" / "mod.py"
    mod_path.parent.mkdir(parents=True)
    mod_path.write_text("from scripts.helper import run\n", encoding="utf-8")

    t0 = time.perf_counter()
    fail_report = run_gate_checks(gates_a, target_repo, now_utc="2026-12-02T00:00:00Z")
    elapsed_s = time.perf_counter() - t0
    assert elapsed_s < 2.0
    assert not fail_report.passed
    assert fail_report.failed_gates == 1
    assert fail_report.total_violations == 1

    # Fix file and confirm gate passes
    mod_path.write_text("def run() -> int:\n    return 0\n", encoding="utf-8")
    pass_report = run_gate_checks(gates_a, target_repo, now_utc="2026-12-02T00:00:00Z")
    assert pass_report.passed
    assert pass_report.total_violations == 0


def test_synthesize_pre_merge_gates_dry_run_and_bucket_a_hygiene(tmp_path: Path) -> None:
    log_file = tmp_path / "graveyard.jsonl"
    fake_win_path = "C:" + "\\Users\\" + "someone" + "\\proj\\a.py"
    entries = [
        {"message": f"NUL byte corruption in {fake_win_path}", "mast_tag": "ci_failure"},
        {"message": f"NUL byte corruption in {fake_win_path}", "mast_tag": "ci_failure"},
    ]
    log_file.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    payload = synthesize_pre_merge_gates(
        [log_file],
        min_occurrences=2,
        now_utc="2026-12-02T00:00:00Z",
        dry_run=True,
    )
    assert payload["dry_run"] is True
    assert payload["synthesized_count"] == 1
    gate_dict = payload["gates"][0]
    assert gate_dict["gear_spec"]["s1"]["model"] == "jev-1.16.0"
    assert "someone" not in json.dumps(payload)
    assert sanitize_public_text(fake_win_path).startswith("<USER_HOME>")


def test_causal_chain_collector_link_and_fail_closed(tmp_path: Path) -> None:
    record = record_real_causal_chain_receipt(
        tmp_path,
        **_valid_chain_kwargs("ev-1", "Missing Blood effect wiring in hook"),
    )
    enriched = link_root_cause_context(record, repo_root=tmp_path)
    assert enriched["repo_label"] == tmp_path.name
    assert enriched["missing_blood_effect"] is True
    assert "missing blood effect" in enriched["failure_signature"]

    with pytest.raises(ValueError, match="rejected"):
        record_real_causal_chain_receipt(
            tmp_path,
            synthetic=True,
            **_valid_chain_kwargs("ev-synth", "synthetic test scar"),
        )

    collected = collect_real_scar_causal_chains(tmp_path)
    assert len(collected["scars"]) == 1
    assert collected["scars"][0]["evidence_id"] == "ev-1"
