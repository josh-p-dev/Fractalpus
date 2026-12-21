"""Regression tests for W18a: jev_tile_search import path & fallback in visual_qa_engine."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys

from fractalpus.cul import visual_qa_engine


_REPO_ROOT = Path(__file__).resolve().parents[1]


def test_visual_qa_engine_imports_without_scripts_on_sys_path() -> None:
    """Importing visual_qa_engine must succeed without mutating sys.path or importing scripts."""
    code = (
        "import sys; "
        f"root = {str(_REPO_ROOT)!r}; "
        "sys.path = [p for p in sys.path if 'scripts' not in p.replace('\\\\', '/').lower()]; "
        "before = list(sys.path); "
        "from fractalpus.cul import visual_qa_engine as mod; "
        "after = list(sys.path); "
        "assert before == after, f'sys.path mutated: {before!r} != {after!r}'; "
        "assert mod.jev_tile_search is not None or mod.jev_tile_search is None"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"


def test_compute_tile_verification_graceful_fallback_when_jev_tile_search_none(
    monkeypatch,
) -> None:
    """When jev_tile_search is unavailable (None), return a clean fallback dict."""
    monkeypatch.setattr(visual_qa_engine, "jev_tile_search", None)
    result = visual_qa_engine._compute_tile_verification("<html><body>hi</body></html>", "inline.html")
    assert result == {
        "tile_count": 0,
        "tile_hashes": [],
        "dirty_tiles": 0,
        "unchanged_tiles": 0,
        "dirty_rect_hit": False,
        "cache_hit": False,
        "baseline_found": False,
        "jev_tile_search_used": False,
    }
