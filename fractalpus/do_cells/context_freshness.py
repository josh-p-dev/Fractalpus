"""Context freshness guard cell (`GEN3-FM-08`).

Computes and verifies deterministic Merkle roots over file byte SHA-256 digests
and the repository ``HEAD`` commit SHA using pure filesystem reads.
"""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
from pathlib import Path
import time
from typing import Any

from smartscript_depot.constitution.kernel import compute_cache_key

CELL_META: dict[str, Any] = {
    "name": "context_freshness",
    "phase": "guard",
    "priority": 15,
}

CONTEXT_STALE = "CONTEXT_STALE"
_MISSING_SENTINEL = "__MISSING__"
_MERKLE_SCHEMA_VER = "context_merkle.v1"


class ContextStaleError(RuntimeError):
    """Raised when a verified context bundle no longer matches disk or HEAD."""

    def __init__(
        self,
        message: str = "Context bundle is stale",
        *,
        stale_paths: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = CONTEXT_STALE
        self.stale_paths: list[str] = list(stale_paths or [])


def _resolve_git_dir(repo_root: Path) -> Path | None:
    """Resolve the effective ``.git`` directory for normal repos and worktrees."""
    dot_git = repo_root / ".git"
    try:
        if dot_git.is_dir():
            return dot_git
        if dot_git.is_file():
            content = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            for line in content.splitlines():
                stripped = line.strip()
                if stripped.startswith("gitdir:"):
                    raw = stripped[len("gitdir:") :].strip()
                    if not raw:
                        return None
                    git_dir = Path(raw)
                    if not git_dir.is_absolute():
                        git_dir = (repo_root / git_dir).resolve()
                    return git_dir
    except OSError:
        return None
    return None


def _resolve_common_dir(git_dir: Path) -> Path:
    """Return the common git directory when inside a linked worktree."""
    commondir_file = git_dir / "commondir"
    try:
        if commondir_file.is_file():
            raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
            if raw:
                common = Path(raw)
                if not common.is_absolute():
                    common = (git_dir / common).resolve()
                return common
    except OSError:
        pass
    return git_dir


def _lookup_packed_ref(git_dirs: list[Path], ref_name: str) -> str:
    """Look up ``ref_name`` inside ``packed-refs`` across candidate git dirs."""
    for base in git_dirs:
        packed_path = base / "packed-refs"
        try:
            if not packed_path.is_file():
                continue
            for line in packed_path.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or stripped.startswith("^"):
                    continue
                parts = stripped.split(None, 1)
                if len(parts) == 2 and parts[1] == ref_name:
                    return parts[0].strip()
        except OSError:
            continue
    return ""


def _read_git_head_sha(repo_root: Path) -> str:
    """Read the current commit SHA from ``.git/HEAD`` without spawning git."""
    try:
        git_dir = _resolve_git_dir(Path(repo_root))
        if git_dir is None:
            return ""
        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return ""
        head_text = head_file.read_text(encoding="utf-8", errors="replace").strip()
        if not head_text:
            return ""
        if not head_text.startswith("ref:"):
            return head_text

        ref_path = head_text[len("ref:") :].strip()
        if not ref_path:
            return ""

        common_dir = _resolve_common_dir(git_dir)
        search_dirs = [git_dir] if common_dir == git_dir else [git_dir, common_dir]

        for base in search_dirs:
            ref_file = base / ref_path
            try:
                if ref_file.is_file():
                    return ref_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue

        return _lookup_packed_ref(search_dirs, ref_path)
    except OSError:
        return ""


def _normalize_path(path: Path | str, repo_root: Path | None) -> tuple[str, Path]:
    """Return ``(normalized_key, resolved_path)`` for a context file."""
    p = Path(path)
    if repo_root is not None:
        root_resolved = Path(repo_root).resolve()
        candidate = p if p.is_absolute() else (root_resolved / p)
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        try:
            return resolved.relative_to(root_resolved).as_posix(), resolved
        except ValueError:
            return resolved.as_posix(), resolved
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p
    return resolved.as_posix(), resolved


def _hash_file_bytes(path: Path) -> str:
    """Return hex SHA-256 of ``path`` bytes, or sentinel if missing."""
    try:
        if not path.is_file():
            return _MISSING_SENTINEL
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return _MISSING_SENTINEL


def _compute_merkle_root(files_dict: dict[str, str]) -> str:
    """Compute a deterministic Merkle root over sorted ``(rel_path, sha256)`` pairs."""
    digest = hashlib.sha256()
    for rel_path, file_sha in sorted(files_dict.items()):
        digest.update(rel_path.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(file_sha.encode("utf-8"))
        digest.update(b"\n")
    entries_sha = digest.hexdigest()
    return compute_cache_key(
        artifact_sha=entries_sha,
        context_bundle_sha=entries_sha,
        constitution_dag_sha="",
        prompt_sha="",
        model_id="",
        schema_ver=_MERKLE_SCHEMA_VER,
    )


def build_context_merkle(
    paths: list[Path | str],
    *,
    repo_root: Path | None = None,
    git_head_sha: str | None = None,
) -> dict[str, Any]:
    """Build a deterministic Merkle bundle over ``paths`` and optional git HEAD."""
    root = Path(repo_root) if repo_root is not None else None
    files_dict: dict[str, str] = {}
    for raw_path in paths:
        key, resolved = _normalize_path(raw_path, root)
        files_dict[key] = _hash_file_bytes(resolved)

    ordered_files = {k: files_dict[k] for k in sorted(files_dict)}
    merkle_root = _compute_merkle_root(ordered_files)
    head = (
        git_head_sha
        if git_head_sha is not None
        else (_read_git_head_sha(root) if root is not None else "")
    )
    return {
        "git_head_sha": head,
        "files": ordered_files,
        "merkle_root": merkle_root,
        "computed_utc": datetime.now(UTC).isoformat(),
    }


def verify_context_freshness(
    bundle: dict[str, Any],
    *,
    repo_root: Path | None = None,
    git_head_sha: str | None = None,
    auto_refresh: bool = False,
) -> dict[str, Any]:
    """Verify that a context Merkle bundle matches current disk state and HEAD."""
    started = time.perf_counter()
    root = Path(repo_root) if repo_root is not None else None
    stored_files = bundle.get("files", {})
    files_map: dict[str, str] = stored_files if isinstance(stored_files, dict) else {}

    stale: list[str] = []
    current_files: dict[str, str] = {}
    for raw_key, expected_sha in files_map.items():
        key = str(raw_key)
        _, resolved = _normalize_path(key, root)
        actual_sha = _hash_file_bytes(resolved)
        current_files[key] = actual_sha
        if actual_sha != str(expected_sha):
            stale.append(key)

    bundle_head = str(bundle.get("git_head_sha") or "")
    current_head = (
        git_head_sha
        if git_head_sha is not None
        else (_read_git_head_sha(root) if root is not None else "")
    )
    head_changed = bool(bundle_head and current_head and current_head != bundle_head)
    current_merkle = _compute_merkle_root(current_files)
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    if not stale and not head_changed:
        return {
            "fresh": True,
            "code": None,
            "stale_paths": [],
            "head_changed": False,
            "elapsed_ms": elapsed_ms,
            "merkle_root": bundle.get("merkle_root", current_merkle),
            "refreshed_bundle": None,
        }

    refreshed = (
        build_context_merkle(
            list(files_map.keys()),
            repo_root=root,
            git_head_sha=current_head,
        )
        if auto_refresh
        else None
    )
    return {
        "fresh": False,
        "code": CONTEXT_STALE,
        "stale_paths": sorted(stale),
        "head_changed": head_changed,
        "elapsed_ms": elapsed_ms,
        "merkle_root": current_merkle,
        "refreshed_bundle": refreshed,
    }


def handle(ctx: dict[str, Any]) -> dict[str, Any]:
    """Guard-phase cell handler validating ``ctx['context_bundle']`` if present."""
    bundle = ctx.get("context_bundle")
    if not isinstance(bundle, dict):
        return {
            "cell": "context_freshness",
            "ok": True,
            "fresh": True,
            "code": None,
        }

    res = verify_context_freshness(
        bundle,
        repo_root=ctx.get("repo_root"),
        git_head_sha=ctx.get("git_head_sha"),
        auto_refresh=bool(ctx.get("auto_refresh_context", False)),
    )
    return {
        "cell": "context_freshness",
        "ok": res["fresh"],
        **res,
    }
