"""Read-only MCP resources, reusable MCP prompts, and strict local privacy filtering.

Pure-stdlib implementation with zero third-party dependencies. All resource
payloads and prompt outputs are sanitized before returning to prevent leaking
secrets, credentials, private local user paths, or capture artifacts.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class MCPResourceError(ValueError):
    """Raised when an unknown or invalid MCP resource URI is requested."""


class MCPPromptError(ValueError):
    """Raised when an unknown or invalid MCP prompt name is requested."""


REDACTED_SECRET = "<REDACTED_SECRET>"
LOCAL_USER_PATH = "<LOCAL_USER_PATH>"
REDACTED_CAPTURE_PATH = "<REDACTED_CAPTURE_PATH>"

# ---------------------------------------------------------------------------
# Privacy filtering
# ---------------------------------------------------------------------------

_SECRET_TOKEN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Bearer tokens
    (re.compile(r"\b(Bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + REDACTED_SECRET),
    # OpenAI / Anthropic / generic sk- keys
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), REDACTED_SECRET),
    # GitHub tokens
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), REDACTED_SECRET),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), REDACTED_SECRET),
    # Google API keys
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), REDACTED_SECRET),
    # Slack tokens
    (re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"), REDACTED_SECRET),
    # AWS access key IDs
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), REDACTED_SECRET),
)

_KV_SECRET_PATTERN = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?))\s*=\s*(['\"]?)([^\s'\";,]+)\2"
)

_JSON_SECRET_PATTERN = re.compile(
    r'(?i)"([^"]*(?:api_key|token|secret|password|passwd|authorization|private_key)[^"]*)"\s*:\s*"([^"]*)"'
)

_CAPTURE_PATH_PATTERN = re.compile(
    r"(?i)(?:[A-Za-z]:[\\/][^\s'\"]*|[\\/][^\s'\"]*)?\.ops[\\/]captures(?:[\\/][^\s'\"]*)?"
)

_WINDOWS_USER_PATH_PATTERN = re.compile(
    r"(?i)[A-Za-z]:[\\/]Users[\\/][^\\/\s'\"]+(?:[\\/][^\s'\"]*)?"
)

_UNIX_USER_PATH_PATTERN = re.compile(r"(?:/Users|/home)/[^/\s'\"]+(?:/[^\s'\"]*)?")

_SENSITIVE_KEY_SUBSTRINGS = (
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "authorization",
    "private_key",
    "credential",
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.strip().lower()
    return any(part in lowered for part in _SENSITIVE_KEY_SUBSTRINGS)


def sanitize_text(text: str) -> str:
    """Redact secrets, tokens, private local user paths, and capture paths from text."""
    if not text:
        return text

    out = text

    # Redact capture paths first so they get the specific capture placeholder.
    out = _CAPTURE_PATH_PATTERN.sub(REDACTED_CAPTURE_PATH, out)

    # Redact OS user home paths.
    out = _WINDOWS_USER_PATH_PATTERN.sub(LOCAL_USER_PATH, out)
    out = _UNIX_USER_PATH_PATTERN.sub(LOCAL_USER_PATH, out)

    # Redact known token/key formats.
    for pattern, replacement in _SECRET_TOKEN_PATTERNS:
        out = pattern.sub(replacement, out)

    # Redact env-style key=value assignments.
    out = _KV_SECRET_PATTERN.sub(
        lambda m: f"{m.group(1)}={m.group(2)}{REDACTED_SECRET}{m.group(2)}",
        out,
    )

    # Redact JSON-style "secret_key": "value" strings.
    out = _JSON_SECRET_PATTERN.sub(
        lambda m: f'"{m.group(1)}": "{REDACTED_SECRET}"',
        out,
    )

    return out


def sanitize_payload(obj: Any) -> Any:
    """Recursively sanitize a JSON-compatible payload."""
    if isinstance(obj, str):
        return sanitize_text(obj)
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            if _is_sensitive_key(key_str) and (
                (isinstance(v, str) and v)
                or (v is not None and not isinstance(v, (bool, int, float, str)))
            ):
                cleaned[key_str] = REDACTED_SECRET
            else:
                cleaned[key_str] = sanitize_payload(v)
        return cleaned
    if isinstance(obj, list):
        return [sanitize_payload(item) for item in obj]
    if isinstance(obj, tuple):
        return [sanitize_payload(item) for item in obj]
    return obj


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _resolve_repo_root(repo_root: Path | None) -> Path:
    return (repo_root or Path.cwd()).resolve()


def _get_server_version() -> str:
    try:
        import fractalpus  # type: ignore[import-not-found]

        version = getattr(fractalpus, "__version__", None)
        if isinstance(version, str) and version.strip():
            return version.strip()
    except ImportError:
        return "0.1.0"
    return "0.1.0"


def _get_git_branch(repo_root: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            branch = proc.stdout.strip()
            return branch or None
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _discover_tool_names() -> list[str]:
    """Best-effort discovery of registered MCP tool names."""
    try:
        from fractalpus.mcp_server import tools as mcp_tools  # type: ignore[import-not-found]

        for attr in ("list_tools", "get_tools", "list_tool_definitions"):
            fn = getattr(mcp_tools, attr, None)
            if callable(fn):
                result = fn()
                if isinstance(result, list):
                    names = [
                        str(item["name"])
                        for item in result
                        if isinstance(item, dict) and "name" in item
                    ]
                    if names:
                        return sorted(set(names))
        for attr in ("TOOL_REGISTRY", "TOOLS", "CORE8_TOOLS"):
            reg = getattr(mcp_tools, attr, None)
            if isinstance(reg, dict) and reg:
                return sorted(str(k) for k in reg)
    except (ImportError, AttributeError, TypeError):
        return []
    return []


def _load_json_file(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _discover_smartscripts(repo_root: Path) -> list[dict[str, Any]]:
    """Discover SmartScripts from `.ops/smartscripts/` and optional registry."""
    scripts: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    scripts_dir = repo_root / ".ops" / "smartscripts"
    if scripts_dir.is_dir():
        for entry in sorted(scripts_dir.iterdir()):
            if entry.is_file() and entry.suffix.lower() in {
                ".json",
                ".py",
                ".sh",
                ".ps1",
                ".md",
            }:
                name = entry.stem
                if name in seen_names:
                    continue
                seen_names.add(name)
                scripts.append(
                    {
                        "name": name,
                        "source": ".ops/smartscripts",
                        "filename": entry.name,
                    }
                )

    try:
        from fractalpus import smartscripts as ss_mod  # type: ignore[import-not-found]

        for attr in ("list_smartscripts", "discover_smartscripts"):
            fn = getattr(ss_mod, attr, None)
            if callable(fn):
                items = fn()
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict):
                            name = str(item.get("name") or item.get("id") or "")
                            if name and name not in seen_names:
                                seen_names.add(name)
                                scripts.append(item)
                        elif isinstance(item, str) and item not in seen_names:
                            seen_names.add(item)
                            scripts.append({"name": item, "source": "registry"})
                break
    except (ImportError, AttributeError, OSError, TypeError, ValueError):
        return scripts

    return scripts


def _read_mission_payload(repo_root: Path) -> dict[str, Any]:
    mission_path = repo_root / ".ops" / "MISSION.json"
    data = _load_json_file(mission_path)
    if data is None:
        return {"active": False, "mission": None}
    active = True
    if isinstance(data, dict) and "active" in data:
        active = bool(data["active"])
    return {"active": active, "mission": data}


# ---------------------------------------------------------------------------
# Read-only, lockless memory resources (issues & tablets) + ETag 304 tracker
# ---------------------------------------------------------------------------

_MEMORY_STALE_AFTER_S = 900.0
_ETAG_LOCK = threading.Lock()
_ETAG_STATE: dict[tuple[str, str], dict[str, Any]] = {}
_ISSUE_NUM_RE = re.compile(r"^\d+$")
_TABLET_COLLECTION_KEYS = ("tablets", "arrival_tablets", "items", "records")


def _resolve_primary_repo_root(repo_root: Path) -> Path:
    """Resolve the primary repo root, following linked-worktree ``.git`` files."""
    root = repo_root.resolve()
    dot_git = root / ".git"
    if dot_git.is_file():
        try:
            content = dot_git.read_text(encoding="utf-8").strip()
        except OSError:
            return root
        if content.startswith("gitdir:"):
            gitdir_raw = content[len("gitdir:") :].strip()
            gitdir = Path(gitdir_raw)
            gitdir = (root / gitdir).resolve() if not gitdir.is_absolute() else gitdir.resolve()
            commondir_file = gitdir / "commondir"
            common_dir = gitdir
            if commondir_file.is_file():
                try:
                    c_raw = commondir_file.read_text(encoding="utf-8").strip()
                    c_path = Path(c_raw)
                    common_dir = (
                        (gitdir / c_path).resolve()
                        if not c_path.is_absolute()
                        else c_path.resolve()
                    )
                except OSError:
                    common_dir = gitdir
            if common_dir.name == ".git":
                return common_dir.parent
            if common_dir.parent.name == ".git":
                return common_dir.parent.parent
            if (
                common_dir.parent.name == "worktrees"
                and common_dir.parent.parent.name == ".git"
            ):
                return common_dir.parent.parent.parent
    return root


def _memory_scope_root(repo_root: Path) -> Path:
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        return Path(env_ops).resolve()
    return _resolve_primary_repo_root(repo_root)


def _resolve_living_cache_dir(repo_root: Path) -> Path:
    """Resolve the shared living issue cache directory without side effects."""
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        return Path(env_ops).resolve() / "github_living_cache"
    return _resolve_primary_repo_root(repo_root) / ".ops" / "github_living_cache"


def _canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


def _parse_timestamp(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _compute_age_and_stale(
    timestamp: float | None,
    *,
    explicit_stale: bool = False,
) -> tuple[float | None, bool]:
    if timestamp is None:
        return None, bool(explicit_stale)
    age = max(0.0, datetime.now(timezone.utc).timestamp() - timestamp)
    return round(age, 2), bool(explicit_stale or age > _MEMORY_STALE_AFTER_S)


def _safe_source_path(path: Path, roots: tuple[Path, ...]) -> str:
    resolved = path.resolve()
    for base in roots:
        try:
            return resolved.relative_to(base.resolve()).as_posix()
        except ValueError:
            continue
    return resolved.name


def _record_memory_read(
    scope_root: Path,
    uri: str,
    *,
    etag: str,
    missing: bool,
    stale: bool,
) -> dict[str, Any]:
    key = (str(scope_root), uri)
    with _ETAG_LOCK:
        state = _ETAG_STATE.setdefault(
            key,
            {"etag": "", "total_reads": 0, "etag_304_hits": 0},
        )
        state["total_reads"] += 1
        if missing:
            cache_status = "miss"
        elif stale:
            cache_status = "stale"
        elif etag and state.get("etag") == etag:
            cache_status = "hit_304"
            state["etag_304_hits"] += 1
        else:
            cache_status = "fresh"
            state["etag"] = etag

        total_reads = int(state["total_reads"])
        etag_304_hits = int(state["etag_304_hits"])
    hit_rate = round(etag_304_hits / total_reads, 4) if total_reads > 0 else 0.0
    return {
        "cache_status": cache_status,
        "etag_304_hits": etag_304_hits,
        "total_reads": total_reads,
        "etag_304_hit_rate": hit_rate,
    }


def reset_memory_sync_metrics() -> None:
    """Clear in-memory ETag 304 cache tracking state."""
    with _ETAG_LOCK:
        _ETAG_STATE.clear()


def get_memory_sync_metrics(repo_root: Path | None = None) -> dict[str, Any]:
    """Return aggregated ETag 304 metrics across tracked memory resources."""
    scope_filter = (
        str(_memory_scope_root(_resolve_repo_root(repo_root)))
        if repo_root is not None
        else None
    )
    with _ETAG_LOCK:
        entries = 0
        total_reads = 0
        etag_304_hits = 0
        for (scope_key, _uri), state in _ETAG_STATE.items():
            if scope_filter is not None and scope_key != scope_filter:
                continue
            entries += 1
            total_reads += int(state.get("total_reads", 0))
            etag_304_hits += int(state.get("etag_304_hits", 0))
    hit_rate = round(etag_304_hits / total_reads, 4) if total_reads > 0 else 0.0
    return {
        "entries": entries,
        "total_reads": total_reads,
        "etag_304_hits": etag_304_hits,
        "etag_304_hit_rate": hit_rate,
    }


def _read_json_lockless(path: Path) -> tuple[str, Any]:
    if not path.is_file():
        return "miss", None
    try:
        return "ok", json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return "corrupt", None


def _read_memory_issue(root: Path, raw_issue_num: str, uri: str) -> dict[str, Any]:
    if not _ISSUE_NUM_RE.match(raw_issue_num):
        raise MCPResourceError(f"Invalid issue resource URI: {uri}")
    num = int(raw_issue_num)
    primary_root = _resolve_primary_repo_root(root)
    scope_root = _memory_scope_root(root)
    cache_dir = _resolve_living_cache_dir(root)
    source_roots = (root, primary_root, cache_dir.parent)

    manifest_status, manifest_data = _read_json_lockless(cache_dir / "manifest.json")
    manifest_meta: dict[str, Any] = {}
    if manifest_status == "ok" and isinstance(manifest_data, dict):
        if "etag" in manifest_data:
            manifest_meta["manifest_etag"] = str(manifest_data.get("etag") or "")
        if "rate_limit_remaining" in manifest_data:
            manifest_meta["rate_limit_remaining"] = manifest_data.get(
                "rate_limit_remaining"
            )

    candidates: list[Path] = [cache_dir / "issues" / f"{num}.json"]
    if cache_dir.is_dir():
        candidates.extend(sorted(cache_dir.glob(f"*_issue_{num}.json")))
    candidates.append(cache_dir / f"issue_{num}.json")

    chosen: Path | None = next((p for p in candidates if p.is_file()), None)
    if chosen is None:
        metrics = _record_memory_read(
            scope_root, uri, etag="", missing=True, stale=False
        )
        return {
            "uri": uri,
            "resource_type": "issue",
            "issue_number": num,
            "found": False,
            "status": "not_found",
            "etag": "",
            **metrics,
            **manifest_meta,
            "message": f"Issue #{num} not found in living issue cache.",
        }

    read_status, data = _read_json_lockless(chosen)
    source = _safe_source_path(chosen, source_roots)
    if read_status != "ok" or not isinstance(data, dict):
        metrics = _record_memory_read(
            scope_root, uri, etag="", missing=True, stale=False
        )
        return {
            "uri": uri,
            "resource_type": "issue",
            "issue_number": num,
            "found": False,
            "status": "corrupt",
            "etag": "",
            "source": source,
            **metrics,
            **manifest_meta,
            "message": f"Cached issue #{num} is unreadable or corrupt JSON.",
        }

    entry = data["issue"] if isinstance(data.get("issue"), dict) else data
    fetched_at_utc = str(
        entry.get("fetched_at_utc") or data.get("fetched_at_utc") or ""
    )
    ts = _parse_timestamp(fetched_at_utc)
    if ts is None:
        ts = _parse_timestamp(data.get("cached_at"))
    explicit_stale = bool(data.get("stale", False) or entry.get("stale", False))
    cache_age_s, stale = _compute_age_and_stale(ts, explicit_stale=explicit_stale)

    etag = str(
        data.get("etag")
        or entry.get("etag")
        or entry.get("body_sha256")
        or _canonical_sha256(entry)
    )
    metrics = _record_memory_read(
        scope_root, uri, etag=etag, missing=False, stale=stale
    )

    labels = entry.get("labels")
    comments = entry.get("comments")
    return {
        "uri": uri,
        "resource_type": "issue",
        "issue_number": num,
        "found": True,
        "status": "ok",
        "etag": etag,
        **metrics,
        "stale": stale,
        "cache_age_s": cache_age_s,
        "source": source,
        "title": str(entry.get("title") or ""),
        "body": str(entry.get("body") or ""),
        "state": str(entry.get("state") or ""),
        "labels": labels if isinstance(labels, list) else [],
        "comments": comments if isinstance(comments, list) else [],
        "fetched_at_utc": fetched_at_utc,
        **manifest_meta,
    }


def _match_tablet_record(data: Any, tablet_id: str) -> dict[str, Any] | None:
    if isinstance(data, list):
        for item in data:
            if (
                isinstance(item, dict)
                and str(item.get("tablet_id") or item.get("id") or "") == tablet_id
            ):
                return item
        return None
    if isinstance(data, dict):
        if str(data.get("tablet_id") or data.get("id") or "") == tablet_id:
            return data
        for key in _TABLET_COLLECTION_KEYS:
            coll = data.get(key)
            if isinstance(coll, list):
                found = _match_tablet_record(coll, tablet_id)
                if found is not None:
                    return found
            elif isinstance(coll, dict):
                direct = coll.get(tablet_id)
                if isinstance(direct, dict):
                    return direct
                for item in coll.values():
                    if (
                        isinstance(item, dict)
                        and str(item.get("tablet_id") or item.get("id") or "")
                        == tablet_id
                    ):
                        return item
    return None


def _file_mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _read_memory_tablet(root: Path, raw_tablet_id: str, uri: str) -> dict[str, Any]:
    tablet_id = raw_tablet_id.strip()
    if (
        not tablet_id
        or ".." in tablet_id
        or "/" in tablet_id
        or "\\" in tablet_id
    ):
        raise MCPResourceError(f"Invalid tablet resource URI: {uri}")

    primary_root = _resolve_primary_repo_root(root)
    scope_root = _memory_scope_root(root)
    ops_dirs: list[Path] = []
    source_roots: list[Path] = [root, primary_root]
    for candidate in (root, primary_root):
        ops_p = candidate / ".ops"
        if ops_p not in ops_dirs:
            ops_dirs.append(ops_p)
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        env_ops_path = Path(env_ops).resolve()
        if env_ops_path not in ops_dirs:
            ops_dirs.append(env_ops_path)
        source_roots.append(env_ops_path.parent)
    source_roots_t = tuple(source_roots)

    matched_path: Path | None = None
    matched_record: dict[str, Any] | None = None
    matched_markdown: str | None = None

    for ops_dir in ops_dirs:
        compiled = ops_dir / "rsi" / "compiled_arrival_tablets.json"
        c_status, c_data = _read_json_lockless(compiled)
        if c_status == "ok":
            found = _match_tablet_record(c_data, tablet_id)
            if found is not None:
                matched_path = compiled
                matched_record = found
                break

        for subdir in ("arrival_tablets", "epistemic"):
            dpath = ops_dir / subdir
            if not dpath.is_dir():
                continue
            for jpath in sorted(dpath.glob("*.json")):
                j_status, j_data = _read_json_lockless(jpath)
                if j_status != "ok":
                    continue
                if jpath.stem == tablet_id and isinstance(j_data, dict):
                    matched_path = jpath
                    matched_record = j_data
                    break
                found = _match_tablet_record(j_data, tablet_id)
                if found is not None:
                    matched_path = jpath
                    matched_record = found
                    break
            if matched_record is not None:
                break
        if matched_record is not None:
            break

        if tablet_id in ("arrival_tablet", "default"):
            md_path = ops_dir / "arrival_tablet.md"
            if md_path.is_file():
                try:
                    matched_markdown = md_path.read_text(encoding="utf-8")
                    matched_path = md_path
                    break
                except (OSError, UnicodeDecodeError):
                    pass

    if matched_path is None:
        metrics = _record_memory_read(
            scope_root, uri, etag="", missing=True, stale=False
        )
        return {
            "uri": uri,
            "resource_type": "tablet",
            "tablet_id": raw_tablet_id,
            "found": False,
            "status": "not_found",
            "etag": "",
            **metrics,
            "message": f"Tablet '{raw_tablet_id}' not found.",
        }

    source = _safe_source_path(matched_path, source_roots_t)
    if matched_markdown is not None:
        etag = hashlib.sha256(
            matched_markdown.encode("utf-8", errors="replace")
        ).hexdigest()
        cache_age_s, stale = _compute_age_and_stale(_file_mtime(matched_path))
        metrics = _record_memory_read(
            scope_root, uri, etag=etag, missing=False, stale=stale
        )
        return {
            "uri": uri,
            "resource_type": "tablet",
            "tablet_id": raw_tablet_id,
            "found": True,
            "status": "ok",
            "etag": etag,
            **metrics,
            "stale": stale,
            "cache_age_s": cache_age_s,
            "source": source,
            "content": matched_markdown,
        }

    assert matched_record is not None
    ts = None
    for ts_key in ("fetched_at_utc", "updated_at", "compiled_at", "created_at"):
        ts = _parse_timestamp(matched_record.get(ts_key))
        if ts is not None:
            break
    if ts is None:
        ts = _file_mtime(matched_path)
    explicit_stale = bool(matched_record.get("stale", False))
    cache_age_s, stale = _compute_age_and_stale(ts, explicit_stale=explicit_stale)
    etag = str(matched_record.get("etag") or _canonical_sha256(matched_record))
    metrics = _record_memory_read(
        scope_root, uri, etag=etag, missing=False, stale=stale
    )
    return {
        "uri": uri,
        "resource_type": "tablet",
        "tablet_id": raw_tablet_id,
        "found": True,
        "status": "ok",
        "etag": etag,
        **metrics,
        "stale": stale,
        "cache_age_s": cache_age_s,
        "source": source,
        "tablet": matched_record,
    }


# ---------------------------------------------------------------------------
# MCP Resources
# ---------------------------------------------------------------------------

RESOURCE_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "uri": "fractalpus://status",
        "name": "status",
        "description": "Live repository and Fractalpus organism status summary.",
        "mimeType": "application/json",
    },
    {
        "uri": "fractalpus://capabilities",
        "name": "capabilities",
        "description": "Registered MCP tools, resource URIs, prompt names, and SmartScripts count.",
        "mimeType": "application/json",
    },
    {
        "uri": "fractalpus://smartscripts",
        "name": "smartscripts",
        "description": "Discovered SmartScripts from `.ops/smartscripts/` and optional registry.",
        "mimeType": "application/json",
    },
    {
        "uri": "fractalpus://mission",
        "name": "mission",
        "description": "Sanitized contents of `.ops/MISSION.json` if present.",
        "mimeType": "application/json",
    },
    {
        "uri": "fractalpus://memory/issue/{number}",
        "name": "memory_issue",
        "description": "Read-only, lockless Living Issue mirror cache entry by issue number.",
        "mimeType": "application/json",
    },
    {
        "uri": "fractalpus://memory/tablet/{id}",
        "name": "memory_tablet",
        "description": "Read-only, lockless arrival or epistemic tablet memory entry by id.",
        "mimeType": "application/json",
    },
)


def _load_prompt_vault(repo_root: Path) -> Any:
    """Best-effort loader for ``PromptVault(repo_root=...)``."""
    try:
        from fractalpus.prompts.vault import PromptVault

        return PromptVault(repo_root=repo_root)
    except Exception:
        return None


def _strip_prompt_prefix(name: str) -> str:
    """Strip optional ``@prompt:`` or ``prompt:`` prefix from a prompt name."""
    cleaned = name.strip()
    lower = cleaned.lower()
    if lower.startswith("@prompt:"):
        return cleaned[8:].strip()
    if lower.startswith("prompt:"):
        return cleaned[7:].strip()
    return cleaned


def list_resources(*, repo_root: Path | None = None) -> list[dict[str, Any]]:
    """Return the list of read-only MCP resource definitions (including PromptVault)."""
    items = [dict(item) for item in RESOURCE_DEFINITIONS]
    root = _resolve_repo_root(repo_root)
    vault = _load_prompt_vault(root)
    if vault is not None:
        try:
            for entry in vault.list_prompts():
                desc = getattr(entry, "summary", "") or f"PromptVault prompt ({getattr(entry, 'scope', 'vault')})."
                items.append(
                    {
                        "uri": f"prompt://{entry.name}",
                        "name": entry.name,
                        "description": sanitize_text(str(desc)),
                        "mimeType": "text/markdown",
                    }
                )
        except Exception:
            pass
    return items


def read_resource(uri: str, *, repo_root: Path | None = None) -> dict[str, Any]:
    """Read a read-only MCP resource by URI and return a sanitized MCP response."""
    root = _resolve_repo_root(repo_root)

    if uri.startswith("prompt://"):
        prompt_name = uri[len("prompt://") :].strip()
        if not prompt_name:
            raise MCPResourceError(f"Unknown MCP resource URI: {uri}")
        vault = _load_prompt_vault(root)
        entry = vault.get(prompt_name) if vault is not None else None
        if entry is None:
            raise MCPResourceError(f"Unknown MCP prompt resource: {uri}")
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "text/markdown",
                    "text": sanitize_text(str(getattr(entry, "content", "") or "")),
                }
            ]
        }

    if uri == "fractalpus://status":
        ops_dir = root / ".ops"
        mission_info = _read_mission_payload(root)
        tool_names = _discover_tool_names()
        payload: dict[str, Any] = {
            "git_branch": _get_git_branch(root),
            "ops_present": ops_dir.is_dir(),
            "mission_active": mission_info["active"],
            "tool_count": len(tool_names),
            "server_version": _get_server_version(),
        }
    elif uri == "fractalpus://capabilities":
        tool_names = _discover_tool_names()
        scripts = _discover_smartscripts(root)
        payload = {
            "tool_count": len(tool_names),
            "tools": tool_names,
            "resources": [r["uri"] for r in RESOURCE_DEFINITIONS],
            "prompts": [p["name"] for p in PROMPT_DEFINITIONS],
            "smartscripts_count": len(scripts),
        }
    elif uri == "fractalpus://smartscripts":
        scripts = _discover_smartscripts(root)
        payload = {
            "count": len(scripts),
            "smartscripts": scripts,
        }
    elif uri == "fractalpus://mission":
        payload = _read_mission_payload(root)
    elif uri.startswith("fractalpus://memory/issue/"):
        raw_issue_num = uri[len("fractalpus://memory/issue/") :]
        payload = _read_memory_issue(root, raw_issue_num, uri)
    elif uri.startswith("fractalpus://memory/tablet/"):
        raw_tablet_id = uri[len("fractalpus://memory/tablet/") :]
        payload = _read_memory_tablet(root, raw_tablet_id, uri)
    else:
        raise MCPResourceError(f"Unknown MCP resource URI: {uri}")

    sanitized = sanitize_payload(payload)
    return {
        "contents": [
            {
                "uri": uri,
                "mimeType": "application/json",
                "text": json.dumps(sanitized, indent=2, sort_keys=True),
            }
        ]
    }


# ---------------------------------------------------------------------------
# MCP Prompts
# ---------------------------------------------------------------------------

PROMPT_DEFINITIONS: tuple[dict[str, Any], ...] = ()


def list_prompts(*, repo_root: Path | None = None) -> list[dict[str, Any]]:
    """Return the list of reusable MCP prompt definitions (including PromptVault)."""
    items = [dict(item) for item in PROMPT_DEFINITIONS]
    root = _resolve_repo_root(repo_root)
    vault = _load_prompt_vault(root)
    if vault is not None:
        try:
            for entry in vault.list_prompts():
                desc = getattr(entry, "summary", "") or f"PromptVault prompt ({getattr(entry, 'scope', 'vault')})."
                items.append(
                    {
                        "name": entry.name,
                        "description": sanitize_text(str(desc)),
                        "arguments": [],
                    }
                )
        except Exception:
            pass
    return items


def get_prompt(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Render a reusable MCP prompt by name with strict sanitization."""
    del arguments
    root = _resolve_repo_root(repo_root)
    lookup_name = _strip_prompt_prefix(name)
    vault = _load_prompt_vault(root)
    entry = vault.get(lookup_name) if (vault is not None and lookup_name) else None
    if entry is None:
        raise MCPPromptError(f"Unknown MCP prompt name: {name}")
    description = getattr(entry, "summary", "") or f"PromptVault prompt: {entry.name}"
    prompt_text = str(getattr(entry, "content", "") or "")

    return {
        "description": sanitize_text(description),
        "messages": [
            {
                "role": "user",
                "content": {
                    "type": "text",
                    "text": sanitize_text(prompt_text),
                },
            }
        ],
    }


__all__ = [
    "PROMPT_DEFINITIONS",
    "RESOURCE_DEFINITIONS",
    "MCPPromptError",
    "MCPResourceError",
    "get_memory_sync_metrics",
    "get_prompt",
    "list_prompts",
    "list_resources",
    "read_resource",
    "reset_memory_sync_metrics",
    "sanitize_payload",
    "sanitize_text",
]
