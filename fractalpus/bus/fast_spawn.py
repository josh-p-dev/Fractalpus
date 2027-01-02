"""Fast-spawn orchestration, receipt schema, and non-blocking async enrichment queue."""
from __future__ import annotations

import json
import math
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.bus.blood_dispatch_bridge import (
    arbitrate_fast_spawn,
    check_disjoint_wave,
    reserve_slot,
)

__all__ = [
    "DEFAULT_ENRICHMENT_TASKS",
    "AsyncEnrichmentQueue",
    "FastSpawnError",
    "FastSpawnReceipt",
    "check_fast_spawn_wave_disjoint",
    "fast_spawn",
    "handle_launch_one_fast_spawn",
    "is_fast_spawn_enabled",
    "is_valid_conversation_uuid",
    "reserve_fast_spawn_slot",
    "validate_conversation_id",
]

_FAST_SPAWN_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_CS_CREATE_CONVERSATION_PATH = "/product.v1.ConversationService/CreateConversation"


class FastSpawnError(RuntimeError):
    """Raised when fast_spawn fails closed (e.g. synthetic ID or unreachable RPC)."""

_STOP_SENTINEL = object()
_DEFAULT_QUEUE_LOCK = threading.Lock()
_DEFAULT_QUEUE: AsyncEnrichmentQueue | None = None


@dataclass(slots=True)
class FastSpawnReceipt:
    """Timing and routing receipt returned by ``fast_spawn``."""

    cold_start_ms: float
    daemon_hit: bool
    worktree_pool_hit: bool
    session_shell_hit: bool
    pool_claim_ms: float
    dispatch_ms: float
    rpc_ms: float
    total_wall_ms: float
    async_enrichment_queued: bool
    conversation_id: str
    worktree_path: str
    slot: str = ""
    s0_backend: str = "python_fallback"
    s0_latency_us: float = 0.0
    s0_dispatch_target: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-compatible dict."""
        return asdict(self)


class AsyncEnrichmentQueue:
    """Unbounded background daemon worker queue for off-path spawn enrichment."""

    def __init__(self, *, name: str = "fast-spawn-enrichment") -> None:
        self._queue: queue.Queue[Any] = queue.Queue()
        self._lock = threading.Lock()
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._queued = 0
        self._completed = 0
        self._failed = 0
        self._pending = 0
        self._stopped = False
        self._drain = True
        self._worker = threading.Thread(target=self._run, name=name, daemon=True)
        self._worker.start()

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is _STOP_SENTINEL:
                self._queue.task_done()
                break
            payload, callbacks = item
            try:
                with self._lock:
                    should_skip = self._stopped and not self._drain
                if not should_skip:
                    item_failed = False
                    for cb in callbacks:
                        try:
                            cb(payload)
                        except Exception:  # noqa: BLE001
                            item_failed = True
                    with self._lock:
                        if item_failed:
                            self._failed += 1
                        else:
                            self._completed += 1
                else:
                    with self._lock:
                        self._failed += 1
            finally:
                with self._lock:
                    self._pending = max(0, self._pending - 1)
                    if self._pending == 0:
                        self._idle_event.set()
                self._queue.task_done()

    def enqueue(
        self,
        payload: dict[str, Any],
        callbacks: list[Callable[[dict[str, Any]], Any]] | None = None,
    ) -> bool:
        """Enqueue an enrichment payload without blocking the caller."""
        cb_list = list(callbacks) if callbacks is not None else []
        with self._lock:
            if self._stopped:
                return False
            self._queued += 1
            self._pending += 1
            self._idle_event.clear()
        self._queue.put((dict(payload), cb_list))
        return True

    def stats(self) -> dict[str, int]:
        """Return a snapshot of queue counters."""
        with self._lock:
            return {
                "queued": self._queued,
                "completed": self._completed,
                "failed": self._failed,
                "pending": self._pending,
            }

    def wait_idle(self, timeout_s: float = 5.0) -> bool:
        """Wait until all currently queued enrichment tasks complete."""
        return self._idle_event.wait(timeout=max(0.0, float(timeout_s)))

    def stop(self, drain: bool = True, timeout_s: float = 2.0) -> None:
        """Stop the background worker thread, optionally draining queued work."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._drain = bool(drain)
        self._queue.put(_STOP_SENTINEL)
        self._worker.join(timeout=max(0.0, float(timeout_s)))


def _get_default_enrichment_queue() -> AsyncEnrichmentQueue:
    global _DEFAULT_QUEUE
    with _DEFAULT_QUEUE_LOCK:
        if _DEFAULT_QUEUE is None or _DEFAULT_QUEUE._stopped:
            _DEFAULT_QUEUE = AsyncEnrichmentQueue()
        return _DEFAULT_QUEUE


def _enrich_scar_formatting(payload: dict[str, Any]) -> dict[str, Any]:
    """Fail-open async enrichment: format scar context off the critical path."""
    try:
        slot = str(payload.get("slot") or "")
        return {"task": "scar_formatting", "ok": True, "slot": slot}
    except Exception as exc:  # noqa: BLE001
        return {
            "task": "scar_formatting",
            "ok": False,
            "status": "degraded",
            "degraded_reason": f"DEGRADED:{type(exc).__name__}: {exc}",
            "error": str(exc),
        }


