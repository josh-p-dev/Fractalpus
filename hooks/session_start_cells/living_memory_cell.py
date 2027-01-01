"""Pure-stdlib Living GitHub Memory cell for SessionStart and compaction hooks.

Zero top-level ``fractalpus.*`` imports, zero subprocesses, zero HTTP calls.
Tries ``scripts/living_issue_cache.py`` (BV-1) when present, and falls back
cleanly to a minimal inline pure-stdlib reader/packer for
``<primary_repo_root>/.ops/github_living_cache/issues/<N>.json``.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent.parent / "scripts"
_CACHE_REL = Path(".ops") / "github_living_cache" / "issues"
_BV1_MODULE_CACHE: dict[str, Any] = {}

_LEVEL_BUDGETS: dict[str, int] = {
    "L0": 1200,
    "L1": 1200,
    "L2": 1500,
    "L3": 1800,
    "WORKER": 1800,
}

_MIN_CARD_CHARS = 600
_MAX_CARD_CHARS = 1800

_ROLE_SECTIONS: dict[str, tuple[str, ...]] = {
    "builder": (
        "user story",
        "architectural invariants",
        "rejected alternatives",
        "owned globs",
        "behavioral acceptance",
        "acceptance criteria",
        "acceptance",
    ),
    "verifier": (
        "behavioral acceptance",
        "acceptance criteria",
        "adversarial falsification",
        "falsification",
        "honesty ladder",
    ),
    "skeptic": (
        "behavioral acceptance",
        "acceptance criteria",
        "adversarial falsification",
        "falsification",
        "honesty ladder",
    ),
    "chief_of_staff": (
        "acceptance proof",
        "maturity stage",
        "drift check",
        "linked issues",
    ),
    "coordinator": (
        "north star",
        "active risks",
        "drift alarms",
        "decision log",
        "cross-issue dependencies",
        "dependencies",
    ),
    "architect": (
        "north star",
        "active risks",
        "drift alarms",
        "decision log",
        "cross-issue dependencies",
        "dependencies",
    ),
}

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)


def _normalize_issue_number(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    text = str(raw).strip().lstrip("#")
    if not text.isdigit():
        return None
    val = int(text)
    return val if val > 0 else None


def _normalize_level(raw: Any) -> str:
    text = str(raw or "L2").strip().upper()
    if text in _LEVEL_BUDGETS:
        return text
    return "L2"


def _normalize_role(raw: Any) -> str:
    text = str(raw or "").strip().lower().replace("-", "_")
    if text in _ROLE_SECTIONS:
        return text
    if "verif" in text:
        return "verifier"
    if "skeptic" in text:
        return "skeptic"
    if "chief" in text or text == "cos" or "merge" in text:
        return "chief_of_staff"
    if "arch" in text:
        return "architect"
    if "coord" in text or text in {"l0", "l1", "l2"}:
        return "coordinator"
    return "builder"


def _load_bv1_cache_module() -> Any | None:
    """Lazy-load ``scripts/living_issue_cache.py`` when available on disk."""
    script_path = _SCRIPTS_DIR / "living_issue_cache.py"
    if not script_path.is_file():
        return None
    key = str(script_path.resolve())
    cached = _BV1_MODULE_CACHE.get(key)
    if cached is not None:
        return cached
    existing = sys.modules.get("living_issue_cache")
    if existing is not None:
        _BV1_MODULE_CACHE[key] = existing
        return existing
    try:
        spec = importlib.util.spec_from_file_location("living_issue_cache", key)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["living_issue_cache"] = mod
        spec.loader.exec_module(mod)
        _BV1_MODULE_CACHE[key] = mod
        return mod
    except (OSError, ImportError, SyntaxError, ValueError, RuntimeError):
        sys.modules.pop("living_issue_cache", None)
        return None


def resolve_primary_repo_root(repo_root: Path | str) -> Path:
    """Resolve primary repo root across normal repos and linked git worktrees."""
    root = Path(repo_root)
    dot_git = root / ".git"
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if text.startswith("gitdir:"):
                raw_gitdir = text[len("gitdir:") :].strip()
                gitdir = Path(raw_gitdir)
                if not gitdir.is_absolute():
                    gitdir = (root / gitdir).resolve()
                commondir_file = gitdir / "commondir"
                if commondir_file.is_file():
                    rel = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                    common = (gitdir / rel).resolve() if rel else gitdir
                    if common.name == ".git" and common.parent.is_dir():
                        return common.parent
        except OSError:
            pass
    return root


def resolve_living_cache_dir(repo_root: Path | str) -> Path:
    """Return ``<primary_repo_root>/.ops/github_living_cache/issues`` (delegates to BV-1 if present)."""
    bv1 = _load_bv1_cache_module()
    if bv1 is not None:
        fn = getattr(bv1, "resolve_living_cache_dir", None)
        if callable(fn):
            try:
                return Path(fn(Path(repo_root)))
            except (TypeError, ValueError, OSError):
                pass
    return resolve_primary_repo_root(repo_root) / _CACHE_REL


def _read_cached_issue_inline(repo_root: Path | str, issue_number: int) -> dict[str, Any]:
    num = _normalize_issue_number(issue_number)
    if num is None:
        return {}
    root = Path(repo_root)
    candidates = [root / _CACHE_REL / f"{num}.json"]
    primary = resolve_primary_repo_root(root)
    if primary != root:
        candidates.append(primary / _CACHE_REL / f"{num}.json")
    for path in candidates:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return {}


def read_cached_issue(repo_root: Path | str, issue_number: int) -> dict[str, Any]:
    """Read a cached living issue dict, offline and lock-free."""
    bv1 = _load_bv1_cache_module()
    if bv1 is not None:
        fn = getattr(bv1, "read_cached_issue", None)
        if callable(fn):
            try:
                res = fn(Path(repo_root), issue_number)
                if isinstance(res, dict) and res:
                    return res
            except (TypeError, ValueError, OSError):
                pass
    return _read_cached_issue_inline(repo_root, issue_number)


def get_cached_issue_title(repo_root: Path | str, issue_number: int) -> str:
    """Return the cached 1-line issue title, or ``''`` on miss."""
    bv1 = _load_bv1_cache_module()
    if bv1 is not None:
        fn = getattr(bv1, "get_cached_issue_title", None)
        if callable(fn):
            try:
                title = str(fn(Path(repo_root), issue_number) or "").strip()
                if title:
                    return " ".join(title.splitlines()).strip()
            except (TypeError, ValueError, OSError):
                pass
    data = _read_cached_issue_inline(repo_root, issue_number)
    title = str(data.get("title") or "").strip()
    return " ".join(title.splitlines()).strip() if title else ""


def _parse_markdown_sections(body: str) -> list[tuple[str, str]]:
    """Split markdown body into ``(heading_lower, section_text)`` pairs."""
    if not body.strip():
        return []
    matches = list(_HEADING_RE.finditer(body))
    if not matches:
        return [("", body.strip())]
    sections: list[tuple[str, str]] = []
    if matches[0].start() > 0:
        preamble = body[: matches[0].start()].strip()
        if preamble:
            sections.append(("summary", preamble))
    for idx, m in enumerate(matches):
        heading = m.group(2).strip()
        start = m.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        chunk = body[start:end].strip()
        sections.append((heading.lower(), chunk))
    return sections


def _filter_role_sections(body: str, role_key: str) -> str:
    """Extract only sections relevant to ``role_key`` (structured section boundary)."""
    wanted = _ROLE_SECTIONS.get(role_key, _ROLE_SECTIONS["builder"])
    sections = _parse_markdown_sections(body)
    if not sections:
        return ""
    picked: list[str] = []
    for heading_lower, chunk in sections:
        if any(key in heading_lower for key in wanted):
            picked.append(chunk)
    if picked:
        return "\n".join(picked)
    # Fallback: first section only (bounded summary), never dump full unrelated body.
    return sections[0][1]


def _filter_intersecting_items(
    items: Any,
    owned_globs: list[str] | None,
    *,
    is_comment: bool = False,
) -> list[str]:
    """Intersection-only filter for sibling issues or comments."""
    if not isinstance(items, list) or not items:
        return []
    norm_globs = [str(g).strip().lower() for g in (owned_globs or []) if str(g).strip()]
    out: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("relation") or item.get("kind") or "").lower()
        body_text = str(item.get("body") or item.get("title") or "").strip()
        item_globs = [str(g).strip().lower() for g in (item.get("owned_globs") or []) if str(g).strip()]
        intersects_relation = rel in {"depends_on", "blocks", "blocked_by", "linked"}
        intersects_glob = bool(norm_globs) and (
            any(g in body_text.lower() for g in norm_globs)
            or bool(set(norm_globs).intersection(item_globs))
        )
        if intersects_relation or intersects_glob:
            if is_comment:
                snippet = " ".join(body_text.splitlines())[:160]
                if snippet:
                    out.append(f"- Comment: {snippet}")
            else:
                num = _normalize_issue_number(item.get("number") or item.get("issue"))
                title = " ".join(str(item.get("title") or "").splitlines())[:100]
                if num:
                    out.append(f"- #{num} ({rel or 'related'}): {title}")
    return out[:3]


def _truncate_at_boundary(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    if budget <= 16:
        return text[:budget]
    cut = text[: budget - 3]
    nl = cut.rfind("\n")
    if nl >= budget // 2:
        return cut[:nl].rstrip() + "\n..."
    sp = cut.rfind(" ")
    if sp >= budget // 2:
        return cut[:sp].rstrip() + "..."
    return cut.rstrip() + "..."


def _pack_inline(
    repo_root: Path,
    *,
    level: str,
    epic_issue: int | None,
    ticket_issue: int | None,
    max_chars: int | None,
    existing_digest: str | None,
    role: str | None,
    owned_globs: list[str] | None,
) -> dict[str, Any]:
    level_key = _normalize_level(level)
    role_key = _normalize_role(role or ("coordinator" if level_key in {"L0", "L1"} else "builder"))
    default_budget = _LEVEL_BUDGETS.get(level_key, 1500)
    if max_chars is None:
        budget = max(_MIN_CARD_CHARS, min(_MAX_CARD_CHARS, default_budget))
    else:
        budget = max(120, int(max_chars))

    primary_num = _normalize_issue_number(ticket_issue) or _normalize_issue_number(epic_issue)
    epic_num = _normalize_issue_number(epic_issue)
    if primary_num is None:
        return {
            "text": "",
            "digest_sha256": "",
            "cache_status": "unbound",
            "stale": False,
            "cache_age_s": None,
            "char_count": 0,
            "budget_chars": budget,
            "deduplicated": False,
        }

    data = _read_cached_issue_inline(repo_root, primary_num)
    if not data:
        return {
            "text": "",
            "digest_sha256": "",
            "cache_status": "miss",
            "stale": False,
            "cache_age_s": None,
            "char_count": 0,
            "budget_chars": budget,
            "deduplicated": False,
        }

    title = " ".join(str(data.get("title") or "").splitlines()).strip()
    body = str(data.get("body") or "")
    rel_pointer = f".ops/github_living_cache/issues/{primary_num}.json"
    header = f"[LIVING ISSUE CONTEXT | #{primary_num}"
    if epic_num and epic_num != primary_num:
        header += f" | epic=#{epic_num}"
    header += f" | level={level_key} | role={role_key}]"
    if title:
        header += f"\nTitle: {title}"

    projected = _filter_role_sections(body, role_key)
    extras: list[str] = []
    if owned_globs:
        globs_str = ", ".join(str(g).strip() for g in owned_globs if str(g).strip())
        if globs_str and "owned globs" not in projected.lower():
            extras.append(f"Owned Globs: {globs_str}")
    extras.extend(_filter_intersecting_items(data.get("siblings"), owned_globs, is_comment=False))
    extras.extend(_filter_intersecting_items(data.get("comments"), owned_globs, is_comment=True))

    footer = f"Pointer: {rel_pointer}"
    middle_parts = [p for p in (projected, "\n".join(extras)) if p.strip()]
    middle = "\n".join(middle_parts).strip()

    overhead = len(header) + len(footer) + 2
    avail = max(0, budget - overhead)
    if middle and avail > 20:
        clipped_middle = _truncate_at_boundary(middle, avail)
        full_text = f"{header}\n{clipped_middle}\n{footer}"
    else:
        full_text = f"{header}\n{footer}"
    if len(full_text) > budget:
        full_text = _truncate_at_boundary(full_text, budget)

    digest = hashlib.sha256(full_text.encode("utf-8")).hexdigest()
    if existing_digest and existing_digest == digest:
        return {
            "text": "",
            "digest_sha256": digest,
            "cache_status": "hit",
            "stale": bool(data.get("stale", False)),
            "cache_age_s": data.get("cache_age_s"),
            "char_count": 0,
            "budget_chars": budget,
            "deduplicated": True,
        }

    return {
        "text": full_text,
        "digest_sha256": digest,
        "cache_status": "hit",
        "stale": bool(data.get("stale", False)),
        "cache_age_s": data.get("cache_age_s"),
        "char_count": len(full_text),
        "budget_chars": budget,
        "deduplicated": False,
    }


def pack_living_issue_context(
    repo_root: Path | str,
    level: str = "L2",
    epic_issue: int | None = None,
    ticket_issue: int | None = None,
    *,
    max_chars: int | None = None,
    existing_digest: str | None = None,
    role: str | None = None,
    owned_globs: list[str] | None = None,
) -> dict[str, Any]:
    """Pack a role- and level-scoped living issue card with progressive disclosure pointer."""
    bv1 = _load_bv1_cache_module()
    if bv1 is not None:
        fn = getattr(bv1, "pack_living_issue_context", None)
        if callable(fn):
            try:
                res = fn(
                    Path(repo_root),
                    level=level,
                    epic_issue=epic_issue,
                    ticket_issue=ticket_issue,
                    max_chars=max_chars,
                    existing_digest=existing_digest,
                    role=role,
                    owned_globs=owned_globs,
                )
                if isinstance(res, dict):
                    return res
            except TypeError:
                pass
            except (ValueError, OSError, RuntimeError):
                pass
    return _pack_inline(
        Path(repo_root),
        level=level,
        epic_issue=epic_issue,
        ticket_issue=ticket_issue,
        max_chars=max_chars,
        existing_digest=existing_digest,
        role=role,
        owned_globs=owned_globs,
    )


def format_living_memory_banner(
    repo_root: Path | str,
    *,
    level: str = "L2",
    epic_issue: int | None = None,
    ticket_issue: int | None = None,
    role: str | None = None,
    owned_globs: list[str] | None = None,
    max_chars: int | None = None,
    existing_digest: str | None = None,
) -> str:
    """Return formatted living issue context banner, or ``''`` on miss/dedup."""
    packed = pack_living_issue_context(
        repo_root,
        level=level,
        epic_issue=epic_issue,
        ticket_issue=ticket_issue,
        max_chars=max_chars,
        existing_digest=existing_digest,
        role=role,
        owned_globs=owned_globs,
    )
    return str(packed.get("text") or "").strip()
