"""Drop-in PreInvocation cellular hook for ``@prompt:<name>`` vault resolution.

Pure stdlib-safe, fail-open, and O(1) no-op when ``@prompt:`` is absent.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

CELL_NAME = "prompt_vault_resolver"
CELL_PRIORITY = 30

__all__ = [
    "CELL_NAME",
    "CELL_PRIORITY",
    "run_cell",
]

_PROMPT_KEYS: tuple[str, ...] = (
    "lastUserInput",
    "last_user_input",
    "prompt",
    "userPrompt",
    "user_prompt",
    "message",
    "query",
    "input",
)

_PROMPT_TOKEN_RE = re.compile(r"@prompt:([A-Za-z0-9_.-]+)")
_TRAILING_SENTENCE_PUNCT = ".,;:!?)]}'\"`"
_CONVERSATION_ID_KEYS: tuple[str, ...] = (
    "conversationId",
    "conversation_id",
    "sessionId",
    "session_id",
)


def _extract_prompt_tokens(text: str) -> list[str]:
    """Extract normalized ``@prompt:<name>`` tokens, stripping trailing sentence punctuation."""
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _PROMPT_TOKEN_RE.finditer(text):
        cleaned = match.group(1).rstrip(_TRAILING_SENTENCE_PUNCT)
        if not cleaned or ".." in cleaned or not cleaned[0].isalnum():
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        tokens.append(cleaned)
    return tokens


def _extract_conversation_id(payload: dict[str, Any]) -> str:
    for key in _CONVERSATION_ID_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _is_forced_or_post_compact(payload: dict[str, Any]) -> bool:
    for key in (
        "postCompact",
        "post_compact",
        "compacted",
        "forcePromptVault",
        "force_prompt_vault",
    ):
        if payload.get(key):
            return True
    return os.environ.get("FRACTALPUS_PROMPT_VAULT_FORCE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _dedup_marker_path(root: Path, conv_key: str) -> Path:
    if (root / ".ops").is_dir():
        return root / ".ops" / "state" / "prompt_vault_dedup" / f"{conv_key}.sha256"
    root_key = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / "fractalpus_prompt_vault_dedup" / f"{root_key}_{conv_key}.sha256"


def _is_followup_invocation(payload: dict[str, Any]) -> bool:
    """Return True when the payload represents a tool-followup invocation (> 0)."""
    for key in ("invocationNum", "invocation_num"):
        raw = payload.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            if int(raw) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _resolve_repo_root(payload: dict[str, Any], repo_root: Path | None) -> Path:
    """Resolve repo root from explicit argument, payload cwd/workspacePaths, or cwd."""
    if repo_root is not None:
        return Path(repo_root)
    raw_cwd = payload.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        return Path(raw_cwd.strip())
    workspace_paths = payload.get("workspacePaths")
    if isinstance(workspace_paths, list) and workspace_paths:
        first = workspace_paths[0]
        if isinstance(first, str) and first.strip():
            return Path(first.strip())
    return Path.cwd()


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


def _extract_prompt_text(payload: dict[str, Any]) -> str:
    """Extract user prompt text from common PreInvocation payload fields."""
    if not isinstance(payload, dict):
        return ""
    for key in _PROMPT_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()

    messages = payload.get("messages")
    if isinstance(messages, list):
        for entry in reversed(messages):
            if not isinstance(entry, dict):
                continue
            role = str(entry.get("role") or "").strip().lower()
            if role != "user":
                continue
            text = _extract_text_from_content(entry.get("content"))
            if text:
                return text
    return ""


def _import_prompt_vault() -> tuple[Any, Any]:
    """Import ``(PromptVault, format_token_estimate)`` even when PYTHONPATH is unset."""
    try:
        from fractalpus.prompts.vault import PromptVault, format_token_estimate

        return PromptVault, format_token_estimate
    except ImportError:
        repo_dir = Path(__file__).resolve().parents[2]
        repo_str = str(repo_dir)
        if repo_str not in sys.path:
            sys.path = [repo_str, *sys.path]
        pkg_dir = str(repo_dir / "fractalpus")
        pkg = sys.modules.get("fractalpus")
        if pkg is not None and hasattr(pkg, "__path__") and pkg_dir not in pkg.__path__:
            pkg.__path__.insert(0, pkg_dir)
        from fractalpus.prompts.vault import PromptVault, format_token_estimate

        return PromptVault, format_token_estimate


def run_cell(payload: dict[str, Any], repo_root: Path | None = None) -> dict[str, Any]:
    """Resolve ``@prompt:<name>`` references in a PreInvocation payload (fail-open)."""
    try:
        if not isinstance(payload, dict):
            return {}

        if _is_followup_invocation(payload):
            return {}

        text = _extract_prompt_text(payload)
        if "@prompt:" not in text:
            return {}

        tokens = _extract_prompt_tokens(text)
        if not tokens:
            return {}

        root = _resolve_repo_root(payload, repo_root)
        conversation_id = _extract_conversation_id(payload)
        forced = _is_forced_or_post_compact(payload)
        input_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        marker_path: Path | None = None
        if conversation_id:
            conv_key = hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()[:24]
            marker_path = _dedup_marker_path(root, conv_key)
            if not forced:
                try:
                    if marker_path.is_file() and marker_path.read_text(encoding="utf-8").strip() == input_hash:
                        return {}
                except OSError:
                    pass

        prompt_vault_cls, format_token_estimate = _import_prompt_vault()
        vault = prompt_vault_cls(repo_root=root)
        normalized_text = " ".join(f"@prompt:{tok}" for tok in tokens)
        resolution = vault.resolve_text(normalized_text)

        resolved = list(getattr(resolution, "resolved", ()) or ())
        missing = list(getattr(resolution, "missing", ()) or ())
        if not resolved and not missing:
            return {}

        receipt_lines: list[str] = []
        context_blocks: list[str] = []

        for entry in resolved:
            name = getattr(entry, "name", str(entry))
            tokens = int(getattr(entry, "tokens", 0) or 0)
            tok_str = format_token_estimate(tokens)
            receipt_lines.append(f"[PromptVault] Resolved @prompt:{name} ({tok_str})")
            content = str(getattr(entry, "content", "") or "").strip()
            if content:
                context_blocks.append(f"### @prompt:{name} ({tok_str})\n{content}")

        for missing_name in missing:
            suggestions = vault.suggest(missing_name)
            if suggestions:
                hint = ", ".join(suggestions)
                msg = (
                    f"[PromptVault] Unknown @prompt:{missing_name}. "
                    f"Did you mean: {hint}? (Manage prompts via [pp](slashCommand;pp))"
                )
            else:
                msg = (
                    f"[PromptVault] Unknown @prompt:{missing_name}. "
                    f"(Manage prompts via [pp](slashCommand;pp))"
                )
            receipt_lines.append(msg)
            context_blocks.append(msg)

        user_markdown = "\n".join(receipt_lines).strip()
        additional_context = "\n\n".join(context_blocks).strip()
        if not user_markdown and not additional_context:
            return {}

        combined_message = (
            f"{user_markdown}\n\n{additional_context}".strip()
            if user_markdown and additional_context
            else (user_markdown or additional_context)
        )

        if marker_path is not None:
            try:
                marker_path.parent.mkdir(parents=True, exist_ok=True)
                marker_path.write_text(input_hash, encoding="utf-8")
            except OSError:
                pass

        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": combined_message,
                        "metadata": {
                            "user_markdown": user_markdown,
                        },
                    }
                }
            ]
        }
    except Exception:  # noqa: BLE001
        return {}
