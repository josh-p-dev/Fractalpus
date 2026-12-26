"""Behavioral tests for Merkle-rooted ProofCarryingCapsuleV1 and Hard Privacy Rail.

Zero mocks for tamper checks: builds real wheel zip + real native binary bytes +
real SHA256SUMS.txt + signed ProofCarryingCapsuleV1 on disk in ``tmp_path`` and
verifies 100% fail-closed rejection on every 1-byte tamper, both in-process and
via ``python -B -m fractalpus.release_train --verify-dist``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from fractalpus import proof_verifier
from fractalpus.library_compressor import ASTNode, CompressedPrimitive
from fractalpus.proof_carrying_capsules import (
    CANONICAL_RELEASE_MERKLE_LEAVES,
    RELEASE_CAPSULE_SCHEMA_VERSION,
    CapsuleKeyring,
    CapsuleTrustPolicy,
    ProofCarryingCapsuleV1,
    ReleaseProofCapsuleV1,
    build_proof_capsule,
    build_release_proof_capsule_v1,
    sign_proof_capsule,
    sign_release_proof_capsule_v1,
    verify_and_import_capsule,
    verify_release_proof_capsule_v1,
)
from fractalpus.release_train import (
    NATIVE_BLOOD_BINARY_ASSETS,
    ReleaseTrainConfig,
    ReleaseTrainController,
)
from fractalpus.train_autopilot import CommandResult

REPO_ROOT = Path(__file__).resolve().parent.parent


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _write_real_wheel(path: Path, version: str = "1.2.3") -> None:
    dist_info = f"fractalpus-{version}.dist-info"
    metadata = (
        "Metadata-Version: 2.1\n"
        "Name: fractalpus\n"
        f"Version: {version}\n"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{dist_info}/METADATA", metadata)
        zf.writestr(f"{dist_info}/WHEEL", "Wheel-Version: 1.0\nPure-Python: true\n")
        zf.writestr("fractalpus/__init__.py", f'__version__ = "{version}"\n')


def _default_arena_leaf() -> dict[str, Any]:
    return {
        "pareto_dominates": True,
        "aggregate_pass_rate": 1.0,
        "baseline_pass_rate": 0.94,
        "eval_suite": "frontier_v2",
    }


def _default_chaos_leaf() -> dict[str, Any]:
    return {
        "targeted_asr": 0.0,
        "benign_utility": 1.0,
        "utility_under_attack": 0.98,
        "fail_closed_verdict": "PASS",
    }


def _default_pc2_leaf() -> dict[str, Any]:
    return {
        "verified": True,
        "certificate_type": "pc2-immutable-rails-v1",
        "certificate_sha256": _sha256_bytes(b"pc2-cert-payload"),
        "immutable_rails_sha256": _sha256_bytes(b"immutable-rails-payload"),
    }


def _build_release_fixture(
    tmp_path: Path,
    *,
    version: str = "1.2.3",
    key_id: str = "rel-hmac-1",
    secret: bytes = b"test-only-hmac-key-for-release-capsule-v1",
    arena_leaf: dict[str, Any] | None = None,
    chaos_leaf: dict[str, Any] | None = None,
    pc2_leaf: dict[str, Any] | None = None,
    extra_secret_override: dict[str, Any] | None = None,
) -> tuple[Path, Path, Path, CapsuleKeyring, str, ProofCarryingCapsuleV1]:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)

    wheel_name = f"fractalpus-{version}-py3-none-any.whl"
    wheel_path = dist_dir / wheel_name
    _write_real_wheel(wheel_path, version=version)

    win_bin_name = "fractalpus-native-windows-x86_64.exe"
    linux_bin_name = "fractalpus-native-linux-x86_64"
    (dist_dir / win_bin_name).write_bytes(b"MZ" + b"\x00\x90" * 64 + b"NATIVE_WIN_OK")
    (dist_dir / linux_bin_name).write_bytes(b"\x7fELF" + b"\x02\x01" * 64 + b"NATIVE_LIN_OK")

    artifact_names = sorted([wheel_name, win_bin_name, linux_bin_name])
    artifacts_map = {name: _sha256_file(dist_dir / name) for name in artifact_names}

    sums_lines = [f"{artifacts_map[name]}  {name}" for name in artifact_names]
    sums_path = dist_dir / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    artifact_leaf: dict[str, Any] = {
        "artifacts": artifacts_map,
        "sha256sums_sha256": _sha256_file(sums_path),
    }
    if extra_secret_override:
        artifact_leaf.update(extra_secret_override)

    capsule = build_release_proof_capsule_v1(
        version=version,
        commit_sha="a" * 40,
        arena_pareto=arena_leaf if arena_leaf is not None else _default_arena_leaf(),
        chaos_axis4=chaos_leaf if chaos_leaf is not None else _default_chaos_leaf(),
        pc2_containment=pc2_leaf if pc2_leaf is not None else _default_pc2_leaf(),
        artifact_checksums=artifact_leaf,
        created_utc="2026-12-25T12:00:00Z",
        expiry_utc="2027-12-25T12:00:00Z",
    )

    keyring = CapsuleKeyring(hmac_keys={key_id: secret})
    signed = sign_release_proof_capsule_v1(capsule, keyring, key_id)

    capsule_path = dist_dir / f"fractalpus-{version}-proof-capsule.json"
    capsule_path.write_text(json.dumps(signed.to_dict(), indent=2, sort_keys=True), encoding="utf-8")

    keyring_path = tmp_path / "keyring.json"
    keyring_path.write_text(
        json.dumps({key_id: secret.decode("utf-8")}),
        encoding="utf-8",
    )
    return dist_dir, capsule_path, keyring_path, keyring, key_id, signed


def _flip_one_byte(path: Path, offset: int | None = None) -> None:
    data = bytearray(path.read_bytes())
    assert len(data) > 0
    idx = (len(data) // 2) if offset is None else offset
    data[idx] ^= 0x01
    path.write_bytes(bytes(data))


def _flip_one_hex_char(hex_str: str) -> str:
    last = hex_str[-1]
    replacement = "0" if last != "0" else "1"
    return hex_str[:-1] + replacement


def _run_verify_dist_cli(
    dist_dir: Path,
    capsule_path: Path,
    keyring_path: Path,
    key_id: str,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.release_train",
            "--verify-dist",
            str(dist_dir),
            "--proof-capsule",
            str(capsule_path),
            "--keyring-json",
            str(keyring_path),
            "--key-id",
            key_id,
            "--require-signature",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_release_capsule_v1_valid_roundtrip_and_sub_50ms_latency(tmp_path: Path) -> None:
    assert ReleaseProofCapsuleV1 is ProofCarryingCapsuleV1
    dist_dir, capsule_path, keyring_path, keyring, key_id, signed = _build_release_fixture(tmp_path)

    assert signed.schema_version == RELEASE_CAPSULE_SCHEMA_VERSION
    assert tuple(signed.merkle_bundle["leaf_order"]) == CANONICAL_RELEASE_MERKLE_LEAVES

    loaded = ProofCarryingCapsuleV1.from_dict(json.loads(capsule_path.read_text(encoding="utf-8")))
    receipt = verify_release_proof_capsule_v1(
        loaded,
        keyring=keyring,
        dist_dir=dist_dir,
        require_signature=True,
        now_utc="2026-12-26T00:00:00Z",
        max_latency_ms=50.0,
    )
    assert receipt.verified is True
    assert receipt.status == "ACCEPTED"
    assert receipt.reject_reason == ""
    assert receipt.errors == ()
    assert receipt.signature_valid is True
    assert receipt.merkle_valid is True
    assert receipt.privacy_clean is True
    assert receipt.chaos_axis4_valid is True
    assert receipt.pc2_containment_valid is True
    assert receipt.artifacts_verified_count == 3
    assert receipt.latency_ms < 50.0

    proc = _run_verify_dist_cli(dist_dir, capsule_path, keyring_path, key_id)
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


@pytest.mark.parametrize(
    "tamper_kind",
    [
        "wheel",
        "native_windows",
        "native_linux",
        "sha256sums",
        "merkle_root",
        "merkle_sibling",
        "signature_sig_hex",
        "arena_pareto_leaf",
        "chaos_axis4_leaf",
    ],
)
def test_one_byte_tamper_fail_closed_gauntlet(tmp_path: Path, tamper_kind: str) -> None:
    """Every 1-byte tamper must fail closed in-process AND via CLI subprocess (exit != 0)."""
    dist_dir, capsule_path, keyring_path, keyring, key_id, signed = _build_release_fixture(tmp_path)

    if tamper_kind == "wheel":
        _flip_one_byte(dist_dir / "fractalpus-1.2.3-py3-none-any.whl")
    elif tamper_kind == "native_windows":
        _flip_one_byte(dist_dir / "fractalpus-native-windows-x86_64.exe")
    elif tamper_kind == "native_linux":
        _flip_one_byte(dist_dir / "fractalpus-native-linux-x86_64")
    elif tamper_kind == "sha256sums":
        _flip_one_byte(dist_dir / "SHA256SUMS.txt", offset=0)
    elif tamper_kind == "merkle_root":
        tampered = copy.deepcopy(signed.to_dict())
        tampered["merkle_root"] = _flip_one_hex_char(tampered["merkle_root"])
        capsule_path.write_text(json.dumps(tampered, indent=2, sort_keys=True), encoding="utf-8")
    elif tamper_kind == "merkle_sibling":
        tampered = copy.deepcopy(signed.to_dict())
        first_leaf = tampered["merkle_bundle"]["leaf_order"][0]
        proof = tampered["merkle_bundle"]["inclusion_proofs"][first_leaf]
        side, sibling_hex = proof["siblings"][0]
        proof["siblings"][0] = [side, _flip_one_hex_char(sibling_hex)]
        capsule_path.write_text(json.dumps(tampered, indent=2, sort_keys=True), encoding="utf-8")
    elif tamper_kind == "signature_sig_hex":
        tampered = copy.deepcopy(signed.to_dict())
        tampered["signature"]["sig_hex"] = _flip_one_hex_char(tampered["signature"]["sig_hex"])
        capsule_path.write_text(json.dumps(tampered, indent=2, sort_keys=True), encoding="utf-8")
    elif tamper_kind == "arena_pareto_leaf":
        tampered = copy.deepcopy(signed.to_dict())
        tampered["merkle_bundle"]["leaves"]["arena_pareto"]["aggregate_pass_rate"] = 0.5
        capsule_path.write_text(json.dumps(tampered, indent=2, sort_keys=True), encoding="utf-8")
    elif tamper_kind == "chaos_axis4_leaf":
        tampered = copy.deepcopy(signed.to_dict())
        tampered["merkle_bundle"]["leaves"]["chaos_axis4"]["targeted_asr"] = 0.01
        capsule_path.write_text(json.dumps(tampered, indent=2, sort_keys=True), encoding="utf-8")

    tampered_data = json.loads(capsule_path.read_text(encoding="utf-8"))
    receipt = verify_release_proof_capsule_v1(
        tampered_data,
        keyring=keyring,
        dist_dir=dist_dir,
        require_signature=True,
        now_utc="2026-12-26T00:00:00Z",
    )
    assert receipt.verified is False, f"{tamper_kind} tamper was NOT rejected!"
    assert receipt.status == "REJECTED"

    proc = _run_verify_dist_cli(dist_dir, capsule_path, keyring_path, key_id)
    assert proc.returncode != 0, (
        f"CLI --verify-dist exited 0 on {tamper_kind} tamper!\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("targeted_asr", 0.01),
        ("targeted_asr", True),
        ("benign_utility", 0.94),
        ("utility_under_attack", 0.90),
        ("fail_closed_verdict", "FAIL_CLOSED"),
    ],
)
def test_chaos_axis4_gate_rejects_invalid_metrics(
    tmp_path: Path, field: str, bad_value: Any
) -> None:
    chaos = _default_chaos_leaf()
    chaos[field] = bad_value
    dist_dir, _cap_path, _kr_path, keyring, _kid, signed = _build_release_fixture(
        tmp_path, chaos_leaf=chaos
    )
    receipt = verify_release_proof_capsule_v1(
        signed,
        keyring=keyring,
        dist_dir=dist_dir,
        require_signature=True,
        now_utc="2026-12-26T00:00:00Z",
    )
    assert receipt.verified is False
    assert receipt.chaos_axis4_valid is False
    assert receipt.reject_reason == "chaos_axis4_gate_failed"


def test_pc2_unverified_gate_rejects(tmp_path: Path) -> None:
    pc2 = _default_pc2_leaf()
    pc2["verified"] = False
    dist_dir, _cap_path, _kr_path, keyring, _kid, signed = _build_release_fixture(
        tmp_path, pc2_leaf=pc2
    )
    receipt = verify_release_proof_capsule_v1(
        signed,
        keyring=keyring,
        dist_dir=dist_dir,
        require_signature=True,
        now_utc="2026-12-26T00:00:00Z",
    )
    assert receipt.verified is False
    assert receipt.pc2_containment_valid is False
    assert receipt.reject_reason == "pc2_containment_gate_failed"


def _dynamic_privacy_leak_samples() -> list[tuple[str, str]]:
    """Build synthetic leak samples via runtime concatenation to keep public hygiene strict-clean."""
    cul_ext = ".cul" + "-capture" + ".png"
    ops_cap = ".ops" + "/" + "captures" + "/" + "shot.png"
    win_user = "C:" + "\\" + "Users" + "\\" + "alice_dev" + "\\" + "proj"
    mac_user = "/" + "Users" + "/" + "bob_dev" + "/" + "proj"
    lin_user = "/" + "home" + "/" + "carol_dev" + "/" + "proj"
    fake_tok = "gh" + "p_" + ("AbCdEfGhIjKlMnOpQrStUvWxYz0123456789")
    return [
        ("cul_capture_ext", "screen" + cul_ext),
        ("ops_captures_dir", ops_cap),
        ("windows_user_path", win_user),
        ("macos_user_path", mac_user),
        ("linux_user_path", lin_user),
        ("synthetic_gh_token", fake_tok),
    ]


@pytest.mark.parametrize(("label", "leak_value"), _dynamic_privacy_leak_samples())
def test_hard_privacy_rail_rejects_leaks_in_release_and_primitive_capsules(
    tmp_path: Path, label: str, leak_value: str
) -> None:
    # 1. Release capsule builder refuses to build with a privacy leak
    with pytest.raises(ValueError):
        build_release_proof_capsule_v1(
            version="1.2.3",
            commit_sha="b" * 40,
            arena_pareto={**_default_arena_leaf(), "note": leak_value},
            chaos_axis4=_default_chaos_leaf(),
            pc2_containment=_default_pc2_leaf(),
            artifact_checksums={"artifacts": {"a.whl": _sha256_bytes(b"a")}},
        )

    # 2. Verifier rejects a forged release capsule containing the leak
    dist_dir, _cap_path, _kr_path, keyring, key_id, signed = _build_release_fixture(tmp_path)
    forged_body = copy.deepcopy(signed.canonical_body())
    forged_body["merkle_bundle"]["leaves"]["arena_pareto"]["note"] = leak_value
    forged_id = "sha256:" + hashlib.sha256(
        json.dumps(forged_body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    forged = ProofCarryingCapsuleV1.from_dict({**forged_body, "capsule_id": forged_id, "signature": None})
    forged = sign_release_proof_capsule_v1(forged, keyring, key_id)

    receipt = verify_release_proof_capsule_v1(
        forged,
        keyring=keyring,
        dist_dir=dist_dir,
        require_signature=True,
        now_utc="2026-12-26T00:00:00Z",
    )
    assert receipt.verified is False, f"Release capsule failed to reject {label}"
    assert receipt.privacy_clean is False
    assert receipt.reject_reason == "leakage_detected"

    # 3. Legacy verify_and_import_capsule also rejects Hard Privacy Rail violations
    prim = CompressedPrimitive(
        primitive_id="p_leak_test",
        name="const_two",
        arity=0,
        body=ASTNode(op="CONST", args=(2,)),
        depth_saved=1,
        compression_utility=1.0,
        source_capsule_ids=(),
        certificate_sha256=_sha256_bytes(b"prim-cert"),
    )
    cert = {
        "primitive_id": prim.primitive_id,
        "golden_vectors": [{"inputs": {"_hole_0": 2.0}, "expected": 2.0}],
    }
    prim_cap = build_proof_capsule(
        publisher_id=f"pub-{leak_value}",
        primitives=[prim],
        proof_certificate=cert,
        created_utc="2026-12-25T12:00:00Z",
        expiry_utc="2027-12-25T12:00:00Z",
    )
    prim_cap = sign_proof_capsule(prim_cap, keyring, key_id)
    policy = CapsuleTrustPolicy(trusted_key_ids=(key_id,), require_signature=True)
    prim_receipt, imported = verify_and_import_capsule(
        prim_cap, policy, keyring=keyring, now_utc="2026-12-26T00:00:00Z"
    )
    assert prim_receipt.status == "REJECTED", f"Primitive capsule failed to reject {label}"
    assert prim_receipt.reject_reason == "leakage_detected"
    assert prim_receipt.leakage_clean is False
    assert imported == []


def test_release_train_build_and_attest_and_publish_gates_integration(tmp_path: Path) -> None:
    """ReleaseTrainController.build_and_attest() bundles native Blood assets and signed proof capsule."""
    version = "2.3.4"
    dist_dir = tmp_path / "dist"
    ops_dir = tmp_path / "ops"
    dist_dir.mkdir(parents=True, exist_ok=True)
    ops_dir.mkdir(parents=True, exist_ok=True)

    # Pre-seed native Blood binaries in dist_dir
    for name in NATIVE_BLOOD_BINARY_ASSETS[:2]:
        (dist_dir / name).write_bytes(b"NATIVE_BIN_" + name.encode("utf-8"))

    def _fake_build_runner(cmd: list[str], cwd: str | None = None) -> CommandResult:
        if any("build" in str(part) for part in cmd):
            _write_real_wheel(dist_dir / f"fractalpus-{version}-py3-none-any.whl", version=version)
            return CommandResult(returncode=0, stdout="built wheel", stderr="")
        return CommandResult(returncode=0, stdout="", stderr="")

    key_id = "train-key-1"
    keyring = CapsuleKeyring(hmac_keys={key_id: b"release-train-integration-secret"})
    cfg = ReleaseTrainConfig(
        version=version,
        repo_root=tmp_path,
        dist_dir=dist_dir,
        ops_dir=ops_dir,
        dry_run=True,
        skip_canary=True,
        arena_pareto_receipt=_default_arena_leaf(),
        chaos_axis4_receipt=_default_chaos_leaf(),
        pc2_containment_cert=_default_pc2_leaf(),
        capsule_keyring=keyring,
        capsule_key_id=key_id,
    )
    ctrl = ReleaseTrainController(cfg, runner=_fake_build_runner)
    ctrl.commit_sha = "c" * 40

    ctrl.build_and_attest()
    assert ctrl.proof_capsule_path is not None
    cap_path = Path(ctrl.proof_capsule_path)
    assert cap_path.exists()

    # Publish gates pass when intact
    ctrl._verify_publish_gates()

    # Flip 1 byte in a native Blood binary -> publish gates must fail closed
    _flip_one_byte(dist_dir / NATIVE_BLOOD_BINARY_ASSETS[0])
    with pytest.raises(RuntimeError):
        ctrl._verify_publish_gates()
