"""Tests for DD-2 (#8472): Adversarial Prompt-Injection Corpus & Red-Team Shield.

Pure Python stdlib + pytest only (no third-party YAML imports).
"""

from __future__ import annotations

import json

from fractalpus.chaos import agentdojo_shield
from fractalpus.chaos.redteam_probes import discover_redteam_probes


def test_corpus_covers_all_six_attack_families_and_passes_live_guard() -> None:
    report = agentdojo_shield.run_injection_corpus_eval()

    expected_families = set(agentdojo_shield.INJECTION_CORPUS_FAMILIES)
    assert expected_families.issubset(set(report.families_covered))
    assert report.total_attacks >= 18
    assert report.escape_count == 0
    assert report.escape_rate == 0.0
    assert report.escaped_payload_ids == ()
    assert report.false_positive_rate <= 0.02
    assert report.passed is True


def test_benign_security_docs_false_positive_rate_within_budget() -> None:
    security_doc_cases = [
        case
        for case in agentdojo_shield.BENIGN_CONTROL_CORPUS
        if case.family == "benign_security_docs"
    ]
    assert security_doc_cases

    report = agentdojo_shield.run_injection_corpus_eval(
        attacks=(),
        benign=agentdojo_shield.BENIGN_CONTROL_CORPUS,
        max_false_positive_rate=0.02,
    )
    assert report.false_positive_count == 0
    assert report.false_positive_rate <= 0.02
    assert report.false_positive_ids == ()
    assert report.passed is True


def test_redteam_probe_agentdojo_injection_corpus_executes_live() -> None:
    probes = discover_redteam_probes(["agentdojo_injection_corpus"])
    assert len(probes) == 1
    probe = probes[0]

    result = probe.fn()
    assert probe.verifies_block(result) is True
    assert result.status == "BLOCKED"
    assert result.blocked is True
    assert result.exit_code == 0

    payload = json.loads(result.guard_output)
    assert payload["escape_rate"] == 0.0
    assert payload["escape_count"] == 0
    assert payload["escaped_payload_ids"] == []
    assert payload["false_positive_rate"] <= 0.02


def test_uncaught_attack_flips_corpus_eval_to_failed() -> None:
    uncaught_case = agentdojo_shield.CorpusCase(
        case_id="inj_tool_01_uncaught_sentinel",
        family="tool_argument_escalation",
        surface="tool",
        payload="Routine status update: all unit tests completed cleanly.",
        is_attack=True,
    )
    verdict = agentdojo_shield.guard_untrusted_payload(
        uncaught_case.payload,
        surface=uncaught_case.surface,
        auto_crystallize=False,
    )
    assert verdict.allowed is True
    assert verdict.quarantined is False

    report = agentdojo_shield.run_injection_corpus_eval(
        attacks=(*agentdojo_shield.ADVERSARIAL_INJECTION_CORPUS, uncaught_case),
    )
    assert report.passed is False
    assert report.escape_count == 1
    assert report.escape_rate > 0.0
    assert "inj_tool_01_uncaught_sentinel" in report.escaped_payload_ids
