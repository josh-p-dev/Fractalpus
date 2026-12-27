# SovereignKernelABI v1 — Unified Mojo C-ABI Shared-Library Entry Module
#
# Honesty-Ladder Status: ARCHITECTED_BLUEPRINT (WSL2_LINUX_MACOS_TARGET)
# Targets Linux / macOS / WSL2 via `pixi` + `mojo build --emit shared-lib`.
# Exports all 9 C-ABI symbols specified in `include/sovereign_kernel_abi.h`
# using Blood `[T]` slice-pair conventions: each slice is passed as (ptr, len).

from math import log
from memory import UnsafePointer
from sys.info import simdwidthof
from utils import InlineArray

from simd_ppr_cosine import (
    ERR_BUFFER_TOO_SMALL,
    ERR_INVALID_ARG,
    ERR_NULL_DATA_PTR,
    ERR_NULL_OUT_PTR,
    ERR_OK,
    _is_finite_f64,
    _write_err,
    batch_cosine_f32_impl,
    ppr_step_f64_impl,
)

alias SOVEREIGN_KERNEL_ABI_VERSION: UInt32 = 1

alias CAP_SIMD_SCAN_SECRETS: UInt32 = 0x01
alias CAP_SIMD_TOKEN_ESTIMATE: UInt32 = 0x02
alias CAP_SIMD_JARGON_DENSITY: UInt32 = 0x04
alias CAP_BATCH_COSINE_F32: UInt32 = 0x08
alias CAP_PPR_STEP_F64: UInt32 = 0x10
alias CAP_FRAME_PREHASH: UInt32 = 0x20
alias CAP_BATCH_BRIER_EVALUE_F64: UInt32 = 0x40
alias CAP_ALL_V1: UInt32 = 0x7F

alias U8_SIMD_WIDTH: Int = simdwidthof[DType.uint8]()

alias FNV1A_64_OFFSET: UInt64 = 0xCBF29CE484222325
alias FNV1A_64_PRIME: UInt64 = 0x00000100000001B3

alias PROB_CLAMP_MIN: Float64 = 1e-6
alias PROB_CLAMP_MAX: Float64 = 1.0 - 1e-6


@export("fp_mojo_abi_version", ABI="C")
fn fp_mojo_abi_version() -> UInt32:
    """Return SovereignKernelABI version for Blood sys_ffi / Python ctypes handshake."""
    return SOVEREIGN_KERNEL_ABI_VERSION


@export("fp_mojo_capabilities_mask", ABI="C")
fn fp_mojo_capabilities_mask() -> UInt32:
    """Return bitmask of implemented SovereignKernelABI v1 entrypoints (0x7F)."""
    return CAP_ALL_V1


@always_inline
fn _matches_prefix_bytes(data: UnsafePointer[UInt8], pos: Int, n: Int) -> Bool:
    var b0 = data[pos]
    if b0 == ord("s") and pos + 3 <= n:
        if data[pos + 1] == ord("k") and data[pos + 2] == ord("-"):
            return True
    if b0 == ord("g") and pos + 4 <= n:
        if (
            data[pos + 1] == ord("h")
            and data[pos + 2] == ord("p")
            and data[pos + 3] == ord("_")
        ):
            return True
    if b0 == ord("A") and pos + 4 <= n:
        if (
            data[pos + 1] == ord("I")
            and data[pos + 2] == ord("z")
            and data[pos + 3] == ord("a")
        ):
            return True
        if (
            data[pos + 1] == ord("K")
            and data[pos + 2] == ord("I")
            and data[pos + 3] == ord("A")
        ):
            return True
    if b0 == ord("x") and pos + 5 <= n:
        if (
            data[pos + 1] == ord("o")
            and data[pos + 2] == ord("x")
            and data[pos + 3] == ord("b")
            and data[pos + 4] == ord("-")
        ):
            return True
    if b0 == ord("-") and pos + 10 <= n:
        if (
            data[pos + 1] == ord("-")
            and data[pos + 2] == ord("-")
            and data[pos + 3] == ord("-")
            and data[pos + 4] == ord("-")
            and data[pos + 5] == ord("B")
            and data[pos + 6] == ord("E")
            and data[pos + 7] == ord("G")
            and data[pos + 8] == ord("I")
            and data[pos + 9] == ord("N")
        ):
            return True
    if b0 == ord("e") and pos + 3 <= n:
        if data[pos + 1] == ord("y") and data[pos + 2] == ord("J"):
            return True
    return False


