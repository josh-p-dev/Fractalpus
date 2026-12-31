"""Multi-scope Prompt Vault with @prompt:<Name> expansion and token receipts."""

from __future__ import annotations

import difflib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.prompts.auto_invoke import normalize_prompt_auto_invoke
from fractalpus.prompts.native_scan_bridge import extract_prompt_anchors
from fractalpus.prompts.presets import BUILTIN_PRESETS, PromptPreset

_VALID_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_PROMPT_REF_RE = re.compile(r"@prompt:([A-Za-z0-9_.-]+)")
_BUCKET_A_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])[A-Za-z]:[\\/]|/(?:Users|home)/[^/\s]+|~[\\/])",
    re.IGNORECASE,
)
_SUPPORTED_EXTENSIONS = (".md", ".txt")
_VALID_SCOPES = ("repo", "global", "builtin")


def _contains_bucket_a_path(text: str) -> bool:
    """Return True if *text* contains a machine-local host or drive path."""
    return bool(text and _BUCKET_A_PATH_RE.search(text))


def _ensure_within_dir(target: Path, base_dir: Path) -> Path:
    """Fail closed if *target* resolves outside *base_dir*."""
    resolved_base = base_dir.resolve()
    resolved_target = target.resolve()
    try:
        resolved_target.relative_to(resolved_base)
    except ValueError as exc:
        raise ValueError(
            f"Path traversal blocked: {target!r} escapes {base_dir!r}."
        ) from exc
    return resolved_target


def estimate_tokens(text: str) -> int:
    """Deterministic stdlib-only token estimator (~4 chars per token)."""
    if not text or not text.strip():
        return 0
    return max(1, (len(text) + 3) // 4)


def format_token_estimate(tokens: int) -> str:
    """Format a token count as '~N tok'."""
    return f"~{tokens} tok"


def _validate_prompt_name(name: str) -> str:
    """Validate and normalize a prompt name, blocking path traversal."""
    if "\x00" in name:
        raise ValueError(f"Invalid prompt name {name!r}: null bytes are forbidden.")
    cleaned = name.strip()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or cleaned.endswith(".")
        or _contains_bucket_a_path(cleaned)
        or not _VALID_NAME_RE.match(cleaned)
    ):
        raise ValueError(
            f"Invalid prompt name {name!r}: must match [A-Za-z0-9][A-Za-z0-9_.-]* "
            "and must not contain path separators, drive prefixes, or '..'."
        )
    return cleaned


def _parse_frontmatter(raw_text: str) -> tuple[str, tuple[str, ...], str]:
    """Parse optional YAML-like frontmatter, returning (summary, tags, body)."""
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    if "\x00" in normalized:
        raise ValueError("Malformed prompt content: null bytes are forbidden.")
    if not normalized.startswith("---\n"):
        return "", (), normalized

    end_idx = normalized.find("\n---\n", 4)
    if end_idx == -1:
        if normalized.endswith("\n---"):
            header_block = normalized[4:-4]
            body = ""
        else:
            raise ValueError("Malformed frontmatter: missing closing '---' delimiter.")
    else:
        header_block = normalized[4:end_idx]
        body = normalized[end_idx + 5 :]

    summary = ""
    tags: list[str] = []
    for line in header_block.splitlines():
        stripped = line.strip()
        if not stripped or ":" not in stripped:
            continue
        key, _, val = stripped.partition(":")
        key_lower = key.strip().lower()
        val_clean = val.strip().strip('"').strip("'")
        if key_lower == "summary":
            if _contains_bucket_a_path(val_clean):
                raise ValueError("Malformed frontmatter: summary contains a machine-local path.")
            summary = val_clean
        elif key_lower == "tags":
            inner = val_clean.strip("[]")
            parsed_tags = [
                item.strip().strip('"').strip("'")
                for item in inner.split(",")
                if item.strip()
            ]
            if any(_contains_bucket_a_path(tag) for tag in parsed_tags):
                raise ValueError("Malformed frontmatter: tags contain a machine-local path.")
            tags = parsed_tags
    return summary, tuple(tags), body


