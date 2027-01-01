"""Extracted pure/cohesive helper cells for ``fractalpus.commands.upgrade_cmd``."""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_DAY0_BUDGET_SECONDS = 3.0
_TRANSPORT_ERROR_TOKENS = (
    "download_sha256sums_failed",
    "download_manifest_failed",
    "download_asset_failed",
    "timeout",
    "timed out",
    "urlerror",
    "http error",
    "connection",
    "network",
    "offline",
    "dns",
    "gaierror",
    "oserror",
    "ssl",
    "unreachable",
    "refused",
    "reset",
    "eof",
)
_CHECKSUM_MISMATCH_TOKENS = (
    "sha256_mismatch",
    "checksum_mismatch",
    "hash_mismatch",
    "source_verification_failed",
    "staged_hash_mismatch",
    "tampered",
    "digest_mismatch",
    "invalid_digest",
    "sha256 mismatch",
    "checksum mismatch",
    "hash mismatch",
    "digest mismatch",
    "tamper",
)
_SEMVER_RE = re.compile(r"^v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)$")
_HEX_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _resolve_gh_target_tag(
    *,
    ref: str | None,
    payload: dict[str, Any] | None,
    cli: Any,
    binary_installer: Any,
) -> str:
    """Resolve a strict ``vX.Y.Z`` release tag for Ghost Hands binary refresh, else ``'latest'``."""
    candidates: list[Any] = []
    if isinstance(payload, dict):
        candidates.append(payload.get("latest_release"))
    candidates.append(ref)
    if isinstance(payload, dict):
        candidates.append(payload.get("installed_version"))
    try:
        candidates.append(cli.get_plugin_version())
    except Exception:  # noqa: BLE001
        pass

    for raw in candidates:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            return str(binary_installer.normalize_release_tag(raw.strip()))
        except ValueError:
            continue
    return "latest"


def _is_checksum_mismatch(reason: str, exc: BaseException | None = None) -> bool:
    import urllib.error

    if exc is not None and isinstance(exc, (TimeoutError, OSError, urllib.error.URLError)):
        return False
    lowered = str(reason or "").lower()
    if any(token in lowered for token in _TRANSPORT_ERROR_TOKENS):
        return False
    return any(token in lowered for token in _CHECKSUM_MISMATCH_TOKENS)


def _resolve_native_target_tag(
    *,
    ref: str | None,
    payload: dict[str, Any] | None,
    cli: Any,
) -> tuple[str, str]:
    """Resolve ``(tag, version)`` as ``('vX.Y.Z', 'X.Y.Z')`` or ``('latest', '')``."""
    candidates: list[Any] = []
    if isinstance(payload, dict):
        candidates.append(payload.get("latest_release"))
    candidates.append(ref)
    if isinstance(payload, dict):
        candidates.append(payload.get("installed_version"))
    try:
        candidates.append(cli.get_plugin_version())
    except Exception:  # noqa: BLE001
        pass

    for raw in candidates:
        if not isinstance(raw, str) or not raw.strip():
            continue
        match = _SEMVER_RE.match(raw.strip())
        if match:
            version = match.group(1)
            return (f"v{version}", version)
    return ("latest", "")


def _format_native_refresh_line(info: dict[str, Any]) -> str:
    status = str(info.get("native_binaries_refresh") or "")
    tag = str(info.get("native_binaries_tag") or "").strip()
    detail = str(info.get("native_binaries_warning") or info.get("native_binaries_path") or "").strip()
    suffix = f" {tag}" if tag else ""
    if detail:
        suffix = f"{suffix} ({detail})" if suffix else f" {detail}"
    return f"  native_bin: [{status}]{suffix}"


def _should_refresh_gh_binaries(args: argparse.Namespace) -> bool:
    """Return True when ``args`` represents a live GitHub/release upgrade invocation."""
    if getattr(args, "dry_run", False) or getattr(args, "check", False):
        return False
    return bool(
        getattr(args, "from_github", False)
        or getattr(args, "auto_upgrade", False)
        or getattr(args, "latest", False)
    )


