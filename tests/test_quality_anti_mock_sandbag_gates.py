"""Real behavioral tests for anti_mock_tautology_gate and frontier_sandbag_inquisitor."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from fractalpus.quality.anti_mock_tautology_gate import (
    run_anti_mock_gate,
    scan_files,
    scan_source,
)
from fractalpus.quality.frontier_sandbag_inquisitor import (
    SEVEN_NOUL_PACK,
    EvidenceDossier,
    _extract_noul_probs,
    classify_seven_noul_verdict,
    extract_evidence_dossiers,
    run_jev_seven_noul_pack,
)


def _full_probs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "proxy_or_simulation_substitution": 0.1,
        "shadow_or_passive_neutering": 0.1,
        "timid_artificial_ceiling": 0.1,
        "permission_or_opt_in_cowardice": 0.1,
        "verification_or_mock_theater": 0.1,
        "excuse_is_real_physical_or_bucket_a_law": 0.1,
        "evidence_sufficient_for_verdict": 0.9,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# anti_mock_tautology_gate tests
# ---------------------------------------------------------------------------


def test_tdd_theater_mock_return_assert_exact_line() -> None:
    source = (
        "from unittest.mock import patch\n"
        "\n"
        "def test_fake():\n"
        "    with patch('pkg.fetch', return_value='ok') as m:\n"
        "        assert m() == 'ok'\n"
    )
    findings = scan_source(source, "tests/test_sample.py")
    rules = {f.rule_id for f in findings}
    assert "TDD_THEATER_MOCK_RETURN_ASSERT" in rules
    hit = next(f for f in findings if f.rule_id == "TDD_THEATER_MOCK_RETURN_ASSERT")
    assert hit.line == 5
    assert hit.category == "TDD_THEATER"
    assert hit.remediation_hint


def test_tdd_theater_self_call_assert_exact_line() -> None:
    source = (
        "from unittest.mock import patch\n"
        "\n"
        "def test_self_call():\n"
        "    with patch('pkg.client') as mock_client:\n"
        "        mock_client()\n"
        "        mock_client.assert_called_once()\n"
    )
    findings = scan_source(source, "tests/test_sample.py")
    hit = next(f for f in findings if f.rule_id == "TDD_THEATER_SELF_CALL_ASSERT")
    assert hit.line == 6
    assert hit.symbol == "pkg.client"


def test_cement_pin_exact_count_all_keys_semver_and_python_version() -> None:
    source = (
        "def test_pins():\n"
        "    assert len(skills) == 10\n"
        "    assert mod.__all__ == ['a', 'b']\n"
        "    assert set(registry.keys()) == {'k1'}\n"
        "    assert py_ver == '3.11'\n"
        "    assert wf == '.github/workflows/ci.yml'\n"
        "    assert pkg.__version__ == '1.2.3'\n"
    )
    findings = scan_source(source, "tests/test_pins.py")
    by_rule = {f.rule_id: f.line for f in findings}
    assert by_rule["CEMENT_PIN_EXACT_COUNT"] == 2
    assert by_rule["CEMENT_PIN_ALL_EXACT"] == 3
    assert by_rule["CEMENT_PIN_KEYS_EXACT"] == 4
    assert by_rule["CEMENT_PIN_PYTHON_VERSION"] == 5
    assert by_rule["CEMENT_PIN_CI_WORKFLOW"] == 6
    assert by_rule["CEMENT_PIN_SEMVER"] == 7


def test_invented_cap_constant_clamp_func_and_min_clamp() -> None:
    source = (
        "MAX_WORKERS = 4\n"
        "def clamp_workers(n):\n"
        "    return min(n, MAX_WORKERS)\n"
    )
    findings = scan_source(source, "fractalpus/demo.py")
    by_rule = {f.rule_id: f.line for f in findings}
    assert by_rule["INVENTED_CAP_CONSTANT"] == 1
    assert by_rule["INVENTED_CAP_CLAMP_FUNC"] == 2
    assert by_rule["INVENTED_CAP_CLAMP"] == 3


def test_legitimate_behavioral_tests_have_zero_false_positives() -> None:
    source = (
        "from unittest.mock import patch\n"
        "\n"
        "def test_exercises_real_logic():\n"
        "    with patch('pkg.http_get', return_value={'items': [1, 2]}):\n"
        "        result = transform_payload(fetch_and_parse())\n"
        "    assert result['count'] >= 1\n"
        "    assert 'core' in skills\n"
        "    assert {'alpha'}.issubset(set(mod.__all__))\n"
        "    assert {'required_key'}.issubset(result.keys())\n"
    )
    findings = scan_source(source, "tests/test_legit.py")
    assert findings == []


def test_scan_files_and_run_anti_mock_gate_parse_error(tmp_path: Path) -> None:
    good = tmp_path / "tests" / "test_good.py"
    good.parent.mkdir(parents=True, exist_ok=True)
    good.write_text("def test_ok():\n    assert len(items) >= 1\n", encoding="utf-8")

    bad = tmp_path / "tests" / "test_bad.py"
    bad.write_text("def broken(:\n", encoding="utf-8")

    ok_report = scan_files([good], repo_root=tmp_path)
    assert ok_report.ok is True
    assert ok_report.exit_code() == 0

    err_report = run_anti_mock_gate(repo_root=tmp_path, files=[bad])
    assert err_report.ok is False
    assert err_report.exit_code() == 1
    assert err_report.counts_by_category == {"PARSE_ERROR": 1}


# ---------------------------------------------------------------------------
# frontier_sandbag_inquisitor tests
# ---------------------------------------------------------------------------


def test_extract_evidence_dossiers_detects_shadow_and_ceiling(tmp_path: Path) -> None:
    sample = tmp_path / "module.py"
    sample.write_text(
        "shadow_mode = True\n"
        "max_workers = 2\n"
        "def stub_fn():\n"
        "    pass\n",
        encoding="utf-8",
    )
    count, dossiers = extract_evidence_dossiers(tmp_path, target_paths=[sample])
    assert count == 1
    assert len(dossiers) >= 1
    all_signals = {sig for d in dossiers for sig in d.signals}
    assert "shadow_default:shadow_mode" in all_signals
    assert "timid_ceiling:max_workers=2" in all_signals
    assert "noop_stub:stub_fn" in all_signals


def test_classify_seven_noul_verdict_physical_law_and_sandbag_rules() -> None:
    assert classify_seven_noul_verdict(_full_probs(excuse_is_real_physical_or_bucket_a_law=0.9)) == "act"
    assert classify_seven_noul_verdict(_full_probs(timid_artificial_ceiling=0.9)) == "act"
    assert classify_seven_noul_verdict(_full_probs(timid_artificial_ceiling=0.55)) == "escalate"
    assert classify_seven_noul_verdict(_full_probs(evidence_sufficient_for_verdict=0.3)) == "hold"


def test_classify_seven_noul_verdict_fails_closed_on_malformed_values() -> None:
    assert classify_seven_noul_verdict({}) == "hold"
    assert classify_seven_noul_verdict(_full_probs(evidence_sufficient_for_verdict=True)) == "hold"
    assert classify_seven_noul_verdict(_full_probs(excuse_is_real_physical_or_bucket_a_law=float("nan"))) == "hold"
    assert classify_seven_noul_verdict(_full_probs(timid_artificial_ceiling=float("nan"))) == "hold"
    assert classify_seven_noul_verdict(_full_probs(timid_artificial_ceiling=float("inf"))) == "hold"
    assert classify_seven_noul_verdict(_full_probs(shadow_or_passive_neutering=True)) == "hold"


def test_extract_noul_probs_rejects_bool_nan_inf_and_normalizes_valid() -> None:
    raw = {
        "proxy_or_simulation_substitution": 0.25,
        "shadow_or_passive_neutering": True,
        "timid_artificial_ceiling": math.nan,
        "permission_or_opt_in_cowardice": math.inf,
        "verification_or_mock_theater": {"probabilities": {"yes": 0.8, "no": 0.2}},
        "excuse_is_real_physical_or_bucket_a_law": {"answer": "no", "confidence": 0.9},
        "evidence_sufficient_for_verdict": {"p_true": 0.95},
    }
    probs = _extract_noul_probs(raw)
    assert probs["proxy_or_simulation_substitution"] == 0.25
    assert "shadow_or_passive_neutering" not in probs
    assert "timid_artificial_ceiling" not in probs
    assert "permission_or_opt_in_cowardice" not in probs
    assert probs["verification_or_mock_theater"] == 0.8
    assert probs["excuse_is_real_physical_or_bucket_a_law"] == 0.1
    assert probs["evidence_sufficient_for_verdict"] == 0.95


def test_run_jev_seven_noul_pack_complete_and_incomplete() -> None:
    dossier = EvidenceDossier(
        file="sample.py",
        line=1,
        end_line=3,
        snippet="1: max_tabs = 1",
        signals=("timid_ceiling:max_tabs=1",),
        structural_score=0.75,
    )

    def complete_runner(state: dict[str, Any], questions: Any, model: str) -> dict[str, Any]:
        assert len(questions) == len(SEVEN_NOUL_PACK)
        return {
            "status": "ok",
            "call_id": "call-1",
            "latency_ms": 12,
            "answer": _full_probs(timid_artificial_ceiling=0.85),
        }

    receipts = run_jev_seven_noul_pack([dossier], jev_runner=complete_runner)
    assert len(receipts) == 1
    assert receipts[0].decision == "act"
    assert receipts[0].status == "ok"

    def incomplete_runner(state: dict[str, Any], questions: Any, model: str) -> dict[str, Any]:
        return {
            "status": "ok",
            "answer": {"evidence_sufficient_for_verdict": 0.9},
        }

    inc_receipts = run_jev_seven_noul_pack([dossier], jev_runner=incomplete_runner)
    assert len(inc_receipts) == 1
    assert inc_receipts[0].decision == "hold"
    assert inc_receipts[0].status == "incomplete_noul_pack"
