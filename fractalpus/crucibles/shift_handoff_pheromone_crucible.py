"""FX-3 (#9062): Live Distributed Shift-Handoff Context Integrity & Pheromone Replay Crucible.

Pure Python 3.10+ stdlib only (uses ``datetime.timezone.utc``, never ``UTC``).
Writes JSON receipts atomically as BOM-less UTF-8.

Exercises real PQC envelope sealing and verification (``SLH-DSA`` + ``SHA-384``)
from :mod:`fractalpus.bus_cells.pqc_handoff_envelope` across a multi-hop
Shift ``N -> N+hops`` chain (default ``hops=5``), verifying on every hop:
- PQC envelope signature and CNSA 2.0 ``SHA-384`` payload digest (``pqc_strict=True``)
- Chain linkage (``hop_index``, ``prev_envelope_digest``, ``from_shift``, ``to_shift``)
- Zero cone pheromone drop (``pheromones_lost == 0``)
- Exact ``SHA-384`` context digest preservation (``context_digest_preserved == True``)
- Active epic state continuity (``active_epic_preserved == True``)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from fractalpus.bus_cells.pqc_handoff_envelope import (
    HandoffEnvelope,
    canonicalize_payload,
    read_handoff_envelope,
    seal_handoff_envelope,
    verify_handoff_envelope,
    write_handoff_envelope,
)
from fractalpus.security.cnsa2_digest import DEFAULT_DIGEST_ALG, hash_bytes
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    DEPRECATED_ALGS,
    ERR_DEPRECATED_ALG_BLOCKED,
    KeyPair,
    generate_keypair,
)

RECEIPT_SCHEMA_VERSION: Final[str] = "crucible.shift_handoff_pheromone.v1"

ERR_HANDOFF_TAMPER_DETECTED: Final[str] = "HANDOFF_TAMPER_DETECTED"
ERR_PHEROMONE_DROPPED: Final[str] = "PHEROMONE_DROPPED"
ERR_EPIC_STATE_DRIFT: Final[str] = "EPIC_STATE_DRIFT"
ERR_CONTEXT_DIGEST_MISMATCH: Final[str] = "CONTEXT_DIGEST_MISMATCH"
ERR_CHAIN_LINK_BROKEN: Final[str] = "CHAIN_LINK_BROKEN"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_context() -> dict[str, Any]:
    return {
        "mission": "shift-handoff-pheromone-integrity",
        "schema": "fractalpus.shift_context.v1",
        "constraints": ["pqc_strict", "zero_pheromone_drop", "sha384_continuity"],
        "cursor": {"event_seq": 100, "checkpoint": "shift-origin"},
    }


def _default_pheromones() -> list[dict[str, str]]:
    return [
        {"id": "ph-01-epic-lock", "kind": "epic", "signal": "hold-epic-9057"},
        {"id": "ph-02-pqc-policy", "kind": "security", "signal": "slh-dsa-sha384-strict"},
        {"id": "ph-03-board-sync", "kind": "ops", "signal": "issue-9062-in-progress"},
    ]


def _default_active_epic() -> dict[str, Any]:
    return {
        "epic_id": 9057,
        "title": "FX Live Distributed Crux",
        "status": "active",
    }


def _normalize_pheromone_id(entry: Mapping[str, Any] | str) -> str:
    if isinstance(entry, str):
        return entry
    pid = entry.get("id")
    if isinstance(pid, str) and pid:
        return pid
    return hashlib.sha256(canonicalize_payload(entry)).hexdigest()[:16]


def _normalize_pheromones(
    entries: Sequence[Mapping[str, Any] | str] | None,
) -> list[dict[str, Any]]:
    raw = _default_pheromones() if entries is None else list(entries)
    out: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, Mapping):
            entry = dict(item)
            if "id" not in entry or not entry["id"]:
                entry["id"] = _normalize_pheromone_id(entry)
            out.append(entry)
        else:
            text = str(item)
            out.append({"id": text, "kind": "marker", "signal": text})
    return out


def _atomic_write_json_utf8(path: Path | str, payload: Mapping[str, Any]) -> Path:
    """Atomically write *payload* as BOM-less UTF-8 JSON to *path*."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(dict(payload), sort_keys=True, indent=2, ensure_ascii=True) + "\n").encode(
        "utf-8"
    )
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def _flip_single_byte_in_envelope_file(path: Path) -> None:
    """Flip exactly one byte inside a serialized envelope JSON payload value."""
    data = bytearray(path.read_bytes())
    marker = b'"payload_digest": "'
    idx = data.find(marker)
    if idx != -1:
        pos = idx + len(marker)
        orig = data[pos]
        data[pos] = ord("0") if orig != ord("0") else ord("1")
    elif data:
        pos = len(data) // 2
        data[pos] = data[pos] ^ 0x01
    path.write_bytes(bytes(data))


