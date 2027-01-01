"""Digest coalescer for Exorcism E7 Core Comms v2.

Batches low-priority progress, merge, and digest envelopes onto a lock-protected
JSONL blackboard without waking @l0 on individual ticks, and atomically flushes
pending items into a single concise DIGEST envelope on milestone or wave completion.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Iterator

from fractalpus.comms.directory import resolve_comms_ops_dir
from fractalpus.comms.envelope import (
    CommsEnvelopeV1,
    EnvelopeKind,
    EnvelopePriority,
    make_envelope,
    redact_payload,
)

__all__ = [
    "DEFAULT_MILESTONE_BATCH_SIZE",
    "DigestCoalescer",
    "append_digest",
    "flush_digest",
    "list_pending_digests",
]

DEFAULT_MILESTONE_BATCH_SIZE: int = 5
_BLACKBOARD_FILENAME = "comms_digest_blackboard.jsonl"
_STATE_FILENAME = "comms_digest_state.json"
_LOCK_FILENAME = "comms_digest_state.lock"
_STIGMERGIC_FILENAME = "comms_stigmergic_blackboard.json"

_SECRET_TEXT_PATTERNS = (
    re.compile(r"(?i)(gh[pousr]_[A-Za-z0-9_]{10,})"),
    re.compile(r"(?i)(sk-[A-Za-z0-9_-]{12,})"),
    re.compile(r"(?i)(AIza[0-9A-Za-z_-]{20,})"),
    re.compile(r"(?i)(Bearer\s+[A-Za-z0-9._~+/=-]{8,})"),
    re.compile(
        r"(?i)\b(api[_-]?key|token|secret|password|passwd|pwd|private[_-]?key|"
        r"access[_-]?token|auth[_-]?token|client[_-]?secret)\s*([:=])\s*([^\s,;\"']+)"
    ),
)


def _fallback_redact_secret_text(text: str, max_len: int = 240) -> str:
    cleaned = str(text or "")
    for pat in _SECRET_TEXT_PATTERNS:
        if pat.groups >= 3:
            cleaned = pat.sub(r"\1\2[REDACTED]", cleaned)
        else:
            cleaned = pat.sub("[REDACTED]", cleaned)
    if max_len > 0 and len(cleaned) > max_len:
        return cleaned[: max(0, max_len - 3)] + "..."
    return cleaned


def _fallback_read_json_file(path: str | Path, default: Any = None) -> Any:
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    except UnicodeDecodeError as exc:
        raise ValueError(f"Corrupt non-UTF-8 JSON file: {target}") from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Corrupt JSON file: {target}: {exc}") from exc


def _fallback_atomic_write_json(path: Path, data: Any, indent: int = 2) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, indent=indent, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextmanager
def _fallback_file_lock(lock_path: Path, timeout_s: float = 0.5) -> Iterator[None]:
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise ValueError(f"timeout_s must be a positive finite number, got {timeout_s!r}")
    timeout_val = float(timeout_s)
    if not math.isfinite(timeout_val) or timeout_val <= 0.0:
        raise ValueError(f"timeout_s must be a positive finite number, got {timeout_s!r}")
    target = Path(lock_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.05, timeout_val)
    acquired_fd: int | None = None
    while True:
        try:
            acquired_fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(acquired_fd, f"{os.getpid()}\n".encode("ascii", errors="ignore"))
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                try:
                    age = time.time() - target.stat().st_mtime
                    if age > max(5.0, timeout_val * 2.0):
                        target.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                raise TimeoutError(f"Timed out acquiring lock {target} after {timeout_val}s")
            time.sleep(0.01)
    try:
        yield
    finally:
        if acquired_fd is not None:
            try:
                os.close(acquired_fd)
            except OSError:
                pass
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass


def _ensure_lock_path(target: Path) -> Path:
    """Return ``target`` unchanged if it already ends with ``.lock`` (case-insensitive)."""
    if target.name.lower().endswith(".lock"):
        return target
    return target.parent / f"{target.name}.lock"


def _fallback_append_jsonl_locked(
    path: Path, record: dict[str, Any], lock_timeout_s: float = 0.5
) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"
    lock_file = _ensure_lock_path(target)
    with _fallback_file_lock(lock_file, timeout_s=lock_timeout_s):
        with target.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())


def _fallback_resolve_ops_dir(repo_root: str | Path | None = None) -> Path:
    base = Path(repo_root) if repo_root is not None else Path.cwd()
    return base / ".ops"


try:
    from hooks._hook_envelope import (  # type: ignore[import-not-found]
        append_jsonl_locked,
        atomic_write_json,
        file_lock,
        read_json_file,
        redact_secret_text,
        resolve_ops_dir,
    )
except Exception:
    append_jsonl_locked = _fallback_append_jsonl_locked
    atomic_write_json = _fallback_atomic_write_json
    file_lock = _fallback_file_lock
    read_json_file = _fallback_read_json_file
    redact_secret_text = _fallback_redact_secret_text
    resolve_ops_dir = _fallback_resolve_ops_dir


def _utc_now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _coerce_envelope(envelope: CommsEnvelopeV1 | dict[str, Any]) -> CommsEnvelopeV1:
    if isinstance(envelope, CommsEnvelopeV1):
        return envelope
    if isinstance(envelope, dict):
        return CommsEnvelopeV1.from_dict(envelope)
    raise TypeError(f"Expected CommsEnvelopeV1 or dict, got {type(envelope).__name__}")


def _validate_batch_size(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"milestone_batch_size must be a positive integer, got {value!r}")
    return value


def _emit_comms_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.comms.coalescer"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"comms:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


class DigestCoalescer:
    """Lock-backed digest coalescer with idempotency tracking and blackboard mirroring."""

    def __init__(
        self,
        ops_dir: str | Path | None = None,
        *,
        milestone_batch_size: int = DEFAULT_MILESTONE_BATCH_SIZE,
        mirror_blackboard: bool = True,
    ) -> None:
        self.milestone_batch_size = _validate_batch_size(milestone_batch_size)
        self.mirror_blackboard = bool(mirror_blackboard)
        self.ops_dir: Path = (
            resolve_comms_ops_dir(ops_dir)
            if ops_dir is not None
            else resolve_comms_ops_dir(resolve_ops_dir())
        )
        self.blackboard_path: Path = self.ops_dir / _BLACKBOARD_FILENAME
        self.state_path: Path = self.ops_dir / _STATE_FILENAME
        self.lock_path: Path = self.ops_dir / _LOCK_FILENAME

    def _load_state_unlocked(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {
                "version": 1,
                "pending": [],
                "flushed_keys": [],
                "last_flushed_at_utc": "",
                "last_flush_reason": "",
            }
        raw = _fallback_read_json_file(self.state_path, default=None)
        if not isinstance(raw, dict):
            raise ValueError(
                f"Corrupt digest state in {self.state_path}: expected JSON object, got {type(raw).__name__}"
            )
        version = raw.get("version", 1)
        if isinstance(version, bool) or not isinstance(version, int) or version != 1:
            raise ValueError(
                f"Unsupported digest state version in {self.state_path}: {version!r}"
            )
        pending_items = raw.get("pending")
        if pending_items is None:
            validated_pending: list[dict[str, Any]] = []
        elif isinstance(pending_items, list) and all(
            isinstance(item, dict) for item in pending_items
        ):
            validated_pending = list(pending_items)
        else:
            raise ValueError(
                f"Invalid digest state 'pending' in {self.state_path}: expected list of dicts"
            )
        flushed_keys = raw.get("flushed_keys")
        if flushed_keys is None:
            validated_flushed: list[str] = []
        elif isinstance(flushed_keys, list) and all(
            isinstance(key, str) for key in flushed_keys
        ):
            validated_flushed = list(flushed_keys)
        else:
            raise ValueError(
                f"Invalid digest state 'flushed_keys' in {self.state_path}: expected list of strings"
            )
        return {
            "version": 1,
            "pending": validated_pending,
            "flushed_keys": validated_flushed,
            "last_flushed_at_utc": str(raw.get("last_flushed_at_utc") or ""),
            "last_flush_reason": str(raw.get("last_flush_reason") or ""),
        }

    def _mirror_to_stigmergic_blackboard(
        self, envelope: CommsEnvelopeV1, record: dict[str, Any]
    ) -> bool:
        if not self.mirror_blackboard:
            return False
        try:
            from fractalpus.blackboard_g1 import BlackboardEntry, StigmergicBlackboard
        except Exception:
            return False
        try:
            bb = StigmergicBlackboard(path=self.ops_dir / _STIGMERGIC_FILENAME)
            kind_str = (
                envelope.kind.value
                if isinstance(envelope.kind, EnvelopeKind)
                else str(envelope.kind)
            )
            author = (
                envelope.sender_cid
                or envelope.sender_role
                or envelope.sender_slot
                or "comms_coalescer"
            )
            summary = redact_secret_text(
                f"[{kind_str}] {envelope.message or envelope.to}",
                max_len=240,
            )
            entry = BlackboardEntry(
                artifact_id=f"comms-digest-{envelope.idempotency_key[:32]}",
                kind="peer_signal",
                author_id=redact_secret_text(author, max_len=120) or "comms_coalescer",
                summary=summary,
                salience=0.5,
                created_at=time.time(),
                ttl_seconds=3600.0,
                scope_tags=("comms", "digest", kind_str.lower()),
                payload=redact_payload(
                    {
                        "envelope_id": envelope.envelope_id,
                        "idempotency_key": envelope.idempotency_key,
                        "kind": kind_str,
                        "to": envelope.to,
                        "recorded_at_utc": record.get("recorded_at_utc", ""),
                    }
                ),
            )
            bb.publish(entry)
            return True
        except Exception:
            return False

    def append(
        self,
        envelope: CommsEnvelopeV1 | dict[str, Any],
        *,
        wave_complete: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(wave_complete, bool):
            raise ValueError(f"wave_complete must be a bool, got {wave_complete!r}")
        env = _coerce_envelope(envelope)
        if not isinstance(env.idempotency_key, str) or not env.idempotency_key.strip():
            raise ValueError("Envelope 'idempotency_key' must be a non-empty string")
        env_dict = env.to_dict()
        idem_key = env.idempotency_key
        record: dict[str, Any] = {
            "envelope_id": str(env_dict.get("envelope_id") or env.envelope_id),
            "idempotency_key": idem_key,
            "kind": str(env_dict.get("kind") or env.kind.value),
            "priority": str(env_dict.get("priority") or env.priority.value),
            "to": redact_secret_text(str(env_dict.get("to") or env.to), max_len=240),
            "sender_cid": redact_secret_text(str(env_dict.get("sender_cid") or ""), max_len=240),
            "sender_role": redact_secret_text(str(env_dict.get("sender_role") or ""), max_len=120),
            "sender_slot": redact_secret_text(str(env_dict.get("sender_slot") or ""), max_len=120),
            "correlation_id": redact_secret_text(
                str(env_dict.get("correlation_id") or ""), max_len=240
            ),
            "timestamp_utc": str(env_dict.get("timestamp_utc") or env.timestamp_utc),
            "message": redact_secret_text(str(env_dict.get("message") or ""), max_len=2000),
            "payload": redact_payload(env_dict.get("payload") or {}),
            "recorded_at_utc": _utc_now_iso(),
            "wave_complete": bool(wave_complete),
        }

        duplicate = False
        with file_lock(self.lock_path, timeout_s=5.0):
            state = self._load_state_unlocked()
            pending_items: list[dict[str, Any]] = state["pending"]
            flushed_set = {str(k) for k in state["flushed_keys"]}
            pending_keys = {str(item.get("idempotency_key") or "") for item in pending_items}

            if idem_key in pending_keys or idem_key in flushed_set:
                duplicate = True
                pending_count = len(pending_items)
            else:
                append_jsonl_locked(self.blackboard_path, record, lock_timeout_s=5.0)
                pending_items.append(record)
                state["pending"] = pending_items
                atomic_write_json(self.state_path, state)
                pending_count = len(pending_items)

        should_flush = bool(
            pending_count > 0
            and (wave_complete or pending_count >= self.milestone_batch_size)
        )
        blackboard_mirrored = False
        if not duplicate:
            blackboard_mirrored = self._mirror_to_stigmergic_blackboard(env, record)

        _emit_comms_decision_effect(
            action="append",
            consumer_id="fractalpus.comms.router",
            activation_mechanism="fractalpus/comms/coalescer.py:DigestCoalescer.append",
            before=f"pending:{pending_count - (0 if duplicate else 1)}",
            after=f"pending:{pending_count}",
            receipt_id=idem_key,
            effective=not duplicate,
            ops_dir=self.ops_dir,
        )

        return {
            "coalesced": True,
            "duplicate": duplicate,
            "pending_count": pending_count,
            "should_flush": should_flush,
            "blackboard_mirrored": blackboard_mirrored,
        }

    def pending(self) -> list[dict[str, Any]]:
        with file_lock(self.lock_path, timeout_s=5.0):
            state = self._load_state_unlocked()
            items = [dict(item) for item in state["pending"]]
        _emit_comms_decision_effect(
            action="pending",
            consumer_id="fractalpus.comms.router",
            activation_mechanism="fractalpus/comms/coalescer.py:DigestCoalescer.pending",
            before="pending_read",
            after=f"pending:{len(items)}",
            receipt_id=f"pending_count:{len(items)}",
            effective=bool(items),
            ops_dir=self.ops_dir,
        )
        return items

    def flush(
        self,
        *,
        reason: str = "explicit",
        sender_cid: str = "",
        target: str = "@l0",
    ) -> CommsEnvelopeV1 | None:
        safe_reason = redact_secret_text(reason or "explicit", max_len=120)
        with file_lock(self.lock_path, timeout_s=5.0):
            state = self._load_state_unlocked()
            pending_items: list[dict[str, Any]] = state["pending"]
            if not pending_items:
                pending_items = []
            else:
                flushed_keys: list[str] = list(state["flushed_keys"])
                seen = set(flushed_keys)
                for item in pending_items:
                    key = str(item.get("idempotency_key") or "")
                    if key and key not in seen:
                        flushed_keys.append(key)
                        seen.add(key)

                state["pending"] = []
                state["flushed_keys"] = flushed_keys
                state["last_flushed_at_utc"] = _utc_now_iso()
                state["last_flush_reason"] = safe_reason
                atomic_write_json(self.state_path, state)

        if not pending_items:
            _emit_comms_decision_effect(
                action="flush",
                consumer_id="fractalpus.comms.router",
                activation_mechanism="fractalpus/comms/coalescer.py:DigestCoalescer.flush",
                before="pending:0",
                after="pending:0",
                receipt_id="empty_flush",
                effective=False,
                ops_dir=self.ops_dir,
            )
            return None

        kind_counts = Counter(str(item.get("kind") or "DIGEST") for item in pending_items)
        summary_parts: list[str] = []
        for item in pending_items:
            kind_label = str(item.get("kind") or "DIGEST")
            msg = str(item.get("message") or "").strip()
            snippet = redact_secret_text(msg, max_len=120) if msg else str(item.get("envelope_id") or "")
            summary_parts.append(f"[{kind_label}] {snippet}")

        concise_message = redact_secret_text(
            f"Coalesced {len(pending_items)} digest update(s) (reason={safe_reason}): "
            + "; ".join(summary_parts),
            max_len=2000,
        )
        digest_payload = redact_payload(
            {
                "reason": safe_reason,
                "count": len(pending_items),
                "kinds": dict(sorted(kind_counts.items())),
                "items": pending_items,
            }
        )
        flushed_env = make_envelope(
            to=target or "@l0",
            kind=EnvelopeKind.DIGEST,
            priority=EnvelopePriority.NORMAL,
            message=concise_message,
            payload=digest_payload,
            sender_cid=sender_cid,
            sender_role="comms_coalescer",
        )
        _emit_comms_decision_effect(
            action="flush",
            consumer_id="fractalpus.comms.router",
            activation_mechanism="fractalpus/comms/coalescer.py:DigestCoalescer.flush",
            before=f"pending:{len(pending_items)}",
            after="flushed:0",
            receipt_id=flushed_env.envelope_id,
            effective=True,
            ops_dir=self.ops_dir,
        )
        return flushed_env


def append_digest(
    envelope: CommsEnvelopeV1 | dict[str, Any],
    *,
    ops_dir: str | Path | None = None,
    wave_complete: bool = False,
    milestone_batch_size: int = DEFAULT_MILESTONE_BATCH_SIZE,
    mirror_blackboard: bool = True,
) -> dict[str, Any]:
    coalescer = DigestCoalescer(
        ops_dir=ops_dir,
        milestone_batch_size=milestone_batch_size,
        mirror_blackboard=mirror_blackboard,
    )
    return coalescer.append(envelope, wave_complete=wave_complete)


def flush_digest(
    *,
    ops_dir: str | Path | None = None,
    reason: str = "explicit",
    sender_cid: str = "",
    target: str = "@l0",
    milestone_batch_size: int = DEFAULT_MILESTONE_BATCH_SIZE,
) -> CommsEnvelopeV1 | None:
    coalescer = DigestCoalescer(
        ops_dir=ops_dir,
        milestone_batch_size=milestone_batch_size,
    )
    return coalescer.flush(reason=reason, sender_cid=sender_cid, target=target)


def list_pending_digests(*, ops_dir: str | Path | None = None) -> list[dict[str, Any]]:
    coalescer = DigestCoalescer(ops_dir=ops_dir)
    return coalescer.pending()
