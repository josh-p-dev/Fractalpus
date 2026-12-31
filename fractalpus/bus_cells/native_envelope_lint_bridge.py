"""Native Pure-Blood S0 bus envelope & directory-card lint bridge with Python fallback.

Discovers the compiled ``bus_envelope_lint_s0`` native binary when available and
falls back honestly to a deterministic pure-stdlib Python implementation when
absent, disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented caps.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_BUS_ENVELOPE_LINT_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_BUS_ENVELOPE_LINT_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0

_VALID_KINDS: frozenset[str] = frozenset(
    {
        "message",
        "handoff",
        "status",
        "blocker",
        "result",
        "directive",
        "heartbeat",
        "alert",
        "receipt",
    }
)
_VALID_PRIORITIES: frozenset[str] = frozenset({"low", "normal", "high", "urgent", "critical"})
_VALID_LEVELS: frozenset[str] = frozenset({"L0", "L1", "L2", "L3"})


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def _has_whitespace(value: str) -> bool:
    return any(ch in (" ", "\t", "\n", "\r") for ch in value)


def _is_valid_iso_timestamp(ts: str) -> bool:
    if len(ts) < 10:
        return False
    return ("-" in ts) and (":" in ts) and ("T" in ts or " " in ts)


def _str_field(data: dict[str, Any], key: str) -> str:
    val = data.get(key)
    return val if isinstance(val, str) else ""


def resolve_bus_envelope_lint_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``bus_envelope_lint_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("bus_envelope_lint_s0.exe", "bus_envelope_lint_s0")
        if sys.platform == "win32"
        else ("bus_envelope_lint_s0", "bus_envelope_lint_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "bus_envelope_lint_s0" / "target" / "release",
        Path("fractalpus-native") / "bus_envelope_lint_s0" / "build",
        Path("fractalpus-native") / "bus_envelope_lint_s0" / "target",
        Path("fractalpus-native") / "bus_envelope_lint_s0",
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


def _invoke_native(binary: Path, payload: dict[str, Any]) -> dict[str, Any] | None:
    request_json = json.dumps(payload, ensure_ascii=False)
    try:
        proc = subprocess.run(
            [str(binary)],
            input=request_json,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_DEFAULT_SUBPROCESS_TIMEOUT_S,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    raw_out = (proc.stdout or "").strip()
    if proc.returncode != 0 or not raw_out:
        return None
    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) and parsed.get("ok") is True else None


def _lint_envelope_python(envelope: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    env_id = _str_field(envelope, "id")
    sender = _str_field(envelope, "sender")
    recipient = _str_field(envelope, "recipient")
    kind = _str_field(envelope, "kind")
    priority = _str_field(envelope, "priority")
    timestamp = _str_field(envelope, "timestamp")

    if not env_id.strip():
        errors.append("missing_field:id")
    if not sender.strip():
        errors.append("missing_field:sender")
    elif _has_whitespace(sender):
        errors.append("malformed_id:sender")
    if not recipient.strip():
        errors.append("missing_field:recipient")
    elif _has_whitespace(recipient):
        errors.append("malformed_id:recipient")
    if not kind.strip():
        errors.append("missing_field:kind")
    elif kind not in _VALID_KINDS:
        errors.append(f"invalid_kind:{kind}")
    if priority and priority not in _VALID_PRIORITIES:
        errors.append(f"invalid_priority:{priority}")
    if not timestamp.strip():
        errors.append("missing_field:timestamp")
    elif not _is_valid_iso_timestamp(timestamp):
        errors.append(f"invalid_timestamp:{timestamp}")

    return {
        "ok": True,
        "valid": len(errors) == 0,
        "errors": errors,
        "backend": "python_fallback",
    }


def _lint_card_python(card: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    slot = _str_field(card, "slot")
    cid = _str_field(card, "cid")
    level = _str_field(card, "level")
    role = _str_field(card, "role")
    updated_utc = _str_field(card, "updated_utc")

    if not slot.strip():
        errors.append("missing_field:slot")
    if not cid.strip():
        errors.append("missing_field:cid")
    elif _has_whitespace(cid):
        errors.append("malformed_id:cid")
    if not level.strip():
        errors.append("missing_field:level")
    elif level not in _VALID_LEVELS:
        errors.append(f"invalid_level:{level}")
    if not role.strip():
        errors.append("missing_field:role")
    if not updated_utc.strip():
        errors.append("missing_field:updated_utc")
    elif not _is_valid_iso_timestamp(updated_utc):
        errors.append(f"invalid_timestamp:{updated_utc}")

    return {
        "ok": True,
        "valid": len(errors) == 0,
        "errors": errors,
        "backend": "python_fallback",
    }


def lint_envelope(
    envelope: dict[str, Any],
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Validate a bus message envelope using native S0 when available."""
    if prefer_native and not _env_disabled():
        binary = resolve_bus_envelope_lint_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is not None:
            res = _invoke_native(binary, {"op": "lint_envelope", "envelope": envelope})
            if res is not None:
                return res
    return _lint_envelope_python(envelope)


def lint_directory_card(
    card: dict[str, Any],
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Validate a bus directory card using native S0 when available."""
    if prefer_native and not _env_disabled():
        binary = resolve_bus_envelope_lint_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is not None:
            res = _invoke_native(binary, {"op": "lint_card", "card": card})
            if res is not None:
                return res
    return _lint_card_python(card)


def self_test(
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Return engine metadata from native S0 or honest Python fallback."""
    if prefer_native and not _env_disabled():
        binary = resolve_bus_envelope_lint_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is not None:
            res = _invoke_native(binary, {"op": "self_test"})
            if res is not None:
                return res
    return {
        "ok": True,
        "backend": "python_fallback",
        "engine": "bus_envelope_lint_s0",
        "version": "0.1.0",
    }
