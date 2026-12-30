"""GitHub PR bot directive parser, authorization guards, hygiene scanner, and CLI."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from .formatter import format_response_markdown
from .handler import (
    BotResult,
    handle_event,
    load_event_context,
    post_pr_comment,
    write_github_output,
)
from .hygiene import HygieneFinding, HygieneResult, scan_and_redact
from .parser import BOT_MARKER, SUPPORTED_COMMANDS, ParsedCommand, parse_command
from .permissions import (
    BLOCKED_BOT_LOGINS,
    DEFAULT_ALLOWED_ASSOCIATIONS,
    DENIED_PRIVILEGED_ASSOCIATIONS,
    PRIVILEGED_COMMANDS,
    PermissionResult,
    check_permission,
)


def _load_legacy_github_bot():
    """Load sibling ``fractalpus/github_bot.py`` to preserve legacy exports."""
    mod_name = "fractalpus._github_bot_legacy"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    legacy_path = Path(__file__).resolve().parent.parent / "github_bot.py"
    spec = importlib.util.spec_from_file_location(mod_name, str(legacy_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load legacy github_bot module from {legacy_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return module


_legacy = _load_legacy_github_bot()
TRUSTED_ASSOCIATIONS = _legacy.TRUSTED_ASSOCIATIONS
UNTRUSTED_ASSOCIATIONS = _legacy.UNTRUSTED_ASSOCIATIONS
VALID_COMMANDS = _legacy.VALID_COMMANDS
BotDecision = _legacy.BotDecision
classify_trust_tier = _legacy.classify_trust_tier
parse_pr_comment = _legacy.parse_pr_comment
validate_smartscript_id = _legacy.validate_smartscript_id

__all__ = [
    "BLOCKED_BOT_LOGINS",
    "BOT_MARKER",
    "DEFAULT_ALLOWED_ASSOCIATIONS",
    "DENIED_PRIVILEGED_ASSOCIATIONS",
    "PRIVILEGED_COMMANDS",
    "SUPPORTED_COMMANDS",
    "TRUSTED_ASSOCIATIONS",
    "UNTRUSTED_ASSOCIATIONS",
    "VALID_COMMANDS",
    "BotDecision",
    "BotResult",
    "HygieneFinding",
    "HygieneResult",
    "ParsedCommand",
    "PermissionResult",
    "check_permission",
    "classify_trust_tier",
    "format_response_markdown",
    "handle_event",
    "load_event_context",
    "parse_command",
    "parse_pr_comment",
    "post_pr_comment",
    "scan_and_redact",
    "validate_smartscript_id",
    "write_github_output",
]
