"""Hermetic unit tests for worktree config inheritance and CLI bus forwarding."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import config_loader, fractalpus_cli  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_ambient_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Ensure tests are 100% hermetic regardless of host user config or env vars."""
    empty_user_cfg = tmp_path / "isolated_user_config.json"
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(empty_user_cfg))
    monkeypatch.setenv("PLUGIN_ROOT", str(REPO_ROOT))
    monkeypatch.setenv("FRACTALPUS_ROOT", str(REPO_ROOT))
    for var in (
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_MODEL_LOCK",
        "FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT",
        "FRACTALPUS_GITHUB_REPO",
        "FRACTALPUS_MODEL_L0",
        "FRACTALPUS_MODEL_L1",
        "FRACTALPUS_MODEL_L2",
        "FRACTALPUS_MODEL_L3",
        "FRACTALPUS_MODEL_L3_SUBAGENT",
        "FRACTALPUS_MODEL_WORKER",
        "FRACTALPUS_MODEL_SUBAGENT",
        "FRACTALPUS_MODEL_PEER_SNIPER",
        "FRACTALPUS_PEER_SNIPER_EFFORT",
        "FRACTALPUS_BANNED_MODELS",
        "FRACTALPUS_BANNED_MODELS_MODE",
        "FRACTALPUS_UNBAN_MODELS",
        "FRACTALPUS_WORKTREE_ROOT",
        "FRACTALPUS_OPS_RUNTIME_DIR",
        "FRACTALPUS_CURRENT_STATE_PATH",
        "FRACTALPUS_SHIFTS_DIR",
        "ANTIGRAVITY_PROJECT_ID",
    ):
        monkeypatch.delenv(var, raising=False)
    return empty_user_cfg


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _make_linked_worktree(
    base: Path,
    *,
    primary_name: str = "primary",
    worktree_name: str = "wt1",
    primary_config: dict[str, Any] | None = None,
    relative_gitdir: bool = False,
    backslash_paths: bool = False,
    commondir_text: str | None = None,
) -> tuple[Path, Path]:
    """Create a realistic primary repo + linked git worktree layout on disk."""
    primary = base / primary_name
    git_dir = primary / ".git"
    wt_admin = git_dir / "worktrees" / worktree_name
    wt_admin.mkdir(parents=True)

    worktree = base / worktree_name
    worktree.mkdir(parents=True)

    if primary_config is not None:
        _write_json(primary / ".ops" / "fractalpus.json", primary_config)

    if relative_gitdir:
        gitdir_val = os.path.relpath(wt_admin, worktree)
    else:
        gitdir_val = str(wt_admin)

    if backslash_paths:
        gitdir_val = gitdir_val.replace("/", "\\")
    else:
        gitdir_val = gitdir_val.replace("\\", "/")

    (worktree / ".git").write_text(f"gitdir: {gitdir_val}\n", encoding="utf-8")

    cd_val = "../.." if commondir_text is None else commondir_text
    if commondir_text is None and backslash_paths:
        cd_val = "..\\.."
    (wt_admin / "commondir").write_text(f"{cd_val}\n", encoding="utf-8")
    return primary, worktree


def _forbid_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("subprocess.run must not be called")

    monkeypatch.setattr(subprocess, "run", _fail)


