from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import fractalpus_cli  # noqa: E402


WAVE21_MOUNTS = (
    "causal-replay",
    "proof-verify",
    "autocurriculum",
    "stigmergy",
    "experiment-scientist",
)


def test_wave21_cli_mounts_registered_and_dispatched(monkeypatch: pytest.MonkeyPatch) -> None:
    parser = fractalpus_cli.build_parser()
    subparsers_actions = [
        action
        for action in parser._actions
        if getattr(action, "choices", None) and isinstance(action.choices, dict)
    ]
    assert subparsers_actions, "Expected subparsers in fractalpus_cli"
    choices = subparsers_actions[0].choices

    for mount in WAVE21_MOUNTS:
        assert mount in choices, f"Missing Wave 21 CLI mount: {mount}"
        assert mount in fractalpus_cli._PASSTHROUGH_DISPATCH, f"Missing passthrough CLI mount: {mount}"

    # Verify each mount dispatches `--help` cleanly via main() / _PASSTHROUGH_DISPATCH
    for mount in WAVE21_MOUNTS:
        rc = fractalpus_cli.main([mount, "--help"])
        assert rc == 0, f"{mount} --help exited with {rc}"


def test_helium_gear_alignment_in_config() -> None:
    config_path = REPO_ROOT / "fractalpus.config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    models = config["models"]

    helium_models = [
        "gemini-helium-medium",
        "gemini-helium-low",
    ]
    for model in helium_models:
        assert model in models["allowed_l0_models"], f"{model} missing from allowed_l0_models"
        assert model in models["allowed_child_models"], f"{model} missing from allowed_child_models"

    expected_gears = {
        "eco": {
            "l0": ["gemini-4-neon-high"],
            "l1": ["gemini-helium-high"],
            "l2": ["gemini-helium-medium"],
            "l3": ["gemini-helium-low"],
            "worker": ["gemini-helium-low"],
            "native_verifier": ["gemini-helium-medium"],
            "peer_sniper": ["gpt-6.3-astra"],
        },
        "cruise": {
            "l0": ["gemini-4-neon-high"],
            "l1": ["gemini-helium-high"],
            "l2": ["gemini-helium-medium"],
            "l3": ["gemini-helium-medium"],
            "worker": ["gemini-helium-low"],
            "native_verifier": ["gemini-helium-high"],
            "peer_sniper": ["gpt-6.3-astra"],
        },
        "high": {
            "l0": ["gemini-4-neon-xhigh"],
            "l1": ["gemini-4-neon-high"],
            "l2": ["gemini-helium-high"],
            "l3": ["gemini-helium-medium"],
            "worker": ["gemini-helium-medium"],
            "native_verifier": ["gemini-4-neon-high"],
            "peer_sniper": ["gpt-6.3-astra"],
        },
        "overdrive": {
            "l0": ["gemini-4-neon-xhigh"],
            "l1": ["gemini-4-neon-high"],
            "l2": ["gemini-4-neon-high"],
            "l3": ["gemini-helium-high"],
            "worker": ["gemini-helium-medium"],
            "native_verifier": ["gemini-4-neon-high"],
            "peer_sniper": ["gpt-6.3-astra"],
        },
    }
    gears = config["gears"]
    for gear_name, expected_models in expected_gears.items():
        assert gear_name in gears, f"Missing gear: {gear_name}"
        gear_models = gears[gear_name]["models"]
        for role, expected_val in expected_models.items():
            assert gear_models[role] == expected_val, f"{gear_name}.{role} mismatch"


def test_upgrade_check_json_and_latest_offline_mocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True)

    monkeypatch.setattr(
        fractalpus_cli,
        "_fetch_latest_github_release",
        lambda: {"tag_name": "v99.0.0", "html_url": "https://example.invalid/releases/v99.0.0"},
    )
    monkeypatch.setattr(fractalpus_cli, "_is_auto_upgrade_hook_enabled", lambda: False)
    monkeypatch.setattr(
        fractalpus_cli,
        "_resolve_github_ref",
        lambda repo_slug, ref: {"ok": True, "commit_sha": "deadbeef" * 5},
    )

    rc_check = fractalpus_cli.main([
        "upgrade",
        "--check",
        "--json",
        "--plugins-dir",
        str(plugins_dir),
    ])
    assert rc_check == 0
    check_payload = json.loads(capsys.readouterr().out)
    assert check_payload["latest_release"] == "v99.0.0"
    assert check_payload["update_available"] is True
    assert check_payload["upgrade_command"] == "fractalpus upgrade --latest"
    assert check_payload["auto_upgrade_hook_enabled"] is False
    assert check_payload["release_url"] == "https://example.invalid/releases/v99.0.0"

    rc_latest = fractalpus_cli.main([
        "upgrade",
        "--latest",
        "--dry-run",
        "--json",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
    ])
    assert rc_latest == 0
    latest_payload = json.loads(capsys.readouterr().out)
    assert latest_payload["from_github"] is True
    assert latest_payload["ref"] == "v99.0.0"
    assert latest_payload["commit_sha"] == "deadbeef" * 5
    assert latest_payload["dry_run"] is True


def test_upgrade_dry_run_no_mutation_and_concise_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True)
    ops_cfg = repo / ".ops" / "fractalpus.json"
    agents_md = repo / "AGENTS.md"
    ops_cfg.write_text('{"schema_version": "1.0"}\n', encoding="utf-8")
    agents_md.write_text("# Agents\n", encoding="utf-8")

    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    monkeypatch.setattr(fractalpus_cli, "find_plugin_root", lambda: REPO_ROOT)
    rc = fractalpus_cli.main([
        "upgrade",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--dry-run",
    ])
    assert rc == 0
    out = capsys.readouterr().out
    assert "dry-run" in out.lower() or "dry_run" in out.lower() or "would" in out.lower()
    # Must not mutate .ops/fractalpus.json or AGENTS.md
    assert ops_cfg.read_text(encoding="utf-8") == '{"schema_version": "1.0"}\n'
    assert agents_md.read_text(encoding="utf-8") == "# Agents\n"


def test_upgrade_windows_temp_cleanup_and_lock_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    stale_tmp = plugins_dir / "~-fractalpus-stale"
    stale_tmp.mkdir()
    (stale_tmp / "leftover.txt").write_text("stale", encoding="utf-8")

    target_dir = plugins_dir / "fractalpus"
    target_dir.mkdir()
    (target_dir / "old.txt").write_text("old", encoding="utf-8")

    # Simulate transient PermissionError on first rmtree/replace attempt, then success
    attempts = {"count": 0}
    real_rmtree = fractalpus_cli.shutil.rmtree

    def flaky_rmtree(path, *args, **kwargs):
        if Path(path) == target_dir and attempts["count"] == 0:
            attempts["count"] += 1
            raise PermissionError("simulated Windows file lock")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(fractalpus_cli.shutil, "rmtree", flaky_rmtree)
    monkeypatch.setattr(fractalpus_cli.time, "sleep", lambda *_a, **_kw: None)

    report = fractalpus_cli._refresh_plugin_install(
        plugin_root=REPO_ROOT,
        plugins_dir=plugins_dir,
        mode="copy",
        dry_run=False,
    )
    assert report.get("ok", True) is True
    assert not stale_tmp.exists(), "Stale ~-* temp folder should be cleaned up"
    assert target_dir.is_dir()
