//! Shared daemon state, action routing, and atomic world-state updates.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex, RwLock};

#[cfg(not(all(windows, feature = "windows_live")))]
use fractalpus_ghost_hands::perception::dirty_tiles::DirtyTileIndex;
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_ghost_hands::platform::interrupt_win::{WinHumanInterruptSource, WinInterruptConfig};
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_ghost_hands::platform::uia_win::{run_uia_op_bounded, WinUiaBackend};
use fractalpus_ghost_hands::seat::multi_surface::MultiSurfaceArbiter;
use fractalpus_ghost_hands::world_state::{
    AtomicKillSwitch, KillSwitch, Rect, StaticAllowlist, SurfaceAllowlist, SurfaceId, WorldState,
};
use fractalpus_ghost_hands::{
    ActionChannelBackend, ActionChannelRouter, ForegroundStealPolicy, RouteRequest,
};

#[cfg(all(windows, feature = "windows_live"))]
use super::capture::LiveCaptureEntry;
use super::desktops::ManagedDesktopEntry;
use super::DEFAULT_TILE_SIZE;
#[cfg(all(windows, feature = "windows_live"))]
use super::{BM_CLICK, DEFAULT_UIA_TIMEOUT_MS, WM_CHAR};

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

/// Non-activating action backend backing `ActionChannelRouter` inside `ghost-handsd`.
///
/// In `dry_run` mode (default on non-`windows_live` builds or when `--dry-run`
/// is supplied), operations are recorded deterministically without OS dispatch.
/// On `#[cfg(all(windows, feature = "windows_live"))]` with `dry_run == false`,
/// dispatches fail closed on `KillSwitch`, `SurfaceAllowlist`, and invalid HWND
/// before invoking non-activating Win32 `PostMessageW`.
pub struct GhostHandsdActionBackend {
    pub dry_run: bool,
    pub kill_switch: Arc<AtomicKillSwitch>,
    pub allowlist: Arc<DynamicSurfaceAllowlist>,
    pub post_message_ops: AtomicU64,
    pub uia_invoke_ops: AtomicU64,
    pub bm_click_ops: AtomicU64,
    pub wm_char_ops: AtomicU64,
    pub last_surface_id: AtomicU64,
}

impl Default for GhostHandsdActionBackend {
    fn default() -> Self {
        Self::new_dry_run()
    }
}

impl GhostHandsdActionBackend {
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
        self.last_surface_id
            .store(req.surface_id, Ordering::Relaxed);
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
    backend: &GhostHandsdActionBackend,
    req: &RouteRequest,
) -> Result<String, String> {
    use fractalpus_ghost_hands::platform::{parse_action_kind, WindowMessageAdapter};
    use fractalpus_ghost_hands::world_state::KillSwitch;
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
            Arc::clone(&backend.kill_switch) as Arc<dyn fractalpus_ghost_hands::world_state::KillSwitch>,
            Arc::clone(&backend.allowlist)
                as Arc<dyn fractalpus_ghost_hands::world_state::SurfaceAllowlist>,
            false,
        );
        adapter
            .dispatch_raw(sid, &wm_action)
            .map_err(|e| format!("post_message_failed:{e:?}"))?;
        return Ok(format!("dispatched {} via PostMessageW", req.action));
    }
    Err(format!("unsupported_live_action:{}", req.action))
}

