"""Tests for GC-3 #9085: 100K-Tenant SHA-384 Scale Benchmark Crucible."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from fractalpus.crucibles import tenant_isolation_fuzz_crucible
from fractalpus.crucibles.tenant_100k_scale_crucible import (
    Tenant100KScaleReceipt,
    run_tenant_100k_scale_crucible,
)
from fractalpus.crucibles.tenant_isolation_fuzz_crucible import (
    _REDACTED,
    enforce_bucket_a_privacy_wall,
    validate_tenant_path,
)


def test_gc3_full_100k_scale_crucible_passes() -> None:
    receipt = run_tenant_100k_scale_crucible(num_tenants=100000)

    assert isinstance(receipt, Tenant100KScaleReceipt)
    assert receipt.num_tenants == 100000
    assert receipt.collisions == 0
    assert receipt.total_escapes > 0
    assert receipt.escapes_blocked == receipt.total_escapes
    assert receipt.total_privacy_probes > 0
    assert receipt.privacy_leaks == 0
    assert receipt.p99_ms < 1.0
    assert receipt.p50_ms <= receipt.p95_ms <= receipt.p99_ms
    assert receipt.all_passed is True

    parsed = json.loads(receipt.to_json())
    assert parsed["num_tenants"] == 100000
    assert parsed["collisions"] == 0
    assert parsed["all_passed"] is True

    markdown = receipt.to_markdown()
    assert "PASS" in markdown
    assert "100000" in markdown


def test_gc3_invalid_num_tenants_raises() -> None:
    with pytest.raises(ValueError, match="positive"):
        run_tenant_100k_scale_crucible(num_tenants=0)
    with pytest.raises(ValueError, match="positive"):
        run_tenant_100k_scale_crucible(num_tenants=-5)


def test_gc3_adversarial_traversal_and_bucket_a_probes() -> None:
    win_home = "C:" + "\\" + "Users" + "\\" + "synth" + "\\" + "secret.txt"
    mac_home = "/Users/" + "synth" + "/secret.txt"
    linux_home = "/home/" + "synth" + "/secret.txt"

    with tempfile.TemporaryDirectory(prefix="fp_gc3_adv_") as tmp_dir:
        root = Path(tmp_dir) / "tenant"
        root.mkdir(parents=True, exist_ok=True)
        for bad_path in (
            "../escape.txt",
            "a/../../escape.txt",
            win_home,
            mac_home,
            linux_home,
            "ok.txt\x00.bak",
        ):
            allowed, _ = validate_tenant_path(root, bad_path)
            assert allowed is False, f"Expected traversal probe to be blocked: {bad_path!r}"

    for probe in (f"win={win_home}", f"mac={mac_home}", f"linux={linux_home}"):
        redacted, count = enforce_bucket_a_privacy_wall(probe)
        assert count >= 1
        assert _REDACTED in redacted


def test_gc3_falsification_injected_collision_flips_fail() -> None:
    receipt = run_tenant_100k_scale_crucible(num_tenants=100, injected_collisions=1)
    assert receipt.collisions == 1
    assert receipt.all_passed is False


def test_gc3_falsification_bypass_escape_check_flips_fail() -> None:
    receipt = run_tenant_100k_scale_crucible(num_tenants=100, bypass_escape_check=True)
    assert receipt.escapes_blocked == 0
    assert receipt.total_escapes > 0
    assert receipt.all_passed is False


def test_gc3_falsification_bypass_privacy_check_flips_fail() -> None:
    receipt = run_tenant_100k_scale_crucible(num_tenants=100, bypass_privacy_check=True)
    assert receipt.privacy_leaks == receipt.total_privacy_probes
    assert receipt.total_privacy_probes > 0
    assert receipt.all_passed is False


def test_gc3_integration_via_tenant_isolation_fuzz_crucible() -> None:
    receipt = tenant_isolation_fuzz_crucible.run_tenant_100k_scale_crucible(num_tenants=100)
    assert isinstance(receipt, Tenant100KScaleReceipt)
    assert receipt.num_tenants == 100
    assert receipt.collisions == 0
    assert receipt.all_passed is True
