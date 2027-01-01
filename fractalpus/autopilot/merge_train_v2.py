"""Deterministic <5s Merge-Train v2 daemon and Never-Freeze Branch-Cut Release engine."""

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


@dataclass
class MergeVerifyStageResult:
    """Structured outcome for a single stage of MergeVerifyPipeline."""

    stage: str
    passed: bool
    outcome: str
    reason: str = ""
    detail: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _load_jev_enabled_config(repo_dir: Path) -> bool:
    """Resolve ``jev.enabled`` from Fractalpus config (defaults to True)."""
    try:
        from fractalpus.config_loader import load_config

        cfg = load_config(repo_dir)
        jev_cfg = cfg.get("jev")
        if isinstance(jev_cfg, Mapping) and "enabled" in jev_cfg:
            return bool(jev_cfg["enabled"])
    except Exception:
        pass
    for candidate in (repo_dir / ".ops" / "fractalpus.json", repo_dir / "fractalpus.config.json"):
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                jev_cfg = data.get("jev") if isinstance(data, Mapping) else None
                if isinstance(jev_cfg, Mapping) and "enabled" in jev_cfg:
                    return bool(jev_cfg["enabled"])
            except Exception:
                continue
    return True


def _resolve_bon_mav_use_jev(
    repo_dir: Path,
    override: bool | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Dynamically resolve ``bon_mav_use_jev`` from config + ``JEV_API_KEY``.

    Honors explicit ``True``/``False`` overrides while defaulting ``None`` to
    auto-enable when ``jev.enabled`` is True and ``JEV_API_KEY`` is configured.
    """
    jev_enabled = _load_jev_enabled_config(repo_dir)
    api_key_present = bool((os.environ.get("JEV_API_KEY") or "").strip())
    if override is False:
        return False, {
            "override": False,
            "jev_enabled_config": jev_enabled,
            "jev_api_key_present": api_key_present,
            "resolved_use_jev": False,
            "reason": "explicit_false_override",
        }
    if override is True:
        return True, {
            "override": True,
            "jev_enabled_config": jev_enabled,
            "jev_api_key_present": api_key_present,
            "resolved_use_jev": True,
            "reason": "explicit_true_override" if api_key_present else "explicit_true_missing_api_key",
        }
    if not jev_enabled:
        return False, {
            "override": None,
            "jev_enabled_config": False,
            "jev_api_key_present": api_key_present,
            "resolved_use_jev": False,
            "reason": "jev_config_disabled",
        }
    if not api_key_present:
        return False, {
            "override": None,
            "jev_enabled_config": True,
            "jev_api_key_present": False,
            "resolved_use_jev": False,
            "reason": "jev_api_key_unconfigured",
        }
    return True, {
        "override": None,
        "jev_enabled_config": True,
        "jev_api_key_present": True,
        "resolved_use_jev": True,
        "reason": "auto_enabled",
    }


def _annotate_bon_mav_jev_telemetry(
    bon_mav_report: dict[str, Any],
    *,
    pr_ev: PREligibilityResult,
    diff_text: str,
    resolution: Mapping[str, Any],
) -> tuple[str, str | None, dict[str, Any] | None]:
    """Attach honest scorer_backend, jev_receipt_id, and fallback telemetry."""
    verdicts = bon_mav_report.get("verdicts") or []
    report_backend = str(bon_mav_report.get("scorer_backend") or "").strip().lower()
    hosted_ran = report_backend in {"hosted_jev", "jev_live"} or any(
        isinstance(v, Mapping) and str(v.get("backend") or "").strip().lower() in {"hosted_jev", "jev_live"}
        for v in verdicts
    )
    if hosted_ran:
        receipt_id = str(bon_mav_report.get("jev_receipt_id") or bon_mav_report.get("receipt_id") or "").strip()
        if not receipt_id:
            for v in verdicts:
                if isinstance(v, Mapping):
                    cand = str(v.get("jev_receipt_id") or v.get("receipt_id") or "").strip()
                    if cand:
                        receipt_id = cand
                        break
        if not receipt_id:
            digest = hashlib.sha256(
                f"{pr_ev.pr_number}:{pr_ev.head_sha}:{diff_text}".encode("utf-8", "surrogatepass")
            ).hexdigest()[:16]
            receipt_id = f"jev-mt-{digest}"
        bon_mav_report["scorer_backend"] = "hosted_jev"
        bon_mav_report["jev_receipt_id"] = receipt_id
        bon_mav_report["jev_fallback"] = False
        return "hosted_jev", receipt_id, None

    override = resolution.get("override")
    jev_enabled = bool(resolution.get("jev_enabled_config", True))
    api_key_present = bool(resolution.get("jev_api_key_present", False))
    if override is False:
        scorer_backend = "deterministic_explicit_off"
        telemetry: dict[str, Any] = {
            "jev_fallback": False,
            "reason": "explicit_false_override",
            "scorer_backend": scorer_backend,
            "jev_enabled_config": jev_enabled,
            "jev_api_key_present": api_key_present,
            "requested_override": False,
            "pr_number": pr_ev.pr_number,
            "head_sha": pr_ev.head_sha,
        }
    else:
        scorer_backend = "deterministic_fallback"
        if not jev_enabled and override is None:
            fb_reason = "jev_config_disabled"
        elif not api_key_present:
            fb_reason = "jev_api_key_unconfigured"
        else:
            fb_reason = "hosted_jev_unavailable_fallback"
        telemetry = {
            "jev_fallback": True,
            "reason": fb_reason,
            "scorer_backend": scorer_backend,
            "jev_enabled_config": jev_enabled,
            "jev_api_key_present": api_key_present,
            "requested_override": override,
            "pr_number": pr_ev.pr_number,
            "head_sha": pr_ev.head_sha,
        }
    bon_mav_report["scorer_backend"] = scorer_backend
    bon_mav_report["jev_receipt_id"] = None
    bon_mav_report["jev_fallback"] = bool(telemetry["jev_fallback"])
    bon_mav_report["jev_fallback_telemetry"] = telemetry
    return scorer_backend, None, telemetry


@dataclass
class MergeVerifyResult:
    """Aggregated fail-closed verification outcome across MergeVerifyPipeline."""

    approved: bool
    blocked_stage: str | None
    reason: str
    escalation_reason: str
    stages: dict[str, dict[str, Any]]
    bon_mav_report: dict[str, Any] | None = None
    phase4_result: dict[str, Any] | None = None
    visual_receipt: dict[str, Any] | None = None
    conflict_resolution: dict[str, Any] | None = None
    repair_packet: dict[str, Any] | None = None
    scorer_backend: str | None = None
    jev_receipt_id: str | None = None
    jev_fallback_telemetry: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class MergeVerifyPipeline:
    """Composable fail-closed verification pipeline for PR merge admission."""

    def __init__(
        self,
        repo_dir: Path | str,
        *,
        enable_bon_mav: bool = True,
        bon_mav_use_jev: bool | None = None,
        enable_phase4_gate: bool = True,
        phase4_run_lint_type: bool = False,
        phase4_run_cone_tests: bool = False,
        phase4_include_always_on_invariants: bool = False,
        enable_conflict_auto_merge: bool = False,
        conflict_driver: str = "auto",
        visual_gate_hook: Callable[..., Any] | None = None,
        diff_provider: Callable[[PREligibilityResult], str] | None = None,
        bon_mav_verifier: Callable[..., Any] | None = None,
        phase4_gate_fn: Callable[..., Any] | None = None,
        conflict_resolver_fn: Callable[..., Any] | None = None,
        runner: CommandRunner | None = None,
    ) -> None:
        self.repo_dir = Path(repo_dir).resolve()
        self.enable_bon_mav = enable_bon_mav
        self.bon_mav_jev_override: bool | None = bon_mav_use_jev
        resolved_use_jev, resolution = _resolve_bon_mav_use_jev(self.repo_dir, bon_mav_use_jev)
        self.bon_mav_use_jev: bool = resolved_use_jev
        self.bon_mav_jev_resolution: dict[str, Any] = resolution
        self.enable_phase4_gate = enable_phase4_gate
        self.phase4_run_lint_type = phase4_run_lint_type
        self.phase4_run_cone_tests = phase4_run_cone_tests
        self.phase4_include_always_on_invariants = phase4_include_always_on_invariants
        self.enable_conflict_auto_merge = enable_conflict_auto_merge
        self.conflict_driver = conflict_driver
        self.visual_gate_hook = visual_gate_hook
        self.diff_provider = diff_provider
        self.bon_mav_verifier = bon_mav_verifier
        self.phase4_gate_fn = phase4_gate_fn
        self.conflict_resolver_fn = conflict_resolver_fn
        self.runner: CommandRunner = runner or _default_runner

    def _obtain_pr_diff(self, pr_ev: PREligibilityResult, diff_text: str | None) -> str:
        if diff_text is not None:
            return diff_text
        if self.diff_provider is not None:
            return str(self.diff_provider(pr_ev))
        proc = self.runner(["gh", "pr", "diff", str(pr_ev.pr_number)], cwd=self.repo_dir)
        if proc.returncode != 0:
            raise RuntimeError(
                f"gh pr diff #{pr_ev.pr_number} failed ({proc.returncode}): {proc.stderr.strip()}"
            )
        return proc.stdout or ""

    def _extract_bon_mav_findings(self, report_dict: Mapping[str, Any]) -> list[dict[str, Any]]:
        findings: list[dict[str, Any]] = []
        verdicts = report_dict.get("verdicts") or []
        for v in verdicts:
            if not isinstance(v, dict) or v.get("passed", True):
                continue
            v_findings = v.get("findings") or []
            if v_findings:
                for item in v_findings:
                    if isinstance(item, dict):
                        findings.append({"aspect": v.get("aspect", ""), **item})
                    else:
                        findings.append({"aspect": v.get("aspect", ""), "detail": str(item)})
            else:
                findings.append(
                    {
                        "aspect": v.get("aspect", ""),
                        "hard_veto": bool(v.get("hard_veto", False)),
                        "score": v.get("score"),
                    }
                )
        return findings

    def verify(
        self,
        pr_ev: PREligibilityResult,
        *,
        diff_text: str | None = None,
        file_triples: Mapping[str, tuple[str, str, str]] | None = None,
        is_conflicting: bool = False,
        eval_repo_dir: Path | None = None,
    ) -> MergeVerifyResult:
        eval_root = Path(eval_repo_dir).resolve() if eval_repo_dir is not None else self.repo_dir
        stages: dict[str, dict[str, Any]] = {}
        bon_mav_report: dict[str, Any] | None = None
        phase4_result: dict[str, Any] | None = None
        visual_receipt: dict[str, Any] | None = None
        conflict_resolution: dict[str, Any] | None = None
        scorer_backend: str | None = None
        jev_receipt_id: str | None = None
        jev_fallback_telemetry: dict[str, Any] | None = None

        # Pre-Stage 0: Peer-review receipt / lock gate (fail-closed for high-risk or >=5-file PRs)
        pr_allowed, pr_outcome, pr_reason, pr_payload = evaluate_peer_review_gate(pr_ev, self.repo_dir)
        stages["peer_review_gate"] = MergeVerifyStageResult(
            stage="peer_review_gate",
            passed=pr_allowed,
            outcome=pr_outcome,
            reason=pr_reason if not pr_allowed else "",
            detail=pr_reason,
            payload=pr_payload,
        ).to_dict()
        if not pr_allowed:
            return MergeVerifyResult(
                approved=False,
                blocked_stage="peer_review_gate",
                reason=pr_reason,
                escalation_reason=pr_reason,
                stages=stages,
                repair_packet={
                    "verdict": "HOLD" if pr_outcome == "HOLD" else "REJECT_ROUTE_TO_REPAIR",
                    "stage": "peer_review_gate",
                    "pr_number": pr_ev.pr_number,
                    "reason": pr_reason,
                    "changed_files": list(pr_ev.files),
                    "matched_sources": pr_payload.get("matched_sources", []),
                },
            )

        # Pre-Stage: conflict_auto_merge
        if is_conflicting and self.enable_conflict_auto_merge:
            try:
                if self.conflict_resolver_fn is not None:
                    try:
                        c_res = self.conflict_resolver_fn(
                            pr_ev,
                            self.repo_dir,
                            file_triples=file_triples,
                            driver=self.conflict_driver,
                        )
                    except TypeError:
                        try:
                            c_res = self.conflict_resolver_fn(pr_ev, self.repo_dir)
                        except TypeError:
                            c_res = self.conflict_resolver_fn(pr_ev)
                else:
                    from fractalpus.autopilot import phase4_semantic_gate as p4_mod

                    if file_triples:
                        c_res = p4_mod.run_semistructured_ast_merge(
                            self.repo_dir,
                            file_triples,
                            driver=self.conflict_driver,
                            run_lint_type=self.phase4_run_lint_type,
                            run_cone_tests=self.phase4_run_cone_tests,
                            include_always_on_invariants=self.phase4_include_always_on_invariants,
                        )
                    else:
                        git_resolver = getattr(p4_mod, "resolve_git_conflicts_semantically", None)
                        if not callable(git_resolver):
                            raise RuntimeError(
                                "No file_triples provided and resolve_git_conflicts_semantically is unavailable"
                            )
                        try:
                            c_res = git_resolver(
                                self.repo_dir,
                                driver=self.conflict_driver,
                                run_lint_type=self.phase4_run_lint_type,
                                run_cone_tests=self.phase4_run_cone_tests,
                                include_always_on_invariants=self.phase4_include_always_on_invariants,
                            )
                        except TypeError:
                            try:
                                c_res = git_resolver(
                                    self.repo_dir,
                                    list(pr_ev.files),
                                    driver=self.conflict_driver,
                                )
                            except TypeError:
                                try:
                                    c_res = git_resolver(self.repo_dir, pr_ev)
                                except TypeError:
                                    c_res = git_resolver(self.repo_dir)

                c_ok, c_reason, c_payload = _interpret_conflict_verdict(c_res)
                conflict_resolution = c_payload
                if not c_ok:
                    stages["conflict_auto_merge"] = MergeVerifyStageResult(
                        stage="conflict_auto_merge",
                        passed=False,
                        outcome="REJECTED",
                        reason=c_reason or "conflict_auto_merge_failed",
                        detail=c_reason,
                        payload=c_payload,
                    ).to_dict()
                    raw_rp = c_payload.get("repair_packet")
                    repair_packet = (
                        dict(raw_rp)
                        if isinstance(raw_rp, dict)
                        else {
                            "verdict": "REJECT_ROUTE_TO_REPAIR",
                            "stage": "conflict_auto_merge",
                            "pr_number": pr_ev.pr_number,
                            "error": c_reason or "conflict_auto_merge_failed",
                            "changed_files": list(pr_ev.files),
                        }
                    )
                    return MergeVerifyResult(
                        approved=False,
                        blocked_stage="conflict_auto_merge",
                        reason=c_reason or "conflict_auto_merge_failed",
                        escalation_reason="conflict_auto_merge_failed",
                        stages=stages,
                        conflict_resolution=conflict_resolution,
                        repair_packet=repair_packet,
                    )
                stages["conflict_auto_merge"] = MergeVerifyStageResult(
                    stage="conflict_auto_merge",
                    passed=True,
                    outcome=str(c_payload.get("verdict") or "MERGED_VERIFIED"),
                    reason="",
                    detail="",
                    payload=c_payload,
                ).to_dict()
            except Exception as exc:
                err_detail = f"{type(exc).__name__}: {exc}"
                stages["conflict_auto_merge"] = MergeVerifyStageResult(
                    stage="conflict_auto_merge",
                    passed=False,
                    outcome="ERROR",
                    reason="conflict_auto_merge_failed",
                    detail=err_detail,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="conflict_auto_merge",
                    reason=err_detail,
                    escalation_reason="conflict_auto_merge_failed",
                    stages=stages,
                    conflict_resolution=conflict_resolution,
                    repair_packet={
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "stage": "conflict_auto_merge",
                        "pr_number": pr_ev.pr_number,
                        "error": err_detail,
                        "changed_files": list(pr_ev.files),
                    },
                )

        # Stage A: BoN-MAV diff verification
        if self.enable_bon_mav:
            try:
                resolved_diff = self._obtain_pr_diff(pr_ev, diff_text)
            except Exception as exc:
                err_detail = f"{type(exc).__name__}: {exc}"
                stages["bon_mav"] = MergeVerifyStageResult(
                    stage="bon_mav",
                    passed=False,
                    outcome="ERROR",
                    reason="bon_mav_diff_unavailable",
                    detail=err_detail,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="bon_mav",
                    reason=err_detail,
                    escalation_reason="bon_mav_diff_unavailable",
                    stages=stages,
                    conflict_resolution=conflict_resolution,
                    repair_packet={
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "stage": "bon_mav",
                        "pr_number": pr_ev.pr_number,
                        "error": err_detail,
                        "changed_files": list(pr_ev.files),
                    },
                )

            try:
                verifier = self.bon_mav_verifier
                if verifier is None:
                    from fractalpus.bon_mav.verifier import verify_diff as verifier
                try:
                    raw_report = verifier(resolved_diff, use_jev=self.bon_mav_use_jev)
                except TypeError:
                    raw_report = verifier(resolved_diff)
            except Exception as exc:
                err_detail = f"{type(exc).__name__}: {exc}"
                stages["bon_mav"] = MergeVerifyStageResult(
                    stage="bon_mav",
                    passed=False,
                    outcome="ERROR",
                    reason="bon_mav_error",
                    detail=err_detail,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="bon_mav",
                    reason=err_detail,
                    escalation_reason="bon_mav_error",
                    stages=stages,
                    conflict_resolution=conflict_resolution,
                    repair_packet={
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "stage": "bon_mav",
                        "pr_number": pr_ev.pr_number,
                        "error": err_detail,
                        "changed_files": list(pr_ev.files),
                    },
                )

            if isinstance(raw_report, bool):
                bon_mav_report = {
                    "approved": raw_report,
                    "outcome": "APPROVED" if raw_report else "REJECTED",
                    "vetoed_by": [],
                }
            else:
                bon_mav_report = _to_json_dict(raw_report)

            scorer_backend, jev_receipt_id, jev_fallback_telemetry = _annotate_bon_mav_jev_telemetry(
                bon_mav_report,
                pr_ev=pr_ev,
                diff_text=resolved_diff,
                resolution=self.bon_mav_jev_resolution,
            )

            outcome = str(bon_mav_report.get("outcome") or "").upper()
            vetoed_by = list(bon_mav_report.get("vetoed_by") or [])
            approved_flag = bool(bon_mav_report.get("approved", False))
            if outcome in {"VETOED", "REJECTED"} or not approved_flag or bool(vetoed_by):
                is_veto = outcome == "VETOED" or bool(vetoed_by)
                esc_reason = "bon_mav_vetoed" if is_veto else "bon_mav_rejected"
                quorum_reason = str(bon_mav_report.get("quorum_reason") or esc_reason)
                stages["bon_mav"] = MergeVerifyStageResult(
                    stage="bon_mav",
                    passed=False,
                    outcome=outcome or ("VETOED" if is_veto else "REJECTED"),
                    reason=esc_reason,
                    detail=quorum_reason,
                    payload=bon_mav_report,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="bon_mav",
                    reason=quorum_reason,
                    escalation_reason=esc_reason,
                    stages=stages,
                    bon_mav_report=bon_mav_report,
                    conflict_resolution=conflict_resolution,
                    scorer_backend=scorer_backend,
                    jev_receipt_id=jev_receipt_id,
                    jev_fallback_telemetry=jev_fallback_telemetry,
                    repair_packet={
                        "verdict": "VETOED" if is_veto else "REJECT_ROUTE_TO_REPAIR",
                        "stage": "bon_mav",
                        "pr_number": pr_ev.pr_number,
                        "outcome": outcome or ("VETOED" if is_veto else "REJECTED"),
                        "vetoed_by": vetoed_by,
                        "quorum_reason": quorum_reason,
                        "findings": self._extract_bon_mav_findings(bon_mav_report),
                        "changed_files": list(pr_ev.files),
                    },
                )

            stages["bon_mav"] = MergeVerifyStageResult(
                stage="bon_mav",
                passed=True,
                outcome=outcome or "APPROVED",
                reason="",
                detail=str(bon_mav_report.get("quorum_reason") or ""),
                payload=bon_mav_report,
            ).to_dict()

        # Stage B: Phase-4 semantic AST merge gate (evaluated in isolated PR worktree when provided)
        if self.enable_phase4_gate:
            ci_sha = pr_ev.head_sha if (pr_ev.ci_green and pr_ev.head_sha) else None
            has_py = any(f.endswith(".py") for f in pr_ev.files)
            eff_invariants = self.phase4_include_always_on_invariants and has_py and not bool(ci_sha)
            try:
                if self.phase4_gate_fn is not None:
                    try:
                        p4_res = self.phase4_gate_fn(eval_root, list(pr_ev.files))
                    except TypeError:
                        try:
                            p4_res = self.phase4_gate_fn(
                                eval_root,
                                list(pr_ev.files),
                                run_lint_type=self.phase4_run_lint_type,
                                run_cone_tests=self.phase4_run_cone_tests,
                                include_always_on_invariants=eff_invariants,
                            )
                        except TypeError:
                            try:
                                p4_res = self.phase4_gate_fn(
                                    pr_number=pr_ev.pr_number,
                                    head_ref=pr_ev.head_ref,
                                    files=list(pr_ev.files),
                                    repo_dir=eval_root,
                                )
                            except TypeError:
                                p4_res = self.phase4_gate_fn(pr_ev)
                else:
                    from fractalpus.autopilot.phase4_cells.gate_runner import (
                        run_phase4_semantic_gate,
                    )

                    p4_res = run_phase4_semantic_gate(
                        eval_root,
                        list(pr_ev.files),
                        run_lint_type=self.phase4_run_lint_type,
                        run_cone_tests=self.phase4_run_cone_tests,
                        include_always_on_invariants=eff_invariants,
                        ci_verified_head_sha=ci_sha,
                        head_sha=pr_ev.head_sha or None,
                        allow_gpu_in_eval_worktrees=load_allow_gpu_in_eval_worktrees(self.repo_dir),
                    )
            except Exception as exc:
                err_detail = f"{type(exc).__name__}: {exc}"
                stages["phase4_semantic_gate"] = MergeVerifyStageResult(
                    stage="phase4_semantic_gate",
                    passed=False,
                    outcome="ERROR",
                    reason="semantic_gate_error",
                    detail=err_detail,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="phase4_semantic_gate",
                    reason=err_detail,
                    escalation_reason="semantic_gate_error",
                    stages=stages,
                    bon_mav_report=bon_mav_report,
                    conflict_resolution=conflict_resolution,
                    repair_packet={
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "stage": "phase4_semantic_gate",
                        "error": err_detail,
                        "changed_files": list(pr_ev.files),
                    },
                )

            p4_ok, p4_reason = _evaluate_semantic_gate_verdict(p4_res)
            if isinstance(p4_res, bool):
                phase4_result = {"passed": p4_res, "verdict": "PASS" if p4_res else "REJECT_ROUTE_TO_REPAIR"}
            else:
                phase4_result = _to_json_dict(p4_res)

            if not p4_ok:
                raw_rp = phase4_result.get("repair_packet")
                repair_packet = (
                    dict(raw_rp)
                    if isinstance(raw_rp, dict)
                    else {
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "stage": "phase4_semantic_gate",
                        "pr_number": pr_ev.pr_number,
                        "reason": p4_reason or "semantic_gate_rejected",
                        "changed_files": list(pr_ev.files),
                    }
                )
                stages["phase4_semantic_gate"] = MergeVerifyStageResult(
                    stage="phase4_semantic_gate",
                    passed=False,
                    outcome=str(phase4_result.get("verdict") or "REJECT_ROUTE_TO_REPAIR"),
                    reason="semantic_gate_rejected",
                    detail=p4_reason,
                    payload=phase4_result,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="phase4_semantic_gate",
                    reason=p4_reason or "semantic_gate_rejected",
                    escalation_reason="semantic_gate_rejected",
                    stages=stages,
                    bon_mav_report=bon_mav_report,
                    phase4_result=phase4_result,
                    conflict_resolution=conflict_resolution,
                    repair_packet=repair_packet,
                )

            stages["phase4_semantic_gate"] = MergeVerifyStageResult(
                stage="phase4_semantic_gate",
                passed=True,
                outcome=str(phase4_result.get("verdict") or "PASS"),
                reason="",
                detail=p4_reason,
                payload=phase4_result,
            ).to_dict()

        # Stage C: optional visual PR gate hook
        if self.visual_gate_hook is not None:
            try:
                try:
                    v_res = self.visual_gate_hook(pr_ev, self.repo_dir)
                except TypeError:
                    v_res = self.visual_gate_hook(pr_ev)
            except Exception as exc:
                err_detail = f"{type(exc).__name__}: {exc}"
                stages["visual_pr_gate"] = MergeVerifyStageResult(
                    stage="visual_pr_gate",
                    passed=False,
                    outcome="ERROR",
                    reason="visual_gate_error",
                    detail=err_detail,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="visual_pr_gate",
                    reason=err_detail,
                    escalation_reason="visual_gate_error",
                    stages=stages,
                    bon_mav_report=bon_mav_report,
                    phase4_result=phase4_result,
                    conflict_resolution=conflict_resolution,
                    repair_packet={
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "stage": "visual_pr_gate",
                        "pr_number": pr_ev.pr_number,
                        "error": err_detail,
                        "changed_files": list(pr_ev.files),
                    },
                )

            v_ok, v_reason, v_receipt = _interpret_visual_gate_verdict(v_res)
            visual_receipt = v_receipt
            if not v_ok:
                raw_rp = v_receipt.get("repair_packet")
                repair_packet = (
                    dict(raw_rp)
                    if isinstance(raw_rp, dict)
                    else {
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "stage": "visual_pr_gate",
                        "pr_number": pr_ev.pr_number,
                        "reason": v_reason or "visual_gate_rejected",
                        "changed_files": list(pr_ev.files),
                    }
                )
                stages["visual_pr_gate"] = MergeVerifyStageResult(
                    stage="visual_pr_gate",
                    passed=False,
                    outcome=str(v_receipt.get("verdict") or "REJECTED"),
                    reason="visual_gate_rejected",
                    detail=v_reason,
                    payload=v_receipt,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="visual_pr_gate",
                    reason=v_reason or "visual_gate_rejected",
                    escalation_reason="visual_gate_rejected",
                    stages=stages,
                    bon_mav_report=bon_mav_report,
                    phase4_result=phase4_result,
                    visual_receipt=visual_receipt,
                    conflict_resolution=conflict_resolution,
                    repair_packet=repair_packet,
                )

            stages["visual_pr_gate"] = MergeVerifyStageResult(
                stage="visual_pr_gate",
                passed=True,
                outcome=str(v_receipt.get("verdict") or "PASS"),
                reason="",
                detail=v_reason,
                payload=v_receipt,
            ).to_dict()

        return MergeVerifyResult(
            approved=True,
            blocked_stage=None,
            reason="approved",
            escalation_reason="",
            stages=stages,
            bon_mav_report=bon_mav_report,
            phase4_result=phase4_result,
            visual_receipt=visual_receipt,
            conflict_resolution=conflict_resolution,
            repair_packet=None,
            scorer_backend=scorer_backend,
            jev_receipt_id=jev_receipt_id,
            jev_fallback_telemetry=jev_fallback_telemetry,
        )


@dataclass
class MergeCycleResult:
    """Structured receipt for a single MergeTrainDaemonV2 polling cycle."""

    timestamp: str
    duration_ms: float
    dry_run: bool
    scanned_count: int
    status: str = "completed"
    yielded_to_cos: dict[str, Any] | None = None
    merged_prs: list[int] = field(default_factory=list)
    planned_prs: list[int] = field(default_factory=list)
    skipped_prs: list[dict[str, Any]] = field(default_factory=list)
    escalations: list[dict[str, Any]] = field(default_factory=list)
    worktrees_removed: list[str] = field(default_factory=list)
    issues_closed: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    high_risk_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def triage_pr_with_hosted_jev(
    pr: Mapping[str, Any],
    *,
    enabled: bool = DEFAULT_HOSTED_JEV_TRIAGE_ENABLED,
    ops_dir: Path | str | None = None,
    transport: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run hosted System-1 triage for a PR and return a verifiable receipt dict."""
    pr_number = int(pr.get("number") or pr.get("pr_number") or 0)
    title = str(pr.get("title") or "").strip()
    head_sha = str(pr.get("headRefOid") or pr.get("head_sha") or "").strip()
    head_ref = str(pr.get("headRefName") or pr.get("head_ref") or "").strip()
    task_parts = [f"PR #{pr_number}" if pr_number else "PR"]
    if title:
        task_parts.append(title)
    if head_ref:
        task_parts.append(f"branch={head_ref}")
    if head_sha:
        task_parts.append(f"sha={head_sha[:12]}")
    task_text = " | ".join(task_parts)

    receipt: HostedJevTriageReceipt = triage_with_hosted_jev(
        task_text,
        enabled=enabled,
        ops_dir=ops_dir,
        caller_scope="autopilot.merge_train_v2",
        transport=transport,
    )
    return {
        "pr_number": pr_number,
        "model_slug": getattr(receipt, "model_slug", HOSTED_JEV_MODEL_ID),
        "endpoint_url": getattr(receipt, "endpoint_url", HOSTED_JEV_ENDPOINT),
        "hosted_api": True,
        "local_only": False,
        "fail_closed": bool(receipt.fail_closed),
        "status": str(receipt.status),
        "fail_closed_reason": receipt.fail_closed_reason,
        "cost_provenance": str(receipt.cost_provenance),
        "receipt": receipt,
    }


class MergeTrainDaemonV2:
    """Deterministic background merge-train daemon targeting <5s per cycle."""

    def __init__(
        self,
        repo_dir: Path | str | None = None,
        *,
        dry_run: bool = False,
        interval_seconds: float = 5.0,
        audit_log_path: Path | None = None,
        escalations_log_path: Path | None = None,
        sha_cache_path: Path | None = None,
        reconcile_state_path: Path | None = None,
        runner: CommandRunner | None = None,
        pipeline: MergeVerifyPipeline | None = None,
        enable_bon_mav: bool = False,
        bon_mav_use_jev: bool | None = None,
        enable_hosted_jev_triage: bool = DEFAULT_HOSTED_JEV_TRIAGE_ENABLED,
        enable_phase4_gate: bool = True,
        phase4_run_lint_type: bool = False,
        phase4_run_cone_tests: bool = False,
        phase4_include_always_on_invariants: bool = False,
        enable_conflict_auto_merge: bool = False,
        conflict_driver: str = "auto",
        visual_gate_hook: Callable[..., Any] | None = None,
        diff_provider: Callable[[PREligibilityResult], str] | None = None,
        phase4_gate_fn: Callable[..., Any] | None = None,
        conflict_resolver_fn: Callable[..., Any] | None = None,
        emit_comms: bool = True,
        comms_emitter: Callable[..., Any] | None = None,
        force_merge_train: bool = False,
        shifts_dir: Path | str | None = None,
        enforce_origin_gate: bool | None = None,
    ) -> None:
        self.repo_dir = Path(repo_dir).resolve() if repo_dir is not None else Path.cwd().resolve()
        self.dry_run = dry_run
        self.interval_seconds = float(interval_seconds)
        self.force_merge_train = bool(force_merge_train)
        self.enforce_origin_gate: bool | None = (
            bool(enforce_origin_gate)
            if enforce_origin_gate is not None
            else (True if runner is None else None)
        )
        self.enable_hosted_jev_triage = bool(enable_hosted_jev_triage)
        if shifts_dir is not None:
            self.shifts_dir: Path | None = Path(shifts_dir).expanduser()
        else:
            try:
                from fractalpus.autopilot.heartbeat_supervisor import resolve_default_shifts_dir

                self.shifts_dir = Path(resolve_default_shifts_dir(self.repo_dir)).expanduser()
            except Exception:
                self.shifts_dir = self.repo_dir / ".ops" / "shifts"
        self.audit_log_path = audit_log_path or (self.repo_dir / ".ops" / "autopilot" / "merge_train_v2.jsonl")
        self.escalations_log_path = escalations_log_path or (
            self.repo_dir / ".ops" / "autopilot" / "escalations.jsonl"
        )
        self.sha_cache_path = sha_cache_path or (
            self.repo_dir / ".ops" / "autopilot" / "merge_train_sha_cache.json"
        )
        self.reconcile_state_path = reconcile_state_path or (
            self.repo_dir / ".ops" / "autopilot" / "merge_train_reconcile.json"
        )
        self.reconcile_store = ReconcileCheckpointStore(self.reconcile_state_path)
        self.runner: CommandRunner = runner or _default_runner
        self.emit_comms = emit_comms
        self.comms_emitter = comms_emitter
        self.enable_conflict_auto_merge = enable_conflict_auto_merge or (
            pipeline is not None and pipeline.enable_conflict_auto_merge
        )
        self._pipeline_active = bool(
            pipeline is not None
            or enable_bon_mav
            or diff_provider is not None
            or visual_gate_hook is not None
            or phase4_gate_fn is not None
            or enable_conflict_auto_merge
            or conflict_resolver_fn is not None
        )
        self.pipeline: MergeVerifyPipeline | None = (
            pipeline
            if pipeline is not None
            else (
                MergeVerifyPipeline(
                    self.repo_dir,
                    enable_bon_mav=enable_bon_mav,
                    bon_mav_use_jev=bon_mav_use_jev,
                    enable_phase4_gate=enable_phase4_gate,
                    phase4_run_lint_type=phase4_run_lint_type,
                    phase4_run_cone_tests=phase4_run_cone_tests,
                    phase4_include_always_on_invariants=phase4_include_always_on_invariants,
                    enable_conflict_auto_merge=enable_conflict_auto_merge,
                    conflict_driver=conflict_driver,
                    visual_gate_hook=visual_gate_hook,
                    diff_provider=diff_provider,
                    phase4_gate_fn=phase4_gate_fn,
                    conflict_resolver_fn=conflict_resolver_fn,
                    runner=self.runner,
                )
                if self._pipeline_active
                else None
            )
        )

    def _emit_comms_event(
        self,
        *,
        to: str,
        kind: str,
        message: str,
        payload: dict[str, Any],
    ) -> Any:
        """Fail-open Comms v2 envelope emission; dry_run avoids disk side effects."""
        if not self.emit_comms:
            return None
        if self.dry_run and self.comms_emitter is None:
            return None
        try:
            if self.comms_emitter is not None:
                try:
                    return self.comms_emitter(
                        to=to,
                        kind=kind,
                        message=message,
                        payload=payload,
                        ops_dir=self.repo_dir / ".ops",
                    )
                except TypeError:
                    return self.comms_emitter(
                        to=to,
                        kind=kind,
                        message=message,
                        payload=payload,
                    )
            from fractalpus.comms.router import send_comms_message

            return send_comms_message(
                to=to,
                kind=kind,
                message=message,
                payload=payload,
                ops_dir=self.repo_dir / ".ops",
            )
        except Exception:
            return None

    _PR_JSON_FIELDS = (
        "number,title,isDraft,mergeable,mergeStateStatus,"
        "statusCheckRollup,headRefName,headRefOid,files,createdAt,body,reviews,comments,"
        "author,authorAssociation,isCrossRepository,headRepository,headRepositoryOwner"
    )

    def _poll_open_prs(self) -> list[dict[str, Any]]:
        proc = self.runner(
            ["gh", "pr", "list", "--state", "open", "--json", self._PR_JSON_FIELDS],
            cwd=self.repo_dir,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"gh pr list failed ({proc.returncode}): {proc.stderr.strip()}")
        raw = proc.stdout.strip() or "[]"
        data = json.loads(raw)
        if not isinstance(data, list):
            raise RuntimeError("gh pr list returned non-list JSON")
        return data

    def _refresh_pr_for_merge(self, pr_number: int) -> dict[str, Any]:
        """Re-fetch live PR metadata immediately before dispatching ``gh pr merge``."""
        proc = self.runner(
            ["gh", "pr", "view", str(pr_number), "--json", self._PR_JSON_FIELDS],
            cwd=self.repo_dir,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"gh pr view #{pr_number} failed ({proc.returncode}): {proc.stderr.strip()}"
            )
        raw = (proc.stdout or "").strip()
        if not raw:
            raise RuntimeError(f"gh pr view #{pr_number} returned empty output")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"gh pr view #{pr_number} returned invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"gh pr view #{pr_number} returned non-object JSON")
        return data

    def _resolve_main_ref_and_sha(self) -> tuple[str, str]:
        if not (self.repo_dir / ".git").exists():
            return "origin/main", ""
        for ref in ("origin/main", "main", "HEAD"):
            try:
                proc = self.runner(
                    ["git", "rev-parse", "--verify", ref],
                    cwd=self.repo_dir,
                    timeout=15.0,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if proc.returncode == 0 and proc.stdout.strip():
                return ref, proc.stdout.strip()
        return "origin/main", ""

    def _ensure_pr_head_present(self, pr_ev: PREligibilityResult) -> bool:
        if not pr_ev.head_sha or not (self.repo_dir / ".git").exists():
            return False
        try:
            chk = self.runner(
                ["git", "cat-file", "-e", f"{pr_ev.head_sha}^{{commit}}"],
                cwd=self.repo_dir,
                timeout=15.0,
            )
            if chk.returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            return False
        for fetch_ref in (pr_ev.head_sha, f"pull/{pr_ev.pr_number}/head"):
            try:
                ft = self.runner(
                    ["git", "fetch", "--no-tags", "origin", fetch_ref],
                    cwd=self.repo_dir,
                    timeout=30.0,
                )
                if ft.returncode == 0:
                    chk2 = self.runner(
                        ["git", "cat-file", "-e", f"{pr_ev.head_sha}^{{commit}}"],
                        cwd=self.repo_dir,
                        timeout=15.0,
                    )
                    if chk2.returncode == 0:
                        return True
            except (OSError, subprocess.TimeoutExpired):
                continue
        return False

    def _verification_policy_fingerprint(self, pr_ev: PREligibilityResult) -> str:
        """Compute a fingerprint separating dry-run/live mode and active verification policy."""
        parts: dict[str, Any] = {
            "mode": "dry_run" if self.dry_run else "live",
            "ci_invariants_verified": bool(pr_ev.ci_invariants_verified),
            "has_pipeline": self.pipeline is not None,
        }
        if self.pipeline is not None:
            pipe = self.pipeline
            parts["pipeline_type"] = f"{type(pipe).__module__}.{type(pipe).__qualname__}"
            for attr in (
                "enable_bon_mav",
                "bon_mav_use_jev",
                "enable_phase4_gate",
                "phase4_run_lint_type",
                "phase4_run_cone_tests",
                "phase4_include_always_on_invariants",
                "enable_conflict_auto_merge",
                "conflict_driver",
            ):
                if hasattr(pipe, attr):
                    parts[attr] = getattr(pipe, attr)
            for fn_attr in (
                "visual_gate_hook",
                "diff_provider",
                "phase4_gate_fn",
                "conflict_resolver_fn",
            ):
                fn = getattr(pipe, fn_attr, None)
                if fn is not None:
                    parts[fn_attr] = (
                        f"{getattr(fn, '__module__', '')}."
                        f"{getattr(fn, '__qualname__', type(fn).__qualname__)}@{id(fn)}"
                    )
            if type(pipe) is not MergeVerifyPipeline:
                parts["pipeline_id"] = id(pipe)
        else:
            try:
                from fractalpus.autopilot.phase4_semantic_gate import verify_ast_merge  # type: ignore[import-not-found]

                parts["semantic_gate_fn"] = (
                    f"{getattr(verify_ast_merge, '__module__', '')}."
                    f"{getattr(verify_ast_merge, '__qualname__', type(verify_ast_merge).__qualname__)}"
                    f"@{id(verify_ast_merge)}"
                )
            except ImportError:
                parts["semantic_gate_fn"] = "unavailable"
        raw = json.dumps(parts, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def _probe_pr_merge_tree(self, base_ref: str, pr_ev: PREligibilityResult) -> tuple[bool, str, bool]:
        """Run <150ms indexless git merge-tree probe; returns ``(ok, reason, cacheable)``."""
        if not pr_ev.head_sha:
            return False, "missing_head_sha", False
        if not (self.repo_dir / ".git").exists():
            return True, "", False
        if not self._ensure_pr_head_present(pr_ev):
            return False, f"pr_head_commit_unavailable:{pr_ev.head_sha}", False
        try:
            from fractalpus.smartscripts.breakers import probe_indexless_merge_tree
        except ImportError:
            return True, "", False
        probe = probe_indexless_merge_tree(self.repo_dir, base_ref, pr_ev.head_sha)
        if probe.get("has_conflict"):
            return False, "indexless_merge_tree_conflict", True
        if not probe.get("ok") and probe.get("mode") == "write-tree":
            return False, f"indexless_merge_tree_failed:{str(probe.get('output') or '')[:200]}", False
        return True, "", False

    @staticmethod
    def _parse_worktree_porcelain(stdout: str) -> list[tuple[Path, bool]]:
        """Parse ``git worktree list --porcelain`` into ``(resolved_path, is_locked)`` tuples."""
        records: list[tuple[Path, bool]] = []
        cur_path: Path | None = None
        cur_locked = False
        for raw_line in (stdout or "").splitlines():
            line = raw_line.strip()
            if not line:
                if cur_path is not None:
                    records.append((cur_path, cur_locked))
                cur_path = None
                cur_locked = False
            elif line.startswith("worktree "):
                if cur_path is not None:
                    records.append((cur_path, cur_locked))
                cur_path = Path(line[len("worktree ") :].strip()).resolve()
                cur_locked = False
            elif cur_path is not None and (line == "locked" or line.startswith("locked ")):
                cur_locked = True
        if cur_path is not None:
            records.append((cur_path, cur_locked))
        return records

    def _remove_pr_eval_worktree(
        self,
        wt_dir: Path,
        *,
        max_attempts: int = 3,
        retry_delay_s: float = 0.25,
        timeout: float = WINDOWS_WORKTREE_REMOVE_TIMEOUT_S,
    ) -> bool:
        """Remove an ephemeral PR eval worktree with resilient Windows timeout & bounded backoff."""
        try:
            from fractalpus.autopilot.disk_worktree_watchdog import (
                _normalize_path,
                collect_active_shift_worktree_info,
            )

            active_paths, _ = collect_active_shift_worktree_info(
                self.repo_dir, shifts_dir=self.shifts_dir
            )
            if _normalize_path(wt_dir) in active_paths:
                return False
        except Exception:
            _normalize_path = lambda p: os.path.normcase(os.path.realpath(str(p)))  # noqa: E731

        # Fail closed if we cannot inspect git worktree registration/lock metadata.
        try:
            list_proc = self.runner(
                ["git", "worktree", "list", "--porcelain"],
                cwd=self.repo_dir,
                timeout=15.0,
            )
        except (subprocess.TimeoutExpired, OSError):
            return False
        if list_proc.returncode != 0:
            return False

        norm_target = _normalize_path(wt_dir)
        is_registered = False
        is_locked = False
        for rec_path, rec_locked in self._parse_worktree_porcelain(list_proc.stdout or ""):
            if _normalize_path(rec_path) == norm_target:
                is_registered = True
                is_locked = rec_locked
                break
        if is_locked:
            return False

        attempts = max(1, int(max_attempts))
        eff_timeout = max(15.0, float(timeout))
        removed = False
        for attempt in range(1, attempts + 1):
            try:
                rm_proc = self.runner(
                    ["git", "worktree", "remove", "--force", str(wt_dir)],
                    cwd=self.repo_dir,
                    timeout=eff_timeout,
                )
                if rm_proc.returncode == 0:
                    removed = True
                    break
            except (subprocess.TimeoutExpired, OSError):
                pass
            if attempt < attempts and retry_delay_s > 0:
                time.sleep(min(2.0, retry_delay_s * (2 ** (attempt - 1))))

        # Never fall back to shutil.rmtree on a git-registered worktree.
        if not is_registered and not is_locked and wt_dir.exists():
            shutil.rmtree(wt_dir, ignore_errors=True)
            if not wt_dir.exists():
                removed = True

        if not removed and not is_registered and not wt_dir.exists():
            try:
                self.runner(["git", "worktree", "prune"], cwd=self.repo_dir, timeout=eff_timeout)
            except (subprocess.TimeoutExpired, OSError):
                pass
        return removed

    def _reap_stale_pr_eval_worktrees(
        self,
        *,
        open_pr_numbers: set[int] | None = None,
        max_age_seconds: float = 1800.0,
    ) -> list[str]:
        """Reap leaked detached worktrees under ``.ops/autopilot/pr_eval_worktrees/``."""
        if self.dry_run or not (self.repo_dir / ".git").exists():
            return []
        wt_parent = (self.repo_dir / ".ops" / "autopilot" / "pr_eval_worktrees").resolve()
        if not wt_parent.exists():
            return []

        candidates: dict[Path, tuple[bool, bool]] = {}
        list_proc = self.runner(["git", "worktree", "list", "--porcelain"], cwd=self.repo_dir, timeout=15.0)
        if list_proc.returncode == 0:
            for wt_path, is_locked in self._parse_worktree_porcelain(list_proc.stdout or ""):
                try:
                    wt_path.relative_to(wt_parent)
                except ValueError:
                    continue
                if wt_path != wt_parent:
                    candidates[wt_path] = (True, is_locked)

        for child in wt_parent.iterdir():
            resolved_child = child.resolve()
            if resolved_child.is_dir():
                candidates.setdefault(resolved_child, (False, False))

        if not candidates:
            return []

        now = time.time()
        reaped: list[str] = []
        pruned_needed = False
        for wt_path, (is_registered, is_locked) in candidates.items():
            if is_locked:
                continue
            match = re.match(r"^pr-(\d+)-", wt_path.name)
            pr_num = int(match.group(1)) if match else None
            is_closed_pr = (
                pr_num is not None
                and open_pr_numbers is not None
                and pr_num not in open_pr_numbers
            )
            if not wt_path.exists():
                is_stale = is_registered
            else:
                try:
                    age_s = max(0.0, now - wt_path.stat().st_mtime)
                except OSError:
                    age_s = max_age_seconds
                is_stale = is_closed_pr or age_s >= max_age_seconds
            if not is_stale:
                continue
            if not wt_path.exists():
                pruned_needed = True
                reaped.append(str(wt_path))
                continue
            if self._remove_pr_eval_worktree(wt_path):
                pruned_needed = True
                reaped.append(str(wt_path))

        if pruned_needed:
            self.runner(["git", "worktree", "prune"], cwd=self.repo_dir, timeout=15.0)
        return reaped

    def _evaluate_pr_in_isolated_worktree(
        self,
        pr_ev: PREligibilityResult,
        *,
        eval_fn: Callable[[Path], Any],
    ) -> Any:
        """Evaluate PR verification against an ephemeral detached worktree at ``headRefOid``."""
        if not pr_ev.head_sha:
            raise ValueError("missing_head_sha")
        if not (self.repo_dir / ".git").exists():
            return eval_fn(self.repo_dir)
        wt_parent = self.repo_dir / ".ops" / "autopilot" / "pr_eval_worktrees"
        wt_parent.mkdir(parents=True, exist_ok=True)
        wt_dir = Path(tempfile.mkdtemp(prefix=f"pr-{pr_ev.pr_number}-", dir=str(wt_parent)))
        try:
            shutil.rmtree(wt_dir, ignore_errors=True)
            add_proc = self.runner(
                ["git", "worktree", "add", "--detach", str(wt_dir), pr_ev.head_sha],
                cwd=self.repo_dir,
                timeout=30.0,
            )
            if add_proc.returncode != 0:
                raise RuntimeError(
                    f"pr_eval_worktree_checkout_failed:{add_proc.stderr.strip()[:200]}"
                )
            return eval_fn(wt_dir)
        finally:
            self._remove_pr_eval_worktree(wt_dir)

    def _cleanup_worktrees_for_branch(
        self,
        branch_name: str,
        *,
        max_attempts: int = 3,
        retry_delay_s: float = 0.25,
        timeout: float = WINDOWS_WORKTREE_REMOVE_TIMEOUT_S,
    ) -> list[str]:
        if not branch_name:
            return []
        proc = self.runner(["git", "worktree", "list", "--porcelain"], cwd=self.repo_dir)
        if proc.returncode != 0:
            return []
        try:
            from fractalpus.autopilot.disk_worktree_watchdog import (
                _normalize_path,
                collect_active_shift_worktree_info,
            )

            active_paths, active_branches = collect_active_shift_worktree_info(
                self.repo_dir, shifts_dir=self.shifts_dir
            )
        except Exception:
            # Fail closed: never remove worktrees when active shift ownership cannot be verified.
            return []

        norm_branch = branch_name.strip()
        if norm_branch.startswith("refs/heads/"):
            norm_branch = norm_branch[len("refs/heads/") :]
        norm_active_branches = {
            b[len("refs/heads/") :] if b.startswith("refs/heads/") else b
            for b in active_branches
        }
        if norm_branch in norm_active_branches:
            return []

        # Identify locked worktrees from porcelain output so we never touch locked shift worktrees.
        locked_paths: set[str] = {
            _normalize_path(rec_path)
            for rec_path, rec_locked in self._parse_worktree_porcelain(proc.stdout or "")
            if rec_locked
        }

        removed: list[str] = []
        attempts = max(1, int(max_attempts))
        eff_timeout = max(15.0, float(timeout))
        for wt_path in match_worktree_for_branch(proc.stdout, branch_name, repo_root=self.repo_dir):
            norm_wt = _normalize_path(wt_path)
            if norm_wt in active_paths or norm_wt in locked_paths:
                continue
            if wt_path.exists():
                status_proc = self.runner(["git", "status", "--porcelain"], cwd=wt_path)
                if status_proc.returncode != 0 or (status_proc.stdout or "").strip():
                    continue
            for attempt in range(1, attempts + 1):
                try:
                    rm_proc = self.runner(
                        ["git", "worktree", "remove", str(wt_path)],
                        cwd=self.repo_dir,
                        timeout=eff_timeout,
                    )
                except TypeError:
                    rm_proc = self.runner(
                        ["git", "worktree", "remove", str(wt_path)],
                        cwd=self.repo_dir,
                    )
                except (subprocess.TimeoutExpired, OSError):
                    rm_proc = subprocess.CompletedProcess(args=[], returncode=124, stdout="", stderr="timeout")
                if rm_proc.returncode == 0:
                    removed.append(str(wt_path))
                    break
                if attempt < attempts and retry_delay_s > 0:
                    time.sleep(min(2.0, retry_delay_s * (2 ** (attempt - 1))))
        return removed

    def _ensure_linked_issues_closed(self, body: str) -> list[int]:
        closed: list[int] = []
        for issue_num in extract_linked_issues(body):
            view_proc = self.runner(
                ["gh", "issue", "view", str(issue_num), "--json", "state"],
                cwd=self.repo_dir,
            )
            if view_proc.returncode != 0:
                continue
            try:
                state = str(json.loads(view_proc.stdout or "{}").get("state") or "").upper()
            except Exception:
                continue
            if state == "OPEN":
                close_proc = self.runner(
                    ["gh", "issue", "close", str(issue_num)],
                    cwd=self.repo_dir,
                )
                if close_proc.returncode == 0:
                    closed.append(issue_num)
        return closed

    def run_once(self) -> MergeCycleResult:
        started = time.perf_counter()
        ts = _utc_now_iso()
        result = MergeCycleResult(
            timestamp=ts,
            duration_ms=0.0,
            dry_run=self.dry_run,
            scanned_count=0,
        )

        if not self.force_merge_train:
            active_cos = detect_active_cos_agent(self.repo_dir, shifts_dir=self.shifts_dir)
            if active_cos is not None:
                cos_live, liveness_reason, liveness_details = evaluate_cos_liveness(
                    self.repo_dir,
                    active_cos,
                )
                if cos_live:
                    result.status = "yielded_to_cos"
                    result.yielded_to_cos = {**active_cos, "liveness": liveness_details}
                    result.duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
                    _append_jsonl(self.audit_log_path, {"event": "merge_train_cycle", **result.to_dict()})
                    return result
                result.escalations.append(
                    {
                        "type": "cos_stale_takeover",
                        "reason": liveness_reason,
                        "cos_conversation_id": active_cos.get("conversation_id", ""),
                        "role_key": active_cos.get("role_key", ""),
                        "liveness": liveness_details,
                    }
                )

        try:
            open_prs = self._poll_open_prs()
        except Exception as exc:
            result.errors.append(str(exc))
            result.duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
            _append_jsonl(self.audit_log_path, {"event": "merge_train_cycle", **result.to_dict()})
            return result

        result.scanned_count = len(open_prs)
        if not self.dry_run:
            open_pr_numbers = {
                int(pr["number"]) for pr in open_prs if pr.get("number") is not None
            }
            self._reap_stale_pr_eval_worktrees(open_pr_numbers=open_pr_numbers)
        forbidden_patterns = _load_repo_forbidden_patterns(self.repo_dir)

        eligible: list[PREligibilityResult] = []
        pre_verified_prs: set[int] = set()
        for pr in open_prs:
            ev = evaluate_pr_eligibility(
                pr,
                forbidden_patterns=forbidden_patterns,
                repo_dir=self.repo_dir,
                enforce_origin_gate=self.enforce_origin_gate,
            )
            if ev.eligible:
                eligible.append(ev)
                continue
            if (
                ev.reason == "merge_conflict"
                and self.enable_conflict_auto_merge
                and self.pipeline is not None
            ):
                verdict = self.pipeline.verify(ev, is_conflicting=True)
                if verdict.approved:
                    pre_verified_prs.add(ev.pr_number)
                    eligible.append(ev)
                    continue
                result.skipped_prs.append(
                    {
                        "pr_number": ev.pr_number,
                        "head_ref": ev.head_ref,
                        "reason": (
                            f"{verdict.escalation_reason}:{verdict.reason}"
                            if verdict.reason
                            else verdict.escalation_reason
                        ),
                        "blocked_stage": verdict.blocked_stage,
                    }
                )
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": ev.pr_number,
                    "head_ref": ev.head_ref,
                    "reason": verdict.escalation_reason,
                    "blocked_stage": verdict.blocked_stage,
                    "detail": verdict.reason,
                    "repair_packet": verdict.repair_packet,
                    "bon_mav_report": verdict.bon_mav_report,
                    "visual_receipt": verdict.visual_receipt,
                    "conflict_resolution": verdict.conflict_resolution,
                    "dry_run": self.dry_run,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)
                self._emit_comms_event(
                    to="#blocker",
                    kind="BLOCKED",
                    message=(
                        f"PR #{ev.pr_number} blocked at {verdict.blocked_stage}: "
                        f"{verdict.escalation_reason}"
                    ),
                    payload={
                        "pr_number": ev.pr_number,
                        "head_ref": ev.head_ref,
                        "blocked_stage": verdict.blocked_stage,
                        "reason": verdict.escalation_reason,
                        "detail": verdict.reason,
                        "repair_packet": verdict.repair_packet,
                    },
                )
                continue
            result.skipped_prs.append(
                {
                    "pr_number": ev.pr_number,
                    "head_ref": ev.head_ref,
                    "reason": ev.reason,
                    "violations": list(ev.violations),
                }
            )
            if ev.escalate:
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": ev.pr_number,
                    "head_ref": ev.head_ref,
                    "reason": ev.reason,
                    "violations": list(ev.violations),
                    "dry_run": self.dry_run,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)

        selected, deferred = order_disjoint_prs(eligible)
        if selected:
            from fractalpus.merge_train_cells.risk_and_tests import assess_risk

            # Record exposure for the selected batch using the CLI's repository
            # policy. Review enforcement remains opt-in on the merge train.
            _, result.high_risk_files = assess_risk(
                [path for pr_ev in selected for path in pr_ev.files],
                repo_root=self.repo_dir,
            )
        for pr_ev, overlap in deferred:
            result.skipped_prs.append(
                {
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "reason": "disjoint_overlap_deferred",
                    "overlapping_files": overlap,
                }
            )

        base_ref, main_sha = self._resolve_main_ref_and_sha()
        sha_cache = _load_sha_verdict_cache(self.sha_cache_path)
        sha_cache_dirty = False

        for pr_ev in selected:
            # Always run local peer-review receipt/lock gate BEFORE SHA cache lookup
            # so a newly-arrived FAIL/pending review cannot be bypassed by a cached PASS.
            pr_allowed, pr_outcome, pr_reason, pr_payload = evaluate_peer_review_gate(pr_ev, self.repo_dir)
            if not pr_allowed:
                result.skipped_prs.append(
                    {
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "reason": pr_reason,
                        "blocked_stage": "peer_review_gate",
                        "outcome": pr_outcome,
                    }
                )
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "reason": pr_reason,
                    "blocked_stage": "peer_review_gate",
                    "outcome": pr_outcome,
                    "detail": pr_reason,
                    "peer_review": pr_payload,
                    "dry_run": self.dry_run,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)
                self._emit_comms_event(
                    to="#blocker",
                    kind="BLOCKED",
                    message=f"PR #{pr_ev.pr_number} blocked at peer_review_gate: {pr_reason}",
                    payload={
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "blocked_stage": "peer_review_gate",
                        "reason": pr_reason,
                        "outcome": pr_outcome,
                    },
                )
                continue

            policy_fp = self._verification_policy_fingerprint(pr_ev)
            cache_key = (
                _sha_cache_key(pr_ev.pr_number, pr_ev.head_sha, main_sha, policy_fp)
                if pr_ev.head_sha
                else ""
            )
            cached_entry = sha_cache.get(cache_key) if cache_key else None
            if (
                isinstance(cached_entry, dict)
                and cached_entry.get("verdict") == "REJECT"
                and not _is_transient_operational_failure(str(cached_entry.get("reason") or ""))
            ):
                result.skipped_prs.append(
                    {
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "reason": f"cached_reject:{cached_entry.get('reason', 'semantic_gate_rejected')}",
                        "cache_hit": True,
                    }
                )
                continue

            cached_pass = (
                isinstance(cached_entry, dict)
                and cached_entry.get("verdict") == "PASS"
                and (self.dry_run or cached_entry.get("mode") == "live")
            )

            if pr_ev.pr_number not in pre_verified_prs and not cached_pass:
                probe_ok, probe_reason, probe_cacheable = self._probe_pr_merge_tree(base_ref, pr_ev)
                if not probe_ok:
                    if cache_key and probe_cacheable:
                        sha_cache[cache_key] = {
                            "verdict": "REJECT",
                            "reason": probe_reason,
                            "mode": "dry_run" if self.dry_run else "live",
                            "policy_fp": policy_fp,
                            "ts": ts,
                        }
                        sha_cache_dirty = True
                    result.skipped_prs.append(
                        {
                            "pr_number": pr_ev.pr_number,
                            "head_ref": pr_ev.head_ref,
                            "reason": probe_reason,
                        }
                    )
                    alert = {
                        "event": "merge_train_escalation",
                        "timestamp": ts,
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "reason": probe_reason,
                        "dry_run": self.dry_run,
                    }
                    result.escalations.append(alert)
                    _append_jsonl(self.escalations_log_path, alert)
                    continue

                if self.pipeline is not None:
                    try:
                        verdict = self._evaluate_pr_in_isolated_worktree(
                            pr_ev,
                            eval_fn=lambda eval_root: self.pipeline.verify(pr_ev, eval_repo_dir=eval_root),  # type: ignore[union-attr]
                        )
                    except Exception as exc:
                        # Operational/checkout exceptions are transient — never poison the SHA cache.
                        err_reason = f"{type(exc).__name__}: {exc}"
                        result.skipped_prs.append(
                            {
                                "pr_number": pr_ev.pr_number,
                                "head_ref": pr_ev.head_ref,
                                "reason": err_reason,
                            }
                        )
                        continue
                    if not verdict.approved:
                        rej_reason = verdict.reason or verdict.escalation_reason
                        if cache_key and not _is_transient_operational_failure(rej_reason):
                            sha_cache[cache_key] = {
                                "verdict": "REJECT",
                                "reason": rej_reason,
                                "mode": "dry_run" if self.dry_run else "live",
                                "policy_fp": policy_fp,
                                "ts": ts,
                            }
                            sha_cache_dirty = True
                        result.skipped_prs.append(
                            {
                                "pr_number": pr_ev.pr_number,
                                "head_ref": pr_ev.head_ref,
                                "reason": (
                                    f"{verdict.escalation_reason}:{verdict.reason}"
                                    if verdict.reason
                                    else verdict.escalation_reason
                                ),
                                "blocked_stage": verdict.blocked_stage,
                            }
                        )
                        alert = {
                            "event": "merge_train_escalation",
                            "timestamp": ts,
                            "pr_number": pr_ev.pr_number,
                            "head_ref": pr_ev.head_ref,
                            "reason": verdict.escalation_reason,
                            "blocked_stage": verdict.blocked_stage,
                            "detail": verdict.reason,
                            "repair_packet": verdict.repair_packet,
                            "bon_mav_report": verdict.bon_mav_report,
                            "visual_receipt": verdict.visual_receipt,
                            "dry_run": self.dry_run,
                        }
                        result.escalations.append(alert)
                        _append_jsonl(self.escalations_log_path, alert)
                        self._emit_comms_event(
                            to="#blocker",
                            kind="BLOCKED",
                            message=(
                                f"PR #{pr_ev.pr_number} blocked at {verdict.blocked_stage}: "
                                f"{verdict.escalation_reason}"
                            ),
                            payload={
                                "pr_number": pr_ev.pr_number,
                                "head_ref": pr_ev.head_ref,
                                "blocked_stage": verdict.blocked_stage,
                                "reason": verdict.escalation_reason,
                                "detail": verdict.reason,
                                "repair_packet": verdict.repair_packet,
                            },
                        )
                        continue
                    if cache_key:
                        sha_cache[cache_key] = {
                            "verdict": "PASS",
                            "reason": "approved",
                            "mode": "dry_run" if self.dry_run else "live",
                            "policy_fp": policy_fp,
                            "ts": ts,
                        }
                        sha_cache_dirty = True
                else:
                    ci_sha = pr_ev.head_sha if (pr_ev.ci_invariants_verified and pr_ev.head_sha) else None
                    allow_gpu_eval = load_allow_gpu_in_eval_worktrees(self.repo_dir)
                    transient_exc = False
                    try:
                        gate_ok, gate_reason = self._evaluate_pr_in_isolated_worktree(
                            pr_ev,
                            eval_fn=lambda eval_root: _run_optional_semantic_gate(
                                pr_ev,
                                eval_root,
                                ci_verified_head_sha=ci_sha,
                                allow_gpu_in_eval_worktrees=allow_gpu_eval,
                            ),
                        )
                    except Exception as exc:
                        gate_ok, gate_reason = False, f"{type(exc).__name__}: {exc}"
                        transient_exc = True
                    if not gate_ok:
                        if (
                            cache_key
                            and not transient_exc
                            and not _is_transient_operational_failure(gate_reason)
                        ):
                            sha_cache[cache_key] = {
                                "verdict": "REJECT",
                                "reason": gate_reason or "semantic_gate_rejected",
                                "mode": "dry_run" if self.dry_run else "live",
                                "policy_fp": policy_fp,
                                "ts": ts,
                            }
                            sha_cache_dirty = True
                        result.skipped_prs.append(
                            {
                                "pr_number": pr_ev.pr_number,
                                "head_ref": pr_ev.head_ref,
                                "reason": (
                                    f"semantic_gate_rejected:{gate_reason}"
                                    if gate_reason
                                    else "semantic_gate_rejected"
                                ),
                            }
                        )
                        alert = {
                            "event": "merge_train_escalation",
                            "timestamp": ts,
                            "pr_number": pr_ev.pr_number,
                            "head_ref": pr_ev.head_ref,
                            "reason": "semantic_gate_rejected",
                            "detail": gate_reason,
                            "dry_run": self.dry_run,
                        }
                        result.escalations.append(alert)
                        _append_jsonl(self.escalations_log_path, alert)
                        self._emit_comms_event(
                            to="#blocker",
                            kind="BLOCKED",
                            message=f"PR #{pr_ev.pr_number} blocked at phase4_semantic_gate: semantic_gate_rejected",
                            payload={
                                "pr_number": pr_ev.pr_number,
                                "head_ref": pr_ev.head_ref,
                                "blocked_stage": "phase4_semantic_gate",
                                "reason": "semantic_gate_rejected",
                                "detail": gate_reason,
                            },
                        )
                        continue
                    if cache_key:
                        sha_cache[cache_key] = {
                            "verdict": "PASS",
                            "reason": "approved",
                            "mode": "dry_run" if self.dry_run else "live",
                            "policy_fp": policy_fp,
                            "ts": ts,
                        }
                        sha_cache_dirty = True

            if self.dry_run:
                result.planned_prs.append(pr_ev.pr_number)
                continue

            try:
                fresh_pr = self._refresh_pr_for_merge(pr_ev.pr_number)
            except Exception as exc:
                err_msg = f"pre-merge refresh for PR #{pr_ev.pr_number} failed: {exc}"
                result.errors.append(err_msg)
                result.skipped_prs.append(
                    {
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "reason": "pre_merge_refresh_failed",
                    }
                )
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "reason": "pre_merge_refresh_failed",
                    "detail": err_msg,
                    "dry_run": False,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)
                continue

            fresh_ev = evaluate_pr_eligibility(
                fresh_pr,
                forbidden_patterns=forbidden_patterns,
                repo_dir=self.repo_dir,
                enforce_origin_gate=self.enforce_origin_gate,
            )
            if not fresh_ev.eligible:
                skip_reason = f"pre_merge_recheck_failed:{fresh_ev.reason}"
                result.skipped_prs.append(
                    {
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "reason": skip_reason,
                    }
                )
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "reason": skip_reason,
                    "detail": fresh_ev.reason,
                    "dry_run": False,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)
                continue

            if not fresh_ev.head_sha:
                result.skipped_prs.append(
                    {
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "reason": "missing_head_sha",
                    }
                )
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "reason": "missing_head_sha",
                    "detail": "pre-merge refresh returned empty head_sha",
                    "dry_run": False,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)
                continue

            if fresh_ev.head_sha != pr_ev.head_sha:
                result.skipped_prs.append(
                    {
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "reason": "head_changed_since_poll",
                    }
                )
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "reason": "head_changed_since_poll",
                    "detail": f"expected={pr_ev.head_sha} actual={fresh_ev.head_sha}",
                    "dry_run": False,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)
                continue

            verified_head_sha = fresh_ev.head_sha

            def _do_merge(cp: Any, _pr_ev: Any = pr_ev, _sha: str = verified_head_sha) -> tuple[bool, str, str]:
                merge_cmd = [
                    "gh",
                    "pr",
                    "merge",
                    str(_pr_ev.pr_number),
                    "--squash",
                    "--delete-branch",
                    "--match-head-commit",
                    _sha,
                ]
                merge_proc = self.runner(merge_cmd, cwd=self.repo_dir)
                if merge_proc.returncode != 0:
                    return (
                        False,
                        "",
                        f"gh pr merge #{_pr_ev.pr_number} failed: {merge_proc.stderr.strip()}",
                    )
                return True, _extract_merge_sha(merge_proc.stdout), ""

            def _do_cleanup(cp: Any, _head_ref: str = pr_ev.head_ref) -> list[str]:
                return self._cleanup_worktrees_for_branch(_head_ref)

            hooks = ReconcileStepHooks(
                merge_fn=_do_merge,
                cleanup_worktrees_fn=_do_cleanup,
            )
            rec_result = reconcile_pr(
                self.reconcile_store,
                pr_ev.pr_number,
                pr_ev.head_ref,
                verified_head_sha,
                hooks,
            )
            if rec_result.duplicate_skipped:
                continue
            if not rec_result.merged:
                err_msg = rec_result.error or f"gh pr merge #{pr_ev.pr_number} failed"
                result.errors.append(err_msg)
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "reason": "merge_command_failed",
                    "detail": err_msg,
                    "dry_run": False,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)
                continue

            result.merged_prs.append(pr_ev.pr_number)
            merge_sha = rec_result.merge_sha

            pull_proc = self.runner(["git", "pull", "--ff-only", "origin", "main"], cwd=self.repo_dir)
            if pull_proc.returncode != 0:
                result.errors.append(f"git pull --ff-only origin main failed: {pull_proc.stderr.strip()}")

            removed_wts = rec_result.worktrees_removed
            result.worktrees_removed.extend(removed_wts)
            closed_issues = self._ensure_linked_issues_closed(pr_ev.body)
            result.issues_closed.extend(closed_issues)

            linked_issues = extract_linked_issues(pr_ev.body)
            _record_merkle_pr_merge(
                self.repo_dir,
                pr_number=pr_ev.pr_number,
                merge_sha=merge_sha,
                branch=pr_ev.head_ref,
                issue_number=linked_issues[0] if linked_issues else None,
                metadata={
                    "files_count": len(pr_ev.files),
                    "issues_closed": closed_issues,
                    "worktrees_removed_count": len(removed_wts),
                },
            )
            self._emit_comms_event(
                to="@l0",
                kind="MERGED",
                message=f"Merged PR #{pr_ev.pr_number} ({pr_ev.head_ref})",
                payload={
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "merge_sha": merge_sha,
                    "issues_closed": closed_issues,
                },
            )

        if sha_cache_dirty:
            try:
                _save_sha_verdict_cache(self.sha_cache_path, sha_cache)
            except OSError:
                pass
        result.duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
        _append_jsonl(self.audit_log_path, {"event": "merge_train_cycle", **result.to_dict()})
        return result

    def run_daemon(self, *, max_cycles: int | None = None) -> list[MergeCycleResult]:
        cycles: list[MergeCycleResult] = []
        count = 0
        try:
            while max_cycles is None or count < max_cycles:
                t0 = time.perf_counter()
                cycles.append(self.run_once())
                count += 1
                if max_cycles is not None and count >= max_cycles:
                    break
                elapsed = time.perf_counter() - t0
                sleep_s = max(0.0, self.interval_seconds - elapsed)
                if sleep_s > 0:
                    time.sleep(sleep_s)
        except KeyboardInterrupt:
            pass
        return cycles


