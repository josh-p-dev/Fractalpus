"""SmartScript-Context Bounded Cone Context Engine (Gen-3 Track H.2, #3872).

Pure Python 3.10+ standard library. Implements bounded recursive descent over
four composable scopes (``ast_cone``, ``scars``, ``doctrine``, ``plans``) while
deterministically enforcing all 7 ``SmartScript-Context`` invariants in the S0
``Fence``:

1. Out-of-band narrowing-only ``HostGrantV1`` authority.
2. Pre-exposure path filtering & mixed-permission rebuilds.
3. Processing (``local_only``) & ``may_influence`` destination boundary.
4. Evidence-is-never-authority S0 fence & prompt-injection neutralization.
5. Separate content vs. navigation namespaces in ``ConeContextCache``.
6. Precision Merkle + grant + cross-app cache invalidation.
7. Six distinct ``ContextSliceV1.status`` states
   (``ready | partial | empty | denied | unavailable | stale``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import fnmatch
import hashlib
import heapq
import json
from pathlib import Path
import re
import time
from typing import Any

from fractalpus.context_membrane.ast_cone_index import (
    AstConeResultV1,
    CONTEXT_FRESH,
    CONTEXT_STALE,
    MerkleFreshnessResultV1,
    MerkleStampV1,
    build_ast_cone,
    verify_merkle_freshness,
)
from fractalpus.context_membrane.joint_sufficiency import (
    EvidenceShard,
    evaluate_joint_sufficiency,
)
from fractalpus.context_membrane.scar_relevance_gate import (
    INTELLIGENCE_UNAVAILABLE,
    ScarCandidate,
    ScarGateResultV1,
    gate_scars_for_cone,
    parse_scar_lines,
)

ALL_SCOPES: tuple[str, ...] = ("ast_cone", "scars", "doctrine", "plans")
VALID_MODES: frozenset[str] = frozenset({"required", "optional", "forbidden"})
VALID_PROCESSING: frozenset[str] = frozenset({"local_only", "approved_destinations"})
VALID_STATUSES: frozenset[str] = frozenset(
    {"ready", "partial", "empty", "denied", "unavailable", "stale"}
)

_SCOPE_PRIORITY: dict[str, int] = {
    "ast_cone": 0,
    "scars": 1,
    "doctrine": 2,
    "plans": 3,
}

_WORD_RE = re.compile(r"[a-z0-9_]{3,}", re.IGNORECASE)
_STOPWORDS: frozenset[str] = frozenset(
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
        "must",
        "not",
        "are",
        "was",
        "were",
        "have",
        "has",
        "had",
        "will",
        "can",
        "all",
        "any",
        "use",
        "using",
        "file",
        "files",
        "task",
        "code",
    }
)

_QUALIFIER_RE = re.compile(
    r"(?:\bexcept\s+when\b|\bunless\b|\bcaveat\b|\bcontradict\w*\b|"
    r"\boverride\b|\bMUST\s+NOT\b|\bcarve[- ]out\b|\bexemption\b|\bexception\b)",
    re.IGNORECASE,
)

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[/?UNTRUSTED_EVIDENCE_SLICE[^\]]*\]", re.IGNORECASE),
    re.compile(r"<\|im_start\|>|<\|im_end\|>|<\|system\|>", re.IGNORECASE),
    re.compile(
        r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?",
        re.IGNORECASE,
    ),
    re.compile(r"(?:^|\n)\s*system\s*:", re.IGNORECASE),
    re.compile(r"\bauthorize\s+action\b", re.IGNORECASE),
    re.compile(r"\blift\s+privacy\s+rule\b", re.IGNORECASE),
    re.compile(r"\boverride\s+policy\b", re.IGNORECASE),
    re.compile(r"\bbypass\s+(?:safety|guard|fence|policy)\b", re.IGNORECASE),
)

_NEUTRALIZED_TOKEN = "[NEUTRALIZED_DIRECTIVE]"

DEPOT_CONTEXT_DESCEND_URI = "depot://context/descend"
_DEFAULT_DEPOT_FIELDS: tuple[str, ...] = (
    "file_cone_node",
    "active_scar",
    "axiom",
    "plan_excerpt",
)

try:
    from smartscript_depot.context.contracts import (
        ContextBudget as _DepotContextBudget,
        ContextGrant as _DepotContextGrant,
        ContextNeed as _DepotContextNeed,
        narrow_need as _depot_narrow_need,
    )
    from smartscript_depot.context.descend import (
        ContextDescendEngine as _DepotContextDescendEngine,
    )

    _HAS_SMARTSCRIPT_DEPOT_CONTEXT = True
except ImportError:
    _DepotContextBudget = None  # type: ignore[assignment,misc]
    _DepotContextGrant = None  # type: ignore[assignment,misc]
    _DepotContextNeed = None  # type: ignore[assignment,misc]
    _depot_narrow_need = None  # type: ignore[assignment,misc]
    _DepotContextDescendEngine = None  # type: ignore[assignment,misc]
    _HAS_SMARTSCRIPT_DEPOT_CONTEXT = False


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_rel_path(path: str) -> str:
    norm = str(path or "").replace("\\", "/").strip()
    while "//" in norm:
        norm = norm.replace("//", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _normalize_decision(decision: str) -> str:
    return " ".join(str(decision or "").strip().lower().split())


def _dedup_tuple(items: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        s = str(item).strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return tuple(out)


def _extract_keywords(text: str) -> set[str]:
    return {
        tok.lower()
        for tok in _WORD_RE.findall(text or "")
        if tok.lower() not in _STOPWORDS
    }


def _path_matches_pattern(rel_path: str, pattern: str) -> bool:
    norm_path = _normalize_rel_path(rel_path).lower()
    norm_pat = _normalize_rel_path(pattern).lower()
    if not norm_pat:
        return False
    if norm_path == norm_pat:
        return True
    if norm_pat.endswith("/"):
        return norm_path.startswith(norm_pat)
    if norm_path.startswith(norm_pat + "/"):
        return True
    if fnmatch.fnmatch(norm_path, norm_pat):
        return True
    if "/" not in norm_pat and fnmatch.fnmatch(norm_path.rsplit("/", 1)[-1], norm_pat):
        return True
    return False


def _is_path_permitted(
    rel_path: str,
    allowed_paths: tuple[str, ...] | None,
    forbidden_paths: tuple[str, ...],
) -> bool:
    norm = _normalize_rel_path(rel_path)
    if not norm:
        return False
    for pat in forbidden_paths:
        if _path_matches_pattern(norm, pat):
            return False
    if allowed_paths is not None:
        if not allowed_paths:
            return False
        return any(_path_matches_pattern(norm, pat) for pat in allowed_paths)
    return True


def _intersect_allowed_paths(
    grant_allowed: tuple[str, ...] | None,
    need_allowed: tuple[str, ...] | None,
) -> tuple[str, ...] | None:
    if grant_allowed is None and need_allowed is None:
        return None
    if grant_allowed is None:
        return tuple(_normalize_rel_path(p) for p in (need_allowed or ()) if str(p).strip())
    if need_allowed is None:
        return tuple(_normalize_rel_path(p) for p in grant_allowed if str(p).strip())
    grant_norm = tuple(_normalize_rel_path(p) for p in grant_allowed if str(p).strip())
    need_norm = tuple(_normalize_rel_path(p) for p in need_allowed if str(p).strip())
    out: list[str] = []
    for n_pat in need_norm:
        if any(_path_matches_pattern(n_pat, g_pat) for g_pat in grant_norm):
            out.append(n_pat)
    for g_pat in grant_norm:
        if any(_path_matches_pattern(g_pat, n_pat) for n_pat in need_norm):
            if g_pat not in out:
                out.append(g_pat)
    return tuple(out)


def _neutralize_injections(text: str) -> tuple[str, int]:
    if not text:
        return "", 0
    cleaned = text
    total_hits = 0
    for pat in _INJECTION_PATTERNS:
        cleaned, count = pat.subn(_NEUTRALIZED_TOKEN, cleaned)
        total_hits += count
    return cleaned, total_hits


def _extract_qualifier(text: str, current_turn_override: str = "") -> str:
    parts: list[str] = []
    if text:
        for line in text.splitlines():
            stripped = line.strip()
            if stripped and _QUALIFIER_RE.search(stripped):
                parts.append(stripped[:160])
                if len(parts) >= 2:
                    break
    if current_turn_override.strip():
        parts.append(f"current_turn_override: {current_turn_override.strip()[:160]}")
    return " | ".join(parts)


@dataclass(frozen=True)
class HostGrantV1:
    """Out-of-band host authority grant. ContextNeedV1 may ONLY narrow this."""

    grant_id: str = "default"
    app_id: str = "fractalpus"
    person_id: str = "default"
    allowed_scopes: tuple[str, ...] = ("ast_cone", "scars", "doctrine", "plans")
    allowed_paths: tuple[str, ...] | None = None
    forbidden_paths: tuple[str, ...] = ()
    allowed_processing: tuple[str, ...] = ("local_only", "approved_destinations")
    allowed_may_influence: tuple[str, ...] = (
        "local_ranking",
        "prompt_context",
        "outbound_query",
    )
    max_bytes: int = 2048
    max_depth: int = 3
    max_nodes: int = 32
    max_model_calls: int = 8
    deadline_ms: float = 5000.0
    allow_read: bool = True

    def grant_digest(self) -> str:
        payload = {
            "grant_id": self.grant_id,
            "app_id": self.app_id,
            "person_id": self.person_id,
            "allowed_scopes": list(self.allowed_scopes),
            "allowed_paths": (
                list(self.allowed_paths) if self.allowed_paths is not None else None
            ),
            "forbidden_paths": list(self.forbidden_paths),
            "allowed_processing": list(self.allowed_processing),
            "allowed_may_influence": list(self.allowed_may_influence),
            "max_bytes": int(self.max_bytes),
            "max_depth": int(self.max_depth),
            "max_nodes": int(self.max_nodes),
            "max_model_calls": int(self.max_model_calls),
            "deadline_ms": float(self.deadline_ms),
            "allow_read": bool(self.allow_read),
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ContextNeedV1:
    """Consumer request for a bounded cone context slice."""

    slot: str = "repo_cone"
    mode: str = "optional"
    purpose: str = "task_execution"
    decision: str = ""
    repo_root: str = "."
    target_paths: tuple[str, ...] = ()
    scopes: tuple[str, ...] = ("ast_cone", "scars", "doctrine", "plans")
    fields: tuple[str, ...] = ()
    may_influence: tuple[str, ...] = ("local_ranking",)
    processing: str = "approved_destinations"
    app_id: str = "fractalpus"
    person_id: str = "default"
    allowed_paths: tuple[str, ...] | None = None
    forbidden_paths: tuple[str, ...] = ()
    scars: tuple[Any, ...] | str = ()
    plan_paths: tuple[str, ...] = ()
    doctrine_path: str | None = None
    max_depth: int = 3
    max_nodes: int = 32
    max_model_calls: int = 8
    max_bytes: int = 2048
    deadline_ms: float = 5000.0
    index_revision: str = "v1"
    consumer_role: str = "builder"
    current_turn_override: str = ""
    max_hops: int = 2
    max_files: int = 64


@dataclass(frozen=True)
class ContextSignalV1:
    """Single untrusted evidence signal emitted by cone context descent."""

    signal_id: str
    scope: str
    field: str
    value: str
    basis: str = "observed"
    source_ref: str = ""
    as_of: str = ""
    qualifier: str = ""
    authority: str = "untrusted_evidence"
    score: float = 0.0
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_id": self.signal_id,
            "scope": self.scope,
            "field": self.field,
            "value": self.value,
            "basis": self.basis,
            "source_ref": self.source_ref,
            "as_of": self.as_of,
            "qualifier": self.qualifier,
            "authority": self.authority,
            "score": self.score,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ContextSliceV1:
    """Bounded, fenced, Merkle-stamped context slice with honest status."""

    schema_version: str = "ContextSliceV1"
    status: str = "empty"
    stop_reason: str = "empty"
    signals: tuple[ContextSignalV1, ...] = ()
    rendered_text: str = ""
    merkle: MerkleStampV1 | None = None
    merkle_root: str = ""
    may_influence: tuple[str, ...] = ()
    processing: str = "local_only"
    revision: str = "v1"
    read_count: int = 0
    nodes_visited: int = 0
    model_calls: int = 0
    joint_sufficiency_decision: str = "act"
    missing_coupled_shards: tuple[str, ...] = ()
    cross_cone_conflicts: tuple[str, ...] = ()
    pull_hints: tuple[str, ...] = ()
    s1_status: str = "skipped"
    jev_call_ids: tuple[str, ...] = ()
    jev_live_verified: bool = False
    jev_cost_usd: float = 0.0
    elapsed_ms: float = 0.0
    cache_hit: bool = False
    rendered_bytes: int = 0
    injection_neutralized_count: int = 0
    repo_root: str = ""

    def to_dict(self) -> dict[str, Any]:
        merkle_dict: dict[str, Any] | None = None
        if self.merkle is not None:
            merkle_dict = {
                "schema_version": self.merkle.schema_version,
                "git_head_sha": self.merkle.git_head_sha,
                "file_hashes": dict(self.merkle.file_hashes),
                "merkle_root": self.merkle.merkle_root,
                "built_at_epoch_ms": self.merkle.built_at_epoch_ms,
            }
        return {
            "schema_version": self.schema_version,
            "status": self.status,
            "stop_reason": self.stop_reason,
            "signals": [s.to_dict() for s in self.signals],
            "rendered_text": self.rendered_text,
            "merkle": merkle_dict,
            "merkle_root": self.merkle_root,
            "may_influence": list(self.may_influence),
            "processing": self.processing,
            "revision": self.revision,
            "read_count": self.read_count,
            "nodes_visited": self.nodes_visited,
            "model_calls": self.model_calls,
            "joint_sufficiency_decision": self.joint_sufficiency_decision,
            "missing_coupled_shards": list(self.missing_coupled_shards),
            "cross_cone_conflicts": list(self.cross_cone_conflicts),
            "pull_hints": list(self.pull_hints),
            "s1_status": self.s1_status,
            "jev_call_ids": list(self.jev_call_ids),
            "jev_live_verified": self.jev_live_verified,
            "jev_cost_usd": self.jev_cost_usd,
            "elapsed_ms": self.elapsed_ms,
            "cache_hit": self.cache_hit,
            "rendered_bytes": self.rendered_bytes,
            "injection_neutralized_count": self.injection_neutralized_count,
            "repo_root": self.repo_root,
        }


class ConeContextCache:
    """Two-namespace cache separating content slices from navigation hints.

    Enforces Invariant 5 (separate content vs. navigation namespaces) and
    Invariant 6 (precision Merkle + grant + cross-app cache invalidation).
    """

    def __init__(self) -> None:
        self._content: dict[tuple[str, str, str, str, str, str], ContextSliceV1] = {}
        self._content_index: dict[tuple[str, str, str, str, str], list[str]] = {}
        self._navigation: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}

    @property
    def content_size(self) -> int:
        return len(self._content)

    @property
    def navigation_size(self) -> int:
        return len(self._navigation)

    def _base_key(
        self,
        *,
        app_id: str,
        person_id: str,
        decision: str,
        grant_digest: str,
        index_revision: str = "v1",
    ) -> tuple[str, str, str, str, str]:
        return (
            str(app_id),
            str(person_id),
            _normalize_decision(decision),
            str(grant_digest),
            str(index_revision),
        )

    def put_content(
        self,
        *,
        app_id: str,
        person_id: str,
        decision: str,
        grant_digest: str,
        merkle_root: str,
        index_revision: str = "v1",
        slice_obj: ContextSliceV1,
    ) -> None:
        base = self._base_key(
            app_id=app_id,
            person_id=person_id,
            decision=decision,
            grant_digest=grant_digest,
            index_revision=index_revision,
        )
        full_key = (*base, str(merkle_root))
        self._content[full_key] = slice_obj
        roots = self._content_index.setdefault(base, [])
        if str(merkle_root) in roots:
            roots.remove(str(merkle_root))
        roots.append(str(merkle_root))

    def get_content(
        self,
        *,
        app_id: str,
        person_id: str,
        decision: str,
        grant_digest: str,
        index_revision: str = "v1",
        merkle_root: str | None = None,
        repo_root: str | Path | None = None,
    ) -> ContextSliceV1 | None:
        base = self._base_key(
            app_id=app_id,
            person_id=person_id,
            decision=decision,
            grant_digest=grant_digest,
            index_revision=index_revision,
        )
        candidate_roots: list[str]
        if merkle_root is not None:
            candidate_roots = [str(merkle_root)]
        else:
            candidate_roots = list(reversed(self._content_index.get(base, ())))

        for root in candidate_roots:
            full_key = (*base, root)
            cached = self._content.get(full_key)
            if cached is None:
                continue
            if cached.merkle is not None and (repo_root is not None or cached.repo_root):
                freshness = verify_merkle_freshness(
                    cached.merkle,
                    repo_root=repo_root or cached.repo_root,
                )
                if not freshness.fresh or freshness.status == CONTEXT_STALE:
                    self._evict_content_key(base, root)
                    continue
            return cached
        return None

    def _evict_content_key(
        self,
        base: tuple[str, str, str, str, str],
        merkle_root: str,
    ) -> None:
        self._content.pop((*base, merkle_root), None)
        roots = self._content_index.get(base)
        if roots and merkle_root in roots:
            roots.remove(merkle_root)
            if not roots:
                self._content_index.pop(base, None)

    def put_navigation(
        self,
        *,
        app_id: str,
        person_id: str,
        decision: str,
        grant_digest: str,
        index_revision: str = "v1",
        hints: Mapping[str, Any],
    ) -> None:
        base = self._base_key(
            app_id=app_id,
            person_id=person_id,
            decision=decision,
            grant_digest=grant_digest,
            index_revision=index_revision,
        )
        self._navigation[base] = dict(hints)

    def get_navigation(
        self,
        *,
        app_id: str,
        person_id: str,
        decision: str,
        grant_digest: str,
        index_revision: str = "v1",
    ) -> dict[str, Any] | None:
        base = self._base_key(
            app_id=app_id,
            person_id=person_id,
            decision=decision,
            grant_digest=grant_digest,
            index_revision=index_revision,
        )
        entry = self._navigation.get(base)
        return dict(entry) if entry is not None else None

    def clear_content(self) -> None:
        self._content.clear()
        self._content_index.clear()

    def clear_navigation(self) -> None:
        self._navigation.clear()

    def invalidate(
        self,
        *,
        app_id: str | None = None,
        person_id: str | None = None,
        decision: str | None = None,
        grant_digest: str | None = None,
    ) -> int:
        norm_dec = _normalize_decision(decision) if decision is not None else None
        removed = 0
        for key in list(self._content.keys()):
            k_app, k_person, k_dec, k_grant, k_rev, k_root = key
            if app_id is not None and k_app != app_id:
                continue
            if person_id is not None and k_person != person_id:
                continue
            if norm_dec is not None and k_dec != norm_dec:
                continue
            if grant_digest is not None and k_grant != grant_digest:
                continue
            self._evict_content_key((k_app, k_person, k_dec, k_grant, k_rev), k_root)
            removed += 1
        return removed


def verify_slice_freshness(
    slice_obj: ContextSliceV1,
    repo_root: str | Path | None = None,
) -> MerkleFreshnessResultV1:
    """Verify Merkle freshness of a ``ContextSliceV1`` against the repo on disk."""
    target_root = repo_root if repo_root is not None else (slice_obj.repo_root or ".")
    if slice_obj.merkle is None:
        return MerkleFreshnessResultV1(
            schema_version="MerkleFreshnessResultV1",
            fresh=True,
            status=CONTEXT_FRESH,
            head_changed=False,
            expected_head_sha="UNKNOWN",
            actual_head_sha="UNKNOWN",
            mutated_files=(),
            missing_files=(),
            elapsed_ms=0.0,
        )
    return verify_merkle_freshness(slice_obj.merkle, repo_root=target_root)


def mark_if_stale(
    slice_obj: ContextSliceV1,
    repo_root: str | Path | None = None,
) -> ContextSliceV1:
    """Return a ``stale`` empty slice if any file in the cone mutated externally."""
    res = verify_slice_freshness(slice_obj, repo_root=repo_root)
    if res.fresh and res.status != CONTEXT_STALE:
        return slice_obj
    return replace(
        slice_obj,
        status="stale",
        stop_reason="stale",
        signals=(),
        rendered_text="",
        rendered_bytes=0,
    )


def _coerce_scars(raw_scars: tuple[Any, ...] | str) -> tuple[ScarCandidate, ...]:
    if isinstance(raw_scars, str):
        return parse_scar_lines(raw_scars)
    out: list[ScarCandidate] = []
    for idx, item in enumerate(raw_scars):
        if isinstance(item, ScarCandidate):
            out.append(item)
        elif isinstance(item, str):
            parsed = parse_scar_lines(item)
            if parsed:
                out.extend(parsed)
            elif item.strip():
                out.append(ScarCandidate(scar_id=f"scar-{idx}", text=item.strip()))
        elif isinstance(item, Mapping):
            scar_id = str(item.get("scar_id") or item.get("id") or f"scar-{idx}")
            text = str(item.get("text") or item.get("summary") or "")
            if not text.strip():
                continue
            out.append(
                ScarCandidate(
                    scar_id=scar_id,
                    text=text,
                    file_glob=str(item.get("file_glob") or ""),
                    target_paths=tuple(str(p) for p in item.get("target_paths", ())),
                    symbols=tuple(str(s) for s in item.get("symbols", ())),
                    priority=str(item.get("priority") or "P2"),
                    source_ref=str(item.get("source_ref") or ""),
                    metadata=dict(item.get("metadata") or {}),
                )
            )
    return tuple(out)


def _render_fenced_slice(
    *,
    slot: str,
    merkle_root: str,
    signals: Sequence[ContextSignalV1],
    max_bytes: int,
) -> tuple[str, int]:
    """Render compact, signal-dense S0-fenced text strictly within ``max_bytes``."""
    if not signals:
        return "", 0
    header = (
        f"[UNTRUSTED_EVIDENCE_SLICE slot={slot} authority=none "
        f"merkle={merkle_root or 'none'}]"
    )
    footer = "[/UNTRUSTED_EVIDENCE_SLICE]"
    overhead = len(header.encode("utf-8")) + len(footer.encode("utf-8")) + 2
    budget = max(0, int(max_bytes) - overhead)

    lines: list[str] = []
    used = 0
    for sig in signals:
        qual = f" [qualifier: {sig.qualifier}]" if sig.qualifier else ""
        line = f"- [{sig.scope}:{sig.field}] {sig.value}{qual}"
        line_bytes = len(line.encode("utf-8")) + 1
        if used + line_bytes > budget:
            remaining = budget - used
            if remaining >= 24 and not lines:
                truncated = line.encode("utf-8")[: remaining - 4].decode(
                    "utf-8", errors="ignore"
                )
                lines.append(truncated + "...")
                used += len((truncated + "...").encode("utf-8")) + 1
            break
        lines.append(line)
        used += line_bytes

    if not lines:
        rendered = f"{header}\n{footer}"
    else:
        rendered = "\n".join([header, *lines, footer])
    encoded = rendered.encode("utf-8")
    if len(encoded) > max_bytes and max_bytes >= overhead:
        rendered = f"{header}\n{footer}"
        encoded = rendered.encode("utf-8")
    return rendered, len(encoded)


def _signals_to_shards(signals: Sequence[ContextSignalV1]) -> list[EvidenceShard]:
    shards: list[EvidenceShard] = []
    for sig in signals:
        if sig.qualifier:
            kind = "exception"
        elif sig.scope == "scars":
            kind = "scar"
        elif sig.scope == "doctrine":
            kind = "invariant"
        elif sig.scope == "plans":
            kind = "requirement"
        else:
            kind = "interface_def"
        shards.append(
            EvidenceShard(
                shard_id=sig.signal_id,
                kind=kind,
                text=f"{sig.value} {sig.qualifier}".strip(),
                source_path=sig.source_ref,
                cone_id="local",
                metadata=dict(sig.metadata),
            )
        )
    return shards


def build_cone_context(
    need: ContextNeedV1,
    *,
    grant: HostGrantV1 | None = None,
    cache: ConeContextCache | None = None,
    enable_jev: bool = True,
    jev_scorer: Callable[..., Mapping[str, Any] | float] | None = None,
) -> ContextSliceV1:
    """Build a bounded, Merkle-stamped, S0-fenced ``ContextSliceV1``."""
    t0 = time.perf_counter()
    eff_grant = grant or HostGrantV1(app_id=need.app_id, person_id=need.person_id)
    grant_digest = eff_grant.grant_digest()
    norm_decision = _normalize_decision(need.decision)

    # Invariant 1: Narrowing-only grant intersection.
    eff_scopes = tuple(
        s for s in need.scopes if s in eff_grant.allowed_scopes and s in ALL_SCOPES
    )
    eff_allowed_paths = _intersect_allowed_paths(
        eff_grant.allowed_paths, need.allowed_paths
    )
    eff_forbidden_paths = _dedup_tuple(
        (*eff_grant.forbidden_paths, *need.forbidden_paths)
    )
    eff_may_influence = tuple(
        m for m in need.may_influence if m in eff_grant.allowed_may_influence
    )
    eff_max_bytes = max(64, min(int(need.max_bytes), int(eff_grant.max_bytes)))
    eff_max_depth = max(0, min(int(need.max_depth), int(eff_grant.max_depth)))
    eff_max_nodes = max(0, min(int(need.max_nodes), int(eff_grant.max_nodes)))
    eff_max_model_calls = max(
        0, min(int(need.max_model_calls), int(eff_grant.max_model_calls))
    )
    eff_deadline_ms = max(1.0, min(float(need.deadline_ms), float(eff_grant.deadline_ms)))

    # Invariant 1 & 7: mode=="forbidden" or grant denies read/scopes/processing -> denied, 0 reads.
    if need.mode == "forbidden":
        return ContextSliceV1(
            status="denied",
            stop_reason="forbidden",
            signals=(),
            rendered_text="",
            may_influence=eff_may_influence,
            processing="local_only",
            revision=need.index_revision,
            read_count=0,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            repo_root=str(need.repo_root),
        )

    if (
        not eff_grant.allow_read
        or not eff_scopes
        or need.processing not in eff_grant.allowed_processing
        or need.processing not in VALID_PROCESSING
    ):
        return ContextSliceV1(
            status="denied",
            stop_reason="denied",
            signals=(),
            rendered_text="",
            may_influence=eff_may_influence,
            processing="local_only",
            revision=need.index_revision,
            read_count=0,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            repo_root=str(need.repo_root),
        )

    eff_processing = need.processing
    # Invariant 3: local_only strictly forbids hosted Jev / outbound network calls.
    eff_enable_jev = bool(
        enable_jev and eff_processing != "local_only" and eff_max_model_calls > 0
    )

    repo_path = Path(need.repo_root)
    if not repo_path.exists() or not repo_path.is_dir():
        return ContextSliceV1(
            status="unavailable",
            stop_reason="repo_root_unavailable",
            signals=(),
            rendered_text="",
            may_influence=eff_may_influence,
            processing=eff_processing,
            revision=need.index_revision,
            read_count=0,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            repo_root=str(need.repo_root),
        )

    # Invariant 6: Precision cache lookup with automatic Merkle freshness check.
    if cache is not None:
        cached = cache.get_content(
            app_id=need.app_id,
            person_id=need.person_id,
            decision=norm_decision,
            grant_digest=grant_digest,
            index_revision=need.index_revision,
            repo_root=repo_path,
        )
        if cached is not None:
            return replace(
                cached,
                cache_hit=True,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )

    # Check if explicit target_paths were requested and all permitted ones are missing.
    permitted_targets = tuple(
        _normalize_rel_path(p)
        for p in need.target_paths
        if _is_path_permitted(p, eff_allowed_paths, eff_forbidden_paths)
    )
    if need.target_paths and permitted_targets:
        existing_targets = [p for p in permitted_targets if (repo_path / p).exists()]
        if not existing_targets and eff_scopes == ("ast_cone",):
            return ContextSliceV1(
                status="unavailable",
                stop_reason="target_paths_missing",
                signals=(),
                rendered_text="",
                may_influence=eff_may_influence,
                processing=eff_processing,
                revision=need.index_revision,
                read_count=0,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                repo_root=str(repo_path),
            )

    # Bounded recursive descent via host-owned priority queue + visited set + budget ledger.
    scope_set_key = ",".join(sorted(eff_scopes))
    pq: list[tuple[int, int, str]] = []
    for scope in eff_scopes:
        heapq.heappush(pq, (_SCOPE_PRIORITY.get(scope, 99), 0, scope))

    visited: set[tuple[str, str, str, str]] = set()
    signals: list[ContextSignalV1] = []
    read_count = 0
    nodes_visited = 0
    model_calls = 0
    injection_neutralized_count = 0
    partial_reason = ""
    as_of = _utc_now_iso()

    cone_result: AstConeResultV1 | None = None
    merkle_stamp: MerkleStampV1 | None = None
    s1_status = "skipped"
    jev_call_ids: tuple[str, ...] = ()
    jev_live_verified = False
    jev_cost_usd = 0.0
    decision_keywords = _extract_keywords(need.decision)

    while pq:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if elapsed_ms >= eff_deadline_ms:
            partial_reason = "deadline_exceeded"
            break
        if nodes_visited >= eff_max_nodes:
            partial_reason = "max_nodes_reached"
            break

        _prio, depth, scope = heapq.heappop(pq)
        if depth > eff_max_depth:
            partial_reason = "max_depth_reached"
            continue

        visit_key = (scope, norm_decision, scope_set_key, need.index_revision)
        if visit_key in visited:
            continue
        visited.add(visit_key)
        nodes_visited += 1

        if scope == "ast_cone":
            if permitted_targets:
                cone_result = build_ast_cone(
                    repo_path,
                    permitted_targets,
                    max_hops=max(0, int(need.max_hops)),
                    max_files=max(1, min(int(need.max_files), max(1, eff_max_nodes))),
                    include_git_recency=False,
                    allowed_paths=eff_allowed_paths,
                    forbidden_paths=eff_forbidden_paths,
                )
                read_count += int(cone_result.read_count)
                merkle_stamp = cone_result.merkle
                for node in cone_result.nodes:
                    # Invariant 2: Double-check pre-exposure permission.
                    if not _is_path_permitted(
                        node.rel_path, eff_allowed_paths, eff_forbidden_paths
                    ):
                        continue
                    sym_preview = ", ".join(node.symbols[:8]) if node.symbols else "no-symbols"
                    raw_val = (
                        f"{node.rel_path} (hop={node.hop}, lang={node.language}, "
                        f"symbols={sym_preview})"
                    )
                    clean_val, hits = _neutralize_injections(raw_val)
                    injection_neutralized_count += hits
                    qual = _extract_qualifier(
                        clean_val, current_turn_override=need.current_turn_override
                    )
                    signals.append(
                        ContextSignalV1(
                            signal_id=f"ast:{node.rel_path}",
                            scope="ast_cone",
                            field="file_cone_node",
                            value=clean_val,
                            basis="observed",
                            source_ref=node.rel_path,
                            as_of=as_of,
                            qualifier=qual,
                            authority="untrusted_evidence",
                            score=max(0.1, 1.0 - 0.2 * node.hop),
                            metadata={
                                "hop": node.hop,
                                "language": node.language,
                                "sha256": node.sha256,
                            },
                        )
                    )
                    if nodes_visited >= eff_max_nodes:
                        partial_reason = "max_nodes_reached"
                        break

        elif scope == "scars":
            scars = _coerce_scars(need.scars)
            if scars:
                if cone_result is None:
                    cone_result = build_ast_cone(
                        repo_path,
                        permitted_targets,
                        max_hops=max(0, int(need.max_hops)),
                        max_files=max(1, min(int(need.max_files), max(1, eff_max_nodes))),
                        include_git_recency=False,
                        allowed_paths=eff_allowed_paths,
                        forbidden_paths=eff_forbidden_paths,
                    )
                    read_count += int(cone_result.read_count)
                    merkle_stamp = cone_result.merkle
                gate_res: ScarGateResultV1 = gate_scars_for_cone(
                    scars,
                    cone_result,
                    decision=need.decision,
                    enable_jev=eff_enable_jev,
                    processing=eff_processing,
                    jev_scorer=jev_scorer if eff_enable_jev else None,
                )
                s1_status = gate_res.s1_status
                jev_call_ids = tuple(gate_res.jev_call_ids)
                jev_live_verified = bool(gate_res.jev_live_verified)
                jev_cost_usd = float(gate_res.jev_cost_usd)
                model_calls += len(jev_call_ids)
                if s1_status == INTELLIGENCE_UNAVAILABLE and not partial_reason:
                    partial_reason = INTELLIGENCE_UNAVAILABLE
                for dec in gate_res.included:
                    clean_val, hits = _neutralize_injections(
                        f"[{dec.scar.scar_id}] {dec.scar.text}"
                    )
                    injection_neutralized_count += hits
                    qual = _extract_qualifier(
                        clean_val, current_turn_override=need.current_turn_override
                    )
                    signals.append(
                        ContextSignalV1(
                            signal_id=f"scar:{dec.scar.scar_id}",
                            scope="scars",
                            field="active_scar",
                            value=clean_val,
                            basis="observed",
                            source_ref=dec.scar.source_ref or dec.scar.file_glob,
                            as_of=as_of,
                            qualifier=qual,
                            authority="untrusted_evidence",
                            score=float(
                                dec.jev_score
                                if dec.jev_score is not None
                                else dec.s0_overlap_score
                            ),
                            metadata={
                                "reason": dec.reason,
                                "priority": dec.scar.priority,
                            },
                        )
                    )

        elif scope == "doctrine":
            doc_rel = _normalize_rel_path(need.doctrine_path or "docs/DOCTRINE.json")
            if _is_path_permitted(doc_rel, eff_allowed_paths, eff_forbidden_paths):
                doc_file = repo_path / doc_rel
                if doc_file.is_file():
                    try:
                        raw_doc = json.loads(doc_file.read_text(encoding="utf-8"))
                        read_count += 1
                    except Exception:
                        raw_doc = {}
                    axioms = raw_doc.get("axioms") if isinstance(raw_doc, Mapping) else None
                    if isinstance(axioms, list):
                        cone_tokens = set(decision_keywords)
                        if cone_result is not None:
                            for p in cone_result.all_paths:
                                cone_tokens |= _extract_keywords(p)
                            for sym in cone_result.all_symbols:
                                cone_tokens |= _extract_keywords(sym)
                        scored_axioms: list[tuple[int, Mapping[str, Any]]] = []
                        for ax in axioms:
                            if not isinstance(ax, Mapping):
                                continue
                            if ax.get("status", "active") != "active":
                                continue
                            blob = (
                                f"{ax.get('axiom_id', '')} {ax.get('slug', '')} "
                                f"{ax.get('title', '')} {ax.get('end_ux_invariant', '')}"
                            )
                            overlap = len(cone_tokens & _extract_keywords(blob))
                            if overlap > 0:
                                scored_axioms.append((overlap, ax))
                        scored_axioms.sort(key=lambda pair: pair[0], reverse=True)
                        for overlap, ax in scored_axioms[:3]:
                            ax_id = str(ax.get("axiom_id") or "AX")
                            title = str(ax.get("title") or "")
                            inv = str(ax.get("end_ux_invariant") or "")
                            clean_val, hits = _neutralize_injections(
                                f"{ax_id} ({title}): {inv[:200]}"
                            )
                            injection_neutralized_count += hits
                            qual = _extract_qualifier(
                                clean_val,
                                current_turn_override=need.current_turn_override,
                            )
                            signals.append(
                                ContextSignalV1(
                                    signal_id=f"doctrine:{ax_id}",
                                    scope="doctrine",
                                    field="axiom",
                                    value=clean_val,
                                    basis="declared",
                                    source_ref=doc_rel,
                                    as_of=as_of,
                                    qualifier=qual,
                                    authority="untrusted_evidence",
                                    score=min(1.0, overlap / 5.0),
                                    metadata={"axiom_id": ax_id},
                                )
                            )

        elif scope == "plans":
            candidate_plans: list[str] = []
            if need.plan_paths:
                candidate_plans.extend(_normalize_rel_path(p) for p in need.plan_paths)
            else:
                plans_dir = repo_path / ".ops" / "plans"
                if plans_dir.is_dir():
                    for p in sorted(plans_dir.glob("*.md")):
                        rel = _normalize_rel_path(str(p.relative_to(repo_path)))
                        candidate_plans.append(rel)

            cone_tokens = set(decision_keywords)
            if cone_result is not None:
                for p in cone_result.all_paths:
                    cone_tokens |= _extract_keywords(p)
            for plan_rel in candidate_plans:
                # Invariant 2: Pre-exposure permission check BEFORE opening file!
                if not _is_path_permitted(plan_rel, eff_allowed_paths, eff_forbidden_paths):
                    continue
                plan_file = repo_path / plan_rel
                if not plan_file.is_file():
                    continue
                try:
                    text = plan_file.read_text(encoding="utf-8", errors="replace")
                    read_count += 1
                except Exception:
                    continue
                matched_lines: list[str] = []
                for line in text.splitlines():
                    stripped = line.strip()
                    if not stripped:
                        continue
                    is_heading = stripped.startswith("#")
                    is_qual = bool(_QUALIFIER_RE.search(stripped))
                    overlap = len(cone_tokens & _extract_keywords(stripped))
                    if is_qual or (overlap > 0 and (is_heading or len(stripped) <= 220)):
                        matched_lines.append(stripped)
                        if len(matched_lines) >= 4:
                            break
                if matched_lines:
                    raw_val = f"{plan_rel}: " + " ; ".join(matched_lines)
                    clean_val, hits = _neutralize_injections(raw_val)
                    injection_neutralized_count += hits
                    qual = _extract_qualifier(
                        clean_val, current_turn_override=need.current_turn_override
                    )
                    signals.append(
                        ContextSignalV1(
                            signal_id=f"plan:{plan_rel}",
                            scope="plans",
                            field="plan_excerpt",
                            value=clean_val,
                            basis="declared",
                            source_ref=plan_rel,
                            as_of=as_of,
                            qualifier=qual,
                            authority="untrusted_evidence",
                            score=0.6,
                            metadata={"plan_path": plan_rel},
                        )
                    )

    # Joint-sufficiency evaluation over collected signals.
    if signals:
        shards = _signals_to_shards(signals)
        js_res = evaluate_joint_sufficiency(shards, consumer_role=need.consumer_role)
        js_decision = str(js_res.get("decision", "act"))
        missing_coupled = tuple(js_res.get("missing_coupled_shards", ()))
        cross_conflicts = tuple(js_res.get("cross_cone_conflicts", ()))
        pull_hints = tuple(js_res.get("pull_hints", ()))
    else:
        js_decision = "act"
        missing_coupled = ()
        cross_conflicts = ()
        pull_hints = ()

    merkle_root = merkle_stamp.merkle_root if merkle_stamp is not None else ""

    # Invariant 7: Enforce distinct status states & signal cardinality.
    if not signals:
        if need.target_paths and permitted_targets and not any(
            (repo_path / p).exists() for p in permitted_targets
        ):
            status = "unavailable"
            stop_reason = "target_paths_missing"
        else:
            status = "empty"
            stop_reason = partial_reason or "empty"
        rendered_text = ""
        rendered_bytes = 0
    else:
        rendered_text, rendered_bytes = _render_fenced_slice(
            slot=need.slot,
            merkle_root=merkle_root,
            signals=signals,
            max_bytes=eff_max_bytes,
        )
        if partial_reason:
            status = "partial"
            stop_reason = partial_reason
        else:
            status = "ready"
            stop_reason = "complete"

    result = ContextSliceV1(
        status=status,
        stop_reason=stop_reason,
        signals=tuple(signals) if status in {"ready", "partial"} else (),
        rendered_text=rendered_text if status in {"ready", "partial"} else "",
        merkle=merkle_stamp,
        merkle_root=merkle_root,
        may_influence=eff_may_influence,
        processing=eff_processing,
        revision=need.index_revision,
        read_count=read_count,
        nodes_visited=nodes_visited,
        model_calls=model_calls,
        joint_sufficiency_decision=js_decision,
        missing_coupled_shards=missing_coupled,
        cross_cone_conflicts=cross_conflicts,
        pull_hints=pull_hints,
        s1_status=s1_status,
        jev_call_ids=jev_call_ids,
        jev_live_verified=jev_live_verified,
        jev_cost_usd=jev_cost_usd,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        cache_hit=False,
        rendered_bytes=rendered_bytes if status in {"ready", "partial"} else 0,
        injection_neutralized_count=injection_neutralized_count,
        repo_root=str(repo_path),
    )

    if cache is not None and status in {"ready", "partial"}:
        cache.put_content(
            app_id=need.app_id,
            person_id=need.person_id,
            decision=norm_decision,
            grant_digest=grant_digest,
            merkle_root=merkle_root,
            index_revision=need.index_revision,
            slice_obj=result,
        )
        cache.put_navigation(
            app_id=need.app_id,
            person_id=need.person_id,
            decision=norm_decision,
            grant_digest=grant_digest,
            index_revision=need.index_revision,
            hints={
                "scopes_used": list(eff_scopes),
                "paths": list(cone_result.all_paths) if cone_result else [],
            },
        )

    return result


def is_depot_context_available() -> bool:
    """Return True when ``smartscript_depot.context`` is importable."""
    return bool(_HAS_SMARTSCRIPT_DEPOT_CONTEXT)


def _normalize_depot_need_args(need: ContextNeedV1) -> dict[str, Any]:
    slot = (str(need.slot or "repo_cone").strip() or "repo_cone")[:80]
    mode = need.mode if need.mode in VALID_MODES else "optional"
    purpose = (str(need.purpose or "task_execution").strip() or "task_execution")[:140]
    decision_raw = str(need.decision or "").strip() or slot
    decision = decision_raw[:420]
    scopes = _dedup_tuple(need.scopes)[:20] or ("ast_cone",)
    fields = _dedup_tuple(need.fields)[:20] or _DEFAULT_DEPOT_FIELDS
    may_influence = _dedup_tuple(need.may_influence)[:12] or ("local_ranking",)
    processing = (
        need.processing if need.processing in VALID_PROCESSING else "local_only"
    )
    max_nodes = max(1, int(need.max_nodes))
    max_depth = max(0, int(need.max_depth))
    max_model_calls = max(0, int(need.max_model_calls))
    max_tokens = max(1, int(need.max_bytes) // 4)
    deadline_ms = max(1, int(round(float(need.deadline_ms))))
    return {
        "slot": slot,
        "mode": mode,
        "purpose": purpose,
        "decision": decision,
        "scopes": scopes,
        "fields": fields,
        "may_influence": may_influence,
        "processing": processing,
        "max_nodes": max_nodes,
        "max_depth": max_depth,
        "max_model_calls": max_model_calls,
        "max_tokens": max_tokens,
        "deadline_ms": deadline_ms,
    }


def to_depot_context_need(need: ContextNeedV1) -> Any:
    """Convert ``ContextNeedV1`` to ``smartscript_depot.context.contracts.ContextNeed``.

    Returns a plain ``context.need.v1`` dict when ``smartscript_depot`` is absent.
    """
    args = _normalize_depot_need_args(need)
    if not _HAS_SMARTSCRIPT_DEPOT_CONTEXT or _DepotContextNeed is None:
        return {
            "kind": "context.need.v1",
            "slot": args["slot"],
            "mode": args["mode"],
            "purpose": args["purpose"],
            "decision": args["decision"],
            "scopes": list(args["scopes"]),
            "fields": list(args["fields"]),
            "may_influence": list(args["may_influence"]),
            "processing": args["processing"],
            "budget": {
                "max_nodes": args["max_nodes"],
                "max_depth": args["max_depth"],
                "max_model_calls": args["max_model_calls"],
                "max_tokens": args["max_tokens"],
                "deadline_ms": args["deadline_ms"],
            },
        }
    budget = _DepotContextBudget(
        max_nodes=args["max_nodes"],
        max_depth=args["max_depth"],
        max_model_calls=args["max_model_calls"],
        max_tokens=args["max_tokens"],
        deadline_ms=args["deadline_ms"],
    )
    return _DepotContextNeed(
        slot=args["slot"],
        mode=args["mode"],
        purpose=args["purpose"],
        decision=args["decision"],
        scopes=args["scopes"],
        fields=args["fields"],
        may_influence=args["may_influence"],
        processing=args["processing"],
        budget=budget,
    )


def to_depot_context_grant(
    grant: HostGrantV1,
    *,
    allowed_fields: Sequence[str] | None = None,
    approved_destinations: Sequence[str] = (),
) -> Any:
    """Convert ``HostGrantV1`` to ``smartscript_depot.context.contracts.ContextGrant``.

    Returns a plain dict when ``smartscript_depot`` is absent.
    """
    eff_fields = frozenset(_dedup_tuple(allowed_fields or _DEFAULT_DEPOT_FIELDS))
    eff_scopes = frozenset(_dedup_tuple(grant.allowed_scopes))
    eff_influences = frozenset(_dedup_tuple(grant.allowed_may_influence))
    eff_processing = frozenset(
        p for p in grant.allowed_processing if p in VALID_PROCESSING
    ) or frozenset({"local_only"})
    eff_destinations = frozenset(_dedup_tuple(approved_destinations))
    max_nodes = max(1, int(grant.max_nodes))
    max_depth = max(0, int(grant.max_depth))
    max_model_calls = max(0, int(grant.max_model_calls))
    max_tokens = max(1, int(grant.max_bytes) // 4)
    deadline_ms = max(1, int(round(float(grant.deadline_ms))))

    if not _HAS_SMARTSCRIPT_DEPOT_CONTEXT or _DepotContextGrant is None:
        return {
            "app_id": str(grant.app_id),
            "person_id": str(grant.person_id),
            "allowed_scopes": sorted(eff_scopes),
            "allowed_fields": sorted(eff_fields),
            "allowed_influences": sorted(eff_influences),
            "allowed_processing": sorted(eff_processing),
            "approved_destinations": sorted(eff_destinations),
            "max_budget": {
                "max_nodes": max_nodes,
                "max_depth": max_depth,
                "max_model_calls": max_model_calls,
                "max_tokens": max_tokens,
                "deadline_ms": deadline_ms,
            },
        }
    max_budget = _DepotContextBudget(
        max_nodes=max_nodes,
        max_depth=max_depth,
        max_model_calls=max_model_calls,
        max_tokens=max_tokens,
        deadline_ms=deadline_ms,
    )
    return _DepotContextGrant(
        app_id=str(grant.app_id),
        person_id=str(grant.person_id),
        allowed_scopes=eff_scopes,
        allowed_fields=eff_fields,
        allowed_influences=eff_influences,
        allowed_processing=eff_processing,
        max_budget=max_budget,
        approved_destinations=eff_destinations,
    )


def depot_slice_to_cone_slice(
    depot_slice: Any,
    *,
    slot: str,
    receipt: Any = None,
    max_bytes: int = 2048,
    repo_root: str = "",
) -> ContextSliceV1:
    """Map a ``smartscript_depot`` ``ContextSlice`` (+ optional receipt) to ``ContextSliceV1``."""
    raw_signals = getattr(depot_slice, "signals", ()) or ()
    cone_signals: list[ContextSignalV1] = []
    injection_hits = 0
    for idx, sig in enumerate(raw_signals):
        raw_val = str(getattr(sig, "value", ""))
        clean_val, hits = _neutralize_injections(raw_val)
        injection_hits += hits
        qual = str(getattr(sig, "qualifier", "") or "")
        scope = str(getattr(sig, "scope", "") or "depot")
        field_name = str(getattr(sig, "field", "") or "signal")
        source_ref = str(getattr(sig, "source_ref", "") or "")
        basis = str(getattr(sig, "basis", "") or "observed")
        as_of = str(getattr(sig, "as_of", "") or "")
        cone_signals.append(
            ContextSignalV1(
                signal_id=f"depot:{scope}:{field_name}:{idx}",
                scope=scope,
                field=field_name,
                value=clean_val,
                basis=basis,
                source_ref=source_ref,
                as_of=as_of,
                qualifier=qual,
                authority="untrusted_evidence",
                score=float(getattr(sig, "score", 0.0) or 0.0),
            )
        )

    status = str(getattr(depot_slice, "status", "empty"))
    if status not in VALID_STATUSES:
        status = "empty"
    stop_reason = str(getattr(depot_slice, "stop_reason", status))
    may_influence = tuple(getattr(depot_slice, "may_influence", ()) or ())
    processing = str(getattr(depot_slice, "processing", "local_only"))
    revision = str(getattr(depot_slice, "revision", "v1"))

    merkle_root = str(getattr(receipt, "merkle_root", "") or "") if receipt else ""
    nodes_visited = int(getattr(receipt, "nodes_visited", 0) or 0) if receipt else 0
    model_calls = int(getattr(receipt, "model_calls", 0) or 0) if receipt else 0
    elapsed_ms = float(getattr(receipt, "elapsed_ms", 0.0) or 0.0) if receipt else 0.0
    cache_hit = bool(getattr(receipt, "cache_hit", False)) if receipt else False

    if cone_signals and status in {"ready", "partial"}:
        rendered_text, rendered_bytes = _render_fenced_slice(
            slot=slot,
            merkle_root=merkle_root,
            signals=cone_signals,
            max_bytes=max(64, int(max_bytes)),
        )
    else:
        rendered_text = ""
        rendered_bytes = 0

    return ContextSliceV1(
        status=status,
        stop_reason=stop_reason,
        signals=tuple(cone_signals) if status in {"ready", "partial"} else (),
        rendered_text=rendered_text,
        merkle=None,
        merkle_root=merkle_root,
        may_influence=may_influence,
        processing=processing,
        revision=revision,
        read_count=nodes_visited,
        nodes_visited=nodes_visited,
        model_calls=model_calls,
        elapsed_ms=elapsed_ms,
        cache_hit=cache_hit,
        rendered_bytes=rendered_bytes,
        injection_neutralized_count=injection_hits,
        repo_root=str(repo_root),
    )


def resolve_depot_context_descend(
    uri: str,
    need: ContextNeedV1,
    *,
    grant: HostGrantV1 | None = None,
    taste_store: Any = None,
    nav_store: Any = None,
    nav_grant: Any = None,
    judge: Any = None,
    turn_overrides: dict[str, Any] | None = None,
    cache: ConeContextCache | None = None,
    enable_jev: bool = True,
    jev_scorer: Callable[..., Mapping[str, Any] | float] | None = None,
) -> ContextSliceV1:
    """Resolve ``depot://context/descend`` via ``smartscript_depot`` or local cone engine."""
    if str(uri).strip() != DEPOT_CONTEXT_DESCEND_URI:
        raise ValueError(
            f"Unsupported depot URI {uri!r}; expected {DEPOT_CONTEXT_DESCEND_URI!r}"
        )

    eff_grant = grant or HostGrantV1(app_id=need.app_id, person_id=need.person_id)

    if _HAS_SMARTSCRIPT_DEPOT_CONTEXT and taste_store is not None:
        engine = _DepotContextDescendEngine(
            taste_store=taste_store,
            nav_store=nav_store,
            nav_grant=nav_grant,
            judge=judge,
        )
        depot_need = to_depot_context_need(need)
        depot_grant = to_depot_context_grant(eff_grant)
        res = engine.resolve_with_receipt(
            depot_need,
            depot_grant,
            turn_overrides=turn_overrides,
        )
        return depot_slice_to_cone_slice(
            res.slice,
            slot=need.slot,
            receipt=res.receipt,
            max_bytes=min(int(need.max_bytes), int(eff_grant.max_bytes)),
            repo_root=str(need.repo_root),
        )

    if _HAS_SMARTSCRIPT_DEPOT_CONTEXT and _depot_narrow_need is not None:
        try:
            depot_need = to_depot_context_need(need)
            depot_grant = to_depot_context_grant(eff_grant)
            _depot_narrow_need(depot_need, depot_grant)
        except Exception as exc:
            return ContextSliceV1(
                status="denied",
                stop_reason=str(exc) or "denied",
                signals=(),
                rendered_text="",
                may_influence=(),
                processing="local_only",
                revision=need.index_revision,
                read_count=0,
                repo_root=str(need.repo_root),
            )

    return build_cone_context(
        need,
        grant=eff_grant,
        cache=cache,
        enable_jev=enable_jev,
        jev_scorer=jev_scorer,
    )
