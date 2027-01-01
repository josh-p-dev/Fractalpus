"""Durable layered skill preferences store (repo .ops + global user config)."""

from __future__ import annotations

import copy
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json as _fs_atomic_write_json
from fractalpus.fs_atomic import atomic_write_text as _fs_atomic_write_text
from fractalpus.skill_prefs.nl_parser import _invoke_skill_route_s0
from fractalpus.skill_prefs.schema_migration_guard import (
    SchemaMigrationReceipt,
    migrate_skill_prefs_safely,
)
from fractalpus.skill_prefs.schemas import (
    SKILL_SCHEMAS,
    SUPPORTED_SKILLS,
    get_schema_question_keys,
    get_skill_defaults,
)

SCHEMA_VERSION = "1.0"
GLOBAL_ENV_VAR = "FRACTALPUS_SKILL_PREFS_GLOBAL"

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sk-", re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")),
    ("ghp_", re.compile(r"\bghp_[A-Za-z0-9]{10,}")),
    ("github_pat_", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}")),
    ("AIza", re.compile(r"\bAIza[0-9A-Za-z_-]{10,}")),
    ("Bearer", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{8,}", re.IGNORECASE)),
    ("xoxb-", re.compile(r"\bxoxb-[A-Za-z0-9-]{8,}")),
    ("xoxp-", re.compile(r"\bxoxp-[A-Za-z0-9-]{8,}")),
    ("AKIA", re.compile(r"\bAKIA[0-9A-Z]{12,}")),
    ("PRIVATE KEY", re.compile(r"-----BEGIN\s+[^\r\n]*PRIVATE\s+KEY-----")),
)


class SecretValueError(ValueError):
    """Raised when a caller attempts to persist a secret-like value in skill_prefs.json."""


def _collect_string_values(value: Any, path: str, out: list[tuple[str, str]]) -> None:
    """Recursively collect ``(path, string_value)`` pairs for secret scanning."""
    if isinstance(value, str):
        out.append((path, value))
        return
    if isinstance(value, dict):
        for k, v in value.items():
            _collect_string_values(k, f"{path}.<key>", out)
            _collect_string_values(v, f"{path}.{k}", out)
        return
    if isinstance(value, (list, tuple, set)):
        for idx, item in enumerate(value):
            _collect_string_values(item, f"{path}[{idx}]", out)


def validate_no_secrets(value: Any, *, path: str = "config") -> None:
    """Recursively reject strings matching known API key or private key patterns.

    Uses Pure-Blood S0 ``skill_route_s0 check-secrets`` when available and always
    enforces the full Python regex check as defense-in-depth / fallback.
    """
    collected: list[tuple[str, str]] = []
    _collect_string_values(value, path, collected)
    if not collected:
        return

    native_resp = _invoke_skill_route_s0(
        "check-secrets",
        {"values": [item_val for _, item_val in collected]},
    )

    # Always run Python regex check as defense-in-depth (and exact path reporting)
    for item_path, item_val in collected:
        for label, pattern in _SECRET_PATTERNS:
            if pattern.search(item_val):
                raise SecretValueError(
                    f"Refusing to store secret-like value ({label}) at '{item_path}'. "
                    "Use /setup-keys or environment variables instead."
                )

    if native_resp is not None and bool(native_resp.get("has_secret")):
        matched_label = str(native_resp.get("matched_label") or "secret")
        raise SecretValueError(
            f"Refusing to store secret-like value ({matched_label}) at '{path}'. "
            "Use /setup-keys or environment variables instead."
        )


def resolve_global_prefs_path(global_path: str | Path | None = None) -> Path:
    """Resolve the global user-scoped skill_prefs.json path."""
    if global_path is not None:
        return Path(global_path).expanduser()
    env_override = os.environ.get(GLOBAL_ENV_VAR, "").strip()
    if env_override:
        return Path(env_override).expanduser()
    return Path.home() / ".config" / "fractalpus" / "skill_prefs.json"


def resolve_repo_prefs_path(repo_root: str | Path | None) -> Path | None:
    """Resolve the repo-scoped .ops/skill_prefs.json path, or None if no repo_root."""
    if repo_root is None:
        return None
    return Path(repo_root) / ".ops" / "skill_prefs.json"


def _resolve_git_dir(repo_root: Path) -> Path | None:
    """Resolve the .git directory for both normal repos and git worktrees."""
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            raw = dot_git.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        for line in raw.splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("gitdir:"):
                target = stripped.split(":", 1)[1].strip()
                git_path = Path(target)
                if not git_path.is_absolute():
                    git_path = (repo_root / git_path).resolve()
                return git_path if git_path.exists() else None
    return None


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 LF text to path using ``fractalpus.fs_atomic``."""
    _fs_atomic_write_text(path, text.replace("\r\n", "\n"), encoding="utf-8")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write pretty-printed UTF-8 LF JSON via ``fractalpus.fs_atomic``."""
    _fs_atomic_write_json(path, payload, indent=2, sort_keys=True)


