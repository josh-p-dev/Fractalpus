//! Managed desktop leases, processes, window discovery, UI Automation, and desktop moves.

#[cfg(all(windows, feature = "windows_live"))]
use std::sync::atomic::Ordering;
#[cfg(all(windows, feature = "windows_live"))]
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_ghost_hands::platform::uia_win::{run_uia_op_bounded, with_persistent_uia};
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_ghost_hands::platform::virtual_desktop_win::{
    enum_active_desktop_windows_with_allowed_pids, probe_desktop_matrix_capabilities,
    unavailable_watchable_info, SpawnedDesktopProcess, WatchableVirtualDesktopManager,
    WinVirtualDesktop,
};
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_ghost_hands::world_state::virtual_desktop::SpawnAppSpec;
use fractalpus_ghost_hands::world_state::virtual_desktop::{
    format_isolated_desktop_name, DesktopLeasePolicy, DesktopMatrixCapabilities, DesktopTier,
    DesktopWindowInfo, ScreenBounds, UiaElementSummary, WatchableDesktopInfo,
};
use serde_json::{json, Value};

use super::{DaemonState, DEFAULT_UIA_TIMEOUT_MS};

const WATCH_SHORTCUT_FORWARD: &str = "Win+Ctrl+Right";
const WATCH_SHORTCUT_BACK: &str = "Win+Ctrl+Left";

pub(super) fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

#[cfg(all(windows, feature = "windows_live"))]
pub(super) struct LiveDesktopInner {
    pub(super) desktop: WinVirtualDesktop,
    processes: Mutex<Vec<SpawnedDesktopProcess>>,
}

// SAFETY: `LiveDesktopInner` is shared via `Arc<LiveDesktopInner>` so callers can drop the
// global `managed_desktops` mutex before running blocking Win32/COM/UIA operations.
// `processes` is guarded by its own `Mutex`, and `HDESK`, process, and Job Object handles are
// process-global Win32 kernel objects safe to access across threads when synchronized.
#[cfg(all(windows, feature = "windows_live"))]
unsafe impl Send for LiveDesktopInner {}
#[cfg(all(windows, feature = "windows_live"))]
unsafe impl Sync for LiveDesktopInner {}

struct DryRunDesktopState {
    next_pid: u32,
    next_hwnd: u64,
    pids: Vec<u32>,
    windows: Vec<DesktopWindowInfo>,
}

pub(super) struct ManagedDesktopEntry {
    #[allow(dead_code)]
    desktop_name: String,
    #[allow(dead_code)]
    lease_id: String,
    #[allow(dead_code)]
    reason: String,
    #[allow(dead_code)]
    ttl_ms: u64,
    expires_at_ms: u64,
    pub(super) dry_run: bool,
    #[cfg(all(windows, feature = "windows_live"))]
    pub(super) live: Option<Arc<LiveDesktopInner>>,
    dry_state: Option<DryRunDesktopState>,
}

impl ManagedDesktopEntry {
    pub(super) fn is_expired(&self, now: u64) -> bool {
        now >= self.expires_at_ms
    }

    fn terminate_all_processes(&mut self) -> Vec<u32> {
        let mut terminated = Vec::new();
        #[cfg(all(windows, feature = "windows_live"))]
        if let Some(ref live) = self.live {
            let mut procs = live.processes.lock().unwrap_or_else(|p| p.into_inner());
            for mut proc in procs.drain(..) {
                let pid = proc.pid();
                let _ = proc.terminate();
                terminated.push(pid);
            }
        }
        if let Some(ref mut dry) = self.dry_state {
            terminated.extend(dry.pids.drain(..));
            dry.windows.clear();
        }
        terminated
    }
}

impl Drop for ManagedDesktopEntry {
    fn drop(&mut self) {
        let _ = self.terminate_all_processes();
    }
}

fn filter_windows_in_memory(
    windows: Vec<DesktopWindowInfo>,
    title_contains: Option<&str>,
    pid: Option<u32>,
) -> Vec<DesktopWindowInfo> {
    let needle = title_contains
        .filter(|s| !s.trim().is_empty())
        .map(|s| s.to_lowercase());
    windows
        .into_iter()
        .filter(|w| pid.is_none_or(|p| w.pid == p))
        .filter(|w| {
            needle
                .as_ref()
                .is_none_or(|n| w.title.to_lowercase().contains(n))
        })
        .collect()
}

