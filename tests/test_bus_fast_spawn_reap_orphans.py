"""Behavioral safety tests for fast_spawn fail-closed rules and reap_orphans guards."""
from __future__ import annotations

import pathlib

import pytest

from fractalpus.bus import fast_spawn as fs
from fractalpus.bus import reap_orphans as ro


def test_fast_spawn_rejects_non_string_and_synthetic_conversation_ids() -> None:
    for bad in (None, True, False, 12345, ["uuid"], {"id": "x"}):
        assert fs.is_valid_conversation_uuid(bad) is False
        with pytest.raises(fs.FastSpawnError):
            fs.validate_conversation_id(bad, source="test", allow_synthetic=False)
        with pytest.raises(fs.FastSpawnError):
            fs.validate_conversation_id(bad, source="test", allow_synthetic=True)

    with pytest.raises(fs.FastSpawnError):
        fs.validate_conversation_id("shell-abc123", source="test", allow_synthetic=False)
    assert fs.validate_conversation_id("shell-abc123", source="test", allow_synthetic=True) == "shell-abc123"


def test_fast_spawn_normalizes_and_rejects_control_char_rpc_urls() -> None:
    with pytest.raises(fs.FastSpawnError):
        fs._normalize_create_conversation_url("http://127.0.0.1:9999\r\nX-Injected: 1")
    with pytest.raises(fs.FastSpawnError):
        fs._normalize_create_conversation_url("http://127.0.0.1:9999\x00")
    assert fs._normalize_create_conversation_url("127.0.0.1:9999").endswith(
        "/product.v1.ConversationService/CreateConversation"
    )


def test_fast_spawn_rejects_invalid_timeout_and_non_object_json(tmp_path: pathlib.Path) -> None:
    for bad_timeout in (0.0, -1.0, float("nan"), float("inf"), "nope"):
        with pytest.raises(fs.FastSpawnError):
            fs._call_create_conversation_rpc(
                slot="sb2-2",
                title="test",
                prompt="hi",
                repo_root=tmp_path,
                rpc_url="http://127.0.0.1:1",
                timeout_s=bad_timeout,  # type: ignore[arg-type]
            )


def test_reap_orphans_validate_exact_pid() -> None:
    assert ro.validate_exact_pid(1234) == 1234
    assert ro.validate_exact_pid(" 5678 ") == 5678
    for bad in (None, True, False, 0, -1, -99, 12.34, "", "   ", "*", "python.exe", "12*", "-12", "12 34"):
        assert ro.validate_exact_pid(bad) is None


def test_reap_orphans_evaluate_s0_rejects_nan_grace_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_HOOK_POLICY_S0_BIN", "0")
    res = ro.evaluate_orphan_reap_s0(
        {
            "live_state": "IDLE",
            "level": "L2",
            "rotation_epoch": 1000.0,
            "now_epoch": 1010.0,
            "rotation_grace_seconds": float("nan"),
        }
    )
    assert res["eligible"] is False
    assert res["skip_reason"] == "rotation_grace"

    res_sil = ro.evaluate_orphan_reap_s0(
        {
            "live_state": "IDLE",
            "level": "L2",
            "silence_age_seconds": float("nan"),
            "has_done": False,
        }
    )
    assert res_sil["eligible"] is False
    assert res_sil["skip_reason"] == "idle_grace"


def test_reap_orphans_protects_nonexistent_and_missing_git_worktrees(tmp_path: pathlib.Path) -> None:
    fake_wt = tmp_path / "wt-no-git"
    fake_wt.mkdir()
    assert ro._worktree_has_recent_unpushed_work({"workspace_root": str(fake_wt)}, now_ts=1_700_000_000.0) is True
    assert ro._is_active_worktree({"workspace_root": str(fake_wt)}, repo_root=str(tmp_path)) is False
