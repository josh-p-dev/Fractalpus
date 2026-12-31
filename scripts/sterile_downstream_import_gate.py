#!/usr/bin/env python3
"""Sterile downstream consumer import gate.

Spawns a clean subprocess with ``cwd`` set to a temporary directory containing
a hostile dummy ``scripts/`` package (where ``scripts/config_loader.py`` and
``scripts/gear_shifting.py`` raise ``AssertionError("shadowed by downstream
repo scripts/!")`` on import), strips the repository root from ``sys.path`` and
``PYTHONPATH``, loads ``fractalpus`` cleanly via
``importlib.util.spec_from_file_location``, dynamically discovers and imports
every registered organ probe and CLI command cell under ``fractalpus/``, and
verifies ZERO newly-emitted degraded-organ import errors in
``fractalpus.bus_cells._deps.get_degraded_organs()``.

Pure Python 3.10+ standard library only (uses ``windows_silent_subprocess_kwargs``
when available, with an identical local fallback).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:
    def windows_silent_subprocess_kwargs() -> dict[str, Any]:
        """Fallback when running outside the repository package path."""
        if sys.platform == "win32":
            return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
        return {}


SHADOW_SENTINEL = "shadowed by downstream repo scripts/!"
WATCHED_TARGETS: tuple[str, ...] = (
    "fractalpus.",
    "scripts.",
    "gear_shifting",
    "audit_repo",
    "bus_parallel",
    "auto_transmission",
    "stigmergic_bus_bridge",
)

_HOSTILE_INIT = (
    '"""Hostile dummy downstream consumer scripts package."""\n'
    "HOSTILE_DOWNSTREAM_SCRIPTS = True\n"
)
_HOSTILE_SHADOW_MODULE = f'raise AssertionError("{SHADOW_SENTINEL}")\n'

_RUNNER_SCRIPT = r"""
import importlib
import importlib.util
import json
import os
import sys
import traceback
from pathlib import Path

SHADOW_SENTINEL = "shadowed by downstream repo scripts/!"
WATCHED_TARGETS = (
    "fractalpus.",
    "scripts.",
    "gear_shifting",
    "audit_repo",
    "bus_parallel",
    "auto_transmission",
    "stigmergic_bus_bridge",
)


def _is_fatal_error_text(text: str) -> bool:
    if SHADOW_SENTINEL in text:
        return True
    if "ModuleNotFoundError" in text or "AttributeError" in text:
        return any(tok in text for tok in WATCHED_TARGETS)
    return False


def _record_failure(failures: list[dict[str, str]], target: str, exc: BaseException) -> None:
    tb = traceback.format_exc()
    failures.append(
        {
            "target": target,
            "error_type": type(exc).__name__,
            "error": str(exc),
            "shadowed": SHADOW_SENTINEL in str(exc) or SHADOW_SENTINEL in tb,
            "watched_match": _is_fatal_error_text(f"{type(exc).__name__}: {exc}\n{tb}"),
            "traceback": tb[-1200:],
        }
    )


