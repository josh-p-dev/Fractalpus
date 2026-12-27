# SovereignKernelABI — Mojo SIMD C-ABI Blueprint for Fractalpus
#
# Honesty-Ladder Status: ARCHITECTED_BLUEPRINT (WSL2_LINUX_MACOS_TARGET)
# Targets Linux / macOS / WSL2 via `pixi` + `mojo build --emit shared-lib`.
# Matches `fractalpus-native/sys_ffi` C-ABI slice-pair conventions:
#   Blood passes each `[T]` slice as `(ptr, len)`, so 3 slices = 6 C arguments:
#   (data_ptr, data_len, out_val_ptr, out_val_len, out_err_ptr, out_err_len) -> Int32

from memory import UnsafePointer
from sys.info import simdwidthof

alias SOVEREIGN_KERNEL_ABI_VERSION: UInt32 = 1
alias SIMD_WIDTH: Int = simdwidthof[DType.uint8]()

alias ERR_OK: Int32 = 0
alias ERR_NULL_OUT_PTR: Int32 = -1
alias ERR_NULL_DATA_PTR: Int32 = -2


@always_inline
fn _write_err(out_err: UnsafePointer[Int64], out_err_len: UInt64, code: Int64):
    if out_err and out_err_len >= 1:
        out_err[0] = code


@export("fp_mojo_abi_version", ABI="C")
fn fp_mojo_abi_version() -> UInt32:
    """Return SovereignKernelABI version for Blood sys_ffi compatibility handshake."""
    return SOVEREIGN_KERNEL_ABI_VERSION


@export("fp_mojo_simd_scan_secrets", ABI="C")
fn fp_mojo_simd_scan_secrets(
    data: UnsafePointer[UInt8],
    length: UInt64,
    out_hits: UnsafePointer[UInt64],
    out_hits_len: UInt64,
    out_err: UnsafePointer[Int64],
    out_err_len: UInt64,
) -> Int32:
    """SIMD-accelerated pre-egress scanner for high-signal secret prefixes.

    Scans for leading trigger bytes (`s` in `sk-`, `g` in `ghp_`, `A` in `AIza`,
    `x` in `xoxb-`) in SIMD vectors and confirms exact ASCII prefixes on matches.
    """
    if not out_hits or out_hits_len < 1:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
    var n = Int(length)
    if n > 0 and not data:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_DATA_PTR))
        return ERR_NULL_DATA_PTR

    var hits: UInt64 = 0
    var i: Int = 0
    var vec_s = SIMD[DType.uint8, SIMD_WIDTH](ord("s"))
    var vec_g = SIMD[DType.uint8, SIMD_WIDTH](ord("g"))
    var vec_a = SIMD[DType.uint8, SIMD_WIDTH](ord("A"))
    var vec_x = SIMD[DType.uint8, SIMD_WIDTH](ord("x"))

    while i + SIMD_WIDTH <= n:
        var chunk = data.load[width=SIMD_WIDTH](i)
        var mask = (chunk == vec_s) | (chunk == vec_g) | (chunk == vec_a) | (chunk == vec_x)
        if mask.reduce_or():
            for lane in range(SIMD_WIDTH):
                if mask[lane]:
                    var pos = i + lane
                    if _matches_secret_prefix(data, pos, n):
                        hits += 1
        i += SIMD_WIDTH

    while i < n:
        if _matches_secret_prefix(data, i, n):
            hits += 1
        i += 1

    out_hits[0] = hits
    _write_err(out_err, out_err_len, 0)
    return ERR_OK


@always_inline
fn _matches_secret_prefix(data: UnsafePointer[UInt8], pos: Int, n: Int) -> Bool:
    var b0 = data[pos]
    # "sk-"
    if b0 == ord("s") and pos + 3 <= n:
        if data[pos + 1] == ord("k") and data[pos + 2] == ord("-"):
            return True
    # "ghp_"
    if b0 == ord("g") and pos + 4 <= n:
        if data[pos + 1] == ord("h") and data[pos + 2] == ord("p") and data[pos + 3] == ord("_"):
            return True
    # "AIza"
    if b0 == ord("A") and pos + 4 <= n:
        if data[pos + 1] == ord("I") and data[pos + 2] == ord("z") and data[pos + 3] == ord("a"):
            return True
    # "xoxb-"
    if b0 == ord("x") and pos + 5 <= n:
        if (
            data[pos + 1] == ord("o")
            and data[pos + 2] == ord("x")
            and data[pos + 3] == ord("b")
            and data[pos + 4] == ord("-")
        ):
            return True
    return False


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
    if not out_tokens or out_tokens_len < 1:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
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
    var vec_sp = SIMD[DType.uint8, SIMD_WIDTH](ord(" "))
    var vec_nl = SIMD[DType.uint8, SIMD_WIDTH](ord("\n"))
    var vec_tab = SIMD[DType.uint8, SIMD_WIDTH](ord("\t"))

    while i + SIMD_WIDTH <= n:
        var chunk = data.load[width=SIMD_WIDTH](i)
        var ws = (chunk == vec_sp) | (chunk == vec_nl) | (chunk == vec_tab)
        whitespace_count += UInt64(ws.cast[DType.uint8]().reduce_add())
        i += SIMD_WIDTH

    while i < n:
        var b = data[i]
        if b == ord(" ") or b == ord("\n") or b == ord("\t"):
            whitespace_count += 1
        i += 1

    # Conservative blend of byte/4 and word-boundary estimate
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
    if not out_bps or out_bps_len < 1:
        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))
        return ERR_NULL_OUT_PTR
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
    var vec_us = SIMD[DType.uint8, SIMD_WIDTH](ord("_"))
    var vec_colon = SIMD[DType.uint8, SIMD_WIDTH](ord(":"))
    var vec_slash = SIMD[DType.uint8, SIMD_WIDTH](ord("/"))
    var vec_brack = SIMD[DType.uint8, SIMD_WIDTH](ord("["))
    var vec_brace = SIMD[DType.uint8, SIMD_WIDTH](ord("{"))

    while i + SIMD_WIDTH <= n:
        var chunk = data.load[width=SIMD_WIDTH](i)
        var sym = (
            (chunk == vec_us)
            | (chunk == vec_colon)
            | (chunk == vec_slash)
            | (chunk == vec_brack)
            | (chunk == vec_brace)
        )
        symbol_hits += UInt64(sym.cast[DType.uint8]().reduce_add())
        i += SIMD_WIDTH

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
