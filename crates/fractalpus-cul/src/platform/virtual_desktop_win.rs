#![cfg(all(windows, feature = "windows_live"))]

use std::ffi::{c_void, OsStr};
use std::os::windows::ffi::OsStrExt;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use windows::core::{GUID, PCWSTR, PWSTR};
use windows::Win32::Foundation::{
    CloseHandle, GetLastError, SetLastError, BOOL, ERROR_SUCCESS, HANDLE, HWND, LPARAM, RECT,
    STILL_ACTIVE, WPARAM,
};
use windows::Win32::System::Com::{CoCreateInstance, CLSCTX_INPROC_SERVER};
use windows::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
    SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};
use windows::Win32::System::StationsAndDesktops::{
    CloseDesktop, CreateDesktopW, EnumDesktopWindows, GetThreadDesktop, OpenDesktopW,
    SetThreadDesktop, DESKTOP_CONTROL_FLAGS, DESKTOP_CREATEMENU, DESKTOP_CREATEWINDOW,
    DESKTOP_ENUMERATE, DESKTOP_HOOKCONTROL, DESKTOP_READOBJECTS, DESKTOP_WRITEOBJECTS, HDESK,
};
use windows::Win32::System::Threading::{
    CreateProcessW, GetCurrentThreadId, GetExitCodeProcess, TerminateProcess, WaitForSingleObject,
    CREATE_NEW_PROCESS_GROUP, PROCESS_INFORMATION, STARTUPINFOW,
};
use windows::Win32::UI::Shell::{IVirtualDesktopManager, VirtualDesktopManager};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumChildWindows, EnumWindows, GetClassNameW, GetDlgCtrlID, GetForegroundWindow, GetWindowRect,
    GetWindowTextLengthW, GetWindowTextW, GetWindowThreadProcessId, IsWindow, IsWindowVisible,
    PostMessageW,
};

use crate::platform::human_interrupt::HumanInterruptSource;
use crate::platform::interrupt_win::WinHumanInterruptSource;
use crate::platform::uia_win::{is_com_uia_available, ComGuard, WinUiaBackend};
use crate::platform::PlatformError;
use crate::world_state::virtual_desktop::{
    format_isolated_desktop_name, DesktopCaptureSummary, DesktopLeasePolicy,
    DesktopMatrixCapabilities, DesktopWindowInfo, ScreenBounds, SpawnAppSpec, UiaElementSummary,
    WatchableDesktopInfo,
};

/// Least-privilege access mask for isolated agent desktops.
///
/// Intentionally excludes `DESKTOP_SWITCHDESKTOP` so this handle cannot switch
/// the interactive user's active desktop.
const DESKTOP_ISOLATED_ACCESS: u32 = DESKTOP_READOBJECTS.0
    | DESKTOP_CREATEWINDOW.0
    | DESKTOP_CREATEMENU.0
    | DESKTOP_WRITEOBJECTS.0
    | DESKTOP_ENUMERATE.0
    | DESKTOP_HOOKCONTROL.0;

const WATCH_SHORTCUT_FORWARD: &str = "Win+Ctrl+Right";
const WATCH_SHORTCUT_BACK: &str = "Win+Ctrl+Left";
const WATCH_AVAILABLE_VIA: &str = "IVirtualDesktopManager";

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

fn to_wide_null(name: &str) -> Result<Vec<u16>, PlatformError> {
    if name.trim().is_empty() || name.contains('\0') {
        return Err(PlatformError::PermissionDenied("invalid_desktop_name"));
    }
    Ok(OsStr::new(name)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect())
}

fn to_wide_null_raw(value: &str, err: &'static str) -> Result<Vec<u16>, PlatformError> {
    if value.contains('\0') {
        return Err(PlatformError::PermissionDenied(err));
    }
    Ok(OsStr::new(value)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect())
}

fn quote_win32_arg(arg: &str) -> String {
    if !arg.is_empty() && !arg.chars().any(|c| c == ' ' || c == '\t' || c == '"') {
        return arg.to_string();
    }

    let mut out = String::with_capacity(arg.len() + 2);
    out.push('"');
    let mut backslashes = 0usize;
    for ch in arg.chars() {
        match ch {
            '\\' => {
                backslashes += 1;
            }
            '"' => {
                for _ in 0..(backslashes * 2 + 1) {
                    out.push('\\');
                }
                out.push('"');
                backslashes = 0;
            }
            _ => {
                for _ in 0..backslashes {
                    out.push('\\');
                }
                out.push(ch);
                backslashes = 0;
            }
        }
    }
    for _ in 0..(backslashes * 2) {
        out.push('\\');
    }
    out.push('"');
    out
}

fn is_valid_hwnd(hwnd: u64) -> Option<HWND> {
    if hwnd == 0 {
        return None;
    }
    let handle = HWND(hwnd as usize as *mut c_void);
    if unsafe { IsWindow(handle).as_bool() } {
        Some(handle)
    } else {
        None
    }
}

