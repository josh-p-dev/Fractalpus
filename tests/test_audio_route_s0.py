"""Behavioral and native-vs-Python parity tests for audio_route_s0."""

from __future__ import annotations

import pytest

from fractalpus.desktop_pool.native_audio_route_bridge import (
    ENGINE_NAME,
    ENGINE_VERSION,
    classify_audio_route_reason,
    find_audio_route_binary,
    self_test,
    validate_audio_routes,
    validate_audio_routes_python,
)


def _sample_routes() -> list[dict[str, object]]:
    return [
        {
            "pid": 101,
            "seat_id": "seat-1",
            "process_name": "app-ok",
            "endpoint_id": "virt-1",
            "expected_endpoint_id": "virt-1",
            "sample_rate_hz": 48000,
            "volume_pct": 80,
            "muted": False,
            "leak_to_primary": False,
        },
        {
            "pid": 102,
            "seat_id": "seat-2",
            "process_name": "app-muted",
            "endpoint_id": "virt-2",
            "expected_endpoint_id": "virt-2",
            "sample_rate_hz": 48000,
            "volume_pct": 0,
            "muted": True,
            "leak_to_primary": False,
        },
        {
            "pid": 103,
            "seat_id": "seat-3",
            "process_name": "app-leak",
            "endpoint_id": "primary-speakers",
            "expected_endpoint_id": "virt-3",
            "sample_rate_hz": 48000,
            "volume_pct": 50,
            "muted": False,
            "leak_to_primary": True,
        },
        {
            "pid": 104,
            "seat_id": "seat-4",
            "process_name": "app-mismatch",
            "endpoint_id": "virt-wrong",
            "expected_endpoint_id": "virt-4",
            "sample_rate_hz": 48000,
            "volume_pct": 50,
            "muted": False,
            "leak_to_primary": False,
        },
        {
            "pid": 105,
            "seat_id": "seat-5",
            "process_name": "app-bad-rate",
            "endpoint_id": "virt-5",
            "expected_endpoint_id": "virt-5",
            "sample_rate_hz": 0,
            "volume_pct": 50,
            "muted": False,
            "leak_to_primary": False,
        },
        {
            "pid": 106,
            "seat_id": "seat-6",
            "process_name": "app-bad-vol",
            "endpoint_id": "virt-6",
            "expected_endpoint_id": "virt-6",
            "sample_rate_hz": 48000,
            "volume_pct": 120,
            "muted": False,
            "leak_to_primary": False,
        },
    ]


def test_python_fallback_classifies_all_reason_codes() -> None:
    resp = validate_audio_routes_python(_sample_routes())

    assert resp["ok"] is True
    assert resp["backend"] == "python_fallback"
    assert resp["engine"] == ENGINE_NAME
    assert resp["valid_count"] == 2
    assert resp["invalid_count"] == 4

    assert [item["reason"] for item in resp["valid"]] == ["ok", "muted"]
    reasons = {item["process_name"]: item["reason"] for item in resp["invalid"]}
    assert reasons == {
        "app-leak": "leak_to_primary",
        "app-mismatch": "endpoint_mismatch",
        "app-bad-rate": "invalid_sample_rate",
        "app-bad-vol": "invalid_volume",
    }


def test_python_fallback_self_test() -> None:
    resp = self_test(force_python=True)
    assert resp == {
        "ok": True,
        "backend": "python_fallback",
        "engine": ENGINE_NAME,
        "version": ENGINE_VERSION,
    }


def test_classify_live_entrypoint_single_entries() -> None:
    sample = _sample_routes()
    assert classify_audio_route_reason(sample[0]) == "ok"
    assert classify_audio_route_reason(sample[1]) == "muted"
    assert classify_audio_route_reason(sample[2]) == "leak_to_primary"
    assert classify_audio_route_reason(sample[3]) == "endpoint_mismatch"
    assert classify_audio_route_reason(sample[4]) == "invalid_sample_rate"
    assert classify_audio_route_reason(sample[5]) == "invalid_volume"


def test_native_vs_python_parity() -> None:
    binary = find_audio_route_binary()
    if binary is None:
        pytest.skip("audio_route_s0 native binary not built yet")

    native_st = self_test(binary_path=binary)
    py_st = self_test(force_python=True)
    assert {"ok", "backend", "engine", "version"} <= set(native_st.keys())
    assert {"ok", "backend", "engine", "version"} <= set(py_st.keys())
    assert native_st["ok"] is True
    assert native_st["engine"] == ENGINE_NAME
    assert native_st["version"] == ENGINE_VERSION

    routes = _sample_routes()
    native_resp = validate_audio_routes(routes, binary_path=binary)
    py_resp = validate_audio_routes(routes, force_python=True)

    assert {"ok", "backend", "engine", "valid", "invalid", "valid_count", "invalid_count"} <= set(
        native_resp.keys()
    )
    assert native_resp["ok"] is True
    assert native_resp["backend"] == "blood_s0"
    assert native_resp["valid_count"] == py_resp["valid_count"]
    assert native_resp["invalid_count"] == py_resp["invalid_count"]
    assert native_resp["valid"] == py_resp["valid"]
    assert native_resp["invalid"] == py_resp["invalid"]


def test_desktop_pool_live_reexport_entrypoint() -> None:
    from fractalpus.desktop_pool import (
        classify_audio_route_reason as pool_classify,
    )
    from fractalpus.desktop_pool import (
        validate_audio_routes as pool_validate,
    )

    sample = _sample_routes()
    assert pool_classify(sample[0]) == "ok"
    assert pool_classify(sample[2]) == "leak_to_primary"
    resp = pool_validate(sample, force_python=True)
    assert resp["ok"] is True
    assert resp["valid_count"] == 2
    assert resp["invalid_count"] == 4
