#!/usr/bin/env python3
"""Offline sterile wheel build, install, import-origin, and CLI smoke gate.

Builds (or accepts) a Fractalpus wheel, installs it offline with
``--no-deps --no-index`` into a fresh isolated virtual environment outside the
repository tree, verifies critical modules resolve strictly from the venv's
``site-packages`` (never from ``repo_root``), and executes core CLI smoke
commands from an empty working directory with a sterile environment.

Pure Python 3.10+ standard library only. Cross-OS (Windows/Linux/macOS).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import venv
import zipfile
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = "1.0"

CRITICAL_IMPORTS: tuple[str, ...] = (
    "fractalpus",
    "fractalpus.cli",
    "fractalpus.disk_guard",
    "fractalpus.consolidation.sleep_engine",
    "fractalpus.ghost_hands",
    "fractalpus.rsi",
    "fractalpus.rsi.immutable_rails",
    "fractalpus.smartscripts.fleet_ops",
    "fractalpus._paths",
    "fractalpus.memory_rollup",
    "fractalpus.world_fabric",
    "fractalpus.hud",
    "fractalpus.crucibles",
)

_EXCERPT_LIMIT = 500
_FORBIDDEN_OUTPUT_TOKENS: tuple[str, ...] = (
    "ModuleNotFoundError",
    "module_unavailable",
)
_PACKAGING_ROOT_FILES: tuple[str, ...] = (
    "pyproject.toml",
    "README.md",
    "LICENSE",
    "plugin.json",
    "mcp_config.json",
    "fractalpus.config.json",
    "fractalpus.config.schema.json",
    "hooks.json",
)
_PACKAGING_ROOT_DIRS: tuple[str, ...] = (
    "fractalpus",
    "hooks",
    "scripts",
    "skills",
    "rules",
    "pcp",
    "templates",
    "examples",
    "assets",
)
_STAGING_IGNORE_PATTERNS: tuple[str, ...] = (
    "__pycache__",
    ".pytest_cache",
    "*.pyc",
    "*.pyo",
    ".ops",
    ".git",
    "build",
    "dist",
    "*.egg-info",
)

_IMPORT_PROBE_SCRIPT = (
    "import importlib, json, sys, sysconfig\n"
    "modules = json.loads(sys.argv[1])\n"
    "paths = sysconfig.get_paths()\n"
    "site_packages = []\n"
    "for key in ('purelib', 'platlib'):\n"
    "    val = paths.get(key)\n"
    "    if val and val not in site_packages:\n"
    "        site_packages.append(val)\n"
    "results = []\n"
    "for name in modules:\n"
    "    try:\n"
    "        mod = importlib.import_module(name)\n"
    "        results.append({\n"
    "            'module': name,\n"
    "            'imported': True,\n"
    "            'module_file': getattr(mod, '__file__', None),\n"
    "            'error': None,\n"
    "        })\n"
    "    except Exception as exc:\n"
    "        results.append({\n"
    "            'module': name,\n"
    "            'imported': False,\n"
    "            'module_file': None,\n"
    "            'error': f'{type(exc).__name__}: {exc}',\n"
    "        })\n"
    "scripts_modules = sorted(\n"
    "    m for m in sys.modules if m == 'scripts' or m.startswith('scripts.')\n"
    ")\n"
    "print(json.dumps({'site_packages': site_packages, 'results': results, 'scripts_modules': scripts_modules}))\n"
)


def _is_within_dir(target: Path, parent: Path) -> bool:
    """Return True if target resolves inside parent (or equals it); safe cross-drive."""
    try:
        target_norm = os.path.normcase(str(target.resolve()))
        parent_norm = os.path.normcase(str(parent.resolve()))
        return os.path.commonpath([target_norm, parent_norm]) == parent_norm
    except (ValueError, OSError):
        return False


def _excerpt(text: str, limit: int = _EXCERPT_LIMIT) -> str:
    """Return a bounded excerpt suitable for structured JSON receipts."""
    stripped = (text or "").strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[: limit - 3] + "..."


def _venv_scripts_dir(venv_dir: Path) -> Path:
    """Return the venv executable directory (`Scripts` on Windows, `bin` on POSIX)."""
    scripts_dir = venv_dir / "Scripts"
    bin_dir = venv_dir / "bin"
    if scripts_dir.is_dir():
        return scripts_dir
    if bin_dir.is_dir():
        return bin_dir
    return scripts_dir if os.name == "nt" else bin_dir


def _resolve_venv_python(venv_dir: Path) -> Path | None:
    """Locate the Python interpreter inside a virtual environment."""
    candidates = (
        (
            venv_dir / "Scripts" / "python.exe",
            venv_dir / "Scripts" / "python",
            venv_dir / "bin" / "python",
            venv_dir / "bin" / "python3",
        )
        if os.name == "nt"
        else (
            venv_dir / "bin" / "python",
            venv_dir / "bin" / "python3",
            venv_dir / "Scripts" / "python.exe",
            venv_dir / "Scripts" / "python",
        )
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def _resolve_venv_fractalpus(venv_dir: Path) -> Path | None:
    """Locate the installed `fractalpus` console script inside a virtual environment."""
    candidates = (
        (
            venv_dir / "Scripts" / "fractalpus.exe",
            venv_dir / "Scripts" / "fractalpus",
            venv_dir / "bin" / "fractalpus",
        )
        if os.name == "nt"
        else (
            venv_dir / "bin" / "fractalpus",
            venv_dir / "Scripts" / "fractalpus.exe",
            venv_dir / "Scripts" / "fractalpus",
        )
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def _remove_tree(path: Path) -> None:
    """Best-effort recursive cleanup handling read-only files on Windows."""

    def _on_error(func: Any, target: str, _exc_info: Any) -> None:
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    if path.exists():
        shutil.rmtree(path, onerror=_on_error)


def _run_subprocess(
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout_s: int = 120,
) -> tuple[int, str, str]:
    """Execute a subprocess with UTF-8 decoding and timeout handling."""
    cmd_list = [str(part) for part in command]
    try:
        proc = subprocess.run(
            cmd_list,
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        err = exc.stderr if isinstance(exc.stderr, str) else ""
        timeout_msg = f"Command timed out after {timeout_s}s: {cmd_list}"
        combined_err = f"{err}\n{timeout_msg}".strip() if err else timeout_msg
        return 124, out, combined_err
    except OSError as exc:
        return 127, "", f"Failed to execute command {cmd_list}: {exc}"


def validate_import_origin(
    module_name: str,
    module_file: str | None,
    *,
    site_packages_dirs: Sequence[Path],
    repo_root: Path,
    staged_src: Path | None = None,
) -> dict[str, Any]:
    """Validate that an imported module came from venv site-packages, never repo_root or staged_src."""
    raw_file = (module_file or "").strip() if isinstance(module_file, str) else ""
    if not raw_file:
        return {
            "module": module_name,
            "ok": False,
            "module_file": None,
            "in_site_packages": False,
            "in_repo_root": False,
            "in_staged_src": False,
            "error": "missing module __file__",
        }

    resolved_file = Path(raw_file).resolve()
    resolved_repo = Path(repo_root).resolve()
    resolved_sites = [Path(p).resolve() for p in site_packages_dirs]

    in_site_packages = any(_is_within_dir(resolved_file, site_dir) for site_dir in resolved_sites)
    in_repo_root = _is_within_dir(resolved_file, resolved_repo)
    in_staged_src = staged_src is not None and _is_within_dir(
        resolved_file, Path(staged_src).resolve()
    )

    reasons: list[str] = []
    if not in_site_packages:
        reasons.append("module origin is outside venv site-packages")
    if in_repo_root:
        reasons.append("module origin is inside repo_root")
    if in_staged_src:
        reasons.append("module origin is inside staged_src")

    return {
        "module": module_name,
        "ok": in_site_packages and not in_repo_root and not in_staged_src,
        "module_file": str(resolved_file),
        "in_site_packages": in_site_packages,
        "in_repo_root": in_repo_root,
        "in_staged_src": in_staged_src,
        "error": "; ".join(reasons) if reasons else None,
    }


def detect_scripts_leakage(module_names: Sequence[str]) -> dict[str, Any]:
    """Fail closed if any top-level ``scripts`` or ``scripts.*`` module leaked into sys.modules."""
    leaked = sorted(
        {
            str(name)
            for name in module_names
            if isinstance(name, str) and (name == "scripts" or name.startswith("scripts."))
        }
    )
    return {
        "ok": len(leaked) == 0,
        "leaked_modules": leaked,
        "error": f"scripts leakage detected in sys.modules: {', '.join(leaked)}" if leaked else None,
    }


def _discover_wheel_package_data(wheel_path: Path) -> list[str]:
    """Derive non-code package data entries dynamically from a wheel archive."""
    data_entries: list[str] = []
    with zipfile.ZipFile(wheel_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/")
            if not name.startswith("fractalpus/"):
                continue
            parts = name.split("/")
            if "__pycache__" in parts or any(p.endswith(".dist-info") for p in parts):
                continue
            if name.endswith((".py", ".pyc", ".pyo")):
                continue
            data_entries.append(name)
    return sorted(set(data_entries))


def validate_package_data(
    site_packages_dirs: Sequence[Path],
    expected_relative_paths: Sequence[str] | None = None,
    *,
    wheel_path: Path | None = None,
) -> dict[str, Any]:
    """Verify expected package data files exist inside venv site-packages."""
    resolved_sites = [Path(p).resolve() for p in site_packages_dirs]
    if expected_relative_paths is not None:
        expected = sorted({str(p).replace("\\", "/").lstrip("/") for p in expected_relative_paths if p})
    elif wheel_path is not None and Path(wheel_path).is_file():
        expected = _discover_wheel_package_data(Path(wheel_path).resolve())
    else:
        expected = []

    missing: list[str] = []
    for rel in expected:
        if not any((site_dir / rel).is_file() for site_dir in resolved_sites):
            missing.append(rel)

    return {
        "ok": len(missing) == 0,
        "checked_count": len(expected),
        "missing": missing,
        "error": (
            f"missing package data files in site-packages ({len(missing)}): {', '.join(missing[:10])}"
            if missing
            else None
        ),
    }


def validate_command_result(
    command: Sequence[str],
    *,
    returncode: int,
    stdout: str,
    stderr: str,
    expect_json: bool = False,
) -> dict[str, Any]:
    """Validate a smoke command execution result; fail closed on errors or bad JSON."""
    cmd_list = [str(part) for part in command]
    out_text = stdout if isinstance(stdout, str) else ""
    err_text = stderr if isinstance(stderr, str) else ""
    errors: list[str] = []

    if returncode != 0:
        errors.append(f"non-zero exit code: {returncode}")

    combined = f"{out_text}\n{err_text}"
    for token in _FORBIDDEN_OUTPUT_TOKENS:
        if token in combined:
            errors.append(f"forbidden token detected in output: {token}")

    if expect_json:
        try:
            json.loads(out_text)
        except (ValueError, TypeError) as exc:
            errors.append(f"stdout is not valid JSON: {exc}")

    return {
        "command": cmd_list,
        "ok": len(errors) == 0,
        "returncode": int(returncode),
        "expect_json": bool(expect_json),
        "errors": errors,
        "error": "; ".join(errors) if errors else None,
        "stdout_excerpt": _excerpt(out_text),
        "stderr_excerpt": _excerpt(err_text),
    }


def build_sterile_env(
    venv_dir: Path,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Construct a sterile execution env isolated to ``venv_dir``."""
    env = dict(os.environ if base_env is None else base_env)
    scripts_dir = str(_venv_scripts_dir(venv_dir))

    existing_path = env.pop("PATH", None)
    if existing_path is None:
        for key in list(env):
            if key.upper() == "PATH":
                existing_path = env.pop(key)
                break

    env["PATH"] = f"{scripts_dir}{os.pathsep}{existing_path}" if existing_path else scripts_dir
    env["PYTHONPATH"] = ""
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["VIRTUAL_ENV"] = str(venv_dir)
    return env


