# `fractalpus-mojo` — Sovereign SIMD/GPU C-ABI Compute Substrate

> **Honesty-Ladder Status:** `ARCHITECTED_BLUEPRINT` (`WSL2_LINUX_MACOS_TARGET`)
>
> **Important:** Native Mojo compilation targets **Linux, macOS, and Windows WSL2** via `pixi` + Modular `mojo`. This blueprint is **NOT** claimed to compile on bare-metal Win32 today or to be live-verified on a Mojo host yet. Bare-metal 3-OS (Win32/Linux/macOS) execution is served live today by `fractalpus-native/` (Blood) and Python reference implementations.

---

## Why Dual-Native (Blood + Mojo)?

1. **Blood (`fractalpus-native/`):** Effect-typed, memory-safe, zero-`std.Unsafe` control plane for hooks (`<5ms`), policy firewalls, locks, MCP transport, and deterministic orchestration across Win32, Linux, and macOS today.
2. **Mojo (`fractalpus-mojo/`):** Vectorized SIMD and GPU data-plane kernels (`SovereignKernelABI v1`) for high-throughput byte scanning, batch cosine similarity, CSR Personalized PageRank steps, frame prehashing, and Brier/e-value scoring exported over a minimal C-ABI matching `fractalpus-native/sys_ffi`.

---

## Directory Layout

| Path | Role |
| :--- | :--- |
| [`pixi.toml`](./pixi.toml) | Pixi workspace manifest targeting `linux-64`, `linux-aarch64`, and `osx-arm64` with `build-so`, `build-dylib`, and `verify-symbols` tasks. |
| [`include/sovereign_kernel_abi.h`](./include/sovereign_kernel_abi.h) | Frozen C99/C11 header defining `SOVEREIGN_KERNEL_ABI_VERSION`, `FP_MOJO_CAP_*` flags, `FP_MOJO_*` error codes, and all 9 exported symbol prototypes. |
| [`kernels/simd_ppr_cosine.mojo`](./kernels/simd_ppr_cosine.mojo) | Vectorized SIMD kernels for batch cosine similarity, CSR PPR push step, frame prehashing (FNV-1a 64 + SHA-256), and batch Brier/e-value scoring. |
| [`kernels/sovereign_abi.mojo`](./kernels/sovereign_abi.mojo) | Unified C-ABI export module compiling all 9 `fp_mojo_*` symbols into `libfp_mojo_kernel.so` / `.dylib`. |
| [`sovereign_kernel.mojo`](./sovereign_kernel.mojo) | Legacy v0 prototype preserved intact for backward compatibility. |

---

## C-ABI Contract (`SovereignKernelABI v1`)

- **ABI Version:** `SOVEREIGN_KERNEL_ABI_VERSION = 1` (`uint32_t`)
- **Full v1 Capabilities Bitmask:** `FP_MOJO_CAP_ALL_V1 = 0x7Fu` (`127`)

### Capabilities Bitmask (`fp_mojo_capabilities_mask() -> uint32_t`)

| Bit | Constant | Value | Symbol |
| :--- | :--- | :--- | :--- |
| 0 | `FP_MOJO_CAP_SIMD_SCAN_SECRETS` | `0x01u` | `fp_mojo_simd_scan_secrets` |
| 1 | `FP_MOJO_CAP_SIMD_TOKEN_ESTIMATE` | `0x02u` | `fp_mojo_simd_token_estimate` |
| 2 | `FP_MOJO_CAP_SIMD_JARGON_DENSITY` | `0x04u` | `fp_mojo_simd_jargon_density` |
| 3 | `FP_MOJO_CAP_BATCH_COSINE_F32` | `0x08u` | `fp_mojo_batch_cosine_f32` |
| 4 | `FP_MOJO_CAP_PPR_STEP_F64` | `0x10u` | `fp_mojo_ppr_step_f64` |
| 5 | `FP_MOJO_CAP_FRAME_PREHASH` | `0x20u` | `fp_mojo_frame_prehash` |
| 6 | `FP_MOJO_CAP_BATCH_BRIER_EVALUE_F64` | `0x40u` | `fp_mojo_batch_brier_evalue_f64` |

### Error Codes (`int32_t` return, mirrored into `out_err[0]` as `int64_t`)

| Constant | Value | Meaning |
| :--- | :--- | :--- |
| `FP_MOJO_OK` | `0` | Success (`out_*` populated, `*out_err = 0`). |
| `FP_MOJO_ERR_NULL_OUT` | `-1` | Required output pointer is `NULL` or empty. |
| `FP_MOJO_ERR_NULL_DATA` | `-2` | Required input pointer is `NULL` with non-zero length. |
| `FP_MOJO_ERR_INVALID_DIM` | `-3` | Invalid dimension (e.g. `dim == 0` with `num_vecs > 0`). |
| `FP_MOJO_ERR_INVALID_ARG` | `-4` | Invalid argument value (NaN/Inf, out-of-range `alpha`, bad CSR). |
| `FP_MOJO_ERR_BUFFER_TOO_SMALL` | `-5` | Caller-supplied output buffer is smaller than required. |

### Exported Symbols (Blood `[T]` Slice-Pair ABI)

