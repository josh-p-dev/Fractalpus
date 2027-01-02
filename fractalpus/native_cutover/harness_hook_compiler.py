"""Declarative Canonical 6-Harness Hook Compiler.

Compiles a single canonical hook specification (``hooks.spec.json``-compatible
dict or :class:`CanonicalHookSpec`) into target-native configurations for:

- ``antigravity`` -> ``hooks.json``
- ``claude-code`` -> ``.claude/settings.json``
- ``codex`` -> ``.codex/hooks.json``
- ``cursor`` -> ``.cursor/hooks.json``
- ``windsurf`` -> ``.windsurf/hooks.json``
- ``gemini-cli`` -> ``.gemini/settings.json``

Supports non-destructive merge (preserving unrelated user settings), ``.bak``
backups, atomic ``os.replace`` writes, and byte-exact drift checks.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SPEC_SCHEMA_VERSION = "1.0"

TARGET_RELATIVE_PATHS: dict[str, str] = {
    "antigravity": "hooks.json",
    "claude-code": ".claude/settings.json",
    "codex": ".codex/hooks.json",
    "cursor": ".cursor/hooks.json",
    "windsurf": ".windsurf/hooks.json",
    "gemini-cli": ".gemini/settings.json",
}

SUPPORTED_TARGETS: tuple[str, ...] = tuple(TARGET_RELATIVE_PATHS.keys())

_CANONICAL_EVENT_MAP: dict[str, dict[str, str]] = {
    "antigravity": {
        "pre_tool_use": "PreToolUse",
        "post_tool_use": "PostToolUse",
        "pre_invocation": "PreInvocation",
        "post_invocation": "PostInvocation",
        "session_start": "SessionStart",
        "session_end": "SessionEnd",
        "stop": "Stop",
    },
    "claude-code": {
        "pre_tool_use": "PreToolUse",
        "post_tool_use": "PostToolUse",
        "pre_invocation": "UserPromptSubmit",
        "post_invocation": "Stop",
        "session_start": "SessionStart",
        "session_end": "SessionEnd",
        "stop": "Stop",
    },
    "codex": {
        "pre_tool_use": "PreToolUse",
        "post_tool_use": "PostToolUse",
        "pre_invocation": "UserPromptSubmit",
        "post_invocation": "Stop",
        "session_start": "SessionStart",
        "session_end": "SessionEnd",
        "stop": "Stop",
    },
    "cursor": {
        "pre_tool_use": "beforeShellExecution",
        "post_tool_use": "afterShellExecution",
        "pre_invocation": "beforeSubmitPrompt",
        "post_invocation": "stop",
        "session_start": "sessionStart",
        "session_end": "sessionEnd",
        "stop": "stop",
    },
    "windsurf": {
        "pre_tool_use": "pre_run_command",
        "post_tool_use": "post_run_command",
        "pre_invocation": "pre_user_prompt",
        "post_invocation": "post_cascade_response",
        "session_start": "session_start",
        "session_end": "session_end",
        "stop": "post_cascade_response",
    },
    "gemini-cli": {
        "pre_tool_use": "BeforeTool",
        "post_tool_use": "AfterTool",
        "pre_invocation": "BeforeAgent",
        "post_invocation": "AfterAgent",
        "session_start": "SessionStart",
        "session_end": "SessionEnd",
        "stop": "AfterAgent",
    },
}


class HookSpecError(ValueError):
    """Raised when a canonical hook spec or target selection is invalid."""


@dataclass(frozen=True)
class CanonicalHookEntry:
    """A single declarative hook rule in the canonical spec."""

    event: str
    command: str
    matcher: str = ""
    timeout_ms: int | None = None
    enabled: bool = True
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "event": self.event,
            "command": self.command,
            "enabled": self.enabled,
        }
        if self.matcher:
            payload["matcher"] = self.matcher
        if self.timeout_ms is not None:
            payload["timeout_ms"] = self.timeout_ms
        if self.description:
            payload["description"] = self.description
        return payload


@dataclass(frozen=True)
class CanonicalHookSpec:
    """Canonical multi-harness hook specification."""

    schema_version: str = SPEC_SCHEMA_VERSION
    hooks: tuple[CanonicalHookEntry, ...] = field(default_factory=tuple)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "hooks": [entry.to_dict() for entry in self.hooks],
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class SyncReport:
    """Result summary for ``sync_harnesses``."""

    ok: bool
    check_only: bool
    targets: tuple[str, ...]
    written: tuple[str, ...]
    drifted: tuple[str, ...]
    backups: tuple[str, ...]
    unchanged: tuple[str, ...]

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "check_only": self.check_only,
            "targets": list(self.targets),
            "written": list(self.written),
            "drifted": list(self.drifted),
            "backups": list(self.backups),
            "unchanged": list(self.unchanged),
        }


def default_canonical_spec() -> CanonicalHookSpec:
    """Return a minimal valid default canonical hook specification."""
    return CanonicalHookSpec(
        schema_version=SPEC_SCHEMA_VERSION,
        hooks=(
            CanonicalHookEntry(
                event="session_start",
                command="python hooks/session_start.py",
                description="Initialize Fractalpus session context.",
            ),
            CanonicalHookEntry(
                event="pre_tool_use",
                command="python hooks/pre_tool_use_dispatcher.py",
                matcher="*",
                description="Pre-tool safety and policy gate.",
            ),
        ),
        metadata={"generator": "fractalpus.native_cutover.harness_hook_compiler"},
    )


def validate_spec(spec: CanonicalHookSpec | Mapping[str, Any]) -> CanonicalHookSpec:
    """Validate and normalize a canonical hook spec into :class:`CanonicalHookSpec`."""
    if isinstance(spec, CanonicalHookSpec):
        entries = spec.hooks
        schema_version = spec.schema_version
        metadata = dict(spec.metadata)
    elif isinstance(spec, Mapping):
        if "hooks" not in spec:
            raise HookSpecError("Canonical hook spec missing required 'hooks' key.")
        raw_hooks = spec["hooks"]
        if not isinstance(raw_hooks, list):
            raise HookSpecError("Canonical hook spec 'hooks' must be a list.")
        schema_version = str(spec.get("schema_version", SPEC_SCHEMA_VERSION))
        raw_meta = spec.get("metadata", {})
        if not isinstance(raw_meta, Mapping):
            raise HookSpecError("Canonical hook spec 'metadata' must be a mapping.")
        metadata = dict(raw_meta)
        parsed: list[CanonicalHookEntry] = []
        for idx, item in enumerate(raw_hooks):
            if not isinstance(item, Mapping):
                raise HookSpecError(f"Hook entry at index {idx} must be a mapping.")
            event = item.get("event")
            command = item.get("command")
            if not isinstance(event, str) or not event.strip():
                raise HookSpecError(f"Hook entry at index {idx} missing non-empty 'event'.")
            if not isinstance(command, str) or not command.strip():
                raise HookSpecError(f"Hook entry at index {idx} missing non-empty 'command'.")
            matcher = str(item.get("matcher", ""))
            timeout_raw = item.get("timeout_ms")
            timeout_ms: int | None = None
            if timeout_raw is not None:
                if not isinstance(timeout_raw, int) or isinstance(timeout_raw, bool) or timeout_raw <= 0:
                    raise HookSpecError(
                        f"Hook entry at index {idx} has invalid 'timeout_ms': {timeout_raw!r}"
                    )
                timeout_ms = timeout_raw
            enabled = item.get("enabled", True)
            if not isinstance(enabled, bool):
                raise HookSpecError(f"Hook entry at index {idx} 'enabled' must be a bool.")
            description = str(item.get("description", ""))
            parsed.append(
                CanonicalHookEntry(
                    event=event.strip(),
                    command=command.strip(),
                    matcher=matcher,
                    timeout_ms=timeout_ms,
                    enabled=enabled,
                    description=description,
                )
            )
        entries = tuple(parsed)
    else:
        raise HookSpecError(f"Unsupported spec type: {type(spec).__name__}")

    if not schema_version.strip():
        raise HookSpecError("Canonical hook spec 'schema_version' must be non-empty.")

    for idx, entry in enumerate(entries):
        if not entry.event.strip():
            raise HookSpecError(f"Hook entry at index {idx} missing non-empty 'event'.")
        if not entry.command.strip():
            raise HookSpecError(f"Hook entry at index {idx} missing non-empty 'command'.")

    return CanonicalHookSpec(
        schema_version=schema_version,
        hooks=entries,
        metadata=metadata,
    )


def load_spec(path: str | Path) -> CanonicalHookSpec:
    """Load and validate a canonical hook spec JSON file."""
    spec_path = Path(path)
    try:
        raw_text = spec_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HookSpecError(f"Failed to read hook spec '{spec_path}': {exc}") from exc
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise HookSpecError(f"Invalid JSON in hook spec '{spec_path}': {exc}") from exc
    return validate_spec(data)


def resolve_targets(targets: Sequence[str] | None = None, *, all_targets: bool = False) -> tuple[str, ...]:
    """Validate and return normalized target names."""
    if all_targets or not targets:
        return SUPPORTED_TARGETS
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in targets:
        name = raw.strip().lower()
        if name not in TARGET_RELATIVE_PATHS:
            valid = ", ".join(SUPPORTED_TARGETS)
            raise HookSpecError(f"Unknown harness target '{raw}'. Valid targets: {valid}")
        if name not in seen:
            seen.add(name)
            resolved.append(name)
    return tuple(resolved)


def _group_hooks_for_target(spec: CanonicalHookSpec, target: str) -> dict[str, list[dict[str, Any]]]:
    event_map = _CANONICAL_EVENT_MAP[target]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in spec.hooks:
        if not entry.enabled:
            continue
        target_event = event_map.get(entry.event.lower(), entry.event)
        hook_obj: dict[str, Any] = {
            "type": "command",
            "command": entry.command,
        }
        if entry.timeout_ms is not None:
            hook_obj["timeout"] = entry.timeout_ms
        if target in {"claude-code", "codex", "gemini-cli"}:
            wrapper: dict[str, Any] = {"hooks": [hook_obj]}
            if entry.matcher:
                wrapper["matcher"] = entry.matcher
            grouped.setdefault(target_event, []).append(wrapper)
        elif target == "cursor":
            cursor_obj: dict[str, Any] = {"command": entry.command}
            if entry.matcher:
                cursor_obj["matcher"] = entry.matcher
            grouped.setdefault(target_event, []).append(cursor_obj)
        else:
            ag_obj: dict[str, Any] = {"command": entry.command}
            if entry.matcher:
                ag_obj["matcher"] = entry.matcher
            if entry.timeout_ms is not None:
                ag_obj["timeout_ms"] = entry.timeout_ms
            grouped.setdefault(target_event, []).append(ag_obj)
    return grouped


def _emit_antigravity(spec: CanonicalHookSpec) -> dict[str, Any]:
    return {
        "hooks": _group_hooks_for_target(spec, "antigravity"),
    }


def _emit_claude_code(spec: CanonicalHookSpec) -> dict[str, Any]:
    return {
        "hooks": _group_hooks_for_target(spec, "claude-code"),
    }


def _emit_codex(spec: CanonicalHookSpec) -> dict[str, Any]:
    return {
        "hooks": _group_hooks_for_target(spec, "codex"),
    }


def _emit_cursor(spec: CanonicalHookSpec) -> dict[str, Any]:
    return {
        "version": 1,
        "hooks": _group_hooks_for_target(spec, "cursor"),
    }


def _emit_windsurf(spec: CanonicalHookSpec) -> dict[str, Any]:
    return {
        "hooks": _group_hooks_for_target(spec, "windsurf"),
    }


def _emit_gemini_cli(spec: CanonicalHookSpec) -> dict[str, Any]:
    return {
        "hooks": _group_hooks_for_target(spec, "gemini-cli"),
    }


EmitterFn = Callable[[CanonicalHookSpec], dict[str, Any]]

TARGET_EMITTERS: dict[str, EmitterFn] = {
    "antigravity": _emit_antigravity,
    "claude-code": _emit_claude_code,
    "codex": _emit_codex,
    "cursor": _emit_cursor,
    "windsurf": _emit_windsurf,
    "gemini-cli": _emit_gemini_cli,
}


def compile_harness(spec: CanonicalHookSpec | Mapping[str, Any], target: str) -> dict[str, Any]:
    """Compile a canonical hook spec for a single target harness."""
    normalized = validate_spec(spec)
    (resolved_target,) = resolve_targets((target,))
    return TARGET_EMITTERS[resolved_target](normalized)


def compile_all_harnesses(
    spec: CanonicalHookSpec | Mapping[str, Any],
    targets: Sequence[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compile a canonical hook spec for all (or selected) target harnesses."""
    normalized = validate_spec(spec)
    selected = resolve_targets(targets, all_targets=targets is None)
    return {name: TARGET_EMITTERS[name](normalized) for name in selected}


