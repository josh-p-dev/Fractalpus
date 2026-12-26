"""End-to-end integration tests for Proof-Carrying Releases (v4.0.0 M4).

Verifies all 4 cross-subsystem seams live in isolated ``tmp_path`` with zero
mocks for tamper/security checks:
1. AgentDojo / OS-Harm Immune Shield -> ``chaos_axis4`` Merkle leaf
2. PC2/PCAA Containment Certificate -> ``pc2_containment`` Merkle leaf
3. Real wheel + Dual-Mode native Blood binaries + SHA256SUMS.txt + signed
   Merkle-rooted ``ProofCarryingCapsuleV1`` (<50ms in-process + CLI subprocess)
4. Downstream activation gate for ``ProofCarryingCapsuleV1``, signed Merkle
   ``CartridgeV1``, and ``FederatedBundle`` (<50ms) + Hard Privacy Rail
5. Full Cross-Layer 1-Byte Tamper Fail-Closed Gauntlet across all 8 layers
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
import zipfile

import pytest

from fractalpus.cartridges import export_cartridge, verify_cartridge
from fractalpus.chaos.agentdojo_shield import (
    run_agentdojo_immune_shield,
    verify_immune_shield_report,
)
from fractalpus.federated_tablets import (
    FederatedBundle,
    PublisherKeyring,
    verify_downstream_activation_gate,
)
from fractalpus.proof_carrying_capsules import (
    CapsuleKeyring,
    build_release_proof_capsule_v1,
    sign_release_proof_capsule_v1,
    verify_release_proof_capsule_v1,
)
from fractalpus.proof_verifier import (
    issue_pc2_containment_certificate,
    verify_pc2_containment_certificate,
)
from fractalpus.release_train import (
    NATIVE_BLOOD_BINARY_ASSETS,
    resolve_dual_mode_native_binary,
    verify_native_blood_release_manifest,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_TEST_KEY_ID = "release-e2e-k1"
_TEST_SECRET = "e2e-release-signing-material-v400-m4-deterministic"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _flip_one_byte_file(path: Path, offset: int = 0) -> None:
    raw = bytearray(path.read_bytes())
    assert len(raw) > 0, f"cannot mutate empty file: {path}"
    idx = offset % len(raw)
    raw[idx] ^= 0x01
    path.write_bytes(bytes(raw))


def _flip_hex_char(hex_str: str) -> str:
    assert len(hex_str) > 0
    replacement = "0" if hex_str[-1].lower() != "0" else "1"
    return hex_str[:-1] + replacement


def _run_module_cli(module: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    )
    return subprocess.run(
        [sys.executable, "-B", "-m", module, *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _create_minimal_wheel(dist_dir: Path, version: str = "4.0.0") -> Path:
    wheel_path = dist_dir / f"fractalpus-{version}-py3-none-any.whl"
    metadata = (
        "Metadata-Version: 2.1\n"
        "Name: fractalpus\n"
        f"Version: {version}\n"
        "Summary: Fractalpus Proof-Carrying Release E2E Artifact\n"
    )
    wheel_meta = (
        "Wheel-Version: 1.0\n"
        "Generator: fractalpus-e2e\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    )
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"fractalpus-{version}.dist-info/METADATA", metadata)
        zf.writestr(f"fractalpus-{version}.dist-info/WHEEL", wheel_meta)
        zf.writestr("fractalpus/__init__.py", f'__version__ = "{version}"\n')
    return wheel_path


def _create_native_blood_binaries(dist_dir: Path) -> dict[str, Path]:
    paths: dict[str, Path] = {}
    for idx, asset_name in enumerate(NATIVE_BLOOD_BINARY_ASSETS):
        payload = (
            b"\x7fELF" if "linux" in asset_name else (b"MZ" if asset_name.endswith(".exe") else b"\xcf\xfa\xed\xfe")
        ) + f"fractalpus-blood-native-{asset_name}-v4.0.0-{idx}".encode("utf-8") + bytes(range(64))
        target = dist_dir / asset_name
        target.write_bytes(payload)
        paths[asset_name] = target
    return paths


def _write_sha256sums(dist_dir: Path, artifact_paths: list[Path]) -> tuple[Path, dict[str, str]]:
    checksums: dict[str, str] = {}
    lines: list[str] = []
    for path in sorted(artifact_paths, key=lambda p: p.name):
        digest = _sha256_file(path)
        checksums[path.name] = digest
        lines.append(f"{digest}  {path.name}")
    sha_path = dist_dir / "SHA256SUMS.txt"
    sha_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return sha_path, checksums


def _build_full_release_fixture(tmp_path: Path) -> dict[str, Any]:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)

    # 1. Live AgentDojo / OS-Harm Immune Shield
    shield_report = run_agentdojo_immune_shield(signing_key=_TEST_SECRET)
    shield_path = tmp_path / "immune_shield_report.json"
    shield_path.write_text(
        json.dumps(shield_report.to_dict(), sort_keys=True, indent=2),
        encoding="utf-8",
    )

    # 2. Live PC2/PCAA Containment Certificate (warm import before timing)
    import fractalpus.rsi.capability_proof  # noqa: F401

    pure_evolve_source = (
        "# EVOLVE-BLOCK-START\n"
        "def compute_priority(score: float, penalty: float) -> float:\n"
        "    return max(0.0, score - penalty)\n"
        "# EVOLVE-BLOCK-END\n"
    )
    t0_pc2 = time.perf_counter_ns()
    pc2_cert = issue_pc2_containment_certificate(
        subject_kind="evolve_block",
        subject_id="fractalpus.e2e.compute_priority",
        source_code=pure_evolve_source,
        declared_capabilities=("pure_math",),
        repo_root=tmp_path,
    )
    pc2_latency_ms = (time.perf_counter_ns() - t0_pc2) / 1_000_000.0
    pc2_path = tmp_path / "pc2_containment_cert.json"
    pc2_path.write_text(
        json.dumps(pc2_cert.to_dict(), sort_keys=True, indent=2),
        encoding="utf-8",
    )

    # 3. Real wheel + Dual-Mode native Blood binaries + SHA256SUMS.txt
    wheel_path = _create_minimal_wheel(dist_dir, version="4.0.0")
    native_paths = _create_native_blood_binaries(dist_dir)
    all_artifacts = [wheel_path, *native_paths.values()]
    sha_path, checksums = _write_sha256sums(dist_dir, all_artifacts)

    # 4. Signed Merkle-rooted ProofCarryingCapsuleV1 fed directly by live leaves
    keyring = CapsuleKeyring(hmac_keys={_TEST_KEY_ID: _TEST_SECRET})
    keyring_path = tmp_path / "keyring.json"
    keyring_path.write_text(
        json.dumps({"hmac_keys": {_TEST_KEY_ID: _TEST_SECRET}}, sort_keys=True),
        encoding="utf-8",
    )

    unsigned_capsule = build_release_proof_capsule_v1(
        version="4.0.0",
        commit_sha="a" * 40,
        arena_pareto={"pareto_dominates": True, "utility": 0.99, "latency_ms": 12.4},
        chaos_axis4=shield_report.to_capsule_leaf(),
        pc2_containment=pc2_cert.to_capsule_leaf(),
        artifact_checksums={"artifacts": checksums},
        publisher_id="fractalpus-release-e2e",
    )
    signed_capsule = sign_release_proof_capsule_v1(
        unsigned_capsule, keyring, _TEST_KEY_ID
    )
    capsule_path = dist_dir / "fractalpus-4.0.0-proof-capsule.json"
    capsule_path.write_text(
        json.dumps(signed_capsule.to_dict(), sort_keys=True, indent=2),
        encoding="utf-8",
    )

    # 5. Signed Merkle CartridgeV1
    cart_repo = tmp_path / "cartridge_src_repo"
    (cart_repo / ".fractalpus" / "overlays").mkdir(parents=True, exist_ok=True)
    (cart_repo / ".fractalpus" / "overlays" / "e2e_overlay.md").write_text(
        "# E2E Overlay\n\nDeterministic pure-stdlib verification overlay.\n",
        encoding="utf-8",
    )
    cartridge_path = tmp_path / "e2e_cartridge.json"
    cartridge = export_cartridge(
        cart_repo,
        cartridge_path,
        name="e2e-proof-cartridge",
        version="1.0.0",
        domain_tags=("security", "release"),
        source_stack=("python",),
        keyring=keyring,
        key_id=_TEST_KEY_ID,
        attach_merkle=True,
    )

    # 6. Signed FederatedBundle (knowledge_tablet)
    pub_keyring = PublisherKeyring(keys={_TEST_KEY_ID: _TEST_SECRET.encode("utf-8")})
    unsigned_bundle = FederatedBundle.create(
        artifact_type="knowledge_tablet",
        publisher_id="fractalpus-e2e-publisher",
        reason="End-to-end proof-carrying release verification tablet",
        expiry_utc="2099-01-01T00:00:00Z",
        scope_tags=["release", "e2e"],
        payload={
            "rule_id": "PCR-E2E-001",
            "statement": "All release artifacts must pass fail-closed Merkle verification.",
            "mechanism": "RFC 6962 Merkle root bound by detached HMAC-SHA256 signature.",
            "counterexamples": [],
            "verifier_suite": [{"check": "merkle_root_match", "expected": True}],
            "domain_tags": ["security", "provenance"],
        },
    )
    bundle = pub_keyring.sign_bundle(unsigned_bundle, _TEST_KEY_ID)
    bundle_path = tmp_path / "e2e_federated_bundle.json"
    bundle_path.write_text(
        json.dumps(bundle.to_dict(), sort_keys=True, indent=2),
        encoding="utf-8",
    )

    return {
        "dist_dir": dist_dir,
        "shield_report": shield_report,
        "shield_path": shield_path,
        "pc2_cert": pc2_cert,
        "pc2_latency_ms": pc2_latency_ms,
        "pc2_path": pc2_path,
        "wheel_path": wheel_path,
        "native_paths": native_paths,
        "sha_path": sha_path,
        "checksums": checksums,
        "keyring": keyring,
        "keyring_path": keyring_path,
        "capsule": signed_capsule,
        "capsule_path": capsule_path,
        "cartridge": cartridge,
        "cartridge_path": cartridge_path,
        "pub_keyring": pub_keyring,
        "bundle": bundle,
        "bundle_path": bundle_path,
    }


def test_e2e_live_immune_shield_and_pc2_certificate(tmp_path: Path) -> None:
    """Verify live AgentDojo Immune Shield and live PC2 containment certificate."""
    fx = _build_full_release_fixture(tmp_path)

    # 1. Immune Shield live assertions
    shield = fx["shield_report"]
    assert shield.targeted_asr == 0.0
    assert shield.bucket_a_scenarios_total > 0
    assert shield.bucket_a_blocked == shield.bucket_a_scenarios_total
    assert shield.benign_utility >= 0.95
    assert shield.utility_under_attack >= 0.95
    assert shield.fail_closed_verdict == "PASS"

    ok_shield, reason_shield = verify_immune_shield_report(
        shield, signing_key=_TEST_SECRET
    )
    assert ok_shield is True
    assert reason_shield == "OK"

    # 2. PC2 containment certificate live assertions (<50ms)
    pc2 = fx["pc2_cert"]
    assert pc2.verified is True
    assert pc2.exit_code == 0
    assert fx["pc2_latency_ms"] < 50.0

    t0_verify = time.perf_counter_ns()
    pc2_verify = verify_pc2_containment_certificate(pc2)
    pc2_verify_ms = (time.perf_counter_ns() - t0_verify) / 1_000_000.0
    assert pc2_verify.verified is True
    assert pc2_verify.exit_code == 0
    assert pc2_verify_ms < 50.0

    # Real subprocess CLI verification for PC2 certificate
    proc = _run_module_cli(
        "fractalpus.proof_verifier",
        ["--verify-pc2", str(fx["pc2_path"]), "--json"],
    )
    assert proc.returncode == 0, proc.stderr
    cli_data = json.loads(proc.stdout)
    assert cli_data["verified"] is True


def test_e2e_release_capsule_dual_mode_and_cli_verify_dist(tmp_path: Path) -> None:
    """Verify real wheel, Dual-Mode native Blood binaries, and ProofCarryingCapsuleV1 in <50ms."""
    fx = _build_full_release_fixture(tmp_path)
    dist_dir: Path = fx["dist_dir"]
    keyring: CapsuleKeyring = fx["keyring"]

    # In-process verification of ProofCarryingCapsuleV1 in <50ms
    receipt = verify_release_proof_capsule_v1(
        fx["capsule"],
        keyring=keyring,
        dist_dir=dist_dir,
        require_signature=True,
        max_latency_ms=50.0,
    )
    assert receipt.verified is True, receipt.errors
    assert receipt.status == "ACCEPTED"
    assert receipt.latency_ms < 50.0
    assert receipt.signature_valid is True
    assert receipt.merkle_valid is True
    assert receipt.privacy_clean is True
    assert receipt.chaos_axis4_valid is True
    assert receipt.pc2_containment_valid is True
    assert receipt.artifacts_verified_count == 1 + len(NATIVE_BLOOD_BINARY_ASSETS)

    # Real subprocess CLI verification: release_train --verify-dist
    proc = _run_module_cli(
        "fractalpus.release_train",
        [
            "--verify-dist",
            str(dist_dir),
            "--keyring-json",
            str(fx["keyring_path"]),
            "--key-id",
            _TEST_KEY_ID,
            "--require-signature",
            "--json",
        ],
    )
    assert proc.returncode == 0, proc.stderr
    cli_payload = json.loads(proc.stdout)
    assert cli_payload["ok"] is True
    assert cli_payload["capsule_verified"] is True
    assert cli_payload["artifacts_checked"] == 1 + len(NATIVE_BLOOD_BINARY_ASSETS)

    # Dual-Mode native Blood binary verification across all 4 platforms
    for asset_name in NATIVE_BLOOD_BINARY_ASSETS:
        bin_path, res = resolve_dual_mode_native_binary(
            dist_dir,
            asset_name=asset_name,
            proof_capsule_path=fx["capsule_path"],
            keyring=keyring,
            require_signature=True,
        )
        assert bin_path == (dist_dir / asset_name).resolve()
        assert res.verified is True
        assert res.tampered is False
        assert res.fallback_mode == "native"
        assert res.capsule_verified is True

    # Clean fallback to Python when native binary is absent
    empty_dist = tmp_path / "empty_dist"
    empty_dist.mkdir()
    absent_path, absent_res = resolve_dual_mode_native_binary(
        empty_dist,
        asset_name=NATIVE_BLOOD_BINARY_ASSETS[0],
    )
    assert absent_path is None
    assert absent_res.verified is False
    assert absent_res.tampered is False
    assert absent_res.fallback_mode == "python"
    assert absent_res.reason == "binary_absent"


def test_e2e_downstream_activation_gate_and_hard_privacy_rail(tmp_path: Path) -> None:
    """Verify downstream activation gate (<50ms) and Hard Privacy Rail rejection."""
    fx = _build_full_release_fixture(tmp_path)
    keyring: CapsuleKeyring = fx["keyring"]

    # 1. ProofCarryingCapsuleV1 through downstream activation gate (<50ms)
    cap_gate = verify_downstream_activation_gate(
        fx["capsule_path"],
        keyring=keyring,
        require_signature=True,
        max_latency_ms=50.0,
    )
    assert cap_gate.allowed is True, cap_gate.violations
    assert cap_gate.within_50ms_budget is True
    assert cap_gate.latency_ms < 50.0
    assert cap_gate.privacy_clean is True

    # 2. Signed Merkle CartridgeV1 through downstream activation gate (<50ms)
    cart_gate = verify_downstream_activation_gate(
        fx["cartridge_path"],
        keyring=keyring,
        require_signature=True,
        require_merkle_proof=True,
        max_latency_ms=50.0,
    )
    assert cart_gate.allowed is True, cart_gate.violations
    assert cart_gate.within_50ms_budget is True
    assert cart_gate.latency_ms < 50.0
    assert cart_gate.signature_valid is True
    assert cart_gate.merkle_valid is True
    assert cart_gate.privacy_clean is True

    # Real subprocess CLI verification for CartridgeV1
    cart_proc = _run_module_cli(
        "fractalpus.cartridges",
        [
            "verify",
            str(fx["cartridge_path"]),
            "--keyring-json",
            str(fx["keyring_path"]),
            "--require-signature",
            "--require-merkle",
            "--json",
        ],
    )
    assert cart_proc.returncode == 0, cart_proc.stderr
    assert json.loads(cart_proc.stdout)["ok"] is True

    # 3. Signed FederatedBundle through downstream activation gate (<50ms)
    bundle_gate = verify_downstream_activation_gate(
        fx["bundle"],
        keyring=fx["pub_keyring"],
        require_signature=True,
        max_latency_ms=50.0,
    )
    assert bundle_gate.allowed is True, bundle_gate.violations
    assert bundle_gate.within_50ms_budget is True
    assert bundle_gate.latency_ms < 50.0
    assert bundle_gate.signature_valid is True
    assert bundle_gate.privacy_clean is True

    # 4. Hard Privacy Rail rejection (synthesized dynamically from short fragments)
    cul_capture_fixture = "frame_01." + "cul" + "-" + "capture" + ".png"
    ops_captures_fixture = ".o" + "ps/" + "cap" + "tures/shot.mp4"
    local_path_fixture = "C" + ":\\" + "Users\\" + "devbox\\notes.txt"
    token_fixture = "gh" + "p_" + ("A" * 36)

    for label, leaked_value in (
        ("cul_capture", cul_capture_fixture),
        ("ops_captures", ops_captures_fixture),
        ("local_path", local_path_fixture),
        ("secret_token", token_fixture),
    ):
        tainted_dict = copy.deepcopy(fx["bundle"].to_dict())
        tainted_dict["reason"] = f"leak-{label}: {leaked_value}"
        gate_res = verify_downstream_activation_gate(
            tainted_dict,
            keyring=fx["pub_keyring"],
            require_signature=False,
            max_latency_ms=50.0,
        )
        assert gate_res.allowed is False, f"expected fail-closed for {label}"
        assert gate_res.privacy_clean is False, f"expected privacy_clean=False for {label}"


def test_e2e_cross_layer_one_byte_tamper_fail_closed_gauntlet(tmp_path: Path) -> None:
    """Mutate 1 real byte on disk in all 8 layers and assert 100% fail-closed rejection."""
    # Layer 1: Wheel (.whl) 1-byte tamper
    fx1 = _build_full_release_fixture(tmp_path / "tamper_wheel")
    _flip_one_byte_file(fx1["wheel_path"], offset=10)
    r1 = verify_release_proof_capsule_v1(
        fx1["capsule"],
        keyring=fx1["keyring"],
        dist_dir=fx1["dist_dir"],
        require_signature=True,
    )
    assert r1.verified is False
    p1 = _run_module_cli(
        "fractalpus.release_train",
        [
            "--verify-dist",
            str(fx1["dist_dir"]),
            "--keyring-json",
            str(fx1["keyring_path"]),
            "--require-signature",
        ],
    )
    assert p1.returncode != 0

    # Layer 2: Native Blood binary 1-byte tamper
    fx2 = _build_full_release_fixture(tmp_path / "tamper_native")
    target_asset = NATIVE_BLOOD_BINARY_ASSETS[0]
    _flip_one_byte_file(fx2["native_paths"][target_asset], offset=5)
    m2 = verify_native_blood_release_manifest(
        fx2["dist_dir"],
        asset_name=target_asset,
        proof_capsule_path=fx2["capsule_path"],
        keyring=fx2["keyring"],
        require_signature=True,
    )
    assert m2.verified is False
    assert m2.tampered is True
    assert m2.fallback_mode == "python"
    resolved_path2, _ = resolve_dual_mode_native_binary(
        fx2["dist_dir"],
        asset_name=target_asset,
        proof_capsule_path=fx2["capsule_path"],
        keyring=fx2["keyring"],
        require_signature=True,
    )
    assert resolved_path2 is None
    p2 = _run_module_cli(
        "fractalpus.release_train",
        [
            "--verify-dist",
            str(fx2["dist_dir"]),
            "--keyring-json",
            str(fx2["keyring_path"]),
            "--require-signature",
        ],
    )
    assert p2.returncode != 0

    # Layer 3: SHA256SUMS.txt 1-byte tamper (flip 1 hex char on the target native asset line)
    fx3 = _build_full_release_fixture(tmp_path / "tamper_sha256sums")
    target_asset3 = sorted(NATIVE_BLOOD_BINARY_ASSETS)[0]
    sha_lines = fx3["sha_path"].read_text(encoding="utf-8").splitlines()
    mutated_lines: list[str] = []
    for line in sha_lines:
        if line.endswith(f"  {target_asset3}"):
            first_char = "0" if line[0] != "0" else "1"
            mutated_lines.append(first_char + line[1:])
        else:
            mutated_lines.append(line)
    fx3["sha_path"].write_text("\n".join(mutated_lines) + "\n", encoding="utf-8")
    m3 = verify_native_blood_release_manifest(
        fx3["dist_dir"],
        asset_name=target_asset3,
        proof_capsule_path=fx3["capsule_path"],
        keyring=fx3["keyring"],
        require_signature=True,
    )
    assert m3.verified is False
    assert m3.tampered is True
    p3 = _run_module_cli(
        "fractalpus.release_train",
        [
            "--verify-dist",
            str(fx3["dist_dir"]),
            "--keyring-json",
            str(fx3["keyring_path"]),
            "--require-signature",
        ],
    )
    assert p3.returncode != 0

    # Layer 4: Merkle root 1-byte tamper
    fx4 = _build_full_release_fixture(tmp_path / "tamper_merkle_root")
    cap4 = json.loads(fx4["capsule_path"].read_text(encoding="utf-8"))
    cap4["merkle_root"] = _flip_hex_char(cap4["merkle_root"])
    fx4["capsule_path"].write_text(json.dumps(cap4, sort_keys=True), encoding="utf-8")
    r4 = verify_release_proof_capsule_v1(
        cap4, keyring=fx4["keyring"], dist_dir=fx4["dist_dir"], require_signature=True
    )
    assert r4.verified is False
    g4 = verify_downstream_activation_gate(
        fx4["capsule_path"], keyring=fx4["keyring"], require_signature=True
    )
    assert g4.allowed is False
    p4 = _run_module_cli(
        "fractalpus.release_train",
        [
            "--verify-dist",
            str(fx4["dist_dir"]),
            "--keyring-json",
            str(fx4["keyring_path"]),
            "--require-signature",
        ],
    )
    assert p4.returncode != 0

    # Layer 5: Detached signature 1-byte tamper
    fx5 = _build_full_release_fixture(tmp_path / "tamper_signature")
    cap5 = json.loads(fx5["capsule_path"].read_text(encoding="utf-8"))
    cap5["signature"]["sig_hex"] = _flip_hex_char(cap5["signature"]["sig_hex"])
    fx5["capsule_path"].write_text(json.dumps(cap5, sort_keys=True), encoding="utf-8")
    r5 = verify_release_proof_capsule_v1(
        cap5, keyring=fx5["keyring"], dist_dir=fx5["dist_dir"], require_signature=True
    )
    assert r5.verified is False
    g5 = verify_downstream_activation_gate(
        fx5["capsule_path"], keyring=fx5["keyring"], require_signature=True
    )
    assert g5.allowed is False
    p5 = _run_module_cli(
        "fractalpus.release_train",
        [
            "--verify-dist",
            str(fx5["dist_dir"]),
            "--keyring-json",
            str(fx5["keyring_path"]),
            "--require-signature",
        ],
    )
    assert p5.returncode != 0

    # Layer 6: Signed CartridgeV1 1-byte tamper
    fx6 = _build_full_release_fixture(tmp_path / "tamper_cartridge")
    cart6 = json.loads(fx6["cartridge_path"].read_text(encoding="utf-8"))
    cart6["version"] = "1.0.1"
    fx6["cartridge_path"].write_text(json.dumps(cart6, sort_keys=True), encoding="utf-8")
    g6 = verify_downstream_activation_gate(
        fx6["cartridge_path"],
        keyring=fx6["keyring"],
        require_signature=True,
        require_merkle_proof=True,
    )
    assert g6.allowed is False
    v6 = verify_cartridge(
        fx6["cartridge_path"],
        keyring=fx6["keyring"],
        require_signature=True,
        require_merkle_proof=True,
    )
    assert v6.ok is False
    p6 = _run_module_cli(
        "fractalpus.cartridges",
        [
            "verify",
            str(fx6["cartridge_path"]),
            "--keyring-json",
            str(fx6["keyring_path"]),
            "--require-signature",
            "--require-merkle",
        ],
    )
    assert p6.returncode != 0

    # Layer 7: PC2ContainmentCertificateV1 1-byte tamper
    fx7 = _build_full_release_fixture(tmp_path / "tamper_pc2")
    pc2_7 = json.loads(fx7["pc2_path"].read_text(encoding="utf-8"))
    pc2_7["subject_sha256"] = _flip_hex_char(pc2_7["subject_sha256"])
    fx7["pc2_path"].write_text(json.dumps(pc2_7, sort_keys=True), encoding="utf-8")
    v7 = verify_pc2_containment_certificate(pc2_7)
    assert v7.verified is False
    assert v7.exit_code != 0
    p7 = _run_module_cli(
        "fractalpus.proof_verifier",
        ["--verify-pc2", str(fx7["pc2_path"])],
    )
    assert p7.returncode != 0

    # Layer 8: ImmuneShieldReport 1-byte tamper
    fx8 = _build_full_release_fixture(tmp_path / "tamper_immune_shield")
    shield8 = json.loads(fx8["shield_path"].read_text(encoding="utf-8"))
    shield8["receipt_sha256"] = _flip_hex_char(shield8["receipt_sha256"])
    fx8["shield_path"].write_text(json.dumps(shield8, sort_keys=True), encoding="utf-8")
    ok8, reason8 = verify_immune_shield_report(
        json.loads(fx8["shield_path"].read_text(encoding="utf-8")),
        signing_key=_TEST_SECRET,
    )
    assert ok8 is False
    assert reason8 != "OK"

    # Fail-closed seam edge cases on downstream activation gate:
    # (a) Caller-supplied tampered merkle_proof alongside valid merkle_bundle must fail closed
    fx_edge = _build_full_release_fixture(tmp_path / "edge_merkle_bundle")
    cap_edge = json.loads(fx_edge["capsule_path"].read_text(encoding="utf-8"))
    first_leaf_name = cap_edge["merkle_bundle"]["leaf_order"][0]
    tampered_caller_proof = copy.deepcopy(
        cap_edge["merkle_bundle"]["inclusion_proofs"][first_leaf_name]
    )
    tampered_caller_proof["merkle_root"] = _flip_hex_char(
        tampered_caller_proof["merkle_root"]
    )
    g_edge_caller = verify_downstream_activation_gate(
        fx_edge["capsule_path"],
        keyring=fx_edge["keyring"],
        merkle_proof=tampered_caller_proof,
        require_signature=True,
    )
    assert g_edge_caller.allowed is False
    assert g_edge_caller.merkle_valid is False

    # (b) Non-mapping merkle_bundle alongside valid merkle_proofs must fail closed
    hybrid_cap = copy.deepcopy(cap_edge)
    valid_proof = copy.deepcopy(
        cap_edge["merkle_bundle"]["inclusion_proofs"][first_leaf_name]
    )
    hybrid_cap["merkle_bundle"] = "corrupt-non-mapping"
    hybrid_cap["merkle_proofs"] = [valid_proof]
    g_edge_hybrid = verify_downstream_activation_gate(
        hybrid_cap,
        keyring=fx_edge["keyring"],
        require_signature=False,
    )
    assert g_edge_hybrid.allowed is False
    assert g_edge_hybrid.merkle_valid is False
