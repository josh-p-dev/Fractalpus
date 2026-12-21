# End-to-End Python `CuldClient` -> `culd` Bridge Receipt (`[P-8b]`, Issue #1140)

- **Epic:** `[MEGA-EPIC P]` (#1093)
- **Issue:** #1140 (`Part of #1093`, `Closes #1140`); supersedes live-measurement gap from `[P-7d]` / #1129
- **Branch:** `feat/cul-p8b-live-bench`
- **Test Harness:** [`tests/test_culd_e2e_bench.py`](../../tests/test_culd_e2e_bench.py)
- **Client:** `fractalpus.cul.culd_client.CuldClient` (persistent TCP loopback, `TCP_NODELAY`)
- **Daemon Protocol:** `crates/fractalpus-cul/src/bin/culd.rs` (`PING`, `STATUS`, `SNAPSHOT`, `SHUTDOWN`, `ERR UNKNOWN_CMD`)
- **Built Binary:** `crates/fractalpus-cul/target/release/culd.exe` (`271,872` bytes, release profile; auto-discovered by Cargo without modifying `Cargo.toml`)

## Baseline Comparison

| Path | Throughput | Source |
| :--- | :--- | :--- |
| Subprocess baseline | `124.08 Hz` | Existing CUL subprocess baseline |
| Rust-to-Rust `culd --bench` (release, 10,000 iters) | `20,252 Hz` (`p50=44.60 us`, `p95=88.10 us`, `p99=110.80 us`) | [`docs/cul/CULD_IPC_RECEIPT.md`](./CULD_IPC_RECEIPT.md) |
| Python `CuldClient` -> live `culd.exe` (`--release`, 1,000 iters) | **`18,843 Hz`** (`p50=46.30 us`, `p95=97.70 us`, `p99=120.90 us`, `total_ms=53.07`, **`151.9x`** vs baseline) | Live E2E receipt below (`[P-8b]`, #1140) |

> **Prior `[P-7d]` / #1129 note:** On `feat/cul-p7d-e2e-bench`, `test_culd_live_e2e_keepalive_bench` was honestly skipped (`1 passed, 1 skipped in 0.34s`) because `culd.exe` was not built in that environment.

## Live Build & Verification Receipt

### 1. Release Build

Command:
```powershell
Set-Location D:\Fractalpus-wt-p8b-live-bench
cargo build --release --manifest-path crates/fractalpus-cul/Cargo.toml --bin culd
```

Exit code: `0`

Output:
```text
   Compiling fractalpus-cul v0.1.0 (D:\Fractalpus-wt-p8b-live-bench\crates\fractalpus-cul)
    Finished `release` profile [optimized] target(s) in 5.34s
```

Built binary: `D:\Fractalpus-wt-p8b-live-bench\crates\fractalpus-cul\target\release\culd.exe` (`271872` bytes)

### 2. Live E2E Keep-Alive Benchmark

Command:
```powershell
Set-Location D:\Fractalpus-wt-p8b-live-bench
$env:PYTHONPATH = "D:\Fractalpus-wt-p8b-live-bench"
pytest tests/test_culd_e2e_bench.py -v -s
```

Exit code: `0`

Verbatim output:
```text
============================= test session starts =============================
platform win32 -- Python 3.13.2, pytest-9.0.2, pluggy-1.5.0
rootdir: D:\Fractalpus-wt-p8b-live-bench
configfile: pyproject.toml
plugins: anyio-4.12.1, Faker-40.11.0, hydra-core-1.3.2, asyncio-1.3.0, cov-7.0.0, mock-3.15.1, timeout-2.4.0, respx-0.22.0, typeguard-4.5.1
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collected 2 items

tests\test_culd_e2e_bench.py .py->culd live bench: iters=1000 total_ms=53.07 p50_us=46.30 p95_us=97.70 p99_us=120.90 hz=18843 vs_baseline=151.9x
.

============================== 2 passed in 0.79s ==============================
```

- `test_culd_client_mock_loopback_bench`: **PASSED** (validates `CuldClient` keep-alive `PING`/`STATUS`/`SNAPSHOT`/`SHUTDOWN`/`ERR UNKNOWN_CMD` wire protocol and `p50 <= p95 <= p99` / Hz calculations against an in-process loopback server).
- `test_culd_live_e2e_keepalive_bench`: **PASSED** (spawned live `crates/fractalpus-cul/target/release/culd.exe` on an ephemeral `127.0.0.1:<port>`, ran 1,000 keep-alive `PING` round-trips, measured `total_ms=53.07`, `p50_us=46.30`, `p95_us=97.70`, `p99_us=120.90`, `hz=18843`, `vs_baseline=151.9x`, asserted `hz > 124.08`, and cleanly issued `SHUTDOWN`).

## Honesty Ladder

- **Built:** `culd.exe` release binary compiled cleanly (`exit 0`, `crates/fractalpus-cul/target/release/culd.exe`).
- **Measured Live (local loopback):** Python `CuldClient` -> live `culd.exe` keep-alive `PING` benchmark executed and passed (`18,843 Hz`, `p50=46.30 us`, `p95=97.70 us`, `p99=120.90 us`, `151.9x` vs subprocess baseline).

## Re-running Against a Built `culd.exe`

```powershell
cargo build --release --manifest-path crates/fractalpus-cul/Cargo.toml --bin culd
pytest tests/test_culd_e2e_bench.py -v -s
```
`test_culd_live_e2e_keepalive_bench` automatically discovers `target/release/culd.exe` (or `crates/fractalpus-cul/target/release/culd.exe`), spawns it on an ephemeral `127.0.0.1:<port>`, runs 1,000 keep-alive `PING` round-trips, prints `p50_us`/`p95_us`/`p99_us`/`hz`/`vs_baseline`, asserts `hz > 124.08`, and cleanly issues `SHUTDOWN`.
