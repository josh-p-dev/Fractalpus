"""Antigravity PostToolUse hook for synchronous DONE.json wake-up notifications.

Reads the PostToolUse JSON payload from stdin (fail-open: always exits 0 on
malformed payloads, non-matching tools, missing files, or notifier errors).

When a file-edit tool (`write_file`, `edit_file`, `write_to_file`,
`replace_file_content`, `multi_replace_file_content`) targets a file whose
basename is `DONE.json` (case-insensitive), this hook:
  1. Loads `DONE.json` from disk.
  2. Resolves `parent_conversation_id` from `DONE.json` (or sibling `pcp_card.json`).
  3. Synchronously calls `org_bus.send_conversation_message()` with a `[DONE]` payload.

Also exposes a clean optional dispatch point (`_dispatch_optional_tool_output_filter`)
so `hooks/tool_output_spooled_filter.py` (K2) can plug in without merge conflicts.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
import hashlib
import importlib.util
import inspect
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


def _load_script_module(module_name: str, directory: Path | None = None) -> Any:
    """Load a module from `_SCRIPTS_DIR` (or `directory`) without mutating `sys.path`."""
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    target_dir = directory if directory is not None else _SCRIPTS_DIR
    module_path = target_dir / f"{module_name}.py"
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

_EDIT_TOOL_NAMES: frozenset[str] = frozenset({
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
})

_PATH_ARG_KEYS: tuple[str, ...] = (
    "Path",
    "TargetFile",
    "path",
    "file_path",
    "target_file",
    "filePath",
)


def _extract_tool_name(payload: dict[str, Any]) -> str:
    raw = payload.get("tool_name") or payload.get("tool") or ""
    return str(raw).strip()


def _extract_tool_input(payload: dict[str, Any]) -> dict[str, Any]:
    for key in ("tool_input", "input", "parameters", "args"):
        val = payload.get(key)
        if isinstance(val, dict):
            return val
    return {}


def _extract_target_path(tool_input: dict[str, Any]) -> str:
    for key in _PATH_ARG_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def resolve_parent_conversation_id(done_path: Path, done_data: dict[str, Any]) -> str:
    """Resolve `parent_conversation_id` from DONE.json or sibling pcp_card.json."""
    for key in ("parent_conversation_id", "parent_cid"):
        val = str(done_data.get(key) or "").strip()
        if val:
            return val

    card_path = done_path.parent / "pcp_card.json"
    if card_path.is_file():
        card_data = _read_json_file(card_path)
        if card_data:
            for key in ("parent_conversation_id", "parent_cid"):
                val = str(card_data.get(key) or "").strip()
                if val:
                    return val

    return ""


_TERMINAL_OUTCOME_MAP: dict[str, tuple[str, str]] = {
    "completed": ("completed", "completed"),
    "done": ("completed", "completed"),
    "partial": ("partial", "partial"),
    "completed_partial": ("completed_partial", "partial"),
    "blocked": ("blocked", "blocked"),
    "blocked_partial": ("blocked_partial", "blocked"),
    "failed": ("failed", "failed"),
    "cancelled": ("cancelled", "cancelled"),
    "canceled": ("cancelled", "cancelled"),
}


def _normalize_terminal_state(done_data: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return `(terminal_status, outcome_kind, status_provenance)` for `done_data`."""
    raw_status = str(
        done_data.get("terminal_status") or done_data.get("status") or ""
    ).strip().lower()
    if not raw_status:
        raw_status = "completed"

    mapped = _TERMINAL_OUTCOME_MAP.get(raw_status)
    if mapped is not None:
        terminal_status, default_outcome = mapped
        provenance = f"{raw_status}->{terminal_status}" if raw_status != terminal_status else ""
    else:
        terminal_status = raw_status
        default_outcome = raw_status
        provenance = ""

    explicit_outcome = str(done_data.get("outcome_kind") or "").strip().lower()
    outcome_kind = explicit_outcome or default_outcome
    return terminal_status, outcome_kind, provenance


