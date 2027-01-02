"""Behavioral tests for HYP-8A (#9617) Strangler-Fig extraction of capability_discovery."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus import capability_discovery as cd
from fractalpus.strangler_cells import capability_discovery_helpers as helpers

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_helper_module_line_count_and_no_circular_import() -> None:
    helper_path = REPO_ROOT / "fractalpus" / "strangler_cells" / "capability_discovery_helpers.py"
    lines = helper_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) < 800
    source = "\n".join(lines)
    assert "from datetime import UTC" not in source
    assert "import fractalpus.capability_discovery" not in source
    assert "from fractalpus import capability_discovery" not in source


def test_deep_merge_dicts_recursive_and_non_mutating() -> None:
    base = {"a": 1, "nested": {"x": 10, "y": 20}}
    override = {"b": 2, "nested": {"y": 99, "z": 30}}
    merged = helpers.deep_merge_dicts(base, override)
    assert merged == {"a": 1, "b": 2, "nested": {"x": 10, "y": 99, "z": 30}}
    assert base["nested"]["y"] == 20
    assert cd._deep_merge_dicts(base, override) == merged


def test_merge_managed_block_insert_replace_and_inverted_error() -> None:
    inserted = helpers.merge_managed_block("# Custom\n", header="# Header")
    assert "# Custom" in inserted
    assert helpers.BRIDGE_START in inserted
    assert helpers.BRIDGE_END in inserted

    replaced = helpers.merge_managed_block(inserted, header="# Header")
    assert replaced.count(helpers.BRIDGE_START) == 1
    assert replaced == inserted

    with pytest.raises(ValueError, match="Inverted bridge markers"):
        helpers.merge_managed_block(f"{helpers.BRIDGE_END}\n{helpers.BRIDGE_START}\n")


def test_bridge_target_and_resolve_requested_harnesses(tmp_path: Path) -> None:
    path, header = helpers.bridge_target(tmp_path, "codex")
    assert path == tmp_path / ".codex" / "instructions.md"
    assert "Codex" in header
    with pytest.raises(ValueError, match="Unsupported bridge harness"):
        helpers.bridge_target(tmp_path, "unknown-harness")

    explicit = cd._resolve_requested_harnesses(tmp_path, ["Claude-Code", "codex", "claude"])
    assert explicit == ["claude", "codex"]

    auto = helpers.resolve_requested_harnesses(
        tmp_path,
        None,
        probe_fn=lambda _r: {"detected_harnesses": []},
    )
    assert auto == ["codex", "claude", "cursor", "generic"]


def test_scan_repo_languages_and_workflow_blob(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "checks.yml").write_text("name: SampleChecks\n", encoding="utf-8")

    langs = helpers.scan_repo_languages(tmp_path)
    assert langs["python"] is True
    assert langs["rust"] is True
    assert langs["go"] is False
    assert cd._scan_repo_languages(tmp_path) == langs

    blob = cd._workflow_text_blob(tmp_path, ["checks.yml", "missing.yml"])
    assert "samplechecks" in blob


def test_assemble_capability_context_packet_filters_unhealthy() -> None:
    pkt = helpers.assemble_capability_context_packet(
        smartscripts=[
            {"skill_id": "ok-ss", "status": "enabled", "enabled": True, "degraded": False},
            {"skill_id": "bad-ss", "status": "degraded", "enabled": False, "degraded": True},
        ],
        capabilities={"fast_search": True, "off_tool": False},
        ranked_capabilities=[],
        active_peer_reviewers=["codex"],
        has_task_context=False,
        decision_boundary="pr_review",
    )
    assert pkt["schema"] == "CapabilityContextPacket.v1"
    assert pkt["excluded_unhealthy"] == 2
    assert pkt["chars"] <= helpers.CAPABILITY_CONTEXT_PACKET_MAX_CHARS
    assert "ok-ss" in pkt["text"]
    assert "bad-ss" not in pkt["text"]
    assert "codex" in pkt["text"]


def test_discover_and_summarize_surface_helpers(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    (plugin_root / "skills" / "alpha").mkdir(parents=True)
    (plugin_root / "skills" / "alpha" / "SKILL.md").write_text(
        "---\nname: alpha\ndescription: Alpha skill\n---\n",
        encoding="utf-8",
    )
    (plugin_root / "smartscripts" / "pack-one").mkdir(parents=True)
    (plugin_root / "fractalpus" / "commands").mkdir(parents=True)
    (plugin_root / "fractalpus" / "commands" / "hello_world_cmd.py").write_text("", encoding="utf-8")

    skills = cd._discover_skills(tmp_path, plugin_root)
    assert skills == [{"name": "alpha", "description": "Alpha skill"}]
    assert cd._discover_smartscripts(tmp_path, plugin_root) == ["pack-one"]
    assert cd._discover_cli_commands(plugin_root) == ["hello-world"]

    ops = tmp_path / ".ops"
    ops.mkdir()
    ledger_jsonl = ops / "capability_ledger.jsonl"
    ledger_jsonl.write_text(
        json.dumps({"capability_id": "guide", "state": "invoked"}) + "\nnot-json\n",
        encoding="utf-8",
    )
    summary = cd._summarize_capability_ledger(tmp_path)
    assert summary["present"] is True
    assert summary["total_events"] == 1
    assert summary["invoked"] == ["guide"]

    tail_counts = cd._parse_ledger_summary_tail(ledger_jsonl, 4096)
    assert tail_counts["invoked"] == 1


def test_estimate_tokens_and_render_compass_from_catalog() -> None:
    assert helpers.estimate_tokens("one two three four") == 5
    text = helpers.render_capability_compass_from_catalog(
        {
            "skills": [{"name": "guide"}],
            "prompt_presets": [{"name": "AmbitionMaxx"}],
            "smartscripts": ["pre-pr-verify"],
            "cli_commands": ["status"],
            "recommended_untapped": [{"launch_command": "fractalpus doctor"}],
            "repo_context": {"languages": ["python"]},
        },
        max_tokens=180,
    )
    assert "[CAPABILITY COMPASS] (python)" in text
    assert helpers.estimate_tokens(text) <= 180
