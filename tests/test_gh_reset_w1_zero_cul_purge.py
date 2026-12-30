"""Behavioral regression tests for W1-2 (#5503): 100% Legacy `CUL` Naming Purge."""

from __future__ import annotations

import importlib
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

LEGACY_CUL_TOKEN_RE = re.compile(
    r"\bCUL\b|\bculd\b|\bCulError\b|\bcul_cli_path\b|FRACTALPUS_CUL|fractalpus\.cul"
)

# W1-1 deleted/quarantined app-macro & gauntlet files excluded from W1-2 scope.
W1_1_EXCLUDED_FILENAMES = frozenset(
    {
        "real_blender_driver.py",
        "real_blender_showcase.py",
        "real_daw_driver.py",
        "real_daw_showcase.py",
        "studio_bridge.py",
        "studio_hardware.py",
        "founder_showcase.py",
        "live_multiseat_crucible.py",
        "dogfood_loopback_server.py",
        "axis_b_gauntlet.py",
        "bloodshot_ux_crucible.py",
        "shared_world_fabric_bench.py",
        "gh_browser_farm_cmd.py",
        "gh_founder_showcase_cmd.py",
        "gh_gauntlet_cmd.py",
        "gh_multiseat_crucible_cmd.py",
        "gh_real_blender_cmd.py",
        "gh_real_daw_showcase_cmd.py",
        "gh_real_images_cmd.py",
        "hands_studio_cmd.py",
        "screenspot_bench_cmd.py",
        "studio_hardware_cmd.py",
        "world_fabric_bench_cmd.py",
    }
)

W1_1_EXCLUDED_PREFIXES = (
    "real_blender_",
    "real_daw_",
    "studio_",
    "founder_showcase_",
)

EXCLUDED_PATH_SEGMENTS = (
    "/crucibles/",
    "/heavy_app_drivers/",
    "/target/",
    "/__pycache__/",
)


def _is_w1_1_excluded(path: Path) -> bool:
    rel = path.relative_to(REPO_ROOT).as_posix()
    if any(seg in f"/{rel}" for seg in EXCLUDED_PATH_SEGMENTS):
        return True
    if path.name in W1_1_EXCLUDED_FILENAMES:
        return True
    return path.name.startswith(W1_1_EXCLUDED_PREFIXES)


def _scan_legacy_tokens(root_dir: Path, suffixes: tuple[str, ...]) -> list[str]:
    violations: list[str] = []
    if not root_dir.exists():
        return violations
    for path in sorted(root_dir.rglob("*")):
        if not path.is_file() or path.suffix not in suffixes:
            continue
        if _is_w1_1_excluded(path):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        matches = sorted(set(LEGACY_CUL_TOKEN_RE.findall(text)))
        if matches:
            rel = path.relative_to(REPO_ROOT).as_posix()
            violations.append(f"{rel}: {', '.join(matches)}")
    return violations


def test_zero_legacy_cul_tokens_in_fractalpus_package() -> None:
    assert not (REPO_ROOT / "fractalpus" / "cul").exists(), "Legacy fractalpus/cul/ package must be deleted"
    violations = _scan_legacy_tokens(REPO_ROOT / "fractalpus", (".py",))
    assert not violations, "Legacy CUL tokens found in fractalpus/:\n" + "\n".join(violations)


def test_zero_legacy_cul_tokens_in_rust_ghost_hands_crate() -> None:
    crate_dir = REPO_ROOT / "crates" / "fractalpus-ghost-hands"
    assert crate_dir.is_dir(), f"Expected Rust crate at {crate_dir}"
    violations = _scan_legacy_tokens(crate_dir, (".rs", ".toml"))
    assert not violations, (
        "Legacy CUL tokens found in crates/fractalpus-ghost-hands/:\n" + "\n".join(violations)
    )


def test_zero_legacy_cul_tokens_in_cli_entry() -> None:
    cli_path = REPO_ROOT / "fractalpus" / "cli.py"
    text = cli_path.read_text(encoding="utf-8")
    matches = sorted(set(LEGACY_CUL_TOKEN_RE.findall(text)))
    assert not matches, f"Legacy CUL tokens found in fractalpus/cli.py: {matches}"


def test_live_imports_daemon_client_and_errors() -> None:
    daemon_client_mod = importlib.import_module("fractalpus.ghost_hands.daemon_client")
    errors_mod = importlib.import_module("fractalpus.ghost_hands.errors")

    assert hasattr(daemon_client_mod, "DaemonClient")
    assert hasattr(daemon_client_mod, "DaemonError")
    assert hasattr(errors_mod, "GhostHandsError")
    assert issubclass(errors_mod.GhostHandsError, Exception)


def test_live_cli_hands_help_dispatch() -> None:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "hands", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"hands --help failed ({proc.returncode}):\n{proc.stderr}"
    assert "usage:" in proc.stdout.lower()
    assert not LEGACY_CUL_TOKEN_RE.search(proc.stdout), f"Legacy CUL token in hands --help:\n{proc.stdout}"
