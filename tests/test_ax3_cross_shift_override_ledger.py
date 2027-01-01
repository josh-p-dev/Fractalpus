"""Behavioral tests for AX-3 cross-shift pinned override ledger & shift compactor."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus import cli
from fractalpus.commands import discover_commands
from fractalpus.consolidation.override_ledger import (
    active_overrides,
    add_override,
    compute_ledger_digest,
    list_overrides,
    render_active_overrides_block,
    revoke_override,
    strip_revoked_override_holds,
)
from fractalpus.consolidation.shift_compactor import (
    _format_text_report,
    inject_overrides_into_handoff,
    run_shift_compaction,
)


def test_empty_ledger_graceful(tmp_path: Path) -> None:
    assert list_overrides(repo_root=tmp_path) == []
    assert active_overrides(repo_root=tmp_path) == []
    assert render_active_overrides_block(repo_root=tmp_path) == ""
    cleaned, count = strip_revoked_override_holds("keep this line\n", repo_root=tmp_path)
    assert cleaned == "keep this line\n"
    assert count == 0


def test_add_list_revoke_and_digest_determinism(tmp_path: Path) -> None:
    rec1 = add_override(
        "Keep merge train disjoint",
        repo_root=tmp_path,
        now_utc="2027-01-01T00:00:00Z",
    )
    assert rec1["id"].startswith("ovr-")
    assert rec1["status"] == "active"
    assert rec1["revoked_utc"] is None
    assert len(rec1["digest"]) == 64

    active = active_overrides(repo_root=tmp_path, now_utc="2027-01-01T01:00:00Z")
    assert len(active) == 1
    assert active[0]["id"] == rec1["id"]

    d1 = compute_ledger_digest(active)
    d2 = compute_ledger_digest(list(active))
    assert d1 == d2
    assert len(d1) == 64

    revoked = revoke_override(
        rec1["id"],
        reason="no longer needed",
        repo_root=tmp_path,
        now_utc="2027-01-01T02:00:00Z",
    )
    assert revoked["status"] == "revoked"
    assert revoked["revoked_reason"] == "no longer needed"
    assert revoked["revoked_utc"] == "2027-01-01T02:00:00Z"

    assert active_overrides(repo_root=tmp_path, now_utc="2027-01-01T03:00:00Z") == []
    all_items = list_overrides(include_all=True, repo_root=tmp_path, now_utc="2027-01-01T03:00:00Z")
    assert len(all_items) == 1
    assert all_items[0]["status"] == "revoked"


def test_supersedes_auto_revokes_prior_override(tmp_path: Path) -> None:
    old = add_override(
        "Freeze wave 1",
        repo_root=tmp_path,
        now_utc="2027-01-01T00:00:00Z",
    )
    new = add_override(
        "Unfreeze wave 1 and hold wave 2",
        supersedes=old["id"],
        repo_root=tmp_path,
        now_utc="2027-01-01T01:00:00Z",
    )
    assert new["supersedes"] == old["id"]

    active = active_overrides(repo_root=tmp_path, now_utc="2027-01-01T02:00:00Z")
    assert [r["id"] for r in active] == [new["id"]]

    all_items = list_overrides(include_all=True, repo_root=tmp_path, now_utc="2027-01-01T02:00:00Z")
    by_id = {r["id"]: r for r in all_items}
    assert by_id[old["id"]]["status"] == "revoked"
    assert by_id[old["id"]]["revoked_reason"] == f"superseded_by:{new['id']}"


def test_expiration_filters_past_and_keeps_future(tmp_path: Path) -> None:
    past = add_override(
        "Expired hold on beta",
        expires_utc="2027-01-01T00:30:00Z",
        repo_root=tmp_path,
        now_utc="2027-01-01T00:00:00Z",
    )
    future = add_override(
        "Active hold on gamma",
        expires_utc="2027-01-02T00:00:00Z",
        repo_root=tmp_path,
        now_utc="2027-01-01T00:00:00Z",
    )

    active = active_overrides(repo_root=tmp_path, now_utc="2027-01-01T01:00:00Z")
    assert [r["id"] for r in active] == [future["id"]]

    block = render_active_overrides_block(repo_root=tmp_path, now_utc="2027-01-01T01:00:00Z")
    assert future["id"] in block
    assert "Active hold on gamma" in block
    assert past["id"] not in block
    assert "Expired hold on beta" not in block
    assert compute_ledger_digest(active) in block


def test_shift_compactor_injects_above_prose_and_strips_revoked_holds(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    ops_dir.mkdir(parents=True)
    shifts_dir.mkdir(parents=True)

    revoked_rec = add_override(
        "Stale prose hold alpha",
        ops_dir=ops_dir,
        now_utc="2027-01-01T00:00:00Z",
    )
    revoke_override(
        revoked_rec["id"],
        reason="completed",
        ops_dir=ops_dir,
        now_utc="2027-01-01T00:30:00Z",
    )
    active_rec = add_override(
        "Active directive omega",
        ops_dir=ops_dir,
        now_utc="2027-01-01T01:00:00Z",
    )

    narrative = (
        f"Narrative header\n"
        f"HOLD: {revoked_rec['id']} must remain paused\n"
        f"Reminder: Stale prose hold alpha\n"
        f"Normal ongoing work continues.\n"
    )
    report = run_shift_compaction(
        ops_dir,
        shifts_dir,
        dry_run=True,
        handoff_text=narrative,
        now_utc="2027-01-01T02:00:00Z",
    )
    assert len(report["active_overrides"]) == 1
    assert report["active_overrides"][0]["id"] == active_rec["id"]
    assert report["stripped_override_holds_count"] == 2
    assert report["override_ledger_digest"] == compute_ledger_digest(report["active_overrides"])

    injected = report["handoff_text"]
    assert injected.index(active_rec["id"]) < injected.index("Narrative header")
    assert revoked_rec["id"] not in injected
    assert "Stale prose hold alpha" not in injected
    assert "Normal ongoing work continues." in injected

    rendered = _format_text_report(report)
    assert rendered.index(active_rec["id"]) < rendered.index("shift_compactor")

    direct = inject_overrides_into_handoff(
        narrative,
        ops_dir=ops_dir,
        now_utc="2027-01-01T02:00:00Z",
    )
    assert direct["stripped_override_holds_count"] == 2


def test_cli_override_add_list_revoke_and_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    specs = discover_commands()
    assert "override" in specs

    rc_add = cli.main(["override", "add", "CLI pinned rule", "--repo", str(tmp_path), "--json"])
    assert rc_add == 0
    add_payload = json.loads(capsys.readouterr().out)
    assert add_payload["ok"] is True
    oid = add_payload["override"]["id"]

    rc_list = cli.main(["override", "list", "--repo", str(tmp_path), "--json"])
    assert rc_list == 0
    list_payload = json.loads(capsys.readouterr().out)
    assert list_payload["count"] == 1
    assert list_payload["overrides"][0]["id"] == oid

    rc_bad_ts = cli.main(
        ["override", "add", "Bad ts", "--expires", "not-a-timestamp", "--repo", str(tmp_path), "--json"]
    )
    assert rc_bad_ts != 0
    assert json.loads(capsys.readouterr().out)["ok"] is False

    rc_bad_id = cli.main(["override", "revoke", "ovr-missing", "--repo", str(tmp_path), "--json"])
    assert rc_bad_id != 0
    assert json.loads(capsys.readouterr().out)["ok"] is False

    rc_revoke = cli.main(
        ["override", "revoke", oid, "--reason", "done", "--repo", str(tmp_path), "--json"]
    )
    assert rc_revoke == 0
    rev_payload = json.loads(capsys.readouterr().out)
    assert rev_payload["override"]["status"] == "revoked"
