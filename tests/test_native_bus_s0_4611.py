"""Real-subprocess parity, fail-closed fallback, and latency tests for native S0 bus dispatch."""

from __future__ import annotations

import json
import os
import statistics
import sys
from pathlib import Path

import pytest

from fractalpus.bus.native_dispatch import (
    BACKEND_NATIVE,
    BACKEND_PYTHON_FALLBACK,
    ENV_DISABLE_NATIVE,
    ENV_NATIVE_BIN,
    dispatch_directory,
    dispatch_rebind,
    dispatch_send,
    dispatch_status,
    resolve_native_bus_binary,
)

OLD_CID = "11111111-1111-1111-1111-111111111111"
NEW_CID = "22222222-2222-2222-2222-222222222222"
CHILD_CID = "33333333-3333-3333-3333-333333333333"


def _create_fixture(root: Path) -> tuple[Path, Path, Path]:
    ops = root / ".ops"
    shifts = ops / "shifts"
    shifts.mkdir(parents=True, exist_ok=True)
    (ops / "MISSION.json").write_text(
        json.dumps(
            {
                "schema_version": "mission.v1",
                "title": "S0 Bus Parity Mission",
                "state": "active",
                "objective": "Verify native Blood S0 bus bridge",
            }
        ),
        encoding="utf-8",
    )
    (shifts / f"{CHILD_CID}.json").write_text(
        json.dumps(
            {
                "conversation_id": CHILD_CID,
                "slot": "l2-parity",
                "level": "L2",
                "role": "coordinator",
                "status": "RUNNING",
                "parent_cid": OLD_CID,
                "parent_conversation_id": OLD_CID,
            }
        ),
        encoding="utf-8",
    )
    (ops / "bus_directory.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "updated_at_utc": "2026-12-30T00:00:00Z",
                "entries": {
                    "@l0": {
                        "role_key": "@l0",
                        "conversation_id": OLD_CID,
                        "slot": "l0",
                        "role": "l0",
                        "level": "L0",
                        "parent_cid": "",
                        "owned_globs": [],
                        "topics": [],
                        "previous_cids": [],
                        "updated_at_utc": "2026-12-30T00:00:00Z",
                    }
                },
                "topics": {},
            }
        ),
        encoding="utf-8",
    )
    return root, ops, shifts


def _make_stub_executable(tmp_path: Path, name: str, py_body: str) -> Path:
    script = tmp_path / f"{name}.py"
    script.write_text(py_body, encoding="utf-8")
    if os.name == "nt":
        wrapper = tmp_path / f"{name}.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        return wrapper
    wrapper = tmp_path / name
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return wrapper


