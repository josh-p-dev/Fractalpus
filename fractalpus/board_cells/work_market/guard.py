"""TTL fencing, glob-collision poach guard, HEAD-SHA merge gate, and ``WorkMarketEngine``."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fractalpus.board_cells.work_market import ledger as _L
from fractalpus.board_cells.work_market import portal as _P
from fractalpus.board_cells.work_market.ledger import WorkMarketError


class WorkMarketEngine:
    """Append-only hash-chained Work Market engine with TTL fencing & HEAD-SHA merge gate."""

    def __init__(self, log_path: str | Path | None = None) -> None:
        self.log_path: Path = (
            Path(log_path) if log_path is not None else _L.resolve_default_log_path()
        )

    @property
    def portal_backend(self) -> str:
        """Report current portal backend provenance (``native`` or ``python_parity_fallback``)."""
        probe = _P.dispatch_native_board_ship("status", [], timeout_seconds=5.0)
        return "native" if probe["ok"] else "python_parity_fallback"

    def _load_state(
        self, *, verify: bool = True
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        events = _L.read_events(self.log_path, verify=verify)
        return events, _P.replay_events(events)

    def _append_new_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        state: dict[str, Any],
        timestamp: datetime,
    ) -> dict[str, Any]:
        if event_type not in _L._EVENT_TYPE_SET:
            raise WorkMarketError(
                f"Unknown event type: {event_type!r}.", reason_code="UNKNOWN_EVENT_TYPE"
            )
        event_without_hash: dict[str, Any] = {
            "seq": int(state["head_seq"]) + 1,
            "event_type": event_type,
            "timestamp_utc": _L._format_utc(timestamp),
            "prev_hash": str(state["head_hash"]),
            "payload": payload,
        }
        event = {
            **event_without_hash,
            "event_hash": _L.compute_event_hash(event_without_hash),
        }
        _L.append_event(self.log_path, event)
        return event

    def _is_lease_expired(self, lease: dict[str, Any], at_time: datetime) -> bool:
        return at_time >= _L._parse_utc(str(lease["expires_at"]))

    def _require_mutable_task(
        self, state: dict[str, Any], task_id: str
    ) -> dict[str, Any]:
        task = state["tasks"].get(task_id)
        if task is None:
            raise WorkMarketError(
                f"Task {task_id!r} not found.",
                reason_code="TASK_NOT_FOUND",
                detail={"task_id": task_id},
            )
        if task["status"] == "MERGED":
            raise WorkMarketError(
                f"Task {task_id!r} is already MERGED.",
                reason_code="TASK_ALREADY_MERGED",
                detail={"task_id": task_id},
            )
        return task

    def _require_positive_fencing_token(self, fencing_token: int) -> None:
        if (
            isinstance(fencing_token, bool)
            or not isinstance(fencing_token, int)
            or fencing_token <= 0
        ):
            raise WorkMarketError(
                f"fencing_token must be a positive integer, got {fencing_token!r}.",
                reason_code="STALE_FENCING_TOKEN",
            )

    def post_task(
        self,
        task_id: str,
        title: str,
        owned_globs: list[str] | tuple[str, ...] | set[str],
        *,
        description: str = "",
        priority: int | float = 0,
        metadata: dict[str, Any] | None = None,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        tid = _L._require_non_empty_str(task_id, "task_id")
        clean_title = _L._require_non_empty_str(title, "title")
        norm_globs = _L.normalize_glob_list(owned_globs)
        clean_priority = _L._normalize_finite_number(priority, "priority")
        ts = _L._utc_now(now)

        with _L._log_file_lock(self.log_path):
            _, state = self._load_state(verify=True)
            if tid in state["tasks"]:
                raise WorkMarketError(
                    f"Task {tid!r} already exists.",
                    reason_code="DUPLICATE_TASK",
                    detail={"task_id": tid},
                )
            payload = {
                "task_id": tid,
                "title": clean_title,
                "owned_globs": norm_globs,
                "description": str(description or ""),
                "priority": clean_priority,
                "metadata": dict(metadata or {}),
            }
            return self._append_new_event(
                _L.EVENT_TASK_POSTED, payload, state=state, timestamp=ts
            )

    def submit_bid(
        self,
        task_id: str,
        worker_id: str,
        bid_score: float | int,
        *,
        metadata: dict[str, Any] | None = None,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        tid = _L._require_non_empty_str(task_id, "task_id")
        wid = _L._require_non_empty_str(worker_id, "worker_id")
        clean_score = _L._normalize_finite_number(
            bid_score, "bid_score", reason_code="INVALID_BID_SCORE"
        )
        ts = _L._utc_now(now)
        with _L._log_file_lock(self.log_path):
            _, state = self._load_state(verify=True)
            self._require_mutable_task(state, tid)
            payload = {
                "task_id": tid,
                "worker_id": wid,
                "bid_score": clean_score,
                "metadata": dict(metadata or {}),
            }
            return self._append_new_event(
                _L.EVENT_BID_SUBMITTED, payload, state=state, timestamp=ts
            )

    def _reap_expired_leases_unlocked(
        self, state: dict[str, Any], ts: datetime
    ) -> list[dict[str, Any]]:
        reaped: list[dict[str, Any]] = []
        for task_id in sorted(list(state["active_leases"].keys())):
            lease = state["active_leases"][task_id]
            if self._is_lease_expired(lease, ts):
                payload = {
                    "task_id": task_id,
                    "worker_id": lease["worker_id"],
                    "fencing_token": int(lease["fencing_token"]),
                    "expired_at": lease["expires_at"],
                }
                event = self._append_new_event(
                    _L.EVENT_LEASE_EXPIRED_REQUEUED, payload, state=state, timestamp=ts
                )
                state["head_seq"] = event["seq"]
                state["head_hash"] = event["event_hash"]
                state["active_leases"].pop(task_id, None)
                state["verified_head_shas"].pop(task_id, None)
                if (
                    task_id in state["tasks"]
                    and state["tasks"][task_id]["status"] != "MERGED"
                ):
                    state["tasks"][task_id]["status"] = "OPEN"
                    state["tasks"][task_id]["active_worker_id"] = None
                    state["tasks"][task_id]["current_fencing_token"] = None
                reaped.append(event)
        return reaped

    def reap_expired_leases(
        self, *, now: datetime | str | None = None
    ) -> list[dict[str, Any]]:
        """Emit ``LEASE_EXPIRED_REQUEUED`` for every active lease expired at ``now``."""
        ts = _L._utc_now(now)
        with _L._log_file_lock(self.log_path):
            _, state = self._load_state(verify=True)
            return self._reap_expired_leases_unlocked(state, ts)

    def claim_task(
        self,
        task_id: str,
        worker_id: str,
        *,
        ttl_seconds: float = 300.0,
        bid_score: float | int | None = None,
        metadata: dict[str, Any] | None = None,
        now: datetime | str | None = None,
        reap_expired: bool = True,
    ) -> dict[str, Any]:
        tid = _L._require_non_empty_str(task_id, "task_id")
        wid = _L._require_non_empty_str(worker_id, "worker_id")
        ttl = _L._normalize_ttl_seconds(ttl_seconds)
        clean_bid_score = (
            _L._normalize_finite_number(
                bid_score, "bid_score", reason_code="INVALID_BID_SCORE"
            )
            if bid_score is not None
            else None
        )
        ts = _L._utc_now(now)

        with _L._log_file_lock(self.log_path):
            _, state = self._load_state(verify=True)
            if reap_expired:
                self._reap_expired_leases_unlocked(state, ts)

            task = self._require_mutable_task(state, tid)
            existing = state["active_leases"].get(tid)
            if existing is not None:
                is_expired = self._is_lease_expired(existing, ts)
                raise WorkMarketError(
                    f"POACH_REJECTED: Task {tid!r} already has active lease held by {existing['worker_id']!r} "
                    f"(fencing_token={existing['fencing_token']}"
                    f"{', expired_unreaped=True' if is_expired else ''}).",
                    reason_code="GLOB_COLLISION",
                    detail={
                        "poach_rejected": True,
                        "task_id": tid,
                        "holder": existing["worker_id"],
                        "fencing_token": existing["fencing_token"],
                        "expired_unreaped": is_expired,
                    },
                )

            task_globs = list(task["owned_globs"])
            portal_backends: set[str] = set()
            for other_tid in sorted(state["active_leases"].keys()):
                if other_tid == tid:
                    continue
                other_lease = state["active_leases"][other_tid]
                is_other_expired = self._is_lease_expired(other_lease, ts)
                for ga in task_globs:
                    for gb in other_lease["owned_globs"]:
                        check = _P.check_glob_overlap_portal(ga, gb)
                        portal_backends.add(check["backend"])
                        if check["overlaps"]:
                            raise WorkMarketError(
                                f"POACH_REJECTED: Glob collision between task {tid!r} ({ga}) and "
                                f"active lease on task {other_tid!r} ({gb}, holder={other_lease['worker_id']!r}"
                                f"{', expired_unreaped=True' if is_other_expired else ''}).",
                                reason_code="GLOB_COLLISION",
                                detail={
                                    "poach_rejected": True,
                                    "task_id": tid,
                                    "glob_a": ga,
                                    "conflicting_task_id": other_tid,
                                    "glob_b": gb,
                                    "holder": other_lease["worker_id"],
                                    "backend": check["backend"],
                                    "expired_unreaped": is_other_expired,
                                },
                            )

            bid_event: dict[str, Any] | None = None
            if clean_bid_score is not None:
                bid_payload = {
                    "task_id": tid,
                    "worker_id": wid,
                    "bid_score": clean_bid_score,
                    "metadata": dict(metadata or {}),
                }
                bid_event = self._append_new_event(
                    _L.EVENT_BID_SUBMITTED, bid_payload, state=state, timestamp=ts
                )
                state["head_seq"] = bid_event["seq"]
                state["head_hash"] = bid_event["event_hash"]

            new_token = int(state["fencing_counter"]) + 1
            expires_at = _L._format_utc(ts + timedelta(seconds=ttl))
            lease_payload = {
                "task_id": tid,
                "worker_id": wid,
                "fencing_token": new_token,
                "owned_globs": task_globs,
                "ttl_seconds": ttl,
                "expires_at": expires_at,
            }
            lease_event = self._append_new_event(
                _L.EVENT_LEASE_GRANTED, lease_payload, state=state, timestamp=ts
            )
            backend_used = (
                "native" if portal_backends == {"native"} else "python_parity_fallback"
            )
            return {
                **lease_event,
                "fencing_token": new_token,
                "expires_at": expires_at,
                "backend": backend_used,
                "bid_event": bid_event,
            }

    def heartbeat_lease(
        self,
        task_id: str,
        *,
        fencing_token: int,
        worker_id: str | None = None,
        ttl_seconds: float | None = None,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        tid = _L._require_non_empty_str(task_id, "task_id")
        ts = _L._utc_now(now)
        self._require_positive_fencing_token(fencing_token)

        with _L._log_file_lock(self.log_path):
            _, state = self._load_state(verify=True)
            lease = self._validate_active_lease_for_gate(
                state,
                tid,
                fencing_token,
                ts,
                allow_merged=True,
                worker_id=worker_id,
            )
            new_ttl = _L._normalize_ttl_seconds(
                ttl_seconds if ttl_seconds is not None else lease["ttl_seconds"]
            )
            new_expires_at = _L._format_utc(ts + timedelta(seconds=new_ttl))
            payload = {
                "task_id": tid,
                "worker_id": lease["worker_id"],
                "fencing_token": fencing_token,
                "ttl_seconds": new_ttl,
                "expires_at": new_expires_at,
            }
            return self._append_new_event(
                _L.EVENT_LEASE_HEARTBEAT, payload, state=state, timestamp=ts
            )

    def _validate_active_lease_for_gate(
        self,
        state: dict[str, Any],
        task_id: str,
        fencing_token: int,
        at_time: datetime,
        *,
        allow_merged: bool = False,
        worker_id: str | None = None,
    ) -> dict[str, Any]:
        if allow_merged:
            if task_id not in state["tasks"]:
                raise WorkMarketError(
                    f"Task {task_id!r} not found.",
                    reason_code="TASK_NOT_FOUND",
                    detail={"task_id": task_id},
                )
        else:
            self._require_mutable_task(state, task_id)
        self._require_positive_fencing_token(fencing_token)
        lease = state["active_leases"].get(task_id)
        if lease is None or int(lease["fencing_token"]) != fencing_token:
            raise WorkMarketError(
                f"Stale or missing active lease for task {task_id!r} with fencing_token={fencing_token}.",
                reason_code="STALE_FENCING_TOKEN",
                detail={
                    "task_id": task_id,
                    "provided_fencing_token": fencing_token,
                    "active_fencing_token": lease["fencing_token"] if lease else None,
                },
            )
        if worker_id is not None and str(worker_id).strip() != lease["worker_id"]:
            raise WorkMarketError(
                f"Worker {worker_id!r} does not hold active lease for task {task_id!r}.",
                reason_code="STALE_FENCING_TOKEN",
                detail={
                    "task_id": task_id,
                    "provided_worker_id": worker_id,
                    "holder": lease["worker_id"],
                },
            )
        if self._is_lease_expired(lease, at_time):
            raise WorkMarketError(
                f"Lease on task {task_id!r} expired at {lease['expires_at']}.",
                reason_code="LEASE_EXPIRED",
                detail={
                    "task_id": task_id,
                    "expires_at": lease["expires_at"],
                    "fencing_token": fencing_token,
                },
            )
        return lease

    def verify_head_sha_gate(
        self,
        task_id: str,
        approved_head_sha: str,
        current_head_sha: str,
        *,
        fencing_token: int,
        verifier_id: str = "verifier",
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """HEAD-SHA-gated merge-train guard (``scar-84a25f9c95ad``)."""
        tid = _L._require_non_empty_str(task_id, "task_id")
        vid = _L._require_non_empty_str(verifier_id, "verifier_id")
        approved = _L.normalize_head_sha(
            approved_head_sha, field_name="approved_head_sha"
        )
        current = _L.normalize_head_sha(current_head_sha, field_name="current_head_sha")
        ts = _L._utc_now(now)

        with _L._log_file_lock(self.log_path):
            _, state = self._load_state(verify=True)
            lease = self._validate_active_lease_for_gate(state, tid, fencing_token, ts)

            if approved != current:
                raise WorkMarketError(
                    f"STALE_HEAD_SHA: approved_head_sha={approved} does not match current_head_sha={current} "
                    f"for task {tid!r}.",
                    reason_code="STALE_HEAD_SHA",
                    detail={
                        "task_id": tid,
                        "approved_head_sha": approved,
                        "current_head_sha": current,
                        "fencing_token": fencing_token,
                    },
                )

            payload = {
                "task_id": tid,
                "worker_id": lease["worker_id"],
                "fencing_token": fencing_token,
                "approved_head_sha": approved,
                "current_head_sha": current,
                "verifier_id": vid,
            }
            return self._append_new_event(
                _L.EVENT_HEAD_SHA_VERIFIED, payload, state=state, timestamp=ts
            )

    def merge_task(
        self,
        task_id: str,
        current_head_sha: str,
        *,
        fencing_token: int,
        verifier_id: str | None = None,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Merge a task only when an active lease holds a matching ``HEAD_SHA_VERIFIED`` event."""
        tid = _L._require_non_empty_str(task_id, "task_id")
        current = _L.normalize_head_sha(current_head_sha, field_name="current_head_sha")
        ts = _L._utc_now(now)

        with _L._log_file_lock(self.log_path):
            _, state = self._load_state(verify=True)
            lease = self._validate_active_lease_for_gate(state, tid, fencing_token, ts)

            verified = state["verified_head_shas"].get(tid)
            if verified is None or int(verified["fencing_token"]) != fencing_token:
                raise WorkMarketError(
                    f"Task {tid!r} has no HEAD_SHA_VERIFIED receipt for fencing_token={fencing_token}.",
                    reason_code="HEAD_SHA_NOT_VERIFIED",
                    detail={
                        "task_id": tid,
                        "fencing_token": fencing_token,
                        "current_head_sha": current,
                    },
                )
            if str(verified["current_head_sha"]) != current:
                raise WorkMarketError(
                    f"STALE_HEAD_SHA: verified SHA {verified['current_head_sha']} does not match "
                    f"current_head_sha={current} for task {tid!r}.",
                    reason_code="STALE_HEAD_SHA",
                    detail={
                        "task_id": tid,
                        "verified_head_sha": verified["current_head_sha"],
                        "current_head_sha": current,
                        "fencing_token": fencing_token,
                    },
                )

            resolved_verifier = (verifier_id or "").strip() or verified["verifier_id"]
            payload = {
                "task_id": tid,
                "worker_id": lease["worker_id"],
                "fencing_token": fencing_token,
                "approved_head_sha": verified["approved_head_sha"],
                "current_head_sha": current,
                "verifier_id": resolved_verifier,
                "owned_globs": list(lease["owned_globs"]),
            }
            return self._append_new_event(
                _L.EVENT_MERGED, payload, state=state, timestamp=ts
            )

    def snapshot(
        self, *, now: datetime | str | None = None, verify: bool = True
    ) -> dict[str, Any]:
        """Return replayed state snapshot plus chain verification summary and backend provenance."""
        chain = _L.verify_log_chain(self.log_path, fail_closed=verify)
        state = _P.replay_log(self.log_path, verify_chain_integrity=verify)
        out = {
            **state,
            "log_path": str(self.log_path),
            "chain_verified": chain["ok"],
            "backend": self.portal_backend,
        }
        if now is not None:
            ts = _L._utc_now(now)
            out["expired_active_lease_ids"] = sorted(
                tid
                for tid, lease in state["active_leases"].items()
                if self._is_lease_expired(lease, ts)
            )
        return out

    def canonical_state_json(self, *, verify: bool = True) -> str:
        """Return byte-canonical JSON serialization of the pure replayed state."""
        state = _P.replay_log(self.log_path, verify_chain_integrity=verify)
        return _L._canonical_json(state)
