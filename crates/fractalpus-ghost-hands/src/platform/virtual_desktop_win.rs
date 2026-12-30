#![cfg(all(windows, feature = "windows_live"))]

use std::collections::HashMap;
use std::ffi::{c_void, OsStr};
use std::os::windows::ffi::OsStrExt;
use std::sync::{mpsc, Condvar, Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use windows::core::{GUID, PCWSTR, PWSTR};
use windows::Win32::Foundation::{
    CloseHandle, GetLastError, SetLastError, BOOL, ERROR_SUCCESS, HANDLE, HWND, LPARAM, RECT,
    STILL_ACTIVE, WPARAM,
};
use windows::Win32::Storage::FileSystem::{
    CreateFileW, GetFileAttributesW, SearchPathW, FILE_ATTRIBUTE_REPARSE_POINT,
    FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT, FILE_SHARE_DELETE, FILE_SHARE_READ,
    FILE_SHARE_WRITE, INVALID_FILE_ATTRIBUTES, OPEN_EXISTING,
};
use windows::Win32::System::Com::{CoCreateInstance, CLSCTX_INPROC_SERVER};
use windows::Win32::System::IO::DeviceIoControl;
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
    AttachThreadInput, CreateProcessW, GetCurrentThreadId, GetExitCodeProcess, ResumeThread,
    TerminateProcess, WaitForSingleObject, CREATE_NEW_PROCESS_GROUP, CREATE_SUSPENDED,
    PROCESS_INFORMATION, STARTUPINFOW,
};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetKeyboardState, MapVirtualKeyW, SetKeyboardState, MAPVK_VK_TO_VSC,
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

/// Reparse tag for Windows MSIX / App Execution Alias links (`IO_REPARSE_TAG_APPEXECLINK`).
pub const IO_REPARSE_TAG_APPEXECLINK: u32 = 0x8000_001B;

/// Raw IOCTL code for `FSCTL_GET_REPARSE_POINT`.
const FSCTL_GET_REPARSE_POINT: u32 = 0x0009_00A8;

/// Timeout in milliseconds for isolated-desktop UI Automation probes.
pub const UIA_PROBE_TIMEOUT_MS: u64 = crate::platform::uia_win::UIA_PROBE_TIMEOUT_MS;

/// Placeholder title substituted for external processes on the active interactive desktop.
pub const REDACTED_EXTERNAL_WINDOW_TITLE: &str = "<redacted_external_window>";

/// Outcome metadata returned by `WinVirtualDesktop::probe_uia_with_metadata`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UiaProbeOutcome {
    pub elements: Vec<UiaElementSummary>,
    pub uia_fallback_used: bool,
    pub uia_fallback_reason: Option<String>,
    pub uia_timeout_ms: u64,
}

/// Returns `true` if `path` references a WindowsApps MSIX directory (case-insensitive).
pub fn is_msix_windowsapps_path(path: &str) -> bool {
    let lower = path.to_ascii_lowercase();
    lower.contains("\\windowsapps\\")
        || lower.contains("/windowsapps/")
        || lower.ends_with("\\windowsapps")
        || lower.ends_with("/windowsapps")
}

/// Resolves an executable name or path via Win32 `GetFileAttributesW` / `SearchPathW`.
pub fn resolve_executable_path(executable: &str) -> Option<String> {
    if executable.is_empty() || executable.contains('\0') {
        return None;
    }
    if executable.contains('\\') || executable.contains('/') {
        let wide: Vec<u16> = OsStr::new(executable)
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();
        let attrs = unsafe { GetFileAttributesW(PCWSTR::from_raw(wide.as_ptr())) };
        return if attrs != INVALID_FILE_ATTRIBUTES {
            Some(executable.to_string())
        } else {
            None
        };
    }

    let name_wide: Vec<u16> = OsStr::new(executable)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    let has_ext = std::path::Path::new(executable).extension().is_some();
    let exts: &[Option<&str>] = if has_ext {
        &[None]
    } else {
        &[Some(".exe"), None]
    };

    for ext in exts {
        let ext_wide = ext.map(|e| {
            OsStr::new(e)
                .encode_wide()
                .chain(std::iter::once(0))
                .collect::<Vec<u16>>()
        });
        let ext_ptr = ext_wide
            .as_ref()
            .map_or(PCWSTR::null(), |b| PCWSTR::from_raw(b.as_ptr()));
        let mut buf = vec![0u16; 1024];
        let mut file_part: PWSTR = PWSTR::null();
        let written = unsafe {
            SearchPathW(
                PCWSTR::null(),
                PCWSTR::from_raw(name_wide.as_ptr()),
                ext_ptr,
                Some(&mut buf),
                Some(&mut file_part),
            )
        };
        if written > 0 {
            let len = (written as usize).min(buf.len());
            return Some(String::from_utf16_lossy(&buf[..len]));
        }
    }
    None
}

