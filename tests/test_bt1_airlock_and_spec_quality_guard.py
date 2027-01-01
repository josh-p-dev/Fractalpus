"""Adversarial tests for BT-1 #8261: Fail-Closed Public Airlock & 3-Gear Spec Quality Guard."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.board_cells import lifecycle
from fractalpus.board_cells.spec_quality_guard import (
    evaluate_living_memory_s0,
    evaluate_spec_quality_jev,
    evaluate_spec_quality_s0,
)
from fractalpus.security.github_airlock_gate import (
    AirlockBlockedError,
    check_github_egress_airlock,
    enforce_github_airlock,
)


def _synth_win_users_encoded() -> str:
    return "C:%5C" + "U" + "sers%5C" + "alice%5C" + "secret.txt"


def _synth_secret_assign() -> str:
    return "API_" + "KEY=" + "tok_" + "9876543210abcdef"


def test_airlock_blocks_url_encoded_local_path() -> None:
    payload = f"Log path was {_synth_win_users_encoded()} during failure."
    with pytest.raises(AirlockBlockedError) as exc_info:
        check_github_egress_airlock(payload, field_name="body", repo_visibility="public")
    err = exc_info.value
    assert err.receipt["blocked"] is True
    assert err.receipt["clean"] is False
    # Zero-echo invariant (AIR-4): never echo username or raw path
    assert "alice" not in str(err)
    assert "alice" not in json.dumps(err.receipt)
    assert any(h["category"] == "local_path" for h in err.receipt["hits"])


def test_airlock_blocks_unknown_visibility_with_secret_assignment() -> None:
    secret_line = _synth_secret_assign()
    with pytest.raises(AirlockBlockedError) as exc_info:
        enforce_github_airlock({"title": "Bug report", "body": f"Env: {secret_line}"}, repo_visibility="unknown")
    receipt = exc_info.value.receipt
    assert receipt["blocked"] is True
    assert receipt["repo_visibility"] == "unknown"
    assert "9876543210abcdef" not in json.dumps(receipt)
    assert any(h["rule_id"] == "generic_secret_assignment" for h in receipt["hits"])


def test_airlock_blocks_raw_ops_prompt_dump() -> None:
    with pytest.raises(AirlockBlockedError) as exc_info:
        check_github_egress_airlock(
            "Dumping clean text with no regex secret.",
            field_name="body",
            repo_visibility="unknown",
            source=".ops/prompts/private_shift.md",
        )
    receipt = exc_info.value.receipt
    assert receipt["blocked"] is True
    assert receipt["source_blocked"] is True
    assert any(h["category"] == "source_allowlist" for h in receipt["hits"])


def test_slop_500_word_boilerplate_rejected() -> None:
    boilerplate = " ".join(["This task improves overall engineering quality and maintainability."] * 70)
    body = f"{boilerplate}\n- tests pass\n- code is clean\n- works as expected\n"
    res = evaluate_spec_quality_s0("Improve quality", body, repo_root=Path.cwd())
    assert res["passed"] is False
    assert any(r.startswith("SLOP-1:") for r in res["reasons"])
    assert any(r.startswith("SLOP-2:") for r in res["reasons"])


def test_slop_repeated_siblings_blocked() -> None:
    template = (
        "Update `fractalpus/security/egress_redactor.py` to normalize token handling. "
        "Before: raw token returned. After: redacted marker returned for failing input."
    )
    sibling = (
        "Update `fractalpus/security/egress_redactor.py` to normalize token handling. "
        "Before: raw token returned. After: redacted marker returned for failing input case."
    )
    res = evaluate_spec_quality_s0("Sibling ticket", template, sibling_bodies=[sibling])
    assert res["passed"] is False
    assert res["max_sibling_jaccard"] > 0.65
    assert any(r.startswith("SLOP-3:") for r in res["reasons"])


def test_slop_short_grounded_ticket_accepted() -> None:
    body = (
        "Fix URL-encoded path bypass in `fractalpus/security/github_airlock_gate.py` "
        "inside `_scan_text`. "
        "Failing input: percent-encoded user profile path. "
        "Before: returns clean=True. "
        "After: raises AirlockBlockedError with zero-echo receipt."
    )
    res = evaluate_spec_quality_s0("Fix encoded path bypass", body)
    assert res["passed"] is True
    assert res["grounded"] is True
    assert res["has_observable_delta"] is True


def test_slop_no_jev_key_honest_gear_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    body = (
        "Patch `fractalpus/board_cells/intake_guard.py` `guard_outgoing_payload`. "
        "Before: skipped airlock. After: calls enforce_github_airlock."
    )
    res = evaluate_spec_quality_jev("Wire airlock", body)
    assert res["gear_used"] == "s0_deterministic"
    assert res["s1_status"] == "skipped_no_key"
    assert res["passed"] is True


def test_hotfix_p0_escape_valve(capsys: pytest.CaptureFixture[str]) -> None:
    args = argparse.Namespace(
        repo="josh-p-dev/Fractalpus",
        title="P0 outage fix",
        title_file=None,
        body="Emergency rollback",
        body_file=None,
        label=[],
        milestone=None,
        epic=None,
        dry_run=True,
        hotfix=True,
        reason="production outage mitigation",
        auto_enrich=False,
        enforce_spec_quality=True,
        allow_duplicate=False,
    )
    with patch.object(lifecycle, "resolve_repo", return_value="josh-p-dev/Fractalpus"):
        rc = lifecycle.cmd_create(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert "needs:post-incident-enrichment" in out["labels"]
    assert out["spec_quality"]["hotfix"] is True
    assert out["spec_quality"]["gear_used"] == "hotfix_escape_valve"

    lm = evaluate_living_memory_s0(
        "## Living Memory Update\n"
        "- decisions_made: shipped hotfix\n"
        "- surprises_and_scars: none\n"
        "- behavioral_verification: pytest passed\n"
        "- drift_check: clean\n"
    )
    assert lm["passed"] is True
