"""Isolated Blood CLI operations shared by the wire mesh suites."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
from uuid import uuid4


def resolve_isolated_db_path(tmp_path: Path) -> Path:
    """Use an override as a naming template, never as the actual compiler store."""
    template = os.environ.get("FRACTALPUS_BLOOD_DB", "").strip()
    root = os.environ.get("BLOOD_DB", "").strip()
    if template:
        base = Path(template).expanduser()
    else:
        base = (Path(root).expanduser() if root else tmp_path) / "wire_mesh.db"
    # Commands run in different working directories. Resolve the path once so
    # the build, version probe and teardown all select the same private store.
    base = base.resolve()
    base.parent.mkdir(parents=True, exist_ok=True)
    return base.with_name(f"{base.stem}-{uuid4().hex}{base.suffix}")


def compiler_environment(db: Path) -> dict[str, str]:
    """Keep object and package pruning inside this test's private cache."""
    env = os.environ.copy()
    env["BLOOD_DB"] = str(db)
    env["BLOOD_CACHE_DIR"] = str(db.with_name(f"{db.name}.cache"))
    # Explicit cache overrides bypass BLOOD_CACHE_DIR even during prune.
    env.pop("BLOOD_OBJ_CACHE", None)
    env.pop("BLOOD_PKG_CACHE", None)
    return env


def run_blood(
    executable: Path,
    db: Path,
    *args: str,
    cwd: Path | None = None,
    timeout: int = 300,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(executable), "--db", str(db), *args],
        cwd=cwd,
        env=compiler_environment(db),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def prune_blood_cache(executable: Path, db: Path) -> None:
    """A teardown failure must fail the test. Never retry on the default DB."""
    proc = run_blood(executable, db, "cache", "prune", timeout=30)
    proc.check_returncode()
