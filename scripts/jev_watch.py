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
import contextlib
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import importlib.util
import inspect
import json
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any, Literal


try:
    from scripts._sibling_loader import (
        load_sibling_module as _load_sibling_module,
        try_load_sibling_module as _try_load_sibling_module,
    )
except ImportError:  # pragma: no cover - script-mode import fallback
    _loader_target = Path(__file__).resolve().parent / "_sibling_loader.py"
    _loader_spec = importlib.util.spec_from_file_location("_sibling_loader", _loader_target)
    if _loader_spec is None or _loader_spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {_loader_target}")
    _loader_mod = importlib.util.module_from_spec(_loader_spec)
    sys.modules.setdefault("_sibling_loader", _loader_mod)
    _loader_spec.loader.exec_module(_loader_mod)
    _load_sibling_module = _loader_mod.load_sibling_module
    _try_load_sibling_module = _loader_mod.try_load_sibling_module


try:
    from scripts import jev_adapter
except ImportError:  # pragma: no cover - script-mode import fallback
    jev_adapter = _load_sibling_module("jev_adapter")  # type: ignore[assignment]

try:
    from scripts import jev_tile_search
except ImportError:  # pragma: no cover - script-mode import fallback
    jev_tile_search = _load_sibling_module("jev_tile_search")  # type: ignore[assignment]

try:
    from scripts import config_loader as _config_loader
except ImportError:  # pragma: no cover - optional in standalone environments
    _config_loader = _try_load_sibling_module("config_loader")  # type: ignore[assignment]

try:
    from scripts.summary_emitter import emit_summary as _emit_summary
except ImportError:
    _emit_summary = _load_sibling_module("summary_emitter").emit_summary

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

_FAILED_VERIFICATION_STATES = frozenset({
    "disagreed",
    "second_transport_failed",
    "second_response_invalid",
    "missing_choice",
    "unverifiable_single_choice",
    "timeout_or_budget",
    "unverified",
})
_UNAVAILABLE_VERIFICATION_STATES = frozenset({
    "second_transport_failed",
    "timeout_or_budget",
})
_NO_DISPATCH_STATES = frozenset({
    "offline",
    "live_hook_disabled",
    "adapter_missing_cache_key",
    "adapter_unavailable",
})
_BEARER_RE = re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(r"Authorization\s*:\s*[^\r\n,;\"']+", re.IGNORECASE)


def _redact_text(text: str, *, extra_secrets: Sequence[str] = ()) -> str:
    """Redact API keys, Bearer tokens, and Authorization headers from text."""
    raw = str(text)
    secrets: list[str] = []
    for item in extra_secrets:
        if item and isinstance(item, str):
            secrets.append(item.strip())
    env_key = os.environ.get("JEV_API_KEY", "").strip()
    if env_key:
        secrets.append(env_key)

    adapter_redact = getattr(jev_adapter, "_redact_secrets", None)
    if callable(adapter_redact):
        try:
            return str(adapter_redact(raw, extra_secrets=tuple(secrets)))
        except Exception:
            pass

    redacted = raw
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    redacted = _BEARER_RE.sub("Bearer [REDACTED]", redacted)
    redacted = _AUTH_HEADER_RE.sub("Authorization: [REDACTED]", redacted)
    return redacted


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
    call_id: str | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None

    def __repr__(self) -> str:
        raw = (
            f"WakeDelivery(delivery_id={self.delivery_id!r}, watch_id={self.watch_id!r}, "
            f"subscriber={self.subscriber!r}, evidence_ref={self.evidence_ref!r}, "
            f"evidence_revision={self.evidence_revision!r}, outcome={self.outcome!r}, "
            f"transition={self.transition!r}, answer={self.answer!r}, "
            f"verification_state={self.verification_state!r}, acked={self.acked!r}, "
            f"created_utc={self.created_utc!r}, call_id={self.call_id!r}, "
            f"model={self.model!r}, input_tokens={self.input_tokens!r}, "
            f"output_tokens={self.output_tokens!r})"
        )
        return _redact_text(raw)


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


def _latency_ms(start_iso: str | None, end_iso: str | None) -> float | None:
    if not start_iso or not end_iso:
        return None
    try:
        delta = (_parse_utc(end_iso) - _parse_utc(start_iso)).total_seconds() * 1000.0
    except ValueError:
        return None
    return max(0.0, round(delta, 3))


def _resolve_routing_ledger_path(state_path: Path, ledger_path: Path | str | None = None) -> Path:
    if ledger_path is not None:
        return Path(ledger_path)
    if state_path.parent.name == ".ops":
        return state_path.parent / "routing_ledger.jsonl"
    return state_path.parent / ".ops" / "routing_ledger.jsonl"


def _append_routing_ledger(path: Path, entry: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(entry), ensure_ascii=True) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()


def _make_org_bus_wake_callback(
    *,
    timeout: float = 5.0,
    inbox_dir: Path | str | None = None,
) -> Callable[[WakeDelivery], dict[str, Any]]:
    """Build a wake callback that dispatches live wake messages via org_bus."""

    def _callback(delivery: WakeDelivery) -> dict[str, Any]:
        try:
            try:
                import org_bus as _org_bus  # type: ignore[import-not-found]
            except ImportError:
                try:
                    from scripts import org_bus as _org_bus  # type: ignore[no-redef]
                except ImportError:
                    _org_bus = _load_sibling_module("org_bus")  # type: ignore[assignment]
            message = (
                f"[jev_watch] watch_id={delivery.watch_id} delivery_id={delivery.delivery_id} "
                f"outcome={delivery.outcome} transition={delivery.transition} "
                f"evidence_ref={delivery.evidence_ref} revision={delivery.evidence_revision}"
            )
            resp = _org_bus.send_conversation_message(
                delivery.subscriber,
                message,
                timeout=timeout,
                inbox_dir=inbox_dir,
            )
            resp_map = dict(resp) if isinstance(resp, Mapping) else {"result": str(resp)}
            transport = str(resp_map.get("transport") or "org_bus")
            queued = bool(resp_map.get("queued") is True or resp_map.get("fallback_used") is True)
            sent = bool(resp_map.get("sent") is True)
            if queued:
                status = "queued"
            elif sent:
                status = "dispatched"
            else:
                status = str(resp_map.get("status") or "failed")
            dispatch_id = str(
                resp_map.get("dispatch_id")
                or resp_map.get("message_id")
                or resp_map.get("id")
                or (f"orgbus-{delivery.delivery_id}" if (sent or queued) else "")
            )
            receipt: dict[str, Any] = {
                "transport": transport,
                "status": status,
                "target_cid": delivery.subscriber,
                "dispatch_id": dispatch_id or None,
                "sent": sent,
                "queued": queued,
            }
            if status == "failed":
                receipt["error"] = _redact_text(str(resp_map.get("error") or "org_bus_send_failed"))
            return receipt
        except Exception as exc:
            return {
                "transport": "org_bus",
                "status": "failed",
                "target_cid": delivery.subscriber,
                "dispatch_id": None,
                "sent": False,
                "queued": False,
                "error": _redact_text(str(exc)),
            }

    return _callback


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
        call_id=str(rec["call_id"]) if rec.get("call_id") is not None else None,
        model=str(rec["model"]) if rec.get("model") is not None else None,
        input_tokens=(
            rec["input_tokens"]
            if isinstance(rec.get("input_tokens"), int) and not isinstance(rec.get("input_tokens"), bool)
            else None
        ),
        output_tokens=(
            rec["output_tokens"]
            if isinstance(rec.get("output_tokens"), int) and not isinstance(rec.get("output_tokens"), bool)
            else None
        ),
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


