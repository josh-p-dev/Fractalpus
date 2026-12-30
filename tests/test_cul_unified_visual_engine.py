"""Behavioral contract tests for canonical VisualVerificationEngine and shims."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.ghost_hands import ab_diff_runner, visual_pr_gate, visual_qa_runner
from fractalpus.ghost_hands.errors import KillSwitchError
from fractalpus.ghost_hands.jev_vision_pyramid import encode_png_rgb
from fractalpus.ghost_hands.visual_engine import (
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

    from fractalpus.ghost_hands.visual_engine import compute_image_diff_metrics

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
    assert rec["fingerprint_16"] == rec["fingerprint"][:16]
    assert out_jsonl.exists()
    stored = json.loads(out_jsonl.read_text(encoding="utf-8").strip())
    assert stored["fingerprint"] == rec["fingerprint"]


def test_kill_switch_and_privacy_rail_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    ks_file = ops_dir / "ghost_hands_kill_switch"
    ks_file.write_text("1", encoding="utf-8")

    engine = VisualVerificationEngine(ops_dir=ops_dir)
    with pytest.raises(KillSwitchError):
        engine.assert_kill_switch_clear()

    ks_file.unlink()
    monkeypatch.setenv("GHOST_HANDS_KILL_SWITCH", "true")
    with pytest.raises(KillSwitchError):
        engine.assert_kill_switch_clear()
    monkeypatch.delenv("GHOST_HANDS_KILL_SWITCH", raising=False)

    # Repo-contained capture path must fail closed with CaptureContainmentError.
    repo_root = Path(__file__).resolve().parents[1]
    bad_capture = repo_root / "tests" / "should_never_capture.png"
    with pytest.raises(CaptureContainmentError):
        validate_private_capture_path(bad_capture, repo_root=repo_root)


def test_resolve_visual_qa_capture_root_portable_when_env_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.ghost_hands.visual_engine import resolve_visual_qa_capture_root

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
    src_path = Path(__file__).resolve().parents[1] / "fractalpus" / "ghost_hands" / "visual_engine.py"
    text = src_path.read_text(encoding="utf-8")
    assert "fractalpus-ops" not in text.lower()
    assert "d:/fractalpus-ops" not in text.lower()


def test_live_cli_visual_gate_and_review_ux_entrypoints(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fractalpus.cli import main as cli_main

    gate_rc = cli_main(["hands", "visual-gate", "--json"])
    assert gate_rc == 0
    gate_payload = json.loads(capsys.readouterr().out)
    assert gate_payload["ok"] is True
    assert gate_payload["gate"] == "VisualPrGate"

    before_path = tmp_path / "before.png"
    after_path = tmp_path / "after.png"
    before_path.write_bytes(encode_png_rgb(64, 64, _make_rgb(64, 64, regression_box=False)))
    after_path.write_bytes(encode_png_rgb(64, 64, _make_rgb(64, 64, regression_box=True)))

    same_rc = cli_main(
        ["hands", "review-ux", "--before", str(before_path), "--after", str(before_path), "--json"]
    )
    assert same_rc == 0
    same_payload = json.loads(capsys.readouterr().out)

    diff_rc = cli_main(
        ["hands", "review-ux", "--before", str(before_path), "--after", str(after_path), "--json"]
    )
    assert diff_rc == 0
    diff_payload = json.loads(capsys.readouterr().out)

    assert same_payload["metrics"] != diff_payload["metrics"]


def test_run_visual_qa_missing_target_does_not_raise_typeerror() -> None:
    from fractalpus.ghost_hands.visual_engine import run_visual_qa

    try:
        res = run_visual_qa(target="missing.html")
        assert isinstance(res, dict)
    except TypeError as exc:
        pytest.fail(f"run_visual_qa raised unexpected TypeError: {exc}")
    except (FileNotFoundError, ValueError, RuntimeError):
        pass


def test_assert_kill_switch_clear_signals_and_sentinels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.ghost_hands.visual_engine import _assert_kill_switch_clear

    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", raising=False)
    monkeypatch.delenv("GHOST_HANDS_KILL_SWITCH", raising=False)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_path / "default_ops"))

    # Env vars
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", "1")
    with pytest.raises(KillSwitchError, match="FRACTALPUS_GHOST_HANDS_KILL_SWITCH"):
        _assert_kill_switch_clear()
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", raising=False)

    monkeypatch.setenv("GHOST_HANDS_KILL_SWITCH", "1")
    with pytest.raises(KillSwitchError, match="GHOST_HANDS_KILL_SWITCH"):
        _assert_kill_switch_clear()
    monkeypatch.delenv("GHOST_HANDS_KILL_SWITCH", raising=False)

    # Explicit kill_switch_path file sentinel
    ks_explicit = tmp_path / "explicit_ks"
    ks_explicit.write_text("engaged", encoding="utf-8")
    with pytest.raises(KillSwitchError):
        _assert_kill_switch_clear(kill_switch_path=ks_explicit)

    # ops_dir directory sentinel containing ghost_hands_kill_switch
    ops_dir = tmp_path / "ops_dir"
    ops_dir.mkdir()
    ops_ks = ops_dir / "ghost_hands_kill_switch"
    ops_ks.write_text("1", encoding="utf-8")
    with pytest.raises(KillSwitchError):
        _assert_kill_switch_clear(ops_dir=ops_dir)

    # repo_root .ops/ghost_hands_kill_switch
    repo_root = tmp_path / "repo"
    (repo_root / ".ops").mkdir(parents=True)
    repo_ks = repo_root / ".ops" / "ghost_hands_kill_switch"
    repo_ks.write_text("yes", encoding="utf-8")
    with pytest.raises(KillSwitchError):
        _assert_kill_switch_clear(repo_root=repo_root)

    # Disengaged values do not raise
    for val in ("0", "false", "off"):
        ks_explicit.write_text(val, encoding="utf-8")
        ops_ks.write_text(val, encoding="utf-8")
        repo_ks.write_text(val, encoding="utf-8")
        _assert_kill_switch_clear(
            ops_dir=ops_dir,
            kill_switch_path=ks_explicit,
            repo_root=repo_root,
        )


def test_capture_tab_snapshot_dhash_fallback_uses_in_module_decoder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import base64

    import fractalpus.ghost_hands.visual_engine as ve

    png_bytes = encode_png_rgb(8, 8, _make_rgb(8, 8))
    b64 = base64.b64encode(png_bytes).decode("ascii")

    calls = {"dhash": 0}
    real_dhash = ve.compute_dhash_64

    def _flaky_dhash(data: bytes) -> str:
        calls["dhash"] += 1
        if calls["dhash"] == 1:
            raise ValueError("forced first dhash failure")
        return real_dhash(data)

    monkeypatch.setattr(ve, "compute_dhash_64", _flaky_dhash)

    class _FakeManager:
        async def send_command(
            self,
            session_id: str,
            method: str,
            params: dict | None = None,
            timeout: float = 10.0,
        ) -> dict:
            if method == "Page.captureScreenshot":
                return {"result": {"data": b64}}
            if method == "Runtime.evaluate":
                return {"result": {"result": {"value": {"title": "ok", "url": "https://example.local"}}}}
            return {"result": {}}

    snap = asyncio.run(
        ve._run_tab_journey(
            _FakeManager(),
            "sess-1",
            "https://example.local",
            "primary",
            [],
            timeout=5.0,
            browser_pid=None,
            initial_hwnd=None,
        )
    )
    assert calls["dhash"] == 2
    assert snap.screenshot_dhash != ""


def test_run_visual_qa_emits_visual_qa_runner_organ_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fractalpus.ghost_hands.visual_engine as ve
    import fractalpus.octopus_ledger.emitter as ledger_emitter

    emitted: list[tuple[str, dict]] = []

    def _capture_activation(organ_id: str, **kwargs):
        emitted.append((organ_id, kwargs))
        return {"ok": True}

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _capture_activation)

    # Exception path
    with pytest.raises(Exception):
        ve.run_visual_qa(
            target=str(tmp_path / "does_not_exist.html"),
            vision_mode="dom-only",
        )
    assert emitted
    assert emitted[-1][0] == "fractalpus.ghost_hands.visual_qa_runner"
    assert emitted[-1][1]["decision_contract"]["identified_consumer"] == "fractalpus.ghost_hands.visual_qa_runner"

    # Success / non-exception path
    emitted.clear()
    html_path = tmp_path / "page.html"
    html_path.write_text("<html><body><h1>ok</h1></body></html>", encoding="utf-8")

    ve.run_visual_qa(
        target=str(html_path),
        out_path=tmp_path / "out.json",
        vision_mode="dom-only",
    )
    assert emitted
    assert emitted[-1][0] == "fractalpus.ghost_hands.visual_qa_runner"
    assert emitted[-1][1]["decision_contract"]["identified_consumer"] == "fractalpus.ghost_hands.visual_qa_runner"


def test_facade_consumes_ops_dir_and_enforces_kill_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fractalpus.ghost_hands.visual_engine as ve

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", raising=False)
    monkeypatch.delenv("GHOST_HANDS_KILL_SWITCH", raising=False)

    seen_kwargs: dict[str, dict] = {}
    for name, fn_name in (
        ("ab_diff", "run_ab_diff"),
        ("pr_gate", "run_visual_pr_gate"),
        ("pr_gate_safe", "run_visual_pr_gate_safe"),
        ("visual_qa", "run_visual_qa"),
    ):
        def _make_stub(key: str):
            def _stub(**kwargs):
                seen_kwargs[key] = kwargs
                return {"ok": True, "runner": key}
            return _stub
        monkeypatch.setattr(ve, fn_name, _make_stub(name))

    engine = ve.VisualVerificationEngine(ops_dir=ops_dir)
    for name in ("ab_diff", "pr_gate", "pr_gate_safe", "visual_qa"):
        res = getattr(engine, name)(ops_dir=ops_dir, extra="val")
        assert res["ok"] is True
        assert "ops_dir" not in seen_kwargs[name]
        assert seen_kwargs[name]["extra"] == "val"

    # pr_gate_safe must enforce kill-switch preflight
    (ops_dir / "ghost_hands_kill_switch").write_text("1", encoding="utf-8")
    with pytest.raises(KillSwitchError):
        engine.pr_gate_safe(ops_dir=ops_dir)

