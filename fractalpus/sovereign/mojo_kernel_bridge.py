# wiring-exempt: reason=MG12 disjoint lane owns mojo_kernel_bridge.py; sovereign/__init__.py and yin_yang_portal.py wiring queued in post-merge integration wave expiry=2027-03-31
"""Python ``ctypes`` bridge for ``SovereignKernelABI v1`` (MG12 / #2697).

Pure Python 3.10+ stdlib module implementing an honest 3-tier execution ladder:
  1. ``"mojo_cabi"``    — compiled Mojo shared library (``libfp_mojo_kernel``)
                          loaded via ``ctypes.CDLL`` (or injected ``cdll``) and
                          verified for ABI version 1 and capability bits.
                          This is the ONLY engine with ``hardware_accelerated=True``.
  2. ``"blood_native"`` — optional caller-supplied ``blood_runner`` callable.
                          Always reports ``hardware_accelerated=False`` and keeps
                          the ``fallback_reason`` explaining why ``mojo_cabi`` was
                          unavailable.
  3. ``"python_ref"``   — pure Python reference implementation matching the frozen
                          ``SovereignKernelABI v1`` mathematical contract.
                          Always reports ``hardware_accelerated=False``.

Exorcise Triage Status (#8498):
  - ``status``: ``retained_reference_bridge``
  - ``owner_issue``: ``#8498``
  - ``reason``: Active tests (``test_mg12_mojo_sovereign_kernel_abi.py``,
    ``test_mojo_honest_fallback_receipts.py``) verify the 3-tier ``mojo_cabi`` /
    ``blood_native`` / ``python_ref`` ABI contract; ``hardware_accelerated`` stays
    ``False`` without a verified native cdll.
  - ``review_expiry``: ``2027-06-30``
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
import platform as _platform
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

SOVEREIGN_KERNEL_ABI_VERSION: int = 1

EXORCISE_TRIAGE_STATUS: dict[str, str] = {
    "status": "retained_reference_bridge",
    "owner_issue": "#8498",
    "reason": (
        "Active tests (test_mg12_mojo_sovereign_kernel_abi.py, "
        "test_mojo_honest_fallback_receipts.py) verify the 3-tier mojo_cabi / "
        "blood_native / python_ref ABI contract; hardware_accelerated stays False "
        "without a verified native cdll"
    ),
    "review_expiry": "2027-06-30",
}

EngineKind = Literal["mojo_cabi", "blood_native", "python_ref"]

FP_MOJO_OK: int = 0
FP_MOJO_ERR_NULL_OUT: int = -1
FP_MOJO_ERR_NULL_DATA: int = -2
FP_MOJO_ERR_INVALID_DIM: int = -3
FP_MOJO_ERR_INVALID_ARG: int = -4
FP_MOJO_ERR_BUFFER_TOO_SMALL: int = -5

CAP_SIMD_SCAN_SECRETS: int = 0x01
CAP_SIMD_TOKEN_ESTIMATE: int = 0x02
CAP_SIMD_JARGON_DENSITY: int = 0x04
CAP_BATCH_COSINE_F32: int = 0x08
CAP_PPR_STEP_F64: int = 0x10
CAP_FRAME_PREHASH: int = 0x20
CAP_BATCH_BRIER_EVALUE_F64: int = 0x40
CAP_ALL_V1: int = 0x7F

FNV1A_64_OFFSET: int = 0xCBF29CE484222325
FNV1A_64_PRIME: int = 0x100000001B3
_UINT64_MASK: int = 0xFFFFFFFFFFFFFFFF

REQUIRED_CABI_SYMBOLS: tuple[str, ...] = (
    "fp_mojo_abi_version",
    "fp_mojo_capabilities_mask",
    "fp_mojo_simd_scan_secrets",
    "fp_mojo_simd_token_estimate",
    "fp_mojo_simd_jargon_density",
    "fp_mojo_batch_cosine_f32",
    "fp_mojo_ppr_step_f64",
    "fp_mojo_frame_prehash",
    "fp_mojo_batch_brier_evalue_f64",
)

_SECRET_PREFIXES: tuple[bytes, ...] = (
    b"AKIA",
    b"ghp_",
    b"sk-",
    b"AIza",
    b"-----BEGIN",
    b"xoxb-",
    b"eyJ",
)
_WHITESPACE_BYTES: frozenset[int] = frozenset({ord(" "), ord("\n"), ord("\t")})
_JARGON_BYTES: frozenset[int] = frozenset({ord("_"), ord(":"), ord("/"), ord("["), ord("{")})
_LIB_EXTENSIONS: tuple[str, ...] = (".so", ".dylib", ".dll")
_PROB_EPS: float = 1e-6
DEFAULT_PROVENANCE_LOG_RELPATH: Path = Path(".ops") / "sovereign" / "kernel_provenance.jsonl"


class SovereignKernelError(RuntimeError):
    """Structured error carrying a ``SovereignKernelABI v1`` error code."""

    def __init__(self, code: int, operation: str, message: str = "") -> None:
        self.code: int = int(code)
        self.operation: str = operation
        detail = message or f"error code {self.code}"
        super().__init__(f"[{operation}] SovereignKernelError({self.code}): {detail}")


@dataclass(frozen=True)
class KernelExecutionReceipt:
    """Honest execution provenance receipt for a single kernel invocation."""

    abi_version: int
    operation: str
    engine: EngineKind
    hardware_accelerated: bool
    library_path: str | None
    fallback_reason: str | None
    elapsed_ms: float
    input_count: int
    native_cdll_verified: bool = False

    def __post_init__(self) -> None:
        if self.hardware_accelerated and not (
            self.engine == "mojo_cabi" and self.native_cdll_verified
        ):
            raise ValueError(
                "hardware_accelerated=True requires engine=='mojo_cabi' and native_cdll_verified=True"
            )

    @property
    def tier(self) -> EngineKind:
        """Canonical 3-tier provenance label (``mojo_cabi`` | ``blood_native`` | ``python_ref``)."""
        return self.engine

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-safe provenance record."""
        return {
            "kind": "kernel_receipt",
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "abi_version": self.abi_version,
            "operation": self.operation,
            "tier": self.engine,
            "engine": self.engine,
            "hardware_accelerated": self.hardware_accelerated,
            "native_cdll_verified": self.native_cdll_verified,
            "library_path": self.library_path,
            "fallback_reason": self.fallback_reason,
            "elapsed_ms": self.elapsed_ms,
            "input_count": self.input_count,
        }


@dataclass(frozen=True)
class MojoEnvironmentProbe:
    """Snapshot of Mojo / Pixi tooling and shared-library readiness."""

    os_name: str
    platform: str
    mojo_on_path: bool
    pixi_on_path: bool
    candidate_library_paths: tuple[str, ...]
    loaded_library_path: str | None
    loaded_abi_version: int | None
    capabilities_mask: int
    active_engine: EngineKind
    fallback_reason: str | None
    native_cdll_verified: bool = False
    hardware_accelerated: bool = False

    def __post_init__(self) -> None:
        if self.hardware_accelerated and not (
            self.active_engine == "mojo_cabi" and self.native_cdll_verified
        ):
            raise ValueError(
                "hardware_accelerated=True requires active_engine=='mojo_cabi' and native_cdll_verified=True"
            )

    @property
    def tier(self) -> EngineKind:
        """Canonical 3-tier provenance label (``mojo_cabi`` | ``blood_native`` | ``python_ref``)."""
        return self.active_engine

    def to_dict(self) -> dict[str, Any]:
        """Serialize probe snapshot to a JSON-safe provenance record."""
        return {
            "kind": "environment_probe",
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "os_name": self.os_name,
            "platform": self.platform,
            "mojo_on_path": self.mojo_on_path,
            "pixi_on_path": self.pixi_on_path,
            "candidate_library_paths": list(self.candidate_library_paths),
            "loaded_library_path": self.loaded_library_path,
            "loaded_abi_version": self.loaded_abi_version,
            "capabilities_mask": self.capabilities_mask,
            "tier": self.active_engine,
            "active_engine": self.active_engine,
            "native_cdll_verified": self.native_cdll_verified,
            "hardware_accelerated": self.hardware_accelerated,
            "fallback_reason": self.fallback_reason,
        }


