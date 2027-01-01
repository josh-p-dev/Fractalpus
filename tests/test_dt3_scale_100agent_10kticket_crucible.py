"""Tests for the DT-3 100-agent / 10,000-ticket SQLite-WAL scale crucible."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.bus.scale_100agent_10kticket_crucible import (
    BUS_COMMAND_SPEC,
    run_100agent_10kticket_crucible,
)


def test_scale_crucible_100_agents_10k_tickets_live_proof(tmp_path: Path) -> None:
    receipt = run_100agent_10kticket_crucible(tmp_path / "live_proof", p99_read_slo_ms=150.0)

    assert receipt["tickets_seeded"] == 10000
    assert receipt["agents"] == 100
    assert receipt["journal_mode"].lower() == "wal"
    assert receipt["lock_errors"] == 0
    assert receipt["other_errors"] == 0
    assert receipt["p99_read_ms"] < 150.0
    assert receipt["p50_read_ms"] < 10.0
    assert receipt["wal_compactions"] >= 1
    assert receipt["all_passed"] is True
    assert receipt["failed_checks"] == []


def test_scale_crucible_adversarial_slo_violations(tmp_path: Path) -> None:
    receipt = run_100agent_10kticket_crucible(
        tmp_path / "slo_fail",
        tickets=50,
        agents=4,
        ops_per_agent=15,
        p99_read_slo_ms=0.0001,
        max_wal_bytes_slo=0,
    )

    assert receipt["all_passed"] is False
    failed = receipt["failed_checks"]
    assert any(item.startswith("p99_read_ms:") for item in failed)
    assert any(item.startswith("max_wal_bytes:") for item in failed)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"agents": 0}, "agents must be >= 1"),
        ({"tickets": -1}, "tickets must be >= 0"),
        ({"ops_per_agent": 0}, "ops_per_agent must be >= 1"),
    ],
)
def test_scale_crucible_input_validation(
    tmp_path: Path,
    kwargs: dict[str, int],
    match: str,
) -> None:
    with pytest.raises(ValueError, match=match):
        run_100agent_10kticket_crucible(tmp_path / "invalid", **kwargs)


def test_scale_crucible_bus_command_spec_wiring() -> None:
    assert BUS_COMMAND_SPEC.names == ("scale-crucible",)
    assert callable(BUS_COMMAND_SPEC.register)


def test_scale_crucible_discovered_via_bus_registry() -> None:
    import fractalpus.bus as bus_pkg

    commands = bus_pkg.discover_bus_commands()
    by_name = {spec.name: spec for spec in commands}
    assert "scale-crucible" in by_name
    spec = by_name["scale-crucible"]
    assert spec.names == ("scale-crucible",)
    assert callable(spec.register)
