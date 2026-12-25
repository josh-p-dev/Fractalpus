"""Comprehensive tests for Task A (#1626 run_cli_visual_qa) and Task B (#1635 VisualPrGate perf & parity)."""

from __future__ import annotations

import functools
import hashlib
import inspect
import json
import os
import re
import sys
import threading
import time
import types
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cul import visual_pr_gate
from fractalpus.cul.errors import BlockedOriginError, KillSwitchError
from fractalpus.cul.jev_vision_pyramid import (
    JevVisualPyramid,
    VisualMatch,
    VisualPyramidResult,
    encode_png_rgb,
    generate_overlapping_tiles,
)
from fractalpus.cul.visual_pr_gate import (
    VisualPrGate,
    VisualPrGateConfig,
    compute_image_diff_metrics,
    run_cli_visual_qa,
)

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _detect_playwright_chromium() -> bool:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

        with sync_playwright() as p:
            exe = p.chromium.executable_path
            return bool(exe and Path(exe).is_file())
    except Exception:
        return False


_HAS_PLAYWRIGHT = _detect_playwright_chromium()
_SKIP_NO_PLAYWRIGHT = pytest.mark.skipif(
    not _HAS_PLAYWRIGHT,
    reason="Playwright Chromium is not installed in this environment",
)

_INLINE_SVG_DATA_URI = (
    "data:image/svg+xml,"
    "%3Csvg xmlns='http://www.w3.org/2000/svg' width='64' height='64' viewBox='0 0 64 64'%3E"
    "%3Crect width='64' height='64' fill='%232563eb'/%3E"
    "%3Ccircle cx='32' cy='32' r='16' fill='%23ffffff'/%3E"
    "%3C/svg%3E"
)

_BROKEN_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Broken QA Fixture</title>
  <style>
    body { margin: 0; font-family: sans-serif; }
    .fixed-nav {
      position: fixed;
      top: 0;
      left: 0;
      right: 0;
      height: 120px;
      background: #111827;
      color: #ffffff;
      z-index: 100;
      opacity: 1;
    }
    #hidden-cta {
      position: fixed;
      top: 24px;
      left: 40px;
      width: 180px;
      height: 48px;
      z-index: 1;
    }
    .overflow-box {
      margin-top: 140px;
      width: 2400px;
      height: 60px;
      background: #ef4444;
    }
  </style>
</head>
<body>
  <nav class="fixed-nav">Opaque Navbar Covering CTA</nav>
  <button id="hidden-cta" type="button">Hidden CTA</button>
  <div class="overflow-box">Wide overflowing element</div>
  <img id="missing-img" src="does_not_exist_12345.png" alt="Broken asset" width="120" height="80">
</body>
</html>
"""

_CLEAN_HTML = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Clean QA Fixture</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; padding: 16px; font-family: sans-serif; background: #f8fafc; color: #0f172a; }}
    header {{ padding: 12px 16px; background: #1e293b; color: #ffffff; margin-bottom: 16px; }}
    main {{ max-width: 960px; }}
    button {{ padding: 10px 18px; margin-right: 12px; }}
    img {{ display: block; margin-top: 16px; }}
  </style>
</head>
<body>
  <header>
    <nav aria-label="Primary">
      <a href="#content">Skip to content</a>
    </nav>
  </header>
  <main id="content">
    <h1>Visual QA Clean Page</h1>
    <button id="primary-action" type="button">Continue</button>
    <img id="ok-img" src="{_INLINE_SVG_DATA_URI}" alt="Valid inline SVG" width="64" height="64">
  </main>
</body>
</html>
"""


def _make_rgb_canvas(width: int, height: int, bg: tuple[int, int, int]) -> bytearray:
    row = bytes(bg) * width
    return bytearray(row * height)


def _paint_rect(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    w: int,
    h: int,
    color: tuple[int, int, int],
) -> None:
    x0 = max(0, min(width, x))
    x1 = max(0, min(width, x + w))
    y0 = max(0, min(height, y))
    y1 = max(0, min(height, y + h))
    span_w = x1 - x0
    if span_w <= 0 or y1 <= y0:
        return
    row_bytes = bytes(color) * span_w
    stride = width * 3
    for py in range(y0, y1):
        start = py * stride + x0 * 3
        buf[start : start + span_w * 3] = row_bytes


