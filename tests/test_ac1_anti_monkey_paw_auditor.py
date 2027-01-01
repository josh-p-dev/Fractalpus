"""Behavioral tests for AC-1 Dual-Blade Anti-Monkey-Paw Auditor."""

from __future__ import annotations

from pathlib import Path

from fractalpus.vitals.anti_monkey_paw_auditor import (
    BLADE_1,
    BLADE_2,
    audit_files,
    audit_organ_sources,
    audit_source_text,
)
from fractalpus.vitals.zero_shelfware_sweeper import run_activation_sweep


def _src(*lines: str) -> str:
    return "\n".join(lines) + "\n"


def test_clean_source_passes_with_zero_findings() -> None:
    code = _src(
        "import json",
        "import os",
        "from pathlib import Path",
        "",
        "def write_receipt(target: Path, payload: dict[str, object]) -> None:",
        "    tmp = target.with_suffix('.tmp')",
        "    with tmp.open('w', encoding='utf-8') as fh:",
        "        json.dump(payload, fh)",
        "    os.replace(tmp, target)",
    )
    report = audit_source_text(code, file_path="clean_mod.py")
    assert report.ok is True
    assert report.findings == []
    assert report.blade1_findings == []
    assert report.blade2_findings == []
    assert report.files_audited == 1
    assert report.severity_counts == {}
    payload = report.to_dict()
    assert payload["ok"] is True
    assert payload["files_audited"] == 1


def test_syntax_error_fails_closed() -> None:
    report = audit_source_text("def broken(:\n    pass\n", file_path="broken.py")
    assert report.ok is False
    assert any(f.rule_id == "SYNTAX_ERROR" for f in report.findings)
    assert report.severity_counts.get("critical") == 1


def test_blade1_intent_meta_substitution_detected() -> None:
    code = _src(
        "def check_items(items):",
        "    sample = items[:3]",
        "    return len(sample) > 0",
    )
    report = audit_source_text(code)
    assert report.ok is False
    assert any(
        f.blade == BLADE_1 and f.rule_id == "INTENT_META_SUBSTITUTION"
        for f in report.blade1_findings
    )


def test_blade1_tdd_theater_detected() -> None:
    code = _src(
        "def test_example(mock_obj):",
        "    mock_obj.return_value = 42",
        "    assert mock_obj.return_value == 42",
    )
    report = audit_source_text(code)
    assert report.ok is False
    assert any(
        f.blade == BLADE_1 and f.rule_id == "TDD_THEATER"
        for f in report.blade1_findings
    )


def test_blade1_cement_exact_registry_eq_detected() -> None:
    code = _src(
        "def verify_registry(skills):",
        "    return len(skills) == 5",
    )
    report = audit_source_text(code)
    assert report.ok is False
    assert any(
        f.blade == BLADE_1 and f.rule_id == "cement_exact_registry_eq"
        for f in report.blade1_findings
    )


def test_blade1_invented_cap_detected() -> None:
    cap_name = "HARD_CAP" + "_WORKERS"
    code = _src(
        f"{cap_name} = 4",
        "def pick(requested):",
        f"    return min(requested, {cap_name})",
    )
    report = audit_source_text(code)
    assert report.ok is False
    cap_findings = [f for f in report.blade1_findings if f.rule_id == "INVENTED_CAP"]
    assert len(cap_findings) >= 2


def test_blade1_silent_fallback_detected() -> None:
    code = _src(
        "def run_step(fn):",
        "    try:",
        "        return fn()",
        "    except Exception:",
        "        pass",
    )
    report = audit_source_text(code)
    assert report.ok is False
    assert any(
        f.blade == BLADE_1 and f.rule_id == "SILENT_FALLBACK"
        for f in report.blade1_findings
    )


def test_blade1_fake_green_receipt_in_except_detected() -> None:
    code = _src(
        "def run_check(fn):",
        "    try:",
        "        return fn()",
        "    except Exception:",
        "        return {'status': 'passed'}",
    )
    report = audit_source_text(code)
    assert report.ok is False
    assert any(
        f.blade == BLADE_1 and f.rule_id == "FAKE_GREEN_RECEIPT"
        for f in report.blade1_findings
    )


def test_blade2_non_atomic_write_detected() -> None:
    code = _src(
        "from pathlib import Path",
        "def save_state(path: Path):",
        "    Path('DONE.json').write_text('{}', encoding='utf-8')",
    )
    report = audit_source_text(code)
    assert report.ok is False
    assert any(
        f.blade == BLADE_2 and f.rule_id == "NON_ATOMIC_WRITE"
        for f in report.blade2_findings
    )


def test_blade2_unclosed_resource_detected() -> None:
    code = _src(
        "def read_data(path):",
        "    fh = open(path, 'r', encoding='utf-8')",
        "    return fh.read()",
    )
    report = audit_source_text(code)
    assert report.ok is False
    assert any(
        f.blade == BLADE_2 and f.rule_id == "UNCLOSED_RESOURCE"
        for f in report.blade2_findings
    )


def test_blade2_lockless_shared_state_detected() -> None:
    code = _src(
        "from concurrent.futures import ThreadPoolExecutor",
        "RESULTS = []",
        "def worker(item):",
        "    RESULTS.append(item)",
        "def run_all(items):",
        "    with ThreadPoolExecutor() as ex:",
        "        list(ex.map(worker, items))",
    )
    report = audit_source_text(code)
    assert report.ok is False
    assert any(
        f.blade == BLADE_2 and f.rule_id == "LOCKLESS_SHARED_STATE"
        for f in report.blade2_findings
    )


def test_blade2_unbounded_retry_loop_detected() -> None:
    code = _src(
        "import time",
        "def poll_forever(fn):",
        "    while True:",
        "        fn()",
        "        time.sleep(1)",
    )
    report = audit_source_text(code)
    assert report.ok is False
    assert any(
        f.blade == BLADE_2 and f.rule_id == "UNBOUNDED_RETRY_LOOP"
        for f in report.blade2_findings
    )


def test_audit_files_and_organ_sources(tmp_path: Path) -> None:
    clean_file = tmp_path / "clean.py"
    clean_file.write_text("VALUE = 1\n", encoding="utf-8")
    dirty_file = tmp_path / "dirty.py"
    dirty_file.write_text(
        _src("try:", "    run()", "except:", "    pass"),
        encoding="utf-8",
    )
    seq_report = audit_files([clean_file, dirty_file])
    assert seq_report.ok is False
    assert seq_report.files_audited == 2
    assert len(seq_report.blade1_findings) >= 1

    map_report = audit_organ_sources({"clean": clean_file})
    assert map_report.ok is True
    assert map_report.files_audited == 1


def test_zero_shelfware_sweeper_surfaces_anti_monkey_paw_audit(tmp_path: Path) -> None:
    ledger = tmp_path / "capability_ledger.jsonl"
    result = run_activation_sweep(
        ledger_path=ledger,
        provenance="synthetic_test",
        repo_root=tmp_path,
    )
    assert "anti_monkey_paw_audit" in result
    audit = result["anti_monkey_paw_audit"]
    assert isinstance(audit, dict)
    assert "ok" in audit
    assert "blade1_findings" in audit
    assert "blade2_findings" in audit
    assert "files_audited" in audit
    assert audit["files_audited"] >= 1
