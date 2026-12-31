"""Git execution, process-group runner, and worktree cleanup helpers for merge_train."""
from __future__ import annotations

import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Sequence

from ._common import _GIT_IDENTITY_ARGS, _facade_attr, _norm_rel, _tail

__all__ = [
    "_GIT_IDENTITY_ARGS",
    "_cmd_from_argv",
    "_run_git",
    "_kill_process_group",
    "_split_cmd_argv",
    "_run_cmd_with_pg_kill",
    "_run_shell_cmd",
    "_get_changed_files_status",
    "_read_git_blob",
    "_default_worktree_root",
    "_extract_conflict_files",
    "_cleanup_worktree_and_ref",
]


def _cmd_from_argv(argv: Sequence[str]) -> str:
    """Format an argv sequence safely for shell execution on Windows and POSIX."""
    if os.name == "nt":
        return subprocess.list2cmdline(list(argv))
    return shlex.join(list(argv))


def _run_git(
    args: Sequence[str],
    *,
    cwd: Path,
    check: bool = False,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        creationflags=creationflags,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"git {' '.join(args)} failed (rc={proc.returncode}): {detail}")
    return proc


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    """Terminate a process and all descendants in its process group."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=15,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass


def _split_cmd_argv(cmd: str | Sequence[str]) -> list[str]:
    """Split a command string or sequence into an argv list for `shell=False` execution."""
    if not isinstance(cmd, str):
        argv = [str(part) for part in cmd]
    elif os.name == "nt":
        # Parse Windows CommandLineToArgvW / subprocess.list2cmdline quoting rules.
        argv = []
        i = 0
        n = len(cmd)
        while i < n:
            while i < n and cmd[i] in (" ", "\t"):
                i += 1
            if i >= n:
                break
            arg_chars: list[str] = []
            in_quotes = False
            while i < n:
                bs_count = 0
                while i < n and cmd[i] == "\\":
                    bs_count += 1
                    i += 1
                if i < n and cmd[i] == '"':
                    arg_chars.append("\\" * (bs_count // 2))
                    if bs_count % 2 == 0:
                        if in_quotes and i + 1 < n and cmd[i + 1] == '"':
                            arg_chars.append('"')
                            i += 1
                        else:
                            in_quotes = not in_quotes
                    else:
                        arg_chars.append('"')
                    i += 1
                else:
                    arg_chars.append("\\" * bs_count)
                    if i >= n or (not in_quotes and cmd[i] in (" ", "\t")):
                        break
                    arg_chars.append(cmd[i])
                    i += 1
            argv.append("".join(arg_chars))
    else:
        argv = shlex.split(cmd, posix=True)

    if argv and os.name == "nt":
        resolved = shutil.which(argv[0])
        if resolved:
            argv[0] = resolved
    return argv


def _run_cmd_with_pg_kill(
    cmd: str | Sequence[str],
    *,
    cwd: Path,
    timeout: int = 300,
    extra_env: dict[str, str] | None = None,
    shell: bool = False,
    tail_output: bool = True,
    stream_output: bool = False,
) -> tuple[int, str, str]:
    """Run a command in its own process group with shell=False and kill the entire tree on timeout."""
    del shell  # Always enforce shell=False.
    argv = _facade_attr("_split_cmd_argv", _split_cmd_argv)(cmd)
    if not argv:
        return 2, "", "[merge_train] empty command"
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    if stream_output:
        env["PYTHONUNBUFFERED"] = "1"
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "shell": False,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
    }
    creationflags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        if os.name == "nt"
        else 0
    )
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(argv, creationflags=creationflags, **popen_kwargs)
    if stream_output:
        out_chunks: list[str] = []
        err_chunks: list[str] = []
        write_lock = threading.Lock()

        def _pump(pipe: Any, chunks: list[str]) -> None:
            if pipe is None:
                return
            try:
                for line in pipe:
                    chunks.append(line)
                    with write_lock:
                        sys.stderr.write(line)
                        sys.stderr.flush()
            except Exception:
                pass
            finally:
                try:
                    pipe.close()
                except Exception:
                    pass

        t_out = threading.Thread(target=_pump, args=(proc.stdout, out_chunks), daemon=True)
        t_err = threading.Thread(target=_pump, args=(proc.stderr, err_chunks), daemon=True)
        t_out.start()
        t_err.start()
        try:
            rc = proc.wait(timeout=timeout)
            t_out.join(timeout=5)
            t_err.join(timeout=5)
            out_s = "".join(out_chunks)
            err_s = "".join(err_chunks)
            if tail_output:
                tail_fn = _facade_attr("_tail", _tail)
                return rc, tail_fn(out_s), tail_fn(err_s)
            return rc, out_s, err_s
        except subprocess.TimeoutExpired:
            _facade_attr("_kill_process_group", _kill_process_group)(proc)
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
            t_out.join(timeout=2)
            t_err.join(timeout=2)
            out_s = "".join(out_chunks)
            err_s = "".join(err_chunks)
            suffix = f"\n[merge_train] command timed out after {timeout}s"
            if tail_output:
                tail_fn = _facade_attr("_tail", _tail)
                return 124, tail_fn(out_s), tail_fn(err_s + suffix)
            return 124, out_s, err_s + suffix

    try:
        out, err = proc.communicate(timeout=timeout)
        if tail_output:
            tail_fn = _facade_attr("_tail", _tail)
            return proc.returncode, tail_fn(out), tail_fn(err)
        return proc.returncode, out or "", err or ""
    except subprocess.TimeoutExpired:
        _facade_attr("_kill_process_group", _kill_process_group)(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            out, err = "", ""
        out_s = out.decode("utf-8", errors="replace") if isinstance(out, bytes) else (out or "")
        err_s = err.decode("utf-8", errors="replace") if isinstance(err, bytes) else (err or "")
        suffix = f"\n[merge_train] command timed out after {timeout}s"
        if tail_output:
            tail_fn = _facade_attr("_tail", _tail)
            return 124, tail_fn(out_s), tail_fn(err_s + suffix)
        return 124, out_s, err_s + suffix


def _run_shell_cmd(
    cmd: str,
    *,
    cwd: Path,
    timeout: int = 300,
    extra_env: dict[str, str] | None = None,
    stream_output: bool = False,
) -> tuple[int, str, str]:
    return _facade_attr("_run_cmd_with_pg_kill", _run_cmd_with_pg_kill)(
        cmd,
        cwd=cwd,
        timeout=timeout,
        extra_env=extra_env,
        shell=False,
        tail_output=True,
        stream_output=stream_output,
    )


def _get_changed_files_status(wt_path: Path, base_sha: str) -> list[tuple[str, str]]:
    """Return list of (status, norm_rel_path) changed between base_sha and HEAD."""
    proc = _facade_attr("_run_git", _run_git)(
        ["-c", "core.quotepath=false", "diff", "--name-status", "--no-renames", base_sha, "HEAD"],
        cwd=wt_path,
        check=True,
    )
    norm_rel_fn = _facade_attr("_norm_rel", _norm_rel)
    out: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 1)
        if len(parts) == 2:
            status, rel = parts[0].strip(), norm_rel_fn(parts[1].strip())
            out.append((status, rel))
    return out


def _read_git_blob(wt_path: Path, rev: str, rel_path: str) -> str | None:
    proc = _facade_attr("_run_git", _run_git)(["show", f"{rev}:{rel_path}"], cwd=wt_path, check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout


def _default_worktree_root(repo_root: Path) -> Path:
    parent = repo_root.parent
    # Keep worktrees on the same drive/filesystem as repo_root whenever possible.
    if parent != repo_root and parent.exists():
        return parent / f"{repo_root.name}-merge-train-wt"
    return Path(tempfile.gettempdir()) / "fractalpus-merge-train-wt"


def _extract_conflict_files(wt_path: Path) -> list[str]:
    proc = _facade_attr("_run_git", _run_git)(["diff", "--name-only", "--diff-filter=U"], cwd=wt_path, check=False)
    if proc.returncode != 0:
        return []
    norm_rel_fn = _facade_attr("_norm_rel", _norm_rel)
    return sorted({norm_rel_fn(line.strip()) for line in proc.stdout.splitlines() if line.strip()})


def _cleanup_worktree_and_ref(repo_root: Path, wt_path: Path | None, ref_name: str | None) -> None:
    """Remove an ephemeral git worktree via `git worktree remove` and delete its ref."""
    run_git_fn = _facade_attr("_run_git", _run_git)
    if wt_path is not None:
        if wt_path.exists():
            proc = run_git_fn(["worktree", "remove", "--force", str(wt_path)], cwd=repo_root, check=False)
            if proc.returncode != 0:
                run_git_fn(["worktree", "prune"], cwd=repo_root, check=False)
                run_git_fn(["worktree", "remove", "--force", str(wt_path)], cwd=repo_root, check=False)
        else:
            run_git_fn(["worktree", "prune"], cwd=repo_root, check=False)
    if ref_name:
        full_ref = ref_name if ref_name.startswith("refs/") else f"refs/heads/{ref_name}"
        run_git_fn(["update-ref", "-d", full_ref], cwd=repo_root, check=False)