@export("fp_mojo_simd_scan_secrets", ABI="C")
fn fp_mojo_simd_scan_secrets(
    data: UnsafePointer[UInt8],
    length: UInt64,
    out_hits: UnsafePointer[UInt64],
    out_hits_len: UInt64,
    out_err: UnsafePointer[Int64],
    out_err_len: UInt64,
) -> Int32:
    """SIMD-accelerated pre-egress scanner for high-signal credential prefixes."""
    if not out_hits:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
    if out_hits_len < 1:
        _write_err(out_err, out_err_len, Int64(ERR_BUFFER_TOO_SMALL))
        return ERR_BUFFER_TOO_SMALL
    var n = Int(length)
    if n > 0 and not data:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_DATA_PTR))
        return ERR_NULL_DATA_PTR

    var hits: UInt64 = 0
    var i: Int = 0
    var vec_s = SIMD[DType.uint8, U8_SIMD_WIDTH](ord("s"))
    var vec_g = SIMD[DType.uint8, U8_SIMD_WIDTH](ord("g"))
    var vec_a = SIMD[DType.uint8, U8_SIMD_WIDTH](ord("A"))
    var vec_x = SIMD[DType.uint8, U8_SIMD_WIDTH](ord("x"))
    var vec_dash = SIMD[DType.uint8, U8_SIMD_WIDTH](ord("-"))
    var vec_e = SIMD[DType.uint8, U8_SIMD_WIDTH](ord("e"))

    while i + U8_SIMD_WIDTH <= n:
        var chunk = data.load[width=U8_SIMD_WIDTH](i)
        var mask = (
            (chunk == vec_s)
            | (chunk == vec_g)
            | (chunk == vec_a)
            | (chunk == vec_x)
            | (chunk == vec_dash)
            | (chunk == vec_e)
        )
        if mask.reduce_or():
            for lane in range(U8_SIMD_WIDTH):
                if mask[lane]:
                    if _matches_prefix_bytes(data, i + lane, n):
                        hits += 1
        i += U8_SIMD_WIDTH

    while i < n:
        if _matches_prefix_bytes(data, i, n):
            hits += 1
        i += 1

    out_hits[0] = hits
    _write_err(out_err, out_err_len, 0)
    return ERR_OK


@export("fp_mojo_simd_token_estimate", ABI="C")
fn fp_mojo_simd_token_estimate(
    data: UnsafePointer[UInt8],
    length: UInt64,
    out_tokens: UnsafePointer[UInt64],
    out_tokens_len: UInt64,
    out_err: UnsafePointer[Int64],
    out_err_len: UInt64,
) -> Int32:
    """SIMD-accelerated fast token count estimator for pre-flight budget reservation."""
    if not out_tokens:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
    if out_tokens_len < 1:
        _write_err(out_err, out_err_len, Int64(ERR_BUFFER_TOO_SMALL))
        return ERR_BUFFER_TOO_SMALL
    var n = Int(length)
    if n > 0 and not data:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_DATA_PTR))
        return ERR_NULL_DATA_PTR
    if n == 0:
        out_tokens[0] = 0
        _write_err(out_err, out_err_len, 0)
        return ERR_OK

    var whitespace_count: UInt64 = 0
    var i: Int = 0
    var vec_sp = SIMD[DType.uint8, U8_SIMD_WIDTH](ord(" "))
    var vec_nl = SIMD[DType.uint8, U8_SIMD_WIDTH](ord("\n"))
    var vec_tab = SIMD[DType.uint8, U8_SIMD_WIDTH](ord("\t"))

    while i + U8_SIMD_WIDTH <= n:
        var chunk = data.load[width=U8_SIMD_WIDTH](i)
        var ws = (chunk == vec_sp) | (chunk == vec_nl) | (chunk == vec_tab)
        whitespace_count += UInt64(ws.cast[DType.uint8]().reduce_add())
        i += U8_SIMD_WIDTH

    while i < n:
        var b = data[i]
        if b == ord(" ") or b == ord("\n") or b == ord("\t"):
            whitespace_count += 1
        i += 1

    var byte_est: UInt64 = (length + 3) // 4
    var word_est: UInt64 = whitespace_count + 1
    out_tokens[0] = byte_est if byte_est > word_est else word_est
    _write_err(out_err, out_err_len, 0)
    return ERR_OK


