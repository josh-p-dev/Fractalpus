"""Disjoint PR batch planning, conflict-graph partitioning, and PR eligibility gating."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence

from fractalpus.autopilot.pr_lease_registry import (
    LeaseArbitrationReceipt as LeaseArbitrationReceipt,
    PRLeaseRegistry as PRLeaseRegistry,
    arbitrate_pr_leases as arbitrate_pr_leases,
)
from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT, HOSTED_JEV_MODEL_ID
from fractalpus.merge_train_cells.reconcile_loop import (
    ReconcileCheckpointStore,
    ReconcileStepHooks,
    reconcile_pr,
)
from fractalpus.security.pr_origin_gate import evaluate_pr_origin_gate
from fractalpus.specialization.jev_triage import (
    HostedJevTriageReceipt,
    triage_with_hosted_jev,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_HOSTED_JEV_TRIAGE_ENABLED: bool = True

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]

DEFAULT_FORBIDDEN_PATH_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*id_rsa*",
    "*id_ed25519*",
    "secrets/*",
    "*/secrets/*",
    "*credentials*.json",
    ".ops/captures/*",
    "*.gh-capture.*",
    "*.gh-capture.png",
    "*.gh-capture.mp4",
)

SAFETY_CHECK_KEYWORDS: tuple[str, ...] = (
    "anti_theater_guard",
    "anti-theater",
    "check_public_hygiene",
    "public_hygiene",
    "public-hygiene",
)

GREEN_CHECK_CONCLUSIONS: frozenset[str] = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
FAILED_CHECK_CONCLUSIONS: frozenset[str] = frozenset(
    {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE", "ERROR"}
)
ELIGIBLE_MERGE_STATES: frozenset[str] = frozenset({"CLEAN", "HAS_HOOKS"})
CONFLICT_MERGE_STATES: frozenset[str] = frozenset({"DIRTY", "CONFLICTING"})

_LINKED_ISSUE_RE = re.compile(
    r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)",
    re.IGNORECASE,
)
_SEMVER_RE = re.compile(r"^v?(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)$")
_MERGE_SHA_RE = re.compile(r"\b([0-9a-f]{7,40})\b", re.IGNORECASE)

WINDOWS_WORKTREE_REMOVE_TIMEOUT_S: float = 60.0
_LOCAL_VERIFY_PASS_VERDICTS: frozenset[str] = frozenset(
    {"pass", "passed", "ok", "success", "succeeded", "verified", "approved"}
)
_COS_ROLE_KEYS: frozenset[str] = frozenset({"@cos", "@chief_of_staff", "cos", "chief_of_staff"})
_COS_ROLES: frozenset[str] = frozenset({"chief_of_staff", "cos"})
_RETIRED_AGENT_STATUSES: frozenset[str] = frozenset(
    {"retired", "archived", "completed", "closed", "done", "stopped"}
)
_STALLED_COS_STATES: frozenset[str] = frozenset(
    {"idle", "stalled", "paused", "sleeping", "hung"}
)
_COS_TIMESTAMP_KEYS: tuple[str, ...] = (
    "last_heartbeat_utc",
    "last_active_utc",
    "updated_utc",
    "updated_at",
    "heartbeat_at",
    "last_seen_utc",
)
COS_IDLE_TAKEOVER_SECONDS: float = 180.0
GREEN_PR_STALE_TAKEOVER_SECONDS: float = 180.0
_COS_SLOT_RE = re.compile(r"(?:^|[_-])cos(?:[_-]|\d|$)", re.IGNORECASE)

PEER_REVIEW_FILE_COUNT_THRESHOLD = 5
_PEER_REVIEW_FAIL_VERDICTS: frozenset[str] = frozenset(
    {"fail", "failed", "request_changes", "changes_requested", "reject", "rejected", "block", "blocked"}
)
_PEER_REVIEW_PASS_VERDICTS: frozenset[str] = frozenset(
    {"pass", "passed", "approve", "approved", "lgtm", "skipped_trivial_diff"}
)
_PEER_REVIEW_PENDING_STATUSES: frozenset[str] = frozenset(
    {"pending", "in_progress", "running", "queued", "started"}
)
_PEER_REVIEW_VERDICT_FAIL_RE = re.compile(
    r"\bverdict\s*(?:—|–|-|:)\s*(?:fail(?:ed)?|request(?:ed)?[\s_-]+changes|changes[\s_-]+requested)\b",
    re.IGNORECASE,
)
_PEER_REVIEW_VERDICT_PASS_RE = re.compile(
    r"\bverdict\s*(?:—|–|-|:)\s*(?:pass(?:ed)?|approved?)\b",
    re.IGNORECASE,
)
_PEER_REVIEW_PR_NUM_RE = re.compile(r"(?:^|[^a-z0-9])pr[-_]?(\d+)(?:$|[^0-9])", re.IGNORECASE)


def _normalize_pr_id(value: Any) -> str:
    text = str(value or "").strip()
    if text.startswith("#"):
        text = text[1:].strip()
    return text


def _exact_sha_matches(candidate: str, current: str) -> bool:
    """Return True only when both SHAs are non-empty and match exactly (case-insensitive)."""
    cand = str(candidate or "").strip().lower()
    curr = str(current or "").strip().lower()
    return bool(cand and curr and cand == curr)


def load_allow_gpu_in_eval_worktrees(repo_dir: Path | str) -> bool:
    """Resolve ``autopilot.allow_gpu_in_eval_worktrees`` from repo config (default False)."""
    root = Path(repo_dir).resolve()
    for rel in (".ops/fractalpus.json", "fractalpus.config.json"):
        cfg_path = root / rel
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(data, Mapping):
            continue
        ap_cfg = data.get("autopilot")
        if isinstance(ap_cfg, Mapping) and "allow_gpu_in_eval_worktrees" in ap_cfg:
            return bool(ap_cfg["allow_gpu_in_eval_worktrees"])
    return False


def build_eval_subprocess_env(
    repo_dir: Path | str,
    base_env: Mapping[str, str] | None = None,
    *,
    allow_gpu: bool | None = None,
) -> dict[str, str]:
    """Return subprocess env for PR eval worktrees (defaults CUDA/HIP_VISIBLE_DEVICES='')."""
    env = dict(os.environ if base_env is None else base_env)
    gpu_allowed = load_allow_gpu_in_eval_worktrees(repo_dir) if allow_gpu is None else bool(allow_gpu)
    if not gpu_allowed:
        env["CUDA_VISIBLE_DEVICES"] = ""
        env["HIP_VISIBLE_DEVICES"] = ""
    return env


def _record_is_local_verify_pass(record: Mapping[str, Any]) -> bool:
    if record.get("local_verified") is True or record.get("tests_passed") is True:
        return True
    if record.get("ok") is True or record.get("passed") is True:
        return True
    for key in ("status", "verdict", "result", "local_verify_status"):
        val = str(record.get(key) or "").strip().lower()
        if val in _LOCAL_VERIFY_PASS_VERDICTS:
            return True
    return False


def _record_has_inline_peer_review_pass(record: Mapping[str, Any]) -> bool:
    if record.get("peer_review_passed") is True or record.get("peer_reviewed") is True:
        return True
    for key in ("peer_review_verdict", "peer_review_status"):
        val = str(record.get(key) or "").strip().lower()
        if val in _PEER_REVIEW_PASS_VERDICTS:
            return True
    nested = record.get("peer_review")
    if isinstance(nested, Mapping):
        if _classify_peer_review_record(nested) == "pass":
            return True
    return False


def _discover_local_verify_files(ops_dir: Path, pr_number: int, head_sha: str) -> list[Path]:
    pr_str = str(pr_number)
    sha_prefix = head_sha.strip().lower()[:8] if len(head_sha.strip()) >= 7 else ""
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _matches_name(path: Path) -> bool:
        name_low = path.name.lower()
        for match in _PEER_REVIEW_PR_NUM_RE.finditer(name_low):
            if match.group(1) == pr_str:
                return True
        if sha_prefix and sha_prefix in name_low:
            return True
        return False

    for subdir_name in ("local_verify_receipts", "pr_verify_receipts", "verify_receipts"):
        subdir = ops_dir / subdir_name
        if not subdir.is_dir():
            continue
        try:
            for item in sorted(subdir.iterdir()):
                if item.is_file() and item.suffix.lower() == ".json" and _matches_name(item) and item not in seen:
                    seen.add(item)
                    candidates.append(item)
        except OSError:
            continue

    return candidates


def has_verified_local_and_peer_review_receipt(
    pr: Mapping[str, Any],
    repo_dir: Path | str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Verify an explicit local-verification + peer-review receipt for the exact ``HEAD`` SHA.

    Required when a PR has zero executed passing GitHub CI checks.
    """
    pr_number = int(pr.get("number") or pr.get("pr_number") or 0)
    pr_str = str(pr_number)
    head_sha = str(pr.get("headRefOid") or pr.get("head_sha") or "").strip()
    details: dict[str, Any] = {
        "pr_number": pr_number,
        "head_sha": head_sha,
        "local_verified": False,
        "peer_review_verified": False,
        "local_sources": [],
        "peer_sources": [],
    }
    if not head_sha:
        details["reason"] = "missing_head_sha"
        return False, details

    local_ok = False
    peer_ok = False
    peer_blocked = False

    # 1. Inline receipts attached on the PR object (used by callers/tests/wrappers)
    for field_name in ("local_verification_receipt", "verification_receipt"):
        rec = pr.get(field_name)
        if not isinstance(rec, Mapping):
            continue
        rec_sha = str(rec.get("head_sha") or rec.get("commit_sha") or rec.get("sha") or "").strip()
        if not _exact_sha_matches(rec_sha, head_sha):
            continue
        if _record_is_local_verify_pass(rec):
            local_ok = True
            details["local_sources"].append(f"pr:{field_name}")
        if _record_has_inline_peer_review_pass(rec):
            peer_ok = True
            details["peer_sources"].append(f"pr:{field_name}")

    inline_pr_rec = pr.get("peer_review_receipt")
    if isinstance(inline_pr_rec, Mapping):
        rec_sha = str(
            inline_pr_rec.get("head_sha") or inline_pr_rec.get("commit_sha") or inline_pr_rec.get("sha") or ""
        ).strip()
        if _exact_sha_matches(rec_sha, head_sha):
            cls = _classify_peer_review_record(inline_pr_rec)
            if cls in {"fail", "pending"}:
                peer_blocked = True
            elif cls == "pass":
                peer_ok = True
                details["peer_sources"].append("pr:peer_review_receipt")

    # 2. PR reviews & comments matching exact HEAD SHA
    for idx, review in enumerate(pr.get("reviews") or ()):
        if not isinstance(review, Mapping):
            continue
        rev_sha = str(review.get("commit_oid") or review.get("head_sha") or review.get("sha") or "").strip()
        if not _exact_sha_matches(rev_sha, head_sha):
            continue
        state = str(review.get("state") or "").strip().upper()
        body = str(review.get("body") or "")
        if state == "CHANGES_REQUESTED" or _PEER_REVIEW_VERDICT_FAIL_RE.search(body):
            peer_blocked = True
        elif state == "APPROVED" or _PEER_REVIEW_VERDICT_PASS_RE.search(body):
            peer_ok = True
            details["peer_sources"].append(f"pr_review:{idx}")

    for idx, comment in enumerate(pr.get("comments") or ()):
        if not isinstance(comment, Mapping):
            continue
        cmt_sha = str(comment.get("head_sha") or comment.get("commit_sha") or comment.get("sha") or "").strip()
        if not _exact_sha_matches(cmt_sha, head_sha):
            continue
        body = str(comment.get("body") or "")
        if _PEER_REVIEW_VERDICT_FAIL_RE.search(body):
            peer_blocked = True
        elif _PEER_REVIEW_VERDICT_PASS_RE.search(body):
            peer_ok = True
            details["peer_sources"].append(f"pr_comment:{idx}")

    # 3. On-disk receipts under .ops/ (when repo_dir is available)
    if repo_dir is not None:
        ops_dir = Path(repo_dir).resolve() / ".ops"
        # 3a. Local verification ledger + per-PR receipt files
        local_ledger = ops_dir / "local_verify_ledger.jsonl"
        if local_ledger.is_file():
            try:
                for idx, line in enumerate(local_ledger.read_text(encoding="utf-8-sig").splitlines(), start=1):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        rec = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, Mapping):
                        continue
                    rec_pr = _normalize_pr_id(rec.get("pr") or rec.get("pr_number"))
                    rec_sha = str(rec.get("head_sha") or rec.get("commit_sha") or rec.get("sha") or "").strip()
                    if rec_pr and pr_number and rec_pr != pr_str:
                        continue
                    if not _exact_sha_matches(rec_sha, head_sha):
                        continue
                    if _record_is_local_verify_pass(rec):
                        local_ok = True
                        details["local_sources"].append(f"{local_ledger.name}:L{idx}")
                    if _record_has_inline_peer_review_pass(rec):
                        peer_ok = True
                        details["peer_sources"].append(f"{local_ledger.name}:L{idx}")
            except OSError:
                pass

        for rec_path in _discover_local_verify_files(ops_dir, pr_number, head_sha):
            try:
                rec = json.loads(rec_path.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            if not isinstance(rec, Mapping):
                continue
            rec_pr = _normalize_pr_id(rec.get("pr") or rec.get("pr_number"))
            rec_sha = str(rec.get("head_sha") or rec.get("commit_sha") or rec.get("sha") or "").strip()
            if rec_pr and pr_number and rec_pr != pr_str:
                continue
            if not _exact_sha_matches(rec_sha, head_sha):
                continue
            if _record_is_local_verify_pass(rec):
                local_ok = True
                details["local_sources"].append(rec_path.name)
            if _record_has_inline_peer_review_pass(rec):
                peer_ok = True
                details["peer_sources"].append(rec_path.name)

        # 3b. Peer-review ledger + per-PR receipt files (exact HEAD SHA required)
        pr_ledger = ops_dir / "peer_review_ledger.jsonl"
        if pr_ledger.is_file():
            try:
                for idx, line in enumerate(pr_ledger.read_text(encoding="utf-8-sig").splitlines(), start=1):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        rec = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, Mapping):
                        continue
                    rec_pr = _normalize_pr_id(rec.get("pr") or rec.get("pr_number"))
                    rec_sha = str(rec.get("head_sha") or rec.get("commit_sha") or rec.get("sha") or "").strip()
                    if rec_pr and pr_number and rec_pr != pr_str:
                        continue
                    if not _exact_sha_matches(rec_sha, head_sha):
                        continue
                    cls = _classify_peer_review_record(rec)
                    if cls in {"fail", "pending"}:
                        peer_blocked = True
                    elif cls == "pass":
                        peer_ok = True
                        details["peer_sources"].append(f"{pr_ledger.name}:L{idx}")
            except OSError:
                pass

        for rec_path in _discover_peer_review_files(ops_dir, pr_number, head_sha):
            try:
                rec = json.loads(rec_path.read_text(encoding="utf-8-sig"))
            except Exception:
                if rec_path.suffix.lower() == ".lock":
                    peer_blocked = True
                continue
            if not isinstance(rec, Mapping):
                continue
            rec_pr = _normalize_pr_id(rec.get("pr") or rec.get("pr_number"))
            rec_sha = str(rec.get("head_sha") or rec.get("commit_sha") or rec.get("sha") or "").strip()
            if rec_pr and pr_number and rec_pr != pr_str:
                continue
            if not _exact_sha_matches(rec_sha, head_sha):
                continue
            cls = _classify_peer_review_record(rec)
            if cls is None and rec_path.suffix.lower() == ".lock":
                cls = "pending"
            if cls in {"fail", "pending"}:
                peer_blocked = True
            elif cls == "pass":
                peer_ok = True
                details["peer_sources"].append(rec_path.name)

    details["local_verified"] = local_ok
    details["peer_review_verified"] = peer_ok and not peer_blocked
    details["peer_review_blocked"] = peer_blocked
    return (local_ok and peer_ok and not peer_blocked), details


