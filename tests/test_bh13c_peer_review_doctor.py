"""Tests for BH-13C (#9546): fractalpus peer-review doctor."""

from __future__ import annotations

import argparse
import json
import socket
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.cli_cells import jev_ci_peer_cell


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command", required=True)
    jev_ci_peer_cell.register_parser(sub)
    return parser


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _seed_healthy_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _write_json(
        repo / ".ops" / "fractalpus.json",
        {
            "banned_models": {
                "universal_substrings": ["flash-lite", "claude", "anthropic"],
                "allow_overrides": [],
            },
            "peer_reviewers": {
                "max_passes_per_pr": 1,
                "claude_code": {"enabled": True, "cli": "claude", "permission_mode": "plan"},
                "codex": {"enabled": True, "cli": "codex", "sandbox": "read-only"},
            },
        },
    )
    _write_json(
        repo / ".ops" / "rsi" / "compiled_scar_guards.json",
        {"guards": [{"guard_id": "g-1", "active": True, "rule": "no mock theater"}]},
    )
    return repo


def _mock_clis_present(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "fractalpus.onboarding.consent_discovery.discover_local_claude_cli",
        lambda: "fake/bin/claude",
    )
    monkeypatch.setattr(
        jev_ci_peer_cell.shutil,
        "which",
        lambda name: f"fake/bin/{name}" if name in {"claude", "codex"} else None,
    )


