"""Behavioral pytest suite for multimodal QA gates and federated C5 Arrival Tablets.

Covers:
  - Part 1: ``fractalpus.multimodal_qa`` (#2594)
  - Part 2: ``fractalpus.tablets_federated`` (#2596)

All synthetic paths, credentials, IPs, and capture filenames are constructed
dynamically at runtime to satisfy public hygiene checks.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import wave
import zlib

import pytest

from fractalpus.federation_consent import record_consent_decision
from fractalpus.multimodal_qa import (
    __main__ as mmqa_cli,
    assert_privacy_safe_path,
    evaluate_audio_qa,
    evaluate_visual_qa,
    inspect_html_text,
    inspect_png_bytes,
    run_multimodal_qa_gate,
    run_smartscript_qa_gate,
    scrub_local_path,
    scrub_value,
)
from fractalpus.proof_carrying_capsules import ProofCarryingCapsule
from fractalpus.tablets_federated import (
    CURATED_DOMAIN_PACKS,
    DEFAULT_TABLETS_SUBDIR,
    MAX_TABLET_BYTES,
    TABLET_EXPORT_CAPABILITY_ID,
    TABLET_IMPORT_CAPABILITY_ID,
    DomainPackTablet,
    SignedTabletCapsule,
    TabletBudgetError,
    TabletHygieneError,
    TabletKeyring,
    TabletTrustPolicy,
    __main__ as tablets_cli,
    build_all_curated_tablets,
    check_tablet_federation_consent,
    compute_capsule_id,
    export_signed_tablet,
    get_curated_tablet,
    import_signed_tablets,
    scan_tablet_hygiene,
    scrub_tablet_payload,
    sign_tablet_capsule,
    to_proof_carrying_capsule,
    validate_tablet_budget,
    verify_tablet_capsule,
)


# ---------------------------------------------------------------------------
# Pure-stdlib synthetic fixture helpers
# ---------------------------------------------------------------------------


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_png_bytes(
    width: int,
    height: int,
    pixel_fn,
) -> bytes:
    """Build a valid 8-bit RGB PNG using only struct + zlib."""
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type 0 (None)
        for x in range(width):
            r, g, b = pixel_fn(x, y)
            raw.extend((r & 0xFF, g & 0xFF, b & 0xFF))
    idat = zlib.compress(bytes(raw))
    return sig + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _make_checkerboard_png(size: int = 32, dark: int = 0, light: int = 255) -> bytes:
    return _make_png_bytes(
        size,
        size,
        lambda x, y: (light, light, light) if ((x // 4 + y // 4) % 2 == 0) else (dark, dark, dark),
    )


def _make_uniform_png(size: int = 32, rgb: tuple[int, int, int] = (200, 200, 200)) -> bytes:
    return _make_png_bytes(size, size, lambda _x, _y: rgb)


def _make_valid_html() -> str:
    return (
        '<!doctype html><html lang="en"><head>'
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Synthetic Accessible QA Fixture</title>"
        "<style>body { color: #111111; background-color: #ffffff; }</style>"
        "</head><body>"
        '<img src="fixture.png" alt="Synthetic preview">'
        '<label for="email-field">Email</label>'
        '<input id="email-field" type="email">'
        "</body></html>"
    )


def _write_wav(
    path: Path,
    samples: list[int],
    *,
    sample_rate: int = 16000,
    channels: int = 1,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


def _sine_samples(
    duration_s: float = 0.5,
    *,
    sample_rate: int = 16000,
    freq_hz: float = 440.0,
    amplitude: float = 0.5,
) -> list[int]:
    n = int(round(duration_s * sample_rate))
    return [
        max(-32767, min(32767, int(round(32767.0 * amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)))))
        for i in range(n)
    ]


def _read_ledger_events(repo_root: Path) -> list[dict]:
    ledger = repo_root / ".ops" / "capability_ledger.jsonl"
    assert ledger.is_file(), f"Expected ledger at {ledger}"
    return [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]


def _assert_linked_ledger_pair(events: list[dict], capability_id: str, expected_provenance: str) -> None:
    matching = [ev for ev in events if ev.get("capability_id") == capability_id]
    invoked = [ev for ev in matching if ev.get("stage") == "invoked"]
    effective = [ev for ev in matching if ev.get("stage") == "effective"]
    assert invoked, f"Missing invoked event for {capability_id}"
    assert effective, f"Missing effective event for {capability_id}"
    for ev in invoked + effective:
        prov = ev.get("provenance")
        assert isinstance(prov, str)
        assert prov == expected_provenance
    inv_ids = {ev.get("event_id") for ev in invoked if ev.get("event_id")}
    assert any(ev.get("parent_event_id") in inv_ids for ev in effective)


def _ed25519_pair(seed: bytes = b"mg13-deterministic-ed25519-seed"):
    def _signer(payload: bytes) -> bytes:
        return hashlib.sha256(seed + b":" + payload).digest()

    def _verifier(payload: bytes, sig: bytes) -> bool:
        expected = hashlib.sha256(seed + b":" + payload).digest()
        return bytes(sig) == expected

    return _signer, _verifier


def _make_hmac_keyring(key_id: str = "test-hmac-1", secret: bytes = b"mg13-synthetic-hmac-secret-bytes") -> TabletKeyring:
    return TabletKeyring(hmac_keys={key_id: secret})


def _make_ed25519_keyring(key_id: str = "test-ed-1", seed: bytes = b"mg13-ed-seed") -> TabletKeyring:
    signer, verifier = _ed25519_pair(seed)
    return TabletKeyring(ed25519_signers={key_id: signer}, ed25519_verifiers={key_id: verifier})


def _synthetic_win_user_path() -> str:
    return "C:" + "\\Us" + "ers\\" + "alice" + "\\proj\\data.json"


def _synthetic_unc_path() -> str:
    return "\\\\" + "fileserver01" + "\\" + "share" + "\\artifact.json"


def _synthetic_macos_user_path() -> str:
    return "/Us" + "ers/" + "alice" + "/Desktop/notes.txt"


def _synthetic_linux_home_path() -> str:
    return "/ho" + "me/" + "bob" + "/work/config.yml"


def _synthetic_cul_capture_name() -> str:
    return "sample." + "cul" + "-" + "cap" + "ture.png"


def _synthetic_ops_captures_path() -> str:
    return ".o" + "ps/" + "cap" + "tures/shot.png"


def _synthetic_rfc1918_ip() -> str:
    return "192" + "." + "168" + "." + "1" + "." + "42"


def _synthetic_link_local_ip() -> str:
    return "169" + "." + "254" + "." + "10" + "." + "7"


def _synthetic_pem_header() -> str:
    return "-----" + "BE" + "GIN " + "RSA " + "PRIV" + "ATE " + "KEY" + "-----"


def _synthetic_tokens() -> dict[str, str]:
    return {
        "github_token": "gh" + "p_" + ("A1b2" * 6),
        "openai_style_key": "sk" + "-" + "proj-" + ("x9Y8" * 6),
        "aws_access_key": "AK" + "IA" + "0123456789ABCDEF",
        "slack_token": "xo" + "xb-" + "1234567890-abcdef",
        "google_api_key": "AI" + "za" + ("0123456789" * 3) + "abcde",
        "huggingface_token": "hf" + "_" + ("Z9y8" * 6),
        "gitlab_token": "gl" + "pat-" + ("mN12" * 6),
    }


def _recompute_tablet_and_capsule_id(raw_cap: dict) -> dict:
    updated = copy.deepcopy(raw_cap)
    body = {k: v for k, v in updated.items() if k not in {"capsule_id", "signature"}}
    updated["capsule_id"] = compute_capsule_id(body)
    return updated


def _resign_raw_capsule(raw_cap: dict, keyring: TabletKeyring, key_id: str, scheme: str = "hmac-sha256") -> dict:
    rebuilt = _recompute_tablet_and_capsule_id(raw_cap)
    rebuilt["signature"] = None
    parsed = SignedTabletCapsule.from_dict(rebuilt)
    sig_hex = keyring.sign(scheme, key_id, parsed.signing_bytes())
    rebuilt["signature"] = {"algorithm": scheme, "key_id": key_id, "sig_hex": sig_hex}
    return rebuilt


# ===========================================================================
# Part 1: Multimodal Visual & Audio QA Gates (#2594)
# ===========================================================================


class TestMultimodalVisualAndAudioQA:
    """Behavioral tests for fractalpus.multimodal_qa."""

    def test_png_inspection_cases(self) -> None:
        good = inspect_png_bytes(_make_checkerboard_png(32))
        assert good["ok"] is True
        assert good["dimensions"] == (32, 32)
        assert good["contrast_ratio"] is not None and good["contrast_ratio"] >= 3.0
        assert good["is_blank"] is False

        blank = inspect_png_bytes(_make_uniform_png(32, (255, 255, 255)))
        assert blank["ok"] is False
        assert "blank_or_uniform_image" in blank["issues"]

        low_contrast = inspect_png_bytes(_make_checkerboard_png(32, dark=140, light=165))
        assert low_contrast["ok"] is False
        assert "low_contrast" in low_contrast["issues"]

        tiny = inspect_png_bytes(_make_checkerboard_png(8))
        assert tiny["ok"] is False
        assert "dimensions_below_minimum" in tiny["issues"]

        bad_sig = inspect_png_bytes(b"NOT_A_PNG_AT_ALL")
        assert bad_sig["ok"] is False
        assert "invalid_png_signature" in bad_sig["issues"]

        missing_ihdr = inspect_png_bytes(b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IEND", b""))
        assert missing_ihdr["ok"] is False
        assert "missing_png_ihdr" in missing_ihdr["issues"]

        truncated = inspect_png_bytes(b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 99) + b"IHDR" + b"abc")
        assert truncated["ok"] is False
        assert "truncated_png_chunk" in truncated["issues"]
        assert "missing_png_ihdr" in truncated["issues"]

    def test_html_inspection_cases(self) -> None:
        valid = inspect_html_text(_make_valid_html())
        assert valid["ok"] is True
        assert valid["issues"] == []
        assert valid["contrast_ratio"] is not None and valid["contrast_ratio"] >= 4.5

        missing_all = inspect_html_text("<html><body></body></html>")
        assert missing_all["ok"] is False
        assert "missing_viewport_meta" in missing_all["issues"]
        assert "missing_title" in missing_all["issues"]
        assert "missing_html_lang" in missing_all["issues"]

        bad_a11y_layout = inspect_html_text(
            '<!doctype html><html lang="en"><head>'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "<title>Bad Fixture</title>"
            "<style>.box { width: 2600px; overflow: visible; color: #999999; background-color: #aaaaaa; }</style>"
            "</head><body>"
            '<img src="x.png">'
            '<input type="text">'
            "</body></html>"
        )
        assert bad_a11y_layout["ok"] is False
        assert "img_missing_alt" in bad_a11y_layout["issues"]
        assert "unlabeled_form_input" in bad_a11y_layout["issues"]
        assert "overflow_risk_fixed_width" in bad_a11y_layout["issues"]
        assert "overflow_visible_fixed_width" in bad_a11y_layout["issues"]
        assert "low_contrast" in bad_a11y_layout["issues"]

    def test_jev_review_questions_and_outcomes(self, tmp_path: Path) -> None:
        png_path = tmp_path / "good.png"
        png_path.write_bytes(_make_checkerboard_png(32))
        captured_questions: list[dict] = []

        def _make_caller(choice: str, confidence: float):
            def _caller(_state, questions, **_kwargs):
                captured_questions.clear()
                captured_questions.extend(questions)
                return {
                    "status": "ok",
                    "answered_model": "jev-1.16.0",
                    "call_id": f"call-{choice}",
                    "answer": {
                        "visual_pass": {"noul": 0.9 if choice == "act" else 0.2, "confidence": confidence},
                        "visual_quality": {"score": 0.92, "confidence": confidence},
                        "triage_decision": {"choice": choice, "confidence": confidence},
                    },
                }

            return _caller

        res_act = evaluate_visual_qa(
            png_path,
            provenance="synthetic_render",
            enable_jev=True,
            jev_caller=_make_caller("act", 0.95),
        )
        assert res_act.status == "PASS"
        assert res_act.decision == "act"
        assert res_act.jev_used is True
        assert res_act.jev_provenance == "hosted_jev"
        q_by_id = {q["id"]: q["type"] for q in captured_questions}
        assert q_by_id.get("visual_pass") == "noul"
        assert q_by_id.get("visual_quality") == "score"
        assert q_by_id.get("triage_decision") == "choice"
        assert q_by_id.get("primary_region") == "box"

        res_esc = evaluate_visual_qa(
            png_path,
            provenance="synthetic_render",
            enable_jev=True,
            jev_caller=_make_caller("escalate", 0.85),
        )
        assert res_esc.status == "ESCALATE"
        assert res_esc.decision == "escalate"
        assert res_esc.jev_used is True
        assert res_esc.jev_provenance == "hosted_jev"

        res_low_conf = evaluate_visual_qa(
            png_path,
            provenance="synthetic_render",
            enable_jev=True,
            jev_confidence_threshold=0.80,
            jev_caller=_make_caller("act", 0.45),
        )
        assert res_low_conf.status == "ESCALATE"
        assert res_low_conf.decision == "escalate"
        assert res_low_conf.jev_used is True
        assert res_low_conf.jev_provenance == "hosted_jev"
        assert "jev_low_confidence" in res_low_conf.issues

        res_hold = evaluate_visual_qa(
            png_path,
            provenance="synthetic_render",
            enable_jev=True,
            jev_caller=_make_caller("hold", 0.91),
        )
        assert res_hold.status == "HOLD"
        assert res_hold.decision == "hold"
        assert res_hold.jev_used is True
        assert res_hold.jev_provenance == "hosted_jev"

        # HTML fixture does not include box question and escalates as metadata-only
        html_path = tmp_path / "good.html"
        html_path.write_text(_make_valid_html(), encoding="utf-8")
        res_html = evaluate_visual_qa(
            html_path,
            provenance="repo_static_asset",
            enable_jev=True,
            jev_caller=_make_caller("act", 0.93),
        )
        assert res_html.status == "ESCALATE"
        assert res_html.decision == "escalate"
        assert "html_metadata_only_no_rendered_image" in res_html.issues
        assert res_html.checks["visual_confirmation_mode"] == "metadata_only"
        assert res_html.checks["rendered_image_attached"] is False
        assert res_html.jev_used is True
        assert res_html.jev_provenance == "hosted_jev"
        html_q_ids = {q["id"] for q in captured_questions}
        assert "primary_region" not in html_q_ids

    def test_html_hosted_jev_metadata_only_and_blank_body_fail_closed(self, tmp_path: Path) -> None:
        def _act_caller(_state, _questions, **_kwargs):
            return {
                "status": "ok",
                "answered_model": "jev-1.16.0",
                "call_id": "call-html-act",
                "answer": {
                    "visual_pass": {"noul": 0.95, "confidence": 0.99},
                    "visual_quality": {"score": 0.95, "confidence": 0.99},
                    "triage_decision": {"choice": "act", "confidence": 0.99},
                },
            }

        non_blank_path = tmp_path / "non_blank.html"
        non_blank_path.write_text(_make_valid_html(), encoding="utf-8")
        res_non_blank = evaluate_visual_qa(
            non_blank_path,
            provenance="repo_static_asset",
            enable_jev=True,
            jev_caller=_act_caller,
        )
        assert res_non_blank.status == "ESCALATE"
        assert res_non_blank.decision == "escalate"
        assert "html_metadata_only_no_rendered_image" in res_non_blank.issues
        assert res_non_blank.checks["visual_confirmation_mode"] == "metadata_only"
        assert res_non_blank.checks["rendered_image_attached"] is False
        assert res_non_blank.checks["is_blank"] is False
        assert res_non_blank.jev_used is True
        assert res_non_blank.jev_provenance == "hosted_jev"

        blank_variants = [
            (
                "empty_body.html",
                '<!doctype html><html lang="en"><head>'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                "<title>Empty</title></head><body>   </body></html>",
            ),
            (
                "non_visible_body.html",
                '<!doctype html><html lang="en"><head>'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                "<title>Script Only</title></head><body>"
                "<!-- comment only -->"
                "<script>window.x = 'hello';</script>"
                "<style>body { color: #111; background-color: #fff; }</style>"
                "<noscript>fallback</noscript>"
                "<template><p>hidden template</p></template>"
                "</body></html>",
            ),
        ]
        for filename, html_text in blank_variants:
            inspected = inspect_html_text(html_text)
            assert inspected["ok"] is False
            assert inspected["is_blank"] is True
            assert "empty_visible_body" in inspected["issues"]

            blank_path = tmp_path / filename
            blank_path.write_text(html_text, encoding="utf-8")
            res_blank = evaluate_visual_qa(
                blank_path,
                provenance="repo_static_asset",
                enable_jev=True,
                jev_caller=_act_caller,
            )
            assert res_blank.status == "FAIL"
            assert res_blank.decision == "hold"
            assert res_blank.checks["is_blank"] is True
            assert "empty_visible_body" in res_blank.issues
            assert res_blank.checks["visual_confirmation_mode"] == "metadata_only"
            assert res_blank.checks["rendered_image_attached"] is False
            assert res_blank.jev_used is True

    def test_png_rgb_trns_matches_rgba_transparency(self) -> None:
        sig = b"\x89PNG\r\n\x1a\n"
        size = 32

        def _build_rgb_trns_png(opaque_rgb: tuple[int, int, int], key_rgb: tuple[int, int, int]) -> bytes:
            ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
            trns = struct.pack(">HHH", key_rgb[0], key_rgb[1], key_rgb[2])
            raw = bytearray()
            for y in range(size):
                raw.append(0)
                for x in range(size):
                    rgb = opaque_rgb if ((x // 4 + y // 4) % 2 == 0) else key_rgb
                    raw.extend(rgb)
            return (
                sig
                + _png_chunk(b"IHDR", ihdr)
                + _png_chunk(b"tRNS", trns)
                + _png_chunk(b"IDAT", zlib.compress(bytes(raw)))
                + _png_chunk(b"IEND", b"")
            )

        def _build_rgba_png(opaque_rgb: tuple[int, int, int], key_rgb: tuple[int, int, int]) -> bytes:
            ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
            raw = bytearray()
            for y in range(size):
                raw.append(0)
                for x in range(size):
                    if (x // 4 + y // 4) % 2 == 0:
                        raw.extend((*opaque_rgb, 255))
                    else:
                        raw.extend((*key_rgb, 0))
            return (
                sig
                + _png_chunk(b"IHDR", ihdr)
                + _png_chunk(b"IDAT", zlib.compress(bytes(raw)))
                + _png_chunk(b"IEND", b"")
            )

        # Transparent pixels over white backdrop -> blank uniform white image
        trns_blank = inspect_png_bytes(_build_rgb_trns_png((255, 255, 255), (0, 0, 0)))
        rgba_blank = inspect_png_bytes(_build_rgba_png((255, 255, 255), (0, 0, 0)))
        assert trns_blank["ok"] is False
        assert rgba_blank["ok"] is False
        assert trns_blank["is_blank"] is True
        assert rgba_blank["is_blank"] is True
        assert trns_blank["contrast_ratio"] == rgba_blank["contrast_ratio"]
        assert trns_blank["luminance_variance"] == rgba_blank["luminance_variance"]
        assert "blank_or_uniform_image" in trns_blank["issues"]
        assert "blank_or_uniform_image" in rgba_blank["issues"]

        # Light-gray opaque + transparent pixels over white backdrop -> low contrast (not 21:1)
        trns_low = inspect_png_bytes(_build_rgb_trns_png((180, 180, 180), (0, 0, 0)))
        rgba_low = inspect_png_bytes(_build_rgba_png((180, 180, 180), (0, 0, 0)))
        assert trns_low["ok"] is False
        assert rgba_low["ok"] is False
        assert trns_low["is_blank"] == rgba_low["is_blank"] is False
        assert trns_low["contrast_ratio"] == rgba_low["contrast_ratio"]
        assert trns_low["luminance_variance"] == rgba_low["luminance_variance"]
        assert "low_contrast" in trns_low["issues"]
        assert "low_contrast" in rgba_low["issues"]

    def test_html_css_rgba_alpha_compositing_contrast(self) -> None:
        html_template = (
            '<!doctype html><html lang="en"><head>'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "<title>Alpha Contrast</title>"
            "<style>p {{ background-color:#fff;color:{fg}; }}</style>"
            "</head><body><p>Visible text</p></body></html>"
        )
        rgba_res = inspect_html_text(html_template.format(fg="rgba(0,0,0,0.2)"))
        opaque_res = inspect_html_text(html_template.format(fg="#ccc"))

        assert rgba_res["ok"] is False
        assert "low_contrast" in rgba_res["issues"]
        assert rgba_res["contrast_ratio"] is not None
        assert opaque_res["contrast_ratio"] is not None
        assert rgba_res["contrast_ratio"] < 4.5
        assert rgba_res["contrast_ratio"] == pytest.approx(1.6059, abs=1e-2)
        assert rgba_res["contrast_ratio"] == pytest.approx(opaque_res["contrast_ratio"], abs=1e-4)

    def test_audio_stereo_wav_stdlib_bs1770_channel_energy_sum(self, tmp_path: Path) -> None:
        mono = _sine_samples(1.0, sample_rate=48000, freq_hz=1000.0, amplitude=0.5)
        stereo_interleaved = [s for sample in mono for s in (sample, sample)]
        stereo_wav = _write_wav(
            tmp_path / "stereo_half_amp_1khz.wav",
            stereo_interleaved,
            sample_rate=48000,
            channels=2,
        )

        res = evaluate_audio_qa(stereo_wav, prefer_ffmpeg=False, prefer_native=False)
        assert res.backend.startswith("stdlib_wave+")
        assert res.backend.endswith("+python_fallback")
        assert res.integrated_lufs is not None
        assert res.integrated_lufs > -7.0
        assert res.integrated_lufs == pytest.approx(-6.71, abs=0.15)
        assert res.status == "ESCALATE"
        assert res.decision == "escalate"
        assert any(issue.startswith("loudness_above_target:") for issue in res.issues)

    def test_jev_fail_closed_and_privacy_egress_guards(self, tmp_path: Path) -> None:
        png_path = tmp_path / "good.png"
        png_path.write_bytes(_make_checkerboard_png(32))
        blank_path = tmp_path / "blank.png"
        blank_path.write_bytes(_make_uniform_png(32))

        def _raising_caller(_state, _questions, **_kwargs):
            raise RuntimeError("hosted jev boom")

        res_err = evaluate_visual_qa(
            png_path,
            enable_jev=True,
            jev_caller=_raising_caller,
        )
        assert res_err.status == "HOLD"
        assert res_err.decision == "hold"
        assert res_err.jev_used is False
        assert res_err.jev_provenance == "hosted_jev_unavailable"

        res_non_ok = evaluate_visual_qa(
            png_path,
            enable_jev=True,
            jev_caller=lambda *_a, **_k: {"status": "error", "error": "rate_limited"},
        )
        assert res_non_ok.status == "HOLD"
        assert res_non_ok.decision == "hold"
        assert res_non_ok.jev_used is False
        assert res_non_ok.jev_provenance == "hosted_jev_unavailable"

        called = False

        def _should_not_run(*_a, **_k):
            nonlocal called
            called = True
            return {"status": "ok"}

        res_blocked = evaluate_visual_qa(
            png_path,
            provenance="local_ephemeral_only",
            enable_jev=True,
            jev_caller=_should_not_run,
        )
        assert called is False
        assert res_blocked.status == "HOLD"
        assert res_blocked.decision == "hold"
        assert res_blocked.jev_used is False
        assert res_blocked.jev_provenance == "hosted_jev_blocked"

        # Deterministic failure overrides Jev "act" to FAIL/hold
        res_override = evaluate_visual_qa(
            blank_path,
            enable_jev=True,
            jev_caller=lambda *_a, **_k: {
                "status": "ok",
                "answer": {"triage_decision": {"choice": "act", "confidence": 0.99}},
            },
        )
        assert res_override.status == "FAIL"
        assert res_override.decision == "hold"
        assert res_override.jev_used is True

        # Invalid jev_confidence_threshold returns fail-closed HOLD
        for bad_thresh in (float("nan"), 1.5, -0.1):
            res_thresh = evaluate_visual_qa(
                png_path,
                enable_jev=True,
                jev_confidence_threshold=bad_thresh,
                jev_caller=_should_not_run,
            )
            assert res_thresh.status == "HOLD"
            assert res_thresh.decision == "hold"
            assert res_thresh.jev_used is False
            assert "invalid_jev_confidence_threshold" in res_thresh.issues
        assert called is False

    def test_privacy_rail_and_path_scrubbing(self, tmp_path: Path) -> None:
        forbidden_paths = [
            tmp_path / _synthetic_cul_capture_name(),
            tmp_path / _synthetic_ops_captures_path(),
            tmp_path / "desktop_1.png",
            tmp_path / "full_monitor.png",
            tmp_path / "full_screen.wav",
        ]
        for bad_path in forbidden_paths:
            with pytest.raises(ValueError):
                assert_privacy_safe_path(bad_path)
            with pytest.raises(ValueError):
                evaluate_visual_qa(bad_path)
            with pytest.raises(ValueError):
                evaluate_audio_qa(bad_path, prefer_ffmpeg=False, prefer_native=False)

        win_p = _synthetic_win_user_path()
        mac_p = _synthetic_macos_user_path()
        lin_p = _synthetic_linux_home_path()
        scrubbed_win = scrub_local_path(win_p)
        scrubbed_mac = scrub_local_path(mac_p)
        scrubbed_lin = scrub_local_path(lin_p)
        assert "alice" not in scrubbed_win
        assert "alice" not in scrubbed_mac
        assert "bob" not in scrubbed_lin

        nested = scrub_value({"win": win_p, "items": [mac_p, (lin_p, 42)]})
        assert "alice" not in nested["win"]
        assert "alice" not in nested["items"][0]
        assert "bob" not in nested["items"][1][0]
        assert nested["items"][1][1] == 42

    def test_audio_wav_qa_gate_matrix(self, tmp_path: Path) -> None:
        # Clean sine wave (~ -6 dBFS peak, within [-30, -8] LUFS)
        clean_wav = _write_wav(tmp_path / "clean.wav", _sine_samples(0.5, amplitude=0.5))
        res_clean = evaluate_audio_qa(clean_wav, prefer_ffmpeg=False, prefer_native=False)
        assert res_clean.status == "PASS"
        assert res_clean.decision == "act"
        assert res_clean.backend.startswith("stdlib_wave+")
        assert res_clean.backend.endswith("+python_fallback")
        assert res_clean.blood_verified is False
        assert res_clean.integrated_lufs is not None and math.isfinite(res_clean.integrated_lufs)
        assert -30.0 <= res_clean.integrated_lufs <= -8.0

        # Non-existent native binary falls back gracefully to python_fallback
        res_native_fb = evaluate_audio_qa(
            clean_wav,
            prefer_ffmpeg=False,
            prefer_native=True,
            native_bin=str(tmp_path / "does_not_exist_native_bin.exe"),
        )
        assert res_native_fb.status == "PASS"
        assert res_native_fb.blood_verified is False
        assert res_native_fb.backend.endswith("+python_fallback")

        # Clipped WAV
        clipped_samples = [32767 if (i % 2 == 0) else -32767 for i in range(8000)]
        clipped_wav = _write_wav(tmp_path / "clipped.wav", clipped_samples)
        res_clipped = evaluate_audio_qa(clipped_wav, prefer_ffmpeg=False, prefer_native=False)
        assert res_clipped.status == "FAIL"
        assert res_clipped.decision == "hold"
        assert any(
            i.startswith("clipping_ratio_exceeded") or i.startswith("peak_dbfs_exceeded")
            for i in res_clipped.issues
        )

        # Silent WAV
        silent_wav = _write_wav(tmp_path / "silent.wav", [0] * 8000)
        res_silent = evaluate_audio_qa(silent_wav, prefer_ffmpeg=False, prefer_native=False)
        assert res_silent.status == "FAIL"
        assert res_silent.decision == "hold"
        assert "audio_all_silent" in res_silent.issues

        # Excessive internal silence gap
        tone = _sine_samples(0.3, amplitude=0.5)
        gap_samples = tone + ([0] * int(16000 * 2.5)) + tone
        gap_wav = _write_wav(tmp_path / "gap.wav", gap_samples)
        res_gap = evaluate_audio_qa(gap_wav, prefer_ffmpeg=False, prefer_native=False, max_silence_gap_s=2.0)
        assert res_gap.status == "FAIL"
        assert res_gap.decision == "hold"
        assert any(i.startswith("silence_gap_exceeded") for i in res_gap.issues)

        # Out-of-range duration (too short & too long)
        short_wav = _write_wav(tmp_path / "short.wav", _sine_samples(0.05, amplitude=0.5))
        res_short = evaluate_audio_qa(short_wav, prefer_ffmpeg=False, prefer_native=False, min_duration_s=0.2)
        assert res_short.status == "FAIL"
        assert res_short.decision == "hold"

        res_long = evaluate_audio_qa(clean_wav, prefer_ffmpeg=False, prefer_native=False, max_duration_s=0.3)
        assert res_long.status == "FAIL"
        assert res_long.decision == "hold"

        # Loudness out-of-range (quiet non-silent tone above -45 dBFS threshold, below -30 LUFS)
        quiet_wav = _write_wav(tmp_path / "quiet.wav", _sine_samples(0.5, amplitude=0.02))
        res_quiet = evaluate_audio_qa(quiet_wav, prefer_ffmpeg=False, prefer_native=False)
        assert res_quiet.status == "ESCALATE"
        assert res_quiet.decision == "escalate"
        assert any(i.startswith("loudness_below_target") for i in res_quiet.issues)

        # Unsupported extension / missing file -> HOLD/hold
        bad_ext = tmp_path / "clip.ogg"
        bad_ext.write_bytes(b"OggS")
        res_ext = evaluate_audio_qa(bad_ext, prefer_ffmpeg=False, prefer_native=False)
        assert res_ext.status == "HOLD"
        assert res_ext.decision == "hold"

        res_missing = evaluate_audio_qa(tmp_path / "missing.wav", prefer_ffmpeg=False, prefer_native=False)
        assert res_missing.status == "HOLD"
        assert res_missing.decision == "hold"

    def test_runner_smartscript_and_capability_ledger(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        good_png = tmp_path / "good.png"
        good_png.write_bytes(_make_checkerboard_png(32))
        clean_wav = _write_wav(tmp_path / "clean.wav", _sine_samples(0.5, amplitude=0.5))
        silent_wav = _write_wav(tmp_path / "silent.wav", [0] * 8000)

        # Combined PASS with synthetic_test provenance
        receipt_ok = run_multimodal_qa_gate(
            visual_path=good_png,
            audio_path=clean_wav,
            repo_root=repo,
            ledger_provenance="synthetic_test",
            audio_kwargs={"prefer_ffmpeg": False, "prefer_native": False},
        )
        assert receipt_ok.status == "PASS"
        assert receipt_ok.decision == "act"

        events = _read_ledger_events(repo)
        _assert_linked_ledger_pair(events, "multimodal_qa.visual", "synthetic_test")
        _assert_linked_ledger_pair(events, "multimodal_qa.audio", "synthetic_test")

        # Combined fail-closed via SmartScript wrapper with live_execution provenance
        repo_live = tmp_path / "repo_live"
        repo_live.mkdir()
        env_fail = run_smartscript_qa_gate(
            visual_path=good_png,
            audio_path=silent_wav,
            repo_root=repo_live,
            ledger_provenance="live_execution",
            audio_kwargs={"prefer_ffmpeg": False, "prefer_native": False},
        )
        assert env_fail["ok"] is False
        assert env_fail["status"] == "FAIL"
        assert env_fail["decision"] == "hold"
        live_events = _read_ledger_events(repo_live)
        _assert_linked_ledger_pair(live_events, "multimodal_qa.visual", "live_execution")
        _assert_linked_ledger_pair(live_events, "multimodal_qa.audio", "live_execution")

        # No paths -> HOLD/hold
        receipt_empty = run_multimodal_qa_gate(repo_root=repo, emit_ledger=False)
        assert receipt_empty.status == "HOLD"
        assert receipt_empty.decision == "hold"

        # Invalid ledger_provenance raises ValueError
        with pytest.raises(ValueError):
            run_multimodal_qa_gate(
                visual_path=good_png,
                repo_root=repo,
                ledger_provenance="not_a_real_provenance",
            )

    def test_cli_entrypoints_and_subprocess(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        png_path = tmp_path / "cli_good.png"
        png_path.write_bytes(_make_checkerboard_png(32))
        wav_path = _write_wav(tmp_path / "cli_clean.wav", _sine_samples(0.5, amplitude=0.5))

        rc_vis = mmqa_cli.main(["visual", str(png_path), "--no-ledger", "--json"])
        assert rc_vis == 0
        vis_payload = json.loads(capsys.readouterr().out)
        assert vis_payload["status"] == "PASS"

        rc_aud = mmqa_cli.main(["audio", str(wav_path), "--no-ffmpeg", "--no-native", "--no-ledger", "--json"])
        assert rc_aud == 0
        aud_payload = json.loads(capsys.readouterr().out)
        assert aud_payload["status"] == "PASS"

        rc_run = mmqa_cli.main(["run", "--visual", str(png_path), "--audio", str(wav_path), "--no-ledger", "--json"])
        assert rc_run == 0
        run_payload = json.loads(capsys.readouterr().out)
        assert run_payload["status"] == "PASS"

        rc_ss = mmqa_cli.main(
            ["run", "--visual", str(png_path), "--audio", str(wav_path), "--smartscript", "--no-ledger", "--json"]
        )
        assert rc_ss == 0
        ss_payload = json.loads(capsys.readouterr().out)
        assert ss_payload["ok"] is True
        assert "receipt" in ss_payload

        repo_root = str(Path(__file__).resolve().parent.parent)
        sub_env = os.environ.copy()
        existing_pp = sub_env.get("PYTHONPATH", "")
        sub_env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pp}" if existing_pp else repo_root
        proc = subprocess.run(
            [sys.executable, "-m", "fractalpus.multimodal_qa", "visual", str(png_path), "--no-ledger", "--json"],
            cwd=repo_root,
            env=sub_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        sub_payload = json.loads(proc.stdout)
        assert sub_payload["status"] == "PASS"


# ===========================================================================
# Part 2: Domain-Pack Federated C5 Arrival Tablets (#2596)
# ===========================================================================


class TestFederatedDomainPackTablets:
    """Behavioral tests for fractalpus.tablets_federated."""

    def test_all_curated_packs_budget_roundtrip_and_hygiene(self) -> None:
        all_tablets = build_all_curated_tablets()
        expected_packs = ("video_ffmpeg_webgpu", "ml_cuda", "cad_3d", "game_engine")
        for pack in expected_packs:
            assert pack in CURATED_DOMAIN_PACKS
            assert pack in all_tablets
            tablet = all_tablets[pack]
            assert tablet.byte_size() < MAX_TABLET_BYTES
            rebuilt = DomainPackTablet.from_dict(tablet.to_dict())
            assert rebuilt == tablet
            report = scan_tablet_hygiene(tablet)
            assert report.clean is True, f"Curated pack {pack} had hygiene violations: {report.violations}"

    def test_strict_4096_byte_budget_rejection(self) -> None:
        with pytest.raises(TabletBudgetError):
            validate_tablet_budget(b"x" * MAX_TABLET_BYTES)
        with pytest.raises(TabletBudgetError):
            validate_tablet_budget(b"x" * (MAX_TABLET_BYTES + 1))

        with pytest.raises(TabletBudgetError):
            DomainPackTablet.create(
                domain_pack="general",
                title="Oversized Tablet",
                publisher_id="fractalpus-test",
                invariants=("a" * MAX_TABLET_BYTES,),
            )

        # Build a valid signed capsule, then inflate embedded tablet past budget
        tablet = get_curated_tablet("ml_cuda")
        keyring = _make_hmac_keyring()
        cap = sign_tablet_capsule(tablet, keyring, "test-hmac-1")
        raw = cap.to_dict()
        raw["tablet"]["invariants"] = ["b" * MAX_TABLET_BYTES]
        raw = _recompute_tablet_and_capsule_id(raw)
        vr = verify_tablet_capsule(raw, TabletTrustPolicy(trusted_key_ids=("test-hmac-1",)), keyring=keyring)
        assert vr.valid is False
        assert vr.status == "REJECTED"
        assert "tablet_budget_exceeded" in vr.reason or "invalid_tablet" in vr.reason

    def test_scrubber_patterns_placeholders_and_redaction(self) -> None:
        toks = _synthetic_tokens()
        dirty_payload: dict = {
            "win": _synthetic_win_user_path(),
            "unc": _synthetic_unc_path(),
            "mac": _synthetic_macos_user_path(),
            "lin": _synthetic_linux_home_path(),
            "rfc1918": _synthetic_rfc1918_ip(),
            "link_local": _synthetic_link_local_ip(),
            "pem": _synthetic_pem_header(),
            "cul": _synthetic_cul_capture_name(),
            "ops_cap": _synthetic_ops_captures_path(),
            "password": "not-a-real-password-value",
            "custom": "INTERNAL_CODENAME_XYZ",
        }
        dirty_payload.update(toks)

        report = scan_tablet_hygiene(dirty_payload, forbidden_patterns=("INTERNAL_CODENAME_XYZ",))
        assert report.clean is False
        codes = {v.code for v in report.violations}
        for expected_code in (
            "windows_local_path",
            "unc_local_path",
            "macos_user_path",
            "linux_home_path",
            "rfc1918_ip",
            "link_local_ip",
            "private_key_header",
            "github_token",
            "openai_style_key",
            "aws_access_key",
            "slack_token",
            "google_api_key",
            "huggingface_token",
            "gitlab_token",
            "hard_privacy_rail_capture_file",
            "hard_privacy_rail_captures_path",
            "sensitive_key_value",
            "forbidden_pattern",
        ):
            assert expected_code in codes, f"Expected violation code {expected_code!r}, got {sorted(codes)}"

        # Placeholder users must NOT be falsely flagged
        clean_placeholder = {
            "mac_placeholder": "/Us" + "ers/<user>/project",
            "lin_placeholder": "/ho" + "me/runner/work",
        }
        assert scan_tablet_hygiene(clean_placeholder).clean is True

        # fail_closed=True raises TabletHygieneError
        with pytest.raises(TabletHygieneError):
            scrub_tablet_payload(dirty_payload, forbidden_patterns=("INTERNAL_CODENAME_XYZ",), fail_closed=True)

        # fail_closed=False returns redacted payload that re-scans clean
        redacted, initial_report = scrub_tablet_payload(
            dirty_payload,
            forbidden_patterns=("INTERNAL_CODENAME_XYZ",),
            fail_closed=False,
        )
        assert initial_report.clean is False
        assert redacted["password"] == ""
        assert scan_tablet_hygiene(redacted, forbidden_patterns=("INTERNAL_CODENAME_XYZ",)).clean is True

    def test_scrubber_sensitive_key_redaction_rescan_clean(self) -> None:
        redacted, _report = scrub_tablet_payload({"password": "synthetic-pw-value"}, fail_closed=False)
        assert scan_tablet_hygiene(redacted).clean is True

    def test_hmac_and_ed25519_signing_and_proof_capsule_conversion(self) -> None:
        tablet = get_curated_tablet("video_ffmpeg_webgpu")

        hmac_kr = _make_hmac_keyring("hk-1")
        hmac_cap = sign_tablet_capsule(tablet, hmac_kr, "hk-1", signature_scheme="hmac-sha256")
        hmac_res = verify_tablet_capsule(
            hmac_cap,
            TabletTrustPolicy(trusted_key_ids=("hk-1",)),
            keyring=hmac_kr,
        )
        assert hmac_res.valid is True
        assert hmac_res.status == "ACCEPTED"
        assert hmac_res.signature_valid is True
        assert hmac_res.hygiene_clean is True

        ed_kr = _make_ed25519_keyring("ek-1")
        ed_cap = sign_tablet_capsule(tablet, ed_kr, "ek-1", signature_scheme="ed25519-envelope")
        ed_res = verify_tablet_capsule(
            ed_cap,
            TabletTrustPolicy(trusted_key_ids=("ek-1",)),
            keyring=ed_kr,
        )
        assert ed_res.valid is True
        assert ed_res.status == "ACCEPTED"
        assert ed_res.signature_valid is True
        assert ed_res.hygiene_clean is True

        pcc = to_proof_carrying_capsule(ed_cap)
        assert isinstance(pcc, ProofCarryingCapsule)
        assert pcc.capsule_id == ed_cap.capsule_id
        assert len(pcc.primitives) == 1
        assert pcc.primitives[0]["primitive_id"] == tablet.tablet_id

    def test_verify_fail_closed_rejections(self) -> None:
        tablet = get_curated_tablet("cad_3d")
        kr = _make_hmac_keyring("hk-main")
        cap = sign_tablet_capsule(tablet, kr, "hk-main")
        base_policy = TabletTrustPolicy(trusted_key_ids=("hk-main",))

        # Tampered payload -> capsule_id_mismatch
        tampered = cap.to_dict()
        tampered["publisher_id"] = "tampered-pub"
        res_tamper = verify_tablet_capsule(tampered, base_policy, keyring=kr)
        assert res_tamper.valid is False
        assert res_tamper.reason == "capsule_id_mismatch"

        # Invalid signature with recomputed capsule_id -> invalid_signature
        bad_sig = cap.to_dict()
        bad_sig["signature"]["sig_hex"] = "00" * 32
        res_bad_sig = verify_tablet_capsule(bad_sig, base_policy, keyring=kr)
        assert res_bad_sig.valid is False
        assert res_bad_sig.reason == "invalid_signature"

        # Untrusted key
        res_untrusted = verify_tablet_capsule(
            cap,
            TabletTrustPolicy(trusted_key_ids=("other-key",)),
            keyring=kr,
        )
        assert res_untrusted.valid is False
        assert res_untrusted.reason == "untrusted_key"

        # Revoked key
        res_revoked_key = verify_tablet_capsule(
            cap,
            TabletTrustPolicy(trusted_key_ids=("hk-main",), revoked_key_ids=("hk-main",)),
            keyring=kr,
        )
        assert res_revoked_key.valid is False
        assert res_revoked_key.reason == "key_revoked"

        # Revoked capsule
        res_revoked_cap = verify_tablet_capsule(
            cap,
            TabletTrustPolicy(trusted_key_ids=("hk-main",), revoked_capsule_ids=(cap.capsule_id,)),
            keyring=kr,
        )
        assert res_revoked_cap.valid is False
        assert res_revoked_cap.reason == "capsule_revoked"

        # Revoked tablet
        res_revoked_tab = verify_tablet_capsule(
            cap,
            TabletTrustPolicy(trusted_key_ids=("hk-main",), revoked_tablet_ids=(tablet.tablet_id,)),
            keyring=kr,
        )
        assert res_revoked_tab.valid is False
        assert res_revoked_tab.reason == "tablet_revoked"

        # Expired capsule
        res_expired = verify_tablet_capsule(
            cap,
            base_policy,
            keyring=kr,
            now_utc="2035-01-01T00:00:00Z",
        )
        assert res_expired.valid is False
        assert res_expired.reason == "capsule_expired"

        # Disallowed scheme
        res_scheme = verify_tablet_capsule(
            cap,
            TabletTrustPolicy(trusted_key_ids=("hk-main",), allowed_schemes=("ed25519-envelope",)),
            keyring=kr,
        )
        assert res_scheme.valid is False
        assert res_scheme.reason == "disallowed_signature_scheme"

        # Missing signature
        unsigned_raw = cap.to_dict()
        unsigned_raw["signature"] = None
        res_missing_sig = verify_tablet_capsule(unsigned_raw, base_policy, keyring=kr)
        assert res_missing_sig.valid is False
        assert res_missing_sig.reason == "missing_signature"

        # Missing keyring
        res_no_kr = verify_tablet_capsule(cap, base_policy, keyring=None)
        assert res_no_kr.valid is False
        assert res_no_kr.reason == "missing_keyring"

        # Leakage digest mismatch
        bad_leak = cap.to_dict()
        bad_leak["leakage_attestation_digest"] = "f" * 64
        resigned_bad_leak = _resign_raw_capsule(bad_leak, kr, "hk-main")
        res_leak = verify_tablet_capsule(resigned_bad_leak, base_policy, keyring=kr)
        assert res_leak.valid is False
        assert res_leak.reason == "leakage_digest_mismatch"

    def test_consent_gated_federation_bridge_and_ledger(self, tmp_path: Path) -> None:
        global_consent = tmp_path / "global_consent.json"
        fed_dir = tmp_path / "federation"
        kr = _make_hmac_keyring("hk-fed")
        policy = TabletTrustPolicy(trusted_key_ids=("hk-fed",))
        cap_ml = sign_tablet_capsule(get_curated_tablet("ml_cuda"), kr, "hk-fed")
        cap_game = sign_tablet_capsule(get_curated_tablet("game_engine"), kr, "hk-fed")

        # 1. Unasked -> BLOCKED, federation_dir untouched
        repo_unasked = tmp_path / "repo_unasked"
        repo_unasked.mkdir()
        ok, reason, rec = check_tablet_federation_consent(repo_unasked, global_consent_path=global_consent)
        assert ok is False
        assert rec.consent_state == "unasked"
        exp_blocked = export_signed_tablet(
            repo_unasked,
            cap_ml,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            provenance="synthetic_test",
        )
        assert exp_blocked.status == "BLOCKED"
        assert not fed_dir.exists()

        # 2. Declined -> BLOCKED, federation_dir untouched
        repo_declined = tmp_path / "repo_declined"
        repo_declined.mkdir()
        record_consent_decision(
            repo_declined,
            consent_state="declined",
            global_consent_path=global_consent,
            persist_global=False,
        )
        imp_blocked = import_signed_tablets(
            repo_declined,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            provenance="synthetic_test",
        )
        assert imp_blocked.status == "BLOCKED"
        assert not fed_dir.exists()

        # 3. Airgap override -> BLOCKED, federation_dir untouched
        repo_airgap = tmp_path / "repo_airgap"
        (repo_airgap / ".ops").mkdir(parents=True)
        record_consent_decision(
            repo_airgap,
            consent_state="granted",
            scope="all_local_repos",
            global_consent_path=global_consent,
            persist_global=False,
        )
        cfg_path = repo_airgap / ".ops" / "fractalpus.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_data["privacy"] = {"airgap_mode": True}
        cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
        exp_airgap = export_signed_tablet(
            repo_airgap,
            cap_ml,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            provenance="synthetic_test",
        )
        assert exp_airgap.status == "BLOCKED"
        assert exp_airgap.reason == "airgap_blocked"
        assert not fed_dir.exists()

        # 4. selected_peer_repos blocks non-allowlisted peer and allows allowlisted peer
        repo_peer = tmp_path / "repo_peer"
        repo_peer.mkdir()
        record_consent_decision(
            repo_peer,
            consent_state="granted",
            scope="selected_peer_repos",
            allowed_peer_repos=("peer-alpha",),
            global_consent_path=global_consent,
            persist_global=False,
        )
        exp_wrong_peer = export_signed_tablet(
            repo_peer,
            cap_ml,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            target_peer_repo="peer-beta",
            provenance="synthetic_test",
        )
        assert exp_wrong_peer.status == "BLOCKED"
        assert exp_wrong_peer.reason == "peer_not_allowlisted"
        assert not fed_dir.exists()

        exp_ok_ml = export_signed_tablet(
            repo_peer,
            cap_ml,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            target_peer_repo="peer-alpha",
            provenance="synthetic_test",
        )
        assert exp_ok_ml.status == "EXPORTED"
        assert exp_ok_ml.export_path is not None

        # 5. all_local_repos export + drop tampered file + import with domain filter + ledger check
        repo_all = tmp_path / "repo_all"
        repo_all.mkdir()
        record_consent_decision(
            repo_all,
            consent_state="granted",
            scope="all_local_repos",
            global_consent_path=global_consent,
            persist_global=False,
        )
        exp_ok_game = export_signed_tablet(
            repo_all,
            cap_game,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            provenance="live_execution",
        )
        assert exp_ok_game.status == "EXPORTED"

        # Drop a tampered JSON capsule into domain_pack_tablets/
        bad_drop = fed_dir / DEFAULT_TABLETS_SUBDIR / "tampered.json"
        bad_obj = cap_ml.to_dict()
        bad_obj["publisher_id"] = "rogue-publisher"
        bad_drop.write_text(json.dumps(bad_obj), encoding="utf-8")

        imp_all = import_signed_tablets(
            repo_all,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            provenance="live_execution",
        )
        assert imp_all.status == "IMPORTED"
        assert len(imp_all.tablets) == 2
        assert len(imp_all.rejected) == 1

        imp_filtered = import_signed_tablets(
            repo_peer,
            trust_policy=policy,
            keyring=kr,
            federation_dir=fed_dir,
            global_consent_path=global_consent,
            source_peer_repo="peer-alpha",
            domain_pack="ml_cuda",
            provenance="synthetic_test",
        )
        assert imp_filtered.status == "IMPORTED"
        assert len(imp_filtered.tablets) == 1
        assert imp_filtered.tablets[0]["domain_pack"] == "ml_cuda"

        peer_events = _read_ledger_events(repo_peer)
        _assert_linked_ledger_pair(peer_events, TABLET_EXPORT_CAPABILITY_ID, "synthetic_test")
        _assert_linked_ledger_pair(peer_events, TABLET_IMPORT_CAPABILITY_ID, "synthetic_test")

        all_events = _read_ledger_events(repo_all)
        _assert_linked_ledger_pair(all_events, TABLET_EXPORT_CAPABILITY_ID, "live_execution")
        _assert_linked_ledger_pair(all_events, TABLET_IMPORT_CAPABILITY_ID, "live_execution")

    def test_cli_entrypoints_and_subprocess(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        secret_env = "MG13_TEST_TABLET_HMAC_SECRET"
        monkeypatch.setenv(secret_env, "mg13-cli-test-secret-value")

        rc_packs = tablets_cli.main(["packs", "--json"])
        assert rc_packs == 0
        packs_data = json.loads(capsys.readouterr().out)
        assert packs_data["ok"] is True
        assert packs_data["count"] == 4

        unsigned_out = tmp_path / "unsigned_tablet.json"
        rc_build_u = tablets_cli.main(["build", "--domain", "cad_3d", "--out", str(unsigned_out), "--json"])
        assert rc_build_u == 0
        build_u = json.loads(capsys.readouterr().out)
        assert build_u["ok"] is True
        assert build_u["kind"] == "tablet"

        signed_out = tmp_path / "signed_capsule.json"
        rc_build_s = tablets_cli.main(
            [
                "build",
                "--domain",
                "game_engine",
                "--key-id",
                "cli-k1",
                "--hmac-secret-env",
                secret_env,
                "--out",
                str(signed_out),
                "--json",
            ]
        )
        assert rc_build_s == 0
        build_s = json.loads(capsys.readouterr().out)
        assert build_s["ok"] is True
        assert build_s["kind"] == "signed_capsule"

        rc_verify = tablets_cli.main(
            [
                "verify",
                "--input",
                str(signed_out),
                "--key-id",
                "cli-k1",
                "--hmac-secret-env",
                secret_env,
                "--trusted-key-id",
                "cli-k1",
                "--json",
            ]
        )
        assert rc_verify == 0
        verify_data = json.loads(capsys.readouterr().out)
        assert verify_data["valid"] is True

        repo = tmp_path / "cli_repo"
        repo.mkdir()
        fed_dir = tmp_path / "cli_fed"
        global_consent = tmp_path / "cli_global_consent.json"

        # Import blocked (exit 2) before consent
        rc_imp_blocked = tablets_cli.main(
            [
                "import",
                "--repo",
                str(repo),
                "--federation-dir",
                str(fed_dir),
                "--global-consent",
                str(global_consent),
                "--key-id",
                "cli-k1",
                "--hmac-secret-env",
                secret_env,
                "--trusted-key-id",
                "cli-k1",
                "--no-ledger",
                "--json",
            ]
        )
        assert rc_imp_blocked == 2
        assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED"

        # Grant consent, export (exit 0), import (exit 0)
        record_consent_decision(
            repo,
            consent_state="granted",
            scope="all_local_repos",
            global_consent_path=global_consent,
            persist_global=False,
        )
        rc_export = tablets_cli.main(
            [
                "export",
                "--repo",
                str(repo),
                "--input",
                str(signed_out),
                "--federation-dir",
                str(fed_dir),
                "--global-consent",
                str(global_consent),
                "--key-id",
                "cli-k1",
                "--hmac-secret-env",
                secret_env,
                "--trusted-key-id",
                "cli-k1",
                "--provenance",
                "synthetic_test",
                "--json",
            ]
        )
        assert rc_export == 0
        assert json.loads(capsys.readouterr().out)["status"] == "EXPORTED"

        rc_imp_ok = tablets_cli.main(
            [
                "import",
                "--repo",
                str(repo),
                "--federation-dir",
                str(fed_dir),
                "--global-consent",
                str(global_consent),
                "--key-id",
                "cli-k1",
                "--hmac-secret-env",
                secret_env,
                "--trusted-key-id",
                "cli-k1",
                "--provenance",
                "synthetic_test",
                "--json",
            ]
        )
        assert rc_imp_ok == 0
        imp_data = json.loads(capsys.readouterr().out)
        assert imp_data["status"] == "IMPORTED"
        assert len(imp_data["tablets"]) == 1

        repo_root = str(Path(__file__).resolve().parent.parent)
        sub_env = os.environ.copy()
        existing_pp = sub_env.get("PYTHONPATH", "")
        sub_env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pp}" if existing_pp else repo_root
        proc = subprocess.run(
            [sys.executable, "-m", "fractalpus.tablets_federated", "packs", "--json"],
            cwd=repo_root,
            env=sub_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        sub_packs = json.loads(proc.stdout)
        assert sub_packs["ok"] is True
        assert sub_packs["count"] == 4