def _enrich_capability_hints(payload: dict[str, Any]) -> dict[str, Any]:
    """Fail-open async enrichment: resolve capability hints off the critical path."""
    try:
        repo_root = str(payload.get("repo_root") or "")
        return {"task": "capability_hints", "ok": True, "repo_root": repo_root}
    except Exception as exc:  # noqa: BLE001
        return {
            "task": "capability_hints",
            "ok": False,
            "status": "degraded",
            "degraded_reason": f"DEGRADED:{type(exc).__name__}: {exc}",
            "error": str(exc),
        }


def _enrich_gh_label_sync(payload: dict[str, Any]) -> dict[str, Any]:
    """Fail-open async enrichment: defer GitHub label sync off the critical path."""
    try:
        slot = str(payload.get("slot") or "")
        return {"task": "gh_label_sync", "ok": True, "slot": slot, "deferred": True}
    except Exception as exc:  # noqa: BLE001
        return {
            "task": "gh_label_sync",
            "ok": False,
            "status": "degraded",
            "degraded_reason": f"DEGRADED:{type(exc).__name__}: {exc}",
            "error": str(exc),
        }


def is_fast_spawn_enabled(args: Any = None, *, env: Mapping[str, str] | None = None) -> bool:
    """Return True unless disabled via ``--no-fast-spawn``, L0 launch flags, or ``FRACTALPUS_FAST_SPAWN``."""
    if args is not None:
        raw_level = str(getattr(args, "level", "") or "").strip().lower()
        if raw_level in ("l0", "0", "level0", "level-0", "level_0"):
            return False
        if bool(getattr(args, "allow_l0_model", False)):
            return False
        raw_goal = getattr(args, "goal", None)
        if raw_goal is not None and raw_goal is not False:
            return False
        if bool(getattr(args, "no_fast_spawn", False)):
            return False
        if getattr(args, "fast_spawn", None) is False:
            return False
    source_env = os.environ if env is None else env
    raw = source_env.get("FRACTALPUS_FAST_SPAWN")
    return not (raw is not None and str(raw).strip().lower() in _FAST_SPAWN_FALSE_VALUES)


def _enrich_shift_card_telemetry(payload: dict[str, Any]) -> dict[str, Any]:
    """Fail-open async enrichment: emit minimal shift-card telemetry under shifts/active/."""
    try:
        repo_root = payload.get("repo_root")
        cid = str(payload.get("conversation_id") or "").strip()
        if not repo_root or not cid:
            return {"task": "shift_card_telemetry", "ok": True, "written": False}
        shifts_dir = Path(repo_root) / ".ops" / "shifts"
        from fractalpus.bus.self_cleaning_lease import active_shift_card_path

        base_card_path = active_shift_card_path(shifts_dir, cid)
        active_dir = base_card_path.parent
        active_dir.mkdir(parents=True, exist_ok=True)
        out_path = active_dir / f"{base_card_path.stem}.fast_spawn.json"
        card = {
            "schema_version": "1.0",
            "conversation_id": cid,
            "slot": str(payload.get("slot") or ""),
            "title": str(payload.get("title") or ""),
            "worktree_path": str(payload.get("worktree_path") or ""),
            "recorded_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "fast_spawn": True,
        }
        if payload.get("project_id"):
            card["project_id"] = str(payload["project_id"])
        tmp_path = out_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(card, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, out_path)
        return {"task": "shift_card_telemetry", "ok": True, "written": True, "path": str(out_path)}
    except Exception as exc:  # noqa: BLE001
        return {
            "task": "shift_card_telemetry",
            "ok": False,
            "status": "degraded",
            "degraded_reason": f"DEGRADED:{type(exc).__name__}: {exc}",
            "error": str(exc),
        }


DEFAULT_ENRICHMENT_TASKS: tuple[Callable[[dict[str, Any]], dict[str, Any]], ...] = (
    _enrich_scar_formatting,
    _enrich_capability_hints,
    _enrich_gh_label_sync,
    _enrich_shift_card_telemetry,
)


def is_valid_conversation_uuid(cid: Any) -> bool:
    """Return True strictly for canonical UUID strings (never ``shell-*``)."""
    if not isinstance(cid, str):
        return False
    raw = cid.strip()
    if not raw or raw.lower().startswith("shell-"):
        return False
    if not _UUID_RE.match(raw):
        return False
    try:
        return str(uuid.UUID(raw)) == raw.lower()
    except (ValueError, AttributeError, TypeError):
        return False