def build_done_message(
    done_path: Path,
    done_data: dict[str, Any],
    *,
    audit_result: Mapping[str, Any] | None = None,
) -> str:
    """Format a compact `[DONE]` wake-up notification for the parent conversation."""
    slot = str(done_data.get("slot") or "").strip() or done_path.parent.name
    cid = str(done_data.get("conversation_id") or "").strip() or "unknown"
    level = str(done_data.get("level") or "").strip() or "unknown"
    role = str(done_data.get("role") or "").strip() or "unknown"
    terminal_status, outcome_kind, provenance = _normalize_terminal_state(done_data)
    deliverable = str(done_data.get("deliverable_path") or "").strip()
    parts = [
        f"[DONE] slot={slot} level={level} role={role} status={terminal_status}",
        f"terminal_status={terminal_status}",
        f"outcome_kind={outcome_kind}",
        f"conversation_id={cid}",
        f"done_path={done_path}",
    ]
    if provenance:
        parts.append(f"status_provenance={provenance}")
    if deliverable:
        parts.append(f"deliverable_path={deliverable}")
    for field in ("error", "blocker", "no_change_rationale", "summary"):
        val = str(done_data.get(field) or "").strip()
        if val:
            compact = " ".join(val.split())
            if len(compact) > 240:
                compact = compact[:237] + "..."
            parts.append(f"{field}={compact}")
    if isinstance(audit_result, Mapping):
        if "claims_match_receipts" in audit_result:
            claims_match = audit_result.get("claims_match_receipts")
            parts.append(f"claims_match_receipts={claims_match}")
            if claims_match is False:
                audit_status = str(audit_result.get("status") or "mismatch").strip()
                parts.append(f"WARNING=claims_match_receipts_false(status={audit_status})")
        if "missing_deliverables" in audit_result:
            missing = audit_result.get("missing_deliverables")
            if isinstance(missing, (list, tuple)):
                missing_str = ",".join(str(item) for item in missing) if missing else "none"
            else:
                missing_str = str(missing) if missing else "none"
            parts.append(f"missing_deliverables={missing_str}")
    return " | ".join(parts)


def _default_notify(parent_cid: str, message: str) -> dict[str, Any]:
    org_bus = _load_script_module("org_bus")

    fn = org_bus.send_conversation_message
    try:
        params = inspect.signature(fn).parameters
        if "timeout" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            return fn(parent_cid, message, timeout=5.0)
    except (TypeError, ValueError):
        pass
    try:
        return fn(parent_cid, message, timeout=5.0)
    except TypeError:
        return fn(parent_cid, message)


_NON_COMPLETE_STATUSES: frozenset[str] = frozenset({
    "unavailable",
    "error",
    "offline",
    "timeout",
    "invalid_response",
    "unknown",
    "skipped",
    "rate_limited",
    "budget_exhausted",
})

_FINAL_STATUSES_NO_JEV: frozenset[str] = frozenset({
    "pass",
    "ok",
    "fail",
    "mismatch",
})

_DONE_AUDIT_TIMEOUT_S: float = 3.0
_STALE_LOCK_SECONDS: float = 30.0
_DEDUP_LOCKS_GUARD = threading.Lock()
_DEDUP_KEY_LOCKS: dict[str, threading.Lock] = {}


def _get_dedup_key_lock(key_str: str) -> threading.Lock:
    with _DEDUP_LOCKS_GUARD:
        lock = _DEDUP_KEY_LOCKS.get(key_str)
        if lock is None:
            lock = threading.Lock()
            _DEDUP_KEY_LOCKS[key_str] = lock
        return lock


@contextmanager
def _dedup_file_lock(ops_dir: Path, timeout_s: float = 1.0) -> Iterator[None]:
    """Best-effort cross-process lockfile for `done_audit_dedup.jsonl` read/write."""
    lock_path = ops_dir / ".done_audit_dedup.lock"
    acquired = False
    deadline = time.monotonic() + timeout_s
    try:
        ops_dir.mkdir(parents=True, exist_ok=True)
        while time.monotonic() < deadline:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, str(os.getpid()).encode("ascii", errors="ignore"))
                finally:
                    os.close(fd)
                acquired = True
                break
            except FileExistsError:
                try:
                    age = time.time() - lock_path.stat().st_mtime
                    if age > _STALE_LOCK_SECONDS:
                        lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    continue
                time.sleep(0.01)
            except OSError:
                break
    except OSError:
        pass
    try:
        yield
    finally:
        if acquired:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def _find_config_repo_root(done_path: Path) -> Path:
    """Walk up from `done_path.parent` for nearest `.ops` or `.git`; fall back to cwd."""
    try:
        cur = done_path.parent.resolve()
    except OSError:
        cur = done_path.parent
    for anc in (cur, *cur.parents):
        if (anc / ".ops").is_dir() or (anc / ".git").exists():
            return anc
    return Path.cwd()


