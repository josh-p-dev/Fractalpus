"""Tests for CLI fast-path symbol parity, structured JSON error envelopes,
and ghost_hands_cli_version reporting alongside package_version.
"""

from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus import cli_fastpath

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _collect_cli_fastpath_symbols(path: Path) -> set[str]:
    """Dynamically AST-scan a Python file for references to cli_fastpath symbols."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    symbols: set[str] = set()
    aliases: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            is_fastpath = (
                (node.level == 0 and node.module == "fractalpus.cli_fastpath")
                or (node.level == 1 and node.module == "cli_fastpath")
                or (node.level == 2 and node.module == "cli_fastpath")
            )
            if is_fastpath:
                for alias in node.names:
                    if alias.name != "*":
                        symbols.add(alias.name)
            elif node.level in (0, 1) and node.module in ("fractalpus", None):
                for alias in node.names:
                    if alias.name == "cli_fastpath":
                        aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "fractalpus.cli_fastpath":
                    if alias.asname:
                        aliases.add(alias.asname)
                elif alias.name == "cli_fastpath":
                    aliases.add(alias.asname or alias.name)

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and (node.value.id in aliases or node.value.id == "cli_fastpath")
        ):
            symbols.add(node.attr)

    return symbols


def test_cli_fastpath_symbol_parity_from_ast() -> None:
    """Every symbol imported or accessed from cli_fastpath must resolve on the module."""
    targets = [_REPO_ROOT / "fractalpus" / "cli.py"]
    commands_dir = _REPO_ROOT / "fractalpus" / "commands"
    targets.extend(sorted(commands_dir.glob("*.py")))

    missing: list[tuple[str, str]] = []
    total_checked = 0

    for target in targets:
        for sym in sorted(_collect_cli_fastpath_symbols(target)):
            total_checked += 1
            if not hasattr(cli_fastpath, sym):
                missing.append((target.relative_to(_REPO_ROOT).as_posix(), sym))

    assert total_checked > 0, "Expected at least one cli_fastpath symbol reference"
    assert missing == [], f"Unresolved cli_fastpath symbols: {missing}"


def _parse_json_stdout(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    captured = capsys.readouterr()
    raw = captured.out.strip()
    assert raw, f"Expected JSON on stdout, got empty stdout (stderr={captured.err!r})"
    data = json.loads(raw)
    assert isinstance(data, dict)
    return data


def _invoke_hands(argv: list[str]) -> int:
    try:
        return int(cli_fastpath.dispatch_lazy_cli(argv, get_cli_mod=lambda: None))
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1


def test_hands_status_json_bootstrap_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli_fastpath, "_load_hands_bootstrap", lambda **_kw: None)

    rc = _invoke_hands(["hands", "status", "--json"])
    payload = _parse_json_stdout(capsys)

    assert rc != 0
    assert payload.get("ok") is False
    assert payload.get("error_code")
    assert payload.get("hint")
    assert isinstance(payload.get("valid_flags"), list)
    assert "package_version" in payload
    assert "ghost_hands_cli_version" in payload


def test_hands_unknown_subcommand_json_error_envelope(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = _invoke_hands(["hands", "unknown-sub", "--json"])
    payload = _parse_json_stdout(capsys)

    assert rc != 0
    assert payload.get("ok") is False
    assert payload.get("error_code") == "unknown_hands_command"
    assert payload.get("hint")
    assert isinstance(payload.get("valid_flags"), list)


def test_hands_status_bogus_flag_json_error_envelope(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = _invoke_hands(["hands", "status", "--bogus-flag", "--json"])
    payload = _parse_json_stdout(capsys)

    assert rc != 0
    assert payload.get("ok") is False
    assert payload.get("error_code") == "invalid_arguments"
    assert payload.get("hint")
    assert isinstance(payload.get("valid_flags"), list)


def test_hands_status_json_ghost_hands_cli_version_absent(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bootstrap = SimpleNamespace(probe_ghost_hands_readiness=lambda **_kw: {"ok": True})
    monkeypatch.setattr(cli_fastpath, "_load_hands_bootstrap", lambda **_kw: fake_bootstrap)
    monkeypatch.setattr("shutil.which", lambda _name: None)

    rc = _invoke_hands(["hands", "status", "--json"])
    payload = _parse_json_stdout(capsys)

    assert rc == 0
    assert payload.get("ok") is True
    assert payload.get("ghost_hands_cli_version") is None
    assert isinstance(payload.get("package_version"), str)
    assert payload["package_version"].strip() != ""


def test_hands_status_json_ghost_hands_cli_version_present(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_bootstrap = SimpleNamespace(probe_ghost_hands_readiness=lambda **_kw: {"ok": True})
    monkeypatch.setattr(cli_fastpath, "_load_hands_bootstrap", lambda **_kw: fake_bootstrap)
    monkeypatch.setattr("shutil.which", lambda _name: "ghost-hands-cli")

    def _fake_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["ghost-hands-cli", "--version"],
            returncode=0,
            stdout="ghost-hands-cli 1.2.3\n",
            stderr="",
        )

    monkeypatch.setattr("subprocess.run", _fake_run)

    rc = _invoke_hands(["hands", "status", "--json"])
    payload = _parse_json_stdout(capsys)

    assert rc == 0
    assert payload.get("ok") is True
    assert payload.get("ghost_hands_cli_version") == "ghost-hands-cli 1.2.3"
    assert isinstance(payload.get("package_version"), str)
    assert payload["package_version"].strip() != ""
