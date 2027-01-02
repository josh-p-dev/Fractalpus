"""Cone scope descriptor, glob extraction, matching, and bi-temporal eligibility."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fractalpus.memory_cells.cone_and_tablet_helpers import (
    _GLOB_META_RE,
    _TOKEN_SPLIT_RE,
    _ancestor_scopes,
    _extract_declared_scopes,
    _extract_globs_from_markdown,
    _glob_static_prefix,
    _normalize_single_glob,
    _paths_overlap,
    _safe_cid,
    _split_inline_globs,
    is_unverified_trust_tier,
)
from fractalpus.research.bitemporal_pyramid import BiTemporalRecord, _parse_timestamp

if TYPE_CHECKING:
    from fractalpus.memory_cone_cells.cache_and_queries import PheromoneEntry

_INACTIVE_STATUS_VALUES: frozenset[str] = frozenset(
    {"retired", "inactive", "archived", "superseded", "revoked"}
)
_GENERIC_TOKENS: frozenset[str] = frozenset(
    {
        "py", "md", "txt", "json", "jsonl", "yaml", "yml", "toml", "cfg", "ini",
        "ts", "tsx", "js", "jsx", "css", "html", "sh", "ps1", "bat", "sql",
        "src", "lib", "app", "pkg", "bin", "tests", "test", "spec", "docs",
        "fractalpus", "scripts", "hooks", "ops", "init", "main", "index",
        "utils", "util", "common", "core", "base", "helpers", "helper",
    }
)
_SCAR_KINDS: frozenset[str] = frozenset({"causal_scar", "harvested_scar", "scar"})


def _extract_globs_from_shift_card(
    repo_root: Path,
    card_path: Path,
) -> list[str]:
    if not card_path.is_file():
        return []
    try:
        data = json.loads(card_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, Mapping):
        return []
    found: list[str] = []
    raw_globs = data.get("owned_globs")
    if isinstance(raw_globs, str):
        found.extend(_split_inline_globs(raw_globs))
    elif isinstance(raw_globs, Sequence):
        found.extend(str(x) for x in raw_globs if isinstance(x, str))

    brief_ref = data.get("brief_file")
    if isinstance(brief_ref, str) and brief_ref.strip():
        brief_candidate = Path(brief_ref.strip())
        if not brief_candidate.is_absolute():
            brief_candidate = repo_root / brief_candidate
        if brief_candidate.is_file():
            try:
                brief_text = brief_candidate.read_text(encoding="utf-8", errors="replace")
                found.extend(_extract_globs_from_markdown(brief_text))
            except OSError:
                pass
    return found


def extract_owned_globs(
    repo_root: str | Path,
    *,
    owned_globs: Sequence[str] | str | None = None,
    conversation_id: str | None = None,
    shift_card_path: str | Path | None = None,
    shifts_dir: str | Path | None = None,
    pcp_context: str = "",
) -> tuple[str, ...]:
    """Extract, normalize, and deduplicate repo-relative owned globs."""
    root = Path(repo_root)
    raw_candidates: list[str] = []

    if isinstance(owned_globs, str):
        raw_candidates.extend(_split_inline_globs(owned_globs))
    elif owned_globs is not None:
        for item in owned_globs:
            if isinstance(item, str):
                raw_candidates.append(item)

    if shift_card_path is not None:
        raw_candidates.extend(_extract_globs_from_shift_card(root, Path(shift_card_path)))
    elif conversation_id:
        safe = _safe_cid(conversation_id)
        if safe:
            if shifts_dir is not None:
                raw_candidates.extend(
                    _extract_globs_from_shift_card(root, Path(shifts_dir) / f"{safe}.json")
                )
            else:
                raw_candidates.extend(
                    _extract_globs_from_shift_card(root, root / ".ops" / "shifts" / f"{safe}.json")
                )

    if pcp_context:
        raw_candidates.extend(_extract_globs_from_markdown(pcp_context))

    seen: set[str] = set()
    normalized: list[str] = []
    for cand in raw_candidates:
        norm = _normalize_single_glob(cand)
        if norm is not None and norm not in seen:
            seen.add(norm)
            normalized.append(norm)
    return tuple(normalized)


@dataclass(frozen=True)
class _ConeProfile:
    globs: tuple[str, ...]
    prefixes: tuple[str, ...]
    ancestor_prefixes: tuple[str, ...]
    tokens: tuple[str, ...]
    token_set: frozenset[str]
    query_text: str


def _build_cone_profile(owned_globs: Sequence[str], task_context: str) -> _ConeProfile:
    prefixes_ordered: list[str] = []
    prefixes_seen: set[str] = set()
    ancestors_seen: set[str] = set()
    ancestors_ordered: list[str] = []
    all_raw_tokens: list[str] = []
    specific_tokens: list[str] = []
    specific_seen: set[str] = set()

    for g in owned_globs:
        prefix = _glob_static_prefix(g)
        if prefix and prefix not in prefixes_seen:
            prefixes_seen.add(prefix)
            prefixes_ordered.append(prefix)
            for anc in _ancestor_scopes(prefix):
                if anc and anc not in ancestors_seen:
                    ancestors_seen.add(anc)
                    ancestors_ordered.append(anc)
        for part in g.split("/"):
            if _GLOB_META_RE.search(part):
                cleaned_part = _GLOB_META_RE.sub(" ", part)
            else:
                cleaned_part = part
            for tok in _TOKEN_SPLIT_RE.split(cleaned_part.lower()):
                if len(tok) < 2:
                    continue
                all_raw_tokens.append(tok)
                if tok not in _GENERIC_TOKENS and tok not in specific_seen and len(tok) >= 3:
                    specific_seen.add(tok)
                    specific_tokens.append(tok)

    task_specific: list[str] = []
    if task_context:
        for tok in _TOKEN_SPLIT_RE.split(task_context[:2048].lower()):
            if len(tok) >= 3 and tok not in _GENERIC_TOKENS and tok not in specific_seen:
                specific_seen.add(tok)
                task_specific.append(tok)
                if len(task_specific) >= 24:
                    break

    chosen_tokens = tuple(specific_tokens) if specific_tokens else tuple(
        dict.fromkeys(t for t in all_raw_tokens if len(t) >= 3)
    )
    query_parts = list(owned_globs) + list(chosen_tokens) + task_specific
    if task_context and not owned_globs and not query_parts:
        query_parts.append(task_context[:256])

    return _ConeProfile(
        globs=tuple(owned_globs),
        prefixes=tuple(prefixes_ordered),
        ancestor_prefixes=tuple(ancestors_ordered),
        tokens=chosen_tokens,
        token_set=frozenset(chosen_tokens),
        query_text=" ".join(query_parts),
    )


def _record_matches_cone(rec: BiTemporalRecord, profile: _ConeProfile) -> bool:
    """Strictly determine whether *rec* belongs to *profile*'s cone."""
    if not profile.globs:
        return True

    declared = _extract_declared_scopes(rec.payload)
    if declared:
        return any(_paths_overlap(d, profile) for d in declared)

    haystack_tokens: set[str] = set()
    for ent in rec.entities:
        ent_low = ent.lower()
        if "/" in ent_low and _paths_overlap(ent_low, profile):
            return True
        for tok in _TOKEN_SPLIT_RE.split(ent_low):
            if len(tok) >= 3:
                haystack_tokens.add(tok)
    for tag in rec.tags:
        tag_low = tag.lower()
        if "/" in tag_low and _paths_overlap(tag_low, profile):
            return True
        for tok in _TOKEN_SPLIT_RE.split(tag_low):
            if len(tok) >= 3:
                haystack_tokens.add(tok)
    for tok in _TOKEN_SPLIT_RE.split(rec.summary.lower()):
        if len(tok) >= 3:
            haystack_tokens.add(tok)

    return bool(profile.token_set and profile.token_set & haystack_tokens)


