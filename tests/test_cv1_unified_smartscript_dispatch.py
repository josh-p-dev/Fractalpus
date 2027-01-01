"""Behavioral tests for UnifiedSmartScriptDispatcher & dormancy reachability audit (#8427)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fractalpus.smartscripts.fleet_ops import (
    audit_fleet_pack_reachability,
    dispatch_smartscript,
)
from fractalpus.smartscripts.unified_dispatcher import (
    ERROR_MISSING_REQUIRED_INPUT,
    ERROR_PACK_BROKEN,
    ERROR_PACK_NOT_FOUND_OR_CYCLE,
    ERROR_PACK_QUARANTINED,
    PackDescriptor,
    UnifiedSmartScriptDispatcher,
)


class TestUnifiedSmartScriptDispatch(unittest.TestCase):
    """Pure-stdlib behavioral invariants for CV-1 #8427."""

    def test_routes_all_three_formats_with_canonical_skill_id(self) -> None:
        calls: list[tuple[str, str, bool]] = []

        def compiled_runner(skill_id: str, inputs: dict, dry_run: bool) -> dict:
            calls.append(("compiled_skill", skill_id, dry_run))
            return {"ok": True, "skill_id": "unknown", "echo": inputs}

        def declarative_runner(desc: PackDescriptor, inputs: dict, dry_run: bool) -> dict:
            calls.append(("declarative_v2", desc.pack_id, dry_run))
            return {"ok": True, "skill_id": "", "echo": inputs}

        def ops_runner(skill_id: str, inputs: dict, dry_run: bool) -> dict:
            calls.append(("ops_pack", skill_id, dry_run))
            return {"ok": True, "skill_id": "none", "echo": inputs}

        registry = [
            PackDescriptor(pack_id="fleet-alpha", pack_format="compiled_skill", source="test"),
            PackDescriptor(pack_id="decl-beta", pack_format="declarative_v2", source="test"),
            PackDescriptor(pack_id="ops-gamma", pack_format="ops_pack", source="test"),
        ]
        dispatcher = UnifiedSmartScriptDispatcher(
            registry=registry,
            compiled_runner=compiled_runner,
            declarative_runner=declarative_runner,
            ops_runner=ops_runner,
        )

        for pid, expected_fmt in (
            ("fleet-alpha", "compiled_skill"),
            ("decl-beta", "declarative_v2"),
            ("ops-gamma", "ops_pack"),
        ):
            receipt = dispatcher.run(pid, {"value": 42}, dry_run=True)
            self.assertTrue(receipt.ok)
            self.assertEqual(receipt.skill_id, pid)
            self.assertEqual(receipt.pack_format, expected_fmt)
            self.assertEqual(receipt.status, "ok")
            self.assertEqual(receipt.error_code, "")
            self.assertNotIn(receipt.skill_id.lower(), {"", "unknown", "none", "null"})

        self.assertEqual(
            calls,
            [
                ("compiled_skill", "fleet-alpha", True),
                ("declarative_v2", "decl-beta", True),
                ("ops_pack", "ops-gamma", True),
            ],
        )

    def test_unknown_pack_and_cyclic_aliases_fail_closed(self) -> None:
        registry = [
            PackDescriptor(pack_id="alias-a", pack_format="ops_pack", alias_of="alias-b"),
            PackDescriptor(pack_id="alias-b", pack_format="ops_pack", alias_of="alias-a"),
            PackDescriptor(pack_id="self-loop", pack_format="ops_pack", alias_of="self-loop"),
        ]
        dispatcher = UnifiedSmartScriptDispatcher(registry=registry)

        for bad_id in ("does-not-exist", "alias-a", "alias-b", "self-loop", ""):
            receipt = dispatcher.run(bad_id, {})
            self.assertFalse(receipt.ok)
            self.assertEqual(receipt.error_code, ERROR_PACK_NOT_FOUND_OR_CYCLE)
            self.assertEqual(receipt.status, "failed")
            self.assertTrue(bool(receipt.skill_id))

    def test_alias_resolves_to_target_and_validates_required_inputs(self) -> None:
        registry = [
            PackDescriptor(
                pack_id="target-pack",
                pack_format="declarative_v2",
                aliases=("legacy-alias",),
                required_inputs=("repo_root",),
                handler=lambda pid, inputs, dry_run: {"ok": True, "skill_id": pid, "inputs": inputs},
            ),
        ]
        dispatcher = UnifiedSmartScriptDispatcher(registry=registry)

        missing = dispatcher.run("legacy-alias", {})
        self.assertFalse(missing.ok)
        self.assertEqual(missing.error_code, ERROR_MISSING_REQUIRED_INPUT)
        self.assertEqual(missing.skill_id, "target-pack")

        ok_receipt = dispatcher.run("legacy-alias", {"repo_root": "repo"})
        self.assertTrue(ok_receipt.ok)
        self.assertEqual(ok_receipt.skill_id, "target-pack")
        self.assertEqual(ok_receipt.requested_id, "legacy-alias")

    def test_quarantined_and_broken_packs_fail_closed(self) -> None:
        registry = [
            PackDescriptor(
                pack_id="q-pack",
                pack_format="compiled_skill",
                quarantined=True,
                quarantine_reason="flaky_upstream",
            ),
            PackDescriptor(
                pack_id="b-pack",
                pack_format="declarative_v2",
                broken=True,
                broken_reason="invalid_dag_cycle",
            ),
        ]
        dispatcher = UnifiedSmartScriptDispatcher(registry=registry)

        q_receipt = dispatcher.run("q-pack", {})
        self.assertFalse(q_receipt.ok)
        self.assertEqual(q_receipt.error_code, ERROR_PACK_QUARANTINED)
        self.assertIn("flaky_upstream", q_receipt.error)

        b_receipt = dispatcher.run("b-pack", {})
        self.assertFalse(b_receipt.ok)
        self.assertEqual(b_receipt.error_code, ERROR_PACK_BROKEN)
        self.assertIn("invalid_dag_cycle", b_receipt.error)

    def test_audit_pack_reachability_classifies_deterministically(self) -> None:
        registry = [
            PackDescriptor(pack_id="p-active", pack_format="compiled_skill", source="fleet_ops"),
            PackDescriptor(pack_id="p-dormant", pack_format="declarative_v2", source="pack_loader"),
            PackDescriptor(
                pack_id="p-broken",
                pack_format="declarative_v2",
                source="pack_loader",
                broken=True,
                broken_reason="missing_steps",
            ),
            PackDescriptor(
                pack_id="p-quarantined",
                pack_format="ops_pack",
                source="ops_pack",
                quarantined=True,
                quarantine_reason="security_hold",
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "exec_receipts.jsonl"
            log_path.write_text(
                "\n".join(
                    [
                        json.dumps({"skill_id": "p-active", "ok": True}),
                        json.dumps({"skill_id": "p-active", "ok": True}),
                        json.dumps({"skill_id": "unknown", "ok": False}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            dispatcher = UnifiedSmartScriptDispatcher(
                registry=registry,
                receipt_log_path=log_path,
            )
            report = dispatcher.audit_pack_reachability()

        self.assertEqual(report["total_packs"], 4)
        self.assertEqual(
            report["counts"],
            {
                "active": 1,
                "runnable_dormant": 1,
                "broken": 1,
                "quarantined": 1,
            },
        )
        self.assertEqual(report["dormancy_ratio"], 0.25)
        by_id = {entry["pack_id"]: entry for entry in report["packs"]}
        self.assertEqual(by_id["p-active"]["status"], "active")
        self.assertEqual(by_id["p-active"]["run_count"], 2)
        self.assertEqual(by_id["p-dormant"]["status"], "runnable_dormant")
        self.assertIn("UnifiedSmartScriptDispatcher.run", by_id["p-dormant"]["remediation"])
        self.assertEqual(by_id["p-broken"]["status"], "broken")
        self.assertIn("missing_steps", by_id["p-broken"]["remediation"])
        self.assertEqual(by_id["p-quarantined"]["status"], "quarantined")
        self.assertIn("security_hold", by_id["p-quarantined"]["remediation"])

    def test_fleet_ops_wiring_dispatch_and_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipt = dispatch_smartscript(
                "worktree-forge",
                {"repo_root": tmp},
                store_dir=tmp,
                dry_run=True,
                persist_receipt=True,
            )
            self.assertEqual(receipt.skill_id, "worktree-forge")
            self.assertEqual(receipt.pack_format, "compiled_skill")
            log_path = Path(tmp) / "exec_receipts.jsonl"
            self.assertTrue(log_path.is_file())
            report = audit_fleet_pack_reachability(
                store_dir=tmp,
                receipt_log_path=log_path,
            )
            self.assertGreater(report["total_packs"], 0)
            by_id = {entry["pack_id"]: entry for entry in report["packs"]}
            self.assertIn("worktree-forge", by_id)
            self.assertEqual(by_id["worktree-forge"]["status"], "active")


if __name__ == "__main__":
    unittest.main()
