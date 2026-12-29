"""Behavioral tests for SmartScripts Pack (5): Swarm Ops & Release Engineering (swarm/*)."""

from __future__ import annotations

import importlib
import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.smartscripts.library.swarm_packs import (
    PACK_HANDLERS,
    list_packs,
    main,
    run_pack,
    run_swarm_cost_and_gear_report,
    run_swarm_pr_triage_board,
    run_swarm_release_preflight,
    run_swarm_repo_onboard_audit,
    run_swarm_wave_readiness,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST_DIR = REPO_ROOT / "smartscripts" / "packs" / "swarm"

EXPECTED_PACK_IDS = [
    "swarm-wave-readiness",
    "swarm-pr-triage-board",
    "swarm-release-preflight",
    "swarm-cost-and-gear-report",
    "swarm-repo-onboard-audit",
]

REQUIRED_RESULT_KEYS = {
    "ok",
    "pack_id",
    "category",
    "cost_tier",
    "repo_root",
    "summary",
    "findings",
    "metrics",
    "markdown",
    "elapsed_ms",
}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )


def _init_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


def _assert_contract(res: dict[str, Any], pack_id: str) -> None:
    assert REQUIRED_RESULT_KEYS.issubset(res.keys())
    assert res["pack_id"] == pack_id
    assert res["category"] == "swarm"
    assert res["cost_tier"] == "s0_deterministic"
    assert isinstance(res["ok"], bool)
    assert isinstance(res["summary"], str) and res["summary"]
    assert isinstance(res["findings"], list)
    assert isinstance(res["metrics"], dict)
    assert isinstance(res["markdown"], str) and res["markdown"]
    assert isinstance(res["elapsed_ms"], (int, float))
    # Must be JSON-serializable
    json.dumps(res)


# ---------------------------------------------------------------------------
# Manifest & Registry Tests
# ---------------------------------------------------------------------------


def test_manifests_valid_and_entrypoints_resolve() -> None:
    assert set(list_packs()) == set(EXPECTED_PACK_IDS)
    for pack_id in EXPECTED_PACK_IDS:
        manifest_path = MANIFEST_DIR / f"{pack_id}.smartscript.json"
        assert manifest_path.exists(), f"Missing manifest: {manifest_path}"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert data["schema_version"] == "smartscript.v2"
        assert data["id"] == pack_id
        assert data["category"] == "swarm"
        assert data["cost_tier"] == "s0_deterministic"
        assert isinstance(data["name"], str) and data["name"]
        assert isinstance(data["description"], str) and data["description"]
        assert isinstance(data["tags"], list) and data["tags"]
        assert isinstance(data["input_schema"], dict)
        assert isinstance(data["stages"], list) and data["stages"]

        mod_path, fn_name = data["entrypoint"].split(":", 1)
        mod = importlib.import_module(mod_path)
        fn = getattr(mod, fn_name)
        assert callable(fn)
        assert PACK_HANDLERS[pack_id] is fn


# ---------------------------------------------------------------------------
# 1. swarm-wave-readiness
# ---------------------------------------------------------------------------


