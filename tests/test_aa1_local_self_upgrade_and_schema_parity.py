"""Regression tests for AA-1 (#7933): bounded top-down os.walk and schema parity."""

from __future__ import annotations

import json
import os
from pathlib import Path

from fractalpus.local_self_upgrade import _sync_tree_in_place
from scripts import check_public_hygiene

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_sync_tree_in_place_prunes_excluded_dirs_top_down(tmp_path: Path, monkeypatch) -> None:
    """_sync_tree_in_place must prune excluded dirs in-place without descending into them."""
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    dst_dir.mkdir()

    # Valid source files to sync
    (src_dir / "keep.txt").write_text("keep", encoding="utf-8")
    (src_dir / "pkg").mkdir()
    (src_dir / "pkg" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")

    # Stale file and nested stale dirs in dst_dir
    (dst_dir / "stale.txt").write_text("stale", encoding="utf-8")
    stale_nested = dst_dir / "old_dir" / "sub_dir"
    stale_nested.mkdir(parents=True)

    # Excluded directories with sentinel nested files
    excluded_sentinels = [
        dst_dir / ".git" / "objects" / "sentinel",
        dst_dir / ".ops" / "worktrees" / "wt1" / "sentinel",
        dst_dir / ".worktrees" / "wt2" / "sentinel",
        dst_dir / "worktrees" / "wt3" / "sentinel",
        dst_dir / "target" / "debug" / "sentinel",
        dst_dir / "node_modules" / "pkg" / "sentinel",
        dst_dir / "__pycache__" / "nested" / "sentinel",
    ]
    for sentinel in excluded_sentinels:
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("sentinel", encoding="utf-8")

    visited_dst_dirs: list[Path] = []
    real_walk = os.walk

    def _spy_walk(top, *args, **kwargs):
        is_dst = Path(top).resolve() == dst_dir.resolve()
        for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
            if is_dst:
                visited_dst_dirs.append(Path(dirpath).relative_to(dst_dir))
            yield dirpath, dirnames, filenames

    monkeypatch.setattr(os, "walk", _spy_walk)

    _sync_tree_in_place(src_dir, dst_dir)

    forbidden_top = {".git", ".ops", ".worktrees", "worktrees", "target", "node_modules", "__pycache__"}
    for rel in visited_dst_dirs:
        if rel != Path("."):
            assert rel.parts[0] not in forbidden_top, f"os.walk descended into excluded dir: {rel}"

    # Valid source files synced
    assert (dst_dir / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert (dst_dir / "pkg" / "mod.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    # Stale file and nested stale dirs deleted deepest-first
    assert not (dst_dir / "stale.txt").exists()
    assert not (dst_dir / "old_dir" / "sub_dir").exists()
    assert not (dst_dir / "old_dir").exists()

    # Runtime state sentinel (.ops/worktrees) preserved
    assert (dst_dir / ".ops" / "worktrees" / "wt1" / "sentinel").exists()


def test_config_schema_parity_has_zero_additional_property_errors() -> None:
    """fractalpus.config.json must have 0 schema_additional_property errors against its schema."""
    schema_path = REPO_ROOT / "fractalpus.config.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    # Verify the two properties are explicitly declared with the expected contracts.
    sb_prop = schema["properties"]["shift_budgets"]["properties"]["context_first_when_tokens_present"]
    assert sb_prop["type"] == "boolean"
    assert sb_prop["default"] is True

    topo_prop = schema["properties"]["topology"]["properties"]["sniper_max_files"]
    assert topo_prop["type"] == ["integer", "null"]
    assert topo_prop["default"] is None
    assert topo_prop["deprecated"] is True

    # Run the real schema parity validator from scripts/check_public_hygiene.py.
    findings = check_public_hygiene.check_version_and_schema_parity(REPO_ROOT)
    additional_prop_errors = [
        f for f in findings if "schema_additional_property" in str(f.get("kind", ""))
        or "schema_additional_property" in str(f.get("message", ""))
    ]
    assert additional_prop_errors == [], f"Unexpected schema_additional_property findings: {additional_prop_errors}"
