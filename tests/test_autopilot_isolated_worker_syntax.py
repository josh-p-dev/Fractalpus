"""Regression tests for inline Python snippets in autopilot daemon supervisor."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

from fractalpus.autopilot import daemon_supervisor
from fractalpus.autopilot.daemon_supervisor import _ISOLATED_SUBSYSTEM_WORKER_CODE
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_SUPERVISOR_PATH = Path(daemon_supervisor.__file__).resolve()


def _extract_inline_python_snippets(source_path: Path) -> list[tuple[str, str]]:
    """Collect ``*_CODE`` constants and inline ``python -c <code>`` literals."""
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(source_path))
    string_vars: dict[str, str] = {}
    snippets: list[tuple[str, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    string_vars[target.id] = node.value.value
                    if target.id.endswith("_CODE"):
                        snippets.append((f"{target.id}@{node.lineno}", node.value.value))
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            string_vars[node.target.id] = node.value.value
            if node.target.id.endswith("_CODE"):
                snippets.append((f"{node.target.id}@{node.lineno}", node.value.value))

    for node in ast.walk(tree):
        if isinstance(node, ast.List | ast.Tuple):
            elts = node.elts
            for idx, elt in enumerate(elts[:-1]):
                if isinstance(elt, ast.Constant) and elt.value == "-c":
                    next_elt = elts[idx + 1]
                    if isinstance(next_elt, ast.Constant) and isinstance(next_elt.value, str):
                        snippets.append((f"inline_-c@{next_elt.lineno}", next_elt.value))
                    elif isinstance(next_elt, ast.Name) and next_elt.id in string_vars:
                        snippets.append((f"inline_-c:{next_elt.id}@{next_elt.lineno}", string_vars[next_elt.id]))

    return snippets


def _build_env(*extra_pythonpath: Path) -> dict[str, str]:
    env = os.environ.copy()
    repo_root = _SUPERVISOR_PATH.parents[2]
    parts = [str(p) for p in (*extra_pythonpath, repo_root)]
    existing = env.get("PYTHONPATH", "")
    if existing:
        parts.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def test_isolated_subsystem_worker_code_compiles() -> None:
    compile(_ISOLATED_SUBSYSTEM_WORKER_CODE, "<worker>", "exec")


def test_all_daemon_supervisor_inline_python_snippets_compile() -> None:
    snippets = _extract_inline_python_snippets(_SUPERVISOR_PATH)
    assert len(snippets) >= 2, f"expected >=2 inline snippets in {_SUPERVISOR_PATH}, found {snippets!r}"
    for label, code in snippets:
        compile(code, f"daemon_supervisor:{label}", "exec")


def test_isolated_worker_executes_valid_callable(tmp_path: Path) -> None:
    mod_name = "probe_valid_subsystem_5708"
    mod_file = tmp_path / f"{mod_name}.py"
    mod_file.write_text(
        "def run_tick(repo_dir, payload):\n"
        "    return {'ok': True, 'repo': str(repo_dir), 'echo': payload['value']}\n",
        encoding="utf-8",
    )
    payload = {"value": 42}
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            _ISOLATED_SUBSYSTEM_WORKER_CODE,
            mod_name,
            "run_tick",
            str(tmp_path),
            json.dumps(payload),
        ],
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
        env=_build_env(tmp_path),
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "SyntaxError" not in proc.stderr
    parsed = json.loads(proc.stdout.strip())
    assert parsed == {"ok": True, "repo": str(tmp_path), "echo": 42}


def test_isolated_worker_skips_missing_optional_benchmarks_module(tmp_path: Path) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            _ISOLATED_SUBSYSTEM_WORKER_CODE,
            "fractalpus.benchmarks.nonexistent_optional_probe_5708",
            "run_tick",
            str(tmp_path),
            "{}",
        ],
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
        env=_build_env(),
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "SyntaxError" not in proc.stderr
    parsed = json.loads(proc.stdout.strip())
    assert parsed["ok"] is True
    assert parsed["status"] == "skipped_optional_dependency"
    assert parsed["missing_module"].startswith("fractalpus.benchmarks")


def test_isolated_worker_propagates_non_optional_module_not_found(tmp_path: Path) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            _ISOLATED_SUBSYSTEM_WORKER_CODE,
            "definitely_missing_non_optional_module_5708",
            "run_tick",
            str(tmp_path),
            "{}",
        ],
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
        env=_build_env(),
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode != 0
    assert "ModuleNotFoundError" in proc.stderr
    assert "SyntaxError" not in proc.stderr
