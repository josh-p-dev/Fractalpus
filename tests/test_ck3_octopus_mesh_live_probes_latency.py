"""Tests for CK-3 (#8393): octopus_mesh live_probes latency cure & honest failure reporting."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.mcp_server import octopus_mesh_tools


def test_octopus_live_probes_fast_and_ok(tmp_path: Path) -> None:
    result = octopus_mesh_tools.call_octopus_mesh_tool(
        "octopus_live_probes",
        {},
        repo_root=tmp_path,
    )

    assert result["ok"] is True
    assert result["mode"] == "in_process_concurrent"
    assert result["budget_ms"] == 1950
    assert result["elapsed_ms"] < 1950
    assert result["budget_ok"] is True
    assert result["failing_probes"] == []
    assert result["probe_count"] >= 4
    for probe in result["probes"]:
        assert probe["ok"] is True
        assert probe["status"] == "LIVE_VERIFIED"
        assert isinstance(probe["duration_ms"], (int, float))
        assert probe["duration_ms"] >= 0.0


def test_octopus_live_probes_reports_failing_sub_probe(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    def _boom(_repo_root: Path) -> dict[str, Any]:
        raise RuntimeError("injected probe failure")

    monkeypatch.setitem(
        octopus_mesh_tools._IN_PROCESS_CORE_PROBES,
        "core.bus_roundtrip",
        _boom,
    )

    result = octopus_mesh_tools.call_octopus_mesh_tool(
        "octopus_live_probes",
        {},
        repo_root=tmp_path,
    )

    assert result["ok"] is False
    assert "core.bus_roundtrip" in result["failing_probes"]
    by_id = {p["id"]: p for p in result["probes"]}
    assert by_id["core.bus_roundtrip"]["ok"] is False
    assert by_id["core.bus_roundtrip"]["status"] == "FAILED"
    assert "injected probe failure" in by_id["core.bus_roundtrip"]["error"]


def test_octopus_live_probes_unknown_probe_id_fails_honestly(tmp_path: Path) -> None:
    result = octopus_mesh_tools.call_octopus_mesh_tool(
        "octopus_live_probes",
        {"probe_spec": {"probe_ids": ["core.bus_contract", "core.does_not_exist"]}},
        repo_root=tmp_path,
    )

    assert result["ok"] is False
    assert "core.does_not_exist" in result["failing_probes"]
