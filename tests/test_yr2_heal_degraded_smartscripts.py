"""Behavioral tests for YR-2 (#7650): heal 3 degraded core SmartScripts."""

from __future__ import annotations

from fractalpus.smartscripts.depot_harness_bridge import (
    DEFAULT_DEGRADED_PACKS,
    PROVENANCE_HARNESS_LIVE,
    PROVENANCE_INTEL_UNAVAILABLE,
    PROVENANCE_S0_DETERMINISTIC,
    PROVENANCE_S1_JEV_LIVE,
    PackHealthReceipt,
    auto_recover_degraded_pack,
    create_bus_harness_adapter,
    diagnose_degraded_packs,
    diagnose_pack_health,
    route_failure_to_upgrade,
)


def _fake_secret_token() -> str:
    return "sk-" + "or-v1-" + "z9y8x7w6v5u4t3s2r1q0"


def test_diagnose_default_degraded_packs_without_probe_never_claims_healthy() -> None:
    receipts = diagnose_degraded_packs()
    assert len(receipts) == len(DEFAULT_DEGRADED_PACKS)
    by_id = {r.pack_id: r for r in receipts}
    for pack_id in ("blood-check", "blood-test", "retire-and-prune"):
        assert pack_id in by_id
        receipt = by_id[pack_id]
        assert isinstance(receipt, PackHealthReceipt)
        assert receipt.status == "degraded"
        assert receipt.is_degraded is True
        assert receipt.provenance == PROVENANCE_INTEL_UNAVAILABLE
        assert receipt.root_cause
        assert receipt.recommended_action


def test_diagnose_pack_health_classifies_healthy_vs_degraded_with_redaction() -> None:
    healthy = diagnose_pack_health(
        "py-lint",
        probe_receipt={
            "pack_id": "py-lint",
            "ok": True,
            "exit_code": 0,
            "provenance": PROVENANCE_S0_DETERMINISTIC,
        },
    )
    assert healthy.status == "healthy"
    assert healthy.is_degraded is False
    assert healthy.recommended_action == "none"

    secret = _fake_secret_token()
    degraded = diagnose_pack_health(
        "blood-check",
        probe_receipt={
            "pack_id": "blood-check",
            "ok": False,
            "exit_code": 2,
            "error": f"compiler missing; token={secret}",
        },
    )
    assert degraded.status == "degraded"
    assert degraded.is_degraded is True
    assert secret not in degraded.root_cause
    assert "openai_or_openrouter_key" in degraded.airlock_findings
    assert degraded.signature_hash


def test_auto_recover_honors_privacy_and_never_fakes_success() -> None:
    adapter = create_bus_harness_adapter(
        is_local=False,
        runner=lambda _a, _i, _t: (0, "should not run", ""),
    )
    result = auto_recover_degraded_pack(
        "blood-test",
        privacy="local_only",
        harness_adapter=adapter,
    )
    assert result["recovery_attempted"] is True
    assert result["recovered"] is False
    assert result["provenance"] == PROVENANCE_INTEL_UNAVAILABLE
    assert result["upgrade_result"]["harness_receipt"]["ok"] is False


def test_auto_recover_succeeds_only_with_ok_harness_and_verified_sterile_check() -> None:
    adapter = create_bus_harness_adapter(
        is_local=True,
        runner=lambda _a, _i, _t: (0, "patched retire-and-prune", ""),
    )
    s1_client = lambda _sig: {
        "category": "missing_binary",
        "confidence": 0.92,
        "provenance": PROVENANCE_S1_JEV_LIVE,
        "rationale": "prune binary path stale",
        "recommended_tier": "s2_5_harness",
    }

    failed_verify = auto_recover_degraded_pack(
        "retire-and-prune",
        probe_receipt={"ok": False, "exit_code": 1, "error": "stale manifest"},
        s1_client=s1_client,
        harness_adapter=adapter,
        sterile_verifier=lambda _ctx: False,
    )
    assert failed_verify["recovery_attempted"] is True
    assert failed_verify["recovered"] is False
    assert failed_verify["provenance"] == PROVENANCE_HARNESS_LIVE

    passed_verify = auto_recover_degraded_pack(
        "retire-and-prune",
        probe_receipt={"ok": False, "exit_code": 1, "error": "stale manifest"},
        s1_client=s1_client,
        harness_adapter=adapter,
        sterile_verifier=lambda _ctx: True,
    )
    assert passed_verify["recovery_attempted"] is True
    assert passed_verify["recovered"] is True
    assert passed_verify["provenance"] == PROVENANCE_HARNESS_LIVE


def test_route_failure_to_upgrade_healthy_pack_remains_untriggered() -> None:
    result = route_failure_to_upgrade(
        {"pack_id": "py-test", "ok": True, "exit_code": 0, "provenance": PROVENANCE_S0_DETERMINISTIC}
    )
    assert result.triggered is False
    assert result.provenance == PROVENANCE_S0_DETERMINISTIC
