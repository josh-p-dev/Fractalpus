"""Tab snapshot comparison logic for parallel A/B diff."""

from __future__ import annotations

import hashlib
from typing import Any

from fractalpus.ghost_hands.jev_vision_pyramid import dhash_hamming_distance
from fractalpus.ghost_hands.visual_cells.ab_constants import (
    _ALLOWED_CHECK_NAMES,
    SCHEMA_VERSION,
    ABDiffReceipt,
    TabSnapshot,
)
from fractalpus.ghost_hands.visual_cells.diff_metrics import compute_image_diff_metrics
from fractalpus.ghost_hands.visual_cells.effects import _emit_ab_diff_decision_effect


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

    def _add_check(
        name: str,
        ok: bool,
        *,
        message: str = "",
        base: Any = None,
        cand: Any = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        checks[name] = {"ok": ok, "baseline": base, "candidate": cand, **(extra or {})}
        if not ok:
            regressions.append({"check": name, "message": message, "baseline": base, "candidate": cand})

    if baseline.error or candidate.error:
        _add_check(
            "tab_error",
            False,
            message="One or both tabs encountered an execution error.",
            base=baseline.error,
            cand=candidate.error,
        )

    # 1. Visibility check (computed style + ancestor walk + bounding rect)
    vis_missing = not baseline.visibility or not candidate.visibility
    base_vis_ok = bool(baseline.visibility.get("body_visible", False))
    cand_vis_ok = bool(candidate.visibility.get("body_visible", False))
    base_vis_count = int(baseline.visibility.get("interactive_visible", 0) or 0)
    cand_vis_count = int(candidate.visibility.get("interactive_visible", 0) or 0)
    vis_regressed = vis_missing or (base_vis_ok and not cand_vis_ok) or (cand_vis_count < base_vis_count)
    _add_check(
        "visibility",
        not vis_regressed,
        message="Visibility probe data missing." if vis_missing else "Candidate tab lost visibility compared to baseline.",
        base=baseline.visibility,
        cand=candidate.visibility,
    )

    # 2. DOM state check
    dom_missing = not baseline.dom_state or not candidate.dom_state
    base_ready = str(baseline.dom_state.get("ready_state", ""))
    cand_ready = str(candidate.dom_state.get("ready_state", ""))
    base_text_len = int(baseline.dom_state.get("text_length", 0) or 0)
    cand_text_len = int(candidate.dom_state.get("text_length", 0) or 0)
    base_elems = int(baseline.dom_state.get("element_count", 0) or 0)
    cand_elems = int(candidate.dom_state.get("element_count", 0) or 0)
    step_failed = any(isinstance(s, dict) and s.get("ok") is False for s in (candidate.dom_state.get("steps") or []))
    dom_regressed = (
        dom_missing
        or step_failed
        or (base_ready == "complete" and cand_ready != "complete")
        or (base_text_len > 0 and cand_text_len == 0)
        or (base_elems > 0 and cand_elems == 0)
    )
    _add_check(
        "dom_state",
        not dom_regressed,
        message="DOM state probe data missing." if dom_missing else "Candidate DOM state regressed compared to baseline.",
        base=baseline.dom_state,
        cand=candidate.dom_state,
        extra={"text_length_delta": cand_text_len - base_text_len, "element_count_delta": cand_elems - base_elems},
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
                baseline.screenshot_png_bytes, candidate.screenshot_png_bytes, dhash_max_hamming=dhash_max_hamming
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
            dhash_hamming = dhash_hamming_distance(baseline.screenshot_dhash, candidate.screenshot_dhash)
            if not ss_same and dhash_hamming <= dhash_max_hamming:
                perceptual_match = short_circuited = True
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
        regressions.append({
            "check": "screenshot",
            "message": "Screenshot capture failed or was empty on one or both tabs.",
            "baseline": baseline.screenshot_bytes,
            "candidate": candidate.screenshot_bytes,
        })

    # 4-5. Console & network errors checks
    for err_key, base_errs, cand_errs, msg in (
        ("console_errors", baseline.console_errors, candidate.console_errors, "Candidate emitted more console errors than baseline."),
        ("network_errors", baseline.network_errors, candidate.network_errors, "Candidate emitted more network errors than baseline."),
    ):
        _add_check(
            err_key,
            len(cand_errs) <= len(base_errs),
            message=msg,
            base=list(base_errs),
            cand=list(cand_errs),
            extra={"baseline_count": len(base_errs), "candidate_count": len(cand_errs)},
        )

    # 6. Focus preservation check
    base_fs, cand_fs = int(baseline.focus_stolen), int(candidate.focus_stolen)
    total_focus_stolen = base_fs + cand_fs
    focus_ok = total_focus_stolen == 0
    checks["focus_preservation"] = {
        "ok": focus_ok,
        "focus_stolen": total_focus_stolen,
        "baseline_focus_stolen": base_fs,
        "candidate_focus_stolen": cand_fs,
    }
    if not focus_ok:
        regressions.append({
            "check": "focus_preservation",
            "message": "OS window focus was stolen during the A/B diff run.",
            "baseline": base_fs,
            "candidate": cand_fs,
        })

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
            consumer_id="ghost_hands.ab_diff.verdict_consumer",
            activation_mechanism="fractalpus/ghost_hands/ab_diff_runner.py:compare_tab_snapshots",
            before="uncompared_snapshots",
            after="comparison_error",
            receipt_id=hashlib.sha256(
                f"{baseline.url}|{candidate.url}|error".encode()
            ).hexdigest()[:12],
            effective=False,
            crashed=True,
        )
        raise

    digest = hashlib.sha256(
        f"{baseline.url}|{candidate.url}|{final_verdict}|{len(regressions)}".encode()
    ).hexdigest()[:12]
    _emit_ab_diff_decision_effect(
        action="compare_tab_snapshots",
        consumer_id="ghost_hands.ab_diff.verdict_consumer",
        activation_mechanism="fractalpus/ghost_hands/ab_diff_runner.py:compare_tab_snapshots",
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
