"""Tests for the 3-Gear Determinism-Collapse Detector Auditor Cell."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.auditor_cells.determinism_collapse_auditor import (
    DETERMINISM_COLLAPSE_KIND,
    OPENROUTER_FLOOR_MODEL,
    SCHEMA_VERSION,
    audit_determinism_collapse,
    main,
    scan_python_determinism_facts,
)
from fractalpus.auditor_cells.philosophy_violation_auditor import (
    audit_philosophy_violations,
    run_determinism_collapse_audit,
)
from fractalpus.smartscripts.auto_composer_packs.catalog import (
    discover_all_portal_pack_ids,
    match_curated_portal_for_command,
    validate_curated_portal_packs,
    validate_portal_pack,
)


def _write_py(root: Path, rel_path: str, source: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")
    return target


def test_flags_pure_python_semantic_regex_monolith(tmp_path: Path) -> None:
    monolith = '''"""Semantic judgment done entirely via regex."""
import re

_CONTRADICTION_RE = re.compile(r"contradict|inconsistent|policy_violation", re.I)
_CI_ROOT_CAUSE_RE = re.compile(r"root_cause|ci_fail|traceback|oom", re.I)
_SHELL_INTENT_RE = re.compile(r"rm\\s+-rf|force-push|drop\\s+table", re.I)


def analyze_doc_contradiction(text: str) -> bool:
    return bool(_CONTRADICTION_RE.search(text))


def classify_ci_root_cause(log: str) -> bool:
    return bool(_CI_ROOT_CAUSE_RE.search(log))


def check_shell_intent(cmd: str) -> bool:
    return bool(_SHELL_INTENT_RE.search(cmd))
'''
    _write_py(tmp_path, "fractalpus/semantic_monolith.py", monolith)

    facts = scan_python_determinism_facts(tmp_path / "fractalpus/semantic_monolith.py", tmp_path)
    assert facts["is_candidate"] is True
    assert facts["regex_count"] >= 6
    assert facts["semantic_signal_count"] >= 2
    assert facts["has_s1_jev"] is False
    assert facts["has_s2_openrouter"] is False
    cats = set(facts["semantic_categories"])
    assert "doc_truth_contradiction" in cats
    assert "ci_root_cause" in cats
    assert "shell_intent" in cats

    report = audit_determinism_collapse(tmp_path, mode="offline")
    assert report.schema_version == SCHEMA_VERSION
    assert len(report.findings) == 1
    finding = report.findings[0]
    assert finding.kind == DETERMINISM_COLLAPSE_KIND
    assert finding.path == "fractalpus/semantic_monolith.py"
    assert finding.line_spans
    assert finding.regex_count >= 6
    assert set(finding.migration_plan) >= {
        "s0_keep",
        "s1_jev_gate",
        "s2_openrouter_synth",
        "portal_dag_sketch",
    }


def test_does_not_flag_legitimate_lexical_s0_regexes(tmp_path: Path) -> None:
    lexical_source = '''"""Legitimate lexical System-0 regex utilities."""
import re

SEMVER_RE = re.compile(r"^\\d+\\.\\d+\\.\\d+$")
AUTOGEN_RE = re.compile(r"<!-- FRACTALPUS:AUTOGEN:START -->(.*?)<!-- FRACTALPUS:AUTOGEN:END -->", re.S)
SHA256_RE = re.compile(r"\\b[0-9a-f]{64}\\b")
URL_RE = re.compile(r"https?://\\S+")
SECRET_API_KEY_RE = re.compile(r"(?:sk-[a-zA-Z0-9]+|ghp_[a-zA-Z0-9]+|api_key=\\S+)")
USER_HOME_PATH_RE = re.compile(r"(/Users/[^/]+|/home/[^/]+)")


def validate_semver(value: str) -> bool:
    return bool(SEMVER_RE.fullmatch(value))


def extract_autogen_span(doc: str) -> list[str]:
    return AUTOGEN_RE.findall(doc)


def is_sha256_digest(digest: str) -> bool:
    return bool(SHA256_RE.fullmatch(digest))


def extract_urls(text: str) -> list[str]:
    return URL_RE.findall(text)


def redact_secrets(text: str) -> str:
    cleaned = SECRET_API_KEY_RE.sub("[REDACTED]", text)
    return USER_HOME_PATH_RE.sub("[HOME]", cleaned)


def count_commands_and_skills(markdown: str) -> tuple[int, int]:
    cli_command_count = len(re.findall(r"^fractalpus\\s+\\w+", markdown, re.M))
    skill_count = len(re.findall(r"^skill:\\s+\\w+", markdown, re.M))
    return cli_command_count, skill_count
'''
    py_path = _write_py(tmp_path, "fractalpus/lexical_utils.py", lexical_source)

    facts = scan_python_determinism_facts(py_path, tmp_path)
    assert facts["regex_count"] > 0
    assert facts["lexical_s0_count"] > 0
    assert facts["is_candidate"] is False

    report = audit_determinism_collapse(tmp_path, mode="offline")
    assert report.candidates_evaluated == 0
    assert report.findings == ()


def test_does_not_flag_module_already_delegating_to_s1_and_s2(tmp_path: Path) -> None:
    delegated_source = '''"""Module that already uses the 3-Gear S0 + S1 Jev + S2 OpenRouter pattern."""
import re
from fractalpus import jev_adapter
from fractalpus.intel.openrouter_client import OpenRouterClient

_CONTRADICTION_RE = re.compile(r"contradict|inconsistent", re.I)
_CI_ROOT_CAUSE_RE = re.compile(r"root_cause|ci_fail|traceback", re.I)
_SHELL_INTENT_RE = re.compile(r"rm\\s+-rf|force-push", re.I)


def run_3gear_audit(text: str) -> dict:
    facts = {
        "has_contradiction": bool(_CONTRADICTION_RE.search(text)),
        "has_ci_fail": bool(_CI_ROOT_CAUSE_RE.search(text)),
        "has_shell_intent": bool(_SHELL_INTENT_RE.search(text)),
    }
    decision = jev_adapter.ask_pack(facts, [{"id": "flag", "type": "noul"}])
    client = OpenRouterClient(cache_enabled=True)
    return {"jev": decision, "s2": client.ask_json("synthesize")}
'''
    py_path = _write_py(tmp_path, "fractalpus/already_3gear.py", delegated_source)

    facts = scan_python_determinism_facts(py_path, tmp_path)
    assert facts["has_s1_jev"] is True
    assert facts["has_s2_openrouter"] is True
    assert facts["is_candidate"] is False

    report = audit_determinism_collapse(tmp_path, mode="offline")
    assert report.candidates_evaluated == 0
    assert report.findings == ()


def test_offline_mode_emits_honest_receipts(tmp_path: Path) -> None:
    _write_py(
        tmp_path,
        "fractalpus/offline_target.py",
        """import re
