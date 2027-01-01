"""Extracted pure/cohesive helper cells for ``fractalpus.autopilot.merge_batch_planner``."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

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


def load_allow_gpu_in_eval_worktrees(repo_dir: Path | str) -> bool:
    """Resolve ``autopilot.allow_gpu_in_eval_worktrees`` from repo config (default False)."""
    root = Path(repo_dir).resolve()
    for rel in (".ops/fractalpus.json", "fractalpus.config.json"):
        cfg_path = root / rel
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001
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


def _is_card_retired(data: Mapping[str, Any]) -> bool:
    status = str(data.get("status") or "active").strip().lower()
    return bool(data.get("retired")) or data.get("active") is False or status in _RETIRED_AGENT_STATUSES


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
        except Exception:  # noqa: BLE001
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
            from fractalpus.autopilot.heartbeat_supervisor import (
                resolve_default_shifts_dir,
            )

            resolved = resolve_default_shifts_dir(root)
            if resolved is not None:
                raw_dirs.append(Path(resolved).expanduser())
        except Exception:  # noqa: BLE001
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
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(data, Mapping):
                    continue
                card_cid = str(data.get("conversation_id") or data.get("cid") or "").strip()
                if card_cid and cid and card_cid != cid:
                    continue
                return _is_card_retired(data)
    return False
