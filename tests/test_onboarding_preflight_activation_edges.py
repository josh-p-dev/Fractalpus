"""Fail-closed edge-case tests for greenfield_preflight and profile_activation."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.onboarding_cells.greenfield_preflight import (
    inspect_api_keys,
    inspect_git_exclude,
    inspect_git_state,
    inspect_polyglot_stacks,
    render_greenfield_preflight_summary,
    run_greenfield_preflight,
)
from fractalpus.onboarding_cells.profile_activation import (
    DEFAULT_PROFILE,
    activate_profile_capabilities,
    format_capability_migration_summary,
    has_explicit_user_opt_out,
    run_non_destructive_capability_migration,
)


@pytest.mark.parametrize("bad_root", [None, 123, ["a"], "", "   "])
def test_inspect_git_state_rejects_invalid_repo_root(bad_root: Any) -> None:
    res = inspect_git_state(bad_root)
    assert res["initialized"] is False
    assert res["mode"] == "non_git"
    assert res["error"]


@pytest.mark.parametrize("bad_timeout", [True, False, 0, -1.5, math.nan, math.inf, -math.inf, "10"])
def test_inspect_git_state_rejects_invalid_timeout(tmp_path: Path, bad_timeout: Any) -> None:
    res = inspect_git_state(tmp_path, timeout=bad_timeout)
    assert res["initialized"] is False
    assert res["mode"] == "non_git"
    assert "timeout" in str(res["error"])


def test_inspect_git_state_rejects_missing_directory(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    res = inspect_git_state(missing)
    assert res["initialized"] is False
    assert res["mode"] == "non_git"
    assert "does not exist" in str(res["error"])


@pytest.mark.parametrize("bad_git_dir", [None, 42, [], "", "   "])
def test_inspect_git_exclude_handles_invalid_git_dir(bad_git_dir: Any) -> None:
    res = inspect_git_exclude(bad_git_dir)
    assert res["ready"] is False
    assert res["exists"] is False
    assert res["path"] is None


@pytest.mark.parametrize("bad_root", [None, 123, [], "", "   "])
def test_inspect_polyglot_stacks_fails_closed_on_invalid_root(bad_root: Any) -> None:
    assert inspect_polyglot_stacks(bad_root) == []


def test_inspect_polyglot_stacks_fails_closed_on_missing_dir(tmp_path: Path) -> None:
    assert inspect_polyglot_stacks(tmp_path / "missing_repo") == []


def test_inspect_api_keys_handles_malformed_env_and_providers() -> None:
    res = inspect_api_keys(
        env="not-a-mapping",  # type: ignore[arg-type]
        providers={
            "valid": ("MY_KEY", "", 123),  # type: ignore[dict-item]
            "string_not_seq": "MY_KEY",  # type: ignore[dict-item]
            "": ("IGNORED",),
        },
    )
    assert res["present_count"] == 0
    assert res["any_present"] is False
    assert res["providers"]["valid"]["env_vars_checked"] == ["MY_KEY"]
    assert res["providers"]["string_not_seq"]["env_vars_checked"] == []
    assert "" not in res["providers"]

    res_bad_providers = inspect_api_keys(
        env={"OPENROUTER_API_KEY": "placeholder" + "-val"},
        providers=["bad"],  # type: ignore[arg-type]
    )
    assert res_bad_providers["total_count"] == 0
    assert res_bad_providers["any_present"] is False


def test_inspect_api_keys_does_not_leak_secret_value() -> None:
    dummy_val = "example" + "-value-" + "98765"
    res = inspect_api_keys(env={"OPENROUTER_API_KEY": dummy_val})
    assert res["any_present"] is True
    assert dummy_val not in json.dumps(res)


@pytest.mark.parametrize("bad_timeout", [True, False, 0, -5, math.nan, math.inf, "5"])
def test_run_greenfield_preflight_rejects_invalid_timeout(tmp_path: Path, bad_timeout: Any) -> None:
    with pytest.raises(ValueError, match="timeout"):
        run_greenfield_preflight(tmp_path, timeout=bad_timeout)


@pytest.mark.parametrize("bad_root", [None, 99, {}])
def test_run_greenfield_preflight_rejects_non_path_root(bad_root: Any) -> None:
    with pytest.raises(TypeError, match="repo_root"):
        run_greenfield_preflight(bad_root)


@pytest.mark.parametrize("blank_root", ["", "   "])
def test_run_greenfield_preflight_rejects_blank_root(blank_root: str) -> None:
    with pytest.raises(ValueError, match="repo_root"):
        run_greenfield_preflight(blank_root)


def test_run_greenfield_preflight_valid_non_git_dir(tmp_path: Path) -> None:
    report = run_greenfield_preflight(tmp_path, env={})
    assert report["mode"] == "non_git"
    assert report["readiness_status"] == "blocked"
    summary = render_greenfield_preflight_summary(report)
    assert "BLOCKED" in summary


def test_render_greenfield_preflight_summary_handles_malformed_report() -> None:
    out_non_map = render_greenfield_preflight_summary("invalid")  # type: ignore[arg-type]
    assert "Onboarding Preflight:" in out_non_map

    out_malformed = render_greenfield_preflight_summary(
        {
            "git": {"initialized": True, "commit_count": True},
            "git_exclude": {"ready": False, "missing_patterns": "not-a-list"},
            "stacks": "not-a-list",
            "api_keys": {"providers": "bad"},
            "plugin_manifests": {"checked": True, "count": False},
            "next_steps": "not-a-list",
        }
    )
    assert "commits=0" in out_malformed
    assert "0 manifest(s)" in out_malformed


def test_has_explicit_user_opt_out_guards_invalid_inputs() -> None:
    assert has_explicit_user_opt_out("not-a-map", "autopilot") is False  # type: ignore[arg-type]
    assert has_explicit_user_opt_out({}, None) is False  # type: ignore[arg-type]
    assert has_explicit_user_opt_out({}, "   ") is False
    assert has_explicit_user_opt_out({"user_opt_outs": {"autopilot": True}}, "autopilot") is True


def test_activate_profile_capabilities_guards_invalid_types() -> None:
    with pytest.raises(TypeError, match="cfg"):
        activate_profile_capabilities("bad")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="profile"):
        activate_profile_capabilities({}, profile=123)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="explicit_overrides"):
        activate_profile_capabilities({}, explicit_overrides=["bad"])  # type: ignore[arg-type]


def test_activate_profile_capabilities_valid_baseline() -> None:
    updated, activations = activate_profile_capabilities({}, profile="balanced")
    assert updated["adhoc_interceptor"]["mode"] == "advisory"
    assert updated["smartscripts"]["worktree_sharing"]["enabled"] is True
    assert updated["native_hooks"]["enabled"] is True
    assert activations


@pytest.mark.parametrize("bad_root", [None, 123, "", "   "])
def test_run_non_destructive_capability_migration_invalid_root(bad_root: Any) -> None:
    res = run_non_destructive_capability_migration(bad_root)
    assert res["ok"] is False
    assert res["changed"] is False
    assert res["error"]


def test_run_non_destructive_capability_migration_missing_dir(tmp_path: Path) -> None:
    res = run_non_destructive_capability_migration(tmp_path / "no_such_dir")
    assert res["ok"] is False
    assert res["changed"] is False
    assert "does not exist" in res["error"]


def test_format_capability_migration_summary_handles_malformed_report() -> None:
    assert DEFAULT_PROFILE in format_capability_migration_summary("bad")  # type: ignore[arg-type]
    text = format_capability_migration_summary(
        {"profile": "balanced", "activated": "not-a-seq", "needs_opt_in": 42}
    )
    assert "already up to date" in text