fn read_window_text(hwnd: HWND) -> String {
    let len = unsafe { GetWindowTextLengthW(hwnd) };
    if len <= 0 {
        return String::new();
    }
    let cap = (len as usize).min(4096).saturating_add(1);
    let mut buf = vec![0u16; cap];
    let copied = unsafe { GetWindowTextW(hwnd, &mut buf) };
    if copied <= 0 {
        return String::new();
    }
    String::from_utf16_lossy(&buf[..copied as usize])
}

fn read_window_class(hwnd: HWND) -> String {
    let mut buf = [0u16; 256];
    let copied = unsafe { GetClassNameW(hwnd, &mut buf) };
    if copied <= 0 {
        return String::new();
    }
    String::from_utf16_lossy(&buf[..copied as usize])
}

fn read_window_bounds(hwnd: HWND) -> ScreenBounds {
    let mut rect = RECT::default();
    if unsafe { GetWindowRect(hwnd, &mut rect) }.is_err() {
        return ScreenBounds::new(0, 0, 0, 0);
    }
    let width = (rect.right as i64 - rect.left as i64)
        .max(0)
        .min(u32::MAX as i64) as u32;
    let height = (rect.bottom as i64 - rect.top as i64)
        .max(0)
        .min(u32::MAX as i64) as u32;
    ScreenBounds::new(rect.left, rect.top, width, height)
}

fn read_ctrl_id_string(hwnd: HWND) -> String {
    let id = unsafe { GetDlgCtrlID(hwnd) };
    if id != 0 {
        id.to_string()
    } else {
        String::new()
    }
}

fn is_ignored_helper_class(class_name: &str) -> bool {
    matches!(
        class_name,
        "Default IME" | "MSCTFIME UI" | "CicMarshalWndClass" | "IME"
    )
}

fn filter_windows(
    windows: Vec<DesktopWindowInfo>,
    title_substr: Option<&str>,
    pid: Option<u32>,
) -> Vec<DesktopWindowInfo> {
    let needle = title_substr
        .filter(|s| !s.trim().is_empty())
        .map(|s| s.to_lowercase());
    windows
        .into_iter()
        .filter(|w| pid.map_or(true, |p| w.pid == p))
        .filter(|w| {
            needle
                .as_ref()
                .map_or(true, |n| w.title.to_lowercase().contains(n))
        })
        .collect()
}

fn select_best_window(windows: &[DesktopWindowInfo]) -> Option<DesktopWindowInfo> {
    windows
        .iter()
        .filter(|w| w.visible && w.bounds.is_valid() && !is_ignored_helper_class(&w.class_name))
        .max_by_key(|w| w.bounds.area())
        .or_else(|| {
            windows
                .iter()
                .filter(|w| !is_ignored_helper_class(&w.class_name))
                .max_by_key(|w| w.bounds.area())
        })
        .cloned()
}

/// RAII wrapper for an owned Win32 `HDESK` returned by `CreateDesktopW` or `OpenDesktopW`.
///
/// Never construct this from a borrowed handle returned by `GetThreadDesktop`.
#[derive(Debug)]
pub struct WinDesktopHandle(HDESK);

impl WinDesktopHandle {
    /// Creates an owning wrapper from a valid Win32 desktop handle.
    ///
    /// # Safety
    /// The caller must guarantee `handle` was obtained from a desktop-creating/opening
    /// API (e.g., `CreateDesktopW` or `OpenDesktopW`) and is not owned elsewhere.
    /// Passing a borrowed handle from `GetThreadDesktop` would violate OS ownership.
    unsafe fn from_owned(handle: HDESK) -> Self {
        Self(handle)
    }

    /// Returns the raw Win32 `HDESK` handle.
    pub fn as_raw(&self) -> HDESK {
        self.0
    }
}

impl Drop for WinDesktopHandle {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            let _ = unsafe { CloseDesktop(self.0) };
        }
    }
}

// `HDESK` is an OS kernel object handle that can be transferred across threads
// and closed from another thread via `CloseDesktop`.
unsafe impl Send for WinDesktopHandle {}
unsafe impl Sync for WinDesktopHandle {}

/// RAII guard that restores the calling thread's previous desktop on `Drop`.
///
/// Stores a **borrowed** `HDESK` obtained from `GetThreadDesktop`, so `Drop`
/// only calls `SetThreadDesktop` and never calls `CloseDesktop` on it.
#[derive(Debug)]
pub struct ThreadDesktopGuard {
    previous: HDESK,
    restored: bool,
}

impl ThreadDesktopGuard {
    /// Explicitly restores the previous thread desktop and reports any Win32 failure.
    pub fn restore(mut self) -> Result<(), PlatformError> {
        self.restore_inner()
    }

    fn restore_inner(&mut self) -> Result<(), PlatformError> {
        if self.restored {
            return Ok(());
        }
        self.restored = true;
        if self.previous.is_invalid() {
            return Ok(());
        }
        unsafe { SetThreadDesktop(self.previous) }
            .map_err(|_| PlatformError::BackendUnavailable("set_thread_desktop_restore_failed"))
    }
}

impl Drop for ThreadDesktopGuard {
    fn drop(&mut self) {
        let _ = self.restore_inner();
    }
}

/// Owned child process spawned onto an isolated Tier 1 `HDESK` desktop.
///
/// Terminates the process and closes its Job Object / process handles on `Drop`.
#[derive(Debug)]
pub struct SpawnedDesktopProcess {
    process: HANDLE,
    pid: u32,
    desktop_name: String,
    executable: String,
    job: Option<HANDLE>,
}

