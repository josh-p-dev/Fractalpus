"""Cellular CLI command: ``fractalpus doctor``."""

from __future__ import annotations

import argparse
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module
from fractalpus.commands.cli_cells.doctor_checks_cell import (
    _run_doctor_checks as _cell_run_doctor_checks,
    _run_tool_version as _cell_run_tool_version,
)


def _run_tool_version(*args: Any, **kwargs: Any) -> Any:
    cli = get_cli_module()
    fn = getattr(cli, "_run_tool_version", _cell_run_tool_version)
    return fn(*args, **kwargs)


def _run_doctor_checks(*args: Any, **kwargs: Any) -> Any:
    cli = get_cli_module()
    fn = getattr(cli, "_run_doctor_checks", _cell_run_doctor_checks)
    return fn(*args, **kwargs)


_LEGACY_TO_V2_OVERLAP: dict[str, tuple[str, ...]] = {
    "plugin_conflicts": ("plugin.legacy_conflicts",),
    "hooks_json": ("hooks.registration",),
    "config_contradictions": ("config.banned_models",),
    "repo_toolchains": ("prereq.toolchains",),
    ".ops/MISSION.json": ("ops.state_files",),
    ".ops/CURRENT.md": ("ops.state_files",),
}


def cmd_doctor(args: argparse.Namespace) -> int:
    import json
    from pathlib import Path

    from fractalpus import doctor as doctor_mod

    repo_dir = Path(args.repo).expanduser().resolve() if getattr(args, "repo", None) else Path.cwd().resolve()
    plugins_dir = Path(args.plugins_dir).expanduser().resolve() if getattr(args, "plugins_dir", None) else None
    strict_mode = bool(getattr(args, "strict", False))
    if bool(getattr(args, "dry_run", False)):
        report = doctor_mod.run_doctor(
            repo_dir,
            fix=bool(getattr(args, "fix", False)),
            dry_run=True,
            strict=strict_mode,
            plugins_dir=plugins_dir,
        )
        out_path = getattr(args, "out", "") or ""
        text = json.dumps(report, indent=2) if getattr(args, "json", False) else doctor_mod.format_human(report)
        if out_path:
            Path(out_path).write_text(text + "\n", encoding="utf-8", newline="\n")
        else:
            print(text)
        return int(report.get("exit_code", 0))

    cli = get_cli_module()
    resolved_plugins_dir = plugins_dir if plugins_dir is not None else cli._default_plugins_parent_dir()
    fix_mode = bool(getattr(args, "fix", False))
    if not fix_mode:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_v3 = pool.submit(
                doctor_mod.run_doctor,
                repo_dir,
                fix=False,
                dry_run=False,
                strict=strict_mode,
                plugins_dir=resolved_plugins_dir,
            )
            f_leg = pool.submit(
                cli._run_doctor_checks,
                repo_dir=repo_dir,
                plugins_dir=resolved_plugins_dir,
            )
            v3_report = f_v3.result()
            result = f_leg.result()
    else:
        if resolved_plugins_dir.is_dir():
            from fractalpus.plugin_recovery import evict_shadow_plugin_dirs

            evict_shadow_plugin_dirs(resolved_plugins_dir)
        v3_report = doctor_mod.run_doctor(
            repo_dir,
            fix=True,
            dry_run=False,
            strict=strict_mode,
            plugins_dir=resolved_plugins_dir,
        )
        result = cli._run_doctor_checks(repo_dir=repo_dir, plugins_dir=resolved_plugins_dir)
    checks = list(result.get("checks") or [])
    existing_names = {c.get("name") for c in checks if isinstance(c, dict)}
    suppressed_v2: set[str] = set()
    for legacy_name, v2_ids in _LEGACY_TO_V2_OVERLAP.items():
        if legacy_name in existing_names:
            suppressed_v2.update(v2_ids)
    for v3c in v3_report.get("checks") or []:
        cid = str(v3c.get("id") or "")
        if not cid or cid in existing_names or cid in suppressed_v2:
            continue
        raw_st = str(v3c.get("status") or "ok").lower()
        mapped_status = {
            "ok": "PASS",
            "fixed": "PASS",
            "warn": "WARN",
            "error": "FAIL",
            "confirm_required": "WARN",
        }.get(raw_st, "WARN")
        checks.append(
            {
                "name": cid,
                "status": mapped_status,
                "detail": str(v3c.get("symptom") or v3c.get("message") or ""),
            }
        )
    result["checks"] = checks
    has_fail = any(str(c.get("status", "")).upper() == "FAIL" for c in checks if isinstance(c, dict))
    has_warn = any(str(c.get("status", "")).upper() == "WARN" for c in checks if isinstance(c, dict))
    result["ok"] = (not has_fail) and (not (strict_mode and has_warn))
    out_path = getattr(args, "out", "") or ""
    if getattr(args, "json", False):
        text = json.dumps(result, indent=2)
    else:
        lines = [
            f"[{str(c.get('status', 'INFO')).upper():4s}] {str(c.get('name', '')):22s} - {str(c.get('detail', ''))}"
            for c in checks
            if isinstance(c, dict)
        ]
        lines.append(f"Result: {'OK' if result['ok'] else 'FAIL'}")
        text = "\n".join(lines)
    if out_path:
        Path(out_path).write_text(text + "\n", encoding="utf-8", newline="\n")
    else:
        print(text)
    return 0 if result["ok"] else 1


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_doctor = subparsers.add_parser(
        "doctor",
        help="Validate config, git, gh CLI, hooks, repo state, and advisory vitals.",
    )
    p_doctor.add_argument("--repo", help="Repository directory to check.")
    p_doctor.add_argument("--plugins-dir", help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
    p_doctor.add_argument("--fix", action="store_true", help="Auto-fix lockfile version drift and orphaned staging dirs.")
    p_doctor.add_argument("--dry-run", action="store_true", help="Preview --fix actions without writing to disk.")
    p_doctor.add_argument("--strict", action="store_true", help="Treat warnings as non-zero exit (exit=1).")
    p_doctor.add_argument("--json", action="store_true", help="Output JSON.")
    p_doctor.add_argument("--out", default="", help="Optional output file path (written as UTF-8 without BOM).")
    p_doctor.set_defaults(func=cmd_doctor)
    return p_doctor


COMMAND_SPEC = CommandSpec(
    name="doctor",
    help="Validate config, git, gh CLI, hooks, repo state, and advisory vitals.",
    register_parser=register_parser,
    handler=cmd_doctor,
    group="core",
)
