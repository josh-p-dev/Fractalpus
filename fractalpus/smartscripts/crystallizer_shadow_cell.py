"""Deterministic shadow-replay verification gate for SmartScript crystallization.

Pure Python 3.10+ stdlib cell composing
``fractalpus.smartscripts.wal_motif_shadow_compiler`` to enforce fail-closed
safety and shadow-replay verification before any WAL motif is staged or
activated by the autopilot SmartScript crystallizer.

Design invariants:
- Fails closed on ``CompilationGateError`` (unsafe step, empty steps,
  shadow-replay divergence, or replay exception) and malformed step inputs.
- Never writes a receipt or allows activation when verification fails.
- Persists SHA-256 ``WalMotifShadowReceipt`` JSON artifacts atomically via
  ``compile_wal_motif_with_shadow_receipt(..., receipt_path=...)``.
- Zero external dependencies, zero invented concurrency caps, zero unbounded
  file reads.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import CompilationGateError
from fractalpus.smartscripts.wal_motif_shadow_compiler import (
    WalMotifShadowReceipt,
    _compute_receipt_digest,
    compile_wal_motif_with_shadow_receipt,
)

__all__ = [
    "ShadowGateDecision",
    "verify_and_persist_shadow_receipt",
    "verify_shadow_receipt_integrity",
]

_SAFE_MOTIF_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ShadowGateDecision:
    """Immutable decision returned by the crystallizer shadow-replay gate."""

    motif_id: str
    passed: bool
    activated: bool
    receipt: WalMotifShadowReceipt | None
    receipt_path: str | None
    rejection_reason: str | None
    compiled_digest: str | None
    receipt_digest: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "motif_id": self.motif_id,
            "passed": bool(self.passed),
            "activated": bool(self.activated),
            "receipt": self.receipt.to_dict() if self.receipt is not None else None,
            "receipt_path": self.receipt_path,
            "rejection_reason": self.rejection_reason,
            "compiled_digest": self.compiled_digest,
            "receipt_digest": self.receipt_digest,
        }


def _safe_motif_filename(motif_id: str) -> str:
    cleaned = _SAFE_MOTIF_ID_RE.sub("_", str(motif_id).strip()).strip("._-")
    return cleaned or "wal-motif"


def _split_command_argv(command: str) -> list[str]:
    text = command.strip()
    if not text:
        return []
    try:
        parts = shlex.split(text, posix=(os.name != "nt"))
    except ValueError:
        parts = text.split()
    argv: list[str] = []
    for part in parts:
        token = part.strip()
        if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}:
            token = token[1:-1]
        if token:
            argv.append(token)
    return argv


def _normalize_step(raw: Any, index: int) -> Any:
    """Normalize raw WAL step inputs into ``SmartScriptStep``-compatible values."""
    from fractalpus.smartscripts.compiler import SmartScriptStep

    if isinstance(raw, SmartScriptStep):
        return raw

    if isinstance(raw, str):
        cmd = raw.strip()
        if not cmd:
            raise CompilationGateError(f"WAL motif step {index} command string is empty")
        argv = _split_command_argv(cmd)
        return {
            "step_index": index,
            "step_kind": "shell",
            "modality": "cli",
            "action": cmd,
            "params": {"argv": argv, "command": cmd},
        }

    if isinstance(raw, Mapping):
        data = dict(raw)
        data.setdefault("step_index", index)

        raw_params = data.get("params")
        params: dict[str, Any] = dict(raw_params) if isinstance(raw_params, Mapping) else {}

        cmd_hint = ""
        for key in ("action", "command", "cmd"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                cmd_hint = val.strip()
                break

        if not data.get("action") and cmd_hint:
            data["action"] = cmd_hint

        if not data.get("step_kind"):
            has_shell_hint = (
                "argv" in params
                or "argv" in data
                or "command" in params
                or "command" in data
                or "cmd" in data
            )
            data["step_kind"] = "shell" if has_shell_hint else "verify"
        elif str(data.get("step_kind")).strip().lower() == "shell_command":
            data["step_kind"] = "shell"

        if not data.get("modality"):
            data["modality"] = "cli"

        if "argv" not in params and isinstance(data.get("argv"), list):
            params["argv"] = list(data["argv"])
        if "command" not in params and isinstance(data.get("command"), str):
            params["command"] = data["command"]
        if data.get("step_kind") == "shell" and "argv" not in params:
            argv_source = params.get("command") if isinstance(params.get("command"), str) else cmd_hint
            if argv_source:
                params["argv"] = _split_command_argv(argv_source)

        data["params"] = params
        return data

    raise CompilationGateError(
        f"WAL motif step {index} must be str, Mapping, or SmartScriptStep, "
        f"got {type(raw).__name__}"
    )


def verify_and_persist_shadow_receipt(
    steps: Sequence[Any],
    *,
    motif_id: str,
    receipts_dir: Path | str,
    shadow_replay: Callable[[list[dict[str, Any]]], Any] | None = None,
    expected_shadow_digest: str | None = None,
    dry_run: bool = False,
    auto_activate: bool = False,
) -> ShadowGateDecision:
    """Validate and shadow-verify a WAL motif, persisting its receipt atomically.

    Fails closed on ``CompilationGateError`` (and malformed step ``ValueError``):
    never writes a receipt file and always returns ``passed=False, activated=False``.
    """
    motif_str = str(motif_id) if motif_id is not None else ""
    try:
        if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes)):
            raise CompilationGateError("WAL motif steps must be a non-empty sequence")
        normalized = [_normalize_step(raw, idx) for idx, raw in enumerate(steps)]
        target_path = Path(receipts_dir) / f"{_safe_motif_filename(motif_str)}.shadow_receipt.json"
        receipt_path = None if dry_run else target_path
        receipt = compile_wal_motif_with_shadow_receipt(
            normalized,
            motif_id=motif_str,
            shadow_replay=shadow_replay,
            expected_shadow_digest=expected_shadow_digest,
            receipt_path=receipt_path,
        )
    except (CompilationGateError, ValueError) as exc:
        return ShadowGateDecision(
            motif_id=motif_str,
            passed=False,
            activated=False,
            receipt=None,
            receipt_path=None,
            rejection_reason=str(exc),
            compiled_digest=None,
            receipt_digest=None,
        )

    return ShadowGateDecision(
        motif_id=receipt.motif_id,
        passed=True,
        activated=bool(auto_activate),
        receipt=receipt,
        receipt_path=None if dry_run else str(target_path),
        rejection_reason=None,
        compiled_digest=receipt.compiled_digest,
        receipt_digest=receipt.receipt_digest,
    )


def verify_shadow_receipt_integrity(
    receipt_data_or_path: Mapping[str, Any] | WalMotifShadowReceipt | Path | str,
) -> bool:
    """Recompute and verify a persisted ``WalMotifShadowReceipt`` digest and flags.

    Returns ``True`` only when ``shadow_verified is True``,
    ``safety_verified is True``, all required fields have valid types, and the
    recomputed SHA-256 ``receipt_digest`` matches the stored value.
    """
    data: Mapping[str, Any]
    if isinstance(receipt_data_or_path, WalMotifShadowReceipt):
        data = receipt_data_or_path.to_dict()
    elif isinstance(receipt_data_or_path, Mapping):
        data = receipt_data_or_path
    elif isinstance(receipt_data_or_path, (Path, str)):
        path = Path(receipt_data_or_path)
        if not path.is_file():
            return False
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return False
        if not isinstance(loaded, Mapping):
            return False
        data = loaded
    else:
        return False

    motif_id = data.get("motif_id")
    step_count = data.get("step_count")
    compiled_digest = data.get("compiled_digest")
    shadow_digest = data.get("shadow_digest")
    shadow_verified = data.get("shadow_verified")
    safety_verified = data.get("safety_verified")
    receipt_digest = data.get("receipt_digest")

    if not isinstance(motif_id, str) or not motif_id.strip():
        return False
    if type(step_count) is not int or step_count < 1:
        return False
    if not isinstance(compiled_digest, str) or not _HEX64_RE.match(compiled_digest.lower()):
        return False
    if not isinstance(shadow_digest, str) or not _HEX64_RE.match(shadow_digest.lower()):
        return False
    if shadow_verified is not True or safety_verified is not True:
        return False
    if not isinstance(receipt_digest, str) or not _HEX64_RE.match(receipt_digest.lower()):
        return False

    expected = _compute_receipt_digest(
        motif_id=motif_id,
        step_count=step_count,
        compiled_digest=compiled_digest,
        shadow_digest=shadow_digest,
        shadow_verified=True,
        safety_verified=True,
    )
    return hmac.compare_digest(expected, receipt_digest.lower())