# ---------------------------------------------------------------------------
# 1. Worktree config inheritance (resolve_primary_repo_root & load_config)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("relative_gitdir", "backslash_paths"),
    [
        (False, False),  # absolute POSIX slashes
        (True, False),   # relative POSIX slashes
        (False, True),   # absolute Windows backslashes
        (True, True),    # relative Windows backslashes
    ],
    ids=["abs-posix", "rel-posix", "abs-win", "rel-win"],
)
def test_linked_worktree_inherits_primary_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_ambient_env: Path,
    relative_gitdir: bool,
    backslash_paths: bool,
) -> None:
    _forbid_subprocess(monkeypatch)
    primary_cfg = {
        "gear_state": {"active_gear": "overdrive"},
        "models": {
            "l1": "gemini-4-neon-medium",
            "l2": "gemini-helium-high",
        },
        "paths": {
            "worktree_root": "/primary/worktrees",
            "shifts_dir": "/primary/shifts",
        },
        "github": {"repo": "example-org/primary-repo"},
    }
    primary, worktree = _make_linked_worktree(
        tmp_path,
        primary_config=primary_cfg,
        relative_gitdir=relative_gitdir,
        backslash_paths=backslash_paths,
    )

    assert config_loader.resolve_primary_repo_root(worktree) == primary.resolve()
    assert config_loader.resolve_primary_repo_root(str(worktree)) == primary.resolve()

    loaded = config_loader.load_config(
        cwd=worktree,
        plugin_root=REPO_ROOT,
        user_config_path=_isolate_ambient_env,
    )
    assert loaded["gear_state"]["active_gear"] == "overdrive"
    assert loaded["models"]["l1"] == "gemini-4-neon-medium"
    assert loaded["models"]["l2"] == "gemini-helium-high"
    assert loaded["paths"]["worktree_root"] == "/primary/worktrees"
    assert loaded["paths"]["shifts_dir"] == "/primary/shifts"
    assert loaded["github"]["repo"] == "example-org/primary-repo"


def test_linked_worktree_subdirectory_inherits_primary_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_ambient_env: Path,
) -> None:
    _forbid_subprocess(monkeypatch)
    _, worktree = _make_linked_worktree(
        tmp_path,
        primary_config={
            "gear_state": {"active_gear": "overdrive"},
            "github": {"repo": "example-org/nested-wt"},
        },
    )
    nested = worktree / "pkg" / "sub"
    nested.mkdir(parents=True)

    loaded = config_loader.load_config(
        cwd=nested,
        plugin_root=REPO_ROOT,
        user_config_path=_isolate_ambient_env,
    )
    assert loaded["gear_state"]["active_gear"] == "overdrive"
    assert loaded["github"]["repo"] == "example-org/nested-wt"


def test_worktree_local_and_committed_configs_override_primary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_ambient_env: Path,
) -> None:
    _forbid_subprocess(monkeypatch)
    primary, worktree = _make_linked_worktree(
        tmp_path,
        primary_config={
            "gear_state": {"active_gear": "overdrive"},
            "models": {
                "l1": "gemini-4-neon-medium",
                "l2": "gemini-helium-high",
                "worker": "gemini-helium-low",
            },
            "paths": {
                "worktree_root": "/primary/worktrees",
                "shifts_dir": "/primary/shifts",
            },
            "github": {"repo": "example-org/primary-repo"},
        },
    )
    _write_json(
        worktree / ".ops" / "fractalpus.json",
        {
            "models": {"l2": "gemini-helium-medium"},
            "paths": {"worktree_root": "/worktree/committed"},
        },
    )
    _write_json(
        worktree / ".ops" / "fractalpus.local.json",
        {
            "paths": {"worktree_root": "/worktree/local"},
        },
    )

    assert config_loader.resolve_primary_repo_root(worktree) == primary.resolve()
    loaded = config_loader.load_config(
        cwd=worktree,
        plugin_root=REPO_ROOT,
        user_config_path=_isolate_ambient_env,
    )
    # Overridden in worktree layers
    assert loaded["models"]["l2"] == "gemini-helium-medium"
    assert loaded["paths"]["worktree_root"] == "/worktree/local"
    # Non-overridden primary values remain inherited
    assert loaded["gear_state"]["active_gear"] == "overdrive"
    assert loaded["models"]["l1"] == "gemini-4-neon-medium"
    assert loaded["models"]["worker"] == "gemini-helium-low"
    assert loaded["paths"]["shifts_dir"] == "/primary/shifts"
    assert loaded["github"]["repo"] == "example-org/primary-repo"


# ---------------------------------------------------------------------------
# 2. Strict test isolation & safety guards
# ---------------------------------------------------------------------------


