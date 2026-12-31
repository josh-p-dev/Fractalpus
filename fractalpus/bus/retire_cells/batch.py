"""Batch conversation retirement orchestration."""
from __future__ import annotations

import os
import threading
from collections.abc import Callable, Sequence
from typing import Any

from fractalpus.bus.retire_cells.targets import _is_root_retired


def execute_batch_retire(
    batch_cids: Sequence[str],
    *,
    retire_one_fn: Callable[[str], dict[str, Any]],
    parallel_retire_fn: Callable[..., list[Any]] | None = None,
    post_retire_fn: Callable[[list[str]], dict[str, Any]] | None = None,
    reap_orphans_fn: Callable[[], None] | None = None,
    archive: bool = True,
    recursive: bool = True,
    dry_run: bool = False,
    skip_auto_reap: bool = False,
    skip_worktree_cleanup: bool = False,
) -> tuple[dict[str, Any], int]:
    """Execute batch retirement over ``batch_cids`` with honest partial-failure reporting."""
    requested = list(batch_cids)

    if dry_run:
        planned = [
            {
                "conversation_id": cid,
                "dry_run": True,
                "planned_archive": archive,
                "planned_recursive": recursive,
            }
            for cid in requested
        ]
        post_retire = (
            post_retire_fn([])
            if callable(post_retire_fn)
            else {"ok": True, "skipped": "dry_run"}
        )
        payload: dict[str, Any] = {
            "batch": True,
            "dry_run": True,
            "requested_cids": requested,
            "planned": planned,
            "retired": [],
            "errors": [],
            "retired_count": 0,
            "error_count": 0,
            "summary": {
                "requested": len(requested),
                "planned": len(planned),
                "retired": 0,
                "failed": 0,
                "all_succeeded": True,
                "dry_run": True,
                "archive": archive,
                "recursive": recursive,
                "reap_orphans": bool(archive and not skip_auto_reap),
                "worktree_cleanup": not skip_worktree_cleanup,
            },
            "post_retire": post_retire,
        }
        return payload, 0

    retired_entries: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    retired_cids: list[str] = []

    def _record_result(l_cid: str, res: Any) -> None:
        confirmed, reason = _is_root_retired(l_cid, res)
        if not confirmed:
            err_entry: dict[str, Any] = {
                "conversation_id": l_cid,
                "error": reason,
            }
            if isinstance(res, dict):
                if res.get("skipped_shift_successors"):
                    err_entry["skipped_shift_successors"] = res["skipped_shift_successors"]
                if res.get("status"):
                    err_entry["status"] = res["status"]
            errors.append(err_entry)
            return
        retired_entries.append(
            {"conversation_id": l_cid, "ok": True, "result": res}
        )
        retired_cids.append(l_cid)
        if isinstance(res, dict) and res.get("descendant_errors"):
            errors.append(
                {
                    "conversation_id": l_cid,
                    "error": "descendant_retire_errors",
                    "descendant_errors": res["descendant_errors"],
                }
            )

    if parallel_retire_fn is not None and len(requested) > 1 and not recursive:
        lock = threading.Lock()
        in_flight: dict[str, threading.Event] = {}
        worker_outcomes: dict[str, tuple[bool, Any]] = {}

        def _guarded_retire_one(l_cid: str) -> dict[str, Any]:
            with lock:
                if l_cid in in_flight:
                    raise RuntimeError(f"retire_already_in_flight: {l_cid}")
                ev = threading.Event()
                in_flight[l_cid] = ev
            try:
                val = retire_one_fn(l_cid)
            except Exception as exc:
                with lock:
                    worker_outcomes[l_cid] = (False, f"{type(exc).__name__}: {exc}")
                raise
            else:
                with lock:
                    worker_outcomes[l_cid] = (True, val)
                return val
            finally:
                ev.set()

        rpc_results = parallel_retire_fn(
            requested,
            _guarded_retire_one,
            max_workers=max(1, min(len(requested), max(1, (os.cpu_count() or 1) * 2))),
            timeout_s=30.0,
            retries=0,
            retry_backoff_s=0.0,
        )
        # Drain every in-flight mutation thread before running hooks or cleanup.
        with lock:
            pending_events = list(in_flight.values())
        for ev in pending_events:
            ev.wait()
        with lock:
            settled_outcomes = dict(worker_outcomes)

        seen_items: set[str] = set()
        for r in rpc_results:
            l_cid = str(getattr(r, "item", "") or "")
            seen_items.add(l_cid)
            if l_cid in settled_outcomes:
                ok_val, payload_val = settled_outcomes[l_cid]
                if ok_val:
                    _record_result(l_cid, payload_val)
                else:
                    errors.append({"conversation_id": l_cid, "error": str(payload_val)})
            elif getattr(r, "ok", False):
                _record_result(l_cid, getattr(r, "value", None))
            else:
                errors.append(
                    {
                        "conversation_id": l_cid,
                        "error": str(getattr(r, "error", None) or "retire_failed"),
                    }
                )
        for l_cid in requested:
            if l_cid not in seen_items:
                if l_cid in settled_outcomes:
                    ok_val, payload_val = settled_outcomes[l_cid]
                    if ok_val:
                        _record_result(l_cid, payload_val)
                    else:
                        errors.append({"conversation_id": l_cid, "error": str(payload_val)})
                else:
                    errors.append({"conversation_id": l_cid, "error": "retire_missing_result"})
    else:
        for l_cid in requested:
            try:
                res = retire_one_fn(l_cid)
                _record_result(l_cid, res)
            except Exception as exc:
                errors.append(
                    {
                        "conversation_id": l_cid,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

    if retired_cids:
        post_retire = (
            post_retire_fn(retired_cids)
            if callable(post_retire_fn)
            else {"ok": True, "retired_count": len(retired_cids)}
        )
        if archive and not skip_auto_reap and callable(reap_orphans_fn):
            def _reap_bg() -> None:
                try:
                    reap_orphans_fn()
                except Exception:
                    pass

            threading.Thread(
                target=_reap_bg,
                name="bus-retire-reap-orphans",
                daemon=True,
            ).start()
    else:
        post_retire = {"ok": True, "skipped": "no_retirements", "retired_count": 0}

    payload = {
        "batch": True,
        "dry_run": False,
        "requested_cids": requested,
        "retired": retired_entries,
        "errors": errors,
        "retired_count": len(retired_cids),
        "error_count": len(errors),
        "summary": {
            "requested": len(requested),
            "retired": len(retired_cids),
            "failed": len(errors),
            "all_succeeded": len(errors) == 0,
            "archive": archive,
            "recursive": recursive,
            "reap_orphans": bool(archive and not skip_auto_reap and retired_cids),
            "worktree_cleanup": bool(not skip_worktree_cleanup and retired_cids),
        },
        "post_retire": post_retire,
    }
    return payload, (1 if errors else 0)