def _disable_numpy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(visual_pr_gate, "_np", None)


def _disable_numpy_and_pillow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(visual_pr_gate, "_np", None)
    monkeypatch.setattr(visual_pr_gate, "_PILImage", None)
    if hasattr(visual_pr_gate, "_PILImageChops"):
        monkeypatch.setattr(visual_pr_gate, "_PILImageChops", None)
    if hasattr(visual_pr_gate, "_PILImageStat"):
        monkeypatch.setattr(visual_pr_gate, "_PILImageStat", None)


def _pick_disjoint_tile_centers(
    width: int,
    height: int,
    count: int,
    box_size: int = 80,
) -> list[tuple[int, int, int, int]]:
    """Return ``count`` rectangle specs centered inside distinct tiles."""
    tiles = generate_overlapping_tiles(width, height, overlap_ratio=0.20)
    assert len(tiles) >= count, f"Expected at least {count} tiles, got {len(tiles)}"

    chosen: list[tuple[int, int, int, int]] = []
    # Pick evenly spaced tile indices across the grid to hit distinct tiles.
    step = max(1, len(tiles) // count)
    indices = [min(len(tiles) - 1, i * step) for i in range(count)]
    # Ensure uniqueness if rounding collided.
    seen: set[int] = set()
    final_indices: list[int] = []
    for idx in indices:
        while idx in seen and idx + 1 < len(tiles):
            idx += 1
        seen.add(idx)
        final_indices.append(idx)

    for idx in final_indices:
        _tid, tx, ty, tw, th = tiles[idx]
        rw = min(box_size, max(8, tw // 2))
        rh = min(box_size, max(8, th // 2))
        rx = tx + (tw - rw) // 2
        ry = ty + (th - rh) // 2
        chosen.append((rx, ry, rw, rh))
    return chosen


def _start_loopback_server(serve_dir: Path) -> tuple[ThreadingHTTPServer, threading.Thread, int]:
    class _QuietHandler(SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    handler = functools.partial(_QuietHandler, directory=str(serve_dir))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, port


# ---------------------------------------------------------------------------
# Task A (#1626): run_cli_visual_qa contract, security, E2E & fallback
# ---------------------------------------------------------------------------


def test_run_cli_visual_qa_signature_and_export() -> None:
    assert "run_cli_visual_qa" in visual_pr_gate.__all__

    sig = inspect.signature(run_cli_visual_qa)
    expected_params = [
        "target",
        "out_path",
        "db_path",
        "trace_path",
        "cul_bin",
        "vision_mode",
        "kill_switch_path",
        "repo_root",
    ]
    assert list(sig.parameters.keys()) == expected_params
    for name, param in sig.parameters.items():
        assert param.kind is inspect.Parameter.KEYWORD_ONLY, (
            f"Parameter {name!r} must be keyword-only, got {param.kind}"
        )
    assert sig.parameters["vision_mode"].default == "jev-pyramid"


def test_run_cli_visual_qa_fail_closed_kill_switch_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = tmp_path / "clean.html"
    page.write_text(_CLEAN_HTML, encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_CUL_KILL_SWITCH", "1")

    with pytest.raises(KillSwitchError):
        run_cli_visual_qa(target=str(page), vision_mode="dom-only")


def test_run_cli_visual_qa_fail_closed_kill_switch_sentinel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    page = tmp_path / "clean.html"
    page.write_text(_CLEAN_HTML, encoding="utf-8")
    sentinel = tmp_path / "cul_kill_switch"
    sentinel.write_text("STOP", encoding="utf-8")

    with pytest.raises(KillSwitchError):
        run_cli_visual_qa(
            target=str(page),
            vision_mode="dom-only",
            kill_switch_path=sentinel,
        )


def test_run_cli_visual_qa_invalid_vision_mode_and_empty_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    page = tmp_path / "clean.html"
    page.write_text(_CLEAN_HTML, encoding="utf-8")

    with pytest.raises(ValueError):
        run_cli_visual_qa(target=str(page), vision_mode="invalid")

    with pytest.raises(ValueError):
        run_cli_visual_qa(target="   ", vision_mode="dom-only")


def test_run_cli_visual_qa_missing_local_file_and_file_uri(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    missing = tmp_path / "does_not_exist_vqa.html"

    with pytest.raises(FileNotFoundError):
        run_cli_visual_qa(target=str(missing), vision_mode="dom-only")

    with pytest.raises(FileNotFoundError):
        run_cli_visual_qa(target=missing.resolve().as_uri(), vision_mode="dom-only")


@pytest.mark.parametrize(
    "blocked_target",
    [
        "https://example.com",
        "http://0.0.0.0:8080",
        "http://169.254.169.254/latest/meta-data/",
        "ftp://localhost/a.html",
        "javascript:alert(1)",
        "data:text/html,<h1>hi</h1>",
    ],
)
def test_run_cli_visual_qa_blocks_external_and_disallowed_schemes(
    blocked_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)

    with pytest.raises(BlockedOriginError):
        run_cli_visual_qa(target=blocked_target, vision_mode="dom-only")


@_SKIP_NO_PLAYWRIGHT
def test_run_cli_visual_qa_playwright_detects_seeded_defects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    broken_html = tmp_path / "broken.html"
    broken_html.write_text(_BROKEN_HTML, encoding="utf-8")

    out_json = tmp_path / "receipts" / "broken_qa.json"
    db_file = tmp_path / "store" / "elements.db"
    trace_json = tmp_path / "traces" / "broken_trace.json"

    res = run_cli_visual_qa(
        target=str(broken_html),
        out_path=out_json,
        db_path=db_file,
        trace_path=trace_json,
        vision_mode="dom-only",
    )

    assert res["ok"] is False
    assert res["capture_backend"] == "playwright"
    assert res["elements_indexed"] >= 1
    assert res["vision_audit"]["skipped"] is True

    screenshot_path = Path(res["screenshot_path"])
    assert screenshot_path.is_file()
    raw_png = screenshot_path.read_bytes()
    assert raw_png.startswith(_PNG_MAGIC)
    assert isinstance(res["screenshot_sha256"], str)
    assert _SHA256_HEX_RE.match(res["screenshot_sha256"])
    assert res["screenshot_sha256"] == hashlib.sha256(raw_png).hexdigest()

    assert out_json.is_file()
    assert trace_json.is_file()
    parsed_out = json.loads(out_json.read_text(encoding="utf-8"))
    parsed_trace = json.loads(trace_json.read_text(encoding="utf-8"))
    assert isinstance(parsed_out, dict)
    assert isinstance(parsed_trace, (dict, list))
    assert parsed_out["ok"] is False

    defect_kinds = {d["kind"] for d in res["defects"]}
    assert {"horizontal_overflow", "element_occlusion", "broken_image"}.issubset(defect_kinds)


@_SKIP_NO_PLAYWRIGHT
def test_run_cli_visual_qa_playwright_clean_page_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    clean_html = tmp_path / "clean.html"
    clean_html.write_text(_CLEAN_HTML, encoding="utf-8")

    out_json = tmp_path / "clean_qa.json"
    db_file = tmp_path / "clean_elements.db"
    trace_json = tmp_path / "clean_trace.json"

    res = run_cli_visual_qa(
        target=str(clean_html),
        out_path=out_json,
        db_path=db_file,
        trace_path=trace_json,
        vision_mode="dom-only",
    )

    assert res["ok"] is True
    assert res["capture_backend"] == "playwright"
    assert res["defects"] == []
    assert res["elements_indexed"] >= 1
    assert 0.0 <= res["zero_dollar_local_resolution_rate"] <= 1.0
    assert res["vision_audit"]["skipped"] is True


@_SKIP_NO_PLAYWRIGHT
def test_run_cli_visual_qa_file_uri_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    clean_html = tmp_path / "uri_clean.html"
    clean_html.write_text(_CLEAN_HTML, encoding="utf-8")

    res = run_cli_visual_qa(
        target=clean_html.resolve().as_uri(),
        out_path=tmp_path / "uri_qa.json",
        vision_mode="dom-only",
    )

    assert res["ok"] is True
    assert res["capture_backend"] == "playwright"
    assert res["elements_indexed"] >= 1


@_SKIP_NO_PLAYWRIGHT
def test_run_cli_visual_qa_jev_pyramid_offline_degrades_gracefully(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    broken_html = tmp_path / "broken_jev.html"
    broken_html.write_text(_BROKEN_HTML, encoding="utf-8")

    def _offline_inspect(self: Any, *args: Any, **kwargs: Any) -> VisualPyramidResult:
        raise RuntimeError("offline: no Jev API key configured")

    monkeypatch.setattr(JevVisualPyramid, "inspect_visual_defects", _offline_inspect)

    res = run_cli_visual_qa(
        target=str(broken_html),
        out_path=tmp_path / "jev_offline.json",
        trace_path=tmp_path / "jev_offline_trace.json",
        vision_mode="jev-pyramid",
        repo_root=tmp_path,
    )

    assert res["ok"] is False
    assert res["vision_audit"]["mode"] == "jev-pyramid"
    assert res["vision_audit"]["skipped"] is False
    defect_kinds = {d["kind"] for d in res["defects"]}
    assert {"horizontal_overflow", "element_occlusion", "broken_image"}.issubset(defect_kinds)


@_SKIP_NO_PLAYWRIGHT
def test_run_cli_visual_qa_jev_pyramid_appends_vision_defects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    clean_html = tmp_path / "clean_jev.html"
    clean_html.write_text(_CLEAN_HTML, encoding="utf-8")

    def _mock_inspect(self: Any, *args: Any, **kwargs: Any) -> VisualPyramidResult:
        return VisualPyramidResult(
            matches=[
                VisualMatch(
                    query="visual defect",
                    bbox_px=(10, 20, 120, 40),
                    bbox_norm=(0.01, 0.03, 0.09, 0.06),
                    confidence=0.92,
                    noul=0.91,
                    tile_id="r0c0",
                    severity="error",
                    label="contrast_defect",
                )
            ],
            abstained=False,
            abstain_reason=None,
            tiles_total=4,
            tiles_pruned=2,
            prune_ratio=0.5,
            requests_made=1,
            latency_ms=12.0,
            estimated_cost_usd=0.001,
            answered_model="mock-jev",
            cache_written=False,
        )

    monkeypatch.setattr(JevVisualPyramid, "inspect_visual_defects", _mock_inspect)

    res = run_cli_visual_qa(
        target=str(clean_html),
        out_path=tmp_path / "jev_match.json",
        vision_mode="jev-pyramid",
        repo_root=tmp_path,
    )

    assert res["vision_audit"]["mode"] == "jev-pyramid"
    assert res["vision_audit"]["skipped"] is False
    assert res["vision_audit"]["defects_found"] == 1
    vision_defects = [d for d in res["defects"] if d.get("source") == "jev_vision"]
    assert len(vision_defects) == 1
    assert res["ok"] is False


@_SKIP_NO_PLAYWRIGHT
def test_run_cli_visual_qa_loopback_http_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    serve_dir = tmp_path / "www"
    serve_dir.mkdir()
    (serve_dir / "index.html").write_text(_CLEAN_HTML, encoding="utf-8")

    server, thread, port = _start_loopback_server(serve_dir)
    try:
        res = run_cli_visual_qa(
            target=f"http://127.0.0.1:{port}/index.html",
            out_path=tmp_path / "http_qa.json",
            trace_path=tmp_path / "http_trace.json",
            vision_mode="dom-only",
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert res["ok"] is True
    assert res["capture_backend"] == "playwright"
    assert res["defects"] == []
    assert res["elements_indexed"] >= 1


def test_run_cli_visual_qa_static_html_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)

    fallback_html = tmp_path / "fallback.html"
    fallback_html.write_text(
        """<!DOCTYPE html>
        <html>
        <body>
          <main>
            <h1>Fallback Page</h1>
            <a href="/home">Home</a>
            <button id="go">Go</button>
            <img src="missing_local_999.png" alt="Missing">
          </main>
        </body>
        </html>""",
        encoding="utf-8",
    )

    res = run_cli_visual_qa(
        target=str(fallback_html),
        out_path=tmp_path / "fallback_qa.json",
        db_path=tmp_path / "fallback.db",
        trace_path=tmp_path / "fallback_trace.json",
        vision_mode="dom-only",
    )

    assert res["capture_backend"] == "static_html_fallback"
    assert res["screenshot_path"] is None
    assert res["screenshot_sha256"] is None
    assert res["elements_indexed"] >= 1
    assert res["ok"] is False
    defect_kinds = {d["kind"] for d in res["defects"]}
    assert "broken_image" in defect_kinds


def test_run_cli_visual_qa_unreachable_loopback_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)

    res = run_cli_visual_qa(
        target="http://127.0.0.1:1/unreachable.html",
        vision_mode="dom-only",
        repo_root=tmp_path,
    )

    assert res["ok"] is False
    assert res["zero_dollar_local_resolution_rate"] == 0.0
    assert any(
        d["kind"] == "capture_error" and d["severity"] == "error"
        for d in res["defects"]
    )
    assert any(
        a["name"] == "capture_succeeded" and a["passed"] is False
        for a in res["assertions"]
    )


def test_run_cli_visual_qa_playwright_redirect_blocks_non_loopback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    closed = {"count": 0}

    class _FakePage:
        url = "https://example.com/evil"

        def goto(self, url: str, wait_until: str = "load", timeout: int = 15000) -> None:
            return None

        def wait_for_timeout(self, ms: int) -> None:
            return None

        def screenshot(self, path: str, full_page: bool = False) -> None:
            raise AssertionError("screenshot must not run after blocked redirect")

        def evaluate(self, script: str) -> Any:
            raise AssertionError("evaluate must not run after blocked redirect")

    class _FakeContext:
        def new_page(self) -> _FakePage:
            return _FakePage()

    class _FakeBrowser:
        def new_context(self, **kwargs: Any) -> _FakeContext:
            return _FakeContext()

        def close(self) -> None:
            closed["count"] += 1

    class _FakeChromium:
        def launch(self, headless: bool = True) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePlaywright:
        chromium = _FakeChromium()

    class _FakeSyncPlaywrightCM:
        def __enter__(self) -> _FakePlaywright:
            return _FakePlaywright()

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return False

    fake_sync_api = types.ModuleType("playwright.sync_api")
    fake_sync_api.sync_playwright = lambda: _FakeSyncPlaywrightCM()
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)

    with pytest.raises(BlockedOriginError) as exc_info:
        run_cli_visual_qa(
            target="http://127.0.0.1:8765/start.html",
            out_path=tmp_path / "redirect.json",
            vision_mode="dom-only",
            repo_root=tmp_path,
        )

    assert "https://example.com/evil" in str(exc_info.value)
    assert closed["count"] == 1


# ---------------------------------------------------------------------------
# Task B (#1635): VisualPrGate performance & mathematical parity
# ---------------------------------------------------------------------------


def test_visual_pr_gate_helpers_remain_importable() -> None:
    assert callable(visual_pr_gate._extract_tile_luma)
    assert callable(visual_pr_gate._compute_tile_metrics)
    assert callable(visual_pr_gate._estimate_roi_shift)


def test_visual_pr_gate_1280x720_sha256_fast_path() -> None:
    w, h = 1280, 720
    canvas = _make_rgb_canvas(w, h, (24, 30, 44))
    _paint_rect(canvas, w, h, 80, 80, 220, 120, (56, 189, 248))
    base_png = encode_png_rgb(w, h, bytes(canvas))

    gate = VisualPrGate()
    t0 = time.perf_counter()
    receipt = gate.verify_pair(base_png, base_png, target_label="identical_1280x720")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert receipt.verdict == "PASS"
    assert receipt.prune_ratio == 1.0
    assert receipt.mutated_tiles == []
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert elapsed_ms < 150.0, f"Exact SHA-256 fast path too slow: {elapsed_ms:.1f}ms"

    metrics = compute_image_diff_metrics(base_png, base_png)
    assert metrics["short_circuited"] is True
    assert metrics["short_circuit_reason"] == "exact_sha256_match"
    assert metrics["mutated_tiles_count"] == 0


def test_visual_pr_gate_1280x720_one_tile_mutated_perf() -> None:
    w, h = 1280, 720
    base = _make_rgb_canvas(w, h, (24, 30, 44))
    cand = bytearray(base)
    rx, ry, rw, rh = _pick_disjoint_tile_centers(w, h, 1, box_size=140)[0]
    _paint_rect(cand, w, h, rx, ry, rw, rh, (248, 60, 60))

    base_png = encode_png_rgb(w, h, bytes(base))
    cand_png = encode_png_rgb(w, h, bytes(cand))

    gate = VisualPrGate()
    t0 = time.perf_counter()
    receipt = gate.verify_pair(base_png, cand_png, target_label="one_tile_1280x720")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert receipt.verdict in ("FAIL", "WARN")
    assert len(receipt.mutated_tiles) >= 1
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        if visual_pr_gate._np is not None or visual_pr_gate._PILImage is not None:
            assert elapsed_ms < 500.0, f"1-tile mutated 1280x720 too slow: {elapsed_ms:.1f}ms"


def test_visual_pr_gate_1280x720_six_tiles_mutated_perf() -> None:
    w, h = 1280, 720
    base = _make_rgb_canvas(w, h, (24, 30, 44))
    cand = bytearray(base)
    for rx, ry, rw, rh in _pick_disjoint_tile_centers(w, h, 6, box_size=120):
        _paint_rect(cand, w, h, rx, ry, rw, rh, (250, 204, 21))

    base_png = encode_png_rgb(w, h, bytes(base))
    cand_png = encode_png_rgb(w, h, bytes(cand))

    gate = VisualPrGate()
    t0 = time.perf_counter()
    receipt = gate.verify_pair(base_png, cand_png, target_label="six_tile_1280x720")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert receipt.verdict in ("FAIL", "WARN")
    assert len(receipt.mutated_tiles) >= 6
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        if visual_pr_gate._np is not None or visual_pr_gate._PILImage is not None:
            assert elapsed_ms < 500.0, f"6-tile mutated 1280x720 too slow: {elapsed_ms:.1f}ms"


def test_visual_pr_gate_numpy_pillow_stdlib_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("numpy")
    pytest.importorskip("PIL")
    assert visual_pr_gate._np is not None, "Expected NumPy to be installed for parity check"
    assert visual_pr_gate._PILImage is not None, "Expected Pillow to be installed for parity check"

    w, h = 64, 64
    base = _make_rgb_canvas(w, h, (20, 24, 32))
    cand = _make_rgb_canvas(w, h, (20, 24, 32))
    _paint_rect(base, w, h, 14, 14, 14, 14, (240, 220, 80))
    _paint_rect(cand, w, h, 16, 15, 14, 14, (240, 220, 80))  # shifted (+2, +1)

    base_png = encode_png_rgb(w, h, bytes(base))
    cand_png = encode_png_rgb(w, h, bytes(cand))
    cfg = VisualPrGateConfig(tile_grid=(2, 2), overlap_ratio=0.20, roi_shift_tolerance_px=4)

    # 1. NumPy path
    r_np = VisualPrGate(cfg).verify_pair(base_png, cand_png, target_label="parity_np")
    m_np = compute_image_diff_metrics(
        base_png,
        cand_png,
        tile_grid=(2, 2),
        overlap_ratio=0.20,
        dhash_max_hamming=-1,
    )

    # 2. Pillow-only fallback
    _disable_numpy(monkeypatch)
    assert visual_pr_gate._np is None
    assert visual_pr_gate._PILImage is not None
    r_pil = VisualPrGate(cfg).verify_pair(base_png, cand_png, target_label="parity_pil")
    m_pil = compute_image_diff_metrics(
        base_png,
        cand_png,
        tile_grid=(2, 2),
        overlap_ratio=0.20,
        dhash_max_hamming=-1,
    )

    # 3. Pure-stdlib fallback
    _disable_numpy_and_pillow(monkeypatch)
    assert visual_pr_gate._np is None
    assert visual_pr_gate._PILImage is None
    r_std = VisualPrGate(cfg).verify_pair(base_png, cand_png, target_label="parity_std")
    m_std = compute_image_diff_metrics(
        base_png,
        cand_png,
        tile_grid=(2, 2),
        overlap_ratio=0.20,
        dhash_max_hamming=-1,
    )

    # Verdict, mutated tile count, and ROI shift must match identically across all 3 paths.
    assert r_np.verdict == r_pil.verdict == r_std.verdict
    assert len(r_np.mutated_tiles) == len(r_pil.mutated_tiles) == len(r_std.mutated_tiles)
    assert len(r_np.mutated_tiles) >= 1
    assert r_np.tier2_roi_shifts == r_pil.tier2_roi_shifts == r_std.tier2_roi_shifts
    assert any(shift == (2, 1) for shift in r_np.tier2_roi_shifts.values())

    for t_np, t_pil, t_std in zip(r_np.mutated_tiles, r_pil.mutated_tiles, r_std.mutated_tiles):
        assert t_np.tile_id == t_pil.tile_id == t_std.tile_id
        assert t_np.shift_px == t_pil.shift_px == t_std.shift_px
        # NumPy vs pure-stdlib: exact float math agreement.
        assert t_np.mean_abs_diff == pytest.approx(t_std.mean_abs_diff, abs=1e-4)
        assert t_np.ssim_proxy == pytest.approx(t_std.ssim_proxy, abs=1e-4)
        assert t_np.ncc_score == pytest.approx(t_std.ncc_score, abs=1e-4)
        # Pillow "L" 8-bit quantization tolerance.
        assert t_np.mean_abs_diff == pytest.approx(t_pil.mean_abs_diff, abs=0.02)
        assert t_np.ssim_proxy == pytest.approx(t_pil.ssim_proxy, abs=0.02)
        assert t_np.ncc_score == pytest.approx(t_pil.ncc_score, abs=0.02)

    assert m_np["mutated_tiles_count"] == m_pil["mutated_tiles_count"] == m_std["mutated_tiles_count"]
    assert m_np["mean_abs_diff"] == pytest.approx(m_std["mean_abs_diff"], abs=1e-4)
    assert m_np["min_ssim_proxy"] == pytest.approx(m_std["min_ssim_proxy"], abs=1e-4)
    assert m_np["min_ncc_score"] == pytest.approx(m_std["min_ncc_score"], abs=1e-4)
    assert m_np["mean_abs_diff"] == pytest.approx(m_pil["mean_abs_diff"], abs=0.02)
    assert m_np["min_ssim_proxy"] == pytest.approx(m_pil["min_ssim_proxy"], abs=0.02)
    assert m_np["min_ncc_score"] == pytest.approx(m_pil["min_ncc_score"], abs=0.02)


def test_visual_pr_gate_pillow_fallback_1280x720_speed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("PIL")
    assert visual_pr_gate._PILImage is not None
    w, h = 1280, 720
    base = _make_rgb_canvas(w, h, (24, 30, 44))
    cand = bytearray(base)
    for rx, ry, rw, rh in _pick_disjoint_tile_centers(w, h, 6, box_size=120):
        _paint_rect(cand, w, h, rx, ry, rw, rh, (244, 63, 94))

    base_png = encode_png_rgb(w, h, bytes(base))
    cand_png = encode_png_rgb(w, h, bytes(cand))

    _disable_numpy(monkeypatch)
    gate = VisualPrGate()
    t0 = time.perf_counter()
    receipt = gate.verify_pair(base_png, cand_png, target_label="pil_six_tile_1280x720")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert receipt.verdict in ("FAIL", "WARN")
    assert len(receipt.mutated_tiles) >= 6
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert elapsed_ms < 1500.0, f"Pillow-only 1280x720 6-tile fallback too slow: {elapsed_ms:.1f}ms"


def test_visual_pr_gate_thin_stroke_shift_no_aliasing() -> None:
    pytest.importorskip("numpy")
    pytest.importorskip("PIL")
    assert visual_pr_gate._np is not None, "Expected NumPy to be installed"
    assert visual_pr_gate._PILImage is not None, "Expected Pillow to be installed"

    w, h = 1280, 720
    base = _make_rgb_canvas(w, h, (0, 0, 0))
    cand = _make_rgb_canvas(w, h, (0, 0, 0))
    # 2px white horizontal stroke at y=101..102 (x=100..400), shifted (+2, +1)
    _paint_rect(base, w, h, 100, 101, 301, 2, (255, 255, 255))
    _paint_rect(cand, w, h, 102, 102, 301, 2, (255, 255, 255))

    base_bytes = bytes(base)
    cand_bytes = bytes(cand)
    la = visual_pr_gate._rgb_to_luma_np(base_bytes, w, h)
    lb = visual_pr_gate._rgb_to_luma_np(cand_bytes, w, h)
    ga = visual_pr_gate._rgb_to_luma_pil(base_bytes, w, h)
    gb = visual_pr_gate._rgb_to_luma_pil(cand_bytes, w, h)

    shift_np = visual_pr_gate._estimate_roi_shift_np(la, lb, 0, 0, 768, 288, 4)
    shift_pil = visual_pr_gate._estimate_roi_shift_pil(ga, gb, 0, 0, 768, 288, 4)

    assert shift_np == (2, 1)
    assert shift_pil == (2, 1)
