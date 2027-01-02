"""Real behavioral tests for SING-44B Strangler-Fig decomposition of scripts/repo_graph.py."""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from scripts import repo_graph


def _write_pkg_fixture(root: Path) -> None:
    """Create a realistic multi-file Python package with transitive imports and calls."""
    pkg = root / "pkg"
    tests = root / "tests"
    pkg.mkdir(parents=True, exist_ok=True)
    tests.mkdir(parents=True, exist_ok=True)

    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "core.py").write_text(
        "TAX_RATE = 0.08\n"
        "\n"
        "def compute_invoice(amount: float) -> float:\n"
        "    return amount * (1.0 + TAX_RATE)\n",
        encoding="utf-8",
    )
    (pkg / "service.py").write_text(
        "from pkg.core import compute_invoice\n"
        "\n"
        "def run_service(amount: float) -> float:\n"
        "    return compute_invoice(amount)\n",
        encoding="utf-8",
    )
    (pkg / "api.py").write_text(
        "from pkg.service import run_service\n"
        "\n"
        "def handle_request(amount: float) -> dict[str, float]:\n"
        "    return {'total': run_service(amount)}\n",
        encoding="utf-8",
    )
    (pkg / "util.py").write_text(
        "def unrelated_helper(x: int) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    (tests / "test_core.py").write_text(
        "from pkg.core import compute_invoice\n"
        "\n"
        "def test_invoice():\n"
        "    assert compute_invoice(100.0) > 100.0\n",
        encoding="utf-8",
    )
    (tests / "test_api.py").write_text(
        "from pkg.api import handle_request\n"
        "\n"
        "def test_request():\n"
        "    assert handle_request(100.0)['total'] > 100.0\n",
        encoding="utf-8",
    )


def test_build_search_callers_callees_and_impact(tmp_path: Path) -> None:
    _write_pkg_fixture(tmp_path)

    with repo_graph.RepoGraph(":memory:", repo_root=tmp_path) as graph:
        built = graph.build(tmp_path)
        assert built == 7
        assert graph.is_build_complete() is True

        hits = graph.search_bm25f("compute_invoice", limit=5)
        assert hits
        assert hits[0].qual_id == "pkg/core.py::compute_invoice"
        assert hits[0].confidence > 0.0

        callers = graph.callers("pkg/core.py::compute_invoice")
        assert "pkg/service.py::run_service" in callers
        assert "tests/test_core.py::test_invoice" in callers

        callees = graph.callees("pkg/service.py::run_service")
        assert "pkg/core.py::compute_invoice" in callees

        hop1 = graph.impact(["pkg/core.py"], max_depth=1)
        assert {"pkg/core.py", "pkg/service.py", "tests/test_core.py"}.issubset(hop1)
        assert "pkg/api.py" not in hop1
        assert "pkg/util.py" not in hop1

        hop3 = graph.impact(["pkg/core.py"], max_depth=3)
        assert {
            "pkg/core.py",
            "pkg/service.py",
            "pkg/api.py",
            "tests/test_core.py",
            "tests/test_api.py",
        }.issubset(hop3)
        assert "pkg/util.py" not in hop3

        impacted = graph.impact_tests(["pkg/core.py"], max_depth=3)
        assert impacted["impacted_tests"] == ["tests/test_api.py", "tests/test_core.py"]
        assert impacted["parse_errors"] == {}


