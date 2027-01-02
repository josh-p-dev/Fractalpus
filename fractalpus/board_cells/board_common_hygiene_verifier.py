"""Board common helpers path normalization and public hygiene verifier (HZ-3 #9410)."""
from __future__ import annotations

import pathlib
import posixpath
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

# Deterministic finding codes
PATH_INVALID = "PATH_INVALID"
PATH_TRAVERSAL_ESCAPE = "PATH_TRAVERSAL_ESCAPE"
PATH_ABSOLUTE_ESCAPE = "PATH_ABSOLUTE_ESCAPE"
PATH_OUTSIDE_REPO_ROOT = "PATH_OUTSIDE_REPO_ROOT"
PATH_BACKSLASH_UNNORMALIZED = "PATH_BACKSLASH_UNNORMALIZED"
PATH_DUPLICATE_SLASH = "PATH_DUPLICATE_SLASH"
PATH_DOT_SLASH_PREFIX = "PATH_DOT_SLASH_PREFIX"
PATH_WHITESPACE_UNNORMALIZED = "PATH_WHITESPACE_UNNORMALIZED"

HOST_PREFIX_WINDOWS_DRIVE = "HOST_PREFIX_WINDOWS_DRIVE"
HOST_PREFIX_MACOS_HOME = "HOST_PREFIX_MACOS_HOME"
HOST_PREFIX_LINUX_HOME = "HOST_PREFIX_LINUX_HOME"
HYGIENE_INVALID_INPUT = "HYGIENE_INVALID_INPUT"

# Build host-prefix regexes dynamically without embedding literal host paths.
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:(?:[\\/]|$)")
_WIN_DRIVE_IN_TEXT_RE = re.compile(r"(?<![A-Za-z0-9_:/\\])([A-Za-z]:)(?:\\|/(?!/))")
_MACOS_HOME_RE = re.compile(
    r"(?<![A-Za-z0-9_:/])/" + "Us" + "ers/" + r"([^/\s\\:;'\"`<>|()\[\]{},]+)"
)
_LINUX_HOME_RE = re.compile(
    r"(?<![A-Za-z0-9_:/])/" + "ho" + "me/" + r"([^/\s\\:;'\"`<>|()\[\]{},]+)"
)
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_posix_slashes(raw: str) -> str:
    return raw.replace("\\", "/")


def _is_unc_path(posix_path: str) -> bool:
    return posix_path.startswith("//") and len(posix_path) > 2 and posix_path[2] != "/"


def _is_windows_drive_path(posix_path: str) -> bool:
    return bool(_WIN_DRIVE_RE.match(posix_path))


def _is_absolute_board_path(posix_path: str) -> bool:
    return _is_unc_path(posix_path) or _is_windows_drive_path(posix_path) or posix_path.startswith("/")


def _normalize_absolute_for_compare(raw: str | pathlib.Path) -> str:
    text = str(raw).strip().replace("\\", "/")
    if _is_windows_drive_path(text):
        drive = text[:2].lower()
        rest = text[2:]
        rest_norm = posixpath.normpath("/" + re.sub(r"/{2,}", "/", rest).lstrip("/"))
        return drive + rest_norm
    if _is_unc_path(text):
        body = re.sub(r"/{2,}", "/", text[2:])
        return "//" + posixpath.normpath(body)
    collapsed = re.sub(r"/{2,}", "/", text)
    if not collapsed.startswith("/"):
        collapsed = "/" + collapsed
    return posixpath.normpath(collapsed)


def _has_traversal_escape(posix_path: str) -> bool:
    """Return True if any ``..`` segment escapes above the path root."""
    depth = 0
    for seg in posix_path.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if depth == 0:
                return True
            depth -= 1
        else:
            depth += 1
    return False


def _relativize_under_repo_root(
    posix_path: str,
    repo_root: str | pathlib.Path,
) -> tuple[str | None, str | None]:
    """Attempt to express an absolute path relative to ``repo_root``.

    Returns ``(relative_path, error_code)`` where ``error_code`` is None on success.
    """
    if _is_unc_path(posix_path):
        root_norm = _normalize_absolute_for_compare(repo_root)
        cand_norm = _normalize_absolute_for_compare(posix_path)
        if not _is_unc_path(root_norm):
            return None, PATH_OUTSIDE_REPO_ROOT
    elif _is_windows_drive_path(posix_path):
        root_norm = _normalize_absolute_for_compare(repo_root)
        cand_norm = _normalize_absolute_for_compare(posix_path)
        if not _is_windows_drive_path(root_norm) or root_norm[:2] != cand_norm[:2]:
            return None, PATH_OUTSIDE_REPO_ROOT
    else:
        root_norm = _normalize_absolute_for_compare(repo_root)
        cand_norm = _normalize_absolute_for_compare(posix_path)
        if _is_windows_drive_path(root_norm) or _is_unc_path(root_norm):
            return None, PATH_OUTSIDE_REPO_ROOT

    prefix = root_norm if root_norm.endswith("/") else root_norm + "/"
    if cand_norm == root_norm:
        return ".", None
    if cand_norm.startswith(prefix):
        return cand_norm[len(prefix):], None
    return None, PATH_OUTSIDE_REPO_ROOT


