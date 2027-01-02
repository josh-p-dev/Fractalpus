"""Tests for the HYP-7A (#9608) strangler extraction of check_organ_wiring helpers."""

from __future__ import annotations

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

from fractalpus.strangler_cells import check_organ_wiring_helpers as helpers

REPO_ROOT = Path(__file__).resolve().parents[1]
HELPERS_PATH = REPO_ROOT / "fractalpus" / "strangler_cells" / "check_organ_wiring_helpers.py"
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_organ_wiring.py"

EXTRACTED_SYMBOLS: tuple[str, ...] = (
    "_norm_path",
    "_path_to_module_id",
    "_is_test_rel_path",
    "_is_type_checking_if",
    "_iter_runtime_nodes",
    "_resolve_relative_import",
    "_declares_cell_registration",
    "_extract_dynamic_import_literal",
    "_resolve_target_module",
    "_extract_excluded_module_names",
    "_extract_dynamic_hook_edges",
    "_extract_all_literal_names",
    "_iter_module_level_runtime_stmts",
    "_extract_facade_getters",
    "_extract_facade_getter_call_attrs",
    "_extract_reexport_map",
    "_extract_runtime_import_bindings",
    "_is_silent_except_handler",
    "_collect_binding_refs",
    "_refs_match_binding",
    "_node_references_binding",
    "_is_all_assignment",
    "_collect_loaded_names_single",
    "_collect_loaded_names",
)


def _load_script_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_check_organ_wiring_under_test", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_path_and_test_detection_helpers() -> None:
    assert helpers._norm_path(r".\fractalpus\bus\launch.py") == "fractalpus/bus/launch.py"
    assert helpers._norm_path("./scripts/check_organ_wiring.py") == "scripts/check_organ_wiring.py"

    assert helpers._path_to_module_id("fractalpus/bus/launch.py") == "fractalpus.bus.launch"
    assert helpers._path_to_module_id("fractalpus/bus/__init__.py") == "fractalpus.bus"

    assert helpers._is_test_rel_path("tests/test_example.py") is True
    assert helpers._is_test_rel_path("pkg/sub/foo_test.py") is True
    assert helpers._is_test_rel_path("pkg/sub/test_helper.py") is True
    assert helpers._is_test_rel_path("pkg/sub/neg_compile_test/case.blood") is True
    assert helpers._is_test_rel_path("fractalpus/bus/launch.py") is False


