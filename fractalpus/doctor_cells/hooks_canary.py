"""Hook registration, hash/syntax runtime checks, and canary path resolution."""

from __future__ import annotations

import ast
from pathlib import Path
import re
from typing import Any

from ._common import _make_check, _read_json

_HOOK_SCRIPT_RE = re.compile(r"hooks[\\/]+([A-Za-z0-9_.-]+\.py)")
# Intentionally unregistered in hooks.json because hooks/post_tool_use.py invokes them directly (AG-W1 / NC-W1).
_DELEGATED_HOOK_SCRIPTS: frozenset[str] = frozenset({"tool_output_spooled_filter.py"})


def _resolve_hook_canary_path(repo_root: Path, plugins_dir: Path | None) -> Path | None:
    candidates: list[Path] = []
    if plugins_dir is not None:
        candidates.append(plugins_dir / "fractalpus" / "fractalpus" / "hook_isolation_canary.py")
        candidates.append(plugins_dir / "fractalpus" / "hook_isolation_canary.py")
    candidates.append(repo_root / "fractalpus" / "hook_isolation_canary.py")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _collect_hook_commands(hooks_json: dict[str, Any]) -> list[tuple[str, bool, str]]:
    out: list[tuple[str, bool, str]] = []
    for name, entry in hooks_json.items():
        if not isinstance(entry, dict):
            continue
        enabled = bool(entry.get("enabled", True))
        for _event, items in entry.items():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                if isinstance(item.get("command"), str):
                    out.append((name, enabled, item["command"]))
                nested = item.get("hooks")
                if isinstance(nested, list):
                    for sub in nested:
                        if isinstance(sub, dict) and isinstance(sub.get("command"), str):
                            out.append((name, enabled, sub["command"]))
    return out


def _check_hooks_registration(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "hooks.registration"
    hooks_dir = repo_root / "hooks"
    hooks_file = repo_root / "hooks.json"
    if not hooks_dir.is_dir() and not hooks_file.is_file():
        return _make_check(cid, severity="ERROR", status="ok", symptom="No hooks/ or hooks.json present.")
    if not hooks_file.is_file():
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom="hooks/ exists but hooks.json is missing.",
            root_cause="Missing hook registration manifest.",
            remediation="Restore hooks.json at the repository root.",
        )

    data, err = _read_json(hooks_file)
    if err or not isinstance(data, dict):
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=f"hooks.json is invalid JSON ({err}).",
            root_cause="Malformed hooks.json.",
            remediation="Fix JSON syntax in hooks.json.",
        )

    registered: set[str] = set()
    disabled: list[str] = []
    for name, enabled, cmd in _collect_hook_commands(data):
        for m in _HOOK_SCRIPT_RE.finditer(cmd):
            registered.add(m.group(1))
            if not enabled:
                disabled.append(f"{name}:{m.group(1)}")

    on_disk = (
        sorted(
            p.name
            for p in hooks_dir.glob("*.py")
            if not p.name.startswith("_") and p.name not in _DELEGATED_HOOK_SCRIPTS
        )
        if hooks_dir.is_dir()
        else []
    )
    missing = [name for name in on_disk if name not in registered]
    if missing or disabled:
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=f"Hook registration issue: missing={missing}, disabled={disabled}",
            root_cause="One or more hook scripts are not registered/enabled in hooks.json.",
            evidence={"missing": missing, "disabled": disabled, "registered": sorted(registered)},
            remediation="Register and enable all hooks/*.py entries in hooks.json.",
        )

    return _make_check(
        cid,
        severity="ERROR",
        status="ok",
        symptom=f"All {len(on_disk)} hook script(s) registered and enabled.",
        evidence={"count": len(on_disk)},
    )


