"""Deterministic additive 3-way conflict reconciler for Blood registries.

Supports:
- ``fractalpus-native/workspace.blood`` (``members: [...]`` string entries)
- ``fractalpus-native/cli/package.blood`` (``deps: [...]`` ``Dep { ... }`` entries)

Pure Python stdlib. Fails closed with :class:`RegistryReconcileError` on any
deletion relative to base, non-additive modification, conflicting addition,
duplicate entry, path traversal, unresolved git conflict marker, or malformed
registry structure.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

RegistryKind = Literal["workspace", "package"]

_CONFLICT_MARKER_RE = re.compile(r"^(?:<{7}|={7}|>{7})(?:\s|$)")
_DRIVE_LETTER_RE = re.compile(r"^[A-Za-z]:")
_WORKSPACE_MEMBER_RE = re.compile(r'^\s*"([^"]*)"\s*,?\s*$')
_DEP_NAME_RE = re.compile(r'name\s*:\s*"([^"]+)"')
_DEP_PATH_RE = re.compile(r'path\s*:\s*"([^"]*)"')
_WS_COLLAPSE_RE = re.compile(r"\s+")
_WORKSPACE_LIST_RE = re.compile(r"^(\s*members\s*:\s*\[)\s*$")
_PACKAGE_LIST_RE = re.compile(r"^(\s*deps\s*:\s*\[)\s*$")


class RegistryReconcileError(ValueError):
    """Structured fail-closed error for Blood registry validation/reconciliation."""

    def __init__(
        self,
        reason_code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"[{reason_code}] {message}")
        self.reason_code = reason_code
        self.message = message
        self.details: dict[str, Any] = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "reason_code": self.reason_code,
            "message": self.message,
            "details": self.details,
        }


@dataclass(frozen=True)
class ValidationResult:
    """Result of validating a single Blood registry file."""

    kind: RegistryKind
    valid: bool
    entry_count: int
    entries: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.valid,
            "kind": self.kind,
            "entry_count": self.entry_count,
            "entries": list(self.entries),
        }


@dataclass(frozen=True)
class ReconcileResult:
    """Result of a clean additive 3-way Blood registry reconciliation."""

    kind: RegistryKind
    content: str
    base_count: int
    ours_added: tuple[str, ...]
    theirs_added: tuple[str, ...]
    merged_count: int
    added_entries: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "kind": self.kind,
            "base_count": self.base_count,
            "ours_added": list(self.ours_added),
            "theirs_added": list(self.theirs_added),
            "added_entries": list(self.added_entries),
            "merged_count": self.merged_count,
        }


@dataclass(frozen=True)
class _ParsedRegistry:
    kind: RegistryKind
    header_lines: list[str]
    footer_lines: list[str]
    entries: dict[str, str]
    normalized: dict[str, str]
    indent: str
    trailing_newline: bool


def _check_conflict_markers(text: str, label: str) -> None:
    for line_no, line in enumerate(text.splitlines(), start=1):
        if _CONFLICT_MARKER_RE.match(line):
            raise RegistryReconcileError(
                "conflict_marker",
                f"Unresolved git conflict marker in {label} at line {line_no}",
                {"label": label, "line": line_no},
            )


def _validate_workspace_member_path(member: str, label: str) -> None:
    if not member or member.strip() != member:
        raise RegistryReconcileError(
            "invalid_member_path",
            f"Empty or whitespace-padded member path in {label}: {member!r}",
            {"label": label, "member": member},
        )
    if member == ".":
        return
    if member.startswith(("/", "\\")) or _DRIVE_LETTER_RE.match(member):
        raise RegistryReconcileError(
            "path_traversal",
            f"Absolute or drive-prefixed workspace member path in {label}: {member!r}",
            {"label": label, "member": member},
        )
    if "\\" in member:
        raise RegistryReconcileError(
            "path_traversal",
            f"Backslash path separator not allowed in {label}: {member!r}",
            {"label": label, "member": member},
        )
    parts = member.split("/")
    if any(part == ".." for part in parts):
        raise RegistryReconcileError(
            "path_traversal",
            f"Parent traversal '..' not allowed in workspace member in {label}: {member!r}",
            {"label": label, "member": member},
        )
    if any(part == "" for part in parts):
        raise RegistryReconcileError(
            "invalid_member_path",
            f"Empty path segment in workspace member in {label}: {member!r}",
            {"label": label, "member": member},
        )


def _validate_dep_path(dep_name: str, dep_path: str, label: str) -> None:
    if not dep_path or dep_path.strip() != dep_path:
        raise RegistryReconcileError(
            "invalid_dep_path",
            f"Empty or whitespace-padded dep path for {dep_name!r} in {label}: {dep_path!r}",
            {"label": label, "dep": dep_name, "path": dep_path},
        )
    if dep_path.startswith(("/", "\\")) or _DRIVE_LETTER_RE.match(dep_path):
        raise RegistryReconcileError(
            "path_traversal",
            f"Absolute or drive-prefixed dep path for {dep_name!r} in {label}: {dep_path!r}",
            {"label": label, "dep": dep_name, "path": dep_path},
        )
    if "\\" in dep_path:
        raise RegistryReconcileError(
            "path_traversal",
            f"Backslash path separator not allowed for dep {dep_name!r} in {label}: {dep_path!r}",
            {"label": label, "dep": dep_name, "path": dep_path},
        )
    if not dep_path.startswith("../"):
        raise RegistryReconcileError(
            "path_traversal",
            f"Package dep {dep_name!r} in {label} must use single leading '../' sibling prefix: {dep_path!r}",
            {"label": label, "dep": dep_name, "path": dep_path},
        )
    rest = dep_path[3:]
    parts = rest.split("/")
    if not rest or any(part in ("", "..") for part in parts):
        raise RegistryReconcileError(
            "path_traversal",
            f"Dep path for {dep_name!r} in {label} escapes fractalpus-native/: {dep_path!r}",
            {"label": label, "dep": dep_name, "path": dep_path},
        )


def _normalize_dep_entry(entry: str) -> str:
    return _WS_COLLAPSE_RE.sub(" ", entry.strip())


def detect_registry_kind(text: str, path: str | Path | None = None) -> RegistryKind:
    """Detect whether text/path represents a ``workspace.blood`` or ``package.blood``."""
    for line in text.splitlines():
        if _WORKSPACE_LIST_RE.match(line):
            return "workspace"
        if _PACKAGE_LIST_RE.match(line):
            return "package"
    if path is not None:
        name = Path(path).name.lower()
        if name == "workspace.blood":
            return "workspace"
        if name == "package.blood":
            return "package"
    raise RegistryReconcileError(
        "unknown_registry_kind",
        "Could not detect Blood registry kind (expected Workspace members or Package deps)",
        {"path": str(path) if path is not None else None},
    )


def _resolve_kind(
    text: str,
    kind: RegistryKind | Literal["auto"],
    path: str | Path | None = None,
) -> RegistryKind:
    if kind == "auto":
        return detect_registry_kind(text, path=path)
    if kind in ("workspace", "package"):
        return kind
    raise RegistryReconcileError(
        "invalid_kind",
        f"Unsupported registry kind: {kind!r}",
        {"kind": kind},
    )


def _parse_registry(
    text: str,
    kind: RegistryKind,
    label: str,
) -> _ParsedRegistry:
    _check_conflict_markers(text, label)
    trailing_newline = text.endswith("\n")
    lines = text.splitlines()
    list_re = _WORKSPACE_LIST_RE if kind == "workspace" else _PACKAGE_LIST_RE

    start_idx: int | None = None
    for idx, line in enumerate(lines):
        if list_re.match(line):
            start_idx = idx
            break
    if start_idx is None:
        raise RegistryReconcileError(
            "malformed_registry",
            f"Missing {'members' if kind == 'workspace' else 'deps'} list header in {label}",
            {"label": label, "kind": kind},
        )

    end_idx: int | None = None
    for idx in range(start_idx + 1, len(lines)):
        stripped = lines[idx].strip()
        if stripped in ("]", "],"):
            end_idx = idx
            break
    if end_idx is None:
        raise RegistryReconcileError(
            "malformed_registry",
            f"Unclosed {'members' if kind == 'workspace' else 'deps'} list in {label}",
            {"label": label, "kind": kind},
        )

    header_lines = lines[: start_idx + 1]
    footer_lines = lines[end_idx:]
    entries: dict[str, str] = {}
    normalized: dict[str, str] = {}
    default_indent = "    " if kind == "workspace" else "        "
    detected_indent: str | None = None

    for line_no, raw_line in enumerate(lines[start_idx + 1 : end_idx], start=start_idx + 2):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        if detected_indent is None:
            detected_indent = raw_line[: len(raw_line) - len(raw_line.lstrip())]

        if kind == "workspace":
            match = _WORKSPACE_MEMBER_RE.match(raw_line)
            if not match:
                raise RegistryReconcileError(
                    "malformed_entry",
                    f"Malformed workspace member entry in {label} at line {line_no}: {stripped!r}",
                    {"label": label, "line": line_no},
                )
            member = match.group(1)
            _validate_workspace_member_path(member, label)
            if member in entries:
                raise RegistryReconcileError(
                    "duplicate_entry",
                    f"Duplicate workspace member {member!r} in {label} at line {line_no}",
                    {"label": label, "entry": member, "line": line_no},
                )
            entries[member] = member
            normalized[member] = member
        else:
            if not (stripped.startswith("Dep {") and stripped.endswith("}")):
                raise RegistryReconcileError(
                    "malformed_entry",
                    f"Malformed package Dep entry in {label} at line {line_no}: {stripped!r}",
                    {"label": label, "line": line_no},
                )
            name_match = _DEP_NAME_RE.search(stripped)
            if not name_match:
                raise RegistryReconcileError(
                    "malformed_entry",
                    f"Missing dep name in {label} at line {line_no}: {stripped!r}",
                    {"label": label, "line": line_no},
                )
            dep_name = name_match.group(1)
            path_match = _DEP_PATH_RE.search(stripped)
            if path_match:
                _validate_dep_path(dep_name, path_match.group(1), label)
            if dep_name in entries:
                raise RegistryReconcileError(
                    "duplicate_entry",
                    f"Duplicate package dep {dep_name!r} in {label} at line {line_no}",
                    {"label": label, "entry": dep_name, "line": line_no},
                )
            entries[dep_name] = stripped
            normalized[dep_name] = _normalize_dep_entry(stripped)

    return _ParsedRegistry(
        kind=kind,
        header_lines=header_lines,
        footer_lines=footer_lines,
        entries=entries,
        normalized=normalized,
        indent=detected_indent if detected_indent is not None else default_indent,
        trailing_newline=trailing_newline,
    )


def validate_registry(
    text: str,
    *,
    kind: RegistryKind | Literal["auto"] = "auto",
    path: str | Path | None = None,
    label: str | None = None,
) -> ValidationResult:
    """Validate a single Blood registry file and fail closed on any invariant error."""
    effective_label = label or (str(path) if path is not None else "<input>")
    _check_conflict_markers(text, effective_label)
    resolved_kind = _resolve_kind(text, kind, path=path)
    parsed = _parse_registry(text, resolved_kind, effective_label)
    return ValidationResult(
        kind=resolved_kind,
        valid=True,
        entry_count=len(parsed.entries),
        entries=tuple(parsed.entries.keys()),
    )


def _render_registry(parsed: _ParsedRegistry, merged_keys: list[str], merged_entries: dict[str, str]) -> str:
    body_lines: list[str] = []
    if parsed.kind == "workspace":
        for key in merged_keys:
            body_lines.append(f'{parsed.indent}"{merged_entries[key]}",')
    else:
        for key in merged_keys:
            body_lines.append(f"{parsed.indent}{merged_entries[key]}")
    all_lines = [*parsed.header_lines, *body_lines, *parsed.footer_lines]
    rendered = "\n".join(all_lines)
    if parsed.trailing_newline:
        rendered += "\n"
    return rendered


def reconcile_registry(
    base: str,
    ours: str,
    theirs: str,
    *,
    kind: RegistryKind | Literal["auto"] = "auto",
    path: str | Path | None = None,
) -> ReconcileResult:
    """Perform a deterministic strictly-additive 3-way merge of a Blood registry.

    Header and footer lines from ``base`` are preserved verbatim. Entries from
    ``base``, ``ours``, and ``theirs`` are merged in deterministic sorted order.
    """
    _check_conflict_markers(base, "base")
    _check_conflict_markers(ours, "ours")
    _check_conflict_markers(theirs, "theirs")

    base_kind = _resolve_kind(base, kind, path=path)
    ours_kind = _resolve_kind(ours, kind, path=path)
    theirs_kind = _resolve_kind(theirs, kind, path=path)
    if len({base_kind, ours_kind, theirs_kind}) != 1:
        raise RegistryReconcileError(
            "kind_mismatch",
            f"Registry kinds differ across inputs: base={base_kind}, ours={ours_kind}, theirs={theirs_kind}",
            {"base": base_kind, "ours": ours_kind, "theirs": theirs_kind},
        )

    parsed_base = _parse_registry(base, base_kind, "base")
    parsed_ours = _parse_registry(ours, base_kind, "ours")
    parsed_theirs = _parse_registry(theirs, base_kind, "theirs")

    for key, base_norm in parsed_base.normalized.items():
        if key not in parsed_ours.normalized:
            raise RegistryReconcileError(
                "deletion_detected",
                f"Entry {key!r} from base was deleted in ours",
                {"entry": key, "side": "ours"},
            )
        if key not in parsed_theirs.normalized:
            raise RegistryReconcileError(
                "deletion_detected",
                f"Entry {key!r} from base was deleted in theirs",
                {"entry": key, "side": "theirs"},
            )
        if parsed_ours.normalized[key] != base_norm:
            raise RegistryReconcileError(
                "non_additive_modification",
                f"Existing entry {key!r} was modified in ours",
                {"entry": key, "side": "ours"},
            )
        if parsed_theirs.normalized[key] != base_norm:
            raise RegistryReconcileError(
                "non_additive_modification",
                f"Existing entry {key!r} was modified in theirs",
                {"entry": key, "side": "theirs"},
            )

    ours_added = sorted(set(parsed_ours.entries) - set(parsed_base.entries))
    theirs_added = sorted(set(parsed_theirs.entries) - set(parsed_base.entries))

    merged_entries: dict[str, str] = dict(parsed_base.entries)
    for key in ours_added:
        merged_entries[key] = parsed_ours.entries[key]
    for key in theirs_added:
        if key in merged_entries and parsed_theirs.normalized[key] != parsed_ours.normalized[key]:
            raise RegistryReconcileError(
                "conflicting_addition",
                f"Both sides added {key!r} with conflicting definitions",
                {"entry": key},
            )
        merged_entries[key] = parsed_theirs.entries[key]

    merged_keys = sorted(merged_entries)
    added_entries = tuple(sorted(set(ours_added) | set(theirs_added)))
    content = _render_registry(parsed_base, merged_keys, merged_entries)
    return ReconcileResult(
        kind=base_kind,
        content=content,
        base_count=len(parsed_base.entries),
        ours_added=tuple(ours_added),
        theirs_added=tuple(theirs_added),
        merged_count=len(merged_keys),
        added_entries=added_entries,
    )
