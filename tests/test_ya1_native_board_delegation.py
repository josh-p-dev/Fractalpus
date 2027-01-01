"""Parity tests for YA-1 (#7537): native Blood `board` delegation issue-family cure."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_DIR = REPO_ROOT / "fractalpus-native" / "cli"

UNPORTED_SUBCOMMANDS = (
    "create",
    "create-issue",
    "link",
    "comment",
    "relate",
    "board",
    "audit",
    "apply-plan",
    "milestone",
    "project-sync",
    "roadmap-export",
    "pr-closes",
    "plan-epic",
    "replenish",
    "future-subcmd-xyz",
)


def test_router_delegates_unported_board_subcommands() -> None:
    router = (CLI_DIR / "router.blood").read_text(encoding="utf-8")
    assert "priv fn run_board_delegate_route(" in router
    assert "run_board_delegate_route(sub, slice_tail_vec(args, 2u64).view_of(), json)" in router
    assert "fractalpus-native board: unknown subcommand" not in router
    assert '"command\\":\\"board.delegate\\"' in router
    assert '"delegated\\":true' in router
    assert "python -m fractalpus board" in router


def test_router_preserves_native_board_fast_routes() -> None:
    router = (CLI_DIR / "router.blood").read_text(encoding="utf-8")
    assert 'if sub == "close" {' in router
    assert 'if sub == "transition" {' in router
    assert 'if sub == "version" || sub == "--version" || sub == "-V" {' in router
    assert 'if sub == "health" {' in router


def test_main_delegates_unported_board_subcommands() -> None:
    main = (CLI_DIR / "main.blood").read_text(encoding="utf-8")
    assert "priv fn run_board_delegate_cmd(" in main
    assert "_ => run_board_delegate_cmd(args)?," in main
    assert "fractalpus-native board: unknown subcommand" not in main
    assert '"-m", "fractalpus", "board"' in main
    assert "FRACTALPUS_PYTHON" in main
    assert "std.sys.Stdio.write_out(res.stdout)?" in main
    assert "std.sys.Stdio.eprintln(res.stderr.trim())" in main


def test_main_preserves_native_board_subcommands() -> None:
    main = (CLI_DIR / "main.blood").read_text(encoding="utf-8")
    assert '"lease" => board_ship_lease.run_cli_args(tail.view_of()),' in main
    assert '"disjoint" => board_ship_disjoint.run_cli_args(tail.view_of()),' in main
    assert '"browser-mcp" => board_ship_browser_mcp.run_cli_args(tail.view_of()),' in main
    assert '"transition" => write_route_result(run_board_transition_route(tail.view_of()))?,' in main


def test_cli_tests_cover_ya1_board_delegate_route() -> None:
    cli_tests = (CLI_DIR / "cli_tests.blood").read_text(encoding="utf-8")
    assert "#[test]" not in cli_tests
    assert "pub fn test_ya1_board_delegate_route() -> u8" in cli_tests
    for sub in UNPORTED_SUBCOMMANDS:
        assert f'"{sub}"' in cli_tests, f"missing subcommand {sub!r} in cli_tests.blood"
