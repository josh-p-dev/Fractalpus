"""Shift Capsule v1: compact, SHA-256 verified handoff capsules.

Pure standard library + ``fractalpus.storage_io``.
Folds file hashing and manifest digest helpers from the legacy
``scripts/shift_brief_cache.py`` CLI into a reusable, testable module with
a 5-Gate SHA-256 Freshness Proof and granular dependency invalidation.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path, PurePosixPath
from typing import Any

from fractalpus import storage_io

SCHEMA_VERSION = "shift_capsule/v1"
# Bounds the rendered prompt injection length in Python chars (not UTF-8 bytes
# or raw serialized JSON size).
MAX_CAPSULE_CHARS = 2400
# Per-item character caps to prevent a single oversized entry from bloating
# raw JSON or starving subsequent invariants/receipts during rendering.
_MAX_ITEM_CHARS = 512
_MAX_RENDER_ITEM_CHARS = 240

_VALID_FRESHNESS_STATUSES = frozenset(
    {"fresh", "partial_stale", "expired", "tampered"}
)

_REQUIRED_FIELDS = (
    "schema_version",
    "capsule_id",
    "scope_id",
    "wave_id",
    "git_head_sha",
    "created_utc",
    "expiry_utc",
    "max_chars",
    "covered_files_sha256",
    "combined_digest",
    "verified_receipts",
    "invariants",
    "blackboard_pointers",
)

__all__ = [
    "SCHEMA_VERSION",
    "MAX_CAPSULE_CHARS",
    "ShiftCapsuleV1",
    "_hash_file",
    "_combined_digest",
    "build_shift_capsule",
    "verify_shift_capsule",
    "save_shift_capsule",
    "load_shift_capsule",
    "render_capsule_injection",
]


def _hash_file(path: Path) -> tuple[str, int]:
    """Return ``(sha256_hex, size_bytes)`` for ``path`` using ``storage_io``."""
    target = Path(path)
    digest = storage_io.sha256_file(target)
    size = target.stat().st_size
    return digest, size


def _normalize_path(raw: str | Path, base_dir: str | Path | None = None) -> str:
    """Return a POSIX-normalized path, relative to ``base_dir`` when inside it."""
    text = str(raw).replace("\\", "/")
    if base_dir is not None:
        base_path = Path(base_dir)
        candidate = Path(text)
        if candidate.is_absolute():
            try:
                rel = candidate.resolve().relative_to(base_path.resolve())
                return rel.as_posix()
            except ValueError:
                try:
                    rel = candidate.relative_to(base_path)
                    return rel.as_posix()
                except ValueError:
                    pass
    norm = PurePosixPath(text).as_posix()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _combined_digest(files: list[dict[str, Any]] | dict[str, str]) -> str:
    """Compute the manifest SHA-256 over sorted ``f\"{path}\\0{sha256}\\n\"`` lines."""
    if isinstance(files, dict):
        pairs = sorted(
            (_normalize_path(path), str(sha256))
            for path, sha256 in files.items()
        )
    else:
        pairs = sorted(
            (_normalize_path(entry["path"]), str(entry["sha256"]))
            for entry in files
        )
    manifest = "".join(f"{path}\0{sha256}\n" for path, sha256 in pairs)
    return hashlib.sha256(manifest.encode("utf-8")).hexdigest()


def _format_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def _parse_utc(value: datetime | str | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Timestamp must be a non-empty ISO-8601 string")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def _normalize_depends_on(
    deps: Iterable[str | Path] | None,
    base_dir: str | Path | None = None,
) -> list[str]:
    if not deps:
        return []
    return sorted({_normalize_path(d, base_dir=base_dir) for d in deps})


def _normalize_receipt(
    receipt: dict[str, Any],
    base_dir: str | Path | None = None,
    *,
    stale: bool | None = None,
) -> dict[str, Any]:
    return {
        "cmd": str(receipt["cmd"]),
        "exit_code": int(receipt["exit_code"]),
        "depends_on": _normalize_depends_on(receipt.get("depends_on", ()), base_dir=base_dir),
        "stale": bool(receipt.get("stale", False)) if stale is None else bool(stale),
    }


