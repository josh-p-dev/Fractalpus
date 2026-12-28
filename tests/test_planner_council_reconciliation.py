"""Behavioral tests for Planner Council anti-placeholder gate and a_1 -> a_2 reconciliation loop."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.planner_council import (
    PlannerCouncilEngine,
    verify_plan_contract,
)
from fractalpus.planner_council.council import (
    _A1_CRAFT_LENS,
    _A2_CRAFT_LENS,
    _find_placeholder_fields,
    _has_placeholder_values,
)

BASE_SHA = "9be3d741aabbccddeeff00112233445566778899"


def _concrete_proposal(intent: str = "Enforce fail-closed hook gate with stdlib verifier.") -> dict[str, Any]:
    return {
        "intent": intent,
        "alternatives_rejected": ["Advisory warnings only: ignored under concurrent load."],
        "invariants": ["Zero network calls in hook verification path."],
        "verification": ["pytest -q tests/test_planner_council_reconciliation.py"],
        "consumer_wiring_proof": {
            "producer_paths": ["fractalpus/planner_council/council.py"],
            "runtime_callers": ["fractalpus/commands/planner_council_cmd.py"],
            "autonomic_trigger": "plan_council_seal_command",
        },
    }


def test_craft_lenses_have_no_literal_ellipsis_placeholders() -> None:
    assert '"..."' not in _A1_CRAFT_LENS
    assert '"..."' not in _A2_CRAFT_LENS
    assert "TBD" in _A1_CRAFT_LENS
    assert "placeholder" in _A1_CRAFT_LENS.lower()
    assert "placeholder" in _A2_CRAFT_LENS.lower()


@pytest.mark.parametrize(
    ("mutator", "expected_field"),
    [
        (lambda d: d.__setitem__("intent", "..."), "intent"),
        (lambda d: d.__setitem__("intent", "   "), "intent"),
        (lambda d: d.__setitem__("intent", "<root objective>"), "intent"),
        (lambda d: d.__setitem__("intent", "TBD"), "intent"),
        (lambda d: d.__setitem__("intent", "TODO"), "intent"),
        (lambda d: d.__setitem__("alternatives_rejected", ["..."]), "alternatives_rejected[0]"),
        (lambda d: d.__setitem__("invariants", []), "invariants"),
        (lambda d: d.__setitem__("verification", ["   "]), "verification[0]"),
        (lambda d: d.__setitem__("verification", ["pytest <test_path>"]), "verification[0]"),
        (lambda d: d.__setitem__("verification", ["pytest <...>"]), "verification[0]"),
        (lambda d: d["consumer_wiring_proof"].__setitem__("producer_paths", ["..."]), "consumer_wiring_proof.producer_paths[0]"),
        (lambda d: d["consumer_wiring_proof"].__setitem__("runtime_callers", ["TBD"]), "consumer_wiring_proof.runtime_callers[0]"),
        (lambda d: d["consumer_wiring_proof"].__setitem__("autonomic_trigger", "…"), "consumer_wiring_proof.autonomic_trigger"),
    ],
)
def test_has_placeholder_values_detects_stubs_and_empties(mutator, expected_field: str) -> None:
    payload = _concrete_proposal()
    assert _has_placeholder_values(payload) is False

    mutator(payload)
    assert _has_placeholder_values(payload) is True
    assert expected_field in _find_placeholder_fields(payload)


def test_has_placeholder_values_does_not_false_positive_on_real_text() -> None:
    payload = _concrete_proposal(
        intent="Reject TODO and TBD placeholder tokens in Planner Council responses."
    )
    payload["verification"] = ["python scripts/check.py < sample_input.json"]
    assert _has_placeholder_values(payload) is False


def test_a1_placeholder_triggers_retry_and_recovers(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    a1_attempts = 0

    def fake_llm(seat: str, _sys: str, user_prompt: str) -> dict[str, Any]:
        nonlocal a1_attempts
        payload = json.loads(user_prompt)
        calls.append((seat, payload))
        if seat == "a_1":
            a1_attempts += 1
            if a1_attempts == 1:
                return {
                    "intent": "...",
                    "alternatives_rejected": ["..."],
                    "invariants": ["..."],
                    "verification": ["..."],
                    "consumer_wiring_proof": {
                        "producer_paths": ["..."],
                        "runtime_callers": ["..."],
                        "autonomic_trigger": "...",
                    },
                }
            return _concrete_proposal()
        return {"verdict": "SEALED", "critique": "Concrete proposal accepted.", **_concrete_proposal()}

    engine = PlannerCouncilEngine(
        repo_root=tmp_path,
        llm_runner=fake_llm,
        allow_live_clients=False,
    )
    res = engine.run_council(
        work_id="swc01-retry-ok",
        repo="josh-p-dev/Fractalpus",
        base_sha=BASE_SHA,
        owned_globs=["fractalpus/planner_council/council.py"],
        intent="Cure placeholder output.",
        output_path=tmp_path / "contract.json",
    )

    assert res.ok is True
    assert res.contract is not None
    assert res.rounds == 1
    assert a1_attempts == 2
    assert "placeholder_retry_error" in calls[1][1]
    assert "intent" in calls[1][1]["placeholder_retry_error"]


def test_persistent_a1_placeholder_fails_closed_without_calling_a2_or_astra(tmp_path: Path) -> None:
    seats_called: list[str] = []
    astra_called = False

    def fake_llm(seat: str, _sys: str, _user_prompt: str) -> dict[str, Any]:
        seats_called.append(seat)
        return {
            "intent": "...",
            "alternatives_rejected": ["..."],
            "invariants": ["TBD"],
            "verification": ["TODO"],
            "consumer_wiring_proof": {
                "producer_paths": ["<path>"],
                "runtime_callers": [""],
                "autonomic_trigger": "...",
            },
        }

    def fake_astra(_ctx: dict[str, Any]) -> dict[str, Any]:
        nonlocal astra_called
        astra_called = True
        return {"verdict": "SEALED", "findings": []}

    engine = PlannerCouncilEngine(
        repo_root=tmp_path,
        llm_runner=fake_llm,
        astra_runner=fake_astra,
        allow_live_clients=False,
    )
    res = engine.run_council(
        work_id="swc01-retry-fail",
        repo="josh-p-dev/Fractalpus",
        base_sha=BASE_SHA,
        owned_globs=["hooks/pre_tool_use.py"],
        intent="Must fail closed on persistent placeholders.",
    )

    assert res.ok is False
    assert res.contract is None
    assert seats_called == ["a_1", "a_1"]
    assert astra_called is False
    assert any(err.startswith("a1_placeholder_output:") for err in res.errors)


def test_a2_persistent_placeholder_fails_closed(tmp_path: Path) -> None:
    seats_called: list[str] = []

    def fake_llm(seat: str, _sys: str, _user_prompt: str) -> dict[str, Any]:
        seats_called.append(seat)
        if seat == "a_1":
            return _concrete_proposal()
        return {"verdict": "SEALED", "critique": "ok", "intent": "..."}

    engine = PlannerCouncilEngine(
        repo_root=tmp_path,
        llm_runner=fake_llm,
        allow_live_clients=False,
    )
    res = engine.run_council(
        work_id="swc01-a2-placeholder",
        repo="josh-p-dev/Fractalpus",
        base_sha=BASE_SHA,
        owned_globs=["fractalpus/planner_council/council.py"],
        intent="Reject a_2 placeholder overrides.",
    )

    assert res.ok is False
    assert res.contract is None
    assert seats_called == ["a_1", "a_2", "a_2"]
    assert any(err.startswith("a2_placeholder_output:intent") for err in res.errors)


def test_reconciliation_round_converts_contested_to_sealed_then_astra(tmp_path: Path) -> None:
    seen_calls: list[tuple[str, dict[str, Any]]] = []
    astra_calls: list[dict[str, Any]] = []

    def fake_llm(seat: str, _sys: str, user_prompt: str) -> dict[str, Any]:
        payload = json.loads(user_prompt)
        seen_calls.append((seat, payload))
        round_idx = payload["round"]

        if seat == "a_1":
            if round_idx == 1:
                return _concrete_proposal(intent="Initial hook gate proposal missing symlink invariant.")
            assert payload.get("reconciled_proposal") is True
            assert "symlink traversal" in payload["a2_feedback"]["critique"]
            assert "Reject symlink escape outside repo root." in payload["a2_feedback"]["invariants"]
            reconciled = _concrete_proposal(
                intent="Reconciled hook gate proposal rejecting symlink escape and preserving stdlib isolation."
            )
            reconciled["invariants"] = [
                "Zero network calls in hook verification path.",
                "Reject symlink escape outside repo root.",
            ]
            return reconciled

        # seat == "a_2"
        if round_idx == 1:
            return {
                **_concrete_proposal(intent="Initial hook gate proposal missing symlink invariant."),
                "verdict": "CONTESTED",
                "critique": "P0 gap: proposal does not address symlink traversal outside repo root.",
                "invariants": ["Reject symlink escape outside repo root."],
            }
        assert "previous_a2_critique" in payload
        assert "Reject symlink escape outside repo root." in payload["a1_proposal"]["invariants"]
        return {
            "verdict": "SEALED",
            "critique": "P0 symlink traversal objection resolved in Round 2.",
            **payload["a1_proposal"],
        }

    def fake_astra(ctx: dict[str, Any]) -> dict[str, Any]:
        astra_calls.append(ctx)
        assert ctx["a2_critique"]["verdict"] == "SEALED"
        assert "Reconciled hook gate proposal" in ctx["a1_proposal"]["intent"]
        return {"verdict": "SEALED", "findings": ["Reconciled proposal verified."]}

    engine = PlannerCouncilEngine(
        repo_root=tmp_path,
        llm_runner=fake_llm,
        astra_runner=fake_astra,
        allow_live_clients=False,
    )
    out_path = tmp_path / ".ops" / "plan_contracts" / "swc01-reconcile.json"
    res = engine.run_council(
        work_id="swc01-reconcile",
        repo="josh-p-dev/Fractalpus",
        base_sha=BASE_SHA,
        owned_globs=["hooks/guards/plan_contract_gate.py"],
        intent="Enforce fail-closed hook gate.",
        output_path=out_path,
    )

    assert res.ok is True
    assert res.rounds == 2
    assert res.requires_cross_family is True
    assert res.contract is not None
    assert len(astra_calls) == 1
    assert [seat for seat, _ in seen_calls] == ["a_1", "a_2", "a_1", "a_2"]
    assert "Reconciled hook gate proposal" in res.contract.intent
    assert res.contract.approval_receipt["cross_family_sha256"] == res.cross_family_sha256

    ver = verify_plan_contract(
        out_path,
        repo="josh-p-dev/Fractalpus",
        current_base_sha=BASE_SHA,
        target_paths=["hooks/guards/plan_contract_gate.py"],
    )
    assert ver.ok is True


def test_persistent_contested_fails_closed_without_calling_astra(tmp_path: Path) -> None:
    astra_calls = 0

    def fake_llm(seat: str, _sys: str, user_prompt: str) -> dict[str, Any]:
        payload = json.loads(user_prompt)
        if seat == "a_1":
            return _concrete_proposal(intent=f"Proposal round {payload['round']}")
        return {
            "verdict": "CONTESTED",
            "critique": f"Unresolved P0 flaw in round {payload['round']}.",
            **_concrete_proposal(intent=f"Contested round {payload['round']}"),
        }

    def fake_astra(_ctx: dict[str, Any]) -> dict[str, Any]:
        nonlocal astra_calls
        astra_calls += 1
        return {"verdict": "SEALED", "findings": []}

    engine = PlannerCouncilEngine(
        repo_root=tmp_path,
        llm_runner=fake_llm,
        astra_runner=fake_astra,
        allow_live_clients=False,
    )
    res = engine.run_council(
        work_id="swc01-contested-forever",
        repo="josh-p-dev/Fractalpus",
        base_sha=BASE_SHA,
        owned_globs=["hooks/guards/plan_contract_gate.py"],
        intent="Must refuse to seal when a_2 stays CONTESTED.",
        max_rounds=2,
    )

    assert res.ok is False
    assert res.contract is None
    assert res.rounds == 2
    assert astra_calls == 0
    assert "a2_skeptic_not_sealed:CONTESTED" in res.errors


@pytest.mark.parametrize("bad_rounds", [0, 1, -1])
def test_invalid_max_rounds_fails_closed(tmp_path: Path, bad_rounds: int) -> None:
    engine = PlannerCouncilEngine(repo_root=tmp_path, allow_live_clients=False)
    res = engine.run_council(
        work_id="swc01-bad-rounds",
        repo="josh-p-dev/Fractalpus",
        base_sha=BASE_SHA,
        owned_globs=["fractalpus/planner_council/council.py"],
        intent="Reject max_rounds below 2.",
        max_rounds=bad_rounds,
    )
    assert res.ok is False
    assert res.contract is None
    assert res.errors == (f"invalid_max_rounds:{bad_rounds}",)


def test_default_max_rounds_converges_on_round_3_after_round_2_critique(tmp_path: Path) -> None:
    seen_rounds: list[tuple[str, int]] = []

    def fake_llm(seat: str, _sys: str, user_prompt: str) -> dict[str, Any]:
        payload = json.loads(user_prompt)
        round_idx = int(payload["round"])
        seen_rounds.append((seat, round_idx))

        if seat == "a_1":
            if round_idx == 1:
                return _concrete_proposal(intent="Round 1 initial proposal.")
            if round_idx == 2:
                assert payload.get("reconciled_proposal") is True
                assert "missing rollback" in payload["a2_feedback"]["critique"]
                return _concrete_proposal(intent="Round 2 proposal adding rollback.")
            assert payload.get("reconciled_proposal") is True
            assert "missing atomic rename" in payload["a2_feedback"]["critique"]
            final = _concrete_proposal(intent="Round 3 converged proposal with rollback and atomic rename.")
            final["invariants"] = [
                "Zero network calls in hook verification path.",
                "Rollback cleanly on failure.",
                "Use atomic rename when persisting contract.",
            ]
            return final

        if round_idx == 1:
            return {
                **_concrete_proposal(),
                "verdict": "CONTESTED",
                "critique": "P0 gap: missing rollback path on write failure.",
            }
        if round_idx == 2:
            return {
                **_concrete_proposal(),
                "verdict": "CONTESTED",
                "critique": "P0 gap: missing atomic rename guarantee.",
            }
        return {
            **payload["a1_proposal"],
            "verdict": "SEALED",
            "critique": "All Round 1 and Round 2 objections resolved in Round 3.",
        }

    engine = PlannerCouncilEngine(
        repo_root=tmp_path,
        llm_runner=fake_llm,
        allow_live_clients=False,
    )
    out_path = tmp_path / ".ops" / "plan_contracts" / "converge-r3.json"
    res = engine.run_council(
        work_id="converge-r3",
        repo="josh-p-dev/Fractalpus",
        base_sha=BASE_SHA,
        owned_globs=["fractalpus/planner_council/council.py"],
        intent="Converge on Round 3 by default.",
        output_path=out_path,
    )

    assert res.ok is True
    assert res.rounds == 3
    assert seen_rounds == [("a_1", 1), ("a_2", 1), ("a_1", 2), ("a_2", 2), ("a_1", 3), ("a_2", 3)]
    assert res.contract is not None
    assert "Round 3 converged proposal" in res.contract.intent


@pytest.mark.parametrize("configured_rounds", [2, 3, 4])
def test_configurable_max_rounds_runs_up_to_limit(tmp_path: Path, configured_rounds: int) -> None:
    seen_rounds: list[tuple[str, int]] = []

    def fake_llm(seat: str, _sys: str, user_prompt: str) -> dict[str, Any]:
        payload = json.loads(user_prompt)
        round_idx = int(payload["round"])
        seen_rounds.append((seat, round_idx))
        if seat == "a_1":
            return _concrete_proposal(intent=f"Proposal round {round_idx}.")
        return {
            **_concrete_proposal(intent=f"Contested round {round_idx}."),
            "verdict": "CONTESTED",
            "critique": f"Still contested in round {round_idx}.",
        }

    res = PlannerCouncilEngine(
        repo_root=tmp_path,
        llm_runner=fake_llm,
        allow_live_clients=False,
    ).run_council(
        work_id=f"cfg-rounds-{configured_rounds}",
        repo="josh-p-dev/Fractalpus",
        base_sha=BASE_SHA,
        owned_globs=["fractalpus/planner_council/council.py"],
        intent="Respect configured max_rounds.",
        max_rounds=configured_rounds,
    )

    assert res.ok is False
    assert res.rounds == configured_rounds
    assert max(r for _, r in seen_rounds) == configured_rounds
    assert "a2_skeptic_not_sealed:CONTESTED" in res.errors


def test_cli_seal_max_rounds_default_and_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    from fractalpus.commands import planner_council_cmd
    from fractalpus.planner_council.council import CouncilRunResult

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    planner_council_cmd.register_parser(sub)

    ns_default = parser.parse_args(
        [
            "plan-council",
            "seal",
            "--work-id",
            "cli-r-default",
            "--repo",
            "josh-p-dev/Fractalpus",
            "--base-sha",
            BASE_SHA,
            "--owned-glob",
            "fractalpus/planner_council/council.py",
            "--intent",
            "Check default max-rounds.",
        ]
    )
    assert ns_default.max_rounds == 3

    ns_custom = parser.parse_args(
        [
            "plan-council",
            "seal",
            "--work-id",
            "cli-r-4",
            "--repo",
            "josh-p-dev/Fractalpus",
            "--base-sha",
            BASE_SHA,
            "--owned-glob",
            "fractalpus/planner_council/council.py",
            "--intent",
            "Check custom max-rounds.",
            "--max-rounds",
            "4",
        ]
    )
    assert ns_custom.max_rounds == 4

    observed_max_rounds: list[int] = []

    def _spy_run_council(self: PlannerCouncilEngine, **kwargs: Any) -> CouncilRunResult:
        observed_max_rounds.append(int(kwargs["max_rounds"]))
        return CouncilRunResult(ok=False, contract=None, rounds=0, errors=("spy_stop",))

    monkeypatch.setattr(PlannerCouncilEngine, "run_council", _spy_run_council)

    ns_custom.repo_root = str(tmp_path)
    rc_custom = planner_council_cmd.cmd_plan_council(ns_custom)
    assert rc_custom == 1
    assert observed_max_rounds == [4]
    capsys.readouterr()

    ns_bad = parser.parse_args(
        [
            "plan-council",
            "seal",
            "--work-id",
            "cli-r-1",
            "--repo",
            "josh-p-dev/Fractalpus",
            "--base-sha",
            BASE_SHA,
            "--owned-glob",
            "fractalpus/planner_council/council.py",
            "--intent",
            "Reject max-rounds < 2.",
            "--max-rounds",
            "1",
        ]
    )
    ns_bad.repo_root = str(tmp_path)
    rc_bad = planner_council_cmd.cmd_plan_council(ns_bad)
    assert rc_bad == 2
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["ok"] is False
    assert err_payload["error"] == "invalid_max_rounds:1"


def test_a2_placeholder_critique_and_empty_override_fail_closed(tmp_path: Path) -> None:
    def fake_llm_bad_critique(seat: str, _sys: str, _user_prompt: str) -> dict[str, Any]:
        if seat == "a_1":
            return _concrete_proposal()
        return {"verdict": "SEALED", "critique": "...", **_concrete_proposal()}

    res_critique = PlannerCouncilEngine(
        repo_root=tmp_path,
        llm_runner=fake_llm_bad_critique,
        allow_live_clients=False,
    ).run_council(
        work_id="swc01-bad-critique",
        repo="josh-p-dev/Fractalpus",
        base_sha=BASE_SHA,
        owned_globs=["fractalpus/planner_council/council.py"],
        intent="Reject placeholder a_2 critique.",
    )
    assert res_critique.ok is False
    assert res_critique.contract is None
    assert any(err.startswith("a2_placeholder_output:critique") for err in res_critique.errors)

    def fake_llm_empty_override(seat: str, _sys: str, _user_prompt: str) -> dict[str, Any]:
        if seat == "a_1":
            return _concrete_proposal()
        return {"verdict": "SEALED", "critique": "Reviewed.", "verification": []}

    res_empty = PlannerCouncilEngine(
        repo_root=tmp_path,
        llm_runner=fake_llm_empty_override,
        allow_live_clients=False,
    ).run_council(
        work_id="swc01-empty-override",
        repo="josh-p-dev/Fractalpus",
        base_sha=BASE_SHA,
        owned_globs=["fractalpus/planner_council/council.py"],
        intent="Reject explicit empty override in a_2.",
    )
    assert res_empty.ok is False
    assert res_empty.contract is None
    assert any(err.startswith("a2_placeholder_output:verification") for err in res_empty.errors)


@pytest.mark.parametrize(
    ("astra_behavior", "expected_error_prefix"),
    [
        ({"verdict": "CONTESTED", "findings": ["P0 bypass"]}, "cross_family_not_sealed:CONTESTED"),
        ({"verdict": "UNAVAILABLE", "findings": ["offline"]}, "cross_family_not_sealed:UNAVAILABLE"),
        (RuntimeError("astra timeout"), "cross_family_failed:astra timeout"),
    ],
)
def test_post_reconciliation_astra_failure_never_persists_contract(
    tmp_path: Path,
    astra_behavior: Any,
    expected_error_prefix: str,
) -> None:
    def fake_llm(seat: str, _sys: str, user_prompt: str) -> dict[str, Any]:
        payload = json.loads(user_prompt)
        round_idx = payload["round"]
        if seat == "a_1":
            return _concrete_proposal(intent=f"Reconciled proposal round {round_idx}.")
        if round_idx == 1:
            return {
                **_concrete_proposal(),
                "verdict": "CONTESTED",
                "critique": "Add explicit symlink guard invariant.",
            }
        return {
            **payload["a1_proposal"],
            "verdict": "SEALED",
            "critique": "All P0 issues resolved in round 2.",
        }

    def fake_astra(_ctx: dict[str, Any]) -> dict[str, Any]:
        if isinstance(astra_behavior, Exception):
            raise astra_behavior
        return astra_behavior

    out_path = tmp_path / ".ops" / "plan_contracts" / "must-not-exist.json"
    res = PlannerCouncilEngine(
        repo_root=tmp_path,
        llm_runner=fake_llm,
        astra_runner=fake_astra,
        allow_live_clients=False,
    ).run_council(
        work_id="swc01-astra-fail",
        repo="josh-p-dev/Fractalpus",
        base_sha=BASE_SHA,
        owned_globs=["hooks/guards/plan_contract_gate.py"],
        intent="Ensure Astra failures prevent persistence.",
        output_path=out_path,
    )

    assert res.ok is False
    assert res.contract is None
    assert res.rounds == 2
    assert not out_path.exists()
    assert expected_error_prefix in res.errors
