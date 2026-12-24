"""Unit tests for scripts/cul_jev_parser.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import pytest

_MODULE_PATH = Path(__file__).resolve().parent.parent / "scripts" / "cul_jev_parser.py"
_SPEC = importlib.util.spec_from_file_location("cul_jev_parser", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
cul_jev_parser = importlib.util.module_from_spec(_SPEC)
sys.modules["cul_jev_parser"] = cul_jev_parser
_SPEC.loader.exec_module(cul_jev_parser)


def test_live_mocked_jev_path() -> None:
    capsules = [
        {
            "url": "https://example.com/bench",
            "title": "Latency Benchmark",
            "text": "Our p95 latency benchmark improved throughput by 2.4x. " + ("detail " * 80),
        },
        {
            "url": "https://example.com/cookies",
            "title": "Cookie Banner",
            "text": "Accept cookies and read our privacy policy.",
        },
    ]

    def fake_jev(payload: dict, questions: list[dict]) -> dict:
        assert any(q["id"] == "category" and q["type"] == "choice" for q in questions)
        assert any(q["id"] == "relevance_score" and q["type"] == "score" for q in questions)
        if "cookies" in payload["url"]:
            return {
                "answers": {
                    "category": {"choice": "boilerplate"},
                    "relevance_score": {"score": 0.05},
                }
            }
        return {
            "answers": [
                {"id": "category", "choice": "benchmark"},
                {"id": "relevance_score", "score": 0.9},
            ]
        }

    result = cul_jev_parser.parse_capsules(
        capsules,
        "latency benchmark",
        live=True,
        min_score=0.25,
        jev_fn=fake_jev,
    )
    assert result["jev_mode"] == "live"
    assert result["total_capsules"] == 2
    assert result["kept_count"] == 1
    assert result["filtered_count"] == 1
    assert result["evidence"][0]["category"] == "benchmark"
    assert result["evidence"][0]["score"] == 0.9
    assert result["capsule_chars"] < result["raw_chars"]
    assert result["reduction_pct"] > 0.0


def test_live_fallback_on_error() -> None:
    """NC-P4-01: live=True must fail closed with RuntimeError when jev_fn raises."""
    def broken_jev(_payload: dict, _questions: list[dict]) -> dict:
        raise RuntimeError("API unreachable")

    capsules = [
        {
            "url": "https://example.com/cve",
            "title": "Security Risk",
            "text": "Critical CVE vulnerability and regression risk in parser.",
        }
    ]
    with pytest.raises(RuntimeError, match="API unreachable"):
        cul_jev_parser.parse_capsules(
            capsules,
            "parser security",
            live=True,
            jev_fn=broken_jev,
        )


def test_offline_fallback_all_five_categories() -> None:
    capsules = [
        {
            "url": "https://example.com/relevant",
            "title": "Parser Overview",
            "text": "The DOM capsule parser extracts structured evidence cleanly. " + ("info " * 60),
        },
        {
            "url": "https://arxiv.org/abs/2501.00001",
            "title": "Prior Art Paper",
            "text": "This prior art arxiv paper reviews related work and baseline frameworks.",
        },
        {
            "url": "https://example.com/bench",
            "title": "Throughput Benchmark",
            "text": "Benchmark shows p99 latency of 12 ms and higher throughput accuracy.",
        },
        {
            "url": "https://example.com/security",
            "title": "Deprecation Notice",
            "text": "Security vulnerability CVE warning and breaking change deprecation risk.",
        },
        {
            "url": "https://example.com/footer",
            "title": "Legal",
            "text": "Accept cookies, privacy policy, terms of service, all rights reserved.",
        },
    ]

    result = cul_jev_parser.parse_capsules(
        capsules,
        "DOM capsule parser",
        live=False,
        min_score=0.25,
    )
    assert result["jev_mode"] == "fallback"
    assert result["total_capsules"] == 5
    assert result["kept_count"] == 4
    assert result["filtered_count"] == 1
    kept_categories = {item["category"] for item in result["evidence"]}
    assert kept_categories == {"relevant", "prior_art", "benchmark", "risk"}
    assert result["reduction_pct"] > 0.0

    bp = cul_jev_parser.classify_capsule(capsules[4], "DOM capsule parser", live=False)
    assert bp["category"] == "boilerplate"
    assert bp["category"] in cul_jev_parser.VALID_CATEGORIES


def test_edge_cases() -> None:
    empty = cul_jev_parser.parse_capsules([], "anything")
    assert empty["raw_chars"] == 0
    assert empty["capsule_chars"] == 0
    assert empty["reduction_pct"] == 0.0
    assert empty["total_capsules"] == 0
    assert empty["kept_count"] == 0
    assert empty["filtered_count"] == 0
    assert empty["evidence"] == []

    mixed = cul_jev_parser.parse_capsules(
        [
            "Plain string capsule discussing query tokens cleanly.",
            {"content": "<p>HTML content about query tokens and benchmark latency.</p>"},
            {},
        ],
        "query tokens",
        live=False,
        min_score=0.25,
    )
    assert mixed["total_capsules"] == 3
    assert mixed["kept_count"] == 2
    assert mixed["filtered_count"] == 1


def test_cli_smoke(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    input_file = tmp_path / "capsules.json"
    input_file.write_text(
        json.dumps([{"url": "https://example.com", "title": "T", "text": "alpha beta gamma"}]),
        encoding="utf-8",
    )
    rc = cul_jev_parser.main(["--query", "alpha", "--input", str(input_file)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["query"] == "alpha"
    assert payload["jev_mode"] == "fallback"
    assert payload["kept_count"] == 1

    with pytest.raises(SystemExit) as exc:
        cul_jev_parser.main(["--help"])
    assert exc.value.code == 0


def test_scout_envelope_and_capsule_schema_compat(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Regression test: cul_jev_parser accepts cul_research_scout's dict envelope and capsule fields."""
    scout_payload = {
        "tool": "cul_research_scout",
        "mode": "mock",
        "honesty_label": "unit_verified",
        "urls_requested": 2,
        "urls_succeeded": 2,
        "urls_failed": 0,
        "capsules": [
            {
                "url": "https://example.com/bench",
                "title": "Scout Latency Bench",
                "headings": ["Throughput Results"],
                "text_blocks": ["p95 latency benchmark improved throughput by 3x."],
                "code_blocks": ["bench --runs 100"],
                "links": [{"text": "Docs", "href": "https://example.com/docs"}],
                "console_errors": [],
                "elapsed_ms": 0.0,
                "error": None,
            },
            {
                "url": "https://example.com/cookies",
                "title": "Footer",
                "headings": ["Legal"],
                "text_blocks": ["Accept cookies, privacy policy, terms of service, all rights reserved."],
                "code_blocks": [],
                "links": [],
                "console_errors": [],
                "elapsed_ms": 0.0,
                "error": None,
            },
        ],
    }

    input_file = tmp_path / "scout_out.json"
    input_file.write_text(json.dumps(scout_payload), encoding="utf-8")

    rc = cul_jev_parser.main(["--query", "latency benchmark", "--input", str(input_file)])
    assert rc == 0
    result = json.loads(capsys.readouterr().out)
    assert result["total_capsules"] == 2
    assert result["kept_count"] == 1
    assert result["filtered_count"] == 1
    assert result["raw_chars"] > 0
    assert result["evidence"][0]["url"] == "https://example.com/bench"
    assert result["evidence"][0]["category"] == "benchmark"
    assert "Throughput Results" in result["evidence"][0]["snippet"]
    assert "p95 latency benchmark" in result["evidence"][0]["snippet"]


