"""P0 tests for canonical verbatim repo-name SmartScript share consent gate."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.federation.consent import check_repo_consent, require_explicit_consent
from fractalpus.security.smartscript_share_consent import (
    SmartScriptShareConsentError,
    build_required_consent_phrase,
    detect_bucket_a_leaks,
    require_verbatim_smartscript_share_consent,
    verify_verbatim_smartscript_share_consent,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_SHA = hashlib.sha256(b"clean-smartscript-pack").hexdigest()
SRC = "my-source-repo"
DST = "example-org/Smartscript-Depot"


def _valid_receipt(**overrides: object) -> dict[str, object]:
    receipt: dict[str, object] = {
        "typed_phrase": build_required_consent_phrase(SRC, DST),
        "source_repo_name": SRC,
        "target_repo": DST,
        "pack_sha256": SAMPLE_SHA,
        "preview_shown": True,
        "bucket_a_redacted": True,
    }
    receipt.update(overrides)
    return receipt


def test_valid_receipt_passes() -> None:
    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=SAMPLE_SHA,
        payload={"name": "lint-pack", "notes": "clean"},
    )
    assert ok is True
    assert reason == "ok"
    require_verbatim_smartscript_share_consent(
        _valid_receipt(),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=SAMPLE_SHA,
    )


def test_missing_receipt_fails_closed() -> None:
    ok, reason = verify_verbatim_smartscript_share_consent(
        None,
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=SAMPLE_SHA,
    )
    assert ok is False
    assert reason == "missing_consent_receipt"
    with pytest.raises(SmartScriptShareConsentError):
        require_verbatim_smartscript_share_consent(
            None,
            source_repo_name=SRC,
            target_repo=DST,
            pack_sha256=SAMPLE_SHA,
        )


def test_boolean_only_opt_in_rejected() -> None:
    ok, reason = verify_verbatim_smartscript_share_consent(
        {"federation_opt_in": True, "enabled": True},
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=SAMPLE_SHA,
    )
    assert ok is False
    assert reason == "boolean_opt_in_rejected"


def test_wrong_source_or_target_repo_rejected() -> None:
    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(source_repo_name="other-repo"),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=SAMPLE_SHA,
    )
    assert ok is False
    assert reason == "source_repo_mismatch"

    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(target_repo="other-org/hub"),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=SAMPLE_SHA,
    )
    assert ok is False
    assert reason == "target_repo_mismatch"


def test_mismatched_pack_sha256_rejected() -> None:
    other_sha = hashlib.sha256(b"different-pack").hexdigest()
    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(pack_sha256=other_sha),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=SAMPLE_SHA,
    )
    assert ok is False
    assert reason == "pack_sha256_mismatch"


def test_preview_and_redaction_must_be_strict_true() -> None:
    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(preview_shown=False),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=SAMPLE_SHA,
    )
    assert ok is False
    assert reason == "preview_not_shown"

    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(bucket_a_redacted=False),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=SAMPLE_SHA,
    )
    assert ok is False
    assert reason == "bucket_a_not_redacted"


def test_detect_bucket_a_leaks_synthetic() -> None:
    win_path = "C:" + "\\Users\\" + "alice" + "\\project"
    mac_path = "/Users/" + "alice" + "/project"
    lin_path = "/home/" + "alice" + "/project"
    fake_tok = "ghp_" + ("A" * 24)

    leaks = detect_bucket_a_leaks({"a": win_path, "b": mac_path, "c": lin_path, "d": fake_tok})
    assert "windows_home_path" in leaks
    assert "macos_home_path" in leaks
    assert "linux_home_path" in leaks
    assert "github_token" in leaks

    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=SAMPLE_SHA,
        payload={"leak": win_path},
    )
    assert ok is False
    assert reason.startswith("bucket_a_leak_detected:")


def test_private_repo_provenance_rejected_without_consent() -> None:
    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=SAMPLE_SHA,
        source_is_private=True,
    )
    assert ok is False
    assert reason == "unconsented_private_repo_provenance"

    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(private_provenance_consented=True),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=SAMPLE_SHA,
        source_is_private=True,
    )
    assert ok is True
    assert reason == "ok"


@pytest.mark.parametrize("flag", ["--yes", "--force", "--auto-approve"])
def test_bypass_flags_rejected(flag: str) -> None:
    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=SAMPLE_SHA,
        bypass_flags=[flag],
    )
    assert ok is False
    assert reason == "bypass_flag_rejected"


def test_bypass_env_var_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_AUTO_APPROVE_SHARE", "1")
    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=SAMPLE_SHA,
    )
    assert ok is False
    assert reason.startswith("bypass_env_rejected:")


def test_federation_consent_module_requires_verbatim_receipt(tmp_path: Path) -> None:
    allowed, reason = check_repo_consent(
        tmp_path,
        operation="smartscript_share",
        peer_repo=DST,
        source_repo_name=SRC,
        pack_sha256=SAMPLE_SHA,
    )
    assert allowed is False
    assert reason == "missing_consent_receipt"
    with pytest.raises(SmartScriptShareConsentError):
        require_explicit_consent(
            tmp_path,
            operation="smartscript_share",
            peer_repo=DST,
            source_repo_name=SRC,
            pack_sha256=SAMPLE_SHA,
        )


def test_ci_s0_guard_passes() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "scripts/smartscript_share_consent_gate.py")],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
