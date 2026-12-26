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


_PKG_FETCH_SUBCOMMANDS = frozenset({"check", "lint", "test", "build", "run", "doc"})
_FETCHED_CACHE_KEYS: set[tuple[str, str, str]] = set()


def _find_package_lock_root(cwd: Path | None) -> Path | None:
    if cwd is None:
        return None
    current = cwd.resolve()
    for directory in (current, *current.parents):
        if (directory / "package.lock").is_file():
            return directory
    return None


def run_blood(
    executable: Path,
    db: Path,
    *args: str,
    cwd: Path | None = None,
    timeout: int = 300,
) -> subprocess.CompletedProcess[str]:
    env = compiler_environment(db)
    subcmd = args[0] if args else ""
    if subcmd in _PKG_FETCH_SUBCOMMANDS:
        lock_root = _find_package_lock_root(cwd)
        if lock_root is not None:
            cache_key = (
                str(executable.resolve()),
                env["BLOOD_CACHE_DIR"],
                str(lock_root),
            )
            if cache_key not in _FETCHED_CACHE_KEYS:
                fetch = subprocess.run(
                    [str(executable), "pkg", "fetch"],
                    cwd=lock_root,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=min(timeout, 180),
                    check=False,
                )
                if fetch.returncode != 0:
                    return fetch
                _FETCHED_CACHE_KEYS.add(cache_key)
    return subprocess.run(
        [str(executable), "--db", str(db), *args],
        cwd=cwd,
        env=env,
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
