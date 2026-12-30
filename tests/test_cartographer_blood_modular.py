"""Behavioral tests for Strangler-Fig decomposition of architect/cartographer.blood."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ARCHITECT_DIR = REPO_ROOT / "fractalpus-native" / "architect"

FACADE_FILE = ARCHITECT_DIR / "cartographer.blood"
SIBLING_MODULES = (
    "cartographer_safety.blood",
    "cartographer_imports.blood",
    "cartographer_scan.blood",
    "cartographer_manifests.blood",
    "cartographer_summary.blood",
    "cartographer_render.blood",
)
ALL_CARTOGRAPHER_MODULES = ("cartographer.blood", *SIBLING_MODULES)

REQUIRED_PUBLIC_SYMBOLS = (
    "C5_TABLET_SCHEMA_VERSION",
    "DEFAULT_MAX_TABLET_BYTES",
    "HARD_MAX_TABLET_BYTES",
    "MIN_JSON_TABLET_BYTES",
    "MIN_MD_TABLET_BYTES",
    "CartographError",
    "EntrypointSummary",
    "HotHub",
    "ModuleCluster",
    "CommandSpec",
    "C5ArrivalTablet",
    "validate_safe_path",
    "validate_budget",
    "cartograph_directory",
    "render_tablet_json",
    "render_tablet_markdown",
)

TOP_LEVEL_DECL_RE = re.compile(
    r"^(?:pub|priv)\s+(?:const|fn|struct|enum)\s+([A-Za-z_][A-Za-z0-9_]*)\b",
    re.MULTILINE,
)


def _locate_blood_binary() -> str | None:
    on_path = shutil.which("blood")
    if on_path:
        return on_path
    locator = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"
    if locator.is_file():
        try:
            proc = subprocess.run(
                [sys.executable, "-B", str(locator), "--tool", "blood"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0:
                candidate = proc.stdout.strip().splitlines()
                if candidate and Path(candidate[-1]).is_file():
                    return candidate[-1]
        except (subprocess.TimeoutExpired, OSError):
            return None
    return None


def test_cartographer_is_thin_facade_with_cohesive_siblings() -> None:
    assert FACADE_FILE.is_file(), "cartographer.blood facade must exist"
    facade_lines = FACADE_FILE.read_text(encoding="utf-8").splitlines()
    assert len(facade_lines) <= 350, (
        f"cartographer.blood should be a thin facade (<=350 LOC), got {len(facade_lines)}"
    )

    for name in SIBLING_MODULES:
        mod_path = ARCHITECT_DIR / name
        assert mod_path.is_file(), f"Missing sibling module: {name}"
        text = mod_path.read_text(encoding="utf-8")
        lines = text.splitlines()
        assert 50 <= len(lines) <= 850, (
            f"{name} should be cohesive (50..850 LOC), got {len(lines)}"
        )
        assert re.search(r"^namespace architect\b", text, re.MULTILINE), (
            f"{name} must declare `namespace architect`"
        )


def test_no_duplicate_top_level_decls_and_zero_unsafe() -> None:
    seen: dict[str, str] = {}
    for name in ALL_CARTOGRAPHER_MODULES:
        text = (ARCHITECT_DIR / name).read_text(encoding="utf-8")
        code_only = "\n".join(
            ln for ln in text.splitlines() if not ln.lstrip().startswith("//")
        )
        assert "std.Unsafe" not in code_only, f"Forbidden std.Unsafe found in {name}"
        for match in TOP_LEVEL_DECL_RE.finditer(text):
            sym = match.group(1)
            assert sym not in seen, (
                f"Duplicate declaration `{sym}` in {name} and {seen[sym]}"
            )
            seen[sym] = name


def test_public_surface_preserved_for_main_and_tests() -> None:
    combined = "\n".join(
        (ARCHITECT_DIR / name).read_text(encoding="utf-8")
        for name in ALL_CARTOGRAPHER_MODULES
    )
    pub_decls = set(
        re.findall(
            r"^pub\s+(?:const|fn|struct|enum)\s+([A-Za-z_][A-Za-z0-9_]*)\b",
            combined,
            re.MULTILINE,
        )
    )
    missing = [sym for sym in REQUIRED_PUBLIC_SYMBOLS if sym not in pub_decls]
    assert not missing, f"Missing required public symbols: {missing}"

    main_src = (ARCHITECT_DIR / "main.blood").read_text(encoding="utf-8")
    for sym in (
        "DEFAULT_MAX_TABLET_BYTES",
        "CartographError",
        "validate_budget",
        "validate_safe_path",
        "cartograph_directory",
        "render_tablet_json",
        "render_tablet_markdown",
    ):
        assert sym in main_src
        assert sym in pub_decls


def test_blood_check_if_compiler_installed(tmp_path: Path) -> None:
    blood = _locate_blood_binary()
    if not blood:
        pytest.skip("blood compiler binary not installed on host")

    iso_db = tmp_path / "blood_db_iso"
    iso_db.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    proc = subprocess.run(
        [blood, "--db", str(iso_db), "check"],
        cwd=str(ARCHITECT_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, (
        f"blood check failed (exit {proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
