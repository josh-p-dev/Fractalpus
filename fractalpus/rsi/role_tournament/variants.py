"""Local runtime role-prompt variant store and state manager.

Pure Python 3.10+ stdlib, zero external dependencies, atomic file writes
(temporary file in the same directory + ``os.replace``). Never mutates
tracked ``pcp/roles/*.md`` files.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _validate_identifier(name: str, value: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID_RE.match(value):
        raise ValueError(f"Invalid {name}: {value!r}")
    return value


def _atomic_write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _atomic_write_json(path: Path, payload: Any) -> Path:
    return _atomic_write_text(
        path,
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
    )


@dataclass(frozen=True)
class RoleVariant:
    """Immutable metadata and content for a role-prompt variant."""

    variant_id: str
    role: str
    content: str
    sha256: str
    created_utc: str
    source: str
    parent_variant_id: str | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "role": self.role,
            "content": self.content,
            "sha256": self.sha256,
            "created_utc": self.created_utc,
            "source": self.source,
            "parent_variant_id": self.parent_variant_id,
            "notes": self.notes,
        }


@dataclass
class RoleTournamentState:
    """Persistent state for a single role's tournament under ``<ops_dir>``."""

    role: str
    incumbent_variant_id: str
    active_variant_id: str
    baseline_sha256: str
    history: list[dict[str, Any]] = field(default_factory=list)
    variants: dict[str, dict[str, Any]] = field(default_factory=dict)
    updated_utc: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "incumbent_variant_id": self.incumbent_variant_id,
            "active_variant_id": self.active_variant_id,
            "baseline_sha256": self.baseline_sha256,
            "history": list(self.history),
            "variants": dict(self.variants),
            "updated_utc": self.updated_utc,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RoleTournamentState:
        return cls(
            role=str(data["role"]),
            incumbent_variant_id=str(data["incumbent_variant_id"]),
            active_variant_id=str(data["active_variant_id"]),
            baseline_sha256=str(data["baseline_sha256"]),
            history=list(data.get("history", [])),
            variants=dict(data.get("variants", {})),
            updated_utc=str(data.get("updated_utc") or _utc_now_iso()),
        )


def role_tournament_dir(role: str, ops_dir: Path | str) -> Path:
    """Return ``<ops_dir>/role_tournaments/<role>``."""
    _validate_identifier("role", role)
    return Path(ops_dir) / "role_tournaments" / role


def _state_path(role: str, ops_dir: Path | str) -> Path:
    return role_tournament_dir(role, ops_dir) / "state.json"


def _variants_dir(role: str, ops_dir: Path | str) -> Path:
    return role_tournament_dir(role, ops_dir) / "variants"


def _receipts_path(role: str, ops_dir: Path | str) -> Path:
    return role_tournament_dir(role, ops_dir) / "receipts.jsonl"


def load_incumbent_role(role: str, repo_root: Path | str = ".") -> RoleVariant:
    """Read the tracked incumbent role prompt from ``<repo_root>/pcp/roles/<role>.md``."""
    _validate_identifier("role", role)
    role_path = Path(repo_root) / "pcp" / "roles" / f"{role}.md"
    if not role_path.is_file():
        raise FileNotFoundError(f"Incumbent role file not found: {role_path}")
    content = role_path.read_text(encoding="utf-8")
    digest = _sha256_text(content)
    return RoleVariant(
        variant_id=f"incumbent-{digest[:12]}",
        role=role,
        content=content,
        sha256=digest,
        created_utc=_utc_now_iso(),
        source="tracked_incumbent",
        parent_variant_id=None,
        notes=f"Read-only incumbent from pcp/roles/{role}.md",
    )


def save_state(state: RoleTournamentState, *, ops_dir: Path | str) -> Path:
    """Atomically persist ``state`` to ``<ops_dir>/role_tournaments/<role>/state.json``."""
    state.updated_utc = _utc_now_iso()
    return _atomic_write_json(_state_path(state.role, ops_dir), state.to_dict())


def load_state(
    role: str,
    *,
    ops_dir: Path | str,
    repo_root: Path | str = ".",
) -> RoleTournamentState:
    """Load persisted tournament state or initialize from the tracked incumbent."""
    path = _state_path(role, ops_dir)
    if path.is_file():
        raw = json.loads(path.read_text(encoding="utf-8"))
        return RoleTournamentState.from_dict(raw)

    incumbent = load_incumbent_role(role, repo_root=repo_root)
    return RoleTournamentState(
        role=role,
        incumbent_variant_id=incumbent.variant_id,
        active_variant_id=incumbent.variant_id,
        baseline_sha256=incumbent.sha256,
        history=[],
        variants={
            incumbent.variant_id: {
                "variant_id": incumbent.variant_id,
                "role": incumbent.role,
                "sha256": incumbent.sha256,
                "created_utc": incumbent.created_utc,
                "source": incumbent.source,
                "parent_variant_id": None,
                "notes": incumbent.notes,
                "path": None,
            }
        },
        updated_utc=incumbent.created_utc,
    )


