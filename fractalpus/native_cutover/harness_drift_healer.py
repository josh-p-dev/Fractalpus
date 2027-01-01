"""Bidirectional 5-Harness Config Drift Auto-Healer with Atomic ``.bak`` Preservation.

Detects and non-destructively heals IDE-clobbered Fractalpus hook and MCP
server entries across:

- ``antigravity`` -> ``hooks.json`` (JSON)
- ``claude-code`` -> ``.claude/settings.json`` (JSON)
- ``codex`` -> ``.codex/hooks.json`` (JSON) and ``.codex/config.toml`` (TOML)
- ``cursor`` -> ``.cursor/hooks.json`` (JSON)
- ``gemini-cli`` -> ``.gemini/settings.json`` (JSON)

Preserves 100% of custom user keys, custom user hook entries, custom user MCP
servers, and TOML comments outside the Fractalpus-managed section.
Writes ``.bak`` backups before mutating existing files and commits updates
atomically via temp-file + ``fsync`` + ``os.replace``.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomllib

from fractalpus.native_cutover.harness_hook_compiler import (
    SUPPORTED_TARGETS,
    TARGET_RELATIVE_PATHS,
    CanonicalHookSpec,
    compile_harness,
    default_canonical_spec,
    validate_spec,
)

DEFAULT_MCP_SERVER_NAME = "fractalpus"
DEFAULT_MCP_KEY = "mcpServers"
DEFAULT_CODEX_TOML_RELPATH = ".codex/config.toml"
_FRACTALPUS_HOOK_MARKER = "fractalpus"

_SECTION_HEADER_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")


def default_canonical_mcp_entry() -> dict[str, Any]:
    """Return the default canonical Fractalpus MCP server configuration."""
    return {
        "command": "fractalpus",
        "args": ["mcp", "serve"],
    }


@dataclass(frozen=True)
class HarnessDriftItem:
    """Per-file drift inspection record."""

    target: str
    path: str
    kind: str
    drifted: bool
    reasons: tuple[str, ...] = field(default_factory=tuple)
    missing_file: bool = False
    invalid_syntax: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "path": self.path,
            "kind": self.kind,
            "drifted": self.drifted,
            "reasons": list(self.reasons),
            "missing_file": self.missing_file,
            "invalid_syntax": self.invalid_syntax,
        }


@dataclass(frozen=True)
class DriftDetectionReport:
    """Structured report returned by :func:`detect_harness_drift`."""

    ok: bool
    targets: tuple[str, ...]
    drifted_harnesses: tuple[str, ...]
    items: tuple[HarnessDriftItem, ...]

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "targets": list(self.targets),
            "drifted_harnesses": list(self.drifted_harnesses),
            "items": [item.to_dict() for item in self.items],
        }


@dataclass(frozen=True)
class HealReport:
    """Structured report returned by :func:`heal_harness_drift`."""

    ok: bool
    targets: tuple[str, ...]
    drifted_harnesses: tuple[str, ...]
    healed_paths: tuple[str, ...]
    backup_paths: tuple[str, ...]
    unchanged_paths: tuple[str, ...]
    verified_clean: bool
    post_heal_report: DriftDetectionReport
    errors: tuple[str, ...] = field(default_factory=tuple)

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "targets": list(self.targets),
            "drifted_harnesses": list(self.drifted_harnesses),
            "healed_paths": list(self.healed_paths),
            "backup_paths": list(self.backup_paths),
            "unchanged_paths": list(self.unchanged_paths),
            "verified_clean": self.verified_clean,
            "post_heal_report": self.post_heal_report.to_dict(),
            "errors": list(self.errors),
        }


def _normalize_targets(targets: Sequence[str] | None) -> tuple[str, ...]:
    if targets is None:
        return SUPPORTED_TARGETS
    selected: list[str] = []
    for raw in targets:
        name = str(raw).strip()
        if name not in TARGET_RELATIVE_PATHS:
            raise ValueError(
                f"Unsupported harness target {name!r}; expected one of {SUPPORTED_TARGETS}."
            )
        if name not in selected:
            selected.append(name)
    return tuple(selected)


def _normalize_spec(spec: CanonicalHookSpec | Mapping[str, Any] | None) -> CanonicalHookSpec:
    if spec is None:
        return default_canonical_spec()
    return validate_spec(spec)


def _normalize_mcp_entry(canonical_mcp: Mapping[str, Any] | None) -> dict[str, Any]:
    if canonical_mcp is None:
        return default_canonical_mcp_entry()
    return dict(canonical_mcp)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write bytes to ``path`` using temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(path))
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _write_backup(path: Path) -> Path:
    """Write ``<path>.bak`` containing the exact current bytes of ``path``."""
    backup_path = path.with_name(f"{path.name}.bak")
    raw = path.read_bytes()
    _atomic_write_bytes(backup_path, raw)
    return backup_path


def _is_fractalpus_hook_entry(entry: Any) -> bool:
    if not isinstance(entry, Mapping):
        return False
    command = entry.get("command")
    if isinstance(command, str) and _FRACTALPUS_HOOK_MARKER in command.lower():
        return True
    description = entry.get("description")
    if isinstance(description, str) and _FRACTALPUS_HOOK_MARKER in description.lower():
        return True
    nested = entry.get("hooks")
    if isinstance(nested, list):
        return any(_is_fractalpus_hook_entry(sub) for sub in nested)
    return False


def _canonical_json_hooks_map(spec: CanonicalHookSpec, target: str) -> dict[str, list[dict[str, Any]]]:
    compiled = compile_harness(spec, target)
    hooks = compiled.get("hooks", {})
    if not isinstance(hooks, Mapping):
        return {}
    result: dict[str, list[dict[str, Any]]] = {}
    for event_name, entries in hooks.items():
        if isinstance(entries, list):
            result[str(event_name)] = [dict(e) for e in entries if isinstance(e, Mapping)]
    return result


def _inspect_json_data(
    data: Mapping[str, Any],
    *,
    canonical_hooks: Mapping[str, list[dict[str, Any]]],
    mcp_key: str,
    mcp_server_name: str,
    canonical_mcp: Mapping[str, Any],
) -> list[str]:
    reasons: list[str] = []

    live_hooks = data.get("hooks")
    if not isinstance(live_hooks, Mapping):
        if canonical_hooks:
            reasons.append("missing_or_invalid_hooks_section")
    else:
        for event_name, expected_entries in canonical_hooks.items():
            live_entries = live_hooks.get(event_name)
            if not isinstance(live_entries, list):
                reasons.append(f"missing_hook_event:{event_name}")
                continue
            live_fp = [dict(e) for e in live_entries if _is_fractalpus_hook_entry(e)]
            if live_fp != list(expected_entries):
                reasons.append(f"hook_drift:{event_name}")

    live_mcp_section = data.get(mcp_key)
    if not isinstance(live_mcp_section, Mapping):
        reasons.append(f"missing_mcp_section:{mcp_key}")
    elif live_mcp_section.get(mcp_server_name) != dict(canonical_mcp):
        reasons.append(f"mcp_drift:{mcp_key}.{mcp_server_name}")

    return reasons


def _merge_json_config(
    existing: Mapping[str, Any] | None,
    *,
    canonical_hooks: Mapping[str, list[dict[str, Any]]],
    mcp_key: str,
    mcp_server_name: str,
    canonical_mcp: Mapping[str, Any],
) -> dict[str, Any]:
    merged: dict[str, Any] = dict(existing) if existing is not None else {}

    existing_hooks = merged.get("hooks")
    merged_hooks: dict[str, Any] = dict(existing_hooks) if isinstance(existing_hooks, Mapping) else {}
    for event_name, expected_entries in canonical_hooks.items():
        live_entries = merged_hooks.get(event_name)
        custom_entries = (
            [e for e in live_entries if not _is_fractalpus_hook_entry(e)]
            if isinstance(live_entries, list)
            else []
        )
        merged_hooks[event_name] = [*custom_entries, *(dict(e) for e in expected_entries)]
    merged["hooks"] = merged_hooks

    existing_mcp = merged.get(mcp_key)
    merged_mcp: dict[str, Any] = dict(existing_mcp) if isinstance(existing_mcp, Mapping) else {}
    merged_mcp[mcp_server_name] = dict(canonical_mcp)
    merged[mcp_key] = merged_mcp

    return merged


def _toml_format_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        inner = ", ".join(_toml_format_value(item) for item in value)
        return f"[{inner}]"
    if isinstance(value, Mapping):
        inner = ", ".join(f"{json.dumps(str(k))} = {_toml_format_value(v)}" for k, v in value.items())
        return "{ " + inner + " }"
    return json.dumps(str(value))


def _render_toml_mcp_section(mcp_server_name: str, canonical_mcp: Mapping[str, Any]) -> list[str]:
    header = f"[mcp_servers.{mcp_server_name}]"
    lines = [header]
    for key, value in canonical_mcp.items():
        lines.append(f"{key} = {_toml_format_value(value)}")
    return lines


def _find_toml_section_bounds(lines: list[str], section_name: str) -> tuple[int, int] | None:
    """Return ``(start_idx, end_idx)`` covering ``[section_name]`` and sub-tables."""
    target_prefix = f"{section_name}."
    start_idx: int | None = None
    for idx, line in enumerate(lines):
        match = _SECTION_HEADER_RE.match(line)
        if not match:
            continue
        header = match.group(1).strip()
        is_target = header == section_name or header.startswith(target_prefix)
        if start_idx is None:
            if is_target:
                start_idx = idx
        elif not is_target:
            return (start_idx, idx)
    if start_idx is not None:
        return (start_idx, len(lines))
    return None


def _heal_codex_toml_text(
    text: str,
    *,
    mcp_server_name: str,
    canonical_mcp: Mapping[str, Any],
) -> str:
    """Replace or append ``[mcp_servers.<name>]`` while preserving all other lines/comments."""
    section_name = f"mcp_servers.{mcp_server_name}"
    rendered_lines = _render_toml_mcp_section(mcp_server_name, canonical_mcp)
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    bounds = _find_toml_section_bounds(lines, section_name)

    if bounds is not None:
        start_idx, end_idx = bounds
        # Preserve trailing blank lines and comment-only lines belonging to the next section.
        cursor = end_idx
        while cursor > start_idx:
            stripped = lines[cursor - 1].strip()
            if not stripped or stripped.startswith("#"):
                cursor -= 1
            else:
                break
        new_lines = [
            *lines[:start_idx],
            *rendered_lines,
            *lines[cursor:end_idx],
            *lines[end_idx:],
        ]
    else:
        trimmed = list(lines)
        while trimmed and not trimmed[-1].strip():
            trimmed.pop()
        new_lines = [*trimmed, "", *rendered_lines] if trimmed else list(rendered_lines)

    return newline.join(new_lines) + newline


def _inspect_codex_toml(
    path: Path,
    *,
    mcp_server_name: str,
    canonical_mcp: Mapping[str, Any],
) -> HarnessDriftItem:
    if not path.exists():
        return HarnessDriftItem(
            target="codex",
            path=str(path),
            kind="codex_toml",
            drifted=True,
            reasons=(f"missing_file:{DEFAULT_CODEX_TOML_RELPATH}",),
            missing_file=True,
        )
    try:
        raw = path.read_text(encoding="utf-8")
        parsed = tomllib.loads(raw)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return HarnessDriftItem(
            target="codex",
            path=str(path),
            kind="codex_toml",
            drifted=True,
            reasons=(f"invalid_toml:{type(exc).__name__}",),
            invalid_syntax=True,
        )
    mcp_servers = parsed.get("mcp_servers")
    if not isinstance(mcp_servers, Mapping):
        return HarnessDriftItem(
            target="codex",
            path=str(path),
            kind="codex_toml",
            drifted=True,
            reasons=(f"missing_toml_section:mcp_servers.{mcp_server_name}",),
        )
    live_entry = mcp_servers.get(mcp_server_name)
    if live_entry != dict(canonical_mcp):
        return HarnessDriftItem(
            target="codex",
            path=str(path),
            kind="codex_toml",
            drifted=True,
            reasons=(f"toml_mcp_drift:mcp_servers.{mcp_server_name}",),
        )
    return HarnessDriftItem(
        target="codex",
        path=str(path),
        kind="codex_toml",
        drifted=False,
    )


def _inspect_json_file(
    target: str,
    path: Path,
    *,
    canonical_hooks: Mapping[str, list[dict[str, Any]]],
    mcp_key: str,
    mcp_server_name: str,
    canonical_mcp: Mapping[str, Any],
) -> HarnessDriftItem:
    if not path.exists():
        return HarnessDriftItem(
            target=target,
            path=str(path),
            kind="json_config",
            drifted=True,
            reasons=(f"missing_file:{TARGET_RELATIVE_PATHS[target]}",),
            missing_file=True,
        )
    try:
        raw = path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return HarnessDriftItem(
            target=target,
            path=str(path),
            kind="json_config",
            drifted=True,
            reasons=(f"invalid_json:{type(exc).__name__}",),
            invalid_syntax=True,
        )
    if not isinstance(parsed, Mapping):
        return HarnessDriftItem(
            target=target,
            path=str(path),
            kind="json_config",
            drifted=True,
            reasons=("invalid_json_root:not_object",),
            invalid_syntax=True,
        )
    reasons = _inspect_json_data(
        parsed,
        canonical_hooks=canonical_hooks,
        mcp_key=mcp_key,
        mcp_server_name=mcp_server_name,
        canonical_mcp=canonical_mcp,
    )
    return HarnessDriftItem(
        target=target,
        path=str(path),
        kind="json_config",
        drifted=bool(reasons),
        reasons=tuple(reasons),
    )


def detect_harness_drift(
    root_dir: str | Path,
    *,
    spec: CanonicalHookSpec | Mapping[str, Any] | None = None,
    targets: Sequence[str] | None = None,
    mcp_server_name: str = DEFAULT_MCP_SERVER_NAME,
    canonical_mcp: Mapping[str, Any] | None = None,
    mcp_key: str = DEFAULT_MCP_KEY,
    include_codex_toml: bool = True,
    codex_toml_relpath: str = DEFAULT_CODEX_TOML_RELPATH,
) -> DriftDetectionReport:
    """Detect hook and MCP drift across the selected harnesses without modifying files."""
    root = Path(root_dir)
    selected_targets = _normalize_targets(targets)
    norm_spec = _normalize_spec(spec)
    norm_mcp = _normalize_mcp_entry(canonical_mcp)

    items: list[HarnessDriftItem] = []
    drifted_harnesses: list[str] = []

    for target in selected_targets:
        json_path = root / TARGET_RELATIVE_PATHS[target]
        canonical_hooks = _canonical_json_hooks_map(norm_spec, target)
        item = _inspect_json_file(
            target,
            json_path,
            canonical_hooks=canonical_hooks,
            mcp_key=mcp_key,
            mcp_server_name=mcp_server_name,
            canonical_mcp=norm_mcp,
        )
        items.append(item)
        if item.drifted and target not in drifted_harnesses:
            drifted_harnesses.append(target)

        if target == "codex" and include_codex_toml:
            toml_path = root / codex_toml_relpath
            toml_item = _inspect_codex_toml(
                toml_path,
                mcp_server_name=mcp_server_name,
                canonical_mcp=norm_mcp,
            )
            items.append(toml_item)
            if toml_item.drifted and target not in drifted_harnesses:
                drifted_harnesses.append(target)

    return DriftDetectionReport(
        ok=len(drifted_harnesses) == 0,
        targets=selected_targets,
        drifted_harnesses=tuple(drifted_harnesses),
        items=tuple(items),
    )


def heal_harness_drift(
    root_dir: str | Path,
    *,
    spec: CanonicalHookSpec | Mapping[str, Any] | None = None,
    targets: Sequence[str] | None = None,
    mcp_server_name: str = DEFAULT_MCP_SERVER_NAME,
    canonical_mcp: Mapping[str, Any] | None = None,
    mcp_key: str = DEFAULT_MCP_KEY,
    include_codex_toml: bool = True,
    codex_toml_relpath: str = DEFAULT_CODEX_TOML_RELPATH,
    create_missing: bool = True,
) -> HealReport:
    """Detect and non-destructively heal Fractalpus drift across selected harnesses.

    - Clean files are never rewritten and produce no ``.bak`` file.
    - Existing drifted files are backed up to ``<path>.bak`` before atomic ``os.replace``.
    - Custom user keys, custom user hooks, custom user MCP servers, and TOML comments
      outside the Fractalpus section are preserved verbatim.
    """
    root = Path(root_dir)
    selected_targets = _normalize_targets(targets)
    norm_spec = _normalize_spec(spec)
    norm_mcp = _normalize_mcp_entry(canonical_mcp)

    initial_report = detect_harness_drift(
        root,
        spec=norm_spec,
        targets=selected_targets,
        mcp_server_name=mcp_server_name,
        canonical_mcp=norm_mcp,
        mcp_key=mcp_key,
        include_codex_toml=include_codex_toml,
        codex_toml_relpath=codex_toml_relpath,
    )

    healed_paths: list[str] = []
    backup_paths: list[str] = []
    unchanged_paths: list[str] = []
    errors: list[str] = []

    for item in initial_report.items:
        path = Path(item.path)
        if not item.drifted:
            unchanged_paths.append(str(path))
            continue

        if item.missing_file and not create_missing:
            unchanged_paths.append(str(path))
            continue

        if item.kind == "json_config":
            canonical_hooks = _canonical_json_hooks_map(norm_spec, item.target)
            existing_data: Mapping[str, Any] | None = None
            if path.exists():
                backup_path = _write_backup(path)
                backup_paths.append(str(backup_path))
                if not item.invalid_syntax:
                    parsed = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(parsed, Mapping):
                        existing_data = parsed

            merged = _merge_json_config(
                existing_data,
                canonical_hooks=canonical_hooks,
                mcp_key=mcp_key,
                mcp_server_name=mcp_server_name,
                canonical_mcp=norm_mcp,
            )
            payload_bytes = (json.dumps(merged, indent=2) + "\n").encode("utf-8")
            _atomic_write_bytes(path, payload_bytes)
            healed_paths.append(str(path))

        elif item.kind == "codex_toml":
            raw_text = ""
            if path.exists():
                backup_path = _write_backup(path)
                backup_paths.append(str(backup_path))
                if not item.invalid_syntax:
                    raw_text = path.read_text(encoding="utf-8")
            healed_text = _heal_codex_toml_text(
                raw_text,
                mcp_server_name=mcp_server_name,
                canonical_mcp=norm_mcp,
            )
            try:
                tomllib.loads(healed_text)
            except tomllib.TOMLDecodeError as exc:
                errors.append(f"post_heal_invalid_toml:{path}:{exc}")
                continue
            _atomic_write_bytes(path, healed_text.encode("utf-8"))
            healed_paths.append(str(path))

    post_heal_report = detect_harness_drift(
        root,
        spec=norm_spec,
        targets=selected_targets,
        mcp_server_name=mcp_server_name,
        canonical_mcp=norm_mcp,
        mcp_key=mcp_key,
        include_codex_toml=include_codex_toml,
        codex_toml_relpath=codex_toml_relpath,
    )
    verified_clean = post_heal_report.ok and not errors

    return HealReport(
        ok=verified_clean,
        targets=selected_targets,
        drifted_harnesses=initial_report.drifted_harnesses,
        healed_paths=tuple(healed_paths),
        backup_paths=tuple(backup_paths),
        unchanged_paths=tuple(unchanged_paths),
        verified_clean=verified_clean,
        post_heal_report=post_heal_report,
        errors=tuple(errors),
    )


__all__ = (
    "DEFAULT_CODEX_TOML_RELPATH",
    "DEFAULT_MCP_KEY",
    "DEFAULT_MCP_SERVER_NAME",
    "DriftDetectionReport",
    "HarnessDriftItem",
    "HealReport",
    "default_canonical_mcp_entry",
    "detect_harness_drift",
    "heal_harness_drift",
)
