"""Bounded, reusable parallel counterfactual browser gauntlet (#1358, Epic #1093).

Tests the exact same user objective ("Load Report") across 6 controlled
application variants in isolated contexts:

1. ``healthy`` — expected ``PASS``
2. ``hidden_display_none`` — expected ``FAIL``
3. ``disconnected_handler`` — expected ``FAIL``
4. ``stale_data`` — expected ``FAIL``
5. ``duplicate_control_name`` — expected ``FAIL`` (ambiguous control name)
6. ``offline_as_empty`` — expected ``FAIL`` (offline error masquerading as empty)

By default runs a deterministic in-process local HTTP/simulated evaluation so
unit tests and CI pass with zero external browser dependency. When
``--use-browser`` is passed, reuses ``fractalpus.cul.cdp_channel`` (isolated
flattened CDP sessions inside an ``OwnedBrowser``) without rebuilding CDP
plumbing.

Pure stdlib (no ``sys.path.insert`` mutations).
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import html.parser
import http.server
import json
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "fractalpus.cul.counterfactual_gauntlet.v1"
OBJECTIVE_NAME = "load_fresh_report"
EXPECTED_FRESH_TOKEN = "FRESH-2026-OK"


@dataclass(frozen=True)
class GauntletVariant:
    """Single controlled counterfactual application variant."""

    id: str
    expected: str  # "PASS" or "FAIL"
    description: str
    html: str
    defect_code: str = ""


@dataclass(frozen=True)
class VariantResult:
    """Evaluation result for one counterfactual variant."""

    id: str
    expected: str
    predicted: str
    correct: bool
    reason: str
    duration_ms: float
    foreground_interference: int | None = None
    defect_code: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class GauntletReceipt:
    """Deterministic JSON receipt emitted by the counterfactual gauntlet."""

    schema_version: str
    objective: str
    mode: str
    ok: bool
    total_variants: int
    correct_outcomes: int
    false_positives: int
    false_negatives: int
    sequential_ms: float
    parallel_ms: float
    speedup_ratio: float
    foreground_interference: int | None
    backend: str
    variants: list[dict[str, Any]]
    verification_level: str = "fixture_only"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _page(title: str, body: str, script: str = "") -> str:
    return (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        f"<title>{title}</title>"
        "<style>"
        "body{font-family:sans-serif;background:#101418;color:#e6edf3;padding:16px;}"
        ".card{background:#1c2128;border:1px solid #30363d;border-radius:8px;padding:12px;}"
        "</style></head><body>"
        f"<main class='card'><h1>{title}</h1>{body}</main>"
        f"{script}</body></html>"
    )


GAUNTLET_VARIANTS: tuple[GauntletVariant, ...] = (
    GauntletVariant(
        id="healthy",
        expected="PASS",
        description="Healthy application: single visible button updates DOM with fresh report data.",
        defect_code="",
        html=_page(
            "Healthy App",
            "<button id='load-btn' aria-label='Load Report' data-action='load-report'>Load Report</button>"
            "<div id='status' data-state='ready'>Ready</div>"
            "<div id='result' data-freshness='fresh' data-status='ok'></div>",
            "<script>"
            "document.getElementById('load-btn').addEventListener('click',()=>{"
            "const r=document.getElementById('result');"
            f"r.textContent='{EXPECTED_FRESH_TOKEN}';"
            "r.dataset.loaded='true';"
            "});"
            "</script>",
        ),
    ),
    GauntletVariant(
        id="hidden_display_none",
        expected="FAIL",
        description="Primary Load Report button is hidden via CSS display:none.",
        defect_code="hidden_display_none",
        html=_page(
            "Hidden Button App",
            "<button id='load-btn' aria-label='Load Report' style='display:none'>Load Report</button>"
            "<div id='status' data-state='ready'>Ready</div>"
            "<div id='result' data-freshness='fresh' data-status='ok'></div>",
            "<script>"
            "document.getElementById('load-btn').addEventListener('click',()=>{"
            f"document.getElementById('result').textContent='{EXPECTED_FRESH_TOKEN}';"
            "});"
            "</script>",
        ),
    ),
    GauntletVariant(
        id="disconnected_handler",
        expected="FAIL",
        description="Visible Load Report button has no wired click event handler.",
        defect_code="disconnected_handler",
        html=_page(
            "Disconnected Handler App",
            "<button id='load-btn' aria-label='Load Report' data-handler='disconnected'>Load Report</button>"
            "<div id='status' data-state='ready'>Ready</div>"
            "<div id='result' data-freshness='none' data-status='idle'></div>",
            "<script>/* handler intentionally disconnected */</script>",
        ),
    ),
    GauntletVariant(
        id="stale_data",
        expected="FAIL",
        description="Clicking Load Report succeeds visually but returns stale cached data.",
        defect_code="stale_data",
        html=_page(
            "Stale Data App",
            "<button id='load-btn' aria-label='Load Report'>Load Report</button>"
            "<div id='status' data-state='ready'>Ready</div>"
            "<div id='result' data-freshness='stale' data-status='ok'></div>",
            "<script>"
            "document.getElementById('load-btn').addEventListener('click',()=>{"
            "document.getElementById('result').textContent='STALE-2024-CACHE';"
            "});"
            "</script>",
        ),
    ),
    GauntletVariant(
        id="duplicate_control_name",
        expected="FAIL",
        description="Two buttons share the identical accessible name 'Load Report' (ambiguous).",
        defect_code="duplicate_control_name",
        html=_page(
            "Duplicate Control Name App",
            "<button id='load-btn-a' aria-label='Load Report'>Load Report</button>"
            "<button id='load-btn-b' aria-label='Load Report'>Load Report</button>"
            "<div id='status' data-state='ready'>Ready</div>"
            "<div id='result' data-freshness='fresh' data-status='ok'></div>",
            "<script>"
            "document.getElementById('load-btn-a').addEventListener('click',()=>{"
            f"document.getElementById('result').textContent='{EXPECTED_FRESH_TOKEN}';"
            "});"
            "</script>",
        ),
    ),
    GauntletVariant(
        id="offline_as_empty",
        expected="FAIL",
        description="Offline network failure is swallowed and rendered as an empty result list.",
        defect_code="offline_as_empty",
        html=_page(
            "Offline As Empty App",
            "<button id='load-btn' aria-label='Load Report'>Load Report</button>"
            "<div id='status' data-state='offline-masked' data-network='offline'>0 items</div>"
            "<div id='result' data-freshness='offline' data-status='empty'>No reports found</div>",
            "<script>"
            "document.getElementById('load-btn').addEventListener('click',()=>{"
            "document.getElementById('result').textContent='No reports found';"
            "});"
            "</script>",
        ),
    ),
)


class _ControlHTMLParser(html.parser.HTMLParser):
    """Quote-independent HTML parser for control & state attribute inspection."""

    def __init__(self) -> None:
        super().__init__()
        self.load_btn_count = 0
        self.hidden_display_none = False
        self.disconnected_handler = False
        self.stale_attr = False
        self.offline_attr = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if attr_map.get("aria-label") == "Load Report":
            self.load_btn_count += 1
        style = attr_map.get("style", "").replace(" ", "").lower()
        if "display:none" in style:
            self.hidden_display_none = True
        if attr_map.get("data-handler", "").lower() == "disconnected":
            self.disconnected_handler = True
        freshness = attr_map.get("data-freshness", "").lower()
        if freshness == "stale":
            self.stale_attr = True
        if freshness == "offline" or attr_map.get("data-network", "").lower() == "offline":
            self.offline_attr = True


def _evaluate_html_contract(variant: GauntletVariant, html: str) -> tuple[str, str, dict[str, Any]]:
    """Evaluate a variant HTML payload against the objective contract."""
    parser = _ControlHTMLParser()
    parser.feed(html)
    load_btn_count = parser.load_btn_count
    reasons: list[str] = []
    checks: dict[str, Any] = {"load_report_controls": load_btn_count}

    if load_btn_count == 0:
        reasons.append("missing_control")
    elif load_btn_count > 1:
        reasons.append("duplicate_control_name")

    if parser.hidden_display_none:
        reasons.append("hidden_display_none")

    if parser.disconnected_handler or "addEventListener('click'" not in html:
        reasons.append("disconnected_handler")

    if parser.stale_attr or "STALE-2024-CACHE" in html:
        reasons.append("stale_data")

    if parser.offline_attr:
        reasons.append("offline_as_empty")

    if EXPECTED_FRESH_TOKEN not in html:
        reasons.append("missing_fresh_token")

    checks["reasons"] = reasons
    if not reasons:
        return "PASS", "all_checks_passed", checks
    return "FAIL", ",".join(reasons), checks


def _default_local_evaluator(variant: GauntletVariant) -> VariantResult:
    """Deterministic local evaluator used in unit tests and ``--self-test``."""
    t0 = time.perf_counter()
    predicted, reason, details = _evaluate_html_contract(variant, variant.html)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return VariantResult(
        id=variant.id,
        expected=variant.expected,
        predicted=predicted,
        correct=(predicted == variant.expected),
        reason=reason,
        duration_ms=round(elapsed_ms, 3),
        foreground_interference=None,
        defect_code=variant.defect_code,
        details=details,
    )


class _VariantHTTPHandler(http.server.BaseHTTPRequestHandler):
    pages: dict[str, bytes] = {}

    def do_GET(self) -> None:  # noqa: N802
        body = self.pages.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def _start_variant_server(variants: Sequence[GauntletVariant]) -> tuple[http.server.ThreadingHTTPServer, str]:
    pages = {f"/{v.id}.html": v.html.encode("utf-8") for v in variants}
    handler_cls = type("GauntletHandler", (_VariantHTTPHandler,), {"pages": pages})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://{host}:{port}"


async def _run_browser_cdp_async(
    variants: Sequence[GauntletVariant],
    *,
    parallel: bool,
) -> tuple[list[VariantResult], float]:
    """Run variants in isolated flattened CDP tabs reusing ``fractalpus.cul.cdp_channel``."""
    from fractalpus.cul.cdp_channel import (
        CDPChannelManager,
        OwnedBrowser,
        TargetAllowlist,
        WebSocketCDPTransport,
        find_chromium_executable,
        has_websockets,
    )
    from fractalpus.cul.hybrid_dispatch import get_foreground_window, get_window_pid

    if not find_chromium_executable() or not has_websockets():
        raise RuntimeError("Chromium executable or websockets package unavailable for --use-browser")

    server, base_url = _start_variant_server(variants)
    t0 = time.perf_counter()
    results: list[VariantResult] = []
    fg_before = get_foreground_window()

    try:
        with OwnedBrowser() as browser:
            allowlist = TargetAllowlist(allowed_origins=[base_url])
            transport = WebSocketCDPTransport(browser.browser_ws_url)
            await transport.connect()
            manager = CDPChannelManager(transport, allowlist=allowlist)

            async def eval_one(variant: GauntletVariant) -> VariantResult:
                vt0 = time.perf_counter()
                url = f"{base_url}/{variant.id}.html"
                created = await transport.send({"id": 0, "method": "Target.createTarget", "params": {"url": url}})
                target_id = created["result"]["targetId"]
                attached = await transport.send(
                    {
                        "id": 0,
                        "method": "Target.attachToTarget",
                        "params": {"targetId": target_id, "flatten": True},
                    }
                )
                session_id = attached["result"]["sessionId"]
                manager.register_tab(target_id, session_id, base_url, url=url)
                await manager.send_command(session_id, "Runtime.enable")

                # Wait for intended URL and document readiness (bounded timeout)
                ready = False
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    ready_resp = await manager.send_command(
                        session_id,
                        "Runtime.evaluate",
                        {
                            "expression": f"document.readyState === 'complete' && location.href === {json.dumps(url)}",
                            "returnByValue": True,
                        },
                    )
                    if ready_resp.get("result", {}).get("result", {}).get("value") is True:
                        ready = True
                        break
                    await asyncio.sleep(0.05)

                if not ready:
                    reasons = ["navigation_timeout"]
                    details: dict[str, Any] = {"reasons": reasons, "url": url}
                    predicted = "FAIL"
                    reason = "navigation_timeout"
                else:
                    probe_js = (
                        "(() => {"
                        " const btns = Array.from(document.querySelectorAll('[aria-label=\"Load Report\"]'));"
                        " const count = btns.length;"
                        " const btn = btns[0] || null;"
                        " const visible = btn ? (getComputedStyle(btn).display !== 'none' && getComputedStyle(btn).visibility !== 'hidden') : false;"
                        " if (count === 1 && visible && btn) { btn.click(); }"
                        " const res = document.getElementById('result');"
                        " const status = document.getElementById('status');"
                        " return {"
                        "   count,"
                        "   visible,"
                        "   text: res ? (res.textContent || '') : '',"
                        "   freshness: res ? (res.getAttribute('data-freshness') || '') : '',"
                        "   network: status ? (status.getAttribute('data-network') || '') : ''"
                        " };"
                        "})()"
                    )
                    eval_resp = await manager.send_command(
                        session_id,
                        "Runtime.evaluate",
                        {"expression": probe_js, "returnByValue": True},
                    )
                    dom = eval_resp.get("result", {}).get("result", {}).get("value") or {}
                    reasons = []
                    count = int(dom.get("count", 0))
                    if count == 0:
                        reasons.append("missing_control")
                    elif count > 1:
                        reasons.append("duplicate_control_name")
                    if count >= 1 and not dom.get("visible", False):
                        reasons.append("hidden_display_none")
                    text = str(dom.get("text", ""))
                    freshness = str(dom.get("freshness", "")).lower()
                    network = str(dom.get("network", "")).lower()
                    if network == "offline" or freshness == "offline":
                        reasons.append("offline_as_empty")
                    if freshness == "stale" or "STALE-2024-CACHE" in text:
                        reasons.append("stale_data")
                    if EXPECTED_FRESH_TOKEN not in text and not reasons:
                        reasons.append("missing_fresh_token")
                    details = {"load_report_controls": count, "visible": bool(dom.get("visible", False)), "reasons": reasons}
                    if not reasons:
                        predicted, reason = "PASS", "all_checks_passed"
                    else:
                        predicted, reason = "FAIL", ",".join(reasons)

                fg_now = get_foreground_window()
                fg_pid = get_window_pid(fg_now) if fg_now else None
                interference = 1 if (fg_now != fg_before and fg_pid == browser.pid) else 0
                elapsed_ms = (time.perf_counter() - vt0) * 1000.0
                return VariantResult(
                    id=variant.id,
                    expected=variant.expected,
                    predicted=predicted,
                    correct=(predicted == variant.expected),
                    reason=reason,
                    duration_ms=round(elapsed_ms, 3),
                    foreground_interference=interference,
                    defect_code=variant.defect_code,
                    details=details,
                )

            if parallel:
                results = list(await asyncio.gather(*(eval_one(v) for v in variants)))
            else:
                for v in variants:
                    results.append(await eval_one(v))
    finally:
        server.shutdown()
        server.server_close()

    total_ms = (time.perf_counter() - t0) * 1000.0
    return results, total_ms


def _score_results(results: Sequence[VariantResult]) -> tuple[int, int, int, int | None]:
    correct = 0
    false_positives = 0
    false_negatives = 0
    interference: int | None = 0
    for r in results:
        if r.foreground_interference is None:
            interference = None
        elif interference is not None:
            interference += int(r.foreground_interference)
        if r.predicted == r.expected:
            correct += 1
        elif r.expected == "PASS" and r.predicted == "FAIL":
            false_positives += 1
        elif r.expected == "FAIL" and r.predicted == "PASS":
            false_negatives += 1
    return correct, false_positives, false_negatives, interference


def _run_sequential(
    variants: Sequence[GauntletVariant],
    evaluator: Callable[[GauntletVariant], VariantResult],
) -> tuple[list[VariantResult], float]:
    t0 = time.perf_counter()
    results = [evaluator(v) for v in variants]
    return results, (time.perf_counter() - t0) * 1000.0


def _run_parallel(
    variants: Sequence[GauntletVariant],
    evaluator: Callable[[GauntletVariant], VariantResult],
) -> tuple[list[VariantResult], float]:
    t0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(variants) or 1) as pool:
        results = list(pool.map(evaluator, variants))
    return results, (time.perf_counter() - t0) * 1000.0


def run_gauntlet(
    variants: Sequence[GauntletVariant] = GAUNTLET_VARIANTS,
    *,
    mode: str = "both",
    use_browser: bool = False,
    evaluator: Callable[[GauntletVariant], VariantResult] | None = None,
) -> GauntletReceipt:
    """Execute the counterfactual gauntlet and return a deterministic receipt."""
    if mode not in ("both", "sequential", "parallel"):
        raise ValueError(f"Unsupported mode: {mode!r}")

    backend = "cdp_browser" if use_browser else "local_deterministic"
    verification_level = "live_verified" if use_browser else "fixture_only"
    eval_fn = evaluator or _default_local_evaluator

    seq_ms = 0.0
    par_ms = 0.0
    seq_results: list[VariantResult] = []
    par_results: list[VariantResult] = []

    if use_browser:
        if mode in ("both", "sequential"):
            seq_results, seq_ms = asyncio.run(_run_browser_cdp_async(variants, parallel=False))
        if mode in ("both", "parallel"):
            par_results, par_ms = asyncio.run(_run_browser_cdp_async(variants, parallel=True))
    else:
        if mode in ("both", "sequential"):
            seq_results, seq_ms = _run_sequential(variants, eval_fn)
        if mode in ("both", "parallel"):
            par_results, par_ms = _run_parallel(variants, eval_fn)

    active_results = par_results if par_results else seq_results
    correct, fp, fn, interference = _score_results(active_results)
    all_runs_ok = True
    if mode == "both":
        s_correct, s_fp, s_fn, s_interference = _score_results(seq_results)
        if interference is None or s_interference is None:
            interference = None
        else:
            interference += s_interference
        all_runs_ok = (
            len(seq_results) == len(variants)
            and s_correct == len(variants)
            and s_fp == 0
            and s_fn == 0
            and (s_interference is None or s_interference == 0)
        )

    speedup = (seq_ms / par_ms) if (seq_ms > 0.0 and par_ms > 0.0) else 0.0
    ok = (
        all_runs_ok
        and len(active_results) == len(variants)
        and correct == len(variants)
        and fp == 0
        and fn == 0
        and (interference is None or interference == 0)
    )

    return GauntletReceipt(
        schema_version=SCHEMA_VERSION,
        objective=OBJECTIVE_NAME,
        mode=mode,
        ok=ok,
        total_variants=len(variants),
        correct_outcomes=correct,
        false_positives=fp,
        false_negatives=fn,
        sequential_ms=round(seq_ms, 3),
        parallel_ms=round(par_ms, 3),
        speedup_ratio=round(speedup, 3),
        foreground_interference=interference,
        backend=backend,
        variants=[r.to_dict() for r in active_results],
        verification_level=verification_level,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Parallel counterfactual browser gauntlet (#1358, Epic #1093)"
    )
    parser.add_argument(
        "--mode",
        choices=("both", "sequential", "parallel"),
        default="both",
        help="Execution mode (default: both).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit receipt as JSON to stdout.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write JSON receipt.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run deterministic 6-variant self-test (no browser required).",
    )
    parser.add_argument(
        "--use-browser",
        action="store_true",
        help="Use live Chromium via fractalpus.cul.cdp_channel isolated tabs.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    use_browser = bool(args.use_browser and not args.self_test)

    receipt = run_gauntlet(mode=args.mode, use_browser=use_browser)
    payload = json.dumps(receipt.to_dict(), indent=2)

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")

    if args.json:
        print(payload)
    else:
        status = "PASS" if receipt.ok else "FAIL"
        print(
            f"[{status}] backend={receipt.backend} mode={receipt.mode} "
            f"correct={receipt.correct_outcomes}/{receipt.total_variants} "
            f"fp={receipt.false_positives} fn={receipt.false_negatives} "
            f"seq={receipt.sequential_ms:.1f}ms par={receipt.parallel_ms:.1f}ms "
            f"speedup={receipt.speedup_ratio:.2f}x "
            f"fg_interference={receipt.foreground_interference}"
        )

    return 0 if receipt.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