def check_contradiction(text: str) -> bool:
    return bool(re.search(r"contradict|inconsistent", text))
def check_ci_root_cause(log: str) -> bool:
    return bool(re.search(r"root_cause|ci_fail", log))
""",
    )

    report = audit_determinism_collapse(tmp_path, mode="offline")
    assert report.engine == "deterministic_structural_probe"
    assert report.receipts["mode"] == "offline"
    assert report.receipts["jev_s1_invoked"] is False
    assert report.receipts["s2_openrouter_invoked"] is False
    assert report.receipts["jev_call_ids"] == []
    assert report.receipts["openrouter_models"] == []
    assert report.receipts["openrouter_cache_hits"] == 0
    assert report.receipts["s0_elapsed_ms"] >= 0
    assert report.findings[0].engine == "deterministic_structural_probe"


def test_injected_s1_s2_mode_filters_and_prescribes(tmp_path: Path) -> None:
    _write_py(
        tmp_path,
        "fractalpus/real_collapse.py",
        """import re
def check_doc_contradiction(text: str) -> bool:
    return bool(re.search(r"contradict|policy_violation", text))
def check_ci_root_cause(log: str) -> bool:
    return bool(re.search(r"root_cause|traceback", log))
""",
    )
    _write_py(
        tmp_path,
        "fractalpus/false_pos_lexical.py",
        """import re
def check_doc_contradiction(text: str) -> bool:
    return bool(re.search(r"contradict|stale_doc", text))
def check_slop_theater(text: str) -> bool:
    return bool(re.search(r"slop|theater", text))
""",
    )
    _write_py(
        tmp_path,
        "fractalpus/false_pos_3gear.py",
        """import re
def check_shell_intent(cmd: str) -> bool:
    return bool(re.search(r"rm\\s+-rf|force-push", cmd))
def check_scar_noise(log: str) -> bool:
    return bool(re.search(r"flaky|transient|real_scar", log))
