"""Behavioral and adversarial tests for the zero-network offline bundle installer."""

from __future__ import annotations

import argparse
import base64
import io
import json
import socket
import tarfile
import urllib.request
import zipfile
from pathlib import Path

import pytest

from fractalpus import commands as fractalpus_commands
from fractalpus.commands.offline_bundle_cmd import COMMAND_SPEC, register_parser
from fractalpus.onboarding.offline_bundle_installer import (
    ERR_DIGEST_MISMATCH,
    ERR_MISSING_SIGNATURE,
    ERR_PATH_TRAVERSAL_BLOCKED,
    ERR_SIGNATURE_INVALID,
    MANIFEST_FILENAME,
    SIGNATURE_FILENAME,
    build_signed_bundle,
    install_offline_bundle,
)
from fractalpus.security.pqc_crypto import generate_keypair


def _write_pubkey_json(path: Path, kp) -> Path:
    doc = {
        "alg": kp.alg,
        "key_id": kp.key_id,
        "public_key_b64": base64.b64encode(kp.public_key).decode("ascii"),
    }
    path.write_text(json.dumps(doc, sort_keys=True), encoding="utf-8")
    return path


def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*args, **kwargs):
        raise AssertionError("Outbound network access is forbidden during offline install")

    monkeypatch.setattr(socket, "create_connection", _forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden)


@pytest.fixture(scope="module")
def signing_keypair():
    return generate_keypair("slh-dsa-shake-256f")


@pytest.mark.parametrize("ext", [".tar.gz", ".zip"])
def test_install_signed_bundle_happy_path_zero_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    signing_keypair,
    ext: str,
) -> None:
    _block_network(monkeypatch)
    bundle_path = tmp_path / f"fractalpus-offline{ext}"
    pubkey_path = _write_pubkey_json(tmp_path / "pub.json", signing_keypair)
    target_dir = tmp_path / "install_root"

    payload_files = {
        "wheels/fractalpus-1.0.0-py3-none-any.whl": b"wheel-bytes-payload",
        "bin/helper": b"native-helper-binary",
    }
    build_signed_bundle(payload_files, bundle_path, signing_keypair, bundle_version="1.0.0")

    receipt = install_offline_bundle(bundle_path, target_dir, pubkey_file=pubkey_path)

    assert receipt["ok"] is True
    assert receipt["network_calls"] == 0
    assert receipt["digest_alg"] == "sha384"
    assert receipt["file_count"] == 2
    assert set(payload_files).issubset(set(receipt["installed_files"]))
    release_path = Path(receipt["release_path"])
    assert (release_path / "wheels/fractalpus-1.0.0-py3-none-any.whl").read_bytes() == b"wheel-bytes-payload"
    assert (release_path / "bin/helper").read_bytes() == b"native-helper-binary"