_MANAGED_PREFIX_MARKERS: tuple[str, ...] = (
    "hooks/guards/",
    "fractalpus/hooks/",
    "plugins/fractalpus/",
    "fractalpus-hook",
)


def _derive_managed_command_markers() -> tuple[str, ...]:
    """Derive Fractalpus-managed hook script markers dynamically from repo hooks and default spec."""
    markers: set[str] = set(_MANAGED_PREFIX_MARKERS)
    repo_root = Path(__file__).resolve().parents[2]
    hooks_dir = repo_root / "hooks"
    if hooks_dir.is_dir():
        for py_file in hooks_dir.glob("*.py"):
            if not py_file.name.startswith("_"):
                markers.add(f"hooks/{py_file.name}".lower())
    for entry in default_canonical_spec().hooks:
        norm = _normalize_cmd(entry.command).lower()
        for token in norm.split():
            if token.startswith("hooks/") and token.endswith(".py"):
                markers.add(token)
    return tuple(sorted(markers))


def _normalize_cmd(cmd: Any) -> str:
    return str(cmd).strip().replace("\\", "/") if isinstance(cmd, str) else ""


def _is_managed_command(cmd: str, compiled_commands: set[str]) -> bool:
    norm = _normalize_cmd(cmd)
    if not norm:
        return False
    if norm in compiled_commands:
        return True
    low = norm.lower()
    return any(marker in low for marker in _derive_managed_command_markers())


