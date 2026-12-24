//! Persistent resident daemon (`culd`) wrapping `WorldState` and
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
//! And the versioned JSON-lines protocol (`culd-ipc` v1), auto-detected per line
//! whenever the trimmed line starts with `{`:
//! - Request:  `{"v":1,"id":"...","op":"...","params":{...}}`
//! - Response: `{"v":1,"id":"...","ok":true,"result":{...}}`
//!   or        `{"v":1,"id":"...","ok":false,"error":"..."}`

use std::collections::HashMap;
use std::io::{self, BufRead, BufReader, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Barrier, Condvar, Mutex, RwLock};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use fractalpus_cul::perception::dirty_tiles::DirtyTileIndex;
use fractalpus_cul::seat::multi_surface::MultiSurfaceArbiter;
use fractalpus_cul::world_state::{
    AtomicKillSwitch, Rect, StaticAllowlist, SurfaceAllowlist, SurfaceId, WorldState,
};
use fractalpus_cul::{
    ActionChannelBackend, ActionChannelKind, ActionChannelRouter, ForegroundStealPolicy,
    RouteRequest,
};

const IPC_VERSION: u64 = 1;
const DEFAULT_BIND: &str = "127.0.0.1:0";
const DEFAULT_BENCH_ITERS: usize = 10_000;
const DEFAULT_TILE_SIZE: u32 = 64;
const BM_CLICK: u32 = 0x00F5;
const WM_CHAR: u32 = 0x0102;

/// Thread-safe dynamic surface allowlist defaulting to deny-all.
#[derive(Default)]
pub struct DynamicSurfaceAllowlist {
    inner: RwLock<StaticAllowlist>,
}

impl DynamicSurfaceAllowlist {
    pub fn new() -> Self {
        Self {
            inner: RwLock::new(StaticAllowlist::new()),
        }
    }

    pub fn allow(&self, id: SurfaceId) {
        if let Ok(mut guard) = self.inner.write() {
            guard.allow(id);
        }
    }

    pub fn revoke(&self, id: SurfaceId) {
        if let Ok(mut guard) = self.inner.write() {
            guard.revoke(id);
        }
    }
}

impl SurfaceAllowlist for DynamicSurfaceAllowlist {
    fn is_allowed(&self, surface_id: SurfaceId) -> bool {
        self.inner
            .read()
            .map(|guard| guard.is_allowed(surface_id))
            .unwrap_or(false)
    }
}

/// Non-activating action backend backing `ActionChannelRouter` inside `culd`.
///
/// In `dry_run` mode (default on non-`windows_live` builds or when `--dry-run`
/// is supplied), operations are recorded deterministically without OS dispatch.
/// On `#[cfg(all(windows, feature = "windows_live"))]` with `dry_run == false`,
/// dispatches fail closed on `KillSwitch`, `SurfaceAllowlist`, and invalid HWND
/// before invoking non-activating Win32 `PostMessageW`.
pub struct CuldActionBackend {
    pub dry_run: bool,
    pub kill_switch: Arc<AtomicKillSwitch>,
    pub allowlist: Arc<DynamicSurfaceAllowlist>,
    pub post_message_ops: AtomicU64,
    pub uia_invoke_ops: AtomicU64,
    pub bm_click_ops: AtomicU64,
    pub wm_char_ops: AtomicU64,
    pub last_surface_id: AtomicU64,
}

impl Default for CuldActionBackend {
    fn default() -> Self {
        Self::new_dry_run()
    }
}

impl CuldActionBackend {
    pub fn new_dry_run() -> Self {
        Self {
            dry_run: true,
            kill_switch: Arc::new(AtomicKillSwitch::new()),
            allowlist: Arc::new(DynamicSurfaceAllowlist::new()),
            post_message_ops: AtomicU64::new(0),
            uia_invoke_ops: AtomicU64::new(0),
            bm_click_ops: AtomicU64::new(0),
            wm_char_ops: AtomicU64::new(0),
            last_surface_id: AtomicU64::new(0),
        }
    }

    pub fn new_with_mode(dry_run: bool) -> Self {
        Self {
            dry_run,
            kill_switch: Arc::new(AtomicKillSwitch::new()),
            allowlist: Arc::new(DynamicSurfaceAllowlist::new()),
            post_message_ops: AtomicU64::new(0),
            uia_invoke_ops: AtomicU64::new(0),
            bm_click_ops: AtomicU64::new(0),
            wm_char_ops: AtomicU64::new(0),
            last_surface_id: AtomicU64::new(0),
        }
    }

    fn record_post_message(&self, req: &RouteRequest) {
        self.post_message_ops.fetch_add(1, Ordering::Relaxed);
        self.last_surface_id.store(req.surface_id, Ordering::Relaxed);
        let lower = req.action.to_ascii_lowercase();
        if lower.starts_with("bm_click") {
            self.bm_click_ops.fetch_add(1, Ordering::Relaxed);
        } else if lower.starts_with("wm_char:") {
            self.wm_char_ops.fetch_add(1, Ordering::Relaxed);
        }
    }
}

