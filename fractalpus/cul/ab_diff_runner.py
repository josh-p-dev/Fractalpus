"""Parallel 2-tab CDP A/B visual & behavioral diff runner.

Runs the exact same semantic journey in parallel across two isolated tabs
(``baseline_url`` and ``candidate_url``) inside a single ``OwnedBrowser`` using
flattened CDP sessions (``Target.attachToTarget`` with ``flatten=True``), without
stealing OS window focus.

Blind CoS Assertion JSON Schema
-------------------------------
Top-level JSON object::

    {
      "assertions": [
        {
          "id": "unique-assertion-id",
          "expected_verdict": "PASS",
          "description": "optional human description",
          "check": "optional check name (visibility|dom_state|screenshot|console_errors|network_errors|focus_preservation)",
          "notes": "optional notes"
        }
      ]
    }

Allowed top-level keys:
  - ``assertions`` (required, non-empty list of assertion objects)

Allowed assertion entry keys:
  - ``id`` (required, non-empty unique string)
  - ``expected_verdict`` (required unless ``expected`` is provided)
  - ``expected`` (explicit alias for ``expected_verdict``; mutually exclusive
    with ``expected_verdict``)
  - ``description`` (optional string)
  - ``check`` (optional string)
  - ``notes`` (optional string)

Valid verdict values (normalized case-insensitively):
  - ``"PASS"`` or ``"pass"`` -> ``"PASS"``
  - ``"FAIL"`` or ``"defect"`` -> ``"FAIL"``
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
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
from fractalpus.cul.jev_vision_pyramid import (
    compute_dhash_64,
    dhash_hamming_distance,
)
from fractalpus.cul.visual_pr_gate import compute_image_diff_metrics

SCHEMA_VERSION = "fractalpus.cul.ab_diff.v1"

_ALLOWED_TOP_LEVEL_KEYS = frozenset({"assertions"})
_ALLOWED_ASSERTION_KEYS = frozenset(
    {"id", "expected_verdict", "expected", "description", "check", "notes"}
)
_ALLOWED_CHECK_NAMES = frozenset(
    {
        "visibility",
        "dom_state",
        "screenshot",
        "console_errors",
        "network_errors",
        "focus_preservation",
    }
)
_SUPPORTED_JOURNEY_ACTIONS = frozenset({"wait_ready", "click", "type", "eval", "wait"})


def _no_duplicate_keys_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key {key!r} is not allowed")
        obj[key] = value
    return obj


def _emit_ab_diff_decision_effect(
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
    organ_id = "fractalpus.cul.ab_diff_runner"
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
            phase=f"cul:{action}",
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


def _extract_session_errors(events: Sequence[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Extract (console_errors, network_errors) from CDP event dicts for one session."""
    console_errors: list[str] = []
    network_errors: list[str] = []
    for evt in events:
        method = evt.get("method")
        params = evt.get("params") if isinstance(evt.get("params"), dict) else {}
        if method == "Runtime.consoleAPICalled":
            if params.get("type") == "error":
                args = params.get("args") or []
                parts = [
                    str(a.get("value") if "value" in a else a.get("description", ""))
                    for a in args
                    if isinstance(a, dict)
                ]
                msg = " ".join(p for p in parts if p).strip() or "console.error"
                console_errors.append(msg)
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") if isinstance(params.get("exceptionDetails"), dict) else {}
            exc = details.get("exception") if isinstance(details.get("exception"), dict) else {}
            desc = str(exc.get("description") or details.get("text") or "Runtime.exceptionThrown")
            console_errors.append(desc)
        elif method == "Log.entryAdded":
            entry = params.get("entry") if isinstance(params.get("entry"), dict) else {}
            if entry.get("level") == "error":
                console_errors.append(str(entry.get("text") or "Log.entryAdded error"))
        elif method == "Network.loadingFailed":
            err_text = str(params.get("errorText") or "loadingFailed")
            network_errors.append(f"loadingFailed: {err_text}")
        elif method == "Network.responseReceived":
            resp = params.get("response") if isinstance(params.get("response"), dict) else {}
            status = resp.get("status")
            if isinstance(status, (int, float)) and status >= 400:
                resp_url = str(resp.get("url") or "")
                network_errors.append(f"HTTP {int(status)}: {resp_url}")
    return console_errors, network_errors

DEFAULT_JOURNEY: list[dict[str, Any]] = [{"action": "wait_ready"}]

_VISIBILITY_JS = r"""(() => {
  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const style = window.getComputedStyle(cur);
      if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') {
        return false;
      }
      if (parseFloat(style.opacity || '1') === 0) {
        return false;
      }
      cur = cur.parentElement;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const body = document.body;
  const bodyRect = body ? body.getBoundingClientRect() : { width: 0, height: 0 };
  const bodyVisible = isVisible(body);
  const candidates = Array.from(document.querySelectorAll('button, a, input, select, textarea, [role="button"], h1, h2, h3, main'));
  const visibleCount = candidates.filter(isVisible).length;
  const hiddenCount = candidates.length - visibleCount;
  return {
    body_visible: bodyVisible,
    body_width: bodyRect.width,
    body_height: bodyRect.height,
    interactive_total: candidates.length,
    interactive_visible: visibleCount,
    interactive_hidden: hiddenCount,
  };
})()"""

_DOM_STATE_JS = r"""(() => {
  const body = document.body;
  const text = body ? (body.innerText || '') : '';
  return {
    ready_state: document.readyState || '',
    title: document.title || '',
    url: window.location.href || '',
    text_length: text.length,
    text_preview: text.slice(0, 200),
    element_count: document.querySelectorAll('*').length,
  };
})()"""


