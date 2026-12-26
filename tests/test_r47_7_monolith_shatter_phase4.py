"""Real behavioral tests for the phase4_semantic_gate modular cell architecture."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path
import types

import pytest

from fractalpus.architect import scan_contention
from fractalpus.autopilot import phase4_cells, phase4_semantic_gate
from fractalpus.autopilot.phase4_semantic_gate import (
    run_phase4_semantic_gate,
    run_semistructured_ast_merge,
    verify_ast_merge,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FACADE_PATH = REPO_ROOT / "fractalpus" / "autopilot" / "phase4_semantic_gate.py"
CELLS_DIR = REPO_ROOT / "fractalpus" / "autopilot" / "phase4_cells"


def _top_level_defined_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


# ---------------------------------------------------------------------------
# 1. Dynamic cell discovery & PEP 562 resolution
# ---------------------------------------------------------------------------


def test_dynamic_cell_discovery_matches_filesystem() -> None:
    expected_public = sorted(
        p.stem
        for p in CELLS_DIR.glob("*.py")
        if p.is_file() and p.name != "__init__.py" and not p.name.startswith("_")
    )
    expected_all = sorted(
        p.stem
        for p in CELLS_DIR.glob("*.py")
        if p.is_file() and p.name != "__init__.py"
    )

    assert expected_public, "Expected at least one public cell module"
    assert phase4_cells.discover_cell_names() == expected_public
    assert phase4_cells.discover_cell_names(include_private=True) == expected_all

    for stem in expected_all:
        loaded = phase4_cells.load_cell(stem)
        assert isinstance(loaded, types.ModuleType)
        assert loaded.__name__ == f"fractalpus.autopilot.phase4_cells.{stem}"


def test_pep562_resolution_and_dir_cover_all_cell_definitions() -> None:
    discovered_symbols: set[str] = set()
    for stem in phase4_cells.discover_cell_names(include_private=True):
        discovered_symbols.update(_top_level_defined_names(CELLS_DIR / f"{stem}.py"))

    exported = set(phase4_cells.list_exported_symbols())
    assert discovered_symbols
    assert discovered_symbols <= exported

    cells_dir_names = set(dir(phase4_cells))
    facade_dir_names = set(dir(phase4_semantic_gate))
    assert exported <= cells_dir_names
    assert exported <= facade_dir_names

    public_symbols = sorted(s for s in discovered_symbols if not s.startswith("_"))
    assert public_symbols
    for sym in public_symbols:
        resolved = phase4_cells.resolve_symbol(sym)
        assert getattr(phase4_cells, sym) is resolved
        assert getattr(phase4_semantic_gate, sym) is resolved

    with pytest.raises(AttributeError):
        phase4_cells.resolve_symbol("__definitely_missing_phase4_symbol__")
    with pytest.raises(AttributeError):
        getattr(phase4_semantic_gate, "__definitely_missing_phase4_symbol__")


# ---------------------------------------------------------------------------
# 2. Structural cellular bounds
# ---------------------------------------------------------------------------


def test_structural_cellular_loc_bounds() -> None:
    facade_lines = FACADE_PATH.read_text(encoding="utf-8").splitlines()
    assert len(facade_lines) < 250, (
        f"Facade phase4_semantic_gate.py is {len(facade_lines)} LOC (expected < 250)"
    )

    cell_files = sorted(
        p for p in CELLS_DIR.glob("*.py") if p.is_file() and p.name != "__init__.py"
    )
    assert cell_files, "Expected cell modules under phase4_cells/"

    for cell_path in cell_files:
        line_count = len(cell_path.read_text(encoding="utf-8").splitlines())
        assert line_count < 550, (
            f"Cell {cell_path.name} is {line_count} LOC (hard gate < 550)"
        )
        assert line_count < 500, (
            f"Cell {cell_path.name} is {line_count} LOC (target < 500)"
        )


# ---------------------------------------------------------------------------
# 3. Monkeypatch propagation through facade into cells
# ---------------------------------------------------------------------------


def test_monkeypatch_facade_propagates_to_gate_runner_cells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "app.py").write_text(
        "def greet(name: str) -> str:\n    return f'hi {name}'\n",
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_app.py").write_text(
        "from app import greet\n\ndef test_greet():\n    assert greet('world') == 'hi world'\n",
        encoding="utf-8",
    )

    observed: list[tuple[str, object]] = []
    real_discover = phase4_cells.load_cell("cone_discovery").discover_cone_1

    def spy_discover(repo_root: Path, changed_files: tuple[str, ...]):
        observed.append(("discover_cone_1", list(changed_files)))
        return real_discover(repo_root, changed_files)

    monkeypatch.setattr(phase4_semantic_gate, "discover_cone_1", spy_discover)

    result = run_phase4_semantic_gate(
        tmp_path,
        ["app.py"],
        run_lint_type=False,
        run_cone_tests=True,
        include_always_on_invariants=False,
    )
    assert result.passed is True
    assert result.verdict == "PASS"

    stages_seen = [name for name, _ in observed]
    assert "discover_cone_1" in stages_seen
    assert any(c == ["app.py"] for name, c in observed if name == "discover_cone_1")
    assert "tests/test_app.py" in result.selected_tests


def test_verify_ast_merge_dispatches_through_patched_facade_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_gate = phase4_cells.load_cell("gate_runner").run_phase4_semantic_gate
    observed_calls: list[tuple[Path, list[str], dict[str, object]]] = []

    def spy_gate(repo_root: str | Path, changed_files: list[str], **kwargs: object):
        observed_calls.append((Path(repo_root), list(changed_files), dict(kwargs)))
        return real_gate(repo_root, changed_files, **kwargs)

    (tmp_path / "util.py").write_text("def inc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    monkeypatch.setattr(phase4_semantic_gate, "run_phase4_semantic_gate", spy_gate)

    res = verify_ast_merge(
        tmp_path,
        ["util.py"],
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert res.passed is True
    assert len(observed_calls) == 1
    assert observed_calls[0][0] == tmp_path
    assert observed_calls[0][1] == ["util.py"]


# ---------------------------------------------------------------------------
# 4. Real end-to-end polyglot merge & fail-closed gate execution
# ---------------------------------------------------------------------------


def test_end_to_end_clean_polyglot_merge_passes_gate(tmp_path: Path) -> None:
    base_py = "def existing(x: int) -> int:\n    return x\n"
    ours_py = base_py + "\ndef left_fn(a: int) -> int:\n    return a + 1\n"
    theirs_py = base_py + "\ndef right_fn(b: int) -> int:\n    return b * 2\n"
    (tmp_path / "math_mod.py").write_text(ours_py, encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_math_mod.py").write_text(
        "from math_mod import existing, left_fn, right_fn\n\n"
        "def test_merged_ops():\n"
        "    assert existing(5) == 5\n"
        "    assert left_fn(3) == 4\n"
        "    assert right_fn(3) == 6\n",
        encoding="utf-8",
    )

    py_res = run_semistructured_ast_merge(
        tmp_path,
        {"math_mod.py": (base_py, ours_py, theirs_py)},
        driver="auto",
        run_lint_type=False,
        run_cone_tests=True,
        include_always_on_invariants=False,
    )
    assert py_res.ok is True
    assert py_res.verdict == "MERGED_VERIFIED"
    assert py_res.phase4_result is not None
    assert py_res.phase4_result.passed is True
    merged_py = (tmp_path / "math_mod.py").read_text(encoding="utf-8")
    assert "def left_fn(" in merged_py
    assert "def right_fn(" in merged_py

    base_ts = "export function baseFn(x: number): number {\n  return x;\n}\n"
    ours_ts = base_ts + "\nexport function tsLeft(a: number): number {\n  return a + 1;\n}\n"
    theirs_ts = base_ts + "\nexport function tsRight(b: number): number {\n  return b * 2;\n}\n"
    (tmp_path / "lib.ts").write_text(ours_ts, encoding="utf-8")

    ts_res = run_semistructured_ast_merge(
        tmp_path,
        {"lib.ts": (base_ts, ours_ts, theirs_ts)},
        driver="auto",
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert ts_res.ok is True
    assert ts_res.verdict == "MERGED_VERIFIED"
    merged_ts = (tmp_path / "lib.ts").read_text(encoding="utf-8")
    assert "export function tsLeft(" in merged_ts
    assert "export function tsRight(" in merged_ts


def test_end_to_end_fail_closed_conflict_markers_signature_and_clobber(
    tmp_path: Path,
) -> None:
    # 1. Conflict markers rejected fail-closed
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    (marker_dir / "bad.py").write_text(
        "<<<<<<< HEAD\nx = 1\n=======\nx = 2\n>>>>>>> theirs\n",
        encoding="utf-8",
    )
    marker_res = run_phase4_semantic_gate(
        marker_dir,
        ["bad.py"],
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert marker_res.passed is False
    assert marker_res.verdict == "REJECT_ROUTE_TO_REPAIR"
    assert any(v.stage == "ast_parse" for v in marker_res.violations)
    assert marker_res.repair_packet is not None

    # 2. Broken cross-file signature contract rejected fail-closed
    sig_dir = tmp_path / "sig"
    sig_dir.mkdir()
    (sig_dir / "api.py").write_text(
        "def fetch(url: str, timeout_seconds: int = 10) -> str:\n"
        "    return f'{url}:{timeout_seconds}'\n",
        encoding="utf-8",
    )
    (sig_dir / "caller.py").write_text(
        "from api import fetch\n\n"
        "def run() -> str:\n"
        "    return fetch('https://example.invalid', timeout=5)\n",
        encoding="utf-8",
    )
    sig_res = verify_ast_merge(
        sig_dir,
        ["api.py"],
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert sig_res.passed is False
    assert sig_res.verdict == "REJECT_ROUTE_TO_REPAIR"
    assert any(
        v.stage == "signature_contract" and v.file_path == "caller.py"
        for v in sig_res.violations
    )

    # 3. Silent semantic clobber rejected fail-closed
    clobber_dir = tmp_path / "clobber"
    clobber_dir.mkdir()
    base = "def shared() -> int:\n    return 0\n"
    ours = base + "\ndef ours_only() -> int:\n    return 1\n"
    theirs = base + "\ndef theirs_only() -> int:\n    return 2\n"
    (clobber_dir / "mod.py").write_text(theirs, encoding="utf-8")

    clobber_res = run_phase4_semantic_gate(
        clobber_dir,
        ["mod.py"],
        base_snapshots={"mod.py": base},
        ours_snapshots={"mod.py": ours},
        theirs_snapshots={"mod.py": theirs},
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert clobber_res.passed is False
    assert clobber_res.verdict == "REJECT_ROUTE_TO_REPAIR"
    assert any(
        v.stage == "semantic_clobber" and v.symbol == "fn:ours_only"
        for v in clobber_res.violations
    )


# ---------------------------------------------------------------------------
# 5. Architect contention scanner confirms monolith shattered
# ---------------------------------------------------------------------------


def test_architect_scan_shows_facade_is_no_longer_monolith_lock() -> None:
    report = scan_contention(
        REPO_ROOT,
        top_n=25,
        max_commits=20,
        git_timeout_s=2.0,
        exclude_tests=True,
    )
    target_rel = "fractalpus/autopilot/phase4_semantic_gate.py"
    facade_lines = len(FACADE_PATH.read_text(encoding="utf-8").splitlines())
    assert facade_lines < 300

    matching = [
        entry for entry in report.get("top_locks", []) if entry.get("path") == target_rel
    ]
    for entry in matching:
        assert entry["lines"] < 300, (
            f"Architect still reports {target_rel} at {entry['lines']} LOC"
        )
        assert entry["lines"] < 3000

    # Ensure the architect module itself imports cleanly alongside the facade.
    architect_mod = importlib.import_module("fractalpus.architect")
    assert callable(architect_mod.scan_contention)
