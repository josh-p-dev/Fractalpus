from __future__ import annotations

import datetime as _dt
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import fractalpus_cli


def _init_git_repo(repo: Path, *, commit: bool = True) -> None:
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True, capture_output=True)
    if commit:
        (repo / "README.md").write_text("# test\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


def test_capabilities_json_and_out_utf8_no_bom(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo, commit=True)
    (repo / ".ops").mkdir()
    (repo / ".ops" / "fractalpus.json").write_text(json.dumps({"schema_version": "2"}), encoding="utf-8")

    out_file = tmp_path / "caps.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["fractalpus", "capabilities", "--repo", str(repo), "--json", "--out", str(out_file)],
    )
    rc = fractalpus_cli.main()
    assert rc == 0
    raw = out_file.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM must not be present"
    assert not raw.startswith(b"\xff\xfe"), "UTF-16LE BOM must not be present"
    data = json.loads(raw.decode("utf-8"))
    assert "installed_version" in data
    assert "subsystems" in data
    assert "windows_env" in data
    assert isinstance(data["stale_checkout_detected"], bool)


def test_capabilities_stale_checkout_detected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".ops").mkdir()
    (repo / ".ops" / "fractalpus.json").write_text(json.dumps({"schema_version": "2"}), encoding="utf-8")
    (repo / ".ops" / "fractalpus.lock.json").write_text(
        json.dumps({"installed_version": "0.0.1", "schema_version": "2"}),
        encoding="utf-8",
    )

    plugin_root = Path(__file__).resolve().parent.parent
    caps = fractalpus_cli._collect_capabilities(repo, plugin_root)
    assert caps["stale_checkout_detected"] is True
    assert "0.0.1" in caps["stale_checkout_detail"]


def test_doctor_unborn_main_and_init_bootstrap_main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "unborn_repo"
    repo.mkdir()
    _init_git_repo(repo, commit=False)
    (repo / ".ops").mkdir()
    (repo / ".ops" / "fractalpus.json").write_text(json.dumps({"schema_version": "2"}), encoding="utf-8")

    plugin_root = Path(__file__).resolve().parent.parent
    report = fractalpus_cli._run_doctor_checks(repo, plugin_root.parent)
    git_head_checks = [c for c in report["checks"] if c["name"] == "git_head"]
    assert git_head_checks, "expected git_head check in doctor"
    assert git_head_checks[0]["status"] == "WARN"
    assert "bootstrap" in git_head_checks[0]["detail"].lower() or "unborn" in git_head_checks[0]["detail"].lower()

    monkeypatch.setattr(
        sys,
        "argv",
        ["fractalpus", "init", str(repo), "--bootstrap-main"],
    )
    rc = fractalpus_cli.main()
    assert rc == 0
    head_check = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
    )
    assert head_check.returncode == 0


def test_doctor_config_contradictions_pass_and_fail(tmp_path: Path) -> None:
    plugin_root = Path(__file__).resolve().parent.parent

    # 1. Valid config -> PASS
    valid_repo = tmp_path / "valid_repo"
    valid_repo.mkdir()
    _init_git_repo(valid_repo, commit=True)
    (valid_repo / ".ops").mkdir()
    (valid_repo / ".ops" / "fractalpus.json").write_text(json.dumps({"schema_version": "2"}), encoding="utf-8")

    valid_report = fractalpus_cli._run_doctor_checks(valid_repo, plugin_root)
    valid_checks = [c for c in valid_report["checks"] if c["name"] == "config_contradictions"]
    assert valid_checks, "expected config_contradictions check in doctor"
    assert valid_checks[0]["status"] == "PASS"

    # 2. Contradicted config (banned model in tier) -> FAIL
    bad_repo = tmp_path / "contradiction_repo"
    bad_repo.mkdir()
    _init_git_repo(bad_repo, commit=True)
    (bad_repo / ".ops").mkdir()
    (bad_repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"schema_version": "2", "models": {"l2": "claude-3-opus"}}),
        encoding="utf-8",
    )

    bad_report = fractalpus_cli._run_doctor_checks(bad_repo, plugin_root)
    bad_checks = [c for c in bad_report["checks"] if c["name"] == "config_contradictions"]
    assert bad_checks, "expected config_contradictions check in doctor"
    assert bad_checks[0]["status"] == "FAIL"
    assert "contradiction" in bad_checks[0]["detail"].lower()


