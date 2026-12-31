"""Zero-leak read-only Prompt Vault usage & ``/pcp`` compounding telemetry.

Strictly metadata-only: never logs, stores, serializes, or renders raw prompt
bodies, raw PCP inline payloads, summaries, API keys, tokens, or secrets.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.prompts.vault import PromptVault

SCHEMA_VERSION = "1.0"
PRIVACY_MODE = "zero_leak_metadata_only"

# Strict allowlist for prompt identifiers so arbitrary text/secrets cannot leak
# through malformed name fields.
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SAFE_TS_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})?$")
_VALID_SCOPES: frozenset[str] = frozenset({"repo", "global", "builtin"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        return 0
    return max(val, 0)


def _sanitize_name(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if cleaned.lower().startswith("@prompt:"):
        cleaned = cleaned.split(":", 1)[1].strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        return None
    if not _SAFE_NAME_RE.match(cleaned):
        return None
    return cleaned


def _sanitize_ts(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 40:
        return None
    if not _SAFE_TS_RE.match(cleaned):
        return None
    return cleaned


def _pick_latest_ts(current: str | None, candidate: str | None) -> str | None:
    if candidate is None:
        return current
    if current is None:
        return candidate
    return max(current, candidate)


def _read_json_dict(path: Path) -> tuple[dict[str, Any] | None, bool]:
    """Read a JSON object; returns ``(data, is_malformed)``."""
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError:
        return None, True
    if not raw.strip():
        return None, False
    try:
        parsed = json.loads(raw)
    except (ValueError, json.JSONDecodeError):
        return None, True
    if not isinstance(parsed, dict):
        return None, True
    return parsed, False


@dataclass(frozen=True)
class PromptUsageRecord:
    """Zero-leak usage summary for a single ``@prompt:<Name>`` entry."""

    name: str
    count: int
    scope: str
    estimated_tokens_per_use: int = 0
    estimated_tokens_saved: int = 0
    last_used_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "count": self.count,
            "scope": self.scope,
            "estimated_tokens_per_use": self.estimated_tokens_per_use,
            "estimated_tokens_saved": self.estimated_tokens_saved,
            "last_used_at": self.last_used_at,
        }


@dataclass(frozen=True)
class PcpCompoundingStats:
    """Aggregate ``/pcp`` anchor survival metrics (no inline text or conv IDs)."""

    anchors_total: int = 0
    anchors_active: int = 0
    anchors_paused: int = 0
    total_compactions_survived: int = 0
    max_compactions_survived: int = 0
    avg_compactions_survived: float = 0.0
    repo_anchor_present: bool = False
    conversation_anchors_count: int = 0
    anchored_prompt_refs: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "anchors_total": self.anchors_total,
            "anchors_active": self.anchors_active,
            "anchors_paused": self.anchors_paused,
            "total_compactions_survived": self.total_compactions_survived,
            "max_compactions_survived": self.max_compactions_survived,
            "avg_compactions_survived": round(self.avg_compactions_survived, 2),
            "repo_anchor_present": self.repo_anchor_present,
            "conversation_anchors_count": self.conversation_anchors_count,
            "anchored_prompt_refs": list(self.anchored_prompt_refs),
        }


@dataclass(frozen=True)
class VaultTelemetryReport:
    """Structured zero-leak telemetry report for Prompt Vault & ``/pcp``."""

    schema_version: str = SCHEMA_VERSION
    generated_utc: str = ""
    repo_root: str = ""
    prompts_available: int = 0
    prompts_by_scope: dict[str, int] = field(default_factory=dict)
    total_expansions: int = 0
    unique_prompts_used: int = 0
    top_prompts: tuple[PromptUsageRecord, ...] = ()
    estimated_tokens_saved: int = 0
    dedup_savings_tokens: int = 0
    cache_hit_count: int = 0
    pcp: PcpCompoundingStats = field(default_factory=PcpCompoundingStats)
    sources_scanned: tuple[str, ...] = ()
    malformed_files_skipped: int = 0
    privacy_mode: str = PRIVACY_MODE

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_utc": self.generated_utc,
            "repo_root": self.repo_root,
            "privacy_mode": self.privacy_mode,
            "prompts_available": self.prompts_available,
            "prompts_by_scope": dict(self.prompts_by_scope),
            "total_expansions": self.total_expansions,
            "unique_prompts_used": self.unique_prompts_used,
            "top_prompts": [item.to_dict() for item in self.top_prompts],
            "estimated_tokens_saved": self.estimated_tokens_saved,
            "dedup_savings_tokens": self.dedup_savings_tokens,
            "cache_hit_count": self.cache_hit_count,
            "pcp": self.pcp.to_dict(),
            "sources_scanned": list(self.sources_scanned),
            "malformed_files_skipped": self.malformed_files_skipped,
        }


@dataclass
class _UsageAccumulator:
    name: str
    scope: str
    count: int = 0
    tokens_per_use: int = 0
    explicit_saved_tokens: int = 0
    cache_hit_tokens: int = 0
    last_used_at: str | None = None


def _get_or_create_acc(
    table: dict[str, _UsageAccumulator],
    catalog: dict[str, tuple[str, str, int]],
    safe_name: str,
    scope_hint: str | None = None,
) -> _UsageAccumulator:
    key = safe_name.casefold()
    existing = table.get(key)
    if existing is not None:
        return existing
    if key in catalog:
        canonical, scope, tok = catalog[key]
        acc = _UsageAccumulator(name=canonical, scope=scope, tokens_per_use=tok)
    else:
        scope = scope_hint if scope_hint in _VALID_SCOPES else "unknown"
        acc = _UsageAccumulator(name=safe_name, scope=scope, tokens_per_use=0)
    table[key] = acc
    return acc


def _record_usage_event(
    event: dict[str, Any],
    table: dict[str, _UsageAccumulator],
    catalog: dict[str, tuple[str, str, int]],
) -> tuple[int, int]:
    """Ingest a single usage event dict (metadata only).

    Returns ``(dedup_saved_delta, cache_hits_delta)``.
    """
    dedup_delta = _safe_nonneg_int(
        event.get("dedup_saved_tokens", event.get("dedup_savings_tokens", 0))
    )
    cache_hit = bool(event.get("cache_hit", False))
    cache_delta = 1 if cache_hit else 0

    raw_name = event.get("prompt") or event.get("name") or event.get("prompt_ref")
    safe_name = _sanitize_name(raw_name)
    if safe_name is None:
        return dedup_delta, cache_delta

    count = _safe_nonneg_int(event.get("count", event.get("expansions", 1)))
    if count == 0 and "count" not in event and "expansions" not in event:
        count = 1
    scope_hint = event.get("scope")
    scope_str = scope_hint if isinstance(scope_hint, str) else None
    ts = _sanitize_ts(
        event.get("last_used_at") or event.get("timestamp") or event.get("ts")
    )
    explicit_saved = _safe_nonneg_int(event.get("tokens_saved", 0))
    event_tokens = _safe_nonneg_int(event.get("tokens", 0))

    acc = _get_or_create_acc(table, catalog, safe_name, scope_hint=scope_str)
    acc.count += count
    if acc.tokens_per_use == 0 and event_tokens > 0:
        acc.tokens_per_use = event_tokens
    acc.explicit_saved_tokens += explicit_saved + dedup_delta
    if cache_hit:
        tok_for_hit = event_tokens if event_tokens > 0 else acc.tokens_per_use
        acc.cache_hit_tokens += tok_for_hit
    acc.last_used_at = _pick_latest_ts(acc.last_used_at, ts)
    return dedup_delta, cache_delta


def _scan_usage_jsonl(
    path: Path,
    table: dict[str, _UsageAccumulator],
    catalog: dict[str, tuple[str, str, int]],
) -> tuple[bool, int, int, int]:
    """Scan a JSONL usage log.

    Returns ``(scanned, malformed_count, dedup_saved_delta, cache_hits_delta)``.
    """
    if not path.is_file():
        return False, 0, 0, 0
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return False, 1, 0, 0

    malformed = 0
    dedup_total = 0
    cache_total = 0
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except (ValueError, json.JSONDecodeError):
            malformed += 1
            continue
        if not isinstance(parsed, dict):
            malformed += 1
            continue
        d_delta, c_delta = _record_usage_event(parsed, table, catalog)
        dedup_total += d_delta
        cache_total += c_delta
    return True, malformed, dedup_total, cache_total


def _scan_usage_json(
    path: Path,
    table: dict[str, _UsageAccumulator],
    catalog: dict[str, tuple[str, str, int]],
) -> tuple[bool, int, int, int]:
    """Scan a JSON telemetry summary object.

    Returns ``(scanned, malformed_count, dedup_saved_delta, cache_hits_delta)``.
    """
    if not path.is_file():
        return False, 0, 0, 0
    data, is_malformed = _read_json_dict(path)
    if data is None:
        return False, 1 if is_malformed else 0, 0, 0

    malformed = 0
    dedup_total = _safe_nonneg_int(data.get("dedup_savings_tokens", 0))
    cache_total = _safe_nonneg_int(data.get("cache_hits", data.get("cache_hit_count", 0)))

    raw_prompts = data.get("prompts")
    if isinstance(raw_prompts, dict):
        for raw_key, raw_val in raw_prompts.items():
            safe_name = _sanitize_name(raw_key)
            if safe_name is None:
                malformed += 1
                continue
            if isinstance(raw_val, dict):
                ev = dict(raw_val)
                ev.setdefault("name", safe_name)
                d_delta, c_delta = _record_usage_event(ev, table, catalog)
                dedup_total += d_delta
                cache_total += c_delta
            elif isinstance(raw_val, int) and not isinstance(raw_val, bool) and raw_val >= 0:
                acc = _get_or_create_acc(table, catalog, safe_name)
                acc.count += raw_val
            else:
                malformed += 1
    elif isinstance(raw_prompts, list):
        for item in raw_prompts:
            if not isinstance(item, dict):
                malformed += 1
                continue
            d_delta, c_delta = _record_usage_event(item, table, catalog)
            dedup_total += d_delta
            cache_total += c_delta

    raw_expansions = data.get("expansions")
    if isinstance(raw_expansions, list):
        for item in raw_expansions:
            if not isinstance(item, dict):
                malformed += 1
                continue
            d_delta, c_delta = _record_usage_event(item, table, catalog)
            dedup_total += d_delta
            cache_total += c_delta

    return True, malformed, dedup_total, cache_total


def _scan_pcp_anchors(
    repo_root: Path,
    table: dict[str, _UsageAccumulator],
    catalog: dict[str, tuple[str, str, int]],
) -> tuple[PcpCompoundingStats, list[str], int]:
    """Read repo and per-conversation ``/pcp`` anchor metadata (zero inline text)."""
    sources: list[str] = []
    malformed = 0
    survival_counts: list[int] = []
    active_count = 0
    paused_count = 0
    repo_anchor_present = False
    conv_anchor_count = 0
    anchored_refs_seen: dict[str, str] = {}

    candidates: list[tuple[bool, Path]] = []
    repo_anchor = repo_root / ".ops" / "pcp_anchor.json"
    if repo_anchor.is_file():
        candidates.append((True, repo_anchor))

    conv_dir = repo_root / ".ops" / "pcp_anchors"
    if conv_dir.is_dir():
        try:
            for child in sorted(conv_dir.iterdir(), key=lambda p: p.name):
                if child.is_file() and child.suffix.lower() == ".json":
                    candidates.append((False, child))
        except OSError:
            malformed += 1

    for is_repo, path in candidates:
        doc, is_malformed = _read_json_dict(path)
        if doc is None:
            if is_malformed:
                malformed += 1
            continue
        sources.append(str(path.name if is_repo else f"pcp_anchors/{path.name}"))
        if is_repo:
            repo_anchor_present = True
        else:
            conv_anchor_count += 1

        is_paused = bool(doc.get("paused", False))
        is_active = bool(doc.get("active", False)) and not is_paused
        if is_paused:
            paused_count += 1
        elif is_active:
            active_count += 1

        survived = _safe_nonneg_int(doc.get("compactions_survived", 0))
        survival_counts.append(survived)

        safe_ref = _sanitize_name(doc.get("prompt_ref"))
        if safe_ref is not None:
            anchored_refs_seen.setdefault(safe_ref.casefold(), safe_ref)
            if survived > 0:
                ts = _sanitize_ts(
                    doc.get("last_injected_at") or doc.get("updated_at") or doc.get("armed_at")
                )
                acc = _get_or_create_acc(table, catalog, safe_ref)
                acc.count += survived
                acc.last_used_at = _pick_latest_ts(acc.last_used_at, ts)

    total_anchors = len(survival_counts)
    total_survived = sum(survival_counts)
    max_survived = max(survival_counts) if survival_counts else 0
    avg_survived = (total_survived / total_anchors) if total_anchors > 0 else 0.0

    stats = PcpCompoundingStats(
        anchors_total=total_anchors,
        anchors_active=active_count,
        anchors_paused=paused_count,
        total_compactions_survived=total_survived,
        max_compactions_survived=max_survived,
        avg_compactions_survived=avg_survived,
        repo_anchor_present=repo_anchor_present,
        conversation_anchors_count=conv_anchor_count,
        anchored_prompt_refs=tuple(sorted(anchored_refs_seen.values(), key=str.casefold)),
    )
    return stats, sources, malformed


def collect_vault_telemetry(
    repo_root: Path | None = None,
    global_dir: Path | None = None,
) -> VaultTelemetryReport:
    """Collect read-only, zero-leak Prompt Vault usage & ``/pcp`` telemetry."""
    resolved_repo = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    resolved_global = Path(global_dir).expanduser().resolve() if global_dir is not None else None
    vault = PromptVault(repo_root=resolved_repo, global_dir=resolved_global)

    catalog: dict[str, tuple[str, str, int]] = {}
    prompts_by_scope: dict[str, int] = {"repo": 0, "global": 0, "builtin": 0}
    try:
        entries = vault.list_prompts()
    except OSError:
        entries = []

    for entry in entries:
        # Strictly metadata only: never read or retain entry.content / entry.summary.
        scope = entry.scope if entry.scope in _VALID_SCOPES else "builtin"
        prompts_by_scope[scope] = prompts_by_scope.get(scope, 0) + 1
        catalog[entry.name.casefold()] = (entry.name, scope, max(0, int(entry.tokens)))

    usage_table: dict[str, _UsageAccumulator] = {}
    sources_scanned: list[str] = []
    malformed_total = 0
    dedup_savings_total = 0
    cache_hits_total = 0

    jsonl_candidates: list[tuple[str, Path]] = [
        (".ops/prompt_usage.jsonl", resolved_repo / ".ops" / "prompt_usage.jsonl"),
        ("global/prompt_usage.jsonl", vault.global_dir.parent / "prompt_usage.jsonl"),
    ]
    for label, path in jsonl_candidates:
        scanned, bad, d_delta, c_delta = _scan_usage_jsonl(path, usage_table, catalog)
        if scanned:
            sources_scanned.append(label)
        malformed_total += bad
        dedup_savings_total += d_delta
        cache_hits_total += c_delta

    json_candidates: list[tuple[str, Path]] = [
        (".ops/prompt_telemetry.json", resolved_repo / ".ops" / "prompt_telemetry.json"),
        ("global/.telemetry.json", vault.global_dir / ".telemetry.json"),
    ]
    for label, path in json_candidates:
        scanned, bad, d_delta, c_delta = _scan_usage_json(path, usage_table, catalog)
        if scanned:
            sources_scanned.append(label)
        malformed_total += bad
        dedup_savings_total += d_delta
        cache_hits_total += c_delta

    pcp_stats, pcp_sources, pcp_bad = _scan_pcp_anchors(resolved_repo, usage_table, catalog)
    sources_scanned.extend(pcp_sources)
    malformed_total += pcp_bad

    records: list[PromptUsageRecord] = []
    total_expansions = 0
    total_saved = 0
    for acc in usage_table.values():
        reuse_saved = max(0, acc.count - 1) * acc.tokens_per_use
        est_saved = reuse_saved + acc.explicit_saved_tokens + acc.cache_hit_tokens
        total_expansions += acc.count
        total_saved += est_saved
        records.append(
            PromptUsageRecord(
                name=acc.name,
                count=acc.count,
                scope=acc.scope,
                estimated_tokens_per_use=acc.tokens_per_use,
                estimated_tokens_saved=est_saved,
                last_used_at=acc.last_used_at,
            )
        )

    # Include any report-level dedup savings not tied to a named prompt event.
    if dedup_savings_total > sum(a.explicit_saved_tokens for a in usage_table.values()):
        total_saved += dedup_savings_total - sum(
            a.explicit_saved_tokens for a in usage_table.values()
        )

    records.sort(key=lambda r: (-r.count, -r.estimated_tokens_saved, r.name.casefold()))

    return VaultTelemetryReport(
        schema_version=SCHEMA_VERSION,
        generated_utc=_utc_now_iso(),
        repo_root=str(resolved_repo),
        prompts_available=len(entries),
        prompts_by_scope=prompts_by_scope,
        total_expansions=total_expansions,
        unique_prompts_used=len(records),
        top_prompts=tuple(records),
        estimated_tokens_saved=total_saved,
        dedup_savings_tokens=dedup_savings_total,
        cache_hit_count=cache_hits_total,
        pcp=pcp_stats,
        sources_scanned=tuple(sources_scanned),
        malformed_files_skipped=malformed_total,
        privacy_mode=PRIVACY_MODE,
    )


def render_vault_telemetry_summary(report: VaultTelemetryReport) -> str:
    """Render a concise, zero-leak plain-English summary of *report*."""
    scope_parts = [
        f"{scope}={report.prompts_by_scope.get(scope, 0)}"
        for scope in ("repo", "global", "builtin")
    ]
    lines: list[str] = [
        "Prompt Vault & /pcp Telemetry (zero-leak metadata only)",
        f"  Vault prompts: {report.prompts_available} ({', '.join(scope_parts)})",
        (
            f"  Expansions: {report.total_expansions} across "
            f"{report.unique_prompts_used} prompt(s) | "
            f"Est. tokens saved: ~{report.estimated_tokens_saved} tok "
            f"(dedup: ~{report.dedup_savings_tokens} tok, cache hits: {report.cache_hit_count})"
        ),
    ]

    if report.top_prompts:
        lines.append("  Top prompts:")
        for rec in report.top_prompts[:10]:
            ts_part = f", last={rec.last_used_at}" if rec.last_used_at else ""
            lines.append(
                f"    - @prompt:{rec.name} [{rec.scope}]: "
                f"{rec.count}x, ~{rec.estimated_tokens_saved} tok saved{ts_part}"
            )
    else:
        lines.append("  Top prompts: none recorded yet")

    pcp = report.pcp
    lines.append(
        "  /pcp compounding: "
        f"{pcp.total_compactions_survived} compaction(s) survived | "
        f"anchors: {pcp.anchors_active} active / {pcp.anchors_paused} paused / "
        f"{pcp.anchors_total} total | "
        f"max={pcp.max_compactions_survived}, avg={pcp.avg_compactions_survived:.2f}"
    )
    if pcp.anchored_prompt_refs:
        refs = ", ".join(f"@prompt:{name}" for name in pcp.anchored_prompt_refs)
        lines.append(f"  Anchored refs: {refs}")
    if report.malformed_files_skipped > 0:
        lines.append(
            f"  Note: skipped {report.malformed_files_skipped} malformed telemetry record(s)/file(s)."
        )
    return "\n".join(lines)
