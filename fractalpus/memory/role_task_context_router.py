"""Selective role/task living-memory context router (DO-1 #8576).

Filters living-issue sections and scars jointly by caller ``role_id``,
``task_family``, ``owned_globs``, and TTL freshness via
:func:`fractalpus.memory.scar_eviction_policy.apply_scar_eviction_policy`.

Key invariants:
1. Expired scars (``ttl_expired=True``) are pruned before routing and recorded
   in ``evicted_count`` (with ``"ttl_expired"`` in ``evicted_reason_codes``).
2. Unrelated-role scars and sections are excluded so they cannot crowd out
   caller-relevant invariants or acceptance criteria.
3. Output is compacted strictly at markdown section boundaries within
   ``<= max_chars`` (default 600 chars) with zero mid-word slicing.
"""

from __future__ import annotations

import fnmatch
import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.memory.scar_eviction_policy import (
    apply_scar_eviction_policy,
    is_safety_rail_entry,
)
from fractalpus.memory_cells.cross_repo_issue_graph import (
    CrossRepoCycleError,
    CrossRepoGraphReport,
    build_cross_repo_issue_graph,
)
from fractalpus.memory_cells.living_memory_index import (
    LivingMemoryDocument,
    LivingMemoryHit,
    LivingMemoryIndex,
)

DEFAULT_MAX_CHARS: int = 600
RECEIPT_SCHEMA_VERSION: str = "crucible.selective_memory.v1"
_WILDCARD_ROLES: frozenset[str] = frozenset({"*", "all", "any"})


@dataclass(frozen=True)
class RoleTaskContextResult:
    """Routed and compacted living-memory context for a caller role/task."""

    text: str
    char_count: int
    kept_sections: tuple[str, ...]
    kept_scars: tuple[str, ...]
    excluded_role_count: int
    evicted_count: int
    evicted_reason_codes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "char_count": self.char_count,
            "kept_sections": list(self.kept_sections),
            "kept_scars": list(self.kept_scars),
            "excluded_role_count": self.excluded_role_count,
            "evicted_count": self.evicted_count,
            "evicted_reason_codes": list(self.evicted_reason_codes),
        }


