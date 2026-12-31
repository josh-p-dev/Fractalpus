"""Fail-closed safety rails, rate limits, and cooldown checks for Nightly RSI."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi_nightly.models import (
    PILLAR_CLASSES,
    RsiNightlyProposalV1,
    parse_iso_utc,
)

DEFAULT_FORBIDDEN_PATH_PATTERNS: tuple[str, ...] = (
    r"(?:^|[\\/])\.env(?:\.|$)",
    r"(?:^|[\\/])\.git(?:[\\/]|$)",
    r"(?:^|[\\/])pyproject\.toml$",
    r"(?:^|[\\/])(?:id_rsa|id_ed25519|id_ecdsa|id_dsa)$",
    r"\.(?:pem|key|p12|pfx)$",
    r"(?:^|[\\/])\.aws[\\/]credentials$",
    r"(?:^|[\\/])(?:application_default_credentials|credentials)\.json$",
    r"(?:^|[\\/])secrets?(?:[\\/.]|$)",
    r"(?:^|[\\/])\.github[\\/]workflows[\\/]",
    r"(?:^|[\\/])hooks[\\/]",
    r"(?:^|[\\/])AGENTS\.md$",
    r"(?:^|[\\/])fractalpus\.config\.json$",
    r"(?:^|[\\/])\.ops[\\/]fractalpus\.json$",
)

DEFAULT_MAX_LIVE_PRS = 1
DEFAULT_COOLDOWN_HOURS = 24.0
PROTECTED_BRANCHES: frozenset[str] = frozenset({"main", "master", "HEAD"})


@dataclass(frozen=True)
class NightlyRsiSafetyPolicy:
    """Safety envelope enforced before any live synthesis or PR action."""

    forbidden_path_patterns: tuple[str, ...] = DEFAULT_FORBIDDEN_PATH_PATTERNS
    max_live_prs: int = DEFAULT_MAX_LIVE_PRS
    cooldown_hours: float = DEFAULT_COOLDOWN_HOURS
    allow_main_mutation: bool = False


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def load_safety_policy(
    repo_root: Path,
    *,
    max_live_prs: int | None = None,
    cooldown_hours: float | None = None,
) -> NightlyRsiSafetyPolicy:
    """Build a hardened safety policy merging defaults with repo config rails."""
    patterns: list[str] = list(DEFAULT_FORBIDDEN_PATH_PATTERNS)
    for rel in ("fractalpus.config.json", ".ops/fractalpus.json"):
        cfg = _read_json_dict(Path(repo_root) / rel)
        rails = cfg.get("safety_rails")
        if isinstance(rails, dict):
            raw_pats = rails.get("forbidden_path_patterns")
            if isinstance(raw_pats, list):
                for pat in raw_pats:
                    if isinstance(pat, str) and pat.strip() and pat not in patterns:
                        patterns.append(pat)

    if max_live_prs is None:
        eff_max = DEFAULT_MAX_LIVE_PRS
    elif (
        isinstance(max_live_prs, bool)
        or not isinstance(max_live_prs, (int, float))
        or not math.isfinite(float(max_live_prs))
    ):
        eff_max = 0
    else:
        eff_max = max(0, int(max_live_prs))

    if (
        cooldown_hours is None
        or isinstance(cooldown_hours, bool)
        or not isinstance(cooldown_hours, (int, float))
        or not math.isfinite(float(cooldown_hours))
    ):
        eff_cooldown = DEFAULT_COOLDOWN_HOURS
    else:
        eff_cooldown = max(0.0, float(cooldown_hours))
    return NightlyRsiSafetyPolicy(
        forbidden_path_patterns=tuple(patterns),
        max_live_prs=eff_max,
        cooldown_hours=eff_cooldown,
        allow_main_mutation=False,
    )


def check_target_path_safe(path: str, policy: NightlyRsiSafetyPolicy) -> tuple[bool, str]:
    """Validate that a candidate target path is relative, traversal-free, and allowed."""
    if not isinstance(path, str):
        return False, "non_string_target_path"
    if "\x00" in path:
        return False, "null_byte_in_target_path"
    raw = path.strip()
    if not raw:
        return False, "empty_target_path"
    norm = raw.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:/", norm):
        return False, f"absolute_path_forbidden:{norm}"
    parts = [p for p in norm.split("/") if p]
    if ".." in parts:
        return False, f"path_traversal_forbidden:{norm}"
    if any(p == ".git" for p in parts):
        return False, f"git_dir_forbidden:{norm}"

    rel_norm = "/".join(parts)
    for pattern in policy.forbidden_path_patterns:
        try:
            if re.search(pattern, rel_norm, flags=re.IGNORECASE):
                return False, f"forbidden_pattern_match:{rel_norm}"
        except re.error:
            if pattern.lower() in rel_norm.lower():
                return False, f"forbidden_substring_match:{rel_norm}"

    try:
        from fractalpus.rsi.immutable_rails import (
            ImmutableRailViolation,
            check_path_immutable,
        )
    except ImportError:
        return True, "ok"

    try:
        check_path_immutable(rel_norm)
    except ImmutableRailViolation:
        return False, f"immutable_rail_violation:{rel_norm}"

    return True, "ok"


def check_proposal_safety(
    proposal: RsiNightlyProposalV1,
    policy: NightlyRsiSafetyPolicy,
) -> tuple[bool, str]:
    """Verify proposal metadata (Reason+Expiry, pillar class) and all target paths."""
    if not isinstance(proposal, RsiNightlyProposalV1):
        return False, "invalid_proposal_type"
    if proposal.pillar_class not in PILLAR_CLASSES:
        return False, f"invalid_pillar_class:{proposal.pillar_class}"
    if not isinstance(proposal.reason, str) or not proposal.reason.strip():
        return False, "missing_reason"
    expiry_dt = parse_iso_utc(proposal.expiry_iso)
    if expiry_dt is None:
        return False, f"invalid_expiry_iso:{proposal.expiry_iso}"
    if (
        isinstance(proposal.roi_score, bool)
        or not isinstance(proposal.roi_score, (int, float))
        or not math.isfinite(float(proposal.roi_score))
    ):
        return False, f"non_finite_roi_score:{proposal.roi_score!r}"
    if (
        isinstance(proposal.signal_count, bool)
        or not isinstance(proposal.signal_count, int)
        or proposal.signal_count <= 0
    ):
        return False, f"invalid_signal_count:{proposal.signal_count!r}"
    if not isinstance(proposal.target_paths, (list, tuple)) or not proposal.target_paths:
        return False, "empty_target_paths"
    for path in proposal.target_paths:
        ok, reason = check_target_path_safe(path, policy)
        if not ok:
            return False, reason
    return True, "ok"


def check_rate_limit(executed_count: int, policy: NightlyRsiSafetyPolicy) -> tuple[bool, str]:
    """Enforce per-run live PR/execution rate limit."""
    if isinstance(executed_count, bool) or not isinstance(executed_count, int) or executed_count < 0:
        return False, f"invalid_executed_count:{executed_count!r}"
    if policy.max_live_prs < 0:
        return False, f"invalid_max_live_prs:{policy.max_live_prs!r}"
    if executed_count >= policy.max_live_prs:
        return False, f"rate_limit_reached:{executed_count}/{policy.max_live_prs}"
    return True, "ok"


def read_roi_ledger(ledger_path: Path) -> list[dict[str, Any]]:
    """Read prior nightly ROI JSONL records, skipping malformed lines."""
    if not ledger_path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    try:
        lines = ledger_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries


def load_cooldown_ledger(ledger_path: Path) -> dict[str, str]:
    """Build ``dedup_fingerprint -> latest_executed_timestamp`` map from ROI ledger."""
    latest: dict[str, str] = {}
    for entry in read_roi_ledger(ledger_path):
        fp = str(entry.get("dedup_fingerprint") or "").strip()
        ts = str(entry.get("timestamp") or "").strip()
        status = str(entry.get("status") or "").strip()
        if not fp or not ts:
            continue
        if status not in {"verified_live", "pr_opened", "branch_ready"}:
            continue
        prev = latest.get(fp)
        if prev is None or ts > prev:
            latest[fp] = ts
    return latest


def is_family_in_cooldown(
    dedup_fingerprint: str,
    cooldown_map: dict[str, str],
    policy: NightlyRsiSafetyPolicy,
    *,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Return ``(True, reason)`` if a family fingerprint ran inside the cooldown window."""
    if not isinstance(dedup_fingerprint, str) or not dedup_fingerprint.strip():
        return True, "invalid_dedup_fingerprint"
    if (
        isinstance(policy.cooldown_hours, bool)
        or not isinstance(policy.cooldown_hours, (int, float))
        or not math.isfinite(float(policy.cooldown_hours))
    ):
        return True, "invalid_cooldown_hours"
    if policy.cooldown_hours <= 0:
        return False, "cooldown_disabled"
    if not isinstance(cooldown_map, dict):
        return True, "invalid_cooldown_map"
    last_raw = cooldown_map.get(dedup_fingerprint)
    if not last_raw:
        return False, "ok"
    last_dt = parse_iso_utc(last_raw)
    if last_dt is None:
        return False, "ok"
    cur = now if now is not None else datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    elapsed = cur.astimezone(timezone.utc) - last_dt
    window = timedelta(hours=policy.cooldown_hours)
    if elapsed < window:
        remaining_h = round((window - elapsed).total_seconds() / 3600.0, 2)
        return True, f"cooldown_active:{remaining_h}h_remaining"
    return False, "ok"


def assert_not_main_branch(branch_name: str) -> None:
    """Fail closed if an execution attempts to target a protected branch."""
    if not isinstance(branch_name, str):
        raise TypeError(f"Refusing to mutate protected branch: {branch_name!r}")
    clean = branch_name.strip()
    if (
        not clean
        or clean in PROTECTED_BRANCHES
        or clean.startswith(("refs/heads/main", "refs/heads/master"))
    ):
        raise RuntimeError(f"Refusing to mutate protected branch: {branch_name!r}")
