"""Adaptive user preference learner for Fractalpus skills.

Stores frequency- and recency-weighted preference observations per canonical skill
in the existing ``skill_prefs.json`` schema (``skills.<skill>.learned_prefs``),
enforcing repo-over-global precedence, atomic BOM-less UTF-8 LF writes, and
secret hygiene via ``fractalpus.skill_prefs.store``.
"""

from __future__ import annotations

import copy
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.skill_prefs.store import (
    SCHEMA_VERSION,
    _atomic_write_json,
    ensure_ops_git_exclude,
    load_prefs_file,
    resolve_global_prefs_path,
    resolve_repo_prefs_path,
    validate_no_secrets,
)

_RECOMMENDED_PREFIX = "(Recommended) "

CANONICAL_SKILL_NAMES: frozenset[str] = frozenset(
    {
        "fractalpus",
        "megaswarm",
        "ambitionmaxx",
        "anti-monkey-paw",
        "exorcise",
        "ghost-hands",
        "swarm-status",
        "update",
        "setup",
        "plan",
        "prompts",
        "feedback",
        "podcast",
        "guide",
        "smartscripts",
        "ship",
    }
)

CANONICAL_SKILL_ALIASES: dict[str, str] = {
    "status": "swarm-status",
    "upgrade": "update",
    "init-org": "setup",
    "setup-keys": "setup",
    "model-gearing": "setup",
    "model_gearing": "setup",
    "brainstorm": "plan",
    "mega-plan": "plan",
    "recover-intent": "plan",
    "pp": "prompts",
    "pcp": "prompts",
    "fractalpus-feedback": "feedback",
    "submit-feedback": "feedback",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _safe_non_negative_int(value: Any, default: int = 0) -> int:
    """Coerce ``value`` to a non-negative finite int, or return ``default``."""
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value if value >= 0 else default
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return default
        return int(value)
    return default


def resolve_canonical_skill_name(name: str) -> str:
    """Normalize a skill name or legacy alias to its canonical skill name."""
    if not isinstance(name, str):
        return ""
    cleaned = name.strip().lower().lstrip("/")
    if cleaned in CANONICAL_SKILL_NAMES:
        return cleaned
    return CANONICAL_SKILL_ALIASES.get(cleaned, cleaned)


def _normalize_choice_token(value: Any) -> str:
    """Normalize a raw preference value (e.g. interview option text) to a stable token."""
    text = str(value).strip()
    if text.startswith(_RECOMMENDED_PREFIX):
        text = text[len(_RECOMMENDED_PREFIX) :].strip()
    if "—" in text:
        text = text.split("—", 1)[0].strip()
    return text.lower()


def _extract_choice_tokens(value: Any) -> list[str]:
    """Extract one or more normalized choice tokens from a scalar or sequence value."""
    if value is None:
        return []
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"Non-finite numeric preference value is not allowed: {value!r}")
    if isinstance(value, dict):
        raise TypeError("Preference value cannot be a dict.")
    if isinstance(value, (list, tuple, set)):
        tokens: list[str] = []
        for item in value:
            if item is None:
                continue
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError(f"Non-finite numeric preference value is not allowed: {item!r}")
            if isinstance(item, (dict, list, tuple, set)):
                raise TypeError("Nested container preference values are not allowed.")
            token = _normalize_choice_token(item)
            if token and token not in tokens:
                tokens.append(token)
        return tokens
    if isinstance(value, bool):
        return ["true" if value else "false"]
    token = _normalize_choice_token(value)
    return [token] if token else []


def _select_top_choice(choices: dict[str, dict[str, Any]]) -> tuple[str, int, int, str]:
    """Return ``(top_choice, top_count, total_observations, latest_utc)``."""
    top_choice = ""
    top_count = -1
    top_last_used = ""
    total_observations = 0
    latest_utc = ""

    for choice_key, meta in choices.items():
        if not isinstance(choice_key, str) or not choice_key.strip():
            continue
        if not isinstance(meta, dict):
            continue
        count = _safe_non_negative_int(meta.get("count", 0))
        if count <= 0:
            continue
        raw_last = meta.get("last_used_utc", "")
        last_used = raw_last if isinstance(raw_last, str) else ""
        total_observations += count
        latest_utc = max(latest_utc, last_used)
        # Higher frequency wins; break ties by most recent timestamp, then lexicographically.
        if (count, last_used, choice_key) > (top_count, top_last_used, top_choice):
            top_choice = choice_key
            top_count = count
            top_last_used = last_used

    return top_choice, max(top_count, 0), total_observations, latest_utc


