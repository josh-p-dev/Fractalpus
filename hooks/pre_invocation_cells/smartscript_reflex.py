"""Fast-path S0 PreInvocation reflex cell for SmartScripts.

Provides:
- Drop-in discovery metadata (CELL_NAME, CELL_PRIORITY, handle_pre_invocation)
- Zero-cost, <10ms autonomic SmartScript composition suggestions
- Atomic draining of pending SmartScript pre-invocation notices
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

CELL_NAME = "smartscript_reflex"
CELL_PRIORITY = 50

__all__ = [
    "CELL_NAME",
    "CELL_PRIORITY",
    "drain_pending_notices",
    "handle_pre_invocation",
]

_PROMPT_KEYS: tuple[str, ...] = (
    "prompt",
    "userPrompt",
    "user_prompt",
    "message",
    "query",
    "input",
)

_REPO_ROOT_KEYS: tuple[str, ...] = (
    "repo_root",
    "cwd",
    "workspace",
    "workspaceRoot",
)

_NOTICE_REL_PATH = Path(".ops") / "smartscripts" / "pending_pre_invocation_notices.json"
_PENDING_NOTICES_LOCK_NAME = ".pending_pre_invocation_notices.lock"
_PENDING_NOTICES_SCHEMA_VERSION = 1
_MAX_ACKED_NOTICE_IDS = 512


def _extract_text_from_content(content: Any) -> str:
    """Extract plain text from a message content string or block list."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                text = item.strip()
                if text:
                    parts.append(text)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
        return "\n".join(parts).strip()
    return ""


def _extract_prompt(payload: dict[str, Any]) -> str:
    """Extract the user prompt from common PreInvocation payload fields."""
    for key in _PROMPT_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()

    messages = payload.get("messages")
    if isinstance(messages, list):
        for entry in reversed(messages):
            if not isinstance(entry, dict):
                continue
            if entry.get("role") != "user":
                continue
            text = _extract_text_from_content(entry.get("content"))
            if text:
                return text

    return ""


def _resolve_repo_root(payload: dict[str, Any]) -> Path:
    """Resolve repo_root from payload fields, falling back to Path.cwd()."""
    for key in _REPO_ROOT_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return Path(value.strip())
        if isinstance(value, Path):
            return value
    return Path.cwd()


def _format_notice(entry: Any) -> str:
    """Normalize a single notice entry (str or dict) to a concise string."""
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        for key in ("message", "text", "summary", "msg"):
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        skill_or_slug = entry.get("skill_id") or entry.get("slug") or entry.get("portal_id")
        if isinstance(skill_or_slug, str) and skill_or_slug.strip():
            action = str(entry.get("action") or "").strip()
            kind = str(entry.get("kind") or "smartscript_notice").strip()
            if action:
                return f"[{kind}] {skill_or_slug.strip()} | Run: `{action}`"
            return f"[{kind}] {skill_or_slug.strip()}"
    return ""


@contextlib.contextmanager
def _fallback_pending_notices_lock(
    notices_path: Path,
    *,
    timeout_sec: float = 5.0,
    stale_lock_sec: float = 30.0,
) -> Iterator[Path]:
    notices_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = notices_path.parent / _PENDING_NOTICES_LOCK_NAME
    deadline = time.monotonic() + max(0.05, float(timeout_sec))
    backoff_sec = 0.005
    acquired = False
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()}:{time.time():.6f}\n".encode("ascii"))
            finally:
                os.close(fd)
            acquired = True
            break
        except (FileExistsError, PermissionError):
            try:
                st = lock_path.stat()
                if (time.time() - st.st_mtime) >= max(0.1, float(stale_lock_sec)):
                    try:
                        lock_path.unlink()
                        continue
                    except OSError:
                        pass
            except FileNotFoundError:
                continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for lock: {lock_path}") from None
            time.sleep(min(backoff_sec, max(0.001, deadline - time.monotonic())))
            backoff_sec = min(backoff_sec * 1.5, 0.05)
    try:
        yield lock_path
    finally:
        if acquired:
            try:
                lock_path.unlink()
            except OSError:
                pass


def _fallback_quarantine_corrupt_notices(notices_path: Path) -> Path | None:
    if not notices_path.exists():
        return None
    quarantine_path = notices_path.with_name(
        f"pending_pre_invocation_notices.corrupt.{int(time.time())}.{uuid.uuid4().hex[:12]}.json"
    )
    try:
        os.replace(notices_path, quarantine_path)
        return quarantine_path
    except OSError:
        return None


