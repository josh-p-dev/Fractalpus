pub mod audio_dsp;
pub mod backend;
pub mod dxgi;
pub mod human_interrupt;
pub mod input_boundary;
pub mod linux;
pub mod linux_live;
pub mod macos;
pub mod macos_live;
pub mod mp4_ring_muxer;
pub mod topology;
pub mod uia_channel;
pub mod wasapi_loopback_win;
pub mod window_message;
pub mod windows_backend;

#[cfg(test)]
mod parity_tests;

#[cfg(all(windows, feature = "windows_live"))]
pub mod dxgi_win;
#[cfg(all(windows, feature = "windows_live"))]
pub mod input_win;
#[cfg(all(windows, feature = "windows_live"))]
pub mod interrupt_win;
#[cfg(all(windows, feature = "windows_live"))]
pub mod uia_win;
#[cfg(all(windows, feature = "windows_live"))]
pub mod virtual_desktop_win;
#[cfg(all(windows, feature = "windows_live"))]
pub mod wgc_win;

use std::error::Error;
use std::fmt;

pub use audio_dsp::{
    detect_onsets, goertzel_power, measure_tone_isolation_db, OnsetAnalysis, OnsetConfig,
    ToneIsolationMetrics,
};
pub use backend::{
    AccessibilityNode, ActuationAction, ActuationReceipt, CapabilityProbe, CapabilityStatus,
    CapturedFrame, OsBackendDescriptor, OsKind, PermissionDiagnostic, PermissionState, PixelFormat,
    PlatformBackend, PointerButton, WindowBounds, WindowInfo,
};
pub use dxgi::*;
pub use linux::LinuxPlatformBackend;
pub use macos::MacOsPlatformBackend;
pub use windows_backend::WindowsPlatformBackend;
pub use human_interrupt::{
    HumanInterruptSource, MockInterruptSource, RawInterruptSample, TakeoverCertainty,
};
pub use input_boundary::{
    encode_utf16_units, interpolate_drag_points, parse_vk_name, InputBoundary, InputCommand,
    InputScopeMode, ModifierState, MouseButton, OwnedWindowInputAdapter, UniversalInputAction,
};
pub use mp4_ring_muxer::{
    validate_ops_captures_path, AudioChunkEntry, ClipExportReceipt, TemporalAvRingBuffer,
    TemporalAvRingConfig, TemporalAvRingStats, VideoFrameEntry,
};
pub use topology::*;
pub use uia_channel::{
    encode_uia_action, parse_uia_action_kind, ElementAllowlist, EncodedUiaCommand,
    StaticElementAllowlist, UiaChannelAdapter, UiaPatternAction, UiaPatternKind,
};
pub use wasapi_loopback_win::{
    ProcessLoopbackConfig, WasapiAudioRingBuffer, WasapiPcmChunk, WasapiProcessLoopbackRecorder,
    WasapiProcessLoopbackSession,
};
pub use window_message::{
    encode_action, format_timeout_error, pack_client_coords, pack_key_lparam, parse_action_kind,
    DispatchedMessage, EncodedWindowMessage, WindowMessageAction, WindowMessageAdapter,
    MK_LBUTTON, MK_MBUTTON, MK_RBUTTON, SEND_MESSAGE_TIMEOUT_MS, WHEEL_DELTA, WM_CHAR,
    WM_KEYDOWN, WM_KEYUP, WM_LBUTTONDBLCLK, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MBUTTONDOWN,
    WM_MBUTTONUP, WM_MOUSEHWHEEL, WM_MOUSEWHEEL, WM_RBUTTONDOWN, WM_RBUTTONUP,
};

