"""Behavioral tests for EG-2 #8754 Pure-Blood hook/bus fast-path fallback guard."""

from __future__ import annotations

import json

import pytest

from fractalpus.native_cutover.fastpath_fallback_guard import (
    FallbackReceipt,
    VerdictSofteningError,
    classify_verdict,
    evaluate_with_fallback_guard,
    validate_native_output,
)


def test_valid_native_allow_skips_fallback() -> None:
    fallback_called = False

    def native_fn() -> dict[str, str]:
        return {"decision": "allow", "source": "blood_s0"}

    def fallback_fn() -> dict[str, str]:
        nonlocal fallback_called
        fallback_called = True
        return {"decision": "block"}

    result, receipt = evaluate_with_fallback_guard(
        native_fn,
        fallback_fn,
        operation="hook.pre_tool",
        metadata={"lane": "eg2"},
    )

    assert not fallback_called
    assert result == {"decision": "allow", "source": "blood_s0"}
    assert isinstance(receipt, FallbackReceipt)
    assert receipt.used_fallback is False
    assert receipt.native_verdict == "ALLOW"
    assert receipt.fallback_verdict is None
    assert receipt.final_verdict == "ALLOW"
    assert receipt.reason == "ok"
    assert receipt.native_latency_ms >= 0.0
    assert receipt.fallback_latency_ms == 0.0
    assert receipt.total_latency_ms >= 0.0
    assert receipt.metadata == {"lane": "eg2"}


def test_valid_native_block_skips_fallback() -> None:
    fallback_called = False

    def native_fn() -> dict[str, object]:
        return {"permissionDecision": "deny", "blocked": True}

    def fallback_fn() -> dict[str, str]:
        nonlocal fallback_called
        fallback_called = True
        return {"decision": "allow"}

    result, receipt = evaluate_with_fallback_guard(native_fn, fallback_fn, operation="hook.guard")

    assert not fallback_called
    assert result["permissionDecision"] == "deny"
    assert receipt.used_fallback is False
    assert receipt.native_verdict == "BLOCK"
    assert receipt.final_verdict == "BLOCK"


@pytest.mark.parametrize(
    ("raw_output", "expected_reason"),
    [
        ({}, "native_empty_dict"),
        ("{}", "native_empty_dict"),
        ("", "native_blank_stdout"),
        ("   \n\t  ", "native_blank_stdout"),
        ("{not-json", "native_malformed_json"),
        ("[]", "native_non_dict_json:list"),
        ('"ok"', "native_non_dict_json:str"),
        ("42", "native_non_dict_json:int"),
        (None, "native_returned_none"),
    ],
)
def test_invalid_or_empty_native_output_routes_to_fallback(
    raw_output: object,
    expected_reason: str,
) -> None:
    result, receipt = evaluate_with_fallback_guard(
        lambda: raw_output,
        lambda: {"decision": "block", "oracle": "python"},
        operation="bus.dispatch",
    )

    assert result == {"decision": "block", "oracle": "python"}
    assert receipt.used_fallback is True
    assert receipt.reason == expected_reason
    assert receipt.fallback_verdict == "BLOCK"
    assert receipt.final_verdict == "BLOCK"
    assert receipt.native_latency_ms >= 0.0
    assert receipt.fallback_latency_ms >= 0.0
    assert receipt.total_latency_ms >= 0.0


def test_native_exception_routes_to_fallback_with_deterministic_reason() -> None:
    def boom() -> dict[str, str]:
        raise TimeoutError("native timed out")

    result, receipt = evaluate_with_fallback_guard(
        boom,
        lambda: {"verdict": "allow"},
        operation="hook.post_tool",
    )

    assert result == {"verdict": "allow"}
    assert receipt.used_fallback is True
    assert receipt.reason == "native_exception:TimeoutError"
    assert receipt.final_verdict == "ALLOW"


