"""Tests for EX-1 #8865: Pure-Blood S0 SHA-384/SHA-256 release manifest verifier crate."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
CRATE_DIR = NATIVE_ROOT / "pqc_sha384_s0"
WORKSPACE_FILE = NATIVE_ROOT / "workspace.blood"
CLI_PKG_FILE = NATIVE_ROOT / "cli" / "package.blood"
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
        CRATE_DIR / "target" / "release" / "pqc_sha384_s0.exe",
        CRATE_DIR / "target" / "release" / "pqc_sha384_s0",
        CRATE_DIR / "pqc_sha384_s0.exe",
        CRATE_DIR / "pqc_sha384_s0",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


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
    assert (CRATE_DIR / "blood-lint.json").is_file()
    assert (CRATE_DIR / "package.blood").is_file()
    assert (CRATE_DIR / "src" / "sha384.blood").is_file()
    assert (CRATE_DIR / "src" / "sha256.blood").is_file()
    assert (CRATE_DIR / "src" / "verify.blood").is_file()
    assert (CRATE_DIR / "src" / "main.blood").is_file()
    assert (CRATE_DIR / "tests" / "pqc_sha384_s0_tests.blood").is_file()

    ws_text = WORKSPACE_FILE.read_text(encoding="utf-8")
    assert '"pqc_sha384_s0"' in ws_text

    cli_text = CLI_PKG_FILE.read_text(encoding="utf-8")
    assert 'name: "pqc_sha384_s0"' in cli_text
    assert 'path: "../pqc_sha384_s0"' in cli_text


def test_version_and_self_test(binary_path: Path) -> None:
    ver = subprocess.run([str(binary_path), "--version"], capture_output=True, text=True, check=False)
    assert ver.returncode == 0
    assert ver.stdout.strip() == "pqc_sha384_s0 0.1.0"

    st = subprocess.run([str(binary_path), "self-test"], capture_output=True, text=True, check=False)
    assert st.returncode == 0
    payload = json.loads(st.stdout)
    assert payload == {
        "ok": True,
        "crate": "pqc_sha384_s0",
        "version": "0.1.0",
        "primary_algo": "sha384",
        "legacy_algo": "sha256",
    }


@pytest.mark.parametrize(
    "sample",
    [
        b"",
        b"abc",
        b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq",
        b"abcdefghbcdefghicdefghijdefghijkefghijklfghijklmghijklmnhijklmnoijklmnopjklmnopqklmnopqrlmnopqrsmnopqrstnopqrstu",
        bytes(range(256)),
    ],
)
def test_sha384_and_sha256_parity_with_hashlib(binary_path: Path, sample: bytes) -> None:
    p384 = subprocess.run([str(binary_path), "sha384"], input=sample, capture_output=True, check=False)
    assert p384.returncode == 0
    assert p384.stdout.decode("ascii").strip() == hashlib.sha384(sample).hexdigest()

    p256 = subprocess.run([str(binary_path), "sha256"], input=sample, capture_output=True, check=False)
    assert p256.returncode == 0
    assert p256.stdout.decode("ascii").strip() == hashlib.sha256(sample).hexdigest()


@pytest.mark.parametrize("algo,hasher", [("sha384", hashlib.sha384), ("sha256", hashlib.sha256)])
def test_manifest_verify_pass_and_tamper_fail_closed(
    binary_path: Path,
    tmp_path: Path,
    algo: str,
    hasher: object,
) -> None:
    artifact = tmp_path / "release.bin"
    payload = b"smartscript-release-payload-v1"
    artifact.write_bytes(payload)
    digest = hasher(payload).hexdigest()  # type: ignore[operator]
    manifest = tmp_path / f"{algo.upper()}SUMS.txt"
    manifest.write_text(f"{digest}  release.bin\n", encoding="utf-8")

    ok_proc = subprocess.run(
        [str(binary_path), "verify", str(manifest), str(tmp_path), algo],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0
    ok_json = json.loads(ok_proc.stdout)
    assert ok_json["ok"] is True
    assert ok_json["passed"] == 1
    assert ok_json["failed"] == 0

    # 1-byte tamper must fail closed
    tampered = bytearray(payload)
    tampered[0] ^= 0x01
    artifact.write_bytes(bytes(tampered))
    bad_proc = subprocess.run(
        [str(binary_path), "verify", str(manifest), str(tmp_path), algo],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode == 1
    bad_json = json.loads(bad_proc.stdout)
    assert bad_json["ok"] is False
    assert bad_json["failed"] == 1


def test_manifest_verify_fail_closed_edge_cases(binary_path: Path, tmp_path: Path) -> None:
    good_384 = hashlib.sha384(b"abc").hexdigest()
    good_256 = hashlib.sha256(b"abc").hexdigest()

    cases = [
        ("missing.txt", f"{good_384}  does_not_exist.bin\n", "sha384"),
        ("empty.txt", "   \n\r\n", "sha384"),
        ("malformed.txt", "not-a-manifest-entry\n", "sha384"),
        ("wrong_len.txt", f"{good_256}  a.bin\n", "sha384"),
        ("traversal.txt", f"{good_384}  ../secret.bin\n", "sha384"),
    ]
    for name, content, algo in cases:
        manifest = tmp_path / name
        manifest.write_text(content, encoding="utf-8")
        proc = subprocess.run(
            [str(binary_path), "verify", str(manifest), str(tmp_path), algo],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 1, f"expected fail-closed exit 1 for {name}"
        payload = json.loads(proc.stdout)
        assert payload["ok"] is False, f"expected ok=False for {name}"