def _is_managed_hook_dict(obj: Mapping[str, Any], compiled_commands: set[str]) -> bool:
    for owner_key in ("managed_by", "_managed_by", "owner"):
        val = obj.get(owner_key)
        if isinstance(val, str) and val.strip().lower() == "fractalpus":
            return True
    cmd = obj.get("command")
    if isinstance(cmd, str) and _is_managed_command(cmd, compiled_commands):
        return True
    return False


def _filter_user_hook_entry(entry: Any, compiled_commands: set[str]) -> Any | None:
    """Return ``entry`` with Fractalpus-managed hooks removed, or ``None`` if fully managed."""
    if not isinstance(entry, Mapping):
        return entry
    # Direct flat hook object (Antigravity, Cursor, Windsurf, or bare command object).
    nested = entry.get("hooks")
    if isinstance(nested, list):
        kept_nested = [
            item
            for item in nested
            if not (isinstance(item, Mapping) and _is_managed_hook_dict(item, compiled_commands))
        ]
        if not kept_nested:
            return None
        if len(kept_nested) != len(nested):
            updated = dict(entry)
            updated["hooks"] = kept_nested
            return updated
        return entry
    if _is_managed_hook_dict(entry, compiled_commands):
        return None
    return entry


def _collect_compiled_commands(compiled_hooks: Mapping[str, Any]) -> set[str]:
    cmds: set[str] = set()
    for entries in compiled_hooks.values():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            cmd = entry.get("command")
            if isinstance(cmd, str) and cmd.strip():
                cmds.add(_normalize_cmd(cmd))
            nested = entry.get("hooks")
            if isinstance(nested, list):
                for item in nested:
                    if isinstance(item, Mapping):
                        icmd = item.get("command")
                        if isinstance(icmd, str) and icmd.strip():
                            cmds.add(_normalize_cmd(icmd))
    return cmds


