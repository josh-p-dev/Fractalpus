//! Persistent resident daemon (`ghost-handsd`) wrapping `WorldState` and
//! `MultiSurfaceArbiter` over low-latency TCP loopback IPC (`127.0.0.1:<port>`)
//! and optional Windows Named Pipe JSON-lines IPC (`\\.\pipe\<name>`).
//!
//! Supports both the lightweight plain-text wire protocol:
//! - `PING`     -> `PONG`
//! - `STATUS`   -> `OK rev=<u64> surfaces=<usize> disjoint_ops=<u64> object_ops=<u64> requests=<u64>`
//! - `SNAPSHOT` -> `OK rev=<u64> tile_size=<u32> dirty=<usize> surfaces=<usize>`
//! - `UPSERT_SURFACE <id> <x> <y> <w> <h> <visible>` -> `OK rev=<u64> gen=<u64> checksum=<u64>`
//! - `DELTA <since_rev>` -> `OK rev=<u64> base=<u64> dirty=<usize> surfaces=<usize> last_id=<u64> last_x=<i32> last_y=<i32> checksum=<u64> updated=<u64>`
//! - `ROUTER_STATUS` -> `OK policy=deny post_message_ops=<u64> uia_invoke_ops=<u64> bm_click_ops=<u64> wm_char_ops=<u64> last_surface=<u64>`
//! - `ROUTE_ACTION <surface_id> <action> [opt_in]` -> `OK channel=<post_message_w|uia_invoke_pattern> surface=<u64> action=<action> fallback=<0|1>`
//! - `POST_MESSAGE <surface_id> <BM_CLICK|WM_CHAR> [arg]` -> `OK channel=post_message_w surface=<u64> msg=<msg> code=<code> [char_code=<u32>] fallback=0`
//! - `SHUTDOWN` -> `OK BYE` (triggers clean server loop exit)
//!
//! And the versioned JSON-lines protocol (`ghost-handsd-ipc` v1), auto-detected per line
//! whenever the trimmed line starts with `{`:
//! - Request:  `{"v":1,"id":"...","op":"...","params":{...}}`
//! - Response: `{"v":1,"id":"...","ok":true,"result":{...}}`
//!   or        `{"v":1,"id":"...","ok":false,"error":"..."}`

use std::path::PathBuf;

use serde_json::json;

#[path = "ghost_handsd_cells/bench.rs"]
mod bench;
#[path = "ghost_handsd_cells/bench_av_proofs.rs"]
mod bench_av_proofs;
#[path = "ghost_handsd_cells/capture.rs"]
mod capture;
#[path = "ghost_handsd_cells/desktops.rs"]
mod desktops;
#[path = "ghost_handsd_cells/input.rs"]
mod input;
#[path = "ghost_handsd_cells/protocol.rs"]
mod protocol;
#[path = "ghost_handsd_cells/server.rs"]
mod server;
#[path = "ghost_handsd_cells/shm_ipc.rs"]
mod shm_ipc;
#[path = "ghost_handsd_cells/state.rs"]
mod state;
#[path = "ghost_handsd_cells/temporal_ring_rpc.rs"]
mod temporal_ring_rpc;
#[cfg(test)]
#[path = "ghost_handsd_cells/tests.rs"]
mod tests;

pub use bench::{
    bench_dxgi_4k_dirty_tiles_hz, bench_human_preempt_us, bench_input_batch_hz, run_bench,
    run_ws_bench, BenchResult, LiveDxgiBenchResult, LiveInputBatchBenchResult,
    LivePreemptBenchResult, WsBenchResult,
};
#[cfg(all(windows, feature = "windows_live"))]
use server::run_pipe_server;
use server::run_server;
pub use server::{spawn_server, spawn_server_dry_run};
pub use state::{GhostHandsdActionBackend, DaemonState, DynamicSurfaceAllowlist};

