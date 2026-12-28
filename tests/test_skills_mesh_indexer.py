"""Behavioral tests for the dynamic SKILL.md manifest indexer."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from fractalpus.skills_mesh import manifest_indexer

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_skill(base_dir: Path, slug: str, content: str) -> Path:
    skill_dir = base_dir / slug
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(content, encoding="utf-8")
    return skill_file


def test_dynamic_discovery_registers_hooks_and_handoff_edges(tmp_path: Path) -> None:
    _write_skill(
        tmp_path / "skills",
        "alpha-scout",
        """---
name: alpha-scout
description: Produces gap bundles on SessionStart.
autonomic_hooks:
  - SessionStart
  - PreInvocation
produces:
  - IntentGapBundleV1
consumes: []
triggers:
  - brownfield_open
cli_verb: alpha scout
mcp_tool: alpha_scout_run
jev_gate_pack: packs/alpha.json
---
# Alpha Scout
""",
    )
    _write_skill(
        tmp_path / ".ops" / "skills",
        "beta-planner",
        """---
name: beta-planner
description: Consumes gap bundles and emits plans.
autonomic_hooks:
  - PreInvocation
produces:
  - UnhollowPlanV1
consumes:
  - IntentGapBundleV1
triggers:
  - gap_detected
---
# Beta Planner
""",
    )

    out_path, index = manifest_indexer.write_skills_mesh_index(tmp_path)
    assert out_path == tmp_path / ".ops" / "skills_mesh_index.json"
    assert out_path.is_file()

    persisted = json.loads(out_path.read_text(encoding="utf-8"))
    assert persisted["schema_version"] == "skills_mesh_index.v1"
    assert persisted["node_count"] == 2
    assert persisted["edge_count"] == 1
    assert persisted["content_sha256"] == index["content_sha256"]

    nodes_by_name = {node["name"]: node for node in persisted["nodes"]}
    assert nodes_by_name["alpha-scout"]["scope"] == "repo"
    assert nodes_by_name["alpha-scout"]["source_path"] == "skills/alpha-scout/SKILL.md"
    assert nodes_by_name["alpha-scout"]["cli_verb"] == "alpha scout"
    assert nodes_by_name["alpha-scout"]["mcp_tool"] == "alpha_scout_run"
    assert nodes_by_name["alpha-scout"]["jev_gate_pack"] == "packs/alpha.json"
    assert nodes_by_name["beta-planner"]["scope"] == "local_ops"
    assert nodes_by_name["beta-planner"]["source_path"] == ".ops/skills/beta-planner/SKILL.md"

    assert persisted["hooks_index"]["SessionStart"] == ["alpha-scout"]
    assert persisted["hooks_index"]["PreInvocation"] == ["alpha-scout", "beta-planner"]
    assert persisted["triggers_index"]["brownfield_open"] == ["alpha-scout"]
    assert persisted["edges"] == [
        {
            "from_capability": "alpha-scout",
            "to_capability": "beta-planner",
            "artifact_type": "IntentGapBundleV1",
        }
    ]
    assert persisted["diagnostics"] == []


def test_reindex_removes_deleted_skills_and_updates_digest(tmp_path: Path) -> None:
    _write_skill(
        tmp_path / "skills",
        "producer-one",
        """---
name: producer-one
description: First skill.
autonomic_hooks: [PostToolUse]
produces: [TruthCheckReceiptV1]
---
""",
    )
    _write_skill(
        tmp_path / "skills",
        "consumer-one",
        """---