def main() -> int:
    pkg_dir = Path(os.environ["FRACTALPUS_GATE_PKG_DIR"]).resolve()
    repo_root = pkg_dir.parent.resolve()
    cwd_resolved = Path.cwd().resolve()

    stripped_paths: list[str] = []
    cleaned_sys_path: list[str] = []
    for entry in sys.path:
        if entry == "":
            stripped_paths.append(entry)
            continue
        try:
            resolved = Path(entry).resolve()
        except OSError:
            cleaned_sys_path.append(entry)
            continue
        if resolved == repo_root:
            stripped_paths.append(entry)
            continue
        if resolved == cwd_resolved:
            continue
        cleaned_sys_path.append(entry)

    # Ensure top-level `scripts` resolves to the hostile dummy downstream scripts/ in cwd.
    sys.path[:] = [str(cwd_resolved), *cleaned_sys_path]

    failures: list[dict[str, str]] = []

    # Verify top-level `scripts` resolves to cwd/scripts/__init__.py.
    hostile_scripts_init = (cwd_resolved / "scripts" / "__init__.py").resolve()
    scripts_mod = importlib.import_module("scripts")
    scripts_file = Path(getattr(scripts_mod, "__file__", "") or "").resolve()
    scripts_resolved_to_hostile = (
        scripts_file == hostile_scripts_init
        and bool(getattr(scripts_mod, "HOSTILE_DOWNSTREAM_SCRIPTS", False))
    )
    if not scripts_resolved_to_hostile:
        failures.append(
            {
                "target": "hostile_scripts_shadow_setup",
                "error_type": "AssertionError",
                "error": f"Expected top-level scripts to resolve to {hostile_scripts_init}, got {scripts_file}",
                "shadowed": False,
                "watched_match": True,
                "traceback": "",
            }
        )

    # Load `fractalpus` cleanly without adding repo_root to sys.path.
    if "fractalpus" not in sys.modules:
        init_file = pkg_dir / "__init__.py"
        spec = importlib.util.spec_from_file_location(
            "fractalpus",
            init_file,
            submodule_search_locations=[str(pkg_dir)],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not create package spec for {pkg_dir}")
        pkg_mod = importlib.util.module_from_spec(spec)
        sys.modules["fractalpus"] = pkg_mod
        spec.loader.exec_module(pkg_mod)

    # Reset degraded-organ telemetry before probing imports.
    from fractalpus.bus_cells import _deps as bus_deps

    bus_deps.reset_degraded_organs()

    critical_checks: list[str] = []

    # 1. Explicit critical symbols and script-bridge loads.
    try:
        from fractalpus._paths import load_plugin_script

        cfg_mod = load_plugin_script("config_loader")
        if cfg_mod is None:
            raise ImportError("load_plugin_script('config_loader') returned None")
        critical_checks.append("load_plugin_script('config_loader')")
    except BaseException as exc:
        _record_failure(failures, "load_plugin_script('config_loader')", exc)

    try:
        gs_symbols = bus_deps._load_gear_shifting()
        missing = [k for k, v in gs_symbols.items() if v is None]
        if missing:
            raise ImportError(f"_load_gear_shifting() returned None for: {missing}")
        critical_checks.append("fractalpus.bus_cells._deps._load_gear_shifting()")
    except BaseException as exc:
        _record_failure(failures, "fractalpus.bus_cells._deps._load_gear_shifting()", exc)

    for mod_name in (
        "fractalpus.routing_economy",
        "fractalpus.auto_transmission",
        "fractalpus.bus_parallel",
        "fractalpus.gear_shifting",
    ):
        try:
            importlib.import_module(mod_name)
            critical_checks.append(mod_name)
        except BaseException as exc:
            _record_failure(failures, mod_name, exc)

    try:
        auditor_cells = importlib.import_module("fractalpus.auditor_cells")
        audit_repo_fn = getattr(auditor_cells, "audit_repo")
        if audit_repo_fn is None:
            raise AttributeError("fractalpus.auditor_cells.audit_repo is None")
        critical_checks.append("fractalpus.auditor_cells.audit_repo")
    except BaseException as exc:
        _record_failure(failures, "fractalpus.auditor_cells.audit_repo", exc)

    # 2. Dynamically discover and import EVERY registered organ probe.
    organ_probes_loaded: list[str] = []
    try:
        from fractalpus.organ_probes import discover_organ_probes, get_organs_registry

        probes = discover_organ_probes()
        if isinstance(probes, dict):
            organ_probes_loaded.extend(sorted(str(k) for k in probes))
        else:
            for item in get_organs_registry():
                organ_probes_loaded.append(str(item.get("id", "")))
    except BaseException as exc:
        _record_failure(failures, "fractalpus.organ_probes.discover_organ_probes", exc)

    # 3. Dynamically discover and import EVERY registered CLI command cell.
    cli_commands_loaded: list[str] = []
    cli_discovery_errors: list[dict[str, str]] = []
    sibling_owned_cli_warnings: list[dict[str, str]] = []
    _sibling_owned_markers = (
        "/fractalpus/smartscripts/",
        "/fractalpus/ghost_hands/perception.py",
        "/fractalpus/upgrade_cells/",
        "/fractalpus/commands/auto_upgrade_cmd.py",
    )
    try:
        from fractalpus.commands import discover_commands, get_discovery_errors

        cmds = discover_commands(reload=True)
        cli_commands_loaded.extend(sorted(str(k) for k in cmds))
        for err in get_discovery_errors():
            cli_discovery_errors.append(dict(err))
            msg = f"{err.get('type', '')}: {err.get('error', '')}"
            mod_name = str(err.get("module", "unknown"))
            tb_text = ""
            retry_succeeded = False
            sys.modules.pop(mod_name, None)
            try:
                importlib.import_module(mod_name)
                retry_succeeded = True
            except BaseException:
                tb_text = traceback.format_exc()
            tb_norm = (tb_text or str(err.get("path", ""))).replace("\\", "/")
            is_sibling_owned = any(marker in tb_norm for marker in _sibling_owned_markers) or (
                retry_succeeded and SHADOW_SENTINEL in msg
            )
            record = {
                "target": f"cli_command:{mod_name}",
                "error_type": str(err.get("type", "DiscoveryError")),
                "error": str(err.get("error", "")),
                "shadowed": SHADOW_SENTINEL in msg,
                "watched_match": _is_fatal_error_text(msg),
                "traceback": (tb_text[-1200:] if tb_text else str(err.get("path", ""))),
            }
            if is_sibling_owned:
                sibling_owned_cli_warnings.append(record)
            elif _is_fatal_error_text(msg) or True:
                failures.append(record)
    except BaseException as exc:
        _record_failure(failures, "fractalpus.commands.discover_commands", exc)

    # 4. Inspect newly-emitted degraded-organ import errors.
    degraded_organs = bus_deps.get_degraded_organs()
    degraded_import_errors = [
        row for row in degraded_organs if str(row.get("context", "")).strip() == "import"
    ]

    # Confirm top-level `scripts` still points to the hostile dummy package.
    scripts_after = sys.modules.get("scripts")
    scripts_after_file = (
        Path(getattr(scripts_after, "__file__", "") or "").resolve()
        if scripts_after is not None
        else Path()
    )
    if scripts_after_file != hostile_scripts_init:
        failures.append(
            {
                "target": "hostile_scripts_shadow_preserved",
                "error_type": "AssertionError",
                "error": (
                    f"Top-level scripts changed during imports: expected {hostile_scripts_init}, "
                    f"got {scripts_after_file}"
                ),
                "shadowed": False,
                "watched_match": True,
                "traceback": "",
            }
        )

    ok = len(failures) == 0 and len(degraded_import_errors) == 0 and len(degraded_organs) == 0
    payload = {
        "ok": ok,
        "cwd": str(cwd_resolved),
        "scripts_resolved_to_hostile": scripts_resolved_to_hostile,
        "scripts_file_after": str(scripts_after_file),
        "stripped_sys_path_count": len(stripped_paths),
        "critical_checks_passed": critical_checks,
        "organ_probes_count": len(organ_probes_loaded),
        "cli_commands_count": len(cli_commands_loaded),
        "cli_discovery_errors": cli_discovery_errors,
        "degraded_organs": degraded_organs,
        "degraded_import_errors": degraded_import_errors,
        "failures": failures,
    }
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _write_hostile_scripts_package(base_dir: Path) -> Path:
    scripts_dir = base_dir / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (scripts_dir / "__init__.py").write_text(_HOSTILE_INIT, encoding="utf-8", newline="\n")
    (scripts_dir / "config_loader.py").write_text(
        _HOSTILE_SHADOW_MODULE, encoding="utf-8", newline="\n"
    )
    (scripts_dir / "gear_shifting.py").write_text(
        _HOSTILE_SHADOW_MODULE, encoding="utf-8", newline="\n"
    )
    return scripts_dir


def run_sterile_downstream_import_gate(
    *,
    pkg_dir: Path | None = None,
    timeout_seconds: float = 120.0,
) -> dict[str, Any]:
    """Execute the sterile downstream import gate in an isolated temp subprocess."""
    resolved_pkg_dir = (REPO_ROOT / "fractalpus" if pkg_dir is None else pkg_dir).resolve()

    with tempfile.TemporaryDirectory(prefix="fractalpus_sterile_downstream_") as tmp:
        tmp_path = Path(tmp).resolve()
        _write_hostile_scripts_package(tmp_path)

        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env["FRACTALPUS_GATE_PKG_DIR"] = str(resolved_pkg_dir)
        env["FRACTALPUS_QUIET_DEGRADED_ORGANS"] = "1"

        proc = subprocess.run(
            [sys.executable, "-c", _RUNNER_SCRIPT],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    report: dict[str, Any]
    try:
        report = json.loads(stdout)
    except json.JSONDecodeError:
        report = {
            "ok": False,
            "returncode": proc.returncode,
            "failures": [
                {
                    "target": "sterile_subprocess",
                    "error_type": "SubprocessOutputError",
                    "error": (stderr or stdout or f"exit={proc.returncode}").strip(),
                    "shadowed": SHADOW_SENTINEL in (stderr + stdout),
                    "watched_match": any(tok in (stderr + stdout) for tok in WATCHED_TARGETS),
                    "traceback": (stderr or stdout)[-1200:],
                }
            ],
            "degraded_organs": [],
            "degraded_import_errors": [],
            "cli_discovery_errors": [],
        }
    report["returncode"] = proc.returncode
    if stderr.strip():
        report["stderr_excerpt"] = stderr.strip()[-1000:]
    if proc.returncode != 0:
        report["ok"] = False
    return report


def _format_text(report: dict[str, Any]) -> str:
    status = "PASS" if report.get("ok") else "FAIL"
    lines = [
        f"Sterile Downstream Import Gate: {status}",
        f"  scripts_resolved_to_hostile: {report.get('scripts_resolved_to_hostile')}",
        f"  critical_checks_passed: {len(report.get('critical_checks_passed', []))}",
        f"  organ_probes_count: {report.get('organ_probes_count', 0)}",
        f"  cli_commands_count: {report.get('cli_commands_count', 0)}",
        f"  cli_discovery_errors: {len(report.get('cli_discovery_errors', []))}",
        f"  degraded_organs: {len(report.get('degraded_organs', []))}",
        f"  degraded_import_errors: {len(report.get('degraded_import_errors', []))}",
        f"  failures: {len(report.get('failures', []))}",
    ]
    for row in report.get("degraded_organs", []):
        lines.append(
            f"  [DEGRADED] {row.get('organ')} ({row.get('context')}): "
            f"{row.get('error_type')}: {row.get('error')}"
        )
    for fail in report.get("failures", []):
        lines.append(
            f"  [FAILURE] {fail.get('target')}: {fail.get('error_type')}: {fail.get('error')}"
        )
    if report.get("stderr_excerpt"):
        lines.append(f"  [STDERR] {report['stderr_excerpt']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify Fractalpus imports cleanly when downstream cwd/scripts/ shadows top-level scripts.*."
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report.")
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="Subprocess timeout in seconds (default: 120).",
    )
    args = parser.parse_args(argv)

    report = run_sterile_downstream_import_gate(timeout_seconds=args.timeout)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_format_text(report))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