def _collapse_relative_posix(posix_path: str) -> str:
    collapsed = re.sub(r"/{2,}", "/", posix_path)
    while collapsed.startswith("./"):
        collapsed = collapsed[2:]
    if not collapsed:
        return "."
    norm = posixpath.normpath(collapsed)
    return norm.removeprefix("./")


def normalize_board_path(
    raw_path: str,
    *,
    repo_root: str | pathlib.Path | None = None,
) -> str:
    """Normalize a board path to canonical POSIX form.

    Raises ``ValueError`` for non-string inputs, empty paths, NUL bytes,
    ``..`` traversal escapes, and absolute paths outside ``repo_root``
    (or any absolute path when ``repo_root`` is omitted).
    """
    if not isinstance(raw_path, str):
        raise ValueError(f"path must be a string, got {type(raw_path).__name__}")  # noqa: TRY004
    if "\x00" in raw_path:
        raise ValueError("path must not contain NUL bytes")
    stripped = raw_path.strip()
    if not stripped:
        raise ValueError("path must not be empty or whitespace-only")

    posix = _to_posix_slashes(stripped)

    if _is_absolute_board_path(posix):
        if repo_root is None:
            raise ValueError(f"absolute path not allowed without repo_root: {stripped!r}")
        rel, err = _relativize_under_repo_root(posix, repo_root)
        if err is not None or rel is None:
            raise ValueError(f"path escapes repo_root: {stripped!r}")
        return rel

    if _has_traversal_escape(posix):
        raise ValueError(f"path traversal escapes root: {stripped!r}")

    return _collapse_relative_posix(posix)


