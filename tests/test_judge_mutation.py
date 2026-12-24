"""Mutation tests for the Fractalpus judge / evaluator suite (Addendum VI #3).

Proves that the baseline invariants pass AND that the evaluator assertions FAIL
CLOSED (kill each mutant) without modifying any repository source file on disk.

Mutants covered:
1. ``DecisionLease.transfer_if_stronger`` always returning ``False``.
2. ``DecisionLease.submit_decision`` skipping the stale owner/generation guard,
   plus expired/unresolved lease detection in ``heterarchy_replay``.
3. Missing ``council_dissolved`` event on an otherwise resolved contract.
4. Missing ``causal_link_to_c`` gating in ``octopus_cycle.py`` counterfactual ablation.
5. Silent false-positive ``AcceptanceResult.passed`` property in ``live_topology_race.py``.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import heterarchy_lease as hl
from scripts import heterarchy_replay as hr
from scripts import live_topology_race as ltr
from scripts import octopus_cycle as oc


def _assert_transfer_invariant(result: dict[str, Any]) -> None:
    """Evaluator check for authority transfer in heterarchy_lease.run_demo()."""
    assert result["transferred"] is True, "expected authority transfer A -> B"
    assert result["final_owner"] == "B", f"expected final_owner='B', got {result['final_owner']!r}"
    assert result["final_generation"] == 2, (
        f"expected final_generation=2, got {result['final_generation']}"
    )


def _assert_crash_coronation_invariant(result: dict[str, Any]) -> None:
    """Evaluator check for stale-owner rejection in run_crash_coronation()."""
    assert result["valid_decisions_count"] == 1, (
        f"expected 1 valid decision, got {result['valid_decisions_count']}"
    )
    assert result["rejected_late_decisions"] == 1, (
        f"expected 1 rejected late decision, got {result['rejected_late_decisions']}"
    )


def test_mutant_1_transfer_if_stronger_always_false(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutant 1: transfer_if_stronger returning False must be caught and killed."""
    # Baseline passes.
    base_demo = hl.run_demo()
    _assert_transfer_invariant(base_demo)
    base_crash = hl.run_crash_coronation()
    _assert_crash_coronation_invariant(base_crash)

    # Mutate in memory: always refuse authority transfer.
    monkeypatch.setattr(hl.DecisionLease, "transfer_if_stronger", lambda self, new_owner, evidence: False)

    mut_demo = hl.run_demo()
    assert mut_demo["transferred"] is False
    assert mut_demo["final_owner"] == "A"
    assert mut_demo["final_generation"] == 1
    with pytest.raises(AssertionError):
        _assert_transfer_invariant(mut_demo)

    mut_crash = hl.run_crash_coronation()
    assert mut_crash["valid_decisions_count"] == 2
    assert mut_crash["rejected_late_decisions"] == 0
    with pytest.raises(AssertionError):
        _assert_crash_coronation_invariant(mut_crash)


