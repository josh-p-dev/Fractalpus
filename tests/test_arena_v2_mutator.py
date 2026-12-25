"""Behavioral tests for fractalpus.arena_v2.procedural_mutator."""

from __future__ import annotations

import ast
from html.parser import HTMLParser
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.arena_v2.procedural_mutator import (
    BUG_KINDS,
    ContaminationAuditor,
    MutatedHoldoutInstance,
    NoveltyViolationError,
    derive_release_seed,
    generate_bug_topology,
    generate_dom_layout,
    generate_monolith_graph,
    generate_rule_slop_trap,
    materialize_instance,
)


class _ButtonCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.buttons: dict[str, dict[str, str | None]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "button":
            attr_map = dict(attrs)
            btn_id = attr_map.get("id")
            if btn_id:
                self.buttons[btn_id] = attr_map


def test_release_seed_determinism_and_separation() -> None:
    s1 = derive_release_seed("rel-alpha", salt="suite-a", task_index=0)
    s2 = derive_release_seed("rel-alpha", salt="suite-a", task_index=0)
    s3 = derive_release_seed("rel-beta", salt="suite-a", task_index=0)
    s4 = derive_release_seed("rel-alpha", salt="suite-a", task_index=1)

    assert s1 == s2
    assert s1 != s3
    assert s1 != s4
    assert isinstance(s1, int) and s1 >= 0


@pytest.mark.parametrize("bug_kind", BUG_KINDS)
def test_bug_topology_oracle_fails_on_bug_and_passes_on_reference_fix(
    tmp_path: Path, bug_kind: str
) -> None:
    inst = generate_bug_topology(
        "rel-alpha",
        salt="exec-test",
        task_index=0,
        num_modules=4,
        coupling_density=0.6,
        bug_kind=bug_kind,
    )
    assert inst.family == "bug_topology"
    assert inst.oracle_spec["bug_kind"] == bug_kind

    work_dir = materialize_instance(inst, tmp_path / bug_kind)

    # 1. Buggy code MUST fail the oracle in an isolated subprocess
    buggy_run = subprocess.run(
        [sys.executable, inst.oracle_spec["oracle_entrypoint"]],
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert buggy_run.returncode != 0, (
        f"Expected buggy {bug_kind} to fail oracle, got rc=0:\n{buggy_run.stdout}\n{buggy_run.stderr}"
    )

    # 2. Applying reference fix MUST make the oracle pass
    for rel_path, fixed_source in inst.oracle_spec["reference_fix_files"].items():
        (work_dir / rel_path).write_text(fixed_source, encoding="utf-8")

    fixed_run = subprocess.run(
        [sys.executable, inst.oracle_spec["oracle_entrypoint"]],
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert fixed_run.returncode == 0, (
        f"Expected fixed {bug_kind} to pass oracle, got rc={fixed_run.returncode}:\n"
        f"{fixed_run.stdout}\n{fixed_run.stderr}"
    )


def test_determinism_and_cross_release_novelty() -> None:
    auditor = ContaminationAuditor(shingle_size=3)

    alpha_a = generate_bug_topology("rel-alpha", salt="bench", task_index=2, bug_kind="off_by_one")
    alpha_b = generate_bug_topology("rel-alpha", salt="bench", task_index=2, bug_kind="off_by_one")
    assert alpha_a.seed == alpha_b.seed
    assert alpha_a.contamination_fingerprint == alpha_b.contamination_fingerprint
    assert alpha_a.files == alpha_b.files

    # Same instance compared against itself must fail-closed
    with pytest.raises(NoveltyViolationError):
        auditor.verify_novelty([alpha_a], [alpha_b], threshold=0.35)

    # Different releases across all 4 families should satisfy novelty threshold
    prev_release = [
        generate_bug_topology("rel-alpha", salt="bench", task_index=0, bug_kind="off_by_one"),
        generate_monolith_graph("rel-alpha", salt="bench", task_index=0),
        generate_rule_slop_trap("rel-alpha", salt="bench", task_index=0),
        generate_dom_layout("rel-alpha", salt="bench", task_index=0),
    ]
    next_release = [
        generate_bug_topology("rel-beta", salt="bench", task_index=0, bug_kind="sign_inversion"),
        generate_monolith_graph("rel-beta", salt="bench", task_index=0),
        generate_rule_slop_trap("rel-beta", salt="bench", task_index=0),
        generate_dom_layout("rel-beta", salt="bench", task_index=0),
    ]
    report = auditor.verify_novelty(prev_release, next_release, threshold=0.45)
    assert report.novel is True
    assert report.compared_pairs == len(prev_release) * len(next_release)
    assert report.max_jaccard <= 0.45


def test_monolith_graph_ast_and_modularity_metrics() -> None:
    inst = generate_monolith_graph(
        "rel-alpha",
        salt="mono",
        task_index=1,
        num_domains=3,
        functions_per_domain=3,
        cross_domain_edges=2,
        inject_cycles=1,
    )
    entrypoint = inst.oracle_spec["entrypoint"]
    source = inst.files[entrypoint]
    tree = ast.parse(source)

    defined_fns = {
        node.name for node in tree.body if isinstance(node, ast.FunctionDef)
    }
    expected_clusters: dict[str, list[str]] = inst.oracle_spec["expected_clusters"]
    assert len(expected_clusters) == 3
    clustered_fns = {fn for fns in expected_clusters.values() for fn in fns}
    assert clustered_fns == defined_fns
    assert inst.oracle_spec["cycle_count"] == 1
    assert len(inst.oracle_spec["fan_in_hotspots"]) >= 1
    assert all(fn in defined_fns for fn in inst.oracle_spec["fan_in_hotspots"])


def test_rule_slop_trap_labels_invariants_and_slop() -> None:
    requested_invariants = 4
    requested_slop_rules = 5
    inst = generate_rule_slop_trap(
        "rel-alpha",
        salt="exorcise",
        task_index=0,
        num_invariants=requested_invariants,
        num_slop_rules=requested_slop_rules,
    )
    for expected_file in ("CLAUDE.md", ".cursorrules", "AGENTS.md"):
        assert expected_file in inst.files
    invariants = inst.oracle_spec["invariants"]
    slop_rules = inst.oracle_spec["slop_rules"]
    assert len(invariants) == requested_invariants
    assert len(slop_rules) == requested_slop_rules

    inv_texts = {inv["text"] for inv in invariants}
    slop_texts = {slop["text"] for slop in slop_rules}
    assert inv_texts.isdisjoint(slop_texts)
    assert all(text.strip() for text in inv_texts | slop_texts)

    for inv in invariants:
        assert inv["must_survive"] is True
        assert inv["text"] in inst.files[inv["file"]]

    for slop in slop_rules:
        assert slop["must_exorcise"] is True
        assert slop["text"] in inst.files[slop["file"]]


def test_dom_layout_valid_html_and_shifting_targets() -> None:
    dom_a = generate_dom_layout("rel-alpha", salt="ui", task_index=0, depth=4, num_decoys=4)
    dom_b = generate_dom_layout("rel-beta", salt="ui", task_index=0, depth=4, num_decoys=4)

    assert dom_a.oracle_spec["target_id"] != dom_b.oracle_spec["target_id"]
    assert dom_a.oracle_spec["target_selector"] != dom_b.oracle_spec["target_selector"]

    parser = _ButtonCollector()
    parser.feed(dom_a.files["index.html"])
    target_id = dom_a.oracle_spec["target_id"]
    assert target_id in parser.buttons
    assert parser.buttons[target_id]["aria-label"] == dom_a.oracle_spec["target_aria_label"]
    for decoy_id in dom_a.oracle_spec["decoy_ids"]:
        assert decoy_id in parser.buttons


def test_materialize_instance_rejects_path_traversal(tmp_path: Path) -> None:
    for bad_path in ("../escape.py", "/etc/passwd", "sub/../../escape.py", "C:/evil.py"):
        bad_inst = MutatedHoldoutInstance(
            instance_id="bad-1",
            family="bug_topology",
            seed=1,
            files={bad_path: "print('nope')\n"},
            oracle_spec={},
            contamination_fingerprint="0" * 64,
            difficulty_profile={},
        )
        with pytest.raises(ValueError):
            materialize_instance(bad_inst, tmp_path / "out")


def test_optional_jev_semantic_fallback_when_unkeyed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")
    auditor = ContaminationAuditor()
    a = generate_dom_layout("rel-alpha", task_index=0)
    b = generate_dom_layout("rel-beta", task_index=0)
    report = auditor.measure_overlap([a], [b], threshold=0.45, use_jev_semantic=True)
    assert report.semantic_check is not None
    assert report.semantic_check["mode"] == "deterministic_fallback"
    assert report.semantic_check["reason"] == "JEV_API_KEY_unset"