def ensure_ops_git_exclude(repo_root: str | Path | None) -> bool:
    """Ensure `.ops/` is excluded in `.git/info/exclude` without dirtying tracked `.gitignore`."""
    if repo_root is None:
        return False
    git_dir = _resolve_git_dir(Path(repo_root))
    if git_dir is None:
        return False
    exclude_path = git_dir / "info" / "exclude"
    existing_text = ""
    if exclude_path.exists():
        try:
            existing_text = exclude_path.read_text(encoding="utf-8")
        except OSError:
            return False
    lines = [line.strip() for line in existing_text.splitlines()]
    if ".ops/" in lines or ".ops" in lines:
        return True
    prefix = existing_text
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    updated = f"{prefix}.ops/\n"
    _atomic_write_text(exclude_path, updated)
    return True


def load_prefs_file(path: str | Path | None) -> dict[str, Any]:
    """Load a skill_prefs.json file, returning an empty v1.0 structure if missing."""
    empty: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "skills": {}}
    if path is None:
        return empty
    p = Path(path)
    if not p.exists():
        return empty
    raw = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return empty
    skills = raw.get("skills")
    if not isinstance(skills, dict):
        skills = {}
    return {
        "schema_version": str(raw.get("schema_version") or SCHEMA_VERSION),
        "skills": copy.deepcopy(skills),
    }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def save_skill_config(
    skill: str,
    config_patch: dict[str, Any],
    *,
    scope: str = "repo",
    repo_root: str | Path | None = None,
    global_path: str | Path | None = None,
    mark_onboarded: bool = False,
    replace: bool = False,
) -> dict[str, Any]:
    """Persist skill preferences to repo `.ops/skill_prefs.json` or global config."""
    skill_key = skill.strip().lower()
    if scope not in ("repo", "global"):
        raise ValueError(f"Invalid scope '{scope}'. Expected 'repo' or 'global'.")
    if not isinstance(config_patch, dict):
        raise TypeError("config_patch must be a dict.")

    validate_no_secrets(config_patch, path=f"skills.{skill_key}.config")

    if scope == "repo":
        if repo_root is None:
            raise ValueError("repo_root is required when scope='repo'.")
        ensure_ops_git_exclude(repo_root)
        target_path = resolve_repo_prefs_path(repo_root)
        assert target_path is not None
    else:
        target_path = resolve_global_prefs_path(global_path)

    doc = load_prefs_file(target_path)
    existing_entry = doc["skills"].get(skill_key)
    if not isinstance(existing_entry, dict):
        existing_entry = {}

    if replace:
        merged_config = copy.deepcopy(config_patch)
    else:
        base_cfg = existing_entry.get("config")
        merged_config = copy.deepcopy(base_cfg) if isinstance(base_cfg, dict) else {}
        merged_config.update(copy.deepcopy(config_patch))

    onboarded = True if mark_onboarded else bool(existing_entry.get("onboarded", False))
    updated_utc = _utc_now_iso()

    doc["schema_version"] = SCHEMA_VERSION
    doc["skills"][skill_key] = {
        "onboarded": onboarded,
        "updated_utc": updated_utc,
        "config": merged_config,
    }
    target_version = int(SCHEMA_VERSION.split(".", 1)[0])
    receipt: SchemaMigrationReceipt = migrate_skill_prefs_safely(
        target_path,
        doc,
        target_version=target_version,
    )
    if not receipt.migrated:
        if receipt.blocked_secret_keys:
            joined = ", ".join(receipt.blocked_secret_keys)
            raise SecretValueError(
                f"Refusing to persist secret-like values at [{joined}]. "
                "Use /setup-keys or environment variables instead."
            )
        raise ValueError(f"Refusing to overwrite corrupt skill preferences at '{target_path}'.")

    return {
        "skill": skill_key,
        "scope": scope,
        "path": str(target_path),
        "onboarded": onboarded,
        "updated_utc": updated_utc,
        "config": merged_config,
    }


def reset_skill_config(
    skill: str,
    *,
    scope: str = "repo",
    repo_root: str | Path | None = None,
    global_path: str | Path | None = None,
) -> dict[str, Any]:
    """Reset persisted preferences for a skill in repo, global, or both scopes."""
    skill_key = skill.strip().lower()
    if scope not in ("repo", "global", "all"):
        raise ValueError(f"Invalid scope '{scope}'. Expected 'repo', 'global', or 'all'.")

    removed_from: list[str] = []

    targets: list[tuple[str, Path | None]] = []
    if scope in ("repo", "all"):
        targets.append(("repo", resolve_repo_prefs_path(repo_root)))
    if scope in ("global", "all"):
        targets.append(("global", resolve_global_prefs_path(global_path)))

    for scope_name, target_path in targets:
        if target_path is None or not target_path.exists():
            continue
        doc = load_prefs_file(target_path)
        if skill_key in doc["skills"]:
            del doc["skills"][skill_key]
            _atomic_write_json(target_path, doc)
            removed_from.append(scope_name)

    return {
        "skill": skill_key,
        "scope": scope,
        "removed_from": removed_from,
    }


