"""Fast-spawn orchestration, receipt schema, and non-blocking async enrichment queue."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import threading
import time
from typing import Any, Callable

__all__ = [
    "AsyncEnrichmentQueue",
    "DEFAULT_ENRICHMENT_TASKS",
    "FastSpawnReceipt",
    "fast_spawn",
    "handle_launch_one_fast_spawn",
    "is_fast_spawn_enabled",
]

_FAST_SPAWN_FALSE_VALUES = frozenset({"0", "false", "no", "off"})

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
                        except Exception:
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
    except Exception as exc:
        return {"task": "scar_formatting", "ok": False, "error": str(exc)}


def _enrich_capability_hints(payload: dict[str, Any]) -> dict[str, Any]:
    """Fail-open async enrichment: resolve capability hints off the critical path."""
    try:
        repo_root = str(payload.get("repo_root") or "")
        return {"task": "capability_hints", "ok": True, "repo_root": repo_root}
    except Exception as exc:
        return {"task": "capability_hints", "ok": False, "error": str(exc)}


def _enrich_gh_label_sync(payload: dict[str, Any]) -> dict[str, Any]:
    """Fail-open async enrichment: defer GitHub label sync off the critical path."""
    try:
        slot = str(payload.get("slot") or "")
        return {"task": "gh_label_sync", "ok": True, "slot": slot, "deferred": True}
    except Exception as exc:
        return {"task": "gh_label_sync", "ok": False, "error": str(exc)}


def is_fast_spawn_enabled(args: Any = None, *, env: Mapping[str, str] | None = None) -> bool:
    """Return True unless disabled via ``--no-fast-spawn`` or ``FRACTALPUS_FAST_SPAWN``."""
    if args is not None:
        if bool(getattr(args, "no_fast_spawn", False)):
            return False
        if getattr(args, "fast_spawn", None) is False:
            return False
    source_env = os.environ if env is None else env
    raw = source_env.get("FRACTALPUS_FAST_SPAWN")
    if raw is not None and str(raw).strip().lower() in _FAST_SPAWN_FALSE_VALUES:
        return False
    return True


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
        tmp_path = out_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(card, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, out_path)
        return {"task": "shift_card_telemetry", "ok": True, "written": True, "path": str(out_path)}
    except Exception as exc:
        return {"task": "shift_card_telemetry", "ok": False, "error": str(exc)}


DEFAULT_ENRICHMENT_TASKS: tuple[Callable[[dict[str, Any]], dict[str, Any]], ...] = (
    _enrich_scar_formatting,
    _enrich_capability_hints,
    _enrich_gh_label_sync,
    _enrich_shift_card_telemetry,
)


def _default_thin_dispatch(conversation_id: str, worktree_path: str, prompt: str) -> dict[str, Any]:
    """Minimal local dispatch when no remote RPC dispatcher is injected."""
    return {
        "ok": True,
        "conversation_id": conversation_id,
        "worktree_path": worktree_path,
        "prompt_len": len(prompt),
        "rpc_ms": 0.0,
    }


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
) -> FastSpawnReceipt:
    """Spawn a slot via the resident bus daemon or local warm pool with async enrichment."""
    t_total0 = time.perf_counter()
    resolved_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()

    if use_daemon:
        try:
            from fractalpus.bus.daemon import is_daemon_alive, send_daemon_request

            if is_daemon_alive(state_path=state_path, repo_root=resolved_root):
                resp = send_daemon_request(
                    "fast_spawn",
                    {
                        "slot": slot,
                        "title": title,
                        "prompt": prompt,
                        "branch_name": branch_name,
                    },
                    state_path=state_path,
                    repo_root=resolved_root,
                    timeout_s=timeout_s,
                )
                if isinstance(resp, dict) and resp.get("ok") and isinstance(resp.get("receipt"), dict):
                    return FastSpawnReceipt(**resp["receipt"])
        except Exception:
            pass

    cold_start_ms = 0.0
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
    }
    async_enrichment_queued = eq.enqueue(enrichment_payload, callbacks=callbacks)
    total_wall_ms = round((time.perf_counter() - t_total0) * 1000.0, 3)

    return FastSpawnReceipt(
        cold_start_ms=cold_start_ms,
        daemon_hit=False,
        worktree_pool_hit=bool(getattr(warm_slot, "worktree_pool_hit", False)),
        session_shell_hit=bool(getattr(warm_slot, "session_shell_hit", False)),
        pool_claim_ms=pool_claim_ms,
        dispatch_ms=dispatch_ms,
        rpc_ms=rpc_ms,
        total_wall_ms=total_wall_ms,
        async_enrichment_queued=async_enrichment_queued,
        conversation_id=conversation_id,
        worktree_path=worktree_path,
        slot=slot,
    )


def handle_launch_one_fast_spawn(args: Any, *, ob: Any = None) -> int:
    """Bridge ``launch-one --fast-spawn`` / ``FRACTALPUS_FAST_SPAWN=1`` to ``fast_spawn``."""
    _ = ob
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
    branch_name = str(getattr(args, "branch_name", "") or "").strip() or None
    state_path = str(getattr(args, "daemon_state", "") or "").strip() or None
    receipt = fast_spawn(
        slot=slot,
        title=title,
        prompt=prompt,
        repo_root=repo_root,
        branch_name=branch_name,
        use_daemon=True,
        state_path=state_path,
    )
    print(json.dumps(receipt.to_dict()), flush=True)
    return 0
