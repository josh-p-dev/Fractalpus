"""Behavioral edge-case and fail-closed tests for comms directory & federation."""
from __future__ import annotations

import math
from pathlib import Path

import pytest

from fractalpus.comms import directory, federation
from fractalpus.comms.envelope import make_envelope


class TestDirectoryFailClosedEdges:
    def test_file_lock_rejects_non_finite_and_negative_timeouts(self, tmp_path: Path) -> None:
        lock_file = tmp_path / "test.lock"
        for bad in (float("nan"), float("inf"), float("-inf"), -0.01, True, False, "1.0"):
            with (
                pytest.raises(ValueError, match="timeout_s"),
                directory._file_lock(lock_file, timeout_s=bad),  # type: ignore[arg-type]
            ):
                pass

    def test_append_jsonl_locked_rejects_invalid_timeout(self, tmp_path: Path) -> None:
        target = tmp_path / "events.jsonl"
        for bad in (math.nan, math.inf, -1.0, True):
            with pytest.raises(ValueError, match="lock_timeout_s"):
                directory._append_jsonl_locked(target, {"ok": True}, lock_timeout_s=bad)  # type: ignore[arg-type]

    def test_register_entry_rejects_empty_fields_and_invalid_rotation_seq(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="role_key"):
            directory.register_entry("  ", "cid-1", ops_dir=tmp_path)
        with pytest.raises(ValueError, match="conversation_id"):
            directory.register_entry("@worker", "  ", ops_dir=tmp_path)
        for bad_seq in (0, -2, True, False, "abc"):
            with pytest.raises(ValueError, match="rotation_seq"):
                directory.register_entry("@worker", "cid-1", rotation_seq=bad_seq, ops_dir=tmp_path)  # type: ignore[arg-type]

    def test_register_rebind_and_stale_fencing_token(self, tmp_path: Path) -> None:
        directory.register_entry("@l0", "cid-v1", level="L0", rotation_seq=1, ops_dir=tmp_path)
        with pytest.raises(directory.StaleFencingTokenError):
            directory.register_entry("@l0", "cid-v2", level="L0", rotation_seq=1, ops_dir=tmp_path)
        rebound = directory.rebind_logical_role("@l0", "cid-v2", old_cid="cid-v1", ops_dir=tmp_path)
        assert rebound["conversation_id"] == "cid-v2"
        assert rebound["rotation_seq"] >= 2
        with pytest.raises(directory.StaleFencingTokenError):
            directory.rebind_logical_role("@l0", "cid-v1", ops_dir=tmp_path)

    def test_spool_and_drain_inbox_roundtrip_and_dedup(self, tmp_path: Path) -> None:
        env = make_envelope(
            to="@l0",
            kind="CONTRACT_CHANGE",
            priority="NORMAL",
            message="hello",
            idempotency_key="idem-dir-1",
        )
        first = directory.spool_to_inbox("@l0", env, ops_dir=tmp_path)
        assert first["spooled"] is True
        dup = directory.spool_to_inbox("@l0", env, ops_dir=tmp_path)
        assert dup["duplicate"] is True
        drained = directory.drain_inbox("@l0", ops_dir=tmp_path)
        assert len(drained) == 1
        assert drained[0]["idempotency_key"] == "idem-dir-1"
        assert directory.list_inbox("@l0", ops_dir=tmp_path) == []

    def test_spool_rejects_empty_recipient(self, tmp_path: Path) -> None:
        env = make_envelope(to="@l0", kind="CONTRACT_CHANGE", priority="NORMAL", message="hi")
        with pytest.raises(ValueError, match="recipient_key"):
            directory.spool_to_inbox("  ", env, ops_dir=tmp_path)

    def test_subscribe_topic_rejects_empty_values(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="Topic"):
            directory.subscribe_topic("   ", "@l0", ops_dir=tmp_path)
        with pytest.raises(ValueError, match="subscriber"):
            directory.subscribe_topic("#updates", "  ", ops_dir=tmp_path)


class TestFederationFailClosedEdges:
    def test_file_lock_rejects_non_finite_and_negative_timeouts(self, tmp_path: Path) -> None:
        lock_file = tmp_path / "fed.lock"
        for bad in (float("nan"), float("inf"), float("-inf"), -0.5, True, False, "5"):
            with (
                pytest.raises(ValueError, match="timeout_s"),
                federation._file_lock(lock_file, timeout_s=bad),  # type: ignore[arg-type]
            ):
                pass

    def test_append_jsonl_locked_rejects_invalid_timeout(self, tmp_path: Path) -> None:
        target = tmp_path / "fed_events.jsonl"
        for bad in (math.nan, math.inf, -0.1, False):
            with pytest.raises(ValueError, match="lock_timeout_s"):
                federation._append_jsonl_locked(target, {"ok": True}, lock_timeout_s=bad)  # type: ignore[arg-type]

    def test_get_federation_status_rejects_invalid_recent_limit(self, tmp_path: Path) -> None:
        for bad in (-1, True, False, 1.5, float("nan"), float("inf"), "2"):
            with pytest.raises(ValueError, match="recent_limit"):
                federation.get_federation_status(ops_dir=tmp_path, recent_limit=bad)  # type: ignore[arg-type]

    def test_validate_federation_path_blocks_hazards(self) -> None:
        with pytest.raises(ValueError, match="null"):
            federation.validate_federation_path("/tmp/repo\x00evil")
        with pytest.raises(ValueError, match="non-empty"):
            federation.validate_federation_path("   ")
        with pytest.raises(ValueError, match="traversal"):
            federation.validate_federation_path("remote://org/../secret", allow_remote=True)
        with pytest.raises(ValueError, match="Hard Privacy Rail"):
            federation.validate_federation_path("remote://org/.env", allow_remote=True)
        with pytest.raises(ValueError, match="not permitted"):
            federation.validate_federation_path("remote://org/repo", allow_remote=False)

    def test_send_via_mcp_stdio_rejects_bad_timeouts_and_framing(self) -> None:
        for bad in (0.0, -1.0, float("nan"), float("inf"), True, False, "15"):
            with pytest.raises(ValueError, match="timeout_s"):
                federation.send_via_mcp_stdio(
                    ["python", "-c", "pass"],
                    tool_name="bus_send",
                    arguments={},
                    timeout_s=bad,  # type: ignore[arg-type]
                )
        with pytest.raises(ValueError, match="framing"):
            federation.send_via_mcp_stdio(
                ["python", "-c", "pass"],
                tool_name="bus_send",
                arguments={},
                framing="invalid_framing",
            )

    def test_register_subscribe_status_roundtrip(self, tmp_path: Path) -> None:
        repo_root = tmp_path / "repo_a"
        repo_root.mkdir()
        ops_dir = tmp_path / "ops"
        federation.register_federated_repo(
            "repo-a",
            repo_root,
            ops_dir=ops_dir,
            transport_mode="local_inbox",
            subscribed_topics=["#contract"],
        )
        federation.subscribe_repo_topic("repo-a", "#alerts", ops_dir=ops_dir)
        status = federation.get_federation_status(ops_dir=ops_dir, recent_limit=0)
        assert status["repo_count"] == 1
        assert status["subscription_count"] == 2
        assert status["recent_events"] == []
