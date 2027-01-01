"""Exact preflight snapshots. Share the producer's returned SHA-256 independently
of .ops/contracts/<name>.json. Use a new versioned name for a new interface.

JSON/OpenAPI and ABI descriptors use JSON objects (ordered layouts use arrays).
ABI also accepts literal source text, e.g. Blood or protobuf declarations.
Dataclasses describe ordered fields, resolved wire types and default presence.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import types
from dataclasses import MISSING, fields, is_dataclass
from pathlib import Path
from typing import Any, Literal, NoReturn, Union, get_args, get_origin, get_type_hints

from fractalpus.merkle_provenance.ledger import record_provenance_decision
from fractalpus.octopus_ledger import resolve_ledger_path
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_PREFLIGHT_EVENT = "schema_contracts.preflight"
CONTRACT_VERIFY_S0_ENV_VAR = "FRACTALPUS_CONTRACT_VERIFY_S0_BIN"
_CONTRACT_VERIFY_S0_TIMEOUT_SEC = 5.0

Kind = Literal["json", "abi", "dataclass"]


def find_contract_verify_s0_binary() -> Path | None:
    """Locate the Pure-Blood S0 ``contract_verify_s0`` binary, or None if unavailable/disabled."""
    if CONTRACT_VERIFY_S0_ENV_VAR in os.environ:
        raw_env = os.environ.get(CONTRACT_VERIFY_S0_ENV_VAR, "").strip()
        if not raw_env:
            return None
        candidate = Path(raw_env).expanduser()
        return candidate if candidate.is_file() else None

    exe_names = (
        ("contract_verify_s0.exe", "contract_verify_s0")
        if sys.platform == "win32"
        else ("contract_verify_s0",)
    )
    repo_root = Path(__file__).resolve().parents[2]
    roots: list[Path] = [repo_root]
    cwd = Path.cwd()
    if cwd != repo_root:
        roots.append(cwd)

    rel_dirs = (
        Path("fractalpus-native") / "contract_verify_s0",
        Path("fractalpus-native") / "contract_verify_s0" / "target",
        Path("fractalpus-native") / "contract_verify_s0" / "target" / "release",
        Path("fractalpus-native") / "contract_verify_s0" / "target" / "debug",
    )
    for root in roots:
        for rel_dir in rel_dirs:
            for name in exe_names:
                candidate = root / rel_dir / name
                if candidate.is_file():
                    return candidate
    return None


def _invoke_contract_verify_s0(cmd: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Invoke ``contract_verify_s0 <cmd>`` with JSON stdin and parse JSON stdout.

    Returns ``None`` if the binary is unavailable, exits non-zero, times out,
    or emits invalid JSON.
    """
    binary = find_contract_verify_s0_binary()
    if binary is None:
        return None
    try:
        serialized = json.dumps(payload, allow_nan=False)
    except (ValueError, TypeError):
        return None
    try:
        proc = subprocess.run(
            [str(binary), cmd],
            input=serialized,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=_CONTRACT_VERIFY_S0_TIMEOUT_SEC,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        parsed = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict) or parsed.get("ok") is not True:
        return None
    return parsed


def verify_contract_envelope_s0(
    name: str,
    producer: str,
    consumer: str,
    kind: Kind,
    expected_sha256: str,
    published_sha256: str | None,
    local_sha256: str,
    has_published: bool,
) -> dict[str, Any] | None:
    """Verify a contract envelope via the Pure-Blood S0 ``contract_verify_s0`` binary."""
    return _invoke_contract_verify_s0(
        "verify-schema",
        {
            "name": name,
            "producer": producer,
            "consumer": consumer,
            "kind": kind,
            "expected_sha256": expected_sha256,
            "published_sha256": published_sha256 or "",
            "local_sha256": local_sha256,
            "has_published": has_published,
        },
    )


