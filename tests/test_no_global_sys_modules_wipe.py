"""Regression and static AST gates preventing global ``sys.modules["fractalpus.*"]`` wipes.

Guards against the v3.9.6 / v3.9.7 release Step 13 race condition where
``checks_hygiene.py`` (or sibling script loaders) evicted all ``fractalpus.*``
entries from global ``sys.modules`` while another thread in ``doctor`` was
mid-import of ``fractalpus.organ_probes.subpackage_wiring_coverage``.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType

import pytest

from fractalpus import organ_activation_audit, organ_probes
from fractalpus.arena import eval_core
from fractalpus.vitals import checks_hygiene

REPO_ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = ("fractalpus", "scripts", "hooks")


def _is_sys_modules_expr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _loop_target_names(target: ast.AST) -> set[str]:
    return {node.id for node in ast.walk(target) if isinstance(node, ast.Name)}


def _loop_bulk_evicts_sys_modules(loop_node: ast.For | ast.AsyncFor) -> bool:
    """Return True if *loop_node* pops or deletes loop-iterated keys from ``sys.modules``."""
    target_names = _loop_target_names(loop_node.target)
    if not target_names:
        return False
    for child in ast.walk(loop_node):
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute):
            if (
                child.func.attr == "pop"
                and _is_sys_modules_expr(child.func.value)
                and child.args
                and isinstance(child.args[0], ast.Name)
                and child.args[0].id in target_names
            ):
                return True
        if isinstance(child, ast.Delete):
            for target in child.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and _is_sys_modules_expr(target.value)
                    and isinstance(target.slice, ast.Name)
                    and target.slice.id in target_names
                ):
                    return True
    return False


def _find_sys_modules_wipe_loops(source: str, rel_path: str) -> list[str]:
    """Return ``path:line`` violations for loops that bulk-evict ``sys.modules`` keys."""
    tree = ast.parse(source, filename=rel_path)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.For, ast.AsyncFor)):
            if _loop_bulk_evicts_sys_modules(node):
                violations.append(f"{rel_path}:{node.lineno}")
    return violations


def test_ast_gate_catches_synthetic_wipe_loop() -> None:
    """Self-verify that the AST gate flags bulk ``sys.modules['fractalpus.*']`` wipes."""
    bad_pop = (
        "import sys\n"
        "def wipe():\n"
        "    for k in list(sys.modules.keys()):\n"
        "        if k == 'fractalpus' or k.startswith('fractalpus.'):\n"
        "            sys.modules.pop(k, None)\n"
    )
    bad_del = (
        "import sys\n"
        "def wipe_del():\n"
        "    for k in list(sys.modules):\n"
        "        if k.startswith('fractalpus.'):\n"
        "            del sys.modules[k]\n"
    )
    assert _find_sys_modules_wipe_loops(bad_pop, "synthetic_pop.py") == ["synthetic_pop.py:3"]
    assert _find_sys_modules_wipe_loops(bad_del, "synthetic_del.py") == ["synthetic_del.py:3"]


def test_no_bulk_fractalpus_sys_modules_wipe_loops_repo_wide() -> None:
    """Zero files under fractalpus/, scripts/, hooks/ may bulk-wipe sys.modules."""
    violations: list[str] = []
    for sub in SCAN_DIRS:
        base = REPO_ROOT / sub
        if not base.is_dir():
            continue
        for py_file in sorted(base.rglob("*.py")):
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            source = py_file.read_text(encoding="utf-8")
            violations.extend(_find_sys_modules_wipe_loops(source, rel))
    assert violations == [], (
        "Global sys.modules bulk-wipe loops cause concurrent KeyError races in "
        f"isolated wheel installs; found: {violations}"
    )


def test_concurrent_checks_hygiene_and_organ_probes_never_wipes_sys_modules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simulate wheel-vs-checkout mismatch under 12-thread barrier contention."""
    fake_pkg_dir = tmp_path / "alt_checkout" / "fractalpus"
    fake_pkg_dir.mkdir(parents=True)
    (fake_pkg_dir / "__init__.py").write_text("# foreign checkout marker\n", encoding="utf-8")
    (fake_pkg_dir / "organ_activation_audit.py").write_text(
        "def run_organ_activation_audit(**kwargs):\n"
        "    return {'summary': {'live_verified': 1}, 'organs': []}\n",
        encoding="utf-8",
    )

    target_repo = tmp_path / "target_repo"
    (target_repo / ".ops").mkdir(parents=True)
    (target_repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"models": {"l0": "test"}, "shift_budgets": {}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(checks_hygiene, "FRACTALPUS_PKG_DIR", fake_pkg_dir)

    def _deterministic_audit(
        *, repo_root: Path, include_downstream_init: bool = False
    ) -> dict[str, object]:
        return {
            "ok": True,
            "summary": {
                "live_verified": 1,
                "repo_name": Path(repo_root).name,
                "include_downstream_init": include_downstream_init,
            },
            "organs": [{"id": "sentinel_organ", "verdict": "LIVE_VERIFIED"}],
        }

    monkeypatch.setattr(
        organ_activation_audit,
        "run_organ_activation_audit",
        _deterministic_audit,
    )

    original_pkg = sys.modules["fractalpus"]
    num_threads = 12
    barrier = threading.Barrier(num_threads)

    def _worker(idx: int) -> str:
        barrier.wait(timeout=15)
        if idx % 2 == 0:
            section, _alarms = checks_hygiene._check_organ_activation(target_repo)
            assert isinstance(section, dict)
            assert section["status"] == "ok"
            assert section["ok"] is True
            assert section["summary"]["repo_name"] == target_repo.name
            return "hygiene_ok"
        probes = organ_probes.discover_organ_probes()
        probe_ids = {rec["id"] for rec in probes}
        assert "subpackage_wiring_coverage" in probe_ids
        return "probes_ok"

    with ThreadPoolExecutor(max_workers=num_threads) as pool:
        futures = [pool.submit(_worker, i) for i in range(num_threads)]
        outcomes = [fut.result(timeout=30) for fut in futures]

    assert outcomes.count("hygiene_ok") == num_threads // 2
    assert outcomes.count("probes_ok") == num_threads // 2
    assert sys.modules.get("fractalpus") is original_pkg


def _load_script_module(script_path: Path, unique_name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(unique_name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_org_vitals_ensure_local_package_preserves_loaded_fractalpus(tmp_path: Path) -> None:
    """scripts/org_vitals._ensure_local_fractalpus_package never evicts loaded fractalpus."""
    foreign_pkg = tmp_path / "fractalpus"
    foreign_pkg.mkdir()
    (foreign_pkg / "__init__.py").write_text("FOREIGN = True\n", encoding="utf-8")

    org_vitals = _load_script_module(
        REPO_ROOT / "scripts" / "org_vitals.py",
        "_test_org_vitals_no_wipe",
    )
    original_pkg = sys.modules["fractalpus"]
    original_common = sys.modules.get("fractalpus.vitals.common")

    org_vitals._ensure_local_fractalpus_package(tmp_path)

    assert sys.modules.get("fractalpus") is original_pkg
    if original_common is not None:
        assert sys.modules.get("fractalpus.vitals.common") is original_common


def test_eval_core_load_local_arena_module_foreign_root_isolated(tmp_path: Path) -> None:
    """Foreign repo_root loads into an isolated synthetic namespace without touching fractalpus.*."""
    arena_dir = tmp_path / "fractalpus" / "arena"
    arena_dir.mkdir(parents=True)
    (tmp_path / "fractalpus" / "__init__.py").write_text("", encoding="utf-8")
    (arena_dir / "__init__.py").write_text("", encoding="utf-8")
    (arena_dir / "sample_isolated_cell.py").write_text(
        'MARKER = "foreign_isolated_v398"\n',
        encoding="utf-8",
    )

    original_pkg = sys.modules["fractalpus"]
    loaded: ModuleType | None = None
    try:
        loaded = eval_core.load_local_arena_module("sample_isolated_cell", repo_root=tmp_path)
        assert getattr(loaded, "MARKER", None) == "foreign_isolated_v398"
        assert not loaded.__name__.startswith("fractalpus.")
        assert sys.modules.get("fractalpus") is original_pkg
    finally:
        if loaded is not None:
            arena_pkg_name = loaded.__name__.rpartition(".")[0]
            root_pkg_name = arena_pkg_name.rpartition(".")[0]
            sys.modules.pop(loaded.__name__, None)
            if arena_pkg_name:
                sys.modules.pop(arena_pkg_name, None)
            if root_pkg_name:
                sys.modules.pop(root_pkg_name, None)


def test_friction_to_pr_load_arena_module_preserves_loaded_fractalpus(tmp_path: Path) -> None:
    """scripts/friction_to_pr._load_arena_module isolates foreign repo_root without wiping fractalpus.*."""
    arena_dir = tmp_path / "fractalpus" / "arena"
    arena_dir.mkdir(parents=True)
    (tmp_path / "fractalpus" / "__init__.py").write_text("", encoding="utf-8")
    (arena_dir / "__init__.py").write_text("", encoding="utf-8")
    (arena_dir / "sample_friction_cell.py").write_text(
        'MARKER = "friction_isolated_v398"\n',
        encoding="utf-8",
    )

    friction_script = _load_script_module(
        REPO_ROOT / "scripts" / "friction_to_pr.py",
        "_test_friction_to_pr_no_wipe",
    )
    original_pkg = sys.modules["fractalpus"]
    loaded: ModuleType | None = None
    try:
        loaded = friction_script._load_arena_module("sample_friction_cell", repo_root=tmp_path)
        assert getattr(loaded, "MARKER", None) == "friction_isolated_v398"
        assert not loaded.__name__.startswith("fractalpus.")
        assert sys.modules.get("fractalpus") is original_pkg
    finally:
        if loaded is not None:
            arena_pkg_name = loaded.__name__.rpartition(".")[0]
            root_pkg_name = arena_pkg_name.rpartition(".")[0]
            sys.modules.pop(loaded.__name__, None)
            if arena_pkg_name:
                sys.modules.pop(arena_pkg_name, None)
            if root_pkg_name:
                sys.modules.pop(root_pkg_name, None)


def test_sleep_consolidation_load_checkout_modules_preserves_loaded_fractalpus() -> None:
    """scripts/sleep_consolidation._load_checkout_modules never evicts loaded fractalpus."""
    original_pkg = sys.modules["fractalpus"]
    sleep_script = _load_script_module(
        REPO_ROOT / "scripts" / "sleep_consolidation.py",
        "_test_sleep_consolidation_no_wipe",
    )
    engine_mod, main_fn, _sweep_fn = sleep_script._load_checkout_modules()
    assert engine_mod is not None
    assert callable(main_fn)
    assert sys.modules.get("fractalpus") is original_pkg