def _resolve_candidate_shift_dirs(
    repo_dir: Path | str,
    shifts_dir: Path | str | None = None,
) -> list[Path]:
    """Return deduplicated candidate shift dirs including the external default shifts dir."""
    root = Path(repo_dir).resolve()
    raw_dirs: list[Path] = []
    if shifts_dir is not None:
        raw_dirs.append(Path(shifts_dir).expanduser())
    else:
        try:
            from fractalpus.autopilot.heartbeat_supervisor import resolve_default_shifts_dir

            resolved = resolve_default_shifts_dir(root)
            if resolved is not None:
                raw_dirs.append(Path(resolved).expanduser())
        except Exception:
            pass
    raw_dirs.append(root / ".ops" / "shifts")

    seen: set[str] = set()
    result: list[Path] = []
    for candidate in raw_dirs:
        norm = os.path.normcase(os.path.realpath(str(candidate)))
        if norm in seen:
            continue
        seen.add(norm)
        result.append(candidate)
    return result


def _is_card_retired(data: Mapping[str, Any]) -> bool:
    status = str(data.get("status") or "active").strip().lower()
    return bool(data.get("retired")) or data.get("active") is False or status in _RETIRED_AGENT_STATUSES


def _is_cos_cid_retired_fast(
    candidate_shift_dirs: Sequence[Path],
    cid: str,
    slot: str = "",
) -> bool:
    """O(1) targeted shift-card lookup for a ``bus_directory`` CoS candidate.

    Avoids scanning hundreds of unrelated flat shift cards on every 5s tick.
    """
    keys: list[str] = []
    if cid:
        keys.append(cid)
    if slot and slot != cid:
        keys.append(slot)
    if not keys:
        return False

    for sdir in candidate_shift_dirs:
        if not sdir.is_dir():
            continue
        for key in keys:
            direct_candidates = (
                sdir / "active" / f"{key}.json",
                sdir / f"{key}.json",
                sdir / key / "card.json",
                sdir / key / "pcp_card.json",
                sdir / "archive" / f"{key}.json",
            )
            for card_path in direct_candidates:
                if not card_path.is_file():
                    continue
                try:
                    data = json.loads(card_path.read_text(encoding="utf-8-sig"))
                except Exception:
                    continue
                if not isinstance(data, Mapping):
                    continue
                card_cid = str(data.get("conversation_id") or data.get("cid") or "").strip()
                if card_cid and cid and card_cid != cid:
                    continue
                return _is_card_retired(data)
    return False


