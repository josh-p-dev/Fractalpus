# SovereignKernelABI v1 — SIMD Batch Cosine & CSR PPR Kernels (Mojo)
#
# Honesty-Ladder Status: ARCHITECTED_BLUEPRINT (WSL2_LINUX_MACOS_TARGET)
# Targets Linux / macOS / WSL2 via `pixi` + `mojo build --emit shared-lib`.
# Exported through `sovereign_abi.mojo` to guarantee a single C-ABI symbol table.

from math import abs, sqrt
from memory import UnsafePointer
from sys.info import simdwidthof

alias ERR_OK: Int32 = 0
alias ERR_NULL_OUT_PTR: Int32 = -1
alias ERR_NULL_DATA_PTR: Int32 = -2
alias ERR_INVALID_DIM: Int32 = -3
alias ERR_INVALID_ARG: Int32 = -4
alias ERR_BUFFER_TOO_SMALL: Int32 = -5

alias F32_SIMD_WIDTH: Int = simdwidthof[DType.float32]()
alias F64_SIMD_WIDTH: Int = simdwidthof[DType.float64]()


@always_inline
fn _write_err(out_err: UnsafePointer[Int64], out_err_len: UInt64, code: Int64):
    if out_err and out_err_len >= 1:
        out_err[0] = code


@always_inline
fn _is_finite_f64(x: Float64) -> Bool:
    """Exact IEEE-754 finiteness check: NaN fails x == x; +/-Inf fails x - x == 0.0."""
    return (x == x) and ((x - x) == 0.0)


fn batch_cosine_f32_impl(
    query: UnsafePointer[Float32],
    dim: UInt64,
    corpus: UnsafePointer[Float32],
    num_vecs: UInt64,
    out_scores: UnsafePointer[Float32],
    out_len: UInt64,
    out_err: UnsafePointer[Int64],
    out_err_len: UInt64,
) -> Int32:
    """Row-major SIMD float32 batch cosine similarity with Float64 accumulation.

    Zero-norm query or corpus rows deterministically yield 0.0f (never NaN/Inf).
    """
    if num_vecs == 0:
        _write_err(out_err, out_err_len, 0)
        return ERR_OK
    if dim == 0:
        _write_err(out_err, out_err_len, Int64(ERR_INVALID_DIM))
        return ERR_INVALID_DIM
    if not out_scores:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
    if out_len < num_vecs:
        _write_err(out_err, out_err_len, Int64(ERR_BUFFER_TOO_SMALL))
        return ERR_BUFFER_TOO_SMALL
    if not query or not corpus:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_DATA_PTR))
        return ERR_NULL_DATA_PTR

    var n_dim = Int(dim)
    var n_vecs = Int(num_vecs)

    # Compute query squared norm using SIMD float32 loads with Float64 reduction.
    var q_norm_sq: Float64 = 0.0
    var qi: Int = 0
    while qi + F32_SIMD_WIDTH <= n_dim:
        var qv = query.load[width=F32_SIMD_WIDTH](qi).cast[DType.float64]()
        q_norm_sq += (qv * qv).reduce_add()
        qi += F32_SIMD_WIDTH
    while qi < n_dim:
        var qf = Float64(query[qi])
        q_norm_sq += qf * qf
        qi += 1

    if not _is_finite_f64(q_norm_sq) or q_norm_sq <= 0.0:
        for r in range(n_vecs):
            out_scores[r] = Float32(0.0)
        _write_err(out_err, out_err_len, 0)
        return ERR_OK

    var q_norm = sqrt(q_norm_sq)

    for r in range(n_vecs):
        var row_off = r * n_dim
        var dot: Float64 = 0.0
        var r_norm_sq: Float64 = 0.0
        var j: Int = 0
        while j + F32_SIMD_WIDTH <= n_dim:
            var qv = query.load[width=F32_SIMD_WIDTH](j).cast[DType.float64]()
            var rv = corpus.load[width=F32_SIMD_WIDTH](row_off + j).cast[DType.float64]()
            dot += (qv * rv).reduce_add()
            r_norm_sq += (rv * rv).reduce_add()
            j += F32_SIMD_WIDTH
        while j < n_dim:
            var qf = Float64(query[j])
            var rf = Float64(corpus[row_off + j])
            dot += qf * rf
            r_norm_sq += rf * rf
            j += 1

        if (
            _is_finite_f64(dot)
            and _is_finite_f64(r_norm_sq)
            and r_norm_sq > 0.0
        ):
            var denom = q_norm * sqrt(r_norm_sq)
            if _is_finite_f64(denom) and denom > 0.0:
                var score = dot / denom
                if _is_finite_f64(score):
                    out_scores[r] = Float32(score)
                else:
                    out_scores[r] = Float32(0.0)
            else:
                out_scores[r] = Float32(0.0)
        else:
            out_scores[r] = Float32(0.0)

    _write_err(out_err, out_err_len, 0)
    return ERR_OK


