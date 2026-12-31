"""Clean-room ``site-packages`` wheel import purity bridge and CLI auditor.

Provides package-internal module resolution helpers that work without relying on
repo-root ``scripts.*`` being on ``sys.path``, plus a static AST scanner and an
isolated clean-room subprocess auditor for ``fractalpus/commands/*_cmd.py``.
"""

from __future__ import annotations

import ast
import importlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

from fractalpus._paths import get_plugin_root, load_plugin_script

SCHEMA_VERSION = "1.0"

ORGAN_IMPORT_PARITY_REGISTRY: tuple[dict[str, Any], ...] = (
    {"name": "_paths", "module": "fractalpus._paths", "attr": "get_plugin_root", "required": True},
    {"name": "bus_io", "module": "fractalpus.bus_io", "attr": None, "required": True},
    {"name": "bus_parallel", "module": "fractalpus.bus_parallel", "attr": None, "required": True},
    {"name": "gear_shifting", "module": "fractalpus.gear_shifting", "attr": "resolve_gear", "required": True},
    {"name": "multimodal_qa.types", "module": "fractalpus.multimodal_qa.types", "attr": "VisualQAResult", "required": True},
    {"name": "federation_consent", "module": "fractalpus.federation_consent", "attr": "DEFAULT_FEDERATION_DIR_REL", "required": True},
    {"name": "auditor_cells", "module": "fractalpus.auditor_cells", "attr": "audit_repo", "required": True},
    {"name": "auto_transmission", "module": "fractalpus.auto_transmission", "attr": "select_transmission_gear_and_model", "required": True},
    {"name": "routing_economy", "module": "fractalpus.routing_economy", "attr": "RoutingEconomy", "required": True},
    {"name": "stigmergic_bus_bridge", "module": "fractalpus.stigmergic_bus_bridge", "attr": None, "required": False},
)


def utc_now_iso() -> str:
    """Return current UTC time as an ISO-8601 string with ``Z`` suffix."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def format_degraded_organ_last_seen(ts_raw: Any = None) -> str:
    """Return a real ISO-8601 UTC ``last_seen`` timestamp instead of ``"unknown"``."""
    if ts_raw is None:
        return utc_now_iso()
    text = str(ts_raw).strip()
    if not text or text.lower() == "unknown":
        return utc_now_iso()
    return text


def audit_organ_import_parity(
    registry: tuple[dict[str, Any], ...] | list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Verify every registered wheel/organ entrypoint imports cleanly.

    Degraded organs always carry a real ISO-8601 UTC ``last_seen`` timestamp.
    """
    entries = ORGAN_IMPORT_PARITY_REGISTRY if registry is None else tuple(registry)
    now_iso = utc_now_iso()
    passed: list[dict[str, Any]] = []
    degraded: list[dict[str, Any]] = []

    for entry in entries:
        name = str(entry.get("name") or entry.get("module") or "")
        module_name = str(entry.get("module") or "")
        attr_name = entry.get("attr")
        required = bool(entry.get("required", True))
        try:
            mod = importlib.import_module(module_name)
            if attr_name is not None and not hasattr(mod, str(attr_name)):
                raise AttributeError(f"{module_name!r} missing required attribute {attr_name!r}")
            passed.append(
                {
                    "name": name,
                    "module": module_name,
                    "attr": attr_name,
                    "required": required,
                    "status": "ok",
                    "last_seen": now_iso,
                }
            )
        except Exception as exc:  # noqa: BLE001
            degraded.append(
                {
                    "name": name,
                    "module": module_name,
                    "attr": attr_name,
                    "required": required,
                    "status": "degraded",
                    "error": f"{type(exc).__name__}: {exc}",
                    "last_seen": format_degraded_organ_last_seen(None),
                }
            )

    required_failures = [item for item in degraded if item["required"]]
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "pass" if not required_failures else "fail",
        "timestamp_utc": now_iso,
        "checked": len(entries),
        "passed": passed,
        "degraded": degraded,
        "required_failures": required_failures,
    }