def test_mutant_2_stale_decision_and_expired_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Mutant 2: skipping stale owner/gen guard and expired/unresolved lease must fail closed."""
    # Baseline raises StaleLeaseError and records late_decision_rejected.
    base_log = hl.EventLog()
    with hl.DecisionLease(
        question_id="q-stale-base",
        owner="A",
        affected_peers=["B"],
        evidence_score=hl.EVIDENCE_RANKS["hunch"],
        owner_digest_or_id="a-init",
        log=base_log,
    ) as lease:
        ev_b = hl.Evidence(
            kind="both_sides_check",
            summary="B stronger check",
            peer_id="B",
            digest="b-strong",
        )
        assert lease.transfer_if_stronger("B", ev_b) is True
        with pytest.raises(hl.StaleLeaseError):
            lease.submit_decision(actor="A", decision={"stale": True}, generation=1, check_passed=True)
        lease.submit_decision(actor="B", decision={"ok": True}, generation=2, check_passed=True)

    assert any(ev.event_type == "late_decision_rejected" for ev in base_log)
    base_report = hr.replay_jsonl(base_log.to_jsonl(), source="<baseline>")
    assert base_report["anomalies"] == []

    # Mutate submit_decision to skip the actor/generation guard.
    def unguarded_submit_decision(
        self: hl.DecisionLease,
        actor: str,
        decision: dict[str, Any],
        generation: int | None = None,
        check_passed: bool = True,
    ) -> dict[str, Any]:
        self.decision = dict(decision)
        self.log.append(
            event_type="decision_submitted",
            question_id=self.question_id,
            actor=actor,
            generation=generation if generation is not None else self.generation,
            details={"check_passed": check_passed, "decision": dict(decision)},
        )
        if check_passed:
            self.status = "resolved"
        return self.decision

    monkeypatch.setattr(hl.DecisionLease, "submit_decision", unguarded_submit_decision)

    mut_log = hl.EventLog()
    with hl.DecisionLease(
        question_id="q-stale-mut",
        owner="A",
        affected_peers=["B"],
        evidence_score=hl.EVIDENCE_RANKS["hunch"],
        owner_digest_or_id="a-init",
        log=mut_log,
    ) as lease:
        ev_b = hl.Evidence(
            kind="both_sides_check",
            summary="B stronger check",
            peer_id="B",
            digest="b-strong",
        )
        assert lease.transfer_if_stronger("B", ev_b) is True
        # Stale owner A (gen 1) is silently accepted under the mutant.
        lease.submit_decision(actor="A", decision={"stale": True}, generation=1, check_passed=True)
        lease.submit_decision(actor="B", decision={"ok": True}, generation=2, check_passed=True)

    mut_jsonl = mut_log.to_jsonl()
    mut_report = hr.replay_jsonl(mut_jsonl, source="<mutated-stale>")
    assert any(a["kind"] == "late_decision_accepted" for a in mut_report["anomalies"])

    stale_path = tmp_path / "stale_decision.jsonl"
    stale_path.write_text(mut_jsonl, encoding="utf-8")
    assert hr.main(["--strict", str(stale_path)]) == 1

    # Expired / unresolved lease must be flagged as expired_unresolved_lease.
    exp_log = hl.EventLog()
    exp_log.append(
        event_type="council_formed",
        question_id="q-expired",
        actor="A",
        generation=1,
        details={"affected_peers": ["B"], "reason": "wire_format"},
    )
    exp_log.append(
        event_type="lease_handoff_on_expiry",
        question_id="q-expired",
        actor="B",
        generation=2,
        details={"from_owner": "A", "to_owner": "B", "evidence_kind": "one_sided_repro"},
    )
    exp_log.append(
        event_type="lease_blocked_on_expiry",
        question_id="q-expired",
        actor="B",
        generation=2,
        details={"handoff_used": True},
    )
    exp_jsonl = exp_log.to_jsonl()
    exp_report = hr.replay_jsonl(exp_jsonl, source="<expired>")
    assert any(a["kind"] == "expired_unresolved_lease" for a in exp_report["anomalies"])

    exp_path = tmp_path / "expired_lease.jsonl"
    exp_path.write_text(exp_jsonl, encoding="utf-8")
    assert hr.main(["--strict", str(exp_path)]) == 1


def test_mutant_3_missing_council_dissolved(tmp_path: Path) -> None:
    """Mutant 3: dropping council_dissolved from a resolved contract must fail closed."""
    demo = hl.run_demo()
    clean_events = [hl.DecisionEvent.from_dict(ev) for ev in demo["events"]]
    clean_log = hl.EventLog(clean_events)

    # Baseline replay is clean.
    base_report = hr.replay_jsonl(clean_log.to_jsonl(), source="<clean-demo>")
    assert base_report["anomalies"] == []
    assert base_report["last_manager_unnecessary_at"] is not None

    # Drop council_dissolved in memory.
    mut_events = [ev for ev in clean_events if ev.event_type != "council_dissolved"]
    assert len(mut_events) == len(clean_events) - 1
    mut_jsonl = hl.EventLog(mut_events).to_jsonl()

    mut_report = hr.replay_jsonl(mut_jsonl, source="<missing-dissolved>")
    assert any(a["kind"] == "unclosed_lease" for a in mut_report["anomalies"])
    assert mut_report["last_manager_unnecessary_at"] is None

    mut_path = tmp_path / "missing_dissolved.jsonl"
    mut_path.write_text(mut_jsonl, encoding="utf-8")
    assert hr.main(["--strict", str(mut_path)]) == 1


def _write_octopus_stubs(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """Create minimal fake frontier, sim, grand_exp scripts and frozen issues JSON."""
    issues_json = tmp_path / "issues.json"
    issues_json.write_text(
        json.dumps(
            [
                {
                    "number": 101,
                    "title": "Problem B",
                    "matched_primitives": ["graveyard_recall"],
                    "score": 1.0,
                },
                {
                    "number": 102,
                    "title": "Problem C without graveyard_recall",
                    "matched_primitives": ["ci_triage"],
                    "score": 0.9,
                },
            ]
        ),
        encoding="utf-8",
    )

    frontier_py = tmp_path / "stub_frontier.py"
    frontier_py.write_text(
        """
