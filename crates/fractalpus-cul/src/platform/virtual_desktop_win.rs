#![cfg(all(windows, feature = "windows_live"))]

use std::ffi::OsStr;
use std::os::windows::ffi::OsStrExt;
use std::time::{SystemTime, UNIX_EPOCH};

use windows::core::PCWSTR;
use windows::Win32::System::StationsAndDesktops::{
    CloseDesktop, CreateDesktopW, GetThreadDesktop, OpenDesktopW, SetThreadDesktop,
    DESKTOP_CONTROL_FLAGS, DESKTOP_CREATEMENU, DESKTOP_CREATEWINDOW, DESKTOP_ENUMERATE,
    DESKTOP_HOOKCONTROL, DESKTOP_READOBJECTS, DESKTOP_WRITEOBJECTS, HDESK,
};
use windows::Win32::System::Threading::GetCurrentThreadId;

use crate::platform::PlatformError;
use crate::world_state::virtual_desktop::DesktopLeasePolicy;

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
        if self.lease.is_expired(now_ms()) {
            return Err(PlatformError::PermissionDenied("desktop_lease_expired"));
        }
        let previous = unsafe { GetThreadDesktop(GetCurrentThreadId()) }
            .map_err(|_| PlatformError::BackendUnavailable("get_thread_desktop_failed"))?;
        unsafe { SetThreadDesktop(self.handle.as_raw()) }
            .map_err(|_| PlatformError::BackendUnavailable("set_thread_desktop_failed"))?;

        Ok(ThreadDesktopGuard {
            previous,
            restored: false,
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
