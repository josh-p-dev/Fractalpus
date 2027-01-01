"""Behavioral unit tests for GT-3 (#9201) zero-drift AST import-cycle gate."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fractalpus.vitals.callsite_wiring_honesty_gate import (
    audit_callsite_and_import_cycles,
    audit_callsite_wiring_honesty,
)
from fractalpus.vitals.zero_drift_import_cycle_gate import (
    ZERO_DRIFT_IMPORT_CYCLE_SCHEMA_VERSION,
    ImportCycleFinding,
    ImportCycleGateReport,
    audit_import_cycles,
)


def _assert_utc_iso(ts: str) -> None:
    parsed = datetime.fromisoformat(ts)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() is not None
    assert parsed.utcoffset().total_seconds() == 0


def _write_pkg_file(pkg_dir: Path, rel_path: str, content: str) -> Path:
    path = pkg_dir / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_acyclic_package_graph_passes(tmp_path: Path) -> None:
    pkg = tmp_path / "clean_pkg"
    _write_pkg_file(pkg, "__init__.py", "")
    _write_pkg_file(pkg, "base.py", "VALUE = 1\n")
    _write_pkg_file(pkg, "mid.py", "from clean_pkg.base import VALUE\nNEXT = VALUE + 1\n")
    _write_pkg_file(pkg, "top.py", "from clean_pkg.mid import NEXT\nRESULT = NEXT * 2\n")

    report = audit_import_cycles(pkg)

    assert isinstance(report, ImportCycleGateReport)
    assert report.schema_version == ZERO_DRIFT_IMPORT_CYCLE_SCHEMA_VERSION
    assert report.cycle_free is True
    assert report.status == "ok"
    assert report.cycles == ()
    assert report.errors == ()
    assert set(report.scanned_modules) == {
        "clean_pkg",
        "clean_pkg.base",
        "clean_pkg.mid",
        "clean_pkg.top",
    }
    _assert_utc_iso(report.created_at)

    payload = report.to_dict()
    assert payload["cycle_free"] is True
    assert payload["cycles"] == []


def test_two_node_runtime_import_cycle_fails_closed(tmp_path: Path) -> None:
    pkg = tmp_path / "cyc2"
    _write_pkg_file(pkg, "__init__.py", "")
    _write_pkg_file(pkg, "a.py", "from cyc2 import b\n")
    _write_pkg_file(pkg, "b.py", "from cyc2 import a\n")

    report = audit_import_cycles(pkg)

    assert report.cycle_free is False
    assert report.status == "fail"
    assert report.errors == ()
    assert len(report.cycles) == 1
    finding = report.cycles[0]
    assert isinstance(finding, ImportCycleFinding)
    assert finding.cycle == ("cyc2.a", "cyc2.b", "cyc2.a")
    assert finding.nodes == ("cyc2.a", "cyc2.b")
    assert finding.length == 2
    assert "cyc2.a -> cyc2.b -> cyc2.a" in finding.reason
    assert finding.to_dict()["cycle"] == ["cyc2.a", "cyc2.b", "cyc2.a"]


def test_three_node_runtime_import_cycle_fails_closed(tmp_path: Path) -> None:
    pkg = tmp_path / "cyc3"
    _write_pkg_file(pkg, "__init__.py", "")
    _write_pkg_file(pkg, "a.py", "import cyc3.b\n")
    _write_pkg_file(pkg, "b.py", "import cyc3.c\n")
    _write_pkg_file(pkg, "c.py", "import cyc3.a\n")

    report = audit_import_cycles(pkg)

    assert report.cycle_free is False
    assert report.status == "fail"
    assert report.errors == ()
    assert len(report.cycles) == 1
    finding = report.cycles[0]
    assert finding.cycle == ("cyc3.a", "cyc3.b", "cyc3.c", "cyc3.a")
    assert finding.nodes == ("cyc3.a", "cyc3.b", "cyc3.c")
    assert finding.length == 3
    assert "cyc3.a -> cyc3.b -> cyc3.c -> cyc3.a" in finding.reason


def test_type_checking_only_edges_do_not_false_positive(tmp_path: Path) -> None:
    pkg = tmp_path / "tc_pkg"
    _write_pkg_file(pkg, "__init__.py", "")
    _write_pkg_file(
        pkg,
        "a.py",
        (
            "from typing import TYPE_CHECKING\n"
            "import typing\n"
            "if TYPE_CHECKING:\n"
            "    from tc_pkg import b\n"
            "if typing.TYPE_CHECKING:\n"
            "    import tc_pkg.c\n"
        ),
    )
    _write_pkg_file(pkg, "b.py", "from tc_pkg import a\n")
    _write_pkg_file(pkg, "c.py", "from tc_pkg import a\n")

    report = audit_import_cycles(pkg)

    assert report.cycle_free is True
    assert report.status == "ok"
    assert report.cycles == ()
    assert report.errors == ()


def test_relative_imports_in_subpackages_resolve_accurately(tmp_path: Path) -> None:
    pkg = tmp_path / "rel_pkg"
    _write_pkg_file(pkg, "__init__.py", "")
    _write_pkg_file(pkg, "root_mod.py", "from .sub import a\n")
    _write_pkg_file(pkg, "sub/__init__.py", "")
    _write_pkg_file(pkg, "sub/a.py", "from . import b\n")
    _write_pkg_file(pkg, "sub/b.py", "from .. import root_mod\n")

    report = audit_import_cycles(pkg)

    assert report.cycle_free is False
    assert report.status == "fail"
    assert len(report.cycles) == 1
    assert report.cycles[0].cycle == (
        "rel_pkg.root_mod",
        "rel_pkg.sub.a",
        "rel_pkg.sub.b",
        "rel_pkg.root_mod",
    )
    assert report.cycles[0].length == 3


def test_fail_closed_on_missing_path_and_syntax_error(tmp_path: Path) -> None:
    missing = audit_import_cycles(tmp_path / "nope")
    assert missing.cycle_free is False
    assert missing.status == "error"
    assert len(missing.errors) == 1

    bad_pkg = tmp_path / "bad_pkg"
    _write_pkg_file(bad_pkg, "__init__.py", "")
    _write_pkg_file(bad_pkg, "broken.py", "def bad(:\n    pass\n")
    syntax_report = audit_import_cycles(bad_pkg)
    assert syntax_report.cycle_free is False
    assert syntax_report.status == "error"
    assert any("syntax error" in err for err in syntax_report.errors)


def test_callsite_wiring_honesty_gate_cleanly_calls_import_cycle_gate(
    tmp_path: Path,
) -> None:
    gate_path = (
        Path(__file__).resolve().parent.parent
        / "fractalpus"
        / "vitals"
        / "callsite_wiring_honesty_gate.py"
    )
    honesty = audit_callsite_wiring_honesty(
        gate_path,
        module_prefixes=("fractalpus.vitals.zero_drift_import_cycle_gate",),
    )
    assert honesty.honest is True
    assert "audit_import_cycles" in honesty.called_symbols

    pkg = tmp_path / "combo"
    _write_pkg_file(pkg, "__init__.py", "")
    entry = _write_pkg_file(
        pkg,
        "entry.py",
        "from combo.helper import run\n\ndef main() -> None:\n    run()\n",
    )
    _write_pkg_file(pkg, "helper.py", "def run() -> int:\n    return 1\n")

    combined = audit_callsite_and_import_cycles(
        entry,
        pkg,
        module_prefixes=("combo",),
    )
    assert combined["ok"] is True
    assert combined["callsite"]["honest"] is True
    assert combined["import_cycles"]["cycle_free"] is True

    _write_pkg_file(pkg, "helper.py", "from combo import entry\n\ndef run() -> int:\n    return 1\n")
    combined_fail = audit_callsite_and_import_cycles(
        entry,
        pkg,
        module_prefixes=("combo",),
    )
    assert combined_fail["ok"] is False
    assert combined_fail["import_cycles"]["cycle_free"] is False