def _normalize_verdict(raw: Any, *, entry_id: str, key_name: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(
            f"Assertion {entry_id!r} key {key_name!r} must be a string "
            f"('PASS', 'FAIL', 'pass', or 'defect'), got {type(raw).__name__}"
        )
    token = raw.strip()
    lower = token.lower()
    if lower == "pass":
        return "PASS"
    if lower in ("fail", "defect"):
        return "FAIL"
    raise ValueError(
        f"Assertion {entry_id!r} has invalid {key_name!r} value {raw!r}; "
        "expected 'PASS'/'FAIL' (or 'pass'/'defect')"
    )


def load_blind_assertions(path: Path) -> dict[str, Any]:
    """Load and strictly validate a blind CoS assertion JSON file.

    Fails closed with a descriptive ``ValueError`` if the file is empty,
    invalid JSON, has unexpected keys, duplicate IDs, or ambiguous verdict keys.
    """
    raw_text = Path(path).read_text(encoding="utf-8")
    if not raw_text.strip():
        raise ValueError(f"Blind assertions file is empty: {path}")
    try:
        data = json.loads(raw_text, object_pairs_hook=_no_duplicate_keys_hook)
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in blind assertions file {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(
            f"Blind assertions file {path} must contain a top-level JSON object, "
            f"got {type(data).__name__}"
        )

    received_top = sorted(data.keys())
    unknown_top = sorted(set(data.keys()) - _ALLOWED_TOP_LEVEL_KEYS)
    if unknown_top:
        raise ValueError(
            f"Unexpected top-level keys in blind assertions file {path}: "
            f"expected {sorted(_ALLOWED_TOP_LEVEL_KEYS)}, received {received_top} "
            f"(unknown: {unknown_top})"
        )

    if "assertions" not in data:
        raise ValueError(
            f"Missing required top-level key 'assertions' in {path}: "
            f"expected {sorted(_ALLOWED_TOP_LEVEL_KEYS)}, received {received_top}"
        )

    entries = data["assertions"]
    if not isinstance(entries, list):
        raise ValueError(
            f"Top-level 'assertions' in {path} must be a list, got {type(entries).__name__}"
        )
    if not entries:
        raise ValueError(f"Top-level 'assertions' list in {path} must not be empty")

    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(
                f"Assertion entry at index {idx} in {path} must be an object, "
                f"got {type(entry).__name__}"
            )
        received_keys = sorted(entry.keys())
        unknown_keys = sorted(set(entry.keys()) - _ALLOWED_ASSERTION_KEYS)
        if unknown_keys:
            raise ValueError(
                f"Unexpected keys in assertion entry {idx} of {path}: "
                f"expected subset of {sorted(_ALLOWED_ASSERTION_KEYS)}, "
                f"received {received_keys} (unknown: {unknown_keys})"
            )

        entry_id = entry.get("id")
        if not isinstance(entry_id, str) or not entry_id.strip():
            raise ValueError(
                f"Assertion entry {idx} in {path} must have a non-empty string 'id'"
            )
        clean_id = entry_id.strip()
        if clean_id in seen_ids:
            raise ValueError(f"Duplicate assertion id {clean_id!r} in {path}")
        seen_ids.add(clean_id)

        has_expected_verdict = "expected_verdict" in entry
        has_expected = "expected" in entry
        if has_expected_verdict and has_expected:
            raise ValueError(
                f"Assertion {clean_id!r} in {path} specifies both 'expected_verdict' "
                "and 'expected'; provide only one to avoid ambiguity"
            )
        if not has_expected_verdict and not has_expected:
            raise ValueError(
                f"Assertion {clean_id!r} in {path} must include 'expected_verdict' "
                f"(or alias 'expected'); received keys {received_keys}"
            )

        key_name = "expected_verdict" if has_expected_verdict else "expected"
        verdict = _normalize_verdict(entry[key_name], entry_id=clean_id, key_name=key_name)

        norm_entry: dict[str, Any] = {
            "id": clean_id,
            "expected_verdict": verdict,
        }
        for opt_key in ("description", "check", "notes"):
            if opt_key in entry and entry[opt_key] is not None:
                val = entry[opt_key]
                if not isinstance(val, str):
                    raise ValueError(
                        f"Assertion {clean_id!r} in {path} key {opt_key!r} must be a string, "
                        f"got {type(val).__name__}"
                    )
                if opt_key == "check":
                    clean_check = val.strip()
                    if clean_check not in _ALLOWED_CHECK_NAMES:
                        raise ValueError(
                            f"Assertion {clean_id!r} in {path} has invalid 'check' value "
                            f"{val!r}; expected one of {sorted(_ALLOWED_CHECK_NAMES)}"
                        )
                    norm_entry[opt_key] = clean_check
                else:
                    norm_entry[opt_key] = val
        normalized.append(norm_entry)

    return {"assertions": normalized, "path": str(path)}


def load_journey(path: Path | None) -> list[dict[str, Any]]:
    """Load and validate an optional semantic journey JSON file."""
    if path is None:
        return list(DEFAULT_JOURNEY)
    raw_text = Path(path).read_text(encoding="utf-8")
    if not raw_text.strip():
        raise ValueError(f"Journey file is empty: {path}")
    data = json.loads(raw_text)
    if isinstance(data, dict) and "steps" in data:
        steps = data["steps"]
    elif isinstance(data, list):
        steps = data
    else:
        raise ValueError(
            f"Journey file {path} must be a list of step objects or an object with 'steps'"
        )
    if not isinstance(steps, list) or not steps:
        raise ValueError(f"Journey steps in {path} must be a non-empty list")
    validated: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"Journey step {idx} in {path} must be an object")
        action = str(step.get("action", "")).strip()
        if action not in _SUPPORTED_JOURNEY_ACTIONS:
            raise ValueError(
                f"Unsupported journey action {action!r} at step {idx}; "
                f"expected one of {sorted(_SUPPORTED_JOURNEY_ACTIONS)}"
            )
        validated.append(dict(step))
    return validated


@dataclass
class TabSnapshot:
    """Captured visual, DOM, console, network, and focus state for one tab."""

    url: str
    role: str
    visibility: dict[str, Any] = field(default_factory=dict)
    dom_state: dict[str, Any] = field(default_factory=dict)
    screenshot_sha256: str = ""
    screenshot_bytes: int = 0
    screenshot_dhash: str = ""
    screenshot_png_bytes: bytes | None = None
    console_errors: list[str] = field(default_factory=list)
    network_errors: list[str] = field(default_factory=list)
    focus_stolen: int = 0
    duration_s: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("screenshot_png_bytes", None)
        return data


@dataclass
class ABDiffReceipt:
    """Structured A/B diff verification receipt."""

    schema_version: str
    verdict: str
    ok: bool
    baseline_url: str
    candidate_url: str
    focus_stolen: int
    checks: dict[str, dict[str, Any]]
    regressions: list[dict[str, Any]]
    assertions_applied: int
    assertions_path: str | None
    assertion_results: list[dict[str, Any]]
    baseline_snapshot: TabSnapshot
    candidate_snapshot: TabSnapshot

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "verdict": self.verdict,
            "ok": self.ok,
            "baseline_url": self.baseline_url,
            "candidate_url": self.candidate_url,
            "focus_stolen": self.focus_stolen,
            "checks": self.checks,
            "regressions": self.regressions,
            "assertions_applied": self.assertions_applied,
            "assertions_path": self.assertions_path,
            "assertion_results": self.assertion_results,
            "baseline_snapshot": self.baseline_snapshot.to_dict(),
            "candidate_snapshot": self.candidate_snapshot.to_dict(),
        }


