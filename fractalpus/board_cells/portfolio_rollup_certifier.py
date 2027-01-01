"""Portfolio-level epic and mega-epic rollup certifier for Fractalpus board cells."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

VALID_ROLLUP_STATUSES: tuple[str, ...] = (
    "open",
    "in-progress",
    "in-review",
    "closed",
    "certified",
)


@dataclass(frozen=True)
class SubIssueStatus:
    """Normalized state and PR receipt metadata for a single sub-issue."""

    issue_id: str
    title: str = ""
    state: str = "open"
    status_label: str = ""
    pr_ref: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    merged: bool = False
    merge_sha: str = ""
    closed: bool = False
    has_pr_receipt: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize this sub-issue status to a JSON-compatible dictionary."""
        return {
            "issue_id": self.issue_id,
            "title": self.title,
            "state": self.state,
            "status_label": self.status_label,
            "pr_ref": self.pr_ref,
            "pr_number": self.pr_number,
            "pr_url": self.pr_url,
            "merged": self.merged,
            "merge_sha": self.merge_sha,
            "closed": self.closed,
            "has_pr_receipt": self.has_pr_receipt,
        }


@dataclass(frozen=True)
class EpicRollupStatus:
    """Fail-closed rollup certification status for a single epic."""

    epic_id: str
    title: str = ""
    state: str = "open"
    status: str = "open"
    sub_issues: tuple[SubIssueStatus, ...] = ()
    closed_count: int = 0
    open_count: int = 0
    total_count: int = 0
    completion_ratio: float = 0.0
    missing_pr_issue_ids: tuple[str, ...] = ()
    open_issue_ids: tuple[str, ...] = ()
    blocking_issue_ids: tuple[str, ...] = ()
    certified: bool = False
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize this epic rollup status to a JSON-compatible dictionary."""
        return {
            "epic_id": self.epic_id,
            "title": self.title,
            "state": self.state,
            "status": self.status,
            "sub_issues": [item.to_dict() for item in self.sub_issues],
            "closed_count": self.closed_count,
            "open_count": self.open_count,
            "total_count": self.total_count,
            "completion_ratio": self.completion_ratio,
            "missing_pr_issue_ids": list(self.missing_pr_issue_ids),
            "open_issue_ids": list(self.open_issue_ids),
            "blocking_issue_ids": list(self.blocking_issue_ids),
            "certified": self.certified,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class MegaEpicCertificationReceipt:
    """Fail-closed certification receipt for a mega-epic portfolio rollup."""

    mega_epic_id: str
    title: str = ""
    status: str = "open"
    certified: bool = False
    completion_ratio: float = 0.0
    epic_count: int = 0
    closed_epic_count: int = 0
    total_sub_issues: int = 0
    closed_sub_issues: int = 0
    open_sub_issues: int = 0
    epics: tuple[EpicRollupStatus, ...] = ()
    blocking_issue_ids: tuple[str, ...] = ()
    open_issue_ids: tuple[str, ...] = ()
    missing_pr_issue_ids: tuple[str, ...] = ()
    disjointness_ok: bool | None = None
    disjointness_conflict_count: int = 0
    reasons: tuple[str, ...] = ()
    timestamp_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this certification receipt to a JSON-compatible dictionary."""
        return {
            "mega_epic_id": self.mega_epic_id,
            "title": self.title,
            "status": self.status,
            "certified": self.certified,
            "completion_ratio": self.completion_ratio,
            "epic_count": self.epic_count,
            "closed_epic_count": self.closed_epic_count,
            "total_sub_issues": self.total_sub_issues,
            "closed_sub_issues": self.closed_sub_issues,
            "open_sub_issues": self.open_sub_issues,
            "epics": [epic.to_dict() for epic in self.epics],
            "blocking_issue_ids": list(self.blocking_issue_ids),
            "open_issue_ids": list(self.open_issue_ids),
            "missing_pr_issue_ids": list(self.missing_pr_issue_ids),
            "disjointness_ok": self.disjointness_ok,
            "disjointness_conflict_count": self.disjointness_conflict_count,
            "reasons": list(self.reasons),
            "timestamp_utc": self.timestamp_utc,
        }


