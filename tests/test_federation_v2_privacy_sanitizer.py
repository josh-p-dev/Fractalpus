"""Behavioral tests for federation_v2 Bucket-A privacy sanitizer & compounding hub.

All synthetic paths, usernames, tokens, and credential fixtures are constructed
via string concatenation so Bucket-A hygiene scanners report zero hits.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.federation_v2.cross_repo_compounding_hub import (
    CrossRepoCompoundingHub,
    sanitize_and_redact_payload,
)
from fractalpus.federation_v2.sanitizer import (
    assert_bucket_a_clean,
    sanitize_item,
    verify_serialized_bytes_clean,
)
from fractalpus.federation_v2.types import BucketAViolationError


def _win_user_path(backslash: bool = True) -> str:
    sep = "\\" if backslash else "/"
    return "C:" + sep + "Users" + sep + "alice" + sep + "repo" + sep + "file.py"


def _macos_user_path() -> str:
    return "/" + "Users" + "/" + "bob" + "/" + "workspace" + "/" + "notes.md"


def _linux_home_path() -> str:
    return "/" + "home" + "/" + "charlie" + "/" + "projects" + "/" + "app.py"


def _linux_root_path() -> str:
    return "/" + "root" + "/" + ".config" + "/" + "tool.toml"


def _fake_sk_key() -> str:
    return "s" + "k-" + "0123456789abcdef0123456789"


def _fake_gh_token() -> str:
    return "gh" + "p_" + "0123456789abcdef0123456789"


def _fake_bearer() -> str:
    return "Bea" + "rer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"


def _fake_pem_header() -> str:
    return "-" * 5 + "BEG" + "IN " + "RSA " + "PRIV" + "ATE KEY" + "-" * 5


def test_clean_payload_passes_untouched() -> None:
    payload = {
        "name": "fast-verify-pattern",
        "summary": "Run targeted pytest and ruff before pushing.",
        "steps": ("ruff check src", "pytest -q tests"),
        "nested": {"tags": ["ci", "quality"], "ratio": 0.95},
    }
    report = sanitize_item(payload)
    assert report.passed is True
    assert report.violations == ()
    cleaned, counts = sanitize_and_redact_payload(payload, redact=True)
    assert cleaned["name"] == payload["name"]
    assert cleaned["steps"] == list(payload["steps"])
    assert counts == {}


@pytest.mark.parametrize(
    ("label", "value", "expected_code"),
    [
        ("windows_backslash", _win_user_path(backslash=True), "windows_path"),
        ("windows_slash", _win_user_path(backslash=False), "windows_path"),
        ("macos_home", _macos_user_path(), "posix_path"),
        ("linux_home", _linux_home_path(), "posix_path"),
        ("linux_root", _linux_root_path(), "posix_path"),
        ("linux_root_bare", "/" + "root", "posix_path"),
        ("sk_key", _fake_sk_key(), "secret_sk_token"),
        ("gh_token", _fake_gh_token(), "secret_github_token"),
        ("bearer", _fake_bearer(), "secret_bearer_token"),
        ("pem_key", _fake_pem_header(), "secret_private_key"),
        ("inline_password", "pass" + "word=" + "supersecretvalue", "secret_inline_assignment"),
        ("inline_refresh", "refresh_" + "token: " + "abcd1234efgh5678", "secret_inline_assignment"),
    ],
)
def test_sanitizer_rejects_paths_and_credentials(label: str, value: str, expected_code: str) -> None:
    nested = {"outer": [{"tuple_wrap": (value,)}]}
    report = sanitize_item(nested)
    assert report.passed is False, f"expected violation for {label}"
    codes = {v.code for v in report.violations}
    assert expected_code in codes, f"missing {expected_code} for {label}; got {codes}"
    with pytest.raises(BucketAViolationError):
        assert_bucket_a_clean(nested, stage="export_test")


def test_sanitizer_catches_leaks_in_dict_keys() -> None:
    leak_key_path = _linux_root_path()
    leak_key_token = _fake_gh_token()
    payload = {
        leak_key_path: "ok_value",
        "nested": {leak_key_token: "another_ok_value"},
    }
    report = sanitize_item(payload)
    assert report.passed is False
    codes = {v.code for v in report.violations}
    assert "posix_path" in codes
    assert "secret_github_token" in codes

    cleaned, counts = sanitize_and_redact_payload(payload, redact=True)
    rendered = str(cleaned)
    assert leak_key_path not in rendered
    assert leak_key_token not in rendered
    assert counts.get("local_paths", 0) >= 1
    assert counts.get("secrets", 0) >= 1


def test_verify_serialized_bytes_clean_rejects_leaks() -> None:
    raw = f'{{"path": "{_linux_root_path()}"}}'.encode()
    report = verify_serialized_bytes_clean(raw)
    assert report.passed is False
    assert any(v.code == "posix_path" for v in report.violations)


def test_hub_publish_pack_redacts_root_and_inline_tokens(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    hub = CrossRepoCompoundingHub(hub_dir)

    root_path = _linux_root_path()
    refresh_assign = "refresh_" + "token=" + "secretrefresh12345"
    bearer_assign = "bearer_" + "token=" + "secretbearer12345"
    receipt = hub.publish_pack(
        repo_a,
        {
            "kind": "scar",
            "name": "privacy-airlock-test-scar",
            "summary": f"Failed under {root_path}",
            "payload": {
                "details": f"{refresh_assign} and {bearer_assign}",
                "paths": (_macos_user_path(), _linux_home_path(), _win_user_path(False)),
            },
            "tags": ["privacy"],
        },
        redact=True,
    )
    assert receipt.ok is True
    assert receipt.redaction_summary.get("local_paths", 0) >= 4
    assert receipt.redaction_summary.get("secrets", 0) >= 2

    stored_text = Path(receipt.hub_path).read_text(encoding="utf-8")
    assert root_path not in stored_text
    assert "secretrefresh12345" not in stored_text
    assert "secretbearer12345" not in stored_text


def test_hub_publish_pack_strict_mode_fails_closed(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    hub = CrossRepoCompoundingHub(hub_dir)

    with pytest.raises(BucketAViolationError):
        hub.publish_pack(
            repo_a,
            {
                "kind": "heuristic",
                "name": "strict-leak-pack",
                "summary": "contains root path",
                "payload": {"hint": _linux_root_path()},
            },
            redact=False,
        )