def _entry_from_preset(preset: PromptPreset) -> PromptEntry:
    return PromptEntry(
        name=preset.name,
        content=preset.content,
        scope=preset.scope,
        summary=preset.summary,
        path=None,
        tags=preset.tags,
        tokens=estimate_tokens(preset.content),
    )


@dataclass(frozen=True)
class PromptEntry:
    """A single prompt stored in repo, global, or builtin scope."""

    name: str
    content: str
    scope: str
    summary: str = ""
    path: str | None = None
    tags: tuple[str, ...] = ()
    tokens: int = 0
    auto_invoke_normalized_count: int = 0
    auto_invoke_commands: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "content": self.content,
            "scope": self.scope,
            "summary": self.summary,
            "path": self.path,
            "tags": list(self.tags),
            "tokens": self.tokens,
            "auto_invoke_normalized_count": self.auto_invoke_normalized_count,
            "auto_invoke_commands": list(self.auto_invoke_commands),
        }


@dataclass(frozen=True)
class ResolvedRef:
    """Resolution outcome for a single @prompt:<Name> reference."""

    name: str
    entry: PromptEntry | None
    tokens: int = 0
    suggestions: tuple[str, ...] = ()


@dataclass(frozen=True)
class PromptResolution:
    """Result of resolving all @prompt:<Name> references in a text."""

    original_text: str
    expanded_text: str
    resolved: tuple[PromptEntry, ...]
    missing: dict[str, tuple[str, ...]]
    total_tokens: int
    receipt: str


@dataclass
class ImportReport:
    """Summary of importing prompt files from a folder."""

    imported: list[str]
    skipped: list[str]
    total_tokens: int
    scope: str
    auto_invoke_normalized_count: int = 0
    auto_invoke_commands: list[str] = field(default_factory=list)


