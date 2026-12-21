"""Tests for top-level CLI wiring of ci-local and elegance subcommands."""

from __future__ import annotations

import sys
import types

import fractalpus
from fractalpus.cli import build_parser, main


def test_help_lists_ci_local_and_elegance() -> None:
    help_text = build_parser().format_help()
    assert "ci-local" in help_text
    assert "elegance" in help_text


def test_main_forwards_ci_local(monkeypatch) -> None:
    captured: list[list[str]] = []

    def fake_main(argv: list[str]) -> int:
        captured.append(list(argv))
        return 42

    fake_mod = types.SimpleNamespace(main=fake_main)
    monkeypatch.setitem(sys.modules, "fractalpus.ci_local", fake_mod)
    monkeypatch.setattr(fractalpus, "ci_local", fake_mod, raising=False)

    exit_code = main(["ci-local", "--foo", "bar"])

    assert exit_code == 42
    assert captured == [["--foo", "bar"]]


def test_main_forwards_elegance(monkeypatch) -> None:
    captured: list[list[str]] = []

    def fake_main(argv: list[str]) -> int:
        captured.append(list(argv))
        return 7

    fake_mod = types.SimpleNamespace(main=fake_main)
    monkeypatch.setitem(sys.modules, "fractalpus.elegance_gate", fake_mod)
    monkeypatch.setattr(fractalpus, "elegance_gate", fake_mod, raising=False)

    exit_code = main(["elegance", "--baz", "qux"])

    assert exit_code == 7
    assert captured == [["--baz", "qux"]]
