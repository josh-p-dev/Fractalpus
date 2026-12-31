"""Behavioral fail-closed edge tests for planner_council/council.py and skills_mesh/graph_validator.py."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.planner_council.council import PlannerCouncilEngine
from fractalpus.skills_mesh.graph_validator import validate_skill_graph


def _valid_a1_proposal() -> dict[str, Any]:
    return {
        "intent": "Harden fail-closed validation on empty ballots and malformed graph edges.",
        "alternatives_rejected": ["Keep silent coercion of empty dicts and non-mapping ballots."],
        "invariants": ["Empty or non-mapping ballots fail closed with ok=False."],
        "verification": ["pytest -q tests/test_planner_council_graph_validator_edges.py"],
        "consumer_wiring_proof": {
            "producer_paths": ["fractalpus/planner_council/council.py"],
            "runtime_callers": ["fractalpus/planner_council/council.py"],
            "autonomic_trigger": "PlannerCouncilEngine.run_council",
        },
    }


def _valid_a2_critique(verdict: str = "SEALED") -> dict[str, Any]:
    return {
        "verdict": verdict,
        "critique": "Edge checks are concrete and preserve valid council behavior.",
        **_valid_a1_proposal(),
    }


def _write_skill(root: Path, skill_name: str, body: str, *, frontmatter_name: str | None = None) -> None:
    skill_dir = root / "skills" / skill_name
    skill_dir.mkdir(parents=True, exist_ok=True)
    name_line = f"name: {frontmatter_name}\n" if frontmatter_name is not None else ""
    (skill_dir / "SKILL.md").write_text(
        f"---\n{name_line}description: Test skill {skill_name}\n---\n\n{body}\n",
        encoding="utf-8",
    )


def test_council_rejects_empty_a1_ballot(tmp_path: Path) -> None:
    def runner(seat: str, _sys: str, _usr: str) -> dict[str, Any]:
        return {} if seat == "a_1" else _valid_a2_critique()

    engine = PlannerCouncilEngine(repo_root=tmp_path, llm_runner=runner, allow_live_clients=False)
    result = engine.run_council(
        work_id="uh2-empty-a1",
        repo="josh-p-dev/Fractalpus",
        base_sha="a" * 40,
        owned_globs=["src/example.py"],
        intent="Verify empty a_1 ballot fails closed.",
    )
    assert result.ok is False
    assert result.contract is None
    assert any("a_1_empty_or_invalid_ballot" in err for err in result.errors)


def test_council_rejects_empty_a2_ballot(tmp_path: Path) -> None:
    def runner(seat: str, _sys: str, _usr: str) -> dict[str, Any]:
        return _valid_a1_proposal() if seat == "a_1" else {}

    engine = PlannerCouncilEngine(repo_root=tmp_path, llm_runner=runner, allow_live_clients=False)
    result = engine.run_council(
        work_id="uh2-empty-a2",
        repo="josh-p-dev/Fractalpus",
        base_sha="b" * 40,
        owned_globs=["src/example.py"],
        intent="Verify empty a_2 ballot fails closed.",
    )
    assert result.ok is False
    assert result.contract is None
    assert any("a_2_empty_or_invalid_ballot" in err for err in result.errors)


def test_council_rejects_non_string_verdict_object(tmp_path: Path) -> None:
    def runner(seat: str, _sys: str, _usr: str) -> dict[str, Any]:
        if seat == "a_1":
            return _valid_a1_proposal()
        critique = _valid_a2_critique()
        critique["verdict"] = ["SEALED"]
        return critique

    engine = PlannerCouncilEngine(repo_root=tmp_path, llm_runner=runner, allow_live_clients=False)
    result = engine.run_council(
        work_id="uh2-non-string-verdict",
        repo="josh-p-dev/Fractalpus",
        base_sha="c" * 40,
        owned_globs=["src/example.py"],
        intent="Verify non-string verdict cannot spoof SEALED.",
        max_rounds=2,
    )
    assert result.ok is False
    assert result.contract is None
    assert "a2_skeptic_not_sealed:CONTESTED" in result.errors


def test_council_rejects_empty_cross_family_ballot(tmp_path: Path) -> None:
    def runner(seat: str, _sys: str, _usr: str) -> dict[str, Any]:
        return _valid_a1_proposal() if seat == "a_1" else _valid_a2_critique()

    def empty_astra(_ctx: dict[str, Any]) -> dict[str, Any]:
        return {}

    engine = PlannerCouncilEngine(
        repo_root=tmp_path,
        llm_runner=runner,
        astra_runner=empty_astra,
        allow_live_clients=False,
    )
    result = engine.run_council(
        work_id="uh2-empty-cf",
        repo="josh-p-dev/Fractalpus",
        base_sha="d" * 40,
        owned_globs=["fractalpus/bus/dispatcher.py"],
        intent="Verify empty cross-family ballot fails closed.",
    )
    assert result.ok is False
    assert result.contract is None
    assert "cross_family_empty_or_invalid_ballot" in result.errors


def test_graph_validator_rejects_malformed_edges(tmp_path: Path) -> None:
    _write_skill(
        tmp_path,
        "alpha",
        "Bad links: [alpha](slashCommand;   ) and [   ](slashCommand;beta) and [beta](slashCommand;beta one)",
    )
    _write_skill(tmp_path, "beta", "No outbound links.")

    report = validate_skill_graph(tmp_path)
    assert report.valid is False
    assert len(report.malformed_edges) == 3
    assert len(report.to_dict()["malformed_edges"]) == 3


def test_graph_validator_rejects_duplicate_frontmatter_node_ids(tmp_path: Path) -> None:
    _write_skill(tmp_path, "alpha", "Go to [beta](slashCommand;beta).", frontmatter_name="shared-id")
    _write_skill(tmp_path, "beta", "Done.", frontmatter_name="shared-id")

    report = validate_skill_graph(tmp_path)
    assert report.valid is False
    assert report.duplicate_node_ids == ["shared-id"]
    assert report.to_dict()["duplicate_node_ids"] == ["shared-id"]


def test_graph_validator_rejects_dead_end_cycles(tmp_path: Path) -> None:
    _write_skill(tmp_path, "alpha", "Go to [beta](slashCommand;beta).")
    _write_skill(tmp_path, "beta", "Go to [alpha](slashCommand;alpha).")

    report = validate_skill_graph(tmp_path)
    assert report.valid is False
    assert report.dead_end_cycles == [["alpha", "beta"]]


def test_graph_validator_accepts_valid_acyclic_graph(tmp_path: Path) -> None:
    _write_skill(tmp_path, "alpha", "Go to [beta](slashCommand;beta).", frontmatter_name="alpha")
    _write_skill(tmp_path, "beta", "End.", frontmatter_name="beta")

    report = validate_skill_graph(tmp_path)
    assert report.valid is True
    assert report.malformed_edges == []
    assert report.duplicate_node_ids == []
    assert report.dead_end_cycles == []
    assert report.dangling_edges == []