// Process and Job Object kernel handles may be transferred across threads and
// terminated/closed from another thread.
unsafe impl Send for SpawnedDesktopProcess {}

impl SpawnedDesktopProcess {
    /// Returns the OS process identifier.
    pub fn pid(&self) -> u32 {
        self.pid
    }

    /// Returns the isolated Win32 desktop name the process was spawned on.
    pub fn desktop_name(&self) -> &str {
        &self.desktop_name
    }

    /// Returns the executable path/name passed to `spawn_process`.
    pub fn executable(&self) -> &str {
        &self.executable
    }

    /// Returns `true` while the owned process handle is valid and has exit code `STILL_ACTIVE`.
    pub fn is_running(&self) -> bool {
        if self.process.is_invalid() {
            return false;
        }
        let mut exit_code: u32 = 0;
        if unsafe { GetExitCodeProcess(self.process, &mut exit_code) }.is_err() {
            return false;
        }
        exit_code == STILL_ACTIVE.0 as u32
    }

    /// Idempotently terminates the process (if still running), waits up to 3s for exit,
    /// and closes both process and optional Job Object handles.
    pub fn terminate(&mut self) -> Result<(), PlatformError> {
        let mut result = Ok(());

        if !self.process.is_invalid() {
            if self.is_running() {
                if unsafe { TerminateProcess(self.process, 1) }.is_err() && self.is_running() {
                    result = Err(PlatformError::BackendUnavailable("terminate_process_failed"));
                }
                let _ = unsafe { WaitForSingleObject(self.process, 3_000) };
            }
            let _ = unsafe { CloseHandle(self.process) };
            self.process = HANDLE::default();
        }

        if let Some(job) = self.job.take() {
            if !job.is_invalid() {
                let _ = unsafe { CloseHandle(job) };
            }
        }

        result
    }
}

impl Drop for SpawnedDesktopProcess {
    fn drop(&mut self) {
        let _ = self.terminate();
    }
}

/// Real Win32 virtual desktop backed by an owned `HDESK` and a Reason+Expiry lease.
///
/// Never calls `SwitchDesktop`, preserving the interactive user's active desktop and focus.
#[derive(Debug)]
pub struct WinVirtualDesktop {
    name: String,
    handle: WinDesktopHandle,
    lease: DesktopLeasePolicy,
}

impl WinVirtualDesktop {
    fn ensure_lease_active(&self) -> Result<(), PlatformError> {
        if self.lease.is_expired(now_ms()) {
            return Err(PlatformError::PermissionDenied("desktop_lease_expired"));
        }
        Ok(())
    }

    /// Creates a new isolated Win32 desktop via `CreateDesktopW` without switching to it.
    ///
    /// Fails closed if `lease` is already expired at the current wall-clock timestamp.
    pub fn create_isolated(name: &str, lease: DesktopLeasePolicy) -> Result<Self, PlatformError> {
        if lease.is_expired(now_ms()) {
            return Err(PlatformError::PermissionDenied("desktop_lease_expired"));
        }
        let wide = to_wide_null(name)?;
        let raw = unsafe {
            CreateDesktopW(
                PCWSTR::from_raw(wide.as_ptr()),
                PCWSTR::null(),
                None,
                DESKTOP_CONTROL_FLAGS(0),
                DESKTOP_ISOLATED_ACCESS,
                None,
            )
        }
        .map_err(|_| PlatformError::BackendUnavailable("create_desktop_failed"))?;

        Ok(Self {
            name: name.to_string(),
            handle: unsafe { WinDesktopHandle::from_owned(raw) },
            lease,
        })
    }

    /// Opens an existing Win32 desktop via `OpenDesktopW` without switching to it.
    ///
    /// Fails closed if `lease` is already expired at the current wall-clock timestamp.
    pub fn open_existing(name: &str, lease: DesktopLeasePolicy) -> Result<Self, PlatformError> {
        if lease.is_expired(now_ms()) {
            return Err(PlatformError::PermissionDenied("desktop_lease_expired"));
        }
        let wide = to_wide_null(name)?;
        let raw = unsafe {
            OpenDesktopW(
                PCWSTR::from_raw(wide.as_ptr()),
                DESKTOP_CONTROL_FLAGS(0),
                false,
                DESKTOP_ISOLATED_ACCESS,
            )
        }
        .map_err(|_| PlatformError::BackendUnavailable("open_desktop_failed"))?;

        Ok(Self {
            name: name.to_string(),
            handle: unsafe { WinDesktopHandle::from_owned(raw) },
            lease,
        })
    }

    /// Attaches the calling thread to this isolated desktop and returns an RAII guard
    /// that restores the previous thread desktop on drop.
    ///
    /// Fails closed if the lease has expired.
    pub fn attach_current_thread(&self) -> Result<ThreadDesktopGuard, PlatformError> {
        self.ensure_lease_active()?;
        let previous = unsafe { GetThreadDesktop(GetCurrentThreadId()) }
            .map_err(|_| PlatformError::BackendUnavailable("get_thread_desktop_failed"))?;
        unsafe { SetThreadDesktop(self.handle.as_raw()) }
            .map_err(|_| PlatformError::BackendUnavailable("set_thread_desktop_failed"))?;

        Ok(ThreadDesktopGuard {
            previous,
            restored: false,
        })
    }

