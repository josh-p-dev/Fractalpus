"""Speculative pre-merge cumulative integration gate using ``git merge-tree --write-tree``.

Synthesizes an in-object-db cumulative merge tree across candidate PR refs without
mutating the host working tree or creating host refs/worktrees, materializes it into
an ephemeral temporary directory via ``git archive`` for verification, and performs
O(log N) prefix bisection & quarantine when a batch fails.
"""
from __future__ import annotations

import io
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.merge_train_cells.zero_stall_coordinator import (
    CandidatePR,
    ZeroStallReceipt,
    build_zero_stall_receipt,
    plan_zero_stall_trains,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "CumulativeVerifyResult",
    "MergeTreeResult",
    "SpeculativeCumulativeGateResult",
    "clear_merge_tree_cache",
    "run_speculative_cumulative_gate",
    "run_zero_stall_multi_train_gate",
    "synthesize_cumulative_merge_tree",
    "verify_cumulative_tree",
]

_MERGE_TREE_CACHE: dict[tuple[str, str, tuple[str, ...]], MergeTreeResult] = {}


def clear_merge_tree_cache() -> None:
    """Clear the module-level speculative merge-tree memoization cache."""
    _MERGE_TREE_CACHE.clear()

_TAIL_MAX_CHARS = 16_000
_CONFLICT_LINE_RE = re.compile(r"^CONFLICT\s*\([^)]*\):.*?\bin\s+(.+?)\s*$")
_GIT_IDENTITY_ARGS: tuple[str, ...] = (
    "-c", "user.name=merge-train",
    "-c", "user.email=merge-train@local",
)


@dataclass
class MergeTreeResult:
    ok: bool
    tree_oid: str = ""
    commit_oid: str = ""
    merged_refs: list[str] = field(default_factory=list)
    conflict_files: list[str] = field(default_factory=list)
    failing_ref: str = ""
    stderr: str = ""
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CumulativeVerifyResult:
    ok: bool
    failure_stage: str | None = None
    tree_oid: str = ""
    commit_oid: str = ""
    merged_refs: list[str] = field(default_factory=list)
    conflict_files: list[str] = field(default_factory=list)
    failing_ref: str = ""
    touched_files: list[str] = field(default_factory=list)
    returncode: int | None = None
    stdout_tail: str = ""
    stderr_tail: str = ""
    duration_ms: int = 0
    diagnostic: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SpeculativeCumulativeGateResult:
    ok: bool
    base_ref: str
    requested_prs: list[str]
    clean_prs: list[str]
    quarantined_prs: list[str]
    quarantine_diagnostics: dict[str, dict[str, Any]]
    verified_tree_oid: str = ""
    verified_commit_oid: str = ""
    failure_stage: str | None = None
    diagnostic: str = ""
    conflict_files: list[str] = field(default_factory=list)
    bisect_steps: int = 0
    bisect_trace: list[dict[str, Any]] = field(default_factory=list)
    touched_files: list[str] = field(default_factory=list)
    duration_ms: int = 0
    leaked_worktrees: int = 0
    leaked_refs: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm_rel(path: str) -> str:
    norm = path.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _tail(text: str | None, max_chars: int = _TAIL_MAX_CHARS) -> str:
    if not text:
        return ""
    if len(text) <= max_chars:
        return text
    return text[-max_chars:]


def _git_identity_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "merge-train")
    env.setdefault("GIT_AUTHOR_EMAIL", "merge-train@local")
    env.setdefault("GIT_COMMITTER_NAME", "merge-train")
    env.setdefault("GIT_COMMITTER_EMAIL", "merge-train@local")
    return env