def compare_tab_snapshots(
    baseline: TabSnapshot,
    candidate: TabSnapshot,
    *,
    assertions: dict[str, Any] | None = None,
    dhash_max_hamming: int = 4,
) -> ABDiffReceipt:
    """Pure comparison of baseline and candidate tab snapshots."""
    regressions: list[dict[str, Any]] = []
    checks: dict[str, dict[str, Any]] = {}

    if baseline.error or candidate.error:
        regressions.append(
            {
                "check": "tab_error",
                "message": "One or both tabs encountered an execution error.",
                "baseline": baseline.error,
                "candidate": candidate.error,
            }
        )
        checks["tab_error"] = {
            "ok": False,
            "baseline": baseline.error,
            "candidate": candidate.error,
        }

    # 1. Visibility check (computed style + ancestor walk + bounding rect)
    vis_missing = not baseline.visibility or not candidate.visibility
    base_vis_ok = bool(baseline.visibility.get("body_visible", False))
    cand_vis_ok = bool(candidate.visibility.get("body_visible", False))
    base_vis_count = int(baseline.visibility.get("interactive_visible", 0) or 0)
    cand_vis_count = int(candidate.visibility.get("interactive_visible", 0) or 0)
    vis_regressed = vis_missing or (base_vis_ok and not cand_vis_ok) or (cand_vis_count < base_vis_count)
    checks["visibility"] = {
        "ok": not vis_regressed,
        "baseline": baseline.visibility,
        "candidate": candidate.visibility,
    }
    if vis_regressed:
        regressions.append(
            {
                "check": "visibility",
                "message": (
                    "Visibility probe data missing."
                    if vis_missing
                    else "Candidate tab lost visibility compared to baseline."
                ),
                "baseline": baseline.visibility,
                "candidate": candidate.visibility,
            }
        )

    # 2. DOM state check
    dom_missing = not baseline.dom_state or not candidate.dom_state
    base_ready = str(baseline.dom_state.get("ready_state", ""))
    cand_ready = str(candidate.dom_state.get("ready_state", ""))
    base_text_len = int(baseline.dom_state.get("text_length", 0) or 0)
    cand_text_len = int(candidate.dom_state.get("text_length", 0) or 0)
    base_elems = int(baseline.dom_state.get("element_count", 0) or 0)
    cand_elems = int(candidate.dom_state.get("element_count", 0) or 0)
    cand_steps = candidate.dom_state.get("steps") or []
    step_failed = any(isinstance(s, dict) and s.get("ok") is False for s in cand_steps)
    dom_regressed = (
        dom_missing
        or step_failed
        or (base_ready == "complete" and cand_ready != "complete")
        or (base_text_len > 0 and cand_text_len == 0)
        or (base_elems > 0 and cand_elems == 0)
    )
    checks["dom_state"] = {
        "ok": not dom_regressed,
        "baseline": baseline.dom_state,
        "candidate": candidate.dom_state,
        "text_length_delta": cand_text_len - base_text_len,
        "element_count_delta": cand_elems - base_elems,
    }
    if dom_regressed:
        regressions.append(
            {
                "check": "dom_state",
                "message": (
                    "DOM state probe data missing."
                    if dom_missing
                    else "Candidate DOM state regressed compared to baseline."
                ),
                "baseline": baseline.dom_state,
                "candidate": candidate.dom_state,
            }
        )

    # 3. Screenshot SHA-256 + 64-bit dHash perceptual short-circuit (fail closed if empty)
    ss_same = bool(
        baseline.screenshot_sha256
        and candidate.screenshot_sha256
        and baseline.screenshot_sha256 == candidate.screenshot_sha256
    )
    ss_missing = baseline.screenshot_bytes <= 0 or candidate.screenshot_bytes <= 0
    dhash_hamming: int | None = None
    perceptual_match = ss_same
    short_circuited = ss_same
    short_circuit_reason = "exact_sha256_match" if ss_same else "frame_changed"
    baseline_dhash = baseline.screenshot_dhash or None
    candidate_dhash = candidate.screenshot_dhash or None
    diff_metrics: dict[str, Any] | None = None

    if baseline.screenshot_png_bytes is not None and candidate.screenshot_png_bytes is not None:
        try:
            diff_metrics = compute_image_diff_metrics(
                baseline.screenshot_png_bytes,
                candidate.screenshot_png_bytes,
                dhash_max_hamming=dhash_max_hamming,
            )
            dhash_hamming = diff_metrics.get("dhash_hamming")
            baseline_dhash = diff_metrics.get("baseline_dhash") or baseline_dhash
            candidate_dhash = diff_metrics.get("candidate_dhash") or candidate_dhash
            short_circuited = bool(diff_metrics.get("short_circuited", False))
            short_circuit_reason = str(diff_metrics.get("short_circuit_reason", short_circuit_reason))
            perceptual_match = ss_same or (
                dhash_hamming is not None
                and dhash_hamming <= dhash_max_hamming
                and not bool(diff_metrics.get("blank_frame_collapse", False))
                and not bool(diff_metrics.get("dimension_mismatch", False))
            )
        except (ValueError, OSError):
            diff_metrics = None
    elif baseline.screenshot_dhash and candidate.screenshot_dhash:
        try:
            dhash_hamming = dhash_hamming_distance(
                baseline.screenshot_dhash, candidate.screenshot_dhash
            )
            if not ss_same and dhash_hamming <= dhash_max_hamming:
                perceptual_match = True
                short_circuited = True
                short_circuit_reason = "dhash_near_match"
        except ValueError:
            dhash_hamming = None

    screenshot_check: dict[str, Any] = {
        "ok": not ss_missing,
        "identical": ss_same,
        "baseline_sha256": baseline.screenshot_sha256,
        "candidate_sha256": candidate.screenshot_sha256,
        "baseline_bytes": baseline.screenshot_bytes,
        "candidate_bytes": candidate.screenshot_bytes,
        "dhash_hamming": dhash_hamming,
        "perceptual_match": perceptual_match,
        "short_circuited": short_circuited,
        "short_circuit_reason": short_circuit_reason,
        "baseline_dhash": baseline_dhash,
        "candidate_dhash": candidate_dhash,
    }
    if diff_metrics is not None:
        screenshot_check["diff_metrics"] = diff_metrics
    checks["screenshot"] = screenshot_check
    if ss_missing:
        regressions.append(
            {
                "check": "screenshot",
                "message": "Screenshot capture failed or was empty on one or both tabs.",
                "baseline": baseline.screenshot_bytes,
                "candidate": candidate.screenshot_bytes,
            }
        )

    # 4. Console errors check
    new_console = len(candidate.console_errors) > len(baseline.console_errors)
    checks["console_errors"] = {
        "ok": not new_console,
        "baseline_count": len(baseline.console_errors),
        "candidate_count": len(candidate.console_errors),
        "baseline": list(baseline.console_errors),
        "candidate": list(candidate.console_errors),
    }
    if new_console:
        regressions.append(
            {
                "check": "console_errors",
                "message": "Candidate emitted more console errors than baseline.",
                "baseline": list(baseline.console_errors),
                "candidate": list(candidate.console_errors),
            }
        )

    # 5. Network errors check
    new_network = len(candidate.network_errors) > len(baseline.network_errors)
    checks["network_errors"] = {
        "ok": not new_network,
        "baseline_count": len(baseline.network_errors),
        "candidate_count": len(candidate.network_errors),
        "baseline": list(baseline.network_errors),
        "candidate": list(candidate.network_errors),
    }
    if new_network:
        regressions.append(
            {
                "check": "network_errors",
                "message": "Candidate emitted more network errors than baseline.",
                "baseline": list(baseline.network_errors),
                "candidate": list(candidate.network_errors),
            }
        )

    # 6. Focus preservation check
    total_focus_stolen = int(baseline.focus_stolen) + int(candidate.focus_stolen)
    focus_ok = total_focus_stolen == 0
    checks["focus_preservation"] = {
        "ok": focus_ok,
        "focus_stolen": total_focus_stolen,
        "baseline_focus_stolen": int(baseline.focus_stolen),
        "candidate_focus_stolen": int(candidate.focus_stolen),
    }
    if not focus_ok:
        regressions.append(
            {
                "check": "focus_preservation",
                "message": "OS window focus was stolen during the A/B diff run.",
                "baseline": int(baseline.focus_stolen),
                "candidate": int(candidate.focus_stolen),
            }
        )

    detected_verdict = "PASS" if not regressions else "FAIL"

    # Score blind assertions against detected checks/verdict without leaking expectations.
    try:
        assertion_results: list[dict[str, Any]] = []
        assertions_path: str | None = None
        if assertions is not None:
            assertions_path = assertions.get("path")
            for entry in assertions.get("assertions", []):
                expected = str(entry["expected_verdict"])
                check_name = entry.get("check")
                if check_name is not None:
                    if check_name not in checks:
                        raise ValueError(
                            f"Assertion {entry['id']!r} references unknown check {check_name!r}; "
                            f"expected one of {sorted(_ALLOWED_CHECK_NAMES)}"
                        )
                    actual = "PASS" if checks[check_name]["ok"] else "FAIL"
                else:
                    actual = detected_verdict
                passed = actual == expected
                assertion_results.append(
                    {
                        "id": entry["id"],
                        "check": check_name,
                        "expected_verdict": expected,
                        "actual_verdict": actual,
                        "passed": passed,
                    }
                )

        all_assertions_passed = all(r["passed"] for r in assertion_results)
        final_verdict = "PASS" if (not regressions and all_assertions_passed) else "FAIL"

        receipt = ABDiffReceipt(
            schema_version=SCHEMA_VERSION,
            verdict=final_verdict,
            ok=(final_verdict == "PASS"),
            baseline_url=baseline.url,
            candidate_url=candidate.url,
            focus_stolen=total_focus_stolen,
            checks=checks,
            regressions=regressions,
            assertions_applied=len(assertion_results),
            assertions_path=assertions_path,
            assertion_results=assertion_results,
            baseline_snapshot=baseline,
            candidate_snapshot=candidate,
        )
    except Exception:
        _emit_ab_diff_decision_effect(
            action="compare_tab_snapshots",
            consumer_id="cul.ab_diff.verdict_consumer",
            activation_mechanism="fractalpus/cul/ab_diff_runner.py:compare_tab_snapshots",
            before="uncompared_snapshots",
            after="comparison_error",
            receipt_id=hashlib.sha256(
                f"{baseline.url}|{candidate.url}|error".encode("utf-8")
            ).hexdigest()[:12],
            effective=False,
            crashed=True,
        )
        raise

    digest = hashlib.sha256(
        f"{baseline.url}|{candidate.url}|{final_verdict}|{len(regressions)}".encode("utf-8")
    ).hexdigest()[:12]
    _emit_ab_diff_decision_effect(
        action="compare_tab_snapshots",
        consumer_id="cul.ab_diff.verdict_consumer",
        activation_mechanism="fractalpus/cul/ab_diff_runner.py:compare_tab_snapshots",
        before="uncompared_snapshots",
        after=f"verdict:{final_verdict}",
        receipt_id=f"ab_diff:{digest}",
        effective=True,
        detail={
            "verdict": final_verdict,
            "regressions": len(regressions),
            "assertions_applied": len(assertion_results),
            "focus_stolen": total_focus_stolen,
        },
    )
    return receipt


