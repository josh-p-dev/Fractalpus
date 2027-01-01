"""Pure-stdlib read-only inbound auto-refresh puller for public Smartscript-Depot packs.

HARD INVARIANT: Strictly read-only inbound. Only ``GET`` and ``HEAD`` HTTP methods
are permitted; any other method raises :class:`ValueError`.
"""

from __future__ import annotations

import json
import os
import stat
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.depot.depot_registry import (
    DepotManifest,
    DepotPackEntry,
    DepotRegistry,
    DepotRegistryError,
)
from fractalpus.depot.depot_store import (
    DepotStore,
    _atomic_write_bytes,
    _atomic_write_json,
    _safe_pack_dir_name,
)
from fractalpus.depot.depot_verifier import (
    DepotVerificationError,
    compute_sha256,
    verify_manifest_signature,
    verify_pack,
)

ALLOWED_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD"})
DEFAULT_TIMEOUT_SEC: float = 15.0
DEFAULT_USER_AGENT: str = "fractalpus-depot-inbound-refresh/1.0"
DEFAULT_STATE_FILENAME: str = "refresh_state.json"

__all__ = [
    "ALLOWED_HTTP_METHODS",
    "DEFAULT_STATE_FILENAME",
    "DEFAULT_TIMEOUT_SEC",
    "DEFAULT_USER_AGENT",
    "InboundRefreshConfig",
    "InboundRefreshResult",
    "fetch_readonly_url",
    "refresh_federated_cross_org",
    "refresh_inbound_depot",
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_readonly_method(method: str) -> str:
    normalized = str(method or "").strip().upper()
    if normalized not in ALLOWED_HTTP_METHODS:
        raise ValueError(
            f"Outbound HTTP method {method!r} is forbidden by read-only inbound policy; "
            f"only {sorted(ALLOWED_HTTP_METHODS)} are allowed"
        )
    return normalized


def _validate_http_url(url: str) -> str:
    cleaned = str(url or "").strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Depot inbound URL must be http(s) with a host: {url!r}")
    return cleaned


def _make_writable(path: Path) -> None:
    if not path.exists():
        return
    try:
        mode = path.stat().st_mode
        os.chmod(path, mode | stat.S_IWUSR)
    except OSError:
        pass


def _make_readonly(path: Path) -> None:
    if not path.exists():
        return
    try:
        if os.name == "nt":
            os.chmod(path, stat.S_IREAD)
        else:
            os.chmod(path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    except OSError:
        pass


def _atomic_write_readonly_bytes(path: Path, data: bytes) -> None:
    _make_writable(path)
    _atomic_write_bytes(path, data)
    _make_readonly(path)


def _atomic_write_readonly_json(path: Path, payload: Any) -> None:
    _make_writable(path)
    _atomic_write_json(path, payload)
    _make_readonly(path)


def fetch_readonly_url(
    url: str,
    *,
    method: str = "GET",
    etag: str | None = None,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    user_agent: str = DEFAULT_USER_AGENT,
) -> tuple[int, dict[str, str], bytes]:
    """Fetch *url* using strictly read-only HTTP (``GET``/``HEAD`` only).

    Returns ``(status_code, lowercased_headers, body_bytes)``.
    HTTP 304 Not Modified is returned cleanly as ``(304, headers, b"")``.
    """
    safe_method = _validate_readonly_method(method)
    safe_url = _validate_http_url(url)

    headers: dict[str, str] = {"User-Agent": user_agent}
    if etag:
        headers["If-None-Match"] = etag

    request = urllib.request.Request(safe_url, headers=headers, method=safe_method)
    try:
        with urllib.request.urlopen(request, timeout=timeout_sec) as response:
            status = int(getattr(response, "status", 200))
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
            body = b"" if safe_method == "HEAD" else response.read()
            return status, resp_headers, body
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        if exc.code == 304:
            return 304, resp_headers, b""
        raise


@dataclass(frozen=True)
class InboundRefreshConfig:
    """Configuration for read-only inbound auto-refresh from Smartscript-Depot."""

    manifest_url: str
    cache_dir: Path
    timeout_sec: float = DEFAULT_TIMEOUT_SEC
    trusted_keys: Mapping[str, bytes | str] | None = None
    signature_secret: bytes | str | None = None
    public_key: bytes | str | None = None
    require_signature: bool = False
    verify_shell_patterns: bool = True
    user_agent: str = DEFAULT_USER_AGENT
    method: str = "GET"

    def __post_init__(self) -> None:
        _validate_readonly_method(self.method)
        object.__setattr__(self, "cache_dir", Path(self.cache_dir))


@dataclass(frozen=True)
class InboundRefreshResult:
    """Outcome summary of a single inbound Depot refresh cycle."""

    ok: bool
    status: str
    manifest_url: str
    etag: str | None = None
    packs_updated: int = 0
    packs_skipped: int = 0
    packs_failed: int = 0
    reason: str = "ok"
    errors: tuple[str, ...] = ()
    checked_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "manifest_url": self.manifest_url,
            "etag": self.etag,
            "packs_updated": self.packs_updated,
            "packs_skipped": self.packs_skipped,
            "packs_failed": self.packs_failed,
            "reason": self.reason,
            "errors": list(self.errors),
            "checked_at": self.checked_at,
        }


def _load_refresh_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return {}


def _save_refresh_state(state_path: Path, state: dict[str, Any]) -> None:
    _atomic_write_json(state_path, state)


def _resolve_pack_payload(
    entry: DepotPackEntry,
    manifest_url: str,
    *,
    prev_etag: str | None,
    timeout_sec: float,
    user_agent: str,
    fetcher: Callable[..., tuple[int, dict[str, str], bytes]],
) -> tuple[str, bytes | None, str | None]:
    """Return ``(status, payload_bytes_or_none, new_etag_or_none)``."""
    if entry.payload_path:
        raw_path = entry.payload_path.strip()
        if raw_path.startswith(("http://", "https://")):
            target_url = raw_path
        else:
            target_url = urllib.parse.urljoin(manifest_url, raw_path)
        status, headers, body = fetcher(
            target_url,
            method="GET",
            etag=prev_etag,
            timeout_sec=timeout_sec,
            user_agent=user_agent,
        )
        new_etag = headers.get("etag")
        if status == 304:
            return "not_modified", None, new_etag or prev_etag
        if status != 200:
            raise OSError(f"Unexpected HTTP {status} fetching pack {entry.pack_id}")
        return "fetched", body, new_etag

    if entry.payload_content is not None:
        registry = DepotRegistry()
        return "fetched", registry.load_payload(entry), None

    raise DepotRegistryError(f"No payload_path or payload_content for {entry.pack_id}")


def refresh_inbound_depot(
    config: InboundRefreshConfig,
    *,
    fetcher: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
) -> InboundRefreshResult:
    """Pull, verify, and atomically cache vetted public Smartscript-Depot packs.

    Never overwrites a previously valid cached pack when verification fails.
    """
    http_fetch = fetcher or fetch_readonly_url
    method = _validate_readonly_method(config.method)
    store = DepotStore(root=config.cache_dir)
    state_path = config.cache_dir / DEFAULT_STATE_FILENAME
    state = _load_refresh_state(state_path)
    prev_etag = state.get("etag") if isinstance(state.get("etag"), str) else None
    pack_etags_raw = state.get("pack_etags")
    pack_etags: dict[str, str] = (
        {str(k): str(v) for k, v in pack_etags_raw.items()}
        if isinstance(pack_etags_raw, dict)
        else {}
    )
    checked_at = _now_iso()

    try:
        status_code, headers, body = http_fetch(
            config.manifest_url,
            method=method,
            etag=prev_etag,
            timeout_sec=config.timeout_sec,
            user_agent=config.user_agent,
        )
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - fail closed on network/fetch failure
        return InboundRefreshResult(
            ok=False,
            status="failed",
            manifest_url=config.manifest_url,
            etag=prev_etag,
            reason="fetch_error",
            errors=(str(exc),),
            checked_at=checked_at,
        )

    resp_etag = headers.get("etag") or prev_etag
    if status_code == 304:
        state["last_checked_at"] = checked_at
        if state_path.parent.exists():
            _save_refresh_state(state_path, state)
        return InboundRefreshResult(
            ok=True,
            status="not_modified",
            manifest_url=config.manifest_url,
            etag=resp_etag,
            reason="not_modified",
            checked_at=checked_at,
        )

    if status_code != 200:
        return InboundRefreshResult(
            ok=False,
            status="failed",
            manifest_url=config.manifest_url,
            etag=prev_etag,
            reason=f"http_{status_code}",
            errors=(f"Manifest fetch returned HTTP {status_code}",),
            checked_at=checked_at,
        )

    try:
        manifest_data = json.loads(body.decode("utf-8"))
        if not isinstance(manifest_data, Mapping):
            raise DepotRegistryError("Manifest JSON must be an object")
        manifest = DepotManifest.from_dict(manifest_data, source=config.manifest_url)
    except (UnicodeDecodeError, json.JSONDecodeError, DepotRegistryError) as exc:
        return InboundRefreshResult(
            ok=False,
            status="failed",
            manifest_url=config.manifest_url,
            etag=prev_etag,
            reason="invalid_manifest",
            errors=(str(exc),),
            checked_at=checked_at,
        )

    if config.require_signature or manifest.signature is not None:
        sig_result = verify_manifest_signature(
            manifest_data,
            secret=config.signature_secret,
            trusted_keys=config.trusted_keys,
            public_key=config.public_key,
            require_signature=config.require_signature,
            pack_id=manifest.name,
        )
        if not sig_result.ok:
            return InboundRefreshResult(
                ok=False,
                status="failed",
                manifest_url=config.manifest_url,
                etag=prev_etag,
                reason=sig_result.reason,
                errors=(f"Manifest signature failed: {sig_result.reason}",),
                checked_at=checked_at,
            )

    packs_updated = 0
    packs_skipped = 0
    packs_failed = 0
    errors: list[str] = []
    updated_etags = dict(pack_etags)

    for entry in manifest.packs:
        pack_dir = store.packs_dir / _safe_pack_dir_name(entry.pack_id)
        payload_path = pack_dir / "payload.bin"
        record_path = pack_dir / "record.json"
        prev_pack_etag = pack_etags.get(entry.pack_id)

        try:
            fetch_status, payload, new_pack_etag = _resolve_pack_payload(
                entry,
                config.manifest_url,
                prev_etag=prev_pack_etag if payload_path.is_file() else None,
                timeout_sec=config.timeout_sec,
                user_agent=config.user_agent,
                fetcher=http_fetch,
            )
        except Exception as exc:  # noqa: BLE001 - isolate per-pack fetch error
            packs_failed += 1
            errors.append(f"{entry.pack_id}: fetch failed: {exc}")
            continue

        if fetch_status == "not_modified":
            packs_skipped += 1
            if new_pack_etag:
                updated_etags[entry.pack_id] = new_pack_etag
            continue

        if payload is None:
            packs_failed += 1
            errors.append(f"{entry.pack_id}: empty payload")
            continue

        # Skip rewrite if cached payload already matches expected digest verbatim.
        if (
            entry.sha256
            and payload_path.is_file()
            and compute_sha256(payload) == entry.sha256.lower()
            and compute_sha256(payload_path) == entry.sha256.lower()
        ):
            packs_skipped += 1
            if new_pack_etag:
                updated_etags[entry.pack_id] = new_pack_etag
            continue

        try:
            verdict = verify_pack(
                payload,
                expected_sha256=entry.sha256,
                require_hash=True,
                pack_id=entry.pack_id,
                manifest=entry.to_dict(),
                signature=entry.signature,
                signature_secret=config.signature_secret,
                trusted_keys=config.trusted_keys,
                public_key=config.public_key,
                signature_alg=entry.signature_alg,
                signer=entry.signer,
                require_signed=config.require_signature,
                check_shell_patterns=config.verify_shell_patterns,
            )
        except DepotVerificationError as exc:
            packs_failed += 1
            errors.append(f"{entry.pack_id}: {exc}")
            continue

        if not verdict.ok:
            packs_failed += 1
            errors.append(f"{entry.pack_id}: verification failed ({verdict.reason})")
            continue

        record = {
            "pack_id": entry.pack_id,
            "ref": f"{entry.pack_id}@sha256:{verdict.sha256}",
            "sha256": verdict.sha256,
            "payload_path": str(payload_path),
            "installed_at": checked_at,
            "metadata": {
                **entry.metadata,
                "namespace": entry.namespace,
                "name": entry.name,
                "version": entry.version,
            },
        }
        _atomic_write_readonly_bytes(payload_path, payload)
        _atomic_write_readonly_json(record_path, record)

        if new_pack_etag:
            updated_etags[entry.pack_id] = new_pack_etag
        packs_updated += 1

    new_state: dict[str, Any] = {
        "manifest_url": config.manifest_url,
        "pack_etags": updated_etags,
        "last_checked_at": checked_at,
        "last_refresh_at": checked_at if packs_failed == 0 else state.get("last_refresh_at"),
    }
    if packs_failed == 0 and resp_etag:
        new_state["etag"] = resp_etag
    elif prev_etag:
        new_state["etag"] = prev_etag

    _save_refresh_state(state_path, new_state)

    if packs_failed > 0:
        return InboundRefreshResult(
            ok=False,
            status="failed",
            manifest_url=config.manifest_url,
            etag=new_state.get("etag"),
            packs_updated=packs_updated,
            packs_skipped=packs_skipped,
            packs_failed=packs_failed,
            reason="pack_verification_failed",
            errors=tuple(errors),
            checked_at=checked_at,
        )

    return InboundRefreshResult(
        ok=True,
        status="updated" if packs_updated > 0 else "not_modified",
        manifest_url=config.manifest_url,
        etag=new_state.get("etag"),
        packs_updated=packs_updated,
        packs_skipped=packs_skipped,
        packs_failed=0,
        reason="ok",
        checked_at=checked_at,
    )


def refresh_federated_cross_org(
    config: Any,
    *,
    fetcher: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
) -> Any:
    """Delegate cross-org federated discovery sync through the read-only inbound refresh surface."""
    from fractalpus.depot.cross_org_discovery_sync import sync_cross_org_catalogs

    return sync_cross_org_catalogs(config, fetcher=fetcher or fetch_readonly_url)
