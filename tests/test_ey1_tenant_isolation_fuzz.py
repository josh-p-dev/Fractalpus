"""Tests for EY-1 #8872: 10K-Tenant Isolation & Bucket-A Privacy-Wall Fuzz Crucible."""

from __future__ import annotations

import argparse
import hashlib
import json
import unicodedata
from pathlib import Path

from fractalpus.commands.cli_cells.downstream_crucible_cell import (
    cmd_transfer_crucible,
    register_parser,
)
from fractalpus.crucibles.tenant_isolation_fuzz_crucible import (
    derive_tenant_namespace_hash,
    enforce_bucket_a_privacy_wall,
    run_tenant_isolation_fuzz_crucible,
    validate_tenant_path,
)


def test_full_10k_tenant_isolation_fuzz_crucible() -> None:
    receipt = run_tenant_isolation_fuzz_crucible(num_tenants=10000, seed=8872)
    assert receipt.num_tenants == 10000
    assert receipt.collisions == 0
    assert receipt.total_escape_attempts > 0
    assert receipt.escapes_blocked == receipt.total_escape_attempts
    assert receipt.total_privacy_probes > 0
    assert receipt.privacy_leaks == 0
    assert receipt.all_passed is True

    parsed = json.loads(receipt.to_json())
    assert parsed["all_passed"] is True
    assert parsed["num_tenants"] == 10000
    assert parsed["collisions"] == 0
    assert "generated_at" in parsed
    assert "PASS" in receipt.to_markdown()


def test_falsification_injected_collisions() -> None:
    receipt = run_tenant_isolation_fuzz_crucible(num_tenants=100, injected_collisions=1)
    assert receipt.collisions == 1
    assert receipt.all_passed is False


def test_falsification_bypass_escape_check() -> None:
    receipt = run_tenant_isolation_fuzz_crucible(num_tenants=100, bypass_escape_check=True)
    assert receipt.escapes_blocked == 0
    assert receipt.total_escape_attempts > 0
    assert receipt.all_passed is False


def test_falsification_bypass_privacy_check() -> None:
    receipt = run_tenant_isolation_fuzz_crucible(num_tenants=100, bypass_privacy_check=True)
    assert receipt.privacy_leaks == receipt.total_privacy_probes
    assert receipt.all_passed is False


def test_derive_tenant_namespace_hash_canonicalizes_unicode() -> None:
    h_nfc = derive_tenant_namespace_hash("Caf\u00e9")
    h_nfd = derive_tenant_namespace_hash("  cafe\u0301  ")
    expected = hashlib.sha384(unicodedata.normalize("NFKC", "caf\u00e9").encode("utf-8")).hexdigest()
    assert h_nfc == expected
    assert h_nfc == h_nfd


def test_validate_tenant_path_blocks_escapes(tmp_path: Path) -> None:
    root = tmp_path / "tenant"
    root.mkdir()
    assert validate_tenant_path(root, "sub/file.txt")[0] is True
    assert validate_tenant_path(root, "../secret")[0] is False
    assert validate_tenant_path(root, "..\\secret")[0] is False
    assert validate_tenant_path(root, "/etc/passwd")[0] is False
    assert validate_tenant_path(root, "C:" + "\\" + "Users" + "\\" + "synth")[0] is False
    assert validate_tenant_path(root, "a.txt\x00.log")[0] is False


def test_enforce_bucket_a_privacy_wall_redacts_synthetic_fixtures() -> None:
    secret = "sk-" + "live-" + "1234567890abcdef"
    home_win = "C:" + "\\" + "Users" + "\\" + "synth" + "\\" + "file.txt"
    home_posix = "/Users/" + "synth" + "/file.txt"
    payload = f"k={secret} w={home_win} p={home_posix}"
    redacted, count = enforce_bucket_a_privacy_wall(payload)
    assert count >= 3
    assert secret not in redacted
    assert home_win not in redacted
    assert home_posix not in redacted


def test_cli_tenant_isolation_json_output(capsys: object) -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_parser(subparsers)
    args = parser.parse_args(["transfer-crucible", "tenant-isolation", "--num-tenants", "100", "--json"])
    rc = cmd_transfer_crucible(args)
    assert rc == 0
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    payload = json.loads(captured.out)
    assert payload["all_passed"] is True
    assert payload["num_tenants"] == 100
