"""Hook envelope fallback, bus watch pruning, inbox commit, ledger batching, and self-test.

Pure Python 3.10+ stdlib only. Zero top-level ``fractalpus.*`` imports.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import types
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_HOOKS_DIR = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _HOOKS_DIR.parent / "scripts"

def _make_stdlib_hook_envelope() -> Any:
    """Pure-stdlib fallback matching the frozen `hooks/_hook_envelope.py` contract."""

    def read_stdin_json() -> dict[str, Any]:
        try:
            stdin_buf = getattr(sys.stdin, "buffer", None)
            if stdin_buf is not None:
                raw = stdin_buf.read().decode("utf-8-sig", errors="replace")
            else:
                raw = sys.stdin.read().lstrip("\ufeff")
            if not raw.strip():
                return {}
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def read_json_file(path: Path | str, default: Any = None) -> Any:
        try:
            p = Path(path)
            if not p.is_file():
                return default
            return json.loads(p.read_text(encoding="utf-8-sig", errors="replace"))
        except Exception:  # noqa: BLE001
            return default

    def safe_cid(cid: str) -> str:
        raw = str(cid or "").strip()
        if not raw:
            return ""
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw)
        cleaned = re.sub(r"\.{2,}", "_", cleaned).strip("._-")
        if not cleaned or cleaned in (".", ".."):
            return "cid_" + hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]
        return cleaned[:128]

    def parse_hook_event(payload: Any, default_event: str = "SessionStart") -> dict[str, Any]:
        data = payload if isinstance(payload, dict) else {}
        raw_event = str(data.get("hook_event_name") or data.get("event_type") or data.get("event") or default_event).strip()
        raw_cid = str(
            data.get("conversationId")
            or data.get("conversation_id")
            or data.get("session_id")
            or data.get("sessionId")
            or ""
        ).strip()
        raw_cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else None
        raw_ws = data.get("workspacePaths") if isinstance(data.get("workspacePaths"), list) else None
        raw_artifact = data.get("artifactDirectoryPath") or data.get("artifact_dir")
        harness = str(data.get("harness") or "").strip().lower()
        if not harness:
            if "hook_event_name" in data or "session_id" in data:
                harness = "claude"
            else:
                harness = "antigravity"
        return {
            "harness": harness,
            "event_type": raw_event or default_event,
            "conversation_id": raw_cid,
            "safe_conversation_id": safe_cid(raw_cid),
            "cwd": raw_cwd,
            "workspace_paths": raw_ws,
            "artifact_dir": raw_artifact,
        }

    def format_hook_response(
        *args: Any,
        harness: str = "antigravity",
        event_type: str = "SessionStart",
        system_message: str = "",
        **kwargs: Any,
    ) -> dict[str, Any]:
        if args and not system_message and isinstance(args[0], str):
            system_message = args[0]
        if not system_message:
            return {}
        h = str(harness or "antigravity").strip().lower()
        if h in ("claude", "claude-code", "codex"):
            return {
                "hookSpecificOutput": {
                    "hookEventName": str(event_type or "SessionStart"),
                    "additionalContext": system_message,
                }
            }
        return {"injectSteps": [{"systemMessage": {"systemMessage": system_message}}]}

    def emit_response(response: dict[str, Any], *, flush: bool = True) -> None:
        sys.stdout.write(json.dumps(response if isinstance(response, dict) else {}))
        if flush:
            sys.stdout.flush()

    def atomic_write_json(path: Path | str, data: Any) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(data, fh, indent=2)
                fh.write("\n")
                fh.flush()
            os.replace(tmp_path, str(target))
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    @contextlib.contextmanager
    def file_lock(lock_path: Path | str, timeout_s: float = 0.5) -> Any:
        lp = Path(lock_path)
        lp.parent.mkdir(parents=True, exist_ok=True)
        lock_fd: int | None = None
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            try:
                lock_fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except FileExistsError:
                try:
                    if time.time() - lp.stat().st_mtime > 10.0:
                        lp.unlink()
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
            except OSError:
                break
        try:
            yield lock_fd is not None
        finally:
            if lock_fd is not None:
                try:
                    os.close(lock_fd)
                except OSError:
                    pass
                try:
                    lp.unlink()
                except OSError:
                    pass

    return types.SimpleNamespace(
        read_stdin_json=read_stdin_json,
        read_json_file=read_json_file,
        safe_cid=safe_cid,
        parse_hook_event=parse_hook_event,
        format_hook_response=format_hook_response,
        emit_response=emit_response,
        atomic_write_json=atomic_write_json,
        file_lock=file_lock,
    )


def _load_hook_envelope() -> Any:
    """Load sibling `hooks/_hook_envelope.py` when present, else use stdlib fallback."""
    cached = sys.modules.get("_hook_envelope")
    if cached is not None:
        return cached
    env_path = _HOOKS_DIR / "_hook_envelope.py"
    if env_path.is_file():
        try:
            spec = importlib.util.spec_from_file_location("_hook_envelope", env_path)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules["_hook_envelope"] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop("_hook_envelope", None)
                    raise
                return mod
        except Exception:  # noqa: BLE001
            pass
    try:
        from . import _hook_envelope as _rel_env  # type: ignore[import-not-found]

        return _rel_env
    except Exception:  # noqa: BLE001
        return _make_stdlib_hook_envelope()


_hook_envelope = _load_hook_envelope()


def _event_field(event: Any, name: str, default: Any = None) -> Any:
    val = event.get(name, default) if isinstance(event, dict) else getattr(event, name, default)
    if hasattr(val, "value"):
        return val.value
    return val


def _load_script_module(module_name: str) -> Any:
    """Load a module from `_SCRIPTS_DIR` without mutating `sys.path`."""
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    module_path = _SCRIPTS_DIR / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {module_name} from {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


config_loader = _load_script_module("config_loader")

_DEGRADED_ORGAN_RECORDER_LOADED = False
_DEGRADED_ORGAN_RECORDER_FN: Any = None


def _record_degraded_organ(
    organ: str,
    exc: BaseException,
    *,
    context: str = "",
    ops_dir: Path | None = None,
) -> None:
    """Record a degraded optional organ (sk_13) without writing non-JSON to stdout."""
    global _DEGRADED_ORGAN_RECORDER_LOADED, _DEGRADED_ORGAN_RECORDER_FN
    if not _DEGRADED_ORGAN_RECORDER_LOADED:
        _DEGRADED_ORGAN_RECORDER_LOADED = True
        try:
            deps_mod = sys.modules.get("fractalpus.bus_cells._deps")
            if deps_mod is None:
                import importlib

                deps_mod = importlib.import_module("fractalpus.bus_cells._deps")
            fn = getattr(deps_mod, "record_degraded_organ", None)
            if callable(fn):
                _DEGRADED_ORGAN_RECORDER_FN = fn
        except Exception:  # noqa: BLE001
            _DEGRADED_ORGAN_RECORDER_FN = None

    if callable(_DEGRADED_ORGAN_RECORDER_FN):
        try:
            _DEGRADED_ORGAN_RECORDER_FN(organ, exc, context=context, ops_dir=ops_dir)
            return
        except Exception:  # noqa: BLE001
            pass

    if os.environ.get("FRACTALPUS_QUIET_DEGRADED_ORGANS") == "1":
        return

    ctx_label = context or "session_start"
    err_type = type(exc).__name__
    err_msg = str(exc)
    try:
        sys.stderr.write(f"[degraded-organ] {organ} ({ctx_label}): {err_type}: {err_msg}\n")
    except Exception:  # noqa: BLE001
        pass

    if ops_dir is not None:
        try:
            ops_path = Path(ops_dir)
            if ops_path.is_dir():
                entry = {
                    "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "organ": str(organ),
                    "context": ctx_label,
                    "error_type": err_type,
                    "error": err_msg[:300],
                }
                with (ops_path / "degraded_organs.jsonl").open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
        except Exception:  # noqa: BLE001
            pass


try:
    org_vitals = _load_script_module("org_vitals")
except Exception as _exc:  # noqa: BLE001
    _record_degraded_organ("org_vitals", _exc, context="module_load")
    org_vitals = None  # type: ignore[assignment]

def _commit_pending_inbox_writes(pending_writes: list[tuple[Path, dict[str, Any]]]) -> None:
    """Atomically persist deferred durable bus inbox status updates."""
    for msg_path, msg_data in pending_writes:
        try:
            _hook_envelope.atomic_write_json(msg_path, msg_data)
        except Exception:  # noqa: BLE001
            pass


_ACTIVE_WATCH_STATUSES = ("active", "pending", "armed", "")
_LEGACY_WATCH_TTL_S = 1800.0


def _is_pid_alive(pid: Any) -> bool:
    """Cross-platform pure-stdlib check for whether a numeric PID is alive."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            try:
                exit_code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                return bool(ok and exit_code.value == STILL_ACTIVE)
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, OverflowError, ValueError):
            return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _parse_watch_iso_utc_ts(raw: Any) -> float | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def _is_watch_entry_live(
    w: dict[str, Any],
    *,
    now_ts: float | None = None,
    legacy_ttl_s: float = _LEGACY_WATCH_TTL_S,
) -> bool:
    w_status = str(w.get("status") if w.get("status") is not None else "active").strip().lower()
    if w_status not in _ACTIVE_WATCH_STATUSES:
        return False
    if "pid" in w:
        return _is_pid_alive(w.get("pid"))
    ref_now = time.time() if now_ts is None else float(now_ts)
    ts = _parse_watch_iso_utc_ts(w.get("updated_utc") or w.get("created_utc"))
    if ts is not None and (ref_now - ts) > legacy_ttl_s:
        return False
    return True


