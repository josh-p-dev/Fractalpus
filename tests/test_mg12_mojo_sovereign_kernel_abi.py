"""Comprehensive contract & honesty-ladder tests for SovereignKernelABI v1.

Covers:
1. All 7 kernels on the pure-Python reference engine (``python_ref``).
2. Honesty-ladder invariants on the default bridge and ``probe_environment()``.
3. Real in-process ``ctypes.CFUNCTYPE`` C-ABI adapter tests covering ABI v1
   handshake, all 7 kernel round-trips through real ctypes buffers, ABI version
   mismatch, missing symbol, missing capability bit, non-zero return codes, and
   ``rc == 0`` with non-zero ``out_err[0]`` under both strict and non-strict modes.
4. ``blood_native`` honesty tests for verified and failing/malformed runners.
5. Conditional workspace contract verification for ``fractalpus-mojo`` artifacts.
"""

from __future__ import annotations

import array
import ctypes
import dataclasses
import hashlib
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.sovereign.mojo_kernel_bridge import (
    CAP_ALL_V1,
    CAP_BATCH_BRIER_EVALUE_F64,
    CAP_BATCH_COSINE_F32,
    CAP_FRAME_PREHASH,
    CAP_PPR_STEP_F64,
    CAP_SIMD_JARGON_DENSITY,
    CAP_SIMD_SCAN_SECRETS,
    CAP_SIMD_TOKEN_ESTIMATE,
    FP_MOJO_ERR_BUFFER_TOO_SMALL,
    FP_MOJO_ERR_INVALID_ARG,
    FP_MOJO_ERR_INVALID_DIM,
    FP_MOJO_ERR_NULL_DATA,
    FP_MOJO_ERR_NULL_OUT,
    FP_MOJO_OK,
    REQUIRED_CABI_SYMBOLS,
    SOVEREIGN_KERNEL_ABI_VERSION,
    BatchBrierEValueResult,
    BatchCosineResult,
    FramePrehashResult,
    JargonDensityResult,
    KernelExecutionReceipt,
    MojoEnvironmentProbe,
    PPRStepResult,
    ScanSecretsResult,
    SovereignKernelBridge,
    SovereignKernelError,
    TokenEstimateResult,
)

# ---------------------------------------------------------------------------
# Synthetic marker construction (split literals to keep public hygiene clean)
# ---------------------------------------------------------------------------

_SYN_KEY_PREFIX_SK = b"sk" + b"-"
_SYN_KEY_PREFIX_AKIA = b"AK" + b"IA"
_SYN_KEY_PREFIX_PEM = b"-----" + b"BEGIN"
_SYN_KEY_PREFIX_GHP = b"gh" + b"p_"
_SYN_KEY_PREFIX_AIZA = b"AI" + b"za"
_SYN_KEY_PREFIX_XOXB = b"xo" + b"xb-"
_SYN_KEY_PREFIX_JWT = b"ey" + b"J"

_ALL_SYN_MARKERS: tuple[bytes, ...] = (
    _SYN_KEY_PREFIX_AKIA,
    _SYN_KEY_PREFIX_GHP,
    _SYN_KEY_PREFIX_SK,
    _SYN_KEY_PREFIX_AIZA,
    _SYN_KEY_PREFIX_PEM,
    _SYN_KEY_PREFIX_XOXB,
    _SYN_KEY_PREFIX_JWT,
)

_FNV1A_64_OFFSET = 0xCBF29CE484222325
_FNV1A_64_PRIME = 0x100000001B3
_FNV1A_64_MASK = 0xFFFFFFFFFFFFFFFF
_PROB_EPS = 1e-6


def _ref_fnv1a64(data: bytes) -> int:
    h = _FNV1A_64_OFFSET
    for b in data:
        h ^= b
        h = (h * _FNV1A_64_PRIME) & _FNV1A_64_MASK
    return h


def _clamp_prob(p: float) -> float:
    return min(1.0 - _PROB_EPS, max(_PROB_EPS, p))


# ---------------------------------------------------------------------------
# Real in-process ctypes.CFUNCTYPE C-ABI library adapter (zero mocking libs)
# ---------------------------------------------------------------------------

_U8_PTR = ctypes.POINTER(ctypes.c_uint8)
_U64_PTR = ctypes.POINTER(ctypes.c_uint64)
_I64_PTR = ctypes.POINTER(ctypes.c_int64)
_F32_PTR = ctypes.POINTER(ctypes.c_float)
_F64_PTR = ctypes.POINTER(ctypes.c_double)

_ABI_VERSION_FN = ctypes.CFUNCTYPE(ctypes.c_uint32)
_CAPABILITIES_FN = ctypes.CFUNCTYPE(ctypes.c_uint32)
_BYTES_SCALAR_FN = ctypes.CFUNCTYPE(
    ctypes.c_int32,
    _U8_PTR,
    ctypes.c_uint64,
    _U64_PTR,
    ctypes.c_uint64,
    _I64_PTR,
    ctypes.c_uint64,
)
_BATCH_COSINE_FN = ctypes.CFUNCTYPE(
    ctypes.c_int32,
    _F32_PTR,
    ctypes.c_uint64,
    _F32_PTR,
    ctypes.c_uint64,
    _F32_PTR,
    ctypes.c_uint64,
    _I64_PTR,
    ctypes.c_uint64,
)
_PPR_STEP_FN = ctypes.CFUNCTYPE(
    ctypes.c_int32,
    ctypes.c_uint64,
    _U64_PTR,
    ctypes.c_uint64,
    _U64_PTR,
    ctypes.c_uint64,
    _F64_PTR,
    ctypes.c_uint64,
    _F64_PTR,
    ctypes.c_uint64,
    _F64_PTR,
    ctypes.c_uint64,
    ctypes.c_double,
    _F64_PTR,
    ctypes.c_uint64,
    _F64_PTR,
    ctypes.c_uint64,
    _I64_PTR,
    ctypes.c_uint64,
)
_FRAME_PREHASH_FN = ctypes.CFUNCTYPE(
    ctypes.c_int32,
    _U8_PTR,
    ctypes.c_uint64,
    _U64_PTR,
    ctypes.c_uint64,
    _U8_PTR,
    ctypes.c_uint64,
    _I64_PTR,
    ctypes.c_uint64,
)
_BATCH_BRIER_FN = ctypes.CFUNCTYPE(
    ctypes.c_int32,
    _F64_PTR,
    ctypes.c_uint64,
    _F64_PTR,
    ctypes.c_uint64,
    _F64_PTR,
    ctypes.c_uint64,
    _F64_PTR,
    ctypes.c_uint64,
    _F64_PTR,
    ctypes.c_uint64,
    _F64_PTR,
    ctypes.c_uint64,
    _F64_PTR,
    ctypes.c_uint64,
    _I64_PTR,
    ctypes.c_uint64,
)


def _write_err(out_err: Any, out_err_len: int, code: int) -> None:
    if out_err and out_err_len >= 1:
        out_err[0] = code


def _read_u8_slice(ptr: Any, length: int) -> bytes:
    if length == 0:
        return b""
    return bytes(ptr[i] for i in range(length))


