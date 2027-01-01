"""Local media privacy rail auditor grounded in repository .gitignore rules."""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

AUDIT_TIMEOUT_SECONDS = 15.0
AUDIO_EXTENSIONS = frozenset({".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".opus"})
FALLBACK_MEDIA_EXTENSIONS = frozenset(
    {".mp4", ".webm", ".gif", ".png", ".jpg", ".jpeg", ".bmp", ".webp"}
)
LOCAL_RECORDING_MARKERS = ("ghost-hands-capture",)

_NON_PRIVACY_DIR_NAMES = frozenset(
    {
        "__pycache__",
        "node_modules",
        "target",
        "dist",
        "build",
        ".venv",
        "venv",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".vscode",
        ".idea",
        ".worktrees",
        "tmp",
        ".git",
    }
)
_PRIVACY_DIR_KEYWORDS = ("ops", "capture", "record", "browser-profile", "media")
_EXT_GLOB_RE = re.compile(r"^\*?\.([a-zA-Z0-9]{2,5})$")
_PATH_TOKEN_RE = re.compile(r"""[A-Za-z0-9_.\-/\\]+""")


@dataclass(frozen=True)
class GitignorePrivacyRules:
    """Parsed privacy-relevant media, directory, and negation rules from ``.gitignore``."""

    gitignore_present: bool
    media_patterns: tuple[str, ...]
    media_extensions: frozenset[str]
    privacy_dirs: tuple[str, ...]
    negation_patterns: tuple[str, ...]


def _normalize_rel_path(raw: str) -> str:
    """Normalize a relative path or pattern to forward slashes without leading ``./``."""
    cleaned = raw.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _is_excluded_dir_rule(dir_name: str) -> bool:
    parts = [part.lower() for part in dir_name.split("/") if part]
    return any(part in _NON_PRIVACY_DIR_NAMES for part in parts)


def _extract_extension_from_pattern(pattern: str) -> str | None:
    """Return lowercase ``.ext`` if ``pattern`` is a media/audio glob like ``*.mp4``."""
    norm = _normalize_rel_path(pattern)
    base = norm.rsplit("/", 1)[-1]
    if base.startswith("*."):
        match = _EXT_GLOB_RE.match(base)
        if match:
            ext = "." + match.group(1).lower()
            if ext in FALLBACK_MEDIA_EXTENSIONS or ext in AUDIO_EXTENSIONS:
                return ext
    for marker in LOCAL_RECORDING_MARKERS:
        if marker in norm.lower() and "." in base:
            suffix = Path(base).suffix.lower()
            if suffix in FALLBACK_MEDIA_EXTENSIONS or suffix in AUDIO_EXTENSIONS:
                return suffix
    return None


def parse_gitignore_privacy_rules(repo_root: Path) -> GitignorePrivacyRules:
    """Parse ``<repo_root>/.gitignore`` for local media, recording, and exemption rules."""
    gitignore_path = Path(repo_root) / ".gitignore"
    media_patterns: list[str] = []
    media_extensions: set[str] = set(AUDIO_EXTENSIONS)
    privacy_dirs: list[str] = [".ops", "browser-profile"]
    negation_patterns: list[str] = []
    seen_media: set[str] = set()
    seen_dirs: set[str] = set(privacy_dirs)
    seen_neg: set[str] = set()

    gitignore_present = False
    try:
        if gitignore_path.is_file():
            gitignore_present = True
            text = gitignore_path.read_text(encoding="utf-8", errors="replace")
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("!"):
                    neg = _normalize_rel_path(line[1:])
                    if neg and neg not in seen_neg:
                        seen_neg.add(neg)
                        negation_patterns.append(neg)
                    continue

                norm = _normalize_rel_path(line)
                if not norm:
                    continue

                ext = _extract_extension_from_pattern(norm)
                has_marker = any(marker in norm.lower() for marker in LOCAL_RECORDING_MARKERS)
                if ext is not None or has_marker:
                    if norm not in seen_media:
                        seen_media.add(norm)
                        media_patterns.append(norm)
                    if ext is not None:
                        media_extensions.add(ext)

                if norm.endswith(("/", "/**")):
                    dir_candidate = norm[:-3] if norm.endswith("/**") else norm[:-1]
                    dir_candidate = dir_candidate.strip("/")
                    lower_dir = dir_candidate.lower()
                    if (
                        dir_candidate
                        and not _is_excluded_dir_rule(dir_candidate)
                        and any(kw in lower_dir for kw in _PRIVACY_DIR_KEYWORDS)
                        and dir_candidate not in seen_dirs
                    ):
                        seen_dirs.add(dir_candidate)
                        privacy_dirs.append(dir_candidate)
    except OSError:
        gitignore_present = False

    if ".ops" not in seen_dirs:
        privacy_dirs.insert(0, ".ops")

    return GitignorePrivacyRules(
        gitignore_present=gitignore_present,
        media_patterns=tuple(media_patterns),
        media_extensions=frozenset(media_extensions),
        privacy_dirs=tuple(privacy_dirs),
        negation_patterns=tuple(negation_patterns),
    )


def _matches_pattern(rel_path: str, pattern: str) -> bool:
    """Match normalized ``rel_path`` against a simplified gitignore glob ``pattern``."""
    path_norm = _normalize_rel_path(rel_path)
    pat_raw = pattern.replace("\\", "/").strip()
    if not path_norm or not pat_raw:
        return False

    anchored = pat_raw.startswith("/")
    pat_norm = _normalize_rel_path(pat_raw)
    if not pat_norm:
        return False

    if pat_norm.endswith("/"):
        prefix = pat_norm.rstrip("/")
        return path_norm == prefix or path_norm.startswith(prefix + "/")

    if pat_norm.endswith("/**"):
        prefix = pat_norm[:-3].rstrip("/")
        if not prefix:
            return True
        return path_norm == prefix or path_norm.startswith(prefix + "/")

    if "**/" in pat_norm:
        left, right = pat_norm.split("**/", 1)
        left_clean = left.strip("/")
        if left_clean and not path_norm.startswith(left_clean + "/") and path_norm != left_clean:
            return False
        remainder = path_norm[len(left_clean) :].lstrip("/") if left_clean else path_norm
        if fnmatch.fnmatchcase(remainder, right) or fnmatch.fnmatchcase(
            remainder.rsplit("/", 1)[-1], right
        ):
            return True
        parts = remainder.split("/")
        return any(fnmatch.fnmatchcase("/".join(parts[idx:]), right) for idx in range(len(parts)))

    if "/" not in pat_norm and not anchored:
        basename = path_norm.rsplit("/", 1)[-1]
        return fnmatch.fnmatchcase(basename, pat_norm) or fnmatch.fnmatchcase(path_norm, pat_norm)

    return fnmatch.fnmatchcase(path_norm, pat_norm)


def is_exempted_path(rel_path: str, rules: GitignorePrivacyRules) -> bool:
    """Return True when ``rel_path`` matches any negation exemption pattern."""
    norm = _normalize_rel_path(rel_path)
    if not norm:
        return False
    return any(_matches_pattern(norm, pat) for pat in rules.negation_patterns)


def is_local_recording_artifact(rel_path: str, rules: GitignorePrivacyRules) -> bool:
    """Return True when ``rel_path`` looks like a local recording/media artifact."""
    norm = _normalize_rel_path(rel_path)
    if not norm:
        return False
    lower = norm.lower()
    if any(marker in lower for marker in LOCAL_RECORDING_MARKERS):
        return True
    suffix = Path(lower).suffix
    if suffix in AUDIO_EXTENSIONS or suffix in rules.media_extensions:
        return True
    if any(_matches_pattern(norm, pat) for pat in rules.media_patterns):
        return True
    if lower.startswith(".ops/"):
        if suffix in FALLBACK_MEDIA_EXTENSIONS or suffix in AUDIO_EXTENSIONS:
            return True
        if "capture" in lower or "record" in lower:
            return True
    return False


def _find_line_recording_refs(line: str, rules: GitignorePrivacyRules) -> list[str]:
    """Detect references to local recording markers or private media paths inside ``line``."""
    if not line:
        return []
    found: list[str] = []
    seen: set[str] = set()
    all_exts = FALLBACK_MEDIA_EXTENSIONS | AUDIO_EXTENSIONS | rules.media_extensions

    for match in _PATH_TOKEN_RE.finditer(line):
        raw_tok = match.group(0).rstrip(".,;:()[]{}\"'`").lstrip(",;:()[]{}\"'`")
        if not raw_tok:
            continue
        norm = _normalize_rel_path(raw_tok)
        if not norm:
            continue
        if is_exempted_path(norm, rules):
            continue
        lower = norm.lower()
        suffix = Path(lower).suffix
        matched = (
            any(marker in lower for marker in LOCAL_RECORDING_MARKERS)
            or lower.startswith(".ops/captures/")
            or "/.ops/captures/" in lower
            or ((lower.startswith(".ops/") or "/.ops/" in lower) and suffix in all_exts)
            or (
                (lower.startswith("browser-profile/") or "/browser-profile/" in lower)
                and suffix in all_exts
            )
        )

        if matched and norm not in seen:
            seen.add(norm)
            found.append(norm)

    if not found:
        lower_line = line.lower()
        for marker in LOCAL_RECORDING_MARKERS:
            if marker in lower_line and marker not in seen:
                seen.add(marker)
                found.append(marker)

    return found


def _run_git(repo_root: Path, args: Sequence[str]) -> tuple[int, str, str]:
    """Run a read-only git command with timeout and silent Windows subprocess flags."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=AUDIT_TIMEOUT_SECONDS,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return -1, "", str(exc)


def _count_ignored_local_media(root: Path, rules: GitignorePrivacyRules) -> int:
    """Count local media/recording files present inside privacy directories under ``root``."""
    count = 0
    seen_files: set[Path] = set()
    all_exts = FALLBACK_MEDIA_EXTENSIONS | AUDIO_EXTENSIONS | rules.media_extensions
    dirs_to_scan = list(rules.privacy_dirs)
    if ".ops" not in dirs_to_scan:
        dirs_to_scan.insert(0, ".ops")

    for rel_dir in dirs_to_scan:
        target = root / rel_dir
        try:
            if not target.is_dir():
                continue
            for dirpath, _dirnames, filenames in os.walk(target):
                base = Path(dirpath)
                for fname in filenames:
                    fpath = base / fname
                    if fpath in seen_files:
                        continue
                    lower = fname.lower()
                    if (
                        Path(lower).suffix in all_exts
                        or any(marker in lower for marker in LOCAL_RECORDING_MARKERS)
                    ):
                        seen_files.add(fpath)
                        count += 1
        except OSError:
            continue
    return count


def _iter_outbound_strings(
    payloads: Sequence[str] | Mapping[str, Any] | None,
) -> list[tuple[str, str]]:
    """Recursively flatten outbound payload values into ``(source_label, text)`` pairs."""
    items: list[tuple[str, str]] = []

    def _walk(label: str, value: Any) -> None:
        if isinstance(value, str):
            items.append((label, value))
        elif isinstance(value, Mapping):
            for key, val in value.items():
                _walk(f"{label}.{key}" if label else str(key), val)
        elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
            for idx, val in enumerate(value):
                _walk(f"{label}[{idx}]", val)

    if payloads is not None:
        _walk("payload", payloads)
    return items


def _make_violation(
    *,
    code: str,
    kind: str,
    path: str,
    detail: str,
) -> dict[str, Any]:
    return {
        "code": code,
        "kind": kind,
        "path": path,
        "detail": detail,
        "severity": "alarm",
    }


def audit_media_privacy_rail(
    repo_root: Path | str | None = None,
    *,
    outbound_payloads: Sequence[str] | Mapping[str, Any] | None = None,
    fast_local_only: bool = False,
) -> dict[str, Any]:
    """Audit tracked files, staged diffs, and outbound payloads against local media privacy rails."""
    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    rules = parse_gitignore_privacy_rules(root)

    violations: list[dict[str, Any]] = []
    audit_errors: list[str] = []
    ignored_local_count = _count_ignored_local_media(root, rules)
    tracked_media_count = 0
    staged_violation_count = 0
    outbound_violation_count = 0

    if not fast_local_only:
        rc, out, err = _run_git(root, ["ls-files", "-z"])
        if rc != 0:
            msg = f"git ls-files -z failed (rc={rc}): {err.strip()}"
            audit_errors.append(msg)
            violations.append(
                _make_violation(
                    code="MEDIA_PRIVACY_GIT_ERROR",
                    kind="audit_error",
                    path=".",
                    detail=msg,
                )
            )
        else:
            for raw_path in out.split("\0"):
                norm = _normalize_rel_path(raw_path)
                if not norm:
                    continue
                if is_local_recording_artifact(norm, rules) and not is_exempted_path(norm, rules):
                    tracked_media_count += 1
                    violations.append(
                        _make_violation(
                            code="MEDIA_PRIVACY_TRACKED_ARTIFACT",
                            kind="tracked_media",
                            path=norm,
                            detail=f"Tracked local media/recording artifact violates privacy rail: {norm}",
                        )
                    )

        rc, out, err = _run_git(root, ["diff", "--cached", "--name-only", "-z"])
        if rc != 0:
            msg = f"git diff --cached --name-only -z failed (rc={rc}): {err.strip()}"
            audit_errors.append(msg)
            violations.append(
                _make_violation(
                    code="MEDIA_PRIVACY_GIT_ERROR",
                    kind="audit_error",
                    path=".",
                    detail=msg,
                )
            )
        else:
            for raw_path in out.split("\0"):
                norm = _normalize_rel_path(raw_path)
                if not norm:
                    continue
                if is_local_recording_artifact(norm, rules) and not is_exempted_path(norm, rules):
                    staged_violation_count += 1
                    violations.append(
                        _make_violation(
                            code="MEDIA_PRIVACY_STAGED_ARTIFACT",
                            kind="staged_media",
                            path=norm,
                            detail=f"Staged local media/recording artifact violates privacy rail: {norm}",
                        )
                    )

        rc, out, err = _run_git(root, ["diff", "--cached", "-U0"])
        if rc != 0:
            msg = f"git diff --cached -U0 failed (rc={rc}): {err.strip()}"
            audit_errors.append(msg)
            violations.append(
                _make_violation(
                    code="MEDIA_PRIVACY_GIT_ERROR",
                    kind="audit_error",
                    path=".",
                    detail=msg,
                )
            )
        else:
            current_file = ""
            for line in out.splitlines():
                if line.startswith("+++ b/"):
                    current_file = _normalize_rel_path(line[6:])
                elif line.startswith("+") and not line.startswith("+++"):
                    added_text = line[1:]
                    for ref in _find_line_recording_refs(added_text, rules):
                        staged_violation_count += 1
                        violations.append(
                            _make_violation(
                                code="MEDIA_PRIVACY_STAGED_REFERENCE",
                                kind="staged_reference",
                                path=current_file or ref,
                                detail=(
                                    f"Staged diff in {current_file or '<unknown>'} references "
                                    f"local recording artifact: {ref}"
                                ),
                            )
                        )

    for source_label, text in _iter_outbound_strings(outbound_payloads):
        for ref in _find_line_recording_refs(text, rules):
            outbound_violation_count += 1
            violations.append(
                _make_violation(
                    code="MEDIA_PRIVACY_OUTBOUND_REFERENCE",
                    kind="outbound_reference",
                    path=source_label,
                    detail=(
                        f"Outbound payload {source_label} references local recording artifact: {ref}"
                    ),
                )
            )

    ok = not violations and not audit_errors
    return {
        "ok": ok,
        "violations": violations,
        "ignored_local_count": ignored_local_count,
        "tracked_media_count": tracked_media_count,
        "staged_violation_count": staged_violation_count,
        "outbound_violation_count": outbound_violation_count,
        "audit_errors": audit_errors,
        "gitignore_rules_loaded": rules.gitignore_present,
        "exempted_pattern_count": len(rules.negation_patterns),
    }