def _parse_iso_epoch(raw: Any) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _load_oldest_unmerged_green_pr_age_s(repo_dir: Path, now_epoch: float) -> float | None:
    """Read optional local merge-train cache for oldest unmerged green PR age (zero network calls)."""
    ops_dir = repo_dir / ".ops"
    for name in ("merge_train_green_pr_cache.json", "merge_train_status.json"):
        cache_path = ops_dir / name
        if not cache_path.is_file():
            continue
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(data, Mapping):
            continue
        raw_age = data.get("green_pr_unmerged_seconds")
        if isinstance(raw_age, (int, float)) and raw_age >= 0:
            return float(raw_age)
        raw_since = data.get("oldest_unmerged_green_pr_since")
        since_epoch = _parse_iso_epoch(raw_since)
        if since_epoch is not None:
            return max(0.0, now_epoch - since_epoch)
    return None


def evaluate_cos_liveness(
    repo_dir: Path | str,
    active_cos: Mapping[str, Any],
    *,
    now_epoch: float | None = None,
    max_idle_s: float = COS_IDLE_TAKEOVER_SECONDS,
    green_pr_stale_s: float = GREEN_PR_STALE_TAKEOVER_SECONDS,
) -> tuple[bool, str, dict[str, Any]]:
    """Verify whether a detected CoS agent is genuinely live/recent before yielding.

    Purely local O(1) check (zero ``gh`` or network calls). Returns
    ``(is_live_to_yield, reason, details)``.
    """
    root = Path(repo_dir).resolve()
    now = time.time() if now_epoch is None else float(now_epoch)
    status_low = str(active_cos.get("status") or active_cos.get("state") or "").strip().lower()
    details: dict[str, Any] = {
        "conversation_id": str(active_cos.get("conversation_id") or "").strip(),
        "role_key": str(active_cos.get("role_key") or "").strip(),
        "status": status_low or "active",
        "max_idle_s": max_idle_s,
        "green_pr_stale_s": green_pr_stale_s,
    }

    if status_low in _STALLED_COS_STATES:
        details["reason"] = f"cos_state_{status_low}"
        return False, f"cos_state_{status_low}", details

    green_age_s = _load_oldest_unmerged_green_pr_age_s(root, now)
    if green_age_s is not None:
        details["oldest_green_pr_age_s"] = round(green_age_s, 2)
        if green_age_s > green_pr_stale_s:
            details["reason"] = "green_pr_unmerged_stale"
            return False, "green_pr_unmerged_stale", details

    for key in _COS_TIMESTAMP_KEYS:
        ts_epoch = _parse_iso_epoch(active_cos.get(key))
        if ts_epoch is not None:
            idle_s = max(0.0, now - ts_epoch)
            details["last_activity_field"] = key
            details["idle_seconds"] = round(idle_s, 2)
            if idle_s > max_idle_s:
                details["reason"] = "cos_heartbeat_stale"
                return False, "cos_heartbeat_stale", details
            break

    details["reason"] = "cos_live_and_recent"
    return True, "cos_live_and_recent", details


