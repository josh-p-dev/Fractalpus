"""Behavioral tests for ``fractalpus skills-mesh`` CLI and ``skills_mesh`` MCP tool."""

from __future__ import annotations

import argparse
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import get_command_spec, register_all_commands
from fractalpus.commands.skills_mesh_cmd import COMMAND_SPEC, SIBLING_MODULES
from fractalpus.mcp_server.skills_mesh_tool import (
    SKILLS_MESH_ACTIONS,
    call_skills_mesh_tool,
    get_skills_mesh_tool,
    list_skills_mesh_tools,
    register_skills_mesh_tools,
    unregister_skills_mesh_tools,
)
from fractalpus.mcp_server.tools import MCPToolError, _TOOL_REGISTRY


def _write_skill(root: Path, slug: str, frontmatter: str, body: str = "# Skill\n") -> Path:
    skill_dir = root / "skills" / slug
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(f"---\n{frontmatter.strip()}\n---\n\n{body}", encoding="utf-8")
    return skill_md


def _seed_sample_mesh(repo_root: Path) -> None:
    _write_skill(
        repo_root,
        "alpha-intent",
        """
name: alpha-intent
description: >-
  Harvest brownfield intent gaps and produce structured bundles.
autonomic_hooks:
  - SessionStart
  - PreInvocation
produces:
  - IntentGapBundleV1
triggers: [intent, brownfield, archaeology]
""",
    )
    _write_skill(
        repo_root,
        "beta-planner",
        """
name: beta-planner
description: Turn intent gap bundles into executable unhollow plans.
autonomic_hooks: [PreInvocation]
consumes:
  - IntentGapBundleV1
produces:
  - UnhollowPlanV1
triggers: [unhollow, plan]
""",
    )
    _write_skill(
        repo_root,
        "gamma-runner",
        """
name: gamma-runner
description: Execute unhollow plans and emit receipts.
consumes: [UnhollowPlanV1]
depends_on: [beta-planner]
""",
    )


