"""Cellular CLI command: ``fractalpus upgrade``."""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
from pathlib import Path
from typing import Any, Iterator

from fractalpus.commands import CommandSpec, register_command
from fractalpus.commands._shared import get_cli_module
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
_DEFER_DAY0_AWAKENING: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "fractalpus_defer_day0_awakening",
    default=False,
)


@contextlib.contextmanager
def defer_day0_awakening() -> Iterator[None]:
    """Defer Day-0 awakening in ``cmd_upgrade`` so callers can seed SmartScripts first."""
    token = _DEFER_DAY0_AWAKENING.set(True)
    try:
        yield
    finally:
        _DEFER_DAY0_AWAKENING.reset(token)


class _HealFlagAction(argparse.Action):
    """Argparse action for ``--heal`` that also suppresses SmartScripts/Day-0 side effects."""

    def __init__(self, option_strings: Any, dest: str, **kwargs: Any) -> None:
        kwargs["nargs"] = 0
        super().__init__(option_strings, dest, **kwargs)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        _ = (parser, values, option_string)
        setattr(namespace, self.dest, True)
        setattr(namespace, "no_smartscripts", True)


def _refresh_plugin_install(*args: Any, **kwargs: Any) -> Any:
    return get_cli_module()._refresh_plugin_install(*args, **kwargs)


def _resolve_github_ref(*args: Any, **kwargs: Any) -> Any:
    return get_cli_module()._resolve_github_ref(*args, **kwargs)


def _run_doctor_subprocess(*args: Any, **kwargs: Any) -> Any:
    return get_cli_module()._run_doctor_subprocess(*args, **kwargs)


def _resolve_upgrade_mode(*args: Any, **kwargs: Any) -> Any:
    return get_cli_module()._resolve_upgrade_mode(*args, **kwargs)


def _resolve_verified_release_wheel_spec(*args: Any, **kwargs: Any) -> Any:
    return get_cli_module()._resolve_verified_release_wheel_spec(*args, **kwargs)


def _cmd_upgrade_from_github(*args: Any, **kwargs: Any) -> Any:
    return get_cli_module()._cmd_upgrade_from_github(*args, **kwargs)


def _is_auto_upgrade_hook_enabled(repo_root: Path | str | None = None, **kwargs: Any) -> bool:
    from fractalpus.upgrade_cells.downstream_auto_upgrade import is_auto_upgrade_enabled

    return is_auto_upgrade_enabled(repo_root, **kwargs)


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
    except Exception:
        pass

    for raw in candidates:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            return str(binary_installer.normalize_release_tag(raw.strip()))
        except ValueError:
            continue
    return "latest"


def _stage_ghost_hands_cli_binary(
    *,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
    args: argparse.Namespace | None = None,
) -> dict[str, Any]:
    """Best-effort stage built ``ghost-hands-cli(.exe)`` into ``~/.local/bin/``.

    Strictly respects ``--skip-native`` and ``--skip-gh-binaries`` and never
    raises or aborts an upgrade when Rust/cargo/binary is absent.
    """
    if args is not None and (
        getattr(args, "skip_native", False) or getattr(args, "skip_gh_binaries", False)
    ):
        return {"gh_cli_staged": False, "status": "skipped_flag"}

    root = Path(repo_root).expanduser().resolve() if repo_root is not None else Path.cwd().resolve()
    names = (
        ("ghost-hands-cli.exe", "ghost-hands-cli")
        if (sys.platform == "win32" or os.name == "nt")
        else ("ghost-hands-cli", "ghost-hands-cli.exe")
    )
    src: Path | None = None
    for profile in ("release", "debug"):
        profile_dir = root / "crates" / "fractalpus-ghost-hands" / "target" / profile
        for name in names:
            cand = profile_dir / name
            if cand.is_file():
                src = cand
                break
        if src is not None:
            break

    if src is None:
        return {"gh_cli_staged": False, "status": "skipped_not_built"}

    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home()
    dest_dir = home / ".local" / "bin"
    dest = dest_dir / src.name
    tmp_dest = dest_dir / f".{src.name}.tmp.{os.getpid()}"
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, tmp_dest)
        if os.name != "nt":
            mode = tmp_dest.stat().st_mode
            tmp_dest.chmod(mode | 0o111)
        os.replace(tmp_dest, dest)
    except OSError as exc:
        try:
            tmp_dest.unlink(missing_ok=True)
        except OSError:
            pass
        return {
            "gh_cli_staged": False,
            "status": "warn_stage_failed",
            "warning": str(exc),
        }

    return {
        "gh_cli_staged": True,
        "status": "staged",
        "source": str(src),
        "target": str(dest),
    }


def _refresh_gh_binaries(
    *,
    args: argparse.Namespace,
    payload: dict[str, Any] | None,
    cli: Any,
) -> dict[str, Any]:
    """Best-effort refresh of Windows Ghost Hands binaries after a GitHub upgrade.

    Never raises or aborts a completed wheel/plugin upgrade.
    """
    if getattr(args, "skip_gh_binaries", False) or getattr(args, "skip_native", False):
        return {"gh_binaries_refresh": "skipped_flag"}

    staged = _stage_ghost_hands_cli_binary(
        repo_root=_resolve_repo_root(args),
        home_dir=_resolve_home_dir(args),
        args=args,
    )
    if staged.get("gh_cli_staged"):
        return {
            "gh_binaries_refresh": "staged_local",
            "gh_cli_staged": True,
            "gh_cli_target": staged["target"],
        }

    return {
        "gh_binaries_refresh": "skipped_legacy_installer_retired",
        "gh_binaries_reason": "binary_installer consolidated/retired in ghost_hands 8-module core reset",
        "gh_cli_staged": False,
        "gh_cli_status": staged.get("status", "skipped_not_built"),
    }


def _is_checksum_mismatch(reason: str, exc: BaseException | None = None) -> bool:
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
    except Exception:
        pass

    for raw in candidates:
        if not isinstance(raw, str) or not raw.strip():
            continue
        match = _SEMVER_RE.match(raw.strip())
        if match:
            version = match.group(1)
            return (f"v{version}", version)
    return ("latest", "")