def detect_active_cos_agent(
    repo_dir: Path | str,
    *,
    shifts_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Detect an active live ``@cos`` / ``@cos-*`` / ``chief_of_staff`` conversation.

    Fast-paths via ``.ops/bus_directory.json`` with O(1) targeted shift-card verification
    before falling back to scanning ``shifts/active/`` and flat shift cards.
    Returns metadata for the first active CoS agent found, or ``None``.
    """
    root = Path(repo_dir).resolve()
    candidate_shift_dirs = _resolve_candidate_shift_dirs(root, shifts_dir=shifts_dir)

    # 1. Fast path: inspect .ops/bus_directory.json first and verify via O(1) targeted card lookup.
    bus_dir_path = root / ".ops" / "bus_directory.json"
    if bus_dir_path.is_file():
        try:
            raw_dir = json.loads(bus_dir_path.read_text(encoding="utf-8-sig"))
        except Exception:
            raw_dir = {}
        if isinstance(raw_dir, Mapping):
            entries_map: dict[str, Mapping[str, Any]] = {}
            for container_key in ("entries", "roles"):
                sub = raw_dir.get(container_key)
                if isinstance(sub, Mapping):
                    for k, v in sub.items():
                        if isinstance(v, Mapping):
                            entries_map[str(k)] = v
            for k, v in raw_dir.items():
                if k not in {"entries", "roles", "topics"} and isinstance(v, Mapping):
                    entries_map.setdefault(str(k), v)

            for key, entry in entries_map.items():
                key_low = key.strip().lower()
                role_key_low = str(entry.get("role_key") or key).strip().lower()
                role_low = str(entry.get("role") or "").strip().lower()
                is_cos = (
                    key_low in _COS_ROLE_KEYS
                    or key_low.startswith("@cos-")
                    or role_key_low in _COS_ROLE_KEYS
                    or role_key_low.startswith("@cos-")
                    or role_low in _COS_ROLES
                )
                if not is_cos:
                    continue
                if _is_card_retired(entry):
                    continue
                cid = str(entry.get("conversation_id") or entry.get("cid") or "").strip()
                if not cid:
                    continue
                slot = str(entry.get("slot") or "").strip()
                if _is_cos_cid_retired_fast(candidate_shift_dirs, cid, slot=slot):
                    continue
                return {
                    "role_key": str(entry.get("role_key") or key).strip(),
                    "conversation_id": cid,
                    "slot": slot,
                    "role": role_low or "chief_of_staff",
                    "status": str(entry.get("status") or entry.get("state") or "active").strip().lower(),
                    "last_heartbeat_utc": entry.get("last_heartbeat_utc"),
                    "last_active_utc": entry.get("last_active_utc"),
                    "updated_utc": entry.get("updated_utc") or entry.get("updated_at"),
                    "source": "bus_directory",
                }

    # 2. Fallback: scan shifts/active/ first (small), then flat/subdir shift cards.
    def _extract_active_cos(card_path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(card_path.read_text(encoding="utf-8-sig"))
        except Exception:
            return None
        if not isinstance(data, Mapping):
            return None
        cid = str(data.get("conversation_id") or data.get("cid") or "").strip()
        if not cid or _is_card_retired(data):
            return None
        role_low = str(data.get("role") or "").strip().lower()
        slot = str(data.get("slot") or "").strip()
        if role_low in _COS_ROLES or (slot and _COS_SLOT_RE.search(slot)):
            return {
                "role_key": f"@{role_low or 'cos'}",
                "conversation_id": cid,
                "slot": slot,
                "role": role_low or "chief_of_staff",
                "status": str(data.get("status") or data.get("state") or "active").strip().lower(),
                "last_heartbeat_utc": data.get("last_heartbeat_utc"),
                "last_active_utc": data.get("last_active_utc"),
                "updated_utc": data.get("updated_utc") or data.get("updated_at"),
                "source": "shift_card",
            }
        return None

    for sdir in candidate_shift_dirs:
        active_dir = sdir / "active"
        if not active_dir.is_dir():
            continue
        try:
            for active_entry in sorted(active_dir.iterdir()):
                if active_entry.is_file() and active_entry.suffix.lower() == ".json":
                    found = _extract_active_cos(active_entry)
                    if found is not None:
                        return found
        except OSError:
            continue

    for sdir in candidate_shift_dirs:
        if not sdir.is_dir():
            continue
        try:
            for entry in sorted(sdir.iterdir()):
                if entry.name in {"archive", "active"}:
                    continue
                if entry.is_file() and entry.suffix.lower() == ".json":
                    found = _extract_active_cos(entry)
                    if found is not None:
                        return found
                elif entry.is_dir():
                    for fname in ("card.json", "pcp_card.json"):
                        cf = entry / fname
                        if cf.is_file():
                            found = _extract_active_cos(cf)
                            if found is not None:
                                return found
                            break
        except OSError:
            continue

    return None


def _sha_matches(candidate: str, current: str) -> bool:
    cand = candidate.strip().lower()
    curr = current.strip().lower()
    if not cand or not curr:
        return False
    if cand == curr:
        return True
    if len(cand) >= 7 and curr.startswith(cand):
        return True
    if len(curr) >= 7 and cand.startswith(curr):
        return True
    return False


def _classify_peer_review_record(record: Mapping[str, Any]) -> str | None:
    """Classify a receipt/ledger/lock record as 'fail', 'pending', 'pass', or None."""
    verdict = str(record.get("verdict") or record.get("review_verdict") or "").strip().lower()
    status = str(record.get("status") or record.get("state") or "").strip().lower()
    if verdict in _PEER_REVIEW_FAIL_VERDICTS or status in _PEER_REVIEW_FAIL_VERDICTS:
        return "fail"
    if status in _PEER_REVIEW_PENDING_STATUSES or verdict in _PEER_REVIEW_PENDING_STATUSES:
        return "pending"
    if verdict in _PEER_REVIEW_PASS_VERDICTS or status in _PEER_REVIEW_PASS_VERDICTS:
        return "pass"
    return None


def _discover_peer_review_files(ops_dir: Path, pr_number: int, head_sha: str) -> list[Path]:
    """Find candidate peer-review receipt/lock files matching ``pr_number`` or ``head_sha``."""
    pr_str = str(pr_number)
    sha_prefix = head_sha.strip().lower()[:8] if len(head_sha.strip()) >= 7 else ""
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _matches_name(path: Path) -> bool:
        name_low = path.name.lower()
        for match in _PEER_REVIEW_PR_NUM_RE.finditer(name_low):
            if match.group(1) == pr_str:
                return True
        if sha_prefix and sha_prefix in name_low:
            return True
        return False

    for subdir_name in ("peer_review_receipts", "peer_reviews"):
        subdir = ops_dir / subdir_name
        if not subdir.is_dir():
            continue
        try:
            for item in sorted(subdir.iterdir()):
                if not item.is_file():
                    continue
                if item.suffix.lower() not in {".json", ".lock", ".jsonl"}:
                    continue
                if _matches_name(item) and item not in seen:
                    seen.add(item)
                    candidates.append(item)
        except OSError:
            continue

    if ops_dir.is_dir():
        try:
            for item in sorted(ops_dir.glob("peer_review*")):
                if not item.is_file():
                    continue
                if item.name == "peer_review_ledger.jsonl":
                    continue
                if item.suffix.lower() not in {".json", ".lock"}:
                    continue
                if _matches_name(item) and item not in seen:
                    seen.add(item)
                    candidates.append(item)
        except OSError:
            pass

    return candidates


def evaluate_peer_review_gate(
    pr_ev: PREligibilityResult,
    repo_dir: Path | str,
) -> tuple[bool, str, str, dict[str, Any]]:
    """Fail-closed peer-review receipt/lock gate for high-risk or ``>=5``-file PRs.

    Returns ``(allowed, outcome, reason, payload)``.
    """
    repo_root = Path(repo_dir).resolve()
    from fractalpus.merge_train_cells.risk_and_tests import assess_risk

    risk_score, high_risk_files = assess_risk(list(pr_ev.files), repo_root=repo_root)
    is_high_risk = risk_score > 0
    file_count = len(pr_ev.files)
    requires_check = is_high_risk or file_count >= PEER_REVIEW_FILE_COUNT_THRESHOLD

    payload: dict[str, Any] = {
        "pr_number": pr_ev.pr_number,
        "head_sha": pr_ev.head_sha,
        "file_count": file_count,
        "risk_score": risk_score,
        "high_risk_files": high_risk_files,
        "requires_check": requires_check,
        "matched_sources": [],
    }

    if not requires_check:
        return True, "SKIP", "peer_review_not_required_low_risk", payload

    ops_dir = repo_root / ".ops"
    pr_str = str(pr_ev.pr_number)
    current_sha = pr_ev.head_sha.strip()

    corrupt_sources: list[str] = []
    fail_sources: list[str] = []
    pending_sources: list[str] = []
    pass_sources: list[str] = []

    def _record_verdict(kind: str | None, source: str, rec_sha: str) -> None:
        if kind is None:
            return
        is_stale = bool(rec_sha and current_sha and not _sha_matches(rec_sha, current_sha))
        if is_stale:
            # Never allow a stale PASS (or any stale SHA verdict) to govern a newer head SHA.
            return
        payload["matched_sources"].append({"source": source, "classification": kind, "head_sha": rec_sha})
        if kind == "fail":
            fail_sources.append(source)
        elif kind == "pending":
            pending_sources.append(source)
        elif kind == "pass":
            pass_sources.append(source)

    # 1. Inspect canonical .ops/peer_review_ledger.jsonl
    ledger_path = ops_dir / "peer_review_ledger.jsonl"
    if ledger_path.is_file():
        try:
            raw_lines = ledger_path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            corrupt_sources.append(f"{ledger_path.name}:{type(exc).__name__}")
            raw_lines = []
        for idx, line in enumerate(raw_lines, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError:
                if pr_str in stripped or (current_sha and current_sha[:8].lower() in stripped.lower()):
                    corrupt_sources.append(f"{ledger_path.name}:L{idx}")
                continue
            if not isinstance(rec, dict):
                continue
            rec_pr = _normalize_pr_id(rec.get("pr") or rec.get("pr_number"))
            rec_sha = str(rec.get("head_sha") or rec.get("commit_sha") or rec.get("sha") or "").strip()
            if rec_pr != pr_str and not (rec_sha and current_sha and _sha_matches(rec_sha, current_sha)):
                continue
            _record_verdict(_classify_peer_review_record(rec), f"{ledger_path.name}:L{idx}", rec_sha)

    # 2. Inspect per-PR receipt / lock files under .ops/
    for rec_path in _discover_peer_review_files(ops_dir, pr_ev.pr_number, current_sha):
        try:
            raw_text = rec_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            corrupt_sources.append(f"{rec_path.name}:{type(exc).__name__}")
            continue
        if not raw_text.strip():
            if rec_path.suffix.lower() == ".lock":
                _record_verdict("pending", rec_path.name, "")
            else:
                corrupt_sources.append(f"{rec_path.name}:empty")
            continue
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            corrupt_sources.append(f"{rec_path.name}:invalid_json")
            continue
        if not isinstance(parsed, dict):
            corrupt_sources.append(f"{rec_path.name}:non_object_json")
            continue
        rec_pr = _normalize_pr_id(parsed.get("pr") or parsed.get("pr_number"))
        rec_sha = str(parsed.get("head_sha") or parsed.get("commit_sha") or parsed.get("sha") or "").strip()
        if rec_pr and rec_pr != pr_str and not (rec_sha and current_sha and _sha_matches(rec_sha, current_sha)):
            continue
        cls = _classify_peer_review_record(parsed)
        if cls is None and rec_path.suffix.lower() == ".lock":
            cls = "pending"
        _record_verdict(cls, rec_path.name, rec_sha)

    # 3. Inspect PR reviews & comments attached to pr_ev
    for idx, review in enumerate(pr_ev.reviews or ()):
        if not isinstance(review, dict):
            continue
        state = str(review.get("state") or "").strip().upper()
        body = str(review.get("body") or "")
        rev_sha = str(review.get("commit_oid") or review.get("head_sha") or review.get("sha") or "").strip()
        if state == "CHANGES_REQUESTED" or _PEER_REVIEW_VERDICT_FAIL_RE.search(body):
            _record_verdict("fail", f"pr_review:{idx}", rev_sha)
        elif state == "APPROVED" or _PEER_REVIEW_VERDICT_PASS_RE.search(body):
            _record_verdict("pass", f"pr_review:{idx}", rev_sha)

    for idx, comment in enumerate(pr_ev.comments or ()):
        if not isinstance(comment, dict):
            continue
        body = str(comment.get("body") or "")
        cmt_sha = str(comment.get("head_sha") or comment.get("commit_sha") or "").strip()
        if _PEER_REVIEW_VERDICT_FAIL_RE.search(body):
            _record_verdict("fail", f"pr_comment:{idx}", cmt_sha)
        elif _PEER_REVIEW_VERDICT_PASS_RE.search(body):
            _record_verdict("pass", f"pr_comment:{idx}", cmt_sha)

    # Precedence (fail-closed): corrupt > fail > pending > pass > absent
    if corrupt_sources:
        payload["corrupt_sources"] = corrupt_sources
        return False, "HOLD", "peer_review_corrupt_receipt", payload
    if fail_sources:
        payload["fail_sources"] = fail_sources
        return False, "FAIL", "peer_review_failed", payload
    if pending_sources:
        payload["pending_sources"] = pending_sources
        return False, "HOLD", "peer_review_pending", payload
    if pass_sources:
        payload["pass_sources"] = pass_sources
        return True, "PASS", "peer_review_passed", payload
    return True, "SKIP", "peer_review_not_found", payload


def _extract_merge_sha(stdout: str) -> str:
    match = _MERGE_SHA_RE.search(stdout or "")
    return match.group(1) if match else "unknown"


def _evaluate_semantic_gate_verdict(res: Any) -> tuple[bool, str]:
    """Interpret a semantic gate verdict returned by ``verify_ast_merge``."""
    if isinstance(res, bool):
        return res, "" if res else "returned_false"
    if isinstance(res, dict):
        for key in ("ok", "passed", "approved"):
            if key in res:
                allowed = bool(res[key])
                reason = str(
                    res.get("reason")
                    or res.get("detail")
                    or ("" if allowed else res.get("verdict") or "")
                )
                return allowed, reason
        return bool(res), "" if res else "empty_verdict"
    for attr in ("ok", "passed", "approved"):
        if hasattr(res, attr):
            allowed = bool(getattr(res, attr))
            reason = str(
                getattr(res, "reason", "")
                or getattr(res, "detail", "")
                or ("" if allowed else getattr(res, "verdict", "") or "")
            )
            return allowed, reason
    allowed = bool(res)
    return allowed, "" if allowed else "falsy_verdict"


def _to_json_dict(obj: Any) -> dict[str, Any]:
    """Best-effort conversion of a report/receipt object into a plain dict."""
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


def _interpret_visual_gate_verdict(res: Any) -> tuple[bool, str, dict[str, Any]]:
    """Interpret a CrucibleReceiptV1-compatible dict, object, or bool verdict."""
    if isinstance(res, bool):
        return res, "" if res else "visual_gate_rejected", {"passed": res}
    if isinstance(res, dict):
        receipt = dict(res)
        allowed: bool | None = None
        for key in ("approved", "passed", "ok"):
            if key in res and res[key] is not None:
                allowed = bool(res[key])
                break
        if allowed is None and "verdict" in res and res["verdict"] is not None:
            allowed = str(res["verdict"]).strip().upper() in {"PASS", "PASSED", "APPROVED"}
        if allowed is None and "status" in res and res["status"] is not None:
            allowed = str(res["status"]).strip().lower() in {"pass", "passed", "ok", "approved"}
        if allowed is None:
            allowed = bool(res)
        reason = str(
            res.get("reason")
            or res.get("detail")
            or ("" if allowed else res.get("verdict") or res.get("status") or "visual_gate_rejected")
        )
        return allowed, reason, receipt
    receipt = _to_json_dict(res)
    allowed = None
    for attr in ("approved", "passed", "ok"):
        if hasattr(res, attr) and getattr(res, attr) is not None:
            allowed = bool(getattr(res, attr))
            break
    if allowed is None and hasattr(res, "verdict") and getattr(res, "verdict") is not None:
        allowed = str(getattr(res, "verdict")).strip().upper() in {"PASS", "PASSED", "APPROVED"}
    if allowed is None and hasattr(res, "status") and getattr(res, "status") is not None:
        allowed = str(getattr(res, "status")).strip().lower() in {"pass", "passed", "ok", "approved"}
    if allowed is None:
        allowed = bool(res)
    reason = str(
        getattr(res, "reason", "")
        or getattr(res, "detail", "")
        or (
            ""
            if allowed
            else getattr(res, "verdict", "") or getattr(res, "status", "") or "visual_gate_rejected"
        )
    )
    return allowed, reason, receipt


def _interpret_conflict_verdict(res: Any) -> tuple[bool, str, dict[str, Any]]:
    """Interpret a conflict auto-merge resolver verdict."""
    if isinstance(res, bool):
        return res, "" if res else "conflict_auto_merge_failed", {"ok": res}
    if isinstance(res, dict):
        payload = dict(res)
        allowed: bool | None = None
        for key in ("ok", "passed", "approved", "resolved"):
            if key in res and res[key] is not None:
                allowed = bool(res[key])
                break
        if allowed is None and "verdict" in res and res["verdict"] is not None:
            allowed = str(res["verdict"]).strip().upper() in {
                "MERGED_VERIFIED",
                "PASS",
                "PASSED",
                "APPROVED",
                "RESOLVED",
            }
        if allowed is None:
            allowed = bool(res)
        reason = str(
            res.get("error")
            or res.get("reason")
            or res.get("detail")
            or ("" if allowed else res.get("verdict") or "conflict_auto_merge_failed")
        )
        return allowed, reason, payload
    payload = _to_json_dict(res)
    allowed = None
    for attr in ("ok", "passed", "approved", "resolved"):
        if hasattr(res, attr) and getattr(res, attr) is not None:
            allowed = bool(getattr(res, attr))
            break
    if allowed is None and hasattr(res, "verdict") and getattr(res, "verdict") is not None:
        allowed = str(getattr(res, "verdict")).strip().upper() in {
            "MERGED_VERIFIED",
            "PASS",
            "PASSED",
            "APPROVED",
            "RESOLVED",
        }
    if allowed is None:
        allowed = bool(res)
    reason = str(
        getattr(res, "error", "")
        or getattr(res, "reason", "")
        or getattr(res, "detail", "")
        or ("" if allowed else getattr(res, "verdict", "") or "conflict_auto_merge_failed")
    )
    return allowed, reason, payload


def _run_optional_semantic_gate(
    pr_ev: PREligibilityResult,
    repo_dir: Path,
    *,
    ci_verified_head_sha: str | None = None,
    allow_gpu_in_eval_worktrees: bool | None = None,
) -> tuple[bool, str]:
    """Optional lazy semantic AST merge gate; gracefully skips when unavailable."""
    try:
        from fractalpus.autopilot.phase4_semantic_gate import verify_ast_merge  # type: ignore[import-not-found]
    except ImportError:
        return True, ""
    has_py = any(f.endswith(".py") for f in pr_ev.files)
    try:
        try:
            res = verify_ast_merge(
                repo_dir,
                list(pr_ev.files),
                include_always_on_invariants=has_py and not bool(ci_verified_head_sha),
                ci_verified_head_sha=ci_verified_head_sha,
                head_sha=pr_ev.head_sha or None,
                allow_gpu_in_eval_worktrees=allow_gpu_in_eval_worktrees,
            )
        except TypeError:
            try:
                res = verify_ast_merge(
                    repo_dir,
                    list(pr_ev.files),
                    include_always_on_invariants=has_py and not bool(ci_verified_head_sha),
                    ci_verified_head_sha=ci_verified_head_sha,
                    head_sha=pr_ev.head_sha or None,
                )
            except TypeError:
                try:
                    res = verify_ast_merge(repo_dir, list(pr_ev.files))
                except TypeError:
                    try:
                        res = verify_ast_merge(
                            pr_number=pr_ev.pr_number,
                            head_ref=pr_ev.head_ref,
                            files=list(pr_ev.files),
                            repo_dir=repo_dir,
                        )
                    except TypeError:
                        res = verify_ast_merge(pr_ev)
    except Exception as exc:
        return False, f"semantic_gate_exception:{type(exc).__name__}: {exc}"
    return _evaluate_semantic_gate_verdict(res)


_SHA_CACHE_MAX_ENTRIES = 512


def _load_sha_verdict_cache(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    entries = data.get("entries") if isinstance(data, dict) else None
    return dict(entries) if isinstance(entries, dict) else {}


def _save_sha_verdict_cache(path: Path, entries: Mapping[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    trimmed = dict(list(entries.items())[-_SHA_CACHE_MAX_ENTRIES:])
    payload = {"schema_version": "1.0", "entries": trimmed}
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _sha_cache_key(
    pr_number: int,
    head_sha: str,
    main_sha: str,
    policy_fp: str = "",
) -> str:
    if policy_fp:
        return f"{pr_number}:{head_sha}:{main_sha}:{policy_fp}"
    return f"{pr_number}:{head_sha}:{main_sha}"


_INVARIANT_CI_CHECK_KEYWORDS: tuple[str, ...] = (
    "pytest",
    "test",
    "invariant",
    "python",
    "ci_local",
    "verify",
    "quality",
    "unit",
    "hygiene",
    "anti_theater",
    "anti-theater",
)
_NON_INVARIANT_CI_KEYWORDS: tuple[str, ...] = (
    "doc",
    "docs",
    "markdown",
    "spell",
    "label",
    "cla",
    "size",
)
_TRANSIENT_FAILURE_PREFIXES: tuple[str, ...] = (
    "pr_head_commit_unavailable:",
    "pr_eval_worktree_checkout_failed:",
    "indexless_merge_tree_failed:",
    "semantic_gate_exception:",
    "TimeoutExpired:",
    "OSError:",
    "RuntimeError: pr_eval_worktree_checkout_failed:",
)


def _is_executed_success_check(check: Any) -> bool:
    """Return True ONLY when a check actually executed and concluded SUCCESS (not SKIPPED/NEUTRAL)."""
    if not isinstance(check, Mapping):
        return False
    if "state" in check and "conclusion" not in check:
        return str(check.get("state") or "").strip().upper() == "SUCCESS"
    status = str(check.get("status") or "").strip().upper()
    conclusion = str(check.get("conclusion") or "").strip().upper()
    if status and status != "COMPLETED":
        return False
    return conclusion == "SUCCESS"


def _has_verified_invariant_ci_checks(
    checks: Sequence[dict[str, Any]],
    files: Sequence[str],
) -> bool:
    """Return True only when relevant CI checks actually executed with SUCCESS."""
    succeeded = [c for c in checks if _is_executed_success_check(c)]
    if not succeeded:
        return False
    has_py = any(f.endswith(".py") for f in files)
    if not has_py:
        return True
    for check in succeeded:
        name = _check_name(check).lower()
        if not name:
            continue
        if any(kw in name for kw in _INVARIANT_CI_CHECK_KEYWORDS):
            is_docs_only = any(dk in name for dk in _NON_INVARIANT_CI_KEYWORDS) and not any(
                strong in name for strong in ("pytest", "python", "invariant", "unit")
            )
            if not is_docs_only:
                return True
    return False


def _is_transient_operational_failure(reason: str) -> bool:
    """Return True if a failure reason indicates transient infra/IO failure (must NOT be cached)."""
    text = str(reason or "").strip()
    if not text:
        return False
    return any(text.startswith(prefix) for prefix in _TRANSIENT_FAILURE_PREFIXES)


def _record_merkle_pr_merge(
    repo_dir: Path,
    *,
    pr_number: int,
    merge_sha: str,
    branch: str,
    issue_number: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Lazy, fail-open Merkle provenance recording for PR merges."""
    try:
        from fractalpus.merkle_provenance import MerkleProvenanceLedger

        ledger = MerkleProvenanceLedger(repo_dir / ".ops" / "merkle_provenance.jsonl")
        ledger.record_pr_merge(
            actor="autopilot.merge_train_v2",
            pr_number=pr_number,
            merge_sha=merge_sha,
            branch=branch,
            issue_number=issue_number,
            metadata=metadata,
        )
    except Exception:
        pass


def _record_merkle_custom(
    repo_dir: Path,
    *,
    actor: str,
    payload: dict[str, Any],
) -> None:
    """Lazy, fail-open Merkle provenance recording for custom autopilot actions."""
    try:
        from fractalpus.merkle_provenance import MerkleProvenanceLedger

        ledger = MerkleProvenanceLedger(repo_dir / ".ops" / "merkle_provenance.jsonl")
        ledger.record_action("custom", actor, payload)
    except Exception:
        pass


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_runner(
    cmd: Sequence[str],
    *,
    cwd: Path | str | None = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        **windows_silent_subprocess_kwargs(),
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, sort_keys=True) + "\n")


