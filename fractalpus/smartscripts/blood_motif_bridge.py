"""Pure-Blood S0 SmartScript WAL Motif Miner bridge with graceful Python fallback.

Dynamically discovers the compiled ``native/wal_motif_miner`` Blood binary when
available and invokes it with incremental byte-offset arguments. When the native
binary has not been built or cannot execute, transparently falls back to a
deterministic, zero-dependency pure-Python incremental byte-offset miner.

Persists incremental byte-offset checkpoints atomically so repeated scans only
process newly appended WAL bytes, and bridges mined motifs into
``smartscript_crystallizer`` / ``smartscript-depot`` graduation candidate payloads.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "BACKEND_BLOOD",
    "BACKEND_PYTHON",
    "CANDIDATE_SCHEMA_VERSION",
    "CHECKPOINT_SCHEMA_VERSION",
    "DEFAULT_MAX_NGRAM",
    "DEFAULT_MIN_NGRAM",
    "DEFAULT_MIN_SUPPORT",
    "DEFAULT_WAL_RELPATH",
    "ENV_BIN_OVERRIDE",
    "ENV_DAG_S0_BIN_OVERRIDE",
    "benchmark_wal_miner",
    "crystallize_motifs_s0",
    "extract_graduation_candidates",
    "mine_wal_motifs",
    "miner_status",
    "resolve_smartscript_dag_s0_binary",
    "resolve_wal_motif_miner_binary",
]

ENV_BIN_OVERRIDE = "FRACTALPUS_WAL_MOTIF_MINER_BIN"
ENV_DAG_S0_BIN_OVERRIDE = "FRACTALPUS_SMARTSCRIPT_DAG_S0_BIN"
DEFAULT_WAL_RELPATH = Path(".ops") / "trajectory_wal.jsonl"
DEFAULT_MIN_NGRAM = 2
DEFAULT_MAX_NGRAM = 4
DEFAULT_MIN_SUPPORT = 2

BACKEND_BLOOD = "blood_s0"
BACKEND_PYTHON = "python_fallback"
CANDIDATE_SCHEMA_VERSION = "smartscript_graduation_candidate.v1"
CHECKPOINT_SCHEMA_VERSION = "wal_motif_miner_checkpoint.v1"

_ACTION_KEYS: tuple[str, ...] = ("tool", "action", "step", "name", "cmd", "command")
_SLUG_SAFE_RE = re.compile(r"[^a-z0-9_]+")
_NATIVE_CANDIDATE_RELPATHS: tuple[Path, ...] = (
    Path("native") / "wal_motif_miner" / "target" / "release" / "wal_motif_miner.exe",
    Path("native") / "wal_motif_miner" / "target" / "release" / "wal_motif_miner",
    Path("native") / "wal_motif_miner" / "target" / "debug" / "wal_motif_miner.exe",
    Path("native") / "wal_motif_miner" / "target" / "debug" / "wal_motif_miner",
    Path("native") / "wal_motif_miner" / "target" / "wal_motif_miner.exe",
    Path("native") / "wal_motif_miner" / "target" / "wal_motif_miner",
    Path("native") / "wal_motif_miner" / "build" / "wal_motif_miner.exe",
    Path("native") / "wal_motif_miner" / "build" / "wal_motif_miner",
    Path("native") / "wal_motif_miner" / "wal_motif_miner.exe",
    Path("native") / "wal_motif_miner" / "wal_motif_miner",
)
_DAG_S0_CANDIDATE_RELPATHS: tuple[Path, ...] = (
    Path("fractalpus-native") / "smartscript_dag_s0" / "target" / "release" / "smartscript_dag_s0.exe",
    Path("fractalpus-native") / "smartscript_dag_s0" / "target" / "release" / "smartscript_dag_s0",
    Path("fractalpus-native") / "smartscript_dag_s0" / "target" / "debug" / "smartscript_dag_s0.exe",
    Path("fractalpus-native") / "smartscript_dag_s0" / "target" / "debug" / "smartscript_dag_s0",
    Path("fractalpus-native") / "smartscript_dag_s0" / "target" / "smartscript_dag_s0.exe",
    Path("fractalpus-native") / "smartscript_dag_s0" / "target" / "smartscript_dag_s0",
    Path("fractalpus-native") / "smartscript_dag_s0" / "build" / "smartscript_dag_s0.exe",
    Path("fractalpus-native") / "smartscript_dag_s0" / "build" / "smartscript_dag_s0",
    Path("fractalpus-native") / "smartscript_dag_s0" / "smartscript_dag_s0.exe",
    Path("fractalpus-native") / "smartscript_dag_s0" / "smartscript_dag_s0",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_checkpoint_path(wal_path: Path) -> Path:
    return wal_path.with_name(f"{wal_path.name}.motif_checkpoint.json")


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def resolve_wal_motif_miner_binary(
    repo_root: Path | str | None = None,
) -> tuple[Path | None, str]:
    """Dynamically locate the compiled Blood ``wal_motif_miner`` binary.

    Resolution order:
    1. Environment variable ``FRACTALPUS_WAL_MOTIF_MINER_BIN``.
    2. Build output locations under ``<repo_root>/native/wal_motif_miner/``.
    3. ``PATH`` lookup for ``wal_motif_miner`` / ``wal_motif_miner.exe``.
    """
    env_override = os.environ.get(ENV_BIN_OVERRIDE, "").strip()
    if env_override:
        candidate = Path(env_override).expanduser()
        if candidate.is_file():
            return candidate.resolve(), "env_override"
        return None, f"env_override_missing:{candidate}"

    root = Path(repo_root).resolve() if repo_root is not None else _default_repo_root()
    for rel in _NATIVE_CANDIDATE_RELPATHS:
        candidate = root / rel
        if candidate.is_file():
            return candidate.resolve(), f"repo:{rel.as_posix()}"

    for exe_name in ("wal_motif_miner", "wal_motif_miner.exe"):
        found = shutil.which(exe_name)
        if found:
            return Path(found).resolve(), "path"

    return None, "not_built"


def _extract_action_token(record: Mapping[str, Any]) -> str | None:
    for key in _ACTION_KEYS:
        if key not in record:
            continue
        raw = record[key]
        if isinstance(raw, str):
            val = raw.strip()
            if val:
                return val
        elif isinstance(raw, (list, tuple)) and raw:
            parts = [str(item).strip() for item in raw if item is not None and str(item).strip()]
            if parts:
                return " ".join(parts)
        elif raw is not None and not isinstance(raw, (dict, bool)):
            val = str(raw).strip()
            if val:
                return val
    return None


def _safe_slug(text: str) -> str:
    slug = _SLUG_SAFE_RE.sub("_", text.lower()).strip("_")
    return slug or "motif"


def _normalize_motif(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    ngram_raw = raw.get("ngram")
    key_raw = raw.get("key")
    if isinstance(ngram_raw, (list, tuple)):
        ngram = [str(x).strip() for x in ngram_raw if str(x).strip()]
    elif isinstance(key_raw, str) and key_raw.strip():
        ngram = [part.strip() for part in key_raw.split("->") if part.strip()]
    else:
        return None
    if not ngram:
        return None
    key = str(key_raw).strip() if isinstance(key_raw, str) and key_raw.strip() else " -> ".join(ngram)
    count = int(raw.get("count", raw.get("support", 0)) or 0)
    length = int(raw.get("length", len(ngram)) or len(ngram))
    score_val = raw.get("score")
    score = float(score_val) if isinstance(score_val, (int, float)) else float(count * length)
    return {
        "ngram": ngram,
        "key": key,
        "count": count,
        "length": length,
        "score": round(score, 3),
    }


def _build_graduation_candidates(
    motifs: list[dict[str, Any]],
    *,
    min_support: int,
    backend: str,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for motif in motifs:
        count = int(motif.get("count", 0))
        if count < min_support:
            continue
        ngram = list(motif["ngram"])
        length = len(ngram)
        key = str(motif["key"])
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
        candidate_id = f"wmc_{digest}"
        steps_saved_per_run = max(1, length - 1)
        skill_id = f"wal_motif_{_safe_slug('_'.join(ngram[:3]))}_{digest[:6]}"
        candidates.append(
            {
                "schema_version": CANDIDATE_SCHEMA_VERSION,
                "candidate_id": candidate_id,
                "motif_key": key,
                "ngram": ngram,
                "support": count,
                "length": length,
                "score": motif["score"],
                "estimated_steps_saved_per_run": steps_saved_per_run,
                "estimated_total_steps_saved": steps_saved_per_run * count,
                "target": "smartscript_crystallizer",
                "depot_compatible": True,
                "source_backend": backend,
                "manifest_stub": {
                    "schema": "smartscripts.v2",
                    "schema_version": "smartscript.v2",
                    "workflow_id": skill_id,
                    "skill_id": skill_id,
                    "min_support": min_support,
                    "steps": [
                        {
                            "index": idx,
                            "action": token,
                            "id": f"step_{idx}",
                            "kind": "noop",
                            "depends_on": [f"step_{idx - 1}"] if idx > 0 else [],
                            "payload": token,
                        }
                        for idx, token in enumerate(ngram)
                    ],
                },
            }
        )
    return candidates


def _mine_python_incremental(
    wal_path: Path,
    *,
    start_offset: int,
    min_ngram: int,
    max_ngram: int,
    min_support: int,
    top: int,
) -> dict[str, Any]:
    if not wal_path.is_file():
        return {
            "next_offset": start_offset,
            "bytes_scanned": 0,
            "lines_scanned": 0,
            "motifs": [],
        }

    file_size = wal_path.stat().st_size
    if start_offset >= file_size:
        return {
            "next_offset": start_offset,
            "bytes_scanned": 0,
            "lines_scanned": 0,
            "motifs": [],
        }

    tokens: list[str] = []
    bytes_scanned = 0
    lines_scanned = 0
    cursor = start_offset

    with wal_path.open("rb") as fh:
        fh.seek(start_offset)
        while True:
            raw_line = fh.readline()
            if not raw_line:
                break
            if not raw_line.endswith(b"\n"):
                # Keep incomplete trailing line buffered until its newline is written.
                break
            line_len = len(raw_line)
            cursor += line_len
            bytes_scanned += line_len
            lines_scanned += 1
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if not isinstance(record, Mapping):
                continue
            token = _extract_action_token(record)
            if token:
                tokens.append(token)

    counts: Counter[tuple[str, ...]] = Counter()
    token_count = len(tokens)
    for n in range(min_ngram, max_ngram + 1):
        if n <= 0 or n > token_count:
            continue
        for idx in range(token_count - n + 1):
            counts[tuple(tokens[idx : idx + n])] += 1

    motifs: list[dict[str, Any]] = []
    for ngram, count in counts.items():
        if count < min_support:
            continue
        length = len(ngram)
        motifs.append(
            {
                "ngram": list(ngram),
                "key": " -> ".join(ngram),
                "count": count,
                "length": length,
                "score": round(float(count * length), 3),
            }
        )

    motifs.sort(key=lambda item: (-item["count"], -item["length"], item["key"]))
    if top > 0:
        motifs = motifs[:top]

    return {
        "next_offset": cursor,
        "bytes_scanned": bytes_scanned,
        "lines_scanned": lines_scanned,
        "motifs": motifs,
    }


def _invoke_native_miner(
    bin_path: Path,
    wal_path: Path,
    *,
    start_offset: int,
    min_ngram: int,
    max_ngram: int,
    min_support: int,
    top: int,
    timeout_s: float,
) -> tuple[dict[str, Any] | None, str | None]:
    argv = [
        str(bin_path),
        "--wal",
        str(wal_path),
        "--offset",
        str(start_offset),
        "--min-ngram",
        str(min_ngram),
        "--max-ngram",
        str(max_ngram),
        "--min-support",
        str(min_support),
    ]
    if top > 0:
        argv.extend(["--top", str(top)])

    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return None, f"timeout:{timeout_s}s"
    except OSError as exc:
        return None, f"exec_error:{exc}"

    if proc.returncode != 0:
        stderr_snippet = (proc.stderr or "").strip().splitlines()
        reason = stderr_snippet[0][:160] if stderr_snippet else f"exit_code:{proc.returncode}"
        return None, f"nonzero_exit:{proc.returncode}:{reason}"

    stdout_text = (proc.stdout or "").strip()
    if not stdout_text:
        return None, "empty_stdout"

    try:
        payload = json.loads(stdout_text)
    except json.JSONDecodeError as exc:
        return None, f"invalid_json:{exc}"

    if not isinstance(payload, dict):
        return None, "non_object_json"

    raw_motifs = payload.get("motifs")
    if not isinstance(raw_motifs, list):
        return None, "missing_motifs_list"

    motifs: list[dict[str, Any]] = []
    for item in raw_motifs:
        if isinstance(item, Mapping):
            norm = _normalize_motif(item)
            if norm is not None:
                motifs.append(norm)

    if top > 0:
        motifs = motifs[:top]

    raw_next_offset = payload.get("next_offset", start_offset)
    raw_bytes_scanned = payload.get("bytes_scanned", 0)
    raw_lines_scanned = payload.get("lines_scanned", 0)
    return (
        {
            "next_offset": max(start_offset, int(raw_next_offset)),
            "bytes_scanned": max(0, int(raw_bytes_scanned)),
            "lines_scanned": max(0, int(raw_lines_scanned)),
            "motifs": motifs,
            "native_graduation_candidates": payload.get("graduation_candidates"),
        },
        None,
    )


def mine_wal_motifs(
    wal_path: Path | str = DEFAULT_WAL_RELPATH,
    *,
    offset: int | None = None,
    checkpoint_path: Path | str | None = None,
    min_ngram: int = DEFAULT_MIN_NGRAM,
    max_ngram: int = DEFAULT_MAX_NGRAM,
    min_support: int = DEFAULT_MIN_SUPPORT,
    top: int = 0,
    force_python: bool = False,
    persist_checkpoint: bool = True,
    reset_offset: bool = False,
    repo_root: Path | str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Incrementally mine recurring tool/action n-gram motifs from a JSONL WAL."""
    t0 = time.perf_counter()
    wal = Path(wal_path)
    ckpt = Path(checkpoint_path) if checkpoint_path is not None else _default_checkpoint_path(wal)

    min_ng = max(1, int(min_ngram))
    max_ng = max(min_ng, int(max_ngram))
    min_sup = max(1, int(min_support))
    top_k = max(0, int(top))

    saved_ckpt = _read_json(ckpt) if ckpt.is_file() else None
    if reset_offset:
        start_offset = 0
    elif offset is not None:
        start_offset = max(0, int(offset))
    elif saved_ckpt is not None:
        start_offset = max(0, int(saved_ckpt.get("offset", 0) or 0))
    else:
        start_offset = 0

    file_size = wal.stat().st_size if wal.is_file() else 0
    truncated_reset = False
    if wal.is_file() and file_size < start_offset:
        start_offset = 0
        truncated_reset = True

    bin_path: Path | None = None
    bin_source = "forced_python" if force_python else "not_checked"
    backend = BACKEND_PYTHON
    fallback_reason: str | None = None
    result: dict[str, Any] | None = None

    if not force_python:
        bin_path, bin_source = resolve_wal_motif_miner_binary(repo_root=repo_root)
        if bin_path is not None:
            native_res, native_err = _invoke_native_miner(
                bin_path,
                wal,
                start_offset=start_offset,
                min_ngram=min_ng,
                max_ngram=max_ng,
                min_support=min_sup,
                top=top_k,
                timeout_s=timeout_s,
            )
            if native_res is not None:
                result = native_res
                backend = BACKEND_BLOOD
            else:
                fallback_reason = native_err
        else:
            fallback_reason = bin_source

    if result is None:
        result = _mine_python_incremental(
            wal,
            start_offset=start_offset,
            min_ngram=min_ng,
            max_ngram=max_ng,
            min_support=min_sup,
            top=top_k,
        )
        backend = BACKEND_PYTHON

    motifs: list[dict[str, Any]] = result["motifs"]
    graduation_candidates = _build_graduation_candidates(
        motifs,
        min_support=min_sup,
        backend=backend,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    next_offset = int(result["next_offset"])
    bytes_scanned = int(result["bytes_scanned"])
    lines_scanned = int(result["lines_scanned"])
    timestamp = _utc_now_iso()

    if persist_checkpoint:
        prev_lines = int(saved_ckpt.get("total_lines_scanned", 0) or 0) if (saved_ckpt and not reset_offset and not truncated_reset) else 0
        prev_bytes = int(saved_ckpt.get("total_bytes_scanned", 0) or 0) if (saved_ckpt and not reset_offset and not truncated_reset) else 0
        prev_runs = int(saved_ckpt.get("total_runs", 0) or 0) if (saved_ckpt and not reset_offset and not truncated_reset) else 0
        ckpt_payload = {
            "schema_version": CHECKPOINT_SCHEMA_VERSION,
            "wal_path": str(wal),
            "offset": next_offset,
            "file_size": file_size,
            "total_lines_scanned": prev_lines + lines_scanned,
            "total_bytes_scanned": prev_bytes + bytes_scanned,
            "total_runs": prev_runs + 1,
            "last_backend": backend,
            "last_elapsed_ms": elapsed_ms,
            "updated_at": timestamp,
        }
        _atomic_write_json(ckpt, ckpt_payload)

    return {
        "ok": True,
        "backend": backend,
        "binary_path": str(bin_path) if bin_path is not None else None,
        "binary_source": bin_source,
        "fallback_reason": fallback_reason,
        "wal_path": str(wal),
        "wal_exists": wal.is_file(),
        "checkpoint_path": str(ckpt),
        "start_offset": start_offset,
        "next_offset": next_offset,
        "bytes_scanned": bytes_scanned,
        "lines_scanned": lines_scanned,
        "elapsed_ms": elapsed_ms,
        "min_ngram": min_ng,
        "max_ngram": max_ng,
        "min_support": min_sup,
        "truncated_reset": truncated_reset,
        "motif_count": len(motifs),
        "motifs": motifs,
        "graduation_candidate_count": len(graduation_candidates),
        "graduation_candidates": graduation_candidates,
        "timestamp": timestamp,
    }


def extract_graduation_candidates(
    wal_path: Path | str = DEFAULT_WAL_RELPATH,
    *,
    offset: int | None = None,
    checkpoint_path: Path | str | None = None,
    min_ngram: int = DEFAULT_MIN_NGRAM,
    max_ngram: int = DEFAULT_MAX_NGRAM,
    min_support: int = DEFAULT_MIN_SUPPORT,
    top: int = 0,
    force_python: bool = False,
    persist_checkpoint: bool = True,
    reset_offset: bool = False,
    repo_root: Path | str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Mine the WAL and return a SmartScript graduation candidate bundle."""
    receipt = mine_wal_motifs(
        wal_path=wal_path,
        offset=offset,
        checkpoint_path=checkpoint_path,
        min_ngram=min_ngram,
        max_ngram=max_ngram,
        min_support=min_support,
        top=top,
        force_python=force_python,
        persist_checkpoint=persist_checkpoint,
        reset_offset=reset_offset,
        repo_root=repo_root,
        timeout_s=timeout_s,
    )
    return {
        "ok": receipt["ok"],
        "schema_version": CANDIDATE_SCHEMA_VERSION,
        "backend": receipt["backend"],
        "fallback_reason": receipt["fallback_reason"],
        "wal_path": receipt["wal_path"],
        "checkpoint_path": receipt["checkpoint_path"],
        "start_offset": receipt["start_offset"],
        "next_offset": receipt["next_offset"],
        "bytes_scanned": receipt["bytes_scanned"],
        "lines_scanned": receipt["lines_scanned"],
        "elapsed_ms": receipt["elapsed_ms"],
        "candidate_count": receipt["graduation_candidate_count"],
        "graduation_candidates": receipt["graduation_candidates"],
        "timestamp": receipt["timestamp"],
    }


def miner_status(
    wal_path: Path | str = DEFAULT_WAL_RELPATH,
    *,
    checkpoint_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Return status of the WAL, incremental checkpoint, and native Blood binary."""
    wal = Path(wal_path)
    ckpt = Path(checkpoint_path) if checkpoint_path is not None else _default_checkpoint_path(wal)
    bin_path, bin_source = resolve_wal_motif_miner_binary(repo_root=repo_root)
    saved = _read_json(ckpt)
    file_size = wal.stat().st_size if wal.is_file() else 0
    saved_offset = int(saved.get("offset", 0) or 0) if saved else 0
    pending_bytes = max(0, file_size - saved_offset) if wal.is_file() else 0
    return {
        "ok": True,
        "backend": BACKEND_BLOOD if bin_path is not None else BACKEND_PYTHON,
        "native_binary_available": bin_path is not None,
        "binary_path": str(bin_path) if bin_path is not None else None,
        "binary_source": bin_source,
        "wal_path": str(wal),
        "wal_exists": wal.is_file(),
        "wal_size_bytes": file_size,
        "checkpoint_path": str(ckpt),
        "checkpoint_exists": ckpt.is_file(),
        "checkpoint_offset": saved_offset,
        "pending_bytes": pending_bytes,
        "checkpoint": saved,
    }


def benchmark_wal_miner(
    wal_path: Path | str = DEFAULT_WAL_RELPATH,
    *,
    iterations: int = 5,
    min_ngram: int = DEFAULT_MIN_NGRAM,
    max_ngram: int = DEFAULT_MAX_NGRAM,
    min_support: int = DEFAULT_MIN_SUPPORT,
    top: int = 0,
    force_python: bool = False,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Benchmark full-scan latency of the WAL motif miner without mutating checkpoints."""
    runs = max(1, int(iterations))
    timings_ms: list[float] = []
    last_receipt: dict[str, Any] = {}
    for _ in range(runs):
        last_receipt = mine_wal_motifs(
            wal_path=wal_path,
            offset=0,
            min_ngram=min_ngram,
            max_ngram=max_ngram,
            min_support=min_support,
            top=top,
            force_python=force_python,
            persist_checkpoint=False,
            repo_root=repo_root,
        )
        timings_ms.append(float(last_receipt["elapsed_ms"]))
    sorted_t = sorted(timings_ms)
    mid = len(sorted_t) // 2
    median_ms = sorted_t[mid] if len(sorted_t) % 2 == 1 else (sorted_t[mid - 1] + sorted_t[mid]) / 2.0
    return {
        "ok": True,
        "backend": last_receipt.get("backend", BACKEND_PYTHON),
        "binary_path": last_receipt.get("binary_path"),
        "wal_path": str(wal_path),
        "iterations": runs,
        "lines_scanned": last_receipt.get("lines_scanned", 0),
        "bytes_scanned": last_receipt.get("bytes_scanned", 0),
        "motif_count": last_receipt.get("motif_count", 0),
        "min_ms": round(min(timings_ms), 3),
        "median_ms": round(median_ms, 3),
        "max_ms": round(max(timings_ms), 3),
        "sub_10ms": median_ms < 10.0,
    }


def resolve_smartscript_dag_s0_binary(
    repo_root: Path | str | None = None,
) -> tuple[Path | None, str]:
    """Dynamically locate the compiled Blood ``smartscript_dag_s0`` binary.

    Resolution order:
    1. Environment variable ``FRACTALPUS_SMARTSCRIPT_DAG_S0_BIN``.
    2. Build output locations under ``<repo_root>/fractalpus-native/smartscript_dag_s0/``.
    3. ``PATH`` lookup for ``smartscript_dag_s0`` / ``smartscript_dag_s0.exe``.
    """
    env_override = os.environ.get(ENV_DAG_S0_BIN_OVERRIDE, "").strip()
    if env_override:
        candidate = Path(env_override).expanduser()
        if candidate.is_file():
            return candidate.resolve(), "env_override"
        return None, f"env_override_missing:{candidate}"

    root = Path(repo_root).resolve() if repo_root is not None else _default_repo_root()
    for rel in _DAG_S0_CANDIDATE_RELPATHS:
        candidate = root / rel
        if candidate.is_file():
            return candidate.resolve(), f"repo:{rel.as_posix()}"

    for exe_name in ("smartscript_dag_s0", "smartscript_dag_s0.exe"):
        found = shutil.which(exe_name)
        if found:
            return Path(found).resolve(), "path"

    return None, "not_built"


def _normalize_s0_motif(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    ngram_raw = raw.get("ngram")
    key_raw = raw.get("key")
    if isinstance(ngram_raw, (list, tuple)):
        ngram = [str(x).strip() for x in ngram_raw if str(x).strip()]
    elif isinstance(key_raw, str) and key_raw.strip():
        ngram = [part.strip() for part in key_raw.split("->") if part.strip()]
    else:
        return None
    if not ngram:
        return None
    key = (
        str(key_raw).strip()
        if isinstance(key_raw, str) and key_raw.strip()
        else " -> ".join(ngram)
    )
    count = int(raw.get("count", raw.get("support", 0)) or 0)
    length = int(raw.get("length", len(ngram)) or len(ngram))
    raw_score_x1000 = raw.get("score_x1000")
    if isinstance(raw_score_x1000, (int, float)):
        score_x1000 = int(raw_score_x1000)
        score = round(score_x1000 / 1000.0, 3)
    else:
        raw_score = raw.get("score")
        score = (
            round(float(raw_score), 3)
            if isinstance(raw_score, (int, float))
            else round(float(count * length), 3)
        )
        score_x1000 = round(score * 1000)
    steps_saved_per_run = int(raw.get("steps_saved_per_run", max(1, length - 1)) or max(1, length - 1))
    total_steps_saved = int(
        raw.get("total_steps_saved", steps_saved_per_run * count) or (steps_saved_per_run * count)
    )
    return {
        "ngram": ngram,
        "key": key,
        "count": count,
        "length": length,
        "score": score,
        "score_x1000": score_x1000,
        "steps_saved_per_run": steps_saved_per_run,
        "total_steps_saved": total_steps_saved,
    }


def _crystallize_motifs_python(
    tokens: list[str],
    *,
    min_ngram: int,
    max_ngram: int,
    min_support: int,
    top: int,
) -> list[dict[str, Any]]:
    counts: Counter[tuple[str, ...]] = Counter()
    token_count = len(tokens)
    for n in range(min_ngram, max_ngram + 1):
        if n <= 0 or n > token_count:
            continue
        for idx in range(token_count - n + 1):
            counts[tuple(tokens[idx : idx + n])] += 1

    motifs: list[dict[str, Any]] = []
    for ngram, count in counts.items():
        if count < min_support:
            continue
        length = len(ngram)
        score = round(float(count * length), 3)
        steps_saved_per_run = max(1, length - 1)
        motifs.append(
            {
                "ngram": list(ngram),
                "key": " -> ".join(ngram),
                "count": count,
                "length": length,
                "score": score,
                "score_x1000": round(score * 1000),
                "steps_saved_per_run": steps_saved_per_run,
                "total_steps_saved": steps_saved_per_run * count,
            }
        )

    motifs.sort(key=lambda item: (-item["count"], -item["length"], item["key"]))
    if top > 0:
        motifs = motifs[:top]
    return motifs


def _invoke_native_crystallizer(
    bin_path: Path,
    *,
    tokens: list[str],
    min_ngram: int,
    max_ngram: int,
    min_support: int,
    top: int,
    timeout_s: float,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    payload_in = json.dumps(
        {
            "tokens": tokens,
            "min_ngram": min_ngram,
            "max_ngram": max_ngram,
            "min_support": min_support,
            "top": top,
        },
        separators=(",", ":"),
        ensure_ascii=True,
    )
    try:
        proc = subprocess.run(
            [str(bin_path), "crystallize"],
            input=payload_in,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return None, f"timeout:{timeout_s}s"
    except OSError as exc:
        return None, f"exec_error:{exc}"

    if proc.returncode != 0:
        stderr_snippet = (proc.stderr or "").strip().splitlines()
        reason = stderr_snippet[0][:160] if stderr_snippet else f"exit_code:{proc.returncode}"
        return None, f"nonzero_exit:{proc.returncode}:{reason}"

    stdout_text = (proc.stdout or "").strip()
    if not stdout_text:
        return None, "empty_stdout"

    try:
        payload = json.loads(stdout_text)
    except json.JSONDecodeError as exc:
        return None, f"invalid_json:{exc}"

    if not isinstance(payload, dict):
        return None, "non_object_json"
    if payload.get("ok") is False:
        err = payload.get("error") or payload.get("reason") or "native_error"
        return None, f"native_error:{err}"

    raw_motifs = payload.get("motifs")
    if not isinstance(raw_motifs, list):
        return None, "missing_motifs_list"

    motifs: list[dict[str, Any]] = []
    for item in raw_motifs:
        if isinstance(item, Mapping):
            norm = _normalize_s0_motif(item)
            if norm is not None:
                motifs.append(norm)

    motifs.sort(key=lambda item: (-item["count"], -item["length"], item["key"]))
    if top > 0:
        motifs = motifs[:top]
    return motifs, None


def crystallize_motifs_s0(
    tokens: Sequence[str],
    *,
    min_ngram: int = DEFAULT_MIN_NGRAM,
    max_ngram: int = DEFAULT_MAX_NGRAM,
    min_support: int = DEFAULT_MIN_SUPPORT,
    top: int = 0,
    force_python: bool = False,
    repo_root: Path | str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Crystallize recurring action n-gram motifs via Blood S0 with Python fallback."""
    t0 = time.perf_counter()
    clean_tokens = [str(t).strip() for t in tokens if t is not None and str(t).strip()]
    min_ng = max(1, int(min_ngram))
    max_ng = max(min_ng, int(max_ngram))
    min_sup = max(1, int(min_support))
    top_k = max(0, int(top))

    bin_path: Path | None = None
    bin_source = "forced_python" if force_python else "not_checked"
    backend = BACKEND_PYTHON
    fallback_reason: str | None = None
    motifs: list[dict[str, Any]] | None = None

    if not force_python:
        bin_path, bin_source = resolve_smartscript_dag_s0_binary(repo_root=repo_root)
        if bin_path is not None:
            native_motifs, native_err = _invoke_native_crystallizer(
                bin_path,
                tokens=clean_tokens,
                min_ngram=min_ng,
                max_ngram=max_ng,
                min_support=min_sup,
                top=top_k,
                timeout_s=timeout_s,
            )
            if native_motifs is not None:
                motifs = native_motifs
                backend = BACKEND_BLOOD
            else:
                fallback_reason = native_err
        else:
            fallback_reason = bin_source

    if motifs is None:
        motifs = _crystallize_motifs_python(
            clean_tokens,
            min_ngram=min_ng,
            max_ngram=max_ng,
            min_support=min_sup,
            top=top_k,
        )
        backend = BACKEND_PYTHON

    graduation_candidates = _build_graduation_candidates(
        motifs,
        min_support=min_sup,
        backend=backend,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return {
        "ok": True,
        "backend": backend,
        "binary_path": str(bin_path) if bin_path is not None else None,
        "binary_source": bin_source,
        "fallback_reason": fallback_reason,
        "token_count": len(clean_tokens),
        "min_ngram": min_ng,
        "max_ngram": max_ng,
        "min_support": min_sup,
        "motif_count": len(motifs),
        "motifs": motifs,
        "graduation_candidate_count": len(graduation_candidates),
        "graduation_candidates": graduation_candidates,
        "elapsed_ms": elapsed_ms,
        "timestamp": _utc_now_iso(),
    }