/// Returns `true` if `path` is an `IO_REPARSE_TAG_APPEXECLINK` reparse point.
pub fn is_appexeclink_reparse_point(path: &str) -> bool {
    if path.is_empty() || path.contains('\0') {
        return false;
    }
    let wide: Vec<u16> = OsStr::new(path)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    let attrs = unsafe { GetFileAttributesW(PCWSTR::from_raw(wide.as_ptr())) };
    if attrs == INVALID_FILE_ATTRIBUTES || (attrs & FILE_ATTRIBUTE_REPARSE_POINT.0) == 0 {
        return false;
    }
    let handle = match unsafe {
        CreateFileW(
            PCWSTR::from_raw(wide.as_ptr()),
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS,
            None,
        )
    } {
        Ok(h) if !h.is_invalid() => h,
        _ => return false,
    };

    let mut buf = vec![0u8; 16_384];
    let mut bytes_returned = 0u32;
    let ok = unsafe {
        DeviceIoControl(
            handle,
            FSCTL_GET_REPARSE_POINT,
            None,
            0,
            Some(buf.as_mut_ptr() as *mut c_void),
            buf.len() as u32,
            Some(&mut bytes_returned),
            None,
        )
    }
    .is_ok();
    let _ = unsafe { CloseHandle(handle) };

    if ok && bytes_returned >= 4 {
        let tag = u32::from_le_bytes([buf[0], buf[1], buf[2], buf[3]]);
        tag == IO_REPARSE_TAG_APPEXECLINK
    } else {
        false
    }
}

/// Replaces window titles with `REDACTED_EXTERNAL_WINDOW_TITLE` for any PID
/// other than the current process or an entry in `allowed_pids`.
pub fn redact_external_window_titles(
    windows: Vec<DesktopWindowInfo>,
    allowed_pids: &[u32],
) -> Vec<DesktopWindowInfo> {
    let self_pid = std::process::id();
    windows
        .into_iter()
        .map(|mut w| {
            if w.pid != self_pid && !allowed_pids.contains(&w.pid) {
                w.title = REDACTED_EXTERNAL_WINDOW_TITLE.to_string();
            }
            w
        })
        .collect()
}

struct AttachThreadInputGuard {
    cur_tid: u32,
    target_tid: u32,
    attached: bool,
}

impl AttachThreadInputGuard {
    fn attach(cur_tid: u32, target_tid: u32) -> Self {
        let attached = if cur_tid != 0 && target_tid != 0 && cur_tid != target_tid {
            unsafe { AttachThreadInput(cur_tid, target_tid, true) }.as_bool()
        } else {
            false
        };
        Self {
            cur_tid,
            target_tid,
            attached,
        }
    }
}

impl Drop for AttachThreadInputGuard {
    fn drop(&mut self) {
        if self.attached {
            let _ = unsafe { AttachThreadInput(self.cur_tid, self.target_tid, false) };
        }
    }
}

struct KeyboardStateRestoreGuard {
    prev: [u8; 256],
    active: bool,
}