name: consumer-one
description: Second skill.
consumes: [TruthCheckReceiptV1]
---
""",
    )

    _, first_index = manifest_indexer.write_skills_mesh_index(tmp_path)
    assert first_index["node_count"] == 2
    assert first_index["edge_count"] == 1

    # Re-indexing without edits is deterministic.
    _, repeat_index = manifest_indexer.write_skills_mesh_index(tmp_path)
    assert repeat_index["content_sha256"] == first_index["content_sha256"]

    shutil.rmtree(tmp_path / "skills" / "consumer-one")
    _, updated_index = manifest_indexer.write_skills_mesh_index(tmp_path)
    assert updated_index["node_count"] == 1
    assert updated_index["edge_count"] == 0
    assert updated_index["content_sha256"] != first_index["content_sha256"]
    assert [n["name"] for n in updated_index["nodes"]] == ["producer-one"]

    loaded = manifest_indexer.load_skills_mesh_index(tmp_path)
    assert loaded == updated_index


def test_malformed_frontmatter_and_missing_dirs_do_not_crash(tmp_path: Path) -> None:
    # Completely empty workspace.
    empty_index = manifest_indexer.build_skills_mesh_index(tmp_path)
    assert empty_index["node_count"] == 0
    assert empty_index["edge_count"] == 0
    assert empty_index["diagnostics"] == []

    # Mix valid, malformed YAML, and missing frontmatter.
    _write_skill(
        tmp_path / "skills",
        "good-skill",
        """---
name: good-skill
description: Valid entry.
---
""",
    )
    _write_skill(
        tmp_path / "skills",
        "broken-yaml",
        """---
name: [unclosed
description: broken
---
""",
    )
    _write_skill(
        tmp_path / ".ops" / "skills",
        "no-frontmatter",
        "# Just a heading\nNo frontmatter here.\n",
    )

    index = manifest_indexer.build_skills_mesh_index(tmp_path)
    assert [n["name"] for n in index["nodes"]] == ["good-skill"]
    assert len(index["diagnostics"]) == 2
    diag_paths = {d["source_path"] for d in index["diagnostics"]}
    assert "skills/broken-yaml/SKILL.md" in diag_paths
    assert ".ops/skills/no-frontmatter/SKILL.md" in diag_paths


def test_stdlib_frontmatter_parser_handles_lists_and_scalars() -> None:
    raw = """
name: fallback-skill
description: "Uses quotes # not comment"
autonomic_hooks:
  - SessionStart
  - Stop
produces: [IntentGapBundleV1, TrialBriefV1]
consumes: []
cli_verb: fallback run
mcp_tool: null
"""
    parsed, error = manifest_indexer._parse_yaml_frontmatter_stdlib(raw)
    assert error is None
    assert parsed is not None
    assert parsed["name"] == "fallback-skill"
    assert parsed["description"] == "Uses quotes # not comment"
    assert parsed["autonomic_hooks"] == ["SessionStart", "Stop"]
    assert parsed["produces"] == ["IntentGapBundleV1", "TrialBriefV1"]
    assert parsed["consumes"] == []
    assert parsed["cli_verb"] == "fallback run"
    assert parsed["mcp_tool"] is None


def test_scans_real_repo_skills_with_non_empty_nodes() -> None:
    index = manifest_indexer.build_skills_mesh_index(REPO_ROOT)
    assert index["schema_version"] == "skills_mesh_index.v1"
    assert index["node_count"] > 0
    assert len(index["nodes"]) == index["node_count"]
    assert all(node["name"] and node["source_path"].endswith("/SKILL.md") for node in index["nodes"])
    assert all(node["scope"] in {"repo", "local_ops"} for node in index["nodes"])


def test_skills_mesh_cli_command_writes_and_loads_index(tmp_path: Path, capsys: object) -> None:
    from fractalpus import cli, commands

    _write_skill(
        tmp_path / "skills",
        "cli-skill",
        """---
name: cli-skill
description: CLI wired skill.
autonomic_hooks: [SessionStart]
---
""",
    )

    commands.discover_commands()
    spec = commands.get_command_spec("skills-mesh")
    assert spec is not None

    rc_write = cli.main(["skills-mesh", "--repo-root", str(tmp_path), "--write"])
    assert rc_write == 0
    out_write = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert out_write["ok"] is True
    assert out_write["node_count"] == 1
    assert (tmp_path / ".ops" / "skills_mesh_index.json").is_file()

    rc_load = cli.main(["skills-mesh", "--repo-root", str(tmp_path), "--load"])
    assert rc_load == 0
    out_load = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert out_load["node_count"] == 1
    assert [n["name"] for n in out_load["nodes"]] == ["cli-skill"]