    /// Spawns a process onto `WinSta0\<self.name>` without switching the active desktop.
    ///
    /// Assigns the spawned process to a Job Object configured with
    /// `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` when permitted by the host environment.
    pub fn spawn_process(
        &self,
        spec: &SpawnAppSpec,
    ) -> Result<SpawnedDesktopProcess, PlatformError> {
        self.ensure_lease_active()?;

        if spec.executable.trim().is_empty() || spec.executable.contains('\0') {
            return Err(PlatformError::PermissionDenied("invalid_executable"));
        }

        let mut cmd_parts = Vec::with_capacity(1 + spec.args.len());
        cmd_parts.push(quote_win32_arg(&spec.executable));
        for arg in &spec.args {
            if arg.contains('\0') {
                return Err(PlatformError::PermissionDenied("invalid_executable"));
            }
            cmd_parts.push(quote_win32_arg(arg));
        }
        let cmd_line = cmd_parts.join(" ");
        let mut cmd_wide = to_wide_null_raw(&cmd_line, "invalid_executable")?;

        let desktop_str = format!("WinSta0\\{}", self.name);
        let mut desktop_wide = to_wide_null_raw(&desktop_str, "invalid_desktop_name")?;

        let working_dir_wide = match spec.working_dir.as_deref() {
            Some(dir) if !dir.trim().is_empty() => {
                Some(to_wide_null_raw(dir, "invalid_working_dir")?)
            }
            _ => None,
        };
        let working_dir_ptr = working_dir_wide
            .as_ref()
            .map_or(PCWSTR::null(), |buf| PCWSTR::from_raw(buf.as_ptr()));

        let mut startup = STARTUPINFOW {
            cb: std::mem::size_of::<STARTUPINFOW>() as u32,
            lpDesktop: PWSTR::from_raw(desktop_wide.as_mut_ptr()),
            ..Default::default()
        };
        let mut proc_info = PROCESS_INFORMATION::default();

        unsafe {
            CreateProcessW(
                PCWSTR::null(),
                PWSTR::from_raw(cmd_wide.as_mut_ptr()),
                None,
                None,
                false,
                CREATE_NEW_PROCESS_GROUP,
                None,
                working_dir_ptr,
                &mut startup,
                &mut proc_info,
            )
        }
        .map_err(|_| PlatformError::BackendUnavailable("create_process_failed"))?;

        if !proc_info.hThread.is_invalid() {
            let _ = unsafe { CloseHandle(proc_info.hThread) };
        }

        let job = create_kill_on_close_job(proc_info.hProcess);

        Ok(SpawnedDesktopProcess {
            process: proc_info.hProcess,
            pid: proc_info.dwProcessId,
            desktop_name: self.name.clone(),
            executable: spec.executable.clone(),
            job,
        })
    }

    /// Executes `f` on a fresh scoped OS thread attached to this isolated desktop.
    ///
    /// Using a clean worker thread avoids `ERROR_BUSY` from `SetThreadDesktop` on threads
    /// that already own windows or hooks.
    pub fn run_on_desktop<F, T>(&self, f: F) -> Result<T, PlatformError>
    where
        F: FnOnce() -> Result<T, PlatformError> + Send,
        T: Send,
    {
        self.ensure_lease_active()?;
        std::thread::scope(|scope| {
            let handle = scope.spawn(|| {
                let _guard = self.attach_current_thread()?;
                f()
            });
            match handle.join() {
                Ok(res) => res,
                Err(_) => Err(PlatformError::BackendUnavailable(
                    "desktop_worker_thread_panicked",
                )),
            }
        })
    }

    /// Enumerates all top-level windows belonging to this isolated `HDESK`.
    pub fn enum_windows(&self) -> Result<Vec<DesktopWindowInfo>, PlatformError> {
        self.ensure_lease_active()?;
        self.run_on_desktop(|| {
            let mut windows: Vec<DesktopWindowInfo> = Vec::new();
            let lparam = LPARAM((&mut windows as *mut Vec<DesktopWindowInfo>) as isize);
            unsafe {
                SetLastError(ERROR_SUCCESS);
            }
            if let Err(err) = unsafe {
                EnumDesktopWindows(
                    self.handle.as_raw(),
                    Some(enum_desktop_windows_proc),
                    lparam,
                )
            } {
                // Win32 EnumDesktopWindows returns FALSE with ERROR_SUCCESS when an
                // isolated desktop currently has zero top-level windows.
                let last_err = unsafe { GetLastError() };
                if err.code().0 != 0 || last_err != ERROR_SUCCESS {
                    return Err(PlatformError::BackendUnavailable(
                        "enum_desktop_windows_failed",
                    ));
                }
            }
            Ok(windows)
        })
    }

