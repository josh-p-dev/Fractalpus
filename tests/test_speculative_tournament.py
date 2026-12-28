"""Behavioral tests for speculative tournament judging and lesson harvesting."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from fractalpus.speculative.lesson_harvester import (
    harvest_loser_lessons,
    load_recent_lessons,
    sanitize_airlock_text,
)
from fractalpus.speculative.tournament_judge import (
    TournamentReceiptV1,
    check_airlock,
    judge_candidates,
    sign_receipt_hmac,
    verify_receipt_hmac,
)

# Synthetic sensitive strings constructed dynamically to keep test source hygiene-clean.
_WIN_USER_NAME = "jdoe" + "_secret"
_WIN_USER_PATH = "C:/" + "Users/" + _WIN_USER_NAME + "/project/secret.py"
_POSIX_USER_PATH = "/ho" + "me/" + _WIN_USER_NAME + "/repo/app.py"
_FAKE_SK_TOKEN = "sk-" + "live_1234567890abcdef12345678"
_FAKE_GH_TOKEN = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
_FAKE_EMAIL = "dev." + _WIN_USER_NAME + "@example" + ".org"
_FAKE_PEM = "-----BEGIN " + "PRIVATE KEY-----"
_FAKE_BEARER = "Bearer " + "tok_abcdef1234567890"
_FAKE_ENV_ASSIGN = "API_" + "KEY=" + "super_secret_value_99"

_TEST_CALC_CODE = """\
from calc import add, multiply


def test_add() -> None:
    assert add(2, 3) == 5
    assert add(-1, 1) == 0


def test_multiply() -> None:
    assert multiply(3, 4) == 12
    assert multiply(0, 9) == 0
"""

_CLEAN_CALC_CODE = """\
def add(a: int, b: int) -> int:
    return a + b


def multiply(a: int, b: int) -> int:
    return a * b
"""

_BUGGY_CALC_CODE = """\
def add(a: int, b: int) -> int:
    return a - b


def multiply(a: int, b: int) -> int:
    return a * b
"""

_RUFF_BAD_CALC_CODE = """\
import os


def add(a: int, b: int) -> int:
    return a + b


def multiply(a: int, b: int) -> int:
    return a * b
"""

_BLOATED_CALC_CODE = """\
def _validate_operand(value: int) -> int:
    if not isinstance(value, int):
        raise TypeError("operand must be an int")
    return int(value)


def _normalize_pair(first: int, second: int) -> tuple[int, int]:
    left = _validate_operand(first)
    right = _validate_operand(second)
    return left, right


def _combine_sum(left: int, right: int) -> int:
    accumulator = 0
    accumulator += left
    accumulator += right
    return accumulator


def _combine_product(left: int, right: int) -> int:
    sign = 1
    if left < 0:
        sign = -sign
        left = -left
    if right < 0:
        sign = -sign
        right = -right
    total = 0
    for _ in range(right):
        total += left
    return total * sign


def add(a: int, b: int) -> int:
    left, right = _normalize_pair(a, b)
    result = _combine_sum(left, right)
    return result


def multiply(a: int, b: int) -> int:
    left, right = _normalize_pair(a, b)
    result = _combine_product(left, right)
    return result
