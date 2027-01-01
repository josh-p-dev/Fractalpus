"""Behavioral and adversarial tests for EN-3 redacted support bundle (#8801)."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from fractalpus.security.egress_redactor import EgressRedactionResult
from fractalpus.security.egress_redactor import (
    build_redacted_support_bundle as egress_build_redacted_support_bundle,
)
from fractalpus.telemetry_cells.redacted_support_bundle import (
    MANIFEST_FILENAME,
    SupportBundleLeakError,
    build_redacted_support_bundle,
    scan_bundle_text_for_leaks,
    verify_support_bundle_manifest,
)

_UTF8_BOM = bytes([0xEF, 0xBB, 0xBF])


def _synthetic_fixtures() -> dict[str, str]:
    """Build synthetic sensitive fixtures via concatenation for public hygiene."""
    return {
        "openai": "s" + "k-" + "proj_" + "AbCdEf1234567890" + "xyz987654321",
        "google": "AI" + "za" + "SyDummyTestKey1234567890" + "abcDEF",
        "github": "gh" + "p_" + "1234567890abcdef" + "GHIJKLMNOPQRSTUV",
        "aws": "AK" + "IA" + "0123456789" + "ABCDEF",
        "bearer": "Bea" + "rer " + "eyJhbGciOiJIUzI1NiJ9." + "syntheticPayloadValue12345",
        "pem": (
            "-----" + "BEGIN " + "PRIVATE KEY" + "-----\n"
            + "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBK" + "\n"
            + "-----" + "END " + "PRIVATE KEY" + "-----"
        ),
        "email": "alice" + ".example" + "@" + "corp" + ".example.org",
        "win_path": "C:" + "\\" + "U" + "sers" + "\\" + "alice" + "\\AppData\\Local\\tool.log",
        "posix_path": "/" + "h" + "ome" + "/" + "alice" + "/.config/app.toml",
    }


def _noop_redactor(text: str) -> EgressRedactionResult:
    """Bypass redactor that returns text unchanged to exercise fail-closed re-scan."""
    return EgressRedactionResult(
        redacted_text=text,
        clean=True,
        hits=[],
        fail_closed_triggered=False,
    )


def test_secrets_email_and_host_paths_are_redacted_everywhere(tmp_path: Path) -> None:
    fx = _synthetic_fixtures()
    log_text = "\n".join(
        [
            f"openai={fx['openai']}",
            f"google={fx['google']}",
            f"github={fx['github']}",
            f"aws={fx['aws']}",
            f"auth={fx['bearer']}",
            fx["pem"],
            f"owner={fx['email']}",
            f"win={fx['win_path']}",
            f"posix={fx['posix_path']}",
        ]
    )
    output_dir = tmp_path / "bundle"
    result = build_redacted_support_bundle(
        sources={"logs/app.log": log_text},
        output_dir=output_dir,
        metadata={
            "operator": fx["email"],
            "token": fx["github"],
            "cwd": fx["win_path"],
            "posix_cwd": fx["posix_path"],
        },
    )

    assert result.total_redaction_hits > 0
    assert result.manifest_path == output_dir / MANIFEST_FILENAME

    emitted_log = (output_dir / "logs" / "app.log").read_text(encoding="utf-8")
    manifest_raw = result.manifest_path.read_text(encoding="utf-8")

    for name, value in fx.items():
        assert value not in emitted_log, f"raw {name} leaked into bundled file"
        assert value not in manifest_raw, f"raw {name} leaked into manifest"

    assert scan_bundle_text_for_leaks(emitted_log) == []
    assert scan_bundle_text_for_leaks(manifest_raw) == []


def test_manifest_is_canonical_sorted_keys_sha384_and_verifies(tmp_path: Path) -> None:
    output_dir = tmp_path / "bundle"
    result = build_redacted_support_bundle(
        sources={
            "z/last.txt": "safe line z\n",
            "a/first.txt": "safe line a\n",
        },
        output_dir=output_dir,
        metadata={"zeta": 2, "alpha": 1},
    )

    manifest_bytes = result.manifest_path.read_bytes()
    expected_sha384 = hashlib.sha384(manifest_bytes).hexdigest()
    assert result.manifest_sha384 == expected_sha384

    manifest_text = manifest_bytes.decode("utf-8")
    parsed = json.loads(manifest_text)
    assert parsed["digest_algorithm"] == "sha384"
    canonical_text = json.dumps(parsed, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    assert manifest_text == canonical_text
    assert [entry["name"] for entry in parsed["entries"]] == ["a/first.txt", "z/last.txt"]

    ok, errors = verify_support_bundle_manifest(output_dir)
    assert ok is True
    assert errors == []


def test_manifest_verification_detects_tampering(tmp_path: Path) -> None:
    output_dir = tmp_path / "bundle"
    build_redacted_support_bundle(
        sources={"logs/run.log": "clean telemetry line\n"},
        output_dir=output_dir,
    )
    ok, errors = verify_support_bundle_manifest(output_dir)
    assert ok is True
    assert errors == []

    # 1. Unexpected extra file
    extra_file = output_dir / "unexpected.txt"
    extra_file.write_text("intruder", encoding="utf-8")
    ok, errors = verify_support_bundle_manifest(output_dir)
    assert ok is False
    assert errors
    extra_file.unlink()

    # 2. Modified bundled file
    target_file = output_dir / "logs" / "run.log"
    original_content = target_file.read_text(encoding="utf-8")
    target_file.write_text("tampered content\n", encoding="utf-8")
    ok, errors = verify_support_bundle_manifest(output_dir)
    assert ok is False
    assert errors
    target_file.write_text(original_content, encoding="utf-8")

    # 3. Altered manifest digest
    manifest_path = output_dir / MANIFEST_FILENAME
    original_manifest = manifest_path.read_text(encoding="utf-8")
    manifest_data = json.loads(original_manifest)
    manifest_data["entries"][0]["sha384"] = "0" * 96
    manifest_path.write_text(json.dumps(manifest_data, sort_keys=True), encoding="utf-8")
    ok, errors = verify_support_bundle_manifest(output_dir)
    assert ok is False
    assert errors
    manifest_path.write_text(original_manifest, encoding="utf-8")

    # 4. Deleted bundled file
    target_file.unlink()
    ok, errors = verify_support_bundle_manifest(output_dir)
    assert ok is False
    assert errors


@pytest.mark.parametrize("fixture_key", ["openai", "email", "win_path", "posix_path"])
def test_fail_closed_rescan_rejects_bypass_redactor_and_emits_nothing(
    tmp_path: Path,
    fixture_key: str,
) -> None:
    fx = _synthetic_fixtures()
    sensitive_value = fx[fixture_key]
    output_dir = tmp_path / f"fail_closed_{fixture_key}"

    with pytest.raises(SupportBundleLeakError) as exc_info:
        build_redacted_support_bundle(
            sources={"diag/report.txt": f"leak={sensitive_value}\n"},
            output_dir=output_dir,
            redactor=_noop_redactor,
        )

    assert sensitive_value not in str(exc_info.value)
    assert not (output_dir / MANIFEST_FILENAME).exists()
    if output_dir.exists():
        assert list(output_dir.rglob("*")) == []


def test_email_scrub_and_leak_scanner_defense_in_depth(tmp_path: Path) -> None:
    fx = _synthetic_fixtures()
    assert scan_bundle_text_for_leaks(f"contact={fx['email']}") != []

    output_dir = tmp_path / "email_default_redactor"
    result = build_redacted_support_bundle(
        sources={"diag/email.txt": f"contact={fx['email']}\n"},
        output_dir=output_dir,
    )
    assert result.total_redaction_hits > 0
    emitted = (output_dir / "diag" / "email.txt").read_text(encoding="utf-8")
    assert fx["email"] not in emitted
    assert scan_bundle_text_for_leaks(emitted) == []


def test_non_utf8_binary_entry_refused_fail_closed(tmp_path: Path) -> None:
    output_dir = tmp_path / "binary_bundle"

    with pytest.raises(SupportBundleLeakError):
        build_redacted_support_bundle(
            sources={"bin/raw.dat": b"\xff\xfe\x80\x81\x00"},
            output_dir=output_dir,
        )

    assert not (output_dir / MANIFEST_FILENAME).exists()
    if output_dir.exists():
        assert list(output_dir.rglob("*")) == []


def test_no_utf8_bom_emitted_and_verifier_rejects_bom_manifest(tmp_path: Path) -> None:
    output_dir = tmp_path / "bom_check"
    result = build_redacted_support_bundle(
        sources={"logs/info.txt": "clean utf8 text\n"},
        output_dir=output_dir,
    )

    for path in output_dir.rglob("*"):
        if path.is_file():
            assert not path.read_bytes().startswith(_UTF8_BOM), f"BOM found in {path.name}"

    manifest_bytes = result.manifest_path.read_bytes()
    result.manifest_path.write_bytes(_UTF8_BOM + manifest_bytes)
    ok, errors = verify_support_bundle_manifest(output_dir)
    assert ok is False
    assert errors


def test_create_zip_archive_contains_redacted_entries_and_manifest(tmp_path: Path) -> None:
    fx = _synthetic_fixtures()
    output_dir = tmp_path / "zip_bundle"
    result = build_redacted_support_bundle(
        sources={"logs/session.log": f"key={fx['openai']}\nowner={fx['email']}\n"},
        output_dir=output_dir,
        create_zip=True,
    )

    assert result.archive_path is not None
    assert result.archive_path.is_file()

    with zipfile.ZipFile(result.archive_path, "r") as zf:
        names = set(zf.namelist())
        assert MANIFEST_FILENAME in names
        assert "logs/session.log" in names
        archived_log = zf.read("logs/session.log").decode("utf-8")
        archived_manifest = zf.read(MANIFEST_FILENAME).decode("utf-8")
        assert fx["openai"] not in archived_log
        assert fx["email"] not in archived_log
        assert fx["openai"] not in archived_manifest
        assert fx["email"] not in archived_manifest


def test_egress_redactor_wrapper_builds_verifiable_bundle(tmp_path: Path) -> None:
    fx = _synthetic_fixtures()
    output_dir = tmp_path / "wrapper_bundle"
    result = egress_build_redacted_support_bundle(
        sources={"state/summary.txt": f"tok={fx['aws']} path={fx['posix_path']}\n"},
        output_dir=output_dir,
        metadata={"contact": fx["email"]},
    )

    assert result.total_redaction_hits > 0
    ok, errors = verify_support_bundle_manifest(output_dir)
    assert ok is True
    assert errors == []


@pytest.mark.parametrize("bad_name", ["../evil.txt", "nested/../../escape.txt", "/abs/path.txt"])
def test_path_traversal_entry_names_rejected_fail_closed(
    tmp_path: Path,
    bad_name: str,
) -> None:
    output_dir = tmp_path / "traversal_bundle"

    with pytest.raises((SupportBundleLeakError, ValueError)):
        build_redacted_support_bundle(
            sources={bad_name: "content\n"},
            output_dir=output_dir,
        )

    assert not (output_dir / MANIFEST_FILENAME).exists()
    if output_dir.exists():
        assert list(output_dir.rglob("*")) == []
