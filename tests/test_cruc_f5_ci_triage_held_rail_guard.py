"""Behavioral tests for CRUC-F5: held immutable-rail guard in CITriageSniperV2."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.autopilot.ci_triage_v2 import CITriageSniperV2


def _make_fake_runner(
    prs: list[dict[str, Any]],
    *,
    failed_log: str = "FAILED tests/test_sample.py::test_boom - AssertionError\n",
    recorded_cmds: list[list[str]],
):
    def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(prs), stderr="")
        if cmd[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=failed_log, stderr="")
        if "worktree" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "launch-sniper" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return _runner


def test_skips_when_sole_failure_is_immutable_rail_modified(tmp_path: Path) -> None:
    recorded_cmds: list[list[str]] = []
    prs = [
        {
            "number": 9901,
            "headRefName": "feat/policy-edit",
            "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "url": "https://github.com/org/repo/pull/9901",
            "title": "Policy update awaiting review",
            "isDraft": False,
            "labels": [],
            "statusCheckRollup": [
                {
                    "name": "pytest",
                    "conclusion": "SUCCESS",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/100/job/200",
                },
                {
                    "name": "immutable_rail_modified",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/101/job/201",
                },
            ],
        }
    ]
    events_path = tmp_path / "events.jsonl"
    state_path = tmp_path / "state.json"
    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        state_path=state_path,
        events_path=events_path,
        use_jev=False,
        subprocess_runner=_make_fake_runner(prs, recorded_cmds=recorded_cmds),
        comms_emitter=lambda *a, **kw: {"ok": True},
    )

    result = sniper.run_once()

    assert result["ok"] is True
    assert len(result["actions"]) == 1
    action = result["actions"][0]
    assert action["action"] == "skip_held_immutable_rail"
    assert action["spawn_sniper"] is False
    assert action["sniper_skipped"] is True
    assert action["launch_accepted"] is False
    assert action["required_label"] == "policy-change-reviewed"
    assert action["pr_number"] == 9901
    assert action["held_checks"] == ["immutable_rail_modified"]
    assert 9901 in result["processed_prs"]
    assert not any("launch-sniper" in cmd for cmd in recorded_cmds)
    assert not any(cmd[:3] == ["gh", "run", "view"] for cmd in recorded_cmds)

    emitted = [
        json.loads(line)
        for line in events_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(ev.get("action") == "skip_held_immutable_rail" and ev.get("pr_number") == 9901 for ev in emitted)

    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["dispatched"] == {}


def test_skips_when_all_failures_are_immutable_rail_variants(tmp_path: Path) -> None:
    recorded_cmds: list[list[str]] = []
    prs = [
        {
            "number": 9902,
            "headRefName": "feat/rail-guard",
            "headRefOid": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "url": "https://github.com/org/repo/pull/9902",
            "title": "Rail guard update",
            "isDraft": False,
            "labels": [{"name": "needs-triage"}],
            "statusCheckRollup": [
                {
                    "name": "immutable-rail",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/102/job/202",
                },
                {
                    "name": "Immutable Rails Guard (PR)",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/103/job/203",
                },
            ],
        }
    ]
    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        state_path=tmp_path / "state.json",
        events_path=tmp_path / "events.jsonl",
        use_jev=False,
        subprocess_runner=_make_fake_runner(prs, recorded_cmds=recorded_cmds),
        comms_emitter=lambda *a, **kw: {"ok": True},
    )

    result = sniper.run_once()

    assert len(result["actions"]) == 1
    action = result["actions"][0]
    assert action["action"] == "skip_held_immutable_rail"
    assert action["held_checks"] == ["immutable-rail", "Immutable Rails Guard (PR)"]
    assert not any("launch-sniper" in cmd for cmd in recorded_cmds)


def test_dispatches_normally_when_immutable_rail_and_pytest_both_fail(tmp_path: Path) -> None:
    recorded_cmds: list[list[str]] = []
    prs = [
        {
            "number": 9903,
            "headRefName": "fix/real-bug-and-rail",
            "headRefOid": "cccccccccccccccccccccccccccccccccccccccc",
            "url": "https://github.com/org/repo/pull/9903",
            "title": "Touches rail and breaks pytest",
            "isDraft": False,
            "labels": [],
            "statusCheckRollup": [
                {
                    "name": "immutable_rail_modified",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/104/job/204",
                },
                {
                    "name": "pytest",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/105/job/205",
                },
            ],
        }
    ]
    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        state_path=tmp_path / "state.json",
        events_path=tmp_path / "events.jsonl",
        use_jev=False,
        subprocess_runner=_make_fake_runner(
            prs,
            failed_log="FAILED tests/test_core.py::test_behavior - AssertionError: boom\n",
            recorded_cmds=recorded_cmds,
        ),
        comms_emitter=lambda *a, **kw: {"ok": True},
    )

    result = sniper.run_once()

    assert len(result["actions"]) == 1
    action = result["actions"][0]
    assert action["action"] == "dispatch_ci_triage_sniper"
    assert action["check_name"] == "pytest"
    assert action["launch_accepted"] is True
    assert any("launch-sniper" in cmd for cmd in recorded_cmds)
    assert any(cmd[:4] == ["gh", "run", "view", "105"] for cmd in recorded_cmds)


def test_dispatches_normally_when_immutable_rail_and_ruff_both_fail(tmp_path: Path) -> None:
    recorded_cmds: list[list[str]] = []
    prs = [
        {
            "number": 9904,
            "headRefName": "fix/lint-and-rail",
            "headRefOid": "dddddddddddddddddddddddddddddddddddddddd",
            "url": "https://github.com/org/repo/pull/9904",
            "title": "Touches rail and fails ruff",
            "isDraft": False,
            "labels": [],
            "statusCheckRollup": [
                {
                    "name": "immutable_rail_modified",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/106/job/206",
                },
                {
                    "name": "ruff",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/107/job/207",
                },
            ],
        }
    ]
    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        state_path=tmp_path / "state.json",
        events_path=tmp_path / "events.jsonl",
        use_jev=False,
        subprocess_runner=_make_fake_runner(
            prs,
            failed_log="src/app.py:12:1: F401 unused import\n",
            recorded_cmds=recorded_cmds,
        ),
        comms_emitter=lambda *a, **kw: {"ok": True},
    )

    result = sniper.run_once()

    assert len(result["actions"]) == 1
    action = result["actions"][0]
    assert action["action"] == "dispatch_ci_triage_sniper"
    assert action["check_name"] == "ruff"
    assert action["deterministic_category"] == "lint"
    assert action["launch_accepted"] is True
    assert any("launch-sniper" in cmd for cmd in recorded_cmds)


def test_does_not_skip_when_policy_change_reviewed_label_present(tmp_path: Path) -> None:
    recorded_cmds: list[list[str]] = []
    prs = [
        {
            "number": 9905,
            "headRefName": "feat/approved-policy",
            "headRefOid": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
            "url": "https://github.com/org/repo/pull/9905",
            "title": "Approved policy PR",
            "isDraft": False,
            "labels": [{"name": "policy-change-reviewed"}],
            "statusCheckRollup": [
                {
                    "name": "immutable_rail_modified",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/108/job/208",
                }
            ],
        }
    ]
    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        state_path=tmp_path / "state.json",
        events_path=tmp_path / "events.jsonl",
        use_jev=False,
        subprocess_runner=_make_fake_runner(
            prs,
            failed_log="FAILED tests/test_policy.py::test_x\n",
            recorded_cmds=recorded_cmds,
        ),
        comms_emitter=lambda *a, **kw: {"ok": True},
    )

    result = sniper.run_once()

    assert len(result["actions"]) == 1
    assert result["actions"][0]["action"] == "dispatch_ci_triage_sniper"
    assert any("launch-sniper" in cmd for cmd in recorded_cmds)


def test_skips_when_immutable_rail_token_appears_in_check_output_summary(tmp_path: Path) -> None:
    recorded_cmds: list[list[str]] = []
    prs = [
        {
            "number": 9906,
            "headRefName": "feat/output-summary-rail",
            "headRefOid": "ffffffffffffffffffffffffffffffffffffffff",
            "url": "https://github.com/org/repo/pull/9906",
            "title": "Generic check name with rail summary",
            "isDraft": False,
            "labels": [],
            "statusCheckRollup": [
                {
                    "name": "policy-gate",
                    "conclusion": "FAILURE",
                    "output": {
                        "summary": "Blocked: immutable_rail_modified; awaiting policy-change-reviewed"
                    },
                    "detailsUrl": "https://github.com/org/repo/actions/runs/109/job/209",
                }
            ],
        }
    ]
    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        state_path=tmp_path / "state.json",
        events_path=tmp_path / "events.jsonl",
        use_jev=False,
        subprocess_runner=_make_fake_runner(prs, recorded_cmds=recorded_cmds),
        comms_emitter=lambda *a, **kw: {"ok": True},
    )

    result = sniper.run_once()

    assert len(result["actions"]) == 1
    assert result["actions"][0]["action"] == "skip_held_immutable_rail"
    assert result["actions"][0]["spawn_sniper"] is False
    assert not any("launch-sniper" in cmd for cmd in recorded_cmds)


def test_skips_fast_gate_when_immutable_rail_modified_only_in_failed_log(tmp_path: Path) -> None:
    """Adversarial realistic test matching live PRs (#9761/#9770/#9550) on GitHub Actions."""
    recorded_cmds: list[list[str]] = []
    prs = [
        {
            "number": 9761,
            "headRefName": "feat/held-policy-guard",
            "headRefOid": "1111111111111111111111111111111111111111",
            "url": "https://github.com/org/repo/pull/9761",
            "title": "Held policy PR",
            "isDraft": False,
            "labels": [],
            "files": [{"path": "hooks/guard_universal_safety.py"}],
            "statusCheckRollup": [
                {
                    "name": "Fast gate (ubuntu-latest / Python 3.12)",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/20001/job/30001",
                }
            ],
        }
    ]
    real_job_log = (
        "Fast gate (ubuntu-latest / Python 3.12)\tImmutable rails\t2027-01-02T05:00:00Z "
        '{"ok": false, "violation_code": "NC-RAIL-01", "reason": "immutable_rail_modified", '
        '"required_label": "policy-change-reviewed", "files": ["hooks/guard_universal_safety.py"]}\n'
        "Fast gate (ubuntu-latest / Python 3.12)\tImmutable rails\t2027-01-02T05:00:01Z "
        "##[error]Process completed with exit code 3.\n"
    )
    state_path = tmp_path / "state.json"
    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        state_path=state_path,
        events_path=tmp_path / "events.jsonl",
        use_jev=False,
        subprocess_runner=_make_fake_runner(prs, failed_log=real_job_log, recorded_cmds=recorded_cmds),
        comms_emitter=lambda *a, **kw: {"ok": True},
    )

    result = sniper.run_once()

    assert result["ok"] is True
    assert len(result["actions"]) == 1
    action = result["actions"][0]
    assert action["action"] == "skip_held_immutable_rail"
    assert action["detection_source"] == "failed_log"
    assert action["spawn_sniper"] is False
    assert action["sniper_skipped"] is True
    assert action["launch_accepted"] is False
    assert action["required_label"] == "policy-change-reviewed"
    assert action["check_name"] == "Fast gate (ubuntu-latest / Python 3.12)"
    assert any(cmd[:3] == ["gh", "run", "view"] for cmd in recorded_cmds)
    assert not any("launch-sniper" in cmd for cmd in recorded_cmds)
    assert json.loads(state_path.read_text(encoding="utf-8"))["dispatched"] == {}


