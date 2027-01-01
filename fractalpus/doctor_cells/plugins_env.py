"""Legacy plugin conflict and PATH shim checks for ``fractalpus doctor``.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from ._common import _make_check
from .wheel_plugin_smoke_probe import run_isolated_wheel_plugin_smoke


def _check_plugin_legacy_conflicts(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "plugin.legacy_conflicts"
    conflicts: list[str] = []
    corrupt_plugins: list[dict[str, str]] = []
    manifest_relpaths = (
        Path("plugin.json"),
        Path(".claude-plugin") / "plugin.json",
        Path(".codex-plugin") / "plugin.json",
    )
    scan_dirs: list[Path] = []
    if ctx.get("plugins_dir") is not None:
        scan_dirs.append(ctx["plugins_dir"])
    for base in scan_dirs:
        if not base.is_dir():
            continue
        try:
            for entry in base.iterdir():
                if "megaultraswarm" in entry.name.lower():
                    conflicts.append(str(entry))
                if not entry.is_dir():
                    continue
                if entry.name == "fractalpus" or entry.name.startswith("."):
                    continue
                for rel in manifest_relpaths:
                    manifest = entry / rel
                    if not manifest.exists():
                        continue
                    try:
                        raw = manifest.read_text(encoding="utf-8")
                        parsed = json.loads(raw)
                    except (json.JSONDecodeError, OSError) as exc:
                        corrupt_plugins.append({"path": str(manifest), "error": str(exc)})
                        continue
                    if not isinstance(parsed, dict):
                        corrupt_plugins.append(
                            {
                                "path": str(manifest),
                                "error": f"expected JSON object root, got {type(parsed).__name__}",
                            }
                        )
        except OSError:
            continue

    if not conflicts and not corrupt_plugins:
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            destructive=False,
            symptom="No legacy megaultraswarm plugin conflicts or corrupt manifests detected.",
        )

    corrupt_paths = [item["path"] for item in corrupt_plugins]
    symptom_parts: list[str] = []
    root_cause_parts: list[str] = []
    evidence: dict[str, Any] = {}
    remediation_parts: list[str] = []

    if conflicts:
        evidence["conflicts"] = conflicts
        symptom_parts.append(f"Found {len(conflicts)} legacy plugin conflict(s)")
        root_cause_parts.append("Legacy megaultraswarm installation coexists with Fractalpus.")
        remediation_parts.append("fractalpus doctor --fix --yes --check plugin.legacy_conflicts")
    if corrupt_plugins:
        evidence["corrupt_plugins"] = corrupt_plugins
        symptom_parts.append(
            f"Found {len(corrupt_plugins)} corrupt plugin manifest(s): {', '.join(corrupt_paths)}"
        )
        root_cause_parts.append(
            "One or more non-fractalpus plugin.json manifests contain invalid JSON, are unreadable, or do not have a JSON object root."
        )
        remediation_parts.append(
            "Inspect and repair or remove the corrupt plugin.json file(s) manually (not auto-deleted by --fix)."
        )

    if conflicts and ctx["apply_fix"] and not ctx["yes"]:
        return _make_check(
            cid,
            severity="WARN",
            status="confirm_required",
            fixable=True,
            destructive=True,
            symptom=f"{'; '.join(symptom_parts)}; legacy removal requires --yes.",
            root_cause=" ".join(root_cause_parts),
            evidence=evidence,
            remediation=" ".join(remediation_parts),
        )

    if conflicts:
        return _make_check(
            cid,
            severity="WARN",
            status="confirm_required" if ctx["yes"] is False else "warn",
            fixable=True,
            destructive=True,
            symptom=f"{'; '.join(symptom_parts)}.",
            root_cause=" ".join(root_cause_parts),
            evidence=evidence,
            remediation=" ".join(remediation_parts),
        )

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=False,
        destructive=False,
        symptom=f"{'; '.join(symptom_parts)}.",
        root_cause=" ".join(root_cause_parts),
        evidence=evidence,
        remediation=" ".join(remediation_parts),
    )


def _check_env_path_shim_shadow(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "env.path_shim_shadow"
    path_env = os.environ.get("PATH", "")
    candidates = ("fractalpus.exe", "fractalpus.cmd", "fractalpus.bat", "fractalpus") if os.name == "nt" else ("fractalpus",)
    found: list[str] = []
    seen: set[str] = set()
    for raw_dir in path_env.split(os.pathsep):
        if not raw_dir:
            continue
        d = Path(raw_dir)
        for name in candidates:
            p = d / name
            if p.is_file():
                key = str(p).lower() if sys.platform == "win32" else str(p)
                if key not in seen:
                    seen.add(key)
                    found.append(str(p))

    if len(found) > 1:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom=f"Multiple fractalpus executables found on PATH ({len(found)}).",
            root_cause="Shadowed PATH shim may invoke an outdated Fractalpus version.",
            evidence={"executables": found},
            remediation="Remove duplicate/stale fractalpus shims from PATH.",
        )

    return _make_check(
        cid,
        severity="WARN",
        status="ok",
        symptom="No PATH shim shadowing detected.",
        evidence={"executables": found},
    )


def _check_wheel_plugin_smoke(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "parity.wheel_plugin_smoke"
    package_name = str(ctx.get("smoke_package_name") or "fractalpus")
    plugin_dir: Path | None = None
    plugins_base = ctx.get("plugins_dir")
    if isinstance(plugins_base, Path):
        candidate = plugins_base / "fractalpus"
        if candidate.is_dir():
            plugin_dir = candidate
    report = run_isolated_wheel_plugin_smoke(
        package_name=package_name,
        plugin_dir=plugin_dir,
        extra_pythonpath=[repo_root] if ctx.get("smoke_include_repo_root") else (),
        output_path=ctx.get("smoke_output_path"),
    )
    if report.ok:
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom=f"Isolated python -I smoke probe passed for {package_name}.",
            evidence=report.to_dict(),
        )
    symptom_parts: list[str] = []
    if not report.import_ok:
        symptom_parts.append(f"isolated import failed ({report.import_error or 'unknown error'})")
    if report.cwd_shadow_imported:
        symptom_parts.append("CWD shadowing detected during import")
    if not report.parity_ok:
        symptom_parts.append("plugin manifest version parity failed")
    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=False,
        symptom=f"Isolated smoke probe warning for {package_name}: {'; '.join(symptom_parts) or 'probe failed'}.",
        root_cause="Downstream wheel import or plugin manifest version parity check did not pass under python -I.",
        evidence=report.to_dict(),
        remediation="Reinstall or upgrade the Fractalpus wheel and plugin so versions match cleanly.",
    )


CELL_CHECKS = {
    "plugin.legacy_conflicts": _check_plugin_legacy_conflicts,
    "env.path_shim_shadow": _check_env_path_shim_shadow,
    "parity.wheel_plugin_smoke": _check_wheel_plugin_smoke,
}