def validate_conversation_id(
    cid: Any,
    *,
    source: str,
    allow_synthetic: bool = False,
) -> str:
    """Validate that ``cid`` is a real canonical UUID unless ``allow_synthetic=True``."""
    if not isinstance(cid, str):
        raise FastSpawnError(
            f"Rejected non-string conversation_id {type(cid).__name__} from {source}."
        )
    raw = cid.strip()
    if not raw:
        raise FastSpawnError(f"Empty conversation_id returned by {source}.")
    if raw.lower().startswith("shell-"):
        if allow_synthetic:
            return raw
        raise FastSpawnError(
            f"Rejected synthetic conversation_id {raw!r} from {source} "
            "(allow_synthetic=False); real Antigravity CreateConversation UUID required."
        )
    if not is_valid_conversation_uuid(raw):
        if allow_synthetic:
            return raw
        raise FastSpawnError(
            f"Rejected non-UUID conversation_id {raw!r} from {source}; "
            "expected canonical UUID from CreateConversation."
        )
    return raw


def _normalize_create_conversation_url(raw_url: str) -> str:
    url = str(raw_url or "").strip()
    if not url:
        return ""
    if any(ch in url for ch in ("\r", "\n", "\x00")):
        raise FastSpawnError(f"Invalid CreateConversation RPC URL (control char): {raw_url!r}")
    if "://" not in url:
        url = f"http://{url}"
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise FastSpawnError(f"Invalid CreateConversation RPC URL: {raw_url!r}")
    path = parsed.path.rstrip("/")
    if not path.endswith(_CS_CREATE_CONVERSATION_PATH):
        path = f"{path}{_CS_CREATE_CONVERSATION_PATH}" if path else _CS_CREATE_CONVERSATION_PATH
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))


def _discover_cs_rpc_endpoint(
    *,
    repo_root: Path,
    rpc_url: str | None = None,
    csrf_token: str | None = None,
) -> tuple[str, str]:
    """Resolve ``(create_conversation_url, csrf_token)`` from explicit args, env, or endpoint store."""
    env_csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    eff_csrf = str(csrf_token or "").strip() or env_csrf

    explicit = str(rpc_url or "").strip() or os.environ.get("FRACTALPUS_CS_RPC_URL", "").strip()
    if explicit:
        return _normalize_create_conversation_url(explicit), eff_csrf

    env_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    if env_addr:
        return _normalize_create_conversation_url(env_addr), eff_csrf

    try:
        from fractalpus.bus_cells._cs_endpoint_store import load_fresh_cs_endpoint

        store_addr, store_csrf = load_fresh_cs_endpoint(ops_dir=repo_root / ".ops")
        if store_addr:
            return _normalize_create_conversation_url(store_addr), (eff_csrf or store_csrf)
    except (ImportError, OSError, ValueError, TypeError, KeyError):
        # Endpoint store lookup is optional; caller fails closed if URL remains empty.
        pass

    return "", eff_csrf


