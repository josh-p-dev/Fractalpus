"""Unit tests for hooks/tool_output_spooled_filter.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks import tool_output_spooled_filter as spool  # noqa: E402


def test_small_output_not_spooled(tmp_path: Path) -> None:
    res = spool.filter_tool_output(
        "small output",
        threshold_bytes=4096,
        spool_dir=tmp_path / "spools",
        ledger_path=tmp_path / "ledger.jsonl",
        live=False,
    )
    assert res["spooled"] is False
    assert res["text"] == "small output"
    assert not (tmp_path / "spools").exists()


def test_write_spool_dedup(tmp_path: Path) -> None:
    payload = "hello world " * 500
    p1, h1 = spool.write_spool(payload, spool_dir=tmp_path / "spools")
    p2, h2 = spool.write_spool(payload, spool_dir=tmp_path / "spools")
    assert p1 == p2
    assert h1 == h2
    assert p1.read_text(encoding="utf-8") == payload
    assert len(list((tmp_path / "spools").glob("*.txt"))) == 1


def test_extract_deterministic_receipts() -> None:
    text = (
        "Command exited with code 1\n"
        "See scripts/jev_tile_search.py and https://github.com/org/repo/pull/208\n"
        "Commit deadbeef1234 merged\n"
        "FAILED tests/test_demo.py::test_x\n"
        "AssertionError: boom\n"
    )
    rec = spool.extract_deterministic_receipts(text)
    assert rec["exit_code"] == 1
    assert "scripts/jev_tile_search.py" in rec["file_paths"]
    assert "deadbeef1234" in rec["shas"]
    assert "https://github.com/org/repo/pull/208" in rec["pr_urls"]
    assert len(rec["failing_assertions"]) >= 2
    assert rec["has_secret_risk"] is False


def test_filter_oversized_offline_compact_card_and_ledger(tmp_path: Path) -> None:
    raw = (
        ("INFO normal log line\n" * 220)
        + "Command exited with code 2\n"
        + "Commit abcdef1234\n"
        + "https://github.com/org/repo/pull/42\n"
        + "AssertionError: expected ok\n"
    )
    assert len(raw.encode("utf-8")) > 4096
    ledger = tmp_path / "routing_ledger.jsonl"
    summarizer_calls: list[str] = []

    def _fake_summarizer(text: str, receipts: dict) -> str:
        summarizer_calls.append("called")
        return "Failure in demo check with exit=2."

    res = spool.filter_tool_output(
        raw,
        threshold_bytes=4096,
        spool_dir=tmp_path / "spools",
        ledger_path=ledger,
        live=False,
        llm_summarizer=_fake_summarizer,
    )
    assert res["spooled"] is True
    assert res["source"] == "offline_deterministic"
    assert res["action"] == "compress_to_receipt"
    assert res["llm_used"] is True
    assert len(summarizer_calls) == 1
    assert res["card_bytes"] <= spool.TARGET_CARD_MAX_BYTES
    assert Path(res["spool_path"]).is_file()
    assert ledger.is_file()
    entry = json.loads(ledger.read_text(encoding="utf-8").strip())
    assert entry["event"] == "spool_filter_prediction"
    assert entry["spool_sha256"] == res["sha256"]


def test_record_spool_reread_brier_calibration(tmp_path: Path) -> None:
    ledger = tmp_path / "routing_ledger.jsonl"
    e_ok = spool.record_spool_reread_label(
        "aaa111",
        was_reread=False,
        predicted_prob=0.8,
        ledger_path=ledger,
    )
    assert e_ok["correct"] == 1
    assert abs(e_ok["brier_error"] - 0.04) < 1e-6

    e_miss = spool.record_spool_reread_label(
        "bbb222",
        was_reread=True,
        predicted_prob=0.9,
        ledger_path=ledger,
    )
    assert e_miss["correct"] == 0
    assert abs(e_miss["brier_error"] - 0.81) < 1e-6

    lines = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2
