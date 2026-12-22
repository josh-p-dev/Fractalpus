"""Real-browser CDP Chromium vertical-slice tests for visual_hunt."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.cul.cdp_channel import find_chromium_executable, has_websockets
from fractalpus.cul.visual_hunt import (
    capture_rendered_page_cdp,
    probe_rendered_browser,
    run_visual_hunt,
)

pytestmark = pytest.mark.skipif(
    not find_chromium_executable() or not has_websockets(),
    reason="Chromium or websockets not available",
)


def test_probe_rendered_browser_detects_cdp_chromium() -> None:
    ok, backend = probe_rendered_browser()
    assert ok is True
    assert backend == "cdp_chromium"


def test_capture_rendered_page_cdp_returns_valid_png() -> None:
    html = "<!doctype html><html><body><button id='ok'>OK</button></body></html>"
    result = capture_rendered_page_cdp(html)
    assert result["backend"] == "cdp_chromium"
    assert isinstance(result["png_bytes"], bytes)
    assert result["png_bytes"].startswith(b"\x89PNG")
    assert len(result["visibility"]) >= 1


def test_cdp_hidden_ancestor_counterexample(tmp_path: Path) -> None:
    html = (
        "<!doctype html><html><body>"
        '<section style="display:none"><button id="radar">Merge Radar</button></section>'
        "</body></html>"
    )
    cap = capture_rendered_page_cdp(html, selector="#radar")
    assert cap["png_bytes"].startswith(b"\x89PNG")
    assert len(cap["visibility"]) == 1
    assert cap["visibility"][0]["visible"] is False

    receipt = run_visual_hunt(
        source_html=html,
        out_dir=tmp_path / "hidden_ancestor",
        require_rendered_browser=True,
    )
    assert receipt.verdict == "FAIL"
    assert receipt.is_rendered_browser is True
    assert receipt.render_mode == "rendered_browser"
    assert receipt.rendered_browser_status == "captured"


def test_cdp_duplicate_display_override_counterexample(tmp_path: Path) -> None:
    html = (
        "<!doctype html><html><body>"
        '<button id="radar" style="display:none;display:block">Merge Radar</button>'
        "</body></html>"
    )
    cap = capture_rendered_page_cdp(html, selector="#radar")
    assert cap["png_bytes"].startswith(b"\x89PNG")
    assert len(cap["visibility"]) == 1
    assert cap["visibility"][0]["visible"] is True

    receipt = run_visual_hunt(
        source_html=html,
        out_dir=tmp_path / "display_override",
        require_rendered_browser=True,
    )
    assert receipt.verdict == "PASS"
    assert receipt.is_rendered_browser is True
    assert receipt.render_mode == "rendered_browser"
    assert receipt.rendered_browser_status == "captured"