class PromptVault:
    """Multi-scope prompt vault with precedence: repo > global > builtin."""

    def __init__(
        self,
        repo_root: str | Path | None = None,
        global_dir: str | Path | None = None,
    ) -> None:
        base_repo = Path(repo_root) if repo_root is not None else Path.cwd()
        self.repo_root: Path = base_repo
        self.repo_dir: Path = base_repo / ".ops" / "prompts"

        if global_dir is not None:
            self.global_dir: Path = Path(global_dir)
        else:
            env_dir = os.environ.get("FRACTALPUS_PROMPTS_GLOBAL_DIR")
            if env_dir:
                self.global_dir = Path(env_dir)
            else:
                self.global_dir = Path.home() / ".config" / "fractalpus" / "prompts"

    def _scope_dir(self, scope: str) -> Path:
        if scope == "repo":
            return self.repo_dir
        if scope == "global":
            return self.global_dir
        if scope == "builtin":
            raise ValueError("Cannot mutate built-in prompts; use scope='repo' or 'global'.")
        raise ValueError(f"Unknown scope {scope!r}; expected one of {_VALID_SCOPES}.")

    def _read_dir(self, directory: Path, scope: str) -> dict[str, PromptEntry]:
        entries: dict[str, PromptEntry] = {}
        if not directory.is_dir():
            return entries

        files = sorted(
            (
                p
                for p in directory.iterdir()
                if p.is_file() and p.suffix.lower() in _SUPPORTED_EXTENSIONS
            ),
            key=lambda p: (p.stem.casefold(), 0 if p.suffix.lower() == ".md" else 1),
        )
        for path in files:
            try:
                _ensure_within_dir(path, directory)
                name = _validate_prompt_name(path.stem)
                raw = path.read_text(encoding="utf-8")
                summary, tags, body = _parse_frontmatter(raw)
            except (ValueError, OSError):
                continue
            key = name.casefold()
            if key in entries:
                continue
            entries[key] = PromptEntry(
                name=name,
                content=body,
                scope=scope,
                summary=summary,
                path=str(path),
                tags=tags,
                tokens=estimate_tokens(body),
            )
        return entries

    def _merged_entries(self) -> dict[str, PromptEntry]:
        merged: dict[str, PromptEntry] = {}
        for preset in BUILTIN_PRESETS.values():
            merged[preset.name.casefold()] = _entry_from_preset(preset)
        merged.update(self._read_dir(self.global_dir, "global"))
        merged.update(self._read_dir(self.repo_dir, "repo"))
        return merged

    def list_prompts(self) -> list[PromptEntry]:
        """List all prompts deduplicated by case-insensitive name (repo > global > builtin)."""
        return sorted(self._merged_entries().values(), key=lambda e: e.name.casefold())

    def get(self, name: str) -> PromptEntry | None:
        """Retrieve a prompt by name (case-insensitive) respecting scope precedence."""
        try:
            cleaned = _validate_prompt_name(name)
        except ValueError:
            return None
        return self._merged_entries().get(cleaned.casefold())

    def save(
        self,
        name: str,
        content: str,
        *,
        scope: str = "repo",
        summary: str = "",
        normalize_auto_invoke: bool = True,
    ) -> PromptEntry:
        """Save a prompt as <name>.md in UTF-8 with LF line endings."""
        cleaned = _validate_prompt_name(name)
        target_dir = self._scope_dir(scope)
        target_dir.mkdir(parents=True, exist_ok=True)

        normalized_content = content.replace("\r\n", "\n").replace("\r", "\n")
        auto_count = 0
        auto_commands: tuple[str, ...] = ()
        if normalize_auto_invoke:
            auto_result = normalize_prompt_auto_invoke(
                normalized_content, repo_root=self.repo_root
            )
            normalized_content = auto_result.text
            auto_count = auto_result.count
            auto_commands = auto_result.converted_commands

        if "\x00" in content or "\x00" in summary:
            raise ValueError("Prompt content and summary must not contain null bytes.")
        if _contains_bucket_a_path(summary):
            raise ValueError("Prompt summary must not contain a machine-local path.")

        if summary and not normalized_content.startswith("---\n"):
            file_text = f"---\nsummary: {summary}\n---\n{normalized_content}"
        else:
            file_text = normalized_content

        target_path = _ensure_within_dir(target_dir / f"{cleaned}.md", target_dir)
        with target_path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(file_text)

        parsed_summary, tags, body = _parse_frontmatter(file_text)
        return PromptEntry(
            name=cleaned,
            content=body,
            scope=scope,
            summary=parsed_summary or summary,
            path=str(target_path),
            tags=tags,
            tokens=estimate_tokens(body),
            auto_invoke_normalized_count=auto_count,
            auto_invoke_commands=auto_commands,
        )

    def delete(self, name: str, *, scope: str = "repo") -> bool:
        """Delete a prompt (.md or .txt) from the specified scope."""
        cleaned = _validate_prompt_name(name)
        target_dir = self._scope_dir(scope)
        if not target_dir.is_dir():
            return False

        deleted = False
        target_key = cleaned.casefold()
        for path in list(target_dir.iterdir()):
            if (
                path.is_file()
                and path.suffix.lower() in _SUPPORTED_EXTENSIONS
                and path.stem.casefold() == target_key
            ):
                safe_path = _ensure_within_dir(path, target_dir)
                safe_path.unlink()
                deleted = True
        return deleted

    def import_folder(
        self,
        folder: str | Path,
        *,
        scope: str = "repo",
        overwrite: bool = False,
        normalize_auto_invoke: bool = True,
    ) -> ImportReport:
        """Import .md and .txt files from a folder into the specified scope."""
        source_dir = Path(folder)
        if not source_dir.is_dir():
            raise FileNotFoundError(f"Prompt import folder not found: {source_dir}")

        target_dir = self._scope_dir(scope)
        existing = self._read_dir(target_dir, scope)

        imported: list[str] = []
        skipped: list[str] = []
        total_tokens = 0
        auto_count = 0
        auto_commands: list[str] = []
        auto_commands_seen: set[str] = set()

        files = sorted(
            (
                p
                for p in source_dir.iterdir()
                if p.is_file() and p.suffix.lower() in _SUPPORTED_EXTENSIONS
            ),
            key=lambda p: p.name.casefold(),
        )

        for src in files:
            try:
                name = _validate_prompt_name(src.stem)
            except ValueError:
                skipped.append(src.name)
                continue

            key = name.casefold()
            if key in existing and not overwrite:
                skipped.append(name)
                continue

            raw = src.read_text(encoding="utf-8")
            entry = self.save(
                name,
                raw,
                scope=scope,
                normalize_auto_invoke=normalize_auto_invoke,
            )
            existing[key] = entry
            imported.append(entry.name)
            total_tokens += entry.tokens
            auto_count += entry.auto_invoke_normalized_count
            for cmd in entry.auto_invoke_commands:
                if cmd not in auto_commands_seen:
                    auto_commands_seen.add(cmd)
                    auto_commands.append(cmd)

        return ImportReport(
            imported=imported,
            skipped=skipped,
            total_tokens=total_tokens,
            scope=scope,
            auto_invoke_normalized_count=auto_count,
            auto_invoke_commands=auto_commands,
        )

    def suggest(self, name: str, limit: int = 3) -> list[str]:
        """Return fuzzy typo suggestions for a prompt name (case-insensitive)."""
        merged = self._merged_entries()
        if not merged or not name.strip():
            return []

        lower_to_canonical = {key: entry.name for key, entry in merged.items()}
        matches = difflib.get_close_matches(
            name.strip().casefold(),
            list(lower_to_canonical.keys()),
            n=limit,
            cutoff=0.5,
        )
        return [lower_to_canonical[m] for m in matches]

    def resolve_text(self, text: str) -> PromptResolution:
        """Expand all @prompt:<Name> references and return a PromptResolution."""
        merged = self._merged_entries()
        resolved_by_key: dict[str, PromptEntry] = {}
        missing: dict[str, tuple[str, ...]] = {}

        if "@prompt:" in text:
            allowed_refs = {name.casefold() for name in extract_prompt_anchors(text)}

            def _replace(match: re.Match[str]) -> str:
                ref_name = match.group(1)
                lookup_name = ref_name
                if lookup_name.casefold() not in allowed_refs:
                    stripped = lookup_name.rstrip(".")
                    if stripped.casefold() not in allowed_refs:
                        return match.group(0)
                    lookup_name = stripped
                entry = merged.get(lookup_name.casefold())
                if entry is None:
                    if lookup_name not in missing:
                        missing[lookup_name] = tuple(self.suggest(lookup_name))
                    return match.group(0)
                resolved_by_key.setdefault(entry.name.casefold(), entry)
                return entry.content + ref_name[len(lookup_name) :]

            expanded_text = _PROMPT_REF_RE.sub(_replace, text)
        else:
            expanded_text = text

        resolved_entries = tuple(resolved_by_key.values())
        total_tokens = sum(entry.tokens for entry in resolved_entries)

        receipt_parts = [
            f"{entry.name} ({entry.scope}, {format_token_estimate(entry.tokens)})"
            for entry in resolved_entries
        ]
        if receipt_parts:
            receipt = (
                f"Resolved {len(resolved_entries)} prompt(s) "
                f"[{format_token_estimate(total_tokens)}]: "
                + ", ".join(receipt_parts)
            )
        else:
            receipt = "No prompts resolved."

        return PromptResolution(
            original_text=text,
            expanded_text=expanded_text,
            resolved=resolved_entries,
            missing=missing,
            total_tokens=total_tokens,
            receipt=receipt,
        )
