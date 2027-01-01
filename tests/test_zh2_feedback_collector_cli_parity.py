"""Tests for capability ledger schema/rollup parity and `fractalpus feedback draft --swarm` CLI parity."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.feedback_cmd import _dispatch_feedback
from fractalpus.feedback.collector import _read_capability_ledger_summary

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(row) for row in rows) + "\n"
    path.write_text(text, encoding="utf-8")


def _run_draft(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    rc = _dispatch_feedback(["draft", *args, "--json"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    return rc, payload


class TestCapabilityLedgerSummaryParity:
    def test_jsonl_live_schema_tokens_saved_est_and_cost_usd_saved(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        _write_jsonl(
            ops_dir / "capability_ledger.jsonl",
            [
                {
                    "event_id": "evt-1",
                    "event_type": "invoked",
                    "tokens_saved_est": 1200,
                    "cost_usd_saved": 0.0125,
                    "time_saved_ms": 350,
                },
                {
                    "event_id": "evt-2",
                    "event_type": "effective",
                    "tokens_saved_est": 800,
                    "cost_usd_saved": 0.0075,
                    "time_saved_ms": 150,
                },
            ],
        )

        summary = _read_capability_ledger_summary(ops_dir)
        assert summary["present"] is True
        assert summary["entries_count"] == 2
        assert summary["invoked"] == 1
        assert summary["effective"] == 1
        assert summary["tokens_saved"] == 2000
        assert summary["estimated_usd_saved"] == pytest.approx(0.02, abs=1e-6)
        assert summary["time_saved_ms"] == 500

    def test_jsonl_legacy_keys_and_integer_counts(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        _write_jsonl(
            ops_dir / "capability_ledger.jsonl",
            [
                {
                    "invoked": 3,
                    "effective": 2,
                    "tokens_saved": 500,
                    "estimated_usd_saved": 0.005,
                    "time_saved_ms": 100,
                },
                {
                    "invoked": 1,
                    "effective": 1,
                    "est_tokens_saved": 300,
                    "usd_saved": 0.003,
                    "time_saved_ms": 200.9,
                },
            ],
        )

        summary = _read_capability_ledger_summary(ops_dir)
        assert summary["present"] is True
        assert summary["entries_count"] == 2
        assert summary["invoked"] == 4
        assert summary["effective"] == 3
        assert summary["tokens_saved"] == 800
        assert summary["estimated_usd_saved"] == pytest.approx(0.008, abs=1e-6)
        assert summary["time_saved_ms"] == 300

    def test_json_summary_dict_live_keys(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "capability_ledger.json").write_text(
            json.dumps(
                {
                    "entries_count": 7,
                    "invoked": 5,
                    "effective": 4,
                    "time_saved_ms": 900,
                    "tokens_saved_est": 4200,
                    "cost_usd_saved": 0.042,
                }
            ),
            encoding="utf-8",
        )

        summary = _read_capability_ledger_summary(ops_dir)
        assert summary["present"] is True
        assert summary["entries_count"] == 7
        assert summary["invoked"] == 5
        assert summary["effective"] == 4
        assert summary["time_saved_ms"] == 900
        assert summary["tokens_saved"] == 4200
        assert summary["estimated_usd_saved"] == pytest.approx(0.042, abs=1e-6)

    @pytest.mark.parametrize("subdir", ["", "telemetry"])
    def test_aggregates_prev_and_current_jsonl_in_ops_and_telemetry(
        self, tmp_path: Path, subdir: str
    ) -> None:
        ops_dir = tmp_path / ".ops"
        ledger_dir = ops_dir / subdir if subdir else ops_dir
        _write_jsonl(
            ledger_dir / "capability_ledger.prev.jsonl",
            [
                {
                    "event_id": "prev-1",
                    "event_type": "invoked",
                    "tokens_saved_est": 100,
                    "cost_usd_saved": 0.001,
                    "time_saved_ms": 50,
                }
            ],
        )
        _write_jsonl(
            ledger_dir / "capability_ledger.jsonl",
            [
                {
                    "event_id": "curr-1",
                    "event_type": "effective",
                    "tokens_saved_est": 250,
                    "cost_usd_saved": 0.0025,
                    "time_saved_ms": 75,
                }
            ],
        )

        summary = _read_capability_ledger_summary(ops_dir)
        assert summary["present"] is True
        assert summary["entries_count"] == 2
        assert summary["invoked"] == 1
        assert summary["effective"] == 1
        assert summary["tokens_saved"] == 350
        assert summary["estimated_usd_saved"] == pytest.approx(0.0035, abs=1e-6)
        assert summary["time_saved_ms"] == 125

    def test_only_prev_jsonl_present(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        _write_jsonl(
            ops_dir / "capability_ledger.prev.jsonl",
            [
                {
                    "event_id": "only-prev-1",
                    "event_type": "invoked",
                    "tokens_saved_est": 600,
                    "cost_usd_saved": 0.006,
                }
            ],
        )

        summary = _read_capability_ledger_summary(ops_dir)
        assert summary["present"] is True
        assert summary["entries_count"] == 1
        assert summary["invoked"] == 1
        assert summary["effective"] == 0
        assert summary["tokens_saved"] == 600
        assert summary["estimated_usd_saved"] == pytest.approx(0.006, abs=1e-6)

    def test_deduplicates_event_id_across_prev_and_current_and_keeps_missing_id(
        self, tmp_path: Path
    ) -> None:
        ops_dir = tmp_path / ".ops"
        _write_jsonl(
            ops_dir / "capability_ledger.prev.jsonl",
            [
                {
                    "event_id": "dup-1",
                    "event_type": "invoked",
                    "tokens_saved_est": 100,
                    "cost_usd_saved": 0.001,
                },
                {
                    "event_type": "invoked",
                    "tokens_saved_est": 50,
                    "cost_usd_saved": 0.0005,
                },
            ],
        )
        _write_jsonl(
            ops_dir / "capability_ledger.jsonl",
            [
                {
                    "event_id": "dup-1",
                    "event_type": "invoked",
                    "tokens_saved_est": 100,
                    "cost_usd_saved": 0.001,
                },
                {
                    "event_id": "",
                    "event_type": "effective",
                    "tokens_saved_est": 75,
                    "cost_usd_saved": 0.00075,
                },
                {
                    "event_id": "unique-2",
                    "event_type": "effective",
                    "tokens_saved_est": 200,
                    "cost_usd_saved": 0.002,
                },
            ],
        )

        summary = _read_capability_ledger_summary(ops_dir)
        assert summary["present"] is True
        assert summary["entries_count"] == 4
        assert summary["invoked"] == 2
        assert summary["effective"] == 2
        assert summary["tokens_saved"] == 425
        assert summary["estimated_usd_saved"] == pytest.approx(0.00425, abs=1e-6)


class TestFeedbackDraftSwarmFlagParity:
    def test_draft_swarm_flag_sets_gearing_swarm(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, payload = _run_draft(["--repo-root", str(tmp_path), "--swarm"], capsys)
        assert rc == 0
        assert payload["status"] == "ok"
        assert payload["gearing"] == "swarm"
        assert payload["raw_metadata"]["gearing"] == "swarm"
        assert "- **gearing**: swarm" in payload["markdown"]

    def test_draft_swarm_with_matching_gearing_swarm_succeeds(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, payload = _run_draft(
            ["--repo-root", str(tmp_path), "--swarm", "--gearing", "swarm"], capsys
        )
        assert rc == 0
        assert payload["status"] == "ok"
        assert payload["gearing"] == "swarm"
        assert payload["raw_metadata"]["gearing"] == "swarm"
        assert "- **gearing**: swarm" in payload["markdown"]

    def test_draft_swarm_with_conflicting_gearing_exits_2(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, payload = _run_draft(
            ["--repo-root", str(tmp_path), "--swarm", "--gearing", "fast"], capsys
        )
        assert rc == 2
        assert payload["status"] == "error"
        assert "conflict" in payload["error"].lower()

    def test_draft_custom_gearing_without_swarm_flows_through(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, payload = _run_draft(
            ["--repo-root", str(tmp_path), "--gearing", "custom-profile"], capsys
        )
        assert rc == 0
        assert payload["status"] == "ok"
        assert payload["gearing"] == "custom-profile"
        assert payload["raw_metadata"]["gearing"] == "custom-profile"
        assert "- **gearing**: custom-profile" in payload["markdown"]


class TestFeedbackSkillDocParity:
    def test_skill_md_section_3_includes_focus_gearing_swarm_and_consent_phrase(self) -> None:
        skill_path = REPO_ROOT / "skills" / "feedback" / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")
        section_3 = text.split("## 3.", maxsplit=1)[1].split("## 4.", maxsplit=1)[0]
        assert "--focus" in section_3
        assert "--gearing" in section_3
        assert "--swarm" in section_3
        assert "I consent to public submission of this feedback." in text