def test_verdict_monotonicity_raises_on_block_to_allow_via_hint() -> None:
    def boom() -> dict[str, str]:
        raise RuntimeError("partial native failure after block")

    with pytest.raises(VerdictSofteningError) as exc_info:
        evaluate_with_fallback_guard(
            boom,
            lambda: {"decision": "allow"},
            operation="hook.security",
            native_verdict_hint="BLOCK",
        )

    err = exc_info.value
    assert err.native_verdict == "BLOCK"
    assert err.fallback_verdict == "ALLOW"
    assert err.reason == "native_exception:RuntimeError"
    assert err.operation == "hook.security"


def test_verdict_monotonicity_allows_non_softening_transitions() -> None:
    _, block_to_block = evaluate_with_fallback_guard(
        dict,
        lambda: {"action": "block"},
        operation="hook.security",
        native_verdict_hint="deny",
    )
    assert block_to_block.used_fallback is True
    assert block_to_block.native_verdict == "BLOCK"
    assert block_to_block.fallback_verdict == "BLOCK"

    _, allow_to_block = evaluate_with_fallback_guard(
        lambda: "",
        lambda: {"blocked": True},
        operation="hook.security",
        native_verdict_hint="allow",
    )
    assert allow_to_block.used_fallback is True
    assert allow_to_block.native_verdict == "ALLOW"
    assert allow_to_block.fallback_verdict == "BLOCK"

    _, allow_to_allow = evaluate_with_fallback_guard(
        lambda: None,
        lambda: {"allow": True},
        operation="hook.security",
        native_verdict_hint="allow",
    )
    assert allow_to_allow.used_fallback is True
    assert allow_to_allow.native_verdict == "ALLOW"
    assert allow_to_allow.fallback_verdict == "ALLOW"


def test_receipt_to_dict_is_json_serializable() -> None:
    _, receipt = evaluate_with_fallback_guard(
        lambda: "   ",
        lambda: {"decision": "deny"},
        operation="bus.guard",
        metadata={"issue": 8754},
    )

    payload = receipt.to_dict()
    encoded = json.dumps(payload)
    decoded = json.loads(encoded)

    assert decoded["operation"] == "bus.guard"
    assert decoded["used_fallback"] is True
    assert decoded["reason"] == "native_blank_stdout"
    assert decoded["final_verdict"] == "BLOCK"
    assert decoded["metadata"] == {"issue": 8754}
    assert isinstance(decoded["native_latency_ms"], float)
    assert isinstance(decoded["fallback_latency_ms"], float)
    assert isinstance(decoded["total_latency_ms"], float)


def test_helpers_classify_and_validate_consistently() -> None:
    assert classify_verdict({"permissionDecision": "DENY"}) == "BLOCK"
    assert classify_verdict({"allow": False}) == "BLOCK"
    assert classify_verdict({"verdict": "allow"}) == "ALLOW"
    assert classify_verdict({"ok": True}) == "ALLOW"
    assert classify_verdict({}) is None

    valid, reason = validate_native_output('{"decision": "allow"}')
    assert valid == {"decision": "allow"}
    assert reason is None


def test_blood_s0_fastpath_uses_fallback_guard_for_empty_native_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: object,
) -> None:
    from pathlib import Path
    from types import SimpleNamespace

    from fractalpus.native_cutover import __main__ as _native_main  # noqa: F401
    from fractalpus.native_cutover import blood_s0_fastpath

    fake_bin = Path(str(tmp_path)) / "fractalpus-native"
    fake_bin.write_text("", encoding="utf-8")

    blood_s0_fastpath.clear_fastpath_caches()
    monkeypatch.setattr(
        blood_s0_fastpath,
        "run_hidden",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="{}"),
    )
    res = blood_s0_fastpath.scan_diff_batch_fast(
        [{"path": "a.py", "content": "x = 1"}],
        env={"FRACTALPUS_NATIVE_BIN": str(fake_bin)},
    )
    assert res["backend"] == "python"
    assert res["fallback_reason"] == "native_empty_dict"
    assert res["ok"] is True
    blood_s0_fastpath.clear_fastpath_caches()
