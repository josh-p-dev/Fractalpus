"""WK-3 (#7243) hardening tests for Blood S0 packages.

Verifies Blood test syntax hygiene (no #[test] or @test), test-to-source ratio
improvements over baselines, and optional live `blood test` execution when the
Blood compiler is available on PATH.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"

PACKAGE_SPECS: list[tuple[str, list[str], str, float]] = [
    (
        "backoff_window_s0",
        ["src/backoff.blood", "src/main.blood"],
        "tests/backoff_window_s0_tests.blood",
        0.46,
    ),
    (
        "memory_cone_s0",
        ["main.blood"],
        "memory_cone_s0_tests.blood",
        0.47,
    ),
    (
        "train_queue_s0",
        [
            "src/arbitrate_s0.blood",
            "src/glob_s0.blood",
            "src/main.blood",
            "src/order_s0.blood",
        ],
        "tests/train_queue_s0_tests.blood",
        0.48,
    ),
    (
        "hwnd_bounds_s0",
        ["src/main.blood"],
        "tests/hwnd_bounds_s0_tests.blood",
        0.48,
    ),
]


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


@pytest.mark.parametrize(("pkg", "src_rels", "test_rel", "baseline"), PACKAGE_SPECS)
def test_blood_test_hygiene_and_ratio_improved(
    pkg: str,
    src_rels: list[str],
    test_rel: str,
    baseline: float,
) -> None:
    pkg_dir = NATIVE_ROOT / pkg
    test_path = pkg_dir / test_rel
    assert test_path.is_file(), f"missing test file: {test_path}"

    text = test_path.read_text(encoding="utf-8")
    assert "#[test]" not in text, f"forbidden Rust #[test] attribute in {test_path}"
    assert "@test" not in text, f"forbidden @test attribute in {test_path}"
    assert "pub fn test_" in text, f"expected pub fn test_*() -> u8 in {test_path}"

    src_lines = sum(_line_count(pkg_dir / rel) for rel in src_rels)
    test_lines = _line_count(test_path)
    assert src_lines > 0
    ratio = test_lines / src_lines
    assert ratio > baseline, (
        f"{pkg} test/src ratio {ratio:.3f} ({test_lines}/{src_lines}) "
        f"did not improve over baseline {baseline:.2f}"
    )


@pytest.mark.parametrize(("pkg", "_src_rels", "test_rel", "_baseline"), PACKAGE_SPECS)
def test_blood_test_no_forbidden_host_paths(
    pkg: str,
    _src_rels: list[str],
    test_rel: str,
    _baseline: float,
) -> None:
    test_path = NATIVE_ROOT / pkg / test_rel
    text = test_path.read_text(encoding="utf-8")
    win_users = "C:" + "\\Users\\"
    mac_users = "/Users/"
    assert win_users not in text, f"hardcoded Windows user path in {test_path}"
    assert mac_users not in text, f"hardcoded macOS user path in {test_path}"


@pytest.mark.skipif(
    shutil.which("blood") is None,
    reason="blood compiler not installed on runner",
)
@pytest.mark.parametrize(("pkg", "_src_rels", "_test_rel", "_baseline"), PACKAGE_SPECS)
def test_blood_native_suite_passes(
    pkg: str,
    _src_rels: list[str],
    _test_rel: str,
    _baseline: float,
) -> None:
    pkg_dir = NATIVE_ROOT / pkg
    proc = subprocess.run(
        ["blood", "test"],
        cwd=pkg_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"blood test failed for {pkg}:\n{proc.stdout}\n{proc.stderr}"
    )
