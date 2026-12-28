"""Behavioral unit tests for ``fractalpus.skills_mesh.skill_sync`` (Issue #3500)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.skills_mesh.skill_sync import (
    END_MARKER,
    SCHEMA_VERSION,
    START_MARKER,
    SkillSyncDriftReport,
    SkillSyncResult,
    discover_slash_commands,
    render_slash_commands_block,
    sync_agents_slash_commands,
    sync_plugin_manifest,
    sync_skills_surface,
    verify_skills_sync_drift,
)


def _sample_plugin_payload() -> dict[str, object]:
    return {
        "name": "sample-org",
        "displayName": "Sample Org OS",
        "version": "1.2.3",
        "description": "Synthetic plugin manifest for skill sync tests.",
        "logo": "assets/logo.svg",
        "suggestedPrompts": ["/alpha Run alpha", "/beta Run beta"],
        "author": {"name": "Test Author"},
        "repository": "https://example.invalid/sample-org",
    }


def _write_skill(base: Path, name: str, *, local_ops: bool = False) -> Path:
    root = base / ".ops" / "skills" if local_ops else base / "skills"
    skill_md = root / name / "SKILL.md"
    skill_md.parent.mkdir(parents=True, exist_ok=True)
    skill_md.write_text(f"---\nname: {name}\n---\n\n# {name}\n", encoding="utf-8")
    return skill_md


def _make_synthetic_repo(
    tmp_path: Path,
    *,
    skills: tuple[str, ...] = ("alpha", "beta"),
    plugin_extra: dict[str, object] | None = None,
    agents_block: str = "`/stale-cmd`",
) -> Path:
    repo = tmp_path / "repo"
    for name in skills:
        _write_skill(repo, name)

    rules_dir = repo / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    agents_md = rules_dir / "AGENTS.md"
    agents_md.write_text(
        "# Test Org Rules\n\n"
        "## Invocable Slash Commands\n"
        f"{START_MARKER}\n"
        f"{agents_block}\n"
        f"{END_MARKER}\n\n"
        "Footer line.\n",
        encoding="utf-8",
    )

    payload = _sample_plugin_payload()
    if plugin_extra:
        payload.update(plugin_extra)
    (repo / "plugin.json").write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )
    return repo


def test_sync_skills_surface_updates_agents_and_preserves_plugin_keys(
    tmp_path: Path,
) -> None:
    repo = _make_synthetic_repo(tmp_path)
    expected_metadata = _sample_plugin_payload()

    report = sync_skills_surface(repo)

    assert isinstance(report, SkillSyncDriftReport)
    assert report.schema_version == SCHEMA_VERSION
    assert report.schema_version == "SkillsMeshSyncReportV1"
    assert report.ok is True
    assert report.drifted is True
    assert report.errors == ()

    agents_text = (repo / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    assert "`/alpha`" in agents_text
    assert "`/beta`" in agents_text
    assert "`/stale-cmd`" not in agents_text
    assert "Footer line." in agents_text

    plugin_data = json.loads((repo / "plugin.json").read_text(encoding="utf-8"))
    for key, value in expected_metadata.items():
        assert plugin_data[key] == value
    assert plugin_data["skills"] == ["alpha", "beta"]


def test_adding_new_skill_triggers_drift_then_sync_clears_it(tmp_path: Path) -> None:
    repo = _make_synthetic_repo(tmp_path)
    initial_sync = sync_skills_surface(repo)
    assert initial_sync.ok is True

    agents_path = repo / "rules" / "AGENTS.md"
    plugin_path = repo / "plugin.json"
    agents_before = agents_path.read_bytes()
    plugin_before = plugin_path.read_bytes()

    _write_skill(repo, "zzz-temp-cap")

    drift = verify_skills_sync_drift(repo)
    assert drift.ok is False
    assert drift.drifted is True
    # verify_skills_sync_drift must not mutate files.
    assert agents_path.read_bytes() == agents_before
    assert plugin_path.read_bytes() == plugin_before

    repaired = sync_skills_surface(repo)
    assert repaired.ok is True
    assert repaired.drifted is True
    assert repaired.errors == ()

    agents_after = agents_path.read_text(encoding="utf-8")
    assert "`/zzz-temp-cap`" in agents_after
    plugin_after = json.loads(plugin_path.read_text(encoding="utf-8"))
    assert "zzz-temp-cap" in plugin_after["skills"]

    clean = verify_skills_sync_drift(repo)
    assert clean.ok is True
    assert clean.drifted is False
    assert clean.errors == ()


def test_sync_skills_surface_is_idempotent(tmp_path: Path) -> None:
    repo = _make_synthetic_repo(tmp_path)
    first = sync_skills_surface(repo)
    assert first.ok is True
    assert first.drifted is True

    agents_path = repo / "rules" / "AGENTS.md"
    plugin_path = repo / "plugin.json"
    agents_bytes = agents_path.read_bytes()
    plugin_bytes = plugin_path.read_bytes()

    second = sync_skills_surface(repo)
    assert second.ok is True
    assert second.drifted is False
    assert second.errors == ()
    assert all(isinstance(r, SkillSyncResult) and r.changed is False for r in second.results)
    assert agents_path.read_bytes() == agents_bytes
    assert plugin_path.read_bytes() == plugin_bytes


def test_plugin_manifest_updates_existing_commands_and_skills_styles(
    tmp_path: Path,
) -> None:
    # Style 1: slash-prefixed commands list
    plugin_slash = tmp_path / "slash_plugin.json"
    payload_slash = _sample_plugin_payload()
    payload_slash["commands"] = ["/old"]
    plugin_slash.write_text(json.dumps(payload_slash, indent=2), encoding="utf-8")

    res_slash = sync_plugin_manifest(
        plugin_slash, ["alpha", "beta"], create_skills_key=False
    )
    assert res_slash.changed is True
    data_slash = json.loads(plugin_slash.read_text(encoding="utf-8"))
    assert data_slash["commands"] == ["/alpha", "/beta"]
    assert "skills" not in data_slash
    assert data_slash["name"] == "sample-org"
    assert data_slash["version"] == "1.2.3"

    # Style 2: bare commands list + existing skills list
    plugin_bare = tmp_path / "bare_plugin.json"
    payload_bare = _sample_plugin_payload()
    payload_bare["commands"] = ["old"]
    payload_bare["skills"] = ["old"]
    plugin_bare.write_text(json.dumps(payload_bare, indent=2), encoding="utf-8")

    res_bare = sync_plugin_manifest(plugin_bare, ["alpha", "beta"])
    assert res_bare.changed is True
    data_bare = json.loads(plugin_bare.read_text(encoding="utf-8"))
    assert data_bare["commands"] == ["alpha", "beta"]
    assert data_bare["skills"] == ["alpha", "beta"]
    assert data_bare["repository"] == "https://example.invalid/sample-org"


def test_plugin_manifest_fails_closed_on_invalid_json_or_schema(tmp_path: Path) -> None:
    bad_json = tmp_path / "malformed.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    res_malformed = sync_plugin_manifest(bad_json, ["alpha"])
    assert res_malformed.ok is False
    assert res_malformed.error

    non_object = tmp_path / "list_root.json"
    non_object.write_text('["alpha", "beta"]', encoding="utf-8")
    res_non_obj = sync_plugin_manifest(non_object, ["alpha"])
    assert res_non_obj.ok is False
    assert res_non_obj.error

    bad_skills = tmp_path / "bad_skills.json"
    bad_skills.write_text(json.dumps({"name": "x", "skills": "alpha"}), encoding="utf-8")
    res_bad_skills = sync_plugin_manifest(bad_skills, ["alpha"])
    assert res_bad_skills.ok is False
    assert res_bad_skills.error

    bad_commands = tmp_path / "bad_commands.json"
    bad_commands.write_text(
        json.dumps({"name": "x", "commands": {"alpha": True}}), encoding="utf-8"
    )
    res_bad_commands = sync_plugin_manifest(bad_commands, ["alpha"])
    assert res_bad_commands.ok is False
    assert res_bad_commands.error


def test_agents_sync_fails_closed_on_missing_or_corrupt_markers(tmp_path: Path) -> None:
    missing_file = tmp_path / "missing_AGENTS.md"
    res_missing = sync_agents_slash_commands(missing_file, ["alpha"])
    assert res_missing.ok is False
    assert res_missing.error

    cases = {
        "missing_start.md": f"Header\n`/alpha`\n{END_MARKER}\n",
        "missing_end.md": f"Header\n{START_MARKER}\n`/alpha`\n",
        "reversed.md": f"Header\n{END_MARKER}\n`/alpha`\n{START_MARKER}\n",
        "duplicate_start.md": (
            f"{START_MARKER}\n{START_MARKER}\n`/alpha`\n{END_MARKER}\n"
        ),
        "duplicate_end.md": (
            f"{START_MARKER}\n`/alpha`\n{END_MARKER}\n{END_MARKER}\n"
        ),
    }
    for filename, content in cases.items():
        path = tmp_path / filename
        path.write_text(content, encoding="utf-8")
        res = sync_agents_slash_commands(path, ["alpha"])
        assert res.ok is False, filename
        assert res.error, filename
        # Must not corrupt or rewrite invalid file.
        assert path.read_text(encoding="utf-8") == content


def test_local_ops_skills_inclusion_flag(tmp_path: Path) -> None:
    repo = _make_synthetic_repo(tmp_path, skills=("alpha",))
    _write_skill(repo, "local-only", local_ops=True)

    with_local = discover_slash_commands(repo, include_local_ops=True)
    without_local = discover_slash_commands(repo, include_local_ops=False)

    assert "/alpha" in with_local
    assert "/local-only" in with_local
    assert "/alpha" in without_local
    assert "/local-only" not in without_local

    rendered = render_slash_commands_block(without_local)
    assert "`/alpha`" in rendered
    assert "local-only" not in rendered


def test_live_repo_root_has_no_skills_sync_drift() -> None:
    repo_root = Path(__file__).resolve().parent.parent

    discovered = discover_slash_commands(repo_root, include_local_ops=False)
    on_disk = sorted(f"/{p.parent.name}" for p in (repo_root / "skills").glob("*/SKILL.md"))
    assert list(discovered) == on_disk

    report = verify_skills_sync_drift(repo_root, include_local_ops=False)
    assert report.schema_version == SCHEMA_VERSION
    assert report.ok is True
    assert report.drifted is False
    assert report.errors == ()
