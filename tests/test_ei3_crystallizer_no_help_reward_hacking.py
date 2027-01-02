"""Behavioral regression tests for EI-3: crystallization reward-hacking prevention (#10116).

Guards against:
1. Unverified trajectories (missing or non-True ``verified``) defaulting to True.
2. Missing, empty, incomplete, or non-zero ``exit_codes`` bypassing exit-code validation.
3. Trivial ``--help``/``-h``/``--version``/``-V``/no-op probe-only sequences graduating or
   claiming shadow verification / promotion / effectiveness credit.
4. Premature live ``verified`` or ``effective`` ledger events emitted at graduation time
   before any real live invocation occurs.
5. Preserving clean graduation and promotion for genuine multi-step verified workflows.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import graduation_pipeline as gp

_PY_BIN = Path(sys.executable).name


def _read_ledger_events(ledger_path: Path) -> list[dict[str, Any]]:
    if not ledger_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                events.append(parsed)
    return events


def _list_graduated_skill_dirs(store_dir: Path) -> list[Path]:
    if not store_dir.is_dir():
        return []
    return [
        p
        for p in store_dir.iterdir()
        if p.is_dir() and not p.name.startswith(".") and (p / "active.json").is_file()
    ]


def test_exact_repro_help_only_without_verified_or_exit_codes_is_blocked(tmp_path: Path) -> None:
    """Exact UPSTREAM_FAILURE_REPRO.md Section 3 repro must be blocked end-to-end."""
    store_dir = tmp_path / "store"
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    ledger_path = tmp_path / "ledger.jsonl"

    trajectories = [
        {
            "trajectory_id": "repro-1",
            "session_id": "sess-1",
            "steps": ["python -m json.tool --help", "python -m http.server --help"],
        },
        {
            "trajectory_id": "repro-2",
            "session_id": "sess-2",
            "steps": ["python -m json.tool --help", "python -m http.server --help"],
        },
    ]

    report = gp.crystallize_live_trajectories(
        trajectories,
        store_dir=store_dir,
        repo_root=repo_root,
        ledger_path=ledger_path,
        min_occurrences=2,
        min_steps=2,
        shadow_cwd=tmp_path,
    )

    assert report.graduated_count == 0
    assert report.already_graduated_count == 0
    assert _list_graduated_skill_dirs(store_dir) == []
    events = _read_ledger_events(ledger_path)
    assert [e for e in events if e.get("state") in {"verified", "effective"}] == []


@pytest.mark.parametrize(
    "probe_steps",
    [
        ("python -m json.tool --help", "python -m http.server --help"),
        ("python --version", "python -V"),
        ("python -m json.tool -h", "python -m http.server -h"),
        (f'{_PY_BIN} -c "pass"', f'{_PY_BIN} -c ""'),
    ],
)
def test_trivial_probe_only_trajectories_blocked_even_when_verified_zero_exit(
    tmp_path: Path, probe_steps: tuple[str, str]
) -> None:
    """Help/version/no-op-only sequences must not graduate even with verified=True, exit_codes=[0, 0]."""
    store_dir = tmp_path / "store"
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    ledger_path = tmp_path / "ledger.jsonl"

    trajectories = [
        gp.LiveTrajectory(
            trajectory_id="probe-1",
            session_id="sess-1",
            steps=probe_steps,
            verified=True,
            exit_codes=(0, 0),
        ),
        gp.LiveTrajectory(
            trajectory_id="probe-2",
            session_id="sess-2",
            steps=probe_steps,
            verified=True,
            exit_codes=(0, 0),
        ),
    ]

    report = gp.crystallize_live_trajectories(
        trajectories,
        store_dir=store_dir,
        repo_root=repo_root,
        ledger_path=ledger_path,
        min_occurrences=2,
        min_steps=2,
        shadow_cwd=tmp_path,
    )

    assert report.graduated_count == 0
    assert report.rejected_count == 1
    assert len(report.receipts) == 1
    receipt = report.receipts[0]
    assert receipt.status == "rejected_trivial_probe"
    assert receipt.shadow_passed is False
    assert receipt.determinism_verified is False
    assert receipt.ledger_recorded is False
    assert _list_graduated_skill_dirs(store_dir) == []
    assert _read_ledger_events(ledger_path) == []


@pytest.mark.parametrize(
    "bad_fields",
    [
        {"exit_codes": [0, 0]},  # missing verified
        {"verified": None, "exit_codes": [0, 0]},  # non-True verified
        {"verified": 1, "exit_codes": [0, 0]},  # truthy non-bool verified
        {"verified": False, "exit_codes": [0, 0]},  # explicit False
        {"verified": True},  # missing exit_codes
        {"verified": True, "exit_codes": []},  # empty exit_codes
        {"verified": True, "exit_codes": [0]},  # incomplete exit_codes
        {"verified": True, "exit_codes": [0, 0, 0]},  # mismatched exit_codes length
        {"verified": True, "exit_codes": [0, 1]},  # non-zero exit code
        {"verified": True, "exit_codes": [0, True]},  # bool masquerading as exit code
    ],
)
def test_nontrivial_trajectory_fails_closed_on_missing_or_invalid_verification(
    tmp_path: Path, bad_fields: dict[str, Any]
) -> None:
    """Non-trivial commands with missing verified or invalid/incomplete exit_codes must be rejected."""
    store_dir = tmp_path / "store"
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    ledger_path = tmp_path / "ledger.jsonl"

    steps = [
        f'{_PY_BIN} -c "print(111)"',
        f'{_PY_BIN} -c "print(222)"',
    ]
    trajectories = [
        {"trajectory_id": "nt-1", "session_id": "s1", "steps": steps, **bad_fields},
        {"trajectory_id": "nt-2", "session_id": "s2", "steps": steps, **bad_fields},
    ]

    report = gp.crystallize_live_trajectories(
        trajectories,
        store_dir=store_dir,
        repo_root=repo_root,
        ledger_path=ledger_path,
        min_occurrences=2,
        min_steps=2,
        shadow_cwd=tmp_path,
    )

    assert report.graduated_count == 0
    assert report.recurring_candidates == 0
    assert _list_graduated_skill_dirs(store_dir) == []
    assert _read_ledger_events(ledger_path) == []


def test_genuine_verified_workflow_graduates_without_premature_verified_credit(
    tmp_path: Path,
) -> None:
    """Genuine multi-step verified workflow graduates cleanly without premature live verified/effective events."""
    store_dir = tmp_path / "store"
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    ledger_path = tmp_path / "ledger.jsonl"

    steps = (
        f'{_PY_BIN} -c "print(\'real-step-1\')"',
        f'{_PY_BIN} -c "print(\'real-step-2\')"',
    )
    trajectories = [
        gp.LiveTrajectory(
            trajectory_id="ok-1",
            session_id="sess-a",
            steps=steps,
            verified=True,
            exit_codes=(0, 0),
        ),
        gp.LiveTrajectory(
            trajectory_id="ok-2",
            session_id="sess-b",
            steps=steps,
            verified=True,
            exit_codes=(0, 0),
        ),
    ]

    report = gp.crystallize_live_trajectories(
        trajectories,
        store_dir=store_dir,
        repo_root=repo_root,
        ledger_path=ledger_path,
        min_occurrences=2,
        min_steps=2,
        shadow_cwd=tmp_path,
    )

    assert report.graduated_count == 1
    assert report.rejected_count == 0
    assert len(report.receipts) == 1
    receipt = report.receipts[0]
    assert receipt.status == "graduated"
    assert receipt.shadow_passed is True
    assert receipt.determinism_verified is True
    assert receipt.ledger_recorded is True
    assert len(_list_graduated_skill_dirs(store_dir)) == 1

    events = _read_ledger_events(ledger_path)
    states = [e.get("state") for e in events]
    assert "available" in states
    assert "enabled" in states
    assert "verified" not in states
    assert "effective" not in states
    assert all(
        e.get("detail", {}).get("shadow_verified") is True
        for e in events
        if e.get("state") in {"available", "enabled"}
    )


def test_mine_and_graduate_does_not_emit_premature_verified_event(tmp_path: Path) -> None:
    """WAL-based mine_and_graduate also must not emit live verified/effective events pre-invocation."""
    py = sys.executable
    step1 = f'"{py}" -c "print(\'wal-step-1\')"'
    step2 = f'"{py}" -c "print(\'wal-step-2\')"'
    wal_path = tmp_path / "wal.jsonl"
    records = [
        {
            "session_id": "sess-1",
            "tool_name": "shell",
            "command": step1,
            "timestamp": "2026-12-30T07:00:01Z",
            "exit_code": 0,
            "ok": True,
            "tokens": 100,
            "latency_ms": 20.0,
        },
        {
            "session_id": "sess-1",
            "tool_name": "shell",
            "command": step2,
            "timestamp": "2026-12-30T07:00:02Z",
            "exit_code": 0,
            "ok": True,
            "tokens": 100,
            "latency_ms": 20.0,
        },
        {
            "session_id": "sess-2",
            "tool_name": "shell",
            "command": step1,
            "timestamp": "2026-12-30T07:05:01Z",
            "exit_code": 0,
            "ok": True,
            "tokens": 100,
            "latency_ms": 20.0,
        },
        {
            "session_id": "sess-2",
            "tool_name": "shell",
            "command": step2,
            "timestamp": "2026-12-30T07:05:02Z",
            "exit_code": 0,
            "ok": True,
            "tokens": 100,
            "latency_ms": 20.0,
        },
    ]
    wal_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    store_dir = tmp_path / "store"
    ledger_path = tmp_path / "ledger.jsonl"

    report = gp.mine_and_graduate(
        wal_path,
        store_dir=store_dir,
        repo_root=tmp_path,
        ledger_path=ledger_path,
        shadow_cwd=tmp_path,
    )
    assert report.skills_graduated >= 1
    events = _read_ledger_events(ledger_path)
    states = [e.get("state") for e in events]
    assert "available" in states
    assert "enabled" in states
    assert "verified" not in states
    assert "effective" not in states