impl KeyboardStateRestoreGuard {
    fn apply(modifiers: &[u16]) -> Self {
        let mut prev = [0u8; 256];
        let active = unsafe { GetKeyboardState(&mut prev) }.is_ok();
        if active {
            let mut next = prev;
            for &m in modifiers {
                if (m as usize) < next.len() {
                    next[m as usize] |= 0x80;
                }
            }
            let _ = unsafe { SetKeyboardState(&next) };
        }
        Self { prev, active }
    }
}

impl Drop for KeyboardStateRestoreGuard {
    fn drop(&mut self) {
        if self.active {
            let _ = unsafe { SetKeyboardState(&self.prev) };
        }
    }
}

/// Delivers a key chord (modifiers + primary virtual key) directly to `hwnd`
/// via `PostMessageW` with RAII `AttachThreadInput` and keyboard state guards.
pub fn deliver_key_chord_to_hwnd(
    hwnd: u64,
    modifiers: &[u16],
    vk: u16,
) -> Result<usize, PlatformError> {
    let target =
        is_valid_hwnd(hwnd).ok_or_else(|| PlatformError::UnknownSurface(format!("{hwnd:#x}")))?;
    if vk == 0 {
        return Err(PlatformError::PermissionDenied("invalid_virtual_key"));
    }

    const WM_KEYDOWN: u32 = 0x0100;
    const WM_KEYUP: u32 = 0x0101;
    const WM_SYSKEYDOWN: u32 = 0x0104;
    const WM_SYSKEYUP: u32 = 0x0105;

    let mut dedup_mods: Vec<u16> = Vec::with_capacity(modifiers.len());
    for &m in modifiers {
        if m != 0 && m != vk && !dedup_mods.contains(&m) {
            dedup_mods.push(m);
        }
    }

    let is_alt_vk = |k: u16| matches!(k, 0x12 | 0xA4 | 0xA5);
    let has_alt = dedup_mods.iter().copied().any(is_alt_vk) || is_alt_vk(vk);

    let cur_tid = unsafe { GetCurrentThreadId() };
    let target_tid = unsafe { GetWindowThreadProcessId(target, None) };
    let _attach = AttachThreadInputGuard::attach(cur_tid, target_tid);
    let _kbd = KeyboardStateRestoreGuard::apply(&dedup_mods);

    let key_lparam = |k: u16, is_up: bool, alt_bit: bool| -> isize {
        let scan = unsafe { MapVirtualKeyW(k as u32, MAPVK_VK_TO_VSC) } as usize;
        let base = 1usize | (scan << 16) | if alt_bit { 1usize << 29 } else { 0 };
        if is_up {
            (base | (1usize << 30) | (1usize << 31)) as isize
        } else {
            base as isize
        }
    };

    let mut posted = 0usize;
    for &m in &dedup_mods {
        let msg = if is_alt_vk(m) {
            WM_SYSKEYDOWN
        } else {
            WM_KEYDOWN
        };
        let lp = key_lparam(m, false, is_alt_vk(m));
        unsafe { PostMessageW(target, msg, WPARAM(m as usize), LPARAM(lp)) }
            .map_err(|_| PlatformError::BackendUnavailable("post_message_failed"))?;
        posted += 1;
    }

    let down_msg = if has_alt { WM_SYSKEYDOWN } else { WM_KEYDOWN };
    let up_msg = if has_alt { WM_SYSKEYUP } else { WM_KEYUP };
    unsafe {
        PostMessageW(
            target,
            down_msg,
            WPARAM(vk as usize),
            LPARAM(key_lparam(vk, false, has_alt)),
        )
    }
    .map_err(|_| PlatformError::BackendUnavailable("post_message_failed"))?;
    posted += 1;

    unsafe {
        PostMessageW(
            target,
            up_msg,
            WPARAM(vk as usize),
            LPARAM(key_lparam(vk, true, has_alt)),
        )
    }
    .map_err(|_| PlatformError::BackendUnavailable("post_message_failed"))?;
    posted += 1;

    for &m in dedup_mods.iter().rev() {
        let msg = if is_alt_vk(m) { WM_SYSKEYUP } else { WM_KEYUP };
        let lp = key_lparam(m, true, is_alt_vk(m));
        unsafe { PostMessageW(target, msg, WPARAM(m as usize), LPARAM(lp)) }
            .map_err(|_| PlatformError::BackendUnavailable("post_message_failed"))?;
        posted += 1;
    }

    Ok(posted)
}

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