def test_dispatches_fast_gate_when_log_has_both_immutable_rail_and_pytest_failure(
    tmp_path: Path,
) -> None:
    recorded_cmds: list[list[str]] = []
    prs = [
        {
            "number": 9771,
            "headRefName": "fix/rail-plus-pytest",
            "headRefOid": "2222222222222222222222222222222222222222",
            "url": "https://github.com/org/repo/pull/9771",
            "title": "Rail and pytest failure",
            "isDraft": False,
            "labels": [],
            "files": [{"path": "hooks/guard_universal_safety.py"}],
            "statusCheckRollup": [
                {
                    "name": "Fast gate (ubuntu-latest / Python 3.12)",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/20002/job/30002",
                }
            ],
        }
    ]
    mixed_log = (
        "Fast gate (ubuntu-latest / Python 3.12)\tImmutable rails\t2027-01-02T05:00:00Z "
        "Blocked: immutable_rail_modified awaiting policy-change-reviewed\n"
        "Fast gate (ubuntu-latest / Python 3.12)\tpytest\t2027-01-02T05:00:10Z "
        "FAILED tests/test_core.py::test_behavior - AssertionError: boom\n"
        "Fast gate (ubuntu-latest / Python 3.12)\tpytest\t2027-01-02T05:00:11Z "
        "1 failed, 12 passed in 0.42s\n"
    )
    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        state_path=tmp_path / "state.json",
        events_path=tmp_path / "events.jsonl",
        use_jev=False,
        subprocess_runner=_make_fake_runner(prs, failed_log=mixed_log, recorded_cmds=recorded_cmds),
        comms_emitter=lambda *a, **kw: {"ok": True},
    )

    result = sniper.run_once()

    assert len(result["actions"]) == 1
    action = result["actions"][0]
    assert action["action"] == "dispatch_ci_triage_sniper"
    assert action["launch_accepted"] is True
    assert any("launch-sniper" in cmd for cmd in recorded_cmds)