def _normalize_invariant(
    invariant: dict[str, Any],
    base_dir: str | Path | None = None,
    *,
    stale: bool | None = None,
) -> dict[str, Any]:
    return {
        "text": str(invariant["text"]),
        "depends_on": _normalize_depends_on(invariant.get("depends_on", ()), base_dir=base_dir),
        "stale": bool(invariant.get("stale", False)) if stale is None else bool(stale),
    }


def _capsule_body_from_mapping(data: dict[str, Any]) -> dict[str, Any]:
    """Extract canonical hashable body excluding mutable freshness metadata."""
    receipts = [
        {
            "cmd": str(r["cmd"]),
            "exit_code": int(r["exit_code"]),
            "depends_on": _normalize_depends_on(r.get("depends_on", ())),
        }
        for r in data["verified_receipts"]
    ]
    invariants = [
        {
            "text": str(inv["text"]),
            "depends_on": _normalize_depends_on(inv.get("depends_on", ())),
        }
        for inv in data["invariants"]
    ]
    covered = {
        _normalize_path(k): str(v)
        for k, v in sorted(data["covered_files_sha256"].items())
    }
    return {
        "schema_version": str(data["schema_version"]),
        "scope_id": str(data["scope_id"]),
        "wave_id": str(data["wave_id"]),
        "git_head_sha": str(data["git_head_sha"]),
        "created_utc": str(data["created_utc"]),
        "expiry_utc": str(data["expiry_utc"]),
        "max_chars": int(data["max_chars"]),
        "covered_files_sha256": covered,
        "combined_digest": str(data["combined_digest"]),
        "verified_receipts": receipts,
        "invariants": invariants,
        "blackboard_pointers": [str(p) for p in data["blackboard_pointers"]],
    }


@dataclass(frozen=True)
class ShiftCapsuleV1:
    """Immutable representation of a ``shift_capsule/v1`` artifact."""

    schema_version: str = SCHEMA_VERSION
    capsule_id: str = ""
    scope_id: str = ""
    wave_id: str = ""
    git_head_sha: str = ""
    created_utc: str = ""
    expiry_utc: str = ""
    max_chars: int = MAX_CAPSULE_CHARS
    covered_files_sha256: dict[str, str] = field(default_factory=dict)
    combined_digest: str = ""
    verified_receipts: list[dict[str, Any]] = field(default_factory=list)
    invariants: list[dict[str, Any]] = field(default_factory=list)
    blackboard_pointers: list[str] = field(default_factory=list)
    stale_files: list[str] = field(default_factory=list)
    freshness_status: str = "fresh"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "capsule_id": self.capsule_id,
            "scope_id": self.scope_id,
            "wave_id": self.wave_id,
            "git_head_sha": self.git_head_sha,
            "created_utc": self.created_utc,
            "expiry_utc": self.expiry_utc,
            "max_chars": self.max_chars,
            "covered_files_sha256": dict(self.covered_files_sha256),
            "combined_digest": self.combined_digest,
            "verified_receipts": [
                {
                    "cmd": r["cmd"],
                    "exit_code": r["exit_code"],
                    "depends_on": list(r["depends_on"]),
                    "stale": bool(r.get("stale", False)),
                }
                for r in self.verified_receipts
            ],
            "invariants": [
                {
                    "text": inv["text"],
                    "depends_on": list(inv["depends_on"]),
                    "stale": bool(inv.get("stale", False)),
                }
                for inv in self.invariants
            ],
            "blackboard_pointers": list(self.blackboard_pointers),
            "stale_files": list(self.stale_files),
            "freshness_status": self.freshness_status,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ShiftCapsuleV1:
        if not isinstance(data, dict):
            raise ValueError("ShiftCapsuleV1 data must be a dict")
        raw_status = data.get("freshness_status")
        status = (
            raw_status
            if isinstance(raw_status, str) and raw_status in _VALID_FRESHNESS_STATUSES
            else "tampered"
        )
        return cls(
            schema_version=str(data.get("schema_version", "")),
            capsule_id=str(data.get("capsule_id", "")),
            scope_id=str(data.get("scope_id", "")),
            wave_id=str(data.get("wave_id", "")),
            git_head_sha=str(data.get("git_head_sha", "")),
            created_utc=str(data.get("created_utc", "")),
            expiry_utc=str(data.get("expiry_utc", "")),
            max_chars=int(data.get("max_chars", MAX_CAPSULE_CHARS)),
            covered_files_sha256={
                _normalize_path(k): str(v)
                for k, v in (data.get("covered_files_sha256") or {}).items()
            },
            combined_digest=str(data.get("combined_digest", "")),
            verified_receipts=[
                _normalize_receipt(r)
                for r in (data.get("verified_receipts") or [])
            ],
            invariants=[
                _normalize_invariant(inv)
                for inv in (data.get("invariants") or [])
            ],
            blackboard_pointers=[
                str(p) for p in (data.get("blackboard_pointers") or [])
            ],
            stale_files=[
                _normalize_path(p) for p in (data.get("stale_files") or [])
            ],
            freshness_status=status,
        )