def resolve_provenance_log_path(
    repo_root: str | Path | None = None,
    *,
    telemetry_path: str | Path | None = None,
) -> Path:
    """Resolve the JSONL provenance telemetry path under ``.ops/sovereign/``."""
    if telemetry_path is not None:
        return Path(telemetry_path)
    base = Path(repo_root) if repo_root is not None else _repo_root()
    return base / DEFAULT_PROVENANCE_LOG_RELPATH


def append_provenance_event(
    event: KernelExecutionReceipt | MojoEnvironmentProbe,
    *,
    repo_root: str | Path | None = None,
    telemetry_path: str | Path | None = None,
) -> Path | None:
    """Append an honest provenance event JSONL line; returns path written or None on OS error."""
    target = resolve_provenance_log_path(repo_root, telemetry_path=telemetry_path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event.to_dict(), sort_keys=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        return target
    except OSError:
        return None


@dataclass(frozen=True)
class BatchCosineResult:
    scores: tuple[float, ...]
    receipt: KernelExecutionReceipt


@dataclass(frozen=True)
class PPRStepResult:
    rank_out: tuple[float, ...]
    l1_delta: float
    receipt: KernelExecutionReceipt


@dataclass(frozen=True)
class FramePrehashResult:
    fnv1a64: int
    sha256_bytes: bytes
    sha256_hex: str
    receipt: KernelExecutionReceipt


@dataclass(frozen=True)
class BatchBrierEValueResult:
    brier_scores: tuple[float, ...]
    evalues: tuple[float, ...]
    mean_brier: float
    log_evalue_sum: float
    receipt: KernelExecutionReceipt


@dataclass(frozen=True)
class ScanSecretsResult:
    hits: int
    receipt: KernelExecutionReceipt


@dataclass(frozen=True)
class TokenEstimateResult:
    tokens: int
    receipt: KernelExecutionReceipt


@dataclass(frozen=True)
class JargonDensityResult:
    density_bps: int
    receipt: KernelExecutionReceipt


def _is_existing_file(path_str: str | None) -> bool:
    if not path_str or path_str == "<injected>":
        return False
    try:
        return Path(path_str).is_file()
    except OSError:
        return False


def _now_ms(start_ns: int) -> float:
    return (time.perf_counter_ns() - start_ns) / 1_000_000.0


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_candidate_paths(explicit_path: str | Path | None) -> tuple[str, ...]:
    candidates: list[str] = []
    if explicit_path is not None:
        raw = str(explicit_path).strip()
        if raw:
            candidates.append(raw)
    env_path = os.environ.get("FRACTALPUS_MOJO_LIB", "").strip()
    if env_path:
        candidates.append(env_path)
    mojo_dir = _repo_root() / "fractalpus-mojo"
    for base in (mojo_dir, mojo_dir / "build"):
        for ext in _LIB_EXTENSIONS:
            candidates.append(str(base / f"libfp_mojo_kernel{ext}"))
    deduped: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return tuple(deduped)


def _set_cabi_signature(fn: Any, argtypes: list[Any], restype: Any) -> None:
    """Attach ctypes argtypes/restype when the symbol object supports them."""
    try:
        fn.argtypes = argtypes
        fn.restype = restype
    except (AttributeError, TypeError):
        pass


def _configure_cabi_signatures(cdll: Any) -> dict[str, Any]:
    """Verify all 9 required C-ABI symbols exist, are callable, and set signatures."""
    symbols: dict[str, Any] = {}
    missing: list[str] = []
    for name in REQUIRED_CABI_SYMBOLS:
        sym = getattr(cdll, name, None)
        if sym is None or not callable(sym):
            missing.append(name)
        else:
            symbols[name] = sym
    if missing:
        raise ValueError(f"missing or non-callable C-ABI symbols: {', '.join(missing)}")

    u8_p = ctypes.POINTER(ctypes.c_uint8)
    u64_p = ctypes.POINTER(ctypes.c_uint64)
    i64_p = ctypes.POINTER(ctypes.c_int64)
    f32_p = ctypes.POINTER(ctypes.c_float)
    f64_p = ctypes.POINTER(ctypes.c_double)
    u64 = ctypes.c_uint64
    f64 = ctypes.c_double
    u32 = ctypes.c_uint32
    i32 = ctypes.c_int32

    _set_cabi_signature(symbols["fp_mojo_abi_version"], [], u32)
    _set_cabi_signature(symbols["fp_mojo_capabilities_mask"], [], u32)
    _set_cabi_signature(
        symbols["fp_mojo_simd_scan_secrets"],
        [u8_p, u64, u64_p, u64, i64_p, u64],
        i32,
    )
    _set_cabi_signature(
        symbols["fp_mojo_simd_token_estimate"],
        [u8_p, u64, u64_p, u64, i64_p, u64],
        i32,
    )
    _set_cabi_signature(
        symbols["fp_mojo_simd_jargon_density"],
        [u8_p, u64, u64_p, u64, i64_p, u64],
        i32,
    )
    _set_cabi_signature(
        symbols["fp_mojo_batch_cosine_f32"],
        [f32_p, u64, f32_p, u64, f32_p, u64, i64_p, u64],
        i32,
    )
    _set_cabi_signature(
        symbols["fp_mojo_ppr_step_f64"],
        [
            u64,
            u64_p,
            u64,
            u64_p,
            u64,
            f64_p,
            u64,
            f64_p,
            u64,
            f64_p,
            u64,
            f64,
            f64_p,
            u64,
            f64_p,
            u64,
            i64_p,
            u64,
        ],
        i32,
    )
    _set_cabi_signature(
        symbols["fp_mojo_frame_prehash"],
        [u8_p, u64, u64_p, u64, u8_p, u64, i64_p, u64],
        i32,
    )
    _set_cabi_signature(
        symbols["fp_mojo_batch_brier_evalue_f64"],
        [
            f64_p,
            u64,
            f64_p,
            u64,
            f64_p,
            u64,
            f64_p,
            u64,
            f64_p,
            u64,
            f64_p,
            u64,
            f64_p,
            u64,
            i64_p,
            u64,
        ],
        i32,
    )
    return symbols


def _as_bytes(data: bytes | bytearray | memoryview, operation: str) -> bytes:
    if isinstance(data, bytes):
        return data
    if isinstance(data, (bytearray, memoryview)):
        return bytes(data)
    raise SovereignKernelError(
        FP_MOJO_ERR_INVALID_ARG,
        operation,
        f"expected bytes, bytearray, or memoryview, got {type(data).__name__}",
    )


def _as_float(value: Any, operation: str, field: str) -> float:
    if isinstance(value, bool):
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_ARG,
            operation,
            f"{field} must be a real number, not bool",
        )
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_ARG,
            operation,
            f"{field} contains non-numeric value: {exc}",
        ) from exc


def _as_non_neg_int(value: Any, operation: str, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_ARG,
            operation,
            f"{field} must be an integer, got {type(value).__name__}",
        )
    if value < 0:
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_ARG,
            operation,
            f"{field} must be non-negative, got {value}",
        )
    return value


