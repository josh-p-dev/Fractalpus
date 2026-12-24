from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ASSETS_DIR = REPO_ROOT / "assets"


def _write_solid_ppm(path: Path, width: int, height: int, rgb: tuple[int, int, int]) -> Path:
    header = f"P6\n{width} {height}\n255\n".encode("ascii")
    pixel = bytes(rgb)
    path.write_bytes(header + pixel * (width * height))
    return path


def _write_box_ppm(
    path: Path,
    width: int,
    height: int,
    bg: tuple[int, int, int],
    box_xywh: tuple[int, int, int, int],
    fg: tuple[int, int, int],
) -> Path:
    bx, by, bw, bh = box_xywh
    header = f"P6\n{width} {height}\n255\n".encode("ascii")
    buf = bytearray()
    for y in range(height):
        for x in range(width):
            if bx <= x < bx + bw and by <= y < by + bh:
                buf.extend(fg)
            else:
                buf.extend(bg)
    path.write_bytes(header + bytes(buf))
    return path


def test_dogfood_real_animated_svgs_clean_pass() -> None:
    from fractalpus.cul.visual_pr_gate import VisualPrGate

    svg_files = sorted(ASSETS_DIR.glob("*-animated.svg"))
    assert len(svg_files) >= 1, "Expected at least one *-animated.svg in assets/"

    gate = VisualPrGate()
    for svg_path in svg_files[:3]:
        receipt = gate.verify_svg_pair(svg_path, svg_path, target_label=svg_path.name)
        assert receipt.verdict == "PASS"
        assert receipt.tier0_passed is True
        assert receipt.kill_switch_clear is True
        assert receipt.total_cost_usd == 0.0
        payload = receipt.to_dict()
        assert payload["schema_version"] == "1.0"
        assert payload["verdict"] == "PASS"


def test_svg_injected_broken_xml_and_zero_viewbox(tmp_path: Path) -> None:
    from fractalpus.cul.visual_pr_gate import VisualPrGate

    baseline_svg = ASSETS_DIR / "fractalpus-cul-animated.svg"
    assert baseline_svg.exists()
    base_text = baseline_svg.read_text(encoding="utf-8")

    broken_xml = tmp_path / "broken.svg"
    broken_xml.write_text(base_text.replace("</svg>", "<g><unclosed>"), encoding="utf-8")

    zero_vb = tmp_path / "zero_viewbox.svg"
    if 'viewBox="' in base_text:
        import re

        mutated = re.sub(r'viewBox="[^"]*"', 'viewBox="0 0 0 0"', base_text, count=1)
    else:
        mutated = base_text.replace("<svg ", '<svg viewBox="0 0 0 0" ', 1)
    zero_vb.write_text(mutated, encoding="utf-8")

    gate = VisualPrGate()

    r_broken = gate.verify_svg_pair(baseline_svg, broken_xml, target_label="broken_xml")
    assert r_broken.verdict == "FAIL"
    assert r_broken.tier0_passed is False

    r_zero_vb = gate.verify_svg_pair(baseline_svg, zero_vb, target_label="zero_viewbox")
    assert r_zero_vb.verdict == "FAIL"
    assert r_zero_vb.tier0_passed is False


def test_ppm_clean_pass_blank_collapse_and_shifted_roi(tmp_path: Path) -> None:
    from fractalpus.cul.visual_pr_gate import VisualPrGate, VisualPrGateConfig

    base_ppm = _write_box_ppm(tmp_path / "base.ppm", 32, 32, (20, 20, 20), (4, 4, 8, 8), (240, 200, 40))
    same_ppm = _write_box_ppm(tmp_path / "same.ppm", 32, 32, (20, 20, 20), (4, 4, 8, 8), (240, 200, 40))
    blank_ppm = _write_solid_ppm(tmp_path / "blank.ppm", 32, 32, (255, 255, 255))
    shifted_ppm = _write_box_ppm(tmp_path / "shifted.ppm", 32, 32, (20, 20, 20), (16, 16, 8, 8), (240, 200, 40))

    gate = VisualPrGate(VisualPrGateConfig(roi_shift_tolerance_px=2, paid_budget_usd=0.0))

    r_pass = gate.verify_pair(base_ppm, same_ppm, target_label="ppm_clean")
    assert r_pass.verdict == "PASS"
    assert r_pass.total_cost_usd == 0.0

    r_blank = gate.verify_pair(base_ppm, blank_ppm, target_label="ppm_blank")
    assert r_blank.verdict == "FAIL"
    assert r_blank.tier0_passed is False

    r_shift = gate.verify_pair(base_ppm, shifted_ppm, target_label="ppm_shifted")
    assert r_shift.verdict in ("WARN", "FAIL")
    assert len(r_shift.mutated_tiles) >= 1


