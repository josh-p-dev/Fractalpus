"""Blood 2E Oracle/RSI SHA-256, Canonical JSON, Capsule & Merkle parity tests."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
ORACLE_RSI_DIR = REPO_ROOT / "fractalpus-native" / "oracle_rsi"
BLOOD_CALLS: list[dict[str, Any]] = []
DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")

BRIDGE_MAIN_BLOOD = """\
namespace oracle_rsi

priv fn write_stdout(text: str) needs { std.sys.Stdio } {
    try {
        std.sys.Stdio.write_out(std.bytes.of_str(text).view_of())?
    } catch {
        std.sys.IoError { .. } => std.sys.Stdio.eprintln("stdout_write_failed"),
    }
}

priv fn run_bridge(args: Vec<str>) -> u8 needs { std.sys.Fs, std.sys.Stdio, std.sys.Random } {
    if args.len() < 2u64 {
        std.sys.Stdio.eprintln("usage: bridge <sha256|canon|verify> <in_file>")
        return 2u8
    }
    let cmd = args[0]
    let in_path = args[1]
    let content = try {
        std.sys.Fs.read_text(in_path)?
    } catch {
        std.sys.IoError { .. } => {
            std.sys.Stdio.eprintln("read_failed")
            return 1u8
        },
        std.Malformed { .. } => {
            std.sys.Stdio.eprintln("malformed_utf8")
            return 1u8
        },
    }
    if cmd == "sha256" {
        write_stdout(sha256_str_hex(content))
        return 0u8
    }
    if cmd == "canon" {
        let out = try {
            canonical_json(content)?
        } catch {
            std.sys.IoError { .. } => return 3u8,
            NotFound { .. } => return 3u8,
            std.json.Bad { .. } => {
                std.sys.Stdio.eprintln("json_bad")
                return 3u8
            },
        }
        write_stdout(out)
        return 0u8
    }
    if cmd == "verify" {
        write_stdout(verify_capsule_json(content))
        return 0u8
    }
    std.sys.Stdio.eprintln("unknown_cmd")
    2u8
}

