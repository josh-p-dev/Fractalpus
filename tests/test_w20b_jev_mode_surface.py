"""Unit tests verifying additive jev_mode and cache_hit telemetry fields."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import cul_jev_parser, cul_web_rag


def _fake_jev_live(payload, questions):
    return {
        "answers": {
            "category": {"choice": "relevant"},
            "relevance_score": {"score": 0.9},
        }
    }


def test_classify_capsule_offline_surfaces_jev_mode_and_cache_hit() -> None:
    res = cul_jev_parser.classify_capsule(
        {"url": "https://example.com/a", "title": "Bench", "text": "latency speedup eval"},
        "latency speedup",
        live=False,
    )
    assert res["jev_mode"] == "fallback"
    assert res["cache_hit"] is False


def test_classify_capsule_live_surfaces_jev_mode_and_cache_hit() -> None:
    res = cul_jev_parser.classify_capsule(
        {"url": "https://example.com/b", "title": "Doc", "text": "relevant evidence"},
        "relevant evidence",
        live=True,
        jev_fn=_fake_jev_live,
    )
    assert res["jev_mode"] == "live"
    assert res["cache_hit"] is False


def test_parse_capsules_surfaces_top_level_and_evidence_telemetry() -> None:
    capsules = [
        {"url": "https://example.com/1", "title": "Latency", "text": "latency p95 benchmark"},
        {"url": "https://example.com/2", "title": "Cookies", "text": "accept cookies privacy policy"},
    ]
    parsed = cul_jev_parser.parse_capsules(capsules, "latency benchmark", live=False)
    assert parsed["jev_mode"] == "fallback"
    assert parsed["cache_hit"] is False
    assert parsed["evidence"]
    for item in parsed["evidence"]:
        assert item["jev_mode"] == "fallback"
        assert item["cache_hit"] is False


def test_parse_capsules_live_sets_jev_mode_live() -> None:
    capsules = [
        {"url": "https://example.com/1", "title": "Doc", "text": "substantive evidence"},
    ]
    parsed = cul_jev_parser.parse_capsules(
        capsules,
        "substantive evidence",
        live=True,
        jev_fn=_fake_jev_live,
    )
    assert parsed["jev_mode"] == "live"
    assert parsed["cache_hit"] is False
    assert parsed["evidence"][0]["jev_mode"] == "live"
    assert parsed["evidence"][0]["cache_hit"] is False


def test_run_web_rag_surfaces_jev_mode_and_cache_hit_and_markdown() -> None:
    res = cul_web_rag.run_web_rag(
        "benchmark latency",
        urls=["https://example.com/doc"],
        scout_mode="mock",
        jev_live=False,
    )
    assert res["jev_mode"] == "fallback"
    assert res["cache_hit"] is False
    assert "**jev_mode:** `fallback`" in res["markdown"]
    assert "**cache_hit:** `false`" in res["markdown"]
    for key in (
        "tool",
        "query",
        "honesty_label",
        "scout_mode",
        "raw_chars",
        "capsule_chars",
        "reduction_pct",
        "total_capsules",
        "kept_count",
        "filtered_count",
        "urls_requested",
        "urls_succeeded",
        "urls_failed",
        "evidence",
        "markdown",
    ):
        assert key in res
