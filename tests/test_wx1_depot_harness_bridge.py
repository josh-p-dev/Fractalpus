"""Tests for fractalpus.smartscripts.depot_harness_bridge (WX-1, #7334)."""

from __future__ import annotations

from fractalpus.smartscripts.depot_harness_bridge import (
    DEFAULT_DEGRADED_PACKS,
    PROVENANCE_HARNESS_LIVE,
    PROVENANCE_INTEL_UNAVAILABLE,
    PROVENANCE_S0_DETERMINISTIC,
    PROVENANCE_S1_JEV_LIVE,
    BusEphemeralHarnessAdapter,
    capture_failure_signature,
    check_privacy_policy,
    classify_failure_s1,
    create_bus_harness_adapter,
    route_failure_to_upgrade,
    scrub_airlock_payload,
)


def _fake_secret_token() -> str:
    return "sk-" + "or-v1-" + "a1b2c3d4e5f6g7h8i9j0"


def _fake_github_token() -> str:
    return "ghp_" + "A1B2C3D4E5F6G7H8I9J0K1L2"


def test_airlock_scrubs_secrets_before_dispatch() -> None:
    secret_a = _fake_secret_token()
    secret_b = _fake_github_token()
    raw = f"API_KEY={secret_a} bearer {secret_b} ok"
    redacted, findings = scrub_airlock_payload(raw)

    assert secret_a not in redacted
    assert secret_b not in redacted
    assert "[REDACTED]" in redacted
    assert "openai_or_openrouter_key" in findings
    assert "github_token" in findings


def test_privacy_wall_refuses_remote_harness_for_local_only() -> None:
    allowed, reason = check_privacy_policy("local_only", is_local=False)
    assert allowed is False
    assert reason is not None

    called = False

    def _runner(_argv: list[str], _inp: str, _timeout: float) -> tuple[int, str, str]:
        nonlocal called
        called = True
        return 0, "should not run", ""

    adapter = create_bus_harness_adapter(is_local=False, runner=_runner)
    receipt = adapter.invoke("inspect logs", privacy="local_only")
    assert receipt.ok is False
    assert receipt.provenance == PROVENANCE_INTEL_UNAVAILABLE
    assert called is False


def test_adapter_invokes_with_live_provenance_and_redacted_stdin() -> None:
    captured: dict[str, object] = {}
    secret = _fake_secret_token()

    def _runner(argv: list[str], inp: str, timeout: float) -> tuple[int, str, str]:
        captured["argv"] = argv
        captured["inp"] = inp
        captured["timeout"] = timeout
        return 0, f"patched ok; echo={secret}", ""

    adapter = BusEphemeralHarnessAdapter(
        harness_name="antigravity_bus_sniper",
        is_local=False,
        runner=_runner,
    )
    receipt = adapter.invoke(f"fix pack with {secret}", mode="sniper", timeout_s=15.0)

    assert receipt.ok is True
    assert receipt.exit_code == 0
    assert receipt.provenance == PROVENANCE_HARNESS_LIVE
    assert secret not in str(captured["inp"])
    assert secret not in receipt.stdout_summary
    assert "openai_or_openrouter_key" in receipt.airlock_findings
    assert "launch-sniper" in list(captured["argv"])  # type: ignore[arg-type]


def test_adapter_block_on_airlock_findings() -> None:
    secret = _fake_secret_token()
    adapter = create_bus_harness_adapter(
        block_on_airlock_findings=True,
        runner=lambda _a, _i, _t: (0, "ok", ""),
    )
    receipt = adapter.invoke(f"token={secret}")
    assert receipt.ok is False
    assert receipt.provenance == PROVENANCE_INTEL_UNAVAILABLE
    assert receipt.airlock_findings


def test_adapter_unavailable_binary_returns_explicit_intel_unavailable() -> None:
    adapter = create_bus_harness_adapter(command_bin="nonexistent_fractalpus_bin_wx1")
    receipt = adapter.invoke("hello")
    assert receipt.ok is False
    assert receipt.provenance == PROVENANCE_INTEL_UNAVAILABLE
    assert receipt.exit_code == 127