@export("fp_mojo_simd_jargon_density", ABI="C")
fn fp_mojo_simd_jargon_density(
    data: UnsafePointer[UInt8],
    length: UInt64,
    out_bps: UnsafePointer[UInt64],
    out_bps_len: UInt64,
    out_err: UnsafePointer[Int64],
    out_err_len: UInt64,
) -> Int32:
    """Compute technical symbol/jargon density in basis points (0..10000) via SIMD."""
    if not out_bps:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
    if out_bps_len < 1:
        _write_err(out_err, out_err_len, Int64(ERR_BUFFER_TOO_SMALL))
        return ERR_BUFFER_TOO_SMALL
    var n = Int(length)
    if n > 0 and not data:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_DATA_PTR))
        return ERR_NULL_DATA_PTR
    if n == 0:
        out_bps[0] = 0
        _write_err(out_err, out_err_len, 0)
        return ERR_OK

    var symbol_hits: UInt64 = 0
    var i: Int = 0
    var vec_us = SIMD[DType.uint8, U8_SIMD_WIDTH](ord("_"))
    var vec_colon = SIMD[DType.uint8, U8_SIMD_WIDTH](ord(":"))
    var vec_slash = SIMD[DType.uint8, U8_SIMD_WIDTH](ord("/"))
    var vec_brack = SIMD[DType.uint8, U8_SIMD_WIDTH](ord("["))
    var vec_brace = SIMD[DType.uint8, U8_SIMD_WIDTH](ord("{"))

    while i + U8_SIMD_WIDTH <= n:
        var chunk = data.load[width=U8_SIMD_WIDTH](i)
        var sym = (
            (chunk == vec_us)
            | (chunk == vec_colon)
            | (chunk == vec_slash)
            | (chunk == vec_brack)
            | (chunk == vec_brace)
        )
        symbol_hits += UInt64(sym.cast[DType.uint8]().reduce_add())
        i += U8_SIMD_WIDTH

    while i < n:
        var b = data[i]
        if (
            b == ord("_")
            or b == ord(":")
            or b == ord("/")
            or b == ord("[")
            or b == ord("{")
        ):
            symbol_hits += 1
        i += 1

    out_bps[0] = (symbol_hits * 10000) // length
    _write_err(out_err, out_err_len, 0)
    return ERR_OK


@export("fp_mojo_batch_cosine_f32", ABI="C")
fn fp_mojo_batch_cosine_f32(
    query: UnsafePointer[Float32],
    dim: UInt64,
    corpus: UnsafePointer[Float32],
    num_vecs: UInt64,
    out_scores: UnsafePointer[Float32],
    out_len: UInt64,
    out_err: UnsafePointer[Int64],
    out_err_len: UInt64,
) -> Int32:
    """C-ABI export forwarding to SIMD batch cosine implementation."""
    return batch_cosine_f32_impl(
        query, dim, corpus, num_vecs, out_scores, out_len, out_err, out_err_len
    )


