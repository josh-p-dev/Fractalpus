"""Ephemeral detached git shadow worktree for fail-closed Tier-2 RSI mutations."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import posixpath
import re
import subprocess
import tempfile
import time
from typing import Any

from fractalpus.map_elites.runtime import DecisionReceipt
from fractalpus.rsi.autopr import is_tier2_allowlisted
from fractalpus.rsi.immutable_rails import (
    ImmutableRailViolation,
    assert_mutation_allowed,
    check_diff_immutable,
)

__all__ = (
    "ShadowWorktreeError",
    "ShadowMutationResult",
    "ShadowWorktree",
    "sanitize_shadow_id",
    "is_tier2_shadow_target",
)

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class ShadowWorktreeError(RuntimeError):
    """Raised when shadow worktree setup, teardown, or allowlist checks fail."""


@dataclass(frozen=True)
class ShadowMutationResult:
    """Immutable receipt for a Tier-2 mutation applied inside a shadow worktree."""

    target_path: str
    applied_path: str
    patch_sha256: str
    tier2_allowlisted: bool
    immutable_rails_ok: bool
    diff_text: str
    violation_code: str | None = None
    exit_code: int = 0


def sanitize_shadow_id(raw: str) -> str:
    """Normalize an arbitrary string into a safe shadow identifier (<= 64 chars)."""
    cleaned = _SAFE_ID_RE.sub("_", str(raw or "").strip()).strip("._-")
    return cleaned[:64] if cleaned else "shadow"


def _normalize_rel_target(target_path: str) -> str:
    raw = str(target_path or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/") or _WIN_DRIVE_RE.match(raw):
        raise ShadowWorktreeError(f"Absolute or empty target_path forbidden: {target_path!r}")
    parts = [p for p in raw.split("/") if p]
    if any(p == ".." for p in parts):
        raise ShadowWorktreeError(f"Path traversal forbidden in target_path: {target_path!r}")
    norm = posixpath.normpath("/".join(parts))
    if norm in ("", ".") or norm.startswith("../") or norm == "..":
        raise ShadowWorktreeError(f"Invalid normalized target_path: {target_path!r}")
    return norm


def is_tier2_shadow_target(target_path: str) -> bool:
    """Return True iff ``target_path`` is a safe relative Tier-2 allowlisted path."""
    try:
        norm = _normalize_rel_target(target_path)
    except ShadowWorktreeError:
        return False
    return bool(is_tier2_allowlisted(norm))


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _atomic_write_utf8(dest: Path, content: str, max_attempts: int = 5) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(dest.parent),
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        for attempt in range(max_attempts):
            try:
                os.replace(tmp_path, str(dest))
                tmp_path = None
                return
            except (PermissionError, OSError):
                if attempt + 1 >= max_attempts:
                    raise
                time.sleep(0.01 * (2**attempt))
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _revert_file(dest: Path, prior_bytes: bytes | None) -> None:
    if prior_bytes is None:
        try:
            dest.unlink()
        except OSError:
            pass
    else:
        dest.write_bytes(prior_bytes)


class ShadowWorktree:
    """Context manager creating a detached linked git worktree for shadow RSI."""

    def __init__(
        self,
        repo_root: Path | str,
        *,
        base_ref: str = "HEAD",
        worktree_parent: Path | str | None = None,
        ops_dir: Path | str | None = None,
        prefix: str = "fp_shadow_",
        execution_id: str = "",
        emit_ledger: bool = True,
    ) -> None:
        self._repo_root = Path(repo_root).resolve()
        self._execution_id = execution_id
        self._emit_ledger = emit_ledger
        self._base_ref = str(base_ref or "HEAD")
        self._worktree_parent = (
            Path(worktree_parent).resolve() if worktree_parent is not None else None
        )
        self._ops_dir = (
            Path(ops_dir).resolve() if ops_dir is not None else (self._repo_root / ".ops")
        )
        self._prefix = str(prefix or "fp_shadow_")
        self._container_dir: Path | None = None
        self._worktree_path: Path | None = None

    @property
    def repo_root(self) -> Path:
        return self._repo_root

    @property
    def ops_dir(self) -> Path:
        return self._ops_dir

    @property
    def worktree_path(self) -> Path:
        if self._worktree_path is None:
            raise ShadowWorktreeError("ShadowWorktree is not active; use 'with ShadowWorktree(...)'")
        return self._worktree_path

    def __enter__(self) -> ShadowWorktree:
        parent = self._worktree_parent
        if parent is not None:
            parent.mkdir(parents=True, exist_ok=True)
        container = Path(
            tempfile.mkdtemp(prefix=self._prefix, dir=str(parent) if parent else None)
        )
        wt_path = container / "wt"
        proc = _run_git(["worktree", "add", "--detach", str(wt_path), self._base_ref], self._repo_root)
        if proc.returncode != 0:
            try:
                container.rmdir()
            except OSError:
                pass
            raise ShadowWorktreeError(
                f"git worktree add failed (rc={proc.returncode}): {proc.stderr.strip()}"
            )
        self._container_dir = container
        self._worktree_path = wt_path
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        wt_path = self._worktree_path
        container = self._container_dir
        self._worktree_path = None
        self._container_dir = None
        try:
            if wt_path is not None:
                rem = _run_git(["worktree", "remove", "--force", str(wt_path)], self._repo_root)
                if rem.returncode != 0:
                    _run_git(["worktree", "prune"], self._repo_root)
        finally:
            if container is not None and container.exists():
                try:
                    container.rmdir()
                except OSError:
                    pass

    def apply_tier2_mutation(self, target_path: str, new_content: str) -> ShadowMutationResult:
        """Apply a fail-closed Tier-2 mutation inside the active shadow worktree."""
        decision = DecisionReceipt(
            self.repo_root, "evolution", surface="shadow_worktree",
            event="evolution.shadow_mutation_checked",
            consumer="fractalpus.rsi.immutable_rails.check_diff_immutable",
            execution_id=self._execution_id, emit_ledger=self._emit_ledger,
        )
        wt = self.worktree_path
        norm = _normalize_rel_target(target_path)
        assert_mutation_allowed([norm], repo_root=wt, ops_dir=self._ops_dir)
        if not is_tier2_allowlisted(norm):
            raise ShadowWorktreeError(f"Target path is not Tier-2 allowlisted: {norm!r}")

        dest = wt / norm
        prior_bytes = dest.read_bytes() if dest.is_file() else None
        _atomic_write_utf8(dest, new_content)

        try:
            diff_proc = _run_git(["diff", "--", norm], wt)
            if diff_proc.returncode != 0:
                raise ShadowWorktreeError(f"Cannot verify shadow diff for {norm!r}")
            diff_text = diff_proc.stdout or ""
            applied = dest.read_bytes()
            if applied != new_content.encode("utf-8"):
                raise ShadowWorktreeError(f"Shadow mutation readback failed for {norm!r}")
            check_diff_immutable(
                norm,
                diff_text,
                after_text=new_content,
                repo_root=wt,
                ops_dir=self._ops_dir,
            )
        except (ImmutableRailViolation, ShadowWorktreeError, OSError):
            _revert_file(dest, prior_bytes)
            raise

        patch_sha = hashlib.sha256(applied).hexdigest()
        decision.verify_change(
            hashlib.sha256(prior_bytes).hexdigest() if prior_bytes is not None else None,
            patch_sha,
        )
        return ShadowMutationResult(
            target_path=norm,
            applied_path=str(dest),
            patch_sha256=patch_sha,
            tier2_allowlisted=True,
            immutable_rails_ok=True,
            diff_text=diff_text,
            violation_code=None,
            exit_code=0,
        )
