"""Focused unit tests for bottom-up tree retirement and --all-completed recursive default (#1298)."""

from __future__ import annotations

import argparse
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_bus
import org_bus_supervisor


class TestRetireAtomic(unittest.TestCase):
    def test_retire_conversation_tree_bottom_up_order(self) -> None:
        """Descendants must be retired before root."""
        call_order: list[str] = []

        def fake_retire_quiet(cid: str, *, archive: bool, prefix: str, call_cs_fn=None):
            call_order.append(cid)
            return {
                "retired": cid,
                "new_title": f"{prefix} {cid}",
                "archived": archive,
            }

        def fake_discover(root_cid: str, **kwargs):
            self.assertEqual(root_cid, "root-cid")
            return ["child-a", "child-b"]

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(org_bus_supervisor, "_retire_conversation_quiet", side_effect=fake_retire_quiet),
                mock.patch.object(org_bus_supervisor, "discover_descendant_cids", side_effect=fake_discover),
                mock.patch.object(org_bus_supervisor, "_stamp_retired_shift_cards", return_value=[]),
            ):
                res = org_bus_supervisor.retire_conversation_tree(
                    "root-cid",
                    archive=True,
                    recursive=True,
                    shifts_dir=tmp,
                    repo_root=tmp,
                )

        self.assertEqual(res["retired"], "root-cid")
        self.assertEqual(len(res["descendants_retired"]), 2)
        self.assertEqual(call_order[-1], "root-cid")
        self.assertEqual(set(call_order[:2]), {"child-a", "child-b"})

    def test_all_completed_defaults_recursive_true(self) -> None:
        """--all-completed without --no-recursive must default recursive=True."""
        args = argparse.Namespace(
            conversation_id="",
            cid="",
            slot="",
            manifest="",
            all_completed=True,
            shifts_dir="",
            repo_root="",
            archive=True,
            recursive=None,
            prefix="[SHIFT-ENDED]",
            dry_run=True,
        )
        cards = {
            "cid-1": {"slot": "s1", "retired": False, "active": True},
        }
        buf = io.StringIO()
        with (
            mock.patch.object(org_bus, "_load_shift_cards_map", return_value=cards),
            mock.patch.object(org_bus, "_is_card_completed", return_value=True),
            redirect_stdout(buf),
        ):
            rc = org_bus.cmd_retire(args)

        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["selected_count"], 1)
        self.assertTrue(payload["lanes"][0]["planned_recursive"])

    def test_all_completed_no_recursive_flag(self) -> None:
        """--all-completed --no-recursive must set recursive=False."""
        args = argparse.Namespace(
            conversation_id="",
            cid="",
            slot="",
            manifest="",
            all_completed=True,
            shifts_dir="",
            repo_root="",
            archive=True,
            recursive=False,
            prefix="[SHIFT-ENDED]",
            dry_run=True,
        )
        cards = {
            "cid-1": {"slot": "s1", "retired": False, "active": True},
        }
        buf = io.StringIO()
        with (
            mock.patch.object(org_bus, "_load_shift_cards_map", return_value=cards),
            mock.patch.object(org_bus, "_is_card_completed", return_value=True),
            redirect_stdout(buf),
        ):
            rc = org_bus.cmd_retire(args)

        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["selected_count"], 1)
        self.assertFalse(payload["lanes"][0]["planned_recursive"])


if __name__ == "__main__":
    unittest.main()
