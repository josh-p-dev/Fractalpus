"""Parity tests for native CLI hot commands routed in fractalpus-native/cli."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_DIR = REPO_ROOT / "fractalpus-native" / "cli"


def test_router_contains_hot_command_routes() -> None:
    router_src = (CLI_DIR / "router.blood").read_text(encoding="utf-8")
    for expected in (
        'run_status_fast_route',
        'run_doctor_fast_route',
        'run_bus_fast_route',
        'run_board_fast_route',
        'run_mcp_fast_route',
        '"status" => run_status_fast_route',
        '"doctor" => run_doctor_fast_route',
        '"bus" => run_bus_fast_route',
        '"board" => run_board_fast_route',
        '"mcp" => run_mcp_fast_route',
        'cli_doctor_fast.run_summarize',
        'cli_doctor_fast.compute_exit_code',
        'bus_status_fast.parse_cids',
        'bus_status_fast.format_parse_cids_json',
        r'\"route\":\"native_dispatch\"',
    ):
        assert expected in router_src, f"Missing {expected!r} in router.blood"


def test_health_capabilities_include_hot_commands() -> None:
    health_src = (CLI_DIR / "health.blood").read_text(encoding="utf-8")
    for cmd in (
        '"status"',
        '"doctor"',
        '"doctor-fast"',
        '"bus"',
        '"bus-status-fast"',
        '"board"',
        '"mcp"',
    ):
        assert cmd in health_src, f"Missing capability {cmd!r} in health.blood"


def test_cli_tests_blood_uses_blood_test_blocks_for_hot_commands() -> None:
    tests_src = (CLI_DIR / "cli_tests.blood").read_text(encoding="utf-8")
    assert "#[test]" not in tests_src
    for test_block in (
        'test "route status and status json"',
        'test "route doctor and doctor json"',
        'test "route bus status and directory json"',
        'test "route board version health and mcp"',
    ):
        assert test_block in tests_src, f"Missing Blood test block {test_block!r}"
