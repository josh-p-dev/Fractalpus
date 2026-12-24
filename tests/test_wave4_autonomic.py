"""Tests for Wave 4 Issue #47: Live RSI telemetry closure & cmd_watch child-active fix."""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import org_bus  # noqa: E402
import rsi_metrics  # noqa: E402


def _write_json(path: pathlib.Path, data: dict) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _make_done_payload(
    *,
    slot: str,
    cid: str,
    deliverable: pathlib.Path,
    extra: dict | None = None,
) -> dict:
    payload: dict = {
        "slot": slot,
        "status": "completed",
        "conversation_id": cid,
        "deliverable_path": str(deliverable),
        "completed_utc": "2026-12-19T02:00:00Z",
    }
    if extra:
        payload.update(extra)
    return payload


def _mock_git_gh_ok(repo: pathlib.Path):
    def _runner(cmd: list[str], cwd: pathlib.Path | None = None) -> tuple[int, str, str]:
        if "rev-parse" in cmd:
            return 0, "abc1234\n", ""
        if "status" in cmd:
            return 0, "## main\n", ""
        if "worktree" in cmd:
            return 0, f"worktree {repo.as_posix()}\nHEAD abc1234\nbranch refs/heads/main\n", ""
        if cmd[:2] == ["gh", "pr"]:
            return 0, "[]", ""
        if cmd[:2] == ["gh", "issue"]:
            return 0, "[]", ""
        return 0, "", ""

    return _runner


