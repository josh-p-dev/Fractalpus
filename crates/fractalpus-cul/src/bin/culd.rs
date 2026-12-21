//! Persistent resident daemon (`culd`) wrapping `WorldState` and
//! `MultiSurfaceArbiter` over low-latency TCP loopback IPC (`127.0.0.1:<port>`).
//!
//! Zero external dependencies: uses `std::net::TcpListener` with `TCP_NODELAY`
//! and a lightweight line-delimited wire protocol:
//! - `PING`     -> `PONG`
//! - `STATUS`   -> `OK rev=<u64> surfaces=<usize> disjoint_ops=<u64> object_ops=<u64> requests=<u64>`
//! - `SNAPSHOT` -> `OK rev=<u64> tile_size=<u32> dirty=<usize> surfaces=<usize>`
//! - `SHUTDOWN` -> `OK BYE` (triggers clean server loop exit)

use std::io::{self, BufRead, BufReader, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use fractalpus_cul::seat::multi_surface::MultiSurfaceArbiter;
use fractalpus_cul::world_state::WorldState;

const DEFAULT_BIND: &str = "127.0.0.1:0";
const DEFAULT_BENCH_ITERS: usize = 10_000;
const DEFAULT_TILE_SIZE: u32 = 64;

/// Shared resident state served by `culd`.
pub struct DaemonState {
    pub world_state: Mutex<WorldState>,
    pub arbiter: MultiSurfaceArbiter,
    pub requests_served: AtomicU64,
    pub shutdown: AtomicBool,
}

impl Default for DaemonState {
    fn default() -> Self {
        Self::new(DEFAULT_TILE_SIZE)
    }
}

impl DaemonState {
    pub fn new(tile_size: u32) -> Self {
        Self {
            world_state: Mutex::new(WorldState::new(tile_size)),
            arbiter: MultiSurfaceArbiter::new(),
            requests_served: AtomicU64::new(0),
            shutdown: AtomicBool::new(false),
        }
    }

    pub fn handle_command(&self, raw: &str) -> (String, bool) {
        let cmd = raw.trim();
        let req_count = self.requests_served.fetch_add(1, Ordering::Relaxed) + 1;

        match cmd {
            "PING" => ("PONG".to_string(), false),
            "STATUS" => {
                let rev = self
                    .world_state
                    .lock()
                    .unwrap_or_else(|p| p.into_inner())
                    .revision();
                let surfaces = self.arbiter.active_surface_count();
                let disjoint_ops = self.arbiter.disjoint_ops();
                let object_ops = self.arbiter.object_ops();
                (
                    format!(
                        "OK rev={rev} surfaces={surfaces} disjoint_ops={disjoint_ops} object_ops={object_ops} requests={req_count}"
                    ),
                    false,
                )
            }
            "SNAPSHOT" => {
                let (rev, tile_size, dirty) = {
                    let ws = self.world_state.lock().unwrap_or_else(|p| p.into_inner());
                    (ws.revision(), ws.tile_size(), ws.dirty_tiles().len())
                };
                let surfaces = self.arbiter.active_surface_count();
                (
                    format!(
                        "OK rev={rev} tile_size={tile_size} dirty={dirty} surfaces={surfaces}"
                    ),
                    false,
                )
            }
            "SHUTDOWN" => {
                self.shutdown.store(true, Ordering::Release);
                ("OK BYE".to_string(), true)
            }
            _ => ("ERR UNKNOWN_CMD".to_string(), false),
        }
    }
}

/// Handle a single TCP client connection until EOF or `SHUTDOWN`.
fn handle_client(stream: TcpStream, state: Arc<DaemonState>, local_addr: SocketAddr) {
    let _ = stream.set_nodelay(true);
    let mut writer = match stream.try_clone() {
        Ok(s) => s,
        Err(_) => return,
    };
    let mut reader = BufReader::new(stream);
    let mut line = String::with_capacity(64);

    loop {
        line.clear();
        match reader.read_line(&mut line) {
            Ok(0) | Err(_) => break,
            Ok(_) => {
                let (reply, should_shutdown) = state.handle_command(&line);
                if writeln!(writer, "{reply}").is_err() || writer.flush().is_err() {
                    break;
                }
                if should_shutdown {
                    // Wake the blocking accept() call so the server exits promptly.
                    let _ = TcpStream::connect_timeout(&local_addr, Duration::from_millis(50));
                    break;
                }
            }
        }
    }
}

/// Start a resident TCP loopback server bound to `bind_addr`.
/// Returns the bound `SocketAddr`, shared `DaemonState`, and server thread handle.
pub fn spawn_server(
    bind_addr: &str,
) -> io::Result<(SocketAddr, Arc<DaemonState>, thread::JoinHandle<()>)> {
    let listener = TcpListener::bind(bind_addr)?;
    let local_addr = listener.local_addr()?;
    let state = Arc::new(DaemonState::default());
    let server_state = Arc::clone(&state);

    let handle = thread::spawn(move || {
        for incoming in listener.incoming() {
            if server_state.shutdown.load(Ordering::Acquire) {
                break;
            }
            let stream = match incoming {
                Ok(s) => s,
                Err(_) => continue,
            };
            if server_state.shutdown.load(Ordering::Acquire) {
                break;
            }
            let client_state = Arc::clone(&server_state);
            thread::spawn(move || handle_client(stream, client_state, local_addr));
        }
    });

    Ok((local_addr, state, handle))
}

/// Run a persistent TCP loopback server in the current thread.
fn run_server(bind_addr: &str) -> io::Result<()> {
    let listener = TcpListener::bind(bind_addr)?;
    let local_addr = listener.local_addr()?;
    let state = Arc::new(DaemonState::default());
    println!("culd listening on {local_addr}");
    let _ = io::stdout().flush();

    for incoming in listener.incoming() {
        if state.shutdown.load(Ordering::Acquire) {
            break;
        }
        let stream = match incoming {
            Ok(s) => s,
            Err(_) => continue,
        };
        if state.shutdown.load(Ordering::Acquire) {
            break;
        }
        let client_state = Arc::clone(&state);
        thread::spawn(move || handle_client(stream, client_state, local_addr));
    }

    Ok(())
}

/// Benchmark metrics from a real OS TCP loopback round-trip run.
#[derive(Debug, Clone, Copy)]
pub struct BenchResult {
    pub iterations: usize,
    pub total_ms: f64,
    pub p50_us: f64,
    pub p95_us: f64,
    pub p99_us: f64,
    pub hz: f64,
}

fn percentile(sorted: &[u64], pct: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let idx = (((sorted.len() - 1) as f64) * pct).round() as usize;
    sorted[idx.min(sorted.len() - 1)] as f64 / 1000.0
}

/// Execute `iterations` real OS TCP loopback `PING` round-trips against an
/// in-process `culd` server bound to `127.0.0.1:0`, then cleanly shut it down.
pub fn run_bench(iterations: usize) -> io::Result<BenchResult> {
    let (addr, _state, handle) = spawn_server(DEFAULT_BIND)?;
    let stream = TcpStream::connect(addr)?;
    stream.set_nodelay(true)?;
    let mut writer = stream.try_clone()?;
    let mut reader = BufReader::new(stream);
    let mut reply = String::with_capacity(64);

    // Warm-up to stabilize OS loopback buffers.
    for _ in 0..64 {
        writer.write_all(b"PING\n")?;
        writer.flush()?;
        reply.clear();
        reader.read_line(&mut reply)?;
        if reply.trim() != "PONG" {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("unexpected warmup reply: {reply:?}"),
            ));
        }
    }

    let mut samples_ns = Vec::with_capacity(iterations);
    let total_start = Instant::now();
    for _ in 0..iterations {
        let t0 = Instant::now();
        writer.write_all(b"PING\n")?;
        writer.flush()?;
        reply.clear();
        reader.read_line(&mut reply)?;
        let elapsed_ns = t0.elapsed().as_nanos() as u64;
        if reply.trim() != "PONG" {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("unexpected reply: {reply:?}"),
            ));
        }
        samples_ns.push(elapsed_ns);
    }
    let total_elapsed = total_start.elapsed();

    // Cleanly shut down the server.
    let _ = writer.write_all(b"SHUTDOWN\n");
    let _ = writer.flush();
    reply.clear();
    let _ = reader.read_line(&mut reply);
    drop(writer);
    drop(reader);
    let _ = handle.join();

    samples_ns.sort_unstable();
    let total_secs = total_elapsed.as_secs_f64();
    let hz = if total_secs > 0.0 {
        iterations as f64 / total_secs
    } else {
        0.0
    };

    Ok(BenchResult {
        iterations,
        total_ms: total_secs * 1000.0,
        p50_us: percentile(&samples_ns, 0.50),
        p95_us: percentile(&samples_ns, 0.95),
        p99_us: percentile(&samples_ns, 0.99),
        hz,
    })
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut bind_addr = DEFAULT_BIND.to_string();
    let mut bench_iters: Option<usize> = None;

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
            "--help" | "-h" => {
                println!("Usage: culd [--bind <addr>] [--bench [N]]");
                return;
            }
            other => {
                eprintln!("error: unknown argument '{other}'");
                std::process::exit(2);
            }
        }
    }

    if let Some(iters) = bench_iters {
        match run_bench(iters) {
            Ok(res) => {
                println!(
                    "culd bench: iters={} total_ms={:.2} p50_us={:.2} p95_us={:.2} p99_us={:.2} hz={:.0}",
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

    if let Err(err) = run_server(&bind_addr) {
        eprintln!("server failed: {err}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn send_cmd(writer: &mut TcpStream, reader: &mut BufReader<TcpStream>, cmd: &str) -> String {
        writeln!(writer, "{cmd}").expect("write cmd");
        writer.flush().expect("flush cmd");
        let mut line = String::new();
        let n = reader.read_line(&mut line).expect("read reply");
        assert!(n > 0, "expected non-empty reply for {cmd}");
        line.trim().to_string()
    }

    #[test]
    fn ping_status_snapshot_shutdown_round_trip() {
        let (addr, _state, handle) = spawn_server("127.0.0.1:0").expect("spawn server");
        let stream = TcpStream::connect(addr).expect("connect");
        stream.set_nodelay(true).expect("nodelay");
        let mut writer = stream.try_clone().expect("clone");
        let mut reader = BufReader::new(stream);

        assert_eq!(send_cmd(&mut writer, &mut reader, "PING"), "PONG");

        let status = send_cmd(&mut writer, &mut reader, "STATUS");
        assert!(status.starts_with("OK rev=0 surfaces=0"), "got: {status}");

        let snap = send_cmd(&mut writer, &mut reader, "SNAPSHOT");
        assert!(snap.starts_with("OK rev=0 tile_size=64 dirty=0 surfaces=0"), "got: {snap}");

        let unknown = send_cmd(&mut writer, &mut reader, "NOPE");
        assert_eq!(unknown, "ERR UNKNOWN_CMD");

        let bye = send_cmd(&mut writer, &mut reader, "SHUTDOWN");
        assert_eq!(bye, "OK BYE");

        drop(writer);
        drop(reader);
        handle.join().expect("server thread join");
    }

    #[test]
    fn ipc_round_trip_hz_exceeds_1000() {
        let res = run_bench(2_000).expect("bench run");
        assert_eq!(res.iterations, 2_000);
        assert!(
            res.hz > 1_000.0,
            "expected >> 1,000 Hz over TCP loopback, got {:.0} Hz",
            res.hz
        );
    }
}
