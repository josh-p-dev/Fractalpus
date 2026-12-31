"""Native Pure-Blood S0 skill frontmatter and mobile-UX linter bridge.

Discovers the compiled ``skill_lint_s0`` native binary when available and
falls back honestly to a deterministic pure-Python parity implementation when
absent, disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented caps.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_SKILL_LINT_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_SKILL_LINT_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0

_FIRST_SENTENCE_LIMIT = 80
_REQUIRED_END_TAG = "(Fractalpus)"
_DUAL_SURFACE_PREFIX = b"(slashCommand;"
_URL_PREFIXES: tuple[bytes, ...] = (
    b"https://",
    b"http://",
    b"file://",
    b"ftp://",
    b"mailto:",
)

_ASCII_WS: frozenset[int] = frozenset(b" \t\r\n\v\f")
_URL_STOP_BYTES: frozenset[int] = _ASCII_WS | frozenset(b")]>\"'`")
_BARE_SLASH_PREV_ALLOWED: frozenset[int] = _ASCII_WS | frozenset(b"([{\"'<")

_HYPHEN_MAXX_RE = re.compile(r"\b[A-Za-z0-9]+-(?:maxx|max)\b", re.IGNORECASE)
_SINGLE_X_MAXX_RE = re.compile(r"\bambitionmax\b", re.IGNORECASE)
_TRUE_VALUES: frozenset[str] = frozenset({"true", "yes", "1"})

RULE_DESCRIPTION_LEADING_BRAND = "DESCRIPTION_LEADING_BRAND"
RULE_DESCRIPTION_FIRST_SENTENCE_TOO_LONG = "DESCRIPTION_FIRST_SENTENCE_TOO_LONG"
RULE_DESCRIPTION_MISSING_END_TAG = "DESCRIPTION_MISSING_END_TAG"
RULE_DUAL_SURFACE_BARE_SLASH = "DUAL_SURFACE_BARE_SLASH"
RULE_MAXX_SPELLING_COMPLIANCE = "MAXX_SPELLING_COMPLIANCE"


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def _is_ascii_alpha(b: int) -> bool:
    return (0x41 <= b <= 0x5A) or (0x61 <= b <= 0x7A)


def _is_ascii_digit(b: int) -> bool:
    return 0x30 <= b <= 0x39


def _is_ascii_alnum(b: int) -> bool:
    return _is_ascii_alpha(b) or _is_ascii_digit(b)


def _is_ident_char(b: int) -> bool:
    return _is_ascii_alnum(b) or b in (0x5F, 0x2D)  # _ or -


def _is_bare_slash_bad_next(b: int) -> bool:
    return _is_ident_char(b) or b in (0x2F, 0x5C)  # / or \


def _check_fence_open(line_bytes: bytes) -> tuple[int, int] | None:
    """Return ``(fence_char, fence_len)`` if ``line_bytes`` opens a fenced code block."""
    n = len(line_bytes)
    i = 0
    while i < n and line_bytes[i] in (0x20, 0x09):
        i += 1
    if i >= n:
        return None
    ch = line_bytes[i]
    if ch not in (0x60, 0x7E):  # ` or ~
        return None
    j = i
    while j < n and line_bytes[j] == ch:
        j += 1
    if (j - i) >= 3:
        return (ch, j - i)
    return None


def _is_fence_close(line_bytes: bytes, fence_char: int, fence_len: int) -> bool:
    """Return True if ``line_bytes`` closes an open fenced code block."""
    n = len(line_bytes)
    i = 0
    while i < n and line_bytes[i] in (0x20, 0x09):
        i += 1
    if i >= n or line_bytes[i] != fence_char:
        return False
    j = i
    while j < n and line_bytes[j] == fence_char:
        j += 1
    if (j - i) < fence_len:
        return False
    while j < n and line_bytes[j] in (0x20, 0x09):
        j += 1
    return j == n


def _match_url_prefix(data: bytes, pos: int, line_end: int) -> int | None:
    """If ``data[pos:line_end]`` starts with a URL scheme, return its length."""
    remaining = line_end - pos
    for prefix in _URL_PREFIXES:
        plen = len(prefix)
        if remaining >= plen and data[pos : pos + plen].lower() == prefix:
            return plen
    return None


def resolve_skill_lint_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``skill_lint_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("skill_lint_s0.exe", "skill_lint_s0")
        if sys.platform == "win32"
        else ("skill_lint_s0", "skill_lint_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "skill_lint_s0" / "target" / "release",
        Path("fractalpus-native") / "skill_lint_s0" / "build",
        Path("fractalpus-native") / "skill_lint_s0" / "target",
        Path("fractalpus-native") / "skill_lint_s0",
    )

    search_roots: list[Path] = []
    if repo_root is not None:
        search_roots.append(Path(repo_root).resolve())
    else:
        here = Path(__file__).resolve()
        if len(here.parents) >= 3:
            search_roots.append(here.parents[2])
        cwd = Path.cwd().resolve()
        if cwd not in search_roots:
            search_roots.append(cwd)

    for root in search_roots:
        for rel_dir in rel_dirs:
            for name in exe_names:
                cand = root / rel_dir / name
                if cand.is_file():
                    return cand
    return None


def _strip_wrapping_quotes(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        return s[1:-1].strip()
    return s


def _parse_frontmatter(text: str) -> tuple[dict[str, str], dict[str, int], int]:
    """Parse minimal YAML frontmatter from SKILL.md content.

    Returns ``(fields, field_lines, body_start_line)``.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, {}, 1

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, {}, 1

    fields: dict[str, str] = {}
    field_lines: dict[str, int] = {}
    i = 1
    while i < end_idx:
        raw = lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if ":" not in raw:
            i += 1
            continue
        key, _, rest = raw.partition(":")
        key_name = key.strip()
        if not key_name:
            i += 1
            continue
        rest_stripped = rest.strip()
        line_no = i + 1
        if rest_stripped in (">", "|", ">-", "|-"):
            folded_parts: list[str] = []
            i += 1
            while i < end_idx:
                cont = lines[i]
                if cont and cont[0] not in (" ", "\t"):
                    break
                folded_parts.append(cont.strip())
                i += 1
            fields[key_name] = " ".join(p for p in folded_parts if p).strip()
            field_lines[key_name] = line_no
            continue
        fields[key_name] = _strip_wrapping_quotes(rest_stripped)
        field_lines[key_name] = line_no
        i += 1

    return fields, field_lines, end_idx + 2


