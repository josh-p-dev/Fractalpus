"""Unit tests for scripts.rolling_ledger."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.rolling_ledger import (
    DEFAULT_BUDGET_TOKENS,
    VALID_TYPES,
    RollingLedger,
    estimate_tokens,
    main,
)


class TestRollingLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ledger_path = self.root / ".ops" / "rolling_ledger.jsonl"
        self.graveyard_path = self.root / ".ops" / "rolling_ledger_graveyard.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_append_all_valid_types_and_reject_invalid(self) -> None:
        ledger = RollingLedger(self.ledger_path, self.graveyard_path)
        self.assertEqual(DEFAULT_BUDGET_TOKENS, 20_000)
        self.assertEqual(
            VALID_TYPES, ("decision", "receipt", "dead_end", "open_thread")
        )

        for entry_type in VALID_TYPES:
            entry = ledger.append(
                entry_type,
                f"Sample {entry_type} entry",
                refs=["PR#211"],
                tags=["wave10"],
            )
            self.assertEqual(entry["type"], entry_type)
            self.assertIn("id", entry)
            self.assertGreater(entry["tokens"], 0)

        # dead_end should have been auto-evicted to graveyard.
        active = ledger.load_active()
        graveyard = ledger.load_graveyard()
        self.assertEqual({e["type"] for e in active}, {"decision", "receipt", "open_thread"})
        self.assertEqual(len(graveyard), 1)
        self.assertEqual(graveyard[0]["type"], "dead_end")
        self.assertEqual(graveyard[0]["evicted_reason"], "dead_end")

        with self.assertRaises(ValueError):
            ledger.append("invalid_type", "Should fail")

    def test_explicit_compact_evicts_dead_end(self) -> None:
        ledger = RollingLedger(self.ledger_path, self.graveyard_path)
        ledger.append("decision", "Keep this decision", auto_compact=False)
        ledger.append("dead_end", "Drop this failed experiment", auto_compact=False)

        self.assertEqual(len(ledger.load_active()), 2)
        stats = ledger.compact()
        self.assertEqual(stats["kept"], 1)
        self.assertEqual(stats["evicted"], 1)
        self.assertEqual(len(ledger.load_active()), 1)
        self.assertEqual(len(ledger.load_graveyard()), 1)
        self.assertEqual(ledger.load_graveyard()[0]["evicted_reason"], "dead_end")

    def test_budget_overflow_evicts_oldest_non_pinned_first(self) -> None:
        ledger = RollingLedger(self.ledger_path, self.graveyard_path, budget_tokens=60)
        ledger.append("decision", "Pinned architecture contract " * 2, pinned=True)
        ledger.append("receipt", "Old receipt payload " * 6)
        ledger.append("receipt", "New receipt payload " * 6)

        active = ledger.load_active()
        graveyard = ledger.load_graveyard()
        self.assertTrue(any(e.get("pinned") for e in active))
        self.assertTrue(any("Old receipt payload" in e["content"] for e in graveyard))
        overflow = [e for e in graveyard if e.get("evicted_reason") == "budget_overflow"]
        self.assertGreaterEqual(len(overflow), 1)

        win = ledger.window(budget_tokens=60)
        self.assertTrue(all(e["type"] != "dead_end" for e in win))

    def test_search_graveyard_by_query_and_type(self) -> None:
        ledger = RollingLedger(self.ledger_path, self.graveyard_path)
        ledger.append(
            "dead_end",
            "Tried Legacy Adapter without spool",
            refs=["#206"],
            tags=["obsolete"],
        )
        ledger.append(
            "receipt",
            "A" * 400,
            refs=["commit:abc123"],
            tags=["big"],
            auto_compact=False,
        )
        ledger.compact(budget_tokens=40)

        hits_content = ledger.search_graveyard(query="legacy adapter")
        self.assertEqual(len(hits_content), 1)
        self.assertEqual(hits_content[0]["type"], "dead_end")

        hits_ref = ledger.search_graveyard(query="abc123", entry_type="receipt")
        self.assertEqual(len(hits_ref), 1)

        hits_tag = ledger.search_graveyard(query="OBSOLETE")
        self.assertEqual(len(hits_tag), 1)

        self.assertEqual(ledger.search_graveyard(query="nonexistent"), [])

    def test_render_excludes_dead_ends_and_includes_summary(self) -> None:
        ledger = RollingLedger(self.ledger_path, self.graveyard_path)
        ledger.append("decision", "Use pure stdlib", tags=["design"], pinned=True)
        ledger.append("open_thread", "Wire hook integration", refs=["#212"])
        ledger.append("receipt", "Tests passed", refs=["rc:0"])
        ledger.append("dead_end", "Secret dead end text should not appear")

        rendered = ledger.render(title="Wave 10 Handoff")
        self.assertIn("# Wave 10 Handoff", rendered)
        self.assertIn("Hot window: 3 entries", rendered)
        self.assertIn("Use pure stdlib", rendered)
        self.assertIn("Wire hook integration", rendered)
        self.assertIn("Tests passed", rendered)
        self.assertNotIn("Secret dead end text", rendered)

    def test_persistence_across_reloads(self) -> None:
        first = RollingLedger(self.ledger_path)
        first.append("decision", "Persist across reload")
        first.append("dead_end", "Archived across reload")

        reloaded = RollingLedger(self.ledger_path)
        self.assertEqual(len(reloaded.load_active()), 1)
        self.assertEqual(reloaded.load_active()[0]["content"], "Persist across reload")
        self.assertEqual(len(reloaded.load_graveyard()), 1)
        self.assertEqual(reloaded.load_graveyard()[0]["content"], "Archived across reload")

    def test_estimate_tokens(self) -> None:
        self.assertEqual(estimate_tokens(""), 0)
        self.assertEqual(estimate_tokens("hi"), 1)
        self.assertEqual(estimate_tokens("a" * 40), 10)

    def test_cli_smoke(self) -> None:
        common = [
            "--ledger",
            str(self.ledger_path),
            "--graveyard",
            str(self.graveyard_path),
        ]

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(common + ["append", "--type", "decision", "--content", "CLI decision"])
        self.assertEqual(rc, 0)
        appended = json.loads(buf.getvalue())
        self.assertEqual(appended["type"], "decision")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(common + ["append", "--type", "dead_end", "--content", "CLI dead end"])
        self.assertEqual(rc, 0)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(common + ["window", "--json"])
        self.assertEqual(rc, 0)
        win = json.loads(buf.getvalue())
        self.assertEqual(len(win), 1)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(common + ["search", "--query", "cli dead", "--json"])
        self.assertEqual(rc, 0)
        grave = json.loads(buf.getvalue())
        self.assertEqual(len(grave), 1)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(common + ["render", "--title", "CLI Render"])
        self.assertEqual(rc, 0)
        rendered = buf.getvalue()
        self.assertIn("# CLI Render", rendered)
        self.assertNotIn("CLI dead end", rendered)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(common + ["compact"])
        self.assertEqual(rc, 0)
        stats = json.loads(buf.getvalue())
        self.assertEqual(stats["kept"], 1)

    def test_summary_and_format_summary(self) -> None:
        ledger = RollingLedger(self.ledger_path, self.graveyard_path, budget_tokens=1000)
        ledger.append("decision", "Keep contract pinned", pinned=True)
        ledger.append("open_thread", "Follow up on CLI summary")
        ledger.append("receipt", "Pytest rc=0")
        ledger.append("dead_end", "Old failed path")

        stats = ledger.summary()
        self.assertEqual(stats["active_count"], 3)
        self.assertEqual(stats["budget_tokens"], 1000)
        self.assertEqual(stats["pinned_count"], 1)
        self.assertEqual(stats["graveyard_count"], 1)
        self.assertEqual(
            stats["by_type"],
            {"decision": 1, "open_thread": 1, "receipt": 1},
        )
        self.assertGreater(stats["active_tokens"], 0)

        line = ledger.format_summary()
        expected = (
            f"active=3 tokens={stats['active_tokens']}/1000 pinned=1 "
            "graveyard=1 decision=1 open_thread=1 receipt=1"
        )
        self.assertEqual(line, expected)

    def test_cli_summary_flags_and_default_preservation(self) -> None:
        common = [
            "--ledger",
            str(self.ledger_path),
            "--graveyard",
            str(self.graveyard_path),
            "--budget",
            "500",
        ]
        ledger = RollingLedger(self.ledger_path, self.graveyard_path, budget_tokens=500)
        ledger.append("decision", "Pinned decision", pinned=True)
        ledger.append("receipt", "Receipt line")
        ledger.append("dead_end", "Evicted dead end")

        # window --summary (plain text compact line)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(common + ["window", "--summary"])
        self.assertEqual(rc, 0)
        out = buf.getvalue().strip()
        self.assertTrue(out.startswith("active=2 tokens="))
        self.assertIn("pinned=1 graveyard=1 decision=1 open_thread=0 receipt=1", out)
        self.assertNotIn("\n", out)

        # window --summary --json
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(common + ["window", "--summary", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["active_count"], 2)
        self.assertEqual(data["budget_tokens"], 500)
        self.assertEqual(data["pinned_count"], 1)
        self.assertEqual(data["graveyard_count"], 1)
        self.assertEqual(data["by_type"], {"decision": 1, "open_thread": 0, "receipt": 1})

        # render --summary (plain text compact line)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(common + ["render", "--summary"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), out)

        # Default behavior preserved when --summary is omitted
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(common + ["window"])
        self.assertEqual(rc, 0)
        default_win = buf.getvalue()
        self.assertIn("[decision]", default_win)
        self.assertIn("Pinned decision", default_win)
        self.assertIn("[receipt]", default_win)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(common + ["render", "--title", "Default Render"])
        self.assertEqual(rc, 0)
        default_render = buf.getvalue()
        self.assertIn("# Default Render", default_render)
        self.assertIn("Hot window: 2 entries", default_render)


if __name__ == "__main__":
    unittest.main()
