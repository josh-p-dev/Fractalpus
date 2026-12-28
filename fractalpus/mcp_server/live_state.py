"""Atomic MCP upgrade-epoch and live-manifest state helpers.

Pure-stdlib, zero external dependencies. Used by ``fractalpus.local_self_upgrade``
and MCP lifecycle tooling to stamp a non-null monotonic ``observed_upgrade_epoch``
and SHA-256 digest into ``.ops/upgrade_epoch.json`` and ``.ops/mcp_server_live.json``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any

UPGRADE_EPOCH_NAME = "upgrade_epoch.json"
MCP_LIVE_MANIFEST_NAME = "mcp_server_live.json"
_NO_WINDOW_FLAGS: int = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def compute_sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest().lower()


def compute_sha256_file(path: Path | str | None) -> str:
    """Return lowercase hex SHA-256 digest of ``path``, or ``''`` if missing/unreadable."""
    if path is None:
        return ""
    raw = str(path).strip()
    if not raw:
        return ""
    target = Path(raw)
    try:
        if not target.is_file():
            return ""
        hasher = hashlib.sha256()
        with target.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                hasher.update(chunk)
        return hasher.hexdigest().lower()
    except OSError:
        return ""


def resolve_head_commit_sha(repo_root: Path | str) -> str:
    """Resolve current git HEAD commit SHA cleanly without popping a console window."""
    root = Path(repo_root).expanduser().resolve()
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5.0,
            shell=False,
            creationflags=_NO_WINDOW_FLAGS,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> bytes:
    """Atomically write JSON with fsync + os.replace and return exact written bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(raw)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return raw


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def read_upgrade_epoch(repo_root: Path | str) -> dict[str, Any] | None:
    """Read ``.ops/upgrade_epoch.json`` if present and valid."""
    root = Path(repo_root).expanduser().resolve()
    return _read_json_dict(root / ".ops" / UPGRADE_EPOCH_NAME)


def _next_monotonic_epoch(existing: dict[str, Any] | None, requested: int | None) -> int:
    if requested is not None and not isinstance(requested, bool) and int(requested) > 0:
        return int(requested)
    prev_val = None
    if isinstance(existing, dict):
        for key in ("upgrade_epoch", "epoch"):
            cand = existing.get(key)
            if isinstance(cand, int) and not isinstance(cand, bool) and cand >= 0:
                prev_val = cand
                break
            if isinstance(cand, str) and cand.strip().isdigit():
                prev_val = int(cand.strip())
                break
    return (prev_val + 1) if prev_val is not None else 1


def stamp_upgrade_epoch(
    repo_root: Path | str,
    *,
    version: str,
    commit_sha: str = "",
    native_binary_sha256: str = "",
    wheel_sha256: str = "",
    epoch: int | None = None,
    source: str = "local_self_upgrade",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically bump and persist ``.ops/upgrade_epoch.json`` with monotonic epoch & SHA-256."""
    root = Path(repo_root).expanduser().resolve()
    epoch_path = root / ".ops" / UPGRADE_EPOCH_NAME
    existing = _read_json_dict(epoch_path)
    next_epoch = _next_monotonic_epoch(existing, epoch)
    resolved_sha = str(commit_sha or "").strip() or resolve_head_commit_sha(root)

    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "upgrade_epoch": next_epoch,
        "version": str(version or "").strip(),
        "commit_sha": resolved_sha,
        "native_binary_sha256": str(native_binary_sha256 or "").strip().lower() or None,
        "wheel_sha256": str(wheel_sha256 or "").strip().lower() or None,
        "source": str(source or "local_self_upgrade").strip() or "local_self_upgrade",
        "updated_utc": _utc_now_iso(),
    }
    if extra:
        for key, value in extra.items():
            if key not in payload:
                payload[key] = value

    raw = _atomic_write_json(epoch_path, payload)
    digest = compute_sha256_bytes(raw)
    return {
        "path": str(epoch_path),
        "upgrade_epoch": next_epoch,
        "upgrade_epoch_sha256": digest,
        "commit_sha": resolved_sha,
        "native_binary_sha256": payload["native_binary_sha256"],
        "version": payload["version"],
        "updated_utc": payload["updated_utc"],
    }


def stamp_mcp_server_live_epoch(
    repo_root: Path | str,
    *,
    observed_upgrade_epoch: int | str,
    observed_upgrade_epoch_sha256: str,
    commit_sha: str = "",
    native_binary_sha256: str = "",
    version: str = "",
    mark_reload_required: bool = False,
) -> dict[str, Any]:
    """Atomically stamp non-null ``observed_upgrade_epoch`` + SHA-256 onto ``.ops/mcp_server_live.json``."""
    root = Path(repo_root).expanduser().resolve()
    manifest_path = root / ".ops" / MCP_LIVE_MANIFEST_NAME
    existing = _read_json_dict(manifest_path) or {
        "schema_version": "1.0",
        "server_name": "fractalpus",
        "pid": os.getpid(),
        "repo_root": str(root),
        "tool_count": 0,
        "tools": [],
    }

    digest = str(observed_upgrade_epoch_sha256 or "").strip().lower()
    existing["observed_upgrade_epoch"] = observed_upgrade_epoch
    existing["observed_upgrade_epoch_sha256"] = digest or None
    if not mark_reload_required:
        existing["upgrade_epoch"] = observed_upgrade_epoch
        existing["upgrade_epoch_sha256"] = digest or None
    existing["reload_required"] = bool(mark_reload_required)
    if commit_sha:
        existing["commit_sha"] = str(commit_sha).strip()
    if native_binary_sha256:
        existing["native_binary_sha256"] = str(native_binary_sha256).strip().lower()
    if version:
        existing["version"] = str(version).strip()
    existing["updated_utc"] = _utc_now_iso()

    _atomic_write_json(manifest_path, existing)
    return existing


__all__ = [
    "MCP_LIVE_MANIFEST_NAME",
    "UPGRADE_EPOCH_NAME",
    "compute_sha256_bytes",
    "compute_sha256_file",
    "read_upgrade_epoch",
    "resolve_head_commit_sha",
    "stamp_mcp_server_live_epoch",
    "stamp_upgrade_epoch",
]
