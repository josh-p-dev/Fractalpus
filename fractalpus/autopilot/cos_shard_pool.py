# cli-only-intentional: reason=CLI-invoked CoS shard pool manager pending daemon_supervisor wiring expiry=2027-03-31
"""Dynamic Chief-of-Staff (CoS) shard pool, `#pr-ready` router, and shard ops runner.

Coordinates horizontally scalable `@cos-<k>` review/merge shards backed by:
- ``DynamicResourceGovernor`` for real host RAM/CPU/HTTP 429 backpressure.
- ``PRLeaseRegistry`` for atomic PR claim leases and serialized ``main`` merge locks.
- ``fractalpus.comms.directory`` & ``fractalpus.comms.router`` for `@cos-<k>` discovery
  and `#pr-ready` dispatch without waking `@l0`.
- ``MergeVerifyPipeline`` and `$0` Fleet-Ops SmartScripts for deterministic pre-checks
  with an explicit LLM judgment boundary before mutating ``main``.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects,
zero hardcoded machine paths, and zero invented concurrency caps.
"""

from __future__ import annotations

import dataclasses
import math
import re
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.autopilot.heartbeat_supervisor import DynamicResourceGovernor
from fractalpus.autopilot.merge_train_v2 import (
    MergeVerifyPipeline,
    PREligibilityResult,
    evaluate_pr_eligibility,
)
from fractalpus.autopilot.pr_lease_registry import PRLeaseRegistry
from fractalpus.comms.directory import (
    discover_shift_cards,
    load_directory,
    register_entry,
    resolve_comms_ops_dir,
    unregister_entry,
)
from fractalpus.comms.router import send_comms_message
from fractalpus.smartscripts.fleet_ops import (
    get_fleet_callable_registry,
    get_fleet_spec,
    run_fleet_script,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "CosShardPool",
    "RoutingDecision",
    "ScalingPlan",
    "ShardDescriptor",
    "ShardOpsReceipt",
]

_COS_SHARD_RE = re.compile(r"^@?cos-(\d+)$", re.IGNORECASE)
_INACTIVE_STATUSES: frozenset[str] = frozenset(
    {"done", "retired", "archived", "completed", "closed"}
)


def _normalize_shard_id(shard_id: str) -> str:
    cleaned = str(shard_id or "").strip()
    if not cleaned:
        raise ValueError("shard_id must be non-empty")
    return cleaned if cleaned.startswith("@") else f"@{cleaned}"


def _extract_cos_index(shard_id: str) -> int | None:
    match = _COS_SHARD_RE.match(str(shard_id or "").strip())
    if not match:
        return None
    return int(match.group(1))


def _is_cos_role(role: str, slot: str, key: str) -> bool:
    r = str(role or "").strip().lower()
    s = str(slot or "").strip().lower()
    k = str(key or "").strip().lower()
    if r in {"cos", "cos_shard", "chief_of_staff"}:
        return True
    if k == "@cos" or _COS_SHARD_RE.match(k):
        return True
    return bool(s == "cos" or _COS_SHARD_RE.match(s))