def _merge_payload(existing: Mapping[str, Any] | None, compiled: Mapping[str, Any]) -> dict[str, Any]:
    """Non-destructively merge compiled Fractalpus hooks into existing user settings.

    Replaces only Fractalpus-managed hook entries within each event array and
    preserves 100% of user-authored hook entries (flat or nested matcher shape)
    as well as unrelated top-level keys.
    """
    merged: dict[str, Any] = dict(existing) if existing is not None else {}
    for key, value in compiled.items():
        if key != "hooks" or not isinstance(value, Mapping):
            merged[key] = value
            continue
        existing_hooks = merged.get("hooks")
        if not isinstance(existing_hooks, Mapping):
            merged["hooks"] = dict(value)
            continue
        compiled_commands = _collect_compiled_commands(value)
        merged_hooks: dict[str, Any] = {}
        # Preserve all existing events (stripping only Fractalpus-managed entries from events we also compile).
        for event_name, event_entries in existing_hooks.items():
            if not isinstance(event_entries, list):
                merged_hooks[event_name] = event_entries
                continue
            if event_name in value:
                kept = [
                    filtered
                    for item in event_entries
                    if (filtered := _filter_user_hook_entry(item, compiled_commands)) is not None
                ]
                merged_hooks[event_name] = kept
            else:
                merged_hooks[event_name] = list(event_entries)
        # Append newly compiled Fractalpus entries for each event (idempotent on repeat sync).
        for event_name, compiled_entries in value.items():
            if not isinstance(compiled_entries, list):
                merged_hooks[event_name] = compiled_entries
                continue
            current = merged_hooks.get(event_name)
            if isinstance(current, list):
                merged_hooks[event_name] = [*current, *compiled_entries]
            else:
                merged_hooks[event_name] = list(compiled_entries)
        merged["hooks"] = merged_hooks
    return merged


