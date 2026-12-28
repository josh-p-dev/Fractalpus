"""Drop-in local prompt harvester cell for Claude Code session transcripts.

Scans ``~/.claude/projects/<encoded-repo-slug>/*.jsonl`` (or custom roots
passed for testing), strictly verifies ``cwd``/workspace ownership against
``repo_root``, and extracts ONLY direct human user turns (excluding tool
results and assistant turns).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import re
from typing import Any

from fractalpus.intent_archaeology.harvesters import (
    HarvestedPromptV1,
    HarvesterScanResult,
    HarvesterSpec,
    canonicalize_repo_path,
    is_automated_or_boilerplate_prompt,
    make_prompt_id,
    normalize_timestamp_utc,
    path_belongs_to_repo,
)

_LOCAL_CMD_NOISE_RE = re.compile(
    r"<(?:local-command-stdout|local-command-caveat|command-name|command-message)>.*?</(?:local-command-stdout|local-command-caveat|command-name|command-message)>",
    re.DOTALL | re.IGNORECASE,
)


def default_claude_roots() -> list[Path]:
    env_root = os.environ.get("CLAUDE_PROJECTS_ROOT", "").strip()
    if env_root:
        return [Path(env_root).expanduser()]
    return [Path.home() / ".claude" / "projects"]


def encode_claude_project_slug(repo_root: str | Path) -> str:
    """Encode a repo path into Claude Code's ``~/.claude/projects/<slug>`` style."""
    norm = str(Path(repo_root).resolve()).replace("\\", "/")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", norm).strip("-")
    return slug.lower()


def _extract_claude_user_text(rec: Mapping[str, Any]) -> str | None:
    """Return human text for a direct Claude Code user turn, or None for non-user/tool turns."""
    if rec.get("isMeta") is True or rec.get("is_meta") is True:
        return None

    rec_type = str(rec.get("type") or "").strip().lower()
    if rec_type in ("assistant", "system", "summary", "progress", "file-history-snapshot", "tool_result"):
        return None

    message = rec.get("message")
    if isinstance(message, Mapping):
        msg_role = str(message.get("role") or "").strip().lower()
        if msg_role and msg_role != "user":
            return None
        if not msg_role and rec_type != "user":
            return None
        content = message.get("content")
    else:
        role = str(rec.get("role") or "").strip().lower()
        if rec_type != "user" and role != "user":
            return None
        content = rec.get("content") if rec.get("content") is not None else rec.get("text")

    if isinstance(content, str):
        cleaned = _LOCAL_CMD_NOISE_RE.sub("", content).strip()
        return cleaned or None

    if isinstance(content, list):
        text_parts: list[str] = []
        has_tool_result = False
        for item in content:
            if isinstance(item, str):
                if item.strip():
                    text_parts.append(item.strip())
            elif isinstance(item, Mapping):
                kind = str(item.get("type") or "").strip().lower()
                if kind == "tool_result":
                    has_tool_result = True
                    continue
                if kind in ("tool_use", "thinking", "server_tool_use"):
                    continue
                if kind in ("text", "input_text", ""):
                    val = item.get("text")
                    if isinstance(val, str) and val.strip():
                        text_parts.append(val.strip())
        if not text_parts:
            return None
        if has_tool_result and not text_parts:
            return None
        joined = _LOCAL_CMD_NOISE_RE.sub("", "\n".join(text_parts)).strip()
        return joined or None

    return None


def _is_absolute_workspace_path(raw: str) -> bool:
    cleaned = raw.strip().strip("\"'")
    if not cleaned:
        return False
    return Path(cleaned).is_absolute() or bool(re.match(r"^[A-Za-z]:[\\/]", cleaned))


def _session_cwds(records: Sequence[Mapping[str, Any]]) -> list[str]:
    cwds: list[str] = []
    for rec in records:
        for key in ("cwd", "projectPath", "project_path", "repo_root", "workspace", "workspace_root"):
            val = rec.get(key)
            if isinstance(val, str) and _is_absolute_workspace_path(val):
                cwds.append(val.strip())
    return cwds


