"""Behavioral tests for EH-2 #8758 Strangler-Fig extractions.

Covers:
1. Direct behavior of ``fractalpus.budget.ledger_rollup_cell`` and parity with
   ``fractalpus.budget.ledger.aggregate_token_cost_and_burn_rate``.
2. Direct behavior of ``fractalpus.rsi.scar_pattern_cell`` and re-export parity
   with ``fractalpus.rsi.scar_compiler``.
3. Standalone / zero-circular-import checks (AST + isolated spec loading).
4. Strict domain separation (budget cell skips RSI; scar cell skips budget).
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.budget import ledger as budget_ledger
from fractalpus.budget import ledger_rollup_cell
from fractalpus.rsi import scar_compiler, scar_pattern_cell

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BUDGET_CELL_PATH = _REPO_ROOT / "fractalpus" / "budget" / "ledger_rollup_cell.py"
_SCAR_CELL_PATH = _REPO_ROOT / "fractalpus" / "rsi" / "scar_pattern_cell.py"


def _imported_modules(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def _load_module_isolated(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ledger_rollup_cell_imports_and_domain_isolation() -> None:
    imports = _imported_modules(_BUDGET_CELL_PATH)
    assert not any(m.startswith("fractalpus.budget.ledger") for m in imports)
    assert not any(m.startswith("fractalpus.rsi") for m in imports)

    isolated = _load_module_isolated("_isolated_ledger_rollup_cell", _BUDGET_CELL_PATH)
    assert callable(isolated.aggregate_token_cost_and_burn_rate)
    assert callable(isolated._find_budget_ledger_s0_binary)


def test_scar_pattern_cell_imports_and_domain_isolation() -> None:
    imports = _imported_modules(_SCAR_CELL_PATH)
    assert not any(m.startswith("fractalpus.rsi.scar_compiler") for m in imports)
    assert not any(m.startswith("fractalpus.budget") for m in imports)

    isolated = _load_module_isolated("_isolated_scar_pattern_cell", _SCAR_CELL_PATH)
    assert callable(isolated._infer_pattern)
    assert callable(isolated._glob_match)
    assert callable(isolated._resolve_finding_scope)


def test_ledger_rollup_coercion_handles_invalid_bool_and_negative_values() -> None:
    assert ledger_rollup_cell._coerce_non_neg_int(42) == 42
    assert ledger_rollup_cell._coerce_non_neg_int("17") == 17
    assert ledger_rollup_cell._coerce_non_neg_int(-5) == 0
    assert ledger_rollup_cell._coerce_non_neg_int(True) == 0
    assert ledger_rollup_cell._coerce_non_neg_int("not-an-int") == 0
    assert ledger_rollup_cell._coerce_non_neg_int(None) == 0

    assert ledger_rollup_cell._coerce_non_neg_float(1.25) == 1.25
    assert ledger_rollup_cell._coerce_non_neg_float("0.5") == 0.5
    assert ledger_rollup_cell._coerce_non_neg_float(-0.1) == 0.0
    assert ledger_rollup_cell._coerce_non_neg_float(True) == 0.0
    assert ledger_rollup_cell._coerce_non_neg_float(float("nan")) == 0.0
    assert ledger_rollup_cell._coerce_non_neg_float(float("inf")) == 0.0
    assert ledger_rollup_cell._coerce_non_neg_float("bad") == 0.0


def test_ledger_rollup_window_tiers_anomalies_and_ledger_parity() -> None:
    now_ts = 2_000.0
    events = [
        {
            "provider": "typesafe_jev",
            "input_tokens": 1000,
            "output_tokens": 50,
            "cached_tokens": 200,
            "cost_usd": 0.25,
            "cache_savings_usd": 0.05,
            "latency_ms": 120.0,
            "ts": now_ts - 60.0,
        },
        {
            "provider": "openrouter",
            "tier": "s2a",
            "input_tokens": 500,
            "output_tokens": 100,
            "realized_spend_usd": 0.75,
            "latency_ms": 280.0,
            "timestamp": now_ts - 120.0,
        },
        {
            "source": "blood_s0",
            "input_tokens": -10,
            "output_tokens": True,
            "cost_usd": 0.0,
            "latency_ms": 10.0,
            "ts": now_ts - 500.0,
        },
        {
            "provider": "openrouter",
            "cost_usd": 5.0,
            "ts": now_ts - 1000.0,
        },
        "not-a-mapping",  # type: ignore[list-item]
    ]

    direct = ledger_rollup_cell.aggregate_token_cost_and_burn_rate(
        events,
        now_ts=now_ts,
        burn_rate_window_seconds=300.0,
        burn_rate_alert_usd_per_hour=10.0,
        burn_rate_spike_multiplier=3.0,
        baseline_usd_per_hour=2.0,
        force_python=True,
    )
    delegated = budget_ledger.aggregate_token_cost_and_burn_rate(
        events,
        now_ts=now_ts,
        burn_rate_window_seconds=300.0,
        burn_rate_alert_usd_per_hour=10.0,
        burn_rate_spike_multiplier=3.0,
        baseline_usd_per_hour=2.0,
        force_python=True,
    )

    assert direct == delegated
    assert direct["ok"] is True
    assert direct["engine"] == "python_fallback"
    assert direct["total_events"] == 4
    assert direct["total_input_tokens"] == 1500
    assert direct["total_output_tokens"] == 150
    assert direct["total_cached_tokens"] == 200
    assert direct["total_cost_usd"] == 6.0
    assert direct["total_cache_savings_usd"] == 0.05
    assert direct["window_events"] == 2
    assert direct["window_cost_usd"] == 1.0
    assert direct["burn_rate_usd_per_hour"] == 12.0
    assert direct["burn_rate_anomaly"] is True
    assert direct["anomaly_reason"] == "threshold_and_spike_exceeded"
    assert direct["spike_ratio"] == 6.0
    assert direct["hosted_jev_cost_usd"] == 0.25
    assert direct["openrouter_cost_usd"] == 5.75
    assert direct["s0_blood_cost_usd"] == 0.0


def test_ledger_rollup_threshold_only_spike_only_and_normal_reasons() -> None:
    now_ts = 1_000.0
    base_event = [{"provider": "openrouter", "cost_usd": 1.0, "ts": now_ts - 10.0}]

    threshold_only = ledger_rollup_cell.aggregate_token_cost_and_burn_rate(
        base_event,
        now_ts=now_ts,
        burn_rate_window_seconds=300.0,
        burn_rate_alert_usd_per_hour=10.0,
        burn_rate_spike_multiplier=10.0,
        baseline_usd_per_hour=2.0,
        force_python=True,
    )
    assert threshold_only["anomaly_reason"] == "threshold_exceeded"

    spike_only = ledger_rollup_cell.aggregate_token_cost_and_burn_rate(
        base_event,
        now_ts=now_ts,
        burn_rate_window_seconds=300.0,
        burn_rate_alert_usd_per_hour=50.0,
        burn_rate_spike_multiplier=2.0,
        baseline_usd_per_hour=3.0,
        force_python=True,
    )
    assert spike_only["anomaly_reason"] == "spike_exceeded"

    normal = ledger_rollup_cell.aggregate_token_cost_and_burn_rate(
        base_event,
        now_ts=now_ts,
        burn_rate_window_seconds=300.0,
        burn_rate_alert_usd_per_hour=50.0,
        burn_rate_spike_multiplier=5.0,
        baseline_usd_per_hour=10.0,
        force_python=True,
    )
    assert normal["burn_rate_anomaly"] is False
    assert normal["anomaly_reason"] == "none"


def test_ledger_s0_binary_discovery_env_disable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_BUDGET_LEDGER_S0_BIN", "disabled")
    assert ledger_rollup_cell._find_budget_ledger_s0_binary() is None
    assert budget_ledger._find_budget_ledger_s0_binary() is None


def test_scar_pattern_cell_ast_predicates_and_reexport_parity() -> None:
    code = (
        "from typing import TYPE_CHECKING\n"
        "import os\n"
        "import subprocess\n"
        "if TYPE_CHECKING:\n"
        "    import typing_only_mod\n"
        "try:\n"
        "    import optional_mod\n"
        "except ImportError:\n"
        "    pass\n"
        "def f():\n"
        "    import lazy_mod\n"
        "    try:\n"
        "        subprocess.run(['echo', 'hi'], shell=True)\n"
        "    except:\n"
        "        pass\n"
        "    assert False\n"
    )
    source = scar_pattern_cell._PythonSource(code)

    assert list(source.matches("ast:import:os")) == [2]
    assert list(source.matches("ast:import:typing_only_mod")) == []
    assert list(source.matches("ast:import:optional_mod")) == []
    assert list(source.matches("ast:import:lazy_mod")) == []
    assert list(source.matches("ast:bare_except")) == [14]
    assert list(source.matches("ast:except_pass")) == [8, 14]
    assert list(source.matches("ast:assert_false")) == [16]
    assert list(source.matches("ast:call:subprocess.run:kwarg_true:shell")) == [13]
    missing_cf = "ast:call:subprocess.run:missing_kwarg:creationflags"
    assert list(source.matches(missing_cf)) == [13]

    assert scar_compiler._PythonSource is scar_pattern_cell._PythonSource
    assert scar_compiler._infer_pattern is scar_pattern_cell._infer_pattern
    assert scar_compiler._glob_match is scar_pattern_cell._glob_match
    assert (
        scar_compiler._resolve_finding_scope
        is scar_pattern_cell._resolve_finding_scope
    )
    assert scar_compiler._invalid_pattern is scar_pattern_cell._invalid_pattern


def test_scar_pattern_cell_infer_pattern_and_matches() -> None:
    assert (
        scar_pattern_cell._infer_pattern(
            "subprocess.run(['x'], shell=True)", "", "python"
        )
        == "ast:call:subprocess.run:kwarg_true:shell"
    )
    assert (
        scar_pattern_cell._infer_pattern(
            "subprocess.run(['x'])",
            "missing creationflags causes window flash",
            "python",
        )
        == "ast:call:subprocess.run:missing_kwarg:creationflags"
    )
    assert (
        scar_pattern_cell._infer_pattern(
            "try:\n    x()\nexcept:\n    pass\n", "", "python"
        )
        == "ast:bare_except"
    )
    assert (
        scar_pattern_cell._infer_pattern(
            "import fractalpus\n", "hook eager import", "python"
        )
        == "ast:import:fractalpus"
    )
    assert (
        scar_pattern_cell._infer_pattern(
            "subprocess.run(['x'], creationflags=0)", "creationflags", "python"
        )
        == ""
    )
    assert scar_pattern_cell._infer_pattern(
        "FORBIDDEN_SECRET_TOKEN", "", "generic"
    ) == (r"(?<!\w)FORBIDDEN_SECRET_TOKEN(?!\w)")

    rule = SimpleNamespace(
        kind="ast_predicate",
        pattern_or_ast_predicate="ast:assert_false",
    )
    assert list(scar_pattern_cell._matches(rule, "x = 1\nassert False\n")) == [2]


def test_scar_pattern_cell_glob_normalization_scope_and_validation() -> None:
    assert scar_pattern_cell._collapse_posix_parts("a/b/../c/./d") == ["a", "c", "d"]
    assert scar_pattern_cell._collapse_posix_parts("../escape") is None
    assert (
        scar_pattern_cell._normalize_single_glob("./fractalpus\\rsi\\scar.py:12:3")
        == "fractalpus/rsi/scar.py"
    )
    assert scar_pattern_cell._normalize_single_glob("../outside.py") is None

    assert scar_pattern_cell._glob_match("fractalpus/rsi/a.py", "fractalpus/**/*.py")
    assert scar_pattern_cell._glob_match("fractalpus/a.py", "fractalpus/**/*.py")
    assert not scar_pattern_cell._glob_match("tests/a.py", "fractalpus/**/*.py")

    globs, resolved = scar_pattern_cell._resolve_finding_scope(
        {"affected_globs": ["fractalpus/budget/*.py", "./fractalpus/rsi/*.py"]}
    )
    assert resolved is True
    assert globs == ["fractalpus/budget/*.py", "fractalpus/rsi/*.py"]

    redacted_globs, redacted_resolved = scar_pattern_cell._resolve_finding_scope(
        {"title": "Bad path <REDACTED_PATH>", "affected_globs": ["fractalpus/*.py"]}
    )
    assert redacted_globs == []
    assert redacted_resolved is False

    inverted_rule = SimpleNamespace(
        pattern_or_ast_predicate="ast:import:fractalpus",
        language="python",
        severity="P1",
        kind="ast_predicate",
        affected_globs=["fractalpus/hooks/*.py"],
    )
    assert (
        scar_pattern_cell._invalid_pattern(inverted_rule)
        == "self-package ast:import inversion"
    )

    valid_rule = SimpleNamespace(
        pattern_or_ast_predicate="ast:bare_except",
        language="python",
        severity="P1",
        kind="ast_predicate",
        affected_globs=["fractalpus/rsi/*.py"],
    )
    assert scar_pattern_cell._invalid_pattern(valid_rule) == ""