@dataclass(frozen=True, slots=True)
class HopVerificationResult:
    """Per-hop verification outcome inside the Shift N -> N+hops chain."""

    hop_index: int
    from_shift: int
    to_shift: int
    ok: bool
    envelope_digest: str
    prev_envelope_digest: str
    context_sha384: str
    pheromone_count: int
    pheromones_lost: int
    active_epic_preserved: bool
    error_code: str | None = None
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "hop_index": self.hop_index,
            "from_shift": self.from_shift,
            "to_shift": self.to_shift,
            "ok": self.ok,
            "envelope_digest": self.envelope_digest,
            "prev_envelope_digest": self.prev_envelope_digest,
            "context_sha384": self.context_sha384,
            "pheromone_count": self.pheromone_count,
            "pheromones_lost": self.pheromones_lost,
            "active_epic_preserved": self.active_epic_preserved,
            "error_code": self.error_code,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class ShiftHandoffPheromoneReceipt:
    """Structured fail-closed receipt for the Shift N -> N+hops crucible."""

    all_hops_verified: bool
    hops_completed: int
    hops_expected: int
    pheromones_initial: int
    pheromones_final: int
    pheromones_lost: int
    initial_context_sha384: str
    final_context_sha384: str
    context_digest_preserved: bool
    active_epic_preserved: bool
    alg: str
    digest_alg: str
    pqc_strict: bool
    error_code: str | None = None
    detail: str | None = None
    failed_hop: int | None = None
    hop_results: list[dict[str, Any]] = field(default_factory=list)
    completed_utc: str = ""
    exit_code: int = 1
    schema_version: str = RECEIPT_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "all_hops_verified": self.all_hops_verified,
            "hops_completed": self.hops_completed,
            "hops_expected": self.hops_expected,
            "pheromones_initial": self.pheromones_initial,
            "pheromones_final": self.pheromones_final,
            "pheromones_lost": self.pheromones_lost,
            "initial_context_sha384": self.initial_context_sha384,
            "final_context_sha384": self.final_context_sha384,
            "context_digest_preserved": self.context_digest_preserved,
            "active_epic_preserved": self.active_epic_preserved,
            "alg": self.alg,
            "digest_alg": self.digest_alg,
            "pqc_strict": self.pqc_strict,
            "error_code": self.error_code,
            "detail": self.detail,
            "failed_hop": self.failed_hop,
            "hop_results": list(self.hop_results),
            "completed_utc": self.completed_utc,
            "exit_code": self.exit_code,
        }


