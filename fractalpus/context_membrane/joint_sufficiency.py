"""Consumer-Specific Context Membrane & Joint-Sufficiency Projection (#2703, #3126).

Pure Python 3.10+ standard library. Projects raw tool logs, conversation
histories, or structured ``EvidenceShard`` sets into consumer-tailored,
contradiction-preserving membranes while enforcing SS-09..SS-11
joint-sufficiency decisions (``act`` | ``hold`` | ``escalate``).

Exposes ``assemble_consumer_membrane(...)`` as a single-line drop-in entrypoint
for ``bus/launch``, ``slim_membrane_pipeline_cell``, and ``SessionStart`` hooks.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import os
import re
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.context_membrane.sleep_briefing_fademem import (
    FadeMemScarManager,
    SleepBriefingStore,
)
from fractalpus.humanizer.communication_profile import (
    extract_locked_receipts,
    verify_locked_receipts,
)

CONSUMER_ROLES: tuple[str, ...] = (
    "l0_strategy",
    "cos_merge",
    "skeptic_audit",
    "builder_debug",
)

EXTENDED_CONSUMER_ROLES: tuple[str, ...] = (
    *CONSUMER_ROLES,
    "architect",
    "builder",
    "verifier",
)

ROLE_ALIASES: dict[str, str] = {
    "l0": "l0_strategy",
    "l0_strategy": "l0_strategy",
    "strategy": "l0_strategy",
    "cos": "cos_merge",
    "cos_merge": "cos_merge",
    "chief_of_staff": "cos_merge",
    "merge": "cos_merge",
    "skeptic": "skeptic_audit",
    "skeptic_audit": "skeptic_audit",
    "audit": "skeptic_audit",
    "builder_debug": "builder_debug",
    "debug": "builder_debug",
    "architect": "architect",
    "l3_architect": "architect",
    "design": "architect",
    "builder": "builder",
    "worker": "builder",
    "author": "builder",
    "implementer": "builder",
    "verifier": "verifier",
    "reviewer": "verifier",
    "qa": "verifier",
    "tester": "verifier",
}

# Config-driven budgets (16KB-32KB default envelope; no artificial 4,096B choke).
DEFAULT_MEMBRANE_MAX_BYTES: int = 16384
DEFAULT_ROLE_BUDGET_BYTES: dict[str, int] = {
    "l0_strategy": 16384,
    "cos_merge": 16384,
    "skeptic_audit": 24576,
    "builder_debug": 24576,
    "architect": 20480,
    "builder": 24576,
    "verifier": 24576,
}
MIN_MEMBRANE_BUDGET_BYTES: int = 128

CANONICAL_COUPLING_PAIRS: tuple[tuple[str, str], ...] = (
    ("interface_def", "caller_site"),
    ("failing_assertion", "fixture_setup"),
    ("pr_diff", "ci_failure"),
    ("requirement", "exception"),
)

_PARTNER_KIND: dict[str, str] = {}
for _a, _b in CANONICAL_COUPLING_PAIRS:
    _PARTNER_KIND[_a] = _b
    _PARTNER_KIND[_b] = _a

_CONSTRAINT_KINDS: frozenset[str] = frozenset({"requirement", "invariant", "scar"})
_CONTRADICTION_KINDS: frozenset[str] = frozenset({"exception", "disproving_experiment", "refutation"})
_HIGH_PRIORITY_KINDS: frozenset[str] = _CONSTRAINT_KINDS | _CONTRADICTION_KINDS | frozenset(
    {"ci_failure", "failing_assertion", "receipt"}
)

_ROLE_PREFERRED_KINDS: dict[str, tuple[str, ...]] = {
    "l0_strategy": (
        "receipt",
        "requirement",
        "disproving_experiment",
        "refutation",
        "ci_failure",
        "exception",
        "scar",
    ),
    "cos_merge": (
        "pr_diff",
        "ci_failure",
        "receipt",
        "exception",
        "refutation",
        "requirement",
        "scar",
    ),
    "skeptic_audit": (
        "failing_assertion",
        "disproving_experiment",
        "refutation",
        "exception",
        "requirement",
        "receipt",
        "scar",
    ),
    "builder_debug": (
        "failing_assertion",
        "fixture_setup",
        "interface_def",
        "caller_site",
        "exception",
        "refutation",
        "requirement",
        "scar",
        "receipt",
    ),
    "architect": (
        "requirement",
        "interface_def",
        "disproving_experiment",
        "refutation",
        "exception",
        "scar",
        "caller_site",
        "receipt",
    ),
    "builder": (
        "failing_assertion",
        "fixture_setup",
        "interface_def",
        "caller_site",
        "exception",
        "refutation",
        "scar",
        "requirement",
        "pr_diff",
        "receipt",
    ),
    "verifier": (
        "disproving_experiment",
        "refutation",
        "failing_assertion",
        "ci_failure",
        "exception",
        "requirement",
        "scar",
        "pr_diff",
        "receipt",
    ),
}

_ROLE_HEADERS: dict[str, str] = {
    "l0_strategy": "[MEMBRANE:l0_strategy] Strategic outcome, receipts & cross-cone risks",
    "cos_merge": "[MEMBRANE:cos_merge] Merge readiness, PR diff & CI receipts",
    "skeptic_audit": "[MEMBRANE:skeptic_audit] Disproving evidence, failing assertions & claim audit",
    "builder_debug": "[MEMBRANE:builder_debug] Coupled failure trace, fixtures & interface/caller sites",
    "architect": "[MEMBRANE:architect] System invariants, interface contracts, exceptions & refutations",
    "builder": "[MEMBRANE:builder] Actionable implementation constraints, coupled failures, fixtures & scars",
    "verifier": "[MEMBRANE:verifier] Falsification matrix, refutations, distant exceptions & CI proofs",
}

_FAILING_RE = re.compile(
    r"(?:AssertionError|FAILED\s+|Traceback \(most recent call last\)|^E\s{2,}|assert\s+)",
)
_FIXTURE_RE = re.compile(
    r"(?:@pytest\.fixture|def\s+setUp|conftest\.py|fixture\b)",
    re.IGNORECASE,
)
_INTERFACE_RE = re.compile(r"^\s*(?:async\s+def|def|class|interface|protocol)\s+[A-Za-z_]")
_CALLER_RE = re.compile(r'(?:File "[^"]+", line \d+|called from|caller:|->\s*[A-Za-z_])')
_PR_DIFF_RE = re.compile(r"^(?:diff --git|\+\+\+ b/|--- a/|@@ )")
_CI_FAIL_RE = re.compile(
    r"(?:ci\s+fail|check\s+failed|workflow\s+failed|"
    r"(?:exit_code|returncode)=(?:-[1-9]\d*|[1-9]\d*)\b|"
    r"exit\s+code[:\s]+(?:-[1-9]\d*|[1-9]\d*)\b)",
    re.IGNORECASE,
)
_EXCEPTION_RE = re.compile(r"\b[A-Z][A-Za-z0-9_]*(?:Error|Exception)\b:")
_EXCEPTION_CLAUSE_RE = re.compile(
    r"(?:\bexception\b|\bexcept\s+when\b|\bexemption\b|\bexempt\b|\bcarve[- ]out\b|"
    r"\boverride[:\s]|\bcaveat[:\s]|\bunless\b)",
    re.IGNORECASE,
)
_DISPROVING_RE = re.compile(r"(?:disprov|counterexample|falsif|contradict)", re.IGNORECASE)
_REFUTATION_RE = re.compile(r"(?:\brefut(?:e|ed|es|ation)\b|\binvalidat(?:e|ed|es)\b|\bretract(?:ed)?\b|\bsupersed(?:e|ed|es)\b)", re.IGNORECASE)
_REQUIREMENT_RE = re.compile(r"(?:requirement|invariant|MUST(?:\s+NOT)?\b|SHALL(?:\s+NOT)?\b|contract|mandatory)", re.IGNORECASE)
_SCAR_RE = re.compile(r"(?:\[?scar-[a-z0-9_-]+\]?|\bactive\s+scar\b)", re.IGNORECASE)
_PATH_TOKEN_RE = re.compile(r"(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+")
_WORD_RE = re.compile(r"[a-z0-9_]{3,}", re.IGNORECASE)


@dataclass(frozen=True)
class EvidenceShard:
    """Atomic unit of evidence with coupling and causal-cone provenance."""

    shard_id: str
    kind: str
    text: str
    source_path: str = ""
    line_range: str = ""
    coupled_with: tuple[str, ...] = ()
    cone_id: str = "local"
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ContextMembraneReceiptV1:
    """Structured receipt proving Context Membrane compression and preservation."""

    schema_version: str = "ContextMembraneReceiptV1"
    consumer_role: str = "builder_debug"
    consumer_level: str = ""
    task_family: str = ""
    owned_globs: tuple[str, ...] = ()
    decision: str = "act"
    original_bytes: int = 0
    projected_bytes: int = 0
    bytes_saved: int = 0
    original_tokens_est: int = 0
    projected_tokens_est: int = 0
    token_reduction_pct: float = 0.0
    total_contradictions: int = 0
    contradictions_preserved: int = 0
    total_distant_constraints: int = 0
    distant_constraints_preserved: int = 0
    preservation_rate_pct: float = 100.0
    active_scars_preserved: int = 0
    receipts_preserved: bool = True
    budget_bytes: int = DEFAULT_MEMBRANE_MAX_BYTES
    scoring_mode: str = "deterministic_structural"
    jev_model: str = HOSTED_JEV_MODEL_ID
    jev_scored_count: int = 0
    jev_live_verified: bool = False
    jev_receipt_id: str | None = None
    jev_cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "consumer_role": self.consumer_role,
            "consumer_level": self.consumer_level,
            "task_family": self.task_family,
            "owned_globs": list(self.owned_globs),
            "decision": self.decision,
            "original_bytes": self.original_bytes,
            "projected_bytes": self.projected_bytes,
            "bytes_saved": self.bytes_saved,
            "original_tokens_est": self.original_tokens_est,
            "projected_tokens_est": self.projected_tokens_est,
            "token_reduction_pct": self.token_reduction_pct,
            "total_contradictions": self.total_contradictions,
            "contradictions_preserved": self.contradictions_preserved,
            "total_distant_constraints": self.total_distant_constraints,
            "distant_constraints_preserved": self.distant_constraints_preserved,
            "preservation_rate_pct": self.preservation_rate_pct,
            "active_scars_preserved": self.active_scars_preserved,
            "receipts_preserved": self.receipts_preserved,
            "budget_bytes": self.budget_bytes,
            "scoring_mode": self.scoring_mode,
            "jev_model": self.jev_model,
            "jev_scored_count": self.jev_scored_count,
            "jev_live_verified": self.jev_live_verified,
            "jev_receipt_id": self.jev_receipt_id,
            "jev_cost_usd": self.jev_cost_usd,
        }


@dataclass(frozen=True)
class MembraneProjection:
    """Consumer-tailored projection with SS-09..SS-11 joint-sufficiency decision."""

    consumer_role: str
    decision: str
    projected_text: str
    included_shard_ids: tuple[str, ...]
    missing_coupled_shards: tuple[str, ...]
    cross_cone_conflicts: tuple[str, ...]
    pull_hints: tuple[str, ...]
    original_bytes: int
    projected_bytes: int
    bytes_saved: int
    compression_ratio: float
    receipts_preserved: bool
    receipt: ContextMembraneReceiptV1 | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "consumer_role": self.consumer_role,
            "decision": self.decision,
            "projected_text": self.projected_text,
            "included_shard_ids": list(self.included_shard_ids),
            "missing_coupled_shards": list(self.missing_coupled_shards),
            "cross_cone_conflicts": list(self.cross_cone_conflicts),
            "pull_hints": list(self.pull_hints),
            "original_bytes": self.original_bytes,
            "projected_bytes": self.projected_bytes,
            "bytes_saved": self.bytes_saved,
            "compression_ratio": self.compression_ratio,
            "receipts_preserved": self.receipts_preserved,
        }
        if self.receipt is not None:
            payload["receipt"] = self.receipt.to_dict()
        return payload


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


def _normalize_consumer_role(consumer_role: str, *, level: str = "") -> str:
    raw = str(consumer_role or "").strip().lower()
    if raw in ROLE_ALIASES:
        return ROLE_ALIASES[raw]
    if raw in EXTENDED_CONSUMER_ROLES:
        return raw
    lvl = str(level or "").strip().upper()
    if lvl == "L0":
        return "l0_strategy"
    if lvl in {"L1", "L2"}:
        return "architect"
    return "builder_debug"


def resolve_membrane_budget_bytes(
    *,
    max_bytes: int | None = None,
    consumer_role: str = "builder_debug",
    config: Mapping[str, Any] | None = None,
) -> int:
    """Resolve the membrane byte budget without any hardcoded 4,096B choke."""
    if max_bytes is not None:
        return max(MIN_MEMBRANE_BUDGET_BYTES, int(max_bytes))

    role = _normalize_consumer_role(consumer_role)
    if isinstance(config, Mapping):
        cm_cfg = config.get("context_membrane")
        if isinstance(cm_cfg, Mapping):
            role_budgets = cm_cfg.get("role_budgets")
            if isinstance(role_budgets, Mapping) and role in role_budgets:
                val = role_budgets[role]
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    return max(MIN_MEMBRANE_BUDGET_BYTES, int(val))
            cfg_max = cm_cfg.get("max_bytes")
            if isinstance(cfg_max, (int, float)) and not isinstance(cfg_max, bool):
                return max(MIN_MEMBRANE_BUDGET_BYTES, int(cfg_max))

    env_budget = os.environ.get("FRACTALPUS_CONTEXT_MEMBRANE_MAX_BYTES", "").strip()
    if env_budget.isdigit():
        return max(MIN_MEMBRANE_BUDGET_BYTES, int(env_budget))

    return DEFAULT_ROLE_BUDGET_BYTES.get(role, DEFAULT_MEMBRANE_MAX_BYTES)


def _normalize_rel_path(path: str) -> str:
    norm = str(path or "").replace("\\", "/").strip()
    while "//" in norm:
        norm = norm.replace("//", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    norm = _normalize_rel_path(pattern)
    parts: list[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        ch = norm[i]
        if ch == "*":
            if i + 1 < n and norm[i + 1] == "*":
                if i + 2 < n and norm[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                    continue
                parts.append(".*")
                i += 2
                continue
            parts.append("[^/]*")
            i += 1
            continue
        if ch == "?":
            parts.append("[^/]")
            i += 1
            continue
        parts.append(re.escape(ch))
        i += 1
    parts.append("$")
    return re.compile("".join(parts), re.IGNORECASE)


def _shard_matches_owned_globs(shard: EvidenceShard, owned_globs: Sequence[str]) -> bool:
    if not owned_globs:
        return False
    candidates: list[str] = []
    if shard.source_path:
        candidates.append(shard.source_path)
    meta_glob = shard.metadata.get("file_glob")
    if isinstance(meta_glob, str) and meta_glob.strip():
        candidates.append(meta_glob)
    for match in _PATH_TOKEN_RE.findall(shard.text):
        candidates.append(match)
    if not candidates:
        return False
    patterns = [_glob_to_regex(g) for g in owned_globs if str(g).strip()]
    for cand in candidates:
        norm_cand = _normalize_rel_path(cand)
        if any(pat.match(norm_cand) for pat in patterns):
            return True
    return False


def _estimate_tokens(byte_count: int) -> int:
    if byte_count <= 0:
        return 0
    return (byte_count + 3) // 4


def _is_distant_constraint(shard: EvidenceShard) -> bool:
    if shard.kind in _CONSTRAINT_KINDS:
        return True
    return bool(shard.metadata.get("distant") is True)


def _is_contradiction_or_exception(shard: EvidenceShard) -> bool:
    if shard.kind in _CONTRADICTION_KINDS:
        return True
    return bool(shard.metadata.get("contradiction") is True)


def _dedup_bucket_entries(entries: Sequence[tuple[int, str]]) -> list[tuple[int, str]]:
    seen: set[str] = set()
    out: list[tuple[int, str]] = []
    for lineno, text in entries:
        if text in seen:
            continue
        seen.add(text)
        out.append((lineno, text))
    return out


def extract_shards_from_raw_output(raw_text: str) -> list[EvidenceShard]:
    """Deterministically partition raw tool output into typed ``EvidenceShard`` objects.

    Deduplicates repeated filler lines while preserving all unique distant
    requirements, exceptions, refutations, scars, and failure receipts.
    """
    raw = raw_text or ""
    if not raw.strip():
        return []

    buckets: dict[str, list[tuple[int, str]]] = {
        "failing_assertion": [],
        "fixture_setup": [],
        "interface_def": [],
        "caller_site": [],
        "pr_diff": [],
        "ci_failure": [],
        "exception": [],
        "disproving_experiment": [],
        "refutation": [],
        "requirement": [],
        "scar": [],
        "receipt": [],
        "raw_log": [],
    }

    for lineno, line in enumerate(raw.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        if _PR_DIFF_RE.search(line):
            buckets["pr_diff"].append((lineno, stripped))
        elif _FAILING_RE.search(line):
            buckets["failing_assertion"].append((lineno, stripped))
        elif _FIXTURE_RE.search(line):
            buckets["fixture_setup"].append((lineno, stripped))
        elif _INTERFACE_RE.search(line):
            buckets["interface_def"].append((lineno, stripped))
        elif _CALLER_RE.search(line):
            buckets["caller_site"].append((lineno, stripped))
        elif _REFUTATION_RE.search(line):
            buckets["refutation"].append((lineno, stripped))
        elif _DISPROVING_RE.search(line):
            buckets["disproving_experiment"].append((lineno, stripped))
        elif _CI_FAIL_RE.search(line):
            buckets["ci_failure"].append((lineno, stripped))
        elif _EXCEPTION_RE.search(line) or _EXCEPTION_CLAUSE_RE.search(line):
            buckets["exception"].append((lineno, stripped))
        elif _SCAR_RE.search(line):
            buckets["scar"].append((lineno, stripped))
        elif _REQUIREMENT_RE.search(line):
            buckets["requirement"].append((lineno, stripped))
        else:
            receipts = extract_locked_receipts(stripped)
            if any(receipts.values()):
                buckets["receipt"].append((lineno, stripped))
            else:
                buckets["raw_log"].append((lineno, stripped))

    shards: list[EvidenceShard] = []
    kind_to_id: dict[str, str] = {}
    for kind, entries in buckets.items():
        if not entries:
            continue
        kind_to_id[kind] = f"auto_{kind}"

    for kind, entries in buckets.items():
        if not entries:
            continue
        shard_id = kind_to_id[kind]
        partner = _PARTNER_KIND.get(kind)
        coupled = (kind_to_id[partner],) if partner and partner in kind_to_id else ()
        deduped = _dedup_bucket_entries(entries)
        if kind == "raw_log" and len(deduped) > 24:
            kept = deduped[:12] + deduped[-12:]
        else:
            kept = deduped
        start_line = kept[0][0]
        end_line = kept[-1][0]
        body = "\n".join(text for _, text in kept)
        meta: dict[str, Any] = {}
        if len(kept) > 1:
            meta["entry_count"] = len(kept)
        if kind in _CONSTRAINT_KINDS or kind in _CONTRADICTION_KINDS:
            meta["distant"] = end_line - start_line > 20
        shards.append(
            EvidenceShard(
                shard_id=shard_id,
                kind=kind,
                text=body,
                line_range=f"L{start_line}-L{end_line}",
                coupled_with=coupled,
                cone_id="local",
                metadata=meta,
            )
        )
    return shards


def evaluate_joint_sufficiency(
    shards: Sequence[EvidenceShard],
    *,
    consumer_role: str,
    available_shard_ids: Sequence[str] | None = None,
    required_couplings: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Evaluate SS-09..SS-11 joint sufficiency for a set of selected ``EvidenceShard``s.

    Returns ``{"decision": "act"|"hold"|"escalate", "missing_coupled_shards": [...],
    "cross_cone_conflicts": [...], "pull_hints": [...], "consumer_role": ...}``.
    """
    role = _normalize_consumer_role(consumer_role)
    shard_by_id = {s.shard_id: s for s in shards}
    avail_set = (
        {str(x) for x in available_shard_ids}
        if available_shard_ids is not None
        else set(shard_by_id.keys())
    )
    primary_cone = shards[0].cone_id if shards else "local"

    missing_coupled: list[str] = []
    cross_cone_conflicts: list[str] = []
    pull_hints: list[str] = []

    if not shards:
        return {
            "consumer_role": role,
            "decision": "hold",
            "missing_coupled_shards": ["no_evidence_shards"],
            "cross_cone_conflicts": [],
            "pull_hints": ["pull_evidence:no_shards_available"],
        }

    req_map: dict[str, list[str]] = {}
    if isinstance(required_couplings, Mapping):
        for src, deps in required_couplings.items():
            req_map[str(src)] = [str(d) for d in deps]

    for shard in shards:
        # 1. Explicit cross-cone markers on the shard itself.
        if shard.cone_id != primary_cone and shard.cone_id != "local":
            cross_cone_conflicts.append(
                f"cross_cone_shard:{shard.shard_id}({shard.cone_id}!={primary_cone})"
            )
        if shard.metadata.get("cross_cone") is True:
            cross_cone_conflicts.append(f"cross_cone_meta:{shard.shard_id}({shard.cone_id})")

        # 2. Explicit coupled_with + required_couplings dependencies.
        deps = list(shard.coupled_with) + req_map.get(shard.shard_id, [])
        for dep_id in deps:
            if dep_id.startswith("cross_cone:"):
                cross_cone_conflicts.append(f"{shard.shard_id}->{dep_id}")
                pull_hints.append(f"escalate_parent:{dep_id}")
                continue
            dep_shard = shard_by_id.get(dep_id)
            if dep_shard is not None:
                if dep_shard.cone_id != shard.cone_id:
                    cross_cone_conflicts.append(
                        f"{shard.shard_id}({shard.cone_id})<->{dep_shard.shard_id}({dep_shard.cone_id})"
                    )
                    pull_hints.append(f"escalate_parent:{dep_shard.cone_id}:{dep_shard.shard_id}")
                if dep_id not in avail_set:
                    missing_coupled.append(dep_id)
                    pull_hints.append(f"pull_shard:{dep_id}")
            else:
                if dep_id not in avail_set:
                    missing_coupled.append(dep_id)
                    pull_hints.append(f"pull_shard:{dep_id}")
                else:
                    missing_coupled.append(dep_id)
                    pull_hints.append(f"include_shard:{dep_id}")

        # 3. Canonical partner requirement if explicitly flagged.
        partner_kind = _PARTNER_KIND.get(shard.kind)
        if partner_kind:
            same_cone_partners = [
                other for other in shards
                if other.kind == partner_kind and other.cone_id == shard.cone_id
            ]
            diff_cone_partners = [
                other for other in shards
                if other.kind == partner_kind and other.cone_id != shard.cone_id
            ]
            if diff_cone_partners:
                for other in diff_cone_partners:
                    cross_cone_conflicts.append(
                        f"canonical_cross_cone:{shard.shard_id}({shard.kind},{shard.cone_id})"
                        f"<->{other.shard_id}({other.kind},{other.cone_id})"
                    )
                    pull_hints.append(f"escalate_parent:{other.cone_id}:{other.shard_id}")
            elif shard.metadata.get("requires_partner") is True and not same_cone_partners:
                missing_coupled.append(f"kind:{partner_kind}")
                pull_hints.append(f"pull_kind:{partner_kind}")

    # 4. Cross-cone disproving_experiment / refutation contradicting a requirement in another cone.
    reqs = [s for s in shards if s.kind in _CONSTRAINT_KINDS]
    disprovers = [s for s in shards if s.kind in {"disproving_experiment", "refutation"}]
    for req in reqs:
        for disp in disprovers:
            if req.cone_id != disp.cone_id:
                cross_cone_conflicts.append(
                    f"disproving_cross_cone:{disp.shard_id}({disp.cone_id})!={req.shard_id}({req.cone_id})"
                )
                pull_hints.append(f"escalate_parent:{disp.cone_id}:{disp.shard_id}")

    missing_t = _dedup_tuple(missing_coupled)
    conflicts_t = _dedup_tuple(cross_cone_conflicts)
    hints_t = _dedup_tuple(pull_hints)

    if conflicts_t:
        decision = "escalate"
    elif missing_t:
        decision = "hold"
    else:
        decision = "act"

    return {
        "consumer_role": role,
        "decision": decision,
        "missing_coupled_shards": list(missing_t),
        "cross_cone_conflicts": list(conflicts_t),
        "pull_hints": list(hints_t),
    }


