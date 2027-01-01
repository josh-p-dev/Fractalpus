"""Cross-OS exact-PID zombie reaper dry-run verifier (FP-3 #8998)."""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

UNSAFE_PID_REJECTED = "UNSAFE_PID_REJECTED"
SUPPORTED_OS_PROFILES = frozenset({"win32", "darwin", "linux"})

_UNSAFE_KILL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pkill", re.compile(r"\bpkill\b", re.IGNORECASE)),
    ("killall", re.compile(r"\bkillall\b", re.IGNORECASE)),
    ("taskkill /IM", re.compile(r"\btaskkill\b.*?/im\b", re.IGNORECASE | re.DOTALL)),
    ("wmic where name=", re.compile(r"\bwmic\b.*?\bwhere\b.*?\bname\s*=", re.IGNORECASE | re.DOTALL)),
    ("wildcard '*'", re.compile(r"\*")),
    ("wildcard '?'", re.compile(r"\?")),
)


@dataclass(frozen=True, slots=True)
class ReapCandidate:
    """Candidate process described for exact-PID zombie reap verification."""

    pid: Any
    node_id: str = ""
    start_time_utc: str | None = None
    expected_start_time_utc: str | None = None
    image_name: str | None = None
    command: str | None = None
    force: bool = False

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReapCandidate:
        """Build a ReapCandidate from a raw mapping."""
        raw_node_id = data.get("node_id")
        node_id = str(raw_node_id).strip() if raw_node_id is not None else ""

        def _opt_str(key: str) -> str | None:
            val = data.get(key)
            if val is None:
                return None
            return val if isinstance(val, str) else str(val)

        return cls(
            pid=data.get("pid"),
            node_id=node_id,
            start_time_utc=_opt_str("start_time_utc"),
            expected_start_time_utc=_opt_str("expected_start_time_utc"),
            image_name=_opt_str("image_name"),
            command=_opt_str("command"),
            force=bool(data.get("force", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize this ReapCandidate to a plain JSON-safe dictionary."""
        return {
            "pid": self.pid,
            "node_id": self.node_id,
            "start_time_utc": self.start_time_utc,
            "expected_start_time_utc": self.expected_start_time_utc,
            "image_name": self.image_name,
            "command": self.command,
            "force": self.force,
        }


@dataclass(frozen=True, slots=True)
class ReapPlan:
    """Dry-run verification result for a single reap candidate."""

    ok: bool
    pid: int | None
    node_id: str
    os_profile: str
    command: list[str] = field(default_factory=list)
    reason_code: str = ""
    detail: str = ""
    start_time_utc: str | None = None
    expected_start_time_utc: str | None = None
    dry_run: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Serialize this ReapPlan to a plain JSON-safe dictionary."""
        return {
            "ok": self.ok,
            "pid": self.pid,
            "node_id": self.node_id,
            "os_profile": self.os_profile,
            "command": list(self.command),
            "reason_code": self.reason_code,
            "detail": self.detail,
            "start_time_utc": self.start_time_utc,
            "expected_start_time_utc": self.expected_start_time_utc,
            "dry_run": self.dry_run,
        }


@dataclass
class ZombieReapVerificationReport:
    """Aggregate dry-run report for a batch of zombie reap candidates."""

    ok: bool
    os_profile: str
    checked_count: int
    approved_plans: list[ReapPlan] = field(default_factory=list)
    rejected_plans: list[ReapPlan] = field(default_factory=list)
    violation_codes: list[str] = field(default_factory=list)
    dry_run: bool = True
    checked_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        """Serialize this report to a plain JSON-safe dictionary."""
        return {
            "ok": self.ok,
            "os_profile": self.os_profile,
            "checked_count": self.checked_count,
            "approved_plans": [p.to_dict() for p in self.approved_plans],
            "rejected_plans": [p.to_dict() for p in self.rejected_plans],
            "violation_codes": list(self.violation_codes),
            "dry_run": self.dry_run,
            "checked_at": self.checked_at,
        }


def normalize_os_profile(os_profile: str | None) -> str | None:
    """Return a canonical supported OS profile ('win32', 'darwin', 'linux') or None."""
    if not isinstance(os_profile, str):
        return None
    normalized = os_profile.strip().lower()
    if normalized in SUPPORTED_OS_PROFILES:
        return normalized
    return None


def parse_utc_iso_timestamp(value: str | None) -> datetime | None:
    """Parse a non-empty timezone-aware ISO-8601 UTC timestamp, or return None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() != timedelta(0):
        return None
    return dt.astimezone(timezone.utc)


def contains_unsafe_kill_pattern(text: str | None) -> str | None:
    """Return the matched unsafe kill pattern label if present, else None."""
    if not isinstance(text, str) or not text:
        return None
    for label, pattern in _UNSAFE_KILL_PATTERNS:
        if pattern.search(text):
            return label
    return None


def validate_exact_numeric_pid(pid: Any) -> int | None:
    """Return pid if it is an exact int > 1 (rejecting bool, float, str, None)."""
    if isinstance(pid, bool) or not isinstance(pid, int):
        return None
    if pid <= 1:
        return None
    return pid


def build_exact_pid_reap_command(pid: int, os_profile: str, *, force: bool = False) -> list[str]:
    """Build a dry-run exact-PID termination command for a supported OS profile."""
    valid_pid = validate_exact_numeric_pid(pid)
    norm_os = normalize_os_profile(os_profile)
    if valid_pid is None or norm_os is None:
        raise ValueError(UNSAFE_PID_REJECTED)
    if norm_os == "win32":
        return ["taskkill", "/PID", str(valid_pid), "/T", "/F"]
    signal = "-9" if force else "-TERM"
    return ["kill", signal, str(valid_pid)]


def _normalize_candidate(candidate: ReapCandidate | Mapping[str, Any]) -> ReapCandidate:
    if isinstance(candidate, ReapCandidate):
        return candidate
    if isinstance(candidate, Mapping):
        return ReapCandidate.from_dict(candidate)
    raise TypeError(f"Expected ReapCandidate or Mapping, got {type(candidate).__name__}")


def _reject_plan(
    *,
    pid: int | None,
    node_id: str,
    os_profile: str,
    detail: str,
    start_time_utc: str | None = None,
    expected_start_time_utc: str | None = None,
) -> ReapPlan:
    return ReapPlan(
        ok=False,
        pid=pid,
        node_id=node_id,
        os_profile=os_profile,
        command=[],
        reason_code=UNSAFE_PID_REJECTED,
        detail=detail,
        start_time_utc=start_time_utc,
        expected_start_time_utc=expected_start_time_utc,
        dry_run=True,
    )


def verify_reap_candidate(
    candidate: ReapCandidate | Mapping[str, Any],
    *,
    os_profile: str | None,
    nodes: Iterable[Any] | None = None,
    audit_report: Any | None = None,
) -> ReapPlan:
    """Verify a single reap candidate fail-closed and return a dry-run ReapPlan."""
    from fractalpus.supervisor.shift_graph_auditor import (
        ShiftGraphAuditReport,
        ShiftNode,
        audit_shift_graph,
        is_retired_status,
    )

    cand = _normalize_candidate(candidate)
    node_id = str(cand.node_id or "").strip()
    raw_os = str(os_profile or "").strip()
    norm_os = normalize_os_profile(os_profile)

    if norm_os is None:
        return _reject_plan(
            pid=validate_exact_numeric_pid(cand.pid),
            node_id=node_id,
            os_profile=raw_os,
            detail=f"Unsupported or missing OS profile: {os_profile!r}.",
            start_time_utc=cand.start_time_utc,
            expected_start_time_utc=cand.expected_start_time_utc,
        )

    valid_pid = validate_exact_numeric_pid(cand.pid)
    if valid_pid is None:
        return _reject_plan(
            pid=None,
            node_id=node_id,
            os_profile=norm_os,
            detail=f"Invalid exact numeric PID: {cand.pid!r}.",
            start_time_utc=cand.start_time_utc,
            expected_start_time_utc=cand.expected_start_time_utc,
        )

    for field_name, field_value in (
        ("command", cand.command),
        ("image_name", cand.image_name),
        ("node_id", node_id),
    ):
        matched_pattern = contains_unsafe_kill_pattern(field_value)
        if matched_pattern is not None:
            return _reject_plan(
                pid=valid_pid,
                node_id=node_id,
                os_profile=norm_os,
                detail=f"Unsafe kill pattern ({matched_pattern}) detected in {field_name}.",
                start_time_utc=cand.start_time_utc,
                expected_start_time_utc=cand.expected_start_time_utc,
            )

    actual_start = parse_utc_iso_timestamp(cand.start_time_utc)
    expected_start = parse_utc_iso_timestamp(cand.expected_start_time_utc)
    if actual_start is None or expected_start is None:
        return _reject_plan(
            pid=valid_pid,
            node_id=node_id,
            os_profile=norm_os,
            detail=(
                "Both start_time_utc and expected_start_time_utc must be valid "
                "timezone-aware ISO-8601 UTC timestamps."
            ),
            start_time_utc=cand.start_time_utc,
            expected_start_time_utc=cand.expected_start_time_utc,
        )
    if actual_start != expected_start:
        return _reject_plan(
            pid=valid_pid,
            node_id=node_id,
            os_profile=norm_os,
            detail=(
                f"Start-time mismatch for PID {valid_pid}: "
                f"observed {cand.start_time_utc!r} != expected {cand.expected_start_time_utc!r}."
            ),
            start_time_utc=cand.start_time_utc,
            expected_start_time_utc=cand.expected_start_time_utc,
        )

    if not node_id:
        return _reject_plan(
            pid=valid_pid,
            node_id=node_id,
            os_profile=norm_os,
            detail=f"PID {valid_pid} is missing a shift-graph node_id.",
            start_time_utc=cand.start_time_utc,
            expected_start_time_utc=cand.expected_start_time_utc,
        )

    if nodes is None:
        return _reject_plan(
            pid=valid_pid,
            node_id=node_id,
            os_profile=norm_os,
            detail=f"Cannot verify shift-graph ownership for PID {valid_pid}: no nodes provided.",
            start_time_utc=cand.start_time_utc,
            expected_start_time_utc=cand.expected_start_time_utc,
        )

    normalized_nodes: list[ShiftNode] = []
    node_map: dict[str, ShiftNode] = {}
    for raw_node in nodes:
        if isinstance(raw_node, ShiftNode):
            node_obj = raw_node
        elif isinstance(raw_node, Mapping):
            node_obj = ShiftNode.from_dict(raw_node)
        else:
            raise TypeError(f"Expected ShiftNode or Mapping, got {type(raw_node).__name__}")
        normalized_nodes.append(node_obj)
        if node_obj.node_id and node_obj.node_id not in node_map:
            node_map[node_obj.node_id] = node_obj

    target_node = node_map.get(node_id)
    if target_node is None:
        return _reject_plan(
            pid=valid_pid,
            node_id=node_id,
            os_profile=norm_os,
            detail=f"Unowned PID {valid_pid}: shift node '{node_id}' not found in shift graph.",
            start_time_utc=cand.start_time_utc,
            expected_start_time_utc=cand.expected_start_time_utc,
        )

    effective_audit: ShiftGraphAuditReport | Any
    if audit_report is None:
        effective_audit = audit_shift_graph(normalized_nodes)
    else:
        effective_audit = audit_report

    orphan_ids = set(getattr(effective_audit, "orphan_node_ids", ()))
    is_retired = is_retired_status(target_node.status)
    is_orphan = node_id in orphan_ids
    if not (is_retired or is_orphan):
        return _reject_plan(
            pid=valid_pid,
            node_id=node_id,
            os_profile=norm_os,
            detail=(
                f"Refusing to reap PID {valid_pid}: shift node '{node_id}' is active and healthy."
            ),
            start_time_utc=cand.start_time_utc,
            expected_start_time_utc=cand.expected_start_time_utc,
        )

    if "pid" in target_node.metadata and target_node.metadata["pid"] is not None:
        meta_pid = validate_exact_numeric_pid(target_node.metadata["pid"])
        if meta_pid != valid_pid:
            return _reject_plan(
                pid=valid_pid,
                node_id=node_id,
                os_profile=norm_os,
                detail=(
                    f"PID mismatch for shift node '{node_id}': "
                    f"candidate PID {valid_pid} != metadata PID {target_node.metadata['pid']!r}."
                ),
                start_time_utc=cand.start_time_utc,
                expected_start_time_utc=cand.expected_start_time_utc,
            )

    cmd = build_exact_pid_reap_command(valid_pid, norm_os, force=cand.force)
    ownership_reason = "retired" if is_retired else "orphaned"
    return ReapPlan(
        ok=True,
        pid=valid_pid,
        node_id=node_id,
        os_profile=norm_os,
        command=cmd,
        reason_code="VERIFIED_ORPHAN_REAP",
        detail=(
            f"Verified exact-PID dry-run reap for {ownership_reason} shift node "
            f"'{node_id}' (PID {valid_pid})."
        ),
        start_time_utc=cand.start_time_utc,
        expected_start_time_utc=cand.expected_start_time_utc,
        dry_run=True,
    )


def verify_zombie_reap_targets(
    candidates: Iterable[ReapCandidate | Mapping[str, Any]],
    *,
    os_profile: str | None,
    nodes: Iterable[Any] | None = None,
    audit_report: Any | None = None,
) -> ZombieReapVerificationReport:
    """Verify a batch of reap candidates fail-closed and return a dry-run report."""
    from fractalpus.supervisor.shift_graph_auditor import ShiftNode, audit_shift_graph

    cand_list = [_normalize_candidate(c) for c in candidates]
    raw_os = str(os_profile or "").strip()
    norm_os = normalize_os_profile(os_profile)

    if norm_os is None:
        rejected = [
            _reject_plan(
                pid=validate_exact_numeric_pid(cand.pid),
                node_id=str(cand.node_id or "").strip(),
                os_profile=raw_os,
                detail=f"Unsupported or missing OS profile: {os_profile!r}.",
                start_time_utc=cand.start_time_utc,
                expected_start_time_utc=cand.expected_start_time_utc,
            )
            for cand in cand_list
        ]
        return ZombieReapVerificationReport(
            ok=False,
            os_profile=raw_os,
            checked_count=len(cand_list),
            approved_plans=[],
            rejected_plans=rejected,
            violation_codes=[UNSAFE_PID_REJECTED],
            dry_run=True,
        )

    normalized_nodes: list[ShiftNode] | None = None
    effective_audit = audit_report
    if nodes is not None:
        normalized_nodes = []
        for raw_node in nodes:
            if isinstance(raw_node, ShiftNode):
                normalized_nodes.append(raw_node)
            elif isinstance(raw_node, Mapping):
                normalized_nodes.append(ShiftNode.from_dict(raw_node))
            else:
                raise TypeError(f"Expected ShiftNode or Mapping, got {type(raw_node).__name__}")
        if effective_audit is None:
            effective_audit = audit_shift_graph(normalized_nodes)

    approved_plans: list[ReapPlan] = []
    rejected_plans: list[ReapPlan] = []
    for cand in cand_list:
        plan = verify_reap_candidate(
            cand,
            os_profile=norm_os,
            nodes=normalized_nodes,
            audit_report=effective_audit,
        )
        if plan.ok:
            approved_plans.append(plan)
        else:
            rejected_plans.append(plan)

    violation_codes = sorted({p.reason_code for p in rejected_plans if p.reason_code})
    return ZombieReapVerificationReport(
        ok=not rejected_plans,
        os_profile=norm_os,
        checked_count=len(cand_list),
        approved_plans=approved_plans,
        rejected_plans=rejected_plans,
        violation_codes=violation_codes,
        dry_run=True,
    )
