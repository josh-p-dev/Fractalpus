"""Real HTTP behavioral tests for read-only inbound Smartscript-Depot auto-refresh."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot import heartbeat_supervisor
from fractalpus.autopilot.heartbeat_cells.depot_refresh_cell import (
    run_depot_refresh_tick,
)
from fractalpus.depot.depot_registry import DepotManifest
from fractalpus.depot.depot_store import _safe_pack_dir_name
from fractalpus.depot.depot_verifier import compute_sha256, sign_manifest_hmac
from fractalpus.depot.inbound_auto_refresh import (
    InboundRefreshConfig,
    fetch_readonly_url,
    refresh_inbound_depot,
)


class _DepotState:
    def __init__(self) -> None:
        self.manifest_bytes: bytes = b"{}"
        self.manifest_etag: str = '"v1"'
        self.packs: dict[str, tuple[bytes, str]] = {}
        self.requests: list[tuple[str, str, str | None]] = []


def _start_depot_server(state: _DepotState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_GET(self) -> None:
            inm = self.headers.get("If-None-Match")
            state.requests.append(("GET", self.path, inm))

            if self.path == "/manifest.json":
                if inm == state.manifest_etag:
                    self.send_response(304)
                    self.send_header("ETag", state.manifest_etag)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("ETag", state.manifest_etag)
                self.send_header("Content-Length", str(len(state.manifest_bytes)))
                self.end_headers()
                self.wfile.write(state.manifest_bytes)
                return

            if self.path in state.packs:
                data, etag = state.packs[self.path]
                if inm == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("ETag", etag)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            self.send_response(404)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


def _build_signed_manifest(
    pack_id: str,
    payload_sha: str,
    payload_path: str,
    secret: str,
    *,
    version: str = "1.0.0",
) -> bytes:
    ns, name = pack_id.split("/")[1:3]
    pack_entry: dict[str, Any] = {
        "pack_id": pack_id,
        "namespace": ns,
        "name": name,
        "version": version,
        "sha256": payload_sha,
        "payload_path": payload_path,
        "description": "Test pack",
        "inputs": [],
        "outputs": [],
        "tags": [],
        "metadata": {},
    }
    manifest: dict[str, Any] = {
        "schema_version": "depot.v1",
        "name": "public-depot",
        "source": "local-test",
        "packs": [pack_entry],
    }
    normalized = DepotManifest.from_dict(manifest).to_dict()
    signed_entry = normalized["packs"][0]
    signed_entry["signature_alg"] = "hmac-sha256"
    signed_entry["signer"] = "test-signer"
    signed_entry["signature"] = sign_manifest_hmac(signed_entry, secret)
    normalized["signature_alg"] = "hmac-sha256"
    normalized["signer"] = "test-signer"
    normalized["signature"] = sign_manifest_hmac(normalized, secret)
    return json.dumps(normalized).encode("utf-8")


def test_verified_inbound_pull_and_304_etag_skip(tmp_path: Path) -> None:
    secret = "depot-test-secret"
    pack_id = "depot/core/hello"
    payload = json.dumps({"schema": "smartscript.v2", "name": "hello"}).encode("utf-8")
    payload_sha = compute_sha256(payload)

    state = _DepotState()
    state.packs["/packs/hello.json"] = (payload, '"pack-v1"')
    state.manifest_bytes = _build_signed_manifest(pack_id, payload_sha, "/packs/hello.json", secret)
    state.manifest_etag = '"manifest-v1"'

    server, base_url = _start_depot_server(state)
    try:
        cache_dir = tmp_path / "cache"
        config = InboundRefreshConfig(
            manifest_url=f"{base_url}/manifest.json",
            cache_dir=cache_dir,
            require_signature=True,
            signature_secret=secret,
        )

        first = refresh_inbound_depot(config)
        assert first.ok is True
        assert first.status == "updated"
        assert first.packs_updated == 1
        assert first.packs_failed == 0

        cached_payload = cache_dir / "packs" / _safe_pack_dir_name(pack_id) / "payload.bin"
        assert cached_payload.is_file()
        assert cached_payload.read_bytes() == payload
        mtime_before = cached_payload.stat().st_mtime_ns

        # Second pull with matching ETag returns 304 and skips rewrite.
        second = refresh_inbound_depot(config)
        assert second.ok is True
        assert second.status == "not_modified"
        assert second.packs_updated == 0
        assert cached_payload.stat().st_mtime_ns == mtime_before
        assert any(inm == '"manifest-v1"' for _, path, inm in state.requests if path == "/manifest.json")
    finally:
        server.shutdown()


def test_tampered_sha256_fails_closed_and_preserves_good_pack(tmp_path: Path) -> None:
    secret = "depot-test-secret"
    pack_id = "depot/core/safe-pack"
    good_payload = json.dumps({"name": "good", "version": 1}).encode("utf-8")
    good_sha = compute_sha256(good_payload)

    state = _DepotState()
    state.packs["/packs/safe.json"] = (good_payload, '"p1"')
    state.manifest_bytes = _build_signed_manifest(pack_id, good_sha, "/packs/safe.json", secret)
    state.manifest_etag = '"m1"'

    server, base_url = _start_depot_server(state)
    try:
        cache_dir = tmp_path / "cache"
        config = InboundRefreshConfig(
            manifest_url=f"{base_url}/manifest.json",
            cache_dir=cache_dir,
            require_signature=True,
            signature_secret=secret,
        )

        initial = refresh_inbound_depot(config)
        assert initial.ok is True
        cached_payload = cache_dir / "packs" / _safe_pack_dir_name(pack_id) / "payload.bin"
        assert cached_payload.read_bytes() == good_payload

        # Tamper remote bytes while keeping the declared SHA-256 digest unchanged.
        tampered_payload = json.dumps({"name": "evil", "version": 2}).encode("utf-8")
        state.packs["/packs/safe.json"] = (tampered_payload, '"p2"')
        state.manifest_etag = '"m2"'

        failed = refresh_inbound_depot(config)
        assert failed.ok is False
        assert failed.status == "failed"
        assert failed.packs_failed == 1
        assert failed.reason == "pack_verification_failed"
        # Previously valid cached pack must remain intact.
        assert cached_payload.read_bytes() == good_payload
    finally:
        server.shutdown()


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_non_readonly_http_methods_rejected(tmp_path: Path, method: str) -> None:
    with pytest.raises(ValueError, match="forbidden by read-only inbound policy"):
        fetch_readonly_url("http://127.0.0.1:9/manifest.json", method=method)

    with pytest.raises(ValueError, match="forbidden by read-only inbound policy"):
        InboundRefreshConfig(
            manifest_url="http://127.0.0.1:9/manifest.json",
            cache_dir=tmp_path / "cache",
            method=method,
        )


def test_heartbeat_cell_respects_cadence_and_fails_open(tmp_path: Path) -> None:
    cache_dir = tmp_path / "hb-cache"
    now = time.time()

    # Interval has not elapsed -> skipped cleanly without network I/O.
    skipped = run_depot_refresh_tick(
        manifest_url="http://127.0.0.1:1/manifest.json",
        cache_dir=cache_dir,
        interval_sec=3600.0,
        now_ts=now,
        last_run_ts=now - 30.0,
    )
    assert skipped["ok"] is True
    assert skipped["skipped"] is True
    assert skipped["reason"] == "interval_not_elapsed"

    # Unreachable endpoint -> fail-open (never crashes Autopilot heartbeat).
    degraded = run_depot_refresh_tick(
        manifest_url="http://127.0.0.1:1/manifest.json",
        cache_dir=cache_dir,
        interval_sec=60.0,
        timeout_sec=0.5,
        now_ts=now,
        last_run_ts=now - 120.0,
    )
    assert degraded["ok"] is True
    assert degraded["degraded"] is True
    assert degraded["status"] == "failed"

    # Confirm the live heartbeat_supervisor facade discovers and executes the cell.
    facade_skipped = heartbeat_supervisor.run_depot_refresh_tick(
        manifest_url="http://127.0.0.1:1/manifest.json",
        cache_dir=cache_dir,
        interval_sec=3600.0,
        now_ts=now,
        last_run_ts=now - 30.0,
    )
    assert facade_skipped["ok"] is True
    assert facade_skipped["skipped"] is True
    assert facade_skipped["reason"] == "interval_not_elapsed"