#[cfg(all(windows, feature = "windows_live"))]
fn dispatch_live_post_message(
    backend: &CuldActionBackend,
    req: &RouteRequest,
) -> Result<String, String> {
    use fractalpus_cul::platform::{parse_action_kind, WindowMessageAdapter};
    use fractalpus_cul::world_state::KillSwitch;
    use windows::Win32::Foundation::{HWND, LPARAM, WPARAM};
    use windows::Win32::UI::WindowsAndMessaging::{IsWindow, PostMessageW};

    if backend.kill_switch.is_engaged() {
        return Err("kill_switch_engaged".to_string());
    }
    let sid = SurfaceId(req.surface_id);
    if !backend.allowlist.is_allowed(sid) {
        return Err(format!("surface_not_allowed:{}", req.surface_id));
    }
    if req.surface_id == 0 {
        return Err("invalid_hwnd".to_string());
    }
    let hwnd = HWND(req.surface_id as *mut core::ffi::c_void);
    if !unsafe { IsWindow(hwnd).as_bool() } {
        return Err("invalid_hwnd".to_string());
    }

    let lower = req.action.to_ascii_lowercase();
    if lower == "bm_click" {
        unsafe {
            PostMessageW(hwnd, BM_CLICK, WPARAM(0), LPARAM(0))
                .map_err(|e| format!("post_message_failed:{e}"))?;
        }
        return Ok("dispatched bm_click via PostMessageW".to_string());
    }
    if let Some(code_str) = lower.strip_prefix("wm_char:") {
        let code = code_str
            .parse::<usize>()
            .map_err(|_| "invalid_wm_char_code".to_string())?;
        unsafe {
            PostMessageW(hwnd, WM_CHAR, WPARAM(code), LPARAM(0))
                .map_err(|e| format!("post_message_failed:{e}"))?;
        }
        return Ok(format!("dispatched wm_char:{code} via PostMessageW"));
    }
    if let Ok(wm_action) = parse_action_kind(&req.action) {
        let adapter = WindowMessageAdapter::new_live(
            Arc::clone(&backend.kill_switch) as Arc<dyn fractalpus_cul::world_state::KillSwitch>,
            Arc::clone(&backend.allowlist) as Arc<dyn fractalpus_cul::world_state::SurfaceAllowlist>,
            false,
        );
        adapter
            .dispatch_raw(sid, &wm_action)
            .map_err(|e| format!("post_message_failed:{e:?}"))?;
        return Ok(format!("dispatched {} via PostMessageW", req.action));
    }
    Err(format!("unsupported_live_action:{}", req.action))
}

