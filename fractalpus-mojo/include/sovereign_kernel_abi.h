#ifndef FRACTALPUS_SOVEREIGN_KERNEL_ABI_H
#define FRACTALPUS_SOVEREIGN_KERNEL_ABI_H

/**
 * @file sovereign_kernel_abi.h
 * @brief SovereignKernelABI v1 C99/C11 interface for fractalpus-mojo.
 *
 * Uses the Blood `[T]` slice-pair ABI convention: every buffer argument is
 * passed as `(pointer, element_count)` with explicit output lengths and an
 * `out_err` slot mirroring the `int32_t` return code as `int64_t`.
 *
 * Honesty-ladder status: ARCHITECTED_BLUEPRINT (Linux / macOS / WSL2 target).
 */

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/** Frozen ABI version returned by fp_mojo_abi_version(). */
#define SOVEREIGN_KERNEL_ABI_VERSION 1u

/** Capability bitmasks returned by fp_mojo_capabilities_mask(). */
#define FP_MOJO_CAP_SIMD_SCAN_SECRETS      (1u << 0) /* 0x01u */
#define FP_MOJO_CAP_SIMD_TOKEN_ESTIMATE    (1u << 1) /* 0x02u */
#define FP_MOJO_CAP_SIMD_JARGON_DENSITY    (1u << 2) /* 0x04u */
#define FP_MOJO_CAP_BATCH_COSINE_F32       (1u << 3) /* 0x08u */
#define FP_MOJO_CAP_PPR_STEP_F64           (1u << 4) /* 0x10u */
#define FP_MOJO_CAP_FRAME_PREHASH          (1u << 5) /* 0x20u */
#define FP_MOJO_CAP_BATCH_BRIER_EVALUE_F64 (1u << 6) /* 0x40u */
#define FP_MOJO_CAP_ALL_V1                 0x7Fu

/**
 * Status/error codes returned as int32_t and mirrored into out_err[0]
 * as int64_t (when out_err != NULL && out_err_len >= 1).
 */
#define FP_MOJO_OK                   0    /* Success. */
#define FP_MOJO_ERR_NULL_OUT         (-1) /* Required output pointer is NULL or empty. */
#define FP_MOJO_ERR_NULL_DATA        (-2) /* Required input pointer is NULL with non-zero length. */
#define FP_MOJO_ERR_INVALID_DIM      (-3) /* Invalid dimension (e.g. dim == 0 with num_vecs > 0). */
#define FP_MOJO_ERR_INVALID_ARG      (-4) /* Invalid argument value (NaN/Inf, out-of-range alpha, bad CSR). */
#define FP_MOJO_ERR_BUFFER_TOO_SMALL (-5) /* Caller-supplied output buffer is smaller than required. */

/**
 * Returns the compiled SovereignKernelABI version (SOVEREIGN_KERNEL_ABI_VERSION).
 */
uint32_t fp_mojo_abi_version(void);

/**
 * Returns a bitmask of FP_MOJO_CAP_* flags implemented by this binary.
 * A complete v1 implementation returns FP_MOJO_CAP_ALL_V1 (0x7Fu).
 */
uint32_t fp_mojo_capabilities_mask(void);

/**
 * SIMD byte-scan counting secret prefix markers (`sk-`, `ghp_`, `AIza`, `xoxb-`, `AKIA`, `-----BEGIN`, `eyJ`)
 * in an egress buffer before HTTP dispatch.
 *
 * Buffer requirements:
 * - `out_hits_len >= 1`, `out_err_len >= 1`
 * - `data` may be NULL only when `len == 0` (writes 0 hits).
 *
 * Error codes: FP_MOJO_OK, FP_MOJO_ERR_NULL_OUT, FP_MOJO_ERR_NULL_DATA,
 * FP_MOJO_ERR_BUFFER_TOO_SMALL.
 */
int32_t fp_mojo_simd_scan_secrets(
    const uint8_t* data,
    uint64_t len,
    uint64_t* out_hits,
    uint64_t out_hits_len,
    int64_t* out_err,
    uint64_t out_err_len);

