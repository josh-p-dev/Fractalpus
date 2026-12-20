"""Persistent, budget-bounded Jev semantic event watch service.

Implements Contract C.1 (pure Python 3.10+ stdlib only, zero external
dependencies, zero secret logging, zero local user paths). Reuses
``scripts/jev_tile_search.py`` for boundary-aware chunking and preflight sizing,
coalesces compatible watches into single batched ``ask_pack`` calls while
preserving exact choice ``criteria`` order, demultiplexes answers privately per
subscriber, and persists state atomically with temp-file + ``os.replace``.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any, Literal

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

try:
    from scripts import jev_adapter
except ImportError:  # pragma: no cover - script-mode import fallback
    import jev_adapter  # type: ignore[no-redef]

try:
    from scripts import jev_tile_search
except ImportError:  # pragma: no cover - script-mode import fallback
    import jev_tile_search  # type: ignore[no-redef]

try:
    from scripts import config_loader as _config_loader
except ImportError:  # pragma: no cover - optional in standalone environments
    _config_loader = None  # type: ignore[assignment]

WatchOutcome = Literal[
    "match",
    "no_match",
    "abstain",
    "partial",
    "expired",
    "unavailable",
    "budget_exhausted",
]

DEFAULT_DEADLINE_BUCKET_SECONDS = 60
DEFAULT_STATE_VERSION = 1


@dataclass(frozen=True)
class WatchBudget:
    """Per-watch resource envelope enforced atomically before dispatch."""

    max_requests: int
    max_input_units: int
    max_bytes: int
    max_elapsed_ms: int
    max_in_flight: int = 1
    max_retries: int = 1


@dataclass(frozen=True)
class WatchSpec:
    """Declarative specification for a persistent semantic watch."""

    watch_id: str
    principal: str
    scope: str
    evidence_source: str
    question_pack: list[dict[str, Any]]
    model: str
    rubric_version: str | None
    expires_utc: str
    budget: WatchBudget
    subscriber: str
    wake_predicate: dict[str, Any]
    last_cursor: str | None = None
    verify_order: bool = False


@dataclass(frozen=True)
class WakeDelivery:
    """Durable, deduplicated wake notification emitted to a single subscriber."""

    delivery_id: str
    watch_id: str
    subscriber: str
    evidence_ref: str
    evidence_revision: str
    outcome: WatchOutcome
    transition: str
    answer: dict[str, Any] | None
    verification_state: str
    acked: bool
    created_utc: str


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat().replace("+00:00", "Z")


def _parse_utc(ts: str) -> datetime:
    raw = str(ts).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_expired(expires_utc: str, now: datetime | None = None) -> bool:
    try:
        exp = _parse_utc(expires_utc)
    except ValueError:
        return True
    ref = now if now is not None else _utc_now()
    return ref >= exp


def _deadline_bucket(expires_utc: str) -> int:
    try:
        epoch = int(_parse_utc(expires_utc).timestamp())
    except ValueError:
        return 0
    return epoch // DEFAULT_DEADLINE_BUCKET_SECONDS


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Write JSON atomically using a sibling temp file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Never sort keys globally so choice criteria option order is always preserved.
    encoded = json.dumps(payload, indent=2, ensure_ascii=True).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".jev_watch_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _empty_state() -> dict[str, Any]:
    return {
        "schema_version": DEFAULT_STATE_VERSION,
        "watches": {},
        "deliveries": {},
        "dedup_keys": [],
        "usage": {},
        "cursors": {},
        "metrics": {
            "batches_dispatched": 0,
            "model_calls": 0,
            "coalesced_watches": 0,
            "budget_used": {
                "requests": 0,
                "input_units": 0,
                "bytes": 0,
                "elapsed_ms": 0,
                "in_flight": 0,
                "retries": 0,
            },
        },
    }


def _zero_usage() -> dict[str, int]:
    return {
        "requests": 0,
        "input_units": 0,
        "bytes": 0,
        "elapsed_ms": 0,
        "in_flight": 0,
        "retries": 0,
    }


def _spec_to_record(spec: WatchSpec) -> dict[str, Any]:
    return {
        "watch_id": spec.watch_id,
        "principal": spec.principal,
        "scope": spec.scope,
        "evidence_source": spec.evidence_source,
        "question_pack": list(spec.question_pack),
        "model": spec.model,
        "rubric_version": spec.rubric_version,
        "expires_utc": spec.expires_utc,
        "budget": asdict(spec.budget),
        "subscriber": spec.subscriber,
        "wake_predicate": dict(spec.wake_predicate),
        "last_cursor": spec.last_cursor,
        "verify_order": bool(spec.verify_order),
        "status": "active",
        "created_utc": _utc_now_iso(),
        "updated_utc": _utc_now_iso(),
    }


def _delivery_from_record(rec: Mapping[str, Any]) -> WakeDelivery:
    return WakeDelivery(
        delivery_id=str(rec["delivery_id"]),
        watch_id=str(rec["watch_id"]),
        subscriber=str(rec["subscriber"]),
        evidence_ref=str(rec["evidence_ref"]),
        evidence_revision=str(rec["evidence_revision"]),
        outcome=rec["outcome"],  # type: ignore[arg-type]
        transition=str(rec["transition"]),
        answer=dict(rec["answer"]) if isinstance(rec.get("answer"), Mapping) else None,
        verification_state=str(rec["verification_state"]),
        acked=bool(rec["acked"]),
        created_utc=str(rec["created_utc"]),
    )


def _estimate_input_units(text: str) -> int:
    return max(1, (len(text) + 3) // 4)


def _check_authority(watch: Mapping[str, Any], event: Mapping[str, Any]) -> bool:
    principal = str(watch.get("principal") or "")
    if not principal:
        return False
    auth_principals = event.get("authorized_principals")
    if auth_principals is not None:
        if isinstance(auth_principals, (list, tuple, set)):
            if principal not in [str(p) for p in auth_principals]:
                return False
        elif str(auth_principals) != principal:
            return False
    handoff = event.get("handoff_principal")
    if handoff is not None and str(handoff) != principal:
        return False
    writer_auth = event.get("writer_authority")
    if writer_auth is not None and str(writer_auth) != principal:
        return False
    return True


def _eval_wake_predicate(predicate: Mapping[str, Any], answer: Mapping[str, Any] | None) -> tuple[WatchOutcome, str]:
    if not answer:
        return "abstain", "no_answer"
    if answer.get("abstain") is True or str(answer.get("status") or "").lower() == "abstain":
        return "abstain", "abstained"
    if "outcome" in answer and answer["outcome"] in ("match", "no_match", "abstain", "partial"):
        out = str(answer["outcome"])
        return out, f"outcome:{out}"  # type: ignore[return-value]
    if "match" in predicate:
        expected = predicate["match"]
        val = answer.get("value", answer.get("choice", answer.get("answer")))
        if val == expected:
            return "match", "predicate_matched"
        return "no_match", "predicate_not_matched"
    if "equals" in predicate:
        val = answer.get("value", answer.get("choice", answer.get("answer")))
        if val == predicate["equals"]:
            return "match", "predicate_matched"
        return "no_match", "predicate_not_matched"
    if answer.get("value") is True or answer.get("matched") is True:
        return "match", "matched"
    if answer.get("value") is False or answer.get("matched") is False:
        return "no_match", "not_matched"
    return "match", "answer_received"


class WatchService:
    """Thread-safe, crash-resilient semantic event watch service."""

    def __init__(
        self,
        state_path: Path | str,
        *,
        wake_callback: Callable[[WakeDelivery], None] | None = None,
        config_loader_fn: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.state_path = Path(state_path)
        self._wake_callback = wake_callback
        self._config_loader_fn = config_loader_fn
        self._lock = threading.RLock()
        self._state = self._load_state()

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return _empty_state()
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return _empty_state()
        if not isinstance(data, dict):
            return _empty_state()
        base = _empty_state()
        base.update(data)
        return base

    def _persist(self) -> None:
        _atomic_write_json(self.state_path, self._state)

    def _resolve_config(self) -> dict[str, Any]:
        if self._config_loader_fn is not None:
            try:
                cfg = self._config_loader_fn()
                return cfg if isinstance(cfg, dict) else {}
            except Exception:
                return {}
        if _config_loader is not None and hasattr(_config_loader, "resolve_jev_config"):
            try:
                cfg = _config_loader.resolve_jev_config()
                return cfg if isinstance(cfg, dict) else {}
            except Exception:
                return {}
        return {}

    def _live_hook_enabled(self) -> bool:
        cfg = self._resolve_config()
        jev_cfg = cfg.get("jev") if isinstance(cfg.get("jev"), Mapping) else cfg
        if not isinstance(jev_cfg, Mapping):
            return False
        hooks = jev_cfg.get("live_hooks")
        if not isinstance(hooks, Mapping):
            return False
        return bool(hooks.get("watch_ingest", False))

    def register(self, spec: WatchSpec) -> dict[str, Any]:
        if not spec.watch_id or not spec.principal:
            raise ValueError("watch_id and principal are required")
        with self._lock:
            record = _spec_to_record(spec)
            self._state["watches"][spec.watch_id] = record
            self._state["usage"].setdefault(spec.watch_id, _zero_usage())
            self._persist()
            return json.loads(json.dumps(record))

    def inspect(self, watch_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._state["watches"].get(watch_id)
            if rec is None:
                return None
            out = json.loads(json.dumps(rec))
            out["usage"] = dict(self._state["usage"].get(watch_id, _zero_usage()))
            return out

    def list_watches(
        self,
        *,
        principal: str | None = None,
        active_only: bool = True,
    ) -> list[dict[str, Any]]:
        with self._lock:
            results: list[dict[str, Any]] = []
            for rec in self._state["watches"].values():
                if principal is not None and rec.get("principal") != principal:
                    continue
                if active_only and rec.get("status") != "active":
                    continue
                results.append(json.loads(json.dumps(rec)))
            return results

    def cancel(self, watch_id: str, *, principal: str) -> dict[str, Any]:
        with self._lock:
            rec = self._state["watches"].get(watch_id)
            if rec is None:
                raise KeyError(f"watch not found: {watch_id}")
            if rec.get("principal") != principal:
                raise PermissionError(f"principal mismatch for watch {watch_id}")
            rec["status"] = "cancelled"
            rec["updated_utc"] = _utc_now_iso()
            self._persist()
            return json.loads(json.dumps(rec))

    def resume(
        self,
        watch_id: str,
        *,
        principal: str,
        new_expires_utc: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            rec = self._state["watches"].get(watch_id)
            if rec is None:
                raise KeyError(f"watch not found: {watch_id}")
            if rec.get("principal") != principal:
                raise PermissionError(f"principal mismatch for watch {watch_id}")
            if new_expires_utc is not None:
                # Validate timestamp format before mutating state.
                _parse_utc(new_expires_utc)
                rec["expires_utc"] = new_expires_utc
            rec["status"] = "active"
            rec["updated_utc"] = _utc_now_iso()
            self._persist()
            return json.loads(json.dumps(rec))

    def _make_delivery_id(self, watch_id: str, evidence_revision: str, transition: str) -> str:
        raw = f"{watch_id}|{evidence_revision}|{transition}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def _reserve_budget(
        self,
        watch_id: str,
        budget: Mapping[str, Any],
        *,
        requests: int,
        input_units: int,
        nbytes: int,
        elapsed_ms: int = 0,
        in_flight: int = 1,
        retries: int = 0,
    ) -> bool:
        usage = self._state["usage"].setdefault(watch_id, _zero_usage())
        if usage["requests"] + requests > int(budget["max_requests"]):
            return False
        if usage["input_units"] + input_units > int(budget["max_input_units"]):
            return False
        if usage["bytes"] + nbytes > int(budget["max_bytes"]):
            return False
        if usage["elapsed_ms"] + elapsed_ms > int(budget["max_elapsed_ms"]):
            return False
        if usage["in_flight"] + in_flight > int(budget.get("max_in_flight", 1)):
            return False
        if usage["retries"] + retries > int(budget.get("max_retries", 1)):
            return False
        usage["requests"] += requests
        usage["input_units"] += input_units
        usage["bytes"] += nbytes
        usage["elapsed_ms"] += elapsed_ms
        usage["in_flight"] += in_flight
        usage["retries"] += retries
        global_used = self._state["metrics"]["budget_used"]
        global_used["requests"] += requests
        global_used["input_units"] += input_units
        global_used["bytes"] += nbytes
        global_used["elapsed_ms"] += elapsed_ms
        global_used["in_flight"] += in_flight
        global_used["retries"] += retries
        return True

    def _reconcile_budget(
        self,
        watch_id: str,
        *,
        elapsed_ms: int,
        in_flight_release: int = 1,
        actual_input_units: int | None = None,
        reserved_input_units: int = 0,
    ) -> None:
        usage = self._state["usage"].setdefault(watch_id, _zero_usage())
        usage["in_flight"] = max(0, usage["in_flight"] - in_flight_release)
        usage["elapsed_ms"] += max(0, elapsed_ms)
        global_used = self._state["metrics"]["budget_used"]
        global_used["in_flight"] = max(0, global_used["in_flight"] - in_flight_release)
        global_used["elapsed_ms"] += max(0, elapsed_ms)
        if actual_input_units is not None:
            delta = int(actual_input_units) - int(reserved_input_units)
            usage["input_units"] = max(0, usage["input_units"] + delta)
            global_used["input_units"] = max(0, global_used["input_units"] + delta)

    def _record_delivery(
        self,
        *,
        watch: Mapping[str, Any],
        evidence_ref: str,
        evidence_revision: str,
        outcome: WatchOutcome,
        transition: str,
        answer: dict[str, Any] | None,
        verification_state: str,
        cursor: str,
    ) -> WakeDelivery | None:
        watch_id = str(watch["watch_id"])
        dedup_key = f"{watch_id}|{evidence_revision}|{transition}"
        if dedup_key in self._state["dedup_keys"]:
            return None
        delivery_id = self._make_delivery_id(watch_id, evidence_revision, transition)
        rec = {
            "delivery_id": delivery_id,
            "watch_id": watch_id,
            "subscriber": str(watch["subscriber"]),
            "evidence_ref": evidence_ref,
            "evidence_revision": evidence_revision,
            "outcome": outcome,
            "transition": transition,
            "answer": answer,
            "verification_state": verification_state,
            "acked": False,
            "created_utc": _utc_now_iso(),
        }
        self._state["deliveries"][delivery_id] = rec
        self._state["dedup_keys"].append(dedup_key)
        self._state["cursors"][watch_id] = cursor
        if watch_id in self._state["watches"]:
            self._state["watches"][watch_id]["last_cursor"] = cursor
        return _delivery_from_record(rec)

    def _invoke_ask_pack(
        self,
        *,
        text: str,
        questions: list[dict[str, Any]],
        model: str,
        verify_order: bool,
        rubric_version: str | None,
        caller_scope: str,
        transport: Callable[..., Any] | None,
        live: bool,
    ) -> tuple[dict[str, Any] | None, str]:
        """Dispatch a coalesced ask_pack call via transport or gated live adapter."""
        if transport is not None:
            sig = inspect.signature(transport)
            params = list(sig.parameters.values())
            param_names = set(sig.parameters.keys())
            payload: dict[str, Any] = {
                "text": text,
                "questions": questions,
                "model": model,
                "verify_order": verify_order,
                "rubric_version": rubric_version,
                "caller_scope": caller_scope,
            }
            if (
                ("text" not in param_names and "questions" not in param_names)
                and (
                    "payload" in param_names
                    or (
                        len(params) == 1
                        and params[0].kind
                        in (
                            inspect.Parameter.POSITIONAL_ONLY,
                            inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        )
                    )
                )
            ):
                resp = transport(payload)
            else:
                kwargs: dict[str, Any] = {
                    "text": text,
                    "questions": questions,
                    "model": model,
                }
                if "verify_order" in sig.parameters:
                    kwargs["verify_order"] = verify_order
                if "rubric_version" in sig.parameters:
                    kwargs["rubric_version"] = rubric_version
                if "caller_scope" in sig.parameters:
                    kwargs["caller_scope"] = caller_scope
                resp = transport(**kwargs)
            return (dict(resp) if isinstance(resp, Mapping) else {"answers": resp}), "transport"

        if not live:
            return None, "offline"
        if not self._live_hook_enabled():
            return None, "live_hook_disabled"
        if not hasattr(jev_adapter, "compute_judgment_cache_key"):
            return None, "adapter_missing_cache_key"
        ask_fn = getattr(jev_adapter, "ask_pack", None)
        if not callable(ask_fn):
            return None, "adapter_unavailable"
        sig = inspect.signature(ask_fn)
        kwargs = {"text": text, "questions": questions, "model": model}
        if "caller_scope" in sig.parameters:
            kwargs["caller_scope"] = caller_scope
        if "verify_order" in sig.parameters:
            kwargs["verify_order"] = verify_order
        if "rubric_version" in sig.parameters:
            kwargs["rubric_version"] = rubric_version
        resp = ask_fn(**kwargs)
        return (dict(resp) if isinstance(resp, Mapping) else {"answers": resp}), "live"

    def ingest_event(
        self,
        event: Mapping[str, Any],
        *,
        transport: Callable[..., Any] | None = None,
        live: bool = False,
    ) -> list[WakeDelivery]:
        # Handle integer ID 0 safely — never use bool(event.get("id")).
        if event.get("id") is None:
            raise ValueError("event must include a non-None 'id'")
        event_id = str(event["id"])
        evidence_revision = str(event.get("evidence_revision") or event_id)
        evidence_source = str(event.get("evidence_source") or "")
        evidence_ref = str(event.get("evidence_ref") or f"{evidence_source}#{evidence_revision}")
        text = str(event.get("text") if event.get("text") is not None else (event.get("content") or ""))

        tiles = jev_tile_search.tile_text(text, path=evidence_ref)
        total_tiles = len(tiles)
        if total_tiles == 0 and text:
            total_tiles = 1
        search_budget = jev_tile_search.SearchBudget(max_requests=max(1, total_tiles))
        _ = search_budget.exhausted_reason()

        deliveries_to_emit: list[WakeDelivery] = []

        with self._lock:
            now = _utc_now()
            batches: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
            for watch in self._state["watches"].values():
                if watch.get("status") != "active":
                    continue
                if evidence_source and watch.get("evidence_source") != evidence_source:
                    continue
                if not _check_authority(watch, event):
                    continue
                last_cursor = watch.get("last_cursor")
                if last_cursor is not None:
                    try:
                        if int(event_id) < int(str(last_cursor)):
                            continue
                    except ValueError:
                        pass
                if _is_expired(str(watch.get("expires_utc") or ""), now=now):
                    d = self._record_delivery(
                        watch=watch,
                        evidence_ref=evidence_ref,
                        evidence_revision=evidence_revision,
                        outcome="expired",
                        transition="expired_before_dispatch",
                        answer=None,
                        verification_state="expired",
                        cursor=event_id,
                    )
                    if d is not None:
                        deliveries_to_emit.append(d)
                    continue
                key = (
                    evidence_revision,
                    str(watch.get("scope") or ""),
                    str(watch.get("model") or ""),
                    bool(watch.get("verify_order", False)),
                    watch.get("rubric_version"),
                    _deadline_bucket(str(watch.get("expires_utc") or "")),
                )
                batches.setdefault(key, []).append(watch)

            for key, group in batches.items():
                _, scope_group, model, verify_order, rubric_version, _ = key
                admitted: list[tuple[dict[str, Any], int, list[Any], bool]] = []
                est_bytes = len(text.encode("utf-8"))
                for watch in group:
                    budget = watch["budget"]
                    max_units = int(budget["max_input_units"])
                    selected_tiles = tiles
                    is_partial = False
                    if tiles:
                        kept = []
                        acc_units = 0
                        acc_bytes = 0
                        max_bytes = int(budget["max_bytes"])
                        for tile in tiles:
                            tu = _estimate_input_units(tile.text)
                            tb = len(tile.text.encode("utf-8"))
                            if (acc_units + tu > max_units or acc_bytes + tb > max_bytes):
                                is_partial = True
                                break
                            kept.append(tile)
                            acc_units += tu
                            acc_bytes += tb
                        selected_tiles = kept
                        if len(selected_tiles) < len(tiles):
                            is_partial = True
                        if not selected_tiles:
                            d = self._record_delivery(
                                watch=watch,
                                evidence_ref=evidence_ref,
                                evidence_revision=evidence_revision,
                                outcome="partial",
                                transition="partial_coverage",
                                answer={
                                    "coverage": {
                                        "covered_tiles": 0,
                                        "total_tiles": total_tiles,
                                        "source_refs": [],
                                    }
                                },
                                verification_state="not_requested",
                                cursor=event_id,
                            )
                            if d is not None:
                                deliveries_to_emit.append(d)
                            continue
                    eval_text = "\n".join(t.text for t in selected_tiles) if selected_tiles else text
                    est_units = _estimate_input_units(eval_text)
                    eval_bytes = len(eval_text.encode("utf-8"))
                    ok = self._reserve_budget(
                        str(watch["watch_id"]),
                        budget,
                        requests=1,
                        input_units=est_units,
                        nbytes=min(est_bytes, eval_bytes) if eval_bytes else est_bytes,
                    )
                    if not ok:
                        d = self._record_delivery(
                            watch=watch,
                            evidence_ref=evidence_ref,
                            evidence_revision=evidence_revision,
                            outcome="budget_exhausted",
                            transition="budget_exhausted",
                            answer=None,
                            verification_state="budget_exhausted",
                            cursor=event_id,
                        )
                        if d is not None:
                            deliveries_to_emit.append(d)
                        continue
                    admitted.append((watch, est_units, selected_tiles, is_partial))

                if not admitted:
                    continue

                # Build ONE coalesced question pack with namespaced IDs preserving criteria order.
                questions: list[dict[str, Any]] = []
                for watch, _, _, _ in admitted:
                    wid = str(watch["watch_id"])
                    for q in watch.get("question_pack", []):
                        q_copy = dict(q)
                        orig_id = str(q_copy.get("id") or "q")
                        q_copy["id"] = f"{wid}__{orig_id}"
                        questions.append(q_copy)

                combined_tiles = admitted[0][2]
                payload_text = "\n".join(t.text for t in combined_tiles) if combined_tiles else text
                caller_scope = f"watch:{admitted[0][0]['watch_id']}:{admitted[0][0]['principal']}"

                start_mono = time.monotonic()
                resp, ver_state = self._invoke_ask_pack(
                    text=payload_text,
                    questions=questions,
                    model=model,
                    verify_order=verify_order,
                    rubric_version=rubric_version,
                    caller_scope=caller_scope,
                    transport=transport,
                    live=live,
                )
                elapsed_ms = int((time.monotonic() - start_mono) * 1000)
                if resp is not None:
                    self._state["metrics"]["batches_dispatched"] += 1
                    self._state["metrics"]["model_calls"] += 1
                    self._state["metrics"]["coalesced_watches"] += len(admitted)

                raw_answers: dict[str, Any] = {}
                if isinstance(resp, Mapping):
                    ans_map = resp.get("answers")
                    if isinstance(ans_map, Mapping):
                        raw_answers = dict(ans_map)
                    else:
                        raw_answers = dict(resp)

                post_now = _utc_now()
                for watch, est_units, sel_tiles, is_partial in admitted:
                    wid = str(watch["watch_id"])
                    self._reconcile_budget(wid, elapsed_ms=elapsed_ms, reserved_input_units=est_units)

                    # Re-check expiry AFTER response arrives — drop delayed responses.
                    if _is_expired(str(watch.get("expires_utc") or ""), now=post_now):
                        d = self._record_delivery(
                            watch=watch,
                            evidence_ref=evidence_ref,
                            evidence_revision=evidence_revision,
                            outcome="expired",
                            transition="expired_after_dispatch",
                            answer=None,
                            verification_state="expired",
                            cursor=event_id,
                        )
                        if d is not None:
                            deliveries_to_emit.append(d)
                        continue

                    if resp is None:
                        d = self._record_delivery(
                            watch=watch,
                            evidence_ref=evidence_ref,
                            evidence_revision=evidence_revision,
                            outcome="unavailable",
                            transition=f"unavailable:{ver_state}",
                            answer=None,
                            verification_state=ver_state,
                            cursor=event_id,
                        )
                        if d is not None:
                            deliveries_to_emit.append(d)
                        continue

                    # Demultiplex privately: only this watch's namespaced answers.
                    prefix = f"{wid}__"
                    watch_answers = {
                        k[len(prefix):]: v
                        for k, v in raw_answers.items()
                        if isinstance(k, str) and k.startswith(prefix)
                    }
                    primary_answer: dict[str, Any] | None = None
                    if watch_answers:
                        first_val = next(iter(watch_answers.values()))
                        if isinstance(first_val, Mapping):
                            primary_answer = dict(first_val)
                        else:
                            primary_answer = {"value": first_val}
                        if len(watch_answers) > 1:
                            primary_answer["answers"] = watch_answers

                    if is_partial:
                        outcome: WatchOutcome = "partial"
                        transition = "partial_coverage"
                        coverage = {
                            "covered_tiles": len(sel_tiles),
                            "total_tiles": total_tiles,
                            "source_refs": [
                                f"{t.path}:L{t.start_line}-L{t.end_line}" for t in sel_tiles
                            ],
                        }
                        if primary_answer is None:
                            primary_answer = {"coverage": coverage}
                        else:
                            primary_answer["coverage"] = coverage
                    else:
                        outcome, transition = _eval_wake_predicate(
                            watch.get("wake_predicate") or {}, primary_answer
                        )

                    d = self._record_delivery(
                        watch=watch,
                        evidence_ref=evidence_ref,
                        evidence_revision=evidence_revision,
                        outcome=outcome,
                        transition=transition,
                        answer=primary_answer,
                        verification_state=ver_state,
                        cursor=event_id,
                    )
                    if d is not None:
                        deliveries_to_emit.append(d)

            # Persist event cursor + pending deliveries BEFORE invoking wake_callback.
            self._persist()

        if self._wake_callback is not None:
            for delivery in deliveries_to_emit:
                self._wake_callback(delivery)

        return deliveries_to_emit

    def ack_delivery(self, delivery_id: str, *, principal: str) -> dict[str, Any]:
        with self._lock:
            rec = self._state["deliveries"].get(delivery_id)
            if rec is None:
                raise KeyError(f"delivery not found: {delivery_id}")
            watch = self._state["watches"].get(rec["watch_id"])
            if watch is None or watch.get("principal") != principal:
                raise PermissionError(f"principal mismatch for delivery {delivery_id}")
            rec["acked"] = True
            self._persist()
            return json.loads(json.dumps(rec))

    def replay_pending(self, *, max_items: int = 50) -> list[WakeDelivery]:
        limit = max(0, int(max_items))
        with self._lock:
            pending: list[WakeDelivery] = []
            for rec in self._state["deliveries"].values():
                if not rec.get("acked", False):
                    pending.append(_delivery_from_record(rec))
                    if len(pending) >= limit:
                        break
            return pending

    def metrics_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._state["metrics"]))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Jev persistent semantic watch service")
    parser.add_argument("--state", default=None, help="Path to watch state JSON file")
    state_parent = argparse.ArgumentParser(add_help=False)
    state_parent.add_argument("--state", default=argparse.SUPPRESS, help="Path to watch state JSON file")
    sub = parser.add_subparsers(dest="command", required=True)

    p_reg = sub.add_parser("register", parents=[state_parent], help="Register a watch from a JSON spec or file path")
    p_reg.add_argument("--spec", "--spec-json", dest="spec_json", required=True, help="WatchSpec JSON string or file path")

    p_insp = sub.add_parser("inspect", parents=[state_parent], help="Inspect a watch by ID")
    p_insp.add_argument("--watch-id", required=True)
    p_insp.add_argument("--principal", default=None)

    p_list = sub.add_parser("list", parents=[state_parent], help="List watches")
    p_list.add_argument("--principal", default=None)
    p_list.add_argument("--include-inactive", action="store_true")

    p_cancel = sub.add_parser("cancel", parents=[state_parent], help="Cancel a watch")
    p_cancel.add_argument("--watch-id", required=True)
    p_cancel.add_argument("--principal", required=True)

    p_resume = sub.add_parser("resume", parents=[state_parent], help="Resume a watch")
    p_resume.add_argument("--watch-id", required=True)
    p_resume.add_argument("--principal", required=True)
    p_resume.add_argument("--new-expires-utc", default=None)

    p_ing = sub.add_parser("ingest", parents=[state_parent], help="Ingest an event JSON payload or file path")
    p_ing.add_argument("--event", "--event-json", dest="event_json", required=True, help="Event JSON string or file path")
    p_ing.add_argument("--live", action="store_true")

    p_ack = sub.add_parser("ack", parents=[state_parent], help="Acknowledge a wake delivery")
    p_ack.add_argument("--delivery-id", required=True)
    p_ack.add_argument("--principal", required=True)

    p_rep = sub.add_parser("replay", parents=[state_parent], help="Replay unacked deliveries")
    p_rep.add_argument("--max-items", type=int, default=50)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
        if not getattr(args, "state", None):
            parser.error("the following arguments are required: --state")
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return code

    service = WatchService(args.state)
    try:
        if args.command == "register":
            raw_arg = args.spec_json
            raw_path = Path(raw_arg)
            raw = json.loads(raw_path.read_text(encoding="utf-8-sig")) if raw_path.is_file() else json.loads(raw_arg)
            budget = WatchBudget(**raw["budget"])
            spec = WatchSpec(
                watch_id=raw["watch_id"],
                principal=raw["principal"],
                scope=raw["scope"],
                evidence_source=raw["evidence_source"],
                question_pack=raw["question_pack"],
                model=raw["model"],
                rubric_version=raw.get("rubric_version"),
                expires_utc=raw["expires_utc"],
                budget=budget,
                subscriber=raw["subscriber"],
                wake_predicate=raw["wake_predicate"],
                last_cursor=raw.get("last_cursor"),
                verify_order=bool(raw.get("verify_order", False)),
            )
            print(json.dumps(service.register(spec), indent=2))
            return 0
        if args.command == "inspect":
            rec = service.inspect(args.watch_id)
            if rec is None:
                print(json.dumps({"error": "watch_not_found"}))
                return 1
            if args.principal is not None and rec.get("principal") != args.principal:
                raise PermissionError(f"principal mismatch for watch {args.watch_id}")
            print(json.dumps(rec, indent=2))
            return 0
        if args.command == "list":
            recs = service.list_watches(
                principal=args.principal,
                active_only=not args.include_inactive,
            )
            print(json.dumps(recs, indent=2))
            return 0
        if args.command == "cancel":
            print(json.dumps(service.cancel(args.watch_id, principal=args.principal), indent=2))
            return 0
        if args.command == "resume":
            print(
                json.dumps(
                    service.resume(
                        args.watch_id,
                        principal=args.principal,
                        new_expires_utc=args.new_expires_utc,
                    ),
                    indent=2,
                )
            )
            return 0
        if args.command == "ingest":
            ev_arg = args.event_json
            ev_path = Path(ev_arg)
            event = json.loads(ev_path.read_text(encoding="utf-8-sig")) if ev_path.is_file() else json.loads(ev_arg)
            deliveries = service.ingest_event(event, live=bool(args.live))
            print(json.dumps([asdict(d) for d in deliveries], indent=2))
            if any(d.outcome in ("unavailable", "budget_exhausted") for d in deliveries):
                return 1
            return 0
        if args.command == "ack":
            print(json.dumps(service.ack_delivery(args.delivery_id, principal=args.principal), indent=2))
            return 0
        if args.command == "replay":
            deliveries = service.replay_pending(max_items=args.max_items)
            print(json.dumps([asdict(d) for d in deliveries], indent=2))
            return 0
    except (KeyError, PermissionError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