def _to_plain_dict(obj: Any) -> dict[str, Any]:
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return dict(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        res = obj.to_dict()
        if isinstance(res, dict):
            return dict(res)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    return {"value": repr(obj)}


def _coerce_pr_eligibility(pr_spec: int | Mapping[str, Any] | PREligibilityResult) -> PREligibilityResult:
    if isinstance(pr_spec, PREligibilityResult):
        return pr_spec
    if isinstance(pr_spec, int) and not isinstance(pr_spec, bool):
        if pr_spec <= 0:
            raise ValueError(f"pr_number must be positive, got {pr_spec}")
        return PREligibilityResult(
            pr_number=int(pr_spec),
            head_ref="",
            eligible=True,
            reason="coerced_from_int",
            escalate=False,
        )
    if isinstance(pr_spec, Mapping):
        if "number" in pr_spec and (
            "mergeable" in pr_spec or "mergeStateStatus" in pr_spec or "statusCheckRollup" in pr_spec
        ):
            return evaluate_pr_eligibility(dict(pr_spec))
        raw_num = pr_spec.get("pr_number", pr_spec.get("number"))
        if raw_num is None or isinstance(raw_num, bool):
            raise ValueError("pr_spec mapping must contain 'pr_number' or 'number'")
        pr_num = int(raw_num)
        if pr_num <= 0:
            raise ValueError(f"pr_number must be positive, got {pr_num}")
        raw_files = pr_spec.get("files") or ()
        files_tuple = tuple(
            str(item["path"] if isinstance(item, Mapping) and "path" in item else item)
            for item in raw_files
        )
        return PREligibilityResult(
            pr_number=pr_num,
            head_ref=str(pr_spec.get("head_ref") or pr_spec.get("headRefName") or ""),
            eligible=bool(pr_spec.get("eligible", True)),
            reason=str(pr_spec.get("reason") or "coerced_from_mapping"),
            escalate=bool(pr_spec.get("escalate", False)),
            violations=tuple(str(v) for v in (pr_spec.get("violations") or ())),
            files=files_tuple,
            created_at=str(pr_spec.get("created_at") or pr_spec.get("createdAt") or ""),
            title=str(pr_spec.get("title") or ""),
            body=str(pr_spec.get("body") or ""),
        )
    raise TypeError(f"Unsupported pr_spec type: {type(pr_spec).__name__}")


def _interpret_llm_approval(
    llm_approval: Mapping[str, Any] | bool | None,
) -> tuple[bool, str, dict[str, Any]]:
    if llm_approval is None:
        return False, "pending_review", {}
    if isinstance(llm_approval, bool):
        return llm_approval, ("approved" if llm_approval else "rejected"), {"approved": llm_approval}
    if isinstance(llm_approval, Mapping):
        payload = dict(llm_approval)
        approved = False
        for key in ("approved", "ok", "passed"):
            if key in payload and payload[key] is not None:
                approved = bool(payload[key])
                break
        else:
            verdict = str(payload.get("verdict") or payload.get("status") or "").strip().lower()
            approved = verdict in {"approved", "approve", "pass", "passed", "ok"}
        status = str(payload.get("status") or ("approved" if approved else "rejected"))
        return approved, status, payload
    raise TypeError(f"Unsupported llm_approval type: {type(llm_approval).__name__}")


def _require_finite_float(
    value: Any,
    name: str,
    *,
    minimum: float | None = None,
    exclusive_min: bool = False,
) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number, not bool")  # noqa: TRY004
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if minimum is not None:
        if exclusive_min and num <= minimum:
            raise ValueError(f"{name} must be > {minimum}, got {num!r}")
        if not exclusive_min and num < minimum:
            raise ValueError(f"{name} must be >= {minimum}, got {num!r}")
    return num


def _default_merge_runner(
    cmd: Sequence[str],
    *,
    cwd: Path,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    clean_timeout = _require_finite_float(timeout, "timeout", minimum=0.0, exclusive_min=True)
    return subprocess.run(
        list(cmd),
        **windows_silent_subprocess_kwargs(),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=clean_timeout,
        check=False,
    )


def _normalize_cmd_result(res: Any, cmd: Sequence[str]) -> dict[str, Any]:
    if isinstance(res, subprocess.CompletedProcess):
        return {
            "ok": res.returncode == 0,
            "returncode": int(res.returncode),
            "stdout": str(res.stdout or ""),
            "stderr": str(res.stderr or ""),
            "cmd": list(cmd),
        }
    if isinstance(res, Mapping):
        rc = int(res.get("returncode", 0 if res.get("ok") else 1))
        ok = bool(res.get("ok", rc == 0))
        return {
            "ok": ok,
            "returncode": rc,
            "stdout": str(res.get("stdout") or ""),
            "stderr": str(res.get("stderr") or ""),
            "cmd": list(cmd),
        }
    ok = bool(res)
    return {
        "ok": ok,
        "returncode": 0 if ok else 1,
        "stdout": "",
        "stderr": "",
        "cmd": list(cmd),
    }


@dataclass
class ShardDescriptor:
    """Descriptor for a discovered CoS shard."""

    shard_id: str
    conversation_id: str
    slot: str = ""
    role: str = "cos_shard"
    source: str = "directory"
    active_leases: int = 0
    topics: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "shard_id": self.shard_id,
            "conversation_id": self.conversation_id,
            "slot": self.slot,
            "role": self.role,
            "source": self.source,
            "active_leases": self.active_leases,
            "topics": list(self.topics),
            "metadata": dict(self.metadata),
        }


@dataclass
class ScalingPlan:
    """Dynamic CoS shard scaling plan derived from queue demand and host telemetry."""

    open_prs: int
    pending_pr_ready_events: int
    active_l1_lanes: int
    total_work: int
    prs_per_shard_target: float
    queue_demand: int
    active_shards: int
    spawn_delta: int
    backpressure_active: bool
    reason: str
    governor: dict[str, Any]
    next_shard_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "open_prs": self.open_prs,
            "pending_pr_ready_events": self.pending_pr_ready_events,
            "active_l1_lanes": self.active_l1_lanes,
            "total_work": self.total_work,
            "prs_per_shard_target": self.prs_per_shard_target,
            "queue_demand": self.queue_demand,
            "active_shards": self.active_shards,
            "spawn_delta": self.spawn_delta,
            "backpressure_active": self.backpressure_active,
            "reason": self.reason,
            "governor": dict(self.governor),
            "next_shard_ids": list(self.next_shard_ids),
        }


