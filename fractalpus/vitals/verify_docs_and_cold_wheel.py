"""MM-1 (#9968): Executable Docs & Cold-Wheel Isolated End-User Gate.

# cli-only-intentional: reason=On-demand MM-1 executable-docs and cold-wheel CI/operator gate invoked via CLI or pytest expiry=2027-06-30

Standalone, pure Python 3.10+ stdlib fail-closed verification gate that:

1. Extracts every ``fractalpus ...`` CLI invocation from:
   - ``README.md``
   - ``llms.txt``
   - ``docs/guide/AGENT-ONBOARDING-INTERVIEW.md``
   - ``fractalpus/native_cutover/harness_hook_compiler.py`` (AST + emitted specs)
   including fenced shell code blocks AND JSON ``"args": [...]`` MCP snippets.
2. Executes exact documented invocations (NO ``--help`` substitution theater)
   inside an isolated temporary empty git repository with stripped ``PATH`` and
   ``python -I`` isolated mode, failing closed on any ``EC == 2`` argparse error.
3. Builds the distribution wheel strictly offline (``pip wheel --no-build-isolation
   --no-deps --no-index``) or inspects an explicitly provided ``.whl``, installs
   it into an isolated temporary venv (zero repo checkout on ``cwd``/``PYTHONPATH``),
   verifies ``fractalpus.__file__`` resolves inside the venv's ``site-packages``,
   imports every ``fractalpus.*_cells`` subpackage, and checks ``fractalpus start``
   and ``fractalpus mcp install --dry-run --json`` do not emit a missing
   ``fractalpus-native`` / ``fractalpus-native.exe`` command on stripped ``PATH``.

Exit codes:
    0  All executable-doc and cold-wheel checks passed.
    1  One or more checks failed (fail-closed).
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import venv
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION: str = "mm1.executable_docs_and_cold_wheel.v1"

DEFAULT_DOC_SOURCES: tuple[str, ...] = (
    "README.md",
    "llms.txt",
    "docs/guide/AGENT-ONBOARDING-INTERVIEW.md",
    "fractalpus/native_cutover/harness_hook_compiler.py",
)

_NATIVE_BIN_NAMES: frozenset[str] = frozenset(
    {"fractalpus-native", "fractalpus-native.exe"}
)

_SHELL_FENCE_LANGS: frozenset[str] = frozenset(
    {"", "sh", "bash", "shell", "zsh", "powershell", "ps1", "console"}
)

_FENCE_OPEN_RE = re.compile(r"^\s*```([A-Za-z0-9_+-]*)\s*$")
_FENCE_CLOSE_RE = re.compile(r"^\s*```\s*$")
_JSON_ARGS_RE = re.compile(r'"args"\s*:\s*(\[[^\]]*\])')
_INLINE_ARGS_RE = re.compile(
    r"command\s*:\s*`?fractalpus`?\s*,\s*args\s*:\s*`?(\[[^\]]*\])`?"
)
_SHELL_SPLIT_RE = re.compile(r"(?:&&|\|\||;|\|)")
_PLACEHOLDER_TOKEN_RE = re.compile(r"(?:<[^>]+>|\.\.\.|\$[A-Za-z_({])")

# Network-hitting flags that must not contact external services during offline CI.
_NETWORK_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("upgrade", "--from-github"),
)


@dataclass(frozen=True)
class ExtractedCommand:
    """Single CLI invocation extracted from a doc or emitter source."""

    source_file: str
    line_number: int
    kind: str  # "shell" | "json_mcp" | "python_emitter"
    raw: str
    argv: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_file": self.source_file,
            "line_number": self.line_number,
            "kind": self.kind,
            "raw": self.raw,
            "argv": list(self.argv),
        }


@dataclass(frozen=True)
class CommandCheckResult:
    """Execution outcome for a single extracted CLI invocation."""

    command: ExtractedCommand
    returncode: int | None
    passed: bool
    skipped: bool
    stdout_tail: str
    stderr_tail: str
    reason: str
    duration_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": self.command.to_dict(),
            "returncode": self.returncode,
            "passed": self.passed,
            "skipped": self.skipped,
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
            "reason": self.reason,
            "duration_ms": round(self.duration_ms, 2),
        }


@dataclass(frozen=True)
class CellsParityResult:
    """Comparison and live import verification for ``fractalpus.*_cells``."""

    source_cells: tuple[str, ...]
    wheel_cells: tuple[str, ...]
    missing_in_wheel: tuple[str, ...]
    import_errors: dict[str, str]
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_cells": list(self.source_cells),
            "wheel_cells": list(self.wheel_cells),
            "missing_in_wheel": list(self.missing_in_wheel),
            "import_errors": dict(self.import_errors),
            "passed": self.passed,
        }


@dataclass(frozen=True)
class ColdWheelResult:
    """Result of building/installing/probing a wheel in an isolated venv."""

    wheel_path: str
    venv_python: str
    fractalpus_file: str
    site_packages_isolated: bool
    cells_parity: CellsParityResult
    start_check: dict[str, Any]
    mcp_install_check: dict[str, Any]
    mcp_commands_seen: tuple[str, ...]
    passed: bool
    errors: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "wheel_path": self.wheel_path,
            "venv_python": self.venv_python,
            "fractalpus_file": self.fractalpus_file,
            "site_packages_isolated": self.site_packages_isolated,
            "cells_parity": self.cells_parity.to_dict(),
            "start_check": dict(self.start_check),
            "mcp_install_check": dict(self.mcp_install_check),
            "mcp_commands_seen": list(self.mcp_commands_seen),
            "passed": self.passed,
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class GateReport:
    """Aggregate fail-closed report produced by :func:`run_gate`."""

    schema_version: str
    passed: bool
    status: str
    repo_root: str
    sources_scanned: tuple[str, ...]
    commands_extracted: tuple[ExtractedCommand, ...]
    command_results: tuple[CommandCheckResult, ...]
    cold_wheel: ColdWheelResult | None
    errors: tuple[str, ...]
    created_at: str

    @property
    def exit_code(self) -> int:
        return 0 if self.passed else 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "status": self.status,
            "repo_root": self.repo_root,
            "sources_scanned": list(self.sources_scanned),
            "commands_extracted": [c.to_dict() for c in self.commands_extracted],
            "command_results": [r.to_dict() for r in self.command_results],
            "cold_wheel": self.cold_wheel.to_dict() if self.cold_wheel else None,
            "errors": list(self.errors),
            "created_at": self.created_at,
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _silent_subprocess_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": 0x08000000}
    return {}


def _strip_shell_comment(line: str) -> str:
    """Strip unquoted trailing ``# ...`` comment from a shell line."""
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx]
    return line


