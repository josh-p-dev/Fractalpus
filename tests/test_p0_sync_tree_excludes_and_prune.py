from __future__ import annotations

import time
from pathlib import Path

from fractalpus.local_self_upgrade import (
    PLUGIN_COPY_EXCLUDED_DIRS,
    RUNTIME_STATE_DIRS,
    _sync_tree_in_place,
)


def _write(path: Path, text: str = "data") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_sync_tree_skips_excluded_dirs_at_all_levels_and_copies_plugin_files(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"

    # Expected plugin payload
    _write(src / "plugin.json", '{"name": "fractalpus"}')
    _write(src / "hooks.json", '{"hooks": []}')
    _write(src / "skills" / "demo" / "SKILL.md", "# Demo skill")
    _write(src / "rules" / "AGENTS.md", "# Rules")

    # Excluded top-level directories
    excluded_top = (
        ".git",
        "worktrees",
        ".worktrees",
        "build",
        "dist",
        "crates",
        "fractalpus-native",
        "tests",
        ".pytest_cache",
        ".ruff_cache",
        "node_modules",
        "target",
        "__pycache__",
        ".fractalpus-plugin-state",
    )
    for dirname in excluded_top:
        assert dirname in PLUGIN_COPY_EXCLUDED_DIRS
        _write(src / dirname / "leaked.txt", f"from {dirname}")

    # Nested excluded directory
    _write(src / "skills" / "demo" / "__pycache__" / "mod.pyc", "bytecode")

    t0 = time.perf_counter()
    _sync_tree_in_place(src, dst)
    elapsed = time.perf_counter() - t0

    assert elapsed < 1.0, f"_sync_tree_in_place took {elapsed:.3f}s (>= 1.0s)"

    # Plugin payload copied
    assert (dst / "plugin.json").read_text(encoding="utf-8") == '{"name": "fractalpus"}'
    assert (dst / "hooks.json").read_text(encoding="utf-8") == '{"hooks": []}'
    assert (dst / "skills" / "demo" / "SKILL.md").read_text(encoding="utf-8") == "# Demo skill"
    assert (dst / "rules" / "AGENTS.md").read_text(encoding="utf-8") == "# Rules"

    # Excluded directories skipped at top-level and nested
    for dirname in excluded_top:
        assert not (dst / dirname).exists(), f"Excluded dir {dirname!r} was copied"
    assert not (dst / "skills" / "demo" / "__pycache__").exists()


def test_sync_tree_prunes_previously_leaked_dirs_and_preserves_runtime_state(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"

    _write(src / "plugin.json", '{"version": "2.0"}')
    _write(src / "rules" / "AGENTS.md", "# Updated rules")

    # Pre-populate dst with leaked excluded dirs and live runtime state
    _write(dst / "worktrees" / "wt1" / "stale.py", "stale")
    _write(dst / ".git" / "HEAD", "ref: refs/heads/main\n")
    _write(dst / "tests" / "test_old.py", "def test_old(): pass")
    sqlite_path = dst / ".ops" / "intel_cache" / "intel_cache.sqlite"
    _write(sqlite_path, "LIVE_SQLITE_BYTES")

    assert ".ops" in RUNTIME_STATE_DIRS

    t0 = time.perf_counter()
    _sync_tree_in_place(src, dst)
    elapsed = time.perf_counter() - t0

    assert elapsed < 1.0, f"_sync_tree_in_place took {elapsed:.3f}s (>= 1.0s)"

    # Leaked excluded dirs pruned
    assert not (dst / "worktrees").exists()
    assert not (dst / ".git").exists()
    assert not (dst / "tests").exists()

    # Live runtime state preserved intact
    assert sqlite_path.exists()
    assert sqlite_path.read_text(encoding="utf-8") == "LIVE_SQLITE_BYTES"
    assert (dst / "plugin.json").read_text(encoding="utf-8") == '{"version": "2.0"}'