class ContractMismatch(ValueError):
    """A blocked lane. The corresponding ledger event is available as receipt."""

    def __init__(self, reason: str, receipt: dict[str, Any]):
        super().__init__(reason)
        self.receipt = receipt


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _wire_type(t: Any, stack: tuple = ()) -> Any:
    if t in (str, int, float, bool, bytes, type(None)):
        return t.__name__
    if isinstance(t, type) and is_dataclass(t):
        if t in stack:
            raise ValueError("recursive dataclass needs an explicit schema")
        hints = get_type_hints(t, include_extras=True)
        return [
            {
                "name": f.name,
                "type": _wire_type(hints[f.name], stack + (t,)),
                "required": f.default is MISSING and f.default_factory is MISSING,
            }
            for f in fields(t)
        ]
    origin = get_origin(t)
    args = get_args(t)
    if origin in (list, dict, tuple, Union, types.UnionType) and args:
        members = ["..." if a is Ellipsis else _wire_type(a, stack) for a in args]
        if origin in (Union, types.UnionType):
            # The typing cache can reorder union arguments across processes.
            return {"union": sorted(members, key=_canonical_json)}
        return {origin.__name__: members}
    raise ValueError(f"unsupported wire type {t!r}")


def _check_json(value: Any) -> None:
    if type(value) is dict:
        for key, child in value.items():
            if type(key) is not str:
                raise ValueError("schema keys must be strings")
            _check_json(child)
    elif type(value) is list:
        for child in value:
            _check_json(child)
    elif type(value) is float:
        if not math.isfinite(value):
            raise ValueError("non-finite float in schema")
    elif type(value) not in (str, int, bool, type(None)):
        raise ValueError("non-JSON schema value")


def _snapshot(name: str, producer: str, kind: Kind, schema: Any) -> bytes:
    if not isinstance(name, str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9_.-]{0,119}", name
    ):
        raise ValueError("invalid contract name")
    if (
        not isinstance(producer, str)
        or not producer.strip()
        or producer != producer.strip()
    ):
        raise ValueError("invalid producer")
    if kind == "dataclass":
        if not isinstance(schema, type) or not is_dataclass(schema):
            raise ValueError("expected a dataclass type")
        schema = _wire_type(schema)
    elif kind == "abi" and isinstance(schema, str) and schema.strip():
        pass
    elif kind in ("json", "abi") and type(schema) is dict and schema:
        _check_json(schema)
    else:
        raise ValueError("invalid contract kind or empty schema")
    envelope = {"version": 1, "name": name, "producer": producer, "kind": kind, "schema": schema}
    return _canonical_json(envelope).encode()


def freeze_contract(name: str, producer: str, kind: Kind, schema: Any) -> str:
    """Compute the immutable pin without touching disk."""
    return hashlib.sha256(_snapshot(name, producer, kind, schema)).hexdigest()


def _block(
    root: Path,
    name: str,
    producer: str,
    lane: str,
    reason: str,
    expected: str,
    actual: str | None,
) -> NoReturn:
    from fractalpus.smartscripts import recorder

    ledger = root / ".ops/capability_ledger.jsonl"
    detail = {
        "contract": name,
        "producer_lane": producer,
        "reason": reason,
        "expected_sha256": expected,
        "actual_sha256": actual,
    }
    # The consumer's runtime and the publisher's audit log may be distinct.
    # When co-located the paired decision itself is the rejection receipt.
    shared = resolve_ledger_path().resolve() == ledger.resolve()
    event = record_provenance_decision(
        __name__,
        surface="pre_tool_use",
        event=SCHEMA_PREFLIGHT_EVENT,
        consumer=lane,
        before="pending",
        after="blocked",
        **detail,
    )
    if not shared:
        failures = recorder.get_deferred_write_failures()
        event = recorder.emit_capability_ledger_event(
            ledger,
            capability_id="schema_contracts",
            kind="contract",
            state="effective",
            detail={
                **detail,
                "decision_effect": {
                    "schema_version": "DecisionEffectV1",
                    "consumer_id": lane,
                    "activation_mechanism": SCHEMA_PREFLIGHT_EVENT,
                    "default_on": True,
                    "behavioral_delta": {"before": "pending", "after": "blocked"},
                },
            },
        )
        if failures != recorder.get_deferred_write_failures():
            raise OSError(f"Failed to persist rejection to {ledger}")
    if event is None:
        raise OSError(f"Failed to persist rejection to {ledger}")
    raise ContractMismatch(f"{name}: {reason}", event)