def _should_prune_watch_entry(
    w: Any,
    *,
    now_ts: float,
    legacy_ttl_s: float = _LEGACY_WATCH_TTL_S,
) -> bool:
    if not isinstance(w, dict):
        return False
    w_status = str(w.get("status") if w.get("status") is not None else "active").strip().lower()
    if w_status not in _ACTIVE_WATCH_STATUSES:
        return False
    return not _is_watch_entry_live(w, now_ts=now_ts, legacy_ttl_s=legacy_ttl_s)


def _prune_stale_bus_watches_obj(
    raw_watches: Any,
    *,
    now_ts: float | None = None,
    legacy_ttl_s: float = _LEGACY_WATCH_TTL_S,
) -> tuple[Any, bool]:
    ref_now = time.time() if now_ts is None else float(now_ts)
    if isinstance(raw_watches, list):
        filtered = [w for w in raw_watches if not _should_prune_watch_entry(w, now_ts=ref_now, legacy_ttl_s=legacy_ttl_s)]
        return filtered, len(filtered) != len(raw_watches)
    if isinstance(raw_watches, dict):
        if "watches" in raw_watches:
            inner = raw_watches.get("watches")
            if isinstance(inner, dict):
                filtered_d = {
                    k: v
                    for k, v in inner.items()
                    if not _should_prune_watch_entry(v, now_ts=ref_now, legacy_ttl_s=legacy_ttl_s)
                }
                if len(filtered_d) != len(inner):
                    updated = dict(raw_watches)
                    updated["watches"] = filtered_d
                    return updated, True
            elif isinstance(inner, list):
                filtered_l = [
                    w for w in inner if not _should_prune_watch_entry(w, now_ts=ref_now, legacy_ttl_s=legacy_ttl_s)
                ]
                if len(filtered_l) != len(inner):
                    updated = dict(raw_watches)
                    updated["watches"] = filtered_l
                    return updated, True
        else:
            filtered_d = {
                k: v
                for k, v in raw_watches.items()
                if not _should_prune_watch_entry(v, now_ts=ref_now, legacy_ttl_s=legacy_ttl_s)
            }
            if len(filtered_d) != len(raw_watches):
                return filtered_d, True
    return raw_watches, False