def test_dispatches_fast_gate_when_log_has_both_immutable_rail_and_ruff_failure(
    tmp_path: Path,
) -> None:
    recorded_cmds: list[list[str]] = []
    prs = [
        {
            "number": 9772,
            "headRefName": "fix/rail-plus-ruff",
            "headRefOid": "3333333333333333333333333333333333333333",
            "url": "https://github.com/org/repo/pull/9772",
            "title": "Rail and ruff failure",
            "isDraft": False,
            "labels": [],
            "files": [{"path": ".github/workflows/ci.yml"}],
            "statusCheckRollup": [
                {
                    "name": "Fast gate (ubuntu-latest / Python 3.12)",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/20003/job/30003",
                }
            ],
        }
    ]
    mixed_log = (
        "Fast gate (ubuntu-latest / Python 3.12)\tImmutable rails\t2027-01-02T05:00:00Z "
        "Blocked: immutable_rail_modified awaiting policy-change-reviewed\n"
        "Fast gate (ubuntu-latest / Python 3.12)\truff\t2027-01-02T05:00:05Z "
        "fractalpus/app.py:12:1: F401 unused import\n"
        "Fast gate (ubuntu-latest / Python 3.12)\truff\t2027-01-02T05:00:05Z "
        "Found 1 error.\n"
    )
    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        state_path=tmp_path / "state.json",
        events_path=tmp_path / "events.jsonl",
        use_jev=False,
        subprocess_runner=_make_fake_runner(prs, failed_log=mixed_log, recorded_cmds=recorded_cmds),
        comms_emitter=lambda *a, **kw: {"ok": True},
    )

    result = sniper.run_once()

    assert len(result["actions"]) == 1
    action = result["actions"][0]
    assert action["action"] == "dispatch_ci_triage_sniper"
    assert action["deterministic_category"] == "lint"
    assert action["launch_accepted"] is True
    assert any(cmd[:3] == ["fractalpus", "bus", "launch-sniper"] for cmd in recorded_cmds)


