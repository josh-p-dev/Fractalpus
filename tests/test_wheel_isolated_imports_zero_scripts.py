"""Wheel-isolation import purity tests: zero unguarded top-level `scripts` imports in `fractalpus/`.

Issue #5117: Downstream repos installing Fractalpus from a wheel do not have repo-root
`scripts` on `sys.path`. Any unguarded top-level `import scripts` or `from scripts.*`
inside `fractalpus/` crashes `fractalpus autopilot` or `fractalpus upgrade` with
`ModuleNotFoundError: No module named 'scripts...'`.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FRACTALPUS_DIR = REPO_ROOT / "fractalpus"

_ISOLATED_IMPORT_SCRIPT = r"""
import importlib
import importlib.abc
import sys


class _BlockScriptsFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "scripts" or fullname.startswith("scripts."):
            raise ModuleNotFoundError(f"Blocked scripts import in wheel test: {fullname}", name=fullname)
        return None


# Purge any pre-loaded scripts modules and block future imports
for mod_name in list(sys.modules):
    if mod_name == "scripts" or mod_name.startswith("scripts."):
        del sys.modules[mod_name]

sys.meta_path.insert(0, _BlockScriptsFinder())

MODULES = [
    "fractalpus",
    "fractalpus.autopilot",
    "fractalpus.cli",
    "fractalpus.ghost_hands",
    "fractalpus.upgrade_cells.downstream_auto_upgrade",
]

for mod in MODULES:
    importlib.import_module(mod)

print("WHEEL_ISOLATED_IMPORTS_OK")
"""


def _is_scripts_module(name: str | None) -> bool:
    return bool(name) and (name == "scripts" or name.startswith("scripts."))


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return bool(isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _collect_unguarded_top_level_scripts_imports(
    stmts: list[ast.stmt],
    *,
    rel_path: str,
    violations: list[str],
) -> None:
    for stmt in stmts:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if _is_scripts_module(alias.name):
                    violations.append(f"{rel_path}:{stmt.lineno}: import {alias.name}")
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.level == 0 and _is_scripts_module(stmt.module):
                names = ", ".join(a.name for a in stmt.names)
                violations.append(f"{rel_path}:{stmt.lineno}: from {stmt.module} import {names}")
        elif isinstance(stmt, ast.If):
            if _is_type_checking_if(stmt):
                continue
            _collect_unguarded_top_level_scripts_imports(
                stmt.body, rel_path=rel_path, violations=violations
            )
            _collect_unguarded_top_level_scripts_imports(
                stmt.orelse, rel_path=rel_path, violations=violations
            )


def test_zero_unguarded_top_level_scripts_imports_in_fractalpus() -> None:
    """AST scan asserting ZERO unguarded top-level `scripts` imports in `fractalpus/`."""
    violations: list[str] = []
    for py_file in sorted(FRACTALPUS_DIR.rglob("*.py")):
        rel_path = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel_path)
        _collect_unguarded_top_level_scripts_imports(
            tree.body, rel_path=rel_path, violations=violations
        )
    assert violations == [], (
        "Found unguarded top-level `scripts` imports inside `fractalpus/`:\n"
        + "\n".join(f"  - {v}" for v in violations)
    )


def test_wheel_isolated_core_imports_succeed_without_scripts_on_meta_path() -> None:
    """Subprocess behavioral test blocking `scripts` on `sys.meta_path`."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-c", _ISOLATED_IMPORT_SCRIPT],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Isolated wheel import test failed (exit={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    assert "WHEEL_ISOLATED_IMPORTS_OK" in proc.stdout