async def _run_tab_journey(
    manager: CDPChannelManager,
    session_id: str,
    url: str,
    role: str,
    journey: list[dict[str, Any]],
    *,
    timeout: float,
    browser_pid: int | None,
    initial_hwnd: int | None,
    events_by_session: dict[str, list[dict[str, Any]]] | None = None,
    screenshot_format: str = "jpeg",
    jpeg_quality: int = 80,
) -> TabSnapshot:
    started = time.monotonic()
    console_errors: list[str] = []
    network_errors: list[str] = []
    step_snapshots: list[dict[str, Any]] = []
    focus_stolen = 0
    error: str | None = None
    visibility: dict[str, Any] = {}
    dom_state: dict[str, Any] = {}
    screenshot_sha256 = ""
    screenshot_bytes = 0
    screenshot_dhash = ""
    screenshot_png_bytes: bytes | None = None

    def _check_focus() -> None:
        nonlocal focus_stolen
        if browser_pid is None:
            return
        cur_hwnd = get_foreground_window()
        if cur_hwnd is None or cur_hwnd == initial_hwnd:
            return
        if get_window_pid(cur_hwnd) == browser_pid:
            focus_stolen += 1

    try:
        await manager.send_command(session_id, "Page.enable", timeout=timeout)
        await manager.send_command(session_id, "Runtime.enable", timeout=timeout)
        await manager.send_command(session_id, "Log.enable", timeout=timeout)
        await manager.send_command(session_id, "Network.enable", timeout=timeout)
        nav_resp = await manager.send_command(
            session_id, "Page.navigate", {"url": url}, timeout=timeout
        )
        nav_err = (nav_resp.get("result") or {}).get("errorText")
        if nav_err:
            raise RuntimeError(f"Page.navigate failed for {url!r}: {nav_err}")

        for step in journey:
            action = str(step.get("action", "")).strip()
            if action == "wait_ready":
                deadline = time.monotonic() + timeout
                ready_val: Any = None
                while time.monotonic() < deadline:
                    resp = await manager.send_command(
                        session_id,
                        "Runtime.evaluate",
                        {"expression": "document.readyState", "returnByValue": True},
                        timeout=timeout,
                    )
                    eval_result = resp.get("result") or {}
                    if "exceptionDetails" in eval_result:
                        raise RuntimeError(
                            f"Runtime.evaluate exception during wait_ready: {eval_result['exceptionDetails']}"
                        )
                    ready_val = (eval_result.get("result") or {}).get("value")
                    if ready_val == "complete":
                        break
                    await asyncio.sleep(0.05)
                if ready_val != "complete":
                    raise RuntimeError(
                        f"Timed out waiting for document.readyState == 'complete' (got {ready_val!r})"
                    )
            elif action == "wait":
                seconds = float(step.get("seconds", 0.1))
                await asyncio.sleep(max(0.0, seconds))
            elif action == "click":
                selector = str(step.get("selector", ""))
                expr = (
                    f"(() => {{ const el = document.querySelector({json.dumps(selector)}); "
                    "if (!el) return false; el.click(); return true; })()"
                )
                resp = await manager.send_command(
                    session_id,
                    "Runtime.evaluate",
                    {"expression": expr, "returnByValue": True},
                    timeout=timeout,
                )
                eval_result = resp.get("result") or {}
                if "exceptionDetails" in eval_result:
                    raise RuntimeError(
                        f"Journey click raised JS exception for {selector!r}: {eval_result['exceptionDetails']}"
                    )
                ok = bool((eval_result.get("result") or {}).get("value"))
                step_snapshots.append({"action": "click", "selector": selector, "ok": ok})
                if not ok:
                    raise RuntimeError(f"Journey click failed: selector {selector!r} not found")
            elif action == "type":
                selector = str(step.get("selector", ""))
                text = str(step.get("text", ""))
                expr = (
                    f"(() => {{ const el = document.querySelector({json.dumps(selector)}); "
                    f"if (!el) return false; el.value = {json.dumps(text)}; "
                    "el.dispatchEvent(new Event('input', {bubbles: true})); "
                    "el.dispatchEvent(new Event('change', {bubbles: true})); return true; })()"
                )
                resp = await manager.send_command(
                    session_id,
                    "Runtime.evaluate",
                    {"expression": expr, "returnByValue": True},
                    timeout=timeout,
                )
                eval_result = resp.get("result") or {}
                if "exceptionDetails" in eval_result:
                    raise RuntimeError(
                        f"Journey type raised JS exception for {selector!r}: {eval_result['exceptionDetails']}"
                    )
                ok = bool((eval_result.get("result") or {}).get("value"))
                step_snapshots.append({"action": "type", "selector": selector, "ok": ok})
                if not ok:
                    raise RuntimeError(f"Journey type failed: selector {selector!r} not found")
            elif action == "eval":
                expression = str(step.get("expression", "null"))
                resp = await manager.send_command(
                    session_id,
                    "Runtime.evaluate",
                    {"expression": expression, "returnByValue": True},
                    timeout=timeout,
                )
                eval_result = resp.get("result") or {}
                if "exceptionDetails" in eval_result:
                    raise RuntimeError(
                        f"Journey eval raised JS exception: {eval_result['exceptionDetails']}"
                    )
                val = (eval_result.get("result") or {}).get("value")
                step_snapshots.append({"action": "eval", "value": val})
            _check_focus()

        vis_resp = await manager.send_command(
            session_id,
            "Runtime.evaluate",
            {"expression": _VISIBILITY_JS, "returnByValue": True},
            timeout=timeout,
        )
        vis_result = vis_resp.get("result") or {}
        if "exceptionDetails" in vis_result:
            raise RuntimeError(f"Visibility probe raised JS exception: {vis_result['exceptionDetails']}")
        vis_val = (vis_result.get("result") or {}).get("value")
        if not isinstance(vis_val, dict) or not vis_val:
            raise RuntimeError(f"Visibility probe returned empty/malformed payload: {vis_val!r}")
        visibility = vis_val

        dom_resp = await manager.send_command(
            session_id,
            "Runtime.evaluate",
            {"expression": _DOM_STATE_JS, "returnByValue": True},
            timeout=timeout,
        )
        dom_result = dom_resp.get("result") or {}
        if "exceptionDetails" in dom_result:
            raise RuntimeError(f"DOM state probe raised JS exception: {dom_result['exceptionDetails']}")
        dom_val = (dom_result.get("result") or {}).get("value")
        if not isinstance(dom_val, dict) or not dom_val:
            raise RuntimeError(f"DOM state probe returned empty/malformed payload: {dom_val!r}")
        dom_state = dict(dom_val)
        preview = str(dom_state.pop("text_preview", ""))
        dom_state["text_sha256"] = hashlib.sha256(preview.encode("utf-8")).hexdigest()
        if step_snapshots:
            dom_state["steps"] = step_snapshots

        if screenshot_format.lower() in {"jpeg", "jpg"}:
            capture_params: dict[str, Any] = {"format": "jpeg", "quality": int(jpeg_quality)}
        else:
            capture_params = {"format": "png"}
        ss_resp = await manager.send_command(
            session_id,
            "Page.captureScreenshot",
            capture_params,
            timeout=timeout,
        )
        ss_b64 = ss_resp.get("result", {}).get("data")
        if not (isinstance(ss_b64, str) and ss_b64):
            raise RuntimeError("Page.captureScreenshot returned empty payload")
        raw = base64.b64decode(ss_b64)
        screenshot_bytes = len(raw)
        screenshot_sha256 = hashlib.sha256(raw).hexdigest()
        screenshot_png_bytes = raw
        try:
            screenshot_dhash = compute_dhash_64(raw)
        except (ValueError, OSError):
            try:
                from fractalpus.cul.visual_pr_gate import (
                    _decode_image_rgb_from_bytes,
                    encode_png_rgb,
                )

                w, h, rgb = _decode_image_rgb_from_bytes(raw)
                screenshot_dhash = compute_dhash_64(encode_png_rgb(w, h, rgb))
            except (ValueError, OSError):
                screenshot_dhash = ""

        _check_focus()
    except Exception as exc:
        error = str(exc)

    if events_by_session is not None:
        c_errs, n_errs = _extract_session_errors(events_by_session.get(session_id, ()))
        console_errors.extend(c_errs)
        network_errors.extend(n_errs)

    return TabSnapshot(
        url=url,
        role=role,
        visibility=visibility,
        dom_state=dom_state,
        screenshot_sha256=screenshot_sha256,
        screenshot_bytes=screenshot_bytes,
        screenshot_dhash=screenshot_dhash,
        screenshot_png_bytes=screenshot_png_bytes,
        console_errors=console_errors,
        network_errors=network_errors,
        focus_stolen=focus_stolen,
        duration_s=round(time.monotonic() - started, 4),
        error=error,
    )


