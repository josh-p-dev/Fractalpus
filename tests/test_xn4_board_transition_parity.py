"""Parity test for XN-4: native Blood `board transition` routing (#7461)."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_DIR = REPO_ROOT / "fractalpus-native" / "cli"


def test_router_handles_board_transition() -> None:
    router = (CLI_DIR / "router.blood").read_text(encoding="utf-8")
    assert "priv fn run_board_transition_route(args: [str]) -> RouteResult needs {}" in router
    assert 'if sub == "transition" {' in router
    assert "return run_board_transition_route(slice_tail_vec(args, 2u64).view_of())" in router
    assert '"command":"board.transition"' in router or '\\"command\\":\\"board.transition\\"' in router


def test_main_handles_board_transition() -> None:
    main = (CLI_DIR / "main.blood").read_text(encoding="utf-8")
    assert '"transition" => write_route_result(run_board_transition_route(tail.view_of()))?' in main
    assert "lease|disjoint|browser-mcp|transition|version|health" in main


def test_cli_tests_cover_board_transition() -> None:
    cli_tests = (CLI_DIR / "cli_tests.blood").read_text(encoding="utf-8")
    assert "pub fn test_xn4_board_transition_route() -> u8" in cli_tests
    assert "missing required --issue" in cli_tests
    assert "missing required --status" in cli_tests
    assert "issue=7461 status=in-review" in cli_tests