def test_skips_fast_gate_via_changed_immutable_rail_prefix_without_unrelated_failure(
    tmp_path: Path,
) -> None:
    recorded_cmds: list[list[str]] = []
    prs = [
        {
            "number": 9550,
            "headRefName": "chore/ci-workflow-update",
            "headRefOid": "4444444444444444444444444444444444444444",
            "url": "https://github.com/org/repo/pull/9550",
            "title": "Update CI workflow",
            "isDraft": False,
            "labels": [],
            "files": [{"path": ".github/workflows/ci.yml"}],
            "statusCheckRollup": [
                {
                    "name": "Fast gate (ubuntu-latest / Python 3.12)",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/20004/job/30004",
                }
            ],
        }
    ]
    policy_block_log = (
        "Fast gate (ubuntu-latest / Python 3.12)\tPolicy gate\t2027-01-02T05:00:00Z "
        "NC-RAIL-01: protected workflow file modified; maintainer review required.\n"
        "Fast gate (ubuntu-latest / Python 3.12)\tPolicy gate\t2027-01-02T05:00:01Z "
        "##[error]Process completed with exit code 3.\n"
    )
    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        state_path=tmp_path / "state.json",
        events_path=tmp_path / "events.jsonl",
        use_jev=False,
        subprocess_runner=_make_fake_runner(
            prs, failed_log=policy_block_log, recorded_cmds=recorded_cmds
        ),
        comms_emitter=lambda *a, **kw: {"ok": True},
    )

    result = sniper.run_once()

    assert len(result["actions"]) == 1
    action = result["actions"][0]
    assert action["action"] == "skip_held_immutable_rail"
    assert action["detection_source"] == "immutable_rail_changed_files"
    assert action["spawn_sniper"] is False
    assert not any(cmd[:3] == ["fractalpus", "bus", "launch-sniper"] for cmd in recorded_cmds)


def test_dispatches_fast_gate_when_second_unrelated_check_also_fails(tmp_path: Path) -> None:
    recorded_cmds: list[list[str]] = []
    prs = [
        {
            "number": 9773,
            "headRefName": "fix/two-failing-checks",
            "headRefOid": "5555555555555555555555555555555555555555",
            "url": "https://github.com/org/repo/pull/9773",
            "title": "Two failing checks",
            "isDraft": False,
            "labels": [],
            "files": [{"path": "hooks/guard_universal_safety.py"}],
            "statusCheckRollup": [
                {
                    "name": "Fast gate (ubuntu-latest / Python 3.12)",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/20005/job/30005",
                },
                {
                    "name": "pytest",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/20006/job/30006",
                },
            ],
        }
    ]
    rail_only_log = (
        "Fast gate (ubuntu-latest / Python 3.12)\tImmutable rails\t2027-01-02T05:00:00Z "
        "Blocked: immutable_rail_modified awaiting policy-change-reviewed\n"
    )
    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        state_path=tmp_path / "state.json",
        events_path=tmp_path / "events.jsonl",
        use_jev=False,
        subprocess_runner=_make_fake_runner(
            prs, failed_log=rail_only_log, recorded_cmds=recorded_cmds
        ),
        comms_emitter=lambda *a, **kw: {"ok": True},
    )

    result = sniper.run_once()

    assert len(result["actions"]) == 1
    assert result["actions"][0]["action"] == "dispatch_ci_triage_sniper"
    assert any("launch-sniper" in cmd for cmd in recorded_cmds)
