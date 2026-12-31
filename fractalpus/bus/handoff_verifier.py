"""Pre-rotation lossless continuity and context-budget verifier for shift handoffs.

Inspects a shift handoff package alongside repository and bus state to verify five
fail-closed continuity invariants before rotating a shift:

1. ``live_child_cid_accounting`` — every active child CID in the bus registry /
   shifts index is accounted for in ``SHIFT_HANDOFF.json`` or ``SHIFT_HANDOFF.md``.
2. ``current_mission_sync`` — ``.ops/MISSION.json`` is valid JSON with
   ``status == "active"``, ``superseded_by is None``, matching ``scope_repo``,
   and ``.ops/CURRENT.md`` is non-empty and fresh.
3. ``zero_zombie_l3_workers`` — no stale, orphaned, or unretired L3 worker
   entries lingering in active state.
4. ``zero_dirty_primary_checkout`` — primary repository working tree has no
   uncommitted or untracked dirty drift.
5. ``polling_and_context_budget`` — no active polling loops (``bus watch`` /
   poller descriptors) and context-budget readiness is healthy without
   hardcoded slot caps.
"""

from __future__ import annotations

import json
import math
import pathlib
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.epistemic.handoff_fidelity_verifier import (
    HandoffFidelityReceipt,
    verify_handoff_fidelity,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "HandoffVerificationV1"

_INACTIVE_STATUSES: frozenset[str] = frozenset(
    {
        "retired",
        "completed",
        "archived",
        "cancelled",
        "canceled",
        "terminated",
        "done",
        "closed",
        "failed",
    }
)

_IGNORED_SHIFT_JSON_NAMES: frozenset[str] = frozenset(
    {
        "shift_handoff.json",
        "done.json",
        "manifest.json",
    }
)


@dataclass(frozen=True)
class CheckResult:
    """Outcome of a single continuity invariant check."""

    check_id: str
    passed: bool
    summary: str
    details: dict[str, Any] = field(default_factory=dict)
    remediation: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "passed": self.passed,
            "summary": self.summary,
            "details": dict(self.details),
            "remediation": self.remediation,
        }


@dataclass(frozen=True)
class HandoffVerificationReport:
    """Structured readiness receipt returned by :func:`verify_shift_handoff`."""

    ready: bool
    repo_root: str
    handoff_dir: str
    shifts_dir: str
    verified_utc: str
    checks: list[CheckResult]
    failing_checks: list[str]
    summary: str
    fidelity_receipt: HandoffFidelityReceipt | None = None
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "ready": self.ready,
            "repo_root": self.repo_root,
            "handoff_dir": self.handoff_dir,
            "shifts_dir": self.shifts_dir,
            "verified_utc": self.verified_utc,
            "summary": self.summary,
            "failing_checks": list(self.failing_checks),
            "checks": [c.to_dict() for c in self.checks],
        }
        if self.fidelity_receipt is not None:
            payload["fidelity_receipt"] = self.fidelity_receipt.to_dict()
        return payload

    def format_checklist(self) -> str:
        """Render a plain-English readiness checklist."""
        header = "READY FOR SHIFT ROTATION" if self.ready else "BLOCKED: SHIFT HANDOFF NOT READY"
        lines = [
            f"Shift Handoff Verification — {header}",
            f"Repo: {self.repo_root}",
            f"Handoff dir: {self.handoff_dir}",
            f"Shifts dir: {self.shifts_dir}",
            "",
        ]
        for check in self.checks:
            marker = "[PASS]" if check.passed else "[FAIL]"
            lines.append(f"{marker} {check.check_id}: {check.summary}")
            if not check.passed and check.remediation:
                lines.append(f"       Remediation: {check.remediation}")
        lines.append("")
        lines.append(f"Summary: {self.summary}")
        return "\n".join(lines)


