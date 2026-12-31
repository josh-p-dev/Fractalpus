"""Native Pure-Blood S0 shift card and DONE.json scanner bridge with Python fallback.

Discovers the compiled ``shift_card_scan_s0`` native binary when available and
falls back honestly to a deterministic pure-Python reference implementation when
absent, disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented caps.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.bus import BusCommandSpec
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_SHIFT_CARD_SCAN_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_SHIFT_CARD_SCAN_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0
_UTF8_BOM = b"\xef\xbb\xbf"

_ACTIVE_STATUSES: frozenset[str] = frozenset({"active", "running", "in_progress", "in-progress"})
_RETIRED_STATUSES: frozenset[str] = frozenset({"retired", "archived", "closed"})
_STALE_STATUSES: frozenset[str] = frozenset({"stale", "expired", "orphaned"})

_COMPLETED_STATUSES: frozenset[str] = frozenset({"completed", "done", "ok"})
_FAILED_STATUSES: frozenset[str] = frozenset({"failed", "error", "blocked"})


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def _strip_boms(raw: bytes) -> tuple[bytes, bool]:
    stripped = False
    while raw.startswith(_UTF8_BOM):
        raw = raw[len(_UTF8_BOM) :]
        stripped = True
    return raw, stripped


def _str_field(data: dict[str, Any], key: str) -> str:
    val = data.get(key)
    return val if isinstance(val, str) else ""


def _elapsed_ms(t0_ns: int) -> float:
    return round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)


def _is_ignored_shift_file(file_name: str) -> bool:
    lower = file_name.lower()
    if lower.endswith((".staleness", ".staleness.json")):
        return True
    return not lower.endswith(".json")


def _has_done_manifest(
    shifts_path: Path,
    done_path: Path | None,
    conversation_id: str,
    slot: str,
) -> bool:
    if done_path is not None:
        if conversation_id:
            if (done_path / conversation_id / "DONE.json").is_file():
                return True
            if (done_path / f"{conversation_id}.DONE.json").is_file():
                return True
        if slot and (done_path / slot / "DONE.json").is_file():
            return True
    return bool(conversation_id and (shifts_path / conversation_id / "DONE.json").is_file())


def resolve_shift_card_scan_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``shift_card_scan_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("shift_card_scan_s0.exe", "shift_card_scan_s0")
        if sys.platform == "win32"
        else ("shift_card_scan_s0", "shift_card_scan_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "shift_card_scan_s0" / "target" / "release",
        Path("fractalpus-native") / "shift_card_scan_s0" / "build",
        Path("fractalpus-native") / "shift_card_scan_s0" / "target",
        Path("fractalpus-native") / "shift_card_scan_s0",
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


def _invoke_native_scan(
    binary: Path,
    payload: dict[str, Any],
    *,
    expected_op: str,
    t0_ns: int,
) -> tuple[dict[str, Any] | None, str | None]:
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

    elapsed = _elapsed_ms(t0_ns)

    if parsed.get("ok") is False:
        err_code = str(parsed.get("error_code") or "NATIVE_ERROR")
        if err_code == "DIR_NOT_FOUND":
            if expected_op == "scan_shift_cards":
                return {
                    "ok": False,
                    "backend": "native_blood_s0",
                    "used_native": True,
                    "fallback_reason": None,
                    "elapsed_ms": elapsed,
                    "op": "scan_shift_cards",
                    "error_code": "DIR_NOT_FOUND",
                    "error": str(parsed.get("error") or "Directory not found"),
                    "total_scanned": 0,
                    "active_count": 0,
                    "retired_count": 0,
                    "stale_count": 0,
                    "corrupt_count": 0,
                    "ignored_sidecars": 0,
                    "cards": [],
                }, None
            return {
                "ok": False,
                "backend": "native_blood_s0",
                "used_native": True,
                "fallback_reason": None,
                "elapsed_ms": elapsed,
                "op": "scan_done_manifests",
                "error_code": "DIR_NOT_FOUND",
                "error": str(parsed.get("error") or "Directory not found"),
                "total_scanned": 0,
                "completed_count": 0,
                "failed_count": 0,
                "corrupt_count": 0,
                "ignored_sidecars": 0,
                "manifests": [],
            }, None
        return None, f"native_failed:{err_code}"

    if proc.returncode != 0:
        err_snip = (proc.stderr or "").strip()[:200]
        return None, f"native_nonzero_exit({proc.returncode}):{err_snip}"

    if expected_op == "scan_shift_cards":
        if "cards" not in parsed or "total_scanned" not in parsed:
            return None, "native_missing_required_fields"
        return {
            "ok": True,
            "backend": "native_blood_s0",
            "used_native": True,
            "fallback_reason": None,
            "elapsed_ms": elapsed,
            "op": "scan_shift_cards",
            "total_scanned": int(parsed.get("total_scanned", 0)),
            "active_count": int(parsed.get("active_count", 0)),
            "retired_count": int(parsed.get("retired_count", 0)),
            "stale_count": int(parsed.get("stale_count", 0)),
            "corrupt_count": int(parsed.get("corrupt_count", 0)),
            "ignored_sidecars": int(parsed.get("ignored_sidecars", 0)),
            "cards": list(parsed.get("cards", [])),
        }, None

    if "manifests" not in parsed or "total_scanned" not in parsed:
        return None, "native_missing_required_fields"
    return {
        "ok": True,
        "backend": "native_blood_s0",
        "used_native": True,
        "fallback_reason": None,
        "elapsed_ms": elapsed,
        "op": "scan_done_manifests",
        "total_scanned": int(parsed.get("total_scanned", 0)),
        "completed_count": int(parsed.get("completed_count", 0)),
        "failed_count": int(parsed.get("failed_count", 0)),
        "corrupt_count": int(parsed.get("corrupt_count", 0)),
        "ignored_sidecars": int(parsed.get("ignored_sidecars", 0)),
        "manifests": list(parsed.get("manifests", [])),
    }, None


def _scan_shift_cards_python(
    shifts_path: Path,
    done_path: Path | None,
    *,
    fallback_reason: str | None,
    t0_ns: int,
) -> dict[str, Any]:
    if not shifts_path.is_dir():
        return {
            "ok": False,
            "backend": "python_fallback",
            "used_native": False,
            "fallback_reason": fallback_reason,
            "elapsed_ms": _elapsed_ms(t0_ns),
            "op": "scan_shift_cards",
            "error_code": "DIR_NOT_FOUND",
            "error": f"Directory not found: {shifts_path}",
            "total_scanned": 0,
            "active_count": 0,
            "retired_count": 0,
            "stale_count": 0,
            "corrupt_count": 0,
            "ignored_sidecars": 0,
            "cards": [],
        }

    cards: list[dict[str, Any]] = []
    active_count = 0
    retired_count = 0
    stale_count = 0
    corrupt_count = 0
    ignored_sidecars = 0

    for entry in os.scandir(shifts_path):
        if entry.is_dir(follow_symlinks=True):
            continue
        if not entry.is_file(follow_symlinks=True):
            continue
        file_name = entry.name
        if _is_ignored_shift_file(file_name):
            ignored_sidecars += 1
            continue

        raw_bytes = Path(entry.path).read_bytes()
        cleaned, bom_stripped = _strip_boms(raw_bytes)
        try:
            text = cleaned.decode("utf-8")
        except UnicodeDecodeError:
            corrupt_count += 1
            cards.append(
                {
                    "file_name": file_name,
                    "conversation_id": "",
                    "slot": "",
                    "level": "",
                    "role": "",
                    "status": "",
                    "done_present": False,
                    "bom_stripped": bom_stripped,
                    "parse_error": "invalid_utf8",
                }
            )
            continue

        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            corrupt_count += 1
            cards.append(
                {
                    "file_name": file_name,
                    "conversation_id": "",
                    "slot": "",
                    "level": "",
                    "role": "",
                    "status": "",
                    "done_present": False,
                    "bom_stripped": bom_stripped,
                    "parse_error": "invalid_json",
                }
            )
            continue

        if not isinstance(parsed, dict):
            corrupt_count += 1
            cards.append(
                {
                    "file_name": file_name,
                    "conversation_id": "",
                    "slot": "",
                    "level": "",
                    "role": "",
                    "status": "",
                    "done_present": False,
                    "bom_stripped": bom_stripped,
                    "parse_error": "invalid_json",
                }
            )
            continue

        conversation_id = _str_field(parsed, "conversation_id")
        slot = _str_field(parsed, "slot")
        level = _str_field(parsed, "level")
        role = _str_field(parsed, "role")
        status = _str_field(parsed, "status")
        status_norm = status.strip().lower()

        if status_norm in _ACTIVE_STATUSES:
            active_count += 1
        elif status_norm in _RETIRED_STATUSES:
            retired_count += 1
        elif status_norm in _STALE_STATUSES:
            stale_count += 1

        done_present = _has_done_manifest(shifts_path, done_path, conversation_id, slot)
        cards.append(
            {
                "file_name": file_name,
                "conversation_id": conversation_id,
                "slot": slot,
                "level": level,
                "role": role,
                "status": status,
                "done_present": done_present,
                "bom_stripped": bom_stripped,
                "parse_error": "",
            }
        )

    cards.sort(key=lambda item: item["file_name"])
    return {
        "ok": True,
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": _elapsed_ms(t0_ns),
        "op": "scan_shift_cards",
        "total_scanned": len(cards),
        "active_count": active_count,
        "retired_count": retired_count,
        "stale_count": stale_count,
        "corrupt_count": corrupt_count,
        "ignored_sidecars": ignored_sidecars,
        "cards": cards,
    }


def _scan_done_manifests_python(
    root_path: Path,
    *,
    fallback_reason: str | None,
    t0_ns: int,
) -> dict[str, Any]:
    if not root_path.is_dir():
        return {
            "ok": False,
            "backend": "python_fallback",
            "used_native": False,
            "fallback_reason": fallback_reason,
            "elapsed_ms": _elapsed_ms(t0_ns),
            "op": "scan_done_manifests",
            "error_code": "DIR_NOT_FOUND",
            "error": f"Directory not found: {root_path}",
            "total_scanned": 0,
            "completed_count": 0,
            "failed_count": 0,
            "corrupt_count": 0,
            "ignored_sidecars": 0,
            "manifests": [],
        }

    manifests: list[dict[str, Any]] = []
    completed_count = 0
    failed_count = 0
    corrupt_count = 0
    ignored_sidecars = 0

    for dirpath, _dirnames, filenames in os.walk(root_path):
        base = Path(dirpath)
        for fname in filenames:
            if fname.lower() != "done.json":
                ignored_sidecars += 1
                continue
            full_path = base / fname
            rel_name = full_path.relative_to(root_path).as_posix()

            raw_bytes = full_path.read_bytes()
            cleaned, bom_stripped = _strip_boms(raw_bytes)
            try:
                text = cleaned.decode("utf-8")
            except UnicodeDecodeError:
                corrupt_count += 1
                manifests.append(
                    {
                        "file_name": rel_name,
                        "conversation_id": "",
                        "slot": "",
                        "level": "",
                        "role": "",
                        "status": "",
                        "bom_stripped": bom_stripped,
                        "parse_error": "invalid_utf8",
                    }
                )
                continue

            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                corrupt_count += 1
                manifests.append(
                    {
                        "file_name": rel_name,
                        "conversation_id": "",
                        "slot": "",
                        "level": "",
                        "role": "",
                        "status": "",
                        "bom_stripped": bom_stripped,
                        "parse_error": "invalid_json",
                    }
                )
                continue

            if not isinstance(parsed, dict):
                corrupt_count += 1
                manifests.append(
                    {
                        "file_name": rel_name,
                        "conversation_id": "",
                        "slot": "",
                        "level": "",
                        "role": "",
                        "status": "",
                        "bom_stripped": bom_stripped,
                        "parse_error": "invalid_json",
                    }
                )
                continue

            conversation_id = _str_field(parsed, "conversation_id")
            slot = _str_field(parsed, "slot")
            level = _str_field(parsed, "level")
            role = _str_field(parsed, "role")
            status = _str_field(parsed, "status")
            status_norm = status.strip().lower()

            if status_norm in _COMPLETED_STATUSES:
                completed_count += 1
            elif status_norm in _FAILED_STATUSES:
                failed_count += 1

            manifests.append(
                {
                    "file_name": rel_name,
                    "conversation_id": conversation_id,
                    "slot": slot,
                    "level": level,
                    "role": role,
                    "status": status,
                    "bom_stripped": bom_stripped,
                    "parse_error": "",
                }
            )

    manifests.sort(key=lambda item: item["file_name"])
    return {
        "ok": True,
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": _elapsed_ms(t0_ns),
        "op": "scan_done_manifests",
        "total_scanned": len(manifests),
        "completed_count": completed_count,
        "failed_count": failed_count,
        "corrupt_count": corrupt_count,
        "ignored_sidecars": ignored_sidecars,
        "manifests": manifests,
    }


def scan_shift_cards(
    shifts_dir: str | Path,
    *,
    done_dir: str | Path | None = None,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Scan a directory of shift card JSON files using Blood S0 or Python fallback."""
    t0_ns = time.perf_counter_ns()
    shifts_path = Path(shifts_dir)
    done_path = Path(done_dir) if done_dir is not None else None

    fallback_reason: str | None = None
    if force_python:
        fallback_reason = "force_python"
    elif _env_disabled():
        fallback_reason = "disabled_by_env"
    else:
        binary = resolve_shift_card_scan_s0_binary(binary_path=binary_path)
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            native_res, err = _invoke_native_scan(
                binary,
                {
                    "op": "scan_shift_cards",
                    "dir": str(shifts_path),
                    "done_dir": str(done_path) if done_path is not None else "",
                },
                expected_op="scan_shift_cards",
                t0_ns=t0_ns,
            )
            if native_res is not None:
                return native_res
            fallback_reason = err or "native_invocation_failed"

    return _scan_shift_cards_python(
        shifts_path,
        done_path,
        fallback_reason=fallback_reason,
        t0_ns=t0_ns,
    )