impl ActionChannelBackend for GhostHandsdActionBackend {
    fn post_message(&self, req: &RouteRequest) -> Result<String, String> {
        if self.dry_run {
            self.record_post_message(req);
            return Ok(format!(
                "dispatched {} via PostMessageW (dry-run)",
                req.action
            ));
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
            self.last_surface_id
                .store(req.surface_id, Ordering::Relaxed);
            return Ok(format!(
                "dispatched {} via UiaInvokePattern (dry-run)",
                req.action
            ));
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            use fractalpus_ghost_hands::world_state::KillSwitch;

            if self.kill_switch.is_engaged() {
                return Err("kill_switch_engaged".to_string());
            }
            let sid = SurfaceId(req.surface_id);
            if !self.allowlist.is_allowed(sid) {
                return Err(format!("surface_not_allowed:{}", req.surface_id));
            }
            if req.surface_id == 0 {
                return Err("invalid_hwnd".to_string());
            }
            let hwnd = req.surface_id as isize;
            let action = req.action.clone();
            let lower = action.to_ascii_lowercase();
            let result_msg = run_uia_op_bounded(DEFAULT_UIA_TIMEOUT_MS, move || {
                let backend = WinUiaBackend::new()?;
                if let Some(val) = lower
                    .strip_prefix("set_value:")
                    .or_else(|| lower.strip_prefix("value:"))
                {
                    let orig_val = action.split_once(':').map(|(_, v)| v).unwrap_or(val);
                    backend.set_value_target(hwnd, orig_val, None, None)?;
                    Ok(format!("dispatched {action} via UiaValuePattern"))
                } else if lower == "toggle" {
                    backend.toggle_target(hwnd, None, None)?;
                    Ok("dispatched toggle via UiaTogglePattern".to_string())
                } else {
                    backend.invoke_target(hwnd, None, None)?;
                    Ok(format!("dispatched {action} via UiaInvokePattern"))
                }
            })
            .map_err(|e| format!("uia_invoke_failed:{e}"))?;
            self.uia_invoke_ops.fetch_add(1, Ordering::Relaxed);
            self.last_surface_id
                .store(req.surface_id, Ordering::Relaxed);
            Ok(result_msg)
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }
}

pub(super) struct SharedActionBackend(Arc<GhostHandsdActionBackend>);

impl ActionChannelBackend for SharedActionBackend {
    fn post_message(&self, req: &RouteRequest) -> Result<String, String> {
        self.0.post_message(req)
    }

    fn uia_invoke(&self, req: &RouteRequest) -> Result<String, String> {
        self.0.uia_invoke(req)
    }
}

/// Deterministic 64-bit checksum for atomic world-state snapshot verification.
pub(super) fn compute_state_checksum(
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
pub(super) struct LockedWorldState {
    pub(super) world: WorldState,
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

    pub(super) fn refresh_checksum(&mut self) -> u64 {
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

#[cfg(all(windows, feature = "windows_live"))]
pub(super) struct SendDxgiSource(
    pub(super) fractalpus_ghost_hands::platform::WinDxgiDuplicationSource,
);

#[cfg(all(windows, feature = "windows_live"))]
unsafe impl Send for SendDxgiSource {}

/// Shared resident state served by `ghost-handsd`.
///
/// All world-state reads and writes are unified onto `locked_ws` so `STATUS`,
/// `SNAPSHOT`, `UPSERT_SURFACE`, and `DELTA` never observe split state.
pub struct DaemonState {
    pub dry_run: bool,
    pub(super) locked_ws: Mutex<LockedWorldState>,
    pub(super) ws_cv: Condvar,
    pub arbiter: MultiSurfaceArbiter,
    pub router_backend: Arc<GhostHandsdActionBackend>,
    pub(super) router: ActionChannelRouter<SharedActionBackend>,
    kill_switch_path: RwLock<Option<PathBuf>>,
    #[cfg(all(windows, feature = "windows_live"))]
    pub(super) session_interrupt_source: Mutex<WinHumanInterruptSource>,
    pub(super) managed_desktops: Mutex<HashMap<String, ManagedDesktopEntry>>,
    #[cfg(all(windows, feature = "windows_live"))]
    pub(super) live_captures: Mutex<HashMap<u64, LiveCaptureEntry>>,
    #[cfg(all(windows, feature = "windows_live"))]
    pub(super) dxgi_sources: Mutex<HashMap<u64, SendDxgiSource>>,
    #[cfg(all(windows, feature = "windows_live"))]
    pub(super) copilot_controllers: Mutex<
        HashMap<u64, fractalpus_ghost_hands::platform::virtual_desktop_win::ForegroundCopilotController>,
    >,
    #[cfg(not(all(windows, feature = "windows_live")))]
    _tile_indexes: Mutex<HashMap<u64, DirtyTileIndex>>,
    pub(super) tier_contract: Mutex<fractalpus_ghost_hands::tier_contract::TierContractEngine>,
    pub(super) batch_dhash: Mutex<fractalpus_ghost_hands::perception::fast_path::BatchTileDhashEngine>,
    pub(super) axtree_delta: Mutex<fractalpus_ghost_hands::perception::fast_path::AxTreeDeltaEngine>,
    pub requests_served: AtomicU64,
    pub shutdown: AtomicBool,
}

impl Drop for DaemonState {
    fn drop(&mut self) {
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let mut captures = self.live_captures.lock().unwrap_or_else(|p| p.into_inner());
            captures.clear();
            let mut dxgi = self.dxgi_sources.lock().unwrap_or_else(|p| p.into_inner());
            dxgi.clear();
            let mut copilot = self
                .copilot_controllers
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            copilot.clear();
        }
        let _ = self.cleanup_managed_desktops();
    }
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
        let router_backend = Arc::new(GhostHandsdActionBackend::new_with_mode(dry_run));
        // `AtomicKillSwitch::new()` defaults to engaged (fail-closed) for standalone adapters.
        // Inside `DaemonState`, disarm the in-memory switch at startup so daemon RPCs are usable
        // when no filesystem kill switch (`--kill-switch-path` / `FRACTALPUS_GHOST_HANDS_KILL_SWITCH`) is
        // present, while still honoring `router_backend.kill_switch.engage()` immediately and
        // preserving deny-all `allowlist` on legacy `POST_MESSAGE`/`ROUTE_ACTION` live paths.
        router_backend.kill_switch.disarm();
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
            kill_switch_path: RwLock::new(None),
            #[cfg(all(windows, feature = "windows_live"))]
            session_interrupt_source: Mutex::new(WinHumanInterruptSource::new(
                WinInterruptConfig {
                    kill_switch_path: None,
                    env_kill_var: None,
                    monitor_last_input: true,
                },
            )),
            managed_desktops: Mutex::new(HashMap::new()),
            #[cfg(all(windows, feature = "windows_live"))]
            live_captures: Mutex::new(HashMap::new()),
            #[cfg(all(windows, feature = "windows_live"))]
            dxgi_sources: Mutex::new(HashMap::new()),
            #[cfg(all(windows, feature = "windows_live"))]
            copilot_controllers: Mutex::new(HashMap::new()),
            #[cfg(not(all(windows, feature = "windows_live")))]
            _tile_indexes: Mutex::new(HashMap::new()),
            tier_contract: Mutex::new(fractalpus_ghost_hands::tier_contract::TierContractEngine::new()),
            batch_dhash: Mutex::new(
                fractalpus_ghost_hands::perception::fast_path::BatchTileDhashEngine::new(),
            ),
            axtree_delta: Mutex::new(
                fractalpus_ghost_hands::perception::fast_path::AxTreeDeltaEngine::new(),
            ),
            requests_served: AtomicU64::new(0),
            shutdown: AtomicBool::new(false),
        }
    }

    /// Configure an explicit filesystem kill-switch path checked before mutating desktop/input ops.
    pub fn set_kill_switch_path(&self, path: Option<PathBuf>) {
        if let Ok(mut guard) = self.kill_switch_path.write() {
            *guard = path.clone();
        }
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let mut src = self
                .session_interrupt_source
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            *src = WinHumanInterruptSource::new(WinInterruptConfig {
                kill_switch_path: path,
                env_kill_var: None,
                monitor_last_input: true,
            });
        }
    }

