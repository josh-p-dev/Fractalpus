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

    def test_rotate_protects_surviving_adopted_descendants(self) -> None:
        """Adopted descendants rebound to new-l1 must not be retired during rotation."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            handoff_dir = tmp_path / "handoff"
            handoff_dir.mkdir()
            (handoff_dir / "SHIFT_HANDOFF.json").write_text("{}", encoding="utf-8")
            (handoff_dir / "SHIFT_HANDOFF.md").write_text("# Handoff\n", encoding="utf-8")

            shifts_dir = tmp_path / "shifts"
            shifts_dir.mkdir()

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

            retired_order: list[str] = []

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
                call_cs_fn=fake_cs,
            )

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

            adopted_card = json.loads((shifts_dir / "child-adopted.json").read_text(encoding="utf-8"))
            self.assertTrue(adopted_card.get("active", True))
            self.assertFalse(adopted_card.get("retired", False))


if __name__ == "__main__":
    unittest.main()
