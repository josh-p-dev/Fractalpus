"""Isolated git sandbox runner for metabolic verification."""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_NETWORK_DISABLED_ENV: dict[str, str] = {
    "NO_PROXY": "*",
    "HTTP_PROXY": "",
    "HTTPS_PROXY": "",
    "http_proxy": "",
    "https_proxy": "",
    "PIP_NO_INDEX": "1",
    "FRACTALPUS_SANDBOX_NETWORK_DISABLED": "1",
}


@dataclass(frozen=True)
class SandboxReceipt:
    """Immutable receipt describing a sandboxed command execution."""

    passed: bool
    exit_code: int
    command: list[str]
    stdout: str
    stderr: str
    patch_diff: str
    worktree_path: str
    network_disabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Serialize the receipt to a plain dictionary."""
        return {
            "passed": self.passed,
            "exit_code": self.exit_code,
            "command": list(self.command),
            "stdout": self.stdout,
            "stderr": self.stderr,
            "patch_diff": self.patch_diff,
            "worktree_path": self.worktree_path,
            "network_disabled": self.network_disabled,
        }


def build_sandbox_env(
    base_env: Mapping[str, str] | None = None,
    *,
    network_disabled: bool = True,
) -> dict[str, str]:
    """Build an environment mapping for a sandboxed subprocess."""
    env = dict(os.environ if base_env is None else base_env)
    if network_disabled:
        env.update(DEFAULT_NETWORK_DISABLED_ENV)
    return env


def _execute_in_clone(
    repo_path: Path,
    dest: Path,
    command: list[str],
    *,
    patch_diff: str | None,
    timeout: float | None,
    network_disabled: bool,
) -> SandboxReceipt:
    """Clone, optionally apply a patch, run command, and collect git diff."""
    env = build_sandbox_env(network_disabled=network_disabled)
    dest.mkdir(parents=True, exist_ok=True)

    clone_proc = subprocess.run(
        ["git", "clone", "--local", "--no-hardlinks", str(repo_path), str(dest)],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if clone_proc.returncode != 0:
        return SandboxReceipt(
            passed=False,
            exit_code=clone_proc.returncode,
            command=command,
            stdout=clone_proc.stdout,
            stderr=clone_proc.stderr,
            patch_diff="",
            worktree_path=str(dest),
            network_disabled=network_disabled,
        )

    if patch_diff:
        apply_proc = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "-"],
            cwd=dest,
            input=patch_diff,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if apply_proc.returncode != 0:
            return SandboxReceipt(
                passed=False,
                exit_code=apply_proc.returncode,
                command=command,
                stdout=apply_proc.stdout,
                stderr=apply_proc.stderr,
                patch_diff="",
                worktree_path=str(dest),
                network_disabled=network_disabled,
            )

    run_proc = subprocess.run(
        command,
        cwd=dest,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )

    diff_proc = subprocess.run(
        ["git", "diff"],
        cwd=dest,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )

    return SandboxReceipt(
        passed=run_proc.returncode == 0,
        exit_code=run_proc.returncode,
        command=command,
        stdout=run_proc.stdout,
        stderr=run_proc.stderr,
        patch_diff=diff_proc.stdout,
        worktree_path=str(dest),
        network_disabled=network_disabled,
    )


def run_in_sandbox(
    repo_path: str | Path,
    command: Sequence[str],
    *,
    patch_diff: str | None = None,
    sandbox_dir: str | Path | None = None,
    timeout: float | None = 120.0,
    network_disabled: bool = True,
) -> SandboxReceipt:
    """Run a command inside a fresh local clone of ``repo_path``."""
    repo = Path(repo_path)
    cmd = list(command)

    if sandbox_dir is None:
        with tempfile.TemporaryDirectory(prefix="fp-sandbox-") as tmp_dir:
            return _execute_in_clone(
                repo,
                Path(tmp_dir) / "repo",
                cmd,
                patch_diff=patch_diff,
                timeout=timeout,
                network_disabled=network_disabled,
            )

    return _execute_in_clone(
        repo,
        Path(sandbox_dir),
        cmd,
        patch_diff=patch_diff,
        timeout=timeout,
        network_disabled=network_disabled,
    )
