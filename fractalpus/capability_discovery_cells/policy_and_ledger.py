"""Repo/worktree `.ops` resolution, banned-model policy sanitization, and ledger events."""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_BANNED_MODEL_SUBSTRINGS: tuple[str, ...] = (
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "flash_lite",
    "flash-lite",
    "hydrogen",
)

LEDGER_STATES = (
    "available",
    "enabled",
    "discovered",
    "selected",
    "invoked",
    "executed",
    "effective",
    "verified",
)
PROVENANCE_LIVE: str = "live_execution"
PROVENANCE_SYNTHETIC: str = "synthetic_test"
PROVENANCE_UNKNOWN: str = "unknown"
VALID_PROVENANCES: frozenset[str] = frozenset({PROVENANCE_LIVE, PROVENANCE_SYNTHETIC})
NON_LIVE_FLAGS: tuple[str, ...] = ("dry_run", "fixture", "synthetic_test")
NON_LIVE_SOURCES: frozenset[str] = frozenset({
    PROVENANCE_SYNTHETIC,
    PROVENANCE_UNKNOWN,
    "dry_run",
    "fixture",
    "test",
    "mock",
    "stub",
})
LEDGER_TAIL_BYTES = 262_144  # 256 KB tail-bounded read for <50ms lookup
TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
STOPWORDS: frozenset[str] = frozenset(
    {
        "of", "and", "the", "vs", "to", "in", "for", "a", "an", "on", "at", "by",
        "with", "from", "as", "is", "are", "be", "or", "it", "this", "that",
        "was", "were", "been", "being", "have", "has", "had", "do", "does",
        "did", "but", "if", "not", "no", "so", "than", "too", "very", "can",
        "will", "just", "into", "out", "up", "down", "about", "over", "under",
        "also", "its", "our", "your", "their", "my", "we", "you", "they",
        "he", "she",
    }
)


