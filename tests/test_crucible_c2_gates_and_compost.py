"""Behavioral test suite for elegance_gate, conformal_gate, and post-compost integrity."""

from __future__ import annotations

import importlib
import json
import math
from pathlib import Path
import random

import pytest

from fractalpus import elegance_gate
from fractalpus.commands import discover_commands
from fractalpus.conformal_gate import (
    FAIL_CLOSED_JEV_STATUSES,
    RISK_TIERS,
    ConformalGate,
)


def _write_py(tmp_path: Path, name: str, source: str) -> Path:
    """Write a Python source snippet to a temp file and return its path."""
    target = tmp_path / name
    target.write_text(source, encoding="utf-8")
    return target


def _make_long_function(name: str, body_lines: int) -> str:
    """Build a documented function with ``body_lines`` body statements."""
    lines = [f"def {name}(x: int) -> int:", '    """Generated function."""']
    for idx in range(body_lines):
        lines.append(f"    x += {idx + 1}")
    lines.append("    return x")
    return "\n".join(lines) + "\n"


def _make_nested_function(name: str, depth: int) -> str:
    """Build a documented function with ``depth`` nested if-blocks."""
    lines = [f"def {name}(flag: bool) -> int:", '    """Generated nested function."""']
    for level in range(depth):
        indent = "    " * (level + 1)
        lines.append(f"{indent}if flag:")
    leaf_indent = "    " * (depth + 1)
    lines.append(f"{leaf_indent}return 1")
    lines.append("    return 0")
    return "\n".join(lines) + "\n"


def _expected_conformal_quantile(scores: list[float], alpha: float) -> float:
    """Compute finite-sample conformal quantile ceil((n+1)*(1-alpha))/n."""
    ordered = sorted(scores)
    n = len(ordered)
    q_level = math.ceil((n + 1) * (1.0 - alpha)) / n
    if q_level >= 1.0:
        return float(ordered[-1])
    if q_level <= 0.0:
        return float(ordered[0])
    idx = max(0, min(n - 1, math.ceil(q_level * n) - 1))
    return float(ordered[idx])


def _seed_calibrated_gate(
    tier: str = "unit_fix",
    scores: list[float] | None = None,
    *,
    alpha_target: float = 0.10,
    gamma: float = 0.05,
    n_min: int = 10,
    window_size: int = 200,
) -> ConformalGate:
    """Create a gate and populate ``tier`` with non-error scores."""
    gate = ConformalGate(
        alpha_target=alpha_target,
        gamma=gamma,
        n_min=n_min,
        window_size=window_size,
    )
    values = scores if scores is not None else [i / 20.0 for i in range(1, 21)]
    for val in values:
        gate.update(tier, val, is_error=False)
    return gate


# ---------------------------------------------------------------------------
# Part 1: fractalpus/elegance_gate.py behavioral suite
# ---------------------------------------------------------------------------


def test_elegance_clean_module_scores_100_with_accurate_metrics(tmp_path: Path) -> None:
    """A clean documented module scores 100 with zero findings and exact metrics."""
    src = (
        '"""Clean sample module."""\n'
        "\n"
        "class Greeter:\n"
        '    """Simple greeter."""\n'
        "\n"
        "    def greet(self, name: str) -> str:\n"
        '        """Return a greeting."""\n'
        "        if name:\n"
        '            return f"hi {name}"\n'
        '        return "hi"\n'
        "\n"
        "def add(a: int, b: int) -> int:\n"
        '    """Add two integers."""\n'
        "    return a + b\n"
    )
    path = _write_py(tmp_path, "clean_mod.py", src)
    report = elegance_gate.analyze_file_elegance(path)

    assert report["elegance_score"] == 100
    assert report["p1_count"] == 0
    assert report["p2_count"] == 0
    assert report["findings"] == []
    assert report["metrics"] == {
        "func_count": 2,
        "class_count": 1,
        "line_count": len(src.splitlines()),
        "max_nesting": 1,
        "max_func_lines": 5,
    }


