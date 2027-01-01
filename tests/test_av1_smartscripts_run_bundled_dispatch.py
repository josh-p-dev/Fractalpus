"""Behavioral regression tests for unified ``fractalpus smartscripts run`` dispatch (#8084)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.commands import smartscripts_cmd


def test_run_bundled_pack_downstream_feedback_dry_run(tmp_path: Path, capsys: Any) -> None:
    empty_store = tmp_path / "empty_store"
    empty_store.mkdir()

    rc = smartscripts_cmd._dispatch_smartscripts_cli(
        [
            "run",
            "downstream-feedback",
            "--store-dir",
            str(empty_store),
            "--dry-run",
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["source"] == "bundled_pack"
    assert payload["skill_id"] == "downstream-feedback"
    assert payload["dry_run"] is True
    assert isinstance(payload["stages"], list)
    assert len(payload["stages"]) >= 1


def test_run_ops_pack_feedback_collect_dry_run_non_json(tmp_path: Path, capsys: Any) -> None:
    empty_store = tmp_path / "empty_store"
    empty_store.mkdir()

    rc = smartscripts_cmd._dispatch_smartscripts_cli(
        [
            "run",
            "feedback-collect",
            "--store-dir",
            str(empty_store),
            "--dry-run",
        ]
    )
    out = capsys.readouterr().out.strip()
    assert rc == 0
    assert "skill_id=feedback-collect" in out
    assert "source=ops_pack" in out
    assert "success=True" in out
    assert "dry_run=True" in out


def test_run_ops_pack_dispatch_calls_handler(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    empty_store = tmp_path / "empty_store"
    empty_store.mkdir()
    captured: dict[str, Any] = {}

    def _fake_ops_runner(skill_id: str, **kwargs: Any) -> dict[str, Any]:
        captured["skill_id"] = skill_id
        captured["kwargs"] = kwargs
        return {"ok": True, "collected": 3}

    import fractalpus.smartscripts.ops_pack as ops_pack_mod

    monkeypatch.setattr(ops_pack_mod, "run_ops_pack_skill", _fake_ops_runner)

    rc = smartscripts_cmd._dispatch_smartscripts_cli(
        [
            "run",
            "feedback-collect",
            "--store-dir",
            str(empty_store),
            "--input",
            "limit=3",
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert captured["skill_id"] == "feedback-collect"
    assert captured["kwargs"] == {"limit": 3}
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["source"] == "ops_pack"
    assert payload["result"]["collected"] == 3


def test_run_non_json_failure_surfaces_error_details_and_fallback_reason(
    tmp_path: Path, capsys: Any
) -> None:
    empty_store = tmp_path / "empty_store"
    empty_store.mkdir()

    rc = smartscripts_cmd._dispatch_smartscripts_cli(
        [
            "run",
            "definitely-nonexistent-skill-av1-8084",
            "--store-dir",
            str(empty_store),
        ]
    )
    out = capsys.readouterr().out.strip()
    assert rc == 1
    assert "success=False" in out
    assert "error=" in out
    assert "fallback_reason=" in out


def test_run_ops_pack_failure_surfaces_error_in_non_json(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    empty_store = tmp_path / "empty_store"
    empty_store.mkdir()

    def _boom_ops_runner(skill_id: str, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError(f"boom in {skill_id}")

    import fractalpus.smartscripts.ops_pack as ops_pack_mod

    monkeypatch.setattr(ops_pack_mod, "run_ops_pack_skill", _boom_ops_runner)

    rc = smartscripts_cmd._dispatch_smartscripts_cli(
        [
            "run",
            "feedback-collect",
            "--store-dir",
            str(empty_store),
        ]
    )
    out = capsys.readouterr().out.strip()
    assert rc == 1
    assert "success=False" in out
    assert "error=boom in feedback-collect" in out
    assert "fallback_reason=ops_pack_execution_failed" in out
