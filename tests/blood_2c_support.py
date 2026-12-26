"""Function-scoped Blood workspaces for the native memory tests."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest

MEMORY_DIR = Path(__file__).resolve().parents[1] / "fractalpus-native" / "memory"
DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")


@contextmanager
def blood_workspace(
    cwd: Path, tmp_path: Path,
) -> Iterator[Callable[..., subprocess.CompletedProcess[str]]]:
    """Blood binds a DB to its first checkout. Never reuse it across packages."""
    binary = os.environ.get("BLOOD_BIN") or shutil.which("blood") or DEFAULT_BLOOD_BIN
    if not Path(binary).is_file() and not os.environ.get("BLOOD_BIN"):
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    def run(*args: str, expected_rc: int = 0) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [*command, *args], cwd=cwd, capture_output=True, encoding="utf-8", timeout=180,
        )
        assert result.returncode == expected_rc, (
            f"{result.args} exited {result.returncode}, expected {expected_rc}\n"
            f"{result.stdout}\n{result.stderr}"
        )
        return result

    # Pruning leaves the checkout and std store behind (hundreds of MiB per DB).
    with TemporaryDirectory(dir=tmp_path, prefix="blood_db_") as db:
        command = [str(Path(binary).resolve(strict=True)), "--db", db]
        try:
            yield run
        finally:
            subprocess.run([*command, "cache", "prune"], cwd=cwd, check=True, timeout=60)


@pytest.fixture
def memory_binary(tmp_path: Path) -> Iterator[Path]:
    binary = tmp_path / ("fractalpus-memory.exe" if sys.platform == "win32" else "fractalpus-memory")
    with blood_workspace(MEMORY_DIR, tmp_path) as run:
        run("build", "--release", "-o", str(binary))
        assert binary.is_file()
        yield binary
