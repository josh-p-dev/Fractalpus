"""Behavioral tests for fractalpus.board_cells.roadmap_track_layer."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.board_cells import cli
from fractalpus.board_cells.intake_guard import IntakeGuardError
from fractalpus.board_cells.roadmap_track_layer import (
    DEFAULT_LOW_WATER_MARK,
    apply_replenishment_plan,
    build_replenishment_plan,
    compute_backlog_runway,
    deduplicate_candidates,
    harvest_architect_signals,
    harvest_graveyard_signals,
    harvest_mission_signals,
    harvest_organ_wiring_signals,
    harvest_reopen_radar_signals,
    scrub_proposal_bucket_a,
)


def _issue(
    number: int,
    title: str,
    *,
    labels: list[str] | None = None,
    body: str = "",
    state: str = "open",
    is_pr: bool = False,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "labels": [{"name": lb} for lb in (labels or [])],
    }
    if is_pr:
        item["pull_request"] = {"url": f"https://example.invalid/pulls/{number}"}
    return item


# ---------------------------------------------------------------------------
# 1. compute_backlog_runway
# ---------------------------------------------------------------------------


class TestComputeBacklogRunway:
    def test_categorizes_open_issues_and_excludes_prs(self) -> None:
        issues = [
            _issue(1, "Ready labeled", labels=["status:ready"]),
            _issue(2, "Ready unlabeled", labels=["type:feature"]),
            _issue(3, "In progress", labels=["status:in-progress"]),
            _issue(4, "In review", labels=["status:in-review"]),
            _issue(5, "Open epic", labels=["type:epic"]),
            _issue(6, "Blocked issue", labels=["status:blocked"]),
            _issue(7, "Blocked GPU", labels=["status:blocked-gpu"]),
            _issue(8, "Decision needed", labels=["type:decision"]),
            _issue(9, "Blocked decision", labels=["status:blocked-decision"]),
            _issue(10, "Open PR should be ignored", labels=["status:ready"], is_pr=True),
        ]

        rw = compute_backlog_runway(issues, repo="org/repo")

        assert rw["repo"] == "org/repo"
        assert rw["open_total"] == 9
        assert rw["ready_count"] == 2
        assert rw["ready_labeled_count"] == 1
        assert rw["in_progress_count"] == 2
        assert rw["epics_open"] == 1
        assert rw["blocked_count"] == 2
        assert rw["decisions_open"] == 2
        assert rw["low_water_mark"] == DEFAULT_LOW_WATER_MARK == 15
        assert rw["deficit"] == 13
        assert rw["needs_replenishment"] is True

    def test_healthy_runway_has_zero_deficit(self) -> None:
        issues = [_issue(i, f"Ready {i}", labels=["status:ready"]) for i in range(1, 16)]

        rw = compute_backlog_runway(issues, low_water_mark=15)

        assert rw["ready_count"] == 15
        assert rw["deficit"] == 0
        assert rw["needs_replenishment"] is False

    def test_high_custom_low_water_mark_has_no_hard_cap(self) -> None:
        issues = [_issue(i, f"Ready {i}", labels=["status:ready"]) for i in range(1, 6)]

        rw = compute_backlog_runway(issues, low_water_mark=250)

        assert rw["low_water_mark"] == 250
        assert rw["deficit"] == 245
        assert rw["needs_replenishment"] is True


# ---------------------------------------------------------------------------
# 2. Signal harvesters
# ---------------------------------------------------------------------------


class TestOrganWiringHarvester:
    def test_mock_runner_returns_findings(self, tmp_path: pathlib.Path) -> None:
        payload = json.dumps(
            {
                "findings": [
                    {
                        "path": str(tmp_path / "fractalpus" / "orphan_mod.py"),
                        "rule": "unwired_organ",
                        "message": "Module is never imported by any entrypoint.",
                    },
                    "fractalpus/dormant_hook.py",
                ]
            }
        )
        items, stats = harvest_organ_wiring_signals(tmp_path, runner=lambda _cmd: payload)

        assert stats["status"] == "ok"
        assert stats["count"] == 2
        assert items[0]["signal_source"] == "organ_wiring"
        assert "orphan_mod.py" in items[0]["owned_paths"][0]
        assert items[0]["owned_paths"][0] == "fractalpus/orphan_mod.py"

    def test_missing_script_is_skipped(self, tmp_path: pathlib.Path) -> None:
        items, stats = harvest_organ_wiring_signals(tmp_path)

        assert items == []
        assert stats["status"] == "skipped"
        assert stats["reason"] == "check_organ_wiring_missing"

    def test_invalid_json_degrades_gracefully(self, tmp_path: pathlib.Path) -> None:
        items, stats = harvest_organ_wiring_signals(
            tmp_path, runner=lambda _cmd: "{not valid json"
        )

        assert items == []
        assert stats["status"] == "degraded"
        assert stats["count"] == 0


class TestReopenRadarHarvester:
    def test_reopened_p0_vs_dormant_p2_vs_retired_skipped(
        self, tmp_path: pathlib.Path
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        store = ops / "reopen_radar.jsonl"
        events = [
            {
                "event": "hypothesis",
                "record": {
                    "hypothesis_id": "hyp-reopen",
                    "title": "Re-enable speculative batching",
                    "status": "reopened_for_trial",
                    "description": "Latency improved on new runtime.",
                    "conditions": [
                        {"metric_key": "p95_ms", "operator": "<", "threshold": 50}
                    ],
                },
            },
            {
                "event": "hypothesis",
                "record": {
                    "hypothesis_id": "hyp-dormant",
                    "title": "Defer cache compression",
                    "status": "dormant",
                    "description": "Waiting on memory pressure signal.",
                },
            },
            {
                "event": "hypothesis",
                "record": {
                    "hypothesis_id": "hyp-retired",
                    "title": "Old dead idea",
                    "status": "retired",
                },
            },
        ]
        store.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        items, stats = harvest_reopen_radar_signals(tmp_path, ops_dir=ops)

        assert stats["status"] == "ok"
        assert stats["reopened_count"] == 1
        assert stats["dormant_count"] == 1
        by_key = {it["track_key"]: it for it in items}
        assert "reopened_for_trial:hyp-reopen" in by_key
        assert by_key["reopened_for_trial:hyp-reopen"]["priority"] == "priority:P0"
        assert "dormant:hyp-dormant" in by_key
        assert by_key["dormant:hyp-dormant"]["priority"] == "priority:P2"
        assert all("hyp-retired" not in k for k in by_key)

    def test_missing_store_is_skipped(self, tmp_path: pathlib.Path) -> None:
        items, stats = harvest_reopen_radar_signals(tmp_path, ops_dir=tmp_path / ".ops")

        assert items == []
        assert stats["status"] == "skipped"


class TestGraveyardHarvester:
    def test_active_scars_kept_inactive_skipped_and_paths_normalized(
        self, tmp_path: pathlib.Path
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        index_path = ops / "graveyard_scars_index.json"
        abs_file = str(tmp_path / "fractalpus" / "worker.py") + ":42"
        index_path.write_text(
            json.dumps(
                {
                    "scars": [
                        {
                            "scar_id": "scar-active",
                            "title": "Hang on closed pipe",
                            "severity": "HIGH",
                            "firing_count": 4,
                            "file_line": abs_file,
                            "do_instead": "Close stdin before wait.",
                        },
                        {
                            "scar_id": "scar-superseded",
                            "title": "Superseded scar",
                            "superseded_by": "scar-active",
                        },
                        {
                            "scar_id": "scar-inactive",
                            "title": "Inactive scar",
                            "active": False,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )

        items, stats = harvest_graveyard_signals(tmp_path, ops_dir=ops)

        assert stats["status"] == "ok"
        assert stats["count"] == 1
        assert stats["skipped_inactive"] == 2
        assert items[0]["priority"] == "priority:P1"
        assert items[0]["owned_paths"] == ["fractalpus/worker.py"]


class TestArchitectHarvester:
    def test_mock_scanner_returns_hotspots(self, tmp_path: pathlib.Path) -> None:
        def fake_scanner(root: pathlib.Path) -> dict[str, Any]:
            return {
                "hotspots": [
                    {
                        "path": str(root / "fractalpus" / "monolith.py"),
                        "contention_score": 88,
                        "loc": 1400,
                    }
                ]
            }

        items, stats = harvest_architect_signals(tmp_path, scanner=fake_scanner)

        assert stats["status"] == "ok"
        assert stats["count"] == 1
        assert items[0]["owned_paths"] == ["fractalpus/monolith.py"]
        assert items[0]["priority"] == "priority:P2"

    def test_scanner_exception_degrades_gracefully(self, tmp_path: pathlib.Path) -> None:
        def boom(_root: pathlib.Path) -> dict[str, Any]:
            raise RuntimeError("scanner failed")

        items, stats = harvest_architect_signals(tmp_path, scanner=boom)

        assert items == []
        assert stats["status"] == "degraded"
        assert stats["reason"] == "RuntimeError"


class TestMissionHarvester:
    def test_active_matching_unsuperseded_mission_kept(
        self, tmp_path: pathlib.Path
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        (ops / "MISSION.json").write_text(
            json.dumps(
                {
                    "status": "active",
                    "scope_repo": "org/fractalpus",
                    "superseded_by": None,
                    "north_star": ["Ship autonomous roadmap track layer"],
                }
            ),
            encoding="utf-8",
        )

        items, stats = harvest_mission_signals(
            tmp_path, ops_dir=ops, repo="org/fractalpus"
        )

        assert stats["status"] == "ok"
        assert stats["count"] == 1
        assert items[0]["signal_source"] == "mission"

    @pytest.mark.parametrize(
        ("mission_doc", "repo", "expected_reason"),
        [
            (
                {"status": "paused", "scope_repo": "org/fractalpus", "north_star": ["X"]},
                "org/fractalpus",
                "mission_status_paused",
            ),
            (
                {
                    "status": "active",
                    "scope_repo": "org/fractalpus",
                    "superseded_by": "mission-2",
                    "north_star": ["X"],
                },
                "org/fractalpus",
                "mission_superseded",
            ),
            (
                {"status": "active", "scope_repo": "org/other", "north_star": ["X"]},
                "org/fractalpus",
                "mission_scope_repo_mismatch",
            ),
        ],
    )
    def test_inactive_superseded_or_mismatched_mission_skipped(
        self,
        tmp_path: pathlib.Path,
        mission_doc: dict[str, Any],
        repo: str,
        expected_reason: str,
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        (ops / "MISSION.json").write_text(json.dumps(mission_doc), encoding="utf-8")

        items, stats = harvest_mission_signals(tmp_path, ops_dir=ops, repo=repo)

        assert items == []
        assert stats["status"] == "skipped"
        assert stats["reason"] == expected_reason


# ---------------------------------------------------------------------------
# 3. deduplicate_candidates
# ---------------------------------------------------------------------------


class TestDeduplicateCandidates:
    def test_dedups_against_open_closed_fingerprint_overlap_and_self(self) -> None:
        existing = [
            _issue(10, "Fix worker pipe deadlock", state="open"),
            _issue(11, "Normalize graveyard scar paths", state="closed"),
            _issue(
                12,
                "Unrelated title",
                body="<!-- fingerprint=abcdef0123456789 -->",
                state="closed",
            ),
            _issue(
                13,
                "Refactor board runway calculation logic for backlog",
                state="open",
            ),
        ]
        candidates = [
            {
                "fingerprint": "1111111111111111",
                "signal_source": "graveyard",
                "title": "Fix worker pipe deadlock",
                "body": "exact open match",
                "priority": "priority:P1",
            },
            {
                "fingerprint": "2222222222222222",
                "signal_source": "graveyard",
                "title": "Normalize graveyard scar paths",
                "body": "exact closed match",
                "priority": "priority:P1",
            },
            {
                "fingerprint": "abcdef0123456789",
                "signal_source": "organ_wiring",
                "title": "Brand new title but matching fingerprint",
                "body": "fp match",
                "priority": "priority:P1",
            },
            {
                "fingerprint": "3333333333333333",
                "signal_source": "architect",
                "title": "Refactor board runway calculation logic backlog",
                "body": "high token jaccard overlap",
                "priority": "priority:P2",
            },
            {
                "fingerprint": "4444444444444444",
                "signal_source": "reopen_radar",
                "title": "Unique telemetry track alpha",
                "body": "first unique copy (higher priority)",
                "priority": "priority:P0",
            },
            {
                "fingerprint": "4444444444444444",
                "signal_source": "reopen_radar",
                "title": "Unique telemetry track alpha",
                "body": "duplicate lower priority copy",
                "priority": "priority:P2",
            },
        ]

        kept, dropped = deduplicate_candidates(candidates, existing)

        assert len(kept) == 1
        assert kept[0]["priority"] == "priority:P0"
        assert kept[0]["title"] == "Unique telemetry track alpha"
        reasons = [d["reason"] for d in dropped]
        assert any(r == "exact_title_match_open" for r in reasons)
        assert any(r == "exact_title_match_closed" for r in reasons)
        assert any(r == "fingerprint_match_closed" for r in reasons)
        assert any(r.startswith("title_overlap_open:") for r in reasons)
        assert any(r == "candidate_fingerprint_duplicate" for r in reasons)


# ---------------------------------------------------------------------------
# 4. scrub_proposal_bucket_a
# ---------------------------------------------------------------------------


class TestScrubProposalBucketA:
    @pytest.mark.parametrize(
        "secret",
        [
            "sk-" + "1234567890abcdefghijklmnop",
            "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz1234",
            "AKIA" + "IOSFODNN7EXAMPLE",
        ],
    )
    def test_rejects_raw_secrets_without_leaking_in_reasons(self, secret: str) -> None:
        res = scrub_proposal_bucket_a("Clean title", f"Leaked token: {secret}")

        assert res["clean"] is False
        assert res["rejected_reasons"]
        assert all(secret not in reason for reason in res["rejected_reasons"])
        assert secret not in res["body"]

    @pytest.mark.parametrize(
        "marker",
        [
            "## Level Contract\nDo not leak",
            "<USER_REQUEST>private prompt</USER_REQUEST>",
        ],
    )
    def test_rejects_private_prompt_dump_markers(self, marker: str) -> None:
        res = scrub_proposal_bucket_a("Track title", marker)

        assert res["clean"] is False
        assert res["rejected_reasons"]

    def test_redacts_abs_paths_and_allows_relative_repo_paths(self) -> None:
        body = (
            "Win user: C:\\Use" + "rs\\alice\\project\\secret.py\n"
            "Win drive: D:\\secret\\notes.md\n"
            "Unix home: /ho" + "me/bob/work/app.py\n"
            "Mac home: /Use" + "rs/carol/repo/main.py\n"
            "Relative: fractalpus/board_cells/roadmap_track_layer.py\n"
        )
        res = scrub_proposal_bucket_a("Clean relative track", body)

        assert res["clean"] is True
        assert "alice" not in res["body"]
        assert "bob" not in res["body"]
        assert "carol" not in res["body"]
        assert "D:\\secret" not in res["body"]
        assert "fractalpus/board_cells/roadmap_track_layer.py" in res["body"]
        assert res["redactions"]


# ---------------------------------------------------------------------------
# 5. build_replenishment_plan
# ---------------------------------------------------------------------------


class TestBuildReplenishmentPlan:
    def test_end_to_end_dry_run_plan_sized_to_deficit(
        self, tmp_path: pathlib.Path
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        (ops / "MISSION.json").write_text(
            json.dumps(
                {
                    "status": "active",
                    "scope_repo": "org/fractalpus",
                    "superseded_by": None,
                    "north_star": [
                        "Eliminate worker subprocess timeout flakiness on Windows",
                        "Harden cryptographic artifact signing verification pipeline",
                        "Streamline telemetry histogram aggregation queries",
                    ],
                }
            ),
            encoding="utf-8",
        )
        open_data = [
            _issue(1, "Existing open issue", labels=["status:ready"]),
            _issue(
                2,
                "[Mission] Advance active track: Eliminate worker subprocess timeout flakiness on Windows",
                labels=["status:ready"],
            ),
        ]
        closed_data = [
            _issue(
                3,
                "[Mission] Advance active track: Harden cryptographic artifact signing verification pipeline",
                state="closed",
            ),
        ]

        def fake_gh(args: list[str], stdin_text: str | None = None) -> str:
            if "--state" in args:
                state = args[args.index("--state") + 1]
                if state == "open":
                    return json.dumps(open_data)
                if state == "closed":
                    return json.dumps(closed_data)
            return "[]"

        plan = build_replenishment_plan(
            repo="org/fractalpus",
            repo_root=tmp_path,
            ops_dir=ops,
            low_water_mark=3,
            signals=["mission"],
            run_gh_fn=fake_gh,
        )

        assert plan["mutated"] is False
        assert plan["runway"]["ready_count"] == 2
        assert plan["runway"]["deficit"] == 1
        assert plan["dedup"]["existing_open_checked"] == 2
        assert plan["dedup"]["existing_closed_checked"] == 1
        assert plan["dedup"]["dropped_count"] == 2
        assert plan["hygiene"]["bucket_a_verified"] is True
        assert len(plan["proposals"]) == 1
        assert "telemetry histogram aggregation" in plan["proposals"][0]["title"]


# ---------------------------------------------------------------------------
# 6. apply_replenishment_plan
# ---------------------------------------------------------------------------


class TestApplyReplenishmentPlan:
    def test_empty_proposals_is_noop(self) -> None:
        calls: list[list[str]] = []
        res = apply_replenishment_plan(
            {"repo": "org/repo", "proposals": []},
            run_gh_fn=lambda cmd, stdin_text=None: calls.append(cmd) or "",
        )

        assert res["applied"] is False
        assert res["reason"] == "no_proposals_needed"
        assert calls == []

    def test_apply_creates_epic_and_links_subissues(self) -> None:
        created_urls = [
            "https://github.com/org/repo/issues/100",
            "https://github.com/org/repo/issues/101",
            "https://github.com/org/repo/issues/102",
        ]
        gh_calls: list[list[str]] = []
        link_calls: list[tuple[str, str, int, int]] = []

        def fake_gh(cmd: list[str], stdin_text: str | None = None) -> str:
            gh_calls.append(cmd)
            return created_urls.pop(0)

        def fake_get_node(_repo: str, num: int) -> dict[str, Any]:
            return {
                "id": f"NODE_{num}",
                "number": num,
                "url": f"https://github.com/org/repo/issues/{num}",
            }

        def fake_link(
            epic_id: str,
            child_id: str,
            *,
            epic_number: int,
            child_number: int,
            replace_parent: bool = False,
        ) -> dict[str, Any]:
            link_calls.append((epic_id, child_id, epic_number, child_number))
            return {"linked": True}

        plan = {
            "repo": "org/repo",
            "epic": {
                "number": None,
                "title": "[Backlog Replenishment] Automated Runway Tracks (2 sub-issues)",
                "body": "Epic body",
                "labels": ["type:epic", "level:L1"],
            },
            "proposals": [
                {"title": "Child One", "body": "Body one", "labels": ["status:ready"]},
                {"title": "Child Two", "body": "Body two", "labels": ["status:ready"]},
            ],
        }

        res = apply_replenishment_plan(
            plan,
            run_gh_fn=fake_gh,
            get_node_fn=fake_get_node,
            link_subissue_fn=fake_link,
        )

        assert res["applied"] is True
        assert res["epic"]["number"] == 100
        assert len(gh_calls) == 3
        assert link_calls == [
            ("NODE_100", "NODE_101", 100, 101),
            ("NODE_100", "NODE_102", 100, 102),
        ]

    def test_apply_reuses_existing_parent_epic(self) -> None:
        gh_calls: list[list[str]] = []
        link_calls: list[tuple[str, str]] = []

        def fake_gh(cmd: list[str], stdin_text: str | None = None) -> str:
            gh_calls.append(cmd)
            return "https://github.com/org/repo/issues/201"

        def fake_get_node(_repo: str, num: int) -> dict[str, Any]:
            return {
                "id": f"NODE_{num}",
                "number": num,
                "url": f"https://github.com/org/repo/issues/{num}",
            }

        def fake_link(epic_id: str, child_id: str, **_kwargs: Any) -> dict[str, Any]:
            link_calls.append((epic_id, child_id))
            return {"linked": True}

        plan = {
            "repo": "org/repo",
            "epic": {"number": None, "title": "Unused", "body": ""},
            "proposals": [
                {"title": "Child Only", "body": "Body", "labels": ["status:ready"]},
            ],
        }

        res = apply_replenishment_plan(
            plan,
            parent_epic=55,
            run_gh_fn=fake_gh,
            get_node_fn=fake_get_node,
            link_subissue_fn=fake_link,
        )

        assert res["applied"] is True
        assert res["epic"]["number"] == 55
        assert len(gh_calls) == 1
        assert link_calls == [("NODE_55", "NODE_201")]

    def test_apply_fails_closed_on_tainted_bucket_a_payload(self) -> None:
        gh_calls: list[list[str]] = []
        plan = {
            "repo": "org/repo",
            "proposals": [
                {
                    "title": "Bad ticket",
                    "body": "secret: " + "sk-" + "1234567890abcdefghijklmnop",
                    "labels": ["status:ready"],
                }
            ],
        }

        with pytest.raises(IntakeGuardError):
            apply_replenishment_plan(
                plan,
                run_gh_fn=lambda cmd, stdin_text=None: gh_calls.append(cmd) or "",
            )

        assert gh_calls == []


# ---------------------------------------------------------------------------
# 7. Live CLI entrypoint
# ---------------------------------------------------------------------------


class TestReplenishCLI:
    def test_cli_main_replenish_dry_run_json(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        rc = cli.main(
            [
                "replenish",
                "--dry-run",
                "--json",
                "--repo-root",
                str(tmp_path),
                "--ops-dir",
                str(ops),
                "--low-water-mark",
                "10",
            ]
        )
        captured = capsys.readouterr()
        data = json.loads(captured.out)

        assert rc == 0
        assert data["mutated"] is False
        assert data["runway"]["low_water_mark"] == 10

    def test_module_replenish_help_under_empty_pythonpath(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = ""
        worktree_root = pathlib.Path(__file__).resolve().parent.parent
        proc = subprocess.run(
            [sys.executable, "-m", "fractalpus.gh_board", "replenish", "--help"],
            cwd=str(worktree_root),
            check=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

        assert proc.returncode == 0
        assert "replenish" in proc.stdout.lower()