fn ppr_step_f64_impl(
    num_nodes: UInt64,
    row_ptr: UnsafePointer[UInt64],
    row_ptr_len: UInt64,
    col_idx: UnsafePointer[UInt64],
    col_idx_len: UInt64,
    weights: UnsafePointer[Float64],
    weights_len: UInt64,
    rank_in: UnsafePointer[Float64],
    rank_in_len: UInt64,
    teleport: UnsafePointer[Float64],
    teleport_len: UInt64,
    alpha: Float64,
    rank_out: UnsafePointer[Float64],
    rank_out_len: UInt64,
    out_l1_delta: UnsafePointer[Float64],
    out_l1_len: UInt64,
    out_err: UnsafePointer[Int64],
    out_err_len: UInt64,
) -> Int32:
    """Single CSR out-edge Personalized PageRank push iteration in Float64."""
    if not out_l1_delta:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
    if out_l1_len < 1:
        _write_err(out_err, out_err_len, Int64(ERR_BUFFER_TOO_SMALL))
        return ERR_BUFFER_TOO_SMALL
    if not _is_finite_f64(alpha) or alpha < 0.0 or alpha > 1.0:
        _write_err(out_err, out_err_len, Int64(ERR_INVALID_ARG))
        return ERR_INVALID_ARG
    if num_nodes == 0:
        out_l1_delta[0] = 0.0
        _write_err(out_err, out_err_len, 0)
        return ERR_OK
    if not rank_out:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
    if rank_out_len < num_nodes:
        _write_err(out_err, out_err_len, Int64(ERR_BUFFER_TOO_SMALL))
        return ERR_BUFFER_TOO_SMALL
    if not row_ptr or not rank_in or not teleport:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_DATA_PTR))
        return ERR_NULL_DATA_PTR
    if (
        row_ptr_len < num_nodes + 1
        or rank_in_len < num_nodes
        or teleport_len < num_nodes
    ):
        _write_err(out_err, out_err_len, Int64(ERR_INVALID_ARG))
        return ERR_INVALID_ARG

    var n_nodes = Int(num_nodes)

    # Validate row_ptr[0] == 0 and monotonicity before reading edge arrays or mutating outputs.
    if row_ptr[0] != 0:
        _write_err(out_err, out_err_len, Int64(ERR_INVALID_ARG))
        return ERR_INVALID_ARG
    for u in range(n_nodes):
        if row_ptr[u] > row_ptr[u + 1]:
            _write_err(out_err, out_err_len, Int64(ERR_INVALID_ARG))
            return ERR_INVALID_ARG

    var total_edges = row_ptr[n_nodes]
    if total_edges > col_idx_len or total_edges > weights_len:
        _write_err(out_err, out_err_len, Int64(ERR_INVALID_ARG))
        return ERR_INVALID_ARG
    if total_edges > 0 and (not col_idx or not weights):
        _write_err(out_err, out_err_len, Int64(ERR_NULL_DATA_PTR))
        return ERR_NULL_DATA_PTR

    var e_end = Int(total_edges)
    for e in range(0, e_end):
        if col_idx[e] >= num_nodes or not _is_finite_f64(weights[e]):
            _write_err(out_err, out_err_len, Int64(ERR_INVALID_ARG))
            return ERR_INVALID_ARG

    for u in range(n_nodes):
        if not _is_finite_f64(rank_in[u]) or not _is_finite_f64(teleport[u]):
            _write_err(out_err, out_err_len, Int64(ERR_INVALID_ARG))
            return ERR_INVALID_ARG

    # Zero rank_out via SIMD.
    var zero_vec = SIMD[DType.float64, F64_SIMD_WIDTH](0.0)
    var i: Int = 0
    while i + F64_SIMD_WIDTH <= n_nodes:
        rank_out.store[width=F64_SIMD_WIDTH](i, zero_vec)
        i += F64_SIMD_WIDTH
    while i < n_nodes:
        rank_out[i] = 0.0
        i += 1

    # Out-edge CSR push.
    var dangling_mass: Float64 = 0.0
    for u in range(n_nodes):
        var start = Int(row_ptr[u])
        var end = Int(row_ptr[u + 1])
        if start == end:
            dangling_mass += rank_in[u]
        else:
            var scaled = alpha * rank_in[u]
            for e in range(start, end):
                var dst = Int(col_idx[e])
                rank_out[dst] += scaled * weights[e]

    # Teleport + dangling redistribution via SIMD.
    var base = (1.0 - alpha) + alpha * dangling_mass
    var base_vec = SIMD[DType.float64, F64_SIMD_WIDTH](base)
    var j: Int = 0
    while j + F64_SIMD_WIDTH <= n_nodes:
        var cur = rank_out.load[width=F64_SIMD_WIDTH](j)
        var tel = teleport.load[width=F64_SIMD_WIDTH](j)
        rank_out.store[width=F64_SIMD_WIDTH](j, cur + base_vec * tel)
        j += F64_SIMD_WIDTH
    while j < n_nodes:
        rank_out[j] += base * teleport[j]
        j += 1

    # L1 delta via SIMD.
    var l1_acc = SIMD[DType.float64, F64_SIMD_WIDTH](0.0)
    var k: Int = 0
    while k + F64_SIMD_WIDTH <= n_nodes:
        var r_out_v = rank_out.load[width=F64_SIMD_WIDTH](k)
        var r_in_v = rank_in.load[width=F64_SIMD_WIDTH](k)
        l1_acc += abs(r_out_v - r_in_v)
        k += F64_SIMD_WIDTH
    var l1_delta: Float64 = l1_acc.reduce_add()
    while k < n_nodes:
        l1_delta += abs(rank_out[k] - rank_in[k])
        k += 1

    out_l1_delta[0] = l1_delta
    _write_err(out_err, out_err_len, 0)
    return ERR_OK