    /// Finds the best matching window on this isolated `HDESK` by optional case-insensitive
    /// title substring and/or exact PID, preferring visible valid-bounds non-IME windows.
    pub fn find_window_by_title_or_pid(
        &self,
        title_substr: Option<&str>,
        pid: Option<u32>,
    ) -> Result<Option<DesktopWindowInfo>, PlatformError> {
        self.ensure_lease_active()?;
        let windows = self.enum_windows()?;
        let filtered = filter_windows(windows, title_substr, pid);
        Ok(select_best_window(&filtered))
    }

    /// Polls this isolated desktop every 50ms until a suitable visible window appears.
    ///
    /// Prefers windows belonging to `preferred_pid`, ignoring IME/system helper classes.
    /// After 300ms (or on the final poll when `timeout_ms < 300`), falls back to the largest
    /// visible valid-bounds non-IME window on this private desktop.
    pub fn wait_for_desktop_window(
        &self,
        preferred_pid: u32,
        timeout_ms: u64,
    ) -> Result<DesktopWindowInfo, PlatformError> {
        self.ensure_lease_active()?;
        let start = Instant::now();
        let deadline = Duration::from_millis(timeout_ms);
        let fallback_after = Duration::from_millis(300);

        loop {
            let windows = self.enum_windows()?;
            if let Some(best_pid) = windows
                .iter()
                .filter(|w| {
                    w.visible
                        && w.bounds.is_valid()
                        && w.pid == preferred_pid
                        && !is_ignored_helper_class(&w.class_name)
                })
                .max_by_key(|w| w.bounds.area())
            {
                return Ok(best_pid.clone());
            }

            let elapsed = start.elapsed();
            let is_final = elapsed >= deadline;
            if elapsed >= fallback_after || (timeout_ms < 300 && is_final) {
                if let Some(best_any) = windows
                    .iter()
                    .filter(|w| {
                        w.visible && w.bounds.is_valid() && !is_ignored_helper_class(&w.class_name)
                    })
                    .max_by_key(|w| w.bounds.area())
                {
                    return Ok(best_any.clone());
                }
            }

            if is_final {
                return Err(PlatformError::BackendUnavailable("desktop_window_timeout"));
            }

            let remaining = deadline.saturating_sub(elapsed);
            std::thread::sleep(remaining.min(Duration::from_millis(50)));
        }
    }

    /// Captures a window on this isolated desktop via `PrintWindow` / GDI (no DXGI).
    pub fn capture_window(&self, hwnd: u64) -> Result<DesktopCaptureSummary, PlatformError> {
        self.ensure_lease_active()?;
        self.run_on_desktop(move || {
            let (width, height, pixels, hash) =
                crate::platform::dxgi_win::capture_hwnd_print_window_bgra(hwnd as usize as isize)?;
            let non_zero_pixels = pixels
                .chunks_exact(4)
                .filter(|p| p[0] != 0 || p[1] != 0 || p[2] != 0 || p[3] != 0)
                .count();
            Ok(DesktopCaptureSummary {
                hwnd,
                width,
                height,
                pixel_hash: format!("{hash:#018x}"),
                byte_len: pixels.len(),
                backend: "hdesk_printwindow_gdi".to_string(),
                non_zero_pixels,
            })
        })
    }

    /// Probes the UI Automation tree for `hwnd` on this isolated desktop.
    ///
    /// Falls back to Win32 root metadata and `EnumChildWindows` when COM UIA fails or
    /// returns an empty list on the isolated desktop.
    pub fn probe_uia(
        &self,
        hwnd: u64,
        max_elements: usize,
    ) -> Result<Vec<UiaElementSummary>, PlatformError> {
        self.ensure_lease_active()?;
        if max_elements == 0 {
            return Ok(Vec::new());
        }
        self.run_on_desktop(move || {
            let root = is_valid_hwnd(hwnd)
                .ok_or_else(|| PlatformError::UnknownSurface(format!("{hwnd:#x}")))?;

            if let Ok(uia) = WinUiaBackend::new() {
                if let Ok(items) = uia.summarize_window_tree(hwnd as usize as isize, max_elements) {
                    if !items.is_empty() {
                        return Ok(items);
                    }
                }
            }

            let mut out = Vec::with_capacity(max_elements.min(64));
            out.push(UiaElementSummary {
                name: read_window_text(root),
                automation_id: read_ctrl_id_string(root),
                control_type: read_window_class(root),
                hwnd,
            });

            if out.len() < max_elements {
                let mut ctx = EnumChildCtx {
                    out: &mut out,
                    max_elements,
                };
                let lparam = LPARAM((&mut ctx as *mut EnumChildCtx) as isize);
                let _ = unsafe { EnumChildWindows(root, Some(enum_child_windows_proc), lparam) };
            }

            Ok(out)
        })
    }

    /// Posts an asynchronous window message to `hwnd` from a thread attached to this desktop.
    pub fn post_window_message(
        &self,
        hwnd: u64,
        msg: u32,
        wparam: usize,
        lparam: isize,
    ) -> Result<(), PlatformError> {
        self.ensure_lease_active()?;
        self.run_on_desktop(move || {
            let target = is_valid_hwnd(hwnd)
                .ok_or_else(|| PlatformError::UnknownSurface(format!("{hwnd:#x}")))?;
            unsafe { PostMessageW(target, msg, WPARAM(wparam), LPARAM(lparam)) }
                .map_err(|_| PlatformError::BackendUnavailable("post_message_failed"))
        })
    }