def test_live_cache_hit_propagation() -> None:
    """Regression test: classify_capsule and parse_capsules propagate cache_hit from Jev responses."""
    capsules = [
        {
            "url": "https://example.com/cached",
            "title": "Cached Capsule",
            "text": "Latency benchmark result from cache.",
        },
        {
            "url": "https://example.com/meta-cached",
            "title": "Meta Cached Capsule",
            "text": "Throughput benchmark result with meta cache flag.",
        },
        {
            "url": "https://example.com/fresh",
            "title": "Fresh Capsule",
            "text": "Fresh benchmark result.",
        },
    ]

    def jev_with_cache(payload: dict, _questions: list[dict]) -> dict:
        if "meta-cached" in payload["url"]:
            return {
                "meta": {"cache_hit": True},
                "answers": {
                    "category": {"choice": "benchmark"},
                    "relevance_score": {"score": 0.85},
                },
            }
        if "cached" in payload["url"]:
            return {
                "cache_hit": True,
                "answers": {
                    "category": {"choice": "benchmark"},
                    "relevance_score": {"score": 0.9},
                },
            }
        return {
            "cache_hit": False,
            "answers": {
                "category": {"choice": "benchmark"},
                "relevance_score": {"score": 0.8},
            },
        }

    result = cul_jev_parser.parse_capsules(
        capsules,
        "latency benchmark",
        live=True,
        min_score=0.25,
        jev_fn=jev_with_cache,
    )
    assert result["jev_mode"] == "live"
    assert result["cache_hit"] is True
    by_url = {item["url"]: item for item in result["evidence"]}
    assert by_url["https://example.com/cached"]["cache_hit"] is True
    assert by_url["https://example.com/meta-cached"]["cache_hit"] is True
    assert by_url["https://example.com/fresh"]["cache_hit"] is False

    # Fallback path must always report cache_hit=False
    fb = cul_jev_parser.classify_capsule(capsules[0], "latency benchmark", live=False)
    assert fb["cache_hit"] is False


