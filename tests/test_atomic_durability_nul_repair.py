"""Real-filesystem, SQLite, git, and CLI tests for atomic durability and NUL-byte repair."""

from __future__ import annotations

import argparse
import io
import json
import sqlite3
import subprocess
from contextlib import redirect_stdout
from pathlib import Path

from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.doctor_repair.atomic_durability import (
    SHADOW_SUFFIX,
    atomic_write_durable,
    checkpoint_sqlite_wal,
    configure_sqlite_durable,
    get_shadow_path,
    is_nul_corrupted,
    repair_nul_corruptions,
    scan_nul_corruptions,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


def test_atomic_write_durable_json_and_shadow_creation(tmp_path: Path) -> None:
    target = tmp_path / ".ops" / "state.json"
    payload = {"status": "healthy", "count": 3, "nested": {"ok": True}}

    receipt = atomic_write_durable(target, payload)
    shadow = get_shadow_path(target)

    assert shadow.name == f"{target.name}{SHADOW_SUFFIX}"
    assert target.exists()
    assert shadow.exists()
    assert json.loads(target.read_text(encoding="utf-8")) == payload
    assert json.loads(shadow.read_text(encoding="utf-8")) == payload
    assert receipt["path"] == str(target)
    assert receipt["shadow_path"] == str(shadow)
    assert receipt["durable_sync"] is True
    assert receipt["bytes_written"] > 0


def test_atomic_write_durable_jsonl_list(tmp_path: Path) -> None:
    target = tmp_path / ".ops" / "events.jsonl"
    records = [{"id": 1, "event": "start"}, {"id": 2, "event": "finish"}]

    receipt = atomic_write_durable(target, records)
    lines = [line for line in target.read_text(encoding="utf-8").splitlines() if line.strip()]

    assert receipt["bytes_written"] > 0
    assert len(lines) == 2
    assert [json.loads(line) for line in lines] == records


def test_atomic_write_durable_str_and_bytes(tmp_path: Path) -> None:
    text_target = tmp_path / "note.txt"
    bytes_target = tmp_path / "blob.bin"

    atomic_write_durable(text_target, "hello durable world\n")
    atomic_write_durable(bytes_target, b"raw-bytes-payload")

    assert text_target.read_text(encoding="utf-8") == "hello durable world\n"
    assert bytes_target.read_bytes() == b"raw-bytes-payload"
    assert get_shadow_path(text_target).read_text(encoding="utf-8") == "hello durable world\n"
    assert get_shadow_path(bytes_target).read_bytes() == b"raw-bytes-payload"


def test_atomic_write_durable_updates_shadow_with_previous_valid_content(tmp_path: Path) -> None:
    target = tmp_path / ".ops" / "mission.json"
    v1 = {"phase": "init", "items": [1, 2]}
    v2 = {"phase": "active", "items": [1, 2, 3]}

    atomic_write_durable(target, v1)
    receipt = atomic_write_durable(target, v2)
    shadow = get_shadow_path(target)

    assert receipt["shadow_updated"] is True
    assert json.loads(target.read_text(encoding="utf-8")) == v2
    assert json.loads(shadow.read_text(encoding="utf-8")) == v1


def test_sqlite_wal_durability_and_checkpoint(tmp_path: Path) -> None:
    db_path = tmp_path / "durable.db"
    conn = sqlite3.connect(str(db_path))
    try:
        cfg = configure_sqlite_durable(conn)
        assert str(cfg["journal_mode"]).lower() == "wal"
        # SQLite PRAGMA synchronous=FULL reports 2 (or "FULL").
        assert str(cfg["synchronous"]).upper() in {"2", "FULL"}

        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO kv (k, v) VALUES (?, ?)", ("alpha", "beta"))
        conn.commit()

        ckpt = checkpoint_sqlite_wal(conn, mode="TRUNCATE")
        assert ckpt["mode"] == "TRUNCATE"
        for key in ("mode", "busy", "log_frames", "checkpointed_frames"):
            assert key in ckpt
        assert ckpt["busy"] == 0
    finally:
        conn.close()


def test_scan_and_repair_nul_shadow_recovery(tmp_path: Path) -> None:
    target = tmp_path / ".ops" / "session.json"
    original = {"session": "durable", "steps": [10, 20, 30]}
    atomic_write_durable(target, original)

    target.write_bytes(b"\x00" * 64)
    corrupted, reason = is_nul_corrupted(target)
    assert corrupted is True
    assert reason == "zero_filled"

    scan = scan_nul_corruptions(tmp_path)
    assert scan["corrupted_count"] == 1
    finding = scan["findings"][0]
    assert Path(finding["path"]) == target
    assert finding["reason"] == "zero_filled"
    assert finding["recommended_action"] == "restore_shadow"

    receipt = repair_nul_corruptions(tmp_path, dry_run=False)
    assert receipt["corrupted_count"] == 1
    assert receipt["restored_from_shadow"] == 1
    assert receipt["restored_from_git"] == 0
    assert receipt["quarantined"] == 0
    assert json.loads(target.read_text(encoding="utf-8")) == original


def test_scan_and_repair_nul_git_head_recovery(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "tester@example.com")
    _git(tmp_path, "config", "user.name", "Tester")

    target = tmp_path / ".ops" / "state.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    committed_text = json.dumps({"committed": True, "seq": 7}, indent=2) + "\n"
    target.write_text(committed_text, encoding="utf-8")

    _git(tmp_path, "add", ".ops/state.json")
    _git(tmp_path, "commit", "-m", "Add .ops/state.json")

    assert not get_shadow_path(target).exists()
    target.write_bytes(b"\x00" * 32)

    scan = scan_nul_corruptions(tmp_path)
    assert scan["corrupted_count"] == 1
    finding = scan["findings"][0]
    assert Path(finding["path"]) == target
    assert finding["recommended_action"] == "restore_git"

    receipt = repair_nul_corruptions(tmp_path, dry_run=False)
    assert receipt["corrupted_count"] == 1
    assert receipt["restored_from_git"] == 1
    assert receipt["restored_from_shadow"] == 0
    assert receipt["quarantined"] == 0
    assert target.read_text(encoding="utf-8") == committed_text


def test_repair_nul_quarantines_unrecoverable_files(tmp_path: Path) -> None:
    orphan = tmp_path / ".ops" / "orphan.json"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(b"\x00" * 48)

    shift_state = tmp_path / ".fractalpus_shift_state.json"
    shift_state.write_bytes(b"\x00" * 24)

    receipt = repair_nul_corruptions(tmp_path, dry_run=False)
    assert receipt["corrupted_count"] == 2
    assert receipt["quarantined"] == 2
    assert not orphan.exists()
    assert not shift_state.exists()

    quarantine_dir = tmp_path / ".ops" / "quarantine"
    assert quarantine_dir.is_dir()
    quarantined_files = list(quarantine_dir.iterdir())
    assert len(quarantined_files) == 2


def test_repair_nul_dry_run_leaves_files_untouched(tmp_path: Path) -> None:
    orphan = tmp_path / ".ops" / "dry_orphan.json"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    nul_bytes = b"\x00" * 40
    orphan.write_bytes(nul_bytes)

    receipt = repair_nul_corruptions(tmp_path, dry_run=True)
    assert receipt["dry_run"] is True
    assert receipt["corrupted_count"] == 1
    assert len(receipt["actions"]) == 1
    assert orphan.exists()
    assert orphan.read_bytes() == nul_bytes


def test_cli_doctor_repair_nul_discovery_and_invocation(tmp_path: Path) -> None:
    commands = discover_commands()
    assert "doctor-repair-nul" in commands

    spec = get_command_spec("doctor-repair-nul")
    assert spec is not None
    assert spec.register_parser is not None
    assert spec.handler is not None

    target = tmp_path / ".ops" / "cli_state.json"
    original = {"cli": "ok", "value": 99}
    atomic_write_durable(target, original)
    target.write_bytes(b"\x00" * 64)

    def _invoke(argv: list[str]) -> tuple[int, dict]:
        parser = argparse.ArgumentParser(prog="fractalpus")
        subparsers = parser.add_subparsers(dest="command")
        spec.register_parser(subparsers)
        args = parser.parse_args(argv)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = spec.handler(args)
        return rc, json.loads(buf.getvalue())

    dry_rc, dry_payload = _invoke(
        ["doctor-repair-nul", "--root", str(tmp_path), "--dry-run", "--json"]
    )
    assert dry_rc == 0
    assert dry_payload["dry_run"] is True
    assert dry_payload["corrupted_count"] == 1
    assert target.read_bytes() == b"\x00" * 64

    repair_rc, repair_payload = _invoke(
        ["doctor-repair-nul", "--root", str(tmp_path), "--repair-nul", "--json"]
    )
    assert repair_rc == 0
    assert repair_payload["dry_run"] is False
    assert repair_payload["restored_from_shadow"] == 1
    assert json.loads(target.read_text(encoding="utf-8")) == original
