"""Deterministic Memory Cone Compactor & Pheromone Decay Pruner.

Pure Python 3.10+ stdlib implementation for compacting PreInvocation memory
cones:
1. Canonical deduplication of identical or equivalent ``[repel:...]`` and
   ``[scar:...]`` entries (preserving highest severity, score, and recency).
2. Explicit Reason+Expiry TTL pruning (``expires_at_utc``, ``expiry_utc``,
   ``expires_at``, ``expiry``, ``ttl_seconds``, ``ttl_s``) while always
   retaining active (non-expired) critical/P0 guardrails.
3. Severity & recency ranking with optional caller-supplied ``max_tokens`` /
   ``max_chars`` budgets.
4. Structured ``CompactionReceipt`` emission for Honesty Ladder verification.
"""

from __future__ import annotations

import fnmatch
import hashlib
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.memory_cells.selective_context_compressor import (
    CompressedContext,
    compress_context_for_role,
)

from .scar_eviction_policy import (
    DEFAULT_HALF_LIFE_HOURS,
    DEFAULT_MIN_RETENTION_SCORE,
    DEFAULT_STALE_AFTER_HOURS,
    DEFAULT_ZERO_HIT_STALE_PENALTY,
    apply_scar_eviction_policy,
)

DEFAULT_CHARS_PER_TOKEN: float = 4.0
TIER0_DEFAULT_MAX_CHARS: int = 600
TIER0_TOP_SCARS: int = 2
S0_GEAR_NAME: str = "deterministic_s0"
S1_GEAR_NAME: str = "jev_s1_gate"
S2_GEAR_NAME: str = "deepseek_s2_heal"
DEFAULT_S2_MODEL_LABEL: str = "deepseek-v4.1-flash-1214:floor"

_SEVERITY_RANK: dict[str, int] = {
    "critical": 4,
    "p0": 4,
    "sev0": 4,
    "blocker": 4,
    "fatal": 4,
    "urgent": 3,
    "high": 3,
    "p1": 3,
    "sev1": 3,
    "medium": 2,
    "normal": 2,
    "moderate": 2,
    "p2": 2,
    "sev2": 2,
    "low": 1,
    "p3": 1,
    "sev3": 1,
    "info": 0,
}

_CRITICAL_LABELS: frozenset[str] = frozenset(
    {"critical", "p0", "sev0", "blocker", "fatal", "guardrail", "p0-guardrail"}
)
_EXPIRY_KEYS: tuple[str, ...] = ("expires_at_utc", "expiry_utc", "expires_at", "expiry")
_TTL_KEYS: tuple[str, ...] = ("ttl_seconds", "ttl_s", "ttl")
_TIMESTAMP_KEYS: tuple[str, ...] = (
    "updated_at_utc",
    "updated_at",
    "created_at_utc",
    "created_at",
    "deposited_at_utc",
    "deposited_at",
    "timestamp_utc",
    "timestamp",
)
_PHEROMONE_KINDS: frozenset[str] = frozenset(
    {"repel", "attract", "info", "warn", "warning", "pheromone"}
)

_CONE_LINE_RE = re.compile(r"^\[(?P<tag>[^\]:]+)(?::(?P<target>[^\]]*))?\]\s*(?P<body>.*)$")
_WHITESPACE_RE = re.compile(r"\s+")
_CRITICAL_TEXT_RE = re.compile(
    r"(?i)(?:\b(?:p0|sev0|critical\s+guardrail)\b|\[(?:p0|critical)\b)"
)
_INLINE_EXPIRY_RE = re.compile(
    r"(?i)(?:expires_at_utc|expiry_utc|expires_at|expires)\s*[:=]\s*([0-9T:\-+Z.]+)"
)


@dataclass(frozen=True)
class CompactionReceipt:
    """Structured receipt documenting memory-cone compaction work."""

    input_entries: int
    output_entries: int
    expired_pruned: int
    deduped: int
    estimated_tokens_saved: int
    critical_retained: int
    budget_trimmed: int = 0
    input_chars: int = 0
    output_chars: int = 0
    evicted_low_roi: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "input_entries": self.input_entries,
            "output_entries": self.output_entries,
            "expired_pruned": self.expired_pruned,
            "deduped": self.deduped,
            "estimated_tokens_saved": self.estimated_tokens_saved,
            "critical_retained": self.critical_retained,
            "budget_trimmed": self.budget_trimmed,
            "input_chars": self.input_chars,
            "output_chars": self.output_chars,
            "evicted_low_roi": self.evicted_low_roi,
        }


@dataclass(frozen=True)
class CompactionResult:
    """Result returned by :func:`compact_memory_cone`."""

    entries: tuple[dict[str, Any], ...]
    lines: tuple[str, ...]
    block: str
    receipt: CompactionReceipt

    def to_dict(self) -> dict[str, Any]:
        return {
            "entries": [dict(entry) for entry in self.entries],
            "lines": list(self.lines),
            "block": self.block,
            "receipt": self.receipt.to_dict(),
        }


@dataclass(frozen=True)
class ConeRecordsCompaction:
    """Structured compaction result for separated scar & pheromone lists."""

    scars: list[dict[str, Any]]
    pheromones: list[dict[str, Any]]
    scars_deduped: int
    pheromones_deduped: int
    receipt: CompactionReceipt