def test_live_jev_decision_envelope_cache_hit() -> None:
    """Regression test: unwrap JevDecision-like dataclass envelopes and propagate cache_hit."""
    from dataclasses import dataclass

    @dataclass
    class FakeJevDecision:
        status: str
        answer: dict
        cache_hit: bool = False

    capsule = {
        "url": "https://example.com/decision",
        "title": "Decision Benchmark",
        "text": "Latency benchmark result wrapped in JevDecision.",
    }

    def jev_decision_fn(_payload: dict, _questions: list[dict]) -> FakeJevDecision:
        return FakeJevDecision(
            status="ok",
            answer={
                "answers": {
                    "category": {"choice": "benchmark"},
                    "relevance_score": {"score": 0.9},
                }
            },
            cache_hit=True,
        )

    item = cul_jev_parser.classify_capsule(
        capsule,
        "latency benchmark",
        live=True,
        jev_fn=jev_decision_fn,
    )
    assert item["jev_mode"] == "live"
    assert item["cache_hit"] is True
    assert item["category"] == "benchmark"
    assert item["score"] == 0.9

    parsed = cul_jev_parser.parse_capsules(
        [capsule],
        "latency benchmark",
        live=True,
        jev_fn=jev_decision_fn,
    )
    assert parsed["jev_mode"] == "live"
    assert parsed["cache_hit"] is True


def test_live_jev_decision_non_ok_status_fallback() -> None:
    """NC-P4-01: JevDecision with status != 'ok' must fail closed with RuntimeError."""
    from dataclasses import dataclass

    @dataclass
    class FakeJevDecision:
        status: str
        answer: dict
        cache_hit: bool = False

    capsule = {
        "url": "https://example.com/error",
        "title": "Error Benchmark",
        "text": "Latency benchmark result with non-ok JevDecision status.",
    }

    def jev_error_decision_fn(_payload: dict, _questions: list[dict]) -> FakeJevDecision:
        return FakeJevDecision(
            status="error",
            answer={
                "answers": {
                    "category": {"choice": "benchmark"},
                    "relevance_score": {"score": 0.9},
                }
            },
            cache_hit=True,
        )

    with pytest.raises(RuntimeError, match="status is 'error'"):
        cul_jev_parser.classify_capsule(
            capsule,
            "latency benchmark",
            live=True,
            jev_fn=jev_error_decision_fn,
        )


