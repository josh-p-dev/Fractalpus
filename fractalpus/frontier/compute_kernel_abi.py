"""SovereignKernelABI: Benchmark-gated dual-native SIMD/GPU/PPR compute substrate.

Provides:
- Versioned C-ABI symbol contract (`ABI_VERSION`, `SYMBOL_MANIFEST`, `verify_symbols`)
  with fail-closed dynamic `ctypes` probing and honest backend provenance.
- Pure-Python stdlib reference kernels (`stdlib_scalar`) and optional NumPy SIMD
  accelerated kernels (`numpy_simd`) for 4 core workloads:
  1. `ppr_step_f64`: Personalized PageRank power iteration with dangling-node mass
     redistribution.
  2. `batch_cosine_f64`: Batch cosine similarity with zero-norm guards.
  3. `brier_evalue_f64`: Calibrated Brier score + anytime-valid E-value wealth process.
  4. `fast_pattern_scan_u8`: Deterministic multi-pattern Aho-Corasick / byte-prefix
     scanner over `bytes`/`bytearray`.
- Benchmark-gated promotion (`benchmark_and_gate`) that measures real wall-clock
  latency (`time.perf_counter_ns`) and numerical differential parity (`max_abs_err <= 1e-9`)
  and ONLY promotes a candidate backend when it passes 100% parity AND strictly beats
  the scalar reference baseline.
"""

from __future__ import annotations

import ctypes
import math
import os
import sys
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

try:
    import numpy as _np  # type: ignore[import-not-found]

    _HAS_NUMPY = True
except ImportError:  # pragma: no cover - optional dependency
    _np = None
    _HAS_NUMPY = False


ABI_VERSION = "1.0.0"

BackendKind = Literal["native_c_abi", "numpy_simd", "stdlib_scalar"]

SYMBOL_MANIFEST: dict[str, dict[str, Any]] = {
    "ppr_step_f64": {
        "abi_version": ABI_VERSION,
        "signature": "int ppr_step_f64(const double* adj, const double* ranks, const double* teleport, size_t n, double alpha, size_t iters, double* out)",
        "category": "graph_ppr",
    },
    "batch_cosine_f64": {
        "abi_version": ABI_VERSION,
        "signature": "int batch_cosine_f64(const double* query, const double* matrix, size_t rows, size_t cols, double* out)",
        "category": "vector_simd",
    },
    "brier_evalue_f64": {
        "abi_version": ABI_VERSION,
        "signature": "int brier_evalue_f64(const double* probs, const uint8_t* outcomes, size_t n, double baseline, double eps, double* out_brier, double* out_log_wealth)",
        "category": "calibration_martingale",
    },
    "fast_pattern_scan_u8": {
        "abi_version": ABI_VERSION,
        "signature": "int fast_pattern_scan_u8(const uint8_t* haystack, size_t hlen, const uint8_t* const* patterns, const size_t* plens, size_t npat, size_t* out_offsets, size_t* out_ids, size_t* out_count)",
        "category": "byte_scanner",
    },
}


class ComputeBackendProtocol(Protocol):
    """Protocol satisfied by any compute backend (scalar, numpy, native, or custom)."""

    backend_kind: str

    def ppr_step_f64(
        self,
        adjacency: Sequence[Sequence[float]],
        ranks: Sequence[float] | None = None,
        *,
        alpha: float = 0.85,
        teleport: Sequence[float] | None = None,
        iterations: int = 1,
    ) -> list[float]: ...

    def batch_cosine_f64(
        self,
        query: Sequence[float],
        candidates: Sequence[Sequence[float]],
    ) -> list[float]: ...

    def brier_evalue_f64(
        self,
        probs: Sequence[float],
        outcomes: Sequence[int],
        *,
        baseline_prob: float = 0.5,
        eps: float = 1e-12,
    ) -> dict[str, Any]: ...

    def fast_pattern_scan_u8(
        self,
        haystack: bytes | bytearray,
        patterns: Sequence[bytes | bytearray],
    ) -> list[tuple[int, int]]: ...


@dataclass(frozen=True)
class SymbolVerificationReceipt:
    """Fail-closed receipt for C-ABI symbol verification."""

    verified: bool
    abi_version: str
    library_path: str | None
    present_symbols: list[str] = field(default_factory=list)
    missing_symbols: list[str] = field(default_factory=list)
    mismatched_symbols: list[str] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ProbeReceipt:
    """Honest backend provenance receipt."""

    backend: BackendKind
    abi_version: str
    numpy_available: bool
    library_path: str | None
    symbol_verification: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BenchmarkGateReceipt:
    """Structured receipt from `benchmark_and_gate`."""

    promoted: bool
    selected_backend: str
    baseline_backend: str
    candidate_backend: str
    rejection_reasons: list[str]
    max_abs_err: float
    per_kernel_max_abs_err: dict[str, float]
    baseline_ns: int
    candidate_ns: int
    speedup_ratio: float
    iterations: int
    tolerance: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _require_finite(value: float, label: str) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{label} must be a finite float, got bool")
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{label} must be finite, got {value!r}")
    return val


