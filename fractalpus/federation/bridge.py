"""Unified publish/pull bridge for scars and executable SmartScripts."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from fractalpus.federation.airlock import assert_bucket_a_airlock
from fractalpus.federation.consent import require_explicit_consent
from fractalpus.federation_v2.hub import (
    compute_content_hash,
    publish_item,
    pull_items,
    query_local_memory,
)
from fractalpus.federation_v2.types import (
    IntegrityError,
    PublishReceipt,
    PullReport,
)

_METADATA_KEYS: frozenset[str] = frozenset({"imported_at", "provenance"})
_ALLOWED_SCRIPT_LANGUAGES: frozenset[str] = frozenset({"python"})


@dataclass(frozen=True)
class SmartScriptExecutionReceipt:
    """Receipt returned after executing an imported federated SmartScript."""

    ok: bool
    smartscript_id: str
    title: str
    content_hash: str
    returncode: int
    stdout: str
    stderr: str
    elapsed_ms: float
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "smartscript_id": self.smartscript_id,
            "title": self.title,
            "content_hash": self.content_hash,
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "elapsed_ms": self.elapsed_ms,
            "error": self.error,
        }


def publish_scar(
    repo_path: str | Path,
    *,
    title: str,
    summary: str,
    fix: str = "",
    symptom: str = "",
    tags: Sequence[str] = (),
    verified_receipt: dict[str, Any] | str | None = None,
    hub_dir: str | Path | None = None,
    airgap: bool = False,
    forbidden_identifiers: Iterable[str] = (),
    global_consent_path: str | Path | None = None,
    consent_receipt: Mapping[str, Any] | None = None,
    peer_repo: str | Path | None = None,
    pack_sha256: str | None = None,
    ttl_days: int = 30,
) -> PublishReceipt:
    """Consent-gate, airlock-scan, and publish a sanitized engineering scar."""
    require_explicit_consent(
        repo_path,
        operation="publish_scar",
        hub_dir=hub_dir,
        airgap=airgap,
        global_consent_path=global_consent_path,
        consent_receipt=consent_receipt,
        peer_repo=peer_repo,
        pack_sha256=pack_sha256,
    )
    receipt_meta: dict[str, Any] | str = (
        verified_receipt
        if verified_receipt is not None
        else {"verified": True, "kind": "scar", "source": "local_verified"}
    )
    item: dict[str, Any] = {
        "kind": "scar",
        "title": title,
        "payload": {
            "summary": summary,
            "fix": fix,
            "symptom": symptom,
        },
        "tags": list(tags),
        "verified_receipt": receipt_meta,
    }
    assert_bucket_a_airlock(
        item,
        stage="publish",
        forbidden_identifiers=forbidden_identifiers,
        source_repo_path=repo_path,
    )
    return publish_item(
        repo_path,
        item,
        hub_dir=hub_dir,
        airgap=airgap,
        ttl_days=ttl_days,
        forbidden_identifiers=forbidden_identifiers,
    )


def publish_smartscript(
    repo_path: str | Path,
    *,
    smartscript_id: str,
    title: str,
    script_body: str,
    language: str = "python",
    description: str = "",
    tags: Sequence[str] = (),
    verified_receipt: dict[str, Any] | str | None = None,
    hub_dir: str | Path | None = None,
    airgap: bool = False,
    forbidden_identifiers: Iterable[str] = (),
    global_consent_path: str | Path | None = None,
    consent_receipt: Mapping[str, Any] | None = None,
    peer_repo: str | Path | None = None,
    pack_sha256: str | None = None,
    ttl_days: int = 30,
) -> PublishReceipt:
    """Validate, consent-gate, airlock-scan, and publish a federated SmartScript."""
    if not isinstance(smartscript_id, str) or not smartscript_id.strip():
        raise IntegrityError("smartscript_id must be a non-empty string.")
    if not isinstance(title, str) or not title.strip():
        raise IntegrityError("title must be a non-empty string.")
    if not isinstance(script_body, str) or not script_body.strip():
        raise IntegrityError("script_body must be a non-empty string.")
    if language not in _ALLOWED_SCRIPT_LANGUAGES:
        raise IntegrityError(
            f"Unsupported SmartScript language {language!r}; expected one of {sorted(_ALLOWED_SCRIPT_LANGUAGES)}."
        )

    require_explicit_consent(
        repo_path,
        operation="publish_smartscript",
        hub_dir=hub_dir,
        airgap=airgap,
        global_consent_path=global_consent_path,
        consent_receipt=consent_receipt,
        peer_repo=peer_repo,
        pack_sha256=pack_sha256,
    )
    receipt_meta: dict[str, Any] | str = (
        verified_receipt
        if verified_receipt is not None
        else {"verified": True, "kind": "smartscript", "source": "local_verified"}
    )
    item: dict[str, Any] = {
        "kind": "smartscript",
        "title": title.strip(),
        "payload": {
            "smartscript_id": smartscript_id.strip(),
            "language": language,
            "description": description,
            "script_body": script_body,
        },
        "tags": list(tags),
        "verified_receipt": receipt_meta,
    }
    assert_bucket_a_airlock(
        item,
        stage="publish",
        forbidden_identifiers=forbidden_identifiers,
        source_repo_path=repo_path,
    )
    return publish_item(
        repo_path,
        item,
        hub_dir=hub_dir,
        airgap=airgap,
        ttl_days=ttl_days,
        forbidden_identifiers=forbidden_identifiers,
    )


def pull_federated(
    repo_path: str | Path,
    *,
    hub_dir: str | Path | None = None,
    kinds: Iterable[str] | str | None = None,
    airgap: bool = False,
    forbidden_identifiers: Iterable[str] = (),
    global_consent_path: str | Path | None = None,
    now_utc: datetime | None = None,
) -> PullReport:
    """Consent-gate and pull sanitized items from the local federation hub."""
    require_explicit_consent(
        repo_path,
        operation="pull",
        hub_dir=hub_dir,
        airgap=airgap,
        global_consent_path=global_consent_path,
    )
    return pull_items(
        repo_path,
        hub_dir=hub_dir,
        kinds=kinds,
        airgap=airgap,
        now_utc=now_utc,
        forbidden_identifiers=forbidden_identifiers,
    )


def list_imported_scars(
    repo_path: str | Path,
    query: str = "",
    *,
    include_expired: bool = False,
) -> list[dict[str, Any]]:
    """List imported engineering scars in *repo_path*."""
    return query_local_memory(
        repo_path,
        query,
        kind="scar",
        include_expired=include_expired,
    )


def list_imported_smartscripts(
    repo_path: str | Path,
    query: str = "",
    *,
    include_expired: bool = False,
) -> list[dict[str, Any]]:
    """List imported SmartScripts in *repo_path*."""
    return query_local_memory(
        repo_path,
        query,
        kind="smartscript",
        include_expired=include_expired,
    )


def execute_imported_smartscript(
    repo_path: str | Path,
    smartscript_id_or_title: str,
    *,
    args: Sequence[str] = (),
    timeout_s: float = 30.0,
    airgap: bool = False,
    forbidden_identifiers: Iterable[str] = (),
    global_consent_path: str | Path | None = None,
    consent_receipt: Mapping[str, Any] | None = None,
    peer_repo: str | Path | None = None,
    pack_sha256: str | None = None,
) -> SmartScriptExecutionReceipt:
    """Verify integrity, re-scan airlock, and execute an imported Python SmartScript."""
    require_explicit_consent(
        repo_path,
        operation="execute_smartscript",
        airgap=airgap,
        global_consent_path=global_consent_path,
        consent_receipt=consent_receipt,
        peer_repo=peer_repo,
        pack_sha256=pack_sha256,
    )

    target_key = str(smartscript_id_or_title).strip()
    candidates = list_imported_smartscripts(repo_path, include_expired=False)
    matched: dict[str, Any] | None = None
    for rec in candidates:
        payload = rec.get("payload")
        sid = payload.get("smartscript_id") if isinstance(payload, dict) else None
        if sid == target_key or rec.get("title") == target_key:
            matched = rec
            break

    if matched is None:
        raise LookupError(f"Imported SmartScript not found: {target_key!r}")

    expected_hash = str(matched.get("content_hash") or "")
    unsigned_body = {
        k: v
        for k, v in matched.items()
        if k != "content_hash" and k not in _METADATA_KEYS
    }
    actual_hash = compute_content_hash(unsigned_body)
    if not expected_hash or actual_hash != expected_hash:
        raise IntegrityError("Imported SmartScript failed content_hash integrity verification.")

    assert_bucket_a_airlock(
        matched,
        stage="execute",
        forbidden_identifiers=forbidden_identifiers,
        source_repo_path=repo_path,
    )

    payload = matched.get("payload")
    if not isinstance(payload, dict):
        raise IntegrityError("Imported SmartScript payload must be a JSON object.")
    language = str(payload.get("language") or "python")
    if language not in _ALLOWED_SCRIPT_LANGUAGES:
        raise IntegrityError(
            f"Unsupported SmartScript language {language!r}; expected one of {sorted(_ALLOWED_SCRIPT_LANGUAGES)}."
        )
    script_body = payload.get("script_body")
    if not isinstance(script_body, str) or not script_body.strip():
        raise IntegrityError("Imported SmartScript script_body must be a non-empty string.")

    smartscript_id = str(payload.get("smartscript_id") or "")
    title = str(matched.get("title") or "")
    cwd = str(Path(repo_path).resolve())

    t0 = time.perf_counter()
    try:
        with tempfile.TemporaryDirectory(prefix="fractalpus-smartscript-") as tmp_dir:
            script_path = Path(tmp_dir) / "script.py"
            script_path.write_text(script_body, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(script_path), *[str(a) for a in args]],
                check=False,
                cwd=cwd,
                shell=False,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return SmartScriptExecutionReceipt(
            ok=proc.returncode == 0,
            smartscript_id=smartscript_id,
            title=title,
            content_hash=expected_hash,
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            elapsed_ms=elapsed_ms,
            error=None if proc.returncode == 0 else f"exit_code:{proc.returncode}",
        )
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        stdout_val = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout.decode("utf-8", errors="ignore") if exc.stdout else "")
        stderr_val = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr.decode("utf-8", errors="ignore") if exc.stderr else "")
        return SmartScriptExecutionReceipt(
            ok=False,
            smartscript_id=smartscript_id,
            title=title,
            content_hash=expected_hash,
            returncode=-1,
            stdout=stdout_val,
            stderr=stderr_val,
            elapsed_ms=elapsed_ms,
            error=f"timeout:{timeout_s}s",
        )


__all__ = [
    "SmartScriptExecutionReceipt",
    "execute_imported_smartscript",
    "list_imported_scars",
    "list_imported_smartscripts",
    "publish_scar",
    "publish_smartscript",
    "pull_federated",
]