def normalize_git_repo_root(repo_root: Path) -> Path:
    """Normalize a path inside a git repository or linked worktree to its top-level root."""
    cur = Path(repo_root).expanduser().resolve()
    if cur.is_file():
        cur = cur.parent
    for anc in (cur, *cur.parents):
        if (anc / ".git").exists():
            return anc
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        try:
            proc = subprocess.run(
                ["git", "-C", str(cur), "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return Path(proc.stdout.strip()).resolve()
        except (OSError, subprocess.SubprocessError):
            pass
    return cur


def resolve_primary_repo_root_safe(repo_root: Path, *, facade: Any) -> Path | None:
    """Resolve the primary repo root for a linked worktree, if applicable."""
    norm_root = facade._normalize_git_repo_root(repo_root)
    dot_git = norm_root / ".git"
    git_dir_env = os.environ.get("GIT_DIR") or ""
    if not dot_git.is_file() and not git_dir_env:
        return None
    try:
        dot_git_mtime_ns: int | None = dot_git.stat().st_mtime_ns
    except OSError:
        dot_git_mtime_ns = None
    cache = facade._PRIMARY_REPO_ROOT_CACHE
    cache_key = (str(norm_root), dot_git_mtime_ns, git_dir_env)
    if cache_key in cache:
        return cache[cache_key]

    result: Path | None = None
    config_loader = facade._config_loader
    primary_fn = getattr(config_loader, "resolve_primary_repo_root", None) if config_loader is not None else None
    if callable(primary_fn):
        try:
            primary = primary_fn(norm_root)
            if primary is not None:
                p = Path(primary).resolve()
                if p != norm_root and p.is_dir():
                    result = p
        except Exception:  # noqa: BLE001, S110
            pass
    if result is None and dot_git.is_file():
        try:
            proc = subprocess.run(
                ["git", "-C", str(norm_root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                raw_common = Path(proc.stdout.strip())
                common_dir = raw_common.resolve() if raw_common.is_absolute() else (norm_root / raw_common).resolve()
                if common_dir.is_dir() and common_dir.name == ".git":
                    candidate = common_dir.parent
                    if candidate != norm_root and (candidate / ".git").is_dir():
                        result = candidate
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    if len(cache) >= 128:
        cache.clear()
    cache[cache_key] = result
    return result


def resolve_ops_dir(repo_root: Path, *, filename: str | None = None, facade: Any) -> Path:
    """Resolve ``.ops/`` for a repo or linked worktree, preferring worktree-local overrides."""
    norm_root = facade._normalize_git_repo_root(Path(repo_root).expanduser().resolve())
    local_ops = norm_root / ".ops"
    if not (norm_root / ".git").is_file() and not os.environ.get("GIT_DIR"):
        return local_ops

    config_loader = facade._config_loader
    external_resolver = getattr(config_loader, "resolve_ops_root", None) if config_loader is not None else None
    if callable(external_resolver):
        try:
            resolved = external_resolver(norm_root, filename=filename)
            if resolved is not None:
                return Path(resolved)
        except Exception:  # noqa: BLE001, S110
            pass

    if filename is not None and (local_ops / filename).exists():
        return local_ops

    primary_root = facade._resolve_primary_repo_root_safe(norm_root)
    if primary_root is not None:
        primary_ops = primary_root / ".ops"
        if filename is not None:
            if (primary_ops / filename).exists():
                return primary_ops
        else:
            if not local_ops.is_dir() and primary_ops.is_dir():
                return primary_ops
            if local_ops.is_dir():
                return local_ops

    return local_ops


def read_effective_ops_config(repo_root: Path, *, facade: Any) -> dict[str, Any]:
    """Read ``.ops/fractalpus.json``, merging primary and worktree-local overrides if both exist."""
    norm_root = facade._normalize_git_repo_root(Path(repo_root).expanduser().resolve())
    resolved_ops = facade._resolve_ops_dir(norm_root, filename="fractalpus.json")
    resolved_cfg = facade._read_json_safe(resolved_ops / "fractalpus.json")
    primary_root = facade._resolve_primary_repo_root_safe(norm_root)
    if primary_root is not None and resolved_ops == norm_root / ".ops":
        primary_cfg = facade._read_json_safe(primary_root / ".ops" / "fractalpus.json")
        if primary_cfg and resolved_cfg:
            return facade._deep_merge_dicts(primary_cfg, resolved_cfg)
        return resolved_cfg or primary_cfg
    return resolved_cfg


def resolve_effective_banned_policy(
    repo_root: Path | str | None = None,
    banned_models: Sequence[str] | dict[str, Any] | None = None,
    *,
    facade: Any,
) -> tuple[tuple[str, ...], frozenset[str], dict[str, frozenset[str]]]:
    """Resolve effective banned model substrings and allow overrides."""
    subs: list[str] | None = None
    global_allow: set[str] = set()
    provider_allow: dict[str, set[str]] = {}
    default_subs = facade.DEFAULT_BANNED_MODEL_SUBSTRINGS
    extract_str_list = facade._extract_str_list
    apply_layer = facade._apply_banned_policy_layer
    read_json_safe = facade._read_json_safe

    if isinstance(banned_models, (list, tuple)) and not isinstance(banned_models, (str, bytes)):
        return tuple(extract_str_list(banned_models)), frozenset(), {}

    if isinstance(banned_models, dict):
        raw_mode = banned_models.get("mode")
        mode = str(raw_mode).strip().lower() if isinstance(raw_mode, str) else None
        has_explicit_univ = (
            "universal_substrings" in banned_models
            and banned_models.get("universal_substrings") is not None
        )
        if has_explicit_univ and mode != "merge":
            subs = extract_str_list(banned_models.get("universal_substrings"))
            layer_for_rest = {k: v for k, v in banned_models.items() if k != "universal_substrings"}
            layer_for_rest["mode"] = "merge"
            subs = apply_layer(subs, global_allow, provider_allow, layer_for_rest)
            return (
                tuple(subs) if subs is not None else default_subs,
                frozenset(global_allow),
                {k: frozenset(v) for k, v in provider_allow.items()},
            )

    plugin_cfg_path = facade._get_plugin_config_path()
    plugin_cfg = read_json_safe(plugin_cfg_path)
    if "banned_models" in plugin_cfg:
        bm = plugin_cfg.get("banned_models")
        if isinstance(bm, dict) and isinstance(bm.get("universal_substrings"), (list, tuple, set)):
            subs = extract_str_list(bm.get("universal_substrings"))
            subs = apply_layer(
                subs,
                global_allow,
                provider_allow,
                {k: v for k, v in bm.items() if k != "universal_substrings"},
            )
        elif isinstance(bm, (list, tuple)):
            subs = extract_str_list(bm)

    if repo_root is not None:
        norm_root = facade._normalize_git_repo_root(Path(repo_root).expanduser().resolve())
        repo_cfg_path = norm_root / "fractalpus.config.json"
        if repo_cfg_path != plugin_cfg_path and repo_cfg_path.is_file():
            repo_cfg = read_json_safe(repo_cfg_path)
            if "banned_models" in repo_cfg:
                subs = apply_layer(subs, global_allow, provider_allow, repo_cfg.get("banned_models"))
        ops_cfg = facade._read_effective_ops_config(norm_root)
        if "banned_models" in ops_cfg:
            subs = apply_layer(subs, global_allow, provider_allow, ops_cfg.get("banned_models"))

    if isinstance(banned_models, dict):
        subs = apply_layer(subs, global_allow, provider_allow, banned_models)

    effective_subs = tuple(subs) if subs is not None else default_subs
    return (
        effective_subs,
        frozenset(global_allow),
        {k: frozenset(v) for k, v in provider_allow.items()},
    )


def sanitize_peer_reviewers_metadata(
    peer_reviewers: dict[str, Any],
    *,
    repo_root: Path | str | None = None,
    banned_models: Sequence[str] | dict[str, Any] | None = None,
    facade: Any,
) -> dict[str, Any]:
    """Deep-copy peer reviewer metadata and scrub banned ``default_model`` values on disabled providers."""
    out = copy.deepcopy(peer_reviewers)
    if not isinstance(out, dict):
        return out
    banned_subs, global_allow, provider_allow = facade._resolve_effective_banned_policy(
        repo_root=repo_root,
        banned_models=banned_models,
    )
    if not banned_subs:
        return out
    sanitize_entry = facade._sanitize_provider_entry
    providers_map = out.get("providers")
    if isinstance(providers_map, dict):
        for prov_name, prov_info in providers_map.items():
            if isinstance(prov_info, dict):
                sanitize_entry(
                    str(prov_name), prov_info, banned_subs, global_allow, provider_allow
                )
    for key, val in out.items():
        if key == "providers" or not isinstance(val, dict):
            continue
        if "enabled" in val or "default_model" in val:
            sanitize_entry(
                str(key), val, banned_subs, global_allow, provider_allow
            )
    return out


def resolve_repo_config_version(repo_root: Path, *, facade: Any) -> dict[str, str]:
    """Resolve config and lock version metadata via worktree-aware ``.ops/`` inheritance."""
    norm_root = facade._normalize_git_repo_root(Path(repo_root).expanduser().resolve())
    cfg = facade._read_effective_ops_config(norm_root)
    lock_ops = facade._resolve_ops_dir(norm_root, filename="fractalpus.lock.json")
    lock = facade._read_json_safe(lock_ops / "fractalpus.lock.json")

    schema_ver = str(cfg.get("schema_version") or "").strip()
    lock_ver = str(
        lock.get("installed_version")
        or lock.get("lock_version")
        or lock.get("version")
        or ""
    ).strip()
    lock_schema_ver = str(lock.get("schema_version") or "").strip()

    return {
        "schema_version": schema_ver,
        "lock_version": lock_ver,
        "lock_schema_version": lock_schema_ver,
    }


def normalize_ledger_record(record: Mapping[str, Any], *, facade: Any) -> dict[str, Any]:
    """Normalize a capability ledger row (including legacy dict-in-provenance rows) safely."""
    out = dict(record)
    raw_prov = out.get("provenance")
    raw_detail = out.get("detail") if isinstance(out.get("detail"), Mapping) else None
    raw_details = out.get("details") if isinstance(out.get("details"), Mapping) else None
    raw_metadata = out.get("metadata") if isinstance(out.get("metadata"), Mapping) else None
    canonical_prov, merged_meta = facade._normalize_provenance_and_metadata(
        raw_prov if isinstance(raw_prov, (str, Mapping)) else None,
        detail=raw_detail,
        details=raw_details,
        metadata=raw_metadata,
        promote_legacy_dict_to_live=False,
    )
    out["provenance"] = canonical_prov
    if merged_meta or "detail" in out or "metadata" in out:
        out["detail"] = merged_meta
        out["metadata"] = dict(merged_meta)
    state = out.get("state") or out.get("stage") or out.get("status")
    if isinstance(state, str) and state.strip():
        norm_state = state.strip()
        out.setdefault("state", norm_state)
        out.setdefault("stage", norm_state)
    return out


def record_capability_event(
    repo_root: str | Path,
    *,
    stage: str,
    capability_id: str,
    execution_id: str,
    parent_event_id: str | None = None,
    provenance: str | Mapping[str, Any] | None = PROVENANCE_LIVE,
    detail: Mapping[str, Any] | None = None,
    details: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    kind: str | None = None,
    facade: Any,
) -> dict[str, Any]:
    """Record a single capability lifecycle event with 1-to-1 execution provenance."""
    if stage not in facade._LEDGER_STATES:
        raise ValueError(f"Invalid capability ledger stage: {stage!r}")
    if not capability_id or not execution_id:
        raise ValueError("capability_id and execution_id must be non-empty")

    root = Path(repo_root).expanduser().resolve()
    ledger_path = root / ".ops" / "capability_ledger.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    tail_bytes = facade._LEDGER_TAIL_BYTES

    if stage == "invoked" and ledger_path.is_file():
        try:
            with ledger_path.open("rb") as fh:
                st = fh.seek(0, 2)
                if st > tail_bytes:
                    fh.seek(st - tail_bytes)
                    fh.readline()
                else:
                    fh.seek(0)
                for line in fh.read().decode("utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if (
                        isinstance(rec, dict)
                        and rec.get("execution_id") == execution_id
                        and (rec.get("stage") == "invoked" or rec.get("state") == "invoked")
                    ):
                        return {
                            **facade.normalize_ledger_record(rec),
                            "emitted": False,
                            "duplicate": True,
                        }
        except OSError:
            pass

    canonical_prov, meta_payload = facade._normalize_provenance_and_metadata(
        provenance,
        detail=detail,
        details=details,
        metadata=metadata,
        promote_legacy_dict_to_live=True,
    )
    event_id = f"evt_{uuid.uuid4().hex[:16]}"
    record: dict[str, Any] = {
        "schema_version": "1.0",
        "event_id": event_id,
        "execution_id": execution_id,
        "parent_event_id": parent_event_id,
        "capability_id": capability_id,
        "stage": stage,
        "state": stage,
        "provenance": canonical_prov,
        "detail": meta_payload,
        "metadata": dict(meta_payload),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if kind:
        record["kind"] = str(kind)
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")

    facade._LEDGER_CACHE.invalidate(str(ledger_path))
    return {**record, "emitted": True, "duplicate": False}
