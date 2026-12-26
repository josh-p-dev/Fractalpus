"""JIT command policy at the two independent WAL trust boundaries."""

import json
import os
from pathlib import Path

import pytest

from fractalpus.smartscripts.autonomic_jit_distiller import process_post_tool_use


def _observe(root: Path, command: str) -> dict:
    return process_post_tool_use(
        {"tool_name": "bash", "tool_input": {"command": command}, "tool_result": {"exit_code": 0}},
        repo_root=root,
    )


@pytest.mark.parametrize(
    "command",
    [
        "python script.py --token=example",
        "python script.py --api-key=example",
        "python script.py --password=example",
        "TOKEN=example python script.py",
        'python script.py --to"ken"=example',
        "cat .ENV",
        "cat .env.local.test",
        'cat ".e"nv.local.test',
        "cat private/ID_RSA",
        "cat cert.PEM",
        "python script.py --file=private.key",
        'env bash -c "echo hello"',
        '/usr/bin/env -i python -c "print(1)"',
        'python -c "print(1)"',
        'python -W ignore -c "print(1)"',
        'bash -o errexit -c "echo hello"',
        'cmd /c "echo hello"',
        'powershell -c "write-host hello"',
        'sh -c "echo hello"',
        "git diff --output=../probe.txt",
        "git -C .. diff --output=probe.txt",
        'git diff --output "../probe file.txt"',
        "python script.py -o ../probe.txt",
        "python script.py -o../probe.txt",
        'python script.py -o".."/probe.txt',
    ],
)
def test_unsafe_command_never_reaches_wal(tmp_path: Path, command: str) -> None:
    result = _observe(tmp_path, command)
    assert result["status"] == "rejected"
    assert "example" not in str(result)
    assert not (tmp_path / ".ops" / "trajectories.wal.jsonl").exists()


@pytest.mark.parametrize(
    "unsafe_argv",
    [
        ["python", "script.py", "--token=example"],
        ["cat", ".env.local.test"],
        ["env", "bash", "-c", "echo hello"],
        ["git", "diff", "--output=../probe.txt"],
    ],
)
def test_compiler_rechecks_persisted_argv(tmp_path: Path, unsafe_argv: list[str]) -> None:
    # Seed real history, then simulate a modified WAL step with its old signature.
    for command in ["git status", "git diff", "git status"]:
        assert _observe(tmp_path, command)["status"] == "recorded"
    wal = tmp_path / ".ops" / "trajectories.wal.jsonl"
    rows = [json.loads(line) for line in wal.read_text(encoding="utf-8").splitlines()]
    rows[-1]["argv"] = unsafe_argv
    rows[-1]["executable"] = unsafe_argv[0]
    wal.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    result = _observe(tmp_path, "git diff")
    assert result["status"] == "rejected"
    assert not (tmp_path / ".ops" / "smartscripts").exists()


def test_output_resolution_uses_repo_root_and_follows_links(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    assert _observe(root, 'git diff --output="reports/my patch"')["status"] == "recorded"
    assert _observe(root, f'git diff --output="{tmp_path / "outside"}"')["status"] == "rejected"
    outside = tmp_path / "outside"
    outside.mkdir()
    if os.name == "nt":
        # A directory junction needs no elevated symlink privilege.
        import _winapi

        _winapi.CreateJunction(str(outside), str(root / "reports"))
    else:
        (root / "reports").symlink_to(outside, target_is_directory=True)
    assert _observe(root, 'git diff --output="reports/my patch"')["status"] == "rejected"
