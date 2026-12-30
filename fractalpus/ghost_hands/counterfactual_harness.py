"""Multi-tab CDP counterfactual UI verification harness.

Runs 10 isolated Target UI HTML/DOM variants (2 clean negative controls and
8 positive defect variants) against an owned headless Chromium instance via
flattened CDP sessions, supporting sequential, parallel, and dual-mode speedup
benchmarking plus blind external rubric scoring.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import hashlib
import http.server
import json
import math
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fractalpus.ghost_hands.cdp_channel import (
    CDPChannelManager,
    OwnedBrowser,
    TargetAllowlist,
    WebSocketCDPTransport,
    find_chromium_executable,
    has_websockets,
    probe_rendered_browser,
)
from fractalpus.ghost_hands.defect_ticket import detect_html_defects
from fractalpus.ghost_hands.hybrid_dispatch import get_foreground_window, get_window_pid

__all__ = [
    "COUNTERFACTUAL_VARIANTS",
    "RUBRIC_SCHEMA_DOC",
    "CounterfactualABScore",
    "CounterfactualReceipt",
    "CounterfactualVariant",
    "VariantOutcome",
    "evaluate_variant_dom_defects",
    "load_external_rubric",
    "main",
    "run_counterfactual_harness",
    "run_headless_deterministic_counterfactual",
    "score_counterfactual_ab_regression",
]

RUBRIC_SCHEMA_DOC = """Canonical strict external rubric JSON schema:
  - {"variants": [{"id": "<variant_id>", "expected": "pass"|"defect"}, ...]}
  - {"<variant_id>": {"expected": "pass"|"defect"}}
  - {"<variant_id>": "pass"|"defect"}
Constraints:
  - Use canonical key "expected" (never "expected_verdict").
  - Values for "expected" must be strictly "pass" or "defect" (case-insensitive).
  - Duplicate JSON keys and duplicate variant IDs are rejected (fail closed).
  - At least one variant entry is required.
"""


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key in rubric: {key!r}")
        obj[key] = value
    return obj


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
    focus_theft_events: int | None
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
            "focus_theft_events": None if self.focus_theft_events is None else int(self.focus_theft_events),
            "error": self.error,
            "defect_count": int(self.defect_count),
            "categories": list(self.categories),
        }


@dataclass
class CounterfactualReceipt:
    """Structured JSON receipt emitted by the counterfactual harness."""

    schema_version: str = "1.0"
    mode: str = "both"
    ok: bool = False
    aborted: bool = False
    errors_count: int = 0
    correct_outcomes_per_min: float = 0.0
    false_positives: int = 0
    false_negatives: int = 0
    owned_pid_focus_theft_events: int | None = None
    total_cost: float = 0.0
    sequential_vs_parallel_speedup: float = 0.0
    variants: list[dict[str, Any]] = field(default_factory=list)
    rubric_applied: bool = False
    rubric_path: str | None = None
    sequential_duration_s: float | None = None
    parallel_duration_s: float | None = None
    sequential_receipt: dict[str, Any] | None = None
    parallel_receipt: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "mode": self.mode,
            "ok": bool(self.ok),
            "aborted": bool(self.aborted),
            "errors_count": int(self.errors_count),
            "correct_outcomes_per_min": round(self.correct_outcomes_per_min, 3),
            "false_positives": int(self.false_positives),
            "false_negatives": int(self.false_negatives),
            "owned_pid_focus_theft_events": (
                None
                if self.owned_pid_focus_theft_events is None
                else int(self.owned_pid_focus_theft_events)
            ),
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
        if self.sequential_receipt is not None:
            payload["sequential_receipt"] = self.sequential_receipt
        if self.parallel_receipt is not None:
            payload["parallel_receipt"] = self.parallel_receipt
        return payload


def _wrap_target_html(
    title: str,
    body_inner: str,
    *,
    extra_css: str = "",
    extra_script: str = "<script>window.__targetReady = true;</script>",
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
        description="Healthy Target UI baseline with visible CTA, accessible input, balanced scripts.",
        html=_wrap_target_html(
            "Target Baseline",
            '<div class="panel">'
            '<h1>Target UI</h1>'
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
        html=_wrap_target_html(
            "Target Compact",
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
        html=_wrap_target_html(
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
        html=_wrap_target_html(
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
        html=_wrap_target_html(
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
        html=_wrap_target_html(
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
        html=_wrap_target_html(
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
        html=_wrap_target_html(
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
        html=_wrap_target_html(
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
        html=_wrap_target_html(
            "Unbalanced Script",
            '<div class="panel">'
            '<button id="launch-btn" class="cta" aria-label="Launch Mission">Launch Mission</button>'
            '</div>',
            extra_script="<script>window.__targetReady = true;",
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

  // 5. Clipped overflow:hidden/clip with real layout overflow
  for (const el of Array.from(document.querySelectorAll('div, section, button'))) {
    const cs = window.getComputedStyle(el);
    const clips = (
      cs.overflow === 'hidden' || cs.overflow === 'clip' ||
      cs.overflowX === 'hidden' || cs.overflowX === 'clip' ||
      cs.overflowY === 'hidden' || cs.overflowY === 'clip'
    );
    if (clips && (el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1)) {
      add('clipped_overflow');
    }
  }

  // 6. Missing accessible label on text inputs
  for (const el of Array.from(document.querySelectorAll('input'))) {
    const t = (el.getAttribute('type') || 'text').toLowerCase();
    if (t === 'hidden' || t === 'submit' || t === 'button') continue;
    const hasAny = ['aria-label', 'placeholder', 'title', 'id'].some((k) => (el.getAttribute(k) || '').trim().length > 0);
    if (!hasAny) add('missing_aria_label');
  }

  // 7. Unbalanced/broken <script> tag detected from browser DOM/execution state
  const swallowedClosing = Array.from(document.scripts).some(
    (s) => /<\/(body|html)\s*>/i.test(s.textContent || '')
  );
  if (swallowedClosing || window.__targetReady !== true) {
    add('unbalanced_script');
  }

  return { categories, ready_state: document.readyState, url: String(document.location.href || '') };
})()"""


