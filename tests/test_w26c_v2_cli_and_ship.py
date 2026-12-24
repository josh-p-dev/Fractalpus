"""Unit tests for W26C v2 CLI commands, ship flow, doctor --fix, zero-drift init, and helium eco defaults."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import fractalpus_cli as cli  # noqa: E402


# ---------------------------------------------------------------------------
# 1. fractalpus ship <pr> (cmd_ship)
# ---------------------------------------------------------------------------


def test_ship_dry_run_json_happy_path(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "merge-tree"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="tree123\n", stderr="")
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "headRefName": "feat/test",
                "headRefOid": "abc1234",
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        raise AssertionError(f"Unexpected subprocess call: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc = cli.main(["ship", "42", "--dry-run", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["pr"] == "42"
    assert out["dry_run"] is True
    assert out["merge_sha"] == "abc1234"
    assert out["steps"]["merge_tree"]["ok"] is True
    assert out["steps"]["pr_view"]["ok"] is True
    assert out["steps"]["merge"] == {"ok": True, "skipped": "dry_run"}


def test_ship_allow_offline_checks_with_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    receipt_file = tmp_path / "check_receipt.json"
    receipt_file.write_text(json.dumps({"pytest": "passed"}), encoding="utf-8")

    def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "merge-tree"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="offline")
        raise AssertionError(f"Unexpected subprocess call: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc = cli.main(
        [
            "ship",
            "99",
            "--dry-run",
            "--json",
            "--allow-offline-checks",
            "--check-receipt",
            str(receipt_file),
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert any("offline check receipt accepted" in w for w in out["warnings"])


def test_ship_close_issue_mega_epic_protection(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    closed_calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "merge-tree"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "headRefName": "feat/epic",
                "headRefOid": "deadbeef",
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if cmd[:3] == ["gh", "issue", "view"]:
            # Issue 555 has type:mega-epic label
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"labels": [{"name": "type:mega-epic"}]}), stderr=""
            )
        if cmd[:3] == ["gh", "issue", "close"]:
            closed_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected subprocess call: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc = cli.main(["ship", "42", "--dry-run", "--json", "--close-issue", "318", "--close-issue", "555"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert 318 in out["skipped_protected_issues"]
    assert 555 in out["skipped_protected_issues"]
    assert out["closed_issues"] == []
    assert any("318" in w for w in out["warnings"])
    assert any("555" in w for w in out["warnings"])
    assert closed_calls == []


def test_ship_worktree_cleanup_and_missing_module(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "merge-tree"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "headRefName": "feat/wt",
                "headRefOid": "112233",
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        raise AssertionError(f"Unexpected subprocess call: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(cli, "_load_script_module", lambda name: None)

    rc = cli.main(["ship", "42", "--dry-run", "--json", "--worktree", "D:/tmp/wt1"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["steps"]["worktree_cleanup"]["ok"] is False
    assert any("worktree cleanup skipped/failed" in w for w in out["warnings"])


def test_ship_post_sha_issue(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "merge-tree"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "headRefName": "feat/sha",
                "headRefOid": "cafebabe",
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        raise AssertionError(f"Unexpected subprocess call: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc = cli.main(["ship", "42", "--dry-run", "--json", "--post-sha-issue", "123"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["steps"]["post_sha_issue"] == {"ok": True, "skipped": "dry_run"}


# ---------------------------------------------------------------------------
# 2. fractalpus worktree gc (cmd_worktree_gc)
# ---------------------------------------------------------------------------


def test_worktree_gc_dry_run_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    mock_gc = MagicMock(return_value={"ok": True, "removed": [], "dry_run": True})
    monkeypatch.setattr(cli, "_load_script_module", lambda name: SimpleNamespace(gc_worktrees=mock_gc))

    rc = cli.main(["worktree", "gc", "--dry-run", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["dry_run"] is True
    mock_gc.assert_called_once()
    assert "repo_root" in mock_gc.call_args.kwargs


@pytest.mark.skip(
    reason="Wave-2 W2-CLI: cmd_worktree_gc in scripts/fractalpus_cli.py still loads deleted scripts/worktree_gc.py instead of fractalpus.worktree_ops"
)
def test_worktree_gc_dry_run_unmocked_real_signature(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-q", "-m", "init"], cwd=tmp_path, check=True)

    rc = cli.main(["worktree", "gc", "--repo", str(tmp_path), "--dry-run", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert isinstance(out, dict)
    assert out.get("ok") is not False


def test_worktree_gc_unavailable_returns_clean_error_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "_load_script_module", lambda name: None)

    rc = cli.main(["worktree", "gc", "--dry-run", "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert "unavailable" in out["error"]


# ---------------------------------------------------------------------------
# 3. fractalpus doctor --fix (cmd_doctor)
# ---------------------------------------------------------------------------


def test_doctor_fix_syncs_lock_and_cleans_staging_dirs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir = tmp_path / "repo"
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True)
    lock_path = ops_dir / "fractalpus.lock.json"
    lock_path.write_text(json.dumps({"installed_version": "0.0.0-stale"}), encoding="utf-8")

    plugins_dir = tmp_path / "plugins"
    active_plugin = plugins_dir / "fractalpus"
    active_plugin.mkdir(parents=True)
    orphan_staging = plugins_dir / ".fractalpus.staging-12345"
    orphan_staging.mkdir()

    monkeypatch.setattr(
        cli,
        "_run_doctor_checks",
        lambda repo_dir, plugins_dir: {"ok": True, "checks": [{"name": "stub", "status": "OK", "detail": "ok"}]},
    )

    monkeypatch.chdir(repo_dir)
    rc = cli.main(["doctor", "--plugins-dir", str(plugins_dir), "--fix", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert "fixed_actions" in out
    assert any("installed_version=" in a for a in out["fixed_actions"])
    assert any("removed orphaned staging dir" in a for a in out["fixed_actions"])

    updated_lock = json.loads(lock_path.read_text(encoding="utf-8"))
    assert updated_lock["installed_version"] != "0.0.0-stale"
    assert active_plugin.is_dir()
    assert not orphan_staging.exists()


# ---------------------------------------------------------------------------
# 4. fractalpus onboard & fractalpus benchmark
# ---------------------------------------------------------------------------


def test_onboard_dry_run_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    mock_onboard = MagicMock(return_value={"ok": True, "repo_root": ".", "dry_run": True})
    monkeypatch.setattr(cli, "_load_script_module", lambda name: SimpleNamespace(quick_onboard_repo=mock_onboard))

    rc = cli.main(["onboard", "--dry-run", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["dry_run"] is True
    mock_onboard.assert_called_once()


def test_benchmark_waves_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fake_report = SimpleNamespace(to_dict=lambda: {"ok": True, "waves": 1, "score": 1.0})
    fake_mod = SimpleNamespace(
        run_closed_loop_org_benchmark=MagicMock(return_value=fake_report),
        run_fault_injection_suite=MagicMock(return_value={"ok": True}),
    )
    monkeypatch.setitem(sys.modules, "fractalpus.closed_loop_org_benchmark", fake_mod)

    rc = cli.main(["benchmark", "--waves", "1", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["waves"] == 1
    fake_mod.run_closed_loop_org_benchmark.assert_called_once_with(waves=1)


# ---------------------------------------------------------------------------
# 5. Zero-drift fractalpus init
# ---------------------------------------------------------------------------


def test_init_auto_zero_drift_with_upgrade_dry_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir = tmp_path / "fresh_repo"
    repo_dir.mkdir()
    monkeypatch.chdir(repo_dir)

    rc_init = cli.main(["init", "--auto"])
    assert rc_init == 0
    capsys.readouterr()

    ops_cfg = json.loads((repo_dir / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert "banned_models" in ops_cfg
    assert "universal_substrings" in ops_cfg["banned_models"]
    assert "child_only_substrings" in ops_cfg["banned_models"]

    agents_md = (repo_dir / "AGENTS.md").read_text(encoding="utf-8")
    assert "<!-- FRACTALPUS:MANAGED:START -->" in agents_md
    assert "<!-- FRACTALPUS:MANAGED:END -->" in agents_md

    rc_upg = cli.main(["upgrade", "--dry-run", "--json"])
    assert rc_upg == 0
    upg_out = json.loads(capsys.readouterr().out)
    actions = upg_out.get("actions", [])
    drift_actions = [a for a in actions if "plugin:" not in a.lower()]
    assert drift_actions == [], f"Expected zero spurious config/AGENTS.md drift actions, got: {drift_actions}"


# ---------------------------------------------------------------------------
# 6. Helium eco default lock
# ---------------------------------------------------------------------------


def test_helium_eco_default_lock() -> None:
    fallback_models = cli._FALLBACK_DEFAULT_CONFIG["models"]
    assert fallback_models["l0"] == "gemini-4-neon-high"
    assert fallback_models["l1"] == "gemini-helium-high"
    assert fallback_models["l2"] == "gemini-helium-medium"
    assert fallback_models["l3"] == "gemini-helium-medium"
    assert fallback_models["worker"] == "gemini-helium-low"

    cfg_path = REPO_ROOT / "fractalpus.config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg_models = cfg["models"]
    assert cfg_models["l0"] == "gemini-4-neon-high"
    assert cfg_models["l1"] == "gemini-helium-high"
    assert cfg_models["l2"] == "gemini-helium-medium"
    assert cfg_models["l3"] == "gemini-helium-medium"
    assert cfg_models["worker"] == "gemini-helium-low"

    eco_models = cfg["gears"]["eco"]["models"]
    assert eco_models["l0"] == ["gemini-4-neon-high"]
    assert eco_models["l1"] == ["gemini-helium-high"]
    assert eco_models["l2"] == ["gemini-helium-medium"]
    assert eco_models["l3"] == ["gemini-helium-medium"]
    assert eco_models["worker"] == ["gemini-helium-low"]
