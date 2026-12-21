# Shared World-State Delta/Subscription Benchmark over `culd` (`[P-9b]`, Issue #1147)

Part of #1093 | Closes #1147

- **Branch:** `feat/cul-p9b-worldstate-bench-1147`
- **Binary:** `crates/fractalpus-cul/src/bin/culd.rs` (zero new dependencies)
- **Platform:** `windows/x86_64`
- **IPC Protocol Additions:**
  - `UPSERT_SURFACE <id> <x> <y> <w> <h> <visible>` -> `OK rev=<u64> gen=<u64> checksum=<u64>`
  - `DELTA <since_rev>` -> `OK rev=<u64> base=<u64> dirty=<usize> surfaces=<usize> last_id=<u64> last_x=<i32> last_y=<i32> checksum=<u64> updated=<u64>`
- **Atomicity / Torn-Read Check:** Every mutation and delta read acquires a single mutex protecting `WorldState` and snapshot metadata, computing a deterministic 64-bit FNV-1a checksum over `(rev, dirty, surface_count, last_surface_id, last_x, last_y)`. Reader agents recompute the checksum on every `DELTA` response and assert monotonic `rev >= last_rev`.

## Benchmark Receipt (Release)

Command:
```powershell
cargo run --release --manifest-path D:\Fractalpus-wt-p9b-worldstate-bench\crates\fractalpus-cul\Cargo.toml --bin culd -- --ws-bench
```

Exit code: `0`

Output:
```text
culd ws-bench: writers=2 readers=4 writes=4000 reads=8000 updates_observed=6720 torn_reads=0 final_rev=4000 total_ms=403.35 p50_us=142.10 p95_us=244.70 p99_us=285.70 hz=29751
```

| Metric | Value |
| :--- | :--- |
| Writers | `2` |
| Readers | `4` |
| Total Writes | `4,000` (`final_rev=4000`) |
| Total Reads (`DELTA`) | `8,000` |
| Updates Observed | `6,720` |
| Torn Reads | `0` |
| Total Time | `403.35 ms` |
| p50 Latency | `142.10 us` |
| p95 Latency | `244.70 us` |
| p99 Latency | `285.70 us` |
| Aggregate Throughput | `29,751 Hz` |

## Unit Test Verification

Command:
```powershell
cargo test --manifest-path D:\Fractalpus-wt-p9b-worldstate-bench\crates\fractalpus-cul\Cargo.toml --bin culd
```

Exit code: `0` (`2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.09s`)

## CLI Flags

- `--ws-bench`: run concurrent shared world-state delta benchmark over live TCP loopback `culd`
- `--ws-writers <N>`: concurrent writer agents (default: `2`)
- `--ws-readers <N>`: concurrent reader agents (default: `4`)
- `--ws-iters <N>`: operations per agent (default: `2000`)

## Honest Scope Note

- `unit_verified` + `live_verified` over real OS TCP loopback (`127.0.0.1:0`, `TCP_NODELAY`) in a single host process.
- Does not involve cross-machine networking or OS display capture.