| Symbol | C Signature | Purpose |
| :--- | :--- | :--- |
| `fp_mojo_abi_version` | `() -> uint32_t` | Returns `1` (`SOVEREIGN_KERNEL_ABI_VERSION`). |
| `fp_mojo_capabilities_mask` | `() -> uint32_t` | Returns bitmask of implemented `FP_MOJO_CAP_*` flags (`0x7Fu` for full v1). |
| `fp_mojo_simd_scan_secrets` | `(data, len, out_hits, out_hits_len, out_err, out_err_len) -> int32_t` | SIMD byte-scan counting secret prefix markers (`sk-`, `ghp_`, `AIza`, `xoxb-`, `AKIA`, `-----BEGIN`, `eyJ`) before HTTP egress. |
| `fp_mojo_simd_token_estimate` | `(data, len, out_tokens, out_tokens_len, out_err, out_err_len) -> int32_t` | Vectorized whitespace/punctuation boundary estimator for pre-flight token budgeting. |
| `fp_mojo_simd_jargon_density` | `(data, len, out_bps, out_bps_len, out_err, out_err_len) -> int32_t` | Computes uppercase/snake_case/symbol density in basis points (`0..10000`) for humanizer S0 telemetry. |
| `fp_mojo_batch_cosine_f32` | `(query, dim, corpus, num_vecs, out_scores, out_len, out_err, out_err_len) -> int32_t` | Row-major `num_vecs * dim` cosine similarity; zero-norm rows/queries yield `0.0f`. |
| `fp_mojo_ppr_step_f64` | `(num_nodes, row_ptr, row_ptr_len, col_idx, col_idx_len, weights, weights_len, rank_in, rank_in_len, teleport, teleport_len, alpha, rank_out, rank_out_len, out_l1_delta, out_l1_len, out_err, out_err_len) -> int32_t` | Out-edge CSR Personalized PageRank push iteration with dangling-mass redistribution and L1 delta. |
| `fp_mojo_frame_prehash` | `(data, len, out_fnv1a64, out_fnv_len, out_sha256_32, out_sha_len, out_err, out_err_len) -> int32_t` | Canonical FNV-1a 64-bit (`offset=0xcbf29ce484222325`, `prime=0x100000001b3`) and FIPS 180-4 SHA-256 (32 raw bytes). |
| `fp_mojo_batch_brier_evalue_f64` | `(probs, n, outcomes, outcomes_len, baseline_probs, baseline_len, out_brier_vec, out_brier_len, out_evalues, out_evalues_len, out_mean_brier, out_mean_len, out_log_evalue_sum, out_log_e_len, out_err, out_err_len) -> int32_t` | Per-sample Brier score, likelihood-ratio e-value, mean Brier, and sum of log e-values with `[1e-6, 1-1e-6]` clamping. |

Exact parameter types and invariants are defined in [`include/sovereign_kernel_abi.h`](./include/sovereign_kernel_abi.h).

---

## Matching Blood `extern service` Binding (Future Integration)

```blood
pub extern service RawMojoKernel {
    fn abi_version() -> u32 = "fp_mojo_abi_version"
    fn capabilities_mask() -> u32 = "fp_mojo_capabilities_mask"

    fn simd_scan_secrets(
        data: [u8],
        mut out_hits: [u64],
        mut out_err: [i64],
    ) -> i32 = "fp_mojo_simd_scan_secrets"

    fn simd_token_estimate(
        data: [u8],
        mut out_tokens: [u64],
        mut out_err: [i64],
    ) -> i32 = "fp_mojo_simd_token_estimate"

    fn simd_jargon_density(
        data: [u8],
        mut out_bps: [u64],
        mut out_err: [i64],
    ) -> i32 = "fp_mojo_simd_jargon_density"

    fn batch_cosine_f32(
        query: [f32],
        corpus: [f32],
        num_vecs: u64,
        mut out_scores: [f32],
        mut out_err: [i64],
    ) -> i32 = "fp_mojo_batch_cosine_f32"

    fn ppr_step_f64(
        num_nodes: u64,
        row_ptr: [u64],
        col_idx: [u64],
        weights: [f64],
        rank_in: [f64],
        teleport: [f64],
        alpha: f64,
        mut rank_out: [f64],
        mut out_l1_delta: [f64],
        mut out_err: [i64],
    ) -> i32 = "fp_mojo_ppr_step_f64"

    fn frame_prehash(
        data: [u8],
        mut out_fnv1a64: [u64],
        mut out_sha256_32: [u8],
        mut out_err: [i64],
    ) -> i32 = "fp_mojo_frame_prehash"

    fn batch_brier_evalue_f64(
        probs: [f64],
        outcomes: [f64],
        baseline_probs: [f64],
        mut out_brier_vec: [f64],
        mut out_evalues: [f64],
        mut out_mean_brier: [f64],
        mut out_log_evalue_sum: [f64],
        mut out_err: [i64],
    ) -> i32 = "fp_mojo_batch_brier_evalue_f64"
}
```

---

## Building on Linux / macOS / WSL2 (`pixi`)

On a Linux, macOS, or WSL2 host with [`pixi`](https://pixi.sh) installed:

```bash
cd fractalpus-mojo

# Build shared library (Linux / WSL2)
pixi run build-so

# Build dynamic library (macOS)
pixi run build-dylib

# Verify all 9 fp_mojo_* C-ABI symbols are exported
pixi run verify-symbols
```

---

## Honest 3-Tier Engine Status

The Python bridge (`fractalpus/sovereign/mojo_kernel_bridge.py`) reports one of three exact `engine` receipt values:

| `engine` | `hardware_accelerated` | Meaning |
| :--- | :--- | :--- |
| `"mojo_cabi"` | `true` | Calls a compiled `libfp_mojo_kernel.{so,dylib}` implementing `SovereignKernelABI v1`. |
| `"blood_native"` | `false` | Delegates to the compiled Blood native library (`fractalpus-native/`). |
| `"python_ref"` | `false` | Pure Python reference implementation matching the exact v1 contract. |

Until `libfp_mojo_kernel.{so,dylib}` is compiled and verified on a live Mojo host, `python_ref` and `blood_native` serve active production execution.