def resolve_skill_config(
    skill: str,
    *,
    repo_root: str | Path | None = None,
    explicit_overrides: dict[str, Any] | None = None,
    global_path: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve effective skill config: explicit > repo > global > schema defaults."""
    skill_key = skill.strip().lower()
    defaults = get_skill_defaults(skill_key) if skill_key in SKILL_SCHEMAS else {}

    g_path = resolve_global_prefs_path(global_path)
    r_path = resolve_repo_prefs_path(repo_root)

    global_doc = load_prefs_file(g_path)
    repo_doc = load_prefs_file(r_path)

    global_entry = global_doc["skills"].get(skill_key, {})
    repo_entry = repo_doc["skills"].get(skill_key, {})

    global_cfg = global_entry.get("config", {}) if isinstance(global_entry, dict) else {}
    repo_cfg = repo_entry.get("config", {}) if isinstance(repo_entry, dict) else {}
    explicit_cfg = explicit_overrides or {}

    effective: dict[str, Any] = {}
    sources: dict[str, str] = {}

    for k, v in defaults.items():
        effective[k] = copy.deepcopy(v)
        sources[k] = "default"

    for k, v in global_cfg.items():
        effective[k] = copy.deepcopy(v)
        sources[k] = "global"

    for k, v in repo_cfg.items():
        effective[k] = copy.deepcopy(v)
        sources[k] = "repo"

    explicit_non_null_keys: list[str] = []
    for k, v in explicit_cfg.items():
        if v is None:
            continue
        effective[k] = copy.deepcopy(v)
        sources[k] = "explicit"
        explicit_non_null_keys.append(k)

    global_onboarded = bool(isinstance(global_entry, dict) and global_entry.get("onboarded"))
    repo_onboarded = bool(isinstance(repo_entry, dict) and repo_entry.get("onboarded"))
    schema_q_keys = get_schema_question_keys(skill_key) if skill_key in SKILL_SCHEMAS else []

    native_policy = _invoke_skill_route_s0(
        "resolve-policy",
        {
            "skill": skill_key,
            "default_keys": list(defaults.keys()),
            "global_keys": list(global_cfg.keys()),
            "repo_keys": list(repo_cfg.keys()),
            "explicit_keys": explicit_non_null_keys,
            "global_onboarded": global_onboarded,
            "repo_onboarded": repo_onboarded,
            "schema_question_keys": schema_q_keys,
        },
    )

    backend = "python_fallback"
    onboarded: bool
    missing_onboarding_keys: list[str]
    route_policy: str

    if native_policy is not None and "onboarded" in native_policy and "sources" in native_policy:
        raw_sources = native_policy.get("sources")
        parsed_sources: dict[str, str] | None = None
        if isinstance(raw_sources, list):
            parsed_sources = {}
            for entry in raw_sources:
                if isinstance(entry, dict) and "key" in entry and "source" in entry:
                    parsed_sources[str(entry["key"])] = str(entry["source"])
        elif isinstance(raw_sources, dict):
            parsed_sources = {str(k): str(v) for k, v in raw_sources.items()}

        if parsed_sources is not None:
            sources = parsed_sources
            onboarded = bool(native_policy.get("onboarded"))
            raw_missing = native_policy.get("missing_onboarding_keys")
            missing_onboarding_keys = (
                [str(k) for k in raw_missing] if isinstance(raw_missing, list) else []
            )
            raw_route_policy = str(native_policy.get("route_policy") or "")
            if raw_route_policy in ("ready", "onboarding_required"):
                route_policy = raw_route_policy
            else:
                route_policy = "onboarding_required" if missing_onboarding_keys else "ready"
            backend = "blood_native"

    if backend == "python_fallback":
        onboarded = bool(repo_onboarded or global_onboarded)
        missing_onboarding_keys = []
        if skill_key in SKILL_SCHEMAS and not onboarded:
            for q_key in schema_q_keys:
                if (
                    q_key not in repo_cfg
                    and q_key not in global_cfg
                    and q_key not in explicit_non_null_keys
                ):
                    missing_onboarding_keys.append(q_key)
        route_policy = "onboarding_required" if missing_onboarding_keys else "ready"

    return {
        "skill": skill_key,
        "onboarded": onboarded,
        "effective_config": effective,
        "sources": sources,
        "repo_path": str(r_path) if r_path is not None else None,
        "global_path": str(g_path),
        "missing_onboarding_keys": missing_onboarding_keys,
        "route_policy": route_policy,
        "backend": backend,
    }


def list_all_skill_configs(
    *,
    repo_root: str | Path | None = None,
    global_path: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Resolve effective configurations for all supported and persisted skills."""
    g_path = resolve_global_prefs_path(global_path)
    r_path = resolve_repo_prefs_path(repo_root)

    skill_names: list[str] = list(SUPPORTED_SKILLS)
    for doc in (load_prefs_file(g_path), load_prefs_file(r_path)):
        for name in doc["skills"]:
            if name not in skill_names:
                skill_names.append(name)

    return {
        name: resolve_skill_config(name, repo_root=repo_root, global_path=g_path)
        for name in skill_names
    }