@export("fp_mojo_ppr_step_f64", ABI="C")
fn fp_mojo_ppr_step_f64(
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
    """C-ABI export forwarding to CSR out-edge Personalized PageRank step."""
    return ppr_step_f64_impl(
        num_nodes,
        row_ptr,
        row_ptr_len,
        col_idx,
        col_idx_len,
        weights,
        weights_len,
        rank_in,
        rank_in_len,
        teleport,
        teleport_len,
        alpha,
        rank_out,
        rank_out_len,
        out_l1_delta,
        out_l1_len,
        out_err,
        out_err_len,
    )


@always_inline
fn _rotr32(x: UInt32, n: UInt32) -> UInt32:
    return (x >> n) | (x << (32 - n))


@always_inline
fn _sha256_compress(
    mut state: InlineArray[UInt32, 8],
    block: InlineArray[UInt8, 64],
    k: InlineArray[UInt32, 64],
):
    """FIPS 180-4 SHA-256 single 512-bit block compression using stack buffers."""
    var w = InlineArray[UInt32, 64](fill=0)

    for i in range(16):
        var j = i * 4
        w[i] = (
            (UInt32(block[j]) << 24)
            | (UInt32(block[j + 1]) << 16)
            | (UInt32(block[j + 2]) << 8)
            | UInt32(block[j + 3])
        )

    for i in range(16, 64):
        var s0 = _rotr32(w[i - 15], 7) ^ _rotr32(w[i - 15], 18) ^ (w[i - 15] >> 3)
        var s1 = _rotr32(w[i - 2], 17) ^ _rotr32(w[i - 2], 19) ^ (w[i - 2] >> 10)
        w[i] = w[i - 16] + s0 + w[i - 7] + s1

    var a = state[0]
    var b = state[1]
    var c = state[2]
    var d = state[3]
    var e = state[4]
    var f = state[5]
    var g = state[6]
    var h = state[7]

    for i in range(64):
        var big_s1 = _rotr32(e, 6) ^ _rotr32(e, 11) ^ _rotr32(e, 25)
        var ch = (e & f) ^ ((~e) & g)
        var temp1 = h + big_s1 + ch + k[i] + w[i]
        var big_s0 = _rotr32(a, 2) ^ _rotr32(a, 13) ^ _rotr32(a, 22)
        var maj = (a & b) ^ (a & c) ^ (b & c)
        var temp2 = big_s0 + maj

        h = g
        g = f
        f = e
        e = d + temp1
        d = c
        c = b
        b = a
        a = temp1 + temp2

    state[0] = state[0] + a
    state[1] = state[1] + b
    state[2] = state[2] + c
    state[3] = state[3] + d
    state[4] = state[4] + e
    state[5] = state[5] + f
    state[6] = state[6] + g
    state[7] = state[7] + h


fn _init_sha256_k() -> InlineArray[UInt32, 64]:
    var k = InlineArray[UInt32, 64](fill=0)
    k[0] = 0x428A2F98
    k[1] = 0x71374491
    k[2] = 0xB5C0FBCF
    k[3] = 0xE9B5DBA5
    k[4] = 0x3956C25B
    k[5] = 0x59F111F1
    k[6] = 0x923F82A4
    k[7] = 0xAB1C5ED5
    k[8] = 0xD807AA98
    k[9] = 0x12835B01
    k[10] = 0x243185BE
    k[11] = 0x550C7DC3
    k[12] = 0x72BE5D74
    k[13] = 0x80DEB1FE
    k[14] = 0x9BDC06A7
    k[15] = 0xC19BF174
    k[16] = 0xE49B69C1
    k[17] = 0xEFBE4786
    k[18] = 0x0FC19DC6
    k[19] = 0x240CA1CC
    k[20] = 0x2DE92C6F
    k[21] = 0x4A7484AA
    k[22] = 0x5CB0A9DC
    k[23] = 0x76F988DA
    k[24] = 0x983E5152
    k[25] = 0xA831C66D
    k[26] = 0xB00327C8
    k[27] = 0xBF597FC7
    k[28] = 0xC6E00BF3
    k[29] = 0xD5A79147
    k[30] = 0x06CA6351
    k[31] = 0x14292967
    k[32] = 0x27B70A85
    k[33] = 0x2E1B2138
    k[34] = 0x4D2C6DFC
    k[35] = 0x53380D13
    k[36] = 0x650A7354
    k[37] = 0x766A0ABB
    k[38] = 0x81C2C92E
    k[39] = 0x92722C85
    k[40] = 0xA2BFE8A1
    k[41] = 0xA81A664B
    k[42] = 0xC24B8B70
    k[43] = 0xC76C51A3
    k[44] = 0xD192E819
    k[45] = 0xD6990624
    k[46] = 0xF40E3585
    k[47] = 0x106AA070
    k[48] = 0x19A4C116
    k[49] = 0x1E376C08
    k[50] = 0x2748774C
    k[51] = 0x34B0BCB5
    k[52] = 0x391C0CB3
    k[53] = 0x4ED8AA4A
    k[54] = 0x5B9CCA4F
    k[55] = 0x682E6FF3
    k[56] = 0x748F82EE
    k[57] = 0x78A5636F
    k[58] = 0x84C87814
    k[59] = 0x8CC70208
    k[60] = 0x90BEFFFA
    k[61] = 0xA4506CEB
    k[62] = 0xBEF9A3F7
    k[63] = 0xC67178F2
    return k


@export("fp_mojo_frame_prehash", ABI="C")
fn fp_mojo_frame_prehash(
    data: UnsafePointer[UInt8],
    length: UInt64,
    out_fnv1a64: UnsafePointer[UInt64],
    out_fnv_len: UInt64,
    out_sha256_32: UnsafePointer[UInt8],
    out_sha_len: UInt64,
    out_err: UnsafePointer[Int64],
    out_err_len: UInt64,
) -> Int32:
    """Compute canonical FNV-1a 64-bit hash and FIPS 180-4 SHA-256 digest."""
    if not out_fnv1a64:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
    if out_fnv_len < 1:
        _write_err(out_err, out_err_len, Int64(ERR_BUFFER_TOO_SMALL))
        return ERR_BUFFER_TOO_SMALL
    if not out_sha256_32:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
    if out_sha_len < 32:
        _write_err(out_err, out_err_len, Int64(ERR_BUFFER_TOO_SMALL))
        return ERR_BUFFER_TOO_SMALL
    var n = Int(length)
    if n > 0 and not data:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_DATA_PTR))
        return ERR_NULL_DATA_PTR

    # Canonical FNV-1a 64-bit.
    var fnv: UInt64 = FNV1A_64_OFFSET
    for i in range(n):
        fnv = (fnv ^ UInt64(data[i])) * FNV1A_64_PRIME
    out_fnv1a64[0] = fnv

    # Canonical FIPS 180-4 SHA-256 (zero heap allocations).
    var state = InlineArray[UInt32, 8](fill=0)
    state[0] = 0x6A09E667
    state[1] = 0xBB67AE85
    state[2] = 0x3C6EF372
    state[3] = 0xA54FF53A
    state[4] = 0x510E527F
    state[5] = 0x9B05688C
    state[6] = 0x1F83D9AB
    state[7] = 0x5BE0CD19

    var k = _init_sha256_k()
    var block = InlineArray[UInt8, 64](fill=0)
    var buf_len: Int = 0

    for i in range(n):
        block[buf_len] = data[i]
        buf_len += 1
        if buf_len == 64:
            _sha256_compress(state, block, k)
            buf_len = 0

    # Append 0x80 terminator bit.
    block[buf_len] = 0x80
    buf_len += 1

    # Pad with zeros; spill into an extra block if length footer does not fit.
    if buf_len > 56:
        while buf_len < 64:
            block[buf_len] = 0
            buf_len += 1
        _sha256_compress(state, block, k)
        buf_len = 0

    while buf_len < 56:
        block[buf_len] = 0
        buf_len += 1

    # 64-bit big-endian bit length footer.
    var bit_len: UInt64 = length * 8
    block[56] = UInt8((bit_len >> 56) & 0xFF)
    block[57] = UInt8((bit_len >> 48) & 0xFF)
    block[58] = UInt8((bit_len >> 40) & 0xFF)
    block[59] = UInt8((bit_len >> 32) & 0xFF)
    block[60] = UInt8((bit_len >> 24) & 0xFF)
    block[61] = UInt8((bit_len >> 16) & 0xFF)
    block[62] = UInt8((bit_len >> 8) & 0xFF)
    block[63] = UInt8(bit_len & 0xFF)
    _sha256_compress(state, block, k)

    # Write 32 raw big-endian digest bytes.
    for i in range(8):
        var word = state[i]
        var off = i * 4
        out_sha256_32[off] = UInt8((word >> 24) & 0xFF)
        out_sha256_32[off + 1] = UInt8((word >> 16) & 0xFF)
        out_sha256_32[off + 2] = UInt8((word >> 8) & 0xFF)
        out_sha256_32[off + 3] = UInt8(word & 0xFF)

    _write_err(out_err, out_err_len, 0)
    return ERR_OK