@dataclass
class RoutingDecision:
    """Structured outcome for routing a single PR to a CoS shard."""

    pr_number: int
    status: str
    shard_id: str = ""
    holder: str = ""
    lease_token: str = ""
    woke_l0: bool = False
    delivery_state: str = ""
    reason: str = ""
    comms_receipt: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pr_number": self.pr_number,
            "status": self.status,
            "shard_id": self.shard_id,
            "holder": self.holder,
            "lease_token": self.lease_token,
            "woke_l0": self.woke_l0,
            "delivery_state": self.delivery_state,
            "reason": self.reason,
            "comms_receipt": dict(self.comms_receipt),
        }


@dataclass
class ShardOpsReceipt:
    """Structured receipt for shard pre-check, SmartScript ops, and guarded merge."""

    ok: bool
    pr_number: int
    shard_id: str
    reason: str
    lease_acquired: bool = False
    lease_token: str = ""
    lease_released: bool = False
    lease_held_by: str = ""
    dry_run: bool = True
    merge_verify_approved: bool | None = None
    merge_verify: dict[str, Any] | None = None
    smartscripts: dict[str, dict[str, Any]] = field(default_factory=dict)
    requires_llm_judgment: bool = True
    llm_judgment_status: str = "pending_review"
    merged: bool = False
    merge_lock: dict[str, Any] | None = None
    merge_receipt: dict[str, Any] | None = None
    ff_pull_receipt: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "pr_number": self.pr_number,
            "shard_id": self.shard_id,
            "reason": self.reason,
            "lease_acquired": self.lease_acquired,
            "lease_token": self.lease_token,
            "lease_released": self.lease_released,
            "lease_held_by": self.lease_held_by,
            "dry_run": self.dry_run,
            "merge_verify_approved": self.merge_verify_approved,
            "merge_verify": dict(self.merge_verify) if self.merge_verify is not None else None,
            "smartscripts": {k: dict(v) for k, v in self.smartscripts.items()},
            "requires_llm_judgment": self.requires_llm_judgment,
            "llm_judgment_status": self.llm_judgment_status,
            "merged": self.merged,
            "merge_lock": dict(self.merge_lock) if self.merge_lock is not None else None,
            "merge_receipt": dict(self.merge_receipt) if self.merge_receipt is not None else None,
            "ff_pull_receipt": dict(self.ff_pull_receipt) if self.ff_pull_receipt is not None else None,
        }


