"""Native Pure-Blood S0 prompt anchor and slash-command scanner bridge.

Discovers the compiled ``prompt_scan_s0`` native binary when available and
falls back honestly to a deterministic pure-Python parity implementation when
absent, disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented caps.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_PROMPT_SCAN_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_PROMPT_SCAN_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0

_PROMPT_PREFIX = b"@prompt:"
_DUAL_SURFACE_PREFIX = b"(slashCommand;"
_URL_PREFIXES: tuple[bytes, ...] = (
    b"https://",
    b"http://",
    b"file://",
    b"ftp://",
    b"mailto:",
)

_ASCII_WS: frozenset[int] = frozenset(b" \t\r\n\v\f")
_PROMPT_STOP_BYTES: frozenset[int] = _ASCII_WS | frozenset(b"`<>([{}|")
_PROMPT_TRAILING_PUNCT: frozenset[int] = frozenset(b".,);:!?]\"'")
_URL_STOP_BYTES: frozenset[int] = _ASCII_WS | frozenset(b")]>\"'`")
_BARE_SLASH_PREV_ALLOWED: frozenset[int] = _ASCII_WS | frozenset(b"([{\"'<")


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def _is_ascii_alpha(b: int) -> bool:
    return (0x41 <= b <= 0x5A) or (0x61 <= b <= 0x7A)


def _is_ascii_digit(b: int) -> bool:
    return 0x30 <= b <= 0x39


def _is_ascii_alnum(b: int) -> bool:
    return _is_ascii_alpha(b) or _is_ascii_digit(b)


def _is_ident_char(b: int) -> bool:
    return _is_ascii_alnum(b) or b == 0x5F or b == 0x2D  # _ or -


def _is_bare_slash_bad_next(b: int) -> bool:
    return _is_ident_char(b) or b == 0x2F or b == 0x5C  # / or \


def _ascii_lower(s: str) -> str:
    return "".join(chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in s)


def _check_fence_open(line_bytes: bytes) -> tuple[int, int] | None:
    """Return ``(fence_char, fence_len)`` if ``line_bytes`` opens a fenced code block."""
    n = len(line_bytes)
    i = 0
    while i < n and line_bytes[i] in (0x20, 0x09):  # space or tab
        i += 1
    if i >= n:
        return None
    ch = line_bytes[i]
    if ch not in (0x60, 0x7E):  # ` or ~
        return None
    j = i
    while j < n and line_bytes[j] == ch:
        j += 1
    run_len = j - i
    if run_len >= 3:
        return (ch, run_len)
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


def resolve_prompt_scan_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``prompt_scan_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("prompt_scan_s0.exe", "prompt_scan_s0")
        if sys.platform == "win32"
        else ("prompt_scan_s0", "prompt_scan_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "prompt_scan_s0" / "target" / "release",
        Path("fractalpus-native") / "prompt_scan_s0" / "build",
        Path("fractalpus-native") / "prompt_scan_s0" / "target",
        Path("fractalpus-native") / "prompt_scan_s0",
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


def _match_url_prefix(data: bytes, pos: int, line_end: int) -> int | None:
    """If ``data[pos:line_end]`` starts with a URL scheme, return its length."""
    remaining = line_end - pos
    for prefix in _URL_PREFIXES:
        plen = len(prefix)
        if remaining >= plen and data[pos : pos + plen].lower() == prefix:
            return plen
    return None


def _scan_python_reference(
    text: str,
    *,
    fallback_reason: str | None,
    t0_ns: int,
) -> dict[str, Any]:
    """Deterministic pure-Python parity implementation of the Blood S0 scanner."""
    data = text.encode("utf-8")
    total_len = len(data)

    prompts: list[dict[str, Any]] = []
    seen_prompts: set[str] = set()
    dual_surface_commands: list[dict[str, Any]] = []
    seen_dual: set[str] = set()
    bare_slash_commands: list[dict[str, Any]] = []
    seen_bare: set[str] = set()

    fenced_blocks_skipped = 0
    in_fence = False
    fence_char = 0
    fence_len = 0

    line_no = 1
    line_start = 0

    while line_start < total_len:
        nl_idx = data.find(b"\n", line_start)
        if nl_idx == -1:
            line_end = total_len
            next_line_start = total_len
        else:
            line_end = nl_idx
            next_line_start = nl_idx + 1

        content_end = line_end - 1 if (line_end > line_start and data[line_end - 1] == 0x0D) else line_end
        line_bytes = data[line_start:content_end]

        if in_fence:
            if _is_fence_close(line_bytes, fence_char, fence_len):
                in_fence = False
            line_start = next_line_start
            line_no += 1
            continue

        opened = _check_fence_open(line_bytes)
        if opened is not None:
            fence_char, fence_len = opened
            in_fence = True
            fenced_blocks_skipped += 1
            line_start = next_line_start
            line_no += 1
            continue

        pos = line_start
        while pos < content_end:
            b = data[pos]

            # Inline backtick span: match exact run length k on the same line.
            if b == 0x60:  # `
                run_end = pos
                while run_end < content_end and data[run_end] == 0x60:
                    run_end += 1
                k = run_end - pos
                search = run_end
                matched_end: int | None = None
                while search < content_end:
                    if data[search] == 0x60:
                        cand_end = search
                        while cand_end < content_end and data[cand_end] == 0x60:
                            cand_end += 1
                        if (cand_end - search) == k:
                            matched_end = cand_end
                            break
                        search = cand_end
                    else:
                        search += 1
                pos = matched_end if matched_end is not None else run_end
                continue

            # @prompt:<Name>
            if (
                b == 0x40  # @
                and (content_end - pos) >= len(_PROMPT_PREFIX)
                and data[pos : pos + len(_PROMPT_PREFIX)] == _PROMPT_PREFIX
                and (pos == 0 or not _is_ident_char(data[pos - 1]))
            ):
                name_start = pos + len(_PROMPT_PREFIX)
                token_end = name_start
                while token_end < content_end and data[token_end] not in _PROMPT_STOP_BYTES:
                    token_end += 1
                trimmed_end = token_end
                while trimmed_end > name_start and data[trimmed_end - 1] in _PROMPT_TRAILING_PUNCT:
                    trimmed_end -= 1
                if trimmed_end > name_start:
                    first_b = data[name_start]
                    if _is_ascii_alnum(first_b) or first_b == 0x5F:  # _
                        name = data[name_start:trimmed_end].decode("utf-8", errors="replace")
                        if name not in seen_prompts:
                            seen_prompts.add(name)
                            prompts.append(
                                {
                                    "name": name,
                                    "byte_offset": pos,
                                    "line": line_no,
                                }
                            )
                pos = token_end
                continue

            # Dual-Surface [label](slashCommand;cmd)
            if b == 0x5B:  # [
                close_bracket = data.find(b"]", pos + 1, content_end)
                if (
                    close_bracket != -1
                    and data[close_bracket + 1 : close_bracket + 1 + len(_DUAL_SURFACE_PREFIX)]
                    == _DUAL_SURFACE_PREFIX
                ):
                    cmd_start = close_bracket + 1 + len(_DUAL_SURFACE_PREFIX)
                    close_paren = data.find(b")", cmd_start, content_end)
                    if close_paren != -1 and close_paren > cmd_start:
                        cmd_bytes = data[cmd_start:close_paren]
                        if _is_ascii_alnum(cmd_bytes[0]) and all(
                            _is_ident_char(cb) for cb in cmd_bytes
                        ):
                            cmd_name = cmd_bytes.decode("ascii")
                            cmd_key = _ascii_lower(cmd_name)
                            if cmd_key not in seen_dual:
                                seen_dual.add(cmd_key)
                                dual_surface_commands.append(
                                    {
                                        "name": cmd_name,
                                        "byte_offset": pos,
                                        "line": line_no,
                                    }
                                )
                            pos = close_paren + 1
                            continue

            # URLs: skip through whitespace or ), ], >, ", ', `
            url_len = _match_url_prefix(data, pos, content_end)
            if url_len is not None:
                pos += url_len
                while pos < content_end and data[pos] not in _URL_STOP_BYTES:
                    pos += 1
                continue

            # Bare /cmd
            if (
                b == 0x2F  # /
                and (pos == 0 or data[pos - 1] in _BARE_SLASH_PREV_ALLOWED)
                and (pos + 1 < content_end)
                and _is_ascii_alpha(data[pos + 1])
            ):
                cmd_end = pos + 2
                while cmd_end < content_end and _is_ident_char(data[cmd_end]):
                    cmd_end += 1
                if cmd_end == total_len or not _is_bare_slash_bad_next(data[cmd_end]):
                    cmd_name = data[pos + 1 : cmd_end].decode("ascii")
                    cmd_key = _ascii_lower(cmd_name)
                    if cmd_key not in seen_bare:
                        seen_bare.add(cmd_key)
                        bare_slash_commands.append(
                            {
                                "name": cmd_name,
                                "byte_offset": pos,
                                "line": line_no,
                            }
                        )
                    pos = cmd_end
                    continue

            pos += 1

        line_start = next_line_start
        line_no += 1

    elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    return {
        "ok": True,
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": elapsed_ms,
        "prompts": prompts,
        "dual_surface_commands": dual_surface_commands,
        "bare_slash_commands": bare_slash_commands,
        "fenced_blocks_skipped": fenced_blocks_skipped,
    }


def _normalize_match_list(raw: Any) -> list[dict[str, Any]] | None:
    if not isinstance(raw, list):
        return None
    result: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        if "name" not in item or "byte_offset" not in item or "line" not in item:
            return None
        result.append(
            {
                "name": str(item["name"]),
                "byte_offset": int(item["byte_offset"]),
                "line": int(item["line"]),
            }
        )
    return result


def _invoke_native_scan(
    binary: Path,
    text: str,
    *,
    t0_ns: int,
) -> tuple[dict[str, Any] | None, str | None]:
    request_payload = json.dumps(
        {"op": "scan", "text": text},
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

    if parsed.get("ok") is not True:
        err_code = str(parsed.get("error_code") or "NATIVE_ERROR")
        return None, f"native_failed:{err_code}"

    prompts = _normalize_match_list(parsed.get("prompts"))
    dual_surface_commands = _normalize_match_list(parsed.get("dual_surface_commands"))
    bare_slash_commands = _normalize_match_list(parsed.get("bare_slash_commands"))
    if prompts is None or dual_surface_commands is None or bare_slash_commands is None:
        return None, "native_missing_required_fields"
    if "fenced_blocks_skipped" not in parsed:
        return None, "native_missing_required_fields"

    elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    return {
        "ok": True,
        "backend": "native_blood_s0",
        "used_native": True,
        "fallback_reason": None,
        "elapsed_ms": elapsed_ms,
        "prompts": prompts,
        "dual_surface_commands": dual_surface_commands,
        "bare_slash_commands": bare_slash_commands,
        "fenced_blocks_skipped": int(parsed["fenced_blocks_skipped"]),
    }, None


def scan_prompt_and_commands(
    text: str,
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Scan ``text`` for ``@prompt:`` anchors, Dual-Surface commands, and bare ``/cmd``."""
    t0_ns = time.perf_counter_ns()
    fallback_reason: str | None = None

    if force_python:
        fallback_reason = "force_python"
    elif _env_disabled():
        fallback_reason = "disabled_by_env"
    else:
        binary = resolve_prompt_scan_s0_binary(binary_path=binary_path)
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            native_res, err = _invoke_native_scan(binary, text, t0_ns=t0_ns)
            if native_res is not None:
                return native_res
            fallback_reason = err or "native_invocation_failed"

    return _scan_python_reference(
        text,
        fallback_reason=fallback_reason,
        t0_ns=t0_ns,
    )


def extract_prompt_anchors(
    text: str,
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> list[str]:
    """Return deduplicated first-seen ``@prompt:<Name>`` anchor names."""
    result = scan_prompt_and_commands(
        text,
        binary_path=binary_path,
        force_python=force_python,
    )
    return [item["name"] for item in result["prompts"]]


def scan_slash_commands(
    text: str,
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Return Dual-Surface and bare slash commands found in ``text``."""
    result = scan_prompt_and_commands(
        text,
        binary_path=binary_path,
        force_python=force_python,
    )
    return {
        "backend": result["backend"],
        "dual_surface_commands": result["dual_surface_commands"],
        "bare_slash_commands": result["bare_slash_commands"],
        "fenced_blocks_skipped": result["fenced_blocks_skipped"],
        "used_native": result["used_native"],
        "fallback_reason": result["fallback_reason"],
    }


__all__ = [
    "extract_prompt_anchors",
    "resolve_prompt_scan_s0_binary",
    "scan_prompt_and_commands",
    "scan_slash_commands",
]
