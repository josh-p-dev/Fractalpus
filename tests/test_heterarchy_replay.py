from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "heterarchy_replay.py"


def _write_jsonl(path: Path, entries: list[dict | str]) -> Path:
    lines: list[str] = []
    for entry in entries:
        if isinstance(entry, str):
            lines.append(entry)
        else:
            lines.append(json.dumps(entry))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _run_cli(jsonl_path: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT_PATH), str(jsonl_path), *extra_args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_json(jsonl_path: Path, strict: bool = False) -> tuple[subprocess.CompletedProcess[str], dict]:
    args = ["--json"]
    if strict:
        args.append("--strict")
    proc = _run_cli(jsonl_path, *args)
    report = json.loads(proc.stdout)
    return proc, report


def _base_event(
    event_type: str,
    *,
    ts: str = "2026-12-21T21:00:00Z",
    question_id: str = "q-1",
    actor: str = "peer-a",
    generation: int = 1,
    **extra,
) -> dict:
    payload = {
        "timestamp": ts,
        "event_type": event_type,
        "question_id": question_id,
        "actor": actor,
        "generation": generation,
    }
    payload.update(extra)
    return payload


def test_normal_contested_transfer(tmp_path: Path) -> None:
    log_path = _write_jsonl(
        tmp_path / "decision_log.jsonl",
        [
            _base_event(
                "council_formed",
                ts="2026-12-21T21:00:00Z",
                actor="peer-a",
                generation=1,
                affected_peers=["peer-a", "peer-b"],
                reason="contested interface",
                settling_check="pytest -q",
            ),
            _base_event(
                "lease_transferred",
                ts="2026-12-21T21:00:05Z",
                actor="peer-b",
                generation=2,
                from_owner="peer-a",
                to_owner="peer-b",
                evidence_kind="both_sides_check",
                evidence_score=3,
                digest="sha256:abc123",
                summary="reproduced both sides",
            ),
            _base_event(
                "decision_submitted",
                ts="2026-12-21T21:00:10Z",
                actor="peer-b",
                generation=2,
                check_passed=True,
                decision="use option B",
            ),
            _base_event(
                "contract_published",
                ts="2026-12-21T21:00:12Z",
                actor="peer-b",
                generation=2,
                decision="use option B",
            ),
            _base_event(
                "dependents_woken",
                ts="2026-12-21T21:00:13Z",
                actor="peer-b",
                generation=2,
                affected_peers=["peer-a"],
            ),
            _base_event(
                "council_dissolved",
                ts="2026-12-21T21:00:15Z",
                actor="peer-b",
                generation=2,
                outcome="resolved",
            ),
        ],
    )

    proc, report = _run_json(log_path, strict=True)
    assert proc.returncode == 0, proc.stderr
    assert report["event_count"] == 6
    assert report["anomalies"] == []

    assert len(report["evidence_entries"]) >= 1
    ev = report["evidence_entries"][0]
    assert ev["evidence_kind"] == "both_sides_check"
    assert ev["evidence_score"] == 3

    deferral_types = [d["event_type"] for d in report["deferrals"]]
    assert "council_formed" in deferral_types
    assert "lease_transferred" in deferral_types

    assert len(report["mind_changes"]) == 1
    mc = report["mind_changes"][0]
    assert mc["from_owner"] == "peer-a"
    assert mc["to_owner"] == "peer-b"
    assert mc["from_score"] == 0
    assert mc["to_score"] == 3
    assert mc["delta"] == 3

    assert report["last_manager_unnecessary_at"] is not None
    assert report["last_manager_unnecessary_at"]["question_id"] == "q-1"
    assert report["last_manager_unnecessary_at"]["event_type"] == "council_dissolved"


