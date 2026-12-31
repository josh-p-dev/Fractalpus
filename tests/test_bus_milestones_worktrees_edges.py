"""Behavioral edge-case tests for bus milestones and worktrees fail-closed hardening (#6439)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.bus import milestones, worktrees


def _valid_barrier_body(name: str = "m1") -> dict:
    return {
        "name": name,
        "id": "abc123",
        "required": ["lane-a"],
        "subscribers": ["@cos"],
        "arrivals": {},
        "deliveries": {},
        "ledger_event": None,
    }


def _make_db(body_raw: str, name: str = "m1") -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE barriers (name TEXT PRIMARY KEY, body TEXT)")
    conn.execute("INSERT INTO barriers VALUES (?, ?)", (name, body_raw))
    return conn


class TestMilestonesHardening:
    @pytest.mark.parametrize("bad", [None, 123, ["a"], "", "bad name", "a/b"])
    def test_key_rejects_invalid_and_non_str(self, bad):
        with pytest.raises(ValueError, match="Invalid milestone or lane identifier"):
            milestones._key(bad)

    @pytest.mark.parametrize("good", ["m1", "@cos", "lane_a:1.2-rc"])
    def test_key_accepts_valid_identifiers(self, good):
        assert milestones._key(good) == good

    @pytest.mark.parametrize("bad", ["lane-a", b"lane-a", 42, [], ["  "]])
    def test_members_rejects_invalid_types_and_empty(self, bad):
        with pytest.raises(ValueError):
            milestones._members(bad)

    def test_members_splits_deduplicates_and_sorts(self):
        assert milestones._members(["lane-b, lane-a", "lane-b"]) == ["lane-a", "lane-b"]

    def test_proof_rejects_non_str_and_blank_receipt(self, tmp_path: Path):
        sha = "a" * 40
        receipt = tmp_path / "r.json"
        receipt.write_text(json.dumps({"lane": "l1", "sha": sha, "ok": True}), encoding="utf-8")

        with pytest.raises(ValueError):
            milestones._proof(None, sha, str(receipt))
        with pytest.raises(ValueError):
            milestones._proof("l1", 123, str(receipt))  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            milestones._proof("l1", sha, "   ")

    def test_proof_requires_str_sha_in_receipt_and_matches(self, tmp_path: Path):
        sha = "1" * 40
        bad_receipt = tmp_path / "bad.json"
        bad_receipt.write_text(json.dumps({"lane": "l1", "sha": 111, "ok": True}), encoding="utf-8")
        with pytest.raises(ValueError, match="Receipt must confirm"):
            milestones._proof("l1", sha, str(bad_receipt))

        good_payload = json.dumps({"lane": "l1", "sha": sha.upper(), "ok": True}).encode("utf-8")
        good_receipt = tmp_path / "good.json"
        good_receipt.write_bytes(good_payload)
        res = milestones._proof("l1", sha, str(good_receipt))
        assert res["sha"] == sha
        assert res["receipt_sha256"] == hashlib.sha256(good_payload).hexdigest()

    @pytest.mark.parametrize(
        "raw",
        [
            "{not-json",
            "[]",
            json.dumps({"name": "m1"}),
            json.dumps({**_valid_barrier_body(), "required": "lane-a"}),
            json.dumps({**_valid_barrier_body(), "subscribers": {}}),
            json.dumps({**_valid_barrier_body(), "arrivals": []}),
            json.dumps({**_valid_barrier_body(), "deliveries": []}),
        ],
    )
    def test_load_rejects_malformed_barrier_records(self, raw: str):
        conn = _make_db(raw)
        try:
            with pytest.raises(ValueError, match="Malformed milestone record"):
                milestones._load(conn, "m1")
        finally:
            conn.close()

    def test_load_accepts_valid_barrier_record(self):
        body = _valid_barrier_body("m-ok")
        conn = _make_db(json.dumps(body), name="m-ok")
        try:
            assert milestones._load(conn, "m-ok") == body
        finally:
            conn.close()


class TestWorktreesHardening:
    def test_classify_worktrees_records_malformed_without_silent_drop(self, tmp_path: Path):
        main_root = tmp_path / "repo"
        main_root.mkdir()
        stale_dir = tmp_path / "stale-wt"
        stale_dir.mkdir()

        report = worktrees.classify_worktrees(
            [
                "not-a-dict",  # type: ignore[list-item]
                {"path": "   ", "branch": "refs/heads/empty"},
                {"path": str(main_root), "branch": "refs/heads/main"},
                {"path": str(stale_dir), "branch": "refs/heads/old"},
            ],
            main_repo_root=main_root,
            active_branches={"main"},
            active_paths=set(),
            has_manifest=True,
        )

        malformed = report["malformed"]
        assert len(malformed) == 2
        assert malformed[0]["reason"] == "non_dict_record"
        assert malformed[1]["reason"] == "missing_path_field"
        assert len(report["protected"]) == 1
        assert len(report["stale"]) == 1

    def test_audit_worktrees_fails_closed_when_shift_discovery_errors_on_apply(self, tmp_path: Path):
        main_root = tmp_path / "repo"
        main_root.mkdir()
        stale_dir = tmp_path / "stale-wt"
        stale_dir.mkdir()

        calls: list[list[str]] = []

        def fake_runner(cmd: list[str]):
            calls.append(cmd)
            if "list" in cmd:
                out = (
                    f"worktree {main_root}\nbranch refs/heads/main\n\n"
                    f"worktree {stale_dir}\nbranch refs/heads/old\n\n"
                )
                return 0, out, ""
            if "rev-parse" in cmd:
                return 0, f"{main_root}\n{main_root / '.git'}\n{main_root / '.git'}\nmain\n", ""
            return 0, "", ""

        with patch(
            "fractalpus.autopilot.disk_worktree_watchdog.collect_active_shift_worktree_info",
            side_effect=RuntimeError("shift store unreadable"),
        ):
            report, rc = worktrees.audit_worktrees(
                repo_root=main_root,
                apply=True,
                manifest="",
                run_cmd=fake_runner,
            )

        assert rc == 1
        assert "shift store unreadable" in report["shift_discovery_error"]
        assert report["removed"] == []
        assert any(e.get("action") == "shift_discovery" and "shift store unreadable" in e.get("stderr", "") for e in report["errors"])
        assert not any("remove" in c for c in calls)