def estimate_tokens(
    text: str,
    *,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
) -> int:
    """Deterministically estimate token count from UTF-8 character length."""
    if not text:
        return 0
    ratio = float(chars_per_token)
    if not math.isfinite(ratio) or ratio <= 0.0:
        ratio = DEFAULT_CHARS_PER_TOKEN
    return max(1, math.ceil(len(text) / ratio))


def parse_utc_timestamp(value: Any) -> float | None:
    """Parse an ISO-8601 UTC string, datetime, or epoch number into POSIX seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).timestamp()
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            num = float(raw)
            if math.isfinite(num):
                return num
        except ValueError:
            pass
        iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).timestamp()
    return None


def _resolve_now_ts(now_utc: datetime | float | str | None) -> float:
    parsed = parse_utc_timestamp(now_utc)
    if parsed is not None:
        return parsed
    return datetime.now(timezone.utc).timestamp()


def _normalize_text(text: str) -> str:
    collapsed = _WHITESPACE_RE.sub(" ", text.strip().lower())
    return collapsed.rstrip(".,;:!?")


def _normalize_scope(raw: str) -> str:
    norm = raw.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/").lower()


def _extract_severity_rank(entry: Mapping[str, Any]) -> int:
    best = 0
    if entry.get("critical") is True:
        best = max(best, _SEVERITY_RANK["critical"])
    for key in ("severity", "priority", "level", "tier"):
        raw = entry.get(key)
        if isinstance(raw, str):
            best = max(best, _SEVERITY_RANK.get(raw.strip().lower(), 0))
    for key in ("tags", "labels"):
        raw = entry.get(key)
        if isinstance(raw, (list, tuple, set, frozenset)):
            for item in raw:
                if isinstance(item, str):
                    lbl = item.strip().lower()
                    if lbl in _CRITICAL_LABELS:
                        best = max(best, _SEVERITY_RANK["critical"])
                    else:
                        best = max(best, _SEVERITY_RANK.get(lbl, 0))
        elif isinstance(raw, str):
            for part in raw.split(","):
                lbl = part.strip().lower()
                if lbl in _CRITICAL_LABELS:
                    best = max(best, _SEVERITY_RANK["critical"])
    if best == 0 and is_critical_entry(entry):
        best = _SEVERITY_RANK["critical"]
    return best


def is_critical_entry(entry: Mapping[str, Any] | str) -> bool:
    """Return True when an entry represents a critical / P0 guardrail."""
    if isinstance(entry, str):
        return bool(_CRITICAL_TEXT_RE.search(entry))
    if entry.get("critical") is True:
        return True
    for key in ("severity", "priority", "level", "tier"):
        raw = entry.get(key)
        if isinstance(raw, str) and raw.strip().lower() in _CRITICAL_LABELS:
            return True
    kind = str(entry.get("kind") or "").strip().lower()
    if kind in {"guardrail", "p0_guardrail", "critical_guardrail"}:
        return True
    for key in ("tags", "labels"):
        raw = entry.get(key)
        if isinstance(raw, (list, tuple, set, frozenset)):
            if any(isinstance(item, str) and item.strip().lower() in _CRITICAL_LABELS for item in raw):
                return True
        elif isinstance(raw, str) and any(
            part.strip().lower() in _CRITICAL_LABELS for part in raw.split(",")
        ):
            return True
    rec_id = str(entry.get("record_id") or entry.get("id") or "").strip().lower()
    if rec_id.startswith(("p0-", "p0:", "critical-", "critical:")):
        return True
    for key in ("summary", "reason", "title", "note", "text", "raw_line"):
        val = entry.get(key)
        if isinstance(val, str) and _CRITICAL_TEXT_RE.search(val):
            return True
    return False


def _extract_entry_timestamp(entry: Mapping[str, Any]) -> float:
    for key in _TIMESTAMP_KEYS:
        ts = parse_utc_timestamp(entry.get(key))
        if ts is not None:
            return ts
    return 0.0


def _extract_entry_score(entry: Mapping[str, Any]) -> float:
    for key in ("effective_strength", "score", "strength", "weight"):
        raw = entry.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if math.isfinite(val):
                return val
    return 0.0


def is_entry_expired(
    entry: Mapping[str, Any] | str,
    *,
    now_utc: datetime | float | str | None = None,
) -> bool:
    """Return True when an entry's Reason+Expiry TTL metadata is expired."""
    now_ts = _resolve_now_ts(now_utc)
    if isinstance(entry, str):
        match = _INLINE_EXPIRY_RE.search(entry)
        if not match:
            return False
        exp_ts = parse_utc_timestamp(match.group(1))
        return exp_ts is not None and now_ts >= exp_ts

    for key in _EXPIRY_KEYS:
        if key in entry and entry[key] is not None:
            exp_ts = parse_utc_timestamp(entry[key])
            if exp_ts is not None:
                return now_ts >= exp_ts

    for key in _TTL_KEYS:
        raw_ttl = entry.get(key)
        if raw_ttl is None or isinstance(raw_ttl, bool):
            continue
        try:
            ttl_val = float(raw_ttl)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(ttl_val):
            continue
        if ttl_val <= 0.0:
            return True
        base_ts: float | None = None
        for ts_key in _TIMESTAMP_KEYS:
            parsed = parse_utc_timestamp(entry.get(ts_key))
            if parsed is not None:
                base_ts = parsed
                break
        if base_ts is not None:
            return (now_ts - base_ts) >= ttl_val

    for text_key in ("raw_line", "reason", "summary"):
        raw_text = entry.get(text_key)
        if isinstance(raw_text, str):
            match = _INLINE_EXPIRY_RE.search(raw_text)
            if match:
                exp_ts = parse_utc_timestamp(match.group(1))
                if exp_ts is not None:
                    return now_ts >= exp_ts

    return False


