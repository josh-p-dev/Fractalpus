"""Native Pure-Blood S0 bus journal coalescer bridge with Python parity fallback.

Self-registering cellular bus organ exposing the ``compact-journal`` subcommand
via ``BUS_COMMAND_SPEC``. Discovers the compiled ``bus_compact_s0`` native binary
when available and falls back honestly to a deterministic pure-Python reference
implementation when absent, disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented caps.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.bus import BusCommandSpec
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_BUS_COMPACT_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_BUS_COMPACT_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0

DEFAULT_TERMINAL_KINDS: tuple[str, ...] = ("DONE", "BLOCKED", "ERROR", "ACK", "HANDOFF")
_TERMINAL_FIELDS: tuple[str, ...] = ("kind", "event_type", "status", "type")
_MARKER_FIELDS: tuple[str, ...] = ("message", "content", "body", "event", "kind", "status")
_EVENT_TERMINAL_MARKERS: tuple[str, ...] = ("[HANDOFF_ACK]", "DONE.json")
_MALFORMED_LITERAL_MARKERS: tuple[str, ...] = ("[HANDOFF_ACK]", "DONE.json")
_SENDER_FIELDS: tuple[str, ...] = ("sender", "from", "agent", "cid")
_TOPIC_FIELDS: tuple[str, ...] = ("topic", "channel", "kind", "event_type", "type")


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def _normalize_terminal_kinds(terminal_kinds: Sequence[str] | None) -> tuple[str, ...]:
    if terminal_kinds is None:
        return DEFAULT_TERMINAL_KINDS
    seen: list[str] = []
    seen_set: set[str] = set()
    for raw in terminal_kinds:
        item = str(raw).strip().upper()
        if item and item not in seen_set:
            seen_set.add(item)
            seen.append(item)
    return tuple(seen) if seen else DEFAULT_TERMINAL_KINDS


def _line_has_terminal_marker(
    line: str,
    terminal_kinds: tuple[str, ...],
) -> bool:
    folded = line.casefold()
    for marker in _MALFORMED_LITERAL_MARKERS:
        if marker.casefold() in folded:
            return True
    for kind in terminal_kinds:
        if kind and kind.casefold() in folded:
            return True
    return False


def _event_is_terminal(
    event: Mapping[str, Any],
    terminal_kind_set: frozenset[str],
) -> bool:
    for field in _TERMINAL_FIELDS:
        val = event.get(field)
        if isinstance(val, str) and val.strip().upper() in terminal_kind_set:
            return True
    for field in _MARKER_FIELDS:
        val = event.get(field)
        if isinstance(val, str):
            folded = val.casefold()
            for marker in _EVENT_TERMINAL_MARKERS:
                if marker.casefold() in folded:
                    return True
    return False


def _first_str_field(event: Mapping[str, Any], fields: tuple[str, ...]) -> str:
    for field in fields:
        val = event.get(field)
        if isinstance(val, str) and val:
            return val
    return ""


def _extract_group_key(event: Mapping[str, Any]) -> tuple[str, str]:
    sender = _first_str_field(event, _SENDER_FIELDS)
    topic = _first_str_field(event, _TOPIC_FIELDS)
    return (sender, topic)


def _strip_bom(text: str) -> str:
    return text.lstrip("\ufeff")


def _coerce_input_to_jsonl(jsonl_or_events: str | bytes | Iterable[Any]) -> tuple[str, int]:
    if isinstance(jsonl_or_events, bytes):
        text = jsonl_or_events.decode("utf-8", errors="replace")
        return text, len(jsonl_or_events)
    if isinstance(jsonl_or_events, str):
        return jsonl_or_events, len(jsonl_or_events.encode("utf-8"))
    lines: list[str] = []
    for item in jsonl_or_events:
        if isinstance(item, str):
            lines.append(item)
        else:
            lines.append(json.dumps(item, separators=(",", ":"), ensure_ascii=False))
    text = ("\n".join(lines) + "\n") if lines else ""
    return text, len(text.encode("utf-8"))


def _serialize_event(item: Any, is_raw_line: bool) -> str:
    if is_raw_line:
        return str(item)
    return json.dumps(item, separators=(",", ":"), ensure_ascii=False)


def _atomic_write_utf8(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def resolve_bus_compact_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``bus_compact_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("bus_compact_s0.exe", "bus_compact_s0")
        if sys.platform == "win32"
        else ("bus_compact_s0", "bus_compact_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "bus_compact_s0" / "target" / "release",
        Path("fractalpus-native") / "bus_compact_s0" / "build",
        Path("fractalpus-native") / "bus_compact_s0" / "target",
        Path("fractalpus-native") / "bus_compact_s0",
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


def _compact_python_reference(
    raw_text: str,
    *,
    bytes_in: int,
    terminal_kinds: tuple[str, ...],
    strict: bool,
    fallback_reason: str | None,
    t0_ns: int,
) -> dict[str, Any]:
    """Deterministic pure-Python parity implementation of Blood S0 coalescing."""
    terminal_kind_set = frozenset(terminal_kinds)

    cleaned = _strip_bom(raw_text)
    entries: list[tuple[str, Any, tuple[str, str] | None]] = []
    # Entry kinds: "terminal", "non_terminal", "raw_terminal", "other_json"
    last_non_terminal_index: dict[tuple[str, str], int] = {}
    malformed_lines = 0
    input_events = 0

    for line_no, raw_line in enumerate(cleaned.splitlines(), start=1):
        line = _strip_bom(raw_line).strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError as exc:
            malformed_lines += 1
            if strict:
                elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
                return {
                    "ok": False,
                    "error_code": "MALFORMED_JSONL",
                    "error": f"Malformed JSONL at line {line_no}: {exc}",
                    "backend": "python_fallback",
                    "used_native": False,
                    "fallback_reason": fallback_reason,
                    "elapsed_ms": elapsed_ms,
                    "input_events": input_events,
                    "output_events": 0,
                    "coalesced_events": 0,
                    "bytes_in": bytes_in,
                    "bytes_out": 0,
                    "bytes_saved": 0,
                    "preserved_terminals": 0,
                    "malformed_lines": malformed_lines,
                    "compacted_jsonl": "",
                    "events": [],
                }
            if _line_has_terminal_marker(line, terminal_kinds):
                input_events += 1
                entries.append(("raw_terminal", line, None))
            continue

        input_events += 1
        if isinstance(parsed, dict):
            if _event_is_terminal(parsed, terminal_kind_set):
                entries.append(("terminal", parsed, None))
            else:
                key = _extract_group_key(parsed)
                last_non_terminal_index[key] = len(entries)
                entries.append(("non_terminal", parsed, key))
        else:
            entries.append(("other_json", parsed, None))

    emitted_events: list[Any] = []
    emitted_lines: list[str] = []
    preserved_terminals = 0

    for idx, (kind, payload, key) in enumerate(entries):
        if kind == "non_terminal":
            if key is not None and last_non_terminal_index.get(key) == idx:
                emitted_events.append(payload)
                emitted_lines.append(_serialize_event(payload, is_raw_line=False))
        elif kind == "terminal":
            preserved_terminals += 1
            emitted_events.append(payload)
            emitted_lines.append(_serialize_event(payload, is_raw_line=False))
        elif kind == "raw_terminal":
            preserved_terminals += 1
            emitted_events.append(payload)
            emitted_lines.append(_serialize_event(payload, is_raw_line=True))
        else:
            emitted_events.append(payload)
            emitted_lines.append(_serialize_event(payload, is_raw_line=False))

    compacted_jsonl = "\n".join(emitted_lines)
    output_events = len(emitted_events)
    coalesced_events = input_events - output_events
    bytes_out = len(compacted_jsonl.encode("utf-8"))
    bytes_saved = max(0, bytes_in - bytes_out)
    elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)

    return {
        "ok": True,
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": elapsed_ms,
        "input_events": input_events,
        "output_events": output_events,
        "coalesced_events": coalesced_events,
        "bytes_in": bytes_in,
        "bytes_out": bytes_out,
        "bytes_saved": bytes_saved,
        "preserved_terminals": preserved_terminals,
        "malformed_lines": malformed_lines,
        "compacted_jsonl": compacted_jsonl,
        "events": emitted_events,
    }


def _invoke_native_compact(
    binary: Path,
    raw_text: str,
    *,
    bytes_in: int,
    terminal_kinds: tuple[str, ...],
    strict: bool,
    t0_ns: int,
) -> tuple[dict[str, Any] | None, str | None]:
    cmd: list[str] = [str(binary)]
    request_payload = json.dumps(
        {
            "op": "compact",
            "jsonl": raw_text,
            "strict": bool(strict),
            "terminal_kinds": list(terminal_kinds),
        },
        ensure_ascii=False,
    )

    try:
        proc = subprocess.run(
            cmd,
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

    elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)

    if parsed.get("ok") is False:
        err_code = str(parsed.get("error_code") or "NATIVE_ERROR")
        if err_code == "MALFORMED_JSONL":
            return {
                "ok": False,
                "error_code": err_code,
                "error": str(parsed.get("error") or "Malformed JSONL"),
                "backend": "blood_s0",
                "used_native": True,
                "fallback_reason": None,
                "elapsed_ms": elapsed_ms,
                "input_events": int(parsed.get("input_events", 0)),
                "output_events": int(parsed.get("output_events", 0)),
                "coalesced_events": int(parsed.get("coalesced_events", 0)),
                "bytes_in": int(parsed.get("bytes_in", bytes_in)),
                "bytes_out": int(parsed.get("bytes_out", 0)),
                "bytes_saved": int(parsed.get("bytes_saved", 0)),
                "preserved_terminals": int(parsed.get("preserved_terminals", 0)),
                "malformed_lines": int(parsed.get("malformed_lines", 0)),
                "compacted_jsonl": str(parsed.get("compacted_jsonl", "")),
                "events": list(parsed.get("events", [])),
            }, None
        return None, f"native_failed:{err_code}"

    if proc.returncode != 0:
        err_snip = (proc.stderr or "").strip()[:200]
        return None, f"native_nonzero_exit({proc.returncode}):{err_snip}"

    if "compacted_jsonl" not in parsed or "input_events" not in parsed:
        return None, "native_missing_required_fields"

    compacted_jsonl = str(parsed.get("compacted_jsonl", ""))
    events_raw = parsed.get("events")
    if isinstance(events_raw, list):
        events = events_raw
    else:
        events = []
        for line in compacted_jsonl.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                events.append(json.loads(stripped))
            except json.JSONDecodeError:
                events.append(stripped)

    input_events = int(parsed.get("input_events", 0))
    output_events = int(parsed.get("output_events", len(events)))
    coalesced_events = int(parsed.get("coalesced_events", input_events - output_events))
    native_bytes_in = int(parsed.get("bytes_in", bytes_in))
    bytes_out = int(parsed.get("bytes_out", len(compacted_jsonl.encode("utf-8"))))
    bytes_saved = int(parsed.get("bytes_saved", max(0, native_bytes_in - bytes_out)))
    preserved_terminals = int(parsed.get("preserved_terminals", 0))
    malformed_lines = int(parsed.get("malformed_lines", 0))

    return {
        "ok": True,
        "backend": "blood_s0",
        "used_native": True,
        "fallback_reason": None,
        "elapsed_ms": elapsed_ms,
        "input_events": input_events,
        "output_events": output_events,
        "coalesced_events": coalesced_events,
        "bytes_in": native_bytes_in,
        "bytes_out": bytes_out,
        "bytes_saved": bytes_saved,
        "preserved_terminals": preserved_terminals,
        "malformed_lines": malformed_lines,
        "compacted_jsonl": compacted_jsonl,
        "events": events,
    }, None


def compact_bus_journal(
    jsonl_or_events: str | bytes | Iterable[Any],
    *,
    terminal_kinds: Sequence[str] | None = None,
    strict: bool = False,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Coalesce a bus JSONL journal while preserving all terminal receipts."""
    t0_ns = time.perf_counter_ns()
    raw_text, bytes_in = _coerce_input_to_jsonl(jsonl_or_events)
    eff_terminal_kinds = _normalize_terminal_kinds(terminal_kinds)

    fallback_reason: str | None = None
    if force_python:
        fallback_reason = "force_python"
    elif _env_disabled():
        fallback_reason = "disabled_by_env"
    else:
        binary = resolve_bus_compact_s0_binary(binary_path=binary_path)
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            native_res, err = _invoke_native_compact(
                binary,
                raw_text,
                bytes_in=bytes_in,
                terminal_kinds=eff_terminal_kinds,
                strict=strict,
                t0_ns=t0_ns,
            )
            if native_res is not None:
                return native_res
            fallback_reason = err or "native_invocation_failed"

    return _compact_python_reference(
        raw_text,
        bytes_in=bytes_in,
        terminal_kinds=eff_terminal_kinds,
        strict=strict,
        fallback_reason=fallback_reason,
        t0_ns=t0_ns,
    )