def _load_repo_forbidden_patterns(repo_dir: Path) -> tuple[str, ...]:
    patterns: list[str] = list(DEFAULT_FORBIDDEN_PATH_PATTERNS)
    for rel in ("fractalpus.config.json", ".ops/fractalpus.json"):
        cfg_path = repo_dir / rel
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        extra = (data.get("safety_rails") or {}).get("forbidden_path_patterns") or []
        for pat in extra:
            if isinstance(pat, str) and pat.strip() and pat not in patterns:
                patterns.append(pat.strip())
    return tuple(patterns)


def _extract_pr_files(pr: dict[str, Any]) -> list[str]:
    raw_files = pr.get("files") or []
    result: list[str] = []
    for item in raw_files:
        if isinstance(item, str):
            result.append(item.replace("\\", "/"))
        elif isinstance(item, dict) and item.get("path"):
            result.append(str(item["path"]).replace("\\", "/"))
    return sorted(set(result))


def _check_name(check: dict[str, Any]) -> str:
    return str(check.get("name") or check.get("context") or "").strip()


def _classify_status_check(check: Any) -> str:
    """Return 'green', 'pending', or 'failed' for a GitHub statusCheckRollup entry."""
    if not isinstance(check, Mapping):
        return "failed"
    # StatusContext uses 'state'; CheckRun uses 'status' + 'conclusion'
    if "state" in check and "conclusion" not in check:
        state = str(check.get("state") or "").strip().upper()
        if state == "SUCCESS":
            return "green"
        if state in ("PENDING", "EXPECTED", ""):
            return "pending"
        return "failed"

    status = str(check.get("status") or "").strip().upper()
    conclusion = str(check.get("conclusion") or "").strip().upper()
    if status and status != "COMPLETED":
        return "pending"
    if conclusion in GREEN_CHECK_CONCLUSIONS:
        return "green"
    if status == "COMPLETED" and not conclusion:
        return "failed"
    if not conclusion:
        return "pending"
    return "failed"