def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_net(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Network access is forbidden during peer-review doctor")

    monkeypatch.setattr(socket, "create_connection", _no_net)
    monkeypatch.setattr(urllib.request, "urlopen", _no_net)


def test_doctor_exported_and_registered() -> None:
    assert "cmd_peer_review_doctor" in jev_ci_peer_cell.BACKWARD_COMPAT_EXPORTS
    parser = _build_parser()
    ns = parser.parse_args(["peer-review", "doctor", "--json"])
    assert ns.func is jev_ci_peer_cell.cmd_peer_review_doctor
    assert ns.json is True


def test_doctor_healthy_plain_english_and_json_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _seed_healthy_repo(tmp_path)
    _mock_clis_present(monkeypatch)
    _block_network(monkeypatch)

    parser = _build_parser()
    ns_json = parser.parse_args(["peer-review", "doctor", "--repo", str(repo), "--json"])
    rc_json = ns_json.func(ns_json)
    payload = json.loads(capsys.readouterr().out)

    ns_txt = parser.parse_args(["peer-review", "doctor", "--repo", str(repo)])
    rc_txt = ns_txt.func(ns_txt)
    txt_out = capsys.readouterr().out

    assert rc_json == 0
    assert rc_txt == 0
    assert payload["ok"] is True
    assert payload["offline"] is True
    assert payload["remediation"] == []
    assert payload["summary"] in txt_out
    assert "READY" in txt_out
    for check in payload["checks"]:
        assert check["ok"] is True
        assert check["name"] in txt_out
        assert check["remediation"] == ""


def test_doctor_missing_clis_report_remediation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _seed_healthy_repo(tmp_path)
    _block_network(monkeypatch)
    monkeypatch.setattr(
        "fractalpus.onboarding.consent_discovery.discover_local_claude_cli",
        lambda: None,
    )
    monkeypatch.setattr(jev_ci_peer_cell.shutil, "which", lambda _name: None)

    parser = _build_parser()
    ns = parser.parse_args(["peer-review", "doctor", "--repo", str(repo), "--json"])
    rc = ns.func(ns)
    payload = json.loads(capsys.readouterr().out)

    assert rc == 1
    assert payload["ok"] is False
    by_name = {c["name"]: c for c in payload["checks"]}
    assert by_name["claude_cli"]["ok"] is False
    assert "claude" in by_name["claude_cli"]["remediation"].lower()
    assert "\n" not in by_name["claude_cli"]["remediation"]
    assert by_name["codex_cli"]["ok"] is False
    assert "codex" in by_name["codex_cli"]["remediation"].lower()
    assert "\n" not in by_name["codex_cli"]["remediation"]


def test_doctor_missing_and_corrupt_compiled_scar_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _mock_clis_present(monkeypatch)
    _block_network(monkeypatch)
    parser = _build_parser()

    # Missing
    repo_missing = _seed_healthy_repo(tmp_path / "m")
    guards_missing = repo_missing / ".ops" / "rsi" / "compiled_scar_guards.json"
    guards_missing.unlink()
    ns = parser.parse_args(["peer-review", "doctor", "--repo", str(repo_missing), "--json"])
    rc = ns.func(ns)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    g_check = next(c for c in payload["checks"] if c["name"] == "compiled_scar_guards")
    assert g_check["ok"] is False
    assert g_check["details"]["state"] == "missing"
    assert g_check["remediation"] and "\n" not in g_check["remediation"]

    # Corrupt JSON
    repo_corrupt = _seed_healthy_repo(tmp_path / "c")
    guards_corrupt = repo_corrupt / ".ops" / "rsi" / "compiled_scar_guards.json"
    guards_corrupt.write_text("{not valid json", encoding="utf-8")
    ns_c = parser.parse_args(["peer-review", "doctor", "--repo", str(repo_corrupt), "--json"])
    rc_c = ns_c.func(ns_c)
    payload_c = json.loads(capsys.readouterr().out)
    assert rc_c == 1
    gc = next(c for c in payload_c["checks"] if c["name"] == "compiled_scar_guards")
    assert gc["ok"] is False
    assert gc["details"]["state"] == "corrupt"
    assert gc["remediation"] and "\n" not in gc["remediation"]

    # Plain-English parity includes exact remediation line
    ns_ct = parser.parse_args(["peer-review", "doctor", "--repo", str(repo_corrupt)])
    rc_ct = ns_ct.func(ns_ct)
    out_ct = capsys.readouterr().out
    assert rc_ct == 1
    assert gc["remediation"] in out_ct


def test_doctor_banned_models_violation_detected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _seed_healthy_repo(tmp_path)
    _write_json(
        repo / ".ops" / "fractalpus.json",
        {
            "banned_models": {"universal_substrings": ["flash-lite", "claude"], "allow_overrides": []},
            "peer_reviewers": {
                "claude_code": {"enabled": True, "default_model": "flash-lite-preview"},
                "codex": {"enabled": True, "sandbox": "read-only"},
            },
        },
    )
    _mock_clis_present(monkeypatch)
    _block_network(monkeypatch)

    parser = _build_parser()
    ns = parser.parse_args(["peer-review", "doctor", "--repo", str(repo), "--json"])
    rc = ns.func(ns)
    payload = json.loads(capsys.readouterr().out)

    assert rc == 1
    bm_check = next(c for c in payload["checks"] if c["name"] == "banned_models_isolation")
    assert bm_check["ok"] is False
    assert len(bm_check["details"]["violations"]) == 1
    assert bm_check["details"]["violations"][0]["matched_substring"] == "flash-lite"
    assert bm_check["remediation"] and "\n" not in bm_check["remediation"]


def test_doctor_read_only_plan_mode_safety_violation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _seed_healthy_repo(tmp_path)
    _write_json(
        repo / ".ops" / "fractalpus.json",
        {
            "peer_reviewers": {
                "claude_code": {"enabled": True, "permission_mode": "bypassPermissions"},
                "codex": {"enabled": True, "sandbox": "danger-full-access"},
            }
        },
    )
    _mock_clis_present(monkeypatch)
    _block_network(monkeypatch)

    parser = _build_parser()
    ns = parser.parse_args(["peer-review", "doctor", "--repo", str(repo), "--json"])
    rc = ns.func(ns)
    payload = json.loads(capsys.readouterr().out)

    assert rc == 1
    safety = next(c for c in payload["checks"] if c["name"] == "read_only_plan_mode_safety")
    assert safety["ok"] is False
    assert len(safety["details"]["issues"]) == 2
    assert safety["remediation"] and "\n" not in safety["remediation"]
