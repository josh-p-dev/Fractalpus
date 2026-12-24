"""Mutation tests for the Fractalpus judge / evaluator suite (Addendum VI #3).

Proves that the baseline invariants pass AND that the evaluator assertions FAIL
CLOSED (kill each mutant) without modifying any repository source file on disk.

Mutants covered:
1–3. Removed following Wave 1 Borax deletion of ``scripts/heterarchy_lease.py``
     and ``scripts/heterarchy_replay.py``.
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

from scripts import speculative_race as ltr
from benchmarks.rsi import octopus_cycle as oc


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


def test_quorum_ballot_model_family_prefix_grouping() -> None:
    from fractalpus.quorum_policy import BallotOutcome, QuorumBallot

    homogeneous_pairs = [
        ("gemini-a", "gemini-b"),
        ("gemini-4-neon-high", "gemini-helium-low"),
        ("gpt-5", "gpt-6.3-astra"),
        ("claude-sonnet", "claude-opus"),
    ]
    for m1, m2 in homogeneous_pairs:
        ballot = QuorumBallot(min_voters=2, require_diverse_models=True)
        ballot.cast_vote("v1", m1, "APPROVE")
        ballot.cast_vote("v2", m2, "APPROVE")
        result = ballot.tally()
        assert result.outcome == BallotOutcome.ESCALATE, f"Expected ESCALATE for {m1} + {m2}"
        assert "homogeneous_model_panel_rejected" in result.reason

    diverse_ballot = QuorumBallot(min_voters=2, require_diverse_models=True)
    diverse_ballot.cast_vote("v1", "gemini-4-neon-high", "APPROVE")
    diverse_ballot.cast_vote("v2", "gpt-5", "APPROVE")
    diverse_result = diverse_ballot.tally()
    assert diverse_result.outcome == BallotOutcome.CONSENSUS

