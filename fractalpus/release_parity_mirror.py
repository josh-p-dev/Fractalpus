"""Fast (<5s) pure-Python stdlib pre-release parity mirror for Fractalpus.

Verifies ONLY real user-facing behavioral invariants — zero hardcoded filename
lists, zero doc-count cement, zero duplicated workflow regex gates:

1. ``version_parity``: ``pyproject.toml`` ``[project].version`` == ``plugin.json``
   ``version`` (and matches ``expected_version`` when provided).
2. ``cli_entrypoint_parity``: ``pyproject.toml`` ``[project.scripts]`` defines
   ``fractalpus`` pointing to a real resolvable module & callable attribute
   (AST/file-backed inside ``repo_root`` with zero ``sys.modules`` pollution),
   and every other declared script entrypoint also resolves cleanly.
3. ``package_importability_and_layout``: valid Python package layout under
   ``fractalpus/`` (``__init__.py`` present, entrypoint module and package
   sources parse with zero syntax errors, real importability check).
4. ``zero_secrets_and_ops_leaks``: zero ``.ops/``, ``__pycache__/``, ``.pyc``,
   ``.env``, ``*.gh-capture.*``, or private key/credential paths in tracked
   files or the packaged plugin layout.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "1.0"
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
_REQUIRED_SCRIPT_KEY = "fractalpus"

_ALLOWED_ENV_TEMPLATES: frozenset[str] = frozenset(
    {".env.example", ".env.sample", ".env.template"}
)
_FORBIDDEN_SECRET_NAMES: frozenset[str] = frozenset(
    {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "credentials.json"}
)
_FORBIDDEN_SECRET_SUFFIXES: tuple[str, ...] = (
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    ".gh-capture.png",
    ".gh-capture.mp4",
)
_FORBIDDEN_CACHE_SUFFIXES: tuple[str, ...] = (".pyc", ".pyo")


@dataclass(frozen=True)
class ParityCheckResult:
    """Result of a single invariant check."""

    name: str
    ok: bool
    elapsed_ms: float
    detail: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ParityMirrorReport:
    """Structured JSON-serializable report from ``run_pre_release_parity_mirror``."""

    schema_version: str
    repo_root: str
    expected_version: str
    strict: bool
    ok: bool
    status: str
    exit_code: int
    elapsed_ms: float
    checks: list[dict[str, Any]] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _plugin_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _resolve_repo_root(repo_root: str | Path | None) -> Path:
    if repo_root is not None:
        return Path(repo_root).expanduser().resolve()
    candidate = _plugin_root()
    if (candidate / "pyproject.toml").is_file():
        return candidate
    return Path.cwd().resolve()


def _normalize_version(raw: str | None) -> str | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    return text[1:] if text.startswith("v") and len(text) > 1 and text[1].isdigit() else text


def _parse_toml_fallback(text: str) -> dict[str, Any]:
    """Minimal stdlib-only TOML parser for Python 3.10 covering project and build-system metadata."""
    data: dict[str, Any] = {"project": {"scripts": {}, "dependencies": []}}
    section = ""
    in_array_target: tuple[str, str] | None = None
    array_buf: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if in_array_target is not None:
            array_buf.append(line)
            if "]" in line:
                sec_key, item_key = in_array_target
                in_array_target = None
                joined = " ".join(array_buf)
                body = joined.split("[", 1)[1].rsplit("]", 1)[0]
                data.setdefault(sec_key, {})[item_key] = re.findall(r'["\']([^"\']+)["\']', body)
                array_buf = []
            continue
        sec_match = re.match(r"^\[([^\]]+)\]\s*$", line)
        if sec_match:
            section = sec_match.group(1).strip()
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip().strip('"').strip("'")
        val = val.strip()
        if section == "project":
            if key == "version":
                m = re.match(r'^["\']([^"\']+)["\']', val)
                if m:
                    data["project"]["version"] = m.group(1)
            elif key == "dependencies":
                if "]" in val:
                    body = val.split("[", 1)[1].rsplit("]", 1)[0]
                    data["project"]["dependencies"] = re.findall(r'["\']([^"\']+)["\']', body)
                else:
                    in_array_target = ("project", "dependencies")
                    array_buf = [val]
        elif section == "project.scripts":
            m = re.match(r'^["\']([^"\']+)["\']', val)
            if m:
                data["project"]["scripts"][key] = m.group(1)
        elif section == "build-system":
            bs = data.setdefault("build-system", {})
            if key == "build-backend":
                m = re.match(r'^["\']([^"\']+)["\']', val)
                if m:
                    bs["build-backend"] = m.group(1)
            elif key == "backend-path":
                if "]" in val:
                    body = val.split("[", 1)[1].rsplit("]", 1)[0]
                    bs["backend-path"] = re.findall(r'["\']([^"\']+)["\']', body)
                else:
                    in_array_target = ("build-system", "backend-path")
                    array_buf = [val]
    return data


def _load_pyproject(repo_root: Path) -> tuple[dict[str, Any] | None, str | None]:
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return None, "Missing pyproject.toml"
    try:
        raw_text = pyproject_path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"Unable to read pyproject.toml: {exc}"
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        return _parse_toml_fallback(raw_text), None
    try:
        parsed = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        return None, f"Invalid pyproject.toml: {exc}"
    if not isinstance(parsed, dict):
        return None, "pyproject.toml did not parse as a table"
    return parsed, None


def _resolve_module_file(repo_root: Path, module_name: str) -> Path | None:
    parts = [p for p in module_name.split(".") if p]
    if not parts:
        return None
    mod_file = repo_root.joinpath(*parts).with_suffix(".py")
    if mod_file.is_file():
        return mod_file
    pkg_init = repo_root.joinpath(*parts, "__init__.py")
    if pkg_init.is_file():
        return pkg_init
    return None


def _module_ast_defines_callable_or_attr(tree: ast.Module, symbol: str) -> tuple[bool, bool]:
    """Return ``(found, is_known_callable)`` for top-level *symbol* in *tree*."""
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == symbol:
                return True, True
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == symbol:
                    is_lambda = isinstance(node.value, ast.Lambda)
                    return True, is_lambda or not isinstance(node.value, ast.Constant)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == symbol:
                is_const = isinstance(node.value, ast.Constant)
                return True, not is_const
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if (alias.asname or alias.name) == symbol:
                    return True, True
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if (alias.asname or alias.name.split(".", 1)[0]) == symbol:
                    return True, True
    return False, False


def _is_forbidden_path(rel_path: str, *, allow_test_fixtures: bool = False) -> str | None:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return None
    lower_parts = [p.lower() for p in parts]
    in_tests = allow_test_fixtures and lower_parts[0] in {"tests", "test"}
    if ".ops" in lower_parts and not in_tests:
        return "forbidden_ops_dir"
    if "__pycache__" in lower_parts:
        return "forbidden_pycache_dir"
    name_low = lower_parts[-1]
    if name_low.endswith(_FORBIDDEN_CACHE_SUFFIXES):
        return "forbidden_bytecode_file"
    if (
        name_low == ".env"
        or name_low.startswith(".env.")
        or name_low.endswith(".env")
    ) and name_low not in _ALLOWED_ENV_TEMPLATES:
        return "forbidden_env_file"
    if ".gh-capture." in name_low or any(
        name_low.endswith(sfx) for sfx in _FORBIDDEN_SECRET_SUFFIXES
    ):
        return "forbidden_secret_or_capture_file"
    if name_low in _FORBIDDEN_SECRET_NAMES:
        return "forbidden_credential_file"
    return None


def _check_version_parity(
    repo_root: Path,
    *,
    expected_version: str | None,
) -> ParityCheckResult:
    t0 = time.perf_counter()
    errors: list[str] = []
    evidence: dict[str, Any] = {}

    pyproject, py_err = _load_pyproject(repo_root)
    pyproject_version: str | None = None
    if py_err is not None or pyproject is None:
        errors.append(py_err or "Missing pyproject.toml")
    else:
        project_tbl = pyproject.get("project") if isinstance(pyproject.get("project"), dict) else {}
        raw_pv = project_tbl.get("version")
        pyproject_version = str(raw_pv).strip() if isinstance(raw_pv, str) else None
        if not pyproject_version:
            errors.append("pyproject.toml missing [project].version")
        elif not _SEMVER_RE.match(pyproject_version):
            errors.append(
                f"pyproject.toml [project].version is not valid SemVer: {pyproject_version!r}"
            )

    plugin_path = repo_root / "plugin.json"
    plugin_version: str | None = None
    if not plugin_path.is_file():
        errors.append("Missing plugin.json")
    else:
        try:
            plugin_data = json.loads(plugin_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            errors.append(f"Invalid plugin.json: {exc}")
        else:
            if not isinstance(plugin_data, dict):
                errors.append("plugin.json must contain a JSON object")
            else:
                raw_plv = plugin_data.get("version")
                if not isinstance(raw_plv, str) or not raw_plv.strip():
                    errors.append("plugin.json missing string 'version'")
                else:
                    plugin_version = raw_plv.strip()

    target_version = _normalize_version(expected_version) or pyproject_version or plugin_version
    evidence.update(
        {
            "pyproject_version": pyproject_version,
            "plugin_version": plugin_version,
            "expected_version": target_version,
        }
    )

    if pyproject_version and plugin_version and pyproject_version != plugin_version:
        errors.append(
            f"Version mismatch: pyproject.toml={pyproject_version!r} != plugin.json={plugin_version!r}"
        )
    if target_version and pyproject_version and pyproject_version != target_version:
        errors.append(
            f"Version mismatch: pyproject.toml={pyproject_version!r} != expected={target_version!r}"
        )
    if target_version and plugin_version and plugin_version != target_version:
        errors.append(
            f"Version mismatch: plugin.json={plugin_version!r} != expected={target_version!r}"
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    ok = not errors
    detail = (
        f"Version parity OK ({target_version})."
        if ok
        else "; ".join(errors)
    )
    return ParityCheckResult(
        name="version_parity",
        ok=ok,
        elapsed_ms=elapsed_ms,
        detail=detail,
        errors=errors,
        evidence=evidence,
    )


def _check_cli_entrypoint_parity(repo_root: Path) -> ParityCheckResult:
    t0 = time.perf_counter()
    errors: list[str] = []
    evidence: dict[str, Any] = {}

    pyproject, py_err = _load_pyproject(repo_root)
    scripts: dict[str, Any] = {}
    if py_err is not None or pyproject is None:
        errors.append(py_err or "Missing pyproject.toml")
    else:
        project_tbl = pyproject.get("project") if isinstance(pyproject.get("project"), dict) else {}
        raw_scripts = project_tbl.get("scripts")
        scripts = raw_scripts if isinstance(raw_scripts, dict) else {}

    if not scripts:
        errors.append("pyproject.toml defines no [project.scripts] entrypoints")
    elif _REQUIRED_SCRIPT_KEY not in scripts:
        errors.append(
            f"pyproject.toml [project.scripts] missing required {_REQUIRED_SCRIPT_KEY!r} entrypoint"
        )

    resolved: dict[str, Any] = {}
    for ep_name, ep_spec in scripts.items():
        spec_str = str(ep_spec).strip()
        if ":" not in spec_str:
            errors.append(
                f"Malformed script entrypoint {ep_name!r}: {spec_str!r} (expected module:attr)"
            )
            resolved[ep_name] = {"spec": spec_str, "ok": False, "reason": "malformed"}
            continue
        mod_name, attr_name = spec_str.split(":", 1)
        mod_name = mod_name.strip()
        attr_name = attr_name.strip().split(".", 1)[0]
        mod_file = _resolve_module_file(repo_root, mod_name)
        if mod_file is None:
            errors.append(
                f"Script entrypoint {ep_name!r} points to missing module {mod_name!r}"
            )
            resolved[ep_name] = {"spec": spec_str, "ok": False, "reason": "missing_module"}
            continue
        try:
            source = mod_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(mod_file))
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            rel = mod_file.relative_to(repo_root).as_posix()
            errors.append(f"Script entrypoint module {rel} failed to parse: {exc}")
            resolved[ep_name] = {"spec": spec_str, "ok": False, "reason": "parse_error"}
            continue
        found, is_callable = _module_ast_defines_callable_or_attr(tree, attr_name)
        if not attr_name or not found:
            rel = mod_file.relative_to(repo_root).as_posix()
            errors.append(
                f"Script entrypoint {ep_name!r} references missing symbol {attr_name!r} in {rel}"
            )
            resolved[ep_name] = {"spec": spec_str, "ok": False, "reason": "missing_symbol"}
            continue
        if not is_callable:
            rel = mod_file.relative_to(repo_root).as_posix()
            errors.append(
                f"Script entrypoint {ep_name!r} symbol {attr_name!r} in {rel} is a non-callable constant"
            )
            resolved[ep_name] = {"spec": spec_str, "ok": False, "reason": "non_callable"}
            continue
        resolved[ep_name] = {
            "spec": spec_str,
            "ok": True,
            "file": mod_file.relative_to(repo_root).as_posix(),
        }

    evidence["entrypoints"] = resolved
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    ok = not errors
    detail = (
        f"Resolved {len(resolved)} console_script entrypoint(s) cleanly."
        if ok
        else "; ".join(errors)
    )
    return ParityCheckResult(
        name="cli_entrypoint_parity",
        ok=ok,
        elapsed_ms=elapsed_ms,
        detail=detail,
        errors=errors,
        evidence=evidence,
    )


def _collect_package_check_files(repo_root: Path, pkg_dir: Path) -> list[Path]:
    """Collect representative package files to syntax-check quickly (zero hardcoded lists).

    Checks ``fractalpus/*.py`` (top-level package modules) and any entrypoint
    modules declared in ``pyproject.toml`` ``[project.scripts]``, plus any
    dirty/untracked ``fractalpus/**/*.py`` files when running inside a git repo.
    """
    selected: dict[Path, None] = {}
    for py_file in sorted(pkg_dir.glob("*.py")):
        if py_file.is_file():
            selected[py_file.resolve()] = None

    pyproject, _err = _load_pyproject(repo_root)
    if isinstance(pyproject, dict):
        proj = pyproject.get("project") if isinstance(pyproject.get("project"), dict) else {}
        scripts = proj.get("scripts") if isinstance(proj.get("scripts"), dict) else {}
        for ep_spec in scripts.values():
            spec_str = str(ep_spec).strip()
            if ":" in spec_str:
                mod_name = spec_str.split(":", 1)[0].strip()
                mod_file = _resolve_module_file(repo_root, mod_name)
                if mod_file is not None:
                    selected[mod_file.resolve()] = None

    if (repo_root / ".git").exists():
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "status", "--porcelain", "--", "fractalpus"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if len(line) < 4:
                    continue
                rel = line[3:].strip()
                if " -> " in rel:
                    rel = rel.split(" -> ", 1)[1].strip()
                if rel.endswith(".py"):
                    cand = repo_root / rel
                    if cand.is_file():
                        selected[cand.resolve()] = None

    return list(selected.keys())


def _check_build_backend(repo_root: Path) -> tuple[list[str], dict[str, Any]]:
    """Validate PEP 517 ``[build-system].build-backend`` in an isolated subprocess."""
    errors: list[str] = []
    evidence: dict[str, Any] = {}
    has_backend_file = (repo_root / "fractalpus" / "_build_backend.py").is_file()
    pyproject, py_err = _load_pyproject(repo_root)
    if py_err is not None or pyproject is None:
        if has_backend_file:
            errors.append(py_err or "Missing pyproject.toml while fractalpus/_build_backend.py exists")
        return errors, evidence

    raw_bs = pyproject.get("build-system")
    bs = raw_bs if isinstance(raw_bs, dict) else {}
    has_backend_key = "build-backend" in bs
    raw_backend = bs.get("build-backend")

    if not has_backend_key and not has_backend_file:
        return errors, evidence

    if not has_backend_key:
        errors.append(
            "pyproject.toml missing [build-system].build-backend while fractalpus/_build_backend.py exists"
        )
        return errors, evidence

    if not isinstance(raw_backend, str) or not raw_backend.strip():
        errors.append("pyproject.toml [build-system].build-backend must be a non-empty string")
        return errors, evidence

    backend_spec = raw_backend.strip()
    raw_bp = bs.get("backend-path", [])
    if not isinstance(raw_bp, list) or not all(isinstance(item, str) for item in raw_bp):
        errors.append("pyproject.toml [build-system].backend-path must be a list of strings")
        return errors, evidence

    backend_paths = [str((repo_root / item).resolve()) for item in raw_bp]
    evidence["build_backend"] = backend_spec
    evidence["backend_path"] = list(raw_bp)

    probe_code = (
        "import importlib, json, os, sys, traceback\n"
        "repo_root, backend_spec, bp_json = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "backend_paths = json.loads(bp_json)\n"
        "norm_root = os.path.normcase(os.path.abspath(repo_root))\n"
        "sys.path[:] = [p for p in sys.path if p != '' and os.path.normcase(os.path.abspath(p)) != norm_root]\n"
        "for bp in reversed(backend_paths):\n"
        "    if bp not in sys.path:\n"
        "        sys.path.insert(0, bp)\n"
        "mod_name, _, obj_path = backend_spec.partition(':')\n"
        "if not mod_name:\n"
        "    print('Empty build-backend module name', file=sys.stderr)\n"
        "    raise SystemExit(2)\n"
        "try:\n"
        "    obj = importlib.import_module(mod_name)\n"
        "    if obj_path:\n"
        "        for attr in obj_path.split('.'):\n"
        "            obj = getattr(obj, attr)\n"
        "except Exception:\n"
        "    traceback.print_exc(limit=3)\n"
        "    raise SystemExit(3)\n"
        "missing = [h for h in ('build_wheel', 'build_sdist') if not callable(getattr(obj, h, None))]\n"
        "if missing:\n"
        "    print(f'build-backend {backend_spec!r} missing callable PEP 517 hook(s): {missing}', file=sys.stderr)\n"
        "    raise SystemExit(4)\n"
    )
    try:
        probe = subprocess.run(
            [sys.executable, "-B", "-c", probe_code, str(repo_root), backend_spec, json.dumps(backend_paths)],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        errors.append(f"PEP 517 build-backend probe failed to execute: {exc}")
        return errors, evidence

    evidence["build_backend_probe_rc"] = probe.returncode
    if probe.returncode != 0:
        err_lines = [ln for ln in (probe.stderr or probe.stdout).strip().splitlines() if ln.strip()]
        err_tail = err_lines[-1] if err_lines else "unknown error"
        errors.append(
            f"PEP 517 build-backend {backend_spec!r} validation failed (exit {probe.returncode}): {err_tail}"
        )
    return errors, evidence


def _check_package_importability_and_layout(repo_root: Path) -> ParityCheckResult:
    t0 = time.perf_counter()
    errors: list[str] = []
    evidence: dict[str, Any] = {}

    pkg_dir = repo_root / "fractalpus"
    if not pkg_dir.is_dir():
        errors.append("Missing fractalpus/ package directory")
    elif not (pkg_dir / "__init__.py").is_file():
        errors.append("Missing fractalpus/__init__.py")
    else:
        parsed_count = 0
        syntax_errors: list[str] = []
        for py_file in _collect_package_check_files(repo_root, pkg_dir):
            parsed_count += 1
            try:
                ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            except (OSError, SyntaxError, UnicodeDecodeError) as exc:
                try:
                    rel = py_file.relative_to(repo_root).as_posix()
                except ValueError:
                    rel = str(py_file)
                syntax_errors.append(f"{rel}: {exc}")
        evidence["package_py_files_parsed"] = parsed_count
        if syntax_errors:
            errors.append(f"Package syntax/read errors: {syntax_errors[:5]}")

    # Check live importability and isolated command discovery in a clean subprocess
    # (removing repo_root and "" from sys.path after importing fractalpus to simulate
    # an installed wheel where repo-root scripts/ is NOT on sys.path).
    cli_py = pkg_dir / "cli.py"
    if not errors and cli_py.is_file() and (pkg_dir / "__init__.py").is_file():
        probe_script = (
            "import importlib, os, sys, traceback\n"
            "repo_root = sys.argv[1]\n"
            "sys.path.insert(0, repo_root)\n"
            "try:\n"
            "    import fractalpus, fractalpus.cli\n"
            "except Exception:\n"
            "    traceback.print_exc(limit=3)\n"
            "    raise SystemExit(1)\n"
            "norm_root = os.path.normcase(os.path.abspath(repo_root))\n"
            "sys.path[:] = [p for p in sys.path if p != '' and os.path.normcase(os.path.abspath(p)) != norm_root]\n"
            "if os.path.isfile(os.path.join(repo_root, 'fractalpus', 'commands', '__init__.py')):\n"
            "    try:\n"
            "        cmd_pkg = importlib.import_module('fractalpus.commands')\n"
            "        if hasattr(cmd_pkg, 'discover_commands'):\n"
            "            cmd_pkg.discover_commands()\n"
            "        if hasattr(cmd_pkg, 'get_discovery_errors'):\n"
            "            disc_errors = cmd_pkg.get_discovery_errors()\n"
            "            if disc_errors:\n"
            "                first = disc_errors[0]\n"
            "                print(f'Command discovery errors ({len(disc_errors)}): {first}', file=sys.stderr)\n"
            "                raise SystemExit(2)\n"
            "    except SystemExit:\n"
            "        raise\n"
            "    except Exception:\n"
            "        traceback.print_exc(limit=4)\n"
            "        raise SystemExit(3)\n"
            "explicit_modules = [\n"
            "    ('fractalpus/commands/intervention_credit_cmd.py', 'fractalpus.commands.intervention_credit_cmd'),\n"
            "    ('fractalpus/routing/canonical_router.py', 'fractalpus.routing.canonical_router'),\n"
            "    ('fractalpus/commands/cli_cells/cascade_router_cell.py', 'fractalpus.commands.cli_cells.cascade_router_cell'),\n"
            "]\n"
            "for rel_path, mod_name in explicit_modules:\n"
            "    if os.path.isfile(os.path.join(repo_root, *rel_path.split('/'))):\n"
            "        try:\n"
            "            importlib.import_module(mod_name)\n"
            "        except Exception:\n"
            "            print(f'Isolated import failed for {mod_name}:', file=sys.stderr)\n"
            "            traceback.print_exc(limit=4)\n"
            "            raise SystemExit(4)\n"
        )
        try:
            import_probe = subprocess.run(
                [sys.executable, "-B", "-c", probe_script, str(repo_root)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            evidence["import_probe_rc"] = import_probe.returncode
            if import_probe.returncode != 0:
                err_lines = [
                    ln for ln in (import_probe.stderr or import_probe.stdout).strip().splitlines() if ln.strip()
                ]
                err_tail = " | ".join(err_lines[-3:]) if err_lines else "unknown error"
                errors.append(
                    f"Package importability probe failed (exit {import_probe.returncode}): {err_tail}"
                )
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"Package importability probe failed to execute: {exc}")

    # Validate PEP 517 build-backend declaration and callable hooks when applicable.
    bb_errors, bb_evidence = _check_build_backend(repo_root)
    evidence.update(bb_evidence)
    errors.extend(bb_errors)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    ok = not errors
    detail = (
        f"Package layout valid ({evidence.get('package_py_files_parsed', 0)} .py files parsed) and importable."
        if ok
        else "; ".join(errors)
    )
    return ParityCheckResult(
        name="package_importability_and_layout",
        ok=ok,
        elapsed_ms=elapsed_ms,
        detail=detail,
        errors=errors,
        evidence=evidence,
    )


def _check_zero_secrets_and_ops_leaks(repo_root: Path) -> ParityCheckResult:
    t0 = time.perf_counter()
    errors: list[str] = []
    warnings: list[str] = []
    evidence: dict[str, Any] = {}

    tracked_leaks: list[str] = []
    git_marker = repo_root / ".git"
    if git_marker.exists():
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), "ls-files"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                tracked = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
                evidence["git_tracked_count"] = len(tracked)
                for rel in tracked:
                    reason = _is_forbidden_path(rel, allow_test_fixtures=True)
                    if reason is not None:
                        tracked_leaks.append(f"{rel} ({reason})")
            else:
                err_tail = (proc.stderr or proc.stdout).strip()
                errors.append(
                    f"Unable to inspect git ls-files (exit {proc.returncode}): "
                    f"{err_tail or 'unknown git error'}"
                )
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"Unable to inspect git ls-files: {exc}")

    packaged_leaks: list[str] = []
    packaged_count = 0
    if (repo_root / "fractalpus" / "_build_backend.py").is_file():
        try:
            from fractalpus import _build_backend as bb

            plugin_files = bb._iter_plugin_files(repo_root)
            packaged_count = len(plugin_files)
            if packaged_count == 0:
                errors.append(
                    "Package payload inspection returned 0 files from _build_backend._iter_plugin_files"
                )
            for rel, _abs_path in plugin_files:
                reason = _is_forbidden_path(rel)
                if reason is not None:
                    packaged_leaks.append(f"{rel} ({reason})")
        except (ImportError, OSError, ValueError, RuntimeError, AttributeError) as exc:
            errors.append(f"Unable to inspect _build_backend payload: {exc}")

    evidence["tracked_leaks"] = tracked_leaks
    evidence["packaged_file_count"] = packaged_count
    evidence["packaged_leaks"] = packaged_leaks

    if tracked_leaks:
        errors.append(f"Forbidden .ops/secret/capture paths tracked in git: {tracked_leaks[:10]}")
    if packaged_leaks:
        errors.append(f"Forbidden .ops/secret/capture paths in package payload: {packaged_leaks[:10]}")

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    ok = not errors
    detail = (
        f"Zero .ops/, secret, capture, or bytecode leaks "
        f"(tracked={evidence.get('git_tracked_count', 0)}, packaged={packaged_count})."
        if ok
        else "; ".join(errors)
    )
    return ParityCheckResult(
        name="zero_secrets_and_ops_leaks",
        ok=ok,
        elapsed_ms=elapsed_ms,
        detail=detail,
        errors=errors,
        warnings=warnings,
        evidence=evidence,
    )


def run_pre_release_parity_mirror(
    repo_root: str | Path | None = None,
    *,
    expected_version: str | None = None,
    strict: bool = False,
) -> ParityMirrorReport:
    """Run all 4 fast (<5s) behavioral pre-release parity mirror checks."""
    t0 = time.perf_counter()
    root = _resolve_repo_root(repo_root)
    norm_expected = _normalize_version(expected_version)

    results = [
        _check_version_parity(root, expected_version=norm_expected),
        _check_cli_entrypoint_parity(root),
        _check_package_importability_and_layout(root),
        _check_zero_secrets_and_ops_leaks(root),
    ]

    failures: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for res in results:
        for err in res.errors:
            failures.append({"check": res.name, "message": err})
        for warn in res.warnings:
            warnings.append({"check": res.name, "message": warn})

    ok = all(r.ok for r in results)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    inferred_expected = norm_expected or str(
        results[0].evidence.get("expected_version") or ""
    )
    return ParityMirrorReport(
        schema_version=SCHEMA_VERSION,
        repo_root=str(root),
        expected_version=inferred_expected,
        strict=bool(strict),
        ok=ok,
        status="ok" if ok else "failed",
        exit_code=0 if ok else 1,
        elapsed_ms=elapsed_ms,
        checks=[r.to_dict() for r in results],
        failures=failures,
        warnings=warnings,
    )


def format_human_report(report: ParityMirrorReport) -> str:
    """Render a concise human-readable summary of *report*."""
    status = "PASS" if report.ok else "FAIL"
    lines = [
        (
            f"Pre-Release Parity Mirror: {status} "
            f"(version={report.expected_version or '<none>'}, elapsed={report.elapsed_ms:.1f}ms, "
            f"failures={len(report.failures)}, warnings={len(report.warnings)})"
        )
    ]
    for chk in report.checks:
        mark = "PASS" if chk.get("ok") else "FAIL"
        lines.append(
            f"  [{mark}] {chk.get('name')} ({chk.get('elapsed_ms', 0):.1f}ms): {chk.get('detail')}"
        )
    if report.failures:
        lines.append("Failures:")
        for fail in report.failures:
            lines.append(f"  - [{fail['check']}] {fail['message']}")
    return "\n".join(lines)


@dataclass(frozen=True)
class LocalParityReport:
    """Structured receipt from the fail-closed Post-Release Local-Parity Gate (3-surface check)."""

    schema_version: str
    tag: str
    expected_version: str
    repo_root: str
    plugin_json_path: str
    native_binary_path: str
    sha256sums_path: str
    skipped: bool
    skip_reason: str
    ok: bool
    status: str
    exit_code: int
    elapsed_ms: float
    checks: list[dict[str, Any]] = field(default_factory=list)
    skews: list[dict[str, Any]] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _is_ci_environment() -> bool:
    for key in ("CI", "GITHUB_ACTIONS", "BUILD_NUMBER", "GITLAB_CI", "CIRCLECI"):
        val = str(os.environ.get(key) or "").strip().lower()
        if val and val not in {"0", "false", "no"}:
            return True
    return False


def _default_installed_plugin_json() -> Path:
    return Path.home() / ".gemini" / "config" / "plugins" / "fractalpus" / "plugin.json"


def _compute_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def _platform_native_candidate_names(
    binary_name: str,
    *,
    system: str | None = None,
    machine: str | None = None,
) -> tuple[str, set[str], set[str]]:
    """Return ``(exact_name, platform_qualified_names, unqualified_fallback_names)``."""
    exact = binary_name.lower()
    sys_norm = (system if system is not None else platform.system()).strip().lower()
    mach_norm = (machine if machine is not None else platform.machine()).strip().lower()

    if sys_norm in {"windows", "win32", "cygwin", "msys"}:
        os_tags: tuple[str, ...] = ("windows",)
        ext = ".exe"
    elif sys_norm in {"darwin", "macos", "osx"}:
        os_tags = ("darwin", "macos")
        ext = ""
    elif sys_norm == "linux":
        os_tags = ("linux",)
        ext = ""
    else:
        os_tags = ()
        ext = ""

    if mach_norm in {"amd64", "x86_64", "x64"}:
        arch_tags: tuple[str, ...] = ("x86_64", "amd64")
    elif mach_norm in {"arm64", "aarch64"}:
        arch_tags = ("arm64", "aarch64")
    else:
        arch_tags = ()

    qualified: set[str] = set()
    for os_tag in os_tags:
        for arch_tag in arch_tags:
            qualified.add(f"fractalpus-native-{os_tag}-{arch_tag}{ext}")

    unqualified: set[str] = {"fractalpus-native", "fractalpus-native.exe"}
    if ext:
        unqualified.add(f"fractalpus-native{ext}")
    return exact, qualified, unqualified


def _read_expected_native_sha256(
    sha256sums_path: Path,
    binary_name: str,
    *,
    system: str | None = None,
    machine: str | None = None,
) -> tuple[str | None, str | None]:
    """Parse SHA256SUMS.txt and return ``(hex_sha256_lower, entry_name)`` for the native binary.

    Match priority:
      1. Exact basename match for ``binary_name`` (case-insensitive).
      2. Active-platform qualified asset name (e.g. ``fractalpus-native-windows-x86_64.exe``,
         ``fractalpus-native-linux-x86_64``, ``fractalpus-native-darwin-arm64``,
         ``fractalpus-native-macos-arm64``).
      3. Unqualified ``fractalpus-native`` / ``fractalpus-native.exe`` fallback.
    """
    try:
        text = sha256sums_path.read_text(encoding="utf-8-sig")
    except OSError:
        return None, None
    exact_name, qualified_names, unqualified_names = _platform_native_candidate_names(
        binary_name,
        system=system,
        machine=machine,
    )
    exact_match: tuple[str, str] | None = None
    qualified_match: tuple[str, str] | None = None
    fallback_match: tuple[str, str] | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        hex_hash, entry = parts[0].strip().lower(), parts[1].strip().lstrip("*")
        if not re.fullmatch(r"[0-9a-f]{64}", hex_hash):
            continue
        entry_base = Path(entry.replace("\\", "/")).name.lower()
        if entry_base == exact_name:
            exact_match = (hex_hash, entry)
            break
        if entry_base in qualified_names and qualified_match is None:
            qualified_match = (hex_hash, entry)
        elif entry_base in unqualified_names and fallback_match is None:
            fallback_match = (hex_hash, entry)
    return exact_match or qualified_match or fallback_match or (None, None)


def _discover_python_interpreters(
    explicit: Sequence[str | Path] | None = None,
) -> list[str]:
    """Discover unique Python interpreters to probe with ``-I``."""
    if explicit is not None:
        seen_exp: set[str] = set()
        out_exp: list[str] = []
        for item in explicit:
            s = str(item).strip()
            if not s:
                continue
            norm = os.path.normcase(os.path.abspath(s))
            if norm not in seen_exp:
                seen_exp.add(norm)
                out_exp.append(s)
        return out_exp

    candidates: list[str] = []
    if sys.executable:
        candidates.append(sys.executable)

    # Reuse canonical multi-Python host discovery (PATH / where.exe / which -a /
    # py -0p / conda / standard install roots) without artificial caps.
    try:
        from fractalpus.upgrade_cells.local_upgrade_plan import (
            discover_local_python_interpreters,
        )

        candidates.extend(discover_local_python_interpreters())
    except (ImportError, OSError, subprocess.SubprocessError):
        pass

    for env_var in ("VIRTUAL_ENV", "CONDA_PREFIX"):
        raw_root = os.environ.get(env_var, "").strip()
        if not raw_root:
            continue
        env_root = Path(raw_root)
        for parts in (
            ("Scripts", "python.exe"),
            ("python.exe",),
            ("bin", "python3"),
            ("bin", "python"),
        ):
            cand_path = env_root.joinpath(*parts)
            if cand_path.is_file():
                candidates.append(str(cand_path))

    for cmd in ("python3", "python"):
        found = shutil.which(cmd)
        if found:
            candidates.append(found)

    seen: set[str] = set()
    unique: list[str] = []
    for cand in candidates:
        if not cand:
            continue
        lower = cand.lower()
        if "windowsapps" in lower and lower.endswith(("python.exe", "python3.exe")):
            continue
        try:
            if not Path(cand).is_file():
                continue
        except OSError:
            continue
        norm = os.path.normcase(os.path.realpath(cand))
        if norm in seen:
            continue
        seen.add(norm)
        unique.append(cand)
    return unique


def _probe_interpreter_version(python_exe: str, *, timeout_s: float = 10.0) -> dict[str, Any]:
    """Run ``python -I`` to read installed ``fractalpus.__version__``."""
    try:
        proc = subprocess.run(
            [
                python_exe,
                "-I",
                "-c",
                "import fractalpus; print(getattr(fractalpus, '__version__', ''))",
            ],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "python": python_exe,
            "ok": False,
            "version": None,
            "returncode": -1,
            "error": str(exc),
        }
    if proc.returncode != 0:
        err_tail = (proc.stderr or proc.stdout).strip().splitlines()
        return {
            "python": python_exe,
            "ok": False,
            "version": None,
            "returncode": proc.returncode,
            "error": err_tail[-1] if err_tail else f"exit={proc.returncode}",
        }
    ver = _normalize_version(proc.stdout.strip())
    return {
        "python": python_exe,
        "ok": True,
        "version": ver,
        "returncode": 0,
        "error": "",
    }


def _find_installed_native_binary(
    repo_root: Path,
    explicit: str | Path | None = None,
) -> Path | None:
    if explicit is not None:
        return Path(explicit).expanduser()
    for name in ("fractalpus-native.exe", "fractalpus-native"):
        found = shutil.which(name)
        if found:
            return Path(found)
    for name in ("fractalpus-native.exe", "fractalpus-native"):
        cand = repo_root / "dist" / name
        if cand.is_file():
            return cand
    return None


def _find_sha256sums_file(
    repo_root: Path,
    explicit: str | Path | None = None,
) -> Path | None:
    if explicit is not None:
        return Path(explicit).expanduser()
    for cand in (repo_root / "dist" / "SHA256SUMS.txt", repo_root / "SHA256SUMS.txt"):
        if cand.is_file():
            return cand
    return None


def run_post_release_local_parity_gate(
    *,
    tag: str | None = None,
    repo_root: str | Path | None = None,
    python_interpreters: Sequence[str | Path] | None = None,
    plugin_json_path: str | Path | None = None,
    native_binary_path: str | Path | None = None,
    sha256sums_path: str | Path | None = None,
    force: bool = False,
) -> LocalParityReport:
    """Fail-closed 3-surface Post-Release Local-Parity Gate.

    Verifies ALL THREE surfaces against ``tag`` (normalized without leading ``v``)
    and repo ``pyproject.toml``:
      1. Every detected Python interpreter (``python -I``) reports
         ``fractalpus.__version__ == tag``.
      2. Installed ``~/.gemini/config/plugins/fractalpus/plugin.json`` matches ``tag``.
      3. Installed ``fractalpus-native`` / ``fractalpus-native.exe`` binary SHA-256
         matches release ``SHA256SUMS.txt`` (when present).

    When running in non-forced headless CI where the local plugin directory does
    not exist, gracefully skips (``ok=True, skipped=True, exit_code=0``) so PR CI
    runners never false-fail.
    """
    t0 = time.perf_counter()
    root = _resolve_repo_root(repo_root)
    resolved_plugin_json = (
        Path(plugin_json_path).expanduser()
        if plugin_json_path is not None
        else _default_installed_plugin_json()
    )
    resolved_native_bin = _find_installed_native_binary(root, explicit=native_binary_path)
    resolved_sums = _find_sha256sums_file(root, explicit=sha256sums_path)

    pyproject, py_err = _load_pyproject(root)
    pyproject_version: str | None = None
    if isinstance(pyproject, dict):
        proj = pyproject.get("project") if isinstance(pyproject.get("project"), dict) else {}
        raw_pv = proj.get("version")
        pyproject_version = _normalize_version(raw_pv) if isinstance(raw_pv, str) else None

    expected_version = _normalize_version(tag) or pyproject_version or ""
    norm_tag = str(tag or "").strip() or (f"v{expected_version}" if expected_version else "")

    # Graceful CI runner safety: skip only when NOT forced, no explicit plugin path override
    # was supplied, and the default host plugin.json does not exist in CI / headless Linux.
    if (
        not force
        and plugin_json_path is None
        and not resolved_plugin_json.is_file()
        and (_is_ci_environment() or sys.platform.startswith("linux"))
    ):
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return LocalParityReport(
            schema_version=SCHEMA_VERSION,
            tag=norm_tag,
            expected_version=expected_version,
            repo_root=str(root),
            plugin_json_path=str(resolved_plugin_json),
            native_binary_path=str(resolved_native_bin) if resolved_native_bin else "",
            sha256sums_path=str(resolved_sums) if resolved_sums else "",
            skipped=True,
            skip_reason="local_plugin_dir_absent_in_ci_or_headless_runner",
            ok=True,
            status="skipped",
            exit_code=0,
            elapsed_ms=elapsed_ms,
            checks=[],
            skews=[],
            failures=[],
            warnings=[
                {
                    "check": "local_parity_gate",
                    "message": (
                        f"Skipped: local plugin manifest not found at {resolved_plugin_json} "
                        "(pass force=True / --force-local-parity to fail closed)."
                    ),
                }
            ],
        )

    checks: list[dict[str, Any]] = []
    skews: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    # Check 0: repo pyproject.toml parity with tag (when tag supplied).
    if py_err is not None:
        skews.append(
            {
                "surface": "repo_pyproject",
                "target": str(root / "pyproject.toml"),
                "expected": expected_version,
                "actual": None,
                "reason": py_err,
            }
        )
        failures.append({"check": "repo_pyproject_parity", "message": py_err})
    elif expected_version and pyproject_version and pyproject_version != expected_version:
        msg = (
            f"Repo pyproject.toml version {pyproject_version!r} != expected {expected_version!r}"
        )
        skews.append(
            {
                "surface": "repo_pyproject",
                "target": str(root / "pyproject.toml"),
                "expected": expected_version,
                "actual": pyproject_version,
                "reason": "version_mismatch",
            }
        )
        failures.append({"check": "repo_pyproject_parity", "message": msg})

    # Surface 1: Every detected Python interpreter (`python -I`).
    t1 = time.perf_counter()
    py_errors: list[str] = []
    py_evidence: list[dict[str, Any]] = []
    interpreters = _discover_python_interpreters(python_interpreters)
    if not interpreters:
        msg = "No Python interpreters detected for local-parity probe"
        py_errors.append(msg)
        skews.append(
            {
                "surface": "python_interpreter",
                "target": "",
                "expected": expected_version,
                "actual": None,
                "reason": "no_interpreters",
            }
        )
    for exe in interpreters:
        probe = _probe_interpreter_version(exe)
        py_evidence.append(probe)
        if not probe["ok"]:
            msg = f"Interpreter {exe} failed `python -I` version probe: {probe['error']}"
            py_errors.append(msg)
            skews.append(
                {
                    "surface": "python_interpreter",
                    "target": exe,
                    "expected": expected_version,
                    "actual": None,
                    "reason": probe["error"] or "probe_failed",
                }
            )
        elif expected_version and probe["version"] != expected_version:
            msg = (
                f"Interpreter {exe} reports fractalpus.__version__={probe['version']!r} "
                f"!= expected {expected_version!r}"
            )
            py_errors.append(msg)
            skews.append(
                {
                    "surface": "python_interpreter",
                    "target": exe,
                    "expected": expected_version,
                    "actual": probe["version"],
                    "reason": "version_mismatch",
                }
            )
    py_res = ParityCheckResult(
        name="python_interpreters_version_parity",
        ok=not py_errors,
        elapsed_ms=round((time.perf_counter() - t1) * 1000.0, 2),
        detail=(
            f"All {len(interpreters)} Python interpreter(s) match {expected_version}."
            if not py_errors
            else "; ".join(py_errors)
        ),
        errors=py_errors,
        evidence={"interpreters": py_evidence},
    )
    checks.append(py_res.to_dict())
    for err in py_errors:
        failures.append({"check": py_res.name, "message": err})

    # Surface 2: Installed plugin.json matches tag.
    t2 = time.perf_counter()
    pl_errors: list[str] = []
    actual_plugin_ver: str | None = None
    if not resolved_plugin_json.is_file():
        msg = f"Missing installed plugin.json at {resolved_plugin_json}"
        pl_errors.append(msg)
        skews.append(
            {
                "surface": "plugin_json",
                "target": str(resolved_plugin_json),
                "expected": expected_version,
                "actual": None,
                "reason": "missing_file",
            }
        )
    else:
        try:
            pl_data = json.loads(resolved_plugin_json.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            msg = f"Invalid installed plugin.json at {resolved_plugin_json}: {exc}"
            pl_errors.append(msg)
            skews.append(
                {
                    "surface": "plugin_json",
                    "target": str(resolved_plugin_json),
                    "expected": expected_version,
                    "actual": None,
                    "reason": f"invalid_json: {exc}",
                }
            )
        else:
            raw_pv = pl_data.get("version") if isinstance(pl_data, dict) else None
            actual_plugin_ver = _normalize_version(raw_pv) if isinstance(raw_pv, str) else None
            if not actual_plugin_ver:
                msg = f"Installed plugin.json missing 'version' at {resolved_plugin_json}"
                pl_errors.append(msg)
                skews.append(
                    {
                        "surface": "plugin_json",
                        "target": str(resolved_plugin_json),
                        "expected": expected_version,
                        "actual": None,
                        "reason": "missing_version",
                    }
                )
            elif expected_version and actual_plugin_ver != expected_version:
                msg = (
                    f"Installed plugin.json version {actual_plugin_ver!r} "
                    f"!= expected {expected_version!r} ({resolved_plugin_json})"
                )
                pl_errors.append(msg)
                skews.append(
                    {
                        "surface": "plugin_json",
                        "target": str(resolved_plugin_json),
                        "expected": expected_version,
                        "actual": actual_plugin_ver,
                        "reason": "version_mismatch",
                    }
                )
    pl_res = ParityCheckResult(
        name="installed_plugin_json_parity",
        ok=not pl_errors,
        elapsed_ms=round((time.perf_counter() - t2) * 1000.0, 2),
        detail=(
            f"Installed plugin.json matches {expected_version}."
            if not pl_errors
            else "; ".join(pl_errors)
        ),
        errors=pl_errors,
        evidence={
            "plugin_json_path": str(resolved_plugin_json),
            "actual_version": actual_plugin_ver,
            "expected_version": expected_version,
        },
    )
    checks.append(pl_res.to_dict())
    for err in pl_errors:
        failures.append({"check": pl_res.name, "message": err})

    # Surface 3: Installed fractalpus-native binary SHA-256 matches SHA256SUMS.txt (when present).
    t3 = time.perf_counter()
    nb_errors: list[str] = []
    nb_warnings: list[str] = []
    expected_sha: str | None = None
    actual_sha: str | None = None
    matched_entry: str | None = None

    if resolved_sums is not None and not resolved_sums.is_file():
        msg = f"Specified SHA256SUMS.txt not found: {resolved_sums}"
        nb_errors.append(msg)
        skews.append(
            {
                "surface": "native_binary_sha256",
                "target": str(resolved_sums),
                "expected": None,
                "actual": None,
                "reason": "missing_sha256sums",
            }
        )
    elif resolved_sums is not None and resolved_sums.is_file():
        bin_name = (
            resolved_native_bin.name
            if resolved_native_bin is not None
            else ("fractalpus-native.exe" if sys.platform == "win32" else "fractalpus-native")
        )
        expected_sha, matched_entry = _read_expected_native_sha256(resolved_sums, bin_name)
        if expected_sha is None:
            nb_warnings.append(
                f"No fractalpus-native entry found in {resolved_sums}; binary hash check skipped."
            )
        elif resolved_native_bin is None or not resolved_native_bin.is_file():
            msg = (
                f"SHA256SUMS.txt specifies {matched_entry!r} ({expected_sha[:12]}...) "
                f"but native binary was not found ({resolved_native_bin or '<none>'})"
            )
            nb_errors.append(msg)
            skews.append(
                {
                    "surface": "native_binary_sha256",
                    "target": str(resolved_native_bin or ""),
                    "expected": expected_sha,
                    "actual": None,
                    "reason": "missing_binary",
                }
            )
        else:
            try:
                actual_sha = _compute_file_sha256(resolved_native_bin)
            except OSError as exc:
                msg = f"Failed to hash native binary {resolved_native_bin}: {exc}"
                nb_errors.append(msg)
                skews.append(
                    {
                        "surface": "native_binary_sha256",
                        "target": str(resolved_native_bin),
                        "expected": expected_sha,
                        "actual": None,
                        "reason": f"hash_error: {exc}",
                    }
                )
            else:
                if actual_sha != expected_sha:
                    msg = (
                        f"Native binary SHA-256 mismatch for {resolved_native_bin}: "
                        f"actual={actual_sha} != expected={expected_sha}"
                    )
                    nb_errors.append(msg)
                    skews.append(
                        {
                            "surface": "native_binary_sha256",
                            "target": str(resolved_native_bin),
                            "expected": expected_sha,
                            "actual": actual_sha,
                            "reason": "sha256_mismatch",
                        }
                    )
    else:
        nb_warnings.append("SHA256SUMS.txt not present; native binary SHA-256 check skipped.")

    nb_res = ParityCheckResult(
        name="native_binary_sha256_parity",
        ok=not nb_errors,
        elapsed_ms=round((time.perf_counter() - t3) * 1000.0, 2),
        detail=(
            f"Native binary SHA-256 verified ({matched_entry})."
            if (not nb_errors and expected_sha and actual_sha)
            else (nb_warnings[0] if (not nb_errors and nb_warnings) else "; ".join(nb_errors))
        ),
        errors=nb_errors,
        warnings=nb_warnings,
        evidence={
            "sha256sums_path": str(resolved_sums) if resolved_sums else "",
            "native_binary_path": str(resolved_native_bin) if resolved_native_bin else "",
            "matched_entry": matched_entry,
            "expected_sha256": expected_sha,
            "actual_sha256": actual_sha,
        },
    )
    checks.append(nb_res.to_dict())
    for err in nb_errors:
        failures.append({"check": nb_res.name, "message": err})
    for warn in nb_warnings:
        warnings.append({"check": nb_res.name, "message": warn})

    ok = not failures and not skews
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return LocalParityReport(
        schema_version=SCHEMA_VERSION,
        tag=norm_tag,
        expected_version=expected_version,
        repo_root=str(root),
        plugin_json_path=str(resolved_plugin_json),
        native_binary_path=str(resolved_native_bin) if resolved_native_bin else "",
        sha256sums_path=str(resolved_sums) if resolved_sums else "",
        skipped=False,
        skip_reason="",
        ok=ok,
        status="ok" if ok else "failed",
        exit_code=0 if ok else 1,
        elapsed_ms=elapsed_ms,
        checks=checks,
        skews=skews,
        failures=failures,
        warnings=warnings,
    )


def format_local_parity_human_report(report: LocalParityReport) -> str:
    """Render a concise human-readable summary of *report*."""
    status = "SKIP" if report.skipped else ("PASS" if report.ok else "FAIL")
    lines = [
        (
            f"Post-Release Local-Parity Gate: {status} "
            f"(tag={report.tag or '<none>'}, expected={report.expected_version or '<none>'}, "
            f"elapsed={report.elapsed_ms:.1f}ms, skews={len(report.skews)})"
        )
    ]
    if report.skipped:
        lines.append(f"  [SKIP] {report.skip_reason}")
        return "\n".join(lines)
    for chk in report.checks:
        mark = "PASS" if chk.get("ok") else "FAIL"
        lines.append(
            f"  [{mark}] {chk.get('name')} ({chk.get('elapsed_ms', 0):.1f}ms): {chk.get('detail')}"
        )
    if report.skews:
        lines.append("Skews:")
        for skew in report.skews:
            lines.append(
                f"  - [{skew['surface']}] {skew['target']}: "
                f"actual={skew['actual']!r} expected={skew['expected']!r} ({skew['reason']})"
            )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pre_release_parity_mirror",
        description="Run the fast (<5s) pure-Python pre-release parity mirror.",
    )
    parser.add_argument(
        "--repo-root",
        dest="repo_root",
        type=Path,
        default=None,
        help="Repository root to verify (default: plugin/checkout root or cwd).",
    )
    parser.add_argument(
        "--expected-version",
        dest="expected_version",
        default=None,
        help="Expected SemVer X.Y.Z override (leading 'v' is stripped).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON receipt.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        default=False,
        help="Reserved strict flag (forwards strict=True in report metadata).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = run_pre_release_parity_mirror(
        args.repo_root,
        expected_version=args.expected_version,
        strict=bool(args.strict),
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(format_human_report(report))
    return int(report.exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
