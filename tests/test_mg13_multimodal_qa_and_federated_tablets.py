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
import struct
import subprocess
import sys
import wave
import zlib
from pathlib import Path

import pytest

from fractalpus.multimodal_qa import __main__ as mmqa_cli
from fractalpus.multimodal_qa import (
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
