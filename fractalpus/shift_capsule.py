"""Shift Capsule v1: compact, SHA-256 verified handoff capsules.

Pure standard library + ``fractalpus.storage_io``.
Folds file hashing and manifest digest helpers from the legacy
``scripts/shift_brief_cache.py`` CLI into a reusable, testable module with
a 5-Gate SHA-256 Freshness Proof and granular dependency invalidation.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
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
    "MAX_CAPSULE_CHARS",
    "SCHEMA_VERSION",
    "ShiftCapsuleV1",
    "ShiftHandoffSynthesisResult",
    "ThreeGearVerificationResult",
    "_combined_digest",
    "_hash_file",
    "build_shift_capsule",
    "load_shift_capsule",
    "render_capsule_injection",
    "save_shift_capsule",
    "synthesize_handoff_capsule",
    "verify_handoff_three_gear",
    "verify_shift_capsule",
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
            raise ValueError("ShiftCapsuleV1 data must be a dict")  # noqa: TRY004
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
        except (TypeError, ValueError, KeyError, AttributeError):
            return ShiftCapsuleV1(freshness_status="tampered")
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


# ---------------------------------------------------------------------------
# Lazy model resolution (zero hardcoded model slug literals)
# ---------------------------------------------------------------------------

_VALID_S1_DECISIONS = frozenset({"act", "escalate", "hold"})


def _resolve_s1_model() -> str | None:
    """Resolve the hosted System-1 model id lazily from ``budget.ledger``."""
    try:
        from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID

        return str(HOSTED_JEV_MODEL_ID) if HOSTED_JEV_MODEL_ID else None
    except ImportError:
        return None


def _resolve_s2_model() -> str | None:
    """Resolve the System-2 floor model id lazily from ``openrouter_floor``."""
    try:
        from fractalpus.smartscripts.s2_providers.openrouter_floor import (
            DEFAULT_OPENROUTER_FLOOR_MODEL,
        )

        return (
            str(DEFAULT_OPENROUTER_FLOOR_MODEL)
            if DEFAULT_OPENROUTER_FLOOR_MODEL
            else None
        )
    except ImportError:
        return None


# ---------------------------------------------------------------------------
# 3-Gear SmartScript verification & lossless shift handoff synthesis
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ThreeGearVerificationResult:
    """Outcome of running S0 -> S1 -> S2 verification on a shift capsule."""

    overall_status: str  # "verified" | "partial_stale" | "healed" | "approved" | "escalated" | "rejected"
    s0_status: str  # "fresh" | "partial_stale" | "expired" | "tampered"
    s0_stale_files: tuple[str, ...] = ()
    s1_model: str | None = None
    s1_decision: str = "unavailable"  # "act" | "escalate" | "hold" | "skipped_tampered" | "skipped_expired" | "unavailable"
    s1_confidence: float | None = None
    s1_rationale: str = ""
    s2_model: str | None = None
    s2_invoked: bool = False
    s2_status: str = "not_needed"  # "not_needed" | "healed" | "approved" | "rejected" | "skipped_tampered" | "skipped_expired" | "unavailable"
    s2_healing_actions: tuple[str, ...] = ()
    gears_executed: tuple[str, ...] = ()
    capsule: ShiftCapsuleV1 = field(default_factory=ShiftCapsuleV1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status,
            "s0_status": self.s0_status,
            "s0_stale_files": list(self.s0_stale_files),
            "s1_model": self.s1_model,
            "s1_decision": self.s1_decision,
            "s1_confidence": self.s1_confidence,
            "s1_rationale": self.s1_rationale,
            "s2_model": self.s2_model,
            "s2_invoked": self.s2_invoked,
            "s2_status": self.s2_status,
            "s2_healing_actions": list(self.s2_healing_actions),
            "gears_executed": list(self.gears_executed),
            "capsule": self.capsule.to_dict(),
        }


@dataclass(frozen=True)
class ShiftHandoffSynthesisResult:
    """Outcome of lossless zero-compaction shift handoff synthesis."""

    capsule: ShiftCapsuleV1
    injection: str
    handoff_digest: str
    preserved_intent_count: int
    preserved_invariant_count: int
    preserved_receipt_count: int
    preserved_pointer_count: int
    carried_forward_count: int
    quarantined_previous_status: str | None
    overflow_pointer: str | None
    lossless: bool
    verification: ThreeGearVerificationResult | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "capsule": self.capsule.to_dict(),
            "injection": self.injection,
            "handoff_digest": self.handoff_digest,
            "preserved_intent_count": self.preserved_intent_count,
            "preserved_invariant_count": self.preserved_invariant_count,
            "preserved_receipt_count": self.preserved_receipt_count,
            "preserved_pointer_count": self.preserved_pointer_count,
            "carried_forward_count": self.carried_forward_count,
            "quarantined_previous_status": self.quarantined_previous_status,
            "overflow_pointer": self.overflow_pointer,
            "lossless": self.lossless,
            "verification": (
                self.verification.to_dict() if self.verification is not None else None
            ),
        }


def _invoke_live_s1(
    payload: dict[str, Any],
    *,
    model: str | None,
) -> Mapping[str, Any] | None:
    """Lazily call ``fractalpus.smartscripts.jev_s1_adapter.ask_s1_pack``."""
    try:
        from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack
    except ImportError:
        return None

    questions = [
        {
            "id": "handoff_integrity",
            "type": "noul",
            "instructions": (
                "Is this shift handoff capsule internally consistent and safe to "
                "act on without System-2 escalation?"
            ),
        }
    ]
    call_kwargs: dict[str, Any] = {}
    if model is not None:
        call_kwargs["model"] = model
    decision = ask_s1_pack(payload, questions, **call_kwargs)
    return {
        "decision": getattr(decision, "tri_state", "escalate"),
        "confidence": getattr(decision, "confidence", None),
        "rationale": str(
            getattr(decision, "error", None)
            or getattr(decision, "skipped_reason", None)
            or ""
        ),
        "model": getattr(decision, "answered_model", None) or model,
    }


def _invoke_live_s2(
    payload: dict[str, Any],
    *,
    model: str | None,
    base_dir: str | Path | None,
) -> Mapping[str, Any] | None:
    """Lazily call ``OpenRouterFloorProvider`` for System-2 review/healing."""
    try:
        from fractalpus.smartscripts.s2_providers.base import MultimodalS2Request
        from fractalpus.smartscripts.s2_providers.openrouter_floor import (
            OpenRouterFloorProvider,
        )
    except ImportError:
        return None

    provider = OpenRouterFloorProvider(model=model)
    if not provider.is_available(cwd=base_dir):
        return None

    request = MultimodalS2Request(
        prompt=json.dumps(payload, sort_keys=True, default=str),
        model=model,
        repo_root=Path(base_dir) if base_dir is not None else None,
        metadata={
            "s0_status": payload.get("s0_status"),
            "stale_files": list(payload.get("stale_files", ())),
        },
    )
    response = provider.invoke(request)
    if isinstance(response.payload, Mapping):
        result = dict(response.payload)
        result.setdefault("model", response.model or model)
        return result
    if response.status != "ok":
        return {
            "status": "rejected",
            "healing_actions": [],
            "model": response.model or model,
        }
    return {
        "status": "approved",
        "healing_actions": [],
        "model": response.model or model,
    }


def verify_handoff_three_gear(
    capsule: ShiftCapsuleV1 | dict[str, Any],
    *,
    base_dir: str | Path | None = None,
    now: datetime | str | None = None,
    s1_verifier: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    s2_healer: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    allow_live_s1: bool = False,
    allow_live_s2: bool = False,
) -> ThreeGearVerificationResult:
    """Verify a shift handoff capsule through the S0 -> S1 -> S2 3-Gear pipeline.

    - Gate S0 always runs the deterministic 5-Gate SHA-256 Freshness Proof.
      ``tampered`` or ``expired`` capsules fail closed immediately.
    - Gate S1 invokes ``s1_verifier`` (or lazily ``ask_s1_pack`` when
      ``allow_live_s1=True``).
    - Gate S2 runs when ``s0_status == "partial_stale"`` or S1 returns
      ``escalate``, ``hold``, or ``unavailable``. A healed capsule returned by
      S2 is re-verified through S0 before acceptance.
    """
    s0_capsule = verify_shift_capsule(capsule, base_dir=base_dir, now=now)
    s0_status = s0_capsule.freshness_status
    s0_stale_files = tuple(s0_capsule.stale_files)

    if s0_status in ("tampered", "expired"):
        skip_token = f"skipped_{s0_status}"
        return ThreeGearVerificationResult(
            overall_status="rejected",
            s0_status=s0_status,
            s0_stale_files=s0_stale_files,
            s1_model=None,
            s1_decision=skip_token,
            s1_confidence=None,
            s1_rationale="",
            s2_model=None,
            s2_invoked=False,
            s2_status=skip_token,
            s2_healing_actions=(),
            gears_executed=("S0",),
            capsule=s0_capsule,
        )

    gears_executed: list[str] = ["S0"]
    s1_model = _resolve_s1_model()
    s2_model = _resolve_s2_model()

    # Gate S1
    s1_payload: dict[str, Any] = {
        "capsule_id": s0_capsule.capsule_id,
        "scope_id": s0_capsule.scope_id,
        "wave_id": s0_capsule.wave_id,
        "s0_status": s0_status,
        "stale_files": list(s0_stale_files),
        "invariants": [
            dict(inv, depends_on=list(inv.get("depends_on", ())))
            for inv in s0_capsule.invariants
        ],
        "verified_receipts": [
            dict(rec, depends_on=list(rec.get("depends_on", ())))
            for rec in s0_capsule.verified_receipts
        ],
        "blackboard_pointers": list(s0_capsule.blackboard_pointers),
        "model": s1_model,
    }

    s1_decision = "unavailable"
    s1_confidence: float | None = None
    s1_rationale = ""
    raw_s1: Mapping[str, Any] | None = None

    if s1_verifier is not None:
        raw_s1 = s1_verifier(s1_payload)
        gears_executed.append("S1")
    elif allow_live_s1:
        raw_s1 = _invoke_live_s1(s1_payload, model=s1_model)
        if raw_s1 is not None:
            gears_executed.append("S1")

    if raw_s1 is not None:
        raw_dec = str(raw_s1.get("decision", "")).strip().lower()
        s1_decision = raw_dec if raw_dec in _VALID_S1_DECISIONS else "escalate"
        raw_conf = raw_s1.get("confidence")
        if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
            s1_confidence = float(raw_conf)
        s1_rationale = str(raw_s1.get("rationale", "") or "")
        if raw_s1.get("model"):
            s1_model = str(raw_s1["model"])

    # Determine whether Gate S2 is needed
    s2_needed = (s0_status == "partial_stale") or (
        s1_decision in ("escalate", "hold", "unavailable")
    )
    if not s2_needed:
        return ThreeGearVerificationResult(
            overall_status="verified",
            s0_status=s0_status,
            s0_stale_files=s0_stale_files,
            s1_model=s1_model,
            s1_decision=s1_decision,
            s1_confidence=s1_confidence,
            s1_rationale=s1_rationale,
            s2_model=s2_model,
            s2_invoked=False,
            s2_status="not_needed",
            s2_healing_actions=(),
            gears_executed=tuple(gears_executed),
            capsule=s0_capsule,
        )

    # Gate S2
    s2_payload: dict[str, Any] = {
        "s0_status": s0_status,
        "stale_files": list(s0_stale_files),
        "s1_decision": s1_decision,
        "s1_confidence": s1_confidence,
        "s1_rationale": s1_rationale,
        "capsule": s0_capsule.to_dict(),
        "model": s2_model,
    }

    s2_invoked = False
    raw_s2: Mapping[str, Any] | None = None
    if s2_healer is not None:
        raw_s2 = s2_healer(s2_payload)
        s2_invoked = True
        gears_executed.append("S2")
    elif allow_live_s2:
        raw_s2 = _invoke_live_s2(s2_payload, model=s2_model, base_dir=base_dir)
        if raw_s2 is not None:
            s2_invoked = True
            gears_executed.append("S2")

    if raw_s2 is None:
        return ThreeGearVerificationResult(
            overall_status="escalated",
            s0_status=s0_status,
            s0_stale_files=s0_stale_files,
            s1_model=s1_model,
            s1_decision=s1_decision,
            s1_confidence=s1_confidence,
            s1_rationale=s1_rationale,
            s2_model=s2_model,
            s2_invoked=False,
            s2_status="unavailable",
            s2_healing_actions=(),
            gears_executed=tuple(gears_executed),
            capsule=s0_capsule,
        )

    if raw_s2.get("model"):
        s2_model = str(raw_s2["model"])
    actions_raw = raw_s2.get("healing_actions", ())
    s2_healing_actions = (
        tuple(str(a) for a in actions_raw)
        if isinstance(actions_raw, (list, tuple))
        else ()
    )
    raw_s2_status = str(raw_s2.get("status", "")).strip().lower()

    if raw_s2_status == "healed" and raw_s2.get("healed_capsule") is not None:
        reverified = verify_shift_capsule(
            raw_s2["healed_capsule"], base_dir=base_dir, now=now
        )
        if reverified.freshness_status in ("fresh", "partial_stale"):
            s2_status = "healed"
            overall_status = "healed"
            final_capsule = reverified
        else:
            s2_status = "rejected"
            overall_status = "rejected"
            final_capsule = reverified
    elif raw_s2_status == "approved":
        s2_status = "approved"
        overall_status = "partial_stale" if s0_status == "partial_stale" else "approved"
        final_capsule = s0_capsule
    else:
        s2_status = "rejected"
        overall_status = "rejected"
        final_capsule = s0_capsule

    return ThreeGearVerificationResult(
        overall_status=overall_status,
        s0_status=s0_status,
        s0_stale_files=s0_stale_files,
        s1_model=s1_model,
        s1_decision=s1_decision,
        s1_confidence=s1_confidence,
        s1_rationale=s1_rationale,
        s2_model=s2_model,
        s2_invoked=s2_invoked,
        s2_status=s2_status,
        s2_healing_actions=s2_healing_actions,
        gears_executed=tuple(gears_executed),
        capsule=final_capsule,
    )


def _normalize_intent_item(
    item: str | dict[str, Any],
    base_dir: str | Path | None = None,
) -> dict[str, Any]:
    if isinstance(item, str):
        text = item
        deps: list[str] = []
    elif isinstance(item, Mapping):
        text = str(item["text"])
        deps = _normalize_depends_on(item.get("depends_on", ()), base_dir=base_dir)
    else:
        raise TypeError(f"Intent item must be str or mapping, got {type(item).__name__}")
    if not text.startswith("[INTENT]"):
        text = f"[INTENT] {text}"
    return {"text": text, "depends_on": deps, "stale": False}


def _is_render_truncated(capsule: ShiftCapsuleV1, injection: str) -> bool:
    """Return True if any invariant, receipt, or pointer was omitted or truncated."""
    rendered_lines = set(injection.splitlines())
    for inv in capsule.invariants:
        prefix = "- [STALE] " if inv.get("stale", False) else "- "
        if f"{prefix}{inv['text']}" not in rendered_lines:
            return True
    for rec in capsule.verified_receipts:
        prefix = (
            f"- [STALE exit={rec['exit_code']}] "
            if rec.get("stale", False)
            else f"- [exit={rec['exit_code']}] "
        )
        if f"{prefix}{rec['cmd']}" not in rendered_lines:
            return True
    for ptr in capsule.blackboard_pointers:
        if f"- {ptr}" not in rendered_lines:
            return True
    return False


def synthesize_handoff_capsule(
    *,
    scope_id: str,
    wave_id: str,
    git_head_sha: str,
    covered_files: Iterable[str | Path],
    base_dir: str | Path | None = None,
    intent_items: Iterable[str | dict[str, Any]] = (),
    verified_receipts: Iterable[dict[str, Any]] = (),
    invariants: Iterable[dict[str, Any]] = (),
    blackboard_pointers: Iterable[str] = (),
    previous_capsule: ShiftCapsuleV1 | dict[str, Any] | None = None,
    archive_path: str | Path | None = None,
    ttl_seconds: float = 86400.0,
    max_chars: int = MAX_CAPSULE_CHARS,
    now: datetime | str | None = None,
    verify_three_gear: bool = False,
    s1_verifier: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    s2_healer: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    allow_live_s1: bool = False,
    allow_live_s2: bool = False,
) -> ShiftHandoffSynthesisResult:
    """Synthesize a lossless, zero-compaction ``ShiftCapsuleV1`` handoff artifact."""
    norm_intents = [
        _normalize_intent_item(item, base_dir=base_dir) for item in intent_items
    ]
    current_invariants = [
        _normalize_invariant(inv, base_dir=base_dir, stale=False) for inv in invariants
    ]
    current_receipts = [
        _normalize_receipt(rec, base_dir=base_dir, stale=False)
        for rec in verified_receipts
    ]
    current_pointers = [str(ptr) for ptr in blackboard_pointers]

    quarantined_previous_status: str | None = None
    carried_invariants: list[dict[str, Any]] = []
    carried_receipts: list[dict[str, Any]] = []
    carried_pointers: list[str] = []
    carried_forward_count = 0
    quarantine_pointers: list[str] = []

    if previous_capsule is not None:
        prev_verified = verify_shift_capsule(
            previous_capsule, base_dir=base_dir, now=now
        )
        if prev_verified.freshness_status in ("tampered", "expired"):
            quarantined_previous_status = prev_verified.freshness_status
            quarantine_pointers.append(
                f"quarantined_previous:{prev_verified.freshness_status}:{prev_verified.capsule_id[:12]}"
            )
        else:
            carried_invariants = [
                _normalize_invariant(inv, base_dir=base_dir, stale=False)
                for inv in prev_verified.invariants
                if not inv.get("stale", False)
            ]
            carried_receipts = [
                _normalize_receipt(rec, base_dir=base_dir, stale=False)
                for rec in prev_verified.verified_receipts
                if not rec.get("stale", False)
            ]
            carried_pointers = [str(ptr) for ptr in prev_verified.blackboard_pointers]
            carried_forward_count = (
                len(carried_invariants) + len(carried_receipts) + len(carried_pointers)
            )

    # Deduplicate preserving order (intents placed FIRST in invariants).
    seen_invariants: set[tuple[str, tuple[str, ...]]] = set()
    all_invariants: list[dict[str, Any]] = []
    for inv in (*norm_intents, *current_invariants, *carried_invariants):
        key = (inv["text"], tuple(inv["depends_on"]))
        if key not in seen_invariants:
            seen_invariants.add(key)
            all_invariants.append(inv)

    seen_receipts: set[tuple[str, int, tuple[str, ...]]] = set()
    all_receipts: list[dict[str, Any]] = []
    for rec in (*current_receipts, *carried_receipts):
        key = (rec["cmd"], int(rec["exit_code"]), tuple(rec["depends_on"]))
        if key not in seen_receipts:
            seen_receipts.add(key)
            all_receipts.append(rec)

    seen_pointers: set[str] = set()
    all_pointers: list[str] = []
    for ptr in (*current_pointers, *carried_pointers, *quarantine_pointers):
        if ptr not in seen_pointers:
            seen_pointers.add(ptr)
            all_pointers.append(ptr)

    capsule = build_shift_capsule(
        scope_id=scope_id,
        wave_id=wave_id,
        git_head_sha=git_head_sha,
        covered_files=covered_files,
        base_dir=base_dir,
        verified_receipts=all_receipts,
        invariants=all_invariants,
        blackboard_pointers=all_pointers,
        ttl_seconds=ttl_seconds,
        max_chars=max_chars,
        now=now,
    )

    handoff_digest = storage_io.sha256_canonical(
        {
            "capsule_id": capsule.capsule_id,
            "scope_id": str(scope_id),
            "wave_id": str(wave_id),
            "git_head_sha": str(git_head_sha),
            "intent_count": len(norm_intents),
            "invariant_count": len(all_invariants),
            "receipt_count": len(all_receipts),
            "pointer_count": len(all_pointers),
        }
    )

    effective_max_chars = max(0, min(int(max_chars), MAX_CAPSULE_CHARS))
    injection = render_capsule_injection(capsule, max_chars=effective_max_chars)

    if archive_path is not None:
        save_shift_capsule(archive_path, capsule)

    truncated = _is_render_truncated(capsule, injection)
    if truncated:
        if archive_path is not None:
            overflow_pointer: str | None = (
                f"archive:{archive_path}#sha256={capsule.capsule_id[:12]}"
            )
            lossless = True
        else:
            overflow_pointer = f"capsule:{capsule.capsule_id}"
            lossless = False
    else:
        overflow_pointer = None
        lossless = True

    verification: ThreeGearVerificationResult | None = None
    if verify_three_gear:
        verification = verify_handoff_three_gear(
            capsule,
            base_dir=base_dir,
            now=now,
            s1_verifier=s1_verifier,
            s2_healer=s2_healer,
            allow_live_s1=allow_live_s1,
            allow_live_s2=allow_live_s2,
        )

    return ShiftHandoffSynthesisResult(
        capsule=capsule,
        injection=injection,
        handoff_digest=handoff_digest,
        preserved_intent_count=len(norm_intents),
        preserved_invariant_count=len(all_invariants),
        preserved_receipt_count=len(all_receipts),
        preserved_pointer_count=len(all_pointers),
        carried_forward_count=carried_forward_count,
        quarantined_previous_status=quarantined_previous_status,
        overflow_pointer=overflow_pointer,
        lossless=lossless,
        verification=verification,
    )
