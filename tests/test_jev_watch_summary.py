"""Tests for --summary compact CLI output in scripts/jev_watch.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import jev_watch


def _sample_spec(watch_id: str = "w-summary-1", *, principal: str = "alice") -> dict[str, Any]:
    return {
        "watch_id": watch_id,
        "principal": principal,
        "scope": "repo/test",
        "evidence_source": "events",
        "question_pack": [{"id": "q1", "text": "Is this a match?"}],
        "model": "test-model",
        "rubric_version": "v1",
        "expires_utc": "2099-01-01T00:00:00Z",
        "budget": {
            "max_requests": 5,
            "max_input_units": 5000,
            "max_bytes": 50000,
            "max_elapsed_ms": 10000,
            "max_in_flight": 2,
            "max_retries": 1,
        },
        "subscriber": "cid-alice",
        "wake_predicate": {"field": "q1", "equals": True},
    }


def _sample_event(event_id: str = "ev-1", *, evidence_revision: str = "rev-1") -> dict[str, Any]:
    return {
        "id": event_id,
        "scope": "repo/test",
        "evidence_source": "events",
        "evidence_ref": "file://notes.md",
        "evidence_revision": evidence_revision,
        "text": "Deployment succeeded cleanly.",
        "authorized_principals": ["alice"],
    }


def _run(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, str]:
    rc = jev_watch.main(argv)
    captured = capsys.readouterr()
    return rc, captured.out


def test_default_output_unchanged_json_indent2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "watch_state.json"
    spec_json = json.dumps(_sample_spec())

    rc, out = _run(capsys, ["--state", str(state), "register", "--spec", spec_json])
    assert rc == 0
    assert "\n  " in out  # indent=2 pretty-printed JSON
    data = json.loads(out)
    assert data["watch_id"] == "w-summary-1"
    assert data["status"] == "active"

    rc, out = _run(capsys, ["--state", str(state), "list"])
    assert rc == 0
    assert json.loads(out)[0]["watch_id"] == "w-summary-1"


def test_empty_list_and_replay_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "watch_state.json"

    rc, out = _run(capsys, ["--state", str(state), "--summary", "list"])
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "list" in lines[0] and "count=0" in lines[0]

    rc, out = _run(capsys, ["--state", str(state), "replay", "--summary"])
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "replay" in lines[0] and "pending=0" in lines[0]


@pytest.mark.parametrize("flag_pos", ["before", "after"])
def test_summary_all_subcommands_single_line(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flag_pos: str,
) -> None:
    state = tmp_path / f"watch_state_{flag_pos}.json"
    spec_json = json.dumps(_sample_spec("w-1"))
    ev_json = json.dumps(_sample_event("ev-1"))

    def cmd(sub: list[str]) -> list[str]:
        if flag_pos == "before":
            return ["--state", str(state), "--summary", *sub]
        return ["--state", str(state), *sub, "--summary"]

    # register
    rc, out = _run(capsys, cmd(["register", "--spec", spec_json]))
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "register" in lines[0]
    assert "watch_id=w-1" in lines[0]
    assert "status=active" in lines[0]

    # inspect
    rc, out = _run(capsys, cmd(["inspect", "--watch-id", "w-1"]))
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "inspect" in lines[0]
    assert "watch_id=w-1" in lines[0]
    assert "requests=" in lines[0]

    # list
    rc, out = _run(capsys, cmd(["list"]))
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "list" in lines[0]
    assert "count=1" in lines[0]
    assert "w-1:active" in lines[0]

    # cancel
    rc, out = _run(capsys, cmd(["cancel", "--watch-id", "w-1", "--principal", "alice"]))
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "cancel" in lines[0]
    assert "watch_id=w-1" in lines[0]
    assert "status=cancelled" in lines[0]

    # resume
    rc, out = _run(capsys, cmd(["resume", "--watch-id", "w-1", "--principal", "alice"]))
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "resume" in lines[0]
    assert "watch_id=w-1" in lines[0]
    assert "status=active" in lines[0]

    # ingest (offline -> unavailable -> exit 1 preserved)
    rc, out = _run(capsys, cmd(["ingest", "--event", ev_json]))
    assert rc == 1
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "ingest" in lines[0]
    assert "deliveries=1" in lines[0]
    assert "unavailable=1" in lines[0]

    # replay (unacked delivery present)
    rc, out = _run(capsys, cmd(["replay"]))
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "replay" in lines[0]
    assert "pending=1" in lines[0]
    assert "unavailable=1" in lines[0]

    # fetch delivery_id via default JSON replay for ack
    rc, raw_replay = _run(capsys, ["--state", str(state), "replay"])
    assert rc == 0
    delivery_id = json.loads(raw_replay)[0]["delivery_id"]

    # ack
    rc, out = _run(capsys, cmd(["ack", "--delivery-id", delivery_id, "--principal", "alice"]))
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "ack" in lines[0]
    assert f"delivery_id={delivery_id}" in lines[0]
    assert "acked=True" in lines[0]


def test_ingest_summary_exit_code_budget_exhausted(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = tmp_path / "watch_state.json"
    spec = _sample_spec("w-budget")
    spec["budget"]["max_requests"] = 0
    rc, _ = _run(capsys, ["--state", str(state), "register", "--spec", json.dumps(spec)])
    assert rc == 0

    rc, out = _run(capsys, ["--state", str(state), "ingest", "--event", json.dumps(_sample_event()), "--summary"])
    assert rc == 1
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "budget_exhausted=1" in lines[0]


def test_error_path_returns_exit_1_with_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "watch_state.json"

    rc, out = _run(capsys, ["--state", str(state), "--summary", "inspect", "--watch-id", "missing"])
    assert rc == 1
    assert json.loads(out) == {"error": "watch_not_found"}


def test_format_watch_summary_redacts_secrets_and_collapses_newlines() -> None:
    summary = jev_watch.format_watch_summary(
        "register",
        {
            "watch_id": "w-sec\nline2",
            "status": "active",
            "principal": "Bearer supersecrettoken12345",
            "scope": "repo/test",
            "expires_utc": "2099-01-01T00:00:00Z",
        },
    )
    assert "\n" not in summary
    assert "supersecrettoken12345" not in summary
    assert "[REDACTED]" in summary