def _tampered_capsule(raw: Any) -> ShiftCapsuleV1:
    if isinstance(raw, ShiftCapsuleV1):
        base = raw
        return ShiftCapsuleV1(
            schema_version=base.schema_version,
            capsule_id=base.capsule_id,
            scope_id=base.scope_id,
            wave_id=base.wave_id,
            git_head_sha=base.git_head_sha,
            created_utc=base.created_utc,
            expiry_utc=base.expiry_utc,
            max_chars=base.max_chars,
            covered_files_sha256=dict(base.covered_files_sha256),
            combined_digest=base.combined_digest,
            verified_receipts=[dict(r, depends_on=list(r.get("depends_on", ()))) for r in base.verified_receipts],
            invariants=[dict(i, depends_on=list(i.get("depends_on", ()))) for i in base.invariants],
            blackboard_pointers=list(base.blackboard_pointers),
            stale_files=list(base.stale_files),
            freshness_status="tampered",
        )
    if isinstance(raw, dict):
        try:
            covered = raw.get("covered_files_sha256")
            covered_map = (
                {_normalize_path(k): str(v) for k, v in covered.items()}
                if isinstance(covered, dict)
                else {}
            )
            max_chars_raw = raw.get("max_chars", MAX_CAPSULE_CHARS)
            max_chars = (
                max_chars_raw
                if isinstance(max_chars_raw, int) and not isinstance(max_chars_raw, bool)
                else MAX_CAPSULE_CHARS
            )
            receipts_raw = raw.get("verified_receipts")
            receipts: list[dict[str, Any]] = []
            if isinstance(receipts_raw, list):
                for item in receipts_raw:
                    if isinstance(item, dict) and "cmd" in item and "exit_code" in item:
                        try:
                            receipts.append(_normalize_receipt(item))
                        except (TypeError, ValueError):
                            pass
            invariants_raw = raw.get("invariants")
            invariants: list[dict[str, Any]] = []
            if isinstance(invariants_raw, list):
                for item in invariants_raw:
                    if isinstance(item, dict) and "text" in item:
                        try:
                            invariants.append(_normalize_invariant(item))
                        except (TypeError, ValueError):
                            pass
            pointers_raw = raw.get("blackboard_pointers")
            pointers = [str(p) for p in pointers_raw] if isinstance(pointers_raw, list) else []
            stale_raw = raw.get("stale_files")
            stale_files = (
                [_normalize_path(p) for p in stale_raw]
                if isinstance(stale_raw, list)
                else []
            )
            return ShiftCapsuleV1(
                schema_version=str(raw.get("schema_version", "")),
                capsule_id=str(raw.get("capsule_id", "")),
                scope_id=str(raw.get("scope_id", "")),
                wave_id=str(raw.get("wave_id", "")),
                git_head_sha=str(raw.get("git_head_sha", "")),
                created_utc=str(raw.get("created_utc", "")),
                expiry_utc=str(raw.get("expiry_utc", "")),
                max_chars=max_chars,
                covered_files_sha256=covered_map,
                combined_digest=str(raw.get("combined_digest", "")),
                verified_receipts=receipts,
                invariants=invariants,
                blackboard_pointers=pointers,
                stale_files=stale_files,
                freshness_status="tampered",
            )
        except Exception:
            pass
    return ShiftCapsuleV1(freshness_status="tampered")


