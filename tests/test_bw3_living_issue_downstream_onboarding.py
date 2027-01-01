"""Clean-room E2E tests for BW-3 downstream Living GitHub Memory onboarding."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from fractalpus.cartridges.portable_packager import export_portable_cartridge
from fractalpus.commands.init_smartscripts_cell import (
    _seed_repos_for_upgrade,
    cmd_init_with_smartscripts,
)
from fractalpus.smartscripts.compiler import refresh_capability_index
from fractalpus.smartscripts.living_issue_pack_seeder import (
    LIVING_ISSUE_SMARTSCRIPT_IDS,
    LIVING_ISSUE_TEMPLATE_FILES,
    materialize_living_issue_packs,
    stamp_living_issue_templates,
)


def _git_init(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "init", str(repo_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def _build_init_args(repo_dir: Path, *, force: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        repo_dir=str(repo_dir),
        project="CleanRoomApp",
        mission="Verify Living GitHub Memory onboarding.",
        github_repo="",
        worktree_root="",
        ops_runtime_dir="",
        interactive=False,
        yes=True,
        non_interactive=True,
        no_consent=True,
        autonomy="balanced",
        autopilot=None,
        auto_upgrade=None,
        release_train=None,
        ghost_hands=None,
        adhoc_mode=None,
        auto=False,
        no_profile=False,
        preset="",
        airgap=True,
        codex_hooks=False,
        bootstrap_main=False,
        force=force,
        no_smartscripts=False,
        skip_native_binaries=True,
        install_native=False,
        json=False,
    )


def _create_template_fixtures(templates_dir: Path) -> None:
    templates_dir.mkdir(parents=True, exist_ok=True)
    for filename in LIVING_ISSUE_TEMPLATE_FILES:
        stem = filename.removesuffix(".yml")
        content = (
            f"name: Living {stem}\n"
            f"description: Structured {stem} template for Living GitHub Memory\n"
            "body:\n"
            "  - type: textarea\n"
            "    id: summary\n"
            "    attributes:\n"
            f"      label: {stem.title()} Summary\n"
        )
        (templates_dir / filename).write_text(content, encoding="utf-8")


def _create_pack_fixtures(packs_dir: Path) -> None:
    packs_dir.mkdir(parents=True, exist_ok=True)
    for skill_id in LIVING_ISSUE_SMARTSCRIPT_IDS:
        payload = {
            "skill_id": skill_id,
            "workflow_name": skill_id.replace("-", " ").title(),
            "description": f"Clean-room bundled fallback pack for {skill_id}.",
            "version": 1,
            "enabled": True,
            "steps": [],
        }
        (packs_dir / f"{skill_id}.smartscript.json").write_text(
            json.dumps(payload, indent=2) + "\n",
            encoding="utf-8",
        )


def test_clean_room_downstream_init_inherits_living_github_culture(tmp_path: Path) -> None:
    repo = tmp_path / "downstream_repo"
    _git_init(repo)

    rc = cmd_init_with_smartscripts(_build_init_args(repo))
    assert rc == 0

    agents_text = (repo / "AGENTS.md").read_text(encoding="utf-8")
    assert "<!-- FRACTALPUS:MANAGED:START -->" in agents_text
    assert "<!-- FRACTALPUS:MANAGED:END -->" in agents_text
    assert "### Living GitHub Memory" in agents_text

    pcp_text = (repo / ".ops" / "pcp" / "project.md").read_text(encoding="utf-8")
    assert "Living GitHub Memory" in pcp_text

    templates_dir = tmp_path / "fixtures" / "ISSUE_TEMPLATE"
    _create_template_fixtures(templates_dir)
    stamp_receipt = stamp_living_issue_templates(repo, templates_dir=templates_dir)
    assert stamp_receipt["ok"] is True
    assert sorted(stamp_receipt["stamped"]) == sorted(LIVING_ISSUE_TEMPLATE_FILES)
    for filename in LIVING_ISSUE_TEMPLATE_FILES:
        dst = repo / ".github" / "ISSUE_TEMPLATE" / filename
        assert dst.is_file()
        assert dst.read_text(encoding="utf-8").strip()

    packs_dir = tmp_path / "fixtures" / "living_issue"
    _create_pack_fixtures(packs_dir)
    store_dir = repo / ".ops" / "smartscripts"
    mat_receipt = materialize_living_issue_packs(
        store_dir,
        fallback_packs_dir=packs_dir,
    )
    assert mat_receipt["ok"] is True
    assert mat_receipt["source"] == "bundled_fallback"
    assert sorted(mat_receipt["seeded"]) == sorted(LIVING_ISSUE_SMARTSCRIPT_IDS)

    index_path = refresh_capability_index(store_dir)
    index_data = json.loads(index_path.read_text(encoding="utf-8"))
    raw_entries = index_data.get("skills") or index_data.get("capabilities") or []
    indexed_ids = {
        str(item.get("skill_id") or item.get("id") or "")
        for item in raw_entries
        if isinstance(item, dict)
    }
    for skill_id in LIVING_ISSUE_SMARTSCRIPT_IDS:
        assert skill_id in indexed_ids


def test_missing_dirs_fail_open_with_honest_receipt(tmp_path: Path) -> None:
    repo = tmp_path / "empty_repo"
    repo.mkdir()
    missing_templates = tmp_path / "no_such_templates"
    missing_packs = tmp_path / "no_such_packs"

    tmpl_receipt = stamp_living_issue_templates(repo, templates_dir=missing_templates)
    assert tmpl_receipt["ok"] is True
    assert tmpl_receipt["stamped"] == []
    assert sorted(tmpl_receipt["missing"]) == sorted(LIVING_ISSUE_TEMPLATE_FILES)

    pack_receipt = materialize_living_issue_packs(
        repo / ".ops" / "smartscripts",
        fallback_packs_dir=missing_packs,
    )
    assert pack_receipt["ok"] is True
    assert pack_receipt["source"] == "none"
    assert pack_receipt["seeded"] == []
    assert sorted(pack_receipt["missing"]) == sorted(LIVING_ISSUE_SMARTSCRIPT_IDS)


def test_non_clobbering_upgrade_and_reinit_preserves_sentinel(tmp_path: Path) -> None:
    repo = tmp_path / "upgrade_repo"
    _git_init(repo)
    assert cmd_init_with_smartscripts(_build_init_args(repo)) == 0

    templates_dir = tmp_path / "fixtures" / "ISSUE_TEMPLATE"
    _create_template_fixtures(templates_dir)
    stamp_living_issue_templates(repo, templates_dir=templates_dir)

    epic_path = repo / ".github" / "ISSUE_TEMPLATE" / "epic.yml"
    sentinel = "# CUSTOM_SENTINEL_BW3_KEEP_ME"
    epic_path.write_text(
        epic_path.read_text(encoding="utf-8") + f"\n{sentinel}\n",
        encoding="utf-8",
    )

    re_stamp = stamp_living_issue_templates(repo, templates_dir=templates_dir, force=False)
    assert "epic.yml" in re_stamp["skipped"]
    assert sentinel in epic_path.read_text(encoding="utf-8")

    upgrade_args = argparse.Namespace(all_repos=False, repo=str(repo))
    upgrade_receipt = _seed_repos_for_upgrade(upgrade_args)
    assert upgrade_receipt.get("ok") is True
    assert sentinel in epic_path.read_text(encoding="utf-8")

    force_stamp = stamp_living_issue_templates(repo, templates_dir=templates_dir, force=True)
    assert "epic.yml" in force_stamp["stamped"]
    assert sentinel not in epic_path.read_text(encoding="utf-8")


def test_portable_cartridge_export_includes_issue_templates(tmp_path: Path) -> None:
    repo = tmp_path / "cartridge_src"
    _git_init(repo)
    (repo / "AGENTS.md").write_text("# Sample Agents\n", encoding="utf-8")
    templates_dir = tmp_path / "fixtures" / "ISSUE_TEMPLATE"
    _create_template_fixtures(templates_dir)
    stamp_living_issue_templates(repo, templates_dir=templates_dir)

    bundle_path = tmp_path / "out_bundle.json"
    receipt = export_portable_cartridge(repo, bundle_path, name="living-sample")
    assert receipt.ok is True

    by_path = {entry.rel_path: entry.category for entry in receipt.manifest.files}
    for filename in LIVING_ISSUE_TEMPLATE_FILES:
        rel = f".github/ISSUE_TEMPLATE/{filename}"
        assert rel in by_path
        assert by_path[rel] == "template"


def test_default_discovery_when_bw2_assets_present(tmp_path: Path) -> None:
    from fractalpus.commands.cli_cells._shared import find_plugin_root

    plugin_root = find_plugin_root()
    repo = tmp_path / "default_discovery_repo"
    repo.mkdir()

    default_templates = plugin_root / "templates" / "github" / "ISSUE_TEMPLATE"
    if default_templates.is_dir():
        receipt = stamp_living_issue_templates(repo)
        assert receipt["ok"] is True
        for filename in LIVING_ISSUE_TEMPLATE_FILES:
            assert (repo / ".github" / "ISSUE_TEMPLATE" / filename).is_file()

    default_packs = plugin_root / "smartscripts" / "packs" / "living_issue"
    if default_packs.is_dir():
        receipt = materialize_living_issue_packs(repo / ".ops" / "smartscripts")
        assert receipt["ok"] is True
        assert sorted(receipt["seeded"]) == sorted(LIVING_ISSUE_SMARTSCRIPT_IDS)
