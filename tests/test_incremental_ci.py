"""Unit tests for fractalpus.incremental_ci."""

from __future__ import annotations

from pathlib import Path

from fractalpus.incremental_ci import (
    build_import_graph,
    normalize_repo_path,
    select_affected_tests,
)


def _write(repo: Path, rel: str, content: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_select_affected_tests_return_contract(tmp_path: Path) -> None:
    _write(tmp_path, "fractalpus/__init__.py", "")
    _write(tmp_path, "fractalpus/alpha.py", "VAL = 1\n")
    _write(tmp_path, "tests/test_alpha.py", "from fractalpus.alpha import VAL\n")

    result = select_affected_tests(tmp_path, ["fractalpus/alpha.py"])
    assert set(result.keys()) == {
        "schema_version",
        "mode",
        "changed_files",
        "selected_tests",
        "total_tests",
        "selection_ratio",
        "fallback_full_suite",
        "full_suite",
        "fail_closed_reason",
        "kill_switch_active",
        "selection_reasons",
        "graph_hash",
        "cache_key",
        "cache_hit",
        "deleted_tests",
        "rationale",
    }
    assert result["schema_version"] == "2.0"
    assert result["changed_files"] == ["fractalpus/alpha.py"]
    assert result["selected_tests"] == ["tests/test_alpha.py"]
    assert result["fallback_full_suite"] is False
    assert result["full_suite"] is False
    assert result["fail_closed_reason"] is None
    assert result["graph_hash"].startswith("sha256:")
    assert result["cache_key"].startswith("ast-graph-v2-")
    assert isinstance(result["rationale"], str) and result["rationale"]


def test_init_reexport_from_submod_import_symbol(tmp_path: Path) -> None:
    _write(tmp_path, "fractalpus/pkg/__init__.py", "from .submod import Foo\n")
    _write(tmp_path, "fractalpus/pkg/submod.py", "class Foo:\n    pass\n")
    _write(tmp_path, "tests/test_pkg_consumer.py", "from fractalpus.pkg import Foo\n")
    _write(tmp_path, "tests/test_unrelated.py", "assert True\n")

    result = select_affected_tests(tmp_path, ["fractalpus/pkg/submod.py"])
    assert result["fallback_full_suite"] is False
    assert result["selected_tests"] == ["tests/test_pkg_consumer.py"]

    direct = select_affected_tests(tmp_path, ["fractalpus/pkg/__init__.py"])
    assert direct["fallback_full_suite"] is False
    assert direct["selected_tests"] == ["tests/test_pkg_consumer.py"]


def test_init_reexport_from_dot_import_submod(tmp_path: Path) -> None:
    _write(tmp_path, "fractalpus/pkg/__init__.py", "from . import submod\n")
    _write(tmp_path, "fractalpus/pkg/submod.py", "X = 42\n")
    _write(tmp_path, "tests/test_pkg_import.py", "import fractalpus.pkg\n")
    _write(tmp_path, "tests/test_other.py", "assert True\n")

    result = select_affected_tests(tmp_path, ["fractalpus/pkg/submod.py"])
    assert result["fallback_full_suite"] is False
    assert result["selected_tests"] == ["tests/test_pkg_import.py"]


def test_deleted_test_file_is_excluded(tmp_path: Path) -> None:
    _write(tmp_path, "tests/test_keep.py", "assert True\n")

    result = select_affected_tests(tmp_path, ["tests/test_deleted.py"])
    assert result["fallback_full_suite"] is False
    assert result["selected_tests"] == []


def test_deleted_non_test_module_propagates_from_parent_init(tmp_path: Path) -> None:
    _write(tmp_path, "fractalpus/pkg/__init__.py", "# re-export\n")
    _write(tmp_path, "tests/test_pkg.py", "import fractalpus.pkg\n")
    _write(tmp_path, "tests/test_other.py", "assert True\n")

    result = select_affected_tests(tmp_path, ["fractalpus/pkg/removed.py"])
    assert result["fallback_full_suite"] is False
    assert result["selected_tests"] == ["tests/test_pkg.py"]


def test_deleted_non_test_module_without_parent_dependents_falls_back(tmp_path: Path) -> None:
    _write(tmp_path, "fractalpus/orphan/__init__.py", "")
    _write(tmp_path, "tests/test_one.py", "assert True\n")
    _write(tmp_path, "tests/test_two.py", "assert True\n")

    result = select_affected_tests(tmp_path, ["fractalpus/orphan/removed.py"])
    assert result["fallback_full_suite"] is True
    assert result["selected_tests"] == ["tests/test_one.py", "tests/test_two.py"]
    assert "deleted" in result["rationale"].lower()


def test_deleted_non_test_module_without_parent_init_falls_back(tmp_path: Path) -> None:
    _write(tmp_path, "tests/test_one.py", "assert True\n")

    result = select_affected_tests(tmp_path, ["scripts/removed_script.py"])
    assert result["fallback_full_suite"] is True
    assert result["selected_tests"] == ["tests/test_one.py"]
    assert "deleted" in result["rationale"].lower()


def test_multilevel_relative_imports_and_out_of_bounds(tmp_path: Path) -> None:
    _write(tmp_path, "fractalpus/__init__.py", "")
    _write(tmp_path, "fractalpus/top.py", "TOP = 1\n")
    _write(tmp_path, "fractalpus/a/__init__.py", "")
    _write(tmp_path, "fractalpus/a/mid.py", "MID = 2\n")
    _write(
        tmp_path,
        "fractalpus/a/b/leaf.py",
        "from ..mid import MID\n"
        "from ... import top\n"
        "from ...... import nonexistent\n",
    )
    _write(tmp_path, "tests/test_leaf.py", "import fractalpus.a.b.leaf\n")

    graph = build_import_graph(tmp_path)
    assert "fractalpus/a/mid.py" in graph["fractalpus/a/b/leaf.py"]
    assert "fractalpus/top.py" in graph["fractalpus/a/b/leaf.py"]

    res_mid = select_affected_tests(tmp_path, ["fractalpus/a/mid.py"])
    assert res_mid["fallback_full_suite"] is False
    assert res_mid["selected_tests"] == ["tests/test_leaf.py"]

    res_top = select_affected_tests(tmp_path, ["fractalpus/top.py"])
    assert res_top["fallback_full_suite"] is False
    assert res_top["selected_tests"] == ["tests/test_leaf.py"]


def test_syntax_error_files_do_not_crash(tmp_path: Path) -> None:
    _write(tmp_path, "fractalpus/broken.py", "def broken(:\n    pass\n")
    _write(tmp_path, "fractalpus/good.py", "OK = True\n")
    _write(tmp_path, "tests/test_good.py", "from fractalpus.good import OK\n")

    graph = build_import_graph(tmp_path)
    assert "fractalpus/broken.py" in graph
    assert graph["fractalpus/broken.py"] == set()

    result = select_affected_tests(tmp_path, ["fractalpus/broken.py", "fractalpus/good.py"])
    assert result["fallback_full_suite"] is True
    assert result["fail_closed_reason"] == "ast_parse_error:fractalpus/broken.py"


def test_normalize_repo_path() -> None:
    assert normalize_repo_path("./.github/workflows/ci.yml") == ".github/workflows/ci.yml"
    assert normalize_repo_path(r"fractalpus\sub\mod.py") == "fractalpus/sub/mod.py"


def test_kill_switch_env_var_forces_full_suite(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path, "tests/test_one.py", "def test_1(): pass\n")
    _write(tmp_path, "tests/test_two.py", "def test_2(): pass\n")
    monkeypatch.setenv("FRACTALPUS_CI_FULL", "1")

    result = select_affected_tests(tmp_path, ["tests/test_one.py"])
    assert result["fallback_full_suite"] is True
    assert result["kill_switch_active"] is True
    assert result["fail_closed_reason"] is not None
    assert "FRACTALPUS_CI_FULL" in result["fail_closed_reason"]


def test_spec_from_file_location_edge_extractor(tmp_path: Path) -> None:
    _write(tmp_path, "scripts/tool.py", "X = 1\n")
    _write(
        tmp_path,
        "tests/test_tool.py",
        "import importlib.util\n"
        "spec = importlib.util.spec_from_file_location('tool', 'scripts/tool.py')\n",
    )
    _write(tmp_path, "tests/test_other.py", "def test_o(): pass\n")

    result = select_affected_tests(tmp_path, ["scripts/tool.py"])
    assert "tests/test_tool.py" in result["selected_tests"]
    assert "tests/test_other.py" not in result["selected_tests"]


def test_subprocess_run_script_edge_extractor(tmp_path: Path) -> None:
    _write(tmp_path, "scripts/helper.py", "print('hi')\n")
    _write(
        tmp_path,
        "tests/test_helper.py",
        "import subprocess, sys\n"
        "def test_h():\n"
        "    subprocess.run([sys.executable, 'scripts/helper.py'])\n",
    )
    _write(tmp_path, "tests/test_other.py", "def test_o(): pass\n")

    result = select_affected_tests(tmp_path, ["scripts/helper.py"])
    assert "tests/test_helper.py" in result["selected_tests"]
    assert "tests/test_other.py" not in result["selected_tests"]


def test_fixtures_excluded_from_test_discovery(tmp_path: Path) -> None:
    _write(tmp_path, "tests/test_real.py", "def test_r(): pass\n")
    _write(tmp_path, "tests/fixtures/test_sample.py", "def test_s(): pass\n")

    result = select_affected_tests(tmp_path, ["tests/test_real.py"])
    assert "tests/test_real.py" in result["selected_tests"]
    assert "tests/fixtures/test_sample.py" not in result["selected_tests"]


def test_unknown_non_python_asset_fails_closed(tmp_path: Path) -> None:
    _write(tmp_path, "tests/test_one.py", "def test_1(): pass\n")
    _write(tmp_path, "mystery.bin", "binary")

    result = select_affected_tests(tmp_path, ["mystery.bin"])
    assert result["fallback_full_suite"] is True
    assert result["fail_closed_reason"] == "unknown_asset:mystery.bin"


def test_conftest_triggers_fail_closed(tmp_path: Path) -> None:
    _write(tmp_path, "tests/test_one.py", "def test_1(): pass\n")
    _write(tmp_path, "tests/conftest.py", "")

    res_tests = select_affected_tests(tmp_path, ["tests/conftest.py"])
    assert res_tests["fallback_full_suite"] is True

    _write(tmp_path, "conftest.py", "")
    res_root = select_affected_tests(tmp_path, ["conftest.py"])
    assert res_root["fallback_full_suite"] is True


def test_unresolvable_dynamic_import_fails_closed(tmp_path: Path) -> None:
    _write(tmp_path, "fractalpus/__init__.py", "")
    _write(
        tmp_path,
        "fractalpus/dyn.py",
        "import importlib\n"
        "def load(name):\n"
        "    return importlib.import_module(name)\n",
    )
    _write(tmp_path, "tests/test_dyn.py", "import fractalpus.dyn\n")

    result = select_affected_tests(tmp_path, ["fractalpus/dyn.py"])
    assert result["fallback_full_suite"] is True


def test_blast_radius_percentage_ceiling_fails_closed(tmp_path: Path) -> None:
    _write(tmp_path, "fractalpus/__init__.py", "")
    _write(tmp_path, "fractalpus/core.py", "VAL = 1\n")
    for i in range(10):
        body = "from fractalpus.core import VAL\n" if i < 5 else "def test_ok(): pass\n"
        _write(tmp_path, f"tests/test_{i}.py", body)

    result = select_affected_tests(tmp_path, ["fractalpus/core.py"])
    assert result["fallback_full_suite"] is True