def test_tar_zip_slip_blocked_fail_closed(tmp_path: Path, signing_keypair) -> None:
    bundle_path = tmp_path / "evil.tar.gz"
    pubkey_path = _write_pubkey_json(tmp_path / "pub.json", signing_keypair)
    target_dir = tmp_path / "install_root"

    with tarfile.open(bundle_path, mode="w:gz") as tf:
        data = b"pwned"
        info = tarfile.TarInfo(name="../evil.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

    receipt = install_offline_bundle(bundle_path, target_dir, pubkey_file=pubkey_path)

    assert receipt["ok"] is False
    assert receipt["error_code"] == ERR_PATH_TRAVERSAL_BLOCKED
    assert not target_dir.exists()


def test_zip_zip_slip_blocked_fail_closed(tmp_path: Path, signing_keypair) -> None:
    bundle_path = tmp_path / "evil.zip"
    pubkey_path = _write_pubkey_json(tmp_path / "pub.json", signing_keypair)
    target_dir = tmp_path / "install_root"

    with zipfile.ZipFile(bundle_path, mode="w") as zf:
        zf.writestr("../evil.txt", b"pwned")

    receipt = install_offline_bundle(bundle_path, target_dir, pubkey_file=pubkey_path)

    assert receipt["ok"] is False
    assert receipt["error_code"] == ERR_PATH_TRAVERSAL_BLOCKED
    assert not target_dir.exists()


def test_tar_absolute_path_and_symlink_blocked(tmp_path: Path, signing_keypair) -> None:
    pubkey_path = _write_pubkey_json(tmp_path / "pub.json", signing_keypair)
    target_dir = tmp_path / "install_root"

    abs_bundle = tmp_path / "abs.tar.gz"
    with tarfile.open(abs_bundle, mode="w:gz") as tf:
        data = b"nope"
        info = tarfile.TarInfo(name="/etc/passwd")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    res_abs = install_offline_bundle(abs_bundle, target_dir, pubkey_file=pubkey_path)
    assert res_abs["ok"] is False
    assert res_abs["error_code"] == ERR_PATH_TRAVERSAL_BLOCKED

    sym_bundle = tmp_path / "sym.tar.gz"
    with tarfile.open(sym_bundle, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="bin/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/shadow"
        tf.addfile(info)
    res_sym = install_offline_bundle(sym_bundle, target_dir, pubkey_file=pubkey_path)
    assert res_sym["ok"] is False
    assert res_sym["error_code"] == ERR_PATH_TRAVERSAL_BLOCKED
    assert not target_dir.exists()


def test_tampered_file_bytes_fails_closed(tmp_path: Path, signing_keypair) -> None:
    good_bundle = tmp_path / "good.zip"
    tampered_bundle = tmp_path / "tampered.zip"
    pubkey_path = _write_pubkey_json(tmp_path / "pub.json", signing_keypair)
    target_dir = tmp_path / "install_root"

    build_signed_bundle({"bin/app": b"original-bytes"}, good_bundle, signing_keypair)

    with (
        zipfile.ZipFile(good_bundle, mode="r") as src,
        zipfile.ZipFile(tampered_bundle, mode="w") as dst,
    ):
        for info in src.infolist():
            data = src.read(info)
            if info.filename == "bin/app":
                data = b"tampered-bytes"
            dst.writestr(info.filename, data)

    receipt = install_offline_bundle(tampered_bundle, target_dir, pubkey_file=pubkey_path)

    assert receipt["ok"] is False
    assert receipt["error_code"] == ERR_DIGEST_MISMATCH
    assert not target_dir.exists()


def test_wrong_pubkey_and_missing_signature_fail_closed(tmp_path: Path, signing_keypair) -> None:
    bundle_path = tmp_path / "signed.zip"
    other_kp = generate_keypair("slh-dsa-shake-256f")
    wrong_pub = _write_pubkey_json(tmp_path / "wrong_pub.json", other_kp)
    target_dir = tmp_path / "install_root"

    build_signed_bundle({"bin/app": b"trusted-bytes"}, bundle_path, signing_keypair)

    res_wrong = install_offline_bundle(bundle_path, target_dir, pubkey_file=wrong_pub)
    assert res_wrong["ok"] is False
    assert res_wrong["error_code"] == ERR_SIGNATURE_INVALID
    assert not target_dir.exists()

    unsigned_bundle = tmp_path / "unsigned.zip"
    with zipfile.ZipFile(unsigned_bundle, mode="w") as zf:
        zf.writestr("bin/app", b"trusted-bytes")
        zf.writestr(MANIFEST_FILENAME, b'{"files":{"bin/app":"' + b"0" * 96 + b'"}}')
    res_unsigned = install_offline_bundle(unsigned_bundle, target_dir, pubkey_file=wrong_pub)
    assert res_unsigned["ok"] is False
    assert res_unsigned["error_code"] == ERR_MISSING_SIGNATURE
    assert not target_dir.exists()
    assert SIGNATURE_FILENAME != MANIFEST_FILENAME


def test_offline_bundle_cli_entrypoint_roundtrip(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    signing_keypair,
) -> None:
    bundle_path = tmp_path / "cli.tar.gz"
    pubkey_path = _write_pubkey_json(tmp_path / "pub.json", signing_keypair)
    target_dir = tmp_path / "cli_install"
    build_signed_bundle({"pkg/mod.py": b"x = 1\n"}, bundle_path, signing_keypair)

    discovered = fractalpus_commands.discover_commands()
    assert "offline-bundle" in discovered
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    register_parser(sub)

    args = parser.parse_args(
        [
            "offline-bundle",
            "--bundle",
            str(bundle_path),
            "--target-dir",
            str(target_dir),
            "--pubkey-file",
            str(pubkey_path),
            "--slot",
            "v1-test",
            "--json",
        ]
    )
    rc = COMMAND_SPEC.handler(args)
    out = capsys.readouterr().out
    receipt = json.loads(out)

    assert rc == 0
    assert receipt["ok"] is True
    assert receipt["release_slot"] == "v1-test"
    assert (target_dir / "releases" / "v1-test" / "pkg/mod.py").read_bytes() == b"x = 1\n"