def test_rejected_late_decision_not_anomaly(tmp_path: Path) -> None:
    log_path = _write_jsonl(
        tmp_path / "decision_log.jsonl",
        [
            _base_event(
                "council_formed",
                actor="peer-a",
                generation=1,
                affected_peers=["peer-a", "peer-b"],
                reason="race",
                settling_check="pytest -q",
            ),
            _base_event(
                "lease_transferred",
                actor="peer-b",
                generation=2,
                from_owner="peer-a",
                to_owner="peer-b",
                evidence_kind="both_sides_check",
                evidence_score=3,
                digest="sha256:def456",
                summary="won lease",
            ),
            _base_event(
                "late_decision_rejected",
                actor="peer-a",
                generation=1,
                expected_owner="peer-b",
                expected_generation=2,
                reason="stale generation",
            ),
            _base_event(
                "decision_submitted",
                actor="peer-b",
                generation=2,
                check_passed=True,
                decision="final",
            ),
            _base_event(
                "council_dissolved",
                actor="peer-b",
                generation=2,
                outcome="resolved",
            ),
        ],
    )

    proc, report = _run_json(log_path, strict=True)
    assert proc.returncode == 0, proc.stderr
    assert report["anomalies"] == []
    deferral_types = [d["event_type"] for d in report["deferrals"]]
    assert "late_decision_rejected" in deferral_types


def test_late_decision_accepted_is_anomaly(tmp_path: Path) -> None:
    log_path = _write_jsonl(
        tmp_path / "decision_log.jsonl",
        [
            _base_event(
                "council_formed",
                actor="peer-a",
                generation=1,
                affected_peers=["peer-a", "peer-b"],
                reason="race",
                settling_check="pytest -q",
            ),
            _base_event(
                "lease_transferred",
                actor="peer-b",
                generation=2,
                from_owner="peer-a",
                to_owner="peer-b",
                evidence_kind="both_sides_check",
                evidence_score=3,
                digest="sha256:ghi789",
                summary="won lease",
            ),
            _base_event(
                "decision_submitted",
                actor="peer-a",
                generation=1,
                check_passed=True,
                decision="stale overwrite",
            ),
            _base_event(
                "council_dissolved",
                actor="peer-b",
                generation=2,
                outcome="resolved",
            ),
        ],
    )

    proc, report = _run_json(log_path, strict=True)
    assert proc.returncode != 0
    kinds = [a["kind"] for a in report["anomalies"]]
    assert "late_decision_accepted" in kinds


def test_expired_handoff_resolved(tmp_path: Path) -> None:
    log_path = _write_jsonl(
        tmp_path / "decision_log.jsonl",
        [
            _base_event(
                "council_formed",
                actor="peer-a",
                generation=1,
                affected_peers=["peer-a", "peer-b"],
                reason="timeout",
                settling_check="pytest -q",
            ),
            _base_event(
                "lease_handoff_on_expiry",
                actor="peer-b",
                generation=2,
                from_owner="peer-a",
                to_owner="peer-b",
                evidence_kind="one_sided_repro",
            ),
            _base_event(
                "decision_submitted",
                actor="peer-b",
                generation=2,
                check_passed=True,
                decision="resolved after handoff",
            ),
            _base_event(
                "council_dissolved",
                actor="peer-b",
                generation=2,
                outcome="resolved",
            ),
        ],
    )

    proc, report = _run_json(log_path, strict=True)
    assert proc.returncode == 0, proc.stderr
    deferral_types = [d["event_type"] for d in report["deferrals"]]
    assert "lease_handoff_on_expiry" in deferral_types
    kinds = [a["kind"] for a in report["anomalies"]]
    assert "expired_unresolved_lease" not in kinds


