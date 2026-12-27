"""Consumer-Specific Context Membrane & Joint-Sufficiency Projection (#2703).

Pure Python 3.10+ standard library. Projects raw tool logs or structured
``EvidenceShard`` sets into consumer-tailored membranes (``l0_strategy``,
``cos_merge``, ``skeptic_audit``, ``builder_debug``) while enforcing SS-09..SS-11
joint-sufficiency decisions (``act`` | ``hold`` | ``escalate``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import re
from typing import Any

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

_ROLE_PREFERRED_KINDS: dict[str, tuple[str, ...]] = {
    "l0_strategy": ("receipt", "requirement", "disproving_experiment", "ci_failure", "exception"),
    "cos_merge": ("pr_diff", "ci_failure", "receipt", "exception"),
    "skeptic_audit": ("failing_assertion", "disproving_experiment", "exception", "requirement", "receipt"),
    "builder_debug": ("failing_assertion", "fixture_setup", "interface_def", "caller_site", "exception", "receipt"),
}

_ROLE_HEADERS: dict[str, str] = {
    "l0_strategy": "[MEMBRANE:l0_strategy] Strategic outcome, receipts & cross-cone risks",
    "cos_merge": "[MEMBRANE:cos_merge] Merge readiness, PR diff & CI receipts",
    "skeptic_audit": "[MEMBRANE:skeptic_audit] Disproving evidence, failing assertions & claim audit",
    "builder_debug": "[MEMBRANE:builder_debug] Coupled failure trace, fixtures & interface/caller sites",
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
_DISPROVING_RE = re.compile(r"(?:disprov|counterexample|falsif|contradict)", re.IGNORECASE)
_REQUIREMENT_RE = re.compile(r"(?:requirement|invariant|MUST\b|SHALL\b|contract)", re.IGNORECASE)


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

    def to_dict(self) -> dict[str, Any]:
        return {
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


def extract_shards_from_raw_output(raw_text: str) -> list[EvidenceShard]:
    """Deterministically partition raw tool output into typed ``EvidenceShard`` objects."""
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
        "requirement": [],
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
        elif _DISPROVING_RE.search(line):
            buckets["disproving_experiment"].append((lineno, stripped))
        elif _CI_FAIL_RE.search(line):
            buckets["ci_failure"].append((lineno, stripped))
        elif _EXCEPTION_RE.search(line):
            buckets["exception"].append((lineno, stripped))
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
        shard_id = f"auto_{kind}"
        kind_to_id[kind] = shard_id

    for kind, entries in buckets.items():
        if not entries:
            continue
        shard_id = kind_to_id[kind]
        partner = _PARTNER_KIND.get(kind)
        coupled = (kind_to_id[partner],) if partner and partner in kind_to_id else ()
        if len(entries) > 24:
            kept = entries[:12] + entries[-12:]
        else:
            kept = entries
        start_line = kept[0][0]
        end_line = kept[-1][0]
        body = "\n".join(text for _, text in kept)
        shards.append(
            EvidenceShard(
                shard_id=shard_id,
                kind=kind,
                text=body,
                line_range=f"L{start_line}-L{end_line}",
                coupled_with=coupled,
                cone_id="local",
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
    role = consumer_role if consumer_role in CONSUMER_ROLES else "builder_debug"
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
                    # Dependency exists in available_shard_ids but was omitted from this slice.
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

    # 4. Cross-cone disproving_experiment contradicting a requirement in another cone.
    reqs = [s for s in shards if s.kind == "requirement"]
    disprovers = [s for s in shards if s.kind == "disproving_experiment"]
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


def _select_shards_for_role(
    all_shards: Sequence[EvidenceShard],
    *,
    consumer_role: str,
    available_shard_ids: Sequence[str] | None = None,
) -> list[EvidenceShard]:
    """Select consumer-relevant shards while keeping coupled intra-cone partners together."""
    preferred = _ROLE_PREFERRED_KINDS.get(consumer_role, _ROLE_PREFERRED_KINDS["builder_debug"])
    preferred_rank = {kind: idx for idx, kind in enumerate(preferred)}
    avail_set = {str(x) for x in available_shard_ids} if available_shard_ids is not None else None
    shard_by_id = {s.shard_id: s for s in all_shards}

    selected_ids: list[str] = []
    for shard in sorted(
        all_shards,
        key=lambda s: (preferred_rank.get(s.kind, 99), s.shard_id),
    ):
        if avail_set is not None and shard.shard_id not in avail_set:
            continue
        if shard.kind in preferred_rank:
            selected_ids.append(shard.shard_id)

    # Always pull in available coupled partners AND BOTH endpoints of any cross-cone
    # conflict so role filtering never suppresses irreducible cross-cone evidence.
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

    # Pull both endpoints of cross-cone requirement <-> disproving_experiment pairs.
    reqs = [s for s in avail_shards if s.kind == "requirement"]
    disprovers = [s for s in avail_shards if s.kind == "disproving_experiment"]
    for req in reqs:
        for disp in disprovers:
            if req.cone_id != disp.cone_id:
                _add_shard(req.shard_id)
                _add_shard(disp.shard_id)

    for shard in avail_shards:
        is_cross_cone_signal = (
            shard.metadata.get("cross_cone") is True
            or (shard.kind == "disproving_experiment" and shard.cone_id != primary_cone)
            or (shard.kind == "requirement" and shard.cone_id != primary_cone)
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

    # Fallback: if no preferred shards matched, include first non-raw_log shard or first shard.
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
    if consumer_role == "l0_strategy":
        # Compact strategic line: first line + key receipt summary.
        first_line = body.splitlines()[0] if body else ""
        return f"- [{shard.kind}|{shard.shard_id}]{loc}: {first_line[:180]}"
    if consumer_role == "cos_merge":
        snippet = " / ".join(line.strip() for line in body.splitlines()[:3])
        return f"- [{shard.kind}|{shard.shard_id}]{loc}: {snippet[:260]}"
    if consumer_role == "skeptic_audit":
        snippet = " | ".join(line.strip() for line in body.splitlines()[:4])
        prefix = "! " if shard.kind in {"failing_assertion", "disproving_experiment", "exception"} else "- "
        return f"{prefix}[{shard.kind}|{shard.shard_id}|cone={shard.cone_id}]{loc}: {snippet[:300]}"
    # builder_debug
    snippet = "\n  ".join(line.rstrip() for line in body.splitlines()[:6])
    return f"- [{shard.kind}|{shard.shard_id}]{loc}:\n  {snippet[:420]}"


def project_for_consumer(
    raw_or_shards: str | Sequence[EvidenceShard],
    *,
    consumer_role: str = "builder_debug",
    max_bytes: int = 2048,
    available_shard_ids: Sequence[str] | None = None,
    required_couplings: Mapping[str, Sequence[str]] | None = None,
    briefing_store: SleepBriefingStore | None = None,
    briefing_domain: str | None = None,
    scar_manager: FadeMemScarManager | None = None,
) -> MembraneProjection:
    """Project raw tool output or ``EvidenceShard``s into a consumer-specific membrane."""
    role = consumer_role if consumer_role in CONSUMER_ROLES else "builder_debug"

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
            max(128, int(max_bytes) // 2),
            evict_stale=False,
        )
        for scar in selection.active:
            all_shards.append(
                EvidenceShard(
                    shard_id=f"fademem_scar_{scar.scar_id}",
                    kind="requirement",
                    text=scar.summary,
                    cone_id="local",
                )
            )

    original_bytes = len(original_text.encode("utf-8"))
    selected = _select_shards_for_role(
        all_shards,
        consumer_role=role,
        available_shard_ids=available_shard_ids,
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

    budget = max(128, int(max_bytes))
    header_line = f"{_ROLE_HEADERS[role]} | decision={decision}"
    rendered_shards: list[EvidenceShard] = []
    dropped_shards: list[EvidenceShard] = []
    body_lines: list[str] = []
    # Reserve space for header + potential hold/escalate footer.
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

    # Re-evaluate joint sufficiency on the ACTUALLY rendered shards so truncation
    # can never silently drop a required/coupled shard while leaving decision="act".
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
        if cross_cone:
            decision = "escalate"
        else:
            decision = "hold"

    lines: list[str] = [f"{_ROLE_HEADERS[role]} | decision={decision}", *body_lines]
    if missing_coupled:
        lines.append(f"[HOLD: missing coupled shards -> {', '.join(missing_coupled)}]")
    if cross_cone:
        lines.append(f"[ESCALATE: cross-cone conflicts -> {', '.join(cross_cone)}]")

    projected_text = "\n".join(lines)

    # Preserve locked receipts whenever budget allows.
    # For raw string tool output, verify against the COMPLETE original_text so late
    # failures (e.g. exit_code=1 after 1500 exit_code=0 lines) can never vanish silently.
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
    )


__all__ = [
    "CANONICAL_COUPLING_PAIRS",
    "CONSUMER_ROLES",
    "EvidenceShard",
    "MembraneProjection",
    "evaluate_joint_sufficiency",
    "extract_shards_from_raw_output",
    "project_for_consumer",
]