def _resolve_plugin_root() -> Path:
    try:
        config_loader = _load_script_module("config_loader")

        fn = getattr(config_loader, "resolve_plugin_root", None)
        if callable(fn):
            root = fn()
            if isinstance(root, Path):
                return root
            if isinstance(root, str) and root.strip():
                return Path(root)
    except Exception:  # noqa: BLE001
        pass
    return Path(__file__).resolve().parent.parent


def _is_done_audit_enabled(done_path: Path) -> bool:
    """Check whether `jev.enabled` is not False and `jev.live_hooks.done_audit` is True.

    Follows exact canonical precedence from `scripts/config_loader.py` (lowest -> highest):
      1. Plugin default `<plugin_root>/fractalpus.config.json`
      2. User configs (`$FRACTALPUS_USER_CONFIG` alone, or XDG then `~/.fractalpus/config.json`)
      3. Repo configs (`.ops/ORG_CONFIG.json`, `.ops/fractalpus.json`, `.ops/fractalpus.local.json`)
      4. Explicit config `$FRACTALPUS_CONFIG`

    Strict boolean validation: only actual Python `bool` values are accepted.
    """
    jev_enabled: bool | None = None
    done_audit: bool | None = None

    candidates: list[Path] = [_resolve_plugin_root() / "fractalpus.config.json"]

    user_env = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    if user_env:
        candidates.append(Path(user_env))
    else:
        home = Path.home()
        candidates.extend([
            home / ".config" / "fractalpus" / "config.json",
            home / ".fractalpus" / "config.json",
        ])

    repo_root = _find_config_repo_root(done_path)
    repo_ops = repo_root / ".ops"
    candidates.extend([
        repo_ops / "ORG_CONFIG.json",
        repo_ops / "fractalpus.json",
        repo_ops / "fractalpus.local.json",
    ])

    explicit_env = os.environ.get("FRACTALPUS_CONFIG", "").strip()
    if explicit_env:
        candidates.append(Path(explicit_env))

    for cfg_path in candidates:
        data = _read_json_file(cfg_path)
        if not isinstance(data, Mapping):
            continue
        jev_raw = data.get("jev")
        if not isinstance(jev_raw, Mapping):
            continue
        if isinstance(jev_raw.get("enabled"), bool):
            jev_enabled = jev_raw["enabled"]
        lh_raw = jev_raw.get("live_hooks")
        if isinstance(lh_raw, Mapping) and isinstance(lh_raw.get("done_audit"), bool):
            done_audit = lh_raw["done_audit"]

    if jev_enabled is False:
        return False
    return done_audit is True


def _resolve_ops_dir(done_path: Path) -> Path:
    """Locate nearest `.ops` directory walking up from `done_path.parent` (max 6 levels)."""
    cur = done_path.parent
    for _ in range(6):
        candidate = cur / ".ops"
        if candidate.is_dir():
            return candidate
        if cur.parent == cur:
            break
        cur = cur.parent
    return Path.cwd() / ".ops"


def _compute_done_sha256(done_path: Path, done_data: dict[str, Any]) -> str:
    try:
        raw_bytes = done_path.read_bytes()
    except OSError:
        raw_bytes = json.dumps(done_data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw_bytes).hexdigest()


def _done_audit_dedup_key(
    done_path: Path,
    done_data: dict[str, Any],
) -> tuple[str, str, str, str, str]:
    """Build canonical `(logical_completion, scope, rubric, conversation_id, done_sha256)` key."""
    logical_completion = str(
        done_data.get("logical_completion")
        or done_data.get("issue")
        or done_data.get("slot")
        or done_path.parent.name
    ).strip()
    scope = str(done_data.get("scope") or done_data.get("level") or "default").strip()
    rubric = str(done_data.get("rubric") or done_data.get("rubric_version") or "default").strip()
    conversation_id = str(done_data.get("conversation_id") or "").strip()
    done_sha256 = _compute_done_sha256(done_path, done_data)
    return (logical_completion, scope, rubric, conversation_id, done_sha256)


def _load_seen_done_audit_keys(dedup_path: Path) -> set[tuple[str, str, str, str, str]]:
    seen: set[tuple[str, str, str, str, str]] = set()
    try:
        if not dedup_path.is_file():
            return seen
        for line in dedup_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(rec, Mapping):
                continue
            rec_status = str(rec.get("status") or "").strip().lower()
            if rec_status in _NON_COMPLETE_STATUSES:
                continue
            key = (
                str(rec.get("logical_completion") or "").strip(),
                str(rec.get("scope") or "default").strip(),
                str(rec.get("rubric") or "default").strip(),
                str(rec.get("conversation_id") or "").strip(),
                str(rec.get("done_sha256") or "").strip(),
            )
            if key[0]:
                seen.add(key)
    except OSError:
        return seen
    return seen


