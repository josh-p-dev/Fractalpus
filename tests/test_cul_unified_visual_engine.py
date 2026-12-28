"""Behavioral contract tests for canonical VisualVerificationEngine and shims."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.cul import ab_diff_runner, visual_pr_gate, visual_qa_runner
from fractalpus.cul.errors import KillSwitchError
from fractalpus.cul.jev_vision_pyramid import encode_png_rgb
from fractalpus.cul.visual_engine import (
    IMMUTABLE_WALLS,
    MODEL_SLUG_JEV_1_16_0,
    SEMVER_3_0_0,
    CaptureContainmentError,
    VisualVerificationEngine,
    validate_private_capture_path,
)


def _make_rgb(width: int, height: int, *, regression_box: bool = False) -> bytes:
    buf = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            idx = (y * width + x) * 3
            if regression_box and 16 <= x < width - 16 and 16 <= y < height - 16:
                buf[idx] = 255
                buf[idx + 1] = 20
                buf[idx + 2] = 20
            else:
                buf[idx] = 240
                buf[idx + 1] = 240
                buf[idx + 2] = 240
    return bytes(buf)


def test_immutable_walls_and_constants() -> None:
    assert IMMUTABLE_WALLS == frozenset(
        {
            "captcha_or_turnstile",
            "missing_login_or_mfa",
            "kyc_identity_verification",
            "outbound_financial_spend",
            "secret_keystore_or_private_key_access",
        }
    )
    assert MODEL_SLUG_JEV_1_16_0
    assert SEMVER_3_0_0


def test_shim_public_exports() -> None:
    for sym in (
        "EXECUTION_KIND_LOCAL",
        "HOSTED_JEV_VISION_EXECUTION_KIND",
        "VisualPrGateConfig",
        "TileDiffResult",
        "VisualPrReceipt",
        "VisualPrGate",
        "R7OracleResult",
        "run_visual_pr_gate",
        "run_visual_pr_gate_safe",
        "format_visual_gate_error",
        "run_cli_visual_qa",
        "run_cli_auto_pr_visual_reflex",
        "compute_image_diff_metrics",
        "verify_r7_before_after",
        "append_jev_outcome",
        "load_ppm_rgb",
        "rasterize_svg_to_rgb",
        "check_svg_structural_invariants",
        "diff_html_snapshots",
        "_assert_kill_switch_clear",
    ):
        assert hasattr(visual_pr_gate, sym), f"visual_pr_gate missing {sym}"

    for sym in (
        "SCHEMA_VERSION",
        "TabSnapshot",
        "ABDiffReceipt",
        "load_blind_assertions",
        "load_journey",
        "compare_tab_snapshots",
        "run_ab_diff",
        "main",
    ):
        assert hasattr(ab_diff_runner, sym), f"ab_diff_runner missing {sym}"

    for sym in (
        "run_visual_qa",
        "CaptureContainmentError",
        "DEFAULT_CAPTURE_CODEC",
        "DEFAULT_CAPTURE_QUALITY",
        "DEFAULT_RING_BUFFER_MAX_BYTES",
        "DEFAULT_CAPTURE_TTL_HOURS",
        "CAPTURE_META_SCHEMA_VERSION",
        "resolve_visual_qa_capture_root",
        "validate_private_capture_path",
        "write_capture_metadata",
        "enforce_capture_ring_buffer",
    ):
        assert hasattr(visual_qa_runner, sym), f"visual_qa_runner missing {sym}"


def test_engine_detects_seeded_pixel_regression(tmp_path: Path) -> None:
    engine = VisualVerificationEngine(ops_dir=tmp_path / ".ops")
    before_path = tmp_path / "before.png"
    after_path = tmp_path / "after.png"
    before_path.write_bytes(encode_png_rgb(64, 64, _make_rgb(64, 64, regression_box=False)))
    after_path.write_bytes(encode_png_rgb(64, 64, _make_rgb(64, 64, regression_box=True)))

    from fractalpus.cul.visual_engine import compute_image_diff_metrics

    same_metrics = compute_image_diff_metrics(before_path, before_path)
    diff_metrics = compute_image_diff_metrics(before_path, after_path)
    assert diff_metrics != same_metrics
    assert engine.model_slug == MODEL_SLUG_JEV_1_16_0


def test_engine_emits_schema_valid_defect_receipt(tmp_path: Path) -> None:
    engine = VisualVerificationEngine(ops_dir=tmp_path / ".ops")
    out_jsonl = tmp_path / "defects.jsonl"
    rec = engine.emit_defect(
        jsonl_path=out_jsonl,
        track="visual-qa",
        defect_domain="layout",
        defect_class="pixel_regression",
        severity="P1",
        normalized_target="https://example.local/app",
        step_or_action="pr_gate",
        error_code_class="VISUAL_DRIFT",
        title="Seeded regression detected",
        summary="Seeded red box regression detected in after.png",
    )
    assert rec["severity"] == "P1"
    assert len(rec["fingerprint_16"]) == 16
    assert out_jsonl.exists()
    stored = json.loads(out_jsonl.read_text(encoding="utf-8").strip())
    assert stored["fingerprint"] == rec["fingerprint"]


def test_kill_switch_and_privacy_rail_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    ks_file = ops_dir / "cul_kill_switch"
    ks_file.write_text("1", encoding="utf-8")

    engine = VisualVerificationEngine(ops_dir=ops_dir)
    with pytest.raises(KillSwitchError):
        engine.assert_kill_switch_clear()

    ks_file.unlink()
    monkeypatch.setenv("CUL_KILL_SWITCH", "true")
    with pytest.raises(KillSwitchError):
        engine.assert_kill_switch_clear()
    monkeypatch.delenv("CUL_KILL_SWITCH", raising=False)

    # Repo-contained capture path must fail closed with CaptureContainmentError.
    repo_root = Path(__file__).resolve().parents[1]
    bad_capture = repo_root / "tests" / "should_never_capture.png"
    with pytest.raises(CaptureContainmentError):
        validate_private_capture_path(bad_capture, repo_root=repo_root)


def test_resolve_visual_qa_capture_root_portable_when_env_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.cul.visual_engine import resolve_visual_qa_capture_root

    monkeypatch.delenv("FRACTALPUS_VISUAL_QA_CAPTURE_ROOT", raising=False)
    monkeypatch.delenv("FRACTALPUS_OPS_ROOT", raising=False)

    resolved = resolve_visual_qa_capture_root(repo_root=tmp_path)
    resolved_posix = resolved.as_posix().lower()
    assert "fractalpus-ops" not in resolved_posix
    assert not resolved_posix.startswith("d:/fractalpus-ops")
    assert resolved == (
        Path.home() / ".local" / "share" / "fractalpus" / "dogfood" / "visual_qa"
    ).resolve(strict=False)


def test_visual_engine_has_no_hardcoded_fractalpus_ops_path() -> None:
    src_path = Path(__file__).resolve().parents[1] / "fractalpus" / "cul" / "visual_engine.py"
    text = src_path.read_text(encoding="utf-8")
    assert "fractalpus-ops" not in text.lower()
    assert "d:/fractalpus-ops" not in text.lower()


def test_live_cli_visual_gate_and_review_ux_entrypoints(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fractalpus.cli import main as cli_main

    gate_rc = cli_main(["cul", "visual-gate", "--json"])
    assert gate_rc == 0
    gate_payload = json.loads(capsys.readouterr().out)
    assert gate_payload["ok"] is True
    assert gate_payload["gate"] == "VisualPrGate"

    before_path = tmp_path / "before.png"
    after_path = tmp_path / "after.png"
    before_path.write_bytes(encode_png_rgb(64, 64, _make_rgb(64, 64, regression_box=False)))
    after_path.write_bytes(encode_png_rgb(64, 64, _make_rgb(64, 64, regression_box=True)))

    same_rc = cli_main(
        ["cul", "review-ux", "--before", str(before_path), "--after", str(before_path), "--json"]
    )
    assert same_rc == 0
    same_payload = json.loads(capsys.readouterr().out)

    diff_rc = cli_main(
        ["cul", "review-ux", "--before", str(before_path), "--after", str(after_path), "--json"]
    )
    assert diff_rc == 0
    diff_payload = json.loads(capsys.readouterr().out)

    assert same_payload["metrics"] != diff_payload["metrics"]

