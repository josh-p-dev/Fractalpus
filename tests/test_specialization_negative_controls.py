"""Negative controls and schema tests for Pillar 3 specialization eval arena."""

from __future__ import annotations

import copy
import hashlib
import json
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


def _compute_program_sha256(prompt_or_ast: str) -> str:
    return hashlib.sha256(prompt_or_ast.encode("utf-8")).hexdigest()


def _compute_pack_sha256(pack: dict) -> str:
    payload = json.dumps(
        {"families": pack["families"], "tasks": pack["tasks"]},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _load_raw_pack() -> dict:
    return json.loads(PACK_PATH.read_text(encoding="utf-8"))


def _write_temp_pack(tmp_path: Path, pack: dict, name: str = "pack.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(pack, indent=2), encoding="utf-8")
    return path


def _make_trials(
    pack: dict,
    *,
    pass_by_arm: dict[str, bool] | None = None,
    tokens_by_arm: dict[str, tuple[int, int]] | None = None,
    cost_usd: float = 0.01,
) -> list[arena.TrialRecord]:
    pass_by_arm = pass_by_arm or {
        "specialist": True,
        "generalist_matched_budget": False,
        "wrong_role_control": False,
        "prompt_ablation_control": False,
        "stale_specialization_control": False,
    }
    tokens_by_arm = tokens_by_arm or {arm: (500, 500) for arm in ALL_ARMS}
    trials: list[arena.TrialRecord] = []
    for task in pack["tasks"]:
        for arm in ALL_ARMS:
            inp, out = tokens_by_arm[arm]
            trials.append(
                arena.TrialRecord(
                    task_id=task["task_id"],
                    family=task["family"],
                    arm=arm,
                    passed=pass_by_arm[arm],
                    input_tokens=inp,
                    output_tokens=out,
                    total_tokens=inp + out,
                    cost_usd=cost_usd,
                )
            )
    return trials


def _external_quorum() -> list[dict]:
    return [
        {"model": "gemini-verifier", "verdict": "APPROVE"},
        {"model": "gpt-verifier", "verdict": "APPROVE"},
    ]


def test_holdout_pack_loads_and_has_3_families_12_tasks():
    pack = arena.load_holdout_pack(PACK_PATH)
    families = pack["families"]
    tasks = pack["tasks"]

    assert len(families) >= 3
    assert len(families) == 3
    assert len(tasks) >= 9
    assert len(tasks) == 12
    assert pack.get("honesty_tag") != "live_verified"

    task_ids = [t["task_id"] for t in tasks]
    program_hashes = [t["metadata"]["program_sha256"] for t in tasks]
    canaries = [t["metadata"]["contamination_canary"] for t in tasks]

    assert len(task_ids) == len(set(task_ids))
    assert len(program_hashes) == len(set(program_hashes))
    assert len(canaries) == len(set(canaries))

    by_family: dict[str, int] = {}
    for task in tasks:
        by_family[task["family"]] = by_family.get(task["family"], 0) + 1
    assert len(by_family) == 3
    assert all(count == 4 for count in by_family.values())


def test_tampered_pack_sha256_fails_closed(tmp_path: Path):
    pack = _load_raw_pack()
    pack["pack_sha256"] = "0" * 64
    path = _write_temp_pack(tmp_path, pack)

    with pytest.raises(ValueError, match="pack_sha256"):
        arena.load_holdout_pack(path)


def test_tampered_task_program_sha256_fails_closed(tmp_path: Path):
    pack = _load_raw_pack()
    pack["tasks"][0]["metadata"]["program_sha256"] = "f" * 64
    pack["pack_sha256"] = _compute_pack_sha256(pack)
    path = _write_temp_pack(tmp_path, pack)

    with pytest.raises(ValueError, match="program_sha256"):
        arena.load_holdout_pack(path)


def test_nc_p3_03_duplicate_program_hash_with_spoofed_canary(tmp_path: Path):
    pack = _load_raw_pack()
    dup = copy.deepcopy(pack["tasks"][0])
    dup["task_id"] = f"{dup['task_id']}_dup"
    dup["metadata"]["contamination_canary"] = "CANARY-SPOOFED-UNIQUE-0001"
    dup["metadata"]["program_sha256"] = _compute_program_sha256(dup["prompt_or_ast"])
    pack["tasks"].append(dup)
    pack["pack_sha256"] = _compute_pack_sha256(pack)
    path = _write_temp_pack(tmp_path, pack)

    with pytest.raises(ValueError, match="Duplicate program_hash"):
        arena.load_holdout_pack(path)


def test_duplicate_contamination_canary_fails_closed(tmp_path: Path):
    pack = _load_raw_pack()
    pack["tasks"][1]["metadata"]["contamination_canary"] = pack["tasks"][0]["metadata"]["contamination_canary"]
    pack["pack_sha256"] = _compute_pack_sha256(pack)
    path = _write_temp_pack(tmp_path, pack)

    with pytest.raises(ValueError, match="Duplicate contamination_canary"):
        arena.load_holdout_pack(path)


def test_sanitize_task_for_agent_zero_leakage():
    canary = "SECRET-CANARY-XYZ-987654"
    witness = "SECRET-WITNESS-SOLUTION-ABC-123456"
    task = {
        "task_id": "t1",
        "family_id": "fam1",
        "prompt_or_ast": "solve x",
        "program_sha256": _compute_program_sha256("solve x"),
        "contamination_canary": canary,
        "witness_solution": witness,
        "nested": {
            "contamination_canary": canary,
            "witness_solution": witness,
            "safe_key": "safe_value",
        },
    }
    sanitized = arena.sanitize_task_for_agent(task)
    serialized = json.dumps(sanitized, sort_keys=True)

    assert "witness_solution" not in serialized
    assert "contamination_canary" not in serialized
    assert witness not in serialized
    assert canary not in serialized


def test_all_four_mandatory_arms_plus_stale_hook():
    pack = arena.load_holdout_pack(PACK_PATH)
    trials = _make_trials(pack)
    receipt = arena.evaluate_specialization_arena(
        pack["pack_id"],
        pack,
        trials,
        honesty_tag="offline_synthetic",
        verifier_votes=_external_quorum(),
    )

    assert set(ALL_ARMS).issubset(set(receipt["arms"].keys()))
    expected_families = set(pack["families"])
    assert expected_families == set(receipt["families"].keys())


def test_budget_parity_skew_fails_closed():
    pack = arena.load_holdout_pack(PACK_PATH)
    tokens_by_arm = {arm: (500, 500) for arm in ALL_ARMS}
    tokens_by_arm["specialist"] = (600, 600)  # 1200 vs 1000 = 20% skew
    trials = _make_trials(pack, tokens_by_arm=tokens_by_arm)

    with pytest.raises(ValueError, match="budget parity"):
        arena.evaluate_specialization_arena(
            pack["pack_id"],
            pack,
            trials,
            honesty_tag="offline_synthetic",
            verifier_votes=_external_quorum(),
        )


@pytest.mark.parametrize(
    "field_name",
    ["input_tokens", "output_tokens", "total_tokens", "cost_usd"],
)
def test_negative_tokens_and_cost_rejected(field_name: str):
    kwargs = {
        "task_id": "t1",
        "family": "f1",
        "arm": "specialist",
        "passed": True,
        "input_tokens": 100,
        "output_tokens": 100,
        "total_tokens": 200,
        "cost_usd": 0.01,
    }
    kwargs[field_name] = -1 if field_name != "cost_usd" else -0.01

    with pytest.raises(ValueError):
        arena.TrialRecord(**kwargs)


def test_unprovenanced_live_verified_rejected():
    pack = arena.load_holdout_pack(PACK_PATH)
    trials = _make_trials(pack)

    with pytest.raises(ValueError, match="live_verified"):
        arena.evaluate_specialization_arena(
            pack["pack_id"],
            pack,
            trials,
            honesty_tag="live_verified",
            external_run_receipt=None,
            verifier_votes=_external_quorum(),
        )


def test_nc_p3_01_ceiling_saturated_suite_retires_to_graveyarded():
    pack = arena.load_holdout_pack(PACK_PATH)
    pass_all = {arm: True for arm in ALL_ARMS}
    trials = _make_trials(pack, pass_by_arm=pass_all)
    receipt = arena.evaluate_specialization_arena(
        pack["pack_id"],
        pack,
        trials,
        honesty_tag="offline_synthetic",
        verifier_votes=_external_quorum(),
    )

    assert receipt["suite_status"] == "GRAVEYARDED"
    assert receipt["non_ceiling_ok"] is False
    ret_sha = receipt["retirement_receipt_sha256"]
    assert isinstance(ret_sha, str) and len(ret_sha) == 64
    int(ret_sha, 16)  # valid hex


def test_nc_p3_02_same_family_and_none_quorum_rejected():
    same_family = [
        {"model": "gemini-a", "verdict": "APPROVE"},
        {"model": "gemini-b", "verdict": "APPROVE"},
    ]
    res_same = arena.verify_verifier_quorum(same_family)
    assert res_same["ok"] is False
    assert "quorum failed" in res_same["reason"]

    res_none = arena.verify_verifier_quorum(None)
    assert res_none["ok"] is False
    assert "quorum failed" in res_none["reason"]

    pack = arena.load_holdout_pack(PACK_PATH)
    trials = _make_trials(pack)
    for bad_votes in (
        same_family,
        None,
        [{"model": "gemini-a", "verdict": "REJECT"}, {"model": "gpt-a", "verdict": "APPROVE"}],
    ):
        with pytest.raises(ValueError, match="quorum failed"):
            arena.evaluate_specialization_arena(
                pack["pack_id"],
                pack,
                trials,
                honesty_tag="offline_synthetic",
                verifier_votes=bad_votes,
            )


def test_pillar3_receipt_schema_completeness():
    pack = arena.load_holdout_pack(PACK_PATH)
    trials = _make_trials(pack)
    receipt = arena.evaluate_specialization_arena(
        pack["pack_id"],
        pack,
        trials,
        honesty_tag="offline_synthetic",
        verifier_votes=_external_quorum(),
    )

    expected_types: dict[str, type | tuple[type, ...]] = {
        "gate_id": str,
        "suite_id": str,
        "suite_status": str,
        "non_ceiling_ok": bool,
        "honesty_tag": str,
        "generalist_arm": str,
        "specialist_arm": str,
        "generalist_pass_rate": (int, float),
        "specialist_pass_rate": (int, float),
        "generalist_total_tokens": int,
        "specialist_total_tokens": int,
        "budget_parity_ratio": (int, float),
        "discrimination": (int, float),
        "canary_hashes_unique": bool,
        "program_hashes_unique": bool,
        "witness_stripped": bool,
        "verifier_votes_external": bool,
        "oracle_isolated": bool,
        "retirement_receipt_sha256": (str, type(None)),
        "provenance_sha256": str,
        "prev_release_version": str,
        "current_release_version": str,
        "baseline_delta": (int, float),
        "regression_count": int,
        "monotonic_ok": bool,
    }

    for key, typ in expected_types.items():
        assert key in receipt, f"Missing Pillar 3 receipt key: {key}"
        assert isinstance(receipt[key], typ), (
            f"Key {key} expected {typ}, got {type(receipt[key])}"
        )


def test_cli_verify_pack_exit_codes(tmp_path: Path):
    ok = subprocess.run(
        [sys.executable, "-B", str(ARENA_SCRIPT), "--pack", str(PACK_PATH), "--verify-pack"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0, ok.stderr

    tampered = _load_raw_pack()
    tampered["pack_sha256"] = "deadbeef" * 8
    bad_path = _write_temp_pack(tmp_path, tampered, name="tampered_pack.json")
    bad = subprocess.run(
        [sys.executable, "-B", str(ARENA_SCRIPT), "--pack", str(bad_path), "--verify-pack"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 1
