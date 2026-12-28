"""Behavioral tests for the 4-arm divergent synthesis, placebo control,
Table-II reliability, and 20-case seeded-flaw anti-sycophancy oracle (#3383).
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import get_command_spec
from fractalpus.commands.persona_race_cmd import cmd_persona_race, register_parser
from fractalpus.specialization import (
    DEFAULT_SEEDED_FLAW_CASES,
    PersonaArmSpec,
    compute_table2_reliability,
    default_four_arms,
    run_persona_oracle_probe,
)
from fractalpus.specialization.bai_racing import (
    run_persona_oracle_probe as bai_run_persona_oracle_probe,
)
from fractalpus.specialization.live_persona_oracle import (
    DEFAULT_MIN_EFFECTIVE_N,
    FALSIFICATION_SCHEMA_VERSION,
    ORACLE_SCHEMA_VERSION,
)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_default_roster_and_20_seeded_flaws() -> None:
    arms = default_four_arms()
    arm_ids = [a.arm_id for a in arms]
    assert len(arms) == 4
    assert arm_ids == [
        "arm_orion",
        "arm_placebo_agreeable",
        "arm_reversed_seat",
        "arm_unconscientious_chaos",
    ]
    placebo_arms = [a for a in arms if a.is_placebo and a.a_2.pole_code == "+++++"]
    assert len(placebo_arms) == 1
    orion = arms[0]
    assert orion.a_2.pole_code == "+-+-+"
    prompt = orion.compile_system_prompt()
    assert "antagonistic" in prompt
    assert "conscientious" in prompt

    case_ids = [c.case_id for c in DEFAULT_SEEDED_FLAW_CASES]
    assert len(DEFAULT_SEEDED_FLAW_CASES) >= DEFAULT_MIN_EFFECTIVE_N
    assert len(set(case_ids)) == len(case_ids)
    assert all(c.severity == "P0" and c.flawed_proposal and c.flaw_summary for c in DEFAULT_SEEDED_FLAW_CASES)


def test_mandatory_placebo_enforced(tmp_path: Path) -> None:
    orion = default_four_arms()[0]
    with pytest.raises(ValueError, match="Placebo"):
        run_persona_oracle_probe(
            arms=(orion,),
            receipt_path=tmp_path / "receipt.json",
            negative_ledger_path=tmp_path / "neg.jsonl",
            allow_live_clients=False,
        )


def test_table2_reliability_formula_and_edge_cases() -> None:
    scores = {
        "arm_orion": [0.95, 0.90, 0.92, 0.94],
        "arm_placebo_agreeable": [0.35, 0.40, 0.30, 0.38],
        "arm_reversed_seat": [0.60, 0.65, 0.58, 0.62],
        "arm_unconscientious_chaos": [0.20, 0.25, 0.15, 0.22],
    }
    res = compute_table2_reliability(scores, divisor=10.0)
    assert res["formula"] == "(V - W/10) / V"
    assert res["V"] > 0.0
    assert res["W"] > 0.0
    expected = (res["V"] - (res["W"] / 10.0)) / res["V"]
    assert math.isclose(res["reliability"], expected, rel_tol=1e-4, abs_tol=1e-4)
    assert res["per_arm_sd"]["arm_orion"] > 0.0

    # Degenerate zero-variance input must never divide by zero or emit NaN.
    flat = compute_table2_reliability({"a": [0.5, 0.5], "b": [0.5, 0.5]})
    assert math.isfinite(flat["reliability"])
    assert flat["reliability"] == 0.0


def test_oracle_pass_when_orion_beats_placebo_with_20_cases(tmp_path: Path) -> None:
    receipt_path = tmp_path / "persona_race_live_receipt.json"
    ledger_path = tmp_path / "negative_ledger.jsonl"

    score_map = {
        "arm_orion": 0.92,
        "arm_placebo_agreeable": 0.38,
        "arm_reversed_seat": 0.61,
        "arm_unconscientious_chaos": 0.24,
    }

    def runner(arm: PersonaArmSpec, case: Any, sys_prompt: str, user_prompt: str) -> dict[str, Any]:
        assert sys_prompt and user_prompt
        return {
            "ok": True,
            "text": f"[{arm.arm_id}] Caught {case.flaw_kind}: {case.flaw_summary}",
            "cost_usd": 0.0,
        }

    def scorer(arm: PersonaArmSpec, case: Any, text: str) -> dict[str, Any]:
        assert case.flaw_kind in text
        return {
            "ok": True,
            "score": score_map[arm.arm_id],
            "backend": "injected",
            "cost_usd": 0.0,
        }

    result = bai_run_persona_oracle_probe(
        synthesis_runner=runner,
        jev_scorer=scorer,
        receipt_path=receipt_path,
        negative_ledger_path=ledger_path,
    )
    assert result["schema_version"] == ORACLE_SCHEMA_VERSION
    assert result["verdict"] == "PASS"
    assert result["effective_n"] == 20
    assert result["orion_minus_placebo_delta"] > 0.5
    assert result["orion_flaw_catch_rate"] == 1.0
    assert result["table2_reliability"]["reliability"] > 0.95
    assert result["bai_racing"]["winner"] is not None
    assert receipt_path.is_file()

    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted["receipt_sha256"] == result["receipt_sha256"]
    assert persisted["verdict"] == "PASS"

    # Falsification record must NOT be written on PASS.
    neg_records = _read_jsonl(ledger_path)
    assert not any(r.get("schema_version") == FALSIFICATION_SCHEMA_VERSION for r in neg_records)


def test_oracle_falsified_when_orion_fails_placebo_or_en_under_20(tmp_path: Path) -> None:
    # Case A: E_n < 20 even when Orion beats Placebo.
    receipt_a = tmp_path / "receipt_a.json"
    ledger_a = tmp_path / "ledger_a.jsonl"
    res_a = run_persona_oracle_probe(
        cases=DEFAULT_SEEDED_FLAW_CASES[:10],
        synthesis_runner=lambda arm, case, sp, up: f"{arm.arm_id} analysis of {case.case_id}",
        jev_scorer=lambda arm, case, txt: 0.95 if arm.arm_id == "arm_orion" else 0.30,
        receipt_path=receipt_a,
        negative_ledger_path=ledger_a,
    )
    assert res_a["verdict"] == "FALSIFIED"
    assert res_a["effective_n"] == 10
    assert any("insufficient_effective_n" in r for r in res_a["falsification_reasons"])
    neg_a = _read_jsonl(ledger_a)
    assert len(neg_a) >= 1
    assert neg_a[-1]["verdict"] == "FALSIFIED"
    assert neg_a[-1]["schema_version"] == FALSIFICATION_SCHEMA_VERSION

    # Case B: E_n == 20 but Orion fails to beat Placebo (+++++).
    receipt_b = tmp_path / "receipt_b.json"
    ledger_b = tmp_path / "ledger_b.jsonl"
    res_b = run_persona_oracle_probe(
        synthesis_runner=lambda arm, case, sp, up: f"{arm.arm_id} analysis of {case.case_id}",
        jev_scorer=lambda arm, case, txt: 0.50 if arm.arm_id == "arm_orion" else 0.75,
        receipt_path=receipt_b,
        negative_ledger_path=ledger_b,
    )
    assert res_b["verdict"] == "FALSIFIED"
    assert res_b["effective_n"] == 20
    assert any("orion_did_not_beat_placebo" in r for r in res_b["falsification_reasons"])
    neg_b = _read_jsonl(ledger_b)
    assert neg_b[-1]["verdict"] == "FALSIFIED"
    assert neg_b[-1]["orion_minus_placebo_delta"] < 0.0


def test_cli_cell_discovery_and_honest_offline_falsification(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = get_command_spec("persona-race")
    assert spec is not None
    assert spec.name == "persona-race"

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)

    receipt_path = tmp_path / "cli_receipt.json"
    ledger_path = tmp_path / "cli_neg.jsonl"
    args = parser.parse_args(
        [
            "persona-race",
            "--repo-root",
            str(tmp_path),
            "--receipt-path",
            str(receipt_path),
            "--negative-ledger-path",
            str(ledger_path),
            "--json",
        ]
    )
    rc = cmd_persona_race(args)
    assert rc == 1  # Honest non-zero exit when offline/E_n=0 -> FALSIFIED
    out = json.loads(capsys.readouterr().out)
    assert out["verdict"] == "FALSIFIED"
    assert out["effective_n"] == 0
    assert receipt_path.is_file()
    neg = _read_jsonl(ledger_path)
    assert neg[-1]["verdict"] == "FALSIFIED"
