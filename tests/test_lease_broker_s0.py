"""Tests for the Pure-Blood S0 disjoint glob/file lease broker bridge."""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

from fractalpus.bus import discover_bus_commands, register_all_bus_commands
from fractalpus.bus.lease_broker_bridge import (
    ENGINE_NAME,
    arbitrate_leases,
    release_leases,
    resolve_lease_broker_s0_binary,
    self_test_lease_broker,
)


def _assert_receipt_metadata(res: dict, *, expected_backend: str, expected_native: bool) -> None:
    assert res["backend"] == expected_backend
    assert res["engine"] == ENGINE_NAME
    assert res["used_native"] is expected_native
    assert isinstance(res["fallback_reason"], str)
    if expected_native:
        assert res["fallback_reason"] == ""
    assert isinstance(res["elapsed_ms"], (int, float))
    assert res["elapsed_ms"] >= 0.0


def test_discover_registers_lease_broker_command() -> None:
    specs = discover_bus_commands()
    names = {name for spec in specs for name in spec.names}
    assert "lease-broker" in names

    parser = argparse.ArgumentParser(prog="org_bus")
    sub = parser.add_subparsers(dest="cmd")
    register_all_bus_commands(sub)
    assert "lease-broker" in sub.choices


def test_disjoint_grants_and_normalization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "1")
    res = arbitrate_leases(
        active_leases=[
            {"holder_cid": "agent-a", "globs": ["./src//alpha\\*.py"]},
        ],
        requested_leases=[
            {"holder_cid": "agent-b", "globs": ["src/beta/*.py"]},
            {"holder_cid": "agent-c", "globs": ["docs/"]},
            {"holder_cid": "agent-d", "globs": ["src/alpha/sub/*.rs"]},
        ],
    )
    _assert_receipt_metadata(res, expected_backend="python_fallback", expected_native=False)
    assert res["ok"] is True
    assert res["requested_count"] == 3
    assert res["granted_count"] == 3
    assert res["conflict_count"] == 0
    assert res["active_lease_count"] == 4
    assert [g["holder_cid"] for g in res["granted"]] == ["agent-b", "agent-c", "agent-d"]


def test_exact_prefix_and_wildcard_conflict_witnesses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "1")

    # Exact conflict (with path normalization)
    exact = arbitrate_leases(
        active_leases=[{"holder_cid": "h1", "globs": ["src/mod/core.py"]}],
        requested_leases=[{"holder_cid": "h2", "globs": [".\\src//mod\\core.py"]}],
    )
    assert exact["ok"] is False
    assert exact["granted_count"] == 0
    assert exact["conflict_count"] == 1
    w_exact = exact["conflicts"][0]
    assert w_exact["requester_cid"] == "h2"
    assert w_exact["conflicting_holder_cid"] == "h1"
    assert w_exact["conflicting_glob"] == "src/mod/core.py"
    assert w_exact["conflict_kind"] == "exact"
    assert w_exact["witness_path"] == "src/mod/core.py"

    # Directory prefix conflict
    prefix = arbitrate_leases(
        active_leases=[{"holder_cid": "dir-owner", "globs": ["src/engine/"]}],
        requested_leases=[{"holder_cid": "file-req", "globs": ["src/engine/kernel.py"]}],
    )
    assert prefix["ok"] is False
    assert prefix["conflict_count"] == 1
    w_prefix = prefix["conflicts"][0]
    assert w_prefix["conflicting_holder_cid"] == "dir-owner"
    assert w_prefix["conflicting_glob"] == "src/engine/"
    assert w_prefix["conflict_kind"] == "prefix"
    assert w_prefix["witness_path"] == "src/engine/kernel.py"

    # Wildcard glob-vs-glob overlap
    wild = arbitrate_leases(
        active_leases=[{"holder_cid": "glob-a", "globs": ["src/a/*.py"]}],
        requested_leases=[{"holder_cid": "glob-b", "globs": ["src/a/test_*.py"]}],
    )
    assert wild["ok"] is False
    assert wild["conflict_count"] == 1
    w_wild = wild["conflicts"][0]
    assert w_wild["conflicting_holder_cid"] == "glob-a"
    assert w_wild["conflicting_glob"] == "src/a/*.py"
    assert w_wild["conflict_kind"] == "wildcard"
    assert w_wild["witness_path"].startswith("src/a/test_")
    assert w_wild["witness_path"].endswith(".py")

    # Recursive double-star wildcard overlap
    dstar = arbitrate_leases(
        active_leases=[{"holder_cid": "ds-a", "globs": ["src/**/*.py"]}],
        requested_leases=[{"holder_cid": "ds-b", "globs": ["src/a/b/c.py"]}],
    )
    assert dstar["ok"] is False
    assert dstar["conflict_count"] == 1
    assert dstar["conflicts"][0]["conflict_kind"] == "wildcard"
    assert dstar["conflicts"][0]["witness_path"] == "src/a/b/c.py"