/**
 * Vectorized whitespace/punctuation boundary token estimator for fast
 * pre-flight token budgeting.
 *
 * Buffer requirements:
 * - `out_tokens_len >= 1`, `out_err_len >= 1`
 * - `data` may be NULL only when `len == 0` (writes 0 tokens).
 *
 * Error codes: FP_MOJO_OK, FP_MOJO_ERR_NULL_OUT, FP_MOJO_ERR_NULL_DATA,
 * FP_MOJO_ERR_BUFFER_TOO_SMALL.
 */
int32_t fp_mojo_simd_token_estimate(
    const uint8_t* data,
    uint64_t len,
    uint64_t* out_tokens,
    uint64_t out_tokens_len,
    int64_t* out_err,
    uint64_t out_err_len);

/**
 * Computes uppercase/snake_case/symbol jargon density in basis points (0..10000)
 * for humanizer S0 telemetry.
 *
 * Buffer requirements:
 * - `out_bps_len >= 1`, `out_err_len >= 1`
 * - `data` may be NULL only when `len == 0` (writes 0 bps).
 *
 * Error codes: FP_MOJO_OK, FP_MOJO_ERR_NULL_OUT, FP_MOJO_ERR_NULL_DATA,
 * FP_MOJO_ERR_BUFFER_TOO_SMALL.
 */
int32_t fp_mojo_simd_jargon_density(
    const uint8_t* data,
    uint64_t len,
    uint64_t* out_bps,
    uint64_t out_bps_len,
    int64_t* out_err,
    uint64_t out_err_len);

/**
 * Computes cosine similarity between `query` (length `dim`) and each row of a
 * row-major `corpus` (`num_vecs * dim` float32 elements).
 *
 * Semantics:
 * - Zero-norm query or zero-norm corpus row yields 0.0f (never NaN/Inf).
 * - If `num_vecs == 0`, returns FP_MOJO_OK without reading `query` or `corpus`.
 * - Rejects `dim == 0` when `num_vecs > 0` with FP_MOJO_ERR_INVALID_DIM.
 *
 * Buffer requirements:
 * - `out_len >= num_vecs`, `out_err_len >= 1`
 *
 * Error codes: FP_MOJO_OK, FP_MOJO_ERR_NULL_OUT, FP_MOJO_ERR_NULL_DATA,
 * FP_MOJO_ERR_INVALID_DIM, FP_MOJO_ERR_BUFFER_TOO_SMALL.
 */
int32_t fp_mojo_batch_cosine_f32(
    const float* query,
    uint64_t dim,
    const float* corpus,
    uint64_t num_vecs,
    float* out_scores,
    uint64_t out_len,
    int64_t* out_err,
    uint64_t out_err_len);

/**
 * Performs one out-edge CSR Personalized PageRank (PPR) push iteration.
 *
 * Semantics:
 * - Initializes `rank_out[0..num_nodes)` to 0.0.
 * - For each node `u` in `0..num_nodes`:
 *   - If `row_ptr[u] == row_ptr[u + 1]` (dangling node),
 *     `dangling_mass += rank_in[u]`.
 *   - Else for each edge `e` in `row_ptr[u]..row_ptr[u + 1]`,
 *     `rank_out[col_idx[e]] += alpha * rank_in[u] * weights[e]`.
 * - Teleport + dangling redistribution:
 *   `base = (1.0 - alpha) + alpha * dangling_mass`;
 *   for each `v` in `0..num_nodes`, `rank_out[v] += base * teleport[v]`.
 * - Writes `out_l1_delta[0] = sum_v |rank_out[v] - rank_in[v]|`.
 * - Rejects `alpha < 0.0 || alpha > 1.0 || isnan(alpha)`, `row_ptr[0] != 0`,
 *   non-monotonic `row_ptr`, out-of-range `col_idx >= num_nodes`, or non-finite
 *   `weights`/`rank_in`/`teleport` with FP_MOJO_ERR_INVALID_ARG.
 *
 * Buffer requirements:
 * - `row_ptr_len >= num_nodes + 1`
 * - `col_idx_len >= row_ptr[num_nodes]`, `weights_len >= row_ptr[num_nodes]`
 * - `rank_in_len >= num_nodes`, `teleport_len >= num_nodes`
 * - `rank_out_len >= num_nodes`, `out_l1_len >= 1`, `out_err_len >= 1`
 *
 * Error codes: FP_MOJO_OK, FP_MOJO_ERR_NULL_OUT, FP_MOJO_ERR_NULL_DATA,
 * FP_MOJO_ERR_INVALID_ARG, FP_MOJO_ERR_BUFFER_TOO_SMALL.
 */