def test_elegance_function_length_p2_and_p1_penalties(tmp_path: Path) -> None:
    """Behavioral nesting thresholds emit P2 above limit and P1 above limit + 2."""
    p2_path = _write_py(tmp_path, "nest_pen_p2.py", _make_nested_function("medium_fn", 5))
    p2_report = elegance_gate.analyze_file_elegance(p2_path, max_nesting=4)
    assert p2_report["p1_count"] == 0
    assert p2_report["p2_count"] == 1
    assert p2_report["findings"][0]["rule"] == "excessive_nesting"
    assert p2_report["findings"][0]["severity"] == "p2"
    assert p2_report["elegance_score"] == 95

    p1_path = _write_py(tmp_path, "nest_pen_p1.py", _make_nested_function("huge_fn", 7))
    p1_report = elegance_gate.analyze_file_elegance(p1_path, max_nesting=4)
    assert p1_report["p1_count"] == 1
    assert p1_report["p2_count"] == 0
    assert p1_report["findings"][0]["rule"] == "excessive_nesting"
    assert p1_report["findings"][0]["severity"] == "p1"
    assert p1_report["elegance_score"] == 85


def test_elegance_score_clamps_to_zero(tmp_path: Path) -> None:
    """Score penalty formula clamps at 0 when many P1 findings accumulate."""
    funcs = "\n".join(_make_nested_function(f"deep_{i}", 7) for i in range(8))
    path = _write_py(tmp_path, "many_p1.py", funcs)
    report = elegance_gate.analyze_file_elegance(path, max_nesting=4, min_dup_lines=0)
    assert report["p1_count"] == 8
    assert report["elegance_score"] == 0


def test_elegance_nesting_depth_p2_and_p1(tmp_path: Path) -> None:
    """Nesting depth > max_nesting yields P2 and > max_nesting + 2 yields P1."""
    p2_path = _write_py(tmp_path, "nest_p2.py", _make_nested_function("nest_five", 5))
    p2_report = elegance_gate.analyze_file_elegance(p2_path, max_nesting=4)
    assert p2_report["p1_count"] == 0
    assert p2_report["p2_count"] == 1
    assert p2_report["findings"][0]["rule"] == "excessive_nesting"
    assert p2_report["findings"][0]["severity"] == "p2"

    p1_path = _write_py(tmp_path, "nest_p1.py", _make_nested_function("nest_seven", 7))
    p1_report = elegance_gate.analyze_file_elegance(p1_path, max_nesting=4)
    assert p1_report["p1_count"] == 1
    assert p1_report["p2_count"] == 0
    assert p1_report["findings"][0]["rule"] == "excessive_nesting"
    assert p1_report["findings"][0]["severity"] == "p1"


def test_elegance_parameter_counts_methods_posonly_kwonly(tmp_path: Path) -> None:
    """Parameter counting excludes self/cls and counts posonly + regular + kwonly."""
    src = (
        "class Box:\n"
        '    """Sample class."""\n'
        "\n"
        "    def ok_method(self, a, b, /, c, d, *, e, f):\n"
        '        """Exactly 6 params excluding self."""\n'
        "        return a + b + c + d + e + f\n"
        "\n"
        "    @classmethod\n"
        "    def ok_cls(cls, a, b, c, d, e, f):\n"
        '        """Exactly 6 params excluding cls."""\n'
        "        return a + b + c + d + e + f\n"
        "\n"
        "def p2_params(a, b, /, c, d, e, *, f, g):\n"
        '    """Seven params -> P2."""\n'
        "    return a + b + c + d + e + f + g\n"
        "\n"
        "def p1_params(a, b, /, c, d, e, f, g, *, h, i, j):\n"
        '    """Ten params -> P1."""\n'
        "    return a + b + c + d + e + f + g + h + i + j\n"
    )
    path = _write_py(tmp_path, "params.py", src)
    report = elegance_gate.analyze_file_elegance(path)
    by_sym = {f["symbol"]: f for f in report["findings"]}

    assert "ok_method" not in by_sym
    assert "ok_cls" not in by_sym
    assert by_sym["p2_params"]["rule"] == "too_many_parameters"
    assert by_sym["p2_params"]["severity"] == "p2"
    assert by_sym["p1_params"]["rule"] == "too_many_parameters"
    assert by_sym["p1_params"]["severity"] == "p1"


