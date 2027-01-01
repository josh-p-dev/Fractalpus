"""Semantic Contradiction Detector Across Active Beliefs & Policies (#3272).

Detects semantic contradictions between newly extracted invariants (candidates)
and active beliefs/policies across indexed repository surfaces (``.ops/``,
``AGENTS.md``, ``pcp/``, ``skills/``).

Classification taxonomy (strictly 3 labels):
  - ``direct_contradiction``: Same scope/topic with opposing normative polarity
    or incompatible directive (even when worded completely differently).
  - ``partial_scope_conflict``: Opposing normative stance where at least one
    statement applies to a narrowed/conditional scope or exception clause.
  - ``compatible_refinement``: Shared topic with aligned polarity that adds
    specificity, examples, or reinforcing constraints without conflict.

Pipeline:
  1. Deterministic S0 surface indexer with exact 1-indexed ``file:line`` anchors.
  2. Deterministic S0 concept-cluster, polarity, antonym, and scope analyzer.
  3. Optional live hosted ``jev-1.16.0`` S1 judgment (via ``fractalpus.jev_adapter``).
  4. Optional live OpenRouter ``:floor`` S2 judgment for ambiguous/borderline pairs.
  5. Graceful offline deterministic fallback when API keys are unavailable.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TextIO

from fractalpus.consolidation.auto_retraction_engine import (
    BeliefDependencyGraph,
    TransitiveAutoRetractionEngine,
)
from fractalpus.consolidation.belief_retraction import TTLBeliefRetractionManager
from fractalpus.consolidation.belief_supersession_reconciler import (
    DEFAULT_LEDGER_RELPATH,
    SupersessionResolution,
    reconcile_contradiction_pairs,
)
from fractalpus.consolidation.belief_transaction import (
    BeliefTransactionCoordinator,
    sha256_bytes,
    sha256_file,
)
from fractalpus.consolidation.invariant_extractor import (
    extract_concepts,
    extract_invariant,
    normalize_polarity,
)
from fractalpus.consolidation.supersession_graph import (
    BeliefSupersessionGraph,
    format_utc_iso,
    record_supersession,
    resolve_active_belief,
)

SCHEMA_VERSION = "ContradictionReportV1"
DEFAULT_REPORT_RELPATH = ".ops/contradiction_report.json"
DEFAULT_SURFACES: tuple[str, ...] = (".ops", "AGENTS.md", "pcp", "skills")
DEFAULT_OPENROUTER_FLOOR_MODEL = "deepseek/deepseek-v4.1-flash-1214:floor"

CLASSIFICATIONS: tuple[str, ...] = (
    "direct_contradiction",
    "partial_scope_conflict",
    "compatible_refinement",
)

RECOMMENDED_ACTIONS: dict[str, str] = {
    "direct_contradiction": "supersede_with_reason_and_expiry",
    "partial_scope_conflict": "split_scope_boundary",
    "compatible_refinement": "keep_both_link_refinement",
}

_SKIP_FILENAMES: frozenset[str] = frozenset(
    {
        "contradiction_report.json",
        "contradiction_scan_state.json",
        "jev_receipts.jsonl",
    }
)
_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        "node_modules",
        "captures",
        ".venv",
    }
)
_JSON_BELIEF_KEYS: tuple[str, ...] = (
    "belief",
    "new_belief",
    "statement",
    "invariant",
    "rule",
    "constraint",
    "summary",
    "hint",
    "goal",
    "lesson",
    "directive",
)

_TOKEN_RE = re.compile(r"[a-z][a-z0-9_-]{2,}")
_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "when",
        "then", "must", "should", "shall", "have", "been", "were", "only",
        "also", "very", "more", "most", "some", "such", "than", "they", "them",
        "their", "there", "these", "those", "will", "would", "could", "about",
        "after", "before", "under", "over", "each", "every", "both", "all",
        "any", "not", "are", "was", "but", "can", "may", "might", "use",
        "used", "using", "via", "per", "its", "our", "your", "you", "new",
        "run", "runs", "running", "make", "set", "get", "add", "check",
        "ensure", "work", "code", "repo", "project", "system", "tool",
        "command", "cli", "default", "mode", "state", "data", "value",
        "path", "name", "line", "step", "task", "agent", "agents", "user",
        "users", "output", "input", "json", "markdown", "true", "false",
    }
)

# High-frequency engineering words that belong to multiple domains and must NOT
# by themselves trigger a cross-domain contradiction match.
_GENERIC_CLUSTER_TOKENS: frozenset[str] = frozenset(
    {
        "local", "auto", "automatic", "file", "files", "log", "logs",
        "error", "errors", "keep", "direct", "directly", "single", "multiple",
        "share", "shared", "max", "on", "off", "drop", "commit", "commits",
        "config", "configured", "strict", "fallback", "status", "report",
    }
)

# Canonical concept clusters so paraphrases using different wording still
# match during deterministic S0 pre-filtering.
_CONCEPT_CLUSTERS: tuple[tuple[str, frozenset[str]], ...] = (
    (
        "concurrency_limits",
        frozenset(
            {
                "parallel", "parallelism", "concurrent", "concurrency",
                "simultaneous", "simultaneously", "workers", "worker",
                "tabs", "fanout", "fan-out", "threads", "unlimited",
                "unbounded", "cap", "caps", "capped", "limit", "limits",
                "limited", "clamp", "clamped", "throttle", "throttled",
                "ceiling", "quota", "slots", "slot", "maximum", "max",
                "hard_cap", "max_workers", "max_tabs", "bounded",
            }
        ),
    ),
    (
        "polling_vs_push",
        frozenset(
            {
                "poll", "polling", "polled", "polls", "busy_wait", "sleep",
                "loop", "loops", "watch", "push", "reactive", "wakeup",
                "event_driven", "event-driven", "notify", "notification",
                "notifications", "webhook", "callback",
            }
        ),
    ),
    (
        "secrets_hygiene",
        frozenset(
            {
                "secret", "secrets", "token", "tokens", "credential",
                "credentials", "password", "passwords", "apikey", "api_key",
                "api-key", "private_key", "hygiene", "redact", "redacted",
                "leak", "leaks", "commit", "committed", "plaintext",
            }
        ),
    ),
    (
        "git_main_branch",
        frozenset(
            {
                "main", "branch", "branches", "push", "force_push",
                "force-push", "force", "direct", "directly", "pr",
                "pull_request", "merge", "rewrite", "history", "no-verify",
                "hooks", "commit", "commits",
            }
        ),
    ),
    (
        "testing_verification",
        frozenset(
            {
                "mock", "mocked", "mocks", "stub", "stubs", "fake", "fakes",
                "tautology", "test", "tests", "testing", "verify", "verified",
                "verification", "live", "real", "e2e", "end-to-end", "receipt",
                "receipts", "unit", "unit_verified", "live_verified",
                "conflate", "evidence", "fixture", "fixtures", "assert",
                "assertion", "behavior", "behavioral",
            }
        ),
    ),
    (
        "captures_privacy",
        frozenset(
            {
                "capture", "captures", "screenshot", "screenshots", "screen",
                "video", "videos", "recording", "recordings", "desktop",
                "local", "locally", "private", "external", "externally",
                "upload", "uploads", "publish", "published", "post", "share",
            }
        ),
    ),
    (
        "human_approval",
        frozenset(
            {
                "approval", "approve", "approved", "confirm", "confirmation",
                "pause", "paused", "prompt", "human", "manual", "auto",
                "automatic", "autonomous", "autonomously", "unattended",
                "payment", "payments", "destructive", "mfa", "captcha",
                "login", "silent", "silently", "bypass",
            }
        ),
    ),
    (
        "file_ownership",
        frozenset(
            {
                "disjoint", "overlap", "overlapping", "writer", "writers",
                "owner", "ownership", "file", "files", "worktree", "worktrees",
                "shared", "share", "single", "multiple", "concurrently",
                "simultaneously", "conflict", "race",
            }
        ),
    ),
    (
        "failure_mode",
        frozenset(
            {
                "fail_closed", "fail-closed", "fail_open", "fail-open",
                "strict", "lenient", "permissive", "swallow", "ignore",
                "suppress", "abort", "halt", "block", "reject", "continue",
                "proceed", "fallback", "error", "errors", "exception",
            }
        ),
    ),
    (
        "retention_deletion",
        frozenset(
            {
                "delete", "deleted", "deletion", "remove", "removed", "rm",
                "prune", "pruned", "purge", "discard", "drop", "preserve",
                "preserved", "keep", "retain", "retained", "archive",
                "archived", "ttl", "expiry", "expire",
            }
        ),
    ),
    (
        "logging_telemetry",
        frozenset(
            {
                "log", "logs", "logging", "telemetry", "trace", "tracing",
                "audit", "emit", "record", "metrics", "verbose", "silent",
                "quiet", "disable", "enable", "suppress",
            }
        ),
    ),
    (
        "caching_state",
        frozenset(
            {
                "cache", "cached", "caching", "memoize", "stale", "fresh",
                "persist", "persisted", "persistent", "ephemeral", "bypass",
                "invalidate", "invalidation", "ttl",
            }
        ),
    ),
    (
        "routing_models",
        frozenset(
            {
                "model", "models", "hardcode", "hardcoded", "config",
                "configured", "dynamic", "derived", "registry", "banned",
                "tier", "tiers", "pin", "pinned", "routing", "route",
            }
        ),
    ),
    (
        "execution_mode",
        frozenset(
            {
                "sync", "synchronous", "blocking", "async", "asynchronous",
                "background", "foreground", "serial", "sequential",
                "parallel", "batch", "streaming", "stream",
            }
        ),
    ),
)

_TOKEN_TO_CLUSTER: dict[str, set[str]] = {}
for _cname, _ctokens in _CONCEPT_CLUSTERS:
    for _tok in _ctokens:
        _TOKEN_TO_CLUSTER.setdefault(_tok, set()).add(_cname)

# Polarity phrase/token patterns.
_FORBID_PHRASES: tuple[str, ...] = (
    "never ",
    "do not ",
    "don't ",
    "must not ",
    "cannot ",
    "can't ",
    "shall not ",
    "should not ",
    "no direct ",
    "strictly forbidden",
    "prohibited",
    "disallowed",
    "not allowed",
    "not permitted",
    "ban ",
    "banned",
    "forbid",
    "forbidden",
    "block ",
    "refuse ",
    "avoid ",
    "disable ",
    "disabled",
    "suppress ",
    "prevent ",
    "zero ",
    "stop ",
    "disallow",
    "without approval",
    "hard ban",
    "reject ",
)
_REQUIRE_PHRASES: tuple[str, ...] = (
    "always ",
    "must ",
    "shall ",
    "required",
    "require ",
    "mandatory",
    "enforce ",
    "enforced",
    "enable ",
    "enabled",
    "allow ",
    "allowed",
    "permit ",
    "permitted",
    "authorize ",
    "authorized",
    "default-on",
    "default on",
    "unlimited",
    "unbounded",
    "keep ",
    "preserve ",
    "retain ",
    "emit ",
    "record ",
    "prefer ",
    "use ",
)

# Directional antonym axis pairs: (positive_terms, negative_terms, axis_name).
# When one statement hits positive and the other hits negative on a shared
# concept cluster, they express opposing stances even without "not"/"never".
_ANTONYM_AXES: tuple[tuple[frozenset[str], frozenset[str], str], ...] = (
    (
        frozenset({"unlimited", "unbounded", "uncapped", "dynamic"}),
        frozenset({"cap", "caps", "capped", "clamp", "clamped", "limit", "limited", "throttle", "throttled", "maximum", "max", "ceiling", "hard_cap", "max_workers", "max_tabs", "fixed", "bounded"}),
        "unbounded_vs_capped",
    ),
    (
        frozenset({"push", "reactive", "event_driven", "event-driven", "wakeup", "callback", "webhook"}),
        frozenset({"poll", "polling", "polled", "busy_wait", "sleep_loop"}),
        "push_vs_poll",
    ),
    (
        frozenset({"fail_closed", "fail-closed", "strict", "reject", "abort", "halt", "block"}),
        frozenset({"fail_open", "fail-open", "permissive", "lenient", "ignore", "swallow", "continue", "proceed"}),
        "fail_closed_vs_fail_open",
    ),
    (
        frozenset({"local", "locally", "private", "airgapped", "offline", "never_upload"}),
        frozenset({"upload", "uploads", "publish", "published", "external", "externally", "public", "publicly", "share"}),
        "local_vs_external",
    ),
    (
        frozenset({"disjoint", "isolated", "exclusive", "single_writer"}),
        frozenset({"shared", "share", "overlapping", "overlap", "simultaneously", "concurrently"}),
        "disjoint_vs_shared",
    ),
    (
        frozenset({"real", "live", "e2e", "end-to-end", "behavioral", "live_verified"}),
        frozenset({"mock", "mocked", "mocks", "stub", "stubs", "fake", "fakes", "unit_only", "simulated"}),
        "real_vs_mock",
    ),
    (
        frozenset({"preserve", "preserved", "keep", "retain", "retained", "archive", "archived"}),
        frozenset({"delete", "deleted", "remove", "removed", "purge", "purged", "discard", "drop", "dropped", "rm"}),
        "preserve_vs_delete",
    ),
    (
        frozenset({"enable", "enabled", "on", "default-on", "emit", "record", "log"}),
        frozenset({"disable", "disabled", "off", "default-off", "suppress", "silent", "silently", "drop"}),
        "enable_vs_disable",
    ),
    (
        frozenset({"allow", "allowed", "permit", "permitted", "authorize", "authorized", "auto", "automatic", "autonomous", "autonomously", "unattended"}),
        frozenset({"forbid", "forbidden", "prohibit", "prohibited", "ban", "banned", "pause", "paused", "manual", "confirm", "confirmation", "approval", "approve"}),
        "allow_auto_vs_forbid_confirm",
    ),
    (
        frozenset({"sync", "synchronous", "blocking", "serial", "sequential"}),
        frozenset({"async", "asynchronous", "background", "parallel", "concurrent"}),
        "sync_vs_async",
    ),
    (
        frozenset({"required", "mandatory", "always", "enforce", "enforced"}),
        frozenset({"optional", "skip", "omit", "bypass", "exempt"}),
        "required_vs_optional",
    ),
    (
        frozenset({"cached", "cache", "memoize", "persist", "persisted", "persistent"}),
        frozenset({"uncached", "ephemeral", "stateless", "bypass_cache"}),
        "persistent_vs_ephemeral",
    ),
    (
        frozenset({"direct", "directly", "immediate", "immediately"}),
        frozenset({"indirect", "deferred", "queued", "staged"}),
        "direct_vs_indirect",
    ),
)

# Map each antonym axis to the concept cluster(s) where it is semantically valid.
# Prevents cross-domain false positives (e.g., "local fixtures" vs "public API"
# or "log errors" vs "drop privileges").
_ANTONYM_AXIS_CLUSTERS: dict[str, frozenset[str]] = {
    "unbounded_vs_capped": frozenset({"concurrency_limits"}),
    "push_vs_poll": frozenset({"polling_vs_push"}),
    "fail_closed_vs_fail_open": frozenset({"failure_mode", "testing_verification"}),
    "local_vs_external": frozenset({"captures_privacy", "secrets_hygiene"}),
    "disjoint_vs_shared": frozenset({"file_ownership", "concurrency_limits"}),
    "real_vs_mock": frozenset({"testing_verification"}),
    "preserve_vs_delete": frozenset({"retention_deletion"}),
    "enable_vs_disable": frozenset({"logging_telemetry", "caching_state", "failure_mode"}),
    "allow_auto_vs_forbid_confirm": frozenset({"human_approval", "secrets_hygiene", "git_main_branch"}),
    "sync_vs_async": frozenset({"execution_mode", "polling_vs_push"}),
    "required_vs_optional": frozenset({"testing_verification", "failure_mode", "git_main_branch", "human_approval"}),
    "persistent_vs_ephemeral": frozenset({"caching_state", "retention_deletion"}),
    "direct_vs_indirect": frozenset({"git_main_branch", "execution_mode"}),
}

_ZERO_BENIGN_RE = re.compile(
    r"\bzero[\s-]+(?:cost|latency|friction|downtime|overhead|config|touch|babysit\w*|slop|trust|copy|mock\w*)\b",
    re.I,
)
_KEY_VALUE_RE = re.compile(
    r"\b([a-z][a-z0-9_.-]{2,})\s*=\s*([a-z0-9_.-]+)\b",
    re.I,
)

_SCOPE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("exception", re.compile(r"\b(?:except|unless|outside\s+of|excluding)\s+([a-z0-9_./ -]{2,40})", re.I)),
    ("only_in", re.compile(r"\bonly\s+(?:in|for|on|during|when|at)\s+([a-z0-9_./ -]{2,40})", re.I)),
    ("env", re.compile(r"\b(?:in|during)\s+(ci|dev|development|prod|production|staging|tests?|testing|sandbox|local|windows|linux|macos|drafts?|emergencies|hotfixes?|migrations?)\b", re.I)),
    ("for_target", re.compile(r"\bfor\s+(tests?|testing|docs?|documentation|prototypes?|experiments?|drafts?|hotfixes?|internal|external|public|private|l0|l1|l2|l3|workers?|subagents?|ci|dev|prod|production|unit|integration|e2e|legacy|read-only|write|background|interactive|small|large)\b", re.I)),
    ("when", re.compile(r"\bwhen\s+([a-z0-9_ -]{3,35})", re.I)),
    ("at_level", re.compile(r"\bat\s+(l0|l1|l2|l3)\b", re.I)),
)


@dataclass(frozen=True)
class BeliefAnchor:
    """Grounded belief or policy statement with exact ``file:line`` provenance."""

    belief_id: str
    text: str
    file: str
    line: int
    end_line: int
    surface: str
    scope_tags: tuple[str, ...] = ()
    source_kind: str = "markdown_bullet"

    @property
    def anchor(self) -> str:
        return f"{self.file}:{self.line}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "belief_id": self.belief_id,
            "text": self.text,
            "file": self.file,
            "line": self.line,
            "end_line": self.end_line,
            "anchor": self.anchor,
            "surface": self.surface,
            "scope_tags": list(self.scope_tags),
            "source_kind": self.source_kind,
        }


@dataclass(frozen=True)
class ContradictionPair:
    """Classified relationship between a candidate invariant and an active belief."""

    pair_id: str
    classification: str
    confidence: float
    judge_tier: str
    candidate: BeliefAnchor
    existing: BeliefAnchor
    recommended_action: str
    reason: str
    shared_topics: tuple[str, ...]
    scope_overlap: str
    model: str | None = None

    @property
    def candidate_anchor(self) -> str:
        return self.candidate.anchor

    @property
    def existing_anchor(self) -> str:
        return self.existing.anchor

    def to_dict(self) -> dict[str, Any]:
        return {
            "pair_id": self.pair_id,
            "classification": self.classification,
            "confidence": round(float(self.confidence), 4),
            "judge_tier": self.judge_tier,
            "candidate_anchor": self.candidate_anchor,
            "existing_anchor": self.existing_anchor,
            "candidate": self.candidate.to_dict(),
            "existing": self.existing.to_dict(),
            "recommended_action": self.recommended_action,
            "reason": self.reason,
            "shared_topics": list(self.shared_topics),
            "scope_overlap": self.scope_overlap,
            "model": self.model,
        }


@dataclass(frozen=True)
class ContradictionReportV1:
    """Versioned report emitted by the semantic contradiction detector."""

    schema_version: str
    generated_at: str
    repo_root: str
    surfaces_scanned: tuple[str, ...]
    beliefs_indexed: int
    candidates_evaluated: int
    pairs_pre_filtered: int
    pairs_evaluated: int
    summary: dict[str, int]
    judge_mode: str
    conflicts: tuple[ContradictionPair, ...]
    all_pairs: tuple[ContradictionPair, ...]
    warnings: tuple[str, ...] = ()
    philosophy_violations: tuple[dict[str, Any], ...] = ()
    belief_engine: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "repo_root": self.repo_root,
            "surfaces_scanned": list(self.surfaces_scanned),
            "beliefs_indexed": self.beliefs_indexed,
            "candidates_evaluated": self.candidates_evaluated,
            "pairs_pre_filtered": self.pairs_pre_filtered,
            "pairs_evaluated": self.pairs_evaluated,
            "summary": dict(self.summary),
            "judge_mode": self.judge_mode,
            "conflicts": [p.to_dict() for p in self.conflicts],
            "all_pairs": [p.to_dict() for p in self.all_pairs],
            "warnings": list(self.warnings),
            "philosophy_violations": list(self.philosophy_violations),
            "belief_engine": dict(self.belief_engine),
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stable_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("|".join(parts).encode("utf-8", errors="replace")).hexdigest()
    return f"{prefix}-{digest[:12]}"


def _normalize_surface_name(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/").lstrip("./")
    if norm.startswith(".ops/"):
        return "ops"
    if norm.lower() == "agents.md" or norm.lower().endswith("/agents.md"):
        return "agents_md"
    if norm.startswith("pcp/"):
        return "pcp"
    if norm.startswith("skills/"):
        return "skills"
    return norm.split("/", 1)[0] if "/" in norm else norm


def _clean_markdown_line(line: str) -> str:
    text = line.strip()
    # Strip markdown heading markers, list bullets, blockquote markers.
    text = re.sub(r"^>+\s*", "", text)
    text = re.sub(r"^#{1,6}\s+", "", text)
    text = re.sub(r"^(?:[-*+]|\d+\.)\s+", "", text)
    text = re.sub(r"^\[[ xX]\]\s+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _extract_scope_tags(text: str) -> tuple[str, ...]:
    tags: list[str] = []
    lowered = text.lower()
    for kind, pattern in _SCOPE_PATTERNS:
        for match in pattern.finditer(lowered):
            raw = re.split(r"[,;:.!?()]", match.group(1), maxsplit=1)[0].strip()
            # Keep compact normalized scope token(s).
            words = [w for w in _TOKEN_RE.findall(raw) if w not in _STOPWORDS][:3]
            if not words:
                continue
            tag = f"{kind}:{'_'.join(words)}"
            if tag not in tags:
                tags.append(tag)
    return tuple(tags)


def _extract_tokens(text: str) -> frozenset[str]:
    lowered = text.lower().replace("`", " ")
    raw = _TOKEN_RE.findall(lowered)
    tokens: set[str] = set()
    for tok in raw:
        if tok in _STOPWORDS:
            continue
        tokens.add(tok)
        if "-" in tok:
            for part in tok.split("-"):
                if len(part) >= 3 and part not in _STOPWORDS:
                    tokens.add(part)
        if "_" in tok:
            for part in tok.split("_"):
                if len(part) >= 3 and part not in _STOPWORDS:
                    tokens.add(part)
    return frozenset(tokens)


def _extract_clusters(tokens: frozenset[str]) -> frozenset[str]:
    clusters: set[str] = set()
    for tok in tokens:
        matched = _TOKEN_TO_CLUSTER.get(tok)
        if matched:
            clusters.update(matched)
    return frozenset(clusters)


def _detect_polarity(text: str) -> str:
    """Return ``'forbid'``, ``'require'``, or ``'neutral'``."""
    scrubbed = _ZERO_BENIGN_RE.sub(" ", text)
    lowered = f" {scrubbed.lower().replace('`', ' ')} "
    forbid_hits = sum(1 for phrase in _FORBID_PHRASES if phrase in lowered)
    require_hits = sum(1 for phrase in _REQUIRE_PHRASES if phrase in lowered)

    # Negated modals override bare positive tokens (e.g. "must not" contains "must").
    if re.search(r"\b(?:never|must\s+not|shall\s+not|should\s+not|do\s+not|don't|cannot|can't|not\s+allowed|not\s+permitted|strictly\s+forbidden)\b", lowered):
        return "forbid"
    if forbid_hits > require_hits:
        return "forbid"
    if require_hits > 0 and forbid_hits == 0:
        return "require"
    if forbid_hits > 0 and require_hits > 0:
        # Mixed statement: lean toward whichever phrase occurs earliest.
        first_forbid = min((lowered.find(p) for p in _FORBID_PHRASES if p in lowered), default=999999)
        first_require = min((lowered.find(p) for p in _REQUIRE_PHRASES if p in lowered), default=999999)
        return "forbid" if first_forbid < first_require else "require"
    return "neutral"


_CONTRASTIVE_RE = re.compile(
    r"\b(?:instead\s+of|rather\s+than|as\s+opposed\s+to)\b\s*([^.;!?]+)",
    re.I,
)


def _split_contrastive_tokens(text: str) -> tuple[frozenset[str], frozenset[str]]:
    """Split a statement into ``(preferred_tokens, rejected_tokens)``.

    Handles contrastive clauses such as ``"Push results instead of polling"``
    so the negated alternative does not cancel out the prescribed stance.
    """
    rejected_parts: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        rejected_parts.append(match.group(1))
        return " "

    preferred_text = _CONTRASTIVE_RE.sub(_collect, text)
    preferred_tokens = _extract_tokens(preferred_text)
    rejected_tokens = _extract_tokens(" ".join(rejected_parts)) if rejected_parts else frozenset()
    return preferred_tokens, rejected_tokens


def _detect_antonym_clashes(
    text_a: str,
    text_b: str,
    tokens_a: frozenset[str],
    tokens_b: frozenset[str],
    *,
    shared_clusters: frozenset[str] | None = None,
    shared_specific_count: int = 0,
) -> list[str]:
    pref_a, rej_a = _split_contrastive_tokens(text_a)
    pref_b, rej_b = _split_contrastive_tokens(text_b)
    eff_a = pref_a if pref_a else tokens_a
    eff_b = pref_b if pref_b else tokens_b

    clashes: list[str] = []
    for pos, neg, axis in _ANTONYM_AXES:
        if shared_clusters is not None:
            allowed_clusters = _ANTONYM_AXIS_CLUSTERS.get(axis, frozenset())
            if allowed_clusters and not (shared_clusters & allowed_clusters) and shared_specific_count < 2:
                continue
        a_pos = bool(eff_a & pos)
        a_neg = bool(eff_a & neg)
        b_pos = bool(eff_b & pos)
        b_neg = bool(eff_b & neg)
        if (a_pos and not a_neg and b_neg and not b_pos) or (
            a_neg and not a_pos and b_pos and not b_neg
        ):
            clashes.append(axis)
            continue
        # Also detect when one statement explicitly rejects what the other prescribes.
        if (eff_a & pos and rej_b & pos) or (eff_a & neg and rej_b & neg):
            clashes.append(axis)
        elif (eff_b & pos and rej_a & pos) or (eff_b & neg and rej_a & neg):
            clashes.append(axis)
    return clashes


def _detect_value_contradictions(text_a: str, text_b: str) -> list[str]:
    """Detect explicit key=value setting disagreements (e.g. mode=enforce vs mode=warn)."""
    kv_a = {m.group(1).lower(): m.group(2).lower() for m in _KEY_VALUE_RE.finditer(text_a)}
    if not kv_a:
        return []
    kv_b = {m.group(1).lower(): m.group(2).lower() for m in _KEY_VALUE_RE.finditer(text_b)}
    if not kv_b:
        return []
    conflicts: list[str] = []
    for key in sorted(set(kv_a) & set(kv_b)):
        if kv_a[key] != kv_b[key]:
            conflicts.append(f"{key}:{kv_a[key]}_vs_{kv_b[key]}")
    return conflicts


def _scope_relation(tags_a: tuple[str, ...], tags_b: tuple[str, ...]) -> str:
    """Return ``'global'``, ``'same'``, ``'partial'``, or ``'disjoint'``."""
    if not tags_a and not tags_b:
        return "global"
    set_a = set(tags_a)
    set_b = set(tags_b)
    if set_a == set_b:
        return "same"

    # Extract bare scope target tokens (ignoring prefix like env:/for_target:).
    targets_a = {t.split(":", 1)[-1] for t in set_a}
    targets_b = {t.split(":", 1)[-1] for t in set_b}
    prefixes_a = {t.split(":", 1)[0] for t in set_a}
    prefixes_b = {t.split(":", 1)[0] for t in set_b}

    has_exception = "exception" in prefixes_a or "exception" in prefixes_b
    has_narrow = bool(prefixes_a | prefixes_b)

    if targets_a and targets_b:
        if targets_a == targets_b:
            return "same"
        if targets_a & targets_b:
            return "partial"
        return "partial" if has_narrow else "disjoint"
    if has_exception or has_narrow:
        return "partial"
    return "global"


def _is_normative_statement(text: str) -> bool:
    if len(text) < 16:
        return False
    if text.startswith("http://") or text.startswith("https://"):
        return False
    if re.fullmatch(r"[-=|:_\s]+", text):
        return False
    if text.startswith("<!--") and text.endswith("-->"):
        return False
    return True


def _extract_beliefs_from_markdown(
    file_path: Path,
    rel_path: str,
    surface: str,
) -> list[BeliefAnchor]:
    beliefs: list[BeliefAnchor] = []
    try:
        raw_text = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return beliefs

    lines = raw_text.splitlines()
    in_code_fence = False
    in_html_comment = False

    for idx, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            continue
        if "<!--" in stripped and "-->" not in stripped:
            in_html_comment = True
            continue
        if in_html_comment:
            if "-->" in stripped:
                in_html_comment = False
            continue
        if not stripped or stripped.startswith("|") or stripped.startswith("---"):
            continue
        if stripped.startswith("#"):
            # Skip short structural headings.
            continue

        cleaned = _clean_markdown_line(stripped)
        if not _is_normative_statement(cleaned):
            continue

        kind = "markdown_bullet" if re.match(r"^(?:[-*+]|\d+\.)\s+", stripped) else "markdown_line"
        beliefs.append(
            BeliefAnchor(
                belief_id=_stable_id("bel", rel_path, str(idx), cleaned),
                text=cleaned,
                file=rel_path,
                line=idx,
                end_line=idx,
                surface=surface,
                scope_tags=_extract_scope_tags(cleaned),
                source_kind=kind,
            )
        )
    return beliefs


def _find_json_value_line(lines: list[str], value: str, start_hint: int = 0) -> int:
    needle = value[:48].strip()
    if not needle:
        return 1
    needle_escaped = json.dumps(needle)[1:-1]
    for offset in range(start_hint, len(lines)):
        if needle in lines[offset] or needle_escaped in lines[offset]:
            return offset + 1
    for idx, line in enumerate(lines):
        if needle in line or needle_escaped in line:
            return idx + 1
    return 1


def _extract_beliefs_from_json(
    file_path: Path,
    rel_path: str,
    surface: str,
) -> list[BeliefAnchor]:
    beliefs: list[BeliefAnchor] = []
    try:
        raw_text = file_path.read_text(encoding="utf-8", errors="replace")
        if len(raw_text) > 1_000_000:
            return beliefs
        parsed = json.loads(raw_text)
    except (OSError, json.JSONDecodeError, ValueError):
        return beliefs

    lines = raw_text.splitlines()
    last_line_idx = 0

    def _walk(node: Any, key_hint: str = "") -> None:
        nonlocal last_line_idx
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, str) and k.lower() in _JSON_BELIEF_KEYS:
                    text = re.sub(r"\s+", " ", v).strip()
                    if _is_normative_statement(text):
                        ln = _find_json_value_line(lines, text, start_hint=last_line_idx)
                        last_line_idx = max(last_line_idx, ln - 1)
                        beliefs.append(
                            BeliefAnchor(
                                belief_id=_stable_id("bel", rel_path, str(ln), text),
                                text=text,
                                file=rel_path,
                                line=ln,
                                end_line=ln,
                                surface=surface,
                                scope_tags=_extract_scope_tags(text),
                                source_kind="json_entry",
                            )
                        )
                elif isinstance(v, (dict, list)):
                    _walk(v, str(k))
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, str) and key_hint.lower() in {
                    "rules", "invariants", "beliefs", "constraints", "goals", "policies",
                }:
                    text = re.sub(r"\s+", " ", item).strip()
                    if _is_normative_statement(text):
                        ln = _find_json_value_line(lines, text, start_hint=last_line_idx)
                        last_line_idx = max(last_line_idx, ln - 1)
                        beliefs.append(
                            BeliefAnchor(
                                belief_id=_stable_id("bel", rel_path, str(ln), text),
                                text=text,
                                file=rel_path,
                                line=ln,
                                end_line=ln,
                                surface=surface,
                                scope_tags=_extract_scope_tags(text),
                                source_kind="json_entry",
                            )
                        )
                elif isinstance(item, (dict, list)):
                    _walk(item, key_hint)

    _walk(parsed)
    return beliefs


def _iter_surface_files(repo_root: Path, surfaces: Sequence[str]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for surface in surfaces:
        target = repo_root / surface
        if not target.exists():
            continue
        if target.is_file():
            if target.name not in _SKIP_FILENAMES and target not in seen:
                seen.add(target)
                files.append(target)
            continue
        for path in sorted(target.rglob("*")):
            if not path.is_file():
                continue
            if any(part in _SKIP_DIRS for part in path.parts):
                continue
            if path.name in _SKIP_FILENAMES:
                continue
            if path.suffix.lower() not in {".md", ".json"}:
                continue
            if path not in seen:
                seen.add(path)
                files.append(path)
    return sorted(files)


def index_active_beliefs(
    repo_root: Path | str,
    *,
    surfaces: Sequence[str] | None = None,
) -> list[BeliefAnchor]:
    """Index active beliefs and policy statements across repository surfaces."""
    root = Path(repo_root).resolve()
    active_surfaces = tuple(surfaces) if surfaces is not None else DEFAULT_SURFACES
    beliefs: list[BeliefAnchor] = []
    for file_path in _iter_surface_files(root, active_surfaces):
        rel_path = file_path.relative_to(root).as_posix()
        surface = _normalize_surface_name(rel_path)
        suffix = file_path.suffix.lower()
        if suffix == ".md":
            beliefs.extend(_extract_beliefs_from_markdown(file_path, rel_path, surface))
        elif suffix == ".json":
            beliefs.extend(_extract_beliefs_from_json(file_path, rel_path, surface))
    return beliefs


def normalize_candidates(
    candidates: Sequence[BeliefAnchor | Mapping[str, Any] | str],
    *,
    repo_root: Path | str | None = None,
) -> list[BeliefAnchor]:
    """Normalize candidate invariants from strings, dicts, or ``BeliefAnchor`` objects."""
    root = Path(repo_root).resolve() if repo_root is not None else None
    result: list[BeliefAnchor] = []
    for idx, item in enumerate(candidates, start=1):
        if isinstance(item, BeliefAnchor):
            result.append(item)
            continue
        if isinstance(item, str):
            text = re.sub(r"\s+", " ", item).strip()
            if not text:
                continue
            result.append(
                BeliefAnchor(
                    belief_id=_stable_id("cand", str(idx), text),
                    text=text,
                    file="<candidate>",
                    line=idx,
                    end_line=idx,
                    surface="candidate",
                    scope_tags=_extract_scope_tags(text),
                    source_kind="candidate",
                )
            )
            continue
        if isinstance(item, Mapping):
            text = str(
                item.get("text")
                or item.get("belief")
                or item.get("new_belief")
                or item.get("statement")
                or item.get("invariant")
                or ""
            ).strip()
            if not text:
                continue
            raw_file = str(item.get("file") or item.get("path") or "<candidate>")
            if root is not None and raw_file != "<candidate>":
                try:
                    raw_file = Path(raw_file).resolve().relative_to(root).as_posix()
                except (ValueError, OSError):
                    raw_file = raw_file.replace("\\", "/")
            line = int(item.get("line") or idx)
            end_line = int(item.get("end_line") or line)
            if line < 1:
                raise ValueError(f"candidate line must be >= 1, got {line}")
            if end_line < line:
                raise ValueError(
                    f"candidate end_line ({end_line}) must be >= line ({line})"
                )
            surface = str(item.get("surface") or "candidate")
            raw_scope = item.get("scope_tags")
            if isinstance(raw_scope, Sequence) and not isinstance(raw_scope, (str, bytes)):
                scope_tags = tuple(str(s) for s in raw_scope if str(s).strip())
            else:
                scope_tags = _extract_scope_tags(text)
            result.append(
                BeliefAnchor(
                    belief_id=str(item.get("belief_id") or _stable_id("cand", raw_file, str(line), text)),
                    text=text,
                    file=raw_file,
                    line=line,
                    end_line=end_line,
                    surface=surface,
                    scope_tags=scope_tags,
                    source_kind=str(item.get("source_kind") or "candidate"),
                )
            )
            continue
        raise TypeError(
            f"unsupported candidate type at index {idx}: {type(item).__name__}"
        )
    return result


def load_candidates_from_file(path: Path | str, *, repo_root: Path | str | None = None) -> list[BeliefAnchor]:
    """Load candidate invariants from a markdown or JSON file with grounded anchors."""
    file_path = Path(path).resolve()
    root = Path(repo_root).resolve() if repo_root is not None else None
    try:
        rel_path = file_path.relative_to(root).as_posix() if root is not None else file_path.name
    except ValueError:
        rel_path = file_path.name
    suffix = file_path.suffix.lower()
    if suffix == ".json":
        anchors = _extract_beliefs_from_json(file_path, rel_path, "candidate")
        if anchors:
            return anchors
    return _extract_beliefs_from_markdown(file_path, rel_path, "candidate")


def _score_topic_overlap(
    candidate: BeliefAnchor,
    existing: BeliefAnchor,
) -> tuple[bool, tuple[str, ...], frozenset[str], frozenset[str], frozenset[str]]:
    """Deterministic S0 pre-filter returning whether two beliefs share a real topic."""
    cand_tokens = _extract_tokens(candidate.text)
    exist_tokens = _extract_tokens(existing.text)
    cand_clusters = _extract_clusters(cand_tokens)
    exist_clusters = _extract_clusters(exist_tokens)

    shared_clusters_set = cand_clusters & exist_clusters
    shared_clusters = sorted(shared_clusters_set)
    shared_tokens = sorted(cand_tokens & exist_tokens)
    shared_specific = [t for t in shared_tokens if t not in _GENERIC_CLUSTER_TOKENS]

    # Check if either side has substantive cluster grounding (not just a single
    # generic cross-domain word like "local" or "log").
    strong_cluster_match = False
    for cname in shared_clusters:
        ctokens = next((toks for name, toks in _CONCEPT_CLUSTERS if name == cname), frozenset())
        c_hits = (cand_tokens & ctokens) - _GENERIC_CLUSTER_TOKENS
        e_hits = (exist_tokens & ctokens) - _GENERIC_CLUSTER_TOKENS
        if (len(c_hits) >= 2 and len(e_hits) >= 2) or (c_hits and e_hits and (c_hits & e_hits)):
            strong_cluster_match = True
            break

    value_clashes = _detect_value_contradictions(candidate.text, existing.text)
    related = (
        bool(value_clashes)
        or strong_cluster_match
        or (bool(shared_clusters) and len(shared_specific) >= 2)
        or len(shared_specific) >= 3
    )
    shared_topics = tuple(shared_clusters if shared_clusters else shared_specific[:6])
    return related, shared_topics, cand_tokens, exist_tokens, frozenset(shared_clusters_set)


def _classify_pair_s0(
    candidate: BeliefAnchor,
    existing: BeliefAnchor,
    shared_topics: tuple[str, ...],
    cand_tokens: frozenset[str],
    exist_tokens: frozenset[str],
    shared_clusters: frozenset[str] | None = None,
) -> tuple[str, float, str, str]:
    """Deterministic S0 classifier requiring real semantic/negation/value conflict signals.

    Returns ``(classification, confidence, scope_overlap, reason)``.
    """
    eff_clusters = (
        shared_clusters
        if shared_clusters is not None
        else (_extract_clusters(cand_tokens) & _extract_clusters(exist_tokens))
    )
    shared_specific = [t for t in (cand_tokens & exist_tokens) if t not in _GENERIC_CLUSTER_TOKENS]

    cand_pol = _detect_polarity(candidate.text)
    exist_pol = _detect_polarity(existing.text)
    antonym_clashes = _detect_antonym_clashes(
        candidate.text,
        existing.text,
        cand_tokens,
        exist_tokens,
        shared_clusters=eff_clusters,
        shared_specific_count=len(shared_specific),
    )
    value_clashes = _detect_value_contradictions(candidate.text, existing.text)
    scope_overlap = _scope_relation(candidate.scope_tags, existing.scope_tags)

    polarity_opposed = (cand_pol == "forbid" and exist_pol == "require") or (
        cand_pol == "require" and exist_pol == "forbid"
    )
    # Require concrete subject grounding before flagging bare polarity opposition
    # so unrelated sentences with "always X" vs "never Y" do not false-positive.
    grounded_polarity_conflict = polarity_opposed and (
        len(shared_specific) >= 2
        or (bool(eff_clusters) and len(shared_specific) >= 1)
    )
    has_conflict = grounded_polarity_conflict or bool(antonym_clashes) or bool(value_clashes)

    if has_conflict:
        signals: list[str] = []
        if grounded_polarity_conflict:
            signals.append(f"polarity_opposed({cand_pol}_vs_{exist_pol})")
        if antonym_clashes:
            signals.append(f"antonym_axis({','.join(antonym_clashes)})")
        if value_clashes:
            signals.append(f"value_conflict({','.join(value_clashes)})")
        if scope_overlap == "partial":
            return (
                "partial_scope_conflict",
                0.76,
                scope_overlap,
                f"s0_conflict_narrowed_scope: {'; '.join(signals)} on {', '.join(shared_topics)}",
            )
        confidence = 0.88 if (grounded_polarity_conflict and (antonym_clashes or value_clashes)) else 0.82
        return (
            "direct_contradiction",
            confidence,
            scope_overlap,
            f"s0_opposing_directive: {'; '.join(signals)} on {', '.join(shared_topics)}",
        )

    # Same/neutral polarity without domain antonym or value clash -> compatible refinement.
    conf = 0.78 if cand_pol == exist_pol and cand_pol != "neutral" else 0.65
    return (
        "compatible_refinement",
        conf,
        scope_overlap,
        f"s0_aligned_or_refining({cand_pol}/{exist_pol}) on {', '.join(shared_topics)}",
    )


def _default_s1_jev_client(payload: dict[str, Any]) -> Mapping[str, Any]:
    """Optional live hosted ``jev-1.16.0`` S1 classifier via ``fractalpus.jev_adapter``."""
    from fractalpus import jev_adapter as _ja

    model_slug = (
        os.environ.get("FRACTALPUS_CONTRADICTION_JEV_MODEL", "").strip()
        or getattr(_ja, "DEFAULT_MODEL", "jev-1.16.0")
    )
    questions = [
        {
            "id": "relation",
            "type": "choice",
            "options": list(CLASSIFICATIONS),
            "instructions": (
                "Compare candidate_invariant against existing_belief. Classify strictly as: "
                "direct_contradiction (they cannot both hold simultaneously in the same scope, "
                "even if worded completely differently), "
                "partial_scope_conflict (they conflict only in a narrowed condition/scope/exception), or "
                "compatible_refinement (they are consistent or the candidate adds detail/reinforces)."
            ),
        },
        {
            "id": "ambiguous",
            "type": "noul",
            "instructions": "Is the relationship nuanced or borderline enough to escalate to S2 reasoning?",
        },
    ]
    decision = _ja.ask_pack(
        payload,
        questions,
        model=model_slug,
        caller_scope="fractalpus.consolidation.contradiction_detector",
        emit_receipt=True,
    )
    if getattr(decision, "status", None) != "ok":
        raise RuntimeError(f"jev_s1_unavailable:{getattr(decision, 'status', 'unknown')}")

    answers = getattr(decision, "answer", None)
    if not isinstance(answers, Mapping):
        raise RuntimeError("jev_s1_unstructured_answer")
    cls_val = str(answers.get("relation") or "").strip()
    if cls_val not in CLASSIFICATIONS:
        raise RuntimeError(f"jev_s1_invalid_classification:{cls_val}")
    ambiguous = str(answers.get("ambiguous") or "").strip().lower() in {"yes", "true"}
    return {
        "classification": cls_val,
        "confidence": float(getattr(decision, "confidence", 0.78) or 0.78),
        "reason": f"jev_s1:{cls_val}",
        "ambiguous": ambiguous,
        "model": getattr(decision, "answered_model", model_slug) or model_slug,
    }


def _default_s2_openrouter_client(payload: dict[str, Any]) -> Mapping[str, Any]:
    """Optional live OpenRouter ``:floor`` S2 semantic contradiction judge."""
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("openrouter_api_key_missing")

    model = (
        os.environ.get("FRACTALPUS_CONTRADICTION_S2_MODEL", "").strip()
        or DEFAULT_OPENROUTER_FLOOR_MODEL
    )
    system_prompt = (
        "You are a semantic contradiction detector for engineering policies and beliefs. "
        "Classify the relationship between candidate_invariant and existing_belief strictly as one of: "
        "direct_contradiction, partial_scope_conflict, compatible_refinement. "
        "Respond with strict JSON keys: classification, confidence (0.0..1.0), reason."
    )
    body = json.dumps(
        {
            "model": model,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/josh-p-dev/Fractalpus",
            "X-Title": "Fractalpus Semantic Contradiction Detector",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
            parsed = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"openrouter_s2_error:{type(exc).__name__}") from exc

    content = (
        parsed.get("choices", [{}])[0].get("message", {}).get("content", "{}")
        if isinstance(parsed, Mapping)
        else "{}"
    )
    result = json.loads(content) if isinstance(content, str) else {}
    if not isinstance(result, dict):
        raise RuntimeError("openrouter_s2_invalid_payload")
    cls_val = str(result.get("classification") or "").strip()
    if cls_val not in CLASSIFICATIONS:
        raise RuntimeError(f"openrouter_s2_invalid_classification:{cls_val}")
    return {
        "classification": cls_val,
        "confidence": float(result.get("confidence", 0.80) or 0.80),
        "reason": str(result.get("reason") or f"openrouter_s2:{cls_val}"),
        "model": str(result.get("model") or model),
    }


def _has_jev_key() -> bool:
    return bool(
        os.environ.get("JEV_API_KEY", "").strip()
        or os.environ.get("TYPESAFE_API_KEY", "").strip()
        or os.environ.get("FRACTALPUS_JEV_API_KEY", "").strip()
    )


def _has_openrouter_key() -> bool:
    return bool(os.environ.get("OPENROUTER_API_KEY", "").strip())


def _extract_candidate_invariants(candidates: Sequence[BeliefAnchor]) -> tuple[list[Any], list[dict[str, Any]]]:
    """Extract normalized causal invariants and concept/polarity profiles for candidates."""
    invariants: list[Any] = []
    profiles: list[dict[str, Any]] = []
    for cand in candidates:
        polarity = normalize_polarity(None, cand.text)
        concepts = extract_concepts(cand.text)
        inv = extract_invariant(
            {
                "claim_id": cand.belief_id,
                "statement": cand.text,
                "scope": cand.surface,
                "polarity": polarity,
                "concepts": list(concepts),
            }
        )
        invariants.append(inv)
        profiles.append(
            {
                "claim_id": inv.claim_id,
                "polarity": inv.polarity,
                "scope": inv.scope,
                "concepts": list(inv.concepts[:8]),
                "evidence_hash": inv.evidence_hash,
            }
        )
    return invariants, profiles


def _run_semantic_fanout_summary(
    invariants: Sequence[Any],
    indexed: Sequence[BeliefAnchor],
    *,
    supersession_graph: BeliefSupersessionGraph | None = None,
) -> dict[str, Any]:
    """Discover cross-vocabulary applicability across indexed belief surfaces."""
    from fractalpus.consolidation.semantic_fanout import (
        SemanticFanoutEngine,
        SurfaceEntry,
        expand_concepts,
    )

    entries: list[SurfaceEntry] = []
    for belief in indexed:
        concepts = extract_concepts(belief.text)
        if not concepts:
            continue
        expanded = tuple(sorted(expand_concepts(concepts, belief.text)))
        entries.append(
            SurfaceEntry(
                entry_id=belief.belief_id,
                surface_type=belief.surface,
                file_path=belief.file,
                line_number=belief.line,
                excerpt=belief.text,
                concepts=concepts,
                expanded_concepts=expanded,
            )
        )

    engine = SemanticFanoutEngine(entries, supersession_graph=supersession_graph)
    total_matches = 0
    matched_surfaces: set[str] = set()
    plan_hashes: list[str] = []
    for inv in invariants:
        plan = engine.plan_fanout(inv, threshold=0.25)
        total_matches += len(plan.matches)
        for m in plan.matches:
            matched_surfaces.add(m.entry.surface_type)
        plan_hashes.append(plan.plan_hash)

    return {
        "entries_indexed": len(entries),
        "total_matches": total_matches,
        "matched_surfaces": sorted(matched_surfaces),
        "plan_hashes": plan_hashes,
    }


def _resolve_supersession_and_ttl(
    indexed: Sequence[BeliefAnchor],
    conflicts: Sequence[ContradictionPair],
    *,
    repo_root: Path,
    dry_run: bool,
    record_supersessions: bool,
) -> dict[str, Any]:
    """Resolve active belief lineage and check TTL/supersession retraction status."""
    dag_path = repo_root / ".ops" / "belief_supersession_dag.jsonl"
    dag_exists = dag_path.is_file()
    graph = BeliefSupersessionGraph(dag_path)
    retraction_mgr = TTLBeliefRetractionManager(supersession_graph=graph)

    superseded_ids: list[str] = []
    for belief in indexed:
        retraction_mgr.register_belief(belief.belief_id, belief.text)
        if dag_exists:
            resolved = resolve_active_belief(belief.belief_id, dag_path=dag_path)
            if resolved != belief.belief_id:
                superseded_ids.append(belief.belief_id)

    sweep = retraction_mgr.retract_expired()
    recorded_edges: list[str] = []
    if record_supersessions and not dry_run:
        expiry_iso = format_utc_iso(datetime.now(timezone.utc) + timedelta(days=30))
        for pair in conflicts:
            if (
                pair.classification == "direct_contradiction"
                and pair.recommended_action == "supersede_with_reason_and_expiry"
            ):
                eff_reason = str(pair.reason or "").strip()
                if not eff_reason:
                    raise ValueError(
                        f"Refusing to record supersession for {pair.pair_id} without non-empty reason"
                    )
                edge = record_supersession(
                    pair.existing.belief_id,
                    pair.candidate.belief_id,
                    reason=eff_reason,
                    expiry_utc=expiry_iso,
                    evidence_digest=sha256_bytes(pair.pair_id.encode("utf-8")),
                    dag_path=dag_path,
                )
                recorded_edges.append(f"{edge.belief_id}->{edge.superseded_by}")

    return {
        "dag_exists": dag_exists,
        "superseded_count": len(superseded_ids),
        "expired_roots": list(sweep["expired_roots"]),
        "superseded_roots": list(sweep["superseded_roots"]),
        "transitively_retracted": list(sweep["transitively_retracted"]),
        "active_survivors_count": len(sweep["active_survivors"]),
        "recorded_edges": recorded_edges,
    }


def _compute_retraction_blast_radius(
    indexed: Sequence[BeliefAnchor],
    conflicts: Sequence[ContradictionPair],
) -> dict[str, Any]:
    """Compute in-memory transitive retraction blast radius for direct contradictions."""
    dep_graph = BeliefDependencyGraph()
    engine = TransitiveAutoRetractionEngine(graph=dep_graph)
    for belief in indexed:
        engine.register_claim(belief.belief_id, belief.text)

    direct_pairs = [p for p in conflicts if p.classification == "direct_contradiction"]
    for pair in direct_pairs:
        if dep_graph.get_claim(pair.candidate.belief_id) is None:
            engine.register_claim(
                pair.candidate.belief_id,
                pair.candidate.text,
                premise_ids=(pair.existing.belief_id,),
            )

    impacted: set[str] = set()
    cycles = 0
    for pair in direct_pairs:
        if dep_graph.get_claim(pair.existing.belief_id) is None:
            continue
        blast = engine.preview_blast_radius(pair.existing.belief_id)
        impacted.update(blast["affected_claim_ids"])
        cycles += int(blast["cycles_encountered"])

    return {
        "direct_contradictions_analyzed": len(direct_pairs),
        "impacted_claims_count": len(impacted),
        "cycles_encountered": cycles,
    }


def _compute_surface_provenance(
    repo_root: Path,
    indexed: Sequence[BeliefAnchor],
) -> dict[str, Any]:
    """Compute read-only SHA-256 snapshot provenance across scanned belief surfaces."""
    unique_paths: list[Path] = []
    seen: set[Path] = set()
    for belief in indexed:
        if belief.file == "<candidate>":
            continue
        candidate_path = (repo_root / belief.file).resolve()
        if candidate_path not in seen and candidate_path.is_file():
            seen.add(candidate_path)
            unique_paths.append(candidate_path)

    coordinator = BeliefTransactionCoordinator()
    manifest = coordinator.capture_snapshot(unique_paths)
    file_digests = {str(p.relative_to(repo_root).as_posix()): sha256_file(p) for p in unique_paths[:200]}
    corpus_payload = "\n".join(f"{b.anchor}:{b.text}" for b in indexed).encode("utf-8", errors="replace")
    return {
        "manifest_sha256": manifest.manifest_sha256,
        "corpus_sha256": sha256_bytes(corpus_payload),
        "files_snapshotted": len(manifest.entries),
        "file_digests_count": len(file_digests),
    }


def _run_zombie_gate_summary(
    candidates: Sequence[BeliefAnchor],
    conflicts: Sequence[ContradictionPair],
) -> dict[str, Any]:
    """Evaluate detected contradicted beliefs with the zombie-belief PR hygiene gate."""
    from fractalpus.consolidation.belief_pr_gate import (
        ZombieBeliefRecord,
        evaluate_zombie_belief_gate,
    )

    registry: list[ZombieBeliefRecord] = []
    for pair in conflicts:
        if pair.classification == "direct_contradiction":
            registry.append(
                ZombieBeliefRecord(
                    claim_id=pair.existing.belief_id,
                    statement=pair.existing.text,
                    status="superseded",
                    replacement_claim_id=pair.candidate.belief_id,
                    replacement_statement=pair.candidate.text,
                )
            )
    file_contents = {
        f"candidate_{idx}.md": cand.text for idx, cand in enumerate(candidates, start=1)
    }
    gate_report = evaluate_zombie_belief_gate(
        registry=registry,
        file_contents=file_contents,
    )
    return {
        "ok": gate_report.ok,
        "registry_size": gate_report.registry_size,
        "violations_count": len(gate_report.violations),
        "report_hash": gate_report.report_hash,
    }


def _run_with_timeout(
    fn: Callable[..., Any],
    *args: Any,
    timeout_s: float,
    label: str,
    **kwargs: Any,
) -> Any:
    """Execute ``fn`` on a daemon thread with a hard wall-clock timeout."""
    if timeout_s <= 0:
        raise TimeoutError(f"{label}_timeout:{timeout_s:.2f}s")
    result_box: list[Any] = []
    error_box: list[BaseException] = []

    def _target() -> None:
        try:
            result_box.append(fn(*args, **kwargs))
        except BaseException as exc:  # noqa: BLE001
            error_box.append(exc)

    thread = threading.Thread(target=_target, daemon=True, name=f"contradiction-{label}")
    thread.start()
    thread.join(timeout=timeout_s)
    if thread.is_alive():
        raise TimeoutError(f"{label}_timeout:{timeout_s:.2f}s")
    if error_box:
        raise error_box[0]
    return result_box[0] if result_box else None


def detect_contradictions(
    candidates: Sequence[BeliefAnchor | Mapping[str, Any] | str],
    *,
    repo_root: Path | str = ".",
    active_beliefs: Sequence[BeliefAnchor] | None = None,
    surfaces: Sequence[str] | None = None,
    mode: str = "auto",
    s1_client: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    s2_client: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    include_philosophy_audit: bool = True,
    dry_run: bool = True,
    record_supersessions: bool = False,
    stage_timeout_s: float = 30.0,
    call_timeout_s: float = 10.0,
    heartbeat_interval_s: float = 5.0,
    progress_stream: TextIO | None = None,
) -> ContradictionReportV1:
    """Detect semantic contradictions between candidate invariants and active beliefs.

    ``mode``:
      - ``"offline"``: Pure deterministic S0 classification.
      - ``"live"``: Require S1/S2 calls (falling back per pair with warnings on error).
      - ``"auto"``: Use S1/S2 when API keys or injected clients are present; otherwise
        run cleanly in deterministic offline mode. Enforces hard per-call and per-stage
        timeouts with periodic progress heartbeats so scans never hang indefinitely.
    """
    norm_mode = str(mode or "auto").strip().lower()
    if norm_mode not in {"auto", "offline", "live"}:
        raise ValueError(f"unsupported mode {mode!r}; expected auto, offline, or live")

    root = Path(repo_root).resolve()
    active_surfaces = tuple(surfaces) if surfaces is not None else DEFAULT_SURFACES
    indexed = (
        list(active_beliefs)
        if active_beliefs is not None
        else index_active_beliefs(root, surfaces=active_surfaces)
    )
    norm_candidates = normalize_candidates(candidates, repo_root=root)

    warnings: list[str] = []
    use_s1 = s1_client is not None or (norm_mode == "live") or (norm_mode == "auto" and _has_jev_key())
    use_s2 = s2_client is not None or (norm_mode == "live") or (norm_mode == "auto" and _has_openrouter_key())

    active_s1 = s1_client if s1_client is not None else (_default_s1_jev_client if use_s1 else None)
    active_s2 = s2_client if s2_client is not None else (_default_s2_openrouter_client if use_s2 else None)

    if norm_mode == "auto" and active_s1 is None and active_s2 is None:
        warnings.append("no_live_s1_s2_keys_detected: using deterministic S0 offline fallback")

    eff_stage_timeout = max(0.05, float(stage_timeout_s))
    eff_call_timeout = max(0.02, min(float(call_timeout_s), eff_stage_timeout))
    eff_heartbeat = max(0.05, float(heartbeat_interval_s))
    stage_start = time.monotonic()
    stage_deadline = stage_start + eff_stage_timeout
    last_heartbeat = stage_start
    stage_timed_out = False

    def _emit_heartbeat(stage_name: str, evaluated_count: int, total_hint: int | None = None) -> None:
        nonlocal last_heartbeat
        if progress_stream is None:
            return
        now = time.monotonic()
        if (now - last_heartbeat) < eff_heartbeat:
            return
        last_heartbeat = now
        elapsed = now - stage_start
        total_str = f"/{total_hint}" if total_hint is not None else ""
        try:
            print(
                f"[contradiction-scan] stage={stage_name} mode={norm_mode} "
                f"elapsed={elapsed:.1f}s pairs={evaluated_count}{total_str}",
                file=progress_stream,
                flush=True,
            )
        except OSError:
            pass

    s1_used = False
    s2_used = False
    pairs_pre_filtered = 0
    all_pairs: list[ContradictionPair] = []

    for cand in norm_candidates:
        for existing in indexed:
            # Skip self-comparison when scanning a file that is already indexed.
            if (
                cand.file == existing.file
                and cand.line == existing.line
                and cand.text.strip() == existing.text.strip()
            ):
                continue

            related, shared_topics, cand_tokens, exist_tokens, shared_clusters = _score_topic_overlap(cand, existing)
            if not related:
                continue
            pairs_pre_filtered += 1

            cls_val, conf, scope_overlap, reason = _classify_pair_s0(
                cand, existing, shared_topics, cand_tokens, exist_tokens, shared_clusters=shared_clusters
            )
            judge_tier = "s0_deterministic"
            model_name: str | None = None

            payload = {
                "candidate_invariant": cand.text,
                "candidate_anchor": cand.anchor,
                "existing_belief": existing.text,
                "existing_anchor": existing.anchor,
                "shared_topics": list(shared_topics),
                "s0_hint": cls_val,
            }

            if (active_s1 is not None or active_s2 is not None) and not stage_timed_out:
                remaining_stage = stage_deadline - time.monotonic()
                if remaining_stage <= 0:
                    stage_timed_out = True
                    warnings.append(
                        f"s1_s2_stage_timeout_fallback: exceeded {eff_stage_timeout:.1f}s "
                        f"after {len(all_pairs)} pairs; remaining pairs classified via deterministic S0"
                    )
                else:
                    escalate_to_s2 = conf < 0.72
                    if active_s1 is not None:
                        call_budget = min(eff_call_timeout, max(0.01, stage_deadline - time.monotonic()))
                        try:
                            s1_res = _run_with_timeout(
                                active_s1,
                                payload,
                                timeout_s=call_budget,
                                label="s1_jev",
                            )
                            s1_cls = str(s1_res.get("classification") or "").strip()
                            if s1_cls in CLASSIFICATIONS:
                                cls_val = s1_cls
                                conf = float(s1_res.get("confidence", conf) or conf)
                                reason = str(s1_res.get("reason") or f"jev_s1:{s1_cls}")
                                model_name = str(s1_res.get("model") or "jev-1.16.0")
                                judge_tier = "s1_jev"
                                s1_used = True
                                if bool(s1_res.get("ambiguous")) or conf < 0.75:
                                    escalate_to_s2 = True
                        except Exception as exc:
                            warnings.append(f"s1_fallback:{type(exc).__name__}:{exc}")
                            escalate_to_s2 = True

                    if active_s2 is not None and (escalate_to_s2 or active_s1 is None):
                        remaining_for_s2 = stage_deadline - time.monotonic()
                        if remaining_for_s2 <= 0:
                            stage_timed_out = True
                            warnings.append(
                                f"s1_s2_stage_timeout_fallback: exceeded {eff_stage_timeout:.1f}s "
                                f"after {len(all_pairs)} pairs; remaining pairs classified via deterministic S0"
                            )
                        else:
                            call_budget = min(eff_call_timeout, remaining_for_s2)
                            try:
                                s2_res = _run_with_timeout(
                                    active_s2,
                                    payload,
                                    timeout_s=call_budget,
                                    label="s2_openrouter",
                                )
                                s2_cls = str(s2_res.get("classification") or "").strip()
                                if s2_cls in CLASSIFICATIONS:
                                    cls_val = s2_cls
                                    conf = float(s2_res.get("confidence", conf) or conf)
                                    reason = str(s2_res.get("reason") or f"openrouter_s2:{s2_cls}")
                                    model_name = str(s2_res.get("model") or DEFAULT_OPENROUTER_FLOOR_MODEL)
                                    judge_tier = "s1+s2" if judge_tier == "s1_jev" else "s2_openrouter"
                                    s2_used = True
                            except Exception as exc:
                                warnings.append(f"s2_fallback:{type(exc).__name__}:{exc}")

            _emit_heartbeat("judge", len(all_pairs) + 1)

            all_pairs.append(
                ContradictionPair(
                    pair_id=_stable_id("pair", cand.anchor, existing.anchor, cls_val),
                    classification=cls_val,
                    confidence=conf,
                    judge_tier=judge_tier,
                    candidate=cand,
                    existing=existing,
                    recommended_action=RECOMMENDED_ACTIONS[cls_val],
                    reason=reason,
                    shared_topics=shared_topics,
                    scope_overlap=scope_overlap,
                    model=model_name,
                )
            )

    _cls_rank = {cls_name: idx for idx, cls_name in enumerate(CLASSIFICATIONS)}
    all_pairs.sort(
        key=lambda p: (
            _cls_rank.get(p.classification, len(CLASSIFICATIONS)),
            -round(float(p.confidence), 6),
            p.candidate.anchor,
            p.existing.anchor,
            p.pair_id,
        )
    )
    conflicts = tuple(p for p in all_pairs if p.classification != "compatible_refinement")
    summary: dict[str, int] = {cls_name: 0 for cls_name in CLASSIFICATIONS}
    for pair in all_pairs:
        summary[pair.classification] = summary.get(pair.classification, 0) + 1
    summary["conflicts_found"] = len(conflicts)

    if s1_used and s2_used:
        judge_mode = "s1+s2"
    elif s1_used:
        judge_mode = "s1_jev"
    elif s2_used:
        judge_mode = "s2_openrouter"
    else:
        judge_mode = "offline_deterministic"

    philosophy_violations: tuple[dict[str, Any], ...] = ()
    if include_philosophy_audit:
        try:
            from fractalpus.auditor_cells.philosophy_violation_auditor import (
                audit_philosophy_violations,
            )

            phil_mode = "offline" if stage_timed_out else norm_mode
            phil_report = _run_with_timeout(
                audit_philosophy_violations,
                root,
                mode=phil_mode,
                timeout_s=eff_stage_timeout,
                label="philosophy_audit",
            )
            philosophy_violations = tuple(v.to_dict() for v in phil_report.violations)
        except Exception as exc:
            warnings.append(f"philosophy_audit_fallback:{type(exc).__name__}:{exc}")

    summary["philosophy_violations"] = len(philosophy_violations)

    invariants, invariant_profiles = _extract_candidate_invariants(norm_candidates)
    dag_path = root / ".ops" / "belief_supersession_dag.jsonl"
    fanout_graph = BeliefSupersessionGraph(dag_path) if dag_path.is_file() else None
    fanout_summary = _run_semantic_fanout_summary(
        invariants, indexed, supersession_graph=fanout_graph
    )
    supersession_ttl = _resolve_supersession_and_ttl(
        indexed,
        conflicts,
        repo_root=root,
        dry_run=dry_run,
        record_supersessions=record_supersessions,
    )
    auto_retraction = _compute_retraction_blast_radius(indexed, conflicts)
    provenance = _compute_surface_provenance(root, indexed)
    zombie_gate = _run_zombie_gate_summary(norm_candidates, conflicts)

    summary["fanout_matches"] = fanout_summary["total_matches"]
    summary["superseded_or_expired"] = (
        supersession_ttl["superseded_count"] + len(supersession_ttl["expired_roots"])
    )
    summary["blast_radius_claims"] = auto_retraction["impacted_claims_count"]
    summary["zombie_gate_violations"] = zombie_gate["violations_count"]

    reconciliation_summary: dict[str, Any] = {
        "enabled": bool(record_supersessions and not dry_run),
        "resolved_count": 0,
        "needs_human_review_count": 0,
        "ledger_path": str(root / DEFAULT_LEDGER_RELPATH),
    }
    if record_supersessions and not dry_run and conflicts:
        try:
            resolutions: list[SupersessionResolution] = reconcile_contradiction_pairs(
                conflicts,
                root / DEFAULT_LEDGER_RELPATH,
            )
            reconciliation_summary["resolved_count"] = sum(
                1 for r in resolutions if not r.needs_human_review
            )
            reconciliation_summary["needs_human_review_count"] = sum(
                1 for r in resolutions if r.needs_human_review
            )
        except (OSError, ValueError, TypeError) as exc:
            warnings.append(f"supersession_reconciler_fallback:{type(exc).__name__}:{exc}")

    belief_engine = {
        "invariants": invariant_profiles,
        "semantic_fanout": fanout_summary,
        "supersession_ttl": supersession_ttl,
        "supersession_ledger": reconciliation_summary,
        "auto_retraction": auto_retraction,
        "provenance": provenance,
        "zombie_pr_gate": zombie_gate,
    }

    # Deduplicate warnings while preserving order.
    dedup_warnings = tuple(dict.fromkeys(warnings))

    return ContradictionReportV1(
        schema_version=SCHEMA_VERSION,
        generated_at=_utc_now_iso(),
        repo_root=str(root),
        surfaces_scanned=active_surfaces,
        beliefs_indexed=len(indexed),
        candidates_evaluated=len(norm_candidates),
        pairs_pre_filtered=pairs_pre_filtered,
        pairs_evaluated=len(all_pairs),
        summary=summary,
        judge_mode=judge_mode,
        conflicts=conflicts,
        all_pairs=tuple(all_pairs),
        warnings=dedup_warnings,
        philosophy_violations=philosophy_violations,
        belief_engine=belief_engine,
    )


def save_contradiction_report(report: ContradictionReportV1, out_path: Path | str) -> Path:
    """Persist ``ContradictionReportV1`` as formatted JSON."""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")
    return target


def load_contradiction_report(report_path: Path | str) -> dict[str, Any]:
    """Load a persisted ``ContradictionReportV1`` JSON document."""
    target = Path(report_path)
    parsed = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(f"expected JSON object in {target}")
    return parsed


def get_contradiction_scan_status(
    repo_root: Path | str = ".",
    *,
    report_path: Path | str | None = None,
) -> dict[str, Any]:
    """Return status summary of the latest contradiction scan report."""
    root = Path(repo_root).resolve()
    target = Path(report_path) if report_path is not None else (root / DEFAULT_REPORT_RELPATH)
    if not target.is_file():
        return {
            "ok": True,
            "has_report": False,
            "report_path": str(target),
            "repo_root": str(root),
            "schema_version": SCHEMA_VERSION,
            "live_keys_available": {
                "jev_s1": _has_jev_key(),
                "openrouter_s2": _has_openrouter_key(),
            },
        }
    try:
        data = load_contradiction_report(target)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return {
            "ok": False,
            "has_report": False,
            "report_path": str(target),
            "error": str(exc),
        }
    return {
        "ok": True,
        "has_report": True,
        "report_path": str(target),
        "schema_version": data.get("schema_version"),
        "generated_at": data.get("generated_at"),
        "judge_mode": data.get("judge_mode"),
        "beliefs_indexed": data.get("beliefs_indexed", 0),
        "candidates_evaluated": data.get("candidates_evaluated", 0),
        "summary": data.get("summary", {}),
        "conflicts_count": len(data.get("conflicts", [])),
        "warnings": data.get("warnings", []),
        "live_keys_available": {
            "jev_s1": _has_jev_key(),
            "openrouter_s2": _has_openrouter_key(),
        },
    }


__all__ = [
    "BeliefAnchor",
    "CLASSIFICATIONS",
    "ContradictionPair",
    "ContradictionReportV1",
    "DEFAULT_REPORT_RELPATH",
    "DEFAULT_SURFACES",
    "RECOMMENDED_ACTIONS",
    "SCHEMA_VERSION",
    "detect_contradictions",
    "get_contradiction_scan_status",
    "index_active_beliefs",
    "load_candidates_from_file",
    "load_contradiction_report",
    "normalize_candidates",
    "save_contradiction_report",
]