def _serialize_json(payload: Mapping[str, Any]) -> bytes:
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    return text.encode("utf-8")


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def sync_harnesses(
    spec: CanonicalHookSpec | Mapping[str, Any],
    output_dir: str | Path,
    *,
    targets: Sequence[str] | None = None,
    all_targets: bool = False,
    check: bool = False,
) -> SyncReport:
    """Write or byte-exact drift-check compiled harness configs under ``output_dir``."""
    normalized = validate_spec(spec)
    selected = resolve_targets(targets, all_targets=all_targets or targets is None)
    base_dir = Path(output_dir)

    written: list[str] = []
    drifted: list[str] = []
    backups: list[str] = []
    unchanged: list[str] = []

    for name in selected:
        compiled = TARGET_EMITTERS[name](normalized)
        target_path = base_dir / TARGET_RELATIVE_PATHS[name]
        existing_obj: dict[str, Any] | None = None
        existing_bytes: bytes | None = None

        if target_path.exists():
            existing_bytes = target_path.read_bytes()
            try:
                parsed = json.loads(existing_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed = None
            if isinstance(parsed, dict):
                existing_obj = parsed

        merged = _merge_payload(existing_obj, compiled)
        desired_bytes = _serialize_json(merged)

        if existing_bytes is not None and existing_bytes == desired_bytes:
            unchanged.append(name)
            continue

        if check:
            drifted.append(name)
            continue

        if existing_bytes is not None:
            backup_path = target_path.with_name(f"{target_path.name}.bak")
            shutil.copy2(target_path, backup_path)
            backups.append(str(backup_path))

        _atomic_write_bytes(target_path, desired_bytes)
        written.append(name)

    ok = len(drifted) == 0 if check else True
    return SyncReport(
        ok=ok,
        check_only=check,
        targets=selected,
        written=tuple(written),
        drifted=tuple(drifted),
        backups=tuple(backups),
        unchanged=tuple(unchanged),
    )


__all__ = [
    "SPEC_SCHEMA_VERSION",
    "SUPPORTED_TARGETS",
    "TARGET_EMITTERS",
    "TARGET_RELATIVE_PATHS",
    "CanonicalHookEntry",
    "CanonicalHookSpec",
    "HookSpecError",
    "SyncReport",
    "compile_all_harnesses",
    "compile_harness",
    "default_canonical_spec",
    "load_spec",
    "resolve_targets",
    "sync_harnesses",
    "validate_spec",
]