    /// Returns the desktop's Reason+Expiry lease policy.
    pub fn lease(&self) -> &DesktopLeasePolicy {
        &self.lease
    }

    /// Returns the Win32 desktop name.
    pub fn name(&self) -> &str {
        &self.name
    }

    /// Returns `true` when the desktop's lease is expired at `now_ms`.
    pub fn is_lease_expired(&self, now_ms: u64) -> bool {
        self.lease.is_expired(now_ms)
    }

    /// Returns the underlying owned Win32 desktop handle.
    pub fn handle(&self) -> &WinDesktopHandle {
        &self.handle
    }
}

fn create_kill_on_close_job(process: HANDLE) -> Option<HANDLE> {
    let job = unsafe { CreateJobObjectW(None, PCWSTR::null()) }.ok()?;
    if job.is_invalid() {
        return None;
    }

    let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    let set_ok = unsafe {
        SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            &info as *const _ as *const c_void,
            std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        )
    }
    .is_ok();

    if !set_ok {
        let _ = unsafe { CloseHandle(job) };
        return None;
    }

    if unsafe { AssignProcessToJobObject(job, process) }.is_err() {
        let _ = unsafe { CloseHandle(job) };
        return None;
    }

    Some(job)
}

unsafe extern "system" fn enum_desktop_windows_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
    let out = &mut *(lparam.0 as *mut Vec<DesktopWindowInfo>);
    let mut pid = 0u32;
    unsafe {
        GetWindowThreadProcessId(hwnd, Some(&mut pid));
    }
    let visible = unsafe { IsWindowVisible(hwnd).as_bool() };
    out.push(DesktopWindowInfo {
        hwnd: hwnd.0 as usize as u64,
        pid,
        title: read_window_text(hwnd),
        class_name: read_window_class(hwnd),
        visible,
        bounds: read_window_bounds(hwnd),
    });
    BOOL(1)
}

struct EnumChildCtx<'a> {
    out: &'a mut Vec<UiaElementSummary>,
    max_elements: usize,
}

unsafe extern "system" fn enum_child_windows_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
    let ctx = &mut *(lparam.0 as *mut EnumChildCtx<'_>);
    if ctx.out.len() >= ctx.max_elements {
        return BOOL(0);
    }
    ctx.out.push(UiaElementSummary {
        name: read_window_text(hwnd),
        automation_id: read_ctrl_id_string(hwnd),
        control_type: read_window_class(hwnd),
        hwnd: hwnd.0 as usize as u64,
    });
    if ctx.out.len() >= ctx.max_elements {
        BOOL(0)
    } else {
        BOOL(1)
    }
}

fn format_guid(guid: &GUID) -> String {
    format!(
        "{{{:08x}-{:04x}-{:04x}-{:02x}{:02x}-{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}}}",
        guid.data1,
        guid.data2,
        guid.data3,
        guid.data4[0],
        guid.data4[1],
        guid.data4[2],
        guid.data4[3],
        guid.data4[4],
        guid.data4[5],
        guid.data4[6],
        guid.data4[7],
    )
}

fn parse_guid(input: &str) -> Result<GUID, PlatformError> {
    let trimmed = input.trim();
    let core = if let Some(inner) = trimmed.strip_prefix('{').and_then(|s| s.strip_suffix('}')) {
        inner
    } else {
        trimmed
    };
    if !core.is_ascii() {
        return Err(PlatformError::PermissionDenied("invalid_desktop_guid"));
    }
    let parts: Vec<&str> = core.split('-').collect();
    if parts.len() != 5
        || parts[0].len() != 8
        || parts[1].len() != 4
        || parts[2].len() != 4
        || parts[3].len() != 4
        || parts[4].len() != 12
    {
        return Err(PlatformError::PermissionDenied("invalid_desktop_guid"));
    }

    let data1 = u32::from_str_radix(parts[0], 16)
        .map_err(|_| PlatformError::PermissionDenied("invalid_desktop_guid"))?;
    let data2 = u16::from_str_radix(parts[1], 16)
        .map_err(|_| PlatformError::PermissionDenied("invalid_desktop_guid"))?;
    let data3 = u16::from_str_radix(parts[2], 16)
        .map_err(|_| PlatformError::PermissionDenied("invalid_desktop_guid"))?;
    let tail_hex = format!("{}{}", parts[3], parts[4]);
    let mut data4 = [0u8; 8];
    for (idx, slot) in data4.iter_mut().enumerate() {
        let start = idx * 2;
        *slot = u8::from_str_radix(&tail_hex[start..start + 2], 16)
            .map_err(|_| PlatformError::PermissionDenied("invalid_desktop_guid"))?;
    }

    Ok(GUID {
        data1,
        data2,
        data3,
        data4,
    })
}