def test_type_checking_and_iter_runtime_nodes() -> None:
    src = (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    import only_for_types\n"
        "else:\n"
        "    import runtime_else_mod\n"
        "if typing.TYPE_CHECKING:\n"
        "    import also_skipped\n"
        "import real_runtime_mod\n"
    )
    tree = ast.parse(src)
    ifs = [n for n in tree.body if isinstance(n, ast.If)]
    assert helpers._is_type_checking_if(ifs[0]) is True
    assert helpers._is_type_checking_if(ifs[1]) is True

    imported = {
        alias.name
        for node in helpers._iter_runtime_nodes(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert imported == {"runtime_else_mod", "real_runtime_mod"}


def test_resolve_relative_and_target_module() -> None:
    assert helpers._resolve_relative_import("a.b.c", 1, "d") == "a.b.c.d"
    assert helpers._resolve_relative_import("a.b.c", 2, "x") == "a.b.x"
    assert helpers._resolve_relative_import("a.b.c", 3, None) == "a"
    assert helpers._resolve_relative_import("a.b", 4, "z") is None

    known = {"fractalpus", "fractalpus.bus", "fractalpus.bus.launch"}
    assert helpers._resolve_target_module("fractalpus.bus.launch", known) == "fractalpus.bus.launch"
    assert helpers._resolve_target_module("fractalpus.bus.launch.fn", known) == "fractalpus.bus.launch"
    assert helpers._resolve_target_module("other.pkg", known) is None


def test_extract_all_and_excluded_module_names() -> None:
    src = (
        "__all__ = ['alpha', 'beta'] + ['gamma']\n"
        "__all__: list[str] = ['delta']\n"
        "__all__ += ('epsilon',)\n"
        "__all__.extend(['zeta'])\n"
        "_EXCLUDED_MODULES = frozenset({'skip_a', 'skip_b'})\n"
    )
    tree = ast.parse(src)
    assert helpers._extract_all_literal_names(tree) == {
        "alpha",
        "beta",
        "gamma",
        "delta",
        "epsilon",
        "zeta",
    }
    assert helpers._extract_excluded_module_names(tree) == {"skip_a", "skip_b"}


def test_extract_runtime_import_bindings_and_reexports() -> None:
    src = (
        "from typing import TYPE_CHECKING\n"
        "__all__ = ['pub_fn']\n"
        "import fractalpus.bus.launch as launch_mod\n"
        "import fractalpus.bus.core as core_mod\n"
        "import fractalpus.bus.core\n"
        "from .sub import pub_fn, helper as helper\n"
        "from .sub import *\n"
        "if TYPE_CHECKING:\n"
        "    import fractalpus.ignored_type_mod\n"
        "importlib.import_module('fractalpus.dyn_mod')\n"
    )
    tree = ast.parse(src)
    known = {
        "fractalpus.bus.launch",
        "fractalpus.bus.core",
        "fractalpus.pkg.sub",
        "fractalpus.dyn_mod",
        "fractalpus.ignored_type_mod",
    }
    edges, bindings = helpers._extract_runtime_import_bindings(
        tree,
        package="fractalpus.pkg",
        known_modules=known,
    )
    assert edges == {
        "fractalpus.bus.launch",
        "fractalpus.bus.core",
        "fractalpus.pkg.sub",
        "fractalpus.dyn_mod",
    }
    assert ("launch_mod", None) in bindings["fractalpus.bus.launch"]
    assert ("*", None) in bindings["fractalpus.pkg.sub"]
    assert ("__dynamic__", None) in bindings["fractalpus.dyn_mod"]

    reexports = helpers._extract_reexport_map(
        tree,
        package="fractalpus.pkg",
        known_modules=known,
    )
    assert reexports == {"fractalpus.pkg.sub": {"pub_fn", "helper"}}


def test_is_silent_except_handler() -> None:
    cases = {
        "try:\n    x()\nexcept Exception:\n    pass\n": True,
        "try:\n    x()\nexcept Exception:\n    ...\n": True,
        "try:\n    x()\nexcept Exception:\n    return None\n": True,
        "try:\n    x()\nexcept Exception:\n    return False\n": True,
        "try:\n    x()\nexcept Exception:\n    return 0\n": True,
        "try:\n    x()\nexcept Exception:\n    return 1\n": False,
        "try:\n    x()\nexcept Exception:\n    log_err()\n": False,
    }
    for src, expected in cases.items():
        try_node = ast.parse(src).body[0]
        assert isinstance(try_node, ast.Try)
        assert helpers._is_silent_except_handler(try_node.handlers[0]) is expected


def test_binding_ref_and_loaded_name_helpers() -> None:
    node = ast.parse("result = foo(bar).baz + pkg.sub.qux").body[0]
    loaded, attrs = helpers._collect_binding_refs(node)
    assert {"foo", "bar", "pkg"}.issubset(loaded)
    assert {"pkg.sub", "pkg.sub.qux"}.issubset(attrs)

    assert helpers._refs_match_binding(loaded, attrs, [("pkg", "sub")]) is True
    assert helpers._refs_match_binding(loaded, attrs, [("missing", None)]) is False
    assert helpers._refs_match_binding(set(), set(), [("*", None)]) is True
    assert helpers._node_references_binding(node, "bar", None) is True
    assert helpers._node_references_binding(node, "pkg", "sub.qux") is True
    assert helpers._node_references_binding(node, "pkg", "nope") is False

    module = ast.parse(
        "__all__ = ['x']\n"
        "a = 1\n"
        "b = a + c\n"
        "if TYPE_CHECKING:\n"
        "    d = hidden\n"
    )
    assert helpers._is_all_assignment(module.body[0]) is True
    assert helpers._is_all_assignment(module.body[1]) is False
    assert helpers._collect_loaded_names_single(module.body[2]) == {"a", "c"}
    assert helpers._collect_loaded_names(module.body, skip_node=module.body[2]) == set()


def test_reexport_parity_with_script() -> None:
    script_mod = _load_script_module()
    assert len(EXTRACTED_SYMBOLS) == 24
    for name in EXTRACTED_SYMBOLS:
        assert hasattr(helpers, name), f"Missing {name} on check_organ_wiring_helpers"
        assert hasattr(script_mod, name), f"Missing {name} on scripts/check_organ_wiring.py"
        assert getattr(script_mod, name) is getattr(helpers, name), (
            f"Symbol {name} is not re-exported by identity"
        )


def test_structural_loc_invariants() -> None:
    helper_loc = len(HELPERS_PATH.read_text(encoding="utf-8").splitlines())
    script_loc = len(SCRIPT_PATH.read_text(encoding="utf-8").splitlines())
    assert helper_loc < 800, f"Expected helpers < 800 LOC, got {helper_loc}"
    assert script_loc < 4000, f"Expected script < 4000 LOC, got {script_loc}"


def test_cli_help_smoke() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "usage:" in (proc.stdout + proc.stderr).lower()