pub fn main() -> u8 needs { std.sys.Env, std.sys.Fs, std.sys.Stdio, std.sys.Random } {
    let args = std.os.args()
    run_bridge(args)
}
"""


def _discover_blood_bin() -> Path | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    which_bin = shutil.which("blood")
    if which_bin:
        p = Path(which_bin)
        if p.is_file():
            return p
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


def _copy_oracle_rsi_package(
    dest_dir: Path, blood_bin: Path, tmp_db: Path, *, exclude_main: bool = False
) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    for blood_file in sorted(ORACLE_RSI_DIR.glob("*.blood")):
        if exclude_main and blood_file.name == "main.blood":
            continue
        shutil.copy2(blood_file, dest_dir / blood_file.name)
    lint_cfg = ORACLE_RSI_DIR / "blood-lint.json"
    if lint_cfg.is_file():
        shutil.copy2(lint_cfg, dest_dir / "blood-lint.json")
    lock_src = ORACLE_RSI_DIR / "package.lock"
    if lock_src.is_file():
        shutil.copy2(lock_src, dest_dir / "package.lock")
    else:
        # Blood 0.0.23 rejects --db for storeless pkg commands. Keep the same
        # isolated BLOOD_DB on that retry and propagate all other lock failures.
        for flags in (["--db", str(tmp_db)], []):
            res = subprocess.run(
                [str(blood_bin), *flags, "pkg", "lock", "--offline"],
                env={**os.environ, "BLOOD_DB": str(tmp_db)},
                cwd=str(dest_dir),
                capture_output=True,
                text=True,
                timeout=60,
            )
            BLOOD_CALLS.append({"cmd": res.args, "returncode": res.returncode})
            if res.returncode != 2 or "because it does not open a store" not in res.stderr:
                break
        if res.returncode != 0:
            pytest.fail(
                f"blood pkg lock --offline failed (rc={res.returncode}):\n"
                f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
            )


def _flip_first_hex_nibble(hex_digest: str) -> str:
    first = hex_digest[0].lower()
    replacement = "1" if first == "0" else "0"
    return replacement + hex_digest[1:]


def _build_simple_merkle_proof(
    leaves: list[str],
    target_idx: int,
    mode: str,
) -> dict[str, Any]:
    """Compute a Merkle inclusion proof in Python for 'colon' or 'raw' modes."""
    assert mode in ("colon", "raw")
    sep = b":" if mode == "colon" else b""
    level = [hashlib.sha256(leaf.encode("utf-8")).hexdigest() for leaf in leaves]
    idx = target_idx
    siblings: list[list[str]] = []

    while len(level) > 1:
        next_level: list[str] = []
        for i in range(0, len(level), 2):
            left = level[i]
            right = level[i + 1] if i + 1 < len(level) else left
            parent = hashlib.sha256(left.encode("ascii") + sep + right.encode("ascii")).hexdigest()
            next_level.append(parent)
            if i == idx or i + 1 == idx:
                if i == idx:
                    siblings.append(["right", right])
                else:
                    siblings.append(["left", left])
        idx //= 2
        level = next_level

    return {
        "leaf_hash": hashlib.sha256(leaves[target_idx].encode("utf-8")).hexdigest(),
        "merkle_root": level[0],
        "siblings": siblings,
        "merkle_mode": mode,
    }


def _run_bridge(bridge_bin: Path, cmd: str, payload: str, tmp_path: Path, name: str) -> str:
    in_file = tmp_path / f"{name}.in"
    in_file.write_bytes(payload.encode("utf-8"))
    res = subprocess.run(
        [str(bridge_bin), cmd, str(in_file)],
        capture_output=True,
        text=False,
        timeout=30,
    )
    if res.returncode != 0:
        pytest.fail(
            f"bridge {cmd} failed (rc={res.returncode}):\n"
            f"STDOUT:\n{res.stdout.decode('utf-8', errors='replace')}\n"
            f"STDERR:\n{res.stderr.decode('utf-8', errors='replace')}"
        )
    return res.stdout.decode("utf-8")


def _make_valid_capsule_dict() -> dict[str, Any]:
    from fractalpus.proof_carrying_capsules import (
        _canonical_capsule_id,
        build_proof_capsule,
    )

    cap = build_proof_capsule(
        publisher_id="publisher-alpha",
        primitives=[
            {
                "primitive_id": "prim-add-1",
                "name": "add_one",
                "body": {"op": "add", "args": [{"op": "var", "name": "x"}, {"op": "const", "value": 1}]},
            }
        ],
        proof_certificate={
            "kind": "unit-witness",
            "golden_vectors": [{"primitive_id": "prim-add-1", "inputs": {"x": 2}, "expected": 3}],
        },
        created_utc="2026-01-01T00:00:00Z",
        expiry_utc="2027-01-01T00:00:00Z",
        leakage_attestation_digest="0" * 64,
    )
    cap_dict = cap.to_dict()
    assert cap_dict["capsule_id"] == _canonical_capsule_id(cap.canonical_body())
    return cap_dict


# ---------------------------------------------------------------------------
# 1. Static hazard-guard contract tests (always run even without Blood binary)
# ---------------------------------------------------------------------------


def test_package_blood_declares_verify_and_random_capability() -> None:
    pkg_path = ORACLE_RSI_DIR / "package.blood"
    assert pkg_path.is_file(), f"Missing {pkg_path}"
    text = pkg_path.read_text(encoding="utf-8")
    assert 'name: "oracle_rsi"' in text
    assert 'entry: "oracle_rsi.main"' in text
    assert 'name: "verify"' in text
    assert "caps: [.Env, .Fs, .Random, .Stdio]" in text
    assert ".Db" not in text
    assert "std.Unsafe" not in text


def test_zero_banned_hazards_in_oracle_rsi_blood_sources() -> None:
    blood_files = sorted(ORACLE_RSI_DIR.glob("*.blood"))
    assert blood_files, f"No .blood files found in {ORACLE_RSI_DIR}"
    banned_tokens = ("std.Unsafe", "std.crypto", "pkg/merkle")
    violations: list[str] = []
    for path in blood_files:
        content = path.read_text(encoding="utf-8")
        for token in banned_tokens:
            if token in content:
                violations.append(f"{path.name}: contains banned token {token!r}")
    assert not violations, "\n".join(violations)


def test_secure_map_used_in_sha256_capsule() -> None:
    path = ORACLE_RSI_DIR / "sha256_capsule.blood"
    assert path.is_file(), f"Missing {path}"
    content = path.read_text(encoding="utf-8")
    assert "Random.Fixed" not in content
    assert "std.SecureMap" in content, "sha256_capsule.blood must use std.SecureMap"


def test_pure_python_capsule_and_merkle_modules_importable() -> None:
    import fractalpus.merkle_provenance.ledger as ledger_mod
    import fractalpus.proof_carrying_capsules as capsule_mod

    assert capsule_mod is not None
    assert ledger_mod is not None
    assert callable(capsule_mod.build_proof_capsule)
    assert callable(capsule_mod._canonical_capsule_id)
    assert callable(ledger_mod.build_release_merkle_tree)


# ---------------------------------------------------------------------------
# 2. Blood CLI check, lint (0 findings), and test (>= 14 passed)
# ---------------------------------------------------------------------------


def test_oracle_rsi_blood_check_lint_and_tests(tmp_path: Path) -> None:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    pkg_dir = tmp_path / "oracle_rsi"
    tmp_db = tmp_path / "blood_cache.db"
    _copy_oracle_rsi_package(pkg_dir, blood_bin, tmp_db, exclude_main=True)

    try:
        check_res = subprocess.run(
            [str(blood_bin), "check", "--db", str(tmp_db)],
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert check_res.returncode == 0, (
            f"blood check failed (rc={check_res.returncode}):\n"
            f"STDOUT:\n{check_res.stdout}\nSTDERR:\n{check_res.stderr}"
        )

        lint_res = subprocess.run(
            [str(blood_bin), "lint", "--db", str(tmp_db)],
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            timeout=180,
        )
        lint_combined = lint_res.stdout + "\n" + lint_res.stderr
        assert lint_res.returncode == 0, (
            f"blood lint failed (rc={lint_res.returncode}):\n{lint_combined}"
        )
        if "0 lint findings" not in lint_combined:
            lint_json_res = subprocess.run(
                [str(blood_bin), "lint", "--json", "--db", str(tmp_db)],
                cwd=str(pkg_dir),
                capture_output=True,
                text=True,
                timeout=180,
            )
            assert lint_json_res.returncode == 0, (
                f"blood lint --json failed (rc={lint_json_res.returncode}):\n"
                f"STDOUT:\n{lint_json_res.stdout}\nSTDERR:\n{lint_json_res.stderr}"
            )
            lint_data = json.loads(lint_json_res.stdout)
            assert lint_data.get("count") == 0, (
                f"Expected 0 lint findings, got: {lint_data}"
            )

        test_res = subprocess.run(
            [str(blood_bin), "test", "--show-output", "--db", str(tmp_db)],
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            timeout=180,
        )
        test_combined = test_res.stdout + "\n" + test_res.stderr
        assert test_res.returncode == 0, (
            f"blood test failed (rc={test_res.returncode}):\n{test_combined}"
        )
        assert "failed=0" in test_combined, (
            f"Expected 'failed=0' in blood test output:\n{test_combined}"
        )
        assert "refused=0" in test_combined, (
            f"Expected 'refused=0' in blood test output:\n{test_combined}"
        )
        passed_match = re.search(r"\bpassed=(\d+)\b", test_combined)
        assert passed_match is not None, (
            f"Expected 'passed=<N>' in blood test output:\n{test_combined}"
        )
        assert int(passed_match.group(1)) >= 14, (
            f"Expected passed >= 14 (10 sha256_capsule + 4 verify), got "
            f"{passed_match.group(1)}:\n{test_combined}"
        )
    finally:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(tmp_db)],
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


# ---------------------------------------------------------------------------
# 3. Live bit-for-bit Python-vs-Blood native parity tests (session bridge)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def oracle_rsi_bridge_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    build_root = tmp_path_factory.mktemp("blood_2e_oracle_rsi_bridge")
    pkg_dir = build_root / "oracle_rsi"
    cache_db = build_root / "blood_cache.db"
    out_bin = build_root / ("oracle_rsi_bridge.exe" if sys.platform == "win32" else "oracle_rsi_bridge")

    _copy_oracle_rsi_package(pkg_dir, blood_bin, cache_db, exclude_main=True)
    pkg_path = pkg_dir / "package.blood"
    pkg_text = pkg_path.read_text(encoding="utf-8")
    if "entry:" not in pkg_text:
        pkg_text = pkg_text.replace(
            'version: "0.1.0"',
            'version: "0.1.0"\n    entry: "oracle_rsi.main"',
            1,
        )
        pkg_path.write_text(pkg_text, encoding="utf-8")

    (pkg_dir / "bridge_main.blood").write_text(BRIDGE_MAIN_BLOOD, encoding="utf-8")

    build_cmd = [
        str(blood_bin),
        "build",
        "--db",
        str(cache_db),
        "-o",
        str(out_bin),
    ]
    res = subprocess.run(
        build_cmd,
        cwd=str(pkg_dir),
        capture_output=True,
        text=True,
        timeout=180,
    )
    if res.returncode != 0:
        pytest.fail(
            f"blood build bridge failed (rc={res.returncode}):\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    assert out_bin.is_file(), f"Expected built bridge binary at {out_bin}"

    try:
        yield out_bin
    finally:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(cache_db)],
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


@pytest.mark.parametrize(
    ("label", "text"),
    [
        ("empty", ""),
        ("abc", "abc"),
        ("len55", "a" * 55),
        ("len56", "a" * 56),
        ("len64", "a" * 64),
        ("fips_multiblock", "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
        ("utf8_non_ascii", "héllo wörld 🚀 日本語"),
    ],
)
def test_parity_sha256_matches_hashlib(
    oracle_rsi_bridge_binary: Path,
    tmp_path: Path,
    label: str,
    text: str,
) -> None:
    expected = hashlib.sha256(text.encode("utf-8")).hexdigest()
    actual = _run_bridge(oracle_rsi_bridge_binary, "sha256", text, tmp_path, f"sha_{label}")
    assert actual == expected


@pytest.mark.parametrize(
    ("label", "obj"),
    [
        (
            "nested_mixed",
            {"z": 1, "a": [True, False, None, "hi"], "m": {"b": 2, "a": 1}},
        ),
        (
            "controls_and_escapes",
            {"ctrl": "\b\f\n\r\t\x00\x1f", "quote": '"\\/'},
        ),
        (
            "unicode_latin_and_emoji_surrogate",
            {"accent": "café", "rocket": "🚀", "pair": ["é", "🚀"]},
        ),
    ],
)
def test_parity_canonical_json_matches_python(
    oracle_rsi_bridge_binary: Path,
    tmp_path: Path,
    label: str,
    obj: Any,
) -> None:
    raw = json.dumps(obj, indent=2, sort_keys=False, ensure_ascii=False)
    expected = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    actual = _run_bridge(oracle_rsi_bridge_binary, "canon", raw, tmp_path, f"canon_{label}")
    assert actual == expected


def test_parity_verify_capsule_accept_sig_mutation_and_tamper_reject(
    oracle_rsi_bridge_binary: Path,
    tmp_path: Path,
) -> None:
    cap = _make_valid_capsule_dict()

    # 1. Valid raw capsule -> ACCEPTED
    res_raw = json.loads(
        _run_bridge(oracle_rsi_bridge_binary, "verify", json.dumps(cap), tmp_path, "cap_valid")
    )
    assert res_raw["ok"] is True
    assert res_raw["status"] == "ACCEPTED"
    assert res_raw["capsule_digest_valid"] is True
    assert res_raw["merkle_valid"] is False
    assert res_raw["computed_capsule_id"] == cap["capsule_id"]
    assert res_raw["expected_capsule_id"] == cap["capsule_id"]
    assert res_raw["reject_reason"] == ""

    # 2. Signature mutation does not affect capsule_id -> ACCEPTED
    sig_mut = json.loads(json.dumps(cap))
    sig_mut["signature"] = {
        "algorithm": "hmac-sha256",
        "key_id": "rotated-key",
        "sig_hex": "ab" * 32,
    }
    res_sig = json.loads(
        _run_bridge(oracle_rsi_bridge_binary, "verify", json.dumps(sig_mut), tmp_path, "cap_sig_mut")
    )
    assert res_sig["ok"] is True
    assert res_sig["status"] == "ACCEPTED"
    assert res_sig["capsule_digest_valid"] is True
    assert res_sig["computed_capsule_id"] == cap["capsule_id"]

    # 3. 1-byte payload tamper -> REJECTED (capsule_digest_valid == False)
    tampered = json.loads(json.dumps(cap))
    tampered["publisher_id"] = "publisher-alphb"
    res_tamper = json.loads(
        _run_bridge(oracle_rsi_bridge_binary, "verify", json.dumps(tampered), tmp_path, "cap_tamper")
    )
    assert res_tamper["ok"] is False
    assert res_tamper["status"] == "REJECTED"
    assert res_tamper["capsule_digest_valid"] is False
    assert res_tamper["expected_capsule_id"] == cap["capsule_id"]
    assert res_tamper["computed_capsule_id"] != cap["capsule_id"]


def test_parity_verify_rfc6962_merkle_tree_all_leaves_payload_and_tamper(
    oracle_rsi_bridge_binary: Path,
    tmp_path: Path,
) -> None:
    from fractalpus.merkle_provenance.ledger import build_release_merkle_tree

    cap = _make_valid_capsule_dict()
    # 5 leaves -> non-power-of-two RFC 6962 tree exercising both left and right siblings
    leaves = {
        f"leaf-{idx}": {"idx": idx, "kind": "attestation", "ok": True}
        for idx in range(5)
    }
    bundle = build_release_merkle_tree(leaves)
    assert bundle.tree_size == 5

    # Verify EVERY leaf's InclusionProof via leaf_hash
    for name in bundle.leaf_order:
        proof = bundle.inclusion_proofs[name]
        wrapper = {
            "capsule": cap,
            "expected_capsule_id": cap["capsule_id"],
            "merkle_proof": {
                "leaf_hash": proof.leaf_hash,
                "merkle_root": proof.merkle_root,
                "siblings": [[side, h] for side, h in proof.siblings],
                "merkle_mode": "rfc6962",
            },
        }
        receipt = json.loads(
            _run_bridge(
                oracle_rsi_bridge_binary,
                "verify",
                json.dumps(wrapper),
                tmp_path,
                f"rfc6962_{name}",
            )
        )
        assert receipt["ok"] is True, f"Failed for {name}: {receipt}"
        assert receipt["status"] == "ACCEPTED"
        assert receipt["capsule_digest_valid"] is True
        assert receipt["merkle_valid"] is True

    # Verify via ASCII leaf_payload ({"name": ..., "payload": ...})
    target_name = bundle.leaf_order[2]
    target_proof = bundle.inclusion_proofs[target_name]
    wrapper_payload = {
        "capsule": cap,
        "expected_capsule_id": cap["capsule_id"],
        "merkle_proof": {
            "leaf_payload": {"name": target_name, "payload": bundle.leaves[target_name]},
            "merkle_root": target_proof.merkle_root,
            "siblings": [[side, h] for side, h in target_proof.siblings],
            "merkle_mode": "rfc6962",
        },
    }
    receipt_payload = json.loads(
        _run_bridge(
            oracle_rsi_bridge_binary,
            "verify",
            json.dumps(wrapper_payload),
            tmp_path,
            "rfc6962_leaf_payload",
        )
    )
    assert receipt_payload["ok"] is True, f"leaf_payload failed: {receipt_payload}"
    assert receipt_payload["capsule_digest_valid"] is True
    assert receipt_payload["merkle_valid"] is True

    # Retain a genuine hash and path, then change one byte of the claimed leaf.
    mixed = json.loads(json.dumps(wrapper_payload))
    mixed["merkle_proof"]["leaf_hash"] = target_proof.leaf_hash
    mixed["merkle_proof"]["leaf_payload"]["payload"]["kind"] = "attestatioN"
    rejected = json.loads(
        _run_bridge(oracle_rsi_bridge_binary, "verify", json.dumps(mixed), tmp_path, "mixed_leaf")
    )
    assert rejected["ok"] is False
    assert rejected["capsule_digest_valid"] is True
    assert rejected["merkle_valid"] is False
    assert rejected["reject_reason"] == "ambiguous_merkle_leaf"

    # 1-byte tampered sibling -> REJECTED (capsule_digest_valid == True, merkle_valid == False)
    bad_siblings = [[side, h] for side, h in target_proof.siblings]
    assert bad_siblings, "Expected non-empty sibling path in 5-leaf tree"
    bad_siblings[0][1] = _flip_first_hex_nibble(bad_siblings[0][1])
    wrapper_tamper = {
        "capsule": cap,
        "expected_capsule_id": cap["capsule_id"],
        "merkle_proof": {
            "leaf_hash": target_proof.leaf_hash,
            "merkle_root": target_proof.merkle_root,
            "siblings": bad_siblings,
            "merkle_mode": "rfc6962",
        },
    }
    receipt_tamper = json.loads(
        _run_bridge(
            oracle_rsi_bridge_binary,
            "verify",
            json.dumps(wrapper_tamper),
            tmp_path,
            "rfc6962_tamper",
        )
    )
    assert receipt_tamper["ok"] is False
    assert receipt_tamper["status"] == "REJECTED"
    assert receipt_tamper["capsule_digest_valid"] is True
    assert receipt_tamper["merkle_valid"] is False


@pytest.mark.parametrize(("mode", "wrong_mode"), [("colon", "raw"), ("raw", "colon")])
def test_parity_verify_colon_and_raw_merkle_modes(
    oracle_rsi_bridge_binary: Path,
    tmp_path: Path,
    mode: str,
    wrong_mode: str,
) -> None:
    cap = _make_valid_capsule_dict()
    leaves = ["alpha", "beta", "gamma", "delta", "epsilon"]
    proof = _build_simple_merkle_proof(leaves, target_idx=3, mode=mode)

    wrapper_ok = {
        "capsule": cap,
        "expected_capsule_id": cap["capsule_id"],
        "merkle_proof": proof,
    }
    receipt_ok = json.loads(
        _run_bridge(
            oracle_rsi_bridge_binary,
            "verify",
            json.dumps(wrapper_ok),
            tmp_path,
            f"merkle_{mode}_ok",
        )
    )
    assert receipt_ok["ok"] is True, f"{mode} failed: {receipt_ok}"
    assert receipt_ok["capsule_digest_valid"] is True
    assert receipt_ok["merkle_valid"] is True

    wrong_proof = dict(proof)
    wrong_proof["merkle_mode"] = wrong_mode
    wrapper_bad = {
        "capsule": cap,
        "expected_capsule_id": cap["capsule_id"],
        "merkle_proof": wrong_proof,
    }
    receipt_bad = json.loads(
        _run_bridge(
            oracle_rsi_bridge_binary,
            "verify",
            json.dumps(wrapper_bad),
            tmp_path,
            f"merkle_{mode}_wrong_{wrong_mode}",
        )
    )
    assert receipt_bad["ok"] is False
    assert receipt_bad["status"] == "REJECTED"
    assert receipt_bad["capsule_digest_valid"] is True
    assert receipt_bad["merkle_valid"] is False
