"""Tests for SING-12B (#9781): PEP 562 lazy facades breaking __init__.py 2-cycles."""

from __future__ import annotations

import ast
import importlib
import pathlib
import re
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

PAIRS: tuple[tuple[str, str, str], ...] = (
    (
        "fractalpus.ghost_hands",
        "fractalpus/ghost_hands/__init__.py",
        "fractalpus/ghost_hands/orchestrator.py",
    ),
    (
        "fractalpus.bus_cells",
        "fractalpus/bus_cells/__init__.py",
        "fractalpus/bus_cells/_shared.py",
    ),
    (
        "fractalpus.upgrade_cells",
        "fractalpus/upgrade_cells/__init__.py",
        "fractalpus/upgrade_cells/shadow_eviction.py",
    ),
)

ALL_SIX_MODULES: tuple[str, ...] = (
    "fractalpus.ghost_hands",
    "fractalpus.ghost_hands.orchestrator",
    "fractalpus.bus_cells",
    "fractalpus.bus_cells._shared",
    "fractalpus.upgrade_cells",
    "fractalpus.upgrade_cells.shadow_eviction",
)


def _is_type_checking_if(node: ast.stmt) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return bool(isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _top_level_import_targets(path: pathlib.Path, package: str) -> set[str]:
    """Return resolved module targets from top-level runtime imports (excluding TYPE_CHECKING)."""
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    targets: set[str] = set()
    for node in tree.body:
        if _is_type_checking_if(node):
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                if node.module:
                    targets.add(f"{package}.{node.module}")
                else:
                    targets.add(package)
                for alias in node.names:
                    if alias.name != "*":
                        base = f"{package}.{node.module}" if node.module else package
                        targets.add(f"{base}.{alias.name}")
            elif node.module:
                targets.add(node.module)
                for alias in node.names:
                    if alias.name != "*":
                        targets.add(f"{node.module}.{alias.name}")
    return targets


@pytest.mark.parametrize(("pkg", "init_rel", "child_rel"), PAIRS)
def test_zero_top_level_mutual_import_edges(pkg: str, init_rel: str, child_rel: str) -> None:
    init_path = REPO_ROOT / init_rel
    child_path = REPO_ROOT / child_rel
    child_mod = f"{pkg}.{child_path.stem}"

    init_targets = _top_level_import_targets(init_path, pkg)
    child_targets = _top_level_import_targets(child_path, pkg)

    assert child_mod not in init_targets, (
        f"{init_rel} eagerly imports {child_mod} at top level"
    )
    assert pkg not in child_targets, (
        f"{child_rel} eagerly imports parent package {pkg} at top level"
    )


def test_eight_thread_concurrent_cold_import_stress() -> None:
    """Import all 6 modules concurrently across 8 barrier-synchronized threads in a fresh process."""
    script = r"""
import importlib
import json
import threading
import time

modules = [
    "fractalpus.ghost_hands",
    "fractalpus.ghost_hands.orchestrator",
    "fractalpus.bus_cells",
    "fractalpus.bus_cells._shared",
    "fractalpus.upgrade_cells",
    "fractalpus.upgrade_cells.shadow_eviction",
]

thread_count = 8
start_box: list[float] = []
barrier = threading.Barrier(thread_count, action=lambda: start_box.append(time.perf_counter()))
errors: list[str] = []
err_lock = threading.Lock()

def worker(tid: int) -> None:
    ordered = modules[tid % len(modules):] + modules[:tid % len(modules)]
    try:
        barrier.wait(timeout=5.0)
        for mod_name in ordered:
            importlib.import_module(mod_name)
    except BaseException as exc:  # noqa: BLE001
        with err_lock:
            errors.append(f"t{tid}: {type(exc).__name__}: {exc}")

threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(thread_count)]
for th in threads:
    th.start()
for th in threads:
    th.join(timeout=10.0)
elapsed_s = time.perf_counter() - (start_box[0] if start_box else time.perf_counter())
alive = [th.name for th in threads if th.is_alive()]

print(json.dumps({"elapsed_s": round(elapsed_s, 4), "errors": errors, "alive": alive}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    assert proc.returncode == 0, f"subprocess failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    import json

    payload = json.loads(proc.stdout.strip())
    assert payload["alive"] == [], f"Deadlocked threads: {payload['alive']}"
    assert payload["errors"] == [], f"Concurrent import errors: {payload['errors']}"
    assert payload["elapsed_s"] < 2.0, (
        f"Concurrent cold import took {payload['elapsed_s']}s (expected < 2.0s)"
    )


@pytest.mark.parametrize("pkg_name", [p[0] for p in PAIRS])
def test_public_all_symbol_parity_and_attribute_error(pkg_name: str) -> None:
    mod = importlib.import_module(pkg_name)
    all_names = list(getattr(mod, "__all__", ()))
    assert all_names, f"{pkg_name} must define non-empty __all__"

    exported_dir = set(dir(mod))
    missing: list[str] = []
    for name in all_names:
        assert name in exported_dir, f"{pkg_name}.{name} missing from dir()"
        try:
            getattr(mod, name)
        except Exception as exc:  # noqa: BLE001
            missing.append(f"{name}: {type(exc).__name__}: {exc}")
    assert missing == [], f"Unresolvable __all__ exports on {pkg_name}: {missing}"

    bogus = "__sing12b_nonexistent_attr_sentinel__"
    with pytest.raises(AttributeError):
        getattr(mod, bogus)


def test_lazy_facade_internals_preserve_compat() -> None:
    orch = importlib.import_module("fractalpus.ghost_hands.orchestrator")
    assert orch._FORBIDDEN_HOLLOWING_ACTIONS
    assert orch._FORBIDDEN_HOLLOWING_FLAGS
    assert orch._HOLLOWING_MODE_KEYS
    assert hasattr(orch, "seat_runtime")
    assert hasattr(orch, "browser_farm")
    with pytest.raises(AttributeError):
        _ = orch.__sing12b_nonexistent_orch_attr__

    shared = importlib.import_module("fractalpus.bus_cells._shared")
    assert callable(shared.get_org_bus)
    assert callable(shared.set_org_bus_module)
    assert "config_loader" in dir(shared)


def test_modified_files_hygiene_and_no_invented_caps() -> None:
    cap_re = re.compile(r"\b(?:HARD_CAP_\w+|MAX_WORKERS|MAX_TABS|clamp_\w+_concurrency)\b")
    win_drive_re = re.compile(r"\b[A-Za-z]:\\(?:Users|Windows)\\")
    mac_home_re = re.compile(r"/Users/[A-Za-z0-9._-]+/")

    for _, init_rel, child_rel in PAIRS:
        for rel in (init_rel, child_rel):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8-sig")
            assert not cap_re.search(text), f"Invented cap found in {rel}"
            assert not win_drive_re.search(text), f"Machine-local Windows path found in {rel}"
            assert not mac_home_re.search(text), f"Machine-local macOS path found in {rel}"
