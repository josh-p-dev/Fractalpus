"""Behavioral and structural tests for SING-11C (#9773) scar_compiler Strangler-Fig extraction."""

from __future__ import annotations

import ast
import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.rsi import scar_cells, scar_compiler
from fractalpus.rsi.scar_cells import guard_emission, rule_extraction

_REPO_ROOT = Path(__file__).resolve().parents[1]
_FACADE_PATH = _REPO_ROOT / "fractalpus" / "rsi" / "scar_compiler.py"
_CELLS_DIR = _REPO_ROOT / "fractalpus" / "rsi" / "scar_cells"
_RULE_EXTRACTION_PATH = _CELLS_DIR / "rule_extraction.py"
_GUARD_EMISSION_PATH = _CELLS_DIR / "guard_emission.py"
_INIT_PATH = _CELLS_DIR / "__init__.py"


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


def _load_isolated(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)
    return module


def test_facade_loc_reduction() -> None:
    loc = len(_FACADE_PATH.read_text(encoding="utf-8").splitlines())
    assert loc <= 1550, f"Expected scar_compiler.py <= 1550 LOC, got {loc}"


def test_cells_have_no_circular_imports_with_facade() -> None:
    for cell_path in (_INIT_PATH, _RULE_EXTRACTION_PATH, _GUARD_EMISSION_PATH):
        imports = _imported_modules(cell_path)
        assert not any(
            m == "fractalpus.rsi.scar_compiler" or m.startswith("fractalpus.rsi.scar_compiler.")
            for m in imports
        ), f"Circular import to scar_compiler found in {cell_path.name}: {imports}"

    rule_imports = _imported_modules(_RULE_EXTRACTION_PATH)
    assert not any(
        m.startswith("fractalpus.rsi.scar_cells.guard_emission") for m in rule_imports
    ), "rule_extraction must not depend on guard_emission"

    isolated_rule = _load_isolated("_isolated_scar_rule_extraction", _RULE_EXTRACTION_PATH)
    assert callable(isolated_rule.parse_astra_findings)
    assert callable(isolated_rule.extract_structural_facts_s0)

    isolated_guard = _load_isolated("_isolated_scar_guard_emission", _GUARD_EMISSION_PATH)
    assert callable(isolated_guard.synthesize_candidate_rule)
    assert callable(isolated_guard.compile_rule_to_guard_descriptor)


def test_facade_reexport_parity() -> None:
    assert scar_compiler.parse_astra_findings is rule_extraction.parse_astra_findings
    assert scar_compiler.extract_structural_facts_s0 is rule_extraction.extract_structural_facts_s0
    assert scar_compiler.is_autophagy_literal_drift_noise is rule_extraction.is_autophagy_literal_drift_noise
    assert scar_compiler.run_scar_pipeline_3gear is rule_extraction.run_scar_pipeline_3gear
    assert scar_compiler.summarize_scar_s0_receipts is rule_extraction.summarize_scar_s0_receipts
    assert scar_compiler.resolve_wave_id is rule_extraction.resolve_wave_id

    assert scar_compiler.CompiledScarRule is guard_emission.CompiledScarRule
    assert scar_compiler.synthesize_candidate_rule is guard_emission.synthesize_candidate_rule
    assert scar_compiler.self_test_scar_rule is guard_emission.self_test_scar_rule
    assert scar_compiler.compile_rule_to_arrival_tablet is guard_emission.compile_rule_to_arrival_tablet
    assert scar_compiler.compile_rule_to_guard_descriptor is guard_emission.compile_rule_to_guard_descriptor
    assert scar_compiler.prune_compiled_scars_and_guards is guard_emission.prune_compiled_scars_and_guards
    assert scar_compiler.compile_preflight_checks is guard_emission.compile_preflight_checks
    assert scar_compiler.evaluate_compiled_preflight_checks is guard_emission.evaluate_compiled_preflight_checks
    assert scar_compiler.compile_preflight_s0_rule_table is guard_emission.compile_preflight_s0_rule_table
    assert scar_compiler.evaluate_preflight_s0_command is guard_emission.evaluate_preflight_s0_command

    for name in scar_cells.__all__:
        assert hasattr(scar_compiler, name), f"Missing facade re-export: {name}"


def test_parse_synthesize_and_emit_guard_roundtrip(tmp_path: Path) -> None:
    report = (
        "Verdict: FAIL\n\n"
        "## [P0] Findings\n"
        "1. Avoid shell=True in subprocess calls\n"
        "Scope: `src/runner.py`\n"
        "```python\n"
        "subprocess.run(cmd, shell=True)\n"
        "```\n"
    )
    findings = scar_compiler.parse_astra_findings(report, source_pr="#9773")
    assert len(findings) == 1
    assert findings[0]["severity"] == "P0"

    rule = scar_compiler.synthesize_candidate_rule(
        findings[0],
        wave_id="rev99",
        source_pr="#9773",
        created_wave_index=99,
        repo_root=tmp_path,
    )
    assert rule is not None
    assert rule.rule_id.startswith("scar-rule-")
    assert scar_compiler.self_test_scar_rule(rule)["passed"] is True

    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    guard = scar_compiler.compile_rule_to_guard_descriptor(
        rule,
        guard_kind="blood",
        now_utc=now,
    )
    assert guard["active"] is True
    assert guard["guard_kind"] == "blood"
    assert "guard scar_" in guard["blood_guard_expr"]

    ss_guard = scar_compiler.compile_rule_to_guard_descriptor(
        rule,
        guard_kind="smartscript",
        now_utc=now,
    )
    assert ss_guard["active"] is True
    assert ss_guard["smartscript_step"]["on_violation"] == "block"


def test_compile_and_evaluate_end_to_end_via_facade(tmp_path: Path) -> None:
    finding = {
        "verdict": "FAIL",
        "severity": "P0",
        "title": "Unsafe shell=True invocation",
        "reason": "Avoid shell=True",
        "counterexample": "subprocess.run(cmd, shell=True)",
        "affected_paths": ["src/runner.py"],
    }
    res = scar_compiler.compile_scars_from_findings(
        [finding],
        repo_root=tmp_path,
        source_pr="#9773",
        wave_id="rev99",
        created_wave_index=99,
        emit_ledger=False,
        offline=True,
    )
    assert res["promoted_count"] == 1
    assert res["compiled_tablets_count"] == 1

    eval_fail = scar_compiler.evaluate_compiled_scar_rules(
        ["src/runner.py"],
        repo_root=tmp_path,
        current_wave_index=100,
        diff_texts={"src/runner.py": "subprocess.run('ls', shell=True)\n"},
        emit_ledger=False,
    )
    assert eval_fail["passed"] is False
    assert len(eval_fail["violations"]) == 1

    eval_pass = scar_compiler.evaluate_compiled_scar_rules(
        ["src/runner.py"],
        repo_root=tmp_path,
        current_wave_index=100,
        diff_texts={"src/runner.py": "subprocess.run(['ls'], shell=False)\n"},
        emit_ledger=False,
    )
    assert eval_pass["passed"] is True
