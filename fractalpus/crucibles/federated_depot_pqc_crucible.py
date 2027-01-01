"""Live loopback Federated Depot PQC + KRL + Mirror-Quorum consumption crucible.

Pure Python 3.10+ stdlib only (zero third-party runtime dependencies).
Spins up ephemeral ``127.0.0.1:0`` ``ThreadingHTTPServer`` mirrors and exercises:
1. Outage failover: Mirror 1 returns HTTP 503 -> Mirror 2 returns 200 OK with ETag.
2. ETag 304 cache hit: Repeat fetch sends ``If-None-Match`` and receives HTTP 304.
3. 1-byte tamper block: Tampered payload fails closed with ``DigestMismatchError``.
4. Revoked ``key_id`` block: Pack signed with a KRL-revoked key fails closed, and
   hybrid PQC (``slh-dsa``) policy enforcement is verified.

Writes receipt schema ``crucible.federated_depot.v1`` atomically via
:func:`fractalpus.fs_atomic.atomic_write_json`.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from fractalpus.depot.lockfile_resolver import DigestMismatchError, LockfileError
from fractalpus.depot.mirror_quorum_resolver import (
    MirrorCacheEntry,
    MirrorEndpoint,
    MirrorResponse,
    compute_digest_bytes,
    resolve_with_mirror_quorum,
)
from fractalpus.depot.trust_chain_krl import (
    PQC_ALGORITHM_SLH_DSA,
    TRUST_CHAIN_SCHEMA_VERSION,
    TrustChainPolicy,
    check_trust_chain_and_krl,
)
from fractalpus.fs_atomic import atomic_write_json

RECEIPT_SCHEMA_VERSION = "crucible.federated_depot.v1"
_PACK_URI = "/packs/crucible-pack.json"
_HTTP_TIMEOUT_S = 10.0

__all__ = [
    "RECEIPT_SCHEMA_VERSION",
    "LoopbackMirrorHandle",
    "main",
    "make_urllib_mirror_transport",
    "run_federated_depot_pqc_crucible",
]


@dataclass
class _MirrorRouteState:
    status_code: int
    payload_bytes: bytes = b""
    etag: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    requests_seen: list[dict[str, Any]] = field(default_factory=list)


class LoopbackMirrorHandle:
    """Managed ephemeral ``127.0.0.1:0`` HTTP mirror server."""

    def __init__(self, name: str, routes: Mapping[str, _MirrorRouteState]) -> None:
        self.name = name
        self._routes = dict(routes)
        self._lock = threading.Lock()
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if_none_match = self.headers.get("If-None-Match")
                with parent._lock:
                    state = parent._routes.get(self.path)
                    if state is None:
                        self.send_response(404)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    state.requests_seen.append(
                        {
                            "path": self.path,
                            "if_none_match": if_none_match,
                        }
                    )
                    status = state.status_code
                    body = state.payload_bytes
                    etag = state.etag
                    extra_headers = dict(state.headers)

                if status == 200 and etag and if_none_match and if_none_match.strip() == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                self.send_response(status)
                if etag:
                    self.send_header("ETag", etag)
                for key, val in extra_headers.items():
                    self.send_header(key, val)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name=f"crucible-mirror-{name}",
            daemon=True,
        )

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def endpoint(self) -> MirrorEndpoint:
        return MirrorEndpoint(name=self.name, url=self.url)

    def start(self) -> LoopbackMirrorHandle:
        self._thread.start()
        return self

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)

    def __enter__(self) -> LoopbackMirrorHandle:  # noqa: PYI034
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.close()


def make_urllib_mirror_transport(*, timeout_s: float = _HTTP_TIMEOUT_S):
    """Build a stdlib ``urllib.request`` transport for ``resolve_with_mirror_quorum``."""

    def _transport(
        mirror: MirrorEndpoint,
        uri: str,
        headers: Mapping[str, str],
    ) -> MirrorResponse:
        full_url = f"{mirror.url.rstrip('/')}/{uri.lstrip('/')}"
        req = urllib.request.Request(full_url, method="GET")
        for key, val in headers.items():
            req.add_header(key, val)
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                body = resp.read()
                resp_headers = {k: v for k, v in resp.headers.items()}
                return MirrorResponse(
                    status_code=int(resp.status),
                    payload_bytes=body,
                    etag=resp.headers.get("ETag"),
                    headers=resp_headers,
                )
        except urllib.error.HTTPError as exc:
            err_body = exc.read() if exc.fp is not None else None
            err_headers = {k: v for k, v in exc.headers.items()} if exc.headers else {}
            return MirrorResponse(
                status_code=int(exc.code),
                payload_bytes=err_body,
                etag=err_headers.get("ETag") or err_headers.get("etag"),
                headers=err_headers,
                error=str(exc.reason or f"http_{exc.code}"),
            )
        except OSError as exc:
            return MirrorResponse(status_code=503, error=str(exc))

    return _transport


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _build_signed_krl(
    *,
    revoked_key_ids: Sequence[str],
    signer: str,
    secret: bytes,
    now: datetime,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema_version": TRUST_CHAIN_SCHEMA_VERSION,
        "generated_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=24)).isoformat(),
        "revoked_key_ids": list(revoked_key_ids),
        "key_epochs": {
            "key-active-1": {
                "not_before": (now - timedelta(hours=1)).isoformat(),
                "not_after": (now + timedelta(days=30)).isoformat(),
            }
        },
    }
    sig = hmac.new(secret, _canonical_json_bytes(body), hashlib.sha256).hexdigest()
    body["signer"] = signer
    body["signature_alg"] = "hmac-sha256"
    body["signature"] = sig
    return body


def _tamper_one_byte(data: bytes) -> bytes:
    if not data:
        raise ValueError("Cannot tamper with empty payload")
    flipped = bytearray(data)
    idx = len(flipped) // 2
    flipped[idx] = flipped[idx] ^ 0x01
    return bytes(flipped)


def run_federated_depot_pqc_crucible(
    *,
    receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run all 4 live loopback federated-depot PQC/KRL/mirror-quorum checks."""
    now = datetime.now(timezone.utc)
    krl_secret = b"crucible-ephemeral-krl-key-v1"
    krl_signer = "krl-root-1"
    krl_snapshot = _build_signed_krl(
        revoked_key_ids=["key-revoked-9"],
        signer=krl_signer,
        secret=krl_secret,
        now=now,
    )
    policy = TrustChainPolicy(
        allow_ed25519=True,
        require_hybrid_pqc=True,
        pqc_algorithm=PQC_ALGORITHM_SLH_DSA,
        enforce_key_epochs=True,
        require_signed_krl=True,
        krl_trusted_keys={krl_signer: krl_secret},
    )

    valid_pack = {
        "schema_version": "smartscript.v2.1",
        "pack_id": "depot-crucible-pack",
        "key_id": "key-active-1",
        "signature_alg": "ed25519",
        "pqc_algorithm": PQC_ALGORITHM_SLH_DSA,
        "pqc_signature": "slh-dsa-crucible-demo-sig",
    }
    valid_bytes = _canonical_json_bytes(valid_pack)
    valid_digest = compute_digest_bytes(valid_bytes, "sha256")
    valid_etag = f'"{valid_digest[:16]}"'

    revoked_pack = dict(valid_pack)
    revoked_pack["key_id"] = "key-revoked-9"
    revoked_bytes = _canonical_json_bytes(revoked_pack)
    revoked_digest = compute_digest_bytes(revoked_bytes, "sha256")

    tampered_bytes = _tamper_one_byte(valid_bytes)

    transport = make_urllib_mirror_transport()
    cache: dict[tuple[str, str], MirrorCacheEntry] = {}

    m1_route = _MirrorRouteState(status_code=503, payload_bytes=b'{"error":"outage"}')
    m2_route = _MirrorRouteState(status_code=200, payload_bytes=valid_bytes, etag=valid_etag)
    m_tamper_route = _MirrorRouteState(
        status_code=200, payload_bytes=tampered_bytes, etag='"tampered"'
    )
    m_revoked_route = _MirrorRouteState(
        status_code=200, payload_bytes=revoked_bytes, etag='"revoked"'
    )

    with (
        LoopbackMirrorHandle("mirror-1-outage", {_PACK_URI: m1_route}) as m1,
        LoopbackMirrorHandle("mirror-2-healthy", {_PACK_URI: m2_route}) as m2,
        LoopbackMirrorHandle("mirror-3-tampered", {_PACK_URI: m_tamper_route}) as m_tamper,
        LoopbackMirrorHandle("mirror-4-revoked", {_PACK_URI: m_revoked_route}) as m_revoked,
    ):
        # 1. Outage failover: 503 on mirror-1 -> 200 OK on mirror-2
        r1 = resolve_with_mirror_quorum(
            _PACK_URI,
            [m1.endpoint(), m2.endpoint()],
            transport=transport,
            expected_digest=f"sha256:{valid_digest}",
            cache=cache,
        )
        trust_ok = check_trust_chain_and_krl(
            json.loads(r1.payload_bytes.decode("utf-8")),
            krl=krl_snapshot,
            policy=policy,
            now=now,
        )
        failover_ok = (
            r1.mirror_used == "mirror-2-healthy"
            and not r1.from_cache
            and len(r1.attempts) == 2
            and r1.attempts[0].status_code == 503
            and r1.attempts[1].status_code == 200
            and trust_ok.ok
            and trust_ok.pqc_verified
        )

        # 2. ETag 304 cache hit: repeat fetch against mirror-2 sends If-None-Match
        r2 = resolve_with_mirror_quorum(
            _PACK_URI,
            [m2.endpoint()],
            transport=transport,
            expected_digest=f"sha256:{valid_digest}",
            cache=cache,
        )
        etag_304_hit = (
            r2.from_cache
            and r2.mirror_used == "mirror-2-healthy"
            and len(r2.attempts) == 1
            and r2.attempts[0].status_code == 304
            and r2.digest == valid_digest
            and any(req.get("if_none_match") == valid_etag for req in m2_route.requests_seen)
        )

        # 3. 1-byte tamper block: rejected fail-closed
        tamper_blocked = False
        tamper_error = ""
        try:
            resolve_with_mirror_quorum(
                _PACK_URI,
                [m_tamper.endpoint()],
                transport=transport,
                expected_digest=f"sha256:{valid_digest}",
            )
        except (DigestMismatchError, LockfileError) as exc:
            tamper_blocked = True
            tamper_error = type(exc).__name__

        # 4. Revoked key_id block: rejected fail-closed by KRL
        r_revoked = resolve_with_mirror_quorum(
            _PACK_URI,
            [m_revoked.endpoint()],
            transport=transport,
            expected_digest=f"sha256:{revoked_digest}",
        )
        trust_revoked = check_trust_chain_and_krl(
            json.loads(r_revoked.payload_bytes.decode("utf-8")),
            krl=krl_snapshot,
            policy=policy,
            now=now,
        )
        revoked_key_blocked = (not trust_revoked.ok) and trust_revoked.reason == "revoked_key_id"

        ok = all([failover_ok, etag_304_hit, tamper_blocked, revoked_key_blocked])
        receipt: dict[str, Any] = {
            "schema_version": RECEIPT_SCHEMA_VERSION,
            "ok": ok,
            "failover_ok": failover_ok,
            "etag_304_hit": etag_304_hit,
            "tamper_blocked": tamper_blocked,
            "revoked_key_blocked": revoked_key_blocked,
            "verified_at_utc": now.isoformat(),
            "pack_digest_sha256": valid_digest,
            "etag": valid_etag,
            "krl_sha256": trust_ok.krl_sha256,
            "pqc_algorithm": PQC_ALGORITHM_SLH_DSA,
            "pqc_verified": trust_ok.pqc_verified,
            "tamper_error": tamper_error,
            "revoked_reason": trust_revoked.reason,
            "mirrors": {
                "outage": {"url": m1.url, "port": m1.port, "requests": len(m1_route.requests_seen)},
                "healthy": {"url": m2.url, "port": m2.port, "requests": len(m2_route.requests_seen)},
                "tampered": {
                    "url": m_tamper.url,
                    "port": m_tamper.port,
                    "requests": len(m_tamper_route.requests_seen),
                },
                "revoked": {
                    "url": m_revoked.url,
                    "port": m_revoked.port,
                    "requests": len(m_revoked_route.requests_seen),
                },
            },
            "failover_attempts": [
                {
                    "mirror_name": a.mirror_name,
                    "status_code": a.status_code,
                    "from_cache": a.from_cache,
                    "error": a.error,
                }
                for a in r1.attempts
            ],
            "etag_attempts": [
                {
                    "mirror_name": a.mirror_name,
                    "status_code": a.status_code,
                    "from_cache": a.from_cache,
                }
                for a in r2.attempts
            ],
        }

    if receipt_path is not None:
        target = Path(receipt_path)
        atomic_write_json(target, receipt)
        receipt["receipt_path"] = str(target)

    return receipt


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run live loopback Federated Depot PQC + KRL + Mirror-Quorum crucible."
    )
    parser.add_argument(
        "--receipt",
        type=Path,
        default=None,
        help="Optional output path for atomic crucible.federated_depot.v1 JSON receipt.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print receipt JSON to stdout.",
    )
    args = parser.parse_args(argv)
    receipt = run_federated_depot_pqc_crucible(receipt_path=args.receipt)
    if args.json or args.receipt is None:
        print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0 if receipt.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