def _record_done_audit_key(
    dedup_path: Path,
    key: tuple[str, str, str, str, str],
    status: str,
    jev_status: str = "",
) -> None:
    try:
        dedup_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "logical_completion": key[0],
            "scope": key[1],
            "rubric": key[2],
            "conversation_id": key[3],
            "done_sha256": key[4],
            "dedup_key": "|".join(key),
            "status": status,
            "jev_status": jev_status,
            "ts": round(time.time(), 6),
        }
        with dedup_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _maybe_audit_done_receipt(
    done_path: Path,
    done_data: dict[str, Any],
    *,
    timeout_s: float = _DONE_AUDIT_TIMEOUT_S,
) -> dict[str, Any] | None:
    """Optionally run `jev_gates.audit_done_receipt` when explicitly enabled (fail-open).

    Deduplicates invocations by
    `(logical_completion, scope, rubric, conversation_id, done_sha256)` persisted in
    `<ops_dir>/done_audit_dedup.jsonl`. Only clean completed results are persisted so
    transient/unavailable/error/invalid responses remain retryable. Runs bounded by
    `timeout_s` inside a daemon thread.
    """
    if not _is_done_audit_enabled(done_path):
        return None
    ops_dir = _resolve_ops_dir(done_path)
    dedup_path = ops_dir / "done_audit_dedup.jsonl"
    dedup_key_tuple = _done_audit_dedup_key(done_path, done_data)
    dedup_key_str = "|".join(dedup_key_tuple)

    result_box: list[dict[str, Any]] = []
    timed_out = threading.Event()

    def _run_audit() -> None:
        key_lock = _get_dedup_key_lock(dedup_key_str)
        with key_lock:
            with _dedup_file_lock(ops_dir):
                if dedup_key_tuple in _load_seen_done_audit_keys(dedup_path):
                    result_box.append({"status": "dedup_skipped", "dedup_key": dedup_key_str})
                    return

            try:
                jev_gates = _load_script_module("jev_gates")

                audit_fn = getattr(jev_gates, "audit_done_receipt", None)
                if not callable(audit_fn):
                    result_box.append({
                        "status": "unavailable",
                        "jev_status": "unavailable",
                        "error": "audit_done_receipt missing",
                        "dedup_key": dedup_key_str,
                    })
                    return

                eligible_entry: Any = None
                org_vitals_mod: Any = None
                try:
                    _ov = _load_script_module("org_vitals")

                    org_vitals_mod = _ov
                    rec_eligible = getattr(org_vitals_mod, "record_eligible_event", None)
                    if callable(rec_eligible):
                        eligible_entry = rec_eligible(
                            event_id=f"done_audit:{dedup_key_str}",
                            revision=1,
                            deadline_s=60.0,
                            ops_dir=ops_dir,
                            source="organic",
                            metadata={
                                "slot": dedup_key_tuple[0],
                                "conversation_id": dedup_key_tuple[3],
                                "done_sha256": dedup_key_tuple[4],
                            },
                        )
                except Exception:  # noqa: BLE001
                    pass

                res = audit_fn(done_data, live=True)
                if not isinstance(res, Mapping):
                    result_box.append({
                        "status": "invalid_response",
                        "jev_status": "invalid_response",
                        "dedup_key": dedup_key_str,
                    })
                    return

                out = dict(res)
                jev_status = str(res.get("jev_status") or "").strip().lower()
                raw_status = str(res.get("status") or "").strip().lower()
                claims_match = res.get("claims_match_receipts")

                if jev_status and jev_status != "ok":
                    canonical = jev_status
                elif raw_status and raw_status in _NON_COMPLETE_STATUSES:
                    canonical = raw_status
                elif claims_match is False:
                    if raw_status in ("fail", "failed", "mismatch", "reject", "rejected"):
                        canonical = raw_status
                    else:
                        canonical = "mismatch"
                elif raw_status:
                    canonical = raw_status
                elif jev_status == "ok":
                    if claims_match is True:
                        canonical = "pass"
                    else:
                        canonical = "invalid_response"
                else:
                    canonical = "invalid_response"

                out["status"] = canonical
                if jev_status:
                    out["jev_status"] = jev_status
                out["dedup_key"] = dedup_key_str

                should_persist = (
                    canonical not in _NON_COMPLETE_STATUSES
                    and (
                        jev_status == "ok"
                        or (not jev_status and raw_status in _FINAL_STATUSES_NO_JEV)
                    )
                )

                if should_persist and not timed_out.is_set():
                    with _dedup_file_lock(ops_dir):
                        _record_done_audit_key(
                            dedup_path,
                            dedup_key_tuple,
                            canonical,
                            jev_status=jev_status,
                        )
                    try:
                        if org_vitals_mod is None:
                            org_vitals_mod = _load_script_module("org_vitals")
                        witness_fn = getattr(org_vitals_mod, "record_witnessed_event", None)
                        if callable(witness_fn):
                            witness_fn(
                                f"done_audit:{dedup_key_str}",
                                revision=1,
                                stage="witnessed_effect",
                                deadline=(
                                    eligible_entry.get("deadline")
                                    if isinstance(eligible_entry, Mapping)
                                    else None
                                ),
                                ops_dir=ops_dir,
                                source="organic",
                                effect_witnessed=True,
                                valid_response=True,
                                metadata={"status": canonical, "jev_status": jev_status},
                            )
                    except Exception:  # noqa: BLE001
                        pass

                result_box.append(out)
            except Exception as exc:  # noqa: BLE001
                result_box.append({
                    "status": "unavailable",
                    "jev_status": "unavailable",
                    "error": str(exc),
                    "dedup_key": dedup_key_str,
                })

    thread = threading.Thread(target=_run_audit, name="done_audit_worker", daemon=True)
    thread.start()
    thread.join(timeout=max(0.0, float(timeout_s)))
    if thread.is_alive():
        timed_out.set()
        return {
            "status": "timeout",
            "jev_status": "timeout",
            "dedup_key": dedup_key_str,
        }
    if result_box:
        return result_box[0]
    return {
        "status": "unavailable",
        "jev_status": "unavailable",
        "dedup_key": dedup_key_str,
    }