    fn resolve_kill_switch_path(&self) -> Option<PathBuf> {
        if let Ok(guard) = self.kill_switch_path.read() {
            if let Some(ref p) = *guard {
                return Some(p.clone());
            }
        }
        std::env::var_os("FRACTALPUS_GHOST_HANDS_KILL_SWITCH")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
    }

    pub(super) fn is_kill_switch_engaged(&self) -> bool {
        if self.router_backend.kill_switch.is_engaged() {
            return true;
        }
        if let Some(path) = self.resolve_kill_switch_path() {
            if path.exists() {
                return true;
            }
        }
        false
    }

    pub(super) fn status_tuple(&self) -> (u64, usize, u64, u64) {
        let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
        let rev = guard.world.revision();
        let surfaces = guard.surface_count.max(self.arbiter.active_surface_count());
        drop(guard);
        let disjoint_ops = self.arbiter.disjoint_ops();
        let object_ops = self.arbiter.object_ops();
        (rev, surfaces, disjoint_ops, object_ops)
    }

    pub(super) fn snapshot_tuple(&self) -> (u64, u32, usize, usize, u64) {
        let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
        let rev = guard.world.revision();
        let tile_size = guard.world.tile_size();
        let dirty = guard.world.dirty_tiles().len();
        let surfaces = guard.surface_count.max(self.arbiter.active_surface_count());
        let checksum = guard.checksum;
        (rev, tile_size, dirty, surfaces, checksum)
    }

    pub(super) fn upsert_surface_inner(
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

    pub(super) fn delta_tuple(
        &self,
        since_rev: u64,
    ) -> (u64, usize, usize, u64, i32, i32, u64, u64) {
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
            rev, dirty, surfaces, last_id, last_x, last_y, checksum, updated,
        )
    }

    pub(super) fn router_status_tuple(&self) -> (&'static str, u64, u64, u64, u64, u64) {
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
}
