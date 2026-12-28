"""Proof-of-Contract tests for CI Triage v2 Jev choice schema, bus launch-sniper argv, and dedupe."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path
import subprocess
from typing import Any, Mapping
from unittest import mock

import pytest

from fractalpus import jev_adapter
from fractalpus.autopilot.ci_triage_v2 import (
    CITriageSniperV2,
    FAILURE_FAMILIES,
    FAILURE_FAMILY_CRITERIA,
    _extract_jev_family_choice,
    build_ci_triage_sniper_cmd,
    classify_failure,
)
from fractalpus.bus.launch import register_launch_commands
from fractalpus.jev_cells.batch_bisect import (
    _build_systemone_payload,
    _normalize_questions_map,
    validate_request_payload,
)
from fractalpus.jev_cells.transport_retry import JevDecision


def _parse_bus_launch_argv(cmd: list[str]) -> tuple[int, argparse.Namespace | None, str]:
    assert cmd[:2] == ["fractalpus", "bus"]
    parser = argparse.ArgumentParser(prog="fractalpus bus")
    subparsers = parser.add_subparsers(dest="cmd", required=True)
    register_launch_commands(subparsers)
    stderr_buf = io.StringIO()
    try:
        with contextlib.redirect_stderr(stderr_buf):
            ns = parser.parse_args(cmd[2:])
        return 0, ns, ""
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) and exc.code != 0 else 2
        return code, None, stderr_buf.getvalue().strip()


@pytest.mark.parametrize(
    ("answer_payload", "expected"),
    [
        (
            {
                "model": "jev-1.16.0",
                "answers": {"family": {"choice": "infra_flake"}},
            },
            "infra_flake",
        ),
        (
            {
                "model": "jev-1.16.0",
                "answers": {
                    "family": {
                        "probabilities": {
                            "merge_conflict": 0.91,
                            "isolated_test_failure": 0.09,
                        }
                    }
                },
            },
            "merge_conflict",
        ),
        (
            {
                "model": "jev-1.16.0",
                "answers": [{"id": "family", "choice": "static_lint_or_guard"}],
            },
            "static_lint_or_guard",
        ),
        (
            {"model": "jev-1.16.0", "answers": {"family": "missing_env_unkeyed_ci"}},
            "missing_env_unkeyed_ci",
        ),
        ({"model": "jev-1.16.0", "answers": {"family": {"choice": "unknown_family"}}}, None),
        (None, None),
    ],
)
def test_extract_jev_family_choice_handles_decision_answer_shapes(
    answer_payload: Any, expected: str | None
) -> None:
    assert _extract_jev_family_choice(answer_payload) == expected


def test_build_ci_triage_sniper_cmd_accepted_by_real_launch_parser(tmp_path: Path) -> None:
    brief = tmp_path / "brief.md"
    brief.write_text("# brief\n", encoding="utf-8")
    cmd = build_ci_triage_sniper_cmd(
        pr_number=3088,
        head_sha="abcdef1234567890",
        check_name="pytest",
        brief_md_path=brief,
        repo_root=tmp_path,
        worktree=str(tmp_path),
        suspect_files=["fractalpus/autopilot/ci_triage_v2.py", "../escape.py", "/abs/path.py"],
        sniper_max_files=20,
    )

    assert "--prompt" not in cmd
    assert "--worktree" not in cmd
    rc, ns, err = _parse_bus_launch_argv(cmd)
    assert rc == 0, f"Real bus launch parser rejected cmd={cmd}: {err}"
    assert ns is not None
    assert ns.cmd == "launch-sniper"
    assert ns.sniper is True
    assert ns.slot.startswith("ci-triage-pr-3088-")
    assert ns.brief_file == str(brief)
    assert ns.sniper_file == ["fractalpus/autopilot/ci_triage_v2.py"]
    assert ns.no_gh_issue is True


def test_end_to_end_execution_id_proof_of_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2E proof-of-contract covering Jev criteria+answer, real bus parser, and failure retry dedupe."""
    execution_id = "exec-w1-01-proof-of-contract-3088"
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("JEV_API_KEY", "unit-test-jev-key")
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)

    sample_prs = [
        {
            "number": 3088,
            "headRefName": "fix/w1-01-ci-triage-v2-and-jev-422-contract",
            "headRefOid": "feedface1234567890",
            "title": "fix: ci triage v2 contract",
            "url": "https://github.com/josh-p-dev/Fractalpus/pull/3088",
            "statusCheckRollup": [
                {
                    "name": "pytest-unit",
                    "conclusion": "FAILURE",
                    "detailsUrl": (
                        "https://github.com/josh-p-dev/Fractalpus/actions/runs/555111/job/666222"
                    ),
                }
            ],
        }
    ]

    seen_jev_payloads: list[dict[str, Any]] = []

    def fake_ask_pack(
        state: Mapping[str, Any],
        questions: Any,
        *,
        model: str = jev_adapter.DEFAULT_MODEL,
        **kwargs: Any,
    ) -> JevDecision:
        qmap = _normalize_questions_map(list(questions))
        wire_payload = _build_systemone_payload(model, state, qmap)
        validate_request_payload(wire_payload)
        seen_jev_payloads.append(wire_payload)

        family_q = wire_payload["questions"]["family"]
        assert family_q["type"] == "choice"
        assert "criteria" in family_q
        assert isinstance(family_q["criteria"], dict)
        assert set(FAILURE_FAMILIES).issubset(family_q["criteria"].keys())
        assert "choices" not in family_q

        # Deliberately override deterministic 'isolated_test_failure' -> 'infra_flake'
        return JevDecision(
            status="ok",
            answer={
                "model": model,
                "answers": {
                    "family": {
                        "choice": "infra_flake",
                        "probabilities": {"infra_flake": 0.95, "isolated_test_failure": 0.05},
                    }
                },
            },
            requested_model=model,
            answered_model=model,
            state_digest=execution_id,
            latency_ms=3,
            attempts=1,
            input_tokens=50,
            fallback_reason=None,
            call_id=execution_id,
            output_tokens=10,
        )

    launch_attempts: list[tuple[list[str], int]] = []

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=json.dumps(sample_prs), stderr=""
            )
        if cmd[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout="FAILED tests/test_ci_triage_v2_proof_of_contract.py::test_x - AssertionError\n",
                stderr="",
            )
        if cmd[:1] == ["git"]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=f"worktree {tmp_path}\nbranch refs/heads/fix/w1-01-ci-triage-v2-and-jev-422-contract\n",
                stderr="",
            )
        if cmd[:2] == ["fractalpus", "bus"]:
            # Always validate built argv against real fractalpus/bus/launch.py parser first.
            parse_rc, ns, parse_err = _parse_bus_launch_argv(cmd)
            assert parse_rc == 0, f"Real bus launch parser rejected argv: {parse_err}"
            assert ns is not None
            assert Path(ns.brief_file).is_file()
            assert "tests/test_ci_triage_v2_proof_of_contract.py" in ns.sniper_file

            # Attempt 1 simulates a transient exit-2 / launch rejection; Attempt 2 accepts (exit 0).
            simulated_rc = 2 if len(launch_attempts) == 0 else 0
            launch_attempts.append((list(cmd), simulated_rc))
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=simulated_rc,
                stdout="launched" if simulated_rc == 0 else "",
                stderr="" if simulated_rc == 0 else "simulated launch failure",
            )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        dry_run=False,
        use_jev=True,
        subprocess_runner=runner,
        comms_emitter=lambda target, **kw: {"ok": True, "to": target},
    )

    with mock.patch.object(jev_adapter, "ask_pack", side_effect=fake_ask_pack):
        # Cycle 1: Launch fails with exit 2 -> MUST NOT permanently deduplicate!
        r1 = sniper.run_once()
        assert len(r1["actions"]) == 1
        assert r1["actions"][0]["returncode"] == 2
        assert r1["actions"][0]["launch_accepted"] is False
        assert r1["actions"][0]["used_jev"] is True
        assert r1["actions"][0]["family"] == "infra_flake"
        assert len(launch_attempts) == 1

        persisted_after_fail = json.loads(sniper.state_path.read_text(encoding="utf-8"))  # type: ignore[union-attr]
        assert "3088:feedface1234567890" not in persisted_after_fail["dispatched"]

        # Cycle 2: Retries the same PR+SHA -> launch succeeds (exit 0) -> deduplicated!
        r2 = sniper.run_once()
        assert len(r2["actions"]) == 1
        assert r2["actions"][0]["returncode"] == 0
        assert r2["actions"][0]["launch_accepted"] is True
        assert r2["actions"][0]["used_jev"] is True
        assert r2["actions"][0]["family"] == "infra_flake"
        assert len(launch_attempts) == 2

        persisted_after_ok = json.loads(sniper.state_path.read_text(encoding="utf-8"))  # type: ignore[union-attr]
        assert "3088:feedface1234567890" in persisted_after_ok["dispatched"]
        assert persisted_after_ok["dispatched"]["3088:feedface1234567890"]["returncode"] == 0

        # Cycle 3: Accepted launch IS deduplicated (0 new actions, 0 new launches).
        r3 = sniper.run_once()
        assert r3["actions"] == []
        assert len(launch_attempts) == 2

    assert len(seen_jev_payloads) == 2
    assert set(FAILURE_FAMILY_CRITERIA.keys()) == set(FAILURE_FAMILIES)


