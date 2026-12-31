"""Adversarial fail-closed pytest suite for the 60-minute RSI compounding proof."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.crucibles.rsi_60m_compounding_proof import (
    evaluate_existing_proof,
    run_live_proof_crucible,
)
from fractalpus.rsi.cli import EXIT_BAD_ARGS, EXIT_FAILURE, EXIT_OK, main
from fractalpus.rsi.proof_receipt import (
    compute_proof_receipt_sha256,
    evaluate_proof_bundle,
    persist_proof_receipt,
    render_proof_receipt_markdown,
    verify_proof_receipt_digest,
)


def _make_valid_scar(idx: int) -> dict[str, Any]:
    return {
        "evidence_id": f"ev-real-{idx}",
        "normalized_root_cause": f"root_cause_distinct_{idx}",
        "status": "resolved",
        "source": "live_incident",
        "synthetic": False,
        "injected": False,
        "resurrected_from_expired": False,
        "rejected_only": False,
        "graveyard_only": False,
        "pre_fix_baseline": {
            "passed": False,
            "command": f"pytest tests/test_scar_{idx}.py",
            "receipt_id": f"rcpt-pre-{idx}",
        },
        "disjoint_fix_pr": {
            "pr_number": 100 + idx,
            "pr_url": f"https://github.com/josh-p-dev/Fractalpus/pull/{100 + idx}",
            "commit_sha": f"{idx:040x}",
            "files": [f"fractalpus/mod_{idx}.py"],
            "permanent_gate_added": True,
            "permanent_gate_files": [f"tests/test_gate_{idx}.py"],
            "gate_test": f"tests/test_gate_{idx}.py::test_gate_{idx}",
        },
        "ci_green": True,
        "post_fix_replay": {
            "passed": True,
            "command": f"pytest tests/test_scar_{idx}.py",
            "receipt_id": f"rcpt-post-{idx}",
        },
        "independent_regression_check": {
            "passed": True,
            "command": "pytest tests/test_regression.py",
        },
    }


def _make_valid_bundle() -> dict[str, Any]:
    run_id = "rsi-proof-valid-001"
    return {
        "run_id": run_id,
        "elapsed_seconds": 3600.0,
        "interruptions": [],
        "restarts": [],
        "undisclosed_restarts": False,
        "heartbeats": [
            {"run_id": run_id, "monotonic_s": 100.0, "elapsed_s": 0.0},
            {"run_id": run_id, "monotonic_s": 1900.0, "elapsed_s": 1800.0},
            {"run_id": run_id, "monotonic_s": 3700.0, "elapsed_s": 3600.0},
        ],
        "previously_consumed_evidence_ids": [],
        "scars": [_make_valid_scar(1), _make_valid_scar(2), _make_valid_scar(3)],
        "live_activation": {
            "release_tag": "v2026.12.31-rsi",
            "target_generation": "gen-42",
            "generation_digest": "sha256:newdigest42",
            "prior_generation_digest": "sha256:olddigest41",
            "serving_pid": 4242,
            "upgrader_pid": 9999,
            "caller_role": "server",
            "generation_state": "active",
            "reload_required": False,
            "loaded_generation": "gen-42",
            "loaded_generation_digest": "sha256:newdigest42",
            "live_contract_canaries": {"ok": True, "elapsed_ms": 1250.0},
            "win32_popup_canary": {"ok": True, "popup_count": 0},
        },
        "paired_delta": {
            "before": {
                "latency_ms": 420.0,
                "token_cost": 1200.0,
                "denominator_version": "denom.v1",
                "capability_effectiveness": {
                    "counts": {"invoked": 10, "effective": 7},
                    "per_skill": {
                        "skill_a": {"invoked": 6, "effective": 4},
                        "skill_b": {"invoked": 4, "effective": 3},
                    },
                },
            },
            "after": {
                "latency_ms": 380.0,
                "token_cost": 1100.0,
                "denominator_version": "denom.v1",
                "capability_effectiveness": {
                    "counts": {"invoked": 10, "effective": 9},
                    "per_skill": {
                        "skill_a": {"invoked": 6, "effective": 5},
                        "skill_b": {"invoked": 4, "effective": 4},
                    },
                },
            },
        },
    }


# ---------------------------------------------------------------------------
# 1. Valid 5-rung bundle, digest verification, tampering, persistence, markdown
# ---------------------------------------------------------------------------


def test_valid_5_rung_bundle_proven_and_persist(tmp_path: Path) -> None:
    bundle = _make_valid_bundle()
    receipt = evaluate_proof_bundle(bundle)

    assert receipt["verdict"] == "PROVEN"
    assert receipt["missing_rungs"] == []
    assert receipt["failed_checks"] == []
    assert receipt["receipt_sha256"] == compute_proof_receipt_sha256(receipt)
    assert verify_proof_receipt_digest(receipt) is True

    tampered = copy.deepcopy(receipt)
    tampered["verdict"] = "INCOMPLETE"
    assert verify_proof_receipt_digest(tampered) is False

    md = render_proof_receipt_markdown(receipt)
    assert "PROVEN" in md
    assert receipt["receipt_sha256"] in md

    paths = persist_proof_receipt(tmp_path, receipt)
    json_path = tmp_path / ".ops" / "rsi" / "proof_receipt.json"
    md_path = tmp_path / ".ops" / "rsi" / "proof_receipt.md"
    assert json_path.is_file()
    assert md_path.is_file()
    assert Path(paths["json_path"]).resolve() == json_path.resolve()
    assert Path(paths["md_path"]).resolve() == md_path.resolve()

    loaded = json.loads(json_path.read_text(encoding="utf-8"))
    assert verify_proof_receipt_digest(loaded) is True
    assert loaded["verdict"] == "PROVEN"


# ---------------------------------------------------------------------------
# 2. Condition 1: Continuous execution failures
# ---------------------------------------------------------------------------


def test_condition_1_elapsed_under_3600_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["elapsed_seconds"] = 3599.0
    # Default is immediate on-demand (required_window_seconds=0.0).
    immediate_receipt = evaluate_proof_bundle(bundle)
    assert immediate_receipt["verdict"] == "PROVEN"
    # Explicit window still fails closed when elapsed < required_window_seconds.
    receipt = evaluate_proof_bundle(bundle, required_window_seconds=3600.0)
    assert receipt["verdict"] == "INCOMPLETE"
    assert receipt["verdict"] != "PROVEN"


def test_condition_1_missing_heartbeats_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["heartbeats"] = []
    receipt = evaluate_proof_bundle(bundle, required_window_seconds=3600.0)
    assert receipt["verdict"] != "PROVEN"


def test_condition_1_non_monotonic_heartbeats_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["heartbeats"] = [
        {"run_id": bundle["run_id"], "monotonic_s": 500.0},
        {"run_id": bundle["run_id"], "monotonic_s": 400.0},
        {"run_id": bundle["run_id"], "monotonic_s": 4100.0},
    ]
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] != "PROVEN"


def test_condition_1_mismatched_heartbeat_run_id_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["heartbeats"][1]["run_id"] = "other-run-id"
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] == "FAILED"


def test_condition_1_omitted_interruptions_and_restarts_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle.pop("interruptions", None)
    bundle.pop("restarts", None)
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] != "PROVEN"


def test_condition_1_undisclosed_restarts_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["undisclosed_restarts"] = True
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] == "FAILED"


# ---------------------------------------------------------------------------
# 3. Condition 2: Distinct real scars failures
# ---------------------------------------------------------------------------


def test_condition_2_fewer_than_3_scars_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["scars"] = [_make_valid_scar(1), _make_valid_scar(2)]
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] != "PROVEN"


def test_condition_2_duplicate_evidence_id_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["scars"][2]["evidence_id"] = bundle["scars"][0]["evidence_id"]
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] != "PROVEN"


def test_condition_2_previously_consumed_evidence_id_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["previously_consumed_evidence_ids"] = [bundle["scars"][0]["evidence_id"]]
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] != "PROVEN"


def test_condition_2_duplicate_normalized_root_cause_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["scars"][1]["normalized_root_cause"] = bundle["scars"][0]["normalized_root_cause"]
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] != "PROVEN"


@pytest.mark.parametrize(
    "mutation",
    [
        {"resurrected_from_expired": True},
        {"source": "expired_resurrection"},
        {"synthetic": True},
        {"injected": True},
        {"rejected_only": True},
        {"graveyard_only": True},
        {"status": "rejected"},
    ],
)
def test_condition_2_zero_credit_disallowed_scars_refuse_proven(
    mutation: dict[str, Any],
) -> None:
    bundle = _make_valid_bundle()
    bundle["scars"][2].update(mutation)
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] == "FAILED"


# ---------------------------------------------------------------------------
# 4. Condition 3: Causal receipts failures
# ---------------------------------------------------------------------------


def test_condition_3_missing_pre_fix_failing_baseline_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["scars"][0]["pre_fix_baseline"]["passed"] = True
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] != "PROVEN"


def test_condition_3_missing_post_fix_passing_replay_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["scars"][1]["post_fix_replay"]["passed"] = False
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] != "PROVEN"


def test_condition_3_missing_permanent_gate_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["scars"][2]["disjoint_fix_pr"]["permanent_gate_added"] = False
    bundle["scars"][2]["disjoint_fix_pr"]["permanent_gate_files"] = []
    bundle["scars"][2]["disjoint_fix_pr"]["gate_test"] = ""
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] != "PROVEN"


def test_condition_3_ci_not_green_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["scars"][0]["ci_green"] = False
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] != "PROVEN"


def test_condition_3_independent_regression_check_failed_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["scars"][0]["independent_regression_check"]["passed"] = False
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] != "PROVEN"


# ---------------------------------------------------------------------------
# 5. Condition 4: Verified live activation failures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mutation",
    [
        {"caller_role": "upgrader"},
        {"serving_pid": 9999, "upgrader_pid": 9999},
        {"serving_pid": None},
    ],
)
def test_condition_4_upgrader_only_or_missing_pid_fails(
    mutation: dict[str, Any],
) -> None:
    bundle = _make_valid_bundle()
    bundle["live_activation"].update(mutation)
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] == "FAILED"


@pytest.mark.parametrize(
    "mutation",
    [
        {"reload_required": True},
        {"generation_state": "pending"},
        {"generation_digest": "sha256:olddigest41", "loaded_generation_digest": "sha256:olddigest41"},
    ],
)
def test_condition_4_pending_or_unchanged_generation_refuses_proven(
    mutation: dict[str, Any],
) -> None:
    bundle = _make_valid_bundle()
    bundle["live_activation"].update(mutation)
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] != "PROVEN"


@pytest.mark.parametrize(
    "canary_mutation",
    [
        {"ok": False, "elapsed_ms": 1000.0},
        {"ok": True, "elapsed_ms": 5000.1},
    ],
)
def test_condition_4_tier1_canary_failure_refuses_proven(
    canary_mutation: dict[str, Any],
) -> None:
    bundle = _make_valid_bundle()
    bundle["live_activation"]["live_contract_canaries"] = canary_mutation
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] != "PROVEN"


@pytest.mark.parametrize(
    "popup_mutation",
    [
        {"ok": False, "popup_count": 0},
        {"ok": True, "popup_count": 1},
    ],
)
def test_condition_4_tier2_win32_popup_canary_failure_refuses_proven(
    popup_mutation: dict[str, Any],
) -> None:
    bundle = _make_valid_bundle()
    bundle["live_activation"]["win32_popup_canary"] = popup_mutation
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] != "PROVEN"


# ---------------------------------------------------------------------------
# 6. Condition 5: Paired delta failures
# ---------------------------------------------------------------------------


def test_condition_5_denominator_mismatch_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["paired_delta"]["after"]["denominator_version"] = "denom.v2"
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] == "FAILED"


def test_condition_5_anonymous_stub_mismatch_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["paired_delta"]["after"]["capability_effectiveness"]["per_skill"]["skill_b"]["invoked"] = 2
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] == "FAILED"


def test_condition_5_over_100_percent_effectiveness_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["paired_delta"]["after"]["capability_effectiveness"]["counts"]["effective"] = 11
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] == "FAILED"


def test_condition_5_effectiveness_regression_refuses_proven() -> None:
    bundle = _make_valid_bundle()
    bundle["paired_delta"]["after"]["capability_effectiveness"]["counts"]["effective"] = 5
    receipt = evaluate_proof_bundle(bundle)
    assert receipt["verdict"] == "FAILED"


# ---------------------------------------------------------------------------
# 7. Crucible orchestrator: run_live_proof_crucible & evaluate_existing_proof
# ---------------------------------------------------------------------------


def test_run_live_proof_crucible_records_heartbeats_and_fails_closed(
    tmp_path: Path,
) -> None:
    clock = {"now": 1000.0}

    def fake_monotonic() -> float:
        return clock["now"]

    def fake_sleep(seconds: float) -> None:
        clock["now"] += max(float(seconds), 1.0)

    receipt = run_live_proof_crucible(
        tmp_path,
        window_minutes=1.0,
        heartbeat_interval_s=20.0,
        sleep_fn=fake_sleep,
        monotonic_fn=fake_monotonic,
        run_tier1_fn=lambda _root: {"ok": True, "elapsed_ms": 100.0},
        run_tier2_fn=lambda _root: {"ok": True, "popup_count": 0},
        write_receipts=True,
    )

    hb_path = tmp_path / ".ops" / "rsi" / "proof_heartbeats.jsonl"
    state_path = tmp_path / ".ops" / "rsi" / "proof_run_state.json"
    receipt_json = tmp_path / ".ops" / "rsi" / "proof_receipt.json"
    receipt_md = tmp_path / ".ops" / "rsi" / "proof_receipt.md"

    assert hb_path.is_file()
    hb_lines = [line for line in hb_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(hb_lines) >= 2
    assert state_path.is_file()
    assert receipt_json.is_file()
    assert receipt_md.is_file()
    assert verify_proof_receipt_digest(receipt) is True
    # Without 3 real scars + live activation, must fail closed (never PROVEN).
    assert receipt["verdict"] != "PROVEN"


def test_evaluate_existing_proof_with_evidence_file(tmp_path: Path) -> None:
    evidence_path = tmp_path / "valid_evidence.json"
    evidence_path.write_text(json.dumps(_make_valid_bundle()), encoding="utf-8")

    receipt = evaluate_existing_proof(
        tmp_path,
        evidence_path=evidence_path,
        write_receipts=True,
    )
    assert receipt["verdict"] == "PROVEN"
    assert verify_proof_receipt_digest(receipt) is True
    assert (tmp_path / ".ops" / "rsi" / "proof_receipt.json").is_file()
    assert (tmp_path / ".ops" / "rsi" / "proof_receipt.md").is_file()


# ---------------------------------------------------------------------------
# 8. CLI tests
# ---------------------------------------------------------------------------


def test_cli_proof_evaluate_only_valid_returns_exit_ok(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    valid_json = tmp_path / "valid.json"
    valid_json.write_text(json.dumps(_make_valid_bundle()), encoding="utf-8")

    rc = main(
        [
            "proof",
            "--evaluate-only",
            "--evidence-file",
            str(valid_json),
            "--repo-root",
            str(tmp_path),
            "--json",
        ]
    )
    assert rc == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["verdict"] == "PROVEN"
    assert payload["digest_valid"] is True


def test_cli_proof_evaluate_only_incomplete_returns_exit_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    incomplete = _make_valid_bundle()
    incomplete["elapsed_seconds"] = 120.0
    incomplete_json = tmp_path / "incomplete.json"
    incomplete_json.write_text(json.dumps(incomplete), encoding="utf-8")

    rc = main(
        [
            "proof",
            "--evaluate-only",
            "--window-minutes",
            "60",
            "--evidence-file",
            str(incomplete_json),
            "--repo-root",
            str(tmp_path),
            "--json",
        ]
    )
    assert rc == EXIT_FAILURE
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["verdict"] != "PROVEN"


def test_cli_proof_mutually_exclusive_flags_returns_bad_args(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = main(["proof", "--evaluate-only", "--run-live", "--json"])
    assert rc == EXIT_BAD_ARGS
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False


def test_cli_organs_reports_proof_receipt_ready(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = main(["organs", "--repo-root", str(tmp_path), "--json"])
    assert rc == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    organs = payload.get("organs")
    if isinstance(organs, dict):
        assert organs["proof_receipt"]["status"] == "ready"
    else:
        matched = [item for item in (organs or []) if isinstance(item, dict) and item.get("name") == "proof_receipt"]
        assert matched and matched[0]["status"] == "ready"