def _stage_packaging_source(repo_root: Path, staged_src: Path) -> Path:
    """Copy minimal packaging inputs from repo_root into staged_src without mutating repo_root."""
    staged_src.mkdir(parents=True, exist_ok=True)
    ignore_fn = shutil.ignore_patterns(*_STAGING_IGNORE_PATTERNS)

    for rel_file in _PACKAGING_ROOT_FILES:
        src_file = repo_root / rel_file
        if src_file.is_file():
            shutil.copy2(src_file, staged_src / rel_file)

    for rel_dir in _PACKAGING_ROOT_DIRS:
        src_dir = repo_root / rel_dir
        if src_dir.is_dir():
            shutil.copytree(
                src_dir,
                staged_src / rel_dir,
                ignore=ignore_fn,
                dirs_exist_ok=True,
            )

    return staged_src.resolve()


def _build_or_resolve_wheel(
    *,
    repo_root: Path,
    wheel_path: Path | None,
    wheel_dir: Path,
    staged_src_dir: Path,
    timeout_s: int,
) -> tuple[Path | None, Path | None, list[str]]:
    """Use a supplied wheel or build exactly one wheel offline from a clean staged source copy."""
    if wheel_path is not None:
        candidate = Path(wheel_path).resolve()
        if not candidate.is_file():
            return None, None, [f"supplied wheel does not exist: {candidate}"]
        if candidate.suffix.lower() != ".whl":
            return None, None, [f"supplied wheel must end with .whl: {candidate}"]
        return candidate, None, []

    staged_src = _stage_packaging_source(repo_root, staged_src_dir)
    wheel_dir.mkdir(parents=True, exist_ok=True)
    pip_env = dict(os.environ)
    for key in list(pip_env):
        if key.upper() == "PYTHONPATH":
            pip_env.pop(key, None)
    pip_env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"

    primary_cmd = [
        sys.executable,
        "-m",
        "pip",
        "wheel",
        "--no-deps",
        "--no-build-isolation",
        "--wheel-dir",
        str(wheel_dir),
        str(staged_src),
    ]
    rc, out, err = _run_subprocess(primary_cmd, cwd=staged_src, env=pip_env, timeout_s=timeout_s)
    if rc != 0:
        primary_err = _excerpt(err or out)
        # Clean any partial files before invoking the staged build backend directly.
        for leftover in wheel_dir.iterdir():
            if leftover.is_file() or leftover.is_symlink():
                leftover.unlink(missing_ok=True)
            elif leftover.is_dir():
                _remove_tree(leftover)

        fallback_env = dict(pip_env)
        fallback_env["PYTHONPATH"] = str(staged_src / "fractalpus")
        fallback_cmd = [
            sys.executable,
            "-B",
            "-c",
            (
                "import sys; "
                "import _build_backend as bb; "
                "print(bb.build_wheel(sys.argv[1]))"
            ),
            str(wheel_dir),
        ]
        fb_rc, fb_out, fb_err = _run_subprocess(
            fallback_cmd,
            cwd=staged_src,
            env=fallback_env,
            timeout_s=timeout_s,
        )
        if fb_rc != 0:
            return None, staged_src, [
                f"wheel build failed (pip rc={rc}: {primary_err}; "
                f"fallback rc={fb_rc}: {_excerpt(fb_err or fb_out)})"
            ]

    built_wheels = sorted(wheel_dir.glob("*.whl"))
    if len(built_wheels) != 1:
        names = [p.name for p in built_wheels]
        return (
            None,
            staged_src,
            [f"expected exactly 1 wheel in {wheel_dir}, found {len(built_wheels)}: {names}"],
        )
    return built_wheels[0].resolve(), staged_src, []


