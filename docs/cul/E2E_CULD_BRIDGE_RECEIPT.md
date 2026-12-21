# End-to-End Python `CuldClient` -> `culd` Bridge Receipt (`[P-7d]`, Issue #1129)

- **Epic:** `[MEGA-EPIC P]` (#1093)
- **Issue:** #1129 (`Part of #1093`, `Fixes #1129`)
- **Branch:** `feat/cul-p7d-e2e-bench`
- **Test Harness:** [`tests/test_culd_e2e_bench.py`](../../tests/test_culd_e2e_bench.py)
- **Client:** `fractalpus.cul.culd_client.CuldClient` (persistent TCP loopback, `TCP_NODELAY`)
- **Daemon Protocol:** `crates/fractalpus-cul/src/bin/culd.rs` (`PING`, `STATUS`, `SNAPSHOT`, `SHUTDOWN`, `ERR UNKNOWN_CMD`)

## Baseline Comparison

| Path | Throughput | Source |
| :--- | :--- | :--- |
| Subprocess baseline | `124.08 Hz` | Existing CUL subprocess baseline |
| Rust-to-Rust `culd --bench` (release, 10,000 iters) | `20,252 Hz` (`p50=44.60 us`, `p95=88.10 us`, `p99=110.80 us`) | [`docs/cul/CULD_IPC_RECEIPT.md`](./CULD_IPC_RECEIPT.md) |
| Python `CuldClient` -> live `culd.exe` | **Not measured in this environment** (`culd.exe` not built) | Honest skip via `pytest.skip(...)` |

## Verification Receipt

Command:
```powershell
Set-Location D:\Fractalpus-wt-p7d-e2e-bench
$env:PYTHONPATH = "D:\Fractalpus-wt-p7d-e2e-bench"
pytest tests/test_culd_e2e_bench.py -v -s
```

Exit code: `0`

Output:
```text
collected 2 items

tests\test_culd_e2e_bench.py .s

======================== 1 passed, 1 skipped in 0.34s =========================
```

- `test_culd_client_mock_loopback_bench`: **PASSED** (validates `CuldClient` keep-alive `PING`/`STATUS`/`SNAPSHOT`/`SHUTDOWN`/`ERR UNKNOWN_CMD` wire protocol and `p50 <= p95 <= p99` / Hz calculations against an in-process loopback server).
- `test_culd_live_e2e_keepalive_bench`: **SKIPPED** (`culd binary not built (target/release/culd.exe absent)`). No live Python -> `culd.exe` latency/Hz numbers were fabricated.

## Re-running Against a Built `culd.exe`

Once `culd` is compiled in release mode:
```powershell
cargo build --release --manifest-path crates/fractalpus-cul/Cargo.toml --bin culd
pytest tests/test_culd_e2e_bench.py -v -s
```
`test_culd_live_e2e_keepalive_bench` will automatically discover `target/release/culd.exe` (or `crates/fractalpus-cul/target/release/culd.exe`), spawn it on an ephemeral `127.0.0.1:<port>`, run 1,000 keep-alive `PING` round-trips, print `p50_us`/`p95_us`/`p99_us`/`hz`/`vs_baseline`, assert `hz > 124.08`, and cleanly issue `SHUTDOWN`.