async def _run_live_two_tab(
    baseline_url: str,
    candidate_url: str,
    journey: list[dict[str, Any]],
    *,
    headless: bool = True,
    timeout: float = 15.0,
    screenshot_format: str = "jpeg",
    jpeg_quality: int = 80,
) -> tuple[TabSnapshot, TabSnapshot]:
    if not find_chromium_executable():
        raise RuntimeError("No Chromium/Chrome/Edge executable found on this host")
    if not has_websockets():
        raise RuntimeError("The 'websockets' package is required for live CDP A/B diff")

    initial_hwnd = get_foreground_window()
    with OwnedBrowser(headless=headless, startup_timeout=timeout) as browser:
        events_by_session: dict[str, list[dict[str, Any]]] = {}

        def _on_event(msg: dict[str, Any]) -> None:
            sid = msg.get("sessionId")
            if isinstance(sid, str) and sid:
                events_by_session.setdefault(sid, []).append(msg)

        async with WebSocketCDPTransport(
            browser.browser_ws_url,
            connect_timeout=timeout,
            command_timeout=timeout,
            event_handler=_on_event,
        ) as transport:
            base_ctx_id: str | None = None
            cand_ctx_id: str | None = None
            try:
                base_ctx = await transport.send(
                    {"id": 899001, "method": "Target.createBrowserContext", "params": {}}
                )
                cand_ctx = await transport.send(
                    {"id": 899002, "method": "Target.createBrowserContext", "params": {}}
                )
                base_ctx_id = str(base_ctx["result"]["browserContextId"])
                cand_ctx_id = str(cand_ctx["result"]["browserContextId"])

                base_target = await transport.send(
                    {
                        "id": 899003,
                        "method": "Target.createTarget",
                        "params": {"url": "about:blank", "browserContextId": base_ctx_id},
                    }
                )
                cand_target = await transport.send(
                    {
                        "id": 899004,
                        "method": "Target.createTarget",
                        "params": {"url": "about:blank", "browserContextId": cand_ctx_id},
                    }
                )
                base_tid = str(base_target["result"]["targetId"])
                cand_tid = str(cand_target["result"]["targetId"])

                attach_base = await transport.send(
                    {
                        "id": 900001,
                        "method": "Target.attachToTarget",
                        "params": {"targetId": base_tid, "flatten": True},
                    }
                )
                attach_cand = await transport.send(
                    {
                        "id": 900002,
                        "method": "Target.attachToTarget",
                        "params": {"targetId": cand_tid, "flatten": True},
                    }
                )
                base_sid = str(attach_base["result"]["sessionId"])
                cand_sid = str(attach_cand["result"]["sessionId"])

                allowlist = TargetAllowlist(
                    allowed_target_ids=(base_tid, cand_tid),
                    allow_all_origins=True,
                )
                manager = CDPChannelManager(transport, allowlist)
                manager.register_tab(base_tid, base_sid, baseline_url, url=baseline_url)
                manager.register_tab(cand_tid, cand_sid, candidate_url, url=candidate_url)

                base_snap, cand_snap = await asyncio.gather(
                    _run_tab_journey(
                        manager,
                        base_sid,
                        baseline_url,
                        "baseline",
                        journey,
                        timeout=timeout,
                        browser_pid=browser.pid,
                        initial_hwnd=initial_hwnd,
                        events_by_session=events_by_session,
                        screenshot_format=screenshot_format,
                        jpeg_quality=jpeg_quality,
                    ),
                    _run_tab_journey(
                        manager,
                        cand_sid,
                        candidate_url,
                        "candidate",
                        journey,
                        timeout=timeout,
                        browser_pid=browser.pid,
                        initial_hwnd=initial_hwnd,
                        events_by_session=events_by_session,
                        screenshot_format=screenshot_format,
                        jpeg_quality=jpeg_quality,
                    ),
                )
                return base_snap, cand_snap
            finally:
                for idx, ctx_id in enumerate((base_ctx_id, cand_ctx_id)):
                    if ctx_id:
                        try:
                            await transport.send(
                                {
                                    "id": 899900 + idx,
                                    "method": "Target.disposeBrowserContext",
                                    "params": {"browserContextId": ctx_id},
                                }
                            )
                        except Exception:
                            pass


