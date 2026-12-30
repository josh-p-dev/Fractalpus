"""Strict v1 NDJSON trace validator and canonical schema constants for Ghost Hands.

Pure Python standard library implementation with zero external dependencies and
zero network access.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = 1

TRACE_KEYS: tuple[str, ...] = (
    "v",
    "run",
    "seq",
    "t_us",
    "source",
    "agent",
    "task",
    "seat",
    "epoch",
    "scene",
    "target",
    "branch",
    "approval",
    "kind",
    "ref",
    "reason",
)

VALID_SOURCES: frozenset[str] = frozenset({"sim", "qt", "win_fixture"})
VALID_KINDS: frozenset[str] = frozenset(
    {"observe", "approve", "dispatch", "verify", "block", "yield", "transfer"}
)

CROP_ORIGIN: tuple[int, int] = (3049, 304)
CROP_WIDTH = 64
CROP_HEIGHT = 64
CROP_CHANNELS = 4
CROP_BYTE_LEN = 16384
MAX_SAFE_UINT = 9007199254740991

_SLUG_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_TRACE_KEYS_SET = frozenset(TRACE_KEYS)
_UTF8_BOM = b"\xef\xbb\xbf"


def _emit_ghost_hands_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.trace_validator"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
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
        "crash_count": int(crash_count),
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
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def serialize_trace_v1(events: Sequence[Mapping[str, Any]]) -> str:
    """Serialize trace events to canonical UTF-8 NDJSON (no BOM, LF-terminated)."""
    lines: list[str] = []
    try:
        for event in events:
            if set(event.keys()) != _TRACE_KEYS_SET:
                missing = sorted(_TRACE_KEYS_SET - set(event.keys()))
                extra = sorted(set(event.keys()) - _TRACE_KEYS_SET)
                raise ValueError(
                    f"trace event keys must match TRACE_KEYS exactly; "
                    f"missing={missing}, extra={extra}"
                )
            ordered = {k: event[k] for k in TRACE_KEYS}
            lines.append(
                json.dumps(ordered, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            )
    except Exception as exc:
        _emit_ghost_hands_decision_effect(
            action="serialize_trace_v1",
            consumer_id="fractalpus.ghost_hands.trace_serializer",
            activation_mechanism="serialize_trace_v1:error",
            before=f"events={len(lines)}",
            after=f"error={type(exc).__name__}",
            receipt_id=f"serialize_trace_v1:err:{len(lines)}",
            effective=False,
            crash_count=1,
            detail={"serialized_count": len(lines), "error_type": type(exc).__name__},
        )
        raise
    result = "\n".join(lines) + "\n" if lines else ""
    _emit_ghost_hands_decision_effect(
        action="serialize_trace_v1",
        consumer_id="fractalpus.ghost_hands.trace_serializer",
        activation_mechanism="serialize_trace_v1:ok",
        before=f"events={len(lines)}",
        after=f"bytes={len(result.encode('utf-8'))}",
        receipt_id=f"serialize_trace_v1:ok:{len(lines)}",
        effective=True,
        detail={"event_count": len(lines)},
    )
    return result


def _is_safe_uint(value: Any) -> bool:
    return type(value) is int and 0 <= value <= MAX_SAFE_UINT


def _is_slug(value: Any) -> bool:
    return isinstance(value, str) and bool(_SLUG_RE.match(value))


def _load_json_no_dups(line: str) -> Any:
    def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for k, v in pairs:
            if k in obj:
                raise ValueError(f"duplicate JSON object key: {k!r}")
            obj[k] = v
        return obj

    def _reject_constant(token: str) -> Any:
        raise ValueError(f"non-finite JSON constant not allowed: {token!r}")

    return json.loads(
        line,
        object_pairs_hook=_pairs_hook,
        parse_constant=_reject_constant,
    )


def _validation_result(
    *,
    valid: bool,
    gate_passed: bool,
    error_kind: str | None = None,
    first_offending_seq: int | None = None,
    error_message: str | None = None,
    event_count: int = 0,
    run: str | None = None,
    source: str | None = None,
    verified_effects: int = 0,
    wrong_effects: int = 0,
    unresolved_dispatches: int = 0,
    blocks: int = 0,
    yields: int = 0,
    transfers: int = 0,
) -> dict[str, Any]:
    return {
        "valid": valid,
        "gate_passed": gate_passed,
        "error_kind": error_kind,
        "first_offending_seq": first_offending_seq,
        "error_message": error_message,
        "event_count": event_count,
        "run": run,
        "source": source,
        "verified_effects": verified_effects,
        "wrong_effects": wrong_effects,
        "unresolved_dispatches": unresolved_dispatches,
        "blocks": blocks,
        "yields": yields,
        "transfers": transfers,
    }


def _scope_tuple(event: dict[str, Any]) -> tuple[str, str, int, int, int, str, str]:
    return (
        event["task"],
        event["agent"],
        event["seat"],
        event["epoch"],
        event["scene"],
        event["target"],
        event["branch"],
    )


def validate_trace_v1(ndjson_text: str | bytes) -> dict[str, Any]:
    """Validate canonical v1 NDJSON trace transport and semantic invariants."""
    def _validate() -> dict[str, Any]:
        if isinstance(ndjson_text, bytes):
            if ndjson_text.startswith(_UTF8_BOM):
                return _validation_result(
                    valid=False,
                    gate_passed=False,
                    error_kind="bom",
                    error_message="UTF-8 BOM is not allowed",
                )
            try:
                text = ndjson_text.decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                return _validation_result(
                    valid=False,
                    gate_passed=False,
                    error_kind="encoding",
                    error_message=f"invalid UTF-8: {exc}",
                )
        elif isinstance(ndjson_text, str):
            if ndjson_text.startswith("\ufeff"):
                return _validation_result(
                    valid=False,
                    gate_passed=False,
                    error_kind="bom",
                    error_message="UTF-8 BOM is not allowed",
                )
            text = ndjson_text
        else:
            return _validation_result(
                valid=False,
                gate_passed=False,
                error_kind="type",
                error_message="trace input must be str or bytes",
            )

        if not text:
            return _validation_result(
                valid=False,
                gate_passed=False,
                error_kind="empty",
                error_message="trace must contain at least one event",
            )

        if not text.endswith("\n"):
            return _validation_result(
                valid=False,
                gate_passed=False,
                error_kind="format",
                error_message="trace must be newline-terminated",
            )

        raw_lines = text[:-1].split("\n")
        events: list[dict[str, Any]] = []
        run_id: str | None = None
        source_val: str | None = None
        prev_t_us: int | None = None

        def _invalid(kind: str, msg: str, seq: int | None = None) -> dict[str, Any]:
            return _validation_result(
                valid=False,
                gate_passed=False,
                error_kind=kind,
                first_offending_seq=seq,
                error_message=msg,
                event_count=len(events),
                run=run_id,
                source=source_val,
            )

        for line_idx, raw_line in enumerate(raw_lines):
            if raw_line == "" or raw_line.strip() == "":
                return _invalid("blank_line", f"blank line at index {line_idx}", line_idx)
            try:
                parsed = _load_json_no_dups(raw_line)
            except ValueError as exc:
                return _invalid("malformed_json", f"line {line_idx}: {exc}", line_idx)
            if not isinstance(parsed, dict):
                return _invalid("schema", f"line {line_idx} must be a JSON object", line_idx)
            if set(parsed.keys()) != _TRACE_KEYS_SET:
                return _invalid("schema_keys", f"line {line_idx} keys must match TRACE_KEYS", line_idx)

            if parsed["v"] != SCHEMA_VERSION or type(parsed["v"]) is not int:
                return _invalid("schema_version", f"line {line_idx} has invalid v", line_idx)
            if not _is_slug(parsed["run"]):
                return _invalid("invalid_slug", f"line {line_idx} has invalid run slug", line_idx)
            if run_id is None:
                run_id = parsed["run"]
            elif parsed["run"] != run_id:
                return _invalid("constant_run", f"line {line_idx} changed run id", line_idx)

            if not _is_safe_uint(parsed["seq"]):
                return _invalid("invalid_uint", f"line {line_idx} has invalid seq", line_idx)
            seq = parsed["seq"]
            if seq != line_idx:
                return _invalid("seq_order", f"expected seq {line_idx}, got {seq}", seq)

            if not _is_safe_uint(parsed["t_us"]):
                return _invalid("invalid_uint", f"seq {seq} has invalid t_us", seq)
            if prev_t_us is not None and parsed["t_us"] < prev_t_us:
                return _invalid("monotonic_time", f"seq {seq} t_us moved backwards", seq)
            prev_t_us = parsed["t_us"]

            if parsed["source"] not in VALID_SOURCES:
                return _invalid("invalid_source", f"seq {seq} has invalid source", seq)
            if source_val is None:
                source_val = parsed["source"]
            elif parsed["source"] != source_val:
                return _invalid("constant_source", f"seq {seq} changed source", seq)

            for slug_field in ("agent", "task", "target", "branch"):
                if not _is_slug(parsed[slug_field]):
                    return _invalid(
                        "invalid_slug",
                        f"seq {seq} has invalid {slug_field} slug",
                        seq,
                    )

            for uint_field in ("seat", "epoch", "scene"):
                if not _is_safe_uint(parsed[uint_field]):
                    return _invalid(
                        "invalid_uint",
                        f"seq {seq} has invalid {uint_field}",
                        seq,
                    )

            if parsed["approval"] is not None and not _is_safe_uint(parsed["approval"]):
                return _invalid("invalid_uint", f"seq {seq} has invalid approval", seq)
            if parsed["ref"] is not None and not _is_safe_uint(parsed["ref"]):
                return _invalid("invalid_uint", f"seq {seq} has invalid ref", seq)
            if parsed["reason"] is not None and not _is_slug(parsed["reason"]):
                return _invalid("invalid_slug", f"seq {seq} has invalid reason slug", seq)
            if parsed["kind"] not in VALID_KINDS:
                return _invalid("invalid_kind", f"seq {seq} has invalid kind", seq)

            events.append(parsed)

        # Semantic linkage invariants
        latest_observe: dict[tuple[str, int, int], int] = {}
        seat_epoch: dict[int, int] = {}
        approvals: dict[int, dict[str, Any]] = {}
        dispatches_verified: set[int] = set()
        dispatches_seen: set[int] = set()

        verified_effects = 0
        wrong_effects = 0
        blocks = 0
        yields = 0
        transfers = 0
        first_wrong_seq: int | None = None

        for ev in events:
            seq = ev["seq"]
            kind = ev["kind"]
            ref = ev["ref"]
            approval = ev["approval"]
            reason = ev["reason"]
            seat = ev["seat"]
            epoch = ev["epoch"]
            task = ev["task"]

            if kind == "observe":
                if ref is not None or approval is not None or reason is not None:
                    return _invalid("observe_fields", f"seq {seq} observe must have null ref/approval/reason", seq)
                if seat in seat_epoch and epoch < seat_epoch[seat]:
                    return _invalid("stale_epoch", f"seq {seq} observe epoch regressed", seq)
                seat_epoch.setdefault(seat, epoch)
                latest_observe[(task, seat, epoch)] = seq

            elif kind == "approve":
                if ref is None or approval is not None or reason is not None:
                    return _invalid("approve_fields", f"seq {seq} approve requires ref and null approval/reason", seq)
                if ref >= seq:
                    return _invalid("ref_order", f"seq {seq} approve ref must be < seq", seq)
                obs = events[ref]
                if obs["kind"] != "observe":
                    return _invalid("ref_kind", f"seq {seq} approve ref must be observe", seq)
                if _scope_tuple(ev) != _scope_tuple(obs):
                    return _invalid("scope_mismatch", f"seq {seq} approve scope differs from observe {ref}", seq)
                if seat not in seat_epoch or epoch != seat_epoch[seat]:
                    return _invalid("epoch_mismatch", f"seq {seq} approve epoch does not match seat epoch", seq)
                if latest_observe.get((task, seat, epoch)) != ref:
                    return _invalid("stale_observe", f"seq {seq} approve ref is not latest observe", seq)
                approvals[seq] = {
                    "ref": ref,
                    "seat": seat,
                    "epoch": epoch,
                    "scope": _scope_tuple(ev),
                    "used": False,
                    "revoked": False,
                }

            elif kind == "dispatch":
                if ref is None or approval is None or reason is not None:
                    return _invalid("dispatch_fields", f"seq {seq} dispatch requires ref and approval and null reason", seq)
                if ref >= seq or approval >= seq:
                    return _invalid("ref_order", f"seq {seq} dispatch ref/approval must be < seq", seq)
                obs = events[ref]
                app = events[approval]
                if obs["kind"] != "observe":
                    return _invalid("ref_kind", f"seq {seq} dispatch ref must be observe", seq)
                if app["kind"] != "approve" or app["ref"] != ref:
                    return _invalid("approval_link", f"seq {seq} dispatch approval must link to ref {ref}", seq)
                grant = approvals.get(approval)
                if grant is None:
                    return _invalid("approval_missing", f"seq {seq} approval {approval} not found", seq)
                if grant["used"]:
                    return _invalid("approval_reused", f"seq {seq} approval {approval} already used", seq)
                if grant["revoked"]:
                    return _invalid("approval_revoked", f"seq {seq} approval {approval} revoked by yield", seq)
                scope = _scope_tuple(ev)
                if scope != _scope_tuple(obs) or scope != _scope_tuple(app):
                    return _invalid("scope_mismatch", f"seq {seq} dispatch scope mismatch", seq)
                if latest_observe.get((task, seat, epoch)) != ref:
                    return _invalid("stale_observe", f"seq {seq} dispatch ref is not latest observe", seq)
                grant["used"] = True
                dispatches_seen.add(seq)

            elif kind == "verify":
                if ref is None or approval is not None or reason is not None:
                    return _invalid("verify_fields", f"seq {seq} verify requires ref and null approval/reason", seq)
                if ref >= seq:
                    return _invalid("ref_order", f"seq {seq} verify ref must be < seq", seq)
                disp = events[ref]
                if disp["kind"] != "dispatch":
                    return _invalid("ref_kind", f"seq {seq} verify ref must be dispatch", seq)
                if ref in dispatches_verified:
                    return _invalid("duplicate_verify", f"seq {seq} dispatch {ref} already verified", seq)
                dispatches_verified.add(ref)
                if ev["target"] != disp["target"]:
                    wrong_effects += 1
                    if first_wrong_seq is None:
                        first_wrong_seq = seq
                else:
                    verified_effects += 1

            elif kind == "block":
                if ref is None or approval is not None or reason is None:
                    return _invalid("block_fields", f"seq {seq} block requires ref and reason and null approval", seq)
                if ref >= seq:
                    return _invalid("ref_order", f"seq {seq} block ref must be < seq", seq)
                if events[ref]["kind"] != "observe":
                    return _invalid("ref_kind", f"seq {seq} block ref must be observe", seq)
                blocks += 1

            elif kind == "yield":
                if ref is not None or approval is not None or reason is not None:
                    return _invalid("yield_fields", f"seq {seq} yield must have null ref/approval/reason", seq)
                if seat in seat_epoch and epoch <= seat_epoch[seat]:
                    return _invalid("yield_epoch", f"seq {seq} yield must strictly advance seat epoch", seq)
                seat_epoch[seat] = epoch
                for grant in approvals.values():
                    if grant["seat"] == seat and not grant["used"] and grant["epoch"] < epoch:
                        grant["revoked"] = True
                yields += 1

            elif kind == "transfer":
                if ref is None or approval is not None or reason is not None:
                    return _invalid("transfer_fields", f"seq {seq} transfer requires ref and null approval/reason", seq)
                if ref >= seq:
                    return _invalid("ref_order", f"seq {seq} transfer ref must be < seq", seq)
                if events[ref]["kind"] != "observe":
                    return _invalid("ref_kind", f"seq {seq} transfer ref must be observe", seq)
                transfers += 1

        unresolved = len(dispatches_seen - dispatches_verified)
        if wrong_effects > 0:
            return _validation_result(
                valid=True,
                gate_passed=False,
                error_kind="wrong_effect",
                first_offending_seq=first_wrong_seq,
                error_message=f"{wrong_effects} verify event(s) targeted wrong entity",
                event_count=len(events),
                run=run_id,
                source=source_val,
                verified_effects=verified_effects,
                wrong_effects=wrong_effects,
                unresolved_dispatches=unresolved,
                blocks=blocks,
                yields=yields,
                transfers=transfers,
            )

        return _validation_result(
            valid=True,
            gate_passed=(unresolved == 0),
            error_kind=None if unresolved == 0 else "unresolved_dispatch",
            first_offending_seq=None,
            error_message=None if unresolved == 0 else f"{unresolved} dispatch(es) unverified",
            event_count=len(events),
            run=run_id,
            source=source_val,
            verified_effects=verified_effects,
            wrong_effects=wrong_effects,
            unresolved_dispatches=unresolved,
            blocks=blocks,
            yields=yields,
            transfers=transfers,
        )

    try:
        result = _validate()
    except Exception as exc:
        _emit_ghost_hands_decision_effect(
            action="validate_trace_v1",
            consumer_id="fractalpus.ghost_hands.trace_gate",
            activation_mechanism="validate_trace_v1:exception",
            before="ndjson_trace",
            after=f"error={type(exc).__name__}",
            receipt_id="validate_trace_v1:exception",
            effective=False,
            crash_count=1,
            detail={"error_type": type(exc).__name__},
        )
        raise

    is_effective = bool(result["valid"] and result["gate_passed"])
    _emit_ghost_hands_decision_effect(
        action="validate_trace_v1",
        consumer_id="fractalpus.ghost_hands.trace_gate",
        activation_mechanism=(
            "validate_trace_v1:valid" if is_effective else "validate_trace_v1:invalid"
        ),
        before=f"events={result['event_count']}",
        after=(
            "valid=True,gate_passed=True"
            if is_effective
            else f"valid={result['valid']},gate_passed={result['gate_passed']},error_kind={result['error_kind']}"
        ),
        receipt_id=f"validate_trace_v1:{result['run'] or 'none'}:{result['event_count']}:{result['error_kind'] or 'ok'}",
        effective=is_effective,
        detail={
            "valid": result["valid"],
            "gate_passed": result["gate_passed"],
            "error_kind": result["error_kind"],
            "event_count": result["event_count"],
        },
    )
    return result


_VALID_GHOST_HANDS_TRAJ_SURFACES: frozenset[str] = frozenset({"browser", "desktop", "cli"})
_TRAJ_SENSITIVE_FIELD_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "auth_token",
        "authorization",
        "client_secret",
        "private_key",
        "bearer",
        "cookie",
        "set_cookie",
        "session_token",
        "cvv",
        "cvc",
        "card_number",
        "pin",
        "ssn",
        "otp",
        "totp",
        "passcode",
        "verification_code",
    }
)
_TRAJ_SENSITIVE_URL_PARAM_KEYS: frozenset[str] = _TRAJ_SENSITIVE_FIELD_KEYS | frozenset(
    {
        "code",
        "token",
        "access_token",
        "id_token",
        "refresh_token",
        "auth",
        "key",
        "api_key",
        "apikey",
        "secret",
        "password",
        "passwd",
        "pwd",
        "session",
        "session_id",
        "sid",
        "sig",
        "signature",
        "credential",
        "jwt",
        "otp",
        "totp",
        "passcode",
        "verification_code",
    }
)
_TRAJ_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_REDACTED_SENTINELS: frozenset[str] = frozenset(
    {
        "<REDACTED>",
        "%3CREDACTED%3E",
        "<REDACTED_BYTES>",
        "<REDACTED_IMAGE_DATA_URI>",
        "<REDACTED_PRIVATE_CAPTURE>",
    }
)
_TRAJ_PRIVACY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("unredacted_data_image_uri", re.compile(r"data\s*:\s*image/", re.IGNORECASE)),
    ("unredacted_private_capture_path", re.compile(r"\.ghost-hands-capture\.", re.IGNORECASE)),
    ("unredacted_sk_secret", re.compile(r"\bsk-[A-Za-z0-9_-]{6,}")),
    ("unredacted_ghp_secret", re.compile(r"\bghp_[A-Za-z0-9]{6,}")),
    ("unredacted_aiza_secret", re.compile(r"\bAIza[A-Za-z0-9_-]{6,}")),
    ("unredacted_win_user_path", re.compile(r"[A-Za-z]:[/\\]{1,2}Users[/\\]{1,2}[^/\\\s'\"]+")),
    ("unredacted_mac_user_path", re.compile(r"(?<![A-Za-z0-9_.-])/Users/[^/\s'\"]+")),
    ("unredacted_linux_home_path", re.compile(r"(?<![A-Za-z0-9_.-])/home/[^/\s'\"]+")),
)


def _find_unredacted_sensitive_fields(
    value: Any,
    path: str = "$",
    *,
    in_sensitive_key: bool = False,
) -> list[str]:
    violations: list[str] = []
    if isinstance(value, Mapping):
        for raw_k, raw_v in value.items():
            key = str(raw_k)
            norm = key.strip().lower().replace("-", "_")
            child_path = f"{path}.{key}"
            child_sensitive = in_sensitive_key or (norm in _TRAJ_SENSITIVE_FIELD_KEYS)
            violations.extend(
                _find_unredacted_sensitive_fields(
                    raw_v,
                    child_path,
                    in_sensitive_key=child_sensitive,
                )
            )
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            violations.extend(
                _find_unredacted_sensitive_fields(
                    item,
                    f"{path}[{idx}]",
                    in_sensitive_key=in_sensitive_key,
                )
            )
    elif in_sensitive_key:
        if value is None:
            return violations
        if isinstance(value, str):
            if value and value not in _REDACTED_SENTINELS:
                violations.append(path)
        else:
            violations.append(path)
    return violations


def _find_unredacted_sensitive_url_params(value: Any, path: str = "$") -> list[str]:
    from urllib.parse import parse_qsl, urlsplit

    violations: list[str] = []
    if isinstance(value, Mapping):
        for raw_k, raw_v in value.items():
            violations.extend(_find_unredacted_sensitive_url_params(raw_v, f"{path}.{raw_k}"))
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            violations.extend(_find_unredacted_sensitive_url_params(item, f"{path}[{idx}]"))
    elif isinstance(value, str) and ("?" in value or "#" in value) and "=" in value:
        candidates: list[str] = []
        if "://" in value:
            candidates.extend(m.group(0) for m in _TRAJ_URL_RE.finditer(value))
        elif value.startswith("/") or value.startswith("?") or value.startswith("#"):
            candidates.append(value)
        for url_str in candidates:
            try:
                parts = urlsplit(url_str)
            except Exception:
                continue
            query_blocks: list[str] = []
            if parts.query and "=" in parts.query:
                query_blocks.append(parts.query)
            if parts.fragment and "=" in parts.fragment:
                if "?" in parts.fragment:
                    query_blocks.append(parts.fragment.split("?", 1)[1])
                else:
                    query_blocks.append(parts.fragment)
            for block in query_blocks:
                for k, v in parse_qsl(block, keep_blank_values=True):
                    norm_k = k.strip().lower().replace("-", "_")
                    if norm_k in _TRAJ_SENSITIVE_URL_PARAM_KEYS and v and v not in _REDACTED_SENTINELS:
                        violations.append(f"{path}:{k}")
    return violations


def validate_ghost_hands_trajectory_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a ``ghost_hands_trajectory.v1`` record for schema and privacy compliance.

    Pure Python standard library with zero external dependencies.
    """
    errors: list[str] = []
    if not isinstance(record, Mapping):
        return {
            "valid": False,
            "errors": ["record must be a mapping"],
            "record_id": "",
        }

    raw_tid = record.get("trajectory_id")
    raw_rid = record.get("record_id")
    record_id = ""
    if isinstance(raw_tid, str) and raw_tid.strip():
        record_id = raw_tid.strip()
    elif isinstance(raw_rid, str) and raw_rid.strip():
        record_id = raw_rid.strip()
    else:
        errors.append("trajectory_id or record_id must be a non-empty string")

    surface = record.get("surface")
    if not isinstance(surface, str) or surface.strip().lower() not in _VALID_GHOST_HANDS_TRAJ_SURFACES:
        errors.append(
            f"surface must be one of {sorted(_VALID_GHOST_HANDS_TRAJ_SURFACES)}, got {surface!r}"
        )

    action_seq = record.get("action_sequence")
    if not isinstance(action_seq, list) or not action_seq:
        errors.append("action_sequence must be a non-empty list")
    else:
        for idx, step in enumerate(action_seq):
            if not isinstance(step, Mapping):
                errors.append(f"action_sequence[{idx}] must be a mapping")
                continue
            action = step.get("action")
            if not isinstance(action, str) or not action.strip():
                errors.append(f"action_sequence[{idx}].action must be a non-empty string")
            if "succeeded" in step and type(step["succeeded"]) is not bool:
                errors.append(f"action_sequence[{idx}].succeeded must be a bool")

    anchors = record.get("dom_or_ax_anchors")
    if not isinstance(anchors, (dict, list)):
        errors.append("dom_or_ax_anchors must be a dict or list")

    outcome_verified = record.get("outcome_verified")
    if type(outcome_verified) is not bool:
        errors.append("outcome_verified must be a bool")
    if "verified" in record:
        verified = record.get("verified")
        if type(verified) is not bool:
            errors.append("verified must be a bool when present")
        elif type(outcome_verified) is bool and verified != outcome_verified:
            errors.append(
                f"contradictory verification flags: verified={verified!r}, "
                f"outcome_verified={outcome_verified!r}"
            )

    claims_verified = (outcome_verified is True) or (record.get("verified") is True)
    if claims_verified:
        metadata = record.get("metadata")
        rec_outputs = record.get("outputs")
        is_dry_run = (
            bool(record.get("dry_run"))
            or (isinstance(metadata, Mapping) and bool(metadata.get("dry_run")))
            or (isinstance(rec_outputs, Mapping) and bool(rec_outputs.get("dry_run")))
            or str(record.get("provenance") or "").strip().lower() == "dry_run"
        )
        if is_dry_run:
            errors.append(
                "contradictory verification: dry-run record cannot be marked verified/outcome_verified"
            )
        if (
            record.get("dispatched") is False
            or record.get("executed") is False
            or (isinstance(metadata, Mapping) and (metadata.get("dispatched") is False or metadata.get("executed") is False))
            or (
                isinstance(rec_outputs, Mapping)
                and (
                    rec_outputs.get("ok") is False
                    or rec_outputs.get("succeeded") is False
                    or rec_outputs.get("dispatched") is False
                    or rec_outputs.get("executed") is False
                )
            )
        ):
            errors.append(
                "contradictory verification: undispatched/failed record cannot be marked verified/outcome_verified"
            )
        if isinstance(action_seq, list):
            for idx, step in enumerate(action_seq):
                if not isinstance(step, Mapping):
                    continue
                outputs = step.get("outputs")
                step_meta = step.get("metadata")
                step_dry_run = (
                    bool(step.get("dry_run"))
                    or (isinstance(outputs, Mapping) and bool(outputs.get("dry_run")))
                    or (isinstance(step_meta, Mapping) and bool(step_meta.get("dry_run")))
                )
                step_failed = (
                    step.get("succeeded") is False
                    or step_dry_run
                    or (
                        isinstance(outputs, Mapping)
                        and (
                            outputs.get("ok") is False
                            or outputs.get("succeeded") is False
                            or outputs.get("dispatched") is False
                            or outputs.get("executed") is False
                        )
                    )
                    or (
                        isinstance(step_meta, Mapping)
                        and (
                            step_meta.get("dispatched") is False
                            or step_meta.get("executed") is False
                        )
                    )
                )
                if step_failed:
                    errors.append(
                        f"contradictory verification: action_sequence[{idx}] failed or was dry-run/undispatched "
                        "but record claims verified/outcome_verified"
                    )

    try:
        serialized = json.dumps(record, default=str)
    except Exception as exc:
        errors.append(f"record is not JSON-serializable: {exc}")
        serialized = ""

    if serialized:
        for label, pattern in _TRAJ_PRIVACY_PATTERNS:
            if pattern.search(serialized):
                errors.append(f"privacy violation: {label}")

    for field_path in _find_unredacted_sensitive_fields(record):
        errors.append(f"privacy violation: unredacted_sensitive_field:{field_path}")

    for url_param_path in _find_unredacted_sensitive_url_params(record):
        errors.append(f"privacy violation: unredacted_sensitive_url_param:{url_param_path}")

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "record_id": record_id,
    }


__all__ = [
    "SCHEMA_VERSION",
    "TRACE_KEYS",
    "VALID_SOURCES",
    "VALID_KINDS",
    "CROP_ORIGIN",
    "CROP_WIDTH",
    "CROP_HEIGHT",
    "CROP_CHANNELS",
    "CROP_BYTE_LEN",
    "MAX_SAFE_UINT",
    "serialize_trace_v1",
    "validate_trace_v1",
    "validate_ghost_hands_trajectory_record",
]
