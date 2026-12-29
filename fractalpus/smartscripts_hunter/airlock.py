"""3-tier privacy and cross-project SmartScript promotion airlock."""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
import re
from typing import Any

from fractalpus.smartscripts_hunter.airgap import (
    ensure_git_info_exclude,
    safe_write_json,
    scrub_secrets,
    scrub_structure,
)

TARGET_PUBLIC_REPO = "josh-p-dev/Smartscript-Depot"

_MACHINE_LOCAL_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows_users_path", re.compile(r"[A-Za-z]:[/\\]Users[/\\]", re.IGNORECASE)),
    ("windows_drive_path", re.compile(r"\b[A-Za-z]:[/\\](?!/)", re.IGNORECASE)),
    ("macos_users_path", re.compile(r"/Users/[^/\s'\"]+", re.IGNORECASE)),
    ("linux_home_path", re.compile(r"/home/[^/\s'\"]+", re.IGNORECASE)),
)

_REPO_PRIVATE_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ops_private_dir", re.compile(r"(?:^|[\s/\\'\"])\.ops[/\\]", re.IGNORECASE)),
    ("git_internal_dir", re.compile(r"(?:^|[\s/\\'\"])\.git[/\\]", re.IGNORECASE)),
)

_BANNED_CAP_TOKENS: tuple[str, ...] = (
    "max_tokens",
    "max_completion_tokens",
    "max_usd",
    "usd_cap",
    "cost_cap_usd",
    "HARD_CAP_",
)


def _now_utc() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _pack_path(repo_root: Path, pack_id: str) -> Path:
    return repo_root / ".ops" / "smartscripts" / "packs" / f"{pack_id}.json"


def _staging_dir(repo_root: Path, pack_id: str) -> Path:
    return repo_root / ".ops" / "smartscripts" / "public_staging" / pack_id


def _audit_for_portability(payload: dict[str, Any]) -> list[str]:
    """Fail-closed hygiene audit rejecting secrets, local paths, repo-private paths, and caps."""
    serialized = json.dumps(payload, sort_keys=True, default=str)
    violations: list[str] = []

    _, secret_count = scrub_secrets(serialized)
    if secret_count > 0:
        violations.append(f"secret_pattern_detected:{secret_count}")

    for name, pattern in _MACHINE_LOCAL_PATH_PATTERNS:
        if pattern.search(serialized):
            violations.append(f"machine_local_path:{name}")

    for name, pattern in _REPO_PRIVATE_PATH_PATTERNS:
        if pattern.search(serialized):
            violations.append(f"repo_private_path:{name}")

    for token in _BANNED_CAP_TOKENS:
        if token in serialized:
            violations.append(f"banned_cap_token:{token}")

    return violations


def promote_smartscript(
    pack_id: str,
    *,
    target_tier: int,
    repo_root: Path | str,
    confirm_public_pr: bool = False,
    tier2_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Promote a graduated SmartScript across the 3-tier privacy airlock.

    - Tier 1: Local gitignored pack inside ``<repo>/.ops/smartscripts/packs/<pack_id>.json``.
    - Tier 2: Universal repo-agnostic pack in ``tier2_dir`` or ``~/.smartscript-depot/packs/``.
    - Tier 3: Public PR staging bundle targeting ``josh-p-dev/Smartscript-Depot`` (requires
      explicit ``confirm_public_pr=True``).
    """
    if target_tier not in (1, 2, 3):
        raise ValueError(f"target_tier must be 1, 2, or 3; got {target_tier!r}")

    root = Path(repo_root).resolve()
    src_pack = _pack_path(root, pack_id)

    if target_tier == 3 and not confirm_public_pr:
        return {
            "ok": False,
            "status": "confirmation_required",
            "tier": 3,
            "pack_id": pack_id,
            "target_repo": TARGET_PUBLIC_REPO,
            "hint": "Re-run with --confirm-public-pr after reviewing scrubbed bundle.",
        }

    if not src_pack.is_file():
        return {
            "ok": False,
            "status": "pack_not_found",
            "tier": target_tier,
            "pack_id": pack_id,
            "path": str(src_pack),
        }

    payload = json.loads(src_pack.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "status": "invalid_pack",
            "tier": target_tier,
            "pack_id": pack_id,
            "reason": "pack_root_not_object",
        }

    if target_tier == 1:
        ensure_git_info_exclude(root)
        clean_payload, redacted = scrub_structure(payload)
        clean_payload["tier"] = 1
        written, _ = safe_write_json(src_pack, clean_payload, repo_root=root, scrub=True)
        return {
            "ok": True,
            "status": "promoted",
            "tier": 1,
            "pack_id": pack_id,
            "path": str(written),
            "redacted_count": redacted,
        }

    # Tiers 2 and 3 require strict fail-closed portability & privacy audit.
    violations = _audit_for_portability(payload)
    if violations:
        return {
            "ok": False,
            "status": "airlock_rejected",
            "tier": target_tier,
            "pack_id": pack_id,
            "violations": violations,
        }

    clean_payload, _ = scrub_structure(payload)

    if target_tier == 2:
        clean_payload["tier"] = 2
        clean_payload["promoted_utc"] = _now_utc()
        dest_root = Path(tier2_dir).resolve() if tier2_dir is not None else (Path.home() / ".smartscript-depot" / "packs")
        dest_path = dest_root / f"{pack_id}.json"
        written, _ = safe_write_json(dest_path, clean_payload, repo_root=None, scrub=True)
        return {
            "ok": True,
            "status": "promoted",
            "tier": 2,
            "pack_id": pack_id,
            "path": str(written),
        }

    # Tier 3 with explicit confirm_public_pr=True: stage clean PR bundle locally.
    ensure_git_info_exclude(root)
    stage_root = _staging_dir(root, pack_id)
    bundle_payload = {**clean_payload, "tier": 3, "staged_utc": _now_utc()}
    pack_bundle_path = stage_root / f"{pack_id}.smartscript.json"
    meta_bundle_path = stage_root / "pr_metadata.json"

    pr_metadata = {
        "pack_id": pack_id,
        "target_repo": TARGET_PUBLIC_REPO,
        "title": f"feat(packs): add {pack_id} SmartScript",
        "bundle_file": pack_bundle_path.name,
        "staged_utc": bundle_payload["staged_utc"],
        "airlock_audit": "passed",
    }
    written_pack, _ = safe_write_json(pack_bundle_path, bundle_payload, repo_root=root, scrub=True)
    written_meta, _ = safe_write_json(meta_bundle_path, pr_metadata, repo_root=root, scrub=True)
    return {
        "ok": True,
        "status": "staged",
        "tier": 3,
        "pack_id": pack_id,
        "target_repo": TARGET_PUBLIC_REPO,
        "staging_dir": str(stage_root),
        "files": [str(written_pack), str(written_meta)],
    }
