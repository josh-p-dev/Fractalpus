"""Tests for ReleasePostVerifier (fail-closed SHA-256, isolated venv, smoke canary)."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import zipfile
from pathlib import Path

from fractalpus.fleet import release_post_verifier as rpv


def _build_real_wheel(
    dest_dir: Path,
    *,
    pkg_name: str = "demo_canary",
    version: str = "0.1.0",
    cli_name: str = "demo-canary",
    exit_code: int = 0,
    stdout_payload: str = '{"status": "ok", "checks": []}',
) -> Path:
    """Create a real, valid, installable wheel (.whl) with a working console script."""
    wheel_name = f"{pkg_name}-{version}-py3-none-any.whl"
    wheel_path = dest_dir / wheel_name
    dist_info = f"{pkg_name}-{version}.dist-info"

    main_py = (
        "import sys\n"
        "def main():\n"
        f"    print({stdout_payload!r})\n"
        f"    raise SystemExit({exit_code})\n"
    )
    init_py = "from .cli import main\n__all__ = ['main']\n"
    metadata = (
        "Metadata-Version: 2.1\n"
        f"Name: {pkg_name}\n"
        f"Version: {version}\n"
    )
    wheel_meta = (
        "Wheel-Version: 1.0\n"
        "Generator: test-harness\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    )
    entry_points = f"[console_scripts]\n{cli_name} = {pkg_name}.cli:main\n"

    files = {
        f"{pkg_name}/__init__.py": init_py.encode("utf-8"),
        f"{pkg_name}/cli.py": main_py.encode("utf-8"),
        f"{dist_info}/METADATA": metadata.encode("utf-8"),
        f"{dist_info}/WHEEL": wheel_meta.encode("utf-8"),
        f"{dist_info}/entry_points.txt": entry_points.encode("utf-8"),
    }

    record_lines: list[str] = []
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_path, content in files.items():
            zf.writestr(rel_path, content)
            digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode("ascii")
            record_lines.append(f"{rel_path},sha256={digest},{len(content)}")
        record_path = f"{dist_info}/RECORD"
        record_lines.append(f"{record_path},,")
        zf.writestr(record_path, ("\n".join(record_lines) + "\n").encode("utf-8"))

    return wheel_path


def test_real_wheel_sha256_isolated_venv_and_canary_pass(tmp_path: Path) -> None:
    wheel = _build_real_wheel(tmp_path)
    actual_sha = rpv.compute_sha256(wheel)
    manifest = tmp_path / "SHA256SUMS"
    manifest.write_text(f"{actual_sha}  {wheel.name}\n", encoding="utf-8")

    verifier = rpv.ReleasePostVerifier()
    receipt = verifier.verify_local_release(
        wheel,
        release_tag="v0.1.0",
        checksum_file=manifest,
        no_deps=True,
        canary_cmd=("demo-canary", "doctor", "--json"),
    )

    assert receipt.checksum_verified is True
    assert receipt.venv_install_ok is True
    assert receipt.canary_ok is True
    assert receipt.overall_ok is True
    assert receipt.error == ""
    assert receipt.expected_sha256 == actual_sha
    assert receipt.actual_sha256 == actual_sha
    assert receipt.install_exit_code == 0
    assert receipt.canary_exit_code == 0
    parsed = json.loads(receipt.canary_output)
    assert parsed["status"] == "ok"


def test_fail_closed_1byte_tamper_skips_venv_and_exits_nonzero(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    wheel = _build_real_wheel(tmp_path)
    actual_sha = rpv.compute_sha256(wheel)
    # Flip last hex character by 1.
    last = actual_sha[-1]
    tampered_sha = actual_sha[:-1] + ("0" if last != "0" else "1")
    manifest = tmp_path / "SHA256SUMS"
    manifest.write_text(f"{tampered_sha}  {wheel.name}\n", encoding="utf-8")

    venv_called = False

    def _forbid_subprocess(*_args, **_kwargs):
        nonlocal venv_called
        venv_called = True
        raise AssertionError("subprocess must NOT be called after checksum failure")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    rc = rpv.main(
        [
            "--local-asset",
            str(wheel),
            "--checksum-file",
            str(manifest),
            "--release-tag",
            "v0.1.0",
            "--no-deps",
            "--canary-cmd",
            "demo-canary doctor --json",
            "--json",
        ]
    )
    out = capsys.readouterr().out
    payload = json.loads(out)

    assert rc != 0
    assert venv_called is False
    assert payload["checksum_verified"] is False
    assert payload["venv_install_ok"] is False
    assert payload["canary_ok"] is False
    assert payload["overall_ok"] is False
    assert "mismatch" in payload["error"].lower()


def test_fail_closed_missing_malformed_and_empty_checksums(tmp_path: Path, monkeypatch) -> None:
    wheel = _build_real_wheel(tmp_path)

    def _forbid_subprocess(*_args, **_kwargs):
        raise AssertionError("subprocess must NOT be called on checksum errors")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    verifier = rpv.ReleasePostVerifier()

    # 1. Missing manifest file.
    r_missing = verifier.verify_local_release(wheel, checksum_file=tmp_path / "MISSING_SUMS")
    assert r_missing.checksum_verified is False
    assert r_missing.overall_ok is False

    # 2. Missing entry for asset in manifest.
    other_manifest = tmp_path / "OTHER_SUMS"
    other_manifest.write_text(f"{'a' * 64}  other-0.1.0-py3-none-any.whl\n", encoding="utf-8")
    r_no_entry = verifier.verify_local_release(wheel, checksum_file=other_manifest)
    assert r_no_entry.checksum_verified is False
    assert r_no_entry.overall_ok is False

    # 3. Malformed digest (not 64 hex chars).
    bad_manifest = tmp_path / "BAD_SUMS"
    bad_manifest.write_text(f"deadbeef  {wheel.name}\n", encoding="utf-8")
    r_bad = verifier.verify_local_release(wheel, checksum_file=bad_manifest)
    assert r_bad.checksum_verified is False
    assert r_bad.overall_ok is False

    # 4. Empty expected digest.
    r_empty = verifier.verify_local_release(wheel, expected_sha256="   ")
    assert r_empty.checksum_verified is False
    assert r_empty.overall_ok is False


def test_fail_closed_canary_nonzero_exit(tmp_path: Path) -> None:
    wheel = _build_real_wheel(tmp_path, exit_code=2, stdout_payload='{"status": "broken"}')
    actual_sha = rpv.compute_sha256(wheel)
    manifest = tmp_path / "SHA256SUMS"
    manifest.write_text(f"{actual_sha}  {wheel.name}\n", encoding="utf-8")

    verifier = rpv.ReleasePostVerifier()
    receipt = verifier.verify_local_release(
        wheel,
        release_tag="v0.1.0",
        checksum_file=manifest,
        no_deps=True,
        canary_cmd=("demo-canary", "doctor", "--json"),
    )

    assert receipt.checksum_verified is True
    assert receipt.venv_install_ok is True
    assert receipt.canary_ok is False
    assert receipt.overall_ok is False
    assert receipt.canary_exit_code == 2
