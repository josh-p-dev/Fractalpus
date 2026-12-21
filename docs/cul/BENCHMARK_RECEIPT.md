# CUL Benchmark Receipt (`cul_bench`)

Part of #1093 | Fixes #1096

## Summary

Real `--release` measurements collected on `windows/x86_64` using
[`crates/fractalpus-cul/src/bin/cul_bench.rs`](../../crates/fractalpus-cul/src/bin/cul_bench.rs)
at base commit `b7596a3`.

- **Command:**
  ```powershell
  cargo build --release --manifest-path crates/fractalpus-cul/Cargo.toml --bin cul_cli --bin cul_bench
  cargo run --release --manifest-path crates/fractalpus-cul/Cargo.toml --bin cul_bench
  ```
- **Kind:** `measured` (all numbers below come directly from the live binary run above; zero synthetic/extrapolated figures).
- **Note on scope:** `inproc_seat_choose` and `concurrent_disjoint_surfaces` measure pure in-memory `Seat::choose(&fixture(), now_us)` scheduling throughput without OS input injection or display capture. `subprocess_cul_cli_status` measures real process-spawn + CLI execution latency of `cul_cli.exe status --json`.

## Measured Results (`--release`)

| Benchmark | Threads | Iters | OK | p50 (ms) | p95 (ms) | p99 (ms) | Measured Hz | Status |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| `subprocess_cul_cli_status (cul_cli.exe)` | 1 | 30 | 30 | 7.616400 | 14.939200 | 17.102800 | 124.08 | ok |
| `inproc_seat_choose` | 1 | 100000 | 100000 | 0.000100 | 0.000200 | 0.000200 | 11266843.93 | ok |
| `concurrent_disjoint_surfaces (4T)` | 4 | 200000 | 200000 | 0.000100 | 0.000100 | 0.000200 | 42574025.59 | ok |

## Raw JSON Output

```json
{"os":"windows","arch":"x86_64","benchmarks":[{"label":"subprocess_cul_cli_status (cul_cli.exe)","kind":"measured","skipped_reason":null,"iterations":30,"threads":1,"ok_count":30,"total_ms":241.782,"min_ms":4.500100,"mean_ms":8.058743,"p50_ms":7.616400,"p95_ms":14.939200,"p99_ms":17.102800,"max_ms":17.102800,"hz":124.08},{"label":"inproc_seat_choose","kind":"measured","skipped_reason":null,"iterations":100000,"threads":1,"ok_count":100000,"total_ms":8.876,"min_ms":0.000100,"mean_ms":0.000109,"p50_ms":0.000100,"p95_ms":0.000200,"p99_ms":0.000200,"max_ms":0.000700,"hz":11266843.93},{"label":"concurrent_disjoint_surfaces (4T)","kind":"measured","skipped_reason":null,"iterations":200000,"threads":4,"ok_count":200000,"total_ms":4.698,"min_ms":0.000000,"mean_ms":0.000100,"p50_ms":0.000100,"p95_ms":0.000100,"p99_ms":0.000200,"max_ms":0.000700,"hz":42574025.59}]}
```

## CLI Flags

- `--json`: emit JSON only (for machine parsing)
- `--subprocess-iters <N>`: iterations for `cul_cli status --json` (default: `30`)
- `--inproc-iters <N>`: iterations for `Seat::choose` loop (default: `100000`)
- `--concurrent-threads <N>`: threads for disjoint-surface dispatch (default: `4`)
- `--concurrent-iters <N>`: iterations per thread (default: `50000`)