def check_immutable_safety_rails(
    files: Sequence[str],
    status_checks: Sequence[dict[str, Any]],
    forbidden_patterns: Sequence[str] | None = None,
) -> list[str]:
    """Verify PR files and required safety checks against immutable safety rails."""
    patterns = tuple(forbidden_patterns) if forbidden_patterns is not None else DEFAULT_FORBIDDEN_PATH_PATTERNS
    violations: list[str] = []

    for raw_path in files:
        norm = raw_path.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        basename = Path(norm).name
        for pat in patterns:
            if fnmatch.fnmatch(norm, pat) or fnmatch.fnmatch(basename, pat):
                violations.append(f"forbidden_path:{norm} (matched {pat})")
                break

    for check in status_checks:
        name = _check_name(check).lower()
        if any(kw in name for kw in SAFETY_CHECK_KEYWORDS):
            if _classify_status_check(check) == "failed":
                violations.append(f"safety_check_failed:{_check_name(check)}")

    return violations


@dataclass(frozen=True)
class PREligibilityResult:
    """Evaluation outcome for a single open pull request."""

    pr_number: int
    head_ref: str
    eligible: bool
    reason: str
    escalate: bool = False
    violations: tuple[str, ...] = field(default_factory=tuple)
    files: tuple[str, ...] = field(default_factory=tuple)
    created_at: str = ""
    title: str = ""
    body: str = ""
    head_sha: str = ""
    ci_green: bool = False
    ci_invariants_verified: bool = False
    reviews: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    comments: tuple[dict[str, Any], ...] = field(default_factory=tuple)


_ORIGIN_GATE_TRIGGER_KEYS: frozenset[str] = frozenset(
    {
        "author",
        "author_login",
        "authorAssociation",
        "author_association",
        "isCrossRepository",
        "is_cross_repository",
        "headRepository",
        "headRepositoryOwner",
        "head_repo_full_name",
        "base_repo_full_name",
    }
)