def _apply_preference_update(
    learned_prefs: dict[str, Any],
    pref_key: str,
    tokens: list[str],
    timestamp_utc: str,
) -> dict[str, Any]:
    """Update a single preference key entry inside ``learned_prefs``."""
    entry = learned_prefs.get(pref_key)
    if not isinstance(entry, dict):
        entry = {}
    raw_choices = entry.get("choices")
    choices: dict[str, dict[str, Any]] = (
        copy.deepcopy(raw_choices) if isinstance(raw_choices, dict) else {}
    )

    for token in tokens:
        choice_meta = choices.get(token)
        prev_count = (
            _safe_non_negative_int(choice_meta.get("count", 0))
            if isinstance(choice_meta, dict)
            else 0
        )
        choices[token] = {
            "count": prev_count + 1,
            "last_used_utc": timestamp_utc,
        }

    top_choice, top_count, total_observations, latest_utc = _select_top_choice(choices)
    confidence = round(top_count / total_observations, 3) if total_observations > 0 else 0.0
    updated_entry: dict[str, Any] = {
        "choices": choices,
        "top_choice": top_choice,
        "total_observations": total_observations,
        "confidence": confidence,
        "last_used_utc": latest_utc or timestamp_utc,
    }
    learned_prefs[pref_key] = updated_entry
    return updated_entry


def _resolve_target_path(
    *,
    scope: str,
    repo_root: str | Path | None,
    global_path: str | Path | None,
) -> Path:
    if scope not in ("repo", "global"):
        raise ValueError(f"Invalid scope '{scope}'. Expected 'repo' or 'global'.")
    if scope == "repo":
        if repo_root is None:
            raise ValueError("repo_root is required when scope='repo'.")
        ensure_ops_git_exclude(repo_root)
        target_path = resolve_repo_prefs_path(repo_root)
        assert target_path is not None
        return target_path
    return resolve_global_prefs_path(global_path)


def record_skill_preference(
    skill: str,
    key: str,
    value: Any,
    *,
    scope: str = "repo",
    repo_root: str | Path | None = None,
    global_path: str | Path | None = None,
) -> dict[str, Any]:
    """Record a single preference observation for a skill (canonicalized)."""
    if not isinstance(skill, str) or not skill.strip():
        raise ValueError("Skill name must be a non-empty string.")
    if not isinstance(key, str):
        raise TypeError("Preference key must be a string.")
    canonical = resolve_canonical_skill_name(skill)
    pref_key = key.strip().lower()
    if not pref_key:
        raise ValueError("Preference key must be non-empty.")

    validate_no_secrets({pref_key: value}, path=f"skills.{canonical}.learned_prefs")

    tokens = _extract_choice_tokens(value)
    if not tokens:
        raise ValueError(f"Preference value for '{pref_key}' must be non-empty.")

    target_path = _resolve_target_path(
        scope=scope,
        repo_root=repo_root,
        global_path=global_path,
    )
    doc = load_prefs_file(target_path)
    if not isinstance(doc, dict):
        doc = {"schema_version": SCHEMA_VERSION, "skills": {}}
    if not isinstance(doc.get("skills"), dict):
        doc["skills"] = {}
    existing_skill = doc["skills"].get(canonical)
    if not isinstance(existing_skill, dict):
        existing_skill = {}

    raw_learned = existing_skill.get("learned_prefs")
    learned_prefs: dict[str, Any] = (
        copy.deepcopy(raw_learned) if isinstance(raw_learned, dict) else {}
    )
    now_utc = _utc_now_iso()
    updated_entry = _apply_preference_update(learned_prefs, pref_key, tokens, now_utc)

    skill_entry: dict[str, Any] = copy.deepcopy(existing_skill)
    skill_entry.setdefault("onboarded", False)
    skill_entry.setdefault("config", {})
    skill_entry["updated_utc"] = now_utc
    skill_entry["learned_prefs"] = learned_prefs

    doc["schema_version"] = SCHEMA_VERSION
    doc["skills"][canonical] = skill_entry
    _atomic_write_json(target_path, doc)

    return {
        "skill": canonical,
        "key": pref_key,
        "scope": scope,
        "path": str(target_path),
        "value": updated_entry["top_choice"],
        "count": int(updated_entry["choices"][updated_entry["top_choice"]]["count"]),
        "total_observations": updated_entry["total_observations"],
        "confidence": updated_entry["confidence"],
        "last_used_utc": updated_entry["last_used_utc"],
        "choices": copy.deepcopy(updated_entry["choices"]),
    }