def _validate_gate1_schema(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    for key in _REQUIRED_FIELDS:
        if key not in data:
            return False
    if data["schema_version"] != SCHEMA_VERSION:
        return False
    for str_key in (
        "capsule_id",
        "scope_id",
        "wave_id",
        "git_head_sha",
        "created_utc",
        "expiry_utc",
        "combined_digest",
    ):
        if not isinstance(data[str_key], str) or not data[str_key]:
            return False
    max_chars = data["max_chars"]
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0:
        return False
    covered = data["covered_files_sha256"]
    if not isinstance(covered, dict):
        return False
    for k, v in covered.items():
        if not isinstance(k, str) or not isinstance(v, str) or not k or not v:
            return False
    receipts = data["verified_receipts"]
    if not isinstance(receipts, list):
        return False
    for rec in receipts:
        if not isinstance(rec, dict):
            return False
        if not isinstance(rec.get("cmd"), str):
            return False
        if isinstance(rec.get("exit_code"), bool) or not isinstance(rec.get("exit_code"), int):
            return False
        deps = rec.get("depends_on")
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            return False
        if "stale" in rec and not isinstance(rec["stale"], bool):
            return False
    invariants = data["invariants"]
    if not isinstance(invariants, list):
        return False
    for inv in invariants:
        if not isinstance(inv, dict):
            return False
        if not isinstance(inv.get("text"), str):
            return False
        deps = inv.get("depends_on")
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            return False
        if "stale" in inv and not isinstance(inv["stale"], bool):
            return False
    pointers = data["blackboard_pointers"]
    if not isinstance(pointers, list) or not all(isinstance(p, str) for p in pointers):
        return False
    try:
        _parse_utc(data["created_utc"])
        _parse_utc(data["expiry_utc"])
    except ValueError:
        return False
    return True


def build_shift_capsule(
    *,
    scope_id: str,
    wave_id: str,
    git_head_sha: str,
    covered_files: Iterable[str | Path],
    base_dir: str | Path | None = None,
    verified_receipts: Iterable[dict[str, Any]] = (),
    invariants: Iterable[dict[str, Any]] = (),
    blackboard_pointers: Iterable[str] = (),
    ttl_seconds: float = 86400.0,
    max_chars: int = MAX_CAPSULE_CHARS,
    now: datetime | str | None = None,
) -> ShiftCapsuleV1:
    """Build a fresh, SHA-256 signed ``ShiftCapsuleV1``."""
    base_path = Path(base_dir) if base_dir is not None else None
    covered_map: dict[str, str] = {}
    for raw_path in covered_files:
        norm_key = _normalize_path(raw_path, base_dir=base_path)
        disk_path = Path(str(raw_path).replace("\\", "/"))
        if not disk_path.is_absolute() and base_path is not None:
            disk_path = base_path / norm_key
        if not disk_path.is_file():
            raise FileNotFoundError(f"Covered file not found: {disk_path}")
        digest, _size = _hash_file(disk_path)
        covered_map[norm_key] = digest

    covered_map = dict(sorted(covered_map.items()))
    combined = _combined_digest(covered_map)

    clamped_max_chars = max(1, min(int(max_chars), MAX_CAPSULE_CHARS))

    norm_receipts = [
        _normalize_receipt(r, base_dir=base_path, stale=False)
        for r in verified_receipts
    ]
    norm_invariants = [
        {
            **inv,
            "text": _truncate(inv["text"], _MAX_ITEM_CHARS),
        }
        for inv in (
            _normalize_invariant(item, base_dir=base_path, stale=False)
            for item in invariants
        )
    ]
    norm_pointers = [_truncate(str(p), _MAX_ITEM_CHARS) for p in blackboard_pointers]

    created_dt = _parse_utc(now)
    expiry_dt = created_dt + timedelta(seconds=float(ttl_seconds))
    created_utc = _format_utc(created_dt)
    expiry_utc = _format_utc(expiry_dt)

    body_source = {
        "schema_version": SCHEMA_VERSION,
        "scope_id": str(scope_id),
        "wave_id": str(wave_id),
        "git_head_sha": str(git_head_sha),
        "created_utc": created_utc,
        "expiry_utc": expiry_utc,
        "max_chars": clamped_max_chars,
        "covered_files_sha256": covered_map,
        "combined_digest": combined,
        "verified_receipts": norm_receipts,
        "invariants": norm_invariants,
        "blackboard_pointers": norm_pointers,
    }
    capsule_id = storage_io.sha256_canonical(_capsule_body_from_mapping(body_source))

    return ShiftCapsuleV1(
        schema_version=SCHEMA_VERSION,
        capsule_id=capsule_id,
        scope_id=str(scope_id),
        wave_id=str(wave_id),
        git_head_sha=str(git_head_sha),
        created_utc=created_utc,
        expiry_utc=expiry_utc,
        max_chars=clamped_max_chars,
        covered_files_sha256=covered_map,
        combined_digest=combined,
        verified_receipts=norm_receipts,
        invariants=norm_invariants,
        blackboard_pointers=norm_pointers,
        stale_files=[],
        freshness_status="fresh",
    )


def verify_shift_capsule(
    capsule: ShiftCapsuleV1 | dict[str, Any],
    *,
    base_dir: str | Path | None = None,
    now: datetime | str | None = None,
) -> ShiftCapsuleV1:
    """Verify ``capsule`` using the 5-Gate SHA-256 Freshness Proof.

    Gates:
      1. Schema & required fields check -> ``tampered`` on failure.
      2. Body digest integrity (``capsule_id == sha256_canonical(body)``) -> ``tampered``.
      3. Expiry check (``now > expiry_utc``) -> ``expired``.
      4. Covered-files SHA-256 & ``combined_digest`` verification -> ``tampered`` on
         ``combined_digest`` mismatch; missing/modified files recorded in ``stale_files``.
      5. Granular dependency invalidation -> flip ONLY receipts/invariants whose
         ``depends_on`` intersect ``stale_files`` to ``stale=True`` (``partial_stale``).
    """
    data = capsule.to_dict() if isinstance(capsule, ShiftCapsuleV1) else capsule

    # Gate 1: Schema & required fields check.
    if not _validate_gate1_schema(data):
        return _tampered_capsule(capsule)

    # Gate 2: Capsule body digest integrity.
    body = _capsule_body_from_mapping(data)
    expected_id = storage_io.sha256_canonical(body)
    if data["capsule_id"] != expected_id:
        return _tampered_capsule(data)

    # Gate 3: Expiry check.
    now_dt = _parse_utc(now)
    expiry_dt = _parse_utc(data["expiry_utc"])
    parsed = ShiftCapsuleV1.from_dict(data)
    if now_dt > expiry_dt:
        return ShiftCapsuleV1(
            schema_version=parsed.schema_version,
            capsule_id=parsed.capsule_id,
            scope_id=parsed.scope_id,
            wave_id=parsed.wave_id,
            git_head_sha=parsed.git_head_sha,
            created_utc=parsed.created_utc,
            expiry_utc=parsed.expiry_utc,
            max_chars=parsed.max_chars,
            covered_files_sha256=dict(parsed.covered_files_sha256),
            combined_digest=parsed.combined_digest,
            verified_receipts=[dict(r, depends_on=list(r["depends_on"])) for r in parsed.verified_receipts],
            invariants=[dict(i, depends_on=list(i["depends_on"])) for i in parsed.invariants],
            blackboard_pointers=list(parsed.blackboard_pointers),
            stale_files=[],
            freshness_status="expired",
        )

    # Gate 4: combined_digest integrity + covered files SHA-256 verification.
    expected_combined = _combined_digest(parsed.covered_files_sha256)
    if parsed.combined_digest != expected_combined:
        return _tampered_capsule(data)

    base_path = Path(base_dir) if base_dir is not None else None
    stale_files: list[str] = []
    for norm_path, expected_sha in sorted(parsed.covered_files_sha256.items()):
        disk_path = Path(norm_path)
        if not disk_path.is_absolute() and base_path is not None:
            disk_path = base_path / norm_path
        if not disk_path.is_file():
            stale_files.append(norm_path)
            continue
        actual_sha, _size = _hash_file(disk_path)
        if actual_sha != expected_sha:
            stale_files.append(norm_path)

    stale_set = set(stale_files)

    # Gate 5: Granular dependency invalidation.
    updated_receipts = [
        {
            "cmd": r["cmd"],
            "exit_code": r["exit_code"],
            "depends_on": list(r["depends_on"]),
            "stale": bool(stale_set.intersection(r["depends_on"])),
        }
        for r in parsed.verified_receipts
    ]
    updated_invariants = [
        {
            "text": inv["text"],
            "depends_on": list(inv["depends_on"]),
            "stale": bool(stale_set.intersection(inv["depends_on"])),
        }
        for inv in parsed.invariants
    ]

    status = "partial_stale" if stale_files else "fresh"
    return ShiftCapsuleV1(
        schema_version=parsed.schema_version,
        capsule_id=parsed.capsule_id,
        scope_id=parsed.scope_id,
        wave_id=parsed.wave_id,
        git_head_sha=parsed.git_head_sha,
        created_utc=parsed.created_utc,
        expiry_utc=parsed.expiry_utc,
        max_chars=parsed.max_chars,
        covered_files_sha256=dict(parsed.covered_files_sha256),
        combined_digest=parsed.combined_digest,
        verified_receipts=updated_receipts,
        invariants=updated_invariants,
        blackboard_pointers=list(parsed.blackboard_pointers),
        stale_files=sorted(stale_files),
        freshness_status=status,
    )


def save_shift_capsule(path: str | Path, capsule: ShiftCapsuleV1) -> None:
    """Atomically save ``capsule`` as JSON using ``storage_io.atomic_write_json``."""
    storage_io.atomic_write_json(Path(path), capsule.to_dict())


def load_shift_capsule(path: str | Path) -> ShiftCapsuleV1:
    """Load a ``ShiftCapsuleV1`` from a JSON file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return ShiftCapsuleV1.from_dict(data)


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


def render_capsule_injection(
    capsule: ShiftCapsuleV1,
    max_chars: int = MAX_CAPSULE_CHARS,
) -> str:
    """Render a compact prompt injection string strictly bounded by
    ``min(max_chars, capsule.max_chars, MAX_CAPSULE_CHARS)`` Python chars.

    Priority order:
      1. Header (schema, id, scope, wave, git head, freshness_status)
      2. ``stale_files`` (when non-empty)
      3. Non-stale ``invariants`` (per-item capped so no single entry starves later items)
      4. Non-stale ``verified_receipts``
      5. ``blackboard_pointers``
      6. Stale ``invariants`` / ``verified_receipts`` (if space remains)
    """
    limit = max(0, min(int(max_chars), int(capsule.max_chars), MAX_CAPSULE_CHARS))
    if limit <= 0:
        return ""
    item_limit = min(_MAX_RENDER_ITEM_CHARS, max(32, limit // 4))

    short_id = capsule.capsule_id[:12]
    short_head = capsule.git_head_sha[:12]
    lines: list[str] = [
        (
            f"[{capsule.schema_version}] id={short_id} scope={capsule.scope_id} "
            f"wave={capsule.wave_id} head={short_head} status={capsule.freshness_status}"
        )
    ]

    if capsule.stale_files:
        lines.append("stale_files: " + ", ".join(capsule.stale_files))

    fresh_invariants = [i for i in capsule.invariants if not i.get("stale", False)]
    stale_invariants = [i for i in capsule.invariants if i.get("stale", False)]
    fresh_receipts = [r for r in capsule.verified_receipts if not r.get("stale", False)]
    stale_receipts = [r for r in capsule.verified_receipts if r.get("stale", False)]

    if fresh_invariants:
        lines.append("invariants:")
        for inv in fresh_invariants:
            lines.append(f"- {_truncate(str(inv['text']), item_limit)}")

    if fresh_receipts:
        lines.append("receipts:")
        for rec in fresh_receipts:
            lines.append(f"- [exit={rec['exit_code']}] {_truncate(str(rec['cmd']), item_limit)}")

    if capsule.blackboard_pointers:
        lines.append("pointers:")
        for ptr in capsule.blackboard_pointers:
            lines.append(f"- {_truncate(str(ptr), item_limit)}")

    if stale_invariants:
        lines.append("stale_invariants:")
        for inv in stale_invariants:
            lines.append(f"- [STALE] {_truncate(str(inv['text']), item_limit)}")

    if stale_receipts:
        lines.append("stale_receipts:")
        for rec in stale_receipts:
            lines.append(f"- [STALE exit={rec['exit_code']}] {_truncate(str(rec['cmd']), item_limit)}")

    header = lines[0]
    if len(header) >= limit:
        return _truncate(header, limit)

    out_lines = [header]
    used = len(header)
    for line in lines[1:]:
        addition = 1 + len(line)  # newline + line
        if used + addition <= limit:
            out_lines.append(line)
            used += addition
        else:
            remaining = limit - used - 1
            if remaining > 3:
                out_lines.append(_truncate(line, remaining))
            break

    rendered = "\n".join(out_lines)
    return _truncate(rendered, limit)