def _run_cli_json(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_all_commands(subparsers)
    args = parser.parse_args(argv)
    rc = int(args.func(args))
    out = capsys.readouterr().out
    return rc, json.loads(out)


def test_cli_command_spec_auto_discovered() -> None:
    spec = get_command_spec("skills-mesh")
    assert spec is not None
    assert spec.name == "skills-mesh"
    assert spec.name == COMMAND_SPEC.name
    assert callable(spec.register_parser)
    assert callable(spec.handler)


def test_cli_list_route_graph_verify_doctor_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_sample_mesh(tmp_path)

    rc, listed = _run_cli_json(
        ["skills-mesh", "list", "--repo-root", str(tmp_path), "--json"], capsys
    )
    assert rc == 0
    assert listed["schema_version"] == "SkillsMeshListV1"
    names = {s["name"] for s in listed["skills"]}
    assert {"alpha-intent", "beta-planner", "gamma-runner"}.issubset(names)

    rc, filtered = _run_cli_json(
        [
            "skills-mesh",
            "list",
            "--repo-root",
            str(tmp_path),
            "--hook",
            "SessionStart",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert {s["name"] for s in filtered["skills"]} == {"alpha-intent"}

    rc, routed = _run_cli_json(
        [
            "skills-mesh",
            "route",
            "--repo-root",
            str(tmp_path),
            "--query",
            "brownfield archaeology intent",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert routed["schema_version"] == "SkillsMeshRouteV1"
    assert routed["selected"] == "alpha-intent"
    assert routed["candidates"]
    assert routed["candidates"][0]["name"] == "alpha-intent"

    rc, graph = _run_cli_json(
        [
            "skills-mesh",
            "graph",
            "--repo-root",
            str(tmp_path),
            "--format",
            "mermaid",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert graph["schema_version"] == "SkillsMeshGraphV1"
    assert graph["cycles"] == []
    assert any(
        e["from"] == "alpha-intent"
        and e["to"] == "beta-planner"
        and e["envelope"] == "IntentGapBundleV1"
        for e in graph["edges"]
    )
    assert "flowchart LR" in graph["mermaid"]

    rc, verified = _run_cli_json(
        ["skills-mesh", "verify", "--repo-root", str(tmp_path), "--json"], capsys
    )
    assert rc == 0
    assert verified["schema_version"] == "SkillsMeshVerifyV1"
    assert verified["ok"] is True
    assert verified["errors"] == []

    rc, doc = _run_cli_json(
        ["skills-mesh", "doctor", "--repo-root", str(tmp_path), "--json"], capsys
    )
    assert rc == 0
    assert doc["schema_version"] == "SkillsMeshDoctorV1"
    assert doc["status"] in {"healthy", "degraded"}
    assert set(SIBLING_MODULES).issubset(set(doc["sibling_modules"].keys()))


def test_index_file_and_cycle_detection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    index_file = tmp_path / ".ops" / "skills_mesh_index.json"
    index_file.parent.mkdir(parents=True, exist_ok=True)
    index_payload = {
        "schema_version": "SkillsMeshIndexV1",
        "skills": [
            {
                "name": "node-a",
                "description": "Produces EnvB and consumes EnvA.",
                "produces": ["EnvB"],
                "consumes": ["EnvA"],
            },
            {
                "name": "node-b",
                "description": "Produces EnvA and consumes EnvB.",
                "produces": ["EnvA"],
                "consumes": ["EnvB"],
            },
        ],
    }
    index_file.write_text(json.dumps(index_payload), encoding="utf-8")

    rc, listed = _run_cli_json(
        ["skills-mesh", "list", "--repo-root", str(tmp_path), "--json"], capsys
    )
    assert rc == 0
    assert listed["source"] == "index_file"
    assert {s["name"] for s in listed["skills"]} == {"node-a", "node-b"}

    rc_non_strict, ver_non_strict = _run_cli_json(
        ["skills-mesh", "verify", "--repo-root", str(tmp_path), "--json"], capsys
    )
    assert rc_non_strict == 0
    assert ver_non_strict["ok"] is True
    assert ver_non_strict["cycles"]

    rc_strict, ver_strict = _run_cli_json(
        ["skills-mesh", "verify", "--repo-root", str(tmp_path), "--strict", "--json"], capsys
    )
    assert rc_strict == 2
    assert ver_strict["ok"] is False
    assert any("Cycle detected" in err for err in ver_strict["errors"])


def test_mcp_tool_lifecycle_and_validation(tmp_path: Path) -> None:
    _seed_sample_mesh(tmp_path)

    tool_names = [t["name"] for t in list_skills_mesh_tools()]
    assert "skills_mesh" in tool_names
    assert get_skills_mesh_tool("skills_mesh") is not None
    assert set(SKILLS_MESH_ACTIONS) == {"list", "route", "graph", "verify", "doctor"}

    was_registered = "skills_mesh" in _TOOL_REGISTRY
    registered = register_skills_mesh_tools()
    try:
        assert "skills_mesh" in registered
        assert "skills_mesh" in _TOOL_REGISTRY

        res_list = call_skills_mesh_tool("skills_mesh", {"action": "list"}, repo_root=tmp_path)
        assert res_list["schema_version"] == "SkillsMeshListV1"
        assert "beta-planner" in {s["name"] for s in res_list["skills"]}

        res_route = call_skills_mesh_tool(
            "skills_mesh",
            {"action": "route", "query": "unhollow plan", "top_k": 2},
            repo_root=tmp_path,
        )
        assert res_route["selected"] == "beta-planner"
        assert len(res_route["candidates"]) <= 2

        res_graph = call_skills_mesh_tool(
            "skills_mesh", {"action": "graph", "format": "json"}, repo_root=tmp_path
        )
        assert res_graph["schema_version"] == "SkillsMeshGraphV1"

        res_verify = call_skills_mesh_tool(
            "skills_mesh", {"action": "verify"}, repo_root=tmp_path
        )
        assert res_verify["ok"] is True

        res_doctor = call_skills_mesh_tool(
            "skills_mesh", {"action": "doctor"}, repo_root=tmp_path
        )
        assert res_doctor["schema_version"] == "SkillsMeshDoctorV1"
    finally:
        if was_registered:
            register_skills_mesh_tools()
        else:
            removed = unregister_skills_mesh_tools()
            assert "skills_mesh" in removed

    with pytest.raises(MCPToolError):
        call_skills_mesh_tool("skills_mesh", {"action": "bogus"}, repo_root=tmp_path)
    with pytest.raises(MCPToolError):
        call_skills_mesh_tool("skills_mesh", {"action": "route", "query": "   "}, repo_root=tmp_path)
    with pytest.raises(MCPToolError):
        call_skills_mesh_tool(
            "skills_mesh", {"action": "list", "index_path": "../../etc/passwd"}, repo_root=tmp_path
        )
    with pytest.raises(MCPToolError):
        call_skills_mesh_tool(
            "skills_mesh", {"action": "graph", "format": "dot"}, repo_root=tmp_path
        )


def test_graceful_integration_with_sibling_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_pkg = types.ModuleType("fractalpus.skills_mesh")
    fake_indexer = types.ModuleType("fractalpus.skills_mesh.manifest_indexer")
    fake_router = types.ModuleType("fractalpus.skills_mesh.skill_router")

    def fake_load_skills_index(*, repo_root: Path, index_path: Path | None = None) -> dict[str, Any]:
        return {
            "skills": [
                {
                    "name": "sibling-alpha",
                    "description": "Loaded directly from sibling manifest_indexer.",
                    "autonomic_hooks": ["PostToolUse"],
                    "produces": ["SiblingEnvV1"],
                }
            ]
        }

    def fake_route_skill(
        *,
        query: str,
        hook: str = "",
        top_k: int = 5,
        skills: list[dict[str, Any]] | None = None,
        repo_root: Path | None = None,
    ) -> dict[str, Any]:
        return {
            "selected": "sibling-alpha",
            "candidates": [{"name": "sibling-alpha", "score": 0.99, "reasons": ["sibling_router"]}],
        }

    fake_indexer.load_skills_index = fake_load_skills_index  # type: ignore[attr-defined]
    fake_router.route_skill = fake_route_skill  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "fractalpus.skills_mesh", fake_pkg)
    monkeypatch.setitem(sys.modules, "fractalpus.skills_mesh.manifest_indexer", fake_indexer)
    monkeypatch.setitem(sys.modules, "fractalpus.skills_mesh.skill_router", fake_router)

    res_list = call_skills_mesh_tool("skills_mesh", {"action": "list"}, repo_root=tmp_path)
    assert res_list["source"] == "manifest_indexer.load_skills_index"
    assert {s["name"] for s in res_list["skills"]} == {"sibling-alpha"}

    res_route = call_skills_mesh_tool(
        "skills_mesh", {"action": "route", "query": "anything"}, repo_root=tmp_path
    )
    assert res_route["source"] == "skill_router.route_skill"
    assert res_route["selected"] == "sibling-alpha"

    res_doc = call_skills_mesh_tool("skills_mesh", {"action": "doctor"}, repo_root=tmp_path)
    assert res_doc["sibling_modules"]["manifest_indexer"] is True
    assert res_doc["sibling_modules"]["skill_router"] is True


def test_mcp_tool_auto_registered_via_live_tools_entrypoint(tmp_path: Path) -> None:
    """Verify skills_mesh is lazily registered and callable via ``fractalpus.mcp_server.tools``."""
    from fractalpus.mcp_server import tools as mcp_tools

    _seed_sample_mesh(tmp_path)
    tool_names = {entry["name"] for entry in mcp_tools.list_tools()}
    assert "skills_mesh" in tool_names

    listed = mcp_tools.call_tool("skills_mesh", {"action": "list"}, repo_root=tmp_path)
    assert listed["schema_version"] == "SkillsMeshListV1"
    assert {"alpha-intent", "beta-planner", "gamma-runner"}.issubset(
        {s["name"] for s in listed["skills"]}
    )

    routed = mcp_tools.call_tool(
        "skills_mesh",
        {"action": "route", "query": "brownfield archaeology intent", "top_k": 3},
        repo_root=tmp_path,
    )
    assert routed["schema_version"] == "SkillsMeshRouteV1"
    assert routed["selected"] == "alpha-intent"

    graph = mcp_tools.call_tool(
        "skills_mesh", {"action": "graph", "format": "json"}, repo_root=tmp_path
    )
    assert graph["schema_version"] == "SkillsMeshGraphV1"
    assert graph["portal_count"] >= 3
    assert len(graph["portal_edges"]) >= 2

    verified = mcp_tools.call_tool("skills_mesh", {"action": "verify"}, repo_root=tmp_path)
    assert verified["ok"] is True
    assert verified["sibling_checks"]["artifact_handoff"]["available"] is True
    assert verified["sibling_checks"]["reflex_arbitrator"]["available"] is True
    assert verified["sibling_checks"]["autonomic_dispatcher"]["available"] is True

    doctor = mcp_tools.call_tool("skills_mesh", {"action": "doctor"}, repo_root=tmp_path)
    assert doctor["schema_version"] == "SkillsMeshDoctorV1"
    assert all(doctor["sibling_modules"].values())
    assert doctor["portal_count"] >= 3


def test_verify_strict_rejects_missing_backends_and_malformed_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify --strict fails on unknown hooks, missing CLI/MCP backends, and invalid YAML."""
    _write_skill(
        tmp_path,
        "broken-backends",
        """
name: broken-backends
description: Declares nonexistent hook, CLI verb, and MCP tool.
autonomic_hooks: [NonExistentBoundary]
cli_verb: fractalpus does-not-exist-cmd
mcp_tool: nonexistent_mcp_tool_xyz
""",
    )
    bad_dir = tmp_path / "skills" / "malformed-skill"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "SKILL.md").write_text("---\nname: [unclosed\n---\n# bad\n", encoding="utf-8")

    rc, verified = _run_cli_json(
        ["skills-mesh", "verify", "--repo-root", str(tmp_path), "--strict", "--json"], capsys
    )
    assert rc == 2
    assert verified["ok"] is False
    joined = "\n".join(verified["errors"])
    assert "NonExistentBoundary" in joined
    assert "does-not-exist-cmd" in joined
    assert "nonexistent_mcp_tool_xyz" in joined
    assert "malformed-skill" in joined
