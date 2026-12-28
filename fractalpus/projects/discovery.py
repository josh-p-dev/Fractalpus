"""Multi-project Antigravity discovery via documented ConversationService RPC."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

_PROJECT_ID_KEYS = ("projectId", "project_id")
_WORKSPACE_SINGLE_KEYS = (
    "workspaceRoot",
    "workspace_root",
    "workspace",
    "workspaceUri",
    "workspace_uri",
    "repoRoot",
    "repo_root",
    "cwd",
)
_WORKSPACE_LIST_KEYS = (
    "workspaces",
    "workspaceUris",
    "workspace_uris",
    "workspaceRoots",
    "workspace_roots",
)
_WORKSPACE_DICT_KEYS = (
    "root",
    "path",
    "uri",
    "workspaceRoot",
    "workspace_root",
    "workspaceUri",
    "workspace_uri",
)
_L0_TITLE_RE = re.compile(r"\[L0\]", re.IGNORECASE)
_L0_TAG_MARKERS = frozenset({"l0", "level:l0"})
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:(?:/|$)")


def _default_call_cs(method: str, payload: dict[str, Any]) -> Any:
    """Lazily load `org_bus.call_cs` only when a caller does not inject one."""
    from fractalpus._paths import load_plugin_script

    org_bus = load_plugin_script("org_bus")
    call_cs = getattr(org_bus, "call_cs", None)
    if not callable(call_cs):
        raise RuntimeError("org_bus.call_cs is unavailable")
    return call_cs(method, payload)


def normalize_workspace_path(raw: str | Path) -> str:
    """Normalize local paths and `file:///` URIs across Windows and POSIX.

    Examples:
      - `file:///C:/foo/bar/` -> `c:/foo/bar`
      - `file:///C%3A/Foo%20Bar` -> `c:/foo bar`
      - `C:\\foo\\bar\\` -> `c:/foo/bar`
      - `file:///home/user/repo/` -> `/home/user/repo`
      - `/home/user/repo/` -> `/home/user/repo`
    """
    text = str(raw or "").strip()
    if not text:
        return ""

    if text.lower().startswith("file://"):
        parsed = urlparse(text)
        netloc = unquote(parsed.netloc or "")
        path = unquote(parsed.path or "")
        if netloc and netloc.lower() != "localhost":
            if re.fullmatch(r"[A-Za-z]:", netloc):
                text = f"{netloc}{path}"
            else:
                text = f"//{netloc}{path}"
        else:
            text = path
        if re.match(r"^/[A-Za-z]:(?:/|$)", text):
            text = text[1:]

    text = text.replace("\\", "/")
    if re.match(r"^/[A-Za-z]:(?:/|$)", text):
        text = text[1:]

    # Collapse duplicate slashes except a leading UNC `//`.
    if text.startswith("//"):
        text = "//" + re.sub(r"/+", "/", text[2:])
    else:
        text = re.sub(r"/+", "/", text)

    if _WIN_DRIVE_RE.match(text):
        text = text.lower()
        if len(text) == 2:
            text = text + "/"
        elif len(text) > 3:
            text = text.rstrip("/")
    elif text != "/":
        text = text.rstrip("/")

    return text


def _extract_conv_id(conv: dict[str, Any]) -> str:
    return str(
        conv.get("conversationId")
        or conv.get("conversation_id")
        or conv.get("id")
        or ""
    ).strip()


def _extract_conv_fields(conv: dict[str, Any]) -> dict[str, Any]:
    ann = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
    state = conv.get("state") if isinstance(conv.get("state"), dict) else {}
    meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}

    title = str(
        ann.get("title")
        or state.get("summary")
        or conv.get("title")
        or conv.get("summary")
        or ""
    ).strip()
    raw_tags = ann.get("tags") if isinstance(ann.get("tags"), list) else meta.get("tags")
    tags = (
        [str(t).strip() for t in raw_tags if isinstance(t, str) and t.strip()]
        if isinstance(raw_tags, list)
        else []
    )
    pinned = bool(ann.get("pinned")) if "pinned" in ann else bool(conv.get("pinned"))
    archived = bool(ann.get("archived")) if "archived" in ann else bool(conv.get("archived"))
    if not archived:
        raw_state = conv.get("state")
        if isinstance(raw_state, str) and raw_state.strip().upper().removeprefix("RUN_STATE_") == "ARCHIVED":
            archived = True
        elif any(t.lower() == "archived" for t in tags):
            archived = True

    states = [
        str(source[key]).strip().upper().removeprefix("RUN_STATE_")
        for source in (state, conv, meta)
        for key in ("runState", "run_state")
        if source.get(key)
    ]
    run_state = "RUNNING" if "RUNNING" in states else (states[0] if states else "UNKNOWN")
    if run_state == "ARCHIVED":
        archived = True

    return {
        "title": title,
        "tags": tags,
        "pinned": pinned,
        "archived": archived,
        "run_state": run_state,
    }


def _extract_project_id(conv: dict[str, Any]) -> str:
    for source in (conv, conv.get("metadata"), conv.get("annotations"), conv.get("state")):
        if not isinstance(source, dict):
            continue
        for key in _PROJECT_ID_KEYS:
            value = str(source.get(key) or "").strip()
            if value:
                return value
    return ""


def _extract_workspaces(conv: dict[str, Any]) -> list[str]:
    workspaces: set[str] = set()
    for source in (conv, conv.get("metadata"), conv.get("annotations"), conv.get("state")):
        if not isinstance(source, dict):
            continue
        raw_items: list[Any] = [source.get(k) for k in _WORKSPACE_SINGLE_KEYS]
        for key in _WORKSPACE_LIST_KEYS:
            val = source.get(key)
            if isinstance(val, list):
                raw_items.extend(val)
        for item in raw_items:
            candidates = (
                [item.get(k) for k in _WORKSPACE_DICT_KEYS]
                if isinstance(item, dict)
                else [item]
            )
            for candidate in candidates:
                if isinstance(candidate, str) and candidate.strip():
                    norm = normalize_workspace_path(candidate)
                    if norm:
                        workspaces.add(norm)
    return sorted(workspaces)


def _is_active_l0_session(fields: dict[str, Any]) -> bool:
    if fields.get("archived"):
        return False
    if fields.get("pinned"):
        return True
    if _L0_TITLE_RE.search(str(fields.get("title") or "")):
        return True
    tags_lower = {str(t).strip().lower() for t in (fields.get("tags") or [])}
    return bool(tags_lower & _L0_TAG_MARKERS)


def build_discovery_guidance(repo_path: str | Path | None = None) -> list[str]:
    """Return actionable 1-step guidance when no project/conversation matches."""
    target = f" for '{repo_path}'" if repo_path is not None and str(repo_path).strip() else ""
    return [
        (
            f"No discoverable Antigravity project conversations were found{target}. "
            "Fix in 1 step using either option:"
        ),
        "(a) Open 1 conversation in that Antigravity project so ConversationService/ListConversations exposes it.",
        "(b) Pass an explicit --project-id <id> directly (e.g., fractalpus projects bootstrap --repo <path> --project-id <id>).",
    ]


def _resolve_target_workspace(repo_path: str | Path) -> str:
    raw = str(repo_path).strip()
    if raw.lower().startswith("file://"):
        return normalize_workspace_path(raw)
    try:
        resolved = Path(raw).expanduser().resolve()
        return normalize_workspace_path(resolved)
    except OSError:
        return normalize_workspace_path(raw)


def discover_projects(
    *,
    repo_path: str | Path | None = None,
    call_cs: Callable[[str, dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Discover Antigravity projects and active L0 sessions via ListConversations."""
    rpc = call_cs if call_cs is not None else _default_call_cs
    resp = rpc("ListConversations", {})
    raw_convs = (resp.get("conversations") or resp.get("items") or []) if isinstance(resp, dict) else []
    if not isinstance(raw_convs, list):
        raw_convs = []

    grouped: dict[str, dict[str, Any]] = {}
    total_conversations = 0

    for conv in raw_convs:
        if not isinstance(conv, dict):
            continue
        total_conversations += 1
        project_id = _extract_project_id(conv)
        if not project_id:
            continue

        entry = grouped.setdefault(
            project_id,
            {
                "project_id": project_id,
                "_workspaces": set(),
                "conversation_count": 0,
                "active_l0_sessions": [],
            },
        )
        entry["conversation_count"] += 1
        for ws in _extract_workspaces(conv):
            entry["_workspaces"].add(ws)

        fields = _extract_conv_fields(conv)
        if _is_active_l0_session(fields):
            entry["active_l0_sessions"].append(
                {
                    "conversation_id": _extract_conv_id(conv),
                    "title": fields["title"],
                    "pinned": fields["pinned"],
                    "run_state": fields["run_state"],
                    "tags": list(fields["tags"]),
                }
            )

    projects: list[dict[str, Any]] = []
    for pid in sorted(grouped):
        raw_entry = grouped[pid]
        projects.append(
            {
                "project_id": raw_entry["project_id"],
                "workspaces": sorted(raw_entry["_workspaces"]),
                "conversation_count": raw_entry["conversation_count"],
                "active_l0_sessions": raw_entry["active_l0_sessions"],
            }
        )

    matched_project: dict[str, Any] | None = None
    matched_project_id: str | None = None
    if repo_path is not None and str(repo_path).strip():
        target_ws = _resolve_target_workspace(repo_path)
        candidates = [p for p in projects if target_ws and target_ws in p["workspaces"]]
        if candidates:
            # Prefer projects with active L0 sessions, then more conversations, then project_id.
            candidates.sort(
                key=lambda p: (
                    -len(p["active_l0_sessions"]),
                    -int(p["conversation_count"]),
                    str(p["project_id"]),
                )
            )
            matched_project = candidates[0]
            matched_project_id = matched_project["project_id"]

    guidance: list[str] = []
    if not projects or (repo_path is not None and str(repo_path).strip() and matched_project is None):
        guidance = build_discovery_guidance(repo_path)

    return {
        "ok": True,
        "projects": projects,
        "total_conversations": total_conversations,
        "matched_project": matched_project,
        "matched_project_id": matched_project_id,
        "guidance": guidance,
    }


def resolve_project_id_for_repo(
    repo_path: str | Path,
    *,
    call_cs: Callable[[str, dict[str, Any]], Any] | None = None,
) -> str | None:
    """Resolve the Antigravity `project_id` matching `repo_path`, or None."""
    result = discover_projects(repo_path=repo_path, call_cs=call_cs)
    matched = result.get("matched_project_id")
    return str(matched).strip() if matched else None
