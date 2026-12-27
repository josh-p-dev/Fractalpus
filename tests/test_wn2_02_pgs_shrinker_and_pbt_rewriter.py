"""Behavioral tests for PGS counterexample shrinker & TDD-theater-to-PBT rewriter."""

from __future__ import annotations

import ast
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import types
from typing import Any

import pytest

from fractalpus.effective_work import evaluate_decision_effect_gates
from fractalpus.neuro_pbt import (
    PBTRewriteResult,
    PGSShrinkResult,
    ShrinkBudget,
    ShrinkMetric,
    TheaterAuditReport,
    TheaterFinding,
    compute_shrink_metric,
    detect_tdd_theater,
    pgs_shrink,
    pgs_shrink_python_ast,
    rewrite_test_source,
    rewrite_theater_test,
)
from fractalpus.octopus_ledger import read_ledger_events


@pytest.fixture(autouse=True)
def _isolated_ops_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep every ledger write inside a per-test temporary .ops directory."""
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    return ops_dir


# ---------------------------------------------------------------------------
# 1. Multi-type PGS delta-debugging & JSON safety
# ---------------------------------------------------------------------------


def test_pgs_shrink_multi_field_dict_drops_irrelevant_keys() -> None:
    payload: dict[str, Any] = {
        "noise_a": [1, 2, 3, 4, 5],
        "noise_b": "unrelated padding string",
        "meta": {"trace": True, "tags": ["x", "y", "z"]},
        "target": 247,
        "extra": None,
    }

    def predicate(val: Any) -> bool:
        return isinstance(val, dict) and isinstance(val.get("target"), int) and val["target"] >= 10

    res = pgs_shrink(payload, predicate, record_telemetry=False)
    assert isinstance(res, PGSShrinkResult)
    assert res.shrunk is True
    assert res.minimal_counterexample == {"target": 10}
    assert res.minimal_metric < res.original_metric
    assert res.elapsed_ms < 50.0
    serialized = json.dumps(res.to_dict(), allow_nan=False)
    assert '"minimal_counterexample"' in serialized


def test_pgs_shrink_list_tuple_and_set() -> None:
    list_res = pgs_shrink(
        [100, -50, 25, 13, 8, 99, 0, 7],
        lambda xs: isinstance(xs, list) and sum(xs) >= 10,
        record_telemetry=False,
    )
    assert list_res.shrunk is True
    assert sum(list_res.minimal_counterexample) >= 10
    assert len(list_res.minimal_counterexample) == 1
    assert list_res.minimal_counterexample == [10]
    assert list_res.minimal_metric < list_res.original_metric
    assert list_res.elapsed_ms < 50.0

    tuple_res = pgs_shrink(
        (50, 40, 30, 20, 10),
        lambda xs: isinstance(xs, tuple) and len(xs) >= 2 and xs[-1] > 0,
        record_telemetry=False,
    )
    assert tuple_res.shrunk is True
    assert isinstance(tuple_res.minimal_counterexample, tuple)
    assert len(tuple_res.minimal_counterexample) == 2
    assert tuple_res.minimal_counterexample[-1] == 1
    assert tuple_res.minimal_metric < tuple_res.original_metric
    assert tuple_res.elapsed_ms < 50.0

    set_res = pgs_shrink(
        {1, 2, 3, 4, 5, 10, 20, 30},
        lambda s: isinstance(s, set) and any(x >= 5 for x in s),
        record_telemetry=False,
    )
    assert set_res.shrunk is True
    assert isinstance(set_res.minimal_counterexample, set)
    assert set_res.minimal_counterexample == {5}
    assert set_res.minimal_metric < set_res.original_metric
    assert set_res.elapsed_ms < 50.0
    json.dumps(set_res.to_dict(), allow_nan=False)


def test_pgs_shrink_string_bytes_and_scalars() -> None:
    str_res = pgs_shrink(
        "zzzz__BOOM__padding_text_12345",
        lambda s: isinstance(s, str) and len(s) >= 4,
        record_telemetry=False,
    )
    assert str_res.shrunk is True
    assert len(str_res.minimal_counterexample) == 4
    assert str_res.minimal_metric < str_res.original_metric
    assert str_res.elapsed_ms < 50.0

    bytes_res = pgs_shrink(
        b"abcdef0123456789",
        lambda b: isinstance(b, bytes) and len(b) >= 3,
        record_telemetry=False,
    )
    assert bytes_res.shrunk is True
    assert len(bytes_res.minimal_counterexample) == 3
    assert bytes_res.minimal_metric < bytes_res.original_metric
    assert bytes_res.elapsed_ms < 50.0
    json.dumps(bytes_res.to_dict(), allow_nan=False)

    int_res = pgs_shrink(
        -987654,
        lambda n: isinstance(n, int) and not isinstance(n, bool) and abs(n) >= 42,
        record_telemetry=False,
    )
    assert int_res.shrunk is True
    assert int_res.minimal_counterexample == 42
    assert int_res.minimal_metric < int_res.original_metric
    assert int_res.elapsed_ms < 50.0

    float_res = pgs_shrink(
        1234.5678,
        lambda x: isinstance(x, float) and math.isfinite(x) and x >= 1.5,
        record_telemetry=False,
    )
    assert float_res.shrunk is True
    assert float_res.minimal_counterexample >= 1.5
    assert float_res.minimal_metric < float_res.original_metric
    assert float_res.elapsed_ms < 50.0

    bool_res = pgs_shrink(True, lambda b: isinstance(b, bool), record_telemetry=False)
    assert bool_res.shrunk is True
    assert bool_res.minimal_counterexample is False
    assert bool_res.minimal_metric < bool_res.original_metric


def test_pgs_shrink_nested_json_and_non_finite_serialization() -> None:
    nested: dict[str, Any] = {
        "header": {"version": 9, "flags": ["alpha", "beta", "gamma"]},
        "items": [
            {"id": 1, "weight": 0.1, "note": "ok"},
            {"id": 2, "weight": 50.5, "note": "heavy_item"},
            {"id": 3, "weight": 0.2, "note": "ok"},
        ],
        "unused": {"deep": {"a": [1, 2, 3]}},
    }

    def predicate(val: Any) -> bool:
        return (
            isinstance(val, dict)
            and isinstance(val.get("items"), list)
            and any(
                isinstance(it, dict)
                and isinstance(it.get("weight"), (int, float))
                and not isinstance(it.get("weight"), bool)
                and it["weight"] > 10
                for it in val["items"]
            )
        )

    res = pgs_shrink(nested, predicate, record_telemetry=False)
    assert res.shrunk is True
    assert res.minimal_metric < res.original_metric
    assert "items" in res.minimal_counterexample
    assert "header" not in res.minimal_counterexample
    assert "unused" not in res.minimal_counterexample
    assert len(res.minimal_counterexample["items"]) == 1
    item = res.minimal_counterexample["items"][0]
    assert "weight" in item
    assert "id" not in item
    assert "note" not in item
    assert res.elapsed_ms < 50.0
    json.dumps(res.to_dict(), allow_nan=False)

    nan_res = pgs_shrink(float("nan"), lambda x: isinstance(x, float), record_telemetry=False)
    serialized = json.dumps(nan_res.to_dict(), allow_nan=False)
    assert isinstance(serialized, str)


# ---------------------------------------------------------------------------
# 2. Lexicographic ShrinkMetric ordering invariant
# ---------------------------------------------------------------------------


def test_shrink_metric_lexicographic_ordering() -> None:
    m_small_node = compute_shrink_metric({"a": 99999})
    m_larger_node = compute_shrink_metric({"a": 0, "b": 0})
    assert isinstance(m_small_node, ShrinkMetric)
    assert m_small_node < m_larger_node
    assert m_small_node.as_tuple() < m_larger_node.as_tuple()

    # Deeper structure with same node count should rank higher if depth > other depth.
    m_flat = ShrinkMetric(node_count=4, depth=1, magnitude_score=100.0)
    m_deep = ShrinkMetric(node_count=4, depth=2, magnitude_score=0.0)
    assert m_flat < m_deep

    # Equal node_count and depth ordered by magnitude_score.
    assert ShrinkMetric(1, 0, 2.0) < ShrinkMetric(1, 0, 3.0)


def test_pgs_shrink_step_strictly_decreases_metric_when_key_dropped() -> None:
    original = {"irrelevant_1": 100, "irrelevant_2": "xyz", "req": [1, 2, 50]}
    res = pgs_shrink(
        original,
        lambda d: isinstance(d, dict) and isinstance(d.get("req"), list) and max(d["req"], default=0) >= 20,
        record_telemetry=False,
    )
    assert res.shrunk is True
    assert res.shrink_steps >= 1
    assert res.minimal_metric < res.original_metric
    assert res.minimal_counterexample == {"req": [20]}


# ---------------------------------------------------------------------------
# 3. Bounded evaluation budgets
# ---------------------------------------------------------------------------


def test_pgs_shrink_respects_max_evals_and_max_steps() -> None:
    big = list(range(1, 101))

    eval_budget = ShrinkBudget(max_evals=5, max_steps=100, time_budget_ms=5000.0)
    res_eval = pgs_shrink(
        big,
        lambda xs: isinstance(xs, list) and len(xs) >= 1 and sum(xs) >= 10,
        budget=eval_budget,
        record_telemetry=False,
    )
    assert res_eval.evaluations <= eval_budget.max_evals
    assert res_eval.budget_exhausted is True

    step_budget = ShrinkBudget(max_evals=1000, max_steps=1, time_budget_ms=5000.0)
    res_step = pgs_shrink(
        big,
        lambda xs: isinstance(xs, list) and len(xs) >= 1 and sum(xs) >= 10,
        budget=step_budget,
        record_telemetry=False,
    )
    assert res_step.shrink_steps <= step_budget.max_steps
    assert res_step.budget_exhausted is True


def test_pgs_shrink_respects_time_budget_and_invalid_budgets() -> None:
    def slow_pred(xs: Any) -> bool:
        return isinstance(xs, list) and len(xs) >= 1

    res_zero = pgs_shrink(
        [1, 2, 3, 4, 5],
        slow_pred,
        budget=ShrinkBudget(max_evals=0, max_steps=10, time_budget_ms=50.0),
        record_telemetry=False,
    )
    assert res_zero.evaluations == 0
    assert res_zero.shrunk is False
    assert res_zero.budget_exhausted is True

    with pytest.raises(ValueError):
        ShrinkBudget(max_evals=-1)
    with pytest.raises(ValueError):
        ShrinkBudget(max_steps=-5)
    with pytest.raises(ValueError):
        ShrinkBudget(time_budget_ms=-0.5)

    res_time = pgs_shrink(
        list(range(200)),
        slow_pred,
        budget=ShrinkBudget(max_evals=100000, max_steps=100000, time_budget_ms=0.0),
        record_telemetry=False,
    )
    assert res_time.budget_exhausted is True


# ---------------------------------------------------------------------------
# 4. AST-aware Python code shrinking
# ---------------------------------------------------------------------------


def test_pgs_shrink_python_ast_reduces_bloated_snippet() -> None:
    bloated = textwrap.dedent("""\
        import os
        import sys
        import math

        unused_top = 12345
        another_unused = "hello world"

        def helper(a, b):
            tmp = a + b
            if False:
                return tmp * 999
            return tmp

        x = 10
        y = 20
        z = x / 0
        print("unreachable")
    """)

    def triggers_zero_div(code: str) -> bool:
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return False
        for node in ast.walk(tree):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                if isinstance(node.right, ast.Constant) and node.right.value == 0:
                    return True
        return False

    res = pgs_shrink_python_ast(bloated, triggers_zero_div, record_telemetry=False)
    assert res.shrunk is True
    assert res.minimal_metric < res.original_metric
    ast.parse(res.minimal_counterexample)
    assert triggers_zero_div(res.minimal_counterexample) is True
    assert len(res.minimal_counterexample) < len(bloated)
    assert "import os" not in res.minimal_counterexample
    assert "another_unused" not in res.minimal_counterexample


# ---------------------------------------------------------------------------
# 5. TDD_THEATER detector accuracy & zero false positives
# ---------------------------------------------------------------------------


def test_detect_tdd_theater_flags_all_theater_kinds() -> None:
    theater_source = textwrap.dedent("""\
        from unittest.mock import MagicMock, patch

        def test_mock_only():
            svc = MagicMock()
            svc.compute.return_value = 42
            result = svc.compute(10)
            assert result == 42
            svc.compute.assert_called_once_with(10)

        def test_tautology():
            x = compute_value()
            assert True
            assert 1 == 1
            assert x == x

        def test_cement_pin():
            assert __all__ == ["a", "b"]
            assert len(REGISTRY) == 5
            assert __version__ == "1.0.0"

        def test_empty():
            pass
    """)

    report = detect_tdd_theater(theater_source, filename="sample_theater.py")
    assert isinstance(report, TheaterAuditReport)
    assert report.has_theater is True
    kinds_by_test: dict[str, set[str]] = {}
    for finding in report.findings:
        assert isinstance(finding, TheaterFinding)
        kinds_by_test.setdefault(finding.test_name, set()).add(finding.kind)
        assert finding.lineno >= 1
        assert finding.end_lineno >= finding.lineno
        json.dumps(finding.to_dict(), allow_nan=False)

    assert "mock_tautology" in kinds_by_test["test_mock_only"]
    assert "tautology_assert" in kinds_by_test["test_tautology"]
    assert "cement_pin" in kinds_by_test["test_cement_pin"]
    assert "empty_test" in kinds_by_test["test_empty"]
    assert report.clean_test_names == ()


def test_detect_tdd_theater_zero_false_positives_on_real_tests() -> None:
    clean_source = textwrap.dedent("""\
        import pytest
        from mypkg import encode, decode, normalize, divide

        def test_round_trip():
            raw = "hello"
            assert decode(encode(raw)) == raw

        def test_monotonicity(monkeypatch):
            monkeypatch.setenv("MODE", "strict")
            assert normalize("ab") <= normalize("abc")

        def test_raises_on_zero():
            with pytest.raises(ZeroDivisionError):
                divide(10, 0)
    """)

    report = detect_tdd_theater(clean_source, filename="clean_tests.py")
    assert report.has_theater is False
    assert report.findings == ()
    assert set(report.clean_test_names) == {
        "test_round_trip",
        "test_monotonicity",
        "test_raises_on_zero",
    }


# ---------------------------------------------------------------------------
# 6. Automated rewriter produces executable PGS-shrinking PBT harnesses
# ---------------------------------------------------------------------------


def test_rewrite_theater_executes_against_good_and_buggy_module(tmp_path: Path) -> None:
    good_module_src = textwrap.dedent("""\
        def sort_items(xs: list[int]) -> list[int]:
            return sorted(xs)
    """)
    buggy_module_src = textwrap.dedent("""\
        def sort_items(xs: list[int]) -> list[int]:
            out = list(xs)
            if len(out) >= 2 and out[0] > out[1]:
                return out
            return sorted(out)
    """)
    theater_test_src = textwrap.dedent("""\
        from unittest.mock import MagicMock

        def test_sort_items_mock():
            mod = MagicMock()
            mod.sort_items.return_value = [1, 2, 3]
            out = mod.sort_items([3, 1, 2])
            assert out == [1, 2, 3]
            mod.sort_items.assert_called_once_with([3, 1, 2])
    """)

    result = rewrite_test_source(
        theater_test_src,
        filename="test_sort_target.py",
        target_module_source=good_module_src,
        target_module_name="sample_sort_mod",
        trials=40,
        seed=42,
        record_telemetry=False,
    )
    assert isinstance(result, PBTRewriteResult)
    assert result.syntax_valid is True
    assert result.rewritten_count == 1
    assert "test_sort_items_mock" in result.rewritten_tests
    ast.parse(result.rewritten_source)

    reaudit = detect_tdd_theater(result.rewritten_source, filename="rewritten.py")
    assert reaudit.has_theater is False
    assert reaudit.findings == ()

    base_pythonpath = os.environ.get("PYTHONPATH", "")

    def _run_in_dir(run_dir: Path, mod_src: str) -> subprocess.CompletedProcess[str]:
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "sample_sort_mod.py").write_text(mod_src, encoding="utf-8")
        test_file = run_dir / "test_generated_pbt.py"
        test_file.write_text(result.rewritten_source, encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(run_dir) + os.pathsep + base_pythonpath
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "--noconftest",
                "-p",
                "no:cacheprovider",
                "--rootdir",
                str(run_dir),
                "-o",
                "addopts=",
                str(test_file),
            ],
            cwd=str(run_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    # PASS against correct implementation
    good_run = _run_in_dir(tmp_path / "good", good_module_src)
    assert good_run.returncode == 0, good_run.stdout + good_run.stderr

    # FAIL with PGS-shrunk minimal counterexample against buggy implementation
    bad_run = _run_in_dir(tmp_path / "buggy", buggy_module_src)
    assert bad_run.returncode != 0
    combined = bad_run.stdout + bad_run.stderr
    assert "minimal_counterexample=" in combined


def test_rewrite_theater_without_target_module_source() -> None:
    theater_test_src = textwrap.dedent("""\
        from unittest.mock import patch

        def test_normalize_text_behavior():
            with patch("math.fabs") as mock_fabs:
                mock_fabs.return_value = 3.0
                assert mock_fabs(-3.0) == 3.0
    """)
    audit = detect_tdd_theater(theater_test_src, filename="test_inferred.py")
    assert audit.has_theater is True
    finding = audit.findings[0]

    res = rewrite_theater_test(
        theater_test_src,
        finding,
        target_module_source=None,
        target_module_name=None,
        trials=20,
        seed=7,
        record_telemetry=False,
    )
    assert res.syntax_valid is True
    assert res.rewritten_count == 1
    ast.parse(res.rewritten_source)
    reaudit = detect_tdd_theater(res.rewritten_source, filename="rewritten_inferred.py")
    assert reaudit.has_theater is False


# ---------------------------------------------------------------------------
# 7. Telemetry (DecisionContractV1 & DecisionEffectV1) verification
# ---------------------------------------------------------------------------


def test_shrinker_telemetry_effective_and_noop_invoked(_isolated_ops_dir: Path) -> None:
    res_eff = pgs_shrink(
        {"keep": 100, "drop": "padding"},
        lambda d: isinstance(d, dict) and isinstance(d.get("keep"), int) and d["keep"] >= 5,
        record_telemetry=True,
    )
    assert res_eff.shrunk is True

    res_noop = pgs_shrink(
        1,
        lambda x: False,
        record_telemetry=True,
    )
    assert res_noop.shrunk is False

    events = [
        ev
        for ev in read_ledger_events(ops_dir=_isolated_ops_dir)
        if ev.get("organ_id") == "neuro_pbt.counterexample_shrinker"
    ]
    assert len(events) == 3
    assert (events[0]["event_type"], events[1]["event_type"]) == ("invoked", "effective")
    assert events[0]["execution_id"] == events[1]["execution_id"]

    eff_ev, noop_ev = events[1], events[2]
    eff_gate = evaluate_decision_effect_gates(eff_ev)
    assert eff_gate["effective_state"] == "EFFECTIVE"
    assert eff_gate["gate_failures"] == []
    delta = eff_ev["detail"]["decision_effect"]["behavioral_delta"]
    assert delta["before"] != delta["after"]

    noop_gate = evaluate_decision_effect_gates(noop_ev)
    assert noop_gate["effective_state"] == "INVOKED"
    assert noop_ev["detail"]["decision_effect"]["claimed_state"] == "INVOKED"


def test_rewriter_telemetry_effective_and_clean_invoked(_isolated_ops_dir: Path) -> None:
    theater_src = textwrap.dedent("""\
        def test_empty():
            pass
    """)
    clean_src = textwrap.dedent("""\
        def double(x):
            return x * 2

        def test_real():
            assert double(5) == 10
    """)

    eff_res = rewrite_test_source(theater_src, record_telemetry=True)
    assert eff_res.rewritten_count == 1

    noop_res = rewrite_test_source(clean_src, record_telemetry=True)
    assert noop_res.rewritten_count == 0

    events = [
        ev
        for ev in read_ledger_events(ops_dir=_isolated_ops_dir)
        if ev.get("organ_id") == "neuro_pbt.theater_to_pbt_rewriter"
    ]
    assert len(events) == 3
    assert (events[0]["event_type"], events[1]["event_type"]) == ("invoked", "effective")
    assert events[0]["execution_id"] == events[1]["execution_id"]

    eff_ev, noop_ev = events[1], events[2]
    eff_gate = evaluate_decision_effect_gates(eff_ev)
    assert eff_gate["effective_state"] == "EFFECTIVE"
    assert eff_gate["gate_failures"] == []
    delta = eff_ev["detail"]["decision_effect"]["behavioral_delta"]
    assert delta["before"] != delta["after"]

    noop_gate = evaluate_decision_effect_gates(noop_ev)
    assert noop_gate["effective_state"] == "INVOKED"
    assert noop_ev["detail"]["decision_effect"]["claimed_state"] == "INVOKED"


# ---------------------------------------------------------------------------
# 8. Peer-review regression tests
# ---------------------------------------------------------------------------


def _run_generated_pbt_pytest(
    run_dir: Path,
    module_name: str,
    module_source: str,
    test_source: str,
) -> subprocess.CompletedProcess[str]:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / f"{module_name}.py").write_text(module_source, encoding="utf-8")
    test_file = run_dir / "test_generated_pbt.py"
    test_file.write_text(test_source, encoding="utf-8")
    env = dict(os.environ)
    base_pythonpath = os.environ.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(run_dir) + os.pathsep + base_pythonpath
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--noconftest",
            "-p",
            "no:cacheprovider",
            "--rootdir",
            str(run_dir),
            "-o",
            "addopts=",
            str(test_file),
        ],
        cwd=str(run_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _extract_minimal_counterexample_dict(message: str) -> dict[str, Any]:
    marker = "minimal_counterexample={"
    start = message.index(marker) + len("minimal_counterexample=")
    depth = 0
    end = start
    for idx, ch in enumerate(message[start:], start=start):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = idx + 1
                break
    parsed = ast.literal_eval(message[start:end])
    assert isinstance(parsed, dict)
    return parsed


def test_pgs_shrink_preserves_signed_zero_when_required() -> None:
    neg_only = lambda x: isinstance(x, float) and math.copysign(1.0, x) < 0  # noqa: E731
    res_neg = pgs_shrink(-0.02, neg_only, record_telemetry=False)
    assert res_neg.shrunk is True
    assert isinstance(res_neg.minimal_counterexample, float)
    assert res_neg.minimal_counterexample == 0.0
    assert math.copysign(1.0, res_neg.minimal_counterexample) < 0
    assert neg_only(res_neg.minimal_counterexample) is True
    assert res_neg.minimal_metric < res_neg.original_metric

    res_pos = pgs_shrink(
        -0.02,
        lambda x: isinstance(x, float) and x <= 0.0,
        record_telemetry=False,
    )
    assert res_pos.shrunk is True
    assert res_pos.minimal_counterexample == 0.0
    assert math.copysign(1.0, res_pos.minimal_counterexample) > 0

    res_stay = pgs_shrink(-0.0, neg_only, record_telemetry=False)
    assert res_stay.shrunk is False
    assert res_stay.minimal_counterexample == 0.0
    assert math.copysign(1.0, res_stay.minimal_counterexample) < 0


def test_pgs_shrink_mutating_predicate_preserves_caller_and_metrics() -> None:
    payload = [3, 7]

    def mutating_pred(x: Any) -> bool:
        if not isinstance(x, list) or not x:
            return False
        x.pop()
        return len(x) >= 1

    res = pgs_shrink(payload, mutating_pred, record_telemetry=False)
    assert payload == [3, 7]
    assert res.original_input == [3, 7]
    assert res.original_metric == compute_shrink_metric([3, 7])
    assert res.minimal_metric == compute_shrink_metric(res.minimal_counterexample)
    assert isinstance(res.minimal_counterexample, list)
    assert len(res.minimal_counterexample) >= 2
    assert mutating_pred(list(res.minimal_counterexample)) is True


def test_detect_and_rewrite_preserves_mixed_tautology_with_real_assertion() -> None:
    mixed_src = textwrap.dedent("""\
        def test_price():
            assert True
            assert price(2) == 10
    """)
    audit_mixed = detect_tdd_theater(mixed_src, filename="test_mixed.py")
    assert not any(f.kind == "tautology_assert" for f in audit_mixed.findings)

    res_mixed = rewrite_test_source(mixed_src, filename="test_mixed.py", record_telemetry=False)
    assert res_mixed.rewritten_count == 0
    assert "assert price(2) == 10" in res_mixed.rewritten_source

    pure_src = textwrap.dedent("""\
        def test_only_tautologies():
            assert True
            assert 1 == 1
    """)
    audit_pure = detect_tdd_theater(pure_src, filename="test_pure.py")
    assert any(
        f.test_name == "test_only_tautologies" and f.kind == "tautology_assert"
        for f in audit_pure.findings
    )


def test_rewritten_pbt_shrink_keeps_required_param_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buggy_src = textwrap.dedent("""\
        def sort_scores(items: list[int]) -> list[int]:
            out = list(items)
            if len(out) >= 2 and out[0] > out[1]:
                return out
            return sorted(out)
    """)
    theater_src = textwrap.dedent("""\
        def test_sort_scores():
            pass
    """)
    res = rewrite_test_source(
        theater_src,
        filename="test_sort_scores.py",
        target_module_source=buggy_src,
        target_module_name="buggy_sort_scores_mod",
        trials=60,
        seed=42,
        record_telemetry=False,
    )
    assert res.syntax_valid is True
    assert res.rewritten_count == 1

    mod = types.ModuleType("buggy_sort_scores_mod")
    exec(compile(buggy_src, "buggy_sort_scores_mod.py", "exec"), mod.__dict__)
    monkeypatch.setitem(sys.modules, "buggy_sort_scores_mod", mod)

    ns: dict[str, Any] = {}
    exec(compile(res.rewritten_source, "test_generated_sort_scores.py", "exec"), ns)
    with pytest.raises(AssertionError) as exc_info:
        ns["test_sort_scores"]()

    msg = str(exc_info.value)
    assert "minimal_counterexample=" in msg
    witness = _extract_minimal_counterexample_dict(msg)
    assert witness != {}
    assert "items" in witness
    assert mod.sort_scores(list(witness["items"])) != sorted(witness["items"])


def test_rewrite_unresolved_round_trip_degrades_to_totality() -> None:
    src = textwrap.dedent("""\
        def test_encode():
            pass
    """)
    res = rewrite_test_source(
        src,
        filename="test_encode.py",
        target_module_source=None,
        record_telemetry=False,
    )
    assert res.syntax_valid is True
    assert res.rewritten_count == 1
    assert "round_trip" not in res.invariant_kinds.values()
    assert res.invariant_kinds.get("test_encode") == "totality"
    assert "round_trip" not in res.rewritten_source


def test_rewrite_stale_or_ambiguous_class_method_does_not_overwrite_wrong_test() -> None:
    src = textwrap.dedent("""\
        class TestGood:
            def test_behavior(self):
                assert double(2) == 4

        class TestBad:
            def test_behavior(self):
                pass
    """)
    audit = detect_tdd_theater(src, filename="test_classes.py")
    bad_findings = [f for f in audit.findings if f.test_name == "test_behavior"]
    assert len(bad_findings) == 1
    finding = bad_findings[0]
    assert finding.class_name == "TestBad"

    shifted_src = "\n" + src
    res_shifted = rewrite_theater_test(shifted_src, finding, record_telemetry=False)
    tree = ast.parse(res_shifted.rewritten_source)
    methods_by_class: dict[str, ast.FunctionDef] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "test_behavior":
                    methods_by_class[node.name] = item

    good_segment = ast.get_source_segment(res_shifted.rewritten_source, methods_by_class["TestGood"])
    assert good_segment is not None
    assert "assert double(2) == 4" in good_segment
    if res_shifted.rewritten_count == 1:
        bad_segment = ast.get_source_segment(
            res_shifted.rewritten_source, methods_by_class["TestBad"]
        )
        assert bad_segment is not None
        assert not any(isinstance(stmt, ast.Pass) for stmt in methods_by_class["TestBad"].body)

    stale = TheaterFinding(
        test_name="test_behavior",
        kind="empty_test",
        lineno=99,
        end_lineno=100,
        reason="stale",
        class_name=None,
    )
    res_stale = rewrite_theater_test(shifted_src, stale, record_telemetry=False)
    assert res_stale.rewritten_count == 0
    assert res_stale.rewritten_source == shifted_src


def test_rewritten_length_preservation_catches_inplace_aliasing(tmp_path: Path) -> None:
    bad_mod_src = textwrap.dedent("""\
        def bad_reverse(items: list[int]) -> list[int]:
            items.reverse()
            return items
    """)
    good_mod_src = textwrap.dedent("""\
        def good_reverse(items: list[int]) -> list[int]:
            return list(reversed(items))
    """)

    bad_res = rewrite_test_source(
        "def test_bad_reverse():\n    pass\n",
        filename="test_bad_reverse.py",
        target_module_source=bad_mod_src,
        target_module_name="aliasing_bad_mod",
        trials=40,
        seed=42,
        record_telemetry=False,
    )
    good_res = rewrite_test_source(
        "def test_good_reverse():\n    pass\n",
        filename="test_good_reverse.py",
        target_module_source=good_mod_src,
        target_module_name="aliasing_good_mod",
        trials=40,
        seed=42,
        record_telemetry=False,
    )
    assert bad_res.syntax_valid is True and bad_res.rewritten_count == 1
    assert good_res.syntax_valid is True and good_res.rewritten_count == 1

    bad_run = _run_generated_pbt_pytest(
        tmp_path / "bad_alias", "aliasing_bad_mod", bad_mod_src, bad_res.rewritten_source
    )
    assert bad_run.returncode != 0, bad_run.stdout + bad_run.stderr

    good_run = _run_generated_pbt_pytest(
        tmp_path / "good_alias", "aliasing_good_mod", good_mod_src, good_res.rewritten_source
    )
    assert good_run.returncode == 0, good_run.stdout + good_run.stderr


def test_rewrite_zero_arg_target_preserves_signature(tmp_path: Path) -> None:
    mod_src = textwrap.dedent("""\
        def version() -> int:
            return 1
    """)
    res = rewrite_test_source(
        "def test_version():\n    pass\n",
        filename="test_version.py",
        target_module_source=mod_src,
        target_module_name="zero_arg_version_mod",
        trials=20,
        seed=42,
        record_telemetry=False,
    )
    assert res.syntax_valid is True
    assert res.rewritten_count == 1
    assert "_param_types = {}" in res.rewritten_source

    run = _run_generated_pbt_pytest(
        tmp_path / "zero_arg", "zero_arg_version_mod", mod_src, res.rewritten_source
    )
    assert run.returncode == 0, run.stdout + run.stderr