def _extract_id(data: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        val = data.get(key)
        if val is not None and not isinstance(val, bool):
            text = str(val).strip()
            if text:
                return text
    return ""


def _extract_status_label(data: Mapping[str, Any]) -> str:
    for key in ("status_label", "status"):
        raw = data.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    labels = data.get("labels")
    if isinstance(labels, (list, tuple)):
        candidates: list[str] = []
        for item in labels:
            if isinstance(item, str):
                name = item.strip()
            elif isinstance(item, Mapping):
                raw_name = item.get("name")
                name = str(raw_name).strip() if raw_name is not None else ""
            else:
                name = ""
            if name:
                candidates.append(name)
        for name in candidates:
            low = name.lower()
            if low.startswith("status:") or "in-review" in low or "in-progress" in low:
                return name
    return ""


def _parse_pr_number(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        text = raw.strip().lstrip("#")
        if text.isdigit():
            value = int(text)
            return value if value > 0 else None
    return None


def _compute_has_pr_receipt(
    *,
    pr_ref: str,
    pr_number: int | None,
    pr_url: str,
    merged: bool,
    merge_sha: str,
) -> bool:
    return bool(
        pr_ref
        or pr_url
        or merge_sha
        or (isinstance(pr_number, int) and pr_number > 0)
        or merged
    )


def _dedupe_ids(ids: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for item in ids:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return tuple(result)


def normalize_sub_issue(entry: SubIssueStatus | Mapping[str, Any]) -> SubIssueStatus:
    """Normalize a SubIssueStatus or mapping into a canonical SubIssueStatus."""
    if isinstance(entry, SubIssueStatus):
        state = entry.state.strip().lower() or "open"
        closed = bool(entry.closed or state == "closed")
        pr_number = _parse_pr_number(entry.pr_number)
        pr_ref = entry.pr_ref.strip()
        pr_url = entry.pr_url.strip()
        merge_sha = entry.merge_sha.strip()
        merged = bool(entry.merged)
        has_pr_receipt = bool(
            entry.has_pr_receipt
            or _compute_has_pr_receipt(
                pr_ref=pr_ref,
                pr_number=pr_number,
                pr_url=pr_url,
                merged=merged,
                merge_sha=merge_sha,
            )
        )
        return SubIssueStatus(
            issue_id=str(entry.issue_id).strip(),
            title=entry.title.strip(),
            state=state,
            status_label=entry.status_label.strip(),
            pr_ref=pr_ref,
            pr_number=pr_number,
            pr_url=pr_url,
            merged=merged,
            merge_sha=merge_sha,
            closed=closed,
            has_pr_receipt=has_pr_receipt,
        )

    if not isinstance(entry, Mapping):
        raise TypeError(
            f"entry must be a SubIssueStatus or Mapping, got {type(entry).__name__}."
        )

    issue_id = _extract_id(entry, ("issue_id", "number", "id"))
    title = str(entry.get("title") or "").strip()
    state = str(entry.get("state") or "open").strip().lower() or "open"
    status_label = _extract_status_label(entry)
    pr_ref = str(entry.get("pr_ref") or "").strip()
    pr_number = _parse_pr_number(entry.get("pr_number"))
    pr_url = str(entry.get("pr_url") or "").strip()
    merged = bool(entry.get("merged", False))
    merge_sha = str(entry.get("merge_sha") or "").strip()
    closed = bool(entry.get("closed", False) or state == "closed")
    has_pr_receipt = _compute_has_pr_receipt(
        pr_ref=pr_ref,
        pr_number=pr_number,
        pr_url=pr_url,
        merged=merged,
        merge_sha=merge_sha,
    )
    return SubIssueStatus(
        issue_id=issue_id,
        title=title,
        state=state,
        status_label=status_label,
        pr_ref=pr_ref,
        pr_number=pr_number,
        pr_url=pr_url,
        merged=merged,
        merge_sha=merge_sha,
        closed=closed,
        has_pr_receipt=has_pr_receipt,
    )


def rollup_epic_status(entry: EpicRollupStatus | Mapping[str, Any]) -> EpicRollupStatus:
    """Compute a fail-closed rollup certification status for an epic."""
    if isinstance(entry, EpicRollupStatus):
        epic_id = str(entry.epic_id).strip()
        title = entry.title.strip()
        state = entry.state.strip().lower() or "open"
        raw_sub_issues: Sequence[SubIssueStatus | Mapping[str, Any]] = entry.sub_issues
    elif isinstance(entry, Mapping):
        epic_id = _extract_id(entry, ("epic_id", "issue_id", "number", "id"))
        title = str(entry.get("title") or "").strip()
        state = str(entry.get("state") or "open").strip().lower() or "open"
        raw_subs = entry.get("sub_issues", ())
        if raw_subs is None:
            raw_sub_issues = ()
        elif isinstance(raw_subs, (list, tuple)):
            raw_sub_issues = raw_subs
        else:
            raise TypeError(
                f"sub_issues must be a list or tuple, got {type(raw_subs).__name__}."
            )
    else:
        raise TypeError(
            f"entry must be an EpicRollupStatus or Mapping, got {type(entry).__name__}."
        )

    sub_issues = tuple(normalize_sub_issue(sub) for sub in raw_sub_issues)
    total_count = len(sub_issues)
    closed_count = sum(1 for sub in sub_issues if sub.closed)
    open_count = total_count - closed_count
    completion_ratio = (closed_count / total_count) if total_count > 0 else 0.0

    open_issue_ids: list[str] = []
    missing_pr_issue_ids: list[str] = []
    blocking_issue_ids: list[str] = []
    reasons: list[str] = []

    if total_count == 0:
        if epic_id:
            blocking_issue_ids.append(epic_id)
        reasons.append(
            f"Epic {epic_id or '<unknown>'} has no sub-issues; fail-closed."
        )

    for sub in sub_issues:
        if not sub.closed:
            if sub.issue_id:
                open_issue_ids.append(sub.issue_id)
                blocking_issue_ids.append(sub.issue_id)
        elif not sub.has_pr_receipt and sub.issue_id:
            missing_pr_issue_ids.append(sub.issue_id)
            blocking_issue_ids.append(sub.issue_id)

    if open_count > 0:
        reasons.append(
            f"Epic {epic_id or '<unknown>'} has {open_count} open sub-issue(s)."
        )
    if missing_pr_issue_ids:
        reasons.append(
            f"Epic {epic_id or '<unknown>'} has {len(missing_pr_issue_ids)} "
            "closed sub-issue(s) missing PR receipt."
        )
    if state != "closed":
        if epic_id:
            blocking_issue_ids.append(epic_id)
        reasons.append(
            f"Epic {epic_id or '<unknown>'} top-level state is {state!r}, not 'closed'."
        )

    certified = (
        total_count > 0
        and open_count == 0
        and len(missing_pr_issue_ids) == 0
        and state == "closed"
    )

    if certified:
        status = "certified"
    elif total_count > 0 and open_count == 0:
        status = "closed"
    elif any(
        "in-review" in sub.status_label.lower()
        or (not sub.closed and sub.has_pr_receipt)
        for sub in sub_issues
    ):
        status = "in-review"
    elif closed_count > 0 or any(
        "in-progress" in sub.status_label.lower() for sub in sub_issues
    ):
        status = "in-progress"
    else:
        status = "open"

    return EpicRollupStatus(
        epic_id=epic_id,
        title=title,
        state=state,
        status=status,
        sub_issues=sub_issues,
        closed_count=closed_count,
        open_count=open_count,
        total_count=total_count,
        completion_ratio=completion_ratio,
        missing_pr_issue_ids=_dedupe_ids(missing_pr_issue_ids),
        open_issue_ids=_dedupe_ids(open_issue_ids),
        blocking_issue_ids=_dedupe_ids(blocking_issue_ids),
        certified=certified,
        reasons=tuple(reasons),
    )


def _extract_disjointness(report: Any) -> tuple[bool | None, int]:
    if report is None:
        return None, 0
    if isinstance(report, Mapping):
        if "disjoint" in report:
            ok = bool(report["disjoint"])
        elif "ok" in report:
            ok = bool(report["ok"])
        else:
            ok = None
        if "conflict_count" in report and report["conflict_count"] is not None:
            conflict_count = int(report["conflict_count"])
        else:
            conflicts = report.get("conflicts")
            conflict_count = len(conflicts) if isinstance(conflicts, (list, tuple)) else 0
        return ok, conflict_count

    ok_attr = getattr(report, "disjoint", None)
    disjointness_ok = bool(ok_attr) if ok_attr is not None else None
    conflicts = getattr(report, "conflicts", ())
    conflict_count = len(conflicts) if isinstance(conflicts, (list, tuple)) else 0
    return disjointness_ok, conflict_count


def certify_mega_epic_rollup(
    mega_epic_id: str,
    epics: Sequence[EpicRollupStatus | Mapping[str, Any]],
    *,
    title: str = "",
    disjointness_report: Any = None,
) -> MegaEpicCertificationReceipt:
    """Certify a mega-epic portfolio rollup with fail-closed gates."""
    rolled_epics = tuple(rollup_epic_status(epic) for epic in epics)
    epic_count = len(rolled_epics)
    closed_epic_count = sum(1 for epic in rolled_epics if epic.state == "closed")
    total_sub_issues = sum(epic.total_count for epic in rolled_epics)
    closed_sub_issues = sum(epic.closed_count for epic in rolled_epics)
    open_sub_issues = sum(epic.open_count for epic in rolled_epics)
    completion_ratio = (
        (closed_sub_issues / total_sub_issues) if total_sub_issues > 0 else 0.0
    )

    blocking_ids: list[str] = []
    open_ids: list[str] = []
    missing_pr_ids: list[str] = []
    reasons: list[str] = []

    if epic_count == 0:
        reasons.append(
            f"Mega-epic {mega_epic_id or '<unknown>'} has no epics; fail-closed."
        )

    for epic in rolled_epics:
        open_ids.extend(epic.open_issue_ids)
        missing_pr_ids.extend(epic.missing_pr_issue_ids)
        blocking_ids.extend(epic.blocking_issue_ids)
        if not epic.certified:
            reasons.extend(epic.reasons)

    disjointness_ok, disjointness_conflict_count = _extract_disjointness(
        disjointness_report
    )
    if disjointness_ok is False:
        reasons.append(
            f"Wave disjointness failed with {disjointness_conflict_count} conflict(s)."
        )

    all_epics_certified = epic_count > 0 and all(epic.certified for epic in rolled_epics)
    certified = (
        all_epics_certified
        and total_sub_issues > 0
        and open_sub_issues == 0
        and len(missing_pr_ids) == 0
        and disjointness_ok is not False
    )

    if certified:
        status = "certified"
        completion_ratio = 1.0
    elif total_sub_issues > 0 and open_sub_issues == 0:
        status = "closed"
    elif any(epic.status == "in-review" for epic in rolled_epics):
        status = "in-review"
    elif closed_sub_issues > 0 or any(
        epic.status == "in-progress" for epic in rolled_epics
    ):
        status = "in-progress"
    else:
        status = "open"

    return MegaEpicCertificationReceipt(
        mega_epic_id=str(mega_epic_id).strip(),
        title=title.strip(),
        status=status,
        certified=certified,
        completion_ratio=completion_ratio,
        epic_count=epic_count,
        closed_epic_count=closed_epic_count,
        total_sub_issues=total_sub_issues,
        closed_sub_issues=closed_sub_issues,
        open_sub_issues=open_sub_issues,
        epics=rolled_epics,
        blocking_issue_ids=_dedupe_ids(blocking_ids),
        open_issue_ids=_dedupe_ids(open_ids),
        missing_pr_issue_ids=_dedupe_ids(missing_pr_ids),
        disjointness_ok=disjointness_ok,
        disjointness_conflict_count=disjointness_conflict_count,
        reasons=tuple(reasons),
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
    )


__all__ = [
    "VALID_ROLLUP_STATUSES",
    "EpicRollupStatus",
    "MegaEpicCertificationReceipt",
    "SubIssueStatus",
    "certify_mega_epic_rollup",
    "normalize_sub_issue",
    "rollup_epic_status",
]