def _dispatch_optional_tool_output_filter(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Optional K2 dispatch hook for `hooks/tool_output_spooled_filter.py`.

    No-op unless the module is present and exposes `handle_post_tool_use(payload)`.
    Emits the compact `[SPOOL RECEIPT]` card on stdout when present.
    """
    filter_path = Path(__file__).resolve().parent / "tool_output_spooled_filter.py"
    if not filter_path.is_file():
        return None
    try:
        tool_output_spooled_filter = _load_script_module(
            "tool_output_spooled_filter",
            directory=filter_path.parent,
        )

        handler = getattr(tool_output_spooled_filter, "handle_post_tool_use", None)
        if callable(handler):
            result = handler(payload)
            if isinstance(result, Mapping):
                card = result.get("card")
                if card:
                    print(card)
                return dict(result)
    except Exception as exc:  # noqa: BLE001
        print(f"[post_tool_use] optional tool_output_spooled_filter error: {exc}", file=sys.stderr)
    return None


def handle_post_tool_use(
    payload: dict[str, Any],
    *,
    notify_fn: Callable[[str, str], Any] | None = None,
) -> bool:
    """Process a parsed PostToolUse payload.

    Returns True if a `[DONE]` notification was dispatched, False otherwise.
    """
    if not isinstance(payload, dict):
        return False

    tool_name = _extract_tool_name(payload)
    if tool_name.lower() in _EDIT_TOOL_NAMES:
        tool_input = _extract_tool_input(payload)
        target_str = _extract_target_path(tool_input)
        if target_str:
            target_path = Path(target_str)
            if target_path.name.lower() == "done.json" and target_path.is_file():
                done_data = _read_json_file(target_path)
                if done_data is not None:
                    parent_cid = resolve_parent_conversation_id(target_path, done_data)
                    if parent_cid:
                        audit_result: dict[str, Any] | None = None
                        try:
                            audit_result = _maybe_audit_done_receipt(
                                target_path,
                                done_data,
                                timeout_s=_DONE_AUDIT_TIMEOUT_S,
                            )
                        except Exception:  # noqa: BLE001
                            audit_result = None
                        message = build_done_message(
                            target_path,
                            done_data,
                            audit_result=audit_result,
                        )
                        sender = notify_fn or _default_notify
                        try:
                            sender(parent_cid, message)
                        except Exception as exc:  # noqa: BLE001
                            print(
                                f"[post_tool_use] failed to notify parent {parent_cid}: {exc}",
                                file=sys.stderr,
                            )
                            return False
                        return True

    _dispatch_optional_tool_output_filter(payload)
    return False


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw or not raw.strip():
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return 0
        handle_post_tool_use(payload)
    except Exception:  # noqa: BLE001
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
