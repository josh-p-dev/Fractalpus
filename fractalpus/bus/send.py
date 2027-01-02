"""Cellular bus subcommands for Comms v2 (`send`, `directory`, `inbox`).

Provides 100% backward compatibility with legacy `org_bus.py` `send` and `inbox`
invocations while routing v2 structured communication flags through
`fractalpus.comms.router` and `fractalpus.comms.directory` via lazy imports.
"""

from __future__ import annotations

import argparse
import json
import pathlib
from typing import Any

from fractalpus.bus import register_bus_command, resolve_org_bus

_COLLISION_GUARDED_COMMANDS = frozenset(("send", "inbox"))
_BARE_LOGICAL_ROLE_KEYS = frozenset({"l0", "l1", "l2", "l3", "cos", "parent", "chief_of_staff", "coordinator"})


def _normalize_role_key_arg(raw: str) -> str:
    """Normalize bare role keys (e.g. 'l0', 'cos', 'parent') to '@<key>' for PowerShell 5.1 safety."""
    val = str(raw or "").strip()
    if not val:
        return val
    if val.startswith(("@", "#")):
        return val
    if val.lower() in _BARE_LOGICAL_ROLE_KEYS:
        return f"@{val.lower()}"
    return val


def _validate_recipient_key(value: str) -> str | None:
    """Return an error string if a recipient/role key is empty or contains control characters."""
    if not value or not value.strip():
        return "Recipient key must be non-empty"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return "Recipient key must not contain control characters"
    return None


def _validate_ttl_s(ttl_s: Any) -> str | None:
    """Return an error string if ttl_s is provided and not a positive integer."""
    if ttl_s is None:
        return None
    if isinstance(ttl_s, bool) or not isinstance(ttl_s, int) or ttl_s <= 0:
        return "--ttl-s must be a positive integer"
    return None