def _fallback_atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _fallback_drain_pending_notices(root: Path) -> list[dict[str, Any]]:
    notice_path = root / _NOTICE_REL_PATH
    if not notice_path.exists():
        return []
    with _fallback_pending_notices_lock(notice_path):
        if not notice_path.is_file():
            return []
        try:
            data = json.loads(notice_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            _fallback_quarantine_corrupt_notices(notice_path)
            return []

        acked_ids: list[str] = []
        if isinstance(data, dict):
            raw_items = data.get("notices", [])
            if not isinstance(raw_items, list):
                _fallback_quarantine_corrupt_notices(notice_path)
                return []
            raw_acked = data.get("acked_ids", [])
            if isinstance(raw_acked, list):
                acked_ids = [str(x) for x in raw_acked if isinstance(x, str) and x.strip()]
        elif isinstance(data, list):
            raw_items = data
        else:
            _fallback_quarantine_corrupt_notices(notice_path)
            return []

        if not raw_items:
            return []

        acked_set = set(acked_ids)
        drained: list[dict[str, Any]] = []
        for item in raw_items:
            if isinstance(item, dict):
                nid = item.get("notice_id")
                if isinstance(nid, str) and nid.strip():
                    nid_clean = nid.strip()
                    if nid_clean in acked_set:
                        continue
                    acked_set.add(nid_clean)
                    acked_ids.append(nid_clean)
                drained.append(item)
            elif isinstance(item, str) and item.strip():
                drained.append({"message": item.strip()})

        _fallback_atomic_write_json(
            notice_path,
            {
                "schema_version": _PENDING_NOTICES_SCHEMA_VERSION,
                "notices": [],
                "acked_ids": acked_ids[-_MAX_ACKED_NOTICE_IDS:],
            },
        )
        return drained


def drain_pending_notices(repo_root: Path) -> list[str]:
    """Atomically drain pending SmartScript notices for *repo_root*.

    Uses the shared cross-process lock (``.pending_pre_invocation_notices.lock``)
    and acked WAL semantics so concurrent writers and drainers suffer 0 lost
    updates and 0 duplicate replays. Corrupt JSON is quarantined rather than
    silently reset.
    """
    try:
        root = Path(repo_root)
        notice_path = root / _NOTICE_REL_PATH
        if not notice_path.exists():
            return []

        try:
            from fractalpus.autopilot.subsystems.smartscript_crystallizer import (
                drain_pending_pre_invocation_notices,
            )

            raw_items: list[Any] = drain_pending_pre_invocation_notices(root)
        except ImportError:
            raw_items = _fallback_drain_pending_notices(root)

        notices: list[str] = []
        for item in raw_items:
            text = _format_notice(item)
            if text:
                notices.append(text)
        return notices
    except Exception:  # noqa: BLE001
        return []


def _format_suggestion_step(suggestion: dict[str, Any]) -> str:
    """Format a composition suggestion dict into a concise actionable step."""
    summary = str(suggestion.get("summary") or "").strip()
    command = str(suggestion.get("command") or "").strip()
    if summary and command:
        return f"{summary} | Run: `{command}`"
    if summary:
        return summary
    if command:
        return f"Suggested SmartScript: `{command}`"
    pack_ids = suggestion.get("pack_ids")
    if isinstance(pack_ids, list) and pack_ids:
        chain = " -> ".join(str(p).strip() for p in pack_ids if str(p).strip())
        if chain:
            return f"Suggested SmartScript chain: {chain}"
    return ""


def handle_pre_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle a PreInvocation hook event on the S0 fast path (fail-open)."""
    try:
        if not isinstance(payload, dict):
            return {}

        repo_root = _resolve_repo_root(payload)
        prompt = _extract_prompt(payload)

        inject_steps: list[str] = []

        if prompt:
            try:
                from fractalpus.smartscripts.autonomic_compose_hook import (
                    suggest_composition,
                )

                suggestion = suggest_composition(prompt, repo_root=repo_root)
                if isinstance(suggestion, dict) and suggestion:
                    step = _format_suggestion_step(suggestion)
                    if step:
                        inject_steps.append(step)
            except Exception:  # noqa: BLE001, S110
                pass

        notices = drain_pending_notices(repo_root)
        inject_steps.extend(notices)

        if not inject_steps:
            return {}

        return {
            "injectSteps": inject_steps,
            "additionalContext": "\n".join(inject_steps),
        }
    except Exception:  # noqa: BLE001
        return {}