_CLEAN_ROOM_RUNNER = r"""
import importlib
import importlib.abc
import importlib.util
import json
import os
from pathlib import Path
import sys
import warnings


class _CleanRoomScriptsBlocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "scripts" or fullname.startswith("scripts."):
            raise ModuleNotFoundError(
                f"No module named {fullname!r}",
                name=fullname,
            )
        return None


def main() -> int:
    pkg_dir = Path(os.environ["FRACTALPUS_CLEAN_ROOM_PKG_DIR"]).resolve()
    repo_root = pkg_dir.parent.resolve()
    commands_dir = Path(os.environ["FRACTALPUS_CLEAN_ROOM_COMMANDS_DIR"]).resolve()
    default_commands_dir = (pkg_dir / "commands").resolve()

    stripped_paths = []
    cleaned_sys_path = []
    cwd_resolved = Path.cwd().resolve()
    for entry in sys.path:
        if entry == "":
            stripped_paths.append(entry)
            continue
        try:
            resolved = Path(entry).resolve()
        except OSError:
            cleaned_sys_path.append(entry)
            continue
        if resolved == repo_root or resolved == cwd_resolved:
            stripped_paths.append(entry)
            continue
        cleaned_sys_path.append(entry)

    sys.path[:] = cleaned_sys_path
    sys.meta_path.insert(0, _CleanRoomScriptsBlocker())

    # Ensure fractalpus is importable even after stripping repo_root from sys.path
    # without re-exposing sibling repo-root directories such as scripts/.
    if "fractalpus" not in sys.modules:
        init_file = pkg_dir / "__init__.py"
        spec = importlib.util.spec_from_file_location(
            "fractalpus",
            init_file,
            submodule_search_locations=[str(pkg_dir)],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load fractalpus package from {pkg_dir}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["fractalpus"] = mod
        spec.loader.exec_module(mod)

    from fractalpus.commands import discover_commands, get_discovery_errors

    cmd_files = sorted(
        p
        for p in commands_dir.iterdir()
        if p.is_file() and p.suffix == ".py" and not p.name.startswith("_")
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        if commands_dir == default_commands_dir:
            discover_commands(reload=True)
        else:
            discover_commands(package_dir=commands_dir, reload=True)

    runtime_warnings = []
    scripts_runtime_warnings = []
    for item in caught:
        if issubclass(item.category, RuntimeWarning):
            msg = str(item.message)
            record = {
                "category": item.category.__name__,
                "message": msg,
                "filename": str(item.filename),
                "lineno": int(item.lineno),
            }
            runtime_warnings.append(record)
            if "No module named 'scripts" in msg:
                scripts_runtime_warnings.append(record)

    payload = {
        "scanned_modules": len(cmd_files),
        "stripped_sys_path_count": len(stripped_paths),
        "runtime_warnings": runtime_warnings,
        "scripts_runtime_warnings": scripts_runtime_warnings,
        "discovery_errors": get_discovery_errors(),
    }
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def resolve_internal_module(
    module_name: str,
    *,
    fallback_script: str | None = None,
) -> ModuleType | None:
    """Resolve a ``fractalpus.*`` internal module without requiring ``scripts.*`` on ``sys.path``.

    Tries ``fractalpus.<module_name>`` first (or ``module_name`` directly if it
    already starts with ``fractalpus.``). If unavailable and ``fallback_script``
    is provided, falls back to :func:`fractalpus._paths.load_plugin_script`.
    Returns ``None`` gracefully when neither is available.
    """
    normalized = module_name.strip()
    if not normalized:
        return None
    full_name = normalized if normalized.startswith("fractalpus.") else f"fractalpus.{normalized}"
    try:
        return importlib.import_module(full_name)
    except (ImportError, OSError):
        pass

    if fallback_script:
        try:
            return load_plugin_script(fallback_script)
        except (ImportError, OSError):
            return None
    return None


def resolve_config_loader() -> ModuleType | None:
    """Resolve the package-internal config loader without depending on ``scripts.*``."""
    return resolve_internal_module("config_loader", fallback_script="config_loader")


def resolve_vitals_module() -> ModuleType | None:
    """Resolve the package-internal vitals module with graceful fallback."""
    return resolve_internal_module("vitals", fallback_script="vitals")


def load_config_safe(repo_dir: str | Path | None = None) -> dict[str, Any]:
    """Load Fractalpus configuration via the package-internal bridge with safe fallback."""
    loader = resolve_config_loader()
    if loader is not None:
        load_fn = getattr(loader, "load_config", None)
        if callable(load_fn):
            try:
                if repo_dir is not None:
                    try:
                        result = load_fn(cwd=repo_dir)
                    except TypeError:
                        try:
                            result = load_fn(repo_dir=repo_dir)
                        except TypeError:
                            result = load_fn(repo_dir)
                else:
                    result = load_fn()
                if isinstance(result, dict):
                    return result
            except TypeError:
                try:
                    result = load_fn()
                    if isinstance(result, dict):
                        return result
                except (OSError, ValueError, RuntimeError, KeyError):
                    return {}
            except (OSError, ValueError, RuntimeError, KeyError):
                pass

    cfg_path = get_plugin_root() / "fractalpus.config.json"
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    return {}


def _is_scripts_module(name: str | None) -> bool:
    return bool(name) and (name == "scripts" or name.startswith("scripts."))


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return bool(isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _collect_unconditional_scripts_imports(
    stmts: list[ast.stmt],
    *,
    file_path: Path,
    module_stem: str,
    violations: list[dict[str, Any]],
) -> None:
    for stmt in stmts:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if _is_scripts_module(alias.name):
                    violations.append(
                        {
                            "file": str(file_path),
                            "module": module_stem,
                            "line": int(stmt.lineno),
                            "import": f"import {alias.name}",
                            "conditional": False,
                        }
                    )
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.level == 0 and _is_scripts_module(stmt.module):
                names = ", ".join(a.name for a in stmt.names)
                violations.append(
                    {
                        "file": str(file_path),
                        "module": module_stem,
                        "line": int(stmt.lineno),
                        "import": f"from {stmt.module} import {names}",
                        "conditional": False,
                    }
                )
        elif isinstance(stmt, ast.If):
            if _is_type_checking_if(stmt):
                continue
            _collect_unconditional_scripts_imports(
                stmt.body,
                file_path=file_path,
                module_stem=module_stem,
                violations=violations,
            )
            _collect_unconditional_scripts_imports(
                stmt.orelse,
                file_path=file_path,
                module_stem=module_stem,
                violations=violations,
            )


def scan_static_scripts_imports(
    commands_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Scan all ``*_cmd.py`` files for unconditional top-level ``scripts.*`` imports."""
    target_dir = (
        Path(__file__).resolve().parent / "commands"
        if commands_dir is None
        else Path(commands_dir).resolve()
    )
    if not target_dir.is_dir():
        return []

    violations: list[dict[str, Any]] = []
    for py_file in sorted(target_dir.glob("*_cmd.py")):
        if not py_file.is_file() or py_file.name.startswith("_"):
            continue
        try:
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_file))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        _collect_unconditional_scripts_imports(
            tree.body,
            file_path=py_file,
            module_stem=py_file.stem,
            violations=violations,
        )
    return violations