def _first_sentence(description: str) -> str:
    s = description.strip()
    if not s:
        return ""
    for idx, ch in enumerate(s):
        if ch in ".!?":
            nxt = s[idx + 1] if idx + 1 < len(s) else " "
            if nxt.isspace():
                return s[: idx + 1].strip()
    return s


def _mask_inline_code_and_urls(line_bytes: bytes) -> bytes:
    """Replace inline backtick spans and URLs with spaces while preserving length."""
    n = len(line_bytes)
    out = bytearray(line_bytes)
    pos = 0
    while pos < n:
        b = line_bytes[pos]
        if b == 0x60:  # `
            run_end = pos
            while run_end < n and line_bytes[run_end] == 0x60:
                run_end += 1
            k = run_end - pos
            search = run_end
            matched_end: int | None = None
            while search < n:
                if line_bytes[search] == 0x60:
                    cand_end = search
                    while cand_end < n and line_bytes[cand_end] == 0x60:
                        cand_end += 1
                    if (cand_end - search) == k:
                        matched_end = cand_end
                        break
                    search = cand_end
                else:
                    search += 1
            end = matched_end if matched_end is not None else run_end
            for i in range(pos, end):
                out[i] = 0x20
            pos = end
            continue

        url_len = _match_url_prefix(line_bytes, pos, n)
        if url_len is not None:
            end = pos + url_len
            while end < n and line_bytes[end] not in _URL_STOP_BYTES:
                end += 1
            for i in range(pos, end):
                out[i] = 0x20
            pos = end
            continue

        pos += 1
    return bytes(out)


def _find_bare_slash_commands(line_bytes: bytes) -> list[str]:
    """Return bare ``/cmd`` tokens on a masked line (ignoring Dual-Surface links)."""
    n = len(line_bytes)
    found: list[str] = []
    pos = 0
    while pos < n:
        b = line_bytes[pos]
        # Skip [label](slashCommand;cmd)
        if b == 0x5B:  # [
            close_bracket = line_bytes.find(b"]", pos + 1, n)
            if (
                close_bracket != -1
                and line_bytes[close_bracket + 1 : close_bracket + 1 + len(_DUAL_SURFACE_PREFIX)]
                == _DUAL_SURFACE_PREFIX
            ):
                cmd_start = close_bracket + 1 + len(_DUAL_SURFACE_PREFIX)
                close_paren = line_bytes.find(b")", cmd_start, n)
                if close_paren != -1:
                    pos = close_paren + 1
                    continue

        if (
            b == 0x2F  # /
            and (pos == 0 or line_bytes[pos - 1] in _BARE_SLASH_PREV_ALLOWED)
            and (pos + 1 < n)
            and _is_ascii_alpha(line_bytes[pos + 1])
        ):
            cmd_end = pos + 2
            while cmd_end < n and _is_ident_char(line_bytes[cmd_end]):
                cmd_end += 1
            if cmd_end == n or not _is_bare_slash_bad_next(line_bytes[cmd_end]):
                found.append(line_bytes[pos : cmd_end].decode("ascii"))
                pos = cmd_end
                continue

        pos += 1
    return found


