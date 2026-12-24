from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "clean_room_acceptance.py"
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "clean_room"

REQUIRED_REPORT_KEYS = {
    "wheel_version",
    "scenarios",
    "fault_injection_results",
    "live_results",
    "operator_interventions",
    "completion_correctness",
    "wake_liveness",
    "jev_calls_count",
    "tool_bytes_spooled",
    "overall_pass",
    "exit_code",
}


def _load_harness():
    import importlib.util

    spec = importlib.util.spec_from_file_location("clean_room_acceptance", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cli_help_exits_zero():
    res = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--help"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res.returncode == 0
    assert "--wheel" in res.stdout
    assert "--source-dir" in res.stdout
    assert "--out" in res.stdout
    assert "--strict-release-gate" in res.stdout


def test_utf8_no_bom_helper():
    mod = _load_harness()
    assert mod._utf8_no_bom_bytes(b'{"ok": true}') is True
    assert mod._utf8_no_bom_bytes(b'\xef\xbb\xbf{"ok": true}') is False
    assert mod._utf8_no_bom_bytes(b"\xff\xfe") is False


def test_repo_setup_unborn_existing_and_upgrade(tmp_path: Path):
    mod = _load_harness()

    unborn = tmp_path / "unborn_main"
    mod._init_git_repo(unborn, commit_files=False)
    assert (unborn / ".git").is_dir()
    log_res = subprocess.run(
        ["git", "rev-list", "--count", "HEAD"],
        cwd=str(unborn),
        capture_output=True,
        text=True,
        check=False,
    )
    assert log_res.returncode != 0  # unborn HEAD has no commits

    existing = tmp_path / "existing_repo"
    mod._init_git_repo(existing, commit_files=True)
    assert (existing / "README.md").is_file()
    assert (existing / "src" / "app.py").is_file()
    log_res = subprocess.run(
        ["git", "rev-list", "--count", "HEAD"],
        cwd=str(existing),
        capture_output=True,
        text=True,
        check=False,
    )
    assert log_res.returncode == 0
    assert int(log_res.stdout.strip()) >= 1

    upgrade_fixture = FIXTURES_DIR / "upgrade_case" / ".ops" / "fractalpus.json"
    assert upgrade_fixture.is_file()
    data = json.loads(upgrade_fixture.read_text(encoding="utf-8"))
    assert data["schema_version"] == 0
    assert data["stale_lock"] is True


def test_positive_vs_negative_deliverable_fixtures():
    pos_dir = FIXTURES_DIR / "positive_deliverable"
    neg_dir = FIXTURES_DIR / "negative_deliverable"

    assert (pos_dir / "deliverable.py").is_file()
    assert not (neg_dir / "deliverable.py").exists()

    for fixture_dir in (pos_dir, neg_dir):
        res = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", str(fixture_dir / "tests" / "test_preexisting.py")],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert res.returncode == 0, res.stdout + res.stderr


def test_report_schema_and_strict_release_gate_mocked(tmp_path: Path):
    mod = _load_harness()
    fake_wheel = tmp_path / "fractalpus-0.0.0-py3-none-any.whl"
    fake_wheel.write_bytes(b"fake-wheel")

    def fake_run(cmd, *, cwd=None, env=None, timeout=120):
        cmd_str = " ".join(str(c) for c in cmd)
        if "-m venv" in cmd_str:
            venv_dir = Path(cmd[-1])
            py = mod._venv_python(venv_dir)
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("", encoding="utf-8")
            fp = mod._venv_fractalpus(venv_dir)
            fp.write_text("", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        if "pip install" in cmd_str:
            return subprocess.CompletedProcess(cmd, 0, b"installed", b"")
        if "import fractalpus" in cmd_str:
            return subprocess.CompletedProcess(cmd, 0, b"0.0.0-test\n", b"")
        if "os.path.dirname(fractalpus.__file__)" in cmd_str:
            return subprocess.CompletedProcess(cmd, 0, str(REPO_ROOT / "fractalpus").encode("utf-8"), b"")
        if "doctor --json --out" in cmd_str:
            out_idx = cmd.index("--out") + 1
            Path(cmd[out_idx]).write_text('{"status": "ok"}', encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, b"{}", b"")
        if "capabilities --json --out" in cmd_str:
            return subprocess.CompletedProcess(cmd, 1, b"", b"missing capability")
        return subprocess.CompletedProcess(cmd, 0, b"{}", b"")

    out_graceful = tmp_path / "report_graceful.json"
    with patch.object(mod, "_run", side_effect=fake_run):
        rc_graceful = mod.main(["--wheel", str(fake_wheel), "--out", str(out_graceful)])

    raw_graceful = out_graceful.read_bytes()
    assert mod._utf8_no_bom_bytes(raw_graceful)
    report_graceful = json.loads(raw_graceful.decode("utf-8"))
    assert REQUIRED_REPORT_KEYS.issubset(report_graceful.keys())
    assert report_graceful["exit_code"] == rc_graceful

    out_strict = tmp_path / "report_strict.json"
    with patch.object(mod, "_run", side_effect=fake_run):
        rc_strict = mod.main(["--wheel", str(fake_wheel), "--out", str(out_strict), "--strict-release-gate"])

    raw_strict = out_strict.read_bytes()
    assert mod._utf8_no_bom_bytes(raw_strict)
    report_strict = json.loads(raw_strict.decode("utf-8"))
    assert REQUIRED_REPORT_KEYS.issubset(report_strict.keys())
    assert rc_strict != 0
    assert report_strict["overall_pass"] is False


def test_tool_output_spooled_filter_gate():
    repo_root_str = str(REPO_ROOT)
    if repo_root_str not in sys.path:
        sys.path.insert(0, repo_root_str)
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import jev_gates  # noqa: F401
    from hooks import tool_output_spooled_filter as f

    small_output = "ok\n" * 100  # < 16KB
    res = f.filter_tool_output(
        small_output,
        threshold_bytes=16384,
        host_supports_output_replacement=False,
    )
    assert res.get("jev_calls", 0) == 0
    assert res.get("bytes_saved_verified", 0) == 0
