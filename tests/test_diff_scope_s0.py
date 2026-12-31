"""Behavioral and parity tests for Pure-Blood S0 diff_scope_s0 bridge & cell wiring."""

from __future__ import annotations

from pathlib import Path

from fractalpus.bus_cells.glob_reservation_cell import check_diff_scope
from fractalpus.bus_cells.native_diff_scope_bridge import (
    _ENV_DISABLE_VAR,
    check_scope,
    self_test,
)


def test_self_test_fallback_contract() -> None:
    res = self_test(prefer_native=False)
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    assert res["engine"] == "diff_scope_s0"
    assert res["version"] == "0.1.0"


def test_check_scope_all_in_scope() -> None:
    res = check_scope(
        changed_paths=[
            "src/core/app.py",
            "./src/utils/helper.py",
            "tests/unit/test_a.py",
            r"src\nested\deep\mod.py",
        ],
        owned_globs=["src/**/*.py", "tests/unit/test_?.py"],
        prefer_native=False,
    )
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    assert res["in_scope"] == [
        "src/core/app.py",
        "src/utils/helper.py",
        "tests/unit/test_a.py",
        "src/nested/deep/mod.py",
    ]
    assert res["out_of_scope"] == []
    assert res["conflicts"] == []


def test_check_scope_out_of_scope_and_forbidden_conflicts() -> None:
    res = check_scope(
        changed_paths=["src/owned/a.py", "docs/readme.md", "src/owned/secret.py"],
        owned_globs=["src/owned/"],
        forbidden_globs=["src/owned/secret.py"],
        prefer_native=False,
    )
    assert res["ok"] is False
    assert res["in_scope"] == ["src/owned/a.py"]
    assert res["out_of_scope"] == ["docs/readme.md"]
    assert res["conflicts"] == ["src/owned/secret.py"]


def test_check_scope_env_disable_forces_python_fallback(monkeypatch) -> None:
    monkeypatch.setenv(_ENV_DISABLE_VAR, "1")
    res = check_scope(
        changed_paths=["a/b.py"],
        owned_globs=["a/**/*.py"],
        prefer_native=True,
    )
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"


def test_glob_reservation_cell_wiring_delegates_to_bridge() -> None:
    res = check_diff_scope(
        changed_paths=["fractalpus/bus_cells/native_diff_scope_bridge.py"],
        owned_globs=["fractalpus/bus_cells/*.py"],
        forbidden_globs=["fractalpus/rsi/**"],
        prefer_native=False,
    )
    assert res["ok"] is True
    assert res["in_scope"] == ["fractalpus/bus_cells/native_diff_scope_bridge.py"]
    assert res["out_of_scope"] == []
    assert res["conflicts"] == []


def test_blood_package_and_source_present() -> None:
    root = Path(__file__).resolve().parents[1] / "fractalpus-native" / "diff_scope_s0"
    assert (root / "package.blood").is_file()
    assert (root / "src" / "main.blood").is_file()
    assert (root / "tests" / "diff_scope_s0_tests.blood").is_file()
