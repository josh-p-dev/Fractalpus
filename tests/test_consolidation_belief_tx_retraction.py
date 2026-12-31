"""Behavioral tests for atomic belief-DAG transactions and safe retraction (#6143)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.consolidation.belief_retraction import (
    TTLBeliefRetractionManager,
)
from fractalpus.consolidation.belief_transaction import (
    BeliefTransactionCoordinator,
    PropagationOp,
    sha256_bytes,
    sha256_file,
)
from fractalpus.consolidation.supersession_graph import (
    BeliefSupersessionGraph,
    format_utc_iso,
)


class TestBeliefTransactionCoordinator:
    def test_commit_success_multiple_surfaces(self, tmp_path: Path) -> None:
        hook = tmp_path / "hook.py"
        tablet = tmp_path / "tablet.md"
        skill = tmp_path / "skill.md"
        hook.write_text("# existing hook\n", encoding="utf-8")
        tablet.write_text("# tablet\n", encoding="utf-8")
        # skill does not exist yet (created by transaction)

        hook_pre = sha256_file(hook)
        tablet_pre = sha256_file(tablet)

        coord = BeliefTransactionCoordinator()
        receipt = coord.execute(
            [
                PropagationOp("hooks", str(hook), "c1", "always verify receipts"),
                PropagationOp("tablets", str(tablet), "c1", "always verify receipts"),
                PropagationOp("skills", str(skill), "c1", "always verify receipts"),
            ]
        )

        assert receipt.committed is True
        assert receipt.rolled_back is False
        assert receipt.failed_surface is None
        assert receipt.error is None
        assert receipt.verified_pre_sha256[str(hook.resolve())] == hook_pre
        assert receipt.verified_pre_sha256[str(tablet.resolve())] == tablet_pre
        assert receipt.verified_pre_sha256[str(skill.resolve())] == ""
        assert receipt.verified_post_sha256[str(hook.resolve())] == sha256_file(hook)
        assert receipt.verified_post_sha256[str(skill.resolve())] == sha256_file(skill)
        assert "[c1] always verify receipts" in hook.read_text(encoding="utf-8")
        assert "- [c1] always verify receipts" in tablet.read_text(encoding="utf-8")
        assert "<!-- c1 --> always verify receipts" in skill.read_text(encoding="utf-8")

    def test_mid_transaction_failure_rolls_back_atomically(self, tmp_path: Path) -> None:
        existing = tmp_path / "existing.md"
        created = tmp_path / "created.md"
        original_bytes = b"original exact bytes\nline2\n"
        existing.write_bytes(original_bytes)
        original_sha = sha256_bytes(original_bytes)

        def _failing_prop(_path: Path, _op: PropagationOp) -> bytes:
            raise RuntimeError("simulated propagator crash")

        coord = BeliefTransactionCoordinator()
        receipt = coord.execute(
            [
                PropagationOp("tablets", str(existing), "c2", "first write"),
                PropagationOp("skills", str(created), "c2", "new file write"),
                PropagationOp("hooks", str(existing), "c2", "boom", propagator=_failing_prop),
            ]
        )

        assert receipt.committed is False
        assert receipt.rolled_back is True
        assert receipt.failed_surface == "hooks"
        assert "RuntimeError: simulated propagator crash" in (receipt.error or "")
        assert existing.read_bytes() == original_bytes
        assert sha256_file(existing) == original_sha
        assert not created.exists()
        assert receipt.verified_post_sha256[str(existing.resolve())] == original_sha
        assert receipt.verified_post_sha256[str(created.resolve())] == ""

    def test_post_write_sha_mismatch_triggers_rollback(self, tmp_path: Path) -> None:
        target = tmp_path / "target.txt"
        target.write_bytes(b"clean state\n")
        clean_sha = sha256_file(target)

        def _lying_prop(path: Path, _op: PropagationOp) -> bytes:
            path.write_bytes(b"corrupted disk bytes\n")
            return b"claimed clean bytes\n"

        coord = BeliefTransactionCoordinator()
        receipt = coord.execute(
            [PropagationOp("tablets", str(target), "c3", "tamper", propagator=_lying_prop)]
        )

        assert receipt.committed is False
        assert receipt.rolled_back is True
        assert "Post-write SHA-256 mismatch" in (receipt.error or "")
        assert target.read_bytes() == b"clean state\n"
        assert sha256_file(target) == clean_sha

    def test_dry_run_leaves_disk_untouched(self, tmp_path: Path) -> None:
        target = tmp_path / "doc.md"
        target.write_text("unchanged\n", encoding="utf-8")
        before = sha256_file(target)

        coord = BeliefTransactionCoordinator()
        receipt = coord.execute(
            [PropagationOp("tablets", str(target), "c4", "would change")],
            dry_run=True,
        )

        assert receipt.committed is False
        assert receipt.rolled_back is False
        assert sha256_file(target) == before
        assert target.read_text(encoding="utf-8") == "unchanged\n"

    def test_empty_transaction_commits_cleanly(self) -> None:
        coord = BeliefTransactionCoordinator()
        receipt = coord.execute([])
        assert receipt.committed is True
        assert receipt.rolled_back is False
        assert receipt.surface_results == ()
        assert receipt.verified_pre_sha256 == {}
        assert receipt.verified_post_sha256 == {}

    def test_duplicate_ops_same_file_rollback_to_original(self, tmp_path: Path) -> None:
        target = tmp_path / "shared.md"
        target.write_text("alpha\n", encoding="utf-8")

        coord = BeliefTransactionCoordinator()
        receipt = coord.execute(
            [
                PropagationOp("tablets", str(target), "c5", "step1", old_text="alpha", new_text="beta"),
                PropagationOp("tablets", str(target), "c5", "step2", old_text="missing", new_text="gamma"),
            ]
        )

        assert receipt.committed is False
        assert receipt.rolled_back is True
        assert target.read_text(encoding="utf-8") == "alpha\n"

    def test_invalid_target_path_fails_closed(self, tmp_path: Path) -> None:
        coord = BeliefTransactionCoordinator()
        with pytest.raises(ValueError, match="non-empty"):
            coord.capture_snapshot(["   "])
        with pytest.raises(ValueError, match="not a directory"):
            coord.capture_snapshot([tmp_path])


class TestTTLBeliefRetractionManager:
    def test_register_and_reject_invalid_ttl(self) -> None:
        mgr = TTLBeliefRetractionManager()
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        node = mgr.register_belief("root", "initial belief", ttl_sec=60, created_at_utc=base)
        assert node.claim_id == "root"
        assert node.metadata["ttl_sec"] == 60
        assert node.metadata["expiry_utc"] == format_utc_iso(base + timedelta(seconds=60))

        for bad_ttl in (0, -10, True):
            with pytest.raises(ValueError, match="ttl_sec"):
                mgr.register_belief("bad", "invalid", ttl_sec=bad_ttl)

    def test_retract_expired_transitive_dependents_and_survivors(self) -> None:
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        mgr = TTLBeliefRetractionManager()
        mgr.register_belief("root", "expires soon", ttl_sec=30, created_at_utc=base)
        mgr.register_belief("child", "depends on root", premise_ids=("root",), created_at_utc=base)
        mgr.register_belief("grandchild", "depends on child", premise_ids=("child",), created_at_utc=base)
        mgr.register_belief("survivor", "unrelated active belief", ttl_sec=3600, created_at_utc=base)

        outcome = mgr.retract_expired(now_utc=base + timedelta(seconds=60))
        assert outcome["expired_roots"] == ["root"]
        assert set(outcome["transitively_retracted"]) == {"child", "grandchild"}
        assert outcome["active_survivors"] == ["survivor"]
        assert outcome["retracted_total"] == 3
        assert len(outcome["blast_receipts"]) == 1
        assert "ttl_expired_at:" in outcome["blast_receipts"][0].reason

    def test_retract_expired_rejects_invalid_window(self) -> None:
        mgr = TTLBeliefRetractionManager()
        for bad_window in (0, -5, False):
            with pytest.raises(ValueError, match="retraction_window_sec"):
                mgr.retract_expired(retraction_window_sec=bad_window)

    def test_wave_closeout_sweep_signature_and_supersession(self, tmp_path: Path) -> None:
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        graph = BeliefSupersessionGraph(path=tmp_path / "supersession.jsonl")
        graph.add_edge(
            "old_rule",
            "new_rule",
            reason="replaced by v2",
            expiry_utc=base + timedelta(days=30),
            recorded_at_utc=base,
        )
        mgr = TTLBeliefRetractionManager(supersession_graph=graph)
        mgr.register_belief("old_rule", "v1 rule", created_at_utc=base)
        mgr.register_belief("derived", "depends on v1", premise_ids=("old_rule",), created_at_utc=base)
        mgr.register_belief("new_rule", "v2 rule", created_at_utc=base)

        receipt = mgr.run_wave_closeout_sweep(now_utc=base + timedelta(seconds=10))
        assert receipt.superseded_roots == ("old_rule",)
        assert receipt.transitively_retracted == ("derived",)
        assert receipt.active_survivors == ("new_rule",)
        assert receipt.verify_signature() is True
        assert receipt.verify_signature(hmac_key="wrong-key") is False