/// Enumerates top-level windows on the active interactive desktop, optionally filtered
/// by a case-insensitive title substring and/or exact PID.
pub fn enum_active_desktop_windows(
    title_substr: Option<&str>,
    pid: Option<u32>,
) -> Result<Vec<DesktopWindowInfo>, PlatformError> {
    let mut windows: Vec<DesktopWindowInfo> = Vec::new();
    let lparam = LPARAM((&mut windows as *mut Vec<DesktopWindowInfo>) as isize);
    unsafe {
        SetLastError(ERROR_SUCCESS);
    }
    if let Err(err) = unsafe { EnumWindows(Some(enum_desktop_windows_proc), lparam) } {
        let last_err = unsafe { GetLastError() };
        if err.code().0 != 0 || last_err != ERROR_SUCCESS {
            return Err(PlatformError::BackendUnavailable(
                "enum_active_windows_failed",
            ));
        }
    }
    Ok(filter_windows(windows, title_substr, pid))
}

/// Finds the best matching top-level window on the active interactive desktop by optional
/// case-insensitive title substring and/or exact PID, preferring visible valid-bounds
/// non-IME windows with the largest area.
pub fn find_active_desktop_window(
    title_substr: Option<&str>,
    pid: Option<u32>,
) -> Result<Option<DesktopWindowInfo>, PlatformError> {
    let windows = enum_active_desktop_windows(title_substr, pid)?;
    Ok(select_best_window(&windows))
}

/// Returns a standardized `WatchableDesktopInfo` payload describing why Tier 2 is unavailable.
pub fn unavailable_watchable_info(note: impl Into<String>) -> WatchableDesktopInfo {
    WatchableDesktopInfo {
        supported: false,
        available_via: WATCH_AVAILABLE_VIA.to_string(),
        window_desktop_guid: None,
        on_current_desktop: false,
        watch_shortcut_forward: WATCH_SHORTCUT_FORWARD.to_string(),
        watch_shortcut_back: WATCH_SHORTCUT_BACK.to_string(),
        note: Some(note.into()),
    }
}

/// Tier 2 manager wrapping Windows' public `IVirtualDesktopManager` COM interface.
///
/// Field declaration order ensures `manager` is released before `_com` calls
/// `CoUninitialize` on drop.
pub struct WatchableVirtualDesktopManager {
    manager: IVirtualDesktopManager,
    _com: ComGuard,
}

impl WatchableVirtualDesktopManager {
    /// Initializes COM and instantiates `VirtualDesktopManager`.
    pub fn new() -> Result<Self, PlatformError> {
        let com = ComGuard::init()?;
        let manager: IVirtualDesktopManager =
            unsafe { CoCreateInstance(&VirtualDesktopManager, None, CLSCTX_INPROC_SERVER) }
                .map_err(|_| {
                    PlatformError::BackendUnavailable("virtual_desktop_manager_unavailable")
                })?;
        Ok(Self { manager, _com: com })
    }

    /// Returns whether `hwnd` resides on the user's currently active OS virtual desktop.
    pub fn is_window_on_current_desktop(&self, hwnd: u64) -> Result<bool, PlatformError> {
        let handle = is_valid_hwnd(hwnd)
            .ok_or_else(|| PlatformError::UnknownSurface(format!("{hwnd:#x}")))?;
        let on_current = unsafe { self.manager.IsWindowOnCurrentVirtualDesktop(handle) }
            .map_err(|_| PlatformError::BackendUnavailable("virtual_desktop_query_failed"))?;
        Ok(on_current.as_bool())
    }

    /// Returns the OS virtual desktop GUID hosting `hwnd` in lowercase braced format.
    pub fn get_window_desktop_id(&self, hwnd: u64) -> Result<String, PlatformError> {
        let handle = is_valid_hwnd(hwnd)
            .ok_or_else(|| PlatformError::UnknownSurface(format!("{hwnd:#x}")))?;
        let guid = unsafe { self.manager.GetWindowDesktopId(handle) }
            .map_err(|_| PlatformError::BackendUnavailable("virtual_desktop_query_failed"))?;
        Ok(format_guid(&guid))
    }

    /// Moves `hwnd` to the OS virtual desktop identified by `guid_str` (braced or unbraced).
    ///
    /// Validates `guid_str` before touching the window handle.
    pub fn move_window_to_desktop(&self, hwnd: u64, guid_str: &str) -> Result<(), PlatformError> {
        let guid = parse_guid(guid_str)?;
        let handle = is_valid_hwnd(hwnd)
            .ok_or_else(|| PlatformError::UnknownSurface(format!("{hwnd:#x}")))?;
        unsafe { self.manager.MoveWindowToDesktop(handle, &guid) }
            .map_err(|_| PlatformError::BackendUnavailable("virtual_desktop_move_failed"))
    }

    /// Fail-safe inspection of `hwnd` against `IVirtualDesktopManager` (never panics).
    pub fn inspect_window(&self, hwnd: u64) -> WatchableDesktopInfo {
        let mut notes = Vec::new();
        let window_desktop_guid = match self.get_window_desktop_id(hwnd) {
            Ok(guid) => Some(guid),
            Err(err) => {
                notes.push(format!("desktop_id: {err}"));
                None
            }
        };
        let on_current_desktop = match self.is_window_on_current_desktop(hwnd) {
            Ok(flag) => flag,
            Err(err) => {
                notes.push(format!("on_current: {err}"));
                false
            }
        };
        let note = if notes.is_empty() {
            None
        } else {
            Some(notes.join("; "))
        };
        WatchableDesktopInfo {
            supported: true,
            available_via: WATCH_AVAILABLE_VIA.to_string(),
            window_desktop_guid,
            on_current_desktop,
            watch_shortcut_forward: WATCH_SHORTCUT_FORWARD.to_string(),
            watch_shortcut_back: WATCH_SHORTCUT_BACK.to_string(),
            note,
        }
    }
}