impl DaemonState {
    /// Terminate all managed desktop child processes and close all owned `HDESK` handles.
    pub fn cleanup_managed_desktops(&self) -> Vec<(String, Vec<u32>)> {
        #[cfg(all(windows, feature = "windows_live"))]
        self.clear_live_captures();
        let entries: Vec<(String, ManagedDesktopEntry)> = {
            let mut guard = self
                .managed_desktops
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            guard.drain().collect()
        };
        let mut cleaned = Vec::with_capacity(entries.len());
        for (name, mut entry) in entries {
            let pids = entry.terminate_all_processes();
            drop(entry);
            cleaned.push((name, pids));
        }
        cleaned
    }

    pub(super) fn desktop_capabilities_inner(&self) -> DesktopMatrixCapabilities {
        if self.dry_run {
            return DesktopMatrixCapabilities {
                os: std::env::consts::OS.to_string(),
                windows_live: cfg!(all(windows, feature = "windows_live")),
                tier1_isolated_hdesk: false,
                tier2_watchable_os_desktop: false,
                tier3_foreground_copilot: false,
                uia_available: false,
                notes: vec!["dry_run mode: in-memory DesktopMatrix simulation".to_string()],
            };
        }
        #[cfg(all(windows, feature = "windows_live"))]
        {
            probe_desktop_matrix_capabilities()
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            DesktopMatrixCapabilities {
                os: std::env::consts::OS.to_string(),
                windows_live: false,
                tier1_isolated_hdesk: false,
                tier2_watchable_os_desktop: false,
                tier3_foreground_copilot: false,
                uia_available: false,
                notes: vec!["windows_live feature not enabled".to_string()],
            }
        }
    }

    pub(super) fn desktop_create_inner(
        &self,
        lease_id: &str,
        reason: &str,
        ttl_ms: u64,
    ) -> Result<Value, String> {
        if self.is_kill_switch_engaged() {
            return Err("kill_switch_engaged".to_string());
        }
        if lease_id.trim().is_empty() || reason.trim().is_empty() || ttl_ms == 0 {
            return Err("bad_args".to_string());
        }
        let desktop_name =
            format_isolated_desktop_name(lease_id).map_err(|e| format!("invalid_lease:{e}"))?;
        let issued_at = now_ms();
        let policy = DesktopLeasePolicy::new(reason, issued_at, ttl_ms)
            .map_err(|e| format!("invalid_lease:{e}"))?;
        let expires_at_ms = policy.expires_at_ms;

        let mut guard = self
            .managed_desktops
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        if guard.contains_key(&desktop_name) {
            return Err("desktop_already_exists".to_string());
        }

        let entry = if self.dry_run {
            ManagedDesktopEntry {
                desktop_name: desktop_name.clone(),
                lease_id: lease_id.to_string(),
                reason: reason.to_string(),
                ttl_ms,
                expires_at_ms,
                dry_run: true,
                #[cfg(all(windows, feature = "windows_live"))]
                live: None,
                dry_state: Some(DryRunDesktopState {
                    next_pid: 1000,
                    next_hwnd: 0x10_000,
                    pids: Vec::new(),
                    windows: Vec::new(),
                }),
            }
        } else {
            #[cfg(all(windows, feature = "windows_live"))]
            {
                let desktop = WinVirtualDesktop::create_isolated(&desktop_name, policy)
                    .map_err(|e| format!("desktop_create_failed:{e}"))?;
                ManagedDesktopEntry {
                    desktop_name: desktop_name.clone(),
                    lease_id: lease_id.to_string(),
                    reason: reason.to_string(),
                    ttl_ms,
                    expires_at_ms,
                    dry_run: false,
                    live: Some(Arc::new(LiveDesktopInner {
                        desktop,
                        processes: Mutex::new(Vec::new()),
                    })),
                    dry_state: None,
                }
            }
            #[cfg(not(all(windows, feature = "windows_live")))]
            {
                return Err("windows_live_not_enabled".to_string());
            }
        };

        guard.insert(desktop_name.clone(), entry);
        Ok(json!({
            "desktop_name": desktop_name,
            "tier": DesktopTier::IsolatedHdesk.as_str(),
            "lease_id": lease_id,
            "reason": reason,
            "ttl_ms": ttl_ms,
            "expires_at_ms": expires_at_ms,
            "dry_run": self.dry_run,
        }))
    }