def test_case_insensitive_ascii_folding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "1")
    sensitive = arbitrate_leases(
        active_leases=[{"holder_cid": "h1", "globs": ["SRC/App.py"]}],
        requested_leases=[{"holder_cid": "h2", "globs": ["src/app.py"]}],
        case_insensitive=False,
    )
    assert sensitive["ok"] is True

    insensitive = arbitrate_leases(
        active_leases=[{"holder_cid": "h1", "globs": ["SRC/App.py"]}],
        requested_leases=[{"holder_cid": "h2", "globs": ["src/app.py"]}],
        case_insensitive=True,
    )
    assert insensitive["ok"] is False
    assert insensitive["conflict_count"] == 1
    assert insensitive["conflicts"][0]["conflict_kind"] == "exact"


def test_same_holder_idempotency_and_intra_batch_ordering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "1")
    res = arbitrate_leases(
        active_leases=[{"holder_cid": "alpha", "globs": ["pkg/a/*.py"]}],
        requested_leases=[
            # Same holder as active -> allowed
            {"holder_cid": "alpha", "globs": ["pkg/a/util.py"]},
            # First new holder on pkg/b -> granted
            {"holder_cid": "beta", "globs": ["pkg/b/*.py"]},
            # Second new holder overlapping beta -> denied
            {"holder_cid": "gamma", "globs": ["pkg/b/main.py"]},
            # Disjoint holder on pkg/c -> granted
            {"holder_cid": "delta", "globs": ["pkg/c/*.py"]},
        ],
    )
    assert res["ok"] is False
    assert res["requested_count"] == 4
    assert res["granted_count"] == 3
    assert res["conflict_count"] == 1
    assert [g["holder_cid"] for g in res["granted"]] == ["alpha", "beta", "delta"]
    assert res["conflicts"][0]["requester_cid"] == "gamma"
    assert res["conflicts"][0]["conflicting_holder_cid"] == "beta"
    assert res["active_lease_count"] == 4


def test_release_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "1")
    active = [
        {"holder_cid": "a", "globs": ["src/a/*.py"]},
        {"holder_cid": "b", "globs": ["src/b/*.py"]},
        {"holder_cid": "a", "globs": ["tests/test_a.py"]},
    ]
    rel = release_leases(active_leases=active, holder_cid="a")
    _assert_receipt_metadata(rel, expected_backend="python_fallback", expected_native=False)
    assert rel["ok"] is True
    assert rel["released_holder_cid"] == "a"
    assert rel["released_count"] == 2
    assert rel["active_lease_count"] == 1
    assert rel["active_leases"] == [{"holder_cid": "b", "globs": ["src/b/*.py"]}]

    # Released path can now be leased by a new holder.
    re_arb = arbitrate_leases(
        active_leases=rel["active_leases"],
        requested_leases=[{"holder_cid": "c", "globs": ["src/a/new.py"]}],
    )
    assert re_arb["ok"] is True
    assert re_arb["granted_count"] == 1


def test_invalid_payload_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "1")
    bad_cases = [
        {"requested_leases": [{"holder_cid": "", "globs": ["src/a.py"]}]},
        {"requested_leases": [{"holder_cid": "a", "globs": []}]},
        {"requested_leases": [{"holder_cid": "a", "globs": [""]}]},
        {"active_leases": "not-a-list", "requested_leases": []},
        "not-an-object",
    ]
    for bad in bad_cases:
        res = arbitrate_leases(bad)  # type: ignore[arg-type]
        assert res["ok"] is False
        assert res["granted"] == []
        assert res["granted_count"] == 0
        assert "invalid_payload" in res["error"]

    rel_bad = release_leases(active_leases=[], holder_cid="")
    assert rel_bad["ok"] is False
    assert "invalid_payload" in rel_bad["error"]


def test_malformed_native_binary_output_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = tmp_path / "lease_broker_s0.exe"
    fake_bin.write_text("", encoding="utf-8")
    monkeypatch.delenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", raising=False)
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_BIN", str(fake_bin))

    assert resolve_lease_broker_s0_binary() == fake_bin

    # Non-JSON stdout
    fake_proc = mock.Mock(returncode=0, stdout="NOT JSON{{{", stderr="")
    with mock.patch("fractalpus.bus.lease_broker_bridge.subprocess.run", return_value=fake_proc):
        res = arbitrate_leases(
            requested_leases=[{"holder_cid": "x", "globs": ["src/x.py"]}],
        )
    assert res["ok"] is False
    assert res["granted"] == []
    assert res["used_native"] is True
    assert "native_invalid_json" in res["error"]

    # Missing required fields
    incomplete_proc = mock.Mock(returncode=0, stdout='{"ok": true}', stderr="")
    with mock.patch("fractalpus.bus.lease_broker_bridge.subprocess.run", return_value=incomplete_proc):
        res2 = arbitrate_leases(
            requested_leases=[{"holder_cid": "x", "globs": ["src/x.py"]}],
        )
    assert res2["ok"] is False
    assert res2["granted"] == []
    assert "native_missing_fields" in res2["error"]

    # Non-zero exit
    err_proc = mock.Mock(returncode=2, stdout="", stderr="boom")
    with mock.patch("fractalpus.bus.lease_broker_bridge.subprocess.run", return_value=err_proc):
        res3 = release_leases(active_leases=[], holder_cid="x")
    assert res3["ok"] is False
    assert "native_nonzero_exit" in res3["error"]


