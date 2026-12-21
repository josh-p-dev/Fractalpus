//! Persistent resident daemon (`culd`) wrapping `WorldState` and
//! `MultiSurfaceArbiter` over low-latency TCP loopback IPC (`127.0.0.1:<port>`).
//!
//! Zero external dependencies: uses `std::net::TcpListener` with `TCP_NODELAY`
//! and a lightweight line-delimited wire protocol:
//! - `PING`     -> `PONG`
//! - `STATUS`   -> `OK rev=<u64> surfaces=<usize> disjoint_ops=<u64> object_ops=<u64> requests=<u64>`
//! - `SNAPSHOT` -> `OK rev=<u64> tile_size=<u32> dirty=<usize> surfaces=<usize>`
//! - `UPSERT_SURFACE <id> <x> <y> <w> <h> <visible>` -> `OK rev=<u64> gen=<u64> checksum=<u64>`
//! - `DELTA <since_rev>` -> `OK rev=<u64> base=<u64> dirty=<usize> surfaces=<usize> checksum=<u64> updated=<u64>`
//! - `ROUTER_STATUS` -> `OK policy=deny post_message_ops=<u64> uia_invoke_ops=<u64> bm_click_ops=<u64> wm_char_ops=<u64> last_surface=<u64>`
//! - `ROUTE_ACTION <surface_id> <action> [opt_in]` -> `OK channel=<post_message_w|uia_invoke_pattern> surface=<u64> action=<action> fallback=<0|1>`
//! - `POST_MESSAGE <surface_id> <BM_CLICK|WM_CHAR> [arg]` -> `OK channel=post_message_w surface=<u64> msg=<msg> code=<code> [char_code=<u32>] fallback=0`
//! - `SHUTDOWN` -> `OK BYE` (triggers clean server loop exit)

