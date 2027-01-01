"""Behavioral tests for fail-closed Bucket-A egress redactor and firewall wiring."""

from __future__ import annotations

import json

from fractalpus.security.egress_redactor import (
    redact_egress_mapping,
    redact_egress_text,
    verify_egress_clean,
)
from fractalpus.security.prompt_injection_firewall import (
    inspect_and_sanitize,
    sanitize_external_text,
)


def _synth_secrets() -> dict[str, str]:
    """Construct synthetic secrets via concatenation to keep Bucket-A hygiene clean."""
    return {
        "openai": "sk-" + "projTestSecretKey1234567890",
        "google": "AIza" + "SyDummyKey0123456789abcdef",
        "ghp": "ghp_" + "0123456789abcdef0123456789abcdef",
        "github_pat": "github_pat_" + "11ABCDEFG0123456789",
        "aws": "AKIA" + "IOSFODNN7EXAMPLE",
        "slack": "xoxb-" + "1234567890-abcdef",
        "bearer": "Bearer " + "eyJhbGciOiJIUzI1NiJ9.payload.sig",
        "pem": (
            "-----BEGIN "
            + "RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END "
            + "RSA PRIVATE KEY-----"
        ),
    }


def _synth_paths() -> dict[str, str]:
    """Construct synthetic local paths via concatenation to keep Bucket-A hygiene clean."""
    win_drive = "C" + ":" + "\\"
    win_users = "U" + "sers"
    posix_home = "/" + "h" + "ome"
    mac_users = "/" + "U" + "sers"
    return {
        "windows": win_drive + win_users + "\\" + "alice\\repo\\secret.txt",
        "windows_fwd": "C" + ":" + "/" + win_users + "/" + "alice/repo/file.py",
        "posix": posix_home + "/" + "bob/.config/token.json",
        "macos": mac_users + "/" + "carol/Desktop/notes.md",
    }


def test_redact_egress_text_redacts_secrets_without_echoing() -> None:
    secrets = _synth_secrets()
    for name, secret in secrets.items():
        payload = f"before {secret} after"
        result = redact_egress_text(payload)
        assert not result.clean, f"Expected dirty result for {name}"
        assert not result.fail_closed_triggered
        assert secret not in result.redacted_text
        serialized = json.dumps(result.to_dict())
        assert secret not in serialized
        assert len(result.hits) >= 1


def test_redact_egress_text_redacts_local_paths() -> None:
    paths = _synth_paths()
    for name, path in paths.items():
        payload = f"opened {path} successfully"
        result = redact_egress_text(payload)
        assert not result.clean, f"Expected dirty result for {name}"
        assert path not in result.redacted_text
        assert "[REDACTED]" in result.redacted_text
        assert all(hit.category == "local_path" for hit in result.hits)
        assert path not in json.dumps(result.to_dict())


def test_verify_egress_clean_flags_dirty_and_passes_clean() -> None:
    clean_ok, clean_hits = verify_egress_clean("All systems nominal; status=200.")
    assert clean_ok is True
    assert clean_hits == []

    secret = _synth_secrets()["aws"]
    dirty_ok, dirty_hits = verify_egress_clean(f"key={secret}")
    assert dirty_ok is False
    assert len(dirty_hits) == 1
    assert dirty_hits[0].rule_id == "aws_access_key_id"


def test_redact_egress_mapping_recursive() -> None:
    secret = _synth_secrets()["ghp"]
    win_path = _synth_paths()["windows"]
    raw = {
        "ok": True,
        "count": 3,
        "ratio": 0.5,
        "empty": None,
        "nested": {
            "token": secret,
            win_path: "value",
            "items": ["safe", secret, (win_path, 42)],
        },
    }
    redacted = redact_egress_mapping(raw)
    assert redacted["ok"] is True
    assert redacted["count"] == 3
    assert redacted["ratio"] == 0.5
    assert redacted["empty"] is None
    assert secret not in json.dumps(redacted)
    assert win_path not in json.dumps(redacted)
    assert redacted["nested"]["items"][0] == "safe"
    assert isinstance(redacted["nested"]["items"][2], tuple)
    assert redacted["nested"]["items"][2][1] == 42


def test_fail_closed_on_none_empty_and_non_string_inputs() -> None:
    empty_res = redact_egress_text("")
    assert empty_res.clean is True
    assert empty_res.redacted_text == ""
    assert empty_res.fail_closed_triggered is False

    none_res = redact_egress_text(None)
    assert none_res.clean is True
    assert none_res.redacted_text == ""
    assert none_res.fail_closed_triggered is False

    for bad in (123, object(), {"secret": "val"}):
        res = redact_egress_text(bad)  # type: ignore[arg-type]
        assert res.clean is False
        assert res.redacted_text == ""
        assert res.fail_closed_triggered is True
        assert len(res.hits) == 1
        assert res.hits[0].category == "invalid_input"


def test_firewall_integration_sanitizes_egress_secrets_and_paths() -> None:
    aws_key = _synth_secrets()["aws"]
    posix_path = _synth_paths()["posix"]
    text = f"Check {posix_path} with {aws_key}"

    sanitized, detections, truncated = sanitize_external_text(text)
    assert truncated is False
    assert aws_key not in sanitized
    assert posix_path not in sanitized
    rule_ids = {d.rule_id for d in detections}
    assert "aws_access_key_id" in rule_ids
    assert "posix_home_path" in rule_ids

    full = inspect_and_sanitize(
        text,
        author_login="external-user",
        author_association="NONE",
    )
    assert full.is_sole_founder is False
    assert aws_key not in full.sanitized_text
    assert posix_path not in full.sanitized_text
    assert aws_key not in json.dumps(full.to_dict())
    assert posix_path not in json.dumps(full.to_dict())
