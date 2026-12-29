"""Regression tests for Issue #4139: fast_spawn fail-closed & real CreateConversation RPC fallback."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import subprocess
import threading
from typing import Any, Iterator
import uuid

import pytest

from fractalpus.bus import daemon as daemon_mod
from fractalpus.bus import fast_spawn as fast_spawn_mod
from fractalpus.bus.session_pool import SessionPool, WarmSlot
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _create_temp_git_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    kw = windows_silent_subprocess_kwargs()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True, text=True, **kw)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
        text=True,
        **kw,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Fractalpus Test"],
        check=True,
        capture_output=True,
        text=True,
        **kw,
    )
    (repo / "README.md").write_text("# fail-closed test\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True, text=True, **kw)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"],
        check=True,
        capture_output=True,
        text=True,
        **kw,
    )
    return repo


def _pick_closed_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _local_create_conversation_server(
    response_body: dict[str, Any],
    *,
    status_code: int = 200,
) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    requests_seen: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            content_len = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(content_len) if content_len > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except json.JSONDecodeError:
                body = {}
            requests_seen.append(
                {
                    "path": self.path,
                    "csrf": self.headers.get("x-antigravity-csrf-token") or "",
                    "connect_version": self.headers.get("Connect-Protocol-Version") or "",
                    "body": body,
                }
            )
            encoded = json.dumps(response_body).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, _format: str, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"127.0.0.1:{port}", requests_seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _clear_cs_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "FRACTALPUS_CS_RPC_URL",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CSRF_TOKEN",
        "FRACTALPUS_CS_ENDPOINT_FILE",
        "FRACTALPUS_OPS_DIR",
    ):
        monkeypatch.delenv(var, raising=False)


class _FakePoisonedPool:
    def __init__(self, conversation_id: str, worktree_path: str) -> None:
        self._conversation_id = conversation_id
        self._worktree_path = worktree_path

    def claim_warm_slot(self, slot_name: str = "", *, branch_name: str | None = None) -> WarmSlot:
        return WarmSlot(
            slot_id=slot_name or "poison-slot",
            worktree_path=self._worktree_path,
            conversation_id=self._conversation_id,
            worktree_pool_hit=True,
            session_shell_hit=True,
            pool_claim_ms=0.5,
            branch_name=branch_name or "",
        )


def test_uuid_validator_rejects_shell_and_non_uuid() -> None:
    real_cid = str(uuid.uuid4())
    assert fast_spawn_mod.is_valid_conversation_uuid(real_cid) is True
    assert fast_spawn_mod.validate_conversation_id(real_cid, source="test") == real_cid

    for bad in ("", "   ", "shell-0123456789ab", "SHELL-0123456789ab", "not-a-uuid", real_cid.replace("-", "")):
        assert fast_spawn_mod.is_valid_conversation_uuid(bad) is False
        with pytest.raises(fast_spawn_mod.FastSpawnError):
            fast_spawn_mod.validate_conversation_id(bad, source="test", allow_synthetic=False)

    assert (
        fast_spawn_mod.validate_conversation_id("shell-0123456789ab", source="test", allow_synthetic=True)
        == "shell-0123456789ab"
    )


def test_fail_closed_live_default_no_endpoint_and_unreachable_rpc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Live fast_spawn and handle_launch_one_fast_spawn fail closed when daemon & RPC are unavailable."""
    _clear_cs_env(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    missing_daemon_state = tmp_path / "missing_daemon.json"

    # 1. No RPC endpoint configured.
    with pytest.raises(fast_spawn_mod.FastSpawnError) as exc_info:
        fast_spawn_mod.fast_spawn(
            slot="wave3-slot-a",
            title="Wave 3 Slot A",
            prompt="hello",
            repo_root=repo,
            use_daemon=True,
            state_path=missing_daemon_state,
        )
    assert "fail-closed" in str(exc_info.value).lower()
    assert "shell-" not in str(exc_info.value).lower()

    # 2. Unreachable 127.0.0.1 port.
    closed_port = _pick_closed_loopback_port()
    with pytest.raises(fast_spawn_mod.FastSpawnError) as exc_unreach:
        fast_spawn_mod.fast_spawn(
            slot="wave3-slot-b",
            title="Wave 3 Slot B",
            prompt="hello",
            repo_root=repo,
            use_daemon=False,
            rpc_url=f"http://127.0.0.1:{closed_port}",
            timeout_s=1.0,
        )
    assert "unreachable" in str(exc_unreach.value).lower()

    # 3. handle_launch_one_fast_spawn returns non-zero exit code (1) with JSON diagnostic on stderr.
    args = argparse.Namespace(
        slot="wave3-slot-c",
        title="Wave 3 Slot C",
        repo_root=str(repo),
        brief_file="",
        branch_name="",
        daemon_state=str(missing_daemon_state),
    )
    rc = fast_spawn_mod.handle_launch_one_fast_spawn(args)
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out.strip() == ""
    err_payload = json.loads(captured.err.strip())
    assert err_payload["ok"] is False
    assert err_payload["error"] == "fast_spawn_fail_closed"
    assert err_payload["slot"] == "wave3-slot-c"


def test_real_loopback_create_conversation_rpc_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Falls back to real 127.0.0.1 CreateConversation RPC, validates UUID, and records rpc_ms > 0."""
    _clear_cs_env(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    missing_daemon_state = tmp_path / "missing_daemon.json"
    expected_cid = str(uuid.uuid4())
    queue = fast_spawn_mod.AsyncEnrichmentQueue()

    try:
        with _local_create_conversation_server({"conversation": {"id": expected_cid}}) as (addr, seen):
            # Direct rpc_url fallback via fast_spawn.
            receipt = fast_spawn_mod.fast_spawn(
                slot="rpc-slot-1",
                title="RPC Slot 1",
                prompt="execute task",
                repo_root=repo,
                use_daemon=True,
                state_path=missing_daemon_state,
                rpc_url=f"http://{addr}",
                csrf_token="test-csrf-token",
                enrichment_queue=queue,
                enrichment_callbacks=[],
                timeout_s=5.0,
            )
            assert receipt.conversation_id == expected_cid
            assert receipt.daemon_hit is False
            assert receipt.session_shell_hit is False
            assert receipt.rpc_ms > 0.0
            assert len(seen) == 1
            assert seen[0]["path"] == "/product.v1.ConversationService/CreateConversation"
            assert seen[0]["csrf"] == "test-csrf-token"
            assert seen[0]["connect_version"] == "1"
            assert seen[0]["body"]["title"] == "RPC Slot 1"

            # Env discovery fallback via handle_launch_one_fast_spawn.
            monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", addr)
            monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "env-csrf")
            args = argparse.Namespace(
                slot="rpc-slot-2",
                title="RPC Slot 2",
                repo_root=str(repo),
                brief_file="",
                branch_name="",
                daemon_state=str(missing_daemon_state),
            )
            rc = fast_spawn_mod.handle_launch_one_fast_spawn(args)
            captured = capsys.readouterr()
            assert rc == 0
            out = json.loads(captured.out.strip())
            assert out["conversation_id"] == expected_cid
            assert out["daemon_hit"] is False
            assert out["rpc_ms"] > 0.0
            assert len(seen) == 2
            assert seen[1]["csrf"] == "env-csrf"
    finally:
        queue.stop(drain=True, timeout_s=2.0)


def test_real_loopback_rpc_rejects_poisoned_shell_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CreateConversation RPC returning a synthetic shell-* ID must still fail closed."""
    _clear_cs_env(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    with _local_create_conversation_server({"conversation": {"id": "shell-deadbeef0001"}}) as (addr, _seen):
        with pytest.raises(fast_spawn_mod.FastSpawnError, match="shell-deadbeef0001"):
            fast_spawn_mod.fast_spawn(
                slot="poisoned-rpc",
                repo_root=repo,
                use_daemon=False,
                rpc_url=f"http://{addr}",
                timeout_s=5.0,
            )


def test_poisoned_daemon_and_pool_are_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Synthetic shell-* IDs from a stubbed daemon or warm pool are rejected when allow_synthetic=False."""
    _clear_cs_env(monkeypatch)
    repo = tmp_path / "daemon_repo"
    repo.mkdir()
    state_path = tmp_path / "runtime" / "bus_daemon.json"

    # 1. Poisoned stubbed daemon returning a synthetic shell-* conversation_id.
    poisoned_receipt = {
        "cold_start_ms": 0.0,
        "daemon_hit": True,
        "worktree_pool_hit": True,
        "session_shell_hit": True,
        "pool_claim_ms": 0.5,
        "dispatch_ms": 0.1,
        "rpc_ms": 0.0,
        "total_wall_ms": 0.6,
        "async_enrichment_queued": True,
        "conversation_id": "shell-deadbeefcafe",
        "worktree_path": str(repo),
        "slot": "poison-daemon-slot",
    }
    monkeypatch.setattr(daemon_mod, "is_daemon_alive", lambda **_kw: True)
    monkeypatch.setattr(
        daemon_mod,
        "send_daemon_request",
        lambda *_a, **_kw: {"ok": True, "receipt": poisoned_receipt},
    )
    with pytest.raises(fast_spawn_mod.FastSpawnError, match="shell-deadbeefcafe"):
        fast_spawn_mod.fast_spawn(
            slot="poison-daemon-slot",
            repo_root=repo,
            use_daemon=True,
            state_path=state_path,
            timeout_s=5.0,
        )

    # 2. Poisoned SessionPool warm slot (shell-*).
    poisoned_pool = _FakePoisonedPool("shell-abcdef012345", str(repo))
    with pytest.raises(fast_spawn_mod.FastSpawnError, match="shell-abcdef012345"):
        fast_spawn_mod.fast_spawn(
            slot="poison-pool-slot",
            repo_root=repo,
            use_daemon=False,
            pool=poisoned_pool,
        )

    # 3. Valid-UUID warm slot without dispatch_fn or RPC endpoint still fails closed (no rpc_ms == 0.0 lie).
    valid_pool = _FakePoisonedPool(str(uuid.uuid4()), str(repo))
    with pytest.raises(fast_spawn_mod.FastSpawnError, match="fail-closed"):
        fast_spawn_mod.fast_spawn(
            slot="valid-cid-no-rpc",
            repo_root=repo,
            use_daemon=False,
            pool=valid_pool,
        )


def test_explicit_allow_synthetic_and_dry_run_opt_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Explicit allow_synthetic=True / dry_run=True opt-in still works; default stays fail-closed."""
    _clear_cs_env(monkeypatch)
    repo = _create_temp_git_repo(tmp_path, "optin_repo")
    pool = SessionPool(repo_root=repo, pool_root=tmp_path / "warm_pool", target_warm_size=2)
    queue = fast_spawn_mod.AsyncEnrichmentQueue()
    claimed: list[fast_spawn_mod.FastSpawnReceipt] = []

    try:
        pool.warm(count=2, wait=True)

        # Default (allow_synthetic=False) rejects the default shell-* pool.
        with pytest.raises(fast_spawn_mod.FastSpawnError, match="shell-"):
            fast_spawn_mod.fast_spawn(
                slot="default-reject",
                repo_root=repo,
                use_daemon=False,
                pool=pool,
                enrichment_queue=queue,
                enrichment_callbacks=[],
            )

        # Explicit allow_synthetic=True succeeds.
        r_synth = fast_spawn_mod.fast_spawn(
            slot="optin-synth",
            repo_root=repo,
            use_daemon=False,
            pool=pool,
            enrichment_queue=queue,
            enrichment_callbacks=[],
            allow_synthetic=True,
        )
        claimed.append(r_synth)
        assert r_synth.conversation_id.startswith("shell-")
        assert r_synth.rpc_ms == 0.0

        # Explicit dry_run=True succeeds.
        r_dry = fast_spawn_mod.fast_spawn(
            slot="optin-dry",
            repo_root=repo,
            use_daemon=False,
            pool=pool,
            enrichment_queue=queue,
            enrichment_callbacks=[],
            dry_run=True,
        )
        claimed.append(r_dry)
        assert r_dry.conversation_id.startswith("shell-")

        # CLI bridge with allow_synthetic=True returns 0.
        args = argparse.Namespace(
            slot="cli-optin",
            title="CLI Opt-In",
            repo_root=str(repo),
            brief_file="",
            branch_name="",
            daemon_state=str(tmp_path / "no_daemon.json"),
            allow_synthetic=True,
        )
        rc = fast_spawn_mod.handle_launch_one_fast_spawn(args)
        captured = capsys.readouterr()
        assert rc == 0
        out = json.loads(captured.out.strip())
        assert out["conversation_id"].startswith("shell-")
        pool.release_slot(worktree_path=out["worktree_path"], conversation_id=out["conversation_id"])
    finally:
        queue.stop(drain=True, timeout_s=2.0)
        for r in claimed:
            pool.release_slot(worktree_path=r.worktree_path, conversation_id=r.conversation_id)
        pool.shutdown()