def _emit_counterfactual_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.counterfactual_harness"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _evaluate_variant_dom_defects_impl(html: str, cdp_categories: Sequence[str] = ()) -> list[str]:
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


def evaluate_variant_dom_defects(html: str, cdp_categories: Sequence[str] = ()) -> list[str]:
    """Combine HTML defect scan with DOM invariant categories from CDP."""
    categories = _evaluate_variant_dom_defects_impl(html, cdp_categories)
    digest = hashlib.sha256(f"{len(html)}:{','.join(categories)}".encode("utf-8")).hexdigest()[:16]
    _emit_counterfactual_decision_effect(
        action="evaluate_variant_dom_defects",
        consumer_id="ghost_hands.counterfactual.dom_defect_consumer",
        activation_mechanism="fractalpus.ghost_hands.counterfactual_harness:evaluate_variant_dom_defects",
        before="unscanned_html",
        after="defects_found" if categories else "clean",
        receipt_id=f"dom_{digest}",
        effective=True,
        detail={"defect_count": len(categories), "categories": categories},
    )
    return categories


def load_external_rubric(rubric_path: Path) -> dict[str, Any]:
    """Load and strictly validate an external rubric JSON file.

    Does not leak expected labels into detection. See ``RUBRIC_SCHEMA_DOC`` for
    the canonical schema and fail-closed validation rules.
    """
    path = Path(rubric_path)
    raw = json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_reject_duplicate_json_keys,
    )
    if not isinstance(raw, dict):
        raise ValueError(f"Rubric JSON must be an object: {path}")

    def _validate_label(vid: str, label: Any) -> str:
        if not isinstance(label, str):
            raise ValueError(f"Rubric label for {vid!r} must be a string ('pass' or 'defect'), got {type(label).__name__}")
        norm = label.strip().lower()
        if norm not in ("pass", "defect"):
            raise ValueError(f"Invalid rubric label for {vid!r}: {label!r} (expected 'pass' or 'defect')")
        return norm

    expected_map: dict[str, str] = {}
    if "variants" in raw:
        entries = raw["variants"]
        if not isinstance(entries, list):
            raise ValueError(f"Rubric 'variants' field must be a list: {path}")
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("id"):
                raise ValueError(f"Invalid rubric entry (requires 'id' and 'expected'): {entry!r}")
            vid = str(entry["id"]).strip()
            if not vid:
                raise ValueError(f"Rubric entry has empty id: {entry!r}")
            if "expected_verdict" in entry:
                raise ValueError(
                    f"Invalid rubric entry for {vid}: found unsupported key 'expected_verdict'; "
                    "use canonical key 'expected' with value 'pass' or 'defect' (see RUBRIC_SCHEMA_DOC)."
                )
            if "expected" not in entry:
                raise ValueError(f"Invalid rubric entry (requires 'id' and 'expected'): {entry!r}")
            if vid in expected_map:
                raise ValueError(f"Duplicate rubric variant id: {vid!r}")
            expected_map[vid] = _validate_label(vid, entry["expected"])
    else:
        for key, val in raw.items():
            vid = str(key).strip()
            if not vid:
                raise ValueError("Rubric contains an empty variant id key.")
            if vid in expected_map:
                raise ValueError(f"Duplicate rubric variant id: {vid!r}")
            if isinstance(val, str):
                expected_map[vid] = _validate_label(vid, val)
            elif isinstance(val, dict):
                if "expected_verdict" in val:
                    raise ValueError(
                        f"Invalid rubric entry for {vid}: found unsupported key 'expected_verdict'; "
                        "use canonical key 'expected' with value 'pass' or 'defect' (see RUBRIC_SCHEMA_DOC)."
                    )
                if "expected" not in val:
                    raise ValueError(f"Invalid rubric value for {vid!r}: {val!r}")
                expected_map[vid] = _validate_label(vid, val["expected"])
            else:
                raise ValueError(f"Invalid rubric value for {vid!r}: {val!r}")

    if not expected_map:
        raise ValueError(f"Rubric contains no variant entries: {path}")

    return {
        "rubric_loaded": True,
        "rubric_path": str(path),
        "expected_by_id": expected_map,
    }


def _check_focus_theft(
    before_hwnd: int | None, after_hwnd: int | None, owned_pid: int | None
) -> int | None:
    if owned_pid is None or before_hwnd is None or after_hwnd is None:
        return None
    if before_hwnd == after_hwnd:
        return 0
    after_pid = get_window_pid(after_hwnd)
    if after_pid is None:
        return None
    return 1 if after_pid == owned_pid else 0