def test_regular_git_repo_does_not_inherit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_ambient_env: Path,
) -> None:
    _forbid_subprocess(monkeypatch)
    outer = tmp_path / "outer"
    _write_json(
        outer / ".ops" / "fractalpus.json",
        {"gear_state": {"active_gear": "overdrive"}, "github": {"repo": "outer/bleed"}},
    )
    repo = outer / "regular_repo"
    (repo / ".git").mkdir(parents=True)

    assert config_loader.resolve_primary_repo_root(repo) is None
    loaded = config_loader.load_config(
        cwd=repo,
        plugin_root=REPO_ROOT,
        user_config_path=_isolate_ambient_env,
    )
    assert loaded["github"]["repo"] == ""
    assert loaded["gear_state"].get("active_gear") != "overdrive"


def test_plain_temp_dir_returns_none_and_does_not_bleed_host_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_ambient_env: Path,
) -> None:
    _forbid_subprocess(monkeypatch)
    plain = tmp_path / "plain_dir"
    plain.mkdir()

    assert config_loader.resolve_primary_repo_root(plain) is None
    baseline = config_loader.load_config(
        cwd=plain,
        plugin_root=REPO_ROOT,
        user_config_path=_isolate_ambient_env,
    )
    # Without host user config or repo config, plugin defaults apply cleanly.
    plugin_default = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8-sig"))
    assert baseline["github"]["repo"] == plugin_default.get("github", {}).get("repo", "")


def test_git_submodule_without_commondir_returns_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_ambient_env: Path,
) -> None:
    _forbid_subprocess(monkeypatch)
    parent = tmp_path / "parent"
    _write_json(
        parent / ".ops" / "fractalpus.json",
        {"gear_state": {"active_gear": "overdrive"}, "github": {"repo": "parent/repo"}},
    )
    mod_gitdir = parent / ".git" / "modules" / "sub"
    mod_gitdir.mkdir(parents=True)

    sub = parent / "sub"
    sub.mkdir()
    (sub / ".git").write_text("gitdir: ../.git/modules/sub\n", encoding="utf-8")

    assert config_loader.resolve_primary_repo_root(sub) is None
    loaded = config_loader.load_config(
        cwd=sub,
        plugin_root=REPO_ROOT,
        user_config_path=_isolate_ambient_env,
    )
    assert loaded["github"]["repo"] == ""
    assert loaded["gear_state"].get("active_gear") != "overdrive"


def test_bare_repo_commondir_returns_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_ambient_env: Path,
) -> None:
    _forbid_subprocess(monkeypatch)
    bare = tmp_path / "repo.git"
    wt_admin = bare / "worktrees" / "wt1"
    wt_admin.mkdir(parents=True)
    (wt_admin / "commondir").write_text("../..\n", encoding="utf-8")

    # Even if a sibling .ops/fractalpus.json existed at tmp_path, bare repo must return None.
    _write_json(
        tmp_path / ".ops" / "fractalpus.json",
        {"github": {"repo": "should/not-inherit"}},
    )
    wt = tmp_path / "wt1"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wt_admin}\n", encoding="utf-8")

    assert config_loader.resolve_primary_repo_root(wt) is None


@pytest.mark.parametrize(
    ("dotgit_content", "create_gitdir", "commondir_content"),
    [
        ("", False, None),
        ("not a gitdir pointer\n", False, None),
        ("gitdir:\n", False, None),
        ("gitdir:   \n", False, None),
        ("gitdir: ./does/not/exist\n", False, None),
        ("gitdir: ./valid_gitdir\n", True, None),          # missing commondir file
        ("gitdir: ./valid_gitdir\n", True, ""),            # empty commondir file
        ("gitdir: ./valid_gitdir\n", True, "./nope/git"),  # dangling commondir path
    ],
    ids=[
        "empty-dotgit",
        "garbage-dotgit",
        "empty-gitdir-value",
        "whitespace-gitdir-value",
        "dangling-gitdir",
        "missing-commondir",
        "empty-commondir",
        "dangling-commondir",
    ],
)
def test_malformed_empty_or_dangling_git_metadata_fails_safe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dotgit_content: str,
    create_gitdir: bool,
    commondir_content: str | None,
) -> None:
    _forbid_subprocess(monkeypatch)
    repo = tmp_path / "broken_wt"
    repo.mkdir()
    (repo / ".git").write_text(dotgit_content, encoding="utf-8")
    if create_gitdir:
        gd = repo / "valid_gitdir"
        gd.mkdir()
        if commondir_content is not None:
            (gd / "commondir").write_text(commondir_content, encoding="utf-8")

    assert config_loader.resolve_primary_repo_root(repo) is None