def _require_finite(value: float, operation: str, field: str) -> float:
    if not math.isfinite(value):
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_ARG,
            operation,
            f"{field} contains non-finite value: {value}",
        )
    return value


def _to_finite_f32(value: float, operation: str, field: str) -> float:
    _require_finite(value, operation, field)
    f32 = float(ctypes.c_float(value).value)
    return _require_finite(f32, operation, field)


def _clamp_prob(p: float) -> float:
    if p < _PROB_EPS:
        return _PROB_EPS
    upper = 1.0 - _PROB_EPS
    if p > upper:
        return upper
    return p


def _normalize_cosine_inputs(
    query: Sequence[float],
    corpus: Sequence[Sequence[float]] | Sequence[float],
) -> tuple[tuple[float, ...], tuple[tuple[float, ...], ...], int, int]:
    operation = "batch_cosine"
    if isinstance(query, (str, bytes, bytearray)):
        raise SovereignKernelError(FP_MOJO_ERR_INVALID_ARG, operation, "query must be numeric sequence")
    if isinstance(corpus, (str, bytes, bytearray)):
        raise SovereignKernelError(FP_MOJO_ERR_INVALID_ARG, operation, "corpus must be numeric sequence")

    q = tuple(_as_float(v, operation, "query") for v in query)
    dim = len(q)

    corpus_items = list(corpus)
    if not corpus_items:
        return q, (), dim, 0

    first = corpus_items[0]
    if isinstance(first, (str, bytes, bytearray)):
        raise SovereignKernelError(FP_MOJO_ERR_INVALID_ARG, operation, "corpus rows must be numeric")

    if isinstance(first, Sequence):
        if dim == 0:
            raise SovereignKernelError(
                FP_MOJO_ERR_INVALID_DIM,
                operation,
                "dim must be > 0 when num_vecs > 0",
            )
        rows: list[tuple[float, ...]] = []
        for idx, row in enumerate(corpus_items):
            if isinstance(row, (str, bytes, bytearray)) or not isinstance(row, Sequence):
                raise SovereignKernelError(
                    FP_MOJO_ERR_INVALID_ARG,
                    operation,
                    f"corpus row {idx} must be a sequence of floats",
                )
            r = tuple(_as_float(v, operation, f"corpus[{idx}]") for v in row)
            if len(r) != dim:
                raise SovereignKernelError(
                    FP_MOJO_ERR_INVALID_DIM,
                    operation,
                    f"corpus row {idx} length {len(r)} != query dim {dim}",
                )
            rows.append(r)
        return q, tuple(rows), dim, len(rows)

    # Flat row-major sequence of floats.
    if dim == 0:
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_DIM,
            operation,
            "dim must be > 0 for non-empty flat corpus",
        )
    flat = tuple(_as_float(v, operation, "corpus") for v in corpus_items)
    if len(flat) % dim != 0:
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_DIM,
            operation,
            f"flat corpus length {len(flat)} is not divisible by query dim {dim}",
        )
    num_vecs = len(flat) // dim
    rows_flat = tuple(flat[i * dim : (i + 1) * dim] for i in range(num_vecs))
    return q, rows_flat, dim, num_vecs


def _normalize_ppr_inputs(
    num_nodes: int,
    row_ptr: Sequence[int],
    col_idx: Sequence[int],
    weights: Sequence[float],
    rank_in: Sequence[float],
    teleport: Sequence[float],
    alpha: float,
) -> tuple[
    int,
    tuple[int, ...],
    tuple[int, ...],
    tuple[float, ...],
    tuple[float, ...],
    tuple[float, ...],
    float,
]:
    operation = "ppr_step"
    if isinstance(num_nodes, bool) or not isinstance(num_nodes, int) or num_nodes < 0:
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_DIM,
            operation,
            f"num_nodes must be a non-negative integer, got {num_nodes!r}",
        )
    rp = tuple(_as_non_neg_int(v, operation, "row_ptr") for v in row_ptr)
    ci = tuple(_as_non_neg_int(v, operation, "col_idx") for v in col_idx)
    wt = tuple(_as_float(v, operation, "weights") for v in weights)
    ri = tuple(_as_float(v, operation, "rank_in") for v in rank_in)
    tp = tuple(_as_float(v, operation, "teleport") for v in teleport)
    a = _as_float(alpha, operation, "alpha")

    if len(rp) != num_nodes + 1:
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_ARG,
            operation,
            f"row_ptr length {len(rp)} != num_nodes + 1 ({num_nodes + 1})",
        )
    if len(ci) != len(wt):
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_ARG,
            operation,
            f"col_idx length {len(ci)} != weights length {len(wt)}",
        )
    if len(ri) != num_nodes:
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_ARG,
            operation,
            f"rank_in length {len(ri)} != num_nodes ({num_nodes})",
        )
    if len(tp) != num_nodes:
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_ARG,
            operation,
            f"teleport length {len(tp)} != num_nodes ({num_nodes})",
        )
    return num_nodes, rp, ci, wt, ri, tp, a


def _validate_ppr_values(
    num_nodes: int,
    row_ptr: tuple[int, ...],
    col_idx: tuple[int, ...],
    weights: tuple[float, ...],
    rank_in: tuple[float, ...],
    teleport: tuple[float, ...],
    alpha: float,
) -> None:
    operation = "ppr_step"
    _require_finite(alpha, operation, "alpha")
    if alpha < 0.0 or alpha > 1.0:
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_ARG,
            operation,
            f"alpha must be in [0.0, 1.0], got {alpha}",
        )
    if row_ptr[0] != 0:
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_ARG,
            operation,
            f"row_ptr[0] must be 0, got {row_ptr[0]}",
        )
    if row_ptr[num_nodes] > len(col_idx):
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_ARG,
            operation,
            f"row_ptr[{num_nodes}] ({row_ptr[num_nodes]}) > len(col_idx) ({len(col_idx)})",
        )
    for u in range(num_nodes):
        if row_ptr[u + 1] < row_ptr[u]:
            raise SovereignKernelError(
                FP_MOJO_ERR_INVALID_ARG,
                operation,
                f"row_ptr is non-monotonic at node {u}: {row_ptr[u]} > {row_ptr[u + 1]}",
            )
    for e in range(row_ptr[num_nodes]):
        if col_idx[e] < 0 or col_idx[e] >= num_nodes:
            raise SovereignKernelError(
                FP_MOJO_ERR_INVALID_ARG,
                operation,
                f"col_idx[{e}] ({col_idx[e]}) out of range [0, {num_nodes})",
            )
    for w in weights:
        _require_finite(w, operation, "weights")
    for r in rank_in:
        _require_finite(r, operation, "rank_in")
    for t in teleport:
        _require_finite(t, operation, "teleport")


def _normalize_brier_inputs(
    probs: Sequence[float],
    outcomes: Sequence[float],
    baseline_probs: Sequence[float] | None,
) -> tuple[tuple[float, ...], tuple[float, ...], tuple[float, ...] | None, int]:
    operation = "batch_brier_evalue"
    p = tuple(_as_float(v, operation, "probs") for v in probs)
    y = tuple(_as_float(v, operation, "outcomes") for v in outcomes)
    n = len(p)
    if len(y) != n:
        raise SovereignKernelError(
            FP_MOJO_ERR_INVALID_ARG,
            operation,
            f"outcomes length {len(y)} != probs length {n}",
        )
    q: tuple[float, ...] | None = None
    if baseline_probs is not None:
        q = tuple(_as_float(v, operation, "baseline_probs") for v in baseline_probs)
        if len(q) != n:
            raise SovereignKernelError(
                FP_MOJO_ERR_INVALID_ARG,
                operation,
                f"baseline_probs length {len(q)} != probs length {n}",
            )
    return p, y, q, n