impl ActionChannelBackend for CuldActionBackend {
    fn post_message(&self, req: &RouteRequest) -> Result<String, String> {
        if self.dry_run {
            self.record_post_message(req);
            return Ok(format!("dispatched {} via PostMessageW (dry-run)", req.action));
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            let msg = dispatch_live_post_message(self, req)?;
            self.record_post_message(req);
            Ok(msg)
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }

    fn uia_invoke(&self, req: &RouteRequest) -> Result<String, String> {
        if self.dry_run {
            self.uia_invoke_ops.fetch_add(1, Ordering::Relaxed);
            self.last_surface_id.store(req.surface_id, Ordering::Relaxed);
            return Ok(format!(
                "dispatched {} via UiaInvokePattern (dry-run)",
                req.action
            ));
        }
        Err("uia_invoke_live_unavailable".to_string())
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
fn compute_state_checksum(
    rev: u64,
    dirty: usize,
    surface_count: usize,
    last_surface_id: u64,
    last_x: i32,
    last_y: i32,
) -> u64 {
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

/// Per-HWND live capture and dirty-tile diffing cache (windows_live only).
#[cfg(all(windows, feature = "windows_live"))]
struct LiveCaptureEntry {
    source: fractalpus_cul::platform::WinDxgiDuplicationSource,
    tile_index: DirtyTileIndex,
}

// SAFETY: `LiveCaptureEntry` is stored strictly inside `Mutex<HashMap<u64, LiveCaptureEntry>>`
// so all access is serialized. `HWND` is process-global and D3D11/DXGI interfaces used here
// are free-threaded when externally synchronized.
#[cfg(all(windows, feature = "windows_live"))]
unsafe impl Send for LiveCaptureEntry {}

/// Captured frame summary returned by `capture_frame`.
struct CaptureFrameSummary {
    hwnd: u64,
    width: u32,
    height: u32,
    seq: u64,
    pixel_hash: u64,
    backend: &'static str,
    dirty_rect_count: usize,
}

/// Dirty-tile summary returned by `dirty_tiles`.
struct DirtyTilesSummary {
    hwnd: u64,
    generation: u64,
    total_tiles: usize,
    dirty_tiles: Vec<[u32; 2]>,
    skipped_tiles: usize,
}

/// Shared resident state served by `culd`.
///
/// All world-state reads and writes are unified onto `locked_ws` so `STATUS`,
/// `SNAPSHOT`, `UPSERT_SURFACE`, and `DELTA` never observe split state.
pub struct DaemonState {
    pub dry_run: bool,
    locked_ws: Mutex<LockedWorldState>,
    ws_cv: Condvar,
    pub arbiter: MultiSurfaceArbiter,
    pub router_backend: Arc<CuldActionBackend>,
    router: ActionChannelRouter<SharedActionBackend>,
    #[cfg(all(windows, feature = "windows_live"))]
    live_captures: Mutex<HashMap<u64, LiveCaptureEntry>>,
    #[cfg(not(all(windows, feature = "windows_live")))]
    _tile_indexes: Mutex<HashMap<u64, DirtyTileIndex>>,
    pub requests_served: AtomicU64,
    pub shutdown: AtomicBool,
}

impl Default for DaemonState {
    fn default() -> Self {
        Self::new_dry_run(DEFAULT_TILE_SIZE)
    }
}

impl DaemonState {
    /// Construct a `DaemonState` with the default dry-run mode (safe for loopback tests).
    pub fn new(tile_size: u32) -> Self {
        Self::new_dry_run(tile_size)
    }

    /// Construct a `DaemonState` explicitly in dry-run mode (no live Win32 dispatch or capture).
    pub fn new_dry_run(tile_size: u32) -> Self {
        Self::new_with_mode(tile_size, true)
    }

    /// Construct a `DaemonState` with explicit `dry_run` mode.
    pub fn new_with_mode(tile_size: u32, dry_run: bool) -> Self {
        let router_backend = Arc::new(CuldActionBackend::new_with_mode(dry_run));
        let router = ActionChannelRouter::new(
            SharedActionBackend(Arc::clone(&router_backend)),
            ForegroundStealPolicy::Deny,
        );
        Self {
            dry_run,
            locked_ws: Mutex::new(LockedWorldState::new(tile_size)),
            ws_cv: Condvar::new(),
            arbiter: MultiSurfaceArbiter::new(),
            router_backend,
            router,
            #[cfg(all(windows, feature = "windows_live"))]
            live_captures: Mutex::new(HashMap::new()),
            #[cfg(not(all(windows, feature = "windows_live")))]
            _tile_indexes: Mutex::new(HashMap::new()),
            requests_served: AtomicU64::new(0),
            shutdown: AtomicBool::new(false),
        }
    }

    fn status_tuple(&self) -> (u64, usize, u64, u64) {
        let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
        let rev = guard.world.revision();
        let surfaces = guard.surface_count.max(self.arbiter.active_surface_count());
        drop(guard);
        let disjoint_ops = self.arbiter.disjoint_ops();
        let object_ops = self.arbiter.object_ops();
        (rev, surfaces, disjoint_ops, object_ops)
    }

    fn snapshot_tuple(&self) -> (u64, u32, usize, usize, u64) {
        let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
        let rev = guard.world.revision();
        let tile_size = guard.world.tile_size();
        let dirty = guard.world.dirty_tiles().len();
        let surfaces = guard.surface_count.max(self.arbiter.active_surface_count());
        let checksum = guard.checksum;
        (rev, tile_size, dirty, surfaces, checksum)
    }

    fn upsert_surface_inner(
        &self,
        id: u64,
        x: i32,
        y: i32,
        w: u32,
        h: u32,
        visible: bool,
    ) -> (u64, u64, u64) {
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
        (rev, gen, checksum)
    }

    fn delta_tuple(&self, since_rev: u64) -> (u64, usize, usize, u64, i32, i32, u64, u64) {
        let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
        let rev = guard.world.revision();
        let dirty = guard.world.dirty_tiles().len();
        let surfaces = guard.surface_count;
        let last_id = guard.last_surface_id;
        let last_x = guard.last_x;
        let last_y = guard.last_y;
        let checksum = guard.checksum;
        let updated = u64::from(rev > since_rev);
        (rev, dirty, surfaces, last_id, last_x, last_y, checksum, updated)
    }

    fn router_status_tuple(&self) -> (&'static str, u64, u64, u64, u64, u64) {
        let policy = match self.router.policy() {
            ForegroundStealPolicy::Deny => "deny",
            ForegroundStealPolicy::AllowExplicitOptIn => "allow_explicit_opt_in",
        };
        let pm = self.router_backend.post_message_ops.load(Ordering::Relaxed);
        let uia = self.router_backend.uia_invoke_ops.load(Ordering::Relaxed);
        let bm = self.router_backend.bm_click_ops.load(Ordering::Relaxed);
        let wc = self.router_backend.wm_char_ops.load(Ordering::Relaxed);
        let last_surface = self.router_backend.last_surface_id.load(Ordering::Relaxed);
        (policy, pm, uia, bm, wc, last_surface)
    }

    fn capture_frame_live(&self, hwnd: u64) -> Result<CaptureFrameSummary, String> {
        if self.dry_run {
            return Err("capture_unavailable_dry_run".to_string());
        }
        if hwnd == 0 {
            return Err("invalid_hwnd".to_string());
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            use fractalpus_cul::platform::WinDxgiDuplicationSource;

            let tile_size = {
                let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
                guard.world.tile_size()
            };
            let mut captures = self
                .live_captures
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            let entry = match captures.get_mut(&hwnd) {
                Some(e) => e,
                None => {
                    let source = WinDxgiDuplicationSource::new_for_hwnd(
                        format!("hwnd:{hwnd}"),
                        hwnd as isize,
                        1,
                    )
                    .map_err(|_| "invalid_hwnd".to_string())?;
                    let tile_index = DirtyTileIndex::new(tile_size)
                        .map_err(|e| format!("dirty_tile_init_failed:{e:?}"))?;
                    captures.insert(hwnd, LiveCaptureEntry { source, tile_index });
                    captures.get_mut(&hwnd).expect("inserted capture entry")
                }
            };
            let pf = entry
                .source
                .capture_pixels()
                .map_err(|e| format!("capture_failed:{e}"))?;
            let backend = pf.backend.as_str();
            let dirty_rect_count = pf.dirty_rects.len();
            let width = pf.frame.width;
            let height = pf.frame.height;
            let seq = pf.frame.seq;
            let pixel_hash = pf.pixel_hash;
            drop(captures);

            let mut guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
            if dirty_rect_count > 0 {
                guard.world.mark_dirty_rect(Rect {
                    x: 0,
                    y: 0,
                    width,
                    height,
                });
                guard.refresh_checksum();
            }
            drop(guard);

            Ok(CaptureFrameSummary {
                hwnd,
                width,
                height,
                seq,
                pixel_hash,
                backend,
                dirty_rect_count,
            })
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }

    fn dirty_tiles_live(&self, hwnd: u64) -> Result<DirtyTilesSummary, String> {
        if self.dry_run {
            return Err("dirty_tiles_unavailable_dry_run".to_string());
        }
        if hwnd == 0 {
            return Err("invalid_hwnd".to_string());
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            use fractalpus_cul::perception::snapshot::{SurfaceSnapshot, Transform2D};
            use fractalpus_cul::platform::WinDxgiDuplicationSource;

            let tile_size = {
                let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
                guard.world.tile_size()
            };
            let mut captures = self
                .live_captures
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            let entry = match captures.get_mut(&hwnd) {
                Some(e) => e,
                None => {
                    let source = WinDxgiDuplicationSource::new_for_hwnd(
                        format!("hwnd:{hwnd}"),
                        hwnd as isize,
                        1,
                    )
                    .map_err(|_| "invalid_hwnd".to_string())?;
                    let tile_index = DirtyTileIndex::new(tile_size)
                        .map_err(|e| format!("dirty_tile_init_failed:{e:?}"))?;
                    captures.insert(hwnd, LiveCaptureEntry { source, tile_index });
                    captures.get_mut(&hwnd).expect("inserted capture entry")
                }
            };
            let pf = entry
                .source
                .capture_pixels()
                .map_err(|e| format!("capture_failed:{e}"))?;
            let snapshot = SurfaceSnapshot {
                session_id: 1,
                permitted_scope: format!("window:{hwnd}"),
                display_topology_gen: 1,
                window_lifetime_id: 1,
                surface_revision: pf.frame.seq,
                transform: Transform2D {
                    origin_x: 0,
                    origin_y: 0,
                    scale_dpi: 1000,
                    rotation_quarter_turns: 0,
                },
                binding_id: hwnd,
                record_revision: pf.frame.seq,
                captured_at_us: 0,
                freshness_ttl_us: u64::MAX,
                move_rects: Vec::new(),
                dirty_rects: Vec::new(),
                width: pf.frame.width,
                height: pf.frame.height,
                pixels_rgba: pf.bgra_pixels,
                invalidation_causes: Vec::new(),
            };
            let summary = entry
                .tile_index
                .index_snapshot(&snapshot)
                .map_err(|e| format!("dirty_tile_index_failed:{e:?}"))?;
            let dirty_tiles = summary
                .dirty_tiles
                .iter()
                .map(|c| [c.col, c.row])
                .collect();
            let generation = summary.generation;
            let total_tiles = summary.total_tiles;
            let skipped_tiles = summary.skipped_tiles;
            drop(captures);

            Ok(DirtyTilesSummary {
                hwnd,
                generation,
                total_tiles,
                dirty_tiles,
                skipped_tiles,
            })
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }

    fn json_ok(id: &Value, result: Value) -> (String, bool) {
        let resp = json!({
            "v": IPC_VERSION,
            "id": id,
            "ok": true,
            "result": result,
        });
        (resp.to_string(), false)
    }

    fn json_err(id: &Value, err: &str) -> (String, bool) {
        let resp = json!({
            "v": IPC_VERSION,
            "id": id,
            "ok": false,
            "error": err,
        });
        (resp.to_string(), false)
    }

    fn handle_json_command(&self, raw: &str, req_count: u64) -> (String, bool) {
        let parsed: Value = match serde_json::from_str(raw) {
            Ok(v) => v,
            Err(_) => return Self::json_err(&Value::Null, "invalid_json"),
        };
        let id = parsed.get("id").cloned().unwrap_or(Value::Null);
        let version = parsed.get("v").and_then(|v| v.as_u64());
        if version != Some(IPC_VERSION) {
            return Self::json_err(&id, "unsupported_version");
        }
        let op = match parsed.get("op").and_then(|v| v.as_str()) {
            Some(op) => op,
            None => return Self::json_err(&id, "missing_op"),
        };
        let params = parsed.get("params").unwrap_or(&Value::Null);

        match op {
            "ping" => Self::json_ok(&id, json!({ "pong": true })),
            "status" => {
                let (rev, surfaces, disjoint_ops, object_ops) = self.status_tuple();
                Self::json_ok(
                    &id,
                    json!({
                        "rev": rev,
                        "surfaces": surfaces,
                        "disjoint_ops": disjoint_ops,
                        "object_ops": object_ops,
                        "requests": req_count,
                        "dry_run": self.dry_run,
                    }),
                )
            }
            "snapshot" => {
                let (rev, tile_size, dirty, surfaces, checksum) = self.snapshot_tuple();
                Self::json_ok(
                    &id,
                    json!({
                        "rev": rev,
                        "tile_size": tile_size,
                        "dirty": dirty,
                        "surfaces": surfaces,
                        "checksum": checksum,
                    }),
                )
            }
            "upsert_surface" => {
                let (surf_id, x, y, w, h, visible) = match (
                    params.get("id").and_then(|v| v.as_u64()),
                    params
                        .get("x")
                        .and_then(|v| v.as_i64())
                        .and_then(|n| i32::try_from(n).ok()),
                    params
                        .get("y")
                        .and_then(|v| v.as_i64())
                        .and_then(|n| i32::try_from(n).ok()),
                    params
                        .get("w")
                        .and_then(|v| v.as_u64())
                        .and_then(|n| u32::try_from(n).ok()),
                    params
                        .get("h")
                        .and_then(|v| v.as_u64())
                        .and_then(|n| u32::try_from(n).ok()),
                    params.get("visible").and_then(|v| v.as_bool()),
                ) {
                    (Some(a), Some(b), Some(c), Some(d), Some(e), Some(f)) => (a, b, c, d, e, f),
                    _ => return Self::json_err(&id, "bad_args"),
                };
                let (rev, gen, checksum) = self.upsert_surface_inner(surf_id, x, y, w, h, visible);
                Self::json_ok(
                    &id,
                    json!({
                        "rev": rev,
                        "gen": gen,
                        "checksum": checksum,
                    }),
                )
            }
            "delta" => {
                let since_rev = params
                    .get("since_rev")
                    .and_then(|v| v.as_u64())
                    .unwrap_or(0);
                let (rev, dirty, surfaces, last_id, last_x, last_y, checksum, updated) =
                    self.delta_tuple(since_rev);
                Self::json_ok(
                    &id,
                    json!({
                        "rev": rev,
                        "base": since_rev,
                        "dirty": dirty,
                        "surfaces": surfaces,
                        "last_id": last_id,
                        "last_x": last_x,
                        "last_y": last_y,
                        "checksum": checksum,
                        "updated": updated,
                    }),
                )
            }
            "router_status" => {
                let (policy, pm, uia, bm, wc, last_surface) = self.router_status_tuple();
                Self::json_ok(
                    &id,
                    json!({
                        "policy": policy,
                        "post_message_ops": pm,
                        "uia_invoke_ops": uia,
                        "bm_click_ops": bm,
                        "wm_char_ops": wc,
                        "last_surface": last_surface,
                        "dry_run": self.dry_run,
                    }),
                )
            }
            "route_action" => {
                let surface_id = match params.get("surface_id").and_then(|v| v.as_u64()) {
                    Some(v) => v,
                    None => return Self::json_err(&id, "bad_args"),
                };
                let action = match params.get("action").and_then(|v| v.as_str()) {
                    Some(a) if !a.is_empty() => a,
                    _ => return Self::json_err(&id, "bad_args"),
                };
                let opt_in = params
                    .get("opt_in")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false);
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
                        Self::json_ok(
                            &id,
                            json!({
                                "channel": ch,
                                "surface": surface_id,
                                "action": action,
                                "fallback": u8::from(outcome.fallback_used),
                            }),
                        )
                    }
                    Err(err) => Self::json_err(&id, &format!("route_failed:{err}")),
                }
            }
            "post_message" => {
                let surface_id = match params.get("surface_id").and_then(|v| v.as_u64()) {
                    Some(v) => v,
                    None => return Self::json_err(&id, "bad_args"),
                };
                let msg = match params.get("msg").and_then(|v| v.as_str()) {
                    Some(m) => m,
                    None => return Self::json_err(&id, "bad_args"),
                };
                match msg {
                    "BM_CLICK" => {
                        let req = RouteRequest::new(surface_id, "bm_click");
                        match self.router.route(&req) {
                            Ok(outcome) => {
                                let ch = match outcome.channel {
                                    ActionChannelKind::PostMessageW => "post_message_w",
                                    ActionChannelKind::UiaInvokePattern => "uia_invoke_pattern",
                                };
                                Self::json_ok(
                                    &id,
                                    json!({
                                        "channel": ch,
                                        "surface": surface_id,
                                        "msg": "BM_CLICK",
                                        "code": BM_CLICK,
                                        "fallback": u8::from(outcome.fallback_used),
                                    }),
                                )
                            }
                            Err(err) => Self::json_err(&id, &format!("route_failed:{err}")),
                        }
                    }
                    "WM_CHAR" => {
                        let char_code = match params.get("arg") {
                            Some(Value::Number(n)) => match n.as_u64().and_then(|v| u32::try_from(v).ok()) {
                                Some(c) => c,
                                None => return Self::json_err(&id, "bad_args"),
                            },
                            Some(Value::String(s)) => {
                                if let Ok(code) = s.parse::<u32>() {
                                    code
                                } else {
                                    let mut chars = s.chars();
                                    match (chars.next(), chars.next()) {
                                        (Some(c), None) => c as u32,
                                        _ => return Self::json_err(&id, "bad_args"),
                                    }
                                }
                            }
                            _ => return Self::json_err(&id, "bad_args"),
                        };
                        let req = RouteRequest::new(surface_id, format!("wm_char:{char_code}"));
                        match self.router.route(&req) {
                            Ok(outcome) => {
                                let ch = match outcome.channel {
                                    ActionChannelKind::PostMessageW => "post_message_w",
                                    ActionChannelKind::UiaInvokePattern => "uia_invoke_pattern",
                                };
                                Self::json_ok(
                                    &id,
                                    json!({
                                        "channel": ch,
                                        "surface": surface_id,
                                        "msg": "WM_CHAR",
                                        "code": WM_CHAR,
                                        "char_code": char_code,
                                        "fallback": u8::from(outcome.fallback_used),
                                    }),
                                )
                            }
                            Err(err) => Self::json_err(&id, &format!("route_failed:{err}")),
                        }
                    }
                    _ => Self::json_err(&id, "unsupported_msg"),
                }
            }
            "capture_frame" => {
                let hwnd = match params
                    .get("hwnd")
                    .or_else(|| params.get("surface_id"))
                    .and_then(|v| v.as_u64())
                {
                    Some(h) => h,
                    None => return Self::json_err(&id, "bad_args"),
                };
                match self.capture_frame_live(hwnd) {
                    Ok(summary) => Self::json_ok(
                        &id,
                        json!({
                            "hwnd": summary.hwnd,
                            "width": summary.width,
                            "height": summary.height,
                            "seq": summary.seq,
                            "pixel_hash": summary.pixel_hash,
                            "backend": summary.backend,
                            "dirty_rect_count": summary.dirty_rect_count,
                        }),
                    ),
                    Err(err) => Self::json_err(&id, &err),
                }
            }
            "dirty_tiles" => {
                let hwnd = match params
                    .get("hwnd")
                    .or_else(|| params.get("surface_id"))
                    .and_then(|v| v.as_u64())
                {
                    Some(h) => h,
                    None => return Self::json_err(&id, "bad_args"),
                };
                match self.dirty_tiles_live(hwnd) {
                    Ok(summary) => Self::json_ok(
                        &id,
                        json!({
                            "hwnd": summary.hwnd,
                            "generation": summary.generation,
                            "total_tiles": summary.total_tiles,
                            "dirty_count": summary.dirty_tiles.len(),
                            "skipped_tiles": summary.skipped_tiles,
                            "dirty_tiles": summary.dirty_tiles,
                        }),
                    ),
                    Err(err) => Self::json_err(&id, &err),
                }
            }
            "shutdown" => {
                self.shutdown.store(true, Ordering::Release);
                self.ws_cv.notify_all();
                let (resp, _) = Self::json_ok(&id, json!({ "bye": true }));
                (resp, true)
            }
            _ => Self::json_err(&id, "unknown_op"),
        }
    }

    pub fn handle_command(&self, raw: &str) -> (String, bool) {
        let cmd = raw.trim();
        let req_count = self.requests_served.fetch_add(1, Ordering::Relaxed) + 1;

        if cmd.starts_with('{') {
            return self.handle_json_command(cmd, req_count);
        }

        match cmd {
            "PING" => ("PONG".to_string(), false),
            "STATUS" => {
                let (rev, surfaces, disjoint_ops, object_ops) = self.status_tuple();
                (
                    format!(
                        "OK rev={rev} surfaces={surfaces} disjoint_ops={disjoint_ops} object_ops={object_ops} requests={req_count}"
                    ),
                    false,
                )
            }
            "SNAPSHOT" => {
                let (rev, tile_size, dirty, surfaces, _checksum) = self.snapshot_tuple();
                (
                    format!(
                        "OK rev={rev} tile_size={tile_size} dirty={dirty} surfaces={surfaces}"
                    ),
                    false,
                )
            }
            "ROUTER_STATUS" => {
                let (policy, pm, uia, bm, wc, last_surface) = self.router_status_tuple();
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
                        let (rev, gen, checksum) = self.upsert_surface_inner(id, x, y, w, h, visible);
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
                        let (rev, dirty, surfaces, last_id, last_x, last_y, checksum, updated) =
                            self.delta_tuple(since_rev);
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

/// Start a resident TCP loopback server bound to `bind_addr` in dry-run mode.
/// Returns the bound `SocketAddr`, shared `DaemonState`, and server thread handle.
pub fn spawn_server_dry_run(
    bind_addr: &str,
) -> io::Result<(SocketAddr, Arc<DaemonState>, thread::JoinHandle<()>)> {
    let listener = TcpListener::bind(bind_addr)?;
    let local_addr = listener.local_addr()?;
    let state = Arc::new(DaemonState::new_dry_run(DEFAULT_TILE_SIZE));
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

/// Start a resident TCP loopback server bound to `bind_addr` (safe dry-run default).
pub fn spawn_server(
    bind_addr: &str,
) -> io::Result<(SocketAddr, Arc<DaemonState>, thread::JoinHandle<()>)> {
    spawn_server_dry_run(bind_addr)
}

/// Run a persistent TCP loopback server in the current thread.
fn run_server(bind_addr: &str, dry_run: bool) -> io::Result<()> {
    let listener = TcpListener::bind(bind_addr)?;
    let local_addr = listener.local_addr()?;
    let state = Arc::new(DaemonState::new_with_mode(DEFAULT_TILE_SIZE, dry_run));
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

/// Run a Windows Named Pipe JSON-lines server in the current thread.
#[cfg(all(windows, feature = "windows_live"))]
fn run_pipe_server(pipe_name: &str, dry_run: bool) -> io::Result<()> {
    use windows::core::PCWSTR;
    use windows::Win32::Foundation::{
        CloseHandle, ERROR_PIPE_CONNECTED, HANDLE, INVALID_HANDLE_VALUE,
    };
    use windows::Win32::Storage::FileSystem::{ReadFile, WriteFile, PIPE_ACCESS_DUPLEX};
    use windows::Win32::System::Pipes::{
        ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, PIPE_READMODE_BYTE,
        PIPE_TYPE_BYTE, PIPE_UNLIMITED_INSTANCES, PIPE_WAIT,
    };

    let wide_name: Vec<u16> = pipe_name.encode_utf16().chain(std::iter::once(0)).collect();
    let state = Arc::new(DaemonState::new_with_mode(DEFAULT_TILE_SIZE, dry_run));
    println!("culd listening on {pipe_name}");
    let _ = io::stdout().flush();

    while !state.shutdown.load(Ordering::Acquire) {
        let pipe_handle: HANDLE = unsafe {
            CreateNamedPipeW(
                PCWSTR(wide_name.as_ptr()),
                PIPE_ACCESS_DUPLEX,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
                PIPE_UNLIMITED_INSTANCES,
                65_536,
                65_536,
                0,
                None,
            )
        };
        if pipe_handle == INVALID_HANDLE_VALUE {
            return Err(io::Error::last_os_error());
        }

        let connected = match unsafe { ConnectNamedPipe(pipe_handle, None) } {
            Ok(()) => true,
            Err(err) => err.code() == ERROR_PIPE_CONNECTED.to_hresult(),
        };
        if !connected {
            unsafe {
                let _ = CloseHandle(pipe_handle);
            }
            continue;
        }

        let client_state = Arc::clone(&state);
        let raw_handle = pipe_handle.0 as usize;
        thread::spawn(move || {
            let handle = HANDLE(raw_handle as *mut core::ffi::c_void);
            let mut pending: Vec<u8> = Vec::with_capacity(4096);
            let mut chunk = [0u8; 4096];

            loop {
                let mut bytes_read: u32 = 0;
                let ok = unsafe { ReadFile(handle, Some(&mut chunk), Some(&mut bytes_read), None) };
                if ok.is_err() || bytes_read == 0 {
                    break;
                }
                pending.extend_from_slice(&chunk[..bytes_read as usize]);

                while let Some(pos) = pending.iter().position(|&b| b == b'\n') {
                    let line_bytes: Vec<u8> = pending.drain(..=pos).collect();
                    let line = String::from_utf8_lossy(&line_bytes);
                    let (reply, should_shutdown) = client_state.handle_command(&line);
                    let out = format!("{reply}\n");
                    let mut written: u32 = 0;
                    if unsafe { WriteFile(handle, Some(out.as_bytes()), Some(&mut written), None) }
                        .is_err()
                    {
                        break;
                    }
                    if should_shutdown {
                        unsafe {
                            let _ = DisconnectNamedPipe(handle);
                            let _ = CloseHandle(handle);
                        }
                        return;
                    }
                }
            }

            unsafe {
                let _ = DisconnectNamedPipe(handle);
                let _ = CloseHandle(handle);
            }
        });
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
    let (addr, _state, handle) = spawn_server_dry_run(DEFAULT_BIND)?;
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
    let (addr, _state, handle) = spawn_server_dry_run(DEFAULT_BIND)?;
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

                    let expected =
                        compute_state_checksum(rev, dirty, surfaces, last_id, last_x, last_y);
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
    let mut pipe_name: Option<String> = None;
    let mut dry_run = !cfg!(all(windows, feature = "windows_live"));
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
            "--pipe" => {
                if let Some(val) = args.get(i + 1) {
                    pipe_name = Some(val.clone());
                    i += 2;
                    continue;
                }
                eprintln!("error: --pipe requires a Windows named pipe path (e.g. \\\\.\\pipe\\culd)");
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
            "--help" | "-h" => {
                println!(
                    "Usage: culd [--bind <addr>] [--pipe \\\\.\\pipe\\<name>] [--dry-run] [--bench [N]] [--ws-bench [--ws-writers N] [--ws-readers N] [--ws-iters N]]"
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

    if let Some(pipe) = pipe_name {
        #[cfg(all(windows, feature = "windows_live"))]
        {
            if let Err(err) = run_pipe_server(&pipe, dry_run) {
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

    if let Err(err) = run_server(&bind_addr, dry_run) {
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
        assert!(
            snap.starts_with("OK rev=0 tile_size=64 dirty=0 surfaces=0"),
            "got: {snap}"
        );

        let unknown = send_cmd(&mut writer, &mut reader, "NOPE");
        assert_eq!(unknown, "ERR UNKNOWN_CMD");

        let bye = send_cmd(&mut writer, &mut reader, "SHUTDOWN");
        assert_eq!(bye, "OK BYE");

        drop(writer);
        drop(reader);
        handle.join().expect("server thread join");
    }

    #[test]
    fn upsert_surface_reflected_in_status_and_snapshot() {
        let (addr, _state, handle) = spawn_server_dry_run("127.0.0.1:0").expect("spawn server");
        let stream = TcpStream::connect(addr).expect("connect");
        stream.set_nodelay(true).expect("nodelay");
        let mut writer = stream.try_clone().expect("clone");
        let mut reader = BufReader::new(stream);

        let up = send_cmd(&mut writer, &mut reader, "UPSERT_SURFACE 7 10 20 128 64 true");
        assert!(up.starts_with("OK rev=1 gen=1 checksum="), "got: {up}");

        let status = send_cmd(&mut writer, &mut reader, "STATUS");
        assert!(status.starts_with("OK rev=1 surfaces=1"), "got: {status}");

        let snap = send_cmd(&mut writer, &mut reader, "SNAPSHOT");
        assert!(snap.starts_with("OK rev=1 tile_size=64 "), "got: {snap}");
        assert!(snap.contains("surfaces=1"), "got: {snap}");
        assert!(
            parse_kv_u64(&snap, "dirty").unwrap_or(0) > 0,
            "expected dirty tiles > 0 after UPSERT_SURFACE, got: {snap}"
        );

        assert_eq!(send_cmd(&mut writer, &mut reader, "SHUTDOWN"), "OK BYE");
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
    fn json_ipc_v1_round_trip() {
        let (addr, _state, handle) = spawn_server_dry_run("127.0.0.1:0").expect("spawn server");
        let stream = TcpStream::connect(addr).expect("connect");
        stream.set_nodelay(true).expect("nodelay");
        let mut writer = stream.try_clone().expect("clone");
        let mut reader = BufReader::new(stream);

        let send_json =
            |w: &mut TcpStream, r: &mut BufReader<TcpStream>, req: Value| -> Value {
                let raw = send_cmd(w, r, &req.to_string());
                serde_json::from_str(&raw).expect("valid json reply")
            };

        let ping = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "p1", "op": "ping"}),
        );
        assert_eq!(ping["ok"], true);
        assert_eq!(ping["id"], "p1");
        assert_eq!(ping["result"]["pong"], true);

        let bad_ver = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 2, "id": "v2", "op": "ping"}),
        );
        assert_eq!(bad_ver["ok"], false);
        assert_eq!(bad_ver["error"], "unsupported_version");

        let bad_json_raw = send_cmd(&mut writer, &mut reader, "{not valid json");
        let bad_json: Value = serde_json::from_str(&bad_json_raw).expect("valid error json");
        assert_eq!(bad_json["ok"], false);
        assert_eq!(bad_json["error"], "invalid_json");

        let up = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "u1", "op": "upsert_surface", "params": {"id": 11, "x": 5, "y": 10, "w": 64, "h": 64, "visible": true}}),
        );
        assert_eq!(up["ok"], true);
        assert_eq!(up["result"]["rev"], 1);

        let status = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "s1", "op": "status"}),
        );
        assert_eq!(status["ok"], true);
        assert_eq!(status["result"]["rev"], 1);
        assert_eq!(status["result"]["surfaces"], 1);
        assert_eq!(status["result"]["dry_run"], true);

        let snap = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "sn1", "op": "snapshot"}),
        );
        assert_eq!(snap["ok"], true);
        assert_eq!(snap["result"]["rev"], 1);
        assert_eq!(snap["result"]["surfaces"], 1);
        assert_eq!(snap["result"]["tile_size"], 64);

        let delta = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "d1", "op": "delta", "params": {"since_rev": 0}}),
        );
        assert_eq!(delta["ok"], true);
        assert_eq!(delta["result"]["rev"], 1);
        assert_eq!(delta["result"]["updated"], 1);

