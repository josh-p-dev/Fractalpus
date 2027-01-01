"""Isolated-PYTHONPATH downstream wheel + plugin smoke probe for ``fractalpus doctor``.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ._common import windows_silent_subprocess_kwargs

try:
    from fractalpus.fs_atomic import atomic_write_json
except ImportError:  # pragma: no cover - direct-script / python -I fallback
    _fs_atomic_path = Path(__file__).resolve().parent.parent / "fs_atomic.py"
    if _fs_atomic_path.is_file():
        _spec = importlib.util.spec_from_file_location(
            "_fractalpus_fs_atomic_standalone", _fs_atomic_path
        )
        if _spec is not None and _spec.loader is not None:
            _mod = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
            atomic_write_json = _mod.atomic_write_json
        else:  # pragma: no cover
            raise
    else:  # pragma: no cover
        raise

SCHEMA_VERSION = "1.0"
DEFAULT_MANIFEST_RELPATHS: tuple[Path, ...] = (
    Path("plugin.json"),
    Path(".claude-plugin") / "plugin.json",
    Path(".codex-plugin") / "plugin.json",
)

_ISOLATED_PROBE_SCRIPT = r"""
import importlib
import importlib.metadata
import json
import os
import sys

payload = json.loads(sys.argv[1])
package_name = payload["package_name"]
extra_paths = payload.get("extra_paths") or []
for p in reversed(extra_paths):
    if p and p not in sys.path:
        sys.path.insert(0, p)

cwd = os.path.abspath(os.getcwd())
result = {
    "executable": sys.executable,
    "isolated": bool(getattr(sys.flags, "isolated", 0)),
    "no_user_site": bool(getattr(sys.flags, "no_user_site", 0)),
    "cwd": cwd,
    "sys_path_head": list(sys.path[:5]),
    "package_name": package_name,
    "import_ok": False,
    "import_error": "",
    "module_file": "",
    "package_version": "",
    "cwd_shadow_imported": False,
}

try:
    mod = importlib.import_module(package_name)
    mod_file = getattr(mod, "__file__", "") or ""
    if mod_file:
        mod_abs = os.path.abspath(mod_file)
        result["module_file"] = mod_abs
        try:
            if os.path.commonpath([cwd, mod_abs]) == cwd:
                result["cwd_shadow_imported"] = True
        except ValueError:
            pass
    ver = getattr(mod, "__version__", "")
    if not isinstance(ver, str) or not ver.strip():
        try:
            ver = importlib.metadata.version(package_name)
        except importlib.metadata.PackageNotFoundError:
            ver = ""
    result["package_version"] = str(ver).strip()
    result["import_ok"] = True
except Exception as exc:
    result["import_error"] = f"{type(exc).__name__}: {exc}"

sys.stdout.write(json.dumps(result))
"""


@dataclass(frozen=True)
class WheelPluginSmokeReport:
    """Structured receipt for an isolated wheel + plugin smoke probe."""

    schema_version: str = SCHEMA_VERSION
    checked_utc: str = ""
    package_name: str = ""
    ok: bool = False
    import_ok: bool = False
    import_error: str = ""
    package_version: str = ""
    module_file: str = ""
    isolated: bool = False
    no_user_site: bool = False
    cwd: str = ""
    cwd_shadow_present: bool = False
    cwd_shadow_imported: bool = False
    plugin_dir: str = ""
    parity_ok: bool = True
    manifest_versions: dict[str, str] = field(default_factory=dict)
    missing_manifests: list[str] = field(default_factory=list)
    mismatched_manifests: list[dict[str, str]] = field(default_factory=list)
    corrupt_manifests: list[dict[str, str]] = field(default_factory=list)
    returncode: int = 0
    stderr: str = ""
    receipt_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize the report to a plain JSON-compatible dictionary."""
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _build_isolated_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONNOUSERSITE"] = "1"
    env.pop("PYTHONPATH", None)
    return env


def _detect_cwd_shadow(cwd: Path, package_name: str) -> bool:
    top_level = package_name.split(".", 1)[0]
    if not top_level:
        return False
    pkg_dir = cwd / top_level
    pkg_file = cwd / f"{top_level}.py"
    return (pkg_dir.is_dir() and (pkg_dir / "__init__.py").is_file()) or pkg_file.is_file()


def _check_plugin_manifest_parity(
    plugin_dir: Path | None,
    expected_version: str,
    manifest_relpaths: tuple[Path, ...],
) -> tuple[bool, dict[str, str], list[str], list[dict[str, str]], list[dict[str, str]]]:
    if plugin_dir is None:
        return True, {}, [], [], []

    manifest_versions: dict[str, str] = {}
    missing_manifests: list[str] = []
    mismatched_manifests: list[dict[str, str]] = []
    corrupt_manifests: list[dict[str, str]] = []
    found_any = False

    for rel in manifest_relpaths:
        manifest_path = plugin_dir / rel
        rel_str = rel.as_posix()
        if not manifest_path.is_file():
            missing_manifests.append(rel_str)
            continue
        found_any = True
        try:
            raw = manifest_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            corrupt_manifests.append({"manifest": rel_str, "error": str(exc)})
            continue
        if not isinstance(data, dict):
            corrupt_manifests.append(
                {
                    "manifest": rel_str,
                    "error": f"expected JSON object root, got {type(data).__name__}",
                }
            )
            continue
        found_ver = str(data.get("version") or "").strip()
        manifest_versions[rel_str] = found_ver
        if expected_version and found_ver != expected_version:
            mismatched_manifests.append(
                {
                    "manifest": rel_str,
                    "expected": expected_version,
                    "actual": found_ver,
                }
            )
        elif not found_ver:
            mismatched_manifests.append(
                {
                    "manifest": rel_str,
                    "expected": expected_version,
                    "actual": "",
                }
            )

    parity_ok = found_any and not corrupt_manifests and not mismatched_manifests
    return (
        parity_ok,
        manifest_versions,
        missing_manifests,
        mismatched_manifests,
        corrupt_manifests,
    )


