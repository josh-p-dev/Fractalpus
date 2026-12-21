"""Tests for scripts/jev_adapter.py --summary compact single-line JSON output."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import jev_adapter


def _assert_compact_single_line(stdout: str) -> dict:
    raw = stdout.strip()
    lines = raw.splitlines()
    assert len(lines) == 1, f"expected single line, got {len(lines)}: {raw!r}"
    assert "\n" not in raw
    assert ": " not in raw
    assert ", " not in raw
    parsed = json.loads(raw)
    assert isinstance(parsed, dict)
    return parsed


def test_default_dry_run_is_multiline_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc = jev_adapter.main(["--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert len(out.strip().splitlines()) > 1
    parsed = json.loads(out)
    assert parsed["mode"] == "dry_run"
    assert parsed["network_called"] is False


@pytest.mark.parametrize("argv", [["--dry-run", "--summary"], ["--summary"]])
def test_dry_run_summary_matches_default(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert jev_adapter.main(["--dry-run"]) == 0
    default_out = json.loads(capsys.readouterr().out)

    rc = jev_adapter.main(argv)
    summary_raw = capsys.readouterr().out
    assert rc == 0
    summary_out = _assert_compact_single_line(summary_raw)
    assert summary_out == default_out


def test_status_summary_matches_default_without_leaking_key(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "jev-test-secret-value-12345"
    monkeypatch.setenv("JEV_API_KEY", secret)

    assert jev_adapter.main(["status"]) == 0
    default_raw = capsys.readouterr().out
    assert secret not in default_raw
    default_out = json.loads(default_raw)

    rc = jev_adapter.main(["--summary", "status"])
    summary_raw = capsys.readouterr().out
    assert rc == 0
    assert secret not in summary_raw
    summary_out = _assert_compact_single_line(summary_raw)
    assert summary_out == default_out
    assert set(summary_out.keys()) == {"configured", "source", "default_model"}


@pytest.mark.parametrize(
    ("decision_status", "expected_rc"),
    [("ok", 0), ("unavailable", 1)],
)
def test_live_summary_matches_default_and_exit_code(
    decision_status: str,
    expected_rc: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_decision = jev_adapter.JevDecision(
        status=decision_status,  # type: ignore[arg-type]
        answer={"answers": {"route": {"choice": "local"}}} if decision_status == "ok" else None,
        requested_model=jev_adapter.DEFAULT_MODEL,
        answered_model=jev_adapter.DEFAULT_MODEL if decision_status == "ok" else None,
        state_digest="abc123",
        latency_ms=42,
        attempts=1,
        input_tokens=10,
        fallback_reason=None if decision_status == "ok" else "network_error",
    )
    monkeypatch.setattr(jev_adapter, "ask_pack", lambda *args, **kwargs: fake_decision)

    default_rc = jev_adapter.main(["--live"])
    default_out = json.loads(capsys.readouterr().out)
    assert default_rc == expected_rc

    summary_rc = jev_adapter.main(["--summary", "--live"])
    summary_raw = capsys.readouterr().out
    assert summary_rc == expected_rc
    summary_out = _assert_compact_single_line(summary_raw)
    assert summary_out == default_out


def test_configure_key_summary_missing_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "does_not_exist.key"
    rc = jev_adapter.main(["--summary", "configure-key", "--from-file", str(missing)])
    summary_raw = capsys.readouterr().out
    assert rc == 1
    summary_out = _assert_compact_single_line(summary_raw)
    assert summary_out["configured"] is False