def _lint_content_python(
    content: str,
    *,
    path: str,
    fallback_reason: str | None,
    t0_ns: int,
) -> dict[str, Any]:
    """Deterministic pure-Python parity implementation of ``skill_lint_s0``."""
    violations: list[dict[str, Any]] = []
    fields, field_lines, body_start_line = _parse_frontmatter(content)

    description = fields.get("description", "")
    desc_line = field_lines.get("description", 1)
    disable_slash = fields.get("disable-slash-command", "").strip().lower() in _TRUE_VALUES

    if description:
        if description.lstrip().lower().startswith("fractalpus"):
            violations.append(
                {
                    "rule": RULE_DESCRIPTION_LEADING_BRAND,
                    "path": path,
                    "line": desc_line,
                    "message": "Description must not lead with brand name 'Fractalpus'; start with the capability.",
                }
            )
        first = _first_sentence(description)
        if len(first) > _FIRST_SENTENCE_LIMIT:
            violations.append(
                {
                    "rule": RULE_DESCRIPTION_FIRST_SENTENCE_TOO_LONG,
                    "path": path,
                    "line": desc_line,
                    "message": (
                        f"Description first sentence is {len(first)} chars "
                        f"(must be <= {_FIRST_SENTENCE_LIMIT})."
                    ),
                }
            )
        if not description.rstrip().endswith(_REQUIRED_END_TAG):
            violations.append(
                {
                    "rule": RULE_DESCRIPTION_MISSING_END_TAG,
                    "path": path,
                    "line": desc_line,
                    "message": f"Description must end with '{_REQUIRED_END_TAG}'.",
                }
            )
    else:
        violations.append(
            {
                "rule": RULE_DESCRIPTION_MISSING_END_TAG,
                "path": path,
                "line": desc_line,
                "message": f"Missing frontmatter description ending with '{_REQUIRED_END_TAG}'.",
            }
        )

    lines = content.splitlines()
    in_fence = False
    fence_char = 0
    fence_len = 0
    fenced_blocks_skipped = 0

    for idx, line in enumerate(lines):
        line_no = idx + 1
        line_bytes = line.encode("utf-8")

        if in_fence:
            if _is_fence_close(line_bytes, fence_char, fence_len):
                in_fence = False
            continue

        opened = _check_fence_open(line_bytes)
        if opened is not None:
            fence_char, fence_len = opened
            in_fence = True
            fenced_blocks_skipped += 1
            continue

        masked_bytes = _mask_inline_code_and_urls(line_bytes)
        masked_text = masked_bytes.decode("utf-8", errors="replace")

        if not disable_slash and line_no >= body_start_line:
            for cmd in _find_bare_slash_commands(masked_bytes):
                violations.append(
                    {
                        "rule": RULE_DUAL_SURFACE_BARE_SLASH,
                        "path": path,
                        "line": line_no,
                        "message": f"Bare slash command '{cmd}' in body; use Dual-Surface [label](slashCommand;cmd).",
                    }
                )

        for match in _HYPHEN_MAXX_RE.finditer(masked_text):
            violations.append(
                {
                    "rule": RULE_MAXX_SPELLING_COMPLIANCE,
                    "path": path,
                    "line": line_no,
                    "message": f"Non-compliant maxx spelling '{match.group(0)}'; use unhyphenated double-x 'maxx' form.",
                }
            )
        for match in _SINGLE_X_MAXX_RE.finditer(masked_text):
            violations.append(
                {
                    "rule": RULE_MAXX_SPELLING_COMPLIANCE,
                    "path": path,
                    "line": line_no,
                    "message": f"Non-compliant maxx spelling '{match.group(0)}'; use 'ambitionmaxx'.",
                }
            )

    elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    return {
        "ok": len(violations) == 0,
        "path": path,
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": elapsed_ms,
        "fenced_blocks_skipped": fenced_blocks_skipped,
        "violations": violations,
    }


def _normalize_violations(raw: Any) -> list[dict[str, Any]] | None:
    if not isinstance(raw, list):
        return None
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        if "rule" not in item or "message" not in item:
            return None
        out.append(
            {
                "rule": str(item["rule"]),
                "path": str(item.get("path", "")),
                "line": int(item.get("line", 1)),
                "message": str(item["message"]),
            }
        )
    return out