def verify_path_normalization(
    paths: Sequence[str],
    *,
    repo_root: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Deterministically verify path normalization and escape invariants."""
    findings: list[dict[str, Any]] = []
    normalized_paths: list[str] = []

    if isinstance(paths, (str, bytes)) or not isinstance(paths, Sequence):
        findings.append({
            "code": PATH_INVALID,
            "index": -1,
            "message": "paths must be a sequence of strings",
        })
        return {
            "ok": False,
            "checked_count": 0,
            "normalized_paths": normalized_paths,
            "findings": findings,
            "checked_at": _utc_now_iso(),
        }

    for idx, raw in enumerate(paths):
        if not isinstance(raw, str):
            findings.append({
                "code": PATH_INVALID,
                "index": idx,
                "value_type": type(raw).__name__,
                "message": f"path at index {idx} must be a string, got {type(raw).__name__}",
            })
            continue
        if "\x00" in raw:
            findings.append({
                "code": PATH_INVALID,
                "index": idx,
                "message": f"path at index {idx} contains a NUL byte",
            })
            continue
        stripped = raw.strip()
        if not stripped:
            findings.append({
                "code": PATH_INVALID,
                "index": idx,
                "message": f"path at index {idx} is empty or whitespace-only",
            })
            continue

        if raw != stripped:
            findings.append({
                "code": PATH_WHITESPACE_UNNORMALIZED,
                "index": idx,
                "path": raw,
                "message": "path has leading or trailing whitespace",
            })
        if "\\" in raw:
            findings.append({
                "code": PATH_BACKSLASH_UNNORMALIZED,
                "index": idx,
                "path": raw,
                "message": "path contains unnormalized backslash separators",
            })

        posix = _to_posix_slashes(stripped)
        check_dup = posix[2:] if _is_unc_path(posix) else posix
        if "//" in check_dup:
            findings.append({
                "code": PATH_DUPLICATE_SLASH,
                "index": idx,
                "path": raw,
                "message": "path contains duplicate slash separators",
            })
        if posix.startswith("./"):
            findings.append({
                "code": PATH_DOT_SLASH_PREFIX,
                "index": idx,
                "path": raw,
                "message": "path retains leading './' prefix",
            })

        if _is_absolute_board_path(posix):
            if _is_unc_path(posix):
                findings.append({
                    "code": PATH_ABSOLUTE_ESCAPE,
                    "index": idx,
                    "path": raw,
                    "message": "UNC absolute path is not allowed",
                })
                continue
            if repo_root is None:
                findings.append({
                    "code": PATH_ABSOLUTE_ESCAPE,
                    "index": idx,
                    "path": raw,
                    "message": "absolute path escape detected without repo_root",
                })
                continue
            rel, err = _relativize_under_repo_root(posix, repo_root)
            if err is not None or rel is None:
                findings.append({
                    "code": PATH_OUTSIDE_REPO_ROOT,
                    "index": idx,
                    "path": raw,
                    "message": "absolute path lies outside repo_root",
                })
                continue
            normalized_paths.append(rel)
            continue

        if _has_traversal_escape(posix):
            findings.append({
                "code": PATH_TRAVERSAL_ESCAPE,
                "index": idx,
                "path": raw,
                "message": "path traversal ('..') escapes root",
            })
            continue

        normalized_paths.append(_collapse_relative_posix(posix))

    return {
        "ok": len(findings) == 0,
        "checked_count": len(paths),
        "normalized_paths": normalized_paths,
        "findings": findings,
        "checked_at": _utc_now_iso(),
    }


def _is_placeholder_segment(seg: str) -> bool:
    return seg.startswith("<") and seg.endswith(">")


def detect_unredacted_host_prefixes(text: str) -> list[dict[str, Any]]:
    """Detect unredacted Windows drive, macOS home, or Linux home path prefixes in text."""
    if not isinstance(text, str):
        return [{
            "code": HYGIENE_INVALID_INPUT,
            "message": f"expected string for hygiene scan, got {type(text).__name__}",
        }]

    findings: list[dict[str, Any]] = []
    if not text:
        return findings

    for match in _WIN_DRIVE_IN_TEXT_RE.finditer(text):
        start = match.start()
        # Ignore matches inside a URL scheme like https:// or file://
        if start > 0 and _URL_SCHEME_RE.match(text[max(0, start - 10):match.end() + 2]):
            continue
        findings.append({
            "code": HOST_PREFIX_WINDOWS_DRIVE,
            "match": match.group(0),
            "start": start,
            "end": match.end(),
            "message": "unredacted Windows drive path prefix detected",
        })

    for match in _MACOS_HOME_RE.finditer(text):
        seg = match.group(1)
        if _is_placeholder_segment(seg):
            continue
        findings.append({
            "code": HOST_PREFIX_MACOS_HOME,
            "match": match.group(0),
            "start": match.start(),
            "end": match.end(),
            "message": "unredacted macOS home directory prefix detected",
        })

    for match in _LINUX_HOME_RE.finditer(text):
        seg = match.group(1)
        if _is_placeholder_segment(seg):
            continue
        findings.append({
            "code": HOST_PREFIX_LINUX_HOME,
            "match": match.group(0),
            "start": match.start(),
            "end": match.end(),
            "message": "unredacted Linux home directory prefix detected",
        })

    findings.sort(key=lambda item: (item["start"], item["end"], item["code"]))
    return findings


def _walk_hygiene_values(
    value: Any,
    location: str,
    findings: list[dict[str, Any]],
) -> int:
    checked = 0
    if isinstance(value, str):
        checked += 1
        for hit in detect_unredacted_host_prefixes(value):
            findings.append({**hit, "location": location})
    elif isinstance(value, Mapping):
        for key, item in value.items():
            key_loc = f"{location}.{key}" if location else str(key)
            if isinstance(key, str):
                checked += 1
                for hit in detect_unredacted_host_prefixes(key):
                    findings.append({**hit, "location": f"{key_loc}<key>"})
            checked += _walk_hygiene_values(item, key_loc, findings)
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for idx, item in enumerate(value):
            item_loc = f"{location}[{idx}]"
            checked += _walk_hygiene_values(item, item_loc, findings)
    return checked


def verify_public_hygiene_redaction(
    values: Sequence[str] | Mapping[str, Any],
) -> dict[str, Any]:
    """Verify that strings in a sequence or nested mapping contain no unredacted host prefixes."""
    findings: list[dict[str, Any]] = []
    if isinstance(values, (str, bytes, bytearray)) or not isinstance(values, (Sequence, Mapping)):
        findings.append({
            "code": HYGIENE_INVALID_INPUT,
            "location": "$",
            "message": "values must be a sequence or mapping (not a bare string or bytes)",
        })
        return {
            "ok": False,
            "checked_count": 0,
            "findings": findings,
            "checked_at": _utc_now_iso(),
        }

    checked_count = _walk_hygiene_values(values, "$", findings)
    return {
        "ok": len(findings) == 0,
        "checked_count": checked_count,
        "findings": findings,
        "checked_at": _utc_now_iso(),
    }


def verify_board_common_hygiene(
    *,
    paths: Sequence[str] = (),
    texts: Sequence[str] | Mapping[str, Any] = (),
    repo_root: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Run combined path normalization and public hygiene redaction verification."""
    path_report = verify_path_normalization(paths, repo_root=repo_root)
    hygiene_report = verify_public_hygiene_redaction(texts)
    combined_findings = [*path_report["findings"], *hygiene_report["findings"]]
    return {
        "ok": bool(path_report["ok"] and hygiene_report["ok"]),
        "path_report": path_report,
        "hygiene_report": hygiene_report,
        "findings": combined_findings,
        "checked_at": _utc_now_iso(),
    }