def _validate_brier_values(
    probs: tuple[float, ...],
    outcomes: tuple[float, ...],
    baseline_probs: tuple[float, ...] | None,
) -> None:
    operation = "batch_brier_evalue"
    for v in probs:
        _require_finite(v, operation, "probs")
    for v in outcomes:
        _require_finite(v, operation, "outcomes")
    if baseline_probs is not None:
        for v in baseline_probs:
            _require_finite(v, operation, "baseline_probs")


def _py_scan_secrets(raw: bytes) -> int:
    hits = 0
    n = len(raw)
    for pos in range(n):
        for prefix in _SECRET_PREFIXES:
            if raw.startswith(prefix, pos):
                hits += 1
                break
    return hits


def _py_token_estimate(raw: bytes) -> int:
    n = len(raw)
    if n == 0:
        return 0
    whitespace_count = sum(1 for b in raw if b in _WHITESPACE_BYTES)
    byte_est = (n + 3) // 4
    word_est = whitespace_count + 1
    return max(byte_est, word_est)


def _py_jargon_density(raw: bytes) -> int:
    n = len(raw)
    if n == 0:
        return 0
    symbol_hits = sum(1 for b in raw if b in _JARGON_BYTES)
    bps = (symbol_hits * 10000) // n
    if bps < 0:
        return 0
    if bps > 10000:
        return 10000
    return bps


def _py_batch_cosine(
    query: tuple[float, ...],
    rows: tuple[tuple[float, ...], ...],
) -> tuple[float, ...]:
    operation = "batch_cosine"
    for v in query:
        _require_finite(v, operation, "query")
    for idx, row in enumerate(rows):
        for v in row:
            _require_finite(v, operation, f"corpus[{idx}]")
    if not rows:
        return ()
    q_norm_sq = sum(x * x for x in query)
    if q_norm_sq == 0.0:
        return tuple(0.0 for _ in rows)
    q_norm = math.sqrt(q_norm_sq)
    scores: list[float] = []
    for row in rows:
        r_norm_sq = sum(y * y for y in row)
        if r_norm_sq == 0.0:
            scores.append(0.0)
            continue
        dot = sum(x * y for x, y in zip(query, row))
        scores.append(dot / (q_norm * math.sqrt(r_norm_sq)))
    return tuple(scores)


def _py_ppr_step(
    num_nodes: int,
    row_ptr: tuple[int, ...],
    col_idx: tuple[int, ...],
    weights: tuple[float, ...],
    rank_in: tuple[float, ...],
    teleport: tuple[float, ...],
    alpha: float,
) -> tuple[tuple[float, ...], float]:
    _validate_ppr_values(num_nodes, row_ptr, col_idx, weights, rank_in, teleport, alpha)
    if num_nodes == 0:
        return (), 0.0
    rank_out = [0.0] * num_nodes
    dangling_mass = 0.0
    for u in range(num_nodes):
        start = row_ptr[u]
        end = row_ptr[u + 1]
        if start == end:
            dangling_mass += rank_in[u]
        else:
            scaled = alpha * rank_in[u]
            for e in range(start, end):
                rank_out[col_idx[e]] += scaled * weights[e]
    base = (1.0 - alpha) + alpha * dangling_mass
    l1_delta = 0.0
    for v in range(num_nodes):
        rank_out[v] += base * teleport[v]
        l1_delta += abs(rank_out[v] - rank_in[v])
    return tuple(rank_out), float(l1_delta)


def _py_frame_prehash(raw: bytes) -> tuple[int, bytes, str]:
    h = FNV1A_64_OFFSET
    for b in raw:
        h ^= b
        h = (h * FNV1A_64_PRIME) & _UINT64_MASK
    digest = hashlib.sha256(raw).digest()
    return h, digest, digest.hex()


def _py_batch_brier_evalue(
    probs: tuple[float, ...],
    outcomes: tuple[float, ...],
    baseline_probs: tuple[float, ...] | None,
) -> tuple[tuple[float, ...], tuple[float, ...], float, float]:
    _validate_brier_values(probs, outcomes, baseline_probs)
    n = len(probs)
    if n == 0:
        return (), (), 0.0, 0.0
    brier_scores: list[float] = []
    evalues: list[float] = []
    brier_sum = 0.0
    log_e_sum = 0.0
    for i in range(n):
        p_i = _clamp_prob(probs[i])
        q_i = 0.5 if baseline_probs is None else _clamp_prob(baseline_probs[i])
        y_i = outcomes[i]
        b_i = (p_i - y_i) ** 2
        e_i = (p_i / q_i) if y_i >= 0.5 else ((1.0 - p_i) / (1.0 - q_i))
        brier_scores.append(b_i)
        evalues.append(e_i)
        brier_sum += b_i
        log_e_sum += math.log(e_i)
    return tuple(brier_scores), tuple(evalues), brier_sum / n, log_e_sum