def _extract_watch_entries(raw_watches: Any) -> list[dict[str, Any]]:
    """Safely extract dict watch entries from `{"watches": [...]}`, `{"watches": {...}}`, `{id: {...}}`, or `[...]`."""
    candidates: list[Any] = []
    if isinstance(raw_watches, list):
        candidates = raw_watches
    elif isinstance(raw_watches, dict):
        inner = raw_watches.get("watches")
        if isinstance(inner, list):
            candidates = inner
        elif isinstance(inner, dict):
            candidates = list(inner.values())
        elif "watches" not in raw_watches:
            candidates = list(raw_watches.values())
    return [w for w in candidates if isinstance(w, dict)]


_CONSENT_AND_MEMORY_MOD: Any = None


def _resolve_shifts_dir_for_session(ws_root: Path, cfg: dict[str, Any] | None = None) -> Path | None:
    """Resolve shifts_dir from config, env, or _hook_envelope (pure stdlib, fail-open)."""
    try:
        if cfg is None:
            cfg = config_loader.load_config(ws_root)
        if isinstance(cfg, dict):
            paths_cfg = cfg.get("paths")
            if isinstance(paths_cfg, dict):
                raw_sd = str(paths_cfg.get("shifts_dir") or "").strip()
                if raw_sd:
                    sd_path = Path(raw_sd)
                    return sd_path if sd_path.is_absolute() else (ws_root / sd_path)
    except Exception:  # noqa: BLE001
        pass
    env_sd = os.environ.get("FRACTALPUS_SHIFTS_DIR", "").strip()
    if env_sd:
        return Path(env_sd)
    env_resolver = getattr(_hook_envelope, "resolve_shifts_dir", None)
    if callable(env_resolver):
        try:
            resolved = env_resolver(ws_root)
            if resolved is not None and Path(resolved).is_dir():
                return Path(resolved)
        except Exception:  # noqa: BLE001
            pass
    default_sd = ws_root / ".ops" / "shifts"
    return default_sd if default_sd.is_dir() else None