def _read_json_dict(path: pathlib.Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, "missing"
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return None, f"invalid_json: {exc}"
    if not isinstance(raw, dict):
        return None, "not_json_object"
    return raw, None


def _is_entry_active(entry: dict[str, Any]) -> bool:
    if entry.get("retired") is True or entry.get("archived") is True:
        return False
    if str(entry.get("retired_utc") or "").strip():
        return False
    status = str(entry.get("status") or entry.get("state") or "active").strip().lower()
    return status not in _INACTIVE_STATUSES


def _load_shift_entries_with_errors(
    shifts_dir: pathlib.Path,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Load shift card and manifest conversation records plus any read/parse errors."""
    if not shifts_dir.is_dir():
        return [], []

    by_cid: dict[str, dict[str, Any]] = {}
    unnamed: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    candidates: list[pathlib.Path] = []
    try:
        candidates.extend(sorted(shifts_dir.glob("*.json")))
        candidates.extend(sorted(shifts_dir.glob("*/pcp_card.json")))
    except OSError as exc:
        errors.append({"source": str(shifts_dir), "kind": "dir_scan_error", "error": str(exc)})
        return [], errors

    for path in candidates:
        name_lower = path.name.lower()
        data, err = _read_json_dict(path)
        if err is not None or data is None:
            errors.append({"source": str(path), "kind": "invalid_json", "error": err or "unreadable"})
            continue

        if name_lower == "manifest.json" or name_lower.endswith("_manifest.json"):
            conversations = data.get("conversations")
            if conversations is not None and not isinstance(conversations, list):
                errors.append(
                    {
                        "source": str(path),
                        "kind": "invalid_manifest",
                        "error": f"conversations must be a list, got {type(conversations).__name__}",
                    }
                )
                continue
            if isinstance(conversations, list):
                for idx, item in enumerate(conversations):
                    if not isinstance(item, dict):
                        errors.append(
                            {
                                "source": str(path),
                                "kind": "invalid_manifest_item",
                                "error": f"conversations[{idx}] must be an object, got {type(item).__name__}",
                            }
                        )
                        continue
                    cid = str(item.get("conversation_id") or item.get("cid") or "").strip()
                    record = dict(item)
                    record.setdefault("_source", str(path))
                    if cid:
                        merged = dict(by_cid.get(cid, {}))
                        merged.update(record)
                        merged["conversation_id"] = cid
                        by_cid[cid] = merged
                    else:
                        unnamed.append(record)
            continue

        if name_lower in _IGNORED_SHIFT_JSON_NAMES:
            continue
        if name_lower.startswith(("watch", "poll")):
            continue

        cid = str(data.get("conversation_id") or data.get("cid") or "").strip()
        if not cid and not str(data.get("slot") or "").strip():
            continue
        record = dict(data)
        record.setdefault("_source", str(path))
        if cid:
            merged = dict(by_cid.get(cid, {}))
            merged.update(record)
            merged["conversation_id"] = cid
            by_cid[cid] = merged
        else:
            unnamed.append(record)

    return list(by_cid.values()) + unnamed, errors


def _load_shift_entries(shifts_dir: pathlib.Path) -> list[dict[str, Any]]:
    """Load shift card and manifest conversation records from ``shifts_dir``."""
    entries, _ = _load_shift_entries_with_errors(shifts_dir)
    return entries


def _extract_handoff_cids(handoff_data: dict[str, Any] | None) -> set[str]:
    """Extract all child/conversation IDs referenced in ``SHIFT_HANDOFF.json``."""
    found: set[str] = set()
    if not isinstance(handoff_data, dict):
        return found

    def _walk(obj: Any) -> None:
        if isinstance(obj, str):
            val = obj.strip()
            if val:
                found.add(val)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)
        elif isinstance(obj, dict):
            for key in ("conversation_id", "cid", "child_cid", "id"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    found.add(val.strip())
            for key in (
                "active_children",
                "children",
                "child_cids",
                "active_cids",
                "conversations",
                "rebound_cids",
                "handoff_cids",
                "workers",
            ):
                if key in obj:
                    _walk(obj[key])

    _walk(handoff_data)
    return found


def _check_live_child_cid_accounting(
    *,
    handoff_dir: pathlib.Path,
    entries: list[dict[str, Any]],
    entry_errors: list[dict[str, str]] | None = None,
) -> CheckResult:
    handoff_json_path = handoff_dir / "SHIFT_HANDOFF.json"
    handoff_md_path = handoff_dir / "SHIFT_HANDOFF.md"

    handoff_data, json_err = _read_json_dict(handoff_json_path)
    md_text = ""
    md_err: str | None = None
    if handoff_md_path.is_file():
        try:
            md_text = handoff_md_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            md_err = f"unreadable: {exc}"

    has_json = handoff_data is not None
    has_md = bool(md_text.strip())
    corrupt_entries = list(entry_errors or [])

    active_children: list[str] = []
    for entry in entries:
        if not _is_entry_active(entry):
            continue
        cid = str(entry.get("conversation_id") or entry.get("cid") or "").strip()
        if cid:
            active_children.append(cid)

    if corrupt_entries:
        return CheckResult(
            check_id="live_child_cid_accounting",
            passed=False,
            summary=f"Detected {len(corrupt_entries)} corrupt or unreadable shift entry/manifest file(s).",
            details={
                "corrupt_shift_entries": corrupt_entries,
                "handoff_json_present": has_json,
                "handoff_md_present": has_md,
                "active_child_cids": sorted(active_children),
            },
            remediation=(
                "Repair or remove malformed/unreadable shift cards and manifests in "
                "the shifts directory before rotating the shift."
            ),
        )

    if md_err is not None:
        return CheckResult(
            check_id="live_child_cid_accounting",
            passed=False,
            summary=f"SHIFT_HANDOFF.md is unreadable ({md_err}).",
            details={
                "handoff_md_error": md_err,
                "handoff_json_present": has_json,
                "handoff_md_present": False,
                "active_child_cids": sorted(active_children),
            },
            remediation=(
                "Restore readable permissions or regenerate SHIFT_HANDOFF.md "
                "before rotating the shift."
            ),
        )

    if json_err is not None and json_err != "missing":
        return CheckResult(
            check_id="live_child_cid_accounting",
            passed=False,
            summary=f"SHIFT_HANDOFF.json is invalid or unreadable ({json_err}).",
            details={
                "handoff_json_error": json_err,
                "handoff_json_present": False,
                "handoff_md_present": has_md,
                "active_child_cids": sorted(active_children),
                "missing_child_cids": sorted(active_children),
            },
            remediation=(
                "Repair or regenerate SHIFT_HANDOFF.json as a valid JSON object "
                "containing all active child CIDs before rotating the shift."
            ),
        )

    if not has_json and not has_md:
        return CheckResult(
            check_id="live_child_cid_accounting",
            passed=False,
            summary="Missing SHIFT_HANDOFF.json and SHIFT_HANDOFF.md in handoff directory.",
            details={
                "handoff_json_error": json_err,
                "handoff_md_present": False,
                "active_child_cids": sorted(active_children),
                "missing_child_cids": sorted(active_children),
            },
            remediation=(
                "Generate SHIFT_HANDOFF.json and SHIFT_HANDOFF.md containing all active "
                "child CIDs before rotating the shift."
            ),
        )

    accounted_json_cids = _extract_handoff_cids(handoff_data)
    missing_cids = sorted(
        cid for cid in active_children if cid not in accounted_json_cids and cid not in md_text
    )

    if missing_cids:
        return CheckResult(
            check_id="live_child_cid_accounting",
            passed=False,
            summary=f"{len(missing_cids)} active child CID(s) missing from handoff manifest.",
            details={
                "active_child_cids": sorted(active_children),
                "missing_child_cids": missing_cids,
                "handoff_json_present": has_json,
                "handoff_md_present": has_md,
            },
            remediation=(
                "Record every active child CID in SHIFT_HANDOFF.json (active_children) "
                "and SHIFT_HANDOFF.md, or retire completed children before rotation."
            ),
        )

    return CheckResult(
        check_id="live_child_cid_accounting",
        passed=True,
        summary=f"All {len(active_children)} active child CID(s) accounted for in handoff manifest.",
        details={
            "active_child_cids": sorted(active_children),
            "missing_child_cids": [],
            "handoff_json_present": has_json,
            "handoff_md_present": has_md,
        },
    )


def _scope_repo_matches(
    scope_repo: str,
    repo_root: pathlib.Path,
    expected_scope_repo: str | None = None,
) -> bool:
    cleaned = scope_repo.strip()
    if not cleaned:
        return False
    if expected_scope_repo is not None and expected_scope_repo.strip():
        return cleaned.lower() == expected_scope_repo.strip().lower()
    repo_name = repo_root.resolve().name.lower()
    cleaned_norm = cleaned.replace("\\", "/").rstrip("/").lower()
    if cleaned_norm == repo_name:
        return True
    if cleaned_norm.endswith(f"/{repo_name}"):
        return True
    try:
        if pathlib.Path(cleaned).resolve() == repo_root.resolve():
            return True
    except OSError:
        pass
    return False


def _check_current_mission_sync(
    *,
    repo_root: pathlib.Path,
    expected_scope_repo: str | None = None,
    max_current_age_hours: float = 24.0,
    now_utc: datetime | None = None,
) -> CheckResult:
    ops_dir = repo_root / ".ops"
    mission_path = ops_dir / "MISSION.json"
    current_path = ops_dir / "CURRENT.md"
    issues: list[str] = []

    mission_data, mission_err = _read_json_dict(mission_path)
    if mission_err is not None or mission_data is None:
        issues.append(f"MISSION.json {mission_err or 'unreadable'}")
    else:
        status = str(mission_data.get("status") or "").strip().lower()
        if status != "active":
            issues.append(f"MISSION.json status is {status!r} (expected 'active')")
        if mission_data.get("superseded_by") is not None:
            issues.append(
                f"MISSION.json superseded_by is {mission_data.get('superseded_by')!r} (expected null)"
            )
        scope_repo = str(mission_data.get("scope_repo") or "").strip()
        if not _scope_repo_matches(scope_repo, repo_root, expected_scope_repo):
            issues.append(
                f"MISSION.json scope_repo {scope_repo!r} does not match repo {repo_root.name!r}"
            )

    current_age_hours: float | None = None
    if (
        isinstance(max_current_age_hours, bool)
        or not isinstance(max_current_age_hours, (int, float))
        or not math.isfinite(max_current_age_hours)
        or max_current_age_hours < 0
    ):
        issues.append(f"invalid max_current_age_hours: {max_current_age_hours!r}")
    if not current_path.is_file():
        issues.append("CURRENT.md is missing")
    else:
        try:
            content = current_path.read_text(encoding="utf-8-sig")
            if not content.strip():
                issues.append("CURRENT.md is empty")
            ref_now = now_utc or datetime.now(timezone.utc)
            mtime = datetime.fromtimestamp(current_path.stat().st_mtime, tz=timezone.utc)
            current_age_hours = max(0.0, (ref_now - mtime).total_seconds() / 3600.0)
            if (
                not isinstance(max_current_age_hours, bool)
                and isinstance(max_current_age_hours, (int, float))
                and math.isfinite(max_current_age_hours)
                and max_current_age_hours > 0
                and current_age_hours > max_current_age_hours
            ):
                issues.append(
                    f"CURRENT.md is stale ({current_age_hours:.1f}h old > {max_current_age_hours:.1f}h)"
                )
        except (OSError, UnicodeDecodeError) as exc:
            issues.append(f"CURRENT.md unreadable: {exc}")

    if issues:
        return CheckResult(
            check_id="current_mission_sync",
            passed=False,
            summary=f"CURRENT.md / MISSION.json sync failed ({len(issues)} issue(s)).",
            details={
                "mission_path": str(mission_path),
                "current_path": str(current_path),
                "current_age_hours": current_age_hours,
                "issues": issues,
            },
            remediation=(
                "Update .ops/MISSION.json (status='active', superseded_by=null, matching scope_repo) "
                "and refresh .ops/CURRENT.md before rotating."
            ),
        )

    return CheckResult(
        check_id="current_mission_sync",
        passed=True,
        summary="MISSION.json is active and CURRENT.md is present and fresh.",
        details={
            "mission_path": str(mission_path),
            "current_path": str(current_path),
            "current_age_hours": current_age_hours,
            "issues": [],
        },
    )


def _check_zero_zombie_l3_workers(
    entries: list[dict[str, Any]],
    entry_errors: list[dict[str, str]] | None = None,
) -> CheckResult:
    corrupt_entries = list(entry_errors or [])
    zombies: list[dict[str, str]] = []
    for entry in entries:
        level = str(entry.get("level") or "").strip().upper()
        if level != "L3":
            continue
        if _is_entry_active(entry):
            zombies.append(
                {
                    "conversation_id": str(entry.get("conversation_id") or entry.get("cid") or ""),
                    "slot": str(entry.get("slot") or ""),
                    "status": str(entry.get("status") or entry.get("state") or "active"),
                }
            )

    if zombies or corrupt_entries:
        parts: list[str] = []
        if zombies:
            parts.append(f"Detected {len(zombies)} unretired/zombie L3 worker(s) still active")
        if corrupt_entries:
            parts.append(f"Detected {len(corrupt_entries)} corrupt or unreadable shift entry/manifest file(s)")
        return CheckResult(
            check_id="zero_zombie_l3_workers",
            passed=False,
            summary="; ".join(parts) + ".",
            details={
                "zombie_l3_workers": zombies,
                "corrupt_shift_entries": corrupt_entries,
            },
            remediation=(
                "Retire and archive lingering L3 workers via "
                "`fractalpus bus retire --conversation-id <cid> --archive` and repair "
                "any malformed shift cards/manifests before rotating."
            ),
        )

    return CheckResult(
        check_id="zero_zombie_l3_workers",
        passed=True,
        summary="Zero zombie or unretired L3 workers in active state.",
        details={"zombie_l3_workers": [], "corrupt_shift_entries": []},
    )


def _default_git_status(repo_root: pathlib.Path) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _check_zero_dirty_primary_checkout(
    *,
    repo_root: pathlib.Path,
    git_status_fn: Callable[[pathlib.Path], tuple[int, str, str]] | None = None,
) -> CheckResult:
    checker = git_status_fn or _default_git_status
    rc, stdout, stderr = checker(repo_root)
    if rc != 0:
        return CheckResult(
            check_id="zero_dirty_primary_checkout",
            passed=False,
            summary=f"Unable to verify git working tree cleanliness (exit={rc}).",
            details={"returncode": rc, "stderr": stderr.strip(), "dirty_entries": []},
            remediation="Ensure repo_root is a valid git checkout and `git status --porcelain` succeeds.",
        )

    dirty_entries = [line.rstrip() for line in stdout.splitlines() if line.strip()]
    if dirty_entries:
        return CheckResult(
            check_id="zero_dirty_primary_checkout",
            passed=False,
            summary=f"Primary checkout has {len(dirty_entries)} dirty/untracked path(s).",
            details={"returncode": 0, "dirty_entries": dirty_entries},
            remediation="Commit, stash, or clean uncommitted changes in the primary checkout before rotating.",
        )

    return CheckResult(
        check_id="zero_dirty_primary_checkout",
        passed=True,
        summary="Primary checkout working tree is clean.",
        details={"returncode": 0, "dirty_entries": []},
    )


def _check_polling_and_context_budget(
    *,
    repo_root: pathlib.Path,
    handoff_dir: pathlib.Path,
    shifts_dir: pathlib.Path,
    active_processes_fn: Callable[[], list[dict[str, Any]]] | None = None,
) -> CheckResult:
    polling_findings: list[dict[str, Any]] = []
    budget_issues: list[str] = []

    # 1. Inspect shift/ops descriptors for active polling loops (bus watch / pollers).
    search_roots = [shifts_dir, repo_root / ".ops"]
    seen_paths: set[pathlib.Path] = set()
    for root in search_roots:
        if not root.is_dir():
            continue
        for pattern in ("*watch*.json", "*poll*.json", "*watch*.pid", "*poll*.pid"):
            try:
                matches = sorted(root.glob(pattern))
            except OSError:
                continue
            for path in matches:
                try:
                    resolved = path.resolve()
                except OSError:
                    resolved = path
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                if path.suffix.lower() == ".pid":
                    try:
                        pid_txt = path.read_text(encoding="utf-8-sig").strip()
                    except (OSError, UnicodeDecodeError) as exc:
                        polling_findings.append(
                            {"source": str(path), "kind": "pid_file_unreadable", "error": str(exc)}
                        )
                        continue
                    if pid_txt:
                        polling_findings.append(
                            {"source": str(path), "kind": "pid_file", "pid": pid_txt}
                        )
                    continue
                data, err = _read_json_dict(path)
                if err is not None and err != "missing":
                    polling_findings.append(
                        {
                            "source": str(path),
                            "kind": "descriptor_invalid",
                            "error": err,
                        }
                    )
                elif err is None and data is not None and _is_entry_active(data):
                    polling_findings.append(
                        {
                            "source": str(path),
                            "kind": "descriptor",
                            "command": str(data.get("command") or data.get("mode") or "bus watch"),
                        }
                    )

    # 2. Inspect SHIFT_HANDOFF.json for declared active pollers or exhausted context budget.
    handoff_data, handoff_json_err = _read_json_dict(handoff_dir / "SHIFT_HANDOFF.json")
    if handoff_json_err is not None and handoff_json_err != "missing":
        budget_issues.append(f"SHIFT_HANDOFF.json is invalid or unreadable ({handoff_json_err})")
    if isinstance(handoff_data, dict):
        for key in ("active_pollers", "polling_loops", "watch_pids"):
            if key not in handoff_data or handoff_data.get(key) is None:
                continue
            val = handoff_data.get(key)
            if not isinstance(val, list):
                polling_findings.append(
                    {
                        "source": "SHIFT_HANDOFF.json",
                        "kind": f"{key}_invalid_type",
                        "error": f"expected list, got {type(val).__name__}",
                    }
                )
            elif val:
                polling_findings.append({"source": "SHIFT_HANDOFF.json", "kind": key, "items": val})

        if "context_budget" in handoff_data and handoff_data.get("context_budget") is not None:
            budget = handoff_data.get("context_budget")
            if not isinstance(budget, dict):
                budget_issues.append(
                    f"context_budget must be an object, got {type(budget).__name__}"
                )
            elif (
                budget.get("ok") is False
                or str(budget.get("status") or "").strip().lower()
                in {
                    "exhausted",
                    "blocked",
                    "critical_overflow",
                }
            ):
                budget_issues.append(
                    f"context_budget status={budget.get('status')!r}, ok={budget.get('ok')!r}"
                )
        if handoff_data.get("context_budget_ok") is False:
            budget_issues.append("SHIFT_HANDOFF.json reports context_budget_ok=false")

    # 3. Optional live process list injection for deterministic polling detection.
    if active_processes_fn is not None:
        for proc in active_processes_fn():
            if not isinstance(proc, dict):
                continue
            cmd = str(proc.get("command") or proc.get("cmdline") or "").lower()
            if "bus watch" in cmd or "polling" in cmd:
                polling_findings.append(
                    {
                        "source": "process_table",
                        "kind": "active_process",
                        "pid": proc.get("pid"),
                        "command": proc.get("command") or proc.get("cmdline"),
                    }
                )

    if polling_findings or budget_issues:
        parts: list[str] = []
        if polling_findings:
            parts.append(f"{len(polling_findings)} active polling loop(s) detected")
        if budget_issues:
            parts.append(f"{len(budget_issues)} context-budget issue(s)")
        return CheckResult(
            check_id="polling_and_context_budget",
            passed=False,
            summary="; ".join(parts) + ".",
            details={
                "polling_findings": polling_findings,
                "budget_issues": budget_issues,
            },
            remediation=(
                "Terminate active `fractalpus bus watch` / polling loops (use push-first "
                "`send_message`) and resolve context-budget blockers before rotating."
            ),
        )

    return CheckResult(
        check_id="polling_and_context_budget",
        passed=True,
        summary="Zero active polling loops and context-budget hygiene is healthy.",
        details={"polling_findings": [], "budget_issues": []},
    )


def verify_shift_handoff(
    *,
    repo_root: pathlib.Path | str = ".",
    handoff_dir: pathlib.Path | str | None = None,
    shifts_dir: pathlib.Path | str | None = None,
    incoming_handoff: pathlib.Path | str | Mapping[str, Any] | None = None,
    expected_scope_repo: str | None = None,
    max_current_age_hours: float = 24.0,
    now_utc: datetime | None = None,
    git_status_fn: Callable[[pathlib.Path], tuple[int, str, str]] | None = None,
    active_processes_fn: Callable[[], list[dict[str, Any]]] | None = None,
) -> HandoffVerificationReport:
    """Run pre-rotation continuity checks and optional Shift N -> N+1 fidelity verification."""
    resolved_repo = pathlib.Path(repo_root).resolve()
    resolved_shifts = (
        pathlib.Path(shifts_dir).resolve()
        if shifts_dir is not None and str(shifts_dir).strip()
        else (resolved_repo / ".ops" / "shifts")
    )
    resolved_handoff = (
        pathlib.Path(handoff_dir).resolve()
        if handoff_dir is not None and str(handoff_dir).strip()
        else resolved_shifts
    )
    ref_now = now_utc or datetime.now(timezone.utc)

    entries, entry_errors = _load_shift_entries_with_errors(resolved_shifts)

    checks = [
        _check_live_child_cid_accounting(
            handoff_dir=resolved_handoff,
            entries=entries,
            entry_errors=entry_errors,
        ),
        _check_current_mission_sync(
            repo_root=resolved_repo,
            expected_scope_repo=expected_scope_repo,
            max_current_age_hours=max_current_age_hours,
            now_utc=ref_now,
        ),
        _check_zero_zombie_l3_workers(entries, entry_errors=entry_errors),
        _check_zero_dirty_primary_checkout(repo_root=resolved_repo, git_status_fn=git_status_fn),
        _check_polling_and_context_budget(
            repo_root=resolved_repo,
            handoff_dir=resolved_handoff,
            shifts_dir=resolved_shifts,
            active_processes_fn=active_processes_fn,
        ),
    ]

    arrival_source: pathlib.Path | str | Mapping[str, Any] | None = incoming_handoff
    if arrival_source is None:
        default_arrival = resolved_handoff / "SHIFT_HANDOFF_ARRIVAL.json"
        if default_arrival.is_file():
            arrival_source = default_arrival

    fidelity_receipt: HandoffFidelityReceipt | None = None
    if arrival_source is not None:
        try:
            fidelity_receipt = verify_handoff_fidelity(
                outgoing=resolved_handoff / "SHIFT_HANDOFF.json",
                incoming=arrival_source,
            )
        except (OSError, ValueError, TypeError) as exc:
            checks.append(
                CheckResult(
                    check_id="shift_handoff_fidelity",
                    passed=False,
                    summary=f"SHIFT_HANDOFF_ARRIVAL.json verification failed ({exc}).",
                    details={"error": str(exc)},
                    remediation=(
                        "Repair or regenerate SHIFT_HANDOFF_ARRIVAL.json and "
                        "SHIFT_HANDOFF.json as valid JSON objects before finalizing rotation."
                    ),
                )
            )
        else:
            checks.append(
                CheckResult(
                    check_id="shift_handoff_fidelity",
                    passed=fidelity_receipt.passed,
                    summary=fidelity_receipt.summary,
                    details=fidelity_receipt.to_dict(),
                    remediation=(
                        ""
                        if fidelity_receipt.passed
                        else (
                            "Restore dropped Epics/PRs, rebind stale parent CIDs to Shift N+1, "
                            "and preserve all Founder invariants before finalizing rotation."
                        )
                    ),
                )
            )

    failing = [c.check_id for c in checks if not c.passed]
    ready = len(failing) == 0
    summary = (
        f"All {len(checks)} shift-handoff continuity checks passed."
        if ready
        else f"{len(failing)} of {len(checks)} continuity check(s) failed: {', '.join(failing)}."
    )

    return HandoffVerificationReport(
        ready=ready,
        repo_root=str(resolved_repo),
        handoff_dir=str(resolved_handoff),
        shifts_dir=str(resolved_shifts),
        verified_utc=ref_now.isoformat(),
        checks=checks,
        failing_checks=failing,
        summary=summary,
        fidelity_receipt=fidelity_receipt,
    )
