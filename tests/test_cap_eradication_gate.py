"""Behavioral tests for D2-E5-S09 (#3336): cap_eradication_gate."""
from __future__ import annotations

import json
from pathlib import Path

from fractalpus import anti_sandbag_auditor
from fractalpus.auditor_cells.cap_eradication_gate import (
    CAP_ERADICATION_DETECTOR,
    format_cap_diagnostics,
    scan_cap_eradication,
    scan_cap_source,
)


def test_python_min_requested_clamp_fails_closed_with_exact_line() -> None:
    src = (
        "def schedule(requested: int) -> int:\n"
        "    return min(requested, 4)\n"
    )
    findings = scan_cap_source(src, path="sample.py")
    assert findings
    assert any(f.code == CAP_ERADICATION_DETECTOR for f in findings)
    assert any(f.location == "sample.py:2" for f in findings)
    assert any("sample.py:2" in f.format_diagnostic() for f in findings)


def test_python_silent_truncation_slices_fail_closed_with_exact_lines() -> None:
    src = (
        "def trim(text: str, transcript: str) -> tuple[str, str]:\n"
        "    short_text = text[:3500]\n"
        "    short_tx = transcript[:8000]\n"
        "    return short_text, short_tx\n"
    )
    findings = scan_cap_source(src, path="context.py")
    locs = {f.location for f in findings if f.kind == "silent_truncation_slice"}
    assert "context.py:2" in locs
    assert "context.py:3" in locs
    assert all(f.code == CAP_ERADICATION_DETECTOR for f in findings)


def test_python_residual_numeric_ceilings_and_conditional_clamp() -> None:
    src = (
        "max_workers = 4\n"
        "def dispatch(workers: int = 8) -> int:\n"
        "    if workers > 6:\n"
        "        workers = 6\n"
        "    return workers\n"
    )
    findings = scan_cap_source(src, path="pool.py")
    kinds = {f.kind for f in findings}
    locs = {f.location for f in findings}
    assert "residual_numeric_ceiling" in kinds
    assert "worker_tab_clamp" in kinds
    assert "pool.py:1" in locs
    assert "pool.py:2" in locs
    assert "pool.py:3" in locs


def test_annotated_reason_expiry_and_protocol_bounds_pass_cleanly() -> None:
    src = (
        "# Reason: HTTP/2 RFC 7540 SETTINGS_MAX_CONCURRENT_STREAMS. Expiry: 2027-12-31\n"
        "MAX_WORKERS = 100\n"
        "def fit(requested: int, available_ram: int) -> int:\n"
        "    return min(requested, available_ram)  # ram-governed: live memory telemetry\n"
        "def preview(text: str) -> str:\n"
        "    return text[:3500]  # rfc-limit: UI notification payload spec\n"
        "def small_slice(tag: str) -> str:\n"
        "    return tag[:8]\n"
    )
    findings = scan_cap_source(src, path="compliant.py")
    assert not findings


def test_blood_source_detects_caps_clamps_truncation_and_respects_exemptions() -> None:
    dirty_blood = (
        "const MAX_WORKERS: i64 = 4\n"
        "fn run(requested: i64, transcript: str) -> i64 {\n"
        "    let n = min(requested, 4)\n"
        "    let cut = transcript[0..3500]\n"
        "    let cut2 = transcript.truncate(8000)\n"
        "    return n\n"
        "}\n"
    )
    findings = scan_cap_source(dirty_blood, path="worker.blood", language="blood")
    locs = {f.location for f in findings}
    assert "worker.blood:1" in locs
    assert "worker.blood:3" in locs
    assert "worker.blood:4" in locs
    assert "worker.blood:5" in locs
    assert all(f.language == "blood" for f in findings)

    clean_blood = (
        "// Reason: RFC 9110 frame limit. Expiry: 2027-12-31\n"
        "const MAX_WORKERS: i64 = 64\n"
        "fn run(text: str) -> str {\n"
        "    return text[0..3500] // protocol-bound: transport packet cap\n"
        "}\n"
    )
    assert not scan_cap_source(clean_blood, path="compliant.blood", language="blood")


def test_scan_cap_eradication_repo_and_cli_integration(
    tmp_path: Path, capsys
) -> None:
    clean_py = tmp_path / "clean.py"
    clean_py.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    clean_report = scan_cap_eradication(tmp_path, target_paths=[clean_py])
    assert clean_report.passed
    assert not clean_report.findings
    assert "PASS" in format_cap_diagnostics(clean_report)

    dirty_py = tmp_path / "dirty.py"
    dirty_py.write_text("def f(requested: int, text: str):\n    return min(requested, 4), text[:3500]\n", encoding="utf-8")
    dirty_blood = tmp_path / "dirty.blood"
    dirty_blood.write_text("const max_tabs: i64 = 8\n", encoding="utf-8")

    dirty_report = scan_cap_eradication(tmp_path, target_paths=[dirty_py, dirty_blood])
    assert not dirty_report.passed
    assert dirty_report.python_files
    assert dirty_report.blood_files
    assert any("dirty.py:2" in diag for diag in dirty_report.diagnostics)
    assert any("dirty.blood:1" in diag for diag in dirty_report.diagnostics)

    rc = anti_sandbag_auditor.main(
        [
            "--cap-eradication-gate",
            "--repo",
            str(tmp_path),
            "--target",
            str(dirty_py),
            str(dirty_blood),
            "--json",
        ]
    )
    assert rc != 0
    payload = json.loads(capsys.readouterr().out)
    assert not payload["passed"]
    assert payload["detector"] == CAP_ERADICATION_DETECTOR
    assert payload["diagnostics"]

    rc_clean = anti_sandbag_auditor.main(
        [
            "--cap-eradication-gate",
            "--repo",
            str(tmp_path),
            "--target",
            str(clean_py),
            "--json",
        ]
    )
    assert rc_clean == 0
    clean_payload = json.loads(capsys.readouterr().out)
    assert clean_payload["passed"]
    assert not clean_payload["findings"]
