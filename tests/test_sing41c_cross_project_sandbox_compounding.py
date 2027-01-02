"""Behavioral tests for SING-41C cross-project SmartScript compounding replay gate.

Verifies fail-closed integration of sandbox_replay_verifier into
cross_project_compounding:
- Bucket-A sanitization airlock (no unsanitized local paths or secrets)
- Explicit verbatim human outbound consent enforcement
- Cross-OS CRLF vs LF sandbox replay determinism gate (ReplayVerdictReceipt.passed)
- Embedded replay provenance verification on zero-trust downstream import
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.cross_project_compounding import (
    REPLAY_PROVENANCE_SCHEMA,
    SMARTSCRIPT_V2_SCHEMA,
    TRANSFER_SCHEMA_VERSION,
    BundleIntegrityError,
    OutboundShareConsentError,
    SandboxReplayGateError,
    SanitizationLeakError,
    compute_normalized_sha256_digest,
    compute_sha256_digest,
    export_compounding_bundle,
    import_compounding_bundle,
    verify_bundle_integrity,
    verify_bundle_replay_provenance,
    verify_replay_verdict_receipt,
)
from fractalpus.smartscripts.sandbox_replay_verifier import (
    REASON_DETERMINISTIC,
    REASON_NON_DETERMINISTIC,
    ReplayVerdictReceipt,
    SandboxRunResult,
    normalize_line_endings_text,
    verify_sandbox_replay,
)


def _synthetic_win_path(*parts: str) -> str:
    drive = "C" + ":" + chr(92)
    return drive + chr(92).join(parts)


def _synthetic_posix_home(*parts: str) -> str:
    root = "/" + "home"
    return root + "/" + "/".join(parts)


def _synthetic_secret_token() -> str:
    return "s" + "k" + "-" + "proj" + "-" + "A1b2C3d4E5f6G7h8I9j0K1l2"


def _write_pack(repo: Path, pack: dict[str, Any]) -> Path:
    store = repo / ".ops" / "smartscripts"
    store.mkdir(parents=True, exist_ok=True)
    path = store / f"{pack['pack_id']}.json"
    path.write_text(json.dumps(pack, indent=2), encoding="utf-8")
    return path


def _make_pack(
    pack_id: str,
    *,
    message: str = "hello\nworld\n",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": SMARTSCRIPT_V2_SCHEMA,
        "pack_id": pack_id,
        "skill_id": f"skill.{pack_id}",
        "name": f"Pack {pack_id}",
        "version": "2.0.0",
        "status": "graduated",
        "graduated": True,
        "action": "echo",
        "message": message,
        "metadata": metadata if metadata is not None else {"origin": "sing41c"},
    }


def _make_consent_receipt(
    *,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
    preview_shown: bool = True,
    bucket_a_redacted: bool = True,
) -> dict[str, Any]:
    return {
        "source_repo_name": source_repo_name,
        "target_repo": target_repo,
        "pack_sha256": pack_sha256,
        "preview_shown": preview_shown,
        "bucket_a_redacted": bucket_a_redacted,
        "typed_phrase": (
            f"I CONSENT TO SHARE SMARTSCRIPTS FROM {source_repo_name} TO {target_repo}"
        ),
    }


def _run_crlf_lf_replay(tmp_path: Path, skill_id: str, *, drift: bool = False) -> ReplayVerdictReceipt:
    calls = 0

    def _runner(sandbox_dir: Path, profile: dict[str, Any]) -> SandboxRunResult:
        nonlocal calls
        calls += 1
        newline = str(profile.get("line_ending", "\n"))
        artifacts_dir = sandbox_dir / "artifacts"
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        body = f"line-a{newline}line-b{newline}"
        if drift and calls == 2:
            body = f"line-a{newline}line-DRIFTED{newline}"
        (artifacts_dir / "result.txt").write_bytes(body.encode("utf-8"))
        return SandboxRunResult(
            exit_code=0,
            stdout=f"ok{newline}done{newline}",
            artifacts_dir=artifacts_dir,
        )

    return verify_sandbox_replay(
        skill_id,
        _runner,
        baseline_profile={"name": "posix_lf", "line_ending": "\n"},
        replay_profile={"name": "win_crlf", "line_ending": "\r\n"},
        normalize_line_endings=True,
        work_root=tmp_path / f"replay-{skill_id}",
    )


def _compute_expected_manifest_sha(
    *,
    source_label: str,
    created_at: str,
    sanitized_pack: dict[str, Any],
    replay_receipt: ReplayVerdictReceipt,
    sanitization_counters: dict[str, int] | None = None,
) -> str:
    counters = sanitization_counters or {"secrets_redacted": 0, "paths_normalized": 0}
    pack_id = str(sanitized_pack["pack_id"])
    entry = {
        "pack_id": pack_id,
        "sha256": compute_sha256_digest(sanitized_pack),
        "sanitization": counters,
        "pack": sanitized_pack,
    }
    provenance = verify_replay_verdict_receipt(
        replay_receipt,
        packs=[sanitized_pack],
    )
    bundle_body = {
        "schema_version": TRANSFER_SCHEMA_VERSION,
        "created_at": created_at,
        "source_label": source_label,
        "pack_count": 1,
        "sanitization_summary": counters,
        "packs": [entry],
        "replay_provenance": provenance,
    }
    return compute_sha256_digest(bundle_body)


def test_cross_os_crlf_lf_normalized_digest_and_receipt_passed(tmp_path: Path) -> None:
    lf_pack = _make_pack("parity-pack", message="alpha\nbeta\n")
    crlf_pack = _make_pack("parity-pack", message="alpha\r\nbeta\r\n")

    assert normalize_line_endings_text(crlf_pack["message"]) == lf_pack["message"]
    assert compute_normalized_sha256_digest(lf_pack) == compute_normalized_sha256_digest(crlf_pack)

    passed_receipt = _run_crlf_lf_replay(tmp_path, "parity-pack", drift=False)
    assert passed_receipt.passed is True
    assert passed_receipt.deterministic is True
    assert passed_receipt.reason_code == REASON_DETERMINISTIC

    failed_receipt = _run_crlf_lf_replay(tmp_path, "drift-pack", drift=True)
    assert failed_receipt.passed is False
    assert failed_receipt.deterministic is False
    assert failed_receipt.reason_code == REASON_NON_DETERMINISTIC


def test_export_import_roundtrip_with_embedded_replay_provenance(
    tmp_path: Path,
) -> None:
    src_repo = tmp_path / "src-repo"
    tgt_repo = tmp_path / "tgt-repo"
    src_repo.mkdir()
    tgt_repo.mkdir()

    fixed_ts = "2027-01-02T00:00:00+00:00"

    pack = _make_pack("roundtrip-pack", message="step-1\nstep-2\n")
    _write_pack(src_repo, pack)

    replay_receipt = _run_crlf_lf_replay(tmp_path, "roundtrip-pack", drift=False)
    assert replay_receipt.passed is True

    expected_sha = _compute_expected_manifest_sha(
        source_label="src-repo",
        created_at=fixed_ts,
        sanitized_pack=pack,
        replay_receipt=replay_receipt,
    )
    consent_receipt = _make_consent_receipt(
        source_repo_name="src-repo",
        target_repo="tgt-repo",
        pack_sha256=expected_sha,
    )

    bundle_path = tmp_path / "bundle.json"
    exported = export_compounding_bundle(
        src_repo,
        output_path=bundle_path,
        source_label="src-repo",
        target_repo="tgt-repo",
        consent_receipt=consent_receipt,
        replay_receipt=replay_receipt,
        created_at=fixed_ts,
    )

    assert bundle_path.is_file()
    assert exported["manifest_sha256"] == expected_sha
    assert exported["replay_provenance"]["provenance_schema"] == REPLAY_PROVENANCE_SCHEMA
    assert exported["replay_provenance"]["passed"] is True
    assert exported["replay_provenance"]["baseline_sha384"] == exported["replay_provenance"]["replay_sha384"]
    assert len(exported["replay_provenance"]["replay_sha256"]) == 64

    # Real file-based zero-trust import verification.
    verdict = verify_bundle_integrity(
        bundle_path,
        check_sanitization=True,
        require_replay_provenance=True,
        strict=True,
    )
    assert verdict["ok"] is True
    assert verdict["replay_verified"] is True

    imported = import_compounding_bundle(
        bundle_path,
        tgt_repo,
        require_replay_provenance=True,
    )
    assert imported["ok"] is True
    assert imported["replay_verified"] is True
    assert imported["imported_pack_ids"] == ["roundtrip-pack"]
    assert (tgt_repo / ".ops" / "smartscripts" / "roundtrip-pack.json").is_file()


def test_export_fails_closed_on_missing_or_failed_replay_receipt(
    tmp_path: Path,
) -> None:
    src_repo = tmp_path / "src-repo"
    src_repo.mkdir()
    fixed_ts = "2027-01-02T00:00:00+00:00"

    pack = _make_pack("gated-pack")
    _write_pack(src_repo, pack)

    # 1. Failed ReplayVerdictReceipt always fails closed with zero disk output.
    failed_receipt = _run_crlf_lf_replay(tmp_path, "gated-pack-drift", drift=True)
    assert failed_receipt.passed is False
    out_failed = tmp_path / "should_not_exist_failed.json"
    with pytest.raises(SandboxReplayGateError):
        export_compounding_bundle(
            src_repo,
            output_path=out_failed,
            source_label="src-repo",
            target_repo="tgt-repo",
            replay_receipt=failed_receipt,
            created_at=fixed_ts,
        )
    assert not out_failed.exists()

    # 2. Valid consent + missing ReplayVerdictReceipt fails closed with zero disk output.
    entry = {
        "pack_id": "gated-pack",
        "sha256": compute_sha256_digest(pack),
        "sanitization": {"secrets_redacted": 0, "paths_normalized": 0},
        "pack": pack,
    }
    bundle_no_replay_sha = compute_sha256_digest(
        {
            "schema_version": TRANSFER_SCHEMA_VERSION,
            "created_at": fixed_ts,
            "source_label": "src-repo",
            "pack_count": 1,
            "sanitization_summary": {"secrets_redacted": 0, "paths_normalized": 0},
            "packs": [entry],
        }
    )
    consent = _make_consent_receipt(
        source_repo_name="src-repo",
        target_repo="tgt-repo",
        pack_sha256=bundle_no_replay_sha,
    )
    out_missing = tmp_path / "should_not_exist_missing.json"
    with pytest.raises(SandboxReplayGateError, match="missing_replay_verdict_receipt"):
        export_compounding_bundle(
            src_repo,
            output_path=out_missing,
            source_label="src-repo",
            target_repo="tgt-repo",
            consent_receipt=consent,
            replay_receipt=None,
            created_at=fixed_ts,
        )
    assert not out_missing.exists()


def test_export_fails_closed_on_missing_consent_and_bypass_flags(tmp_path: Path) -> None:
    src_repo = tmp_path / "src-repo"
    src_repo.mkdir()
    _write_pack(src_repo, _make_pack("consent-pack"))
    passed_receipt = _run_crlf_lf_replay(tmp_path, "consent-pack", drift=False)

    out_path = tmp_path / "no_consent.json"
    with pytest.raises(OutboundShareConsentError):
        export_compounding_bundle(
            src_repo,
            output_path=out_path,
            source_label="src-repo",
            target_repo="tgt-repo",
            replay_receipt=passed_receipt,
        )
    assert not out_path.exists()

    for flag in ("yes", "force", "auto_approve"):
        with pytest.raises(OutboundShareConsentError):
            export_compounding_bundle(
                src_repo,
                source_label="src-repo",
                target_repo="tgt-repo",
                replay_receipt=passed_receipt,
                **{flag: True},
            )


def test_export_and_import_reject_unsanitized_path_and_secret_leaks(tmp_path: Path) -> None:
    src_repo = tmp_path / "src-repo"
    tgt_repo = tmp_path / "tgt-repo"
    src_repo.mkdir()
    tgt_repo.mkdir()

    secret_val = _synthetic_secret_token()
    win_path = _synthetic_win_path("Users", "sample", "config.json")
    posix_path = _synthetic_posix_home("sample", "workspace", "notes.txt")

    # Crafted signed bundle containing unsanitized secret & machine-local paths.
    dirty_pack = _make_pack(
        "dirty-pack",
        message=f"leaked {win_path} and {posix_path}",
        metadata={"api_key": secret_val},
    )
    replay_receipt = _run_crlf_lf_replay(tmp_path, "dirty-pack", drift=False)
    provenance = verify_replay_verdict_receipt(replay_receipt, packs=[dirty_pack])
    crafted: dict[str, Any] = {
        "schema_version": TRANSFER_SCHEMA_VERSION,
        "created_at": "2027-01-02T00:00:00+00:00",
        "source_label": "src-repo",
        "pack_count": 1,
        "sanitization_summary": {"secrets_redacted": 0, "paths_normalized": 0},
        "packs": [
            {
                "pack_id": "dirty-pack",
                "sha256": compute_sha256_digest(dirty_pack),
                "pack": dirty_pack,
            }
        ],
        "replay_provenance": provenance,
    }
    crafted["manifest_sha256"] = compute_sha256_digest(crafted)

    with pytest.raises(SanitizationLeakError):
        import_compounding_bundle(crafted, tgt_repo, require_replay_provenance=True)

    # Also verify export fails closed if replay provenance itself carries a secret leak.
    leaked_receipt = copy.deepcopy(replay_receipt.to_dict())
    leaked_receipt["skill_id"] = f"skill-{secret_val}"
    with pytest.raises(SanitizationLeakError):
        export_compounding_bundle(
            src_repo,
            packs=[_make_pack("clean-pack")],
            source_label="src-repo",
            target_repo="tgt-repo",
            replay_receipt=leaked_receipt,
        )


def test_zero_trust_import_rejects_missing_or_tampered_replay_provenance(
    tmp_path: Path,
) -> None:
    src_repo = tmp_path / "src-repo"
    tgt_repo = tmp_path / "tgt-repo"
    src_repo.mkdir()
    tgt_repo.mkdir()

    fixed_ts = "2027-01-02T00:00:00+00:00"

    pack = _make_pack("zt-pack")
    _write_pack(src_repo, pack)
    replay_receipt = _run_crlf_lf_replay(tmp_path, "zt-pack", drift=False)
    expected_sha = _compute_expected_manifest_sha(
        source_label="src-repo",
        created_at=fixed_ts,
        sanitized_pack=pack,
        replay_receipt=replay_receipt,
    )
    bundle = export_compounding_bundle(
        src_repo,
        source_label="src-repo",
        target_repo="tgt-repo",
        consent_receipt=_make_consent_receipt(
            source_repo_name="src-repo",
            target_repo="tgt-repo",
            pack_sha256=expected_sha,
        ),
        replay_receipt=replay_receipt,
        created_at=fixed_ts,
    )

    # 1. Missing replay_provenance rejected when require_replay_provenance=True.
    without_prov = copy.deepcopy(bundle)
    without_prov.pop("replay_provenance", None)
    without_prov.pop("manifest_sha256", None)
    without_prov["manifest_sha256"] = compute_sha256_digest(without_prov)
    with pytest.raises(SandboxReplayGateError, match="missing_replay_provenance"):
        import_compounding_bundle(without_prov, tgt_repo, require_replay_provenance=True)

    # 2. Tampered replay_sha256 rejected even if manifest_sha256 is resealed.
    tampered_prov = copy.deepcopy(bundle)
    tampered_prov["replay_provenance"]["replay_sha256"] = "f" * 64
    tampered_prov.pop("manifest_sha256", None)
    tampered_prov["manifest_sha256"] = compute_sha256_digest(tampered_prov)
    with pytest.raises(SandboxReplayGateError):
        verify_bundle_replay_provenance(tampered_prov)
    with pytest.raises(SandboxReplayGateError):
        import_compounding_bundle(tampered_prov, tgt_repo, require_replay_provenance=True)

    # 3. Tampered pack payload rejected by manifest + normalized_packs_sha256 check.
    tampered_pack = copy.deepcopy(bundle)
    tampered_pack["packs"][0]["pack"]["message"] = "modified\n"
    with pytest.raises(BundleIntegrityError):
        import_compounding_bundle(tampered_pack, tgt_repo, require_replay_provenance=True)
