"""Tamper-evident append-only negative ledger for Placebo-beaten arm demotions.

Records empirical ``ACTIVE -> ELIMINATED`` demotions where a candidate arm was
statistically beaten by the Placebo arm, using canonical SHA-256 receipts and
idempotent deduplication by ``receipt_sha256`` or ``demotion_key``.

Pure Python 3.10+ stdlib module with zero external dependencies.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import unicodedata
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ._storage import _get_path_lock, _storage_file_lock

DEFAULT_NEGATIVE_LEDGER_REL: str = ".ops/specialization/negative_ledger.jsonl"
NEGATIVE_LEDGER_SCHEMA_VERSION: str = "negative_ledger_entry_v1"
_ENTRY_COMPATIBLE_SCHEMAS: frozenset[str] = frozenset(
    {NEGATIVE_LEDGER_SCHEMA_VERSION, "bai_elimination_receipt_v1"}
)


@contextmanager
def _cross_process_path_lock(path: Path) -> Iterator[None]:
    """Acquire both in-process thread lock and cross-process advisory file lock."""
    with _get_path_lock(path):
        if _storage_file_lock is not None:
            with _storage_file_lock(path):
                yield
        else:
            yield


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _parse_arm_key_fallback(arm_id: str) -> tuple[str, str, str]:
    parts = [p.strip() for p in str(arm_id).split("|")]
    if len(parts) == 3 and all(parts):
        return (parts[0], parts[1], parts[2])
    return (str(arm_id).strip(), "unscoped", "unscoped")


def normalize_demotion_key(key: str) -> str:
    """Normalize a demotion key for deterministic cross-shift deduplication."""
    nfkc = unicodedata.normalize("NFKC", str(key))
    cleaned = "".join(ch for ch in nfkc if unicodedata.category(ch) != "Cf")
    cleaned = re.sub(r"\s*\|\s*", "|", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip().lower()


def _validate_finite_float(name: str, value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite float, got bool")  # noqa: TRY004
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite float, got {value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite, got {parsed!r}")
    return parsed


def _validate_non_empty_reason(reason: Any) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason must be a non-empty string")
    return reason.strip()


def _parse_utc_timestamp(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def is_entry_expired(
    entry: NegativeLedgerEntryV1 | Mapping[str, Any],
    *,
    now_utc: datetime | str | None = None,
) -> bool:
    """Return True if an entry has an ``expires_at_utc`` at or before ``now_utc``."""
    raw_exp = (
        entry.expires_at_utc
        if isinstance(entry, NegativeLedgerEntryV1)
        else entry.get("expires_at_utc")
        if isinstance(entry, Mapping)
        else None
    )
    if raw_exp is None or not str(raw_exp).strip():
        return False
    expires_dt = _parse_utc_timestamp(str(raw_exp))
    now_dt = _parse_utc_timestamp(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    return now_dt >= expires_dt


@dataclass(frozen=True)
class NegativeLedgerEntryV1:
    """Tamper-evident ledger record for a Placebo-beaten arm demotion."""

    arm_id: str
    leader_arm_id: str
    arm_mean: float
    arm_n: int
    arm_width: float
    leader_mean: float
    leader_n: int
    leader_width: float
    beaten_by_placebo: bool
    placebo_arm_id: str | None
    persona_pair_id: str
    position_slot: str
    task_family: str
    ts_utc: str
    receipt_sha256: str
    demotion_key: str = ""
    reason: str = "beaten_by_placebo"
    previous_status: str = "ACTIVE"
    new_status: str = "ELIMINATED"
    schema_version: str = NEGATIVE_LEDGER_SCHEMA_VERSION
    expires_at_utc: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "arm_id": self.arm_id,
            "previous_status": self.previous_status,
            "new_status": self.new_status,
            "leader_arm_id": self.leader_arm_id,
            "arm_mean": round(float(self.arm_mean), 6),
            "arm_n": int(self.arm_n),
            "arm_width": round(float(self.arm_width), 6),
            "leader_mean": round(float(self.leader_mean), 6),
            "leader_n": int(self.leader_n),
            "leader_width": round(float(self.leader_width), 6),
            "beaten_by_placebo": bool(self.beaten_by_placebo),
            "placebo_arm_id": self.placebo_arm_id,
            "persona_pair_id": self.persona_pair_id,
            "position_slot": self.position_slot,
            "task_family": self.task_family,
            "demotion_key": self.demotion_key,
            "reason": self.reason,
            "ts_utc": self.ts_utc,
            "receipt_sha256": self.receipt_sha256,
        }
        if self.expires_at_utc is not None:
            out["expires_at_utc"] = self.expires_at_utc
        return out

    @classmethod
    def create(
        cls,
        *,
        arm_id: str,
        leader_arm_id: str,
        arm_mean: float,
        arm_n: int,
        arm_width: float,
        leader_mean: float,
        leader_n: int,
        leader_width: float,
        beaten_by_placebo: bool = True,
        placebo_arm_id: str | None = None,
        persona_pair_id: str = "",
        position_slot: str = "",
        task_family: str = "",
        demotion_key: str = "",
        reason: str = "beaten_by_placebo",
        previous_status: str = "ACTIVE",
        new_status: str = "ELIMINATED",
        ts_utc: str | None = None,
        schema_version: str = NEGATIVE_LEDGER_SCHEMA_VERSION,
        expires_at_utc: str | None = None,
    ) -> NegativeLedgerEntryV1:
        clean_reason = _validate_non_empty_reason(reason)
        f_arm_mean = _validate_finite_float("arm_mean", arm_mean)
        f_arm_width = _validate_finite_float("arm_width", arm_width)
        f_leader_mean = _validate_finite_float("leader_mean", leader_mean)
        f_leader_width = _validate_finite_float("leader_width", leader_width)
        parsed_pair, parsed_slot, parsed_fam = _parse_arm_key_fallback(arm_id)
        pair_id = persona_pair_id or parsed_pair
        slot = position_slot or parsed_slot
        fam = task_family or parsed_fam
        ts = ts_utc or _utc_now_iso()
        resolved_key = demotion_key or f"{arm_id}|{placebo_arm_id or ''}|{leader_arm_id}|{new_status}"
        body: dict[str, Any] = {
            "schema_version": schema_version,
            "arm_id": str(arm_id),
            "previous_status": str(previous_status),
            "new_status": str(new_status),
            "leader_arm_id": str(leader_arm_id),
            "arm_mean": round(f_arm_mean, 6),
            "arm_n": int(arm_n),
            "arm_width": round(f_arm_width, 6),
            "leader_mean": round(f_leader_mean, 6),
            "leader_n": int(leader_n),
            "leader_width": round(f_leader_width, 6),
            "beaten_by_placebo": bool(beaten_by_placebo),
            "placebo_arm_id": str(placebo_arm_id) if placebo_arm_id is not None else None,
            "persona_pair_id": str(pair_id),
            "position_slot": str(slot),
            "task_family": str(fam),
            "demotion_key": resolved_key,
            "reason": clean_reason,
            "ts_utc": ts,
        }
        if expires_at_utc is not None:
            body["expires_at_utc"] = str(expires_at_utc)
        digest = _canonical_sha256(body)
        return cls(
            arm_id=str(arm_id),
            leader_arm_id=str(leader_arm_id),
            arm_mean=f_arm_mean,
            arm_n=int(arm_n),
            arm_width=f_arm_width,
            leader_mean=f_leader_mean,
            leader_n=int(leader_n),
            leader_width=f_leader_width,
            beaten_by_placebo=bool(beaten_by_placebo),
            placebo_arm_id=str(placebo_arm_id) if placebo_arm_id is not None else None,
            persona_pair_id=str(pair_id),
            position_slot=str(slot),
            task_family=str(fam),
            ts_utc=ts,
            receipt_sha256=digest,
            demotion_key=resolved_key,
            reason=clean_reason,
            previous_status=str(previous_status),
            new_status=str(new_status),
            schema_version=schema_version,
            expires_at_utc=str(expires_at_utc) if expires_at_utc is not None else None,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NegativeLedgerEntryV1:
        arm_id = str(data["arm_id"])
        leader_arm_id = str(data["leader_arm_id"])
        placebo_raw = data.get("placebo_arm_id")
        placebo_arm_id = str(placebo_raw) if placebo_raw is not None else None
        new_status = str(data.get("new_status", "ELIMINATED"))
        demotion_key = str(data.get("demotion_key") or "")
        raw_exp = data.get("expires_at_utc")
        expires_at_utc = str(raw_exp) if raw_exp is not None else None
        return cls(
            arm_id=arm_id,
            leader_arm_id=leader_arm_id,
            arm_mean=float(data["arm_mean"]),
            arm_n=int(data["arm_n"]),
            arm_width=float(data["arm_width"]),
            leader_mean=float(data["leader_mean"]),
            leader_n=int(data["leader_n"]),
            leader_width=float(data["leader_width"]),
            beaten_by_placebo=bool(data.get("beaten_by_placebo", True)),
            placebo_arm_id=placebo_arm_id,
            persona_pair_id=str(data.get("persona_pair_id", "")),
            position_slot=str(data.get("position_slot", "")),
            task_family=str(data.get("task_family", "")),
            ts_utc=str(data.get("ts_utc", "")),
            receipt_sha256=str(data.get("receipt_sha256", "")),
            demotion_key=demotion_key,
            reason=str(data.get("reason", "beaten_by_placebo")),
            previous_status=str(data.get("previous_status", "ACTIVE")),
            new_status=new_status,
            schema_version=str(data.get("schema_version", NEGATIVE_LEDGER_SCHEMA_VERSION)),
            expires_at_utc=expires_at_utc,
        )


_REQUIRED_BASE_FIELDS: frozenset[str] = frozenset(
    {
        "arm_id",
        "leader_arm_id",
        "arm_mean",
        "arm_n",
        "arm_width",
        "leader_mean",
        "leader_n",
        "leader_width",
        "ts_utc",
    }
)
_REQUIRED_LEDGER_ENTRY_FIELDS: frozenset[str] = _REQUIRED_BASE_FIELDS | frozenset(
    {"demotion_key", "reason"}
)


def verify_negative_ledger_entry(entry: NegativeLedgerEntryV1 | Mapping[str, Any]) -> bool:
    """Verify the schema fields and canonical SHA-256 digest of a negative ledger entry."""
    if isinstance(entry, NegativeLedgerEntryV1):
        payload = entry.to_dict()
    elif isinstance(entry, Mapping):
        payload = dict(entry)
    else:
        return False

    schema = str(payload.get("schema_version") or "").strip()
    if schema and schema not in _ENTRY_COMPATIBLE_SCHEMAS:
        return False
    required = (
        _REQUIRED_LEDGER_ENTRY_FIELDS
        if schema == NEGATIVE_LEDGER_SCHEMA_VERSION
        else _REQUIRED_BASE_FIELDS
    )
    if any(k not in payload or payload[k] is None for k in required):
        return False
    if not str(payload.get("arm_id") or "").strip() or not str(payload.get("leader_arm_id") or "").strip():
        return False
    if schema == NEGATIVE_LEDGER_SCHEMA_VERSION:
        raw_reason = payload.get("reason")
        if not isinstance(raw_reason, str) or not raw_reason.strip():
            return False
    for float_field in ("arm_mean", "arm_width", "leader_mean", "leader_width"):
        try:
            _validate_finite_float(float_field, payload[float_field])
        except ValueError:
            return False

    recorded = payload.pop("receipt_sha256", None)
    if not isinstance(recorded, str) or not recorded:
        return False
    try:
        expected = _canonical_sha256(payload)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(recorded, expected)


def load_negative_ledger(
    path: str | Path | None = None,
    *,
    verify: bool = False,
) -> list[NegativeLedgerEntryV1]:
    """Load entries from the negative ledger JSONL file."""
    target = Path(path) if path is not None else Path(DEFAULT_NEGATIVE_LEDGER_REL)
    with _cross_process_path_lock(target):
        if not target.exists():
            return []
        entries: list[NegativeLedgerEntryV1] = []
        with target.open("r", encoding="utf-8") as fh:
            for lineno, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Malformed JSON in {target} line {lineno}: {exc}") from exc
                if not isinstance(parsed, Mapping):
                    raise ValueError(
                        f"Expected JSON object in {target} line {lineno}, got {type(parsed).__name__}"
                    )
                schema = parsed.get("schema_version")
                is_recognized = schema is not None and str(schema) in _ENTRY_COMPATIBLE_SCHEMAS
                if schema is not None and not is_recognized:
                    continue
                if "arm_id" not in parsed or "leader_arm_id" not in parsed:
                    if verify and is_recognized:
                        raise ValueError(
                            f"Malformed recognized negative ledger entry at {target} line {lineno}: "
                            "missing required arm_id or leader_arm_id"
                        )
                    continue
                if verify and not verify_negative_ledger_entry(parsed):
                    raise ValueError(
                        f"Negative ledger entry failed integrity verification at {target} line {lineno}"
                    )
                entries.append(NegativeLedgerEntryV1.from_dict(parsed))
        return entries


def append_placebo_demotion(
    *,
    path: str | Path | None = None,
    receipt: Any | None = None,
    arm_id: str = "",
    leader_arm_id: str = "",
    arm_mean: float = 0.0,
    arm_n: int = 0,
    arm_width: float = 0.0,
    leader_mean: float = 0.0,
    leader_n: int = 0,
    leader_width: float = 0.0,
    placebo_arm_id: str | None = None,
    beaten_by_placebo: bool = True,
    reason: str = "beaten_by_placebo",
    persona_pair_id: str = "",
    position_slot: str = "",
    task_family: str = "",
    demotion_key: str = "",
    ts_utc: str | None = None,
    expires_at_utc: str | None = None,
) -> NegativeLedgerEntryV1:
    """Append a Placebo-beaten demotion to the negative ledger idempotently."""
    target = Path(path) if path is not None else Path(DEFAULT_NEGATIVE_LEDGER_REL)

    entry: NegativeLedgerEntryV1
    if receipt is not None:
        raw_map: Mapping[str, Any] | None = None
        if isinstance(receipt, NegativeLedgerEntryV1):
            if not verify_negative_ledger_entry(receipt):
                raise ValueError(
                    "NegativeLedgerEntryV1 failed receipt_sha256 integrity verification"
                )
            entry = receipt
        elif hasattr(receipt, "to_dict") and callable(receipt.to_dict):
            raw_map = receipt.to_dict()
        elif isinstance(receipt, Mapping):
            raw_map = receipt
        else:
            raise TypeError(f"Unsupported receipt type: {type(receipt).__name__}")

        if raw_map is not None:
            supplied_sha = raw_map.get("receipt_sha256")
            has_supplied_sha = supplied_sha is not None and str(supplied_sha).strip() != ""
            if has_supplied_sha:
                if not verify_negative_ledger_entry(raw_map):
                    raise ValueError(
                        "Supplied receipt failed receipt_sha256 integrity verification"
                    )
                entry = NegativeLedgerEntryV1.from_dict(raw_map)
            else:
                r_arm_id = str(raw_map.get("arm_id") or arm_id)
                r_leader = str(raw_map.get("leader_arm_id") or leader_arm_id)
                r_placebo = (
                    str(raw_map["placebo_arm_id"])
                    if raw_map.get("placebo_arm_id") is not None
                    else placebo_arm_id
                )
                r_new_status = str(raw_map.get("new_status", "ELIMINATED"))
                r_key = str(raw_map.get("demotion_key") or demotion_key or "")
                entry = NegativeLedgerEntryV1.create(
                    arm_id=r_arm_id,
                    leader_arm_id=r_leader,
                    arm_mean=_validate_finite_float("arm_mean", raw_map.get("arm_mean", arm_mean)),
                    arm_n=int(raw_map.get("arm_n", arm_n)),
                    arm_width=_validate_finite_float("arm_width", raw_map.get("arm_width", arm_width)),
                    leader_mean=_validate_finite_float("leader_mean", raw_map.get("leader_mean", leader_mean)),
                    leader_n=int(raw_map.get("leader_n", leader_n)),
                    leader_width=_validate_finite_float("leader_width", raw_map.get("leader_width", leader_width)),
                    beaten_by_placebo=bool(raw_map.get("beaten_by_placebo", beaten_by_placebo)),
                    placebo_arm_id=r_placebo,
                    persona_pair_id=str(raw_map.get("persona_pair_id") or persona_pair_id),
                    position_slot=str(raw_map.get("position_slot") or position_slot),
                    task_family=str(raw_map.get("task_family") or task_family),
                    demotion_key=r_key,
                    reason=str(raw_map.get("reason") or reason),
                    previous_status=str(raw_map.get("previous_status", "ACTIVE")),
                    new_status=r_new_status,
                    ts_utc=str(raw_map["ts_utc"]) if raw_map.get("ts_utc") else ts_utc,
                    expires_at_utc=(
                        str(raw_map["expires_at_utc"])
                        if raw_map.get("expires_at_utc") is not None
                        else expires_at_utc
                    ),
                )
    else:
        entry = NegativeLedgerEntryV1.create(
            arm_id=arm_id,
            leader_arm_id=leader_arm_id,
            arm_mean=_validate_finite_float("arm_mean", arm_mean),
            arm_n=arm_n,
            arm_width=_validate_finite_float("arm_width", arm_width),
            leader_mean=_validate_finite_float("leader_mean", leader_mean),
            leader_n=leader_n,
            leader_width=_validate_finite_float("leader_width", leader_width),
            beaten_by_placebo=beaten_by_placebo,
            placebo_arm_id=placebo_arm_id,
            persona_pair_id=persona_pair_id,
            position_slot=position_slot,
            task_family=task_family,
            demotion_key=demotion_key,
            reason=reason,
            ts_utc=ts_utc,
            expires_at_utc=expires_at_utc,
        )

    canonical_key = (
        entry.demotion_key
        or f"{entry.arm_id}|{entry.placebo_arm_id or ''}|{entry.leader_arm_id}|{entry.new_status}"
    )
    if canonical_key != entry.demotion_key:
        entry = NegativeLedgerEntryV1.create(
            arm_id=entry.arm_id,
            leader_arm_id=entry.leader_arm_id,
            arm_mean=entry.arm_mean,
            arm_n=entry.arm_n,
            arm_width=entry.arm_width,
            leader_mean=entry.leader_mean,
            leader_n=entry.leader_n,
            leader_width=entry.leader_width,
            beaten_by_placebo=entry.beaten_by_placebo,
            placebo_arm_id=entry.placebo_arm_id,
            persona_pair_id=entry.persona_pair_id,
            position_slot=entry.position_slot,
            task_family=entry.task_family,
            demotion_key=canonical_key,
            reason=entry.reason,
            previous_status=entry.previous_status,
            new_status=entry.new_status,
            ts_utc=entry.ts_utc,
            schema_version=entry.schema_version,
        )

    with _cross_process_path_lock(target):
        if target.exists():
            with target.open("r", encoding="utf-8") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        existing = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(existing, Mapping):
                        continue
                    schema = existing.get("schema_version")
                    if schema is not None and str(schema) not in _ENTRY_COMPATIBLE_SCHEMAS:
                        continue
                    if "arm_id" not in existing or "leader_arm_id" not in existing:
                        continue
                    ex_sha = existing.get("receipt_sha256")
                    ex_key = existing.get("demotion_key")
                    if (ex_sha and ex_sha == entry.receipt_sha256) or (
                        ex_key
                        and normalize_demotion_key(str(ex_key))
                        == normalize_demotion_key(entry.demotion_key)
                    ):
                        return NegativeLedgerEntryV1.from_dict(existing)

        line_out = json.dumps(entry.to_dict(), sort_keys=True, ensure_ascii=True) + "\n"
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line_out)
            fh.flush()
            os.fsync(fh.fileno())
    return entry


__all__ = [
    "DEFAULT_NEGATIVE_LEDGER_REL",
    "NEGATIVE_LEDGER_SCHEMA_VERSION",
    "NegativeLedgerEntryV1",
    "append_placebo_demotion",
    "is_entry_expired",
    "load_negative_ledger",
    "normalize_demotion_key",
    "verify_negative_ledger_entry",
]
