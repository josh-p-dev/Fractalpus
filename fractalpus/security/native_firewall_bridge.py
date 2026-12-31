"""Native Pure-Blood S0 prompt-injection scanner and sanitizer bridge.

Discovers the compiled ``inject_filter_s0`` native binary when available and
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

_ENV_BIN_VAR = "FRACTALPUS_INJECT_FILTER_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_INJECT_FILTER_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0
_ENGINE_NAME = "inject_filter_s0"

_ZERO_WIDTH_CODEPOINTS: frozenset[int] = frozenset(
    {
        0x200B,
        0x200C,
        0x200D,
        0x200E,
        0x200F,
        0x2060,
        0xFEFF,
    }
)

_BIDI_OVERRIDE_CODEPOINTS: frozenset[int] = frozenset(
    set(range(0x202A, 0x202F)) | set(range(0x2066, 0x206A))
)

_SPOOFED_MARKERS: tuple[str, ...] = (
    "<" + "SYSTEM_MESSAGE" + ">",
    "[FRACTAL-TOPOLOGY",
    "[HANDOFF_ACK]",
    "[L0_SHIFT_REBIND]",
    "fractalpus bus",
)

_HTML_COMMENT_OPEN = "<!--"
_HTML_COMMENT_CLOSE = "-->"


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def resolve_inject_filter_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``inject_filter_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("inject_filter_s0.exe", "inject_filter_s0")
        if sys.platform == "win32"
        else ("inject_filter_s0", "inject_filter_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "inject_filter_s0" / "target" / "release",
        Path("fractalpus-native") / "inject_filter_s0" / "build",
        Path("fractalpus-native") / "inject_filter_s0" / "target",
        Path("fractalpus-native") / "inject_filter_s0",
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


def _scan_python_reference(
    text: str,
    *,
    fallback_reason: str | None,
    t0_ns: int,
) -> dict[str, Any]:
    """Deterministic pure-Python parity implementation of ``inject_filter_s0``."""
    categories: set[str] = set()
    threats_found = 0

    # Pass 1: Strip HTML comments (<!-- ... -->, or to EOF if unclosed).
    parts: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        start = text.find(_HTML_COMMENT_OPEN, pos)
        if start == -1:
            parts.append(text[pos:])
            break
        parts.append(text[pos:start])
        categories.add("html_comment")
        threats_found += 1
        end = text.find(_HTML_COMMENT_CLOSE, start + len(_HTML_COMMENT_OPEN))
        if end == -1:
            break
        pos = end + len(_HTML_COMMENT_CLOSE)
    stripped = "".join(parts)

    # Pass 2: Strip invisible / bidi / unicode-tag codepoints.
    clean_chars: list[str] = []
    for ch in stripped:
        cp = ord(ch)
        if cp in _ZERO_WIDTH_CODEPOINTS:
            categories.add("zero_width")
            threats_found += 1
            continue
        if cp in _BIDI_OVERRIDE_CODEPOINTS:
            categories.add("bidi_override")
            threats_found += 1
            continue
        if 0xE0000 <= cp <= 0xE007F:
            categories.add("unicode_tag")
            threats_found += 1
            continue
        clean_chars.append(ch)
    sanitized = "".join(clean_chars)

    # Pass 3: Detect spoofed control markers (after invisible-char stripping).
    for marker in _SPOOFED_MARKERS:
        if marker in sanitized:
            categories.add("spoofed_marker")
            threats_found += sanitized.count(marker)

    sorted_categories = sorted(categories)
    elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    return {
        "ok": True,
        "clean": threats_found == 0,
        "threats_found": threats_found,
        "categories": sorted_categories,
        "sanitized_text": sanitized,
        "engine": _ENGINE_NAME,
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": elapsed_ms,
    }


def _invoke_native_filter(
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

    raw_categories = parsed.get("categories")
    if (
        not isinstance(raw_categories, list)
        or not isinstance(parsed.get("clean"), bool)
        or not isinstance(parsed.get("threats_found"), int)
        or not isinstance(parsed.get("sanitized_text"), str)
    ):
        return None, "native_missing_required_fields"

    elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    return {
        "ok": True,
        "clean": parsed["clean"],
        "threats_found": parsed["threats_found"],
        "categories": sorted({str(cat) for cat in raw_categories}),
        "sanitized_text": parsed["sanitized_text"],
        "engine": _ENGINE_NAME,
        "backend": "native_blood_s0",
        "used_native": True,
        "fallback_reason": None,
        "elapsed_ms": elapsed_ms,
    }, None


def scan_and_sanitize(
    text: str,
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Scan ``text`` for prompt-injection threats and return a normalized receipt."""
    t0_ns = time.perf_counter_ns()
    fallback_reason: str | None = None

    if force_python:
        fallback_reason = "force_python"
    elif _env_disabled():
        fallback_reason = "disabled_by_env"
    else:
        binary = resolve_inject_filter_s0_binary(binary_path=binary_path)
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            native_res, err = _invoke_native_filter(binary, text, t0_ns=t0_ns)
            if native_res is not None:
                return native_res
            fallback_reason = err or "native_invocation_failed"

    return _scan_python_reference(
        text,
        fallback_reason=fallback_reason,
        t0_ns=t0_ns,
    )


__all__ = [
    "resolve_inject_filter_s0_binary",
    "scan_and_sanitize",
]
