"""Parity tests for native Blood `board close` routing (VD-1, Issue #6953)."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ROUTER_BLOOD = REPO_ROOT / "fractalpus-native" / "cli" / "router.blood"
CLI_TESTS_BLOOD = REPO_ROOT / "fractalpus-native" / "cli" / "cli_tests.blood"


def test_router_documents_and_routes_board_close() -> None:
    """router.blood documents `close` in help_text and routes `board close`."""
    src = ROUTER_BLOOD.read_text(encoding="utf-8")
    assert "board <subcmd> [args...] Board ship tools (lease, disjoint, browser-mcp, close, version, health)" in src
    assert 'fn run_board_close_route(' in src
    assert '"board" =>' in src
    assert 'args[1] == "close"' in src


def test_router_board_close_supports_parity_flags() -> None:
    """Native board close route accepts parity flags and validates --issue."""
    src = ROUTER_BLOOD.read_text(encoding="utf-8")
    for flag in ("--issue", "--reason", "--comment", "--repo", "--json", "--help"):
        assert flag in src, f"missing flag {flag} in router.blood"
    assert '"command\\":\\"board.close\\"' in src
    assert 'missing required --issue' in src
    assert '"status\\":\\"closed\\"' in src


def test_cli_tests_covers_board_close_with_blood_test_syntax() -> None:
    """cli_tests.blood covers `board close` using Blood `test`, not Rust `#[test]`."""
    src = CLI_TESTS_BLOOD.read_text(encoding="utf-8")
    assert '#[test]' not in src
    assert 'test "route board close parity"' in src
    assert 'route_args(["board", "close"' in src
    assert '"command\\":\\"board.close\\"' in src
    assert 'missing required --issue' in src
