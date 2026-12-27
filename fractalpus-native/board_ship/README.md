# `fractalpus-native/board_ship` — Unified Native Blood Board-Ship Suite

Native Blood implementations of Fractalpus's board-ship control-plane primitives: atomic PR lease arbitration, disjoint wave/manifest glob validation, and SSRF-guarded browser MCP execution.

## Crates

| Crate | Package Name | Purpose |
|---|---|---|
| `board_ship/lease` | `board_ship_lease` | Atomic file-backed PR lease claiming, renewal, release, stale-TTL reclaim, and shard autoscale calculation. |
| `board_ship/disjoint` | `board_ship_disjoint` | Wave-plan and manifest disjointness checker with brace-aware glob overlap analysis. |
| `board_ship/browser_mcp` | `board_ship_browser_mcp` | SSRF-guarded URL policy enforcement, sensitive auth/cookie header stripping, and fenced MCP browser fetch wrapper. |

## CLI Reference

### 1. `board_ship/lease` (`board_ship_lease`)

All subcommands emit single-line JSON to `stdout`.

- `claim --lease-dir <dir> --pr <num> --holder <id> --ttl <sec>`
  Claims a missing or expired lease and returns a fresh random `lease_token`. Save the token for this acquisition. A successful renewal keeps it.
- `renew --lease-dir <dir> --pr <num> --holder <id> --lease-token <token> --ttl <sec>`
  Renews only the matching, unexpired acquisition.
- `release --lease-dir <dir> --pr <num> --holder <id> --lease-token <token>`
  Releases only the matching acquisition.
- `status --lease-dir <dir> --pr <num>`
  Reports holder, timestamps and staleness without exposing the token. An unreadable claim returns failure with `held: true`.
- `autoscale --queue-depth <n> --active-shards <n> [--prs-per-shard <n>]`
  Computes `desired_shards` and `delta` for shard autoscaling (default `--prs-per-shard 1`).

Use positive TTLs in seconds. Only isolated tests with `BLOOD_LEASE_TEST_MODE=1` can supply `--now <epoch_sec>` to claim, renew or status. Keep this variable unset in production.

Stop all legacy writers before upgrading. Unexpired tokenless leases still block claims until expiry. The OS releases the lock on process exit. Leave the `.pr_<num>.claim.lock` sentinel in place. Claims are published atomically, and the next claimant can repair an incomplete legacy record under the same lock.

### 2. `board_ship/disjoint` (`board_ship_disjoint`)

- `--version`
  Prints `board-ship-disjoint 0.1.0 (blood-native)`.
- `check-plan (--file <path> | --stdin)`
  Validates a wave-plan JSON document and checks all non-read-only epics for glob overlaps. Exit `0` when valid with zero overlaps, `1` otherwise.
- `check-manifest (--file <path> | --stdin)`
  Validates a manifest JSON document and checks for glob overlaps. Exit `0` when valid with zero overlaps, `1` otherwise.
- `globs-overlap <glob_a> <glob_b>`
  Returns `{"overlap":true}` or `{"overlap":false}` for a pair of glob patterns. The native checker includes directory prefixes ending in `**`, even where the Python comparison misses a shared descendant. It normalizes `.` after expanding braces.

### 3. `board_ship/browser_mcp` (`board_ship_browser_mcp`)

- `check-url --url <url>`
  Checks the URL and all DNS answers. Unresolved names, mixed public/private answers and blocked IPs exit `2`. A successful check exits `0` and applies only to this lookup.
- `strip-headers --headers-json <json>`
  Strips sensitive authorization/cookie/credential headers from a JSON header map and emits the sanitized result.
- `fetch --url <url> [--tool <name>] [--headers-json <json>] [--mcp-cmd <cmd>] [--mcp-arg <arg> ...]`
  Resolves the host again for this fetch, strips sensitive headers and requires a trusted, single-hop MCP transport. All redirects are blocked. Errors and malformed replies cannot produce fenced content.

For a single HTTP(S) GET, use the included Python standard-library adapter with `--mcp-cmd python --mcp-arg <absolute-path-to-pinned_fetch.py>`. It connects directly to the numeric pin, checks the socket peer and uses the original hostname for Host and TLS verification. It loads no subresources and limits the body to 256 KiB.

Only configure trusted executables. An external server must advertise `capabilities.experimental.board_ship_pinned_fetch_v1: {}` and `tools` at initialization. It must honor `connect_ip` without a second lookup, ignore proxy settings and enforce `follow_redirects: false` before connecting. The client requires a matching `resolved_ip`, unchanged `final_url`, empty `redirects`, numeric `http_status` and one text content item. A legacy server without this capability receives no tool call.

## Formal Verification (`pkg/verify`)

`pkg/verify` checks the abstract models below. The native Blood crate tests (`board_ship/lease`, `board_ship/disjoint`, `board_ship/browser_mcp`) exercise filesystem locking, acquisition tokens, glob overlap analysis, and MCP transport policy directly, while the retained Python security regression test (`tests/test_bb6_native_security_concurrency_interop.py`) covers `pinned_fetch.py` transport peer verification.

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

## Historical Windows benchmarks (before these fixes)

- **`board_ship/lease`**: `~12.0x` speedup over Python baseline; `0` double-claims across 16 concurrent processes.
- **`board_ship/disjoint`**: `91.24x` speedup (`657us` native latency).

## Static hazard checks

`.github/workflows/blood-ci.yml` enforces source-level hazard guards across all crates under `fractalpus-native/` on every PR and push:

- **Zero `std.Unsafe`** across all crates (outside approved `sys_ffi/` roots).
- **Zero unaudited crypto/TLS** (`std.crypto`, `pkg/tls`, `pkg/jwt`, `pkg/merkle`, `pkg/bls`, `pkg/kzg`, `pkg/secp256k1`).
- **Zero unseeded `std.Map` / `std.Set` / `std.OrderedMap`** on untrusted payloads (`std.SecureMap` is used where map lookups touch untrusted JSON).

## Running Tests

```bash
# Pure-Python security regression (pinned_fetch.py rejects changed peer before TLS)
pytest tests/test_bb6_native_security_concurrency_interop.py -k pinned_transport -v

# Native Blood crate suites (run in CI via .github/workflows/blood-ci.yml)
cd fractalpus-native
blood --db "${TMPDIR:-/tmp}/blood-db" test board_ship/lease
blood --db "${TMPDIR:-/tmp}/blood-db" test board_ship/disjoint
blood --db "${TMPDIR:-/tmp}/blood-db" test board_ship/browser_mcp
```

PowerShell equivalent (Windows):

```powershell
cd fractalpus-native
$bloodDb = Join-Path $env:TEMP 'blood-db'
blood --db $bloodDb test board_ship/lease
blood --db $bloodDb test board_ship/disjoint
blood --db $bloodDb test board_ship/browser_mcp
```

Set `BLOOD_BIN` (or `FRACTALPUS_BLOOD_BIN`) or ensure `blood` is on `PATH` to run native Blood crate tests.
