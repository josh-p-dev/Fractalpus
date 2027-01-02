"""Fail-closed thin Python bridge for native Blood S0 bus hot-path operations.

Dispatches ``status``, ``directory``, ``rebind``, and ``send`` through the
compiled ``fractalpus-native`` (``bus_comms``) binary when available and valid,
with truthful, schema-validated fallback to the pure-Python reference modules.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

BACKEND_NATIVE = "native_blood_s0"
BACKEND_S0_IPC = "s0_ipc_daemon"
BACKEND_PYTHON_FALLBACK = "python_fallback"

ENV_NATIVE_BIN = "FRACTALPUS_NATIVE_BUS_BIN"
ENV_DISABLE_NATIVE = "FRACTALPUS_DISABLE_NATIVE_BUS"

DEFAULT_TIMEOUT_S = 5.0
_TRUTHY_VALUES = frozenset({"1", "true", "yes"})
_NATIVE_BIN_CANDIDATES = ("fractalpus-native", "fractalpus-bus-comms")
_OPS_NATIVE_MANIFEST_NAMES = ("SHA256SUMS.txt", "fractalpus-native-SHA256SUMS.txt")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_OPS_NATIVE_FAILURE_REASONS = frozenset(
    {
        "sha256_mismatch",
        "sha256_manifest_missing",
        "sha256_manifest_unreadable",
        "sha256_manifest_entry_missing",
        "sha256_binary_unreadable",
    }
)
_SHA256_CHUNK_SIZE = 1024 * 1024
_SHA256_CACHE_LOCK = threading.Lock()
_SHA256_VERIFY_CACHE: dict[tuple[str, int, int, str, int], tuple[bool, str]] = {}


@dataclass(frozen=True)
class NativeDispatchResult:
    """Structured result and honest provenance for a dispatched bus operation."""

    op: str
    ok: bool
    data: Any
    backend: str
    fallback_reason: str | None = None
    binary_path: str | None = None
    elapsed_ms: float = 0.0
    returncode: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "op": self.op,
            "ok": self.ok,
            "data": self.data,
            "backend": self.backend,
            "fallback_reason": self.fallback_reason,
            "binary_path": self.binary_path,
            "elapsed_ms": self.elapsed_ms,
            "returncode": self.returncode,
        }


def _is_native_disabled() -> bool:
    raw = os.environ.get(ENV_DISABLE_NATIVE, "")
    return raw.strip().lower() in _TRUTHY_VALUES


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _ops_native_binary_names() -> tuple[str, ...]:
    if os.name == "nt":
        return ("fractalpus-native.exe", "fractalpus-native")
    return ("fractalpus-native", "fractalpus-native.exe")


def clear_ops_native_sha256_cache() -> None:
    """Clear the in-process SHA-256 verification cache for ``.ops/native`` binaries."""
    with _SHA256_CACHE_LOCK:
        _SHA256_VERIFY_CACHE.clear()


def _parse_sha256_manifest(manifest_path: Path) -> dict[str, str] | None:
    """Parse ``<64-hex-sha256>  <filename>`` entries from a SHA256SUMS manifest."""
    try:
        text = manifest_path.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    entries: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA256_LINE_RE.match(line)
        if not match:
            continue
        digest = match.group(1).lower()
        name = Path(match.group(2).strip()).name
        if not name:
            continue
        entries[name] = digest
        if os.name == "nt":
            entries[name.lower()] = digest
    return entries


def _compute_file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_SHA256_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def verify_ops_native_binary(binary_path: Path, manifest_path: Path) -> tuple[bool, str]:
    """Verify ``binary_path`` against ``manifest_path`` with mtime/size caching.

    Returns ``(True, "ops_native_verified")`` on digest match, or
    ``(False, <explicit_reason>)`` on any missing/unreadable/mismatch failure.
    """
    try:
        resolved_bin = binary_path.resolve()
        bin_stat = resolved_bin.stat()
    except OSError:
        return False, "native_binary_not_found"

    try:
        resolved_manifest = manifest_path.resolve()
        man_stat = resolved_manifest.stat()
    except OSError:
        return False, "sha256_manifest_missing"

    cache_key = (
        str(resolved_bin),
        bin_stat.st_mtime_ns,
        bin_stat.st_size,
        str(resolved_manifest),
        man_stat.st_mtime_ns,
    )
    with _SHA256_CACHE_LOCK:
        cached = _SHA256_VERIFY_CACHE.get(cache_key)
    if cached is not None:
        return cached

    entries = _parse_sha256_manifest(resolved_manifest)
    if entries is None:
        result = (False, "sha256_manifest_unreadable")
    else:
        target_name = resolved_bin.name
        expected = entries.get(target_name)
        if expected is None and os.name == "nt":
            expected = entries.get(target_name.lower())
        if expected is None:
            result = (False, "sha256_manifest_entry_missing")
        else:
            try:
                actual = _compute_file_sha256(resolved_bin)
            except OSError:
                result = (False, "sha256_binary_unreadable")
            else:
                if actual == expected:
                    result = (True, "ops_native_verified")
                else:
                    result = (False, "sha256_mismatch")

    with _SHA256_CACHE_LOCK:
        _SHA256_VERIFY_CACHE[cache_key] = result
    return result


def resolve_verified_ops_native_binary(
    repo_root: str | Path | None = None,
) -> tuple[Path | None, str]:
    """Locate and SHA-256 verify ``<repo_root>/.ops/native/fractalpus-native(.exe)``."""
    root = Path(repo_root).resolve() if repo_root is not None else _default_repo_root()
    ops_native_dir = root / ".ops" / "native"

    candidate: Path | None = None
    for filename in _ops_native_binary_names():
        probe = ops_native_dir / filename
        if probe.is_file():
            candidate = probe
            break

    if candidate is None:
        return None, "native_binary_not_found"

    manifest: Path | None = None
    for manifest_name in _OPS_NATIVE_MANIFEST_NAMES:
        probe = ops_native_dir / manifest_name
        if probe.is_file():
            manifest = probe
            break

    if manifest is None:
        return None, "sha256_manifest_missing"

    ok, reason = verify_ops_native_binary(candidate, manifest)
    if ok:
        return candidate.resolve(), reason
    return None, reason


def resolve_native_bus_binary(
    repo_root: str | Path | None = None,
) -> tuple[Path | None, str]:
    """Locate the native ``fractalpus-native`` / ``bus_comms`` S0 binary.

    Resolution order:
    1. ``FRACTALPUS_NATIVE_BUS_BIN`` env override (returned even if missing so
       callers fail closed to ``python_fallback`` deterministically).
    2. ``<repo_root>/.ops/native/fractalpus-native(.exe)`` when SHA-256 verified
       against ``SHA256SUMS.txt`` (or ``fractalpus-native-SHA256SUMS.txt``).
    3. ``PATH`` lookup for ``fractalpus-native`` or ``fractalpus-bus-comms``.
    4. Standard local install path ``~/.local/bin/fractalpus-native(.exe)``.
    """
    env_override = os.environ.get(ENV_NATIVE_BIN, "").strip()
    if env_override:
        return Path(env_override), "env"

    ops_path, ops_reason = resolve_verified_ops_native_binary(repo_root=repo_root)
    if ops_path is not None:
        return ops_path, "ops_native_verified"

    for name in _NATIVE_BIN_CANDIDATES:
        found = shutil.which(name)
        if found:
            return Path(found), "path"

    local_bin = Path.home() / ".local" / "bin"
    for filename in ("fractalpus-native.exe", "fractalpus-native"):
        candidate = local_bin / filename
        if candidate.is_file():
            return candidate, "local_bin"

    if ops_reason in _OPS_NATIVE_FAILURE_REASONS:
        return None, ops_reason
    return None, "missing"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_status_schema(obj: Any) -> str | None:
    if not isinstance(obj, dict):
        return f"expected object, got {type(obj).__name__}"
    if obj.get("schema_version") != "status_view.v1":
        return f"unexpected schema_version: {obj.get('schema_version')!r}"
    if not isinstance(obj.get("command"), str):
        return "missing or non-str 'command'"
    if not isinstance(obj.get("mission"), dict):
        return "missing or non-dict 'mission'"
    progress = obj.get("progress")
    if not isinstance(progress, dict):
        return "missing or non-dict 'progress'"
    for key in ("total", "done", "working", "stuck"):
        if not _is_int(progress.get(key)):
            return f"missing or non-int 'progress.{key}'"
    for key in ("lanes", "blockers", "recent_events"):
        if not isinstance(obj.get(key), list):
            return f"missing or non-list '{key}'"
    if not _is_int(obj.get("exit_code")):
        return "missing or non-int 'exit_code'"
    return None


def _validate_directory_load_schema(obj: Any) -> str | None:
    if not isinstance(obj, dict):
        return f"expected object, got {type(obj).__name__}"
    if not isinstance(obj.get("schema_version"), str):
        return "missing or non-str 'schema_version'"
    if not isinstance(obj.get("entries"), dict):
        return "missing or non-dict 'entries'"
    if not isinstance(obj.get("topics"), dict):
        return "missing or non-dict 'topics'"
    return None


def _validate_directory_resolve_schema(obj: Any) -> str | None:
    if not isinstance(obj, list):
        return f"expected list, got {type(obj).__name__}"
    required_str_keys = ("conversation_id", "logical_key", "role", "slot", "source")
    for idx, item in enumerate(obj):
        if not isinstance(item, dict):
            return f"item[{idx}] expected object, got {type(item).__name__}"
        for key in required_str_keys:
            if not isinstance(item.get(key), str):
                return f"item[{idx}] missing or non-str '{key}'"
    return None


def _validate_rebind_schema(obj: Any) -> str | None:
    if not isinstance(obj, dict):
        return f"expected object, got {type(obj).__name__}"
    if not isinstance(obj.get("ok"), bool):
        return "missing or non-bool 'ok'"
    for key in ("role_key", "old_cid", "new_cid"):
        if not isinstance(obj.get(key), str):
            return f"missing or non-str '{key}'"
    for key in ("updated_cards", "updated_directory_children", "notified", "spooled"):
        if not _is_int(obj.get(key)):
            return f"missing or non-int '{key}'"
    if not isinstance(obj.get("errors"), list):
        return "missing or non-list 'errors'"
    return None


def _validate_send_schema(obj: Any) -> str | None:
    if not isinstance(obj, dict):
        return f"expected object, got {type(obj).__name__}"
    for key in ("ok", "sent"):
        if not isinstance(obj.get(key), bool):
            return f"missing or non-bool '{key}'"
    if not isinstance(obj.get("transport"), str):
        return "missing or non-str 'transport'"
    for key in ("pushed_count", "spooled_count", "failed_count"):
        if not _is_int(obj.get(key)):
            return f"missing or non-int '{key}'"
    for key in ("delivered", "spooled", "failed", "errors"):
        if not isinstance(obj.get(key), list):
            return f"missing or non-list '{key}'"
    return None


def _run_native_or_fallback(
    *,
    op: str,
    native_args: list[str],
    validator: Callable[[Any], str | None],
    fallback_fn: Callable[[], Any],
    timeout_s: float = DEFAULT_TIMEOUT_S,
    stdin_text: str | None = None,
    repo_root: str | Path | None = None,
) -> NativeDispatchResult:
    """Execute a native ``bus`` subcommand with fail-closed fallback provenance."""
    t0 = time.perf_counter()

    def _fallback(
        reason: str,
        *,
        binary_path: str | None = None,
        returncode: int | None = None,
    ) -> NativeDispatchResult:
        data = fallback_fn()
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        ok = bool(data.get("ok", True)) if isinstance(data, dict) else True
        return NativeDispatchResult(
            op=op,
            ok=ok,
            data=data,
            backend=BACKEND_PYTHON_FALLBACK,
            fallback_reason=reason,
            binary_path=binary_path,
            elapsed_ms=elapsed_ms,
            returncode=returncode,
        )

    if _is_native_disabled():
        return _fallback(f"disabled_by_env:{ENV_DISABLE_NATIVE}")

    if repo_root is None:
        bin_path, source = resolve_native_bus_binary()
    else:
        bin_path, source = resolve_native_bus_binary(repo_root=repo_root)
    if bin_path is None:
        if source in _OPS_NATIVE_FAILURE_REASONS:
            return _fallback(source)
        return _fallback("binary_not_found:unresolved")
    if not bin_path.is_file():
        return _fallback(f"binary_not_found:{bin_path}", binary_path=str(bin_path))

    try:
        raw_timeout = float(timeout_s)
        eff_timeout = max(0.1, raw_timeout) if math.isfinite(raw_timeout) else DEFAULT_TIMEOUT_S
    except (TypeError, ValueError):
        eff_timeout = DEFAULT_TIMEOUT_S

    cmd = [str(bin_path), *native_args]
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=eff_timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return _fallback(f"timeout:{eff_timeout}s", binary_path=str(bin_path))
    except OSError as exc:
        return _fallback(f"spawn_error:{exc}", binary_path=str(bin_path))

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        summary = detail[0][:160] if detail else "no_output"
        return _fallback(
            f"nonzero_exit:{proc.returncode}:{summary}",
            binary_path=str(bin_path),
            returncode=proc.returncode,
        )

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return _fallback(
            "invalid_json:empty_stdout",
            binary_path=str(bin_path),
            returncode=proc.returncode,
        )

    try:
        parsed = json.loads(raw_out)
    except ValueError as exc:
        return _fallback(
            f"invalid_json:{exc}",
            binary_path=str(bin_path),
            returncode=proc.returncode,
        )

    mismatch = validator(parsed)
    if mismatch is not None:
        return _fallback(
            f"schema_mismatch:{mismatch}",
            binary_path=str(bin_path),
            returncode=proc.returncode,
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    ok = bool(parsed.get("ok", True)) if isinstance(parsed, dict) else True
    return NativeDispatchResult(
        op=op,
        ok=ok,
        data=parsed,
        backend=BACKEND_NATIVE,
        fallback_reason=None,
        binary_path=str(bin_path),
        elapsed_ms=elapsed_ms,
        returncode=proc.returncode,
    )


def _try_s0_ipc_dispatch(
    *,
    op: str,
    repo_root: str | Path = ".",
    ops_dir: str | Path | None = None,
    call_fn: Callable[[], Any],
) -> NativeDispatchResult | None:
    """Attempt a warm persistent S0 IPC daemon call when its state file exists.

    Fails closed (returns ``None``) so callers fall through to the subprocess
    or pure-Python fallback path whenever the daemon is absent or errors.
    """
    if _is_native_disabled():
        return None
    from fractalpus.bus.s0_ipc_client import DEFAULT_STATE_FILENAME

    eff_ops = (
        Path(ops_dir)
        if (ops_dir is not None and str(ops_dir).strip())
        else (Path(repo_root) / ".ops")
    )
    if not (eff_ops / DEFAULT_STATE_FILENAME).is_file():
        return None
    try:
        res = call_fn()
    except (OSError, ValueError, TypeError, RuntimeError):
        return None
    if getattr(res, "transport", None) == "ipc":
        return NativeDispatchResult(
            op=op,
            ok=bool(res.ok),
            data=res.data,
            backend=BACKEND_S0_IPC,
            fallback_reason=None,
            binary_path=res.endpoint,
            elapsed_ms=res.elapsed_ms,
            returncode=0,
        )
    return None


def dispatch_status(
    *,
    repo_root: str | Path = ".",
    ops_dir: str | Path | None = None,
    shifts_dir: str | Path | None = None,
    include_telemetry: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> NativeDispatchResult:
    """Dispatch read-only ``bus status --json`` with ``status_view.v1`` parity."""
    from fractalpus.bus.s0_ipc_client import ipc_status

    ipc_res = _try_s0_ipc_dispatch(
        op="status",
        repo_root=repo_root,
        ops_dir=ops_dir,
        call_fn=lambda: ipc_status(
            repo_root=repo_root,
            ops_dir=ops_dir,
            shifts_dir=shifts_dir,
            include_telemetry=include_telemetry,
            timeout_s=timeout_s,
        ),
    )
    if ipc_res is not None:
        return ipc_res

    repo_str = str(repo_root)
    args = ["bus", "status", "--repo", repo_str, "--json"]
    if ops_dir is not None and str(ops_dir).strip():
        args.extend(["--ops-dir", str(ops_dir)])
    if shifts_dir is not None and str(shifts_dir).strip():
        args.extend(["--shifts-dir", str(shifts_dir)])
    if not include_telemetry:
        args.append("--no-telemetry")

    def _py_fallback() -> dict[str, Any]:
        from fractalpus.status_reader import read_status

        return read_status(
            repo_root=repo_root,
            ops_dir=ops_dir,
            shifts_dir=shifts_dir,
            include_telemetry=include_telemetry,
        )

    return _run_native_or_fallback(
        op="status",
        native_args=args,
        validator=_validate_status_schema,
        fallback_fn=_py_fallback,
        timeout_s=timeout_s,
        repo_root=repo_root,
    )


def dispatch_directory(
    *,
    action: str = "load",
    address: str = "",
    sender_cid: str = "",
    ops_dir: str | Path | None = None,
    shifts_dirs: list[str | Path] | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> NativeDispatchResult:
    """Dispatch ``bus directory <load|resolve>`` with schema parity."""
    act = str(action or "load").strip().lower()
    if act not in ("load", "resolve"):
        raise ValueError(f"Unsupported directory dispatch action: {action!r}")

    if act == "resolve" and not str(address or "").strip():
        raise ValueError("dispatch_directory(action='resolve') requires non-empty address")

    from fractalpus.bus.s0_ipc_client import ipc_directory

    extra_shift = Path(shifts_dirs[0]) if (shifts_dirs and str(shifts_dirs[0]).strip()) else None
    ipc_res = _try_s0_ipc_dispatch(
        op=f"directory:{act}",
        ops_dir=ops_dir,
        call_fn=lambda: ipc_directory(
            action=act,
            address=str(address),
            sender_cid=str(sender_cid or ""),
            ops_dir=ops_dir,
            shifts_dir=extra_shift,
            timeout_s=timeout_s,
        ),
    )
    if ipc_res is not None:
        return ipc_res

    args = ["bus", "directory", act]
    if ops_dir is not None and str(ops_dir).strip():
        args.extend(["--ops-dir", str(ops_dir)])
    for sdir in shifts_dirs or ():
        if str(sdir).strip():
            args.extend(["--shifts-dir", str(sdir)])

    if act == "resolve":
        if not str(address or "").strip():
            raise ValueError("dispatch_directory(action='resolve') requires non-empty address")
        args.extend(["--address", str(address)])
        if str(sender_cid or "").strip():
            args.extend(["--sender-cid", str(sender_cid)])
        validator = _validate_directory_resolve_schema

        def _py_fallback() -> list[dict[str, Any]]:
            from fractalpus.comms.directory import resolve_address

            extra = [Path(s) for s in (shifts_dirs or ()) if str(s).strip()] or None
            return resolve_address(
                str(address),
                sender_cid=str(sender_cid or ""),
                ops_dir=ops_dir,
                shifts_dirs=extra,
            )
    else:
        validator = _validate_directory_load_schema

        def _py_fallback() -> dict[str, Any]:
            from fractalpus.comms.directory import load_directory

            return load_directory(ops_dir=ops_dir)

    return _run_native_or_fallback(
        op=f"directory:{act}",
        native_args=args,
        validator=validator,
        fallback_fn=_py_fallback,
        timeout_s=timeout_s,
    )


def _python_rebind_fallback(
    *,
    role_key: str,
    new_cid: str,
    old_cid: str,
    ops_dir: str | Path | None,
    shifts_dir: str | Path | None,
) -> dict[str, Any]:
    from fractalpus.comms.directory import load_directory, rebind_logical_role

    errors: list[str] = []
    resolved_old = str(old_cid or "").strip()
    if not resolved_old:
        snapshot = load_directory(ops_dir=ops_dir)
        entry = (snapshot.get("entries") or {}).get(role_key)
        if isinstance(entry, dict):
            resolved_old = str(entry.get("conversation_id") or "").strip()

    rebind_logical_role(
        role_key=role_key,
        new_cid=new_cid,
        old_cid=resolved_old or None,
        ops_dir=ops_dir,
    )

    updated_cards = 0
    candidate_dirs: list[Path] = []
    if shifts_dir is not None and str(shifts_dir).strip():
        candidate_dirs.append(Path(shifts_dir))
    elif ops_dir is not None and str(ops_dir).strip():
        candidate_dirs.append(Path(ops_dir) / "shifts")

    seen: set[Path] = set()
    for sdir in candidate_dirs:
        if not sdir.is_dir():
            continue
        for card_path in sorted(sdir.glob("*.json")):
            rp = card_path.resolve()
            if rp in seen:
                continue
            seen.add(rp)
            try:
                card = json.loads(card_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                errors.append(f"card read failed ({card_path.name}): {exc}")
                continue
            if not isinstance(card, dict):
                continue
            p1 = str(card.get("parent_cid") or "").strip()
            p2 = str(card.get("parent_conversation_id") or "").strip()
            if resolved_old and (p1 == resolved_old or p2 == resolved_old):
                card["parent_cid"] = new_cid
                card["parent_conversation_id"] = new_cid
                try:
                    tmp = card_path.with_suffix(card_path.suffix + ".tmp")
                    tmp.write_text(json.dumps(card, indent=2) + "\n", encoding="utf-8")
                    os.replace(tmp, card_path)
                    updated_cards += 1
                except OSError as exc:
                    errors.append(f"card update failed ({card_path.name}): {exc}")

    return {
        "ok": len(errors) == 0,
        "role_key": role_key,
        "old_cid": resolved_old,
        "new_cid": new_cid,
        "updated_cards": updated_cards,
        "updated_directory_children": 0,
        "notified": 0,
        "spooled": 0,
        "errors": errors,
    }


def dispatch_rebind(
    *,
    role_key: str,
    new_cid: str,
    old_cid: str = "",
    ops_dir: str | Path | None = None,
    shifts_dir: str | Path | None = None,
    notify: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> NativeDispatchResult:
    """Dispatch ``bus rebind`` with truthful fallback to Python directory/card rebind."""
    if not str(role_key or "").strip():
        raise ValueError("dispatch_rebind() requires non-empty role_key")
    if not str(new_cid or "").strip():
        raise ValueError("dispatch_rebind() requires non-empty new_cid")

    from fractalpus.bus.s0_ipc_client import ipc_rebind

    ipc_res = _try_s0_ipc_dispatch(
        op="rebind",
        ops_dir=ops_dir,
        call_fn=lambda: ipc_rebind(
            role_key=str(role_key),
            new_cid=str(new_cid),
            old_cid=str(old_cid or ""),
            ops_dir=ops_dir,
            shifts_dir=shifts_dir,
            timeout_s=timeout_s,
        ),
    )
    if ipc_res is not None:
        return ipc_res

    args = ["bus", "rebind", "--role-key", str(role_key), "--new-cid", str(new_cid)]
    if str(old_cid or "").strip():
        args.extend(["--old-cid", str(old_cid)])
    if ops_dir is not None and str(ops_dir).strip():
        args.extend(["--ops-dir", str(ops_dir)])
    if shifts_dir is not None and str(shifts_dir).strip():
        args.extend(["--shifts-dir", str(shifts_dir)])
    if notify:
        args.append("--notify")

    def _py_fallback() -> dict[str, Any]:
        return _python_rebind_fallback(
            role_key=str(role_key),
            new_cid=str(new_cid),
            old_cid=str(old_cid or ""),
            ops_dir=ops_dir,
            shifts_dir=shifts_dir,
        )

    return _run_native_or_fallback(
        op="rebind",
        native_args=args,
        validator=_validate_rebind_schema,
        fallback_fn=_py_fallback,
        timeout_s=timeout_s,
    )


def _python_send_fallback(
    *,
    to: str,
    message: str,
    sender_cid: str,
    kind: str,
    ops_dir: str | Path | None,
    shifts_dirs: list[str | Path] | None,
) -> dict[str, Any]:
    from fractalpus.comms.router import send_comms_message

    extra = [Path(s) for s in (shifts_dirs or ()) if str(s).strip()] or None
    receipt = send_comms_message(
        to=to,
        kind=kind,
        message=message,
        sender_cid=sender_cid,
        ops_dir=ops_dir,
        shifts_dirs=extra,
    )
    deliveries = receipt.get("deliveries") if isinstance(receipt.get("deliveries"), list) else []
    delivered = [
        str(d.get("conversation_id") or d.get("recipient_key") or "")
        for d in deliveries
        if isinstance(d, dict) and (d.get("state") == "pushed_live" or d.get("pushed") is True)
    ]
    spooled = [
        str(d.get("conversation_id") or d.get("recipient_key") or "")
        for d in deliveries
        if isinstance(d, dict) and (d.get("state") == "spooled_inbox" or d.get("spooled") is True)
    ]
    failed = [
        str(d.get("conversation_id") or d.get("recipient_key") or "")
        for d in deliveries
        if isinstance(d, dict)
        and d.get("state") not in ("pushed_live", "spooled_inbox", "duplicate_suppressed")
        and d.get("pushed") is not True
        and d.get("spooled") is not True
    ]
    errors = [
        str(d.get("error") or d.get("reason") or "").strip()
        for d in deliveries
        if isinstance(d, dict)
        and d.get("state") not in ("pushed_live", "spooled_inbox", "duplicate_suppressed")
        and d.get("pushed") is not True
        and d.get("spooled") is not True
        and str(d.get("error") or d.get("reason") or "").strip()
    ]
    pushed_count = int(receipt.get("pushed_count") or len(delivered))
    spooled_count = int(receipt.get("spooled_count") or len(spooled))
    failed_count = len(failed)
    delivery_state = str(receipt.get("delivery_state") or "")
    sent = pushed_count > 0 or spooled_count > 0 or delivery_state in ("coalesced", "queued")
    if pushed_count > 0 and spooled_count == 0 and failed_count == 0:
        transport = "live_rpc"
    elif pushed_count > 0 and spooled_count > 0:
        transport = "mixed"
    elif spooled_count > 0 and failed_count == 0:
        transport = "inbox_spool"
    elif delivery_state in ("coalesced", "queued"):
        transport = delivery_state
    else:
        transport = "failed"
    return {
        "ok": bool(receipt.get("ok", False)) and failed_count == 0,
        "sent": sent,
        "transport": transport,
        "pushed_count": pushed_count,
        "spooled_count": spooled_count,
        "failed_count": failed_count,
        "delivered": delivered,
        "spooled": spooled,
        "failed": failed,
        "errors": errors,
    }


def dispatch_send(
    *,
    to: str,
    message: str,
    sender_cid: str = "",
    kind: str = "PROGRESS",
    ops_dir: str | Path | None = None,
    shifts_dirs: list[str | Path] | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> NativeDispatchResult:
    """Dispatch ``bus send`` with truthful fallback to ``fractalpus.comms.router``."""
    from fractalpus.bus.s0_ipc_client import ipc_send

    ipc_res = _try_s0_ipc_dispatch(
        op="send",
        ops_dir=ops_dir,
        call_fn=lambda: ipc_send(
            to_cid=str(to),
            body={"message": str(message)},
            from_cid=str(sender_cid or "native_dispatch"),
            kind=str(kind),
            ops_dir=ops_dir,
            timeout_s=timeout_s,
        ),
    )
    if ipc_res is not None:
        return ipc_res

    args = [
        "bus",
        "send",
        "--to",
        str(to),
        "--message",
        str(message),
        "--kind",
        str(kind),
    ]
    if str(sender_cid or "").strip():
        args.extend(["--from", str(sender_cid)])
    if ops_dir is not None and str(ops_dir).strip():
        args.extend(["--ops-dir", str(ops_dir)])
    for sdir in shifts_dirs or ():
        if str(sdir).strip():
            args.extend(["--shifts-dir", str(sdir)])

    def _py_fallback() -> dict[str, Any]:
        return _python_send_fallback(
            to=str(to),
            message=str(message),
            sender_cid=str(sender_cid or ""),
            kind=str(kind),
            ops_dir=ops_dir,
            shifts_dirs=shifts_dirs,
        )

    return _run_native_or_fallback(
        op="send",
        native_args=args,
        validator=_validate_send_schema,
        fallback_fn=_py_fallback,
        timeout_s=timeout_s,
    )