def test_expired_handoff_unresolved(tmp_path: Path) -> None:
    log_path = _write_jsonl(
        tmp_path / "decision_log.jsonl",
        [
            _base_event(
                "council_formed",
                actor="peer-a",
                generation=1,
                affected_peers=["peer-a", "peer-b"],
                reason="timeout",
                settling_check="pytest -q",
            ),
            _base_event(
                "lease_handoff_on_expiry",
                actor="peer-b",
                generation=2,
                from_owner="peer-a",
                to_owner="peer-b",
                evidence_kind="one_sided_repro",
            ),
        ],
    )

    proc, report = _run_json(log_path, strict=True)
    assert proc.returncode != 0
    kinds = [a["kind"] for a in report["anomalies"]]
    assert "expired_unresolved_lease" in kinds


def test_expired_blocked_is_anomaly(tmp_path: Path) -> None:
    log_path = _write_jsonl(
        tmp_path / "decision_log.jsonl",
        [
            _base_event(
                "council_formed",
                actor="peer-a",
                generation=1,
                affected_peers=["peer-a", "peer-b"],
                reason="timeout",
                settling_check="pytest -q",
            ),
            _base_event(
                "lease_blocked_on_expiry",
                actor="peer-a",
                generation=1,
                handoff_used=False,
            ),
        ],
    )

    proc, report = _run_json(log_path, strict=True)
    assert proc.returncode != 0
    kinds = [a["kind"] for a in report["anomalies"]]
    assert "expired_unresolved_lease" in kinds


def test_unclosed_lease_is_anomaly(tmp_path: Path) -> None:
    log_path = _write_jsonl(
        tmp_path / "decision_log.jsonl",
        [
            _base_event(
                "council_formed",
                actor="peer-a",
                generation=1,
                affected_peers=["peer-a", "peer-b"],
                reason="open lease",
                settling_check="pytest -q",
            ),
        ],
    )

    proc, report = _run_json(log_path, strict=True)
    assert proc.returncode != 0
    assert report["last_manager_unnecessary_at"] is None
    kinds = [a["kind"] for a in report["anomalies"]]
    assert "unclosed_lease" in kinds


def test_malformed_jsonl_handled_gracefully(tmp_path: Path) -> None:
    log_path = _write_jsonl(
        tmp_path / "decision_log.jsonl",
        [
            "{not valid json",
            {"timestamp": "2026-12-21T21:00:00Z", "event_type": "council_formed"},
            _base_event(
                "council_formed",
                actor="peer-a",
                generation=1,
                affected_peers=["peer-a"],
                reason="valid",
                settling_check="pytest -q",
            ),
            _base_event(
                "decision_submitted",
                actor="peer-a",
                generation=1,
                check_passed=True,
                decision="ok",
            ),
            _base_event(
                "council_dissolved",
                actor="peer-a",
                generation=1,
                outcome="resolved",
            ),
        ],
    )

    proc, report = _run_json(log_path, strict=True)
    assert proc.returncode != 0
    assert report["event_count"] == 3
    malformed = [a for a in report["anomalies"] if a["kind"] == "malformed_jsonl"]
    assert len(malformed) == 2


def test_human_readable_output_headings(tmp_path: Path) -> None:
    log_path = _write_jsonl(
        tmp_path / "decision_log.jsonl",
        [
            _base_event(
                "council_formed",
                actor="peer-a",
                generation=1,
                affected_peers=["peer-a", "peer-b"],
                reason="contested",
                settling_check="pytest -q",
            ),
            _base_event(
                "lease_transferred",
                actor="peer-b",
                generation=2,
                from_owner="peer-a",
                to_owner="peer-b",
                evidence_kind="both_sides_check",
                evidence_score=3,
                digest="sha256:aaa",
                summary="won",
            ),
            _base_event(
                "decision_submitted",
                actor="peer-b",
                generation=2,
                check_passed=True,
                decision="ok",
            ),
            _base_event(
                "council_dissolved",
                actor="peer-b",
                generation=2,
                outcome="resolved",
            ),
        ],
    )

    proc = _run_cli(log_path)
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.lower()
    assert "who knew what" in out
    assert "who deferred to whom" in out
    assert "what changed their minds" in out
    assert "last manager unnecessary" in out
    assert "anomalies" in out