class TestValidateTelemetryEnrichment(unittest.TestCase):
    """Tests for `org_bus.py validate --kind done` PCP telemetry backfill."""

    def test_backfills_from_artifact_dir_pcp_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_app_data = root / "appdata"
            fake_app_data.mkdir()
            art_dir = root / "artifact"
            _write_json(
                art_dir / "scratch" / ".pcp_state.json",
                {
                    "schema_version": "1.2",
                    "conversation_id": "cid-art-1",
                    "compactions": 2,
                    "steps": 48,
                    "ops_steps": 18,
                    "strategy_steps": 30,
                    "ci_caught": True,
                    "ci_failed": True,
                    "ci_passed": False,
                },
            )
            deliv = root / "deliverable.md"
            deliv.write_text("# Done\n", encoding="utf-8")
            done_path = _write_json(
                root / "DONE.json",
                _make_done_payload(slot="l2_art", cid="cid-art-1", deliverable=deliv),
            )

            # validate_json_packet itself must remain pure/read-only.
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data)}):
                self.assertEqual(org_bus.validate_json_packet(done_path, "done"), [])
            self.assertNotIn("compactions", json.loads(done_path.read_text(encoding="utf-8")))

            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data)}), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "validate",
                    "--kind",
                    "done",
                    "--file",
                    str(done_path),
                    "--record-telemetry",
                    "--artifact-dir",
                    str(art_dir),
                ],
            ), contextlib.redirect_stdout(buf):
                rc = org_bus.main()
            self.assertEqual(rc, 0)
            resp = json.loads(buf.getvalue())
            self.assertTrue(resp["valid"])
            self.assertCountEqual(
                resp["telemetry_recorded"],
                ["compactions", "steps", "ops_steps", "strategy_steps", "ci_caught", "ci_failed", "ci_passed"],
            )
            updated = json.loads(done_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["compactions"], 2)
            self.assertEqual(updated["steps"], 48)
            self.assertEqual(updated["ops_steps"], 18)
            self.assertEqual(updated["strategy_steps"], 30)
            self.assertIs(updated["ci_caught"], True)
            self.assertIs(updated["ci_failed"], True)
            self.assertIs(updated["ci_passed"], False)

    def test_falls_back_to_sibling_manifest_telemetry_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_app_data = root / "appdata"
            fake_app_data.mkdir()
            slot_dir = root / "slot_a"
            deliv = slot_dir / "deliverable.md"
            deliv.parent.mkdir(parents=True)
            deliv.write_text("# Done\n", encoding="utf-8")
            done_path = _write_json(
                slot_dir / "DONE.json",
                _make_done_payload(slot="l2_sidecar", cid="cid-sidecar-9", deliverable=deliv),
            )
            _write_json(
                slot_dir / "manifest_telemetry_cid-sidecar-9.json",
                {
                    "schema_version": "1.0",
                    "conversations": [
                        {
                            "conversation_id": "cid-other",
                            "compactions": 99,
                            "steps": 999,
                        },
                        {
                            "conversation_id": "cid-sidecar-9",
                            "compactions": 1,
                            "steps": 33,
                            "ops_steps": 13,
                            "strategy_steps": 20,
                            "ci_caught": False,
                            "ci_failed": False,
                            "ci_passed": True,
                        },
                    ],
                },
            )

            buf = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {
                    "ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data),
                    "FRACTALPUS_USER_CONFIG": str(root / "no_user_config.json"),
                },
            ), mock.patch.object(
                sys,
                "argv",
                ["org_bus.py", "validate", "--kind", "done", "--file", str(done_path)],
            ), contextlib.redirect_stdout(buf):
                rc = org_bus.main()
            self.assertEqual(rc, 0)
            updated = json.loads(done_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["compactions"], 1)
            self.assertEqual(updated["steps"], 33)
            self.assertEqual(updated["ops_steps"], 13)
            self.assertEqual(updated["strategy_steps"], 20)
            self.assertIs(updated["ci_caught"], False)
            self.assertIs(updated["ci_passed"], True)

    def test_does_not_clobber_existing_fields_unless_explicit_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_app_data = root / "appdata"
            fake_app_data.mkdir()
            art_dir = root / "artifact"
            _write_json(
                art_dir / "scratch" / ".pcp_state.json",
                {
                    "conversation_id": "cid-keep",
                    "compactions": 5,
                    "steps": 90,
                    "ops_steps": 40,
                    "strategy_steps": 50,
                    "ci_caught": True,
                },
            )
            deliv = root / "deliverable.md"
            deliv.write_text("# Done\n", encoding="utf-8")
            done_path = _write_json(
                root / "DONE.json",
                _make_done_payload(
                    slot="l2_keep",
                    cid="cid-keep",
                    deliverable=deliv,
                    extra={"steps": 42, "compactions": 0},
                ),
            )

            # First validate without overrides: fills missing fields, preserves steps=42 & compactions=0.
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data)}), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "validate",
                    "--kind",
                    "done",
                    "--file",
                    str(done_path),
                    "--artifact-dir",
                    str(art_dir),
                ],
            ), contextlib.redirect_stdout(buf):
                self.assertEqual(org_bus.main(), 0)
            after1 = json.loads(done_path.read_text(encoding="utf-8"))
            self.assertEqual(after1["steps"], 42)
            self.assertEqual(after1["compactions"], 0)
            self.assertEqual(after1["ops_steps"], 40)
            self.assertEqual(after1["strategy_steps"], 50)
            self.assertIs(after1["ci_caught"], True)

            # Second validate WITH explicit override flags: updates only overridden keys.
            buf2 = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data)}), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "validate",
                    "--kind",
                    "done",
                    "--file",
                    str(done_path),
                    "--artifact-dir",
                    str(art_dir),
                    "--steps",
                    "77",
                    "--ci-caught",
                    "false",
                ],
            ), contextlib.redirect_stdout(buf2):
                self.assertEqual(org_bus.main(), 0)
            resp2 = json.loads(buf2.getvalue())
            self.assertCountEqual(resp2["telemetry_recorded"], ["steps", "ci_caught"])
            after2 = json.loads(done_path.read_text(encoding="utf-8"))
            self.assertEqual(after2["steps"], 77)
            self.assertIs(after2["ci_caught"], False)
            self.assertEqual(after2["compactions"], 0)

    def test_leaves_done_untouched_when_no_pcp_state_and_no_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_app_data = root / "appdata"
            fake_app_data.mkdir()
            deliv = root / "deliverable.md"
            deliv.write_text("# Done\n", encoding="utf-8")
            done_path = _write_json(
                root / "DONE.json",
                _make_done_payload(slot="l2_empty", cid="cid-no-state", deliverable=deliv),
            )
            before_raw = done_path.read_text(encoding="utf-8")
            cfg_path = _write_json(
                root / "no_done_audit.json",
                {"jev": {"enabled": False, "live_hooks": {"done_audit": False}}},
            )

            buf = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {
                    "ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data),
                    "FRACTALPUS_USER_CONFIG": str(root / "no_user_config.json"),
                    "FRACTALPUS_CONFIG": str(cfg_path),
                },
            ), mock.patch.object(
                sys,
                "argv",
                ["org_bus.py", "validate", "--kind", "done", "--file", str(done_path)],
            ), contextlib.redirect_stdout(buf):
                self.assertEqual(org_bus.main(), 0)
            resp = json.loads(buf.getvalue())
            self.assertEqual(resp, {"valid": True, "file": str(done_path), "kind": "done"})
            self.assertEqual(done_path.read_text(encoding="utf-8"), before_raw)

    def test_does_not_mutate_invalid_done_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_app_data = root / "appdata"
            fake_app_data.mkdir()
            art_dir = root / "artifact"
            _write_json(
                art_dir / "scratch" / ".pcp_state.json",
                {"conversation_id": "cid-bad", "compactions": 3, "steps": 99},
            )
            done_path = _write_json(
                root / "DONE.json",
                {"slot": "l2_bad", "status": "completed", "conversation_id": "cid-bad"},
            )
            before_raw = done_path.read_text(encoding="utf-8")

            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data)}), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "validate",
                    "--kind",
                    "done",
                    "--file",
                    str(done_path),
                    "--artifact-dir",
                    str(art_dir),
                    "--steps",
                    "123",
                ],
            ), contextlib.redirect_stdout(buf):
                rc = org_bus.main()
            self.assertEqual(rc, 1)
            self.assertEqual(done_path.read_text(encoding="utf-8"), before_raw)