def _normalize_ask_pack_response(
    resp: Any,
    *,
    default_state: str = "live",
) -> tuple[dict[str, Any] | None, str]:
    """Normalize a mapping or JevDecision-like response from ``ask_pack``."""
    if resp is None:
        return None, _redact_text(default_state)
    if isinstance(resp, Mapping):
        return dict(resp), _redact_text(default_state)
    if hasattr(resp, "status") and hasattr(resp, "answer"):
        status = getattr(resp, "status", None)
        ver_state = _redact_text(str(getattr(resp, "verification_state", None) or default_state))
        fallback_reason = getattr(resp, "fallback_reason", None)
        redacted_fallback = _redact_text(str(fallback_reason)) if fallback_reason is not None else None
        if status is not None and status != "ok":
            return None, _redact_text(str(redacted_fallback or status))
        call_id = getattr(resp, "call_id", None)
        answered_model = getattr(resp, "answered_model", None)
        resp_model = answered_model or getattr(resp, "model", None) or getattr(resp, "requested_model", None)
        input_tokens = getattr(resp, "input_tokens", None)
        output_tokens = getattr(resp, "output_tokens", None)
        answer = getattr(resp, "answer", None)
        if answer is None:
            empty_norm: dict[str, Any] = {"status": str(status or "ok"), "verification_state": ver_state}
            if call_id is not None:
                empty_norm["call_id"] = call_id
            if resp_model is not None:
                empty_norm["model"] = resp_model
            if answered_model is not None:
                empty_norm["answered_model"] = answered_model
            if input_tokens is not None:
                empty_norm["input_tokens"] = input_tokens
            if output_tokens is not None:
                empty_norm["output_tokens"] = output_tokens
            return empty_norm, ver_state
        if isinstance(answer, Mapping):
            normalized = dict(answer)
            normalized.setdefault("status", str(status or "ok"))
            if call_id is not None:
                normalized.setdefault("call_id", call_id)
            if resp_model is not None:
                normalized.setdefault("model", resp_model)
            if answered_model is not None:
                normalized.setdefault("answered_model", answered_model)
            if input_tokens is not None:
                normalized.setdefault("input_tokens", input_tokens)
            if output_tokens is not None:
                normalized.setdefault("output_tokens", output_tokens)
            normalized.setdefault("verification_state", ver_state)
            if redacted_fallback is not None:
                normalized.setdefault("fallback_reason", redacted_fallback)
            return normalized, ver_state
        list_norm: dict[str, Any] = {"answers": answer, "verification_state": ver_state}
        if call_id is not None:
            list_norm["call_id"] = call_id
        if resp_model is not None:
            list_norm["model"] = resp_model
        if answered_model is not None:
            list_norm["answered_model"] = answered_model
        if input_tokens is not None:
            list_norm["input_tokens"] = input_tokens
        if output_tokens is not None:
            list_norm["output_tokens"] = output_tokens
        return list_norm, ver_state
    return {"answers": resp}, _redact_text(default_state)


def _extract_raw_answers(resp: Mapping[str, Any]) -> dict[str, Any]:
    """Extract an {wire_id: value} mapping from mapping or list-form answers."""
    ans_node = resp.get("answers")
    if isinstance(ans_node, Mapping):
        return dict(ans_node)
    if isinstance(ans_node, list):
        out: dict[str, Any] = {}
        for item in ans_node:
            if isinstance(item, Mapping) and "id" in item:
                out[str(item["id"])] = item
        return out
    return dict(resp)


def _build_wire_pack(
    subgroup: Sequence[tuple[dict[str, Any], int, int, list[Any], bool]],
) -> tuple[list[dict[str, Any]], dict[str, tuple[int, str]]]:
    """Build coalesced question pack with collision-free wire IDs and exact reverse map."""
    prefixes = [f"{watch['watch_id']}__" for watch, _, _, _, _ in subgroup]
    prefix_free = True
    for i, p_i in enumerate(prefixes):
        for j, p_j in enumerate(prefixes):
            if i != j and p_j.startswith(p_i):
                prefix_free = False
                break
        if not prefix_free:
            break

    unique_ids = True
    if prefix_free:
        seen_ids: set[str] = set()
        for watch, _, _, _, _ in subgroup:
            wid = str(watch["watch_id"])
            for q in watch.get("question_pack", []):
                orig_id = str(q.get("id") or "q")
                cid = f"{wid}__{orig_id}"
                if cid in seen_ids:
                    unique_ids = False
                    break
                seen_ids.add(cid)
            if not unique_ids:
                break

    use_named = prefix_free and unique_ids
    questions: list[dict[str, Any]] = []
    wire_to_owner: dict[str, tuple[int, str]] = {}
    for w_idx, (watch, _, _, _, _) in enumerate(subgroup):
        wid = str(watch["watch_id"])
        for q_idx, q in enumerate(watch.get("question_pack", [])):
            q_copy = dict(q)
            orig_id = str(q_copy.get("id") or "q")
            wire_id = f"{wid}__{orig_id}" if use_named else f"w{w_idx}_q{q_idx}"
            q_copy["id"] = wire_id
            questions.append(q_copy)
            wire_to_owner[wire_id] = (w_idx, orig_id)
    return questions, wire_to_owner