def test_invoke_process_duck_typed_compat() -> None:
    adapter = create_bus_harness_adapter(
        runner=lambda argv, _inp, _t: (0, " ".join(argv), ""),
    )
    result = adapter.invoke_process(["echo", "hi"], privacy="standard")
    assert isinstance(result, dict)
    assert result["ok"] is True
    assert result["provenance"] == PROVENANCE_HARNESS_LIVE


def test_capture_failure_signature_scrubs_and_flags_degraded() -> None:
    secret = _fake_secret_token()
    sig = capture_failure_signature(
        {
            "pack_id": "blood-check",
            "exit_code": 1,
            "provenance": "s1_deterministic_fallback",
            "error": f"boom with {secret}",
        },
        fallback_count=2,
    )
    assert sig.pack_id == "blood-check"
    assert sig.is_degraded is True
    assert secret not in sig.error_summary
    assert len(sig.signature_hash) == 16


def test_classify_failure_s1_never_fakes_aligned_when_unavailable() -> None:
    sig = capture_failure_signature({"pack_id": "blood-test", "exit_code": 1})
    cls = classify_failure_s1(sig, s1_client=None)
    assert cls.provenance == PROVENANCE_INTEL_UNAVAILABLE
    assert cls.category == "intelligence_unavailable"


def test_route_failure_to_upgrade_healthy_pack_does_not_trigger() -> None:
    result = route_failure_to_upgrade(
        {"pack_id": "pulse", "ok": True, "exit_code": 0, "provenance": "s0_deterministic"}
    )
    assert result.triggered is False
    assert result.provenance == PROVENANCE_S0_DETERMINISTIC
    assert result.harness_receipt is None


def test_route_failure_to_upgrade_end_to_end_with_sterile_verifier() -> None:
    assert "blood-check" in DEFAULT_DEGRADED_PACKS
    verified_payloads: list[dict[str, object]] = []

    def _s1_client(_sig: object) -> dict[str, object]:
        return {
            "category": "brittle_s0_parsing",
            "confidence": 0.91,
            "provenance": PROVENANCE_S1_JEV_LIVE,
            "rationale": "exit code 1 on stderr regex mismatch",
            "recommended_tier": "s2_5_harness",
        }

    adapter = create_bus_harness_adapter(
        runner=lambda _a, _i, _t: (0, "synthesized resilient manifest", ""),
    )

    result = route_failure_to_upgrade(
        {"pack_id": "blood-check", "ok": False, "exit_code": 1, "error": "parse failure"},
        s1_client=_s1_client,
        harness_adapter=adapter,
        sterile_verifier=lambda p: (verified_payloads.append(p) or True),
    )

    assert result.triggered is True
    assert result.classification is not None
    assert result.classification.provenance == PROVENANCE_S1_JEV_LIVE
    assert result.classification.category == "brittle_s0_parsing"
    assert result.harness_receipt is not None
    assert result.harness_receipt.provenance == PROVENANCE_HARNESS_LIVE
    assert result.sterile_verified is True
    assert len(verified_payloads) == 1


def test_depot_v040_crucible_live_failure_invokes_upgrade_route() -> None:
    from fractalpus.smartscripts.depot_v040_crucible import run_depot_v040_e2e_crucible

    result = run_depot_v040_e2e_crucible(
        sterile_temp=True,
        simulate_depot_absent=True,
        live_mode=True,
        tier_receipts={},
    )
    assert result["live_mode"] is True
    assert result["ok"] is False
    upgrade_route = result["upgrade_route"]
    assert upgrade_route["triggered"] is True
    assert upgrade_route["signature"]["pack_id"] == "depot_v040_crucible"
    assert upgrade_route["provenance"] == PROVENANCE_INTEL_UNAVAILABLE