def _build_pinned_allowlist(base_url: str) -> TargetAllowlist:
    parsed = urlsplit(base_url.strip())
    origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}" if parsed.scheme and parsed.netloc else ""
    return TargetAllowlist(allowed_origins=(origin,) if origin else ())


def _is_trusted_loopback_url(url: str) -> bool:
    raw = (url or "").strip()
    if not raw:
        return False
    parsed = urlsplit(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _is_kill_switch_tripped(
    kill_switch_active: bool,
    kill_switch_check: Callable[[], bool] | None,
) -> bool:
    if kill_switch_active:
        return True
    if kill_switch_check is None:
        return False
    try:
        return bool(kill_switch_check())
    except Exception:
        return True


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
    focus_theft: int | None = None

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
        nav_resp = await manager.send_command(
            session_id, "Page.navigate", {"url": target_url}, timeout=timeout
        )
        if "error" in nav_resp:
            raise RuntimeError(f"Page.navigate failed: {nav_resp['error']}")
        nav_err = (nav_resp.get("result") or {}).get("errorText")
        if nav_err:
            raise RuntimeError(f"Page.navigate returned errorText: {nav_err}")

        deadline = time.monotonic() + timeout
        ready: Any = None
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
        if ready != "complete":
            raise RuntimeError(f"Timed out waiting for document.readyState == 'complete' (got {ready!r})")

        eval_resp = await manager.send_command(
            session_id,
            "Runtime.evaluate",
            {"expression": _DOM_INVARIANT_JS, "returnByValue": True},
            timeout=timeout,
        )
        eval_result = eval_resp.get("result") or {}
        if "exceptionDetails" in eval_result:
            raise RuntimeError(f"Runtime.evaluate raised exception: {eval_result['exceptionDetails']}")
        val = (eval_result.get("result") or {}).get("value")
        if not isinstance(val, dict) or not isinstance(val.get("categories"), list):
            raise RuntimeError(f"Runtime.evaluate returned malformed DOM invariant payload: {val!r}")
        if val.get("ready_state") != "complete":
            raise RuntimeError(f"Document not complete during evaluation: {val.get('ready_state')!r}")
        actual_url = str(val.get("url") or "")
        if not actual_url.startswith(target_url):
            raise RuntimeError(f"Document URL mismatch: expected {target_url!r}, got {actual_url!r}")
        cdp_categories = [str(c) for c in val["categories"] if c]
    except Exception as exc:
        error = str(exc)
    finally:
        after_hwnd = get_foreground_window()
        focus_theft = _check_focus_theft(before_hwnd, after_hwnd, browser.pid)
        if session_id:
            manager.unregister_tab(session_id)

    categories = sorted(set(cdp_categories))
    predicted = "error" if error is not None else ("defect" if categories else "pass")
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
            manager = CDPChannelManager(
                transport, allowlist=_build_pinned_allowlist(base_url)
            )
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
    expected_ids: set[str] | None = None,
    rubric_expected: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], int, int, int, int, int | None]:
    outcome_ids = {item.id for item in outcomes}
    if rubric_expected is not None:
        unmatched = sorted(set(rubric_expected.keys()) - outcome_ids)
        if unmatched:
            raise ValueError(f"Unmatched rubric challenge ID(s): {unmatched}")
    if expected_ids is not None:
        missing = sorted(expected_ids - outcome_ids)
        if missing:
            raise ValueError(f"Incomplete outcome set; missing variant ID(s): {missing}")

    rows: list[dict[str, Any]] = []
    fp = 0
    fn = 0
    correct = 0
    errors_count = 0
    focus_theft_total: int | None = 0

    for item in outcomes:
        expected = (
            rubric_expected[item.id]
            if (rubric_expected is not None and item.id in rubric_expected)
            else item.expected
        )
        if item.error is not None:
            errors_count += 1
        passed = item.error is None and item.predicted == expected
        if passed:
            correct += 1
        elif item.error is None and item.predicted == "defect" and expected == "pass":
            fp += 1
        elif item.error is None and item.predicted == "pass" and expected == "defect":
            fn += 1
        if item.focus_theft_events is None or focus_theft_total is None:
            focus_theft_total = None
        else:
            focus_theft_total += item.focus_theft_events
        rows.append(
            {
                "id": item.id,
                "expected": expected,
                "predicted": item.predicted,
                "pass": passed,
                "duration_s": round(item.duration_s, 6),
                "focus_theft_events": (
                    None if item.focus_theft_events is None else int(item.focus_theft_events)
                ),
                "error": item.error,
                "defect_count": int(item.defect_count),
                "categories": list(item.categories),
            }
        )
    return rows, correct, fp, fn, errors_count, focus_theft_total


def _summarize_mode_receipt(
    outcomes: Sequence[VariantOutcome],
    duration_s: float,
    *,
    expected_ids: set[str],
    rubric_expected: dict[str, str] | None = None,
) -> tuple[dict[str, Any], int, int, int, int, int | None]:
    rows, correct, fp, fn, errors_count, focus_theft = _score_outcomes(
        outcomes, expected_ids=expected_ids, rubric_expected=rubric_expected
    )
    mode_ok = errors_count == 0 and fp == 0 and fn == 0 and len(rows) == len(expected_ids)
    summary = {
        "variants": rows,
        "duration_s": round(duration_s, 6),
        "false_positives": fp,
        "false_negatives": fn,
        "owned_pid_focus_theft_events": focus_theft,
        "errors_count": errors_count,
        "ok": mode_ok,
    }
    return summary, correct, fp, fn, errors_count, focus_theft


