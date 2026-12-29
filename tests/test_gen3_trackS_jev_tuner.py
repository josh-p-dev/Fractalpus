"""Behavioral tests for standalone Jev 1.16.0 auto-tuner and jev-craft tune/rollback CLI."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.jev_cells.tuner import (
    DEFAULT_TUNING_RELDIR,
    LabeledOutcome,
    PerturbationCase,
    calibrate_threshold,
    canonical_digest,
    check_choice_permutation_stability,
    check_perturbation_sensitivity,
    default_perturbation_cases,
    ensure_git_info_exclude,
    rollback_node,
    tune_node,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_clean_node(node_id: str = "gate_alpha", threshold: float = 0.72) -> dict[str, Any]:
    return {
        "id": node_id,
        "model": HOSTED_JEV_MODEL_ID,
        "questions": [
            {
                "id": "policy_ok",
                "type": "noul",
                "instructions": "Does the evidence in `state.evidence` satisfy all checks?",
                "criteria": {"true": "Yes, checks pass.", "false": "No, checks fail."},
                "threshold": threshold,
            },
            {
                "id": "route_choice",
                "type": "choice",
                "instructions": "Select the appropriate action for `state.verdict`.",
                "criteria": {
                    "proceed": "Checks passed cleanly.",
                    "block": "Critical failure detected.",
                    "escalate": "Evidence is truncated or ambiguous.",
                },
            },
        ],
    }


def _sensitive_evaluator(_node: Any, state: Any) -> dict[str, str]:
    verdict = str(state.get("verdict", "")).upper()
    if verdict == "PASS":
        return {"behavior": "proceed"}
    if verdict == "FAIL":
        return {"behavior": "block"}
    return {"behavior": "escalate"}


def _sample_improving_outcomes() -> list[LabeledOutcome]:
    return [
        LabeledOutcome("gate_alpha", "c1", 0.55, True, prevented_failure=True),
        LabeledOutcome("gate_alpha", "c2", 0.60, True, prevented_failure=True),
        LabeledOutcome("gate_alpha", "c3", 0.82, True, prevented_failure=False),
        LabeledOutcome("gate_alpha", "c4", 0.25, False, prevented_failure=False),
        LabeledOutcome("gate_alpha", "c5", 0.35, False, prevented_failure=False),
    ]


def test_default_tuning_reldir_is_core_ops_path() -> None:
    assert DEFAULT_TUNING_RELDIR == Path(".ops") / "jev_tuning"


def test_labeled_outcome_from_dict_and_defaults() -> None:
    raw = {
        "node_id": "n1",
        "case_id": "case_42",
        "predicted_prob": "0.63",
        "actual_label": True,
        "prevented_failure": True,
        "state_digest": "abc123",
        "metadata": {"source": "replay"},
    }
    outcome = LabeledOutcome.from_dict(raw)
    assert outcome.node_id == "n1"
    assert outcome.case_id == "case_42"
    assert outcome.predicted_prob == pytest.approx(0.63)
    assert outcome.actual_label is True
    assert outcome.prevented_failure is True
    assert outcome.state_digest == "abc123"
    assert outcome.metadata == {"source": "replay"}

    minimal = LabeledOutcome.from_dict({})
    assert minimal.node_id == "default"
    assert minimal.predicted_prob == pytest.approx(0.5)
    assert minimal.actual_label is False
    assert minimal.prevented_failure is False
    assert minimal.metadata == {}


def test_calibrate_threshold_brier_f1_ss31_penalty_and_improvement() -> None:
    outcomes = _sample_improving_outcomes()
    cal = calibrate_threshold(outcomes, current_threshold=0.72)

    assert cal["sample_count"] == 5
    # At 0.72, c1 (0.55) and c2 (0.60) are false negatives with prevented_failure=True.
    assert cal["baseline"]["missed_prevented_failures"] == 2
    assert cal["baseline"]["utility"] == pytest.approx(
        cal["baseline"]["f1"] - 0.15 * 2,
        abs=1e-4,
    )
    # Expected Brier score: ((0.55-1)^2 + (0.60-1)^2 + (0.82-1)^2 + 0.25^2 + 0.35^2) / 5
    expected_brier = ((0.45**2) + (0.40**2) + (0.18**2) + (0.25**2) + (0.35**2)) / 5.0
    assert cal["baseline"]["brier"] == pytest.approx(expected_brier, abs=1e-4)

    # Best threshold drops below 0.55 to recover both prevented-failure positives with F1=1.0.
    assert cal["improved"] is True
    assert cal["best"]["missed_prevented_failures"] == 0
    assert cal["best"]["f1"] == pytest.approx(1.0)
    assert cal["best"]["utility"] == pytest.approx(1.0)
    assert cal["recommended_threshold"] <= 0.55
    assert cal["recommended_threshold"] == cal["best"]["threshold"]


def test_calibrate_threshold_empty_outcomes() -> None:
    cal = calibrate_threshold([], current_threshold=0.68)
    assert cal["sample_count"] == 0
    assert cal["improved"] is False
    assert cal["recommended_threshold"] == pytest.approx(0.68)
    assert cal["baseline"]["brier"] == pytest.approx(0.0)
    assert cal["baseline"]["f1"] == pytest.approx(0.0)
    assert cal["baseline"]["missed_prevented_failures"] == 0


def test_check_choice_permutation_stability_behavioral() -> None:
    choice_q = {
        "type": "choice",
        "instructions": "Pick the best route.",
        "criteria": {"alpha": "Option A", "beta": "Option B", "gamma": "Option C"},
    }

    # Non-choice passthrough
    noul_res = check_choice_permutation_stability({"type": "noul", "instructions": "Ok?"})
    assert noul_res["applicable"] is False
    assert noul_res["stable"] is True
    assert noul_res["permutations_generated"] == 0

    # No state / no evaluator returns count without invoking evaluator
    called = False

    def _never_called(_q: Any, _s: Any) -> str:
        nonlocal called
        called = True
        return "alpha"

    skip_res = check_choice_permutation_stability(choice_q, evaluator=_never_called, state=None)
    assert skip_res["applicable"] is True
    assert skip_res["stable"] is True
    assert skip_res["permutations_generated"] == 3
    assert called is False

    # Invariant evaluator passes
    inv_res = check_choice_permutation_stability(
        choice_q,
        evaluator=lambda _q, _s: {"decision": "beta"},
        state={"text": "x"},
    )
    assert inv_res["applicable"] is True
    assert inv_res["stable"] is True
    assert inv_res["order_bias_detected"] is False
    assert inv_res["permutations_generated"] == 3

    # Order-biased evaluator picking first key in criteria is flagged
    def _first_key_bias(q: Any, _s: Any) -> dict[str, str]:
        criteria = q.get("criteria", {})
        first_key = next(iter(criteria.keys()))
        return {"decision": first_key}

    biased_res = check_choice_permutation_stability(
        choice_q,
        evaluator=_first_key_bias,
        state={"text": "x"},
    )
    assert biased_res["applicable"] is True
    assert biased_res["stable"] is False
    assert biased_res["order_bias_detected"] is True
    assert biased_res["permutations_generated"] == 3


def test_check_perturbation_sensitivity_fail_closed_and_prerecorded() -> None:
    node = _make_clean_node()
    assert len(default_perturbation_cases()) == 3

    # Invariant rubber-stamp node must fail closed
    rubber = check_perturbation_sensitivity(node, evaluator=lambda _n, _s: {"behavior": "proceed"})
    assert rubber["sensitive"] is False
    assert rubber["flips_pass_fail"] is False
    assert rubber["distinct_behaviors"] == 1

    # Collapsed PASS == FAIL node must fail closed even if CANNOT_TELL differs
    def _collapsed_pf(_n: Any, state: Any) -> dict[str, str]:
        if state.get("verdict") == "CANNOT_TELL":
            return {"behavior": "escalate"}
        return {"behavior": "proceed"}

    collapsed = check_perturbation_sensitivity(node, evaluator=_collapsed_pf)
    assert collapsed["sensitive"] is False
    assert collapsed["flips_pass_fail"] is False

    # Sensitive calibrated node passes
    good = check_perturbation_sensitivity(node, evaluator=_sensitive_evaluator)
    assert good["sensitive"] is True
    assert good["flips_pass_fail"] is True
    assert good["distinct_behaviors"] == 3

    # Pre-recorded observations via PerturbationCase.from_dict and dict cases when evaluator=None
    prerecorded_dicts = [
        {"case_id": "p1", "variant": "PASS", "state": {"verdict": "PASS"}, "observed_behavior": "proceed"},
        {"case_id": "p2", "variant": "FAIL", "state": {"verdict": "FAIL"}, "decision": "block"},
        {"case_id": "p3", "variant": "CANNOT_TELL", "state": {"verdict": "CANNOT_TELL"}, "label": "escalate"},
    ]
    parsed_case = PerturbationCase.from_dict(prerecorded_dicts[0])
    assert parsed_case.variant == "PASS"

    pre_ok = check_perturbation_sensitivity(node, evaluator=None, cases=prerecorded_dicts)
    assert pre_ok["sensitive"] is True
    assert pre_ok["flips_pass_fail"] is True

    prerecorded_flat = [
        {"case_id": "f1", "variant": "PASS", "state": {"verdict": "PASS"}, "observed_behavior": "proceed"},
        {"case_id": "f2", "variant": "FAIL", "state": {"verdict": "FAIL"}, "observed_behavior": "proceed"},
    ]
    pre_bad = check_perturbation_sensitivity(node, evaluator=None, cases=prerecorded_flat)
    assert pre_bad["sensitive"] is False
    assert pre_bad["flips_pass_fail"] is False


def test_tune_and_rollback_persistence_versions_hashes_and_secret_scrubbing(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "custom_tuning"
    node = _make_clean_node("gate_persist", threshold=0.72)

    # Construct fake secret-like tokens dynamically so no bare literal lives in source.
    fake_sk = "sk" + "-proj-" + ("A" * 24)
    fake_ghp = "ghp" + "_" + ("B" * 36)
    node["note"] = f"leak1={fake_sk} leak2={fake_ghp}"

    outcomes = _sample_improving_outcomes()
    r1 = tune_node(
        node,
        outcomes,
        state_dir=state_dir,
        perturbation_evaluator=_sensitive_evaluator,
        promote=True,
    )
    assert r1["schema_version"] == "jev_tuning_receipt.v1"
    assert r1["node_id"] == "gate_persist"
    assert r1["model"] == HOSTED_JEV_MODEL_ID
    assert r1["version"] == 1
    assert r1["promoted"] is True
    assert r1["lint_ok"] is True
    assert r1["perturbation"]["sensitive"] is True
    assert r1["previous_hash"] != r1["tuned_hash"]
    assert r1["receipt_hash"] == canonical_digest(
        {k: v for k, v in r1.items() if k != "receipt_path" and k != "receipt_hash"}
    )

    receipt_path = Path(r1["receipt_path"])
    assert receipt_path.is_file()
    assert receipt_path.parent == state_dir.resolve()
    persisted_raw = receipt_path.read_text(encoding="utf-8")
    assert fake_sk not in persisted_raw
    assert fake_ghp not in persisted_raw

    # Second tune increments monotonic version
    r2 = tune_node(
        r1["tuned_snapshot"],
        outcomes,
        state_dir=state_dir,
        perturbation_evaluator=_sensitive_evaluator,
        promote=True,
    )
    assert r2["version"] == 2
    assert r2["previous_hash"] == r1["tuned_hash"]

    # Rollback restores N-1 snapshot
    rb = rollback_node("gate_persist", state_dir=state_dir)
    assert rb["ok"] is True
    assert rb["node_id"] == "gate_persist"
    assert rb["restored_hash"] == r2["previous_hash"]
    assert rb["restored_snapshot"]["questions"][0]["threshold"] == r2["previous_snapshot"]["questions"][0]["threshold"]

    # Missing node rollback fails closed
    missing = rollback_node("nonexistent_node", state_dir=state_dir)
    assert missing["ok"] is False
    assert "reason" in missing


def test_ensure_git_info_exclude_regular_repo_and_worktree(tmp_path: Path) -> None:
    # Regular repo with .git directory
    repo_dir = tmp_path / "repo"
    (repo_dir / ".git").mkdir(parents=True)
    changed_first = ensure_git_info_exclude(repo_dir)
    changed_second = ensure_git_info_exclude(repo_dir)
    assert changed_first is True
    assert changed_second is False
    exclude_file = repo_dir / ".git" / "info" / "exclude"
    assert exclude_file.is_file()
    text = exclude_file.read_text(encoding="utf-8")
    assert ".ops/jev_tuning/" in text
    assert text.count(".ops/jev_tuning/") == 1

    # Worktree with .git file pointing to gitdir
    gitdir = tmp_path / "actual_gitdir"
    gitdir.mkdir(parents=True)
    wt_dir = tmp_path / "worktree"
    wt_dir.mkdir(parents=True)
    (wt_dir / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    wt_changed = ensure_git_info_exclude(wt_dir)
    assert wt_changed is True
    wt_exclude = gitdir / "info" / "exclude"
    assert wt_exclude.is_file()
    assert ".ops/jev_tuning/" in wt_exclude.read_text(encoding="utf-8")


def test_architecture_hygiene_zero_smartscripts_hunter_and_lazy_cli_import() -> None:
    tuner_path = REPO_ROOT / "fractalpus" / "jev_cells" / "tuner.py"
    tuner_tree = ast.parse(tuner_path.read_text(encoding="utf-8"), filename=str(tuner_path))
    for node in ast.walk(tuner_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("fractalpus.smartscripts_hunter"), (
                    f"Forbidden import in tuner.py: {alias.name}"
                )
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("fractalpus.smartscripts_hunter"), (
                f"Forbidden from-import in tuner.py: {mod}"
            )

    cli_path = REPO_ROOT / "fractalpus" / "commands" / "jev_craft_cmd.py"
    cli_tree = ast.parse(cli_path.read_text(encoding="utf-8"), filename=str(cli_path))
    for stmt in cli_tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                assert "tuner" not in alias.name, (
                    f"Top-level tuner import forbidden in jev_craft_cmd.py: {alias.name}"
                )
        elif isinstance(stmt, ast.ImportFrom):
            mod = stmt.module or ""
            assert "jev_cells.tuner" not in mod and mod != "tuner", (
                f"Top-level tuner from-import forbidden in jev_craft_cmd.py: {mod}"
            )


def test_cli_jev_craft_tune_and_rollback_end_to_end(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    import fractalpus.commands as commands_pkg

    registry = commands_pkg.discover_commands()
    assert "jev-craft" in registry
    dispatch = registry["jev-craft"].dispatch
    assert dispatch is not None

    state_dir = tmp_path / "cli_tuning"
    pack_path = tmp_path / "pack.json"
    outcomes_path = tmp_path / "outcomes.json"
    perts_path = tmp_path / "perturbations.json"

    pack_path.write_text(json.dumps(_make_clean_node("cli_gate", threshold=0.72)), encoding="utf-8")
    outcomes_path.write_text(
        json.dumps(
            [
                {"node_id": "cli_gate", "case_id": "o1", "predicted_prob": 0.55, "actual_label": True, "prevented_failure": True},
                {"node_id": "cli_gate", "case_id": "o2", "predicted_prob": 0.85, "actual_label": True, "prevented_failure": False},
                {"node_id": "cli_gate", "case_id": "o3", "predicted_prob": 0.20, "actual_label": False, "prevented_failure": False},
            ]
        ),
        encoding="utf-8",
    )
    perts_path.write_text(
        json.dumps(
            [
                {"case_id": "p1", "variant": "PASS", "state": {"verdict": "PASS"}, "observed_behavior": "proceed"},
                {"case_id": "p2", "variant": "FAIL", "state": {"verdict": "FAIL"}, "observed_behavior": "block"},
                {"case_id": "p3", "variant": "CANNOT_TELL", "state": {"verdict": "CANNOT_TELL"}, "observed_behavior": "escalate"},
            ]
        ),
        encoding="utf-8",
    )

    rc_tune = dispatch(
        [
            "tune",
            "--pack",
            str(pack_path),
            "--outcomes",
            str(outcomes_path),
            "--perturbations",
            str(perts_path),
            "--node",
            "cli_node_override",
            "--state-dir",
            str(state_dir),
            "--json",
        ]
    )
    assert rc_tune == 0
    tune_out = json.loads(capsys.readouterr().out)
    assert tune_out["node_id"] == "cli_node_override"
    assert tune_out["version"] == 1
    assert tune_out["promoted"] is True
    assert tune_out["perturbation"]["sensitive"] is True
    assert Path(tune_out["receipt_path"]).is_file()

    rc_rb = dispatch(
        [
            "rollback",
            "--node",
            "cli_node_override",
            "--state-dir",
            str(state_dir),
            "--json",
        ]
    )
    assert rc_rb == 0
    rb_out = json.loads(capsys.readouterr().out)
    assert rb_out["ok"] is True
    assert rb_out["node_id"] == "cli_node_override"
    assert rb_out["restored_hash"] == tune_out["previous_hash"]

    rc_missing = dispatch(
        [
            "rollback",
            "--node",
            "does_not_exist",
            "--state-dir",
            str(state_dir),
            "--json",
        ]
    )
    assert rc_missing == 1
    missing_out = json.loads(capsys.readouterr().out)
    assert missing_out["ok"] is False