RunnerCallback = Callable[..., Any]


async def run_ab_diff(
    baseline_url: str,
    candidate_url: str,
    *,
    assertions_path: Path | None = None,
    journey_path: Path | None = None,
    headless: bool = True,
    timeout: float = 15.0,
    runner: RunnerCallback | None = None,
    screenshots_dir: Path | str | None = None,
    screenshot_format: str = "jpeg",
    jpeg_quality: int = 80,
) -> ABDiffReceipt:
    """Run a parallel 2-tab CDP A/B diff and return a structured receipt."""
    try:
        validated_dir: Path | None = None
        if screenshots_dir is not None:
            from fractalpus.cul.visual_qa_runner import (
                enforce_capture_ring_buffer,
                validate_private_capture_path,
                write_capture_metadata,
            )

            validated_dir = validate_private_capture_path(screenshots_dir)

        assertions = load_blind_assertions(Path(assertions_path)) if assertions_path else None
        journey = load_journey(Path(journey_path) if journey_path else None)

        if runner is not None:
            result = runner(
                baseline_url,
                candidate_url,
                journey,
                headless=headless,
                timeout=timeout,
            )
            if asyncio.iscoroutine(result):
                baseline_snap, candidate_snap = await result
            else:
                baseline_snap, candidate_snap = result
        else:
            baseline_snap, candidate_snap = await _run_live_two_tab(
                baseline_url,
                candidate_url,
                journey,
                headless=headless,
                timeout=timeout,
                screenshot_format=screenshot_format,
                jpeg_quality=jpeg_quality,
            )

        if validated_dir is not None:
            validated_dir.mkdir(parents=True, exist_ok=True)
            fmt_is_jpeg = screenshot_format.lower() in {"jpeg", "jpg"}
            for name, snap in (("baseline", baseline_snap), ("candidate", candidate_snap)):
                raw = snap.screenshot_png_bytes
                if not raw:
                    continue
                if raw.startswith(b"\xff\xd8\xff"):
                    ext, codec, qual = "jpg", "jpeg", int(jpeg_quality)
                elif raw.startswith(b"\x89PNG"):
                    ext, codec, qual = "png", "png", None
                elif fmt_is_jpeg:
                    ext, codec, qual = "jpg", "jpeg", int(jpeg_quality)
                else:
                    ext, codec, qual = "png", "png", None
                out_path = validated_dir / f"{name}.{ext}"
                out_path.write_bytes(raw)
                write_capture_metadata(
                    out_path,
                    capture_root=validated_dir,
                    codec=codec,
                    quality=qual,
                )
            enforce_capture_ring_buffer(validated_dir)

        receipt = compare_tab_snapshots(baseline_snap, candidate_snap, assertions=assertions)
    except Exception:
        _emit_ab_diff_decision_effect(
            action="run_ab_diff",
            consumer_id="cul.ab_diff.receipt_consumer",
            activation_mechanism="fractalpus/cul/ab_diff_runner.py:run_ab_diff",
            before="pending_ab_diff",
            after="run_error",
            receipt_id=hashlib.sha256(
                f"{baseline_url}|{candidate_url}|error".encode("utf-8")
            ).hexdigest()[:12],
            effective=False,
            crashed=True,
        )
        raise

    digest = hashlib.sha256(
        f"{baseline_url}|{candidate_url}|{receipt.verdict}|{len(receipt.regressions)}".encode(
            "utf-8"
        )
    ).hexdigest()[:12]
    _emit_ab_diff_decision_effect(
        action="run_ab_diff",
        consumer_id="cul.ab_diff.receipt_consumer",
        activation_mechanism="fractalpus/cul/ab_diff_runner.py:run_ab_diff",
        before="pending_ab_diff",
        after=f"receipt:{receipt.verdict}",
        receipt_id=f"ab_diff:{digest}",
        effective=True,
        detail={
            "verdict": receipt.verdict,
            "regressions": len(receipt.regressions),
            "assertions_applied": receipt.assertions_applied,
            "focus_stolen": receipt.focus_stolen,
            "headless": bool(headless),
        },
    )
    return receipt


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus cul ab-diff",
        description="Run a parallel 2-tab CDP A/B visual & behavioral diff.",
    )
    parser.add_argument("--baseline-url", required=True, help="Baseline URL for tab A.")
    parser.add_argument("--candidate-url", required=True, help="Candidate URL for tab B.")
    parser.add_argument(
        "--assertions-path",
        "--rubric-path",
        dest="assertions_path",
        default=None,
        help="Optional blind CoS assertions JSON path (alias: --rubric-path).",
    )
    parser.add_argument(
        "--journey-path",
        dest="journey_path",
        default=None,
        help="Optional semantic journey JSON path.",
    )
    parser.add_argument(
        "--output",
        dest="output",
        default=None,
        help="Optional path to write the JSON receipt.",
    )
    parser.add_argument(
        "--screenshots-dir",
        dest="screenshots_dir",
        default=None,
        help="Optional private directory to persist baseline/candidate captures with metadata.",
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
        help="Run Chromium off-screen instead of headless.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="Per-tab command/navigation timeout in seconds (default: 15.0).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit receipt JSON to stdout.",
    )
    return parser


