"""Tests for EA-1 #8687 3-OS Ghost Hands Resilience & Canon Law 1 Crucible."""

from __future__ import annotations

import json
import pathlib
import re

from fractalpus.crucibles import run_ghost_hands_3os_resilience_crucible
from fractalpus.crucibles.ghost_hands_3os_resilience_crucible import (
    RECEIPT_SCHEMA,
    diagnose_3os_preflight,
    redact_receipt_text,
    run_canon_law1_audit,
    run_human_yield_check,
    run_privacy_shield_check,
    write_receipt_atomic,
)


def _join(*parts: str) -> str:
    return "".join(parts)


def test_canon_law1_audit_clean_and_bypasses() -> None:
    report = run_canon_law1_audit()
    assert report["ok"] is True
    assert report["canon_law1_bypasses"] == 0
    assert report["all_bypasses_detected"] is True
    assert report["synthetic_bypasses_tested"] >= 7
    assert all(p["detected"] is True for p in report["bypass_probes"])


def test_canon_law1_audit_fails_closed_on_dirty_workflow() -> None:
    dirty = [{"action": "mouse_click", "backend": "sendinput", "cmd": _join("fluid", "synth a.sf2")}]
    report = run_canon_law1_audit(clean_actions=dirty)
    assert report["ok"] is False
    assert report["canon_law1_bypasses"] == 1


def test_3os_preflight_unconditional_all_platforms() -> None:
    preflight = diagnose_3os_preflight()
    assert preflight["ok"] is True
    assert preflight["platforms_checked"] == ["windows", "macos", "linux"]
    for os_name in ("windows", "macos", "linux"):
        entry = preflight["platforms"][os_name]
        assert entry["ok"] is True
        assert entry["checks"]
        assert all(check["guidance"] for check in entry["checks"])


def test_human_yield_under_50ms() -> None:
    result = run_human_yield_check(iterations=10)
    assert result["ok"] is True
    assert result["all_verdicts_correct"] is True
    assert result["max_latency_ms"] < 50.0


def test_privacy_shield_masking_and_redaction() -> None:
    result = run_privacy_shield_check()
    assert result["ok"] is True
    assert result["unredacted_is_black"] is False
    assert result["redacted_is_black"] is True
    assert result["token_masked"] is True

    secret = _join("sk-", "ABCDEFGHIJ123456")
    assert secret not in redact_receipt_text(f"auth={secret}")


def test_full_crucible_and_atomic_receipt(tmp_path: pathlib.Path) -> None:
    out_file = tmp_path / "nested" / "receipt.json"
    receipt = run_ghost_hands_3os_resilience_crucible(receipt_path=out_file)
    assert receipt["schema"] == RECEIPT_SCHEMA
    assert receipt["ok"] is True
    assert receipt["canon_law1_bypasses"] == 0
    assert re.fullmatch(r"[0-9a-f]{64}", receipt["sha256"]) is not None

    disk = json.loads(out_file.read_text(encoding="utf-8"))
    assert disk == receipt

    written = write_receipt_atomic(receipt, tmp_path / "second.json")
    assert written.exists()
