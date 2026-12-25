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
    assert res.status != "ok"
    assert res.status == "fallback_offline"
    assert res.fallback_reason == "offline_deterministic"
    assert res.citations
    assert ":L" in res.citations[0].format()


def test_search_haystack_offline_returns_fallback_offline() -> None:
    res = jts.search_haystack(
        "ok line\nAssertionError: expected 200 got 500\nok line\n",
        "AssertionError 500",
        path="run.log",
        live=False,
    )
    assert res.status != "ok"
    assert res.status == "fallback_offline"
    assert res.abstained is False
    assert res.fallback_reason == "offline_deterministic"
    assert res.citations
    assert res.citations[0].format().startswith("run.log:L")


def test_search_haystack_forwards_transport_scope_and_ledger(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    recorded_calls: list[dict] = []

    def _stub_ask_pack(
        state,
        questions,
        *,
        model=jts.DEFAULT_MODEL,
        long_context=False,
        opener=None,
        caller_scope=None,
        parent_event_id=None,
        receipt_ledger_path=None,
        timeout_s=None,
    ):
        recorded_calls.append(
            {
                "opener": opener,
                "caller_scope": caller_scope,
                "parent_event_id": parent_event_id,
                "receipt_ledger_path": receipt_ledger_path,
                "timeout_s": timeout_s,
            }
        )
        return type(
            "_Dec",
            (),
            {
                "status": "ok",
                "answer": {
                    "answers": {
                        "has_relevant_match": {"noul": 0.9},
                        "is_noise_only": {"noul": 0.05},
                    }
                },
                "input_tokens": 42,
                "fallback_reason": None,
                "call_id": "call-123",
            },
        )()

    monkeypatch.setattr(jts.jev_adapter, "ask_pack", _stub_ask_pack)
    transport_fn = _make_opener(0.9)
    ledger = tmp_path / "receipts.jsonl"

    res = jts.search_haystack(
        "needle line here\n" * 5,
        "needle line",
        path="sample.log",
        transport=transport_fn,
        caller_scope="custom_scope",
        parent_event_id="evt-42",
        receipt_ledger_path=ledger,
        live=True,
    )
    assert res.status == "ok"
    assert recorded_calls
    for call in recorded_calls:
        assert call["opener"] is transport_fn
        assert call["caller_scope"] == "custom_scope"
        assert call["parent_event_id"] == "evt-42"
        assert call["receipt_ledger_path"] == ledger
        assert call["timeout_s"] is not None and 0.0 < call["timeout_s"] <= 3.0


def test_search_haystack_default_scope_and_omits_none_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_kwargs: list[dict] = []

    def _var_kw_ask_pack(state, questions, **kwargs):
        recorded_kwargs.append(dict(kwargs))
        return type(
            "_Dec",
            (),
            {
                "status": "ok",
                "answer": {
                    "answers": {
                        "has_relevant_match": {"noul": 0.1},
                        "is_noise_only": {"noul": 0.9},
                    }
                },
                "input_tokens": 10,
                "fallback_reason": None,
            },
        )()

    monkeypatch.setattr(jts.jev_adapter, "ask_pack", _var_kw_ask_pack)
    res = jts.search_haystack(
        "boring filler line\n" * 5,
        "missing needle",
        path="boring.log",
        transport=_make_opener(0.1),
        live=True,
    )
    assert res.status == "no_match"
    assert res.abstained is True
    assert recorded_kwargs
    for kw in recorded_kwargs:
        assert kw["caller_scope"] == "jev_tile_search"
        assert "receipt_ledger_path" not in kw
        assert "parent_event_id" not in kw


def test_search_haystack_respects_narrow_ask_pack_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict] = []

    def _narrow_ask_pack(state, questions, *, model=jts.DEFAULT_MODEL, long_context=False, opener=None):
        seen.append({"model": model, "long_context": long_context, "opener": opener})
        return type(
            "_Dec",
            (),
            {
                "status": "ok",
                "answer": {
                    "answers": {
                        "has_relevant_match": {"noul": 0.1},
                        "is_noise_only": {"noul": 0.9},
                    }
                },
                "input_tokens": 5,
                "fallback_reason": None,
            },
        )()

    monkeypatch.setattr(jts.jev_adapter, "ask_pack", _narrow_ask_pack)
    res = jts.search_haystack(
        "plain line\n" * 4,
        "nope",
        transport=_make_opener(0.1),
        caller_scope="ignored_by_stub",
        parent_event_id="evt-99",
        receipt_ledger_path="ignored.jsonl",
        live=True,
    )
    assert res.status == "no_match"
    assert seen
    assert seen[0]["opener"] is not None


def test_default_wall_clock_budget_under_3s_and_stops_tiles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert jts.DEFAULT_MAX_SECONDS < 3.0
    assert jts.SearchBudget().max_seconds < 3.0
    parsed = jts._build_parser().parse_args(["--query", "x"])
    assert parsed.max_seconds < 3.0

    import time as _time

    calls = 0

    def _slow_ask_pack(state, questions, **kwargs):
        nonlocal calls
        calls += 1
        _time.sleep(0.08)
        return type(
            "_Dec",
            (),
            {
                "status": "ok",
                "answer": {
                    "answers": {
                        "has_relevant_match": {"noul": 0.9},
                        "is_noise_only": {"noul": 0.05},
                    }
                },
                "input_tokens": 10,
                "fallback_reason": None,
            },
        )()

    monkeypatch.setattr(jts.jev_adapter, "ask_pack", _slow_ask_pack)
    haystack = ("alpha filler line\n" * 60) + "NEEDLE_TOKEN\n" + ("beta filler line\n" * 60)
    budget = jts.SearchBudget(max_requests=50, max_tokens=50000, max_seconds=0.05)
    # Wait just past deadline to deterministically trigger exhaustion before further calls.
    _time.sleep(0.06)
    res = jts.search_haystack(
        haystack,
        "NEEDLE_TOKEN",
        path="slow.log",
        budget=budget,
        transport=_make_opener(0.9),
        live=True,
        max_chars=300,
        overlap_chars=30,
    )
    assert calls == 0
    assert res.budget_exhausted is True
    assert res.fallback_reason == "max_seconds_exhausted"


def test_cli_repo_mode_offline_end_to_end(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "mini_repo"
    repo.mkdir()
    (repo / "alpha.py").write_text("def alpha():\n    return 'ordinary'\n", encoding="utf-8")
    (repo / "beta.py").write_text("def beta():\n    return 'UNIQUE_REPO_NEEDLE'\n", encoding="utf-8")
    ledger = tmp_path / "repo_ledger.jsonl"

    rc = jts.main(
        [
            "--repo",
            str(repo),
            "--query",
            "UNIQUE_REPO_NEEDLE",
            "--offline",
            "--ledger",
            str(ledger),
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["status"] != "ok"
    assert payload["status"] == "fallback_offline"
    assert payload["abstained"] is False
    assert payload["tiles_scanned"] >= 2
    assert payload["tiles_zoomed"] == 0
    assert payload["citations"]
    assert payload["citations"][0]["path"] == "beta.py"
    assert payload["citations"][0]["start_line"] >= 1
    assert "UNIQUE_REPO_NEEDLE" in payload["citations"][0]["snippet"]