const IPC_VERSION: u64 = 1;
const DEFAULT_BIND: &str = "127.0.0.1:0";
const DEFAULT_BENCH_ITERS: usize = 10_000;
const DEFAULT_BENCH_INPUT_BATCH_ITERS: usize = 1_000;
const DEFAULT_BENCH_DXGI_4K_ITERS: usize = 120;
const DEFAULT_BENCH_HUMAN_PREEMPT_ITERS: usize = 500;
const DEFAULT_TILE_SIZE: u32 = 64;
const BM_CLICK: u32 = 0x00F5;
const WM_CHAR: u32 = 0x0102;
const DEFAULT_UIA_TIMEOUT_MS: u64 = 1_500;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut bind_addr = DEFAULT_BIND.to_string();
    let mut pipe_name: Option<String> = None;
    let mut kill_switch_path: Option<PathBuf> = None;
    let mut dry_run = !cfg!(all(windows, feature = "windows_live"));
    let mut bench_iters: Option<usize> = None;
    let mut ws_bench = false;
    let mut ws_writers: usize = 2;
    let mut ws_readers: usize = 4;
    let mut ws_iters: usize = 2_000;
    let mut bench_input_batch_iters: Option<usize> = None;
    let mut bench_dxgi_4k_iters: Option<usize> = None;
    let mut bench_human_preempt_iters: Option<usize> = None;
    let mut bench_all_live = false;
    let mut emit_tone_hz: Option<f64> = None;
    let mut duration_ms: u64 = 4_000;
    let mut wasapi_proof_p2 = false;
    let mut av_sync_proof_p5 = false;
    let mut repo_root: Option<PathBuf> = None;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--bind" => {
                if let Some(val) = args.get(i + 1) {
                    bind_addr = val.clone();
                    i += 2;
                    continue;
                }
                eprintln!("error: --bind requires an address argument");
                std::process::exit(2);
            }
            "--pipe" => {
                if let Some(val) = args.get(i + 1) {
                    pipe_name = Some(val.clone());
                    i += 2;
                    continue;
                }
                eprintln!(
                    "error: --pipe requires a Windows named pipe path (e.g. \\\\.\\pipe\\ghost-handsd)"
                );
                std::process::exit(2);
            }
            "--kill-switch-path" => {
                if let Some(val) = args.get(i + 1) {
                    kill_switch_path = Some(PathBuf::from(val));
                    i += 2;
                    continue;
                }
                eprintln!("error: --kill-switch-path requires a filesystem path argument");
                std::process::exit(2);
            }
            "--dry-run" => {
                dry_run = true;
                i += 1;
                continue;
            }
            "--bench" => {
                if let Some(next) = args.get(i + 1) {
                    if let Ok(n) = next.parse::<usize>() {
                        bench_iters = Some(n);
                        i += 2;
                        continue;
                    }
                }
                bench_iters = Some(DEFAULT_BENCH_ITERS);
                i += 1;
                continue;
            }
            "--ws-bench" => {
                ws_bench = true;
                i += 1;
                continue;
            }
            "--ws-writers" => {
                if let Some(n) = args.get(i + 1).and_then(|s| s.parse::<usize>().ok()) {
                    ws_writers = n;
                    i += 2;
                    continue;
                }
                eprintln!("error: --ws-writers requires a positive integer");
                std::process::exit(2);
            }
            "--ws-readers" => {
                if let Some(n) = args.get(i + 1).and_then(|s| s.parse::<usize>().ok()) {
                    ws_readers = n;
                    i += 2;
                    continue;
                }
                eprintln!("error: --ws-readers requires a positive integer");
                std::process::exit(2);
            }
            "--ws-iters" => {
                if let Some(n) = args.get(i + 1).and_then(|s| s.parse::<usize>().ok()) {
                    ws_iters = n;
                    i += 2;
                    continue;
                }
                eprintln!("error: --ws-iters requires a positive integer");
                std::process::exit(2);
            }
            "--bench-input-batch" => {
                if let Some(next) = args.get(i + 1) {
                    if let Ok(n) = next.parse::<usize>() {
                        bench_input_batch_iters = Some(n);
                        i += 2;
                        continue;
                    }
                }
                bench_input_batch_iters = Some(DEFAULT_BENCH_INPUT_BATCH_ITERS);
                i += 1;
                continue;
            }
            "--bench-dxgi-4k" => {
                if let Some(next) = args.get(i + 1) {
                    if let Ok(n) = next.parse::<usize>() {
                        bench_dxgi_4k_iters = Some(n);
                        i += 2;
                        continue;
                    }
                }
                bench_dxgi_4k_iters = Some(DEFAULT_BENCH_DXGI_4K_ITERS);
                i += 1;
                continue;
            }
            "--bench-human-preempt" => {
                if let Some(next) = args.get(i + 1) {
                    if let Ok(n) = next.parse::<usize>() {
                        bench_human_preempt_iters = Some(n);
                        i += 2;
                        continue;
                    }
                }
                bench_human_preempt_iters = Some(DEFAULT_BENCH_HUMAN_PREEMPT_ITERS);
                i += 1;
                continue;
            }
            "--bench-all-live" => {
                bench_all_live = true;
                i += 1;
                continue;
            }
            "--emit-tone-hz" => {
                if let Some(hz) = args.get(i + 1).and_then(|s| s.parse::<f64>().ok()) {
                    emit_tone_hz = Some(hz);
                    i += 2;
                    continue;
                }
                eprintln!("error: --emit-tone-hz requires a numeric frequency in Hz");
                std::process::exit(2);
            }
            "--duration-ms" => {
                if let Some(ms) = args.get(i + 1).and_then(|s| s.parse::<u64>().ok()) {
                    duration_ms = ms;
                    i += 2;
                    continue;
                }
                eprintln!("error: --duration-ms requires a non-negative integer");
                std::process::exit(2);
            }
            "--wasapi-proof-p2" => {
                wasapi_proof_p2 = true;
                i += 1;
                continue;
            }
            "--av-sync-proof-p5" => {
                av_sync_proof_p5 = true;
                i += 1;
                continue;
            }
            "--repo-root" => {
                if let Some(val) = args.get(i + 1) {
                    repo_root = Some(PathBuf::from(val));
                    i += 2;
                    continue;
                }
                eprintln!("error: --repo-root requires a filesystem path argument");
                std::process::exit(2);
            }
            "--version" | "-V" => {
                let want_json = args.iter().any(|a| a == "--json");
                let windows_live = cfg!(all(windows, feature = "windows_live"));
                if want_json {
                    println!(
                        "{}",
                        json!({
                            "binary": "ghost-handsd",
                            "version": "0.1.0",
                            "windows_live": windows_live,
                            "rpc_version": IPC_VERSION,
                            "ipc_version": IPC_VERSION,
                            "pipe_overlapped": true,
                            "shm_ring": true,
                        })
                    );
                } else {
                    println!("ghost-handsd 0.1.0 (windows_live={windows_live}; rpc=v{IPC_VERSION})");
                }
                return;
            }
            "--json" if args.iter().any(|a| a == "--version" || a == "-V") => {
                i += 1;
                continue;
            }
            "--help" | "-h" => {
                println!(
                    "Usage: ghost-handsd [--version|-V [--json]] [--bind <addr>] [--pipe \\\\.\\pipe\\<name>] [--kill-switch-path <path>] [--dry-run] [--bench [N]] [--ws-bench [--ws-writers N] [--ws-readers N] [--ws-iters N]] [--bench-input-batch [N]] [--bench-dxgi-4k [N]] [--bench-human-preempt [N]] [--bench-all-live] [--emit-tone-hz <f64> [--duration-ms <u64>]] [--wasapi-proof-p2] [--av-sync-proof-p5 [--repo-root <path>]]"
                );
                return;
            }
            other => {
                eprintln!("error: unknown argument '{other}'");
                std::process::exit(2);
            }
        }
    }

    if let Some(hz) = emit_tone_hz {
        match bench_av_proofs::run_emit_tone(hz, duration_ms) {
            Ok(()) => {
                println!(
                    "{}",
                    json!({
                        "op": "emit_tone",
                        "hz": hz,
                        "duration_ms": duration_ms,
                        "passed": true,
                    })
                );
                return;
            }
            Err(err) => {
                println!(
                    "{}",
                    json!({
                        "op": "emit_tone",
                        "hz": hz,
                        "duration_ms": duration_ms,
                        "passed": false,
                        "error": err,
                    })
                );
                std::process::exit(1);
            }
        }
    }

    if wasapi_proof_p2 {
        let (receipt, passed) = bench_av_proofs::run_wasapi_proof_p2();
        println!("{}", receipt);
        if !passed {
            std::process::exit(1);
        }
        return;
    }

    if av_sync_proof_p5 {
        let root = repo_root
            .unwrap_or_else(|| std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
        let (receipt, passed) = bench_av_proofs::run_av_sync_proof_p5(&root);
        println!("{}", receipt);
        if !passed {
            std::process::exit(1);
        }
        return;
    }

    if bench_all_live {
        let ib = bench_input_batch_hz(bench_input_batch_iters.unwrap_or(DEFAULT_BENCH_INPUT_BATCH_ITERS));
        let dx = bench_dxgi_4k_dirty_tiles_hz(bench_dxgi_4k_iters.unwrap_or(DEFAULT_BENCH_DXGI_4K_ITERS));
        let hp = bench_human_preempt_us(bench_human_preempt_iters.unwrap_or(DEFAULT_BENCH_HUMAN_PREEMPT_ITERS));
        let mut all_passed = true;
        let ib_val = match ib {
            Ok(r) => {
                all_passed &= r.passed;
                json!(r)
            }
            Err(e) => {
                all_passed = false;
                json!({ "passed": false, "error": e.to_string() })
            }
        };
        let dx_val = match dx {
            Ok(r) => {
                all_passed &= r.passed;
                json!(r)
            }
            Err(e) => {
                all_passed = false;
                json!({ "passed": false, "error": e.to_string() })
            }
        };
        let hp_val = match hp {
            Ok(r) => {
                all_passed &= r.passed;
                json!(r)
            }
            Err(e) => {
                all_passed = false;
                json!({ "passed": false, "error": e.to_string() })
            }
        };
        println!(
            "{}",
            json!({
                "input_batch": ib_val,
                "dxgi_4k": dx_val,
                "human_preempt": hp_val,
                "passed": all_passed,
            })
        );
        if !all_passed {
            std::process::exit(1);
        }
        return;
    }

    if let Some(iters) = bench_input_batch_iters {
        match bench_input_batch_hz(iters) {
            Ok(res) => {
                println!("{}", json!(res));
                if !res.passed {
                    std::process::exit(1);
                }
            }
            Err(err) => {
                eprintln!("bench-input-batch failed: {err}");
                std::process::exit(1);
            }
        }
        return;
    }

    if let Some(iters) = bench_dxgi_4k_iters {
        match bench_dxgi_4k_dirty_tiles_hz(iters) {
            Ok(res) => {
                println!("{}", json!(res));
                if !res.passed {
                    std::process::exit(1);
                }
            }
            Err(err) => {
                eprintln!("bench-dxgi-4k failed: {err}");
                std::process::exit(1);
            }
        }
        return;
    }

    if let Some(iters) = bench_human_preempt_iters {
        match bench_human_preempt_us(iters) {
            Ok(res) => {
                println!("{}", json!(res));
                if !res.passed {
                    std::process::exit(1);
                }
            }
            Err(err) => {
                eprintln!("bench-human-preempt failed: {err}");
                std::process::exit(1);
            }
        }
        return;
    }

    if ws_bench {
        match run_ws_bench(ws_writers, ws_readers, ws_iters) {
            Ok(res) => {
                println!(
                    "ghost-handsd ws-bench: writers={} readers={} writes={} reads={} updates_observed={} torn_reads={} final_rev={} total_ms={:.2} p50_us={:.2} p95_us={:.2} p99_us={:.2} hz={:.0}",
                    res.writers,
                    res.readers,
                    res.writes_total,
                    res.reads_total,
                    res.updates_observed,
                    res.torn_reads,
                    res.final_rev,
                    res.total_ms,
                    res.p50_us,
                    res.p95_us,
                    res.p99_us,
                    res.hz
                );
                if res.torn_reads != 0 {
                    std::process::exit(1);
                }
            }
            Err(err) => {
                eprintln!("ws-bench failed: {err}");
                std::process::exit(1);
            }
        }
        return;
    }

    if let Some(iters) = bench_iters {
        match run_bench(iters) {
            Ok(res) => {
                println!(
                    "ghost-handsd bench: iters={} total_ms={:.2} p50_us={:.2} p95_us={:.2} p99_us={:.2} hz={:.0}",
                    res.iterations, res.total_ms, res.p50_us, res.p95_us, res.p99_us, res.hz
                );
            }
            Err(err) => {
                eprintln!("bench failed: {err}");
                std::process::exit(1);
            }
        }
        return;
    }

    if let Some(pipe) = pipe_name {
        #[cfg(all(windows, feature = "windows_live"))]
        {
            if let Err(err) = run_pipe_server(&pipe, dry_run, kill_switch_path.clone()) {
                eprintln!("pipe server failed: {err}");
                std::process::exit(1);
            }
            return;
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            eprintln!("error: --pipe '{pipe}' requires Windows with --features windows_live");
            std::process::exit(2);
        }
    }

    if let Err(err) = run_server(&bind_addr, dry_run, kill_switch_path) {
        eprintln!("server failed: {err}");
        std::process::exit(1);
    }
}