def test_disable_inheritance_via_env_and_kwarg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_ambient_env: Path,
) -> None:
    _forbid_subprocess(monkeypatch)
    _, worktree = _make_linked_worktree(
        tmp_path,
        primary_config={
            "gear_state": {"active_gear": "overdrive"},
            "github": {"repo": "example-org/primary-repo"},
        },
    )

    # Disabled via explicit kwarg
    kw_loaded = config_loader.load_config(
        cwd=worktree,
        plugin_root=REPO_ROOT,
        user_config_path=_isolate_ambient_env,
        inherit_worktree_config=False,
    )
    assert kw_loaded["github"]["repo"] == ""
    assert kw_loaded["gear_state"].get("active_gear") != "overdrive"

    # Disabled via env var
    monkeypatch.setenv("FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT", "1")
    env_loaded = config_loader.load_config(
        cwd=worktree,
        plugin_root=REPO_ROOT,
        user_config_path=_isolate_ambient_env,
    )
    assert env_loaded["github"]["repo"] == ""
    assert env_loaded["gear_state"].get("active_gear") != "overdrive"


def test_model_lock_via_user_config_strips_inherited_primary_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocess(monkeypatch)
    user_cfg = _write_json(
        tmp_path / "user_lock.json",
        {
            "model_lock": True,
            "models": {
                "l1": "gemini-locked-l1",
                "l2": "gemini-locked-l2",
                "worker": "gemini-locked-worker",
            },
        },
    )
    _, worktree = _make_linked_worktree(
        tmp_path,
        primary_config={
            "gear_state": {"active_gear": "overdrive"},
            "github": {"repo": "example-org/locked-repo"},
            "models": {
                "l1": "gemini-primary-l1",
                "l2": "gemini-primary-l2",
                "worker": "gemini-primary-worker",
                "aliases": {"fast": "gemini-primary-worker"},
            },
        },
    )

    loaded = config_loader.load_config(
        cwd=worktree,
        plugin_root=REPO_ROOT,
        user_config_path=user_cfg,
    )
    assert loaded["models"]["l1"] == "gemini-locked-l1"
    assert loaded["models"]["l2"] == "gemini-locked-l2"
    assert loaded["models"]["worker"] == "gemini-locked-worker"
    assert "fast" not in (loaded["models"].get("aliases") or {})
    # Non-model primary keys remain inherited
    assert loaded["gear_state"]["active_gear"] == "overdrive"
    assert loaded["github"]["repo"] == "example-org/locked-repo"


def test_model_lock_via_env_strips_inherited_primary_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_ambient_env: Path,
) -> None:
    _forbid_subprocess(monkeypatch)
    monkeypatch.setenv("FRACTALPUS_MODEL_LOCK", "1")
    _, worktree = _make_linked_worktree(
        tmp_path,
        primary_config={
            "gear_state": {"active_gear": "overdrive"},
            "github": {"repo": "example-org/env-locked-repo"},
            "models": {
                "l1": "gemini-primary-l1",
                "l2": "gemini-primary-l2",
            },
        },
    )
    baseline = config_loader.load_config(
        cwd=tmp_path,
        plugin_root=REPO_ROOT,
        user_config_path=_isolate_ambient_env,
    )
    loaded = config_loader.load_config(
        cwd=worktree,
        plugin_root=REPO_ROOT,
        user_config_path=_isolate_ambient_env,
    )
    assert loaded["models"]["l1"] == baseline["models"]["l1"]
    assert loaded["models"]["l2"] == baseline["models"]["l2"]
    assert loaded["gear_state"]["active_gear"] == "overdrive"
    assert loaded["github"]["repo"] == "example-org/env-locked-repo"