class CosShardPool:
    """Dynamic CoS shard pool manager with atomic PR leases and `#pr-ready` routing."""

    def __init__(
        self,
        *,
        repo_root: Path | str | None = None,
        ops_dir: Path | str | None = None,
        leases_dir: Path | str | None = None,
        lease_registry: PRLeaseRegistry | None = None,
        governor: DynamicResourceGovernor | None = None,
        default_ttl_sec: float = 300.0,
        prs_per_shard_target: float = 2.0,
        smartscripts_store_dir: Path | str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
        if ops_dir is not None:
            self.ops_dir = Path(ops_dir).resolve()
        else:
            self.ops_dir = (self.repo_root / ".ops").resolve()
        self.default_ttl_sec = _require_finite_float(default_ttl_sec, "default_ttl_sec", minimum=1.0)
        self.prs_per_shard_target = _require_finite_float(
            prs_per_shard_target, "prs_per_shard_target", minimum=0.5
        )
        self.smartscripts_store_dir = (
            Path(smartscripts_store_dir).resolve()
            if smartscripts_store_dir is not None
            else (self.ops_dir / "smartscripts")
        )
        self.governor = (
            governor
            if governor is not None
            else DynamicResourceGovernor(repo_root=self.repo_root)
        )
        if lease_registry is not None:
            self.lease_registry = lease_registry
        else:
            resolved_leases_dir = (
                Path(leases_dir).resolve()
                if leases_dir is not None
                else (self.ops_dir / "autopilot" / "pr_leases")
            )
            self.lease_registry = PRLeaseRegistry(
                leases_dir=resolved_leases_dir,
                repo_root=self.repo_root,
                default_ttl_sec=self.default_ttl_sec,
            )

    # ------------------------------------------------------------------
    # Dynamic scaling planner
    # ------------------------------------------------------------------

    def plan_scaling(
        self,
        *,
        open_prs: int,
        pending_pr_ready_events: int = 0,
        active_l1_lanes: int = 0,
        prs_per_shard_target: float | None = None,
        current_shards: int | None = None,
    ) -> ScalingPlan:
        """Compute dynamic shard spawn delta from queue demand and live host telemetry."""
        target_ratio = (
            _require_finite_float(prs_per_shard_target, "prs_per_shard_target", minimum=0.5)
            if prs_per_shard_target is not None
            else self.prs_per_shard_target
        )
        clean_open_prs = max(0, int(open_prs))
        clean_pending = max(0, int(pending_pr_ready_events))
        clean_l1 = max(0, int(active_l1_lanes))
        total_work = clean_open_prs + clean_pending + clean_l1
        queue_demand = (
            max(1, math.ceil(total_work / target_ratio)) if total_work > 0 else 0
        )

        discovered = self.discover_shards()
        active_shards = (
            len(discovered) if current_shards is None else max(0, int(current_shards))
        )
        gov = dict(self.governor.evaluate())

        gov_reason = ""
        try:
            retry_after_sec = _require_finite_float(gov.get("retry_after_sec", 0.0), "retry_after_sec")
            free_ram_gb = _require_finite_float(gov.get("free_ram_gb", 0.0), "free_ram_gb")
            min_ram_headroom_gb = _require_finite_float(
                gov.get("min_ram_headroom_gb", 0.0), "min_ram_headroom_gb"
            )
            cpu_percent = _require_finite_float(gov.get("cpu_percent", 0.0), "cpu_percent")
            cpu_pause_threshold = _require_finite_float(
                self.governor.cpu_pause_threshold, "cpu_pause_threshold"
            )
            backpressure_active = (
                retry_after_sec > 0.0
                or free_ram_gb < min_ram_headroom_gb
                or cpu_percent >= cpu_pause_threshold
                or not bool(gov.get("can_spawn", False))
            )
        except ValueError:
            backpressure_active = True
            gov_reason = "non_finite_governor_telemetry"

        if backpressure_active:
            spawn_delta = 0
            reason = gov_reason or str(gov.get("reason") or "backpressure_active")
        else:
            deficit = max(0, queue_demand - active_shards)
            headroom_delta = max(0, int(gov.get("recommended_delta", 0)))
            spawn_delta = min(deficit, headroom_delta)
            reason = (
                "scale_up_needed"
                if spawn_delta > 0
                else ("capacity_sufficient" if queue_demand <= active_shards else str(gov.get("reason") or "headroom_available"))
            )

        used_indices: set[int] = set()
        for desc in discovered:
            idx = _extract_cos_index(desc.shard_id)
            if idx is not None:
                used_indices.add(idx)

        next_ids: list[str] = []
        candidate_idx = 1
        while len(next_ids) < spawn_delta:
            if candidate_idx not in used_indices:
                next_ids.append(f"@cos-{candidate_idx}")
                used_indices.add(candidate_idx)
            candidate_idx += 1

        return ScalingPlan(
            open_prs=clean_open_prs,
            pending_pr_ready_events=clean_pending,
            active_l1_lanes=clean_l1,
            total_work=total_work,
            prs_per_shard_target=target_ratio,
            queue_demand=queue_demand,
            active_shards=active_shards,
            spawn_delta=spawn_delta,
            backpressure_active=backpressure_active,
            reason=reason,
            governor=gov,
            next_shard_ids=tuple(next_ids),
        )

    # ------------------------------------------------------------------
    # Directory registration & shard discovery
    # ------------------------------------------------------------------

    def register_shard(
        self,
        shard_id: str,
        conversation_id: str,
        *,
        slot: str = "",
        parent_cid: str = "",
        ops_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        """Register a CoS shard in the comms directory and subscribe it to `#pr-ready`."""
        norm_id = _normalize_shard_id(shard_id)
        target_ops = Path(ops_dir).resolve() if ops_dir is not None else self.ops_dir
        effective_slot = slot.strip() if slot and slot.strip() else norm_id.lstrip("@")
        return register_entry(
            norm_id,
            conversation_id,
            slot=effective_slot,
            role="cos_shard",
            level="L2",
            parent_cid=parent_cid,
            topics=["#pr-ready"],
            ops_dir=target_ops,
        )

    def unregister_shard(
        self,
        shard_id_or_cid: str,
        *,
        ops_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        """Remove a CoS shard from the comms directory by shard_id or conversation_id."""
        target_ops = Path(ops_dir).resolve() if ops_dir is not None else self.ops_dir
        return unregister_entry(shard_id_or_cid, ops_dir=target_ops)

    def discover_shards(self, *, include_shift_cards: bool = True) -> list[ShardDescriptor]:
        """Discover active CoS shards from the comms directory and optional shift cards."""
        lease_counts: dict[str, int] = {}
        for lease in self.lease_registry.list_leases(include_expired=False):
            key = _normalize_shard_id(lease.shard_id) if lease.shard_id else ""
            if key:
                lease_counts[key] = lease_counts.get(key, 0) + 1

        found: dict[str, ShardDescriptor] = {}
        directory = load_directory(self.ops_dir)
        entries = directory.get("entries") if isinstance(directory, dict) else {}
        topics_map = directory.get("topics") if isinstance(directory, dict) else {}
        pr_ready_subs = set(topics_map.get("#pr-ready") or []) if isinstance(topics_map, dict) else set()

        if isinstance(entries, dict):
            for role_key, raw in entries.items():
                if not isinstance(raw, dict):
                    continue
                role = str(raw.get("role") or "")
                slot = str(raw.get("slot") or "")
                entry_topics = tuple(str(t) for t in (raw.get("topics") or []))
                is_sub = role_key in pr_ready_subs or "#pr-ready" in entry_topics
                if not (_is_cos_role(role, slot, role_key) or is_sub):
                    continue
                norm_id = _normalize_shard_id(role_key)
                if norm_id.lower() == "@l0":
                    continue
                cid = str(raw.get("conversation_id") or "").strip()
                found[norm_id] = ShardDescriptor(
                    shard_id=norm_id,
                    conversation_id=cid,
                    slot=slot,
                    role=role or "cos_shard",
                    source="directory",
                    active_leases=lease_counts.get(norm_id, 0),
                    topics=entry_topics,
                    metadata={
                        "level": str(raw.get("level") or ""),
                        "parent_cid": str(raw.get("parent_cid") or ""),
                        "updated_at_utc": str(raw.get("updated_at_utc") or ""),
                    },
                )

        if include_shift_cards:
            cards = discover_shift_cards(ops_dir=resolve_comms_ops_dir(self.ops_dir))
            for card in cards:
                if not isinstance(card, dict):
                    continue
                status = str(card.get("status") or "").strip().lower()
                if status in _INACTIVE_STATUSES or bool(card.get("retired")) or bool(card.get("archived")):
                    continue
                role = str(card.get("role") or "")
                slot = str(card.get("slot") or "")
                role_key = str(card.get("role_key") or "")
                if not _is_cos_role(role, slot, role_key):
                    continue
                raw_id = role_key or slot or role
                if not raw_id:
                    continue
                norm_id = _normalize_shard_id(raw_id)
                if norm_id.lower() == "@l0" or norm_id in found:
                    continue
                cid = str(
                    card.get("conversation_id")
                    or card.get("conversationId")
                    or card.get("cid")
                    or ""
                ).strip()
                found[norm_id] = ShardDescriptor(
                    shard_id=norm_id,
                    conversation_id=cid,
                    slot=slot,
                    role=role or "cos_shard",
                    source="shift_card",
                    active_leases=lease_counts.get(norm_id, 0),
                    topics=("#pr-ready",),
                    metadata={"status": status},
                )

        return sorted(found.values(), key=lambda item: item.shard_id)

    # ------------------------------------------------------------------
    # `#pr-ready` sharded routing & expired lease reclamation
    # ------------------------------------------------------------------

    def route_pr_ready(
        self,
        pr_numbers: Sequence[int],
        *,
        shard_candidates: Sequence[str] | None = None,
        ttl_sec: float | None = None,
        transport: Callable[..., dict[str, Any]] | None = None,
        dry_run: bool = False,
        sender_cid: str = "",
        sender_role: str = "autopilot",
        sender_slot: str = "cos_shard_pool",
    ) -> dict[str, Any]:
        """Deduplicate PRs, claim atomic leases, and route `#pr-ready` to least-loaded shards."""
        clean_ttl = (
            _require_finite_float(ttl_sec, "ttl_sec", minimum=0.0, exclusive_min=True)
            if ttl_sec is not None
            else self.default_ttl_sec
        )
        decisions: list[RoutingDecision] = []
        unique_prs: list[int] = []
        seen_prs: set[int] = set()
        for raw_pr in pr_numbers:
            if isinstance(raw_pr, bool):
                raise ValueError("pr_number must be a positive integer, not bool")  # noqa: TRY004
            pr_num = int(raw_pr)
            if pr_num <= 0:
                decisions.append(
                    RoutingDecision(
                        pr_number=pr_num,
                        status="invalid_pr_number",
                        woke_l0=False,
                        reason="pr_number_must_be_positive",
                    )
                )
                continue
            if pr_num in seen_prs:
                continue
            seen_prs.add(pr_num)
            unique_prs.append(pr_num)

        discovered = self.discover_shards()
        discovered_by_id = {d.shard_id: d for d in discovered}

        if shard_candidates is not None:
            candidates = sorted(
                {
                    _normalize_shard_id(s)
                    for s in shard_candidates
                    if str(s or "").strip() and _normalize_shard_id(s).lower() != "@l0"
                }
            )
        else:
            candidates = sorted(discovered_by_id.keys())

        active_leases = self.lease_registry.list_leases(include_expired=False)
        load_by_shard: dict[str, int] = {cid: 0 for cid in candidates}
        for lease in active_leases:
            norm_holder = _normalize_shard_id(lease.shard_id) if lease.shard_id else ""
            if norm_holder in load_by_shard:
                load_by_shard[norm_holder] += 1

        woke_l0_any = False

        active_by_pr = {lease.pr_number: lease for lease in active_leases}
        for pr_num in unique_prs:
            existing = active_by_pr.get(pr_num)
            if existing is not None:
                decisions.append(
                    RoutingDecision(
                        pr_number=pr_num,
                        status="already_leased",
                        shard_id=existing.shard_id,
                        holder=existing.shard_id,
                        woke_l0=False,
                        reason="active_lease_exists",
                    )
                )
                continue

            if not candidates:
                decisions.append(
                    RoutingDecision(
                        pr_number=pr_num,
                        status="no_shards_available",
                        woke_l0=False,
                        reason="no_registered_cos_shards",
                    )
                )
                continue

            chosen_shard = min(candidates, key=lambda sid: (load_by_shard.get(sid, 0), sid))
            shard_desc = discovered_by_id.get(chosen_shard)
            shard_cid = shard_desc.conversation_id if shard_desc is not None else ""

            if dry_run:
                load_by_shard[chosen_shard] = load_by_shard.get(chosen_shard, 0) + 1
                decisions.append(
                    RoutingDecision(
                        pr_number=pr_num,
                        status="dry_run_routed",
                        shard_id=chosen_shard,
                        holder=chosen_shard,
                        woke_l0=False,
                        delivery_state="dry_run",
                        reason="dry_run",
                    )
                )
                continue

            # Comms redacts tokens. Bind each dispatch to one lease generation
            # so an old message can never resolve to a recycled shard's lease.
            route_id = uuid.uuid4().hex
            claim = self.lease_registry.claim_pr(
                pr_num,
                chosen_shard,
                conversation_id=shard_cid,
                ttl_sec=clean_ttl,
                action="pr_ready_review",
                metadata={"routed_by": sender_slot, "route_id": route_id},
                allow_same_owner_reenter=False,
            )
            if not claim.acquired:
                holder_id = claim.holder.shard_id if claim.holder else ""
                decisions.append(
                    RoutingDecision(
                        pr_number=pr_num,
                        status="already_leased",
                        shard_id=holder_id,
                        holder=holder_id,
                        lease_token=claim.lease_token,
                        woke_l0=False,
                        reason=claim.reason or "lease_contention",
                    )
                )
                continue

            load_by_shard[chosen_shard] = load_by_shard.get(chosen_shard, 0) + 1
            comms_receipt = send_comms_message(
                to=chosen_shard,
                kind="PR_READY",
                message=f"PR #{pr_num} leased to {chosen_shard} for review and merge.",
                payload={
                    "pr_number": pr_num,
                    "shard_id": chosen_shard,
                    "route_id": route_id,
                },
                sender_cid=sender_cid,
                sender_role=sender_role,
                sender_slot=sender_slot,
                ops_dir=self.ops_dir,
                transport=transport,
            )
            woke_l0 = bool(comms_receipt.get("woke_l0", False))
            if woke_l0:
                woke_l0_any = True
            decisions.append(
                RoutingDecision(
                    pr_number=pr_num,
                    status="routed",
                    shard_id=chosen_shard,
                    holder=chosen_shard,
                    lease_token=claim.lease_token,
                    woke_l0=woke_l0,
                    delivery_state=str(comms_receipt.get("delivery_state") or ""),
                    reason="claimed_and_dispatched",
                    comms_receipt=dict(comms_receipt),
                )
            )

        routed_count = sum(1 for d in decisions if d.status in {"routed", "dry_run_routed"})
        skipped_count = sum(1 for d in decisions if d.status == "already_leased")
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "candidates": candidates,
            "routed_count": routed_count,
            "skipped_count": skipped_count,
            "woke_l0": woke_l0_any,
            "decisions": [d.to_dict() for d in decisions],
        }

    def reclaim_and_reroute_expired(
        self,
        *,
        shard_candidates: Sequence[str] | None = None,
        ttl_sec: float | None = None,
        transport: Callable[..., dict[str, Any]] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Reap expired PR leases and reroute those PRs to healthy CoS shards."""
        reaped = self.lease_registry.reap_expired_leases()
        reaped_prs: list[int] = []
        seen: set[int] = set()
        for item in reaped:
            raw_num = item.get("pr_number") if isinstance(item, Mapping) else None
            if raw_num is not None and not isinstance(raw_num, bool):
                num = int(raw_num)
                if num > 0 and num not in seen:
                    seen.add(num)
                    reaped_prs.append(num)

        if not reaped_prs:
            return {
                "ok": True,
                "reaped_count": 0,
                "reaped_prs": [],
                "reroute": {
                    "ok": True,
                    "dry_run": bool(dry_run),
                    "candidates": [],
                    "routed_count": 0,
                    "skipped_count": 0,
                    "woke_l0": False,
                    "decisions": [],
                },
            }

        reroute = self.route_pr_ready(
            reaped_prs,
            shard_candidates=shard_candidates,
            ttl_sec=ttl_sec,
            transport=transport,
            dry_run=dry_run,
        )
        return {
            "ok": True,
            "reaped_count": len(reaped_prs),
            "reaped_prs": reaped_prs,
            "reroute": reroute,
        }

    # ------------------------------------------------------------------
    # Paired $0 SmartScripts + MergeVerifyPipeline + LLM judgment boundary
    # ------------------------------------------------------------------

    def _build_smartscript_inputs(
        self,
        skill_id: str,
        *,
        pr_ev: PREligibilityResult,
        repo_path: Path,
        dry_run: bool,
    ) -> dict[str, Any]:
        spec = get_fleet_spec(skill_id)
        allowed_names = {param.name for param in spec.input_schema}
        candidate_values: dict[str, Any] = {
            "repo_root": str(repo_path),
            "pr_number": pr_ev.pr_number,
            "branch": pr_ev.head_ref,
            "branch_name": pr_ev.head_ref,
            "head_ref": pr_ev.head_ref,
            "dry_run": bool(dry_run),
        }
        return {
            key: value
            for key, value in candidate_values.items()
            if key in allowed_names and (value != "" or key in {"dry_run"})
        }

    def run_shard_precheck_and_ops(
        self,
        pr_spec: int | Mapping[str, Any] | PREligibilityResult,
        shard_id: str,
        *,
        conversation_id: str = "",
        lease_token: str | None = None,
        lane_id: str = "",
        done_json_path: Path | str = "",
        run_merge_verify: bool = True,
        smartscripts: Sequence[str] = ("merge-closeout", "retire-and-prune", "ci-unblock"),
        dry_run: bool = True,
        llm_approval: Mapping[str, Any] | bool | None = None,
        keep_lease_for_review: bool = False,
        ttl_sec: float | None = None,
        verify_pipeline: Any = None,
        merge_runner: Callable[..., Any] | None = None,
        repo_root: Path | str | None = None,
        smartscripts_store_dir: Path | str | None = None,
    ) -> ShardOpsReceipt:
        """Consume a routed lease or claim an unrouted PR, then verify and guard mutation."""
        pr_ev = _coerce_pr_eligibility(pr_spec)
        norm_shard = _normalize_shard_id(shard_id)
        target_repo = Path(repo_root).resolve() if repo_root is not None else self.repo_root
        store_dir = (
            Path(smartscripts_store_dir).resolve()
            if smartscripts_store_dir is not None
            else self.smartscripts_store_dir
        )

        clean_ttl = (
            _require_finite_float(ttl_sec, "ttl_sec", minimum=0.0, exclusive_min=True)
            if ttl_sec is not None
            else self.default_ttl_sec
        )
        if lease_token is not None:
            claim = self.lease_registry.validate_lease(
                pr_ev.pr_number, norm_shard, lease_token=lease_token
            )
        else:
            claim = self.lease_registry.claim_pr(
                pr_ev.pr_number,
                norm_shard,
                conversation_id=conversation_id,
                ttl_sec=clean_ttl,
                action="review_and_merge",
            )
        if not claim.acquired:
            return ShardOpsReceipt(
                ok=False,
                pr_number=pr_ev.pr_number,
                shard_id=norm_shard,
                reason=claim.reason,
                lease_acquired=False,
                lease_token="",
                lease_released=False,
                lease_held_by=claim.holder.shard_id if claim.holder else "",
                dry_run=bool(dry_run),
                requires_llm_judgment=True,
                llm_judgment_status="blocked_by_lease",
            )

        receipt = ShardOpsReceipt(
            ok=False,
            pr_number=pr_ev.pr_number,
            shard_id=norm_shard,
            reason="precheck_incomplete",
            lease_acquired=True,
            lease_token=claim.lease_token,
            lease_held_by=norm_shard,
            dry_run=dry_run,
        )
        try:
            approved, receipt.llm_judgment_status, _ = _interpret_llm_approval(llm_approval)
            if run_merge_verify:
                pipeline = verify_pipeline if verify_pipeline is not None else MergeVerifyPipeline(target_repo)
                result = pipeline.verify(pr_ev)
                receipt.merge_verify = _to_plain_dict(result)
                verdict = getattr(result, "approved", receipt.merge_verify.get("approved"))
                receipt.merge_verify_approved = verdict is True
                if not receipt.merge_verify_approved:
                    receipt.reason = str(receipt.merge_verify.get("reason") or "merge_verify_blocked")
                    return receipt
            elif approved and not dry_run:
                receipt.reason = "merge_verify_required"
                return receipt

            for skill_id in smartscripts:
                skill = str(skill_id or "").strip()
                if not skill:
                    continue
                # The closeout workflow itself calls gh pr merge. Plan it here,
                # then run its live CI gate and a single guarded merge below.
                plan_only = dry_run or skill == "merge-closeout"
                if not plan_only:
                    ownership = self.lease_registry.validate_lease(
                        pr_ev.pr_number, norm_shard, lease_token=claim.lease_token
                    )
                    if not ownership.acquired:
                        receipt.reason = ownership.reason
                        return receipt
                try:
                    inputs = self._build_smartscript_inputs(
                        skill, pr_ev=pr_ev, repo_path=target_repo, dry_run=plan_only,
                    )
                    if skill == "retire-and-prune":
                        inputs.update(lane_id=lane_id, done_json_path=str(done_json_path))
                    script = run_fleet_script(
                        skill, inputs, store_dir=store_dir, sandbox=target_repo, dry_run=plan_only,
                    )
                    outcome = _to_plain_dict(script)
                except Exception as exc:  # noqa: BLE001
                    outcome = {"success": False, "skill_id": skill, "error": f"{type(exc).__name__}: {exc}"}
                receipt.smartscripts[skill] = {**outcome, "dry_run": plan_only}
                if outcome.get("success", outcome.get("ok")) is not True:
                    receipt.reason = f"smartscript_failed:{skill}"
                    return receipt

            if llm_approval is None:
                receipt.ok = True
                receipt.reason = "awaiting_llm_judgment"
                return receipt
            if not approved:
                receipt.reason = "llm_judgment_rejected"
                return receipt
            if dry_run:
                receipt.ok = True
                receipt.reason = "dry_run_approved"
                return receipt

            runner = merge_runner or _default_merge_runner
            merge_cmd = ["gh", "pr", "merge", str(pr_ev.pr_number), "--squash", "--delete-branch"]
            if "merge-closeout" in receipt.smartscripts:
                validate_ci = get_fleet_callable_registry()["fleet.merge.validate_ci"]
                ci = validate_ci(repo_root=str(target_repo), pr_number=pr_ev.pr_number)
                receipt.smartscripts["merge-closeout"]["live_ci"] = ci
                if ci.get("exit_code") != 0 or ci.get("ci_green") is not True or not ci.get("head_ref_oid"):
                    receipt.reason = "merge_closeout_ci_failed"
                    return receipt
                merge_cmd.extend(["--match-head-commit", ci["head_ref_oid"]])

            with self.lease_registry.main_merge_lock(norm_shard, pr_number=pr_ev.pr_number) as lock:
                receipt.merge_lock = lock.to_dict()
                # Waiting for other mergers counts against the original lease.
                active = self.lease_registry.renew_lease(
                    pr_ev.pr_number, norm_shard, lease_token=claim.lease_token,
                    ttl_sec=clean_ttl,
                )
                if not active.acquired:
                    receipt.reason = active.reason
                    return receipt
                receipt.merge_receipt = _normalize_cmd_result(runner(merge_cmd, cwd=target_repo), merge_cmd)
                if not receipt.merge_receipt["ok"]:
                    receipt.reason = "gh_pr_merge_failed"
                    return receipt
                receipt.merged = True
                ff_cmd = ["git", "pull", "--ff-only", "origin", "main"]
                receipt.ff_pull_receipt = _normalize_cmd_result(runner(ff_cmd, cwd=target_repo), ff_cmd)
                receipt.ok = receipt.ff_pull_receipt["ok"]
                receipt.reason = "merged_and_synced" if receipt.ok else "git_ff_pull_failed"
                return receipt
        finally:
            if not keep_lease_for_review:
                released = self.lease_registry.release_lease(
                    pr_ev.pr_number, norm_shard, lease_token=claim.lease_token,
                )
                receipt.lease_released = bool(released.get("released", False))