def test_wave_readiness_happy_path_and_disjoint_manifest(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    (repo / ".ops").mkdir()
    (repo / ".ops" / "fractalpus.json").write_text('{"autonomy": "balanced"}\n', encoding="utf-8")
    manifest = repo / "wave.json"
    manifest.write_text(
        json.dumps(
            {
                "workers": [
                    {"name": "w1", "owned_globs": ["src/alpha/*.py"]},
                    {"name": "w2", "owned_globs": ["src/beta/*.py"]},
                ]
            }
        ),
        encoding="utf-8",
    )

    res = run_swarm_wave_readiness(repo_root=repo, manifest_path=manifest, min_free_gb=0.01)
    _assert_contract(res, "swarm-wave-readiness")
    assert res["ok"] is True
    assert res["metrics"]["ops_config_valid"] is True
    assert res["metrics"]["manifest_overlap_count"] == 0
    assert res["metrics"]["manifest_slot_count"] == 2


def test_wave_readiness_detects_glob_overlap_and_low_disk(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    manifest = repo / "overlap.json"
    manifest.write_text(
        json.dumps(
            [
                {"id": "slot-a", "files": ["fractalpus/**"]},
                {"id": "slot-b", "files": ["fractalpus/smartscripts/swarm.py"]},
            ]
        ),
        encoding="utf-8",
    )

    res = run_swarm_wave_readiness(repo_root=repo, manifest_path=manifest, min_free_gb=1e9)
    _assert_contract(res, "swarm-wave-readiness")
    assert res["ok"] is False
    codes = {f["code"] for f in res["findings"]}
    assert "MANIFEST_GLOB_OVERLAP" in codes
    assert "LOW_DISK_SPACE" in codes


# ---------------------------------------------------------------------------
# 2. swarm-pr-triage-board
# ---------------------------------------------------------------------------


def test_pr_triage_board_graceful_degradation(tmp_path: Path) -> None:
    with patch(
        "fractalpus.smartscripts.library.swarm_packs._run_cmd",
        return_value=(127, "", "gh not found"),
    ):
        res = run_swarm_pr_triage_board(repo_root=tmp_path)
    _assert_contract(res, "swarm-pr-triage-board")
    assert res["ok"] is True
    assert res["metrics"]["degraded"] is True
    assert any(f["code"] == "GH_CLI_UNAVAILABLE" for f in res["findings"])


def test_pr_triage_board_orders_green_pending_blocked(tmp_path: Path) -> None:
    mock_prs = [
        {
            "number": 10,
            "title": "Failing PR",
            "headRefName": "feat/fail",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "UNSTABLE",
            "isDraft": False,
            "statusCheckRollup": [{"conclusion": "FAILURE"}],
            "closingIssuesReferences": [{"number": 101}],
            "url": "https://example.com/10",
            "updatedAt": "2026-12-29T00:00:00Z",
        },
        {
            "number": 11,
            "title": "Pending PR",
            "headRefName": "feat/pending",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "BLOCKED",
            "isDraft": False,
            "statusCheckRollup": [{"status": "IN_PROGRESS", "conclusion": None}],
            "closingIssuesReferences": [],
            "url": "https://example.com/11",
            "updatedAt": "2026-12-29T00:00:00Z",
        },
        {
            "number": 12,
            "title": "Green PR",
            "headRefName": "feat/green",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "isDraft": False,
            "statusCheckRollup": [{"conclusion": "SUCCESS"}],
            "closingIssuesReferences": [{"number": 102}],
            "url": "https://example.com/12",
            "updatedAt": "2026-12-29T00:00:00Z",
        },
        {
            "number": 9,
            "title": "Draft PR",
            "headRefName": "feat/draft",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "DRAFT",
            "isDraft": True,
            "statusCheckRollup": [{"conclusion": "SUCCESS"}],
            "closingIssuesReferences": [],
            "url": "https://example.com/9",
            "updatedAt": "2026-12-29T00:00:00Z",
        },
    ]
    with patch(
        "fractalpus.smartscripts.library.swarm_packs._run_cmd",
        return_value=(0, json.dumps(mock_prs), ""),
    ):
        res = run_swarm_pr_triage_board(repo_root=tmp_path, repo="owner/repo")

    _assert_contract(res, "swarm-pr-triage-board")
    assert res["ok"] is True
    assert res["metrics"]["degraded"] is False
    assert res["metrics"]["recommended_merge_order"] == [12, 11, 9, 10]
    assert res["metrics"]["green_ready_count"] == 1
    assert res["metrics"]["pending_count"] == 1
    assert res["metrics"]["blocked_count"] == 2


# ---------------------------------------------------------------------------
# 3. swarm-release-preflight
# ---------------------------------------------------------------------------


def _write_release_files(repo: Path, py_ver: str, plug_ver: str, cl_ver: str) -> None:
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "{py_ver}"\n',
        encoding="utf-8",
    )
    (repo / "plugin.json").write_text(
        json.dumps({"name": "demo", "version": plug_ver}),
        encoding="utf-8",
    )
    (repo / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [Unreleased]\n\n- WIP\n\n## [{cl_ver}] - 2026-12-29\n\n- Release\n",
        encoding="utf-8",
    )


def test_release_preflight_green_and_tag_collision(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    _write_release_files(repo, "1.2.3", "1.2.3", "1.2.3")
    _git(repo, "add", "pyproject.toml", "plugin.json", "CHANGELOG.md")
    _git(repo, "commit", "-m", "release 1.2.3")

    res_ok = run_swarm_release_preflight(repo_root=repo, expected_version="1.2.3")
    _assert_contract(res_ok, "swarm-release-preflight")
    assert res_ok["ok"] is True
    assert res_ok["metrics"]["resolved_version"] == "1.2.3"
    assert res_ok["metrics"]["tag_exists"] is False

    # Now create the tag and verify collision is caught
    _git(repo, "tag", "v1.2.3")
    res_tag = run_swarm_release_preflight(repo_root=repo, expected_version="1.2.3")
    assert res_tag["ok"] is False
    assert any(f["code"] == "TAG_ALREADY_EXISTS" for f in res_tag["findings"])


def test_release_preflight_version_mismatch_and_dirty_tree(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    _write_release_files(repo, "1.2.3", "1.2.4", "1.2.3")

    res = run_swarm_release_preflight(repo_root=repo)
    _assert_contract(res, "swarm-release-preflight")
    assert res["ok"] is False
    codes = {f["code"] for f in res["findings"]}
    assert "VERSION_MISMATCH" in codes
    assert "DIRTY_WORKING_TREE" in codes


# ---------------------------------------------------------------------------
# 4. swarm-cost-and-gear-report
# ---------------------------------------------------------------------------


def test_cost_and_gear_report_empty_and_populated(tmp_path: Path) -> None:
    # Empty / missing .ops
    res_empty = run_swarm_cost_and_gear_report(repo_root=tmp_path)
    _assert_contract(res_empty, "swarm-cost-and-gear-report")
    assert res_empty["ok"] is True
    assert res_empty["metrics"]["total_invocations"] == 0

    # Populated .ops with malformed lines + shifts
    ops = tmp_path / ".ops"
    (ops / "shifts" / "l1").mkdir(parents=True)
    (ops / "routing_ledger.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"gear": "s0_deterministic"}),
                json.dumps({"gear": "s0"}),
                json.dumps({"tier": "s1_jev"}),
                json.dumps({"cost_tier": "s2_llm"}),
                "{not-valid-json",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (ops / "jev_receipts.jsonl").write_text(
        json.dumps({"model": "jev-1.16.0"}) + "\n",
        encoding="utf-8",
    )
    (ops / "shifts" / "l1" / "shift1.json").write_text(
        json.dumps({"status": "active"}), encoding="utf-8"
    )
    (ops / "shifts" / "l1" / "shift2.json").write_text(
        json.dumps({"status": "retired"}), encoding="utf-8"
    )

    res = run_swarm_cost_and_gear_report(repo_root=tmp_path)
    _assert_contract(res, "swarm-cost-and-gear-report")
    assert res["ok"] is True
    assert res["metrics"]["s0_invocations"] == 2
    assert res["metrics"]["s1_invocations"] == 2
    assert res["metrics"]["s2_invocations"] == 1
    assert res["metrics"]["active_shifts"] == 1
    assert res["metrics"]["retired_shifts"] == 1
    assert res["metrics"]["malformed_lines"] == 1


# ---------------------------------------------------------------------------
# 5. swarm-repo-onboard-audit
# ---------------------------------------------------------------------------


def _create_brownfield_repo(tmp_path: Path) -> Path:
    repo = _init_git_repo(tmp_path)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "app"\n[tool.pytest.ini_options]\n', encoding="utf-8"
    )
    (repo / "package.json").write_text(
        json.dumps({"devDependencies": {"vitest": "^2.0.0"}}), encoding="utf-8"
    )
    (repo / "CLAUDE.md").write_text("# Old rules\n", encoding="utf-8")
    (repo / ".gitlab-ci.yml").write_text("stages:\n  - test\n", encoding="utf-8")
    return repo


def test_repo_onboard_audit_brownfield_repo(tmp_path: Path) -> None:
    repo = _create_brownfield_repo(tmp_path)

    res = run_swarm_repo_onboard_audit(repo_root=repo)
    _assert_contract(res, "swarm-repo-onboard-audit")
    assert res["ok"] is True
    m = res["metrics"]
    assert "Python" in m["languages"]
    assert "JavaScript/TypeScript" in m["languages"]
    assert "pytest" in m["test_runners"]
    assert "vitest" in m["test_runners"]
    assert "CLAUDE.md" in m["legacy_ai_rules"]
    assert ".gitlab-ci.yml" in m["ci_workflows"]
    assert m["git_commit_count"] >= 1
    assert m["recommended_autonomy_profile"] == "balanced"
    assert "/exorcise" in m["recommended_commands"]


# ---------------------------------------------------------------------------
# CLI & Dispatcher Tests
# ---------------------------------------------------------------------------


def test_run_pack_unknown_raises() -> None:
    with pytest.raises(KeyError):
        run_pack("swarm-does-not-exist")


def test_cli_modes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # --list
    assert main(["--list"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out["packs"]) == set(EXPECTED_PACK_IDS)

    # --pack with --format markdown
    assert (
        main(
            [
                "--pack",
                "swarm-cost-and-gear-report",
                "--repo-root",
                str(tmp_path),
                "--format",
                "markdown",
            ]
        )
        == 0
    )
    md = capsys.readouterr().out
    assert "# Swarm Cost & Gear Report" in md

    # --all (on empty tmp_path, release-preflight blocks -> exit 1, still valid JSON)
    with patch(
        "fractalpus.smartscripts.library.swarm_packs._run_cmd",
        return_value=(1, "", "not a git repo"),
    ):
        rc = main(["--all", "--repo-root", str(tmp_path), "--format", "json"])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["results"]) == 5
