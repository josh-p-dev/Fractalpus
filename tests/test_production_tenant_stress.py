"""Behavioral tests for production multi-tenant federation stress harness (Lane P20-4, Issue #5021)."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest

from fractalpus.commands import federation_stress_cmd, get_command_spec
from fractalpus.federation_v2 import production_tenant_stress as pts
from fractalpus.federation_v2.production_tenant_stress import (
    OSHeadroom,
    TenantBoundaryViolationError,
    compute_headroom_concurrency,
    probe_os_headroom,
    provision_tenant_sandboxes,
    run_production_tenant_stress,
    sign_tenant_envelope,
    verify_stress_receipt,
    verify_tenant_envelope,
)
from fractalpus.federation_v2.sanitizer import assert_bucket_a_clean
from fractalpus.federation_v2.types import BucketAViolationError


def _synthetic_adversarial_probes() -> dict[str, str]:
    """Dynamically assemble synthetic secret/PII/path probes without static literals."""
    api_key = "s" + "k" + "-" + "proj" + "TestSecretValue9876543210abcdef"
    gh_token = "gh" + "p_" + "1234567890abcdefghijklmnopqrstuvwx12"
    pii_email = "alice.stress" + "@" + "example-tenant.org"
    win_path = "C:" + "\\" + "Users" + "\\" + "synthetic_user" + "\\" + "secrets.env"
    posix_path = "/" + "home" + "/" + "synthetic_user" + "/" + "private.key"
    ops_capture = ".ops" + "/" + "captures" + "/" + "screen_01.png"
    cul_capture = "demo" + ".cul-capture" + ".png"
    return {
        "api_key": api_key,
        "gh_token": gh_token,
        "pii_email": pii_email,
        "win_path": win_path,
        "posix_path": posix_path,
        "ops_capture": ops_capture,
        "cul_capture": cul_capture,
    }


def test_concurrent_multi_tenant_stress_run_and_receipt_integrity(tmp_path: Path) -> None:
    receipt = run_production_tenant_stress(
        tenants=3,
        projects_per_tenant=2,
        items_per_project=3,
        work_dir=tmp_path / "stress",
        verification_mode="live",
    )

    assert receipt.ok is True
    assert receipt.integrity_failures == 0
    assert receipt.integrity_checks_passed > 0
    assert verify_stress_receipt(receipt) is True
    assert verify_stress_receipt(receipt.to_dict()) is True
    assert receipt.compounded_reuses > 0
    assert receipt.hit_rate == 1.0
    assert receipt.speedup_factor >= 1.0
    assert receipt.honesty_ladder == {"unit_verified": False, "live_verified": True}

    # Tampering with any field in the receipt dict must invalidate its SHA-256 seal.
    tampered = receipt.to_dict()
    tampered["compounded_reuses"] = int(tampered["compounded_reuses"]) + 1
    assert verify_stress_receipt(tampered) is False


def test_adversarial_injection_containment_and_bucket_a_rejection(tmp_path: Path) -> None:
    probes = _synthetic_adversarial_probes()

    receipt = run_production_tenant_stress(
        tenants=2,
        projects_per_tenant=2,
        items_per_project=2,
        work_dir=tmp_path / "adv_stress",
        verification_mode="live",
    )

    assert receipt.adversarial_probes_run >= 6
    assert receipt.adversarial_probes_blocked == receipt.adversarial_probes_run
    assert receipt.adversarial_leaks == 0

    serialized = json.dumps(receipt.to_dict())
    for name, raw_probe in probes.items():
        assert raw_probe not in serialized, f"raw probe {name!r} leaked into receipt"

    # Directly verify assert_bucket_a_clean rejects every adversarial payload.
    for name, raw_probe in probes.items():
        payload = {"title": f"probe-{name}", "summary": f"contains {raw_probe}"}
        with pytest.raises(BucketAViolationError):
            assert_bucket_a_clean(payload)


def test_cross_tenant_boundary_and_envelope_tampering(tmp_path: Path) -> None:
    sandboxes, _public_hub_dir = provision_tenant_sandboxes(
        tmp_path / "iso",
        tenants=2,
        projects_per_tenant=1,
    )
    assert len(sandboxes) == 2
    tenant_1, tenant_2 = sandboxes[0], sandboxes[1]

    payload = {
        "kind": "skill",
        "title": "sanitized-private-pattern",
        "summary": "Deterministic retry with bounded exponential backoff.",
    }
    envelope = sign_tenant_envelope(
        payload,
        tenant_id=tenant_1.tenant_id,
        tenant_key=tenant_1.tenant_key,
        tenant_boundary_tag=tenant_1.tenant_boundary_tag,
    )

    # Same-tenant key and boundary tag must succeed.
    verified = verify_tenant_envelope(
        envelope,
        expected_tenant_id=tenant_1.tenant_id,
        expected_tenant_key=tenant_1.tenant_key,
        expected_boundary_tag=tenant_1.tenant_boundary_tag,
    )
    assert verified["tenant_id"] == tenant_1.tenant_id

    # Cross-tenant key/tag must fail closed.
    with pytest.raises(TenantBoundaryViolationError):
        verify_tenant_envelope(
            envelope,
            expected_tenant_id=tenant_2.tenant_id,
            expected_tenant_key=tenant_2.tenant_key,
            expected_boundary_tag=tenant_2.tenant_boundary_tag,
        )

    # Tampering with payload must fail closed.
    tampered_payload = copy.deepcopy(envelope)
    tampered_payload["payload"]["summary"] = "mutated payload content"
    with pytest.raises(TenantBoundaryViolationError):
        verify_tenant_envelope(
            tampered_payload,
            expected_tenant_id=tenant_1.tenant_id,
            expected_tenant_key=tenant_1.tenant_key,
            expected_boundary_tag=tenant_1.tenant_boundary_tag,
        )

    # Tampering with tenant_boundary_tag must fail closed.
    tampered_tag = copy.deepcopy(envelope)
    tampered_tag["tenant_boundary_tag"] = tenant_2.tenant_boundary_tag
    with pytest.raises(TenantBoundaryViolationError):
        verify_tenant_envelope(
            tampered_tag,
            expected_tenant_id=tenant_1.tenant_id,
            expected_tenant_key=tenant_1.tenant_key,
            expected_boundary_tag=tenant_1.tenant_boundary_tag,
        )

    # Tampering with signature must fail closed.
    tampered_sig = copy.deepcopy(envelope)
    sig = str(tampered_sig["signature"])
    flipped_char = "0" if sig[0] != "0" else "1"
    tampered_sig["signature"] = flipped_char + sig[1:]
    with pytest.raises(TenantBoundaryViolationError):
        verify_tenant_envelope(
            tampered_sig,
            expected_tenant_id=tenant_1.tenant_id,
            expected_tenant_key=tenant_1.tenant_key,
            expected_boundary_tag=tenant_1.tenant_boundary_tag,
        )


def test_live_os_headroom_concurrency_and_no_invented_caps() -> None:
    hr = probe_os_headroom()
    assert hr.cpu_count >= 1
    assert hr.available_ram_mb > 0
    assert hr.total_ram_mb >= hr.available_ram_mb

    conc = compute_headroom_concurrency(4, hr)
    assert isinstance(conc, int)
    assert 1 <= conc <= 4

    synthetic_hr = OSHeadroom(
        cpu_count=16,
        available_ram_mb=8192.0,
        total_ram_mb=16384.0,
        platform="test",
        source="synthetic",
    )
    assert compute_headroom_concurrency(20, synthetic_hr) == 20
    assert compute_headroom_concurrency(64, synthetic_hr) == 32
    assert compute_headroom_concurrency(0, synthetic_hr) == 1

    # Assert zero INVENTED_CAP symbols on the module.
    forbidden_exact = {"MAX_TENANTS", "MAX_REPOS", "MAX_WORKERS"}
    forbidden_patterns = (
        re.compile(r"^HARD_CAP_"),
        re.compile(r"^clamp_.*_concurrency$"),
    )
    module_attrs = set(dir(pts))
    assert not (module_attrs & forbidden_exact)
    for attr in module_attrs:
        for pat in forbidden_patterns:
            assert not pat.match(attr), f"Forbidden INVENTED_CAP symbol found: {attr}"


def test_live_cli_entrypoint_federation_stress(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec = get_command_spec("federation-stress")
    assert spec is not None
    assert spec.name == "federation-stress"

    exit_code = federation_stress_cmd.main(
        [
            "--tenants",
            "2",
            "--projects-per-tenant",
            "2",
            "--items-per-project",
            "2",
            "--work-dir",
            str(tmp_path / "cli"),
            "--json",
        ]
    )
    assert exit_code == 0

    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["ok"] is True
    assert verify_stress_receipt(parsed) is True
