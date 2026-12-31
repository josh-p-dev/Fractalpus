"""Behavioral tests for dynamic skill-graph discovery, topology validation, and CLI wiring."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands.skill_config_cmd import cmd_skill_config, register_parser
from fractalpus.skills_mesh import (
    build_skill_graph,
    validate_skill_graph,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_skill(root: Path, name: str, body: str) -> Path:
    skill_dir = root / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(body, encoding="utf-8")
    return skill_md


def test_live_repo_skill_graph_builds_and_validates() -> None:
    graph = build_skill_graph(REPO_ROOT)
    report = validate_skill_graph(REPO_ROOT)

    assert graph.nodes, "Expected dynamic discovery to find live skills in repo"
    assert graph.edges, "Expected live skills to contain slashCommand handoff edges"
    assert report.node_count == len(graph.nodes)
    assert report.edge_count == len(graph.edges)
    assert report.dangling_edges == []
    assert isinstance(report.valid, bool)
    assert isinstance(report.dead_end_cycles, list)
    assert report.summary

    graph_dict = graph.to_dict()
    report_dict = report.to_dict()
    assert json.loads(json.dumps(graph_dict))["node_count"] == len(graph.nodes)
    assert json.loads(json.dumps(report_dict))["valid"] == report.valid


def test_synthetic_dangling_and_mismatched_edges(tmp_path: Path) -> None:
    _write_skill(
        tmp_path,
        "alpha",
        (
            "Jump to [beta](slashCommand;beta), "
            "or [alias](slashCommand;beta), "
            "or [ghost](slashCommand;nonexistent-skill), "
            "or [swarm](slashCommand;swarm), "
            "or [<cmd>](slashCommand;<cmd>).\n"
        ),
    )
    _write_skill(tmp_path, "beta", "Leaf skill.\n")

    report = validate_skill_graph(tmp_path)

    assert report.valid is False
    assert len(report.dangling_edges) == 1
    assert report.dangling_edges[0].source == "alpha"
    assert report.dangling_edges[0].target == "nonexistent-skill"
    assert report.builtin_targets == ["swarm"]
    assert report.placeholder_targets == ["<cmd>"]
    assert any(
        edge.display_text == "alias" and edge.target == "beta" and edge.mismatched_display
        for edge in report.mismatched_display_edges
    )


def test_synthetic_orphans_self_loops_and_dead_end_cycles(tmp_path: Path) -> None:
    _write_skill(tmp_path, "entry", "Start at [worker](slashCommand;worker).\n")
    _write_skill(tmp_path, "worker", "Repeat [worker](slashCommand;worker) if needed.\n")
    _write_skill(tmp_path, "island", "No incoming or outgoing links.\n")
    _write_skill(tmp_path, "loop-a", "Go to [loop-b](slashCommand;loop-b).\n")
    _write_skill(tmp_path, "loop-b", "Return to [loop-a](slashCommand;loop-a).\n")

    report = validate_skill_graph(tmp_path)

    assert report.valid is False
    assert "entry" in report.root_entrypoint_skills
    assert "island" in report.isolated_orphan_skills
    assert "island" in report.orphan_skills
    assert "worker" not in report.orphan_skills
    assert len(report.self_loops) == 1
    assert report.self_loops[0].source == "worker"
    assert report.dead_end_cycles == [["loop-a", "loop-b"]]


def test_cycle_with_exit_is_not_dead_end(tmp_path: Path) -> None:
    _write_skill(tmp_path, "cyc-a", "Next [cyc-b](slashCommand;cyc-b).\n")
    _write_skill(
        tmp_path,
        "cyc-b",
        "Retry [cyc-a](slashCommand;cyc-a) or finish at [done](slashCommand;done).\n",
    )
    _write_skill(tmp_path, "done", "Finished.\n")

    report = validate_skill_graph(tmp_path)

    assert report.dead_end_cycles == []
    assert report.valid is True


def test_cli_skill_config_graph_live_entrypoint(tmp_path: Path, capsys) -> None:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)

    # Live repo invocation with --json
    args_live = parser.parse_args(["skill-config", "graph", "--repo", str(REPO_ROOT), "--json"])
    rc_live = cmd_skill_config(args_live)
    out_live = capsys.readouterr().out
    parsed_live = json.loads(out_live)
    assert parsed_live["graph"]["node_count"] > 0
    assert parsed_live["validation"]["dangling_edges"] == []
    assert rc_live == (0 if parsed_live["validation"]["valid"] else 1)

    # Valid synthetic repo returns 0 with --json
    valid_repo = tmp_path / "valid_repo"
    _write_skill(valid_repo, "start", "Next [finish](slashCommand;finish).\n")
    _write_skill(valid_repo, "finish", "Done.\n")
    args_ok = parser.parse_args(["skill-config", "graph", "--repo", str(valid_repo), "--json"])
    rc_ok = cmd_skill_config(args_ok)
    out_ok = capsys.readouterr().out
    assert rc_ok == 0
    assert json.loads(out_ok)["validation"]["valid"] is True

    # Invalid synthetic repo returns non-zero and prints summary
    bad_repo = tmp_path / "bad_repo"
    _write_skill(bad_repo, "broken", "Points to [missing](slashCommand;does-not-exist).\n")
    args_bad = parser.parse_args(["skill-config", "graph", "--repo", str(bad_repo)])
    rc_bad = cmd_skill_config(args_bad)
    out_bad = capsys.readouterr().out
    assert rc_bad == 1
    assert "INVALID" in out_bad
    assert "broken -> does-not-exist" in out_bad
