"""Unit tests for scripts.ops_lease."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import ops_lease  # noqa: E402


class TestOpsLease(unittest.TestCase):
    def test_parse_ttl_valid(self) -> None:
        self.assertEqual(ops_lease.parse_ttl("90s"), 90)
        self.assertEqual(ops_lease.parse_ttl("30m"), 1800)
        self.assertEqual(ops_lease.parse_ttl("1h"), 3600)
        self.assertEqual(ops_lease.parse_ttl("1h30m"), 5400)
        self.assertEqual(ops_lease.parse_ttl("120"), 120)

    def test_parse_ttl_invalid(self) -> None:
        for bad in ("", "0m", "-5m", "abc", "10x"):
            with self.assertRaises(ValueError):
                ops_lease.parse_ttl(bad)

    def test_create_load_and_validate(self) -> None:
        base = datetime(2026, 12, 21, 16, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            created = ops_lease.create_lease(
                role="executor",
                lease_shell=True,
                ttl="30m",
                target_box="box-01",
                owner_cid="cid-123",
                lease_id="test-lease-1",
                repo_root=tmp,
                now=base,
            )
            loaded = ops_lease.load_lease("test-lease-1", tmp)
            self.assertEqual(loaded, created)
            self.assertEqual(loaded["role"], "executor")
            self.assertTrue(loaded["lease_shell"])
            self.assertEqual(loaded["target_box"], "box-01")
            self.assertEqual(loaded["owner_cid"], "cid-123")
            self.assertEqual(loaded["status"], "active")
            self.assertTrue(ops_lease.is_lease_valid(loaded, now=base + timedelta(minutes=29)))
            self.assertFalse(ops_lease.is_lease_valid(loaded, now=base + timedelta(minutes=30)))

    def test_revoke_lease(self) -> None:
        base = datetime(2026, 12, 21, 16, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            ops_lease.create_lease(
                role="executor",
                lease_shell=True,
                ttl="1h",
                lease_id="test-lease-2",
                repo_root=tmp,
                now=base,
            )
            revoked = ops_lease.revoke_lease(
                "test-lease-2",
                tmp,
                reason="task complete",
                now=base + timedelta(minutes=5),
            )
            self.assertEqual(revoked["status"], "revoked")
            self.assertEqual(revoked["revoked_reason"], "task complete")
            self.assertFalse(ops_lease.is_lease_valid(revoked, now=base + timedelta(minutes=10)))


if __name__ == "__main__":
    unittest.main()