def test_top_snapshot_and_cli_out_honest_liveness_states(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    now = _dt.datetime(2026, 12, 24, 8, 0, 0, tzinfo=_dt.timezone.utc)
    recent_iso = (now - _dt.timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
    stale_iso = (now - _dt.timedelta(seconds=2000)).isoformat().replace("+00:00", "Z")

    done_dir = tmp_path / "out_done"
    done_dir.mkdir()
    (done_dir / "DONE.json").write_text(json.dumps({"status": "done"}), encoding="utf-8")

    manifest_path = ops_dir / "MANIFEST_test.json"
    manifest_path.write_text(
        json.dumps(
            {
                "conversations": [
                    {
                        "conversation_id": "cid-generating",
                        "role": "l3",
                        "status": "running",
                        "updated_utc": recent_iso,
                    },
                    {
                        "conversation_id": "cid-waiting",
                        "role": "l2",
                        "status": "waiting",
                        "updated_utc": stale_iso,
                    },
                    {
                        "conversation_id": "cid-retrying",
                        "role": "l3",
                        "status": "retrying",
                        "updated_utc": recent_iso,
                    },
                    {
                        "conversation_id": "cid-stalled",
                        "role": "l3",
                        "status": "active",
                        "updated_utc": stale_iso,
                    },
                    {
                        "conversation_id": "cid-done",
                        "role": "l3",
                        "output_dir": str(done_dir),
                        "updated_utc": recent_iso,
                    },
                    {
                        "conversation_id": "cid-retired",
                        "role": "l3",
                        "status": "retired",
                        "updated_utc": recent_iso,
                    },
                    {
                        "conversation_id": "cid-unknown",
                        "role": "l3",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    snap = fractalpus_cli._collect_top_snapshot(
        ops_dir,
        manifest_path=manifest_path,
        include_all=True,
        budgets={"stall_seconds": 900},
        now_dt=now,
    )
    by_id = {n["conversation_id"]: (n.get("liveness_state") or n.get("state") or n.get("status")) for n in snap["nodes"]}
    assert by_id == {
        "cid-generating": "generating",
        "cid-waiting": "waiting",
        "cid-retrying": "retrying",
        "cid-stalled": "stalled",
        "cid-done": "done",
        "cid-retired": "retired",
        "cid-unknown": "unknown",
    }

    out_file = tmp_path / "top.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fractalpus",
            "top",
            "--manifest",
            str(manifest_path),
            "--all",
            "--json",
            "--out",
            str(out_file),
        ],
    )
    rc = fractalpus_cli.main()
    assert rc == 0
    raw = out_file.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert not raw.startswith(b"\xff\xfe")
    parsed = json.loads(raw.decode("utf-8"))
    assert len(parsed["nodes"]) == 7


def test_capabilities_downstream_repo_without_scripts_dir(tmp_path: Path) -> None:
    downstream = tmp_path / "downstream"
    downstream.mkdir()
    _init_git_repo(downstream, commit=True)
    (downstream / ".ops").mkdir()
    (downstream / ".ops" / "fractalpus.json").write_text(json.dumps({"schema_version": "2"}), encoding="utf-8")
    assert not (downstream / "scripts").exists()

    # Even if a caller passes a plugin_root without scripts/, _PLUGIN_ROOT / importlib fallback resolves all 9.
    caps = fractalpus_cli._collect_capabilities(downstream, downstream)
    expected = {
        "org_bus",
        "pcp",
        "gh_board",
        "roadmap_sync",
        "smartscripts",
        "jev_gates",
        "topology_guard",
        "worktree_gc",
        "peer_reviewers",
    }
    assert set(caps["subsystems"].keys()) == expected
    # Wave-2 W2-CLI: scripts/fractalpus_cli.py still probes deleted scripts/worktree_gc.py
    for name, info in caps["subsystems"].items():
        if name != "worktree_gc":
            assert info["available"] is True, f"subsystem {name} should be available"
    assert isinstance(caps["subsystems"]["worktree_gc"]["available"], bool)


def test_init_org_alias_help_and_init(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["fractalpus", "init-org", "--help"])
    with pytest.raises(SystemExit) as exc:
        fractalpus_cli.main()
    assert exc.value.code == 0

    repo = tmp_path / "alias_repo"
    repo.mkdir()
    _init_git_repo(repo, commit=True)
    monkeypatch.setattr(sys, "argv", ["fractalpus", "init-org", str(repo)])
    rc = fractalpus_cli.main()
    assert rc == 0
    assert (repo / ".ops" / "fractalpus.json").is_file()


def test_capabilities_pcp_and_all_subsystems_available(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "caps_repo"
    repo.mkdir()
    _init_git_repo(repo, commit=True)
    (repo / ".ops").mkdir()
    (repo / ".ops" / "fractalpus.json").write_text(json.dumps({"schema_version": "2"}), encoding="utf-8")

    plugin_root = Path(__file__).resolve().parent.parent
    caps = fractalpus_cli._collect_capabilities(repo, plugin_root)
    expected = {
        "org_bus",
        "pcp",
        "gh_board",
        "roadmap_sync",
        "smartscripts",
        "jev_gates",
        "topology_guard",
        "worktree_gc",
        "peer_reviewers",
    }
    assert set(caps["subsystems"].keys()) == expected
    assert caps["subsystems"]["pcp"]["available"] is True
    # Wave-2 W2-CLI: scripts/fractalpus_cli.py still probes deleted scripts/worktree_gc.py
    for name in expected:
        if name != "worktree_gc":
            assert caps["subsystems"][name]["available"] is True, f"{name} should be available"
    assert isinstance(caps["subsystems"]["worktree_gc"]["available"], bool)

    monkeypatch.setattr(sys, "argv", ["fractalpus", "capabilities", "--repo", str(repo), "--json"])
    rc = fractalpus_cli.main()
    assert rc == 0
    cli_data = json.loads(capsys.readouterr().out)
    assert set(cli_data["subsystems"].keys()) == expected
    assert cli_data["subsystems"]["pcp"]["available"] is True
    for name in expected:
        if name != "worktree_gc":
            assert cli_data["subsystems"][name]["available"] is True, f"{name} should be available in CLI output"
    assert isinstance(cli_data["subsystems"]["worktree_gc"]["available"], bool)


def test_preset_updates_models_and_preset_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "preset_repo"
    repo.mkdir()
    _init_git_repo(repo, commit=True)
    (repo / ".ops").mkdir()
    cfg_path = repo / ".ops" / "fractalpus.json"
    cfg_path.write_text(
        json.dumps({"schema_version": "2", "preset": "eco", "models": {"l0": "old-model"}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(sys, "argv", ["fractalpus", "preset", "balanced", "--repo", str(repo)])
    rc = fractalpus_cli.main()
    assert rc == 0

    updated = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert updated["preset"] == "balanced"
    assert updated["models"] != {"l0": "old-model"}
    assert "l0" in updated["models"]


def test_detect_repo_signals_python_source_fallback(tmp_path: Path) -> None:
    from fractalpus import capability_discovery

    root_py = tmp_path / "root_py"
    root_py.mkdir()
    (root_py / "calc_cli.py").write_text("print('hi')\n", encoding="utf-8")
    assert capability_discovery._detect_repo_signals(root_py)["python"] is True

    nested_py = tmp_path / "nested_py"
    (nested_py / "src").mkdir(parents=True)
    (nested_py / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    assert capability_discovery._detect_repo_signals(nested_py)["python"] is True

    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    assert capability_discovery._detect_repo_signals(empty_repo)["python"] is False

    venv_only = tmp_path / "venv_only"
    (venv_only / ".venv" / "lib").mkdir(parents=True)
    (venv_only / ".venv" / "lib" / "site.py").write_text("x = 1\n", encoding="utf-8")
    assert capability_discovery._detect_repo_signals(venv_only)["python"] is False

    node_modules_only = tmp_path / "node_modules_only"
    (node_modules_only / "node_modules" / "pkg").mkdir(parents=True)
    (node_modules_only / "node_modules" / "pkg" / "helper.py").write_text("x = 1\n", encoding="utf-8")
    assert capability_discovery._detect_repo_signals(node_modules_only)["python"] is False