def run_isolated_wheel_plugin_smoke(
    *,
    package_name: str = "fractalpus",
    plugin_dir: Path | str | None = None,
    extra_pythonpath: list[Path | str] | tuple[Path | str, ...] = (),
    cwd: Path | str | None = None,
    python_executable: str | None = None,
    output_path: Path | str | None = None,
    timeout_s: float = 30.0,
    manifest_relpaths: tuple[Path, ...] = DEFAULT_MANIFEST_RELPATHS,
) -> WheelPluginSmokeReport:
    """Run an isolated ``python -I`` import and plugin manifest parity smoke probe."""
    checked_utc = _utc_now_iso()
    py_exe = python_executable or sys.executable
    plugin_path = Path(plugin_dir) if plugin_dir is not None else None
    extra_paths = [str(Path(p).resolve()) for p in extra_pythonpath if str(p).strip()]
    temp_dir_ctx: tempfile.TemporaryDirectory[str] | None = None

    if cwd is None:
        temp_dir_ctx = tempfile.TemporaryDirectory(prefix="fractalpus-smoke-")
        probe_cwd = Path(temp_dir_ctx.name)
    else:
        probe_cwd = Path(cwd)

    try:
        cwd_shadow_present = _detect_cwd_shadow(probe_cwd, package_name)
        payload = json.dumps({"package_name": package_name, "extra_paths": extra_paths})
        cmd = [py_exe, "-I", "-c", _ISOLATED_PROBE_SCRIPT, payload]
        proc = subprocess.run(
            cmd,
            cwd=str(probe_cwd),
            env=_build_isolated_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        report = WheelPluginSmokeReport(
            checked_utc=checked_utc,
            package_name=package_name,
            ok=False,
            import_ok=False,
            import_error=f"TimeoutExpired: probe exceeded {timeout_s}s",
            cwd=str(probe_cwd),
            cwd_shadow_present=_detect_cwd_shadow(probe_cwd, package_name),
            plugin_dir=str(plugin_path) if plugin_path is not None else "",
            parity_ok=plugin_path is None,
            returncode=-1,
            stderr=str(exc),
        )
        if output_path is not None:
            out_file = Path(output_path)
            atomic_write_json(out_file, report.to_dict())
            report = WheelPluginSmokeReport(**{**report.to_dict(), "receipt_path": str(out_file)})
        return report
    finally:
        if temp_dir_ctx is not None:
            temp_dir_ctx.cleanup()

    parsed: dict[str, Any] = {}
    parse_error = ""
    if proc.stdout.strip():
        try:
            loaded = json.loads(proc.stdout.strip())
            if isinstance(loaded, dict):
                parsed = loaded
            else:
                parse_error = f"Expected JSON object from probe, got {type(loaded).__name__}"
        except json.JSONDecodeError as exc:
            parse_error = f"Invalid JSON from probe: {exc}"
    else:
        parse_error = f"Empty stdout from isolated probe (exit={proc.returncode})"

    import_ok = bool(parsed.get("import_ok", False)) and proc.returncode == 0 and not parse_error
    import_error = str(parsed.get("import_error") or parse_error or "")
    package_version = str(parsed.get("package_version") or "").strip()
    module_file = str(parsed.get("module_file") or "")
    isolated = bool(parsed.get("isolated", False))
    no_user_site = bool(parsed.get("no_user_site", False))
    cwd_shadow_imported = bool(parsed.get("cwd_shadow_imported", False))

    (
        parity_ok,
        manifest_versions,
        missing_manifests,
        mismatched_manifests,
        corrupt_manifests,
    ) = _check_plugin_manifest_parity(plugin_path, package_version, manifest_relpaths)

    overall_ok = (
        import_ok
        and isolated
        and no_user_site
        and not cwd_shadow_imported
        and parity_ok
    )

    receipt_path_str = ""
    report = WheelPluginSmokeReport(
        checked_utc=checked_utc,
        package_name=package_name,
        ok=overall_ok,
        import_ok=import_ok,
        import_error=import_error,
        package_version=package_version,
        module_file=module_file,
        isolated=isolated,
        no_user_site=no_user_site,
        cwd=str(probe_cwd),
        cwd_shadow_present=cwd_shadow_present,
        cwd_shadow_imported=cwd_shadow_imported,
        plugin_dir=str(plugin_path) if plugin_path is not None else "",
        parity_ok=parity_ok,
        manifest_versions=manifest_versions,
        missing_manifests=missing_manifests,
        mismatched_manifests=mismatched_manifests,
        corrupt_manifests=corrupt_manifests,
        returncode=proc.returncode,
        stderr=(proc.stderr or "").strip(),
        receipt_path=receipt_path_str,
    )
    if output_path is not None:
        out_file = Path(output_path)
        receipt_data = report.to_dict()
        receipt_data["receipt_path"] = str(out_file)
        atomic_write_json(out_file, receipt_data)
        report = WheelPluginSmokeReport(**receipt_data)
    return report