def test_html_parser_strips_dangerous_tags_and_zero_width() -> None:
    raw_html = (
        "<html><head><style>.hidden{display:none}</style>"
        "<script>alert('xss'); var secret = 1;</script></head>"
        "<body><div>Hello\u200bworld\u200c!\u200d</div>"
        "<noscript>Enable JS</noscript>"
        "<template><p>Hidden template</p></template>"
        "<p>\ufeffVisible\u2060 content</p></body></html>"
    )
    cleaned = cul_jev_parser._strip_html(raw_html)
    assert "alert" not in cleaned
    assert "secret" not in cleaned
    assert "display:none" not in cleaned
    assert "Enable JS" not in cleaned
    assert "Hidden template" not in cleaned
    for zw in ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff"):
        assert zw not in cleaned
    assert "Helloworld!" in cleaned
    assert "Visible content" in cleaned


def test_jev_receipt_synthesized_and_real_attrs() -> None:
    from dataclasses import dataclass

    @dataclass
    class MinimalDecision:
        status: str
        answer: dict
        cache_hit: bool = False

    @dataclass
    class RichDecision:
        status: str
        answer: dict
        cache_hit: bool = True
        call_id: str = "call-123"
        input_sha256: str = "deadbeef" * 8
        latency_ms: float = 42.5
        cost_usd_est: float = 0.0012

    answer_env = {
        "answers": {
            "category": {"choice": "benchmark"},
            "relevance_score": {"score": 0.9},
        }
    }
    capsule = {
        "url": "https://example.com/bench",
        "title": "Bench",
        "text": "Latency benchmark evidence.",
    }

    # Synthesized fallback when JevDecision lacks receipt attributes
    min_res = cul_jev_parser.classify_capsule(
        capsule,
        "latency",
        live=True,
        parent_event_id="evt-parent-1",
        jev_fn=lambda _p, _q: MinimalDecision(status="ok", answer=answer_env),
    )
    r_min = min_res["jev_receipt"]
    assert isinstance(r_min, dict)
    assert isinstance(r_min["call_id"], str) and len(r_min["call_id"]) > 0
    assert r_min["modality"] == "text"
    assert isinstance(r_min["input_sha256"], str) and len(r_min["input_sha256"]) == 64
    assert r_min["latency_ms"] == 0.0
    assert r_min["cost_usd_est"] == 0.0
    assert r_min["parent_event_id"] == "evt-parent-1"

    # Real attributes when JevDecision provides them
    rich_res = cul_jev_parser.parse_capsules(
        [capsule],
        "latency",
        live=True,
        parent_event_id="evt-parent-2",
        jev_fn=lambda _p, _q: RichDecision(status="ok", answer=answer_env),
    )
    assert rich_res["jev_mode"] == "live"
    assert rich_res["cache_hit"] is True
    assert rich_res["jev_receipt_count"] == 1
    r_rich = rich_res["jev_receipts"][0]
    assert r_rich == {
        "call_id": "call-123",
        "modality": "text",
        "input_sha256": "deadbeef" * 8,
        "latency_ms": 42.5,
        "cost_usd_est": 0.0012,
        "parent_event_id": "evt-parent-2",
    }
    assert rich_res["evidence"][0]["jev_receipt"] == r_rich

    # Offline fallback emits None receipt and zero receipt count
    off_res = cul_jev_parser.parse_capsules([capsule], "latency", live=False)
    assert off_res["jev_mode"] == "fallback"
    assert off_res["jev_receipts"] == []
    assert off_res["jev_receipt_count"] == 0
    assert off_res["evidence"][0]["jev_receipt"] is None


