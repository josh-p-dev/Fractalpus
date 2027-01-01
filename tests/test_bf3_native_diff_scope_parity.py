"""Parity and edge-case tests for BF-3 diff-scope fast classifier."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.bus.blood_dispatch_bridge import (
    classify_diff_scope,
    find_diff_scope_native_binary,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_python_single_scope_all_buckets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_DIFF_SCOPE_S0_BIN", str(REPO_ROOT / "nonexistent_diff_scope_s0.exe"))

    res_blood = classify_diff_scope(["pkg/main.blood", "package.blood"])
    assert res_blood["ok"] is True
    assert res_blood["backend"] == "python_fallback"
    assert res_blood["scopes"] == ["blood"]
    assert res_blood["primary_scope"] == "blood"
    assert res_blood["is_multi_scope"] is False
    assert res_blood["blood_paths"] == ["pkg/main.blood", "package.blood"]

    res_rust = classify_diff_scope(["src/lib.rs", "Cargo.toml", "Cargo.lock"])
    assert res_rust["scopes"] == ["rust"]
    assert res_rust["primary_scope"] == "rust"
    assert res_rust["rust_paths"] == ["src/lib.rs", "Cargo.toml", "Cargo.lock"]

    res_python = classify_diff_scope(["src/app.py", "src/stubs.pyi", "pyproject.toml"])
    assert res_python["scopes"] == ["python"]
    assert res_python["primary_scope"] == "python"
    assert res_python["python_paths"] == ["src/app.py", "src/stubs.pyi", "pyproject.toml"]

    res_docs = classify_diff_scope(["docs/guide.html", "sub/docs/index.yaml", "README.md", "notes.rst", "info.txt"])
    assert res_docs["scopes"] == ["docs"]
    assert res_docs["primary_scope"] == "docs"
    assert len(res_docs["docs_paths"]) == 5

    res_tests = classify_diff_scope(
        [
            "tests/a.py",
            "test/b.py",
            "pkg/tests/c.py",
            "pkg/test/d.py",
            "test_helper.py",
            "foo_test.py",
            "bar_tests.blood",
            "baz_test.rs",
        ]
    )
    assert res_tests["scopes"] == ["tests"]
    assert res_tests["primary_scope"] == "tests"
    assert len(res_tests["tests_paths"]) == 8

    res_other = classify_diff_scope(["assets/logo.png", "Makefile"])
    assert res_other["scopes"] == ["other"]
    assert res_other["primary_scope"] == "other"
    assert res_other["other_paths"] == ["assets/logo.png", "Makefile"]


def test_python_normalization_and_empty_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_DIFF_SCOPE_S0_BIN", str(REPO_ROOT / "nonexistent_diff_scope_s0.exe"))

    empty = classify_diff_scope(["", "   ", "./", "//", "\\\\"])
    assert empty["ok"] is True
    assert empty["scopes"] == []
    assert empty["primary_scope"] == "none"
    assert empty["is_multi_scope"] is False

    multi = classify_diff_scope(
        [
            ".\\src\\\\core\\app.py",
            "/docs//arch.md",
            "crates\\engine\\src\\main.rs",
            "fractalpus-native/x/main.blood",
            "tests/unit/test_x.py",
            "data/config.json",
        ]
    )
    assert multi["ok"] is True
    assert multi["is_multi_scope"] is True
    assert multi["primary_scope"] == "multi"
    assert multi["scopes"] == ["blood", "docs", "other", "python", "rust", "tests"]
    assert multi["python_paths"] == ["src/core/app.py"]
    assert multi["docs_paths"] == ["docs/arch.md"]


def test_require_native_unavailable_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_DIFF_SCOPE_S0_BIN", str(REPO_ROOT / "missing_diff_scope_s0.exe"))
    assert find_diff_scope_native_binary() is None

    res = classify_diff_scope(["src/app.py"], require_native=True)
    assert res["ok"] is False
    assert res["error_code"] == "NATIVE_UNAVAILABLE"
    assert res["backend"] == "python_fallback"


def test_parity_mismatch_fail_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_bin = tmp_path / "fake_diff_scope_s0.py"
    fake_bin.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_DIFF_SCOPE_S0_BIN", str(fake_bin))

    def _fake_invoke(*_args: object, **_kwargs: object) -> tuple[dict[str, object], None]:
        return (
            {
                "ok": True,
                "backend": "blood_native",
                "scopes": ["rust"],
                "blood_paths": [],
                "rust_paths": ["src/app.py"],
                "python_paths": [],
                "docs_paths": [],
                "tests_paths": [],
                "other_paths": [],
                "is_multi_scope": False,
                "primary_scope": "rust",
            },
            None,
        )

    monkeypatch.setattr("fractalpus.bus.blood_dispatch_bridge._invoke_native", _fake_invoke)
    res = classify_diff_scope(["src/app.py"], require_native=True, verify_parity=True)
    assert res["ok"] is False
    assert res["error_code"] == "PARITY_MISMATCH"
    assert res["parity_ok"] is False
    assert res["backend"] == "blood_native"
    assert "scopes" in res["mismatched_fields"]


def test_native_blood_binary_parity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    locator = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"
    loc = subprocess.run(
        [sys.executable, "-B", str(locator), "--tool", "blood"],
        capture_output=True,
        text=True,
        check=False,
    )
    if loc.returncode != 0 or not loc.stdout.strip():
        pytest.skip("blood toolchain not available")

    blood_exe = loc.stdout.strip().splitlines()[-1].strip()
    pkg_dir = REPO_ROOT / "fractalpus-native" / "diff_scope_s0"
    iso_db = tmp_path / "blood_iso_parity"
    build = subprocess.run(
        [blood_exe, "build", "--db", str(iso_db)],
        cwd=str(pkg_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    if build.returncode != 0:
        pytest.skip(f"diff_scope_s0 build skipped: {build.stderr.strip()[:200]}")

    exe_name = "diff_scope_s0.exe" if sys.platform == "win32" else "diff_scope_s0"
    bin_path = pkg_dir / "target" / exe_name
    if not bin_path.is_file():
        pytest.skip(f"built binary not found at {bin_path}")

    monkeypatch.setenv("FRACTALPUS_DIFF_SCOPE_S0_BIN", str(bin_path))
    assert find_diff_scope_native_binary() == bin_path

    sample = [
        "fractalpus-native\\diff_scope_s0\\src\\main.blood",
        "./src/bus/router.py",
        "crates/core/Cargo.toml",
        "docs/overview.md",
        "tests/test_bf3_native_diff_scope_parity.py",
        "assets/icon.svg",
        "   ",
    ]
    res = classify_diff_scope(sample, require_native=True, verify_parity=True)
    assert res["ok"] is True, json.dumps(res)
    assert res["backend"] == "blood_native"
    assert res["parity_ok"] is True
    assert res["is_multi_scope"] is True
    assert res["primary_scope"] == "multi"
    assert res["scopes"] == ["blood", "docs", "other", "python", "rust", "tests"]
