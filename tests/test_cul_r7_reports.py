"""Pure-unit tests for scripts/cul_r7_reports.py (v3.0.0 R7 Dad-Proof reports)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "scripts" / "cul_r7_reports.py"


def _load_module():
    key = "cul_r7_reports_under_test"
    existing = sys.modules.get(key)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(key, MODULE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


r7 = _load_module()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sample_receipt(screenshot_sha: str | None = "b" * 64) -> dict[str, object]:
    return {
        "call_id": "jev-call-42",
        "modality": "image",
        "input_sha256": "a" * 64,
        "latency_ms": 123.5,
        "cost_usd_est": 0.0025,
        "parent_event_id": "evt-parent-99",
        "screenshot_sha256": screenshot_sha,
        "confidence": 0.94,
        "timestamp_utc": "2026-12-24T20:00:00Z",
    }


def test_build_report_payload_schema_and_normalization():
    report = r7.build_report_payload(
        workflow="review-ux",
        title="Sample Report",
        summary="Everything looks solid.",
        highlights=["Fast load"],
        issues=["Plain string issue", {"title": "Contrast", "severity": "MEDIUM", "detail": "Low ratio", "fix_hint": "Darken text"}],
        sources=[{"title": "Docs", "url": "https://example.com/docs", "snippet": "Clear copy."}],
        receipts=[_sample_receipt()],
        metadata={"env": "test"},
    )
    assert report["schema_version"] == "fractalpus.cul.r7_report.v1"
    assert report["generated_utc"].endswith("Z")
    assert report["workflow"] == "review-ux"
    assert report["honesty_label"] == "unit_verified"
    assert report["issues"][0] == {
        "title": "Plain string issue",
        "severity": "info",
        "detail": "",
        "fix_hint": "",
    }
    assert report["issues"][1] == {
        "title": "Contrast",
        "severity": "medium",
        "detail": "Low ratio",
        "fix_hint": "Darken text",
    }
    assert report["receipts"][0]["call_id"] == "jev-call-42"
    assert report["receipts"][0]["screenshot_sha256"] == "b" * 64
    assert report["metadata"] == {"env": "test"}


def test_required_four_sections_in_html_and_markdown():
    report = r7.build_report_payload(
        workflow="digest",
        title="Quarterly Check",
        summary="Summary text.",
        highlights=["Highlight one"],
        issues=[{"title": "Minor spacing", "severity": "warning", "detail": "4px drift", "fix_hint": "Align grid"}],
        sources=[{"title": "Example", "url": "https://example.com"}],
        receipts=[_sample_receipt()],
    )
    md = r7.render_markdown_report(report)
    html_out = r7.render_html_report(report)

    for section in ("Summary", "What Looks Great", "Issues to Fix", "Sources & Proof"):
        assert f"## {section}" in md

    for section in ("Summary", "What Looks Great", "Issues to Fix", "Sources &amp; Proof"):
        assert f"<h2>{section}</h2>" in html_out


def test_xss_escaping_and_unsafe_scheme_blocking():
    payload_xss = '<script>alert("xss")</script>'
    attr_payload = '" onclick="alert(1)'
    report = r7.build_report_payload(
        workflow="digest",
        title=f"Title {payload_xss}",
        summary=f"Summary {payload_xss} {attr_payload}",
        highlights=[f"Highlight {payload_xss}"],
        issues=[{"title": f"Issue {payload_xss}", "severity": "error", "detail": attr_payload, "fix_hint": payload_xss}],
        sources=[
            {"title": "Bad JS Link", "url": "javascript:alert(1)"},
            {"title": "Bad Data Link", "url": "data:text/html,<script>alert(1)</script>"},
            {"title": "Bad File Link", "url": "file:///etc/passwd"},
            {"title": "Good Link", "url": "https://example.com/safe?a=1&b=2"},
        ],
        receipts=[_sample_receipt()],
    )
    html_out = r7.render_html_report(report)

    assert "<script>" not in html_out.lower()
    assert "</script>" not in html_out.lower()
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in html_out
    assert "&quot; onclick=&quot;alert(1)" in html_out
    assert 'href="javascript:' not in html_out.lower()
    assert 'href="data:' not in html_out.lower()
    assert 'href="file:' not in html_out.lower()
    assert 'href="https://example.com/safe?a=1&amp;b=2"' in html_out

    md = r7.render_markdown_report(report)
    assert "[Bad JS Link](javascript:" not in md
    assert "[Bad Data Link](data:" not in md
    assert "[Bad File Link](file:" not in md
    assert "[Good Link](https://example.com/safe?a=1&b=2)" in md


def test_html_has_zero_external_assets_or_scripts():
    report = r7.build_report_payload(
        workflow="review-ux",
        title="Offline Check",
        summary="No external assets.",
        highlights=["Clean CSS"],
        issues=[],
        sources=[{"title": "Citation", "url": "https://example.com/article"}],
        receipts=[_sample_receipt()],
    )
    html_out = r7.render_html_report(report)

    assert "<script" not in html_out.lower()
    assert "<link" not in html_out.lower()
    assert "<img" not in html_out.lower()
    assert "src=" not in html_out.lower()
    assert "@import" not in html_out.lower()
    style_match = re.search(r"<style>(.*?)</style>", html_out, flags=re.DOTALL | re.IGNORECASE)
    assert style_match is not None
    style_text = style_match.group(1)
    assert "url(" not in style_text.lower()
    assert "http://" not in style_text.lower()
    assert "https://" not in style_text.lower()


def test_all_receipt_fields_and_screenshot_sha256_rendered():
    receipt = _sample_receipt(screenshot_sha="c" * 64)
    report = r7.build_report_payload(
        workflow="check-frames",
        title="Proof Fields",
        summary="Verifies proof fields render.",
        highlights=[],
        issues=[],
        sources=[],
        receipts=[receipt],
    )
    md = r7.render_markdown_report(report)
    html_out = r7.render_html_report(report)

    for expected in (
        "call_id",
        "jev-call-42",
        "modality",
        "image",
        "input_sha256",
        "a" * 64,
        "latency_ms",
        "123.5",
        "cost_usd_est",
        "0.0025",
        "parent_event_id",
        "evt-parent-99",
        "screenshot_sha256",
        "c" * 64,
        "confidence",
        "0.94",
        "timestamp_utc",
        "2026-12-24T20:00:00Z",
    ):
        assert expected in md
        assert expected in html_out


def test_write_report_bundle_html_md_and_json(tmp_path: Path):
    report = r7.build_report_payload(
        workflow="digest",
        title="Bundle Test",
        summary="Check outputs.",
        highlights=["All formats"],
        issues=[],
        sources=[{"title": "Source", "url": "https://example.com"}],
        receipts=[_sample_receipt()],
    )

    html_out = tmp_path / "nested" / "report.html"
    written_html = r7.write_report_bundle(report, html_out)
    assert set(written_html.keys()) == {"html", "json"}
    assert Path(written_html["html"]).is_file()
    proof_path = Path(written_html["json"])
    assert proof_path.name == "report.proof.json"
    assert json.loads(proof_path.read_text(encoding="utf-8"))["schema_version"] == r7.SCHEMA_VERSION

    md_out = tmp_path / "report.md"
    written_md = r7.write_report_bundle(report, md_out)
    assert written_md == {"markdown": str(md_out)}
    assert "## Sources & Proof" in md_out.read_text(encoding="utf-8")

    markdown_out = tmp_path / "report.markdown"
    written_markdown = r7.write_report_bundle(report, markdown_out)
    assert written_markdown == {"markdown": str(markdown_out)}

    json_out = tmp_path / "report.json"
    written_json = r7.write_report_bundle(report, json_out)
    assert written_json == {"json": str(json_out)}
    assert json.loads(json_out.read_text(encoding="utf-8"))["title"] == "Bundle Test"

    with pytest.raises(ValueError, match="Unsupported report extension"):
        r7.write_report_bundle(report, tmp_path / "report.txt")


def test_build_review_ux_report_viewports_and_invalid_scheme():
    ok = r7.build_review_ux_report(
        "https://example.com/app",
        desktop=True,
        mobile=True,
        brief="Check nav bar",
        mode="mock",
    )
    assert ok["workflow"] == "review-ux"
    assert ok["honesty_label"] == "unit_verified"
    assert ok["issues"] == []
    vps = ok["metadata"]["viewports"]
    assert {"name": "desktop", "width": 1280, "height": 720} in vps
    assert {"name": "mobile", "width": 390, "height": 844} in vps
    assert len(ok["receipts"][0]["input_sha256"]) == 64

    bad = r7.build_review_ux_report("javascript:alert(1)", mode="mock")
    assert bad["honesty_label"] == "unit_verified"
    assert len(bad["issues"]) == 1
    assert bad["issues"][0]["severity"] == "error"
    assert bad["receipts"][0]["confidence"] == 0.0


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8080/admin",
        "http://localhost/health",
    ],
)
def test_build_review_ux_report_blocks_ssrf_in_mock_mode(blocked_url: str):
    rep = r7.build_review_ux_report(blocked_url, mode="mock")
    assert rep["workflow"] == "review-ux"
    assert rep["metadata"]["blocked_reason"] == "BLOCKED_SSRF"
    assert rep["metadata"]["safe_url"] is None
    assert rep["issues"][0]["severity"] == "error"
    assert "BLOCKED_SSRF" in rep["issues"][0]["title"]
    assert rep["receipts"][0]["confidence"] == 0.0


def test_build_check_frames_report_real_files_empty_and_missing(tmp_path: Path):
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    b_png = b"\x89PNG\r\n\x1a\nframe-one"
    b_jpg = b"\xff\xd8\xff\xe0frame-two"
    b_webp = b"RIFF0000WEBPframe-three"
    (frames_dir / "a.png").write_bytes(b_png)
    (frames_dir / "b.JPG").write_bytes(b_jpg)
    (frames_dir / "c.webp").write_bytes(b_webp)
    (frames_dir / "ignore.txt").write_text("not an image", encoding="utf-8")

    rep = r7.build_check_frames_report(frames_dir, brief="Verify frames", mode="mock")
    assert rep["workflow"] == "check-frames"
    assert rep["honesty_label"] == "unit_verified"
    assert rep["metadata"]["frame_count"] == 3
    assert rep["issues"] == []

    by_title = {s["title"]: s for s in rep["sources"]}
    assert by_title["a.png"]["screenshot_sha256"] == _sha256_bytes(b_png)
    assert by_title["a.png"]["size_bytes"] == len(b_png)
    assert by_title["b.JPG"]["screenshot_sha256"] == _sha256_bytes(b_jpg)
    assert by_title["c.webp"]["screenshot_sha256"] == _sha256_bytes(b_webp)
    assert "ignore.txt" not in by_title

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    empty_rep = r7.build_check_frames_report(empty_dir)
    assert empty_rep["metadata"]["frame_count"] == 0
    assert len(empty_rep["issues"]) == 1
    assert empty_rep["issues"][0]["severity"] == "warning"

    missing_rep = r7.build_check_frames_report(tmp_path / "does_not_exist")
    assert missing_rep["metadata"]["frame_count"] == 0
    assert len(missing_rep["issues"]) == 1
    assert missing_rep["issues"][0]["severity"] == "error"


def test_build_compare_report_local_files_and_urls(tmp_path: Path):
    data_same = b"identical-image-bytes"
    data_diff = b"different-image-bytes-v2"
    f1 = tmp_path / "a.png"
    f2 = tmp_path / "b.png"
    f3 = tmp_path / "c.png"
    f1.write_bytes(data_same)
    f2.write_bytes(data_same)
    f3.write_bytes(data_diff)

    same_rep = r7.build_compare_report(str(f1), str(f2), brief="Check parity")
    assert same_rep["metadata"]["comparison_status"] == "byte_identical"
    assert same_rep["issues"] == []
    assert same_rep["receipts"][0]["screenshot_sha256"] == _sha256_bytes(data_same)
    assert same_rep["receipts"][1]["input_sha256"] == _sha256_bytes(data_same)

    diff_rep = r7.build_compare_report(str(f1), str(f3))
    assert diff_rep["metadata"]["comparison_status"] == "different"
    assert any("differ" in i["title"].lower() for i in diff_rep["issues"])
    assert diff_rep["receipts"][0]["screenshot_sha256"] == _sha256_bytes(data_same)
    assert diff_rep["receipts"][1]["screenshot_sha256"] == _sha256_bytes(data_diff)

    url_rep = r7.build_compare_report("https://example.com/v1", "https://example.com/v2")
    assert url_rep["metadata"]["comparison_status"] == "url_targets_recorded"
    assert url_rep["receipts"][0]["screenshot_sha256"] is None
    assert len(url_rep["receipts"][0]["input_sha256"]) == 64

    missing_rep = r7.build_compare_report(str(tmp_path / "missing1.png"), str(f1))
    assert any(i["severity"] == "error" for i in missing_rep["issues"])


def test_build_digest_report_custom_runner_and_empty_urls():
    empty_rep = r7.build_digest_report("Empty Topic", [])
    assert empty_rep["workflow"] == "digest"
    assert empty_rep["honesty_label"] == "unit_verified"
    assert len(empty_rep["issues"]) == 1

    calls: list[dict[str, object]] = []

    def fake_runner(*, query: str, urls: list[str], max_concurrency: int, scout_mode: str, jev_live: bool):
        calls.append(
            {
                "query": query,
                "urls": urls,
                "max_concurrency": max_concurrency,
                "scout_mode": scout_mode,
                "jev_live": jev_live,
            }
        )
        return {
            "honesty_label": "live_verified",
            "summary": "Synthesized from 2 live sources.",
            "evidence": [
                {
                    "title": "Result 1",
                    "url": "https://example.com/1",
                    "snippet": "Snippet one.",
                    "screenshot_sha256": "d" * 64,
                    "jev_receipt": {
                        "call_id": "jev-live-1",
                        "modality": "text",
                        "input_sha256": "e" * 64,
                        "latency_ms": 42.0,
                        "cost_usd_est": 0.001,
                        "parent_event_id": "evt-1",
                        "confidence": 0.91,
                        "timestamp_utc": "2026-12-24T20:10:00Z",
                    },
                }
            ],
        }

    rep = r7.build_digest_report(
        "AI Safety",
        ["https://example.com/1", "https://example.com/2"],
        max_tabs=4,
        mode="auto",
        jev_live=True,
        web_rag_runner=fake_runner,
    )
    assert len(calls) == 1
    assert calls[0]["max_concurrency"] == 4
    assert calls[0]["jev_live"] is True
    assert rep["honesty_label"] == "live_verified"
    assert rep["summary"] == "Synthesized from 2 live sources."
    assert rep["sources"][0]["url"] == "https://example.com/1"
    assert rep["receipts"][0]["call_id"] == "jev-live-1"
    assert rep["receipts"][0]["screenshot_sha256"] == "d" * 64

    # Non-live runner response must NOT claim live_verified.
    def unit_runner(*, query: str, urls: list[str]):
        return {"honesty_label": "live_verified_scout_fallback_jev", "evidence": []}

    rep_fallback = r7.build_digest_report(
        "Fallback",
        ["https://example.com/1"],
        web_rag_runner=unit_runner,
    )
    assert rep_fallback["honesty_label"] == "unit_verified"