use std::io::{self, BufRead, BufReader, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Barrier, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use fractalpus_cul::seat::multi_surface::MultiSurfaceArbiter;
use fractalpus_cul::world_state::{Rect, SurfaceId, WorldState};
use fractalpus_cul::{
    ActionChannelBackend, ActionChannelKind, ActionChannelRouter, ForegroundStealPolicy,
    RouteRequest,
};

const DEFAULT_BIND: &str = "127.0.0.1:0";
const DEFAULT_BENCH_ITERS: usize = 10_000;
const DEFAULT_TILE_SIZE: u32 = 64;
const BM_CLICK: u32 = 0x00F5;
const WM_CHAR: u32 = 0x0102;

/// Non-activating dry-run backend backing `ActionChannelRouter` inside `culd`.
pub struct CuldActionBackend {
    pub post_message_ops: AtomicU64,
    pub uia_invoke_ops: AtomicU64,
    pub bm_click_ops: AtomicU64,
    pub wm_char_ops: AtomicU64,
    pub last_surface_id: AtomicU64,
}

impl Default for CuldActionBackend {
    fn default() -> Self {
        Self {
            post_message_ops: AtomicU64::new(0),
            uia_invoke_ops: AtomicU64::new(0),
            bm_click_ops: AtomicU64::new(0),
            wm_char_ops: AtomicU64::new(0),
            last_surface_id: AtomicU64::new(0),
        }
    }
}

impl ActionChannelBackend for CuldActionBackend {
    fn post_message(&self, req: &RouteRequest) -> Result<String, String> {
        self.post_message_ops.fetch_add(1, Ordering::Relaxed);
        self.last_surface_id.store(req.surface_id, Ordering::Relaxed);
        let lower = req.action.to_ascii_lowercase();
        if lower.starts_with("bm_click") {
            self.bm_click_ops.fetch_add(1, Ordering::Relaxed);
        } else if lower.starts_with("wm_char:") {
            self.wm_char_ops.fetch_add(1, Ordering::Relaxed);
        }
        Ok(format!("dispatched {} via PostMessageW", req.action))
    }

    fn uia_invoke(&self, req: &RouteRequest) -> Result<String, String> {
        self.uia_invoke_ops.fetch_add(1, Ordering::Relaxed);
        self.last_surface_id.store(req.surface_id, Ordering::Relaxed);
        Ok(format!("dispatched {} via UiaInvokePattern", req.action))
    }
}

struct SharedActionBackend(Arc<CuldActionBackend>);

impl ActionChannelBackend for SharedActionBackend {
    fn post_message(&self, req: &RouteRequest) -> Result<String, String> {
        self.0.post_message(req)
    }

    fn uia_invoke(&self, req: &RouteRequest) -> Result<String, String> {
        self.0.uia_invoke(req)
    }
}

/// Deterministic 64-bit checksum for atomic world-state snapshot verification.
fn compute_state_checksum(rev: u64, dirty: usize, surface_count: usize, last_surface_id: u64, last_x: i32, last_y: i32) -> u64 {
    let mut h: u64 = 0xcbf29ce484222325;
    for b in rev
        .to_le_bytes()
        .into_iter()
        .chain((dirty as u64).to_le_bytes())
        .chain((surface_count as u64).to_le_bytes())
        .chain(last_surface_id.to_le_bytes())
        .chain(last_x.to_le_bytes())
        .chain(last_y.to_le_bytes())
    {
        h ^= u64::from(b);
        h = h.wrapping_mul(0x100000001b3);
    }
    h
}

/// Atomic world-state metadata protected alongside `WorldState` inside a single mutex.
struct LockedWorldState {
    world: WorldState,
    last_surface_id: u64,
    last_x: i32,
    last_y: i32,
    surface_count: usize,
    checksum: u64,
}

impl LockedWorldState {
    fn new(tile_size: u32) -> Self {
        let checksum = compute_state_checksum(0, 0, 0, 0, 0, 0);
        Self {
            world: WorldState::new(tile_size),
            last_surface_id: 0,
            last_x: 0,
            last_y: 0,
            surface_count: 0,
            checksum,
        }
    }

    fn refresh_checksum(&mut self) -> u64 {
        let rev = self.world.revision();
        let dirty = self.world.dirty_tiles().len();
        self.checksum = compute_state_checksum(
            rev,
            dirty,
            self.surface_count,
            self.last_surface_id,
            self.last_x,
            self.last_y,
        );
        self.checksum
    }
}

/// Shared resident state served by `culd`.
pub struct DaemonState {
    pub world_state: Mutex<WorldState>,
    locked_ws: Mutex<LockedWorldState>,
    ws_cv: Condvar,
    pub arbiter: MultiSurfaceArbiter,
    pub router_backend: Arc<CuldActionBackend>,
    router: ActionChannelRouter<SharedActionBackend>,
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
        let router_backend = Arc::new(CuldActionBackend::default());
        let router = ActionChannelRouter::new(
            SharedActionBackend(Arc::clone(&router_backend)),
            ForegroundStealPolicy::Deny,
        );
        Self {
            world_state: Mutex::new(WorldState::new(tile_size)),
            locked_ws: Mutex::new(LockedWorldState::new(tile_size)),
            ws_cv: Condvar::new(),
            arbiter: MultiSurfaceArbiter::new(),
            router_backend,
            router,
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
            "ROUTER_STATUS" => {
                let policy = match self.router.policy() {
                    ForegroundStealPolicy::Deny => "deny",
                    ForegroundStealPolicy::AllowExplicitOptIn => "allow_explicit_opt_in",
                };
                let pm = self.router_backend.post_message_ops.load(Ordering::Relaxed);
                let uia = self.router_backend.uia_invoke_ops.load(Ordering::Relaxed);
                let bm = self.router_backend.bm_click_ops.load(Ordering::Relaxed);
                let wc = self.router_backend.wm_char_ops.load(Ordering::Relaxed);
                let last_surface = self.router_backend.last_surface_id.load(Ordering::Relaxed);
                (
                    format!(
                        "OK policy={policy} post_message_ops={pm} uia_invoke_ops={uia} bm_click_ops={bm} wm_char_ops={wc} last_surface={last_surface}"
                    ),
                    false,
                )
            }
            "SHUTDOWN" => {
                self.shutdown.store(true, Ordering::Release);
                self.ws_cv.notify_all();
                ("OK BYE".to_string(), true)
            }
            _ => {
                let mut parts = cmd.split_whitespace();
                match parts.next() {
                    Some("UPSERT_SURFACE") => {
                        let (id, x, y, w, h, visible) = match (
                            parts.next().and_then(|s| s.parse::<u64>().ok()),
                            parts.next().and_then(|s| s.parse::<i32>().ok()),
                            parts.next().and_then(|s| s.parse::<i32>().ok()),
                            parts.next().and_then(|s| s.parse::<u32>().ok()),
                            parts.next().and_then(|s| s.parse::<u32>().ok()),
                            parts.next().and_then(|s| s.parse::<bool>().ok()),
                        ) {
                            (Some(id), Some(x), Some(y), Some(w), Some(h), Some(visible)) => {
                                (id, x, y, w, h, visible)
                            }
                            _ => return ("ERR BAD_ARGS".to_string(), false),
                        };
                        let mut guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
                        let sid = SurfaceId(id);
                        let is_new = guard.world.surface(sid).is_none();
                        let gen = guard.world.upsert_surface(
                            sid,
                            Rect {
                                x,
                                y,
                                width: w,
                                height: h,
                            },
                            format!("surface-{id}"),
                            visible,
                        );
                        if is_new {
                            guard.surface_count += 1;
                        }
                        guard.last_surface_id = id;
                        guard.last_x = x;
                        guard.last_y = y;
                        let rev = guard.world.revision();
                        let checksum = guard.refresh_checksum();
                        drop(guard);
                        self.ws_cv.notify_all();
                        (
                            format!("OK rev={rev} gen={gen} checksum={checksum}"),
                            false,
                        )
                    }
                    Some("DELTA") => {
                        let since_rev = match parts.next().and_then(|s| s.parse::<u64>().ok()) {
                            Some(r) => r,
                            None => return ("ERR BAD_ARGS".to_string(), false),
                        };
                        let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
                        let rev = guard.world.revision();
                        let dirty = guard.world.dirty_tiles().len();
                        let surfaces = guard.surface_count;
                        let last_id = guard.last_surface_id;
                        let last_x = guard.last_x;
                        let last_y = guard.last_y;
                        let checksum = guard.checksum;
                        let updated = u64::from(rev > since_rev);
                        (
                            format!(
                                "OK rev={rev} base={since_rev} dirty={dirty} surfaces={surfaces} last_id={last_id} last_x={last_x} last_y={last_y} checksum={checksum} updated={updated}"
                            ),
                            false,
                        )
                    }
                    Some("ROUTE_ACTION") => {
                        let surface_id = match parts.next().and_then(|s| s.parse::<u64>().ok()) {
                            Some(id) => id,
                            None => return ("ERR BAD_ARGS".to_string(), false),
                        };
                        let action = match parts.next() {
                            Some(a) if !a.is_empty() => a,
                            _ => return ("ERR BAD_ARGS".to_string(), false),
                        };
                        let opt_in = match parts.next() {
                            None => false,
                            Some(s) => match s.parse::<bool>() {
                                Ok(b) => b,
                                Err(_) => return ("ERR BAD_ARGS".to_string(), false),
                            },
                        };
                        if parts.next().is_some() {
                            return ("ERR BAD_ARGS".to_string(), false);
                        }
                        let mut req = RouteRequest::new(surface_id, action);
                        if opt_in {
                            req = req.with_foreground_steal_opt_in();
                        }
                        match self.router.route(&req) {
                            Ok(outcome) => {
                                let ch = match outcome.channel {
                                    ActionChannelKind::PostMessageW => "post_message_w",
                                    ActionChannelKind::UiaInvokePattern => "uia_invoke_pattern",
                                };
                                let fallback = u8::from(outcome.fallback_used);
                                (
                                    format!(
                                        "OK channel={ch} surface={surface_id} action={action} fallback={fallback}"
                                    ),
                                    false,
                                )
                            }
                            Err(err) => (format!("ERR ROUTE_FAILED {err}"), false),
                        }
                    }
                    Some("POST_MESSAGE") => {
                        let surface_id = match parts.next().and_then(|s| s.parse::<u64>().ok()) {
                            Some(id) => id,
                            None => return ("ERR BAD_ARGS".to_string(), false),
                        };
                        let msg = match parts.next() {
                            Some(m) => m,
                            None => return ("ERR BAD_ARGS".to_string(), false),
                        };
                        match msg {
                            "BM_CLICK" => {
                                if parts.next().is_some() {
                                    return ("ERR BAD_ARGS".to_string(), false);
                                }
                                let req = RouteRequest::new(surface_id, "bm_click");
                                match self.router.route(&req) {
                                    Ok(outcome) => {
                                        let ch = match outcome.channel {
                                            ActionChannelKind::PostMessageW => "post_message_w",
                                            ActionChannelKind::UiaInvokePattern => {
                                                "uia_invoke_pattern"
                                            }
                                        };
                                        let fallback = u8::from(outcome.fallback_used);
                                        (
                                            format!(
                                                "OK channel={ch} surface={surface_id} msg=BM_CLICK code={BM_CLICK} fallback={fallback}"
                                            ),
                                            false,
                                        )
                                    }
                                    Err(err) => (format!("ERR ROUTE_FAILED {err}"), false),
                                }
                            }
                            "WM_CHAR" => {
                                let raw_arg = match parts.next() {
                                    Some(a) if !a.is_empty() => a,
                                    _ => return ("ERR BAD_ARGS".to_string(), false),
                                };
                                if parts.next().is_some() {
                                    return ("ERR BAD_ARGS".to_string(), false);
                                }
                                let char_code = if let Ok(code) = raw_arg.parse::<u32>() {
                                    code
                                } else {
                                    let mut chars = raw_arg.chars();
                                    match (chars.next(), chars.next()) {
                                        (Some(c), None) => c as u32,
                                        _ => return ("ERR BAD_ARGS".to_string(), false),
                                    }
                                };
                                let req =
                                    RouteRequest::new(surface_id, format!("wm_char:{char_code}"));
                                match self.router.route(&req) {
                                    Ok(outcome) => {
                                        let ch = match outcome.channel {
                                            ActionChannelKind::PostMessageW => "post_message_w",
                                            ActionChannelKind::UiaInvokePattern => {
                                                "uia_invoke_pattern"
                                            }
                                        };
                                        let fallback = u8::from(outcome.fallback_used);
                                        (
                                            format!(
                                                "OK channel={ch} surface={surface_id} msg=WM_CHAR code={WM_CHAR} char_code={char_code} fallback={fallback}"
                                            ),
                                            false,
                                        )
                                    }
                                    Err(err) => (format!("ERR ROUTE_FAILED {err}"), false),
                                }
                            }
                            _ => ("ERR UNSUPPORTED_MSG".to_string(), false),
                        }
                    }
                    _ => ("ERR UNKNOWN_CMD".to_string(), false),
                }
            }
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

/// Metrics from a concurrent shared world-state delta/subscription benchmark over `culd`.
#[derive(Debug, Clone, Copy)]
pub struct WsBenchResult {
    pub writers: usize,
    pub readers: usize,
    pub writes_total: usize,
    pub reads_total: usize,
    pub updates_observed: usize,
    pub torn_reads: u64,
    pub final_rev: u64,
    pub total_ms: f64,
    pub p50_us: f64,
    pub p95_us: f64,
    pub p99_us: f64,
    pub hz: f64,
}

fn parse_kv_u64(reply: &str, key: &str) -> Option<u64> {
    let prefix = format!("{key}=");
    reply
        .split_whitespace()
        .find_map(|tok| tok.strip_prefix(&prefix))
        .and_then(|v| v.parse::<u64>().ok())
}

fn parse_kv_i32(reply: &str, key: &str) -> Option<i32> {
    let prefix = format!("{key}=");
    reply
        .split_whitespace()
        .find_map(|tok| tok.strip_prefix(&prefix))
        .and_then(|v| v.parse::<i32>().ok())
}

/// Run concurrent writer/reader agents mutating and observing shared `WorldState`
/// over live `culd` TCP loopback IPC, asserting zero torn reads.
pub fn run_ws_bench(
    writers: usize,
    readers: usize,
    iters_per_agent: usize,
) -> io::Result<WsBenchResult> {
    let (addr, _state, handle) = spawn_server(DEFAULT_BIND)?;
    let total_agents = writers + readers;
    let barrier = Arc::new(Barrier::new(total_agents));
    let writers_done = Arc::new(AtomicU64::new(0));
    let torn_reads = Arc::new(AtomicU64::new(0));
    let total_start = Instant::now();

    let (write_stats, read_stats) = thread::scope(|s| {
        let mut w_handles = Vec::with_capacity(writers);
        for wid in 0..writers {
            let b = Arc::clone(&barrier);
            let done = Arc::clone(&writers_done);
            w_handles.push(s.spawn(move || -> io::Result<(usize, Vec<u64>)> {
                let stream = TcpStream::connect(addr)?;
                stream.set_nodelay(true)?;
                let mut writer = stream.try_clone()?;
                let mut reader = BufReader::new(stream);
                let mut reply = String::with_capacity(128);
                let mut samples_ns = Vec::with_capacity(iters_per_agent);

                b.wait();
                for i in 0..iters_per_agent {
                    let x = ((wid * 1000 + i) % 1920) as i32;
                    let y = ((wid * 500 + i) % 1080) as i32;
                    let t0 = Instant::now();
                    writeln!(writer, "UPSERT_SURFACE {} {} {} 64 64 true", wid + 1, x, y)?;
                    writer.flush()?;
                    reply.clear();
                    reader.read_line(&mut reply)?;
                    let elapsed_ns = t0.elapsed().as_nanos() as u64;
                    if !reply.starts_with("OK rev=") {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidData,
                            format!("unexpected UPSERT_SURFACE reply: {reply:?}"),
                        ));
                    }
                    samples_ns.push(elapsed_ns);
                }
                done.fetch_add(1, Ordering::Release);
                Ok((iters_per_agent, samples_ns))
            }));
        }

        let mut r_handles = Vec::with_capacity(readers);
        for _rid in 0..readers {
            let b = Arc::clone(&barrier);
            let torn = Arc::clone(&torn_reads);
            r_handles.push(s.spawn(move || -> io::Result<(usize, usize, u64, Vec<u64>)> {
                let stream = TcpStream::connect(addr)?;
                stream.set_nodelay(true)?;
                let mut writer = stream.try_clone()?;
                let mut reader = BufReader::new(stream);
                let mut reply = String::with_capacity(160);
                let mut samples_ns = Vec::with_capacity(iters_per_agent);
                let mut last_rev = 0u64;
                let mut updates_observed = 0usize;

                b.wait();
                for _ in 0..iters_per_agent {
                    let t0 = Instant::now();
                    writeln!(writer, "DELTA {last_rev}")?;
                    writer.flush()?;
                    reply.clear();
                    reader.read_line(&mut reply)?;
                    let elapsed_ns = t0.elapsed().as_nanos() as u64;
                    if !reply.starts_with("OK rev=") {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidData,
                            format!("unexpected DELTA reply: {reply:?}"),
                        ));
                    }
                    let rev = parse_kv_u64(&reply, "rev").unwrap_or(0);
                    let dirty = parse_kv_u64(&reply, "dirty").unwrap_or(0) as usize;
                    let surfaces = parse_kv_u64(&reply, "surfaces").unwrap_or(0) as usize;
                    let last_id = parse_kv_u64(&reply, "last_id").unwrap_or(0);
                    let last_x = parse_kv_i32(&reply, "last_x").unwrap_or(0);
                    let last_y = parse_kv_i32(&reply, "last_y").unwrap_or(0);
                    let checksum = parse_kv_u64(&reply, "checksum").unwrap_or(0);
                    let updated = parse_kv_u64(&reply, "updated").unwrap_or(0);

                    let expected = compute_state_checksum(rev, dirty, surfaces, last_id, last_x, last_y);
                    if rev < last_rev || checksum != expected {
                        torn.fetch_add(1, Ordering::Relaxed);
                    }
                    if updated == 1 || rev > last_rev {
                        updates_observed += 1;
                    }
                    last_rev = last_rev.max(rev);
                    samples_ns.push(elapsed_ns);
                }
                Ok((iters_per_agent, updates_observed, last_rev, samples_ns))
            }));
        }

        let mut ws_res = Vec::with_capacity(writers);
        for h in w_handles {
            ws_res.push(h.join().expect("writer thread panicked"));
        }
        let mut rs_res = Vec::with_capacity(readers);
        for h in r_handles {
            rs_res.push(h.join().expect("reader thread panicked"));
        }
        (ws_res, rs_res)
    });

    let total_elapsed = total_start.elapsed();

    // Fetch final rev and cleanly shut down the server.
    let mut final_rev = 0u64;
    if let Ok(stream) = TcpStream::connect(addr) {
        let _ = stream.set_nodelay(true);
        if let Ok(mut w) = stream.try_clone() {
            let mut r = BufReader::new(stream);
            let mut line = String::new();
            let _ = w.write_all(b"DELTA 0\n");
            let _ = w.flush();
            if r.read_line(&mut line).is_ok() {
                final_rev = parse_kv_u64(&line, "rev").unwrap_or(0);
            }
            let _ = w.write_all(b"SHUTDOWN\n");
            let _ = w.flush();
            line.clear();
            let _ = r.read_line(&mut line);
        }
    }
    let _ = handle.join();

    let mut writes_total = 0usize;
    let mut reads_total = 0usize;
    let mut updates_observed = 0usize;
    let mut all_samples_ns = Vec::with_capacity((writers + readers) * iters_per_agent);

    for res in write_stats {
        let (cnt, mut samples) = res?;
        writes_total += cnt;
        all_samples_ns.append(&mut samples);
    }
    for res in read_stats {
        let (cnt, upd, rev, mut samples) = res?;
        reads_total += cnt;
        updates_observed += upd;
        final_rev = final_rev.max(rev);
        all_samples_ns.append(&mut samples);
    }

    all_samples_ns.sort_unstable();
    let total_secs = total_elapsed.as_secs_f64();
    let total_ops = writes_total + reads_total;
    let hz = if total_secs > 0.0 {
        total_ops as f64 / total_secs
    } else {
        0.0
    };

    Ok(WsBenchResult {
        writers,
        readers,
        writes_total,
        reads_total,
        updates_observed,
        torn_reads: torn_reads.load(Ordering::Acquire),
        final_rev,
        total_ms: total_secs * 1000.0,
        p50_us: percentile(&all_samples_ns, 0.50),
        p95_us: percentile(&all_samples_ns, 0.95),
        p99_us: percentile(&all_samples_ns, 0.99),
        hz,
    })
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut bind_addr = DEFAULT_BIND.to_string();
    let mut bench_iters: Option<usize> = None;
    let mut ws_bench = false;
    let mut ws_writers: usize = 2;
    let mut ws_readers: usize = 4;
    let mut ws_iters: usize = 2_000;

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
            "--help" | "-h" => {
                println!(
                    "Usage: culd [--bind <addr>] [--bench [N]] [--ws-bench [--ws-writers N] [--ws-readers N] [--ws-iters N]]"
                );
                return;
            }
            other => {
                eprintln!("error: unknown argument '{other}'");
                std::process::exit(2);
            }
        }
    }

    if ws_bench {
        match run_ws_bench(ws_writers, ws_readers, ws_iters) {
            Ok(res) => {
                println!(
                    "culd ws-bench: writers={} readers={} writes={} reads={} updates_observed={} torn_reads={} final_rev={} total_ms={:.2} p50_us={:.2} p95_us={:.2} p99_us={:.2} hz={:.0}",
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
    fn router_and_post_message_round_trip() {
        let (addr, _state, handle) = spawn_server("127.0.0.1:0").expect("spawn server");
        let stream = TcpStream::connect(addr).expect("connect");
        stream.set_nodelay(true).expect("nodelay");
        let mut writer = stream.try_clone().expect("clone");
        let mut reader = BufReader::new(stream);

        let bm = send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 BM_CLICK");
        assert_eq!(
            bm,
            "OK channel=post_message_w surface=42 msg=BM_CLICK code=245 fallback=0"
        );

        let wc_a = send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 WM_CHAR A");
        assert_eq!(
            wc_a,
            "OK channel=post_message_w surface=42 msg=WM_CHAR code=258 char_code=65 fallback=0"
        );

        let wc_66 = send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 WM_CHAR 66");
        assert_eq!(
            wc_66,
            "OK channel=post_message_w surface=42 msg=WM_CHAR code=258 char_code=66 fallback=0"
        );

        let routed = send_cmd(&mut writer, &mut reader, "ROUTE_ACTION 99 custom_op false");
        assert_eq!(
            routed,
            "OK channel=post_message_w surface=99 action=custom_op fallback=0"
        );

        let status = send_cmd(&mut writer, &mut reader, "ROUTER_STATUS");
        assert_eq!(
            status,
            "OK policy=deny post_message_ops=4 uia_invoke_ops=0 bm_click_ops=1 wm_char_ops=2 last_surface=99"
        );

        assert_eq!(
            send_cmd(&mut writer, &mut reader, "POST_MESSAGE bad BM_CLICK"),
            "ERR BAD_ARGS"
        );
        assert_eq!(
            send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 WM_CHAR"),
            "ERR BAD_ARGS"
        );
        assert_eq!(
            send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 WM_UNKNOWN"),
            "ERR UNSUPPORTED_MSG"
        );
        assert_eq!(
            send_cmd(&mut writer, &mut reader, "ROUTE_ACTION 99"),
            "ERR BAD_ARGS"
        );

        assert_eq!(send_cmd(&mut writer, &mut reader, "SHUTDOWN"), "OK BYE");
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