def test_incremental_update_backdating_and_deletion(tmp_path: Path) -> None:
    _write_pkg_fixture(tmp_path)

    with repo_graph.RepoGraph(":memory:", repo_root=tmp_path) as graph:
        graph.build(tmp_path)
        meta_before = graph.get_file_meta("pkg/core.py")
        assert meta_before is not None

        core_path = tmp_path / "pkg" / "core.py"
        core_path.write_text(
            "# comment-only edit\n" + core_path.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        parsed_count = graph.update_incremental(["pkg/core.py"], repo_root=tmp_path)
        assert parsed_count == 0
        assert graph.last_stats["backdated_count"] == 1
        meta_comment = graph.get_file_meta("pkg/core.py")
        assert meta_comment is not None
        assert meta_comment["changed_at"] == meta_before["changed_at"]

        core_path.write_text(
            core_path.read_text(encoding="utf-8")
            + "\ndef apply_discount(amount: float) -> float:\n    return amount * 0.9\n",
            encoding="utf-8",
        )
        parsed_count = graph.update_incremental(["pkg/core.py"], repo_root=tmp_path)
        assert parsed_count == 1
        meta_semantic = graph.get_file_meta("pkg/core.py")
        assert meta_semantic is not None
        assert meta_semantic["changed_at"] != meta_before["changed_at"]
        assert any(h.name == "apply_discount" for h in graph.search_bm25f("apply_discount"))

        (tmp_path / "pkg" / "util.py").unlink()
        graph.update_incremental(["pkg/util.py"], repo_root=tmp_path)
        assert graph.get_file_meta("pkg/util.py") is None


def test_fast_impact_tests_cold_and_parse_error(tmp_path: Path) -> None:
    _write_pkg_fixture(tmp_path)

    res = repo_graph.RepoGraph.fast_impact_tests(tmp_path, ["pkg/core.py"], max_depth=1)
    assert res["impacted_tests"] == ["tests/test_core.py"]
    assert res["parse_errors"] == {}

    (tmp_path / "pkg" / "broken.py").write_text("def oops(:\n", encoding="utf-8")
    err_res = repo_graph.RepoGraph.fast_impact_tests(tmp_path, ["pkg/broken.py"], max_depth=1)
    assert "pkg/broken.py" in err_res["parse_errors"]


def test_cli_build_and_impact_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_pkg_fixture(tmp_path)
    db_path = tmp_path / "graph.db"

    rc = repo_graph.main(
        [
            "--repo",
            str(tmp_path),
            "--db",
            str(db_path),
            "--build",
            "--impact",
            "pkg/core.py",
            "--max-depth",
            "2",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["built_files"] == 7
    assert "pkg/service.py" in payload["impact"]
    assert "tests/test_core.py" in payload["impact"]


def test_direct_file_load_facade_compatibility(tmp_path: Path) -> None:
    facade_path = Path(repo_graph.__file__).resolve()
    spec = importlib.util.spec_from_file_location("_test_direct_repo_graph", facade_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_test_direct_repo_graph"] = mod
    try:
        spec.loader.exec_module(mod)
        _write_pkg_fixture(tmp_path)
        with mod.RepoGraph(":memory:", repo_root=tmp_path) as graph:
            assert graph.build(tmp_path) == 7
            hits = graph.search_bm25f("run_service")
            assert hits and hits[0].name == "run_service"
        assert mod.classify_durability("hooks/foo.py") == mod.DURABILITY_HIGH
        assert mod.classify_semantic_role("max_retries") == "limit"
    finally:
        sys.modules.pop("_test_direct_repo_graph", None)


def test_cells_have_zero_circular_imports() -> None:
    cells_dir = Path(repo_graph.__file__).resolve().parent / "repo_graph_cells"
    deps: dict[str, set[str]] = {}
    for py_file in sorted(cells_dir.glob("*.py")):
        if py_file.name == "__init__.py":
            continue
        mod_name = py_file.stem
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        edges: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
                edges.add(node.module)
        deps[mod_name] = edges

    assert deps, "expected cell modules under scripts/repo_graph_cells/"
    visiting: set[str] = set()
    visited: set[str] = set()

    def _visit(node: str) -> None:
        assert node not in visiting, f"circular import detected involving {node}"
        if node in visited:
            return
        visiting.add(node)
        for dep in deps.get(node, ()):
            _visit(dep)
        visiting.remove(node)
        visited.add(node)

    for module in deps:
        _visit(module)