class TestLifecycleTelemetry(unittest.TestCase):
    """Tests for `close-wave`, `rotate-shift`, and E2E closure into `rsi_metrics.build_report`."""

    def test_close_wave_aggregates_two_children_and_dry_run_writes_zero_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_app_data = root / "appdata"
            fake_app_data.mkdir()
            repo = root / "repo"
            ops = root / "ops"
            (repo / ".ops").mkdir(parents=True)
            _write_json(repo / ".ops" / "fractalpus.json", {})

            d1 = root / "c1" / "deliverable.md"
            d2 = root / "c2" / "deliverable.md"
            d1.parent.mkdir(parents=True)
            d2.parent.mkdir(parents=True)
            d1.write_text("# C1\n", encoding="utf-8")
            d2.write_text("# C2\n", encoding="utf-8")

            dn1 = _write_json(
                d1.parent / "DONE.json",
                _make_done_payload(
                    slot="l2_c1",
                    cid="cid-c1",
                    deliverable=d1,
                    extra={
                        "compactions": 1,
                        "steps": 40,
                        "ops_steps": 15,
                        "strategy_steps": 25,
                        "ci_caught": True,
                        "ci_failed": True,
                        "ci_passed": False,
                    },
                ),
            )
            dn2 = _write_json(
                d2.parent / "DONE.json",
                _make_done_payload(slot="l2_c2", cid="cid-c2", deliverable=d2),
            )
            # Child 2 telemetry comes from sidecar.
            _write_json(
                d2.parent / "manifest_telemetry_cid-c2.json",
                {
                    "schema_version": "1.0",
                    "conversations": [
                        {
                            "conversation_id": "cid-c2",
                            "compactions": 0,
                            "steps": 60,
                            "ops_steps": 20,
                            "strategy_steps": 40,
                            "ci_caught": False,
                            "ci_failed": False,
                            "ci_passed": True,
                        }
                    ],
                },
            )
            manifest = _write_json(
                ops / "manifest.json",
                {
                    "conversations": [
                        {"slot": "l2_c1", "conversation_id": "cid-c1", "done_sentinel": str(dn1)},
                        {"slot": "l2_c2", "conversation_id": "cid-c2", "done_sentinel": str(dn2)},
                    ]
                },
            )

            # Dry-run writes zero files and reports aggregated telemetry.
            out_dry = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data)}), mock.patch.object(
                org_bus, "_run_cmd_capture", side_effect=_mock_git_gh_ok(repo)
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "close-wave",
                    "--wave",
                    "wave4",
                    "--manifest",
                    str(manifest),
                    "--repo-root",
                    str(repo),
                    "--ops-dir",
                    str(ops),
                    "--dry-run",
                ],
            ), contextlib.redirect_stdout(out_dry):
                self.assertEqual(org_bus.main(), 0)
            rec_dry = json.loads(out_dry.getvalue())
            self.assertTrue(rec_dry["handoff_valid"])
            self.assertFalse(pathlib.Path(rec_dry["handoff_json"]).exists())
            self.assertEqual(
                rec_dry["telemetry"],
                {
                    "compactions": 1,
                    "steps": 100,
                    "ops_steps": 35,
                    "strategy_steps": 65,
                    "ci_caught": True,
                    "ci_failed": True,
                    "ci_passed": False,
                },
            )

            # Real write with --no-retire persists telemetry onto SHIFT_HANDOFF.json.
            out_real = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data)}), mock.patch.object(
                org_bus, "_run_cmd_capture", side_effect=_mock_git_gh_ok(repo)
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "close-wave",
                    "--wave",
                    "wave4",
                    "--manifest",
                    str(manifest),
                    "--repo-root",
                    str(repo),
                    "--ops-dir",
                    str(ops),
                    "--no-retire",
                ],
            ), contextlib.redirect_stdout(out_real):
                self.assertEqual(org_bus.main(), 0)
            rec_real = json.loads(out_real.getvalue())
            hf = json.loads(pathlib.Path(rec_real["handoff_json"]).read_text(encoding="utf-8"))
            self.assertEqual(hf["compactions"], 1)
            self.assertEqual(hf["steps"], 100)
            self.assertEqual(hf["ops_steps"], 35)
            self.assertEqual(hf["strategy_steps"], 65)
            self.assertIs(hf["ci_caught"], True)
            self.assertIs(hf["ci_failed"], True)
            self.assertIs(hf["ci_passed"], False)
            self.assertEqual(hf["active_state"]["telemetry_children_reported"], 2)
            self.assertEqual(org_bus.validate_json_packet(pathlib.Path(rec_real["handoff_json"]), "handoff"), [])

    def test_close_wave_sparse_children_no_fabrication(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_app_data = root / "appdata"
            fake_app_data.mkdir()
            repo = root / "repo"
            ops = root / "ops"
            (repo / ".ops").mkdir(parents=True)
            _write_json(repo / ".ops" / "fractalpus.json", {})
            d1 = root / "d1.md"
            d1.write_text("# Sparse\n", encoding="utf-8")
            dn1 = _write_json(
                root / "DONE.json",
                _make_done_payload(slot="l2_sparse", cid="cid-sparse", deliverable=d1),
            )
            manifest = _write_json(
                ops / "manifest.json",
                {"conversations": [{"slot": "l2_sparse", "conversation_id": "cid-sparse", "done_sentinel": str(dn1)}]},
            )
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data)}), mock.patch.object(
                org_bus, "_run_cmd_capture", side_effect=_mock_git_gh_ok(repo)
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "close-wave",
                    "--wave",
                    "wave_sparse",
                    "--manifest",
                    str(manifest),
                    "--repo-root",
                    str(repo),
                    "--ops-dir",
                    str(ops),
                    "--no-retire",
                ],
            ), contextlib.redirect_stdout(out):
                self.assertEqual(org_bus.main(), 0)
            rec = json.loads(out.getvalue())
            hf = json.loads(pathlib.Path(rec["handoff_json"]).read_text(encoding="utf-8"))
            self.assertEqual(rec["telemetry"], {})
            for key in ("compactions", "steps", "ops_steps", "strategy_steps", "ci_caught", "ci_failed", "ci_passed"):
                self.assertNotIn(key, hf)

    def test_rotate_shift_pcp_regex_fallback_override_and_sparse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_app_data = root / "appdata"
            fake_app_data.mkdir()
            repo = root / "repo"
            ops = root / "ops"
            (repo / ".ops").mkdir(parents=True)
            _write_json(repo / ".ops" / "fractalpus.json", {})

            # 1. PCP state present + explicit override wins.
            art_dir = root / "art"
            _write_json(
                art_dir / "scratch" / ".pcp_state.json",
                {
                    "conversation_id": "cid-l0-pcp",
                    "compactions": 2,
                    "steps": 140,
                    "ops_steps": 50,
                    "strategy_steps": 90,
                    "ci_caught": True,
                    "ci_failed": True,
                    "ci_passed": False,
                },
            )
            out1 = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data)}), mock.patch.object(
                org_bus, "_run_cmd_capture", side_effect=_mock_git_gh_ok(repo)
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "rotate-shift",
                    "--shift-id",
                    "l0_shift_pcp",
                    "--role-level",
                    "L0",
                    "--conversation-id",
                    "cid-l0-pcp",
                    "--trigger-reason",
                    "steps=165 >= 160",
                    "--repo-root",
                    str(repo),
                    "--ops-dir",
                    str(ops),
                    "--artifact-dir",
                    str(art_dir),
                    "--steps",
                    "172",
                    "--no-retire",
                ],
            ), contextlib.redirect_stdout(out1):
                self.assertEqual(org_bus.main(), 0)
            rec1 = json.loads(out1.getvalue())
            hf1 = json.loads(pathlib.Path(rec1["handoff_json"]).read_text(encoding="utf-8"))
            self.assertEqual(org_bus.validate_json_packet(pathlib.Path(rec1["handoff_json"]), "handoff"), [])
            self.assertEqual(hf1["steps"], 172)  # CLI override wins over PCP (140) and regex (165)
            self.assertEqual(hf1["compactions"], 2)
            self.assertEqual(hf1["ops_steps"], 50)
            self.assertEqual(hf1["strategy_steps"], 90)
            self.assertIs(hf1["ci_caught"], True)

            # 2. Absent PCP state + regex fallback in trigger_reason.
            out2 = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data)}), mock.patch.object(
                org_bus, "_run_cmd_capture", side_effect=_mock_git_gh_ok(repo)
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "rotate-shift",
                    "--shift-id",
                    "l0_shift_regex",
                    "--role-level",
                    "L0",
                    "--conversation-id",
                    "cid-l0-regex",
                    "--trigger-reason",
                    "steps=165 >= 160",
                    "--repo-root",
                    str(repo),
                    "--ops-dir",
                    str(ops),
                    "--no-retire",
                ],
            ), contextlib.redirect_stdout(out2):
                self.assertEqual(org_bus.main(), 0)
            rec2 = json.loads(out2.getvalue())
            hf2 = json.loads(pathlib.Path(rec2["handoff_json"]).read_text(encoding="utf-8"))
            self.assertEqual(hf2["steps"], 165)
            for key in ("compactions", "ops_steps", "strategy_steps", "ci_caught", "ci_failed", "ci_passed"):
                self.assertNotIn(key, hf2)

            # 3. Absent PCP state & no steps in trigger_reason -> zero fabricated keys.
            out3 = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data)}), mock.patch.object(
                org_bus, "_run_cmd_capture", side_effect=_mock_git_gh_ok(repo)
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "rotate-shift",
                    "--shift-id",
                    "l0_shift_empty",
                    "--role-level",
                    "L0",
                    "--conversation-id",
                    "cid-l0-empty",
                    "--trigger-reason",
                    "phase_boundary",
                    "--repo-root",
                    str(repo),
                    "--ops-dir",
                    str(ops),
                    "--no-retire",
                ],
            ), contextlib.redirect_stdout(out3):
                self.assertEqual(org_bus.main(), 0)
            rec3 = json.loads(out3.getvalue())
            hf3 = json.loads(pathlib.Path(rec3["handoff_json"]).read_text(encoding="utf-8"))
            for key in ("compactions", "steps", "ops_steps", "strategy_steps", "ci_caught", "ci_failed", "ci_passed"):
                self.assertNotIn(key, hf3)

    def test_e2e_org_bus_to_rsi_metrics_closure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_app_data = root / "appdata"
            fake_app_data.mkdir()
            repo = root / "repo"
            ops = root / "ops"
            (repo / ".ops").mkdir(parents=True)
            _write_json(repo / ".ops" / "fractalpus.json", {})

            # Seed L2 child under wave4 with PCP state in artifact_dir.
            l2_dir = ops / "wave4" / "l2_builder"
            l2_deliv = l2_dir / "deliverable.md"
            l2_deliv.parent.mkdir(parents=True)
            l2_deliv.write_text("# Built\n", encoding="utf-8")
            l2_done = _write_json(
                l2_dir / "DONE.json",
                _make_done_payload(slot="l2_builder", cid="cid-l2-b", deliverable=l2_deliv),
            )
            l2_art = root / "l2_art"
            _write_json(
                l2_art / "scratch" / ".pcp_state.json",
                {
                    "conversation_id": "cid-l2-b",
                    "compactions": 1,
                    "steps": 55,
                    "ops_steps": 15,
                    "strategy_steps": 40,
                    "ci_caught": True,
                    "ci_failed": True,
                    "ci_passed": False,
                },
            )
            manifest = _write_json(
                ops / "wave4" / "manifest_wave4.json",
                {
                    "conversations": [
                        {
                            "slot": "l2_builder",
                            "pcp_level": "L2",
                            "conversation_id": "cid-l2-b",
                            "done_sentinel": str(l2_done),
                        }
                    ]
                },
            )

            # Step 1: validate --kind done backfills L2 DONE.json from PCP state.
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data)}), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "validate",
                    "--kind",
                    "done",
                    "--file",
                    str(l2_done),
                    "--artifact-dir",
                    str(l2_art),
                ],
            ), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(org_bus.main(), 0)

            # Step 2: close-wave aggregates L2 telemetry into wave4 SHIFT_HANDOFF.json.
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data)}), mock.patch.object(
                org_bus, "_run_cmd_capture", side_effect=_mock_git_gh_ok(repo)
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "close-wave",
                    "--wave",
                    "wave4",
                    "--manifest",
                    str(manifest),
                    "--repo-root",
                    str(repo),
                    "--ops-dir",
                    str(ops),
                    "--no-retire",
                ],
            ), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(org_bus.main(), 0)

            # Step 3: rotate-shift records L0 telemetry from PCP state.
            l0_art = root / "l0_art"
            _write_json(
                l0_art / "scratch" / ".pcp_state.json",
                {
                    "conversation_id": "cid-l0-w4",
                    "compactions": 1,
                    "steps": 120,
                    "ops_steps": 45,
                    "strategy_steps": 75,
                    "ci_caught": False,
                    "ci_failed": False,
                    "ci_passed": True,
                },
            )
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(fake_app_data)}), mock.patch.object(
                org_bus, "_run_cmd_capture", side_effect=_mock_git_gh_ok(repo)
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "rotate-shift",
                    "--shift-id",
                    "l0_w4_shift1",
                    "--role-level",
                    "L0",
                    "--conversation-id",
                    "cid-l0-w4",
                    "--trigger-reason",
                    "phase_boundary",
                    "--repo-root",
                    str(repo),
                    "--ops-dir",
                    str(ops),
                    "--artifact-dir",
                    str(l0_art),
                    "--no-retire",
                ],
            ), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(org_bus.main(), 0)

            # Step 4: rsi_metrics.build_report reads all telemetry cleanly!
            report = rsi_metrics.build_report(ops)
            overall = report["overall"]
            self.assertGreater(overall["compactions"]["recorded_count"], 0)
            self.assertEqual(overall["ci_catch_rate"]["source"], "explicit")
            self.assertGreater(overall["ci_catch_rate"]["reported_count"], 0)
            self.assertEqual(overall["ops_to_strategy_ratio"]["method"], "explicit_steps")
            self.assertGreater(overall["l0_l1_step_efficiency"]["step_sources"].get("explicit", 0), 0)


