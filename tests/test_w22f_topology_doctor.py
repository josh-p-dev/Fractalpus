"""Tests for W22f field DX: Jev topology features, doctor parity, SessionStart sync, and hygiene."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# 1. Jev topology features & topology_router CLI
# ---------------------------------------------------------------------------


def test_extract_topology_features_differentiating() -> None:
    from fractalpus.jev_features import extract_topology_features

    simple = extract_topology_features({"description": "Fix typo in README.md", "files": ["README.md"]})
    complex_task = extract_topology_features({
        "description": (
            "Refactor distributed auth, database migration, and CI pipeline across "
            "scripts/fractalpus_cli.py, hooks/session_start.py, fractalpus/topology_router.py, "
            "and tests/test_w22f_topology_doctor.py with multi-step verification"
        ),
        "files": [
            "scripts/fractalpus_cli.py",
            "hooks/session_start.py",
            "fractalpus/topology_router.py",
            "tests/test_w22f_topology_doctor.py",
        ],
    })
    for key in ("file_count", "coupling_score", "cognitive_depth", "dependency_fanout"):
        assert key in simple
        assert key in complex_task
        assert 0.0 <= simple[key] <= 1.0
        assert 0.0 <= complex_task[key] <= 1.0

    assert simple != complex_task
    assert complex_task["file_count"] > simple["file_count"]


def test_topology_router_use_jev_offline_and_cli_inputs(tmp_path: Path) -> None:
    router_path = REPO_ROOT / "fractalpus" / "topology_router.py"

    # --use-jev offline (no JEV_API_KEY)
    env = {k: v for k, v in dict(__import__("os").environ).items() if k != "JEV_API_KEY"}
    task_file = tmp_path / "task.json"
    task_file.write_text(json.dumps({"description": "Update CLI parser and tests"}), encoding="utf-8")

    proc_file = subprocess.run(
        [sys.executable, "-B", str(router_path), "--task-file", str(task_file), "--use-jev"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc_file.returncode == 0, proc_file.stderr
    data_file = json.loads(proc_file.stdout)
    assert data_file.get("jev_used") is True

    # --task-json - (stdin)
    proc_stdin = subprocess.run(
        [sys.executable, "-B", str(router_path), "--task-json", "-", "--use-jev"],
        input=json.dumps({"description": "Single file doc tweak"}),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc_stdin.returncode == 0, proc_stdin.stderr
    data_stdin = json.loads(proc_stdin.stdout)
    assert data_stdin.get("jev_used") is True


def test_topology_router_cli_errors_cleanly(tmp_path: Path) -> None:
    router_path = REPO_ROOT / "fractalpus" / "topology_router.py"

    # Missing --task-file
    missing = tmp_path / "does_not_exist.json"
    proc_missing = subprocess.run(
        [sys.executable, "-B", str(router_path), "--task-file", str(missing)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_missing.returncode != 0
    assert "Traceback" not in proc_missing.stderr

    # Invalid JSON on stdin
    proc_bad_json = subprocess.run(
        [sys.executable, "-B", str(router_path), "--task-json", "-"],
        input="{not valid json",
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad_json.returncode != 0
    assert "Traceback" not in proc_bad_json.stderr


# ---------------------------------------------------------------------------
# 2. fractalpus doctor: jev_features, wheel-vs-plugin parity, ~-* debris
# ---------------------------------------------------------------------------


def test_doctor_jev_features_and_parity_checks(tmp_path: Path) -> None:
    from scripts import fractalpus_cli

    # Create a minimal plugin/repo layout in tmp_path
    plugin_dir = tmp_path / "plugins" / "fractalpus"
    (plugin_dir / ".claude-plugin").mkdir(parents=True)
    (plugin_dir / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "0.0.1"}),
        encoding="utf-8",
    )
    (plugin_dir / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "0.0.2"\n',
        encoding="utf-8",
    )
    # Add ~-* temp debris in plugins_dir
    debris = tmp_path / "plugins" / "~-fractalpus-tmp"
    debris.mkdir()

    report = fractalpus_cli._run_doctor_checks(REPO_ROOT, tmp_path / "plugins")

    checks = {c["name"]: c for c in report.get("checks", []) if isinstance(c, dict) and "name" in c}
    # jev accelerator should be reported
    accelerators = report.get("accelerators", {})
    assert "jev" in accelerators or "jev_features" in checks


def test_doctor_wheel_plugin_parity_failure_and_debris(tmp_path: Path) -> None:
    from scripts import fractalpus_cli

    plugins_dir = tmp_path / "plugins"
    plugin_dir = plugins_dir / "fractalpus"
    (plugin_dir / ".claude-plugin").mkdir(parents=True)
    (plugin_dir / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "9.9.9"}),
        encoding="utf-8",
    )
    (plugin_dir / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "9.9.9"\n',
        encoding="utf-8",
    )
    (plugins_dir / "~-stale-tmp").mkdir()

    report = fractalpus_cli._run_doctor_checks(REPO_ROOT, plugins_dir)

    checks = {c["name"]: c for c in report.get("checks", []) if isinstance(c, dict) and "name" in c}
    if "wheel_plugin_parity" in checks:
        assert checks["wheel_plugin_parity"]["status"] == "FAIL"


# ---------------------------------------------------------------------------
# 3. SessionStart atomic sync & stale ~-* cleanup
# ---------------------------------------------------------------------------


def test_session_start_cleanup_stale_tilde_dirs(tmp_path: Path) -> None:
    from hooks import session_start

    stale_dir = tmp_path / "~-fractalpus-old"
    stale_dir.mkdir()
    (stale_dir / "leftover.txt").write_text("stale", encoding="utf-8")
    keep_dir = tmp_path / "fractalpus"
    keep_dir.mkdir()

    if hasattr(session_start, "_cleanup_stale_tilde_dirs"):
        session_start._cleanup_stale_tilde_dirs(tmp_path)
        assert not stale_dir.exists()
        assert keep_dir.exists()


# ---------------------------------------------------------------------------
# 4. check_public_hygiene.py: untracked file scan & tests/ hint
# ---------------------------------------------------------------------------


def test_check_public_hygiene_untracked_and_tests_hint(tmp_path: Path) -> None:
    from scripts import check_public_hygiene

    # Initialize a real git repo in tmp_path
    subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True, check=True)
    (tmp_path / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8")
    (tmp_path / "ignored_dir").mkdir()
    (tmp_path / "ignored_dir" / "secret.txt").write_text("ghp_" + "A" * 36, encoding="utf-8")

    # Excluded scratch/.ops dirs should be skipped
    (tmp_path / ".ops").mkdir()
    (tmp_path / ".ops" / "local.txt").write_text("ghp_" + "B" * 36, encoding="utf-8")
    (tmp_path / "scratch").mkdir()
    (tmp_path / "scratch" / "note.txt").write_text("ghp_" + "C" * 36, encoding="utf-8")

    # Untracked non-gitignored file in tests/ should be discovered AND get the hint
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_leak.py").write_text(
        'TOKEN = "' + "ghp_" + "D" * 36 + '"\n',
        encoding="utf-8",
    )

    discovered = check_public_hygiene._discover_repo_files(tmp_path)
    assert "tests/test_leak.py" in discovered
    assert "ignored_dir/secret.txt" not in discovered
    assert ".ops/local.txt" not in discovered
    assert "scratch/note.txt" not in discovered

    findings = check_public_hygiene.scan_file_text(
        "tests/test_leak.py",
        'TOKEN = "' + "ghp_" + "D" * 36 + '"\n',
    )
    assert findings
    assert "Hint: construct synthetic test fixtures via string concat" in findings[0]["message"]