def run_counterfactual_harness(
    *,
    mode: str = "both",
    rubric_path: Path | None = None,
    headless: bool = True,
    timeout: float = 15.0,
    variants: Sequence[CounterfactualVariant] = COUNTERFACTUAL_VARIANTS,
    runner: Callable[..., tuple[list[VariantOutcome], float]] | None = None,
    kill_switch_active: bool = False,
    kill_switch_check: Callable[[], bool] | None = None,
    daemon_url: str | None = None,
) -> CounterfactualReceipt:
    """Execute the counterfactual harness and return a structured receipt."""
    if mode not in ("sequential", "parallel", "both"):
        raise ValueError(f"Unsupported mode {mode!r}; expected 'sequential', 'parallel', or 'both'.")

    rubric_info: dict[str, Any] | None = None
    rubric_expected: dict[str, str] | None = None
    if rubric_path is not None:
        rubric_info = load_external_rubric(rubric_path)
        rubric_expected = rubric_info["expected_by_id"]

    if daemon_url is not None and not _is_trusted_loopback_url(daemon_url):
        receipt = CounterfactualReceipt(
            schema_version="1.0",
            mode=mode,
            ok=False,
            aborted=False,
            errors_count=1,
            rubric_applied=bool(rubric_info and rubric_info.get("rubric_loaded")),
            rubric_path=str(rubric_info["rubric_path"]) if rubric_info else None,
        )
        _emit_counterfactual_decision_effect(
            action="run_counterfactual_harness",
            consumer_id="ghost_hands.counterfactual.harness_consumer",
            activation_mechanism="fractalpus.ghost_hands.counterfactual_harness:run_counterfactual_harness",
            before="requested",
            after="rejected_untrusted_daemon_url",
            receipt_id=f"cf_untrusted_{mode}",
            effective=False,
            detail={"mode": mode, "ok": False, "errors_count": 1},
        )
        return receipt

    if _is_kill_switch_tripped(kill_switch_active, kill_switch_check):
        receipt = CounterfactualReceipt(
            schema_version="1.0",
            mode=mode,
            ok=False,
            aborted=True,
            errors_count=0,
            rubric_applied=bool(rubric_info and rubric_info.get("rubric_loaded")),
            rubric_path=str(rubric_info["rubric_path"]) if rubric_info else None,
        )
        _emit_counterfactual_decision_effect(
            action="run_counterfactual_harness",
            consumer_id="ghost_hands.counterfactual.harness_consumer",
            activation_mechanism="fractalpus.ghost_hands.counterfactual_harness:run_counterfactual_harness",
            before="requested",
            after="aborted_kill_switch",
            receipt_id=f"cf_aborted_{mode}",
            effective=False,
            detail={"mode": mode, "ok": False, "aborted": True, "errors_count": 0},
        )
        return receipt

    expected_ids = {v.id for v in variants}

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
            if _is_kill_switch_tripped(kill_switch_active, kill_switch_check):
                receipt = CounterfactualReceipt(
                    schema_version="1.0",
                    mode=mode,
                    ok=False,
                    aborted=True,
                    errors_count=0,
                    rubric_applied=bool(rubric_info and rubric_info.get("rubric_loaded")),
                    rubric_path=str(rubric_info["rubric_path"]) if rubric_info else None,
                )
                _emit_counterfactual_decision_effect(
                    action="run_counterfactual_harness",
                    consumer_id="ghost_hands.counterfactual.harness_consumer",
                    activation_mechanism="fractalpus.ghost_hands.counterfactual_harness:run_counterfactual_harness",
                    before="sequential_completed",
                    after="aborted_kill_switch",
                    receipt_id=f"cf_aborted_{mode}",
                    effective=False,
                    detail={"mode": mode, "ok": False, "aborted": True, "errors_count": 0},
                )
                return receipt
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
        if _is_kill_switch_tripped(kill_switch_active, kill_switch_check):
            receipt = CounterfactualReceipt(
                schema_version="1.0",
                mode=mode,
                ok=False,
                aborted=True,
                errors_count=0,
                rubric_applied=bool(rubric_info and rubric_info.get("rubric_loaded")),
                rubric_path=str(rubric_info["rubric_path"]) if rubric_info else None,
            )
            _emit_counterfactual_decision_effect(
                action="run_counterfactual_harness",
                consumer_id="ghost_hands.counterfactual.harness_consumer",
                activation_mechanism="fractalpus.ghost_hands.counterfactual_harness:run_counterfactual_harness",
                before="sequential_completed",
                after="aborted_kill_switch",
                receipt_id=f"cf_aborted_{mode}",
                effective=False,
                detail={"mode": mode, "ok": False, "aborted": True, "errors_count": 0},
            )
            return receipt
        if mode in ("parallel", "both"):
            par_outcomes, par_s = runner(variants=variants, parallel=True, headless=headless)

    seq_receipt: dict[str, Any] | None = None
    par_receipt: dict[str, Any] | None = None
    seq_errors = 0
    par_errors = 0
    seq_theft: int | None = None
    par_theft: int | None = None

    if seq_outcomes is not None and seq_s is not None:
        seq_receipt, seq_correct, seq_fp, seq_fn, seq_errors, seq_theft = _summarize_mode_receipt(
            seq_outcomes, seq_s, expected_ids=expected_ids, rubric_expected=rubric_expected
        )
    if par_outcomes is not None and par_s is not None:
        par_receipt, par_correct, par_fp, par_fn, par_errors, par_theft = _summarize_mode_receipt(
            par_outcomes, par_s, expected_ids=expected_ids, rubric_expected=rubric_expected
        )

    total_theft: int | None
    if mode == "both":
        assert seq_receipt is not None and par_receipt is not None
        assert seq_s is not None and par_s is not None
        primary_rows = par_receipt["variants"]
        primary_duration_s = par_s
        primary_correct = par_correct
        fp = par_fp
        fn = par_fn
        total_errors = seq_errors + par_errors
        if seq_theft is None or par_theft is None:
            total_theft = None
        else:
            total_theft = seq_theft + par_theft
        overall_ok = bool(seq_receipt["ok"] and par_receipt["ok"])
        speedup = (seq_s / max(par_s, 1e-6)) if overall_ok else 0.0
    elif mode == "parallel":
        assert par_receipt is not None and par_s is not None
        primary_rows = par_receipt["variants"]
        primary_duration_s = par_s
        primary_correct = par_correct
        fp = par_fp
        fn = par_fn
        total_errors = par_errors
        total_theft = par_theft
        overall_ok = bool(par_receipt["ok"])
        speedup = 1.0
    else:
        assert seq_receipt is not None and seq_s is not None
        primary_rows = seq_receipt["variants"]
        primary_duration_s = seq_s
        primary_correct = seq_correct
        fp = seq_fp
        fn = seq_fn
        total_errors = seq_errors
        total_theft = seq_theft
        overall_ok = bool(seq_receipt["ok"])
        speedup = 1.0

    outcomes_per_min = (primary_correct / max(primary_duration_s, 1e-6)) * 60.0

    receipt = CounterfactualReceipt(
        schema_version="1.0",
        mode=mode,
        ok=overall_ok,
        errors_count=total_errors,
        correct_outcomes_per_min=outcomes_per_min,
        false_positives=fp,
        false_negatives=fn,
        owned_pid_focus_theft_events=total_theft,
        total_cost=0.0,
        sequential_vs_parallel_speedup=speedup,
        variants=primary_rows,
        rubric_applied=bool(rubric_info and rubric_info.get("rubric_loaded")),
        rubric_path=str(rubric_info["rubric_path"]) if rubric_info else None,
        sequential_duration_s=seq_s,
        parallel_duration_s=par_s,
        sequential_receipt=seq_receipt,
        parallel_receipt=par_receipt,
    )
    receipt_digest = hashlib.sha256(
        json.dumps(
            {
                "mode": mode,
                "ok": overall_ok,
                "errors_count": total_errors,
                "fp": fp,
                "fn": fn,
                "variants": len(primary_rows),
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()[:16]
    _emit_counterfactual_decision_effect(
        action="run_counterfactual_harness",
        consumer_id="ghost_hands.counterfactual.harness_consumer",
        activation_mechanism="fractalpus.ghost_hands.counterfactual_harness:run_counterfactual_harness",
        before="unverified",
        after="ok" if overall_ok else "defects_or_errors",
        receipt_id=f"cf_{mode}_{receipt_digest}",
        effective=(total_errors == 0),
        detail={
            "mode": mode,
            "ok": overall_ok,
            "errors_count": total_errors,
            "false_positives": fp,
            "false_negatives": fn,
            "variant_count": len(primary_rows),
        },
    )
    return receipt


_VISUAL_DEFECT_CATEGORIES = frozenset({"low_contrast", "clipped_overflow", "hidden_control"})
_FUNCTIONAL_DEFECT_CATEGORIES = frozenset(
    {"disabled_control", "duplicate_id", "missing_aria_label", "unbalanced_script"}
)


def _validate_positive_finite_number(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number, got {value!r}.")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ValueError(f"{name} must be a finite positive number, got {value!r}.")
    return numeric


def _as_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    return numeric if math.isfinite(numeric) else None


def _coerce_receipt_dict(
    receipt: CounterfactualReceipt | Mapping[str, Any],
    label: str,
) -> dict[str, Any]:
    if isinstance(receipt, CounterfactualReceipt):
        return receipt.to_dict()
    if isinstance(receipt, Mapping):
        return dict(receipt)
    raise TypeError(f"{label} must be a CounterfactualReceipt or Mapping, got {type(receipt).__name__}.")


def _extract_variant_categories(row: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(row, Mapping):
        return []
    raw = row.get("categories")
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(cat) for cat in raw if cat]


@dataclass(frozen=True)
class CounterfactualABScore:
    """Structured A/B regression verdict comparing candidate vs baseline receipts."""

    schema_version: str
    ok: bool
    critical_checks_ok: bool
    regressed: bool
    monotonic_improvement: bool
    false_positives: int
    false_negatives: int
    errors_count: int
    total_variants: int
    passed_variants: int
    pass_rate: float
    focus_theft_events: int
    sequential_vs_parallel_speedup: float
    visual_regression_count: int
    functional_regression_count: int
    variant_deltas: tuple[dict[str, Any], ...]
    regressions: tuple[str, ...]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": bool(self.ok),
            "critical_checks_ok": bool(self.critical_checks_ok),
            "regressed": bool(self.regressed),
            "monotonic_improvement": bool(self.monotonic_improvement),
            "false_positives": int(self.false_positives),
            "false_negatives": int(self.false_negatives),
            "errors_count": int(self.errors_count),
            "total_variants": int(self.total_variants),
            "passed_variants": int(self.passed_variants),
            "pass_rate": round(float(self.pass_rate), 6),
            "focus_theft_events": int(self.focus_theft_events),
            "sequential_vs_parallel_speedup": round(float(self.sequential_vs_parallel_speedup), 4),
            "visual_regression_count": int(self.visual_regression_count),
            "functional_regression_count": int(self.functional_regression_count),
            "variant_deltas": [dict(delta) for delta in self.variant_deltas],
            "regressions": list(self.regressions),
            "receipt_sha256": str(self.receipt_sha256),
        }


def run_headless_deterministic_counterfactual(
    *,
    variants: Sequence[CounterfactualVariant] = COUNTERFACTUAL_VARIANTS,
    rubric_path: Path | None = None,
    injected_fn_ids: Sequence[str] = (),
    injected_fp_ids: Sequence[str] = (),
    simulated_focus_theft: int = 0,
    parallel_speedup: float = 3.5,
    kill_switch_active: bool = False,
) -> CounterfactualReceipt:
    """Run the counterfactual harness deterministically without Chromium or network."""
    speedup_val = _validate_positive_finite_number("parallel_speedup", parallel_speedup)
    if isinstance(simulated_focus_theft, bool) or not isinstance(simulated_focus_theft, int) or simulated_focus_theft < 0:
        raise ValueError(
            f"simulated_focus_theft must be a non-negative int, got {simulated_focus_theft!r}."
        )

    fn_set = set(injected_fn_ids)
    fp_set = set(injected_fp_ids)

    def _runner(
        *,
        variants: Sequence[CounterfactualVariant],
        parallel: bool,
        headless: bool,
    ) -> tuple[list[VariantOutcome], float]:
        del headless
        count = max(len(variants), 1)
        per_variant_seq_s = 0.05
        seq_total_s = per_variant_seq_s * count
        par_total_s = seq_total_s / speedup_val
        per_variant_duration_s = (par_total_s / count) if parallel else per_variant_seq_s
        total_duration_s = par_total_s if parallel else seq_total_s

        outcomes: list[VariantOutcome] = []
        for idx, variant in enumerate(variants):
            if variant.id in fn_set:
                categories: list[str] = []
                predicted = "pass"
            elif variant.id in fp_set:
                base_categories = _evaluate_variant_dom_defects_impl(variant.html)
                categories = sorted(set(base_categories) | {"injected_false_positive"})
                predicted = "defect"
            else:
                categories = _evaluate_variant_dom_defects_impl(variant.html)
                predicted = "defect" if categories else "pass"

            focus_theft = int(simulated_focus_theft) if (parallel and idx == 0) else 0
            outcomes.append(
                VariantOutcome(
                    id=variant.id,
                    expected=variant.expected,
                    predicted=predicted,
                    passed=(predicted == variant.expected),
                    duration_s=per_variant_duration_s,
                    focus_theft_events=focus_theft,
                    error=None,
                    defect_count=len(categories),
                    categories=categories,
                )
            )
        return outcomes, total_duration_s

    return run_counterfactual_harness(
        mode="both",
        rubric_path=rubric_path,
        headless=True,
        variants=variants,
        runner=_runner,
        kill_switch_active=kill_switch_active,
    )


def score_counterfactual_ab_regression(
    baseline: CounterfactualReceipt | Mapping[str, Any],
    candidate: CounterfactualReceipt | Mapping[str, Any],
    *,
    min_speedup: float = 1.0,
    max_latency_ratio: float = 2.0,
) -> CounterfactualABScore:
    """Compare a candidate counterfactual receipt against a baseline with fail-closed gates."""
    min_speedup_val = _validate_positive_finite_number("min_speedup", min_speedup)
    max_latency_val = _validate_positive_finite_number("max_latency_ratio", max_latency_ratio)

    base_dict = _coerce_receipt_dict(baseline, "baseline")
    cand_dict = _coerce_receipt_dict(candidate, "candidate")

    critical_checks_ok = True
    regressed = False
    regressions: list[str] = []
    variant_deltas: list[dict[str, Any]] = []
    visual_regression_count = 0
    functional_regression_count = 0

    # 1. Aborted check
    if bool(cand_dict.get("aborted", False)):
        regressions.append("counterfactual_candidate_aborted")
        critical_checks_ok = False
        regressed = True

    # 2. Candidate ok flag
    cand_ok = cand_dict.get("ok") is True
    base_ok = base_dict.get("ok") is True
    if not cand_ok:
        regressions.append("counterfactual_candidate_not_ok")
        critical_checks_ok = False
        regressed = True

    # 3. Errors count
    raw_errors = cand_dict.get("errors_count", 0)
    if isinstance(raw_errors, bool) or not isinstance(raw_errors, int):
        errors_count = -1
        regressions.append("counterfactual_errors_present")
        critical_checks_ok = False
        regressed = True
    else:
        errors_count = int(raw_errors)
        if errors_count != 0:
            regressions.append("counterfactual_errors_present")
            critical_checks_ok = False
            regressed = True

    # 4. 0 False Negatives invariant
    raw_fn = cand_dict.get("false_negatives", 0)
    if isinstance(raw_fn, bool) or not isinstance(raw_fn, int):
        false_negatives = -1
        regressions.append("counterfactual_false_negative_detected")
        critical_checks_ok = False
        regressed = True
    else:
        false_negatives = int(raw_fn)
        if false_negatives != 0:
            regressions.append("counterfactual_false_negative_detected")
            critical_checks_ok = False
            regressed = True

    # 5. False Positives invariant
    raw_fp = cand_dict.get("false_positives", 0)
    if isinstance(raw_fp, bool) or not isinstance(raw_fp, int):
        false_positives = -1
        regressions.append("counterfactual_false_positive_detected")
        critical_checks_ok = False
        regressed = True
    else:
        false_positives = int(raw_fp)
        if false_positives != 0:
            regressions.append("counterfactual_false_positive_detected")
            critical_checks_ok = False
            regressed = True

    # 6. Focus theft invariant
    raw_ft = cand_dict.get("owned_pid_focus_theft_events")
    if raw_ft is None or isinstance(raw_ft, bool) or not isinstance(raw_ft, int):
        focus_theft_events = -1
        regressions.append("focus_theft_or_unverified")
        critical_checks_ok = False
        regressed = True
    else:
        focus_theft_events = int(raw_ft)
        if focus_theft_events != 0:
            regressions.append("focus_theft_or_unverified")
            critical_checks_ok = False
            regressed = True

    # 7. Variants extraction and empty check
    base_raw_variants = base_dict.get("variants")
    cand_raw_variants = cand_dict.get("variants")
    base_variants = [v for v in base_raw_variants if isinstance(v, Mapping)] if isinstance(base_raw_variants, (list, tuple)) else []
    cand_variants = [v for v in cand_raw_variants if isinstance(v, Mapping)] if isinstance(cand_raw_variants, (list, tuple)) else []

    total_variants = len(cand_variants)
    passed_variants = sum(1 for row in cand_variants if row.get("pass") is True)
    pass_rate = (passed_variants / total_variants) if total_variants > 0 else 0.0

    base_total = len(base_variants)
    base_passed_count = sum(1 for row in base_variants if row.get("pass") is True)
    base_pass_rate = (base_passed_count / base_total) if base_total > 0 else 0.0

    if total_variants == 0:
        regressions.append("counterfactual_empty_variants")
        critical_checks_ok = False
        regressed = True

    # 8 & 9. Missing baseline variants and per-variant pass->fail regression classification
    base_by_id: dict[str, Mapping[str, Any]] = {}
    for row in base_variants:
        vid = row.get("id")
        if vid is not None:
            base_by_id[str(vid)] = row
    cand_by_id: dict[str, Mapping[str, Any]] = {}
    for row in cand_variants:
        vid = row.get("id")
        if vid is not None:
            cand_by_id[str(vid)] = row

    for vid in sorted(base_by_id.keys()):
        base_row = base_by_id[vid]
        base_pass = base_row.get("pass") is True
        cand_row = cand_by_id.get(vid)
        if cand_row is None:
            regressions.append(f"missing_counterfactual_variant:{vid}")
            critical_checks_ok = False
            regressed = True
            variant_deltas.append(
                {
                    "id": vid,
                    "status": "missing",
                    "baseline_pass": base_pass,
                    "candidate_pass": False,
                    "baseline_predicted": base_row.get("predicted"),
                    "candidate_predicted": None,
                    "expected": base_row.get("expected"),
                    "categories": _extract_variant_categories(base_row),
                    "classification": "missing",
                    "error": "missing_variant",
                }
            )
            continue

        cand_pass = cand_row.get("pass") is True
        if base_pass and not cand_pass:
            cand_error = cand_row.get("error")
            cand_cats = _extract_variant_categories(cand_row)
            base_cats = _extract_variant_categories(base_row)
            # False negatives suppress cand_cats to []; fall back to baseline defect categories.
            cats_for_class = cand_cats if (cand_cats or cand_error is not None) else base_cats
            has_visual = any(cat in _VISUAL_DEFECT_CATEGORIES for cat in cats_for_class)
            has_functional = (
                cand_error is not None
                or any(cat in _FUNCTIONAL_DEFECT_CATEGORIES for cat in cats_for_class)
                or any(cat not in _VISUAL_DEFECT_CATEGORIES for cat in cats_for_class)
                or (not cats_for_class)
            )
            if has_visual:
                visual_regression_count += 1
            if has_functional:
                functional_regression_count += 1
            if has_visual and has_functional:
                classification = "both"
            elif has_visual:
                classification = "visual"
            else:
                classification = "functional"
            regressions.append(f"variant_regressed:{vid}")
            regressed = True
            variant_deltas.append(
                {
                    "id": vid,
                    "status": "regressed",
                    "baseline_pass": True,
                    "candidate_pass": False,
                    "baseline_predicted": base_row.get("predicted"),
                    "candidate_predicted": cand_row.get("predicted"),
                    "expected": cand_row.get("expected", base_row.get("expected")),
                    "categories": cats_for_class,
                    "classification": classification,
                    "error": cand_error,
                }
            )
        elif (not base_pass) and cand_pass:
            variant_deltas.append(
                {
                    "id": vid,
                    "status": "improved",
                    "baseline_pass": False,
                    "candidate_pass": True,
                    "baseline_predicted": base_row.get("predicted"),
                    "candidate_predicted": cand_row.get("predicted"),
                    "expected": cand_row.get("expected", base_row.get("expected")),
                    "categories": _extract_variant_categories(cand_row),
                    "classification": "improvement",
                    "error": None,
                }
            )

    # 10. Pass-rate drop
    if pass_rate + 1e-9 < base_pass_rate:
        regressions.append("counterfactual_pass_rate_drop")
        regressed = True

    # 11. Speedup check in mode == "both"
    cand_mode = str(cand_dict.get("mode") or "")
    cand_speedup_raw = _as_finite_float(cand_dict.get("sequential_vs_parallel_speedup"))
    base_speedup_raw = _as_finite_float(base_dict.get("sequential_vs_parallel_speedup"))
    cand_speedup = 0.0 if cand_speedup_raw is None else cand_speedup_raw
    base_speedup = 0.0 if base_speedup_raw is None else base_speedup_raw
    if cand_mode == "both" and cand_speedup < min_speedup_val:
        regressions.append("counterfactual_speedup_below_min")
        regressed = True

    # 12. Parallel latency ratio check
    base_par_s = _as_finite_float(base_dict.get("parallel_duration_s"))
    cand_par_s = _as_finite_float(cand_dict.get("parallel_duration_s"))
    if (
        base_par_s is not None
        and cand_par_s is not None
        and base_par_s > 0.0
        and cand_par_s > 0.0
        and (cand_par_s / base_par_s) > max_latency_val
    ):
        regressions.append("counterfactual_latency_ratio_exceeded")
        regressed = True

    ok = bool(critical_checks_ok and not regressed)
    if not critical_checks_ok or regressed:
        monotonic_improvement = False
    else:
        monotonic_improvement = bool(
            (pass_rate > base_pass_rate + 1e-9)
            or ((not base_ok) and cand_ok)
            or (cand_mode == "both" and cand_speedup > base_speedup + 1e-9)
            or (
                base_par_s is not None
                and cand_par_s is not None
                and base_par_s > 0.0
                and cand_par_s > 0.0
                and cand_par_s < base_par_s - 1e-9
                and cand_speedup >= base_speedup - 1e-9
            )
        )

    rounded_pass_rate = round(float(pass_rate), 6)
    rounded_speedup = round(float(cand_speedup), 4)
    deltas_tuple = tuple(variant_deltas)
    regressions_tuple = tuple(regressions)

    canonical_payload: dict[str, Any] = {
        "schema_version": "1.0",
        "ok": ok,
        "critical_checks_ok": critical_checks_ok,
        "regressed": regressed,
        "monotonic_improvement": monotonic_improvement,
        "false_positives": false_positives,
        "false_negatives": false_negatives,
        "errors_count": errors_count,
        "total_variants": total_variants,
        "passed_variants": passed_variants,
        "pass_rate": rounded_pass_rate,
        "focus_theft_events": focus_theft_events,
        "sequential_vs_parallel_speedup": rounded_speedup,
        "visual_regression_count": visual_regression_count,
        "functional_regression_count": functional_regression_count,
        "variant_deltas": [dict(delta) for delta in deltas_tuple],
        "regressions": list(regressions_tuple),
    }
    receipt_sha256 = hashlib.sha256(
        json.dumps(canonical_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    score = CounterfactualABScore(
        schema_version="1.0",
        ok=ok,
        critical_checks_ok=critical_checks_ok,
        regressed=regressed,
        monotonic_improvement=monotonic_improvement,
        false_positives=false_positives,
        false_negatives=false_negatives,
        errors_count=errors_count,
        total_variants=total_variants,
        passed_variants=passed_variants,
        pass_rate=rounded_pass_rate,
        focus_theft_events=focus_theft_events,
        sequential_vs_parallel_speedup=rounded_speedup,
        visual_regression_count=visual_regression_count,
        functional_regression_count=functional_regression_count,
        variant_deltas=deltas_tuple,
        regressions=regressions_tuple,
        receipt_sha256=receipt_sha256,
    )
    _emit_counterfactual_decision_effect(
        action="score_counterfactual_ab_regression",
        consumer_id="ghost_hands.counterfactual.ab_regression_consumer",
        activation_mechanism="fractalpus.ghost_hands.counterfactual_harness:score_counterfactual_ab_regression",
        before="unscored",
        after="pass" if ok else "regressed",
        receipt_id=receipt_sha256[:16],
        effective=True,
        detail={
            "ok": ok,
            "regressed": regressed,
            "pass_rate": rounded_pass_rate,
            "regression_count": len(regressions_tuple),
        },
    )
    return score


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus ghost_hands counterfactual",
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
    return 0 if (receipt.ok and receipt.errors_count == 0 and receipt.false_positives == 0 and receipt.false_negatives == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