class TestCmdWatchChildrenActiveAndOnlyDone(unittest.TestCase):
    """Tests for `cmd_watch` child-conversation activity detection and `--only-done`."""

    def test_children_active_prevents_idle_no_done_until_child_done_or_retired(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            shifts_dir = root / "shifts"
            shifts_dir.mkdir()
            child_deliv = root / "child" / "deliverable.md"
            child_deliv.parent.mkdir()
            child_deliv.write_text("# Child\n", encoding="utf-8")
            child_done_path = child_deliv.parent / "DONE.json"

            # Child shift card names parent `cid-l1` with missing done_sentinel.
            child_card_path = _write_json(
                shifts_dir / "cid-l2-child.json",
                {
                    "conversation_id": "cid-l2-child",
                    "parent_conversation_id": "cid-l1",
                    "slot": "l2_child",
                    "done_sentinel": str(child_done_path),
                },
            )
            parent_manifest = _write_json(
                root / "manifest.json",
                {
                    "conversations": [
                        {
                            "slot": "l1_guard",
                            "conversation_id": "cid-l1",
                            "output_dir": str(root / "l1_out"),
                        }
                    ]
                },
            )

            # While child is active, 4 IDLE polls past 20s must NOT trigger IDLE_NO_DONE.
            buf1 = io.StringIO()
            with mock.patch.object(org_bus, "get_conv_state", return_value="IDLE"), mock.patch.object(
                org_bus, "_has_recent_brain_or_swarm_activity", return_value=False
            ), mock.patch.object(
                org_bus.time, "sleep", return_value=None
            ), mock.patch.object(
                org_bus.time, "monotonic", side_effect=[0.0, 25.0, 30.0, 35.0, 40.0, 100.0]
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "watch",
                    "--manifest",
                    str(parent_manifest),
                    "--shifts-dir",
                    str(shifts_dir),
                    "--interval",
                    "0.01",
                    "--max-wait",
                    "60",
                ],
            ), contextlib.redirect_stdout(buf1):
                rc1 = org_bus.main()
            self.assertEqual(rc1, 2)  # TIMEOUT, NOT 3 (IDLE_NO_DONE)
            self.assertIn("children_active", buf1.getvalue())
            self.assertNotIn("IDLE_NO_DONE", buf1.getvalue())

            # Once child writes valid DONE.json, parent resumes normal IDLE_NO_DONE detection.
            _write_json(
                child_done_path,
                _make_done_payload(slot="l2_child", cid="cid-l2-child", deliverable=child_deliv),
            )
            buf2 = io.StringIO()
            with mock.patch.object(org_bus, "get_conv_state", return_value="IDLE"), mock.patch.object(
                org_bus, "_has_recent_brain_or_swarm_activity", return_value=False
            ), mock.patch.object(
                org_bus.time, "sleep", return_value=None
            ), mock.patch.object(
                org_bus.time, "monotonic", side_effect=[0.0, 25.0, 30.0, 35.0, 40.0]
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "watch",
                    "--manifest",
                    str(parent_manifest),
                    "--shifts-dir",
                    str(shifts_dir),
                    "--interval",
                    "0.01",
                    "--max-wait",
                    "60",
                ],
            ), contextlib.redirect_stdout(buf2):
                rc2 = org_bus.main()
            self.assertEqual(rc2, 3)
            self.assertIn("IDLE_NO_DONE", buf2.getvalue())

            # Also verify a retired child card without DONE.json does NOT block IDLE_NO_DONE.
            child_done_path.unlink()
            _write_json(
                child_card_path,
                {
                    "conversation_id": "cid-l2-child",
                    "parent_conversation_id": "cid-l1",
                    "slot": "l2_child",
                    "done_sentinel": str(child_done_path),
                    "status": "retired",
                },
            )
            buf3 = io.StringIO()
            with mock.patch.object(org_bus, "get_conv_state", return_value="IDLE"), mock.patch.object(
                org_bus, "_has_recent_brain_or_swarm_activity", return_value=False
            ), mock.patch.object(
                org_bus.time, "sleep", return_value=None
            ), mock.patch.object(
                org_bus.time, "monotonic", side_effect=[0.0, 25.0, 30.0, 35.0, 40.0]
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "watch",
                    "--manifest",
                    str(parent_manifest),
                    "--shifts-dir",
                    str(shifts_dir),
                    "--interval",
                    "0.01",
                    "--max-wait",
                    "60",
                ],
            ), contextlib.redirect_stdout(buf3):
                rc3 = org_bus.main()
            self.assertEqual(rc3, 3)
            self.assertIn("IDLE_NO_DONE", buf3.getvalue())

    def test_only_done_suppresses_idle_no_done_until_done_or_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            shifts_dir = root / "shifts"
            shifts_dir.mkdir()
            out_dir = root / "slot_out"
            out_dir.mkdir()
            deliv = out_dir / "deliverable.md"
            deliv.write_text("# Done\n", encoding="utf-8")
            done_path = out_dir / "DONE.json"
            manifest = _write_json(
                root / "manifest.json",
                {
                    "conversations": [
                        {
                            "slot": "l1_wait",
                            "conversation_id": "cid-l1-wait",
                            "done_sentinel": str(done_path),
                        }
                    ]
                },
            )

            # 1. With --only-done and no DONE.json, hits TIMEOUT (2) rather than IDLE_NO_DONE (3).
            buf1 = io.StringIO()
            with mock.patch.object(org_bus, "get_conv_state", return_value="IDLE"), mock.patch.object(
                org_bus, "_has_recent_brain_or_swarm_activity", return_value=False
            ), mock.patch.object(
                org_bus.time, "sleep", return_value=None
            ), mock.patch.object(
                org_bus.time, "monotonic", side_effect=[0.0, 25.0, 30.0, 35.0, 40.0, 100.0]
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "watch",
                    "--manifest",
                    str(manifest),
                    "--shifts-dir",
                    str(shifts_dir),
                    "--only-done",
                    "--interval",
                    "0.01",
                    "--max-wait",
                    "60",
                ],
            ), contextlib.redirect_stdout(buf1):
                rc1 = org_bus.main()
            self.assertEqual(rc1, 2)
            self.assertIn("[TIMEOUT]", buf1.getvalue())
            self.assertNotIn("IDLE_NO_DONE", buf1.getvalue())

            # 2. When DONE.json appears after several idle polls, wakes cleanly with WAKE_ALL_COMPLETE (0).
            polls = {"n": 0}

            def _sleep_and_finish(_: float) -> None:
                polls["n"] += 1
                if polls["n"] == 4:
                    _write_json(
                        done_path,
                        _make_done_payload(slot="l1_wait", cid="cid-l1-wait", deliverable=deliv),
                    )

            buf2 = io.StringIO()
            with mock.patch.object(org_bus, "get_conv_state", return_value="IDLE"), mock.patch.object(
                org_bus, "_has_recent_brain_or_swarm_activity", return_value=False
            ), mock.patch.object(
                org_bus.time, "sleep", side_effect=_sleep_and_finish
            ), mock.patch.object(
                org_bus.time, "monotonic", side_effect=[0.0, 25.0, 30.0, 35.0, 40.0, 45.0]
            ), mock.patch.object(
                sys,
                "argv",
                [
                    "org_bus.py",
                    "watch",
                    "--manifest",
                    str(manifest),
                    "--shifts-dir",
                    str(shifts_dir),
                    "--only-done",
                    "--interval",
                    "0.01",
                    "--max-wait",
                    "120",
                ],
            ), contextlib.redirect_stdout(buf2):
                rc2 = org_bus.main()
            self.assertEqual(rc2, 0)
            self.assertIn("WAKE_ALL_COMPLETE", buf2.getvalue())


if __name__ == "__main__":
    unittest.main()