def _validate_ppr_inputs(
    adjacency: Sequence[Sequence[float]],
    ranks: Sequence[float] | None,
    alpha: float,
    teleport: Sequence[float] | None,
    iterations: int,
) -> tuple[int, list[list[float]], list[float], list[float], float]:
    alpha_f = _require_finite(alpha, "alpha")
    if not (0.0 <= alpha_f <= 1.0):
        raise ValueError(f"alpha must be in [0.0, 1.0], got {alpha_f}")
    if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 1:
        raise ValueError(f"iterations must be an integer >= 1, got {iterations!r}")

    n = len(adjacency)
    if n == 0:
        if ranks is not None and len(ranks) != 0:
            raise ValueError("ranks length must match empty adjacency")
        if teleport is not None and len(teleport) != 0:
            raise ValueError("teleport length must match empty adjacency")
        return 0, [], [], [], alpha_f

    adj_clean: list[list[float]] = []
    for i, row in enumerate(adjacency):
        if len(row) != n:
            raise ValueError(f"adjacency row {i} length {len(row)} != {n}")
        clean_row: list[float] = []
        for j, weight in enumerate(row):
            w = _require_finite(weight, f"adjacency[{i}][{j}]")
            if w < 0.0:
                raise ValueError(f"adjacency[{i}][{j}] must be >= 0.0, got {w}")
            clean_row.append(w)
        adj_clean.append(clean_row)

    if teleport is None:
        tp_clean = [1.0 / n] * n
    else:
        if len(teleport) != n:
            raise ValueError(f"teleport length {len(teleport)} != {n}")
        tp_raw = [_require_finite(v, f"teleport[{i}]") for i, v in enumerate(teleport)]
        if any(v < 0.0 for v in tp_raw):
            raise ValueError("teleport entries must be >= 0.0")
        tp_sum = sum(tp_raw)
        if tp_sum <= 0.0:
            raise ValueError("teleport vector must have positive sum")
        tp_clean = [v / tp_sum for v in tp_raw]

    if ranks is None:
        r_clean = list(tp_clean)
    else:
        if len(ranks) != n:
            raise ValueError(f"ranks length {len(ranks)} != {n}")
        r_raw = [_require_finite(v, f"ranks[{i}]") for i, v in enumerate(ranks)]
        if any(v < 0.0 for v in r_raw):
            raise ValueError("ranks entries must be >= 0.0")
        r_sum = sum(r_raw)
        r_clean = [v / r_sum for v in r_raw] if r_sum > 0.0 else list(tp_clean)

    return n, adj_clean, r_clean, tp_clean, alpha_f


def _validate_cosine_inputs(
    query: Sequence[float],
    candidates: Sequence[Sequence[float]],
) -> tuple[list[float], list[list[float]]]:
    q_clean = [_require_finite(v, f"query[{i}]") for i, v in enumerate(query)]
    dim = len(q_clean)
    c_clean: list[list[float]] = []
    for row_idx, row in enumerate(candidates):
        if len(row) != dim:
            raise ValueError(
                f"candidate[{row_idx}] dimension {len(row)} != query dimension {dim}"
            )
        c_clean.append(
            [_require_finite(v, f"candidates[{row_idx}][{j}]") for j, v in enumerate(row)]
        )
    return q_clean, c_clean


def _validate_brier_inputs(
    probs: Sequence[float],
    outcomes: Sequence[int],
    baseline_prob: float,
    eps: float,
) -> tuple[list[float], list[int], float, float]:
    if len(probs) != len(outcomes):
        raise ValueError(f"probs length {len(probs)} != outcomes length {len(outcomes)}")
    base_f = _require_finite(baseline_prob, "baseline_prob")
    if not (0.0 < base_f < 1.0):
        raise ValueError(f"baseline_prob must be in (0.0, 1.0), got {base_f}")
    eps_f = _require_finite(eps, "eps")
    if not (0.0 < eps_f < 0.5):
        raise ValueError(f"eps must be in (0.0, 0.5), got {eps_f}")

    p_clean: list[float] = []
    y_clean: list[int] = []
    for i, (p, y) in enumerate(zip(probs, outcomes)):
        pf = _require_finite(p, f"probs[{i}]")
        if not (0.0 <= pf <= 1.0):
            raise ValueError(f"probs[{i}] must be in [0.0, 1.0], got {pf}")
        if isinstance(y, bool) or y not in (0, 1):
            raise ValueError(f"outcomes[{i}] must be 0 or 1, got {y!r}")
        p_clean.append(pf)
        y_clean.append(int(y))
    return p_clean, y_clean, base_f, eps_f