def scan_done_manifests(
    root_dir: str | Path,
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Recursively scan ``DONE.json`` manifests using Blood S0 or Python fallback."""
    t0_ns = time.perf_counter_ns()
    root_path = Path(root_dir)

    fallback_reason: str | None = None
    if force_python:
        fallback_reason = "force_python"
    elif _env_disabled():
        fallback_reason = "disabled_by_env"
    else:
        binary = resolve_shift_card_scan_s0_binary(binary_path=binary_path)
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            native_res, err = _invoke_native_scan(
                binary,
                {
                    "op": "scan_done_manifests",
                    "dir": str(root_path),
                },
                expected_op="scan_done_manifests",
                t0_ns=t0_ns,
            )
            if native_res is not None:
                return native_res
            fallback_reason = err or "native_invocation_failed"

    return _scan_done_manifests_python(
        root_path,
        fallback_reason=fallback_reason,
        t0_ns=t0_ns,
    )


def cmd_scan_shift_cards(args: argparse.Namespace) -> int:
    target_dir = getattr(args, "dir", None)
    if not target_dir:
        print("scan-shift-cards: --dir <path> is required", file=sys.stderr)
        return 2

    mode = str(getattr(args, "mode", "cards") or "cards").strip().lower()
    done_dir = getattr(args, "done_dir", None)
    backend_choice = str(getattr(args, "backend", "auto") or "auto").strip().lower()
    as_json = bool(getattr(args, "json", False))

    if backend_choice == "blood_s0":
        binary = resolve_shift_card_scan_s0_binary()
        if binary is None or _env_disabled():
            reason = "disabled_by_env" if _env_disabled() else "native_binary_not_found"
            op_name = "scan_done_manifests" if mode == "done" else "scan_shift_cards"
            payload: dict[str, Any] = {
                "ok": False,
                "error_code": "NATIVE_BACKEND_UNAVAILABLE",
                "error": f"blood_s0 backend requested but unavailable ({reason})",
                "backend": "native_blood_s0",
                "used_native": False,
                "fallback_reason": reason,
                "elapsed_ms": 0.0,
                "op": op_name,
                "total_scanned": 0,
            }
            if as_json:
                print(json.dumps(payload, ensure_ascii=False))
            else:
                print(payload["error"], file=sys.stderr)
            return 1
        if mode == "done":
            result = scan_done_manifests(target_dir, binary_path=binary, force_python=False)
        else:
            result = scan_shift_cards(
                target_dir,
                done_dir=done_dir,
                binary_path=binary,
                force_python=False,
            )
        if not result.get("used_native"):
            result = {
                **result,
                "ok": False,
                "error_code": "NATIVE_BACKEND_FAILED",
                "error": f"blood_s0 backend failed: {result.get('fallback_reason')}",
            }
    else:
        force_python = backend_choice == "python"
        if mode == "done":
            result = scan_done_manifests(target_dir, force_python=force_python)
        else:
            result = scan_shift_cards(
                target_dir,
                done_dir=done_dir,
                force_python=force_python,
            )

    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    elif result.get("ok"):
        print(
            f"scan-shift-cards: mode={mode} backend={result['backend']} "
            f"scanned={result['total_scanned']} corrupt={result['corrupt_count']} "
            f"ignored={result['ignored_sidecars']}"
        )
    else:
        print(
            f"scan-shift-cards failed ({result.get('error_code', 'ERROR')}): "
            f"{result.get('error', '')}",
            file=sys.stderr,
        )

    return 0 if result.get("ok") else 1


def register_shift_card_scan_subcommand(
    subparsers: Any,
    org_bus_mod: Any = None,
) -> None:
    """Register the ``scan-shift-cards`` bus subcommand."""
    del org_bus_mod
    parser = subparsers.add_parser(
        "scan-shift-cards",
        allow_abbrev=False,
        help="Pure-Blood S0 shift card and DONE.json scanner",
    )
    parser.add_argument(
        "--dir",
        required=True,
        help="Path to shift cards directory (or root directory for --mode done)",
    )
    parser.add_argument(
        "--done-dir",
        default=None,
        help="Optional path to directory containing DONE.json manifests",
    )
    parser.add_argument(
        "--mode",
        choices=("cards", "done"),
        default="cards",
        help="Scan mode: shift cards or recursive DONE.json manifests (default: cards)",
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
    parser.set_defaults(func=cmd_scan_shift_cards, scan_shift_cards_parser=parser)


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("scan-shift-cards",),
    register=register_shift_card_scan_subcommand,
    help="Pure-Blood S0 shift card and DONE.json scanner",
)


__all__ = [
    "BUS_COMMAND_SPEC",
    "cmd_scan_shift_cards",
    "register_shift_card_scan_subcommand",
    "resolve_shift_card_scan_s0_binary",
    "scan_done_manifests",
    "scan_shift_cards",
]
