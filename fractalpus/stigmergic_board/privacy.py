"""Canonical secret detection, privacy guards, and public-text redaction.

Single source of truth for all secret and local-path patterns used across
``fractalpus.stigmergic_board``, ``fractalpus.pheromones``, and
``fractalpus.blackboard_g1``.
"""

from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import re
import threading
import time
from typing import Any

__all__ = [
    "DRIVE_LOCAL_PATH_RE",
    "LeakageError",
    "POSIX_HOME_PATH_RE",
    "PrivacyViolationError",
    "SECRET_PATTERNS",
    "WINDOWS_USER_PATH_RE",
    "sanitize_public_text",
    "validate_no_secrets",
]

_PRIVACY_ORGAN_ID = "fractalpus.stigmergic_board.privacy"
_TELEMETRY_LOCK = threading.Lock()
_EMITTED_SYNC_KEYS: set[tuple[str, str, str, bool, bool, str]] = set()
_PENDING_FLUSH: dict[tuple[str, str, str, bool, bool, str], dict[str, Any]] = {}
_FLUSH_EVENT = threading.Event()
_FLUSH_THREAD: threading.Thread | None = None


def _build_decision_payload(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    is_effective: bool,
    is_crashed: bool,
    detail: dict[str, Any] | None,
    coalesced_count: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build DecisionContractV1, DecisionEffectV1, and detail dicts off the hot path."""
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if is_effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if is_crashed else 0,
        "behavioral_delta": {
            "changed": is_effective,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    payload_detail: dict[str, Any] = {"action": action}
    if detail:
        payload_detail.update(detail)
    if coalesced_count is not None:
        payload_detail["coalesced_count"] = coalesced_count
    return contract, effect, payload_detail


def _flush_pending_loop() -> None:
    """Coalesced background flusher for repeat telemetry keys."""
    global _PENDING_FLUSH
    while True:
        _FLUSH_EVENT.wait()
        # 100ms micro-batch coalesce window (NOT a cap) to collapse burst writes.
        time.sleep(0.1)
        _FLUSH_EVENT.clear()
        with _TELEMETRY_LOCK:
            if not _PENDING_FLUSH:
                continue
            batch = _PENDING_FLUSH
            _PENDING_FLUSH = {}
        for entry in batch.values():
            try:
                resolved_ops_str = entry["resolved_ops_str"]
                # Never recreate a deleted tmp_path or write outside the captured ops_dir.
                if not os.path.exists(resolved_ops_str):
                    continue
                contract, effect, payload_detail = _build_decision_payload(
                    organ_id=entry["organ_id"],
                    action=entry["action"],
                    consumer_id=entry["consumer_id"],
                    activation_mechanism=entry["activation_mechanism"],
                    before=entry["last_before"],
                    after=entry["last_after"],
                    receipt_id=entry["last_receipt_id"],
                    is_effective=entry["effective"],
                    is_crashed=entry["crashed"],
                    detail=entry["detail"],
                    coalesced_count=entry["count"],
                )
                from fractalpus.octopus_ledger.emitter import record_organ_activation

                record_organ_activation(
                    entry["organ_id"],
                    phase=f"stigmergic_board:{entry['action']}",
                    invoked=True,
                    effective=entry["effective"],
                    provenance="live_execution",
                    decision_contract=contract,
                    decision_effect=effect,
                    detail=payload_detail,
                    ops_dir=resolved_ops_str,
                )
            except Exception:
                continue


def _emit_stigmergy_decision_effect(
    *,
    organ_id: str,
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
    """Fail-open sync-once + coalesced async telemetry emitter for stigmergic_board."""
    global _FLUSH_THREAD
    try:
        from fractalpus.rsi._io import is_rsi_telemetry_suppressed

        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    env_ops_dir = os.environ.get("FRACTALPUS_OPS_DIR")
    eff_ops = None if env_ops_dir else ops_dir
    if eff_ops is not None:
        resolved_ops_str = os.path.normpath(os.path.abspath(os.fspath(eff_ops)))
    elif env_ops_dir:
        resolved_ops_str = os.path.normpath(os.path.abspath(env_ops_dir))
    else:
        resolved_ops_str = os.path.normpath(os.path.abspath(os.path.join(os.getcwd(), ".ops")))
        if not os.path.exists(os.path.join(resolved_ops_str, "capability_ledger.jsonl")):
            return None

    is_effective = bool(effective)
    is_crashed = bool(crashed)
    after_str = str(after)
    outcome_tag = after_str.split(":", 1)[0] if ":" in after_str else ""
    key = (resolved_ops_str, organ_id, action, is_effective, is_crashed, outcome_tag)

    # Fast path: CPython dict/set membership read is safe without lock; skip dict builds.
    try:
        if key in _EMITTED_SYNC_KEYS:
            with _TELEMETRY_LOCK:
                entry = _PENDING_FLUSH.get(key)
                if entry is not None:
                    entry["count"] += 1
                    entry["last_before"] = before
                    entry["last_after"] = after
                    entry["last_receipt_id"] = receipt_id
                    if detail is not None or entry["detail"] is not None:
                        entry["detail"] = dict(detail) if detail is not None else None
                    return None
                was_empty = not _PENDING_FLUSH
                _PENDING_FLUSH[key] = {
                    "organ_id": organ_id,
                    "action": action,
                    "consumer_id": consumer_id,
                    "activation_mechanism": activation_mechanism,
                    "last_before": before,
                    "last_after": after,
                    "last_receipt_id": receipt_id,
                    "effective": is_effective,
                    "crashed": is_crashed,
                    "detail": dict(detail) if detail is not None else None,
                    "count": 1,
                    "resolved_ops_str": resolved_ops_str,
                }
                if was_empty:
                    try:
                        if _FLUSH_THREAD is None or not _FLUSH_THREAD.is_alive():
                            thread = threading.Thread(
                                target=_flush_pending_loop,
                                name="stigmergy-ledger-flush",
                                daemon=True,
                            )
                            thread.start()
                            _FLUSH_THREAD = thread
                        _FLUSH_EVENT.set()
                    except Exception:
                        _PENDING_FLUSH.pop(key, None)
                        return None
            return None
    except Exception:
        return None

    # Slow path: first emit per key writes synchronously to eliminate test race conditions.
    contract, effect, payload_detail = _build_decision_payload(
        organ_id=organ_id,
        action=action,
        consumer_id=consumer_id,
        activation_mechanism=activation_mechanism,
        before=before,
        after=after,
        receipt_id=receipt_id,
        is_effective=is_effective,
        is_crashed=is_crashed,
        detail=detail,
    )
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        result = record_organ_activation(
            organ_id,
            phase=f"stigmergic_board:{action}",
            invoked=True,
            effective=is_effective,
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail=payload_detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None
    with _TELEMETRY_LOCK:
        _EMITTED_SYNC_KEYS.add(key)
    return result

# Local user/drive path redaction patterns
WINDOWS_USER_PATH_RE = re.compile(
    r"[A-Za-z]:(?:\\{1,2}|/)Users(?:\\{1,2}|/)([A-Za-z0-9._<>-]+)"
)
POSIX_HOME_PATH_RE = re.compile(r"/(?:Users|home)/([A-Za-z0-9._<>-]+)")
DRIVE_LOCAL_PATH_RE = re.compile(r"[A-Za-z]:(?:\\{1,2}|/)[^\s\"'`<>|]+")

# Canonical secret / raw-image detection registry
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]{12,}=*", re.IGNORECASE)),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("gitlab_pat", re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b")),
    ("api_key_sk", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9\-_]{16,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b")),
    ("hf_token", re.compile(r"\bhf_[A-Za-z0-9]{16,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b")),
    (
        "private_key_pem",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:.*?-----END [A-Z0-9 ]*PRIVATE KEY-----|.*)"
            r"|-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
    ),
    ("data_uri_image", re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]{32,}")),
    ("raw_png_base64", re.compile(r"\biVBORw0KGgo[A-Za-z0-9+/=]{40,}")),
    ("raw_jpeg_base64", re.compile(r"/9j/4AAQSkZJRg[A-Za-z0-9+/=]{40,}")),
)


class LeakageError(ValueError):
    """Raised when public text contains local paths, secrets, or private terms."""


class PrivacyViolationError(ValueError):
    """Raised when a pheromone payload contains secrets or raw image data."""


def validate_no_secrets(*values: str | None) -> None:
    """Reject raw secrets, bearer tokens, or raw base64 images before persisting."""
    checked_count = 0
    for value in values:
        if not value:
            continue
        checked_count += 1
        text = str(value)
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(text):
                _emit_stigmergy_decision_effect(
                    organ_id=_PRIVACY_ORGAN_ID,
                    action="validate_no_secrets",
                    consumer_id="fractalpus.stigmergic_board.pheromone",
                    activation_mechanism="fractalpus/stigmergic_board/privacy.py:validate_no_secrets",
                    before="unvalidated_payload",
                    after=f"blocked:{label}",
                    receipt_id=f"validate_block:{label}",
                    effective=True,
                    crashed=False,
                )
                raise PrivacyViolationError(
                    f"Refusing to persist pheromone containing sensitive payload ({label})."
                )
    if checked_count > 0:
        _emit_stigmergy_decision_effect(
            organ_id=_PRIVACY_ORGAN_ID,
            action="validate_no_secrets",
            consumer_id="fractalpus.stigmergic_board.pheromone",
            activation_mechanism="fractalpus/stigmergic_board/privacy.py:validate_no_secrets",
            before="unvalidated_payload",
            after=f"validated_clean:{checked_count}",
            receipt_id=f"validate_ok:{checked_count}",
            effective=True,
            crashed=False,
        )
    else:
        _emit_stigmergy_decision_effect(
            organ_id=_PRIVACY_ORGAN_ID,
            action="validate_no_secrets",
            consumer_id="fractalpus.stigmergic_board.pheromone",
            activation_mechanism="fractalpus/stigmergic_board/privacy.py:validate_no_secrets",
            before="empty_payload",
            after="empty_payload",
            receipt_id="validate_empty",
            effective=False,
            crashed=False,
        )


def sanitize_public_text(
    text: str,
    *,
    strict: bool = False,
    private_terms: Sequence[str] = (),
) -> str:
    """Strip or reject local user paths, drive paths, secrets, and private terms."""
    if not isinstance(text, str):
        _emit_stigmergy_decision_effect(
            organ_id=_PRIVACY_ORGAN_ID,
            action="sanitize_public_text",
            consumer_id="fractalpus.pheromones",
            activation_mechanism="fractalpus/stigmergic_board/privacy.py:sanitize_public_text",
            before="invalid_input",
            after=f"type_error:{type(text).__name__}",
            receipt_id="sanitize_type_error",
            effective=False,
            crashed=True,
        )
        raise TypeError(f"text must be str, got {type(text).__name__}")

    redacted_reasons: list[str] = []

    def _handle(reason: str, current: str, pattern: re.Pattern[str], repl: str) -> str:
        if pattern.search(current):
            if strict:
                _emit_stigmergy_decision_effect(
                    organ_id=_PRIVACY_ORGAN_ID,
                    action="sanitize_public_text",
                    consumer_id="fractalpus.pheromones",
                    activation_mechanism="fractalpus/stigmergic_board/privacy.py:sanitize_public_text",
                    before="raw_text",
                    after=f"blocked:{reason}",
                    receipt_id=f"sanitize_block:{reason}",
                    effective=True,
                    crashed=False,
                )
                raise LeakageError(f"Leakage detected: {reason}")
            redacted_reasons.append(reason)
            return pattern.sub(repl, current)
        return current

    out = text
    out = _handle("windows_user_path", out, WINDOWS_USER_PATH_RE, "<USER_HOME>")
    out = _handle("posix_home_path", out, POSIX_HOME_PATH_RE, "/<USER_HOME>")
    out = _handle("drive_local_path", out, DRIVE_LOCAL_PATH_RE, "<LOCAL_PATH>")
    for label, pattern in SECRET_PATTERNS:
        out = _handle(label, out, pattern, "<REDACTED_SECRET>")

    for term in private_terms:
        if term and term in out:
            if strict:
                _emit_stigmergy_decision_effect(
                    organ_id=_PRIVACY_ORGAN_ID,
                    action="sanitize_public_text",
                    consumer_id="fractalpus.pheromones",
                    activation_mechanism="fractalpus/stigmergic_board/privacy.py:sanitize_public_text",
                    before="raw_text",
                    after="blocked:private_term",
                    receipt_id="sanitize_block:private_term",
                    effective=True,
                    crashed=False,
                )
                raise LeakageError("Leakage detected: private_term")
            redacted_reasons.append("private_term")
            out = out.replace(term, "<REDACTED_TERM>")

    if out != text:
        _emit_stigmergy_decision_effect(
            organ_id=_PRIVACY_ORGAN_ID,
            action="sanitize_public_text",
            consumer_id="fractalpus.pheromones",
            activation_mechanism="fractalpus/stigmergic_board/privacy.py:sanitize_public_text",
            before="raw_text",
            after=f"redacted:{len(redacted_reasons)}",
            receipt_id=f"sanitize_redacted:{len(redacted_reasons)}",
            effective=True,
            crashed=False,
        )
    else:
        _emit_stigmergy_decision_effect(
            organ_id=_PRIVACY_ORGAN_ID,
            action="sanitize_public_text",
            consumer_id="fractalpus.pheromones",
            activation_mechanism="fractalpus/stigmergic_board/privacy.py:sanitize_public_text",
            before="raw_text",
            after="raw_text",
            receipt_id="sanitize_noop",
            effective=False,
            crashed=False,
        )
    return out
