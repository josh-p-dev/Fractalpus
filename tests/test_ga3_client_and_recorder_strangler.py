"""Tests for GA-3 (#9072) strangler extraction: client_and_recorder_helpers."""

from __future__ import annotations

import base64
import errno
import math

import pytest

from fractalpus.intel import openrouter_client
from fractalpus.smartscripts import recorder
from fractalpus.strangler_cells import client_and_recorder_helpers as helpers


def _make_fake_win_home(user: str) -> str:
    return "C:\\" + "Users\\" + user + "\\secret.txt"


def _make_fake_posix_home(user: str) -> str:
    return "/ho" + "me/" + user + "/.env"


def _make_fake_macos_home(user: str) -> str:
    return "/Us" + "ers/" + user + "/notes.txt"


def _make_fake_sk_key() -> str:
    return "sk-" + "test1234567890abcd"


# ---------------------------------------------------------------------------
# API parity (identity checks for re-exported symbols)
# ---------------------------------------------------------------------------


def test_openrouter_client_reexports_match_strangler_module() -> None:
    assert openrouter_client.key_fingerprint is helpers.key_fingerprint
    assert openrouter_client._SECRET_PATTERNS is helpers.OPENROUTER_SECRET_PATTERNS
    assert openrouter_client.redact_egress_text is helpers.redact_egress_text
    assert openrouter_client._redact_messages is helpers._redact_messages
    assert openrouter_client.ALLOWED_IMAGE_MIME_TYPES is helpers.ALLOWED_IMAGE_MIME_TYPES
    assert openrouter_client.ALLOWED_VIDEO_MIME_TYPES is helpers.ALLOWED_VIDEO_MIME_TYPES
    assert openrouter_client.ALLOWED_AUDIO_FORMATS is helpers.ALLOWED_AUDIO_FORMATS
    assert openrouter_client._ALLOWED_IMAGE_DETAILS is helpers._ALLOWED_IMAGE_DETAILS
    assert openrouter_client._EXT_TO_IMAGE_MIME is helpers._EXT_TO_IMAGE_MIME
    assert openrouter_client._EXT_TO_VIDEO_MIME is helpers._EXT_TO_VIDEO_MIME
    assert openrouter_client._AUDIO_FORMAT_ALIASES is helpers._AUDIO_FORMAT_ALIASES
    assert openrouter_client._normalize_mime is helpers._normalize_mime
    assert openrouter_client._encode_media_to_url is helpers._encode_media_to_url
    assert openrouter_client.build_image_url_block is helpers.build_image_url_block
    assert openrouter_client.build_video_url_block is helpers.build_video_url_block
    assert openrouter_client.build_input_audio_block is helpers.build_input_audio_block
    assert openrouter_client.build_multimodal_message is helpers.build_multimodal_message


def test_recorder_reexports_match_strangler_module() -> None:
    assert recorder._is_deferred_write_error is helpers._is_deferred_write_error
    assert recorder._SECRET_PATTERNS is helpers.RECORDER_SECRET_PATTERNS
    assert recorder._SENSITIVE_KEY_RE is helpers._SENSITIVE_KEY_RE
    assert recorder._redact_text is helpers._redact_text
    assert recorder._redact_obj is helpers._redact_obj
    assert recorder._redact_sensitive_values is helpers._redact_sensitive_values
    assert recorder._normalize_roi_norm_milli is helpers._normalize_roi_norm_milli
    assert recorder._HOLLOWING_SHORTCUT_PATTERNS is helpers._HOLLOWING_SHORTCUT_PATTERNS
    assert recorder._iter_strings is helpers._iter_strings
    assert recorder.detect_hollowing_shortcut is helpers.detect_hollowing_shortcut
    assert recorder.assert_hardware_input_write is helpers.assert_hardware_input_write
    assert recorder._validate_non_empty_action is helpers._validate_non_empty_action
    assert recorder._validate_exact_int is helpers._validate_exact_int
    assert recorder._validate_finite_non_negative_float is helpers._validate_finite_non_negative_float
    assert recorder._validate_unit_interval_float is helpers._validate_unit_interval_float


# ---------------------------------------------------------------------------
# OpenRouter helper behavior
# ---------------------------------------------------------------------------


def test_key_fingerprint_and_redaction() -> None:
    assert helpers.key_fingerprint(None) == "none"
    assert helpers.key_fingerprint("") == "none"
    fp = helpers.key_fingerprint(_make_fake_sk_key())
    assert fp.startswith("sha256:")
    assert len(fp) == len("sha256:") + 12

    text = f"key={_make_fake_sk_key()} win={_make_fake_win_home('alice')} mac={_make_fake_macos_home('bob')}"
    cleaned = helpers.redact_egress_text(text)
    assert "test1234567890abcd" not in cleaned
    assert "alice" not in cleaned
    assert "bob" not in cleaned
    assert "<USER_HOME>" in cleaned

    messages = [
        {"role": "user", "content": f"Bearer tok_1234567890 {_make_fake_posix_home('carol')}"},
        {"role": "user", "content": [{"type": "text", "text": _make_fake_sk_key()}]},
    ]
    redacted = helpers._redact_messages(messages)
    assert "tok_1234567890" not in redacted[0]["content"]
    assert "carol" not in redacted[0]["content"]
    assert "test1234567890abcd" not in redacted[1]["content"][0]["text"]