def evaluate_pr_eligibility(
    pr: dict[str, Any],
    forbidden_patterns: Sequence[str] | None = None,
    *,
    repo_dir: Path | str | None = None,
    enforce_origin_gate: bool | None = None,
) -> PREligibilityResult:
    """Evaluate whether a PR is eligible for deterministic autonomous merge."""
    pr_number = int(pr["number"])
    head_ref = str(pr.get("headRefName") or "")
    head_sha = str(pr.get("headRefOid") or pr.get("head_sha") or "").strip()
    files = tuple(_extract_pr_files(pr))
    created_at = str(pr.get("createdAt") or "")
    title = str(pr.get("title") or "")
    body = str(pr.get("body") or "")
    checks = list(pr.get("statusCheckRollup") or [])
    reviews = tuple(r for r in (pr.get("reviews") or ()) if isinstance(r, dict))
    comments = tuple(c for c in (pr.get("comments") or ()) if isinstance(c, dict))

    should_enforce_origin = (
        enforce_origin_gate is True
        or (
            enforce_origin_gate is not False
            and any(k in pr for k in _ORIGIN_GATE_TRIGGER_KEYS)
        )
    )
    if should_enforce_origin:
        origin_decision = evaluate_pr_origin_gate(pr, repo_dir=repo_dir)
        if not origin_decision.allowed:
            return PREligibilityResult(
                pr_number=pr_number,
                head_ref=head_ref,
                eligible=False,
                reason=origin_decision.reason,
                escalate=True,
                violations=(origin_decision.reason,),
                files=files,
                created_at=created_at,
                title=title,
                body=body,
                head_sha=head_sha,
                reviews=reviews,
                comments=comments,
            )

    if pr.get("isDraft"):
        return PREligibilityResult(
            pr_number=pr_number,
            head_ref=head_ref,
            eligible=False,
            reason="draft",
            escalate=False,
            files=files,
            created_at=created_at,
            title=title,
            body=body,
            head_sha=head_sha,
        )

    if not head_sha:
        return PREligibilityResult(
            pr_number=pr_number,
            head_ref=head_ref,
            eligible=False,
            reason="missing_head_sha",
            escalate=False,
            files=files,
            created_at=created_at,
            title=title,
            body=body,
            head_sha="",
        )

    violations = tuple(check_immutable_safety_rails(files, checks, forbidden_patterns))
    if violations:
        return PREligibilityResult(
            pr_number=pr_number,
            head_ref=head_ref,
            eligible=False,
            reason="safety_rail_violation",
            escalate=True,
            violations=violations,
            files=files,
            created_at=created_at,
            title=title,
            body=body,
            head_sha=head_sha,
        )

    mergeable = str(pr.get("mergeable") or "").upper()
    merge_state = str(pr.get("mergeStateStatus") or "").upper()
    if mergeable == "CONFLICTING" or merge_state in CONFLICT_MERGE_STATES:
        return PREligibilityResult(
            pr_number=pr_number,
            head_ref=head_ref,
            eligible=False,
            reason="merge_conflict",
            escalate=True,
            files=files,
            created_at=created_at,
            title=title,
            body=body,
            head_sha=head_sha,
        )
    if mergeable != "MERGEABLE":
        return PREligibilityResult(
            pr_number=pr_number,
            head_ref=head_ref,
            eligible=False,
            reason=f"not_mergeable:{mergeable or 'UNKNOWN'}",
            escalate=False,
            files=files,
            created_at=created_at,
            title=title,
            body=body,
            head_sha=head_sha,
        )
    if merge_state not in ELIGIBLE_MERGE_STATES:
        return PREligibilityResult(
            pr_number=pr_number,
            head_ref=head_ref,
            eligible=False,
            reason=f"merge_state_blocked:{merge_state or 'UNKNOWN'}",
            escalate=False,
            files=files,
            created_at=created_at,
            title=title,
            body=body,
            head_sha=head_sha,
        )

    pending_checks: list[str] = []
    failed_checks: list[str] = []
    for check in checks:
        cls = _classify_status_check(check)
        if cls == "pending":
            pending_checks.append(_check_name(check) or "unnamed")
        elif cls == "failed":
            failed_checks.append(_check_name(check) or "unnamed")

    if failed_checks:
        return PREligibilityResult(
            pr_number=pr_number,
            head_ref=head_ref,
            eligible=False,
            reason=f"checks_failed:{','.join(failed_checks)}",
            escalate=True,
            files=files,
            created_at=created_at,
            title=title,
            body=body,
            head_sha=head_sha,
        )
    if pending_checks:
        return PREligibilityResult(
            pr_number=pr_number,
            head_ref=head_ref,
            eligible=False,
            reason=f"checks_pending:{','.join(pending_checks)}",
            escalate=False,
            files=files,
            created_at=created_at,
            title=title,
            body=body,
            head_sha=head_sha,
        )

    executed_success_checks = [c for c in checks if _is_executed_success_check(c)]
    if not executed_success_checks:
        receipt_ok, _receipt_details = has_verified_local_and_peer_review_receipt(pr, repo_dir=repo_dir)
        if not receipt_ok:
            return PREligibilityResult(
                pr_number=pr_number,
                head_ref=head_ref,
                eligible=False,
                reason="zero_required_checks_unverified",
                escalate=True,
                files=files,
                created_at=created_at,
                title=title,
                body=body,
                head_sha=head_sha,
                ci_green=False,
                ci_invariants_verified=False,
                reviews=reviews,
                comments=comments,
            )
        return PREligibilityResult(
            pr_number=pr_number,
            head_ref=head_ref,
            eligible=True,
            reason="eligible_local_verified_receipt",
            escalate=False,
            files=files,
            created_at=created_at,
            title=title,
            body=body,
            head_sha=head_sha,
            ci_green=False,
            ci_invariants_verified=False,
            reviews=reviews,
            comments=comments,
        )

    return PREligibilityResult(
        pr_number=pr_number,
        head_ref=head_ref,
        eligible=True,
        reason="eligible",
        escalate=False,
        files=files,
        created_at=created_at,
        title=title,
        body=body,
        head_sha=head_sha,
        ci_green=True,
        ci_invariants_verified=_has_verified_invariant_ci_checks(checks, files),
        reviews=reviews,
        comments=comments,
    )


@dataclass(frozen=True)
class TrainQueueS0Receipt:
    """Execution receipt for Pure-Blood S0 ``train_queue_s0`` or Python fallback."""

    backend: str
    operation: str
    latency_ms: float
    binary_path: str
    fallback_reason: str = ""
    pr_count: int = 0
    wave_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "operation": self.operation,
            "latency_ms": self.latency_ms,
            "binary_path": self.binary_path,
            "fallback_reason": self.fallback_reason,
            "pr_count": self.pr_count,
            "wave_count": self.wave_count,
        }