def compact_journal_file(
    path: str | Path,
    *,
    in_place: bool = False,
    output_path: str | Path | None = None,
    terminal_kinds: Sequence[str] | None = None,
    strict: bool = False,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Coalesce a JSONL journal file with optional atomic in-place replacement."""
    target = Path(path)
    if in_place and output_path is not None:
        return {
            "ok": False,
            "error_code": "INVALID_ARGUMENTS",
            "error": "Cannot combine in_place=True with output_path",
            "backend": "python_fallback",
            "used_native": False,
            "fallback_reason": None,
            "elapsed_ms": 0.0,
            "input_events": 0,
            "output_events": 0,
            "coalesced_events": 0,
            "bytes_in": 0,
            "bytes_out": 0,
            "bytes_saved": 0,
            "preserved_terminals": 0,
            "malformed_lines": 0,
            "compacted_jsonl": "",
            "events": [],
            "path": str(target),
        }

    try:
        raw_bytes = target.read_bytes()
    except OSError as exc:
        return {
            "ok": False,
            "error_code": "READ_ERROR",
            "error": str(exc),
            "backend": "python_fallback",
            "used_native": False,
            "fallback_reason": None,
            "elapsed_ms": 0.0,
            "input_events": 0,
            "output_events": 0,
            "coalesced_events": 0,
            "bytes_in": 0,
            "bytes_out": 0,
            "bytes_saved": 0,
            "preserved_terminals": 0,
            "malformed_lines": 0,
            "compacted_jsonl": "",
            "events": [],
            "path": str(target),
        }

    result = compact_bus_journal(
        raw_bytes,
        terminal_kinds=terminal_kinds,
        strict=strict,
        binary_path=binary_path,
        force_python=force_python,
    )
    result["path"] = str(target)

    if result.get("ok"):
        if in_place:
            _atomic_write_utf8(target, result["compacted_jsonl"])
            result["output_path"] = str(target)
        elif output_path is not None:
            dest = Path(output_path)
            _atomic_write_utf8(dest, result["compacted_jsonl"])
            result["output_path"] = str(dest)

    return result


def cmd_compact_journal(args: argparse.Namespace) -> int:
    input_path = getattr(args, "input", None)
    if not input_path:
        print("compact-journal: --input <path> is required", file=sys.stderr)
        return 2

    backend_choice = str(getattr(args, "backend", "auto") or "auto").strip().lower()
    in_place = bool(getattr(args, "in_place", False))
    output_path = getattr(args, "output", None)
    strict = bool(getattr(args, "strict", False))
    as_json = bool(getattr(args, "json", False))

    if backend_choice == "blood_s0":
        binary = resolve_bus_compact_s0_binary()
        if binary is None or _env_disabled():
            reason = "disabled_by_env" if _env_disabled() else "native_binary_not_found"
            payload: dict[str, Any] = {
                "ok": False,
                "error_code": "NATIVE_BACKEND_UNAVAILABLE",
                "error": f"blood_s0 backend requested but unavailable ({reason})",
                "backend": "blood_s0",
                "used_native": False,
                "fallback_reason": reason,
                "elapsed_ms": 0.0,
                "input_events": 0,
                "output_events": 0,
                "coalesced_events": 0,
                "bytes_in": 0,
                "bytes_out": 0,
                "bytes_saved": 0,
                "preserved_terminals": 0,
                "malformed_lines": 0,
                "compacted_jsonl": "",
                "events": [],
                "path": str(input_path),
            }
            if as_json:
                print(json.dumps(payload, ensure_ascii=False))
            else:
                print(payload["error"], file=sys.stderr)
            return 1
        result = compact_journal_file(
            input_path,
            in_place=False,
            output_path=None,
            strict=strict,
            binary_path=binary,
            force_python=False,
        )
        if not result.get("used_native") and result.get("ok"):
            result = {
                **result,
                "ok": False,
                "error_code": "NATIVE_BACKEND_FAILED",
                "error": f"blood_s0 backend failed: {result.get('fallback_reason')}",
            }
        elif result.get("ok") and result.get("used_native"):
            target = Path(input_path)
            if in_place and output_path is not None:
                result = {
                    **result,
                    "ok": False,
                    "error_code": "INVALID_ARGUMENTS",
                    "error": "Cannot combine in_place=True with output_path",
                }
            elif in_place:
                _atomic_write_utf8(target, result["compacted_jsonl"])
                result["output_path"] = str(target)
            elif output_path is not None:
                dest = Path(output_path)
                _atomic_write_utf8(dest, result["compacted_jsonl"])
                result["output_path"] = str(dest)
    else:
        force_python = backend_choice == "python"
        result = compact_journal_file(
            input_path,
            in_place=in_place,
            output_path=output_path,
            strict=strict,
            force_python=force_python,
        )

    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    elif result.get("ok"):
        print(
            f"compact-journal: backend={result['backend']} "
            f"in={result['input_events']} out={result['output_events']} "
            f"coalesced={result['coalesced_events']} "
            f"terminals={result['preserved_terminals']} "
            f"malformed={result['malformed_lines']} "
            f"bytes_saved={result['bytes_saved']}"
        )
    else:
        print(
            f"compact-journal failed ({result.get('error_code', 'ERROR')}): "
            f"{result.get('error', '')}",
            file=sys.stderr,
        )

    return 0 if result.get("ok") else 1


def register_compact_journal_subcommand(
    subparsers: Any,
    org_bus_mod: Any = None,
) -> None:
    """Register the ``compact-journal`` bus subcommand."""
    del org_bus_mod
    parser = subparsers.add_parser(
        "compact-journal",
        allow_abbrev=False,
        help="Sub-millisecond Pure-Blood S0 bus journal coalescer",
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Path to input bus JSONL journal file",
    )
    parser.add_argument(
        "--in-place",
        action="store_true",
        help="Atomically replace the input file with compacted JSONL",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Write compacted JSONL to this output path",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail closed with MALFORMED_JSONL on any non-JSON line",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON receipt to stdout",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "blood_s0", "python"),
        default="auto",
        help="Execution backend (default: auto)",
    )
    parser.set_defaults(func=cmd_compact_journal, compact_journal_parser=parser)


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("compact-journal",),
    register=register_compact_journal_subcommand,
    help="Sub-millisecond Pure-Blood S0 bus journal coalescer",
)


__all__ = [
    "BUS_COMMAND_SPEC",
    "DEFAULT_TERMINAL_KINDS",
    "cmd_compact_journal",
    "compact_bus_journal",
    "compact_journal_file",
    "register_compact_journal_subcommand",
    "resolve_bus_compact_s0_binary",
]