/// Tier 3 foreground co-pilot guard combining arming state, kill-switch/preemption
/// checks, window validity, and active foreground focus verification.
#[derive(Clone, Debug)]
pub struct ForegroundCopilotController {
    hwnd: u64,
    armed: bool,
    interrupt_source: WinHumanInterruptSource,
}

impl ForegroundCopilotController {
    /// Creates a new foreground co-pilot controller targeting `hwnd`.
    pub fn new(hwnd: u64, armed: bool, interrupt_source: WinHumanInterruptSource) -> Self {
        Self {
            hwnd,
            armed,
            interrupt_source,
        }
    }

    /// Arms the controller for foreground co-pilot checks.
    pub fn arm(&mut self) {
        self.armed = true;
    }

    /// Disarms the controller.
    pub fn disarm(&mut self) {
        self.armed = false;
    }

    /// Returns `true` when the controller is currently armed.
    pub fn is_armed(&self) -> bool {
        self.armed
    }

    /// Returns the target `HWND` as a `u64`.
    pub fn hwnd(&self) -> u64 {
        self.hwnd
    }

    /// Returns a shared reference to the underlying human-interrupt source.
    pub fn interrupt_source(&self) -> &WinHumanInterruptSource {
        &self.interrupt_source
    }

    /// Returns a mutable reference to the underlying human-interrupt source.
    pub fn interrupt_source_mut(&mut self) -> &mut WinHumanInterruptSource {
        &mut self.interrupt_source
    }

    /// Signals human preemption on the underlying interrupt source.
    pub fn trigger_human_preemption(&self) {
        self.interrupt_source.trigger_human_preemption();
    }

    /// Activates the emergency kill switch on the underlying interrupt source.
    pub fn trigger_kill_switch(&self) {
        self.interrupt_source.trigger_kill_switch();
    }

    /// Records the latest agent-driven input tick to distinguish human takeover.
    pub fn record_agent_input_tick(&mut self) {
        self.interrupt_source.record_agent_input_tick();
    }

    /// Verifies kill-switch, human preemption, armed state, HWND validity, and foreground focus.
    pub fn check_ready(&mut self) -> Result<(), PlatformError> {
        if self.interrupt_source.is_kill_switch_active() {
            self.disarm();
            return Err(PlatformError::KillSwitchActive);
        }
        if let Some(sample) = self.interrupt_source.poll_interrupt() {
            if self.interrupt_source.should_revoke_generation(&sample) {
                self.disarm();
                return Err(PlatformError::HumanPreempted);
            }
        }
        if !self.armed {
            return Err(PlatformError::PermissionDenied(
                "foreground_copilot_disarmed",
            ));
        }
        if is_valid_hwnd(self.hwnd).is_none() {
            return Err(PlatformError::UnknownSurface(format!("{:#x}", self.hwnd)));
        }
        let fg = unsafe { GetForegroundWindow() }.0 as usize as u64;
        if fg != self.hwnd {
            return Err(PlatformError::StaleFocus);
        }
        Ok(())
    }
}

/// Probes live Windows support for all three desktop isolation tiers and COM UIA.
///
/// Never calls `SwitchDesktop` or alters the user's foreground window.
pub fn probe_desktop_matrix_capabilities() -> DesktopMatrixCapabilities {
    let mut notes = Vec::new();

    let tier1_isolated_hdesk = match (
        format_isolated_desktop_name(&format!("probe_{}", std::process::id())),
        DesktopLeasePolicy::new("capability_probe", now_ms(), 5_000),
    ) {
        (Ok(name), Ok(lease)) => match WinVirtualDesktop::create_isolated(&name, lease) {
            Ok(desktop) => {
                drop(desktop);
                true
            }
            Err(err) => {
                notes.push(format!("tier1_probe_failed: {err}"));
                false
            }
        },
        (Err(err), _) => {
            notes.push(format!("tier1_name_failed: {err}"));
            false
        }
        (_, Err(err)) => {
            notes.push(format!("tier1_lease_failed: {err}"));
            false
        }
    };

    let tier2_watchable_os_desktop = match WatchableVirtualDesktopManager::new() {
        Ok(mgr) => {
            drop(mgr);
            true
        }
        Err(err) => {
            notes.push(format!("tier2_probe_failed: {err}"));
            false
        }
    };

    let tier3_foreground_copilot = true;

    let uia_available = is_com_uia_available();
    if !uia_available {
        notes.push("uia_com_unavailable".to_string());
    }

    DesktopMatrixCapabilities {
        os: std::env::consts::OS.to_string(),
        windows_live: true,
        tier1_isolated_hdesk,
        tier2_watchable_os_desktop,
        tier3_foreground_copilot,
        uia_available,
        notes,
    }
}