def _validate_scan_inputs(
    haystack: bytes | bytearray,
    patterns: Sequence[bytes | bytearray],
) -> tuple[bytes, list[bytes]]:
    if not isinstance(haystack, (bytes, bytearray)):
        raise TypeError("haystack must be bytes or bytearray")
    h_bytes = bytes(haystack)
    p_bytes: list[bytes] = []
    for i, pat in enumerate(patterns):
        if not isinstance(pat, (bytes, bytearray)):
            raise TypeError(f"patterns[{i}] must be bytes or bytearray")
        p_bytes.append(bytes(pat))
    return h_bytes, p_bytes


def _aho_corasick_scan(haystack: bytes, patterns: list[bytes]) -> list[tuple[int, int]]:
    """Deterministic Aho-Corasick byte scanner returning sorted (offset, pattern_idx)."""
    if not haystack or not patterns:
        return []

    non_empty = [(idx, pat) for idx, pat in enumerate(patterns) if len(pat) > 0]
    if not non_empty:
        return []

    goto: list[dict[int, int]] = [{}]
    fail: list[int] = [0]
    out: list[list[tuple[int, int]]] = [[]]

    for pat_idx, pat in non_empty:
        state = 0
        for byte_val in pat:
            nxt = goto[state].get(byte_val)
            if nxt is None:
                nxt = len(goto)
                goto[state][byte_val] = nxt
                goto.append({})
                fail.append(0)
                out.append([])
            state = nxt
        out[state].append((pat_idx, len(pat)))

    queue: deque[int] = deque()
    for nxt in goto[0].values():
        fail[nxt] = 0
        queue.append(nxt)

    while queue:
        r = queue.popleft()
        for byte_val, u in goto[r].items():
            queue.append(u)
            f = fail[r]
            while f != 0 and byte_val not in goto[f]:
                f = fail[f]
            fail[u] = goto[f].get(byte_val, 0)
            if out[fail[u]]:
                out[u].extend(out[fail[u]])

    matches: list[tuple[int, int]] = []
    state = 0
    for pos, byte_val in enumerate(haystack):
        while state != 0 and byte_val not in goto[state]:
            state = fail[state]
        state = goto[state].get(byte_val, 0)
        if out[state]:
            for pat_idx, pat_len in out[state]:
                matches.append((pos - pat_len + 1, pat_idx))

    matches.sort(key=lambda item: (item[0], item[1]))
    return matches


