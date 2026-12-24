"""Real-browser CDP Chromium capture tests."""

from __future__ import annotations

import pytest

from fractalpus.cul.cdp_channel import (
    capture_rendered_page_cdp,
    find_chromium_executable,
    has_websockets,
    probe_rendered_browser,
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


def test_cdp_hidden_ancestor_counterexample() -> None:
    html = (
        "<!doctype html><html><body>"
        '<section style="display:none"><button id="radar">Merge Radar</button></section>'
        "</body></html>"
    )
    cap = capture_rendered_page_cdp(html, selector="#radar")
    assert cap["png_bytes"].startswith(b"\x89PNG")
    assert len(cap["visibility"]) == 1
    assert cap["visibility"][0]["visible"] is False


def test_cdp_duplicate_display_override_counterexample() -> None:
    html = (
        "<!doctype html><html><body>"
        '<button id="radar" style="display:none;display:block">Merge Radar</button>'
        "</body></html>"
    )
    cap = capture_rendered_page_cdp(html, selector="#radar")
    assert cap["png_bytes"].startswith(b"\x89PNG")
    assert len(cap["visibility"]) == 1
    assert cap["visibility"][0]["visible"] is True
