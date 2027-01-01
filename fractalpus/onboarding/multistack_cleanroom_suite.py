"""Clean-room multi-stack lifecycle crucible suite.

Provisions sterile external git repositories for Python, Node/TypeScript, Rust,
and Blood projects inside isolated temporary directories outside the plugin
checkout, then drives all 6 genuine Fractalpus lifecycle stages per stack:

1. ``init_org``: real ``fractalpus init`` + SmartScripts bootstrap & opt-in.
2. ``session_start``: real ``hooks/session_start.py`` subprocess.
3. ``wal_graduation``: realistic Bucket-A WAL motif seeding + ``mine_and_graduate``.
4. ``pre_invocation``: real ``hooks/pre_invocation_dispatcher.py`` subprocess.
5. ``bus_resume``: real ``fractalpus bus-resume --dry-run --json`` subprocess.
6. ``compounding_scorecard``: ``compute_compounding_scorecard`` + CLI subprocess.

Every stack also runs a strict parent-path leak scan across ``.ops/`` and the
serialized ``compounding_scorecard`` payload so zero checkout-specific paths leak
into customer repositories.

Pure Python 3.10+ stdlib + real Fractalpus modules (zero mocks, zero fake
receipts, zero machine-local hardcoded paths or secrets).
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.rsi.compounding_scorecard import compute_compounding_scorecard
from fractalpus.smartscripts.graduation_pipeline import mine_and_graduate
from fractalpus.smartscripts.project_bootstrap import (
    BOOTSTRAP_MARKER_FILENAME,
    CAPABILITY_INDEX_FILENAME,
    ensure_project_smartscripts,
    record_smartscripts_auto_activate_choice,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

MULTISTACK_CRUCIBLE_SCHEMA_VERSION = "1.0"
SUPPORTED_STACKS: tuple[str, ...] = (
    "python",
    "typescript",
    "node",
    "rust",
    "go",
    "java",
    "csharp",
    "swift",
    "monorepo",
    "blood",
)
POLYGLOT_EIGHT_STACKS: tuple[str, ...] = (
    "python",
    "typescript",
    "rust",
    "go",
    "java",
    "csharp",
    "swift",
    "monorepo",
)

__all__ = [
    "MULTISTACK_CRUCIBLE_SCHEMA_VERSION",
    "POLYGLOT_EIGHT_STACKS",
    "SUPPORTED_STACKS",
    "run_multistack_cleanroom_suite",
]

_FIXTURE_PKG_VERSION_PARTS: tuple[int, int, int] = (0, 1, 0)
_FIXTURE_PKG_VERSION = ".".join(str(part) for part in _FIXTURE_PKG_VERSION_PARTS)

_STACK_FIXTURES: dict[str, dict[str, str]] = {
    "python": {
        "pyproject.toml": (
            "[project]\n"
            'name = "crucible-python-app"\n'
            f'version = "{_FIXTURE_PKG_VERSION}"\n'
            'requires-python = ">=3.10"\n'
        ),
        "src/app.py": (
            '"""Minimal Python fixture module."""\n\n\n'
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        ),
        "tests/test_app.py": (
            '"""Minimal Python fixture test."""\n\n'
            "from src.app import add\n\n\n"
            "def test_add() -> None:\n"
            "    assert add(2, 3) == 5\n"
        ),
    },
    "node": {
        "package.json": json.dumps(
            {
                "name": "crucible-node-app",
                "version": _FIXTURE_PKG_VERSION,
                "private": True,
                "scripts": {"build": "tsc --noEmit"},
            },
            indent=2,
        )
        + "\n",
        "tsconfig.json": json.dumps(
            {
                "compilerOptions": {
                    "target": "ES2022",
                    "module": "ESNext",
                    "strict": True,
                    "noEmit": True,
                },
                "include": ["src/**/*.ts"],
            },
            indent=2,
        )
        + "\n",
        "src/index.ts": (
            "export function add(a: number, b: number): number {\n"
            "  return a + b;\n"
            "}\n"
        ),
    },
    "rust": {
        "Cargo.toml": (
            "[package]\n"
            'name = "crucible_rust_app"\n'
            f'version = "{_FIXTURE_PKG_VERSION}"\n'
            'edition = "2021"\n'
        ),
        "src/lib.rs": (
            "pub fn add(a: i32, b: i32) -> i32 {\n"
            "    a + b\n"
            "}\n\n"
            "#[cfg(test)]\n"
            "mod tests {\n"
            "    use super::*;\n\n"
            "    #[test]\n"
            "    fn adds_numbers() {\n"
            "        assert_eq!(add(2, 3), 5);\n"
            "    }\n"
            "}\n"
        ),
    },
    "blood": {
        "package.blood": (
            'package "crucible-blood-app"\n'
            f'version "{_FIXTURE_PKG_VERSION}"\n'
            'entry "src/main.blood"\n'
        ),
        "src/main.blood": (
            "fn main() -> i32 {\n"
            "    0\n"
            "}\n"
        ),
    },
    "typescript": {
        "package.json": json.dumps(
            {
                "name": "crucible-ts-app",
                "version": _FIXTURE_PKG_VERSION,
                "private": True,
                "scripts": {"build": "tsc --noEmit", "test": "vitest run", "lint": "eslint ."},
                "devDependencies": {"typescript": "^5.0.0"},
            },
            indent=2,
        )
        + "\n",
        "tsconfig.json": json.dumps(
            {
                "compilerOptions": {
                    "target": "ES2022",
                    "module": "ESNext",
                    "strict": True,
                    "noEmit": True,
                },
                "include": ["src/**/*.ts"],
            },
            indent=2,
        )
        + "\n",
        "src/index.ts": (
            "export function add(a: number, b: number): number {\n"
            "  return a + b;\n"
            "}\n"
        ),
    },
    "go": {
        "go.mod": "module example.com/crucible-go-app\n\ngo 1.22\n",
        "main.go": (
            "package main\n\n"
            "func Add(a, b int) int {\n"
            "    return a + b\n"
            "}\n\n"
            "func main() {}\n"
        ),
        "main_test.go": (
            "package main\n\n"
            'import "testing"\n\n'
            "func TestAdd(t *testing.T) {\n"
            "    if Add(2, 3) != 5 {\n"
            '        t.Fatal("unexpected sum")\n'
            "    }\n"
            "}\n"
        ),
    },
    "java": {
        "pom.xml": (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<project>\n"
            "  <modelVersion>4.0.0</modelVersion>\n"
            "  <groupId>com.example</groupId>\n"
            "  <artifactId>crucible-java-app</artifactId>\n"
            f"  <version>{_FIXTURE_PKG_VERSION}</version>\n"
            "</project>\n"
        ),
        "src/main/java/com/example/App.java": (
            "package com.example;\n\n"
            "public class App {\n"
            "    public static int add(int a, int b) { return a + b; }\n"
            "}\n"
        ),
    },
    "csharp": {
        "CrucibleApp.csproj": (
            '<Project Sdk="Microsoft.NET.Sdk">\n'
            "  <PropertyGroup>\n"
            "    <OutputType>Library</OutputType>\n"
            "    <TargetFramework>net8.0</TargetFramework>\n"
            "  </PropertyGroup>\n"
            "</Project>\n"
        ),
        "src/Calculator.cs": (
            "namespace CrucibleApp;\n\n"
            "public static class Calculator\n"
            "{\n"
            "    public static int Add(int a, int b) => a + b;\n"
            "}\n"
        ),
    },
    "swift": {
        "Package.swift": (
            "// swift-tools-version: 5.9\n"
            "import PackageDescription\n\n"
            "let package = Package(\n"
            '    name: "CrucibleSwiftApp",\n'
            '    products: [.library(name: "CrucibleSwiftApp", targets: ["CrucibleSwiftApp"])],\n'
            '    targets: [.target(name: "CrucibleSwiftApp")]\n'
            ")\n"
        ),
        "Sources/CrucibleSwiftApp/App.swift": (
            "public func add(_ a: Int, _ b: Int) -> Int {\n"
            "    return a + b\n"
            "}\n"
        ),
    },
    "monorepo": {
        "services/api/pyproject.toml": (
            "[project]\n"
            'name = "crucible-api"\n'
            f'version = "{_FIXTURE_PKG_VERSION}"\n'
            'requires-python = ">=3.11"\n'
        ),
        "services/api/app.py": "def health() -> str:\n    return 'ok'\n",
        "apps/web/package.json": json.dumps(
            {
                "name": "crucible-web",
                "version": _FIXTURE_PKG_VERSION,
                "private": True,
                "scripts": {"build": "tsc --noEmit", "test": "vitest run"},
                "devDependencies": {"typescript": "^5.0.0"},
            },
            indent=2,
        )
        + "\n",
        "apps/web/tsconfig.json": '{"compilerOptions": {"noEmit": true}}\n',
        "apps/web/src/index.ts": "export const ok = true;\n",
        "services/worker/go.mod": "module example.com/crucible-worker\n\ngo 1.22\n",
        "services/worker/main.go": "package main\nfunc main() {}\n",
    },
}

_LEAK_SCAN_SUFFIXES: frozenset[str] = frozenset(
    {".json", ".jsonl", ".md", ".txt", ".yaml", ".yml", ".toml", ".py", ".log"}
)


def _resolve_plugin_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _subprocess_env(plugin_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "").strip()
    root_str = str(plugin_root)
    if existing_pp:
        parts = existing_pp.split(os.pathsep)
        if root_str not in parts:
            env["PYTHONPATH"] = os.pathsep.join([root_str, existing_pp])
    else:
        env["PYTHONPATH"] = root_str
    env["PLUGIN_ROOT"] = root_str
    env.setdefault("PYTHONUTF8", "1")
    return env


def _run_subprocess(
    cmd: list[str],
    *,
    cwd: Path,
    stdin_payload: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> tuple[int, str, str]:
    stdin_text = json.dumps(stdin_payload) if stdin_payload is not None else None
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
        check=False,
        env=env,
        **windows_silent_subprocess_kwargs(),
    )
    return int(proc.returncode), (proc.stdout or ""), (proc.stderr or "")


def _parse_json_output(raw: str) -> dict[str, Any] | None:
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, TypeError):
        return None


def _init_sterile_stack_repo(repo_dir: Path, stack: str) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    files = _STACK_FIXTURES[stack]
    for rel_path, content in files.items():
        target = repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")

    for git_cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "crucible@example.invalid"],
        ["git", "config", "user.name", "Fractalpus Crucible"],
        ["git", "add", "."],
        ["git", "commit", "-m", f"chore: initial {stack} baseline"],
    ):
        rc, out, err = _run_subprocess(git_cmd, cwd=repo_dir, timeout=30.0)
        if rc != 0:
            raise RuntimeError(
                f"git command failed for {stack} ({' '.join(git_cmd)}): rc={rc} {err or out}"
            )


def _seed_bucket_a_wal(wal_path: Path, stack: str) -> int:
    """Seed two sessions of identical Bucket-A read-only git commands."""
    wal_path.parent.mkdir(parents=True, exist_ok=True)
    events = [
        {
            "session_id": f"multistack-{stack}-wal-1",
            "tool_name": "shell",
            "command": "git status --short",
            "exit_code": 0,
            "ok": True,
            "timestamp": "2026-12-30T10:00:01Z",
            "tokens": 120,
            "latency_ms": 45.0,
        },
        {
            "session_id": f"multistack-{stack}-wal-1",
            "tool_name": "shell",
            "command": "git rev-parse --abbrev-ref HEAD",
            "exit_code": 0,
            "ok": True,
            "timestamp": "2026-12-30T10:00:02Z",
            "tokens": 90,
            "latency_ms": 32.0,
        },
        {
            "session_id": f"multistack-{stack}-wal-2",
            "tool_name": "shell",
            "command": "git status --short",
            "exit_code": 0,
            "ok": True,
            "timestamp": "2026-12-30T10:05:01Z",
            "tokens": 115,
            "latency_ms": 41.0,
        },
        {
            "session_id": f"multistack-{stack}-wal-2",
            "tool_name": "shell",
            "command": "git rev-parse --abbrev-ref HEAD",
            "exit_code": 0,
            "ok": True,
            "timestamp": "2026-12-30T10:05:02Z",
            "tokens": 88,
            "latency_ms": 29.0,
        },
    ]
    lines = [json.dumps(ev) for ev in events]
    wal_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return len(events)


def _list_pack_files(store_dir: Path) -> list[str]:
    if not store_dir.is_dir():
        return []
    excluded = {BOOTSTRAP_MARKER_FILENAME, CAPABILITY_INDEX_FILENAME}
    found: list[str] = []
    for entry in sorted(store_dir.iterdir(), key=lambda p: p.name):
        is_json_pack = entry.is_file() and entry.suffix == ".json" and entry.name not in excluded
        is_dir_pack = (
            entry.is_dir()
            and not entry.name.startswith(".")
            and ((entry / "active.json").is_file() or (entry / "v1.manifest.json").is_file())
        )
        if is_json_pack or is_dir_pack:
            found.append(entry.name)
    return found


def _scan_parent_path_leaks(
    *,
    ops_dir: Path,
    scorecard_json_text: str,
    plugin_root: Path,
) -> list[str]:
    """Scan ``.ops/`` text/JSON files and scorecard JSON for ``plugin_root`` leaks."""
    raw_root = str(plugin_root).rstrip("/\\")
    variants = {
        raw_root,
        raw_root.replace("\\", "/"),
        raw_root.replace("/", "\\"),
    }
    case_insensitive = os.name == "nt"
    needles = [v.lower() if case_insensitive else v for v in variants if v]

    leaks: list[str] = []

    def _has_needle(text: str) -> bool:
        haystack = text.lower() if case_insensitive else text
        return any(needle in haystack for needle in needles)

    if ops_dir.is_dir():
        for path in sorted(ops_dir.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix.lower() not in _LEAK_SCAN_SUFFIXES:
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if _has_needle(content):
                leaks.append(str(path.relative_to(ops_dir.parent)))

    if scorecard_json_text and _has_needle(scorecard_json_text):
        leaks.append("compounding_scorecard_json")

    return leaks


def _remove_tree_force(path: Path) -> None:
    def _on_error(func: Any, target: str, _exc_info: Any) -> None:
        try:
            os.chmod(target, stat.S_IWRITE)
        except OSError:
            pass
        func(target)

    if path.exists():
        shutil.rmtree(path, onerror=_on_error)


def _normalize_stacks(stacks: Sequence[str] | None) -> list[str]:
    if stacks is None:
        return list(SUPPORTED_STACKS)
    normalized: list[str] = []
    for item in stacks:
        key = str(item).strip().lower()
        if not key:
            continue
        if key not in SUPPORTED_STACKS:
            raise ValueError(
                f"Unsupported stack {item!r}; expected one of {', '.join(SUPPORTED_STACKS)}"
            )
        if key not in normalized:
            normalized.append(key)
    if not normalized:
        raise ValueError("At least one supported stack must be specified.")
    return normalized


def _elapsed_ms(start_ns: int) -> int:
    return int((time.perf_counter_ns() - start_ns) / 1_000_000)


def _run_stack_crucible(
    stack: str,
    *,
    plugin_root: Path,
    env: dict[str, str],
    keep_temp: bool,
) -> dict[str, Any]:
    stack_t0 = time.perf_counter_ns()
    root = Path(tempfile.mkdtemp(prefix=f"fractalpus-multistack-{stack}-"))
    repo = root / f"repo-{stack}"
    ops_dir = repo / ".ops"
    store_dir = ops_dir / "smartscripts"
    stages: dict[str, dict[str, Any]] = {}
    graduated_packs: list[str] = []
    scorecard_summary: dict[str, Any] = {}
    leaked_parent_paths: list[str] = []
    scorecard_json_text = ""

    try:
        _init_sterile_stack_repo(repo, stack)

        # Stage 1: init_org
        t0 = time.perf_counter_ns()
        init_rc, _init_out, init_err = _run_subprocess(
            [
                sys.executable,
                "-m",
                "fractalpus",
                "init",
                "--non-interactive",
                "--no-consent",
                "--yes",
                str(repo),
            ],
            cwd=plugin_root,
            env=env,
            timeout=120.0,
        )
        seed_info = ensure_project_smartscripts(repo)
        record_smartscripts_auto_activate_choice(repo, True)
        cfg_exists = (ops_dir / "fractalpus.json").is_file()
        seeded_packs = list(seed_info.get("seeded_packs") or [])
        pack_files_after_init = _list_pack_files(store_dir)
        stages["init_org"] = {
            "passed": bool(init_rc == 0 and cfg_exists and len(pack_files_after_init) >= 1),
            "duration_ms": _elapsed_ms(t0),
            "exit_code": init_rc,
            "config_exists": cfg_exists,
            "seeded_packs": seeded_packs,
            "seeded_pack_files": pack_files_after_init,
            "stderr": init_err.strip()[:300] if init_rc != 0 else "",
        }

        # Stage 2: session_start
        t0 = time.perf_counter_ns()
        ss_rc, ss_out, ss_err = _run_subprocess(
            [sys.executable, str(plugin_root / "hooks" / "session_start.py")],
            cwd=repo,
            stdin_payload={
                "cwd": str(repo),
                "workspacePaths": [str(repo)],
                "session_id": f"multistack-{stack}",
                "level": "L0",
            },
            env=env,
            timeout=120.0,
        )
        ss_json = _parse_json_output(ss_out)
        stages["session_start"] = {
            "passed": bool(ss_rc == 0 and isinstance(ss_json, dict)),
            "duration_ms": _elapsed_ms(t0),
            "exit_code": ss_rc,
            "json_valid": isinstance(ss_json, dict),
            "stderr": ss_err.strip()[:300] if ss_rc != 0 else "",
        }

        # Stage 3: wal_graduation
        t0 = time.perf_counter_ns()
        wal_path = ops_dir / "tool_calls_wal.jsonl"
        seeded_events = _seed_bucket_a_wal(wal_path, stack)
        grad_report = mine_and_graduate(
            wal_path,
            store_dir=store_dir,
            repo_root=repo,
            min_occurrences=2,
            min_len=2,
            max_len=5,
            shadow_cwd=repo,
        )
        skills_graduated = int(grad_report.skills_graduated)
        skills_already = int(grad_report.skills_already_graduated)
        for rec in grad_report.receipts:
            if rec.status in ("graduated", "already_graduated"):
                skill_dir = store_dir / rec.skill_id
                if (skill_dir / "v1.manifest.json").is_file() or (
                    skill_dir / "active.json"
                ).is_file():
                    graduated_packs.append(rec.skill_id)
        graduated_packs = sorted(set(graduated_packs))
        stages["wal_graduation"] = {
            "passed": bool(
                (skills_graduated >= 1 or skills_already >= 1) and len(graduated_packs) >= 1
            ),
            "duration_ms": _elapsed_ms(t0),
            "seeded_wal_events": seeded_events,
            "motifs_discovered": int(grad_report.motifs_discovered),
            "skills_graduated": skills_graduated,
            "skills_already_graduated": skills_already,
            "graduated_packs": graduated_packs,
        }

        # Stage 4: pre_invocation
        t0 = time.perf_counter_ns()
        pi_rc, pi_out, pi_err = _run_subprocess(
            [sys.executable, str(plugin_root / "hooks" / "pre_invocation_dispatcher.py")],
            cwd=repo,
            stdin_payload={
                "cwd": str(repo),
                "workspacePaths": [str(repo)],
                "session_id": f"multistack-{stack}",
                "prompt": "verify repository health and run tests",
            },
            env=env,
            timeout=120.0,
        )
        pi_json = _parse_json_output(pi_out)
        has_inject_steps = bool(
            isinstance(pi_json, dict) and isinstance(pi_json.get("injectSteps"), list)
        )
        stages["pre_invocation"] = {
            "passed": bool(pi_rc == 0 and isinstance(pi_json, dict)),
            "duration_ms": _elapsed_ms(t0),
            "exit_code": pi_rc,
            "json_valid": isinstance(pi_json, dict),
            "has_inject_steps": has_inject_steps,
            "stderr": pi_err.strip()[:300] if pi_rc != 0 else "",
        }

        # Stage 5: bus_resume
        t0 = time.perf_counter_ns()
        br_rc, br_out, br_err = _run_subprocess(
            [
                sys.executable,
                "-m",
                "fractalpus",
                "bus-resume",
                "--ops-dir",
                str(ops_dir),
                "--dry-run",
                "--json",
            ],
            cwd=repo,
            env=env,
            timeout=120.0,
        )
        br_json = _parse_json_output(br_out)
        stages["bus_resume"] = {
            "passed": bool(br_rc == 0 and isinstance(br_json, dict)),
            "duration_ms": _elapsed_ms(t0),
            "exit_code": br_rc,
            "json_valid": isinstance(br_json, dict),
            "stderr": br_err.strip()[:300] if br_rc != 0 else "",
        }

        # Stage 6: compounding_scorecard
        t0 = time.perf_counter_ns()
        sc_direct = compute_compounding_scorecard(repo)
        sc_rc, sc_out, sc_err = _run_subprocess(
            [
                sys.executable,
                "-m",
                "fractalpus",
                "compounding-scorecard",
                "--repo",
                str(repo),
                "--json",
            ],
            cwd=repo,
            env=env,
            timeout=120.0,
        )
        sc_cli = _parse_json_output(sc_out)
        scorecard_json_text = sc_out if sc_out.strip() else json.dumps(sc_direct)
        if isinstance(sc_cli, dict):
            scorecard_summary = {
                "schema_version": sc_cli.get("schema_version"),
                "ok": sc_cli.get("ok"),
                "computed_in_ms": sc_cli.get("computed_in_ms"),
                "smartscripts": sc_cli.get("smartscripts")
                or sc_direct.get("smartscripts"),
            }
        elif isinstance(sc_direct, dict):
            scorecard_summary = {
                "schema_version": sc_direct.get("schema_version"),
                "ok": sc_direct.get("ok"),
                "computed_in_ms": sc_direct.get("computed_in_ms"),
                "smartscripts": sc_direct.get("smartscripts"),
            }
        stages["compounding_scorecard"] = {
            "passed": bool(
                sc_rc == 0 and isinstance(sc_cli, dict) and isinstance(sc_direct, dict)
            ),
            "duration_ms": _elapsed_ms(t0),
            "exit_code": sc_rc,
            "json_valid": isinstance(sc_cli, dict),
            "stderr": sc_err.strip()[:300] if sc_rc != 0 else "",
        }

        leaked_parent_paths = _scan_parent_path_leaks(
            ops_dir=ops_dir,
            scorecard_json_text=scorecard_json_text,
            plugin_root=plugin_root,
        )
    except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        stages["error"] = {
            "passed": False,
            "duration_ms": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        if not keep_temp:
            _remove_tree_force(root)

    all_stages_passed = bool(
        stages
        and all(bool(stage.get("passed")) for stage in stages.values())
        and "error" not in stages
    )
    ok = bool(all_stages_passed and not leaked_parent_paths)

    result: dict[str, Any] = {
        "stack": stack,
        "ok": ok,
        "duration_ms": _elapsed_ms(stack_t0),
        "leaked_parent_paths": leaked_parent_paths,
        "graduated_packs": graduated_packs,
        "scorecard_summary": scorecard_summary,
        "stages": stages,
    }
    if keep_temp:
        result["temp_root"] = str(root)
    return result


def run_multistack_cleanroom_suite(
    *,
    stacks: Sequence[str] | None = None,
    keep_temp: bool = False,
) -> dict[str, Any]:
    """Run the clean-room multi-stack lifecycle crucible across selected stacks."""
    suite_t0 = time.perf_counter_ns()
    selected_stacks = _normalize_stacks(stacks)
    plugin_root = _resolve_plugin_root()
    env = _subprocess_env(plugin_root)

    stack_results: dict[str, dict[str, Any]] = {}
    for stack in selected_stacks:
        stack_results[stack] = _run_stack_crucible(
            stack,
            plugin_root=plugin_root,
            env=env,
            keep_temp=keep_temp,
        )

    ok = bool(stack_results and all(bool(r.get("ok")) for r in stack_results.values()))
    return {
        "schema_version": MULTISTACK_CRUCIBLE_SCHEMA_VERSION,
        "ok": ok,
        "duration_ms": _elapsed_ms(suite_t0),
        "stacks": stack_results,
    }