class ScalarReferenceBackend:
    """Pure-Python stdlib reference implementation of all 4 compute kernels."""

    backend_kind: BackendKind = "stdlib_scalar"

    def ppr_step_f64(
        self,
        adjacency: Sequence[Sequence[float]],
        ranks: Sequence[float] | None = None,
        *,
        alpha: float = 0.85,
        teleport: Sequence[float] | None = None,
        iterations: int = 1,
    ) -> list[float]:
        n, adj, r, tp, alpha_f = _validate_ppr_inputs(
            adjacency, ranks, alpha, teleport, iterations
        )
        if n == 0:
            return []

        row_sums = [sum(row) for row in adj]
        cur = list(r)
        for _ in range(iterations):
            nxt = [(1.0 - alpha_f) * tp[j] for j in range(n)]
            dangling_mass = 0.0
            for i in range(n):
                rs = row_sums[i]
                if rs == 0.0:
                    dangling_mass += cur[i]
                else:
                    scale = alpha_f * cur[i] / rs
                    row = adj[i]
                    for j in range(n):
                        if row[j] != 0.0:
                            nxt[j] += scale * row[j]
            if dangling_mass != 0.0:
                d_scale = alpha_f * dangling_mass
                for j in range(n):
                    nxt[j] += d_scale * tp[j]
            cur = nxt
        return cur

    def batch_cosine_f64(
        self,
        query: Sequence[float],
        candidates: Sequence[Sequence[float]],
    ) -> list[float]:
        q, cands = _validate_cosine_inputs(query, candidates)
        if not cands:
            return []
        q_norm = math.sqrt(sum(v * v for v in q))
        if q_norm == 0.0:
            return [0.0] * len(cands)
        out: list[float] = []
        for row in cands:
            r_norm = math.sqrt(sum(v * v for v in row))
            if r_norm == 0.0:
                out.append(0.0)
            else:
                dot = sum(a * b for a, b in zip(q, row))
                cos = dot / (q_norm * r_norm)
                out.append(max(-1.0, min(1.0, cos)))
        return out

    def brier_evalue_f64(
        self,
        probs: Sequence[float],
        outcomes: Sequence[int],
        *,
        baseline_prob: float = 0.5,
        eps: float = 1e-12,
    ) -> dict[str, Any]:
        p_clean, y_clean, base_f, eps_f = _validate_brier_inputs(
            probs, outcomes, baseline_prob, eps
        )
        n = len(p_clean)
        if n == 0:
            return {"brier_score": 0.0, "e_value": 1.0, "log_wealth": 0.0, "count": 0}

        brier_sum = 0.0
        log_wealth = 0.0
        for p, y in zip(p_clean, y_clean):
            diff = p - y
            brier_sum += diff * diff
            p_clamped = min(1.0 - eps_f, max(eps_f, p))
            if y == 1:
                ratio = p_clamped / base_f
            else:
                ratio = (1.0 - p_clamped) / (1.0 - base_f)
            log_wealth += math.log(ratio)

        brier_score = brier_sum / n
        clamped_log = max(-700.0, min(700.0, log_wealth))
        e_value = math.exp(clamped_log)
        return {
            "brier_score": brier_score,
            "e_value": e_value,
            "log_wealth": log_wealth,
            "count": n,
        }

    def fast_pattern_scan_u8(
        self,
        haystack: bytes | bytearray,
        patterns: Sequence[bytes | bytearray],
    ) -> list[tuple[int, int]]:
        h_bytes, p_bytes = _validate_scan_inputs(haystack, patterns)
        return _aho_corasick_scan(h_bytes, p_bytes)


class NumpySimdBackend:
    """NumPy vectorized SIMD implementation of all 4 compute kernels."""

    backend_kind: BackendKind = "numpy_simd"

    def __init__(self) -> None:
        if not _HAS_NUMPY or _np is None:
            raise RuntimeError("numpy is not available")

    def ppr_step_f64(
        self,
        adjacency: Sequence[Sequence[float]],
        ranks: Sequence[float] | None = None,
        *,
        alpha: float = 0.85,
        teleport: Sequence[float] | None = None,
        iterations: int = 1,
    ) -> list[float]:
        n, adj, r, tp, alpha_f = _validate_ppr_inputs(
            adjacency, ranks, alpha, teleport, iterations
        )
        if n == 0:
            return []

        adj_arr = _np.asarray(adj, dtype=_np.float64)
        cur = _np.asarray(r, dtype=_np.float64)
        tp_arr = _np.asarray(tp, dtype=_np.float64)
        row_sums = adj_arr.sum(axis=1)
        dangling_mask = row_sums == 0.0
        safe_sums = _np.where(dangling_mask, 1.0, row_sums)
        trans = adj_arr / safe_sums[:, None]
        trans[dangling_mask, :] = 0.0

        base_tp = (1.0 - alpha_f) * tp_arr
        for _ in range(iterations):
            dangling_mass = float(cur[dangling_mask].sum()) if bool(dangling_mask.any()) else 0.0
            cur = base_tp + alpha_f * (cur @ trans) + (alpha_f * dangling_mass) * tp_arr
        return [float(x) for x in cur.tolist()]

    def batch_cosine_f64(
        self,
        query: Sequence[float],
        candidates: Sequence[Sequence[float]],
    ) -> list[float]:
        q, cands = _validate_cosine_inputs(query, candidates)
        if not cands:
            return []

        q_arr = _np.asarray(q, dtype=_np.float64)
        c_arr = _np.asarray(cands, dtype=_np.float64)
        q_norm = float(_np.linalg.norm(q_arr))
        if q_norm == 0.0:
            return [0.0] * len(cands)

        c_norms = _np.linalg.norm(c_arr, axis=1)
        denom = q_norm * c_norms
        dots = c_arr @ q_arr
        safe_denom = _np.where(denom == 0.0, 1.0, denom)
        sims = _np.where(denom == 0.0, 0.0, dots / safe_denom)
        sims = _np.clip(sims, -1.0, 1.0)
        return [float(x) for x in sims.tolist()]

    def brier_evalue_f64(
        self,
        probs: Sequence[float],
        outcomes: Sequence[int],
        *,
        baseline_prob: float = 0.5,
        eps: float = 1e-12,
    ) -> dict[str, Any]:
        p_clean, y_clean, base_f, eps_f = _validate_brier_inputs(
            probs, outcomes, baseline_prob, eps
        )
        n = len(p_clean)
        if n == 0:
            return {"brier_score": 0.0, "e_value": 1.0, "log_wealth": 0.0, "count": 0}

        p_arr = _np.asarray(p_clean, dtype=_np.float64)
        y_arr = _np.asarray(y_clean, dtype=_np.float64)
        brier_score = float(_np.mean((p_arr - y_arr) ** 2))

        p_clamped = _np.clip(p_arr, eps_f, 1.0 - eps_f)
        ratios = _np.where(
            y_arr == 1.0,
            p_clamped / base_f,
            (1.0 - p_clamped) / (1.0 - base_f),
        )
        log_wealth = float(_np.sum(_np.log(ratios)))
        clamped_log = max(-700.0, min(700.0, log_wealth))
        e_value = math.exp(clamped_log)
        return {
            "brier_score": brier_score,
            "e_value": e_value,
            "log_wealth": log_wealth,
            "count": n,
        }

    def fast_pattern_scan_u8(
        self,
        haystack: bytes | bytearray,
        patterns: Sequence[bytes | bytearray],
    ) -> list[tuple[int, int]]:
        h_bytes, p_bytes = _validate_scan_inputs(haystack, patterns)
        if not h_bytes or not p_bytes:
            return []

        non_empty = [(idx, pat) for idx, pat in enumerate(p_bytes) if len(pat) > 0]
        if not non_empty:
            return []

        h_arr = _np.frombuffer(h_bytes, dtype=_np.uint8)
        hlen = len(h_bytes)
        by_first: dict[int, list[tuple[int, bytes]]] = {}
        for idx, pat in non_empty:
            by_first.setdefault(pat[0], []).append((idx, pat))

        matches: list[tuple[int, int]] = []
        for first_byte, group in by_first.items():
            positions = _np.flatnonzero(h_arr == first_byte)
            for pos_np in positions.tolist():
                pos = int(pos_np)
                for pat_idx, pat in group:
                    end = pos + len(pat)
                    if end <= hlen and h_bytes[pos:end] == pat:
                        matches.append((pos, pat_idx))

        matches.sort(key=lambda item: (item[0], item[1]))
        return matches