    pub(super) fn desktop_spawn_inner(
        &self,
        desktop_name: &str,
        executable: &str,
        args: Vec<String>,
        working_dir: Option<String>,
        wait_for_window_ms: u64,
    ) -> Result<Value, String> {
        if self.is_kill_switch_engaged() {
            return Err("kill_switch_engaged".to_string());
        }
        if desktop_name.trim().is_empty() || executable.trim().is_empty() {
            return Err("bad_args".to_string());
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        let _ = (&args, &working_dir, wait_for_window_ms);

        #[cfg(all(windows, feature = "windows_live"))]
        let live_arc = {
            let guard = self
                .managed_desktops
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            let entry = guard
                .get(desktop_name)
                .ok_or_else(|| "desktop_not_found".to_string())?;
            if entry.is_expired(now_ms()) {
                return Err("desktop_lease_expired".to_string());
            }
            if !entry.dry_run {
                let live = entry
                    .live
                    .as_ref()
                    .ok_or_else(|| "desktop_state_corrupt".to_string())?;
                Some(Arc::clone(live))
            } else {
                None
            }
        };

        #[cfg(all(windows, feature = "windows_live"))]
        if let Some(live) = live_arc {
            let mut spec = SpawnAppSpec::new(executable)
                .with_args(args)
                .with_wait_for_window_ms(wait_for_window_ms);
            if let Some(dir) = working_dir {
                spec = spec.with_working_dir(dir);
            }
            let proc = live
                .desktop
                .spawn_process(&spec)
                .map_err(|e| format!("desktop_spawn_failed:{e}"))?;
            let pid = proc.pid();
            // Push BEFORE waiting so a window timeout never leaks the spawned child process,
            // without holding the global `managed_desktops` lock.
            {
                let mut procs = live.processes.lock().unwrap_or_else(|p| p.into_inner());
                procs.push(proc);
            }
            let win = live
                .desktop
                .wait_for_desktop_window(pid, spec.wait_for_window_ms)
                .map_err(|e| format!("desktop_window_wait_failed:{e}"))?;
            let window_count = live.desktop.enum_windows().map(|ws| ws.len()).unwrap_or(1);
            return Ok(json!({
                "desktop_name": desktop_name,
                "pid": pid,
                "hwnd": win.hwnd,
                "window_title": win.title,
                "window_class": win.class_name,
                "window_count": window_count,
                "dry_run": false,
            }));
        }

        let mut guard = self
            .managed_desktops
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        let entry = guard
            .get_mut(desktop_name)
            .ok_or_else(|| "desktop_not_found".to_string())?;
        if entry.is_expired(now_ms()) {
            return Err("desktop_lease_expired".to_string());
        }

        if entry.dry_run {
            let dry = entry
                .dry_state
                .as_mut()
                .ok_or_else(|| "desktop_state_corrupt".to_string())?;
            let pid = dry.next_pid;
            dry.next_pid += 1;
            let hwnd = dry.next_hwnd;
            dry.next_hwnd += 1;
            let title = format!("dry-run:{executable}");
            let class_name = "FractalpusDryRunWindow".to_string();
            dry.pids.push(pid);
            dry.windows.push(DesktopWindowInfo {
                hwnd,
                pid,
                title: title.clone(),
                class_name: class_name.clone(),
                visible: true,
                bounds: ScreenBounds::new(0, 0, 800, 600),
            });
            let window_count = dry.windows.len();
            return Ok(json!({
                "desktop_name": desktop_name,
                "pid": pid,
                "hwnd": hwnd,
                "window_title": title,
                "window_class": class_name,
                "window_count": window_count,
                "dry_run": true,
            }));
        }

        Err("windows_live_not_enabled".to_string())
    }

    pub(super) fn desktop_windows_inner(&self, desktop_name: &str) -> Result<Value, String> {
        if desktop_name.trim().is_empty() {
            return Err("bad_args".to_string());
        }
        #[cfg(all(windows, feature = "windows_live"))]
        let live_arc = {
            let guard = self
                .managed_desktops
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            let entry = guard
                .get(desktop_name)
                .ok_or_else(|| "desktop_not_found".to_string())?;
            if entry.is_expired(now_ms()) {
                return Err("desktop_lease_expired".to_string());
            }
            if entry.dry_run {
                let windows = entry
                    .dry_state
                    .as_ref()
                    .map(|d| d.windows.clone())
                    .unwrap_or_default();
                return Ok(json!({
                    "desktop_name": desktop_name,
                    "windows": windows,
                }));
            }
            let live = entry
                .live
                .as_ref()
                .ok_or_else(|| "desktop_state_corrupt".to_string())?;
            Arc::clone(live)
        };
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let windows = live_arc
                .desktop
                .enum_windows()
                .map_err(|e| format!("desktop_windows_failed:{e}"))?;
            Ok(json!({
                "desktop_name": desktop_name,
                "windows": windows,
            }))
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            let guard = self
                .managed_desktops
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            let entry = guard
                .get(desktop_name)
                .ok_or_else(|| "desktop_not_found".to_string())?;
            if entry.is_expired(now_ms()) {
                return Err("desktop_lease_expired".to_string());
            }
            if entry.dry_run {
                let windows = entry
                    .dry_state
                    .as_ref()
                    .map(|d| d.windows.clone())
                    .unwrap_or_default();
                return Ok(json!({
                    "desktop_name": desktop_name,
                    "windows": windows,
                }));
            }
            Err("windows_live_not_enabled".to_string())
        }
    }