def _resolve_watch_primary_answer(
    watch: Mapping[str, Any],
    watch_answers: dict[str, Any],
) -> tuple[dict[str, Any] | None, bool]:
    """Select the predicate-bound answer deterministically regardless of response order.

    Returns ``(primary_answer, missing_requested_field)``.
    """
    if not watch_answers:
        return None, False
    pred = watch.get("wake_predicate") or {}
    req_field: Any = None
    if isinstance(pred, Mapping):
        req_field = pred.get("field")
        if req_field is None:
            req_field = pred.get("qid")

    if isinstance(req_field, str) and req_field.strip():
        field_key = req_field.strip()
        if field_key not in watch_answers:
            return {"answers": watch_answers}, True
        selected_val = watch_answers[field_key]
    else:
        selected_key: str | None = None
        for q in watch.get("question_pack", []):
            qid = str(q.get("id") or "q")
            if qid in watch_answers:
                selected_key = qid
                break
        if selected_key is None:
            selected_key = next(iter(watch_answers.keys()))
        selected_val = watch_answers[selected_key]

    if isinstance(selected_val, Mapping):
        primary_answer = dict(selected_val)
    else:
        primary_answer = {"value": selected_val}
    if len(watch_answers) > 1:
        primary_answer["answers"] = watch_answers
    return primary_answer, False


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
        wake_callback: Callable[[WakeDelivery], Any] | None = None,
        config_loader_fn: Callable[[], dict[str, Any]] | None = None,
        ledger_path: Path | str | None = None,
    ) -> None:
        self.state_path = Path(state_path)
        self._wake_callback = wake_callback
        self._config_loader_fn = config_loader_fn
        self._ledger_path = Path(ledger_path) if ledger_path is not None else None
        self._diagnostics: list[dict[str, Any]] = []
        self._lock = threading.RLock()
        self._state = self._load_state()

    def _record_diagnostic(self, stage: str, error: Exception | str) -> None:
        msg = _redact_text(str(error))
        self._diagnostics.append({"stage": stage, "error": msg, "utc": _utc_now_iso()})
        logging.warning("jev_watch %s error: %s", stage, msg)

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return _empty_state()
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            self._record_diagnostic("load_state", f"{type(exc).__name__}: {exc}")
            return _empty_state()
        if not isinstance(data, dict):
            self._record_diagnostic(
                "load_state", f"expected dict JSON, got {type(data).__name__}"
            )
            return _empty_state()
        base = _empty_state()
        base.update(data)
        return base

    def _persist(self) -> None:
        _atomic_write_json(self.state_path, self._state)

    @contextlib.contextmanager
    def _file_lock(self, timeout_s: float = 5.0) -> Any:
        """Cross-process exclusive lock file beside ``self.state_path``."""
        lock_path = self.state_path.with_name(f"{self.state_path.name}.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout_s
        fd: int | None = None
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"{os.getpid()}\n".encode("ascii", errors="replace"))
                break
            except FileExistsError:
                try:
                    age = time.time() - lock_path.stat().st_mtime
                    if age > 30.0:
                        lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out acquiring state lock: {lock_path}")
                time.sleep(0.01)
        try:
            yield
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _resolve_config(self) -> dict[str, Any]:
        if self._config_loader_fn is not None:
            try:
                cfg = self._config_loader_fn()
                return cfg if isinstance(cfg, dict) else {}
            except Exception as exc:
                self._record_diagnostic("resolve_config", f"{type(exc).__name__}: {exc}")
                return {}
        if _config_loader is not None and hasattr(_config_loader, "resolve_jev_config"):
            try:
                cfg = _config_loader.resolve_jev_config()
                return cfg if isinstance(cfg, dict) else {}
            except Exception as exc:
                self._record_diagnostic("resolve_config", f"{type(exc).__name__}: {exc}")
                return {}
        return {}

    def _live_hook_enabled(self) -> bool:
        cfg = self._resolve_config()
        jev_cfg = cfg.get("jev") if isinstance(cfg.get("jev"), Mapping) else cfg
        if not isinstance(jev_cfg, Mapping):
            return False
        if jev_cfg.get("enabled") is not True:
            return False
        hooks = jev_cfg.get("live_hooks")
        if not isinstance(hooks, Mapping):
            return False
        return bool(hooks.get("watch_ingest", False) or hooks.get("watch", False))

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

    def _refund_reservation(
        self,
        watch_id: str,
        *,
        requests: int = 0,
        input_units: int = 0,
        nbytes: int = 0,
        in_flight: int = 0,
    ) -> None:
        usage = self._state["usage"].setdefault(watch_id, _zero_usage())
        global_used = self._state["metrics"]["budget_used"]
        req_r = max(0, int(requests))
        units_r = max(0, int(input_units))
        bytes_r = max(0, int(nbytes))
        inf_r = max(0, int(in_flight))
        usage["requests"] = max(0, usage["requests"] - req_r)
        usage["input_units"] = max(0, usage["input_units"] - units_r)
        usage["bytes"] = max(0, usage["bytes"] - bytes_r)
        usage["in_flight"] = max(0, usage["in_flight"] - inf_r)
        global_used["requests"] = max(0, global_used["requests"] - req_r)
        global_used["input_units"] = max(0, global_used["input_units"] - units_r)
        global_used["bytes"] = max(0, global_used["bytes"] - bytes_r)
        global_used["in_flight"] = max(0, global_used["in_flight"] - inf_r)

    def _reconcile_budget(
        self,
        watch_id: str,
        *,
        elapsed_ms: int,
        in_flight_release: int = 1,
        actual_input_units: int | None = None,
        reserved_input_units: int = 0,
        extra_requests: int = 0,
        actual_retries: int = 0,
    ) -> None:
        usage = self._state["usage"].setdefault(watch_id, _zero_usage())
        usage["in_flight"] = max(0, usage["in_flight"] - in_flight_release)
        usage["elapsed_ms"] += max(0, elapsed_ms)
        global_used = self._state["metrics"]["budget_used"]
        global_used["in_flight"] = max(0, global_used["in_flight"] - in_flight_release)
        global_used["elapsed_ms"] += max(0, elapsed_ms)
        if extra_requests > 0:
            usage["requests"] += int(extra_requests)
            global_used["requests"] += int(extra_requests)
        if actual_retries > 0:
            usage["retries"] += int(actual_retries)
            global_used["retries"] += int(actual_retries)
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
        call_id: str | None = None,
        model: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> WakeDelivery | None:
        watch_id = str(watch["watch_id"])
        dedup_key = f"{watch_id}|{evidence_revision}|{transition}"
        if dedup_key in self._state["dedup_keys"]:
            return None
        delivery_id = self._make_delivery_id(watch_id, evidence_revision, transition)
        now_iso = _utc_now_iso()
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
            "created_utc": now_iso,
            "matched_at_utc": now_iso,
            "wake_dispatched_at_utc": None,
            "wake_dispatch_receipt": None,
            "wake_status": "pending",
            "wake_error": None,
            "acked_at_utc": None,
            "wake_latency_ms": None,
            "ack_latency_ms": None,
            "call_id": call_id,
            "model": model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
        self._state["deliveries"][delivery_id] = rec
        self._state["dedup_keys"].append(dedup_key)
        self._state["cursors"][watch_id] = cursor
        if watch_id in self._state["watches"]:
            self._state["watches"][watch_id]["last_cursor"] = cursor
        return _delivery_from_record(rec)

    def _invoke_ask_pack_with_meta(
        self,
        *,
        text: str,
        questions: list[dict[str, Any]],
        model: str,
        verify_order: bool,
        rubric_version: str | None,
        caller_scope: str = "jev_watch",
        transport: Callable[..., Any] | None,
        live: bool,
        max_retries: int | None = None,
        parent_event_id: str | None = None,
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
        """Dispatch a coalesced ask_pack call and return (normalized_resp, ver_state, meta)."""
        meta: dict[str, Any] = {
            "attempts": 0,
            "call_id": None,
            "model": None,
            "input_tokens": None,
            "output_tokens": None,
            "retries": 0,
            "review_needed": False,
        }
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
            if max_retries is not None:
                payload["max_retries"] = max_retries
            if parent_event_id is not None:
                payload["parent_event_id"] = parent_event_id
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
                if max_retries is not None and "max_retries" in sig.parameters:
                    kwargs["max_retries"] = max_retries
                if parent_event_id is not None and "parent_event_id" in sig.parameters:
                    kwargs["parent_event_id"] = parent_event_id
                resp = transport(**kwargs)
            meta["attempts"] = 1
            if isinstance(resp, Mapping):
                norm = dict(resp)
                usage = norm.get("usage") if isinstance(norm.get("usage"), Mapping) else {}
                call_id_val = norm.get("call_id")
                if call_id_val is not None:
                    meta["call_id"] = str(call_id_val)
                model_val = norm.get("answered_model") or norm.get("model") or norm.get("requested_model")
                if model_val is not None:
                    meta["model"] = str(model_val)
                in_tok = norm.get("input_tokens") if norm.get("input_tokens") is not None else usage.get("input_tokens")
                if isinstance(in_tok, int) and not isinstance(in_tok, bool):
                    meta["input_tokens"] = in_tok
                out_tok = norm.get("output_tokens") if norm.get("output_tokens") is not None else usage.get("output_tokens")
                if isinstance(out_tok, int) and not isinstance(out_tok, bool):
                    meta["output_tokens"] = out_tok
                meta["review_needed"] = bool(norm.get("review_needed") is True)
                return norm, "transport", meta
            call_id_val = getattr(resp, "call_id", None)
            if call_id_val is not None:
                meta["call_id"] = str(call_id_val)
            model_val = getattr(resp, "answered_model", None) or getattr(resp, "model", None) or getattr(resp, "requested_model", None)
            if model_val is not None:
                meta["model"] = str(model_val)
            in_tok = getattr(resp, "input_tokens", None)
            if isinstance(in_tok, int) and not isinstance(in_tok, bool):
                meta["input_tokens"] = in_tok
            out_tok = getattr(resp, "output_tokens", None)
            if isinstance(out_tok, int) and not isinstance(out_tok, bool):
                meta["output_tokens"] = out_tok
            return {"answers": resp}, "transport", meta

        if not live:
            return None, "offline", meta
        if not self._live_hook_enabled():
            return None, "live_hook_disabled", meta
        if not hasattr(jev_adapter, "compute_judgment_cache_key"):
            return None, "adapter_missing_cache_key", meta
        ask_fn = getattr(jev_adapter, "ask_pack", None)
        if not callable(ask_fn):
            return None, "adapter_unavailable", meta
        sig = inspect.signature(ask_fn)
        if "state" in sig.parameters:
            kwargs = {"state": {"text": text}, "questions": questions, "model": model}
        else:
            kwargs = {"text": text, "questions": questions, "model": model}
        if "caller_scope" in sig.parameters:
            kwargs["caller_scope"] = caller_scope
        if "verify_order" in sig.parameters:
            kwargs["verify_order"] = verify_order
        if "rubric_version" in sig.parameters:
            kwargs["rubric_version"] = rubric_version
        if max_retries is not None and "max_retries" in sig.parameters:
            kwargs["max_retries"] = max_retries
        if parent_event_id is not None and "parent_event_id" in sig.parameters:
            kwargs["parent_event_id"] = parent_event_id

        try:
            resp = ask_fn(**kwargs)
        except Exception as exc:
            err_msg = _redact_text(str(exc))[:160]
            meta["attempts"] = 1
            return None, f"transport_error:{err_msg}", meta

        norm_resp, ver_state = _normalize_ask_pack_response(resp, default_state="live")
        attempts_val = getattr(resp, "attempts", None)
        if isinstance(attempts_val, int) and not isinstance(attempts_val, bool):
            meta["attempts"] = max(0, attempts_val)
        else:
            meta["attempts"] = 1 if norm_resp is not None else 0
        call_id_val = getattr(resp, "call_id", None)
        if call_id_val is None and isinstance(norm_resp, Mapping):
            call_id_val = norm_resp.get("call_id")
        if call_id_val is not None:
            meta["call_id"] = str(call_id_val)
        model_val = (
            getattr(resp, "answered_model", None)
            or getattr(resp, "model", None)
            or getattr(resp, "requested_model", None)
        )
        if model_val is None and isinstance(norm_resp, Mapping):
            model_val = (
                norm_resp.get("answered_model")
                or norm_resp.get("model")
                or norm_resp.get("requested_model")
            )
        if model_val is not None:
            meta["model"] = str(model_val)
        input_tokens_val = getattr(resp, "input_tokens", None)
        if input_tokens_val is None and isinstance(norm_resp, Mapping):
            input_tokens_val = norm_resp.get("input_tokens")
        if isinstance(input_tokens_val, int) and not isinstance(input_tokens_val, bool):
            meta["input_tokens"] = input_tokens_val
        output_tokens_val = getattr(resp, "output_tokens", None)
        if output_tokens_val is None and isinstance(norm_resp, Mapping):
            output_tokens_val = norm_resp.get("output_tokens")
        if isinstance(output_tokens_val, int) and not isinstance(output_tokens_val, bool):
            meta["output_tokens"] = output_tokens_val
        ver_detail = getattr(resp, "verification_detail", None)
        if isinstance(ver_detail, Mapping):
            p1_att = int(ver_detail.get("pass1_attempts") or 0)
            p2_att = int(ver_detail.get("pass2_attempts") or 0)
            passes = int(ver_detail.get("passes_sent") or 0)
            if passes > 0:
                meta["retries"] = max(0, p1_att + p2_att - passes)
            else:
                base_calls = 2 if (verify_order and ver_state == "verified") else 1
                meta["retries"] = max(0, meta["attempts"] - base_calls)
        else:
            base_calls = 2 if (verify_order and ver_state == "verified") else 1
            meta["retries"] = max(0, meta["attempts"] - base_calls)
        review_needed = False
        if isinstance(norm_resp, Mapping) and norm_resp.get("review_needed") is True:
            review_needed = True
        ans_attr = getattr(resp, "answer", None)
        if isinstance(ans_attr, Mapping) and ans_attr.get("review_needed") is True:
            review_needed = True
        meta["review_needed"] = review_needed
        return norm_resp, _redact_text(ver_state), meta

    def _invoke_ask_pack(
        self,
        *,
        text: str,
        questions: list[dict[str, Any]],
        model: str,
        verify_order: bool,
        rubric_version: str | None,
        caller_scope: str = "jev_watch",
        transport: Callable[..., Any] | None,
        live: bool,
        max_retries: int | None = None,
        parent_event_id: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """Dispatch a coalesced ask_pack call via transport or gated live adapter."""
        norm_resp, ver_state, _meta = self._invoke_ask_pack_with_meta(
            text=text,
            questions=questions,
            model=model,
            verify_order=verify_order,
            rubric_version=rubric_version,
            caller_scope=caller_scope,
            transport=transport,
            live=live,
            max_retries=max_retries,
            parent_event_id=parent_event_id,
        )
        return norm_resp, ver_state

    def ingest_event(
        self,
        event: Mapping[str, Any],
        *,
        transport: Callable[..., Any] | None = None,
        live: bool = False,
        parent_event_id: str | None = None,
    ) -> list[WakeDelivery]:
        # Handle integer ID 0 safely — never use bool(event.get("id")).
        if event.get("id") is None:
            raise ValueError("event must include a non-None 'id'")
        event_id = str(event["id"])
        effective_parent_event_id = (
            str(parent_event_id)
            if parent_event_id is not None
            else (
                str(event["parent_event_id"])
                if event.get("parent_event_id") is not None
                else event_id
            )
        )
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
                    str(watch.get("principal") or ""),
                    evidence_revision,
                    str(watch.get("scope") or ""),
                    str(watch.get("model") or ""),
                    bool(watch.get("verify_order", False)),
                    watch.get("rubric_version"),
                    _deadline_bucket(str(watch.get("expires_utc") or "")),
                )
                batches.setdefault(key, []).append(watch)

            for key, group in batches.items():
                _, _, scope_group, model, verify_order, rubric_version, _ = key
                admitted: list[tuple[dict[str, Any], int, int, list[Any], bool]] = []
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
                            sep_bytes = 1 if kept else 0
                            tb = len(tile.text.encode("utf-8"))
                            if acc_units + tu > max_units or acc_bytes + sep_bytes + tb > max_bytes:
                                is_partial = True
                                break
                            kept.append(tile)
                            acc_units += tu
                            acc_bytes += sep_bytes + tb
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
                        nbytes=eval_bytes,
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
                    admitted.append((watch, est_units, eval_bytes, selected_tiles, is_partial))

                if not admitted:
                    continue

                unreleased: dict[int, tuple[str, int, int]] = {
                    id(entry): (str(entry[0]["watch_id"]), entry[1], entry[2])
                    for entry in admitted
                }
                try:
                    # Partition admitted watches by exact selected tile sequence so
                    # registration order never changes the evaluated evidence slice.
                    subgroups: dict[tuple[Any, ...], list[tuple[dict[str, Any], int, int, list[Any], bool]]] = {}
                    for entry in admitted:
                        sel_tiles_entry = entry[3]
                        tile_key = tuple(
                            (
                                getattr(t, "path", ""),
                                getattr(t, "start_line", None),
                                getattr(t, "end_line", None),
                                getattr(t, "text", ""),
                            )
                            for t in sel_tiles_entry
                        )
                        subgroups.setdefault(tile_key, []).append(entry)

                    for subgroup in subgroups.values():
                        # Recheck expiry immediately before building/dispatching this subgroup.
                        pre_now = _utc_now()
                        active_subgroup: list[tuple[dict[str, Any], int, int, list[Any], bool]] = []
                        for entry in subgroup:
                            watch, est_units, reserved_bytes, _sel_tiles, _is_partial = entry
                            wid = str(watch["watch_id"])
                            if _is_expired(str(watch.get("expires_utc") or ""), now=pre_now):
                                self._refund_reservation(
                                    wid,
                                    requests=1,
                                    input_units=est_units,
                                    nbytes=reserved_bytes,
                                    in_flight=1,
                                )
                                unreleased.pop(id(entry), None)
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
                            active_subgroup.append(entry)

                        if not active_subgroup:
                            continue

                        # Build ONE coalesced question pack with collision-free wire IDs.
                        questions, wire_to_owner = _build_wire_pack(active_subgroup)
                        combined_tiles = active_subgroup[0][3]
                        payload_text = "\n".join(t.text for t in combined_tiles) if combined_tiles else text
                        caller_scope = "jev_watch"

                        min_rem_req = min(
                            max(
                                0,
                                int(w["budget"]["max_requests"])
                                - self._state["usage"][str(w["watch_id"])]["requests"],
                            )
                            for w, _, _, _, _ in active_subgroup
                        )
                        max_allowed_retries = min(
                            min(int(w["budget"].get("max_retries", 1)) for w, _, _, _, _ in active_subgroup),
                            min_rem_req,
                        )

                        start_mono = time.monotonic()
                        try:
                            resp, ver_state, meta = self._invoke_ask_pack_with_meta(
                                text=payload_text,
                                questions=questions,
                                model=model,
                                verify_order=verify_order,
                                rubric_version=rubric_version,
                                caller_scope=caller_scope,
                                transport=transport,
                                live=live,
                                max_retries=max_allowed_retries,
                                parent_event_id=effective_parent_event_id,
                            )
                        except Exception as exc:
                            err_msg = _redact_text(str(exc))[:160]
                            resp = None
                            ver_state = f"transport_error:{err_msg}"
                            meta = {
                                "attempts": 1,
                                "call_id": None,
                                "model": None,
                                "input_tokens": None,
                                "output_tokens": None,
                                "retries": 0,
                                "review_needed": False,
                            }
                        elapsed_ms = int((time.monotonic() - start_mono) * 1000)
                        ver_state = _redact_text(ver_state)
                        actual_attempts = int(meta.get("attempts") or 0)
                        actual_retries = int(meta.get("retries") or 0)
                        actual_call_id = meta.get("call_id")
                        actual_model = meta.get("model")
                        actual_input_tokens = meta.get("input_tokens")
                        actual_output_tokens = meta.get("output_tokens")
                        no_dispatch = resp is None and actual_attempts == 0 and ver_state in _NO_DISPATCH_STATES

                        if resp is not None:
                            self._state["metrics"]["batches_dispatched"] += 1
                            self._state["metrics"]["model_calls"] += actual_attempts if actual_attempts > 0 else 1
                            self._state["metrics"]["coalesced_watches"] += len(active_subgroup)
                        elif not no_dispatch and actual_attempts > 0:
                            self._state["metrics"]["model_calls"] += actual_attempts

                        raw_answers: dict[str, Any] = (
                            _extract_raw_answers(resp) if isinstance(resp, Mapping) else {}
                        )
                        per_watch_answers: list[dict[str, Any]] = [{} for _ in active_subgroup]
                        for wire_id, val in raw_answers.items():
                            if isinstance(wire_id, str) and wire_id in wire_to_owner:
                                owner_idx, orig_qid = wire_to_owner[wire_id]
                                per_watch_answers[owner_idx][orig_qid] = val

                        resp_review_needed = bool(meta.get("review_needed"))
                        if isinstance(resp, Mapping):
                            if resp.get("review_needed") is True:
                                resp_review_needed = True
                            inner_ans = resp.get("answer")
                            if isinstance(inner_ans, Mapping) and inner_ans.get("review_needed") is True:
                                resp_review_needed = True

                        post_now = _utc_now()
                        for w_idx, entry in enumerate(active_subgroup):
                            watch, est_units, reserved_bytes, sel_tiles, is_partial = entry
                            wid = str(watch["watch_id"])
                            if no_dispatch:
                                self._refund_reservation(
                                    wid,
                                    requests=1,
                                    input_units=est_units,
                                    nbytes=reserved_bytes,
                                    in_flight=1,
                                )
                            else:
                                extra_req = max(0, actual_attempts - 1) if actual_attempts > 0 else 0
                                self._reconcile_budget(
                                    wid,
                                    elapsed_ms=elapsed_ms,
                                    in_flight_release=1,
                                    actual_input_units=(
                                        actual_input_tokens
                                        if isinstance(actual_input_tokens, int)
                                        else None
                                    ),
                                    reserved_input_units=est_units,
                                    extra_requests=extra_req,
                                    actual_retries=actual_retries,
                                )
                            unreleased.pop(id(entry), None)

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
                                    transition=_redact_text(f"unavailable:{ver_state}"),
                                    answer=None,
                                    verification_state=ver_state,
                                    cursor=event_id,
                                    call_id=actual_call_id,
                                    model=actual_model,
                                    input_tokens=actual_input_tokens,
                                    output_tokens=actual_output_tokens,
                                )
                                if d is not None:
                                    deliveries_to_emit.append(d)
                                continue

                            # Demultiplex strictly via wire_to_owner reverse mapping.
                            watch_answers = per_watch_answers[w_idx]
                            primary_answer, missing_field = _resolve_watch_primary_answer(
                                watch, watch_answers
                            )

                            review_needed = resp_review_needed or (
                                isinstance(primary_answer, Mapping)
                                and primary_answer.get("review_needed") is True
                            )
                            verification_failed = (
                                review_needed
                                or ver_state in _FAILED_VERIFICATION_STATES
                                or (verify_order and ver_state != "verified")
                            )

                            if verification_failed:
                                if ver_state in _UNAVAILABLE_VERIFICATION_STATES:
                                    outcome: WatchOutcome = "unavailable"
                                    transition = f"verification_{ver_state}"
                                elif ver_state in _FAILED_VERIFICATION_STATES or (
                                    verify_order and ver_state != "verified"
                                ):
                                    outcome = "abstain"
                                    transition = f"verification_{ver_state}"
                                else:
                                    outcome = "abstain"
                                    transition = "review_needed"
                            elif is_partial:
                                outcome = "partial"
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
                            elif missing_field:
                                outcome = "abstain"
                                transition = "missing_field"
                            else:
                                outcome, transition = _eval_wake_predicate(
                                    watch.get("wake_predicate") or {}, primary_answer
                                )

                            d = self._record_delivery(
                                watch=watch,
                                evidence_ref=evidence_ref,
                                evidence_revision=evidence_revision,
                                outcome=outcome,
                                transition=_redact_text(transition),
                                answer=primary_answer,
                                verification_state=ver_state,
                                cursor=event_id,
                                call_id=actual_call_id,
                                model=actual_model,
                                input_tokens=actual_input_tokens,
                                output_tokens=actual_output_tokens,
                            )
                            if d is not None:
                                deliveries_to_emit.append(d)
                finally:
                    for rem_wid, rem_units, rem_bytes in list(unreleased.values()):
                        self._refund_reservation(
                            rem_wid,
                            requests=1,
                            input_units=rem_units,
                            nbytes=rem_bytes,
                            in_flight=1,
                        )
                    unreleased.clear()

            # Persist event cursor + pending deliveries BEFORE invoking wake_callback.
            self._persist()

        if self._wake_callback is not None:
            ledger_path = _resolve_routing_ledger_path(self.state_path, self._ledger_path)
            for delivery in deliveries_to_emit:
                dispatched_at = _utc_now_iso()
                cb_exc: Exception | None = None
                try:
                    cb_result = self._wake_callback(delivery)
                except Exception as exc:
                    cb_exc = exc
                    err_text = _redact_text(str(exc))
                    wake_status = "failed"
                    wake_error: str | None = err_text
                    receipt: dict[str, Any] = {
                        "transport": "callback",
                        "status": "failed",
                        "error": err_text,
                        "dispatch_id": None,
                    }
                else:
                    if isinstance(cb_result, Mapping):
                        receipt = dict(cb_result)
                        raw_status = str(receipt.get("status") or "").strip().lower()
                        if raw_status in ("failed", "error") or receipt.get("ok") is False:
                            wake_status = "failed"
                            wake_error = _redact_text(str(receipt.get("error") or "wake_failed"))
                        else:
                            wake_status = str(receipt.get("status") or "dispatched")
                            wake_error = None
                    else:
                        wake_status = "dispatched"
                        wake_error = None
                        receipt = {
                            "transport": "callback",
                            "status": "dispatched",
                            "dispatch_id": f"cb-{delivery.delivery_id}",
                        }

                with self._lock, self._file_lock():
                    disk_state = self._load_state()
                    rec = disk_state["deliveries"].get(delivery.delivery_id)
                    if rec is None:
                        rec = self._state["deliveries"].get(delivery.delivery_id)
                        if rec is not None:
                            disk_state["deliveries"][delivery.delivery_id] = dict(rec)
                            rec = disk_state["deliveries"][delivery.delivery_id]
                    if rec is not None:
                        matched_at = rec.get("matched_at_utc") or rec.get("created_utc")
                        if matched_at and _parse_utc(dispatched_at) < _parse_utc(matched_at):
                            dispatched_at = matched_at
                        rec["wake_dispatched_at_utc"] = dispatched_at
                        rec["wake_dispatch_receipt"] = receipt
                        rec["wake_status"] = wake_status
                        rec["wake_error"] = wake_error
                        rec["wake_latency_ms"] = _latency_ms(matched_at, dispatched_at)
                        self._state = disk_state
                        self._persist()
                        _append_routing_ledger(
                            ledger_path,
                            {
                                "event": "wake_dispatch",
                                "delivery_id": delivery.delivery_id,
                                "watch_id": delivery.watch_id,
                                "subscriber": delivery.subscriber,
                                "matched_at_utc": matched_at,
                                "wake_dispatched_at_utc": dispatched_at,
                                "wake_status": wake_status,
                                "wake_error": wake_error,
                                "wake_dispatch_receipt": receipt,
                                "wake_latency_ms": rec["wake_latency_ms"],
                                "acked": bool(rec.get("acked", False)),
                                "call_id": rec.get("call_id"),
                                "model": rec.get("model"),
                                "input_tokens": rec.get("input_tokens"),
                                "output_tokens": rec.get("output_tokens"),
                            },
                        )
                if cb_exc is not None:
                    raise cb_exc

        return deliveries_to_emit

    def ack_delivery(self, delivery_id: str, *, principal: str) -> dict[str, Any]:
        with self._lock, self._file_lock():
            if self.state_path.exists():
                self._state = self._load_state()
            rec = self._state["deliveries"].get(delivery_id)
            if rec is None:
                raise KeyError(f"delivery not found: {delivery_id}")
            watch = self._state["watches"].get(rec["watch_id"])
            if watch is None or watch.get("principal") != principal:
                raise PermissionError(f"principal mismatch for delivery {delivery_id}")
            acked_at = _utc_now_iso()
            base_ts = rec.get("wake_dispatched_at_utc") or rec.get("matched_at_utc") or rec.get("created_utc")
            if base_ts and _parse_utc(acked_at) < _parse_utc(base_ts):
                acked_at = base_ts
            rec["acked"] = True
            rec["acked_at_utc"] = acked_at
            rec["ack_latency_ms"] = _latency_ms(base_ts, acked_at)
            self._persist()
            ledger_path = _resolve_routing_ledger_path(self.state_path, self._ledger_path)
            _append_routing_ledger(
                ledger_path,
                {
                    "event": "delivery_ack",
                    "delivery_id": delivery_id,
                    "watch_id": rec["watch_id"],
                    "subscriber": rec["subscriber"],
                    "matched_at_utc": rec.get("matched_at_utc"),
                    "wake_dispatched_at_utc": rec.get("wake_dispatched_at_utc"),
                    "acked_at_utc": acked_at,
                    "wake_latency_ms": rec.get("wake_latency_ms"),
                    "ack_latency_ms": rec["ack_latency_ms"],
                    "acked": True,
                },
            )
            return json.loads(json.dumps(rec))

    def replay_pending(self, *, max_items: int = 50) -> list[WakeDelivery]:
        limit = max(0, int(max_items))
        if limit == 0:
            return []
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