def test_kill_switch_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.cul.visual_pr_gate import KillSwitchError, VisualPrGate, VisualPrGateConfig

    ks_file = tmp_path / "cul_kill_switch"
    ks_file.write_text("STOP", encoding="utf-8")

    base_ppm = _write_solid_ppm(tmp_path / "a.ppm", 16, 16, (10, 20, 30))
    gate = VisualPrGate(VisualPrGateConfig(kill_switch_path=ks_file))

    with pytest.raises(KillSwitchError):
        gate.verify_pair(base_ppm, base_ppm)

    monkeypatch.setenv("FRACTALPUS_CUL_KILL_SWITCH", "1")
    gate_env = VisualPrGate()
    with pytest.raises(KillSwitchError):
        gate_env.verify_pair(base_ppm, base_ppm)


def test_zero_dollar_tier3_budget_gating(tmp_path: Path) -> None:
    from fractalpus.cul.visual_pr_gate import VisualPrGate, VisualPrGateConfig

    base_ppm = _write_box_ppm(tmp_path / "base.ppm", 32, 32, (10, 10, 10), (2, 2, 10, 10), (250, 50, 50))
    diff_ppm = _write_box_ppm(tmp_path / "diff.ppm", 32, 32, (10, 10, 10), (18, 18, 10, 10), (50, 250, 50))

    called = False

    def _ask_pack(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal called
        called = True
        return {"verdict": "FAIL", "cost_usd": 0.05}

    cfg = VisualPrGateConfig(paid_budget_usd=0.0, allow_tier3_vlm=True)
    receipt = VisualPrGate(cfg).verify_pair(base_ppm, diff_ppm, ask_pack_fn=_ask_pack)

    assert called is False
    assert receipt.tier3_escalated is False
    assert receipt.tier3_cost_usd == 0.0
    assert receipt.total_cost_usd == 0.0


def test_cul_pool_run_visual_pr_gate(tmp_path: Path) -> None:
    import fractalpus.cul_pool as cul_pool

    base_ppm = _write_box_ppm(tmp_path / "base.ppm", 16, 16, (0, 0, 0), (2, 2, 4, 4), (200, 200, 200))
    r_mod = cul_pool.run_visual_pr_gate(base_ppm, base_ppm, target_label="pool_module")
    assert r_mod.verdict == "PASS"

    pool = cul_pool.CulSessionPool()
    r_method = pool.run_visual_pr_gate(base_ppm, base_ppm, target_label="pool_method")
    assert r_method.verdict == "PASS"


def test_native_probe_pr_verify_and_cli(tmp_path: Path) -> None:
    from fractalpus.cul import native_probe

    base_ppm = _write_box_ppm(tmp_path / "base.ppm", 16, 16, (10, 10, 10), (2, 2, 4, 4), (220, 180, 40))
    result = native_probe.run_pr_verify_qa(base_ppm, base_ppm, target_label="qa_fn")
    assert result["verdict"] == "PASS"

    rc = native_probe.main(["--pr-verify", "--baseline", str(base_ppm), "--candidate", str(base_ppm)])
    assert rc == 0


def test_north_star_cul_demo_pr_gate_demo_and_cli() -> None:
    import importlib.util
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    demo_path = repo_root / "benchmarks" / "cul" / "north_star_cul_demo.py"
    spec = importlib.util.spec_from_file_location("north_star_cul_demo", demo_path)
    assert spec is not None and spec.loader is not None
    north_star_cul_demo = importlib.util.module_from_spec(spec)
    sys.modules["north_star_cul_demo"] = north_star_cul_demo
    spec.loader.exec_module(north_star_cul_demo)

    summary = north_star_cul_demo.run_pr_gate_demo()
    assert isinstance(summary, dict)

    rc = north_star_cul_demo.main(["--pr-gate-demo"])
    assert rc == 0


def test_p1_kill_switch_checked_before_probe_and_skip_cul_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.cul import native_probe
    from fractalpus.cul.visual_pr_gate import KillSwitchError

    base_ppm = _write_solid_ppm(tmp_path / "base.ppm", 16, 16, (10, 20, 30))
    probe_calls: list[dict[str, Any]] = []

    def _fake_probe(**kwargs: Any) -> dict[str, Any]:
        probe_calls.append(kwargs)
        return {"capture_ok": True, "kill_switch_engaged": False, "abstained": False}

    monkeypatch.setattr(native_probe, "probe_rust_dxgi_cul", _fake_probe)
    monkeypatch.setenv("FRACTALPUS_CUL_KILL_SWITCH", "1")
    with pytest.raises(KillSwitchError):
        native_probe.run_pr_verify_qa(base_ppm, base_ppm, cul_bin_path="fake_cul_cli.exe")
    assert len(probe_calls) == 0

    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    rc = native_probe.main(
        ["--pr-verify", "--baseline", str(base_ppm), "--candidate", str(base_ppm), "--cul-bin", "fake.exe", "--skip-cul-bin"]
    )
    assert rc == 0
    assert len(probe_calls) == 0


def test_p1_failed_capture_or_unprobed_live_dxgi_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.cul import native_probe
    from fractalpus.cul.visual_pr_gate import VisualPrGate

    base_ppm = _write_solid_ppm(tmp_path / "base.ppm", 16, 16, (10, 20, 30))

    def _failed_probe(**_kwargs: Any) -> dict[str, Any]:
        return {"capture_ok": False, "kill_switch_engaged": True, "abstained": True, "reason": "kill_switch_engaged"}

    monkeypatch.setattr(native_probe, "probe_rust_dxgi_cul", _failed_probe)
    res = native_probe.run_pr_verify_qa(base_ppm, base_ppm, cul_bin_path="fake_cul_cli.exe")
    assert res["passed"] is False
    assert res["verdict"] == "FAIL"

    direct = VisualPrGate().verify_pair(base_ppm, base_ppm, mode="live_dxgi")
    assert direct.verdict == "FAIL"
    assert direct.tier0_passed is False


def test_p1_stale_screenshot_rejected_and_consent_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.cul import visual_pr_gate
    from fractalpus.cul.visual_pr_gate import VisualPrGate

    base_ppm = _write_solid_ppm(tmp_path / "base.ppm", 16, 16, (10, 20, 30))
    shot_ppm = _write_solid_ppm(tmp_path / "shot.ppm", 16, 16, (10, 20, 30))

    monkeypatch.setenv("FRACTALPUS_CUL_ZERO_STEALTH_CONSENT", "0")
    probe_called = False

    def _should_not_run(**_kwargs: Any) -> dict[str, Any]:
        nonlocal probe_called
        probe_called = True
        return {"capture_ok": True, "screenshot_fresh": True}

    monkeypatch.setattr(visual_pr_gate, "probe_rust_dxgi_cul", _should_not_run)
    r_consent = VisualPrGate().verify_live_dxgi(base_ppm, screenshot_out=shot_ppm)
    assert r_consent.verdict == "FAIL"
    assert r_consent.zero_stealth_verified is False
    assert probe_called is False

    monkeypatch.delenv("FRACTALPUS_CUL_ZERO_STEALTH_CONSENT", raising=False)
    monkeypatch.setattr(
        visual_pr_gate,
        "probe_rust_dxgi_cul",
        lambda **_kw: {"capture_ok": True, "kill_switch_engaged": False, "screenshot_fresh": False},
    )
    r_stale = VisualPrGate().verify_live_dxgi(base_ppm, screenshot_out=shot_ppm)
    assert r_stale.verdict == "FAIL"
    assert r_stale.tier0_passed is False


def test_p1_positive_budget_tier3_escalation_and_single_roi_confirmation(tmp_path: Path) -> None:
    from fractalpus.cul.jev_vision_pyramid import JevVisualPyramid
    from fractalpus.cul.visual_pr_gate import VisualPrGate, VisualPrGateConfig, encode_png_rgb

    base_ppm = _write_box_ppm(tmp_path / "base.ppm", 32, 32, (10, 10, 10), (2, 2, 10, 10), (250, 50, 50))
    diff_ppm = _write_box_ppm(tmp_path / "diff.ppm", 32, 32, (10, 10, 10), (18, 18, 10, 10), (50, 250, 50))

    calls: list[dict[str, Any]] = []

    def _recording_ask_pack(state: dict[str, Any], questions: list[dict[str, Any]], assets: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        calls.append({"questions": questions, "assets": list(assets.keys())})
        answers: dict[str, Any] = {}
        for q in questions:
            qid = q["id"]
            if q["type"] == "noul":
                answers[qid] = 0.9
            elif q["type"] == "box":
                answers[qid] = {"boxes": [[18, 18, 10, 10]], "scores": [0.92]}
        return {
            "answers": answers,
            "model": "jev-test",
            "input_tokens": 120,
            "output_tokens": 16,
            "cost_usd_est": 0.002,
        }

    cfg = VisualPrGateConfig(paid_budget_usd=0.05, allow_tier3_vlm=True, confidence_threshold=0.99)
    receipt = VisualPrGate(cfg).verify_pair(base_ppm, diff_ppm, ask_pack_fn=_recording_ask_pack)
    assert receipt.tier3_escalated is True
    assert receipt.tier3_cost_usd > 0.0
    assert len(calls) >= 2

    calls.clear()
    png_bytes = encode_png_rgb(32, 32, b"\x14\x14\x14" * (32 * 32))
    pyramid = JevVisualPyramid(ask_pack_fn=_recording_ask_pack)
    esc = pyramid.escalate_changed_rois(
        png_bytes,
        [(18, 18, 10, 10)],
        paid_budget_usd=0.05,
        allow_tier3_vlm=True,
        force_stdlib=True,
    )
    assert esc["escalated"] is True
    assert esc["verdict_hint"] in ("FAIL", "WARN")
    assert esc["rois_evaluated"] == 1


def _sha256_bytes(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _make_pattern_png(width: int, height: int, *, shift_x: int = 0, shift_y: int = 0, fg: tuple[int, int, int] = (240, 200, 40)) -> bytes:
    from fractalpus.cul.visual_pr_gate import encode_png_rgb

    buf = bytearray()
    for y in range(height):
        for x in range(width):
            if 4 + shift_x <= x < 16 + shift_x and 4 + shift_y <= y < 16 + shift_y:
                buf.extend(fg)
            else:
                buf.extend((20, 24, 32))
    return encode_png_rgb(width, height, bytes(buf))


def test_compute_image_diff_metrics_exact_and_dhash_short_circuit(tmp_path: Path) -> None:
    from fractalpus.cul.visual_pr_gate import compute_image_diff_metrics, encode_png_rgb

    png_a = _make_pattern_png(32, 32, shift_x=0, shift_y=0)
    m_exact = compute_image_diff_metrics(png_a, png_a)
    assert m_exact["exact_match"] is True
    assert m_exact["short_circuited"] is True
    assert m_exact["short_circuit_reason"] == "exact_sha256_match"
    assert m_exact["mutated_tiles_count"] == 0
    assert m_exact["dhash_hamming"] == 0
    assert isinstance(m_exact["baseline_dhash"], str) and len(m_exact["baseline_dhash"]) == 16

    # Slightly tweak one pixel so SHA-256 differs but dHash stays within threshold
    buf = bytearray()
    for y in range(32):
        for x in range(32):
            if 4 <= x < 16 and 4 <= y < 16:
                buf.extend((239, 200, 40) if (x, y) == (5, 5) else (240, 200, 40))
            else:
                buf.extend((20, 24, 32))
    png_near = encode_png_rgb(32, 32, bytes(buf))
    m_near = compute_image_diff_metrics(png_a, png_near, dhash_max_hamming=4)
    assert m_near["exact_match"] is False
    assert m_near["short_circuited"] is True
    assert m_near["short_circuit_reason"] == "dhash_near_match"
    assert m_near["dhash_hamming"] <= 4
    assert m_near["mutated_tiles_count"] == 0


def test_r7_fixed_verdict_emits_v3_outcome_jsonl(tmp_path: Path) -> None:
    import json

    from fractalpus.cul.visual_pr_gate import verify_r7_before_after

    before_png = _make_pattern_png(32, 32, shift_x=0, fg=(250, 40, 40))
    after_png = _make_pattern_png(32, 32, shift_x=14, fg=(40, 220, 90))
    before_sha = _sha256_bytes(before_png)
    after_sha = _sha256_bytes(after_png)
    outcomes_file = tmp_path / ".ops" / "jev_outcomes.jsonl"

    res = verify_r7_before_after(
        before_png,
        after_png,
        before_receipt={
            "call_id": "call-before-1",
            "image_digests": [before_sha],
            "verdict": "FAIL",
        },
        after_receipt={
            "call_id": "call-after-2",
            "parent_event_id": "call-before-1",
            "image_digests": [after_sha],
            "verdict": "PASS",
        },
        defect_before=True,
        outcomes_path=outcomes_file,
        emit_outcome=True,
        caller_scope="test.r7",
    )
    assert res.verdict == "FIXED"
    assert res.reason == "defect_confirmed_fixed"
    assert res.provenance_verified is True
    assert res.outcome_emitted is True
    assert outcomes_file.exists()

    lines = [ln for ln in outcomes_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["schema_version"] == "3.0.0"
    assert rec["event_type"] == "outcome"
    assert rec["label_type"] == "defect_confirmed_fixed"
    assert rec["y_true"] == 1
    assert rec["call_id"] == "call-before-1"
    assert rec["after_call_id"] == "call-after-2"
    assert rec["parent_event_id"] == "call-before-1"
    assert rec["before_sha256"] == before_sha
    assert rec["after_sha256"] == after_sha


def test_r7_regressed_blank_frame_and_persistent_defect(tmp_path: Path) -> None:
    from fractalpus.cul.visual_pr_gate import encode_png_rgb, verify_r7_before_after

    before_png = _make_pattern_png(32, 32, shift_x=0, fg=(250, 40, 40))
    blank_png = encode_png_rgb(32, 32, b"\xff\xff\xff" * (32 * 32))
    after_changed_png = _make_pattern_png(32, 32, shift_x=14, fg=(250, 40, 40))
    outcomes_file = tmp_path / "jev_outcomes.jsonl"

    r_blank = verify_r7_before_after(
        before_png,
        blank_png,
        before_receipt={"call_id": "b1", "image_sha256": _sha256_bytes(before_png), "verdict": "FAIL"},
        after_receipt={"call_id": "a1", "parent_event_id": "b1", "image_sha256": _sha256_bytes(blank_png), "verdict": "PASS"},
        outcomes_path=outcomes_file,
    )
    assert r_blank.verdict == "REGRESSED"
    assert r_blank.reason == "blank_frame_collapse"
    assert r_blank.outcome_emitted is False

    r_persist = verify_r7_before_after(
        before_png,
        after_changed_png,
        before_receipt={"call_id": "b2", "image_sha256": _sha256_bytes(before_png), "verdict": "FAIL"},
        after_receipt={"call_id": "a2", "parent_event_id": "b2", "image_sha256": _sha256_bytes(after_changed_png), "verdict": "FAIL"},
        outcomes_path=outcomes_file,
    )
    assert r_persist.verdict == "REGRESSED"
    assert r_persist.reason == "defect_persists_or_regressed"
    assert r_persist.outcome_emitted is False
    assert not outcomes_file.exists()


def test_r7_fail_closed_unverified_provenance(tmp_path: Path) -> None:
    from fractalpus.cul.visual_pr_gate import verify_r7_before_after

    before_png = _make_pattern_png(32, 32, shift_x=0, fg=(250, 40, 40))
    after_png = _make_pattern_png(32, 32, shift_x=14, fg=(40, 220, 90))
    b_sha = _sha256_bytes(before_png)
    a_sha = _sha256_bytes(after_png)
    outcomes_file = tmp_path / "jev_outcomes.jsonl"

    cases = [
        # Missing before_call_id
        ({"image_digests": [b_sha]}, {"call_id": "a1", "parent_event_id": "b1", "image_digests": [a_sha], "verdict": "PASS"}),
        # Mismatched parent_event_id
        ({"call_id": "b1", "image_digests": [b_sha]}, {"call_id": "a1", "parent_event_id": "wrong", "image_digests": [a_sha], "verdict": "PASS"}),
        # Mismatched SHA-256 digest
        ({"call_id": "b1", "image_digests": ["0" * 64]}, {"call_id": "a1", "parent_event_id": "b1", "image_digests": [a_sha], "verdict": "PASS"}),
        # Missing digest in after_receipt
        ({"call_id": "b1", "image_digests": [b_sha]}, {"call_id": "a1", "parent_event_id": "b1", "verdict": "PASS"}),
    ]
    for before_rec, after_rec in cases:
        res = verify_r7_before_after(
            before_png,
            after_png,
            before_receipt=before_rec,
            after_receipt=after_rec,
            outcomes_path=outcomes_file,
        )
        assert res.verdict == "UNRESOLVED"
        assert res.reason == "unverified_provenance"
        assert res.provenance_verified is False
        assert res.outcome_emitted is False
    assert not outcomes_file.exists()


def test_r7_clean_pair_negative_control_nc_p4_03(tmp_path: Path) -> None:
    from fractalpus.cul.visual_pr_gate import verify_r7_before_after

    clean_png = _make_pattern_png(32, 32, shift_x=2, fg=(40, 200, 120))
    sha = _sha256_bytes(clean_png)
    outcomes_file = tmp_path / "jev_outcomes.jsonl"

    res = verify_r7_before_after(
        clean_png,
        clean_png,
        before_receipt={"call_id": "c1", "image_digests": [sha], "verdict": "PASS"},
        after_receipt={"call_id": "c2", "parent_event_id": "c1", "image_digests": [sha], "verdict": "PASS"},
        defect_before=False,
        outcomes_path=outcomes_file,
    )
    assert res.verdict == "UNRESOLVED"
    assert res.reason == "clean_pair_no_defect"
    assert res.provenance_verified is True
    assert res.outcome_emitted is False
    assert not outcomes_file.exists()

