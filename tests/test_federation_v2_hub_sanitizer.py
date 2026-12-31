"""Real behavioral tests for Federation v2 Compounding Hub & Bucket-A Sanitizer (#6068)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.federation_v2.cross_repo_compounding_hub import (
    CrossRepoCompoundingHub,
    sanitize_and_redact_payload,
)
from fractalpus.federation_v2.hub import compute_content_hash
from fractalpus.federation_v2.sanitizer import sanitize_item
from fractalpus.federation_v2.types import BucketAViolationError
from fractalpus.security.smartscript_share_consent import build_required_consent_phrase


def _make_fake_secret() -> str:
    return "s" + "k-" + "syntheticTestSecretValue1234567890"


def _make_fake_win_path() -> str:
    return "C:\\" + "Users\\" + "synthetic_user\\project"


def _make_fake_posix_path() -> str:
    return "/ho" + "me/" + "synthetic_user/project"


def _valid_consent_receipt(
    source_repo: str,
    target_repo: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    return {
        "source_repo_name": source_repo,
        "target_repo": target_repo,
        "pack_sha256": compute_content_hash(payload),
        "typed_phrase": build_required_consent_phrase(source_repo, target_repo),
        "preview_shown": True,
        "bucket_a_redacted": True,
    }


def test_sanitizer_rejects_secrets_paths_and_sensitive_keys_without_echoing_values() -> None:
    secret = _make_fake_secret()
    win_path = _make_fake_win_path()
    posix_path = _make_fake_posix_path()

    report = sanitize_item(
        {
            "note": f"leaked {secret} at {win_path} and {posix_path}",
            "api_key": "synthetic_api_key_value_999",
        }
    )
    assert not report.passed
    codes = {v.code for v in report.violations}
    assert "secret_sk_token" in codes
    assert "windows_path" in codes
    assert "posix_path" in codes
    assert "sensitive_key_value" in codes

    joined_details = " ".join(v.detail for v in report.violations)
    assert secret not in joined_details
    assert win_path not in joined_details
    assert posix_path not in joined_details
    assert "synthetic_api_key_value_999" not in joined_details


def test_capture_artifact_paths_and_binary_blobs_are_hard_rejected() -> None:
    with pytest.raises(BucketAViolationError) as exc_path:
        sanitize_and_redact_payload({"artifact": ".ops/captures/screen.gh-capture.png"})
    assert "desktop_capture_rejected" in {v.code for v in exc_path.value.violations}

    png_header = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    with pytest.raises(BucketAViolationError) as exc_bin:
        sanitize_and_redact_payload({"blob": png_header})
    assert "desktop_capture_binary_rejected" in {v.code for v in exc_bin.value.violations}


def test_smartscript_publish_requires_valid_verbatim_consent_receipt(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    hub = CrossRepoCompoundingHub(hub_dir)

    pack_input = {
        "kind": "smartscript",
        "name": "verify-fast",
        "summary": "Fast lint and test.",
        "payload": {"steps": [{"id": "lint", "cmd": "ruff check src"}]},
        "tags": ["verify"],
    }

    # Missing receipt fails closed
    with pytest.raises(PermissionError):
        hub.publish_pack(repo_a, pack_input, source_repo_name="repo_a", target_repo="repo_b")

    # Mismatched repo fails closed
    bad_repo_receipt = _valid_consent_receipt("other_repo", "repo_b", pack_input["payload"])
    with pytest.raises(PermissionError):
        hub.publish_pack(
            repo_a,
            pack_input,
            consent_receipt=bad_repo_receipt,
            source_repo_name="repo_a",
            target_repo="repo_b",
        )

    # Mismatched pack_sha256 fails closed
    bad_sha_receipt = _valid_consent_receipt("repo_a", "repo_b", {"different": True})
    with pytest.raises(PermissionError):
        hub.publish_pack(
            repo_a,
            pack_input,
            consent_receipt=bad_sha_receipt,
            source_repo_name="repo_a",
            target_repo="repo_b",
        )

    # Bypass flags fail closed even if typed_phrase is present
    for bypass_key in ("yes", "force", "auto_approve", "federation_opt_in"):
        bypass_receipt = _valid_consent_receipt("repo_a", "repo_b", pack_input["payload"])
        bypass_receipt[bypass_key] = True
        with pytest.raises(PermissionError):
            hub.publish_pack(
                repo_a,
                pack_input,
                consent_receipt=bypass_receipt,
                source_repo_name="repo_a",
                target_repo="repo_b",
            )

    # Valid verbatim consent receipt succeeds
    good_receipt = _valid_consent_receipt("repo_a", "repo_b", pack_input["payload"])
    receipt = hub.publish_pack(
        repo_a,
        pack_input,
        consent_receipt=good_receipt,
        source_repo_name="repo_a",
        target_repo="repo_b",
    )
    assert receipt.ok
    assert receipt.kind == "smartscript"