def _percentile(samples: list[float], pct: float) -> float:
    ordered = sorted(samples)
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    lo = int(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def _require_native_binary() -> Path:
    bin_path, _source = resolve_native_bus_binary()
    if bin_path is None or not bin_path.is_file():
        pytest.skip("fractalpus-native binary not installed on this machine")
    return bin_path


def test_resolve_native_bus_binary_env_override_takes_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_override = tmp_path / "does-not-exist-native.exe"
    monkeypatch.setenv(ENV_NATIVE_BIN, str(missing_override))
    resolved, source = resolve_native_bus_binary()
    assert source == "env"
    assert resolved == missing_override


def test_schema_parity_status_native_vs_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _require_native_binary()
    monkeypatch.delenv(ENV_DISABLE_NATIVE, raising=False)
    monkeypatch.delenv(ENV_NATIVE_BIN, raising=False)
    root, ops, shifts = _create_fixture(tmp_path / "repo")

    native = dispatch_status(repo_root=root, ops_dir=ops, shifts_dir=shifts, include_telemetry=False)
    monkeypatch.setenv(ENV_DISABLE_NATIVE, "1")
    py = dispatch_status(repo_root=root, ops_dir=ops, shifts_dir=shifts, include_telemetry=False)

    assert native.backend == BACKEND_NATIVE
    assert native.fallback_reason is None
    assert py.backend == BACKEND_PYTHON_FALLBACK
    assert py.fallback_reason and "disabled_by_env" in py.fallback_reason

    for key in ("schema_version", "command", "mission", "progress", "lanes", "blockers", "recent_events"):
        assert key in native.data
        assert key in py.data
        assert type(native.data[key]) is type(py.data[key])
    assert native.data["schema_version"] == py.data["schema_version"] == "status_view.v1"
    assert native.data["mission"]["title"] == py.data["mission"]["title"] == "S0 Bus Parity Mission"
    assert native.data["progress"]["total"] == py.data["progress"]["total"] == 1


def test_schema_parity_directory_load_and_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_native_binary()
    monkeypatch.delenv(ENV_DISABLE_NATIVE, raising=False)
    monkeypatch.delenv(ENV_NATIVE_BIN, raising=False)
    _root, ops, shifts = _create_fixture(tmp_path / "repo")

    nat_load = dispatch_directory(action="load", ops_dir=ops)
    nat_res = dispatch_directory(action="resolve", address="@l0", ops_dir=ops, shifts_dirs=[shifts])
    monkeypatch.setenv(ENV_DISABLE_NATIVE, "1")
    py_load = dispatch_directory(action="load", ops_dir=ops)
    py_res = dispatch_directory(action="resolve", address="@l0", ops_dir=ops, shifts_dirs=[shifts])

    assert nat_load.backend == BACKEND_NATIVE
    assert nat_res.backend == BACKEND_NATIVE
    assert py_load.backend == BACKEND_PYTHON_FALLBACK
    assert py_res.backend == BACKEND_PYTHON_FALLBACK

    assert "@l0" in nat_load.data["entries"]
    assert "@l0" in py_load.data["entries"]
    assert set(py_load.data["entries"]).issubset(set(nat_load.data["entries"]))
    assert nat_load.data["entries"]["@l0"]["conversation_id"] == py_load.data["entries"]["@l0"]["conversation_id"] == OLD_CID

    assert len(nat_res.data) == len(py_res.data) == 1
    for field in ("conversation_id", "logical_key", "role", "slot", "source"):
        assert nat_res.data[0][field] == py_res.data[0][field]


def test_schema_parity_rebind_native_and_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_native_binary()
    monkeypatch.delenv(ENV_DISABLE_NATIVE, raising=False)
    monkeypatch.delenv(ENV_NATIVE_BIN, raising=False)

    _r1, ops1, shifts1 = _create_fixture(tmp_path / "native_repo")
    native = dispatch_rebind(
        role_key="@l0",
        old_cid=OLD_CID,
        new_cid=NEW_CID,
        ops_dir=ops1,
        shifts_dir=shifts1,
    )

    _r2, ops2, shifts2 = _create_fixture(tmp_path / "python_repo")
    monkeypatch.setenv(ENV_DISABLE_NATIVE, "1")
    py = dispatch_rebind(
        role_key="@l0",
        old_cid=OLD_CID,
        new_cid=NEW_CID,
        ops_dir=ops2,
        shifts_dir=shifts2,
    )

    assert native.backend == BACKEND_NATIVE
    assert native.ok is True
    assert py.backend == BACKEND_PYTHON_FALLBACK
    assert py.ok is True

    required_rebind_fields = {"ok", "role_key", "old_cid", "new_cid", "updated_cards"}
    assert required_rebind_fields <= set(native.data)
    assert required_rebind_fields <= set(py.data)
    for key in ("ok", "role_key", "old_cid", "new_cid", "updated_cards"):
        assert native.data[key] == py.data[key]

    card1 = json.loads((shifts1 / f"{CHILD_CID}.json").read_text(encoding="utf-8"))
    card2 = json.loads((shifts2 / f"{CHILD_CID}.json").read_text(encoding="utf-8"))
    assert card1["parent_cid"] == NEW_CID
    assert card2["parent_cid"] == NEW_CID


def test_schema_parity_send_native_and_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_native_binary()
    monkeypatch.delenv(ENV_DISABLE_NATIVE, raising=False)
    monkeypatch.delenv(ENV_NATIVE_BIN, raising=False)

    _r1, ops1, shifts1 = _create_fixture(tmp_path / "native_send")
    native = dispatch_send(
        to="@l0",
        message="urgent check",
        sender_cid=CHILD_CID,
        kind="HANDOFF",
        ops_dir=ops1,
        shifts_dirs=[shifts1],
        timeout_s=10.0,
    )

    _r2, ops2, shifts2 = _create_fixture(tmp_path / "python_send")
    monkeypatch.setenv(ENV_DISABLE_NATIVE, "1")
    py = dispatch_send(
        to="@l0",
        message="urgent check",
        sender_cid=CHILD_CID,
        kind="HANDOFF",
        ops_dir=ops2,
        shifts_dirs=[shifts2],
    )

    assert native.backend == BACKEND_NATIVE
    assert native.ok is True
    assert native.data["sent"] is True
    assert py.backend == BACKEND_PYTHON_FALLBACK
    assert py.ok is True
    assert py.data["sent"] is True
    assert {"sent"} <= set(native.data)
    assert set(py.data).issubset(set(native.data))


def test_fail_closed_fallback_on_disabled_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, ops, shifts = _create_fixture(tmp_path / "repo")
    monkeypatch.setenv(ENV_DISABLE_NATIVE, "true")
    res = dispatch_status(repo_root=root, ops_dir=ops, shifts_dir=shifts)
    assert res.backend == BACKEND_PYTHON_FALLBACK
    assert res.fallback_reason == f"disabled_by_env:{ENV_DISABLE_NATIVE}"
    assert res.data["schema_version"] == "status_view.v1"


def test_fail_closed_fallback_on_missing_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, ops, shifts = _create_fixture(tmp_path / "repo")
    missing = tmp_path / "no_such_fractalpus_native.exe"
    monkeypatch.delenv(ENV_DISABLE_NATIVE, raising=False)
    monkeypatch.setenv(ENV_NATIVE_BIN, str(missing))

    res = dispatch_status(repo_root=root, ops_dir=ops, shifts_dir=shifts)
    assert res.backend == BACKEND_PYTHON_FALLBACK
    assert res.fallback_reason is not None
    assert res.fallback_reason.startswith("binary_not_found:")
    assert res.binary_path == str(missing)


def test_fail_closed_fallback_on_nonzero_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _root, ops, _shifts = _create_fixture(tmp_path / "repo")
    stub = _make_stub_executable(
        tmp_path,
        "fail_stub",
        "import sys; sys.stderr.write('boom_exit_7\\n'); sys.exit(7)\n",
    )
    monkeypatch.delenv(ENV_DISABLE_NATIVE, raising=False)
    monkeypatch.setenv(ENV_NATIVE_BIN, str(stub))

    res = dispatch_directory(action="load", ops_dir=ops)
    assert res.backend == BACKEND_PYTHON_FALLBACK
    assert res.returncode == 7
    assert res.fallback_reason is not None
    assert res.fallback_reason.startswith("nonzero_exit:7:")


def test_fail_closed_fallback_on_invalid_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _root, ops, _shifts = _create_fixture(tmp_path / "repo")
    stub = _make_stub_executable(
        tmp_path,
        "bad_json_stub",
        "print('not valid json at all')\n",
    )
    monkeypatch.delenv(ENV_DISABLE_NATIVE, raising=False)
    monkeypatch.setenv(ENV_NATIVE_BIN, str(stub))

    res = dispatch_directory(action="load", ops_dir=ops)
    assert res.backend == BACKEND_PYTHON_FALLBACK
    assert res.fallback_reason is not None
    assert res.fallback_reason.startswith("invalid_json:")


def test_fail_closed_fallback_on_schema_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _root, ops, _shifts = _create_fixture(tmp_path / "repo")
    stub = _make_stub_executable(
        tmp_path,
        "bad_schema_stub",
        "import json; print(json.dumps({'wrong_key': 123}))\n",
    )
    monkeypatch.delenv(ENV_DISABLE_NATIVE, raising=False)
    monkeypatch.setenv(ENV_NATIVE_BIN, str(stub))

    res = dispatch_directory(action="load", ops_dir=ops)
    assert res.backend == BACKEND_PYTHON_FALLBACK
    assert res.fallback_reason is not None
    assert res.fallback_reason.startswith("schema_mismatch:")


def test_native_bus_latency_benchmark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _require_native_binary()
    monkeypatch.delenv(ENV_DISABLE_NATIVE, raising=False)
    monkeypatch.delenv(ENV_NATIVE_BIN, raising=False)
    root, ops, shifts = _create_fixture(tmp_path / "bench_repo")

    iterations = 5
    timings: dict[str, list[float]] = {
        "status": [],
        "directory": [],
        "rebind": [],
        "send": [],
    }
    internal_read_ms: list[float] = []

    cur_old = OLD_CID
    cur_new = NEW_CID
    for _ in range(iterations):
        r_status = dispatch_status(
            repo_root=root, ops_dir=ops, shifts_dir=shifts, include_telemetry=False, timeout_s=10.0
        )
        assert r_status.backend == BACKEND_NATIVE
        timings["status"].append(r_status.elapsed_ms)
        if isinstance(r_status.data.get("read_ms"), (int, float)):
            internal_read_ms.append(float(r_status.data["read_ms"]))

        r_dir = dispatch_directory(
            action="resolve", address="@l0", ops_dir=ops, shifts_dirs=[shifts], timeout_s=10.0
        )
        assert r_dir.backend == BACKEND_NATIVE
        timings["directory"].append(r_dir.elapsed_ms)

        r_rebind = dispatch_rebind(
            role_key="@l0",
            old_cid=cur_old,
            new_cid=cur_new,
            ops_dir=ops,
            shifts_dir=shifts,
            timeout_s=10.0,
        )
        assert r_rebind.backend == BACKEND_NATIVE
        timings["rebind"].append(r_rebind.elapsed_ms)
        cur_old, cur_new = cur_new, cur_old

        r_send = dispatch_send(
            to="@l0",
            message="bench ping",
            sender_cid=CHILD_CID,
            kind="PROGRESS",
            ops_dir=ops,
            shifts_dirs=[shifts],
            timeout_s=10.0,
        )
        assert r_send.backend == BACKEND_NATIVE
        timings["send"].append(r_send.elapsed_ms)

    print("\n=== Native S0 Bus Measured Latency (ms, wall-clock subprocess) ===")
    for op, samples in timings.items():
        p50 = statistics.median(samples)
        p95 = _percentile(samples, 95.0)
        print(f"  {op:10s}: p50={p50:7.2f}ms  p95={p95:7.2f}ms  samples={[round(x, 2) for x in samples]}")
    if internal_read_ms:
        print(
            f"  status.read_ms (in-process): p50={statistics.median(internal_read_ms):.2f}ms  "
            f"p95={_percentile(internal_read_ms, 95.0):.2f}ms"
        )
