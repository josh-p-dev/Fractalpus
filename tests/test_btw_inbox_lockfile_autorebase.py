"""Behavioral tests for btw_inbox and lockfile_autorebase."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.bandwidth.btw_inbox import (
    ack_btw_note,
    add_btw_note,
    clear_btw_notes,
    drain_pending_btw_notes,
    format_btw_checkpoint_banner,
    list_btw_notes,
    resolve_btw_note,
)
from fractalpus.scale_ops.lockfile_autorebase import (
    _discover_conflicted_files,
    has_conflict_markers,
    is_mechanical_lockfile,
    resolve_conflict_text,
    resolve_mechanical_conflicts,
)


class TestBtwInbox:
    """Tests for side-channel /btw inbox ordering, dedup, resilience, and concurrency."""

    def test_ordering_priority_created_at_id(self, tmp_path: Path) -> None:
        inbox = tmp_path / "btw_inbox.jsonl"
        records = [
            {"id": "btw-z", "note": "normal late", "created_at": "2026-01-01T00:00:02Z", "status": "pending", "priority": "normal"},
            {"id": "btw-a", "note": "normal early", "created_at": "2026-01-01T00:00:01Z", "status": "pending", "priority": "normal"},
            {"id": "btw-b", "note": "normal tie b", "created_at": "2026-01-01T00:00:01Z", "status": "pending", "priority": "normal"},
            {"id": "btw-c", "note": "critical", "created_at": "2026-01-01T00:00:10Z", "status": "pending", "priority": "critical"},
            {"id": "btw-u", "note": "urgent", "created_at": "2026-01-01T00:00:05Z", "status": "pending", "priority": "urgent"},
            {"id": "btw-h", "note": "high", "created_at": "2026-01-01T00:00:03Z", "status": "pending", "priority": "high"},
            {"id": "btw-l", "note": "low", "created_at": "2026-01-01T00:00:00Z", "status": "pending", "priority": "low"},
        ]
        inbox.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

        drained = drain_pending_btw_notes(inbox_path=inbox, mark_acked=False, sort_by_priority=True)
        assert [r["id"] for r in drained] == [
            "btw-c",
            "btw-u",
            "btw-h",
            "btw-a",
            "btw-b",
            "btw-z",
            "btw-l",
        ]

    def test_fingerprint_deduplication(self, tmp_path: Path) -> None:
        inbox = tmp_path / "btw_inbox.jsonl"
        first = add_btw_note("Check CI logs", inbox_path=inbox, target="L1", priority="high")
        dup = add_btw_note("  check   ci logs ", inbox_path=inbox, target="l1", priority="HIGH")
        assert first["deduplicated"] is False
        assert dup["deduplicated"] is True
        assert dup["id"] == first["id"]
        assert len(list_btw_notes(inbox_path=inbox)) == 1

    def test_drain_ack_resolve_clear_lifecycle(self, tmp_path: Path) -> None:
        inbox = tmp_path / "btw_inbox.jsonl"
        n1 = add_btw_note("note one", inbox_path=inbox, priority="high")
        n2 = add_btw_note("note two", inbox_path=inbox, priority="normal")
        n3 = add_btw_note("note three", inbox_path=inbox, priority="low")

        acked = ack_btw_note(n1["id"], inbox_path=inbox)
        assert acked is not None and acked["status"] == "acked"

        resolved = resolve_btw_note(n2["id"], "done", inbox_path=inbox)
        assert resolved["status"] == "resolved"
        assert resolved["reply"] == "done"

        pending = drain_pending_btw_notes(inbox_path=inbox, mark_acked=True)
        assert [p["id"] for p in pending] == [n3["id"]]
        assert pending[0]["status"] == "acked"
        assert list_btw_notes(inbox_path=inbox) == []

        removed = clear_btw_notes(inbox_path=inbox)
        assert removed == 3
        assert list_btw_notes(inbox_path=inbox, include_all=True) == []

    def test_malformed_jsonl_resilience(self, tmp_path: Path) -> None:
        inbox = tmp_path / "btw_inbox.jsonl"
        valid = {"id": "btw-ok", "note": "survives", "created_at": "2026-01-01T00:00:00Z", "status": "pending", "priority": "normal"}
        inbox.write_text(
            "\n".join(["{bad json", "not-a-dict", '"just a string"', "[1, 2, 3]", "", json.dumps(valid)]) + "\n",
            encoding="utf-8",
        )
        notes = list_btw_notes(inbox_path=inbox)
        assert len(notes) == 1
        assert notes[0]["id"] == "btw-ok"

    def test_format_banner_ordering_and_budget(self, tmp_path: Path) -> None:
        inbox = tmp_path / "btw_inbox.jsonl"
        add_btw_note("low item", inbox_path=inbox, priority="low")
        add_btw_note("critical item", inbox_path=inbox, priority="critical", target="L0")
        notes = list_btw_notes(inbox_path=inbox)
        banner = format_btw_checkpoint_banner(notes)
        assert banner.startswith("[BTW INBOX] 2 pending note(s):")
        assert banner.index("critical") < banner.index("low")

        capped = format_btw_checkpoint_banner(notes, max_chars=80)
        assert len(capped) <= 80

    def test_concurrent_adds_are_thread_safe(self, tmp_path: Path) -> None:
        inbox = tmp_path / "btw_inbox.jsonl"
        errors: list[Exception] = []

        def _worker(idx: int) -> None:
            try:
                add_btw_note(f"concurrent note {idx}", inbox_path=inbox, priority="normal")
            except (OSError, ValueError, RuntimeError) as exc:  # pragma: no cover - captured for assertion
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        assert len(list_btw_notes(inbox_path=inbox)) == 12


class TestLockfileAutorebase:
    """Tests for deterministic lockfile and managed-region conflict resolution."""

    def test_is_mechanical_lockfile(self) -> None:
        assert is_mechanical_lockfile("package-lock.json") is True
        assert is_mechanical_lockfile("sub/Cargo.lock") is True
        assert is_mechanical_lockfile("uv.lock") is True
        assert is_mechanical_lockfile("src/app.py") is False

    def test_resolve_conflict_text_theirs_ours_and_diff3(self) -> None:
        text = (
            "header\n"
            "<<<<<<< HEAD\n"
            "ours line\n"
            "||||||| base\n"
            "base line\n"
            "=======\n"
            "theirs line\n"
            ">>>>>>> branch\n"
            "footer\n"
        )
        theirs_out, found, resolved, reason = resolve_conflict_text(
            text, strategy="theirs", allow_full_file=True
        )
        assert (found, resolved, reason) == (1, 1, "resolved")
        assert theirs_out == "header\ntheirs line\nfooter\n"
        assert has_conflict_markers(theirs_out) is False

        ours_out, found, resolved, reason = resolve_conflict_text(
            text, strategy="ours", allow_full_file=True
        )
        assert (found, resolved, reason) == (1, 1, "resolved")
        assert ours_out == "header\nours line\nfooter\n"

    def test_invalid_strategy_raises(self) -> None:
        with pytest.raises(ValueError, match="Invalid strategy"):
            resolve_conflict_text("clean", strategy="random")

    def test_malformed_conflict_fails_closed(self) -> None:
        malformed = "<<<<<<< HEAD\nunterminated\n"
        out, found, resolved, reason = resolve_conflict_text(
            malformed, strategy="theirs", allow_full_file=True
        )
        assert out == malformed
        assert found == 1
        assert resolved == 0
        assert reason == "remaining_conflict_markers"

    def test_non_lockfile_rejects_outside_managed_region(self, tmp_path: Path) -> None:
        py_file = tmp_path / "module.py"
        content = "<<<<<<< HEAD\nx = 1\n=======\nx = 2\n>>>>>>> branch\n"
        py_file.write_text(content, encoding="utf-8")

        receipt = resolve_mechanical_conflicts(tmp_path, [py_file], strategy="theirs")
        assert receipt.resolved_count == 0
        assert receipt.skipped_count == 1
        assert receipt.resolutions[0].reason == "non_mechanical_conflict"
        assert py_file.read_text(encoding="utf-8") == content

    def test_managed_region_resolution_and_dry_run(self, tmp_path: Path) -> None:
        doc = tmp_path / "README.md"
        content = (
            "intro\n"
            "<!-- FRACTALPUS:MANAGED:START -->\n"
            "<<<<<<< HEAD\n"
            "old managed\n"
            "=======\n"
            "new managed\n"
            ">>>>>>> branch\n"
            "<!-- FRACTALPUS:MANAGED:END -->\n"
            "outro\n"
        )
        doc.write_text(content, encoding="utf-8")

        dry = resolve_mechanical_conflicts(tmp_path, [doc], strategy="theirs", dry_run=True)
        assert dry.resolved_count == 1
        assert dry.resolutions[0].action == "would_resolve"
        assert doc.read_text(encoding="utf-8") == content

        real = resolve_mechanical_conflicts(tmp_path, [doc], strategy="theirs", dry_run=False)
        assert real.resolved_count == 1
        assert real.resolutions[0].action == "resolved"
        assert real.resolutions[0].kind == "managed_region"
        assert "new managed" in doc.read_text(encoding="utf-8")
        assert has_conflict_markers(doc.read_text(encoding="utf-8")) is False

    def test_discover_conflicted_files_uses_silent_subprocess_kwargs(self, tmp_path: Path) -> None:
        sentinel = {"creationflags": 0x08000000}
        with (
            patch(
                "fractalpus.scale_ops.lockfile_autorebase.windows_silent_subprocess_kwargs",
                return_value=sentinel,
            ),
            patch("fractalpus.scale_ops.lockfile_autorebase.subprocess.run") as mock_run,
        ):
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "uv.lock\npackage-lock.json\n"
            files = _discover_conflicted_files(tmp_path)

        assert files == ["uv.lock", "package-lock.json"]
        _, kwargs = mock_run.call_args
        assert kwargs.get("creationflags") == 0x08000000
