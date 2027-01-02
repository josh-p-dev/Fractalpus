"""Tests for CL2-2 (#9398): Windows RAM headroom, manifest aliases, and plain-English explain."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fractalpus.claude_pool import (
    ClaudeMissionSpec,
    claude_pool_explain,
    claude_pool_status,
    run_claude_pool,
)
from fractalpus.claude_pool import dispatcher as pool_dispatcher
from fractalpus.claude_pool.dispatcher import (
    _probe_windows_memory_bytes,
    _resolve_pool_headroom,
    parse_mission_spec,
)
from fractalpus.commands import claude_pool_cell


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    claude_pool_cell.COMMAND_SPEC.register_parser(sub)
    return parser


def test_windows_memory_probe_live_and_status() -> None:
    if os.name == "nt":
        probed = _probe_windows_memory_bytes()
        assert probed is not None
        avail, total = probed
        assert isinstance(avail, int) and avail > 0
        assert isinstance(total, int) and total >= avail

    status = claude_pool_status()
    assert status["ok"] is True
    assert "headroom" in status
    if os.name == "nt":
        assert isinstance(status["ram_available_bytes"], int)
        assert isinstance(status["ram_total_bytes"], int)
        assert status["ram_available_bytes"] > 0
        assert status["ram_total_bytes"] >= status["ram_available_bytes"]
        assert status["headroom"]["ram_available_bytes"] == status["ram_available_bytes"]
        assert status["headroom"]["ram_total_bytes"] == status["ram_total_bytes"]


def test_resolve_pool_headroom_fills_missing_ram_on_windows() -> None:
    fake_base = {"cpu_count": 8, "effective_concurrency": 2, "concurrency": 2, "headroom": {}}

    def _fake_global_memory_status_ex(status_ptr: object) -> int:
        status = status_ptr._obj  # type: ignore[attr-defined]
        status.ullAvailPhys = 1024 * 1024 * 1024
        status.ullTotalPhys = 16 * 1024 * 1024 * 1024
        return 1

    fake_windll = SimpleNamespace(
        kernel32=SimpleNamespace(GlobalMemoryStatusEx=_fake_global_memory_status_ex)
    )
    with (
        patch.object(pool_dispatcher, "os", SimpleNamespace(name="nt", cpu_count=lambda: 8)),
        patch.object(pool_dispatcher, "resolve_adaptive_concurrency", return_value=fake_base),
        patch.object(pool_dispatcher.ctypes, "windll", fake_windll, create=True),
    ):
        resolved = _resolve_pool_headroom()
    assert resolved["ram_available_bytes"] == 1024 * 1024 * 1024
    assert resolved["ram_total_bytes"] == 16 * 1024 * 1024 * 1024
    assert resolved["headroom"]["ram_available_bytes"] == 1024 * 1024 * 1024
    assert resolved["headroom"]["ram_total_bytes"] == 16 * 1024 * 1024 * 1024
    # 1 GiB // 256 MiB = 4, bounded by cpu_count = 8
    assert resolved["effective_concurrency"] == 4
    assert resolved["concurrency"] == 4


def test_resolve_pool_headroom_fallback_when_probe_returns_none() -> None:
    fake_base = {"cpu_count": 4, "concurrency": 2, "headroom": {}}
    fake_windll = SimpleNamespace(
        kernel32=SimpleNamespace(GlobalMemoryStatusEx=lambda _status_ptr: 0)
    )
    with (
        patch.object(pool_dispatcher, "os", SimpleNamespace(name="nt", cpu_count=lambda: 4)),
        patch.object(pool_dispatcher, "resolve_adaptive_concurrency", return_value=fake_base),
        patch.object(pool_dispatcher.ctypes, "windll", fake_windll, create=True),
    ):
        resolved = _resolve_pool_headroom()
    assert resolved["concurrency"] == 2
    assert "ram_available_bytes" not in resolved["headroom"]


def test_probe_windows_memory_bytes_handles_ctypes_failure() -> None:
    with (
        patch.object(pool_dispatcher, "os", SimpleNamespace(name="nt")),
        patch.object(pool_dispatcher.ctypes, "windll", side_effect=OSError("no kernel32"), create=True),
    ):
        assert _probe_windows_memory_bytes() is None


def test_parse_mission_spec_aliases_and_default_cwd(tmp_path: Path) -> None:
    spec_id = parse_mission_spec({"id": "lane-id", "mode": "audit", "prompt": "Check diff"})
    assert spec_id.slot == "lane-id"
    assert spec_id.cwd == "."

    spec_mid = parse_mission_spec(
        {"mission_id": "lane-mid", "mode": "review", "cwd": "", "prompt": "Review"}
    )
    assert spec_mid.slot == "lane-mid"
    assert spec_mid.cwd == "."

    spec_same = parse_mission_spec(
        {"slot": "same", "id": "same", "mission_id": "same", "mode": "audit", "prompt": "ok"}
    )
    assert spec_same.slot == "same"

    res = run_claude_pool([spec_id], repo_root=tmp_path, dry_run=True)
    assert res["ok"] is True
    assert res["missions"][0]["slot"] == "lane-id"

    with pytest.raises(ValueError, match="conflicting"):
        parse_mission_spec({"slot": "alpha", "id": "beta", "mode": "audit", "prompt": "boom"})

    with pytest.raises(ValueError, match=r"slot.*id.*mission_id"):
        parse_mission_spec({"mode": "audit", "prompt": "missing id"}, index=0)


def test_cli_manifest_aliases_and_default_cwd(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    manifest = tmp_path / "missions.json"
    manifest.write_text(
        json.dumps(
            {
                "missions": [
                    {"id": "alias-one", "mode": "audit", "prompt": "Audit one"},
                    {"mission_id": "alias-two", "mode": "review", "prompt": "Review two"},
                ]
            }
        ),
        encoding="utf-8",
    )
    parser = _build_parser()
    args = parser.parse_args(
        ["claude-pool", "run", "--manifest", str(manifest), "--dry-run", "--json"]
    )
    rc = claude_pool_cell.cmd_claude_pool(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert [m["slot"] for m in payload["missions"]] == ["alias-one", "alias-two"]


def test_claude_pool_explain_plain_english_and_json(capsys: pytest.CaptureFixture[str]) -> None:
    data = claude_pool_explain()
    assert data["ok"] is True
    assert data["what"]
    assert data["how"]
    assert data["why"]

    parser = _build_parser()
    args_text = parser.parse_args(["claude-pool", "explain"])
    rc_text = claude_pool_cell.cmd_claude_pool(args_text)
    assert rc_text == 0
    out_text = capsys.readouterr().out
    assert "WHAT:" in out_text
    assert "HOW:" in out_text
    assert "WHY:" in out_text
    assert "USAGE:" in out_text
    assert not out_text.lstrip().startswith("{")

    args_json = parser.parse_args(["claude-pool", "explain", "--json"])
    rc_json = claude_pool_cell.cmd_claude_pool(args_json)
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["ok"] is True
    assert {"what", "how", "why"} <= set(parsed.keys())


def test_backwards_compat_positional_mission_spec() -> None:
    spec = ClaudeMissionSpec("pos-slot", "audit", ".", "Check code")
    assert spec.slot == "pos-slot"
    assert spec.mode == "audit"
    assert spec.cwd == "."
    assert spec.prompt == "Check code"