def check_recipient_liveness(
    recipient: str,
    *,
    ops_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Check Comms v2 directory liveness for *recipient* by role_key, conversation_id, or slot.

    Returns ``{"ok": True, ...}`` for active or unregistered recipients (fail-open
    when the directory cannot be read), and ``{"ok": False, ...}`` with an
    actionable ``hint`` when the recipient is explicitly retired or archived.
    """
    target = str(recipient or "").strip()
    if not target:
        return {"ok": True, "recipient": target, "found": False, "status": "", "archived": False}

    try:
        from fractalpus.comms.directory import load_directory

        directory = load_directory(ops_dir=ops_dir)
    except Exception:  # noqa: BLE001 — fail-open only when directory cannot be loaded
        return {
            "ok": True,
            "recipient": target,
            "found": False,
            "status": "",
            "archived": False,
            "directory_unavailable": True,
        }

    entries = directory.get("entries") if isinstance(directory, dict) else None
    if not isinstance(entries, dict):
        return {"ok": True, "recipient": target, "found": False, "status": "", "archived": False}

    target_lower = target.lower()
    matched_entry: dict[str, Any] | None = None
    matched_key = ""
    for key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        role_key = str(entry.get("role_key") or key or "").strip()
        cid = str(entry.get("conversation_id") or "").strip()
        slot = str(entry.get("slot") or "").strip()
        if (
            str(key).strip().lower() == target_lower
            or role_key.lower() == target_lower
            or (cid and cid.lower() == target_lower)
            or (slot and slot.lower() == target_lower)
        ):
            matched_entry = entry
            matched_key = role_key or str(key).strip()
            break

    if matched_entry is None:
        return {"ok": True, "recipient": target, "found": False, "status": "", "archived": False}

    status = str(matched_entry.get("status") or "").strip().lower()
    archived = matched_entry.get("archived") is True

    if archived:
        return {
            "ok": False,
            "error": f"Recipient '{target}' ({matched_key}) is archived and cannot receive pushes",
            "error_code": "recipient_archived",
            "recipient": target,
            "matched_role_key": matched_key,
            "status": status or "archived",
            "archived": True,
            "hint": (
                f"Target an active recipient CID or rebind '{matched_key}' via "
                "`fractalpus bus directory rebind --role-key <role> --new-cid <active_cid>`."
            ),
        }

    if status == "retired":
        return {
            "ok": False,
            "error": f"Recipient '{target}' ({matched_key}) is retired and cannot receive pushes",
            "error_code": "recipient_retired",
            "recipient": target,
            "matched_role_key": matched_key,
            "status": "retired",
            "archived": False,
            "hint": (
                f"Target an active recipient CID or rebind '{matched_key}' via "
                "`fractalpus bus directory rebind --role-key <role> --new-cid <active_cid>`."
            ),
        }

    return {
        "ok": True,
        "recipient": target,
        "matched_role_key": matched_key,
        "found": True,
        "status": status,
        "archived": False,
    }


def _emit_bus_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash: bool = False,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except ImportError:
        return None
    organ_id = "fractalpus.bus.send"
    eff_ops = ops_dir or None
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
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crash else 0,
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
            phase=f"bus:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except (OSError, RuntimeError, ValueError, TypeError):
        return None


def _record_bus_state_event_safe(
    event_type: str,
    *,
    conversation_id: str = "",
    slot: str = "",
    payload: dict[str, Any] | None = None,
    ops_dir: pathlib.Path | str | None = None,
) -> int | None:
    """Best-effort event-sourced WAL state store recording (never raises)."""
    try:
        from fractalpus.bus.state_store import record_bus_event_safe

        return record_bus_event_safe(
            event_type,
            conversation_id=conversation_id,
            slot=slot,
            payload=payload or {},
            ops_dir=ops_dir,
        )
    except Exception:  # noqa: BLE001 — fail-safe telemetry wiring
        return None


def _enqueue_failed_handoff_safe(
    envelope: dict[str, Any],
    *,
    error: str = "",
    source: str = "bus.send",
    ops_dir: pathlib.Path | str | None = None,
    dlq_path: pathlib.Path | str | None = None,
) -> dict[str, Any] | None:
    """Best-effort DLQ persistence for failed handoffs (never raises)."""
    try:
        from fractalpus.scale_ops.bus_dlq_replay import enqueue_dead_letter

        return enqueue_dead_letter(
            envelope,
            error=error,
            source=source,
            ops_dir=ops_dir,
            dlq_path=dlq_path,
        )
    except Exception:  # noqa: BLE001 — fail-safe DLQ wiring must not mask send rc
        return None


def replay_failed_handoffs(
    deliver_fn: Any = None,
    *,
    ops_dir: pathlib.Path | str | None = None,
    dlq_path: pathlib.Path | str | None = None,
    stop_on_error: bool = False,
) -> dict[str, Any]:
    """Replay pending dead-lettered bus handoffs via ``bus_dlq_replay.replay_dlq``."""
    from fractalpus.scale_ops.bus_dlq_replay import replay_dlq

    callback = deliver_fn
    if callback is None:
        from fractalpus.comms.router import send_comms_message

        def _default_deliver(entry: dict[str, Any]) -> dict[str, Any]:
            env = entry.get("envelope") if isinstance(entry.get("envelope"), dict) else {}
            return send_comms_message(
                to=str(env.get("to") or ""),
                kind=str(env.get("kind") or ""),
                priority=(str(env.get("priority") or "").strip() or None),
                message=str(env.get("message") or ""),
                payload=env.get("payload") if isinstance(env.get("payload"), dict) else {},
                sender_cid=str(env.get("sender_cid") or ""),
                sender_slot=str(env.get("sender_slot") or ""),
                sender_role=str(env.get("sender_role") or ""),
                correlation_id=str(env.get("correlation_id") or ""),
                idempotency_key=str(env.get("idempotency_key") or ""),
                ttl_s=env.get("ttl_s"),
                wave_complete=bool(env.get("wave_complete", False)),
                ops_dir=ops_dir,
            )

        callback = _default_deliver

    return replay_dlq(
        callback,
        stop_on_error=stop_on_error,
        ops_dir=ops_dir,
        dlq_path=dlq_path,
    )


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, default=str), flush=True)


def _install_subparser_collision_guard(subparsers: Any) -> None:
    """Prevent legacy bus_cells from colliding with v2 `send`/`inbox` subparsers.

    On Python 3.11+, calling `subparsers.add_parser(name, ...)` twice for the
    same `name` raises `argparse.ArgumentError: conflicting subparser`.
    """
    if getattr(subparsers, "_comms_v2_collision_guarded", False):
        return

    original_add_parser = subparsers.add_parser

    def _guarded_add_parser(name: str, *args: Any, **kwargs: Any) -> argparse.ArgumentParser:
        choices = getattr(subparsers, "choices", None) or {}
        if name in _COLLISION_GUARDED_COMMANDS and name in choices:
            return argparse.ArgumentParser(allow_abbrev=False)
        return original_add_parser(name, *args, **kwargs)

    subparsers.add_parser = _guarded_add_parser
    subparsers._comms_v2_collision_guarded = True


def _handle_send(args: argparse.Namespace, org_bus_mod: Any = None) -> int:
    to = _normalize_role_key_arg(str(getattr(args, "to", "") or "").strip())
    kind = str(getattr(args, "kind", "") or "").strip()
    ops_dir = str(getattr(args, "ops_dir", "") or "").strip() or None

    if not to and not kind:
        legacy_target = str(
            getattr(args, "conversation_id", "") or getattr(args, "cid_pos", "") or ""
        ).strip()
        if legacy_target:
            liveness = check_recipient_liveness(legacy_target, ops_dir=ops_dir)
            if not liveness.get("ok"):
                _emit_bus_decision_effect(
                    action="handle_send_legacy",
                    consumer_id="org_bus.legacy_send_consumer",
                    activation_mechanism="fractalpus.bus.send:_handle_send",
                    before=f"send:{legacy_target}",
                    after=f"send:rejected:{liveness.get('error_code')}",
                    receipt_id=f"send:liveness:{legacy_target}",
                    effective=False,
                    crash=True,
                    ops_dir=ops_dir,
                    detail={"error_code": liveness.get("error_code"), "status": liveness.get("status")},
                )
                _emit_json(liveness)
                return 2
        rc = int(resolve_org_bus(org_bus_mod).cmd_send(args))
        if rc != 0:
            _enqueue_failed_handoff_safe(
                {
                    "to": legacy_target,
                    "kind": "legacy",
                    "message": str(getattr(args, "msg", "") or getattr(args, "message", "") or ""),
                    "payload": {"mode": "legacy", "rc": rc},
                    "sender_cid": str(getattr(args, "from_cid", "") or "").strip(),
                    "sender_slot": str(getattr(args, "from_slot", "") or "").strip(),
                    "correlation_id": str(getattr(args, "correlation_id", "") or "").strip(),
                    "idempotency_key": str(getattr(args, "idempotency_key", "") or "").strip(),
                },
                error=f"legacy cmd_send exited with rc={rc}",
                source="bus.send.legacy",
                ops_dir=ops_dir,
            )
        _record_bus_state_event_safe(
            "send",
            conversation_id=legacy_target,
            slot=str(getattr(args, "from_slot", "") or "").strip(),
            payload={"mode": "legacy", "rc": rc},
            ops_dir=ops_dir,
        )
        _emit_bus_decision_effect(
            action="handle_send_legacy",
            consumer_id="org_bus.legacy_send_consumer",
            activation_mechanism="fractalpus.bus.send:_handle_send",
            before="send:pending",
            after=f"send:rc={rc}",
            receipt_id=f"send:legacy:{rc}",
            effective=(rc == 0),
            ops_dir=ops_dir,
        )
        return rc

    payload: dict[str, Any] = {}
    raw_payload = str(getattr(args, "payload_json", "") or "").strip()
    if raw_payload:
        try:
            parsed = json.loads(raw_payload)
        except json.JSONDecodeError as exc:
            _emit_bus_decision_effect(
                action="handle_send",
                consumer_id="fractalpus.comms.router_consumer",
                activation_mechanism="fractalpus.bus.send:_handle_send",
                before=f"send:{to}",
                after="send:error",
                receipt_id=f"send:err:{to}",
                effective=False,
                crash=True,
                ops_dir=ops_dir,
            )
            _emit_json({"ok": False, "error": f"Invalid --payload-json: {exc}"})
            return 2
        if not isinstance(parsed, dict):
            _emit_bus_decision_effect(
                action="handle_send",
                consumer_id="fractalpus.comms.router_consumer",
                activation_mechanism="fractalpus.bus.send:_handle_send",
                before=f"send:{to}",
                after="send:error",
                receipt_id=f"send:err:{to}",
                effective=False,
                crash=True,
                ops_dir=ops_dir,
            )
            _emit_json({"ok": False, "error": "--payload-json must decode to a JSON object"})
            return 2
        payload = parsed

    if to:
        to_err = _validate_recipient_key(to)
        if to_err:
            _emit_bus_decision_effect(
                action="handle_send",
                consumer_id="fractalpus.comms.router_consumer",
                activation_mechanism="fractalpus.bus.send:_handle_send",
                before=f"send:{to}",
                after="send:error",
                receipt_id=f"send:err:{to}",
                effective=False,
                crash=True,
                ops_dir=ops_dir,
            )
            _emit_json({"ok": False, "error": to_err})
            return 2

    ttl_s = getattr(args, "ttl_s", None)
    ttl_err = _validate_ttl_s(ttl_s)
    if ttl_err:
        _emit_bus_decision_effect(
            action="handle_send",
            consumer_id="fractalpus.comms.router_consumer",
            activation_mechanism="fractalpus.bus.send:_handle_send",
            before=f"send:{to}",
            after="send:error",
            receipt_id=f"send:err:{to}",
            effective=False,
            crash=True,
            ops_dir=ops_dir,
        )
        _emit_json({"ok": False, "error": ttl_err})
        return 2

    if to:
        liveness = check_recipient_liveness(to, ops_dir=ops_dir)
        if not liveness.get("ok"):
            _emit_bus_decision_effect(
                action="handle_send",
                consumer_id="fractalpus.comms.router_consumer",
                activation_mechanism="fractalpus.bus.send:_handle_send",
                before=f"send:{to}",
                after=f"send:rejected:{liveness.get('error_code')}",
                receipt_id=f"send:liveness:{to}",
                effective=False,
                crash=True,
                ops_dir=ops_dir,
                detail={"error_code": liveness.get("error_code"), "status": liveness.get("status")},
            )
            _emit_json(liveness)
            return 2

    from fractalpus.comms.router import send_comms_message

    message = str(getattr(args, "message", "") or getattr(args, "msg", "") or "")
    envelope_for_dlq: dict[str, Any] = {
        "to": to,
        "kind": kind,
        "priority": (str(getattr(args, "priority", "") or "").strip() or ""),
        "message": message,
        "payload": payload,
        "sender_cid": str(getattr(args, "from_cid", "") or "").strip(),
        "sender_slot": str(getattr(args, "from_slot", "") or "").strip(),
        "sender_role": str(getattr(args, "from_role", "") or "").strip(),
        "correlation_id": str(getattr(args, "correlation_id", "") or "").strip(),
        "idempotency_key": str(getattr(args, "idempotency_key", "") or "").strip(),
        "ttl_s": ttl_s,
        "wave_complete": bool(getattr(args, "wave_complete", False)),
    }
    try:
        receipt = send_comms_message(
            to=to,
            kind=kind,
            priority=(str(getattr(args, "priority", "") or "").strip() or None),
            message=message,
            payload=payload,
            sender_cid=envelope_for_dlq["sender_cid"],
            sender_slot=envelope_for_dlq["sender_slot"],
            sender_role=envelope_for_dlq["sender_role"],
            correlation_id=envelope_for_dlq["correlation_id"],
            idempotency_key=envelope_for_dlq["idempotency_key"],
            ttl_s=ttl_s,
            wave_complete=envelope_for_dlq["wave_complete"],
            ops_dir=ops_dir,
        )
    except ValueError as exc:
        dlq_receipt = _enqueue_failed_handoff_safe(
            envelope_for_dlq,
            error=str(exc),
            source="bus.send.comms_v2",
            ops_dir=ops_dir,
        )
        _emit_bus_decision_effect(
            action="handle_send",
            consumer_id="fractalpus.comms.router_consumer",
            activation_mechanism="fractalpus.bus.send:_handle_send",
            before=f"send:{to}",
            after="send:error",
            receipt_id=f"send:err:{to}",
            effective=False,
            crash=True,
            ops_dir=ops_dir,
        )
        err_out: dict[str, Any] = {"ok": False, "error": str(exc)}
        if isinstance(dlq_receipt, dict) and dlq_receipt.get("digest"):
            err_out["dlq_digest"] = dlq_receipt["digest"]
            err_out["dlq_enqueued"] = bool(dlq_receipt.get("enqueued"))
        _emit_json(err_out)
        return 2

    delivery_state = str(receipt.get("delivery_state") or "") if isinstance(receipt, dict) else ""
    is_effective = (
        isinstance(receipt, dict)
        and receipt.get("ok") is True
        and delivery_state != "duplicate_suppressed"
    )
    is_crash = not isinstance(receipt, dict) or receipt.get("ok") is not True
    receipt_id = str(
        (
            receipt.get("envelope_id")
            or receipt.get("message_id")
            or receipt.get("receipt_id")
            or receipt.get("id")
            or f"send:{to}"
        )
        if isinstance(receipt, dict)
        else f"send:{to}"
    )
    delivery_receipt = receipt.get("delivery_receipt") if isinstance(receipt, dict) else None
    delivery_mode = ""
    if isinstance(receipt, dict):
        delivery_mode = str(receipt.get("delivery_mode") or "").strip()
    if not delivery_mode and isinstance(delivery_receipt, dict):
        delivery_mode = str(delivery_receipt.get("delivery_mode") or "").strip()
        if not delivery_mode:
            transport = str(delivery_receipt.get("transport") or "").strip()
            if transport == "rpc:SendMessage":
                delivery_mode = "rpc_live"
            elif transport == "durable_inbox":
                delivery_mode = "durable_inbox_fallback"
    effect_detail: dict[str, Any] = {
        "to": to,
        "kind": kind,
        "delivery_state": delivery_state,
    }
    if delivery_mode:
        effect_detail["delivery_mode"] = delivery_mode
    if isinstance(delivery_receipt, dict):
        effect_detail["delivery_status"] = delivery_receipt.get("status")
        effect_detail["fallback_ancestor"] = delivery_receipt.get("fallback_ancestor")
        effect_detail["attempt_count"] = delivery_receipt.get("attempt_count")
    _emit_bus_decision_effect(
        action="handle_send",
        consumer_id="fractalpus.comms.router_consumer",
        activation_mechanism="fractalpus.bus.send:_handle_send",
        before=f"send:{to}:pending",
        after=(
            f"sent:{to}:{kind}"
            if is_effective
            else f"{delivery_state or 'failed'}:{to}:{kind}"
        ),
        receipt_id=receipt_id,
        effective=is_effective,
        crash=is_crash,
        ops_dir=ops_dir,
        detail=effect_detail,
    )
    state_payload: dict[str, Any] = {
        "mode": "comms_v2",
        "to": to,
        "kind": kind,
        "delivery_state": delivery_state,
        "receipt_id": receipt_id,
        "ok": isinstance(receipt, dict) and receipt.get("ok") is True,
    }
    if delivery_mode:
        state_payload["delivery_mode"] = delivery_mode
    event_id = _record_bus_state_event_safe(
        "send",
        conversation_id=str(getattr(args, "from_cid", "") or "").strip() or to,
        slot=str(getattr(args, "from_slot", "") or "").strip(),
        payload=state_payload,
        ops_dir=ops_dir,
    )
    if not isinstance(receipt, dict):
        dlq_receipt = _enqueue_failed_handoff_safe(
            envelope_for_dlq,
            error="send_comms_message returned non-dict receipt",
            source="bus.send.comms_v2",
            ops_dir=ops_dir,
        )
        bad_out: dict[str, Any] = {
            "ok": False,
            "error": "send_comms_message returned non-dict receipt",
            "receipt_type": type(receipt).__name__,
        }
        if isinstance(dlq_receipt, dict) and dlq_receipt.get("digest"):
            bad_out["dlq_digest"] = dlq_receipt["digest"]
            bad_out["dlq_enqueued"] = bool(dlq_receipt.get("enqueued"))
        _emit_json(bad_out)
        return 2
    if delivery_mode and not receipt.get("delivery_mode"):
        receipt = {**receipt, "delivery_mode": delivery_mode}
    if event_id is not None:
        receipt = {**receipt, "state_store_event_id": event_id}
    if receipt.get("ok") is not True:
        dlq_receipt = _enqueue_failed_handoff_safe(
            envelope_for_dlq,
            error=str(receipt.get("error") or delivery_state or "send_failed"),
            source="bus.send.comms_v2",
            ops_dir=ops_dir,
        )
        if isinstance(dlq_receipt, dict) and dlq_receipt.get("digest"):
            receipt = {
                **receipt,
                "dlq_digest": dlq_receipt["digest"],
                "dlq_enqueued": bool(dlq_receipt.get("enqueued")),
            }
    _emit_json(receipt)
    return 0 if receipt.get("ok") is True else 1


def _handle_directory(args: argparse.Namespace) -> int:
    from fractalpus.comms.directory import (
        load_directory,
        rebind_logical_role,
        register_entry,
        resolve_address,
        subscribe_topic,
        unregister_entry,
    )

    action = str(getattr(args, "dir_action", "") or "list").strip() or "list"
    ops_dir = str(getattr(args, "ops_dir", "") or "").strip() or None

    try:
        if action == "list":
            directory = load_directory(ops_dir=ops_dir)
            _emit_bus_decision_effect(
                action=f"directory_{action}",
                consumer_id="fractalpus.comms.directory_consumer",
                activation_mechanism="fractalpus.bus.send:_handle_directory",
                before=f"directory:{action}:pending",
                after=f"directory:{action}:ok",
                receipt_id=f"dir:{action}",
                effective=True,
                ops_dir=ops_dir,
            )
            _emit_json({"ok": True, "action": "list", "directory": directory})
            return 0

        if action == "register":
            entry = register_entry(
                role_key=_normalize_role_key_arg(str(getattr(args, "role_key", "") or "").strip()),
                conversation_id=str(getattr(args, "conversation_id", "") or "").strip(),
                slot=str(getattr(args, "slot", "") or "").strip(),
                role=str(getattr(args, "role", "") or "").strip(),
                level=str(getattr(args, "level", "") or "").strip(),
                parent_cid=str(getattr(args, "parent_cid", "") or "").strip(),
                owned_globs=list(getattr(args, "owned_glob", None) or []),
                ops_dir=ops_dir,
            )
            _emit_bus_decision_effect(
                action=f"directory_{action}",
                consumer_id="fractalpus.comms.directory_consumer",
                activation_mechanism="fractalpus.bus.send:_handle_directory",
                before=f"directory:{action}:pending",
                after=f"directory:{action}:ok",
                receipt_id=f"dir:{action}",
                effective=True,
                ops_dir=ops_dir,
            )
            _emit_json({"ok": True, "action": "register", "entry": entry})
            return 0

        if action == "unregister":
            role_key = _normalize_role_key_arg(str(getattr(args, "role_key", "") or "").strip())
            conversation_id = str(getattr(args, "conversation_id", "") or "").strip()
            key_or_cid = role_key or conversation_id
            if not key_or_cid:
                raise ValueError("unregister requires --role-key or --cid")
            removed = unregister_entry(key_or_cid, ops_dir=ops_dir)
            _emit_bus_decision_effect(
                action=f"directory_{action}",
                consumer_id="fractalpus.comms.directory_consumer",
                activation_mechanism="fractalpus.bus.send:_handle_directory",
                before=f"directory:{action}:pending",
                after=f"directory:{action}:ok",
                receipt_id=f"dir:{action}",
                effective=bool(removed),
                ops_dir=ops_dir,
            )
            _emit_json({"ok": True, "action": "unregister", "removed": removed})
            return 0

        if action == "resolve":
            address = _normalize_role_key_arg(str(getattr(args, "address", "") or "").strip())
            if not address:
                raise ValueError("Specify --address/--target for directory resolve")
            resolved = resolve_address(
                address,
                sender_cid=str(getattr(args, "sender_cid", "") or "").strip(),
                ops_dir=ops_dir,
            )
            _emit_bus_decision_effect(
                action=f"directory_{action}",
                consumer_id="fractalpus.comms.directory_consumer",
                activation_mechanism="fractalpus.bus.send:_handle_directory",
                before=f"directory:{action}:pending",
                after=f"directory:{action}:ok",
                receipt_id=f"dir:{action}",
                effective=True,
                ops_dir=ops_dir,
            )
            _emit_json({"ok": True, "action": "resolve", "address": address, "resolved": resolved})
            return 0

        if action == "subscribe":
            topic = str(getattr(args, "topic", "") or "").strip()
            subscriber = _normalize_role_key_arg(str(getattr(args, "subscriber", "") or "").strip())
            if not topic or not subscriber:
                raise ValueError("Specify both --topic and --subscriber for directory subscribe")
            subscription = subscribe_topic(
                topic=topic,
                subscriber=subscriber,
                ops_dir=ops_dir,
            )
            _emit_bus_decision_effect(
                action=f"directory_{action}",
                consumer_id="fractalpus.comms.directory_consumer",
                activation_mechanism="fractalpus.bus.send:_handle_directory",
                before=f"directory:{action}:pending",
                after=f"directory:{action}:ok",
                receipt_id=f"dir:{action}",
                effective=True,
                ops_dir=ops_dir,
            )
            _emit_json({"ok": True, "action": "subscribe", "subscription": subscription})
            return 0

        if action == "rebind":
            role_key = _normalize_role_key_arg(str(getattr(args, "role_key", "") or "").strip())
            new_cid = str(getattr(args, "new_cid", "") or "").strip()
            old_cid = str(getattr(args, "old_cid", "") or "").strip()
            slot = str(getattr(args, "slot", "") or "").strip()
            parent_cid = str(getattr(args, "parent_cid", "") or "").strip()
            if not role_key or not new_cid:
                raise ValueError("Specify both --role-key/--key and --new-cid for directory rebind")
            result = rebind_logical_role(
                role_key=role_key,
                new_cid=new_cid,
                old_cid=(old_cid or None),
                slot=(slot or None),
                parent_cid=(parent_cid or None),
                ops_dir=ops_dir,
            )
            _emit_bus_decision_effect(
                action=f"directory_{action}",
                consumer_id="fractalpus.comms.directory_consumer",
                activation_mechanism="fractalpus.bus.send:_handle_directory",
                before=f"directory:{action}:pending",
                after=f"directory:{action}:ok",
                receipt_id=f"dir:{action}",
                effective=True,
                ops_dir=ops_dir,
            )
            _emit_json({"ok": True, "action": "rebind", "result": result})
            return 0

        raise ValueError(f"Unsupported directory action: {action!r}")
    except ValueError as exc:
        _emit_bus_decision_effect(
            action=f"directory_{action or 'unknown'}",
            consumer_id="fractalpus.comms.directory_consumer",
            activation_mechanism="fractalpus.bus.send:_handle_directory",
            before=f"directory:{action}:pending",
            after="directory:error",
            receipt_id=f"dir:{action}:error",
            effective=False,
            ops_dir=ops_dir,
        )
        _emit_json({"ok": False, "action": action, "error": str(exc)})
        return 2


def _handle_inbox(args: argparse.Namespace, org_bus_mod: Any = None) -> int:
    inbox_action = str(getattr(args, "inbox_action", "") or "").strip()
    recipients = [str(r).strip() for r in (getattr(args, "recipient", None) or []) if str(r).strip()]
    cid = str(getattr(args, "conversation_id", "") or "").strip()
    ops_dir = str(getattr(args, "ops_dir", "") or "").strip() or None

    if inbox_action in ("list", "drain", "ack") or recipients:
        from fractalpus.comms.directory import drain_inbox, list_inbox

        recipient_keys = list(recipients)
        if not recipient_keys and cid:
            recipient_keys.append(cid)
        if not recipient_keys:
            _emit_bus_decision_effect(
                action=f"inbox_{inbox_action or 'list'}",
                consumer_id="fractalpus.comms.inbox_consumer",
                activation_mechanism="fractalpus.bus.send:_handle_inbox",
                before="inbox:pending",
                after="inbox:error",
                receipt_id="inbox:error",
                effective=False,
                ops_dir=ops_dir,
            )
            _emit_json({"ok": False, "error": "Specify --recipient or --cid/--conversation-id"})
            return 2

        for key in recipient_keys:
            key_err = _validate_recipient_key(key)
            if key_err:
                _emit_bus_decision_effect(
                    action=f"inbox_{inbox_action or 'list'}",
                    consumer_id="fractalpus.comms.inbox_consumer",
                    activation_mechanism="fractalpus.bus.send:_handle_inbox",
                    before="inbox:pending",
                    after="inbox:error",
                    receipt_id="inbox:error",
                    effective=False,
                    ops_dir=ops_dir,
                )
                _emit_json({"ok": False, "error": key_err})
                return 2

        effective_action = inbox_action or "list"
        try:
            if effective_action == "list":
                envelopes = list_inbox(recipient_keys, ops_dir=ops_dir)
            else:
                envelopes = drain_inbox(recipient_keys, ops_dir=ops_dir, ack=True)
        except ValueError as exc:
            _emit_bus_decision_effect(
                action=f"inbox_{inbox_action or 'list'}",
                consumer_id="fractalpus.comms.inbox_consumer",
                activation_mechanism="fractalpus.bus.send:_handle_inbox",
                before="inbox:pending",
                after="inbox:error",
                receipt_id="inbox:error",
                effective=False,
                ops_dir=ops_dir,
            )
            _emit_json({"ok": False, "error": str(exc)})
            return 2

        _emit_bus_decision_effect(
            action=f"inbox_{effective_action}",
            consumer_id="fractalpus.comms.inbox_consumer",
            activation_mechanism="fractalpus.bus.send:_handle_inbox",
            before=f"inbox:{effective_action}:pending",
            after=f"inbox:{effective_action}:count={len(envelopes)}",
            receipt_id=f"inbox:{effective_action}:{len(envelopes)}",
            effective=True,
            ops_dir=ops_dir,
            detail={"count": len(envelopes)},
        )
        _emit_json(
            {
                "ok": True,
                "action": effective_action,
                "recipient_keys": recipient_keys,
                "count": len(envelopes),
                "envelopes": envelopes,
            }
        )
        return 0

    if cid:
        rc = int(resolve_org_bus(org_bus_mod).cmd_inbox(args))
        _emit_bus_decision_effect(
            action="handle_inbox_legacy",
            consumer_id="org_bus.legacy_inbox_consumer",
            activation_mechanism="fractalpus.bus.send:_handle_inbox",
            before=f"inbox:{cid}:pending",
            after=f"inbox:rc={rc}",
            receipt_id=f"inbox:legacy:{rc}",
            effective=(rc == 0),
            ops_dir=ops_dir,
        )
        return rc

    _emit_bus_decision_effect(
        action="handle_inbox",
        consumer_id="fractalpus.comms.inbox_consumer",
        activation_mechanism="fractalpus.bus.send:_handle_inbox",
        before="inbox:pending",
        after="inbox:missing_target",
        receipt_id="inbox:missing",
        effective=False,
        ops_dir=ops_dir,
    )
    _emit_json({"ok": False, "error": "Specify --recipient or --cid/--conversation-id"})
    return 2


@register_bus_command(("send", "directory", "inbox"))
def register_subcommands(subparsers: Any, *, org_bus_mod: Any = None) -> None:
    """Register `send`, `directory`, and `inbox` bus subcommands."""
    p_send = subparsers.add_parser(
        "send",
        allow_abbrev=False,
        help="Send a Comms v2 structured message or legacy direct conversation message",
    )
    # Legacy compat flags (matching durable_inbox_cell.py)
    p_send.add_argument("cid_pos", nargs="?", default="", help="Target conversation ID (legacy)")
    p_send.add_argument(
        "--conversation-id",
        "--cid",
        dest="conversation_id",
        default="",
        help="Target conversation ID (legacy)",
    )
    p_send.add_argument("--msg", default="", help="Message text to send (legacy)")
    p_send.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate arguments and print payload without sending (legacy)",
    )
    p_send.add_argument(
        "--file-inbox",
        dest="file_inbox",
        action="store_true",
        default=None,
        help="Allow durable file-inbox fallback on HTTP 404 (legacy)",
    )
    p_send.add_argument(
        "--no-file-inbox",
        dest="file_inbox",
        action="store_false",
        help="Disable durable file-inbox fallback on HTTP 404 (legacy)",
    )
    # Comms v2 flags
    p_send.add_argument("--to", default="", help="Comms v2 target address")
    p_send.add_argument("--kind", default="", help="Comms v2 message kind")
    p_send.add_argument("--priority", default="", help="Comms v2 message priority")
    p_send.add_argument("--message", default="", help="Message body text")
    p_send.add_argument("--payload-json", default="", help="JSON object payload for Comms v2")
    p_send.add_argument("--from-cid", default="", help="Sender conversation ID")
    p_send.add_argument("--from-slot", default="", help="Sender slot identifier")
    p_send.add_argument("--from-role", default="", help="Sender logical role")
    p_send.add_argument("--correlation-id", default="", help="Correlation ID for request/reply")
    p_send.add_argument("--idempotency-key", default="", help="Idempotency key for deduplication")
    p_send.add_argument("--ttl-s", type=int, default=None, help="Time-to-live in seconds")
    p_send.add_argument("--wave-complete", action="store_true", help="Mark wave completion")
    p_send.add_argument("--ops-dir", default="", help="Override .ops directory path")
    p_send.add_argument("--json", action="store_true", help="Output JSON receipt")
    p_send.set_defaults(func=lambda args: _handle_send(args, org_bus_mod=org_bus_mod))

    p_dir = subparsers.add_parser(
        "directory",
        allow_abbrev=False,
        help="Manage Comms v2 logical directory entries, topics, and bindings",
    )
    p_dir.add_argument(
        "dir_action",
        nargs="?",
        default="list",
        choices=["list", "register", "unregister", "resolve", "subscribe", "rebind"],
        help="Directory action to execute (default: list)",
    )
    p_dir.add_argument("--role-key", "--key", dest="role_key", default="", help="Logical role key")
    p_dir.add_argument(
        "--cid",
        "--conversation-id",
        dest="conversation_id",
        default="",
        help="Conversation ID",
    )
    p_dir.add_argument("--new-cid", default="", help="New conversation ID for rebind")
    p_dir.add_argument("--old-cid", default="", help="Previous conversation ID for rebind")
    p_dir.add_argument("--slot", default="", help="Slot identifier")
    p_dir.add_argument("--role", default="", help="Agent role name")
    p_dir.add_argument("--level", default="", help="Hierarchy level (L0/L1/L2/L3)")
    p_dir.add_argument("--parent-cid", default="", help="Parent conversation ID")
    p_dir.add_argument(
        "--owned-glob",
        action="append",
        default=[],
        help="Owned file glob pattern (repeatable)",
    )
    p_dir.add_argument("--topic", default="", help="Topic name for subscribe")
    p_dir.add_argument("--subscriber", default="", help="Subscriber key/CID for subscribe")
    p_dir.add_argument(
        "--address",
        "--target",
        dest="address",
        default="",
        help="Address to resolve",
    )
    p_dir.add_argument("--sender-cid", default="", help="Sender conversation ID for resolution")
    p_dir.add_argument("--ops-dir", default="", help="Override .ops directory path")
    p_dir.add_argument("--json", action="store_true", help="Output JSON receipt")
    p_dir.set_defaults(func=_handle_directory)

    p_inbox = subparsers.add_parser(
        "inbox",
        allow_abbrev=False,
        help="List, drain, or acknowledge Comms v2 or legacy durable inbox messages",
    )
    p_inbox.add_argument(
        "inbox_action",
        nargs="?",
        choices=["list", "drain", "ack"],
        default=None,
        help="Comms v2 inbox action",
    )
    # Comms v2 flags
    p_inbox.add_argument(
        "--recipient",
        action="append",
        default=[],
        help="Recipient key or conversation ID (repeatable)",
    )
    p_inbox.add_argument("--ops-dir", default="", help="Override .ops directory path")
    p_inbox.add_argument("--json", action="store_true", help="Output JSON receipt")
    # Legacy flags
    p_inbox.add_argument(
        "--cid",
        "--conversation-id",
        dest="conversation_id",
        default="",
        help="Target conversation ID (legacy)",
    )
    p_inbox.add_argument(
        "--full",
        action="store_true",
        help="Return full message bodies and mark as delivered (legacy)",
    )
    p_inbox.add_argument(
        "--ack",
        action="store_true",
        help="Mark queued/delivered entries as acknowledged (legacy)",
    )
    p_inbox.add_argument("--inbox-dir", default="", help="Override durable inbox directory (legacy)")
    p_inbox.set_defaults(func=lambda args: _handle_inbox(args, org_bus_mod=org_bus_mod))

    _install_subparser_collision_guard(subparsers)
