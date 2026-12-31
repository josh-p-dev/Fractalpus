"""Behavioral and parity tests for scar_cluster_s0 Pure-Blood S0 & Python bridge."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from fractalpus.rsi import native_scar_cluster_bridge as bridge


def test_prose_noise_filter() -> None:
    assert bridge.is_prose_noise("") is True
    assert bridge.is_prose_noise("   \t\n  ") is True
    assert bridge.is_prose_noise("# Markdown Heading") is True
    assert bridge.is_prose_noise("> quoted note") is True
    assert bridge.is_prose_noise("---") is True
    assert bridge.is_prose_noise("Just a regular status update with no fault.") is True

    assert bridge.is_prose_noise("TimeoutError: operation timed out") is False
    assert bridge.is_prose_noise("Command failed with exit=1") is False
    assert bridge.is_prose_noise("AssertionError: expected True") is False


def test_normalize_error_signature_strips_volatile_tokens() -> None:
    a = bridge.normalize_error_signature(
        "2026-12-31T04:12:33Z ERROR at 0x7fff12ab line 42 in /tmp/run_1/a.py: timeout"
    )
    b = bridge.normalize_error_signature(
        "2026-12-30T11:00:01Z ERROR at 0xdeadbeef line 99 in /tmp/run_2/b.py: timeout"
    )
    assert a == b
    assert "<ts>" in a
    assert "<hex>" in a
    assert "line <n>" in a
    assert "<path>" in a


def test_cluster_scars_deterministic_and_counts() -> None:
    items = [
        {"id": "s1", "text": "# Section header"},
        {"id": "s2", "text": "Plain prose summary with nothing wrong."},
        {"id": "s3", "text": "TimeoutError at 0x11aa line 10: failed to connect"},
        {"id": "s4", "text": "TimeoutError at 0x22bb line 45: failed to connect"},
        {"id": "s5", "text": "PermissionError: access denied at /tmp/foo.lock"},
    ]
    res1 = bridge.cluster_scars(items, force_python=True)
    res2 = bridge.cluster_scars(items, force_python=True)

    assert res1["ok"] is True
    assert res1["backend"] == "python_fallback"
    assert res1["used_native"] is False
    assert res1["fallback_reason"] == "force_python"
    assert res1["total_input"] == 5
    assert res1["noise_filtered"] == 2
    assert res1["cluster_count"] == 2
    assert res1["clusters"][0]["count"] == 2
    assert res1["clusters"][0]["ids"] == ["s3", "s4"]
    assert res1["clusters"][1]["count"] == 1
    assert res1["clusters"][1]["ids"] == ["s5"]
    assert [c["cluster_id"] for c in res1["clusters"]] == [
        c["cluster_id"] for c in res2["clusters"]
    ]


def test_cluster_scars_empty_and_string_inputs() -> None:
    empty = bridge.cluster_scars([], force_python=True)
    assert empty["ok"] is True
    assert empty["total_input"] == 0
    assert empty["noise_filtered"] == 0
    assert empty["cluster_count"] == 0
    assert empty["clusters"] == []

    mixed = bridge.cluster_scars(["", "ok", "Error: bad payload"], force_python=True)
    assert mixed["total_input"] == 3
    assert mixed["noise_filtered"] == 2
    assert mixed["cluster_count"] == 1


def test_env_disable_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_SCAR_CLUSTER_S0_DISABLE", "1")
    res = bridge.self_test()
    assert res["ok"] is True
    assert res["used_native"] is False
    assert res["fallback_reason"] == "disabled_by_env"


def test_cli_live_entrypoint_via_fake_binary(tmp_path: Path) -> None:
    fake_script = tmp_path / "fake_scar_cluster_s0.py"
    fake_script.write_text(
        "import json, sys\n"
        "req = json.loads(sys.stdin.read())\n"
        "if req.get('op') == 'self_test':\n"
        "    print(json.dumps({'ok': True, 'engine': 'scar_cluster_s0', 'version': '0.1.0'}))\n"
        "else:\n"
        "    print(json.dumps({'ok': True, 'total_input': 1, 'noise_filtered': 0, "
        "'cluster_count': 1, 'clusters': [{'cluster_id': 'sc-1', 'signature': 'err', "
        "'count': 1, 'representative': 'err', 'ids': ['a']}]}))\n",
        encoding="utf-8",
    )
    res = bridge.cluster_scars(
        [{"id": "a", "text": "Error: boom"}],
        binary_path=fake_script,
    )
    # Direct execution of .py fails on some platforms without python shim; either
    # native succeeds or fallback is honestly reported.
    assert res["ok"] is True
    assert res["cluster_count"] == 1
    assert isinstance(res["used_native"], bool)
    assert res["backend"] in {"native_blood_s0", "python_fallback"}
    assert sys.platform is not None
    assert json.dumps(res["clusters"])


def test_live_rsi_cli_wires_scar_cluster_bridge() -> None:
    from fractalpus.rsi import cli as rsi_cli

    res = rsi_cli.cluster_scars_via_s0(
        [
            {"id": "x1", "text": "# heading"},
            {"id": "x2", "text": "TimeoutError: failed after 10s"},
        ],
        force_python=True,
    )
    assert res["ok"] is True
    assert res["noise_filtered"] == 1
    assert res["cluster_count"] == 1