def _join_continuations(lines: Sequence[str]) -> list[tuple[int, str]]:
    """Join backslash/backtick line continuations preserving starting line number."""
    joined: list[tuple[int, str]] = []
    buf: list[str] = []
    start_line = 0
    for idx, raw_line in enumerate(lines, start=1):
        stripped = _strip_shell_comment(raw_line).rstrip()
        if not buf:
            start_line = idx
        if stripped.endswith(("\\", "`")):
            buf.append(stripped[:-1].rstrip())
            continue
        buf.append(stripped)
        full = " ".join(part for part in buf if part).strip()
        if full:
            joined.append((start_line, full))
        buf = []
    if buf:
        full = " ".join(part for part in buf if part).strip()
        if full:
            joined.append((start_line, full))
    return joined


def _safe_shlex_split(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def _has_doc_placeholder(argv: Sequence[str]) -> bool:
    return any(_PLACEHOLDER_TOKEN_RE.search(tok) for tok in argv)


def _is_network_command(argv: Sequence[str]) -> bool:
    args = tuple(argv[1:]) if argv and argv[0] == "fractalpus" else tuple(argv)
    return any(
        len(args) >= len(prefix) and all(tok in args for tok in prefix)
        for prefix in _NETWORK_COMMANDS
    )


def extract_shell_commands(text: str, source_file: str) -> list[ExtractedCommand]:
    """Extract ``fractalpus ...`` invocations from fenced shell code blocks."""
    results: list[ExtractedCommand] = []
    lines = text.splitlines()
    in_fence = False
    fence_lang = ""
    fence_lines: list[tuple[int, str]] = []

    def _flush_fence() -> None:
        if fence_lang not in _SHELL_FENCE_LANGS:
            return
        raw_lines = [content for _, content in fence_lines]
        base_line = fence_lines[0][0] if fence_lines else 1
        for rel_line, logical_line in _join_continuations(raw_lines):
            abs_line = base_line + rel_line - 1
            for segment in _SHELL_SPLIT_RE.split(logical_line):
                seg = segment.strip()
                if not seg:
                    continue
                tokens = _safe_shlex_split(seg)
                if not tokens:
                    continue
                # Accept leading `fractalpus` or `python -m fractalpus` / `python3 -m fractalpus`.
                argv: list[str] | None = None
                if tokens[0] == "fractalpus":
                    argv = tokens
                elif (
                    len(tokens) >= 3
                    and tokens[0] in {"python", "python3", "py"}
                    and tokens[1] == "-m"
                    and tokens[2] == "fractalpus"
                ):
                    argv = ["fractalpus", *tokens[3:]]
                if argv is None:
                    continue
                results.append(
                    ExtractedCommand(
                        source_file=source_file,
                        line_number=abs_line,
                        kind="shell",
                        raw=seg,
                        argv=tuple(argv),
                    )
                )

    for lineno, line in enumerate(lines, start=1):
        if not in_fence:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                in_fence = True
                fence_lang = match.group(1).strip().lower()
                fence_lines = []
            continue
        if _FENCE_CLOSE_RE.match(line):
            _flush_fence()
            in_fence = False
            fence_lang = ""
            fence_lines = []
            continue
        fence_lines.append((lineno, line))

    if in_fence and fence_lines:
        _flush_fence()

    return results


def extract_json_mcp_commands(text: str, source_file: str) -> list[ExtractedCommand]:
    """Extract JSON ``"args": [...]`` and inline MCP ``args: [...]`` snippets."""
    results: list[ExtractedCommand] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for pattern in (_JSON_ARGS_RE, _INLINE_ARGS_RE):
            for match in pattern.finditer(line):
                raw_json = match.group(1)
                try:
                    parsed = json.loads(raw_json)
                except json.JSONDecodeError:
                    continue
                if not isinstance(parsed, list) or not all(
                    isinstance(item, str) for item in parsed
                ):
                    continue
                if not parsed:
                    continue
                argv = ("fractalpus", *parsed)
                results.append(
                    ExtractedCommand(
                        source_file=source_file,
                        line_number=lineno,
                        kind="json_mcp",
                        raw=match.group(0),
                        argv=argv,
                    )
                )
    return results


def extract_python_emitted_commands(text: str, source_file: str) -> list[ExtractedCommand]:
    """Extract ``fractalpus ...`` command strings emitted in a Python module AST."""
    results: list[ExtractedCommand] = []
    try:
        tree = ast.parse(text, filename=source_file)
    except SyntaxError:
        return results

    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        val = node.value.strip()
        if not val.startswith("fractalpus "):
            continue
        tokens = _safe_shlex_split(val)
        if not tokens or tokens[0] != "fractalpus":
            continue
        results.append(
            ExtractedCommand(
                source_file=source_file,
                line_number=getattr(node, "lineno", 1),
                kind="python_emitter",
                raw=val,
                argv=tuple(tokens),
            )
        )
    return results


def extract_commands_from_file(path: Path, *, repo_root: Path | None = None) -> list[ExtractedCommand]:
    """Extract all CLI commands from a markdown/text/Python source file."""
    rel = str(path.relative_to(repo_root)) if repo_root and path.is_relative_to(repo_root) else str(path)
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() == ".py":
        return extract_python_emitted_commands(text, rel)
    cmds = extract_shell_commands(text, rel)
    cmds.extend(extract_json_mcp_commands(text, rel))
    return cmds


def extract_commands_from_sources(
    repo_root: Path,
    sources: Sequence[str] | None = None,
) -> tuple[list[str], list[ExtractedCommand], list[str]]:
    """Extract and deduplicate commands across all configured sources."""
    selected = list(sources) if sources is not None else list(DEFAULT_DOC_SOURCES)
    scanned: list[str] = []
    extracted: list[ExtractedCommand] = []
    errors: list[str] = []
    seen_argv: set[tuple[str, ...]] = set()

    for rel in selected:
        full = repo_root / rel
        if not full.is_file():
            errors.append(f"Missing required doc/emitter source: {rel}")
            continue
        scanned.append(rel)
        for cmd in extract_commands_from_file(full, repo_root=repo_root):
            if cmd.argv in seen_argv:
                continue
            seen_argv.add(cmd.argv)
            extracted.append(cmd)

    return scanned, extracted, errors


def build_stripped_env(venv_dir: Path, sandbox_home: Path) -> dict[str, str]:
    """Build an isolated environment with stripped ``PATH`` (zero ``fractalpus-native``)."""
    sandbox_home.mkdir(parents=True, exist_ok=True)
    path_parts: list[str] = []
    if os.name == "nt":
        scripts_dir = venv_dir / "Scripts"
        if scripts_dir.is_dir():
            path_parts.append(str(scripts_dir))
        sysroot = os.environ.get("SystemRoot", "")
        if sysroot:
            system32 = Path(sysroot) / "System32"
            if system32.is_dir():
                path_parts.append(str(system32))
    else:
        bin_dir = venv_dir / "bin"
        if bin_dir.is_dir():
            path_parts.append(str(bin_dir))
        path_parts.extend(["/usr/bin", "/bin"])

    # Drop any directory that happens to contain fractalpus-native(.exe).
    clean_parts: list[str] = []
    for part in path_parts:
        p = Path(part)
        if any((p / name).exists() for name in _NATIVE_BIN_NAMES):
            continue
        clean_parts.append(part)

    env: dict[str, str] = {
        "PATH": os.pathsep.join(clean_parts),
        "HOME": str(sandbox_home),
        "USERPROFILE": str(sandbox_home),
        "XDG_CONFIG_HOME": str(sandbox_home / ".config"),
        "APPDATA": str(sandbox_home / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(sandbox_home / "AppData" / "Local"),
        "TMP": str(sandbox_home / "tmp"),
        "TEMP": str(sandbox_home / "tmp"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONUTF8": "1",
        "FRACTALPUS_NO_AUTO_PLUGIN_SYNC": "1",
        "FRACTALPUS_DISABLE_NATIVE": "1",
    }
    if os.name == "nt":
        for key in ("SystemRoot", "COMSPEC", "PATHEXT"):
            if key in os.environ:
                env[key] = os.environ[key]
    Path(env["TMP"]).mkdir(parents=True, exist_ok=True)
    return env


def init_empty_git_repo(repo_dir: Path) -> Path:
    """Create a fresh empty git repository with zero Fractalpus checkout files."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_exe = shutil.which("git")
    if git_exe:
        subprocess.run(
            [git_exe, "init", "-q"],
            cwd=repo_dir,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=15,
            **_silent_subprocess_kwargs(),
        )
    return repo_dir


def _venv_python_path(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _venv_site_packages(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Lib" / "site-packages"
    lib_dir = venv_dir / "lib"
    for child in sorted(lib_dir.glob("python*")):
        sp = child / "site-packages"
        if sp.is_dir():
            return sp
    return lib_dir / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"


def build_wheel_offline(repo_root: Path, wheel_dir: Path) -> Path:
    """Build the distribution ``.whl`` strictly offline (no PyPI / GitHub API)."""
    wheel_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "wheel",
        "--no-build-isolation",
        "--no-deps",
        "--no-index",
        "--wheel-dir",
        str(wheel_dir),
        str(repo_root),
    ]
    proc = subprocess.run(
        cmd,
        cwd=repo_root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
        **_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Offline wheel build failed (EC={proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()[-1200:]}"
        )
    wheels = sorted(wheel_dir.glob("fractalpus-*.whl"))
    if len(wheels) != 1:
        raise RuntimeError(f"Expected 1 built wheel in {wheel_dir}, found {len(wheels)}: {wheels}")
    return wheels[0]


def build_wheel_zipfile_offline(repo_root: Path, wheel_dir: Path) -> Path:
    """Build a valid offline ``.whl`` from ``repo_root/fractalpus`` via stdlib ``zipfile``.

    Useful for fast, collision-free isolated venv tests on large repos without
    waiting on ``setuptools`` copying thousands of files into a shared ``build/``.
    """
    wheel_dir.mkdir(parents=True, exist_ok=True)
    pkg_dir = repo_root / "fractalpus"
    if not pkg_dir.is_dir():
        raise RuntimeError(f"Missing fractalpus package directory at {pkg_dir}")

    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        raise RuntimeError(f"Missing pyproject.toml at {pyproject}")
    match = re.search(
        r'^\s*version\s*=\s*"([^"]+)"',
        pyproject.read_text(encoding="utf-8", errors="replace"),
        re.MULTILINE,
    )
    if not match:
        raise RuntimeError(f"Missing [project].version in {pyproject}")
    version = match.group(1).strip()

    wheel_path = wheel_dir / f"fractalpus-{version}-py3-none-any.whl"
    dist_info = f"fractalpus-{version}.dist-info"
    excluded_dirs = {"__pycache__", ".git", ".ops", ".pytest_cache", "_plugin_root"}
    excluded_suffixes = (".pyc", ".pyo", ".pyd", ".tmp")

    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for current_root, dirnames, filenames in os.walk(pkg_dir):
            dirnames[:] = sorted(d for d in dirnames if d not in excluded_dirs)
            cur = Path(current_root)
            for fname in sorted(filenames):
                if fname.lower().endswith(excluded_suffixes):
                    continue
                abs_file = cur / fname
                rel_posix = abs_file.relative_to(repo_root).as_posix()
                zf.write(abs_file, arcname=rel_posix)
        zf.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: fractalpus\nVersion: {version}\n".encode(),
        )
        zf.writestr(
            f"{dist_info}/WHEEL",
            (
                b"Wheel-Version: 1.0\n"
                b"Generator: verify_docs_and_cold_wheel\n"
                b"Root-Is-Purelib: true\n"
                b"Tag: py3-none-any\n"
            ),
        )
        zf.writestr(f"{dist_info}/RECORD", b"")
    return wheel_path


def install_wheel_offline(wheel_path: Path, venv_dir: Path) -> Path:
    """Create an isolated venv and unpack ``wheel_path`` into its ``site-packages`` offline."""
    venv.EnvBuilder(with_pip=False, clear=True, symlinks=(os.name != "nt")).create(venv_dir)
    site_packages = _venv_site_packages(venv_dir)
    site_packages.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel_path, "r") as zf:
        zf.extractall(site_packages)
    py_exe = _venv_python_path(venv_dir)
    if not py_exe.is_file():
        raise RuntimeError(f"Isolated venv python missing at {py_exe}")
    return py_exe


def discover_source_cells_packages(repo_root: Path) -> tuple[str, ...]:
    """Return sorted dotted names for every ``fractalpus.*_cells`` package in source."""
    pkg_root = repo_root / "fractalpus"
    if not pkg_root.is_dir():
        return ()
    found: set[str] = set()
    for current_root, dirnames, filenames in os.walk(pkg_root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in {"__pycache__", ".git", "_plugin_root"}
        )
        cur = Path(current_root)
        if cur.name.endswith("_cells") and "__init__.py" in filenames:
            rel = cur.relative_to(repo_root)
            found.add(".".join(rel.parts))
    return tuple(sorted(found))


def discover_wheel_cells_packages(wheel_path: Path) -> tuple[str, ...]:
    """Return sorted dotted names for every ``fractalpus.*_cells`` package in a ``.whl``."""
    found: set[str] = set()
    with zipfile.ZipFile(wheel_path, "r") as zf:
        for name in zf.namelist():
            norm = name.replace("\\", "/")
            if norm.startswith("fractalpus/_plugin_root/"):
                continue
            if not norm.startswith("fractalpus/") or not norm.endswith("/__init__.py"):
                continue
            pkg_dir = norm.rsplit("/", 1)[0]
            if pkg_dir.rsplit("/", 1)[-1].endswith("_cells"):
                found.add(pkg_dir.replace("/", "."))
    return tuple(sorted(found))


def verify_cells_in_cold_wheel(
    repo_root: Path,
    wheel_path: Path,
    venv_dir: Path,
    venv_python: Path,
    env: dict[str, str],
    cwd: Path,
) -> tuple[str, bool, CellsParityResult]:
    """Check ``fractalpus.__file__`` isolation, wheel ``*_cells`` parity, and live imports."""
    source_cells = discover_source_cells_packages(repo_root)
    wheel_cells = discover_wheel_cells_packages(wheel_path)
    missing_in_wheel = tuple(sorted(set(source_cells) - set(wheel_cells)))

    probe_script = (
        "import importlib, json, sys\n"
        "import fractalpus\n"
        f"pkgs = {list(source_cells)!r}\n"
        "errs = {}\n"
        "for name in pkgs:\n"
        "    try:\n"
        "        importlib.import_module(name)\n"
        "    except BaseException as exc:\n"
        "        errs[name] = f'{type(exc).__name__}: {exc}'\n"
        "print(json.dumps({'file': getattr(fractalpus, '__file__', ''), 'errors': errs}))\n"
    )
    proc = subprocess.run(
        [str(venv_python), "-I", "-c", probe_script],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
        **_silent_subprocess_kwargs(),
    )

    fractalpus_file = ""
    import_errors: dict[str, str] = {}
    if proc.returncode != 0:
        import_errors["<probe>"] = f"EC={proc.returncode}: {(proc.stderr or proc.stdout).strip()[-500:]}"
    else:
        try:
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            fractalpus_file = str(payload.get("file", ""))
            raw_errs = payload.get("errors", {})
            if isinstance(raw_errs, dict):
                import_errors = {str(k): str(v) for k, v in raw_errs.items()}
        except (ValueError, IndexError) as exc:
            import_errors["<probe>"] = f"Invalid probe JSON: {exc}"

    venv_resolved = str(venv_dir.resolve()).lower()
    repo_resolved = str(repo_root.resolve()).lower()
    fp_resolved = str(Path(fractalpus_file).resolve()).lower() if fractalpus_file else ""
    site_packages_isolated = bool(
        fp_resolved
        and fp_resolved.startswith(venv_resolved)
        and not fp_resolved.startswith(repo_resolved)
    )

    passed = (
        site_packages_isolated
        and len(missing_in_wheel) == 0
        and len(import_errors) == 0
    )
    return (
        fractalpus_file,
        site_packages_isolated,
        CellsParityResult(
            source_cells=source_cells,
            wheel_cells=wheel_cells,
            missing_in_wheel=missing_in_wheel,
            import_errors=import_errors,
            passed=passed,
        ),
    )


def _extract_mcp_commands(payload: Any) -> list[str]:
    commands: list[str] = []
    if not isinstance(payload, dict):
        return commands
    results = payload.get("results")
    if isinstance(results, list):
        for item in results:
            if not isinstance(item, dict):
                continue
            entry = item.get("entry")
            if isinstance(entry, dict) and isinstance(entry.get("command"), str):
                commands.append(entry["command"])
    return commands


def _run_cold_cli(
    venv_python: Path,
    args: Sequence[str],
    *,
    env: dict[str, str],
    cwd: Path,
    timeout_s: float,
) -> tuple[int | None, str, str, float, str]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [str(venv_python), "-I", "-m", "fractalpus", *args],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **_silent_subprocess_kwargs(),
        )
        ms = (time.perf_counter() - t0) * 1000.0
        return proc.returncode, proc.stdout, proc.stderr, ms, ""
    except subprocess.TimeoutExpired:
        ms = (time.perf_counter() - t0) * 1000.0
        return None, "", "", ms, f"Timed out after {timeout_s:.1f}s"


def check_cold_wheel(
    repo_root: Path,
    *,
    wheel_path: Path | None = None,
    timeout_s: float = 30.0,
) -> ColdWheelResult:
    """Build/install wheel offline into an isolated venv and run cold-wheel probes."""
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="mm1-cold-wheel-") as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        wheel_dir = tmp_root / "wheelhouse"
        venv_dir = tmp_root / "tmp_venv"
        empty_repo = init_empty_git_repo(tmp_root / "empty_git_repo")
        sandbox_home = tmp_root / "sandbox_home"

        if wheel_path is None:
            built_wheel = build_wheel_offline(repo_root, wheel_dir)
        else:
            built_wheel = wheel_path.resolve()

        venv_python = install_wheel_offline(built_wheel, venv_dir)
        env = build_stripped_env(venv_dir, sandbox_home)

        # Ensure native binary is genuinely absent from stripped PATH.
        for bin_name in _NATIVE_BIN_NAMES:
            if shutil.which(bin_name, path=env["PATH"]) is not None:
                errors.append(f"Stripped PATH leaked native binary: {bin_name}")

        fp_file, isolated, cells_parity = verify_cells_in_cold_wheel(
            repo_root, built_wheel, venv_dir, venv_python, env, empty_repo
        )
        if not isolated:
            errors.append(
                f"fractalpus.__file__ did not resolve inside isolated venv ({venv_dir}): {fp_file!r}"
            )
        if cells_parity.missing_in_wheel:
            errors.append(
                f"Missing *_cells packages in wheel: {list(cells_parity.missing_in_wheel)}"
            )
        if cells_parity.import_errors:
            errors.append(f"*_cells import failures: {cells_parity.import_errors}")

        # Probe `fractalpus start --dry-run --non-interactive --json`.
        s_rc, s_out, s_err, s_ms, s_reason = _run_cold_cli(
            venv_python,
            ("start", "--dry-run", "--non-interactive", "--json"),
            env=env,
            cwd=empty_repo,
            timeout_s=timeout_s,
        )
        start_passed = s_rc == 0
        if not start_passed:
            errors.append(
                f"Cold-wheel `fractalpus start --dry-run --non-interactive --json` failed "
                f"(EC={s_rc}): {s_reason or (s_err or s_out).strip()[-400:]}"
            )
        start_check = {
            "returncode": s_rc,
            "passed": start_passed,
            "duration_ms": round(s_ms, 2),
            "stdout_tail": s_out[-400:],
            "stderr_tail": s_err[-400:],
            "reason": s_reason,
        }

        # Probe `fractalpus mcp install --dry-run --json`.
        m_rc, m_out, m_err, m_ms, m_reason = _run_cold_cli(
            venv_python,
            ("mcp", "install", "--dry-run", "--json"),
            env=env,
            cwd=empty_repo,
            timeout_s=timeout_s,
        )
        mcp_commands_seen: list[str] = []
        bad_native_cmds: list[str] = []
        if m_rc == 0:
            try:
                mcp_payload = json.loads(m_out)
                mcp_commands_seen = _extract_mcp_commands(mcp_payload)
                for cmd_name in mcp_commands_seen:
                    base = Path(cmd_name).name.lower()
                    if base in _NATIVE_BIN_NAMES:
                        bad_native_cmds.append(cmd_name)
            except ValueError as exc:
                errors.append(f"`fractalpus mcp install --dry-run --json` invalid JSON: {exc}")
        if bad_native_cmds:
            errors.append(
                "Cold-wheel `fractalpus mcp install --dry-run --json` emitted missing "
                f"native binary command(s) on stripped PATH: {sorted(set(bad_native_cmds))}"
            )
        mcp_passed = m_rc == 0 and not bad_native_cmds
        if m_rc != 0:
            errors.append(
                f"Cold-wheel `fractalpus mcp install --dry-run --json` failed "
                f"(EC={m_rc}): {m_reason or (m_err or m_out).strip()[-400:]}"
            )
        mcp_check = {
            "returncode": m_rc,
            "passed": mcp_passed,
            "duration_ms": round(m_ms, 2),
            "stdout_tail": m_out[-400:],
            "stderr_tail": m_err[-400:],
            "reason": m_reason,
            "bad_native_commands": sorted(set(bad_native_cmds)),
        }

        return ColdWheelResult(
            wheel_path=str(built_wheel),
            venv_python=str(venv_python),
            fractalpus_file=fp_file,
            site_packages_isolated=isolated,
            cells_parity=cells_parity,
            start_check=start_check,
            mcp_install_check=mcp_check,
            mcp_commands_seen=tuple(mcp_commands_seen),
            passed=(len(errors) == 0),
            errors=tuple(errors),
        )


def execute_documented_commands(
    commands: Iterable[ExtractedCommand],
    *,
    python_exe: Path,
    env: dict[str, str],
    cwd: Path,
    timeout_s: float = 30.0,
) -> list[CommandCheckResult]:
    """Execute exact extracted commands (ZERO ``--help`` substitution)."""
    results: list[CommandCheckResult] = []
    for cmd in commands:
        args = cmd.argv[1:] if cmd.argv and cmd.argv[0] == "fractalpus" else cmd.argv
        if _has_doc_placeholder(args):
            results.append(
                CommandCheckResult(
                    command=cmd,
                    returncode=None,
                    passed=True,
                    skipped=True,
                    stdout_tail="",
                    stderr_tail="",
                    reason="Skipped template placeholder token (<...>, ..., or $VAR).",
                    duration_ms=0.0,
                )
            )
            continue
        if _is_network_command(cmd.argv):
            results.append(
                CommandCheckResult(
                    command=cmd,
                    returncode=None,
                    passed=True,
                    skipped=True,
                    stdout_tail="",
                    stderr_tail="",
                    reason="Skipped network-requiring command in offline gate.",
                    duration_ms=0.0,
                )
            )
            continue

        rc, out, err, ms, timeout_reason = _run_cold_cli(
            python_exe,
            args,
            env=env,
            cwd=cwd,
            timeout_s=timeout_s,
        )
        if timeout_reason:
            results.append(
                CommandCheckResult(
                    command=cmd,
                    returncode=None,
                    passed=False,
                    skipped=False,
                    stdout_tail=out[-400:],
                    stderr_tail=err[-400:],
                    reason=timeout_reason,
                    duration_ms=ms,
                )
            )
            continue

        # EC == 2 indicates an argparse error (unknown command/flag/choice).
        is_argparse_error = rc == 2
        results.append(
            CommandCheckResult(
                command=cmd,
                returncode=rc,
                passed=not is_argparse_error,
                skipped=False,
                stdout_tail=out[-400:],
                stderr_tail=err[-400:],
                reason="Argparse mismatch (EC=2)." if is_argparse_error else "",
                duration_ms=ms,
            )
        )
    return results


def run_gate(
    repo_root: Path | None = None,
    *,
    sources: Sequence[str] | None = None,
    wheel_path: Path | None = None,
    run_cold_wheel: bool = True,
    execute_commands: bool = True,
    timeout_s: float = 30.0,
) -> GateReport:
    """Run the full MM-1 Executable Docs & Cold-Wheel gate fail-closed."""
    root = (repo_root or Path(__file__).resolve().parent.parent.parent).resolve()
    scanned, commands, errors = extract_commands_from_sources(root, sources=sources)

    cold_wheel_res: ColdWheelResult | None = None
    command_results: list[CommandCheckResult] = []

    if run_cold_wheel:
        try:
            cold_wheel_res = check_cold_wheel(root, wheel_path=wheel_path, timeout_s=timeout_s)
            if not cold_wheel_res.passed:
                errors.extend(cold_wheel_res.errors)
        except Exception as exc:  # noqa: BLE001 - fail closed with concrete error
            errors.append(f"Cold-wheel check failed: {type(exc).__name__}: {exc}")

    if execute_commands and commands:
        with tempfile.TemporaryDirectory(prefix="mm1-exec-docs-") as tmp_str:
            tmp_dir = Path(tmp_str)
            empty_repo = init_empty_git_repo(tmp_dir / "empty_git_repo")
            sandbox_home = tmp_dir / "sandbox_home"
            venv_dir = tmp_dir / "tmp_venv"
            env = build_stripped_env(venv_dir, sandbox_home)
            py_exe = Path(sys.executable)
            if wheel_path is not None and wheel_path.is_file():
                py_exe = install_wheel_offline(wheel_path, venv_dir)
                env = build_stripped_env(venv_dir, sandbox_home)
            else:
                # Keep repo root importable only when explicitly running docs without a wheel.
                env["PYTHONPATH"] = str(root)
            command_results = execute_documented_commands(
                commands,
                python_exe=py_exe,
                env=env,
                cwd=empty_repo,
                timeout_s=timeout_s,
            )
            for res in command_results:
                if not res.passed:
                    errors.append(
                        f"Doc command failed ({res.command.source_file}:{res.command.line_number}) "
                        f"`{' '.join(res.command.argv)}` EC={res.returncode}: "
                        f"{res.reason or res.stderr_tail.strip()}"
                    )

    passed = len(errors) == 0
    return GateReport(
        schema_version=SCHEMA_VERSION,
        passed=passed,
        status="pass" if passed else "fail",
        repo_root=str(root),
        sources_scanned=tuple(scanned),
        commands_extracted=tuple(commands),
        command_results=tuple(command_results),
        cold_wheel=cold_wheel_res,
        errors=tuple(errors),
        created_at=_utc_now_iso(),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="verify_docs_and_cold_wheel",
        description="MM-1 (#9968): Executable Docs & Cold-Wheel Isolated End-User Gate.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root directory (default: auto-detected).",
    )
    parser.add_argument(
        "--wheel",
        type=Path,
        default=None,
        help="Optional pre-built wheel (.whl) path (builds offline when omitted).",
    )
    parser.add_argument(
        "--skip-cold-wheel",
        action="store_true",
        help="Skip building/probing the isolated cold wheel.",
    )
    parser.add_argument(
        "--skip-commands",
        action="store_true",
        help="Skip executing extracted documentation CLI commands.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Per-command execution timeout in seconds (default: 30.0).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON report to stdout.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    report = run_gate(
        args.repo_root,
        wheel_path=args.wheel,
        run_cold_wheel=not args.skip_cold_wheel,
        execute_commands=not args.skip_commands,
        timeout_s=args.timeout,
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(
            f"[MM-1] status={report.status} commands={len(report.commands_extracted)} "
            f"errors={len(report.errors)}"
        )
        for err in report.errors:
            print(f"  - {err}")
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "DEFAULT_DOC_SOURCES",
    "SCHEMA_VERSION",
    "CellsParityResult",
    "ColdWheelResult",
    "CommandCheckResult",
    "ExtractedCommand",
    "GateReport",
    "build_stripped_env",
    "build_wheel_offline",
    "build_wheel_zipfile_offline",
    "check_cold_wheel",
    "discover_source_cells_packages",
    "discover_wheel_cells_packages",
    "execute_documented_commands",
    "extract_commands_from_file",
    "extract_commands_from_sources",
    "extract_json_mcp_commands",
    "extract_python_emitted_commands",
    "extract_shell_commands",
    "init_empty_git_repo",
    "install_wheel_offline",
    "main",
    "run_gate",
    "verify_cells_in_cold_wheel",
]