@dataclass
class BranchCutReleaseResult:
    """Structured receipt for a Never-Freeze release/vX.Y.Z branch-cut."""

    timestamp: str
    version_tag: str
    bare_version: str
    branch_name: str
    worktree_path: str
    base_ref: str
    dry_run: bool
    pushed: bool = False
    tag_created: bool = False
    backport_pr_url: str = ""
    steps: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class NeverFreezeBranchCutRelease:
    """Cut an isolated release/vX.Y.Z worktree & branch without freezing main."""

    def __init__(
        self,
        repo_dir: Path | str | None = None,
        *,
        audit_log_path: Path | None = None,
        runner: CommandRunner | None = None,
    ) -> None:
        self.repo_dir = Path(repo_dir).resolve() if repo_dir is not None else Path.cwd().resolve()
        self.audit_log_path = audit_log_path or (self.repo_dir / ".ops" / "autopilot" / "merge_train_v2.jsonl")
        self.runner: CommandRunner = runner or _default_runner

    def _resolve_base_ref(self) -> str:
        proc = self.runner(["git", "rev-parse", "--verify", "origin/main"], cwd=self.repo_dir)
        if proc.returncode == 0:
            return "origin/main"
        return "main"

    def execute(
        self,
        version: str,
        *,
        dry_run: bool = False,
        push: bool = True,
        open_backport_pr: bool = False,
        worktree_base: Path | str | None = None,
    ) -> BranchCutReleaseResult:
        tag, bare = normalize_release_version(version)
        branch_name = f"release/{tag}"
        base_dir = (
            Path(worktree_base).resolve()
            if worktree_base is not None
            else (self.repo_dir.parent / ".release-worktrees").resolve()
        )
        wt_path = base_dir / f"release-{tag}"
        base_ref = self._resolve_base_ref()

        result = BranchCutReleaseResult(
            timestamp=_utc_now_iso(),
            version_tag=tag,
            bare_version=bare,
            branch_name=branch_name,
            worktree_path=str(wt_path),
            base_ref=base_ref,
            dry_run=dry_run,
        )

        planned_steps = [
            {"step": "worktree_add", "cmd": ["git", "worktree", "add", "-b", branch_name, str(wt_path), base_ref]},
            {"step": "sync_living_docs", "cmd": [sys.executable, "scripts/sync_living_docs.py"]},
            {"step": "check_release_parity", "cmd": [sys.executable, "scripts/check_release_parity.py", "--dry-run"]},
            {"step": "check_public_hygiene", "cmd": [sys.executable, "scripts/check_public_hygiene.py"]},
            {"step": "commit_release", "cmd": ["git", "commit", "-m", f"chore(release): cut {tag}"]},
            {"step": "tag_release", "cmd": ["git", "tag", "-a", tag, "-m", f"Release {tag}"]},
        ]
        if push:
            planned_steps.append({"step": "push_release", "cmd": ["git", "push", "origin", branch_name, tag]})
        if open_backport_pr:
            planned_steps.append(
                {
                    "step": "backport_pr",
                    "cmd": [
                        "gh",
                        "pr",
                        "create",
                        "--base",
                        "main",
                        "--head",
                        branch_name,
                        "--title",
                        f"chore(release): backport {tag} changelog & version files",
                        "--body",
                        f"Automated never-freeze backport from `{branch_name}`.",
                    ],
                }
            )

        if dry_run:
            result.steps = [{**s, "status": "planned"} for s in planned_steps]
            _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
            return result

        wt_path.parent.mkdir(parents=True, exist_ok=True)
        add_proc = self.runner(
            ["git", "worktree", "add", "-b", branch_name, str(wt_path), base_ref],
            cwd=self.repo_dir,
        )
        result.steps.append({"step": "worktree_add", "returncode": add_proc.returncode})
        if add_proc.returncode != 0:
            result.errors.append(f"git worktree add failed: {add_proc.stderr.strip()}")
            _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
            return result

        # Run optional release-prep scripts inside the isolated worktree (never touching main)
        for step_name, rel_script, extra_args in (
            ("sync_living_docs", "scripts/sync_living_docs.py", []),
            ("check_release_parity", "scripts/check_release_parity.py", ["--dry-run"]),
            ("check_public_hygiene", "scripts/check_public_hygiene.py", []),
        ):
            script_path = wt_path / rel_script
            if not script_path.is_file():
                result.steps.append({"step": step_name, "status": "skipped_missing"})
                continue
            proc = self.runner([sys.executable, str(script_path), *extra_args], cwd=wt_path)
            result.steps.append({"step": step_name, "returncode": proc.returncode})
            if proc.returncode != 0:
                result.errors.append(f"{step_name} failed ({proc.returncode}): {proc.stderr.strip()}")
                _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
                return result

        # Stage and commit any generated release changes on release/vX.Y.Z
        status_proc = self.runner(["git", "status", "--porcelain"], cwd=wt_path)
        if status_proc.returncode == 0 and status_proc.stdout.strip():
            self.runner(["git", "add", "-A"], cwd=wt_path)
            commit_proc = self.runner(
                ["git", "commit", "-m", f"chore(release): cut {tag}"],
                cwd=wt_path,
            )
            result.steps.append({"step": "commit_release", "returncode": commit_proc.returncode})
            if commit_proc.returncode != 0:
                result.errors.append(f"git commit failed: {commit_proc.stderr.strip()}")
                _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
                return result
        else:
            result.steps.append({"step": "commit_release", "status": "clean_no_changes"})

        tag_proc = self.runner(
            ["git", "tag", "-a", tag, "-m", f"Release {tag}"],
            cwd=wt_path,
        )
        result.steps.append({"step": "tag_release", "returncode": tag_proc.returncode})
        if tag_proc.returncode != 0:
            result.errors.append(f"git tag failed: {tag_proc.stderr.strip()}")
            _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
            return result
        result.tag_created = True

        if push:
            push_proc = self.runner(
                ["git", "push", "origin", branch_name, tag],
                cwd=wt_path,
            )
            result.steps.append({"step": "push_release", "returncode": push_proc.returncode})
            if push_proc.returncode != 0:
                result.errors.append(f"git push failed: {push_proc.stderr.strip()}")
                _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
                return result
            result.pushed = True

        if open_backport_pr:
            pr_proc = self.runner(
                [
                    "gh",
                    "pr",
                    "create",
                    "--base",
                    "main",
                    "--head",
                    branch_name,
                    "--title",
                    f"chore(release): backport {tag} changelog & version files",
                    "--body",
                    f"Automated never-freeze backport from `{branch_name}`.",
                ],
                cwd=wt_path,
            )
            result.steps.append({"step": "backport_pr", "returncode": pr_proc.returncode})
            if pr_proc.returncode == 0:
                result.backport_pr_url = pr_proc.stdout.strip()
            else:
                result.errors.append(f"gh pr create failed: {pr_proc.stderr.strip()}")

        if result.tag_created:
            _record_merkle_custom(
                self.repo_dir,
                actor="autopilot.release_cut",
                payload={
                    "event": "branch_cut_release",
                    "version_tag": tag,
                    "branch_name": branch_name,
                    "pushed": result.pushed,
                },
            )

        _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
        return result