type DesktopTask = Box<dyn FnOnce() + Send + 'static>;

struct DesktopWorker {
    sender: mpsc::Sender<DesktopTask>,
    join: Option<std::thread::JoinHandle<()>>,
}

fn desktop_worker_pool() -> &'static Mutex<HashMap<isize, DesktopWorker>> {
    static POOL: OnceLock<Mutex<HashMap<isize, DesktopWorker>>> = OnceLock::new();
    POOL.get_or_init(|| Mutex::new(HashMap::new()))
}

fn get_or_spawn_desktop_worker(hdesk: HDESK) -> Result<mpsc::Sender<DesktopTask>, PlatformError> {
    let key = hdesk.0 as isize;
    if let Some(existing) = desktop_worker_pool()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .get(&key)
    {
        return Ok(existing.sender.clone());
    }

    let (task_tx, task_rx) = mpsc::channel::<DesktopTask>();
    let (ready_tx, ready_rx) = mpsc::sync_channel::<Result<(), PlatformError>>(1);
    let hdesk_raw = key;

    let join = std::thread::Builder::new()
        .name(format!("ghost-hands-hdesk-{hdesk_raw:#x}"))
        .spawn(move || {
            let handle = HDESK(hdesk_raw as *mut c_void);
            if unsafe { SetThreadDesktop(handle) }.is_err() {
                let _ = ready_tx.send(Err(PlatformError::BackendUnavailable(
                    "set_thread_desktop_failed",
                )));
                return;
            }
            let _ = ready_tx.send(Ok(()));

            while let Ok(task) = task_rx.recv() {
                task();
            }
        })
        .map_err(|_| PlatformError::BackendUnavailable("desktop_worker_spawn_failed"))?;

    match ready_rx.recv() {
        Ok(Ok(())) => {}
        Ok(Err(err)) => {
            drop(task_tx);
            let _ = join.join();
            return Err(err);
        }
        Err(_) => {
            drop(task_tx);
            let _ = join.join();
            return Err(PlatformError::BackendUnavailable(
                "desktop_worker_thread_panicked",
            ));
        }
    }

    let sender = task_tx.clone();
    let mut pool = desktop_worker_pool()
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    if let Some(existing) = pool.get(&key) {
        let existing_sender = existing.sender.clone();
        drop(pool);
        drop(task_tx);
        drop(sender);
        let _ = join.join();
        return Ok(existing_sender);
    }
    pool.insert(
        key,
        DesktopWorker {
            sender: task_tx,
            join: Some(join),
        },
    );
    Ok(sender)
}

/// Releases and joins the persistent worker thread associated with `hdesk`.
///
/// Called before `CloseDesktop(hdesk)` so the worker thread detaches and exits cleanly.
pub fn release_desktop_worker(hdesk: HDESK) {
    if hdesk.is_invalid() {
        return;
    }
    let key = hdesk.0 as isize;
    let worker = desktop_worker_pool()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .remove(&key);
    if let Some(mut worker) = worker {
        drop(worker.sender);
        if let Some(join) = worker.join.take() {
            let _ = join.join();
        }
    }
}

impl Drop for WinDesktopHandle {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            release_desktop_worker(self.0);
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

