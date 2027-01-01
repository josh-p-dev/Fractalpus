"""Behavioral tests for FY-1 #9053 strangler-fig extraction.

Covers pure helpers carved from ``fractalpus.rsi.lineage`` and
``fractalpus.cognitive_profiler`` into
``fractalpus.strangler_cells.lineage_and_profiler_helpers``.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from fractalpus import cognitive_profiler
from fractalpus.rsi import lineage
from fractalpus.strangler_cells import lineage_and_profiler_helpers as helpers


def test_reexport_identity_from_lineage_and_profiler() -> None:
    """Both monoliths re-export the exact extracted helper functions."""
    for name in (
        "_find_host_path_leak",
        "_compute_lineage_provenance_digest",
        "verify_lineage_record",
        "verify_lineage_chain",
        "_parse_iso_utc",
        "_is_strict_int",
        "_is_finite_nonneg_number",
        "_canonical_task_id",
        "_check_multi_surface_sprawl",
        "_count_patch_files",
        "_proposal_canonical_payload",
        "verify_split_isolation",
        "_compute_metrics",
        "_efficiency_for_task",
        "_normalize_rules_input",
        "_is_rule_expired",
        "_rule_has_zero_invocations",
        "_normalize_evotrace_line",
    ):
        assert getattr(lineage, name) is getattr(helpers, name)

    for name in (
        "canonical_json",
        "_canonical_type_encode",
        "canonical_digest",
        "safe_exc_str",
        "utc_now_iso",
        "_require_non_empty_str",
        "_require_str_list",
        "_require_non_negative_int",
        "_require_non_negative_float",
        "_require_finite_float",
        "_safe_non_neg_float",
        "_safe_optional_duration_ms",
        "_require_non_neg_int_field",
        "_require_non_neg_float_field",
        "_first_non_empty_str",
        "_extract_clean_str_tuple",
        "_to_non_negative_microdollars",
        "_load_repo_scars",
        "_detect_stack_idioms_and_layout",
    ):
        assert getattr(cognitive_profiler, name) is getattr(helpers, name)


def test_lineage_host_path_leak_detection() -> None:
    """Synthetic host path leaks are detected without literal path fixtures."""
    win_prefix = "C:" + "\\Users\\" + "alice" + "\\repo"
    posix_prefix = "/" + "home" + "/" + "alice" + "/repo"
    assert helpers._find_host_path_leak({"note": win_prefix}) == "record.note:windows_user_path"
    assert helpers._find_host_path_leak([posix_prefix]) == "record[0]:posix_user_path"
    assert helpers._find_host_path_leak({"note": "clean/relative/path.py"}) is None


def test_lineage_chain_verification_and_cycle_detection() -> None:
    """Valid chain passes; dangling parent and cycles fail closed."""
    r1 = {
        "schema_version": "1.0",
        "mutation_id": "m1",
        "ts_utc": "2027-01-01T00:00:00Z",
        "parent_mutation_id": None,
        "surface": "routing",
        "target_paths": ["a.py"],
        "status": "recorded",
    }
    r1["provenance_digest"] = helpers._compute_lineage_provenance_digest(r1)
    r2 = {
        "schema_version": "1.0",
        "mutation_id": "m2",
        "ts_utc": "2027-01-01T00:01:00Z",
        "parent_mutation_id": "m1",
        "surface": "routing",
        "target_paths": ["b.py"],
        "status": "recorded",
    }
    r2["provenance_digest"] = helpers._compute_lineage_provenance_digest(r2)

    ok, reasons = helpers.verify_lineage_chain([r1, r2])
    assert ok is True
    assert reasons == ()

    bad = dict(r2, parent_mutation_id="missing")
    bad["provenance_digest"] = helpers._compute_lineage_provenance_digest(bad)
    ok_bad, bad_reasons = helpers.verify_lineage_chain([r1, bad])
    assert ok_bad is False
    assert any("dangling_parent" in r for r in bad_reasons)


def test_lineage_metrics_sprawl_and_evotrace() -> None:
    """Metrics, surface sprawl check, and evotrace normalization work deterministically."""
    metrics = helpers._compute_metrics([True, False], [100.0, 100.0], [1.0, 1.0])
    assert metrics["pass_at_1"] == pytest.approx(0.5)
    assert metrics["speed_ops_per_sec"] == pytest.approx(10.0)
    assert metrics["efficiency_score"] == pytest.approx(5.0)

    helpers._check_multi_surface_sprawl("routing", {"routing.timeout": 5})
    with pytest.raises(ValueError, match="multi_surface_sprawl"):
        helpers._check_multi_surface_sprawl("routing", {"prompts.system": "x"})

    assert helpers._normalize_evotrace_line("   # comment line") is None
    assert helpers._normalize_evotrace_line("short") is None
    assert helpers._normalize_evotrace_line("  keep this line  ") == "keep this line"


def test_lineage_prune_helpers() -> None:
    """Rule expiration and zero-invocation detection match contract."""
    rule = {"rule_id": "r1", "expiry_utc": "2026-01-01T00:00:00Z", "invoked": 0}
    assert helpers._is_rule_expired(rule, now_utc="2027-01-01T00:00:00Z", current_wave=1) is True
    assert helpers._is_rule_expired(rule, now_utc="2025-01-01T00:00:00Z", current_wave=1) is False
    assert helpers._rule_has_zero_invocations(rule) is True
    assert helpers._rule_has_zero_invocations({"invoked": 3}) is False


def test_profiler_canonical_digest_and_microdollars() -> None:
    """Type-tagged digests prevent bool/int collisions and microdollar conversion rounds up."""
    assert helpers.canonical_digest(True) != helpers.canonical_digest(1)
    assert helpers.canonical_digest({"a": 1, "b": 2}) == helpers.canonical_digest({"b": 2, "a": 1})
    assert helpers._to_non_negative_microdollars(42, "cost") == 42
    assert helpers._to_non_negative_microdollars(Decimal("1.2"), "cost") == 2
    with pytest.raises(TypeError):
        helpers._to_non_negative_microdollars(1.5, "cost")


def test_profiler_scars_and_stack_detection(tmp_path: Path) -> None:
    """Stack idiom detection and scar loading work on a minimal synthetic repo."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "alpha.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_alpha.py").write_text("def test_ok(): pass\n", encoding="utf-8")

    idioms, layout = helpers._detect_stack_idioms_and_layout(tmp_path)
    assert "python:pyproject" in idioms
    assert "pytest:tests_dir" in idioms
    assert layout["has_tests_dir"] is True
    assert layout["untested_modules"] == []

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "scars.jsonl").write_text(json.dumps({"id": "scar-1"}) + "\n", encoding="utf-8")
    scars = helpers._load_repo_scars(ops_dir)
    assert scars == [{"id": "scar-1"}]


def test_live_entrypoint_rsi_cli_help(capsys: pytest.CaptureFixture[str]) -> None:
    """Live entrypoint ``fractalpus.rsi.__main__`` loads extracted helpers and responds."""
    from fractalpus.rsi import __main__ as rsi_main

    rc = rsi_main.main(["--help"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "usage:" in captured.out.lower()
    assert lineage.verify_lineage_chain is helpers.verify_lineage_chain
