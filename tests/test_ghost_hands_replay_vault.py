"""End-to-end behavioral & security tests for Ghost Hands Local Encrypted Replay Vault."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from fractalpus.commands.cli_cells import clear_cli_cell_cache, register_all_cli_cells
from fractalpus.ghost_hands.replay_vault import (
    PrivacyRailViolationError,
    ReplayVault,
    TimeTravelDebugger,
    VaultImmutabilityError,
    VaultNotFoundError,
    VaultTamperError,
    validate_vault_path,
)


def _dir_sha256_map(root: Path) -> dict[str, str]:
    digests: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            digests[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return digests


def _record_sample_trajectory(vault: ReplayVault, session_id: str = "demo-traj-1") -> str:
    vault.create_session(session_id, metadata={"agent": "ghost_hands", "goal": "checkout"})
    vault.append_frame(
        session_id,
        action={"type": "navigate", "url": "https://example.local/cart"},
        receipt={"status": "ok", "http_status": 200, "jev_confidence": 0.99},
        state={"url": "https://example.local/cart", "items": 2, "secret_token": "SUPER_SECRET_PLAINTEXT_TOKEN"},
        metadata={"dom_nodes": 42},
        timestamp="2026-12-29T10:00:00+00:00",
    )
    vault.append_frame(
        session_id,
        action={"type": "click", "selector": "#apply-coupon"},
        receipt={"status": "ok", "clicked": True},
        state={"url": "https://example.local/cart", "items": 2, "coupon": "SAVE10"},
        metadata={"dom_nodes": 45},
        timestamp="2026-12-29T10:00:01.250000+00:00",
    )
    vault.append_frame(
        session_id,
        action={"type": "click", "selector": "#submit-order"},
        receipt={"status": "paused_tier_b", "reason": "payment_confirmation"},
        state={"url": "https://example.local/checkout", "items": 2, "coupon": "SAVE10", "total": 18.0},
        metadata={"dom_nodes": 50},
        timestamp="2026-12-29T10:00:03.500000+00:00",
    )
    return session_id


def test_encrypted_at_rest_no_plaintext_leakage(tmp_path: Path) -> None:
    vault = ReplayVault(tmp_path / "vault")
    sid = _record_sample_trajectory(vault)

    session_dir = vault.vault_dir / "sessions" / sid
    raw_files = list(session_dir.rglob("*.enc"))
    assert len(raw_files) == 4  # manifest + 3 frames

    for enc_file in raw_files:
        raw_bytes = enc_file.read_bytes()
        assert b"SUPER_SECRET_PLAINTEXT_TOKEN" not in raw_bytes
        assert b"apply-coupon" not in raw_bytes
        assert b"payment_confirmation" not in raw_bytes
        assert raw_bytes.startswith(b"FPRV")

    ver = vault.verify_session(sid, raise_on_error=True)
    assert ver.ok is True
    assert ver.frames_checked == 3


def test_tamper_detection_ciphertext_tag_and_metadata(tmp_path: Path) -> None:
    vault = ReplayVault(tmp_path / "vault")
    sid = _record_sample_trajectory(vault)

    frame0 = vault.vault_dir / "sessions" / sid / "frames" / "000000.enc"
    original = frame0.read_bytes()

    # 1. Flip a bit in ciphertext body
    tampered_ct = bytearray(original)
    tampered_ct[len(tampered_ct) // 2] ^= 0x01
    frame0.write_bytes(bytes(tampered_ct))
    with pytest.raises(VaultTamperError):
        vault.inspect_frame(sid, 0)

    # 2. Flip a bit in MAC tag (last byte)
    tampered_tag = bytearray(original)
    tampered_tag[-1] ^= 0x80
    frame0.write_bytes(bytes(tampered_tag))
    with pytest.raises(VaultTamperError):
        vault.inspect_frame(sid, 0)

    # 3. Flip a bit in header/AAD
    tampered_hdr = bytearray(original)
    tampered_hdr[6] ^= 0x04
    frame0.write_bytes(bytes(tampered_hdr))
    with pytest.raises(VaultTamperError):
        vault.inspect_frame(sid, 0)

    # Restore and verify clean again
    frame0.write_bytes(original)
    assert vault.verify_session(sid).ok is True


def test_git_privacy_rail_fail_closed_refusal_and_gitignored_allow(tmp_path: Path) -> None:
    repo = tmp_path / "real_git_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)

    (repo / ".gitignore").write_text(".ops/\n", encoding="utf-8")
    tracked_dir = repo / "tracked_dir"
    tracked_dir.mkdir()
    tracked_file = tracked_dir / "keep.txt"
    tracked_file.write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", "tracked_dir/keep.txt"], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "--no-verify", "-m", "init"],
        cwd=str(repo),
        stdin=subprocess.DEVNULL,
        check=True,
        capture_output=True,
    )

    # Tracked file and tracked directory MUST be refused
    with pytest.raises(PrivacyRailViolationError):
        validate_vault_path(tracked_file)
    with pytest.raises(PrivacyRailViolationError):
        ReplayVault(tracked_dir)

    # Untracked but NOT gitignored path inside git repo MUST be refused (fail-closed)
    with pytest.raises(PrivacyRailViolationError):
        ReplayVault(repo / "unignored_vault")

    # .git metadata MUST be refused
    with pytest.raises(PrivacyRailViolationError):
        validate_vault_path(repo / ".git" / "vault")

    # Gitignored .ops/captures/vault MUST be allowed
    allowed_vault_dir = repo / ".ops" / "captures" / "vault"
    vault = ReplayVault(allowed_vault_dir)
    sid = vault.create_session("gitignored-ok")
    vault.append_frame(sid, action={"type": "noop"}, state={"ok": True})
    assert vault.verify_session(sid).ok is True


def test_time_travel_debugger_list_inspect_diff_and_cursor(tmp_path: Path) -> None:
    vault = ReplayVault(tmp_path / "vault")
    sid = _record_sample_trajectory(vault)
    dbg = TimeTravelDebugger(vault)

    summaries = dbg.list_frames(sid)
    assert [s.index for s in summaries] == [0, 1, 2]
    assert summaries[0].receipt_status == "ok"
    assert summaries[2].receipt_status == "paused_tier_b"

    f1 = dbg.inspect_frame(sid, 1)
    assert f1.action["selector"] == "#apply-coupon"
    assert f1.state["coupon"] == "SAVE10"

    diff = dbg.diff_frames(sid, 0, 2)
    assert diff.action_changed is True
    assert diff.state_added == {"coupon": "SAVE10", "total": 18.0}
    assert diff.state_removed == {"secret_token": "SUPER_SECRET_PLAINTEXT_TOKEN"}
    assert diff.state_changed["url"] == {
        "before": "https://example.local/cart",
        "after": "https://example.local/checkout",
    }
    assert diff.timing_delta_ms == 3500.0

    cursor = dbg.open_cursor(sid, start_idx=0)
    assert cursor.index == 0
    assert cursor.next().index == 1
    assert cursor.prev().index == 0
    assert cursor.seek(2).index == 2
    with pytest.raises(VaultNotFoundError):
        cursor.seek(99)
    with pytest.raises(VaultNotFoundError):
        dbg.inspect_frame(sid, -1)

    html_snap = dbg.render_snapshot_html(sid, 1)
    assert "SAVE10" in html_snap


def test_rebranch_from_preserves_original_session_byte_for_byte(tmp_path: Path) -> None:
    vault = ReplayVault(tmp_path / "vault")
    sid = _record_sample_trajectory(vault)
    dbg = TimeTravelDebugger(vault)

    session_dir = vault.vault_dir / "sessions" / sid
    before_digests = _dir_sha256_map(session_dir)

    plan = dbg.rebranch_from(
        sid,
        1,
        override_action={"type": "click", "selector": "#alt-checkout"},
        branch_label="alt-path",
    )

    after_digests = _dir_sha256_map(session_dir)
    assert before_digests == after_digests

    assert plan.receipt.source_session_id == sid
    assert plan.receipt.source_frame_index == 1
    assert plan.receipt.source_frame_digest == dbg.inspect_frame(sid, 1).frame_hash
    assert plan.receipt.branch_label == "alt-path"
    assert plan.seed_state["coupon"] == "SAVE10"
    assert plan.override_action == {"type": "click", "selector": "#alt-checkout"}

    # Mutating returned seed_state must not affect stored session
    plan.seed_state["coupon"] = "MUTATED"
    assert dbg.inspect_frame(sid, 1).state["coupon"] == "SAVE10"

    # Re-creating an existing session raises VaultImmutabilityError
    with pytest.raises(VaultImmutabilityError):
        vault.create_session(sid)


def test_cli_cell_auto_discovery_and_end_to_end_dispatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vault_dir = tmp_path / "cli_vault"
    vault = ReplayVault(vault_dir)
    sid = _record_sample_trajectory(vault, "cli-sess-1")

    clear_cli_cell_cache()
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    registered = register_all_cli_cells(subparsers)
    assert any(name.endswith(".replay_vault_cell") for name in registered)

    def _run_cli(argv: list[str]) -> tuple[int, dict]:
        ns = parser.parse_args(argv)
        code = int(ns.func(ns))
        out = capsys.readouterr().out
        return code, json.loads(out)

    code, data = _run_cli(["replay-vault", "list", "--vault-dir", str(vault_dir), "--json"])
    assert code == 0 and data["ok"] is True
    assert data["sessions"][0]["session_id"] == sid

    code, data = _run_cli(["replay-vault", "frames", sid, "--vault-dir", str(vault_dir), "--json"])
    assert code == 0 and len(data["frames"]) == 3

    code, data = _run_cli(["replay-vault", "inspect", sid, "1", "--vault-dir", str(vault_dir), "--json"])
    assert code == 0 and data["frame"]["state"]["coupon"] == "SAVE10"

    code, data = _run_cli(["replay-vault", "diff", sid, "0", "2", "--vault-dir", str(vault_dir), "--json"])
    assert code == 0 and data["diff"]["timing_delta_ms"] == 3500.0

    code, data = _run_cli(
        [
            "replay-vault",
            "rebranch",
            sid,
            "1",
            "--label",
            "cli-branch",
            "--override-action",
            '{"type":"click","selector":"#cancel"}',
            "--vault-dir",
            str(vault_dir),
            "--json",
        ]
    )
    assert code == 0 and data["plan"]["receipt"]["branch_label"] == "cli-branch"

    code, data = _run_cli(["replay-vault", "verify", sid, "--vault-dir", str(vault_dir), "--json"])
    assert code == 0 and data["ok"] is True and data["results"][0]["frames_checked"] == 3
