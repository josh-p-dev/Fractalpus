"""Trigger A (R9): Zero-network, fail-open pre-flight organism context consult.

Reads local graveyard scars, healthy SmartScripts capabilities, and local
prior-art artifacts under a strict character budget (<= 900 chars) and wave
cache with index mtime_ns + size invalidation.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Sequence

from ._io import atomic_write_json, read_jsonl_safe, sha256_canonical_json

MAX_TOTAL_CHARS = 900
SCARS_CHAR_BUDGET = 450
SMARTSCRIPTS_CHAR_BUDGET = 250
PRIOR_ART_CHAR_BUDGET = 200
DEFAULT_CACHE_TTL_S = 1800
DEFAULT_BUDGET_MS = 100.0

_HEADER = "## Pre-Flight Organism Context\n"
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{1,}", re.IGNORECASE)
_SAFE_WAVE_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_STOP_WORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "only",
        "your",
        "must",
        "will",
        "have",
        "been",
        "are",
        "was",
        "were",
        "not",
        "all",
        "any",
        "can",
        "use",
        "run",
        "set",
        "add",
        "get",
        "new",
        "file",
        "files",
        "path",
        "paths",
        "work",
        "task",
    }
)
_INACTIVE_SCAR_STATES = frozenset(
    {
        "retired",
        "inactive",
        "archived",
        "expired",
        "superseded",
        "closed",
        "deleted",
        "disabled",
    }
)
_UNHEALTHY_SCRIPT_STATES = frozenset(
    {
        "degraded",
        "quarantined",
        "retired",
        "disabled",
        "inactive",
        "broken",
        "failed",
    }
)


def _as_list(val: Sequence[str] | str | None) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return [val] if val.strip() else []
    return [str(x).strip() for x in val if str(x).strip()]


def _sanitize_wave_id(wave_id: str) -> str:
    cleaned = _SAFE_WAVE_RE.sub("-", wave_id.strip()).strip("-._")
    return cleaned[:64] if cleaned else "default"


def _derive_wave_id(slot: str, owned_globs: list[str], wave_id: str | None) -> str:
    if wave_id and wave_id.strip():
        return _sanitize_wave_id(wave_id)
    digest = sha256_canonical_json(
        {"slot": slot or "", "owned_globs": sorted(owned_globs)}
    )[:12]
    prefix = _sanitize_wave_id(slot) if slot else "wave"
    return f"{prefix[:32]}-{digest}"


def _tokenize(*parts: str) -> set[str]:
    tokens: set[str] = set()
    for part in parts:
        if not part:
            continue
        for match in _TOKEN_RE.findall(part.lower()):
            cleaned = match.strip("._-")
            if len(cleaned) >= 2 and cleaned not in _STOP_WORDS:
                tokens.add(cleaned)
                for sub in re.split(r"[_./-]+", cleaned):
                    if len(sub) >= 3 and sub not in _STOP_WORDS:
                        tokens.add(sub)
    return tokens


def _stat_sig(path: Path) -> dict[str, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return {"mtime_ns": int(st.st_mtime_ns), "size": int(st.st_size)}


def _index_sig(ops_dir: Path) -> dict[str, dict[str, int] | None]:
    return {
        "scars": _stat_sig(ops_dir / "graveyard_scars_index.json"),
        "smartscripts": _stat_sig(ops_dir / "smartscripts" / "capability_index.json"),
    }


def _safe_load_json(path: Path) -> Any:
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError, TypeError):
        return None


def _truncate_text(text: str, budget: int) -> str:
    if budget <= 0 or not text:
        return ""
    if len(text) <= budget:
        return text
    if budget <= 3:
        return text[:budget]
    return text[: budget - 3].rstrip() + "..."


def _glob_matches_hint(owned_globs: list[str], candidate_text: str) -> bool:
    low = candidate_text.lower()
    for g in owned_globs:
        g_norm = g.lower().replace("\\", "/").strip()
        if not g_norm:
            continue
        stem = g_norm.replace("*", "").replace("?", "").strip("/")
        if stem and len(stem) >= 3 and stem in low:
            return True
        basename = os.path.basename(stem)
        if basename and len(basename) >= 3 and basename in low:
            return True
    return False


def _score_entry(
    entry_text: str,
    query_tokens: set[str],
    owned_globs: list[str],
    role: str,
    tags: list[str],
) -> int:
    if not entry_text:
        return 0
    low = entry_text.lower()
    score = 0
    if _glob_matches_hint(owned_globs, low):
        score += 5
    if role and len(role) >= 2 and role.lower() in low:
        score += 3
    for tag in tags:
        t = tag.lower()
        if len(t) >= 2 and t in low:
            score += 3
    if query_tokens:
        entry_tokens = _tokenize(low)
        overlap = query_tokens & entry_tokens
        score += min(len(overlap), 8)
    return score


def _collect_scars(
    ops_dir: Path,
    query_tokens: set[str],
    owned_globs: list[str],
    role: str,
    tags: list[str],
    budget: int,
) -> str:
    data = _safe_load_json(ops_dir / "graveyard_scars_index.json")
    if data is None or budget <= 0:
        return ""

    raw_items: list[tuple[str, dict[str, Any]]] = []
    if isinstance(data, dict):
        container = data.get("scars")
        if isinstance(container, dict):
            for k, v in container.items():
                if isinstance(v, dict):
                    raw_items.append((str(k), v))
                elif isinstance(v, str):
                    raw_items.append((str(k), {"summary": v}))
        elif isinstance(container, list):
            for i, v in enumerate(container):
                if isinstance(v, dict):
                    raw_items.append((str(v.get("id") or v.get("scar_id") or f"scar-{i}"), v))
        else:
            for k, v in data.items():
                if isinstance(v, dict):
                    raw_items.append((str(k), v))
    elif isinstance(data, list):
        for i, v in enumerate(data):
            if isinstance(v, dict):
                raw_items.append((str(v.get("id") or v.get("scar_id") or f"scar-{i}"), v))

    has_query = bool(query_tokens or owned_globs or role or tags)
    scored: list[tuple[int, str]] = []
    for key, entry in raw_items:
        if entry.get("active") is False:
            continue
        status = str(entry.get("status") or entry.get("state") or "active").strip().lower()
        if status in _INACTIVE_SCAR_STATES:
            continue

        advice = str(entry.get("antibody_advice") or entry.get("advice") or "").strip()
        symptom = str(entry.get("symptom") or "").strip()
        cmd_regex = str(entry.get("cmd_regex") or entry.get("regex") or "").strip()
        primary_title = str(
            entry.get("title")
            or entry.get("rule")
            or entry.get("summary")
            or entry.get("lesson")
            or entry.get("reason")
            or ""
        ).strip()
        title = primary_title or advice or symptom
        scope = " ".join(
            str(x)
            for x in (
                entry.get("globs") or entry.get("paths") or entry.get("scope") or []
            )
            if isinstance(x, (str, int, float))
        )
        entry_tags = " ".join(
            str(x) for x in (entry.get("tags") or []) if isinstance(x, str)
        )
        haystack = f"{key} {title} {symptom} {advice} {cmd_regex} {scope} {entry_tags}".strip()
        score = _score_entry(haystack, query_tokens, owned_globs, role, tags)
        if has_query and score <= 0:
            continue
        label = str(entry.get("id") or entry.get("scar_id") or key).strip()
        if primary_title and advice and primary_title != advice:
            snippet = f"{title} — {advice}"
        else:
            snippet = title if title else haystack
        line = f"- [{label}] {snippet}".strip()
        line = " ".join(line.split())
        scored.append((score, _truncate_text(line, 180)))

    if not scored:
        return ""

    scored.sort(key=lambda item: (-item[0], item[1]))
    lines: list[str] = ["### Active Scars"]
    used = len(lines[0])
    for _, line in scored:
        add_len = 1 + len(line)
        if used + add_len > budget:
            if len(lines) == 1:
                remaining = budget - used - 1
                if remaining > 10:
                    lines.append(_truncate_text(line, remaining))
            break
        lines.append(line)
        used += add_len
    return "\n".join(lines) if len(lines) > 1 else ""


def _collect_smartscripts(
    ops_dir: Path,
    query_tokens: set[str],
    owned_globs: list[str],
    role: str,
    tags: list[str],
    budget: int,
) -> str:
    data = _safe_load_json(ops_dir / "smartscripts" / "capability_index.json")
    if data is None or budget <= 0:
        return ""

    raw_items: list[tuple[str, dict[str, Any]]] = []
    if isinstance(data, dict):
        container = data.get("scripts")
        if container is None:
            container = data.get("capabilities")
        if isinstance(container, dict):
            for k, v in container.items():
                if isinstance(v, dict):
                    raw_items.append((str(k), v))
        elif isinstance(container, list):
            for i, v in enumerate(container):
                if isinstance(v, dict):
                    raw_items.append(
                        (str(v.get("id") or v.get("name") or f"script-{i}"), v)
                    )
        else:
            for k, v in data.items():
                if isinstance(v, dict):
                    raw_items.append((str(k), v))
    elif isinstance(data, list):
        for i, v in enumerate(data):
            if isinstance(v, dict):
                raw_items.append((str(v.get("id") or v.get("name") or f"script-{i}"), v))

    has_query = bool(query_tokens or owned_globs or role or tags)
    scored: list[tuple[int, str]] = []
    for key, entry in raw_items:
        health = str(
            entry.get("health")
            or entry.get("health_state")
            or entry.get("status")
            or "healthy"
        ).strip().lower()
        if health in _UNHEALTHY_SCRIPT_STATES:
            continue
        if entry.get("quarantined") is True or entry.get("degraded") is True:
            continue

        name = str(entry.get("name") or entry.get("id") or key).strip()
        desc = str(
            entry.get("description")
            or entry.get("summary")
            or entry.get("capability")
            or ""
        ).strip()
        entry_tags = " ".join(
            str(x) for x in (entry.get("tags") or []) if isinstance(x, str)
        )
        cmd = str(entry.get("command") or entry.get("entrypoint") or "").strip()
        haystack = f"{name} {desc} {entry_tags} {cmd}".strip()
        score = _score_entry(haystack, query_tokens, owned_globs, role, tags)
        if has_query and score <= 0:
            continue
        line = f"- {name}: {desc}" if desc else f"- {name}"
        line = " ".join(line.split())
        scored.append((score, _truncate_text(line, 120)))

    if not scored:
        return ""

    scored.sort(key=lambda item: (-item[0], item[1]))
    lines: list[str] = ["### SmartScripts"]
    used = len(lines[0])
    for _, line in scored:
        add_len = 1 + len(line)
        if used + add_len > budget:
            if len(lines) == 1:
                remaining = budget - used - 1
                if remaining > 10:
                    lines.append(_truncate_text(line, remaining))
            break
        lines.append(line)
        used += add_len
    return "\n".join(lines) if len(lines) > 1 else ""


def _collect_prior_art(
    repo_root: Path,
    ops_dir: Path,
    query_tokens: set[str],
    owned_globs: list[str],
    role: str,
    tags: list[str],
    budget: int,
    deadline: float,
) -> str:
    if budget <= 0 or time.monotonic() >= deadline:
        return ""

    scored: list[tuple[int, str]] = []

    lineage_path = ops_dir / "rsi" / "lineage.jsonl"
    if lineage_path.is_file() and time.monotonic() < deadline:
        records = read_jsonl_safe(lineage_path, tail_bytes=32768)
        for rec in reversed(records[-50:]):
            if time.monotonic() >= deadline:
                break
            summary = str(
                rec.get("summary")
                or rec.get("title")
                or rec.get("lesson")
                or rec.get("hypothesis")
                or ""
            ).strip()
            rec_id = str(rec.get("id") or rec.get("patch_id") or "").strip()
            haystack = f"{rec_id} {summary}".strip()
            score = _score_entry(haystack, query_tokens, owned_globs, role, tags)
            if score > 0 and summary:
                label = f"[{rec_id}] " if rec_id else ""
                line = " ".join(f"- {label}{summary}".split())
                scored.append((score + 1, _truncate_text(line, 110)))

    pcp_dir = repo_root / "pcp"
    if pcp_dir.is_dir() and time.monotonic() < deadline:
        count = 0
        try:
            for dirpath, _dirnames, filenames in os.walk(pcp_dir):
                if time.monotonic() >= deadline or count >= 120:
                    break
                for fname in filenames:
                    count += 1
                    if count > 120 or time.monotonic() >= deadline:
                        break
                    if not fname.endswith(".md"):
                        continue
                    fpath = Path(dirpath) / fname
                    try:
                        rel = fpath.relative_to(repo_root).as_posix()
                    except ValueError:
                        rel = fname
                    score = _score_entry(rel, query_tokens, owned_globs, role, tags)
                    if score > 0:
                        scored.append((score, _truncate_text(f"- {rel}", 100)))
        except OSError:
            pass

    if not scored:
        return ""

    seen: set[str] = set()
    scored.sort(key=lambda item: (-item[0], item[1]))
    lines: list[str] = ["### Prior Art"]
    used = len(lines[0])
    for _, line in scored:
        if line in seen:
            continue
        seen.add(line)
        add_len = 1 + len(line)
        if used + add_len > budget:
            if len(lines) == 1:
                remaining = budget - used - 1
                if remaining > 10:
                    lines.append(_truncate_text(line, remaining))
            break
        lines.append(line)
        used += add_len
    return "\n".join(lines) if len(lines) > 1 else ""


def _assemble_prompt_block(
    sections: dict[str, str], max_chars: int
) -> str:
    cap = max(0, min(int(max_chars), MAX_TOTAL_CHARS))
    parts = [sections[k] for k in ("scars", "smartscripts", "prior_art") if sections.get(k)]
    if not parts or cap <= len(_HEADER):
        return ""
    body = "\n".join(parts)
    block = _HEADER + body
    if len(block) > cap:
        block = _truncate_text(block, cap)
    return block


def consult_context(
    *,
    repo_root: Path | str,
    ops_dir: Path | str | None = None,
    slot: str = "",
    level: str = "",
    role: str = "",
    owned_globs: Sequence[str] | str = (),
    tags: Sequence[str] | str = (),
    brief_text: str = "",
    wave_id: str | None = None,
    max_chars: int = MAX_TOTAL_CHARS,
    budget_ms: float = DEFAULT_BUDGET_MS,
    cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Build a bounded, wave-cached pre-flight context block. Fail-open."""
    t0 = time.monotonic()
    deadline = t0 + max(0.01, float(budget_ms) / 1000.0)
    globs_list = _as_list(owned_globs)
    tags_list = _as_list(tags)
    safe_wave_id = _derive_wave_id(slot, globs_list, wave_id)
    effective_cap = max(0, min(int(max_chars), MAX_TOTAL_CHARS))

    empty_sections = {"scars": "", "smartscripts": "", "prior_art": ""}
    try:
        repo_path = Path(repo_root)
        ops_path = Path(ops_dir) if ops_dir is not None else (repo_path / ".ops")

        digest = sha256_canonical_json(
            {
                "slot": slot,
                "level": level,
                "role": role,
                "owned_globs": sorted(globs_list),
                "tags": sorted(tags_list),
                "brief_text": brief_text,
                "max_chars": effective_cap,
            }
        )[:12]
        cache_path = ops_path / "rsi" / "consult_cache" / f"{safe_wave_id}_{digest}.json"
        live_sig = _index_sig(ops_path)

        if use_cache and cache_path.is_file():
            cached = _safe_load_json(cache_path)
            if isinstance(cached, dict):
                cached_ts = cached.get("created_at")
                cached_sig = cached.get("index_sig")
                age_ok = (
                    isinstance(cached_ts, (int, float))
                    and (time.time() - float(cached_ts)) <= float(cache_ttl_s)
                )
                if age_ok and cached_sig == live_sig:
                    block = str(cached.get("prompt_block") or "")
                    if len(block) > effective_cap:
                        block = _truncate_text(block, effective_cap)
                    sections = cached.get("sections")
                    if not isinstance(sections, dict):
                        sections = dict(empty_sections)
                    return {
                        "prompt_block": block,
                        "cache_hit": True,
                        "duration_ms": round((time.monotonic() - t0) * 1000.0, 3),
                        "chars": len(block),
                        "sections": {
                            "scars": str(sections.get("scars") or ""),
                            "smartscripts": str(sections.get("smartscripts") or ""),
                            "prior_art": str(sections.get("prior_art") or ""),
                        },
                        "wave_id": safe_wave_id,
                    }

        query_tokens = _tokenize(slot, level, role, *globs_list, *tags_list, brief_text)
        scars = _collect_scars(
            ops_path, query_tokens, globs_list, role, tags_list, SCARS_CHAR_BUDGET
        )
        smartscripts = _collect_smartscripts(
            ops_path, query_tokens, globs_list, role, tags_list, SMARTSCRIPTS_CHAR_BUDGET
        )
        prior_art = _collect_prior_art(
            repo_path,
            ops_path,
            query_tokens,
            globs_list,
            role,
            tags_list,
            PRIOR_ART_CHAR_BUDGET,
            deadline,
        )
        sections = {
            "scars": scars,
            "smartscripts": smartscripts,
            "prior_art": prior_art,
        }
        prompt_block = _assemble_prompt_block(sections, effective_cap)

        if use_cache:
            try:
                atomic_write_json(
                    cache_path,
                    {
                        "schema_version": "1.0",
                        "wave_id": safe_wave_id,
                        "created_at": time.time(),
                        "index_sig": live_sig,
                        "sections": sections,
                        "prompt_block": prompt_block,
                    },
                )
            except OSError:
                pass

        return {
            "prompt_block": prompt_block,
            "cache_hit": False,
            "duration_ms": round((time.monotonic() - t0) * 1000.0, 3),
            "chars": len(prompt_block),
            "sections": sections,
            "wave_id": safe_wave_id,
        }
    except Exception:
        return {
            "prompt_block": "",
            "cache_hit": False,
            "duration_ms": round((time.monotonic() - t0) * 1000.0, 3),
            "chars": 0,
            "sections": dict(empty_sections),
            "wave_id": safe_wave_id,
        }


def enrich_launch_brief(
    repo_root: Path | str,
    ops_dir: Path | str,
    slot: str,
    level: str,
    role: str,
    owned_globs: Sequence[str] | str,
    tags: Sequence[str] | str,
    brief_text: str,
    wave_id: str | None = None,
) -> str:
    """Append bounded organism context to a launch brief. Fail-open."""
    try:
        result = consult_context(
            repo_root=repo_root,
            ops_dir=ops_dir,
            slot=slot,
            level=level,
            role=role,
            owned_globs=owned_globs,
            tags=tags,
            brief_text=brief_text,
            wave_id=wave_id,
        )
        block = str(result.get("prompt_block") or "")
        if not block:
            return brief_text
        if len(block) > MAX_TOTAL_CHARS:
            block = _truncate_text(block, MAX_TOTAL_CHARS)
        return f"{brief_text}\n\n{block}"
    except Exception:
        return brief_text