def _summarize_outcomes(items: Sequence[Mapping[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for item in items:
        outcome = str(item.get("outcome") or "unknown")
        counts[outcome] = counts.get(outcome, 0) + 1
    return ",".join(f"{k}={counts[k]}" for k in sorted(counts))


def format_watch_summary(command: str, payload: Any) -> str:
    """Format a compact, single-line, secret-redacted summary for CLI output."""
    if command == "register" and isinstance(payload, Mapping):
        line = (
            f"register watch_id={payload.get('watch_id', '')} "
            f"status={payload.get('status', '')} "
            f"principal={payload.get('principal', '')} "
            f"scope={payload.get('scope', '')} "
            f"expires={payload.get('expires_utc', '')}"
        )
    elif command == "inspect" and isinstance(payload, Mapping):
        usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else {}
        line = (
            f"inspect watch_id={payload.get('watch_id', '')} "
            f"status={payload.get('status', '')} "
            f"principal={payload.get('principal', '')} "
            f"scope={payload.get('scope', '')} "
            f"requests={usage.get('requests', 0)} "
            f"expires={payload.get('expires_utc', '')}"
        )
    elif command == "list" and isinstance(payload, list):
        if not payload:
            line = "list count=0"
        else:
            entries = [
                f"{rec.get('watch_id', '')}:{rec.get('status', '')}"
                for rec in payload
                if isinstance(rec, Mapping)
            ]
            line = f"list count={len(payload)} watches={','.join(entries)}"
    elif command == "cancel" and isinstance(payload, Mapping):
        line = (
            f"cancel watch_id={payload.get('watch_id', '')} "
            f"status={payload.get('status', '')} "
            f"principal={payload.get('principal', '')}"
        )
    elif command == "resume" and isinstance(payload, Mapping):
        line = (
            f"resume watch_id={payload.get('watch_id', '')} "
            f"status={payload.get('status', '')} "
            f"principal={payload.get('principal', '')} "
            f"expires={payload.get('expires_utc', '')}"
        )
    elif command == "ingest" and isinstance(payload, list):
        if not payload:
            line = "ingest deliveries=0"
        else:
            dict_items = [item for item in payload if isinstance(item, Mapping)]
            outcomes = _summarize_outcomes(dict_items)
            ids = ",".join(str(item.get("delivery_id", "")) for item in dict_items)
            line = f"ingest deliveries={len(payload)} outcomes={outcomes} ids={ids}"
    elif command == "ack" and isinstance(payload, Mapping):
        line = (
            f"ack delivery_id={payload.get('delivery_id', '')} "
            f"watch_id={payload.get('watch_id', '')} "
            f"acked={payload.get('acked', False)} "
            f"outcome={payload.get('outcome', '')}"
        )
    elif command == "replay" and isinstance(payload, list):
        if not payload:
            line = "replay pending=0"
        else:
            dict_items = [item for item in payload if isinstance(item, Mapping)]
            outcomes = _summarize_outcomes(dict_items)
            ids = ",".join(str(item.get("delivery_id", "")) for item in dict_items)
            line = f"replay pending={len(payload)} outcomes={outcomes} ids={ids}"
    else:
        line = f"{command} payload={type(payload).__name__}"

    single_line = " ".join(line.splitlines())
    return _redact_text(single_line)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Jev persistent semantic watch service")
    parser.add_argument("--state", default=None, help="Path to watch state JSON file")
    parser.add_argument("--summary", action="store_true", default=False, help="Emit compact single-line summary output")
    state_parent = argparse.ArgumentParser(add_help=False)
    state_parent.add_argument("--state", default=argparse.SUPPRESS, help="Path to watch state JSON file")
    state_parent.add_argument("--summary", action="store_true", default=argparse.SUPPRESS, help="Emit compact single-line summary output")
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
    p_ing.add_argument(
        "--wake-transport",
        choices=("none", "org_bus"),
        default=None,
        help="Wake delivery transport (defaults to org_bus with --live, none otherwise)",
    )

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

    wake_callback: Callable[[WakeDelivery], Any] | None = None
    if args.command == "ingest":
        selected_transport = args.wake_transport
        if selected_transport is None:
            selected_transport = "org_bus" if bool(args.live) else "none"
        if selected_transport == "org_bus":
            wake_callback = _make_org_bus_wake_callback()
    def _emit(command: str, payload: Any) -> None:
        if bool(getattr(args, "summary", False)):
            print(format_watch_summary(command, payload))
        else:
            print(json.dumps(payload, indent=2))

    service = WatchService(args.state, wake_callback=wake_callback)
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
            _emit("register", service.register(spec))
            return 0
        if args.command == "inspect":
            rec = service.inspect(args.watch_id)
            if rec is None:
                if bool(getattr(args, "summary", False)):
                    _emit_summary({"error": "watch_not_found"})
                else:
                    print(json.dumps({"error": "watch_not_found"}))
                return 1
            if args.principal is not None and rec.get("principal") != args.principal:
                raise PermissionError(f"principal mismatch for watch {args.watch_id}")
            _emit("inspect", rec)
            return 0
        if args.command == "list":
            recs = service.list_watches(
                principal=args.principal,
                active_only=not args.include_inactive,
            )
            _emit("list", recs)
            return 0
        if args.command == "cancel":
            _emit("cancel", service.cancel(args.watch_id, principal=args.principal))
            return 0
        if args.command == "resume":
            _emit(
                "resume",
                service.resume(
                    args.watch_id,
                    principal=args.principal,
                    new_expires_utc=args.new_expires_utc,
                ),
            )
            return 0
        if args.command == "ingest":
            ev_arg = args.event_json
            ev_path = Path(ev_arg)
            event = json.loads(ev_path.read_text(encoding="utf-8-sig")) if ev_path.is_file() else json.loads(ev_arg)
            deliveries = service.ingest_event(event, live=bool(args.live))
            _emit("ingest", [asdict(d) for d in deliveries])
            if any(d.outcome in ("unavailable", "budget_exhausted") for d in deliveries):
                return 1
            return 0
        if args.command == "ack":
            _emit("ack", service.ack_delivery(args.delivery_id, principal=args.principal))
            return 0
        if args.command == "replay":
            deliveries = service.replay_pending(max_items=args.max_items)
            _emit("replay", [asdict(d) for d in deliveries])
            return 0
    except (KeyError, PermissionError, ValueError, json.JSONDecodeError) as exc:
        if bool(getattr(args, "summary", False)):
            _emit_summary({"error": _redact_text(str(exc))})
        else:
            print(json.dumps({"error": _redact_text(str(exc))}))
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
