"""VisualPrGate coarse-to-fine verification class (Tier 0 -> 1 -> 2 -> 3)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.native_probe import probe_rust_dxgi_ghost_hands
from fractalpus.ghost_hands.visual_cells.capture_paths import (
    validate_private_capture_path,
)
from fractalpus.ghost_hands.visual_cells.effects import (
    _assert_kill_switch_clear,
    _emit_ghost_hands_decision_effect,
    _verify_zero_stealth_consent,
)
from fractalpus.ghost_hands.visual_cells.image_decode import (
    _decode_image_rgb_fast,
    _decode_image_rgb_from_bytes,
    _read_raw_bytes,
)
from fractalpus.ghost_hands.visual_cells.models import (
    _JPEG_MAGIC,
    _PNG_MAGIC,
    VisualPrGateConfig,
    VisualPrReceipt,
)
from fractalpus.ghost_hands.visual_cells.pr_gate_helpers import (
    format_pr_markdown,
    run_tiered_pixel_gate,
)
from fractalpus.ghost_hands.visual_cells.svg_and_dom import (
    check_svg_structural_invariants,
    diff_html_snapshots,
    rasterize_svg_to_rgb,
)


class VisualPrGate:
    """Coarse-to-fine Visual PR Verification Gate (Tier 0 -> 1 -> 2 -> 3)."""

    def __init__(self, config: VisualPrGateConfig | None = None) -> None:
        self.config = config or VisualPrGateConfig()

    def _load_image_rgb(self, source: bytes | str | Path) -> tuple[int, int, bytes, bytes]:
        """Load PNG, PPM, or SVG into ``(width, height, rgb_bytes, raw_bytes)``."""
        raw = _read_raw_bytes(source)
        w, h, rgb = _decode_image_rgb_from_bytes(raw)
        return w, h, rgb, raw

    def verify_pair(
        self,
        baseline: bytes | str | Path,
        candidate: bytes | str | Path,
        *,
        mode: str = "headless_ci",
        target_label: str = "frame",
        ask_pack_fn: Callable[..., Any] | None = None,
        dxgi_probe: dict[str, Any] | None = None,
    ) -> VisualPrReceipt:
        """Verify a baseline/candidate image pair (PNG, PPM, SVG, or HTML snapshot)."""
        try:
            _assert_kill_switch_clear(self.config.kill_switch_path)
            if mode == "live_dxgi" and (
                dxgi_probe is None
                or not dxgi_probe.get("capture_ok")
                or dxgi_probe.get("kill_switch_engaged") is True
            ):
                receipt = VisualPrReceipt(
                    verdict="FAIL",
                    mode=mode,
                    baseline_sha256="",
                    candidate_sha256="",
                    tier0_passed=False,
                    tier0_findings=["live_dxgi_requires_valid_capture_probe"],
                    tier1_confidence=0.0,
                    kill_switch_clear=dxgi_probe.get("kill_switch_engaged") is not True if dxgi_probe else True,
                    zero_stealth_verified=False,
                    dxgi_probe=dxgi_probe,
                    timestamp_utc=datetime.now(timezone.utc).isoformat(),
                )
                receipt.markdown_table = self.format_pr_markdown(receipt)
                _emit_ghost_hands_decision_effect(
                    action="run_visual_pr_gate",
                    consumer_id="fractalpus.ghost_hands.visual_pr_gate.run_visual_pr_gate",
                    activation_mechanism="VisualPrGate.verify_pair",
                    before=f"mode={mode}:target={target_label}",
                    after=f"verdict={receipt.verdict}",
                    receipt_id=f"{mode}:{target_label}",
                    effective=False,
                    detail={"mode": mode, "target_label": target_label, "reason": "invalid_dxgi_probe"},
                )
                return receipt
            raw_b = _read_raw_bytes(baseline)
            raw_c = _read_raw_bytes(candidate)
            if not raw_b.startswith(_PNG_MAGIC) and raw_b[:2] not in (b"P6", b"P3"):
                text_b = raw_b.decode("utf-8", errors="replace")
                text_c = raw_c.decode("utf-8", errors="replace")
                if "<html" in text_b.lower() or "<!doctype html" in text_b.lower() or "<html" in text_c.lower():
                    ok, findings = diff_html_snapshots(text_b, text_c)
                    receipt = VisualPrReceipt(
                        verdict="PASS" if ok else "FAIL",
                        mode=mode,
                        baseline_sha256=hashlib.sha256(raw_b).hexdigest(),
                        candidate_sha256=hashlib.sha256(raw_c).hexdigest(),
                        tier0_passed=ok,
                        tier0_findings=findings,
                        tier1_confidence=1.0 if ok else 0.0,
                        kill_switch_clear=True,
                        zero_stealth_verified=_verify_zero_stealth_consent(),
                        timestamp_utc=datetime.now(timezone.utc).isoformat(),
                    )
                    receipt.markdown_table = self.format_pr_markdown(receipt)
                    _emit_ghost_hands_decision_effect(
                        action="run_visual_pr_gate",
                        consumer_id="fractalpus.ghost_hands.visual_pr_gate.run_visual_pr_gate",
                        activation_mechanism="VisualPrGate.verify_pair",
                        before=receipt.baseline_sha256[:16],
                        after=f"verdict={receipt.verdict}:{receipt.candidate_sha256[:16]}",
                        receipt_id=receipt.candidate_sha256[:16] or target_label,
                        effective=receipt.verdict != "FAIL",
                        detail={"mode": mode, "target_label": target_label, "tier0_passed": ok},
                    )
                    return receipt
            w_b, h_b, rgb_b = _decode_image_rgb_fast(raw_b)
            if raw_b == raw_c:
                w_c, h_c, rgb_c = w_b, h_b, rgb_b
            else:
                w_c, h_c, rgb_c = _decode_image_rgb_fast(raw_c)
            tier0_passed = True
            tier0_findings: list[str] = []
            if not raw_c.startswith(_PNG_MAGIC) and not raw_c.startswith(_JPEG_MAGIC) and raw_c[:2] not in (b"P6", b"P3"):
                cand_text = raw_c.decode("utf-8", errors="replace")
                if "<svg" in cand_text.lower():
                    tier0_passed, tier0_findings = check_svg_structural_invariants(cand_text)
            receipt = self._run_tiered_pixel_gate(
                w_base=w_b,
                h_base=h_b,
                rgb_base=rgb_b,
                raw_base=raw_b,
                w_cand=w_c,
                h_cand=h_c,
                rgb_cand=rgb_c,
                raw_cand=raw_c,
                mode=mode,
                target_label=target_label,
                tier0_passed=tier0_passed,
                tier0_findings=tier0_findings,
                ask_pack_fn=ask_pack_fn,
            )
            _emit_ghost_hands_decision_effect(
                action="run_visual_pr_gate",
                consumer_id="fractalpus.ghost_hands.visual_pr_gate.run_visual_pr_gate",
                activation_mechanism="VisualPrGate.verify_pair",
                before=receipt.baseline_sha256[:16],
                after=f"verdict={receipt.verdict}:{receipt.candidate_sha256[:16]}",
                receipt_id=receipt.candidate_sha256[:16] or target_label,
                effective=receipt.verdict != "FAIL",
                detail={"mode": mode, "target_label": target_label, "tier0_passed": receipt.tier0_passed},
            )
            return receipt
        except Exception as exc:
            _emit_ghost_hands_decision_effect(
                action="run_visual_pr_gate",
                consumer_id="fractalpus.ghost_hands.visual_pr_gate.run_visual_pr_gate",
                activation_mechanism="VisualPrGate.verify_pair",
                before=f"mode={mode}:target={target_label}",
                after=f"error:{type(exc).__name__}",
                receipt_id=f"{mode}:{target_label}",
                effective=False,
                crash_count=1,
                detail={"mode": mode, "target_label": target_label, "error_type": type(exc).__name__},
            )
            raise

    def verify_svg_pair(
        self,
        baseline_svg: str | Path,
        candidate_svg: str | Path,
        *,
        target_label: str = "svg",
    ) -> VisualPrReceipt:
        """Verify an SVG pair with Tier-0 structural invariants + rasterized tile diff."""
        _assert_kill_switch_clear(self.config.kill_switch_path)
        base_text = Path(baseline_svg).read_text(encoding="utf-8") if isinstance(baseline_svg, Path) or (
            isinstance(baseline_svg, str) and "<svg" not in baseline_svg.lower() and Path(baseline_svg).exists()
        ) else str(baseline_svg)
        cand_text = Path(candidate_svg).read_text(encoding="utf-8") if isinstance(candidate_svg, Path) or (
            isinstance(candidate_svg, str) and "<svg" not in candidate_svg.lower() and Path(candidate_svg).exists()
        ) else str(candidate_svg)

        tier0_ok, tier0_findings = check_svg_structural_invariants(cand_text)
        raw_b = base_text.encode("utf-8")
        raw_c = cand_text.encode("utf-8")

        if not tier0_ok:
            receipt = VisualPrReceipt(
                verdict="FAIL",
                mode="headless_ci",
                baseline_sha256=hashlib.sha256(raw_b).hexdigest(),
                candidate_sha256=hashlib.sha256(raw_c).hexdigest(),
                tier0_passed=False,
                tier0_findings=tier0_findings,
                tier1_confidence=0.0,
                kill_switch_clear=True,
                zero_stealth_verified=_verify_zero_stealth_consent(),
                timestamp_utc=datetime.now(timezone.utc).isoformat(),
            )
            receipt.markdown_table = self.format_pr_markdown(receipt)
            return receipt

        w_b, h_b, rgb_b = rasterize_svg_to_rgb(base_text)
        w_c, h_c, rgb_c = rasterize_svg_to_rgb(cand_text)
        return self._run_tiered_pixel_gate(
            w_base=w_b,
            h_base=h_b,
            rgb_base=rgb_b,
            raw_base=raw_b,
            w_cand=w_c,
            h_cand=h_c,
            rgb_cand=rgb_c,
            raw_cand=raw_c,
            mode="headless_ci",
            target_label=target_label,
            tier0_passed=True,
            tier0_findings=[],
        )

    def verify_live_dxgi(
        self,
        baseline_png: bytes | str | Path,
        *,
        hwnd: str | None = None,
        ghost_hands_cli_bin: str | Path | None = None,
        screenshot_out: str | Path | None = None,
    ) -> VisualPrReceipt:
        """Capture live owned-window frame via Rust DXGI ``ghost_hands_cli`` and verify."""
        _assert_kill_switch_clear(self.config.kill_switch_path)
        consent_ok = _verify_zero_stealth_consent()
        raw_b = _read_raw_bytes(baseline_png)
        base_sha = hashlib.sha256(raw_b).hexdigest()
        if not consent_ok:
            receipt = VisualPrReceipt(
                verdict="FAIL",
                mode="live_dxgi",
                baseline_sha256=base_sha,
                candidate_sha256="",
                tier0_passed=False,
                tier0_findings=["zero_stealth_consent_denied"],
                tier1_confidence=0.0,
                kill_switch_clear=True,
                zero_stealth_verified=False,
                timestamp_utc=datetime.now(timezone.utc).isoformat(),
            )
            receipt.markdown_table = self.format_pr_markdown(receipt)
            return receipt

        if screenshot_out is not None:
            screenshot_out = validate_private_capture_path(screenshot_out)

        probe = probe_rust_dxgi_ghost_hands(
            ghost_hands_bin_path=ghost_hands_cli_bin or self.config.ghost_hands_cli_bin,
            hwnd=hwnd or self.config.hwnd,
            screenshot_path=screenshot_out,
        )

        if (
            not probe.get("capture_ok")
            or probe.get("kill_switch_engaged") is True
            or probe.get("screenshot_fresh") is False
            or screenshot_out is None
            or not Path(screenshot_out).exists()
        ):
            receipt = VisualPrReceipt(
                verdict="FAIL",
                mode="live_dxgi",
                baseline_sha256=base_sha,
                candidate_sha256="",
                tier0_passed=False,
                tier0_findings=[f"dxgi_capture_unavailable:{probe.get('reason', 'capture_failed')}"],
                tier1_confidence=0.0,
                kill_switch_clear=True,
                zero_stealth_verified=_verify_zero_stealth_consent(),
                dxgi_probe=probe,
                timestamp_utc=datetime.now(timezone.utc).isoformat(),
            )
            receipt.markdown_table = self.format_pr_markdown(receipt)
            return receipt

        w_b, h_b, rgb_b, _ = self._load_image_rgb(raw_b)
        w_c, h_c, rgb_c, raw_c = self._load_image_rgb(Path(screenshot_out))
        return self._run_tiered_pixel_gate(
            w_base=w_b,
            h_base=h_b,
            rgb_base=rgb_b,
            raw_base=raw_b,
            w_cand=w_c,
            h_cand=h_c,
            rgb_cand=rgb_c,
            raw_cand=raw_c,
            mode="live_dxgi",
            target_label="live_dxgi",
            tier0_passed=True,
            tier0_findings=[],
            dxgi_probe=probe,
        )

    def format_pr_markdown(self, receipt: VisualPrReceipt) -> str:
        """Render a GitHub PR comment Markdown summary table from a receipt."""
        return format_pr_markdown(receipt)

    def _run_tiered_pixel_gate(
        self,
        *,
        w_base: int,
        h_base: int,
        rgb_base: Any,
        raw_base: bytes,
        w_cand: int,
        h_cand: int,
        rgb_cand: Any,
        raw_cand: bytes,
        mode: str,
        target_label: str,
        tier0_passed: bool,
        tier0_findings: list[str],
        dxgi_probe: dict[str, Any] | None = None,
        ask_pack_fn: Callable[..., Any] | None = None,
    ) -> VisualPrReceipt:
        return run_tiered_pixel_gate(
            self.config,
            w_base=w_base,
            h_base=h_base,
            rgb_base=rgb_base,
            raw_base=raw_base,
            w_cand=w_cand,
            h_cand=h_cand,
            rgb_cand=rgb_cand,
            raw_cand=raw_cand,
            mode=mode,
            target_label=target_label,
            tier0_passed=tier0_passed,
            tier0_findings=tier0_findings,
            dxgi_probe=dxgi_probe,
            ask_pack_fn=ask_pack_fn,
        )
