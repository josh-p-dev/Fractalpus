"""Cellular CLI command: ``fractalpus upgrade``."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module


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


def cmd_upgrade(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    should_refresh = _should_refresh_cul_binaries(args)
    if not should_refresh:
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
        cul_info = _refresh_cul_binaries(args=args, payload=payload, cli=cli)
        payload.update(cul_info)
        print(json.dumps(payload, indent=2))
        return rc

    rc = int(cli.cmd_upgrade(args))
    if rc == 0:
        cul_info = _refresh_cul_binaries(args=args, payload=None, cli=cli)
        print(_format_cul_refresh_line(cul_info))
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
