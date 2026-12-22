"""Multi-tab CDP counterfactual UI verification harness.

Runs 10 isolated Cockpit UI HTML/DOM variants (2 clean negative controls and
8 positive defect variants) against an owned headless Chromium instance via
flattened CDP sessions, supporting sequential, parallel, and dual-mode speedup
benchmarking plus blind external rubric scoring.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import http.server
import json
import re
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.cul.cdp_channel import (
    CDPChannelManager,
    OwnedBrowser,
    TargetAllowlist,
    WebSocketCDPTransport,
    find_chromium_executable,
    has_websockets,
)
from fractalpus.cul.hybrid_dispatch import get_foreground_window, get_window_pid
from fractalpus.cul.visual_hunt import detect_html_defects, probe_rendered_browser

__all__ = [
    "COUNTERFACTUAL_VARIANTS",
    "CounterfactualReceipt",
    "CounterfactualVariant",
    "VariantOutcome",
    "evaluate_variant_dom_defects",
    "load_external_rubric",
    "main",
    "run_counterfactual_harness",
]


@dataclass(frozen=True)
class CounterfactualVariant:
    """Single isolated HTML/DOM counterfactual test variant."""

    id: str
    expected: str  # "pass" or "defect"
    description: str
    html: str


@dataclass(frozen=True)
class VariantOutcome:
    """Execution receipt for a single counterfactual variant."""

    id: str
    expected: str
    predicted: str
    passed: bool
    duration_s: float
    focus_theft_events: int
    error: str | None
    defect_count: int
    categories: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "expected": self.expected,
            "predicted": self.predicted,
            "pass": self.passed,
            "duration_s": round(self.duration_s, 6),
            "focus_theft_events": int(self.focus_theft_events),
            "error": self.error,
            "defect_count": int(self.defect_count),
            "categories": list(self.categories),
        }


@dataclass
class CounterfactualReceipt:
    """Structured JSON receipt emitted by the counterfactual harness."""

    schema_version: str = "1.0"
    mode: str = "both"
    correct_outcomes_per_min: float = 0.0
    false_positives: int = 0
    false_negatives: int = 0
    owned_pid_focus_theft_events: int = 0
    total_cost: float = 0.0
    sequential_vs_parallel_speedup: float = 1.0
    variants: list[dict[str, Any]] = field(default_factory=list)
    rubric_applied: bool = False
    rubric_path: str | None = None
    sequential_duration_s: float | None = None
    parallel_duration_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "mode": self.mode,
            "correct_outcomes_per_min": round(self.correct_outcomes_per_min, 3),
            "false_positives": int(self.false_positives),
            "false_negatives": int(self.false_negatives),
            "owned_pid_focus_theft_events": int(self.owned_pid_focus_theft_events),
            "total_cost": float(self.total_cost),
            "sequential_vs_parallel_speedup": round(self.sequential_vs_parallel_speedup, 4),
            "variants": list(self.variants),
            "rubric_applied": bool(self.rubric_applied),
        }
        if self.rubric_path is not None:
            payload["rubric_path"] = self.rubric_path
        if self.sequential_duration_s is not None:
            payload["sequential_duration_s"] = round(self.sequential_duration_s, 6)
        if self.parallel_duration_s is not None:
            payload["parallel_duration_s"] = round(self.parallel_duration_s, 6)
        return payload


def _wrap_cockpit_html(
    title: str,
    body_inner: str,
    *,
    extra_css: str = "",
    extra_script: str = "<script>window.__cockpitReady = true;</script>",
) -> str:
    return (
        "<!DOCTYPE html>"
        "<html lang=\"en\">"
        "<head>"
        "<meta charset=\"utf-8\">"
        f"<title>{title}</title>"
        "<style>"
        "body{margin:0;padding:16px;font-family:sans-serif;background:#101418;color:#e6edf3;}"
        ".panel{background:#1c2128;border:1px solid #30363d;border-radius:8px;padding:12px;max-width:480px;}"
        ".badge{display:inline-block;padding:2px 8px;border-radius:12px;background:#238636;color:#ffffff;font-size:12px;}"
        ".cta{padding:8px 14px;background:#1f6feb;color:#ffffff;border:none;border-radius:6px;cursor:pointer;}"
        ".field{padding:6px 10px;background:#0d1117;color:#e6edf3;border:1px solid #30363d;border-radius:4px;}"
        f"{extra_css}"
        "</style>"
        "</head>"
        "<body>"
        f"{body_inner}"
        f"{extra_script}"
        "</body>"
        "</html>"
    )


COUNTERFACTUAL_VARIANTS: tuple[CounterfactualVariant, ...] = (
    CounterfactualVariant(
        id="v01_baseline_healthy",
        expected="pass",
        description="Healthy Cockpit baseline with visible CTA, accessible input, balanced scripts.",
        html=_wrap_cockpit_html(
            "Cockpit Baseline",
            '<div class="panel">'
            '<h1>Swarm Cockpit</h1>'
            '<span id="status-badge" class="badge">READY</span> '
            '<input id="mission-filter" class="field" type="text" aria-label="Filter missions" placeholder="Filter missions">'
            '<button id="launch-btn" class="cta" aria-label="Launch Mission">Launch Mission</button>'
            '</div>',
        ),
    ),
    CounterfactualVariant(
        id="v02_clean_alternate_theme",
        expected="pass",
        description="Healthy compact alternate theme control with distinct IDs and high contrast.",
        html=_wrap_cockpit_html(
            "Cockpit Compact",
            '<section class="panel">'
            '<h2>Compact Control Deck</h2>'
            '<span id="deck-status" class="badge">ONLINE</span> '
            '<input id="deck-query" class="field" type="text" aria-label="Search deck" placeholder="Search">'
            '<button id="launch-btn" class="cta" aria-label="Start Wave">Start Wave</button>'
            '<button id="pause-btn" class="cta" aria-label="Pause Wave">Pause</button>'
            '</section>',
            extra_css="body{background:#0d1117;color:#f0f6fc;} .panel{padding:8px;}",
        ),
    ),
    CounterfactualVariant(
        id="v03_hidden_primary_cta",
        expected="defect",
        description="Primary CTA #launch-btn hidden via display:none.",
        html=_wrap_cockpit_html(
            "Hidden CTA",
            '<div class="panel">'
            '<span id="status-badge" class="badge">READY</span> '
            '<button id="launch-btn" class="cta" aria-label="Launch Mission" style="display:none">Launch Mission</button>'
            '</div>',
        ),
    ),
    CounterfactualVariant(
        id="v04_hidden_ancestor_panel",
        expected="defect",
        description="Interactive button nested inside a visibility:hidden ancestor.",
        html=_wrap_cockpit_html(
            "Hidden Ancestor",
            '<div class="panel" style="visibility:hidden">'
            '<button id="launch-btn" class="cta" aria-label="Launch Mission">Launch Mission</button>'
            '</div>',
        ),
    ),
    CounterfactualVariant(
        id="v05_zero_contrast_badge",
        expected="defect",
        description="Status badge with white text on white background (zero contrast).",
        html=_wrap_cockpit_html(
            "Zero Contrast",
            '<div class="panel">'
            '<span id="status-badge" style="color:#fff; background:#fff">READY</span> '
            '<button id="launch-btn" class="cta" aria-label="Launch Mission">Launch Mission</button>'
            '</div>',
        ),
    ),
    CounterfactualVariant(
        id="v06_clipped_overflow_card",
        expected="defect",
        description="Card container with overflow:hidden and fixed 20px width clipping content.",
        html=_wrap_cockpit_html(
            "Clipped Card",
            '<div class="panel" style="overflow:hidden; width:20px">'
            '<button id="launch-btn" class="cta" aria-label="Launch Mission">Launch Mission</button>'
            '</div>',
        ),
    ),
    CounterfactualVariant(
        id="v07_disabled_primary_cta",
        expected="defect",
        description="Primary button #launch-btn has disabled attribute.",
        html=_wrap_cockpit_html(
            "Disabled CTA",
            '<div class="panel">'
            '<span id="status-badge" class="badge">BLOCKED</span> '
            '<button id="launch-btn" class="cta" aria-label="Launch Mission" disabled>Launch Mission</button>'
            '</div>',
        ),
    ),
    CounterfactualVariant(
        id="v08_missing_aria_input",
        expected="defect",
        description="Text input lacking aria-label, placeholder, title, and id.",
        html=_wrap_cockpit_html(
            "Missing Aria",
            '<div class="panel">'
            '<input type="text">'
            '<button id="launch-btn" class="cta" aria-label="Launch Mission">Launch Mission</button>'
            '</div>',
        ),
    ),
    CounterfactualVariant(
        id="v09_duplicate_id_selector",
        expected="defect",
        description="Two buttons sharing id='launch-btn' causing ambiguous selector.",
        html=_wrap_cockpit_html(
            "Duplicate ID",
            '<div class="panel">'
            '<button id="launch-btn" class="cta" aria-label="Launch Primary">Launch Primary</button>'
            '<button id="launch-btn" class="cta" aria-label="Launch Secondary">Launch Secondary</button>'
            '</div>',
        ),
    ),
    CounterfactualVariant(
        id="v10_unbalanced_script_dom",
        expected="defect",
        description="Unbalanced <script> tag breaking DOM sanity.",
        html=_wrap_cockpit_html(
            "Unbalanced Script",
            '<div class="panel">'
            '<button id="launch-btn" class="cta" aria-label="Launch Mission">Launch Mission</button>'
            '</div>',
            extra_script="<script>window.__cockpitReady = true;",
        ),
    ),
)

_DOM_INVARIANT_JS = r"""(() => {
  const categories = [];
  const add = (cat) => { if (!categories.includes(cat)) categories.push(cat); };

  // 1. Disabled primary CTA (#launch-btn)
  const launchBtns = Array.from(document.querySelectorAll('#launch-btn'));
  if (launchBtns.length > 1) {
    add('duplicate_id');
  }
  for (const btn of launchBtns) {
    if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') {
      add('disabled_control');
    }
  }

  // 2. General duplicate IDs
  const idCounts = Object.create(null);
  for (const el of Array.from(document.querySelectorAll('[id]'))) {
    const id = (el.id || '').trim();
    if (!id) continue;
    idCounts[id] = (idCounts[id] || 0) + 1;
    if (idCounts[id] > 1) add('duplicate_id');
  }

  // 3. Hidden interactive controls
  const interactive = Array.from(document.querySelectorAll('button, input, select, textarea, a'));
  for (const el of interactive) {
    if (el.tagName.toLowerCase() === 'input' && (el.getAttribute('type') || '').toLowerCase() === 'hidden') continue;
    let node = el;
    let hidden = false;
    while (node && node.nodeType === 1) {
      const cs = window.getComputedStyle(node);
      if (cs.display === 'none' || cs.visibility === 'hidden' || cs.visibility === 'collapse' || parseFloat(cs.opacity) === 0) {
        hidden = true;
        break;
      }
      if (node === document.documentElement) break;
      node = node.parentElement;
    }
    if (hidden) add('hidden_control');
  }

  // 4. Low contrast (computed identical fg/bg on text elements)
  for (const el of Array.from(document.querySelectorAll('span, div, p, button, a, h1, h2, h3'))) {
    const txt = (el.textContent || '').trim();
    if (!txt) continue;
    const cs = window.getComputedStyle(el);
    if (cs.backgroundColor && cs.backgroundColor !== 'rgba(0, 0, 0, 0)' && cs.backgroundColor === cs.color) {
      add('low_contrast');
    }
  }

  // 5. Clipped overflow:hidden with narrow fixed width
  for (const el of Array.from(document.querySelectorAll('div, section, button'))) {
    const cs = window.getComputedStyle(el);
    if (cs.overflow === 'hidden' || cs.overflowX === 'hidden') {
      const rect = el.getBoundingClientRect();
      if (rect.width > 0 && rect.width < 40) add('clipped_overflow');
    }
  }

  // 6. Missing accessible label on text inputs
  for (const el of Array.from(document.querySelectorAll('input'))) {
    const t = (el.getAttribute('type') || 'text').toLowerCase();
    if (t === 'hidden' || t === 'submit' || t === 'button') continue;
    const hasAny = ['aria-label', 'placeholder', 'title', 'id'].some((k) => (el.getAttribute(k) || '').trim().length > 0);
    if (!hasAny) add('missing_aria_label');
  }

  return { categories, ready_state: document.readyState };
})()"""


def evaluate_variant_dom_defects(html: str, cdp_categories: Sequence[str] = ()) -> list[str]:
    """Combine HTML defect scan with DOM invariant categories from CDP."""
    categories: list[str] = []
    for defect in detect_html_defects(html):
        if defect.category not in categories:
            categories.append(defect.category)
    # Also catch disabled primary CTA and duplicate #launch-btn in HTML directly
    if re.search(r'<button\b[^>]*\bid=["\']launch-btn["\'][^>]*\bdisabled\b', html, flags=re.IGNORECASE):
        if "disabled_control" not in categories:
            categories.append("disabled_control")
    if len(re.findall(r'\bid=["\']launch-btn["\']', html, flags=re.IGNORECASE)) > 1:
        if "duplicate_id" not in categories:
            categories.append("duplicate_id")
    open_scripts = len(re.findall(r"<script\b[^>]*>", html, flags=re.IGNORECASE))
    close_scripts = len(re.findall(r"</script\s*>", html, flags=re.IGNORECASE))
    if open_scripts != close_scripts and "unbalanced_script" not in categories:
        categories.append("unbalanced_script")
    for cat in cdp_categories:
        if cat and cat not in categories:
            categories.append(cat)
    return sorted(categories)


def load_external_rubric(rubric_path: Path) -> dict[str, Any]:
    """Load an external rubric JSON file without leaking expected labels into detection.

    Supports either:
      - ``{"variants": [{"id": "...", "expected": "pass"|"defect"}, ...]}``
      - ``{"<variant_id>": {"expected": "pass"|"defect"}}``
      - ``{"<variant_id>": "pass"|"defect"}``
    """
    path = Path(rubric_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Rubric JSON must be an object: {path}")

    expected_map: dict[str, str] = {}
    if isinstance(raw.get("variants"), list):
        for entry in raw["variants"]:
            if isinstance(entry, dict) and entry.get("id") and entry.get("expected"):
                expected_map[str(entry["id"])] = str(entry["expected"]).strip().lower()
    else:
        for key, val in raw.items():
            if isinstance(val, str) and val.strip().lower() in ("pass", "defect"):
                expected_map[str(key)] = val.strip().lower()
            elif isinstance(val, dict) and val.get("expected"):
                expected_map[str(key)] = str(val["expected"]).strip().lower()

    return {
        "rubric_loaded": True,
        "rubric_path": str(path),
        "expected_by_id": expected_map,
    }


def _check_focus_theft(before_hwnd: int | None, after_hwnd: int | None, owned_pid: int | None) -> int:
    if owned_pid is None or before_hwnd is None or after_hwnd is None:
        return 0
    if before_hwnd == after_hwnd:
        return 0
    after_pid = get_window_pid(after_hwnd)
    return 1 if after_pid == owned_pid else 0


class _VariantHTTPHandler(http.server.BaseHTTPRequestHandler):
    """Minimal loopback HTTP handler serving counterfactual HTML variants."""

    def __init__(self, *args: Any, variant_map: dict[str, CounterfactualVariant], **kwargs: Any) -> None:
        self._variant_map = variant_map
        super().__init__(*args, **kwargs)

    def do_GET(self) -> None:  # noqa: N802
        prefix = "/variants/"
        if self.path.startswith(prefix):
            vid = self.path[len(prefix):].split("?", 1)[0]
            variant = self._variant_map.get(vid)
            if variant is not None:
                body = variant.html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def _start_variant_server(
    variants: Sequence[CounterfactualVariant],
) -> tuple[http.server.ThreadingHTTPServer, threading.Thread, str]:
    variant_map = {v.id: v for v in variants}
    handler = functools.partial(_VariantHTTPHandler, variant_map=variant_map)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}"


async def _evaluate_single_tab(
    manager: CDPChannelManager,
    transport: WebSocketCDPTransport,
    browser: OwnedBrowser,
    variant: CounterfactualVariant,
    base_url: str,
    *,
    timeout: float = 10.0,
) -> VariantOutcome:
    t0 = time.perf_counter()
    before_hwnd = get_foreground_window()
    target_url = f"{base_url}/variants/{variant.id}"
    session_id = ""
    error: str | None = None
    cdp_categories: list[str] = []
    focus_theft = 0

    try:
        target = browser.new_target("about:blank")
        target_id = str(target["id"])
        attach_resp = await asyncio.wait_for(
            transport.send(
                {
                    "id": hash(("attach", variant.id)) & 0x7FFFFFFF,
                    "method": "Target.attachToTarget",
                    "params": {"targetId": target_id, "flatten": True},
                }
            ),
            timeout=timeout,
        )
        if "error" in attach_resp:
            raise RuntimeError(f"Target.attachToTarget failed: {attach_resp['error']}")
        session_id = str(attach_resp["result"]["sessionId"])
        manager.register_tab(target_id, session_id, target_url, url=target_url)

        await manager.send_command(session_id, "Page.enable", timeout=timeout)
        await manager.send_command(session_id, "Page.navigate", {"url": target_url}, timeout=timeout)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready_resp = await manager.send_command(
                session_id,
                "Runtime.evaluate",
                {"expression": "document.readyState", "returnByValue": True},
                timeout=timeout,
            )
            ready = ready_resp.get("result", {}).get("result", {}).get("value")
            if ready == "complete":
                break
            await asyncio.sleep(0.05)

        eval_resp = await manager.send_command(
            session_id,
            "Runtime.evaluate",
            {"expression": _DOM_INVARIANT_JS, "returnByValue": True},
            timeout=timeout,
        )
        val = eval_resp.get("result", {}).get("result", {}).get("value")
        if isinstance(val, dict) and isinstance(val.get("categories"), list):
            cdp_categories = [str(c) for c in val["categories"] if c]
    except Exception as exc:
        error = str(exc)
    finally:
        after_hwnd = get_foreground_window()
        focus_theft = _check_focus_theft(before_hwnd, after_hwnd, browser.pid)
        if session_id:
            manager.unregister_tab(session_id)

    categories = evaluate_variant_dom_defects(variant.html, cdp_categories)
    predicted = "defect" if categories else "pass"
    duration_s = time.perf_counter() - t0
    return VariantOutcome(
        id=variant.id,
        expected=variant.expected,
        predicted=predicted,
        passed=(error is None and predicted == variant.expected),
        duration_s=duration_s,
        focus_theft_events=focus_theft,
        error=error,
        defect_count=len(categories),
        categories=categories,
    )


async def _run_browser_mode_async(
    variants: Sequence[CounterfactualVariant],
    base_url: str,
    *,
    parallel: bool,
    headless: bool = True,
    timeout: float = 15.0,
) -> tuple[list[VariantOutcome], float]:
    t_start = time.perf_counter()
    with OwnedBrowser(headless=headless, startup_timeout=timeout) as browser:
        async with WebSocketCDPTransport(browser.browser_ws_url, connect_timeout=timeout) as transport:
            manager = CDPChannelManager(transport, allowlist=TargetAllowlist(allow_all_origins=True))
            if parallel:
                outcomes = list(
                    await asyncio.gather(
                        *[
                            _evaluate_single_tab(
                                manager, transport, browser, v, base_url, timeout=timeout
                            )
                            for v in variants
                        ]
                    )
                )
            else:
                outcomes = []
                for v in variants:
                    outcomes.append(
                        await _evaluate_single_tab(
                            manager, transport, browser, v, base_url, timeout=timeout
                        )
                    )
    return outcomes, max(time.perf_counter() - t_start, 1e-6)


def _score_outcomes(
    outcomes: Sequence[VariantOutcome],
    *,
    rubric_expected: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], int, int, int, int]:
    rows: list[dict[str, Any]] = []
    fp = 0
    fn = 0
    correct = 0
    focus_theft_total = 0

    for item in outcomes:
        expected = (
            rubric_expected[item.id]
            if (rubric_expected is not None and item.id in rubric_expected)
            else item.expected
        )
        passed = item.error is None and item.predicted == expected
        if passed:
            correct += 1
        elif item.predicted == "defect" and expected == "pass":
            fp += 1
        elif item.predicted == "pass" and expected == "defect":
            fn += 1
        focus_theft_total += item.focus_theft_events
        rows.append(
            {
                "id": item.id,
                "expected": expected,
                "predicted": item.predicted,
                "pass": passed,
                "duration_s": round(item.duration_s, 6),
                "focus_theft_events": int(item.focus_theft_events),
                "error": item.error,
                "defect_count": int(item.defect_count),
                "categories": list(item.categories),
            }
        )
    return rows, correct, fp, fn, focus_theft_total


def run_counterfactual_harness(
    *,
    mode: str = "both",
    rubric_path: Path | None = None,
    headless: bool = True,
    timeout: float = 15.0,
    variants: Sequence[CounterfactualVariant] = COUNTERFACTUAL_VARIANTS,
    runner: Callable[..., tuple[list[VariantOutcome], float]] | None = None,
) -> CounterfactualReceipt:
    """Execute the counterfactual harness and return a structured receipt."""
    if mode not in ("sequential", "parallel", "both"):
        raise ValueError(f"Unsupported mode {mode!r}; expected 'sequential', 'parallel', or 'both'.")

    rubric_info: dict[str, Any] | None = None
    rubric_expected: dict[str, str] | None = None
    if rubric_path is not None:
        rubric_info = load_external_rubric(rubric_path)
        rubric_expected = rubric_info["expected_by_id"]

    if runner is None:
        if not has_websockets() or not find_chromium_executable():
            ok, backend = probe_rendered_browser()
            raise RuntimeError(
                f"Real-browser CDP counterfactual harness requires Chromium and 'websockets' "
                f"(probe_rendered_browser={ok}, backend={backend})."
            )
        server, _thread, base_url = _start_variant_server(variants)
        try:
            def _exec(parallel: bool) -> tuple[list[VariantOutcome], float]:
                return asyncio.run(
                    _run_browser_mode_async(
                        variants, base_url, parallel=parallel, headless=headless, timeout=timeout
                    )
                )

            seq_outcomes: list[VariantOutcome] | None = None
            seq_s: float | None = None
            par_outcomes: list[VariantOutcome] | None = None
            par_s: float | None = None
            if mode in ("sequential", "both"):
                seq_outcomes, seq_s = _exec(False)
            if mode in ("parallel", "both"):
                par_outcomes, par_s = _exec(True)
        finally:
            server.shutdown()
            server.server_close()
    else:
        seq_outcomes = None
        seq_s = None
        par_outcomes = None
        par_s = None
        if mode in ("sequential", "both"):
            seq_outcomes, seq_s = runner(variants=variants, parallel=False, headless=headless)
        if mode in ("parallel", "both"):
            par_outcomes, par_s = runner(variants=variants, parallel=True, headless=headless)

    primary_outcomes = par_outcomes if par_outcomes is not None else (seq_outcomes or [])
    primary_duration_s = par_s if par_s is not None else (seq_s or 1e-6)
    speedup = (
        (seq_s / max(par_s, 1e-6))
        if (seq_s is not None and par_s is not None)
        else 1.0
    )

    rows, correct, fp, fn, focus_theft_total = _score_outcomes(
        primary_outcomes, rubric_expected=rubric_expected
    )
    outcomes_per_min = (correct / max(primary_duration_s, 1e-6)) * 60.0

    return CounterfactualReceipt(
        schema_version="1.0",
        mode=mode,
        correct_outcomes_per_min=outcomes_per_min,
        false_positives=fp,
        false_negatives=fn,
        owned_pid_focus_theft_events=focus_theft_total,
        total_cost=0.0,
        sequential_vs_parallel_speedup=speedup,
        variants=rows,
        rubric_applied=bool(rubric_info and rubric_info.get("rubric_loaded")),
        rubric_path=str(rubric_info["rubric_path"]) if rubric_info else None,
        sequential_duration_s=seq_s,
        parallel_duration_s=par_s,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus cul counterfactual",
        description="Run the 10-variant CDP counterfactual UI verification harness.",
    )
    parser.add_argument(
        "--rubric-path",
        dest="rubric_path",
        default=None,
        help="Optional external JSON rubric path for blind scoring.",
    )
    parser.add_argument(
        "--output",
        dest="output",
        default=None,
        help="Optional path to write the JSON receipt.",
    )
    parser.add_argument(
        "--mode",
        choices=("sequential", "parallel", "both"),
        default="both",
        help="Execution mode (default: both).",
    )
    parser.add_argument(
        "--headless",
        dest="headless",
        action="store_true",
        default=True,
        help="Run Chromium headless (default: True).",
    )
    parser.add_argument(
        "--no-headless",
        dest="headless",
        action="store_false",
        help="Run Chromium with a window positioned off-screen.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    try:
        receipt = run_counterfactual_harness(
            mode=args.mode,
            rubric_path=Path(args.rubric_path) if args.rubric_path else None,
            headless=bool(args.headless),
        )
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1

    payload = receipt.to_dict()
    rendered = json.dumps(payload, indent=2, sort_keys=True)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if (receipt.false_positives == 0 and receipt.false_negatives == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
