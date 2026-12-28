"""Idempotent, fail-closed project bootstrap for `.ops/fractalpus.json`."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Callable

from fractalpus.projects.discovery import build_discovery_guidance, resolve_project_id_for_repo


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Write JSON atomically to `path` via a temp file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def bootstrap_project(
    repo_path: str | Path,
    *,
    project_id: str | None = None,
    gear: str | None = None,
    github_repo: str | None = None,
    call_cs: Callable[[str, dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Bootstrap `<repo>/.ops/fractalpus.json` with an Antigravity project ID.

    Fail-closed rules:
      - Returns `ok=False` (`repo_path_not_found`) if `repo_path` does not exist
        or is not a directory.
      - Returns `ok=False` (`project_id_not_discovered`) with actionable guidance
        if `project_id` is omitted/blank and cannot be discovered from
        `ConversationService/ListConversations` (without writing config).
      - Preserves all existing keys inside `.ops/fractalpus.json`, including
        nested `gear_state` and `github` objects.
    """
    raw_repo = Path(repo_path).expanduser()
    if not raw_repo.exists() or not raw_repo.is_dir():
        return {
            "ok": False,
            "error": "repo_path_not_found",
            "repo_path": str(repo_path),
            "message": f"Repository path does not exist or is not a directory: {repo_path}",
        }

    resolved_repo = raw_repo.resolve()
    effective_project_id = str(project_id).strip() if project_id is not None else ""
    if not effective_project_id:
        discovered = resolve_project_id_for_repo(resolved_repo, call_cs=call_cs)
        effective_project_id = str(discovered).strip() if discovered else ""

    if not effective_project_id:
        return {
            "ok": False,
            "error": "project_id_not_discovered",
            "repo_path": str(resolved_repo),
            "guidance": build_discovery_guidance(resolved_repo),
            "message": (
                f"Could not discover an Antigravity project ID for {resolved_repo}. "
                "Open a conversation in that project or pass --project-id explicitly."
            ),
        }

    config_path = resolved_repo / ".ops" / "fractalpus.json"
    created = not config_path.is_file()
    data: dict[str, Any] = {}

    if not created:
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "error": "invalid_existing_config",
                "repo_path": str(resolved_repo),
                "config_path": str(config_path),
                "message": f"Failed to parse existing config {config_path}: {exc}",
            }
        if not isinstance(loaded, dict):
            return {
                "ok": False,
                "error": "invalid_existing_config",
                "repo_path": str(resolved_repo),
                "config_path": str(config_path),
                "message": f"Existing config {config_path} must be a JSON object.",
            }
        data = loaded

    data["antigravity_project_id"] = effective_project_id

    existing_gear_state = data.get("gear_state")
    gear_state: dict[str, Any] = dict(existing_gear_state) if isinstance(existing_gear_state, dict) else {}
    if gear is not None and str(gear).strip():
        gear_state["active_gear"] = str(gear).strip()
    data["gear_state"] = gear_state

    existing_github = data.get("github")
    github_cfg: dict[str, Any] = dict(existing_github) if isinstance(existing_github, dict) else {}
    if github_repo is not None and str(github_repo).strip():
        github_cfg["repo"] = str(github_repo).strip()
    data["github"] = github_cfg

    _atomic_write_json(config_path, data)

    return {
        "ok": True,
        "repo_path": str(resolved_repo),
        "config_path": str(config_path),
        "antigravity_project_id": effective_project_id,
        "created": created,
        "config": data,
    }
