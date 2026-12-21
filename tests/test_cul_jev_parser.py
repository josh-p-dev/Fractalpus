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
    def broken_jev(_payload: dict, _questions: list[dict]) -> dict:
        raise RuntimeError("API unreachable")

    capsules = [
        {
            "url": "https://example.com/cve",
            "title": "Security Risk",
            "text": "Critical CVE vulnerability and regression risk in parser.",
        }
    ]
    result = cul_jev_parser.parse_capsules(
        capsules,
        "parser security",
        live=True,
        jev_fn=broken_jev,
    )
    assert result["jev_mode"] == "fallback"
    assert result["kept_count"] == 1
    assert result["evidence"][0]["category"] == "risk"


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
    """Regression test: JevDecision with status != 'ok' falls back cleanly."""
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

    item = cul_jev_parser.classify_capsule(
        capsule,
        "latency benchmark",
        live=True,
        jev_fn=jev_error_decision_fn,
    )
    assert item["jev_mode"] == "fallback"
    assert item["cache_hit"] is False
