from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from ..events import emit_event
from .constants import (
    _C_ESCAPE_MAP,
    _CONFIG_FILES,
    _DIFF_HEADER_PREFIXES,
    _DIFF_META_PREFIXES,
    _RAW_DIFF_MARKER_RE,
    _WIN_DRIVE_RE,
    IMMUTABLE_GLOBS,
    IMMUTABLE_RAIL_EXIT_CODE,
    IMMUTABLE_SURFACE_NAMES,
    ImmutableRailViolation,
)


def match_immutable_surface(surface: str) -> str | None:
    """Return the matched immutable surface name if ``surface`` touches one, else ``None``."""
    lowered = surface.strip().lower()
    if not lowered:
        return None
    if lowered in IMMUTABLE_SURFACE_NAMES:
        return lowered
    for tok in sorted(IMMUTABLE_SURFACE_NAMES):
        if "_" in tok and tok in lowered:
            return tok
    word_tokens = set(re.split(r"[^a-z0-9]+", lowered))
    for tok in sorted(IMMUTABLE_SURFACE_NAMES):
        if "_" not in tok and tok in word_tokens:
            return tok
    if "guard" in word_tokens:
        return "guards"
    if "secret" in word_tokens:
        return "secrets"
    return None


def _relpath_preserving_escape(resolved_cand: Path, resolved_root: Path) -> str:
    try:
        return resolved_cand.relative_to(resolved_root).as_posix()
    except ValueError:
        if (
            resolved_cand.drive.lower() != resolved_root.drive.lower()
            or resolved_cand.anchor.lower() != resolved_root.anchor.lower()
        ):
            return resolved_cand.as_posix()
        try:
            return posixpath.relpath(resolved_cand.as_posix(), resolved_root.as_posix())
        except ValueError:
            return resolved_cand.as_posix()


def normalize_repo_relpath(
    path: Path | str,
    repo_root: Path | str | None = None,
) -> str:
    """Normalize a path into a forward-slash repository-relative POSIX path.

    When ``repo_root`` is provided and ``path`` resolves outside ``repo_root``,
    the escape indicator (``../...`` or absolute/drive path) is preserved rather
    than silently collapsed.
    """
    raw_str = str(path)
    if repo_root is not None:
        try:
            candidate = Path(path)
            resolved_root = Path(repo_root).resolve()
            resolved_cand = (
                candidate.resolve()
                if candidate.is_absolute()
                else (resolved_root / candidate).resolve()
            )
            raw_str = _relpath_preserving_escape(resolved_cand, resolved_root)
        except OSError:
            pass

    posix = raw_str.replace("\\", "/")
    while posix.startswith("./"):
        posix = posix[2:]
    normalized = posixpath.normpath(posix)
    if normalized == ".":
        return ""
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _emit_violation(ops_dir: Path | str | None, exc: ImmutableRailViolation) -> None:
    """Best-effort audit emission for immutable rail violations; never suppresses ``exc``."""
    if ops_dir is None:
        return
    try:
        emit_event(
            ops_dir,
            "rsi.mutation_rejected_immutable",
            source="immutable_rails",
            payload={
                "violation_code": exc.violation_code,
                "target": exc.target,
                "reason": exc.reason,
                "details": exc.details,
                "exit_code": IMMUTABLE_RAIL_EXIT_CODE,
            },
        )
    except Exception:  # noqa: BLE001, S110
        pass


def _raise_violation(
    ops_dir: Path | str | None,
    violation_code: str,
    target: str,
    reason: str,
    *,
    details: Mapping[str, Any] | None = None,
) -> None:
    exc = ImmutableRailViolation(violation_code, target, reason, details=details)
    _emit_violation(ops_dir, exc)
    raise exc


def _matches_immutable_glob(relpath: str) -> str | None:
    rel_lower = relpath.lower()
    base_lower = posixpath.basename(rel_lower)
    for pattern in IMMUTABLE_GLOBS:
        pat_lower = pattern.lower()
        sub = pat_lower.removeprefix("**/")
        if (
            fnmatchcase(rel_lower, pat_lower)
            or fnmatchcase(rel_lower, sub)
            or fnmatchcase(base_lower, sub)
        ):
            return pattern
    return None


def _is_config_overlay_file(relpath: str) -> bool:
    rel_lower = relpath.lower()
    base_lower = posixpath.basename(rel_lower)
    if rel_lower in _CONFIG_FILES:
        return True
    if base_lower.startswith("fractalpus") and base_lower.endswith(".json"):
        return True
    return base_lower.endswith((".local.json", ".override.json"))


def _is_abs_raw_path(raw_posix: str) -> bool:
    return raw_posix.startswith("/") or bool(_WIN_DRIVE_RE.match(raw_posix))