import json, sys
out = {
    "hypotheses": [
        {"issue_number": 101, "issue_title": "Problem B", "problem_id": "B", "matched_primitives": ["graveyard_recall"], "score": 1.0},
        {"issue_number": 102, "issue_title": "Problem C", "problem_id": "C", "matched_primitives": ["ci_triage"], "score": 0.9},
    ]
}
print(json.dumps(out))
""",
        encoding="utf-8",
    )

    sim_py = tmp_path / "stub_sim.py"
    sim_py.write_text(
        """
import json
print(json.dumps({"ok": True, "score": 1.0}))
""",
        encoding="utf-8",
    )

    grand_exp_py = tmp_path / "stub_grand_exp.py"
    grand_exp_py.write_text(
        """
import json, sys
from pathlib import Path

args = sys.argv[1:]
json_out = Path(args[args.index("--json-out") + 1])
ablated = "--ablate-discovery" in args
payload = {
    "capability_delta": 0.2 if ablated else 0.8,
    "failure_delta": 0.4 if ablated else 0.1,
}
json_out.parent.mkdir(parents=True, exist_ok=True)
json_out.write_text(json.dumps(payload), encoding="utf-8")
print(json.dumps(payload))
""",
        encoding="utf-8",
    )

    return issues_json, frontier_py, sim_py, grand_exp_py


def _assert_no_false_causal_claim(payload: dict[str, Any]) -> None:
    """Evaluator check: when C lacks the ablated primitive, claim must be REFUSED."""
    abl = payload["ablation"]
    assert abl["causal_link_to_c"] is False, "expected causal_link_to_c=False"
    assert abl["capability_delta_diff"] == 0.0
    assert abl["failure_delta_diff"] == 0.0
    assert abl["gain_survived_removal"] is True
    assert any(line.startswith("REFUSED:") for line in payload["story_lines"])


def test_mutant_4_octopus_missing_causal_link_gate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Mutant 4: removing causal_link_to_c gating in octopus_cycle.py must be caught."""
    issues_json, frontier_py, sim_py, grand_exp_py = _write_octopus_stubs(tmp_path)

    base_state = tmp_path / "state_base"
    rc = oc.main(
        [
            "--repo-root",
            str(REPO_ROOT),
            "--state-dir",
            str(base_state),
            "--issues-json",
            str(issues_json),
            "--frontier-script",
            str(frontier_py),
            "--sim-script",
            str(sim_py),
            "--grand-exp-script",
            str(grand_exp_py),
            "--ablate-discovery",
            "graveyard_recall",
            "--format",
            "json",
        ]
    )
    assert rc == 0
    base_payload = json.loads(capsys.readouterr().out)
    _assert_no_false_causal_claim(base_payload)

    # Mutate octopus_cycle.py in a tmp_path copy (never touching repo source).
    src_text = (REPO_ROOT / "benchmarks" / "rsi" / "octopus_cycle.py").read_text(encoding="utf-8")
    target = "causal_link_to_c = bool(set(matched_c_primitives) & probe_aliases)"
    assert target in src_text
    mut_script = tmp_path / "mutated_octopus_cycle.py"
    mut_script.write_text(src_text.replace(target, "causal_link_to_c = True", 1), encoding="utf-8")

    spec = importlib.util.spec_from_file_location("mutated_octopus_cycle", mut_script)
    assert spec is not None and spec.loader is not None
    mut_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mut_mod)

    mut_state = tmp_path / "state_mut"
    rc_mut = mut_mod.main(
        [
            "--repo-root",
            str(REPO_ROOT),
            "--state-dir",
            str(mut_state),
            "--issues-json",
            str(issues_json),
            "--frontier-script",
            str(frontier_py),
            "--sim-script",
            str(sim_py),
            "--grand-exp-script",
            str(grand_exp_py),
            "--ablate-discovery",
            "graveyard_recall",
            "--format",
            "json",
        ]
    )
    assert rc_mut == 0
    mut_payload = json.loads(capsys.readouterr().out)
    assert mut_payload["ablation"]["causal_link_to_c"] is True
    assert mut_payload["ablation"]["gain_survived_removal"] is False
    assert not any(line.startswith("REFUSED:") for line in mut_payload["story_lines"])

    with pytest.raises(AssertionError):
        _assert_no_false_causal_claim(mut_payload)


