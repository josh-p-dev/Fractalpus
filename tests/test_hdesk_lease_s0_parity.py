"""Behavioral lifecycle, expiry, and native-vs-Python parity tests for hdesk_lease_s0."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.native_hdesk_lease_bridge import (
    ENGINE_NAME,
    ENGINE_VERSION,
    classify_hdesk_lease,
    find_hdesk_lease_binary,
    validate_hdesk_leases,
    validate_hdesk_leases_python,
)

_RUNTIME_META_KEYS = frozenset({"backend"})


def _strip_runtime_meta(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k not in _RUNTIME_META_KEYS}


def _require_native_binary() -> Path:
    binary = find_hdesk_lease_binary()
    if binary is None:
        pytest.skip("hdesk_lease_s0 native binary not built in this environment")
    return binary


def _run_native_cli(
    binary: Path,
    args: list[str],
    stdin_payload: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary), *args],
        input=stdin_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )


def _double_acquire_leases() -> list[dict[str, object]]:
    return [
        {
            "lease_id": "h-acq-1",
            "holder_cid": "cid-a",
            "desktop_name": "fp_desk_shared",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 8000,
        },
        {
            "lease_id": "h-acq-2",
            "holder_cid": "cid-b",
            "desktop_name": "fp_desk_shared",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 9000,
        },
        {
            "lease_id": "h-acq-3",
            "holder_cid": "cid-c",
            "desktop_name": "fp_desk_other",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 9000,
        },
    ]


def _expired_reclaim_leases() -> list[dict[str, object]]:
    return [
        {
            "lease_id": "h-exp-old",
            "holder_cid": "cid-old",
            "desktop_name": "fp_desk_reclaim",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 1999,
        },
        {
            "lease_id": "h-exp-eq",
            "holder_cid": "cid-eq",
            "desktop_name": "fp_desk_reclaim",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 2000,
        },
        {
            "lease_id": "h-reclaim-new",
            "holder_cid": "cid-new",
            "desktop_name": "fp_desk_reclaim",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 5000,
        },
    ]


def _zero_focus_steal_leases() -> list[dict[str, object]]:
    return [
        {
            "lease_id": "h-empty",
            "holder_cid": "cid-1",
            "desktop_name": "",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 5000,
        },
        {
            "lease_id": "h-lower-default",
            "holder_cid": "cid-2",
            "desktop_name": "default",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 5000,
        },
        {
            "lease_id": "h-cap-default",
            "holder_cid": "cid-3",
            "desktop_name": "Default",
            "window_station": "WinSta0",
            "isolated": False,
            "expires_at_ms": 100,
        },
        {
            "lease_id": "h-not-iso",
            "holder_cid": "cid-4",
            "desktop_name": "fp_desk_unisolated",
            "window_station": "WinSta0",
            "isolated": False,
            "expires_at_ms": 100,
        },
    ]


def test_double_acquire_conflict_rejection_python() -> None:
    resp = validate_hdesk_leases_python(now_ms=2000, leases=_double_acquire_leases())
    assert resp["ok"] is True
    assert resp["accepted_count"] == 2
    assert resp["rejected_count"] == 1
    assert [item["lease_id"] for item in resp["accepted"]] == ["h-acq-1", "h-acq-3"]
    assert all(item["valid"] is True and item["reason"] == "isolated_valid" for item in resp["accepted"])
    assert resp["rejected"][0]["lease_id"] == "h-acq-2"
    assert resp["rejected"][0]["valid"] is False
    assert resp["rejected"][0]["reason"] == "duplicate_desktop"


def test_expired_lease_reclaim_python() -> None:
    resp = validate_hdesk_leases_python(now_ms=2000, leases=_expired_reclaim_leases())
    assert resp["ok"] is True
    assert resp["accepted_count"] == 1
    assert resp["rejected_count"] == 2
    assert [item["lease_id"] for item in resp["rejected"]] == ["h-exp-old", "h-exp-eq"]
    assert all(item["reason"] == "ttl_expired" for item in resp["rejected"])
    assert resp["accepted"][0]["lease_id"] == "h-reclaim-new"
    assert resp["accepted"][0]["reason"] == "isolated_valid"


def test_zero_focus_steal_isolation_flags_python() -> None:
    resp = validate_hdesk_leases_python(now_ms=1000, leases=_zero_focus_steal_leases())
    assert resp["ok"] is True
    assert resp["accepted_count"] == 0
    assert resp["rejected_count"] == 4
    reasons = {item["lease_id"]: item["reason"] for item in resp["rejected"]}
    assert reasons == {
        "h-empty": "non_isolated_default_desktop",
        "h-lower-default": "non_isolated_default_desktop",
        "h-cap-default": "non_isolated_default_desktop",
        "h-not-iso": "not_isolated",
    }


def test_classify_precedence_order() -> None:
    assert (
        classify_hdesk_lease(
            {"desktop_name": "Default", "isolated": False, "expires_at_ms": 0},
            1000,
            duplicate=True,
        )
        == "non_isolated_default_desktop"
    )
    assert (
        classify_hdesk_lease(
            {"desktop_name": "fp_desk_x", "isolated": False, "expires_at_ms": 0},
            1000,
            duplicate=True,
        )
        == "not_isolated"
    )
    assert (
        classify_hdesk_lease(
            {"desktop_name": "fp_desk_x", "isolated": True, "expires_at_ms": 1000},
            1000,
            duplicate=True,
        )
        == "ttl_expired"
    )
    assert (
        classify_hdesk_lease(
            {"desktop_name": "fp_desk_x", "isolated": True, "expires_at_ms": 1001},
            1000,
            duplicate=True,
        )
        == "duplicate_desktop"
    )
    assert (
        classify_hdesk_lease(
            {"desktop_name": "fp_desk_x", "isolated": True, "expires_at_ms": 1001},
            1000,
            duplicate=False,
        )
        == "isolated_valid"
    )


def test_native_cli_version_self_test_and_unknown_command() -> None:
    binary = _require_native_binary()

    ver = _run_native_cli(binary, ["--version"])
    assert ver.returncode == 0
    assert ENGINE_NAME in ver.stdout
    assert ENGINE_VERSION in ver.stdout

    st = _run_native_cli(binary, ["self-test"])
    assert st.returncode == 0
    st_data = json.loads(st.stdout)
    assert st_data["ok"] is True
    assert st_data["engine"] == ENGINE_NAME
    assert st_data["backend"] == "blood_s0"

    unknown = _run_native_cli(binary, ["unknown-subcmd"])
    assert unknown.returncode == 1
    err = json.loads(unknown.stdout)
    assert err["ok"] is False
    assert "UNKNOWN_CMD" in err["error"]


def test_native_cli_fail_closed_on_bad_json() -> None:
    binary = _require_native_binary()
    proc = _run_native_cli(binary, ["validate"], stdin_payload="{not-json")
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["engine"] == ENGINE_NAME
    assert "INVALID_JSON" in data["error"]


@pytest.mark.parametrize(
    ("now_ms", "leases"),
    [
        (2000, _double_acquire_leases()),
        (2000, _expired_reclaim_leases()),
        (1000, _zero_focus_steal_leases()),
    ],
)
def test_lifecycle_native_python_parity(now_ms: int, leases: list[dict[str, object]]) -> None:
    binary = _require_native_binary()
    native_resp = validate_hdesk_leases(now_ms, leases, binary_path=binary)
    py_resp = validate_hdesk_leases(now_ms, leases, force_python=True)
    assert native_resp["backend"] == "blood_s0"
    assert _strip_runtime_meta(native_resp) == _strip_runtime_meta(py_resp)
