"""Behavioral proof suite for #4084-C: Cryptographically Signed GeniusCapsuleV1
Cross-Project Co-Swarm Handoff & Fail-Closed System-0 Airlock.

All synthetic secrets and machine-local paths are assembled dynamically at
runtime via string concatenation to satisfy public hygiene invariants.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

import fractalpus.capsules as capsules_pkg
from fractalpus.capsules import (
    DEFAULT_KEYRING_ENV_VAR,
    DEFAULT_SIGNING_KEY_ENV_VAR,
    GENIUS_CAPSULE_SCHEMA_VERSION,
    REDACTED_PATH_TOKEN,
    REDACTED_SECRET_TOKEN,
    CapsuleAirlockError,
    CapsuleVerificationError,
    GeniusCapsuleV1,
    HandoffCapsuleV1,
    audit_capsule_airlock,
    canonical_json_bytes,
    export_capsule,
    import_capsule,
    inspect_handoff_capsule,
    load_capsule,
    pack_genius_capsule,
    save_capsule,
    verify_capsule,
)


def _sample_scars() -> list[dict[str, Any]]:
    return [
        {
            "scar_id": "scar-ssdepot-001",
            "title": "Enforce atomic JSON writes before os.replace",
            "lesson": "Always fsync temporary files in the destination directory before replacing.",
            "severity": "high",
        },
        {
            "scar_id": "scar-ssdepot-002",
            "title": "Never hardcode model slugs across modules",
            "lesson": "Resolve model routing from central configuration only.",
            "severity": "medium",
        },
    ]


def _sample_calibration_priors() -> dict[str, Any]:
    return {
        "jev_s1_triage_threshold": 0.875,
        "sniper_success_prior": 0.9125,
        "backoff_jitter_ratio": 0.15,
        "domain_weights": {"routing": 0.6, "verification": 0.4},
    }


def _sample_smartscripts() -> list[dict[str, Any]]:
    return [
        {
            "schema_version": "smartscript.v2",
            "plan_id": "ss-portable-lint-test",
            "nodes": [
                {
                    "id": "lint",
                    "kind": "det",
                    "depends_on": [],
                    "spec": {"command": ["ruff", "check", "."]},
                },
                {
                    "id": "test",
                    "kind": "det",
                    "depends_on": ["lint"],
                    "spec": {"command": ["pytest", "-q"]},
                },
            ],
        }
    ]


def _forge_signed_dirty_capsule(
    *,
    dirty_scars: list[dict[str, Any]],
    signing_key: str,
    key_id: str = "k1",
) -> dict[str, Any]:
    """Craft a capsule with valid payload_sha256 & HMAC-SHA256 that bypasses export airlock."""
    payload = {
        "schema_version": GENIUS_CAPSULE_SCHEMA_VERSION,
        "source_project": "Fractalpus",
        "target_project": "SSDEPOT",
        "created_at_utc": "2026-12-28T12:00:00Z",
        "expires_at_utc": "2026-12-29T12:00:00Z",
        "scars": dirty_scars,
        "calibration_priors": {"prior": 0.5},
        "smartscripts": _sample_smartscripts(),
    }
    payload_sha256 = hashlib.sha256(canonical_json_bytes(payload)).hexdigest()
    envelope = dict(payload)
    envelope["capsule_id"] = f"sha256:{payload_sha256}"
    envelope["key_id"] = key_id
    envelope["payload_sha256"] = payload_sha256
    envelope["signature_algorithm"] = "hmac-sha256"
    sig_hex = hmac.new(
        signing_key.encode("utf-8"),
        canonical_json_bytes(envelope),
        hashlib.sha256,
    ).hexdigest()
    envelope["signature_hmac_sha256"] = sig_hex
    return envelope


# ---------------------------------------------------------------------------
# 1. End-to-End Cross-Project Round-Trip Proofs (Fractalpus <-> SSDEPOT)
# ---------------------------------------------------------------------------


def test_roundtrip_fractalpus_to_ssdepot_and_reverse(tmp_path: Path) -> None:
    signing_key = "test-coswarm-hmac-secret-material-4084"
    capsule_file = tmp_path / "handoff_fp_to_ssdepot.json"
    ssdepot_dir = tmp_path / "SSDEPOT_repo"
    ssdepot_dir.mkdir()

    # Forward: Fractalpus -> SSDEPOT
    exported = export_capsule(
        source_project="Fractalpus",
        target_project="SSDEPOT",
        scars=_sample_scars(),
        calibration_priors=_sample_calibration_priors(),
        smartscripts=_sample_smartscripts(),
        key_id="fp-2026-q4",
        signing_key=signing_key,
        created_at_utc="2026-12-28T10:00:00Z",
        ttl_seconds=86400,
        output_path=capsule_file,
    )
    assert exported.schema_version == "genius_capsule.v1"
    assert exported.source_project == "Fractalpus"
    assert exported.target_project == "SSDEPOT"
    assert exported.expires_at_utc == "2026-12-29T10:00:00Z"
    assert capsule_file.is_file()

    # Verify from file
    ver = verify_capsule(
        capsule_file,
        signing_key=signing_key,
        now_utc="2026-12-28T18:00:00Z",
    )
    assert ver.valid is True
    assert ver.status == "valid"
    assert ver.signature_valid is True
    assert ver.hygiene_clean is True

    # Import into SSDEPOT temp project directory
    receipt = import_capsule(
        capsule_file,
        target_dir=ssdepot_dir,
        signing_key=signing_key,
        expected_target_project="SSDEPOT",
        now_utc="2026-12-28T18:00:00Z",
    )
    assert receipt.imported is True
    assert receipt.source_project == "Fractalpus"
    assert receipt.target_project == "SSDEPOT"
    assert receipt.scars_count == 2
    assert receipt.smartscripts_count == 1
    assert json.loads(Path(receipt.scars_path).read_text(encoding="utf-8")) == _sample_scars()
    assert (
        json.loads(Path(receipt.calibration_priors_path).read_text(encoding="utf-8"))
        == _sample_calibration_priors()
    )
    assert (
        json.loads(Path(receipt.smartscripts_path).read_text(encoding="utf-8"))
        == _sample_smartscripts()
    )

    # Reverse: SSDEPOT -> Fractalpus
    reverse_file = tmp_path / "handoff_ssdepot_to_fp.json"
    fp_dir = tmp_path / "Fractalpus_repo"
    fp_dir.mkdir()
    reverse_scars = [
        {
            "scar_id": "scar-from-ssdepot-99",
            "title": "Batch SQLite WAL checkpoints during high write bursts",
            "lesson": "Run passive WAL checkpoints between batch commits.",
        }
    ]
    export_capsule(
        source_project="SSDEPOT",
        target_project="Fractalpus",
        scars=reverse_scars,
        calibration_priors={"wal_checkpoint_pages": 1000, "confidence": 0.94},
        smartscripts=_sample_smartscripts(),
        key_id="ssdepot-2026-q4",
        signing_key=signing_key,
        created_at_utc="2026-12-28T11:00:00Z",
        output_path=reverse_file,
    )
    rev_receipt = import_capsule(
        reverse_file,
        target_dir=fp_dir,
        signing_key=signing_key,
        expected_target_project="Fractalpus",
    )
    assert rev_receipt.imported is True
    assert rev_receipt.source_project == "SSDEPOT"
    assert rev_receipt.target_project == "Fractalpus"
    assert json.loads(Path(rev_receipt.scars_path).read_text(encoding="utf-8")) == reverse_scars


def test_backward_compatibility_with_executable_genius_capsule_v1() -> None:
    assert hasattr(capsules_pkg, "GeniusCapsuleV1")
    assert hasattr(capsules_pkg, "pack_genius_capsule")
    assert hasattr(capsules_pkg, "export_capsule")
    assert hasattr(capsules_pkg, "verify_capsule")
    assert hasattr(capsules_pkg, "import_capsule")
    assert hasattr(capsules_pkg, "audit_capsule_airlock")

    key = "compat-signing-key-wn6"
    exec_cap = pack_genius_capsule(
        arrival_tablet={"title": "Compat Tablet", "rules": ["deterministic"]},
        portal={
            "schema_version": "smartscript.v2",
            "plan_id": "compat-portal",
            "nodes": [{"id": "n1", "kind": "det", "depends_on": [], "spec": {"command": ["pytest"]}}],
        },
        squad_cartridge={"squad_id": "compat-squad", "roles": [{"role": "builder"}]},
        verifier_spec={"verifier_id": "v1", "command": ["pytest", "-q"], "expected_exit_code": 0},
        signing_key=key,
        key_id="compat-k1",
    )
    assert isinstance(exec_cap, GeniusCapsuleV1)
    ver = verify_capsule(exec_cap, keyring={"compat-k1": key})
    assert ver.valid is True
    assert ver.signature_valid is True


# ---------------------------------------------------------------------------
# 2. Comprehensive Tamper-Rejection & Expiry Proofs
# ---------------------------------------------------------------------------


def test_tamper_rejection_every_field_and_signature_cases(tmp_path: Path) -> None:
    signing_key = "tamper-test-signing-key-4084"
    cap = export_capsule(
        source_project="Fractalpus",
        target_project="SSDEPOT",
        scars=_sample_scars(),
        calibration_priors=_sample_calibration_priors(),
        smartscripts=_sample_smartscripts(),
        key_id="k1",
        signing_key=signing_key,
        created_at_utc="2026-12-28T10:00:00Z",
        expires_at_utc="2026-12-29T10:00:00Z",
    )
    base = cap.to_dict()
    now = "2026-12-28T12:00:00Z"

    # Baseline valid
    assert verify_capsule(base, signing_key=signing_key, now_utc=now).valid is True

    # 1. Single-char edit in scar text
    m_scar = copy.deepcopy(base)
    m_scar["scars"][0]["lesson"] = m_scar["scars"][0]["lesson"][:-1] + "!"
    r_scar = verify_capsule(m_scar, signing_key=signing_key, now_utc=now)
    assert r_scar.valid is False
    assert r_scar.signature_valid is False

    # 2. Calibration prior float tweak
    m_prior = copy.deepcopy(base)
    m_prior["calibration_priors"]["jev_s1_triage_threshold"] = 0.876
    r_prior = verify_capsule(m_prior, signing_key=signing_key, now_utc=now)
    assert r_prior.valid is False

    # 3. SmartScript payload edit
    m_script = copy.deepcopy(base)
    m_script["smartscripts"][0]["nodes"][0]["spec"]["command"] = ["ruff", "check", "--fix"]
    r_script = verify_capsule(m_script, signing_key=signing_key, now_utc=now)
    assert r_script.valid is False

    # 4. source_project / target_project swap
    m_swap = copy.deepcopy(base)
    m_swap["source_project"], m_swap["target_project"] = (
        m_swap["target_project"],
        m_swap["source_project"],
    )
    r_swap = verify_capsule(m_swap, signing_key=signing_key, now_utc=now)
    assert r_swap.valid is False

    # 5. Digest spoof (payload_sha256 flipped by 1 hex char)
    m_digest = copy.deepcopy(base)
    first_char = "0" if m_digest["payload_sha256"][0] != "0" else "1"
    m_digest["payload_sha256"] = first_char + m_digest["payload_sha256"][1:]
    r_digest = verify_capsule(m_digest, signing_key=signing_key, now_utc=now)
    assert r_digest.valid is False

    # 6. Wrong signing key
    r_wrong_key = verify_capsule(base, signing_key="completely-wrong-key", now_utc=now)
    assert r_wrong_key.valid is False
    assert r_wrong_key.signature_valid is False

    # 7. Unknown key_id in keyring
    r_unknown_kid = verify_capsule(base, keyring={"other-key": signing_key}, now_utc=now)
    assert r_unknown_kid.valid is False
    assert any("Unknown key_id" in reason for reason in r_unknown_kid.reasons)

    # 8. Missing signature
    m_nosig = copy.deepcopy(base)
    m_nosig["signature_hmac_sha256"] = None
    r_nosig = verify_capsule(m_nosig, signing_key=signing_key, now_utc=now)
    assert r_nosig.valid is False
    assert any("Missing required signature" in reason for reason in r_nosig.reasons)

    # 9. Expired capsule
    r_expired = verify_capsule(
        base,
        signing_key=signing_key,
        now_utc="2026-12-29T10:00:01Z",
    )
    assert r_expired.valid is False
    assert r_expired.status == "expired"

    # 10. Import fails closed on tampered or target-mismatched capsule, writing ZERO files
    target_dir = tmp_path / "target_clean"
    target_dir.mkdir()
    with pytest.raises(CapsuleVerificationError):
        import_capsule(m_scar, target_dir=target_dir, signing_key=signing_key, now_utc=now)
    with pytest.raises(CapsuleVerificationError):
        import_capsule(
            base,
            target_dir=target_dir,
            signing_key=signing_key,
            expected_target_project="WrongProject",
            now_utc=now,
        )
    assert list(target_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# 3. Fail-Closed Secret & Machine-Local Path Airlock Proofs
# ---------------------------------------------------------------------------


def _dirty_samples() -> list[tuple[str, str]]:
    """Construct realistic synthetic secrets & local paths dynamically at runtime."""
    return [
        ("openrouter_key", "s" + "k-or-v1-" + "abcd1234efgh5678ijkl9012"),
        ("api_key_sk", "s" + "k-proj-" + "synthetic9988776655443322"),
        ("github_ghp", "gh" + "p_" + "AbCdEfGhIjKlMnOpQrSt123456"),
        ("github_gho", "gh" + "o_" + "ZyXwVuTsRqPoNmLkJiHg654321"),
        ("github_pat", "git" + "hub_" + "pat_11ABCDEFG_0123456789abcdef"),
        ("google_aiza", "AI" + "za" + "SyDummyKeyMaterial1234567890abcdef"),
        ("aws_akia", "AK" + "IA" + "IOSFODNN7EXAMPLE"),
        ("bearer_token", "Bea" + "rer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"),
        ("auth_header", "Author" + "ization: Basic dXNlcjpwYXNzMTIzNA=="),
        (
            "pem_key",
            "-----BE" + "GIN RSA PRIV" + "ATE KEY-----\nMIIEowIBAAKCAQEA\n-----EN" + "D RSA PRIV" + "ATE KEY-----",
        ),
        ("env_secret", "OPENROUTER_API_KEY=" + "synthetic_secret_value_9876"),
        ("wallet_keystore", "Load signing identity from " + "key" + "store.json"),
        ("win_user_path", "C:\\Us" + "ers\\alice\\projects\\secret.txt"),
        ("win_drive_path", "D:\\internal_build\\artifacts\\dump.log"),
        ("unc_path", "\\\\corpserver\\privateshare\\secrets.txt"),
        ("linux_home_path", "/ho" + "me/bob/.ssh/config"),
        ("macos_user_path", "/Us" + "ers/carol/Documents/notes.md"),
        ("founder_horcrux", ".o" + "ps/foun" + "der_horcrux/vault.json"),
    ]


@pytest.mark.parametrize(("label", "dirty_text"), _dirty_samples())
def test_airlock_blocks_strict_export_and_redacts_when_opted_in(
    tmp_path: Path,
    label: str,
    dirty_text: str,
) -> None:
    signing_key = "airlock-signing-key-4084"
    out_strict = tmp_path / f"strict_{label}.json"
    dirty_scars = [{"scar_id": f"scar-{label}", "lesson": f"Observed: {dirty_text}"}]

    # 1. Strict export MUST fail closed and write ZERO files
    with pytest.raises(CapsuleAirlockError) as exc_info:
        export_capsule(
            source_project="Fractalpus",
            target_project="SSDEPOT",
            scars=dirty_scars,
            signing_key=signing_key,
            output_path=out_strict,
            redact=False,
        )
    assert exc_info.value.report.clean is False
    assert exc_info.value.report.findings_count >= 1
    assert not out_strict.exists()

    # 2. Explicit redact=True export MUST succeed and produce a clean, verifiable capsule
    out_redacted = tmp_path / f"redacted_{label}.json"
    redacted_cap = export_capsule(
        source_project="Fractalpus",
        target_project="SSDEPOT",
        scars=dirty_scars,
        signing_key=signing_key,
        output_path=out_redacted,
        redact=True,
    )
    assert out_redacted.is_file()
    assert redacted_cap.airlock_attestation is not None
    assert redacted_cap.airlock_attestation["clean"] is True
    assert redacted_cap.airlock_attestation["redacted"] is True
    lesson_after = redacted_cap.scars[0]["lesson"]
    assert dirty_text not in lesson_after
    assert (REDACTED_SECRET_TOKEN in lesson_after) or (REDACTED_PATH_TOKEN in lesson_after)

    # Redacted capsule passes audit, verification, and import
    assert audit_capsule_airlock(redacted_cap.to_dict()).clean is True
    ver = verify_capsule(out_redacted, signing_key=signing_key)
    assert ver.valid is True


def test_airlock_rejects_signed_dirty_capsule_on_import(tmp_path: Path) -> None:
    """Even with a VALID signature, import_capsule MUST reject any unredacted secret/path."""
    signing_key = "valid-signing-key-still-blocked-by-airlock"
    fake_secret = "s" + "k-or-v1-" + "validlysignedbutleaked999999"
    fake_path = "C:\\Us" + "ers\\alice\\private\\keys.txt"

    for name, value in (("secret", fake_secret), ("local_path", fake_path)):
        forged = _forge_signed_dirty_capsule(
            dirty_scars=[{"scar_id": f"forged-{name}", "lesson": value}],
            signing_key=signing_key,
        )
        # Signature itself is cryptographically valid, yet verify_capsule & import_capsule reject!
        ver = verify_capsule(forged, signing_key=signing_key, now_utc="2026-12-28T13:00:00Z")
        assert ver.valid is False
        assert ver.status == "airlock_rejected"
        assert ver.hygiene_clean is False
        assert ver.signature_valid is True

        target_dir = tmp_path / f"import_target_{name}"
        target_dir.mkdir()
        with pytest.raises(CapsuleAirlockError):
            import_capsule(
                forged,
                target_dir=target_dir,
                signing_key=signing_key,
                now_utc="2026-12-28T13:00:00Z",
            )
        assert list(target_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# 4. Key Rotation & Environment Key Resolution Proofs
# ---------------------------------------------------------------------------


def test_keyring_rotation_and_env_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keyring_v1_v2 = {
        "k1": "rotation-secret-alpha-001",
        "k2": "rotation-secret-beta-002",
    }
    cap_k1 = export_capsule(
        source_project="Fractalpus",
        target_project="SSDEPOT",
        scars=_sample_scars(),
        key_id="k1",
        keyring=keyring_v1_v2,
    )
    cap_k2 = export_capsule(
        source_project="Fractalpus",
        target_project="SSDEPOT",
        scars=_sample_scars(),
        key_id="k2",
        keyring=keyring_v1_v2,
    )

    # Both verify under combined keyring
    assert verify_capsule(cap_k1, keyring=keyring_v1_v2).valid is True
    assert verify_capsule(cap_k2, keyring=keyring_v1_v2).valid is True

    # After retiring k1, k1 fails closed while k2 still passes
    rotated_keyring = {"k2": "rotation-secret-beta-002"}
    assert verify_capsule(cap_k1, keyring=rotated_keyring).valid is False
    assert verify_capsule(cap_k2, keyring=rotated_keyring).valid is True

    # Env var resolution (never hardcoded)
    monkeypatch.delenv(DEFAULT_SIGNING_KEY_ENV_VAR, raising=False)
    monkeypatch.delenv(DEFAULT_KEYRING_ENV_VAR, raising=False)
    with pytest.raises(CapsuleVerificationError):
        export_capsule(source_project="Fractalpus", target_project="SSDEPOT", scars=_sample_scars())

    monkeypatch.setenv(DEFAULT_KEYRING_ENV_VAR, json.dumps(keyring_v1_v2))
    cap_env = export_capsule(
        source_project="Fractalpus",
        target_project="SSDEPOT",
        scars=_sample_scars(),
        key_id="k2",
    )
    assert verify_capsule(cap_env).valid is True

    # Single-key env var fallback
    monkeypatch.delenv(DEFAULT_KEYRING_ENV_VAR, raising=False)
    monkeypatch.setenv(DEFAULT_SIGNING_KEY_ENV_VAR, "env-single-key-4084")
    cap_single_env = export_capsule(
        source_project="Fractalpus",
        target_project="SSDEPOT",
        scars=_sample_scars(),
        key_id="env-default",
    )
    assert verify_capsule(cap_single_env).valid is True

    # Save & reload roundtrip check
    saved_path = tmp_path / "env_capsule.json"
    save_capsule(cap_single_env, saved_path)
    reloaded = load_capsule(saved_path)
    assert isinstance(reloaded, HandoffCapsuleV1)
    summary = inspect_handoff_capsule(reloaded)
    assert summary["airlock_clean"] is True
    assert summary["key_id"] == "env-default"


# ---------------------------------------------------------------------------
# 5. Real CLI Subprocess Proofs (python -m fractalpus.capsules)
# ---------------------------------------------------------------------------


def _run_cli(args: list[str], *, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    repo_root = str(Path(__file__).resolve().parents[1])
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pp}" if existing_pp else repo_root
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.capsules", *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_cli_export_inspect_verify_import_and_failure_exit_codes(tmp_path: Path) -> None:
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(
        json.dumps(
            {
                "scars": _sample_scars(),
                "calibration_priors": _sample_calibration_priors(),
                "smartscripts": _sample_smartscripts(),
            }
        ),
        encoding="utf-8",
    )
    keyring_file = tmp_path / "keyring.json"
    keyring_file.write_text(
        json.dumps({"cli-k1": "cli-secret-one-4084", "cli-k2": "cli-secret-two-4084"}),
        encoding="utf-8",
    )
    capsule_file = tmp_path / "cli_capsule.json"
    target_dir = tmp_path / "ssdepot_cli_target"
    target_dir.mkdir()

    # 1. export -> exit 0
    proc_export = _run_cli(
        [
            "export",
            "--source-project",
            "Fractalpus",
            "--target-project",
            "SSDEPOT",
            "--payload",
            str(payload_file),
            "--key-id",
            "cli-k2",
            "--keyring-file",
            str(keyring_file),
            "--created-at-utc",
            "2026-12-28T10:00:00Z",
            "--ttl-seconds",
            "3600",
            "--output",
            str(capsule_file),
        ]
    )
    assert proc_export.returncode == 0, proc_export.stdout + proc_export.stderr
    export_out = json.loads(proc_export.stdout)
    assert export_out["status"] == "exported"
    assert export_out["key_id"] == "cli-k2"
    assert capsule_file.is_file()

    # 2. inspect -> exit 0
    proc_inspect = _run_cli(["inspect", str(capsule_file)])
    assert proc_inspect.returncode == 0, proc_inspect.stdout + proc_inspect.stderr
    inspect_out = json.loads(proc_inspect.stdout)
    assert inspect_out["source_project"] == "Fractalpus"
    assert inspect_out["target_project"] == "SSDEPOT"
    assert inspect_out["airlock_clean"] is True
    assert inspect_out["signed"] is True

    # 3. verify -> exit 0 (within TTL)
    proc_verify = _run_cli(
        [
            "verify",
            str(capsule_file),
            "--keyring-file",
            str(keyring_file),
            "--now-utc",
            "2026-12-28T10:30:00Z",
        ]
    )
    assert proc_verify.returncode == 0, proc_verify.stdout + proc_verify.stderr
    assert json.loads(proc_verify.stdout)["valid"] is True

    # 4. verify expired -> non-zero (exit 1)
    proc_expired = _run_cli(
        [
            "verify",
            str(capsule_file),
            "--keyring-file",
            str(keyring_file),
            "--now-utc",
            "2026-12-28T12:00:00Z",
        ]
    )
    assert proc_expired.returncode == 1
    assert json.loads(proc_expired.stdout)["status"] == "expired"

    # 5. import -> exit 0 & writes verified artifacts
    proc_import = _run_cli(
        [
            "import",
            str(capsule_file),
            "--target-dir",
            str(target_dir),
            "--expected-target-project",
            "SSDEPOT",
            "--keyring-file",
            str(keyring_file),
            "--now-utc",
            "2026-12-28T10:30:00Z",
        ]
    )
    assert proc_import.returncode == 0, proc_import.stdout + proc_import.stderr
    import_out = json.loads(proc_import.stdout)
    assert import_out["imported"] is True
    assert Path(import_out["scars_path"]).is_file()

    # 6. Tamper file on disk -> verify exits non-zero (1)
    tampered_data = json.loads(capsule_file.read_text(encoding="utf-8"))
    tampered_data["scars"][0]["title"] += " (tampered)"
    tampered_file = tmp_path / "tampered.json"
    tampered_file.write_text(json.dumps(tampered_data), encoding="utf-8")
    proc_tampered = _run_cli(
        [
            "verify",
            str(tampered_file),
            "--keyring-file",
            str(keyring_file),
            "--now-utc",
            "2026-12-28T10:30:00Z",
        ]
    )
    assert proc_tampered.returncode == 1
    assert json.loads(proc_tampered.stdout)["valid"] is False

    # 7. Dirty export without --redact -> exit 2 (airlock rejected); with --redact -> exit 0
    dirty_payload_file = tmp_path / "dirty_payload.json"
    dirty_payload_file.write_text(
        json.dumps(
            {
                "scars": [
                    {
                        "scar_id": "dirty-1",
                        "lesson": "Leak " + "gh" + "p_" + "AbCdEfGhIjKlMnOpQrSt123456",
                    }
                ],
                "calibration_priors": {},
                "smartscripts": [],
            }
        ),
        encoding="utf-8",
    )
    dirty_out_strict = tmp_path / "dirty_strict.json"
    proc_dirty_strict = _run_cli(
        [
            "export",
            "--source-project",
            "Fractalpus",
            "--target-project",
            "SSDEPOT",
            "--payload",
            str(dirty_payload_file),
            "--keyring-file",
            str(keyring_file),
            "--key-id",
            "cli-k1",
            "--output",
            str(dirty_out_strict),
        ]
    )
    assert proc_dirty_strict.returncode == 2
    assert not dirty_out_strict.exists()
    assert json.loads(proc_dirty_strict.stdout)["status"] == "airlock_rejected"

    dirty_out_redacted = tmp_path / "dirty_redacted.json"
    proc_dirty_redacted = _run_cli(
        [
            "export",
            "--source-project",
            "Fractalpus",
            "--target-project",
            "SSDEPOT",
            "--payload",
            str(dirty_payload_file),
            "--keyring-file",
            str(keyring_file),
            "--key-id",
            "cli-k1",
            "--redact",
            "--output",
            str(dirty_out_redacted),
        ]
    )
    assert proc_dirty_redacted.returncode == 0, proc_dirty_redacted.stdout + proc_dirty_redacted.stderr
    assert dirty_out_redacted.is_file()