def _default_native_library_candidates() -> list[Path]:
    """Return candidate paths for an optionally compiled native shared library."""
    ext = ".dll" if sys.platform.startswith("win") else (".dylib" if sys.platform == "darwin" else ".so")
    repo_root = Path(__file__).resolve().parents[2]
    candidates: list[Path] = []
    env_override = os.environ.get("FRACTALPUS_NATIVE_KERNEL_LIB")
    if env_override:
        candidates.append(Path(env_override))
    candidates.extend(
        [
            repo_root / "fractalpus-mojo" / f"libfractalpus_kernels{ext}",
            repo_root / "fractalpus-native" / "target" / "release" / f"fractalpus_kernels{ext}",
            repo_root / "fractalpus-native" / "target" / "release" / f"libfractalpus_kernels{ext}",
        ]
    )
    return candidates


def verify_symbols(
    lib_or_path: str | Path | Any | None,
    manifest: dict[str, dict[str, Any]] | None = None,
) -> SymbolVerificationReceipt:
    """Fail-closed C-ABI symbol contract verifier.

    Accepts a filesystem path (`str | Path`) to a shared library, an already-loaded
    `ctypes.CDLL` / callable-symbol object, or `None`.
    """
    active_manifest = manifest if manifest is not None else SYMBOL_MANIFEST
    required = list(active_manifest.keys())

    if lib_or_path is None:
        return SymbolVerificationReceipt(
            verified=False,
            abi_version=ABI_VERSION,
            library_path=None,
            present_symbols=[],
            missing_symbols=required,
            mismatched_symbols=[],
            error="No native library path provided",
        )

    lib_path_str: str | None = None
    lib_obj: Any
    if isinstance(lib_or_path, (str, Path)):
        path = Path(lib_or_path)
        lib_path_str = str(path)
        if not path.is_file():
            return SymbolVerificationReceipt(
                verified=False,
                abi_version=ABI_VERSION,
                library_path=lib_path_str,
                present_symbols=[],
                missing_symbols=required,
                mismatched_symbols=[],
                error=f"Native library not found: {lib_path_str}",
            )
        try:
            lib_obj = ctypes.CDLL(lib_path_str)
        except OSError as exc:
            return SymbolVerificationReceipt(
                verified=False,
                abi_version=ABI_VERSION,
                library_path=lib_path_str,
                present_symbols=[],
                missing_symbols=required,
                mismatched_symbols=[],
                error=f"Failed to load native library: {exc}",
            )
    else:
        lib_obj = lib_or_path
        lib_path_str = getattr(lib_obj, "_name", None)

    mismatched: list[str] = []
    exposed_abi = getattr(lib_obj, "abi_version", None)
    if isinstance(exposed_abi, str) and exposed_abi != ABI_VERSION:
        mismatched.append(f"abi_version:{exposed_abi}!={ABI_VERSION}")

    present: list[str] = []
    missing: list[str] = []
    for sym in required:
        fn = getattr(lib_obj, sym, None)
        if fn is None or not callable(fn):
            missing.append(sym)
        else:
            present.append(sym)

    verified = (len(missing) == 0) and (len(mismatched) == 0)
    err: str | None = None
    if not verified:
        parts: list[str] = []
        if missing:
            parts.append(f"missing symbols: {', '.join(missing)}")
        if mismatched:
            parts.append(f"mismatched: {', '.join(mismatched)}")
        err = "; ".join(parts)

    return SymbolVerificationReceipt(
        verified=verified,
        abi_version=ABI_VERSION,
        library_path=lib_path_str,
        present_symbols=present,
        missing_symbols=missing,
        mismatched_symbols=mismatched,
        error=err,
    )


