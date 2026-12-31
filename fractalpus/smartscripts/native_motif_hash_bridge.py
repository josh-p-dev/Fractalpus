"""Pure-stdlib Python bridge for Pure-Blood S0 ``motif_hash_s0``.

Discovers the compiled ``motif_hash_s0`` Blood binary when available and invokes
it silently (``CREATE_NO_WINDOW`` on Windows). When the native binary is absent
or unavailable, falls back transparently to a parity-equivalent pure-stdlib
canonicalizer, volatile-parameter redactor, 64-bit FNV-1a hasher, and batch
deduplicator/grouper.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "BACKEND_BLOOD",
    "BACKEND_PYTHON",
    "ENV_BIN_OVERRIDE",
    "FNV1A_64_OFFSET_BASIS",
    "FNV1A_64_PRIME",
    "canonicalize_steps",
    "evaluate_batch",
    "evaluate_batch_json",
    "fnv1a_64",
    "fnv1a_64_hex",
    "health_receipt",
    "main",
    "normalize_verb",
    "redact_params",
    "resolve_motif_hash_s0_binary",
]

ENV_BIN_OVERRIDE = "FRACTALPUS_MOTIF_HASH_S0_BIN"
BACKEND_BLOOD = "blood_s0"
BACKEND_PYTHON = "python_fallback"
PACKAGE_NAME = "motif_hash_s0"

FNV1A_64_OFFSET_BASIS = 14695981039346656037
FNV1A_64_PRIME = 1099511628211
_UINT64_MASK = 0xFFFFFFFFFFFFFFFF

_NATIVE_CANDIDATE_RELPATHS: tuple[Path, ...] = (
    Path("fractalpus-native") / "motif_hash_s0" / "target" / "release" / "motif_hash_s0.exe",
    Path("fractalpus-native") / "motif_hash_s0" / "target" / "release" / "motif_hash_s0",
    Path("fractalpus-native") / "motif_hash_s0" / "target" / "debug" / "motif_hash_s0.exe",
    Path("fractalpus-native") / "motif_hash_s0" / "target" / "debug" / "motif_hash_s0",
    Path("fractalpus-native") / "motif_hash_s0" / "target" / "motif_hash_s0.exe",
    Path("fractalpus-native") / "motif_hash_s0" / "target" / "motif_hash_s0",
    Path("fractalpus-native") / "motif_hash_s0" / "build" / "motif_hash_s0.exe",
    Path("fractalpus-native") / "motif_hash_s0" / "build" / "motif_hash_s0",
    Path("fractalpus-native") / "motif_hash_s0" / "motif_hash_s0.exe",
    Path("fractalpus-native") / "motif_hash_s0" / "motif_hash_s0",
)

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_ISO_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})?"
)
_WIN_ABS_PATH_RE = re.compile(r"[A-Za-z]:[/\\][^\s,;)\]}\"']*")
_POSIX_ABS_PATH_RE = re.compile(r"(?:(?<=^)|(?<=[\s,;)\]}\"'=]))/[^\s,;)\]}\"']+")
_LONG_NUM_RE = re.compile(r"\b\d{6,}\b")
_WS_RE = re.compile(r"\s+")


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def resolve_motif_hash_s0_binary(repo_root: Path | None = None) -> Path | None:
    """Return path to compiled ``motif_hash_s0`` binary if present."""
    override = os.environ.get(ENV_BIN_OVERRIDE, "").strip()
    if override:
        candidate = Path(override)
        if candidate.is_file():
            return candidate
    root = repo_root if repo_root is not None else _default_repo_root()
    for rel in _NATIVE_CANDIDATE_RELPATHS:
        candidate = root / rel
        if candidate.is_file():
            return candidate
    return None


def normalize_verb(text: str) -> str:
    """Trim whitespace and lowercase an action or tool verb."""
    return text.strip().lower()


def redact_params(params: str) -> str:
    """Redact volatile parameter tokens (UUIDs, timestamps, abs paths, long ints)."""
    value = params.strip()
    if not value:
        return ""
    value = _UUID_RE.sub("<uuid>", value)
    value = _ISO_TS_RE.sub("<ts>", value)
    value = _WIN_ABS_PATH_RE.sub("<path>", value)
    value = _POSIX_ABS_PATH_RE.sub("<path>", value)
    value = _LONG_NUM_RE.sub("<num>", value)
    return _WS_RE.sub(" ", value)


def canonicalize_steps(steps: Sequence[Mapping[str, Any]]) -> str:
    """Canonicalize an ordered SmartScript step sequence into a stable string."""
    parts: list[str] = []
    for step in steps:
        action = normalize_verb(str(step.get("action", "")))
        tool = normalize_verb(str(step.get("tool", "")))
        params = redact_params(str(step.get("params", "")))
        parts.append(f"{action}|{tool}|{params}")
    return ";".join(parts)


def fnv1a_64(text: str) -> int:
    """Compute deterministic 64-bit FNV-1a hash of UTF-8 encoded text."""
    h = FNV1A_64_OFFSET_BASIS
    for byte in text.encode("utf-8"):
        h ^= byte
        h = (h * FNV1A_64_PRIME) & _UINT64_MASK
    return h


def fnv1a_64_hex(text: str) -> str:
    """Compute deterministic 16-character lowercase hex FNV-1a hash."""
    return f"{fnv1a_64(text):016x}"


def _make_error_receipt(msg: str, *, engine: str = BACKEND_PYTHON) -> dict[str, Any]:
    return {
        "ok": False,
        "engine": engine,
        "evaluated": 0,
        "unique_count": 0,
        "fingerprints": [],
        "groups": [],
        "error": msg,
    }


def _evaluate_batch_python(motifs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    fingerprints: list[dict[str, Any]] = []
    groups_by_hash: dict[str, dict[str, Any]] = {}

    for motif in motifs:
        if not isinstance(motif, Mapping):
            return _make_error_receipt("malformed_json")
        motif_id = str(motif.get("id", ""))
        raw_steps = motif.get("steps", [])
        if not isinstance(raw_steps, list):
            return _make_error_receipt("malformed_json")
        steps: list[Mapping[str, Any]] = []
        for s in raw_steps:
            if not isinstance(s, Mapping):
                return _make_error_receipt("malformed_json")
            steps.append(s)

        canonical = canonicalize_steps(steps)
        h_u64 = fnv1a_64(canonical)
        h_hex = f"{h_u64:016x}"
        fingerprints.append(
            {
                "id": motif_id,
                "canonical_sequence": canonical,
                "step_count": len(steps),
                "hash_u64": h_u64,
                "hash_hex": h_hex,
            }
        )
        existing = groups_by_hash.get(h_hex)
        if existing is None:
            groups_by_hash[h_hex] = {
                "hash_hex": h_hex,
                "count": 1,
                "ids": [motif_id],
                "canonical_sequence": canonical,
            }
        else:
            existing["count"] += 1
            existing["ids"].append(motif_id)

    groups = list(groups_by_hash.values())
    return {
        "ok": True,
        "engine": BACKEND_PYTHON,
        "evaluated": len(fingerprints),
        "unique_count": len(groups),
        "fingerprints": fingerprints,
        "groups": groups,
        "error": "",
    }


def _invoke_native(
    binary: Path,
    args: Sequence[str],
    *,
    input_text: str | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any] | None:
    kwargs = windows_silent_subprocess_kwargs()
    try:
        proc = subprocess.run(
            [str(binary), *args],
            input=input_text,
            text=True,
            capture_output=True,
            timeout=timeout_s,
            check=False,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = (proc.stdout or "").strip()
    if not out:
        return None
    try:
        parsed = json.loads(out)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def health_receipt(*, prefer_native: bool = True, repo_root: Path | None = None) -> dict[str, Any]:
    """Return structured health receipt using native binary when available."""
    if prefer_native:
        binary = resolve_motif_hash_s0_binary(repo_root=repo_root)
        if binary is not None:
            native = _invoke_native(binary, ["--health"])
            if native is not None and "ok" in native:
                return native
    return {
        "ok": True,
        "package": PACKAGE_NAME,
        "engine": BACKEND_PYTHON,
        "unsafe_used": False,
        "crypto_std_used": False,
    }


def evaluate_batch(
    batch: Mapping[str, Any],
    *,
    prefer_native: bool = True,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Fingerprint and group a motif batch dict."""
    if not isinstance(batch, Mapping):
        return _make_error_receipt("malformed_json")
    raw_motifs = batch.get("motifs")
    if not isinstance(raw_motifs, list):
        return _make_error_receipt("malformed_json")
    if prefer_native:
        binary = resolve_motif_hash_s0_binary(repo_root=repo_root)
        if binary is not None:
            payload = json.dumps(batch, separators=(",", ":"))
            native = _invoke_native(binary, ["eval"], input_text=payload)
            if native is not None and "ok" in native:
                return native
    return _evaluate_batch_python(raw_motifs)


def evaluate_batch_json(
    raw_json: str,
    *,
    prefer_native: bool = True,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Fingerprint and group a motif batch from a raw JSON string."""
    if prefer_native:
        binary = resolve_motif_hash_s0_binary(repo_root=repo_root)
        if binary is not None:
            native = _invoke_native(binary, ["eval"], input_text=raw_json)
            if native is not None and "ok" in native:
                return native
    try:
        parsed = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError, ValueError):
        return _make_error_receipt("malformed_json")
    if not isinstance(parsed, dict):
        return _make_error_receipt("malformed_json")
    return evaluate_batch(parsed, prefer_native=False)


def main(argv: Sequence[str] | None = None) -> int:
    """Live CLI entrypoint supporting ``--health`` and ``hash|fingerprint|eval``."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0].strip() in ("--health", "health", "--version"):
        print(json.dumps(health_receipt()))
        return 0

    cmd = args[0].strip()
    if cmd in ("hash", "fingerprint", "eval"):
        raw = args[1] if len(args) > 1 else sys.stdin.read()
        receipt = evaluate_batch_json(raw)
        print(json.dumps(receipt))
        return 0 if receipt.get("ok") else 2

    print(json.dumps(_make_error_receipt("unknown_command")))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