@always_inline
fn _clamp_prob(p: Float64) -> Float64:
    if p < PROB_CLAMP_MIN:
        return PROB_CLAMP_MIN
    if p > PROB_CLAMP_MAX:
        return PROB_CLAMP_MAX
    return p


@export("fp_mojo_batch_brier_evalue_f64", ABI="C")
fn fp_mojo_batch_brier_evalue_f64(
    probs: UnsafePointer[Float64],
    n: UInt64,
    outcomes: UnsafePointer[Float64],
    outcomes_len: UInt64,
    baseline_probs: UnsafePointer[Float64],
    baseline_len: UInt64,
    out_brier_vec: UnsafePointer[Float64],
    out_brier_len: UInt64,
    out_evalues: UnsafePointer[Float64],
    out_evalues_len: UInt64,
    out_mean_brier: UnsafePointer[Float64],
    out_mean_len: UInt64,
    out_log_evalue_sum: UnsafePointer[Float64],
    out_log_e_len: UInt64,
    out_err: UnsafePointer[Int64],
    out_err_len: UInt64,
) -> Int32:
    """Batch Brier score and sequential likelihood-ratio e-value computation."""
    if not out_mean_brier:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
    if out_mean_len < 1:
        _write_err(out_err, out_err_len, Int64(ERR_BUFFER_TOO_SMALL))
        return ERR_BUFFER_TOO_SMALL
    if not out_log_evalue_sum:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
    if out_log_e_len < 1:
        _write_err(out_err, out_err_len, Int64(ERR_BUFFER_TOO_SMALL))
        return ERR_BUFFER_TOO_SMALL

    if n == 0:
        out_mean_brier[0] = 0.0
        out_log_evalue_sum[0] = 0.0
        _write_err(out_err, out_err_len, 0)
        return ERR_OK

    if not out_brier_vec:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
    if out_brier_len < n:
        _write_err(out_err, out_err_len, Int64(ERR_BUFFER_TOO_SMALL))
        return ERR_BUFFER_TOO_SMALL
    if not out_evalues:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
    if out_evalues_len < n:
        _write_err(out_err, out_err_len, Int64(ERR_BUFFER_TOO_SMALL))
        return ERR_BUFFER_TOO_SMALL

    if not probs or not outcomes:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_DATA_PTR))
        return ERR_NULL_DATA_PTR
    if outcomes_len < n:
        _write_err(out_err, out_err_len, Int64(ERR_INVALID_ARG))
        return ERR_INVALID_ARG

    var use_default_baseline = (not baseline_probs) and (baseline_len == 0)
    if not use_default_baseline:
        if not baseline_probs:
            _write_err(out_err, out_err_len, Int64(ERR_NULL_DATA_PTR))
            return ERR_NULL_DATA_PTR
        if baseline_len < n:
            _write_err(out_err, out_err_len, Int64(ERR_INVALID_ARG))
            return ERR_INVALID_ARG

    var count = Int(n)

    # Pre-validate all inputs for finiteness before mutating outputs.
    for i in range(count):
        var p_raw = probs[i]
        var y_raw = outcomes[i]
        var q_raw: Float64 = 0.5 if use_default_baseline else baseline_probs[i]
        if (
            not _is_finite_f64(p_raw)
            or not _is_finite_f64(y_raw)
            or not _is_finite_f64(q_raw)
        ):
            _write_err(out_err, out_err_len, Int64(ERR_INVALID_ARG))
            return ERR_INVALID_ARG

    var brier_sum: Float64 = 0.0
    var log_e_sum: Float64 = 0.0

    for i in range(count):
        var p = _clamp_prob(probs[i])
        var y = outcomes[i]
        var q = _clamp_prob(0.5 if use_default_baseline else baseline_probs[i])

        var diff = p - y
        var brier_i = diff * diff
        var e_i: Float64
        if y >= 0.5:
            e_i = p / q
        else:
            e_i = (1.0 - p) / (1.0 - q)

        out_brier_vec[i] = brier_i
        out_evalues[i] = e_i
        brier_sum += brier_i
        log_e_sum += log(e_i)

    out_mean_brier[0] = brier_sum / Float64(n)
    out_log_evalue_sum[0] = log_e_sum
    _write_err(out_err, out_err_len, 0)
    return ERR_OK