def _format_gh_refresh_line(info: dict[str, Any]) -> str:
    status = str(info.get("gh_binaries_refresh") or "")
    tag = str(info.get("gh_binaries_tag") or "").strip()
    detail = str(info.get("gh_binaries_warning") or info.get("gh_binaries_reason") or "").strip()
    suffix = f" {tag}" if tag else ""
    if detail:
        suffix = f"{suffix} ({detail})" if suffix else f" {detail}"
    return f"  gh_bin  : [{status}]{suffix}"


def _format_day0_line(info: dict[str, Any]) -> str:
    if info.get("all_repos"):
        return f"  day0     : [awakened] {info.get('total_repos_awakened', 0)} repo(s)"
    if info.get("ok") is True:
        elapsed = float(info.get("elapsed_seconds", 0.0))
        stacks = ", ".join(s for s in (info.get("detected_stacks") or []) if s) or "none"
        return f"  day0     : [awakened] {elapsed:.2f}s (stacks={stacks})"
    warning = str(info.get("warning") or "awakening skipped")
    return f"  day0     : [warn] {warning}"


def _resolve_repo_root(args: argparse.Namespace) -> Path:
    raw = getattr(args, "repo_root", None) or getattr(args, "repo", None)
    return Path(raw).expanduser().resolve() if raw else Path.cwd().resolve()


def _resolve_home_dir(args: argparse.Namespace) -> Path:
    raw = getattr(args, "home_dir", None)
    return Path(raw).expanduser().resolve() if raw else Path.home()


def _resolve_plugins_dir(args: argparse.Namespace) -> Path:
    raw = getattr(args, "plugins_dir", None)
    if raw:
        return Path(raw).expanduser().resolve()
    if getattr(args, "home_dir", None):
        return _resolve_home_dir(args) / ".gemini" / "config" / "plugins"
    return Path.home() / ".gemini" / "config" / "plugins"


def _resolve_git_commit_sha(repo_root: Path, target_ref: str) -> str:
    ref = str(target_ref or "").strip()
    if not ref or not (repo_root / ".git").exists():
        return ""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=10.0,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _is_valid_commit_sha(value: str) -> bool:
    return bool(_HEX_COMMIT_RE.match(value))


def _shas_match(a: str, b: str) -> bool:
    if not _is_valid_commit_sha(a) or not _is_valid_commit_sha(b):
        return False
    a_low = a.lower()
    b_low = b.lower()
    return a_low == b_low or a_low.startswith(b_low) or b_low.startswith(a_low)


def _is_local_head_at_or_ahead(repo_root: Path, activated_sha: str) -> bool:
    act = str(activated_sha or "").strip()
    head_sha = _resolve_git_commit_sha(repo_root, "HEAD")
    if not act or not head_sha:
        return False
    if _shas_match(head_sha, act):
        return True
    if not _is_valid_commit_sha(act) or not _is_valid_commit_sha(head_sha):
        return False
    try:
        proc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", act, head_sha],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=10.0,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _read_lockfile_commit_sha(repo_root: Path) -> str:
    lock_path = repo_root / ".ops" / "fractalpus.lock.json"
    if not lock_path.is_file():
        return ""
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return ""
    if isinstance(data, dict):
        return str(data.get("commit_sha") or "").strip()
    return ""


def _legacy_installer_eviction_context(plugins_dir: Path) -> contextlib.AbstractContextManager[Any]:
    try:
        from fractalpus.upgrade_cells.shadow_eviction import (
            resilient_shadow_eviction_context,
        )
    except ImportError:
        try:
            from fractalpus.upgrade_cells import resilient_shadow_eviction_context
        except ImportError:
            return contextlib.nullcontext()
    return resilient_shadow_eviction_context(plugins_dir)


def _should_check_monotonic_guard(
    args: argparse.Namespace,
    repo_dir: Path,
    plugins_dir: Path,
) -> bool:
    _ = (args, plugins_dir)
    return (repo_dir / ".git").exists()