def _sync_native_sha256sums_targets(
    binary_path: Path,
    *,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> list[str]:
    """Refresh ``SHA256SUMS.txt`` Windows alias entries across native install targets."""
    if os.name != "nt" and not binary_path.name.lower().endswith(".exe"):
        return []
    from fractalpus.upgrade_cells.activation_receipt import compute_file_sha256
    from fractalpus.upgrade_cells.local_main_sync import sync_windows_native_sha256sums

    sha = compute_file_sha256(binary_path)
    if not sha:
        return []
    home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    candidates: list[Path] = [
        binary_path.parent / "SHA256SUMS.txt",
        home / ".local" / "bin" / "SHA256SUMS.txt",
    ]
    if repo_root is not None:
        candidates.append(Path(repo_root) / ".ops" / "native" / "SHA256SUMS.txt")
    py_dir = Path(sys.executable).parent
    if py_dir.is_dir():
        candidates.append(py_dir / "SHA256SUMS.txt")

    synced: list[str] = []
    seen: set[Path] = set()
    for sums_path in candidates:
        try:
            key = sums_path.resolve()
        except OSError:
            key = sums_path
        if key in seen:
            continue
        seen.add(key)
        if not sums_path.parent.is_dir():
            continue
        try:
            if sync_windows_native_sha256sums(sums_path, sha, binary_name=binary_path.name):
                synced.append(str(sums_path))
        except OSError:
            continue
    return synced


def _sync_native_binary_path(
    binary_path: str | Path | None,
    *,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Audit PATH shadowing and atomically sync a refreshed native binary onto PATH.

    Fail-safe: never raises or aborts a completed upgrade.
    """
    from fractalpus.native.path_installer import (
        audit_path_shadowing,
        default_install_dir,
        install_binary_atomic,
    )
    from fractalpus.upgrade_cells.local_main_sync import (
        replace_binary_with_rename_aside,
    )

    raw_path = str(binary_path or "").strip()
    if not raw_path:
        return {"native_path_status": "skipped_no_binary"}
    candidate = Path(raw_path)
    if not candidate.is_file():
        return {
            "native_path_status": "skipped_missing_binary",
            "native_path_source": str(candidate),
        }

    try:
        dest_dir = default_install_dir()
        audit = audit_path_shadowing(candidate.name, target_dir=dest_dir)
        receipt: dict[str, Any] = {
            "native_path_status": "verified" if audit.ok else "shadowing_warning",
            "native_path_shadowing_detected": bool(audit.shadowing_detected),
            "native_path_audit_reason": str(audit.reason),
        }
        if audit.shadowing_path:
            receipt["native_path_shadowing_path"] = str(audit.shadowing_path)
        if audit.healthy_path:
            receipt["native_path_healthy_path"] = str(audit.healthy_path)

        try:
            already_in_dest = candidate.parent.resolve() == dest_dir.resolve()
        except OSError:
            already_in_dest = str(candidate.parent) == str(dest_dir)

        installed_path = candidate
        if not already_in_dest:
            install_res = install_binary_atomic(
                candidate,
                binary_name=candidate.name,
                target_dir=dest_dir,
            )
            receipt["native_path_installed"] = bool(install_res.ok)
            receipt["native_path_target"] = str(install_res.target_path)
            receipt["native_path_install_reason"] = str(install_res.reason)
            if install_res.ok:
                receipt["native_path_status"] = "installed"
                installed_path = Path(install_res.target_path)
            elif os.name == "nt" and not install_res.shadowing_detected:
                # Windows WinError 5 / PermissionError fallback under active hook traffic.
                target_path = dest_dir / candidate.name
                fallback = replace_binary_with_rename_aside(candidate, target_path, make_executable=True)
                if fallback.get("ok"):
                    receipt["native_path_installed"] = True
                    receipt["native_path_target"] = str(target_path)
                    receipt["native_path_install_reason"] = str(fallback.get("method") or "rename_aside")
                    receipt["native_path_status"] = "installed"
                    installed_path = target_path
                else:
                    receipt["native_path_status"] = "install_warning"
            elif install_res.shadowing_detected:
                receipt["native_path_status"] = "shadowing_warning"
                receipt["native_path_shadowing_detected"] = True
                if install_res.shadowing_path:
                    receipt["native_path_shadowing_path"] = str(install_res.shadowing_path)
            else:
                receipt["native_path_status"] = "install_warning"
        synced_sums = _sync_native_sha256sums_targets(
            installed_path,
            repo_root=repo_root,
            home_dir=home_dir,
        )
        if synced_sums:
            receipt["native_sha256sums_synced"] = synced_sums
        return receipt
    except Exception as exc:  # noqa: BLE001
        return {
            "native_path_status": "warn_path_sync_failed",
            "native_path_warning": str(exc),
        }


def _refresh_native_blood_binaries(
    *,
    args: argparse.Namespace,
    payload: dict[str, Any] | None,
    cli: Any,
) -> dict[str, Any]:
    """Best-effort refresh of unified native Blood binary after a GitHub upgrade.

    Never raises or aborts a completed wheel/plugin upgrade.
    """
    if getattr(args, "skip_native_binaries", False):
        return {"native_binaries_refresh": "skipped_flag"}
    if getattr(args, "airgap", False) or os.environ.get("FRACTALPUS_AIRGAP") == "1":
        return {"native_binaries_refresh": "skipped_airgap"}

    target_tag, version = _resolve_native_target_tag(
        ref=getattr(args, "ref", None),
        payload=payload,
        cli=cli,
    )
    if not version:
        return {
            "native_binaries_refresh": "warn_offline_fallback",
            "native_binaries_tag": target_tag,
            "native_binaries_warning": "could not resolve concrete release version",
        }

    try:
        from fractalpus.native_cutover.installer import NativeBinaryInstaller

        installer = NativeBinaryInstaller()
        install_fn = getattr(installer, "install_unified_from_github_release", None)
        if not callable(install_fn):
            return {
                "native_binaries_refresh": "warn_offline_fallback",
                "native_binaries_tag": target_tag,
                "native_binaries_warning": (
                    "install_unified_from_github_release not available on NativeBinaryInstaller"
                ),
            }
        result = install_fn(version)
    except Exception as exc:
        status = (
            "blocked_checksum_mismatch"
            if _is_checksum_mismatch(str(exc), exc=exc)
            else "warn_offline_fallback"
        )
        return {
            "native_binaries_refresh": status,
            "native_binaries_tag": target_tag,
            "native_binaries_warning": str(exc),
        }

    ok = bool(getattr(result, "ok", False))
    reason = str(getattr(result, "reason", "") or "")
    tampered = bool(getattr(result, "tampered", False))
    binary_path = getattr(result, "binary_path", None)
    if not binary_path:
        installed_binaries = getattr(result, "installed_binaries", None)
        if isinstance(installed_binaries, dict):
            binary_path = installed_binaries.get("native") or next(
                iter(installed_binaries.values()), None
            )
    if not ok:
        if tampered or _is_checksum_mismatch(reason):
            return {
                "native_binaries_refresh": "blocked_checksum_mismatch",
                "native_binaries_tag": target_tag,
                "native_binaries_warning": reason or "checksum mismatch",
            }
        return {
            "native_binaries_refresh": "warn_offline_fallback",
            "native_binaries_tag": target_tag,
            "native_binaries_warning": reason or "install failed",
        }
    path_receipt = _sync_native_binary_path(binary_path)
    return {
        "native_binaries_refresh": "refreshed",
        "native_binaries_tag": target_tag,
        "native_binaries_path": str(binary_path or ""),
        **path_receipt,
    }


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


def _should_run_day0_awakening(args: argparse.Namespace) -> bool:
    """Return True when ``args`` should run idempotent Day-0 awakening."""
    return not (
        _DEFER_DAY0_AWAKENING.get()
        or getattr(args, "heal", False)
        or getattr(args, "dry_run", False)
        or getattr(args, "check", False)
        or getattr(args, "no_smartscripts", False)
    )


def _resolve_upgrade_repo_dirs(
    args: argparse.Namespace,
    payload: dict[str, Any] | None = None,
) -> list[Path]:
    """Resolve existing target repository directories for single-repo or ``--all-repos`` upgrades."""
    if not getattr(args, "all_repos", False):
        repo_arg = getattr(args, "repo", None)
        return [Path(repo_arg).expanduser().resolve() if repo_arg else Path.cwd().resolve()]

    repo_dirs: list[Path] = []
    seen: set[Path] = set()

    def _add_candidate(raw_path: Any) -> None:
        if not raw_path:
            return
        try:
            resolved = Path(str(raw_path)).expanduser().resolve()
        except Exception:
            return
        if resolved.is_dir() and resolved not in seen:
            seen.add(resolved)
            repo_dirs.append(resolved)

    entries = payload.get("repos") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        from fractalpus.commands.cli_cells._shared import _try_load_migrations_module

        mig = _try_load_migrations_module()
        list_fn = getattr(mig, "list_fleet_repos", None) if mig is not None else None
        try:
            fleet = list_fn() if callable(list_fn) else []
        except Exception:
            fleet = []
        entries = fleet.get("repos", []) if isinstance(fleet, dict) else fleet

    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict):
            if entry.get("status") == "missing" or entry.get("exists") is False:
                continue
            _add_candidate(entry.get("repo") or entry.get("path"))
        elif isinstance(entry, (str, Path)):
            _add_candidate(entry)

    return repo_dirs


def _run_day0_awakening(
    *,
    args: argparse.Namespace,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Best-effort idempotent Day-0 awakening after a successful upgrade.

    Never raises or aborts a completed upgrade.
    """
    from fractalpus.octopus_bootstrap import awaken_repo_day0

    if getattr(args, "all_repos", False):
        repos_result: dict[str, Any] = {}
        awakened = 0
        for repo_dir in _resolve_upgrade_repo_dirs(args, payload=payload):
            try:
                result = awaken_repo_day0(repo_dir, budget_seconds=_DAY0_BUDGET_SECONDS)
                repos_result[str(repo_dir)] = {
                    "ok": True,
                    "elapsed_seconds": round(float(result.elapsed_seconds), 4),
                    "within_budget": bool(result.within_budget),
                    "awakening_report_path": result.awakening_report_path,
                }
                awakened += 1
            except Exception as exc:
                repos_result[str(repo_dir)] = {"ok": False, "warning": str(exc)}
        return {
            "ok": all(entry.get("ok") for entry in repos_result.values()) if repos_result else True,
            "all_repos": True,
            "total_repos_awakened": awakened,
            "repos": repos_result,
        }

    repo_dir = _resolve_upgrade_repo_dirs(args, payload=payload)[0]
    try:
        result = awaken_repo_day0(repo_dir, budget_seconds=_DAY0_BUDGET_SECONDS)
        return {
            "ok": True,
            "elapsed_seconds": round(float(result.elapsed_seconds), 4),
            "within_budget": bool(result.within_budget),
            "detected_stacks": [str(s.get("stack_id", "")) for s in result.detected_stacks],
            "awakening_report_path": result.awakening_report_path,
        }
    except Exception as exc:
        return {"ok": False, "warning": str(exc)}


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


def _resolve_plugins_dir(args: argparse.Namespace) -> Path:
    raw = getattr(args, "plugins_dir", None)
    if raw:
        return Path(raw).expanduser().resolve()
    if getattr(args, "home_dir", None):
        return _resolve_home_dir(args) / ".gemini" / "config" / "plugins"
    return Path.home() / ".gemini" / "config" / "plugins"


def _resolve_home_dir(args: argparse.Namespace) -> Path:
    raw = getattr(args, "home_dir", None)
    return Path(raw).expanduser().resolve() if raw else Path.home()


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
        from fractalpus.upgrade_cells.shadow_eviction import resilient_shadow_eviction_context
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


def _run_monotonic_guard(
    *,
    repo_root: Path,
    plugins_dir: Path,
    target_ref: str,
    exact_tag: bool,
    target_sha: str | None = None,
) -> dict[str, Any]:
    from fractalpus.upgrade_cells import evaluate_monotonic_guard
    from fractalpus.upgrade_cells.downstream_auto_upgrade import (
        compare_semver,
        get_installed_version,
        is_self_repo,
        parse_semver,
    )

    if not is_self_repo(repo_root):
        cand = parse_semver(target_ref)
        inst = parse_semver(get_installed_version())
        if cand is not None and inst is not None:
            cmp = compare_semver(cand, inst)
            if cmp > 0:
                return {
                    "allow_github_overwrite": True,
                    "is_strict_ancestor_downgrade": False,
                    "exact_tag": bool(exact_tag),
                    "recommended_action": "proceed_github",
                    "reason": f"Downstream semver upgrade allowed: {get_installed_version()} -> {target_ref}.",
                }
            if cmp == 0:
                return {
                    "allow_github_overwrite": False,
                    "is_strict_ancestor_downgrade": False,
                    "exact_tag": bool(exact_tag),
                    "recommended_action": "metadata_sync_only",
                    "reason": f"Downstream semver already at target {target_ref}.",
                }
            if exact_tag:
                return {
                    "allow_github_overwrite": True,
                    "is_strict_ancestor_downgrade": True,
                    "exact_tag": True,
                    "recommended_action": "exact_tag_override",
                    "reason": f"Downstream semver downgrade {get_installed_version()} -> {target_ref} allowed via --exact-tag.",
                }
            return {
                "allow_github_overwrite": False,
                "is_strict_ancestor_downgrade": True,
                "exact_tag": False,
                "recommended_action": "block_downgrade",
                "reason": f"Blocked downstream semver downgrade: {get_installed_version()} -> {target_ref}.",
            }

    resolved_sha = (
        str(target_sha).strip()
        if target_sha is not None and str(target_sha).strip()
        else _resolve_git_commit_sha(repo_root, target_ref)
    )
    return evaluate_monotonic_guard(
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        target_commit_sha=resolved_sha,
        target_ref=target_ref,
        exact_tag=exact_tag,
    )


def _run_local_main_sync_upgrade(
    args: argparse.Namespace,
    *,
    upgrade_runner: Any,
    repo_root: Path,
    plugins_dir: Path,
    home_dir: Path,
) -> dict[str, Any]:
    from fractalpus.upgrade_cells import run_local_main_with_full_sync

    return run_local_main_with_full_sync(
        args,
        upgrade_runner=upgrade_runner,
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        home_dir=home_dir,
    )


def _is_path_link_or_junction(path: Path) -> bool:
    """Return True if ``path`` is a symlink or Windows NTFS junction/reparse point."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            if is_junction():
                return True
        except OSError:
            return True
    try:
        from fractalpus.plugin_recovery import is_link

        return bool(is_link(path))
    except Exception:
        return False


def _stamp_installed_plugin_hooks_json(
    *,
    plugins_dir: Path,
    repo_root: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Stamp bare python tokens in installed ``plugins_dir/fractalpus/hooks.json``.

    Guards against mutating a symlinked/junctioned plugin directory or a
    manifest that resolves into the source git working tree.
    """
    plugin_dir = plugins_dir / "fractalpus"
    hooks_json = plugin_dir / "hooks.json"
    if not plugin_dir.is_dir() or not hooks_json.is_file():
        return {
            "ok": True,
            "skipped": True,
            "reason": "hooks_json_absent",
            "commands_rewritten": 0,
        }
    if _is_path_link_or_junction(plugin_dir) or _is_path_link_or_junction(hooks_json):
        return {
            "ok": True,
            "skipped": True,
            "reason": "linked_plugin_dir_guarded",
            "hooks_json_path": str(hooks_json),
            "commands_rewritten": 0,
        }
    if repo_root is not None:
        try:
            resolved_hooks = hooks_json.resolve()
            resolved_repo = repo_root.resolve()
            if resolved_hooks == (resolved_repo / "hooks.json").resolve() or resolved_hooks.is_relative_to(
                resolved_repo
            ):
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "source_repo_hooks_guarded",
                    "hooks_json_path": str(hooks_json),
                    "commands_rewritten": 0,
                }
        except OSError:
            return {
                "ok": True,
                "skipped": True,
                "reason": "resolve_failed_guarded",
                "hooks_json_path": str(hooks_json),
                "commands_rewritten": 0,
            }
    if dry_run:
        return {
            "ok": True,
            "skipped": True,
            "reason": "dry_run",
            "hooks_json_path": str(hooks_json),
            "commands_rewritten": 0,
        }
    from fractalpus.native_cutover.hooks_rewriter import maybe_auto_cutover_hooks_json

    expected_ver: str | None = None
    plugin_json = plugin_dir / "plugin.json"
    if plugin_json.is_file():
        try:
            pdata = json.loads(plugin_json.read_text(encoding="utf-8"))
            if isinstance(pdata, dict) and pdata.get("version"):
                expected_ver = str(pdata["version"])
        except (OSError, ValueError):
            expected_ver = None

    try:
        res = maybe_auto_cutover_hooks_json(
            hooks_json,
            expected_version=expected_ver,
            python_exe=sys.executable,
        )
        return res.to_dict()
    except Exception as exc:
        return {
            "ok": False,
            "hooks_json_path": str(hooks_json),
            "commands_rewritten": 0,
            "reason": f"stamp_failed:{type(exc).__name__}:{exc}",
        }


def _fast_plugin_refresh(
    source_dir: Path | str,
    plugins_dir: Path | str,
    *,
    mode: str = "copy",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Refresh an installed plugin tree incrementally with a clean staging dir."""
    from fractalpus.upgrade_cells.local_main_sync import (
        PLUGIN_COPY_EXCLUDED_DIRS,
        resolve_clean_staging_dir,
        sync_plugin_tree_incremental,
    )

    src = Path(source_dir)
    p_dir = Path(plugins_dir)
    dest = p_dir / "fractalpus"
    staging_dir = resolve_clean_staging_dir(p_dir)
    excluded = sorted(PLUGIN_COPY_EXCLUDED_DIRS)

    if mode != "copy":
        return {
            "ok": True,
            "mode": mode,
            "source": str(src),
            "destination": str(dest),
            "staging_dir": str(staging_dir),
            "excluded_dirs": excluded,
            "skipped": "non_copy_mode",
        }

    sync_res = sync_plugin_tree_incremental(
        src,
        dest,
        excluded_dirs=PLUGIN_COPY_EXCLUDED_DIRS,
        dry_run=dry_run,
    )
    result = dict(sync_res) if isinstance(sync_res, dict) else {"ok": bool(sync_res)}
    result["mode"] = mode
    result["staging_dir"] = str(staging_dir)
    result["excluded_dirs"] = excluded
    return result


def _finalize_github_activation(
    *,
    repo_root: Path,
    plugins_dir: Path,
    home_dir: Path,
    target_ref: str,
    payload: dict[str, Any] | None,
    cli: Any,
    resolved_remote_sha: str = "",
    native_info: dict[str, Any] | None = None,
    stage_timings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from fractalpus.upgrade_cells import (
        build_activation_receipt,
        compute_file_sha256,
        default_user_local_bin_native_path,
        evict_shadow_plugin_dirs_resilient,
        probe_all_local_pythons,
        read_plugin_json_version,
        write_activation_receipts,
    )
    from fractalpus.upgrade_cells.activation_receipt import normalize_stage_timings

    _ = target_ref
    normalized_timings = normalize_stage_timings(stage_timings)
    info: dict[str, Any] = {
        "stage_timings": normalized_timings,
        **normalized_timings,
    }
    if plugins_dir.is_dir():
        eviction = evict_shadow_plugin_dirs_resilient(plugins_dir)
        info["shadow_eviction"] = eviction
        if not eviction.get("ok", True):
            info["ok"] = False
            info["shadow_eviction_failed"] = True
            return info

    plugin_dir = plugins_dir / "fractalpus"
    if plugin_dir.is_dir():
        info["hooks_python_stamp"] = _stamp_installed_plugin_hooks_json(
            plugins_dir=plugins_dir,
            repo_root=repo_root,
        )
        plugin_json_version = read_plugin_json_version(plugin_dir)
        activated_version = ""
        activated_commit_sha = ""
        if isinstance(payload, dict):
            activated_version = str(
                payload.get("installed_version")
                or payload.get("latest_release")
                or payload.get("version")
                or ""
            ).strip()
            activated_commit_sha = str(
                payload.get("commit_sha")
                or payload.get("activated_commit_sha")
                or ""
            ).strip()
        if not activated_version:
            activated_version = plugin_json_version
        if not activated_version:
            try:
                activated_version = str(cli.get_plugin_version() or "").strip()
            except Exception:
                activated_version = ""
        if not activated_commit_sha:
            activated_commit_sha = _read_lockfile_commit_sha(repo_root)
        if not activated_commit_sha:
            activated_commit_sha = str(resolved_remote_sha or "").strip()
        python_sites = probe_all_local_pythons(repo_root=repo_root)
        native_sha = ""
        if isinstance(native_info, dict) and native_info.get("native_binaries_refresh") == "refreshed":
            raw_native_path = str(native_info.get("native_binaries_path") or "").strip()
            candidate_path = Path(raw_native_path) if raw_native_path else Path()
            if raw_native_path and candidate_path.is_file():
                native_path = candidate_path
            else:
                native_path = default_user_local_bin_native_path(home_dir=home_dir)
            if native_path.is_file():
                native_sha = compute_file_sha256(native_path)
        receipt = build_activation_receipt(
            activated_version=activated_version,
            activated_commit_sha=activated_commit_sha,
            python_site_packages=python_sites,
            plugin_json_version=plugin_json_version,
            native_binary_sha256=native_sha,
            recycled_mcp_pids=[],
            source="github_upgrade",
            stage_timings=normalized_timings,
        )
        written = write_activation_receipts(
            receipt,
            repo_root=repo_root,
            plugins_dir=plugins_dir,
        )
        info["activation_receipt"] = receipt
        info["activation_receipt_paths"] = written
    return info


def _run_live_release_gate(
    *,
    repo_root: Path,
    plugins_dir: Path,
    home_dir: Path,
    auto_recycle_stale_mcp: bool = True,
    evict_shadows: bool = True,
) -> dict[str, Any]:
    from fractalpus.release_activation_gate import verify_live_release

    return verify_live_release(
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        home_dir=home_dir,
        auto_recycle_stale_mcp=auto_recycle_stale_mcp,
        evict_shadows=evict_shadows,
    )


def _synthesize_local_main_failure_detail(result: dict[str, Any]) -> str:
    failed_steps = result.get("failed_steps")
    if isinstance(failed_steps, list):
        cleaned = [str(step).strip() for step in failed_steps if str(step).strip()]
        if cleaned:
            return "; ".join(cleaned)

    parts: list[str] = []
    upgrade_res = result.get("upgrade_result")
    if isinstance(upgrade_res, dict) and not upgrade_res.get("ok", True):
        err = str(upgrade_res.get("error") or upgrade_res.get("reason") or "ok=False").strip()
        parts.append(f"upgrade_result: {err}")

    shadow = result.get("shadow_eviction")
    if isinstance(shadow, dict) and not shadow.get("ok", True):
        err = str(shadow.get("error") or "shadow eviction failed").strip()
        parts.append(f"shadow_eviction: {err}")

    wheel = result.get("wheel_sync")
    if isinstance(wheel, dict) and not wheel.get("ok", True):
        err = str(wheel.get("error") or "").strip()
        if not err:
            wh_parts: list[str] = []
            for item in wheel.get("results") or []:
                if isinstance(item, dict) and not item.get("ok"):
                    interp = str(item.get("python") or item.get("interpreter") or "python").strip()
                    i_err = str(
                        item.get("error")
                        or item.get("stderr")
                        or item.get("reason")
                        or "install failed"
                    ).strip()
                    wh_parts.append(f"{interp}: {i_err}")
            err = "; ".join(wh_parts) or "wheel sync failed"
        parts.append(f"wheel_sync: {err}")

    native = result.get("native_sync")
    if (
        isinstance(native, dict)
        and not native.get("ok", True)
        and native.get("skipped") not in ("dry_run", "skip_native")
    ):
        err = str(native.get("error") or native.get("skipped") or "native sync failed").strip()
        parts.append(f"native_sync: {err}")

    write_errors = result.get("write_errors")
    if write_errors:
        if isinstance(write_errors, dict):
            we_err = ", ".join(f"{k}: {v}" for k, v in write_errors.items())
        elif isinstance(write_errors, list):
            we_err = ", ".join(str(x) for x in write_errors)
        else:
            we_err = str(write_errors)
        parts.append(f"write_errors: {we_err}")

    gate = result.get("live_release_gate")
    if isinstance(gate, dict) and not gate.get("ok", True):
        gate_errors = [str(e).strip() for e in (gate.get("errors") or []) if str(e).strip()]
        parts.append(f"live_release_gate: {'; '.join(gate_errors) or 'failed'}")

    if parts:
        return "; ".join(parts)

    raw_rc = result.get("rc", result.get("exit_code"))
    if isinstance(raw_rc, int) and not isinstance(raw_rc, bool) and raw_rc != 0:
        return f"exit_code={raw_rc}"
    return "unknown failure"


def _format_local_main_line(result: dict[str, Any]) -> str:
    status = "ok" if result.get("ok") else "failed"
    detail = str(result.get("error") or result.get("reason") or "").strip()
    if not result.get("ok") and not detail:
        detail = _synthesize_local_main_failure_detail(result)
    suffix = f" ({detail})" if detail else ""
    return f"  local_main: [{status}]{suffix}"


def _format_live_release_gate_line(gate: dict[str, Any]) -> str:
    status = "PASS" if gate.get("ok") else "FAIL"
    tag = str(gate.get("latest_release_tag") or "").strip()
    errors = list(gate.get("errors") or [])
    parts = [f"status={status}"]
    if tag:
        parts.append(f"latest_tag={tag}")
    if errors:
        parts.append(f"errors={len(errors)}")
    line = f"  live_gate: [{'ok' if gate.get('ok') else 'fail'}] {' '.join(parts)}"
    if errors:
        line += "\n" + "\n".join(f"    ! {err}" for err in errors)
    return line


def _format_activation_line(info: dict[str, Any]) -> str:
    parts: list[str] = []
    eviction = info.get("shadow_eviction")
    if isinstance(eviction, dict):
        evicted_n = len(eviction.get("evicted") or [])
        deferred_n = len(eviction.get("deferred") or [])
        parts.append(f"shadows_evicted={evicted_n}")
        if deferred_n:
            parts.append(f"shadows_deferred={deferred_n}")
    paths = info.get("activation_receipt_paths")
    if isinstance(paths, dict) and paths:
        parts.append(f"receipts={len(paths)}")
    detail = " ".join(parts) if parts else "noop"
    return f"  activation: [{detail}]"


@contextlib.contextmanager
def _upgrade_stage_progress(stage: str, *, as_json: bool = False) -> Iterator[None]:
    """Emit unbuffered per-stage start/done timing lines (stderr when --json is set)."""
    stream = sys.stderr if as_json else sys.stdout
    t0 = time.monotonic()
    print(f"[upgrade] stage={stage} start", file=stream, flush=True)
    try:
        yield
    except BaseException:
        elapsed = time.monotonic() - t0
        print(f"[upgrade] stage={stage} failed ({elapsed:.2f}s)", file=stream, flush=True)
        raise
    else:
        elapsed = time.monotonic() - t0
        print(f"[upgrade] stage={stage} done ({elapsed:.2f}s)", file=stream, flush=True)


def _emit_local_main_result(
    args: argparse.Namespace,
    result: dict[str, Any],
    *,
    resolved_repo: Path,
    resolved_plugins: Path,
    resolved_home: Path,
    guard: dict[str, Any] | None = None,
) -> int:
    if guard is not None:
        result["monotonic_guard"] = guard
    raw_rc = result.get("rc", result.get("exit_code"))
    if result.get("ok"):
        rc = 0
        if not bool(getattr(args, "dry_run", False)) and "hooks_python_stamp" not in result:
            result["hooks_python_stamp"] = _stamp_installed_plugin_hooks_json(
                plugins_dir=resolved_plugins,
                repo_root=resolved_repo,
                dry_run=False,
            )
    elif isinstance(raw_rc, int) and not isinstance(raw_rc, bool) and raw_rc != 0:
        rc = raw_rc
    else:
        rc = 1
    if getattr(args, "verify_live_release", False) and result.get("ok"):
        dry_run = bool(getattr(args, "dry_run", False))
        with _upgrade_stage_progress("live_release_gate", as_json=bool(getattr(args, "json", False))):
            gate = _run_live_release_gate(
                repo_root=resolved_repo,
                plugins_dir=resolved_plugins,
                home_dir=resolved_home,
                auto_recycle_stale_mcp=not dry_run,
                evict_shadows=not dry_run,
            )
        result["live_release_gate"] = gate
        if not gate.get("ok"):
            result["ok"] = False
            result["rc"] = 1
            rc = 1
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        if guard is not None:
            print(f"  monotonic_guard: [{guard.get('recommended_action', 'chain_local_main')}] {guard.get('reason', '')}")
        print(_format_local_main_line(result))
        if "live_release_gate" in result:
            print(_format_live_release_gate_line(result["live_release_gate"]))
    return rc


def cmd_upgrade(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    if getattr(args, "heal", False):
        incompatible_flags = [
            flag
            for attr, flag in (
                ("check", "--check"),
                ("all_repos", "--all-repos"),
                ("local_main", "--local-main"),
                ("from_github", "--from-github"),
                ("latest", "--latest"),
                ("auto_upgrade", "--auto-upgrade"),
            )
            if getattr(args, attr, False)
        ]
        if incompatible_flags:
            msg = f"--heal cannot be combined with {', '.join(incompatible_flags)}."
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": msg, "errors": [msg]}, indent=2))
            else:
                print(f"[upgrade --heal] ERROR: {msg}", file=sys.stderr)
            return 2

        from fractalpus.upgrade_cells.dirty_install_healer import heal_dirty_install

        resolved_repo = _resolve_repo_root(args)
        resolved_plugins = _resolve_plugins_dir(args)
        resolved_home = _resolve_home_dir(args)
        dry_run = bool(getattr(args, "dry_run", False))
        try:
            with _upgrade_stage_progress("heal_dirty_install", as_json=as_json):
                report = heal_dirty_install(
                    repo_root=resolved_repo,
                    plugins_dir=resolved_plugins,
                    home_dir=resolved_home,
                    dry_run=dry_run,
                )
        except OSError as exc:
            err_msg = f"heal_io_error:{exc}"
            report = {
                "ok": False,
                "dry_run": dry_run,
                "repo_root": str(resolved_repo),
                "plugins_dir": str(resolved_plugins),
                "errors": [err_msg],
                "error": err_msg,
            }

        if report.get("ok") and not dry_run and "hooks_python_stamp" not in report:
            with _upgrade_stage_progress("hooks_python_stamp", as_json=as_json):
                report["hooks_python_stamp"] = _stamp_installed_plugin_hooks_json(
                    plugins_dir=resolved_plugins,
                    repo_root=resolved_repo,
                    dry_run=False,
                )

        if getattr(args, "verify_live_release", False) and report.get("ok"):
            with _upgrade_stage_progress("live_release_gate", as_json=as_json):
                gate = _run_live_release_gate(
                    repo_root=resolved_repo,
                    plugins_dir=resolved_plugins,
                    home_dir=resolved_home,
                    auto_recycle_stale_mcp=False,
                    evict_shadows=not dry_run,
                )
            report["live_release_gate"] = gate
            if not gate.get("ok"):
                report["ok"] = False
                errs = list(report.get("errors") or [])
                errs.append("live_release_gate_failed")
                report["errors"] = errs

        if getattr(args, "json", False):
            print(json.dumps(report, indent=2))
        else:
            status = "OK" if report.get("ok") else "FAIL"
            mode = "dry-run" if report.get("dry_run") else "apply"
            print(f"[upgrade --heal] {status} ({mode})")
            sp = report.get("split_brain") or {}
            print(
                f"  split_brain: conflicts={len(sp.get('conflicts') or [])} "
                f"debris={len(sp.get('debris') or [])} removed={len(sp.get('removed') or [])}"
            )
            mcp = report.get("mcp_processes") or {}
            print(
                f"  mcp_pids   : candidates={len(mcp.get('candidate_pids') or [])} "
                f"recycled={len(mcp.get('recycled_pids') or [])}"
            )
            lf = report.get("lockfile") or {}
            print(
                f"  lockfile   : drifted={bool(lf.get('drifted'))} "
                f"updated={bool(lf.get('updated'))}"
            )
            hk = report.get("hooks") or {}
            print(
                f"  hooks      : needs_repair={bool(hk.get('needs_repair'))} "
                f"repaired={bool(hk.get('repaired'))}"
            )
            sh = report.get("shadow_eviction") or {}
            print(
                f"  shadows    : planned={len(sh.get('planned') or [])} "
                f"evicted={len(sh.get('evicted') or [])} "
                f"skipped_missing={len(sh.get('skipped_missing') or [])} "
                f"deferred={len(sh.get('deferred') or [])}"
            )
            doc = report.get("doctor")
            if isinstance(doc, dict):
                print(
                    f"  doctor     : ok={bool(doc.get('ok'))} "
                    f"status={doc.get('status') or ''}"
                )
            if "live_release_gate" in report:
                print(_format_live_release_gate_line(report["live_release_gate"]))
            for err in report.get("errors") or []:
                print(f"  ! {err}", file=sys.stderr)
        return 0 if report.get("ok") else 1

    if getattr(args, "home_dir", None) and not getattr(args, "heal", False) and (
        not getattr(args, "plugins_dir", None)
        or getattr(args, "rebuild_native", False)
    ):
        msg = "--home-dir is only supported with --heal."
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            print(f"[upgrade] ERROR: {msg}", file=sys.stderr)
        return 2

    if getattr(args, "local_main", False):
        if getattr(args, "check", False):
            msg = "--local-main cannot be combined with --check."
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": msg}, indent=2))
            else:
                print(f"[local-upgrade] ERROR: {msg}", file=sys.stderr)
            return 2
        from fractalpus.commands.cli_cells import upgrade_cell
        from fractalpus.upgrade_cells.activation_receipt import normalize_stage_timings

        t_local_start = time.perf_counter()
        resolved_repo = _resolve_repo_root(args)
        resolved_plugins = _resolve_plugins_dir(args)
        resolved_home = _resolve_home_dir(args)
        local_args = argparse.Namespace(**vars(args))
        local_args.plugins_dir = str(resolved_plugins)
        if getattr(args, "home_dir", None) and not getattr(args, "rebuild_native", False):
            # Prevent local_self_upgrade from auto-rebuilding native binaries into
            # the real user's binary dir when --home-dir overrides the sandbox.
            local_args.skip_native = True
        if as_json:
            with contextlib.redirect_stdout(io.StringIO()), _upgrade_stage_progress("local_main_sync", as_json=as_json):
                result = _run_local_main_sync_upgrade(
                    local_args,
                    upgrade_runner=upgrade_cell.cmd_upgrade,
                    repo_root=resolved_repo,
                    plugins_dir=resolved_plugins,
                    home_dir=resolved_home,
                )
        else:
            with _upgrade_stage_progress("local_main_sync", as_json=as_json):
                result = _run_local_main_sync_upgrade(
                    local_args,
                    upgrade_runner=upgrade_cell.cmd_upgrade,
                    repo_root=resolved_repo,
                    plugins_dir=resolved_plugins,
                    home_dir=resolved_home,
                )
        t_local_total_ms = (time.perf_counter() - t_local_start) * 1000.0
        raw_timings = result.get("stage_timings") if isinstance(result.get("stage_timings"), dict) else {}
        merged_timings = dict(raw_timings)
        merged_timings.setdefault("total_ms", t_local_total_ms)
        normalized_local_timings = normalize_stage_timings(merged_timings)
        result["stage_timings"] = normalized_local_timings
        for key, value in normalized_local_timings.items():
            result[key] = value
        return _emit_local_main_result(
            args,
            result,
            resolved_repo=resolved_repo,
            resolved_plugins=resolved_plugins,
            resolved_home=resolved_home,
        )

    cli = get_cli_module()
    dry_run = bool(getattr(args, "dry_run", False))
    should_refresh = _should_refresh_gh_binaries(args)
    should_awaken = _should_run_day0_awakening(args)
    should_verify_gate = (
        bool(getattr(args, "verify_live_release", False))
        and not getattr(args, "check", False)
    )
    if not should_refresh and not should_awaken and not should_verify_gate:
        return int(cli.cmd_upgrade(args))

    t_upgrade_start = time.perf_counter()
    stage_timings_raw: dict[str, float] = {
        "download_ms": 0.0,
        "wheel_install_ms": 0.0,
        "plugin_sync_ms": 0.0,
        "canary_ms": 0.0,
    }
    repo_dir = _resolve_repo_root(args)
    plugins_dir = _resolve_plugins_dir(args)
    resolved_home = _resolve_home_dir(args)
    effective_args = args
    target_ref = str(getattr(args, "ref", None) or "main").strip() or "main"
    resolved_latest_sha: str | None = None
    no_deps_fast_path: bool = False
    if should_refresh:
        from fractalpus.upgrade_cells.local_main_sync import (
            should_use_no_deps_wheel_install,
        )

        use_no_deps, _dep_hash = should_use_no_deps_wheel_install(repo_dir)
        no_deps_fast_path = bool(use_no_deps)

    if should_refresh and bool(getattr(args, "latest", False)):
        t_dl_start = time.perf_counter()
        fetch_rel_fn = getattr(cli, "_fetch_latest_github_release", None)
        if not callable(fetch_rel_fn):
            from fractalpus.commands.cli_cells._upgrade_github_helpers import (
                _fetch_latest_github_release as fetch_rel_fn,
            )
        try:
            with _upgrade_stage_progress("resolve_latest_release", as_json=as_json):
                release = fetch_rel_fn()
            latest_tag = str(release.get("tag_name") or "").strip() if isinstance(release, dict) else ""
            if not latest_tag:
                raise RuntimeError("GitHub latest release response missing tag_name")
        except Exception as exc:
            msg = f"failed to resolve latest release: {exc}"
            if as_json:
                print(json.dumps({"ok": False, "error": msg}, indent=2))
            else:
                print(f"error: {msg}", file=sys.stderr)
            return 1
        stage_timings_raw["download_ms"] += (time.perf_counter() - t_dl_start) * 1000.0
        target_ref = latest_tag
        if isinstance(release, dict):
            for sha_key in ("commit_sha", "sha"):
                cand_sha = str(release.get(sha_key) or "").strip()
                if _is_valid_commit_sha(cand_sha):
                    resolved_latest_sha = cand_sha
                    break
        effective_args = argparse.Namespace(**vars(args))
        effective_args.ref = latest_tag
        effective_args.from_github = True
        effective_args.latest = False

    if (
        should_refresh
        and not (repo_dir / ".git").exists()
        and not bool(getattr(effective_args, "exact_tag", False))
        and not resolved_latest_sha
    ):
        resolve_ref_fn = getattr(cli, "_resolve_github_ref", None)
        if callable(resolve_ref_fn):
            repo_slug = str(
                getattr(effective_args, "github_repo", None)
                or getattr(cli, "DEFAULT_GITHUB_REPO", "josh-p-dev/Fractalpus")
            ).strip()
            try:
                ref_info = resolve_ref_fn(repo_slug, target_ref)
                if isinstance(ref_info, dict) and ref_info.get("ok"):
                    cand_sha = str(ref_info.get("commit_sha") or "").strip()
                    if _is_valid_commit_sha(cand_sha):
                        resolved_latest_sha = cand_sha
            except Exception:
                pass

    eff_json = bool(getattr(effective_args, "json", False))
    guard: dict[str, Any] | None = None
    if should_refresh and _should_check_monotonic_guard(effective_args, repo_dir, plugins_dir):
        with _upgrade_stage_progress("monotonic_guard", as_json=eff_json):
            guard = _run_monotonic_guard(
                repo_root=repo_dir,
                plugins_dir=plugins_dir,
                target_ref=target_ref,
                exact_tag=bool(getattr(effective_args, "exact_tag", False)),
                target_sha=resolved_latest_sha,
            )
        is_downgrade_blocked = False
        if not guard.get("allow_github_overwrite", True) and guard.get("recommended_action") == "chain_local_main":
            activated_sha = str(guard.get("activated_commit_sha") or "").strip()
            if _is_local_head_at_or_ahead(repo_dir, activated_sha):
                from fractalpus.commands.cli_cells import upgrade_cell

                local_main_args = argparse.Namespace(**vars(effective_args))
                local_main_args.local_main = True
                local_main_args.from_github = False
                local_main_args.auto_upgrade = False
                local_main_args.latest = False
                local_main_args.check = False
                lm_json = bool(getattr(local_main_args, "json", False))
                if lm_json:
                    with contextlib.redirect_stdout(io.StringIO()), _upgrade_stage_progress("local_main_sync", as_json=lm_json):
                        result = _run_local_main_sync_upgrade(
                            local_main_args,
                            upgrade_runner=upgrade_cell.cmd_upgrade,
                            repo_root=repo_dir,
                            plugins_dir=plugins_dir,
                            home_dir=resolved_home,
                        )
                else:
                    with _upgrade_stage_progress("local_main_sync", as_json=lm_json):
                        result = _run_local_main_sync_upgrade(
                            local_main_args,
                            upgrade_runner=upgrade_cell.cmd_upgrade,
                            repo_root=repo_dir,
                            plugins_dir=plugins_dir,
                            home_dir=resolved_home,
                        )
                return _emit_local_main_result(
                    local_main_args,
                    result,
                    resolved_repo=repo_dir,
                    resolved_plugins=plugins_dir,
                    resolved_home=resolved_home,
                    guard=guard,
                )
            is_downgrade_blocked = True
            guard = dict(guard)
            guard["recommended_action"] = "metadata_sync_only"
            guard["reason"] = (
                f"Blocked downgrade: local HEAD is older than or cannot be verified against "
                f"activated commit {activated_sha or '<missing>'}; metadata sync only."
            )

        force_equal_sha = (
            guard.get("recommended_action") == "metadata_sync_only"
            and bool(getattr(effective_args, "force", False))
            and not is_downgrade_blocked
        )
        if (
            not guard.get("allow_github_overwrite", True)
            and guard.get("recommended_action") == "metadata_sync_only"
            and not force_equal_sha
        ):
            sync_result: dict[str, Any] = {
                "ok": True,
                "rc": 0,
                "status": "metadata_sync_only",
                "changed": False,
                "monotonic_guard": guard,
            }
            rc = 0
            if should_verify_gate:
                with _upgrade_stage_progress("live_release_gate", as_json=eff_json):
                    gate = _run_live_release_gate(
                        repo_root=repo_dir,
                        plugins_dir=plugins_dir,
                        home_dir=resolved_home,
                        auto_recycle_stale_mcp=not dry_run,
                        evict_shadows=not dry_run,
                    )
                sync_result["live_release_gate"] = gate
                if not gate.get("ok"):
                    sync_result["ok"] = False
                    sync_result["rc"] = 1
                    rc = 1
            if getattr(effective_args, "json", False):
                print(json.dumps(sync_result, indent=2))
            else:
                print(f"  monotonic_guard: [metadata_sync_only] {guard.get('reason', '')}")
                if "live_release_gate" in sync_result:
                    print(_format_live_release_gate_line(sync_result["live_release_gate"]))
            return rc

        if not guard.get("allow_github_overwrite", True) and not force_equal_sha:
            action = str(guard.get("recommended_action") or "block_unverified")
            reason = str(guard.get("reason") or "blocked by monotonic guard")
            blocked_result: dict[str, Any] = {
                "ok": False,
                "rc": 1,
                "status": action,
                "changed": False,
                "monotonic_guard": guard,
                "reason": reason,
            }
            if getattr(effective_args, "json", False):
                print(json.dumps(blocked_result, indent=2))
            else:
                print(f"error: monotonic_guard [{action}] {reason}", file=sys.stderr)
            return 1

    if eff_json:
        from fractalpus.upgrade_cells.activation_receipt import normalize_stage_timings

        buf = io.StringIO()
        t_wheel_start = time.perf_counter()
        with contextlib.redirect_stdout(buf), _upgrade_stage_progress("cli_upgrade", as_json=eff_json):
            if should_refresh:
                with _legacy_installer_eviction_context(plugins_dir):
                    rc = int(cli.cmd_upgrade(effective_args))
            else:
                rc = int(cli.cmd_upgrade(effective_args))
        stage_timings_raw["wheel_install_ms"] += (time.perf_counter() - t_wheel_start) * 1000.0
        raw_out = buf.getvalue()
        if rc != 0:
            sys.stdout.write(raw_out)
            return rc
        try:
            payload = json.loads(raw_out)
        except (ValueError, json.JSONDecodeError):
            sys.stdout.write(raw_out)
            if should_verify_gate:
                with _upgrade_stage_progress("live_release_gate", as_json=eff_json):
                    gate = _run_live_release_gate(
                        repo_root=repo_dir,
                        plugins_dir=plugins_dir,
                        home_dir=resolved_home,
                        auto_recycle_stale_mcp=not dry_run,
                        evict_shadows=not dry_run,
                    )
                if not gate.get("ok"):
                    return 1
            return rc
        if not isinstance(payload, dict):
            sys.stdout.write(raw_out)
            if should_verify_gate:
                with _upgrade_stage_progress("live_release_gate", as_json=eff_json):
                    gate = _run_live_release_gate(
                        repo_root=repo_dir,
                        plugins_dir=plugins_dir,
                        home_dir=resolved_home,
                        auto_recycle_stale_mcp=not dry_run,
                        evict_shadows=not dry_run,
                    )
                if not gate.get("ok"):
                    return 1
            return rc
        if should_refresh:
            payload["no_deps_fast_path"] = no_deps_fast_path
            t_sync_start = time.perf_counter()
            with _upgrade_stage_progress("gh_binaries_refresh", as_json=eff_json):
                gh_info = _refresh_gh_binaries(args=effective_args, payload=payload, cli=cli)
            payload.update(gh_info)
            with _upgrade_stage_progress("native_binaries_refresh", as_json=eff_json):
                native_info = _refresh_native_blood_binaries(args=effective_args, payload=payload, cli=cli)
            payload.update(native_info)
            should_finalize_activation = (
                bool(getattr(effective_args, "plugins_dir", None))
                or bool(getattr(effective_args, "verify_live_release", False))
                or bool(payload.get("plugin_refresh"))
            )
            stage_timings_raw["plugin_sync_ms"] += (time.perf_counter() - t_sync_start) * 1000.0
            if should_finalize_activation:
                t_finalize_start = time.perf_counter()
                resolved_remote_sha = str(resolved_latest_sha or "").strip()
                with _upgrade_stage_progress("finalize_activation", as_json=eff_json):
                    activation_info = _finalize_github_activation(
                        repo_root=repo_dir,
                        plugins_dir=plugins_dir,
                        home_dir=resolved_home,
                        target_ref=target_ref,
                        payload=payload,
                        cli=cli,
                        resolved_remote_sha=resolved_remote_sha,
                        native_info=native_info,
                        stage_timings={
                            **stage_timings_raw,
                            "total_ms": (time.perf_counter() - t_upgrade_start) * 1000.0,
                        },
                    )
                stage_timings_raw["plugin_sync_ms"] += (time.perf_counter() - t_finalize_start) * 1000.0
                for key, value in activation_info.items():
                    if key not in payload:
                        payload[key] = value
                if activation_info.get("shadow_eviction_failed") or activation_info.get("ok") is False:
                    payload["ok"] = False
                    payload["shadow_eviction_failed"] = True
                    rc = 1
        if should_awaken:
            with _upgrade_stage_progress("day0_awakening", as_json=eff_json):
                payload["day0_awakening"] = _run_day0_awakening(args=effective_args, payload=payload)
        if should_verify_gate:
            t_canary_start = time.perf_counter()
            with _upgrade_stage_progress("live_release_gate", as_json=eff_json):
                gate = _run_live_release_gate(
                    repo_root=repo_dir,
                    plugins_dir=plugins_dir,
                    home_dir=resolved_home,
                    auto_recycle_stale_mcp=not dry_run,
                    evict_shadows=not dry_run,
                )
            stage_timings_raw["canary_ms"] += (time.perf_counter() - t_canary_start) * 1000.0
            payload["live_release_gate"] = gate
            if not gate.get("ok"):
                payload["ok"] = False
                rc = 1
        stage_timings_raw["total_ms"] = (time.perf_counter() - t_upgrade_start) * 1000.0
        normalized_timings = normalize_stage_timings(stage_timings_raw)
        payload["stage_timings"] = normalized_timings
        for key, value in normalized_timings.items():
            payload[key] = value
        print(json.dumps(payload, indent=2))
        return rc

    with _upgrade_stage_progress("cli_upgrade", as_json=eff_json):
        if should_refresh:
            with _legacy_installer_eviction_context(plugins_dir):
                rc = int(cli.cmd_upgrade(effective_args))
        else:
            rc = int(cli.cmd_upgrade(effective_args))
    if rc == 0:
        if should_refresh:
            with _upgrade_stage_progress("gh_binaries_refresh", as_json=eff_json):
                gh_info = _refresh_gh_binaries(args=effective_args, payload=None, cli=cli)
            print(_format_gh_refresh_line(gh_info))
            with _upgrade_stage_progress("native_binaries_refresh", as_json=eff_json):
                native_info = _refresh_native_blood_binaries(args=effective_args, payload=None, cli=cli)
            print(_format_native_refresh_line(native_info))
            should_finalize_activation = (
                bool(getattr(effective_args, "plugins_dir", None))
                or bool(getattr(effective_args, "verify_live_release", False))
                or (plugins_dir / "fractalpus").is_dir()
            )
            if should_finalize_activation:
                resolved_remote_sha = str(resolved_latest_sha or "").strip()
                with _upgrade_stage_progress("finalize_activation", as_json=eff_json):
                    activation_info = _finalize_github_activation(
                        repo_root=repo_dir,
                        plugins_dir=plugins_dir,
                        home_dir=resolved_home,
                        target_ref=target_ref,
                        payload=None,
                        cli=cli,
                        resolved_remote_sha=resolved_remote_sha,
                        native_info=native_info,
                    )
                if activation_info:
                    print(_format_activation_line(activation_info))
                    if activation_info.get("shadow_eviction_failed") or activation_info.get("ok") is False:
                        rc = 1
        if should_awaken:
            with _upgrade_stage_progress("day0_awakening", as_json=eff_json):
                day0_info = _run_day0_awakening(args=effective_args, payload=None)
            print(_format_day0_line(day0_info))
        if should_verify_gate:
            with _upgrade_stage_progress("live_release_gate", as_json=eff_json):
                gate = _run_live_release_gate(
                    repo_root=repo_dir,
                    plugins_dir=plugins_dir,
                    home_dir=resolved_home,
                    auto_recycle_stale_mcp=not dry_run,
                    evict_shadows=not dry_run,
                )
            print(_format_live_release_gate_line(gate))
            if not gate.get("ok"):
                rc = 1
    return rc


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_upgrade = subparsers.add_parser(
        "upgrade",
        help="Refresh plugin install and run idempotent .ops/ and AGENTS.md migrations.",
    )

    g_source = p_upgrade.add_argument_group("Source & Channel")
    g_source.add_argument("--repo", help="Repository directory to upgrade (defaults to cwd).")
    g_source.add_argument("--all-repos", action="store_true", help="Upgrade all repositories registered in the fleet registry.")
    g_source.add_argument(
        "--from-github",
        action="store_true",
        help="Fetch and install the latest wheel/source from GitHub, refresh plugin install, write lockfile, and run doctor.",
    )
    g_source.add_argument(
        "--auto-upgrade",
        action="store_true",
        help="Non-interactive downstream pull alias for --from-github.",
    )
    g_source.add_argument(
        "--ref",
        default="main",
        help="Git branch, tag, or commit SHA to install with --from-github (default: main).",
    )
    g_source.add_argument(
        "--local-main",
        action="store_true",
        help="Run canary-shielded local self-upgrade directly from a verified local main checkout.",
    )
    g_source.add_argument(
        "--repo-root",
        default=None,
        help="Local repository checkout root for --local-main (defaults to --repo or cwd).",
    )
    g_source.add_argument(
        "--latest",
        action="store_true",
        help="Resolve the latest GitHub Release tag dynamically and upgrade to it (refuses silent downgrades unless --allow-downgrade is passed).",
    )
    g_source.add_argument(
        "--exact-tag",
        action="store_true",
        help="Allow explicit downgrade/pin to an exact older git tag, overriding the monotonic anti-downgrade guard.",
    )
    g_source.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="Allow `upgrade --latest` to install a release older than the currently installed version.",
    )
    g_source.add_argument("--plugins-dir", help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
    g_source.add_argument(
        "--home-dir",
        default=None,
        help="Home directory override for --heal (defaults to current user home).",
    )

    g_safety = p_upgrade.add_argument_group("Safety & Verification")
    g_safety.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files or plugin install.")
    g_safety.add_argument(
        "--force",
        action="store_true",
        help="Force pip reinstall (--force-reinstall --no-deps) during --from-github even if commit SHA is unchanged.",
    )
    g_safety.add_argument(
        "--verify-live-release",
        action="store_true",
        help="Run the fail-closed live release activation gate after upgrade.",
    )
    g_safety.add_argument("--migrate-legacy", action="store_true", help="Merge missing keys from .ops/ORG_CONFIG.json and archive it.")

    g_diag = p_upgrade.add_argument_group("Diagnostics & Rollback")
    g_diag.add_argument(
        "--check",
        action="store_true",
        help="Read-only check comparing installed version against the latest GitHub Release.",
    )
    g_diag.add_argument(
        "--heal",
        action=_HealFlagAction,
        default=False,
        help="Self-heal dirty installs (split-brain site-packages, stale MCP PIDs, lockfile, hooks.json, shadow plugins).",
    )

    g_components = p_upgrade.add_argument_group("Components")
    g_components.add_argument(
        "--mode",
        choices=("link", "junction", "symlink", "copy"),
        default=None,
        help="Plugin install mode when installing/refreshing (default: link, or copy for wheel _plugin_root).",
    )
    g_components.add_argument(
        "--skip-gh-binaries",
        action="store_true",
        help="Skip auto-refreshing Windows Ghost Hands binaries (ghost-hands-cli.exe/ghost-handsd.exe) after a GitHub upgrade.",
    )
    g_components.add_argument(
        "--skip-native-binaries",
        action="store_true",
        help="Skip auto-refreshing unified native Blood binary (fractalpus-native) after a GitHub upgrade.",
    )
    g_components.add_argument(
        "--skip-wheel",
        action="store_true",
        help="Skip building/installing the local Python wheel during --local-main.",
    )
    g_components.add_argument(
        "--skip-native",
        action="store_true",
        help="Skip rebuilding/staging unified native Blood binary during --local-main.",
    )
    g_components.add_argument(
        "--rebuild-native",
        action="store_true",
        help="Force rebuilding and staging unified native Blood binary during --local-main.",
    )

    g_noninteractive = p_upgrade.add_argument_group("Non-Interactive")
    g_noninteractive.add_argument(
        "-y",
        "--yes",
        action="store_true",
        default=False,
        help="Non-interactive mode: never block on stdin; defer consent onboarding marker for first live session.",
    )
    g_noninteractive.add_argument(
        "--non-interactive",
        dest="non_interactive",
        action="store_true",
        default=False,
        help="Run non-interactively without prompting for consent; write pending marker instead.",
    )
    g_noninteractive.add_argument(
        "--no-consent",
        dest="no_consent",
        action="store_true",
        default=False,
        help="Skip interactive consent switchboard prompt during upgrade.",
    )
    g_noninteractive.add_argument("--json", action="store_true", help="Output JSON.")

    p_upgrade.set_defaults(func=cmd_upgrade)
    return p_upgrade


def register_verify_live_release_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_verify = subparsers.add_parser(
        "verify-live-release",
        help="Verify live release activation across all local Pythons, plugin.json, native binary, and MCP PIDs.",
    )
    p_verify.add_argument("--repo", help="Repository directory to verify (defaults to cwd).")
    p_verify.add_argument("--repo-root", default=None, help="Repository checkout root (overrides --repo).")
    p_verify.add_argument("--plugins-dir", default=None, help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
    p_verify.add_argument("--home-dir", default=None, help="Home directory containing .local/bin/fractalpus-native.")
    p_verify.add_argument("--no-recycle-mcp", action="store_true", help="Report stale MCP server PIDs without recycling them.")
    p_verify.add_argument("--no-evict-shadows", action="store_true", help="Skip shadow plugin directory eviction.")
    p_verify.add_argument("--json", action="store_true", help="Output JSON.")
    p_verify.set_defaults(func=cmd_verify_live_release)
    return p_verify


@register_command(
    name="verify-live-release",
    help="Verify live release activation across all local Pythons, plugin.json, native binary, and MCP PIDs.",
    register_parser=register_verify_live_release_parser,
    group="core",
)
def cmd_verify_live_release(args: argparse.Namespace) -> int:
    """Run the fail-closed live release activation gate."""
    result = _run_live_release_gate(
        repo_root=_resolve_repo_root(args),
        plugins_dir=_resolve_plugins_dir(args),
        home_dir=_resolve_home_dir(args),
        auto_recycle_stale_mcp=not bool(getattr(args, "no_recycle_mcp", False)),
        evict_shadows=not bool(getattr(args, "no_evict_shadows", False)),
    )
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        print(_format_live_release_gate_line(result))
    return 0 if result.get("ok") else 1


COMMAND_SPEC = CommandSpec(
    name="upgrade",
    help="Refresh plugin install and run idempotent .ops/ and AGENTS.md migrations.",
    register_parser=register_parser,
    handler=cmd_upgrade,
    group="core",
)