def learn_from_answers(
    skill: str,
    answers: dict[str, Any],
    *,
    scope: str = "repo",
    repo_root: str | Path | None = None,
    global_path: str | Path | None = None,
) -> dict[str, Any]:
    """Batch-learn all non-empty preference answers for a skill in one atomic write."""
    if not isinstance(skill, str) or not skill.strip():
        raise ValueError("Skill name must be a non-empty string.")
    if not isinstance(answers, dict):
        raise TypeError("answers must be a dict.")

    canonical = resolve_canonical_skill_name(skill)
    validate_no_secrets(answers, path=f"skills.{canonical}.learned_prefs")

    updates: list[tuple[str, list[str]]] = []
    for raw_key, raw_value in answers.items():
        if not isinstance(raw_key, str):
            continue
        pref_key = raw_key.strip().lower()
        if not pref_key:
            continue
        tokens = _extract_choice_tokens(raw_value)
        if not tokens:
            continue
        updates.append((pref_key, tokens))

    target_path = _resolve_target_path(
        scope=scope,
        repo_root=repo_root,
        global_path=global_path,
    )
    doc = load_prefs_file(target_path)
    if not isinstance(doc, dict):
        doc = {"schema_version": SCHEMA_VERSION, "skills": {}}
    if not isinstance(doc.get("skills"), dict):
        doc["skills"] = {}
    existing_skill = doc["skills"].get(canonical)
    if not isinstance(existing_skill, dict):
        existing_skill = {}

    raw_learned = existing_skill.get("learned_prefs")
    learned_prefs: dict[str, Any] = (
        copy.deepcopy(raw_learned) if isinstance(raw_learned, dict) else {}
    )
    now_utc = _utc_now_iso()
    recorded_keys: list[str] = []

    for pref_key, tokens in updates:
        _apply_preference_update(learned_prefs, pref_key, tokens, now_utc)
        recorded_keys.append(pref_key)

    if recorded_keys:
        skill_entry: dict[str, Any] = copy.deepcopy(existing_skill)
        skill_entry.setdefault("onboarded", False)
        skill_entry.setdefault("config", {})
        skill_entry["updated_utc"] = now_utc
        skill_entry["learned_prefs"] = learned_prefs
        doc["schema_version"] = SCHEMA_VERSION
        doc["skills"][canonical] = skill_entry
        _atomic_write_json(target_path, doc)

    return {
        "skill": canonical,
        "scope": scope,
        "path": str(target_path),
        "recorded_keys": recorded_keys,
        "updated_utc": now_utc,
        "learned_prefs": copy.deepcopy(learned_prefs),
    }


def _summarize_learned_entry(
    raw_entry: dict[str, Any],
    *,
    source: str,
) -> dict[str, Any] | None:
    raw_choices = raw_entry.get("choices")
    if not isinstance(raw_choices, dict) or not raw_choices:
        return None
    top_choice, top_count, total_observations, latest_utc = _select_top_choice(raw_choices)
    if not top_choice or total_observations <= 0:
        return None
    confidence = round(top_count / total_observations, 3)
    return {
        "value": top_choice,
        "count": top_count,
        "total_observations": total_observations,
        "confidence": confidence,
        "last_used_utc": latest_utc,
        "source": source,
        "choices": copy.deepcopy(raw_choices),
    }


def get_learned_preferences(
    skill: str,
    *,
    repo_root: str | Path | None = None,
    global_path: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Return learned preferences for ``skill`` with repo-over-global precedence."""
    if not isinstance(skill, str) or not skill.strip():
        return {}
    canonical = resolve_canonical_skill_name(skill)
    g_path = resolve_global_prefs_path(global_path)
    r_path = resolve_repo_prefs_path(repo_root)

    global_doc = load_prefs_file(g_path)
    repo_doc = load_prefs_file(r_path)

    merged: dict[str, dict[str, Any]] = {}
    for source, doc in (("global", global_doc), ("repo", repo_doc)):
        if not isinstance(doc, dict):
            continue
        skills_map = doc.get("skills")
        if not isinstance(skills_map, dict):
            continue
        skill_entry = skills_map.get(canonical)
        if not isinstance(skill_entry, dict):
            continue
        raw_learned = skill_entry.get("learned_prefs")
        if not isinstance(raw_learned, dict):
            continue
        for pref_key, raw_entry in raw_learned.items():
            if not isinstance(raw_entry, dict):
                continue
            summary = _summarize_learned_entry(raw_entry, source=source)
            if summary is not None:
                merged[str(pref_key)] = summary
    return merged


def get_recommended_choice(
    skill: str,
    key: str,
    *,
    repo_root: str | Path | None = None,
    global_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Return the highest-precedence learned recommendation for ``(skill, key)``."""
    if not isinstance(skill, str) or not isinstance(key, str):
        return None
    pref_key = key.strip().lower()
    if not pref_key:
        return None
    learned = get_learned_preferences(
        skill,
        repo_root=repo_root,
        global_path=global_path,
    )
    return learned.get(pref_key)