def register_variant(
    role: str,
    *,
    content: str | None = None,
    content_path: Path | str | None = None,
    variant_id: str | None = None,
    ops_dir: Path | str,
    repo_root: Path | str = ".",
    notes: str = "",
) -> RoleVariant:
    """Register a candidate role-prompt variant atomically under ``<ops_dir>``."""
    if (content is None) == (content_path is None):
        raise ValueError("Provide exactly one of 'content' or 'content_path'.")
    if content_path is not None:
        text = Path(content_path).read_text(encoding="utf-8")
        source = "registered_file"
    else:
        assert content is not None
        text = content
        source = "registered_inline"

    digest = _sha256_text(text)
    vid = (
        _validate_identifier("variant_id", variant_id)
        if variant_id is not None
        else f"cand-{digest[:12]}"
    )

    state = load_state(role, ops_dir=ops_dir, repo_root=repo_root)
    variant_file = _variants_dir(role, ops_dir) / f"{vid}.md"
    _atomic_write_text(variant_file, text)

    created_utc = _utc_now_iso()
    parent_id = state.active_variant_id
    variant = RoleVariant(
        variant_id=vid,
        role=role,
        content=text,
        sha256=digest,
        created_utc=created_utc,
        source=source,
        parent_variant_id=parent_id,
        notes=notes,
    )
    state.variants[vid] = {
        "variant_id": vid,
        "role": role,
        "sha256": digest,
        "created_utc": created_utc,
        "source": source,
        "parent_variant_id": parent_id,
        "notes": notes,
        "path": str(variant_file),
    }
    save_state(state, ops_dir=ops_dir)
    return variant


def _load_variant_by_meta(
    role: str,
    meta: dict[str, Any],
    *,
    ops_dir: Path | str,
    repo_root: Path | str,
) -> RoleVariant:
    vid = str(meta["variant_id"])
    source = str(meta.get("source") or "registered")
    path_str = meta.get("path")
    if source == "tracked_incumbent" and not path_str:
        return load_incumbent_role(role, repo_root=repo_root)

    candidate_path = Path(path_str) if path_str else _variants_dir(role, ops_dir) / f"{vid}.md"
    if not candidate_path.is_file():
        raise FileNotFoundError(f"Variant file not found for {vid!r}: {candidate_path}")
    content = candidate_path.read_text(encoding="utf-8")
    digest = _sha256_text(content)
    return RoleVariant(
        variant_id=vid,
        role=role,
        content=content,
        sha256=digest,
        created_utc=str(meta.get("created_utc") or _utc_now_iso()),
        source=source,
        parent_variant_id=meta.get("parent_variant_id"),
        notes=str(meta.get("notes") or ""),
    )


def list_variants(
    role: str,
    *,
    ops_dir: Path | str,
    repo_root: Path | str = ".",
) -> list[RoleVariant]:
    """Return all registered variants (including the tracked incumbent)."""
    state = load_state(role, ops_dir=ops_dir, repo_root=repo_root)
    result: list[RoleVariant] = []
    for meta in state.variants.values():
        result.append(
            _load_variant_by_meta(role, meta, ops_dir=ops_dir, repo_root=repo_root)
        )
    return result


def get_active_variant(
    role: str,
    *,
    ops_dir: Path | str,
    repo_root: Path | str = ".",
) -> RoleVariant:
    """Return the currently active ``RoleVariant`` for ``role``."""
    state = load_state(role, ops_dir=ops_dir, repo_root=repo_root)
    meta = state.variants.get(state.active_variant_id)
    if meta is None:
        return load_incumbent_role(role, repo_root=repo_root)
    return _load_variant_by_meta(role, meta, ops_dir=ops_dir, repo_root=repo_root)


def set_active_variant(
    role: str,
    variant_id: str,
    *,
    ops_dir: Path | str,
    repo_root: Path | str = ".",
    reason: str = "",
) -> RoleTournamentState:
    """Switch the active variant for ``role``, recording the previous one in history."""
    state = load_state(role, ops_dir=ops_dir, repo_root=repo_root)
    if variant_id not in state.variants:
        raise KeyError(f"Unknown variant_id {variant_id!r} for role {role!r}")
    previous_id = state.active_variant_id
    if previous_id != variant_id:
        state.history.append(
            {
                "from_variant_id": previous_id,
                "to_variant_id": variant_id,
                "reason": reason,
                "timestamp_utc": _utc_now_iso(),
            }
        )
        state.active_variant_id = variant_id
    save_state(state, ops_dir=ops_dir)
    return state


def pop_previous_variant(
    role: str,
    *,
    ops_dir: Path | str,
    repo_root: Path | str = ".",
    reason: str = "",
) -> tuple[RoleTournamentState, str, str]:
    """Revert to the previous variant in history (or incumbent if history is empty).

    Returns ``(updated_state, previous_active_id, new_active_id)``.
    """
    state = load_state(role, ops_dir=ops_dir, repo_root=repo_root)
    old_active = state.active_variant_id
    if state.history:
        entry = state.history.pop()
        target = str(entry.get("from_variant_id") or state.incumbent_variant_id)
    else:
        target = state.incumbent_variant_id
    if target not in state.variants:
        target = state.incumbent_variant_id
    state.active_variant_id = target
    save_state(state, ops_dir=ops_dir)
    return state, old_active, target


def append_receipt_jsonl(
    role: str,
    receipt_dict: dict[str, Any],
    *,
    ops_dir: Path | str,
) -> Path:
    """Append a single JSONL receipt line for ``role``."""
    path = _receipts_path(role, ops_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(receipt_dict, sort_keys=True, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()
    return path


def load_receipts(role: str, *, ops_dir: Path | str) -> list[dict[str, Any]]:
    """Load all JSONL receipts recorded for ``role``."""
    path = _receipts_path(role, ops_dir)
    if not path.is_file():
        return []
    receipts: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        receipts.append(json.loads(line))
    return receipts