def _invoke_native_lint(
    binary: Path,
    content: str,
    *,
    path: str,
    t0_ns: int,
) -> tuple[dict[str, Any] | None, str | None]:
    request_payload = json.dumps(
        {"op": "lint", "path": path, "content": content},
        ensure_ascii=False,
    )
    try:
        proc = subprocess.run(
            [str(binary)],
            input=request_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_DEFAULT_SUBPROCESS_TIMEOUT_S,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"native_exec_error:{type(exc).__name__}:{exc}"

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        err_snip = (proc.stderr or "").strip()[:200]
        return None, f"native_empty_stdout(rc={proc.returncode}):{err_snip}"

    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        if proc.returncode != 0:
            err_snip = (proc.stderr or raw_out).strip()[:200]
            return None, f"native_nonzero_exit({proc.returncode}):{err_snip}"
        return None, f"native_invalid_json:{exc}"

    if not isinstance(parsed, dict):
        return None, "native_non_object_json"

    if proc.returncode != 0:
        err_snip = (proc.stderr or "").strip()[:200]
        return None, f"native_nonzero_exit({proc.returncode}):{err_snip}"

    violations = _normalize_violations(parsed.get("violations"))
    if violations is None:
        return None, "native_missing_required_fields"

    elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    return {
        "ok": len(violations) == 0,
        "path": path,
        "backend": "native_blood_s0",
        "used_native": True,
        "fallback_reason": None,
        "elapsed_ms": elapsed_ms,
        "fenced_blocks_skipped": int(parsed.get("fenced_blocks_skipped", 0)),
        "violations": violations,
    }, None


def lint_skill_content(
    content: str,
    *,
    path: str = "SKILL.md",
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Lint a single ``SKILL.md`` document string for mobile-UX and frontmatter rules."""
    t0_ns = time.perf_counter_ns()
    fallback_reason: str | None = None

    if force_python:
        fallback_reason = "force_python"
    elif _env_disabled():
        fallback_reason = "disabled_by_env"
    else:
        binary = resolve_skill_lint_s0_binary(binary_path=binary_path)
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            native_res, err = _invoke_native_lint(binary, content, path=path, t0_ns=t0_ns)
            if native_res is not None:
                return native_res
            fallback_reason = err or "native_invocation_failed"

    return _lint_content_python(
        content,
        path=path,
        fallback_reason=fallback_reason,
        t0_ns=t0_ns,
    )


def lint_skill_files(
    paths: Sequence[str | Path],
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Lint a sequence of ``SKILL.md`` file paths and return an aggregated report."""
    t0_ns = time.perf_counter_ns()
    results: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    used_native = False
    backends: set[str] = set()
    fallback_reasons: list[str] = []

    for raw_path in paths:
        p = Path(raw_path)
        content = p.read_text(encoding="utf-8")
        res = lint_skill_content(
            content,
            path=str(p),
            binary_path=binary_path,
            force_python=force_python,
        )
        results.append(res)
        violations.extend(res["violations"])
        backends.add(str(res["backend"]))
        if res["used_native"]:
            used_native = True
        elif res["fallback_reason"]:
            reason = str(res["fallback_reason"])
            if reason not in fallback_reasons:
                fallback_reasons.append(reason)

    backend = "native_blood_s0" if backends == {"native_blood_s0"} else "python_fallback"
    elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    return {
        "ok": len(violations) == 0,
        "backend": backend,
        "used_native": used_native,
        "fallback_reason": None if used_native and not fallback_reasons else (";".join(fallback_reasons) or None),
        "elapsed_ms": elapsed_ms,
        "files_checked": len(results),
        "violations": violations,
        "results": results,
    }


def lint_skills_dir(
    skills_dir: str | Path,
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Discover and lint all ``SKILL.md`` files under ``skills_dir``."""
    root = Path(skills_dir)
    if not root.is_dir():
        return {
            "ok": True,
            "backend": "python_fallback",
            "used_native": False,
            "fallback_reason": "skills_dir_not_found",
            "elapsed_ms": 0.0,
            "files_checked": 0,
            "violations": [],
            "results": [],
        }
    skill_files = sorted(root.rglob("SKILL.md"))
    return lint_skill_files(
        skill_files,
        binary_path=binary_path,
        force_python=force_python,
    )


__all__ = [
    "RULE_DESCRIPTION_FIRST_SENTENCE_TOO_LONG",
    "RULE_DESCRIPTION_LEADING_BRAND",
    "RULE_DESCRIPTION_MISSING_END_TAG",
    "RULE_DUAL_SURFACE_BARE_SLASH",
    "RULE_MAXX_SPELLING_COMPLIANCE",
    "lint_skill_content",
    "lint_skill_files",
    "lint_skills_dir",
    "resolve_skill_lint_s0_binary",
]
