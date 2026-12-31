"""Behavioral tests for live_contract_canaries timeout resolution and alias."""

from __future__ import annotations

import os
from pathlib import Path

from fractalpus.crucibles.live_contract_canaries import (
    _build_parser,
    _resolve_effective_timeout_s,
    run_live_contract_canaries,
)
from fractalpus.upgrade_cells.canary_rollback import run_live_contract_canary_probe

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_resolve_effective_timeout_default_adaptive(monkeypatch) -> None:
    monkeypatch.delenv("FRACTALPUS_CANARY_TIMEOUT_S", raising=False)
    resolved = _resolve_effective_timeout_s(None)
    expected_min = 15.0 if os.name == "nt" else 10.0
    assert resolved >= expected_min


def test_resolve_effective_timeout_env_and_override(monkeypatch) -> None:
    monkeypatch.setenv("FRACTALPUS_CANARY_TIMEOUT_S", "22.5")
    assert _resolve_effective_timeout_s(None) == 22.5
    assert _resolve_effective_timeout_s(7.0) == 7.0

    monkeypatch.setenv("FRACTALPUS_CANARY_TIMEOUT_S", "not-a-number")
    expected_min = 15.0 if os.name == "nt" else 10.0
    assert _resolve_effective_timeout_s(None) >= expected_min

    monkeypatch.setenv("FRACTALPUS_CANARY_TIMEOUT_S", "-5")
    assert _resolve_effective_timeout_s(None) >= expected_min


def test_cli_parser_timeout_defaults_to_none() -> None:
    args = _build_parser().parse_args([])
    assert args.timeout is None


def test_run_live_contract_canaries_timeout_seconds_alias() -> None:
    result = run_live_contract_canaries(
        repo_root=REPO_ROOT,
        timeout_seconds=15.0,
        include_cli=False,
    )
    assert result["ok"] is True
    assert result["effective_timeout_s"] == 15.0


def test_canary_rollback_probe_accepts_timeout_seconds() -> None:
    result = run_live_contract_canary_probe(repo_root=REPO_ROOT, timeout_seconds=15.0)
    assert isinstance(result, dict)
