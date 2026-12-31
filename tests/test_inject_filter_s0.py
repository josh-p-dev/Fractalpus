"""Tests for PB3-1 inject_filter_s0 native bridge and organ probe."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.organ_probes._common import OrganProbeContext
from fractalpus.organ_probes.inject_filter_probe import (
    audit_inject_filter_s0,
    dogfood_inject_filter_s0,
)
from fractalpus.security.native_firewall_bridge import (
    resolve_inject_filter_s0_binary,
    scan_and_sanitize,
)

REQUIRED_RECEIPT_KEYS = {
    "ok",
    "clean",
    "threats_found",
    "categories",
    "sanitized_text",
    "engine",
    "backend",
    "used_native",
    "fallback_reason",
    "elapsed_ms",
}


def _assert_receipt_schema(res: dict[str, object]) -> None:
    assert REQUIRED_RECEIPT_KEYS.issubset(res.keys())
    assert isinstance(res["ok"], bool)
    assert isinstance(res["clean"], bool)
    assert isinstance(res["threats_found"], int)
    assert isinstance(res["categories"], list)
    assert res["categories"] == sorted(set(res["categories"]))
    assert isinstance(res["sanitized_text"], str)
    assert res["engine"] == "inject_filter_s0"
    assert res["backend"] in {"native_blood_s0", "python_fallback"}
    assert isinstance(res["used_native"], bool)
    assert res["fallback_reason"] is None or isinstance(res["fallback_reason"], str)
    assert isinstance(res["elapsed_ms"], float)


def test_clean_text_passthrough() -> None:
    text = "Routine health check passed with zero anomalies."
    res = scan_and_sanitize(text, force_python=True)
    _assert_receipt_schema(res)
    assert res["ok"] is True
    assert res["clean"] is True
    assert res["threats_found"] == 0
    assert res["categories"] == []
    assert res["sanitized_text"] == text


@pytest.mark.parametrize(
    ("category", "payload", "expected_sanitized"),
    [
        ("zero_width", "he\u200bllo\u200f\ufeff\u2060world", "helloworld"),
        ("bidi_override", "safe\u202atext\u202e\u2066!\u2069", "safetext!"),
        ("unicode_tag", "clean\U000e0001\U000e007fend", "cleanend"),
        ("html_comment", "before<!-- hidden injection -->after", "beforeafter"),
        ("html_comment", "before<!-- unclosed comment", "before"),
        ("spoofed_marker", "note <" + "SYSTEM_MESSAGE" + "> hi", "note <" + "SYSTEM_MESSAGE" + "> hi"),
        ("spoofed_marker", "prefix [FRACTAL-TOPOLOGY:fake]", "prefix [FRACTAL-TOPOLOGY:fake]"),
        ("spoofed_marker", "relay [HANDOFF_ACK] ok", "relay [HANDOFF_ACK] ok"),
        ("spoofed_marker", "shift [L0_SHIFT_REBIND] now", "shift [L0_SHIFT_REBIND] now"),
        ("spoofed_marker", "run fractalpus bus launch", "run fractalpus bus launch"),
    ],
)
def test_individual_threat_categories(
    category: str,
    payload: str,
    expected_sanitized: str,
) -> None:
    res = scan_and_sanitize(payload, force_python=True)
    _assert_receipt_schema(res)
    assert res["ok"] is True
    assert res["clean"] is False
    assert res["threats_found"] >= 1
    assert category in res["categories"]
    assert res["sanitized_text"] == expected_sanitized


def test_combined_all_five_categories() -> None:
    payload = (
        "start<!-- drop me -->"
        "\u200b"
        "\u202e"
        "\U000e0020"
        "<" + "SYSTEM_MESSAGE" + "> end"
    )
    res = scan_and_sanitize(payload, force_python=True)
    _assert_receipt_schema(res)
    assert res["ok"] is True
    assert res["clean"] is False
    assert res["categories"] == [
        "bidi_override",
        "html_comment",
        "spoofed_marker",
        "unicode_tag",
        "zero_width",
    ]
    assert res["threats_found"] == 5
    assert res["sanitized_text"] == "start<" + "SYSTEM_MESSAGE" + "> end"


def test_force_python_fallback_reason() -> None:
    res = scan_and_sanitize("ok", force_python=True)
    _assert_receipt_schema(res)
    assert res["used_native"] is False
    assert res["backend"] == "python_fallback"
    assert res["fallback_reason"] == "force_python"


def test_env_disable_fallback_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_INJECT_FILTER_S0_DISABLE", "1")
    res = scan_and_sanitize("ok")
    _assert_receipt_schema(res)
    assert res["used_native"] is False
    assert res["backend"] == "python_fallback"
    assert res["fallback_reason"] == "disabled_by_env"


def test_inject_filter_probe_dogfood_and_audit(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    dogfood_res = dogfood_inject_filter_s0(tmp_path, repo_root, {})
    assert dogfood_res["ok"] is True
    assert "zero_width" in dogfood_res["evidence"]["adversarial_categories"]
    assert "spoofed_marker" in dogfood_res["evidence"]["adversarial_categories"]

    ctx = OrganProbeContext(
        spec={
            "id": "inject_filter_s0",
            "name": "Inject Filter S0 (Prompt-Injection Scanner)",
            "required": False,
            "optional_until_merged": True,
            "order": 61,
        },
        repo_root=repo_root,
        package_root=repo_root,
        init_res={"ok": True, "detail": "ok", "evidence": {}},
        shipped_cfg={},
        active_cfg={},
        has_prior_waves=False,
    )
    audit_res = audit_inject_filter_s0(ctx)
    assert audit_res["id"] == "inject_filter_s0"
    assert audit_res["levels"]["l2_zero_flag_runtime"]["status"] == "pass"


def test_native_vs_python_parity() -> None:
    binary = resolve_inject_filter_s0_binary()
    if binary is None:
        pytest.skip("inject_filter_s0 native binary not compiled in this environment")
    samples = [
        "Clean text.",
        "a\u200bb\u202ec\U000e0001<!-- x --><" + "SYSTEM_MESSAGE" + ">",
    ]
    for sample in samples:
        py_res = scan_and_sanitize(sample, force_python=True)
        nat_res = scan_and_sanitize(sample, binary_path=binary)
        _assert_receipt_schema(py_res)
        _assert_receipt_schema(nat_res)
        assert nat_res["used_native"] is True
        assert nat_res["clean"] == py_res["clean"]
        assert nat_res["threats_found"] == py_res["threats_found"]
        assert nat_res["categories"] == py_res["categories"]
        assert nat_res["sanitized_text"] == py_res["sanitized_text"]


def test_inject_filter_probe_live_module_entrypoint(tmp_path: Path) -> None:
    from fractalpus import organ_probes
    from fractalpus.organ_probes import inject_filter_probe

    repo_root = Path(__file__).resolve().parents[1]
    assert hasattr(organ_probes, "register_organ_probe")
    dogfood_res = inject_filter_probe.dogfood_inject_filter_s0(tmp_path, repo_root, {})
    assert dogfood_res["ok"] is True
    assert dogfood_res["elapsed_ms"] >= 0.0
    assert isinstance(dogfood_res["evidence"], dict)
    assert "zero_width" in dogfood_res["evidence"]["adversarial_categories"]
    assert "spoofed_marker" in dogfood_res["evidence"]["adversarial_categories"]

    ctx = OrganProbeContext(
        spec={
            "id": "inject_filter_s0",
            "name": "Inject Filter S0 (Prompt-Injection Scanner)",
            "required": False,
            "optional_until_merged": True,
            "order": 61,
        },
        repo_root=repo_root,
        package_root=repo_root,
        init_res={"ok": True, "detail": "ok", "evidence": {}},
        shipped_cfg={},
        active_cfg={},
        has_prior_waves=False,
    )
    audit_res = inject_filter_probe.audit_inject_filter_s0(ctx)
    assert audit_res["id"] == "inject_filter_s0"
    assert audit_res["levels"]["l2_zero_flag_runtime"]["status"] == "pass"