def test_classify_failure_jev_override_updates_directive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "unit-test-jev-key")

    def fake_ask_pack(state: Mapping[str, Any], questions: Any, **kwargs: Any) -> JevDecision:
        assert questions[0]["type"] == "choice"
        assert set(questions[0]["criteria"].keys()) == set(FAILURE_FAMILIES)
        return JevDecision(
            status="ok",
            answer={"model": "jev-1.16.0", "answers": {"family": {"choice": "merge_conflict"}}},
            requested_model="jev-1.16.0",
            answered_model="jev-1.16.0",
            state_digest="digest",
            latency_ms=1,
            attempts=1,
            input_tokens=10,
            fallback_reason=None,
            call_id="call-override-1",
        )

    with mock.patch.object(jev_adapter, "ask_pack", side_effect=fake_ask_pack):
        res = classify_failure(
            "FAILED tests/test_demo.py::test_a - AssertionError",
            check_name="pytest",
            use_jev=True,
        )

    assert res["used_jev"] is True
    assert res["family"] == "merge_conflict"
    assert "conflict" in res["directive"].lower()


def test_legacy_failed_dispatch_entry_is_retried_and_not_permanently_deduped(
    tmp_path: Path,
) -> None:
    """Pre-upgrade state with returncode=2 must be retried instead of staying stranded."""
    state_path = tmp_path / ".ops" / "autopilot" / "ci_triage_state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "dispatched": {
                    "3088:legacysha1234": {
                        "pr_number": 3088,
                        "head_sha": "legacysha1234",
                        "returncode": 2,
                    }
                },
                "open_incidents": {},
                "mttg_history": [],
            }
        ),
        encoding="utf-8",
    )
    sample_prs = [
        {
            "number": 3088,
            "headRefName": "fix/legacy-retry",
            "headRefOid": "legacysha1234",
            "statusCheckRollup": [
                {
                    "name": "pytest",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/josh-p-dev/Fractalpus/actions/runs/1/job/2",
                }
            ],
        }
    ]
    launched: list[list[str]] = []

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=json.dumps(sample_prs), stderr="")
        if cmd[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="FAILED tests/test_a.py::test_1\n", stderr="")
        if cmd[:1] == ["git"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        launched.append(list(cmd))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")

    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        state_path=state_path,
        dry_run=False,
        use_jev=False,
        subprocess_runner=runner,
        comms_emitter=lambda target, **kw: {"ok": True, "to": target},
    )
    r1 = sniper.run_once()
    assert len(r1["actions"]) == 1
    assert r1["actions"][0]["returncode"] == 0
    assert len(launched) == 1

    r2 = sniper.run_once()
    assert r2["actions"] == []
    assert len(launched) == 1


