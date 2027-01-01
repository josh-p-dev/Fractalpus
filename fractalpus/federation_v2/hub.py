"""Local hub storage, consent, airgap enforcement, and publish/pull for Federation v2."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.federation_v2.sanitizer import (
    collect_auto_forbidden_identifiers,
)
from fractalpus.federation_v2.tenant_isolation_guard import (
    assert_tenant_isolated,
)
from fractalpus.federation_v2.types import (
    AIRGAP_ENV,
    DEFAULT_HUB_DIR,
    HUB_DIR_ENV,
    SCHEMA_VERSION,
    VALID_KINDS,
    AirgapBlockedError,
    BucketAViolationError,
    ConsentRequiredError,
    FederatedItem,
    HubStatus,
    IntegrityError,
    PublishReceipt,
    PullReport,
)

_HEX64_CHARS = frozenset("0123456789abcdef")


def _parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return False


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return _ensure_utc(dt).isoformat().replace("+00:00", "Z")


def _parse_utc(raw: str) -> datetime:
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    return _ensure_utc(parsed)


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize ``obj`` deterministically as UTF-8 canonical JSON bytes."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def compute_content_hash(unsigned_body: dict[str, Any]) -> str:
    """Compute SHA-256 hex digest of an unsigned federated item body."""
    return hashlib.sha256(canonical_json_bytes(unsigned_body)).hexdigest()


def compute_repo_hash(repo_path: str | Path) -> str:
    """Compute SHA-256 hex digest of a normalized canonical repository path."""
    resolved = str(Path(repo_path).resolve()).replace("\\", "/").lower()
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()


def resolve_hub_dir(hub_dir: str | Path | None = None) -> Path:
    """Resolve federation hub directory: explicit arg -> env var -> default."""
    if hub_dir is not None and str(hub_dir).strip():
        return Path(hub_dir).expanduser()
    env_val = os.environ.get(HUB_DIR_ENV, "").strip()
    if env_val:
        return Path(env_val).expanduser()
    return DEFAULT_HUB_DIR


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def check_airgap_mode(
    *,
    repo_path: str | Path | None = None,
    hub_dir: str | Path | None = None,
    cli_airgap: bool = False,
) -> tuple[bool, str]:
    """Check whether airgap mode blocks federation operations.

    Checks ``cli_airgap``, ``FRACTALPUS_AIRGAP_MODE``, repo ``.ops/fractalpus.json``,
    and finally hub ``config.json`` (only if not already blocked by cli/env/repo).
    """
    if cli_airgap:
        return True, "cli"

    env_raw = os.environ.get(AIRGAP_ENV, "").strip()
    if env_raw and _parse_bool(env_raw):
        return True, "env"

    if repo_path is not None:
        repo_cfg = _read_json_file(Path(repo_path) / ".ops" / "fractalpus.json")
        if _parse_bool(repo_cfg.get("airgap_mode")):
            return True, "repo_config"
        fed_cfg = repo_cfg.get("federation")
        if isinstance(fed_cfg, dict) and _parse_bool(fed_cfg.get("airgap_mode")):
            return True, "repo_config"

    resolved_hub = resolve_hub_dir(hub_dir)
    hub_cfg = _read_json_file(resolved_hub / "config.json")
    if _parse_bool(hub_cfg.get("airgap_mode")):
        return True, "hub_config"

    return False, "none"


def _consent_path(repo_path: str | Path) -> Path:
    return Path(repo_path) / ".ops" / "federation_v2" / "consent.json"


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    records.append(parsed)
    except OSError:
        return []
    return records


def opt_in_federation(
    repo_path: str | Path,
    *,
    enabled: bool = True,
    forbidden_identifiers: Iterable[str] = (),
) -> Path:
    """Write repository federation opt-in consent to ``<repo>/.ops/federation_v2/consent.json``."""
    repo = Path(repo_path)
    target = _consent_path(repo)
    cleaned_forbidden = sorted({str(x).strip() for x in forbidden_identifiers if str(x).strip()})
    payload = {
        "schema_version": SCHEMA_VERSION,
        "opted_in": bool(enabled),
        "updated_at": _format_utc(datetime.now(timezone.utc)),
        "forbidden_identifiers": cleaned_forbidden,
    }
    _atomic_write_bytes(target, canonical_json_bytes(payload))
    return target


def is_repo_opted_in(repo_path: str | Path) -> bool:
    """Return True if the repository explicitly opted into federation."""
    repo = Path(repo_path)
    consent = _read_json_file(_consent_path(repo))
    if "opted_in" in consent:
        return _parse_bool(consent.get("opted_in"))
    repo_cfg = _read_json_file(repo / ".ops" / "fractalpus.json")
    fed_cfg = repo_cfg.get("federation")
    return isinstance(fed_cfg, dict) and (
        _parse_bool(fed_cfg.get("opt_in")) or _parse_bool(fed_cfg.get("enabled"))
    )


def _collect_all_forbidden(
    repo_path: str | Path | None,
    caller_forbidden: Iterable[str],
) -> list[str]:
    merged: list[str] = [str(x).strip() for x in caller_forbidden if str(x).strip()]
    if repo_path is not None:
        repo = Path(repo_path)
        merged.extend(collect_auto_forbidden_identifiers(repo))
        consent = _read_json_file(_consent_path(repo))
        c_list = consent.get("forbidden_identifiers")
        if isinstance(c_list, list):
            merged.extend(str(x).strip() for x in c_list if str(x).strip())
        repo_cfg = _read_json_file(repo / ".ops" / "fractalpus.json")
        fed_cfg = repo_cfg.get("federation")
        if isinstance(fed_cfg, dict):
            f_list = fed_cfg.get("forbidden_identifiers")
            if isinstance(f_list, list):
                merged.extend(str(x).strip() for x in f_list if str(x).strip())
    deduped: list[str] = []
    seen: set[str] = set()
    for term in merged:
        low = term.lower()
        if low in seen:
            continue
        seen.add(low)
        deduped.append(term)
    return deduped


def _normalize_verified_receipt(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        if not raw:
            raise IntegrityError("verified_receipt must be a non-empty object.")
        return raw
    if isinstance(raw, str) and raw.strip():
        return {"receipt": raw.strip()}
    raise IntegrityError("verified_receipt is required and must be a non-empty dict or string.")


def _validate_item_dict(data: dict[str, Any], *, expected_stem: str | None = None) -> FederatedItem:
    item = FederatedItem.from_dict(data)
    if item.schema_version != SCHEMA_VERSION:
        raise IntegrityError(
            f"Unsupported schema_version '{item.schema_version}'; expected '{SCHEMA_VERSION}'."
        )
    if item.kind not in VALID_KINDS:
        raise IntegrityError(f"Invalid item kind '{item.kind}'; expected one of {VALID_KINDS}.")
    if not item.content_hash or len(item.content_hash) != 64 or not set(item.content_hash).issubset(_HEX64_CHARS):
        raise IntegrityError("content_hash must be a 64-character lowercase SHA-256 hex digest.")
    if expected_stem is not None and expected_stem != item.content_hash:
        raise IntegrityError("Filename stem does not match item content_hash.")
    recomputed = compute_content_hash(item.unsigned_body())
    if recomputed != item.content_hash:
        raise IntegrityError("content_hash verification failed (digest mismatch).")
    # Validate timestamps are parseable ISO-8601.
    try:
        _parse_utc(item.published_at)
        _parse_utc(item.expiry)
    except ValueError as exc:
        raise IntegrityError(f"Invalid timestamp format: {exc}") from exc
    return item


def _check_local_airgap_only(
    *,
    repo_path: str | Path | None = None,
    cli_airgap: bool = False,
) -> tuple[bool, str]:
    """Check cli/env/repo airgap sources without touching the hub directory."""
    if cli_airgap:
        return True, "cli"
    env_raw = os.environ.get(AIRGAP_ENV, "").strip()
    if env_raw and _parse_bool(env_raw):
        return True, "env"
    if repo_path is not None:
        repo_cfg = _read_json_file(Path(repo_path) / ".ops" / "fractalpus.json")
        if _parse_bool(repo_cfg.get("airgap_mode")):
            return True, "repo_config"
        fed_cfg = repo_cfg.get("federation")
        if isinstance(fed_cfg, dict) and _parse_bool(fed_cfg.get("airgap_mode")):
            return True, "repo_config"
    return False, "none"


def publish_item(
    repo_path: str | Path,
    item: dict[str, Any] | FederatedItem,
    *,
    hub_dir: str | Path | None = None,
    airgap: bool = False,
    ttl_days: int = 30,
    forbidden_identifiers: Iterable[str] = (),
    now_utc: datetime | None = None,
) -> PublishReceipt:
    """Sanitize and atomically publish a Bucket-A epistemic item to the local hub."""
    # Airgap check FIRST with ZERO hub I/O when blocked by cli/env/repo.
    blocked, source = _check_local_airgap_only(repo_path=repo_path, cli_airgap=airgap)
    if blocked:
        raise AirgapBlockedError("publish", source)

    resolved_hub = resolve_hub_dir(hub_dir)
    hub_cfg = _read_json_file(resolved_hub / "config.json")
    if _parse_bool(hub_cfg.get("airgap_mode")):
        raise AirgapBlockedError("publish", "hub_config")

    repo = Path(repo_path)
    if not is_repo_opted_in(repo):
        raise ConsentRequiredError("publish", repo)

    raw: dict[str, Any] = item.to_dict() if isinstance(item, FederatedItem) else dict(item)
    kind = str(raw.get("kind", "")).strip()
    if kind not in VALID_KINDS:
        raise IntegrityError(f"Invalid item kind '{kind}'; expected one of {VALID_KINDS}.")

    title = str(raw.get("title", "")).strip()
    if not title:
        raise IntegrityError("Item title must be a non-empty string.")

    payload = raw.get("payload")
    if not isinstance(payload, dict):
        raise IntegrityError("Item payload must be a JSON object.")

    verified_receipt = _normalize_verified_receipt(raw.get("verified_receipt"))

    tags_raw = raw.get("tags", ())
    if isinstance(tags_raw, (list, tuple)):
        tags = tuple(str(t) for t in tags_raw)
    else:
        raise IntegrityError("Item tags must be a list of strings.")

    now = _ensure_utc(now_utc)
    published_at = str(raw.get("published_at") or _format_utc(now))
    if raw.get("expiry"):
        expiry = str(raw["expiry"])
    else:
        expiry = _format_utc(now + timedelta(days=int(ttl_days)))

    item_id = str(raw.get("item_id") or f"fed-{uuid.uuid4().hex[:16]}")
    source_repo_hash = compute_repo_hash(repo)

    unsigned_body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "item_id": item_id,
        "kind": kind,
        "title": title,
        "payload": payload,
        "source_repo_hash": source_repo_hash,
        "verified_receipt": verified_receipt,
        "published_at": published_at,
        "expiry": expiry,
        "tags": list(tags),
    }
    content_hash = compute_content_hash(unsigned_body)

    federated = FederatedItem(
        schema_version=SCHEMA_VERSION,
        item_id=item_id,
        kind=kind,
        title=title,
        payload=payload,
        source_repo_hash=source_repo_hash,
        content_hash=content_hash,
        verified_receipt=verified_receipt,
        published_at=published_at,
        expiry=expiry,
        tags=tags,
    )

    all_forbidden = _collect_all_forbidden(repo, forbidden_identifiers)
    # Run unified Bucket-A airlock on the FULL item before touching/creating anything in hub.
    from fractalpus.federation.airlock import assert_bucket_a_airlock

    assert_bucket_a_airlock(
        federated.to_dict(),
        stage="publish",
        forbidden_identifiers=all_forbidden,
        source_repo_path=repo,
    )
    assert_tenant_isolated(
        federated.to_dict(),
        stage="publish",
        expected_source_repo_hash=source_repo_hash,
        forbidden_identifiers=all_forbidden,
        source_repo_path=repo,
    )

    items_dir = resolved_hub / "items"
    item_path = items_dir / f"{content_hash}.json"
    _atomic_write_bytes(item_path, canonical_json_bytes(federated.to_dict()))

    receipt_id = f"pub-{uuid.uuid4().hex[:16]}"
    receipt = PublishReceipt(
        ok=True,
        item_id=item_id,
        content_hash=content_hash,
        source_repo_hash=source_repo_hash,
        kind=kind,
        published_at=published_at,
        expiry=expiry,
        hub_path=str(item_path),
        receipt_id=receipt_id,
    )
    _append_jsonl(resolved_hub / "receipts.jsonl", receipt.to_dict())
    return receipt


def _normalize_kinds_filter(kinds: Iterable[str] | str | None) -> set[str] | None:
    if kinds is None:
        return None
    if isinstance(kinds, str):
        parts = [p.strip() for p in kinds.split(",") if p.strip()]
        return set(parts) if parts else None
    result = {str(k).strip() for k in kinds if str(k).strip()}
    return result or None


def pull_items(
    repo_path: str | Path,
    *,
    hub_dir: str | Path | None = None,
    kinds: Iterable[str] | str | None = None,
    airgap: bool = False,
    now_utc: datetime | None = None,
    forbidden_identifiers: Iterable[str] = (),
) -> PullReport:
    """Pull, verify, re-sanitize, deduplicate, and import items from the local hub."""
    # Airgap check FIRST with ZERO hub I/O when blocked by cli/env/repo.
    blocked, source = _check_local_airgap_only(repo_path=repo_path, cli_airgap=airgap)
    if blocked:
        raise AirgapBlockedError("pull", source)

    resolved_hub = resolve_hub_dir(hub_dir)
    hub_cfg = _read_json_file(resolved_hub / "config.json")
    if _parse_bool(hub_cfg.get("airgap_mode")):
        raise AirgapBlockedError("pull", "hub_config")

    repo = Path(repo_path)
    if not is_repo_opted_in(repo):
        raise ConsentRequiredError("pull", repo)

    now = _ensure_utc(now_utc)
    kinds_filter = _normalize_kinds_filter(kinds)
    all_forbidden = _collect_all_forbidden(repo, forbidden_identifiers)

    imported_path = repo / ".ops" / "federation_v2" / "imported.jsonl"
    tablets_path = repo / ".ops" / "epistemic_tablets.jsonl"
    receipts_path = repo / ".ops" / "federation_v2" / "receipts.jsonl"

    existing_hashes: set[str] = set()
    for rec in _read_jsonl(imported_path):
        ch = rec.get("content_hash")
        if isinstance(ch, str) and ch:
            existing_hashes.add(ch)

    imported: list[dict[str, Any]] = []
    skipped_duplicate: list[dict[str, Any]] = []
    excluded_expired: list[dict[str, Any]] = []
    rejected_violations: list[dict[str, Any]] = []
    rejected_integrity: list[dict[str, Any]] = []
    imported_items: list[dict[str, Any]] = []
    total_scanned = 0

    items_dir = resolved_hub / "items"
    if items_dir.is_dir():
        for path in sorted(items_dir.glob("*.json")):
            total_scanned += 1
            try:
                raw_data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                rejected_integrity.append(
                    {"file": path.name, "reason": f"Failed to read/parse JSON: {type(exc).__name__}"}
                )
                continue

            if not isinstance(raw_data, dict):
                rejected_integrity.append({"file": path.name, "reason": "Item JSON is not an object."})
                continue

            try:
                item = _validate_item_dict(raw_data, expected_stem=path.stem)
            except IntegrityError as exc:
                rejected_integrity.append({"file": path.name, "reason": str(exc)})
                continue

            expiry_dt = _parse_utc(item.expiry)
            if expiry_dt <= now:
                excluded_expired.append(
                    {"item_id": item.item_id, "content_hash": item.content_hash, "expiry": item.expiry}
                )
                continue

            if kinds_filter is not None and item.kind not in kinds_filter:
                continue

            item_dict = item.to_dict()
            from fractalpus.federation.airlock import assert_bucket_a_airlock

            try:
                assert_bucket_a_airlock(
                    item_dict,
                    stage="pull",
                    forbidden_identifiers=all_forbidden,
                    source_repo_path=repo,
                )
                assert_tenant_isolated(
                    item_dict,
                    stage="pull",
                    target_repo_hash=compute_repo_hash(repo),
                    forbidden_identifiers=all_forbidden,
                    target_repo_path=repo,
                )
            except BucketAViolationError as exc:
                rejected_violations.append(
                    {
                        "item_id": item.item_id,
                        "content_hash": item.content_hash,
                        "codes": sorted({v.code for v in exc.violations}),
                        "violations": [v.to_dict() for v in exc.violations],
                    }
                )
                continue

            if item.content_hash in existing_hashes:
                skipped_duplicate.append({"item_id": item.item_id, "content_hash": item.content_hash})
                continue

            existing_hashes.add(item.content_hash)
            imported_entry = dict(item_dict)
            imported_entry["imported_at"] = _format_utc(now)
            imported_entry["provenance"] = "federation_v2"
            imported_items.append(imported_entry)
            imported.append(
                {
                    "item_id": item.item_id,
                    "content_hash": item.content_hash,
                    "kind": item.kind,
                    "title": item.title,
                }
            )

    if imported_items:
        for entry in imported_items:
            _append_jsonl(imported_path, entry)
            _append_jsonl(tablets_path, entry)

    receipt_id = f"pull-{uuid.uuid4().hex[:16]}"
    report = PullReport(
        ok=True,
        imported=imported,
        skipped_duplicate=skipped_duplicate,
        excluded_expired=excluded_expired,
        rejected_violations=rejected_violations,
        rejected_integrity=rejected_integrity,
        total_scanned=total_scanned,
        imported_items=imported_items,
        receipt_id=receipt_id,
    )
    _append_jsonl(
        receipts_path,
        {
            "receipt_id": receipt_id,
            "operation": "pull",
            "timestamp": _format_utc(now),
            "total_scanned": total_scanned,
            "imported_count": len(imported),
            "skipped_duplicate_count": len(skipped_duplicate),
            "excluded_expired_count": len(excluded_expired),
            "rejected_violations_count": len(rejected_violations),
            "rejected_integrity_count": len(rejected_integrity),
        },
    )
    return report


def hub_status(
    *,
    repo_path: str | Path | None = None,
    hub_dir: str | Path | None = None,
    airgap: bool = False,
    prune_expired: bool = False,
    now_utc: datetime | None = None,
) -> HubStatus:
    """Return status summary of the local hub, optionally pruning expired items."""
    resolved_hub = resolve_hub_dir(hub_dir)
    local_imported_count = 0
    if repo_path is not None:
        local_imported_count = len(_read_jsonl(Path(repo_path) / ".ops" / "federation_v2" / "imported.jsonl"))

    blocked, source = _check_local_airgap_only(repo_path=repo_path, cli_airgap=airgap)
    if blocked:
        return HubStatus(
            ok=True,
            hub_dir=str(resolved_hub),
            airgap_mode=True,
            airgap_source=source,
            total_items=0,
            active_items=0,
            expired_items=0,
            by_kind={},
            pruned_expired=0,
            local_imported_count=local_imported_count,
        )

    hub_cfg = _read_json_file(resolved_hub / "config.json")
    if _parse_bool(hub_cfg.get("airgap_mode")):
        return HubStatus(
            ok=True,
            hub_dir=str(resolved_hub),
            airgap_mode=True,
            airgap_source="hub_config",
            total_items=0,
            active_items=0,
            expired_items=0,
            by_kind={},
            pruned_expired=0,
            local_imported_count=local_imported_count,
        )

    now = _ensure_utc(now_utc)
    total_items = 0
    active_items = 0
    expired_items = 0
    pruned_expired = 0
    by_kind: dict[str, int] = {}

    items_dir = resolved_hub / "items"
    if items_dir.is_dir():
        for path in sorted(items_dir.glob("*.json")):
            total_items += 1
            data = _read_json_file(path)
            kind = str(data.get("kind") or "unknown")
            expiry_raw = data.get("expiry")
            is_expired = False
            if isinstance(expiry_raw, str) and expiry_raw.strip():
                try:
                    is_expired = _parse_utc(expiry_raw) <= now
                except ValueError:
                    is_expired = False
            if is_expired:
                expired_items += 1
                if prune_expired:
                    try:
                        path.unlink()
                        pruned_expired += 1
                    except OSError:
                        pass
            else:
                active_items += 1
                by_kind[kind] = by_kind.get(kind, 0) + 1

    return HubStatus(
        ok=True,
        hub_dir=str(resolved_hub),
        airgap_mode=False,
        airgap_source="none",
        total_items=total_items,
        active_items=active_items,
        expired_items=expired_items,
        by_kind=by_kind,
        pruned_expired=pruned_expired,
        local_imported_count=local_imported_count,
    )


def query_local_memory(
    repo_path: str | Path,
    query: str = "",
    *,
    kind: str | None = None,
    include_expired: bool = False,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Query local imported federation items and epistemic tablets."""
    repo = Path(repo_path)
    now = _ensure_utc(now_utc)
    tokens = [tok.lower() for tok in query.split() if tok.strip()]
    kind_filter = kind.strip() if isinstance(kind, str) and kind.strip() else None

    sources = (
        repo / ".ops" / "federation_v2" / "imported.jsonl",
        repo / ".ops" / "epistemic_tablets.jsonl",
    )
    seen_keys: set[str] = set()
    results: list[dict[str, Any]] = []

    for src in sources:
        for rec in _read_jsonl(src):
            dedup_key = str(rec.get("content_hash") or rec.get("item_id") or "")
            if dedup_key and dedup_key in seen_keys:
                continue

            if kind_filter is not None and str(rec.get("kind") or "") != kind_filter:
                continue

            if not include_expired:
                expiry_raw = rec.get("expiry")
                if isinstance(expiry_raw, str) and expiry_raw.strip():
                    try:
                        if _parse_utc(expiry_raw) <= now:
                            continue
                    except ValueError:
                        pass

            if tokens:
                haystack = " ".join(
                    [
                        str(rec.get("title") or ""),
                        str(rec.get("kind") or ""),
                        json.dumps(rec.get("tags") or [], ensure_ascii=False),
                        json.dumps(rec.get("payload") or {}, ensure_ascii=False),
                    ]
                ).lower()
                if not all(tok in haystack for tok in tokens):
                    continue

            if dedup_key:
                seen_keys.add(dedup_key)
            results.append(rec)

    return results


def run_federated_fleet_playbooks(
    repos: Sequence[Path | str | Mapping[str, Any]],
    *,
    playbooks: Sequence[str] | None = None,
    dry_run: bool = False,
    hub_dir: str | Path | None = None,
    airgap: bool = False,
    governor: Any | None = None,
    sleep_fn: Any | None = None,
) -> dict[str, Any]:
    """Run multi-repo fleet playbooks and attach local Federation v2 hub status."""
    from fractalpus.autopilot.multi_repo_playbooks import run_fleet_playbooks

    report = run_fleet_playbooks(
        repos,
        playbooks=playbooks,
        dry_run=dry_run,
        governor=governor,
        sleep_fn=sleep_fn,
    )
    status = hub_status(hub_dir=hub_dir, airgap=airgap)
    result = dict(report) if isinstance(report, Mapping) else {"report": report}
    result["federation_hub"] = status.to_dict()
    return result


__all__ = [
    "canonical_json_bytes",
    "check_airgap_mode",
    "compute_content_hash",
    "compute_repo_hash",
    "hub_status",
    "is_repo_opted_in",
    "opt_in_federation",
    "publish_item",
    "pull_items",
    "query_local_memory",
    "resolve_hub_dir",
    "run_federated_fleet_playbooks",
]
