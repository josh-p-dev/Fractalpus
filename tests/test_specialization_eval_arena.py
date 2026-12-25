"""Unit and CLI tests for Pillar 3 specialization eval arena hardening (P3A-01..P3A-12)."""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import specialization_eval_arena as arena  # noqa: E402

PACK_PATH = REPO_ROOT / "benchmarks" / "specialization_holdout_pack.json"
ARENA_SCRIPT = SCRIPTS_DIR / "specialization_eval_arena.py"

ALL_ARMS = (
    "specialist",
    "generalist_matched_budget",
    "wrong_role_control",
    "prompt_ablation_control",
    "stale_specialization_control",
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _compute_pack_sha256(pack: dict) -> str:
    payload = json.dumps(
        {"families": pack["families"], "tasks": pack["tasks"]},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _build_synthetic_pack(tmp_path: Path, tasks_per_family: int = 8) -> tuple[Path, dict]:
    families = ["fam_alpha", "fam_beta", "fam_gamma"]
    tasks: list[dict] = []
    for fam in families:
        for idx in range(tasks_per_family):
            prompt = f"Synthetic task prompt for {fam} item {idx}"
            tasks.append(
                {
                    "task_id": f"{fam}_{idx:02d}",
                    "family": fam,
                    "difficulty": "medium",
                    "expected_role": f"{fam}_specialist",
                    "prompt_or_ast": prompt,
                    "witness_solution": f"solution_{fam}_{idx}",
                    "metadata": {
                        "program_sha256": _sha256_text(prompt),
                        "contamination_canary": f"CANARY-{fam.upper()}-{idx:03d}",
                    },
                }
            )
    pack = {
        "schema_version": "1.0.0",
        "pack_id": "synthetic_eval_pack_24",
        "honesty_tag": "offline_synthetic",
        "families": families,
        "tasks": tasks,
    }
    pack["pack_sha256"] = _compute_pack_sha256(pack)
    path = tmp_path / "synthetic_pack_24.json"
    path.write_text(json.dumps(pack, indent=2), encoding="utf-8")
    return path, pack


def _trial_dicts(
    pack: dict,
    *,
    specialist_passes: int | None = None,
    generalist_passes: int | None = None,
) -> list[dict]:
    tasks = pack["tasks"]
    n = len(tasks)
    spec_k = n if specialist_passes is None else specialist_passes
    gen_k = 0 if generalist_passes is None else generalist_passes
    rows: list[dict] = []
    for idx, task in enumerate(tasks):
        for arm in ALL_ARMS:
            if arm == "specialist":
                passed = idx < spec_k
            elif arm == "generalist_matched_budget":
                passed = idx < gen_k
            else:
                passed = False
            rows.append(
                {
                    "task_id": task["task_id"],
                    "family": task["family"],
                    "arm": arm,
                    "passed": passed,
                    "input_tokens": 500,
                    "output_tokens": 500,
                    "total_tokens": 1000,
                    "cost_usd": 0.01,
                }
            )
    return rows


def _make_trial_records(pack: dict, **kwargs) -> list[arena.TrialRecord]:
    return [arena.TrialRecord(**row) for row in _trial_dicts(pack, **kwargs)]


def _external_votes() -> list[dict]:
    return [
        {"model": "gemini-verifier", "verdict": "APPROVE"},
        {"model": "gpt-verifier", "verdict": "APPROVE"},
    ]


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(ARENA_SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


# ---------------------------------------------------------------------------
# P3A-01: CLI --mode evaluate fail-closed + --self-test honesty tier
# ---------------------------------------------------------------------------


def test_p3a_01_cli_evaluate_fails_without_required_inputs(tmp_path: Path):
    trials_path = tmp_path / "trials.json"
    votes_path = tmp_path / "votes.json"
    pack = arena.load_holdout_pack(PACK_PATH)
    trials_path.write_text(json.dumps(_trial_dicts(pack)), encoding="utf-8")
    votes_path.write_text(json.dumps({"external": True, "votes": _external_votes()}), encoding="utf-8")

    # Missing both
    res_none = _run_cli("--pack", str(PACK_PATH), "--mode", "evaluate")
    assert res_none.returncode == 1

    # Missing votes
    res_no_votes = _run_cli("--pack", str(PACK_PATH), "--mode", "evaluate", "--trials", str(trials_path))
    assert res_no_votes.returncode == 1

    # Missing trials
    res_no_trials = _run_cli("--pack", str(PACK_PATH), "--mode", "evaluate", "--votes", str(votes_path))
    assert res_no_trials.returncode == 1

    # Non-existent files
    res_missing = _run_cli(
        "--pack",
        str(PACK_PATH),
        "--mode",
        "evaluate",
        "--trials",
        str(tmp_path / "does_not_exist_trials.json"),
        "--votes",
        str(tmp_path / "does_not_exist_votes.json"),
    )
    assert res_missing.returncode == 1

    # Empty / malformed JSON
    empty_path = tmp_path / "empty.json"
    empty_path.write_text("", encoding="utf-8")
    bad_json_path = tmp_path / "bad.json"
    bad_json_path.write_text("{not valid json", encoding="utf-8")
    assert (
        _run_cli(
            "--pack",
            str(PACK_PATH),
            "--mode",
            "evaluate",
            "--trials",
            str(empty_path),
            "--votes",
            str(votes_path),
        ).returncode
        == 1
    )
    assert (
        _run_cli(
            "--pack",
            str(PACK_PATH),
            "--mode",
            "evaluate",
            "--trials",
            str(trials_path),
            "--votes",
            str(bad_json_path),
        ).returncode
        == 1
    )


@pytest.mark.parametrize(
    "wrapper",
    [
        {"honesty_tier": "offline_contract_only"},
        {"source": "synthetic_fixture"},
        {"synthetic": True},
    ],
)
def test_p3a_01_cli_evaluate_rejects_synthetic_markers(tmp_path: Path, wrapper: dict):
    pack_path, pack = _build_synthetic_pack(tmp_path)
    trials_payload = dict(wrapper, trials=_trial_dicts(pack, specialist_passes=20, generalist_passes=4))
    trials_path = tmp_path / "trials.json"
    votes_path = tmp_path / "votes.json"
    trials_path.write_text(json.dumps(trials_payload), encoding="utf-8")
    votes_path.write_text(json.dumps({"external": True, "votes": _external_votes()}), encoding="utf-8")

    res = _run_cli(
        "--pack",
        str(pack_path),
        "--mode",
        "evaluate",
        "--trials",
        str(trials_path),
        "--votes",
        str(votes_path),
    )
    assert res.returncode == 1


def test_p3a_01_cli_evaluate_rejects_non_external_votes_wrapper(tmp_path: Path):
    pack_path, pack = _build_synthetic_pack(tmp_path)
    trials_path = tmp_path / "trials.json"
    votes_path = tmp_path / "votes.json"
    trials_path.write_text(
        json.dumps(_trial_dicts(pack, specialist_passes=20, generalist_passes=4)),
        encoding="utf-8",
    )
    votes_path.write_text(
        json.dumps({"external": False, "votes": _external_votes()}),
        encoding="utf-8",
    )

    res = _run_cli(
        "--pack",
        str(pack_path),
        "--mode",
        "evaluate",
        "--trials",
        str(trials_path),
        "--votes",
        str(votes_path),
    )
    assert res.returncode == 1


def test_p3a_01_cli_evaluate_end_to_end_pass_active(tmp_path: Path):
    pack_path, pack = _build_synthetic_pack(tmp_path, tasks_per_family=8)
    trials_path = tmp_path / "trials.json"
    votes_path = tmp_path / "votes.json"
    receipt_path = tmp_path / "external_receipt.json"
    # 20/24 = 0.8333 (<0.95, wilson_lb < 0.90 -> ACTIVE) vs 4/24 = 0.1667 (diff_ci_lower > 0)
    trials_path.write_text(
        json.dumps(_trial_dicts(pack, specialist_passes=20, generalist_passes=4)),
        encoding="utf-8",
    )
    votes_path.write_text(
        json.dumps({"external": True, "votes": _external_votes()}),
        encoding="utf-8",
    )
    receipt_path.write_text(
        json.dumps(
            {
                "receipt_sha256": "a" * 64,
                "call_id": "eval_call_20261224_001",
                "verified_utc": "2026-12-24T17:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    res = _run_cli(
        "--pack",
        str(pack_path),
        "--mode",
        "evaluate",
        "--trials",
        str(trials_path),
        "--votes",
        str(votes_path),
        "--external-receipt",
        str(receipt_path),
    )
    assert res.returncode == 0, res.stderr
    receipt = json.loads(res.stdout)
    assert receipt["suite_status"] == "ACTIVE"
    assert receipt["verifier_votes_external"] is True
    assert receipt["oracle_isolated"] is False
    assert receipt["diff_ci_lower"] > 0.0
    assert receipt["specialist_beats_generalist"] is True


def test_p3a_01_cli_self_test_honesty_tier_and_stratified_deltas():
    res = _run_cli("--pack", str(PACK_PATH), "--self-test")
    assert res.returncode == 0, res.stderr
    receipt = json.loads(res.stdout)
    assert receipt["honesty_tier"] == "offline_contract_only"
    assert receipt["verifier_votes_external"] is False
    for fam, fam_data in receipt["families"].items():
        assert fam_data["specialist_minus_generalist_delta"] > 0.0, (
            f"Expected positive delta for family {fam}, got {fam_data}"
        )


# ---------------------------------------------------------------------------
# P3A-02: Verifier quorum hardening & provider prefix canonicalization
# ---------------------------------------------------------------------------


def test_p3a_02_reject_and_fail_verdicts_fail_quorum():
    votes = [
        {"model": "gemini-pro", "verdict": "reject"},
        {"model": "gpt-4o", "verdict": "fail"},
    ]
    res = arena.verify_verifier_quorum(votes)
    assert res["ok"] is False
    assert res["approving_vote_count"] == 0
    assert res["rejected_or_invalid_count"] == 2


def test_p3a_02_provider_prefix_spoofing_rejected():
    assert arena.model_family("google/gemini-2.5") == "gemini"
    assert arena.model_family("gemini-pro") == "gemini"

    spoofed = [
        {"model": "google/gemini-2.5", "verdict": "APPROVE"},
        {"model": "gemini-pro", "verdict": "PASS"},
    ]
    res = arena.verify_verifier_quorum(spoofed)
    assert res["ok"] is False
    assert res["approving_families"] == ["gemini"]


def test_p3a_02_invalid_entries_and_mixed_votes():
    invalid_only = [
        {"model": "", "verdict": "APPROVE"},
        {"model": 123, "verdict": "APPROVE"},
        {"model": "gpt-4o", "verdict": ""},
        {"model": "gemini-pro", "verdict": None},
        "not-a-dict",
    ]
    res_bad = arena.verify_verifier_quorum(invalid_only)
    assert res_bad["ok"] is False
    assert res_bad["approving_vote_count"] == 0
    assert res_bad["rejected_or_invalid_count"] == len(invalid_only)

    mixed = [
        {"model": "gemini-pro", "verdict": "REJECT"},
        {"model": "google/gemini-2.5", "verdict": "APPROVE"},
        {"model": "openai/gpt-4o", "verdict": "pass"},
        {"model": None, "verdict": "APPROVE"},
    ]
    res_mixed = arena.verify_verifier_quorum(mixed)
    assert res_mixed["ok"] is True
    assert res_mixed["external"] is False
    assert set(res_mixed["approving_families"]) == {"gemini", "gpt"}

    res_ext = arena.verify_verifier_quorum(mixed, external=True)
    assert res_ext["ok"] is True
    assert res_ext["external"] is True


# ---------------------------------------------------------------------------
# P3A-06: TrialRecord strict validation
# ---------------------------------------------------------------------------


def test_p3a_06_trial_record_total_tokens_mismatch():
    with pytest.raises(ValueError):
        arena.TrialRecord("x", "specialist", "f", True, 9000, 9000, 1000)


def test_p3a_06_trial_record_strict_types_and_bounds():
    # Valid with total_tokens=None auto-computed
    rec = arena.TrialRecord("t1", "specialist", "f1", True, 120, 80, None, 0.05)
    assert rec.total_tokens == 200

    # Bools for tokens / cost
    for kwargs in (
        dict(task_id="t1", arm="specialist", family="f1", passed=True, input_tokens=True, output_tokens=0, total_tokens=1, cost_usd=0.0),
        dict(task_id="t1", arm="specialist", family="f1", passed=True, input_tokens=0, output_tokens=False, total_tokens=0, cost_usd=0.0),
        dict(task_id="t1", arm="specialist", family="f1", passed=True, input_tokens=0, output_tokens=0, total_tokens=True, cost_usd=0.0),
        dict(task_id="t1", arm="specialist", family="f1", passed=True, input_tokens=0, output_tokens=0, total_tokens=0, cost_usd=True),
    ):
        with pytest.raises(ValueError):
            arena.TrialRecord(**kwargs)

    # Non-bool passed
    for bad_passed in (1, 0, "yes", None):
        with pytest.raises(ValueError):
            arena.TrialRecord("t1", "specialist", "f1", bad_passed, 10, 10, 20, 0.0)  # type: ignore[arg-type]

    # NaN / inf / negative cost_usd
    for bad_cost in (math.nan, math.inf, -math.inf, -0.01):
        with pytest.raises(ValueError):
            arena.TrialRecord("t1", "specialist", "f1", True, 10, 10, 20, bad_cost)

    # Empty / whitespace task_id, arm, family
    for kwargs in (
        dict(task_id="", arm="specialist", family="f1", passed=True, input_tokens=10, output_tokens=10, total_tokens=20),
        dict(task_id="   ", arm="specialist", family="f1", passed=True, input_tokens=10, output_tokens=10, total_tokens=20),
        dict(task_id="t1", arm="", family="f1", passed=True, input_tokens=10, output_tokens=10, total_tokens=20),
        dict(task_id="t1", arm="specialist", family=" ", passed=True, input_tokens=10, output_tokens=10, total_tokens=20),
    ):
        with pytest.raises(ValueError):
            arena.TrialRecord(**kwargs)


# ---------------------------------------------------------------------------
# P3A-07: Honesty provenance validation
# ---------------------------------------------------------------------------


def test_p3a_07_live_verified_rejects_fake_values():
    with pytest.raises(ValueError):
        arena._verify_honesty_provenance(
            "live_verified",
            {"receipt_sha256": "fake", "call_id": "fake", "verified_utc": "fake"},
        )


def test_p3a_07_live_verified_field_rules():
    valid_sha = "a" * 64
    valid_call = "call-9f8e7d6c-prod"
    valid_utc_z = "2026-12-24T00:00:00Z"
    valid_utc_offset = "2026-12-24T00:00:00+00:00"

    arena._verify_honesty_provenance(
        "live_verified",
        {"receipt_sha256": valid_sha, "call_id": valid_call, "verified_utc": valid_utc_z},
    )
    arena._verify_honesty_provenance(
        "live_verified",
        {"receipt_sha256": valid_sha, "call_id": valid_call, "verified_utc": valid_utc_offset},
    )

    # Bad SHA-256 (uppercase, short, non-hex)
    for bad_sha in ("A" * 64, "a" * 63, "g" * 64):
        with pytest.raises(ValueError):
            arena._verify_honesty_provenance(
                "live_verified",
                {"receipt_sha256": bad_sha, "call_id": valid_call, "verified_utc": valid_utc_z},
            )

    # Bad call_id (placeholder, short, whitespace, low entropy)
    for bad_call in ("fake", "stub", "mock", "test", "todo", "none", "null", "n/a", "placeholder", "example", "abc1234", "call with space", "aaaaaaaaaa"):
        with pytest.raises(ValueError):
            arena._verify_honesty_provenance(
                "live_verified",
                {"receipt_sha256": valid_sha, "call_id": bad_call, "verified_utc": valid_utc_z},
            )

    # Bad verified_utc (naive, non-UTC offset, invalid)
    for bad_utc in ("2026-12-24T00:00:00", "2026-12-24T00:00:00+02:00", "not-a-timestamp"):
        with pytest.raises(ValueError):
            arena._verify_honesty_provenance(
                "live_verified",
                {"receipt_sha256": valid_sha, "call_id": valid_call, "verified_utc": bad_utc},
            )

    # Non-live tier still rejects malformed receipt_sha256 when provided
    with pytest.raises(ValueError):
        arena._verify_honesty_provenance("unit_verified", {"receipt_sha256": "not-a-sha"})


# ---------------------------------------------------------------------------
# P3A-08: Newcombe-Wilson CI, CLI fail on non-beating specialist, leaderboard
# ---------------------------------------------------------------------------


def test_p3a_08_newcombe_wilson_diff_ci_and_receipt_fields(tmp_path: Path):
    lo, hi = arena.newcombe_wilson_diff_ci(20, 24, 4, 24)
    assert -1.0 <= lo <= hi <= 1.0
    assert lo > 0.0

    lo_tie, hi_tie = arena.newcombe_wilson_diff_ci(6, 12, 6, 12)
    assert lo_tie < 0.0 < hi_tie

    _, pack = _build_synthetic_pack(tmp_path, tasks_per_family=8)
    trials = _make_trial_records(pack, specialist_passes=20, generalist_passes=4)
    receipt = arena.evaluate_specialization_arena(
        pack["pack_id"],
        pack,
        trials,
        honesty_tag="offline_synthetic",
        verifier_votes=_external_votes(),
    )
    assert "diff_ci_lower" in receipt and "diff_ci_upper" in receipt
    assert receipt["diff_ci_lower"] <= receipt["diff_ci_upper"]
    assert receipt["specialist_beats_generalist"] is True


def test_p3a_08_cli_evaluate_fails_when_specialist_does_not_beat_generalist(tmp_path: Path):
    pack_path, pack = _build_synthetic_pack(tmp_path, tasks_per_family=4)
    trials_path = tmp_path / "trials_tie.json"
    votes_path = tmp_path / "votes.json"
    trials_path.write_text(
        json.dumps(_trial_dicts(pack, specialist_passes=6, generalist_passes=6)),
        encoding="utf-8",
    )
    votes_path.write_text(
        json.dumps({"external": True, "votes": _external_votes()}),
        encoding="utf-8",
    )

    res = _run_cli(
        "--pack",
        str(pack_path),
        "--mode",
        "evaluate",
        "--trials",
        str(trials_path),
        "--votes",
        str(votes_path),
    )
    assert res.returncode == 1


def test_p3a_08_leaderboard_excludes_graveyarded():
    suites = [
        {"suite_id": "s_low", "suite_status": "ACTIVE", "diff_ci_lower": 0.1, "baseline_delta": 0.1},
        {"suite_id": "s_dead_upper", "suite_status": "GRAVEYARDED", "diff_ci_lower": 0.99, "baseline_delta": 0.99},
        {"suite_id": "s_dead_lower", "suite_status": "graveyarded", "diff_ci_lower": 0.88, "baseline_delta": 0.88},
        {"suite_id": "s_high", "suite_status": "ACTIVE", "diff_ci_lower": 0.5, "baseline_delta": 0.5},
    ]
    filtered = arena.filter_leaderboard_suites(suites)
    assert [s["suite_id"] for s in filtered] == ["s_low", "s_high"]

    board = arena.build_leaderboard(suites)
    assert [s["suite_id"] for s in board] == ["s_high", "s_low"]


# ---------------------------------------------------------------------------
# P3A-12: Mandatory arms, oracle_isolated default, trial integrity, self-test
# ---------------------------------------------------------------------------


def test_p3a_12_stale_specialization_control_mandatory():
    assert "stale_specialization_control" in arena.MANDATORY_ARMS
    assert arena.OPTIONAL_ARMS == ()

    pack = arena.load_holdout_pack(PACK_PATH)
    trials = [t for t in _make_trial_records(pack) if t.arm != "stale_specialization_control"]
    with pytest.raises(ValueError):
        arena.evaluate_specialization_arena(
            pack["pack_id"],
            pack,
            trials,
            honesty_tag="offline_synthetic",
            verifier_votes=_external_votes(),
        )


def test_p3a_12_oracle_isolated_default_false_and_trial_integrity():
    pack = arena.load_holdout_pack(PACK_PATH)
    trials = _make_trial_records(pack)
    receipt = arena.evaluate_specialization_arena(
        pack["pack_id"],
        pack,
        trials,
        honesty_tag="offline_synthetic",
        verifier_votes=_external_votes(),
    )
    assert receipt["oracle_isolated"] is False

    # Unknown task_id
    bad_task = list(trials)
    bad_task[0] = arena.TrialRecord("unknown_task_id", trials[0].arm, trials[0].family, True, 500, 500, 1000, 0.01)
    with pytest.raises(ValueError):
        arena.evaluate_specialization_arena(
            pack["pack_id"], pack, bad_task, honesty_tag="offline_synthetic", verifier_votes=_external_votes()
        )

    # Mismatched family
    bad_family = list(trials)
    bad_family[0] = arena.TrialRecord(trials[0].task_id, trials[0].arm, "wrong_family", True, 500, 500, 1000, 0.01)
    with pytest.raises(ValueError):
        arena.evaluate_specialization_arena(
            pack["pack_id"], pack, bad_family, honesty_tag="offline_synthetic", verifier_votes=_external_votes()
        )

    # Duplicate (arm, task_id)
    dup_trials = list(trials) + [trials[0]]
    with pytest.raises(ValueError):
        arena.evaluate_specialization_arena(
            pack["pack_id"], pack, dup_trials, honesty_tag="offline_synthetic", verifier_votes=_external_votes()
        )


def test_p3a_12_build_self_test_trials_positive_delta_all_families():
    pack = arena.load_holdout_pack(PACK_PATH)
    trials = arena.build_self_test_trials(pack)
    receipt = arena.evaluate_specialization_arena(
        pack["pack_id"],
        pack,
        trials,
        honesty_tag="offline_contract_only",
        verifier_votes=_external_votes(),
    )
    assert len(receipt["families"]) == 3
    for fam, data in receipt["families"].items():
        assert data["specialist_minus_generalist_delta"] > 0.0, f"{fam} delta not positive: {data}"
