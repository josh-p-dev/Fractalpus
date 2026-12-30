"""Zero-mock behavioral tests for the SmartScript graduation pipeline (#4725).

Verifies:
1. End-to-end live mining, graduation, shadow verification, manifest/SHA-256
   persistence, and $0 replay with ledger receipt emission.
2. Failure & rollback safety when a graduated motif exits non-zero.
3. Idempotency / deduplication on repeated graduation runs.
4. Fail-closed SHA-256 tamper detection during replay.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

from fractalpus.smartscripts.graduation_pipeline import (
    mine_and_graduate,
    replay_graduated_skill,
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _write_wal(wal_path: Path, records: list[dict[str, object]]) -> Path:
    wal_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(rec) for rec in records]
    wal_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return wal_path


def _two_session_records(step1: str, step2: str, *, exit_code_step2: int = 0) -> list[dict[str, object]]:
    return [
        {
            "session_id": "sess-alpha",
            "tool_name": "shell",
            "command": step1,
            "timestamp": "2026-12-30T07:00:01Z",
            "exit_code": 0,
            "ok": True,
            "tokens": 120,
            "latency_ms": 40.0,
        },
        {
            "session_id": "sess-alpha",
            "tool_name": "shell",
            "command": step2,
            "timestamp": "2026-12-30T07:00:02Z",
            "exit_code": exit_code_step2,
            "ok": exit_code_step2 == 0,
            "tokens": 140,
            "latency_ms": 50.0,
        },
        {
            "session_id": "sess-beta",
            "tool_name": "shell",
            "command": step1,
            "timestamp": "2026-12-30T07:05:01Z",
            "exit_code": 0,
            "ok": True,
            "tokens": 115,
            "latency_ms": 38.0,
        },
        {
            "session_id": "sess-beta",
            "tool_name": "shell",
            "command": step2,
            "timestamp": "2026-12-30T07:05:02Z",
            "exit_code": exit_code_step2,
            "ok": exit_code_step2 == 0,
            "tokens": 135,
            "latency_ms": 45.0,
        },
    ]


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_mine_and_graduate_end_to_end_and_zero_cost_replay(tmp_path: Path) -> None:
    """Real multi-session WAL motif mines, graduates, shadow-verifies, and replays at $0."""
    py = sys.executable
    step1 = f'"{py}" -c "print(\'step1\')"'
    step2 = f'"{py}" -c "print(\'step2\')"'
    wal_path = _write_wal(tmp_path / "wal.jsonl", _two_session_records(step1, step2))
    store_dir = tmp_path / "skills_store"
    ledger_path = tmp_path / "ledger.jsonl"

    report = mine_and_graduate(
        wal_path,
        store_dir=store_dir,
        repo_root=tmp_path,
        ledger_path=ledger_path,
        shadow_cwd=tmp_path,
    )

    assert report.motifs_discovered >= 1
    assert report.skills_graduated >= 1
    assert report.skills_rolled_back == 0

    graduated = [r for r in report.receipts if r.status == "graduated"]
    assert graduated, f"Expected a graduated receipt, got: {report.receipts}"
    receipt = graduated[0]

    assert receipt.status == "graduated"
    assert _SHA256_HEX_RE.match(receipt.script_sha256)
    assert receipt.shadow_verify is not None
    assert receipt.shadow_verify.passed is True
    assert receipt.ledger_recorded is True

    # Verify manifest and script exist on disk with matching SHA-256.
    skill_dir = store_dir / receipt.skill_id
    manifest_path = Path(receipt.manifest_path)
    script_path = skill_dir / "v1.py"
    assert manifest_path.is_file()
    assert manifest_path == skill_dir / "v1.manifest.json"
    assert script_path.is_file()
    assert _sha256_file(script_path) == receipt.script_sha256

    # Replay the graduated skill at $0 and verify ledger recording.
    replay = replay_graduated_skill(
        receipt.skill_id,
        store_dir=store_dir,
        repo_root=tmp_path,
        ledger_path=ledger_path,
        cwd=tmp_path,
    )
    assert replay.ok is True
    assert replay.exit_code == 0
    assert replay.cost_usd == 0.0
    assert replay.ledger_recorded is True
    assert ledger_path.is_file()
    ledger_lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(ledger_lines) >= 2
    for ln in ledger_lines:
        parsed = json.loads(ln)
        assert isinstance(parsed, dict)


def test_mine_and_graduate_rolls_back_on_shadow_verify_failure(tmp_path: Path) -> None:
    """A motif with a failing command fails shadow verification and is rolled back."""
    py = sys.executable
    step1 = f'"{py}" -c "print(\'ok-step\')"'
    step2 = f'"{py}" -c "import sys; sys.exit(2)"'
    wal_path = _write_wal(
        tmp_path / "wal_fail.jsonl",
        _two_session_records(step1, step2, exit_code_step2=2),
    )
    store_dir = tmp_path / "skills_store"
    ledger_path = tmp_path / "ledger.jsonl"

    report = mine_and_graduate(
        wal_path,
        store_dir=store_dir,
        repo_root=tmp_path,
        ledger_path=ledger_path,
        shadow_cwd=tmp_path,
    )

    assert report.skills_graduated == 0
    assert report.skills_rolled_back >= 1

    rolled_back = [r for r in report.receipts if r.status == "rolled_back"]
    assert rolled_back, f"Expected a rolled_back receipt, got: {report.receipts}"
    receipt = rolled_back[0]

    assert receipt.shadow_verify is not None
    assert receipt.shadow_verify.passed is False
    assert receipt.shadow_verify.rolled_back is True
    assert not (store_dir / receipt.skill_id).exists()


def test_mine_and_graduate_is_idempotent_and_deduplicates(tmp_path: Path) -> None:
    """Re-running graduation on the same WAL and store reports already_graduated."""
    py = sys.executable
    step1 = f'"{py}" -c "print(\'idem1\')"'
    step2 = f'"{py}" -c "print(\'idem2\')"'
    wal_path = _write_wal(tmp_path / "wal_idem.jsonl", _two_session_records(step1, step2))
    store_dir = tmp_path / "skills_store"
    ledger_path = tmp_path / "ledger.jsonl"

    first = mine_and_graduate(
        wal_path,
        store_dir=store_dir,
        repo_root=tmp_path,
        ledger_path=ledger_path,
        shadow_cwd=tmp_path,
    )
    assert first.skills_graduated >= 1
    grad_receipt = next(r for r in first.receipts if r.status == "graduated")
    skill_dir = store_dir / grad_receipt.skill_id
    version_files_before = sorted(p.name for p in skill_dir.iterdir())

    second = mine_and_graduate(
        wal_path,
        store_dir=store_dir,
        repo_root=tmp_path,
        ledger_path=ledger_path,
        shadow_cwd=tmp_path,
    )
    assert second.skills_graduated == 0
    assert second.skills_already_graduated >= 1
    assert any(r.status == "already_graduated" for r in second.receipts)

    version_files_after = sorted(p.name for p in skill_dir.iterdir())
    assert version_files_after == version_files_before


def test_replay_graduated_skill_fails_closed_on_sha256_tamper(tmp_path: Path) -> None:
    """Modifying a byte in v1.py causes replay to fail closed with a SHA-256 mismatch error."""
    py = sys.executable
    step1 = f'"{py}" -c "print(\'safe1\')"'
    step2 = f'"{py}" -c "print(\'safe2\')"'
    wal_path = _write_wal(tmp_path / "wal_tamper.jsonl", _two_session_records(step1, step2))
    store_dir = tmp_path / "skills_store"
    ledger_path = tmp_path / "ledger.jsonl"

    report = mine_and_graduate(
        wal_path,
        store_dir=store_dir,
        repo_root=tmp_path,
        ledger_path=ledger_path,
        shadow_cwd=tmp_path,
    )
    assert report.skills_graduated >= 1
    receipt = next(r for r in report.receipts if r.status == "graduated")

    script_path = store_dir / receipt.skill_id / "v1.py"
    assert script_path.is_file()
    script_path.write_text(script_path.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")

    replay = replay_graduated_skill(
        receipt.skill_id,
        store_dir=store_dir,
        repo_root=tmp_path,
        ledger_path=ledger_path,
        cwd=tmp_path,
    )
    assert replay.ok is False
    assert replay.exit_code != 0
    assert "sha" in replay.error.lower() or "hash" in replay.error.lower() or "integrity" in replay.error.lower()
