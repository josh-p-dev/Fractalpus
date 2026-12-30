"""Tests for fractalpus.quality.showcase_airlock_gate and showcase-airlock CLI."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands import discover_commands
from fractalpus.quality.showcase_airlock_gate import (
    audit_paths,
    build_cryptographic_receipt,
    format_report_text,
    scan_showcase_bundle,
    verify_cryptographic_receipt,
)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_clean_bundle(base: Path, *, hmac_key: bytes | None = None) -> Path:
    bundle = base / "clean_bundle"
    bundle.mkdir(parents=True, exist_ok=True)

    artifact_bytes = b"verified showcase payload\n"
    artifact_path = bundle / "artifact.txt"
    artifact_path.write_bytes(artifact_bytes)

    receipt = build_cryptographic_receipt(
        artifact_bytes,
        command="pytest --verify-live",
        hmac_key=hmac_key,
    )
    meta = {
        "name": "demo-showcase",
        "live_verified": True,
        "artifact_path": "artifact.txt",
        "cryptographic_receipt": receipt,
    }
    (bundle / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    md_bytes = b"# Demo Showcase\n\nAll checks passed.\n"
    (bundle / "README.md").write_bytes(md_bytes)
    return bundle


def test_clean_bundle_without_hmac_key_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle = _make_clean_bundle(tmp_path)
    report = scan_showcase_bundle(bundle)

    assert report.passed is True
    assert report.scanned_files >= 3
    assert report.scanned_bytes > 0
    assert report.findings == []
    assert "PASS" in format_report_text(report).upper()

    exit_code = cli_main(["showcase-airlock", str(bundle), "--json"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert "findings" in payload


def test_clean_bundle_with_hmac_key_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    key = b"unit-test-hmac-signing-key"
    bundle = _make_clean_bundle(tmp_path, hmac_key=key)

    report = scan_showcase_bundle(bundle, hmac_key=key)
    assert report.passed is True
    assert report.findings == []

    monkeypatch.setenv("TEST_AIRLOCK_HMAC_KEY", key.decode("utf-8"))
    exit_code = cli_main(
        [
            "showcase-airlock",
            str(bundle),
            "--hmac-key-env",
            "TEST_AIRLOCK_HMAC_KEY",
            "--json",
        ]
    )
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True


@pytest.mark.parametrize(
    ("label", "secret_builder"),
    [
        ("api_key", lambda: "s" + "k-" + "proj-" + "AbCdEf1234567890XyZ"),
        ("github_token", lambda: "gh" + "p_" + "A1B2C3D4E5F6G7H8I9J0K1L2"),
        (
            "pem_private_key",
            lambda: "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
        ),
    ],
)
def test_secret_leak_injection_fails_closed_and_redacts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    label: str,
    secret_builder: Any,
) -> None:
    secret = secret_builder()
    bundle = tmp_path / f"secret_{label}"
    bundle.mkdir()
    (bundle / "notes.md").write_text(f"Exported value: {secret}\n", encoding="utf-8")

    report = scan_showcase_bundle(bundle)
    assert report.passed is False
    secret_findings = [f for f in report.findings if f.category == "secret_leak"]
    assert len(secret_findings) >= 1
    for finding in secret_findings:
        assert secret not in finding.redacted_preview

    exit_code = cli_main(["showcase-airlock", str(bundle), "--json"])
    assert exit_code == 1
    stdout = capsys.readouterr().out
    assert secret not in stdout
    payload = json.loads(stdout)
    assert payload["passed"] is False


@pytest.mark.parametrize(
    ("label", "path_builder", "username"),
    [
        (
            "windows",
            lambda: "C:" + "\\Users\\" + "alice_local\\Desktop\\report.txt",
            "alice_local",
        ),
        (
            "macos",
            lambda: "/User" + "s/" + "bob_real/Documents/demo.md",
            "bob_real",
        ),
        (
            "linux",
            lambda: "/ho" + "me/" + "charlie_dev/work/notes.txt",
            "charlie_dev",
        ),
    ],
)
def test_local_path_leak_fails_closed_and_redacts(
    tmp_path: Path,
    label: str,
    path_builder: Any,
    username: str,
) -> None:
    bundle = tmp_path / f"local_path_{label}"
    bundle.mkdir()
    (bundle / "log.txt").write_text(f"Loaded from {path_builder()}\n", encoding="utf-8")

    report = scan_showcase_bundle(bundle)
    assert report.passed is False
    path_findings = [f for f in report.findings if f.category == "local_path_leak"]
    assert len(path_findings) >= 1
    for finding in path_findings:
        assert username not in finding.redacted_preview


def test_generic_placeholder_paths_are_allowed(tmp_path: Path) -> None:
    bundle = tmp_path / "placeholder_paths"
    bundle.mkdir()
    lines = [
        "Windows example: " + "C:" + "\\Users\\" + "username\\project",
        "macOS example: " + "/User" + "s/" + "your-user/project",
        "Linux example: " + "/ho" + "me/" + "runner/work/repo",
    ]
    (bundle / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    report = scan_showcase_bundle(bundle)
    assert report.passed is True
    assert report.findings == []


def test_private_capture_binary_leaks_and_allowlist(tmp_path: Path) -> None:
    png_header = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    bundle = tmp_path / "captures_bundle"
    bundle.mkdir()
    (bundle / "screen.cul-capture.png").write_bytes(png_header)
    ops_cap = bundle / ".ops" / "captures"
    ops_cap.mkdir(parents=True)
    (ops_cap / "shot.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 24)
    (bundle / "renamed.dat").write_bytes(png_header)

    report = scan_showcase_bundle(bundle)
    assert report.passed is False
    capture_findings = [f for f in report.findings if f.category == "private_capture_leak"]
    assert len(capture_findings) >= 3

    # Allowlisted asset with matching SHA-256 passes
    allow_bundle = tmp_path / "allowed_bundle"
    allow_bundle.mkdir()
    asset_name = "diagram.png"
    (allow_bundle / asset_name).write_bytes(png_header)
    manifest = allow_bundle / "allow.json"
    manifest.write_text(
        json.dumps({"assets": {asset_name: _sha256_hex(png_header)}}),
        encoding="utf-8",
    )
    allowed_report = scan_showcase_bundle(allow_bundle, allow_asset_manifest=manifest)
    assert allowed_report.passed is True
    assert allowed_report.findings == []


def test_unverified_live_claims_json_and_markdown(tmp_path: Path) -> None:
    # Missing receipt in JSON
    missing_dir = tmp_path / "json_missing"
    missing_dir.mkdir()
    (missing_dir / "status.json").write_text(
        json.dumps({"live_verified": True}), encoding="utf-8"
    )
    r_missing = scan_showcase_bundle(missing_dir)
    assert r_missing.passed is False
    assert any(f.category == "unverified_live_claim" for f in r_missing.findings)

    # Tampered SHA-256 in receipt
    tampered_dir = tmp_path / "json_tampered"
    tampered_dir.mkdir()
    payload_bytes = b"real-artifact"
    (tampered_dir / "out.txt").write_bytes(payload_bytes)
    bad_receipt = build_cryptographic_receipt(b"different-artifact", command="test")
    (tampered_dir / "status.json").write_text(
        json.dumps(
            {
                "live_verified": True,
                "artifact_path": "out.txt",
                "cryptographic_receipt": bad_receipt,
            }
        ),
        encoding="utf-8",
    )
    r_tampered = scan_showcase_bundle(tampered_dir)
    assert r_tampered.passed is False
    assert any(f.category == "unverified_live_claim" for f in r_tampered.findings)

    # Placeholder signatures
    for bad_sig in ("todo", "0" * 64):
        ok, _ = verify_cryptographic_receipt(
            {
                "sha256": _sha256_hex(b"x"),
                "timestamp": "2026-01-01T00:00:00+00:00",
                "command": "check",
                "algorithm": "sha256-attestation",
                "signature": bad_sig,
            }
        )
        assert ok is False

    # Markdown with live_verified claim and missing sidecar receipt
    md_dir = tmp_path / "md_missing"
    md_dir.mkdir()
    md_bytes = b"# Release\n\nstatus: live_verified\n"
    (md_dir / "REPORT.md").write_bytes(md_bytes)
    r_md_fail = scan_showcase_bundle(md_dir)
    assert r_md_fail.passed is False
    assert any(f.category == "unverified_live_claim" for f in r_md_fail.findings)

    # Adding valid sidecar receipt makes Markdown pass
    sidecar = build_cryptographic_receipt(md_bytes, command="verify-md")
    (md_dir / "REPORT.md.receipt.json").write_text(
        json.dumps(sidecar, indent=2), encoding="utf-8"
    )
    r_md_ok = scan_showcase_bundle(md_dir)
    assert r_md_ok.passed is True


def test_missing_target_and_malformed_json_fail_closed(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    r_missing = audit_paths([missing])
    assert r_missing.passed is False
    assert any(f.category == "missing_target" for f in r_missing.findings)

    bad_json_dir = tmp_path / "bad_json"
    bad_json_dir.mkdir()
    (bad_json_dir / "broken.json").write_text("{not valid json", encoding="utf-8")
    r_bad_json = scan_showcase_bundle(bad_json_dir)
    assert r_bad_json.passed is False
    assert any(f.category == "malformed_json" for f in r_bad_json.findings)


def test_streaming_large_file_detects_tail_secret(tmp_path: Path) -> None:
    bundle = tmp_path / "large_bundle"
    bundle.mkdir()
    tail_secret = "s" + "k-" + "proj-" + "ZzYyXxWwVvUuTtSsRrQq123456"
    padding_line = ("a" * 1023) + "\n"
    large_file = bundle / "telemetry.log"
    with large_file.open("w", encoding="utf-8") as fh:
        # >2 MB of clean lines before the secret at the tail
        for _ in range(2100):
            fh.write(padding_line)
        fh.write(f"tail_leak={tail_secret}\n")

    assert large_file.stat().st_size > 2 * 1024 * 1024
    report = scan_showcase_bundle(bundle)
    assert report.passed is False
    secret_findings = [f for f in report.findings if f.category == "secret_leak"]
    assert len(secret_findings) >= 1
    assert all(tail_secret not in f.redacted_preview for f in secret_findings)


def test_organ_wiring_gate_cli_and_command_discovery(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = discover_commands()
    spec_map = {cmd.name: cmd for cmd in commands} if isinstance(commands, list) else commands
    assert "showcase-airlock" in spec_map
    spec = spec_map["showcase-airlock"]
    assert spec is not None
    assert spec.name == "showcase-airlock"

    passing_bundle = _make_clean_bundle(tmp_path)
    exit_ok = cli_main(["showcase-airlock", str(passing_bundle), "--json"])
    assert exit_ok == 0
    ok_payload = json.loads(capsys.readouterr().out)
    assert ok_payload["passed"] is True

    failing_bundle = tmp_path / "failing_bundle"
    failing_bundle.mkdir()
    secret = "gh" + "p_" + "Z9Y8X7W6V5U4T3S2R1Q0P9O8"
    (failing_bundle / "leak.txt").write_text(f"token={secret}\n", encoding="utf-8")

    exit_fail = cli_main(["showcase-airlock", str(failing_bundle), "--json"])
    assert exit_fail == 1
    fail_out = capsys.readouterr().out
    assert secret not in fail_out
    fail_payload = json.loads(fail_out)
    assert fail_payload["passed"] is False