def _build_failure_receipt(
    *,
    hops_completed: int,
    hops_expected: int,
    pheromones_initial: int,
    pheromones_final: int,
    pheromones_lost: int,
    initial_context_sha384: str,
    final_context_sha384: str,
    context_digest_preserved: bool,
    active_epic_preserved: bool,
    alg: str,
    digest_alg: str,
    pqc_strict: bool,
    error_code: str,
    detail: str,
    failed_hop: int | None,
    hop_results: list[dict[str, Any]],
    receipt_out: Path | str | None,
) -> ShiftHandoffPheromoneReceipt:
    receipt = ShiftHandoffPheromoneReceipt(
        all_hops_verified=False,
        hops_completed=hops_completed,
        hops_expected=hops_expected,
        pheromones_initial=pheromones_initial,
        pheromones_final=pheromones_final,
        pheromones_lost=pheromones_lost,
        initial_context_sha384=initial_context_sha384,
        final_context_sha384=final_context_sha384,
        context_digest_preserved=context_digest_preserved,
        active_epic_preserved=active_epic_preserved,
        alg=alg,
        digest_alg=digest_alg,
        pqc_strict=pqc_strict,
        error_code=error_code,
        detail=detail,
        failed_hop=failed_hop,
        hop_results=hop_results,
        completed_utc=_utc_now_iso(),
        exit_code=1,
    )
    if receipt_out is not None:
        _atomic_write_json_utf8(receipt_out, receipt.to_dict())
    return receipt


def _envelope_digest(envelope: HandoffEnvelope, *, digest_alg: str) -> str:
    return hash_bytes(envelope.to_json(indent=None).encode("utf-8"), alg=digest_alg)