def test_dry_run_and_sandbox_do_not_contaminate_external_ops_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inherited FRACTALPUS_OPS_DIR must never receive writes from dry_run or sandboxed triage."""
    external_ops = tmp_path / "external_live_ops"
    external_ops.mkdir(parents=True, exist_ok=True)
    sandbox_repo = tmp_path / "sandbox_repo"
    sandbox_repo.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(external_ops))
    monkeypatch.setenv("JEV_API_KEY", "unit-test-jev-key")

    sample_prs = [
        {
            "number": 3089,
            "headRefName": "fix/dry-run-isolation",
            "headRefOid": "cafebabe1234",
            "statusCheckRollup": [
                {
                    "name": "pytest",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/josh-p-dev/Fractalpus/actions/runs/3/job/4",
                }
            ],
        }
    ]

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=json.dumps(sample_prs), stderr="")
        if cmd[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="FAILED tests/test_b.py::test_2\n", stderr="")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    def fake_ask_pack(state: Mapping[str, Any], questions: Any, **kwargs: Any) -> JevDecision:
        return JevDecision(
            status="ok",
            answer={"model": "jev-1.16.0", "answers": {"family": {"choice": "infra_flake"}}},
            requested_model="jev-1.16.0",
            answered_model="jev-1.16.0",
            state_digest="digest",
            latency_ms=1,
            attempts=1,
            input_tokens=10,
            fallback_reason=None,
            call_id="dry-run-isolation-call",
        )

    sniper = CITriageSniperV2(
        repo_root=sandbox_repo,
        dry_run=True,
        use_jev=True,
        subprocess_runner=runner,
    )
    with mock.patch.object(jev_adapter, "ask_pack", side_effect=fake_ask_pack):
        res = sniper.run_once()

    assert len(res["actions"]) == 1
    assert list(external_ops.iterdir()) == []