def _create_venv_and_install_wheel(
    *,
    tmp_root: Path,
    whl_path: Path,
    timeout_s: int,
) -> tuple[Path | None, Path | None, list[str]]:
    """Create an isolated venv and install ``whl_path`` offline with --no-deps --no-index."""
    pip_env = dict(os.environ)
    for key in list(pip_env):
        if key.upper() == "PYTHONPATH":
            pip_env.pop(key, None)
    pip_env["PYTHONNOUSERSITE"] = "1"
    pip_env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"

    venv_dir = tmp_root / "venv"
    fast_err: str
    try:
        venv.EnvBuilder(with_pip=False).create(venv_dir)
        venv_python = _resolve_venv_python(venv_dir)
        if venv_python is None:
            fast_err = f"could not locate python inside {venv_dir}"
        else:
            install_cmd = [
                sys.executable,
                "-m",
                "pip",
                "--python",
                str(venv_python),
                "install",
                "--no-deps",
                "--no-index",
                "--ignore-installed",
                str(whl_path),
            ]
            rc, out, err = _run_subprocess(install_cmd, env=pip_env, timeout_s=timeout_s)
            if rc == 0:
                return venv_dir, venv_python, []
            fast_err = f"pip install --python rc={rc}: {_excerpt(err or out)}"
    except Exception as exc:
        fast_err = f"{type(exc).__name__}: {exc}"

    # Fallback: create a self-contained venv with pip and install via its own interpreter.
    venv_fallback = tmp_root / "venv_with_pip"
    try:
        venv.EnvBuilder(with_pip=True).create(venv_fallback)
        fb_python = _resolve_venv_python(venv_fallback)
        if fb_python is None:
            return None, None, [
                f"venv install failed (fast: {fast_err}; "
                f"fallback: could not locate python inside {venv_fallback})"
            ]
        fb_cmd = [
            str(fb_python),
            "-m",
            "pip",
            "install",
            "--no-deps",
            "--no-index",
            "--ignore-installed",
            str(whl_path),
        ]
        fb_rc, fb_out, fb_err = _run_subprocess(fb_cmd, env=pip_env, timeout_s=timeout_s)
        if fb_rc != 0:
            return None, None, [
                f"venv install failed (fast: {fast_err}; "
                f"fallback rc={fb_rc}: {_excerpt(fb_err or fb_out)})"
            ]
        return venv_fallback, fb_python, []
    except Exception as exc:
        return None, None, [
            f"venv install failed (fast: {fast_err}; "
            f"fallback: {type(exc).__name__}: {exc})"
        ]


