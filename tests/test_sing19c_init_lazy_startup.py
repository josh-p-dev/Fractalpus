"""Tests for lazy cold-start behavior of fractalpus.__init__ (SING-19C #9811)."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_isolated(code: str) -> subprocess.CompletedProcess[str]:
    bootstrap = (
        "import sys; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        + code
    )
    return subprocess.run(
        [sys.executable, "-I", "-c", bootstrap],
        capture_output=True,
        text=True,
        check=False,
    )


def test_import_fractalpus_skips_eager_heavy_modules() -> None:
    proc = _run_isolated(
        "tracked = ('json', 're', 'tomllib', 'importlib.metadata'); "
        "before = {m for m in tracked if m in sys.modules}; "
        "import fractalpus; "
        "after = {m for m in tracked if m in sys.modules}; "
        "added = sorted(after - before); "
        "always_absent = sorted(m for m in ('json', 'tomllib', 'importlib.metadata') if m in sys.modules); "
        "cached = '__version__' in fractalpus.__dict__; "
        "print(repr({'added': added, 'always_absent': always_absent, 'cached': cached}))"
    )
    assert proc.returncode == 0, proc.stderr
    result = ast.literal_eval(proc.stdout.strip())
    assert result["added"] == [], f"fractalpus import eagerly loaded: {result['added']}"
    assert result["always_absent"] == [], f"Unexpectedly present in sys.modules: {result['always_absent']}"
    assert result["cached"] is False, "__version__ should not be resolved at import time"


def test_init_has_no_top_level_heavy_imports() -> None:
    init_path = REPO_ROOT / "fractalpus" / "__init__.py"
    tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
    top_level_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level_imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.add(node.module.split(".")[0])
    forbidden = sorted(top_level_imports & {"importlib", "json", "re", "tomllib"})
    assert forbidden == [], f"Forbidden top-level imports in fractalpus/__init__.py: {forbidden}"


def test_lazy_version_matches_plugin_json_and_caches() -> None:
    plugin_json = REPO_ROOT / "plugin.json"
    expected_version = json.loads(plugin_json.read_text(encoding="utf-8"))["version"]

    proc = _run_isolated(
        "import fractalpus; "
        "before = '__version__' in fractalpus.__dict__; "
        "ver = fractalpus.__version__; "
        "after = '__version__' in fractalpus.__dict__; "
        "cached_val = fractalpus.__dict__.get('__version__'); "
        "print(repr({'before': before, 'ver': ver, 'after': after, 'cached_val': cached_val}))"
    )
    assert proc.returncode == 0, proc.stderr
    result = ast.literal_eval(proc.stdout.strip())
    assert result["before"] is False
    assert result["ver"] == expected_version
    assert result["after"] is True
    assert result["cached_val"] == expected_version


def test_dir_all_and_lazy_exports_preserved() -> None:
    proc = _run_isolated(
        "import fractalpus; "
        "d = dir(fractalpus); "
        "missing = [name for name in fractalpus.__all__ if name not in d]; "
        "has_guard = callable(fractalpus._maybe_install_pythonw_silent_popen_guard); "
        "has_sets = ("
        "isinstance(fractalpus._LAZY_SUBMODULES, frozenset) "
        "and isinstance(fractalpus._PATHS_EXPORTS, frozenset) "
        "and isinstance(fractalpus._PUBLIC_API_EXPORTS, frozenset)"
        "); "
        "plugin_root = fractalpus.get_plugin_root(); "
        "api_ver = fractalpus.API_VERSION; "
        "print(repr({"
        "'missing': missing, "
        "'has_guard': has_guard, "
        "'has_sets': has_sets, "
        "'has_plugin_root': bool(plugin_root), "
        "'has_api_ver': bool(api_ver)"
        "}))"
    )
    assert proc.returncode == 0, proc.stderr
    result = ast.literal_eval(proc.stdout.strip())
    assert result["missing"] == [], f"Missing from dir(fractalpus): {result['missing']}"
    assert result["has_guard"] is True
    assert result["has_sets"] is True
    assert result["has_plugin_root"] is True
    assert result["has_api_ver"] is True