"""


@dataclass
class CandidateArm:
    arm_id: str
    model_family: str = "model-a"
    branch_name: str = "spec/arm"
    worktree_path: str = ""
    status: str = "completed"
    diff_patch: str = ""
    files_changed: list[str] = field(default_factory=lambda: ["calc.py"])
    insertions: int = 0
    deletions: int = 0
    net_loc_delta: int = 0
    latency_ms: float = 100.0
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def _make_dict_arm(
    arm_id: str,
    worktree_path: Path,
    *,
    model_family: str = "model-a",
    status: str = "completed",
    diff_patch: str = "",
    files_changed: list[str] | None = None,
    insertions: int = 6,
    deletions: int = 0,
    net_loc_delta: int = 6,
    latency_ms: float = 100.0,
    error: str | None = None,
) -> dict[str, Any]:
    return {
        "arm_id": arm_id,
        "model_family": model_family,
        "branch_name": f"spec/{arm_id}",
        "worktree_path": str(worktree_path),
        "status": status,
        "diff_patch": diff_patch,
        "files_changed": list(files_changed) if files_changed is not None else ["calc.py"],
        "insertions": insertions,
        "deletions": deletions,
        "net_loc_delta": net_loc_delta,
        "latency_ms": latency_ms,
        "error": error,
        "metadata": {},
    }


def _write_worktree(base: Path, name: str, calc_code: str, test_code: str = _TEST_CALC_CODE) -> Path:
    wt = base / name
    wt.mkdir(parents=True, exist_ok=True)
    (wt / "calc.py").write_text(calc_code, encoding="utf-8")
    (wt / "test_calc.py").write_text(test_code, encoding="utf-8")
    return wt


def test_s0_pytest_eliminates_buggy_candidate(tmp_path: Path) -> None:
    wt_bad = _write_worktree(tmp_path, "arm_a", _BUGGY_CALC_CODE)
    wt_ok = _write_worktree(tmp_path, "arm_ok", _CLEAN_CALC_CODE)

    arm_a = _make_dict_arm("arm_a", wt_bad, model_family="family-a")
    arm_ok = _make_dict_arm("arm_ok", wt_ok, model_family="family-b")

    receipt = judge_candidates(
        [arm_a, arm_ok],
        test_targets=("test_calc.py",),
        run_pytest=True,
        run_ruff=False,
        run_airlock=True,
        enable_adversarial_judge=False,
    )

    assert isinstance(receipt, TournamentReceiptV1)
    assert receipt.winner_arm_id == "arm_ok"
    assert receipt.s0_receipts["arm_a"]["s0_passed"] is False
    assert receipt.s0_receipts["arm_a"]["pytest"]["passed"] is False
    assert receipt.s0_receipts["arm_ok"]["s0_passed"] is True
    assert receipt.s0_receipts["arm_ok"]["pytest"]["passed"] is True
    eliminated_ids = [entry["arm_id"] for entry in receipt.eliminated_arms]
    assert eliminated_ids == ["arm_a"]


def test_s0_non_completed_status_eliminated_immediately(tmp_path: Path) -> None:
    wt_ok = _write_worktree(tmp_path, "arm_ok", _CLEAN_CALC_CODE)
    arm_crashed = _make_dict_arm("arm_crashed", wt_ok, status="failed", error="timeout")
    arm_ok = _make_dict_arm("arm_ok", wt_ok)

    receipt = judge_candidates(
        [arm_crashed, arm_ok],
        test_targets=("test_calc.py",),
        run_pytest=True,
        run_ruff=False,
        run_airlock=True,
        enable_adversarial_judge=False,
    )

    assert receipt.winner_arm_id == "arm_ok"
    assert receipt.s0_receipts["arm_crashed"]["s0_passed"] is False
    assert "status_not_completed" in str(receipt.s0_receipts["arm_crashed"].get("eliminated_reason", ""))


def test_s0_airlock_and_ruff_elimination(tmp_path: Path) -> None:
    # Direct check_airlock assertions with dynamically constructed secrets/paths
    res_clean = check_airlock("+def add(a, b):\n+    return a + b\n", files_changed=["calc.py"])
    assert res_clean["passed"] is True
    assert res_clean["violations"] == []

    res_path = check_airlock(f"+PATH = '{_WIN_USER_PATH}'\n", files_changed=["calc.py"])
    assert res_path["passed"] is False
    assert res_path["violations"]
    # Raw username must never be echoed in violation output
    assert _WIN_USER_NAME not in json.dumps(res_path)

    res_token = check_airlock(f"+TOKEN = '{_FAKE_SK_TOKEN}'\n", files_changed=["calc.py"])
    assert res_token["passed"] is False
    assert _FAKE_SK_TOKEN not in json.dumps(res_token)

    res_env = check_airlock("", files_changed=[".env"])
    assert res_env["passed"] is False

    # Full tournament elimination via airlock (B1_path, B1_env) and real ruff (B2)
    wt_b1 = _write_worktree(tmp_path, "arm_b1", _CLEAN_CALC_CODE)
    wt_b1_env = _write_worktree(tmp_path, "arm_b1_env", _CLEAN_CALC_CODE)
    wt_b2 = _write_worktree(tmp_path, "arm_b2", _RUFF_BAD_CALC_CODE)
    wt_ok = _write_worktree(tmp_path, "arm_ok", _CLEAN_CALC_CODE)

    arm_b1 = _make_dict_arm("arm_b1", wt_b1, diff_patch=f"+KEY = '{_FAKE_SK_TOKEN}'\n+P = '{_WIN_USER_PATH}'\n")
    arm_b1_env = _make_dict_arm("arm_b1_env", wt_b1_env, files_changed=["calc.py", ".env"])
    arm_b2 = _make_dict_arm("arm_b2", wt_b2, diff_patch="+import os\n")
    arm_ok = _make_dict_arm("arm_ok", wt_ok)

    receipt = judge_candidates(
        [arm_b1, arm_b1_env, arm_b2, arm_ok],
        test_targets=("test_calc.py",),
        run_pytest=True,
        run_ruff=True,
        run_airlock=True,
        enable_adversarial_judge=False,
    )

    assert receipt.winner_arm_id == "arm_ok"
    assert receipt.s0_receipts["arm_b1"]["airlock"]["passed"] is False
    assert receipt.s0_receipts["arm_b1_env"]["airlock"]["passed"] is False
    assert receipt.s0_receipts["arm_b2"]["ruff"]["passed"] is False
    assert len(receipt.s0_receipts["arm_b2"]["ruff"]["violations"]) >= 1
    assert receipt.s0_receipts["arm_b2"]["s0_passed"] is False
    assert receipt.s0_receipts["arm_ok"]["s0_passed"] is True
    assert receipt.s0_receipts["arm_ok"]["ruff"]["passed"] is True
    assert receipt.s0_receipts["arm_ok"]["airlock"]["passed"] is True


def test_taste_driven_simplicity_scoring_favors_cleaner_arm(tmp_path: Path) -> None:
    wt_c = _write_worktree(tmp_path, "arm_c", _BLOATED_CALC_CODE)
    wt_d = _write_worktree(tmp_path, "arm_d", _CLEAN_CALC_CODE)

    arm_c = _make_dict_arm(
        "arm_c",
        wt_c,
        insertions=45,
        deletions=0,
        net_loc_delta=45,
        latency_ms=100.0,
    )
    arm_d = _make_dict_arm(
        "arm_d",
        wt_d,
        insertions=10,
        deletions=0,
        net_loc_delta=10,
        latency_ms=100.0,
    )

    receipt = judge_candidates(
        [arm_c, arm_d],
        test_targets=("test_calc.py",),
        run_pytest=True,
        run_ruff=True,
        run_airlock=True,
        enable_adversarial_judge=False,
    )

    assert receipt.winner_arm_id == "arm_d"
    assert receipt.s0_receipts["arm_c"]["s0_passed"] is True
    assert receipt.s0_receipts["arm_d"]["s0_passed"] is True
    assert len(receipt.rankings) == 2
    by_arm = {row["arm_id"]: row for row in receipt.rankings}
    assert by_arm["arm_d"]["simplicity_score"] > by_arm["arm_c"]["simplicity_score"]
    assert by_arm["arm_d"]["composite_score"] > by_arm["arm_c"]["composite_score"]


def test_adversarial_judge_hook_and_offline_fallback(tmp_path: Path) -> None:
    wt_c = _write_worktree(tmp_path, "arm_c", _BLOATED_CALC_CODE)
    wt_d = _write_worktree(tmp_path, "arm_d", _CLEAN_CALC_CODE)

    arm_c = _make_dict_arm("arm_c", wt_c, insertions=45, deletions=0, net_loc_delta=45)
    arm_d = _make_dict_arm("arm_d", wt_d, insertions=10, deletions=0, net_loc_delta=10)

    calls: list[list[str]] = []

    def fake_judge(passing: list[Any], receipts: dict[str, Any]) -> dict[str, Any]:
        calls.append([p["arm_id"] for p in passing])
        assert all(receipts[p["arm_id"]]["s0_passed"] is True for p in passing)
        return {
            "winner_arm_id": "arm_c",
            "confidence": 0.85,
            "rationale": "Explicit validation guards are safer.",
            "runner_up_insights": {"arm_d": "Simpler but skips runtime type checks."},
        }

    receipt = judge_candidates(
        [arm_c, arm_d],
        test_targets=("test_calc.py",),
        run_pytest=True,
        run_ruff=True,
        run_airlock=True,
        enable_adversarial_judge=True,
        adversarial_judge_fn=fake_judge,
    )
    assert len(calls) == 1
    assert set(calls[0]) == {"arm_c", "arm_d"}
    assert receipt.winner_arm_id == "arm_c"
    assert receipt.adversarial_critique is not None

    # Fallback when hook raises
    def raising_judge(_passing: list[Any], _receipts: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("simulated network failure")

    receipt_err = judge_candidates(
        [arm_c, arm_d],
        test_targets=("test_calc.py",),
        run_pytest=True,
        run_ruff=True,
        run_airlock=True,
        enable_adversarial_judge=True,
        adversarial_judge_fn=raising_judge,
    )
    assert receipt_err.winner_arm_id == "arm_d"
    assert receipt_err.adversarial_critique is not None
    assert receipt_err.adversarial_critique["status"] == "OFFLINE_FALLBACK"

    # Fallback when hook returns invalid winner_arm_id
    def invalid_judge(_passing: list[Any], _receipts: dict[str, Any]) -> dict[str, Any]:
        return {"winner_arm_id": "nonexistent_arm", "confidence": 0.9}

    receipt_invalid = judge_candidates(
        [arm_c, arm_d],
        test_targets=("test_calc.py",),
        run_pytest=True,
        run_ruff=True,
        run_airlock=True,
        enable_adversarial_judge=True,
        adversarial_judge_fn=invalid_judge,
    )
    assert receipt_invalid.winner_arm_id == "arm_d"
    assert receipt_invalid.adversarial_critique is not None
    assert receipt_invalid.adversarial_critique["status"] == "OFFLINE_FALLBACK"

    # Hook must NOT be called when fewer than 2 candidates pass S0
    only_one_calls = 0

    def counting_judge(_passing: list[Any], _receipts: dict[str, Any]) -> dict[str, Any]:
        nonlocal only_one_calls
        only_one_calls += 1
        return {"winner_arm_id": "arm_d"}

    receipt_single = judge_candidates(
        [arm_d],
        test_targets=("test_calc.py",),
        run_pytest=True,
        run_ruff=False,
        run_airlock=True,
        enable_adversarial_judge=True,
        adversarial_judge_fn=counting_judge,
    )
    assert only_one_calls == 0
    assert receipt_single.winner_arm_id == "arm_d"


def test_hmac_sha256_tamper_detection(tmp_path: Path) -> None:
    wt_ok = _write_worktree(tmp_path, "arm_ok", _CLEAN_CALC_CODE)
    arm_ok = _make_dict_arm("arm_ok", wt_ok)

    # Default key
    receipt_default = judge_candidates(
        [arm_ok],
        test_targets=("test_calc.py",),
        run_pytest=True,
        run_ruff=False,
        run_airlock=True,
        enable_adversarial_judge=False,
    )
    assert receipt_default.hmac_sha256
    assert verify_receipt_hmac(receipt_default) is True
    assert sign_receipt_hmac(receipt_default.to_dict()) == receipt_default.hmac_sha256

    # Explicit key
    explicit_key = "test-tournament-secret-key"
    receipt = judge_candidates(
        [arm_ok],
        test_targets=("test_calc.py",),
        run_pytest=True,
        run_ruff=False,
        run_airlock=True,
        enable_adversarial_judge=False,
        hmac_key=explicit_key,
    )
    assert verify_receipt_hmac(receipt, key=explicit_key) is True
    assert verify_receipt_hmac(receipt, key="wrong-key") is False

    # Tamper winner_arm_id
    tampered_winner = copy.deepcopy(receipt.to_dict())
    tampered_winner["winner_arm_id"] = "tampered_arm"
    assert verify_receipt_hmac(tampered_winner, key=explicit_key) is False

    # Tamper rankings
    tampered_rankings = copy.deepcopy(receipt.to_dict())
    tampered_rankings["rankings"][0]["composite_score"] = 0.01
    assert verify_receipt_hmac(tampered_rankings, key=explicit_key) is False

    # Tamper timestamp_utc
    tampered_ts = copy.deepcopy(receipt.to_dict())
    tampered_ts["timestamp_utc"] = "1999-01-01T00:00:00Z"
    assert verify_receipt_hmac(tampered_ts, key=explicit_key) is False


def test_harvest_loser_lessons_and_airlock_sanitization(tmp_path: Path) -> None:
    dirty_text = (
        f"win={_WIN_USER_PATH} posix={_POSIX_USER_PATH} "
        f"sk={_FAKE_SK_TOKEN} gh={_FAKE_GH_TOKEN} "
        f"email={_FAKE_EMAIL} {_FAKE_BEARER} {_FAKE_PEM} {_FAKE_ENV_ASSIGN}"
    )
    cleaned = sanitize_airlock_text(dirty_text)
    for forbidden in (
        _WIN_USER_NAME,
        _FAKE_SK_TOKEN,
        _FAKE_GH_TOKEN,
        _FAKE_EMAIL,
        _FAKE_PEM,
        "tok_abcdef1234567890",
        "super_secret_value_99",
    ):
        assert forbidden not in cleaned

    winner = CandidateArm(
        arm_id="arm_winner",
        model_family="family-a",
        insertions=8,
        deletions=2,
        net_loc_delta=6,
    )
    loser_eliminated = CandidateArm(
        arm_id="arm_failed",
        model_family="family-b",
        status="completed",
        files_changed=[_WIN_USER_PATH],
        error=f"Crash at {_POSIX_USER_PATH} contacting {_FAKE_EMAIL} with {_FAKE_SK_TOKEN}",
        insertions=20,
        deletions=0,
        net_loc_delta=20,
    )
    loser_runner_up = CandidateArm(
        arm_id="arm_runner_up",
        model_family="family-c",
        status="completed",
        files_changed=["calc.py"],
        insertions=40,
        deletions=0,
        net_loc_delta=40,
    )

    s0_receipts = {
        "arm_failed": {
            "s0_passed": False,
            "eliminated_reason": f"pytest failed near {_WIN_USER_PATH}",
            "pytest": {"passed": False, "summary": f"1 failed at {_FAKE_SK_TOKEN}"},
            "ruff": {"passed": True, "violations": []},
            "airlock": {"passed": False, "violations": [{"kind": "secret"}]},
        },
        "arm_runner_up": {
            "s0_passed": True,
            "pytest": {"passed": True, "summary": "2 passed"},
            "ruff": {"passed": True, "violations": []},
            "airlock": {"passed": True, "violations": []},
        },
    }
    critique = {
        "rationale": f"Winner stayed smaller; note {_FAKE_EMAIL}",
        "runner_up_insights": {
            "arm_runner_up": f"Good helper structure, too verbose near {_WIN_USER_PATH}",
        },
    }

    lessons_file = tmp_path / "speculative" / "lessons.jsonl"
    assert load_recent_lessons(lessons_file) == []

    records = harvest_loser_lessons(
        winner,
        [loser_eliminated, loser_runner_up],
        s0_receipts=s0_receipts,
        adversarial_critique=critique,
        output_path=lessons_file,
        tournament_id="tourney-001",
    )

    assert len(records) == 2
    by_type = {rec["lesson_type"]: rec for rec in records}
    assert set(by_type) == {"failure_scar", "runner_up_insight"}
    assert by_type["failure_scar"]["loser_arm_id"] == "arm_failed"
    assert by_type["runner_up_insight"]["loser_arm_id"] == "arm_runner_up"

    raw_jsonl = lessons_file.read_text(encoding="utf-8")
    serialized_records = json.dumps(records)
    for forbidden in (_WIN_USER_NAME, _FAKE_SK_TOKEN, _FAKE_EMAIL):
        assert forbidden not in raw_jsonl
        assert forbidden not in serialized_records

    recent_one = load_recent_lessons(lessons_file, limit=1)
    assert len(recent_one) == 1
    assert recent_one[0]["loser_arm_id"] == "arm_runner_up"

    recent_all = load_recent_lessons(lessons_file, limit=10)
    assert len(recent_all) == 2
    assert load_recent_lessons(lessons_file, limit=0) == []


@pytest.mark.parametrize("as_dataclass", [False, True])
def test_duck_typing_parity_dict_and_dataclass(tmp_path: Path, as_dataclass: bool) -> None:
    wt_bad = _write_worktree(tmp_path, "arm_bad", _BUGGY_CALC_CODE)
    wt_ok = _write_worktree(tmp_path, "arm_ok", _CLEAN_CALC_CODE)

    if as_dataclass:
        candidates: list[Any] = [
            CandidateArm(
                arm_id="arm_bad",
                model_family="family-a",
                branch_name="spec/arm_bad",
                worktree_path=str(wt_bad),
                insertions=6,
                net_loc_delta=6,
                latency_ms=100.0,
            ),
            CandidateArm(
                arm_id="arm_ok",
                model_family="family-b",
                branch_name="spec/arm_ok",
                worktree_path=str(wt_ok),
                insertions=6,
                net_loc_delta=6,
                latency_ms=100.0,
            ),
        ]
    else:
        candidates = [
            _make_dict_arm("arm_bad", wt_bad, model_family="family-a"),
            _make_dict_arm("arm_ok", wt_ok, model_family="family-b"),
        ]

    receipt = judge_candidates(
        candidates,
        test_targets=("test_calc.py",),
        run_pytest=True,
        run_ruff=False,
        run_airlock=True,
        enable_adversarial_judge=False,
    )

    assert receipt.winner_arm_id == "arm_ok"
    assert len(receipt.rankings) == 1
    assert len(receipt.eliminated_arms) == 1
    assert verify_receipt_hmac(receipt) is True

    lessons = harvest_loser_lessons(
        candidates[1],
        [candidates[0]],
        s0_receipts=receipt.s0_receipts,
        output_path=tmp_path / f"lessons_{int(as_dataclass)}.jsonl",
        tournament_id="parity-check",
    )
    assert len(lessons) == 1
    assert lessons[0]["lesson_type"] == "failure_scar"
    assert lessons[0]["winner_arm_id"] == "arm_ok"
    assert lessons[0]["loser_arm_id"] == "arm_bad"