def test_collect_config_overrides_includes_inherited_and_respects_disable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_ambient_env: Path,
) -> None:
    _forbid_subprocess(monkeypatch)
    _, worktree = _make_linked_worktree(
        tmp_path,
        primary_config={
            "gear_state": {"active_gear": "overdrive"},
            "github": {"repo": "example-org/overrides-repo"},
            "models": {"l2": "gemini-override-l2"},
        },
    )
    _write_json(
        worktree / ".ops" / "fractalpus.local.json",
        {"paths": {"worktree_root": "/wt/override"}},
    )

    overrides = config_loader.collect_config_overrides(
        cwd=worktree,
        plugin_root=REPO_ROOT,
        user_config_path=_isolate_ambient_env,
    )
    by_key = {item["key"]: item for item in overrides}
    assert by_key["gear_state.active_gear"]["value"] == "overdrive"
    assert by_key["github.repo"]["value"] == "example-org/overrides-repo"
    assert by_key["models.l2"]["value"] == "gemini-override-l2"
    assert by_key["paths.worktree_root"]["value"] == "/wt/override"

    disabled = config_loader.collect_config_overrides(
        cwd=worktree,
        plugin_root=REPO_ROOT,
        user_config_path=_isolate_ambient_env,
        inherit_worktree_config=False,
    )
    disabled_by_key = {item["key"]: item for item in disabled}
    assert "github.repo" not in disabled_by_key
    assert "models.l2" not in disabled_by_key
    assert "gear_state.active_gear" not in disabled_by_key
    assert disabled_by_key["paths.worktree_root"]["value"] == "/wt/override"


# ---------------------------------------------------------------------------
# 3. fractalpus_cli._normalize_bus_forwarded_args & _dispatch_bus
# ---------------------------------------------------------------------------


def test_normalize_bus_launch_one_registry_out_separate_arg() -> None:
    args, target_cwd = fractalpus_cli._normalize_bus_forwarded_args(
        ["launch-one", "--slot", "s1", "--registry-out", "foo.json"]
    )
    assert args == ["launch-one", "--slot", "s1", "--registry-json", "foo.json"]
    assert target_cwd is None


def test_normalize_bus_launch_one_registry_out_equals_form() -> None:
    args, target_cwd = fractalpus_cli._normalize_bus_forwarded_args(
        ["launch-one", "--slot", "s1", "--registry-out=foo.json"]
    )
    assert args == ["launch-one", "--slot", "s1", "--registry-json=foo.json"]
    assert target_cwd is None


@pytest.mark.parametrize(
    "forwarded",
    [
        ["launch-one", "--registry-json", "a.json", "--registry-out", "b.json"],
        ["launch-one", "--registry-json=a.json", "--registry-out=b.json"],
        ["launch-one", "--registry-out", "b.json", "--registry-json", "a.json"],
        ["launch-one", "--registry-out=b.json", "--registry-json=a.json"],
    ],
    ids=["json-then-out", "eq-json-then-out", "out-then-json", "eq-out-then-json"],
)
def test_normalize_bus_launch_one_preserves_explicit_registry_json_without_duplicating(
    forwarded: list[str],
) -> None:
    args, target_cwd = fractalpus_cli._normalize_bus_forwarded_args(forwarded)
    assert target_cwd is None
    json_flag_count = sum(1 for a in args if a == "--registry-json" or a.startswith("--registry-json="))
    assert json_flag_count == 1
    assert "--registry-out" not in args
    assert not any(a.startswith("--registry-out=") for a in args)
    if "--registry-json" in args:
        idx = args.index("--registry-json")
        assert args[idx + 1] == "a.json"
    else:
        assert "--registry-json=a.json" in args