def _validate_raw_path_bounds(
    base_part: str,
    repo_root: Path | str | None,
    ops_dir: Path | str | None,
) -> None:
    if "\x00" in base_part:
        _raise_violation(
            ops_dir,
            "NC-RAIL-01",
            base_part,
            "Null byte in path is forbidden",
            details={"matched_rule": "NULL_BYTE"},
        )
    raw_posix = base_part.replace("\\", "/")
    if ".." in raw_posix.split("/"):
        _raise_violation(
            ops_dir,
            "NC-RAIL-01",
            base_part,
            "Path traversal segment '..' is forbidden",
            details={"matched_rule": "PATH_TRAVERSAL"},
        )
    is_abs = _is_abs_raw_path(raw_posix)
    if is_abs and repo_root is None:
        _raise_violation(
            ops_dir,
            "NC-RAIL-01",
            base_part,
            "Absolute path is forbidden without repo_root verification",
            details={"matched_rule": "ABSOLUTE_PATH"},
        )
    if repo_root is None:
        return
    try:
        resolved_root = Path(repo_root).resolve()
        candidate = Path(base_part)
        resolved_cand = (
            candidate.resolve()
            if (candidate.is_absolute() or is_abs)
            else (resolved_root / base_part).resolve()
        )
        resolved_cand.relative_to(resolved_root)
    except ValueError:
        _raise_violation(
            ops_dir,
            "NC-RAIL-01",
            base_part,
            "Path resolves outside repository root (traversal or symlink escape)",
            details={"matched_rule": "REPO_ESCAPE"},
        )
    except OSError as exc:
        _raise_violation(
            ops_dir,
            "NC-RAIL-01",
            base_part,
            f"Unable to safely resolve path: {exc}",
            details={"matched_rule": "PATH_RESOLVE_ERROR"},
        )


# ---------------------------------------------------------------------------
# Unified diff header parser
# ---------------------------------------------------------------------------

def _decode_c_escape(text: str, idx: int) -> tuple[bytes | None, int, str | None]:
    if idx >= len(text):
        return None, idx, "truncated escape sequence in quoted diff path"
    ch = text[idx]
    if ch in _C_ESCAPE_MAP:
        return bytes([_C_ESCAPE_MAP[ch]]), idx + 1, None
    if ch in "01234567":
        end = idx
        while end < len(text) and end < idx + 3 and text[end] in "01234567":
            end += 1
        val = int(text[idx:end], 8)
        if val > 255:
            return None, end, f"octal escape out of byte range: \\{text[idx:end]}"
        return bytes([val]), end, None
    if ch == "x":
        hex_part = text[idx + 1 : idx + 3]
        if len(hex_part) != 2 or not all(c in "0123456789abcdefABCDEF" for c in hex_part):
            return None, idx + 3, f"invalid hex escape: \\x{hex_part}"
        return bytes([int(hex_part, 16)]), idx + 3, None
    return None, idx + 1, f"invalid escape sequence: \\{ch}"


def _decode_c_quoted_path(text: str) -> tuple[str | None, int, str | None]:
    buf = bytearray()
    idx = 1
    while idx < len(text):
        ch = text[idx]
        if ch == '"':
            try:
                decoded = buf.decode("utf-8")
            except UnicodeDecodeError as exc:
                return None, idx + 1, f"invalid UTF-8 in quoted diff path: {exc}"
            if "\x00" in decoded:
                return None, idx + 1, "null byte in quoted diff path"
            return decoded, idx + 1, None
        if ch == "\\":
            raw_bytes, idx, err = _decode_c_escape(text, idx + 1)
            if err is not None or raw_bytes is None:
                return None, idx, err or "invalid escape"
            buf.extend(raw_bytes)
            continue
        buf.extend(ch.encode("utf-8"))
        idx += 1
    return None, idx, "unclosed quote in diff path"


def _consume_diff_token(text: str) -> tuple[str | None, str, str | None]:
    stripped = text.lstrip(" ")
    if not stripped:
        return None, "", None
    if stripped.startswith('"'):
        decoded, end_idx, err = _decode_c_quoted_path(stripped)
        if err is not None:
            return None, stripped[end_idx:], err
        rest = stripped[end_idx:]
        if rest and not rest[0].isspace():
            return None, rest, f"unexpected trailing characters after quoted diff path: {rest[:32]}"
        return decoded, rest, None
    parts = stripped.split(" ", 1)
    token = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    return token, rest, None


def _normalize_diff_target(raw_target: str, *, strip_ab: bool) -> str | None:
    posix = raw_target.replace("\\", "/")
    if not posix or posix == "/dev/null":
        return None
    if strip_ab and posix.startswith(("a/", "b/")):
        posix = posix[2:]
    if not posix or posix == "/dev/null":
        return None
    return posix


