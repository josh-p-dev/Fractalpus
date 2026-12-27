# `fractalpus-mojo` — Sovereign SIMD/GPU C-ABI Compute Substrate

> **Honesty-Ladder Status:** `ARCHITECTED_BLUEPRINT` (`WSL2_LINUX_MACOS_TARGET`)
>
> **Important:** Native Mojo compilation targets **Linux, macOS, and Windows WSL2** via `pixi` + Modular `mojo`. This blueprint is **NOT** claimed to compile on bare-metal Win32 today. Bare-metal 3-OS (Win32/Linux/macOS) execution is served live today by `fractalpus-native/` (Blood `v0.0.23`).

---

## Why Dual-Native (Blood + Mojo)?

1. **Blood (`fractalpus-native/`):** Effect-typed, memory-safe, zero-`std.Unsafe` control plane for hooks (`<5ms`), policy firewalls, locks, MCP transport, and deterministic orchestration across Win32, Linux, and macOS today.
2. **Mojo (`fractalpus-mojo/`):** Vectorized SIMD and GPU data-plane kernels (`SovereignKernelABI`) for high-throughput byte scanning (pre-egress secret/path detection, token estimation, jargon density scoring) exported over a minimal C-ABI matching `fractalpus-native/sys_ffi`.

---

## C-ABI Contract (`SovereignKernelABI v1`)

Every exported symbol in [`sovereign_kernel.mojo`](./sovereign_kernel.mojo) mirrors the exact error-handling convention of [`fractalpus-native/sys_ffi/lib.blood`](../fractalpus-native/sys_ffi/lib.blood):

| Symbol | C Signature (Blood `[T]` slice-pair ABI) | Purpose |
| :--- | :--- | :--- |
| `fp_mojo_abi_version` | `() -> u32` | Returns `1` (`SOVEREIGN_KERNEL_ABI_VERSION`). |
| `fp_mojo_simd_scan_secrets` | `(data: *const u8, len: u64, out_hits: *mut u64, out_hits_len: u64, out_err: *mut i64, out_err_len: u64) -> i32` | SIMD byte-scan counting secret prefix markers (`sk-`, `ghp_`, `AIza`, `xoxb-`) in an egress buffer before HTTP dispatch. |
| `fp_mojo_simd_token_estimate` | `(data: *const u8, len: u64, out_tokens: *mut u64, out_tokens_len: u64, out_err: *mut i64, out_err_len: u64) -> i32` | Vectorized whitespace/punctuation boundary estimator for fast pre-flight token budgeting. |
| `fp_mojo_simd_jargon_density` | `(data: *const u8, len: u64, out_bps: *mut u64, out_bps_len: u64, out_err: *mut i64, out_err_len: u64) -> i32` | Computes uppercase/snake_case/symbol density in basis points (`0..10000`) for humanizer S0 telemetry. |

Return code contract:
- `0`: success (`out_*` populated, `*out_err = 0`).
- `-1`: invalid null output pointer.
- `-2`: invalid null data pointer with non-zero `len`.

### Matching Blood `extern service` Binding (Future Integration)

```blood
pub extern service RawMojoKernel {
    fn abi_version() -> u32 = "fp_mojo_abi_version"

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
}
```

---

## Building on Linux / macOS / WSL2 (`pixi`)

On a Linux, macOS, or WSL2 host with [`pixi`](https://pixi.sh) installed:

```bash
# 1. Initialize a pixi workspace with Modular's conda channel (Linux/macOS/WSL2)
cd fractalpus-mojo
pixi init -c https://conda.modular.com/max-nightly -c conda-forge
pixi add mojo

# 2. Compile SovereignKernelABI to a C-ABI shared library
pixi run mojo build --emit shared-lib sovereign_kernel.mojo -o libfp_mojo_kernel.so
# (Use -o libfp_mojo_kernel.dylib on macOS)

# 3. Verify exported C-ABI symbols
nm -D libfp_mojo_kernel.so | grep fp_mojo_
```

Until compiled and verified on a live Mojo host, Python (`fractalpus/intel/openrouter_client.py`) and Blood (`fractalpus-native/`) remain the active production implementations.
