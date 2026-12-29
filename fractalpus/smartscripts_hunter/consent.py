"""Opt-in consent gate for local trace and transcript scanning.

Default behavior for every unconfigured user or repository is ``"unasked"``:
the hunter never silently scrapes ``~/.gemini/antigravity/brain/`` or other
harness transcript directories unless consent is explicitly granted.
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Any

from fractalpus.smartscripts_hunter.airgap import ensure_git_info_exclude, safe_write_json

VALID_SCOPES: tuple[str, ...] = (
    "ops_wal_only",
    "repo_scoped_transcripts",
    "full_antigravity_local",
    "multi_harness_all",
)
VALID_MODES: tuple[str, ...] = ("once", "standing")

_SCOPE_RANK: dict[str, int] = {scope: idx for idx, scope in enumerate(VALID_SCOPES)}

REPO_CONSENT_RELPATH = Path(".ops") / "smartscripts_consent.json"
DEFAULT_GLOBAL_CONSENT_PATH = Path(".config") / "fractalpus" / "trace_consent.json"


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _resolve_global_path(global_path: Path | None) -> Path:
    if global_path is not None:
        return Path(global_path).expanduser().resolve()
    return (Path.home() / DEFAULT_GLOBAL_CONSENT_PATH).resolve()


def _resolve_repo_path(repo_root: Path | str) -> Path:
    return (Path(repo_root).resolve() / REPO_CONSENT_RELPATH).resolve()


def _load_consent_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    return raw


def _parse_record(record: dict[str, Any], source: str, paths_checked: list[str]) -> dict[str, Any]:
    raw_status = str(record.get("status", "")).strip().lower()
    raw_scope = record.get("scope")
    scope = str(raw_scope).strip() if isinstance(raw_scope, str) and raw_scope.strip() else None
    raw_mode = record.get("consent_mode")
    if raw_mode is None:
        raw_mode = record.get("mode")
    consent_mode = str(raw_mode).strip().lower() if isinstance(raw_mode, str) and raw_mode.strip() else None

    if raw_status == "revoked":
        return {
            "status": "revoked",
            "scope": None,
            "consent_mode": None,
            "source": source,
            "paths_checked": paths_checked,
        }

    if raw_status == "granted" or (not raw_status and scope in VALID_SCOPES):
        if scope in VALID_SCOPES:
            normalized_mode = consent_mode if consent_mode in VALID_MODES else "standing"
            return {
                "status": "granted",
                "scope": scope,
                "consent_mode": normalized_mode,
                "source": source,
                "paths_checked": paths_checked,
            }

    return {
        "status": "unasked",
        "scope": None,
        "consent_mode": None,
        "source": source,
        "paths_checked": paths_checked,
    }


def get_consent_status(
    repo_root: Path | str | None = None,
    *,
    global_path: Path | None = None,
) -> dict[str, Any]:
    """Return effective consent status (repo-local takes precedence over global)."""
    paths_checked: list[str] = []
    if repo_root is not None:
        repo_file = _resolve_repo_path(repo_root)
        paths_checked.append(str(repo_file))
        repo_record = _load_consent_file(repo_file)
        if repo_record is not None:
            return _parse_record(repo_record, "repo", paths_checked)

    resolved_global = _resolve_global_path(global_path)
    paths_checked.append(str(resolved_global))
    global_record = _load_consent_file(resolved_global)
    if global_record is not None:
        return _parse_record(global_record, "global", paths_checked)

    return {
        "status": "unasked",
        "scope": None,
        "consent_mode": None,
        "source": "none",
        "paths_checked": paths_checked,
    }


def set_consent(
    scope: str,
    mode: str = "standing",
    *,
    repo_root: Path | str | None = None,
    global_scope: bool = False,
    global_path: Path | None = None,
) -> dict[str, Any]:
    """Persist consent for the requested ``scope`` and ``mode``."""
    clean_scope = str(scope).strip()
    clean_mode = str(mode).strip().lower()
    if clean_scope not in VALID_SCOPES:
        raise ValueError(f"Invalid consent scope {scope!r}. Expected one of: {VALID_SCOPES}")
    if clean_mode not in VALID_MODES:
        raise ValueError(f"Invalid consent mode {mode!r}. Expected one of: {VALID_MODES}")

    use_global = global_scope or repo_root is None
    updated_at = _utc_now_iso()
    payload: dict[str, Any] = {
        "status": "granted",
        "scope": clean_scope,
        "consent_mode": clean_mode,
        "mode": clean_mode,
        "updated_at": updated_at,
    }

    if use_global:
        target = _resolve_global_path(global_path)
        safe_write_json(target, payload, repo_root=None, scrub=True)
        source = "global"
    else:
        assert repo_root is not None
        root = Path(repo_root).resolve()
        ensure_git_info_exclude(root)
        target = root / REPO_CONSENT_RELPATH
        safe_write_json(target, payload, repo_root=root, scrub=True)
        source = "repo"

    return {
        "status": "granted",
        "scope": clean_scope,
        "consent_mode": clean_mode,
        "mode": clean_mode,
        "source": source,
        "path": str(target),
        "updated_at": updated_at,
    }


def revoke_consent(
    *,
    repo_root: Path | str | None = None,
    global_scope: bool = False,
    global_path: Path | None = None,
) -> dict[str, Any]:
    """Explicitly revoke consent at repo-local or user-global scope."""
    use_global = global_scope or repo_root is None
    updated_at = _utc_now_iso()
    payload: dict[str, Any] = {
        "status": "revoked",
        "scope": None,
        "consent_mode": None,
        "mode": None,
        "updated_at": updated_at,
    }

    if use_global:
        target = _resolve_global_path(global_path)
        safe_write_json(target, payload, repo_root=None, scrub=True)
        source = "global"
    else:
        assert repo_root is not None
        root = Path(repo_root).resolve()
        ensure_git_info_exclude(root)
        target = root / REPO_CONSENT_RELPATH
        safe_write_json(target, payload, repo_root=root, scrub=True)
        source = "repo"

    return {
        "status": "revoked",
        "scope": None,
        "consent_mode": None,
        "source": source,
        "path": str(target),
        "updated_at": updated_at,
    }


def require_consent(
    repo_root: Path | str | None = None,
    *,
    requested_scope: str | None = None,
    interactive: bool = False,
    global_path: Path | None = None,
) -> dict[str, Any]:
    """Check whether effective consent satisfies ``requested_scope``."""
    if requested_scope is not None and requested_scope not in VALID_SCOPES:
        raise ValueError(
            f"Invalid requested_scope {requested_scope!r}. Expected one of: {VALID_SCOPES}"
        )

    current = get_consent_status(repo_root, global_path=global_path)
    status = current["status"]
    current_scope = current["scope"]
    source = current["source"]

    if status == "granted" and current_scope in _SCOPE_RANK:
        if requested_scope is None or _SCOPE_RANK[current_scope] >= _SCOPE_RANK[requested_scope]:
            return {
                "granted": True,
                "needs_prompt": False,
                "prompt_options": list(VALID_SCOPES),
                "effective_scope": current_scope,
                "status": status,
                "source": source,
            }

    return {
        "granted": False,
        "needs_prompt": True,
        "prompt_options": list(VALID_SCOPES),
        "effective_scope": None,
        "status": status,
        "source": source,
        "interactive": bool(interactive),
    }


__all__ = [
    "DEFAULT_GLOBAL_CONSENT_PATH",
    "REPO_CONSENT_RELPATH",
    "VALID_MODES",
    "VALID_SCOPES",
    "get_consent_status",
    "require_consent",
    "revoke_consent",
    "set_consent",
]