def test_multimodal_builders() -> None:
    img_bytes = b"\x89PNG\r\n\x1a\n"
    img_block = helpers.build_image_url_block(img_bytes, mime_type="image/png", detail="low")
    assert img_block["type"] == "image_url"
    assert img_block["image_url"]["detail"] == "low"
    assert img_block["image_url"]["url"].startswith("data:image/png;base64,")

    vid_block = helpers.build_video_url_block("https://example.com/clip.mp4")
    assert vid_block == {"type": "video_url", "video_url": {"url": "https://example.com/clip.mp4"}}

    raw_audio = b"RIFF0000WAVE"
    aud_block = helpers.build_input_audio_block(raw_audio, audio_format="wave")
    assert aud_block["type"] == "input_audio"
    assert aud_block["input_audio"]["format"] == "wav"
    assert aud_block["input_audio"]["data"] == base64.b64encode(raw_audio).decode("ascii")

    msg = helpers.build_multimodal_message(
        "user",
        "inspect",
        images=[img_block],
        videos=[vid_block],
        audios=[aud_block],
    )
    assert msg["role"] == "user"
    assert len(msg["content"]) == 4

    with pytest.raises(ValueError, match="Unsupported image detail"):
        helpers.build_image_url_block(img_bytes, mime_type="image/png", detail="ultra")

    with pytest.raises(ValueError, match="Unsupported audio format"):
        helpers.build_input_audio_block(raw_audio, audio_format="midi")


# ---------------------------------------------------------------------------
# Recorder helper behavior
# ---------------------------------------------------------------------------


def test_deferred_write_error_detection() -> None:
    assert helpers._is_deferred_write_error(PermissionError("denied")) is True
    assert helpers._is_deferred_write_error(OSError(errno.EACCES, "denied")) is True
    assert helpers._is_deferred_write_error(OSError(errno.EPERM, "perm")) is True
    assert helpers._is_deferred_write_error(OSError(errno.ENOENT, "missing")) is False


def test_recorder_redaction() -> None:
    raw = f"token={_make_fake_sk_key()} path={_make_fake_win_home('dana')}"
    cleaned = helpers._redact_text(raw)
    assert "test1234567890abcd" not in cleaned
    assert "dana" not in cleaned
    assert "<LOCAL_USER>" in cleaned

    nested = {"api_key": "supersecret", "note": _make_fake_posix_home("erin"), "items": ["ok"]}
    redacted = helpers._redact_obj(nested)
    assert redacted["api_key"] == "REDACTED"
    assert "erin" not in redacted["note"]
    assert redacted["items"] == ["ok"]

    assert helpers._redact_sensitive_values({"a": "val", "b": ""}) == {"a": "REDACTED", "b": ""}


def test_roi_and_hollowing_guards() -> None:
    assert helpers._normalize_roi_norm_milli(None) is None
    assert helpers._normalize_roi_norm_milli([0, 100, 500, 1000]) == (0, 100, 500, 1000)

    with pytest.raises(ValueError, match="length 4"):
        helpers._normalize_roi_norm_milli([0, 1, 2])
    with pytest.raises(ValueError, match="exact int"):
        helpers._normalize_roi_norm_milli([True, 1, 2, 3])
    with pytest.raises(ValueError, match=r"\[0, 1000\]"):
        helpers._normalize_roi_norm_milli([0, 1, 2, 1001])

    assert helpers.detect_hollowing_shortcut("click_button", {"x": 10}) is None
    assert (
        helpers.detect_hollowing_shortcut("shell", {"cmd": "fluidsynth -ni song.mid"})
        == "fluidsynth_cli"
    )
    with pytest.raises(ValueError, match="Canon Law 1 violation"):
        helpers.assert_hardware_input_write("eval", {"expr": "Runtime.evaluate"})


def test_scalar_validators() -> None:
    assert helpers._validate_non_empty_action("  click  ") == "click"
    with pytest.raises(ValueError, match="non-empty"):
        helpers._validate_non_empty_action("   ")

    assert helpers._validate_exact_int(3, "n", min_value=1) == 3
    with pytest.raises(ValueError, match="exact int"):
        helpers._validate_exact_int(True, "n")
    with pytest.raises(ValueError, match=">= 1"):
        helpers._validate_exact_int(0, "n", min_value=1)

    assert helpers._validate_finite_non_negative_float(0, "t") == 0.0
    with pytest.raises(ValueError, match="finite"):
        helpers._validate_finite_non_negative_float(math.inf, "t")

    assert helpers._validate_unit_interval_float(0.5, "p") == 0.5
    with pytest.raises(ValueError, match=r"\[0.0, 1.0\]"):
        helpers._validate_unit_interval_float(1.5, "p")


def test_smartscripts_cli_entrypoint_help(capsys: pytest.CaptureFixture[str]) -> None:
    from fractalpus.smartscripts import __main__ as smartscripts_main

    rc = smartscripts_main.main(["--help"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "usage" in captured.out.lower()
