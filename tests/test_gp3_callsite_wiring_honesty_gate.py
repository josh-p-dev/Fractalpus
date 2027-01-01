"""Behavioral unit tests for GP-3 (#9164) call-site wiring honesty gate."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fractalpus.vitals.callsite_wiring_honesty_gate import (
    CALLSITE_WIRING_HONESTY_SCHEMA_VERSION,
    CallSiteHonestyReport,
    LaunderedImportFinding,
    audit_callsite_wiring_honesty,
)
from fractalpus.vitals.wave_verifier_live_dispatch import (
    build_callsite_honesty_verifier_spec,
    dispatch_wave_verifiers,
)


def _assert_utc_iso(ts: str) -> None:
    parsed = datetime.fromisoformat(ts)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() is not None
    assert parsed.utcoffset().total_seconds() == 0


def test_clean_direct_aliased_and_attribute_calls_pass() -> None:
    source = """
from __future__ import annotations
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fractalpus.vitals.types_only import UnusedInRuntime

from fractalpus.vitals.alpha import run_alpha
from fractalpus.vitals.beta import run_beta as beta_exec
import fractalpus.vitals.gamma as gamma_mod
import fractalpus.vitals.delta

def execute() -> None:
    run_alpha()
    beta_exec()
    gamma_mod.verify()
    fractalpus.vitals.delta.check()
"""
    report = audit_callsite_wiring_honesty(
        source,
        module_prefixes=("fractalpus.vitals",),
        path_label="synthetic_clean.py",
    )

    assert isinstance(report, CallSiteHonestyReport)
    assert report.schema_version == CALLSITE_WIRING_HONESTY_SCHEMA_VERSION
    assert report.honest is True
    assert report.status == "ok"
    assert report.target_path == "synthetic_clean.py"
    assert report.errors == ()
    assert report.laundered_findings == ()
    assert set(report.imported_symbols) == {"run_alpha", "beta_exec", "gamma_mod", "fractalpus"}
    assert set(report.called_symbols) == {"run_alpha", "beta_exec", "gamma_mod", "fractalpus"}
    _assert_utc_iso(report.created_at)

    payload = report.to_dict()
    assert payload["honest"] is True
    assert payload["status"] == "ok"
    assert payload["laundered_findings"] == []


def test_detects_bare_unused_reexport_and_import_laundering() -> None:
    source = """
from fractalpus.vitals.honest_mod import real_fn
from fractalpus.vitals.laundered_mod import bare_reexport

def run() -> None:
    real_fn()

__all__ = ["bare_reexport"]
"""
    report = audit_callsite_wiring_honesty(
        source,
        module_prefixes=("fractalpus.vitals",),
        path_label="laundered.py",
    )

    assert report.honest is False
    assert report.status == "fail"
    assert report.errors == ()
    assert len(report.laundered_findings) == 1
    finding = report.laundered_findings[0]
    assert isinstance(finding, LaunderedImportFinding)
    assert finding.symbol == "bare_reexport"
    assert finding.module == "fractalpus.vitals.laundered_mod"
    assert finding.line == 3
    assert "zero live ast.Call sites" in finding.reason
    assert finding.to_dict()["symbol"] == "bare_reexport"


def test_target_symbols_filter_scopes_audit() -> None:
    source = """
from fractalpus.vitals.a import used_fn, ignored_unused_fn

def run() -> None:
    used_fn()
"""
    report = audit_callsite_wiring_honesty(
        source,
        target_symbols=("used_fn",),
    )
    assert report.honest is True
    assert report.imported_symbols == ("used_fn",)
    assert report.called_symbols == ("used_fn",)


def test_fail_closed_on_syntax_error_and_missing_file(tmp_path: Path) -> None:
    bad_syntax = audit_callsite_wiring_honesty("def broken(:\n    pass\n", path_label="bad.py")
    assert bad_syntax.honest is False
    assert bad_syntax.status == "error"
    assert len(bad_syntax.errors) == 1
    assert "syntax error" in bad_syntax.errors[0]

    missing_path = tmp_path / "does_not_exist.py"
    missing = audit_callsite_wiring_honesty(missing_path)
    assert missing.honest is False
    assert missing.status == "error"
    assert len(missing.errors) == 1
    assert "failed to read" in missing.errors[0]


def test_live_dispatch_invokes_callsite_wiring_honesty_verifier() -> None:
    spec = build_callsite_honesty_verifier_spec()
    assert spec.name == "callsite_wiring_honesty"
    assert spec.group == "vitals"

    target = Path(__file__).resolve().parent.parent / "fractalpus" / "vitals" / "wave_verifier_live_dispatch.py"
    batch = dispatch_wave_verifiers(
        names=("callsite_wiring_honesty",),
        include_callsite_honesty=True,
        context={
            "callsite_target": target,
            "callsite_module_prefixes": ("fractalpus.vitals.callsite_wiring_honesty_gate",),
        },
    )

    assert batch.status == "ok"
    assert batch.total == 1
    assert batch.passed == 1
    assert batch.failed == 0
    receipt = batch.receipts[0]
    assert receipt.name == "callsite_wiring_honesty"
    assert receipt.status == "ok"
    assert receipt.result["honest"] is True
    assert receipt.result["status"] == "ok"
    assert "audit_callsite_wiring_honesty" in receipt.result["called_symbols"]


def test_live_dispatch_flags_laundered_file(tmp_path: Path) -> None:
    laundered = tmp_path / "bad_wire.py"
    laundered.write_text(
        "from fractalpus.vitals.something import fake_wired\n",
        encoding="utf-8",
    )
    batch = dispatch_wave_verifiers(
        names=("callsite_wiring_honesty",),
        include_callsite_honesty=True,
        context={
            "callsite_target": laundered,
            "callsite_module_prefixes": ("fractalpus.vitals",),
        },
    )

    assert batch.status == "ok"
    result = batch.receipts[0].result
    assert result["honest"] is False
    assert result["status"] == "fail"
    assert result["laundered_findings"][0]["symbol"] == "fake_wired"