def _pheromone_scope_matches_cone(scope: str, profile: _ConeProfile) -> bool:
    if not profile.globs:
        return True
    return _paths_overlap(scope, profile)


def _json_pheromone_matches_cone(entry: PheromoneEntry, profile: _ConeProfile) -> bool:
    if not profile.globs:
        return True
    key_norm = entry.key.replace("\\", "/")
    if "/" in key_norm and _paths_overlap(key_norm, profile):
        return True
    key_tokens = {tok for tok in _TOKEN_SPLIT_RE.split(key_norm.lower()) if len(tok) >= 3}
    if profile.token_set and (profile.token_set & key_tokens):
        return True
    reason_tokens = {tok for tok in _TOKEN_SPLIT_RE.split(entry.reason.lower()) if len(tok) >= 3}
    return bool(profile.token_set and profile.token_set & reason_tokens)


def _is_structurally_eligible(payload: Mapping[str, Any]) -> bool:
    """Exclude permanently inactive, retired, or unverified records."""
    if payload.get("active") is False:
        return False
    if payload.get("receipt_verified") is False:
        return False
    for key in ("status", "state", "antibody_state"):
        val = payload.get(key)
        if val is not None and str(val).strip().lower() in _INACTIVE_STATUS_VALUES:
            return False
    return not is_unverified_trust_tier(payload.get("trust_tier"))


def _is_valid_at_time(rec: BiTemporalRecord, eval_ts: float, *, as_of_given: bool) -> bool:
    """Enforce bi-temporal validity plus optional ``valid_to`` / ``expires_utc``."""
    payload = rec.payload
    if not _is_structurally_eligible(payload):
        return False

    if not as_of_given:
        if rec.superseded_by:
            return False
        if rec.t_invalid is not None:
            return False
        if payload.get("invalid_at") not in (None, ""):
            return False
    else:
        valid_ts = _parse_timestamp(rec.t_valid)
        if valid_ts is not None and eval_ts < valid_ts:
            return False
        invalid_ts = _parse_timestamp(rec.t_invalid)
        if invalid_ts is not None and eval_ts >= invalid_ts:
            return False

    for exp_key in ("valid_to", "expires_utc"):
        raw_exp = payload.get(exp_key)
        if raw_exp not in (None, ""):
            try:
                exp_ts = _parse_timestamp(raw_exp)
            except ValueError:
                continue
            if exp_ts is not None and eval_ts >= exp_ts:
                return False

    return True


def _is_scar_record(rec: BiTemporalRecord, scar_ids: frozenset[str]) -> bool:
    return rec.record_id in scar_ids or rec.kind.lower() in _SCAR_KINDS
