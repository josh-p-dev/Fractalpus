"""Atomic, shell-safe rewriter and detector for Fractalpus ``hooks.json``.

Pure Python 3.10+ stdlib module with zero external or sibling dependencies.
Supports rewriting all five native-eligible hook sections while leaving
all unrelated configuration untouched.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Mapping

NATIVE_HOOK_SECTIONS: dict[str, tuple[str, str]] = {
    "fractalpus-pre-tool-use": ("pre-tool-use", "./hooks/pre_tool_use_dispatcher.py"),
    "fractalpus-pre-invocation": ("pre-invocation", "./hooks/pre_invocation_dispatcher.py"),
    "fractalpus-post-tool-use": ("post-tool-use", "./hooks/post_tool_use_dispatcher.py"),
    "fractalpus-session-mission": ("session-start", "./hooks/session_start.py"),
    "fractalpus-session-end-octopus": ("stop", "./hooks/session_end_octopus_hook.py"),
}

PRESERVED_PYTHON_HOOK_SECTIONS: dict[str, tuple[str, str]] = {}

VALID_HOOK_MODES = frozenset({"native_direct", "native_shim", "python_fallback"})
VALID_HOOK_SUBCOMMANDS = frozenset(
    {
        "pre-tool-use",
        "post-tool-use",
        "pre-invocation",
        "session-start",
        "stop",
        "safety",
    }
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_PYTHON_DISPATCHERS: dict[str, str] = {
    "pre-tool-use": "./hooks/pre_tool_use_dispatcher.py",
    "post-tool-use": "./hooks/post_tool_use_dispatcher.py",
    "pre-invocation": "./hooks/pre_invocation_dispatcher.py",
    "session-start": "./hooks/session_start.py",
    "stop": "./hooks/session_end_octopus_hook.py",
    "safety": "./hooks/guard_universal_safety.py",
}

_PYTHON_FALLBACK_MARKERS: tuple[str, ...] = tuple(
    sorted({Path(rel).name for rel in _PYTHON_DISPATCHERS.values()})
)
_PYTHON_FALLBACK_MARKERS_LOWER: frozenset[str] = frozenset(
    name.lower() for name in _PYTHON_FALLBACK_MARKERS
)

_OWNED_NATIVE_BASENAMES: frozenset[str] = frozenset(
    {"fractalpus-hooks", "fractalpus-native", "fractalpus-nativew"}
)
_NON_BINARY_SUFFIXES: tuple[str, ...] = (".json", ".txt", ".md", ".sha256", ".sig")
_OWNED_SHIM_SCRIPT_RE = re.compile(r"(?:^|[/\\])native_hook_shim\.py$", re.IGNORECASE)
_CMD_TOKEN_RE = re.compile(r'"([^"]*)"|\'([^\']*)\'|(\S+)')
_PYTHON_SAFE_FLAGS_RE = re.compile(r"^-[ISBuEsO3qv]+$")
_BARE_PYTHON_TOKEN_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?)(?:\.exe)?$", re.IGNORECASE)
_BARE_LEADING_PYTHON_RE = re.compile(
    r"^(\s*)(?:python(?:\d+(?:\.\d+)*)?)(?:\.exe)?(?=\s+|$)",
    re.IGNORECASE,
)
_BARE_LEADING_NATIVE_RE = re.compile(
    r"^(\s*)(?:fractalpus-nativew?)(?:\.exe)?(?=\s+|$)",
    re.IGNORECASE,
)

_FORBIDDEN_SHELL_CHARS = frozenset(
    {";", "|", "&", "`", "$", "\n", "\r", "\x00", "<", ">", "(", ")", '"', "'"}
)

_HOOKS_REWRITER_ORGAN_ID = "fractalpus.native_cutover.hooks_rewriter"
_HOOKS_REWRITER_CONSUMER_ID = "native_cutover.manager_hooks_consumer"
_HOOKS_REWRITER_ACTIVATION_MECHANISM = (
    "fractalpus/native_cutover/manager.py:NativeCutoverManager.activate_default_on"
)
_HOOKS_REWRITER_SURFACE = "session_start"
_HOOKS_REWRITER_EVENT = "hooks_config_rewrite_applied"


def _emit_hooks_rewriter_telemetry(
    *,
    action: str,
    mode: str,
    commands_rewritten: int,
    hooks_path: str,
    effective: bool,
    before: str,
    after: str,
    receipt_id: str,
    ops_dir: Path | str | None = None,
    crashed: bool = False,
) -> dict[str, Any] | None:
    """Emit DecisionContractV1/DecisionEffectV1 telemetry (lazy, fail-open)."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        if os.environ.get("FRACTALPUS_OPS_DIR"):
            eff_ops: Path | str | None = None
        elif ops_dir is not None and Path(ops_dir).is_dir():
            eff_ops = ops_dir
        else:
            return None
        decision_contract: dict[str, Any] = {
            "schema_version": "DecisionContractV1",
            "producer_id": _HOOKS_REWRITER_ORGAN_ID,
            "identified_consumer": _HOOKS_REWRITER_CONSUMER_ID,
            "activation_mechanism": _HOOKS_REWRITER_ACTIVATION_MECHANISM,
            "default_on": True,
        }
        decision_effect: dict[str, Any] = {
            "schema_version": "DecisionEffectV1",
            "producer_id": _HOOKS_REWRITER_ORGAN_ID,
            "claimed_state": "EFFECTIVE" if effective else "INVOKED",
            "provenance": "live_execution",
            "crash_count": 1 if crashed else 0,
            "behavioral_delta": {
                "changed": bool(effective),
                "before": str(before),
                "after": str(after),
                "receipt_id": str(receipt_id),
            },
        }
        return record_organ_activation(
            _HOOKS_REWRITER_ORGAN_ID,
            phase=_HOOKS_REWRITER_SURFACE,
            invoked=True,
            effective=bool(effective),
            detail={
                "surface": _HOOKS_REWRITER_SURFACE,
                "event": _HOOKS_REWRITER_EVENT,
                "action": action,
                "mode": mode,
                "commands_rewritten": commands_rewritten,
                "hooks_path": hooks_path,
            },
            ops_dir=eff_ops,
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
    except Exception:
        return None


@dataclass(frozen=True)
class HooksRewriteResult:
    """Summary returned by :func:`rewrite_hooks_json`."""

    ok: bool
    mode: str
    hooks_json_path: str
    commands_rewritten: int
    native_binary_path: str | None = None
    backup_path: str | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this result to a JSON-compatible dictionary."""
        return {
            "ok": self.ok,
            "mode": self.mode,
            "hooks_json_path": self.hooks_json_path,
            "commands_rewritten": self.commands_rewritten,
            "native_binary_path": self.native_binary_path,
            "backup_path": self.backup_path,
            "reason": self.reason,
        }


def _validate_shell_safe(value: str, *, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    if not value or not value.strip():
        raise ValueError(f"{label} must not be empty or whitespace")
    for ch in value:
        if ch in _FORBIDDEN_SHELL_CHARS:
            raise ValueError(f"{label} contains forbidden shell metacharacter: {ch!r}")
    return value.strip()


def _validate_sha256_hex(digest: str, *, label: str = "expected_sha256") -> str:
    if not isinstance(digest, str):
        raise ValueError(f"{label} must be a string")
    if not _SHA256_HEX_RE.match(digest):
        raise ValueError(
            f"Invalid {label} digest {digest!r}: expected exact 64 lowercase hex characters"
        )
    return digest


def _validate_subcommand(subcommand: str) -> str:
    cleaned = _validate_shell_safe(subcommand, label="subcommand")
    if cleaned not in VALID_HOOK_SUBCOMMANDS:
        raise ValueError(
            f"Unsupported hook subcommand {cleaned!r}; expected one of {sorted(VALID_HOOK_SUBCOMMANDS)}"
        )
    return cleaned


def _quote_if_whitespace(token: str) -> str:
    if any(ch.isspace() for ch in token):
        return f'"{token}"'
    return token


def _is_unified_native_exe_name(token: str) -> bool:
    name = _path_basename_lower(token)
    if name in (
        "fractalpus-native",
        "fractalpus-native.exe",
        "fractalpus-nativew",
        "fractalpus-nativew.exe",
    ):
        return True
    if name.startswith(("fractalpus-native-", "fractalpus-nativew-")):
        if name.endswith(_NON_BINARY_SUFFIXES):
            return False
        if "manifest" in name or "sha256sums" in name:
            return False
        return True
    return False


def _is_legacy_hooks_exe_name(token: str) -> bool:
    name = _path_basename_lower(token)
    if name in ("fractalpus-hooks", "fractalpus-hooks.exe"):
        return True
    if name.startswith("fractalpus-hooks-"):
        if name.endswith(_NON_BINARY_SUFFIXES):
            return False
        return True
    return False


def resolve_windowless_hook_exe(
    exe: Path | str,
    *,
    platform: str | None = None,
) -> str:
    """Resolve a hook executable to its windowless Windows sibling when present.

    On POSIX (``(platform or sys.platform) != "win32"``), returns ``str(exe)``
    unchanged. On Windows, prefers ``fractalpus-nativew.exe`` over
    ``fractalpus-native(.exe)`` and ``pythonw.exe`` over ``python(.exe)`` /
    ``python3(.exe)`` only when the windowless sibling exists on disk (or on
    ``PATH`` for bare names).
    """
    raw = str(exe)
    eff_platform = platform if platform is not None else sys.platform
    if eff_platform != "win32":
        return raw

    try:
        from fractalpus import subprocess_utils  # type: ignore[attr-defined]

        resolver = getattr(subprocess_utils, "resolve_windowless_executable", None)
        if callable(resolver):
            try:
                resolved = resolver(raw, platform=eff_platform)
            except TypeError:
                resolved = resolver(raw)
            if isinstance(resolved, (str, Path)) and str(resolved):
                return str(resolved)
    except ImportError:
        pass

    base = _path_basename_lower(raw)
    has_dir = ("/" in raw) or ("\\" in raw)

    if base in ("fractalpus-native", "fractalpus-native.exe"):
        if has_dir:
            sibling = Path(raw).with_name("fractalpus-nativew.exe")
            if sibling.is_file():
                return str(sibling)
        else:
            found = shutil.which("fractalpus-nativew")
            if found:
                return str(found)
        return raw

    if base in ("python.exe", "python3.exe", "python", "python3"):
        if has_dir:
            sibling = Path(raw).with_name("pythonw.exe")
            if sibling.is_file():
                return str(sibling)
        else:
            found = shutil.which("pythonw")
            if found:
                return str(found)
        return raw

    return raw


def format_native_hook_command(
    native_hooks_exe: Path | str,
    subcommand: str,
    *,
    prefer_windowless: bool = True,
    platform: str | None = None,
) -> str:
    """Format a direct native hook executable command string."""
    raw_exe = str(native_hooks_exe) if isinstance(native_hooks_exe, Path) else native_hooks_exe
    exe = _validate_shell_safe(raw_exe, label="native_hooks_exe")
    if prefer_windowless:
        resolved = resolve_windowless_hook_exe(exe, platform=platform)
        exe = _validate_shell_safe(resolved, label="native_hooks_exe")
    cmd = _validate_subcommand(subcommand)
    if _is_unified_native_exe_name(exe):
        return f"{_quote_if_whitespace(exe)} hooks {cmd}"
    return f"{_quote_if_whitespace(exe)} {cmd}"


def format_shim_hook_command(
    subcommand: str,
    *,
    shim_relpath: str = "./hooks/native_hook_shim.py",
    python_exe: str = "python",
    native_bin: Path | str | None = None,
    expected_sha256: str | None = None,
    breaker_path: Path | str | None = None,
    ledger_path: Path | str | None = None,
    isolated_python: bool = False,
) -> str:
    """Format a Python shim hook command string."""
    cmd = _validate_subcommand(subcommand)
    py = _validate_shell_safe(python_exe, label="python_exe")
    shim = _validate_shell_safe(shim_relpath, label="shim_relpath")
    parts = [_quote_if_whitespace(py)]
    if isolated_python:
        parts.extend(["-I", "-S", "-B"])
    parts.extend([_quote_if_whitespace(shim), cmd])
    if native_bin is not None:
        raw_native = str(native_bin) if isinstance(native_bin, Path) else native_bin
        parts.extend(["--native-bin", _quote_if_whitespace(_validate_shell_safe(raw_native, label="native_bin"))])
    if expected_sha256 is not None:
        parts.extend(["--expected-sha256", _validate_sha256_hex(expected_sha256)])
    if breaker_path is not None:
        raw_breaker = str(breaker_path) if isinstance(breaker_path, Path) else breaker_path
        parts.extend(["--breaker-path", _quote_if_whitespace(_validate_shell_safe(raw_breaker, label="breaker_path"))])
    if ledger_path is not None:
        raw_ledger = str(ledger_path) if isinstance(ledger_path, Path) else ledger_path
        parts.extend(["--ledger-path", _quote_if_whitespace(_validate_shell_safe(raw_ledger, label="ledger_path"))])
    return " ".join(parts)


def format_python_hook_command(subcommand: str, *, python_exe: str = "python") -> str:
    """Format a Python fallback dispatcher hook command string."""
    cmd = _validate_subcommand(subcommand)
    py = _validate_shell_safe(python_exe, label="python_exe")
    dispatcher = _PYTHON_DISPATCHERS[cmd]
    return f"{_quote_if_whitespace(py)} {_quote_if_whitespace(dispatcher)}"


def _command_for_mode(
    subcommand: str,
    *,
    mode: str,
    native_hooks_exe: Path | str | None,
    python_exe: str,
    native_bin: Path | str | None = None,
    expected_sha256: str | None = None,
    breaker_path: Path | str | None = None,
) -> str:
    if mode == "native_direct":
        if native_hooks_exe is None:
            raise ValueError("native_hooks_exe is required when mode is 'native_direct'")
        return format_native_hook_command(native_hooks_exe, subcommand)
    if mode == "native_shim":
        return format_shim_hook_command(
            subcommand,
            python_exe=python_exe,
            native_bin=native_bin if native_bin is not None else native_hooks_exe,
            expected_sha256=expected_sha256,
            breaker_path=breaker_path,
        )
    if mode == "python_fallback":
        return format_python_hook_command(subcommand, python_exe=python_exe)
    raise ValueError(f"Unsupported hook mode {mode!r}; expected one of {sorted(VALID_HOOK_MODES)}")


def _iter_section_command_entries(section_obj: Mapping[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for value in section_obj.values():
        if not isinstance(value, list):
            continue
        for item in value:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "command" and "command" in item:
                entries.append(item)
            nested_hooks = item.get("hooks")
            if isinstance(nested_hooks, list):
                for hook in nested_hooks:
                    if isinstance(hook, dict) and hook.get("type") == "command" and "command" in hook:
                        entries.append(hook)
    return entries


def _is_absolute_any_platform(path_str: str) -> bool:
    return (
        os.path.isabs(path_str)
        or Path(path_str).is_absolute()
        or PureWindowsPath(path_str).is_absolute()
        or PurePosixPath(path_str).is_absolute()
    )


def resolve_absolute_python_exe(
    python_exe: str | None = None,
    *,
    prefer_windowless: bool = False,
    platform: str | None = None,
) -> str:
    """Resolve ``python_exe`` (or ``sys.executable``) to a shell-safe absolute path."""
    if python_exe is None or not str(python_exe).strip():
        raw = str(sys.executable)
    else:
        raw = _validate_shell_safe(str(python_exe), label="python_exe")
        if _BARE_PYTHON_TOKEN_RE.match(raw):
            raw = str(sys.executable)
    candidate = _validate_shell_safe(raw, label="python_exe")
    if not _is_absolute_any_platform(candidate):
        candidate = _validate_shell_safe(os.path.abspath(candidate), label="python_exe")
    if prefer_windowless:
        resolved = resolve_windowless_hook_exe(candidate, platform=platform)
        candidate = _validate_shell_safe(resolved, label="python_exe")
    return candidate


def _split_or_chain(command: str) -> list[str]:
    """Split a shell command on unquoted ``||`` operators."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    idx = 0
    length = len(command)
    while idx < length:
        ch = command[idx]
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            idx += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            buf.append(ch)
            idx += 1
            continue
        if ch == "|" and idx + 1 < length and command[idx + 1] == "|":
            segments.append("".join(buf))
            buf = []
            idx += 2
            continue
        buf.append(ch)
        idx += 1
    segments.append("".join(buf))
    return segments


def _is_python_fallback_segment(segment: str) -> bool:
    """Return True when ``segment`` invokes Python (bare or quoted absolute)."""
    if _BARE_LEADING_PYTHON_RE.match(segment):
        return True
    stripped = segment.lstrip()
    if stripped.startswith(('"', "'")):
        q = stripped[0]
        end = stripped.find(q, 1)
        if end > 1:
            exe = stripped[1:end].replace("\\", "/").rsplit("/", 1)[-1].lower()
            return bool(re.match(r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$", exe))
    return False


def _rewrite_command_bare_executables(
    command: str,
    quoted_exe: str,
) -> tuple[str, bool]:
    """Rewrite bare ``python*`` (and drop bare ``fractalpus-native`` when a Python fallback follows)."""
    if "||" not in command:
        new_cmd, count = _BARE_LEADING_PYTHON_RE.subn(
            lambda m: f"{m.group(1)}{quoted_exe}",
            command,
            count=1,
        )
        return (new_cmd, count > 0 and new_cmd != command)

    raw_segments = [seg.strip() for seg in _split_or_chain(command)]
    rewritten: list[str] = []
    seen: set[str] = set()
    for idx, seg in enumerate(raw_segments):
        if not seg:
            continue
        if _BARE_LEADING_NATIVE_RE.match(seg):
            if any(_is_python_fallback_segment(later) for later in raw_segments[idx + 1 :]):
                continue
            new_seg = seg
        else:
            py_match = _BARE_LEADING_PYTHON_RE.match(seg)
            new_seg = f"{quoted_exe}{seg[py_match.end() :]}" if py_match else seg
        if new_seg in seen:
            continue
        seen.add(new_seg)
        rewritten.append(new_seg)

    if not rewritten:
        return command, False
    final_cmd = " || ".join(rewritten)
    return final_cmd, final_cmd != command


def stamp_hooks_config_python_exe(
    hooks_config: Mapping[str, Any],
    *,
    python_exe: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Rewrite bare ``python``/``python3`` (and chained ``fractalpus-native``) across ALL sections.

    Returns ``(stamped_config, commands_rewritten)``. Idempotent: commands
    that already start with a quoted executable path are left untouched.
    """
    resolved_exe = resolve_absolute_python_exe(python_exe)
    quoted_exe = f'"{resolved_exe}"'
    rendered: dict[str, Any] = copy.deepcopy(dict(hooks_config))
    stamped_count = 0

    for section_obj in rendered.values():
        if not isinstance(section_obj, dict):
            continue
        for entry in _iter_section_command_entries(section_obj):
            cmd = entry.get("command")
            if not isinstance(cmd, str):
                continue
            new_cmd, changed = _rewrite_command_bare_executables(cmd, quoted_exe)
            if changed:
                entry["command"] = new_cmd
                stamped_count += 1

    return rendered, stamped_count


def stamp_hooks_json_python_exe(
    hooks_json_path: Path | str,
    *,
    python_exe: str | None = None,
    create_backup: bool = False,
) -> HooksRewriteResult:
    """Atomically stamp bare leading Python tokens in ``hooks_json_path``.

    Rewrites bare ``python`` / ``python3`` / ``python.exe`` / ``python3.exe``
    across ALL hook sections to the resolved quoted absolute ``python_exe``
    (defaulting to ``sys.executable``).
    """
    target = Path(hooks_json_path)
    if not target.is_file():
        return HooksRewriteResult(
            ok=False,
            mode="python_stamp",
            hooks_json_path=str(target),
            commands_rewritten=0,
            reason="hooks_json_missing",
        )

    base_config = json.loads(target.read_text(encoding="utf-8-sig"))
    if not isinstance(base_config, Mapping):
        raise ValueError(f"Expected JSON object in {target}")

    rendered, stamped_count = stamp_hooks_config_python_exe(
        base_config,
        python_exe=python_exe,
    )

    backup_str: str | None = None
    if stamped_count > 0:
        if create_backup:
            backup_path = target.with_suffix(target.suffix + ".bak")
            _atomic_write_bytes(backup_path, target.read_bytes())
            backup_str = str(backup_path)
        formatted = json.dumps(rendered, indent=2) + "\n"
        _atomic_write_text_lf(target, formatted)

    return HooksRewriteResult(
        ok=True,
        mode="python_stamp",
        hooks_json_path=str(target),
        commands_rewritten=stamped_count,
        backup_path=backup_str,
        reason="ok" if stamped_count > 0 else "already_stamped",
    )


def _render_hooks_config_with_count(
    base_config: Mapping[str, Any],
    *,
    mode: str = "native_shim",
    native_hooks_exe: Path | str | None = None,
    python_exe: str = "python",
    native_bin: Path | str | None = None,
    expected_sha256: str | None = None,
    breaker_path: Path | str | None = None,
    stamp_all_python_hooks: bool = False,
) -> tuple[dict[str, Any], int]:
    if mode not in VALID_HOOK_MODES:
        raise ValueError(f"Unsupported hook mode {mode!r}; expected one of {sorted(VALID_HOOK_MODES)}")

    # Fail closed on missing/unsafe arguments even if base_config lacks target sections.
    _command_for_mode(
        "pre-tool-use",
        mode=mode,
        native_hooks_exe=native_hooks_exe,
        python_exe=python_exe,
        native_bin=native_bin,
        expected_sha256=expected_sha256,
        breaker_path=breaker_path,
    )

    rendered: dict[str, Any] = copy.deepcopy(dict(base_config))
    commands_rewritten = 0

    for section_name, (subcommand, _fallback) in NATIVE_HOOK_SECTIONS.items():
        section_obj = rendered.get(section_name)
        if not isinstance(section_obj, dict):
            continue
        new_command = _command_for_mode(
            subcommand,
            mode=mode,
            native_hooks_exe=native_hooks_exe,
            python_exe=python_exe,
            native_bin=native_bin,
            expected_sha256=expected_sha256,
            breaker_path=breaker_path,
        )
        for entry in _iter_section_command_entries(section_obj):
            cmd = entry.get("command")
            if not isinstance(cmd, str):
                continue
            if not (
                _is_owned_native_or_shim_command(cmd)
                or _is_owned_python_dispatcher_command(cmd)
            ):
                continue
            entry["command"] = new_command
            commands_rewritten += 1

    for section_name, (subcommand, _fallback) in PRESERVED_PYTHON_HOOK_SECTIONS.items():
        section_obj = rendered.get(section_name)
        if not isinstance(section_obj, dict):
            continue
        python_command = format_python_hook_command(subcommand, python_exe=python_exe)
        for entry in _iter_section_command_entries(section_obj):
            cmd = entry.get("command")
            if not isinstance(cmd, str):
                continue
            if not _is_owned_native_or_shim_command(cmd):
                continue
            entry["command"] = python_command
            commands_rewritten += 1

    if stamp_all_python_hooks:
        rendered, stamped_count = stamp_hooks_config_python_exe(
            rendered,
            python_exe=python_exe,
        )
        commands_rewritten += stamped_count

    return rendered, commands_rewritten


def render_hooks_config(
    base_config: Mapping[str, Any],
    *,
    mode: str = "native_shim",
    native_hooks_exe: Path | str | None = None,
    python_exe: str = "python",
    native_bin: Path | str | None = None,
    expected_sha256: str | None = None,
    breaker_path: Path | str | None = None,
    stamp_all_python_hooks: bool = False,
) -> dict[str, Any]:
    """Return a deep copy of ``base_config`` rewritten for ``mode``.

    Leaves ``fractalpus-session-mission``, custom user-defined hooks, and all
    unrelated keys, matchers, and timeouts untouched unless
    ``stamp_all_python_hooks=True``. Any owned legacy native or shim commands
    found in ``PRESERVED_PYTHON_HOOK_SECTIONS`` are always migrated back to
    Python.
    """
    rendered, _count = _render_hooks_config_with_count(
        base_config,
        mode=mode,
        native_hooks_exe=native_hooks_exe,
        python_exe=python_exe,
        native_bin=native_bin,
        expected_sha256=expected_sha256,
        breaker_path=breaker_path,
        stamp_all_python_hooks=stamp_all_python_hooks,
    )
    return rendered


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _atomic_write_text_lf(path: Path, text: str) -> None:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    _atomic_write_bytes(path, normalized.encode("utf-8"))


def rewrite_hooks_json(
    hooks_json_path: Path | str,
    *,
    mode: str = "native_shim",
    native_hooks_exe: Path | str | None = None,
    template_path: Path | str | None = None,
    python_exe: str = "python",
    backup_path: Path | str | None = None,
    native_bin: Path | str | None = None,
    expected_sha256: str | None = None,
    breaker_path: Path | str | None = None,
    ops_dir: Path | str | None = None,
    stamp_all_python_hooks: bool = False,
) -> HooksRewriteResult:
    """Atomically rewrite ``hooks_json_path`` for the requested hook ``mode``."""
    target = Path(hooks_json_path)
    source = Path(template_path) if template_path is not None else target

    base_config = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(base_config, Mapping):
        raise ValueError(f"Expected JSON object in {source}")

    rendered, commands_rewritten = _render_hooks_config_with_count(
        base_config,
        mode=mode,
        native_hooks_exe=native_hooks_exe,
        python_exe=python_exe,
        native_bin=native_bin,
        expected_sha256=expected_sha256,
        breaker_path=breaker_path,
        stamp_all_python_hooks=stamp_all_python_hooks,
    )

    if commands_rewritten == 0:
        _emit_hooks_rewriter_telemetry(
            action="rewrite_noop",
            mode=mode,
            commands_rewritten=0,
            hooks_path=str(target),
            effective=False,
            before="hooks_config_pre_rewrite",
            after="zero_hooks_rewritten",
            receipt_id=f"hooks_rewrite:{mode}:0",
            ops_dir=ops_dir,
        )
        return HooksRewriteResult(
            ok=False,
            mode=mode,
            hooks_json_path=str(target),
            commands_rewritten=0,
            native_binary_path=str(native_hooks_exe) if native_hooks_exe is not None else None,
            backup_path=None,
            reason="zero_hooks_rewritten",
        )

    if backup_path is not None and target.exists():
        _atomic_write_bytes(Path(backup_path), target.read_bytes())

    formatted = json.dumps(rendered, indent=2) + "\n"
    _atomic_write_text_lf(target, formatted)

    _emit_hooks_rewriter_telemetry(
        action="rewrite_applied",
        mode=mode,
        commands_rewritten=commands_rewritten,
        hooks_path=str(target),
        effective=True,
        before="hooks_config_pre_rewrite",
        after=f"rewritten:{mode}:count={commands_rewritten}",
        receipt_id=f"hooks_rewrite:{mode}:{commands_rewritten}",
        ops_dir=ops_dir,
    )

    return HooksRewriteResult(
        ok=True,
        mode=mode,
        hooks_json_path=str(target),
        commands_rewritten=commands_rewritten,
        native_binary_path=str(native_hooks_exe) if native_hooks_exe is not None else None,
        backup_path=str(backup_path) if backup_path is not None else None,
        reason="ok",
    )


def _extract_executable(command: str) -> str:
    stripped = command.lstrip()
    if not stripped:
        return ""
    if stripped.startswith('"'):
        end_quote = stripped.find('"', 1)
        if end_quote != -1:
            return stripped[1:end_quote]
        return stripped[1:]
    if stripped.startswith("'"):
        end_quote = stripped.find("'", 1)
        if end_quote != -1:
            return stripped[1:end_quote]
        return stripped[1:]
    return stripped.split(None, 1)[0]


def _path_basename_lower(token: str) -> str:
    normalized = token.replace("\\", "/").rstrip("/")
    return normalized.rsplit("/", 1)[-1].lower()


def _executable_basename(command: str) -> str:
    exe = _extract_executable(command)
    if not exe:
        return ""
    base = _path_basename_lower(exe)
    if base.endswith(".exe"):
        return base[:-4]
    return base


def _split_command_tokens(command: str) -> list[str]:
    tokens: list[str] = []
    for match in _CMD_TOKEN_RE.finditer(command):
        if match.group(1) is not None:
            tokens.append(match.group(1))
        elif match.group(2) is not None:
            tokens.append(match.group(2))
        else:
            tokens.append(match.group(3))
    return tokens


def _extract_script_token(command: str) -> str:
    tokens = _split_command_tokens(command)
    if len(tokens) < 2:
        return ""
    for tok in tokens[1:]:
        if _PYTHON_SAFE_FLAGS_RE.match(tok):
            continue
        if tok.startswith("-"):
            return ""
        return tok
    return ""


def _is_owned_native_command(command: str) -> bool:
    if not isinstance(command, str) or not command.strip():
        return False
    exe = _extract_executable(command)
    return (
        _executable_basename(command) in _OWNED_NATIVE_BASENAMES
        or _is_unified_native_exe_name(exe)
        or _is_legacy_hooks_exe_name(exe)
    )


def _is_owned_shim_command(command: str) -> bool:
    if not isinstance(command, str) or not command.strip():
        return False
    script = _extract_script_token(command)
    if not script:
        return False
    return bool(_OWNED_SHIM_SCRIPT_RE.search(script))


def _is_owned_native_or_shim_command(command: str) -> bool:
    return _is_owned_native_command(command) or _is_owned_shim_command(command)


def _is_owned_python_dispatcher_command(command: str) -> bool:
    if not isinstance(command, str) or not command.strip():
        return False
    script = _extract_script_token(command)
    if script:
        return _path_basename_lower(script) in _PYTHON_FALLBACK_MARKERS_LOWER
    # Also recognize verbose `python -B -c "...<script>.py..."` wrapper commands.
    lowered = command.lower()
    if "python" not in lowered:
        return False
    tokens = _split_command_tokens(command)
    if "-c" in tokens:
        return any(marker in lowered for marker in _PYTHON_FALLBACK_MARKERS_LOWER)
    return False


def _extract_flag_value(command: str, flag: str) -> str | None:
    tokens = _split_command_tokens(command)
    for idx, tok in enumerate(tokens[:-1]):
        if tok == flag:
            return tokens[idx + 1]
    return None


def detect_hooks_mode(hooks_json_path: Path | str) -> dict[str, Any]:
    """Inspect ``hooks_json_path`` and classify the active hook execution mode."""
    path = Path(hooks_json_path)
    if not path.exists():
        return {
            "mode": "missing",
            "commands_by_section": {},
            "native_binary_paths": [],
            "shim_binary_paths": [],
            "native_command_count": 0,
            "shim_command_count": 0,
            "legacy_direct_count": 0,
            "python_command_count": 0,
        }

    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        return {
            "mode": "mixed",
            "commands_by_section": {},
            "native_binary_paths": [],
            "shim_binary_paths": [],
            "native_command_count": 0,
            "shim_command_count": 0,
            "legacy_direct_count": 0,
            "python_command_count": 0,
        }

    commands_by_section: dict[str, list[str]] = {}
    modes_seen: set[str] = set()
    preserved_python_seen = False
    native_binary_paths: list[str] = []
    shim_binary_paths: list[str] = []
    seen_binaries: set[str] = set()
    seen_shim_binaries: set[str] = set()
    native_command_count = 0
    shim_command_count = 0
    legacy_direct_count = 0
    python_command_count = 0

    for section_name in (*NATIVE_HOOK_SECTIONS, *PRESERVED_PYTHON_HOOK_SECTIONS):
        section_obj = data.get(section_name)
        if not isinstance(section_obj, dict):
            continue
        is_preserved = section_name in PRESERVED_PYTHON_HOOK_SECTIONS
        section_cmds: list[str] = []
        for entry in _iter_section_command_entries(section_obj):
            cmd = entry.get("command")
            if not isinstance(cmd, str):
                continue
            if _is_owned_shim_command(cmd):
                section_cmds.append(cmd)
                modes_seen.add("native_shim")
                shim_command_count += 1
                native_command_count += 1
                shim_bin = _extract_flag_value(cmd, "--native-bin")
                if shim_bin and shim_bin not in seen_shim_binaries:
                    seen_shim_binaries.add(shim_bin)
                    shim_binary_paths.append(shim_bin)
            elif _is_owned_python_dispatcher_command(cmd):
                section_cmds.append(cmd)
                python_command_count += 1
                if is_preserved:
                    preserved_python_seen = True
                else:
                    modes_seen.add("python_fallback")
            elif _is_owned_native_command(cmd):
                section_cmds.append(cmd)
                modes_seen.add("native_direct")
                legacy_direct_count += 1
                native_command_count += 1
                binary = _extract_executable(cmd)
                if binary and binary not in seen_binaries:
                    seen_binaries.add(binary)
                    native_binary_paths.append(binary)
        if section_cmds:
            commands_by_section[section_name] = section_cmds

    if not modes_seen and preserved_python_seen:
        modes_seen.add("python_fallback")

    if not modes_seen:
        mode = "missing"
    elif len(modes_seen) == 1:
        mode = next(iter(modes_seen))
    else:
        mode = "mixed"

    return {
        "mode": mode,
        "commands_by_section": commands_by_section,
        "native_binary_paths": native_binary_paths,
        "shim_binary_paths": shim_binary_paths,
        "native_command_count": native_command_count,
        "shim_command_count": shim_command_count,
        "legacy_direct_count": legacy_direct_count,
        "python_command_count": python_command_count,
    }


def _normalize_version_token(raw: str | None) -> str:
    if not raw:
        return ""
    return raw.strip().lstrip("vV")


def _probe_native_version(exe: Path) -> str:
    """Return the version string reported by ``exe --version``, or ``''`` on failure."""
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": 5,
    }
    if os.name == "nt":
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if create_no_window:
            kwargs["creationflags"] = create_no_window
    try:
        proc = subprocess.run([str(exe), "--version"], check=False, **kwargs)
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    output = (proc.stdout or "").strip()
    if not output:
        return ""
    # Extract a SemVer token from stdout (e.g. "<exe> <MAJOR>.<MINOR>.<PATCH>").
    match = re.search(r"\bv?(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.]+)?)\b", output)
    return match.group(1) if match else ""


def _resolve_candidate_native_exe(
    native_hooks_exe: Path | str | None,
    *,
    platform: str | None = None,
) -> Path | None:
    if native_hooks_exe is not None:
        candidate = Path(native_hooks_exe)
        if candidate.is_file():
            resolved = resolve_windowless_hook_exe(candidate, platform=platform)
            return Path(resolved)
        return None

    try:
        from fractalpus.native_cutover.hook_daemon import resolve_native_binary

        found = resolve_native_binary()
        if found is not None and Path(found).is_file():
            resolved = resolve_windowless_hook_exe(found, platform=platform)
            return Path(resolved)
    except (ImportError, OSError, RuntimeError):
        resolved = None

    for name in ("fractalpus-nativew", "fractalpus-native"):
        which_path = shutil.which(name)
        if which_path:
            resolved = resolve_windowless_hook_exe(which_path, platform=platform)
            return Path(resolved)
    return None


def _candidate_release_matches_expected(candidate: Path, exp_norm: str) -> bool:
    """Return True when ``candidate`` is installed under release ``exp_norm``.

    Supports versioned bin directories (``.../bin/<ver>/<exe>``) and sibling
    ``manifest.json`` records when ``<exe> --version`` reports the crate ABI
    version rather than the Fractalpus release version.
    """
    if _normalize_version_token(candidate.parent.name) == exp_norm:
        return True
    manifest_path = candidate.parent / "manifest.json"
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            manifest_ver = _normalize_version_token(str(data.get("version") or ""))
            if manifest_ver == exp_norm:
                return True
    return False


def _is_native_hooks_disabled() -> bool:
    """Return True when ``FRACTALPUS_DISABLE_NATIVE_HOOKS`` disables native hooks."""
    val = os.environ.get("FRACTALPUS_DISABLE_NATIVE_HOOKS", "").strip().lower()
    return val in ("1", "true", "yes", "on")


def maybe_auto_cutover_hooks_json(
    hooks_json_path: Path | str,
    *,
    expected_version: str | None = None,
    native_hooks_exe: Path | str | None = None,
    platform: str | None = None,
    python_exe: str | None = None,
    create_backup: bool = False,
) -> HooksRewriteResult:
    """Automatically cut over ``hooks_json_path`` to ``native_direct`` when ready.

    If a native binary is present and matches ``expected_version`` (when given),
    rewrites all owned hook sections to ``<exe> hooks <subcommand>`` (preferring
    the windowless Windows sibling when present). Otherwise fails open to
    :func:`stamp_hooks_json_python_exe`.
    """
    target = Path(hooks_json_path)
    if not target.is_file():
        return HooksRewriteResult(
            ok=False,
            mode="missing",
            hooks_json_path=str(target),
            commands_rewritten=0,
            reason="hooks_json_missing",
        )

    if _is_native_hooks_disabled():
        return stamp_hooks_json_python_exe(
            target,
            python_exe=python_exe,
            create_backup=create_backup,
        )

    candidate = _resolve_candidate_native_exe(native_hooks_exe, platform=platform)
    if candidate is None:
        return stamp_hooks_json_python_exe(
            target,
            python_exe=python_exe,
            create_backup=create_backup,
        )

    exp_norm = _normalize_version_token(expected_version)
    if exp_norm:
        actual_ver = _probe_native_version(candidate)
        if not actual_ver:
            return stamp_hooks_json_python_exe(
                target,
                python_exe=python_exe,
                create_backup=create_backup,
            )
        actual_norm = _normalize_version_token(actual_ver)
        if actual_norm != exp_norm and not _candidate_release_matches_expected(
            candidate, exp_norm
        ):
            return stamp_hooks_json_python_exe(
                target,
                python_exe=python_exe,
                create_backup=create_backup,
            )

    detected = detect_hooks_mode(target)
    if detected["mode"] == "native_direct" and detected["python_command_count"] == 0:
        cand_norm = os.path.normcase(os.path.normpath(str(candidate)))
        existing_paths = {
            os.path.normcase(os.path.normpath(p))
            for p in detected.get("native_binary_paths", [])
        }
        if existing_paths == {cand_norm}:
            return HooksRewriteResult(
                ok=True,
                mode="native_direct",
                hooks_json_path=str(target),
                commands_rewritten=0,
                native_binary_path=str(candidate),
                reason="already_native_direct",
            )

    backup_path = target.with_suffix(target.suffix + ".bak") if create_backup else None
    return rewrite_hooks_json(
        target,
        mode="native_direct",
        native_hooks_exe=candidate,
        python_exe=python_exe or sys.executable,
        backup_path=backup_path,
    )