def _run_git_text(
    args: Sequence[str],
    *,
    cwd: Path,
    timeout: int = 60,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


def _run_git_bytes(
    args: Sequence[str],
    *,
    cwd: Path,
    timeout: int = 60,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=False,
        timeout=timeout,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


def _split_cmd_argv(cmd: str | Sequence[str]) -> list[str]:
    """Split a command string or sequence into an argv list for ``shell=False`` execution."""
    if not isinstance(cmd, str):
        argv = [str(part) for part in cmd]
    elif os.name == "nt":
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


def _parse_merge_tree_conflicts(stdout: str, stderr: str) -> list[str]:
    """Extract normalized, deduplicated, sorted conflict file paths from ``git merge-tree``."""
    found: set[str] = set()
    lines = stdout.splitlines()
    if len(lines) > 1:
        for line in lines[1:]:
            if not line.strip():
                break
            found.add(_norm_rel(line))
    for blob in (stdout, stderr):
        for line in blob.splitlines():
            match = _CONFLICT_LINE_RE.match(line.strip())
            if match:
                found.add(_norm_rel(match.group(1)))
    return sorted(p for p in found if p)


def _count_worktrees(repo_root: Path, timeout: int = 30) -> int | None:
    proc = _run_git_text(["worktree", "list", "--porcelain"], cwd=repo_root, timeout=timeout)
    if proc.returncode != 0:
        return None
    return sum(1 for line in proc.stdout.splitlines() if line.startswith("worktree "))


def _count_refs(repo_root: Path, timeout: int = 30) -> int | None:
    proc = _run_git_text(["show-ref"], cwd=repo_root, timeout=timeout)
    if proc.returncode != 0:
        return None
    return sum(1 for line in proc.stdout.splitlines() if line.strip())


def _safe_extract_tar(tar_bytes: bytes, dest_dir: Path) -> None:
    """Safely extract a git-archive tar stream into ``dest_dir``, preventing path traversal."""
    root = dest_dir.resolve()
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
        for member in tf.getmembers():
            raw_name = member.name
            if not raw_name or raw_name.startswith(("/", "\\")):
                raise ValueError(f"Unsafe tar member path: {raw_name!r}")
            parts = Path(raw_name).parts
            if any(part == ".." for part in parts):
                raise ValueError(f"Path traversal detected in tar member: {raw_name!r}")
            if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                raise ValueError(f"Unsafe special tar member type: {raw_name!r}")
            target = (root / raw_name).resolve()
            try:
                target.relative_to(root)
            except ValueError as exc:
                raise ValueError(f"Tar member escapes destination root: {raw_name!r}") from exc
            if member.issym() or member.islnk():
                link_target = member.linkname or ""
                if os.path.isabs(link_target) or link_target.startswith(("/", "\\")):
                    raise ValueError(f"Unsafe absolute link target: {link_target!r}")
                link_base = root if member.islnk() else target.parent
                resolved_link = (link_base / link_target).resolve()
                try:
                    resolved_link.relative_to(root)
                except ValueError as exc:
                    raise ValueError(
                        f"Link target escapes destination root: {raw_name!r} -> {link_target!r}"
                    ) from exc
            elif not (member.isfile() or member.isdir()):
                raise ValueError(f"Unsupported tar member type: {raw_name!r}")
            tf.extract(member, path=root)


def _auto_detect_verify_cmd(tmp_path: Path, touched_files: Sequence[str]) -> list[str] | None:
    """Auto-detect a targeted verification command inside the materialized tree."""
    tests_dir = tmp_path / "tests"
    has_pytest_files = False
    if tests_dir.is_dir():
        has_pytest_files = any(tests_dir.rglob("test_*.py")) or any(tests_dir.rglob("*_test.py"))
    if not has_pytest_files:
        has_pytest_files = any(tmp_path.glob("test_*.py")) or any(tmp_path.glob("*_test.py"))
    if has_pytest_files:
        return [sys.executable, "-m", "pytest", "-q"]
    py_files = [
        rel
        for rel in touched_files
        if rel.endswith(".py") and (tmp_path / rel).is_file()
    ]
    if py_files:
        return [sys.executable, "-m", "py_compile", *py_files]
    return None


def _is_valid_positive_timeout(timeout: Any) -> bool:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return False
    if math.isnan(timeout) or math.isinf(timeout):
        return False
    return timeout > 0


def _validate_ref_str(ref: Any) -> bool:
    return isinstance(ref, str) and bool(ref.strip())


def _validate_pr_refs(pr_refs: Any, *, allow_empty: bool = False) -> tuple[bool, str]:
    if isinstance(pr_refs, (str, bytes)) or not isinstance(pr_refs, Sequence):
        return False, "pr_refs must be a sequence of non-empty strings"
    if not allow_empty and len(pr_refs) == 0:
        return False, "pr_refs must not be empty"
    for idx, ref in enumerate(pr_refs):
        if not _validate_ref_str(ref):
            return False, f"pr_refs[{idx}] must be a non-empty string"
    return True, ""


def _elapsed_ms(start_ns: int) -> int:
    return max(0, int((time.monotonic_ns() - start_ns) / 1_000_000))


def synthesize_cumulative_merge_tree(
    repo_root: Path,
    base_ref: str,
    pr_refs: Sequence[str],
    *,
    timeout: int = 60,
    cache: dict[tuple[str, str, tuple[str, ...]], MergeTreeResult] | None = None,
) -> MergeTreeResult:
    """Synthesize an in-object-db cumulative merge tree with zero working-tree mutation."""
    start_ns = time.monotonic_ns()
    if not _is_valid_positive_timeout(timeout):
        return MergeTreeResult(
            ok=False,
            stderr=f"invalid timeout: {timeout!r} (must be a finite positive number)",
            duration_ms=_elapsed_ms(start_ns),
        )
    if not _validate_ref_str(base_ref):
        return MergeTreeResult(
            ok=False,
            stderr=f"invalid base_ref: {base_ref!r} (must be a non-empty string)",
            duration_ms=_elapsed_ms(start_ns),
        )
    pr_refs_ok, pr_refs_err = _validate_pr_refs(pr_refs, allow_empty=True)
    if not pr_refs_ok:
        return MergeTreeResult(
            ok=False,
            stderr=pr_refs_err,
            duration_ms=_elapsed_ms(start_ns),
        )
    repo = Path(repo_root).resolve()
    mt_cache = _MERGE_TREE_CACHE if cache is None else cache

    base_proc = _run_git_text(
        ["rev-parse", "--verify", f"{base_ref}^{{commit}}"],
        cwd=repo,
        timeout=timeout,
    )
    if base_proc.returncode != 0:
        return MergeTreeResult(
            ok=False,
            failing_ref=base_ref,
            stderr=(base_proc.stderr or base_proc.stdout or "").strip(),
            duration_ms=_elapsed_ms(start_ns),
        )
    base_sha = base_proc.stdout.strip()
    current_commit = base_sha

    if not pr_refs:
        empty_key = (str(repo), base_sha, ())
        cached_empty = mt_cache.get(empty_key)
        if cached_empty is not None and cached_empty.ok:
            return MergeTreeResult(
                ok=True,
                tree_oid=cached_empty.tree_oid,
                commit_oid=cached_empty.commit_oid,
                merged_refs=[],
                duration_ms=_elapsed_ms(start_ns),
            )
        tree_proc = _run_git_text(
            ["rev-parse", "--verify", f"{base_sha}^{{tree}}"],
            cwd=repo,
            timeout=timeout,
        )
        if tree_proc.returncode != 0:
            return MergeTreeResult(
                ok=False,
                failing_ref=base_ref,
                stderr=(tree_proc.stderr or tree_proc.stdout or "").strip(),
                duration_ms=_elapsed_ms(start_ns),
            )
        res = MergeTreeResult(
            ok=True,
            tree_oid=tree_proc.stdout.strip(),
            commit_oid=current_commit,
            merged_refs=[],
            duration_ms=_elapsed_ms(start_ns),
        )
        mt_cache[empty_key] = res
        return MergeTreeResult(
            ok=True,
            tree_oid=res.tree_oid,
            commit_oid=res.commit_oid,
            merged_refs=[],
            duration_ms=res.duration_ms,
        )

    # Resolve all PR refs to immutable commit SHAs upfront so ref updates invalidate cache keys.
    pr_shas: list[str] = []
    for pr_ref in pr_refs:
        ref_proc = _run_git_text(
            ["rev-parse", "--verify", f"{pr_ref}^{{commit}}"],
            cwd=repo,
            timeout=timeout,
        )
        if ref_proc.returncode != 0:
            return MergeTreeResult(
                ok=False,
                merged_refs=[],
                failing_ref=pr_ref,
                stderr=(ref_proc.stderr or ref_proc.stdout or "").strip(),
                duration_ms=_elapsed_ms(start_ns),
            )
        pr_shas.append(ref_proc.stdout.strip())

    cache_key = (str(repo), base_sha, tuple(pr_shas))
    cached = mt_cache.get(cache_key)
    if cached is not None and cached.ok:
        return MergeTreeResult(
            ok=True,
            tree_oid=cached.tree_oid,
            commit_oid=cached.commit_oid,
            merged_refs=list(pr_refs),
            duration_ms=_elapsed_ms(start_ns),
        )

    env = _git_identity_env()
    current_tree = ""
    merged_so_far: list[str] = []

    for pr_ref, pr_sha in zip(pr_refs, pr_shas):
        mt_proc = _run_git_text(
            ["merge-tree", "--write-tree", "--name-only", current_commit, pr_sha],
            cwd=repo,
            timeout=timeout,
        )
        if mt_proc.returncode != 0:
            conflicts = _parse_merge_tree_conflicts(mt_proc.stdout, mt_proc.stderr)
            return MergeTreeResult(
                ok=False,
                merged_refs=list(merged_so_far),
                conflict_files=conflicts,
                failing_ref=pr_ref,
                stderr=(mt_proc.stderr or mt_proc.stdout or "").strip(),
                duration_ms=_elapsed_ms(start_ns),
            )

        out_lines = [line.strip() for line in mt_proc.stdout.splitlines() if line.strip()]
        if not out_lines:
            return MergeTreeResult(
                ok=False,
                merged_refs=list(merged_so_far),
                failing_ref=pr_ref,
                stderr="git merge-tree returned rc=0 with empty stdout",
                duration_ms=_elapsed_ms(start_ns),
            )
        tree_oid = out_lines[0]

        commit_proc = _run_git_text(
            [
                *_GIT_IDENTITY_ARGS,
                "commit-tree",
                tree_oid,
                "-p",
                current_commit,
                "-p",
                pr_sha,
                "-m",
                f"speculative-merge: {pr_ref}",
            ],
            cwd=repo,
            timeout=timeout,
            env=env,
        )
        if commit_proc.returncode != 0:
            return MergeTreeResult(
                ok=False,
                merged_refs=list(merged_so_far),
                failing_ref=pr_ref,
                stderr=(commit_proc.stderr or commit_proc.stdout or "").strip(),
                duration_ms=_elapsed_ms(start_ns),
            )

        current_commit = commit_proc.stdout.strip()
        current_tree = tree_oid
        merged_so_far.append(pr_ref)

    result = MergeTreeResult(
        ok=True,
        tree_oid=current_tree,
        commit_oid=current_commit,
        merged_refs=merged_so_far,
        duration_ms=_elapsed_ms(start_ns),
    )
    mt_cache[cache_key] = result
    return MergeTreeResult(
        ok=True,
        tree_oid=result.tree_oid,
        commit_oid=result.commit_oid,
        merged_refs=list(result.merged_refs),
        duration_ms=result.duration_ms,
    )


def verify_cumulative_tree(
    repo_root: Path,
    base_ref: str,
    pr_refs: Sequence[str],
    *,
    verify_cmd: str | Sequence[str] | Callable[[Path], tuple[int, str, str]] | None = None,
    timeout: int = 180,
    extra_env: dict[str, str] | None = None,
) -> CumulativeVerifyResult:
    """Synthesize the cumulative merge tree and verify it inside an ephemeral temp directory."""
    start_ns = time.monotonic_ns()
    if not _is_valid_positive_timeout(timeout):
        diag = f"invalid timeout: {timeout!r} (must be a finite positive number)"
        return CumulativeVerifyResult(
            ok=False,
            failure_stage="invalid_input",
            stderr_tail=diag,
            duration_ms=_elapsed_ms(start_ns),
            diagnostic=diag,
        )
    if not _validate_ref_str(base_ref):
        diag = f"invalid base_ref: {base_ref!r} (must be a non-empty string)"
        return CumulativeVerifyResult(
            ok=False,
            failure_stage="invalid_input",
            stderr_tail=diag,
            duration_ms=_elapsed_ms(start_ns),
            diagnostic=diag,
        )
    repo = Path(repo_root).resolve()

    mt = synthesize_cumulative_merge_tree(repo, base_ref, pr_refs, timeout=min(timeout, 60))
    if not mt.ok:
        conflict_desc = ", ".join(mt.conflict_files) if mt.conflict_files else "merge conflict"
        diag = (
            f"speculative merge-tree failed on '{mt.failing_ref}': {conflict_desc}"
            if mt.failing_ref
            else f"speculative merge-tree failed: {conflict_desc}"
        )
        return CumulativeVerifyResult(
            ok=False,
            failure_stage="merge_tree_conflict",
            merged_refs=list(mt.merged_refs),
            conflict_files=list(mt.conflict_files),
            failing_ref=mt.failing_ref,
            stderr_tail=_tail(mt.stderr),
            duration_ms=_elapsed_ms(start_ns),
            diagnostic=diag,
        )

    base_proc = _run_git_text(
        ["rev-parse", "--verify", f"{base_ref}^{{commit}}"],
        cwd=repo,
        timeout=min(timeout, 60),
    )
    touched_files: list[str] = []
    if base_proc.returncode == 0:
        base_sha = base_proc.stdout.strip()
        diff_proc = _run_git_text(
            ["-c", "core.quotepath=false", "diff-tree", "-r", "--name-only", "--no-commit-id", base_sha, mt.tree_oid],
            cwd=repo,
            timeout=min(timeout, 60),
        )
        if diff_proc.returncode == 0:
            touched_files = sorted(
                {_norm_rel(line) for line in diff_proc.stdout.splitlines() if line.strip()}
            )

    try:
        with tempfile.TemporaryDirectory(prefix="fp_spec_tree_") as tmp_dir_str:
            tmp_path = Path(tmp_dir_str)
            archive_proc = _run_git_bytes(
                ["archive", "--format=tar", mt.tree_oid],
                cwd=repo,
                timeout=min(timeout, 60),
            )
            if archive_proc.returncode != 0:
                err_text = archive_proc.stderr.decode("utf-8", errors="replace").strip()
                return CumulativeVerifyResult(
                    ok=False,
                    failure_stage="internal_error",
                    tree_oid=mt.tree_oid,
                    commit_oid=mt.commit_oid,
                    merged_refs=list(mt.merged_refs),
                    touched_files=touched_files,
                    stderr_tail=_tail(err_text),
                    duration_ms=_elapsed_ms(start_ns),
                    diagnostic=f"git archive failed for tree {mt.tree_oid}: {_tail(err_text, 400)}",
                )
            _safe_extract_tar(archive_proc.stdout, tmp_path)

            if callable(verify_cmd):
                rc, stdout_str, stderr_str = verify_cmd(tmp_path)
            else:
                if verify_cmd is None:
                    argv = _auto_detect_verify_cmd(tmp_path, touched_files)
                    if argv is None:
                        return CumulativeVerifyResult(
                            ok=True,
                            tree_oid=mt.tree_oid,
                            commit_oid=mt.commit_oid,
                            merged_refs=list(mt.merged_refs),
                            touched_files=touched_files,
                            returncode=0,
                            duration_ms=_elapsed_ms(start_ns),
                        )
                else:
                    argv = _split_cmd_argv(verify_cmd)
                    if not argv:
                        return CumulativeVerifyResult(
                            ok=False,
                            failure_stage="verify_cmd",
                            tree_oid=mt.tree_oid,
                            commit_oid=mt.commit_oid,
                            merged_refs=list(mt.merged_refs),
                            touched_files=touched_files,
                            returncode=2,
                            stderr_tail="empty verify_cmd",
                            duration_ms=_elapsed_ms(start_ns),
                            diagnostic="verify_cmd resolved to empty argv",
                        )

                env = os.environ.copy()
                if extra_env:
                    env.update(extra_env)
                try:
                    proc = subprocess.run(
                        argv,
                        cwd=str(tmp_path),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=timeout,
                        env=env,
                        check=False,
                        **windows_silent_subprocess_kwargs(),
                    )
                    rc = proc.returncode
                    stdout_str = proc.stdout or ""
                    stderr_str = proc.stderr or ""
                except subprocess.TimeoutExpired as exc:
                    out_raw = exc.stdout if isinstance(exc.stdout, str) else (
                        exc.stdout.decode("utf-8", errors="replace") if exc.stdout else ""
                    )
                    err_raw = exc.stderr if isinstance(exc.stderr, str) else (
                        exc.stderr.decode("utf-8", errors="replace") if exc.stderr else ""
                    )
                    return CumulativeVerifyResult(
                        ok=False,
                        failure_stage="verify_timeout",
                        tree_oid=mt.tree_oid,
                        commit_oid=mt.commit_oid,
                        merged_refs=list(mt.merged_refs),
                        touched_files=touched_files,
                        returncode=124,
                        stdout_tail=_tail(out_raw),
                        stderr_tail=_tail(err_raw),
                        duration_ms=_elapsed_ms(start_ns),
                        diagnostic=f"verification timed out after {timeout}s",
                    )

            if rc == 0:
                return CumulativeVerifyResult(
                    ok=True,
                    tree_oid=mt.tree_oid,
                    commit_oid=mt.commit_oid,
                    merged_refs=list(mt.merged_refs),
                    touched_files=touched_files,
                    returncode=0,
                    stdout_tail=_tail(stdout_str),
                    stderr_tail=_tail(stderr_str),
                    duration_ms=_elapsed_ms(start_ns),
                )

            return CumulativeVerifyResult(
                ok=False,
                failure_stage="verify_cmd",
                tree_oid=mt.tree_oid,
                commit_oid=mt.commit_oid,
                merged_refs=list(mt.merged_refs),
                touched_files=touched_files,
                returncode=rc,
                stdout_tail=_tail(stdout_str),
                stderr_tail=_tail(stderr_str),
                duration_ms=_elapsed_ms(start_ns),
                diagnostic=f"cumulative verification command exited with code {rc}",
            )
    except Exception as exc:  # noqa: BLE001
        return CumulativeVerifyResult(
            ok=False,
            failure_stage="internal_error",
            tree_oid=mt.tree_oid,
            commit_oid=mt.commit_oid,
            merged_refs=list(mt.merged_refs),
            touched_files=touched_files,
            stderr_tail=_tail(f"{type(exc).__name__}: {exc}"),
            duration_ms=_elapsed_ms(start_ns),
            diagnostic=f"internal error during cumulative verification: {type(exc).__name__}: {exc}",
        )


def run_speculative_cumulative_gate(
    repo_root: Path,
    base_ref: str,
    pr_refs: Sequence[str],
    *,
    verify_cmd: str | Sequence[str] | Callable[[Path], tuple[int, str, str]] | None = None,
    timeout: int = 180,
    extra_env: dict[str, str] | None = None,
) -> SpeculativeCumulativeGateResult:
    """Run the speculative pre-merge cumulative integration gate with O(log N) quarantine."""
    start_ns = time.monotonic_ns()
    if not _is_valid_positive_timeout(timeout):
        return SpeculativeCumulativeGateResult(
            ok=False,
            base_ref=base_ref if isinstance(base_ref, str) else "",
            requested_prs=[],
            clean_prs=[],
            quarantined_prs=[],
            quarantine_diagnostics={},
            failure_stage="invalid_input",
            diagnostic=f"invalid timeout: {timeout!r} (must be a finite positive number)",
            duration_ms=_elapsed_ms(start_ns),
        )
    if not _validate_ref_str(base_ref):
        return SpeculativeCumulativeGateResult(
            ok=False,
            base_ref=base_ref if isinstance(base_ref, str) else "",
            requested_prs=[],
            clean_prs=[],
            quarantined_prs=[],
            quarantine_diagnostics={},
            failure_stage="invalid_input",
            diagnostic=f"invalid base_ref: {base_ref!r} (must be a non-empty string)",
            duration_ms=_elapsed_ms(start_ns),
        )
    pr_refs_ok, pr_refs_err = _validate_pr_refs(pr_refs, allow_empty=True)
    if not pr_refs_ok:
        return SpeculativeCumulativeGateResult(
            ok=False,
            base_ref=base_ref,
            requested_prs=[],
            clean_prs=[],
            quarantined_prs=[],
            quarantine_diagnostics={},
            failure_stage="invalid_input",
            diagnostic=pr_refs_err,
            duration_ms=_elapsed_ms(start_ns),
        )
    repo = Path(repo_root).resolve()
    requested = list(dict.fromkeys(pr_refs))

    baseline_wt = _count_worktrees(repo)
    baseline_refs = _count_refs(repo)

    def _finish(result: SpeculativeCumulativeGateResult) -> SpeculativeCumulativeGateResult:
        after_wt = _count_worktrees(repo)
        after_refs = _count_refs(repo)
        result.leaked_worktrees = (
            -1 if (baseline_wt is None or after_wt is None) else max(0, after_wt - baseline_wt)
        )
        result.leaked_refs = (
            -1 if (baseline_refs is None or after_refs is None) else max(0, after_refs - baseline_refs)
        )
        result.duration_ms = _elapsed_ms(start_ns)
        return result

    # Validate base_ref and all pr_refs upfront.
    base_proc = _run_git_text(
        ["rev-parse", "--verify", f"{base_ref}^{{commit}}"],
        cwd=repo,
        timeout=min(timeout, 60),
    )
    if base_proc.returncode != 0:
        return _finish(
            SpeculativeCumulativeGateResult(
                ok=False,
                base_ref=base_ref,
                requested_prs=requested,
                clean_prs=[],
                quarantined_prs=[],
                quarantine_diagnostics={},
                failure_stage="resolve_refs",
                diagnostic=f"base ref '{base_ref}' does not resolve to a commit",
            )
        )

    missing_refs: list[str] = []
    for ref in requested:
        ref_proc = _run_git_text(
            ["rev-parse", "--verify", f"{ref}^{{commit}}"],
            cwd=repo,
            timeout=min(timeout, 60),
        )
        if ref_proc.returncode != 0:
            missing_refs.append(ref)

    if missing_refs:
        return _finish(
            SpeculativeCumulativeGateResult(
                ok=False,
                base_ref=base_ref,
                requested_prs=requested,
                clean_prs=[r for r in requested if r not in missing_refs],
                quarantined_prs=missing_refs,
                quarantine_diagnostics={
                    r: {
                        "failure_stage": "resolve_refs",
                        "conflict_files": [],
                        "returncode": None,
                        "diagnostic": f"ref '{r}' does not resolve to a commit",
                        "stdout_tail": "",
                        "stderr_tail": "",
                        "conflicting_with_prefix": [],
                    }
                    for r in missing_refs
                },
                failure_stage="resolve_refs",
                diagnostic=f"PR ref(s) failed to resolve: {', '.join(missing_refs)}",
            )
        )

    cache: dict[tuple[str, ...], CumulativeVerifyResult] = {}
    bisect_trace: list[dict[str, Any]] = []

    def _eval_cached(subset: Sequence[str], *, record_trace: bool) -> CumulativeVerifyResult:
        key = tuple(subset)
        if key in cache:
            return cache[key]
        res = verify_cumulative_tree(
            repo,
            base_ref,
            subset,
            verify_cmd=verify_cmd,
            timeout=timeout,
            extra_env=extra_env,
        )
        cache[key] = res
        if record_trace:
            bisect_trace.append(
                {
                    "prs": list(subset),
                    "status": "pass" if res.ok else "fail",
                    "failure_stage": res.failure_stage,
                    "conflict_files": list(res.conflict_files),
                    "duration_ms": res.duration_ms,
                }
            )
        return res

    # Fast Happy Path (O(1)): verify the full batch once.
    full_res = _eval_cached(requested, record_trace=False)
    if full_res.ok:
        return _finish(
            SpeculativeCumulativeGateResult(
                ok=True,
                base_ref=base_ref,
                requested_prs=requested,
                clean_prs=list(requested),
                quarantined_prs=[],
                quarantine_diagnostics={},
                verified_tree_oid=full_res.tree_oid,
                verified_commit_oid=full_res.commit_oid,
                failure_stage=None,
                diagnostic="",
                conflict_files=[],
                bisect_steps=0,
                bisect_trace=[],
                touched_files=list(full_res.touched_files),
            )
        )

    # Automatic O(log N) prefix bisection & quarantine.
    clean: list[str] = []
    quarantined: list[str] = []
    quarantine_diagnostics: dict[str, dict[str, Any]] = {}
    remaining: list[str] = list(requested)

    while remaining:
        if clean:
            combined_res = _eval_cached(clean + remaining, record_trace=True)
            if combined_res.ok:
                clean.extend(remaining)
                break

        lo, hi = 0, len(remaining) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            probe_res = _eval_cached(clean + remaining[: mid + 1], record_trace=True)
            if probe_res.ok:
                lo = mid + 1
            else:
                hi = mid

        prefix_clean = remaining[:lo]
        culprit = remaining[lo]
        clean.extend(prefix_clean)
        quarantined.append(culprit)

        fail_key = tuple(clean + [culprit])
        fail_res = cache.get(fail_key)
        if fail_res is None:
            fail_res = _eval_cached(clean + [culprit], record_trace=True)

        quarantine_diagnostics[culprit] = {
            "failure_stage": fail_res.failure_stage,
            "conflict_files": list(fail_res.conflict_files),
            "returncode": fail_res.returncode,
            "diagnostic": fail_res.diagnostic,
            "stdout_tail": fail_res.stdout_tail,
            "stderr_tail": fail_res.stderr_tail,
            "conflicting_with_prefix": list(clean),
        }
        remaining = remaining[lo + 1 :]

    verified_tree_oid = ""
    verified_commit_oid = ""
    touched_files: list[str] = list(full_res.touched_files)
    clean_verify_failed = False
    clean_verify_stage: str | None = None
    clean_verify_diag = ""
    if clean:
        clean_res = _eval_cached(clean, record_trace=False)
        if clean_res.ok:
            verified_tree_oid = clean_res.tree_oid
            verified_commit_oid = clean_res.commit_oid
            touched_files = list(clean_res.touched_files)
        else:
            clean_verify_failed = True
            clean_verify_stage = clean_res.failure_stage
            clean_verify_diag = clean_res.diagnostic

    conflict_files = sorted(
        {
            path
            for diag in quarantine_diagnostics.values()
            for path in (diag.get("conflict_files") or ())
        }
        | set(full_res.conflict_files)
    )
    summary_diag = (
        f"{full_res.diagnostic}; quarantined={quarantined}; clean={clean}"
        if quarantined
        else full_res.diagnostic
    )
    if clean_verify_failed and clean_verify_diag:
        summary_diag = f"{summary_diag}; clean_verify_failed={clean_verify_diag}"

    return _finish(
        SpeculativeCumulativeGateResult(
            ok=len(quarantined) == 0 and not clean_verify_failed,
            base_ref=base_ref,
            requested_prs=requested,
            clean_prs=clean,
            quarantined_prs=quarantined,
            quarantine_diagnostics=quarantine_diagnostics,
            verified_tree_oid=verified_tree_oid,
            verified_commit_oid=verified_commit_oid,
            failure_stage=clean_verify_stage if clean_verify_failed else full_res.failure_stage,
            diagnostic=summary_diag,
            conflict_files=conflict_files,
            bisect_steps=len(bisect_trace),
            bisect_trace=bisect_trace,
            touched_files=touched_files,
        )
    )


def run_zero_stall_multi_train_gate(
    repo_root: Path,
    base_ref: str,
    candidates: Sequence[CandidatePR],
    *,
    train_names: Sequence[str] | None = None,
    verify_cmd: str | Sequence[str] | Callable[[Path], tuple[int, str, str]] | None = None,
    timeout: int = 180,
    extra_env: dict[str, str] | None = None,
) -> ZeroStallReceipt:
    """Plan disjoint parallel trains and execute each train via ``run_speculative_cumulative_gate``."""
    start_ns = time.monotonic_ns()
    plan = plan_zero_stall_trains(candidates, train_names=train_names)
    train_results: dict[str, SpeculativeCumulativeGateResult] = {}

    for train in plan.trains:
        train_results[train.train_name] = run_speculative_cumulative_gate(
            repo_root,
            base_ref,
            train.pr_refs,
            verify_cmd=verify_cmd,
            timeout=timeout,
            extra_env=extra_env,
        )

    return build_zero_stall_receipt(
        plan,
        train_results=train_results,
        duration_ms=_elapsed_ms(start_ns),
    )