class InProcessSovereignCABI:
    """Real ctypes.CFUNCTYPE-backed implementation of SovereignKernelABI v1."""

    def __init__(
        self,
        *,
        abi_version: int = SOVEREIGN_KERNEL_ABI_VERSION,
        capabilities_mask: int = CAP_ALL_V1,
        missing_symbols: set[str] | None = None,
        forced_rc: dict[str, int] | None = None,
        forced_out_err_only: dict[str, int] | None = None,
    ) -> None:
        self._abi_version = abi_version
        self._capabilities_mask = capabilities_mask
        self._forced_rc = dict(forced_rc or {})
        self._forced_out_err_only = dict(forced_out_err_only or {})
        self.call_counts: dict[str, int] = {sym: 0 for sym in REQUIRED_CABI_SYMBOLS}
        missing = set(missing_symbols or ())

        callbacks: dict[str, Any] = {
            "fp_mojo_abi_version": _ABI_VERSION_FN(self._cb_abi_version),
            "fp_mojo_capabilities_mask": _CAPABILITIES_FN(self._cb_capabilities_mask),
            "fp_mojo_simd_scan_secrets": _BYTES_SCALAR_FN(self._cb_scan_secrets),
            "fp_mojo_simd_token_estimate": _BYTES_SCALAR_FN(self._cb_token_estimate),
            "fp_mojo_simd_jargon_density": _BYTES_SCALAR_FN(self._cb_jargon_density),
            "fp_mojo_batch_cosine_f32": _BATCH_COSINE_FN(self._cb_batch_cosine),
            "fp_mojo_ppr_step_f64": _PPR_STEP_FN(self._cb_ppr_step),
            "fp_mojo_frame_prehash": _FRAME_PREHASH_FN(self._cb_frame_prehash),
            "fp_mojo_batch_brier_evalue_f64": _BATCH_BRIER_FN(self._cb_batch_brier),
        }
        # Retain strong references to every CFUNCTYPE callback on self.
        self._callbacks = callbacks
        for sym, cb in callbacks.items():
            if sym not in missing:
                setattr(self, sym, cb)

    def _record_and_check_fault(self, sym: str, out_err: Any, out_err_len: int) -> tuple[bool, int]:
        self.call_counts[sym] = self.call_counts.get(sym, 0) + 1
        if sym in self._forced_rc:
            code = self._forced_rc[sym]
            _write_err(out_err, out_err_len, code)
            return True, code
        if sym in self._forced_out_err_only:
            _write_err(out_err, out_err_len, self._forced_out_err_only[sym])
            return True, FP_MOJO_OK
        return False, FP_MOJO_OK

    def _cb_abi_version(self) -> int:
        self.call_counts["fp_mojo_abi_version"] += 1
        return self._abi_version

    def _cb_capabilities_mask(self) -> int:
        self.call_counts["fp_mojo_capabilities_mask"] += 1
        return self._capabilities_mask

    def _cb_scan_secrets(
        self, data: Any, length: int, out_hits: Any, out_hits_len: int, out_err: Any, out_err_len: int
    ) -> int:
        faulted, code = self._record_and_check_fault("fp_mojo_simd_scan_secrets", out_err, out_err_len)
        if faulted:
            return code
        if not out_hits or out_hits_len < 1:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_NULL_OUT)
            return FP_MOJO_ERR_NULL_OUT
        if length > 0 and not data:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_NULL_DATA)
            return FP_MOJO_ERR_NULL_DATA
        raw = _read_u8_slice(data, length)
        hits = 0
        for i in range(length):
            for marker in _ALL_SYN_MARKERS:
                if raw.startswith(marker, i):
                    hits += 1
                    break
        out_hits[0] = hits
        _write_err(out_err, out_err_len, FP_MOJO_OK)
        return FP_MOJO_OK

    def _cb_token_estimate(
        self, data: Any, length: int, out_tokens: Any, out_tokens_len: int, out_err: Any, out_err_len: int
    ) -> int:
        faulted, code = self._record_and_check_fault("fp_mojo_simd_token_estimate", out_err, out_err_len)
        if faulted:
            return code
        if not out_tokens or out_tokens_len < 1:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_NULL_OUT)
            return FP_MOJO_ERR_NULL_OUT
        if length > 0 and not data:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_NULL_DATA)
            return FP_MOJO_ERR_NULL_DATA
        if length == 0:
            out_tokens[0] = 0
        else:
            raw = _read_u8_slice(data, length)
            ws = sum(1 for b in raw if b in (32, 10, 9))
            out_tokens[0] = max((length + 3) // 4, ws + 1)
        _write_err(out_err, out_err_len, FP_MOJO_OK)
        return FP_MOJO_OK

    def _cb_jargon_density(
        self, data: Any, length: int, out_bps: Any, out_bps_len: int, out_err: Any, out_err_len: int
    ) -> int:
        faulted, code = self._record_and_check_fault("fp_mojo_simd_jargon_density", out_err, out_err_len)
        if faulted:
            return code
        if not out_bps or out_bps_len < 1:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_NULL_OUT)
            return FP_MOJO_ERR_NULL_OUT
        if length > 0 and not data:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_NULL_DATA)
            return FP_MOJO_ERR_NULL_DATA
        if length == 0:
            out_bps[0] = 0
        else:
            raw = _read_u8_slice(data, length)
            syms = sum(1 for b in raw if b in (ord("_"), ord(":"), ord("/"), ord("["), ord("{")))
            out_bps[0] = min(10000, max(0, (syms * 10000) // length))
        _write_err(out_err, out_err_len, FP_MOJO_OK)
        return FP_MOJO_OK

    def _cb_batch_cosine(
        self,
        query: Any,
        dim: int,
        corpus: Any,
        num_vecs: int,
        out_scores: Any,
        out_len: int,
        out_err: Any,
        out_err_len: int,
    ) -> int:
        faulted, code = self._record_and_check_fault("fp_mojo_batch_cosine_f32", out_err, out_err_len)
        if faulted:
            return code
        if num_vecs == 0:
            _write_err(out_err, out_err_len, FP_MOJO_OK)
            return FP_MOJO_OK
        if dim == 0:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_INVALID_DIM)
            return FP_MOJO_ERR_INVALID_DIM
        if not out_scores or out_len < num_vecs:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_BUFFER_TOO_SMALL)
            return FP_MOJO_ERR_BUFFER_TOO_SMALL
        if not query or not corpus:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_NULL_DATA)
            return FP_MOJO_ERR_NULL_DATA
        q_vals = [float(query[d]) for d in range(dim)]
        if any(not math.isfinite(v) for v in q_vals):
            _write_err(out_err, out_err_len, FP_MOJO_ERR_INVALID_ARG)
            return FP_MOJO_ERR_INVALID_ARG
        q_norm = math.sqrt(sum(v * v for v in q_vals))
        for row in range(num_vecs):
            base = row * dim
            c_vals = [float(corpus[base + d]) for d in range(dim)]
            if any(not math.isfinite(v) for v in c_vals):
                _write_err(out_err, out_err_len, FP_MOJO_ERR_INVALID_ARG)
                return FP_MOJO_ERR_INVALID_ARG
            c_norm = math.sqrt(sum(v * v for v in c_vals))
            if q_norm == 0.0 or c_norm == 0.0:
                out_scores[row] = 0.0
            else:
                dot = sum(a * b for a, b in zip(q_vals, c_vals))
                out_scores[row] = dot / (q_norm * c_norm)
        _write_err(out_err, out_err_len, FP_MOJO_OK)
        return FP_MOJO_OK

    def _cb_ppr_step(
        self,
        num_nodes: int,
        row_ptr: Any,
        row_ptr_len: int,
        col_idx: Any,
        col_idx_len: int,
        weights: Any,
        weights_len: int,
        rank_in: Any,
        rank_in_len: int,
        teleport: Any,
        teleport_len: int,
        alpha: float,
        rank_out: Any,
        rank_out_len: int,
        out_l1_delta: Any,
        out_l1_len: int,
        out_err: Any,
        out_err_len: int,
    ) -> int:
        faulted, code = self._record_and_check_fault("fp_mojo_ppr_step_f64", out_err, out_err_len)
        if faulted:
            return code
        if not out_l1_delta or out_l1_len < 1 or (num_nodes > 0 and (not rank_out or rank_out_len < num_nodes)):
            _write_err(out_err, out_err_len, FP_MOJO_ERR_BUFFER_TOO_SMALL)
            return FP_MOJO_ERR_BUFFER_TOO_SMALL
        if not math.isfinite(alpha) or alpha < 0.0 or alpha > 1.0:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_INVALID_ARG)
            return FP_MOJO_ERR_INVALID_ARG
        if row_ptr_len < num_nodes + 1 or rank_in_len != num_nodes or teleport_len != num_nodes:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_INVALID_ARG)
            return FP_MOJO_ERR_INVALID_ARG
        if weights_len != col_idx_len:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_INVALID_ARG)
            return FP_MOJO_ERR_INVALID_ARG
        if num_nodes == 0:
            out_l1_delta[0] = 0.0
            _write_err(out_err, out_err_len, FP_MOJO_OK)
            return FP_MOJO_OK
        rp = [int(row_ptr[i]) for i in range(num_nodes + 1)]
        if rp[0] != 0 or rp[-1] > col_idx_len:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_INVALID_ARG)
            return FP_MOJO_ERR_INVALID_ARG
        for i in range(num_nodes):
            if rp[i] > rp[i + 1]:
                _write_err(out_err, out_err_len, FP_MOJO_ERR_INVALID_ARG)
                return FP_MOJO_ERR_INVALID_ARG
        r_in = [float(rank_in[i]) for i in range(num_nodes)]
        tp = [float(teleport[i]) for i in range(num_nodes)]
        if any(not math.isfinite(x) for x in r_in) or any(not math.isfinite(x) for x in tp):
            _write_err(out_err, out_err_len, FP_MOJO_ERR_INVALID_ARG)
            return FP_MOJO_ERR_INVALID_ARG
        acc = [0.0] * num_nodes
        dangling = 0.0
        for u in range(num_nodes):
            start, end = rp[u], rp[u + 1]
            if start == end:
                dangling += r_in[u]
            else:
                for e in range(start, end):
                    v = int(col_idx[e])
                    if v >= num_nodes:
                        _write_err(out_err, out_err_len, FP_MOJO_ERR_INVALID_ARG)
                        return FP_MOJO_ERR_INVALID_ARG
                    w = float(weights[e])
                    if not math.isfinite(w):
                        _write_err(out_err, out_err_len, FP_MOJO_ERR_INVALID_ARG)
                        return FP_MOJO_ERR_INVALID_ARG
                    acc[v] += alpha * r_in[u] * w
        base = (1.0 - alpha) + alpha * dangling
        l1 = 0.0
        for v in range(num_nodes):
            val = acc[v] + base * tp[v]
            rank_out[v] = val
            l1 += abs(val - r_in[v])
        out_l1_delta[0] = l1
        _write_err(out_err, out_err_len, FP_MOJO_OK)
        return FP_MOJO_OK

    def _cb_frame_prehash(
        self,
        data: Any,
        length: int,
        out_fnv1a64: Any,
        out_fnv_len: int,
        out_sha256_32: Any,
        out_sha_len: int,
        out_err: Any,
        out_err_len: int,
    ) -> int:
        faulted, code = self._record_and_check_fault("fp_mojo_frame_prehash", out_err, out_err_len)
        if faulted:
            return code
        if not out_fnv1a64 or out_fnv_len < 1 or not out_sha256_32 or out_sha_len < 32:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_BUFFER_TOO_SMALL)
            return FP_MOJO_ERR_BUFFER_TOO_SMALL
        if length > 0 and not data:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_NULL_DATA)
            return FP_MOJO_ERR_NULL_DATA
        raw = _read_u8_slice(data, length)
        out_fnv1a64[0] = _ref_fnv1a64(raw)
        digest = hashlib.sha256(raw).digest()
        for i, byte_val in enumerate(digest):
            out_sha256_32[i] = byte_val
        _write_err(out_err, out_err_len, FP_MOJO_OK)
        return FP_MOJO_OK

    def _cb_batch_brier(
        self,
        probs: Any,
        n: int,
        outcomes: Any,
        outcomes_len: int,
        baseline_probs: Any,
        baseline_len: int,
        out_brier_vec: Any,
        out_brier_len: int,
        out_evalues: Any,
        out_evalues_len: int,
        out_mean_brier: Any,
        out_mean_len: int,
        out_log_evalue_sum: Any,
        out_log_e_len: int,
        out_err: Any,
        out_err_len: int,
    ) -> int:
        faulted, code = self._record_and_check_fault("fp_mojo_batch_brier_evalue_f64", out_err, out_err_len)
        if faulted:
            return code
        if (
            not out_mean_brier
            or out_mean_len < 1
            or not out_log_evalue_sum
            or out_log_e_len < 1
            or (n > 0 and (not out_brier_vec or out_brier_len < n or not out_evalues or out_evalues_len < n))
        ):
            _write_err(out_err, out_err_len, FP_MOJO_ERR_BUFFER_TOO_SMALL)
            return FP_MOJO_ERR_BUFFER_TOO_SMALL
        if outcomes_len != n:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_INVALID_ARG)
            return FP_MOJO_ERR_INVALID_ARG
        has_baseline = bool(baseline_probs) or baseline_len > 0
        if has_baseline and baseline_len != n:
            _write_err(out_err, out_err_len, FP_MOJO_ERR_INVALID_ARG)
            return FP_MOJO_ERR_INVALID_ARG
        if n == 0:
            out_mean_brier[0] = 0.0
            out_log_evalue_sum[0] = 0.0
            _write_err(out_err, out_err_len, FP_MOJO_OK)
            return FP_MOJO_OK
        brier_sum = 0.0
        log_e_sum = 0.0
        for i in range(n):
            p_raw = float(probs[i])
            y = float(outcomes[i])
            q_raw = float(baseline_probs[i]) if has_baseline else 0.5
            if not math.isfinite(p_raw) or not math.isfinite(y) or not math.isfinite(q_raw):
                _write_err(out_err, out_err_len, FP_MOJO_ERR_INVALID_ARG)
                return FP_MOJO_ERR_INVALID_ARG
            p = _clamp_prob(p_raw)
            q = _clamp_prob(q_raw)
            brier = (p - y) * (p - y)
            e_val = (p / q) if y >= 0.5 else ((1.0 - p) / (1.0 - q))
            out_brier_vec[i] = brier
            out_evalues[i] = e_val
            brier_sum += brier
            log_e_sum += math.log(e_val)
        out_mean_brier[0] = brier_sum / n
        out_log_evalue_sum[0] = log_e_sum
        _write_err(out_err, out_err_len, FP_MOJO_OK)
        return FP_MOJO_OK


