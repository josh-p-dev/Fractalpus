"""Downstream project-installed E2E contract tests for DONE.json hardening and fast handoff."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.bus.finish import (
    atomic_write_done_json,
    build_done_payload,
    cmd_finish,
    normalize_done_payload,
    validate_done_payload,
)
from fractalpus.bus.launch_cells.handoff import (
    _try_fast_receipt_handoff,
    synthesize_and_attach_handoff_from_cid,
)


def _seed_downstream_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "downstream-app"
    repo.mkdir(parents=True, exist_ok=True)

    # Explicitly ensure NO skills/ and NO native/target/release/ directories exist.
    assert not (repo / "skills").exists()
    assert not (repo / "native" / "target" / "release").exists()

    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"autonomy_profile": "ultra-aggro"}, indent=2) + "\n",
        encoding="utf-8",
    )

    # Noisy SmartScript receipts.
    ss_dir = ops_dir / "smartscripts"
    ss_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(5):
        (ss_dir / f"receipt_{idx}.json").write_text(
            json.dumps({"script": f"pulse_{idx}", "ok": True, "noise": "x" * 64}) + "\n",
            encoding="utf-8",
        )

    # Noisy shifts directory + archived L2 shift card + L3 shift card with running background task.
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(4):
        (shifts_dir / f"noise-{idx}.json").write_text(
            json.dumps({"cid": f"noise-{idx}", "status": "stale"}) + "\n",
            encoding="utf-8",
        )
    (shifts_dir / "l2-archived-001.json").write_text(
        json.dumps(
            {
                "conversation_id": "l2-archived-001",
                "level": "L2",
                "role": "builder",
                "status": "archived",
                "archived": True,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (shifts_dir / "l3-active-bg-002.json").write_text(
        json.dumps(
            {
                "conversation_id": "l3-active-bg-002",
                "level": "L3",
                "role": "builder",
                "status": "active",
                "background_tasks": [{"task_id": "bg-pytest-99", "status": "running"}],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return repo


def _make_finish_args(output_path: Path, **overrides: object) -> argparse.Namespace:
    base: dict[str, object] = {
        "output": str(output_path),
        "status": "completed",
        "issue": 6724,
        "pr_number": 9001,
        "pr_url": "https://github.com/example/downstream-app/pull/9001",
        "commit_sha": "abcdef1234567",
        "gh_issue_updated": True,
        "completed_at_utc": "",
        "completed_utc": "",
        "slot": "",
        "conversation_id": "",
        "deliverable_path": "",
        "epic": 6721,
        "branch": "fix/downstream-e2e",
        "summary": "downstream contract check",
        "receipts": "",
        "l3_subagents_count": 1,
        "sync_board": False,
        "board_status": "in-review",
        "close": False,
        "repo": "",
        "ops_dir": "",
        "dry_run": False,
        "json": True,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def test_normalize_done_payload_mirrors_timestamps_and_defaults() -> None:
    mirrored_from_at = normalize_done_payload(
        {"issue": 42, "completed_at_utc": "2026-12-31T10:00:00Z"},
        output_path="/tmp/slot-a/DONE.json",
    )
    assert mirrored_from_at["completed_utc"] == "2026-12-31T10:00:00Z"
    assert mirrored_from_at["completed_at_utc"] == "2026-12-31T10:00:00Z"
    assert mirrored_from_at["slot"]
    assert mirrored_from_at["conversation_id"]
    assert mirrored_from_at["deliverable_path"].endswith("deliverable.md")

    mirrored_from_utc = normalize_done_payload(
        {"issue": 43, "completed_utc": "2026-12-31T11:00:00Z"},
    )
    assert mirrored_from_utc["completed_at_utc"] == "2026-12-31T11:00:00Z"
    assert mirrored_from_utc["completed_utc"] == "2026-12-31T11:00:00Z"


def test_downstream_finish_and_fast_receipt_handoff_e2e(tmp_path: Path, monkeypatch) -> None:
    repo = _seed_downstream_repo(tmp_path)
    out_dir = repo / ".ops" / "shifts" / "l3-active-bg-002"
    done_path = out_dir / "DONE.json"

    monkeypatch.setenv("FRACTALPUS_SLOT", "ty3-slot")
    monkeypatch.setenv("FRACTALPUS_CONVERSATION_ID", "l3-active-bg-002")

    # 1. Dry-run build_done_payload + cmd_finish
    dry_args = _make_finish_args(done_path, dry_run=True, ops_dir=str(repo / ".ops"))
    dry_payload = build_done_payload(dry_args)
    assert validate_done_payload(dry_payload) == []
    assert dry_payload["slot"] == "ty3-slot"
    assert dry_payload["conversation_id"] == "l3-active-bg-002"
    assert dry_payload["deliverable_path"] == str(done_path.with_name("deliverable.md"))
    assert dry_payload["completed_utc"] == dry_payload["completed_at_utc"]
    assert cmd_finish(dry_args) == 0
    assert not done_path.exists()

    # 2. Real atomic write via cmd_finish -> verify BOM-less UTF-8 LF JSON
    real_args = _make_finish_args(done_path, dry_run=False, ops_dir=str(repo / ".ops"))
    assert cmd_finish(real_args) == 0
    raw_bytes = done_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw_bytes

    written = json.loads(raw_bytes.decode("utf-8"))
    for key in ("slot", "conversation_id", "deliverable_path", "completed_utc", "completed_at_utc"):
        assert isinstance(written.get(key), str) and written[key].strip()

    # 3. Direct atomic_write_done_json with missing keys auto-populates
    minimal_path = repo / ".ops" / "shifts" / "minimal" / "DONE.json"
    monkeypatch.delenv("FRACTALPUS_SLOT", raising=False)
    monkeypatch.delenv("FRACTALPUS_CONVERSATION_ID", raising=False)
    atomic_write_done_json(
        minimal_path,
        {
            "status": "completed",
            "issue": 6724,
            "pr_number": 9001,
            "pr_url": "https://github.com/example/downstream-app/pull/9001",
            "commit_sha": "abcdef1234567",
            "gh_issue_updated": True,
        },
    )
    minimal_data = json.loads(minimal_path.read_text(encoding="utf-8"))
    assert minimal_data["slot"] == "issue-6724"
    assert minimal_data["conversation_id"] == "local-issue-6724"
    assert minimal_data["deliverable_path"] == str(minimal_path.with_name("deliverable.md"))
    assert minimal_data["completed_utc"] == minimal_data["completed_at_utc"]

    # 4. Fast receipt handoff against raw legacy receipt (only completed_at_utc, missing slot/cid/deliverable)
    legacy_dir = repo / ".ops" / "shifts" / "legacy-handoff"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "DONE.json").write_text(
        json.dumps(
            {
                "status": "completed",
                "role": "builder",
                "completed_at_utc": "2026-12-31T12:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    fast = _try_fast_receipt_handoff(
        "legacy-cid-1234",
        legacy_dir,
        legacy_dir / "SHIFT_HANDOFF.md",
        legacy_dir / "SHIFT_HANDOFF.json",
        repo_root=repo,
        shifts_dir=str(repo / ".ops" / "shifts"),
    )
    assert fast is not None and fast["ok"] is True
    handoff_json = json.loads((legacy_dir / "SHIFT_HANDOFF.json").read_text(encoding="utf-8"))
    assert handoff_json["conversation_id"] == "legacy-cid-1234"
    assert handoff_json["slot"] == "legacy-handoff"
    assert handoff_json["deliverable_path"].endswith("deliverable.md")
    assert handoff_json["completed_utc"] == "2026-12-31T12:00:00Z"

    # 5. End-to-end synthesize_and_attach_handoff_from_cid succeeds without skills/ or native binary
    synth = synthesize_and_attach_handoff_from_cid(
        "l3-active-bg-002",
        out_dir=out_dir,
        repo_root=repo,
        shifts_dir=str(repo / ".ops" / "shifts"),
    )
    assert synth["ok"] is True
    assert synth["source"] == "deterministic_receipt"
    assert Path(synth["handoff_md_path"]).is_file()
    assert Path(synth["handoff_json_path"]).is_file()
