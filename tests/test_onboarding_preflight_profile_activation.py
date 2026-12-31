"""Behavioral tests for onboarding greenfield preflight & profile activation hardening (#6108)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from fractalpus.onboarding_cells import greenfield_preflight, profile_activation


def _init_git_repo(repo_dir: Path, *, with_commit: bool = False) -> None:
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    if with_commit:
        (repo_dir / "README.md").write_text("# test\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "initial"],
            cwd=str(repo_dir),
            check=True,
            capture_output=True,
        )


def test_inspect_git_state_fails_closed_on_empty_and_missing_path(tmp_path: Path) -> None:
    empty_res = greenfield_preflight.inspect_git_state("   ")
    assert empty_res["initialized"] is False
    assert empty_res["mode"] == "non_git"
    assert empty_res["error"]

    missing_res = greenfield_preflight.inspect_git_state(tmp_path / "does-not-exist")
    assert missing_res["initialized"] is False
    assert missing_res["mode"] == "non_git"
    assert "does not exist" in str(missing_res["error"])


def test_run_greenfield_preflight_rejects_invalid_timeout(tmp_path: Path) -> None:
    for bad in (0, -1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="timeout"):
            greenfield_preflight.run_greenfield_preflight(tmp_path, timeout=bad)


def test_run_greenfield_preflight_happy_path_and_presence_only_keys(tmp_path: Path) -> None:
    _init_git_repo(tmp_path, with_commit=True)
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text(".ops/\nworktrees/\n", encoding="utf-8")

    synthetic_value = "synth" + "_never_leak_" + "12345"
    report = greenfield_preflight.run_greenfield_preflight(
        tmp_path,
        env={"OPENAI_API_KEY": synthetic_value},
    )
    assert report["schema_version"] == greenfield_preflight.PREFLIGHT_SCHEMA_VERSION
    assert report["mode"] == "brownfield"
    assert report["readiness_status"] == "ready"
    assert report["api_keys"]["providers"]["openai"]["present"] is True
    assert synthetic_value not in json.dumps(report)

    summary = greenfield_preflight.render_greenfield_preflight_summary(report)
    assert "READY" in summary
    assert synthetic_value not in summary


def test_run_greenfield_preflight_non_git_is_blocked(tmp_path: Path) -> None:
    report = greenfield_preflight.run_greenfield_preflight(tmp_path, env={})
    assert report["mode"] == "non_git"
    assert report["readiness_status"] == "blocked"
    assert "git init" in report["next_steps"]


def test_activate_profile_capabilities_rejects_non_mapping_cfg() -> None:
    with pytest.raises(TypeError, match="Mapping"):
        profile_activation.activate_profile_capabilities(["not", "a", "dict"])  # type: ignore[arg-type]


def test_activate_profile_capabilities_respects_opt_out_and_does_not_mutate_input(
    tmp_path: Path,
) -> None:
    original = {
        "autonomy_profile": "high",
        "user_opt_outs": {"ghost_hands": True},
    }
    updated, activations = profile_activation.activate_profile_capabilities(
        original,
        user_config_path=tmp_path / "missing-user-config.json",
    )
    assert "ghost_hands" not in updated
    assert updated["autopilot"]["enabled"] is True
    assert "autopilot" not in original
    assert any(item["capability"] == "autopilot" for item in activations)


def test_migration_fails_closed_on_corrupt_config_without_overwrite(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cfg_path = ops_dir / "fractalpus.json"
    corrupt_text = "{not valid json"
    cfg_path.write_text(corrupt_text, encoding="utf-8")

    result = profile_activation.run_non_destructive_capability_migration(
        tmp_path,
        user_config_path=tmp_path / "missing-user-config.json",
    )
    assert result["ok"] is False
    assert result["changed"] is False
    assert "invalid JSON" in str(result["error"])
    assert cfg_path.read_text(encoding="utf-8") == corrupt_text
    assert not (ops_dir / "onboarding_state.json").exists()


def test_migration_fails_closed_on_non_object_json(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cfg_path = ops_dir / "fractalpus.json"
    cfg_path.write_text('["array"]', encoding="utf-8")

    result = profile_activation.run_non_destructive_capability_migration(
        tmp_path,
        user_config_path=tmp_path / "missing-user-config.json",
    )
    assert result["ok"] is False
    assert result["changed"] is False
    assert "JSON object" in str(result["error"])


def test_migration_atomic_write_and_onboarding_notice(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cfg_path = ops_dir / "fractalpus.json"
    cfg_path.write_text(json.dumps({"autonomy_profile": "balanced"}), encoding="utf-8")

    result = profile_activation.run_non_destructive_capability_migration(
        tmp_path,
        user_config_path=tmp_path / "missing-user-config.json",
        installed_version="v1.2.3",
    )
    assert result["ok"] is True
    assert result["changed"] is True
    updated = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert updated["native_hooks"]["enabled"] is True
    assert updated["ghost_hands"]["enabled"] is True

    state = json.loads((ops_dir / "onboarding_state.json").read_text(encoding="utf-8"))
    assert state["auto_enabled_notice"]["version"] == "1.2.3"
    assert state["auto_enabled_notice"]["shown"] is False


def test_no_bucket_a_host_path_literals_in_onboarding_cells() -> None:
    win_prefix = "C:" + "\\" + "Users" + "\\"
    mac_prefix = "/" + "Users" + "/"
    for mod in (greenfield_preflight, profile_activation):
        src = Path(mod.__file__).read_text(encoding="utf-8")
        assert win_prefix not in src
        assert mac_prefix not in src
