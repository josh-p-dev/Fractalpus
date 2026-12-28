"""Tamper-evident evolution ledger for Fractalpus cerebellum packs.

Implements an append-only JSONL audit log with SHA-256 hash chaining and
HMAC-SHA256 signatures using pure Python 3.10+ stdlib.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
from typing import Any, Mapping

VALID_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "distilled",
        "parameterized",
        "healed",
        "promoted",
        "rolled_back",
        "pruned",
        "security_denied",
    }
)

DEFAULT_LEDGER_PATH: Path = Path(".ops") / "cerebellum" / "evolution_ledger.jsonl"
DEFAULT_KEY_PATH: Path = Path(".ops") / "cerebellum" / ".ledger_key"
GENESIS_HASH: str = "GENESIS"


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _compute_entry_hash(
    *,
    seq: int,
    timestamp_utc: str,
    event_type: str,
    pack_id: str,
    version: str,
    details: dict[str, Any],
    roi_delta: dict[str, Any],
    prev_hash: str,
) -> str:
    payload = {
        "seq": seq,
        "timestamp_utc": timestamp_utc,
        "event_type": event_type,
        "pack_id": pack_id,
        "version": version,
        "details": details,
        "roi_delta": roi_delta,
        "prev_hash": prev_hash,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _compute_hmac(key_bytes: bytes, entry_hash: str) -> str:
    return hmac.new(key_bytes, entry_hash.encode("utf-8"), hashlib.sha256).hexdigest()


def _load_or_create_key(key_path: Path) -> bytes:
    if key_path.exists():
        raw = key_path.read_text(encoding="utf-8").strip()
        if not raw:
            raise ValueError(f"Ledger HMAC key file is empty: {key_path}")
        return raw.encode("utf-8")

    key_path.parent.mkdir(parents=True, exist_ok=True)
    generated = secrets.token_hex(32)
    key_path.write_text(generated, encoding="utf-8")
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    return generated.encode("utf-8")


@dataclass(frozen=True)
class LedgerEntry:
    """Single immutable record in the evolution ledger."""

    seq: int
    timestamp_utc: str
    event_type: str
    pack_id: str
    version: str
    details: dict[str, Any]
    roi_delta: dict[str, Any]
    prev_hash: str
    entry_hash: str
    hmac_sig: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "timestamp_utc": self.timestamp_utc,
            "event_type": self.event_type,
            "pack_id": self.pack_id,
            "version": self.version,
            "details": self.details,
            "roi_delta": self.roi_delta,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "hmac_sig": self.hmac_sig,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LedgerEntry:
        return cls(
            seq=int(data["seq"]),
            timestamp_utc=str(data["timestamp_utc"]),
            event_type=str(data["event_type"]),
            pack_id=str(data["pack_id"]),
            version=str(data["version"]),
            details=dict(data.get("details", {})),
            roi_delta=dict(data.get("roi_delta", {})),
            prev_hash=str(data["prev_hash"]),
            entry_hash=str(data["entry_hash"]),
            hmac_sig=str(data["hmac_sig"]),
        )


class EvolutionLedger:
    """Append-only hash-chained and HMAC-signed evolution ledger."""

    def __init__(
        self,
        ledger_path: str | Path = DEFAULT_LEDGER_PATH,
        *,
        hmac_key: bytes | str | None = None,
        key_path: str | Path | None = None,
    ) -> None:
        self.ledger_path = Path(ledger_path)
        self.key_path = Path(key_path) if key_path is not None else self.ledger_path.parent / ".ledger_key"
        if hmac_key is not None:
            self._key_bytes = hmac_key if isinstance(hmac_key, bytes) else hmac_key.encode("utf-8")
        else:
            self._key_bytes = _load_or_create_key(self.key_path)

    def _last_entry(self) -> LedgerEntry | None:
        if not self.ledger_path.exists():
            return None
        last_line = ""
        with self.ledger_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if stripped:
                    last_line = stripped
        if not last_line:
            return None
        return LedgerEntry.from_dict(json.loads(last_line))

    def record(
        self,
        event_type: str,
        pack_id: str,
        version: str,
        details: dict[str, Any],
        roi_delta: dict[str, Any] | None = None,
    ) -> LedgerEntry:
        """Append a signed, hash-chained entry to the ledger."""
        if event_type not in VALID_EVENT_TYPES:
            valid = ", ".join(sorted(VALID_EVENT_TYPES))
            raise ValueError(f"Invalid event_type {event_type!r}; expected one of: {valid}")

        last = self._last_entry()
        seq = 1 if last is None else last.seq + 1
        prev_hash = GENESIS_HASH if last is None else last.entry_hash
        timestamp_utc = datetime.now(timezone.utc).isoformat()
        details_copy = dict(details)
        roi_copy = dict(roi_delta) if roi_delta is not None else {}

        entry_hash = _compute_entry_hash(
            seq=seq,
            timestamp_utc=timestamp_utc,
            event_type=event_type,
            pack_id=pack_id,
            version=version,
            details=details_copy,
            roi_delta=roi_copy,
            prev_hash=prev_hash,
        )
        hmac_sig = _compute_hmac(self._key_bytes, entry_hash)

        entry = LedgerEntry(
            seq=seq,
            timestamp_utc=timestamp_utc,
            event_type=event_type,
            pack_id=pack_id,
            version=version,
            details=details_copy,
            roi_delta=roi_copy,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            hmac_sig=hmac_sig,
        )

        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(_canonical_json(entry.to_dict()) + "\n")
            fh.flush()

        return entry

    def verify_chain(self) -> tuple[bool, list[str]]:
        """Verify JSON validity, sequence continuity, hash linkage, and HMAC signatures."""
        errors: list[str] = []
        if not self.ledger_path.exists():
            return (True, errors)

        expected_seq = 1
        expected_prev_hash = GENESIS_HASH

        with self.ledger_path.open("r", encoding="utf-8") as fh:
            for line_no, raw_line in enumerate(fh, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    data = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    errors.append(f"Line {line_no}: invalid JSON ({exc})")
                    continue

                if not isinstance(data, Mapping):
                    errors.append(f"Line {line_no}: entry must be a JSON object")
                    continue

                try:
                    entry = LedgerEntry.from_dict(data)
                except (KeyError, TypeError, ValueError) as exc:
                    errors.append(f"Line {line_no}: malformed entry ({exc})")
                    continue

                if entry.seq != expected_seq:
                    errors.append(
                        f"Line {line_no}: expected seq {expected_seq}, got {entry.seq}"
                    )
                if entry.prev_hash != expected_prev_hash:
                    errors.append(
                        f"Line {line_no}: expected prev_hash {expected_prev_hash!r}, got {entry.prev_hash!r}"
                    )

                recomputed_hash = _compute_entry_hash(
                    seq=entry.seq,
                    timestamp_utc=entry.timestamp_utc,
                    event_type=entry.event_type,
                    pack_id=entry.pack_id,
                    version=entry.version,
                    details=entry.details,
                    roi_delta=entry.roi_delta,
                    prev_hash=entry.prev_hash,
                )
                if entry.entry_hash != recomputed_hash:
                    errors.append(
                        f"Line {line_no}: entry_hash mismatch (expected {recomputed_hash!r}, got {entry.entry_hash!r})"
                    )

                expected_sig = _compute_hmac(self._key_bytes, entry.entry_hash)
                if not hmac.compare_digest(entry.hmac_sig, expected_sig):
                    errors.append(f"Line {line_no}: invalid hmac_sig")

                expected_seq = entry.seq + 1
                expected_prev_hash = entry.entry_hash

        return (len(errors) == 0, errors)

    def read_entries(self, pack_id: str | None = None) -> list[LedgerEntry]:
        """Read all ledger entries, optionally filtered by pack_id."""
        if not self.ledger_path.exists():
            return []

        entries: list[LedgerEntry] = []
        with self.ledger_path.open("r", encoding="utf-8") as fh:
            for raw_line in fh:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                entry = LedgerEntry.from_dict(json.loads(stripped))
                if pack_id is None or entry.pack_id == pack_id:
                    entries.append(entry)
        return entries

    def summary(self) -> dict[str, Any]:
        """Return aggregate counts and ROI totals across all ledger entries."""
        entries = self.read_entries()
        counts: dict[str, int] = {}
        total_roi_saved_ms = 0.0
        total_roi_runs = 0

        for entry in entries:
            counts[entry.event_type] = counts.get(entry.event_type, 0) + 1
            total_roi_saved_ms += float(entry.roi_delta.get("saved_ms", 0))
            total_roi_runs += int(entry.roi_delta.get("runs", 0))

        return {
            "total_entries": len(entries),
            "counts": counts,
            "total_roi_saved_ms": total_roi_saved_ms,
            "total_roi_runs": total_roi_runs,
        }