def _task_family_overlap_score(shard: EvidenceShard, task_family: str) -> float:
    if not task_family:
        return 0.0
    query_tokens = {tok.lower() for tok in _WORD_RE.findall(task_family)}
    if not query_tokens:
        return 0.0
    shard_tokens = {tok.lower() for tok in _WORD_RE.findall(f"{shard.shard_id} {shard.source_path} {shard.text}")}
    if not shard_tokens:
        return 0.0
    overlap = len(query_tokens & shard_tokens)
    return overlap / float(len(query_tokens))


def _score_shards_with_jev(
    shards: Sequence[EvidenceShard],
    *,
    consumer_role: str,
    task_family: str,
    enable_jev: bool = False,
    jev_scorer: Callable[[EvidenceShard, str, str], float] | None = None,
    timeout_seconds: float = 4.0,
) -> tuple[dict[str, float], dict[str, Any]]:
    """Optionally score shard semantic relevance with hosted ``jev-1.16.0`` (fail-open).

    Returns ``(scores_by_shard_id, provenance_dict)``. When offline or without
    credentials, fails open silently to deterministic structural scoring.
    """
    provenance: dict[str, Any] = {
        "scoring_mode": "deterministic_structural",
        "jev_model": HOSTED_JEV_MODEL_ID,
        "jev_scored_count": 0,
        "jev_live_verified": False,
        "jev_receipt_id": None,
        "jev_cost_usd": 0.0,
    }
    if not enable_jev or not shards:
        return {}, provenance

    if jev_scorer is not None:
        scores: dict[str, float] = {}
        for shard in shards:
            try:
                raw_score = float(jev_scorer(shard, consumer_role, task_family))
                scores[shard.shard_id] = max(0.0, min(1.0, raw_score))
            except Exception:
                continue
        if scores:
            provenance["scoring_mode"] = "jev_custom_scorer"
            provenance["jev_scored_count"] = len(scores)
        return scores, provenance

    api_key = (
        os.environ.get("TYPESAFE_API_KEY", "").strip()
        or os.environ.get("JEV_API_KEY", "").strip()
    )
    if not api_key:
        return {}, provenance

    scores = {}
    total_in_tokens = 0
    total_out_tokens = 0
    last_receipt_id: str | None = None
    for shard in shards:
        prompt = (
            f"Score relevance (0..1) of evidence shard ({shard.kind}) "
            f"for role={consumer_role} task_family={task_family or 'general'}.\n"
            f"{shard.text[:800]}"
        )
        payload = json.dumps(
            {
                "model": HOSTED_JEV_MODEL_ID,
                "task": "score",
                "input": prompt,
            }
        ).encode("utf-8")
        req = urllib_request.Request(
            HOSTED_JEV_ENDPOINT,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib_request.urlopen(req, timeout=timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            score_val = data.get("score")
            if isinstance(score_val, (int, float)) and not isinstance(score_val, bool):
                scores[shard.shard_id] = max(0.0, min(1.0, float(score_val)))
            rid = data.get("receipt_id") or data.get("id")
            if isinstance(rid, str) and rid.strip():
                last_receipt_id = rid.strip()
            usage = data.get("usage")
            if isinstance(usage, Mapping):
                total_in_tokens += int(usage.get("input_tokens", 0) or 0)
                total_out_tokens += int(usage.get("output_tokens", 0) or 0)
        except (urllib_error.URLError, TimeoutError, ValueError, OSError):
            # Fail-open to deterministic structural scoring when offline.
            return {}, provenance

    if scores:
        est_cost = estimate_hosted_jev_cost_usd(total_in_tokens, total_out_tokens) or 0.0
        provenance["scoring_mode"] = "hosted_jev"
        provenance["jev_scored_count"] = len(scores)
        provenance["jev_live_verified"] = bool(last_receipt_id)
        provenance["jev_receipt_id"] = last_receipt_id
        provenance["jev_cost_usd"] = float(est_cost)
    return scores, provenance


def _select_shards_for_role(
    all_shards: Sequence[EvidenceShard],
    *,
    consumer_role: str,
    available_shard_ids: Sequence[str] | None = None,
    owned_globs: Sequence[str] = (),
    task_family: str = "",
    jev_scores: Mapping[str, float] | None = None,
) -> list[EvidenceShard]:
    """Select consumer-relevant shards while preserving coupled and contradictory evidence."""
    preferred = _ROLE_PREFERRED_KINDS.get(consumer_role, _ROLE_PREFERRED_KINDS["builder_debug"])
    preferred_rank = {kind: idx for idx, kind in enumerate(preferred)}
    avail_set = {str(x) for x in available_shard_ids} if available_shard_ids is not None else None
    shard_by_id = {s.shard_id: s for s in all_shards}
    scores = jev_scores or {}

    def _sort_key(shard: EvidenceShard) -> tuple[int, int, int, float, int, str]:
        # Always prioritize contradiction/exception and distant requirement shards
        # plus shards matching the consumer's owned_globs.
        is_mandatory_signal = 0 if (
            shard.kind in _CONTRADICTION_KINDS or shard.kind in _CONSTRAINT_KINDS
        ) else 1
        glob_hit = 0 if _shard_matches_owned_globs(shard, owned_globs) else 1
        in_pref = 0 if shard.kind in preferred_rank else 1
        pref_idx = preferred_rank.get(shard.kind, 99)
        semantic = float(scores.get(shard.shard_id, 0.0)) + _task_family_overlap_score(shard, task_family)
        return (in_pref, glob_hit, pref_idx, is_mandatory_signal, -semantic, shard.shard_id)

    selected_ids: list[str] = []
    for shard in sorted(all_shards, key=_sort_key):
        if avail_set is not None and shard.shard_id not in avail_set:
            continue
        if (
            shard.kind in preferred_rank
            or shard.kind in _CONTRADICTION_KINDS
            or shard.kind in _CONSTRAINT_KINDS
            or _shard_matches_owned_globs(shard, owned_globs)
        ):
            selected_ids.append(shard.shard_id)

    avail_shards = [
        s for s in all_shards if avail_set is None or s.shard_id in avail_set
    ]
    primary_cone = avail_shards[0].cone_id if avail_shards else "local"
    expanded = list(selected_ids)
    queue = list(selected_ids)
    seen = set(selected_ids)

    def _add_shard(sid: str) -> None:
        if sid not in seen and sid in shard_by_id:
            if avail_set is None or sid in avail_set:
                seen.add(sid)
                expanded.append(sid)
                queue.append(sid)

    # Pull both endpoints of cross-cone requirement <-> disproving_experiment/refutation pairs.
    reqs = [s for s in avail_shards if s.kind in _CONSTRAINT_KINDS]
    disprovers = [s for s in avail_shards if s.kind in {"disproving_experiment", "refutation"}]
    for req in reqs:
        for disp in disprovers:
            if req.cone_id != disp.cone_id:
                _add_shard(req.shard_id)
                _add_shard(disp.shard_id)

    for shard in avail_shards:
        is_cross_cone_signal = (
            shard.metadata.get("cross_cone") is True
            or (shard.kind in {"disproving_experiment", "refutation"} and shard.cone_id != primary_cone)
            or (shard.kind in _CONSTRAINT_KINDS and shard.cone_id != primary_cone)
        )
        if is_cross_cone_signal:
            _add_shard(shard.shard_id)
        partner_kind = _PARTNER_KIND.get(shard.kind)
        if partner_kind:
            for other in avail_shards:
                if other.kind == partner_kind and other.cone_id != shard.cone_id:
                    _add_shard(shard.shard_id)
                    _add_shard(other.shard_id)

    while queue:
        cur_id = queue.pop(0)
        cur = shard_by_id.get(cur_id)
        if cur is None:
            continue
        for dep_id in cur.coupled_with:
            if dep_id in seen or dep_id not in shard_by_id:
                continue
            if avail_set is not None and dep_id not in avail_set:
                continue
            seen.add(dep_id)
            expanded.append(dep_id)
            queue.append(dep_id)

    if not expanded and all_shards:
        for shard in all_shards:
            if avail_set is None or shard.shard_id in avail_set:
                expanded.append(shard.shard_id)
                break

    return [shard_by_id[sid] for sid in expanded if sid in shard_by_id]


def _format_shard_line(shard: EvidenceShard, consumer_role: str) -> str:
    loc = ""
    if shard.source_path:
        loc = f" ({shard.source_path}" + (f":{shard.line_range})" if shard.line_range else ")")
    elif shard.line_range:
        loc = f" ({shard.line_range})"

    body = shard.text.strip()
    is_critical = shard.kind in _CONTRADICTION_KINDS or shard.kind in _CONSTRAINT_KINDS
    lines = body.splitlines()

    if consumer_role == "l0_strategy":
        if is_critical and len(lines) > 1:
            summary = " | ".join(line.strip() for line in lines)
            return f"- [{shard.kind}|{shard.shard_id}]{loc}: {summary}"
        first_line = lines[0] if lines else ""
        return f"- [{shard.kind}|{shard.shard_id}]{loc}: {first_line[:180]}"
    if consumer_role == "architect":
        tag = "INVARIANT" if shard.kind in _CONSTRAINT_KINDS else ("CONFLICT" if shard.kind in _CONTRADICTION_KINDS else shard.kind.upper())
        snippet = " | ".join(line.strip() for line in (lines if is_critical else lines[:6]))
        return f"* [{tag}|{shard.shard_id}|cone={shard.cone_id}]{loc}: {snippet}"
    if consumer_role == "cos_merge":
        snippet = " / ".join(line.strip() for line in (lines if is_critical else lines[:3]))
        limit = 1600 if is_critical else 260
        return f"- [{shard.kind}|{shard.shard_id}]{loc}: {snippet[:limit]}"
    if consumer_role == "skeptic_audit":
        snippet = " | ".join(line.strip() for line in (lines if is_critical else lines[:4]))
        prefix = "! " if shard.kind in {"failing_assertion", "disproving_experiment", "refutation", "exception"} else "- "
        limit = 2000 if is_critical else 300
        return f"{prefix}[{shard.kind}|{shard.shard_id}|cone={shard.cone_id}]{loc}: {snippet[:limit]}"
    if consumer_role == "verifier":
        prefix = "!! " if shard.kind in _CONTRADICTION_KINDS else ("=> " if shard.kind in _CONSTRAINT_KINDS else "- ")
        snippet = " | ".join(line.strip() for line in (lines if is_critical else lines[:5]))
        return f"{prefix}[VERIFY:{shard.kind}|{shard.shard_id}|cone={shard.cone_id}]{loc}: {snippet}"
    if consumer_role == "builder":
        snippet = "\n  ".join(line.rstrip() for line in (lines if is_critical else lines[:8]))
        return f"- [BUILD:{shard.kind}|{shard.shard_id}]{loc}:\n  {snippet}"
    # builder_debug
    if is_critical:
        snippet = "\n  ".join(line.rstrip() for line in lines)
        return f"- [{shard.kind}|{shard.shard_id}]{loc}:\n  {snippet}"
    snippet = "\n  ".join(line.rstrip() for line in lines[:6])
    return f"- [{shard.kind}|{shard.shard_id}]{loc}:\n  {snippet[:420]}"


def _coerce_scar_shards(active_scars: Sequence[str | Mapping[str, Any] | EvidenceShard]) -> list[EvidenceShard]:
    out: list[EvidenceShard] = []
    for idx, scar in enumerate(active_scars):
        if isinstance(scar, EvidenceShard):
            out.append(scar)
            continue
        if isinstance(scar, Mapping):
            sid = str(scar.get("scar_id") or scar.get("id") or f"scar_{idx}")
            text = str(scar.get("summary") or scar.get("text") or "").strip()
            if not text:
                continue
            source_path = str(scar.get("source_path") or "")
            file_glob = str(scar.get("file_glob") or "")
            meta = dict(scar.get("metadata") or {})
            if file_glob:
                meta["file_glob"] = file_glob
            out.append(
                EvidenceShard(
                    shard_id=sid,
                    kind="scar",
                    text=text,
                    source_path=source_path,
                    cone_id=str(scar.get("cone_id") or "local"),
                    metadata=meta,
                )
            )
            continue
        s = str(scar or "").strip()
        if s:
            m = _SCAR_RE.search(s)
            sid = m.group(0).strip("[]") if m else f"active_scar_{idx}"
            out.append(EvidenceShard(shard_id=sid, kind="scar", text=s, cone_id="local"))
    return out


def project_for_consumer(
    raw_or_shards: str | Sequence[EvidenceShard],
    *,
    consumer_role: str = "builder_debug",
    max_bytes: int | None = None,
    level: str = "",
    owned_globs: Sequence[str] = (),
    task_family: str = "",
    active_scars: Sequence[str | Mapping[str, Any] | EvidenceShard] = (),
    config: Mapping[str, Any] | None = None,
    enable_jev: bool = False,
    jev_scorer: Callable[[EvidenceShard, str, str], float] | None = None,
    available_shard_ids: Sequence[str] | None = None,
    required_couplings: Mapping[str, Sequence[str]] | None = None,
    briefing_store: SleepBriefingStore | None = None,
    briefing_domain: str | None = None,
    scar_manager: FadeMemScarManager | None = None,
) -> MembraneProjection:
    """Project raw tool output or ``EvidenceShard``s into a consumer-specific membrane."""
    role = _normalize_consumer_role(consumer_role, level=level)
    budget = resolve_membrane_budget_bytes(
        max_bytes=max_bytes,
        consumer_role=role,
        config=config,
    )

    if isinstance(raw_or_shards, str):
        all_shards = extract_shards_from_raw_output(raw_or_shards)
        original_text = raw_or_shards
    else:
        all_shards = list(raw_or_shards)
        original_text = "\n".join(s.text for s in all_shards)

    if briefing_domain:
        store = briefing_store if briefing_store is not None else SleepBriefingStore(ops_dir=None)
        pack = store.get(briefing_domain)
        if pack is not None:
            all_shards.insert(
                0,
                EvidenceShard(
                    shard_id=f"sleep_briefing_{pack.domain}",
                    kind="requirement",
                    text=pack.content,
                    cone_id="local",
                ),
            )

    if scar_manager is not None:
        selection = scar_manager.select_for_budget(
            max(128, int(budget) // 2),
            evict_stale=False,
        )
        for scar in selection.active:
            all_shards.append(
                EvidenceShard(
                    shard_id=f"fademem_scar_{scar.scar_id}",
                    kind="scar",
                    text=scar.summary,
                    cone_id="local",
                    metadata={"file_glob": scar.file_glob} if scar.file_glob else {},
                )
            )

    if active_scars:
        existing_ids = {s.shard_id for s in all_shards}
        for scar_shard in _coerce_scar_shards(active_scars):
            if scar_shard.shard_id not in existing_ids:
                all_shards.append(scar_shard)
                existing_ids.add(scar_shard.shard_id)

    original_bytes = len(original_text.encode("utf-8"))
    jev_scores, jev_prov = _score_shards_with_jev(
        all_shards,
        consumer_role=role,
        task_family=task_family,
        enable_jev=enable_jev,
        jev_scorer=jev_scorer,
    )

    selected = _select_shards_for_role(
        all_shards,
        consumer_role=role,
        available_shard_ids=available_shard_ids,
        owned_globs=owned_globs,
        task_family=task_family,
        jev_scores=jev_scores,
    )

    sufficiency = evaluate_joint_sufficiency(
        selected,
        consumer_role=role,
        available_shard_ids=available_shard_ids,
        required_couplings=required_couplings,
    )

    decision = str(sufficiency["decision"])
    missing_coupled = tuple(sufficiency["missing_coupled_shards"])
    cross_cone = tuple(sufficiency["cross_cone_conflicts"])
    pull_hints = tuple(sufficiency["pull_hints"])

    header_bits = [_ROLE_HEADERS[role]]
    if level:
        header_bits.append(f"level={level}")
    if task_family:
        header_bits.append(f"task={task_family}")
    header_bits.append(f"decision={decision}")
    header_line = " | ".join(header_bits)

    rendered_shards: list[EvidenceShard] = []
    dropped_shards: list[EvidenceShard] = []
    body_lines: list[str] = []
    footer_reserve = 160
    used_bytes = len((header_line + "\n").encode("utf-8"))

    for shard in selected:
        formatted = _format_shard_line(shard, role)
        line_bytes = len((formatted + "\n").encode("utf-8"))
        if used_bytes + line_bytes + footer_reserve <= budget:
            body_lines.append(formatted)
            rendered_shards.append(shard)
            used_bytes += line_bytes
        else:
            dropped_shards.append(shard)

    if dropped_shards:
        dropped_ids = [s.shard_id for s in dropped_shards]
        post_eval = evaluate_joint_sufficiency(
            rendered_shards,
            consumer_role=role,
            available_shard_ids=[s.shard_id for s in rendered_shards],
            required_couplings=required_couplings,
        )
        merged_missing = _dedup_tuple(
            [*missing_coupled, *post_eval["missing_coupled_shards"], *dropped_ids]
        )
        merged_conflicts = _dedup_tuple(
            [*cross_cone, *post_eval["cross_cone_conflicts"]]
        )
        merged_hints = _dedup_tuple(
            [*pull_hints, *post_eval["pull_hints"], *(f"pull_shard:{sid}" for sid in dropped_ids)]
        )
        missing_coupled = merged_missing
        cross_cone = merged_conflicts
        pull_hints = merged_hints
        decision = "escalate" if cross_cone else "hold"

    final_header_bits = [_ROLE_HEADERS[role]]
    if level:
        final_header_bits.append(f"level={level}")
    if task_family:
        final_header_bits.append(f"task={task_family}")
    final_header_bits.append(f"decision={decision}")

    lines: list[str] = [" | ".join(final_header_bits), *body_lines]
    if missing_coupled:
        lines.append(f"[HOLD: missing coupled shards -> {', '.join(missing_coupled)}]")
    if cross_cone:
        lines.append(f"[ESCALATE: cross-cone conflicts -> {', '.join(cross_cone)}]")

    projected_text = "\n".join(lines)

    rendered_source_text = "\n".join(s.text for s in rendered_shards)
    receipt_source_text = original_text if isinstance(raw_or_shards, str) else rendered_source_text
    receipt_check = verify_locked_receipts(receipt_source_text, projected_text)
    if not receipt_check["preserved"] and receipt_check["missing"]:
        anchor_line = f"[Receipts: {', '.join(receipt_check['missing'][:10])}]"
        if len((projected_text + "\n" + anchor_line).encode("utf-8")) <= budget:
            projected_text = f"{projected_text}\n{anchor_line}"

    encoded = projected_text.encode("utf-8")
    if len(encoded) > budget:
        projected_text = encoded[: budget - 3].decode("utf-8", errors="ignore").rstrip() + "..."

    final_receipt_check = verify_locked_receipts(receipt_source_text, projected_text)
    receipts_preserved = bool(final_receipt_check["preserved"])
    if not receipts_preserved and decision == "act":
        decision = "hold"
        missing_r = final_receipt_check.get("missing") or []
        note = f"missing_receipts:{','.join(missing_r[:5])}" if missing_r else "missing_receipts"
        missing_coupled = _dedup_tuple([*missing_coupled, note])
        pull_hints = _dedup_tuple([*pull_hints, f"pull_full_output:{note}"])
        projected_text = projected_text.replace(" | decision=act", " | decision=hold", 1)

    projected_bytes = len(projected_text.encode("utf-8"))
    bytes_saved = max(0, original_bytes - projected_bytes)
    compression_ratio = round(projected_bytes / max(1, original_bytes), 4)
    orig_tok = _estimate_tokens(original_bytes)
    proj_tok = _estimate_tokens(projected_bytes)
    token_reduction_pct = (
        round(max(0.0, (1.0 - (proj_tok / max(1, orig_tok))) * 100.0), 2)
        if orig_tok > 0
        else 0.0
    )

    all_contradictions = [s for s in all_shards if _is_contradiction_or_exception(s)]
    kept_contradictions = [s for s in rendered_shards if _is_contradiction_or_exception(s)]
    all_constraints = [s for s in all_shards if _is_distant_constraint(s)]
    kept_constraints = [s for s in rendered_shards if _is_distant_constraint(s)]
    total_key = len(all_contradictions) + len(all_constraints)
    kept_key = len(kept_contradictions) + len(kept_constraints)
    preservation_rate_pct = (
        round((kept_key / total_key) * 100.0, 2) if total_key > 0 else 100.0
    )
    active_scars_preserved = sum(1 for s in rendered_shards if s.kind == "scar")

    receipt = ContextMembraneReceiptV1(
        consumer_role=role,
        consumer_level=str(level or ""),
        task_family=str(task_family or ""),
        owned_globs=tuple(str(g) for g in owned_globs if str(g).strip()),
        decision=decision,
        original_bytes=original_bytes,
        projected_bytes=projected_bytes,
        bytes_saved=bytes_saved,
        original_tokens_est=orig_tok,
        projected_tokens_est=proj_tok,
        token_reduction_pct=token_reduction_pct,
        total_contradictions=len(all_contradictions),
        contradictions_preserved=len(kept_contradictions),
        total_distant_constraints=len(all_constraints),
        distant_constraints_preserved=len(kept_constraints),
        preservation_rate_pct=preservation_rate_pct,
        active_scars_preserved=active_scars_preserved,
        receipts_preserved=receipts_preserved,
        budget_bytes=budget,
        scoring_mode=str(jev_prov["scoring_mode"]),
        jev_model=str(jev_prov["jev_model"]),
        jev_scored_count=int(jev_prov["jev_scored_count"]),
        jev_live_verified=bool(jev_prov["jev_live_verified"]),
        jev_receipt_id=jev_prov["jev_receipt_id"],
        jev_cost_usd=float(jev_prov["jev_cost_usd"]),
    )

    return MembraneProjection(
        consumer_role=role,
        decision=decision,
        projected_text=projected_text,
        included_shard_ids=tuple(s.shard_id for s in rendered_shards),
        missing_coupled_shards=missing_coupled,
        cross_cone_conflicts=cross_cone,
        pull_hints=pull_hints,
        original_bytes=original_bytes,
        projected_bytes=projected_bytes,
        bytes_saved=bytes_saved,
        compression_ratio=compression_ratio,
        receipts_preserved=receipts_preserved,
        receipt=receipt,
    )


def assemble_consumer_membrane(
    raw_or_shards: str | Sequence[EvidenceShard],
    *,
    role: str = "builder_debug",
    level: str = "",
    owned_globs: Sequence[str] = (),
    task_family: str = "",
    active_scars: Sequence[str | Mapping[str, Any] | EvidenceShard] = (),
    max_bytes: int | None = None,
    config: Mapping[str, Any] | None = None,
    enable_jev: bool = False,
    jev_scorer: Callable[[EvidenceShard, str, str], float] | None = None,
    available_shard_ids: Sequence[str] | None = None,
    required_couplings: Mapping[str, Sequence[str]] | None = None,
    briefing_store: SleepBriefingStore | None = None,
    briefing_domain: str | None = None,
    scar_manager: FadeMemScarManager | None = None,
) -> MembraneProjection:
    """1-line drop-in entrypoint for ``bus/launch``, ``slim_membrane_pipeline_cell`` and ``SessionStart``."""
    return project_for_consumer(
        raw_or_shards,
        consumer_role=role,
        max_bytes=max_bytes,
        level=level,
        owned_globs=owned_globs,
        task_family=task_family,
        active_scars=active_scars,
        config=config,
        enable_jev=enable_jev,
        jev_scorer=jev_scorer,
        available_shard_ids=available_shard_ids,
        required_couplings=required_couplings,
        briefing_store=briefing_store,
        briefing_domain=briefing_domain,
        scar_manager=scar_manager,
    )


__all__ = [
    "CANONICAL_COUPLING_PAIRS",
    "CONSUMER_ROLES",
    "DEFAULT_MEMBRANE_MAX_BYTES",
    "DEFAULT_ROLE_BUDGET_BYTES",
    "EXTENDED_CONSUMER_ROLES",
    "ROLE_ALIASES",
    "ContextMembraneReceiptV1",
    "EvidenceShard",
    "MembraneProjection",
    "assemble_consumer_membrane",
    "evaluate_joint_sufficiency",
    "extract_shards_from_raw_output",
    "project_for_consumer",
    "resolve_membrane_budget_bytes",
]