def run_wheel_smoke_gate(
    *,
    repo_root: Path,
    wheel_path: Path | None = None,
    modules: Sequence[str] | None = None,
    keep_temp: bool = False,
    timeout_s: int = 120,
) -> dict[str, Any]:
    """Run the full offline sterile wheel smoke gate and return a structured receipt."""
    start = time.monotonic()
    resolved_repo = Path(repo_root).resolve()
    target_modules = tuple(modules) if modules is not None else CRITICAL_IMPORTS

    errors: list[str] = []
    imports_report: list[dict[str, Any]] = []
    commands_report: list[dict[str, Any]] = []
    site_packages_strs: list[str] = []
    scripts_leakage_report: dict[str, Any] = {
        "ok": True,
        "leaked_modules": [],
        "error": None,
    }
    package_data_report: dict[str, Any] = {
        "ok": True,
        "checked_count": 0,
        "missing": [],
        "error": None,
    }
    resolved_wheel: Path | None = None
    venv_python: Path | None = None
    empty_cwd: Path | None = None
    tmp_root: Path | None = None

    def _finish() -> dict[str, Any]:
        elapsed_ms = int(round((time.monotonic() - start) * 1000))
        ok = (
            len(errors) == 0
            and len(imports_report) == len(target_modules)
            and all(bool(item.get("ok")) for item in imports_report)
            and bool(scripts_leakage_report.get("ok"))
            and bool(package_data_report.get("ok"))
            and len(commands_report) > 0
            and all(bool(item.get("ok")) for item in commands_report)
        )
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": ok,
            "wheel_path": str(resolved_wheel) if resolved_wheel is not None else None,
            "venv_python": str(venv_python) if venv_python is not None else None,
            "site_packages": site_packages_strs,
            "empty_cwd": str(empty_cwd) if empty_cwd is not None else None,
            "temp_root": str(tmp_root) if tmp_root is not None else None,
            "imports": imports_report,
            "scripts_leakage": scripts_leakage_report,
            "package_data": package_data_report,
            "commands": commands_report,
            "elapsed_ms": elapsed_ms,
            "errors": errors,
        }

    if not target_modules:
        errors.append("no target modules specified")
        return _finish()

    if not resolved_repo.is_dir():
        errors.append(f"repo_root does not exist or is not a directory: {resolved_repo}")
        return _finish()

    try:
        tmp_root = Path(tempfile.mkdtemp(prefix="fractalpus-wheel-smoke-")).resolve()
        if _is_within_dir(tmp_root, resolved_repo):
            errors.append(f"temp_root must be strictly outside repo_root: {tmp_root}")
            return _finish()

        wheel_dir = tmp_root / "wheels"
        staged_src_dir = tmp_root / "src"
        empty_cwd = tmp_root / "empty_cwd"
        empty_cwd.mkdir(parents=True, exist_ok=True)

        resolved_wheel, staged_src, wheel_errors = _build_or_resolve_wheel(
            repo_root=resolved_repo,
            wheel_path=wheel_path,
            wheel_dir=wheel_dir,
            staged_src_dir=staged_src_dir,
            timeout_s=timeout_s,
        )
        if wheel_errors or resolved_wheel is None:
            errors.extend(wheel_errors or ["failed to produce or resolve wheel"])
            return _finish()

        active_venv_dir, venv_python, install_errors = _create_venv_and_install_wheel(
            tmp_root=tmp_root,
            whl_path=resolved_wheel,
            timeout_s=timeout_s,
        )
        if install_errors or active_venv_dir is None or venv_python is None:
            errors.extend(install_errors or ["failed to install wheel into isolated venv"])
            return _finish()

        venv_fractalpus = _resolve_venv_fractalpus(active_venv_dir)
        sterile_env = build_sterile_env(active_venv_dir)

        probe_cmd = [
            str(venv_python),
            "-B",
            "-c",
            _IMPORT_PROBE_SCRIPT,
            json.dumps(list(target_modules)),
        ]
        probe_rc, probe_out, probe_err = _run_subprocess(
            probe_cmd,
            cwd=empty_cwd,
            env=sterile_env,
            timeout_s=timeout_s,
        )
        if probe_rc != 0:
            errors.append(
                f"import probe failed with rc={probe_rc}: {_excerpt(probe_err or probe_out)}"
            )
            return _finish()

        try:
            probe_payload = json.loads(probe_out)
        except (ValueError, TypeError) as exc:
            errors.append(f"import probe emitted invalid JSON: {exc}")
            return _finish()

        raw_sites = probe_payload.get("site_packages")
        if not isinstance(raw_sites, list) or not raw_sites:
            errors.append("import probe did not report any venv site-packages directories")
            return _finish()

        site_packages_paths = [Path(p).resolve() for p in raw_sites if isinstance(p, str) and p]
        site_packages_strs = [str(p) for p in site_packages_paths]
        if not site_packages_paths:
            errors.append("import probe reported empty site-packages paths")
            return _finish()

        raw_results = probe_payload.get("results")
        if not isinstance(raw_results, list):
            errors.append("import probe payload missing results list")
            return _finish()

        by_module: dict[str, dict[str, Any]] = {}
        for entry in raw_results:
            if isinstance(entry, dict) and isinstance(entry.get("module"), str):
                by_module[entry["module"]] = entry

        for mod_name in target_modules:
            entry = by_module.get(mod_name)
            if entry is None:
                record = {
                    "module": mod_name,
                    "ok": False,
                    "module_file": None,
                    "in_site_packages": False,
                    "in_repo_root": False,
                    "error": "missing from import probe output",
                }
            elif not entry.get("imported"):
                record = {
                    "module": mod_name,
                    "ok": False,
                    "module_file": None,
                    "in_site_packages": False,
                    "in_repo_root": False,
                    "error": str(entry.get("error") or "import failed"),
                }
            else:
                record = validate_import_origin(
                    mod_name,
                    entry.get("module_file"),
                    site_packages_dirs=site_packages_paths,
                    repo_root=resolved_repo,
                    staged_src=staged_src,
                )
            imports_report.append(record)
            if not record["ok"]:
                errors.append(f"import check failed for {mod_name}: {record['error']}")

        raw_scripts_mods = probe_payload.get("scripts_modules")
        scripts_leakage_report = detect_scripts_leakage(
            raw_scripts_mods if isinstance(raw_scripts_mods, list) else []
        )
        if not scripts_leakage_report["ok"]:
            errors.append(str(scripts_leakage_report["error"]))

        package_data_report = validate_package_data(
            site_packages_paths,
            wheel_path=resolved_wheel,
        )
        if not package_data_report["ok"]:
            errors.append(str(package_data_report["error"]))

        if venv_fractalpus is None:
            errors.append(f"could not locate fractalpus CLI entrypoint in {active_venv_dir}")
            return _finish()

        smoke_specs: list[tuple[list[str], bool]] = [
            ([str(venv_fractalpus), "--version"], False),
            ([str(venv_fractalpus), "doctor", "--json"], True),
            ([str(venv_fractalpus), "rsi", "--help"], False),
            ([str(venv_fractalpus), "hands", "--help"], False),
            (
                [
                    str(venv_python),
                    "-B",
                    "-m",
                    "fractalpus.rsi.immutable_rails",
                    "--self-check",
                    "--json",
                ],
                True,
            ),
        ]

        for cmd, expect_json in smoke_specs:
            rc, out, err = _run_subprocess(
                cmd,
                cwd=empty_cwd,
                env=sterile_env,
                timeout_s=timeout_s,
            )
            validated = validate_command_result(
                cmd,
                returncode=rc,
                stdout=out,
                stderr=err,
                expect_json=expect_json,
            )
            commands_report.append(validated)
            if not validated["ok"]:
                errors.append(f"command failed ({' '.join(cmd)}): {validated['error']}")

        return _finish()
    except Exception as exc:
        errors.append(f"unexpected error: {type(exc).__name__}: {exc}")
        return _finish()
    finally:
        if tmp_root is not None and not keep_temp:
            _remove_tree(tmp_root)