class SovereignKernelBridge:
    """Honest 3-tier bridge to ``SovereignKernelABI v1``."""

    def __init__(
        self,
        *,
        library_path: str | Path | None = None,
        cdll: Any | None = None,
        blood_runner: Callable[[str, dict[str, Any]], Any] | None = None,
        strict_cabi_errors: bool = True,
        telemetry_path: str | Path | None = None,
        emit_telemetry: bool | None = None,
    ) -> None:
        self._blood_runner = blood_runner
        self._strict_cabi_errors = bool(strict_cabi_errors)
        self._telemetry_path: Path | None = Path(telemetry_path) if telemetry_path is not None else None
        if emit_telemetry is None:
            env_flag = os.environ.get("FRACTALPUS_MOJO_TELEMETRY", "").strip().lower()
            self._emit_telemetry = (self._telemetry_path is not None) or env_flag in ("1", "true", "yes")
        else:
            self._emit_telemetry = bool(emit_telemetry)
        self._candidate_paths = _default_candidate_paths(library_path)
        self._cdll: Any | None = None
        self._symbols: dict[str, Any] = {}
        self._loaded_library_path: str | None = None
        self._loaded_abi_version: int | None = None
        self._capabilities_mask: int = 0
        self._active_engine: EngineKind = "python_ref"
        self._fallback_reason: str | None = None
        self._native_cdll_verified: bool = False

        self._initialize_cabi(library_path=library_path, injected_cdll=cdll)

    def _initialize_cabi(
        self,
        *,
        library_path: str | Path | None,
        injected_cdll: Any | None,
    ) -> None:
        load_errors: list[str] = []
        handle: Any | None = None
        origin: str | None = None

        if injected_cdll is not None:
            handle = injected_cdll
            origin = str(library_path) if library_path is not None else "<injected>"
        else:
            found_any = False
            for candidate in self._candidate_paths:
                if not Path(candidate).is_file():
                    continue
                found_any = True
                try:
                    handle = ctypes.CDLL(candidate)
                    origin = candidate
                    break
                except OSError as exc:
                    load_errors.append(f"{candidate}: {exc}")
            if handle is None:
                if load_errors:
                    self._fallback_reason = "failed to load libfp_mojo_kernel: " + "; ".join(load_errors)
                elif found_any:
                    self._fallback_reason = "no usable libfp_mojo_kernel shared library loaded"
                else:
                    self._fallback_reason = "no compiled libfp_mojo_kernel shared library found in candidate paths"
                self._active_engine = "blood_native" if self._blood_runner is not None else "python_ref"
                return

        try:
            symbols = _configure_cabi_signatures(handle)
        except Exception as exc:  # noqa: BLE001 - fail closed on malformed library
            self._fallback_reason = f"C-ABI symbol validation failed for {origin}: {exc}"
            self._active_engine = "blood_native" if self._blood_runner is not None else "python_ref"
            return

        try:
            abi_ver = int(symbols["fp_mojo_abi_version"]())
            caps_mask = int(symbols["fp_mojo_capabilities_mask"]())
        except Exception as exc:  # noqa: BLE001 - fail closed on handshake error
            self._fallback_reason = f"C-ABI handshake failed for {origin}: {exc}"
            self._active_engine = "blood_native" if self._blood_runner is not None else "python_ref"
            return

        self._loaded_abi_version = abi_ver
        if abi_ver != SOVEREIGN_KERNEL_ABI_VERSION:
            self._fallback_reason = (
                f"C-ABI version mismatch for {origin}: "
                f"expected {SOVEREIGN_KERNEL_ABI_VERSION}, got {abi_ver}"
            )
            self._active_engine = "blood_native" if self._blood_runner is not None else "python_ref"
            return

        is_native_cdll = isinstance(handle, ctypes.CDLL) and _is_existing_file(origin)
        self._native_cdll_verified = is_native_cdll
        self._cdll = handle
        self._symbols = symbols
        self._loaded_library_path = origin
        self._capabilities_mask = caps_mask
        self._active_engine = "mojo_cabi"
        self._fallback_reason = None if is_native_cdll else "injected_test_double_not_native_cdll"

    def probe_environment(self, *, emit_telemetry: bool | None = None) -> MojoEnvironmentProbe:
        """Inspect Mojo/Pixi availability and the active bridge engine."""
        fallback_reason = self._fallback_reason
        if self._active_engine == "mojo_cabi" and not self._native_cdll_verified:
            fallback_reason = "injected_test_double_not_native_cdll"
        is_verified_native = self._active_engine == "mojo_cabi" and self._native_cdll_verified
        probe = MojoEnvironmentProbe(
            os_name=os.name,
            platform=_platform.platform(),
            mojo_on_path=shutil.which("mojo") is not None,
            pixi_on_path=shutil.which("pixi") is not None,
            candidate_library_paths=self._candidate_paths,
            loaded_library_path=self._loaded_library_path,
            loaded_abi_version=self._loaded_abi_version,
            capabilities_mask=self._capabilities_mask,
            active_engine=self._active_engine,
            fallback_reason=fallback_reason,
            native_cdll_verified=is_verified_native,
            hardware_accelerated=is_verified_native,
        )
        should_emit = self._emit_telemetry if emit_telemetry is None else bool(emit_telemetry)
        if should_emit:
            append_provenance_event(probe, telemetry_path=self._telemetry_path)
        return probe

    def _make_receipt(
        self,
        *,
        operation: str,
        engine: EngineKind,
        fallback_reason: str | None,
        start_ns: int,
        input_count: int,
    ) -> KernelExecutionReceipt:
        is_verified_native = engine == "mojo_cabi" and self._native_cdll_verified
        resolved_fallback = (
            fallback_reason
            if fallback_reason is not None
            else (
                "injected_test_double_not_native_cdll"
                if (engine == "mojo_cabi" and not self._native_cdll_verified)
                else None
            )
        )
        receipt = KernelExecutionReceipt(
            abi_version=SOVEREIGN_KERNEL_ABI_VERSION,
            operation=operation,
            engine=engine,
            hardware_accelerated=is_verified_native,
            library_path=self._loaded_library_path if engine == "mojo_cabi" else None,
            fallback_reason=resolved_fallback,
            elapsed_ms=_now_ms(start_ns),
            input_count=input_count,
            native_cdll_verified=is_verified_native,
        )
        if self._emit_telemetry:
            append_provenance_event(receipt, telemetry_path=self._telemetry_path)
        return receipt

    def _can_use_cabi(self, cap_bit: int) -> tuple[bool, str | None]:
        if self._active_engine != "mojo_cabi":
            return False, self._fallback_reason
        if (self._capabilities_mask & cap_bit) != cap_bit:
            return (
                False,
                f"capability bit 0x{cap_bit:02x} missing from mask 0x{self._capabilities_mask:02x}",
            )
        return True, None

    def _check_cabi_status(self, operation: str, rc_raw: Any, out_err: Any) -> str | None:
        rc = int(rc_raw)
        err_val = int(out_err[0])
        if rc == FP_MOJO_OK and err_val == FP_MOJO_OK:
            return None
        err_code = rc if rc != FP_MOJO_OK else err_val
        msg = f"C-ABI returned rc={rc}, out_err={err_val}"
        if self._strict_cabi_errors:
            raise SovereignKernelError(err_code, operation, msg)
        return f"mojo_cabi {operation} failed ({msg})"

    def _run_blood(
        self,
        operation: str,
        payload: dict[str, Any],
        base_reason: str | None,
    ) -> tuple[bool, Any, str | None]:
        if self._blood_runner is None:
            return False, None, base_reason
        try:
            return True, self._blood_runner(operation, payload), base_reason
        except Exception as exc:  # noqa: BLE001 - honest fallback on runner failure
            detail = f"blood_runner failed for {operation} ({type(exc).__name__}: {exc})"
            reason = f"{base_reason}; {detail}" if base_reason else detail
            return False, None, f"{reason}; fell back to python_ref"

    def _blood_failure_reason(self, operation: str, base_reason: str | None, detail: str) -> str:
        msg = f"blood_runner invalid payload for {operation}: {detail}"
        reason = f"{base_reason}; {msg}" if base_reason else msg
        return f"{reason}; fell back to python_ref"

    @staticmethod
    def _with_python_fallback(reason: str | None) -> str | None:
        if reason is None or "fell back to python_ref" in reason:
            return reason
        return f"{reason}; fell back to python_ref"

    def _run_byte_scalar_kernel(
        self,
        *,
        operation: str,
        symbol_name: str,
        cap_bit: int,
        payload_key: str,
        data: bytes | bytearray | memoryview,
        py_fn: Callable[[bytes], int],
    ) -> tuple[int, KernelExecutionReceipt]:
        start_ns = time.perf_counter_ns()
        raw = _as_bytes(data, operation)
        n = len(raw)

        use_cabi, reason = self._can_use_cabi(cap_bit)
        if use_cabi:
            c_data = (ctypes.c_uint8 * n).from_buffer_copy(raw) if n > 0 else None
            out_val = (ctypes.c_uint64 * 1)(0)
            out_err = (ctypes.c_int64 * 1)(0)
            try:
                rc = self._symbols[symbol_name](
                    c_data,
                    ctypes.c_uint64(n),
                    out_val,
                    ctypes.c_uint64(1),
                    out_err,
                    ctypes.c_uint64(1),
                )
            except Exception as exc:
                if self._strict_cabi_errors:
                    raise SovereignKernelError(
                        FP_MOJO_ERR_INVALID_ARG,
                        operation,
                        f"C-ABI call raised {type(exc).__name__}: {exc}",
                    ) from exc
                reason = f"mojo_cabi {operation} raised {type(exc).__name__}: {exc}"
            else:
                err_reason = self._check_cabi_status(operation, rc, out_err)
                if err_reason is None:
                    return int(out_val[0]), self._make_receipt(
                        operation=operation,
                        engine="mojo_cabi",
                        fallback_reason=None,
                        start_ns=start_ns,
                        input_count=n,
                    )
                reason = err_reason

        ok, res, b_reason = self._run_blood(operation, {"data": raw}, reason)
        if ok:
            val: Any = None
            if isinstance(res, dict) and payload_key in res:
                val = res[payload_key]
            elif isinstance(res, int) and not isinstance(res, bool):
                val = res
            if isinstance(val, int) and not isinstance(val, bool):
                return int(val), self._make_receipt(
                    operation=operation,
                    engine="blood_native",
                    fallback_reason=b_reason,
                    start_ns=start_ns,
                    input_count=n,
                )
            b_reason = self._blood_failure_reason(
                operation, b_reason, f"expected int or {{'{payload_key}': int}}"
            )

        return py_fn(raw), self._make_receipt(
            operation=operation,
            engine="python_ref",
            fallback_reason=self._with_python_fallback(b_reason),
            start_ns=start_ns,
            input_count=n,
        )

    def scan_secrets(self, data: bytes | bytearray | memoryview) -> ScanSecretsResult:
        """Scan bytes for deterministic secret prefix hits."""
        hits, receipt = self._run_byte_scalar_kernel(
            operation="scan_secrets",
            symbol_name="fp_mojo_simd_scan_secrets",
            cap_bit=CAP_SIMD_SCAN_SECRETS,
            payload_key="hits",
            data=data,
            py_fn=_py_scan_secrets,
        )
        return ScanSecretsResult(hits=hits, receipt=receipt)

    def token_estimate(self, data: bytes | bytearray | memoryview) -> TokenEstimateResult:
        """Estimate token count using conservative byte/4 vs whitespace boundary."""
        tokens, receipt = self._run_byte_scalar_kernel(
            operation="token_estimate",
            symbol_name="fp_mojo_simd_token_estimate",
            cap_bit=CAP_SIMD_TOKEN_ESTIMATE,
            payload_key="tokens",
            data=data,
            py_fn=_py_token_estimate,
        )
        return TokenEstimateResult(tokens=tokens, receipt=receipt)

    def jargon_density(self, data: bytes | bytearray | memoryview) -> JargonDensityResult:
        """Compute technical symbol density in basis points (0..10000)."""
        density_bps, receipt = self._run_byte_scalar_kernel(
            operation="jargon_density",
            symbol_name="fp_mojo_simd_jargon_density",
            cap_bit=CAP_SIMD_JARGON_DENSITY,
            payload_key="density_bps",
            data=data,
            py_fn=_py_jargon_density,
        )
        return JargonDensityResult(density_bps=density_bps, receipt=receipt)

    def batch_cosine(
        self,
        query: Sequence[float],
        corpus: Sequence[Sequence[float]] | Sequence[float],
    ) -> BatchCosineResult:
        """Compute cosine similarity between ``query`` and each row in ``corpus``."""
        operation = "batch_cosine"
        start_ns = time.perf_counter_ns()
        q, rows, dim, num_vecs = _normalize_cosine_inputs(query, corpus)
        q = tuple(_to_finite_f32(v, operation, "query") for v in q)
        rows = tuple(
            tuple(_to_finite_f32(v, operation, f"corpus[{idx}]") for v in row)
            for idx, row in enumerate(rows)
        )

        use_cabi, reason = self._can_use_cabi(CAP_BATCH_COSINE_F32)
        if use_cabi:
            c_query = (ctypes.c_float * dim)(*q) if dim > 0 else None
            total = num_vecs * dim
            if num_vecs > 0:
                flat_corpus = [v for row in rows for v in row]
                c_corpus = (ctypes.c_float * total)(*flat_corpus)
                c_out = (ctypes.c_float * num_vecs)()
            else:
                c_corpus = None
                c_out = (ctypes.c_float * 1)(0.0)
            out_err = (ctypes.c_int64 * 1)(0)
            try:
                rc = self._symbols["fp_mojo_batch_cosine_f32"](
                    c_query,
                    ctypes.c_uint64(dim),
                    c_corpus,
                    ctypes.c_uint64(num_vecs),
                    c_out,
                    ctypes.c_uint64(num_vecs),
                    out_err,
                    ctypes.c_uint64(1),
                )
            except Exception as exc:
                if self._strict_cabi_errors:
                    raise SovereignKernelError(
                        FP_MOJO_ERR_INVALID_ARG,
                        operation,
                        f"C-ABI call raised {type(exc).__name__}: {exc}",
                    ) from exc
                reason = f"mojo_cabi {operation} raised {type(exc).__name__}: {exc}"
            else:
                err_reason = self._check_cabi_status(operation, rc, out_err)
                if err_reason is None:
                    scores = tuple(float(c_out[i]) for i in range(num_vecs))
                    return BatchCosineResult(
                        scores=scores,
                        receipt=self._make_receipt(
                            operation=operation,
                            engine="mojo_cabi",
                            fallback_reason=None,
                            start_ns=start_ns,
                            input_count=num_vecs,
                        ),
                    )
                reason = err_reason

        payload = {
            "query": q,
            "corpus": rows,
            "dim": dim,
            "num_vecs": num_vecs,
        }
        ok, res, b_reason = self._run_blood(operation, payload, reason)
        if ok:
            raw_scores: Any = None
            if isinstance(res, dict) and "scores" in res:
                raw_scores = res["scores"]
            elif isinstance(res, Sequence) and not isinstance(res, (str, bytes, bytearray)):
                raw_scores = res
            if (
                raw_scores is not None
                and isinstance(raw_scores, Sequence)
                and not isinstance(raw_scores, (str, bytes, bytearray))
                and len(raw_scores) == num_vecs
            ):
                try:
                    parsed = tuple(
                        _require_finite(_as_float(s, operation, "scores"), operation, "scores")
                        for s in raw_scores
                    )
                except SovereignKernelError as exc:
                    b_reason = self._blood_failure_reason(operation, b_reason, str(exc))
                else:
                    return BatchCosineResult(
                        scores=parsed,
                        receipt=self._make_receipt(
                            operation=operation,
                            engine="blood_native",
                            fallback_reason=b_reason,
                            start_ns=start_ns,
                            input_count=num_vecs,
                        ),
                    )
            else:
                b_reason = self._blood_failure_reason(
                    operation,
                    b_reason,
                    f"expected sequence of length {num_vecs} or {{'scores': ...}}",
                )

        return BatchCosineResult(
            scores=_py_batch_cosine(q, rows),
            receipt=self._make_receipt(
                operation=operation,
                engine="python_ref",
                fallback_reason=self._with_python_fallback(b_reason),
                start_ns=start_ns,
                input_count=num_vecs,
            ),
        )

    def ppr_step(
        self,
        num_nodes: int,
        row_ptr: Sequence[int],
        col_idx: Sequence[int],
        weights: Sequence[float],
        rank_in: Sequence[float],
        teleport: Sequence[float],
        alpha: float = 0.85,
    ) -> PPRStepResult:
        """Execute one CSR Personalized PageRank push step."""
        operation = "ppr_step"
        start_ns = time.perf_counter_ns()
        n, rp, ci, wt, ri, tp, a = _normalize_ppr_inputs(
            num_nodes, row_ptr, col_idx, weights, rank_in, teleport, alpha
        )
        _validate_ppr_values(n, rp, ci, wt, ri, tp, a)
        nnz = len(ci)

        use_cabi, reason = self._can_use_cabi(CAP_PPR_STEP_F64)
        if use_cabi:
            c_rp = (ctypes.c_uint64 * len(rp))(*rp)
            c_ci = (ctypes.c_uint64 * nnz)(*ci) if nnz > 0 else None
            c_wt = (ctypes.c_double * nnz)(*wt) if nnz > 0 else None
            c_ri = (ctypes.c_double * n)(*ri) if n > 0 else None
            c_tp = (ctypes.c_double * n)(*tp) if n > 0 else None
            c_out = (ctypes.c_double * n)() if n > 0 else (ctypes.c_double * 1)(0.0)
            c_l1 = (ctypes.c_double * 1)(0.0)
            out_err = (ctypes.c_int64 * 1)(0)
            try:
                rc = self._symbols["fp_mojo_ppr_step_f64"](
                    ctypes.c_uint64(n),
                    c_rp,
                    ctypes.c_uint64(len(rp)),
                    c_ci,
                    ctypes.c_uint64(nnz),
                    c_wt,
                    ctypes.c_uint64(nnz),
                    c_ri,
                    ctypes.c_uint64(n),
                    c_tp,
                    ctypes.c_uint64(n),
                    ctypes.c_double(a),
                    c_out,
                    ctypes.c_uint64(n),
                    c_l1,
                    ctypes.c_uint64(1),
                    out_err,
                    ctypes.c_uint64(1),
                )
            except Exception as exc:
                if self._strict_cabi_errors:
                    raise SovereignKernelError(
                        FP_MOJO_ERR_INVALID_ARG,
                        operation,
                        f"C-ABI call raised {type(exc).__name__}: {exc}",
                    ) from exc
                reason = f"mojo_cabi {operation} raised {type(exc).__name__}: {exc}"
            else:
                err_reason = self._check_cabi_status(operation, rc, out_err)
                if err_reason is None:
                    return PPRStepResult(
                        rank_out=tuple(float(c_out[i]) for i in range(n)),
                        l1_delta=float(c_l1[0]),
                        receipt=self._make_receipt(
                            operation=operation,
                            engine="mojo_cabi",
                            fallback_reason=None,
                            start_ns=start_ns,
                            input_count=n,
                        ),
                    )
                reason = err_reason

        payload = {
            "num_nodes": n,
            "row_ptr": rp,
            "col_idx": ci,
            "weights": wt,
            "rank_in": ri,
            "teleport": tp,
            "alpha": a,
        }
        ok, res, b_reason = self._run_blood(operation, payload, reason)
        if ok:
            if isinstance(res, dict) and "rank_out" in res and "l1_delta" in res:
                raw_rank = res["rank_out"]
                raw_l1 = res["l1_delta"]
                if (
                    isinstance(raw_rank, Sequence)
                    and not isinstance(raw_rank, (str, bytes, bytearray))
                    and len(raw_rank) == n
                ):
                    try:
                        parsed_rank = tuple(
                            _require_finite(_as_float(v, operation, "rank_out"), operation, "rank_out")
                            for v in raw_rank
                        )
                        parsed_l1 = _require_finite(
                            _as_float(raw_l1, operation, "l1_delta"), operation, "l1_delta"
                        )
                    except SovereignKernelError as exc:
                        b_reason = self._blood_failure_reason(operation, b_reason, str(exc))
                    else:
                        return PPRStepResult(
                            rank_out=parsed_rank,
                            l1_delta=parsed_l1,
                            receipt=self._make_receipt(
                                operation=operation,
                                engine="blood_native",
                                fallback_reason=b_reason,
                                start_ns=start_ns,
                                input_count=n,
                            ),
                        )
                else:
                    b_reason = self._blood_failure_reason(
                        operation,
                        b_reason,
                        f"expected rank_out sequence of length {n}",
                    )
            else:
                b_reason = self._blood_failure_reason(
                    operation, b_reason, "expected {'rank_out': ..., 'l1_delta': ...}"
                )

        rank_out, l1_delta = _py_ppr_step(n, rp, ci, wt, ri, tp, a)
        return PPRStepResult(
            rank_out=rank_out,
            l1_delta=l1_delta,
            receipt=self._make_receipt(
                operation=operation,
                engine="python_ref",
                fallback_reason=self._with_python_fallback(b_reason),
                start_ns=start_ns,
                input_count=n,
            ),
        )

    def frame_prehash(self, data: bytes | bytearray | memoryview) -> FramePrehashResult:
        """Compute canonical FNV-1a 64-bit hash and FIPS 180-4 SHA-256 digest."""
        operation = "frame_prehash"
        start_ns = time.perf_counter_ns()
        raw = _as_bytes(data, operation)
        n = len(raw)

        use_cabi, reason = self._can_use_cabi(CAP_FRAME_PREHASH)
        if use_cabi:
            c_data = (ctypes.c_uint8 * n).from_buffer_copy(raw) if n > 0 else None
            c_fnv = (ctypes.c_uint64 * 1)(0)
            c_sha = (ctypes.c_uint8 * 32)()
            out_err = (ctypes.c_int64 * 1)(0)
            try:
                rc = self._symbols["fp_mojo_frame_prehash"](
                    c_data,
                    ctypes.c_uint64(n),
                    c_fnv,
                    ctypes.c_uint64(1),
                    c_sha,
                    ctypes.c_uint64(32),
                    out_err,
                    ctypes.c_uint64(1),
                )
            except Exception as exc:
                if self._strict_cabi_errors:
                    raise SovereignKernelError(
                        FP_MOJO_ERR_INVALID_ARG,
                        operation,
                        f"C-ABI call raised {type(exc).__name__}: {exc}",
                    ) from exc
                reason = f"mojo_cabi {operation} raised {type(exc).__name__}: {exc}"
            else:
                err_reason = self._check_cabi_status(operation, rc, out_err)
                if err_reason is None:
                    sha_bytes = bytes(c_sha)
                    return FramePrehashResult(
                        fnv1a64=int(c_fnv[0]) & _UINT64_MASK,
                        sha256_bytes=sha_bytes,
                        sha256_hex=sha_bytes.hex(),
                        receipt=self._make_receipt(
                            operation=operation,
                            engine="mojo_cabi",
                            fallback_reason=None,
                            start_ns=start_ns,
                            input_count=n,
                        ),
                    )
                reason = err_reason

        ok, res, b_reason = self._run_blood(operation, {"data": raw}, reason)
        if ok:
            if isinstance(res, dict) and "fnv1a64" in res:
                raw_fnv = res["fnv1a64"]
                sha_bytes_opt: bytes | None = None
                parse_error: str | None = None
                if not isinstance(raw_fnv, int) or isinstance(raw_fnv, bool):
                    parse_error = "fnv1a64 must be an int"
                elif "sha256_bytes" in res:
                    cand = res["sha256_bytes"]
                    if isinstance(cand, (bytes, bytearray, memoryview)):
                        raw_sha = bytes(cand)
                        if len(raw_sha) == 32:
                            sha_bytes_opt = raw_sha
                            if "sha256_hex" in res and str(res["sha256_hex"]).lower() != sha_bytes_opt.hex():
                                parse_error = "sha256_hex does not match sha256_bytes"
                        else:
                            parse_error = "sha256_bytes must be 32 bytes"
                    else:
                        parse_error = "sha256_bytes must be 32 bytes"
                elif "sha256_hex" in res and isinstance(res["sha256_hex"], str):
                    try:
                        decoded = bytes.fromhex(res["sha256_hex"])
                    except ValueError:
                        parse_error = "sha256_hex is not valid hex"
                    else:
                        if len(decoded) == 32:
                            sha_bytes_opt = decoded
                        else:
                            parse_error = "sha256_hex must decode to 32 bytes"
                else:
                    parse_error = "missing sha256_bytes or sha256_hex"

                if parse_error is None and sha_bytes_opt is not None:
                    return FramePrehashResult(
                        fnv1a64=int(raw_fnv) & _UINT64_MASK,
                        sha256_bytes=sha_bytes_opt,
                        sha256_hex=sha_bytes_opt.hex(),
                        receipt=self._make_receipt(
                            operation=operation,
                            engine="blood_native",
                            fallback_reason=b_reason,
                            start_ns=start_ns,
                            input_count=n,
                        ),
                    )
                b_reason = self._blood_failure_reason(operation, b_reason, parse_error or "invalid hash")
            else:
                b_reason = self._blood_failure_reason(
                    operation,
                    b_reason,
                    "expected {'fnv1a64': int, 'sha256_bytes': bytes}",
                )

        fnv_val, sha_bytes, sha_hex = _py_frame_prehash(raw)
        return FramePrehashResult(
            fnv1a64=fnv_val,
            sha256_bytes=sha_bytes,
            sha256_hex=sha_hex,
            receipt=self._make_receipt(
                operation=operation,
                engine="python_ref",
                fallback_reason=self._with_python_fallback(b_reason),
                start_ns=start_ns,
                input_count=n,
            ),
        )

    def batch_brier_evalue(
        self,
        probs: Sequence[float],
        outcomes: Sequence[float],
        baseline_probs: Sequence[float] | None = None,
    ) -> BatchBrierEValueResult:
        """Compute batched Brier scores and sequential likelihood-ratio e-values."""
        operation = "batch_brier_evalue"
        start_ns = time.perf_counter_ns()
        p, y, q, n = _normalize_brier_inputs(probs, outcomes, baseline_probs)

        use_cabi, reason = self._can_use_cabi(CAP_BATCH_BRIER_EVALUE_F64)
        if use_cabi:
            c_p = (ctypes.c_double * n)(*p) if n > 0 else None
            c_y = (ctypes.c_double * n)(*y) if n > 0 else None
            if q is not None and n > 0:
                c_q = (ctypes.c_double * n)(*q)
                q_len = n
            else:
                c_q = None
                q_len = 0
            c_brier = (ctypes.c_double * n)() if n > 0 else (ctypes.c_double * 1)(0.0)
            c_evals = (ctypes.c_double * n)() if n > 0 else (ctypes.c_double * 1)(0.0)
            c_mean = (ctypes.c_double * 1)(0.0)
            c_log_e = (ctypes.c_double * 1)(0.0)
            out_err = (ctypes.c_int64 * 1)(0)
            try:
                rc = self._symbols["fp_mojo_batch_brier_evalue_f64"](
                    c_p,
                    ctypes.c_uint64(n),
                    c_y,
                    ctypes.c_uint64(n),
                    c_q,
                    ctypes.c_uint64(q_len),
                    c_brier,
                    ctypes.c_uint64(n),
                    c_evals,
                    ctypes.c_uint64(n),
                    c_mean,
                    ctypes.c_uint64(1),
                    c_log_e,
                    ctypes.c_uint64(1),
                    out_err,
                    ctypes.c_uint64(1),
                )
            except Exception as exc:
                if self._strict_cabi_errors:
                    raise SovereignKernelError(
                        FP_MOJO_ERR_INVALID_ARG,
                        operation,
                        f"C-ABI call raised {type(exc).__name__}: {exc}",
                    ) from exc
                reason = f"mojo_cabi {operation} raised {type(exc).__name__}: {exc}"
            else:
                err_reason = self._check_cabi_status(operation, rc, out_err)
                if err_reason is None:
                    return BatchBrierEValueResult(
                        brier_scores=tuple(float(c_brier[i]) for i in range(n)),
                        evalues=tuple(float(c_evals[i]) for i in range(n)),
                        mean_brier=float(c_mean[0]),
                        log_evalue_sum=float(c_log_e[0]),
                        receipt=self._make_receipt(
                            operation=operation,
                            engine="mojo_cabi",
                            fallback_reason=None,
                            start_ns=start_ns,
                            input_count=n,
                        ),
                    )
                reason = err_reason

        if self._blood_runner is not None:
            _validate_brier_values(p, y, q)

        payload = {
            "probs": p,
            "outcomes": y,
            "baseline_probs": q,
        }
        ok, res, b_reason = self._run_blood(operation, payload, reason)
        if ok:
            required_keys = ("brier_scores", "evalues", "mean_brier", "log_evalue_sum")
            if isinstance(res, dict) and all(k in res for k in required_keys):
                raw_b = res["brier_scores"]
                raw_e = res["evalues"]
                if (
                    isinstance(raw_b, Sequence)
                    and not isinstance(raw_b, (str, bytes, bytearray))
                    and len(raw_b) == n
                    and isinstance(raw_e, Sequence)
                    and not isinstance(raw_e, (str, bytes, bytearray))
                    and len(raw_e) == n
                ):
                    try:
                        parsed_b = tuple(
                            _require_finite(_as_float(v, operation, "brier_scores"), operation, "brier_scores")
                            for v in raw_b
                        )
                        parsed_e = tuple(
                            _require_finite(_as_float(v, operation, "evalues"), operation, "evalues")
                            for v in raw_e
                        )
                        parsed_mean = _require_finite(
                            _as_float(res["mean_brier"], operation, "mean_brier"),
                            operation,
                            "mean_brier",
                        )
                        parsed_log_e = _require_finite(
                            _as_float(res["log_evalue_sum"], operation, "log_evalue_sum"),
                            operation,
                            "log_evalue_sum",
                        )
                    except SovereignKernelError as exc:
                        b_reason = self._blood_failure_reason(operation, b_reason, str(exc))
                    else:
                        return BatchBrierEValueResult(
                            brier_scores=parsed_b,
                            evalues=parsed_e,
                            mean_brier=parsed_mean,
                            log_evalue_sum=parsed_log_e,
                            receipt=self._make_receipt(
                                operation=operation,
                                engine="blood_native",
                                fallback_reason=b_reason,
                                start_ns=start_ns,
                                input_count=n,
                            ),
                        )
                else:
                    b_reason = self._blood_failure_reason(
                        operation,
                        b_reason,
                        f"expected brier_scores and evalues sequences of length {n}",
                    )
            else:
                b_reason = self._blood_failure_reason(
                    operation,
                    b_reason,
                    "expected dict with brier_scores, evalues, mean_brier, log_evalue_sum",
                )

        brier_scores, evalues, mean_brier, log_evalue_sum = _py_batch_brier_evalue(p, y, q)
        return BatchBrierEValueResult(
            brier_scores=brier_scores,
            evalues=evalues,
            mean_brier=mean_brier,
            log_evalue_sum=log_evalue_sum,
            receipt=self._make_receipt(
                operation=operation,
                engine="python_ref",
                fallback_reason=self._with_python_fallback(b_reason),
                start_ns=start_ns,
                input_count=n,
            ),
        )


