"""Cellular CLI command: ``fractalpus upgrade``."""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import io
import json
import os
import re
import sys
import urllib.error
from pathlib import Path
from typing import Any, Iterator

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module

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


def _is_auto_upgrade_hook_enabled(*args: Any, **kwargs: Any) -> Any:
    return get_cli_module()._is_auto_upgrade_hook_enabled(*args, **kwargs)


def _resolve_cul_target_tag(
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


def _refresh_cul_binaries(
    *,
    args: argparse.Namespace,
    payload: dict[str, Any] | None,
    cli: Any,
) -> dict[str, Any]:
    """Best-effort refresh of Windows Ghost Hands binaries after a GitHub upgrade.

    Never raises or aborts a completed wheel/plugin upgrade.
    """
    if getattr(args, "skip_cul_binaries", False):
        return {"cul_binaries_refresh": "skipped_flag"}

    from fractalpus.cul import binary_installer

    support = binary_installer.resolve_platform_support()
    if not support.get("supported"):
        return {
            "cul_binaries_refresh": "skipped_non_windows",
            "cul_binaries_reason": str(support.get("reason") or "unsupported platform"),
        }

    target_tag = _resolve_cul_target_tag(
        ref=getattr(args, "ref", None),
        payload=payload,
        cli=cli,
        binary_installer=binary_installer,
    )
    try:
        result = binary_installer.install_ghost_hands_binaries(
            version=target_tag,
            force=True,
        )
    except Exception as exc:
        return {
            "cul_binaries_refresh": "warn_offline_fallback",
            "cul_binaries_tag": target_tag,
            "cul_binaries_warning": str(exc),
        }

    if not isinstance(result, dict):
        return {
            "cul_binaries_refresh": "warn_offline_fallback",
            "cul_binaries_tag": target_tag,
            "cul_binaries_warning": "binary installer returned non-mapping result",
        }
    if result.get("supported") is False or result.get("status") == "unsupported_platform":
        return {
            "cul_binaries_refresh": "skipped_non_windows",
            "cul_binaries_reason": str(result.get("reason") or "unsupported platform"),
        }
    if not result.get("ok"):
        return {
            "cul_binaries_refresh": "warn_offline_fallback",
            "cul_binaries_tag": target_tag,
            "cul_binaries_warning": str(result.get("error") or result.get("status") or "install failed"),
        }

    return {
        "cul_binaries_refresh": "refreshed",
        "cul_binaries_tag": str(result.get("tag") or target_tag),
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
    try:
        from fractalpus.cul import binary_installer

        resolved = _resolve_cul_target_tag(
            ref=ref,
            payload=payload,
            cli=cli,
            binary_installer=binary_installer,
        )
        if isinstance(resolved, str) and resolved.strip() and resolved.strip() != "latest":
            match = _SEMVER_RE.match(resolved.strip())
            if match:
                version = match.group(1)
                return (f"v{version}", version)
    except Exception:
        pass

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
    return {
        "native_binaries_refresh": "refreshed",
        "native_binaries_tag": target_tag,
        "native_binaries_path": str(binary_path or ""),
    }


def _format_native_refresh_line(info: dict[str, Any]) -> str:
    status = str(info.get("native_binaries_refresh") or "")
    tag = str(info.get("native_binaries_tag") or "").strip()
    detail = str(info.get("native_binaries_warning") or info.get("native_binaries_path") or "").strip()
    suffix = f" {tag}" if tag else ""
    if detail:
        suffix = f"{suffix} ({detail})" if suffix else f" {detail}"
    return f"  native_bin: [{status}]{suffix}"


def _should_refresh_cul_binaries(args: argparse.Namespace) -> bool:
    """Return True when ``args`` represents a live GitHub/release upgrade invocation."""
    if getattr(args, "dry_run", False) or getattr(args, "check", False):
        return False
    return bool(
        getattr(args, "from_github", False)
        or getattr(args, "auto_upgrade", False)
        or getattr(args, "latest", False)
    )


def _format_cul_refresh_line(info: dict[str, Any]) -> str:
    status = str(info.get("cul_binaries_refresh") or "")
    tag = str(info.get("cul_binaries_tag") or "").strip()
    detail = str(info.get("cul_binaries_warning") or info.get("cul_binaries_reason") or "").strip()
    suffix = f" {tag}" if tag else ""
    if detail:
        suffix = f"{suffix} ({detail})" if suffix else f" {detail}"
    return f"  cul_bin  : [{status}]{suffix}"


def _should_run_day0_awakening(args: argparse.Namespace) -> bool:
    """Return True when ``args`` should run idempotent Day-0 awakening."""
    return not (
        _DEFER_DAY0_AWAKENING.get()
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


def cmd_upgrade(args: argparse.Namespace) -> int:
    if getattr(args, "local_main", False):
        if getattr(args, "check", False):
            msg = "--local-main cannot be combined with --check."
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": msg}, indent=2))
            else:
                print(f"[local-upgrade] ERROR: {msg}", file=sys.stderr)
            return 2
        from fractalpus.local_self_upgrade import run_local_self_upgrade_cli

        return int(run_local_self_upgrade_cli(args))

    cli = get_cli_module()
    should_refresh = _should_refresh_cul_binaries(args)
    should_awaken = _should_run_day0_awakening(args)
    if not should_refresh and not should_awaken:
        return int(cli.cmd_upgrade(args))

    if getattr(args, "json", False):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = int(cli.cmd_upgrade(args))
        raw_out = buf.getvalue()
        if rc != 0:
            sys.stdout.write(raw_out)
            return rc
        try:
            payload = json.loads(raw_out)
        except (ValueError, json.JSONDecodeError):
            sys.stdout.write(raw_out)
            return rc
        if not isinstance(payload, dict):
            sys.stdout.write(raw_out)
            return rc
        if should_refresh:
            cul_info = _refresh_cul_binaries(args=args, payload=payload, cli=cli)
            payload.update(cul_info)
            native_info = _refresh_native_blood_binaries(args=args, payload=payload, cli=cli)
            payload.update(native_info)
        if should_awaken:
            payload["day0_awakening"] = _run_day0_awakening(args=args, payload=payload)
        print(json.dumps(payload, indent=2))
        return rc

    rc = int(cli.cmd_upgrade(args))
    if rc == 0:
        if should_refresh:
            cul_info = _refresh_cul_binaries(args=args, payload=None, cli=cli)
            print(_format_cul_refresh_line(cul_info))
            native_info = _refresh_native_blood_binaries(args=args, payload=None, cli=cli)
            print(_format_native_refresh_line(native_info))
        if should_awaken:
            day0_info = _run_day0_awakening(args=args, payload=None)
            print(_format_day0_line(day0_info))
    return rc


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_upgrade = subparsers.add_parser(
        "upgrade",
        help="Refresh plugin install and run idempotent .ops/ and AGENTS.md migrations.",
    )
    p_upgrade.add_argument("--repo", help="Repository directory to upgrade (defaults to cwd).")
    p_upgrade.add_argument("--all-repos", action="store_true", help="Upgrade all repositories registered in the fleet registry.")
    p_upgrade.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files or plugin install.")
    p_upgrade.add_argument("--migrate-legacy", action="store_true", help="Merge missing keys from .ops/ORG_CONFIG.json and archive it.")
    p_upgrade.add_argument("--plugins-dir", help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
    p_upgrade.add_argument(
        "--from-github",
        action="store_true",
        help="Fetch and install the latest wheel/source from GitHub, refresh plugin install, write lockfile, and run doctor.",
    )
    p_upgrade.add_argument(
        "--auto-upgrade",
        action="store_true",
        help="Non-interactive downstream pull alias for --from-github.",
    )
    p_upgrade.add_argument(
        "--ref",
        default="main",
        help="Git branch, tag, or commit SHA to install with --from-github (default: main).",
    )
    p_upgrade.add_argument(
        "--mode",
        choices=("link", "junction", "symlink", "copy"),
        default=None,
        help="Plugin install mode when installing/refreshing (default: link, or copy for wheel _plugin_root).",
    )
    p_upgrade.add_argument(
        "--force",
        action="store_true",
        help="Force pip reinstall (--force-reinstall --no-deps) during --from-github even if commit SHA is unchanged.",
    )
    p_upgrade.add_argument(
        "--check",
        action="store_true",
        help="Read-only check comparing installed version against the latest GitHub Release.",
    )
    p_upgrade.add_argument(
        "--latest",
        action="store_true",
        help="Resolve the latest GitHub Release tag dynamically and upgrade to it (refuses silent downgrades unless --allow-downgrade is passed).",
    )
    p_upgrade.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="Allow `upgrade --latest` to install a release older than the currently installed version.",
    )
    p_upgrade.add_argument(
        "--skip-cul-binaries",
        action="store_true",
        help="Skip auto-refreshing Windows Ghost Hands binaries (cul_cli.exe/culd.exe) after a GitHub upgrade.",
    )
    p_upgrade.add_argument(
        "--skip-native-binaries",
        action="store_true",
        help="Skip auto-refreshing unified native Blood binary (fractalpus-native) after a GitHub upgrade.",
    )
    p_upgrade.add_argument(
        "--local-main",
        action="store_true",
        help="Run canary-shielded local self-upgrade directly from a verified local main checkout.",
    )
    p_upgrade.add_argument(
        "--repo-root",
        default=None,
        help="Local repository checkout root for --local-main (defaults to --repo or cwd).",
    )
    p_upgrade.add_argument(
        "--skip-native",
        action="store_true",
        help="Skip rebuilding/staging unified native Blood binary during --local-main.",
    )
    p_upgrade.add_argument(
        "--rebuild-native",
        action="store_true",
        help="Force rebuilding and staging unified native Blood binary during --local-main.",
    )
    p_upgrade.add_argument("--json", action="store_true", help="Output JSON.")
    p_upgrade.set_defaults(func=cmd_upgrade)
    return p_upgrade


COMMAND_SPEC = CommandSpec(
    name="upgrade",
    help="Refresh plugin install and run idempotent .ops/ and AGENTS.md migrations.",
    register_parser=register_parser,
    handler=cmd_upgrade,
    group="core",
)