def _detect_entry_kind(entry: Mapping[str, Any], default_kind: str = "scar") -> str:
    raw_kind = str(entry.get("kind") or "").strip().lower()
    if raw_kind:
        return raw_kind
    if "record_id" in entry or "summary" in entry or "trust_tier" in entry:
        return "scar"
    if "key" in entry or "strength" in entry or "deposited_at" in entry:
        return "repel"
    if "note" in entry:
        return "btw"
    return default_kind


def _parse_cone_line(line: str) -> dict[str, Any]:
    stripped = line.strip()
    match = _CONE_LINE_RE.match(stripped)
    if not match:
        return {
            "kind": "note",
            "scope": "",
            "summary": stripped,
            "raw_line": stripped,
        }
    tag = match.group("tag").strip().lower()
    target = (match.group("target") or "").strip()
    body = match.group("body").strip()
    if tag == "scar":
        return {
            "kind": "scar",
            "record_id": target,
            "scope": "",
            "summary": body,
            "raw_line": stripped,
        }
    if tag in _PHEROMONE_KINDS:
        return {
            "kind": tag,
            "scope": target,
            "key": target,
            "reason": body,
            "raw_line": stripped,
        }
    if tag == "btw":
        return {
            "kind": "btw",
            "scope": target,
            "note": body,
            "raw_line": stripped,
        }
    return {
        "kind": tag,
        "scope": target,
        "summary": body,
        "raw_line": stripped,
    }


def _render_entry_line(entry: Mapping[str, Any]) -> str:
    kind = _detect_entry_kind(entry)
    if kind == "scar":
        rec_id = str(entry.get("record_id") or entry.get("id") or "").strip()
        summary = str(entry.get("summary") or entry.get("title") or entry.get("reason") or "").strip()
        if rec_id:
            return f"[scar:{rec_id}] {summary}".rstrip()
        scope = str(entry.get("scope") or entry.get("path") or "").strip()
        if scope:
            return f"[scar:{scope}] {summary}".rstrip()
        return f"[scar] {summary}".rstrip()
    if kind in _PHEROMONE_KINDS:
        scope = str(entry.get("scope") or entry.get("key") or "").strip()
        reason = str(entry.get("reason") or entry.get("summary") or entry.get("key") or "").strip()
        if scope:
            return f"[{kind}:{scope}] {reason}".rstrip()
        return f"[{kind}] {reason}".rstrip()
    if kind == "btw":
        priority = str(entry.get("priority") or "normal").strip().lower()
        target = str(entry.get("target") or entry.get("scope") or "").strip()
        note = str(entry.get("note") or entry.get("text") or entry.get("summary") or "").strip()
        if target:
            return f"[btw:{priority}:{target}] {note}".rstrip()
        return f"[btw:{priority}] {note}".rstrip()
    raw_line = entry.get("raw_line")
    if isinstance(raw_line, str) and raw_line.strip():
        return raw_line.strip()
    scope = str(entry.get("scope") or entry.get("record_id") or entry.get("key") or "").strip()
    body = str(entry.get("summary") or entry.get("reason") or entry.get("note") or "").strip()
    if scope:
        return f"[{kind}:{scope}] {body}".rstrip()
    return f"[{kind}] {body}".rstrip()


def _entry_dedup_keys(entry: Mapping[str, Any], *, kind_override: str | None = None) -> list[tuple[str, ...]]:
    kind = kind_override or _detect_entry_kind(entry)
    keys: list[tuple[str, ...]] = []
    if kind == "scar":
        rec_id = str(entry.get("record_id") or entry.get("id") or "").strip().lower()
        scope = _normalize_scope(str(entry.get("scope") or entry.get("path") or entry.get("file_path") or ""))
        summary = _normalize_text(str(entry.get("summary") or entry.get("title") or ""))
        if rec_id:
            keys.append(("scar", "id", rec_id))
        if summary:
            keys.append(("scar", "content", scope, summary))
        if not keys:
            keys.append(("scar", "raw", _normalize_text(_render_entry_line(entry))))
        return keys

    if kind in _PHEROMONE_KINDS:
        scope = _normalize_scope(str(entry.get("scope") or entry.get("key") or ""))
        key = _normalize_scope(str(entry.get("key") or ""))
        reason = _normalize_text(str(entry.get("reason") or entry.get("summary") or ""))
        if key:
            keys.append((kind, "key", scope, key))
        if reason:
            keys.append((kind, "content", scope, reason))
        if not keys:
            keys.append((kind, "raw", _normalize_text(_render_entry_line(entry))))
        return keys

    scope = _normalize_scope(str(entry.get("scope") or entry.get("target") or ""))
    body = _normalize_text(str(entry.get("note") or entry.get("summary") or entry.get("reason") or ""))
    keys.append((kind, scope, body))
    return keys


def _entry_rank_tuple(entry: Mapping[str, Any], index: int) -> tuple[Any, ...]:
    critical_flag = 1 if is_critical_entry(entry) else 0
    sev = _extract_severity_rank(entry)
    score = _extract_entry_score(entry)
    ts = _extract_entry_timestamp(entry)
    return (-critical_flag, -sev, -score, -ts, index)