def run_shift_handoff_pheromone_crucible(
    *,
    hops: int = 5,
    start_shift: int = 1,
    initial_context: Mapping[str, Any] | None = None,
    initial_pheromones: Sequence[Mapping[str, Any] | str] | None = None,
    active_epic: Mapping[str, Any] | None = None,
    alg: str = DEFAULT_PQC_ALG,
    digest_alg: str = DEFAULT_DIGEST_ALG,
    pqc_strict: bool = True,
    work_dir: Path | str | None = None,
    receipt_out: Path | str | None = None,
    tamper_hop: int | None = None,
    drop_pheromone_hop: int | None = None,
    drift_epic_hop: int | None = None,
    drift_context_hop: int | None = None,
    keypair: KeyPair | None = None,
    deterministic: bool = False,
) -> ShiftHandoffPheromoneReceipt:
    """Run a real PQC-sealed multi-hop Shift ``N -> N+hops`` integrity crucible."""
    if hops < 1:
        msg = f"hops must be >= 1, got {hops}"
        raise ValueError(msg)

    norm_alg = alg.strip().lower()
    context_obj = dict(_default_context() if initial_context is None else initial_context)
    pheromones = _normalize_pheromones(initial_pheromones)
    epic_obj = dict(_default_active_epic() if active_epic is None else active_epic)

    initial_context_sha384 = hash_bytes(canonicalize_payload(context_obj), alg=digest_alg)
    initial_epic_digest = hash_bytes(canonicalize_payload(epic_obj), alg=digest_alg)
    expected_pheromone_ids = [_normalize_pheromone_id(p) for p in pheromones]
    expected_pheromone_set = set(expected_pheromone_ids)

    # Fail closed immediately on deprecated algorithms under pqc_strict=True.
    if norm_alg in DEPRECATED_ALGS and pqc_strict:
        return _build_failure_receipt(
            hops_completed=0,
            hops_expected=hops,
            pheromones_initial=len(pheromones),
            pheromones_final=0,
            pheromones_lost=len(pheromones),
            initial_context_sha384=initial_context_sha384,
            final_context_sha384="",
            context_digest_preserved=False,
            active_epic_preserved=False,
            alg=norm_alg,
            digest_alg=digest_alg,
            pqc_strict=pqc_strict,
            error_code=ERR_DEPRECATED_ALG_BLOCKED,
            detail=f"Legacy algorithm {norm_alg!r} is blocked under pqc_strict=True",
            failed_hop=None,
            hop_results=[],
            receipt_out=receipt_out,
        )

    kp = keypair if keypair is not None else generate_keypair(norm_alg)
    managed_tmp: tempfile.TemporaryDirectory[str] | None = None
    if work_dir is None:
        managed_tmp = tempfile.TemporaryDirectory(prefix="fx3_shift_handoff_")
        chain_dir = Path(managed_tmp.name)
    else:
        chain_dir = Path(work_dir)
        chain_dir.mkdir(parents=True, exist_ok=True)

    hop_results: list[dict[str, Any]] = []
    current_context = dict(context_obj)
    current_pheromones = [dict(p) for p in pheromones]
    current_epic = dict(epic_obj)
    prev_digest = "0" * len(initial_context_sha384)
    hops_completed = 0
    final_context_sha384 = initial_context_sha384

    try:
        for hop_index in range(1, hops + 1):
            from_shift = start_shift + hop_index - 1
            to_shift = from_shift + 1

            # Optional fault injections for negative crucible verification.
            if drop_pheromone_hop == hop_index and current_pheromones:
                current_pheromones = current_pheromones[:-1]
            if drift_epic_hop == hop_index:
                current_epic = dict(current_epic)
                current_epic["status"] = "drifted"
                current_epic["epic_id"] = int(current_epic.get("epic_id", 0)) + 1
            if drift_context_hop == hop_index:
                current_context = dict(current_context)
                current_context["drifted_at_hop"] = hop_index

            hop_context_sha384 = hash_bytes(canonicalize_payload(current_context), alg=digest_alg)
            payload: dict[str, Any] = {
                "hop_index": hop_index,
                "from_shift": from_shift,
                "to_shift": to_shift,
                "prev_envelope_digest": prev_digest,
                "context": current_context,
                "context_sha384": hop_context_sha384,
                "pheromones": current_pheromones,
                "active_epic": current_epic,
            }

            envelope = seal_handoff_envelope(
                payload,
                kp,
                alg=norm_alg,
                digest_alg=digest_alg,
                pqc_strict=pqc_strict,
                deterministic=deterministic,
            )
            env_path = chain_dir / f"hop_{hop_index:02d}_shift_{from_shift}_to_{to_shift}.json"
            write_handoff_envelope(envelope, env_path)

            if tamper_hop == hop_index:
                _flip_single_byte_in_envelope_file(env_path)

            # Read back from disk and verify fail-closed.
            try:
                loaded_env = read_handoff_envelope(env_path)
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                hop_results.append(
                    HopVerificationResult(
                        hop_index=hop_index,
                        from_shift=from_shift,
                        to_shift=to_shift,
                        ok=False,
                        envelope_digest="",
                        prev_envelope_digest=prev_digest,
                        context_sha384="",
                        pheromone_count=0,
                        pheromones_lost=len(expected_pheromone_set),
                        active_epic_preserved=False,
                        error_code=ERR_HANDOFF_TAMPER_DETECTED,
                        detail=f"Malformed or tampered envelope at hop {hop_index}: {exc}",
                    ).to_dict()
                )
                return _build_failure_receipt(
                    hops_completed=hops_completed,
                    hops_expected=hops,
                    pheromones_initial=len(pheromones),
                    pheromones_final=0,
                    pheromones_lost=len(expected_pheromone_set),
                    initial_context_sha384=initial_context_sha384,
                    final_context_sha384="",
                    context_digest_preserved=False,
                    active_epic_preserved=False,
                    alg=norm_alg,
                    digest_alg=digest_alg,
                    pqc_strict=pqc_strict,
                    error_code=ERR_HANDOFF_TAMPER_DETECTED,
                    detail=f"Malformed or tampered envelope at hop {hop_index}: {exc}",
                    failed_hop=hop_index,
                    hop_results=hop_results,
                    receipt_out=receipt_out,
                )

            ver = verify_handoff_envelope(loaded_env, kp.public_key, pqc_strict=pqc_strict)
            if not ver.ok or ver.payload is None:
                err_code = (
                    ERR_DEPRECATED_ALG_BLOCKED
                    if ver.error_code == ERR_DEPRECATED_ALG_BLOCKED
                    else ERR_HANDOFF_TAMPER_DETECTED
                )
                hop_results.append(
                    HopVerificationResult(
                        hop_index=hop_index,
                        from_shift=from_shift,
                        to_shift=to_shift,
                        ok=False,
                        envelope_digest="",
                        prev_envelope_digest=prev_digest,
                        context_sha384="",
                        pheromone_count=0,
                        pheromones_lost=len(expected_pheromone_set),
                        active_epic_preserved=False,
                        error_code=err_code,
                        detail=ver.detail or ver.error_code or "Verification failed",
                    ).to_dict()
                )
                return _build_failure_receipt(
                    hops_completed=hops_completed,
                    hops_expected=hops,
                    pheromones_initial=len(pheromones),
                    pheromones_final=0,
                    pheromones_lost=len(expected_pheromone_set),
                    initial_context_sha384=initial_context_sha384,
                    final_context_sha384="",
                    context_digest_preserved=False,
                    active_epic_preserved=False,
                    alg=norm_alg,
                    digest_alg=digest_alg,
                    pqc_strict=pqc_strict,
                    error_code=err_code,
                    detail=ver.detail or ver.error_code or "Verification failed",
                    failed_hop=hop_index,
                    hop_results=hop_results,
                    receipt_out=receipt_out,
                )

            verified_payload = ver.payload
            # Verify chain linkage.
            if (
                verified_payload.get("hop_index") != hop_index
                or verified_payload.get("from_shift") != from_shift
                or verified_payload.get("to_shift") != to_shift
                or verified_payload.get("prev_envelope_digest") != prev_digest
            ):
                detail = f"Chain linkage mismatch at hop {hop_index}"
                hop_results.append(
                    HopVerificationResult(
                        hop_index=hop_index,
                        from_shift=from_shift,
                        to_shift=to_shift,
                        ok=False,
                        envelope_digest="",
                        prev_envelope_digest=prev_digest,
                        context_sha384="",
                        pheromone_count=0,
                        pheromones_lost=len(expected_pheromone_set),
                        active_epic_preserved=False,
                        error_code=ERR_CHAIN_LINK_BROKEN,
                        detail=detail,
                    ).to_dict()
                )
                return _build_failure_receipt(
                    hops_completed=hops_completed,
                    hops_expected=hops,
                    pheromones_initial=len(pheromones),
                    pheromones_final=0,
                    pheromones_lost=len(expected_pheromone_set),
                    initial_context_sha384=initial_context_sha384,
                    final_context_sha384="",
                    context_digest_preserved=False,
                    active_epic_preserved=False,
                    alg=norm_alg,
                    digest_alg=digest_alg,
                    pqc_strict=pqc_strict,
                    error_code=ERR_CHAIN_LINK_BROKEN,
                    detail=detail,
                    failed_hop=hop_index,
                    hop_results=hop_results,
                    receipt_out=receipt_out,
                )

            # Verify pheromone continuity.
            hop_pheromones = verified_payload.get("pheromones")
            hop_pheromone_list = hop_pheromones if isinstance(hop_pheromones, list) else []
            hop_pheromone_ids = {_normalize_pheromone_id(p) for p in hop_pheromone_list}
            missing_ids = sorted(expected_pheromone_set - hop_pheromone_ids)
            lost_count = len(missing_ids)

            # Verify context SHA-384 preservation.
            hop_ctx = verified_payload.get("context")
            actual_ctx_sha384 = (
                hash_bytes(canonicalize_payload(hop_ctx), alg=digest_alg)
                if isinstance(hop_ctx, Mapping)
                else ""
            )
            final_context_sha384 = actual_ctx_sha384
            ctx_ok = actual_ctx_sha384 == initial_context_sha384

            # Verify active epic state continuity.
            hop_epic = verified_payload.get("active_epic")
            actual_epic_digest = (
                hash_bytes(canonicalize_payload(hop_epic), alg=digest_alg)
                if isinstance(hop_epic, Mapping)
                else ""
            )
            epic_ok = actual_epic_digest == initial_epic_digest

            env_digest = _envelope_digest(loaded_env, digest_alg=digest_alg)

            if lost_count > 0:
                detail = f"Dropped {lost_count} pheromone(s) at hop {hop_index}: {missing_ids}"
                hop_results.append(
                    HopVerificationResult(
                        hop_index=hop_index,
                        from_shift=from_shift,
                        to_shift=to_shift,
                        ok=False,
                        envelope_digest=env_digest,
                        prev_envelope_digest=prev_digest,
                        context_sha384=actual_ctx_sha384,
                        pheromone_count=len(hop_pheromone_list),
                        pheromones_lost=lost_count,
                        active_epic_preserved=epic_ok,
                        error_code=ERR_PHEROMONE_DROPPED,
                        detail=detail,
                    ).to_dict()
                )
                return _build_failure_receipt(
                    hops_completed=hops_completed,
                    hops_expected=hops,
                    pheromones_initial=len(pheromones),
                    pheromones_final=len(hop_pheromone_list),
                    pheromones_lost=lost_count,
                    initial_context_sha384=initial_context_sha384,
                    final_context_sha384=final_context_sha384,
                    context_digest_preserved=ctx_ok,
                    active_epic_preserved=epic_ok,
                    alg=norm_alg,
                    digest_alg=digest_alg,
                    pqc_strict=pqc_strict,
                    error_code=ERR_PHEROMONE_DROPPED,
                    detail=detail,
                    failed_hop=hop_index,
                    hop_results=hop_results,
                    receipt_out=receipt_out,
                )

            if not ctx_ok:
                detail = f"Context digest mismatch at hop {hop_index}"
                hop_results.append(
                    HopVerificationResult(
                        hop_index=hop_index,
                        from_shift=from_shift,
                        to_shift=to_shift,
                        ok=False,
                        envelope_digest=env_digest,
                        prev_envelope_digest=prev_digest,
                        context_sha384=actual_ctx_sha384,
                        pheromone_count=len(hop_pheromone_list),
                        pheromones_lost=0,
                        active_epic_preserved=epic_ok,
                        error_code=ERR_CONTEXT_DIGEST_MISMATCH,
                        detail=detail,
                    ).to_dict()
                )
                return _build_failure_receipt(
                    hops_completed=hops_completed,
                    hops_expected=hops,
                    pheromones_initial=len(pheromones),
                    pheromones_final=len(hop_pheromone_list),
                    pheromones_lost=0,
                    initial_context_sha384=initial_context_sha384,
                    final_context_sha384=final_context_sha384,
                    context_digest_preserved=False,
                    active_epic_preserved=epic_ok,
                    alg=norm_alg,
                    digest_alg=digest_alg,
                    pqc_strict=pqc_strict,
                    error_code=ERR_CONTEXT_DIGEST_MISMATCH,
                    detail=detail,
                    failed_hop=hop_index,
                    hop_results=hop_results,
                    receipt_out=receipt_out,
                )

            if not epic_ok:
                detail = f"Active epic state drift detected at hop {hop_index}"
                hop_results.append(
                    HopVerificationResult(
                        hop_index=hop_index,
                        from_shift=from_shift,
                        to_shift=to_shift,
                        ok=False,
                        envelope_digest=env_digest,
                        prev_envelope_digest=prev_digest,
                        context_sha384=actual_ctx_sha384,
                        pheromone_count=len(hop_pheromone_list),
                        pheromones_lost=0,
                        active_epic_preserved=False,
                        error_code=ERR_EPIC_STATE_DRIFT,
                        detail=detail,
                    ).to_dict()
                )
                return _build_failure_receipt(
                    hops_completed=hops_completed,
                    hops_expected=hops,
                    pheromones_initial=len(pheromones),
                    pheromones_final=len(hop_pheromone_list),
                    pheromones_lost=0,
                    initial_context_sha384=initial_context_sha384,
                    final_context_sha384=final_context_sha384,
                    context_digest_preserved=True,
                    active_epic_preserved=False,
                    alg=norm_alg,
                    digest_alg=digest_alg,
                    pqc_strict=pqc_strict,
                    error_code=ERR_EPIC_STATE_DRIFT,
                    detail=detail,
                    failed_hop=hop_index,
                    hop_results=hop_results,
                    receipt_out=receipt_out,
                )

            hop_results.append(
                HopVerificationResult(
                    hop_index=hop_index,
                    from_shift=from_shift,
                    to_shift=to_shift,
                    ok=True,
                    envelope_digest=env_digest,
                    prev_envelope_digest=prev_digest,
                    context_sha384=actual_ctx_sha384,
                    pheromone_count=len(hop_pheromone_list),
                    pheromones_lost=0,
                    active_epic_preserved=True,
                ).to_dict()
            )
            hops_completed += 1
            prev_digest = env_digest
            current_context = dict(hop_ctx)
            current_pheromones = [dict(p) for p in hop_pheromone_list]
            current_epic = dict(hop_epic)

        receipt = ShiftHandoffPheromoneReceipt(
            all_hops_verified=True,
            hops_completed=hops_completed,
            hops_expected=hops,
            pheromones_initial=len(pheromones),
            pheromones_final=len(current_pheromones),
            pheromones_lost=0,
            initial_context_sha384=initial_context_sha384,
            final_context_sha384=final_context_sha384,
            context_digest_preserved=True,
            active_epic_preserved=True,
            alg=norm_alg,
            digest_alg=digest_alg,
            pqc_strict=pqc_strict,
            error_code=None,
            detail=None,
            failed_hop=None,
            hop_results=hop_results,
            completed_utc=_utc_now_iso(),
            exit_code=0,
        )
        if receipt_out is not None:
            _atomic_write_json_utf8(receipt_out, receipt.to_dict())
        return receipt
    finally:
        if managed_tmp is not None:
            managed_tmp.cleanup()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Run the FX-3 (#9062) live PQC Shift-Handoff Context Integrity "
            "& Pheromone Replay Crucible."
        )
    )
    parser.add_argument("--hops", type=int, default=5, help="Number of handoff hops (default: 5).")
    parser.add_argument("--alg", default=DEFAULT_PQC_ALG, help="PQC signature algorithm.")
    parser.add_argument("--digest-alg", default=DEFAULT_DIGEST_ALG, help="CNSA 2.0 digest alg.")
    parser.add_argument(
        "--receipt-out",
        default="",
        help="Optional output path for BOM-less UTF-8 JSON receipt.",
    )
    parser.add_argument(
        "--allow-legacy",
        action="store_true",
        help="Disable pqc_strict mode.",
    )
    parser.add_argument(
        "--tamper-hop",
        type=int,
        default=None,
        help="Inject a 1-byte tamper at the given 1-indexed hop.",
    )
    parser.add_argument(
        "--drop-pheromone-hop",
        type=int,
        default=None,
        help="Inject a dropped pheromone at the given 1-indexed hop.",
    )
    parser.add_argument(
        "--drift-epic-hop",
        type=int,
        default=None,
        help="Inject active epic state drift at the given 1-indexed hop.",
    )
    args = parser.parse_args(argv)
    receipt = run_shift_handoff_pheromone_crucible(
        hops=args.hops,
        alg=args.alg,
        digest_alg=args.digest_alg,
        pqc_strict=not args.allow_legacy,
        receipt_out=args.receipt_out or None,
        tamper_hop=args.tamper_hop,
        drop_pheromone_hop=args.drop_pheromone_hop,
        drift_epic_hop=args.drift_epic_hop,
    )
    print(json.dumps(receipt.to_dict(), sort_keys=True))
    return receipt.exit_code


__all__ = [
    "ERR_CHAIN_LINK_BROKEN",
    "ERR_CONTEXT_DIGEST_MISMATCH",
    "ERR_DEPRECATED_ALG_BLOCKED",
    "ERR_EPIC_STATE_DRIFT",
    "ERR_HANDOFF_TAMPER_DETECTED",
    "ERR_PHEROMONE_DROPPED",
    "RECEIPT_SCHEMA_VERSION",
    "HopVerificationResult",
    "ShiftHandoffPheromoneReceipt",
    "main",
    "run_shift_handoff_pheromone_crucible",
]

if __name__ == "__main__":
    sys.exit(main())
