"""Cohesive belief-anchoring, tokenization, polarity, and surface-extraction helpers
extracted from ``contradiction_detector.py``.

HW-3 #9385 (Epic #9380) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.consolidation.contradiction_detector``
  at module load time.
- Pure Python 3.10+ stdlib using ``datetime.timezone.utc`` (zero ``from datetime import UTC``).
- Zero ``INVENTED_CAP`` constants.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "_ANTONYM_AXES",
    "_ANTONYM_AXIS_CLUSTERS",
    "_CONCEPT_CLUSTERS",
    "_CONTRASTIVE_RE",
    "_FORBID_PHRASES",
    "_GENERIC_CLUSTER_TOKENS",
    "_JSON_BELIEF_KEYS",
    "_KEY_VALUE_RE",
    "_REQUIRE_PHRASES",
    "_SCOPE_PATTERNS",
    "_SKIP_DIRS",
    "_SKIP_FILENAMES",
    "_STOPWORDS",
    "_TOKEN_RE",
    "_TOKEN_TO_CLUSTER",
    "_ZERO_BENIGN_RE",
    "BeliefAnchor",
    "_clean_markdown_line",
    "_detect_antonym_clashes",
    "_detect_polarity",
    "_detect_value_contradictions",
    "_extract_beliefs_from_json",
    "_extract_beliefs_from_markdown",
    "_extract_clusters",
    "_extract_scope_tags",
    "_extract_tokens",
    "_find_json_value_line",
    "_is_normative_statement",
    "_iter_surface_files",
    "_normalize_surface_name",
    "_scope_relation",
    "_split_contrastive_tokens",
    "_stable_id",
    "_utc_now_iso",
]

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
    "belief", "new_belief", "statement", "invariant", "rule",
    "constraint", "summary", "hint", "goal", "lesson", "directive",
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
        frozenset({
            "parallel", "parallelism", "concurrent", "concurrency",
            "simultaneous", "simultaneously", "workers", "worker",
            "tabs", "fanout", "fan-out", "threads", "unlimited",
            "unbounded", "cap", "caps", "capped", "limit", "limits",
            "limited", "clamp", "clamped", "throttle", "throttled",
            "ceiling", "quota", "slots", "slot", "maximum", "max",
            "hard_cap", "max_workers", "max_tabs", "bounded",
        }),
    ),
    (
        "polling_vs_push",
        frozenset({
            "poll", "polling", "polled", "polls", "busy_wait", "sleep",
            "loop", "loops", "watch", "push", "reactive", "wakeup",
            "event_driven", "event-driven", "notify", "notification",
            "notifications", "webhook", "callback",
        }),
    ),
    (
        "secrets_hygiene",
        frozenset({
            "secret", "secrets", "token", "tokens", "credential",
            "credentials", "password", "passwords", "apikey", "api_key",
            "api-key", "private_key", "hygiene", "redact", "redacted",
            "leak", "leaks", "commit", "committed", "plaintext",
        }),
    ),
    (
        "git_main_branch",
        frozenset({
            "main", "branch", "branches", "push", "force_push",
            "force-push", "force", "direct", "directly", "pr",
            "pull_request", "merge", "rewrite", "history", "no-verify",
            "hooks", "commit", "commits",
        }),
    ),
    (
        "testing_verification",
        frozenset({
            "mock", "mocked", "mocks", "stub", "stubs", "fake", "fakes",
            "tautology", "test", "tests", "testing", "verify", "verified",
            "verification", "live", "real", "e2e", "end-to-end", "receipt",
            "receipts", "unit", "unit_verified", "live_verified",
            "conflate", "evidence", "fixture", "fixtures", "assert",
            "assertion", "behavior", "behavioral",
        }),
    ),
    (
        "captures_privacy",
        frozenset({
            "capture", "captures", "screenshot", "screenshots", "screen",
            "video", "videos", "recording", "recordings", "desktop",
            "local", "locally", "private", "external", "externally",
            "upload", "uploads", "publish", "published", "post", "share",
        }),
    ),
    (
        "human_approval",
        frozenset({
            "approval", "approve", "approved", "confirm", "confirmation",
            "pause", "paused", "prompt", "human", "manual", "auto",
            "automatic", "autonomous", "autonomously", "unattended",
            "payment", "payments", "destructive", "mfa", "captcha",
            "login", "silent", "silently", "bypass",
        }),
    ),
    (
        "file_ownership",
        frozenset({
            "disjoint", "overlap", "overlapping", "writer", "writers",
            "owner", "ownership", "file", "files", "worktree", "worktrees",
            "shared", "share", "single", "multiple", "concurrently",
            "simultaneously", "conflict", "race",
        }),
    ),
    (
        "failure_mode",
        frozenset({
            "fail_closed", "fail-closed", "fail_open", "fail-open",
            "strict", "lenient", "permissive", "swallow", "ignore",
            "suppress", "abort", "halt", "block", "reject", "continue",
            "proceed", "fallback", "error", "errors", "exception",
        }),
    ),
    (
        "retention_deletion",
        frozenset({
            "delete", "deleted", "deletion", "remove", "removed", "rm",
            "prune", "pruned", "purge", "discard", "drop", "preserve",
            "preserved", "keep", "retain", "retained", "archive",
            "archived", "ttl", "expiry", "expire",
        }),
    ),
    (
        "logging_telemetry",
        frozenset({
            "log", "logs", "logging", "telemetry", "trace", "tracing",
            "audit", "emit", "record", "metrics", "verbose", "silent",
            "quiet", "disable", "enable", "suppress",
        }),
    ),
    (
        "caching_state",
        frozenset({
            "cache", "cached", "caching", "memoize", "stale", "fresh",
            "persist", "persisted", "persistent", "ephemeral", "bypass",
            "invalidate", "invalidation", "ttl",
        }),
    ),
    (
        "routing_models",
        frozenset({
            "model", "models", "hardcode", "hardcoded", "config",
            "configured", "dynamic", "derived", "registry", "banned",
            "tier", "tiers", "pin", "pinned", "routing", "route",
        }),
    ),
    (
        "execution_mode",
        frozenset({
            "sync", "synchronous", "blocking", "async", "asynchronous",
            "background", "foreground", "serial", "sequential",
            "parallel", "batch", "streaming", "stream",
        }),
    ),
)

_TOKEN_TO_CLUSTER: dict[str, set[str]] = {}
for _cname, _ctokens in _CONCEPT_CLUSTERS:
    for _tok in _ctokens:
        _TOKEN_TO_CLUSTER.setdefault(_tok, set()).add(_cname)

# Polarity phrase/token patterns.
_FORBID_PHRASES: tuple[str, ...] = (
    "never ", "do not ", "don't ", "must not ", "cannot ", "can't ",
    "shall not ", "should not ", "no direct ", "strictly forbidden",
    "prohibited", "disallowed", "not allowed", "not permitted", "ban ",
    "banned", "forbid", "forbidden", "block ", "refuse ", "avoid ",
    "disable ", "disabled", "suppress ", "prevent ", "zero ", "stop ",
    "disallow", "without approval", "hard ban", "reject ",
)
_REQUIRE_PHRASES: tuple[str, ...] = (
    "always ", "must ", "shall ", "required", "require ", "mandatory",
    "enforce ", "enforced", "enable ", "enabled", "allow ", "allowed",
    "permit ", "permitted", "authorize ", "authorized", "default-on",
    "default on", "unlimited", "unbounded", "keep ", "preserve ",
    "retain ", "emit ", "record ", "prefer ", "use ",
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
    re.IGNORECASE,
)
_KEY_VALUE_RE = re.compile(
    r"\b([a-z][a-z0-9_.-]{2,})\s*=\s*([a-z0-9_.-]+)\b",
    re.IGNORECASE,
)

_SCOPE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("exception", re.compile(r"\b(?:except|unless|outside\s+of|excluding)\s+([a-z0-9_./ -]{2,40})", re.IGNORECASE)),
    ("only_in", re.compile(r"\bonly\s+(?:in|for|on|during|when|at)\s+([a-z0-9_./ -]{2,40})", re.IGNORECASE)),
    ("env", re.compile(r"\b(?:in|during)\s+(ci|dev|development|prod|production|staging|tests?|testing|sandbox|local|windows|linux|macos|drafts?|emergencies|hotfixes?|migrations?)\b", re.IGNORECASE)),
    ("for_target", re.compile(r"\bfor\s+(tests?|testing|docs?|documentation|prototypes?|experiments?|drafts?|hotfixes?|internal|external|public|private|l0|l1|l2|l3|workers?|subagents?|ci|dev|prod|production|unit|integration|e2e|legacy|read-only|write|background|interactive|small|large)\b", re.IGNORECASE)),
    ("when", re.compile(r"\bwhen\s+([a-z0-9_ -]{3,35})", re.IGNORECASE)),
    ("at_level", re.compile(r"\bat\s+(l0|l1|l2|l3)\b", re.IGNORECASE)),
)

_CONTRASTIVE_RE = re.compile(
    r"\b(?:instead\s+of|rather\s+than|as\s+opposed\s+to)\b\s*([^.;!?]+)",
    re.IGNORECASE,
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
        if (
            (eff_a & pos and rej_b & pos)
            or (eff_a & neg and rej_b & neg)
            or (eff_b & pos and rej_a & pos)
            or (eff_b & neg and rej_a & neg)
        ):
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
    if text.startswith(("http://", "https://")):
        return False
    if re.fullmatch(r"[-=|:_\s]+", text):
        return False
    return not (text.startswith("<!--") and text.endswith("-->"))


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
        if stripped.startswith(("```", "~~~")):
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
        if not stripped or stripped.startswith(("|", "---")):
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
