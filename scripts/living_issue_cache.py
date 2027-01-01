"""Pure-stdlib shared atomic Living Issue mirror cache and context packer.

Zero ``fractalpus.*`` imports (Python 3.11+ standard library only).
All linked git worktrees under the same repository resolve to a single shared
mirror cache directory at ``<primary_repo_root>/.ops/github_living_cache``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CACHE_SCHEMA = "github_living_cache.v1"
CACHE_RELPATH = Path(".ops") / "github_living_cache"
DEFAULT_STALE_AFTER_S = 900.0
MAX_STORED_COMMENTS = 10

LEVEL_BUDGETS: dict[str, int] = {
    "L0": 1600,
    "L1": 2000,
    "L2": 1800,
    "L3": 1000,
    "WORKER": 1000,
}

LEVEL_MAX_CEILINGS: dict[str, int] = {
    "L0": 3200,
    "L1": 2400,
    "L2": 1800,
    "L3": 1000,
    "WORKER": 1000,
}

ROLE_ALIASES: dict[str, str] = {
    "builder": "builder",
    "implementer": "builder",
    "dev": "builder",
    "verifier": "verifier",
    "skeptic": "verifier",
    "reviewer": "verifier",
    "qa": "verifier",
    "chief_of_staff": "chief_of_staff",
    "cos": "chief_of_staff",
    "ops": "chief_of_staff",
    "coordinator": "coordinator",
    "architect": "coordinator",
    "lead": "coordinator",
}

_SECTION_RE = re.compile(r"(?m)^(#{1,3})\s+(.+?)\s*$")
_TRANSITION_RE = re.compile(
    r"\b(moved|transitioned|status:|in-progress|in-review|claimed|reopened|closed|label(?:ed)?|assigned)\b",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc_iso(value: Any) -> float | None:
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


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f"{path.name}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> Path:
    encoded = (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    return _atomic_write_bytes(path, encoded)


def _read_json_safe(path: Path) -> tuple[str, dict[str, Any] | None]:
    if not path.is_file():
        return "miss", None
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return "corrupt", None
    if not isinstance(data, dict):
        return "corrupt", None
    return "ok", data


def _resolve_primary_repo_root(repo_root: str | Path) -> Path:
    root = Path(repo_root).resolve()
    dot_git = root / ".git"
    if dot_git.is_file():
        try:
            content = dot_git.read_text(encoding="utf-8").strip()
        except OSError:
            return root
        if content.startswith("gitdir:"):
            gitdir_raw = content[len("gitdir:") :].strip()
            gitdir = Path(gitdir_raw)
            if not gitdir.is_absolute():
                gitdir = (root / gitdir).resolve()
            else:
                gitdir = gitdir.resolve()
            commondir_file = gitdir / "commondir"
            common_dir = gitdir
            if commondir_file.is_file():
                try:
                    c_raw = commondir_file.read_text(encoding="utf-8").strip()
                    c_path = Path(c_raw)
                    common_dir = (gitdir / c_path).resolve() if not c_path.is_absolute() else c_path.resolve()
                except OSError:
                    common_dir = gitdir
            if common_dir.name == ".git":
                return common_dir.parent
            if common_dir.parent.name == ".git":
                return common_dir.parent.parent
            if common_dir.parent.name == "worktrees" and common_dir.parent.parent.name == ".git":
                return common_dir.parent.parent.parent
    return root


def resolve_living_cache_dir(repo_root: str | Path) -> Path:
    """Resolve the shared ``<primary_repo_root>/.ops/github_living_cache`` directory.

    Follows ``.git`` file ``gitdir:`` and ``commondir`` so linked worktrees
    always share one mirror cache.
    """
    return _resolve_primary_repo_root(repo_root) / CACHE_RELPATH


def _ensure_layout(cache_dir: Path) -> None:
    (cache_dir / "issues").mkdir(parents=True, exist_ok=True)
    (cache_dir / "epics").mkdir(parents=True, exist_ok=True)


def _issue_path(cache_dir: Path, issue_number: int) -> Path:
    return cache_dir / "issues" / f"{int(issue_number)}.json"


def _index_path(cache_dir: Path) -> Path:
    return cache_dir / "index.json"


def _manifest_path(cache_dir: Path) -> Path:
    return cache_dir / "manifest.json"


def read_manifest(repo_root: str | Path) -> dict[str, Any]:
    """Read ``manifest.json`` locklessly, returning defaults on miss/corrupt."""
    cache_dir = resolve_living_cache_dir(repo_root)
    status, data = _read_json_safe(_manifest_path(cache_dir))
    if status != "ok" or data is None:
        return {
            "schema": CACHE_SCHEMA,
            "etag": "",
            "rate_limit_remaining": None,
            "fetched_at_utc": "",
            "backoff_until_utc": "",
            "cache_status": status,
        }
    out = dict(data)
    out.setdefault("schema", CACHE_SCHEMA)
    out.setdefault("etag", "")
    out.setdefault("rate_limit_remaining", None)
    out.setdefault("fetched_at_utc", "")
    out.setdefault("backoff_until_utc", "")
    out["cache_status"] = "ok"
    return out


def write_manifest(repo_root: str | Path, payload: dict[str, Any]) -> Path:
    """Atomically write ``manifest.json``."""
    cache_dir = resolve_living_cache_dir(repo_root)
    _ensure_layout(cache_dir)
    record = dict(payload)
    record["schema"] = CACHE_SCHEMA
    record.pop("cache_status", None)
    return _atomic_write_json(_manifest_path(cache_dir), record)


def _age_and_stale(
    fetched_at_utc: str,
    *,
    explicit_stale: bool = False,
    stale_after_s: float = DEFAULT_STALE_AFTER_S,
) -> tuple[float | None, bool]:
    ts = _parse_utc_iso(fetched_at_utc)
    if ts is None:
        return None, bool(explicit_stale)
    age = max(0.0, datetime.now(timezone.utc).timestamp() - ts)
    return round(age, 2), bool(explicit_stale or age > stale_after_s)


_INDEX_SCHEMA = CACHE_SCHEMA
_IPC_ADDR_ENV = "FRACTALPUS_DIRECTORY_IPC_ADDR"
_IPC_PORT_ENV = "FRACTALPUS_DIRECTORY_IPC_PORT"
_IPC_TIMEOUT_S = 0.05


def _ipc_endpoint() -> tuple[str, int] | None:
    raw_addr = os.environ.get(_IPC_ADDR_ENV, "").strip()
    if raw_addr and ":" in raw_addr:
        host, _, port_str = raw_addr.rpartition(":")
        try:
            port = int(port_str)
        except ValueError:
            return None
        if host and port > 0:
            return (host, port)
    raw_port = os.environ.get(_IPC_PORT_ENV, "").strip()
    if raw_port:
        try:
            port = int(raw_port)
        except ValueError:
            return None
        if port > 0:
            return ("127.0.0.1", port)
    return None


def _ipc_call(payload: dict[str, Any]) -> dict[str, Any] | None:
    endpoint = _ipc_endpoint()
    if endpoint is None:
        return None
    host, port = endpoint
    try:
        wire = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with socket.create_connection((host, port), timeout=_IPC_TIMEOUT_S) as sock:
            sock.settimeout(_IPC_TIMEOUT_S)
            sock.sendall(wire)
            chunks: list[bytes] = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                nl = chunk.find(b"\n")
                if nl != -1:
                    chunks.append(chunk[:nl])
                    break
                chunks.append(chunk)
        raw = b"".join(chunks).decode("utf-8").strip()
        if not raw:
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def read_cached_issue(repo_root: str | Path, issue_number: int) -> dict[str, Any]:
    """Lockless atomic read of ``<cache_dir>/issues/<issue_number>.json``.

    Queries the resident directory IPC index first when configured and falls
    back seamlessly to lockless atomic disk reads. Readers NEVER acquire a lock.
    Corrupt/truncated JSON returns ``cache_status="corrupt"`` cleanly with zero
    exception.
    """
    num = int(issue_number)
    ipc_resp = _ipc_call({"op": "living_issue", "issue_number": num})
    if isinstance(ipc_resp, dict) and ipc_resp.get("ok") is True and isinstance(ipc_resp.get("issue"), dict):
        data = ipc_resp["issue"]
        body = str(data.get("body") or "")
        body_sha = str(data.get("body_sha256") or _sha256_text(body))
        fetched_at = str(data.get("fetched_at_utc") or "")
        comments = data.get("comments") if isinstance(data.get("comments"), list) else []
        explicit_stale = bool(data.get("stale", False))
        age_s, stale = _age_and_stale(fetched_at, explicit_stale=explicit_stale)
        return {
            "cache_status": "ok",
            "issue_number": int(data.get("issue_number", num)),
            "title": str(data.get("title") or ""),
            "body": body,
            "body_sha256": body_sha,
            "comments": comments,
            "fetched_at_utc": fetched_at,
            "stale": stale,
            "cache_age_s": age_s,
        }

    cache_dir = resolve_living_cache_dir(repo_root)
    path = _issue_path(cache_dir, num)
    status, data = _read_json_safe(path)
    if status != "ok" or data is None:
        return {
            "cache_status": status,
            "issue_number": num,
            "title": "",
            "body": "",
            "body_sha256": "",
            "comments": [],
            "fetched_at_utc": "",
            "stale": status == "ok",
            "cache_age_s": None,
        }
    body = str(data.get("body") or "")
    body_sha = str(data.get("body_sha256") or _sha256_text(body))
    fetched_at = str(data.get("fetched_at_utc") or "")
    comments = data.get("comments") if isinstance(data.get("comments"), list) else []
    explicit_stale = bool(data.get("stale", False))
    age_s, stale = _age_and_stale(fetched_at, explicit_stale=explicit_stale)
    return {
        "cache_status": "ok",
        "issue_number": int(data.get("issue_number", num)),
        "title": str(data.get("title") or ""),
        "body": body,
        "body_sha256": body_sha,
        "comments": comments,
        "fetched_at_utc": fetched_at,
        "stale": stale,
        "cache_age_s": age_s,
    }


def write_cached_issue(
    repo_root: str | Path,
    issue_number: int,
    payload: dict[str, Any],
) -> Path:
    """Atomically write ``issues/<issue_number>.json`` and update ``index.json``."""
    num = int(issue_number)
    cache_dir = resolve_living_cache_dir(repo_root)
    _ensure_layout(cache_dir)

    body = str(payload.get("body") or "")
    title = str(payload.get("title") or "")
    raw_comments = payload.get("comments") if isinstance(payload.get("comments"), list) else []
    comments = raw_comments[-MAX_STORED_COMMENTS:]
    fetched_at = str(payload.get("fetched_at_utc") or _utc_now_iso())
    body_sha = str(payload.get("body_sha256") or _sha256_text(body))

    record: dict[str, Any] = {
        "issue_number": num,
        "title": title,
        "body": body,
        "body_sha256": body_sha,
        "comments": comments,
        "fetched_at_utc": fetched_at,
        "stale": bool(payload.get("stale", False)),
    }
    for extra_key in ("labels", "state", "updated_at", "url", "depends_on", "blocks", "owned_globs"):
        if extra_key in payload:
            record[extra_key] = payload[extra_key]

    out_path = _atomic_write_json(_issue_path(cache_dir, num), record)

    # Update index.json atomically for O(1) title lookups.
    idx_status, idx_data = _read_json_safe(_index_path(cache_dir))
    index_obj: dict[str, Any] = idx_data if (idx_status == "ok" and idx_data is not None) else {}
    issues_map = index_obj.get("issues")
    if not isinstance(issues_map, dict):
        issues_map = {}
    issues_map[str(num)] = {
        "title": title,
        "body_sha256": body_sha,
        "fetched_at_utc": fetched_at,
        "stale": bool(payload.get("stale", False)),
    }
    index_obj["schema"] = CACHE_SCHEMA
    index_obj["issues"] = issues_map
    index_obj["updated_at_utc"] = _utc_now_iso()
    _atomic_write_json(_index_path(cache_dir), index_obj)
    _ipc_call({"op": "invalidate", "kind": "living_issue", "issue_number": num, "issue": record})

    return out_path


def get_cached_issue_title(repo_root: str | Path, issue_number: int) -> str:
    """Fast O(1) title lookup from IPC / ``index.json`` with fallback to ``issues/<N>.json``."""
    num = int(issue_number)
    ipc_resp = _ipc_call({"op": "living_issue_title", "issue_number": num})
    if isinstance(ipc_resp, dict) and ipc_resp.get("ok") is True and isinstance(ipc_resp.get("title"), str):
        return ipc_resp["title"]
    cache_dir = resolve_living_cache_dir(repo_root)
    idx_status, idx_data = _read_json_safe(_index_path(cache_dir))
    if idx_status == "ok" and idx_data is not None:
        issues_map = idx_data.get("issues")
        if isinstance(issues_map, dict):
            entry = issues_map.get(str(num))
            if isinstance(entry, dict) and isinstance(entry.get("title"), str):
                return entry["title"]
    cached = read_cached_issue(repo_root, num)
    if cached["cache_status"] == "ok":
        return cached["title"]
    return ""


def _parse_markdown_sections(body: str) -> list[tuple[str, str]]:
    """Split markdown into ``(heading, content)`` pairs preserving section boundaries."""
    if not body or not body.strip():
        return []
    matches = list(_SECTION_RE.finditer(body))
    if not matches:
        return [("Summary", body.strip())]
    sections: list[tuple[str, str]] = []
    if matches[0].start() > 0:
        preamble = body[: matches[0].start()].strip()
        if preamble:
            sections.append(("Summary", preamble))
    for i, m in enumerate(matches):
        heading = m.group(2).strip()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        content = body[start:end].strip()
        sections.append((heading, content))
    return sections


def compute_issue_delta(old_body: str, new_body: str) -> dict[str, Any]:
    """Compute section-level drift between two issue body revisions."""
    old_map = {h: c for h, c in _parse_markdown_sections(old_body)}
    new_map = {h: c for h, c in _parse_markdown_sections(new_body)}
    added = sorted(set(new_map) - set(old_map))
    removed = sorted(set(old_map) - set(new_map))
    changed = sorted(h for h in (set(old_map) & set(new_map)) if old_map[h] != new_map[h])
    return {
        "has_delta": bool(added or removed or changed),
        "old_sha256": _sha256_text(old_body),
        "new_sha256": _sha256_text(new_body),
        "added_sections": added,
        "removed_sections": removed,
        "changed_sections": changed,
    }


def _close_dangling_fence(text: str) -> str:
    if text.count("```") % 2 == 1:
        return text.rstrip() + "\n```"
    return text


def _normalize_role(level: str, role: str | None) -> str:
    if role:
        return ROLE_ALIASES.get(role.strip().lower(), role.strip().lower())
    return "coordinator" if level.upper() in ("L0", "L1") else "builder"


def _section_priority(heading: str, role: str) -> int:
    h = heading.lower()
    if "acceptance" in h or "behavioral" in h or "criteria" in h:
        return 100
    if role == "verifier":
        if "falsif" in h or "adversarial" in h:
            return 95
        if "honesty" in h or "tier" in h:
            return 90
        return 20
    if role == "chief_of_staff":
        if "proof" in h or "maturity" in h or "drift" in h or "linked" in h:
            return 90
        return 15
    if role == "coordinator":
        if "north star" in h or "risk" in h or "drift" in h or "decision" in h or "depend" in h:
            return 90
        return 30
    # builder (default)
    if "invariant" in h or "owned" in h or "glob" in h:
        return 92
    if "rejected" in h or "alternative" in h:
        return 85
    if "user story" in h or "summary" in h:
        return 75
    return 40


def _collapse_comments(
    comments: list[Any],
    owned_globs: list[str] | None,
    allow_raw: bool,
) -> str:
    if not comments:
        return ""
    transitions = 0
    kept: list[str] = []
    globs_norm = [g.lower().strip("*./") for g in (owned_globs or []) if g.strip("*./")]
    for c in comments:
        text = str(c.get("body", "") if isinstance(c, dict) else c).strip()
        if not text:
            continue
        if _TRANSITION_RE.search(text) and len(text) < 240:
            transitions += 1
            continue
        if not allow_raw:
            continue
        if globs_norm and not any(tok in text.lower() for tok in globs_norm):
            continue
        kept.append(text.splitlines()[0][:140])
    parts: list[str] = []
    if transitions:
        parts.append(f"transitions={transitions}")
    if kept:
        parts.append("notes=" + " | ".join(kept[:3]))
    return "; ".join(parts)


def _format_stale_tag(age_s: float | None) -> str:
    if age_s is None:
        return "[STALE age=unknown]"
    if age_s >= 3600:
        return f"[STALE age={age_s / 3600:.1f}h]"
    if age_s >= 60:
        return f"[STALE age={age_s / 60:.1f}m]"
    return f"[STALE age={age_s:.0f}s]"


def _compact_sections(
    sections: list[tuple[str, str]],
    role: str,
    available_chars: int,
) -> str:
    if available_chars <= 0 or not sections:
        return ""
    ranked = sorted(
        enumerate(sections),
        key=lambda item: (-_section_priority(item[1][0], role), item[0]),
    )
    chosen: list[str] = []
    used = 0
    for _, (heading, content) in ranked:
        if not content:
            continue
        block = f"## {heading}\n{content}"
        if used + len(block) + (2 if chosen else 0) <= available_chars:
            chosen.append(block)
            used += len(block) + (2 if chosen else 0)
            continue
        # For high-priority Acceptance sections, keep whole lines without cutting mid-word.
        if "acceptance" in heading.lower() or "criteria" in heading.lower():
            rem = available_chars - used - len(f"## {heading}\n") - (2 if chosen else 0)
            if rem > 20:
                lines: list[str] = []
                line_used = 0
                for line in content.splitlines():
                    extra = len(line) + (1 if lines else 0)
                    if line_used + extra > rem:
                        break
                    lines.append(line)
                    line_used += extra
                if lines:
                    chosen.append(f"## {heading}\n" + "\n".join(lines))
                    used = available_chars
                    break
    return _close_dangling_fence("\n\n".join(chosen))


def pack_living_issue_context(
    repo_root: str | Path,
    level: str = "L2",
    epic_issue: int | None = None,
    ticket_issue: int | None = None,
    *,
    role: str | None = None,
    owned_globs: list[str] | None = None,
    max_chars: int | None = None,
    existing_digest: str | None = None,
) -> dict[str, Any]:
    """Pack a role- and level-tailored Living Issue context card within tier budget."""
    lvl = level.strip().upper()
    norm_role = _normalize_role(lvl, role)
    default_budget = LEVEL_BUDGETS.get(lvl, 1800)
    ceiling = LEVEL_MAX_CEILINGS.get(lvl, default_budget)
    budget = min(int(max_chars), ceiling) if max_chars is not None else default_budget
    allow_raw_comments = lvl not in ("L0", "L3", "WORKER")

    target_issue = ticket_issue if ticket_issue is not None else epic_issue
    pointer_path = (
        f".ops/github_living_cache/issues/{int(target_issue)}.json"
        if target_issue is not None
        else ".ops/github_living_cache/manifest.json"
    )

    if target_issue is None:
        return {
            "text": "",
            "digest_sha256": _sha256_text(""),
            "cache_status": "miss",
            "stale": False,
            "cache_age_s": None,
            "char_count": 0,
            "budget_chars": budget,
            "deduplicated": False,
            "epic_issue": epic_issue,
            "ticket_issue": ticket_issue,
            "role": norm_role,
            "pointer_path": pointer_path,
        }

    cached = read_cached_issue(repo_root, target_issue)
    if cached["cache_status"] != "ok":
        return {
            "text": "",
            "digest_sha256": _sha256_text(f"{cached['cache_status']}:{target_issue}"),
            "cache_status": cached["cache_status"],
            "stale": False,
            "cache_age_s": None,
            "char_count": 0,
            "budget_chars": budget,
            "deduplicated": False,
            "epic_issue": epic_issue,
            "ticket_issue": ticket_issue,
            "role": norm_role,
            "pointer_path": pointer_path,
        }

    stale = bool(cached["stale"])
    age_s = cached["cache_age_s"]
    header_parts = [f"[LIVING #{cached['issue_number']} | {lvl}/{norm_role}]"]
    if cached["title"]:
        header_parts.append(cached["title"])
    if stale:
        header_parts.append(_format_stale_tag(age_s))
    header = " ".join(header_parts)

    footer_lines: list[str] = []
    comment_summary = _collapse_comments(cached["comments"], owned_globs, allow_raw_comments)
    if comment_summary:
        footer_lines.append(f"comments: {comment_summary}")
    footer_lines.append(f"ref: {pointer_path}")
    footer = "\n".join(footer_lines)

    overhead = len(header) + len(footer) + 4
    body_budget = max(0, budget - overhead)
    sections = _parse_markdown_sections(cached["body"])
    body_text = _compact_sections(sections, norm_role, body_budget)

    pieces = [header]
    if body_text:
        pieces.append(body_text)
    pieces.append(footer)
    text = _close_dangling_fence("\n\n".join(pieces))
    if len(text) > budget:
        # Preserve header + footer + acceptance slice cleanly within ceiling.
        text = _close_dangling_fence(f"{header}\n\n{footer}"[:budget])

    digest = _sha256_text(text)
    if existing_digest and existing_digest == digest:
        return {
            "text": "",
            "digest_sha256": digest,
            "cache_status": "deduped",
            "stale": stale,
            "cache_age_s": age_s,
            "char_count": 0,
            "budget_chars": budget,
            "deduplicated": True,
            "epic_issue": epic_issue,
            "ticket_issue": ticket_issue,
            "role": norm_role,
            "pointer_path": pointer_path,
        }

    return {
        "text": text,
        "digest_sha256": digest,
        "cache_status": "ok",
        "stale": stale,
        "cache_age_s": age_s,
        "char_count": len(text),
        "budget_chars": budget,
        "deduplicated": False,
        "epic_issue": epic_issue,
        "ticket_issue": ticket_issue,
        "role": norm_role,
        "pointer_path": pointer_path,
    }


__all__ = [
    "CACHE_RELPATH",
    "CACHE_SCHEMA",
    "LEVEL_BUDGETS",
    "compute_issue_delta",
    "get_cached_issue_title",
    "pack_living_issue_context",
    "read_cached_issue",
    "read_manifest",
    "resolve_living_cache_dir",
    "write_cached_issue",
    "write_manifest",
]
