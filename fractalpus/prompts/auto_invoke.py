"""Auto-invoke normalization for Fractalpus prompts.

Converts bare ``/<cmd>`` and standalone backticked `` `/<cmd>` `` tokens into
canonical ``[cmd](slashCommand;cmd)`` links when saving prompts to the vault.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from fractalpus._paths import get_plugin_root

BUILTIN_ANTIGRAVITY_COMMANDS: frozenset[str] = frozenset(
    {
        "goal",
        "compact",
        "schedule",
        "browser",
        "plan",
        "grill-me",
        "teamwork",
        "learn",
        "boost",
        "swarm",
    }
)

CANONICAL_FRACTALPUS_COMMANDS: frozenset[str] = frozenset(
    {
        "ambitionmaxx",
        "anti-monkey-paw",
        "brainstorm",
        "exorcise",
        "feedback",
        "fractalpus",
        "fractalpus-feedback",
        "ghost-hands",
        "guide",
        "init-org",
        "mega-plan",
        "megaswarm",
        "model-gearing",
        "pcp",
        "plan",
        "podcast",
        "pp",
        "prompts",
        "recover-intent",
        "setup",
        "setup-keys",
        "ship",
        "smartscripts",
        "status",
        "submit-feedback",
        "swarm-status",
        "update",
        "upgrade",
    }
)

_CANONICAL_LINK_RE = re.compile(r"\[[^\]]+\]\(slashCommand;[^)]+\)")
_URL_RE = re.compile(r"(?:https?|file|ftp)://[^\s)\]>\"'`]+|mailto:[^\s)\]>\"'`]+", re.IGNORECASE)
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_COMMAND_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_BUCKET_A_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])[A-Za-z]:[\\/]|/(?:Users|home)/[^/\s]+|~[\\/])",
    re.IGNORECASE,
)


def validate_command_slug(cmd: str) -> str:
    """Validate and normalize a slash-command slug, failing closed on unsafe input."""
    if not cmd or "\x00" in cmd:
        raise ValueError(f"Invalid command slug {cmd!r}: empty or contains null byte.")
    cleaned = cmd.strip().lstrip("/").lower()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or _BUCKET_A_PATH_RE.search(cleaned)
        or not _COMMAND_SLUG_RE.match(cleaned)
    ):
        raise ValueError(
            f"Invalid command slug {cmd!r}: must match [a-z0-9][a-z0-9_-]* "
            "without traversal, separators, or machine-local paths."
        )
    return cleaned


def resolve_auto_invoke_target(
    raw_cmd: str,
    *,
    commands: Iterable[str] | None = None,
    repo_root: str | Path | None = None,
) -> str:
    """Deterministically resolve a slash-command target to a canonical slug.

    Fails closed with ``ValueError`` on invalid, traversal, unknown, or ambiguous targets.
    """
    slug = validate_command_slug(raw_cmd)
    if commands is None:
        known = discover_known_commands(repo_root)
    else:
        known = frozenset(validate_command_slug(c) for c in commands if c and c.strip())
    if slug not in known:
        raise ValueError(f"Unknown auto-invoke command target: {slug!r}.")
    return slug


@dataclass(frozen=True)
class AutoInvokeResult:
    """Outcome of normalizing slash commands in a prompt text."""

    text: str
    count: int
    converted_commands: tuple[str, ...]


def _candidate_skill_roots(repo_root: str | Path | None = None) -> list[Path]:
    """Return deduplicated candidate roots that may contain a ``skills/`` directory."""
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(Path(repo_root))
    try:
        candidates.append(get_plugin_root())
    except Exception:  # noqa: BLE001, S110
        pass
    here = Path(__file__).resolve()
    candidates.append(here.parents[1] / "_plugin_root")
    candidates.append(here.parents[2])
    candidates.append(Path(sys.prefix) / "share" / "fractalpus")
    try:
        candidates.append(Path.home() / ".gemini" / "config" / "plugins" / "fractalpus")
    except RuntimeError:
        pass

    roots: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return roots


def discover_known_commands(repo_root: str | Path | None = None) -> frozenset[str]:
    """Dynamically discover installed Fractalpus skills and built-in commands."""
    discovered: set[str] = set(BUILTIN_ANTIGRAVITY_COMMANDS) | set(CANONICAL_FRACTALPUS_COMMANDS)

    for root in _candidate_skill_roots(repo_root):
        skills_dir = root / "skills"
        if not skills_dir.is_dir():
            continue
        for skill_md in sorted(skills_dir.glob("*/SKILL.md"), key=lambda p: p.parent.name.lower()):
            raw_name = skill_md.parent.name
            try:
                discovered.add(validate_command_slug(raw_name))
            except ValueError:
                continue

    return frozenset(discovered)


def _split_frontmatter(text: str) -> tuple[str, str]:
    """Split leading YAML frontmatter (if any) from the prompt body."""
    if not text.startswith("---\n"):
        return "", text

    end_idx = text.find("\n---\n", 4)
    if end_idx != -1:
        split_at = end_idx + 5
        return text[:split_at], text[split_at:]

    if text.endswith("\n---"):
        return text, ""

    return "", text


def _split_fenced_blocks(body: str) -> list[tuple[bool, str]]:
    """Split markdown body into ``(is_fenced, segment_text)`` pairs."""
    segments: list[tuple[bool, str]] = []
    lines = body.splitlines(keepends=True)
    buf: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in lines:
        if not in_fence:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                if buf:
                    segments.append((False, "".join(buf)))
                    buf = []
                in_fence = True
                marker = match.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                buf.append(line)
            else:
                buf.append(line)
        else:
            buf.append(line)
            close_re = re.compile(rf"^[ \t]*{re.escape(fence_char)}{{{fence_len},}}[ \t]*$")
            if close_re.match(line.rstrip("\r\n")):
                segments.append((True, "".join(buf)))
                buf = []
                in_fence = False
                fence_char = ""
                fence_len = 0

    if buf:
        segments.append((in_fence, "".join(buf)))

    return segments


def _normalize_segment(
    segment: str,
    known: frozenset[str],
    bare_re: re.Pattern[str],
    seen: list[str],
    seen_set: set[str],
) -> tuple[str, int]:
    """Normalize a single non-fenced markdown segment."""
    count = 0
    out: list[str] = []
    placeholders: dict[str, str] = {}
    placeholder_idx = 0

    def _stash(value: str) -> str:
        nonlocal placeholder_idx
        token = f"\x00FP_AI_{placeholder_idx}\x00"
        placeholder_idx += 1
        placeholders[token] = value
        return token

    def _stash_cmd(cmd: str) -> str:
        nonlocal placeholder_idx
        token = f"\x00FP_AI_CMD_{placeholder_idx}\x00"
        placeholder_idx += 1
        placeholders[token] = cmd
        return token

    def _record(cmd: str) -> str:
        nonlocal count
        count += 1
        if cmd not in seen_set:
            seen_set.add(cmd)
            seen.append(cmd)
        return f"[{cmd}](slashCommand;{cmd})"

    # 1. Preserve already-canonical slashCommand links.
    working = _CANONICAL_LINK_RE.sub(lambda m: _stash(m.group(0)), segment)

    # 2. Handle inline code spans: stash standalone `/<cmd>` for conversion, protect all others.
    i = 0
    n = len(working)
    while i < n:
        if working[i] == "`":
            tick_end = i
            while tick_end < n and working[tick_end] == "`":
                tick_end += 1
            ticks = working[i:tick_end]
            close_idx = working.find(ticks, tick_end)
            if close_idx != -1:
                inner = working[tick_end:close_idx]
                stripped = inner.strip()
                if stripped.startswith("/") and len(stripped) > 1:
                    candidate = stripped[1:].lower()
                    if candidate in known:
                        out.append(_stash_cmd(candidate))
                        i = close_idx + len(ticks)
                        continue
                out.append(_stash(working[i : close_idx + len(ticks)]))
                i = close_idx + len(ticks)
                continue
        out.append(working[i])
        i += 1
    working = "".join(out)

    # 3. Preserve URLs before bare slash-command matching.
    working = _URL_RE.sub(lambda m: _stash(m.group(0)), working)

    # 4. Stash bare /<cmd> tokens obeying strict boundary rules.
    working = bare_re.sub(lambda m: _stash_cmd(m.group("cmd").lower()), working)

    # 5. Restore stashed tokens in left-to-right text order so converted_commands
    #    reflects exact first-seen order in the prompt.
    def _restore(match: re.Match[str]) -> str:
        token = match.group(0)
        value = placeholders[token]
        if token.startswith("\x00FP_AI_CMD_"):
            return _record(value)
        return value

    working = re.sub(r"\x00FP_AI_(?:CMD_)?\d+\x00", _restore, working)

    return working, count


def normalize_prompt_auto_invoke(
    text: str,
    *,
    commands: Iterable[str] | None = None,
    repo_root: str | Path | None = None,
) -> AutoInvokeResult:
    """Normalize known ``/<cmd>`` references in *text* into canonical auto-invoke links."""
    if not text:
        return AutoInvokeResult(text=text, count=0, converted_commands=())

    if commands is None:
        known = discover_known_commands(repo_root)
    else:
        known = frozenset(
            validate_command_slug(c)
            for c in commands
            if c and c.strip()
        )

    if not known:
        return AutoInvokeResult(text=text, count=0, converted_commands=())

    sorted_cmds = sorted(known, key=lambda c: (-len(c), c))
    cmd_alt = "|".join(re.escape(c) for c in sorted_cmds)
    bare_re = re.compile(
        rf"(?<![A-Za-z0-9_.\-/\\])/(?P<cmd>{cmd_alt})(?![A-Za-z0-9_\-/])(?!\.[A-Za-z0-9])",
        re.IGNORECASE,
    )

    frontmatter, body = _split_frontmatter(text)
    segments = _split_fenced_blocks(body)

    total_count = 0
    seen: list[str] = []
    seen_set: set[str] = set()
    result_parts: list[str] = [frontmatter] if frontmatter else []

    for is_fenced, seg_text in segments:
        if is_fenced:
            result_parts.append(seg_text)
        else:
            normalized_seg, seg_count = _normalize_segment(
                seg_text, known, bare_re, seen, seen_set
            )
            result_parts.append(normalized_seg)
            total_count += seg_count

    return AutoInvokeResult(
        text="".join(result_parts),
        count=total_count,
        converted_commands=tuple(seen),
    )


def normalize_and_verify_prompt_durability(
    name: str,
    text: str,
    *,
    commands: Iterable[str] | None = None,
    repo_root: str | Path | None = None,
    vault_dir: Path | None = None,
) -> tuple[AutoInvokeResult, object]:
    """Normalize slash commands in *text* and return ``(AutoInvokeResult, VaultDurabilityReceipt)``."""
    from fractalpus.prompts.vault_durability_verifier import verify_prompt_durability

    result = normalize_prompt_auto_invoke(text, commands=commands, repo_root=repo_root)
    receipt = verify_prompt_durability(
        name,
        result.text.encode("utf-8"),
        vault_dir=vault_dir,
        commands=commands,
        repo_root=repo_root,
    )
    return result, receipt