def resolve_train_queue_s0_binary(repo_root: Path | str | None = None) -> Path | None:
    """Locate the Pure-Blood S0 ``train_queue_s0`` executable if present."""
    env_bin = os.environ.get("FRACTALPUS_TRAIN_QUEUE_S0_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin).expanduser()
        if candidate.is_file():
            return candidate.resolve()

    exe_names = ("train_queue_s0.exe", "train_queue_s0") if os.name == "nt" else ("train_queue_s0", "train_queue_s0.exe")
    rel_dirs = (
        Path("fractalpus-native") / "train_queue_s0",
        Path("fractalpus-native") / "train_queue_s0" / "build",
        Path("fractalpus-native") / "train_queue_s0" / "target" / "release",
        Path("fractalpus-native") / "train_queue_s0" / "target" / "debug",
        Path("fractalpus-native") / "train_queue_s0" / "target",
        Path("fractalpus-native") / "train_queue_s0" / "bin",
    )

    search_roots: list[Path] = []
    if repo_root is not None:
        search_roots.append(Path(repo_root).expanduser().resolve())
    module_path = Path(__file__).resolve()
    for parent in module_path.parents:
        if parent not in search_roots:
            search_roots.append(parent)

    for root in search_roots:
        for rel_dir in rel_dirs:
            for name in exe_names:
                candidate = root / rel_dir / name
                if candidate.is_file():
                    return candidate.resolve()

    which_hit = shutil.which("train_queue_s0")
    if which_hit:
        return Path(which_hit).resolve()
    return None


def _paths_or_globs_overlap(a: str, b: str) -> bool:
    """Return True when two file paths or glob patterns overlap."""
    if a == b:
        return True
    if ("*" in a or "?" in a) and fnmatch.fnmatchcase(b, a):
        return True
    if ("*" in b or "?" in b) and fnmatch.fnmatchcase(a, b):
        return True
    return False


def _compute_file_overlap(pr_files: Sequence[str], claimed_files: Sequence[str]) -> list[str]:
    if not pr_files or not claimed_files:
        return []
    claimed_set = set(claimed_files)
    has_glob = any("*" in c or "?" in c for c in claimed_set)
    overlap: set[str] = set()
    for path in pr_files:
        if path in claimed_set:
            overlap.add(path)
        elif has_glob or "*" in path or "?" in path:
            if any(_paths_or_globs_overlap(path, c) for c in claimed_set):
                overlap.add(path)
    return sorted(overlap)


def order_disjoint_prs_with_receipt(
    eligible_prs: Sequence[PREligibilityResult],
    *,
    priorities: Mapping[int, int] | None = None,
    repo_root: Path | str | None = None,
    force_python: bool = False,
) -> tuple[
    list[PREligibilityResult],
    list[tuple[PREligibilityResult, list[str]]],
    list[list[PREligibilityResult]],
    TrainQueueS0Receipt,
]:
    """Order PRs into conflict-free waves via S0 ``train_queue_s0`` with Python fallback."""
    prio_map = priorities or {}
    pr_by_num = {pr.pr_number: pr for pr in eligible_prs}
    bin_path: Path | None = None
    fallback_reason = "force_python"

    if not force_python:
        bin_path = resolve_train_queue_s0_binary(repo_root=repo_root)
        if bin_path is None:
            fallback_reason = "binary_not_found"
        else:
            payload = {
                "prs": [
                    {
                        "pr_number": pr.pr_number,
                        "created_at": pr.created_at,
                        "priority": int(prio_map.get(pr.pr_number, 0)),
                        "files": list(pr.files),
                    }
                    for pr in eligible_prs
                ]
            }
            t0 = time.perf_counter()
            try:
                proc = subprocess.run(
                    [str(bin_path), "order"],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                if proc.returncode == 0:
                    parsed = json.loads(proc.stdout)
                    if isinstance(parsed, dict) and parsed.get("ok") is True:
                        selected = [pr_by_num[int(n)] for n in parsed.get("selected", []) if int(n) in pr_by_num]
                        deferred: list[tuple[PREligibilityResult, list[str]]] = []
                        for item in parsed.get("deferred", []):
                            if isinstance(item, Mapping):
                                pr_num = int(item.get("pr_number", 0))
                                if pr_num in pr_by_num:
                                    ov = [str(f) for f in (item.get("overlap") or [])]
                                    deferred.append((pr_by_num[pr_num], ov))
                        waves: list[list[PREligibilityResult]] = []
                        for raw_wave in parsed.get("waves", []):
                            if isinstance(raw_wave, list):
                                wave = [pr_by_num[int(n)] for n in raw_wave if int(n) in pr_by_num]
                                if wave:
                                    waves.append(wave)
                        receipt = TrainQueueS0Receipt(
                            backend="blood_s0",
                            operation="order",
                            latency_ms=latency_ms,
                            binary_path=str(bin_path),
                            fallback_reason="",
                            pr_count=len(eligible_prs),
                            wave_count=len(waves),
                        )
                        return selected, deferred, waves, receipt
                    fallback_reason = str(parsed.get("error_code") or "invalid_response") if isinstance(parsed, dict) else "invalid_response"
                else:
                    fallback_reason = f"exit_code:{proc.returncode}"
            except subprocess.TimeoutExpired:
                fallback_reason = "timeout"
            except (OSError, ValueError, TypeError, KeyError) as exc:
                fallback_reason = f"{type(exc).__name__}"

    # Pure-Python fallback: priority ordering + glob/file overlap detection + conflict-free waves.
    t0 = time.perf_counter()
    ordered = sorted(
        eligible_prs,
        key=lambda item: (-int(prio_map.get(item.pr_number, 0)), item.created_at, item.pr_number),
    )
    remaining = list(ordered)
    waves_py: list[list[PREligibilityResult]] = []
    deferred_py: list[tuple[PREligibilityResult, list[str]]] = []

    while remaining:
        wave: list[PREligibilityResult] = []
        claimed: list[str] = []
        next_remaining: list[PREligibilityResult] = []
        for pr in remaining:
            overlap = _compute_file_overlap(pr.files, claimed)
            if overlap:
                if not waves_py:
                    deferred_py.append((pr, overlap))
                next_remaining.append(pr)
            else:
                wave.append(pr)
                claimed.extend(pr.files)
        if not wave:
            # Safety guard against degenerate empty-wave loop.
            waves_py.append(next_remaining)
            break
        waves_py.append(wave)
        remaining = next_remaining

    selected_py = waves_py[0] if waves_py else []
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    receipt_py = TrainQueueS0Receipt(
        backend="python_fallback",
        operation="order",
        latency_ms=latency_ms,
        binary_path=str(bin_path) if bin_path is not None else "",
        fallback_reason=fallback_reason,
        pr_count=len(eligible_prs),
        wave_count=len(waves_py),
    )
    return selected_py, deferred_py, waves_py, receipt_py


def order_disjoint_prs(
    eligible_prs: Sequence[PREligibilityResult],
) -> tuple[list[PREligibilityResult], list[tuple[PREligibilityResult, list[str]]]]:
    """Order oldest green PRs first, deferring PRs that overlap already-selected file sets."""
    selected, deferred, _waves, _receipt = order_disjoint_prs_with_receipt(eligible_prs)
    return selected, deferred


def match_worktree_for_branch(
    worktree_porcelain: str,
    branch_name: str,
    repo_root: Path | None = None,
) -> list[Path]:
    """Return non-main, unlocked worktree paths checked out to ``branch_name``."""
    target_ref = f"refs/heads/{branch_name}"
    resolved_root = repo_root.resolve() if repo_root is not None else None
    matches: list[Path] = []

    current_path: Path | None = None
    current_branch: str | None = None
    current_locked = False

    def _flush() -> None:
        if current_path is None or current_branch != target_ref or current_locked:
            return
        if resolved_root is not None and current_path.resolve() == resolved_root:
            return
        matches.append(current_path)

    for raw_line in worktree_porcelain.splitlines():
        line = raw_line.strip()
        if not line:
            _flush()
            current_path = None
            current_branch = None
            current_locked = False
            continue
        if line.startswith("worktree "):
            current_path = Path(line[len("worktree ") :].strip())
        elif line.startswith("branch "):
            current_branch = line[len("branch ") :].strip()
        elif line == "locked" or line.startswith("locked "):
            current_locked = True
    _flush()
    return matches


def extract_linked_issues(body: str) -> list[int]:
    """Extract unique issue numbers referenced by Closes/Fixes/Resolves #N."""
    seen: set[int] = set()
    issues: list[int] = []
    for match in _LINKED_ISSUE_RE.finditer(body or ""):
        num = int(match.group(1))
        if num not in seen:
            seen.add(num)
            issues.append(num)
    return issues


def normalize_release_version(version: str) -> tuple[str, str]:
    """Return ``(tag, bare_semver)`` such as ``('v3.9.0', '3.9.0')``."""
    match = _SEMVER_RE.match(version.strip())
    if not match:
        raise ValueError(f"Invalid semantic version: {version!r} (expected vX.Y.Z)")
    bare = match.group(1)
    return f"v{bare}", bare



def build_conflict_graph(
    prs: Sequence[Mapping[str, Any]],
) -> dict[int, set[int]]:
    """Build an undirected conflict adjacency map keyed by PR number.

    Two PRs share an edge when any of their changed file paths or glob patterns
    overlap according to :func:`_compute_file_overlap`.
    """
    indexed: list[tuple[int, list[str]]] = []
    for pr in prs:
        num = int(pr.get("number", 0))
        files = _extract_pr_files(pr)
        indexed.append((num, files))

    graph: dict[int, set[int]] = {num: set() for num, _ in indexed}
    for i, (num_a, files_a) in enumerate(indexed):
        for j in range(i + 1, len(indexed)):
            num_b, files_b = indexed[j]
            if _compute_file_overlap(files_a, files_b):
                graph[num_a].add(num_b)
                graph[num_b].add(num_a)
    return graph


def plan_disjoint_waves(
    prs: Sequence[Mapping[str, Any]],
    *,
    priority_key: Callable[[Mapping[str, Any]], Any] | None = None,
) -> list[list[dict[str, Any]]]:
    """Partition PRs into deterministic, conflict-free parallel waves.

    Zero invented batch-size caps: every disjoint PR eligible for the current
    wave is placed in that wave regardless of count. Conflicts are determined
    by :func:`_compute_file_overlap` across paths and glob patterns.
    """
    if not prs:
        return []

    def _default_key(pr: Mapping[str, Any]) -> tuple[int, int]:
        return (int(pr.get("priority", 100)), int(pr.get("number", 0)))

    sort_fn = priority_key if priority_key is not None else _default_key
    ordered = sorted((dict(pr) for pr in prs), key=sort_fn)

    waves: list[list[dict[str, Any]]] = []
    wave_files: list[list[str]] = []

    for pr in ordered:
        pr_files = _extract_pr_files(pr)
        placed = False
        for idx, existing_files in enumerate(wave_files):
            if not _compute_file_overlap(pr_files, existing_files):
                waves[idx].append(pr)
                wave_files[idx].extend(pr_files)
                placed = True
                break
        if not placed:
            waves.append([pr])
            wave_files.append(list(pr_files))

    return waves


def plan_speculative_rebase_waves(
    waves: Sequence[Sequence[Mapping[str, Any]]],
    *,
    base_branch: str = "main",
) -> list[dict[str, Any]]:
    """Produce deterministic speculative rebase plans for ordered PR waves."""
    plans: list[dict[str, Any]] = []
    for wave_index, wave in enumerate(waves):
        pr_numbers = [int(pr.get("number", 0)) for pr in wave]
        branches = [str(pr.get("headRefName") or pr.get("branch") or "") for pr in wave]
        plans.append(
            {
                "wave_index": wave_index,
                "base_branch": base_branch,
                "pr_numbers": pr_numbers,
                "branches": branches,
                "speculative": True,
                "size": len(wave),
            }
        )
    return plans
