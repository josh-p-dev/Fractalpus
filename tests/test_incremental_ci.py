"""Unit tests for fractalpus.incremental_ci."""

from __future__ import annotations

from pathlib import Path

from fractalpus.incremental_ci import build_import_graph, select_affected_tests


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
        "changed_files",
        "selected_tests",
        "fallback_full_suite",
        "rationale",
    }
    assert result["changed_files"] == ["fractalpus/alpha.py"]
    assert result["selected_tests"] == ["tests/test_alpha.py"]
    assert result["fallback_full_suite"] is False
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
    assert result["fallback_full_suite"] is False
    assert result["selected_tests"] == ["tests/test_good.py"]