def _extract_conversation_id_from_rpc(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    conv = data.get("conversation")
    if isinstance(conv, dict):
        cid = str(conv.get("id") or conv.get("conversation_id") or conv.get("conversationId") or "").strip()
        if cid:
            return cid
    return str(data.get("id") or data.get("conversation_id") or data.get("conversationId") or "").strip()


def _call_create_conversation_rpc(
    *,
    slot: str,
    title: str,
    prompt: str,
    repo_root: Path,
    rpc_url: str | None = None,
    csrf_token: str | None = None,
    project_id: str = "",
    model: str = "",
    tags: list[str] | None = None,
    timeout_s: float = 5.0,
) -> tuple[str, float]:
    """Perform a real HTTP ``CreateConversation`` RPC and return ``(uuid, rpc_ms)``."""
    target_url, eff_csrf = _discover_cs_rpc_endpoint(
        repo_root=repo_root,
        rpc_url=rpc_url,
        csrf_token=csrf_token,
    )
    if not target_url:
        raise FastSpawnError(
            "fast_spawn fail-closed: bus daemon is unavailable and no Antigravity "
            "CreateConversation RPC endpoint is configured (set FRACTALPUS_CS_RPC_URL, "
            "ANTIGRAVITY_LS_ADDRESS, or .ops/.cs_endpoint.json)."
        )

    payload: dict[str, Any] = {
        "projectId": project_id,
        "title": title or slot,
        "model": model,
        "tags": list(tags) if tags is not None else ([f"slot:{slot}"] if slot else []),
        "prompt": [{"text": prompt or title or slot}],
    }
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
    }
    if eff_csrf:
        headers["x-antigravity-csrf-token"] = eff_csrf

    req = urllib.request.Request(
        target_url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        raw_timeout = float(timeout_s)
    except (TypeError, ValueError) as exc:
        raise FastSpawnError(f"Invalid CreateConversation RPC timeout_s: {timeout_s!r}") from exc
    if not math.isfinite(raw_timeout) or raw_timeout <= 0.0:
        raise FastSpawnError(f"Non-finite or non-positive CreateConversation RPC timeout_s: {timeout_s!r}")
    eff_timeout = max(0.1, raw_timeout)
    t_rpc0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise FastSpawnError(
            f"CreateConversation RPC failed with HTTP {exc.code} at {target_url}: {body}"
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise FastSpawnError(
            f"CreateConversation RPC unreachable at {target_url}: {exc}"
        ) from exc
    rpc_ms = max(0.001, round((time.perf_counter() - t_rpc0) * 1000.0, 3))

    try:
        parsed = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise FastSpawnError(
            f"CreateConversation RPC returned invalid JSON from {target_url}: {exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise FastSpawnError(
            f"CreateConversation RPC returned non-object JSON ({type(parsed).__name__}) from {target_url}."
        )

    raw_cid = _extract_conversation_id_from_rpc(parsed)
    conversation_id = validate_conversation_id(
        raw_cid,
        source="CreateConversation RPC",
        allow_synthetic=False,
    )
    return conversation_id, rpc_ms


def _default_thin_dispatch(conversation_id: str, worktree_path: str, prompt: str) -> dict[str, Any]:
    """Minimal local dispatch when ``allow_synthetic=True`` and no remote RPC dispatcher is injected."""
    return {
        "ok": True,
        "conversation_id": conversation_id,
        "worktree_path": worktree_path,
        "prompt_len": len(prompt),
        "rpc_ms": 0.0,
    }


def reserve_fast_spawn_slot(
    slot: str,
    owned_globs: list[str] | None = None,
    active_reservations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Reserve a fast-spawn slot and its owned globs via the S0 router bridge."""
    return reserve_slot(
        slot,
        owned_globs=owned_globs,
        active_reservations=active_reservations,
    )


def check_fast_spawn_wave_disjoint(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify pairwise slot and glob disjointness for a fast-spawn wave via the S0 router bridge."""
    return check_disjoint_wave(tasks)


def fast_spawn(
    *,
    slot: str,
    title: str = "",
    prompt: str = "",
    repo_root: str | Path | None = None,
    branch_name: str | None = None,
    use_daemon: bool = True,
    state_path: str | Path | None = None,
    pool: Any | None = None,
    enrichment_queue: AsyncEnrichmentQueue | None = None,
    dispatch_fn: Callable[[str, str, str], dict[str, Any]] | None = None,
    enrichment_callbacks: list[Callable[[dict[str, Any]], Any]] | None = None,
    timeout_s: float = 5.0,
    rpc_url: str | None = None,
    csrf_token: str | None = None,
    project_id: str = "",
    model: str = "",
    tags: list[str] | None = None,
    allow_synthetic: bool = False,
    dry_run: bool = False,
    owned_globs: list[str] | None = None,
    active_reservations: list[dict[str, Any]] | None = None,
) -> FastSpawnReceipt:
    """Spawn a slot via resident bus daemon, validated warm pool, or CreateConversation RPC.

    Fails closed with :class:`FastSpawnError` instead of minting synthetic ``shell-*``
    conversation IDs unless ``allow_synthetic=True`` or ``dry_run=True`` is explicitly passed.
    """
    t_total0 = time.perf_counter()
    resolved_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    eff_allow_synthetic = bool(allow_synthetic or dry_run)

    if active_reservations is not None:
        reservation = reserve_slot(
            slot,
            owned_globs=owned_globs,
            active_reservations=active_reservations,
        )
        if not reservation.get("reserved", False):
            raise FastSpawnError(
                f"Slot reservation collision for {slot!r}: {reservation.get('conflicts', [])}"
            )

    daemon_alive = False
    if use_daemon:
        try:
            from fractalpus.bus.daemon import is_daemon_alive, send_daemon_request

            daemon_alive = bool(is_daemon_alive(state_path=state_path, repo_root=resolved_root))
        except (ImportError, OSError, ValueError, TypeError, TimeoutError, RuntimeError):
            # Daemon liveness probe failed; fall through to pool/CreateConversation fail-closed path.
            daemon_alive = False

    arb = arbitrate_fast_spawn(
        slot,
        daemon_alive=daemon_alive,
        pool_available=pool is not None,
        worktree_ready=pool is not None,
        allow_synthetic=eff_allow_synthetic,
        fast_spawn_enabled=True,
    )
    s0_backend = str(arb.get("backend", "python_fallback"))
    s0_latency_us = float(arb.get("elapsed_us", 0.0) or 0.0)
    s0_dispatch_target = str(arb.get("dispatch_target", ""))

    eff_project_id = _resolve_fast_spawn_project_id(
        project_id,
        repo_root=resolved_root,
    )

    if use_daemon and daemon_alive:
        try:
            from fractalpus.bus.daemon import send_daemon_request

            daemon_payload: dict[str, Any] = {
                "slot": slot,
                "title": title,
                "prompt": prompt,
                "branch_name": branch_name,
            }
            if eff_project_id:
                daemon_payload["project_id"] = eff_project_id
            resp = send_daemon_request(
                "fast_spawn",
                daemon_payload,
                state_path=state_path,
                repo_root=resolved_root,
                timeout_s=timeout_s,
            )
            if isinstance(resp, dict) and resp.get("ok") and isinstance(resp.get("receipt"), dict):
                receipt = FastSpawnReceipt(**resp["receipt"])
                receipt.conversation_id = validate_conversation_id(
                    receipt.conversation_id,
                    source="bus_daemon",
                    allow_synthetic=eff_allow_synthetic,
                )
                receipt.s0_backend = s0_backend
                receipt.s0_latency_us = s0_latency_us
                receipt.s0_dispatch_target = s0_dispatch_target
                return receipt
        except FastSpawnError:
            raise
        except (ImportError, OSError, ValueError, TypeError, TimeoutError, KeyError, RuntimeError):
            # Daemon RPC transport failed; fall through to CreateConversation RPC fail-closed path.
            pass

    cold_start_ms = 0.0
    pool_claim_ms = 0.0
    dispatch_ms = 0.0
    rpc_ms = 0.0
    worktree_pool_hit = False
    session_shell_hit = False
    conversation_id = ""
    worktree_path = str(resolved_root)

    if eff_allow_synthetic:
        active_pool = pool
        if active_pool is None:
            from fractalpus.bus.session_pool import SessionPool

            t_cold0 = time.perf_counter()
            active_pool = SessionPool(repo_root=resolved_root)
            cold_start_ms = round((time.perf_counter() - t_cold0) * 1000.0, 3)

        t_claim0 = time.perf_counter()
        warm_slot = active_pool.claim_warm_slot(slot_name=slot, branch_name=branch_name)
        pool_claim_ms = round((time.perf_counter() - t_claim0) * 1000.0, 3)

        t_disp0 = time.perf_counter()
        if dispatch_fn is not None:
            disp_res = dispatch_fn(warm_slot.conversation_id, warm_slot.worktree_path, prompt)
        else:
            disp_res = _default_thin_dispatch(warm_slot.conversation_id, warm_slot.worktree_path, prompt)
        dispatch_ms = round((time.perf_counter() - t_disp0) * 1000.0, 3)

        if isinstance(disp_res, dict):
            rpc_ms = round(float(disp_res.get("rpc_ms", 0.0) or 0.0), 3)
            conversation_id = str(disp_res.get("conversation_id") or warm_slot.conversation_id)
            worktree_path = str(disp_res.get("worktree_path") or warm_slot.worktree_path)
        else:
            rpc_ms = 0.0
            conversation_id = str(warm_slot.conversation_id)
            worktree_path = str(warm_slot.worktree_path)

        worktree_pool_hit = bool(getattr(warm_slot, "worktree_pool_hit", False))
        session_shell_hit = bool(getattr(warm_slot, "session_shell_hit", False))
    else:
        warm_slot = None
        if pool is not None:
            t_claim0 = time.perf_counter()
            warm_slot = pool.claim_warm_slot(slot_name=slot, branch_name=branch_name)
            pool_claim_ms = round((time.perf_counter() - t_claim0) * 1000.0, 3)
            worktree_path = str(warm_slot.worktree_path)
            worktree_pool_hit = bool(getattr(warm_slot, "worktree_pool_hit", False))
            session_shell_hit = bool(getattr(warm_slot, "session_shell_hit", False))
            validate_conversation_id(
                warm_slot.conversation_id,
                source="session_pool",
                allow_synthetic=False,
            )

        if dispatch_fn is not None:
            t_disp0 = time.perf_counter()
            base_cid = str(warm_slot.conversation_id) if warm_slot is not None else ""
            disp_res = dispatch_fn(base_cid, worktree_path, prompt)
            dispatch_ms = round((time.perf_counter() - t_disp0) * 1000.0, 3)
            if isinstance(disp_res, dict):
                try:
                    raw_rpc_ms = float(disp_res.get("rpc_ms", 0.0) or 0.0)
                except (TypeError, ValueError):
                    raw_rpc_ms = 0.0
                rpc_ms = round(raw_rpc_ms, 3) if math.isfinite(raw_rpc_ms) and raw_rpc_ms >= 0.0 else 0.0
                cand_cid = str(disp_res.get("conversation_id") or base_cid)
                worktree_path = str(disp_res.get("worktree_path") or worktree_path)
            else:
                rpc_ms = 0.0
                cand_cid = base_cid
            conversation_id = validate_conversation_id(
                cand_cid,
                source="dispatch_fn",
                allow_synthetic=False,
            )
            if rpc_ms <= 0.0:
                conversation_id, rpc_ms = _call_create_conversation_rpc(
                    slot=slot,
                    title=title,
                    prompt=prompt,
                    repo_root=resolved_root,
                    rpc_url=rpc_url,
                    csrf_token=csrf_token,
                    project_id=eff_project_id,
                    model=model,
                    tags=tags,
                    timeout_s=timeout_s,
                )
        else:
            t_disp0 = time.perf_counter()
            conversation_id, rpc_ms = _call_create_conversation_rpc(
                slot=slot,
                title=title,
                prompt=prompt,
                repo_root=resolved_root,
                rpc_url=rpc_url,
                csrf_token=csrf_token,
                project_id=eff_project_id,
                model=model,
                tags=tags,
                timeout_s=timeout_s,
            )
            dispatch_ms = round((time.perf_counter() - t_disp0) * 1000.0, 3)

    eq = enrichment_queue if enrichment_queue is not None else _get_default_enrichment_queue()
    callbacks = (
        list(enrichment_callbacks)
        if enrichment_callbacks is not None
        else list(DEFAULT_ENRICHMENT_TASKS)
    )
    enrichment_payload: dict[str, Any] = {
        "slot": slot,
        "title": title,
        "prompt": prompt,
        "conversation_id": conversation_id,
        "worktree_path": worktree_path,
        "repo_root": str(resolved_root),
        "branch_name": branch_name or "",
        "project_id": eff_project_id,
    }
    async_enrichment_queued = eq.enqueue(enrichment_payload, callbacks=callbacks)
    total_wall_ms = round((time.perf_counter() - t_total0) * 1000.0, 3)

    return FastSpawnReceipt(
        cold_start_ms=cold_start_ms,
        daemon_hit=False,
        worktree_pool_hit=worktree_pool_hit,
        session_shell_hit=session_shell_hit,
        pool_claim_ms=pool_claim_ms,
        dispatch_ms=dispatch_ms,
        rpc_ms=rpc_ms,
        total_wall_ms=total_wall_ms,
        async_enrichment_queued=async_enrichment_queued,
        conversation_id=conversation_id,
        worktree_path=worktree_path,
        slot=slot,
        s0_backend=s0_backend,
        s0_latency_us=s0_latency_us,
        s0_dispatch_target=s0_dispatch_target,
    )


_PROJECT_ID_KEYS = ("project_id", "projectId", "antigravity_project_id")
_NESTED_PROJECT_ID_KEYS = ("meta", "metadata", "context", "parent", "routing", "pcp")
_PARENT_CID_KEYS = ("parent_cid", "parent_conversation_id", "parentConversationId", "parentCid")
_SENTINEL_PROJECT_IDS = frozenset({"outside-of-project"})


def _normalize_project_id(value: Any) -> str:
    """Return a trimmed ``project_id``, or ``""`` for empty/sentinel values."""
    val = str(value or "").strip()
    if not val or val.lower() in _SENTINEL_PROJECT_IDS:
        return ""
    return val


def _extract_project_id_from_mapping(
    data: Mapping[str, Any],
    *,
    _seen: set[int] | None = None,
) -> str:
    """Extract a non-sentinel ``project_id`` from top-level or nested metadata dicts."""
    seen = _seen if _seen is not None else set()
    obj_id = id(data)
    if obj_id in seen:
        return ""
    seen.add(obj_id)
    for key in _PROJECT_ID_KEYS:
        val = _normalize_project_id(data.get(key))
        if val:
            return val
    for nested_key in _NESTED_PROJECT_ID_KEYS:
        nested = data.get(nested_key)
        if isinstance(nested, Mapping):
            val = _extract_project_id_from_mapping(nested, _seen=seen)
            if val:
                return val
    return ""


def _extract_parent_cid_from_mapping(
    data: Mapping[str, Any],
    *,
    _seen: set[int] | None = None,
) -> str:
    """Extract a parent conversation ID from top-level or nested metadata dicts."""
    seen = _seen if _seen is not None else set()
    obj_id = id(data)
    if obj_id in seen:
        return ""
    seen.add(obj_id)
    for key in _PARENT_CID_KEYS:
        val = str(data.get(key) or "").strip()
        if val:
            return val
    for nested_key in _NESTED_PROJECT_ID_KEYS:
        nested = data.get(nested_key)
        if isinstance(nested, Mapping):
            val = _extract_parent_cid_from_mapping(nested, _seen=seen)
            if val:
                return val
    return ""


def _resolve_main_repo_root(repo_root: Path | None) -> Path | None:
    """If ``repo_root`` is a linked git worktree, return its main repository root."""
    if repo_root is None:
        return None
    git_marker = repo_root / ".git"
    if not git_marker.is_file():
        return None
    try:
        first_line = git_marker.read_text(encoding="utf-8-sig").strip().splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    if not first_line.lower().startswith("gitdir:"):
        return None
    raw_gitdir = first_line.split(":", 1)[1].strip()
    if not raw_gitdir:
        return None
    gitdir = Path(raw_gitdir)
    if not gitdir.is_absolute():
        gitdir = (repo_root / gitdir).resolve()
    commondir_file = gitdir / "commondir"
    if commondir_file.is_file():
        try:
            raw_common = commondir_file.read_text(encoding="utf-8-sig").strip()
        except OSError:
            raw_common = ""
        if raw_common:
            common_path = Path(raw_common)
            if not common_path.is_absolute():
                common_path = (gitdir / common_path).resolve()
            if common_path.name == ".git":
                return common_path.parent
    if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
        return gitdir.parent.parent.parent
    return None


def _extract_project_id_from_parent_card(
    parent_cid: str,
    *,
    repo_root: Path | None = None,
    ob: Any = None,
    shifts_dir: str = "",
) -> str:
    """Resolve ``project_id`` from a parent conversation shift card if present."""
    cid = str(parent_cid or "").strip()
    if not cid or cid.lower() == "human":
        return ""
    main_repo_root = _resolve_main_repo_root(repo_root)
    search_dirs: list[Path] = []
    if shifts_dir:
        search_dirs.append(Path(shifts_dir))
    for root in (repo_root, main_repo_root):
        if root is None:
            continue
        if ob is not None and hasattr(ob, "pcp_engine") and hasattr(ob.pcp_engine, "resolve_shifts_dir"):
            try:
                resolved = ob.pcp_engine.resolve_shifts_dir(
                    ws_root=root,
                    explicit_shifts_dir=shifts_dir or None,
                )
                if resolved:
                    search_dirs.append(Path(resolved))
            except (OSError, ValueError, TypeError, AttributeError):
                # Shift dir resolver unavailable; continue with standard .ops/shifts fallback.
                pass
        search_dirs.append(root / ".ops" / "shifts")

    from fractalpus.bus.self_cleaning_lease import (
        active_shift_card_path,
        archive_shift_card_path,
    )

    deduped_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for sdir in search_dirs:
        norm_dir = sdir.resolve() if sdir.exists() else sdir
        if norm_dir in seen_dirs:
            continue
        seen_dirs.add(norm_dir)
        deduped_dirs.append(sdir)

    visited_cids: set[str] = set()
    current_cid = cid
    while current_cid and current_cid.lower() != "human" and current_cid not in visited_cids:
        visited_cids.add(current_cid)
        next_parent_cid = ""
        for sdir in deduped_dirs:
            for card_path in (
                active_shift_card_path(sdir, current_cid),
                archive_shift_card_path(sdir, current_cid),
            ):
                if not card_path.is_file():
                    continue
                try:
                    data = json.loads(card_path.read_text(encoding="utf-8-sig"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(data, Mapping):
                    val = _extract_project_id_from_mapping(data)
                    if val:
                        return val
                    if not next_parent_cid:
                        next_parent_cid = _extract_parent_cid_from_mapping(data)
        current_cid = next_parent_cid
    return ""


def _resolve_fast_spawn_project_id(
    explicit: str = "",
    *,
    ob: Any = None,
    repo_root: Path | None = None,
    parent_cid: str = "",
    manifest: Mapping[str, Any] | None = None,
    shifts_dir: str = "",
) -> str:
    """Resolve ``project_id`` from explicit arg, manifest, parent card, env, or repo config."""
    cand = _normalize_project_id(explicit)
    if cand:
        return cand
    if isinstance(manifest, Mapping):
        val = _extract_project_id_from_mapping(manifest)
        if val:
            return val
    eff_parent = str(parent_cid or "").strip()
    if not eff_parent and ob is not None and hasattr(ob, "_resolve_env_parent_cid"):
        try:
            eff_parent = str(ob._resolve_env_parent_cid() or "").strip()
        except (AttributeError, OSError, ValueError, TypeError):
            # Parent CID env resolver unavailable; proceed with other project_id sources.
            eff_parent = ""
    if eff_parent:
        parent_pid = _extract_project_id_from_parent_card(
            eff_parent,
            repo_root=repo_root,
            ob=ob,
            shifts_dir=shifts_dir,
        )
        if parent_pid:
            return parent_pid
    main_repo_root = _resolve_main_repo_root(repo_root)
    candidate_roots: list[Path | None] = (
        [r for r in (repo_root, main_repo_root) if r is not None]
        if repo_root is not None
        else [None]
    )
    if ob is not None and hasattr(ob, "resolve_project_id"):
        for root in candidate_roots:
            try:
                resolved = _normalize_project_id(
                    ob.resolve_project_id(
                        "",
                        manifest=dict(manifest) if isinstance(manifest, Mapping) else None,
                        cwd=root,
                    )
                )
                if resolved:
                    return resolved
            except (AttributeError, OSError, ValueError, TypeError):
                # Bus project_id resolver failed; continue to env and repo config lookup.
                pass
    env_pid = _normalize_project_id(os.environ.get("ANTIGRAVITY_PROJECT_ID", ""))
    if env_pid:
        return env_pid
    try:
        from fractalpus.config_loader import load_config

        for root in candidate_roots:
            cfg = load_config(root)
            if isinstance(cfg, Mapping):
                for key in ("antigravity_project_id", "project_id"):
                    val = _normalize_project_id(cfg.get(key))
                    if val:
                        return val
    except (ImportError, OSError, ValueError, TypeError):
        # Repo config lookup failed; return empty string so caller uses default handling.
        pass
    return ""


def _resolve_fast_spawn_default_model(
    args: Any,
    *,
    ob: Any = None,
    pcp_level: str,
    pcp_role: str,
    repo_root: Path | None,
) -> str:
    """Resolve the effective model slug when omitted on fast-spawn launches."""
    explicit = str(getattr(args, "model", "") or "").strip()
    if explicit:
        return explicit
    if ob is not None and hasattr(ob, "route_model_for_role"):
        try:
            routed = str(
                ob.route_model_for_role(pcp_level, pcp_role, explicit="", cwd=repo_root) or ""
            ).strip()
            if routed:
                return routed
        except (AttributeError, OSError, ValueError, TypeError, KeyError):
            # Bus model router unavailable; fall back to config_loader.resolve_model.
            pass
    try:
        from fractalpus.config_loader import (
            MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
            load_config,
            resolve_model,
        )

        cfg = load_config(repo_root)
        tier = str(pcp_level or "").strip().lower()
        tier_key = {
            "l0": "l0",
            "l1": "l1",
            "l2": "l2",
            "l3": "l3",
            "worker": "worker",
        }.get(tier, "worker")
        resolved = str(resolve_model(tier_key, cfg=cfg) or "").strip()
        if resolved:
            return resolved
        return MODEL_SLUG_GEMINI_HELIUM_MEDIUM
    except (ImportError, OSError, ValueError, TypeError, KeyError):
        # Model config lookup failed; return empty string so caller leaves model unset.
        return ""


def _resolve_fast_spawn_level_and_role(args: Any, *, ob: Any = None) -> tuple[str, str]:
    """Resolve ``(level, role)`` for fast-spawn prompt enrichment and model routing."""
    slot = str(getattr(args, "slot", "") or "").strip()
    title = str(getattr(args, "title", "") or "").strip()
    raw_tags = getattr(args, "tags", "") or ""
    if isinstance(raw_tags, str):
        tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    else:
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    is_sniper = bool(getattr(args, "sniper", False))

    inferred_lvl, inferred_role = "L3", "builder"
    if ob is not None and hasattr(ob, "_infer_level_and_role"):
        try:
            inferred_lvl, inferred_role = ob._infer_level_and_role(
                slot=slot, tags=tags, title=title
            )
        except (AttributeError, ValueError, TypeError):
            # Level/role inference unavailable; retain safe L3/builder defaults.
            pass

    raw_level = str(getattr(args, "level", "") or "").strip() or (
        "L3" if is_sniper else str(inferred_lvl or "L3")
    )
    raw_role = str(getattr(args, "role", "") or "").strip() or (
        "builder" if is_sniper else str(inferred_role or "builder")
    )
    if ob is not None and hasattr(ob, "normalize_bus_level") and hasattr(ob, "_format_level_display"):
        try:
            raw_level = ob._format_level_display(ob.normalize_bus_level(raw_level))
        except (AttributeError, ValueError, TypeError):
            # Level normalization unavailable; retain raw level value.
            pass
    if ob is not None and hasattr(ob, "normalize_composable_role"):
        try:
            raw_role = ob.normalize_composable_role(raw_role)
        except (AttributeError, ValueError, TypeError):
            # Role normalization unavailable; retain raw role value.
            pass
    return raw_level, raw_role


def handle_launch_one_fast_spawn(args: Any, *, ob: Any = None) -> int:
    """Bridge ``launch-one --fast-spawn`` / ``FRACTALPUS_FAST_SPAWN=1`` to ``fast_spawn``."""
    slot = str(getattr(args, "slot", "") or "").strip()
    title = str(getattr(args, "title", "") or "").strip()
    repo_root_raw = str(getattr(args, "repo_root", "") or "").strip()
    repo_root = Path(repo_root_raw) if repo_root_raw else None
    brief_file = str(getattr(args, "brief_file", "") or "").strip()
    prompt = ""
    if brief_file:
        bf_path = Path(brief_file)
        if bf_path.is_file():
            try:
                prompt = bf_path.read_text(encoding="utf-8")
            except OSError:
                prompt = ""
    pcp_level, pcp_role = _resolve_fast_spawn_level_and_role(args, ob=ob)
    if bool(getattr(args, "auto_role_layer", False)) and ob is not None and hasattr(ob, "build_dry_role_prompt"):
        prompt = ob.build_dry_role_prompt(prompt, level=pcp_level, role=pcp_role)
    branch_name = str(getattr(args, "branch_name", "") or "").strip() or None
    state_path = str(getattr(args, "daemon_state", "") or "").strip() or None
    rpc_url = str(getattr(args, "rpc_url", "") or "").strip() or None
    model = _resolve_fast_spawn_default_model(
        args,
        ob=ob,
        pcp_level=pcp_level,
        pcp_role=pcp_role,
        repo_root=repo_root,
    )
    parent_cid = str(
        getattr(args, "parent_cid", "")
        or getattr(args, "parent_conversation_id", "")
        or ""
    ).strip()
    shifts_dir = str(getattr(args, "shifts_dir", "") or "").strip()
    project_id = _resolve_fast_spawn_project_id(
        str(getattr(args, "project_id", "") or ""),
        ob=ob,
        repo_root=repo_root,
        parent_cid=parent_cid,
        shifts_dir=shifts_dir,
    )
    allow_synthetic = bool(getattr(args, "allow_synthetic", False))
    dry_run = bool(getattr(args, "dry_run", False))
    try:
        receipt = fast_spawn(
            slot=slot,
            title=title,
            prompt=prompt,
            repo_root=repo_root,
            branch_name=branch_name,
            use_daemon=True,
            state_path=state_path,
            rpc_url=rpc_url,
            project_id=project_id,
            model=model,
            allow_synthetic=allow_synthetic,
            dry_run=dry_run,
        )
    except FastSpawnError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "fast_spawn_fail_closed",
                    "message": str(exc),
                    "slot": slot,
                }
            ),
            file=sys.stderr,
            flush=True,
        )
        return 1
    print(json.dumps(receipt.to_dict()), flush=True)
    return 0
