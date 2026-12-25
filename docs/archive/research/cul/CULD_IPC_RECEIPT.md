# `culd` TCP Loopback IPC Receipt (`[P-4a]`, Issue #1108)

- **Branch:** `feat/cul-p4a-culd`
- **Binary:** `crates/fractalpus-cul/src/bin/culd.rs` (zero new dependencies)
- **Wraps:** `WorldState` + `MultiSurfaceArbiter` over `std::net::TcpListener` (`127.0.0.1:0`, `TCP_NODELAY`)
- **Wire Protocol:** line-delimited text commands (`PING`, `STATUS`, `SNAPSHOT`, `SHUTDOWN`)

## Benchmark Receipt (Release)

Command:
```powershell
cargo run --release --manifest-path crates/fractalpus-cul/Cargo.toml --bin culd -- --bench
```

Exit code: `0`

Output:
```text
culd bench: iters=10000 total_ms=493.78 p50_us=44.60 p95_us=88.10 p99_us=110.80 hz=20252
```

| Metric | Value |
| :--- | :--- |
| Iterations | `10,000` |
| Total Time | `493.78 ms` |
| p50 Latency | `44.60 us` |
| p95 Latency | `88.10 us` |
| p99 Latency | `110.80 us` |
| Throughput | `20,252 Hz` (>> 1,000 Hz target) |