def publish_contract(
    root: Path, name: str, producer: str, kind: Kind, schema: Any
) -> str:
    """Atomically publish once. Identical retries return the same pin."""
    data = _snapshot(name, producer, kind, schema)
    pin = hashlib.sha256(data).hexdigest()
    path = Path(root) / ".ops/contracts" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        temp = Path(staging) / path.name
        temp.write_bytes(data)
        # Link only a complete file, never replace a concurrent winner.
        try:
            os.link(temp, path)
        except FileExistsError:
            existing = path.read_bytes()
            if existing != data:
                _block(
                    Path(root),
                    name,
                    producer,
                    producer,
                    "publication conflict",
                    hashlib.sha256(existing).hexdigest(),
                    pin,
                )
    return pin


def validate_contract(
    root: Path,
    name: str,
    producer: str,
    consumer: str,
    kind: Kind,
    schema: Any,
    *,
    expected_sha256: str,
) -> str:
    """Require agreement of independent pin, published bytes and local declaration."""
    if (
        not isinstance(consumer, str)
        or not consumer.strip()
        or consumer != consumer.strip()
        or consumer == producer
    ):
        raise ValueError("expected a distinct consumer lane")
    if not isinstance(expected_sha256, str) or not re.fullmatch(
        "[0-9a-f]{64}", expected_sha256
    ):
        raise ValueError("invalid SHA-256 pin")
    local = freeze_contract(name, producer, kind, schema)
    path = Path(root) / ".ops/contracts" / f"{name}.json"
    try:
        published = hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        published = None
    s0_resp = verify_contract_envelope_s0(
        name=name,
        producer=producer,
        consumer=consumer,
        kind=kind,
        expected_sha256=expected_sha256,
        published_sha256=published,
        local_sha256=local,
        has_published=published is not None,
    )
    if s0_resp is not None:
        if s0_resp.get("valid") is False:
            code = s0_resp.get("code", "")
            reason = str(s0_resp.get("reason") or "contract verification failed")
            if code in (
                "INVALID_NAME",
                "INVALID_PRODUCER",
                "INVALID_CONSUMER",
                "INVALID_KIND",
                "INVALID_PIN",
            ):
                raise ValueError(reason)
            if code in (
                "MISSING_SNAPSHOT",
                "SNAPSHOT_PIN_MISMATCH",
                "CONSUMER_SCHEMA_DRIFT",
            ):
                actual = s0_resp.get("actual_sha256") or None
                _block(
                    Path(root),
                    name,
                    producer,
                    consumer,
                    reason,
                    expected_sha256,
                    actual,
                )
        elif s0_resp.get("valid") is True:
            if published != expected_sha256:
                reason = "missing snapshot" if published is None else "snapshot pin mismatch"
                _block(Path(root), name, producer, consumer, reason, expected_sha256, published)
            if local != expected_sha256:
                _block(
                    Path(root),
                    name,
                    producer,
                    consumer,
                    "consumer schema drift",
                    expected_sha256,
                    local,
                )
            record_provenance_decision(
                __name__,
                surface="pre_tool_use",
                event=SCHEMA_PREFLIGHT_EVENT,
                consumer=consumer,
                before="pending",
                after="accepted",
                contract=name,
                expected_sha256=expected_sha256,
                actual_sha256=local,
                s0_verified=True,
            )
            return local
    if published != expected_sha256:
        reason = "missing snapshot" if published is None else "snapshot pin mismatch"
        _block(Path(root), name, producer, consumer, reason, expected_sha256, published)
    if local != expected_sha256:
        _block(
            Path(root),
            name,
            producer,
            consumer,
            "consumer schema drift",
            expected_sha256,
            local,
        )
    record_provenance_decision(
        __name__,
        surface="pre_tool_use",
        event=SCHEMA_PREFLIGHT_EVENT,
        consumer=consumer,
        before="pending",
        after="accepted",
        contract=name,
        expected_sha256=expected_sha256,
        actual_sha256=local,
    )
    return local


def verify_four_gear_contract(
    steps: list[dict[str, Any]],
    *,
    workflow_id: str = "",
    require_multi_gear: bool = False,
    declared_gears: list[str] | None = None,
) -> dict[str, Any]:
    """Delegate 4-gear SmartScript step provenance verification to ``four_gear_contract``."""
    from fractalpus.contracts.four_gear_contract import verify_four_gear_provenance

    report = verify_four_gear_provenance(
        steps,
        workflow_id=workflow_id,
        require_multi_gear=require_multi_gear,
        declared_gears=declared_gears,
    )
    return report.to_dict()