def test_self_test_and_cli_dispatch(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "1")
    st = self_test_lease_broker()
    assert st["ok"] is True
    assert all(st["checks"].values())

    parser = argparse.ArgumentParser(prog="org_bus")
    sub = parser.add_subparsers(dest="cmd")
    register_all_bus_commands(sub)

    args_self = parser.parse_args(["lease-broker", "self-test", "--no-native"])
    rc_self = args_self.func(args_self)
    assert rc_self == 0
    out_self = json.loads(capsys.readouterr().out)
    assert out_self["ok"] is True

    arb_file = tmp_path / "arb.json"
    arb_file.write_text(
        json.dumps(
            {
                "active_leases": [{"holder_cid": "a", "globs": ["src/a/*.py"]}],
                "requested_leases": [{"holder_cid": "b", "globs": ["src/b/*.py"]}],
            }
        ),
        encoding="utf-8",
    )
    args_arb = parser.parse_args(["lease-broker", "arbitrate", "--input", str(arb_file), "--no-native"])
    assert args_arb.func(args_arb) == 0
    out_arb = json.loads(capsys.readouterr().out)
    assert out_arb["ok"] is True
    assert out_arb["granted_count"] == 1

    rel_file = tmp_path / "rel.json"
    rel_file.write_text(
        json.dumps(
            {
                "active_leases": [
                    {"holder_cid": "a", "globs": ["src/a/*.py"]},
                    {"holder_cid": "b", "globs": ["src/b/*.py"]},
                ],
                "holder_cid": "a",
            }
        ),
        encoding="utf-8",
    )
    args_rel = parser.parse_args(["lease-broker", "release", "--input", str(rel_file), "--no-native"])
    assert args_rel.func(args_rel) == 0
    out_rel = json.loads(capsys.readouterr().out)
    assert out_rel["ok"] is True
    assert out_rel["released_count"] == 1

    # Stdin dispatch check
    with mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"requested_leases": [{"holder_cid": "s", "globs": ["s/*.py"]}]}))):
        args_stdin = parser.parse_args(["lease-broker", "arbitrate", "--no-native"])
        assert args_stdin.func(args_stdin) == 0
        out_stdin = json.loads(capsys.readouterr().out)
        assert out_stdin["granted_count"] == 1


def test_scale_240_concurrent_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "1")
    disjoint_reqs = [
        {"holder_cid": f"agent-{i:03d}", "globs": [f"pkg_{i:03d}/src/*.py"]}
        for i in range(240)
    ]
    conflicting_reqs = [
        {"holder_cid": f"collider-{i:02d}", "globs": [f"pkg_{i:03d}/src/index.py"]}
        for i in range(20)
    ]
    res = arbitrate_leases(
        active_leases=[],
        requested_leases=[*disjoint_reqs, *conflicting_reqs],
    )
    assert res["ok"] is False
    assert res["requested_count"] == 260
    assert res["granted_count"] == 240
    assert res["conflict_count"] == 20
    assert res["active_lease_count"] == 240
    assert res["elapsed_ms"] < 2000.0


def test_python_vs_blood_differential_parity() -> None:
    binary = resolve_lease_broker_s0_binary()
    if binary is None:
        pytest.skip("lease_broker_s0 native binary not built in this worktree")

    payload = {
        "active_leases": [
            {"holder_cid": "a", "globs": ["src/alpha/*.py"]},
            {"holder_cid": "d", "globs": ["src/dir/"]},
        ],
        "requested_leases": [
            {"holder_cid": "b", "globs": ["src/beta/*.py"]},
            {"holder_cid": "c", "globs": ["src/alpha/test_*.py"]},
            {"holder_cid": "e", "globs": ["src/dir/nested.py"]},
            {"holder_cid": "a", "globs": ["src/alpha/self.py"]},
        ],
        "case_insensitive": False,
    }
    py_res = arbitrate_leases(payload, use_native=False)
    bl_res = arbitrate_leases(payload, binary_path=binary, use_native=True)

    assert py_res["backend"] == "python_fallback"
    assert bl_res["backend"] == "blood_s0"
    assert bl_res["used_native"] is True
    assert bl_res["fallback_reason"] == ""
    for key in (
        "ok",
        "active_lease_count",
        "requested_count",
        "granted_count",
        "conflict_count",
    ):
        assert bl_res[key] == py_res[key], f"parity mismatch on {key}: {bl_res[key]} vs {py_res[key]}"

    def _strip_optional_lease_id(items: list[dict]) -> list[dict]:
        return [{"holder_cid": x["holder_cid"], "globs": x["globs"]} for x in items]

    assert _strip_optional_lease_id(bl_res["granted"]) == _strip_optional_lease_id(py_res["granted"])
