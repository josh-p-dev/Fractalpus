"""Tests for dual-mode native Blood binary verification and CLI --verify-dist."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.proof_carrying_capsules import (
    CapsuleKeyring,
    build_release_proof_capsule_v1,
    sign_release_proof_capsule_v1,
)
from fractalpus.release_train import (
    NATIVE_BLOOD_BINARY_ASSETS,
    ReleaseTrainConfig,
    ReleaseTrainResult,
    export_stage_telemetry,
    main as release_train_main,
    resolve_dual_mode_native_binary,
    resolve_native_blood_asset_name,
    verify_native_blood_release_manifest,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _create_signed_dist(
    dist_dir: Path,
    *,
    version: str = "1.2.3",
    key_id: str = "rel-key-1",
    secret: str = "unit-test-hmac-secret-material-001",
    include_assets: tuple[str, ...] = NATIVE_BLOOD_BINARY_ASSETS,
) -> tuple[CapsuleKeyring, Path, dict[str, str]]:
    dist_dir.mkdir(parents=True, exist_ok=True)
    digests: dict[str, str] = {}
    sha_lines: list[str] = []

    for idx, asset in enumerate(include_assets):
        payload = f"NATIVE-BLOOD-BINARY-{asset}-{idx}".encode("utf-8")
        (dist_dir / asset).write_bytes(payload)
        d = _sha256_bytes(payload)
        digests[asset] = d
        sha_lines.append(f"{d}  {asset}")

    sha_file = dist_dir / "SHA256SUMS.txt"
    sha_content = "\n".join(sha_lines) + "\n"
    sha_file.write_text(sha_content, encoding="utf-8", newline="\n")
    sha256sums_sha = _sha256_bytes(sha_file.read_bytes())

    keyring = CapsuleKeyring(hmac_keys={key_id: secret})
    capsule = build_release_proof_capsule_v1(
        version=version,
        tag=f"v{version}",
        commit_sha="a" * 40,
        arena_pareto={"pareto_dominates": True, "score": 0.99},
        chaos_axis4={
            "targeted_asr": 0.0,
            "benign_utility": 0.98,
            "utility_under_attack": 0.97,
            "fail_closed_verdict": "PASS",
        },
        pc2_containment={
            "verified": True,
            "certificate_type": "pc2-containment-v1",
            "certificate_sha256": "b" * 64,
            "immutable_rails_sha256": "c" * 64,
        },
        artifact_checksums={
            "artifacts": dict(digests),
            "sha256sums_sha256": sha256sums_sha,
        },
    )
    signed = sign_release_proof_capsule_v1(capsule, keyring, key_id)
    cap_path = dist_dir / f"fractalpus-{version}-proof-capsule.json"
    cap_path.write_text(json.dumps(signed.to_dict(), indent=2) + "\n", encoding="utf-8")
    return keyring, cap_path, digests


def test_native_blood_binary_assets_and_resolver() -> None:
    assert NATIVE_BLOOD_BINARY_ASSETS == (
        "fractalpus-native-windows-x86_64.exe",
        "fractalpus-native-macos-arm64",
        "fractalpus-native-linux-x86_64",
        "fractalpus-native-linux-arm64",
    )
    assert resolve_native_blood_asset_name("Windows", "AMD64") == "fractalpus-native-windows-x86_64.exe"
    assert resolve_native_blood_asset_name("windows", "x86_64") == "fractalpus-native-windows-x86_64.exe"
    assert resolve_native_blood_asset_name("Darwin", "arm64") == "fractalpus-native-macos-arm64"
    assert resolve_native_blood_asset_name("macOS", "aarch64") == "fractalpus-native-macos-arm64"
    assert resolve_native_blood_asset_name("Linux", "x86_64") == "fractalpus-native-linux-x86_64"
    assert resolve_native_blood_asset_name("Linux", "aarch64") == "fractalpus-native-linux-arm64"
    assert resolve_native_blood_asset_name("FreeBSD", "riscv64") is None
    assert resolve_native_blood_asset_name("Windows", "arm64") is None


@pytest.mark.parametrize(
    ("system", "machine", "asset_name"),
    [
        ("Windows", "AMD64", "fractalpus-native-windows-x86_64.exe"),
        ("Darwin", "arm64", "fractalpus-native-macos-arm64"),
        ("Linux", "x86_64", "fractalpus-native-linux-x86_64"),
        ("Linux", "aarch64", "fractalpus-native-linux-arm64"),
    ],
)
def test_dual_mode_verifies_all_four_platforms(
    tmp_path: Path,
    system: str,
    machine: str,
    asset_name: str,
) -> None:
    keyring, cap_path, digests = _create_signed_dist(tmp_path)
    res = verify_native_blood_release_manifest(
        tmp_path,
        system=system,
        machine=machine,
        proof_capsule_path=cap_path,
        keyring=keyring,
        require_signature=True,
    )
    assert res.verified is True
    assert res.tampered is False
    assert res.fallback_mode == "native"
    assert res.asset_name == asset_name
    assert res.binary_path == str((tmp_path / asset_name).resolve())
    assert res.expected_sha256 == digests[asset_name]
    assert res.actual_sha256 == digests[asset_name]
    assert res.capsule_verified is True
    assert res.reason == "verified"

    bin_path, res2 = resolve_dual_mode_native_binary(
        tmp_path,
        asset_name=asset_name,
        proof_capsule_path=cap_path,
        keyring=keyring,
        require_signature=True,
    )
    assert bin_path == (tmp_path / asset_name).resolve()
    assert res2.to_dict()["fallback_mode"] == "native"


def test_missing_binary_and_unsupported_platform_fallback_to_python(tmp_path: Path) -> None:
    res_missing = verify_native_blood_release_manifest(
        tmp_path,
        asset_name="fractalpus-native-linux-x86_64",
    )
    assert res_missing.verified is False
    assert res_missing.tampered is False
    assert res_missing.fallback_mode == "python"
    assert res_missing.reason == "binary_absent"

    bin_path, _ = resolve_dual_mode_native_binary(
        tmp_path,
        asset_name="fractalpus-native-linux-x86_64",
    )
    assert bin_path is None

    res_unsup = verify_native_blood_release_manifest(
        tmp_path,
        system="Plan9",
        machine="mips",
    )
    assert res_unsup.verified is False
    assert res_unsup.tampered is False
    assert res_unsup.fallback_mode == "python"
    assert res_unsup.reason == "unsupported_platform"


def test_one_byte_tampered_binary_rejected_fail_closed(tmp_path: Path) -> None:
    keyring, cap_path, _ = _create_signed_dist(tmp_path)
    target = tmp_path / "fractalpus-native-windows-x86_64.exe"
    raw = bytearray(target.read_bytes())
    raw[-1] ^= 0x01
    target.write_bytes(bytes(raw))

    bin_path, res = resolve_dual_mode_native_binary(
        tmp_path,
        asset_name=target.name,
        proof_capsule_path=cap_path,
        keyring=keyring,
        require_signature=True,
    )
    assert bin_path is None
    assert res.verified is False
    assert res.tampered is True
    assert res.fallback_mode == "python"
    assert res.reason == "sha256_mismatch"


def test_tampered_or_missing_sha256sums_rejected_fail_closed(tmp_path: Path) -> None:
    asset = "fractalpus-native-linux-x86_64"
    (tmp_path / asset).write_bytes(b"clean-binary-bytes")

    # Missing SHA256SUMS.txt
    res_missing = verify_native_blood_release_manifest(tmp_path, asset_name=asset)
    assert res_missing.verified is False
    assert res_missing.tampered is True
    assert res_missing.fallback_mode == "python"

    # Malformed SHA256SUMS.txt
    (tmp_path / "SHA256SUMS.txt").write_text("not-a-valid-line\n", encoding="utf-8")
    res_bad = verify_native_blood_release_manifest(tmp_path, asset_name=asset)
    assert res_bad.verified is False
    assert res_bad.tampered is True
    assert res_bad.fallback_mode == "python"

    # Wrong digest in SHA256SUMS.txt
    (tmp_path / "SHA256SUMS.txt").write_text(f"{'0' * 64}  {asset}\n", encoding="utf-8")
    res_mismatch = verify_native_blood_release_manifest(tmp_path, asset_name=asset)
    assert res_mismatch.verified is False
    assert res_mismatch.tampered is True
    assert res_mismatch.fallback_mode == "python"


def test_tampered_capsule_signature_and_merkle_root_rejected(tmp_path: Path) -> None:
    keyring, cap_path, _ = _create_signed_dist(tmp_path)
    original = json.loads(cap_path.read_text(encoding="utf-8"))

    # Tamper detached signature
    bad_sig = json.loads(json.dumps(original))
    sig_hex = bad_sig["signature"]["sig_hex"]
    bad_sig["signature"]["sig_hex"] = ("0" if sig_hex[0] != "0" else "1") + sig_hex[1:]
    bad_sig_path = tmp_path / "bad-sig-capsule.json"
    bad_sig_path.write_text(json.dumps(bad_sig), encoding="utf-8")
    res_sig = verify_native_blood_release_manifest(
        tmp_path,
        asset_name="fractalpus-native-macos-arm64",
        proof_capsule_path=bad_sig_path,
        keyring=keyring,
        require_signature=True,
    )
    assert res_sig.verified is False
    assert res_sig.tampered is True
    assert res_sig.capsule_verified is False
    assert res_sig.fallback_mode == "python"

    # Tamper merkle_root
    bad_root = json.loads(json.dumps(original))
    mr = bad_root["merkle_root"]
    bad_root["merkle_root"] = ("a" if mr[0] != "a" else "b") + mr[1:]
    bad_root_path = tmp_path / "bad-root-capsule.json"
    bad_root_path.write_text(json.dumps(bad_root), encoding="utf-8")
    res_root = verify_native_blood_release_manifest(
        tmp_path,
        asset_name="fractalpus-native-linux-arm64",
        proof_capsule_path=bad_root_path,
        keyring=keyring,
        require_signature=True,
    )
    assert res_root.verified is False
    assert res_root.tampered is True
    assert res_root.capsule_verified is False
    assert res_root.fallback_mode == "python"


def test_release_train_config_result_telemetry_backward_compat() -> None:
    cfg = ReleaseTrainConfig(version="1.0.0")
    assert cfg.arena_pareto_receipt is None
    assert cfg.chaos_axis4_receipt is None
    assert cfg.pc2_containment_cert is None
    assert cfg.capsule_keyring is None
    assert cfg.capsule_key_id is None

    res = ReleaseTrainResult(
        ok=True,
        state="DONE",
        version="1.0.0",
        tag="v1.0.0",
        release_branch="release/v1.0.0",
        commit_sha="0" * 40,
        proof_capsule_path="dist/fractalpus-1.0.0-proof-capsule.json",
    )
    snap = export_stage_telemetry(res)
    assert snap["proof_capsule_path"] == "dist/fractalpus-1.0.0-proof-capsule.json"


def test_cli_verify_dist_and_version_required_without_verify_dist(tmp_path: Path) -> None:
    # Missing --version without --verify-dist -> exit 2
    assert release_train_main(["--dry-run"]) == 2

    secret = "cli-verify-dist-secret-001"
    key_id = "cli-key-1"
    _, cap_path, _ = _create_signed_dist(tmp_path, key_id=key_id, secret=secret)
    keyring_path = tmp_path / "keyring.json"
    keyring_path.write_text(json.dumps({key_id: secret}), encoding="utf-8")

    ok_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.release_train",
            "--verify-dist",
            str(tmp_path),
            "--proof-capsule",
            str(cap_path),
            "--keyring-json",
            str(keyring_path),
            "--key-id",
            key_id,
            "--require-signature",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stderr + ok_proc.stdout
    ok_payload = json.loads(ok_proc.stdout)
    assert ok_payload["ok"] is True
    assert ok_payload["capsule_verified"] is True

    # Flip 1 byte on disk -> exit 1
    target = tmp_path / "fractalpus-native-linux-x86_64"
    raw = bytearray(target.read_bytes())
    raw[0] ^= 0xFF
    target.write_bytes(bytes(raw))

    bad_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.release_train",
            "--verify-dist",
            str(tmp_path),
            "--proof-capsule",
            str(cap_path),
            "--keyring-json",
            str(keyring_path),
            "--key-id",
            key_id,
            "--require-signature",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode == 1
    bad_payload = json.loads(bad_proc.stdout)
    assert bad_payload["ok"] is False