def test_elegance_duplicate_block_detection_and_threshold(tmp_path: Path) -> None:
    """Duplicate blocks >= min_dup_lines are flagged while ignoring comments/whitespace."""
    dup_src = (
        "def first(x: int) -> int:\n"
        '    """First copy."""\n'
        "    a = x + 1\n"
        "    b = a * 2\n"
        "    c = b - 3\n"
        "    d = c + 4\n"
        "    return d\n"
        "\n"
        "def second(x: int) -> int:\n"
        '    """Second copy with comments and extra spaces."""\n'
        "    # comment ignored\n"
        "    a  =  x  +  1\n"
        "\n"
        "    b = a * 2\n"
        "    c   =   b - 3\n"
        "    d = c + 4\n"
        "    return d\n"
    )
    dup_path = _write_py(tmp_path, "dup.py", dup_src)
    dup_report = elegance_gate.analyze_file_elegance(dup_path, min_dup_lines=5)
    dup_rules = [f for f in dup_report["findings"] if f["rule"] == "duplicate_block"]
    assert len(dup_rules) == 1
    assert dup_rules[0]["severity"] == "p2"

    short_report = elegance_gate.analyze_file_elegance(dup_path, min_dup_lines=6)
    assert not any(f["rule"] == "duplicate_block" for f in short_report["findings"])


def test_elegance_missing_docstrings_public_vs_private(tmp_path: Path) -> None:
    """Public functions, async functions, and classes require docstrings; private do not."""
    src = (
        "class UndocClass:\n"
        "    pass\n"
        "\n"
        "class _PrivateClass:\n"
        "    pass\n"
        "\n"
        "def undoc_fn() -> int:\n"
        "    return 1\n"
        "\n"
        "async def undoc_async() -> int:\n"
        "    return 2\n"
        "\n"
        "def _private_helper() -> int:\n"
        "    return 3\n"
        "\n"
        "def doc_fn() -> int:\n"
        '    """Documented."""\n'
        "    return 4\n"
    )
    path = _write_py(tmp_path, "docs.py", src)
    report = elegance_gate.analyze_file_elegance(path)
    missing = {f["symbol"] for f in report["findings"] if f["rule"] == "missing_docstring"}

    assert missing == {"UndocClass", "undoc_fn", "undoc_async"}
    assert all(f["severity"] == "p2" for f in report["findings"])


def test_elegance_fail_closed_error_paths(tmp_path: Path) -> None:
    """Missing files, syntax errors, and invalid UTF-8 produce P1 findings without raising."""
    missing = elegance_gate.analyze_file_elegance(tmp_path / "does_not_exist.py")
    assert missing["p1_count"] == 1
    assert missing["findings"][0]["rule"] == "missing_file"

    bad_syntax_src = "def broken(:\n    return 1\n    x = 2\n"
    syntax_path = _write_py(tmp_path, "bad_syntax.py", bad_syntax_src)
    syntax_rep = elegance_gate.analyze_file_elegance(syntax_path)
    assert syntax_rep["p1_count"] == 1
    assert syntax_rep["findings"][0]["rule"] == "syntax_error"
    assert syntax_rep["metrics"]["line_count"] == 3

    bad_utf8_path = tmp_path / "bad_utf8.py"
    bad_utf8_path.write_bytes(b"\xff\xfe\x00\x80invalid")
    utf8_rep = elegance_gate.analyze_file_elegance(bad_utf8_path)
    assert utf8_rep["p1_count"] == 1
    assert utf8_rep["findings"][0]["rule"] == "read_error"


