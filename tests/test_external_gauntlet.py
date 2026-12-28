"""Behavioral tests for the 3-Arena External Gauntlet harness (SW09, #3342)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from benchmarks.gauntlet import (
    ARENA_IDS,
    COHORT_BASELINE,
    COHORT_TREATMENT,
    GAUNTLET_RECEIPT_SCHEMA,
    PROVENANCE_LOCAL_FIXTURE,
    BlindGrade,
    BlindSubmission,
    BlindTokenVault,
    LeakageError,
    assert_no_leakage,
    grade_blind_batch,
    read_receipt_jsonl,
    resolve_live_model,
    run_gauntlet,
    run_polyglot_arena,
    run_repo_transfer_arena,
    run_visual_actuation_arena,
    unblind_grades,
    verify_receipt_chain,
)


def test_full_gauntlet_emits_verified_jsonl_and_paired_cohorts(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "gauntlet_receipts.jsonl"
    report = run_gauntlet(seed=17, mode="local", output_jsonl=jsonl_path)

    assert report["schema_version"] == GAUNTLET_RECEIPT_SCHEMA
    assert report["live_verified"] is False
    assert report["chain_verified"] is True
    assert report["receipt_count"] > 0
    assert jsonl_path.exists()

    rows = read_receipt_jsonl(jsonl_path)
    assert len(rows) == report["receipt_count"]
    ok, err = verify_receipt_chain(rows)
    assert ok, err

    arenas_seen = {row["arena_id"] for row in rows}
    assert arenas_seen == set(ARENA_IDS)
    for row in rows:
        assert row["schema_version"] == GAUNTLET_RECEIPT_SCHEMA
        assert row["blind_id"].startswith("bld_")
        assert row["provenance"] == PROVENANCE_LOCAL_FIXTURE
        assert row["live_verified"] is False

    summary = report["summary"]
    assert set(ARENA_IDS).issubset(summary["arenas"].keys())
    overall = summary["overall"]
    for metric in ("quality", "latency_s", "cost_usd", "success_rate", "pass_at_1"):
        assert metric in overall[COHORT_BASELINE]
        assert metric in overall[COHORT_TREATMENT]
        assert metric in overall["delta"]
    assert overall[COHORT_TREATMENT]["quality"] > overall[COHORT_BASELINE]["quality"]
    assert overall[COHORT_TREATMENT]["success_rate"] > overall[COHORT_BASELINE]["success_rate"]


def test_blind_vault_blocks_cohort_and_ground_truth_leakage() -> None:
    vault = BlindTokenVault(seed=9)

    for bad_key in ("cohort", "arm", "is_treatment", "ground_truth", "expected", "reference_patch"):
        with pytest.raises(LeakageError):
            vault.issue(
                arena_id="polyglot_coding",
                task_id="t1",
                cohort=COHORT_BASELINE,
                payload={"nested": {bad_key: "secret"}},
            )

    with pytest.raises(LeakageError):
        assert_no_leakage([{"ok": True}, {"ground_truth_bbox": [0, 0, 10, 10]}])


def test_blind_batch_shuffles_and_unblinds_after_grading() -> None:
    vault = BlindTokenVault(seed=123)
    subs: list[BlindSubmission] = []
    for idx in range(6):
        cohort = COHORT_BASELINE if idx % 2 == 0 else COHORT_TREATMENT
        subs.append(
            vault.issue(
                arena_id="visual_actuation",
                task_id=f"task_{idx // 2}",
                cohort=cohort,
                payload={"score_signal": idx},
            )
        )

    observed_order: list[str] = []

    def _grader(sub: BlindSubmission) -> BlindGrade:
        observed_order.append(sub.blind_id)
        val = float(sub.payload["score_signal"]) / 5.0
        return BlindGrade(blind_id=sub.blind_id, quality=val, passed=val >= 0.5)

    grades = grade_blind_batch(subs, _grader, shuffle_seed=99)
    assert len(grades) == len(subs)
    assert observed_order != [s.blind_id for s in subs]

    unblinded = unblind_grades(vault, grades)
    assert len(unblinded) == len(subs)
    assert unblinded[("visual_actuation", "task_0", COHORT_BASELINE)].quality == 0.0
    assert unblinded[("visual_actuation", "task_0", COHORT_TREATMENT)].quality == pytest.approx(0.2)


def test_receipt_chain_detects_tampering_and_honesty_violations(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "receipts.jsonl"
    run_gauntlet(arenas=("repo_transfer",), seed=5, mode="local", output_jsonl=jsonl_path)
    rows = read_receipt_jsonl(jsonl_path)
    assert verify_receipt_chain(rows)[0] is True

    tampered = [dict(r) for r in rows]
    tampered[0]["quality"] = 0.999999
    ok, err = verify_receipt_chain(tampered)
    assert ok is False
    assert err is not None and "receipt_sha256" in err

    broken_link = [dict(r) for r in rows]
    broken_link[1]["prev_sha256"] = "f" * 64
    ok2, err2 = verify_receipt_chain(broken_link)
    assert ok2 is False
    assert err2 is not None and "prev_sha256" in err2

    dishonest = [dict(r) for r in rows]
    dishonest[0]["live_verified"] = True
    from benchmarks.gauntlet.contracts import compute_receipt_sha256

    dishonest[0]["receipt_sha256"] = compute_receipt_sha256(
        dishonest[0], dishonest[0]["prev_sha256"]
    )
    ok3, err3 = verify_receipt_chain(dishonest)
    assert ok3 is False
    assert err3 is not None and "honesty" in err3


def test_polyglot_arena_runs_real_preflight_and_postflight(tmp_path: Path) -> None:
    results = run_polyglot_arena(seed=21, mode="local", workspace_root=tmp_path)
    by_cohort = {r.cohort: r for r in results}

    base = by_cohort[COHORT_BASELINE]
    treat = by_cohort[COHORT_TREATMENT]
    assert base.metadata["preflight_exit_code"] != 0
    assert base.passed is False
    assert base.failure_trace is not None

    assert treat.metadata["preflight_exit_code"] != 0
    assert treat.metadata["postflight_exit_code"] == 0
    assert treat.passed is True
    assert treat.metrics.intervention_credit == 1.0


def test_visual_actuation_arena_grounds_targets_blindly() -> None:
    results = run_visual_actuation_arena(seed=31, mode="local", max_tasks=4)
    base_items = [r for r in results if r.cohort == COHORT_BASELINE]
    treat_items = [r for r in results if r.cohort == COHORT_TREATMENT]
    assert len(base_items) == 4
    assert len(treat_items) == 4

    treat_quality = sum(r.metrics.quality for r in treat_items) / len(treat_items)
    base_quality = sum(r.metrics.quality for r in base_items) / len(base_items)
    assert treat_quality > base_quality


def test_repo_transfer_arena_verifies_integrity_and_rejects_tamper(tmp_path: Path) -> None:
    results = run_repo_transfer_arena(seed=42, num_tasks=4, mode="local", workspace_root=tmp_path)
    base_items = [r for r in results if r.cohort == COHORT_BASELINE]
    treat_items = [r for r in results if r.cohort == COHORT_TREATMENT]

    assert all(r.metadata["tamper_rejected"] is True for r in results)
    assert all(r.passed is False for r in base_items)
    assert all(r.passed is True for r in treat_items)
    assert sum(r.metrics.cost_usd for r in treat_items) < sum(r.metrics.cost_usd for r in base_items)


def test_live_mode_resolves_config_model_and_never_fakes_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    slug = resolve_live_model("l2")
    assert isinstance(slug, str) and len(slug) > 0

    report = run_gauntlet(seed=7, mode="live")
    assert report["live_verified"] is False
    treat = report["summary"]["overall"][COHORT_TREATMENT]
    assert treat["success_rate"] == 0.0


def test_cli_runs_and_verifies_jsonl(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "cli_out.jsonl"
    json_path = tmp_path / "cli_summary.json"
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchmarks.gauntlet.runner",
            "--seed",
            "11",
            "--mode",
            "local",
            "--output-jsonl",
            str(jsonl_path),
            "--output-json",
            str(json_path),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert jsonl_path.exists()
    assert json_path.exists()

    verify_ok = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchmarks.gauntlet.runner",
            "--verify-jsonl",
            str(jsonl_path),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert verify_ok.returncode == 0, verify_ok.stderr
    assert json.loads(verify_ok.stdout)["verified"] is True

    # Tamper one byte in the JSONL file and verify CLI exits non-zero.
    lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    obj = json.loads(lines[0])
    obj["quality"] = 0.123456
    lines[0] = json.dumps(obj)
    jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    verify_bad = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchmarks.gauntlet.runner",
            "--verify-jsonl",
            str(jsonl_path),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert verify_bad.returncode == 1
    assert json.loads(verify_bad.stdout)["verified"] is False