    #[cfg(all(windows, feature = "windows_live"))]
    fn collect_allowed_sandbox_pids(&self) -> Vec<u32> {
        let guard = self
            .managed_desktops
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        let mut allowed = Vec::new();
        for entry in guard.values() {
            if let Some(ref dry) = entry.dry_state {
                allowed.extend(dry.pids.iter().copied());
            }
            #[cfg(all(windows, feature = "windows_live"))]
            if let Some(ref live) = entry.live {
                let procs = live.processes.lock().unwrap_or_else(|p| p.into_inner());
                for p in procs.iter() {
                    allowed.push(p.pid());
                }
            }
        }
        allowed
    }

    pub(super) fn active_windows_inner(
        &self,
        title_contains: Option<&str>,
        pid: Option<u32>,
    ) -> Result<Value, String> {
        if self.dry_run {
            let empty: Vec<DesktopWindowInfo> = Vec::new();
            let filtered = filter_windows_in_memory(empty, title_contains, pid);
            return Ok(json!({ "windows": filtered }));
        }
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let allowed_pids = self.collect_allowed_sandbox_pids();
            let windows =
                enum_active_desktop_windows_with_allowed_pids(title_contains, pid, &allowed_pids)
                    .map_err(|e| format!("active_windows_failed:{e}"))?;
            Ok(json!({ "windows": windows }))
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }

    pub(super) fn desktop_uia_probe_inner(
        &self,
        desktop_name: &str,
        hwnd: u64,
        max_elements: usize,
        timeout_ms: u64,
    ) -> Result<Value, String> {
        if desktop_name.trim().is_empty() || hwnd == 0 {
            return Err("bad_args".to_string());
        }
        #[cfg(all(windows, feature = "windows_live"))]
        let live_arc = {
            let guard = self
                .managed_desktops
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            let entry = guard
                .get(desktop_name)
                .ok_or_else(|| "desktop_not_found".to_string())?;
            if entry.is_expired(now_ms()) {
                return Err("desktop_lease_expired".to_string());
            }
            if max_elements == 0 || entry.dry_run {
                return Ok(json!({
                    "desktop_name": desktop_name,
                    "hwnd": hwnd,
                    "elements": Vec::<UiaElementSummary>::new(),
                    "uia_fallback_used": false,
                    "uia_fallback_reason": Value::Null,
                    "uia_timeout_ms": timeout_ms,
                }));
            }
            let live = entry
                .live
                .as_ref()
                .ok_or_else(|| "desktop_state_corrupt".to_string())?;
            Arc::clone(live)
        };
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let outcome = live_arc
                .desktop
                .probe_uia_with_metadata(hwnd, max_elements, timeout_ms)
                .map_err(|e| format!("desktop_uia_probe_failed:{e}"))?;
            Ok(json!({
                "desktop_name": desktop_name,
                "hwnd": hwnd,
                "elements": outcome.elements,
                "uia_fallback_used": outcome.uia_fallback_used,
                "uia_fallback_reason": outcome.uia_fallback_reason,
                "uia_timeout_ms": outcome.uia_timeout_ms,
            }))
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            let guard = self
                .managed_desktops
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            let entry = guard
                .get(desktop_name)
                .ok_or_else(|| "desktop_not_found".to_string())?;
            if entry.is_expired(now_ms()) {
                return Err("desktop_lease_expired".to_string());
            }
            if max_elements == 0 || entry.dry_run {
                return Ok(json!({
                    "desktop_name": desktop_name,
                    "hwnd": hwnd,
                    "elements": Vec::<UiaElementSummary>::new(),
                    "uia_fallback_used": false,
                    "uia_fallback_reason": Value::Null,
                    "uia_timeout_ms": timeout_ms,
                }));
            }
            Err("windows_live_not_enabled".to_string())
        }
    }

    pub(super) fn desktop_uia_op_inner(&self, op: &str, params: &Value) -> Result<Value, String> {
        if self.is_kill_switch_engaged() {
            return Err("kill_switch_engaged".to_string());
        }
        let hwnd = params
            .get("hwnd")
            .and_then(|v| v.as_u64())
            .filter(|&h| h != 0)
            .ok_or_else(|| "invalid_hwnd".to_string())?;
        let desktop_name = params
            .get("desktop_name")
            .and_then(|v| v.as_str())
            .filter(|s| !s.trim().is_empty())
            .map(ToOwned::to_owned);
        let _name = params
            .get("name")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(ToOwned::to_owned);
        let _automation_id = params
            .get("automation_id")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(ToOwned::to_owned);
        let _value = if op == "uia_set_value" {
            Some(
                params
                    .get("value")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| "bad_args".to_string())?
                    .to_owned(),
            )
        } else {
            None
        };
        let timeout_ms = params
            .get("timeout_ms")
            .and_then(|v| v.as_u64())
            .unwrap_or(DEFAULT_UIA_TIMEOUT_MS);

        if self.dry_run {
            if let Some(ref dname) = desktop_name {
                let guard = self
                    .managed_desktops
                    .lock()
                    .unwrap_or_else(|p| p.into_inner());
                let entry = guard
                    .get(dname)
                    .ok_or_else(|| "desktop_not_found".to_string())?;
                if entry.is_expired(now_ms()) {
                    return Err("desktop_lease_expired".to_string());
                }
            }
            return Ok(json!({
                "ok": true,
                "op": op,
                "hwnd": hwnd,
                "desktop_name": desktop_name,
                "timeout_ms": timeout_ms,
                "dry_run": true,
            }));
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            let live_opt = if let Some(ref dname) = desktop_name {
                let guard = self
                    .managed_desktops
                    .lock()
                    .unwrap_or_else(|p| p.into_inner());
                let entry = guard
                    .get(dname)
                    .ok_or_else(|| "desktop_not_found".to_string())?;
                if entry.is_expired(now_ms()) {
                    return Err("desktop_lease_expired".to_string());
                }
                let live = entry
                    .live
                    .as_ref()
                    .ok_or_else(|| "desktop_state_corrupt".to_string())?;
                Some(Arc::clone(live))
            } else {
                None
            };

            let op_owned = op.to_string();
            let exec = move || {
                let _guard = match live_opt {
                    Some(ref live) => Some(live.desktop.attach_current_thread()?),
                    None => None,
                };
                with_persistent_uia(|backend| {
                    let hwnd_isize = hwnd as isize;
                    match op_owned.as_str() {
                        "uia_invoke" => backend.invoke_target(
                            hwnd_isize,
                            _automation_id.as_deref(),
                            _name.as_deref(),
                        ),
                        "uia_set_value" => backend.set_value_target(
                            hwnd_isize,
                            _value.as_deref().unwrap_or(""),
                            _automation_id.as_deref(),
                            _name.as_deref(),
                        ),
                        "uia_toggle" => backend.toggle_target(
                            hwnd_isize,
                            _automation_id.as_deref(),
                            _name.as_deref(),
                        ),
                        _ => Err(fractalpus_ghost_hands::platform::PlatformError::PermissionDenied(
                            "unsupported_uia_op",
                        )),
                    }
                })
            };
            run_uia_op_bounded(timeout_ms, exec).map_err(|e| format!("{op}_failed:{e}"))?;
            self.router_backend
                .uia_invoke_ops
                .fetch_add(1, Ordering::Relaxed);
            self.router_backend
                .last_surface_id
                .store(hwnd, Ordering::Relaxed);
            Ok(json!({
                "ok": true,
                "op": op,
                "hwnd": hwnd,
                "desktop_name": desktop_name,
                "timeout_ms": timeout_ms,
                "dry_run": false,
            }))
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }

    pub(super) fn desktop_close_inner(&self, desktop_name: &str) -> Result<Value, String> {
        if desktop_name.trim().is_empty() {
            return Err("bad_args".to_string());
        }
        let mut entry = {
            let mut guard = self
                .managed_desktops
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            guard
                .remove(desktop_name)
                .ok_or_else(|| "desktop_not_found".to_string())?
        };
        let terminated_pids = entry.terminate_all_processes();
        drop(entry);
        #[cfg(all(windows, feature = "windows_live"))]
        self.evict_stale_live_captures();
        Ok(json!({
            "desktop_name": desktop_name,
            "closed": true,
            "terminated_pids": terminated_pids,
        }))
    }

    pub(super) fn watchable_inspect_inner(
        &self,
        hwnd: u64,
    ) -> Result<WatchableDesktopInfo, String> {
        if hwnd == 0 {
            return Err("invalid_hwnd".to_string());
        }
        if self.dry_run {
            return Ok(WatchableDesktopInfo {
                supported: false,
                available_via: "dry_run".to_string(),
                window_desktop_guid: None,
                on_current_desktop: false,
                watch_shortcut_forward: WATCH_SHORTCUT_FORWARD.to_string(),
                watch_shortcut_back: WATCH_SHORTCUT_BACK.to_string(),
                note: Some("dry_run mode".to_string()),
            });
        }
        #[cfg(all(windows, feature = "windows_live"))]
        {
            Ok(WatchableVirtualDesktopManager::new()
                .map(|m| m.inspect_window(hwnd))
                .unwrap_or_else(|e| unavailable_watchable_info(e.to_string())))
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Ok(WatchableDesktopInfo {
                supported: false,
                available_via: "unavailable".to_string(),
                window_desktop_guid: None,
                on_current_desktop: false,
                watch_shortcut_forward: WATCH_SHORTCUT_FORWARD.to_string(),
                watch_shortcut_back: WATCH_SHORTCUT_BACK.to_string(),
                note: Some("windows_live feature not enabled".to_string()),
            })
        }
    }

    pub(super) fn watchable_move_inner(
        &self,
        hwnd: u64,
        desktop_guid: &str,
    ) -> Result<Value, String> {
        if self.is_kill_switch_engaged() {
            return Err("kill_switch_engaged".to_string());
        }
        if hwnd == 0 {
            return Err("invalid_hwnd".to_string());
        }
        if desktop_guid.trim().is_empty() {
            return Err("bad_args".to_string());
        }
        if self.dry_run {
            return Ok(json!({
                "hwnd": hwnd,
                "desktop_guid": desktop_guid,
                "moved": true,
                "dry_run": true,
            }));
        }
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let mgr = WatchableVirtualDesktopManager::new()
                .map_err(|e| format!("watchable_manager_unavailable:{e}"))?;
            mgr.move_window_to_desktop(hwnd, desktop_guid)
                .map_err(|e| format!("watchable_move_failed:{e}"))?;
            Ok(json!({
                "hwnd": hwnd,
                "desktop_guid": desktop_guid,
                "moved": true,
            }))
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }
}
