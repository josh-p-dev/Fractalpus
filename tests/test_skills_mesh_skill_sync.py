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

    report = sync_skills_surface(repo, create_skills_key=True)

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
    initial_sync = sync_skills_surface(repo, create_skills_key=True)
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


def test_incomplete_discovery_aborts_publication_and_preserves_targets(
    tmp_path: Path,
) -> None:
    repo = _make_synthetic_repo(tmp_path, skills=("alpha", "beta"))
    agents_path = repo / "rules" / "AGENTS.md"
    plugin_path = repo / "plugin.json"
    agents_before = agents_path.read_bytes()
    plugin_before = plugin_path.read_bytes()

    # Corrupt frontmatter in a discovered skill file.
    bad_skill = repo / "skills" / "broken-skill" / "SKILL.md"
    bad_skill.parent.mkdir(parents=True, exist_ok=True)
    bad_skill.write_text("---\nname: [unterminated\n---\n", encoding="utf-8")

    report = sync_skills_surface(repo, create_skills_key=True)
    assert report.ok is False
    assert report.drifted is False
    assert report.diagnostics
    assert report.errors
    assert report.results == ()
    assert agents_path.read_bytes() == agents_before
    assert plugin_path.read_bytes() == plugin_before


def test_invalid_skill_name_cannot_corrupt_agents_markers(tmp_path: Path) -> None:
    malicious_name = f"evil`\n{END_MARKER}\n`injected"
    repo = _make_synthetic_repo(tmp_path, skills=("alpha",))
    agents_path = repo / "rules" / "AGENTS.md"
    plugin_path = repo / "plugin.json"
    agents_before = agents_path.read_bytes()
    plugin_before = plugin_path.read_bytes()

    evil_skill = repo / "skills" / "evil" / "SKILL.md"
    evil_skill.parent.mkdir(parents=True, exist_ok=True)
    evil_skill.write_text(
        f"---\nname: |\n  {malicious_name.replace(chr(10), chr(10) + '  ')}\n---\n",
        encoding="utf-8",
    )

    report = sync_skills_surface(repo)
    assert report.ok is False
    assert report.diagnostics
    assert agents_path.read_bytes() == agents_before
    assert plugin_path.read_bytes() == plugin_before

    direct_agents = sync_agents_slash_commands(agents_path, [malicious_name])
    assert direct_agents.ok is False
    assert direct_agents.error
    assert agents_path.read_text(encoding="utf-8").count(END_MARKER) == 1

    direct_plugin = sync_plugin_manifest(plugin_path, [malicious_name])
    assert direct_plugin.ok is False
    assert direct_plugin.error
    assert plugin_path.read_bytes() == plugin_before


def test_concurrent_syncs_serialize_cleanly_without_corrupt_state(
    tmp_path: Path,
) -> None:
    import threading

    repo = _make_synthetic_repo(tmp_path, skills=("alpha", "beta"))
    errors: list[str] = []
    barrier = threading.Barrier(4)

    def _worker() -> None:
        barrier.wait()
        report = sync_skills_surface(repo, create_skills_key=True)
        if not report.ok:
            errors.extend(report.errors)

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    final_check = verify_skills_sync_drift(repo)
    assert final_check.ok is True
    assert final_check.drifted is False
    plugin_data = json.loads((repo / "plugin.json").read_text(encoding="utf-8"))
    assert plugin_data["skills"] == ["alpha", "beta"]


def test_missing_skills_dir_and_slash_name_fail_closed(tmp_path: Path) -> None:
    empty_repo = tmp_path / "no-skills-dir"
    rules_dir = empty_repo / "rules"
    rules_dir.mkdir(parents=True)
    agents = rules_dir / "AGENTS.md"
    original = f"# Header\n{START_MARKER}\n`/keep`\n{END_MARKER}\n"
    agents.write_text(original, encoding="utf-8")

    missing_report = sync_skills_surface(empty_repo)
    assert missing_report.ok is False
    assert missing_report.errors
    assert agents.read_text(encoding="utf-8") == original

    bad_name_repo = _make_synthetic_repo(tmp_path / "bad-name", skills=("alpha",))
    slash_skill = bad_name_repo / "skills" / "slash-only" / "SKILL.md"
    slash_skill.parent.mkdir(parents=True, exist_ok=True)
    slash_skill.write_text('---\nname: "/"\n---\n', encoding="utf-8")
    bad_agents_before = (bad_name_repo / "rules" / "AGENTS.md").read_bytes()
    bad_report = sync_skills_surface(bad_name_repo)
    assert bad_report.ok is False
    assert bad_report.diagnostics
    assert (bad_name_repo / "rules" / "AGENTS.md").read_bytes() == bad_agents_before


