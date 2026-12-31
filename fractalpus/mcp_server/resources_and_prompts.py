"""Read-only MCP resources, reusable MCP prompts, and strict local privacy filtering.

Pure-stdlib implementation with zero third-party dependencies. All resource
payloads and prompt outputs are sanitized before returning to prevent leaking
secrets, credentials, private local user paths, or capture artifacts.
"""

from __future__ import annotations

import json
import re
import subprocess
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

PROMPT_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "name": "fractalpus/ship-wave",
        "description": "Coordinate a Fractalpus feature wave from branch to verified PR.",
        "arguments": [
            {
                "name": "goal",
                "description": "Target objective for this wave.",
                "required": False,
            },
            {
                "name": "branch",
                "description": "Feature branch name for the wave.",
                "required": False,
            },
            {
                "name": "issue",
                "description": "Related GitHub issue number or reference.",
                "required": False,
            },
        ],
    },
    {
        "name": "fractalpus/recover-intent",
        "description": "Reconstruct active mission state, branch context, and next actions.",
        "arguments": [
            {
                "name": "focus",
                "description": "Optional subsystem or task area to focus recovery on.",
                "required": False,
            },
        ],
    },
    {
        "name": "fractalpus/audit-pr",
        "description": "Perform a concise, evidence-based audit of a pull request.",
        "arguments": [
            {
                "name": "pr_number",
                "description": "Pull request number to audit.",
                "required": False,
            },
            {
                "name": "focus",
                "description": "Optional review focus (e.g., security, tests, scope).",
                "required": False,
            },
        ],
    },
)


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
    args = arguments or {}
    root = _resolve_repo_root(repo_root)

    if name == "fractalpus/ship-wave":
        goal = str(args.get("goal") or "Deliver the next scoped improvement cleanly.")
        branch = str(args.get("branch") or _get_git_branch(root) or "<feature-branch>")
        issue = str(args.get("issue") or "N/A")
        description = "Coordinate a Fractalpus feature wave from branch to verified PR."
        prompt_text = (
            f"Ship wave on branch `{branch}` (issue: {issue}).\n"
            f"Goal: {goal}\n\n"
            "Checklist:\n"
            "1. Confirm disjoint file ownership and clean working tree.\n"
            "2. Implement changes in small, typed, well-scoped edits.\n"
            "3. Run lint and targeted tests with command receipts.\n"
            "4. Never commit secrets, tokens, or local capture paths.\n"
            "5. Open PR, request independent review, and verify CI before merge."
        )
    elif name == "fractalpus/recover-intent":
        focus = str(args.get("focus") or "overall repository state")
        branch = _get_git_branch(root) or "unknown"
        mission_info = _read_mission_payload(root)
        mission_state = "active" if mission_info["active"] else "none"
        description = (
            "Reconstruct active mission state, branch context, and next actions."
        )
        prompt_text = (
            f"Recover intent for focus: {focus}.\n"
            f"Current branch: `{branch}` | Active mission: {mission_state}.\n\n"
            "Steps:\n"
            "1. Read `fractalpus://status` and `fractalpus://mission`.\n"
            "2. Check recent commits and uncommitted diffs.\n"
            "3. Summarize what is Intended, Implemented, Tested, Merged, and Verified Live.\n"
            "4. Propose the single smallest concrete next action."
        )
    elif name == "fractalpus/audit-pr":
        pr_number = str(args.get("pr_number") or "<pr-number>")
        focus = str(args.get("focus") or "correctness, tests, scope, and privacy")
        description = "Perform a concise, evidence-based audit of a pull request."
        prompt_text = (
            f"Audit PR #{pr_number} with focus on: {focus}.\n\n"
            "Audit criteria:\n"
            "1. Verify diff stays minimal and matches stated scope.\n"
            "2. Check for secrets, credentials, local user paths, or capture artifacts.\n"
            "3. Confirm tests and lint checks actually ran and passed.\n"
            "4. Flag any unverified claims on the Honesty Ladder."
        )
    else:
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
    "get_prompt",
    "list_prompts",
    "list_resources",
    "read_resource",
    "sanitize_payload",
    "sanitize_text",
]
