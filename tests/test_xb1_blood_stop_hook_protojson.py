"""Regression tests for XB-1 (#7360): direct-Blood Stop hook protojson contract.

Ensures `fractalpus-native/hooks/dispatchers.blood`'s `run_stop()` emits only
Antigravity protojson-accepted top-level fields (`systemMessage`, `decision`,
`reason`) and never leaks internal `stop_consolidate` telemetry keys onto stdout,
while keeping consolidation persistence intact.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DISPATCHERS_BLOOD = REPO_ROOT / "fractalpus-native" / "hooks" / "dispatchers.blood"
HOOKS_TESTS_BLOOD = REPO_ROOT / "fractalpus-native" / "hooks" / "hooks_tests.blood"

PROTOJSON_ALLOWED_KEYS = frozenset({"systemMessage", "decision", "reason"})
FORBIDDEN_STOP_STDOUT_KEYS = (
    "organ",
    "effective",
    "budget_exceeded",
    "scanned_lines",
    "promoted_count",
    "tier_b_queued_count",
    "scars_written_count",
    "federation_consent_state",
    "federation_allowed",
    "local_only",
    "federation_emitted",
    "rollup_written",
)


def _extract_run_stop_body(source: str) -> str:
    match = re.search(r"priv fn run_stop\(\)[\s\S]*?\n\}", source)
    assert match is not None, "run_stop() not found in dispatchers.blood"
    return match.group(0)


def test_run_stop_does_not_emit_evaluate_stop_consolidate_summary() -> None:
    source = DISPATCHERS_BLOOD.read_text(encoding="utf-8")
    body = _extract_run_stop_body(source)

    assert "evaluate_stop_consolidate(root, event)" in body, (
        "run_stop() must still execute evaluate_stop_consolidate for persistence"
    )
    assert "return emit_json_line(out)" not in body, (
        "run_stop() must not emit raw evaluate_stop_consolidate JSON to stdout"
    )

    emitted_literals = re.findall(r'emit_json_line\("((?:\\.|[^"\\])*)"\)', body)
    assert emitted_literals, "Expected at least one emit_json_line literal in run_stop()"

    for raw_lit in emitted_literals:
        unescaped = bytes(raw_lit, "utf-8").decode("unicode_escape")
        parsed = json.loads(unescaped)
        assert isinstance(parsed, dict)
        extra_keys = set(parsed.keys()) - PROTOJSON_ALLOWED_KEYS
        assert not extra_keys, f"Non-protojson keys in run_stop stdout: {sorted(extra_keys)}"
        for forbidden in FORBIDDEN_STOP_STDOUT_KEYS:
            assert forbidden not in parsed
        if "decision" in parsed:
            assert isinstance(parsed["decision"], str)
            assert parsed["decision"] in {"allow", "deny"}
        if "reason" in parsed:
            assert isinstance(parsed["reason"], str)
        if "systemMessage" in parsed:
            assert isinstance(parsed["systemMessage"], str)


def test_run_stop_emits_allow_decision_round_trip() -> None:
    source = DISPATCHERS_BLOOD.read_text(encoding="utf-8")
    body = _extract_run_stop_body(source)
    assert 'emit_json_line("{\\"decision\\":\\"allow\\"}")' in body

    round_tripped = json.loads(json.dumps({"decision": "allow"}))
    assert round_tripped == {"decision": "allow"}
    assert set(round_tripped.keys()) <= PROTOJSON_ALLOWED_KEYS


def test_hooks_tests_assert_protojson_and_ledger_persistence() -> None:
    source = HOOKS_TESTS_BLOOD.read_text(encoding="utf-8")
    assert 'bb1_parse_decision(line_noop) is .Some("allow")' in source
    assert 'bb1_parse_decision(line_real) is .Some("allow")' in source
    assert 'bb1_parse_decision(ev_line) is .Some("allow")' in source
    assert "/root_ev/.ops/capability_ledger.jsonl" in source
