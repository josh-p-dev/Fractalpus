"""End-to-end integration tests for the native pre-tool-use external repo PR gate."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _resolve_native_binary() -> Path:
    env_bin = os.environ.get("FRACTALPUS_NATIVE_HOOK_BIN")
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file():
            return candidate

    exe_name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    for profile in ("release", "debug"):
        candidate = REPO_ROOT / "fractalpus-native" / "target" / profile / exe_name
        if candidate.is_file():
            return candidate

    which_bin = shutil.which("fractalpus-native")
    if which_bin:
        return Path(which_bin)

    pytest.skip("fractalpus-native binary not available")


def _resolve_git() -> str:
    git_bin = shutil.which("git")
    if not git_bin:
        pytest.skip("git executable not available")
    return git_bin


def _run_git(git_bin: str, cwd: Path, *args: str) -> None:
    subprocess.run(
        [git_bin, *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_git_repo(
    git_bin: str,
    path: Path,
    *,
    origin: str | None = None,
    branch: str = "main",
) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _run_git(git_bin, path, "init", "-b", "main")
    _run_git(
        git_bin,
        path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "init",
    )
    if origin is not None:
        _run_git(git_bin, path, "remote", "add", "origin", origin)
    if branch != "main":
        _run_git(git_bin, path, "checkout", "-b", branch)
    return path


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _invoke_pre_tool_use(
    binary: Path,
    *,
    cwd: Path,
    ws_repo: Path,
    cmd: str,
) -> dict[str, Any]:
    payload = {
        "cwd": str(cwd),
        "workspace_paths": [str(ws_repo)],
        "level": "L3",
        "tool_name": "run_command",
        "tool_input": {"CommandLine": cmd},
    }
    proc = subprocess.run(
        [str(binary), "hooks", "pre-tool-use"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.stdout.strip(), (
        f"Expected JSON stdout from pre-tool-use (rc={proc.returncode}, stderr={proc.stderr!r})"
    )
    result: dict[str, Any] = json.loads(proc.stdout)
    assert result.get("decision") in {"allow", "deny"}, f"Unexpected hook response: {result!r}"
    return result


@pytest.fixture
def hook_binary() -> Path:
    return _resolve_native_binary()


@pytest.fixture
def git_bin() -> str:
    return _resolve_git()


@pytest.fixture
def repo_layout(tmp_path: Path, git_bin: str) -> dict[str, Path]:
    ws_repo = _init_git_repo(
        git_bin,
        tmp_path / "Fractalpus",
        origin="https://github.com/josh-p-dev/Fractalpus.git",
        branch="main",
    )
    _write_json(
        ws_repo / "fractalpus.config.json",
        {"github": {"repo": "josh-p-dev/Fractalpus"}},
    )
    _write_json(
        ws_repo / ".ops" / "fractalpus.json",
        {"pr_verify_gate": {"require_create_receipt": True}},
    )

    ext_repo = _init_git_repo(
        git_bin,
        tmp_path / "Smartscript-Depot",
        origin="https://github.com/josh-p-dev/Smartscript-Depot.git",
        branch="feat/v020-l2d-mantra-docs-pkg",
    )

    dup_ws = _init_git_repo(
        git_bin,
        tmp_path / "Fractalpus-clone",
        origin="https://github.com/josh-p-dev/Fractalpus.git",
        branch="feat/spoof",
    )

    no_origin = _init_git_repo(
        git_bin,
        tmp_path / "evil-no-origin",
        origin=None,
        branch="feat/evil",
    )

    return {
        "ws_repo": ws_repo,
        "ext_repo": ext_repo,
        "dup_ws": dup_ws,
        "no_origin": no_origin,
    }


def test_external_repo_cd_with_explicit_repo_allowed(
    hook_binary: Path, repo_layout: dict[str, Path]
) -> None:
    res = _invoke_pre_tool_use(
        hook_binary,
        cwd=repo_layout["ws_repo"],
        ws_repo=repo_layout["ws_repo"],
        cmd='cd ../Smartscript-Depot && gh pr create -R josh-p-dev/Smartscript-Depot --title "v0.2.0"',
    )
    assert res["decision"] == "allow", res


def test_external_repo_cd_implicit_repo_allowed(
    hook_binary: Path, repo_layout: dict[str, Path]
) -> None:
    res = _invoke_pre_tool_use(
        hook_binary,
        cwd=repo_layout["ws_repo"],
        ws_repo=repo_layout["ws_repo"],
        cmd='cd ../Smartscript-Depot && gh pr create --title "v0.2.0"',
    )
    assert res["decision"] == "allow", res


def test_external_repo_direct_cwd_allowed(
    hook_binary: Path, repo_layout: dict[str, Path]
) -> None:
    res = _invoke_pre_tool_use(
        hook_binary,
        cwd=repo_layout["ext_repo"],
        ws_repo=repo_layout["ws_repo"],
        cmd='gh pr create -R josh-p-dev/Smartscript-Depot --title "v0.2.0"',
    )
    assert res["decision"] == "allow", res


def test_external_repo_explicit_repo_and_head_from_ws_main_allowed(
    hook_binary: Path, repo_layout: dict[str, Path]
) -> None:
    res = _invoke_pre_tool_use(
        hook_binary,
        cwd=repo_layout["ws_repo"],
        ws_repo=repo_layout["ws_repo"],
        cmd=(
            "gh pr create -R josh-p-dev/Smartscript-Depot "
            '--head feat/v020-l2d-mantra-docs-pkg --base main --title "v0.2.0"'
        ),
    )
    assert res["decision"] == "allow", res


def test_external_repo_head_main_denied(
    hook_binary: Path, repo_layout: dict[str, Path]
) -> None:
    res = _invoke_pre_tool_use(
        hook_binary,
        cwd=repo_layout["ws_repo"],
        ws_repo=repo_layout["ws_repo"],
        cmd='gh pr create -R josh-p-dev/Smartscript-Depot --head main --title "bad"',
    )
    assert res["decision"] == "deny", res


def test_external_repo_forbidden_script_tag_denied(
    hook_binary: Path, repo_layout: dict[str, Path]
) -> None:
    res = _invoke_pre_tool_use(
        hook_binary,
        cwd=repo_layout["ws_repo"],
        ws_repo=repo_layout["ws_repo"],
        cmd='gh pr create -R josh-p-dev/Smartscript-Depot --body "forbidden_script_tag"',
    )
    assert res["decision"] == "deny", res


@pytest.mark.parametrize(
    "cmd",
    [
        'gh pr create --title "test"',
        'gh pr create -R josh-p-dev/Fractalpus --title "test"',
    ],
)
def test_workspace_repo_on_main_denied(
    hook_binary: Path, repo_layout: dict[str, Path], cmd: str
) -> None:
    res = _invoke_pre_tool_use(
        hook_binary,
        cwd=repo_layout["ws_repo"],
        ws_repo=repo_layout["ws_repo"],
        cmd=cmd,
    )
    assert res["decision"] == "deny", res


@pytest.mark.parametrize(
    "cmd",
    [
        'gh pr create --title "test"',
        'gh pr create -R josh-p-dev/Fractalpus --title "test"',
    ],
)
def test_workspace_repo_feature_branch_without_receipt_denied(
    hook_binary: Path, git_bin: str, repo_layout: dict[str, Path], cmd: str
) -> None:
    _run_git(git_bin, repo_layout["ws_repo"], "checkout", "-b", "feat/ws-test")
    res = _invoke_pre_tool_use(
        hook_binary,
        cwd=repo_layout["ws_repo"],
        ws_repo=repo_layout["ws_repo"],
        cmd=cmd,
    )
    assert res["decision"] == "deny", res


def test_external_repo_spoofing_workspace_repo_flag_denied(
    hook_binary: Path, repo_layout: dict[str, Path]
) -> None:
    res = _invoke_pre_tool_use(
        hook_binary,
        cwd=repo_layout["ws_repo"],
        ws_repo=repo_layout["ws_repo"],
        cmd='cd ../Smartscript-Depot && gh pr create -R josh-p-dev/Fractalpus --title "spoof"',
    )
    assert res["decision"] == "deny", res


def test_duplicate_workspace_clone_denied(
    hook_binary: Path, repo_layout: dict[str, Path]
) -> None:
    res = _invoke_pre_tool_use(
        hook_binary,
        cwd=repo_layout["ws_repo"],
        ws_repo=repo_layout["ws_repo"],
        cmd='cd ../Fractalpus-clone && gh pr create --title "spoof"',
    )
    assert res["decision"] == "deny", res


def test_repo_without_origin_denied(
    hook_binary: Path, repo_layout: dict[str, Path]
) -> None:
    res = _invoke_pre_tool_use(
        hook_binary,
        cwd=repo_layout["ws_repo"],
        ws_repo=repo_layout["ws_repo"],
        cmd='cd ../evil-no-origin && gh pr create --title "spoof"',
    )
    assert res["decision"] == "deny", res


def test_env_gh_repo_override_denied(
    hook_binary: Path, repo_layout: dict[str, Path]
) -> None:
    res = _invoke_pre_tool_use(
        hook_binary,
        cwd=repo_layout["ws_repo"],
        ws_repo=repo_layout["ws_repo"],
        cmd='env GH_REPO=josh-p-dev/Smartscript-Depot gh pr create --title "env"',
    )
    assert res["decision"] == "deny", res


def test_external_repo_opt_in_receipt_gate_denied_without_receipt(
    hook_binary: Path, repo_layout: dict[str, Path]
) -> None:
    _write_json(
        repo_layout["ext_repo"] / ".ops" / "fractalpus.json",
        {"pr_verify_gate": {"require_create_receipt": True}},
    )
    res = _invoke_pre_tool_use(
        hook_binary,
        cwd=repo_layout["ws_repo"],
        ws_repo=repo_layout["ws_repo"],
        cmd='cd ../Smartscript-Depot && gh pr create --title "opt-in"',
    )
    assert res["decision"] == "deny", res
