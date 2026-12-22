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


def test_live_cockpit_qa_pr_verify_and_cli(tmp_path: Path) -> None:
    from fractalpus.cul import live_cockpit_qa

    base_ppm = _write_box_ppm(tmp_path / "base.ppm", 16, 16, (10, 10, 10), (2, 2, 4, 4), (220, 180, 40))
    result = live_cockpit_qa.run_pr_verify_qa(base_ppm, base_ppm, target_label="qa_fn")
    assert result["verdict"] == "PASS"

    rc = live_cockpit_qa.main(["--pr-verify", "--baseline", str(base_ppm), "--candidate", str(base_ppm)])
    assert rc == 0


def test_north_star_cul_demo_pr_gate_demo_and_cli() -> None:
    import sys

    repo_root = str(Path(__file__).resolve().parents[1])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from scripts import north_star_cul_demo

    summary = north_star_cul_demo.run_pr_gate_demo()
    assert isinstance(summary, dict)

    rc = north_star_cul_demo.main(["--pr-gate-demo"])
    assert rc == 0


def test_p1_kill_switch_checked_before_probe_and_skip_cul_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.cul import live_cockpit_qa
    from fractalpus.cul.visual_pr_gate import KillSwitchError

    base_ppm = _write_solid_ppm(tmp_path / "base.ppm", 16, 16, (10, 20, 30))
    probe_calls: list[dict[str, Any]] = []

    def _fake_probe(**kwargs: Any) -> dict[str, Any]:
        probe_calls.append(kwargs)
        return {"capture_ok": True, "kill_switch_engaged": False, "abstained": False}

    monkeypatch.setattr(live_cockpit_qa, "probe_rust_dxgi_cul", _fake_probe)
    monkeypatch.setenv("FRACTALPUS_CUL_KILL_SWITCH", "1")
    with pytest.raises(KillSwitchError):
        live_cockpit_qa.run_pr_verify_qa(base_ppm, base_ppm, cul_bin_path="fake_cul_cli.exe")
    assert len(probe_calls) == 0

    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    rc = live_cockpit_qa.main(
        ["--pr-verify", "--baseline", str(base_ppm), "--candidate", str(base_ppm), "--cul-bin", "fake.exe", "--skip-cul-bin"]
    )
    assert rc == 0
    assert len(probe_calls) == 0


def test_p1_failed_capture_or_unprobed_live_dxgi_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.cul import live_cockpit_qa
    from fractalpus.cul.visual_pr_gate import VisualPrGate

    base_ppm = _write_solid_ppm(tmp_path / "base.ppm", 16, 16, (10, 20, 30))

    def _failed_probe(**_kwargs: Any) -> dict[str, Any]:
        return {"capture_ok": False, "kill_switch_engaged": True, "abstained": True, "reason": "kill_switch_engaged"}

    monkeypatch.setattr(live_cockpit_qa, "probe_rust_dxgi_cul", _failed_probe)
    res = live_cockpit_qa.run_pr_verify_qa(base_ppm, base_ppm, cul_bin_path="fake_cul_cli.exe")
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
        return {"answers": answers, "model": "jev-test"}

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

