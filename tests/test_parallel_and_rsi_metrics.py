"""Tests for Epic #19 (Wave 2B): parallel guards, blackboard, lifecycle CLIs, and RSI metrics."""
from __future__ import annotations

import ast
import concurrent.futures
import contextlib
import inspect
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import gh_board  # noqa: E402
import org_bus  # noqa: E402
import rsi_metrics  # noqa: E402


class TestParallelLaunchAndApplyPlan(unittest.TestCase):
    """Issue #24: owned_globs overlap, role routing, sniper, fast-path, apply-plan, watch regression."""

    def _write_repo_cfg(self, repo: pathlib.Path, cfg: dict[str, Any]) -> None:
        ops = repo / ".ops"
        ops.mkdir(parents=True, exist_ok=True)
        (ops / "fractalpus.json").write_text(json.dumps(cfg), encoding="utf-8")

    # ------------------------------------------------------------------
    # 1. owned_globs normalization & overlap checks
    # ------------------------------------------------------------------
    def test_normalize_owned_glob_and_rejections(self) -> None:
        self.assertEqual(org_bus.normalize_owned_glob(r".\scripts\\org_bus.py"), "scripts/org_bus.py")
        self.assertEqual(org_bus.normalize_owned_glob("src//sub/./*.py"), "src/sub/*.py")
        for bad in ("", "   ", ".", "./", "../secret.py", "a/../../b.py", "/etc/passwd", r"C:\temp\a.py", "D:/repo/a.py"):
            with self.assertRaises(ValueError, msg=f"Expected rejection for {bad!r}"):
                org_bus.normalize_owned_glob(bad)

    def test_globs_may_overlap_cross_os(self) -> None:
        self.assertTrue(org_bus.globs_may_overlap(r"Scripts\Org_Bus.py", "scripts/org_bus.py"))
        self.assertTrue(org_bus.globs_may_overlap("scripts/**", "scripts/sub/a.py"))
        self.assertTrue(org_bus.globs_may_overlap("scripts", "scripts/org_bus.py"))
        self.assertTrue(org_bus.globs_may_overlap("scripts/foo*.py", "scripts/*bar.py"))
        self.assertTrue(org_bus.globs_may_overlap("scripts/*.py", "scripts/org_bus.py"))
        self.assertFalse(org_bus.globs_may_overlap("scripts/org_bus.py", "scripts/gh_board.py"))
        self.assertFalse(org_bus.globs_may_overlap("scripts/*.py", "scripts/*.md"))
        self.assertFalse(org_bus.globs_may_overlap("scripts/foo.py", "scripts/bar*.py"))
        self.assertFalse(org_bus.globs_may_overlap("scripts/a.py", "tests/a.py"))

    def test_find_and_assert_owned_glob_overlaps(self) -> None:
        entries = [
            {"slot": "done_slot", "status": "completed", "owned_globs": ["scripts/org_bus.py"]},
            {"slot": "no_globs", "status": "launched"},
            {"slot": "l2_a", "status": "launched", "owned_globs": [r"scripts\org_bus.py"]},
            {"slot": "l2_b", "status": "launched", "owned_globs": ["scripts/gh_board.py"]},
        ]
        self.assertEqual(org_bus.find_owned_glob_overlaps(entries), [])
        org_bus.assert_no_owned_glob_overlaps(entries)

        entries.append({"slot": "l2_c", "status": "launched", "owned_globs": ["scripts/*.py"]})
        overlaps = org_bus.find_owned_glob_overlaps(entries)
        self.assertEqual(len(overlaps), 2)
        with self.assertRaises(ValueError) as ctx:
            org_bus.assert_no_owned_glob_overlaps(entries)
        self.assertIn("l2_c", str(ctx.exception))
        # Explicit escape hatch bypasses rejection.
        org_bus.assert_no_owned_glob_overlaps(entries, allow_overlap=True)

    def test_cmd_launch_blocks_overlap_and_persists_default_sentinels(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            self._write_repo_cfg(repo, {"antigravity_project_id": "proj-glob-1"})
            brief = root / "brief.md"
            brief.write_text("# Brief\n", encoding="utf-8")
            shifts = root / "shifts"
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps({
                    "no_gh_issue": True,
                    "conversations": [
                        {
                            "slot": "l2_1",
                            "title": "L2 One",
                            "level": "L2",
                            "brief_path": str(brief),
                            "output_dir": str(root / "out1"),
                            "owned_globs": ["scripts/org_bus.py"],
                        },
                        {
                            "slot": "l2_2",
                            "title": "L2 Two",
                            "level": "L2",
                            "brief_path": str(brief),
                            "output_dir": str(root / "out2"),
                            "owned_globs": [r"Scripts\org_bus.py"],
                        },
                    ],
                }),
                encoding="utf-8",
            )
            calls: list[dict[str, Any]] = []

            def fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
                calls.append(payload)
                return {"conversation": {"id": f"cid-{len(calls)}", "model": payload["model"], "state": {"runState": "RUNNING"}}}

            with mock.patch.object(org_bus, "call_cs", fake_cs), mock.patch.object(
                sys, "argv", ["org_bus.py", "launch", "--manifest", str(manifest), "--repo-root", str(repo), "--shifts-dir", str(shifts)]
            ):
                with self.assertRaises(ValueError) as ctx:
                    org_bus.main()
            self.assertIn("owned_globs", str(ctx.exception))
            self.assertEqual(len(calls), 0)

            # With --allow-glob-overlap, launch succeeds AND persists default done_sentinel & deliverable_path
            with mock.patch.object(org_bus, "call_cs", fake_cs), mock.patch.object(
                sys, "argv",
                ["org_bus.py", "launch", "--manifest", str(manifest), "--repo-root", str(repo), "--shifts-dir", str(shifts), "--allow-glob-overlap"],
            ):
                self.assertEqual(org_bus.main(), 0)
            self.assertEqual(len(calls), 2)
            updated = json.loads(manifest.read_text(encoding="utf-8"))
            for conv in updated["conversations"]:
                out_p = pathlib.Path(conv["output_dir"])
                self.assertEqual(pathlib.Path(conv["done_sentinel"]), out_p / "DONE.json")
                self.assertEqual(pathlib.Path(conv["deliverable_path"]), out_p / "deliverable.md")

    def test_cmd_launch_one_blocks_overlap_with_registry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            self._write_repo_cfg(repo, {"antigravity_project_id": "proj-one-glob"})
            brief = root / "brief.md"
            brief.write_text("# Brief\n", encoding="utf-8")
            reg = root / "reg.json"
            reg.write_text(
                json.dumps({
                    "project_id": "proj-one-glob",
                    "conversations": [
                        {"slot": "l2_existing", "status": "launched", "owned_globs": ["scripts/gh_board.py"]},
                        {"slot": "l2_done", "status": "completed", "owned_globs": ["scripts/org_bus.py"]},
                    ],
                }),
                encoding="utf-8",
            )
            calls: list[dict[str, Any]] = []

            def fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
                calls.append(payload)
                return {"conversation": {"id": "cid-ok", "model": payload["model"]}}

            base = [
                "org_bus.py", "launch-one", "--slot", "l2_new", "--title", "New",
                "--level", "L2", "--role", "builder", "--brief-file", str(brief),
                "--output-dir", str(root / "out"), "--registry-json", str(reg),
                "--repo-root", str(repo), "--shifts-dir", str(root / "shifts"), "--no-gh-issue",
            ]
            with mock.patch.object(org_bus, "call_cs", fake_cs), mock.patch.object(
                sys, "argv", base + ["--owned-glob", "scripts/*.py"]
            ):
                with self.assertRaises(ValueError):
                    org_bus.main()
            self.assertEqual(len(calls), 0)

            # Completed entry's glob does not block new launch.
            with mock.patch.object(org_bus, "call_cs", fake_cs), mock.patch.object(
                sys, "argv", base + ["--owned-glob", "scripts/org_bus.py"]
            ):
                self.assertEqual(org_bus.main(), 0)
            self.assertEqual(len(calls), 1)

    # ------------------------------------------------------------------
    # 2. Composable roles, role-aware routing & DRY prompt layers
    # ------------------------------------------------------------------
    def test_composable_roles_and_model_routing(self) -> None:
        self.assertEqual(
            set(org_bus.COMPOSABLE_ROLES),
            {"coordinator", "chief_of_staff", "researcher", "architect", "builder", "verifier", "integrator", "skeptic"},
        )
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td) / "repo"
            self._write_repo_cfg(repo, {"antigravity_project_id": "proj-role"})
            # chief_of_staff routes to cheap worker tier even at L1!
            self.assertEqual(org_bus.route_model_for_role("L1", "chief_of_staff", cwd=repo), "gemini-helium-medium")
            self.assertEqual(org_bus.route_model_for_role("L1", "coordinator", cwd=repo), "gemini-4-neon-medium")
            self.assertEqual(org_bus.route_model_for_role("L2", "researcher", cwd=repo), "gemini-helium-medium")
            self.assertEqual(org_bus.route_model_for_role("L2", "verifier", cwd=repo), "gemini-helium-medium")
            self.assertEqual(org_bus.route_model_for_role("L2", "builder", cwd=repo), "gemini-helium-high")
            self.assertEqual(org_bus.route_model_for_role("L2", "builder", tags=["hygiene"], cwd=repo), "gemini-helium-medium")
            self.assertEqual(org_bus.route_model_for_role("L0", "coordinator", cwd=repo), "gemini-4-neon-high")

            # models.role_overrides respected defensively
            self._write_repo_cfg(
                repo,
                {
                    "antigravity_project_id": "proj-role",
                    "models": {"role_overrides": {"architect": "worker", "integrator": "gemini-helium-medium"}},
                },
            )
            self.assertEqual(org_bus.route_model_for_role("L1", "architect", cwd=repo), "gemini-helium-medium")
            self.assertEqual(org_bus.route_model_for_role("L2", "integrator", cwd=repo), "gemini-helium-medium")

            # Banned models rejected even via role_overrides or explicit arg
            for bad in ("gemini-4-carbon-high", "gemini-flash-lite", "claude-opus-4", "gemini-4-neon-high"):
                self._write_repo_cfg(repo, {"models": {"role_overrides": {"chief_of_staff": bad}}})
                with self.assertRaises(ValueError, msg=f"Expected ban rejection for override {bad!r}"):
                    org_bus.route_model_for_role("L1", "chief_of_staff", cwd=repo)
                with self.assertRaises(ValueError, msg=f"Expected ban rejection for explicit {bad!r}"):
                    org_bus.route_model_for_role("L2", "builder", explicit=bad, cwd=repo)

    def test_build_dry_role_prompt_and_pcp_engine_compat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_plugin = root / "plugin"
            (fake_plugin / "pcp" / "levels").mkdir(parents=True)
            (fake_plugin / "pcp" / "roles").mkdir(parents=True)
            (fake_plugin / "pcp" / "levels" / "l1.md").write_text("# Level L1 Header\nCoordinate.", encoding="utf-8")

            # Missing chief_of_staff.md gracefully uses fallback while keeping /swarm on line 1.
            composed = org_bus.build_dry_role_prompt(
                "/swarm\n# Mission\nTrack board.",
                level="L1",
                role="chief_of_staff",
                plugin_root=fake_plugin,
            )
            self.assertTrue(composed.startswith("/swarm\n"))
            self.assertIn("# Level L1 Header", composed)
            self.assertIn("chief_of_staff", composed)
            self.assertIn("# Mission", composed)

            # Present role file loads verbatim.
            (fake_plugin / "pcp" / "roles" / "chief_of_staff.md").write_text("# CoS Role\nCheap ops.", encoding="utf-8")
            composed2 = org_bus.build_dry_role_prompt("Do ops.", level="L1", role="chief_of_staff", plugin_root=fake_plugin)
            self.assertIn("# CoS Role", composed2)

            # Full launch-one with composable role + --auto-role-layer + --parent-issue fast-path
            repo = root / "repo"
            self._write_repo_cfg(
                repo,
                {
                    "antigravity_project_id": "proj-cos",
                    "github": {"repo": "acme/demo", "enforce_issue_binding": True},
                },
            )
            brief = root / "brief.md"
            brief.write_text("/swarm\n# CoS\nCheck PRs.\n", encoding="utf-8")
            out_dir = root / "out_cos"
            shifts = root / "shifts"
            captured: list[dict[str, Any]] = []

            def fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
                captured.append(payload)
                return {"conversation": {"id": "cid-cos-1", "model": payload["model"]}}

            buf = io.StringIO()
            with mock.patch.object(org_bus, "call_cs", fake_cs), mock.patch.object(
                org_bus.pcp_engine, "resolve_plugin_root", return_value=fake_plugin
            ), mock.patch.object(
                sys, "argv",
                [
                    "org_bus.py", "launch-one", "--slot", "l1_cos", "--title", "L1 CoS",
                    "--level", "L1", "--role", "chief_of_staff", "--parent-issue", "19",
                    "--auto-role-layer", "--brief-file", str(brief), "--output-dir", str(out_dir),
                    "--repo-root", str(repo), "--shifts-dir", str(shifts),
                ],
            ), redirect_stdout(buf):
                self.assertEqual(org_bus.main(), 0)

            rec = json.loads(buf.getvalue())
            self.assertEqual(rec["effective_model_arg"], "gemini-helium-medium")
            self.assertEqual(rec["pcp_role"], "chief_of_staff")
            self.assertEqual(rec["parent_issue"], "19")
            self.assertTrue(rec["no_gh_issue"])
            self.assertNotIn("chief_of_staff", rec["tags"])
            self.assertTrue(captured[0]["prompt"][0]["text"].startswith("/swarm\n"))
            self.assertIn("# CoS Role", captured[0]["prompt"][0]["text"])

            # Shift card records no_gh_issue=True & parent_issue="19" & composable_role
            card = json.loads((out_dir / "pcp_card.json").read_text(encoding="utf-8"))
            self.assertTrue(card["no_gh_issue"])
            self.assertEqual(card["parent_issue"], "19")
            self.assertEqual(card["epic_issue"], "19")
            self.assertEqual(card["role"], "chief_of_staff")

            # validate --kind done passes without gh_issue_updated when card has no_gh_issue=True
            deliv = out_dir / "deliverable.md"
            deliv.write_text("# Done\n", encoding="utf-8")
            done_path = out_dir / "DONE.json"
            done_path.write_text(
                json.dumps({
                    "slot": "l1_cos",
                    "status": "completed",
                    "conversation_id": "cid-cos-1",
                    "deliverable_path": str(deliv),
                    "completed_utc": "2026-12-19T01:00:00Z",
                }),
                encoding="utf-8",
            )
            self.assertEqual(org_bus.validate_json_packet(done_path, "done"), [])

            # Anti-spoofing: removing no_gh_issue from card re-enforces gate even if DONE.json sets no_gh_issue=True
            card.pop("no_gh_issue")
            (out_dir / "pcp_card.json").write_text(json.dumps(card), encoding="utf-8")
            done_data = json.loads(done_path.read_text(encoding="utf-8"))
            done_data["no_gh_issue"] = True
            done_path.write_text(json.dumps(done_data), encoding="utf-8")
            errs = org_bus.validate_json_packet(done_path, "done")
            self.assertTrue(any(e.startswith("missing_gh_issue_sync:") for e in errs), errs)

    # ------------------------------------------------------------------
    # 3. Direct-sniper helper & launch-sniper alias
    # ------------------------------------------------------------------
    def test_sniper_scope_and_launch_sniper(self) -> None:
        self.assertEqual(
            org_bus.validate_sniper_scope([r"scripts\a.py", "scripts/A.py", "scripts/b.py"]),
            ["scripts/a.py", "scripts/b.py"],
        )
        with self.assertRaises(ValueError):
            org_bus.validate_sniper_scope([])
        with self.assertRaises(ValueError):
            org_bus.validate_sniper_scope(["a.py", "b.py", "c.py"])

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            self._write_repo_cfg(repo, {"antigravity_project_id": "proj-sniper"})
            brief = root / "brief.md"
            brief.write_text("# Hotfix\n", encoding="utf-8")
            buf = io.StringIO()

            def fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
                return {"conversation": {"id": "cid-sniper-1", "model": payload["model"]}}

            with mock.patch.object(org_bus, "call_cs", fake_cs), mock.patch.object(
                sys, "argv",
                [
                    "org_bus.py", "launch-sniper", "--slot", "l2_hotfix", "--title", "Hotfix",
                    "--sniper-file", r"scripts\org_bus.py", "--brief-file", str(brief),
                    "--output-dir", str(root / "out"), "--repo-root", str(repo),
                    "--shifts-dir", str(root / "shifts"), "--no-gh-issue",
                ],
            ), redirect_stdout(buf):
                self.assertEqual(org_bus.main(), 0)
            rec = json.loads(buf.getvalue())
            self.assertTrue(rec["sniper"])
            self.assertEqual(rec["sniper_files"], ["scripts/org_bus.py"])
            self.assertEqual(rec["owned_globs"], ["scripts/org_bus.py"])
            self.assertEqual(rec["pcp_level"], "L2")
            self.assertEqual(rec["effective_model_arg"], "gemini-helium-high")

    # ------------------------------------------------------------------
    # 4. Live dogfood regression: cmd_watch missing done_sentinel
    # ------------------------------------------------------------------
    def test_cmd_watch_missing_done_sentinel_no_keyerror(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            out_dir = root / "out_slot"
            out_dir.mkdir(parents=True)
            deliv = out_dir / "deliverable.md"
            deliv.write_text("# Done\n", encoding="utf-8")
            (out_dir / "DONE.json").write_text(
                json.dumps({
                    "slot": "l2_dogfood",
                    "status": "completed",
                    "conversation_id": "cid-dogfood",
                    "deliverable_path": str(deliv),
                    "completed_utc": "2026-12-19T01:05:00Z",
                }),
                encoding="utf-8",
            )
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps({
                    "conversations": [
                        {
                            "slot": "l2_dogfood",
                            "conversation_id": "cid-dogfood",
                            "output_dir": str(out_dir),
                            # Intentionally omit done_sentinel!
                        }
                    ]
                }),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with mock.patch.object(org_bus, "get_conv_state", return_value="IDLE"), mock.patch.object(
                org_bus, "_has_recent_brain_or_swarm_activity", return_value=False
            ), mock.patch.object(
                sys, "argv", ["org_bus.py", "watch", "--manifest", str(manifest), "--interval", "0.01", "--max-wait", "5"]
            ), redirect_stdout(buf):
                rc = org_bus.main()
            self.assertEqual(rc, 0)
            self.assertIn("WAKE_ALL_COMPLETE", buf.getvalue())

            # Also verify entry with neither done_sentinel nor output_dir does not raise KeyError.
            manifest_bare = root / "manifest_bare.json"
            manifest_bare.write_text(
                json.dumps({"conversations": [{"slot": "l2_bare", "conversation_id": "cid-bare"}]}),
                encoding="utf-8",
            )
            buf2 = io.StringIO()
            with mock.patch.object(org_bus, "get_conv_state", return_value="RUNNING"), mock.patch.object(
                org_bus.time, "sleep", return_value=None
            ), mock.patch.object(
                org_bus.time, "monotonic", side_effect=[0.0, 0.0, 10.0]
            ), mock.patch.object(
                sys, "argv", ["org_bus.py", "watch", "--manifest", str(manifest_bare), "--interval", "0.01", "--max-wait", "5"]
            ), redirect_stdout(buf2):
                rc2 = org_bus.main()
            self.assertEqual(rc2, 2)
            self.assertIn("[TIMEOUT]", buf2.getvalue())

    # ------------------------------------------------------------------
    # 5. gh_board.py apply-plan (validation, dry-run, BOM stdin, mocked exec)
    # ------------------------------------------------------------------
    def test_gh_board_apply_plan_validation_dry_run_and_exec(self) -> None:
        bad_plan = {
            "epics": [
                {"key": "dup", "title": "Epic", "status": "bogus", "sub_issues": [{"key": "dup", "title": ""}]}
            ]
        }
        errs = gh_board.validate_wave_plan(bad_plan)
        self.assertGreaterEqual(len(errs), 3)
        with self.assertRaises(ValueError):
            gh_board.apply_wave_plan(bad_plan, repo="acme/demo")

        plan = {
            "repo": "acme/demo",
            "epics": [
                {
                    "key": "epic_19",
                    "title": "Epic: Parallel RSI",
                    "body": "Epic body",
                    "labels": ["type:epic", "priority:P1"],
                    "status": "in-progress",
                    "sub_issues": [
                        {
                            "key": "t_24",
                            "title": "Parallel guards",
                            "labels": ["type:feature", "level:L2"],
                            "status": "ready",
                        },
                        {
                            "key": "t_existing",
                            "existing_issue": 99,
                            "status": "in-progress",
                        },
                    ],
                }
            ],
            "standalone_issues": [
                {"key": "hotfix_1", "title": "Standalone", "labels": ["type:bug"], "status": "ready"}
            ],
        }

        # Dry-run executes zero gh mutations and returns placeholder id_map.
        buf = io.StringIO()
        bom_stdin = io.StringIO("\ufeff" + json.dumps(plan))
        with mock.patch.object(sys, "stdin", bom_stdin), mock.patch.object(
            gh_board, "run_gh", side_effect=AssertionError("dry-run must not invoke gh")
        ), redirect_stdout(buf):
            rc = gh_board.main(["apply-plan", "--file", "-", "--dry-run"])
        self.assertEqual(rc, 0)
        dry_res = json.loads(buf.getvalue())
        self.assertTrue(dry_res["dry_run"])
        self.assertEqual(dry_res["id_map"], {"epic_19": None, "t_24": None, "t_existing": 99, "hotfix_1": None})
        self.assertTrue(any(op["op"] == "create_epic" for op in dry_res["planned_ops"]))
        self.assertTrue(any(op["op"] == "reuse_sub_issue" for op in dry_res["planned_ops"]))

        # Mocked real execution creates, links native sub-issues, transitions statuses, returns id_map.
        created = {"next": 100}
        nodes: dict[int, dict[str, Any]] = {
            99: {"id": "NODE_99", "number": 99, "title": "Existing", "labels": [{"name": "status:ready"}], "url": "https://github.com/acme/demo/issues/99"}
        }
        gh_calls: list[list[str]] = []
        gql_calls: list[dict[str, Any]] = []

        def fake_run(args: list[str], stdin_text: str | None = None) -> str:
            gh_calls.append(args)
            if args[:2] == ["issue", "create"]:
                num = created["next"]
                created["next"] += 1
                nodes[num] = {
                    "id": f"NODE_{num}",
                    "number": num,
                    "title": "Created",
                    "labels": [],
                    "url": f"https://github.com/acme/demo/issues/{num}",
                }
                return nodes[num]["url"]
            if args[:2] == ["issue", "view"]:
                num = int(args[2])
                return json.dumps(nodes[num])
            if args[:2] == ["issue", "edit"]:
                return ""
            raise AssertionError(f"Unexpected gh call: {args}")

        def fake_gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
            gql_calls.append({"query": query, "variables": variables})
            return {"data": {"addSubIssue": {}}}

        res = gh_board.apply_wave_plan(plan, repo="acme/demo", dry_run=False, runner=fake_run, gql=fake_gql)
        self.assertFalse(res["dry_run"])
        self.assertEqual(res["id_map"], {"epic_19": 100, "t_24": 101, "t_existing": 99, "hotfix_1": 102})
        self.assertEqual(len(gql_calls), 2)
        self.assertEqual(gql_calls[0]["variables"], {"parentId": "NODE_100", "childId": "NODE_101"})
        self.assertEqual(gql_calls[1]["variables"], {"parentId": "NODE_100", "childId": "NODE_99"})
        edit_calls = [c for c in gh_calls if c[:2] == ["issue", "edit"]]
        self.assertEqual(len(edit_calls), 4)


class TestBlackboardWorktreeAndLifecycle(unittest.TestCase):
    """Issue #25: Atomic blackboard, safe worktree audit/cleanup, and close-wave/rotate-shift CLIs."""

    def test_resolve_blackboard_dir_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            ops = root / "ops"
            cfg_ops = root / "cfg_ops"
            explicit_bb = root / "custom_bb"
            (repo / ".ops").mkdir(parents=True)
            (repo / ".ops" / "fractalpus.json").write_text(
                json.dumps({"paths": {"ops_runtime_dir": str(cfg_ops)}}),
                encoding="utf-8",
            )
            self.assertEqual(
                org_bus.resolve_blackboard_dir(
                    blackboard_dir=str(explicit_bb), ops_dir=str(ops), cwd=repo
                ),
                explicit_bb.resolve(),
            )
            self.assertEqual(
                org_bus.resolve_blackboard_dir(ops_dir=str(ops), cwd=repo),
                (ops / "blackboard").resolve(),
            )
            self.assertEqual(
                org_bus.resolve_blackboard_dir(cwd=repo),
                (cfg_ops / "blackboard").resolve(),
            )
            bare_repo = root / "bare_repo"
            bare_repo.mkdir()
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("FRACTALPUS_OPS_RUNTIME_DIR", None)
                self.assertEqual(
                    org_bus.resolve_blackboard_dir(cwd=bare_repo),
                    (bare_repo / ".ops" / "blackboard").resolve(),
                )

    def test_blackboard_post_read_clear_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bb_dir = pathlib.Path(td) / "bb"
            e1 = org_bus.blackboard_post(
                scope="wave2",
                kind="contract",
                message="Region A/B split",
                author="l1",
                key="regions",
                tags=["wave2", "merge"],
                blackboard_dir=str(bb_dir),
            )
            e2 = org_bus.blackboard_post(
                scope="wave2",
                kind="discovery",
                message="Windows BOM edge",
                author="l2",
                key="bom",
                tags=["windows"],
                blackboard_dir=str(bb_dir),
            )
            org_bus.blackboard_post(
                scope="wave2",
                kind="note",
                message="Follow-up note",
                author="l2",
                key="regions",
                blackboard_dir=str(bb_dir),
            )
            org_bus.blackboard_post(
                scope="other",
                kind="warning",
                message="Unrelated scope",
                author="l1",
                blackboard_dir=str(bb_dir),
            )
            self.assertTrue(e1["id"].startswith("bb-"))
            self.assertEqual(e1["tags"], ["wave2", "merge"])

            all_w2 = org_bus.blackboard_read(scope="wave2", blackboard_dir=str(bb_dir))
            self.assertEqual(len(all_w2), 3)
            self.assertEqual(all_w2[0]["id"], e1["id"])
            self.assertEqual(all_w2[1]["id"], e2["id"])

            by_kind = org_bus.blackboard_read(
                scope="wave2", kind="discovery", blackboard_dir=str(bb_dir)
            )
            self.assertEqual([x["id"] for x in by_kind], [e2["id"]])

            by_key = org_bus.blackboard_read(
                scope="wave2", key="regions", blackboard_dir=str(bb_dir)
            )
            self.assertEqual(len(by_key), 2)

            limited = org_bus.blackboard_read(
                scope="wave2", limit=2, blackboard_dir=str(bb_dir)
            )
            self.assertEqual(len(limited), 2)
            self.assertEqual(limited[0]["id"], e2["id"])

            all_scopes = org_bus.blackboard_read(blackboard_dir=str(bb_dir))
            self.assertEqual(len(all_scopes), 4)

            future_read = org_bus.blackboard_read(
                scope="wave2", since_utc="2099-01-01T00:00:00Z", blackboard_dir=str(bb_dir)
            )
            self.assertEqual(future_read, [])

            dry = org_bus.blackboard_clear(
                scope="wave2", key="regions", dry_run=True, blackboard_dir=str(bb_dir)
            )
            self.assertEqual(dry, {"cleared": 2, "dry_run": True, "scope": "wave2"})
            self.assertEqual(len(org_bus.blackboard_read(scope="wave2", blackboard_dir=str(bb_dir))), 3)

            clr_key = org_bus.blackboard_clear(
                scope="wave2", key="regions", dry_run=False, blackboard_dir=str(bb_dir)
            )
            self.assertEqual(clr_key, {"cleared": 2, "dry_run": False, "scope": "wave2"})
            self.assertEqual(len(org_bus.blackboard_read(scope="wave2", blackboard_dir=str(bb_dir))), 1)

            clr_all = org_bus.blackboard_clear(scope="wave2", blackboard_dir=str(bb_dir))
            self.assertEqual(clr_all["cleared"], 1)
            self.assertEqual(len(org_bus.blackboard_read(scope="wave2", blackboard_dir=str(bb_dir))), 0)
            self.assertEqual(len(org_bus.blackboard_read(scope="other", blackboard_dir=str(bb_dir))), 1)

    def test_blackboard_concurrent_uniqueness(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bb_dir = pathlib.Path(td) / "bb"

            def _post(idx: int) -> str:
                entry = org_bus.blackboard_post(
                    scope="concurrent",
                    kind="note",
                    message=f"msg-{idx}",
                    author=f"worker-{idx % 4}",
                    blackboard_dir=str(bb_dir),
                )
                return entry["id"]

            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                ids = list(pool.map(_post, range(40)))
            self.assertEqual(len(set(ids)), 40)
            entries = org_bus.blackboard_read(scope="concurrent", blackboard_dir=str(bb_dir))
            self.assertEqual(len(entries), 40)

    def test_atomic_write_retries_on_permission_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target_json = pathlib.Path(td) / "a.json"
            target_txt = pathlib.Path(td) / "a.md"
            real_replace = os.replace
            calls = {"n": 0}

            def _flaky_replace(src: str, dst: str) -> None:
                calls["n"] += 1
                if calls["n"] < 3:
                    raise PermissionError("simulated AV lock")
                real_replace(src, dst)

            with mock.patch.object(org_bus.os, "replace", side_effect=_flaky_replace), mock.patch.object(
                org_bus.time, "sleep"
            ):
                org_bus._atomic_write_json(target_json, {"ok": True})
            self.assertEqual(json.loads(target_json.read_text(encoding="utf-8")), {"ok": True})
            self.assertEqual(calls["n"], 3)

            calls["n"] = 0
            with mock.patch.object(org_bus.os, "replace", side_effect=_flaky_replace), mock.patch.object(
                org_bus.time, "sleep"
            ):
                org_bus._atomic_write_text(target_txt, "hello\n")
            self.assertEqual(target_txt.read_text(encoding="utf-8"), "hello\n")
            self.assertEqual(calls["n"], 3)

            # Persistent failure cleans up temp file and re-raises.
            with mock.patch.object(
                org_bus.os, "replace", side_effect=PermissionError("locked")
            ), mock.patch.object(org_bus.time, "sleep"):
                with self.assertRaises(PermissionError):
                    org_bus._atomic_write_json(pathlib.Path(td) / "fail.json", {"x": 1})
            leftover_tmps = list(pathlib.Path(td).glob("*.tmp"))
            self.assertEqual(leftover_tmps, [])

    def test_blackboard_path_traversal_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bb_dir = pathlib.Path(td) / "bb"
            outside_file = pathlib.Path(td) / "secret.json"
            outside_file.write_text('{"keep": true}', encoding="utf-8")

            for bad in ("", ".", "..", "../outside", "..\\outside", "a/b", "a\\b", "foo..bar", "scope\x00x"):
                with self.assertRaises(ValueError, msg=f"post accepted {bad!r}"):
                    org_bus.blackboard_post(
                        scope=bad, kind="note", message="hi", blackboard_dir=str(bb_dir)
                    )
                if bad != "":
                    with self.assertRaises(ValueError, msg=f"read accepted {bad!r}"):
                        org_bus.blackboard_read(scope=bad, blackboard_dir=str(bb_dir))
                with self.assertRaises(ValueError, msg=f"clear accepted {bad!r}"):
                    org_bus.blackboard_clear(scope=bad, blackboard_dir=str(bb_dir))
            self.assertTrue(outside_file.exists())

    def test_blackboard_read_skips_corrupt_and_dotfiles(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bb_dir = pathlib.Path(td) / "bb"
            valid = org_bus.blackboard_post(
                scope="w2", kind="unblock", message="ready", blackboard_dir=str(bb_dir)
            )
            scope_dir = bb_dir / "w2"
            (scope_dir / "zzz_corrupt.json").write_text("{not-json", encoding="utf-8")
            (scope_dir / ".inflight.tmp.json").write_text('{"kind":"note"}', encoding="utf-8")
            stderr_buf = io.StringIO()
            with contextlib.redirect_stderr(stderr_buf):
                entries = org_bus.blackboard_read(scope="w2", blackboard_dir=str(bb_dir))
            self.assertEqual([e["id"] for e in entries], [valid["id"]])
            self.assertIn("skipping invalid entry", stderr_buf.getvalue())

    def test_blackboard_cli_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bb_dir = str(pathlib.Path(td) / "bb")
            out = io.StringIO()
            with mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "board-post",
                    "--scope",
                    "wave-cli",
                    "--kind",
                    "contract",
                    "--message",
                    "hello cli",
                    "--key",
                    "k1",
                    "--tags",
                    "a,b",
                    "--blackboard-dir",
                    bb_dir,
                ],
            ), contextlib.redirect_stdout(out):
                self.assertEqual(org_bus.main(), 0)
            posted = json.loads(out.getvalue())
            self.assertEqual(posted["tags"], ["a", "b"])

            out = io.StringIO()
            with mock.patch.object(
                sys,
                "argv",
                ["org_bus.py", "board-read", "--scope", "wave-cli", "--blackboard-dir", bb_dir],
            ), contextlib.redirect_stdout(out):
                self.assertEqual(org_bus.main(), 0)
            read_list = json.loads(out.getvalue())
            self.assertEqual(len(read_list), 1)
            self.assertEqual(read_list[0]["id"], posted["id"])

            out = io.StringIO()
            with mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "board-clear",
                    "--scope",
                    "wave-cli",
                    "--dry-run",
                    "--blackboard-dir",
                    bb_dir,
                ],
            ), contextlib.redirect_stdout(out):
                self.assertEqual(org_bus.main(), 0)
            self.assertEqual(json.loads(out.getvalue())["cleared"], 1)

            out = io.StringIO()
            with mock.patch.object(
                sys,
                "argv",
                ["org_bus.py", "board-clear", "--scope", "wave-cli", "--blackboard-dir", bb_dir],
            ), contextlib.redirect_stdout(out):
                self.assertEqual(org_bus.main(), 0)
            self.assertEqual(json.loads(out.getvalue())["cleared"], 1)

    def test_parse_git_worktree_porcelain(self) -> None:
        porcelain = (
            "worktree /repo/main\n"
            "HEAD 1111111\n"
            "branch refs/heads/main\n"
            "\n"
            "worktree /repo/wt-detached\n"
            "HEAD 2222222\n"
            "detached\n"
            "\n"
            "worktree /repo/wt-prunable\n"
            "HEAD 3333333\n"
            "branch refs/heads/feat/old\n"
            "prunable gitdir file points to non-existent location"
        )
        parsed = org_bus.parse_git_worktree_porcelain(porcelain)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0]["branch"], "main")
        self.assertFalse(parsed[0]["prunable"])
        self.assertTrue(parsed[1]["detached"])
        self.assertEqual(parsed[1]["branch"], "")
        self.assertTrue(parsed[2]["prunable"])
        self.assertEqual(parsed[2]["branch"], "feat/old")

    def test_classify_worktrees_and_audit_readonly_vs_apply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            main_repo = root / "main_repo"
            wt_active = root / "wt_active"
            wt_stale = root / "wt_stale"
            wt_dirty = root / "wt_dirty"
            wt_missing = root / "wt_missing"
            for d in (main_repo, wt_active, wt_stale, wt_dirty):
                d.mkdir()

            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "conversations": [
                            {"slot": "s1", "branch": "feat/active", "status": "running"},
                            {"slot": "s2", "branch": "feat/done", "status": "completed"},
                        ]
                    }
                ),
                encoding="utf-8",
            )

            # Use POSIX forward slashes like Git prints on Windows.
            porcelain = "\n\n".join(
                [
                    f"worktree {main_repo.as_posix()}\nHEAD aaaa\nbranch refs/heads/main",
                    f"worktree {wt_active.as_posix()}\nHEAD bbbb\nbranch refs/heads/feat/active",
                    f"worktree {wt_stale.as_posix()}\nHEAD cccc\nbranch refs/heads/feat/done",
                    f"worktree {wt_dirty.as_posix()}\nHEAD dddd\nbranch refs/heads/feat/dirty",
                    f"worktree {wt_missing.as_posix()}\nHEAD eeee\nbranch refs/heads/feat/gone\nprunable missing",
                ]
            )
            calls: list[list[str]] = []

            def _mock_git(cmd: list[str], cwd: pathlib.Path | None = None) -> tuple[int, str, str]:
                calls.append(list(cmd))
                if cmd[-2:] == ["list", "--porcelain"]:
                    return 0, porcelain, ""
                if "remove" in cmd:
                    self.assertNotIn("--force", cmd)
                    self.assertNotIn("-f", cmd)
                    if str(wt_dirty.resolve()) in str(pathlib.Path(cmd[-1]).resolve()):
                        return 128, "", "fatal: contains modified or untracked files"
                    return 0, "", ""
                if cmd[-1] == "prune":
                    return 0, "", ""
                return 1, "", f"unexpected cmd: {cmd}"

            # 1. Default mode is strictly read-only.
            report, rc = org_bus.audit_worktrees(
                repo_root=main_repo, manifest=str(manifest), run_cmd=_mock_git
            )
            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(report["mode"], "audit")
            self.assertEqual(len(report["protected"]), 1)
            self.assertEqual(report["protected"][0]["reason"], "main_repo_root")
            self.assertEqual(len(report["active"]), 1)
            self.assertEqual(report["active"][0]["branch"], "feat/active")
            self.assertEqual(len(report["stale"]), 3)

            # 2. Explicit --apply removes ONLY existing non-prunable stale worktrees without --force.
            calls.clear()
            report2, rc2 = org_bus.audit_worktrees(
                repo_root=main_repo,
                apply=True,
                prune=True,
                manifest=str(manifest),
                run_cmd=_mock_git,
            )
            self.assertEqual(rc2, 1)  # dirty worktree failed safely
            self.assertEqual(len(report2["removed"]), 1)
            self.assertEqual(report2["removed"][0], str(wt_stale.resolve()))
            self.assertEqual(len(report2["errors"]), 1)
            self.assertIn("modified or untracked", report2["errors"][0]["stderr"])
            self.assertTrue(report2["pruned"])
            self.assertTrue(any(c[-1] == "prune" for c in calls))

            # Source safety check: no shutil.rmtree or rm -rf in audit_worktrees code
            src = ast.unparse(ast.parse(inspect.getsource(org_bus.audit_worktrees)))
            self.assertNotIn("rmtree", src)
            self.assertNotIn("rm -rf", src)

    def test_update_current_md_truncates_to_max_chars(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cur = pathlib.Path(td) / ".ops" / "CURRENT.md"
            lines = [f"- line {i}: " + ("x" * 20) for i in range(50)]
            meta = org_bus.update_current_md(cur, summary_lines=lines, max_chars=200)
            content = cur.read_text(encoding="utf-8")
            self.assertTrue(meta["truncated"])
            self.assertLessEqual(len(content), 200)
            self.assertIn("truncated", content)

    def test_collect_live_shift_snapshot_handles_missing_gh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td)

            def _mock_cmd(cmd: list[str], cwd: pathlib.Path | None = None) -> tuple[int, str, str]:
                if cmd[0] == "gh":
                    return 127, "", "gh not found"
                if "rev-parse" in cmd:
                    return 0, "abc1234\n", ""
                if "status" in cmd:
                    return 0, "## main\n", ""
                if "worktree" in cmd:
                    return 0, f"worktree {repo.as_posix()}\nHEAD abc1234\nbranch refs/heads/main\n", ""
                return 1, "", "unexpected"

            snap = org_bus.collect_live_shift_snapshot(repo_root=repo, run_cmd=_mock_cmd)
            self.assertEqual(snap["git_head"], "abc1234")
            self.assertEqual(snap["open_prs"], [])
            self.assertEqual(snap["open_issues"], [])
            self.assertEqual(len(snap["worktrees"]), 1)

    def test_close_wave_dry_run_and_no_retire(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            ops = root / "ops"
            repo.mkdir()
            (repo / ".ops").mkdir()
            (repo / ".ops" / "fractalpus.json").write_text(json.dumps({}), encoding="utf-8")
            deliv = root / "d.md"
            deliv.write_text("# Done\n", encoding="utf-8")
            dn = root / "DONE.json"
            dn.write_text(
                json.dumps(
                    {
                        "slot": "l2_a",
                        "status": "completed",
                        "conversation_id": "cid-a",
                        "deliverable_path": str(deliv),
                        "completed_utc": "2026-12-19T01:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps({"conversations": [{"slot": "l2_a", "conversation_id": "cid-a", "done_sentinel": str(dn)}]}),
                encoding="utf-8",
            )

            def _mock_cmd(cmd: list[str], cwd: pathlib.Path | None = None) -> tuple[int, str, str]:
                if "rev-parse" in cmd:
                    return 0, "d672cd0\n", ""
                if "status" in cmd:
                    return 0, "## main\n", ""
                if "worktree" in cmd:
                    return 0, f"worktree {repo.as_posix()}\nHEAD d672cd0\nbranch refs/heads/main\n", ""
                if cmd[:2] == ["gh", "pr"]:
                    return 0, json.dumps([{"number": 42, "title": "Wave 2", "headRefName": "feat/w2", "url": "https://example.invalid/42"}]), ""
                if cmd[:2] == ["gh", "issue"]:
                    return 0, json.dumps([{"number": 19, "title": "Epic 19", "labels": []}]), ""
                return 0, "", ""

            # Dry-run: zero files written, call_cs not called.
            out = io.StringIO()
            with mock.patch.object(org_bus, "_run_cmd_capture", side_effect=_mock_cmd), mock.patch.object(
                org_bus, "call_cs", side_effect=AssertionError("must not call_cs in dry-run")
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "close-wave",
                    "--wave",
                    "wave2",
                    "--manifest",
                    str(manifest),
                    "--repo-root",
                    str(repo),
                    "--ops-dir",
                    str(ops),
                    "--dry-run",
                ],
            ), contextlib.redirect_stdout(out):
                self.assertEqual(org_bus.main(), 0)
            rec = json.loads(out.getvalue())
            self.assertTrue(rec["handoff_valid"])
            self.assertTrue(rec["dry_run"])
            self.assertEqual(rec["would_retire"], ["cid-a"])
            self.assertFalse(pathlib.Path(rec["handoff_json"]).exists())
            self.assertFalse((repo / ".ops" / "CURRENT.md").exists())

            # Real write with --no-retire: files written & validated, call_cs still NOT called.
            out = io.StringIO()
            with mock.patch.object(org_bus, "_run_cmd_capture", side_effect=_mock_cmd), mock.patch.object(
                org_bus, "call_cs", side_effect=AssertionError("must not call_cs with --no-retire")
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "close-wave",
                    "--wave",
                    "wave2",
                    "--manifest",
                    str(manifest),
                    "--repo-root",
                    str(repo),
                    "--ops-dir",
                    str(ops),
                    "--no-retire",
                    "--intent",
                    "Close Wave 2 cleanly",
                ],
            ), contextlib.redirect_stdout(out):
                self.assertEqual(org_bus.main(), 0)
            rec2 = json.loads(out.getvalue())
            self.assertTrue(rec2["handoff_valid"])
            self.assertTrue(pathlib.Path(rec2["handoff_json"]).is_file())
            self.assertTrue(pathlib.Path(rec2["handoff_md"]).is_file())
            self.assertTrue((repo / ".ops" / "CURRENT.md").is_file())
            self.assertEqual(org_bus.validate_json_packet(pathlib.Path(rec2["handoff_json"]), "handoff"), [])
            self.assertIn("Close Wave 2 cleanly", pathlib.Path(rec2["handoff_md"]).read_text(encoding="utf-8"))
            self.assertIn("d672cd0", (repo / ".ops" / "CURRENT.md").read_text(encoding="utf-8"))

    def test_rotate_shift_retires_only_done_children_and_rejects_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            ops = root / "ops"
            repo.mkdir()
            (repo / ".ops").mkdir()
            deliv = root / "d.md"
            deliv.write_text("# Deliverable\n", encoding="utf-8")

            dn_ok = root / "done_ok.json"
            dn_ok.write_text(
                json.dumps(
                    {
                        "slot": "l2_ok",
                        "status": "completed",
                        "conversation_id": "cid-ok",
                        "deliverable_path": str(deliv),
                        "completed_utc": "2026-12-19T01:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            dn_stale = root / "done_stale.json"
            dn_stale.write_text(
                json.dumps(
                    {
                        "slot": "l2_stale",
                        "status": "completed",
                        "conversation_id": "cid-old",
                        "deliverable_path": str(deliv),
                        "completed_utc": "2026-12-19T01:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "conversations": [
                            {"slot": "l2_ok", "conversation_id": "cid-ok", "done_sentinel": str(dn_ok)},
                            {"slot": "l2_stale", "conversation_id": "cid-new", "done_sentinel": str(dn_stale)},
                            {"slot": "l2_missing", "conversation_id": "cid-miss", "output_dir": str(root / "miss")},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            cs_calls: list[tuple[str, dict]] = []

            def _mock_cs(method: str, payload: dict) -> dict:
                cs_calls.append((method, payload))
                if method == "GetConversation":
                    return {"conversation": {"annotations": {"title": "L2 OK", "tags": ["l2"]}}}
                return {"ok": True}

            def _mock_cmd(cmd: list[str], cwd: pathlib.Path | None = None) -> tuple[int, str, str]:
                if "rev-parse" in cmd:
                    return 0, "deadbeef\n", ""
                if "status" in cmd:
                    return 0, "## main\n", ""
                if "worktree" in cmd:
                    return 0, "", ""
                return 127, "", "gh unavailable"

            out = io.StringIO()
            with mock.patch.object(org_bus, "_run_cmd_capture", side_effect=_mock_cmd), mock.patch.object(
                org_bus, "call_cs", side_effect=_mock_cs
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "rotate-shift",
                    "--shift-id",
                    "l0_shift3",
                    "--role-level",
                    "L0",
                    "--conversation-id",
                    "cid-l0-2",
                    "--parent-cid",
                    "cid-l0-1",
                    "--trigger-level",
                    "yellow",
                    "--trigger-reason",
                    "steps=165 >= 160",
                    "--manifest",
                    str(manifest),
                    "--repo-root",
                    str(repo),
                    "--ops-dir",
                    str(ops),
                    "--archive",
                ],
            ), contextlib.redirect_stdout(out):
                self.assertEqual(org_bus.main(), 0)

            rec = json.loads(out.getvalue())
            self.assertTrue(rec["handoff_valid"])
            self.assertEqual([r["retired"] for r in rec["retired"]], ["cid-ok"])
            self.assertTrue(rec["retired"][0]["archived"])
            self.assertEqual(len(cs_calls), 2)
            self.assertEqual(cs_calls[0][1]["conversationId"], "cid-ok")
            hf_data = json.loads(pathlib.Path(rec["handoff_json"]).read_text(encoding="utf-8"))
            self.assertEqual(hf_data["trigger_reasons"], ["steps=165 >= 160"])
            self.assertEqual(len(hf_data["unresolved_tensions"]), 2)
            self.assertEqual(len(hf_data["first_three_moves"]), 3)

            with self.assertRaises(ValueError):
                with mock.patch.object(
                    sys, "argv", ["org_bus.py", "close-wave", "--wave", "../escape"]
                ):
                    org_bus.main()


class TestRsiMetrics(unittest.TestCase):
    """Unit and CLI tests for scripts/rsi_metrics.py (Issue #26)."""

    @staticmethod
    def _write_json(path: Path, payload: object, *, encoding: str = "utf-8") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2), encoding=encoding)
        return path

    def test_multi_wave_exact_metrics_and_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_runtime"
            ops.mkdir()

            # Root L0 shift (MUST stay separated from wave1 wall-clock & parallelism).
            self._write_json(
                ops / "MANIFEST_L0_SHIFTS.json",
                {
                    "project_id": "proj-1",
                    "conversations": [
                        {
                            "slot": "l0_shift1",
                            "conversation_id": "cid-l0",
                            "effective_model_arg": "gemini-4-neon-high",
                            "launch_utc": "2026-12-19T00:00:00Z",
                            "output_dir": str(ops / "shifts" / "l0_shift1"),
                            "pcp_level": "L0",
                            "pcp_role": "coordinator",
                        }
                    ],
                },
            )
            self._write_json(
                ops / "shifts" / "l0_shift1" / "SHIFT_HANDOFF.json",
                {
                    "shift_id": "l0_shift1",
                    "role_level": "L0",
                    "conversation_id": "cid-l0",
                    "parent_conversation_id": "founder",
                    "handoff_utc": "2026-12-19T02:00:00Z",
                    "trigger_level": "yellow",
                    "trigger_reasons": ["steps=100 >= 80"],
                    "steps": 100,
                    "ops_steps": 30,
                    "strategy_steps": 70,
                    "compactions": 2,
                },
            )

            # Wave-1 manifest + two variable-named registries (l2_stage1_registry + l2_pr_registry).
            self._write_json(
                ops / "MANIFEST_WAVE1_L1.json",
                {
                    "project_id": "proj-1",
                    "conversations": [
                        {
                            "slot": "l1_alpha",
                            "conversation_id": "cid-l1-a",
                            "effective_model_arg": "gemini-4-neon-medium",
                            "launch_utc": "2026-12-19T01:00:00Z",
                            "output_dir": str(ops / "wave1" / "l1_alpha"),
                            "pcp_level": "L1",
                            "pcp_role": "coordinator",
                        }
                    ],
                },
            )
            self._write_json(
                ops / "wave1" / "l1_alpha" / "l2_stage1_registry.json",
                {
                    "project_id": "proj-1",
                    "conversations": [
                        {
                            "slot": "l2_one",
                            "conversation_id": "cid-l2-1",
                            "requested_model": "gemini-helium-high",
                            "effective_model_arg": "gemini-helium-high",
                            "launch_utc": "2026-12-19T01:00:00Z",
                            "output_dir": str(ops / "wave1" / "l1_alpha" / "l2_one"),
                            "pcp_level": "L2",
                            "pcp_role": "builder",
                        }
                    ],
                },
            )
            self._write_json(
                ops / "wave1" / "l1_alpha" / "l2_pr_registry.json",
                {
                    "project_id": "proj-1",
                    "conversations": [
                        {
                            "slot": "l2_two",
                            "conversation_id": "cid-l2-2",
                            "effective_model_arg": "gemini-helium-medium",
                            "launch_utc": "2026-12-19T01:00:00Z",
                            "output_dir": str(ops / "wave1" / "l1_alpha" / "l2_two"),
                            "pcp_level": "L2",
                            "pcp_role": "verifier",
                        },
                        # Repeat cid-l2-1 to verify zero double-counting across registries.
                        {
                            "slot": "l2_one",
                            "conversation_id": "cid-l2-1",
                            "effective_model_arg": "gemini-helium-high",
                            "launch_utc": "2026-12-19T01:00:00Z",
                            "output_dir": str(ops / "wave1" / "l1_alpha" / "l2_one"),
                            "pcp_level": "L2",
                            "pcp_role": "builder",
                        },
                    ],
                },
            )

            # Duplicate PCP cards in both wave dir and flat shifts/<cid>.json.
            card_l1 = {
                "schema_version": "1.0",
                "conversation_id": "cid-l1-a",
                "level": "L1",
                "role": "coordinator",
                "slot": "l1_alpha",
                "created_utc": "2026-12-19T01:00:00Z",
            }
            self._write_json(ops / "wave1" / "l1_alpha" / "pcp_card.json", card_l1)
            self._write_json(ops / "shifts" / "cid-l1-a.json", card_l1)

            # DONE files with explicit telemetry.
            self._write_json(
                ops / "wave1" / "l1_alpha" / "DONE.json",
                {
                    "slot": "l1_alpha",
                    "status": "completed",
                    "conversation_id": "cid-l1-a",
                    "completed_utc": "2026-12-19T01:10:00Z",  # 600s
                    "issues": [1, 2],
                    "steps": 50,
                    "ops_steps": 20,
                    "strategy_steps": 30,
                    "compactions": 0,
                    "ci_caught": False,
                },
            )
            self._write_json(
                ops / "wave1" / "l1_alpha" / "l2_one" / "DONE.json",
                {
                    "slot": "l2_one",
                    "status": "completed",
                    "conversation_id": "cid-l2-1",
                    "completed_utc": "2026-12-19T01:05:00Z",  # 300s
                    "issues": [1],
                    "compactions": 1,
                    "ci_failed": True,
                    "ci_caught": True,
                },
            )
            self._write_json(
                ops / "wave1" / "l1_alpha" / "l2_two" / "DONE.json",
                {
                    "slot": "l2_two",
                    "status": "completed",
                    "conversation_id": "cid-l2-2",
                    "completed_utc": "2026-12-19T01:05:00Z",  # 300s
                    "issues": [2],
                    "compactions": 0,
                    "ci_passed": True,
                },
            )

            report = rsi_metrics.build_report(ops)

            # Discovery & dedupe.
            disc = report["discovery"]
            self.assertEqual(disc["unique_conversations"], 4)
            self.assertEqual(disc["pcp_cards_raw_files"], 2)
            self.assertEqual(disc["pcp_cards_deduped_count"], 1)
            self.assertEqual(disc["pcp_duplicates_removed"], 1)
            self.assertEqual(disc["registries_scanned"], 4)
            self.assertEqual(disc["warnings"], [])

            # Wave1 strictly isolated from L0 root window (01:00 -> 01:10 = 600s, NOT 00:00 -> 02:00).
            w1 = report["waves"]["wave1"]
            self.assertEqual(w1["conversations_total"], 3)
            self.assertEqual(w1["wall_clock_seconds"], 600.0)
            self.assertEqual(w1["sum_child_duration_seconds"], 1200.0)
            self.assertEqual(w1["parallelism_factor"], 2.0)
            self.assertEqual(w1["max_concurrent_shifts"], 3)

            # Root isolated cleanly.
            root = report["root"]
            self.assertEqual(root["conversations_total"], 1)
            self.assertEqual(root["wall_clock_seconds"], 7200.0)
            self.assertEqual(root["rotation"]["shift_handoffs_count"], 1)
            self.assertEqual(root["rotation"]["trigger_levels"], {"yellow": 1})

            # Overall metrics.
            ov = report["overall"]
            self.assertIsNone(ov["wall_clock_seconds"])
            self.assertEqual(ov["sum_wave_wall_clock_seconds"], 600.0)
            self.assertEqual(ov["completed_done_count"], 3)
            self.assertEqual(ov["completed_issue_ids_count"], 2)
            self.assertEqual(ov["compactions"]["recorded_count"], 4)
            self.assertEqual(ov["compactions"]["avg_per_shift"], 0.75)
            self.assertEqual(ov["ci_catch_rate"]["source"], "explicit")
            self.assertEqual(ov["ci_catch_rate"]["reported_count"], 3)
            self.assertEqual(ov["ci_catch_rate"]["failed_count"], 1)
            self.assertEqual(ov["ci_catch_rate"]["caught_count"], 1)
            self.assertAlmostEqual(ov["ci_catch_rate"]["value"], 1.0, places=4)
            self.assertEqual(ov["l0_l1_step_efficiency"]["l0_l1_steps_total"], 150.0)
            self.assertAlmostEqual(ov["l0_l1_step_efficiency"]["value"], 3 / 150.0, places=4)
            self.assertEqual(ov["ops_to_strategy_ratio"]["method"], "explicit_steps")
            self.assertAlmostEqual(ov["ops_to_strategy_ratio"]["value"], 0.5, places=4)
            self.assertAlmostEqual(ov["ops_to_strategy_ratio"]["explicit_step_ratio"], 0.5, places=4)
            self.assertIn("proxy_ratio", ov["ops_to_strategy_ratio"])

            tiers = ov["model_tier_mix"]["by_tier"]
            self.assertEqual(tiers["l0"]["count"], 1)
            self.assertEqual(tiers["l1"]["count"], 1)
            self.assertEqual(tiers["l2"]["count"], 1)
            self.assertEqual(tiers["worker"]["count"], 1)
            self.assertEqual(tiers["l0"]["pct"], 25.0)

            # Depth telemetry is present on overall, root, and wave1; wave1 has <3 completed L2s so no l3_underutilization.
            self.assertIn("depth_telemetry", ov)
            self.assertIn("depth_telemetry", root)
            self.assertIn("depth_telemetry", w1)
            self.assertEqual(w1["depth_telemetry"]["completed_l2_count"], 2)
            self.assertFalse(any(r["category"] == "l3_underutilization" for r in report["recommendations"]))

    def test_wave1_shaped_sparse_data_no_fabrication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_w1"
            ops.mkdir()

            # Non-manifest JSON must be ignored cleanly.
            self._write_json(ops / "wave2_issues.json", {"issues": [{"number": 1}]})

            self._write_json(
                ops / "shifts" / "l0_shift1" / "SHIFT_HANDOFF.json",
                {
                    "shift_id": "l0_shift1",
                    "role_level": "L0",
                    "conversation_id": "cid-l0-s1",
                    "parent_conversation_id": "founder",
                    "handoff_utc": "2026-12-19T01:20:00Z",
                    "trigger_level": "yellow",
                    "trigger_reasons": [
                        "Shift-staleness watchdog triggered YELLOW (steps=163 >= 160) cleanly"
                    ],
                    "unresolved_tensions": [
                        "main is currently red on Windows CI (3/3 failed for BOM/symlink bugs)"
                    ],
                },
            )
            self._write_json(
                ops / "MANIFEST_WAVE1_L1.json",
                {
                    "project_id": "p",
                    "conversations": [
                        {
                            "slot": "l1_ci_release",
                            "conversation_id": "cid-l1-ci",
                            "effective_model_arg": "gemini-4-neon-medium",
                            "launch_utc": "2026-12-19T00:53:27Z",
                            "output_dir": str(ops / "wave1" / "l1_ci_release"),
                            "pcp_level": "L1",
                            "pcp_role": "coordinator",
                        }
                    ],
                },
            )
            # Sparse Wave-1 DONE.json: lacks model, launch_utc, steps, compactions, ci_caught.
            self._write_json(
                ops / "wave1" / "l1_ci_release" / "DONE.json",
                {
                    "slot": "l1_ci_release",
                    "status": "completed",
                    "conversation_id": "cid-l1-ci",
                    "completed_utc": "2026-12-19T01:13:00Z",
                    "open_tensions": [
                        "pyproject.toml does not yet bundle wheel/sdist data files."
                    ],
                },
            )

            report = rsi_metrics.build_report(ops)
            md = rsi_metrics.render_markdown(report)

            # Step count extracted from trigger_reasons.
            root_st = report["root"]["l0_l1_step_efficiency"]
            self.assertEqual(root_st["l0_l1_steps_total"], 163.0)
            self.assertEqual(root_st["step_sources"], {"trigger_reason": 1})

            # Missing optional metrics are strictly None / N/A, never fabricated 0.
            ov = report["overall"]
            self.assertIsNone(ov["compactions"]["avg_per_shift"])
            self.assertEqual(ov["compactions"]["recorded_count"], 0)
            self.assertIn("N/A (not recorded, 0/2)", md)

            self.assertIsNone(ov["ci_catch_rate"]["value"])
            self.assertEqual(ov["ci_catch_rate"]["reported_count"], 0)
            self.assertEqual(ov["ci_catch_rate"]["source"], "none")
            self.assertGreaterEqual(ov["ci_catch_rate"]["text_failure_mentions"], 1)

            self.assertEqual(ov["ops_to_strategy_ratio"]["method"], "conversation_proxy")
            self.assertIn("conversation_proxy", md)

            cats = {r["category"] for r in report["recommendations"]}
            self.assertIn("shift_rotation", cats)
            self.assertIn("telemetry_gap", cats)
            self.assertIn("cross_os_ci", cats)
            self.assertIn("packaging", cats)
            self.assertIn("cost_routing", cats)

    def test_malformed_json_utf8_bom_and_in_progress_wave(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_edge"
            ops.mkdir()

            # Corrupt registry file.
            bad = ops / "wave1" / "l2_registry.json"
            bad.parent.mkdir(parents=True, exist_ok=True)
            bad.write_text("{broken json", encoding="utf-8")

            # Valid UTF-8-sig BOM manifest for an in-progress wave2.
            self._write_json(
                ops / "MANIFEST_WAVE2.json",
                {
                    "project_id": "p",
                    "conversations": [
                        {
                            "slot": "l1_active",
                            "conversation_id": "cid-w2-1",
                            "effective_model_arg": "gemini-4-neon-medium",
                            "launch_utc": "2026-12-19T01:23:59Z",
                            "output_dir": str(ops / "wave2" / "l1_active"),
                            "pcp_level": "L1",
                            "pcp_role": "coordinator",
                        }
                    ],
                },
                encoding="utf-8-sig",
            )

            # DONE file without conversation_id.
            self._write_json(
                ops / "wave1" / "orphan" / "DONE.json",
                {
                    "slot": "orphan_slot",
                    "status": "completed",
                    "completed_utc": "2026-12-19T01:00:00Z",
                },
                encoding="utf-8-sig",
            )

            report = rsi_metrics.build_report(ops)
            self.assertTrue(any("malformed_json" in w for w in report["discovery"]["warnings"]))
            self.assertTrue(any("missing_conversation_id" in w for w in report["discovery"]["warnings"]))

            w2 = report["waves"]["wave2"]
            self.assertEqual(w2["conversations_total"], 1)
            self.assertEqual(w2["completed_done_count"], 0)
            self.assertIsNone(w2["wall_clock_seconds"])
            self.assertIsNone(w2["parallelism_factor"])
            self.assertTrue(any(r["category"] == "in_progress" for r in report["recommendations"]))

    def test_cli_json_markdown_out_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_cli"
            ops.mkdir()
            self._write_json(
                ops / "MANIFEST_WAVE1.json",
                {
                    "project_id": "p",
                    "conversations": [
                        {
                            "slot": "s1",
                            "conversation_id": "cid-1",
                            "effective_model_arg": "gemini-helium-high",
                            "launch_utc": "2026-12-19T01:00:00Z",
                            "output_dir": str(ops / "wave1" / "s1"),
                            "pcp_level": "L2",
                            "pcp_role": "builder",
                        }
                    ],
                },
            )
            self._write_json(
                ops / "wave1" / "s1" / "DONE.json",
                {
                    "slot": "s1",
                    "status": "completed",
                    "conversation_id": "cid-1",
                    "completed_utc": "2026-12-19T01:02:00Z",
                },
            )

            # --json stdout.
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = rsi_metrics.main(["--ops-dir", str(ops), "--json"])
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["waves"]["wave1"]["wall_clock_seconds"], 120.0)

            # --markdown --out file.
            out_md = Path(tmp) / "reports" / "rsi.md"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = rsi_metrics.main(["--ops-dir", str(ops), "--markdown", "--out", str(out_md)])
            self.assertEqual(rc, 0)
            self.assertTrue(out_md.exists())
            self.assertIn("Fractalpus RSI Telemetry Report", out_md.read_text(encoding="utf-8"))

            # Missing --ops-dir path -> exit 2.
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = rsi_metrics.main(["--ops-dir", str(Path(tmp) / "does_not_exist")])
            self.assertEqual(rc, 2)

    def test_cli_format_flags_and_backward_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_cli_compat"
            ops.mkdir()
            self._write_json(
                ops / "MANIFEST_WAVE1.json",
                {
                    "project_id": "p",
                    "conversations": [
                        {
                            "slot": "l1_w1",
                            "conversation_id": "cid-l1-w1",
                            "effective_model_arg": "gemini-4-neon-medium",
                            "launch_utc": "2026-12-19T01:00:00Z",
                            "output_dir": str(ops / "wave1" / "l1_w1"),
                            "pcp_level": "L1",
                            "pcp_role": "coordinator",
                        }
                    ],
                },
            )
            self._write_json(
                ops / "wave1" / "l1_w1" / "DONE.json",
                {
                    "slot": "l1_w1",
                    "status": "completed",
                    "conversation_id": "cid-l1-w1",
                    "completed_utc": "2026-12-19T01:02:00Z",
                },
            )

            # 1. Default CLI invocation (no --format, no --json) emits Markdown.
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = rsi_metrics.main(["--ops-dir", str(ops)])
            self.assertEqual(rc, 0)
            default_md = buf.getvalue()
            for heading in (
                "Fractalpus RSI Telemetry Report",
                "Wave-over-Wave Delta",
                "Parent-CID Integrity Alerts",
                "4-Tier Hierarchy Tree",
            ):
                self.assertIn(heading, default_md)

            # 2. --json without --format emits valid JSON with expected lists.
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = rsi_metrics.main(["--ops-dir", str(ops), "--json"])
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertIsInstance(parsed.get("wave_deltas"), list)
            self.assertIsInstance(parsed.get("parent_cid_anomalies"), list)

            # 3. --format text emits plain text with Wave Deltas: or Hierarchy Tree:.
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = rsi_metrics.main(["--ops-dir", str(ops), "--format", "text"])
            self.assertEqual(rc, 0)
            text_out = buf.getvalue()
            self.assertTrue(
                "Wave Deltas:" in text_out or "Hierarchy Tree:" in text_out,
                text_out,
            )

            # 4. --format html emits self-contained HTML with no external http(s) URLs.
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = rsi_metrics.main(["--ops-dir", str(ops), "--format", "html"])
            self.assertEqual(rc, 0)
            html_out = buf.getvalue()
            self.assertIn("<!DOCTYPE html>", html_out)
            self.assertIn("<svg", html_out)
            self.assertIn("<details", html_out)
            self.assertNotIn("http://", html_out)
            self.assertNotIn("https://", html_out)

            # 5. Conflicting flags return exit code 2.
            for bad_args in (
                ["--ops-dir", str(ops), "--json", "--format", "html"],
                ["--ops-dir", str(ops), "--markdown", "--format", "text"],
            ):
                err_buf = io.StringIO()
                with redirect_stderr(err_buf):
                    rc = rsi_metrics.main(bad_args)
                self.assertEqual(rc, 2, msg=f"Expected exit 2 for {bad_args}")


class TestWave7fTelemetryTruth(unittest.TestCase):
    """Wave 7F-1 (#122): telemetry truth fixes, transcript backfill, MAST, and Astra Bucket E."""

    @staticmethod
    def _write_json(path: Path, payload: object, *, encoding: str = "utf-8") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2), encoding=encoding)
        return path

    def test_downgrade_gating_requires_steps_and_cost_or_tokens(self) -> None:
        # Both < 5 -> gated (retains l2).
        tier_both_low, reason_both_low = rsi_metrics._evaluate_role_tier(
            "verifier",
            sample_size=5,
            terminal_count=5,
            success_rate=1.0,
            compactions_mean=0.0,
            handoff_count=0,
            steps_mean=10.0,
            cost_mean=0.1,
            tiers_observed={"l2": 5},
            min_samples=3,
            recorded_steps=4,
            recorded_cost_or_tokens=4,
        )
        self.assertEqual(tier_both_low, "l2")
        self.assertIn("downgrade gated", reason_both_low)

        # steps >= 5 but cost_or_tokens < 5 -> gated (retains l2).
        tier_cost_low, reason_cost_low = rsi_metrics._evaluate_role_tier(
            "verifier",
            sample_size=5,
            terminal_count=5,
            success_rate=1.0,
            compactions_mean=0.0,
            handoff_count=0,
            steps_mean=10.0,
            cost_mean=0.1,
            tiers_observed={"l2": 5},
            min_samples=3,
            recorded_steps=5,
            recorded_cost_or_tokens=4,
        )
        self.assertEqual(tier_cost_low, "l2")
        self.assertIn("downgrade gated", reason_cost_low)

        # cost_or_tokens >= 5 but steps < 5 -> gated (retains l1).
        tier_steps_low, reason_steps_low = rsi_metrics._evaluate_role_tier(
            "verifier",
            sample_size=5,
            terminal_count=5,
            success_rate=1.0,
            compactions_mean=0.0,
            handoff_count=0,
            steps_mean=10.0,
            cost_mean=0.1,
            tiers_observed={"l1": 5},
            min_samples=3,
            recorded_steps=4,
            recorded_cost_or_tokens=5,
        )
        self.assertEqual(tier_steps_low, "l1")
        self.assertIn("downgrade gated", reason_steps_low)

        # Both >= 5 -> downgrade allowed (l2 -> worker).
        tier_ok, reason_ok = rsi_metrics._evaluate_role_tier(
            "verifier",
            sample_size=5,
            terminal_count=5,
            success_rate=1.0,
            compactions_mean=0.0,
            handoff_count=0,
            steps_mean=10.0,
            cost_mean=0.1,
            tiers_observed={"l2": 5},
            min_samples=3,
            recorded_steps=5,
            recorded_cost_or_tokens=5,
        )
        self.assertEqual(tier_ok, "worker")
        self.assertIn("downgrade", reason_ok)

        # Also verify build_role_scorecards exposes recorded_steps and recorded_cost_or_tokens.
        recs = [
            {
                **rsi_metrics._new_record(f"cid-v-{i}"),
                "role": "verifier",
                "level": "L2",
                "model": "gemini-helium-high",
                "has_done": True,
                "status": "completed",
                "steps": 12,
                "tokens": 1000,
            }
            for i in range(5)
        ]
        sc = rsi_metrics.build_role_scorecards(recs, min_samples=3)["verifier"]
        self.assertEqual(sc["recorded_steps"], 5)
        self.assertEqual(sc["recorded_cost_or_tokens"], 5)
        self.assertEqual(sc["recommended_tier"], "worker")

    def test_ops_to_strategy_separate_proxy_and_explicit_step_ratios(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_o2s"
            ops.mkdir()
            self._write_json(
                ops / "MANIFEST_WAVE6.json",
                {
                    "conversations": [
                        {
                            "slot": "l1_coord",
                            "conversation_id": "cid-coord",
                            "effective_model_arg": "gemini-4-neon-medium",
                            "launch_utc": "2026-12-19T01:00:00Z",
                            "pcp_level": "L1",
                            "pcp_role": "coordinator",
                        },
                        {
                            "slot": "l2_hygiene",
                            "conversation_id": "cid-ops",
                            "effective_model_arg": "gemini-helium-high",
                            "launch_utc": "2026-12-19T01:00:00Z",
                            "pcp_level": "L2",
                            "pcp_role": "hygiene",
                        },
                    ]
                },
            )
            self._write_json(
                ops / "wave6" / "l1_coord" / "DONE.json",
                {
                    "slot": "l1_coord",
                    "status": "completed",
                    "conversation_id": "cid-coord",
                    "completed_utc": "2026-12-19T01:05:00Z",
                    "ops_steps": 15,
                    "strategy_steps": 30,
                },
            )
            report = rsi_metrics.build_report(ops, brain_dir=Path(tmp) / "no_brain")
            o2s = report["overall"]["ops_to_strategy_ratio"]
            self.assertEqual(o2s["method"], "explicit_steps")
            self.assertAlmostEqual(o2s["explicit_step_ratio"], 0.5, places=4)
            self.assertAlmostEqual(o2s["value"], 0.5, places=4)
            self.assertAlmostEqual(o2s["proxy_ratio"], 1.0, places=4)

    def test_exact_cid_dedup_precedence_and_truncated_cid_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_dedupe"
            ops.mkdir()

            # 1. Exact CID duplicate: terminal status + explicit L2 (via DONE.json) must survive non-terminal _v2 overwrite.
            exact_cid = "11111111-2222-3333-4444-555555555555"
            self._write_json(
                ops / "wave6" / "l2_exact" / "DONE.json",
                {
                    "slot": "l2_exact",
                    "conversation_id": exact_cid,
                    "pcp_level": "L2",
                    "pcp_role": "builder",
                    "status": "completed",
                    "completed_utc": "2026-12-19T01:05:00Z",
                    "steps": 42,
                },
            )
            self._write_json(
                ops / "MANIFEST_WAVE6_v2.json",
                {
                    "conversations": [
                        {
                            "slot": "l2_exact",
                            "conversation_id": exact_cid,
                            "status": "launched",
                        }
                    ]
                },
            )

            # 2. Truncated CID typo vs valid 36-char UUID in same (wave, slot).
            trunc_cid = "28bb0160-cc92-41aa-a24a-ba4467cc00"
            valid_cid = "28bb0160-cc92-41aa-a24a-ba446706cc00"
            self._write_json(
                ops / "wave6" / "l2_registry.json",
                {
                    "conversations": [
                        {
                            "slot": "l2_w6d2_hygiene_v130",
                            "conversation_id": trunc_cid,
                            "pcp_level": "L2",
                            "pcp_role": "hygiene",
                            "status": "completed",
                            "steps": 18,
                        },
                        {
                            "slot": "l2_w6d2_hygiene_v130",
                            "conversation_id": valid_cid,
                            "pcp_level": "L2",
                            "pcp_role": "hygiene",
                            "status": "launched",
                        },
                    ]
                },
            )
            self._write_json(
                ops / "wave6" / "l2_w6d2_hygiene_v130" / "DONE.json",
                {
                    "slot": "l2_w6d2_hygiene_v130",
                    "conversation_id": trunc_cid,
                    "status": "completed",
                    "completed_utc": "2026-12-19T01:10:00Z",
                },
            )

            # 3. Two distinct valid 36-char UUIDs in the SAME slot must remain separate (shift rotation).
            rot_a = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeee1"
            rot_b = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeee2"
            self._write_json(
                ops / "wave6" / "l2_rot_registry.json",
                {
                    "conversations": [
                        {"slot": "l2_rotated", "conversation_id": rot_a, "pcp_level": "L2", "status": "completed"},
                        {"slot": "l2_rotated", "conversation_id": rot_b, "pcp_level": "L2", "status": "completed"},
                    ]
                },
            )

            report = rsi_metrics.build_report(ops, brain_dir=Path(tmp) / "no_brain")
            by_cid = {s["conversation_id"]: s for s in report["shifts"]}

            # Exact CID preserved terminal status & explicit L2.
            self.assertIn(exact_cid, by_cid)
            self.assertEqual(by_cid[exact_cid]["status"], "completed")
            self.assertEqual(by_cid[exact_cid]["level"], "L2")
            self.assertEqual(by_cid[exact_cid]["steps"], 42)

            # Truncated CID merged cleanly into valid 36-char UUID with terminal status & telemetry preserved.
            self.assertNotIn(trunc_cid, by_cid)
            self.assertIn(valid_cid, by_cid)
            self.assertEqual(by_cid[valid_cid]["status"], "completed")
            self.assertEqual(by_cid[valid_cid]["level"], "L2")
            self.assertEqual(by_cid[valid_cid]["steps"], 18)
            self.assertTrue(by_cid[valid_cid]["has_done"])
            self.assertTrue(
                any("merged_truncated_cid" in w for w in report["discovery"]["warnings"])
            )

            # Distinct valid 36-char UUIDs in same slot stay separate.
            self.assertIn(rot_a, by_cid)
            self.assertIn(rot_b, by_cid)

    def test_transcript_backfill_explicit_tokens_char4_and_malformed_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_tx"
            brain = Path(tmp) / "brain"
            ops.mkdir()
            cid_tok = "10000000-0000-4000-8000-000000000001"
            cid_char4 = "10000000-0000-4000-8000-000000000002"
            cid_miss = "10000000-0000-4000-8000-000000000003"

            self._write_json(
                ops / "MANIFEST_WAVE6.json",
                {
                    "conversations": [
                        {"slot": "s_tok", "conversation_id": cid_tok, "pcp_level": "L2", "status": "completed"},
                        {"slot": "s_char4", "conversation_id": cid_char4, "pcp_level": "L2", "status": "completed"},
                        {"slot": "s_miss", "conversation_id": cid_miss, "pcp_level": "L2", "status": "completed"},
                    ]
                },
            )

            # Transcript 1: explicit input_tokens/output_tokens + CHECKPOINT + malformed line + ERROR_MESSAGE.
            t1 = brain / cid_tok / ".system_generated" / "logs" / "transcript.jsonl"
            t1.parent.mkdir(parents=True, exist_ok=True)
            t1.write_text(
                "\n".join([
                    json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "input_tokens": 120, "output_tokens": 80, "model": "gemini-helium-high"}),
                    json.dumps({"step_index": 1, "type": "CHECKPOINT", "status": "DONE"}),
                    "{malformed jsonl line",
                    json.dumps({"step_index": 2, "type": "ERROR_MESSAGE", "content": "boom"}),
                    json.dumps({"step_index": 3, "type": "PLANNER_RESPONSE", "input_tokens": 50, "output_tokens": 50}),
                ]),
                encoding="utf-8",
            )

            # Transcript 2: no explicit tokens -> char // 4 fallback tagged estimated_char4.
            t2 = brain / cid_char4 / ".system_generated" / "logs" / "transcript.jsonl"
            t2.parent.mkdir(parents=True, exist_ok=True)
            t2.write_text(
                "\n".join([
                    json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "content": "x" * 400}),
                    json.dumps({"step_index": 1, "type": "CHECKPOINT", "status": "DONE"}),
                ]),
                encoding="utf-8",
            )

            report = rsi_metrics.build_report(ops, brain_dir=brain)
            by_cid = {s["conversation_id"]: s for s in report["shifts"]}

            r_tok = by_cid[cid_tok]
            self.assertTrue(r_tok["has_transcript"])
            self.assertTrue(r_tok["transcript_backfilled"])
            self.assertEqual(r_tok["steps"], 2)
            self.assertEqual(r_tok["step_source"], "transcript")
            self.assertEqual(r_tok["compactions"], 1)
            self.assertEqual(r_tok["compaction_source"], "transcript")
            self.assertEqual(r_tok["token_estimate"], 300)
            self.assertEqual(r_tok["token_estimate_source"], "transcript_tokens")
            self.assertEqual(r_tok["error_message_count"], 1)

            r_c4 = by_cid[cid_char4]
            self.assertTrue(r_c4["has_transcript"])
            self.assertEqual(r_c4["steps"], 1)
            self.assertEqual(r_c4["compactions"], 1)
            self.assertGreater(r_c4["token_estimate"], 0)
            self.assertEqual(r_c4["token_estimate_source"], "estimated_char4")

            # Coverage metrics emitted in both discovery & overall (2 of 3 found & backfilled = 66.7%).
            for section in (report["discovery"], report["overall"]):
                self.assertEqual(section["transcript_found_count"], 2)
                self.assertEqual(section["transcript_backfilled_count"], 2)
                self.assertAlmostEqual(section["backfill_coverage_pct"], 66.7, places=1)
                self.assertAlmostEqual(section["telemetry_coverage_pct"], 66.7, places=1)

    def test_deterministic_mast_failure_buckets_and_explicit_preservation(self) -> None:
        rec = {
            **rsi_metrics._new_record("cid-mast-1"),
            "status": "failed",
            "compactions": 3,
            "error_message_count": 2,
            "transcript_exit_codes": 4,
            "ci_failed": True,
            "ci_caught": False,
            "mast_failure_buckets": {"FM-2.1": 7},
        }
        rsi_metrics._derive_mast_failure_buckets(rec)
        b = rec["mast_failure_buckets"]
        self.assertEqual(b["FM-2.1"], 7)  # explicit DONE.json bucket preserved
        self.assertEqual(b["FM-1.3"], 1)  # compactions >= 3
        self.assertEqual(b["FM-2.5"], 2)  # error_message_count
        self.assertEqual(b["FM-2.6"], 4)  # transcript_exit_codes
        self.assertEqual(b["FM-3.1"], 1)  # failed status
        self.assertEqual(b["FM-3.2"], 1)  # ci_failed=True, ci_caught=False

    def test_astra_bucket_e_items_e3_e5_e6_e7_e9_e10(self) -> None:
        # P1-E3: status="done" and status="completed" unified in completed counts.
        recs_e3 = [
            {**rsi_metrics._new_record("c1"), "has_done": True, "status": "done", "level": "L2"},
            {**rsi_metrics._new_record("c2"), "has_done": True, "status": "completed", "level": "L2"},
        ]
        m_e3 = rsi_metrics._compute_group_metrics(
            recs_e3,
            scope="wave",
            all_records_by_cid={r["conversation_id"]: r for r in recs_e3},
        )
        self.assertEqual(m_e3["completed_done_count"], 2)

        # P1-E5: ci_failed=True, ci_caught=False must yield 0.0 (NOT 1.0).
        recs_e5 = [
            {**rsi_metrics._new_record("c_fail"), "ci_failed": True, "ci_caught": False},
        ]
        m_e5 = rsi_metrics._compute_group_metrics(
            recs_e5,
            scope="wave",
            all_records_by_cid={"c_fail": recs_e5[0]},
        )
        self.assertEqual(m_e5["ci_catch_rate"]["failed_count"], 1)
        self.assertEqual(m_e5["ci_catch_rate"]["caught_count"], 0)
        self.assertEqual(m_e5["ci_catch_rate"]["value"], 0.0)

        # P1-E6: reject negative numbers, NaN, Infinity, -Infinity in numeric telemetry fields.
        for bad_val in (-1, -0.01, float("nan"), float("inf"), float("-inf")):
            r_bad = rsi_metrics._new_record("c_bad")
            rsi_metrics._apply_optional_telemetry(
                r_bad,
                {
                    "steps": bad_val,
                    "ops_steps": bad_val,
                    "strategy_steps": bad_val,
                    "compactions": bad_val,
                    "tokens": bad_val,
                    "cost_usd": bad_val,
                },
            )
            self.assertIsNone(r_bad["steps"], msg=f"Accepted bad steps={bad_val!r}")
            self.assertIsNone(r_bad["ops_steps"], msg=f"Accepted bad ops_steps={bad_val!r}")
            self.assertIsNone(r_bad["strategy_steps"], msg=f"Accepted bad strategy_steps={bad_val!r}")
            self.assertIsNone(r_bad["compactions"], msg=f"Accepted bad compactions={bad_val!r}")
            self.assertIsNone(r_bad["tokens"], msg=f"Accepted bad tokens={bad_val!r}")
            self.assertIsNone(r_bad["cost_usd"], msg=f"Accepted bad cost_usd={bad_val!r}")

        # P1-E7: two unlinked DONE.json files sharing wave and basename/parent folder name do NOT collide.
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_unlinked"
            self._write_json(
                ops / "wave6" / "a" / "shared" / "DONE.json",
                {"slot": "shared", "status": "completed", "completed_utc": "2026-12-19T01:00:00Z"},
            )
            self._write_json(
                ops / "wave6" / "b" / "shared" / "DONE.json",
                {"slot": "shared", "status": "completed", "completed_utc": "2026-12-19T01:01:00Z"},
            )
            report = rsi_metrics.build_report(ops, brain_dir=Path(tmp) / "no_brain")
            self.assertEqual(report["discovery"]["unique_conversations"], 2)
            self.assertEqual(report["waves"]["wave6"]["completed_done_count"], 2)

        # P1-E9: reversed timestamps (end_dt < start_dt) do NOT pollute wall_clock_seconds or paired_durations.
        r_rev = {
            **rsi_metrics._new_record("c_rev"),
            "launch_utc": "2026-12-19T02:00:00Z",
            "completed_utc": "2026-12-19T01:00:00Z",
            "status": "completed",
            "has_done": True,
        }
        m_rev = rsi_metrics._compute_group_metrics(
            [r_rev],
            scope="wave",
            all_records_by_cid={"c_rev": r_rev},
        )
        self.assertIsNone(m_rev["wall_clock_seconds"])
        self.assertIsNone(m_rev["sum_child_duration_seconds"])
        self.assertIsNone(m_rev["parallelism_factor"])

        # P1-E10: invalid UTF-8 bytes in JSON file handled cleanly by _load_json_file().
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp)
            bad_utf8 = ops / "bad_utf8.json"
            bad_utf8.write_bytes(b"\xff\xfe\x00\x01not-utf8")
            warnings: list[str] = []
            res = rsi_metrics._load_json_file(bad_utf8, warnings, ops)
            self.assertIsNone(res)
            self.assertTrue(any("UnicodeDecodeError" in w for w in warnings), warnings)


if __name__ == "__main__":
    unittest.main()