        let ra = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "r1", "op": "route_action", "params": {"surface_id": 11, "action": "click_btn", "opt_in": false}}),
        );
        assert_eq!(ra["ok"], true);
        assert_eq!(ra["result"]["channel"], "post_message_w");

        let pm = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "m1", "op": "post_message", "params": {"surface_id": 11, "msg": "WM_CHAR", "arg": "Z"}}),
        );
        assert_eq!(pm["ok"], true);
        assert_eq!(pm["result"]["char_code"], 90);

        let rs = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "rs1", "op": "router_status"}),
        );
        assert_eq!(rs["ok"], true);
        assert_eq!(rs["result"]["post_message_ops"], 2);
        assert_eq!(rs["result"]["wm_char_ops"], 1);

        let bye = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "q1", "op": "shutdown"}),
        );
        assert_eq!(bye["ok"], true);
        assert_eq!(bye["result"]["bye"], true);

        drop(writer);
        drop(reader);
        handle.join().expect("server thread join");
    }

    #[test]
    fn capture_frame_and_dirty_tiles_fail_closed() {
        let dry_state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);
        let (cap_dry_raw, _) = dry_state.handle_command(
            r#"{"v":1,"id":"c1","op":"capture_frame","params":{"hwnd":123}}"#,
        );
        let cap_dry: Value = serde_json::from_str(&cap_dry_raw).expect("valid json");
        assert_eq!(cap_dry["ok"], false);
        assert_eq!(cap_dry["error"], "capture_unavailable_dry_run");

        let (dt_dry_raw, _) = dry_state.handle_command(
            r#"{"v":1,"id":"d1","op":"dirty_tiles","params":{"hwnd":123}}"#,
        );
        let dt_dry: Value = serde_json::from_str(&dt_dry_raw).expect("valid json");
        assert_eq!(dt_dry["ok"], false);
        assert_eq!(dt_dry["error"], "dirty_tiles_unavailable_dry_run");

        let live_state = DaemonState::new_with_mode(DEFAULT_TILE_SIZE, false);
        let (cap_zero_raw, _) = live_state.handle_command(
            r#"{"v":1,"id":"c2","op":"capture_frame","params":{"hwnd":0}}"#,
        );
        let cap_zero: Value = serde_json::from_str(&cap_zero_raw).expect("valid json");
        assert_eq!(cap_zero["ok"], false);
        assert_eq!(cap_zero["error"], "invalid_hwnd");

        let (dt_zero_raw, _) = live_state.handle_command(
            r#"{"v":1,"id":"d2","op":"dirty_tiles","params":{"hwnd":0}}"#,
        );
        let dt_zero: Value = serde_json::from_str(&dt_zero_raw).expect("valid json");
        assert_eq!(dt_zero["ok"], false);
        assert_eq!(dt_zero["error"], "invalid_hwnd");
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