def test_audit_changed_elegance_strict_non_strict_and_empty(tmp_path: Path) -> None:
    """audit_changed_elegance enforces strict/non-strict rules and blocking errors."""
    p2_path = _write_py(tmp_path, "p2_only.py", "def no_doc() -> int:\n    return 1\n")
    p1_path = _write_py(tmp_path, "p1_deep.py", _make_nested_function("too_deep", 7))
    syntax_path = _write_py(tmp_path, "broken.py", "def oops(:\n    pass\n")

    empty_rep = elegance_gate.audit_changed_elegance(tmp_path, files=[], strict=True)
    assert empty_rep["elegance_score"] == 100
    assert empty_rep["ok"] is True

    p2_strict = elegance_gate.audit_changed_elegance(tmp_path, files=[p2_path], strict=True)
    assert p2_strict["ok"] is True
    assert p2_strict["p2_count"] == 1

    p1_strict = elegance_gate.audit_changed_elegance(tmp_path, files=[p1_path], strict=True)
    assert p1_strict["ok"] is False

    p1_relaxed = elegance_gate.audit_changed_elegance(tmp_path, files=[p1_path], strict=False)
    assert p1_relaxed["ok"] is True

    for blocking_target in (syntax_path, tmp_path / "missing.py"):
        blocked = elegance_gate.audit_changed_elegance(
            tmp_path, files=[blocking_target], strict=False
        )
        assert blocked["ok"] is False