def audit_clean_room_imports(
    commands_dir: str | Path | None = None,
    *,
    static_only: bool = False,
    timeout_seconds: float = 120.0,
) -> dict[str, Any]:
    """Run static + isolated clean-room subprocess audit across all ``*_cmd.py`` cells."""
    pkg_dir = Path(__file__).resolve().parent
    target_dir = (pkg_dir / "commands" if commands_dir is None else Path(commands_dir)).resolve()

    static_violations = scan_static_scripts_imports(target_dir)
    scanned_files = (
        sorted(
            p
            for p in target_dir.iterdir()
            if p.is_file() and p.suffix == ".py" and not p.name.startswith("_")
        )
        if target_dir.is_dir()
        else []
    )

    if static_only:
        passed = len(static_violations) == 0
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "pass" if passed else "fail",
            "mode": "static_only",
            "commands_dir": str(target_dir),
            "scanned_modules": len(scanned_files),
            "static_violations": static_violations,
            "runtime_warnings": [],
            "scripts_runtime_warnings": [],
            "discovery_errors": [],
            "clean_room_passed": passed,
        }

    env = dict(os.environ)
    env["FRACTALPUS_CLEAN_ROOM_PKG_DIR"] = str(pkg_dir)
    env["FRACTALPUS_CLEAN_ROOM_COMMANDS_DIR"] = str(target_dir)
    env.pop("PYTHONPATH", None)

    proc = subprocess.run(
        [sys.executable, "-c", _CLEAN_ROOM_RUNNER],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout_seconds,
        check=False,
    )
    if proc.returncode != 0:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "fail",
            "mode": "clean_room",
            "commands_dir": str(target_dir),
            "scanned_modules": len(scanned_files),
            "static_violations": static_violations,
            "runtime_warnings": [],
            "scripts_runtime_warnings": [],
            "discovery_errors": [
                {
                    "module": "clean_room_subprocess",
                    "error": (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip(),
                }
            ],
            "clean_room_passed": False,
        }

    raw_lines = [line for line in proc.stdout.splitlines() if line.strip()]
    dynamic = json.loads(raw_lines[-1]) if raw_lines else {}
    runtime_warnings = list(dynamic.get("runtime_warnings", []))
    scripts_warnings = list(dynamic.get("scripts_runtime_warnings", []))
    discovery_errors = list(dynamic.get("discovery_errors", []))

    passed = len(static_violations) == 0 and len(scripts_warnings) == 0
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "pass" if passed else "fail",
        "mode": "clean_room",
        "commands_dir": str(target_dir),
        "scanned_modules": int(dynamic.get("scanned_modules", len(scanned_files))),
        "stripped_sys_path_count": int(dynamic.get("stripped_sys_path_count", 0)),
        "static_violations": static_violations,
        "runtime_warnings": runtime_warnings,
        "scripts_runtime_warnings": scripts_warnings,
        "discovery_errors": discovery_errors,
        "clean_room_passed": passed,
    }


