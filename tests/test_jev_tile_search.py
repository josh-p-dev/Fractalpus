"""Unit tests for scripts/jev_tile_search.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import jev_tile_search as jts  # noqa: E402


class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.headers = {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _make_opener(rel_scores: dict[str, float] | float = 0.9, noise: float = 0.1, tokens: int = 120):
    def _opener(req, timeout=5.0):
        body = json.loads(req.data.decode("utf-8"))
        text = body.get("state", {}).get("text", "")
        score = rel_scores
        if isinstance(rel_scores, dict):
            score = 0.05
            for needle, val in rel_scores.items():
                if needle in text:
                    score = val
                    break
        payload = {
            "model": jts.DEFAULT_MODEL,
            "answers": {
                "has_relevant_match": {"noul": score},
                "is_noise_only": {"noul": noise},
            },
            "usage": {"input_tokens": tokens},
        }
        return _FakeResp(payload)

    return _opener


def test_tile_text_boundaries_and_overlap() -> None:
    diff_block = (
        "diff --git a/foo.py b/foo.py\n"
        + ("line = 1\n" * 60)
        + "diff --git a/bar.py b/bar.py\n"
        + ("line = 2\n" * 60)
        + "Traceback (most recent call last):\n"
        + ("  File 'x.py', line 1\n" * 40)
    )
    tiles = jts.tile_text(diff_block, path="sample.diff", max_chars=400, overlap_chars=80)
    assert len(tiles) >= 3
    assert tiles[0].start_line == 1
    assert all(len(t.text) <= jts.MAX_QUESTION_CONTEXT_CHARS for t in tiles)
    assert any(t.boundary_kind in ("diff_header", "traceback", "eof", "char_limit") for t in tiles)
    # Overlap means subsequent tiles start at or before the previous end line.
    assert tiles[1].start_line <= tiles[0].end_line


def test_empty_haystack_abstains() -> None:
    res = jts.search_haystack("   \n  ", "needle", live=False)
    assert res.status == "no_match"
    assert res.abstained is True
    assert res.citations == []


def test_budget_exhaustion_fails_closed() -> None:
    haystack = "alpha beta gamma\n" * 20 + "AssertionError: critical failure\n" + "delta epsilon\n" * 20
    budget = jts.SearchBudget(max_requests=0, max_tokens=100, max_seconds=10.0)
    res = jts.search_haystack(
        haystack,
        "AssertionError critical",
        path="test.log",
        budget=budget,
        opener=_make_opener(0.95),
        max_chars=300,
    )
    assert res.budget_exhausted is True
    assert res.requests_used == 0
    assert res.fallback_reason == "max_requests_exhausted"
    assert res.citations
    assert res.citations[0].format().startswith("test.log:L")


def test_stage1_and_stage2_zoom_citations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "test-dummy-key-never-logged")
    haystack = (
        ("unrelated filler log line\n" * 40)
        + "ROOT_CAUSE_NEEDLE: database pool exhausted\n"
        + ("more unrelated filler log line\n" * 40)
    )
    res = jts.search_haystack(
        haystack,
        "database pool exhausted",
        path="app.log",
        opener=_make_opener({"ROOT_CAUSE_NEEDLE": 0.96}, noise=0.05, tokens=100),
        max_chars=450,
        overlap_chars=60,
        threshold=0.5,
        abstention_threshold=0.3,
    )
    assert res.status == "ok"
    assert res.abstained is False
    assert res.tiles_scanned >= 2
    assert res.requests_used >= 2
    assert res.tokens_used > 0
    assert res.citations
    assert res.citations[0].format().startswith("app.log:L")
    assert "-L" in res.citations[0].format()


def test_irrelevant_haystack_abstains_no_match(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "test-dummy-key-never-logged")
    haystack = "nothing interesting here\n" * 30
    res = jts.search_haystack(
        haystack,
        "quantum entanglement",
        path="boring.txt",
        opener=_make_opener(0.05, noise=0.95),
        abstention_threshold=0.3,
    )
    assert res.status == "no_match"
    assert res.abstained is True
    assert res.citations == []


def test_offline_deterministic_search(tmp_path: Path) -> None:
    log_file = tmp_path / "run.log"
    log_file.write_text("ok line\nAssertionError: expected 200 got 500\nok line\n", encoding="utf-8")
    res = jts.search_file(log_file, "AssertionError 500", live=False)
    assert res.status == "ok"
    assert res.fallback_reason == "offline_deterministic"
    assert res.citations
    assert ":L" in res.citations[0].format()