def _normalize_tokens(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        parts = [p.strip().lower() for p in value.split(",")]
        return tuple(p for p in parts if p)
    if isinstance(value, (list, tuple, set, frozenset)):
        out: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                out.append(item.strip().lower())
        return tuple(out)
    return ()


def _extract_roles(entry: Mapping[str, Any]) -> tuple[str, ...]:
    roles: list[str] = []
    for key in ("role_id", "role", "roles"):
        for token in _normalize_tokens(entry.get(key)):
            if token not in roles:
                roles.append(token)
    return tuple(roles)


def _extract_globs(entry: Mapping[str, Any]) -> tuple[str, ...]:
    globs: list[str] = []
    for key in ("owned_globs", "globs", "paths", "file_globs"):
        for token in _normalize_tokens(entry.get(key)):
            if token not in globs:
                globs.append(token)
    return tuple(globs)


def _extract_task_families(entry: Mapping[str, Any]) -> tuple[str, ...]:
    families: list[str] = []
    for key in ("task_family", "task_families"):
        for token in _normalize_tokens(entry.get(key)):
            if token not in families:
                families.append(token)
    return tuple(families)


def _globs_overlap(caller_globs: tuple[str, ...], entry_globs: tuple[str, ...]) -> int:
    if not caller_globs or not entry_globs:
        return 0
    matches = 0
    for eg in entry_globs:
        if any(
            eg == cg
            or fnmatch.fnmatch(eg, cg)
            or fnmatch.fnmatch(cg, eg)
            or eg.startswith(cg.rstrip("*"))
            or cg.startswith(eg.rstrip("*"))
            for cg in caller_globs
        ):
            matches += 1
    return matches


def _role_matches(caller_role: str, entry_roles: tuple[str, ...]) -> tuple[bool, bool]:
    """Return ``(is_allowed, is_exact_match)``."""
    if not entry_roles or any(r in _WILDCARD_ROLES for r in entry_roles):
        return True, False
    if not caller_role:
        return True, False
    if caller_role in entry_roles:
        return True, True
    return False, False


def _score_entry(
    entry: Mapping[str, Any],
    *,
    caller_role: str,
    caller_family: str,
    caller_globs: tuple[str, ...],
    safety_rail: bool = False,
) -> tuple[bool, float]:
    """Return ``(allowed, score)`` for a scar or living-issue section."""
    entry_roles = _extract_roles(entry)
    allowed, role_exact = _role_matches(caller_role, entry_roles)
    if not allowed:
        return False, -1.0

    score = 0.0
    if role_exact:
        score += 3.0
    if caller_family:
        entry_families = _extract_task_families(entry)
        if caller_family in entry_families:
            score += 2.0
    entry_globs = _extract_globs(entry)
    score += 1.5 * _globs_overlap(caller_globs, entry_globs)
    if safety_rail:
        score += 2.5
    return True, score


def _render_scar(entry: Mapping[str, Any]) -> tuple[str, str]:
    rec_id = str(entry.get("record_id") or entry.get("id") or "scar").strip()
    summary = str(
        entry.get("summary")
        or entry.get("text")
        or entry.get("note")
        or entry.get("reason")
        or ""
    ).strip()
    if summary:
        return rec_id, f"- [{rec_id}] {summary}"
    return rec_id, f"- [{rec_id}]"


def _render_section(section: Mapping[str, Any] | str, idx: int) -> tuple[str, str]:
    if isinstance(section, str):
        stripped = section.strip()
        first_line = stripped.splitlines()[0].lstrip("# ").strip() if stripped else f"section-{idx}"
        return first_line, stripped
    title = str(section.get("heading") or section.get("title") or f"section-{idx}").strip()
    body = str(section.get("body") or section.get("content") or section.get("text") or "").strip()
    if body:
        header = title if title.startswith("#") else f"### {title}"
        return title, f"{header}\n{body}"
    return title, f"### {title}"


def build_telemetry_receipt(
    result: RoleTaskContextResult,
    *,
    role_id: str = "",
    task_family: str = "",
    max_chars: int = DEFAULT_MAX_CHARS,
    now_utc: datetime | float | str | None = None,
) -> dict[str, Any]:
    """Build a structured telemetry receipt for a routed living-memory slice."""
    if isinstance(now_utc, datetime):
        timestamp = now_utc.isoformat()
    elif now_utc is not None:
        timestamp = str(now_utc)
    else:
        timestamp = datetime.now(timezone.utc).isoformat()
    return {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "generated_at_utc": timestamp,
        "role_id": role_id.strip().lower(),
        "task_family": task_family.strip().lower(),
        "char_count": result.char_count,
        "max_chars": int(max_chars),
        "within_budget": result.char_count <= int(max_chars),
        "kept_sections": list(result.kept_sections),
        "kept_scars": list(result.kept_scars),
        "excluded_role_count": result.excluded_role_count,
        "evicted_count": result.evicted_count,
        "evicted_reason_codes": list(result.evicted_reason_codes),
    }


def _write_receipt_atomic(path: Path | str, receipt: Mapping[str, Any]) -> Path:
    resolved = Path(path).expanduser()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{resolved.name}.",
        suffix=".tmp",
        dir=str(resolved.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, resolved)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return resolved


def run_live_budget_crucible(
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    output_path: Path | str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Run the 5-tier selective living-memory crucible via its dedicated organ."""
    from fractalpus.crucibles.selective_memory_live_crucible import (
        run_selective_memory_crucible,
    )

    return run_selective_memory_crucible(
        max_chars=max_chars,
        output_path=output_path,
        now_utc=now_utc,
    )


def query_living_memory_index(
    query_text: str,
    *,
    index: LivingMemoryIndex | None = None,
    living_issue_sections: Sequence[Mapping[str, Any] | str] = (),
    top_k: int = 10,
    issue_id: str | int | None = None,
    role_id: str = "",
    strict_role: bool = False,
    epic_id: str | int | None = None,
    owned_globs: Sequence[str] = (),
    now_utc: datetime | float | str | None = None,
) -> list[LivingMemoryHit]:
    """Query a :class:`LivingMemoryIndex` for ranked living-memory hits."""
    active_index = index
    if active_index is None:
        active_index = LivingMemoryIndex()
        for idx, section in enumerate(living_issue_sections):
            if isinstance(section, Mapping):
                sec_id = str(section.get("issue_id") or section.get("id") or f"section-{idx}")
                title = str(section.get("heading") or section.get("title") or sec_id)
                body = str(section.get("body") or section.get("content") or section.get("text") or "")
                active_index.index_issue(
                    sec_id,
                    title,
                    body,
                    roles=_extract_roles(section),
                    epic_id=str(section.get("epic_id") or section.get("epic") or ""),
                    owned_globs=_extract_globs(section),
                    updated_at_utc=str(section.get("updated_at_utc") or ""),
                    metadata={"section_index": idx},
                )
            else:
                sec_title, sec_body = _render_section(section, idx)
                active_index.index_issue(
                    f"section-{idx}",
                    sec_title,
                    sec_body,
                    metadata={"section_index": idx},
                )
    return active_index.query(
        query_text,
        top_k=top_k,
        issue_id=issue_id,
        role_id=role_id or None,
        strict_role=strict_role,
        epic_id=epic_id,
        owned_globs=owned_globs,
        now_utc=now_utc,
    )


def route_role_task_context(
    living_issue_sections: Sequence[Mapping[str, Any] | str] = (),
    scars: Sequence[Mapping[str, Any]] = (),
    *,
    role_id: str = "",
    task_family: str = "",
    owned_globs: Sequence[str] = (),
    max_chars: int = DEFAULT_MAX_CHARS,
    now_utc: datetime | float | str | None = None,
    receipt_path: Path | str | None = None,
    emit_receipt: bool = False,
    index_query: str | None = None,
    epic_id: str = "",
) -> RoleTaskContextResult:
    """Filter, score, and compact living-issue sections and scars for a caller.

    Compacts strictly at markdown section boundaries (``\\n\\n``) so the result
    never exceeds ``max_chars`` and never slices mid-word.
    """
    budget = max(0, int(max_chars))
    caller_role = role_id.strip().lower()
    caller_family = task_family.strip().lower()
    caller_globs = tuple(g.strip().lower() for g in owned_globs if isinstance(g, str) and g.strip())

    # Step 1: Prune TTL-expired and stale low-ROI scars via scar_eviction_policy.
    eviction_report = apply_scar_eviction_policy(scars, now_utc=now_utc)
    evicted_reasons: list[str] = []
    for decision in eviction_report.decisions:
        if decision.action == "evict":
            for code in decision.reason_codes:
                if code not in evicted_reasons:
                    evicted_reasons.append(code)

    excluded_role_count = 0
    candidates: list[tuple[float, int, str, str, str]] = []
    # Tuple layout: (score, order_idx, kind["section"|"scar"], id, block_text)

    order = 0
    index_boosts: dict[int, float] = {}
    if index_query and living_issue_sections:
        hits = query_living_memory_index(
            index_query,
            living_issue_sections=living_issue_sections,
            top_k=len(living_issue_sections),
            role_id=caller_role,
            strict_role=False,
            epic_id=epic_id or None,
            owned_globs=caller_globs,
            now_utc=now_utc,
        )
        for hit in hits:
            sec_idx = hit.metadata.get("section_index")
            if isinstance(sec_idx, int):
                index_boosts[sec_idx] = hit.score

    for idx, section in enumerate(living_issue_sections):
        if isinstance(section, Mapping):
            allowed, score = _score_entry(
                section,
                caller_role=caller_role,
                caller_family=caller_family,
                caller_globs=caller_globs,
                safety_rail=is_safety_rail_entry(section),
            )
            if not allowed:
                excluded_role_count += 1
                continue
        else:
            score = 0.5
        score += index_boosts.get(idx, 0.0)
        sec_id, block = _render_section(section, idx)
        if block:
            candidates.append((score, order, "section", sec_id, block))
            order += 1

    for entry in eviction_report.kept_entries:
        safety_rail = is_safety_rail_entry(entry)
        allowed, score = _score_entry(
            entry,
            caller_role=caller_role,
            caller_family=caller_family,
            caller_globs=caller_globs,
            safety_rail=safety_rail,
        )
        if not allowed:
            excluded_role_count += 1
            continue
        scar_id, block = _render_scar(entry)
        candidates.append((score, order, "scar", scar_id, block))
        order += 1

    # Highest score first, deterministic insertion-order tie-breaker.
    candidates.sort(key=lambda item: (-item[0], item[1]))

    # Step 2: Compact strictly at markdown section boundaries (zero mid-word slicing).
    selected_blocks: list[str] = []
    kept_sections: list[str] = []
    kept_scars: list[str] = []
    used = 0
    sep = "\n\n"

    for _score, _idx, kind, item_id, block in candidates:
        extra = len(block) if not selected_blocks else len(sep) + len(block)
        if used + extra <= budget:
            selected_blocks.append(block)
            used += extra
            if kind == "section":
                kept_sections.append(item_id)
            else:
                kept_scars.append(item_id)

    rendered = sep.join(selected_blocks)
    result = RoleTaskContextResult(
        text=rendered,
        char_count=len(rendered),
        kept_sections=tuple(kept_sections),
        kept_scars=tuple(kept_scars),
        excluded_role_count=excluded_role_count,
        evicted_count=eviction_report.evicted_count,
        evicted_reason_codes=tuple(evicted_reasons),
    )
    if emit_receipt or receipt_path is not None:
        receipt = build_telemetry_receipt(
            result,
            role_id=caller_role,
            task_family=caller_family,
            max_chars=budget,
            now_utc=now_utc,
        )
        if receipt_path is not None:
            _write_receipt_atomic(receipt_path, receipt)
    return result


def resolve_cross_repo_blockers(
    issues: Sequence[Mapping[str, Any]],
    *,
    default_repo: str = "",
    now_utc: datetime | None = None,
) -> CrossRepoGraphReport:
    """Resolve cross-repo living-issue dependencies, waves, and open blockers."""
    return build_cross_repo_issue_graph(
        issues,
        default_repo=default_repo,
        now_utc=now_utc,
    )


__all__ = [
    "DEFAULT_MAX_CHARS",
    "RECEIPT_SCHEMA_VERSION",
    "CrossRepoCycleError",
    "CrossRepoGraphReport",
    "LivingMemoryDocument",
    "LivingMemoryHit",
    "LivingMemoryIndex",
    "RoleTaskContextResult",
    "build_telemetry_receipt",
    "query_living_memory_index",
    "resolve_cross_repo_blockers",
    "route_role_task_context",
    "run_live_budget_crucible",
]