int32_t fp_mojo_ppr_step_f64(
    uint64_t num_nodes,
    const uint64_t* row_ptr,
    uint64_t row_ptr_len,
    const uint64_t* col_idx,
    uint64_t col_idx_len,
    const double* weights,
    uint64_t weights_len,
    const double* rank_in,
    uint64_t rank_in_len,
    const double* teleport,
    uint64_t teleport_len,
    double alpha,
    double* rank_out,
    uint64_t rank_out_len,
    double* out_l1_delta,
    uint64_t out_l1_len,
    int64_t* out_err,
    uint64_t out_err_len);

/**
 * Computes canonical FNV-1a 64-bit and FIPS 180-4 SHA-256 digests over `data`.
 *
 * Semantics:
 * - FNV-1a 64-bit parameters: offset = 0xcbf29ce484222325, prime = 0x100000001b3.
 * - SHA-256 writes 32 raw digest bytes to `out_sha256_32`.
 * - `data` may be NULL only when `len == 0` (hashes the empty byte sequence).
 *
 * Buffer requirements:
 * - `out_fnv_len >= 1`, `out_sha_len >= 32`, `out_err_len >= 1`
 *
 * Error codes: FP_MOJO_OK, FP_MOJO_ERR_NULL_OUT, FP_MOJO_ERR_NULL_DATA,
 * FP_MOJO_ERR_BUFFER_TOO_SMALL.
 */
int32_t fp_mojo_frame_prehash(
    const uint8_t* data,
    uint64_t len,
    uint64_t* out_fnv1a64,
    uint64_t out_fnv_len,
    uint8_t* out_sha256_32,
    uint64_t out_sha_len,
    int64_t* out_err,
    uint64_t out_err_len);

/**
 * Computes per-sample Brier scores, likelihood-ratio e-values, mean Brier score,
 * and sum of log e-values over `n` binary probability forecasts.
 *
 * Semantics:
 * - Rejects NaN/Inf in `probs`, `outcomes`, or `baseline_probs` with
 *   FP_MOJO_ERR_INVALID_ARG.
 * - Clamps `p_i` and `q_i` to [1e-6, 1.0 - 1e-6] after NaN/Inf checks.
 * - If `baseline_probs == NULL && baseline_len == 0`, uses `q_i = 0.5`.
 * - `brier_i = (p_i - y_i)^2`.
 * - `e_i = (p_i / q_i)` if `y_i >= 0.5` else `(1.0 - p_i) / (1.0 - q_i)`.
 * - `out_mean_brier[0] = (sum_i brier_i) / n` (0.0 if `n == 0`).
 * - `out_log_evalue_sum[0] = sum_i ln(e_i)` (0.0 if `n == 0`).
 *
 * Buffer requirements:
 * - `outcomes_len >= n`
 * - `baseline_len >= n` when `baseline_probs != NULL` (or `baseline_len == 0` when NULL)
 * - `out_brier_len >= n`, `out_evalues_len >= n`
 * - `out_mean_len >= 1`, `out_log_e_len >= 1`, `out_err_len >= 1`
 *
 * Error codes: FP_MOJO_OK, FP_MOJO_ERR_NULL_OUT, FP_MOJO_ERR_NULL_DATA,
 * FP_MOJO_ERR_INVALID_ARG, FP_MOJO_ERR_BUFFER_TOO_SMALL.
 */
int32_t fp_mojo_batch_brier_evalue_f64(
    const double* probs,
    uint64_t n,
    const double* outcomes,
    uint64_t outcomes_len,
    const double* baseline_probs,
    uint64_t baseline_len,
    double* out_brier_vec,
    uint64_t out_brier_len,
    double* out_evalues,
    uint64_t out_evalues_len,
    double* out_mean_brier,
    uint64_t out_mean_len,
    double* out_log_evalue_sum,
    uint64_t out_log_e_len,
    int64_t* out_err,
    uint64_t out_err_len);

#ifdef __cplusplus
}
#endif

#endif /* FRACTALPUS_SOVEREIGN_KERNEL_ABI_H */