def test_batch_jev_mode_live_partial_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    capsules = [
        {"url": "https://example.com/1", "title": "A", "text": "alpha benchmark"},
        {"url": "https://example.com/2", "title": "B", "text": "beta benchmark"},
    ]
    results = [
        {
            "url": "https://example.com/1",
            "title": "A",
            "category": "benchmark",
            "score": 0.9,
            "snippet": "alpha benchmark",
            "raw_chars": 15,
            "capsule_chars": 15,
            "jev_mode": "live",
            "cache_hit": False,
            "jev_receipt": {
                "call_id": "c1",
                "modality": "text",
                "input_sha256": "a" * 64,
                "latency_ms": 1.0,
                "cost_usd_est": 0.0,
                "parent_event_id": None,
            },
        },
        {
            "url": "https://example.com/2",
            "title": "B",
            "category": "benchmark",
            "score": 0.8,
            "snippet": "beta benchmark",
            "raw_chars": 14,
            "capsule_chars": 14,
            "jev_mode": "fallback",
            "cache_hit": False,
            "jev_receipt": None,
        },
    ]
    it = iter(results)
    monkeypatch.setattr(cul_jev_parser, "classify_capsule", lambda *a, **kw: next(it))
    partial = cul_jev_parser.parse_capsules(capsules, "benchmark", live=True)
    assert partial["jev_mode"] == "partial"
    assert partial["jev_receipt_count"] == 1


def test_ask_pack_signature_compatibility(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    captured_old: list[dict] = []
    captured_new: list[dict] = []

    class OldAdapter:
        @staticmethod
        def ask_pack(state, questions, *, caller_scope=None):
            captured_old.append({"state": state, "questions": questions, "caller_scope": caller_scope})
            return SimpleNamespace(
                status="ok",
                cache_hit=False,
                answer={
                    "answers": {
                        "category": {"choice": "relevant"},
                        "relevance_score": {"score": 0.8},
                    }
                },
            )

    class NewAdapter:
        @staticmethod
        def ask_pack(state, questions, *, caller_scope=None, parent_event_id=None):
            captured_new.append(
                {
                    "state": state,
                    "questions": questions,
                    "caller_scope": caller_scope,
                    "parent_event_id": parent_event_id,
                }
            )
            return SimpleNamespace(
                status="ok",
                cache_hit=True,
                answer={
                    "answers": {
                        "category": {"choice": "benchmark"},
                        "relevance_score": {"score": 0.95},
                    }
                },
            )

    capsule = {"url": "https://example.com/sig", "title": "Sig", "text": "Testing signature compat."}

    monkeypatch.setattr(cul_jev_parser.jev_gates, "jev_adapter", OldAdapter, raising=False)
    res_old = cul_jev_parser.classify_capsule(
        capsule,
        "compat",
        live=True,
        parent_event_id="evt-old",
    )
    assert res_old["jev_mode"] == "live"
    assert len(captured_old) == 1
    assert captured_old[0]["caller_scope"] == "cul.jev_parser"
    assert res_old["jev_receipt"]["parent_event_id"] == "evt-old"

    monkeypatch.setattr(cul_jev_parser.jev_gates, "jev_adapter", NewAdapter, raising=False)
    res_new = cul_jev_parser.classify_capsule(
        capsule,
        "compat",
        live=True,
        parent_event_id="evt-new",
    )
    assert res_new["jev_mode"] == "live"
    assert res_new["cache_hit"] is True
    assert len(captured_new) == 1
    assert captured_new[0]["caller_scope"] == "cul.jev_parser"
    assert captured_new[0]["parent_event_id"] == "evt-new"


def test_cli_live_fails_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    input_file = tmp_path / "capsules.json"
    input_file.write_text(
        json.dumps([{"url": "https://example.com", "title": "T", "text": "alpha beta"}]),
        encoding="utf-8",
    )

    def broken_parse(*args, **kwargs):
        assert kwargs.get("parent_event_id") == "evt-cli-1"
        raise RuntimeError("adapter offline")

    monkeypatch.setattr(cul_jev_parser, "parse_capsules", broken_parse)
    rc = cul_jev_parser.main(
        ["--query", "alpha", "--input", str(input_file), "--live", "--parent-event-id", "evt-cli-1"]
    )
    assert rc == 2
    err_out = json.loads(capsys.readouterr().out)
    assert err_out == {
        "status": "error",
        "error": "adapter offline",
        "jev_mode": "error",
    }
