"""Behavioral tests for dynamic skills-mesh PortalNode projection."""

from __future__ import annotations

import json
from pathlib import Path
import textwrap

from fractalpus.skills_mesh.skill_portals import (
    discover_skill_portal_edges,
    project_capability_portals,
    project_portal_dicts,
)
from fractalpus.smartscripts.auto_composer import PORTAL_CATALOG_KINDS, PortalNode


def _write_skill(skills_root: Path, skill_name: str, frontmatter: str) -> None:
    skill_dir = skills_root / skill_name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\n{textwrap.dedent(frontmatter).strip()}\n---\n\n# {skill_name}\n",
        encoding="utf-8",
    )


def test_frontmatter_fallback_projects_typed_portals_and_edges(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    _write_skill(
        skills_dir,
        "alpha-miner",
        """
        name: alpha-miner
        description: Harvests intent gaps from repository history.
        produces: [IntentGapBundleV1]
        cli_verb: fractalpus alpha-miner run
        autonomic_hooks:
          - SessionStart
        """,
    )
    _write_skill(
        skills_dir,
        "beta-planner",
        """
        name: beta-planner
        description: Turns intent gaps into an executable plan.
        consumes:
          - IntentGapBundleV1
        produces:
          - UnhollowPlanV1
        mcp_tool: skills_mesh_plan
        """,
    )
    _write_skill(
        skills_dir,
        "gamma-gate",
        """
        name: gamma-gate
        description: Calibrated Jev gate for plan review.
        consumes: [UnhollowPlanV1]
        jev_gate_pack: plan_quality_v1
        """,
    )

    portals = project_capability_portals(tmp_path)
    by_id = {node.id: node for node in portals}

    assert all(isinstance(node, PortalNode) for node in portals)
    assert all(node.kind in PORTAL_CATALOG_KINDS for node in portals)

    alpha = by_id["skill:alpha-miner"]
    beta = by_id["skill:beta-planner"]
    gamma = by_id["skill:gamma-gate"]

    assert alpha.kind == "cli"
    assert alpha.command == "fractalpus alpha-miner run"
    assert alpha.outputs == ("IntentGapBundleV1",)
    assert "autonomic" in alpha.tags

    assert beta.kind == "smartscript"
    assert beta.command == "mcp:skills_mesh_plan"
    assert beta.inputs == ("IntentGapBundleV1",)
    assert beta.outputs == ("UnhollowPlanV1",)
    assert "mcp" in beta.tags

    assert gamma.kind == "jev_s1"
    assert gamma.inputs == ("UnhollowPlanV1",)
    assert "jev_gate" in gamma.tags

    edges = discover_skill_portal_edges(portals)
    assert {"source": "skill:alpha-miner", "target": "skill:beta-planner", "port_types": ["IntentGapBundleV1"]} in edges
    assert {"source": "skill:beta-planner", "target": "skill:gamma-gate", "port_types": ["UnhollowPlanV1"]} in edges


def test_prebuilt_index_matches_frontmatter_projection_and_edges(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    _write_skill(
        skills_dir,
        "alpha-miner",
        """
        name: alpha-miner
        description: Harvests intent gaps.
        produces: [IntentGapBundleV1]
        cli_verb: fractalpus alpha-miner run
        """,
    )
    _write_skill(
        skills_dir,
        "beta-planner",
        """
        name: beta-planner
        description: Plans execution.
        consumes: [IntentGapBundleV1]
        produces: [UnhollowPlanV1]
        """,
    )

    from_frontmatter = project_capability_portals(tmp_path)
    from_frontmatter_edges = discover_skill_portal_edges(from_frontmatter)

    index_payload = {
        "schema_version": "skills_mesh_index.v1",
        "capabilities": [
            {
                "name": "alpha-miner",
                "description": "Harvests intent gaps.",
                "produces": ["IntentGapBundleV1"],
                "consumes": [],
                "cli_verb": "fractalpus alpha-miner run",
            },
            {
                "name": "beta-planner",
                "description": "Plans execution.",
                "consumes": ["IntentGapBundleV1"],
                "produces": ["UnhollowPlanV1"],
            },
        ],
    }
    index_path = tmp_path / ".ops" / "skills_mesh_index.json"
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text(json.dumps(index_payload), encoding="utf-8")

    from_index = project_capability_portals(tmp_path)
    from_index_edges = discover_skill_portal_edges(from_index)

    assert [node.to_dict() for node in from_index] == [node.to_dict() for node in from_frontmatter]
    assert from_index_edges == from_frontmatter_edges

    # JSON-serializable projection stays round-trippable through PortalNode.from_dict.
    dicts = project_portal_dicts(index_data=index_payload)
    roundtripped = [PortalNode.from_dict(item) for item in json.loads(json.dumps(dicts))]
    assert [node.to_dict() for node in roundtripped] == [node.to_dict() for node in from_index]


def test_ops_skills_override_and_invalid_index_falls_back(tmp_path: Path) -> None:
    _write_skill(
        tmp_path / "skills",
        "local-override",
        """
        name: local-override
        description: Base version.
        produces: [BaseV1]
        """,
    )
    _write_skill(
        tmp_path / ".ops" / "skills",
        "local-override",
        """
        name: local-override
        description: Workspace override version.
        produces: [OverrideV2]
        """,
    )
    bad_index = tmp_path / ".ops" / "skills_mesh_index.json"
    bad_index.parent.mkdir(parents=True, exist_ok=True)
    bad_index.write_text("{not valid json", encoding="utf-8")

    portals = project_capability_portals(tmp_path)
    matching = [node for node in portals if node.id == "skill:local-override"]
    assert matching
    assert matching[0].outputs == ("OverrideV2",)
    assert matching[0].description == "Workspace override version."


def test_real_repo_skills_project_cleanly_without_circular_imports() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    portals = project_capability_portals(repo_root)

    assert portals, "Expected real repo skills/ directory to project at least one PortalNode"
    assert all(isinstance(node, PortalNode) for node in portals)
    assert all(node.kind in PORTAL_CATALOG_KINDS for node in portals)
    assert all(node.id.startswith("skill:") for node in portals)

    # Every projected node must survive dict round-trip via PortalNode.from_dict.
    for node in portals:
        assert PortalNode.from_dict(node.to_dict()) == node

    # Edge discovery runs cleanly on the projected real catalog.
    edges = discover_skill_portal_edges(portals)
    for edge in edges:
        assert edge["source"] != edge["target"]
        assert edge["port_types"]
