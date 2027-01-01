"""Behavioral & adversarial tests for DP-1 #8578 multi-mirror quorum resolver."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path

import pytest

from fractalpus.depot.lockfile_resolver import (
    DigestMismatchError,
    FederatedSource,
    UnpinnedFetchError,
    resolve_depot_uri,
)
from fractalpus.depot.mirror_quorum_resolver import (
    MirrorCacheEntry,
    MirrorEndpoint,
    MirrorQuorumError,
    MirrorResponse,
    compute_digest_bytes,
    parse_retry_after,
    resolve_with_mirror_quorum,
)


def test_mirror_failover_503_to_mirror_2_sha256() -> None:
    payload = b'{"name":"quorum-demo","version":"1.0.0"}\n'
    sha256 = hashlib.sha256(payload).hexdigest()
    mirrors = [
        MirrorEndpoint(name="mirror_1", url="https://m1.example.invalid/depot"),
        MirrorEndpoint(name="mirror_2", url="https://m2.example.invalid/depot"),
    ]

    def _transport(mirror: MirrorEndpoint, uri: str, headers: Mapping[str, str]) -> MirrorResponse:
        del uri, headers
        if mirror.name == "mirror_1":
            return MirrorResponse(status_code=503, error="service_unavailable")
        return MirrorResponse(status_code=200, payload_bytes=payload, etag='"v1"')

    result = resolve_with_mirror_quorum(
        "depot://library/quorum-demo@1.0.0",
        mirrors,
        transport=_transport,
        expected_digest=sha256,
    )
    assert result.mirror_used == "mirror_2"
    assert result.payload_bytes == payload
    assert result.digest == sha256
    assert result.digest_algorithm == "sha256"
    assert result.from_cache is False


def test_mirror_failover_503_to_mirror_2_sha384() -> None:
    payload = b'{"name":"quorum-demo","version":"2.0.0"}\n'
    sha384 = hashlib.sha384(payload).hexdigest()
    mirrors = [
        MirrorEndpoint(name="mirror_1", url="https://m1.example.invalid/depot"),
        MirrorEndpoint(name="mirror_2", url="https://m2.example.invalid/depot"),
    ]

    def _transport(mirror: MirrorEndpoint, uri: str, headers: Mapping[str, str]) -> MirrorResponse:
        del uri, headers
        if mirror.name == "mirror_1":
            return MirrorResponse(status_code=503, error="service_unavailable")
        return MirrorResponse(status_code=200, payload_bytes=payload)

    result = resolve_with_mirror_quorum(
        "depot://library/quorum-demo@2.0.0",
        mirrors,
        transport=_transport,
        expected_digest=f"sha384:{sha384}",
    )
    assert result.mirror_used == "mirror_2"
    assert result.digest_algorithm == "sha384"
    assert result.digest == sha384


def test_one_byte_tampered_payload_fails_closed() -> None:
    good = b'{"name":"secure-pack","version":"1.0.0"}\n'
    tampered = good[:-1] + b"!"
    sha256 = compute_digest_bytes(good, "sha256")
    mirrors = [
        MirrorEndpoint(name="mirror_1", url="https://m1.example.invalid/depot"),
        MirrorEndpoint(name="mirror_2", url="https://m2.example.invalid/depot"),
    ]

    def _transport(mirror: MirrorEndpoint, uri: str, headers: Mapping[str, str]) -> MirrorResponse:
        del uri, headers
        if mirror.name == "mirror_1":
            return MirrorResponse(status_code=503)
        return MirrorResponse(status_code=200, payload_bytes=tampered)

    with pytest.raises(DigestMismatchError, match="SHA256 digest mismatch"):
        resolve_with_mirror_quorum(
            "depot://library/secure-pack@1.0.0",
            mirrors,
            transport=_transport,
            expected_digest=sha256,
        )


def test_unsigned_unpinned_downgrade_rejected_fail_closed() -> None:
    mirrors = [MirrorEndpoint(name="mirror_1", url="https://m1.example.invalid/depot")]
    with pytest.raises(UnpinnedFetchError, match="unsigned/unpinned"):
        resolve_with_mirror_quorum(
            "depot://library/secure-pack@1.0.0",
            mirrors,
            transport=lambda m, u, h: MirrorResponse(status_code=200, payload_bytes=b"ok"),
            expected_digest=None,
            require_pinned=True,
        )


def test_etag_304_cache_hit_reuses_payload_and_verifies_digest() -> None:
    payload = b'{"cached":true}\n'
    sha256 = compute_digest_bytes(payload, "sha256")
    mirrors = [MirrorEndpoint(name="mirror_1", url="https://m1.example.invalid/depot")]
    cache: dict[tuple[str, str], MirrorCacheEntry] = {}
    seen_if_none_match: list[str | None] = []

    def _transport(mirror: MirrorEndpoint, uri: str, headers: Mapping[str, str]) -> MirrorResponse:
        del mirror, uri
        inm = headers.get("If-None-Match")
        seen_if_none_match.append(inm)
        if inm == '"etag-abc"':
            return MirrorResponse(status_code=304, payload_bytes=None, etag='"etag-abc"')
        return MirrorResponse(status_code=200, payload_bytes=payload, etag='"etag-abc"')

    first = resolve_with_mirror_quorum(
        "depot://library/cached@1.0.0",
        mirrors,
        transport=_transport,
        expected_digest=sha256,
        cache=cache,
    )
    assert first.from_cache is False
    assert first.etag == '"etag-abc"'

    second = resolve_with_mirror_quorum(
        "depot://library/cached@1.0.0",
        mirrors,
        transport=_transport,
        expected_digest=sha256,
        cache=cache,
    )
    assert second.from_cache is True
    assert second.payload_bytes == payload
    assert second.digest == sha256
    assert seen_if_none_match == [None, '"etag-abc"']


def test_429_retry_after_backoff_respects_sleep_fn() -> None:
    payload = b'{"rate_limited":"recovered"}\n'
    sha256 = compute_digest_bytes(payload, "sha256")
    mirrors = [MirrorEndpoint(name="mirror_1", url="https://m1.example.invalid/depot")]
    sleeps: list[float] = []
    calls = 0

    def _transport(mirror: MirrorEndpoint, uri: str, headers: Mapping[str, str]) -> MirrorResponse:
        nonlocal calls
        del mirror, uri, headers
        calls += 1
        if calls == 1:
            return MirrorResponse(status_code=429, headers={"Retry-After": "1.5"})
        return MirrorResponse(status_code=200, payload_bytes=payload)

    assert parse_retry_after({"retry-after": "3"}) == 3.0
    result = resolve_with_mirror_quorum(
        "depot://library/rl@1.0.0",
        mirrors,
        transport=_transport,
        expected_digest=sha256,
        sleep_fn=sleeps.append,
    )
    assert result.mirror_used == "mirror_1"
    assert sleeps == [1.5]
    assert calls == 2


def test_multi_mirror_quorum_agreement_and_disagreement() -> None:
    payload_a = b'{"v":1}\n'
    payload_b = b'{"v":2}\n'
    mirrors = [
        MirrorEndpoint(name="mirror_1", url="https://m1.example.invalid/depot"),
        MirrorEndpoint(name="mirror_2", url="https://m2.example.invalid/depot"),
    ]

    agree_result = resolve_with_mirror_quorum(
        "depot://library/q@1.0.0",
        mirrors,
        transport=lambda m, u, h: MirrorResponse(status_code=200, payload_bytes=payload_a),
        expected_digest=None,
        require_pinned=False,
        quorum=2,
    )
    assert agree_result.quorum_mirrors == ("mirror_1", "mirror_2")
    assert agree_result.digest == compute_digest_bytes(payload_a, "sha256")

    def _disagree(mirror: MirrorEndpoint, uri: str, headers: Mapping[str, str]) -> MirrorResponse:
        del uri, headers
        data = payload_a if mirror.name == "mirror_1" else payload_b
        return MirrorResponse(status_code=200, payload_bytes=data)

    with pytest.raises(DigestMismatchError, match="disagreement"):
        resolve_with_mirror_quorum(
            "depot://library/q@1.0.0",
            mirrors,
            transport=_disagree,
            expected_digest=None,
            require_pinned=False,
            quorum=2,
        )

    with pytest.raises(MirrorQuorumError, match="quorum"):
        resolve_with_mirror_quorum(
            "depot://library/q@1.0.0",
            [mirrors[0]],
            transport=lambda m, u, h: MirrorResponse(status_code=200, payload_bytes=payload_a),
            expected_digest=None,
            require_pinned=False,
            quorum=2,
        )


def test_lockfile_resolver_integration_with_mirrors(tmp_path: Path) -> None:
    lockfile = tmp_path / "depot.lock.json"
    payload = b'{"name":"fed","version":"1.0.0"}\n'
    sources = [
        FederatedSource(name="mirror_1", source_type="enterprise_mirror", location="https://m1.example.invalid"),
        FederatedSource(name="mirror_2", source_type="official_index", location="https://m2.example.invalid"),
    ]

    def _transport(mirror: MirrorEndpoint, uri: str, headers: Mapping[str, str]) -> MirrorResponse:
        del uri, headers
        if mirror.name == "mirror_1":
            return MirrorResponse(status_code=503)
        return MirrorResponse(status_code=200, payload_bytes=payload)

    receipt = resolve_depot_uri(
        "depot://library/fed@1.0.0",
        lockfile_path=lockfile,
        sources=sources,
        mirror_transport=_transport,
    )
    assert receipt.mirror_used == "mirror_2"
    assert receipt.sha256 == compute_digest_bytes(payload, "sha256")
    assert lockfile.is_file()