@pytest.mark.parametrize("subcmd", ["launch-one", "watch"])
def test_dispatch_bus_help_exits_zero(subcmd: str, capsys: pytest.CaptureFixture[str]) -> None:
    rc = fractalpus_cli._dispatch_bus([subcmd, "--help"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "usage:" in captured.out.lower()


@pytest.mark.parametrize("eq_form", [False, True], ids=["separate", "equals"])
def test_dispatch_bus_watch_repo_root_switches_cwd_and_resolves_relative_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    eq_form: bool,
) -> None:
    orig_cwd = tmp_path / "orig_cwd"
    target_root = tmp_path / "target_repo"
    orig_cwd.mkdir()
    target_root.mkdir()
    monkeypatch.chdir(orig_cwd)

    repo_root_flags = (
        [f"--repo-root={target_root}"] if eq_form else ["--repo-root", str(target_root)]
    )
    forwarded = [
        "watch",
        *repo_root_flags,
        "--manifest",
        "rel.json",
        "--shifts-dir",
        "rel_shifts",
        "--events-out=rel.jsonl",
    ]

    recorded: dict[str, Any] = {}

    def _fake_dispatch(
        module_name: str,
        args: list[str],
        *,
        prog_label: str,
        pass_argv: bool = True,
    ) -> int:
        recorded["module_name"] = module_name
        recorded["args"] = list(args)
        recorded["cwd"] = Path.cwd().resolve()
        recorded["prog_label"] = prog_label
        recorded["pass_argv"] = pass_argv
        return 0

    monkeypatch.setattr(fractalpus_cli, "_dispatch_script_main", _fake_dispatch)

    rc = fractalpus_cli._dispatch_bus(forwarded)
    assert rc == 0
    assert Path.cwd().resolve() == orig_cwd.resolve()
    assert recorded["module_name"] == "org_bus"
    assert recorded["cwd"] == target_root.resolve()

    out_args: list[str] = recorded["args"]
    assert "--repo-root" not in out_args
    assert not any(a.startswith("--repo-root=") for a in out_args)

    m_idx = out_args.index("--manifest")
    assert Path(out_args[m_idx + 1]).resolve() == (orig_cwd / "rel.json").resolve()
    s_idx = out_args.index("--shifts-dir")
    assert Path(out_args[s_idx + 1]).resolve() == (orig_cwd / "rel_shifts").resolve()
    events_flags = [a for a in out_args if a.startswith("--events-out=")]
    assert len(events_flags) == 1
    assert Path(events_flags[0].split("=", 1)[1]).resolve() == (orig_cwd / "rel.jsonl").resolve()


def test_dispatch_bus_watch_restores_cwd_when_dispatch_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_cwd = tmp_path / "orig_cwd"
    target_root = tmp_path / "target_repo"
    orig_cwd.mkdir()
    target_root.mkdir()
    monkeypatch.chdir(orig_cwd)

    def _boom(*args: Any, **kwargs: Any) -> int:
        assert Path.cwd().resolve() == target_root.resolve()
        raise RuntimeError("simulated org_bus failure")

    monkeypatch.setattr(fractalpus_cli, "_dispatch_script_main", _boom)

    with pytest.raises(RuntimeError, match="simulated org_bus failure"):
        fractalpus_cli._dispatch_bus(["watch", "--repo-root", str(target_root)])

    assert Path.cwd().resolve() == orig_cwd.resolve()


def test_dispatch_bus_watch_nonexistent_repo_root_returns_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    orig_cwd = tmp_path / "orig_cwd"
    orig_cwd.mkdir()
    monkeypatch.chdir(orig_cwd)
    missing = tmp_path / "does_not_exist"

    rc = fractalpus_cli._dispatch_bus(["watch", "--repo-root", str(missing)])
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.err.strip()
    assert "repo-root" in captured.err.lower() or "exist" in captured.err.lower() or "not found" in captured.err.lower()
    assert Path.cwd().resolve() == orig_cwd.resolve()


@pytest.mark.parametrize(
    "forwarded",
    [
        ["watch", "--repo-root"],
        ["watch", "--repo-root="],
    ],
    ids=["trailing-flag", "empty-equals"],
)
def test_dispatch_bus_watch_missing_repo_root_value_returns_2(
    forwarded: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = fractalpus_cli._dispatch_bus(forwarded)
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.err.strip()