__all__ = [
    "CAP_ALL_V1",
    "CAP_BATCH_BRIER_EVALUE_F64",
    "CAP_BATCH_COSINE_F32",
    "CAP_FRAME_PREHASH",
    "CAP_PPR_STEP_F64",
    "CAP_SIMD_JARGON_DENSITY",
    "CAP_SIMD_SCAN_SECRETS",
    "CAP_SIMD_TOKEN_ESTIMATE",
    "DEFAULT_PROVENANCE_LOG_RELPATH",
    "FNV1A_64_OFFSET",
    "FNV1A_64_PRIME",
    "FP_MOJO_ERR_BUFFER_TOO_SMALL",
    "FP_MOJO_ERR_INVALID_ARG",
    "FP_MOJO_ERR_INVALID_DIM",
    "FP_MOJO_ERR_NULL_DATA",
    "FP_MOJO_ERR_NULL_OUT",
    "FP_MOJO_OK",
    "REQUIRED_CABI_SYMBOLS",
    "SOVEREIGN_KERNEL_ABI_VERSION",
    "BatchBrierEValueResult",
    "BatchCosineResult",
    "EngineKind",
    "FramePrehashResult",
    "JargonDensityResult",
    "KernelExecutionReceipt",
    "MojoEnvironmentProbe",
    "PPRStepResult",
    "ScanSecretsResult",
    "SovereignKernelBridge",
    "SovereignKernelError",
    "TokenEstimateResult",
    "append_provenance_event",
    "resolve_provenance_log_path",
]
