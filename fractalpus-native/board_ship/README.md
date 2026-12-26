# `fractalpus-native/board_ship` — Unified Native Blood Board-Ship Suite

Native Blood implementations of Fractalpus's board-ship control-plane primitives: atomic PR lease arbitration, disjoint wave/manifest glob validation, and SSRF-guarded browser MCP execution.

## Crates

| Crate | Package Name | Purpose |
|---|---|---|
| `board_ship/lease` | `board_ship_lease` | Atomic file-backed PR lease claiming, renewal, release, stale-TTL reclaim, and shard autoscale calculation. |
| `board_ship/disjoint` | `board_ship_disjoint` | Wave-plan and manifest disjointness checker with brace-aware glob overlap analysis (parity-verified against `scripts/gh_board.py`). |
| `board_ship/browser_mcp` | `board_ship_browser_mcp` | SSRF-guarded URL policy enforcement, sensitive auth/cookie header stripping, and fenced MCP browser fetch wrapper. |

## CLI Reference

### 1. `board_ship/lease` (`board_ship_lease`)

All subcommands emit single-line JSON to `stdout`.

- `claim --lease-dir <dir> --pr <num> --holder <id> --ttl <sec> [--now <epoch_sec>]`
  Atomically claims a PR lease (reclaiming stale expired leases when `expires_at <= now`). Exit `0` when claimed, `1` otherwise.
- `renew --lease-dir <dir> --pr <num> --holder <id> --ttl <sec> [--now <epoch_sec>]`
  Extends an active lease held by `--holder`. Exit `0` when renewed, `1` otherwise.
- `release --lease-dir <dir> --pr <num> --holder <id>`
  Releases a lease owned by `--holder`. Exit `0` when released, `1` otherwise.
- `status --lease-dir <dir> --pr <num> [--now <epoch_sec>]`
  Reports current holder, `acquired_at`, `expires_at`, and `stale` status.
- `autoscale --queue-depth <n> --active-shards <n> [--prs-per-shard <n>]`
  Computes `desired_shards` and `delta` for shard autoscaling (default `--prs-per-shard 1`).

### 2. `board_ship/disjoint` (`board_ship_disjoint`)

- `--version`
  Prints `board-ship-disjoint 0.1.0 (blood-native)`.
- `check-plan (--file <path> | --stdin)`
  Validates a wave-plan JSON document and checks all non-read-only epics for glob overlaps. Exit `0` when valid with zero overlaps, `1` otherwise.
- `check-manifest (--file <path> | --stdin)`
  Validates a manifest JSON document and checks for glob overlaps. Exit `0` when valid with zero overlaps, `1` otherwise.
- `globs-overlap <glob_a> <glob_b>`
  Returns `{"overlap":true}` or `{"overlap":false}` for a pair of glob patterns.

### 3. `board_ship/browser_mcp` (`board_ship_browser_mcp`)

- `check-url --url <url>`
  Evaluates URL against the SSRF policy (blocks loopback, RFC1918 private ranges, link-local/cloud metadata endpoints, non-HTTP(S) schemes, etc.). Exit `0` when allowed, `2` when blocked, `1` on CLI error.
- `strip-headers --headers-json <json>`
  Strips sensitive authorization/cookie/credential headers from a JSON header map and emits the sanitized result.
- `fetch --url <url> [--tool <name>] [--headers-json <json>] [--mcp-cmd <cmd>] [--mcp-arg <arg> ...]`
  Runs SSRF validation, strips sensitive headers, invokes the configured MCP tool over stdio JSON-RPC, and fences untrusted output.

## Formal Verification (`pkg/verify`)

Both stateful security/concurrency models are exhaustively model-checked with `pkg/verify` and gated by mutation-testing contracts (`verify.assert_all_break` — **6 planted mutants caught** across the suite):

- **`board_ship/lease/verify_tests.blood`** (`LmModel`):
  - Exhaustively proves mutual exclusion, holder ownership, and stale-TTL reclaim safety.
  - Catches all 3 planted mutants via `verify.assert_all_break`:
    1. `double_claim` (`inject_double_claim_bug`)
    2. `non_holder_renew` (`inject_non_holder_renew_bug`)
    3. `premature_reclaim` (`inject_premature_reclaim_bug`)
- **`board_ship/browser_mcp/verify_tests.blood`** (`BrowserPolicyModel`):
  - Exhaustively proves SSRF blocking, auth-header stripping, and output fencing.
  - Catches all 3 planted mutants via `verify.assert_all_break`:
    1. `ssrf_metadata_bypass` (`inject_ssrf_metadata_bypass`)
    2. `auth_header_leak` (`inject_auth_header_leak`)
    3. `unfenced_output` (`inject_unfenced_output_bug`)

## Verified Windows Benchmark Receipts

- **`board_ship/lease`**: `~12.0x` speedup over Python baseline; `0` double-claims across 16 concurrent processes.
- **`board_ship/disjoint`**: `91.24x` speedup (`657us` native latency) with full head-to-head parity against `scripts/gh_board.py`.

## 10 Hazard Guards Compliance (`ZERO_HAZARD_HITS`)

All `.blood` sources under `fractalpus-native/board_ship/` are statically verified in `tests/test_blood_2f_board_ship_e2e.py`:

- **Zero `std.Unsafe`** across all crates.
- **Zero unaudited crypto/TLS** (`std.crypto`, `pkg/tls`, `pkg/jwt`, `pkg/merkle`, `pkg/bls`, `pkg/kzg`, `pkg/secp256k1`).
- **Zero unseeded `std.Map` / `std.Set` / `std.OrderedMap`** on untrusted payloads (`std.SecureMap` is used where map lookups touch untrusted JSON).

## Running Tests

```bash
# Cross-crate static hazard guards + combined E2E workflow
pytest tests/test_blood_2f_board_ship_e2e.py -v

# Individual crate suites
pytest tests/test_blood_2f_board_ship_lease.py -v
pytest tests/test_blood_2f_board_ship_disjoint.py -v
pytest tests/test_blood_2f_board_ship_browser_mcp.py -v
```

Set `BLOOD_BIN` (or `FRACTALPUS_BLOOD_BIN`) or ensure `blood` is on `PATH` to run compiled native binary tests.