def format_audit_report_text(report: dict[str, Any]) -> str:
    """Format a wheel-purity audit report as concise human-readable text."""
    lines = [
        f"Wheel Import Purity Audit: {str(report.get('status', 'unknown')).upper()}",
        f"  Mode: {report.get('mode', 'clean_room')}",
        f"  Commands dir: {report.get('commands_dir', '')}",
        f"  Scanned modules: {report.get('scanned_modules', 0)}",
        f"  Static scripts.* violations: {len(report.get('static_violations', []))}",
        f"  Clean-room scripts.* RuntimeWarnings: {len(report.get('scripts_runtime_warnings', []))}",
        f"  Discovery errors: {len(report.get('discovery_errors', []))}",
    ]
    for viol in report.get("static_violations", []):
        lines.append(
            f"  [STATIC] {viol.get('module')}:{viol.get('line')} -> {viol.get('import')}"
        )
    for warn in report.get("scripts_runtime_warnings", []):
        lines.append(f"  [WARNING] {warn.get('message')}")
    return "\n".join(lines)


__all__ = [
    "ORGAN_IMPORT_PARITY_REGISTRY",
    "SCHEMA_VERSION",
    "audit_clean_room_imports",
    "audit_organ_import_parity",
    "format_audit_report_text",
    "format_degraded_organ_last_seen",
    "load_config_safe",
    "resolve_config_loader",
    "resolve_internal_module",
    "resolve_vitals_module",
    "scan_static_scripts_imports",
    "utc_now_iso",
]
