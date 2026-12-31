"""Capability index for promoting and querying verified ``smartscript.v2`` artifacts.

Pure Python 3.10+ stdlib with atomic persistence, SHA-256 integrity verification,
versioning with ``previous_versions`` metadata, and intent/tag lookup.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

CAPABILITY_INDEX_SCHEMA = "fractalpus.capability_index.v1"
SMARTSCRIPT_V2_SCHEMA = "smartscript.v2"

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_REPO_ROOT = Path(__file__).resolve().parents[2]
_BIN_ENV_VAR = "FRACTALPUS_SMARTSCRIPT_MATCH_S0_BIN"
_BIN_NAMES = ("smartscript_match_s0.exe", "smartscript_match_s0")


def resolve_smartscript_match_s0_binary(binary_path: Path | str | None = None) -> Path | None:
    """Resolve the compiled Pure-Blood S0 ``smartscript_match_s0`` binary path."""
    if binary_path is not None:
        raw = str(binary_path).strip()
        if not raw:
            return None
        cand = Path(raw)
        return cand if cand.is_file() else None
    candidates: list[Path] = []
    env_bin = os.environ.get(_BIN_ENV_VAR, "").strip()
    if env_bin:
        candidates.append(Path(env_bin))
    native_crate = _REPO_ROOT / "fractalpus-native" / "smartscript_match_s0"
    native_target = native_crate / "target"
    for base in (native_target / "release", native_target / "debug", native_target, native_crate):
        for name in _BIN_NAMES:
            candidates.append(base / name)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


class CapabilityIndexError(RuntimeError):
    """Base error for capability index operations."""


class CapabilityIntegrityError(CapabilityIndexError):
    """Raised when a smartscript artifact fails SHA-256 integrity verification."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(pack: Mapping[str, Any]) -> bytes:
    try:
        encoded = json.dumps(
            dict(pack),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise CapabilityIndexError(f"SmartScript artifact is not JSON-serializable: {exc}") from exc
    return encoded.encode("utf-8")


def compute_artifact_sha256(pack: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest for a ``smartscript.v2`` artifact mapping."""
    if not isinstance(pack, Mapping):
        raise CapabilityIndexError("SmartScript artifact must be a mapping")
    return hashlib.sha256(_canonical_json_bytes(pack)).hexdigest()


def _normalize_tags(tags: Sequence[str] | None) -> tuple[str, ...]:
    if not tags:
        return ()
    seen: set[str] = set()
    normalized: list[str] = []
    for raw in tags:
        tag = str(raw).strip()
        if not tag:
            continue
        key = tag.lower()
        if key not in seen:
            seen.add(key)
            normalized.append(tag)
    return tuple(normalized)


def _tokenize(text: str) -> set[str]:
    if not text:
        return set()
    return set(_TOKEN_RE.findall(text.lower()))


def _resolve_capability_id(pack: Mapping[str, Any], explicit_id: str | None) -> str:
    if explicit_id is not None:
        cleaned = str(explicit_id).strip()
        if cleaned:
            return cleaned
        raise CapabilityIndexError("capability_id must be a non-empty string")

    for key in ("capability_id", "id", "skill_id", "name"):
        candidate = pack.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    raise CapabilityIndexError(
        "Unable to determine capability_id; supply capability_id or include it in pack"
    )


def _validate_smartscript_v2(pack: Mapping[str, Any]) -> None:
    if not isinstance(pack, Mapping):
        raise CapabilityIndexError("SmartScript artifact must be a mapping")
    schema_version = pack.get("schema_version")
    if schema_version != SMARTSCRIPT_V2_SCHEMA:
        raise CapabilityIndexError(
            f"Unsupported schema_version {schema_version!r}; expected {SMARTSCRIPT_V2_SCHEMA!r}"
        )


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = (
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    )
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


@dataclass
class CapabilityEntry:
    """Indexed metadata record for a promoted ``smartscript.v2`` capability."""

    capability_id: str
    name: str
    intent: str
    schema_version: str
    version: int
    sha256: str
    artifact_path: str | None = None
    tags: tuple[str, ...] = ()
    promoted_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.capability_id, str) or not self.capability_id.strip():
            raise CapabilityIndexError("capability_id must be a non-empty string")
        self.capability_id = self.capability_id.strip()

        if not isinstance(self.name, str):
            raise CapabilityIndexError("name must be a string")
        self.name = self.name.strip() or self.capability_id

        if not isinstance(self.intent, str):
            raise CapabilityIndexError("intent must be a string")
        self.intent = self.intent

        if not isinstance(self.schema_version, str) or self.schema_version != SMARTSCRIPT_V2_SCHEMA:
            raise CapabilityIndexError(
                f"Unsupported schema_version {self.schema_version!r}; "
                f"expected {SMARTSCRIPT_V2_SCHEMA!r}"
            )

        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise CapabilityIndexError(f"version must be a positive integer, got {self.version!r}")

        if not isinstance(self.sha256, str):
            raise CapabilityIndexError("sha256 must be a 64-character lowercase hex string")
        self.sha256 = self.sha256.strip().lower()
        if not _SHA256_HEX_RE.match(self.sha256):
            raise CapabilityIndexError(
                f"sha256 must be a 64-character hex digest, got {self.sha256!r}"
            )

        if self.artifact_path is not None and not isinstance(self.artifact_path, str):
            raise CapabilityIndexError("artifact_path must be a string or None")
        self.artifact_path = self.artifact_path if self.artifact_path is not None else None

        self.tags = _normalize_tags(self.tags)
        if not isinstance(self.promoted_utc, str):
            raise CapabilityIndexError("promoted_utc must be a string")
        if not self.promoted_utc:
            self.promoted_utc = _utc_now_iso()
        if self.metadata is not None and not isinstance(self.metadata, Mapping):
            raise CapabilityIndexError("metadata must be a mapping")
        self.metadata = dict(self.metadata) if self.metadata is not None else {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "capability_id": self.capability_id,
            "name": self.name,
            "intent": self.intent,
            "schema_version": self.schema_version,
            "version": self.version,
            "sha256": self.sha256,
            "artifact_path": self.artifact_path,
            "tags": list(self.tags),
            "promoted_utc": self.promoted_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CapabilityEntry:
        if not isinstance(data, Mapping):
            raise CapabilityIndexError("CapabilityEntry data must be a mapping")

        if "capability_id" not in data:
            raise CapabilityIndexError("CapabilityEntry missing required field 'capability_id'")
        raw_cid = data["capability_id"]
        if not isinstance(raw_cid, str) or not raw_cid.strip():
            raise CapabilityIndexError("CapabilityEntry 'capability_id' must be a non-empty string")

        if "sha256" not in data:
            raise CapabilityIndexError("CapabilityEntry missing required field 'sha256'")
        raw_sha256 = data["sha256"]
        if not isinstance(raw_sha256, str) or not _SHA256_HEX_RE.match(raw_sha256.strip().lower()):
            raise CapabilityIndexError(
                f"CapabilityEntry 'sha256' must be a 64-character hex digest, got {raw_sha256!r}"
            )

        raw_name = data.get("name")
        if raw_name is None:
            resolved_name = raw_cid.strip()
        elif isinstance(raw_name, str):
            resolved_name = raw_name.strip() or raw_cid.strip()
        else:
            raise CapabilityIndexError("CapabilityEntry 'name' must be a string")

        raw_intent = data.get("intent", "")
        if not isinstance(raw_intent, str):
            raise CapabilityIndexError("CapabilityEntry 'intent' must be a string")

        raw_schema = data.get("schema_version", SMARTSCRIPT_V2_SCHEMA)
        if not isinstance(raw_schema, str) or raw_schema != SMARTSCRIPT_V2_SCHEMA:
            raise CapabilityIndexError(
                f"Unsupported schema_version {raw_schema!r}; expected {SMARTSCRIPT_V2_SCHEMA!r}"
            )

        raw_version = data.get("version", 1)
        if isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1:
            raise CapabilityIndexError(
                f"CapabilityEntry 'version' must be a positive integer, got {raw_version!r}"
            )

        raw_artifact_path = data.get("artifact_path")
        if raw_artifact_path is not None and not isinstance(raw_artifact_path, str):
            raise CapabilityIndexError("CapabilityEntry 'artifact_path' must be a string or None")

        raw_tags = data.get("tags", ())
        if raw_tags is None:
            tags_seq: Sequence[str] = ()
        elif isinstance(raw_tags, (list, tuple, set, frozenset)):
            if not all(isinstance(t, str) for t in raw_tags):
                raise CapabilityIndexError("CapabilityEntry 'tags' entries must be strings")
            tags_seq = tuple(raw_tags)
        else:
            raise CapabilityIndexError(
                "CapabilityEntry 'tags' must be a list, tuple, set, or frozenset"
            )

        raw_meta = data.get("metadata", {})
        if raw_meta is None:
            meta_dict: dict[str, Any] = {}
        elif isinstance(raw_meta, Mapping):
            meta_dict = dict(raw_meta)
        else:
            raise CapabilityIndexError("CapabilityEntry 'metadata' must be a mapping")

        raw_promoted = data.get("promoted_utc", "")
        if not isinstance(raw_promoted, str):
            raise CapabilityIndexError("CapabilityEntry 'promoted_utc' must be a string")

        return cls(
            capability_id=raw_cid,
            name=resolved_name,
            intent=raw_intent,
            schema_version=raw_schema,
            version=raw_version,
            sha256=raw_sha256,
            artifact_path=raw_artifact_path,
            tags=tags_seq,
            promoted_utc=raw_promoted,
            metadata=meta_dict,
        )


class CapabilityIndex:
    """Persistent index of verified ``smartscript.v2`` capabilities."""

    def __init__(self, index_path: Path | str) -> None:
        self.index_path: Path = (
            index_path if isinstance(index_path, Path) else Path(str(index_path))
        )
        self._entries: dict[str, CapabilityEntry] = {}
        self.updated_utc: str = ""
        self.last_query_receipt: dict[str, Any] | None = None

    def load(self) -> CapabilityIndex:
        """Load index entries from ``self.index_path`` if it exists."""
        self._entries.clear()
        if not self.index_path.exists():
            self.updated_utc = ""
            return self
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CapabilityIndexError(
                f"Failed to load capability index {self.index_path}: {exc}"
            ) from exc

        if not isinstance(raw, Mapping):
            raise CapabilityIndexError("Capability index root must be a JSON object")

        schema = raw.get("schema_version")
        if schema != CAPABILITY_INDEX_SCHEMA:
            raise CapabilityIndexError(
                f"Unsupported capability index schema {schema!r}; "
                f"expected {CAPABILITY_INDEX_SCHEMA!r}"
            )

        raw_updated_utc = raw.get("updated_utc", "")
        if not isinstance(raw_updated_utc, str):
            raise CapabilityIndexError("Capability index 'updated_utc' must be a string")
        self.updated_utc = raw_updated_utc
        raw_entries = raw.get("entries", {})
        if isinstance(raw_entries, Mapping):
            for key, item in raw_entries.items():
                entry = CapabilityEntry.from_dict(item)
                key_str = str(key).strip()
                if key_str != entry.capability_id:
                    raise CapabilityIndexError(
                        f"Capability index key mismatch: key={key!r}, "
                        f"entry.capability_id={entry.capability_id!r}"
                    )
                self._entries[key_str] = entry
        elif isinstance(raw_entries, list):
            for item in raw_entries:
                entry = CapabilityEntry.from_dict(item)
                if entry.capability_id in self._entries:
                    raise CapabilityIndexError(
                        f"Duplicate capability_id {entry.capability_id!r} in index entries list"
                    )
                self._entries[entry.capability_id] = entry
        else:
            raise CapabilityIndexError("Capability index 'entries' must be a mapping or list")
        return self

    def save(self) -> Path:
        """Atomically persist the capability index to ``self.index_path``."""
        self.updated_utc = _utc_now_iso()
        payload = {
            "schema_version": CAPABILITY_INDEX_SCHEMA,
            "updated_utc": self.updated_utc,
            "entries": {
                cid: self._entries[cid].to_dict() for cid in sorted(self._entries.keys())
            },
        }
        _atomic_write_json(self.index_path, payload)
        return self.index_path

    def promote(
        self,
        pack: Mapping[str, Any],
        *,
        capability_id: str | None = None,
        intent: str = "",
        artifact_path: Path | str | None = None,
        tags: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
        version: int | None = None,
    ) -> CapabilityEntry:
        """Validate, hash, version, and persist a ``smartscript.v2`` artifact."""
        _validate_smartscript_v2(pack)
        resolved_id = _resolve_capability_id(pack, capability_id)
        digest = compute_artifact_sha256(pack)

        artifact_path_str: str | None = None
        if artifact_path is not None:
            resolved_path = (
                artifact_path if isinstance(artifact_path, Path) else Path(str(artifact_path))
            )
            artifact_path_str = str(resolved_path)
            if resolved_path.is_file():
                try:
                    disk_pack = json.loads(resolved_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    raise CapabilityIntegrityError(
                        f"Failed to read artifact file {resolved_path}: {exc}"
                    ) from exc
                if not isinstance(disk_pack, Mapping):
                    raise CapabilityIntegrityError(
                        f"Artifact file {resolved_path} does not contain a JSON object"
                    )
                disk_digest = compute_artifact_sha256(disk_pack)
                if disk_digest != digest:
                    raise CapabilityIntegrityError(
                        f"Artifact SHA-256 mismatch for {resolved_id!r}: "
                        f"in-memory={digest}, on-disk={disk_digest}"
                    )

        existing = self._entries.get(resolved_id)
        if version is not None:
            if isinstance(version, bool) or not isinstance(version, int) or version < 1:
                raise CapabilityIndexError(f"version must be a positive integer, got {version!r}")
            next_version = version
        elif existing is not None:
            next_version = existing.version + 1
        else:
            next_version = 1

        entry_metadata: dict[str, Any] = dict(metadata) if metadata is not None else {}
        previous_versions: list[dict[str, Any]] = []
        if existing is not None:
            prior = existing.metadata.get("previous_versions", [])
            if isinstance(prior, list):
                previous_versions.extend(dict(item) for item in prior if isinstance(item, Mapping))
            previous_versions.append(
                {
                    "version": existing.version,
                    "sha256": existing.sha256,
                    "promoted_utc": existing.promoted_utc,
                    "artifact_path": existing.artifact_path,
                }
            )
        if previous_versions:
            entry_metadata["previous_versions"] = previous_versions

        resolved_intent = intent.strip() or str(
            pack.get("intent") or pack.get("description") or ""
        ).strip()
        resolved_name = str(pack.get("name") or pack.get("title") or resolved_id).strip()

        raw_pack_tags = pack.get("tags", ())
        combined_tags: list[str] = []
        if raw_pack_tags is not None:
            if not isinstance(raw_pack_tags, (list, tuple, set, frozenset)):
                raise CapabilityIndexError(
                    "pack 'tags' must be a list, tuple, set, or frozenset"
                )
            if not all(isinstance(t, str) for t in raw_pack_tags):
                raise CapabilityIndexError("pack 'tags' entries must be strings")
            combined_tags.extend(raw_pack_tags)
        if not isinstance(tags, (list, tuple, set, frozenset)):
            raise CapabilityIndexError("tags must be a list, tuple, set, or frozenset")
        if not all(isinstance(t, str) for t in tags):
            raise CapabilityIndexError("tags entries must be strings")
        combined_tags.extend(tags)

        entry = CapabilityEntry(
            capability_id=resolved_id,
            name=resolved_name,
            intent=resolved_intent,
            schema_version=SMARTSCRIPT_V2_SCHEMA,
            version=next_version,
            sha256=digest,
            artifact_path=artifact_path_str,
            tags=_normalize_tags(combined_tags),
            promoted_utc=_utc_now_iso(),
            metadata=entry_metadata,
        )
        self._entries[resolved_id] = entry
        self.save()
        return entry

    def get(self, capability_id: str) -> CapabilityEntry | None:
        """Return the entry for ``capability_id`` or ``None`` if absent."""
        return self._entries.get(str(capability_id).strip())

    def list_entries(self) -> list[CapabilityEntry]:
        """Return all indexed capability entries sorted by ``capability_id``."""
        return [self._entries[cid] for cid in sorted(self._entries.keys())]

    def verify_entry(
        self,
        capability_id: str,
        pack: Mapping[str, Any] | None = None,
    ) -> bool:
        """Verify SHA-256 integrity of an indexed capability entry."""
        entry = self.get(capability_id)
        if entry is None:
            return False
        if not _SHA256_HEX_RE.match(entry.sha256):
            return False

        if pack is not None:
            try:
                _validate_smartscript_v2(pack)
                return compute_artifact_sha256(pack) == entry.sha256
            except CapabilityIndexError:
                return False

        if entry.artifact_path is not None:
            artifact_file = Path(entry.artifact_path)
            if not artifact_file.is_file():
                return False
            try:
                disk_pack = json.loads(artifact_file.read_text(encoding="utf-8"))
                if not isinstance(disk_pack, Mapping):
                    return False
                _validate_smartscript_v2(disk_pack)
                return compute_artifact_sha256(disk_pack) == entry.sha256
            except (OSError, json.JSONDecodeError, CapabilityIndexError):
                return False

        return True

    def query(
        self,
        *,
        intent: str = "",
        tags: Sequence[str] = (),
        verify: bool = True,
        binary_path: Path | str | None = None,
        use_blood_s0: bool = True,
    ) -> list[CapabilityEntry]:
        """Query capabilities by optional ``intent`` ranking and required ``tags``."""
        if not isinstance(intent, str):
            raise CapabilityIndexError("intent must be a string")
        t0 = time.perf_counter()
        required_tags_list = [str(t).strip() for t in tags if str(t).strip()]
        required_tags = {t.lower() for t in required_tags_list}
        intent_norm = intent.strip().lower()
        intent_tokens = _tokenize(intent_norm)

        verified_entries: list[CapabilityEntry] = []
        for entry in self.list_entries():
            if verify and not self.verify_entry(entry.capability_id):
                continue
            verified_entries.append(entry)

        fallback_reason: str | None = None
        if use_blood_s0:
            resolved_bin = resolve_smartscript_match_s0_binary(binary_path)
            if resolved_bin is None:
                fallback_reason = "binary_not_found"
            else:
                req_payload = {
                    "op": "query_index",
                    "intent": intent.strip(),
                    "required_tags": required_tags_list,
                    "entries": [
                        {
                            "capability_id": entry.capability_id,
                            "name": entry.name,
                            "intent": entry.intent,
                            "tags": list(entry.tags),
                        }
                        for entry in verified_entries
                    ],
                }
                try:
                    proc = subprocess.run(
                        [str(resolved_bin)],
                        input=json.dumps(req_payload, ensure_ascii=False),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        timeout=5,
                        check=False,
                        **windows_silent_subprocess_kwargs(),
                    )
                    if proc.returncode != 0:
                        fallback_reason = f"binary_exit_{proc.returncode}"
                    else:
                        data = json.loads(proc.stdout)
                        if isinstance(data, Mapping) and data.get("ok") is True and isinstance(data.get("matches"), list):
                            by_id = {e.capability_id: e for e in verified_entries}
                            results: list[CapabilityEntry] = []
                            for m in data["matches"]:
                                if isinstance(m, Mapping):
                                    cid = str(m.get("capability_id") or "")
                                    if cid in by_id:
                                        results.append(by_id[cid])
                            raw_latency = data.get("latency_ms", (time.perf_counter() - t0) * 1000.0)
                            if isinstance(raw_latency, bool) or not isinstance(raw_latency, (int, float)):
                                fallback_reason = "invalid_response"
                                raise ValueError("non-numeric latency_ms")
                            elapsed_ms = float(raw_latency)
                            if not math.isfinite(elapsed_ms):
                                fallback_reason = "invalid_response"
                                raise ValueError("non-finite latency_ms")
                            raw_tokens_saved = data.get("tokens_saved", 0)
                            if isinstance(raw_tokens_saved, bool) or not isinstance(raw_tokens_saved, int):
                                fallback_reason = "invalid_response"
                                raise ValueError("invalid tokens_saved")
                            self.last_query_receipt = {
                                "engine": "blood_s0",
                                "latency_ms": elapsed_ms,
                                "tokens_saved": raw_tokens_saved,
                                "usd_cost": 0.0,
                                "fallback_used": False,
                                "fallback_reason": None,
                                "matched_count": len(results),
                            }
                            return results
                        fallback_reason = "invalid_response"
                except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
                    fallback_reason = f"binary_error:{type(exc).__name__}"
        else:
            fallback_reason = "disabled"

        scored: list[tuple[float, str, CapabilityEntry]] = []
        for entry in verified_entries:
            if required_tags:
                entry_tags = {t.lower() for t in entry.tags}
                if not required_tags.issubset(entry_tags):
                    continue

            if not intent_norm:
                scored.append((0.0, entry.capability_id, entry))
                continue

            haystack = " ".join(
                (entry.intent, entry.name, entry.capability_id, " ".join(entry.tags))
            ).lower()
            score = 0.0
            if intent_norm in haystack:
                score += 10.0
            if intent_norm in entry.intent.lower():
                score += 5.0
            if intent_tokens:
                entry_tokens = _tokenize(haystack)
                overlap = len(intent_tokens & entry_tokens)
                if overlap > 0:
                    score += (overlap / len(intent_tokens)) * 5.0

            if score > 0.0:
                scored.append((score, entry.capability_id, entry))

        if intent_norm:
            scored.sort(key=lambda item: (-item[0], item[1]))
        results = [item[2] for item in scored]
        self.last_query_receipt = {
            "engine": "python_fallback",
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
            "tokens_saved": 0,
            "usd_cost": 0.0,
            "fallback_used": True,
            "fallback_reason": fallback_reason,
            "matched_count": len(results),
        }
        return results


def load_capability_index(index_path: Path | str) -> CapabilityIndex:
    """Load and return a :class:`CapabilityIndex` from ``index_path``."""
    return CapabilityIndex(index_path).load()


def promote_smartscript(
    index_path: Path | str,
    pack: Mapping[str, Any],
    **kwargs: Any,
) -> CapabilityEntry:
    """Load ``index_path``, promote ``pack``, persist atomically, and return the entry."""
    index = load_capability_index(index_path)
    return index.promote(pack, **kwargs)


def query_capabilities(
    index_path: Path | str,
    **kwargs: Any,
) -> list[CapabilityEntry]:
    """Load ``index_path`` and query matching capability entries."""
    index = load_capability_index(index_path)
    return index.query(**kwargs)


__all__ = [
    "CAPABILITY_INDEX_SCHEMA",
    "SMARTSCRIPT_V2_SCHEMA",
    "CapabilityEntry",
    "CapabilityIndex",
    "CapabilityIndexError",
    "CapabilityIntegrityError",
    "compute_artifact_sha256",
    "load_capability_index",
    "promote_smartscript",
    "query_capabilities",
    "resolve_smartscript_match_s0_binary",
]
