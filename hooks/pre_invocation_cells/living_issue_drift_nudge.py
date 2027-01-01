"""Drop-in PreInvocation cell: <2ms stat-only mid-shift living issue drift nudge.

Returns ``{}`` (0 injected tokens) when cached issue ``body_sha256`` is unchanged.
When ``body_sha256`` changes mid-shift, emits a single diff-only
``[LIVING ISSUE UPDATED]`` delta banner and updates its state to debounce.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

CELL_NAME = "living_issue_drift_nudge"
CELL_PRIORITY = 40

__all__ = [
    "CELL_NAME",
    "CELL_PRIORITY",
    "check_living_issue_drift",
    "run_cell",
]

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_DELTA_CHARS = 700
_MAX_SNAPSHOT_LINES = 80


def _safe_id(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return _SAFE_ID_RE.sub("_", text).strip("._-")[:96]


def _normalize_issue_num(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    s = str(raw).strip().lstrip("#")
    if not s.isdigit():
        return None
    val = int(s)
    return val if val > 0 else None


def _resolve_primary_repo_root(repo_root: Path) -> Path:
    dot_git = repo_root / ".git"
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if text.startswith("gitdir:"):
                raw = text[len("gitdir:") :].strip()
                gitdir = Path(raw)
                if not gitdir.is_absolute():
                    gitdir = (repo_root / gitdir).resolve()
                commondir_file = gitdir / "commondir"
                if commondir_file.is_file():
                    rel = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                    common = (gitdir / rel).resolve() if rel else gitdir
                    if common.name == ".git" and common.parent.is_dir():
                        return common.parent
        except OSError:
            pass
    return repo_root


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _resolve_binding(payload: dict[str, Any], repo_root: Path) -> tuple[str, int | None, int | None]:
    cid = str(
        payload.get("conversationId")
        or payload.get("conversation_id")
        or payload.get("session_id")
        or ""
    ).strip()
    epic = _normalize_issue_num(payload.get("epic_issue"))
    ticket = _normalize_issue_num(payload.get("ticket_issue"))

    art_dir = payload.get("artifactDirectoryPath") or payload.get("artifact_dir")
    sources: list[Path] = []
    if isinstance(art_dir, str) and art_dir.strip():
        sources.append(Path(art_dir.strip()) / "pcp_card.json")
    safe_cid = _safe_id(cid)
    if safe_cid:
        sources.append(repo_root / ".ops" / "shifts" / "active" / f"{safe_cid}.json")
        sources.append(repo_root / ".ops" / "shifts" / f"{safe_cid}.json")

    for src in sources:
        if epic and ticket:
            break
        card = _read_json(src)
        if not card:
            continue
        if not epic:
            epic = _normalize_issue_num(card.get("epic_issue"))
        if not ticket:
            ticket = _normalize_issue_num(card.get("ticket_issue"))

    return safe_cid or "default", epic, ticket


def _compute_diff_snippet(prev_lines: list[str], cur_body: str) -> str:
    cur_lines = cur_body.splitlines()
    diff_iter = difflib.unified_diff(
        prev_lines,
        cur_lines,
        fromfile="before",
        tofile="after",
        lineterm="",
        n=1,
    )
    delta_lines = [ln for ln in diff_iter if not ln.startswith(("---", "+++"))]
    if not delta_lines:
        return "body_sha256 changed (metadata/whitespace update)"
    snippet = "\n".join(delta_lines)
    if len(snippet) > _MAX_DELTA_CHARS:
        snippet = snippet[: _MAX_DELTA_CHARS - 3].rstrip() + "..."
    return snippet


def check_living_issue_drift(payload: dict[str, Any], repo_root: Path) -> str | None:
    """Return a diff-only ``[LIVING ISSUE UPDATED]`` message on mid-shift delta, else ``None``."""
    root = Path(repo_root)
    primary = _resolve_primary_repo_root(root)
    safe_cid, epic, ticket = _resolve_binding(payload, root)
    issue_num = ticket or epic
    if not issue_num:
        return None

    cache_path = root / ".ops" / "github_living_cache" / "issues" / f"{issue_num}.json"
    if not cache_path.is_file() and primary != root:
        cache_path = primary / ".ops" / "github_living_cache" / "issues" / f"{issue_num}.json"
    if not cache_path.is_file():
        return None

    try:
        st = cache_path.stat()
    except OSError:
        return None

    art_dir = payload.get("artifactDirectoryPath") or payload.get("artifact_dir")
    if isinstance(art_dir, str) and art_dir.strip():
        state_path = Path(art_dir.strip()) / ".living_issue_drift_state.json"
    else:
        state_path = primary / ".ops" / "github_living_cache" / ".drift_state" / f"{safe_cid}.json"

    state = _read_json(state_path)
    issue_key = str(issue_num)
    prev = state.get(issue_key) if isinstance(state.get(issue_key), dict) else {}
    prev_mtime = prev.get("mtime_ns")
    prev_size = prev.get("size")

    # O(1) stat fast-path: unchanged file -> zero read, zero tokens
    if prev_mtime == st.st_mtime_ns and prev_size == st.st_size and prev.get("body_sha256"):
        return None

    data = _read_json(cache_path)
    if not data:
        return None
    cur_body = str(data.get("body") or "")
    cur_sha = str(data.get("body_sha256") or "").strip() or hashlib.sha256(
        cur_body.encode("utf-8")
    ).hexdigest()

    prev_sha = str(prev.get("body_sha256") or "").strip()
    prev_lines = prev.get("body_lines") if isinstance(prev.get("body_lines"), list) else []

    state[issue_key] = {
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
        "body_sha256": cur_sha,
        "body_lines": cur_body.splitlines()[:_MAX_SNAPSHOT_LINES],
    }
    _write_json_atomic(state_path, state)

    # First observation records baseline silently (zero noise on turn 1).
    if not prev_sha or prev_sha == cur_sha:
        return None

    diff_snippet = _compute_diff_snippet([str(x) for x in prev_lines], cur_body)
    pointer = f".ops/github_living_cache/issues/{issue_num}.json"
    return (
        f"[LIVING ISSUE UPDATED] #{issue_num} body_sha256 changed "
        f"({prev_sha[:8]} -> {cur_sha[:8]}):\n{diff_snippet}\nPointer: {pointer}"
    )


def run_cell(payload: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """PreInvocation drop-in cell entrypoint."""
    msg = check_living_issue_drift(payload, Path(repo_root))
    if not msg:
        return {}
    return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}
