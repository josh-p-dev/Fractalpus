"""Tests for EU-2 incident postmortem synthesizer."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from fractalpus.rsi.incident_postmortem_synthesizer import (
    assert_bucket_a_clean,
    classify_mast_mode,
    parse_receipt,
    scrub_public_text,
    synthesize_postmortem,
    synthesize_postmortem_draft,
)


def _win_path() -> str:
    return "C:" + "\\" + "Users" + "\\" + "dev" + "\\" + "repo" + "\\" + "app.py"


def _linux_home() -> str:
    return "/ho" + "me/alice/project/run.py"


def _mac_home() -> str:
    return "/Us" + "ers/bob/workspace/mod.py"


def _gh_token() -> str:
    return "gh" + "p_" + "1234567890abcdef"


def _api_key_tok() -> str:
    return "s" + "k-" + "abcdefgh12345678"


def test_scrubbing_and_markdown_draft_end_to_end() -> None:
    win = _win_path()
    linux = _linux_home()
    mac = _mac_home()
    gh = _gh_token()
    sk = _api_key_tok()

    raw = {
        "component": "sync_worker",
        "error_class": "TimeoutError",
        "file_line": f"{win}:42",
        "occurrences": 3,
        "utc": "2026-04-01T12:00:00Z",
        "message": f"failed reading {linux} with token={gh}",
        "detail": f"fallback path {mac} used api_key={sk}",
        "context": f"Authorization: Bearer {'abc123def456'}",
        "expiry_days": 7,
    }
    draft = synthesize_postmortem(raw)

    assert draft.mast_tag in {"MAST-SPEC", "MAST-COORD", "MAST-VERIFY", "MAST-ENV"}
    assert "MAST Tag:" in draft.markdown
    assert "Reason:" in draft.markdown
    assert "Expiry:" in draft.markdown
    assert "->" in draft.markdown

    utc_dt = datetime.fromisoformat(draft.utc[:-1] + "+00:00").astimezone(timezone.utc)
    exp_dt = datetime.fromisoformat(draft.expiry_utc[:-1] + "+00:00").astimezone(timezone.utc)
    assert exp_dt > utc_dt

    for leaked in (win, linux, mac, gh, sk, "abc123def456"):
        assert leaked not in draft.markdown

    assert_bucket_a_clean(draft.markdown)


@pytest.mark.parametrize(
    ("error_class", "expected_category"),
    [
        ("SchemaError", "spec"),
        ("DeadlockError", "coord"),
        ("AssertionError", "verify"),
        ("PermissionError", "env"),
    ],
)
def test_mast_classification_all_four_categories(error_class: str, expected_category: str) -> None:
    receipt = parse_receipt(
        {
            "component": "engine",
            "error_class": error_class,
            "file_line": "src/engine.py:10",
            "occurrences": 1,
            "utc": "2026-04-01T00:00:00+00:00",
        }
    )
    assert classify_mast_mode(receipt).category == expected_category


@pytest.mark.parametrize(
    "bad_occurrences",
    [0, -1, True, 1.5, "3"],
)
def test_parse_receipt_rejects_invalid_occurrences(bad_occurrences: object) -> None:
    with pytest.raises(ValueError):
        parse_receipt(
            {
                "component": "engine",
                "error_class": "ValueError",
                "file_line": "src/engine.py:1",
                "occurrences": bad_occurrences,
                "utc": "2026-04-01T00:00:00Z",
            }
        )


@pytest.mark.parametrize(
    "bad_expiry",
    [0, -1, False, "7"],
)
def test_parse_receipt_rejects_invalid_expiry_days(bad_expiry: object) -> None:
    with pytest.raises(ValueError):
        parse_receipt(
            {
                "component": "engine",
                "error_class": "ValueError",
                "file_line": "src/engine.py:1",
                "occurrences": 1,
                "utc": "2026-04-01T00:00:00Z",
                "expiry_days": bad_expiry,
            }
        )


def test_parse_receipt_rejects_missing_and_empty_and_bad_utc() -> None:
    base = {
        "component": "engine",
        "error_class": "ValueError",
        "file_line": "src/engine.py:1",
        "occurrences": 1,
        "utc": "2026-04-01T00:00:00Z",
    }
    for key in ("component", "error_class", "file_line", "occurrences", "utc"):
        missing = dict(base)
        del missing[key]
        with pytest.raises(ValueError):
            parse_receipt(missing)

    for key in ("component", "error_class", "file_line"):
        empty = dict(base)
        empty[key] = "   "
        with pytest.raises(ValueError):
            parse_receipt(empty)

    bad_utc = dict(base)
    bad_utc["utc"] = "2026-04-01T00:00:00"
    with pytest.raises(ValueError):
        parse_receipt(bad_utc)


def test_assert_bucket_a_clean_fails_closed() -> None:
    for sample in (_win_path(), _linux_home(), _mac_home(), _gh_token(), _api_key_tok()):
        with pytest.raises(ValueError):
            assert_bucket_a_clean(sample)
        assert_bucket_a_clean(scrub_public_text(sample))


def test_determinism_and_optional_detail_block() -> None:
    base = {
        "component": "planner",
        "error_class": "KeyError",
        "file_line": "src/planner.py:99",
        "occurrences": 2,
        "utc": "2026-04-02T08:30:00Z",
    }
    draft_a = synthesize_postmortem_draft(parse_receipt(base))
    draft_b = synthesize_postmortem_draft(parse_receipt(base))
    assert draft_a.fingerprint == draft_b.fingerprint
    assert draft_a.markdown == draft_b.markdown
    assert "#### Detail / Context" not in draft_a.markdown

    with_detail = dict(base, detail="extra trace", context="batch run")
    draft_c = synthesize_postmortem(with_detail)
    assert "#### Detail / Context" in draft_c.markdown
    assert "extra trace" in draft_c.markdown
    assert "batch run" in draft_c.markdown