def _classify_cli_error(exc: BaseException) -> str:
    if isinstance(exc, FileNotFoundError):
        return "file_not_found"
    if isinstance(exc, PermissionError):
        return "permission_denied"
    if isinstance(exc, IsADirectoryError):
        return "is_a_directory"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, OSError):
        return "os_error"
    if isinstance(exc, (json.JSONDecodeError, ValueError)):
        return "invalid_input"
    return "runtime_error"


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    try:
        receipt = asyncio.run(
            run_ab_diff(
                str(args.baseline_url),
                str(args.candidate_url),
                assertions_path=Path(args.assertions_path) if args.assertions_path else None,
                journey_path=Path(args.journey_path) if args.journey_path else None,
                headless=bool(args.headless),
                timeout=float(args.timeout),
                screenshots_dir=Path(args.screenshots_dir) if args.screenshots_dir else None,
            )
        )
        payload = receipt.to_dict()
        if args.output:
            out_path = Path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except Exception as exc:
        _emit_ab_diff_decision_effect(
            action="main",
            consumer_id="cul.ab_diff.cli_output_consumer",
            activation_mechanism="fractalpus/cul/ab_diff_runner.py:main",
            before="cli_invoked",
            after="cli_error",
            receipt_id=hashlib.sha256(
                f"{args.baseline_url}|{args.candidate_url}|cli_error".encode("utf-8")
            ).hexdigest()[:12],
            effective=False,
            crashed=True,
        )
        err_payload: dict[str, Any] = {
            "ok": False,
            "verdict": "FAIL",
            "error": _classify_cli_error(exc),
            "detail": str(exc),
        }
        filename = getattr(exc, "filename", None)
        if filename is not None:
            err_payload["path"] = str(filename)
        if args.json:
            print(json.dumps(err_payload))
        else:
            print(json.dumps(err_payload), file=sys.stderr)
        return 1

    _emit_ab_diff_decision_effect(
        action="main",
        consumer_id="cul.ab_diff.cli_output_consumer",
        activation_mechanism="fractalpus/cul/ab_diff_runner.py:main",
        before="cli_invoked",
        after=f"cli_verdict:{receipt.verdict}",
        receipt_id=hashlib.sha256(
            f"{args.baseline_url}|{args.candidate_url}|{receipt.verdict}".encode("utf-8")
        ).hexdigest()[:12],
        effective=True,
        detail={
            "verdict": receipt.verdict,
            "regressions": len(receipt.regressions),
            "output_written": bool(args.output),
        },
    )
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"ab-diff verdict={receipt.verdict} "
            f"regressions={len(receipt.regressions)} "
            f"assertions={receipt.assertions_applied} "
            f"focus_stolen={receipt.focus_stolen}"
        )
    return 0 if receipt.verdict == "PASS" else 1


__all__ = [
    "ABDiffReceipt",
    "DEFAULT_JOURNEY",
    "SCHEMA_VERSION",
    "TabSnapshot",
    "_build_arg_parser",
    "compare_tab_snapshots",
    "load_blind_assertions",
    "load_journey",
    "main",
    "run_ab_diff",
]


if __name__ == "__main__":
    raise SystemExit(main())