# ---------------------------------------------------------------------------
# Public API constants & exception contract
# ---------------------------------------------------------------------------


def test_abi_constants_and_error_type() -> None:
    assert SOVEREIGN_KERNEL_ABI_VERSION == 1
    assert FP_MOJO_OK == 0
    assert FP_MOJO_ERR_NULL_OUT == -1
    assert FP_MOJO_ERR_NULL_DATA == -2
    assert FP_MOJO_ERR_INVALID_DIM == -3
    assert FP_MOJO_ERR_INVALID_ARG == -4
    assert FP_MOJO_ERR_BUFFER_TOO_SMALL == -5

    assert CAP_SIMD_SCAN_SECRETS == 0x01
    assert CAP_SIMD_TOKEN_ESTIMATE == 0x02
    assert CAP_SIMD_JARGON_DENSITY == 0x04
    assert CAP_BATCH_COSINE_F32 == 0x08
    assert CAP_PPR_STEP_F64 == 0x10
    assert CAP_FRAME_PREHASH == 0x20
    assert CAP_BATCH_BRIER_EVALUE_F64 == 0x40
    assert CAP_ALL_V1 == 0x7F
    assert (
        CAP_SIMD_SCAN_SECRETS
        | CAP_SIMD_TOKEN_ESTIMATE
        | CAP_SIMD_JARGON_DENSITY
        | CAP_BATCH_COSINE_F32
        | CAP_PPR_STEP_F64
        | CAP_FRAME_PREHASH
        | CAP_BATCH_BRIER_EVALUE_F64
    ) == CAP_ALL_V1

    expected_symbols = (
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
    assert REQUIRED_CABI_SYMBOLS
    assert len(set(REQUIRED_CABI_SYMBOLS)) == len(REQUIRED_CABI_SYMBOLS)
    assert tuple(REQUIRED_CABI_SYMBOLS) == expected_symbols

    err = SovereignKernelError(FP_MOJO_ERR_INVALID_ARG, "ppr_step", "bad alpha")
    assert isinstance(err, RuntimeError)
    assert err.code == FP_MOJO_ERR_INVALID_ARG
    assert err.operation == "ppr_step"
    assert "bad alpha" in str(err)

    for cls in (
        KernelExecutionReceipt,
        MojoEnvironmentProbe,
        BatchCosineResult,
        PPRStepResult,
        FramePrehashResult,
        BatchBrierEValueResult,
        ScanSecretsResult,
        TokenEstimateResult,
        JargonDensityResult,
    ):
        assert dataclasses.is_dataclass(cls)


# ---------------------------------------------------------------------------
# 1. Honesty-ladder tests on default bridge
# ---------------------------------------------------------------------------


def _assert_python_ref_receipt(receipt: KernelExecutionReceipt, op: str) -> None:
    assert isinstance(receipt, KernelExecutionReceipt)
    assert receipt.abi_version == SOVEREIGN_KERNEL_ABI_VERSION
    assert receipt.operation == op
    assert receipt.engine == "python_ref"
    assert receipt.hardware_accelerated is False
    assert isinstance(receipt.fallback_reason, str) and len(receipt.fallback_reason.strip()) > 0
    assert receipt.elapsed_ms >= 0.0


def test_default_bridge_honesty_ladder_all_kernels(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_MOJO_LIB", raising=False)
    bridge = SovereignKernelBridge()
    probe = bridge.probe_environment()

    assert isinstance(probe, MojoEnvironmentProbe)
    assert probe.os_name
    assert probe.platform
    assert isinstance(probe.mojo_on_path, bool)
    assert isinstance(probe.pixi_on_path, bool)
    assert isinstance(probe.candidate_library_paths, tuple)
    assert probe.active_engine == "python_ref"
    assert probe.loaded_library_path is None
    assert probe.loaded_abi_version is None
    assert probe.capabilities_mask == 0
    assert isinstance(probe.fallback_reason, str) and len(probe.fallback_reason.strip()) > 0

    _assert_python_ref_receipt(bridge.batch_cosine([1.0, 0.0], [[1.0, 0.0]]).receipt, "batch_cosine")
    _assert_python_ref_receipt(
        bridge.ppr_step(1, [0, 0], [], [], [1.0], [1.0]).receipt,
        "ppr_step",
    )
    _assert_python_ref_receipt(bridge.frame_prehash(b"abc").receipt, "frame_prehash")
    _assert_python_ref_receipt(bridge.batch_brier_evalue([0.7], [1.0]).receipt, "batch_brier_evalue")
    _assert_python_ref_receipt(bridge.scan_secrets(b"clean text").receipt, "scan_secrets")
    _assert_python_ref_receipt(bridge.token_estimate(b"hello world").receipt, "token_estimate")
    _assert_python_ref_receipt(bridge.jargon_density(b"plain prose").receipt, "jargon_density")


# ---------------------------------------------------------------------------
# 2. Pure-Python reference engine kernel tests
# ---------------------------------------------------------------------------


def _ref_bridge(tmp_path: Path) -> SovereignKernelBridge:
    return SovereignKernelBridge(library_path=tmp_path / "absent_sovereign_kernel.dll")


def test_batch_cosine_nested_flat_zero_norm_and_empty(tmp_path: Path) -> None:
    bridge = _ref_bridge(tmp_path)
    query = (1.0, 0.0, 0.0)
    corpus_nested = [
        (0.0, 1.0, 0.0),   # orthogonal
        (3.0, 0.0, 0.0),   # parallel
        (-2.0, 0.0, 0.0),  # antiparallel
        (0.0, 0.0, 0.0),   # zero-norm row
    ]
    res_nested = bridge.batch_cosine(query, corpus_nested)
    assert isinstance(res_nested, BatchCosineResult)
    _assert_python_ref_receipt(res_nested.receipt, "batch_cosine")
    assert len(res_nested.scores) == 4
    expected = (0.0, 1.0, -1.0, 0.0)
    for got, exp in zip(res_nested.scores, expected):
        assert math.isclose(got, exp, rel_tol=1e-5, abs_tol=1e-6)

    flat = [0.0, 1.0, 0.0, 3.0, 0.0, 0.0, -2.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    res_flat = bridge.batch_cosine(query, flat)
    for got, exp in zip(res_flat.scores, res_nested.scores):
        assert math.isclose(got, exp, rel_tol=1e-6, abs_tol=1e-6)

    zero_q = bridge.batch_cosine((0.0, 0.0), [(1.0, 2.0), (0.0, 0.0)])
    assert zero_q.scores == (0.0, 0.0)

    empty_res = bridge.batch_cosine((1.0, 2.0), [])
    assert empty_res.scores == ()


def test_batch_cosine_error_validation(tmp_path: Path) -> None:
    bridge = _ref_bridge(tmp_path)

    with pytest.raises(SovereignKernelError) as exc_dim:
        bridge.batch_cosine([], [[]])
    assert exc_dim.value.code == FP_MOJO_ERR_INVALID_DIM

    with pytest.raises(SovereignKernelError) as exc_mismatch:
        bridge.batch_cosine([1.0, 2.0], [[1.0, 2.0], [1.0]])
    assert exc_mismatch.value.code == FP_MOJO_ERR_INVALID_DIM

    with pytest.raises(SovereignKernelError) as exc_flat:
        bridge.batch_cosine([1.0, 2.0], [1.0, 2.0, 3.0])
    assert exc_flat.value.code == FP_MOJO_ERR_INVALID_DIM

    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(SovereignKernelError) as exc_q:
            bridge.batch_cosine([bad, 1.0], [[1.0, 0.0]])
        assert exc_q.value.code == FP_MOJO_ERR_INVALID_ARG

        with pytest.raises(SovereignKernelError) as exc_c:
            bridge.batch_cosine([1.0, 0.0], [[1.0, bad]])
        assert exc_c.value.code == FP_MOJO_ERR_INVALID_ARG


def test_ppr_step_exact_math_dangling_mass_and_convergence(tmp_path: Path) -> None:
    bridge = _ref_bridge(tmp_path)
    # 3-node graph: 0 -> 1 (0.5), 0 -> 2 (0.5), 1 -> 2 (1.0), 2 is dangling
    row_ptr = (0, 2, 3, 3)
    col_idx = (1, 2, 2)
    weights = (0.5, 0.5, 1.0)
    rank_in = (1.0, 0.0, 0.0)
    teleport = (1.0, 0.0, 0.0)
    alpha = 0.85

    step1 = bridge.ppr_step(3, row_ptr, col_idx, weights, rank_in, teleport, alpha=alpha)
    assert isinstance(step1, PPRStepResult)
    _assert_python_ref_receipt(step1.receipt, "ppr_step")
    expected_r = (0.15, 0.425, 0.425)
    expected_l1 = abs(0.15 - 1.0) + abs(0.425 - 0.0) + abs(0.425 - 0.0)
    for got, exp in zip(step1.rank_out, expected_r):
        assert math.isclose(got, exp, rel_tol=1e-12, abs_tol=1e-12)
    assert math.isclose(step1.l1_delta, expected_l1, rel_tol=1e-12, abs_tol=1e-12)

    # Multi-step dangling mass conservation and convergence
    rank = (1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0)
    tp = (0.5, 0.25, 0.25)
    prev_l1 = math.inf
    for _ in range(30):
        res = bridge.ppr_step(3, row_ptr, col_idx, weights, rank, tp, alpha=alpha)
        assert math.isclose(sum(res.rank_out), 1.0, rel_tol=1e-12, abs_tol=1e-12)
        assert res.l1_delta <= prev_l1 + 1e-12
        prev_l1 = res.l1_delta
        rank = res.rank_out
    assert prev_l1 < 1e-6

    empty = bridge.ppr_step(0, (0,), (), (), (), (), alpha=0.85)
    assert empty.rank_out == ()
    assert empty.l1_delta == 0.0


def test_ppr_step_error_validation(tmp_path: Path) -> None:
    bridge = _ref_bridge(tmp_path)
    base_kwargs: dict[str, Any] = {
        "num_nodes": 2,
        "row_ptr": (0, 1, 1),
        "col_idx": (1,),
        "weights": (1.0,),
        "rank_in": (0.5, 0.5),
        "teleport": (0.5, 0.5),
        "alpha": 0.85,
    }

    for bad_alpha in (-0.01, 1.01, math.nan, math.inf):
        with pytest.raises(SovereignKernelError) as exc:
            bridge.ppr_step(**{**base_kwargs, "alpha": bad_alpha})
        assert exc.value.code == FP_MOJO_ERR_INVALID_ARG

    # Non-monotonic row_ptr
    with pytest.raises(SovereignKernelError) as exc_mono:
        bridge.ppr_step(**{**base_kwargs, "row_ptr": (0, 1, 0)})
    assert exc_mono.value.code == FP_MOJO_ERR_INVALID_ARG

    # Out-of-range col_idx
    with pytest.raises(SovereignKernelError) as exc_col:
        bridge.ppr_step(**{**base_kwargs, "col_idx": (2,)})
    assert exc_col.value.code == FP_MOJO_ERR_INVALID_ARG

    # Non-zero row_ptr[0]
    with pytest.raises(SovereignKernelError) as exc_rp0:
        bridge.ppr_step(**{**base_kwargs, "row_ptr": (1, 1, 1)})
    assert exc_rp0.value.code == FP_MOJO_ERR_INVALID_ARG

    # NaN / Inf values
    with pytest.raises(SovereignKernelError) as exc_w:
        bridge.ppr_step(**{**base_kwargs, "weights": (math.nan,)})
    assert exc_w.value.code == FP_MOJO_ERR_INVALID_ARG

    with pytest.raises(SovereignKernelError) as exc_r:
        bridge.ppr_step(**{**base_kwargs, "rank_in": (math.inf, 0.0)})
    assert exc_r.value.code == FP_MOJO_ERR_INVALID_ARG

    with pytest.raises(SovereignKernelError) as exc_t:
        bridge.ppr_step(**{**base_kwargs, "teleport": (0.5, math.nan)})
    assert exc_t.value.code == FP_MOJO_ERR_INVALID_ARG

    with pytest.raises(SovereignKernelError) as exc_neg:
        bridge.ppr_step(-1, (0,), (), (), (), ())
    assert exc_neg.value.code == FP_MOJO_ERR_INVALID_DIM


def test_frame_prehash_canonical_vectors(tmp_path: Path) -> None:
    bridge = _ref_bridge(tmp_path)

    res_empty = bridge.frame_prehash(b"")
    assert isinstance(res_empty, FramePrehashResult)
    _assert_python_ref_receipt(res_empty.receipt, "frame_prehash")
    assert res_empty.fnv1a64 == 0xCBF29CE484222325
    assert res_empty.sha256_bytes == hashlib.sha256(b"").digest()
    assert res_empty.sha256_hex == hashlib.sha256(b"").hexdigest()

    res_abc = bridge.frame_prehash(b"abc")
    assert res_abc.fnv1a64 == 0xE71FA2190541574B
    assert res_abc.sha256_bytes == hashlib.sha256(b"abc").digest()
    assert res_abc.sha256_hex == hashlib.sha256(b"abc").hexdigest()

    binary_payload = bytes(range(256))
    res_bin = bridge.frame_prehash(memoryview(binary_payload))
    assert res_bin.fnv1a64 == _ref_fnv1a64(binary_payload)
    assert res_bin.sha256_bytes == hashlib.sha256(binary_payload).digest()
    assert res_bin.sha256_hex == hashlib.sha256(binary_payload).hexdigest()


def test_batch_brier_evalue_math_clamping_and_martingale(tmp_path: Path) -> None:
    bridge = _ref_bridge(tmp_path)

    # Empty input
    empty = bridge.batch_brier_evalue([], [])
    assert isinstance(empty, BatchBrierEValueResult)
    _assert_python_ref_receipt(empty.receipt, "batch_brier_evalue")
    assert empty.brier_scores == ()
    assert empty.evalues == ()
    assert empty.mean_brier == 0.0
    assert empty.log_evalue_sum == 0.0

    # Default baseline 0.5
    res_def = bridge.batch_brier_evalue([0.8, 0.2], [1.0, 0.0])
    assert math.isclose(res_def.brier_scores[0], 0.04, abs_tol=1e-12)
    assert math.isclose(res_def.brier_scores[1], 0.04, abs_tol=1e-12)
    assert math.isclose(res_def.evalues[0], 1.6, abs_tol=1e-12)
    assert math.isclose(res_def.evalues[1], 1.6, abs_tol=1e-12)
    assert math.isclose(res_def.mean_brier, 0.04, abs_tol=1e-12)
    assert math.isclose(res_def.log_evalue_sum, 2.0 * math.log(1.6), abs_tol=1e-12)

    # Custom baseline
    res_cust = bridge.batch_brier_evalue([0.9, 0.3], [1.0, 0.0], baseline_probs=[0.6, 0.2])
    assert math.isclose(res_cust.evalues[0], 0.9 / 0.6, abs_tol=1e-12)
    assert math.isclose(res_cust.evalues[1], 0.7 / 0.8, abs_tol=1e-12)

    # Clamping at [1e-6, 1 - 1e-6]
    clamped = bridge.batch_brier_evalue([0.0, 1.0], [1.0, 0.0], baseline_probs=[0.0, 1.0])
    assert all(math.isfinite(x) for x in clamped.brier_scores)
    assert all(math.isfinite(x) and x > 0.0 for x in clamped.evalues)
    assert math.isclose(clamped.evalues[0], 1.0, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(clamped.evalues[1], 1.0, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isfinite(clamped.log_evalue_sum)

    # Martingale property: E_{y ~ q}[e_i(y)] == 1.0
    for p, q in ((0.73, 0.41), (0.12, 0.65), (0.99, 0.02)):
        e_hit = bridge.batch_brier_evalue([p], [1.0], baseline_probs=[q]).evalues[0]
        e_miss = bridge.batch_brier_evalue([p], [0.0], baseline_probs=[q]).evalues[0]
        expected_val = q * e_hit + (1.0 - q) * e_miss
        assert math.isclose(expected_val, 1.0, rel_tol=1e-12, abs_tol=1e-12)

    # Error validation
    with pytest.raises(SovereignKernelError) as exc_len:
        bridge.batch_brier_evalue([0.5, 0.5], [1.0])
    assert exc_len.value.code == FP_MOJO_ERR_INVALID_ARG

    with pytest.raises(SovereignKernelError) as exc_blen:
        bridge.batch_brier_evalue([0.5], [1.0], baseline_probs=[0.4, 0.6])
    assert exc_blen.value.code == FP_MOJO_ERR_INVALID_ARG

    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(SovereignKernelError) as exc_nan:
            bridge.batch_brier_evalue([bad], [1.0])
        assert exc_nan.value.code == FP_MOJO_ERR_INVALID_ARG


def test_scan_secrets_token_estimate_and_jargon_density(tmp_path: Path) -> None:
    bridge = _ref_bridge(tmp_path)

    # scan_secrets
    s_empty = bridge.scan_secrets(b"")
    assert isinstance(s_empty, ScanSecretsResult)
    _assert_python_ref_receipt(s_empty.receipt, "scan_secrets")
    assert s_empty.hits == 0
    assert bridge.scan_secrets(b"normal log line without sensitive markers").hits == 0

    for marker in _ALL_SYN_MARKERS:
        payload = b"prefix " + marker + b"demo_suffix"
        assert bridge.scan_secrets(payload).hits == 1

    multi = b" | ".join(
        [
            _SYN_KEY_PREFIX_SK + b"demo",
            _SYN_KEY_PREFIX_AKIA + b"_DEMO",
            _SYN_KEY_PREFIX_PEM + b" DEMO",
            _SYN_KEY_PREFIX_GHP + b"demo",
            _SYN_KEY_PREFIX_AIZA + b"Demo",
            _SYN_KEY_PREFIX_XOXB + b"demo",
            _SYN_KEY_PREFIX_JWT + b"abc",
        ]
    )
    assert bridge.scan_secrets(multi).hits == 7

    # token_estimate
    t_empty = bridge.token_estimate(b"")
    assert isinstance(t_empty, TokenEstimateResult)
    _assert_python_ref_receipt(t_empty.receipt, "token_estimate")
    assert t_empty.tokens == 0
    sample_ws = b"a b c d e"
    assert bridge.token_estimate(sample_ws).tokens == max((len(sample_ws) + 3) // 4, 4 + 1)
    sample_dense = b"x" * 40
    assert bridge.token_estimate(sample_dense).tokens == 10
    lengths = [b"a", b"hello world", b"hello world " * 5, b"hello world " * 20]
    counts = [bridge.token_estimate(buf).tokens for buf in lengths]
    assert counts == sorted(counts)
    assert counts[0] < counts[-1]

    # jargon_density
    j_empty = bridge.jargon_density(b"")
    assert isinstance(j_empty, JargonDensityResult)
    _assert_python_ref_receipt(j_empty.receipt, "jargon_density")
    assert j_empty.density_bps == 0
    prose = b"This is plain readable prose with no structural punctuation."
    prose_bps = bridge.jargon_density(prose).density_bps
    assert prose_bps == 0
    exact_buf = b"a_b:c/d[e{"
    assert bridge.jargon_density(exact_buf).density_bps == 5000
    code_json = b'{"a_b": [1, 2], "path": "x/y/z", "k_v": {"m": 3}}'
    code_bps = bridge.jargon_density(code_json).density_bps
    assert code_bps > prose_bps
    assert 0 <= code_bps <= 10000
    all_sym_bps = bridge.jargon_density(b"_:/[{" * 10).density_bps
    assert all_sym_bps == 10000


# ---------------------------------------------------------------------------
# 3. Real in-process ctypes C-ABI adapter tests
# ---------------------------------------------------------------------------


def test_cabi_v1_round_trip_matches_python_ref(tmp_path: Path) -> None:
    cabi = InProcessSovereignCABI()
    bridge = SovereignKernelBridge(cdll=cabi)
    ref = _ref_bridge(tmp_path)

    probe = bridge.probe_environment()
    assert probe.active_engine == "mojo_cabi"
    assert probe.loaded_abi_version == SOVEREIGN_KERNEL_ABI_VERSION
    assert probe.capabilities_mask == CAP_ALL_V1
    assert probe.fallback_reason == "injected_test_double_not_native_cdll"

    # 1. batch_cosine
    q = (1.0, 2.0, 3.0)
    corp = ((1.0, 2.0, 3.0), (0.0, 1.0, 0.0), (-1.0, -2.0, -3.0), (0.0, 0.0, 0.0))
    got_cos = bridge.batch_cosine(q, corp)
    ref_cos = ref.batch_cosine(q, corp)
    assert got_cos.receipt.engine == "mojo_cabi"
    assert got_cos.receipt.hardware_accelerated is False
    assert got_cos.receipt.native_cdll_verified is False
    assert got_cos.receipt.fallback_reason == "injected_test_double_not_native_cdll"
    for a, b in zip(got_cos.scores, ref_cos.scores):
        assert math.isclose(a, b, rel_tol=1e-5, abs_tol=1e-6)

    # 2. ppr_step
    got_ppr = bridge.ppr_step(3, (0, 2, 3, 3), (1, 2, 2), (0.5, 0.5, 1.0), (1.0, 0.0, 0.0), (1.0, 0.0, 0.0), alpha=0.85)
    ref_ppr = ref.ppr_step(3, (0, 2, 3, 3), (1, 2, 2), (0.5, 0.5, 1.0), (1.0, 0.0, 0.0), (1.0, 0.0, 0.0), alpha=0.85)
    assert got_ppr.receipt.engine == "mojo_cabi"
    assert got_ppr.receipt.hardware_accelerated is False
    assert got_ppr.receipt.native_cdll_verified is False
    assert got_ppr.receipt.fallback_reason == "injected_test_double_not_native_cdll"
    for a, b in zip(got_ppr.rank_out, ref_ppr.rank_out):
        assert math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-12)
    assert math.isclose(got_ppr.l1_delta, ref_ppr.l1_delta, rel_tol=1e-12, abs_tol=1e-12)

    # 3. frame_prehash
    prehash_in = b"fractalpus frame payload"
    got_hash = bridge.frame_prehash(prehash_in)
    ref_hash = ref.frame_prehash(prehash_in)
    assert got_hash.receipt.engine == "mojo_cabi"
    assert got_hash.receipt.hardware_accelerated is False
    assert got_hash.receipt.native_cdll_verified is False
    assert got_hash.receipt.fallback_reason == "injected_test_double_not_native_cdll"
    assert got_hash.fnv1a64 == ref_hash.fnv1a64
    assert got_hash.sha256_bytes == ref_hash.sha256_bytes
    assert got_hash.sha256_hex == ref_hash.sha256_hex

    # 4. batch_brier_evalue (both default and custom baseline)
    for baseline in (None, (0.3, 0.7)):
        got_be = bridge.batch_brier_evalue((0.8, 0.25), (1.0, 0.0), baseline_probs=baseline)
        ref_be = ref.batch_brier_evalue((0.8, 0.25), (1.0, 0.0), baseline_probs=baseline)
        assert got_be.receipt.engine == "mojo_cabi"
        assert got_be.receipt.hardware_accelerated is False
        assert got_be.receipt.native_cdll_verified is False
        assert got_be.receipt.fallback_reason == "injected_test_double_not_native_cdll"
        for a, b in zip(got_be.brier_scores, ref_be.brier_scores):
            assert math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-12)
        for a, b in zip(got_be.evalues, ref_be.evalues):
            assert math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-12)
        assert math.isclose(got_be.mean_brier, ref_be.mean_brier, rel_tol=1e-12, abs_tol=1e-12)
        assert math.isclose(got_be.log_evalue_sum, ref_be.log_evalue_sum, rel_tol=1e-12, abs_tol=1e-12)

    # 5. scan_secrets
    sec_buf = b"x " + _SYN_KEY_PREFIX_SK + b"demo " + _SYN_KEY_PREFIX_JWT + b"tok"
    got_sec = bridge.scan_secrets(sec_buf)
    ref_sec = ref.scan_secrets(sec_buf)
    assert got_sec.receipt.engine == "mojo_cabi"
    assert got_sec.receipt.hardware_accelerated is False
    assert got_sec.receipt.native_cdll_verified is False
    assert got_sec.receipt.fallback_reason == "injected_test_double_not_native_cdll"
    assert got_sec.hits == ref_sec.hits == 2

    # 6. token_estimate
    tok_buf = b"one two three four five six"
    got_tok = bridge.token_estimate(tok_buf)
    ref_tok = ref.token_estimate(tok_buf)
    assert got_tok.receipt.engine == "mojo_cabi"
    assert got_tok.receipt.hardware_accelerated is False
    assert got_tok.receipt.native_cdll_verified is False
    assert got_tok.receipt.fallback_reason == "injected_test_double_not_native_cdll"
    assert got_tok.tokens == ref_tok.tokens

    # 7. jargon_density
    jar_buf = b'{"fn_name": "a/b[0]"}'
    got_jar = bridge.jargon_density(jar_buf)
    ref_jar = ref.jargon_density(jar_buf)
    assert got_jar.receipt.engine == "mojo_cabi"
    assert got_jar.receipt.hardware_accelerated is False
    assert got_jar.receipt.native_cdll_verified is False
    assert got_jar.receipt.fallback_reason == "injected_test_double_not_native_cdll"
    assert got_jar.density_bps == ref_jar.density_bps

    # Confirm every single C-ABI symbol was genuinely invoked.
    for sym in REQUIRED_CABI_SYMBOLS:
        assert cabi.call_counts[sym] >= 1, f"Symbol {sym} was never called"


def test_cabi_abi_version_mismatch_fails_closed() -> None:
    cabi = InProcessSovereignCABI(abi_version=99)
    bridge = SovereignKernelBridge(cdll=cabi)
    probe = bridge.probe_environment()
    assert probe.active_engine == "python_ref"
    assert probe.fallback_reason and "99" in probe.fallback_reason
    res = bridge.frame_prehash(b"abc")
    _assert_python_ref_receipt(res.receipt, "frame_prehash")
    assert cabi.call_counts["fp_mojo_frame_prehash"] == 0


def test_cabi_missing_symbol_fails_closed() -> None:
    cabi = InProcessSovereignCABI(missing_symbols={"fp_mojo_ppr_step_f64"})
    bridge = SovereignKernelBridge(cdll=cabi)
    probe = bridge.probe_environment()
    assert probe.active_engine == "python_ref"
    assert probe.fallback_reason and "fp_mojo_ppr_step_f64" in probe.fallback_reason
    res = bridge.scan_secrets(b"hello")
    _assert_python_ref_receipt(res.receipt, "scan_secrets")


def test_cabi_missing_capability_bit_fails_closed_per_kernel() -> None:
    # Missing only CAP_FRAME_PREHASH
    cabi = InProcessSovereignCABI(capabilities_mask=CAP_ALL_V1 & ~CAP_FRAME_PREHASH)
    bridge = SovereignKernelBridge(cdll=cabi)
    assert bridge.probe_environment().active_engine == "mojo_cabi"

    prehash_res = bridge.frame_prehash(b"abc")
    _assert_python_ref_receipt(prehash_res.receipt, "frame_prehash")
    assert cabi.call_counts["fp_mojo_frame_prehash"] == 0
    assert prehash_res.fnv1a64 == 0xE71FA2190541574B

    # Other capability-enabled kernel still runs on mojo_cabi (injected double -> not hw accel)
    tok_res = bridge.token_estimate(b"hello world")
    assert tok_res.receipt.engine == "mojo_cabi"
    assert tok_res.receipt.hardware_accelerated is False
    assert tok_res.receipt.native_cdll_verified is False
    assert tok_res.receipt.fallback_reason == "injected_test_double_not_native_cdll"
    assert cabi.call_counts["fp_mojo_simd_token_estimate"] == 1

    # Mask 0x00 falls back for every kernel
    zero_cabi = InProcessSovereignCABI(capabilities_mask=0x00)
    zero_bridge = SovereignKernelBridge(cdll=zero_cabi)
    _assert_python_ref_receipt(zero_bridge.scan_secrets(b"abc").receipt, "scan_secrets")
    assert zero_cabi.call_counts["fp_mojo_simd_scan_secrets"] == 0


def test_cabi_nonzero_rc_strict_vs_nonstrict() -> None:
    cabi_strict = InProcessSovereignCABI(
        forced_rc={"fp_mojo_simd_scan_secrets": FP_MOJO_ERR_INVALID_ARG}
    )
    strict_bridge = SovereignKernelBridge(cdll=cabi_strict, strict_cabi_errors=True)
    with pytest.raises(SovereignKernelError) as exc:
        strict_bridge.scan_secrets(b"test")
    assert exc.value.code == FP_MOJO_ERR_INVALID_ARG
    assert cabi_strict.call_counts["fp_mojo_simd_scan_secrets"] == 1

    cabi_lax = InProcessSovereignCABI(
        forced_rc={"fp_mojo_simd_scan_secrets": FP_MOJO_ERR_INVALID_ARG}
    )
    lax_bridge = SovereignKernelBridge(cdll=cabi_lax, strict_cabi_errors=False)
    res = lax_bridge.scan_secrets(_SYN_KEY_PREFIX_SK + b"demo")
    _assert_python_ref_receipt(res.receipt, "scan_secrets")
    assert res.hits == 1
    assert cabi_lax.call_counts["fp_mojo_simd_scan_secrets"] == 1


def test_cabi_rc_zero_with_nonzero_out_err_strict_vs_nonstrict() -> None:
    cabi_strict = InProcessSovereignCABI(
        forced_out_err_only={"fp_mojo_simd_jargon_density": FP_MOJO_ERR_NULL_DATA}
    )
    strict_bridge = SovereignKernelBridge(cdll=cabi_strict, strict_cabi_errors=True)
    with pytest.raises(SovereignKernelError) as exc:
        strict_bridge.jargon_density(b"a_b")
    assert exc.value.code == FP_MOJO_ERR_NULL_DATA
    assert cabi_strict.call_counts["fp_mojo_simd_jargon_density"] == 1

    cabi_lax = InProcessSovereignCABI(
        forced_out_err_only={"fp_mojo_simd_jargon_density": FP_MOJO_ERR_NULL_DATA}
    )
    lax_bridge = SovereignKernelBridge(cdll=cabi_lax, strict_cabi_errors=False)
    res = lax_bridge.jargon_density(b"a_b:c/d[e{")
    _assert_python_ref_receipt(res.receipt, "jargon_density")
    assert res.density_bps == 5000
    assert cabi_lax.call_counts["fp_mojo_simd_jargon_density"] == 1


# ---------------------------------------------------------------------------
# 4. blood_native honesty tests
# ---------------------------------------------------------------------------


def test_blood_native_verified_runner_honesty(tmp_path: Path) -> None:
    seen_ops: list[str] = []

    def blood_runner(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        seen_ops.append(operation)
        if operation == "scan_secrets":
            assert "data" in payload
            return {"hits": 3}
        if operation == "token_estimate":
            assert "data" in payload
            return {"tokens": 42}
        if operation == "jargon_density":
            assert "data" in payload
            return {"density_bps": 2500}
        if operation == "batch_cosine":
            assert payload["dim"] == 2 and payload["num_vecs"] == 1
            return {"scores": [0.75]}
        if operation == "ppr_step":
            assert payload["num_nodes"] == 2
            return {"rank_out": [0.6, 0.4], "l1_delta": 0.2}
        if operation == "frame_prehash":
            raw = payload["data"]
            return {"fnv1a64": _ref_fnv1a64(raw), "sha256_bytes": hashlib.sha256(raw).digest()}
        if operation == "batch_brier_evalue":
            return {
                "brier_scores": [0.04],
                "evalues": [1.6],
                "mean_brier": 0.04,
                "log_evalue_sum": math.log(1.6),
            }
        raise AssertionError(f"Unexpected op: {operation}")

    bridge = SovereignKernelBridge(
        library_path=tmp_path / "missing_lib.so",
        blood_runner=blood_runner,
    )
    probe = bridge.probe_environment()
    assert probe.active_engine == "blood_native"
    assert isinstance(probe.fallback_reason, str) and probe.fallback_reason.strip()

    checks = [
        (bridge.scan_secrets(b"x"), "scan_secrets"),
        (bridge.token_estimate(b"x"), "token_estimate"),
        (bridge.jargon_density(b"x"), "jargon_density"),
        (bridge.batch_cosine([1.0, 0.0], [[0.75, 0.0]]), "batch_cosine"),
        (bridge.ppr_step(2, [0, 1, 1], [1], [1.0], [0.5, 0.5], [0.5, 0.5]), "ppr_step"),
        (bridge.frame_prehash(b"abc"), "frame_prehash"),
        (bridge.batch_brier_evalue([0.8], [1.0]), "batch_brier_evalue"),
    ]
    for result, op in checks:
        assert result.receipt.engine == "blood_native"
        assert result.receipt.hardware_accelerated is False
        assert isinstance(result.receipt.fallback_reason, str) and result.receipt.fallback_reason.strip()
        assert result.receipt.operation == op

    assert set(seen_ops) == {
        "scan_secrets",
        "token_estimate",
        "jargon_density",
        "batch_cosine",
        "ppr_step",
        "frame_prehash",
        "batch_brier_evalue",
    }


def test_blood_native_failing_runner_falls_back_to_python_ref(tmp_path: Path) -> None:
    def failing_runner(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError(f"blood backend unavailable for {operation}")

    bridge = SovereignKernelBridge(
        library_path=tmp_path / "missing_lib.so",
        blood_runner=failing_runner,
    )
    res = bridge.frame_prehash(b"abc")
    _assert_python_ref_receipt(res.receipt, "frame_prehash")
    assert res.fnv1a64 == 0xE71FA2190541574B
    assert res.sha256_bytes == hashlib.sha256(b"abc").digest()

    sec = bridge.scan_secrets(_SYN_KEY_PREFIX_GHP + b"demo")
    _assert_python_ref_receipt(sec.receipt, "scan_secrets")
    assert sec.hits == 1


def test_injected_double_with_existing_file_path_is_never_hw_accelerated(tmp_path: Path) -> None:
    fake_lib = tmp_path / "libfp_mojo_kernel.so"
    fake_lib.write_bytes(b"not-a-real-shared-library")
    cabi = InProcessSovereignCABI()
    bridge = SovereignKernelBridge(library_path=fake_lib, cdll=cabi)

    probe = bridge.probe_environment()
    assert probe.active_engine == "mojo_cabi"
    assert probe.fallback_reason == "injected_test_double_not_native_cdll"

    res = bridge.token_estimate(b"hello world")
    assert res.receipt.engine == "mojo_cabi"
    assert res.receipt.hardware_accelerated is False
    assert res.receipt.native_cdll_verified is False
    assert res.receipt.fallback_reason == "injected_test_double_not_native_cdll"


def test_cabi_nonstrict_failure_tries_blood_native_before_python_ref() -> None:
    seen_ops: list[str] = []

    def blood_runner(operation: str, payload: dict[str, Any]) -> Any:
        seen_ops.append(operation)
        if operation == "scan_secrets":
            return {"hits": 7}
        if operation == "batch_cosine":
            return {"scores": [0.42]}
        if operation == "ppr_step":
            return {"rank_out": [0.6, 0.4], "l1_delta": 0.2}
        if operation == "frame_prehash":
            raw = payload["data"]
            return {"fnv1a64": _ref_fnv1a64(raw), "sha256_bytes": hashlib.sha256(raw).digest()}
        if operation == "batch_brier_evalue":
            return {
                "brier_scores": [0.04],
                "evalues": [1.6],
                "mean_brier": 0.04,
                "log_evalue_sum": math.log(1.6),
            }
        raise AssertionError(f"Unexpected op: {operation}")

    cabi = InProcessSovereignCABI(
        forced_rc={
            "fp_mojo_simd_scan_secrets": FP_MOJO_ERR_INVALID_ARG,
            "fp_mojo_batch_cosine_f32": FP_MOJO_ERR_INVALID_ARG,
            "fp_mojo_ppr_step_f64": FP_MOJO_ERR_INVALID_ARG,
            "fp_mojo_frame_prehash": FP_MOJO_ERR_INVALID_ARG,
            "fp_mojo_batch_brier_evalue_f64": FP_MOJO_ERR_INVALID_ARG,
        }
    )
    bridge = SovereignKernelBridge(cdll=cabi, blood_runner=blood_runner, strict_cabi_errors=False)

    sec = bridge.scan_secrets(b"clean")
    assert sec.hits == 7
    assert sec.receipt.engine == "blood_native"
    assert sec.receipt.hardware_accelerated is False
    assert sec.receipt.native_cdll_verified is False
    assert sec.receipt.fallback_reason and "mojo_cabi scan_secrets failed" in sec.receipt.fallback_reason
    assert "fell back to python_ref" not in sec.receipt.fallback_reason

    cos = bridge.batch_cosine([1.0, 0.0], [[1.0, 0.0]])
    assert cos.scores == (0.42,)
    assert cos.receipt.engine == "blood_native"
    assert cos.receipt.hardware_accelerated is False
    assert cos.receipt.fallback_reason and "mojo_cabi batch_cosine failed" in cos.receipt.fallback_reason

    ppr = bridge.ppr_step(2, [0, 1, 1], [1], [1.0], [0.5, 0.5], [0.5, 0.5])
    assert ppr.rank_out == (0.6, 0.4)
    assert ppr.receipt.engine == "blood_native"
    assert ppr.receipt.hardware_accelerated is False
    assert ppr.receipt.fallback_reason and "mojo_cabi ppr_step failed" in ppr.receipt.fallback_reason

    ph = bridge.frame_prehash(b"abc")
    assert ph.receipt.engine == "blood_native"
    assert ph.receipt.hardware_accelerated is False
    assert ph.receipt.fallback_reason and "mojo_cabi frame_prehash failed" in ph.receipt.fallback_reason

    be = bridge.batch_brier_evalue([0.8], [1.0])
    assert be.receipt.engine == "blood_native"
    assert be.receipt.hardware_accelerated is False
    assert be.receipt.fallback_reason and "mojo_cabi batch_brier_evalue failed" in be.receipt.fallback_reason

    assert seen_ops == [
        "scan_secrets",
        "batch_cosine",
        "ppr_step",
        "frame_prehash",
        "batch_brier_evalue",
    ]


def test_cabi_nonstrict_exception_and_blood_failure_records_both_reasons() -> None:
    def failing_blood(operation: str, payload: dict[str, Any]) -> Any:
        raise RuntimeError(f"blood down for {operation}")

    cabi = InProcessSovereignCABI(
        forced_rc={"fp_mojo_simd_scan_secrets": FP_MOJO_ERR_INVALID_ARG}
    )
    bridge = SovereignKernelBridge(cdll=cabi, blood_runner=failing_blood, strict_cabi_errors=False)

    res = bridge.scan_secrets(_SYN_KEY_PREFIX_SK + b"demo")
    _assert_python_ref_receipt(res.receipt, "scan_secrets")
    assert res.hits == 1
    assert res.receipt.fallback_reason is not None
    assert "mojo_cabi scan_secrets failed" in res.receipt.fallback_reason
    assert "blood_runner failed for scan_secrets" in res.receipt.fallback_reason
    assert "fell back to python_ref" in res.receipt.fallback_reason


def test_ppr_invalid_inputs_rejected_before_cabi_and_identical_across_engines(tmp_path: Path) -> None:
    base_kwargs: dict[str, Any] = {
        "num_nodes": 2,
        "row_ptr": (0, 1, 1),
        "col_idx": (1,),
        "weights": (1.0,),
        "rank_in": (0.5, 0.5),
        "teleport": (0.5, 0.5),
        "alpha": 0.85,
    }
    bad_cases = [
        {"row_ptr": (1, 1, 1)},
        {"row_ptr": (0, 1, 0)},
        {"col_idx": (2,)},
        {"weights": (math.nan,)},
        {"rank_in": (math.inf, 0.0)},
        {"teleport": (0.5, math.nan)},
        {"alpha": math.inf},
    ]

    cabi = InProcessSovereignCABI()
    cabi_bridge = SovereignKernelBridge(cdll=cabi)
    blood_calls = 0

    def blood_runner(operation: str, payload: dict[str, Any]) -> Any:
        nonlocal blood_calls
        blood_calls += 1
        return {"rank_out": [0.5, 0.5], "l1_delta": 0.0}

    blood_bridge = SovereignKernelBridge(
        library_path=tmp_path / "missing.so",
        blood_runner=blood_runner,
    )
    py_bridge = _ref_bridge(tmp_path)

    for override in bad_cases:
        kwargs = {**base_kwargs, **override}
        for b in (cabi_bridge, blood_bridge, py_bridge):
            with pytest.raises(SovereignKernelError) as exc:
                b.ppr_step(**kwargs)
            assert exc.value.code == FP_MOJO_ERR_INVALID_ARG

    assert cabi.call_counts["fp_mojo_ppr_step_f64"] == 0
    assert blood_calls == 0


def test_batch_cosine_float32_underflow_parity_across_engines(tmp_path: Path) -> None:
    cabi = InProcessSovereignCABI()
    cabi_bridge = SovereignKernelBridge(cdll=cabi)
    py_bridge = _ref_bridge(tmp_path)

    seen_payloads: list[dict[str, Any]] = []

    def blood_runner(operation: str, payload: dict[str, Any]) -> Any:
        seen_payloads.append(payload)
        return {"scores": [0.0]}

    blood_bridge = SovereignKernelBridge(
        library_path=tmp_path / "missing.so",
        blood_runner=blood_runner,
    )

    py_res = py_bridge.batch_cosine([1e-50], [[1e-50]])
    cabi_res = cabi_bridge.batch_cosine([1e-50], [[1e-50]])
    blood_res = blood_bridge.batch_cosine([1e-50], [[1e-50]])

    assert py_res.scores == (0.0,)
    assert cabi_res.scores == (0.0,)
    assert blood_res.scores == (0.0,)
    assert seen_payloads[0]["query"] == (0.0,)
    assert seen_payloads[0]["corpus"] == ((0.0,),)


def test_frame_prehash_rejects_non_32_byte_memoryview_element_count(tmp_path: Path) -> None:
    payload = b"canonical frame"
    expected_digest_bytes = hashlib.sha256().digest_size
    bad_mv = memoryview(array.array("I", [0] * expected_digest_bytes))
    assert len(bad_mv) == expected_digest_bytes
    assert bad_mv.nbytes > expected_digest_bytes
    assert len(bytes(bad_mv)) == bad_mv.nbytes

    def bad_blood_runner(operation: str, data: dict[str, Any]) -> dict[str, Any]:
        return {
            "fnv1a64": _ref_fnv1a64(payload),
            "sha256_bytes": bad_mv,
        }

    bridge = SovereignKernelBridge(
        library_path=tmp_path / "missing.so",
        blood_runner=bad_blood_runner,
    )
    res = bridge.frame_prehash(payload)
    _assert_python_ref_receipt(res.receipt, "frame_prehash")
    assert res.receipt.hardware_accelerated is False
    assert res.receipt.fallback_reason is not None
    assert "32 bytes" in res.receipt.fallback_reason
    assert res.sha256_bytes == hashlib.sha256(payload).digest()
    assert res.sha256_hex == hashlib.sha256(payload).hexdigest()


# ---------------------------------------------------------------------------
# 5. Conditional sibling workspace contract check
# ---------------------------------------------------------------------------


def test_mojo_workspace_header_and_pixi_contract() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    header_path = repo_root / "fractalpus-mojo" / "include" / "sovereign_kernel_abi.h"
    pixi_path = repo_root / "fractalpus-mojo" / "pixi.toml"
    if not (header_path.is_file() and pixi_path.is_file()):
        pytest.skip("Sibling lane has not landed fractalpus-mojo/include/sovereign_kernel_abi.h and pixi.toml yet")

    header_text = header_path.read_text(encoding="utf-8")
    pixi_text = pixi_path.read_text(encoding="utf-8")

    assert pixi_text.strip(), "pixi.toml must be non-empty"
    assert "SOVEREIGN_KERNEL_ABI_VERSION" in header_text
    assert str(SOVEREIGN_KERNEL_ABI_VERSION) in header_text
    for sym in REQUIRED_CABI_SYMBOLS:
        assert sym in header_text, f"Missing symbol {sym} in sovereign_kernel_abi.h"
