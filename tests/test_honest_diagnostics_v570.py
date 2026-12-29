"""Behavioral checks for diagnostics, capability discovery and shipped configuration."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from fractalpus import cli, doctor, live_probes, organ_activation_audit
from fractalpus.onboarding.starter_config import render_starter_config

ROOT = Path(__file__).resolve().parents[1]


def test_shipped_config_is_unambiguous_and_has_no_file_count_thresholds():
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            assert key not in result, f"duplicate JSON key {key!r}"
            assert key not in {
                "sniper_max_files",
                "skip_trivial_under_files",
                "min_epic_files",
            }
            result[key] = value
        return result

    raw = (ROOT / "fractalpus.config.json").read_text(encoding="utf-8")
    cfg = json.loads(raw, object_pairs_hook=unique_object)
    assert cfg["embedded_llm"]["daily_budget_usd"] is None


def test_retired_threshold_absent_from_package_and_living_docs():
    sources = (ROOT / "fractalpus").rglob("*.py")
    docs = (
        "README.md",
        "llms.txt",
        "docs/AGENT-SETUP.md",
        "docs/ARCHITECTURE.md",
        "docs/CAPABILITIES-AND-ROADMAP.md",
        "docs/ROADMAP.md",
        "scripts/config_loader.py",
    )
    paths = [*sources, *(ROOT / doc for doc in docs)]
    for path in paths:
        text = path.read_text(encoding="utf-8").lower()
        assert "sniper_max_files" not in text, path
        assert "max_sniper_files" not in text, path


def test_rendered_starter_config_retains_custom_settings():
    text = render_starter_config(org_name="Example", github_repo="example/app")
    config = json.loads(text)
    assert set(config) == {"schema_version", "org_name", "models", "topology", "github"}
    assert config["org_name"] == "Example"
    assert config["github"]["repo"] == "example/app"
    assert len(text.splitlines()) < 30


def test_no_invocations_cannot_pass_activation_audit(tmp_path, capsys):
    rc = organ_activation_audit.main(["--repo", str(tmp_path), "--no-init", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert rc == report["exit_code"] == 1
    assert report["ok"] is False
    assert report["summary"]["active_live"] == 0
    assert report["effective_work_gate"]["passed"] is False
    assert report["organs"]
    for organ in report["organs"]:
        assert organ["invoked"] == 0
        assert organ["verdict"] != "ACTIVE_LIVE"
        if organ["required"] and organ["verdict"] != "OPTIONAL_UNMERGED":
            assert organ["id"] in report["failing_organs"]


def test_doctor_check_without_id_runs_suite(tmp_path, capsys):
    rc = cli.main(["doctor", "--repo", str(tmp_path), "--check", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert rc == (0 if report["ok"] else 1)
    names = {row["name"] for row in report["checks"]}
    assert {"config.schema_valid", "hooks.stripped_path_canary"} <= names
    assert "hook.wire_lexicon" not in {probe.id for probe in live_probes.PROBE_SPECS}


def test_doctor_check_single_id_and_invalid_id(tmp_path, capsys):
    args = ["doctor", "--repo", str(tmp_path), "--json", "--check"]
    rc = cli.main([*args, "lock.upgrade_stale"])
    report = json.loads(capsys.readouterr().out)
    assert rc == report["exit_code"] == 0
    assert [check["id"] for check in report["checks"]] == ["lock.upgrade_stale"]

    rc = cli.main([*args, "nonexistent.id"])
    report = json.loads(capsys.readouterr().out)
    assert rc == report["exit_code"] != 0
    (error,) = report["checks"]
    assert error["status"] == "error"
    assert set(error["evidence"]["valid_checks"]) == set(doctor.CHECK_IDS)


def test_status_tree_matches_json_without_a_mission(tmp_path, capsys):
    shifts = tmp_path / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    now = datetime.now(timezone.utc).isoformat()
    for name, updated in (("a", now), ("b", "2020-01-01T00:00:00Z"), ("c", now)):
        card = {"conversation_id": name, "status": "working", "updated_utc": updated}
        (shifts / f"{name}.json").write_text(json.dumps(card), encoding="utf-8")
    # A completion supersedes the matching top-level working card.
    (shifts / "c").mkdir()
    (shifts / "c" / "DONE.json").write_text(
        '{"conversation_id": "c", "status": "done"}', encoding="utf-8"
    )

    args = ["status", "--repo", str(tmp_path)]
    assert cli.main([*args, "--json"]) == 0
    progress = json.loads(capsys.readouterr().out)["status_reader"]["progress"]
    assert (
        progress["total"],
        progress["done"],
        progress["working"],
        progress["stale"],
    ) == (3, 1, 1, 1)
    assert cli.main([*args, "--tree"]) == 0
    tree = capsys.readouterr().out
    assert (
        "{done}/{total} done, {working} working, {stale} stale, {stuck} stuck".format(
            **progress
        )
        in tree
    )


def test_demo_lists_all_nested_packs(capsys):
    args = ["demo", "--repo-root", str(ROOT)]
    assert cli.main([*args, "--json"]) == 0
    packs = json.loads(capsys.readouterr().out)["smartscripts"]["packs"]
    base = ROOT / "smartscripts" / "packs"
    paths = {p.relative_to(base).as_posix() for p in base.rglob("*.smartscript.json")}
    assert len(packs) == len(paths) >= 51
    assert {pack["path"] for pack in packs} == paths
    assert cli.main([*args, "--list"]) == 0
    listing = capsys.readouterr().out
    assert all(f"{pack['id']} ({pack['path']})" in listing for pack in packs)


def test_capabilities_agree_for_off_path_codex_and_antigravity_marker(
    tmp_path, monkeypatch, capsys
):
    (tmp_path / ".antigravity").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("CODEX_CLI_PATH", sys.executable)
    cli.main(["capabilities", "--repo", str(tmp_path), "--json"])
    report = json.loads(capsys.readouterr().out)
    discovery = report["capability_discovery"]
    codex = report["peer_reviewers"]["providers"]["codex"]
    harnesses = discovery["harnesses"]
    assert codex["cli_available"] is codex["available"] is True
    assert harnesses["codex"]["binary_available"] is True
    for name in ("codex", "antigravity"):
        assert harnesses[name]["detected"] is True
        assert name in discovery["detected_harnesses"]
    assert harnesses["antigravity"]["binary_available"] is False
