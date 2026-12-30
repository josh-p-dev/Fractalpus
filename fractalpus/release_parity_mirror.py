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
   ``.env``, ``*.cul-capture.*``, or private key/credential paths in tracked
   files or the packaged plugin layout.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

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
    ".cul-capture.png",
    ".cul-capture.mp4",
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
    """Minimal stdlib-only TOML parser for Python 3.10 covering project metadata."""
    data: dict[str, Any] = {"project": {"scripts": {}, "dependencies": []}}
    section = ""
    in_deps_array = False
    deps_buf: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if in_deps_array:
            deps_buf.append(line)
            if "]" in line:
                in_deps_array = False
                joined = " ".join(deps_buf)
                body = joined.split("[", 1)[1].rsplit("]", 1)[0]
                data["project"]["dependencies"] = re.findall(r'["\']([^"\']+)["\']', body)
                deps_buf = []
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
                    in_deps_array = True
                    deps_buf = [val]
        elif section == "project.scripts":
            m = re.match(r'^["\']([^"\']+)["\']', val)
            if m:
                data["project"]["scripts"][key] = m.group(1)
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
    if ".cul-capture." in name_low or any(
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
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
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

    # Check live importability in a clean isolated subprocess when no syntax errors exist
    # and the repo has a full entrypoint file (avoid polluting current sys.modules).
    cli_py = pkg_dir / "cli.py"
    if not errors and cli_py.is_file() and (pkg_dir / "__init__.py").is_file():
        import_probe = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); import fractalpus, fractalpus.cli",
                str(repo_root),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        evidence["import_probe_rc"] = import_probe.returncode
        if import_probe.returncode != 0:
            err_tail = (import_probe.stderr or import_probe.stdout).strip().splitlines()[-1:]
            errors.append(
                f"Package importability probe failed (exit {import_probe.returncode}): "
                f"{err_tail[0] if err_tail else 'unknown error'}"
            )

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
            )
            if proc.returncode == 0:
                tracked = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
                evidence["git_tracked_count"] = len(tracked)
                for rel in tracked:
                    reason = _is_forbidden_path(rel, allow_test_fixtures=True)
                    if reason is not None:
                        tracked_leaks.append(f"{rel} ({reason})")
        except (OSError, subprocess.SubprocessError) as exc:
            warnings.append(f"Unable to inspect git ls-files: {exc}")

    packaged_leaks: list[str] = []
    packaged_count = 0
    if (repo_root / "fractalpus" / "_build_backend.py").is_file():
        try:
            from fractalpus import _build_backend as bb

            plugin_files = bb._iter_plugin_files(repo_root)
            packaged_count = len(plugin_files)
            for rel, _abs_path in plugin_files:
                reason = _is_forbidden_path(rel)
                if reason is not None:
                    packaged_leaks.append(f"{rel} ({reason})")
        except (ImportError, OSError, ValueError, RuntimeError) as exc:
            warnings.append(f"Unable to inspect _build_backend payload: {exc}")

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