def _parse_single_header_target(
    rest: str,
    *,
    strip_ab: bool,
    allow_timestamp: bool,
) -> tuple[str | None, str | None]:
    stripped = rest.lstrip(" ")
    if not stripped or not stripped.strip():
        return None, "empty diff header target"
    if stripped.startswith('"'):
        decoded, end_idx, err = _decode_c_quoted_path(stripped)
        if err is not None or decoded is None:
            return None, err or "malformed quoted diff header target"
        trailing = stripped[end_idx:]
        if trailing and not trailing.startswith(("\t", " ")):
            return None, f"unexpected characters after quoted diff header target: {trailing[:32]}"
        target = decoded
    else:
        target = stripped.split("\t", 1)[0].rstrip() if allow_timestamp else stripped.rstrip()
    if not target:
        return None, "empty diff header target"
    if "\x00" in target:
        return None, "null byte in diff header target"
    return _normalize_diff_target(target, strip_ab=strip_ab), None


def _parse_diff_git_header(rest: str) -> tuple[list[str], str | None]:
    tok1, after1, err1 = _consume_diff_token(rest)
    if err1 is not None:
        return [], err1
    tok2, _, err2 = _consume_diff_token(after1)
    if err2 is not None:
        return [], err2
    if tok1 is None or tok2 is None:
        return [], f"diff --git header has fewer than 2 path tokens: {rest[:60]}"
    out: list[str] = []
    for tok in (tok1, tok2):
        norm = _normalize_diff_target(tok, strip_ab=True)
        if norm is not None:
            out.append(norm)
    return out, None


def _has_diff_headers(diff_text: str) -> bool:
    return any(line.startswith(_DIFF_HEADER_PREFIXES) for line in diff_text.splitlines())


def parse_unified_diff_paths(diff_text: str) -> tuple[list[str], list[str]]:
    """Extract all target paths from unified diff headers and report malformed headers.

    Supports C-quoted paths (C/octal/hex escapes), ``--no-prefix`` headers,
    ``rename``/``copy`` headers (without stripping ``a/`` or ``b/``), Windows
    backslashes, and optional tab-separated timestamps on ``---``/``+++`` lines.
    """
    paths: list[str] = []
    errors: list[str] = []
    seen: set[str] = set()

    def add_path(item: str | None) -> None:
        if item and item not in seen:
            seen.add(item)
            paths.append(item)

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            parsed, err = _parse_diff_git_header(line[len("diff --git ") :])
            if err:
                errors.append(err)
            for p in parsed:
                add_path(p)
        elif line.startswith(("--- ", "+++ ")):
            target, err = _parse_single_header_target(line[4:], strip_ab=True, allow_timestamp=True)
            if err:
                errors.append(err)
            add_path(target)
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            prefix = line.split(" ", 2)[0] + " " + line.split(" ", 2)[1] + " "
            target, err = _parse_single_header_target(
                line[len(prefix) :],
                strip_ab=False,
                allow_timestamp=False,
            )
            if err:
                errors.append(err)
            add_path(target)

    return paths, errors


def _is_unified_diff(text: str) -> bool:
    return any(
        line.startswith(("@@ ", *_DIFF_HEADER_PREFIXES))
        for line in text.splitlines()
    )


def _looks_like_raw_diff_fragment(lines: Sequence[str]) -> bool:
    non_empty = [line for line in lines if line.strip()]
    if not non_empty:
        return False
    has_marker = False
    for line in non_empty:
        if not line.startswith(("+", "-", " ")) or line.startswith(("++", "--", "+=", "-=")):
            return False
        if _RAW_DIFF_MARKER_RE.match(line):
            has_marker = True
    return has_marker


def _split_prefixed_lines(lines: Sequence[str], *, skip_meta: bool) -> tuple[list[str], list[str]]:
    added: list[str] = []
    removed: list[str] = []
    for line in lines:
        if skip_meta and line.startswith(_DIFF_META_PREFIXES):
            continue
        if line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])
    return added, removed


def _extract_diff_lines(text: str) -> tuple[list[str], list[str]]:
    """Return ``(added_lines, removed_lines)`` from unified diff, fragment, or snippet."""
    if not text:
        return [], []
    lines = text.splitlines()
    if _is_unified_diff(text):
        return _split_prefixed_lines(lines, skip_meta=True)
    if _looks_like_raw_diff_fragment(lines):
        return _split_prefixed_lines(lines, skip_meta=False)
    return lines, []


def _get_nested_value(mapping: Mapping[str, Any], dotted_key: str) -> tuple[bool, Any]:
    if dotted_key in mapping:
        return True, mapping[dotted_key]
    cur: Any = mapping
    for part in dotted_key.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _as_string_set(value: Any, *, case_insensitive: bool = False) -> set[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return set()
    return {str(item).lower() if case_insensitive else str(item) for item in value}