def _make_session_ledger_records(
    capability_id: str,
    *,
    effective: bool,
    execution_id: str,
    now_iso: str,
    kind: str = "organ",
    detail: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build canonical invoked (+ effective iff honest positive output) ledger records."""
    safe_cap = str(capability_id).strip()
    inv_id = hashlib.sha256(f"{execution_id}:{safe_cap}:inv:{now_iso}".encode("utf-8")).hexdigest()[:24]
    base: dict[str, Any] = {
        "schema_version": "1.0",
        "timestamp_utc": now_iso,
        "execution_id": execution_id,
        "capability_id": safe_cap,
        "organ": safe_cap,
        "organ_id": safe_cap,
        "kind": kind,
        "provenance": "live_execution",
        "detail": dict(detail) if isinstance(detail, dict) else {},
    }
    rows = [{**base, "event_id": inv_id, "parent_event_id": None, "stage": "invoked", "state": "invoked"}]
    if effective:
        eff_id = hashlib.sha256(f"{execution_id}:{safe_cap}:eff:{now_iso}".encode("utf-8")).hexdigest()[:24]
        rows.append(
            {**base, "event_id": eff_id, "parent_event_id": inv_id, "stage": "effective", "state": "effective"}
        )
    return rows


def _append_session_ledger_batch(ops_dir: Path, records: list[dict[str, Any]]) -> bool:
    """Single batched <2ms fail-closed locked append to `.ops/capability_ledger.jsonl` (pure stdlib)."""
    if not records or not ops_dir.is_dir():
        return False
    ledger_path = ops_dir / "capability_ledger.jsonl"
    lock_path = ops_dir / ".capability_ledger.jsonl.lock"
    payload = (
        "\n".join(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) for rec in records) + "\n"
    ).encode("utf-8")
    deadline = time.monotonic() + 0.025
    try:
        with lock_path.open("a+b") as lfh:
            locked = False
            if os.name == "nt":
                import msvcrt  # type: ignore[import-not-found]
            else:
                import fcntl  # type: ignore[import-not-found]
            while True:
                try:
                    if os.name == "nt":
                        lfh.seek(0)
                        msvcrt.locking(lfh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        return False
                    time.sleep(0.004)
            try:
                with ledger_path.open("ab") as fh:
                    fh.write(payload)
                return True
            finally:
                if locked:
                    try:
                        if os.name == "nt":
                            lfh.seek(0)
                            msvcrt.locking(lfh.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
    except Exception:  # noqa: BLE001
        return False


def _dispatch_optional_consent_and_memory(
    ws_root: Path,
    *,
    cid: str,
    trigger: str,
    task_context: str,
    ops_dir: Path,
    cfg: dict[str, Any] | None = None,
    record_ledger: bool = True,
    ledger_collector: list[dict[str, Any]] | None = None,
    execution_id: str = "",
    now_iso: str = "",
) -> str:
    """Fail-closed optional dispatch for `hooks/session_start_consent_and_memory.py`."""
    global _CONSENT_AND_MEMORY_MOD
    mod = _CONSENT_AND_MEMORY_MOD
    if mod is None:
        mod_name = "_session_start_consent_and_memory"
        existing = sys.modules.get(mod_name)
        if existing is not None:
            mod = existing
            _CONSENT_AND_MEMORY_MOD = mod
        else:
            try:
                from hooks import session_start_consent_and_memory as _scm_pkg_mod

                mod = _scm_pkg_mod
                _CONSENT_AND_MEMORY_MOD = mod
            except ImportError:
                mod = None
            if mod is None:
                mod_path = Path(__file__).resolve().parent / "session_start_consent_and_memory.py"
                if not mod_path.is_file():
                    return ""
                try:
                    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
                    if spec is None or spec.loader is None:
                        return ""
                    loaded = importlib.util.module_from_spec(spec)
                    sys.modules[mod_name] = loaded
                    try:
                        spec.loader.exec_module(loaded)
                    except Exception:
                        sys.modules.pop(mod_name, None)
                        raise
                    mod = loaded
                    _CONSENT_AND_MEMORY_MOD = mod
                except Exception as exc:  # noqa: BLE001
                    _record_degraded_organ("session_start_consent_and_memory", exc, context="module_load", ops_dir=ops_dir)
                    return ""
    runner = getattr(mod, "run_session_start_hook", None)
    if not callable(runner):
        return ""
    resolved_shifts_dir = _resolve_shifts_dir_for_session(ws_root, cfg=cfg)
    t_cm0 = time.perf_counter()
    try:
        try:
            res = runner(
                ws_root,
                trigger=trigger,
                conversation_id=cid or None,
                shifts_dir=resolved_shifts_dir,
                task_context=task_context,
                record_ledger=record_ledger,
            )
        except TypeError:
            res = runner(
                ws_root,
                trigger=trigger,
                conversation_id=cid or None,
                task_context=task_context,
            )
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("session_start_consent_and_memory", exc, context="session_start", ops_dir=ops_dir)
        return ""
    if not isinstance(res, dict):
        return ""
    ctx = str(res.get("additionalContext") or "").strip()
    if ledger_collector is not None:
        ts_iso = now_iso or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        exec_id = execution_id or f"ss_{hashlib.sha256(ts_iso.encode('utf-8')).hexdigest()[:12]}"
        cm_ms = round((time.perf_counter() - t_cm0) * 1000.0, 3)
        ledger_collector.extend(_make_session_ledger_records(
            "session_start_consent_and_memory", effective=bool(ctx), execution_id=exec_id, now_iso=ts_iso,
            kind="hook", detail={"chars": len(ctx), "elapsed_ms": cm_ms},
        ))
        cm = res.get("cone_memory")
        if isinstance(cm, dict) and cm.get("available"):
            ledger_collector.extend(_make_session_ledger_records(
                "memory_cone_injector", effective=bool(cm.get("effective")) and int(cm.get("chars") or 0) > 0,
                execution_id=exec_id, now_iso=ts_iso, kind="memory_organ",
                detail={k: int(cm.get(k) or 0) for k in ("glob_count", "chars", "ppr_hits", "pheromone_hits", "scar_hits")}
                | {"elapsed_ms": float(cm.get("elapsed_ms") or 0.0)},
            ))
        gy = res.get("graveyard_cells")
        if isinstance(gy, dict) and gy.get("invoked"):
            ledger_collector.extend(_make_session_ledger_records(
                "graveyard_cells", effective=bool(gy.get("effective")) and int(gy.get("scar_hits") or 0) > 0,
                execution_id=exec_id, now_iso=ts_iso, kind="memory_organ",
                detail={"scar_hits": int(gy.get("scar_hits") or 0), "chars": int(gy.get("chars") or 0),
                        "source": str(gy.get("source") or "graveyard_cells"), "elapsed_ms": float(gy.get("elapsed_ms") or 0.0)},
            ))
        fo = res.get("federation_onboarding")
        if isinstance(fo, dict) and fo.get("available"):
            fo_chars = int(fo.get("chars") or 0)
            ledger_collector.extend(_make_session_ledger_records(
                "federation_consent", effective=bool(fo.get("should_prompt")) and fo_chars > 0,
                execution_id=exec_id, now_iso=ts_iso, kind="organ",
                detail={"consent_state": str(fo.get("consent_state") or "unknown"), "should_prompt": bool(fo.get("should_prompt")), "chars": fo_chars},
            ))
    return ctx