def _dir_slug_matches_repo(jsonl_path: Path, repo_root: Path) -> bool:
    parent_slug = re.sub(r"[^a-z0-9]+", "-", jsonl_path.parent.name.lower()).strip("-")
    expected = encode_claude_project_slug(repo_root)
    if not parent_slug or not expected:
        return False
    if parent_slug == expected:
        return True
    # Also allow matching canonicalized lowercased repo string
    canon = re.sub(r"[^a-z0-9]+", "-", canonicalize_repo_path(repo_root)).strip("-")
    return parent_slug == canon


def harvest_claude_code(
    repo_root: str | Path,
    *,
    roots: Sequence[Path] | None = None,
) -> HarvesterScanResult:
    """Harvest repo-scoped human prompts from Claude Code project session JSONLs."""
    resolved_root = Path(repo_root).resolve()
    scan_roots = [Path(r).expanduser() for r in (roots if roots is not None else default_claude_roots())]

    prompts: list[HarvestedPromptV1] = []
    files_scanned = 0
    matching_sessions = 0
    skipped_other_repo_sessions = 0

    for root_dir in scan_roots:
        if not root_dir.is_dir():
            continue
        for jsonl_path in sorted(root_dir.rglob("*.jsonl")):
            if not jsonl_path.is_file():
                continue
            files_scanned += 1
            try:
                mtime = jsonl_path.stat().st_mtime
                lines = jsonl_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
            except OSError:
                continue

            records: list[dict[str, Any]] = []
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    records.append(obj)

            cwds = _session_cwds(records)
            # Require authoritative absolute cwd/projectPath metadata (reject ambiguous slug-only sessions
            # and sessions belonging to foreign workspaces).
            if not cwds or not any(path_belongs_to_repo(c, resolved_root) for c in cwds):
                skipped_other_repo_sessions += 1
                continue

            matching_sessions += 1
            session_id = str(
                next((r.get("sessionId") or r.get("session_id") for r in records if r.get("sessionId") or r.get("session_id")), "")
                or jsonl_path.stem
            )

            session_has_foreign_cwd = any(not path_belongs_to_repo(c, resolved_root) for c in cwds)
            for rec in records:
                rec_cwds = _session_cwds([rec])
                if rec_cwds:
                    if any(not path_belongs_to_repo(c, resolved_root) for c in rec_cwds):
                        continue
                elif session_has_foreign_cwd:
                    # In a mixed-workspace session, skip turns lacking explicit target cwd.
                    continue
                text = _extract_claude_user_text(rec)
                if not text or is_automated_or_boilerplate_prompt(text):
                    continue
                ts = normalize_timestamp_utc(
                    rec.get("timestamp") or rec.get("timestamp_utc") or rec.get("createdAt"),
                    fallback_mtime=mtime,
                )
                pid = make_prompt_id("claude_code", session_id, ts, text)
                prompts.append(
                    HarvestedPromptV1(
                        prompt_id=pid,
                        source_harness="claude_code",
                        session_id=session_id,
                        timestamp_utc=ts,
                        text=text,
                        char_len=len(text),
                        redactions_applied=0,
                        repo_root=resolved_root.as_posix(),
                        source_file=jsonl_path.as_posix(),
                    )
                )

    return HarvesterScanResult(
        harness="claude_code",
        prompts=tuple(prompts),
        files_scanned=files_scanned,
        matching_sessions=matching_sessions,
        skipped_other_repo_sessions=skipped_other_repo_sessions,
        roots_scanned=tuple(r.as_posix() for r in scan_roots),
    )


HARVESTER_SPEC = HarvesterSpec(
    name="claude_code",
    description="Harvest repo-scoped human prompts from Claude Code project JSONL logs.",
    harvest_fn=harvest_claude_code,
    aliases=("claude", "claude-code"),
    priority=20,
)
