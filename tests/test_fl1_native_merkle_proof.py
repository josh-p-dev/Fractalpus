"""Tests for FL-1 #8966: Pure-Blood S0 SHA-384 Merkle inclusion-proof verifier crate."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.merkle_provenance.merkle_audit_ledger import (
    MerkleAuditLedger,
    hash_audit_node,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
CRATE_DIR = NATIVE_ROOT / "merkle_proof_s0"
WORKSPACE_FILE = NATIVE_ROOT / "workspace.blood"
CLI_PKG_FILE = NATIVE_ROOT / "cli" / "package.blood"
CLI_HEALTH_FILE = NATIVE_ROOT / "cli" / "health.blood"
CLI_MAIN_FILE = NATIVE_ROOT / "cli" / "main.blood"
LOCATOR_SCRIPT = NATIVE_ROOT / "toolchain" / "blood_locator.py"


def _find_blood() -> str | None:
    if not LOCATOR_SCRIPT.is_file():
        return None
    proc = subprocess.run(
        [sys.executable, "-B", str(LOCATOR_SCRIPT), "--tool", "blood"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    path = proc.stdout.strip()
    return path if path and Path(path).is_file() else None


def _run_blood_cmd(blood: str, args: list[str], stdin_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    cmd = [blood]
    db_path = os.environ.get("FRACTALPUS_BLOOD_DB")
    if db_path:
        cmd.extend(["--db", db_path])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        cwd=str(CRATE_DIR),
        input=stdin_bytes,
        capture_output=True,
        check=False,
    )


def _find_release_binary() -> Path | None:
    candidates = [
        CRATE_DIR / "target" / "release" / "merkle_proof_s0.exe",
        CRATE_DIR / "target" / "release" / "merkle_proof_s0",
        CRATE_DIR / "merkle_proof_s0.exe",
        CRATE_DIR / "merkle_proof_s0",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _flip_one_bit_hex(digest: str) -> str:
    raw = bytearray(bytes.fromhex(digest))
    raw[0] ^= 0x01
    return raw.hex()


@pytest.fixture(scope="module")
def binary_path() -> Path:
    existing = _find_release_binary()
    if existing is not None:
        return existing
    blood = _find_blood()
    if blood is None:
        pytest.skip("blood toolchain not installed")
    proc = _run_blood_cmd(blood, ["build", "--release"])
    if proc.returncode != 0:
        pytest.fail(
            f"blood build --release failed ({proc.returncode}):\n"
            f"stdout={proc.stdout.decode(errors='replace')}\n"
            f"stderr={proc.stderr.decode(errors='replace')}"
        )
    built = _find_release_binary()
    if built is None:
        pytest.fail("blood build --release succeeded but binary was not found")
    return built


def test_crate_structure_and_registration() -> None:
    assert (CRATE_DIR / ".gitignore").is_file()
    assert (CRATE_DIR / "package.blood").is_file()
    assert (CRATE_DIR / "src" / "sha384.blood").is_file()
    assert (CRATE_DIR / "src" / "verify.blood").is_file()
    assert (CRATE_DIR / "src" / "main.blood").is_file()
    assert (CRATE_DIR / "tests" / "merkle_proof_s0_tests.blood").is_file()

    ws_text = WORKSPACE_FILE.read_text(encoding="utf-8")
    assert '"merkle_proof_s0"' in ws_text

    cli_pkg_text = CLI_PKG_FILE.read_text(encoding="utf-8")
    assert 'name: "merkle_proof_s0"' in cli_pkg_text
    assert 'path: "../merkle_proof_s0"' in cli_pkg_text

    cli_health_text = CLI_HEALTH_FILE.read_text(encoding="utf-8")
    assert '"merkle_proof_s0"' in cli_health_text

    cli_main_text = CLI_MAIN_FILE.read_text(encoding="utf-8")
    assert "smoke_merkle_proof_s0()" in cli_main_text


def test_version_and_self_test(binary_path: Path) -> None:
    ver = subprocess.run([str(binary_path), "--version"], capture_output=True, text=True, check=False)
    assert ver.returncode == 0
    assert ver.stdout.strip() == "merkle_proof_s0 0.1.0"

    st = subprocess.run([str(binary_path), "self-test"], capture_output=True, text=True, check=False)
    assert st.returncode == 0
    payload = json.loads(st.stdout)
    assert payload == {
        "ok": True,
        "crate": "merkle_proof_s0",
        "version": "0.1.0",
        "digest_alg": "sha384",
        "digest_hex_len": 96,
    }


def test_hash_node_parity_with_python_ledger(binary_path: Path) -> None:
    left = hashlib.sha384(b"\x00left-event").hexdigest()
    right = hashlib.sha384(b"\x00right-event").hexdigest()
    expected = hash_audit_node(left, right)

    proc = subprocess.run(
        [str(binary_path), "hash-node", left, right],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == expected

    # Invalid uppercase / short digest must fail closed
    bad_proc = subprocess.run(
        [str(binary_path), "hash-node", left.upper(), right],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode == 1


@pytest.mark.parametrize("tree_size", [1, 2, 3, 5, 8, 16])
def test_inclusion_proof_parity_across_tree_sizes(binary_path: Path, tree_size: int) -> None:
    ledger = MerkleAuditLedger()
    for i in range(tree_size):
        ledger.append_event({"seq": i, "action": f"evt-{i}", "ok": True}, persist=False)
    root = ledger.root_hash()

    check_indices = sorted({0, tree_size // 2, tree_size - 1})
    for idx in check_indices:
        proof = ledger.generate_inclusion_proof(idx)
        payload = proof.to_dict()
        payload["expected_root_sha384"] = root

        proc = subprocess.run(
            [str(binary_path), "verify-json"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"failed for size={tree_size} idx={idx}: {proc.stdout} {proc.stderr}"
        resp = json.loads(proc.stdout)
        assert resp["ok"] is True
        assert resp["computed_root"] == root
        assert resp["expected_root"] == root
        assert resp["tree_size"] == tree_size
        assert resp["index"] == idx
        assert resp["depth"] == len(proof.siblings)


def test_verify_file_and_fail_closed_tamper_cases(binary_path: Path, tmp_path: Path) -> None:
    ledger = MerkleAuditLedger()
    for i in range(5):
        ledger.append_event({"seq": i, "kind": "audit"}, persist=False)
    root = ledger.root_hash()
    valid_proof = ledger.generate_inclusion_proof(2).to_dict()
    valid_proof["expected_root_sha384"] = root

    proof_file = tmp_path / "proof.json"
    proof_file.write_text(json.dumps(valid_proof), encoding="utf-8")
    ok_file = subprocess.run(
        [str(binary_path), "verify", str(proof_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_file.returncode == 0
    assert json.loads(ok_file.stdout)["ok"] is True

    # 1. 1-bit flipped leaf hash
    tampered_leaf = dict(valid_proof)
    tampered_leaf["leaf_hash"] = _flip_one_bit_hex(valid_proof["leaf_hash"])

    # 2. 1-bit flipped sibling hash
    tampered_sib = dict(valid_proof)
    sibs = [list(s) for s in valid_proof["siblings"]]
    sibs[0][1] = _flip_one_bit_hex(sibs[0][1])
    tampered_sib["siblings"] = sibs

    # 3. Wrong expected root
    wrong_root = dict(valid_proof)
    wrong_root["expected_root_sha384"] = _flip_one_bit_hex(root)

    # 4. Invalid sibling side
    bad_side = dict(valid_proof)
    bad_sibs = [list(s) for s in valid_proof["siblings"]]
    bad_sibs[0][0] = "middle"
    bad_side["siblings"] = bad_sibs

    # 5. Uppercase hex leaf digest
    upper_hex = dict(valid_proof)
    upper_hex["leaf_hash"] = valid_proof["leaf_hash"].upper()

    # 6. Short hex leaf digest
    short_hex = dict(valid_proof)
    short_hex["leaf_hash"] = "deadbeef"

    # 7. Wrong digest_alg
    bad_alg = dict(valid_proof)
    bad_alg["digest_alg"] = "sha256"

    # 8. Out-of-bounds index
    bad_bounds = dict(valid_proof)
    bad_bounds["index"] = 5

    # 9. Empty siblings for tree_size > 1
    empty_sibs = dict(valid_proof)
    empty_sibs["siblings"] = []

    # 10. Negative index
    neg_index = dict(valid_proof)
    neg_index["index"] = -1

    # 11. Mismatched merkle_root vs expected_root_sha384
    mismatch_root = dict(valid_proof)
    mismatch_root["merkle_root"] = _flip_one_bit_hex(root)

    # 12. Missing required field
    missing_field = dict(valid_proof)
    del missing_field["tree_size"]

    cases = [
        ("tampered_leaf", json.dumps(tampered_leaf)),
        ("tampered_sib", json.dumps(tampered_sib)),
        ("wrong_root", json.dumps(wrong_root)),
        ("bad_side", json.dumps(bad_side)),
        ("upper_hex", json.dumps(upper_hex)),
        ("short_hex", json.dumps(short_hex)),
        ("bad_alg", json.dumps(bad_alg)),
        ("bad_bounds", json.dumps(bad_bounds)),
        ("empty_sibs", json.dumps(empty_sibs)),
        ("neg_index", json.dumps(neg_index)),
        ("mismatch_root", json.dumps(mismatch_root)),
        ("missing_field", json.dumps(missing_field)),
        ("empty_obj", "{}"),
        ("bad_json", "not-json"),
    ]
    for name, raw in cases:
        proc = subprocess.run(
            [str(binary_path), "verify-json"],
            input=raw,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 1, f"expected fail-closed exit 1 for {name}, got {proc.returncode}: {proc.stdout}"
        resp = json.loads(proc.stdout)
        assert resp["ok"] is False, f"expected ok=False for {name}"
