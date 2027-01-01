"""Durable, tamper-evident Dead-Letter Queue (DLQ) and idempotent replay engine.

Pure Python 3.10+ stdlib module for reactive event-bus handoff durability:
- Appends failed handoff envelopes to a BOM-less UTF-8 JSONL queue with a
  ``SHA-384`` hash chain (``prev_entry_sha384`` -> ``entry_sha384``).
- Computes deterministic ``SHA-384`` idempotency digests from canonical JSON of
  envelope identity fields so duplicate enqueues deduplicate cleanly without
  losing existing retry metadata.
- Tracks retry counts, last error, ``enqueued_at``, ``last_attempt_at``,
  ``acked_at`` (all ISO-8601 ``timezone.utc``), and acked digests in a sidecar
  JSON state file updated atomically (write-temp + ``os.fsync`` + ``os.replace``).
- Recovers cleanly from corrupt or truncated trailing JSONL lines without
  dropping previously committed entries.

Delivery success contract for ``deliver_fn(entry)`` inside ``replay_dlq``:
- Raising an ``Exception`` is recorded as a failed attempt (incrementing
  ``retry_count``, recording ``last_error`` and ``last_attempt_at``).
- Returning ``None`` is treated as success.
- Returning a ``bool`` uses the boolean value directly.
- Returning a ``Mapping`` checks ``bool(result["ok"])`` when ``"ok"`` is
  present, or ``True`` otherwise.
- Any other return value is evaluated with ``bool(result)``.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
_GENESIS_SHA384 = "0" * 96
_DEFAULT_OPS_SUBDIR = Path("bus")
_DEFAULT_DLQ_FILENAME = "dlq.jsonl"

_IDENTITY_FIELDS: tuple[str, ...] = (
    "to",
    "kind",
    "message",
    "payload",
    "sender_cid",
    "sender_slot",
    "correlation_id",
    "idempotency_key",
)

_ENVELOPE_FIELDS: tuple[str, ...] = (
    "to",
    "kind",
    "message",
    "payload",
    "sender_cid",
    "sender_slot",
    "sender_role",
    "correlation_id",
    "idempotency_key",
    "priority",
    "ttl_s",
    "wave_complete",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(data: Any) -> str:
    return json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _sha384_hex(text: str) -> str:
    return hashlib.sha384(text.encode("utf-8")).hexdigest()


def _atomic_write_text(path: Path, text: str) -> None:
    """Write BOM-less UTF-8 text atomically using temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _resolve_paths(
    *,
    dlq_path: Path | str | None = None,
    state_path: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> tuple[Path, Path, Path]:
    eff_ops = (
        Path(ops_dir)
        if ops_dir is not None and str(ops_dir).strip()
        else Path(os.environ.get("FRACTALPUS_OPS_DIR") or ".ops")
    )
    eff_dlq = (
        Path(dlq_path)
        if dlq_path is not None and str(dlq_path).strip()
        else eff_ops / _DEFAULT_OPS_SUBDIR / _DEFAULT_DLQ_FILENAME
    )
    eff_state = (
        Path(state_path)
        if state_path is not None and str(state_path).strip()
        else eff_dlq.with_name(f"{eff_dlq.stem}_state.json")
    )
    return eff_ops, eff_dlq, eff_state


def _normalize_envelope(envelope: Mapping[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key in _ENVELOPE_FIELDS:
        if key == "payload":
            raw_payload = envelope.get("payload")
            normalized["payload"] = dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
        elif key == "wave_complete":
            normalized["wave_complete"] = bool(envelope.get("wave_complete", False))
        elif key == "ttl_s":
            normalized["ttl_s"] = envelope.get("ttl_s")
        elif key == "priority":
            val = envelope.get("priority")
            normalized["priority"] = str(val) if val is not None else ""
        else:
            normalized[key] = str(envelope.get(key) or "")
    for key, value in envelope.items():
        if key not in normalized:
            normalized[key] = value
    return normalized


def compute_envelope_digest(envelope: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-384 idempotency digest for a handoff envelope."""
    identity: dict[str, Any] = {}
    for key in _IDENTITY_FIELDS:
        if key == "payload":
            raw_payload = envelope.get("payload")
            identity[key] = dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
        else:
            identity[key] = str(envelope.get(key) or "")
    return _sha384_hex(_canonical_json(identity))


def _record_integrity_digest(record: Mapping[str, Any]) -> str:
    payload = {k: v for k, v in record.items() if k != "entry_sha384"}
    return _sha384_hex(_canonical_json(payload))


def _is_delivery_success(result: Any) -> bool:
    if result is None:
        return True
    if isinstance(result, bool):
        return result
    if isinstance(result, Mapping):
        return bool(result["ok"]) if "ok" in result else True
    return bool(result)


def _format_delivery_failure(result: Any) -> str:
    if isinstance(result, Mapping):
        err = result.get("error") or result.get("reason") or result.get("delivery_state")
        if err:
            return str(err)
    return f"deliver_fn returned non-success result: {result!r}"


def _empty_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": _utc_now_iso(),
        "acked": {},
        "entries": {},
    }


def _empty_meta(enqueued_at: str = "", last_error: str = "") -> dict[str, Any]:
    return {
        "retry_count": 0,
        "last_error": str(last_error or ""),
        "enqueued_at": str(enqueued_at or ""),
        "last_attempt_at": "",
        "acked_at": "",
    }


class BusDLQReplayEngine:
    """Durable dead-letter queue and exact-once replay engine for event-bus handoffs."""

    def __init__(
        self,
        dlq_path: Path | str | None = None,
        *,
        state_path: Path | str | None = None,
        ops_dir: Path | str | None = None,
    ) -> None:
        eff_ops, eff_dlq, eff_state = _resolve_paths(
            dlq_path=dlq_path,
            state_path=state_path,
            ops_dir=ops_dir,
        )
        self._ops_dir = eff_ops
        self._dlq_path = eff_dlq
        self._state_path = eff_state

    @property
    def ops_dir(self) -> Path:
        return self._ops_dir

    @property
    def dlq_path(self) -> Path:
        return self._dlq_path

    @property
    def state_path(self) -> Path:
        return self._state_path

    def _read_state(self) -> dict[str, Any]:
        if not self._state_path.exists():
            return _empty_state()
        try:
            raw = self._state_path.read_text(encoding="utf-8-sig")
            parsed = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return _empty_state()
        if not isinstance(parsed, dict):
            return _empty_state()
        acked = parsed.get("acked")
        entries = parsed.get("entries")
        return {
            "schema_version": str(parsed.get("schema_version") or SCHEMA_VERSION),
            "updated_at": str(parsed.get("updated_at") or _utc_now_iso()),
            "acked": dict(acked) if isinstance(acked, dict) else {},
            "entries": dict(entries) if isinstance(entries, dict) else {},
        }

    def _write_state(self, state: dict[str, Any]) -> None:
        state["schema_version"] = SCHEMA_VERSION
        state["updated_at"] = _utc_now_iso()
        serialized = json.dumps(state, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
        _atomic_write_text(self._state_path, serialized)

    def _read_dlq_records(self) -> tuple[list[dict[str, Any]], int, bool]:
        """Return (valid_records_deduped, skipped_corrupt_lines, needs_tail_heal)."""
        if not self._dlq_path.exists():
            return [], 0, False
        raw_bytes = self._dlq_path.read_bytes()
        if not raw_bytes:
            return [], 0, False
        has_trailing_newline = raw_bytes.endswith(b"\n")
        if raw_bytes.startswith(b"\xef\xbb\xbf"):
            raw_bytes = raw_bytes[3:]
        text = raw_bytes.decode("utf-8", errors="replace")
        lines = text.splitlines()
        records: list[dict[str, Any]] = []
        seen: set[str] = set()
        skipped = 0
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                skipped += 1
                continue
            if not isinstance(parsed, dict):
                skipped += 1
                continue
            digest = str(parsed.get("digest") or "").strip()
            envelope = parsed.get("envelope")
            if not digest or not isinstance(envelope, dict):
                skipped += 1
                continue
            if digest in seen:
                continue
            seen.add(digest)
            records.append(parsed)
        needs_heal = (skipped > 0) or (not has_trailing_newline and len(lines) > 0)
        return records, skipped, needs_heal

    def _merge_entry(self, record: Mapping[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
        digest = str(record["digest"])
        acked_map = state.get("acked") if isinstance(state.get("acked"), Mapping) else {}
        entries_map = state.get("entries") if isinstance(state.get("entries"), Mapping) else {}
        raw_meta = entries_map.get(digest)
        meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        acked_at = str(acked_map.get(digest) or meta.get("acked_at") or "")
        enqueued_at = str(meta.get("enqueued_at") or record.get("enqueued_at") or "")
        last_error = str(meta.get("last_error") if "last_error" in meta else (record.get("error") or ""))
        return {
            "schema_version": str(record.get("schema_version") or SCHEMA_VERSION),
            "digest": digest,
            "envelope": dict(record["envelope"]),
            "source": str(record.get("source") or "bus.send"),
            "error": str(record.get("error") or ""),
            "retry_count": int(meta.get("retry_count") or 0),
            "last_error": last_error,
            "enqueued_at": enqueued_at,
            "last_attempt_at": str(meta.get("last_attempt_at") or ""),
            "acked_at": acked_at,
            "acked": bool(acked_at),
            "prev_entry_sha384": str(record.get("prev_entry_sha384") or ""),
            "entry_sha384": str(record.get("entry_sha384") or ""),
        }

    def enqueue(
        self,
        envelope: Mapping[str, Any],
        *,
        error: str = "",
        source: str = "bus.send",
    ) -> dict[str, Any]:
        """Enqueue a failed handoff envelope, deduplicating by SHA-384 idempotency digest."""
        normalized_env = _normalize_envelope(envelope)
        digest = compute_envelope_digest(normalized_env)
        records, _skipped, needs_heal = self._read_dlq_records()
        state = self._read_state()

        for existing in records:
            if existing["digest"] == digest:
                merged = self._merge_entry(existing, state)
                return {
                    "ok": True,
                    "deduplicated": True,
                    "enqueued": False,
                    "digest": digest,
                    "already_acked": bool(merged["acked"]),
                    "dlq_path": str(self._dlq_path),
                    "state_path": str(self._state_path),
                    "entry": merged,
                }

        now_iso = _utc_now_iso()
        prev_hash = str(records[-1].get("entry_sha384") or _GENESIS_SHA384) if records else _GENESIS_SHA384
        record: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "digest": digest,
            "envelope": normalized_env,
            "source": str(source or "bus.send"),
            "error": str(error or ""),
            "enqueued_at": now_iso,
            "prev_entry_sha384": prev_hash,
        }
        record["entry_sha384"] = _record_integrity_digest(record)

        self._dlq_path.parent.mkdir(parents=True, exist_ok=True)
        if needs_heal:
            healed_records = [*records, record]
            body = "".join(_canonical_json(rec) + "\n" for rec in healed_records)
            _atomic_write_text(self._dlq_path, body)
        else:
            line = _canonical_json(record) + "\n"
            with self._dlq_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())

        entries_map = state.setdefault("entries", {})
        if digest not in entries_map:
            entries_map[digest] = _empty_meta(enqueued_at=now_iso, last_error=error)
            self._write_state(state)

        merged = self._merge_entry(record, state)
        return {
            "ok": True,
            "deduplicated": False,
            "enqueued": True,
            "digest": digest,
            "already_acked": bool(merged["acked"]),
            "dlq_path": str(self._dlq_path),
            "state_path": str(self._state_path),
            "entry": merged,
        }

    def load_entries(self, *, include_acked: bool = False) -> list[dict[str, Any]]:
        """Load committed DLQ entries, optionally excluding already-acked digests."""
        records, _skipped, _needs_heal = self._read_dlq_records()
        state = self._read_state()
        out: list[dict[str, Any]] = []
        for record in records:
            merged = self._merge_entry(record, state)
            if not include_acked and merged["acked"]:
                continue
            out.append(merged)
        return out

    def load_pending(self) -> list[dict[str, Any]]:
        """Return all unacknowledged DLQ entries in commit order."""
        return self.load_entries(include_acked=False)

    def ack(self, digest: str, *, attempt_at: str | None = None) -> dict[str, Any]:
        """Atomically persist acknowledgement for *digest*."""
        state = self._read_state()
        now_iso = attempt_at or _utc_now_iso()
        acked_map = state.setdefault("acked", {})
        entries_map = state.setdefault("entries", {})
        meta = dict(entries_map.get(digest) or _empty_meta())
        meta["last_attempt_at"] = now_iso
        meta["acked_at"] = acked_map.get(digest) or now_iso
        acked_map[digest] = meta["acked_at"]
        entries_map[digest] = meta
        self._write_state(state)
        return meta

    def record_failure(self, digest: str, error: str, *, attempt_at: str | None = None) -> dict[str, Any]:
        """Atomically increment retry_count and record last_error/last_attempt_at."""
        state = self._read_state()
        now_iso = attempt_at or _utc_now_iso()
        entries_map = state.setdefault("entries", {})
        meta = dict(entries_map.get(digest) or _empty_meta())
        meta["retry_count"] = int(meta.get("retry_count") or 0) + 1
        meta["last_error"] = str(error or "delivery_failed")
        meta["last_attempt_at"] = now_iso
        entries_map[digest] = meta
        self._write_state(state)
        return meta

    def verify_integrity(self) -> dict[str, Any]:
        """Verify the SHA-384 hash chain and detect corrupt/skipped JSONL lines."""
        records, skipped, _needs_heal = self._read_dlq_records()
        expected_prev = _GENESIS_SHA384
        broken_links: list[str] = []
        bad_digests: list[str] = []
        for record in records:
            digest = str(record["digest"])
            if record.get("prev_entry_sha384") != expected_prev:
                broken_links.append(digest)
            actual_hash = str(record.get("entry_sha384") or "")
            recomputed = _record_integrity_digest(record)
            if actual_hash != recomputed:
                bad_digests.append(digest)
            expected_prev = actual_hash or recomputed
        return {
            "ok": skipped == 0 and not broken_links and not bad_digests,
            "entry_count": len(records),
            "skipped_corrupt_lines": skipped,
            "broken_links": broken_links,
            "bad_digests": bad_digests,
        }

    def replay(
        self,
        deliver_fn: Callable[[dict[str, Any]], Any],
        *,
        stop_on_error: bool = False,
    ) -> dict[str, Any]:
        """Replay pending DLQ entries with atomic per-entry ack persistence."""
        pending = self.load_pending()
        acked_digests: list[str] = []
        errors: list[dict[str, str]] = []
        attempted = 0
        failed = 0
        stopped = False

        for entry in pending:
            digest = entry["digest"]
            attempted += 1
            now_iso = _utc_now_iso()
            try:
                result = deliver_fn(entry)
            except Exception as exc:  # noqa: BLE001 — record failure before continuing/stopping
                err_msg = f"{type(exc).__name__}: {exc}"
                self.record_failure(digest, err_msg, attempt_at=now_iso)
                failed += 1
                errors.append({"digest": digest, "error": err_msg})
                if stop_on_error:
                    stopped = True
                    break
                continue

            if _is_delivery_success(result):
                self.ack(digest, attempt_at=now_iso)
                acked_digests.append(digest)
            else:
                err_msg = _format_delivery_failure(result)
                self.record_failure(digest, err_msg, attempt_at=now_iso)
                failed += 1
                errors.append({"digest": digest, "error": err_msg})
                if stop_on_error:
                    stopped = True
                    break

        remaining = len(self.load_pending())
        return {
            "ok": failed == 0,
            "attempted": attempted,
            "acked": len(acked_digests),
            "failed": failed,
            "remaining": remaining,
            "acked_digests": acked_digests,
            "errors": errors,
            "stopped_on_error": stopped,
            "dlq_path": str(self._dlq_path),
            "state_path": str(self._state_path),
        }


def enqueue_dead_letter(
    envelope: Mapping[str, Any],
    *,
    error: str = "",
    source: str = "bus.send",
    dlq_path: Path | str | None = None,
    state_path: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Module-level helper to enqueue a failed handoff envelope into the DLQ."""
    engine = BusDLQReplayEngine(dlq_path=dlq_path, state_path=state_path, ops_dir=ops_dir)
    return engine.enqueue(envelope, error=error, source=source)


def load_pending(
    *,
    dlq_path: Path | str | None = None,
    state_path: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Module-level helper to load all unacknowledged DLQ entries."""
    engine = BusDLQReplayEngine(dlq_path=dlq_path, state_path=state_path, ops_dir=ops_dir)
    return engine.load_pending()


def replay_dlq(
    deliver_fn: Callable[[dict[str, Any]], Any],
    *,
    stop_on_error: bool = False,
    dlq_path: Path | str | None = None,
    state_path: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Module-level helper to replay pending DLQ entries exactly once."""
    engine = BusDLQReplayEngine(dlq_path=dlq_path, state_path=state_path, ops_dir=ops_dir)
    return engine.replay(deliver_fn, stop_on_error=stop_on_error)


__all__ = [
    "SCHEMA_VERSION",
    "BusDLQReplayEngine",
    "compute_envelope_digest",
    "enqueue_dead_letter",
    "load_pending",
    "replay_dlq",
]
