"""Tests for parallel launch, blackboard, worktree audit, lifecycle CLIs, and RSI metrics."""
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
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_bus  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