#[cfg(all(windows, feature = "windows_live"))]
pub use dxgi_win::{
    capture_hwnd_print_window_bgra, CaptureBackendKind, DirtyRect, DxgiDirtyTileObservation,
    PixelCaptureFrame, WinDxgiDuplicationSource,
};
#[cfg(all(windows, feature = "windows_live"))]
pub use wgc_win::{
    capture_hwnd_wgc_bgra, shannon_entropy_bgra, WgcFrame, WgcWindowCaptureSession,
};
#[cfg(all(windows, feature = "windows_live"))]
pub use input_win::{
    normalize_virtual_screen_coord, WinInputAction, WinInputLease, WinSendInputAdapter,
};
#[cfg(all(windows, feature = "windows_live"))]
pub use interrupt_win::{WinHumanInterruptSource, WinInterruptConfig};
#[cfg(all(windows, feature = "windows_live"))]
pub use uia_win::{is_com_uia_available, ComGuard, WinUiaBackend};
#[cfg(all(windows, feature = "windows_live"))]
pub use virtual_desktop_win::{
    enum_active_desktop_windows, find_active_desktop_window, probe_desktop_matrix_capabilities,
    unavailable_watchable_info, ForegroundCopilotController, SpawnedDesktopProcess,
    ThreadDesktopGuard, WatchableVirtualDesktopManager, WinDesktopHandle, WinVirtualDesktop,
};

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum PlatformError {
    BackendUnavailable(&'static str),
    PermissionDenied(&'static str),
    OutOfSurfaceBounds { x: i32, y: i32 },
    InterMonitorGap { x: i32, y: i32 },
    MonitorNotActive { monitor_id: String },
    UnknownSurface(String),
    RecycledHandle { expected: u64, actual: u64 },
    StaleFocus,
    UnexpectedModifiers,
    ObscuredTarget,
    InvalidDpi(u32),
    DisplayGrantForbidden,
    CaptureLost,
    AccessLost,
    SendInputFailed(u32),
    OutOfBounds,
    KillSwitchActive,
    HumanPreempted,
    PermissionRequired {
        permission: &'static str,
        remediation: String,
    },
    DisplayUnavailable(String),
    OsBackendError(String),
}

impl fmt::Display for PlatformError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            PlatformError::BackendUnavailable(msg) => write!(f, "backend unavailable: {}", msg),
            PlatformError::PermissionDenied(msg) => write!(f, "permission denied: {}", msg),
            PlatformError::OutOfSurfaceBounds { x, y } => {
                write!(f, "out of surface bounds: ({}, {})", x, y)
            }
            PlatformError::InterMonitorGap { x, y } => {
                write!(f, "inter-monitor gap: ({}, {})", x, y)
            }
            PlatformError::MonitorNotActive { monitor_id } => {
                write!(f, "monitor not active: {}", monitor_id)
            }
            PlatformError::UnknownSurface(id) => write!(f, "unknown surface: {}", id),
            PlatformError::RecycledHandle { expected, actual } => {
                write!(
                    f,
                    "recycled handle: expected incarnation {}, got {}",
                    expected, actual
                )
            }
            PlatformError::StaleFocus => write!(f, "stale focus"),
            PlatformError::UnexpectedModifiers => write!(f, "unexpected modifiers"),
            PlatformError::ObscuredTarget => write!(f, "obscured target"),
            PlatformError::InvalidDpi(dpi) => write!(f, "invalid dpi: {}", dpi),
            PlatformError::DisplayGrantForbidden => write!(f, "display grant forbidden"),
            PlatformError::CaptureLost => write!(f, "capture lost"),
            PlatformError::AccessLost => write!(f, "access lost"),
            PlatformError::SendInputFailed(code) => {
                write!(f, "send input failed: win32 error {}", code)
            }
            PlatformError::OutOfBounds => write!(f, "input coordinates out of bounds"),
            PlatformError::KillSwitchActive => write!(f, "emergency kill switch active"),
            PlatformError::HumanPreempted => write!(f, "human preemption detected"),
            PlatformError::PermissionRequired {
                permission,
                remediation,
            } => write!(f, "permission required ({}): {}", permission, remediation),
            PlatformError::DisplayUnavailable(msg) => write!(f, "display unavailable: {}", msg),
            PlatformError::OsBackendError(msg) => write!(f, "os backend error: {}", msg),
        }
    }
}

impl Error for PlatformError {}

pub fn backend_for_os(os: OsKind) -> Box<dyn PlatformBackend> {
    match os {
        OsKind::Windows => Box::new(WindowsPlatformBackend::new()),
        OsKind::MacOs => Box::new(MacOsPlatformBackend::new()),
        OsKind::Linux => Box::new(LinuxPlatformBackend::new()),
    }
}

pub fn active_platform_backend() -> Box<dyn PlatformBackend> {
    backend_for_os(OsKind::current())
}

pub fn all_os_capability_descriptors() -> Vec<OsBackendDescriptor> {
    OsKind::all()
        .iter()
        .map(|os| backend_for_os(*os).descriptor())
        .collect()
}