def _merge_entries(
    first: dict[str, Any],
    first_rank: tuple[Any, ...],
    second: dict[str, Any],
    second_rank: tuple[Any, ...],
) -> tuple[dict[str, Any], tuple[Any, ...]]:
    if second_rank < first_rank:
        winner, loser, best_rank = dict(second), first, second_rank
    else:
        winner, loser, best_rank = dict(first), second, first_rank

    if is_critical_entry(loser) and not is_critical_entry(winner):
        winner["critical"] = True
        if "severity" not in winner and "severity" in loser:
            winner["severity"] = loser["severity"]
        best_rank = (-1, min(first_rank[1], second_rank[1]), best_rank[2], best_rank[3], best_rank[4])

    for meta_key in ("source", "shift_id", "author", "provenance", "reason", "expires_at_utc", "expiry_utc"):
        if (meta_key not in winner or winner[meta_key] in (None, "")) and loser.get(meta_key) not in (None, ""):
            winner[meta_key] = loser[meta_key]
    return winner, best_rank


def _dedup_entry_list(
    entries: Sequence[dict[str, Any]],
    *,
    kind_override: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Deduplicate entries using canonical keys, preserving highest severity/score/recency."""
    slots: list[dict[str, Any] | None] = []
    slot_ranks: list[tuple[Any, ...]] = []
    key_to_slot: dict[tuple[str, ...], int] = {}
    deduped = 0

    for idx, entry in enumerate(entries):
        cand_keys = _entry_dedup_keys(entry, kind_override=kind_override)
        cand_rank = _entry_rank_tuple(entry, idx)
        matched_slot: int | None = None
        for k in cand_keys:
            if k in key_to_slot:
                matched_slot = key_to_slot[k]
                break

        if matched_slot is None:
            slot_idx = len(slots)
            slots.append(dict(entry))
            slot_ranks.append(cand_rank)
            for k in cand_keys:
                key_to_slot[k] = slot_idx
        else:
            deduped += 1
            existing = slots[matched_slot]
            assert existing is not None
            merged, merged_rank = _merge_entries(existing, slot_ranks[matched_slot], entry, cand_rank)
            slots[matched_slot] = merged
            slot_ranks[matched_slot] = merged_rank
            for k in cand_keys:
                key_to_slot[k] = matched_slot

    retained = [item for item in slots if item is not None]
    return retained, deduped


def _effective_char_budget(
    *,
    max_tokens: int | None,
    max_chars: int | None,
    chars_per_token: float,
) -> int | None:
    limits: list[int] = []
    if max_chars is not None:
        limits.append(max(0, int(max_chars)))
    if max_tokens is not None:
        ratio = float(chars_per_token)
        if not math.isfinite(ratio) or ratio <= 0.0:
            ratio = DEFAULT_CHARS_PER_TOKEN
        limits.append(max(0, math.floor(max(0, int(max_tokens)) * ratio)))
    return min(limits) if limits else None


def compact_cone_records(
    *,
    scars: Sequence[Mapping[str, Any]],
    pheromones: Sequence[Mapping[str, Any]],
    now_ts: float | None = None,
    now_utc: datetime | float | str | None = None,
    max_tokens: int | None = None,
    max_chars: int | None = None,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
) -> ConeRecordsCompaction:
    """Compact separated scar and pheromone record collections.

    Performs Reason+Expiry TTL pruning and canonical deduplication while
    preserving active (non-expired) critical/P0 guardrails and returning a
    structured :class:`CompactionReceipt`.
    """
    resolved_now: datetime | float | str | None = now_utc if now_utc is not None else now_ts
    if not scars and not pheromones:
        return ConeRecordsCompaction(
            scars=[],
            pheromones=[],
            scars_deduped=0,
            pheromones_deduped=0,
            receipt=CompactionReceipt(
                input_entries=0,
                output_entries=0,
                expired_pruned=0,
                deduped=0,
                estimated_tokens_saved=0,
                critical_retained=0,
            ),
        )
    input_scars = [dict(s) for s in scars]
    input_pheromones = [dict(p) for p in pheromones]
    input_entries = len(input_scars) + len(input_pheromones)

    input_rendered = "\n".join(
        [_render_entry_line(p) for p in input_pheromones]
        + [_render_entry_line(s) for s in input_scars]
    )
    input_chars = len(input_rendered)

    expired_pruned = 0
    live_scars: list[dict[str, Any]] = []
    for sc in input_scars:
        if is_entry_expired(sc, now_utc=resolved_now):
            expired_pruned += 1
            continue
        live_scars.append(sc)

    live_pheromones: list[dict[str, Any]] = []
    for ph in input_pheromones:
        if is_entry_expired(ph, now_utc=resolved_now):
            expired_pruned += 1
            continue
        live_pheromones.append(ph)

    deduped_scars, scars_deduped = _dedup_entry_list(live_scars, kind_override="scar")
    deduped_pheromones, pheromones_deduped = _dedup_entry_list(live_pheromones)

    budget_trimmed = 0
    char_budget = _effective_char_budget(
        max_tokens=max_tokens,
        max_chars=max_chars,
        chars_per_token=chars_per_token,
    )
    if char_budget is not None:
        tagged: list[tuple[str, dict[str, Any], int]] = []
        for idx, ph in enumerate(deduped_pheromones):
            tagged.append(("pheromone", ph, idx))
        for idx, sc in enumerate(deduped_scars):
            tagged.append(("scar", sc, len(deduped_pheromones) + idx))

        tagged.sort(key=lambda item: _entry_rank_tuple(item[1], item[2]))

        kept_pheromones: list[dict[str, Any]] = []
        kept_scars: list[dict[str, Any]] = []
        used_chars = 0
        for bucket, entry, _ in tagged:
            line = _render_entry_line(entry)
            addition = len(line) + (1 if used_chars > 0 else 0)
            critical = is_critical_entry(entry)
            if critical or (used_chars + addition <= char_budget):
                used_chars += addition
                if bucket == "pheromone":
                    kept_pheromones.append(entry)
                else:
                    kept_scars.append(entry)
            else:
                budget_trimmed += 1

        deduped_pheromones = kept_pheromones
        deduped_scars = kept_scars

    output_rendered = "\n".join(
        [_render_entry_line(p) for p in deduped_pheromones]
        + [_render_entry_line(s) for s in deduped_scars]
    )
    output_chars = len(output_rendered)
    tokens_saved = max(
        0,
        estimate_tokens(input_rendered, chars_per_token=chars_per_token)
        - estimate_tokens(output_rendered, chars_per_token=chars_per_token),
    )
    critical_retained = sum(1 for s in deduped_scars if is_critical_entry(s)) + sum(
        1 for p in deduped_pheromones if is_critical_entry(p)
    )
    receipt = CompactionReceipt(
        input_entries=input_entries,
        output_entries=len(deduped_scars) + len(deduped_pheromones),
        expired_pruned=expired_pruned,
        deduped=scars_deduped + pheromones_deduped,
        estimated_tokens_saved=tokens_saved,
        critical_retained=critical_retained,
        budget_trimmed=budget_trimmed,
        input_chars=input_chars,
        output_chars=output_chars,
    )
    return ConeRecordsCompaction(
        scars=deduped_scars,
        pheromones=deduped_pheromones,
        scars_deduped=scars_deduped,
        pheromones_deduped=pheromones_deduped,
        receipt=receipt,
    )


def compact_memory_cone(
    entries: Sequence[Mapping[str, Any] | str] | None = None,
    *,
    block: str | None = None,
    now_utc: datetime | float | str | None = None,
    max_tokens: int | None = None,
    max_chars: int | None = None,
    header: str | None = None,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
    eviction_policy: bool = False,
    eviction_half_life_hours: float = DEFAULT_HALF_LIFE_HOURS,
    eviction_stale_after_hours: float = DEFAULT_STALE_AFTER_HOURS,
    eviction_min_retention_score: float = DEFAULT_MIN_RETENTION_SCORE,
    eviction_zero_hit_stale_penalty: float = DEFAULT_ZERO_HIT_STALE_PENALTY,
) -> CompactionResult:
    """Compact memory-cone entries or a rendered cone block deterministically.

    Accepts either structured ``entries`` (mappings or rendered ``[repel:...]``
    / ``[scar:...]`` lines) or a raw ``block`` string. Prunes expired entries
    via Reason+Expiry TTL metadata, deduplicates canonically equivalent entries,
    ranks by severity and recency, enforces optional ``max_tokens`` /
    ``max_chars`` budgets while always retaining active critical/P0 guardrails,
    and returns a :class:`CompactionResult` with a :class:`CompactionReceipt`.
    """
    normalized_inputs: list[dict[str, Any]] = []
    detected_header = header

    if block is not None:
        for raw_line in block.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            if detected_header is None and stripped.startswith("[Cone Memory"):
                detected_header = stripped
                continue
            if detected_header is not None and stripped == detected_header:
                continue
            normalized_inputs.append(_parse_cone_line(stripped))

    if entries is not None:
        for item in entries:
            if isinstance(item, str):
                stripped = item.strip()
                if not stripped:
                    continue
                if detected_header is None and stripped.startswith("[Cone Memory"):
                    detected_header = stripped
                    continue
                normalized_inputs.append(_parse_cone_line(stripped))
            elif isinstance(item, Mapping):
                normalized_inputs.append(dict(item))

    input_entries_count = len(normalized_inputs)
    input_lines = [_render_entry_line(entry) for entry in normalized_inputs]
    input_text = "\n".join(
        ([detected_header] if detected_header else []) + input_lines
    )
    input_chars = len(input_text)

    # 1. Reason+Expiry TTL pruning.
    expired_pruned = 0
    live_entries: list[dict[str, Any]] = []
    for entry in normalized_inputs:
        if is_entry_expired(entry, now_utc=now_utc):
            expired_pruned += 1
            continue
        live_entries.append(entry)

    # 2. Canonical deduplication (preserving highest severity, score, recency).
    deduped_entries, deduped_count = _dedup_entry_list(live_entries)

    # 2.5 Optional staleness/ROI scar eviction policy (never drops safety rails).
    evicted_low_roi = 0
    if eviction_policy and deduped_entries:
        eviction_report = apply_scar_eviction_policy(
            deduped_entries,
            now_utc=now_utc,
            half_life_hours=eviction_half_life_hours,
            stale_after_hours=eviction_stale_after_hours,
            min_retention_score=eviction_min_retention_score,
            zero_hit_stale_penalty=eviction_zero_hit_stale_penalty,
        )
        deduped_entries = list(eviction_report.kept_entries)
        evicted_low_roi = eviction_report.evicted_count

    # 3. Deterministic ranking by critical -> severity -> score -> recency.
    indexed = list(enumerate(deduped_entries))
    indexed.sort(key=lambda pair: _entry_rank_tuple(pair[1], pair[0]))
    ranked_entries = [entry for _, entry in indexed]

    # 4. Budget enforcement (never dropping active critical/P0 guardrails).
    char_budget = _effective_char_budget(
        max_tokens=max_tokens,
        max_chars=max_chars,
        chars_per_token=chars_per_token,
    )
    kept_entries: list[dict[str, Any]] = []
    kept_lines: list[str] = []
    budget_trimmed = 0

    used_chars = len(detected_header) if detected_header else 0
    for entry in ranked_entries:
        line = _render_entry_line(entry)
        addition = len(line) + (1 if used_chars > 0 else 0)
        critical = is_critical_entry(entry)
        if char_budget is None or critical or (used_chars + addition <= char_budget):
            kept_entries.append(entry)
            kept_lines.append(line)
            used_chars += addition
        else:
            budget_trimmed += 1

    output_parts = ([detected_header] if detected_header else []) + kept_lines
    output_block = "\n".join(output_parts)
    output_chars = len(output_block)
    tokens_saved = max(
        0,
        estimate_tokens(input_text, chars_per_token=chars_per_token)
        - estimate_tokens(output_block, chars_per_token=chars_per_token),
    )
    critical_retained = sum(1 for entry in kept_entries if is_critical_entry(entry))

    receipt = CompactionReceipt(
        input_entries=input_entries_count,
        output_entries=len(kept_entries),
        expired_pruned=expired_pruned,
        deduped=deduped_count,
        estimated_tokens_saved=tokens_saved,
        critical_retained=critical_retained,
        budget_trimmed=budget_trimmed,
        input_chars=input_chars,
        output_chars=output_chars,
        evicted_low_roi=evicted_low_roi,
    )
    return CompactionResult(
        entries=tuple(kept_entries),
        lines=tuple(kept_lines),
        block=output_block,
        receipt=receipt,
    )


@dataclass(frozen=True)
class ThreeGearSaliencePlan:
    """Composable 3-Gear salience scoring plan (S0 + S1 Jev + S2 DeepSeek).

    S0 produces deterministic structural scores; S1 identifies ambiguous
    mid-band entries for calibrated ``jev-1.16.0`` gating; S2 flags
    over-budget or high-uncertainty non-critical clusters for reasoning/healing.
    """

    gears: tuple[str, str, str]
    s1_model: str
    s2_model: str
    s0_scores: tuple[float, ...]
    s1_candidate_indices: tuple[int, ...]
    s2_candidate_indices: tuple[int, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "gears": list(self.gears),
            "s1_model": self.s1_model,
            "s2_model": self.s2_model,
            "s0_scores": list(self.s0_scores),
            "s1_candidate_indices": list(self.s1_candidate_indices),
            "s2_candidate_indices": list(self.s2_candidate_indices),
        }


def score_entry_salience_s0(
    entry: Mapping[str, Any],
    *,
    now_utc: datetime | float | str | None = None,
) -> float:
    """Compute a deterministic S0 structural salience score in ``[0.0, 1.0]``."""
    if is_critical_entry(entry):
        return 1.0
    sev_norm = min(1.0, _extract_severity_rank(entry) / 4.0)
    raw_score = _extract_entry_score(entry)
    score_norm = max(0.0, min(1.0, raw_score))
    ts = _extract_entry_timestamp(entry)
    now_ts = _resolve_now_ts(now_utc)
    if ts > 0.0 and now_ts >= ts:
        age_hours = (now_ts - ts) / 3600.0
        recency_norm = math.exp(-age_hours / 72.0)
    elif ts > now_ts:
        recency_norm = 1.0
    else:
        recency_norm = 0.5
    return round(min(1.0, (0.45 * sev_norm) + (0.35 * score_norm) + (0.20 * recency_norm)), 6)


def build_three_gear_salience_plan(
    entries: Sequence[Mapping[str, Any]],
    *,
    now_utc: datetime | float | str | None = None,
    max_tokens: int | None = None,
    max_chars: int | None = None,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
    s1_low: float = 0.25,
    s1_high: float = 0.75,
) -> ThreeGearSaliencePlan:
    """Build a composable S0 + S1 (Jev 1.16.0) + S2 (DeepSeek) salience plan.

    Never flattens scoring to S0-only: ambiguous mid-band entries route to S1
    calibrated gating, and over-budget non-critical entries route to S2 healing.
    """
    s0_scores: list[float] = []
    s1_candidates: list[int] = []
    s2_candidates: list[int] = []
    char_budget = _effective_char_budget(
        max_tokens=max_tokens,
        max_chars=max_chars,
        chars_per_token=chars_per_token,
    )
    running_chars = 0
    for idx, entry in enumerate(entries):
        score = score_entry_salience_s0(entry, now_utc=now_utc)
        s0_scores.append(score)
        critical = is_critical_entry(entry)
        if not critical and s1_low <= score <= s1_high:
            s1_candidates.append(idx)
        line = _render_entry_line(entry)
        addition = len(line) + (1 if running_chars > 0 else 0)
        running_chars += addition
        if not critical and char_budget is not None and running_chars > char_budget:
            s2_candidates.append(idx)
    return ThreeGearSaliencePlan(
        gears=(S0_GEAR_NAME, S1_GEAR_NAME, S2_GEAR_NAME),
        s1_model=MODEL_SLUG_JEV_1_16_0,
        s2_model=DEFAULT_S2_MODEL_LABEL,
        s0_scores=tuple(s0_scores),
        s1_candidate_indices=tuple(s1_candidates),
        s2_candidate_indices=tuple(s2_candidates),
    )


@dataclass(frozen=True)
class Tier0CompactionResult:
    """Result returned by :func:`compact_tier0_cone`."""

    block: str
    digest_sha256: str
    deduped_suppressed: bool
    contract_hash: str | None
    selected_scars: tuple[dict[str, Any], ...]
    input_chars: int
    output_chars: int
    token_reduction_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "block": self.block,
            "digest_sha256": self.digest_sha256,
            "deduped_suppressed": self.deduped_suppressed,
            "contract_hash": self.contract_hash,
            "selected_scars": [dict(s) for s in self.selected_scars],
            "input_chars": self.input_chars,
            "output_chars": self.output_chars,
            "token_reduction_pct": self.token_reduction_pct,
        }


_INLINE_PATH_RE = re.compile(r"[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.*\-]+)+")


def _glob_static_prefix_local(pattern: str) -> str:
    parts = pattern.split("/")
    static: list[str] = []
    for part in parts:
        if any(ch in part for ch in "*?[]"):
            break
        static.append(part)
    return "/".join(static)


def _extract_entry_globs(entry: Mapping[str, Any]) -> list[str]:
    candidates: list[str] = []
    for key in ("owned_globs", "globs", "files"):
        raw = entry.get(key)
        if isinstance(raw, str) and raw.strip():
            candidates.append(raw.strip())
        elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    candidates.append(item.strip())
    for key in ("scope", "path", "file_path", "target"):
        raw = entry.get(key)
        if isinstance(raw, str) and raw.strip():
            candidates.append(raw.strip())
    if not candidates:
        for key in ("summary", "reason", "note", "raw_line"):
            raw = entry.get(key)
            if isinstance(raw, str) and raw:
                candidates.extend(_INLINE_PATH_RE.findall(raw))
    seen: set[str] = set()
    normalized: list[str] = []
    for cand in candidates:
        norm = _normalize_scope(cand)
        if norm and norm not in seen:
            seen.add(norm)
            normalized.append(norm)
    return normalized


def score_glob_intersection(
    entry: Mapping[str, Any] | str,
    owned_globs: Sequence[str],
) -> float:
    """Score how strongly an entry's paths/globs intersect ``owned_globs``.

    Returns ``0.0`` when unrelated. Higher is stronger (max ``1.0``).
    """
    norm_owned = [_normalize_scope(g) for g in owned_globs if str(g).strip()]
    norm_owned = [g for g in norm_owned if g]
    if not norm_owned:
        return 0.0
    if isinstance(entry, str):
        parsed = _parse_cone_line(entry)
        entry_globs = _extract_entry_globs(parsed)
    else:
        entry_globs = _extract_entry_globs(entry)
    if not entry_globs:
        return 0.0

    best = 0.0
    for eg in entry_globs:
        eg_prefix = _glob_static_prefix_local(eg)
        for og in norm_owned:
            og_prefix = _glob_static_prefix_local(og)
            if eg == og:
                return 1.0
            if fnmatch.fnmatchcase(eg, og) or fnmatch.fnmatchcase(og, eg):
                best = max(best, 0.85)
                continue
            if eg_prefix and og_prefix:
                if eg_prefix == og_prefix:
                    best = max(best, 0.75)
                elif eg_prefix.startswith(og_prefix + "/") or og_prefix.startswith(eg_prefix + "/"):
                    best = max(best, 0.65)
    return round(best, 6)


def _trim_on_word_boundary(text: str, max_len: int) -> str:
    """Trim ``text`` to ``<= max_len`` strictly on a whitespace word boundary."""
    if max_len <= 0:
        return ""
    cleaned = _WHITESPACE_RE.sub(" ", text.strip())
    if len(cleaned) <= max_len:
        return cleaned
    window = cleaned[: max_len + 1]
    last_space = window.rfind(" ")
    if last_space <= 0:
        return ""
    return window[:last_space].rstrip(" ,;:-")


def compact_tier0_cone(
    entries: Sequence[Mapping[str, Any] | str] | None = None,
    *,
    block: str | None = None,
    owned_globs: Sequence[str] = (),
    contract_hash: str | None = None,
    max_chars: int = TIER0_DEFAULT_MAX_CHARS,
    top_scars: int = TIER0_TOP_SCARS,
    header: str = "[Cone Memory Tier-0]",
    seen_digests: Collection[str] | None = None,
    last_digest_sha256: str | None = None,
    now_utc: datetime | float | str | None = None,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
) -> Tier0CompactionResult:
    """Produce a ``<= max_chars`` glob-matched Tier-0 cone digest.

    Preserves active ``contract_hash`` (when supplied) and up to ``top_scars``
    file-matched scars without mid-word truncation. Computes a deterministic
    ``digest_sha256`` and suppresses repeated injections matching
    ``seen_digests`` or ``last_digest_sha256``.
    """
    budget = max(0, int(max_chars))
    normalized_inputs: list[dict[str, Any]] = []
    input_chunks: list[str] = []

    if block is not None:
        input_chunks.append(block)
        for raw_line in block.splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("[Cone Memory"):
                continue
            normalized_inputs.append(_parse_cone_line(stripped))

    if entries is not None:
        for item in entries:
            if isinstance(item, str):
                stripped = item.strip()
                if not stripped or stripped.startswith("[Cone Memory"):
                    continue
                input_chunks.append(stripped)
                normalized_inputs.append(_parse_cone_line(stripped))
            elif isinstance(item, Mapping):
                rec = dict(item)
                input_chunks.append(_render_entry_line(rec))
                normalized_inputs.append(rec)

    input_text = "\n".join(input_chunks)
    input_chars = len(input_text)

    # 1. Prune expired entries and deduplicate canonically.
    live_entries = [e for e in normalized_inputs if not is_entry_expired(e, now_utc=now_utc)]
    deduped_entries, _ = _dedup_entry_list(live_entries)

    # 2. Score glob intersection and exclude unrelated entries when owned_globs supplied.
    has_globs = any(str(g).strip() for g in owned_globs)
    scored_scars: list[tuple[float, tuple[Any, ...], dict[str, Any]]] = []
    for idx, entry in enumerate(deduped_entries):
        kind = _detect_entry_kind(entry)
        if kind != "scar" and kind not in _PHEROMONE_KINDS:
            continue
        glob_score = score_glob_intersection(entry, owned_globs) if has_globs else 0.5
        if has_globs and glob_score <= 0.0:
            continue
        if kind == "scar":
            scored_scars.append((glob_score, _entry_rank_tuple(entry, idx), entry))

    scored_scars.sort(key=lambda item: (-item[0], item[1]))
    chosen_scars = [item[2] for item in scored_scars[: max(0, int(top_scars))]]

    # 3. Build section/word-boundary-safe Tier-0 block within budget.
    lines: list[str] = []
    if header and len(header) <= budget:
        lines.append(header)
    if contract_hash:
        hash_line = f"contract_hash={contract_hash.strip()}"
        tentative = "\n".join(lines + [hash_line])
        if len(tentative) <= budget:
            lines.append(hash_line)

    rendered_scars: list[dict[str, Any]] = []
    for scar in chosen_scars:
        full_line = _render_entry_line(scar)
        current_len = len("\n".join(lines))
        sep = 1 if lines else 0
        remaining = budget - current_len - sep
        if remaining <= 0:
            break
        if len(full_line) <= remaining:
            lines.append(full_line)
            rendered_scars.append(scar)
        else:
            trimmed = _trim_on_word_boundary(full_line, remaining)
            if trimmed and trimmed.startswith("["):
                lines.append(trimmed)
                rendered_scars.append(scar)
            else:
                break

    final_block = "\n".join(lines)
    if len(final_block) > budget:
        final_block = _trim_on_word_boundary(final_block, budget)

    canonical_digest_src = "\n".join(
        [
            f"contract_hash={contract_hash.strip()}" if contract_hash else "",
            *[_render_entry_line(s) for s in rendered_scars],
            final_block,
        ]
    )
    digest_sha256 = hashlib.sha256(canonical_digest_src.encode("utf-8")).hexdigest()

    is_dup = bool(
        (last_digest_sha256 and digest_sha256 == last_digest_sha256)
        or (seen_digests is not None and digest_sha256 in seen_digests)
    )

    if is_dup:
        return Tier0CompactionResult(
            block="",
            digest_sha256=digest_sha256,
            deduped_suppressed=True,
            contract_hash=contract_hash,
            selected_scars=tuple(rendered_scars),
            input_chars=input_chars,
            output_chars=0,
            token_reduction_pct=100.0 if input_chars > 0 else 0.0,
        )

    in_tokens = estimate_tokens(input_text, chars_per_token=chars_per_token)
    out_tokens = estimate_tokens(final_block, chars_per_token=chars_per_token)
    reduction_pct = (
        round(max(0.0, ((in_tokens - out_tokens) / in_tokens) * 100.0), 2)
        if in_tokens > 0
        else 0.0
    )
    return Tier0CompactionResult(
        block=final_block,
        digest_sha256=digest_sha256,
        deduped_suppressed=False,
        contract_hash=contract_hash,
        selected_scars=tuple(rendered_scars),
        input_chars=input_chars,
        output_chars=len(final_block),
        token_reduction_pct=reduction_pct,
    )


def compact_context_for_role(
    context: str,
    *,
    role: str = "L3",
    budget_tokens: int = 200,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
) -> CompressedContext:
    """Compress multi-section context selectively for ``role`` within ``budget_tokens``."""
    return compress_context_for_role(
        context,
        role=role,
        budget_tokens=budget_tokens,
        chars_per_token=chars_per_token,
    )


__all__ = [
    "DEFAULT_CHARS_PER_TOKEN",
    "DEFAULT_S2_MODEL_LABEL",
    "S0_GEAR_NAME",
    "S1_GEAR_NAME",
    "S2_GEAR_NAME",
    "TIER0_DEFAULT_MAX_CHARS",
    "TIER0_TOP_SCARS",
    "CompactionReceipt",
    "CompactionResult",
    "CompressedContext",
    "ConeRecordsCompaction",
    "ThreeGearSaliencePlan",
    "Tier0CompactionResult",
    "build_three_gear_salience_plan",
    "compact_cone_records",
    "compact_context_for_role",
    "compact_memory_cone",
    "compact_tier0_cone",
    "estimate_tokens",
    "is_critical_entry",
    "is_entry_expired",
    "parse_utc_timestamp",
    "score_entry_salience_s0",
    "score_glob_intersection",
]