def _check_hooks_hash_runtime(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "hooks.hash_runtime"
    hooks_file = repo_root / "hooks.json"
    if not hooks_file.is_file():
        return _make_check(cid, severity="ERROR", status="ok", symptom="No hooks.json present.")

    data, err = _read_json(hooks_file)
    if err or not isinstance(data, dict):
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=f"hooks.json cannot be parsed ({err}).",
            root_cause="Malformed hooks.json.",
            remediation="Fix JSON syntax in hooks.json.",
        )

    checked: set[str] = set()
    missing_files: list[str] = []
    syntax_errors: dict[str, str] = {}
    for _name, _enabled, cmd in _collect_hook_commands(data):
        for m in _HOOK_SCRIPT_RE.finditer(cmd):
            script_name = m.group(1)
            if script_name in checked:
                continue
            checked.add(script_name)
            path = repo_root / "hooks" / script_name
            if not path.is_file():
                missing_files.append(script_name)
                continue
            try:
                src = path.read_text(encoding="utf-8")
                ast.parse(src, filename=str(path))
            except SyntaxError as exc:
                syntax_errors[script_name] = f"line {exc.lineno}: {exc.msg}"
            except OSError as exc:
                syntax_errors[script_name] = str(exc)

    if missing_files or syntax_errors:
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=f"Hook runtime issue: missing={missing_files}, syntax_errors={list(syntax_errors)}",
            root_cause="Registered hook script is missing or fails AST syntax check.",
            evidence={"missing_files": missing_files, "syntax_errors": syntax_errors},
            remediation="Restore missing hook files and fix any Python syntax errors.",
        )

    return _make_check(
        cid,
        severity="ERROR",
        status="ok",
        symptom=f"Verified {len(checked)} registered hook script(s) exist and parse cleanly.",
        evidence={"checked": sorted(checked)},
    )


def _check_hooks_stripped_path_canary(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "hooks.stripped_path_canary"
    plugins_dir = ctx.get("plugins_dir")
    if not plugins_dir:
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom="No plugins_dir configured; skipped installed hooks.json stripped-PATH canary.",
        )
    installed_plugin = Path(plugins_dir) / "fractalpus"
    hooks_file = installed_plugin / "hooks.json"
    if not installed_plugin.is_dir():
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom="No installed plugin directory present; skipped stripped-PATH canary.",
        )
    if not hooks_file.is_file():
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=(
                f"Installed plugin at {installed_plugin} is missing hooks.json; "
                "cannot verify hook commands under stripped OS/GUI PATH."
            ),
            root_cause="Installed plugin manifest hooks.json is missing or was not copied during install/upgrade.",
            evidence={
                "installed_plugin": str(installed_plugin),
                "hooks_json": str(hooks_file),
            },
            remediation=(
                "Re-run fractalpus upgrade --local-main so hooks.json is installed and stamped "
                "with the quoted absolute sys.executable path."
            ),
        )
    from fractalpus.hook_isolation_canary import run_stripped_path_hook_canary

    result = run_stripped_path_hook_canary(installed_plugin, hooks_json_path=hooks_file)
    if not result.get("ok"):
        failed = [r for r in (result.get("results") or []) if not r.get("ok")]
        first_err = (
            failed[0].get("error")
            if failed
            else str(result.get("error") or "stripped_path_canary_failed")
        )
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=(
                f"Installed hooks.json failed under stripped OS/GUI PATH "
                f"({result.get('failed_count', 1)}/{result.get('checked_count', 0)} failed): {first_err}"
            ),
            root_cause=(
                "Installed hooks.json command relies on bare python/python3 not present in stripped "
                "GUI PATH or exits non-zero under cmd /c or sh -c."
            ),
            evidence={
                "hooks_json": result.get("hooks_json"),
                "stripped_path": result.get("stripped_path"),
                "failed_count": result.get("failed_count"),
                "checked_count": result.get("checked_count"),
                "failed_events": [r.get("event") for r in failed],
            },
            remediation=(
                "Re-run fractalpus upgrade --local-main so installed hooks.json is stamped with "
                "the quoted absolute sys.executable path."
            ),
        )
    return _make_check(
        cid,
        severity="ERROR",
        status="ok",
        symptom=(
            f"All {result.get('checked_count', 0)} unique installed hook command(s) "
            "succeeded under stripped OS/GUI PATH."
        ),
        evidence={
            "checked_count": result.get("checked_count"),
            "stripped_path": result.get("stripped_path"),
        },
    )


CELL_CHECKS = {
    "hooks.registration": _check_hooks_registration,
    "hooks.hash_runtime": _check_hooks_hash_runtime,
    "hooks.stripped_path_canary": _check_hooks_stripped_path_canary,
}