        if is_msix_windowsapps_path(&spec.executable)
            || is_appexeclink_reparse_point(&spec.executable)
        {
            return Err(PlatformError::PermissionDenied(
                "msix_windowsapps_escape_blocked",
            ));
        }
        if let Some(resolved) = resolve_executable_path(&spec.executable) {
            if is_msix_windowsapps_path(&resolved) || is_appexeclink_reparse_point(&resolved) {
                return Err(PlatformError::PermissionDenied(
                    "msix_windowsapps_escape_blocked",
                ));
            }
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
                CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED,
                None,
                working_dir_ptr,
                &mut startup,
                &mut proc_info,
            )
        }
        .map_err(|_| PlatformError::BackendUnavailable("create_process_failed"))?;

        let job = create_kill_on_close_job(proc_info.hProcess);

        let resume_res = unsafe { ResumeThread(proc_info.hThread) };
        if resume_res == u32::MAX {
            let _ = unsafe { TerminateProcess(proc_info.hProcess, 1) };
            if !proc_info.hThread.is_invalid() {
                let _ = unsafe { CloseHandle(proc_info.hThread) };
            }
            if !proc_info.hProcess.is_invalid() {
                let _ = unsafe { CloseHandle(proc_info.hProcess) };
            }
            if let Some(job_handle) = job {
                if !job_handle.is_invalid() {
                    let _ = unsafe { CloseHandle(job_handle) };
                }
            }
            return Err(PlatformError::BackendUnavailable("resume_thread_failed"));
        }

        if !proc_info.hThread.is_invalid() {
            let _ = unsafe { CloseHandle(proc_info.hThread) };
        }

        Ok(SpawnedDesktopProcess {
            process: proc_info.hProcess,
            pid: proc_info.dwProcessId,
            desktop_name: self.name.clone(),
            executable: spec.executable.clone(),
            job,
        })
    }

    /// Executes `f` on the persistent OS worker thread attached to this isolated desktop.
    ///
    /// Using a persistent per-`HDESK` worker avoids both `ERROR_BUSY` from `SetThreadDesktop`
    /// on threads that already own windows/hooks and per-call thread spawn churn.
    pub fn run_on_desktop<F, T>(&self, f: F) -> Result<T, PlatformError>
    where
        F: FnOnce() -> Result<T, PlatformError> + Send,
        T: Send,
    {
        self.ensure_lease_active()?;
        let hdesk = self.handle.as_raw();
        let sender = get_or_spawn_desktop_worker(hdesk)?;

        let (res_tx, res_rx) = mpsc::sync_channel::<Result<T, PlatformError>>(1);
        let task: Box<dyn FnOnce() + Send + '_> = Box::new(move || {
            let _ = res_tx.send(f());
        });
        // SAFETY: `run_on_desktop` blocks synchronously on `res_rx.recv()` below,
        // so `task` completes and is dropped before this stack frame returns.
        let static_task: DesktopTask = unsafe { std::mem::transmute(task) };

        if sender.send(static_task).is_err() {
            release_desktop_worker(hdesk);
            return Err(PlatformError::BackendUnavailable(
                "desktop_worker_thread_panicked",
            ));
        }

        match res_rx.recv() {
            Ok(res) => res,
            Err(_) => {
                release_desktop_worker(hdesk);
                Err(PlatformError::BackendUnavailable(
                    "desktop_worker_thread_panicked",
                ))
            }
        }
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
        let wake_pair = (Mutex::new(false), Condvar::new());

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
            let wait_dur = remaining.min(Duration::from_millis(50));
            let (lock, cvar) = &wake_pair;
            let guard = lock.lock().unwrap_or_else(|e| e.into_inner());
            let _ = cvar.wait_timeout(guard, wait_dur);
        }
    }

    /// Captures a window on this isolated desktop via `PrintWindow` / GDI (no DXGI),
    /// returning both the summary metadata and the raw BGRA pixel buffer.
    pub fn capture_window_bgra(
        &self,
        hwnd: u64,
    ) -> Result<(DesktopCaptureSummary, Vec<u8>), PlatformError> {
        self.ensure_lease_active()?;
        self.run_on_desktop(move || {
            let (width, height, pixels, hash) =
                crate::platform::dxgi_win::capture_hwnd_print_window_bgra(hwnd as usize as isize)?;
            let non_black_rgb_pixels =
                crate::platform::dxgi_win::count_non_black_rgb_pixels(&pixels);
            if non_black_rgb_pixels == 0 {
                return Err(PlatformError::BackendUnavailable(
                    "opaque_black_capture_frame",
                ));
            }
            Ok((
                DesktopCaptureSummary {
                    hwnd,
                    width,
                    height,
                    pixel_hash: format!("{hash:#018x}"),
                    byte_len: pixels.len(),
                    backend: "hdesk_printwindow_gdi".to_string(),
                    non_zero_pixels: non_black_rgb_pixels,
                },
                pixels,
            ))
        })
    }

    /// Captures a window on this isolated desktop via `PrintWindow` / GDI (no DXGI).
    pub fn capture_window(&self, hwnd: u64) -> Result<DesktopCaptureSummary, PlatformError> {
        self.capture_window_bgra(hwnd).map(|(summary, _)| summary)
    }

    /// Probes the UI Automation tree for `hwnd` on this isolated desktop with a
    /// bounded timeout and truthful fallback metadata.
    pub fn probe_uia_with_metadata(
        &self,
        hwnd: u64,
        max_elements: usize,
        timeout_ms: u64,
    ) -> Result<UiaProbeOutcome, PlatformError> {
        self.ensure_lease_active()?;
        self.run_on_desktop(move || {
            is_valid_hwnd(hwnd)
                .map(|_| ())
                .ok_or_else(|| PlatformError::UnknownSurface(format!("{hwnd:#x}")))
        })?;

        let effective_timeout_ms = timeout_ms.max(1);
        if max_elements == 0 {
            return Ok(UiaProbeOutcome {
                elements: Vec::new(),
                uia_fallback_used: false,
                uia_fallback_reason: None,
                uia_timeout_ms: effective_timeout_ms,
            });
        }

        let desktop_name = self.name.clone();
        let (tx, rx) = mpsc::channel();
        std::thread::spawn(move || {
            let res = (|| -> Result<Vec<UiaElementSummary>, PlatformError> {
                let wide = to_wide_null(&desktop_name)?;
                let raw = unsafe {
                    OpenDesktopW(
                        PCWSTR::from_raw(wide.as_ptr()),
                        DESKTOP_CONTROL_FLAGS(0),
                        false,
                        DESKTOP_ISOLATED_ACCESS,
                    )
                }
                .map_err(|_| PlatformError::BackendUnavailable("open_desktop_failed"))?;
                let desk = unsafe { WinDesktopHandle::from_owned(raw) };
                let previous = unsafe { GetThreadDesktop(GetCurrentThreadId()) }
                    .map_err(|_| PlatformError::BackendUnavailable("get_thread_desktop_failed"))?;
                unsafe { SetThreadDesktop(desk.as_raw()) }
                    .map_err(|_| PlatformError::BackendUnavailable("set_thread_desktop_failed"))?;
                let _guard = ThreadDesktopGuard {
                    previous,
                    restored: false,
                };
                WinUiaBackend::new()?.summarize_window_tree(hwnd as usize as isize, max_elements)
            })();
            let _ = tx.send(res);
        });

        let fallback_reason = match rx.recv_timeout(Duration::from_millis(effective_timeout_ms)) {
            Ok(Ok(items)) if items.len() > 1 => {
                return Ok(UiaProbeOutcome {
                    elements: items,
                    uia_fallback_used: false,
                    uia_fallback_reason: None,
                    uia_timeout_ms: effective_timeout_ms,
                });
            }
            Ok(Ok(_)) => "uia_root_only_or_empty".to_string(),
            Ok(Err(e)) => format!("uia_com_error:{e}"),
            Err(mpsc::RecvTimeoutError::Timeout) => "uia_timeout".to_string(),
            Err(mpsc::RecvTimeoutError::Disconnected) => "uia_worker_disconnected".to_string(),
        };

        let out = self.run_on_desktop(move || {
            let root = is_valid_hwnd(hwnd)
                .ok_or_else(|| PlatformError::UnknownSurface(format!("{hwnd:#x}")))?;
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
        })?;

        Ok(UiaProbeOutcome {
            elements: out,
            uia_fallback_used: true,
            uia_fallback_reason: Some(fallback_reason),
            uia_timeout_ms: effective_timeout_ms,
        })
    }

    /// Probes the UI Automation tree for `hwnd` on this isolated desktop.
    ///
    /// Falls back to Win32 root metadata and `EnumChildWindows` when COM UIA fails,
    /// times out, or returns a root-only/empty list on the isolated desktop.
    pub fn probe_uia(
        &self,
        hwnd: u64,
        max_elements: usize,
    ) -> Result<Vec<UiaElementSummary>, PlatformError> {
        self.probe_uia_with_metadata(hwnd, max_elements, UIA_PROBE_TIMEOUT_MS)
            .map(|o| o.elements)
    }

    /// Delivers a key chord (modifiers + primary virtual key) to `hwnd` from a thread
    /// attached to this isolated desktop.
    pub fn deliver_key_chord(
        &self,
        hwnd: u64,
        modifiers: &[u16],
        vk: u16,
    ) -> Result<usize, PlatformError> {
        self.ensure_lease_active()?;
        let mods = modifiers.to_vec();
        self.run_on_desktop(move || deliver_key_chord_to_hwnd(hwnd, &mods, vk))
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

/// Enumerates top-level windows on the active interactive desktop, redacting titles for
/// external processes not in `allowed_pids` before applying optional filtering.
pub fn enum_active_desktop_windows_with_allowed_pids(
    title_substr: Option<&str>,
    pid: Option<u32>,
    allowed_pids: &[u32],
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
    let redacted = redact_external_window_titles(windows, allowed_pids);
    Ok(filter_windows(redacted, title_substr, pid))
}

/// Enumerates top-level windows on the active interactive desktop, optionally filtered
/// by a case-insensitive title substring and/or exact PID.
pub fn enum_active_desktop_windows(
    title_substr: Option<&str>,
    pid: Option<u32>,
) -> Result<Vec<DesktopWindowInfo>, PlatformError> {
    enum_active_desktop_windows_with_allowed_pids(title_substr, pid, &[])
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn msix_windowsapps_path_detection_is_case_insensitive() {
        assert!(is_msix_windowsapps_path(
            r"C:\Program Files\WindowsApps\Microsoft.WindowsNotepad\Notepad.exe"
        ));
        assert!(is_msix_windowsapps_path(
            "c:/program files/windowsapps/app.exe"
        ));
        assert!(is_msix_windowsapps_path(r"C:\Program Files\WindowsApps"));
        assert!(is_msix_windowsapps_path("C:/Program Files/windowsapps"));
        assert!(!is_msix_windowsapps_path(r"C:\Windows\System32\notepad.exe"));
        assert!(!is_msix_windowsapps_path(r"C:\Apps\WindowsAppsBackup\a.exe"));
    }

    #[test]
    fn redact_external_window_titles_preserves_self_and_allowed() {
        let self_pid = std::process::id();
        let allowed_pid = self_pid.wrapping_add(10);
        let external_pid = self_pid.wrapping_add(20);
        let sample = vec![
            DesktopWindowInfo {
                hwnd: 1,
                pid: self_pid,
                title: "self-title".to_string(),
                class_name: "Test".to_string(),
                visible: true,
                bounds: ScreenBounds::new(0, 0, 100, 100),
            },
            DesktopWindowInfo {
                hwnd: 2,
                pid: allowed_pid,
                title: "allowed-title".to_string(),
                class_name: "Test".to_string(),
                visible: true,
                bounds: ScreenBounds::new(0, 0, 100, 100),
            },
            DesktopWindowInfo {
                hwnd: 3,
                pid: external_pid,
                title: "secret-user-title".to_string(),
                class_name: "Test".to_string(),
                visible: true,
                bounds: ScreenBounds::new(0, 0, 100, 100),
            },
        ];

        let out = redact_external_window_titles(sample, &[allowed_pid]);
        assert_eq!(out[0].title, "self-title");
        assert_eq!(out[1].title, "allowed-title");
        assert_eq!(out[2].title, REDACTED_EXTERNAL_WINDOW_TITLE);
    }
}
