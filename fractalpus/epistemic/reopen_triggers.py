"""Decision Reopen-Trigger Registry with cross-language challenge generation.

DEPRECATED (Expiry: 2027-02-15): Superseded by fractalpus.reopen_radar as the
canonical reopen-trigger registry.

Implements a fail-closed, append-only JSONL registry of abandoned architectural
decisions paired with executable reopen conditions, expiry timestamps, safe
subprocess probe execution (never ``shell=True``), and cross-language semantic
abstraction matching.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
from typing import Any

DEPRECATED = True
DEPRECATION_EXPIRY = "2027-02-15"
CANONICAL_REPLACEMENT = "fractalpus.reopen_radar"

VALID_DIMENSIONS: frozenset[str] = frozenset(
    {"cost", "latency", "reliability", "evidence", "permission", "coverage"}
)
VALID_OPERATORS: frozenset[str] = frozenset(
    {"<", "<=", ">", ">=", "==", "!=", "contains", "supersedes"}
)
VALID_MATCH_MODES: frozenset[str] = frozenset({"all", "any"})
VALID_STATUSES: frozenset[str] = frozenset({"open", "reopened", "expired", "retired"})

# Canonical abstraction equivalence families for cross-language defect routing.
ABSTRACTION_EQUIVALENCE_FAMILIES: dict[str, frozenset[str]] = {
    "lease_ownership": frozenset(
        {
            "lease_ownership",
            "stale_lease",
            "os_lease",
            "pid_lease",
            "lease_expiry",
            "lease_lock",
            "ownership_lease",
            "worktree_lease",
            "lease",
        }
    ),
    "mcp_transport": frozenset(
        {
            "mcp_transport",
            "consent_fence",
            "native_mcp",
            "mcp_bridge",
            "mcp_server",
            "mcp_protocol",
            "mcp_tool_transport",
            "mcp",
        }
    ),
    "quality_gates": frozenset(
        {
            "quality_gates",
            "quality_reflex",
            "quality_reflexes",
            "native_gate",
            "static_gate",
            "gate_runner",
            "five_gate",
        }
    ),
    "glob_disjointness": frozenset(
        {
            "glob_disjointness",
            "disjoint_globs",
            "file_ownership",
            "path_overlap",
            "disjointness_prover",
            "ownership_overlap",
            "glob_overlap",
            "speciation_overlap",
        }
    ),
    "capability_ledger": frozenset(
        {
            "capability_ledger",
            "effectiveness_ledger",
            "capability_radar",
            "null_work_gate",
            "consequence_chain",
        }
    ),
}

_TAG_TO_FAMILY: dict[str, str] = {}
for _family, _members in ABSTRACTION_EQUIVALENCE_FAMILIES.items():
    _TAG_TO_FAMILY[_family] = _family
    for _member in _members:
        _TAG_TO_FAMILY[_member] = _family


def utc_now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_utc(value: str | datetime) -> datetime:
    """Parse an ISO-8601 timestamp or datetime into a timezone-aware UTC datetime."""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def normalize_tag(tag: str) -> str:
    """Normalize an abstraction/domain tag for matching."""
    cleaned = re.sub(r"[^a-z0-9]+", "_", str(tag).strip().lower())
    return cleaned.strip("_")


def expand_abstraction_tags(tags: Iterable[str]) -> frozenset[str]:
    """Expand tags with canonical equivalence family names and sibling members."""
    expanded: set[str] = set()
    for raw in tags:
        norm = normalize_tag(raw)
        if not norm:
            continue
        expanded.add(norm)
        family = _TAG_TO_FAMILY.get(norm)
        if family:
            expanded.add(family)
            expanded.update(ABSTRACTION_EQUIVALENCE_FAMILIES[family])
    return frozenset(expanded)


def canonical_abstraction_families(tags: Iterable[str]) -> frozenset[str]:
    """Map tags to their canonical family names (or normalized tag if ungrouped)."""
    out: set[str] = set()
    for raw in tags:
        norm = normalize_tag(raw)
        if not norm:
            continue
        out.add(_TAG_TO_FAMILY.get(norm, norm))
    return frozenset(out)


def shared_abstraction_families(
    tags_a: Iterable[str], tags_b: Iterable[str]
) -> tuple[str, ...]:
    """Return sorted canonical abstraction families shared by two tag sets."""
    shared = canonical_abstraction_families(tags_a) & canonical_abstraction_families(tags_b)
    return tuple(sorted(shared))


def normalize_glob_path(pattern: str) -> str:
    """Normalize path separators and strip leading './'."""
    norm = str(pattern).replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    while "//" in norm:
        norm = norm.replace("//", "/")
    return norm


def _segment_to_regex(segment: str) -> str:
    """Convert a single path-segment glob into a regex string."""
    parts: list[str] = []
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if ch == "*":
            parts.append("[^/]*")
        elif ch == "?":
            parts.append("[^/]")
        elif ch == "[":
            j = segment.find("]", i + 1)
            if j == -1:
                parts.append(re.escape(ch))
            else:
                body = segment[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                parts.append(f"[{body}]")
                i = j
        else:
            parts.append(re.escape(ch))
        i += 1
    return "".join(parts)


def _split_literal_affixes(seg: str) -> tuple[str, str]:
    """Return literal prefix before first wildcard and literal suffix after last wildcard."""
    wild_chars = ("*", "?", "[")
    first = len(seg)
    last = -1
    for ch in wild_chars:
        pos = seg.find(ch)
        if pos != -1 and pos < first:
            first = pos
        rpos = seg.rfind(ch)
        if rpos > last:
            last = rpos
    if last == -1:
        return seg, seg
    prefix = seg[:first]
    # Find end of closing bracket if last wildcard is '['
    suffix_start = last + 1
    if seg[last] == "[":
        close = seg.find("]", last + 1)
        if close != -1:
            suffix_start = close + 1
    suffix = seg[suffix_start:]
    return prefix, suffix


def _segments_overlap(seg_a: str, seg_b: str) -> bool:
    """Return True if two non-'**' path segments can match a common string."""
    if seg_a == seg_b:
        return True
    wild_a = any(c in seg_a for c in "*?[")
    wild_b = any(c in seg_b for c in "*?[")
    if not wild_a and not wild_b:
        return False
    if wild_a and not wild_b:
        return re.fullmatch(_segment_to_regex(seg_a), seg_b) is not None
    if wild_b and not wild_a:
        return re.fullmatch(_segment_to_regex(seg_b), seg_a) is not None
    pref_a, suf_a = _split_literal_affixes(seg_a)
    pref_b, suf_b = _split_literal_affixes(seg_b)
    if pref_a and pref_b and not (pref_a.startswith(pref_b) or pref_b.startswith(pref_a)):
        return False
    if suf_a and suf_b and not (suf_a.endswith(suf_b) or suf_b.endswith(suf_a)):
        return False
    return True


def glob_patterns_overlap(pattern_a: str, pattern_b: str) -> bool:
    """Return True if two glob patterns (or paths) can match a common path."""
    norm_a = normalize_glob_path(pattern_a)
    norm_b = normalize_glob_path(pattern_b)
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    segs_a = norm_a.split("/")
    segs_b = norm_b.split("/")
    len_a, len_b = len(segs_a), len(segs_b)

    memo: dict[tuple[int, int], bool] = {}

    def _dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == len_a and j == len_b:
            memo[key] = True
            return True
        if i < len_a and segs_a[i] == "**":
            res = _dp(i + 1, j) or (j < len_b and _dp(i, j + 1))
            memo[key] = res
            return res
        if j < len_b and segs_b[j] == "**":
            res = _dp(i, j + 1) or (i < len_a and _dp(i + 1, j))
            memo[key] = res
            return res
        if i == len_a or j == len_b:
            memo[key] = False
            return False
        res = _segments_overlap(segs_a[i], segs_b[j]) and _dp(i + 1, j + 1)
        memo[key] = res
        return res

    return _dp(0, 0)


def globs_overlap(patterns_a: Iterable[str], patterns_b: Iterable[str]) -> bool:
    """Return True if any glob in ``patterns_a`` overlaps any glob in ``patterns_b``."""
    list_a = [p for p in patterns_a if str(p).strip()]
    list_b = [p for p in patterns_b if str(p).strip()]
    for pa in list_a:
        for pb in list_b:
            if glob_patterns_overlap(pa, pb):
                return True
    return False


def glob_prefix_key(pattern: str) -> str:
    """Return the first literal path segment for inverted glob indexing, or '*'."""
    norm = normalize_glob_path(pattern)
    if not norm:
        return "*"
    first_seg = norm.split("/", 1)[0]
    if any(ch in first_seg for ch in "*?["):
        return "*"
    return first_seg.lower()


def normalize_argv(cmd: str | Sequence[str]) -> list[str]:
    """Parse a command string or sequence into an argv list without using a shell."""
    if isinstance(cmd, (list, tuple)):
        return [str(part) for part in cmd if str(part)]
    text = str(cmd).strip()
    if not text:
        return []
    use_non_posix = os.name == "nt" or ("\\" in text and not text.startswith("/"))
    parts = shlex.split(text, posix=not use_non_posix)
    if use_non_posix:
        cleaned: list[str] = []
        for token in parts:
            if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
                cleaned.append(token[1:-1])
            else:
                cleaned.append(token)
        return cleaned
    return parts


def format_command(cmd: str | Sequence[str]) -> str:
    """Format a command string or argv tuple as a single-line readable string."""
    if isinstance(cmd, str):
        text = cmd
    else:
        rendered: list[str] = []
        for part in cmd:
            s = str(part)
            if any(ch.isspace() for ch in s):
                rendered.append(f'"{s}"')
            else:
                rendered.append(s)
        text = " ".join(rendered)
    return re.sub(r"[\r\n]+", " ", text).strip()


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _emit_epistemic_decision_effect(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    provenance: str = "live_execution",
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"epistemic:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def evaluate_effectiveness_gate(
    *,
    dry_run: bool,
    exposed: bool,
    decision_changed: bool,
    independent_outcome_verified: bool,
    net_benefit: float,
    emit_telemetry: bool = True,
) -> tuple[bool, str | None]:
    """Fail-closed effectiveness gate shared across epistemic modules."""
    if dry_run:
        effective, reason = False, "dry_run_only"
    elif not exposed:
        effective, reason = False, "not_exposed"
    elif not decision_changed:
        effective, reason = False, "unacted_ping"
    elif not independent_outcome_verified:
        effective, reason = False, "outcome_unverified"
    elif not _is_number(net_benefit) or not math.isfinite(float(net_benefit)) or float(net_benefit) <= 0.0:
        effective, reason = False, "non_positive_net_benefit"
    else:
        effective, reason = True, None
    if emit_telemetry:
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.reopen_triggers",
            action="evaluate_effectiveness_gate",
            consumer_id="epistemic_effectiveness_gate",
            activation_mechanism="direct_call",
            before="unverified_effect",
            after="EFFECTIVE" if effective else str(reason),
            receipt_id=f"gate:{'pass' if effective else reason}",
            effective=bool(effective),
            provenance="dry_run" if dry_run else "live_execution",
            detail={
                "dry_run": dry_run,
                "exposed": exposed,
                "decision_changed": decision_changed,
                "independent_outcome_verified": independent_outcome_verified,
                "reason": reason,
            },
        )
    return effective, reason


@dataclass(frozen=True)
class ReopenCondition:
    """A single measurable reopen predicate with optional preserved invariants."""

    dimension: str
    operator: str
    threshold: Any
    unit: str = ""
    metric_key: str = ""
    preserve_invariants: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.dimension not in VALID_DIMENSIONS:
            raise ValueError(
                f"Invalid dimension {self.dimension!r}; expected one of {sorted(VALID_DIMENSIONS)}"
            )
        if self.operator not in VALID_OPERATORS:
            raise ValueError(
                f"Invalid operator {self.operator!r}; expected one of {sorted(VALID_OPERATORS)}"
            )
        object.__setattr__(
            self,
            "preserve_invariants",
            tuple(str(inv).strip() for inv in self.preserve_invariants if str(inv).strip()),
        )

    def evaluate(
        self,
        metrics: dict[str, Any],
        preserved_invariants: Iterable[str] = (),
    ) -> tuple[bool, str]:
        """Evaluate this condition against evidence metrics and preserved invariants."""
        present_invs = {normalize_tag(inv) for inv in preserved_invariants if str(inv).strip()}
        for required in self.preserve_invariants:
            if normalize_tag(required) not in present_invs:
                return False, f"missing_invariant:{required}"

        key = self.metric_key or self.dimension
        if key not in metrics:
            return False, f"missing_metric:{key}"
        actual = metrics[key]
        op = self.operator
        thr = self.threshold

        if op in ("<", "<=", ">", ">="):
            if not _is_number(actual) or not _is_number(thr):
                return False, f"non_numeric_comparison:{key}"
            a_val = float(actual)
            t_val = float(thr)
            if not math.isfinite(a_val) or not math.isfinite(t_val):
                return False, f"non_finite_comparison:{key}"
            matched = (
                (op == "<" and a_val < t_val)
                or (op == "<=" and a_val <= t_val)
                or (op == ">" and a_val > t_val)
                or (op == ">=" and a_val >= t_val)
            )
            return matched, f"{key}:{a_val}{op}{t_val}" if matched else f"condition_not_met:{key}"

        if op == "==":
            if isinstance(actual, bool) != isinstance(thr, bool):
                return False, f"condition_not_met:{key}"
            matched = actual == thr
            return matched, f"{key}=={thr}" if matched else f"condition_not_met:{key}"

        if op == "!=":
            if isinstance(actual, bool) != isinstance(thr, bool):
                return True, f"{key}!={thr}"
            matched = actual != thr
            return matched, f"{key}!={thr}" if matched else f"condition_not_met:{key}"

        if op == "contains":
            if isinstance(actual, str):
                matched = str(thr) in actual
            elif isinstance(actual, Iterable) and not isinstance(actual, (bytes, bytearray)):
                matched = thr in actual
            else:
                matched = False
            return matched, f"{key}:contains:{thr}" if matched else f"condition_not_met:{key}"

        # op == "supersedes"
        norm_thr = normalize_tag(str(thr))
        if not norm_thr:
            return False, f"empty_threshold:{key}"
        if isinstance(actual, str):
            matched = normalize_tag(actual) == norm_thr
        elif isinstance(actual, Iterable) and not isinstance(actual, (bytes, bytearray)):
            matched = any(normalize_tag(str(item)) == norm_thr for item in actual)
        else:
            matched = False
        return matched, f"{key}:supersedes:{thr}" if matched else f"condition_not_met:{key}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension,
            "operator": self.operator,
            "threshold": self.threshold,
            "unit": self.unit,
            "metric_key": self.metric_key,
            "preserve_invariants": list(self.preserve_invariants),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReopenCondition:
        return cls(
            dimension=str(data["dimension"]),
            operator=str(data["operator"]),
            threshold=data["threshold"],
            unit=str(data.get("unit", "")),
            metric_key=str(data.get("metric_key", "")),
            preserve_invariants=tuple(data.get("preserve_invariants", ())),
        )


def _deserialize_cmd(raw: Any) -> str | tuple[str, ...]:
    if isinstance(raw, (list, tuple)):
        return tuple(str(part) for part in raw)
    return str(raw)


def _serialize_cmd(cmd: str | Sequence[str]) -> str | list[str]:
    if isinstance(cmd, (list, tuple)):
        return [str(part) for part in cmd]
    return str(cmd)


@dataclass
class ReopenTrigger:
    """Registered decision reopen trigger for an abandoned option."""

    decision_id: str
    abandoned_option: str
    reopen_conditions: tuple[ReopenCondition, ...]
    affected_globs: tuple[str, ...]
    runnable_probe_cmd: str | tuple[str, ...]
    expiry_utc: str
    chosen_option: str = ""
    rationale: str = ""
    abstraction_tags: tuple[str, ...] = ()
    language: str = "any"
    origin_lane: str = ""
    match_mode: str = "all"
    created_utc: str = field(default_factory=utc_now_iso)
    status: str = "open"
    reopened_utc: str | None = None
    retired_reason: str | None = None

    def __post_init__(self) -> None:
        if self.match_mode not in VALID_MATCH_MODES:
            raise ValueError(
                f"Invalid match_mode {self.match_mode!r}; expected one of {sorted(VALID_MATCH_MODES)}"
            )
        if self.status not in VALID_STATUSES:
            raise ValueError(
                f"Invalid status {self.status!r}; expected one of {sorted(VALID_STATUSES)}"
            )
        self.reopen_conditions = tuple(self.reopen_conditions)
        self.affected_globs = tuple(normalize_glob_path(g) for g in self.affected_globs if str(g).strip())
        self.abstraction_tags = tuple(str(t).strip() for t in self.abstraction_tags if str(t).strip())
        self.language = str(self.language or "any").strip().lower()
        if isinstance(self.runnable_probe_cmd, list):
            self.runnable_probe_cmd = tuple(str(p) for p in self.runnable_probe_cmd)
        # Validate timestamp parses cleanly.
        parse_utc(self.expiry_utc)
        parse_utc(self.created_utc)

    def is_expired(self, now_utc: str | datetime | None = None) -> bool:
        ref = parse_utc(now_utc if now_utc is not None else utc_now_iso())
        return ref > parse_utc(self.expiry_utc)

    def expanded_abstractions(self) -> frozenset[str]:
        return expand_abstraction_tags(self.abstraction_tags)

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "abandoned_option": self.abandoned_option,
            "reopen_conditions": [c.to_dict() for c in self.reopen_conditions],
            "affected_globs": list(self.affected_globs),
            "runnable_probe_cmd": _serialize_cmd(self.runnable_probe_cmd),
            "expiry_utc": self.expiry_utc,
            "chosen_option": self.chosen_option,
            "rationale": self.rationale,
            "abstraction_tags": list(self.abstraction_tags),
            "language": self.language,
            "origin_lane": self.origin_lane,
            "match_mode": self.match_mode,
            "created_utc": self.created_utc,
            "status": self.status,
            "reopened_utc": self.reopened_utc,
            "retired_reason": self.retired_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReopenTrigger:
        return cls(
            decision_id=str(data["decision_id"]),
            abandoned_option=str(data["abandoned_option"]),
            reopen_conditions=tuple(
                ReopenCondition.from_dict(item) for item in data.get("reopen_conditions", ())
            ),
            affected_globs=tuple(data.get("affected_globs", ())),
            runnable_probe_cmd=_deserialize_cmd(data.get("runnable_probe_cmd", "")),
            expiry_utc=str(data["expiry_utc"]),
            chosen_option=str(data.get("chosen_option", "")),
            rationale=str(data.get("rationale", "")),
            abstraction_tags=tuple(data.get("abstraction_tags", ())),
            language=str(data.get("language", "any")),
            origin_lane=str(data.get("origin_lane", "")),
            match_mode=str(data.get("match_mode", "all")),
            created_utc=str(data.get("created_utc", utc_now_iso())),
            status=str(data.get("status", "open")),
            reopened_utc=data.get("reopened_utc"),
            retired_reason=data.get("retired_reason"),
        )


@dataclass(frozen=True)
class CapabilityEvidence:
    """Measured capability evidence evaluated against open reopen triggers."""

    evidence_id: str
    metrics: dict[str, Any]
    affected_globs: tuple[str, ...] = ()
    abstraction_tags: tuple[str, ...] = ()
    preserved_invariants: tuple[str, ...] = ()
    language: str = "any"
    published_utc: str = field(default_factory=utc_now_iso)
    supersedes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "affected_globs",
            tuple(normalize_glob_path(g) for g in self.affected_globs if str(g).strip()),
        )
        object.__setattr__(
            self,
            "abstraction_tags",
            tuple(str(t).strip() for t in self.abstraction_tags if str(t).strip()),
        )
        object.__setattr__(
            self,
            "preserved_invariants",
            tuple(str(i).strip() for i in self.preserved_invariants if str(i).strip()),
        )
        object.__setattr__(
            self,
            "supersedes",
            tuple(str(s).strip() for s in self.supersedes if str(s).strip()),
        )
        object.__setattr__(self, "language", str(self.language or "any").strip().lower())


@dataclass(frozen=True)
class CrossLanguageDefect:
    """A confirmed defect in one language that may challenge peers in other languages."""

    defect_id: str
    language: str
    abstraction_tags: tuple[str, ...]
    summary: str
    repro_command: str | tuple[str, ...]
    source_globs: tuple[str, ...] = ()
    discovered_utc: str = field(default_factory=utc_now_iso)

    def __post_init__(self) -> None:
        object.__setattr__(self, "language", str(self.language or "any").strip().lower())
        object.__setattr__(
            self,
            "abstraction_tags",
            tuple(str(t).strip() for t in self.abstraction_tags if str(t).strip()),
        )
        object.__setattr__(
            self,
            "source_globs",
            tuple(normalize_glob_path(g) for g in self.source_globs if str(g).strip()),
        )
        if isinstance(self.repro_command, list):
            object.__setattr__(
                self, "repro_command", tuple(str(part) for part in self.repro_command)
            )


@dataclass(frozen=True)
class CrossLanguageChallenge:
    """Auto-generated ownership challenge targeting a different-language decision."""

    challenge_id: str
    source_defect_id: str
    source_language: str
    target_decision_id: str
    target_language: str
    target_lane: str
    shared_abstractions: tuple[str, ...]
    target_globs: tuple[str, ...]
    executable_challenge_cmd: str | tuple[str, ...]
    counterexample_summary: str
    expiry_utc: str
    created_utc: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "challenge_id": self.challenge_id,
            "source_defect_id": self.source_defect_id,
            "source_language": self.source_language,
            "target_decision_id": self.target_decision_id,
            "target_language": self.target_language,
            "target_lane": self.target_lane,
            "shared_abstractions": list(self.shared_abstractions),
            "target_globs": list(self.target_globs),
            "executable_challenge_cmd": _serialize_cmd(self.executable_challenge_cmd),
            "counterexample_summary": self.counterexample_summary,
            "expiry_utc": self.expiry_utc,
            "created_utc": self.created_utc,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CrossLanguageChallenge:
        return cls(
            challenge_id=str(data["challenge_id"]),
            source_defect_id=str(data["source_defect_id"]),
            source_language=str(data["source_language"]),
            target_decision_id=str(data["target_decision_id"]),
            target_language=str(data["target_language"]),
            target_lane=str(data["target_lane"]),
            shared_abstractions=tuple(data.get("shared_abstractions", ())),
            target_globs=tuple(data.get("target_globs", ())),
            executable_challenge_cmd=_deserialize_cmd(data.get("executable_challenge_cmd", "")),
            counterexample_summary=str(data["counterexample_summary"]),
            expiry_utc=str(data["expiry_utc"]),
            created_utc=str(data.get("created_utc", utc_now_iso())),
        )


@dataclass(frozen=True)
class ProbeExecutionResult:
    """Receipt from executing (or dry-run skipping) a probe command."""

    command: str
    argv: tuple[str, ...]
    executed: bool
    dry_run: bool
    exit_code: int | None
    stdout: str
    stderr: str
    elapsed_ms: float
    timed_out: bool = False
    error: str | None = None


@dataclass(frozen=True)
class TriggerEvaluationResult:
    """Outcome of evaluating one reopen trigger against one piece of evidence."""

    decision_id: str
    evidence_id: str
    matched: bool
    status: str
    reason: str
    condition_results: tuple[dict[str, Any], ...]
    glob_overlap: bool
    abstraction_overlap: tuple[str, ...]
    probe_result: ProbeExecutionResult | None = None
    effective: bool = False
    null_work_rejected_reason: str | None = None
    evaluated_utc: str = field(default_factory=utc_now_iso)


def run_probe_command(
    command: str | Sequence[str],
    *,
    dry_run: bool = False,
    timeout_s: float = 30.0,
    cwd: Path | str | None = None,
) -> ProbeExecutionResult:
    """Accept only 'lease-ownership AGE_SECONDS'. Never execute caller-provided code."""
    formatted = format_command(command)
    root = Path(__file__).resolve().parents[2]
    argv = ()
    try:
        tokens = tuple(command.split() if isinstance(command, str) else command)
        if (len(tokens) != 2 or tokens[0] != "lease-ownership"
                or not re.fullmatch(r"[0-9]{1,6}", tokens[1])):
            raise ValueError("unsupported_probe_or_arguments")
        workdir = Path(cwd) if cwd is not None else root
        if ".." in workdir.parts:
            raise ValueError("cwd_traversal")
        workdir = (root / workdir).resolve(strict=True)
        if not workdir.is_relative_to(root) or not workdir.is_dir():
            raise ValueError("invalid_probe_cwd")
        script = Path(__file__).with_name("_lease_probe.py").resolve(strict=True)
        if not script.is_relative_to(root):
            raise ValueError("invalid_probe_script")
        argv = (str(Path(sys.executable).resolve(strict=True)), "-I", "-S", "-B",
                str(script), tokens[1])
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        return ProbeExecutionResult(
            command=formatted, argv=(), executed=False, dry_run=dry_run, exit_code=None,
            stdout="", stderr="", elapsed_ms=0.0, error=str(exc),
        )
    if not _is_number(timeout_s) or not math.isfinite(float(timeout_s)) or float(timeout_s) <= 0.0:
        return ProbeExecutionResult(
            command=formatted, argv=(), executed=False, dry_run=dry_run, exit_code=None,
            stdout="", stderr="", elapsed_ms=0.0, error="invalid_timeout",
        )
    if dry_run:
        return ProbeExecutionResult(
            command=formatted, argv=argv, executed=False, dry_run=True, exit_code=None,
            stdout="", stderr="", elapsed_ms=0.0,
        )
    t0 = time.perf_counter()
    try:
        completed = subprocess.run(
            list(argv),
            shell=False,
            timeout=timeout_s,
            capture_output=True,
            text=True,
            check=False,
            cwd=str(workdir),
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return ProbeExecutionResult(
            command=formatted,
            argv=argv,
            executed=True,
            dry_run=False,
            exit_code=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
            elapsed_ms=elapsed_ms,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return ProbeExecutionResult(
            command=formatted,
            argv=argv,
            executed=True,
            dry_run=False,
            exit_code=None,
            stdout=(exc.stdout or "") if isinstance(exc.stdout, str) else "",
            stderr=(exc.stderr or "") if isinstance(exc.stderr, str) else "",
            elapsed_ms=elapsed_ms,
            timed_out=True,
            error="timeout",
        )
    except OSError as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return ProbeExecutionResult(
            command=formatted,
            argv=argv,
            executed=False,
            dry_run=False,
            exit_code=None,
            stdout="",
            stderr="",
            elapsed_ms=elapsed_ms,
            error=str(exc),
        )


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, sort_keys=True) + "\n")


def _reject_nonfinite(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant: {token}")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            rows.append(json.loads(stripped, parse_constant=_reject_nonfinite))
    return rows


class ReopenTriggerRegistry:
    """Append-only JSONL registry of decision reopen triggers and challenges."""

    def __init__(self, store_path: Path) -> None:
        self.store_path = Path(store_path)
        self._triggers: dict[str, ReopenTrigger] = {}
        self._challenges: list[CrossLanguageChallenge] = []
        self._evaluations: list[dict[str, Any]] = []
        self._affordance_unlocks: list[AffordanceUnlockEvent] = []
        self.reload()

    def reload(self) -> None:
        """Rebuild in-memory state by replaying the append-only JSONL log."""
        self._triggers = {}
        self._challenges = []
        self._evaluations = []
        self._affordance_unlocks = []
        for entry in _read_jsonl(self.store_path):
            event = entry.get("event")
            if event == "register":
                trig = ReopenTrigger.from_dict(entry["record"])
                self._triggers[trig.decision_id] = trig
            elif event == "expire":
                trig = self._triggers.get(str(entry["decision_id"]))
                if trig is not None and trig.status == "open":
                    trig.status = "expired"
            elif event == "retire":
                trig = self._triggers.get(str(entry["decision_id"]))
                if trig is not None:
                    trig.status = "retired"
                    trig.retired_reason = str(entry.get("reason", ""))
            elif event == "reopen":
                trig = self._triggers.get(str(entry["decision_id"]))
                if trig is not None and trig.status == "open":
                    trig.status = "reopened"
                    trig.reopened_utc = str(entry.get("reopened_utc", utc_now_iso()))
            elif event == "evaluation":
                self._evaluations.append(dict(entry.get("record", {})))
            elif event == "challenge":
                self._challenges.append(CrossLanguageChallenge.from_dict(entry["record"]))
            elif event == "affordance_unlock":
                raw_rec = entry.get("record")
                if not isinstance(raw_rec, dict) or not all(
                    isinstance(raw_rec.get(k), str) and raw_rec.get(k)
                    for k in ("event_id", "capability_id", "lane_id")
                ):
                    raise ValueError("malformed_affordance_unlock_record")
                self._affordance_unlocks.append(AffordanceUnlockEvent.from_dict(raw_rec))

    def register(self, trigger: ReopenTrigger) -> ReopenTrigger:
        """Register (or replace) a reopen trigger and persist to JSONL."""
        _append_jsonl(self.store_path, {"event": "register", "record": trigger.to_dict()})
        self._triggers[trigger.decision_id] = trigger
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.reopen_triggers",
            action="register",
            consumer_id="reopen_trigger_registry",
            activation_mechanism="direct_call",
            before="unregistered",
            after=f"registered:{trigger.decision_id}",
            receipt_id=trigger.decision_id,
            effective=True,
            ops_dir=self.store_path.parent,
            detail={
                "decision_id": trigger.decision_id,
                "language": trigger.language,
                "status": trigger.status,
            },
        )
        return trigger

    def get(self, decision_id: str) -> ReopenTrigger | None:
        return self._triggers.get(decision_id)

    def list_all(self) -> list[ReopenTrigger]:
        return list(self._triggers.values())

    def list_open(self, now_utc: str | datetime | None = None) -> list[ReopenTrigger]:
        """Return open, non-expired triggers as of ``now_utc``."""
        ref = now_utc if now_utc is not None else utc_now_iso()
        return [
            trig
            for trig in self._triggers.values()
            if trig.status == "open" and not trig.is_expired(ref)
        ]

    def list_challenges(self) -> list[CrossLanguageChallenge]:
        return list(self._challenges)

    def list_evaluations(self) -> list[dict[str, Any]]:
        return list(self._evaluations)

    def list_affordance_unlocks(self) -> list[AffordanceUnlockEvent]:
        return list(self._affordance_unlocks)

    def detect_affordance_unlocks(
        self,
        capability_cards: Sequence[Any],
        open_lanes: Sequence[Any],
        *,
        now_utc: str | datetime | None = None,
        ttl_seconds: float = 3600.0,
        persist: bool = False,
    ) -> list[AffordanceUnlockEvent]:
        """Surface mid-flight ``[AFFORDANCE_UNLOCK]`` alerts against matching open lanes.

        Unrelated lanes receive zero alerts. Emitted alerts are strictly single-line
        and fail-closed (``effective=False`` until a downstream decision actually changes
        and an independent outcome verifies positive benefit).
        """
        if not _is_number(ttl_seconds) or not math.isfinite(float(ttl_seconds)):
            raise ValueError(f"Invalid ttl_seconds: {ttl_seconds!r}")
        ref_dt = parse_utc(now_utc if now_utc is not None else utc_now_iso())
        emitted_iso = ref_dt.isoformat().replace("+00:00", "Z")
        expiry_iso = (ref_dt + timedelta(seconds=max(1.0, float(ttl_seconds)))).isoformat().replace(
            "+00:00", "Z"
        )
        open_triggers = self.list_open(ref_dt)
        cards = [_coerce_capability_card(c) for c in capability_cards]
        lanes = [_coerce_open_lane(lane) for lane in open_lanes]
        events: list[AffordanceUnlockEvent] = []
        seen_pairs: set[tuple[str, str]] = set()

        for lane in lanes:
            lane_id = lane["lane_id"]
            lane_domains = {normalize_tag(d) for d in lane["open_domains"] if normalize_tag(d)}
            lane_impls = {normalize_tag(i) for i in lane["active_implementations"] if normalize_tag(i)}
            lane_decisions = set(lane["open_decision_ids"])
            relevant_trigs = [
                trig
                for trig in open_triggers
                if (
                    trig.decision_id in lane_decisions
                    or (lane["open_files"] and trig.affected_globs and globs_overlap(trig.affected_globs, lane["open_files"]))
                    or bool(shared_abstraction_families(trig.abstraction_tags, lane["abstraction_tags"]))
                )
            ]
            for card in cards:
                cid = card["capability_id"]
                if not cid or (lane_id, cid) in seen_pairs:
                    continue
                reasons: list[str] = []
                trig_ids: list[str] = []
                for dom in card["affected_domains"]:
                    if normalize_tag(dom) in lane_domains:
                        reasons.append(f"domain:{dom}")
                for sup in card["supersedes"]:
                    if normalize_tag(sup) in lane_impls:
                        reasons.append(f"supersedes:{sup}")
                for fam in shared_abstraction_families(card["abstraction_tags"], lane["abstraction_tags"]):
                    reasons.append(f"abstraction:{fam}")
                if lane["open_files"] and card["affected_globs"]:
                    for fp in lane["open_files"]:
                        if globs_overlap(card["affected_globs"], (fp,)):
                            reasons.append(f"glob:{fp}")
                            break
                for trig in relevant_trigs:
                    if _card_dict_satisfies_trigger(card, trig):
                        trig_ids.append(trig.decision_id)
                        reasons.append(f"trigger:{trig.decision_id}")
                if not reasons:
                    continue
                seen_pairs.add((lane_id, cid))
                dedup_reasons = tuple(dict.fromkeys(reasons))
                dedup_trigs = tuple(dict.fromkeys(trig_ids))
                cmd = format_command(card["entry_command"])
                lat = card["measured_latency_ms"]
                lat_label = f"{lat:.3f}ms" if lat is not None else "n/a"
                alert = re.sub(
                    r"[\r\n]+",
                    " ",
                    f"[AFFORDANCE_UNLOCK] {cid} ({lat_label}) for {lane_id}: "
                    f"{','.join(dedup_reasons)} -> run: {cmd}",
                ).strip()
                digest = hashlib.sha256(f"{lane_id}|{cid}|{emitted_iso}".encode("utf-8")).hexdigest()[:12]
                evt = AffordanceUnlockEvent(
                    event_id=f"unlock-{digest}",
                    capability_id=cid,
                    lane_id=lane_id,
                    matched_reasons=dedup_reasons,
                    matched_trigger_ids=dedup_trigs,
                    runnable_command=cmd,
                    measured_latency_ms=lat,
                    one_line_alert=alert,
                    emitted_utc=emitted_iso,
                    expiry_utc=expiry_iso,
                    effective=False,
                )
                events.append(evt)
                if persist:
                    _append_jsonl(self.store_path, {"event": "affordance_unlock", "record": evt.to_dict()})
                    self._affordance_unlocks.append(evt)
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.reopen_triggers",
            action="detect_affordance_unlocks",
            consumer_id="open_lanes_affordance_alerts",
            activation_mechanism="direct_call",
            before=f"cards={len(cards)}:lanes={len(lanes)}",
            after=f"unlocks={len(events)}",
            receipt_id=f"unlocks:{len(events)}:{emitted_iso}",
            effective=False,
            ops_dir=self.store_path.parent,
            detail={
                "card_count": len(cards),
                "lane_count": len(lanes),
                "unlock_count": len(events),
                "persist": persist,
            },
        )
        return events

    def expire_stale(self, now_utc: str | datetime | None = None) -> list[ReopenTrigger]:
        """Mark open triggers past ``expiry_utc`` as expired and persist."""
        ref = now_utc if now_utc is not None else utc_now_iso()
        ref_iso = parse_utc(ref).isoformat().replace("+00:00", "Z")
        expired: list[ReopenTrigger] = []
        for trig in self._triggers.values():
            if trig.status == "open" and trig.is_expired(ref):
                trig.status = "expired"
                _append_jsonl(
                    self.store_path,
                    {"event": "expire", "decision_id": trig.decision_id, "now_utc": ref_iso},
                )
                expired.append(trig)
        return expired

    def retire(
        self,
        decision_id: str,
        reason: str,
        now_utc: str | datetime | None = None,
    ) -> ReopenTrigger:
        """Retire a trigger explicitly with a reason."""
        trig = self._triggers.get(decision_id)
        if trig is None:
            raise KeyError(f"Unknown decision_id: {decision_id}")
        ref_iso = parse_utc(now_utc if now_utc is not None else utc_now_iso()).isoformat().replace(
            "+00:00", "Z"
        )
        trig.status = "retired"
        trig.retired_reason = reason
        _append_jsonl(
            self.store_path,
            {
                "event": "retire",
                "decision_id": decision_id,
                "reason": reason,
                "now_utc": ref_iso,
            },
        )
        return trig

    def evaluate_evidence(
        self,
        evidence: CapabilityEvidence,
        *,
        now_utc: str | datetime | None = None,
        execute_probe: bool = False,
        dry_run: bool = False,
        decision_changed: bool = False,
        independent_outcome_verified: bool = False,
        net_benefit: float = 0.0,
        timeout_s: float = 30.0,
        cwd: Path | str | None = None,
    ) -> list[TriggerEvaluationResult]:
        """Evaluate capability evidence against triggers with fail-closed effectiveness."""
        eval_ref = now_utc if now_utc is not None else utc_now_iso()
        eval_iso = parse_utc(eval_ref).isoformat().replace("+00:00", "Z")
        metrics = dict(evidence.metrics)
        if evidence.supersedes and "supersedes" not in metrics:
            metrics["supersedes"] = list(evidence.supersedes)

        results: list[TriggerEvaluationResult] = []
        for trig in list(self._triggers.values()):
            if trig.status != "open":
                continue
            if trig.is_expired(eval_ref):
                res = TriggerEvaluationResult(
                    decision_id=trig.decision_id,
                    evidence_id=evidence.evidence_id,
                    matched=False,
                    status="expired",
                    reason="expired",
                    condition_results=(),
                    glob_overlap=False,
                    abstraction_overlap=(),
                    effective=False,
                    null_work_rejected_reason="trigger_expired",
                    evaluated_utc=eval_iso,
                )
                results.append(res)
                continue

            glob_hit = bool(
                trig.affected_globs
                and evidence.affected_globs
                and globs_overlap(trig.affected_globs, evidence.affected_globs)
            )
            abs_overlap = shared_abstraction_families(
                trig.abstraction_tags, evidence.abstraction_tags
            )
            lang_compatible = (
                trig.language == "any"
                or evidence.language == "any"
                or trig.language == evidence.language
                or bool(abs_overlap)
            )

            # Scope gate: if trigger specifies globs or tags, evidence must overlap at least one.
            scope_required = bool(trig.affected_globs or trig.abstraction_tags)
            scope_matched = (not scope_required) or glob_hit or bool(abs_overlap)
            if not scope_matched or not lang_compatible:
                continue

            cond_results: list[dict[str, Any]] = []
            for cond in trig.reopen_conditions:
                ok, reason = cond.evaluate(metrics, evidence.preserved_invariants)
                cond_results.append(
                    {
                        "dimension": cond.dimension,
                        "operator": cond.operator,
                        "threshold": cond.threshold,
                        "matched": ok,
                        "reason": reason,
                    }
                )

            if not cond_results:
                cond_matched = False
                overall_reason = "no_conditions"
            elif trig.match_mode == "all":
                cond_matched = all(item["matched"] for item in cond_results)
                overall_reason = (
                    "all_conditions_met"
                    if cond_matched
                    else next(item["reason"] for item in cond_results if not item["matched"])
                )
            else:
                cond_matched = any(item["matched"] for item in cond_results)
                overall_reason = (
                    next(item["reason"] for item in cond_results if item["matched"])
                    if cond_matched
                    else "no_condition_met"
                )

            probe_res: ProbeExecutionResult | None = None
            effective = False
            rejected_reason: str | None = None
            status_out = trig.status

            if cond_matched:
                if execute_probe:
                    probe_res = run_probe_command(
                        trig.runnable_probe_cmd,
                        dry_run=dry_run,
                        timeout_s=timeout_s,
                        cwd=cwd,
                    )
                effective, rejected_reason = evaluate_effectiveness_gate(
                    dry_run=dry_run,
                    exposed=True,
                    decision_changed=decision_changed,
                    independent_outcome_verified=independent_outcome_verified,
                    net_benefit=net_benefit,
                    emit_telemetry=False,
                )
                if not dry_run and probe_res is not None and (
                    not probe_res.executed or probe_res.exit_code != 0
                ):
                    effective = False
                    rejected_reason = overall_reason = "probe_failed"
                elif not dry_run:
                    trig.status = "reopened"
                    trig.reopened_utc = eval_iso
                    status_out = "reopened"
                    _append_jsonl(
                        self.store_path,
                        {
                            "event": "reopen",
                            "decision_id": trig.decision_id,
                            "evidence_id": evidence.evidence_id,
                            "reopened_utc": eval_iso,
                            "effective": effective,
                            "null_work_rejected_reason": rejected_reason,
                        },
                    )
            else:
                rejected_reason = "condition_not_met"

            eval_record = {
                "decision_id": trig.decision_id,
                "evidence_id": evidence.evidence_id,
                "matched": cond_matched,
                "status": status_out,
                "reason": overall_reason,
                "glob_overlap": glob_hit,
                "abstraction_overlap": list(abs_overlap),
                "effective": effective,
                "null_work_rejected_reason": rejected_reason,
                "evaluated_utc": eval_iso,
                "dry_run": dry_run,
            }
            _append_jsonl(self.store_path, {"event": "evaluation", "record": eval_record})
            self._evaluations.append(eval_record)

            results.append(
                TriggerEvaluationResult(
                    decision_id=trig.decision_id,
                    evidence_id=evidence.evidence_id,
                    matched=cond_matched,
                    status=status_out,
                    reason=overall_reason,
                    condition_results=tuple(cond_results),
                    glob_overlap=glob_hit,
                    abstraction_overlap=abs_overlap,
                    probe_result=probe_res,
                    effective=effective,
                    null_work_rejected_reason=rejected_reason,
                    evaluated_utc=eval_iso,
                )
            )

        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.reopen_triggers",
            action="evaluate_evidence",
            consumer_id=f"reopen_evidence:{evidence.evidence_id}",
            activation_mechanism="direct_call",
            before=f"evidence:{evidence.evidence_id}",
            after=f"matched={sum(r.matched for r in results)}:effective={sum(r.effective for r in results)}",
            receipt_id=evidence.evidence_id,
            effective=any(r.effective for r in results),
            provenance="dry_run" if dry_run else "live_execution",
            ops_dir=self.store_path.parent,
            detail={
                "evidence_id": evidence.evidence_id,
                "result_count": len(results),
                "matched_count": sum(r.matched for r in results),
                "effective_count": sum(r.effective for r in results),
                "dry_run": dry_run,
            },
        )
        return results

    def generate_cross_language_challenges(
        self,
        defect: CrossLanguageDefect,
        *,
        now_utc: str | datetime | None = None,
        default_ttl_days: int = 14,
    ) -> list[CrossLanguageChallenge]:
        """Generate executable challenges for different-language decisions sharing abstractions."""
        ref_dt = parse_utc(now_utc if now_utc is not None else defect.discovered_utc)
        ref_iso = ref_dt.isoformat().replace("+00:00", "Z")
        default_expiry_dt = ref_dt + timedelta(days=default_ttl_days)

        generated: list[CrossLanguageChallenge] = []
        for trig in self._triggers.values():
            if trig.status in ("retired", "expired") or trig.is_expired(ref_dt):
                continue
            # Require a genuinely different language to qualify as cross-language challenge.
            if trig.language == defect.language or trig.language == "any" or defect.language == "any":
                continue
            shared = shared_abstraction_families(defect.abstraction_tags, trig.abstraction_tags)
            if not shared:
                continue
            trig_expiry_dt = parse_utc(trig.expiry_utc)
            expiry_dt = min(trig_expiry_dt, default_expiry_dt)
            expiry_iso = expiry_dt.isoformat().replace("+00:00", "Z")
            digest = hashlib.sha256(
                f"{defect.defect_id}|{trig.decision_id}".encode("utf-8")
            ).hexdigest()[:12]
            cmd = trig.runnable_probe_cmd if format_command(trig.runnable_probe_cmd) else defect.repro_command
            summary = (
                f"{defect.language} defect {defect.defect_id} ({defect.summary}) challenges "
                f"{trig.language} decision {trig.decision_id} via shared abstractions "
                f"{', '.join(shared)}"
            )
            challenge = CrossLanguageChallenge(
                challenge_id=f"xlang-{digest}",
                source_defect_id=defect.defect_id,
                source_language=defect.language,
                target_decision_id=trig.decision_id,
                target_language=trig.language,
                target_lane=trig.origin_lane,
                shared_abstractions=shared,
                target_globs=trig.affected_globs,
                executable_challenge_cmd=cmd,
                counterexample_summary=summary,
                expiry_utc=expiry_iso,
                created_utc=ref_iso,
            )
            _append_jsonl(self.store_path, {"event": "challenge", "record": challenge.to_dict()})
            self._challenges.append(challenge)
            generated.append(challenge)
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.reopen_triggers",
            action="generate_cross_language_challenges",
            consumer_id=f"xlang_defect:{defect.defect_id}",
            activation_mechanism="direct_call",
            before=f"defect:{defect.defect_id}",
            after=f"challenges={len(generated)}",
            receipt_id=defect.defect_id,
            effective=bool(generated),
            ops_dir=self.store_path.parent,
            detail={
                "defect_id": defect.defect_id,
                "source_language": defect.language,
                "challenge_count": len(generated),
            },
        )
        return generated


_DURATION_RE = re.compile(
    r"(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>ms|msec|milliseconds?|s|sec|seconds?|m|min|minutes?|h|hr|hours?)\b",
    re.IGNORECASE,
)
_SKIPPED_RE = re.compile(
    r"(?:skipped|deferred|avoided|dropped)\s+(?P<opt>.+?)\s+(?:because|since|as|due to)\b",
    re.IGNORECASE,
)
_COST_RE = re.compile(
    r"(?:\$(?P<usd>\d+(?:\.\d+)?)|(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>usd|dollars?|tokens?|credits?))\b",
    re.IGNORECASE,
)
_MISSING_CAP_RE = re.compile(
    r"(?:didn'?t|did\s+not|does\s+not|doesn'?t)\s+exist|unavailable|not\s+available|missing\s+native",
    re.IGNORECASE,
)


def _duration_to_ms(value: float, unit: str) -> float:
    u = unit.lower()
    if u.startswith("ms"):
        return value
    if u.startswith("h"):
        return value * 3_600_000.0
    if u.startswith("m"):
        return value * 60_000.0
    return value * 1_000.0


def _infer_tags_from_text(text: str) -> tuple[str, ...]:
    lower = text.lower()
    inferred: list[str] = []
    if "gate" in lower or "reflex" in lower:
        inferred.append("quality_gates")
    if "lease" in lower:
        inferred.append("lease_ownership")
    if "mcp" in lower or "consent" in lower:
        inferred.append("mcp_transport")
    if "disjoint" in lower or "glob" in lower or "overlap" in lower:
        inferred.append("glob_disjointness")
    return tuple(inferred)


def extract_reopen_trigger_from_decision(
    decision_id: str,
    rationale: str,
    *,
    abandoned_option: str = "",
    chosen_option: str = "",
    affected_globs: Sequence[str] = (),
    runnable_probe_cmd: str | Sequence[str] = "",
    expiry_utc: str | None = None,
    default_ttl_days: int = 30,
    abstraction_tags: Sequence[str] = (),
    language: str = "any",
    origin_lane: str = "",
    now_utc: str | datetime | None = None,
) -> ReopenTrigger | None:
    """Parse a decision rationale into a structured ``ReopenTrigger`` when possible."""
    ref_dt = parse_utc(now_utc if now_utc is not None else utc_now_iso())
    exp = expiry_utc or (ref_dt + timedelta(days=default_ttl_days)).isoformat().replace(
        "+00:00", "Z"
    )

    conditions: list[ReopenCondition] = []

    dur_match = _DURATION_RE.search(rationale)
    if dur_match:
        raw_val = float(dur_match.group("val"))
        unit = dur_match.group("unit")
        threshold_ms = _duration_to_ms(raw_val, unit)
        conditions.append(
            ReopenCondition(
                dimension="latency",
                operator="<",
                threshold=threshold_ms,
                unit="ms",
                metric_key="latency_ms",
            )
        )

    cost_match = _COST_RE.search(rationale)
    if cost_match:
        if cost_match.group("usd") is not None:
            conditions.append(
                ReopenCondition(
                    dimension="cost",
                    operator="<",
                    threshold=float(cost_match.group("usd")),
                    unit="usd",
                    metric_key="cost_usd",
                )
            )
        else:
            unit = cost_match.group("unit").lower()
            conditions.append(
                ReopenCondition(
                    dimension="cost",
                    operator="<",
                    threshold=float(cost_match.group("val")),
                    unit=unit,
                    metric_key=f"cost_{normalize_tag(unit)}",
                )
            )

    if _MISSING_CAP_RE.search(rationale):
        conditions.append(
            ReopenCondition(
                dimension="evidence",
                operator="supersedes",
                threshold=chosen_option or "current_impl",
                unit="capability",
                metric_key="supersedes",
            )
        )

    if not conditions:
        return None

    inferred_opt = abandoned_option.strip()
    if not inferred_opt:
        skipped = _SKIPPED_RE.search(rationale)
        if skipped:
            inferred_opt = skipped.group("opt").strip()
        else:
            inferred_opt = f"alternative_to_{decision_id}"

    tags = tuple(dict.fromkeys([*abstraction_tags, *_infer_tags_from_text(rationale)]))
    return ReopenTrigger(
        decision_id=decision_id,
        abandoned_option=inferred_opt,
        reopen_conditions=tuple(conditions),
        affected_globs=tuple(affected_globs),
        runnable_probe_cmd=runnable_probe_cmd,
        expiry_utc=exp,
        chosen_option=chosen_option,
        rationale=rationale,
        abstraction_tags=tags,
        language=language,
        origin_lane=origin_lane,
        match_mode="any" if len(conditions) > 1 else "all",
        created_utc=ref_dt.isoformat().replace("+00:00", "Z"),
    )


def run_null_work_falsification_probe(store_dir: Path) -> dict[str, Any]:
    """Verify dry-runs, unacted pings, unverified/zero-benefit outcomes, and expiry never earn effective=True."""
    store_dir = Path(store_dir)
    store_dir.mkdir(parents=True, exist_ok=True)
    registry = ReopenTriggerRegistry(store_dir / "reopen_triggers_null_probe.jsonl")

    base_time = "2026-12-25T12:00:00Z"
    expiry_time = "2026-12-26T12:00:00Z"
    after_expiry = "2026-12-27T12:00:00Z"

    trigger = ReopenTrigger(
        decision_id="null-probe-dec",
        abandoned_option="native-gate",
        reopen_conditions=(
            ReopenCondition(
                dimension="latency",
                operator="<",
                threshold=10.0,
                unit="ms",
                metric_key="latency_ms",
            ),
        ),
        affected_globs=("fractalpus/gates/*.py",),
        runnable_probe_cmd=("lease-ownership", "59"),
        expiry_utc=expiry_time,
        abstraction_tags=("quality_gates",),
        language="python",
        origin_lane="probe-lane",
        created_utc=base_time,
    )
    registry.register(trigger)

    evidence = CapabilityEvidence(
        evidence_id="null-probe-ev",
        metrics={"latency_ms": 0.5},
        affected_globs=("fractalpus/gates/check.py",),
        abstraction_tags=("quality_gates",),
        language="python",
        published_utc=base_time,
    )

    cases: list[dict[str, Any]] = []
    effective_count = 0

    def _record_case(name: str, res_list: list[TriggerEvaluationResult], expected_reason: str) -> None:
        nonlocal effective_count
        assert len(res_list) == 1
        res = res_list[0]
        if res.effective:
            effective_count += 1
        cases.append(
            {
                "case": name,
                "effective": res.effective,
                "matched": res.matched,
                "reason": res.null_work_rejected_reason,
                "expected_reason": expected_reason,
                "probe_executed": bool(res.probe_result and res.probe_result.executed),
                "ok": (not res.effective) and res.null_work_rejected_reason == expected_reason,
            }
        )

    # 1. Synthetic dry-run must never run probe, reopen trigger, or credit effectiveness.
    r_dry = registry.evaluate_evidence(
        evidence,
        now_utc=base_time,
        execute_probe=True,
        dry_run=True,
        decision_changed=True,
        independent_outcome_verified=True,
        net_benefit=10.0,
    )
    _record_case("dry_run", r_dry, "dry_run_only")
    assert r_dry[0].probe_result is not None and not r_dry[0].probe_result.executed
    assert registry.get("null-probe-dec").status == "open"  # type: ignore[union-attr]

    # 2. Unacted match (decision_changed=False) on a fresh trigger.
    for case_name, kwargs, expected_reason in (
        (
            "unacted_ping",
            {"decision_changed": False, "independent_outcome_verified": True, "net_benefit": 10.0},
            "unacted_ping",
        ),
        (
            "outcome_unverified",
            {"decision_changed": True, "independent_outcome_verified": False, "net_benefit": 10.0},
            "outcome_unverified",
        ),
        (
            "non_positive_net_benefit",
            {"decision_changed": True, "independent_outcome_verified": True, "net_benefit": 0.0},
            "non_positive_net_benefit",
        ),
    ):
        fresh = ReopenTrigger.from_dict(
            {**trigger.to_dict(), "decision_id": f"null-probe-{case_name}", "status": "open"}
        )
        fresh_reg = ReopenTriggerRegistry(store_dir / f"reopen_null_{case_name}.jsonl")
        fresh_reg.register(fresh)
        out = fresh_reg.evaluate_evidence(evidence, now_utc=base_time, dry_run=False, **kwargs)
        _record_case(case_name, out, expected_reason)

    # 3. Expired trigger must never fire.
    exp_reg = ReopenTriggerRegistry(store_dir / "reopen_null_expired.jsonl")
    exp_reg.register(ReopenTrigger.from_dict({**trigger.to_dict(), "decision_id": "null-probe-expired"}))
    r_exp = exp_reg.evaluate_evidence(
        evidence,
        now_utc=after_expiry,
        decision_changed=True,
        independent_outcome_verified=True,
        net_benefit=10.0,
    )
    _record_case("expired_trigger", r_exp, "trigger_expired")

    passed = effective_count == 0 and all(item["ok"] for item in cases)
    return {
        "module": "reopen_triggers",
        "passed": passed,
        "effective_count": effective_count,
        "cases": cases,
    }


@dataclass(frozen=True)
class AffordanceUnlockEvent:
    """Mid-flight ``[AFFORDANCE_UNLOCK]`` notification for a matching open lane."""

    event_id: str
    capability_id: str
    lane_id: str
    matched_reasons: tuple[str, ...] = ()
    matched_trigger_ids: tuple[str, ...] = ()
    runnable_command: str = ""
    measured_latency_ms: float | None = None
    one_line_alert: str = ""
    emitted_utc: str = field(default_factory=utc_now_iso)
    expiry_utc: str = ""
    tag: str = "[AFFORDANCE_UNLOCK]"
    effective: bool = False

    def __post_init__(self) -> None:
        if "\n" in self.one_line_alert or "\r" in self.one_line_alert:
            raise ValueError("AffordanceUnlockEvent.one_line_alert must be single-line")

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "tag": self.tag,
            "capability_id": self.capability_id,
            "lane_id": self.lane_id,
            "matched_reasons": list(self.matched_reasons),
            "matched_trigger_ids": list(self.matched_trigger_ids),
            "runnable_command": self.runnable_command,
            "measured_latency_ms": self.measured_latency_ms,
            "one_line_alert": self.one_line_alert,
            "emitted_utc": self.emitted_utc,
            "expiry_utc": self.expiry_utc,
            "effective": False,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AffordanceUnlockEvent:
        raw_lat = data.get("measured_latency_ms")
        lat = (
            float(raw_lat)
            if isinstance(raw_lat, (int, float)) and not isinstance(raw_lat, bool) and math.isfinite(float(raw_lat))
            else None
        )
        return cls(
            event_id=str(data["event_id"]),
            capability_id=str(data["capability_id"]),
            lane_id=str(data["lane_id"]),
            matched_reasons=tuple(data.get("matched_reasons", ())),
            matched_trigger_ids=tuple(data.get("matched_trigger_ids", ())),
            runnable_command=str(data.get("runnable_command", "")),
            measured_latency_ms=lat,
            one_line_alert=str(data.get("one_line_alert", "")),
            emitted_utc=str(data.get("emitted_utc", utc_now_iso())),
            expiry_utc=str(data.get("expiry_utc", "")),
            tag=str(data.get("tag", "[AFFORDANCE_UNLOCK]")),
            effective=False,
        )


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _coerce_capability_card(raw: Any) -> dict[str, Any]:
    extra = dict(_get_field(raw, "extra_metrics", None) or {})
    raw_lat = _get_field(raw, "measured_latency_ms", None)
    lat: float | None = (
        float(raw_lat)
        if isinstance(raw_lat, (int, float)) and not isinstance(raw_lat, bool) and math.isfinite(float(raw_lat))
        else None
    )
    supersedes = tuple(str(s).strip() for s in (_get_field(raw, "supersedes", ()) or ()) if str(s).strip())
    metrics = dict(extra)
    if lat is not None:
        metrics.setdefault("latency_ms", lat)
    if supersedes and "supersedes" not in metrics:
        metrics["supersedes"] = list(supersedes)
    return {
        "capability_id": str(_get_field(raw, "capability_id", "") or "").strip(),
        "measured_latency_ms": lat,
        "entry_command": _get_field(raw, "entry_command", ""),
        "affected_domains": tuple(str(d).strip() for d in (_get_field(raw, "affected_domains", ()) or ()) if str(d).strip()),
        "supersedes": supersedes,
        "affected_globs": tuple(normalize_glob_path(g) for g in (_get_field(raw, "affected_globs", ()) or ()) if str(g).strip()),
        "abstraction_tags": tuple(str(t).strip() for t in (_get_field(raw, "abstraction_tags", ()) or ()) if str(t).strip()),
        "preserved_invariants": tuple(str(i).strip() for i in (_get_field(raw, "preserved_invariants", ()) or ()) if str(i).strip()),
        "metrics": metrics,
    }


def _coerce_open_lane(raw: Any) -> dict[str, Any]:
    return {
        "lane_id": str(_get_field(raw, "lane_id", "") or "").strip(),
        "open_files": tuple(normalize_glob_path(f) for f in (_get_field(raw, "open_files", ()) or ()) if str(f).strip()),
        "open_domains": tuple(str(d).strip() for d in (_get_field(raw, "open_domains", ()) or ()) if str(d).strip()),
        "abstraction_tags": tuple(str(t).strip() for t in (_get_field(raw, "abstraction_tags", ()) or ()) if str(t).strip()),
        "open_decision_ids": tuple(str(i).strip() for i in (_get_field(raw, "open_decision_ids", ()) or ()) if str(i).strip()),
        "active_implementations": tuple(str(i).strip() for i in (_get_field(raw, "active_implementations", ()) or ()) if str(i).strip()),
    }


def _card_dict_satisfies_trigger(card: dict[str, Any], trigger: ReopenTrigger) -> bool:
    # Require explicit scope overlap so an untagged/unglobbed decision never matches unrelated tools.
    in_scope = False
    if trigger.affected_globs and card["affected_globs"] and globs_overlap(trigger.affected_globs, card["affected_globs"]):
        in_scope = True
    elif trigger.abstraction_tags and card["abstraction_tags"] and shared_abstraction_families(trigger.abstraction_tags, card["abstraction_tags"]):
        in_scope = True
    elif trigger.chosen_option and card["supersedes"]:
        chosen = normalize_tag(trigger.chosen_option)
        in_scope = any(normalize_tag(sup) == chosen for sup in card["supersedes"])
    if not in_scope or not trigger.reopen_conditions:
        return False
    checks = [cond.evaluate(card["metrics"], card["preserved_invariants"])[0] for cond in trigger.reopen_conditions]
    return all(checks) if trigger.match_mode == "all" else any(checks)


def detect_affordance_unlocks(
    store_path: Path | str,
    capability_cards: Sequence[Any],
    open_lanes: Sequence[Any],
    *,
    now_utc: str | datetime | None = None,
    ttl_seconds: float = 3600.0,
    persist: bool = False,
) -> list[AffordanceUnlockEvent]:
    """Load ``store_path`` and surface mid-flight ``[AFFORDANCE_UNLOCK]`` alerts."""
    registry = ReopenTriggerRegistry(Path(store_path))
    return registry.detect_affordance_unlocks(
        capability_cards,
        open_lanes,
        now_utc=now_utc,
        ttl_seconds=ttl_seconds,
        persist=persist,
    )
