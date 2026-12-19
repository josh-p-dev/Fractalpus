"""Tests for Epic #19 (Wave 2B): parallel guards, role routing, sniper, apply-plan."""
from __future__ import annotations

import io
import json
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from typing import Any
from unittest import mock

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import gh_board  # noqa: E402
import org_bus  # noqa: E402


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
            self.assertIn("chief_of_staff", rec["tags"])
            self.assertTrue(captured[0]["prompt"][0]["text"].startswith("/swarm\n"))
            self.assertIn("# CoS Role", captured[0]["prompt"][0]["text"])

            # Shift card records no_gh_issue=True & parent_issue="19" & composable_role
            card = json.loads((out_dir / "pcp_card.json").read_text(encoding="utf-8"))
            self.assertTrue(card["no_gh_issue"])
            self.assertEqual(card["parent_issue"], "19")
            self.assertEqual(card["epic_issue"], "19")
            self.assertEqual(card["composable_role"], "chief_of_staff")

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


if __name__ == "__main__":
    unittest.main()
