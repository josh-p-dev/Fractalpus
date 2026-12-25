"""Acceptance tests for W18 Consumer Out-of-Box Auto-Upgrade & Anti-Shelfware Parity.

Covers:
  1. Automatic wheel -> plugin self-upgrade (`hooks/session_start.py`)
  2. Zero-memory `[COMPOUNDING ACTIVE]` heartbeat (`hooks/session_start.py`)
  3. Mechanical anti-shelfware alarms (`scripts/org_vitals.py`)
  4. Isolated cold consumer CLI walkthrough & wheel `_plugin_root` parity
"""
from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "hooks"
SCRIPTS_DIR = REPO_ROOT / "scripts"

for _p in (str(REPO_ROOT), str(HOOKS_DIR), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import org_vitals  # noqa: E402
import session_start  # noqa: E402
from fractalpus import _build_backend  # noqa: E402


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _make_isolated_env(home_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    repo_str = str(REPO_ROOT)
    env["PYTHONPATH"] = f"{repo_str}{os.pathsep}{existing_pp}" if existing_pp else repo_str
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    env["APPDATA"] = str(home_dir / "AppData" / "Roaming")
    env["LOCALAPPDATA"] = str(home_dir / "AppData" / "Local")
    env["XDG_CONFIG_HOME"] = str(home_dir / ".config")
    env["FRACTALPUS_NO_AUTO_PLUGIN_SYNC"] = "1"
    return env


def _setup_plugin_and_wheel_fixtures(tmp_path: Path) -> tuple[Path, Path, Path]:
    plugin_dir = tmp_path / "installed_plugin"
    wheel_root = tmp_path / "wheel_plugin_root"
    user_config = tmp_path / "user_config" / "config.json"

    _write_json(plugin_dir / "plugin.json", {"name": "fractalpus", "version": "1.7.0"})
    (plugin_dir / "hooks").mkdir(parents=True, exist_ok=True)
    (plugin_dir / "hooks" / "sample_hook.py").write_text("# v1.7.0\n", encoding="utf-8")
    (plugin_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (plugin_dir / "scripts" / "helper.py").write_text("VERSION = '1.7.0'\n", encoding="utf-8")

    _write_json(wheel_root / "plugin.json", {"name": "fractalpus", "version": "1.9.0"})
    (wheel_root / "hooks").mkdir(parents=True, exist_ok=True)
    (wheel_root / "hooks" / "sample_hook.py").write_text("# v1.9.0\n", encoding="utf-8")
    (wheel_root / "scripts").mkdir(parents=True, exist_ok=True)
    (wheel_root / "scripts" / "helper.py").write_text("VERSION = '1.9.0'\n", encoding="utf-8")
    (wheel_root / "scripts" / "new_script.py").write_text("ADDED = True\n", encoding="utf-8")
    (wheel_root / "__pycache__").mkdir(parents=True, exist_ok=True)
    (wheel_root / "__pycache__" / "junk.pyc").write_bytes(b"\x00junk")
    (wheel_root / "hooks" / "stale.pyc").write_bytes(b"\x00stale")

    _write_json(user_config, {"custom_user_key": "keep-me", "models": {"l0": "user-pinned"}})
    return plugin_dir, wheel_root, user_config


def _setup_initialized_repo(tmp_path: Path, *, current_body: str = "# Current\nActive mission.\n") -> Path:
    repo = tmp_path / "cold_consumer_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    _write_json(
        ops / "MISSION.json",
        {
            "status": "active",
            "scope_repo": ".",
            "revision": 1,
            "authorized_by": "test",
            "superseded_by": None,
            "updated_utc": "2026-12-20T00:00:00Z",
        },
    )
    (ops / "CURRENT.md").write_text(current_body, encoding="utf-8")
    return repo


# ---------------------------------------------------------------------------
# Test 1 — Automatic Wheel -> Plugin Self-Upgrade (`hooks/session_start.py`)
# ---------------------------------------------------------------------------


def test_auto_sync_plugin_upgrades_in_place_skips_pycache_and_preserves_user_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", raising=False)
    plugin_dir, wheel_root, user_config = _setup_plugin_and_wheel_fixtures(tmp_path)
    user_config_before = user_config.read_text(encoding="utf-8")

    banner = session_start.auto_sync_plugin_if_needed(
        plugin_dir=plugin_dir,
        wheel_version="1.9.0",
        wheel_plugin_root=wheel_root,
    )
    assert banner == "[AUTO-UPGRADED PLUGIN: 1.7.0 -> 1.9.0]"

    updated_manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
    assert updated_manifest["version"] == "1.9.0"
    assert (plugin_dir / "hooks" / "sample_hook.py").read_text(encoding="utf-8") == "# v1.9.0\n"
    assert (plugin_dir / "scripts" / "helper.py").read_text(encoding="utf-8") == "VERSION = '1.9.0'\n"
    assert (plugin_dir / "scripts" / "new_script.py").read_text(encoding="utf-8") == "ADDED = True\n"
    assert not (plugin_dir / "__pycache__").exists()
    assert not (plugin_dir / "hooks" / "stale.pyc").exists()
    assert user_config.read_text(encoding="utf-8") == user_config_before
    assert list(plugin_dir.rglob("*.tmp")) == []
    assert not (plugin_dir / ".auto_sync.lock").exists()

    # Subsequent synced calls must be a fast no-op (median < 50ms after 1 warmup).
    warmup_banner = session_start.auto_sync_plugin_if_needed(
        plugin_dir=plugin_dir,
        wheel_version="1.9.0",
        wheel_plugin_root=wheel_root,
    )
    assert warmup_banner == ""
    samples_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        second_banner = session_start.auto_sync_plugin_if_needed(
            plugin_dir=plugin_dir,
            wheel_version="1.9.0",
            wheel_plugin_root=wheel_root,
        )
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
        assert second_banner == ""
    median_ms = statistics.median(samples_ms)
    assert median_ms < 50.0, f"Expected synced no-op median < 50ms, got {median_ms:.2f}ms (samples={samples_ms})"


def test_auto_sync_plugin_respects_disable_env_var(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_dir, wheel_root, _ = _setup_plugin_and_wheel_fixtures(tmp_path)
    monkeypatch.setenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", "1")

    banner = session_start.auto_sync_plugin_if_needed(
        plugin_dir=plugin_dir,
        wheel_version="1.9.0",
        wheel_plugin_root=wheel_root,
    )
    assert banner == ""
    manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "1.7.0"


def test_auto_sync_plugin_resilient_to_permission_error_on_locked_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", raising=False)
    real_replace = os.replace

    # Case A: locked non-manifest file — Boot 1 fails open per file without advancing plugin.json,
    # then Boot 2 self-heals once the lock is released.
    plugin_dir_a, wheel_root_a, _ = _setup_plugin_and_wheel_fixtures(tmp_path / "case_a")

    def _replace_fail_hook(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(dst).name == "sample_hook.py":
            raise PermissionError("simulated Windows file lock")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(session_start.os, "replace", _replace_fail_hook)
    banner_a1 = session_start.auto_sync_plugin_if_needed(
        plugin_dir=plugin_dir_a,
        wheel_version="1.9.0",
        wheel_plugin_root=wheel_root_a,
    )
    assert banner_a1 == ""
    assert (plugin_dir_a / "hooks" / "sample_hook.py").read_text(encoding="utf-8") == "# v1.7.0\n"
    assert (plugin_dir_a / "scripts" / "new_script.py").is_file()
    assert json.loads((plugin_dir_a / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.7.0"
    assert list(plugin_dir_a.rglob("*.tmp")) == []
    assert not (plugin_dir_a / ".auto_sync.lock").exists()

    # Boot 2: release lock and verify full self-heal.
    monkeypatch.setattr(session_start.os, "replace", real_replace)
    banner_a2 = session_start.auto_sync_plugin_if_needed(
        plugin_dir=plugin_dir_a,
        wheel_version="1.9.0",
        wheel_plugin_root=wheel_root_a,
    )
    assert banner_a2 == "[AUTO-UPGRADED PLUGIN: 1.7.0 -> 1.9.0]"
    assert (plugin_dir_a / "hooks" / "sample_hook.py").read_text(encoding="utf-8") == "# v1.9.0\n"
    assert json.loads((plugin_dir_a / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.9.0"
    assert list(plugin_dir_a.rglob("*.tmp")) == []
    assert not (plugin_dir_a / ".auto_sync.lock").exists()

    # Case B: locked plugin.json — does not raise, returns "".
    plugin_dir_b, wheel_root_b, _ = _setup_plugin_and_wheel_fixtures(tmp_path / "case_b")

    def _replace_fail_manifest(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(dst).name == "plugin.json":
            raise PermissionError("simulated locked plugin.json")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(session_start.os, "replace", _replace_fail_manifest)
    banner_b = session_start.auto_sync_plugin_if_needed(
        plugin_dir=plugin_dir_b,
        wheel_version="1.9.0",
        wheel_plugin_root=wheel_root_b,
    )
    assert banner_b == ""
    assert json.loads((plugin_dir_b / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.7.0"
    assert list(plugin_dir_b.rglob("*.tmp")) == []
    assert not (plugin_dir_b / ".auto_sync.lock").exists()


def test_auto_sync_plugin_missing_or_mismatched_source_manifest_leaves_dest_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", raising=False)

    # Missing source plugin.json
    plugin_dir_missing, wheel_root_missing, _ = _setup_plugin_and_wheel_fixtures(
        tmp_path / "src_missing"
    )
    (wheel_root_missing / "plugin.json").unlink()
    assert (
        session_start.auto_sync_plugin_if_needed(
            plugin_dir=plugin_dir_missing,
            wheel_version="1.9.0",
            wheel_plugin_root=wheel_root_missing,
        )
        == ""
    )
    assert (
        json.loads((plugin_dir_missing / "plugin.json").read_text(encoding="utf-8"))["version"]
        == "1.7.0"
    )
    assert (plugin_dir_missing / "hooks" / "sample_hook.py").read_text(encoding="utf-8") == "# v1.7.0\n"
    assert not (plugin_dir_missing / "scripts" / "new_script.py").exists()
    assert list(plugin_dir_missing.rglob("*.tmp")) == []
    assert not (plugin_dir_missing / ".auto_sync.lock").exists()

    # Mismatched source plugin.json version (1.6.0 vs wheel_version=1.9.0)
    plugin_dir_mismatch, wheel_root_mismatch, _ = _setup_plugin_and_wheel_fixtures(
        tmp_path / "src_mismatch"
    )
    _write_json(wheel_root_mismatch / "plugin.json", {"name": "fractalpus", "version": "1.6.0"})
    assert (
        session_start.auto_sync_plugin_if_needed(
            plugin_dir=plugin_dir_mismatch,
            wheel_version="1.9.0",
            wheel_plugin_root=wheel_root_mismatch,
        )
        == ""
    )
    assert (
        json.loads((plugin_dir_mismatch / "plugin.json").read_text(encoding="utf-8"))["version"]
        == "1.7.0"
    )
    assert (
        (plugin_dir_mismatch / "hooks" / "sample_hook.py").read_text(encoding="utf-8")
        == "# v1.7.0\n"
    )
    assert not (plugin_dir_mismatch / "scripts" / "new_script.py").exists()
    assert list(plugin_dir_mismatch.rglob("*.tmp")) == []
    assert not (plugin_dir_mismatch / ".auto_sync.lock").exists()


def test_auto_sync_plugin_skips_git_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", raising=False)
    plugin_dir, wheel_root, _ = _setup_plugin_and_wheel_fixtures(tmp_path)
    (plugin_dir / ".git").mkdir()

    banner = session_start.auto_sync_plugin_if_needed(
        plugin_dir=plugin_dir,
        wheel_version="1.9.0",
        wheel_plugin_root=wheel_root,
    )
    assert banner.startswith("[PLUGIN DRIFT WARNING]")
    assert json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.7.0"
    assert (plugin_dir / "hooks" / "sample_hook.py").read_text(encoding="utf-8") == "# v1.7.0\n"
    assert not (plugin_dir / "scripts" / "new_script.py").exists()


def test_auto_sync_plugin_missing_or_corrupt_manifest_returns_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", raising=False)
    _, wheel_root, _ = _setup_plugin_and_wheel_fixtures(tmp_path)

    missing_dir = tmp_path / "missing_plugin"
    missing_dir.mkdir()
    assert (
        session_start.auto_sync_plugin_if_needed(
            plugin_dir=missing_dir,
            wheel_version="1.9.0",
            wheel_plugin_root=wheel_root,
        )
        == ""
    )

    corrupt_dir = tmp_path / "corrupt_plugin"
    corrupt_dir.mkdir()
    (corrupt_dir / "plugin.json").write_text("{corrupt json", encoding="utf-8")
    assert (
        session_start.auto_sync_plugin_if_needed(
            plugin_dir=corrupt_dir,
            wheel_version="1.9.0",
            wheel_plugin_root=wheel_root,
        )
        == ""
    )


# ---------------------------------------------------------------------------
# Test 2 — Zero-Memory `[COMPOUNDING ACTIVE]` Heartbeat
# ---------------------------------------------------------------------------


def test_build_compounding_heartbeat_contract() -> None:
    hb = session_start.build_compounding_heartbeat()
    assert hb.startswith("[COMPOUNDING ACTIVE]")
    assert len(hb) <= 220
    assert "\n" not in hb
    for token in (
        "symbol_guard",
        "dogfood_telemetry",
        "BudgetLedger",
        "CUL visual-qa",
        "Fractalpus Org OS",
    ):
        assert token in hb, f"Missing {token!r} in heartbeat: {hb!r}"


def test_build_session_injection_injects_heartbeat_outside_truncation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", "1")
    monkeypatch.setattr(session_start, "auto_sync_plugin_if_needed", lambda **kw: "")

    long_body = "# Large Current Mission\n" + ("A" * 6500)
    repo = _setup_initialized_repo(tmp_path, current_body=long_body)

    result = session_start.build_session_injection({"cwd": str(repo)})
    msg = result["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[COMPOUNDING ACTIVE]" in msg
    assert "...[truncated at " in msg


def test_build_session_injection_injects_heartbeat_on_fail_closed_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", "1")
    monkeypatch.setattr(session_start, "auto_sync_plugin_if_needed", lambda **kw: "")

    repo = tmp_path / "fail_closed_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (ops / "CURRENT.md").write_text("# Secret\nShould not inject.\n", encoding="utf-8")

    # Missing MISSION.json
    res_missing = session_start.build_session_injection({"cwd": str(repo)})
    msg_missing = res_missing["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[COMPOUNDING ACTIVE]" in msg_missing
    assert "Should not inject." not in msg_missing

    # Corrupt MISSION.json
    (ops / "MISSION.json").write_text("{bad json", encoding="utf-8")
    res_corrupt = session_start.build_session_injection({"cwd": str(repo)})
    msg_corrupt = res_corrupt["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[COMPOUNDING ACTIVE]" in msg_corrupt
    assert "Should not inject." not in msg_corrupt


# ---------------------------------------------------------------------------
# Test 3 — Mechanical Anti-Shelfware Alarms (`scripts/org_vitals.py`)
# ---------------------------------------------------------------------------


def test_check_plugin_version_drift_detects_lag_and_clears(tmp_path: Path) -> None:
    repo = tmp_path / "vitals_repo"
    repo.mkdir()
    plugin_json = tmp_path / "plugin.json"

    _write_json(plugin_json, {"name": "fractalpus", "version": "1.7.0"})
    lag_res = org_vitals.check_plugin_version_drift(
        repo,
        plugin_json_path=plugin_json,
        wheel_version="1.9.0",
    )
    assert lag_res["status"] == "advisory"
    assert lag_res["drift_detected"] is True
    assert lag_res["alarms"][0]["code"] == "PLUGIN_VERSION_DRIFT"

    _write_json(plugin_json, {"name": "fractalpus", "version": "1.9.0"})
    ok_res = org_vitals.check_plugin_version_drift(
        repo,
        plugin_json_path=plugin_json,
        wheel_version="1.9.0",
    )
    assert ok_res["status"] == "ok"
    assert ok_res["drift_detected"] is False
    assert ok_res["alarms"] == []


def test_check_plugin_version_drift_ignores_unrelated_consumer_pyproject(tmp_path: Path) -> None:
    repo = tmp_path / "consumer_app"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "unrelated-app"\nversion = "5.0.0"\n',
        encoding="utf-8",
    )
    plugin_json = tmp_path / "plugin.json"
    _write_json(plugin_json, {"name": "fractalpus", "version": "1.9.0"})

    res = org_vitals.check_plugin_version_drift(
        repo,
        plugin_json_path=plugin_json,
        wheel_version="1.9.0",
    )
    assert res["status"] == "ok"
    assert res["drift_detected"] is False
    assert res["alarms"] == []
    assert res["repo_version"] is None


def test_check_plugin_version_drift_handles_utf8_bom_plugin_json(tmp_path: Path) -> None:
    repo = tmp_path / "bom_repo"
    repo.mkdir()
    plugin_json = tmp_path / "plugin.json"

    plugin_json.write_text(
        json.dumps({"name": "fractalpus", "version": "1.9.0"}, indent=2) + "\n",
        encoding="utf-8-sig",
    )
    assert plugin_json.read_bytes().startswith(b"\xef\xbb\xbf")
    matched = org_vitals.check_plugin_version_drift(
        repo,
        plugin_json_path=plugin_json,
        wheel_version="1.9.0",
    )
    assert matched["status"] == "ok"
    assert matched["plugin_version"] == "1.9.0"

    plugin_json.write_text(
        json.dumps({"name": "fractalpus", "version": "1.7.0"}, indent=2) + "\n",
        encoding="utf-8-sig",
    )
    assert plugin_json.read_bytes().startswith(b"\xef\xbb\xbf")
    lagging = org_vitals.check_plugin_version_drift(
        repo,
        plugin_json_path=plugin_json,
        wheel_version="1.9.0",
    )
    assert lagging["status"] == "advisory"
    assert lagging["drift_detected"] is True
    assert lagging["plugin_version"] == "1.7.0"


def test_check_compounding_hooks_unwired_falls_back_to_home_plugin_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    consumer_app = tmp_path / "consumer_app"
    consumer_app.mkdir()
    fake_home = tmp_path / "fake_home"
    plugin_root = fake_home / ".gemini" / "config" / "plugins" / "fractalpus"
    hooks_dir = plugin_root / "hooks"
    hooks_dir.mkdir(parents=True)
    (hooks_dir / "unwired_demo_hook.py").write_text("# unwired\n", encoding="utf-8")
    _write_json(plugin_root / "hooks.json", {"hooks": {}})

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    res = org_vitals.check_compounding_hooks_unwired(consumer_app)
    assert res["status"] == "advisory"
    assert res["alarms"][0]["code"] == "COMPOUNDING_HOOKS_UNWIRED"
    assert "unwired_demo_hook.py" in res["unwired_hooks"]
    assert Path(res["hooks_dir"]) == hooks_dir


def test_check_compounding_hooks_unwired_detects_and_clears(tmp_path: Path) -> None:
    repo = tmp_path / "hooks_repo"
    hooks_dir = repo / "hooks"
    hooks_dir.mkdir(parents=True)
    hooks_json = repo / "hooks.json"

    (hooks_dir / "demo_shelfware_hook.py").write_text("# hook\n", encoding="utf-8")
    (hooks_dir / "demo_shelfware_guard.py").write_text("# guard\n", encoding="utf-8")
    (hooks_dir / "_internal_hook.py").write_text("# ignored private helper\n", encoding="utf-8")

    _write_json(hooks_json, {"hooks": {}})
    unwired_res = org_vitals.check_compounding_hooks_unwired(
        repo,
        hooks_dir=hooks_dir,
        hooks_json_path=hooks_json,
    )
    assert unwired_res["status"] == "advisory"
    assert unwired_res["alarms"][0]["code"] == "COMPOUNDING_HOOKS_UNWIRED"
    assert "demo_shelfware_hook.py" in unwired_res["unwired_hooks"]
    assert "demo_shelfware_guard.py" in unwired_res["unwired_hooks"]
    assert "_internal_hook.py" not in unwired_res["discovered_hooks"]
    assert "_internal_hook.py" not in unwired_res["unwired_hooks"]

    _write_json(
        hooks_json,
        {
            "PreToolUse": [
                {
                    "enabled": True,
                    "hooks": [
                        {"type": "command", "command": "python3 hooks/demo_shelfware_hook.py"},
                        {"type": "command", "command": "python3 hooks/demo_shelfware_guard.py"},
                    ],
                }
            ]
        },
    )
    wired_res = org_vitals.check_compounding_hooks_unwired(
        repo,
        hooks_dir=hooks_dir,
        hooks_json_path=hooks_json,
    )
    assert wired_res["status"] == "ok"
    assert wired_res["alarms"] == []
    assert wired_res["unwired_hooks"] == []


def test_run_vitals_surfaces_anti_shelfware_checks(tmp_path: Path) -> None:
    repo = _setup_initialized_repo(tmp_path)
    report = org_vitals.run_vitals(repo_root=repo, fast_local_only=True)
    checks = report["checks"]
    assert "plugin_version_drift" in checks
    assert "compounding_hooks_unwired" in checks


# ---------------------------------------------------------------------------
# Test 4 — Real Isolated Cold Consumer Walkthrough & Wheel `_plugin_root` Parity
# ---------------------------------------------------------------------------


def test_isolated_cold_consumer_cli_walkthrough(tmp_path: Path) -> None:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    ws = tmp_path / "cold_repo"
    ws.mkdir()
    env = _make_isolated_env(home_dir)

    def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "fractalpus.cli", *args],
            cwd=str(ws),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    init_proc = _run_cli("init", "--auto")
    assert init_proc.returncode == 0, f"init failed: {init_proc.stderr}\n{init_proc.stdout}"
    for rel in (
        ".ops/fractalpus.json",
        ".ops/MISSION.json",
        ".ops/CURRENT.md",
        "AGENTS.md",
        ".ops/fractalpus.lock.json",
    ):
        assert (ws / rel).is_file(), f"Missing expected initialized file: {rel}"

    doctor_proc = _run_cli("doctor")
    assert doctor_proc.returncode == 0, f"doctor failed: {doctor_proc.stderr}\n{doctor_proc.stdout}"
    assert "[PASS] repo_config" in doctor_proc.stdout
    assert "[PASS] config_lock_sync" in doctor_proc.stdout

    status_proc = _run_cli("status")
    assert status_proc.returncode == 0, f"status failed: {status_proc.stderr}\n{status_proc.stdout}"
    assert "Fractalpus Status:" in status_proc.stdout
    assert "install_mode" in status_proc.stdout

    cul_proc = _run_cli("cul", "status")
    if cul_proc.returncode == 0:
        assert cul_proc.stdout.strip() != ""
    else:
        assert cul_proc.returncode == 2, f"unexpected cul exit: {cul_proc.returncode}\n{cul_proc.stderr}"
        assert "cul_cli binary not found" in cul_proc.stderr


def test_wheel_plugin_root_bundle_parity(tmp_path: Path) -> None:
    required_files = {"hooks.json"}
    required_prefixes = ("hooks/", "scripts/", "skills/", "assets/")

    # Validate canonical backend manifest definitions first.
    for rf in required_files:
        assert rf in _build_backend.ROOT_FILES
    for rp in required_prefixes:
        assert rp.rstrip("/") in _build_backend.ROOT_DIRS

    iter_entries = {rel for rel, _ in _build_backend._iter_plugin_files(REPO_ROOT)}
    assert required_files.issubset(iter_entries)
    for prefix in required_prefixes:
        assert any(name.startswith(prefix) for name in iter_entries), (
            f"Missing prefix {prefix!r} in _iter_plugin_files"
        )

    # Check installed _plugin_root if present, else try building a wheel with _build_backend.
    installed_plugin_root = REPO_ROOT / "fractalpus" / "_plugin_root"
    if installed_plugin_root.is_dir():
        bundle_entries = {
            p.relative_to(installed_plugin_root).as_posix()
            for p in installed_plugin_root.rglob("*")
            if p.is_file()
        }
        assert required_files.issubset(bundle_entries)
        for prefix in required_prefixes:
            assert any(name.startswith(prefix) for name in bundle_entries)
        return

    try:
        whl_name = _build_backend.build_wheel(tmp_path)
    except ImportError:
        # setuptools unavailable in minimal test env; _iter_plugin_files parity already verified above.
        return

    whl_path = tmp_path / whl_name
    assert whl_path.is_file()
    bundle_prefix = "fractalpus/_plugin_root/"
    with zipfile.ZipFile(whl_path, "r") as zf:
        bundled = {
            name[len(bundle_prefix) :]
            for name in zf.namelist()
            if name.startswith(bundle_prefix) and not name.endswith("/")
        }
    assert required_files.issubset(bundled)
    for prefix in required_prefixes:
        assert any(name.startswith(prefix) for name in bundled), (
            f"Missing {bundle_prefix}{prefix} in built wheel {whl_name}"
        )