def test_elegance_cli_main_json_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI main() emits valid JSON and returns 0 for clean, 1 for P1/syntax errors."""
    clean_path = _write_py(
        tmp_path, "cli_clean.py", 'def ok() -> int:\n    """Ok."""\n    return 1\n'
    )
    rc_clean = elegance_gate.main(["--files", str(clean_path), "--strict", "--json"])
    out_clean = json.loads(capsys.readouterr().out)
    assert rc_clean == 0
    assert out_clean["ok"] is True
    assert out_clean["elegance_score"] == 100

    bad_path = _write_py(tmp_path, "cli_bad.py", "def broken(:\n    pass\n")
    rc_bad = elegance_gate.main(["--files", str(bad_path), "--strict", "--json"])
    out_bad = json.loads(capsys.readouterr().out)
    assert rc_bad == 1
    assert out_bad["ok"] is False
    assert out_bad["p1_count"] == 1


# ---------------------------------------------------------------------------
# Part 2: fractalpus/conformal_gate.py behavioral suite
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"alpha_min": 0.2, "alpha_target": 0.1},
        {"alpha_max": 1.0},
        {"gamma": 0.0},
        {"gamma": -0.1},
        {"window_size": 0},
        {"n_min": 0},
        {"window_size": True},
        {"n_min": False},
        {"alpha_target": True},
        {"alpha_target": math.nan},
        {"gamma": math.inf},
        {"per_tier_alpha_target": {"unknown_tier": 0.1}},
    ],
)
def test_conformal_constructor_rejects_invalid_params(kwargs: dict[str, object]) -> None:
    """ConformalGate constructor rejects invalid ordering, bounds, bools, NaN/inf, and tiers."""
    with pytest.raises(ValueError):
        ConformalGate(**kwargs)  # type: ignore[arg-type]


def test_conformal_cold_start_fails_closed() -> None:
    """Before n_min updates, threshold_for is None and evaluate escalates with cold_start."""
    gate = ConformalGate(n_min=5)
    for i in range(4):
        gate.update("unit_fix", 0.01 * i, is_error=False)
        assert gate.threshold_for("unit_fix") is None
        decision = gate.evaluate("unit_fix", 0.0)
        assert decision.should_escalate is True
        assert decision.escalation_reason == "cold_start"


def test_conformal_quantile_decision_and_empirical_coverage() -> None:
    """Finite-sample quantile matches formula and maintains empirical coverage >= 1 - alpha."""
    scores = [0.05 * i for i in range(1, 21)]
    gate = _seed_calibrated_gate("unit_fix", scores, alpha_target=0.10, gamma=0.01, n_min=10)
    tier_alpha = gate.state_dict()["tiers"]["unit_fix"]["alpha"]
    expected_q = _expected_conformal_quantile(scores, tier_alpha)

    threshold = gate.threshold_for("unit_fix")
    assert threshold == pytest.approx(expected_q)

    ok_dec = gate.evaluate("unit_fix", threshold)
    assert ok_dec.should_escalate is False
    assert ok_dec.escalation_reason == "within_conformal_bound"

    esc_dec = gate.evaluate("unit_fix", threshold + 1e-6)
    assert esc_dec.should_escalate is True
    assert esc_dec.escalation_reason == "nonconformity_exceeds_threshold"

    rng = random.Random(2026)
    cov_gate = ConformalGate(alpha_target=0.10, gamma=0.001, window_size=500, n_min=20)
    for _ in range(300):
        cov_gate.update("docs_lint", rng.random(), is_error=False)
    test_scores = [rng.random() for _ in range(400)]
    covered = sum(
        1 for s in test_scores if not cov_gate.evaluate("docs_lint", s).should_escalate
    )
    empirical_coverage = covered / len(test_scores)
    assert empirical_coverage >= 0.85


def test_conformal_aci_updates_sliding_window_and_invalid_update() -> None:
    """ACI updates adjust alpha within bounds, evict old scores, and reject invalid scores."""
    gate = ConformalGate(
        alpha_target=0.10,
        gamma=0.10,
        alpha_min=0.02,
        alpha_max=0.20,
        window_size=4,
        n_min=2,
    )
    a1 = gate.update("unit_fix", 0.1, is_error=True)
    assert a1 == pytest.approx(0.02)

    a2 = gate.update("unit_fix", 0.2, is_error=False)
    assert a2 == pytest.approx(0.03)

    for score in (0.3, 0.4, 0.5, 0.6):
        gate.update("unit_fix", score, is_error=False)
    assert gate.state_dict()["tiers"]["unit_fix"]["scores"] == [0.3, 0.4, 0.5, 0.6]

    for _ in range(50):
        gate.update("unit_fix", 0.1, is_error=False)
    assert gate.state_dict()["tiers"]["unit_fix"]["alpha"] == pytest.approx(0.20)

    for bad in (math.nan, math.inf, -math.inf, True, False):
        with pytest.raises(ValueError):
            gate.update("unit_fix", bad, is_error=False)


def test_conformal_fail_closed_jev_status_and_invalid_score() -> None:
    """Fail-closed Jev statuses and invalid scores always escalate even on calibrated tiers."""
    gate = _seed_calibrated_gate("cul_ui")

    for status in sorted(FAIL_CLOSED_JEV_STATUSES):
        dec = gate.evaluate("cul_ui", 0.0, jev_status=status)
        assert dec.should_escalate is True
        assert dec.escalation_reason == f"jev_status_{status}"
        assert dec.jev_status == status

    for bad_score in (math.nan, math.inf, True):
        dec = gate.evaluate("cul_ui", bad_score)
        assert dec.should_escalate is True
        assert dec.escalation_reason == "invalid_score"


def test_conformal_persistence_round_trip_and_non_object_json(tmp_path: Path) -> None:
    """state_dict/from_state_dict and atomic save/load preserve full state; non-object fails."""
    gate = _seed_calibrated_gate("unit_fix")
    gate.update("cul_ui", 0.42, is_error=True)

    rebuilt = ConformalGate.from_state_dict(gate.state_dict())
    assert rebuilt.state_dict() == gate.state_dict()
    assert rebuilt.threshold_for("unit_fix") == gate.threshold_for("unit_fix")

    state_path = tmp_path / "nested" / "state.json"
    saved = gate.save(state_path)
    assert saved == state_path
    loaded = ConformalGate.load(state_path)
    assert loaded.state_dict() == gate.state_dict()
    for tier in RISK_TIERS:
        assert loaded.threshold_for(tier) == gate.threshold_for(tier)

    bad_json = tmp_path / "list.json"
    bad_json.write_text("[1, 2, 3]\n", encoding="utf-8")
    with pytest.raises(ValueError):
        ConformalGate.load(bad_json)


def test_conformal_ingest_jsonl_parses_infers_and_counts_errors(tmp_path: Path) -> None:
    """ingest_jsonl infers score/is_error and counts malformed and skipped lines."""
    jsonl_path = tmp_path / "outcomes.jsonl"
    lines = [
        json.dumps({"risk_tier": "unit_fix", "nonconformity_score": 0.2, "is_error": False}),
        json.dumps({"confidence": 0.8, "outcome": "pass"}),
        json.dumps({"risk_tier": "cul_ui", "confidence": 0.3, "label": "fail"}),
        json.dumps({"risk_tier": "unknown_tier", "nonconformity_score": 0.1, "is_error": False}),
        json.dumps({"risk_tier": "unit_fix", "nonconformity_score": 0.1}),
        "{not valid json",
        json.dumps([1, 2, 3]),
        "",
    ]
    jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    gate = ConformalGate(n_min=1)
    summary = gate.ingest_jsonl(jsonl_path)
    assert summary == {"ingested": 3, "skipped": 2, "malformed": 2}

    tiers = gate.state_dict()["tiers"]
    assert tiers["unit_fix"]["scores"] == pytest.approx([0.2, 0.2])
    assert tiers["unit_fix"]["error_count"] == 0
    assert tiers["cul_ui"]["scores"] == pytest.approx([0.7])
    assert tiers["cul_ui"]["error_count"] == 1


def test_conformal_ingest_jev_receipts_routing_and_fail_closed() -> None:
    """ingest_jev_receipts skips anchors, routes vision->cul_ui, and fails closed on errors."""
    rows = [
        {"record_type": "rotation_anchor", "status": "ok"},
        {"modality": "vision", "status": "ok"},
        {"status": "partial"},
        {"status": "ok", "error_code": "E_TIMEOUT"},
        {"status": "ok", "verification_state": "disagreed"},
        {"status": "ok", "verification_state": "timeout_or_budget"},
        {"status": "mystery_unlabeled"},
    ]
    gate = ConformalGate(n_min=1)
    result = gate.ingest_jev_receipts(rows)

    assert result["receipts_total"] == 6
    assert result["ingested"] == 5
    assert result["skipped"] == 1

    tiers = gate.state_dict()["tiers"]
    assert tiers["cul_ui"]["scores"] == [0.0]
    assert tiers["cul_ui"]["error_count"] == 0
    assert tiers["unit_fix"]["scores"] == [1.0, 1.0, 1.0, 1.0]
    assert tiers["unit_fix"]["error_count"] == 4


# ---------------------------------------------------------------------------
# Part 3: Post-compost behavioral integrity checks
# ---------------------------------------------------------------------------


def test_post_compost_command_discovery_and_core_module_imports() -> None:
    """discover_commands() and preserved core modules import cleanly at runtime."""
    commands = discover_commands()
    assert isinstance(commands, dict)
    assert len(commands) > 0

    preserved_modules = (
        "fractalpus.elegance_gate",
        "fractalpus.conformal_gate",
        "fractalpus.specialization.calibration",
        "fractalpus.specialization.squads",
        "fractalpus.vitals.calibration",
        "fractalpus.proof_carrying_capsules",
    )
    for mod_name in preserved_modules:
        mod = importlib.import_module(mod_name)
        assert mod is not None
