"""Focused unit and regression tests for `fractalpus bus rotate` (#1308)."""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_bus
import org_bus_supervisor


class TestBusRotate(unittest.TestCase):
    def test_rotate_invalid_trigger_raises(self) -> None:
        """Invalid trigger values must raise ValueError."""
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                org_bus_supervisor.rotate_conversation(
                    "old-l1",
                    tmp,
                    "invalid_trigger",
                    shifts_dir=tmp,
                    repo_root=tmp,
                    dry_run=True,
                )

    def test_rotate_missing_handoff_dir_returns_error(self) -> None:
        """Missing handoff dir must return exit code 2 with a JSON error."""
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = str(Path(tmp) / "does_not_exist")
            args = argparse.Namespace(
                from_cid="old-l1",
                handoff_dir=missing_dir,
                trigger="yellow",
                new_cid="",
                shifts_dir=tmp,
                repo_root=tmp,
                dry_run=True,
                no_archive=False,
                archive=True,
                prefix="[SHIFT-ENDED]",
            )
            buf = io.StringIO()
            with redirect_stderr(buf):
                rc = org_bus.cmd_rotate(args)

        self.assertEqual(rc, 2)
        payload = json.loads(buf.getvalue())
        self.assertFalse(payload.get("ok", True))
        self.assertIn("error", payload)

    def test_rotate_dry_run_valid_triggers(self) -> None:
        """Dry-run must succeed for yellow, red, and phase_boundary triggers."""
        for trigger in ("yellow", "red", "phase_boundary"):
            with self.subTest(trigger=trigger):
                with tempfile.TemporaryDirectory() as tmp:
                    handoff_dir = Path(tmp) / "handoff"
                    handoff_dir.mkdir()
                    (handoff_dir / "SHIFT_HANDOFF.json").write_text("{}", encoding="utf-8")
                    (handoff_dir / "SHIFT_HANDOFF.md").write_text("# Handoff\n", encoding="utf-8")
                    shifts_dir = Path(tmp) / "shifts"
                    shifts_dir.mkdir()

                    args = argparse.Namespace(
                        from_cid="old-l1",
                        handoff_dir=str(handoff_dir),
                        trigger=trigger,
                        new_cid="new-l1",
                        shifts_dir=str(shifts_dir),
                        repo_root=tmp,
                        dry_run=True,
                        no_archive=False,
                        archive=True,
                        prefix="[SHIFT-ENDED]",
                    )
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = org_bus.cmd_rotate(args)

                    self.assertEqual(rc, 0)
                    payload = json.loads(buf.getvalue())
                    self.assertTrue(payload["ok"])
                    self.assertTrue(payload["dry_run"])
                    self.assertEqual(payload["trigger"], trigger)
                    self.assertTrue(payload["handoff_json_found"])
                    self.assertTrue(payload["handoff_md_found"])
                    self.assertIsInstance(payload["protected_cids"], list)

    def test_cli_parser_accepts_rotate_flags(self) -> None:
        """CLI entrypoint must parse `rotate` flags and return exit code 0 with JSON."""
        with tempfile.TemporaryDirectory() as tmp:
            handoff_dir = Path(tmp) / "handoff"
            handoff_dir.mkdir()
            (handoff_dir / "SHIFT_HANDOFF.json").write_text("{}", encoding="utf-8")
            (handoff_dir / "SHIFT_HANDOFF.md").write_text("# Handoff\n", encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "org_bus.py"),
                    "rotate",
                    "--from-cid",
                    "old-l1",
                    "--handoff-dir",
                    str(handoff_dir),
                    "--trigger",
                    "yellow",
                    "--dry-run",
                ],
                capture_output=True,
                text=True,
                check=False,
            )

        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["trigger"], "yellow")

    def _setup_rotation_fixture(
        self,
        tmp_path: Path,
        *,
        handoff_json: str | None = None,
        handoff_md: str | None = "# Handoff\nDetails\n",
        ack_json: str | None = None,
    ) -> tuple[Path, Path]:
        handoff_dir = tmp_path / "handoff"
        handoff_dir.mkdir(exist_ok=True)
        if handoff_json is not None:
            (handoff_dir / "SHIFT_HANDOFF.json").write_text(handoff_json, encoding="utf-8")
        if handoff_md is not None:
            (handoff_dir / "SHIFT_HANDOFF.md").write_text(handoff_md, encoding="utf-8")
        if ack_json is not None:
            (handoff_dir / "SHIFT_HANDOFF_ACK.json").write_text(ack_json, encoding="utf-8")

        shifts_dir = tmp_path / "shifts"
        shifts_dir.mkdir(exist_ok=True)
        cards = {
            "old-l1": {
                "conversation_id": "old-l1",
                "level": "L1",
                "role": "coord",
                "active": True,
                "retired": False,
            },
            "child-unadopted": {
                "conversation_id": "child-unadopted",
                "level": "L2",
                "role": "worker",
                "parent_conversation_id": "old-l1",
                "active": True,
                "retired": False,
            },
            "child-adopted": {
                "conversation_id": "child-adopted",
                "level": "L2",
                "role": "worker",
                "parent_conversation_id": "new-l1",
                "rebound_from": "old-l1",
                "active": True,
                "retired": False,
            },
            "new-l1": {
                "conversation_id": "new-l1",
                "level": "L1",
                "role": "coord",
                "active": True,
                "retired": False,
            },
        }
        for cid, card in cards.items():
            (shifts_dir / f"{cid}.json").write_text(json.dumps(card), encoding="utf-8")
        return handoff_dir, shifts_dir

    def _make_fake_cs(
        self,
        *,
        retired_order: list[str],
        update_calls: list[str] | None = None,
        fail_cids: set[str] | None = None,
    ) -> Any:
        def fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
            cid = str(payload.get("conversationId") or "")
            if method == "GetConversation":
                return {
                    "conversation": {
                        "conversationId": cid,
                        "annotations": {
                            "title": f"Shift {cid}",
                            "pinned": False,
                            "archived": False,
                            "tags": [],
                        },
                        "state": {},
                        "metadata": {},
                    }
                }
            if method == "UpdateConversation":
                if update_calls is not None:
                    update_calls.append(cid)
                if fail_cids and cid in fail_cids:
                    raise RuntimeError("boom")
                retired_order.append(cid)
                return {"conversationId": cid, "ok": True}
            return {}

        return fake_cs

    def _assert_adopted_intact(self, shifts_dir: Path) -> None:
        adopted_card = json.loads((shifts_dir / "child-adopted.json").read_text(encoding="utf-8"))
        self.assertTrue(adopted_card.get("active", True))
        self.assertFalse(adopted_card.get("retired", False))
        self.assertEqual(adopted_card.get("parent_conversation_id"), "new-l1")

    def _make_rotate_args(
        self,
        handoff_dir: Path,
        shifts_dir: Path,
        tmp_path: Path,
        *,
        new_cid: str = "new-l1",
        dry_run: bool = False,
    ) -> argparse.Namespace:
        return argparse.Namespace(
            from_cid="old-l1",
            handoff_dir=str(handoff_dir),
            trigger="yellow",
            new_cid=new_cid,
            shifts_dir=str(shifts_dir),
            repo_root=str(tmp_path),
            dry_run=dry_run,
            no_archive=False,
            archive=True,
            prefix="[SHIFT-ENDED]",
        )

    def test_rotate_protects_surviving_adopted_descendants(self) -> None:
        """Adopted descendants rebound to new-l1 must not be retired during rotation."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            valid_handoff = json.dumps(
                {"from_cid": "old-l1", "new_cid": "new-l1", "acknowledged": True}
            )
            handoff_dir, shifts_dir = self._setup_rotation_fixture(
                tmp_path,
                handoff_json=valid_handoff,
                handoff_md="# Handoff\n",
            )
            retired_order: list[str] = []
            fake_cs = self._make_fake_cs(retired_order=retired_order)

            res = org_bus_supervisor.rotate_conversation(
                "old-l1",
                str(handoff_dir),
                "yellow",
                new_cid="new-l1",
                shifts_dir=str(shifts_dir),
                repo_root=tmp,
                call_cs_fn=fake_cs,
            )

            self.assertTrue(res["ok"])
            self.assertIn("child-unadopted", retired_order)
            self.assertIn("old-l1", retired_order)
            self.assertLess(
                retired_order.index("child-unadopted"),
                retired_order.index("old-l1"),
                msg=f"Expected bottom-up retire order, got: {retired_order}",
            )
            self.assertNotIn("child-adopted", retired_order)
            self.assertNotIn("new-l1", retired_order)

            protected = set(res.get("protected_cids") or [])
            self.assertIn("child-adopted", protected)
            self.assertIn("new-l1", protected)

            self._assert_adopted_intact(shifts_dir)

    def test_rotate_blocks_missing_empty_or_invalid_handoff_json(self) -> None:
        """Missing, empty ({}), or invalid JSON SHIFT_HANDOFF.json must block retirement."""
        cases = (
            ("missing", None),
            ("empty_obj", "{}"),
            ("invalid_json", "{not valid json"),
        )
        for label, content in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    ack = json.dumps(
                        {"from_cid": "old-l1", "successor_cid": "new-l1", "acknowledged": True}
                    )
                    handoff_dir, shifts_dir = self._setup_rotation_fixture(
                        tmp_path,
                        handoff_json=content,
                        handoff_md="# Handoff\n",
                        ack_json=ack,
                    )
                    update_calls: list[str] = []
                    fake_cs = self._make_fake_cs(retired_order=[], update_calls=update_calls)

                    with self.assertRaises(ValueError):
                        org_bus_supervisor.rotate_conversation(
                            "old-l1",
                            str(handoff_dir),
                            "yellow",
                            new_cid="new-l1",
                            shifts_dir=str(shifts_dir),
                            repo_root=tmp,
                            call_cs_fn=fake_cs,
                        )
                    self.assertEqual(update_calls, [])
                    self._assert_adopted_intact(shifts_dir)

                    args = self._make_rotate_args(handoff_dir, shifts_dir, tmp_path)
                    err_buf = io.StringIO()
                    with redirect_stderr(err_buf):
                        rc = org_bus.cmd_rotate(args)
                    self.assertEqual(rc, 2)
                    self.assertFalse(json.loads(err_buf.getvalue()).get("ok", True))

    def test_rotate_blocks_missing_or_whitespace_handoff_md(self) -> None:
        """Missing or whitespace-only SHIFT_HANDOFF.md must block retirement."""
        cases = (
            ("missing", None),
            ("whitespace", "   \n\t\n  "),
        )
        for label, content in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    valid_handoff = json.dumps(
                        {"from_cid": "old-l1", "new_cid": "new-l1", "acknowledged": True}
                    )
                    handoff_dir, shifts_dir = self._setup_rotation_fixture(
                        tmp_path,
                        handoff_json=valid_handoff,
                        handoff_md=content,
                    )
                    update_calls: list[str] = []
                    fake_cs = self._make_fake_cs(retired_order=[], update_calls=update_calls)

                    with self.assertRaises(ValueError):
                        org_bus_supervisor.rotate_conversation(
                            "old-l1",
                            str(handoff_dir),
                            "yellow",
                            new_cid="new-l1",
                            shifts_dir=str(shifts_dir),
                            repo_root=tmp,
                            call_cs_fn=fake_cs,
                        )
                    self.assertEqual(update_calls, [])
                    self._assert_adopted_intact(shifts_dir)

                    args = self._make_rotate_args(handoff_dir, shifts_dir, tmp_path)
                    err_buf = io.StringIO()
                    with redirect_stderr(err_buf):
                        rc = org_bus.cmd_rotate(args)
                    self.assertEqual(rc, 2)
                    self.assertFalse(json.loads(err_buf.getvalue()).get("ok", True))

    def test_rotate_blocks_missing_or_mismatched_ack(self) -> None:
        """Missing or mismatched SHIFT_HANDOFF_ACK.json must block retirement."""
        base_handoff = json.dumps({"from_cid": "old-l1", "new_cid": "new-l1"})
        cases = (
            ("missing_ack", None),
            (
                "wrong_successor_cid",
                json.dumps({"from_cid": "old-l1", "successor_cid": "other-l1", "acknowledged": True}),
            ),
            (
                "wrong_from_cid",
                json.dumps({"from_cid": "other-old", "successor_cid": "new-l1", "acknowledged": True}),
            ),
            (
                "missing_acknowledged",
                json.dumps({"from_cid": "old-l1", "successor_cid": "new-l1"}),
            ),
        )
        for label, ack_content in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    handoff_dir, shifts_dir = self._setup_rotation_fixture(
                        tmp_path,
                        handoff_json=base_handoff,
                        handoff_md="# Handoff\n",
                        ack_json=ack_content,
                    )
                    update_calls: list[str] = []
                    fake_cs = self._make_fake_cs(retired_order=[], update_calls=update_calls)

                    with self.assertRaises(ValueError):
                        org_bus_supervisor.rotate_conversation(
                            "old-l1",
                            str(handoff_dir),
                            "yellow",
                            new_cid="new-l1",
                            shifts_dir=str(shifts_dir),
                            repo_root=tmp,
                            call_cs_fn=fake_cs,
                        )
                    self.assertEqual(update_calls, [])
                    self._assert_adopted_intact(shifts_dir)

                    args = self._make_rotate_args(handoff_dir, shifts_dir, tmp_path)
                    err_buf = io.StringIO()
                    with redirect_stderr(err_buf):
                        rc = org_bus.cmd_rotate(args)
                    self.assertEqual(rc, 2)
                    self.assertFalse(json.loads(err_buf.getvalue()).get("ok", True))

    def test_rotate_descendant_retire_error_returns_failure_and_exit_1(self) -> None:
        """Simulated descendant UpdateConversation failure must return ok=False and exit code 1."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            valid_handoff = json.dumps(
                {"from_cid": "old-l1", "new_cid": "new-l1", "acknowledged": True}
            )
            handoff_dir, shifts_dir = self._setup_rotation_fixture(
                tmp_path,
                handoff_json=valid_handoff,
                handoff_md="# Handoff\n",
            )
            retired_order: list[str] = []
            fake_cs = self._make_fake_cs(
                retired_order=retired_order,
                fail_cids={"child-unadopted"},
            )

            res = org_bus_supervisor.rotate_conversation(
                "old-l1",
                str(handoff_dir),
                "yellow",
                new_cid="new-l1",
                shifts_dir=str(shifts_dir),
                repo_root=tmp,
                call_cs_fn=fake_cs,
            )

            self.assertFalse(res["ok"])
            self.assertEqual(res.get("error"), "descendant_retire_failed")
            self.assertTrue(res.get("descendant_errors"))
            self.assertNotIn("old-l1", retired_order)
            self.assertTrue(res.get("retire_result", {}).get("root_aborted"))
            self._assert_adopted_intact(shifts_dir)

            orig_call_cs = org_bus.call_cs
            try:
                org_bus.call_cs = fake_cs
                args = self._make_rotate_args(handoff_dir, shifts_dir, tmp_path)
                out_buf = io.StringIO()
                with redirect_stdout(out_buf):
                    rc = org_bus.cmd_rotate(args)
            finally:
                org_bus.call_cs = orig_call_cs

            self.assertEqual(rc, 1)
            payload = json.loads(out_buf.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload.get("error"), "descendant_retire_failed")
            self.assertTrue(payload.get("descendant_errors"))
            self._assert_adopted_intact(shifts_dir)

    def test_rotate_recovery_after_missing_handoff(self) -> None:
        """Missing/empty handoff fails with no retire; writing handoff allows retry to succeed."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            handoff_dir, shifts_dir = self._setup_rotation_fixture(
                tmp_path,
                handoff_json="{}",
                handoff_md="# Handoff\n",
            )
            update_calls: list[str] = []
            retired_order: list[str] = []
            fake_cs = self._make_fake_cs(retired_order=retired_order, update_calls=update_calls)

            with self.assertRaises(ValueError):
                org_bus_supervisor.rotate_conversation(
                    "old-l1",
                    str(handoff_dir),
                    "yellow",
                    new_cid="new-l1",
                    shifts_dir=str(shifts_dir),
                    repo_root=tmp,
                    call_cs_fn=fake_cs,
                )
            self.assertEqual(update_calls, [])
            self._assert_adopted_intact(shifts_dir)

            (handoff_dir / "SHIFT_HANDOFF.json").write_text(
                json.dumps({"from_cid": "old-l1", "new_cid": "new-l1", "acknowledged": True}),
                encoding="utf-8",
            )
            res = org_bus_supervisor.rotate_conversation(
                "old-l1",
                str(handoff_dir),
                "yellow",
                new_cid="new-l1",
                shifts_dir=str(shifts_dir),
                repo_root=tmp,
                call_cs_fn=fake_cs,
            )
            self.assertTrue(res["ok"])
            self.assertIn("child-unadopted", retired_order)
            self.assertIn("old-l1", retired_order)
            self.assertNotIn("child-adopted", retired_order)
            self._assert_adopted_intact(shifts_dir)

    def test_rotate_recovery_after_missing_ack(self) -> None:
        """Missing ACK fails with no retire; writing SHIFT_HANDOFF_ACK.json allows retry to succeed."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            handoff_dir, shifts_dir = self._setup_rotation_fixture(
                tmp_path,
                handoff_json=json.dumps({"from_cid": "old-l1", "new_cid": "new-l1"}),
                handoff_md="# Handoff\n",
                ack_json=None,
            )
            update_calls: list[str] = []
            retired_order: list[str] = []
            fake_cs = self._make_fake_cs(retired_order=retired_order, update_calls=update_calls)

            with self.assertRaises(ValueError):
                org_bus_supervisor.rotate_conversation(
                    "old-l1",
                    str(handoff_dir),
                    "yellow",
                    new_cid="new-l1",
                    shifts_dir=str(shifts_dir),
                    repo_root=tmp,
                    call_cs_fn=fake_cs,
                )
            self.assertEqual(update_calls, [])
            self._assert_adopted_intact(shifts_dir)

            (handoff_dir / "SHIFT_HANDOFF_ACK.json").write_text(
                json.dumps({"from_cid": "old-l1", "successor_cid": "new-l1", "acknowledged": True}),
                encoding="utf-8",
            )
            res = org_bus_supervisor.rotate_conversation(
                "old-l1",
                str(handoff_dir),
                "yellow",
                new_cid="new-l1",
                shifts_dir=str(shifts_dir),
                repo_root=tmp,
                call_cs_fn=fake_cs,
            )
            self.assertTrue(res["ok"])
            self.assertIn("child-unadopted", retired_order)
            self.assertIn("old-l1", retired_order)
            self.assertNotIn("child-adopted", retired_order)
            self._assert_adopted_intact(shifts_dir)

    def test_rotate_recovery_after_descendant_error(self) -> None:
        """Descendant retire error returns ok=False; retrying after fault clears succeeds."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            handoff_dir, shifts_dir = self._setup_rotation_fixture(
                tmp_path,
                handoff_json=json.dumps(
                    {"from_cid": "old-l1", "new_cid": "new-l1", "acknowledged": True}
                ),
                handoff_md="# Handoff\n",
            )
            retired_order_1: list[str] = []
            failing_cs = self._make_fake_cs(
                retired_order=retired_order_1,
                fail_cids={"child-unadopted"},
            )
            res_fail = org_bus_supervisor.rotate_conversation(
                "old-l1",
                str(handoff_dir),
                "yellow",
                new_cid="new-l1",
                shifts_dir=str(shifts_dir),
                repo_root=tmp,
                call_cs_fn=failing_cs,
            )
            self.assertFalse(res_fail["ok"])
            self.assertTrue(res_fail.get("descendant_errors"))
            self._assert_adopted_intact(shifts_dir)

            retired_order_2: list[str] = []
            healthy_cs = self._make_fake_cs(retired_order=retired_order_2)
            res_ok = org_bus_supervisor.rotate_conversation(
                "old-l1",
                str(handoff_dir),
                "yellow",
                new_cid="new-l1",
                shifts_dir=str(shifts_dir),
                repo_root=tmp,
                call_cs_fn=healthy_cs,
            )
            self.assertTrue(res_ok["ok"])
            self.assertNotIn("child-adopted", retired_order_2)
            self._assert_adopted_intact(shifts_dir)

    def test_rotate_blocks_anonymous_and_self_successor_ack(self) -> None:
        """Anonymous ACK or self-successor (new_cid == from_cid) must be blocked."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            handoff_dir, shifts_dir = self._setup_rotation_fixture(
                tmp_path,
                handoff_json=json.dumps({"from_cid": "old-l1", "new_cid": "new-l1"}),
                handoff_md="# Handoff\n",
                ack_json=json.dumps({"acknowledged": True}),
            )
            update_calls: list[str] = []
            fake_cs = self._make_fake_cs(retired_order=[], update_calls=update_calls)
            with self.assertRaises(ValueError):
                org_bus_supervisor.rotate_conversation(
                    "old-l1",
                    str(handoff_dir),
                    "yellow",
                    new_cid="new-l1",
                    shifts_dir=str(shifts_dir),
                    repo_root=tmp,
                    call_cs_fn=fake_cs,
                )
            self.assertEqual(update_calls, [])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            handoff_dir, shifts_dir = self._setup_rotation_fixture(
                tmp_path,
                handoff_json=json.dumps({"from_cid": "old-l1", "new_cid": "old-l1"}),
                handoff_md="# Handoff\n",
                ack_json=json.dumps(
                    {"from_cid": "old-l1", "successor_cid": "old-l1", "acknowledged": True}
                ),
            )
            update_calls = []
            fake_cs = self._make_fake_cs(retired_order=[], update_calls=update_calls)
            with self.assertRaises(ValueError):
                org_bus_supervisor.rotate_conversation(
                    "old-l1",
                    str(handoff_dir),
                    "yellow",
                    new_cid="old-l1",
                    shifts_dir=str(shifts_dir),
                    repo_root=tmp,
                    call_cs_fn=fake_cs,
                )
            self.assertEqual(update_calls, [])

    def test_rotate_blocks_mismatched_or_rejected_callback_ack(self) -> None:
        """Mismatched callback dict or explicit callback rejection must not fall back to file ACK."""
        cases = (
            ("wrong_from", {"from_cid": "other-old", "successor_cid": "new-l1", "acknowledged": True}),
            ("wrong_successor", {"from_cid": "old-l1", "successor_cid": "other-new", "acknowledged": True}),
            ("explicit_false", False),
            ("explicit_dict_false", {"from_cid": "old-l1", "successor_cid": "new-l1", "acknowledged": False}),
        )
        for label, cb_result in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    handoff_dir, shifts_dir = self._setup_rotation_fixture(
                        tmp_path,
                        handoff_json=json.dumps(
                            {"from_cid": "old-l1", "new_cid": "new-l1", "acknowledged": True}
                        ),
                        handoff_md="# Handoff\n",
                        ack_json=json.dumps(
                            {"from_cid": "old-l1", "successor_cid": "new-l1", "acknowledged": True}
                        ),
                    )
                    update_calls: list[str] = []
                    fake_cs = self._make_fake_cs(retired_order=[], update_calls=update_calls)
                    with self.assertRaises(ValueError):
                        org_bus_supervisor.rotate_conversation(
                            "old-l1",
                            str(handoff_dir),
                            "yellow",
                            new_cid="new-l1",
                            shifts_dir=str(shifts_dir),
                            repo_root=tmp,
                            call_cs_fn=fake_cs,
                            ack_fn=lambda *_a, _r=cb_result, **_kw: _r,
                        )
                    self.assertEqual(update_calls, [])

    def test_rotate_blocks_stale_generation_or_handoff_id(self) -> None:
        """Mismatched generation or handoff_id between handoff and ACK must be blocked."""
        cases = (
            (
                "generation_mismatch",
                {"from_cid": "old-l1", "new_cid": "new-l1", "generation": 2},
                {"from_cid": "old-l1", "successor_cid": "new-l1", "acknowledged": True, "generation": 1},
            ),
            (
                "handoff_id_mismatch",
                {"from_cid": "old-l1", "new_cid": "new-l1", "handoff_id": "h-2"},
                {"from_cid": "old-l1", "successor_cid": "new-l1", "acknowledged": True, "handoff_id": "h-1"},
            ),
        )
        for label, handoff_obj, ack_obj in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    handoff_dir, shifts_dir = self._setup_rotation_fixture(
                        tmp_path,
                        handoff_json=json.dumps(handoff_obj),
                        handoff_md="# Handoff\n",
                        ack_json=json.dumps(ack_obj),
                    )
                    update_calls: list[str] = []
                    fake_cs = self._make_fake_cs(retired_order=[], update_calls=update_calls)
                    with self.assertRaises(ValueError):
                        org_bus_supervisor.rotate_conversation(
                            "old-l1",
                            str(handoff_dir),
                            "yellow",
                            new_cid="new-l1",
                            shifts_dir=str(shifts_dir),
                            repo_root=tmp,
                            call_cs_fn=fake_cs,
                        )
                    self.assertEqual(update_calls, [])

    def test_rotate_backend_route_not_found_is_real_error(self) -> None:
        """RuntimeError('backend route not found') must not be swallowed as 404."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            handoff_dir, shifts_dir = self._setup_rotation_fixture(
                tmp_path,
                handoff_json=json.dumps(
                    {"from_cid": "old-l1", "new_cid": "new-l1", "acknowledged": True}
                ),
                handoff_md="# Handoff\n",
            )
            retired_order: list[str] = []

            def route_err_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
                cid = str(payload.get("conversationId") or "")
                if method == "GetConversation":
                    return {
                        "conversation": {
                            "conversationId": cid,
                            "annotations": {"title": f"Shift {cid}", "pinned": False, "archived": False, "tags": []},
                            "state": {},
                            "metadata": {},
                        }
                    }
                if method == "UpdateConversation":
                    if cid == "child-unadopted":
                        raise RuntimeError("backend route not found")
                    retired_order.append(cid)
                    return {"conversationId": cid, "ok": True}
                return {}

            res = org_bus_supervisor.rotate_conversation(
                "old-l1",
                str(handoff_dir),
                "yellow",
                new_cid="new-l1",
                shifts_dir=str(shifts_dir),
                repo_root=tmp,
                call_cs_fn=route_err_cs,
            )
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("descendant_errors"))
            self.assertNotIn("old-l1", retired_order)

            orig_call_cs = org_bus.call_cs
            try:
                org_bus.call_cs = route_err_cs
                args = self._make_rotate_args(handoff_dir, shifts_dir, tmp_path)
                out_buf = io.StringIO()
                with redirect_stdout(out_buf):
                    rc = org_bus.cmd_rotate(args)
            finally:
                org_bus.call_cs = orig_call_cs
            self.assertEqual(rc, 1)
            payload = json.loads(out_buf.getvalue())
            self.assertFalse(payload["ok"])
            self.assertTrue(payload.get("descendant_errors"))

    def test_rotate_adoption_toctou_recheck_skips_newly_adopted_child(self) -> None:
        """If child-unadopted is adopted during GetConversation, UpdateConversation must skip it."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            handoff_dir, shifts_dir = self._setup_rotation_fixture(
                tmp_path,
                handoff_json=json.dumps(
                    {"from_cid": "old-l1", "new_cid": "new-l1", "acknowledged": True}
                ),
                handoff_md="# Handoff\n",
            )
            update_calls: list[str] = []
            retired_order: list[str] = []

            def toctou_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
                cid = str(payload.get("conversationId") or "")
                if method == "GetConversation":
                    if cid == "child-unadopted":
                        card_path = shifts_dir / "child-unadopted.json"
                        card = json.loads(card_path.read_text(encoding="utf-8"))
                        card.update(
                            {
                                "parent_conversation_id": "new-l1",
                                "rebound_from": "old-l1",
                                "adopted": True,
                            }
                        )
                        card_path.write_text(json.dumps(card), encoding="utf-8")
                    return {
                        "conversation": {
                            "conversationId": cid,
                            "annotations": {"title": f"Shift {cid}", "pinned": False, "archived": False, "tags": []},
                            "state": {},
                            "metadata": {},
                        }
                    }
                if method == "UpdateConversation":
                    update_calls.append(cid)
                    retired_order.append(cid)
                    return {"conversationId": cid, "ok": True}
                return {}

            res = org_bus_supervisor.rotate_conversation(
                "old-l1",
                str(handoff_dir),
                "yellow",
                new_cid="new-l1",
                shifts_dir=str(shifts_dir),
                repo_root=tmp,
                call_cs_fn=toctou_cs,
            )
            self.assertTrue(res["ok"])
            self.assertNotIn("child-unadopted", update_calls)
            child_card = json.loads((shifts_dir / "child-unadopted.json").read_text(encoding="utf-8"))
            self.assertTrue(child_card.get("active", True))
            self.assertFalse(child_card.get("retired", False))

    def test_rotate_persistent_fake_interruption_and_card_stamp_recovery(self) -> None:
        """One persistent fake preserves old-l1 on descendant fail and recovers from card stamp fail."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            handoff_dir, shifts_dir = self._setup_rotation_fixture(
                tmp_path,
                handoff_json=json.dumps(
                    {"from_cid": "old-l1", "new_cid": "new-l1", "acknowledged": True}
                ),
                handoff_md="# Handoff\n",
            )
            retired_order: list[str] = []
            fault_state = {"fail_child": True, "fail_stamp_once": True}

            def persistent_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
                cid = str(payload.get("conversationId") or "")
                if method == "GetConversation":
                    return {
                        "conversation": {
                            "conversationId": cid,
                            "annotations": {"title": f"Shift {cid}", "pinned": False, "archived": False, "tags": []},
                            "state": {},
                            "metadata": {},
                        }
                    }
                if method == "UpdateConversation":
                    if fault_state["fail_child"] and cid == "child-unadopted":
                        raise RuntimeError("transient descendant failure")
                    retired_order.append(cid)
                    return {"conversationId": cid, "ok": True}
                return {}

            res_1 = org_bus_supervisor.rotate_conversation(
                "old-l1",
                str(handoff_dir),
                "yellow",
                new_cid="new-l1",
                shifts_dir=str(shifts_dir),
                repo_root=tmp,
                call_cs_fn=persistent_cs,
            )
            self.assertFalse(res_1["ok"])
            self.assertNotIn("old-l1", retired_order)

            fault_state["fail_child"] = False
            orig_atomic = org_bus_supervisor._atomic_write_json

            def flaky_atomic_write(path: Path, data: Any) -> None:
                if fault_state["fail_stamp_once"] and Path(path).name == "old-l1.json":
                    fault_state["fail_stamp_once"] = False
                    raise OSError("disk hiccup on root card")
                orig_atomic(path, data)

            with self.assertRaises(OSError):
                org_bus_supervisor.rotate_conversation(
                    "old-l1",
                    str(handoff_dir),
                    "yellow",
                    new_cid="new-l1",
                    shifts_dir=str(shifts_dir),
                    repo_root=tmp,
                    call_cs_fn=persistent_cs,
                    atomic_write_json_fn=flaky_atomic_write,
                )

            res_2 = org_bus_supervisor.rotate_conversation(
                "old-l1",
                str(handoff_dir),
                "yellow",
                new_cid="new-l1",
                shifts_dir=str(shifts_dir),
                repo_root=tmp,
                call_cs_fn=persistent_cs,
            )
            self.assertTrue(res_2["ok"])
            self.assertIn("old-l1", retired_order)
            self._assert_adopted_intact(shifts_dir)

    def test_rotate_adopted_child_completes_successor_task(self) -> None:
        """After rotation, child-adopted stays active under new-l1 and can complete work."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            handoff_dir, shifts_dir = self._setup_rotation_fixture(
                tmp_path,
                handoff_json=json.dumps(
                    {"from_cid": "old-l1", "new_cid": "new-l1", "acknowledged": True}
                ),
                handoff_md="# Handoff\n",
            )
            retired_order: list[str] = []
            fake_cs = self._make_fake_cs(retired_order=retired_order)

            res = org_bus_supervisor.rotate_conversation(
                "old-l1",
                str(handoff_dir),
                "yellow",
                new_cid="new-l1",
                shifts_dir=str(shifts_dir),
                repo_root=tmp,
                call_cs_fn=fake_cs,
            )
            self.assertTrue(res["ok"])
            self._assert_adopted_intact(shifts_dir)

            adopted_path = shifts_dir / "child-adopted.json"
            adopted_card = json.loads(adopted_path.read_text(encoding="utf-8"))
            adopted_card["task_status"] = "completed"
            adopted_card["completed_by"] = "child-adopted"
            adopted_path.write_text(json.dumps(adopted_card), encoding="utf-8")

            updated = json.loads(adopted_path.read_text(encoding="utf-8"))
            self.assertTrue(updated["active"])
            self.assertFalse(updated["retired"])
            self.assertEqual(updated["parent_conversation_id"], "new-l1")
            self.assertEqual(updated["task_status"], "completed")
            self.assertEqual(updated["completed_by"], "child-adopted")


if __name__ == "__main__":
    unittest.main()