""",
    )

    s1_seen: list[str] = []
    s2_seen: list[str] = []

    def fake_s1(cand: dict[str, Any]) -> dict[str, Any]:
        rel = str(cand["path"])
        s1_seen.append(rel)
        if rel.endswith("false_pos_lexical.py"):
            return {
                "is_determinism_collapse": False,
                "classification": "LEGITIMATE_LEXICAL_S0",
                "severity_score": 0.1,
                "confidence": 0.94,
                "jev_call_id": "jev-call-lex",
            }
        if rel.endswith("false_pos_3gear.py"):
            return {
                "is_determinism_collapse": False,
                "classification": "ALREADY_3_GEAR",
                "severity_score": 0.05,
                "confidence": 0.96,
                "jev_call_id": "jev-call-3g",
            }
        return {
            "is_determinism_collapse": True,
            "classification": "DETERMINISM_COLLAPSE",
            "severity_score": 0.88,
            "confidence": 0.93,
            "jev_call_id": "jev-call-real",
        }

    def fake_s2(cand: dict[str, Any]) -> dict[str, Any]:
        s2_seen.append(str(cand["path"]))
        return {
            "is_determinism_collapse": True,
            "severity": "critical",
            "explanation": "S2 confirmed semantic regex monolith without delegation.",
            "s0_keep": "Keep line extraction and AST facts in S0.",
            "s1_jev_gate": "Gate doc contradiction and CI root-cause via Jev ask_pack.",
            "s2_openrouter_synth": "Synthesize remediation plan via OpenRouterClient.",
            "portal_dag_sketch": "S0 -> S1(jev) -> [flagged] S2(openrouter) -> report",
            "confidence": 0.97,
            "openrouter_model": OPENROUTER_FLOOR_MODEL,
            "cache_hit": True,
        }

    report = audit_determinism_collapse(
        tmp_path,
        mode="auto",
        s1_client=fake_s1,
        s2_client=fake_s2,
    )

    assert len(s1_seen) == 3
    assert s2_seen == ["fractalpus/real_collapse.py"]
    assert report.candidates_evaluated == 3
    assert len(report.findings) == 1
    assert report.engine == "jev_s1+s2_openrouter"
    assert report.receipts["jev_s1_invoked"] is True
    assert report.receipts["s2_openrouter_invoked"] is True
    assert set(report.receipts["jev_call_ids"]) == {
        "jev-call-lex",
        "jev-call-3g",
        "jev-call-real",
    }
    assert report.receipts["openrouter_models"] == [OPENROUTER_FLOOR_MODEL]
    assert report.receipts["openrouter_cache_hits"] == 1

    finding = report.findings[0]
    assert finding.path == "fractalpus/real_collapse.py"
    assert finding.severity == "critical"
    assert finding.jev_call_id == "jev-call-real"
    assert finding.openrouter_model == OPENROUTER_FLOOR_MODEL
    assert finding.cache_hit is True
    assert finding.migration_plan == {
        "s0_keep": "Keep line extraction and AST facts in S0.",
        "s1_jev_gate": "Gate doc contradiction and CI root-cause via Jev ask_pack.",
        "s2_openrouter_synth": "Synthesize remediation plan via OpenRouterClient.",
        "portal_dag_sketch": "S0 -> S1(jev) -> [flagged] S2(openrouter) -> report",
    }


def test_cli_main_json_offline_emits_valid_report(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_py(
        tmp_path,
        "fractalpus/cli_sample.py",
        """import re
def detect_contradiction(text: str) -> bool:
    return bool(re.search(r"contradict|inconsistent", text))
def detect_shell_intent(cmd: str) -> bool:
    return bool(re.search(r"rm\\s+-rf|force-push", cmd))
""",
    )

    rc = main(["--repo-root", str(tmp_path), "--mode", "offline", "--json"])
    assert rc == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["engine"] == "deterministic_structural_probe"
    assert payload["files_scanned"] == 1
    assert payload["candidates_evaluated"] == 1
    assert len(payload["findings"]) == 1
    assert payload["receipts"]["mode"] == "offline"
    assert payload["receipts"]["jev_s1_invoked"] is False
    assert payload["receipts"]["s2_openrouter_invoked"] is False
    assert payload["receipts"]["s0_elapsed_ms"] >= 0


def test_portal_pack_discovery_validation_and_command_matching() -> None:
    discovered = discover_all_portal_pack_ids()
    assert "determinism-collapse-audit" in discovered

    single_val = validate_portal_pack("determinism-collapse-audit")
    assert single_val["valid"] is True
    assert single_val["errors"] == []

    curated_val = validate_curated_portal_packs()
    assert curated_val["valid"] is True
    assert curated_val["errors"] == []

    match_cli = match_curated_portal_for_command(
        "python -m fractalpus.auditor_cells.determinism_collapse_auditor --json"
    )
    assert isinstance(match_cli, dict)
    assert match_cli["pack_id"] == "determinism-collapse-audit"
    assert match_cli["advisory_only"] is True

    match_short = match_curated_portal_for_command("determinism-collapse audit")
    assert isinstance(match_short, dict)
    assert match_short["pack_id"] == "determinism-collapse-audit"


def test_philosophy_violation_auditor_wiring(tmp_path: Path) -> None:
    _write_py(
        tmp_path,
        "fractalpus/wired_sample.py",
        """import re
def detect_contradiction(text: str) -> bool:
    return bool(re.search(r"contradict|inconsistent", text))
def detect_ci_root_cause(log: str) -> bool:
    return bool(re.search(r"root_cause|ci_fail", log))
""",
    )

    pva_report = audit_philosophy_violations(
        tmp_path,
        mode="offline",
        include_determinism_collapse=True,
    )
    assert "determinism_collapse_report" in pva_report.receipts
    det_payload = pva_report.receipts["determinism_collapse_report"]
    assert det_payload["schema_version"] == SCHEMA_VERSION
    assert det_payload["engine"] == "deterministic_structural_probe"
    assert len(det_payload["findings"]) == 1

    direct_report = run_determinism_collapse_audit(tmp_path, mode="offline")
    assert direct_report.schema_version == SCHEMA_VERSION
    assert len(direct_report.findings) == 1
    assert direct_report.findings[0].path == "fractalpus/wired_sample.py"