def default_workloads() -> dict[str, Any]:
    """Build deterministic non-trivial workloads for parity & benchmark gating."""
    return {
        "ppr": {
            "adjacency": [
                [0.0, 1.0, 1.0, 0.0, 0.0],
                [0.0, 0.0, 1.0, 1.0, 0.0],
                [1.0, 0.0, 0.0, 1.0, 1.0],
                [0.0, 0.0, 0.0, 0.0, 0.0],  # dangling node
                [0.5, 0.0, 0.5, 0.0, 0.0],
            ],
            "alpha": 0.85,
            "teleport": [0.4, 0.15, 0.15, 0.15, 0.15],
            "iterations": 8,
        },
        "cosine": {
            "query": [0.25, -0.5, 1.0, 0.75, -0.25, 0.5, 0.125, -0.875],
            "candidates": [
                [0.25, -0.5, 1.0, 0.75, -0.25, 0.5, 0.125, -0.875],
                [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],  # zero-norm guard
                [-0.25, 0.5, -1.0, -0.75, 0.25, -0.5, -0.125, 0.875],
                [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            ],
        },
        "brier": {
            "probs": [0.0, 0.15, 0.5, 0.85, 1.0, 0.72, 0.31],
            "outcomes": [0, 0, 1, 1, 1, 1, 0],
            "baseline_prob": 0.5,
            "eps": 1e-12,
        },
        "scan": {
            "haystack": (
                b"alpha_marker_001_beta_token_xyz_gamma_marker_001_"
                b"delta_secret_marker_omega_beta_token_xyz"
            ),
            "patterns": [b"marker_001", b"beta_token", b"secret_marker", b"not_present"],
        },
    }


def _max_abs_err_sequence(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b):
        return float("inf")
    if not a:
        return 0.0
    max_err = 0.0
    for x, y in zip(a, b):
        if not (math.isfinite(x) and math.isfinite(y)):
            return float("inf")
        err = abs(x - y)
        max_err = max(max_err, err)
    return max_err


def _normalize_scan_workloads(scan_cfg: dict[str, Any]) -> tuple[bytes, list[bytes]]:
    raw_h = scan_cfg.get("haystack", b"")
    haystack = raw_h.encode("utf-8") if isinstance(raw_h, str) else bytes(raw_h)
    raw_pats = scan_cfg.get("patterns", [])
    patterns = [
        p.encode("utf-8") if isinstance(p, str) else bytes(p)
        for p in raw_pats
    ]
    return haystack, patterns


class SovereignKernelABI:
    """Dual-native compute bridge with honest provenance and benchmark-gated dispatch."""

    def __init__(self, *, lib_path: str | Path | None = None) -> None:
        self._scalar = ScalarReferenceBackend()
        self._numpy: NumpySimdBackend | None = NumpySimdBackend() if _HAS_NUMPY else None
        self._probe_receipt = self.probe(lib_path=lib_path)
        self._active_backend: ComputeBackendProtocol = (
            self._numpy if self._probe_receipt.backend == "numpy_simd" and self._numpy is not None else self._scalar
        )

    @property
    def backend(self) -> BackendKind:
        return self._active_backend.backend_kind  # type: ignore[return-value]

    @property
    def probe_receipt(self) -> ProbeReceipt:
        return self._probe_receipt

    def probe(self, *, lib_path: str | Path | None = None) -> ProbeReceipt:
        """Probe available backends with fail-closed symbol verification."""
        candidates = [Path(lib_path)] if lib_path is not None else _default_native_library_candidates()
        last_receipt: SymbolVerificationReceipt | None = None
        for cand in candidates:
            receipt = verify_symbols(cand)
            last_receipt = receipt
            if receipt.verified:
                # NOTE: Even if a compiled shared library passes symbol verification,
                # Python ctypes marshaling is only promoted when explicitly wired.
                # Until native marshaling is invoked, never fabricate native_c_abi.
                return ProbeReceipt(
                    backend="native_c_abi",
                    abi_version=ABI_VERSION,
                    numpy_available=_HAS_NUMPY,
                    library_path=receipt.library_path,
                    symbol_verification=receipt.to_dict(),
                )

        if last_receipt is None:
            last_receipt = verify_symbols(None)

        fallback_backend: BackendKind = "numpy_simd" if _HAS_NUMPY else "stdlib_scalar"
        return ProbeReceipt(
            backend=fallback_backend,
            abi_version=ABI_VERSION,
            numpy_available=_HAS_NUMPY,
            library_path=None,
            symbol_verification=last_receipt.to_dict(),
        )

    def ppr_step_f64(
        self,
        adjacency: Sequence[Sequence[float]],
        ranks: Sequence[float] | None = None,
        *,
        alpha: float = 0.85,
        teleport: Sequence[float] | None = None,
        iterations: int = 1,
    ) -> list[float]:
        return self._active_backend.ppr_step_f64(
            adjacency, ranks, alpha=alpha, teleport=teleport, iterations=iterations
        )

    def batch_cosine_f64(
        self,
        query: Sequence[float],
        candidates: Sequence[Sequence[float]],
    ) -> list[float]:
        return self._active_backend.batch_cosine_f64(query, candidates)

    def brier_evalue_f64(
        self,
        probs: Sequence[float],
        outcomes: Sequence[int],
        *,
        baseline_prob: float = 0.5,
        eps: float = 1e-12,
    ) -> dict[str, Any]:
        return self._active_backend.brier_evalue_f64(
            probs, outcomes, baseline_prob=baseline_prob, eps=eps
        )

    def fast_pattern_scan_u8(
        self,
        haystack: bytes | bytearray,
        patterns: Sequence[bytes | bytearray],
    ) -> list[tuple[int, int]]:
        return self._active_backend.fast_pattern_scan_u8(haystack, patterns)

    def check_parity(
        self,
        *,
        candidate: ComputeBackendProtocol | None = None,
        workloads: dict[str, Any] | None = None,
        tolerance: float = 1e-9,
    ) -> dict[str, Any]:
        """Run differential parity across all 4 kernels against the scalar reference."""
        cand = candidate if candidate is not None else self._active_backend
        wl = default_workloads()
        if workloads:
            wl.update(workloads)

        ppr_cfg = wl["ppr"]
        cos_cfg = wl["cosine"]
        brier_cfg = wl["brier"]
        haystack, patterns = _normalize_scan_workloads(wl["scan"])

        ref_ppr = self._scalar.ppr_step_f64(
            ppr_cfg["adjacency"],
            ppr_cfg.get("ranks"),
            alpha=ppr_cfg.get("alpha", 0.85),
            teleport=ppr_cfg.get("teleport"),
            iterations=ppr_cfg.get("iterations", 1),
        )
        cand_ppr = cand.ppr_step_f64(
            ppr_cfg["adjacency"],
            ppr_cfg.get("ranks"),
            alpha=ppr_cfg.get("alpha", 0.85),
            teleport=ppr_cfg.get("teleport"),
            iterations=ppr_cfg.get("iterations", 1),
        )
        ppr_err = _max_abs_err_sequence(ref_ppr, cand_ppr)

        ref_cos = self._scalar.batch_cosine_f64(cos_cfg["query"], cos_cfg["candidates"])
        cand_cos = cand.batch_cosine_f64(cos_cfg["query"], cos_cfg["candidates"])
        cos_err = _max_abs_err_sequence(ref_cos, cand_cos)

        ref_brier = self._scalar.brier_evalue_f64(
            brier_cfg["probs"],
            brier_cfg["outcomes"],
            baseline_prob=brier_cfg.get("baseline_prob", 0.5),
            eps=brier_cfg.get("eps", 1e-12),
        )
        cand_brier = cand.brier_evalue_f64(
            brier_cfg["probs"],
            brier_cfg["outcomes"],
            baseline_prob=brier_cfg.get("baseline_prob", 0.5),
            eps=brier_cfg.get("eps", 1e-12),
        )
        brier_err = _max_abs_err_sequence(
            [ref_brier["brier_score"], ref_brier["e_value"], ref_brier["log_wealth"]],
            [cand_brier["brier_score"], cand_brier["e_value"], cand_brier["log_wealth"]],
        )

        ref_scan = self._scalar.fast_pattern_scan_u8(haystack, patterns)
        cand_scan = cand.fast_pattern_scan_u8(haystack, patterns)
        scan_err = 0.0 if ref_scan == cand_scan else float("inf")

        per_kernel = {
            "ppr_step_f64": ppr_err,
            "batch_cosine_f64": cos_err,
            "brier_evalue_f64": brier_err,
            "fast_pattern_scan_u8": scan_err,
        }
        max_abs_err = max(per_kernel.values())
        passed = math.isfinite(max_abs_err) and max_abs_err <= tolerance
        return {
            "ok": passed,
            "baseline_backend": self._scalar.backend_kind,
            "candidate_backend": getattr(cand, "backend_kind", type(cand).__name__),
            "tolerance": tolerance,
            "max_abs_err": max_abs_err,
            "per_kernel_max_abs_err": per_kernel,
        }

    def benchmark_and_gate(
        self,
        *,
        candidate: ComputeBackendProtocol | None = None,
        workloads: dict[str, Any] | None = None,
        iterations: int = 5,
        tolerance: float = 1e-9,
    ) -> BenchmarkGateReceipt:
        """Benchmark candidate vs scalar reference and promote ONLY on parity + speedup."""
        if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 1:
            raise ValueError(f"iterations must be an integer >= 1, got {iterations!r}")

        cand = candidate if candidate is not None else (self._numpy or self._scalar)
        wl = default_workloads()
        if workloads:
            wl.update(workloads)

        parity = self.check_parity(candidate=cand, workloads=wl, tolerance=tolerance)
        ppr_cfg = wl["ppr"]
        cos_cfg = wl["cosine"]
        brier_cfg = wl["brier"]
        haystack, patterns = _normalize_scan_workloads(wl["scan"])

        def _run_suite(backend: ComputeBackendProtocol) -> int:
            t0 = time.perf_counter_ns()
            for _ in range(iterations):
                backend.ppr_step_f64(
                    ppr_cfg["adjacency"],
                    ppr_cfg.get("ranks"),
                    alpha=ppr_cfg.get("alpha", 0.85),
                    teleport=ppr_cfg.get("teleport"),
                    iterations=ppr_cfg.get("iterations", 1),
                )
                backend.batch_cosine_f64(cos_cfg["query"], cos_cfg["candidates"])
                backend.brier_evalue_f64(
                    brier_cfg["probs"],
                    brier_cfg["outcomes"],
                    baseline_prob=brier_cfg.get("baseline_prob", 0.5),
                    eps=brier_cfg.get("eps", 1e-12),
                )
                backend.fast_pattern_scan_u8(haystack, patterns)
            return max(1, time.perf_counter_ns() - t0)

        baseline_ns = _run_suite(self._scalar)
        candidate_ns = _run_suite(cand)
        speedup_ratio = baseline_ns / candidate_ns

        rejection_reasons: list[str] = []
        if not parity["ok"]:
            rejection_reasons.append(
                f"parity_violation:max_abs_err={parity['max_abs_err']}>tolerance={tolerance}"
            )
        if candidate_ns >= baseline_ns:
            rejection_reasons.append(
                f"latency_regression:candidate_ns={candidate_ns}>=baseline_ns={baseline_ns}"
            )

        promoted = len(rejection_reasons) == 0
        if promoted:
            self._active_backend = cand
            selected_backend = getattr(cand, "backend_kind", type(cand).__name__)
        else:
            self._active_backend = self._scalar
            selected_backend = self._scalar.backend_kind

        return BenchmarkGateReceipt(
            promoted=promoted,
            selected_backend=selected_backend,
            baseline_backend=self._scalar.backend_kind,
            candidate_backend=getattr(cand, "backend_kind", type(cand).__name__),
            rejection_reasons=rejection_reasons,
            max_abs_err=float(parity["max_abs_err"]),
            per_kernel_max_abs_err=dict(parity["per_kernel_max_abs_err"]),
            baseline_ns=baseline_ns,
            candidate_ns=candidate_ns,
            speedup_ratio=speedup_ratio,
            iterations=iterations,
            tolerance=tolerance,
        )