def test_plugin_check_only_honors_create_skills_key(tmp_path: Path) -> None:
    plugin_path = tmp_path / "plugin.json"
    plugin_path.write_text(json.dumps(_sample_plugin_payload(), indent=2), encoding="utf-8")
    check_res = sync_plugin_manifest(
        plugin_path, ["alpha"], check_only=True, create_skills_key=True
    )
    assert check_res.ok is False
    assert check_res.changed is True
    assert "skills" not in json.loads(plugin_path.read_text(encoding="utf-8"))


def test_directory_target_fails_fast_without_deadlock(tmp_path: Path) -> None:
    repo = _make_synthetic_repo(tmp_path, skills=("alpha",))
    report = verify_skills_sync_drift(repo, plugin_path=repo)
    assert report.ok is False
    assert any("directory" in err.lower() for err in report.errors)


def test_preflight_prevents_partial_publication_on_bad_plugin(tmp_path: Path) -> None:
    repo = _make_synthetic_repo(tmp_path, skills=("alpha", "beta"))
    agents_path = repo / "rules" / "AGENTS.md"
    plugin_path = repo / "plugin.json"
    agents_before = agents_path.read_bytes()
    plugin_path.write_text("{corrupt json", encoding="utf-8")

    report = sync_skills_surface(repo)
    assert report.ok is False
    assert report.errors
    assert agents_path.read_bytes() == agents_before


def test_bundled_command_identity_independent_of_include_local_ops(
    tmp_path: Path,
) -> None:
    repo = _make_synthetic_repo(tmp_path, skills=("alpha",))
    # Divergent frontmatter name on a bundled skill must keep directory name.
    (repo / "skills" / "alpha" / "SKILL.md").write_text(
        "---\nname: alias\n---\n\n# alpha\n", encoding="utf-8"
    )
    without_local = discover_slash_commands(repo, include_local_ops=False)
    with_local = discover_slash_commands(repo, include_local_ops=True)
    assert without_local == ["/alpha"]
    assert with_local == ["/alpha"]


def test_rollback_restores_agents_when_plugin_replace_fails(
    tmp_path: Path, monkeypatch
) -> None:
    import os

    repo = _make_synthetic_repo(tmp_path, skills=("alpha", "beta"))
    agents_path = repo / "rules" / "AGENTS.md"
    plugin_path = repo / "plugin.json"
    agents_before = agents_path.read_bytes()
    plugin_data = _sample_plugin_payload()
    plugin_data["skills"] = ["stale"]
    plugin_path.write_text(json.dumps(plugin_data, indent=2) + "\n", encoding="utf-8")
    plugin_before = plugin_path.read_bytes()

    real_replace = os.replace

    def _fail_on_plugin(src: str, dst: str) -> None:
        if Path(dst).resolve() == plugin_path.resolve():
            raise PermissionError("simulated plugin lock")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_on_plugin)
    report = sync_skills_surface(repo)
    assert report.ok is False
    assert agents_path.read_bytes() == agents_before
    assert plugin_path.read_bytes() == plugin_before


def test_rollback_refuses_to_overwrite_concurrent_edit(
    tmp_path: Path, monkeypatch
) -> None:
    import os

    repo = _make_synthetic_repo(tmp_path, skills=("alpha", "beta"))
    agents_path = repo / "rules" / "AGENTS.md"
    plugin_path = repo / "plugin.json"
    plugin_data = _sample_plugin_payload()
    plugin_data["skills"] = ["stale"]
    plugin_path.write_text(json.dumps(plugin_data, indent=2) + "\n", encoding="utf-8")

    real_replace = os.replace
    concurrent_note = "\n<!-- concurrent user edit -->\n"

    def _edit_then_fail(src: str, dst: str) -> None:
        if Path(dst).resolve() == plugin_path.resolve():
            agents_path.write_text(
                agents_path.read_text(encoding="utf-8") + concurrent_note,
                encoding="utf-8",
            )
            raise PermissionError("simulated plugin lock")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _edit_then_fail)
    report = sync_skills_surface(repo)
    assert report.ok is False
    assert concurrent_note in agents_path.read_text(encoding="utf-8")
    assert any("rollback conflict" in err.lower() for err in report.errors)


def test_check_mode_and_default_apply_agree_and_missing_repo_fails(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "does-not-exist"
    missing_report = verify_skills_sync_drift(missing)
    assert missing_report.ok is False
    assert missing_report.errors

    repo = _make_synthetic_repo(tmp_path, skills=("alpha",))
    # Sync AGENTS.md once, leaving plugin.json without a "skills" key.
    sync_agents_slash_commands(repo / "rules" / "AGENTS.md", ["alpha"])
    plugin_before = (repo / "plugin.json").read_bytes()

    check_report = verify_skills_sync_drift(repo)
    apply_report = sync_skills_surface(repo)
    assert check_report.ok is True
    assert check_report.drifted is False
    assert apply_report.ok is True
    assert apply_report.drifted is False
    assert (repo / "plugin.json").read_bytes() == plugin_before