def _parse_modules_arg(raw_groups: Sequence[Sequence[str]] | None) -> tuple[str, ...] | None:
    """Flatten repeatable --modules flags and split comma-separated entries."""
    if raw_groups is None:
        return None
    parsed: list[str] = []
    for group in raw_groups:
        for token in group:
            for piece in token.split(","):
                name = piece.strip()
                if name:
                    parsed.append(name)
    return tuple(parsed)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the offline sterile wheel smoke gate for Fractalpus."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--wheel",
        type=Path,
        default=None,
        help="Optional pre-built .whl file path (skips wheel build).",
    )
    parser.add_argument(
        "--modules",
        nargs="+",
        action="append",
        default=None,
        metavar="MOD",
        help="Modules to import-check (repeatable, space- or comma-separated).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON receipt to stdout.",
    )
    parser.add_argument(
        "--keep-temp",
        action="store_true",
        help="Keep the temporary workspace directory after execution.",
    )
    parser.add_argument(
        "--timeout-s",
        type=int,
        default=120,
        help="Per-subprocess timeout in seconds (default: 120).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning 0 iff the wheel smoke gate passed."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    modules = _parse_modules_arg(args.modules)

    receipt = run_wheel_smoke_gate(
        repo_root=args.repo_root,
        wheel_path=args.wheel,
        modules=modules,
        keep_temp=bool(args.keep_temp),
        timeout_s=int(args.timeout_s),
    )

    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        status = "PASS" if receipt["ok"] else "FAIL"
        import_ok = sum(1 for item in receipt["imports"] if item.get("ok"))
        cmd_ok = sum(1 for item in receipt["commands"] if item.get("ok"))
        print(
            f"wheel_smoke_gate: {status} "
            f"(imports={import_ok}/{len(receipt['imports'])}, "
            f"commands={cmd_ok}/{len(receipt['commands'])}, "
            f"elapsed_ms={receipt['elapsed_ms']})"
        )
        if receipt["wheel_path"]:
            print(f"wheel: {receipt['wheel_path']}")
        for err in receipt["errors"]:
            print(f"error: {err}", file=sys.stderr)

    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