def _assert_acceptance_gate(res: ltr.AcceptanceResult) -> None:
    """Evaluator check: AcceptanceResult.passed must fail closed on non-zero exit / missing checks."""
    if res.exit_code != 0 or res.timed_out or res.total_checks <= 0 or res.passed_checks != res.total_checks:
        assert res.passed is False, f"expected passed=False for {res!r}"
    else:
        assert res.passed is True, f"expected passed=True for {res!r}"


def test_mutant_5_race_acceptance_false_positive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutant 5: AcceptanceResult.passed always returning True must be caught and killed."""
    failing_cases = [
        ltr.AcceptanceResult(patch_id="p1", command=["pytest"], exit_code=1, passed_checks=0, total_checks=1),
        ltr.AcceptanceResult(patch_id="p2", command=["pytest"], exit_code=0, passed_checks=0, total_checks=0),
        ltr.AcceptanceResult(
            patch_id="p3", command=["pytest"], exit_code=0, passed_checks=1, total_checks=2, timed_out=False
        ),
    ]
    for case in failing_cases:
        assert case.passed is False
        _assert_acceptance_gate(case)

    # Baseline _build_report() fails closed (winner is None) when no contestant passes.
    contestant_results = [
        ltr.ContestantResult(
            contestant=name,
            patch_id=f"patch-{name}",
            run_order_index=i,
            worktree_path=f"/tmp/wt-{name}",
            state_dir=f"/tmp/st-{name}",
            status="failed",
            evidence_mode="failed",
            patch_produced=False,
            elapsed_seconds=1.0,
            cost=ltr.CostBreakdown(),
            acceptance=ltr.AcceptanceResult(
                patch_id=f"patch-{name}",
                command=["pytest"],
                exit_code=1,
                passed_checks=0,
                total_checks=1,
            ),
        )
        for i, name in enumerate(ltr.CONTESTANTS)
    ]
    base_report = ltr._build_report(
        race_id="race-mut5",
        mode="rehearsal",
        rehearsal=True,
        repo_root=REPO_ROOT,
        base_ref="HEAD",
        order=list(ltr.CONTESTANTS),
        results=contestant_results,
    )
    assert base_report["winner"] is None

    # Mutate AcceptanceResult.passed to always return True.
    monkeypatch.setattr(ltr.AcceptanceResult, "passed", property(lambda self: True))

    with pytest.raises(AssertionError):
        _assert_acceptance_gate(failing_cases[0])

    mut_report = ltr._build_report(
        race_id="race-mut5",
        mode="rehearsal",
        rehearsal=True,
        repo_root=REPO_ROOT,
        base_ref="HEAD",
        order=list(ltr.CONTESTANTS),
        results=contestant_results,
    )
    # Mutant falsely crowns a winner even though every contestant failed.
    assert mut_report["winner"] is not None
