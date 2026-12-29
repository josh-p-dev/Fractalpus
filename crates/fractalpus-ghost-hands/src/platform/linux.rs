use crate::platform::backend::{
    AccessibilityNode, ActuationAction, ActuationReceipt, CapabilityProbe, CapabilityStatus,
    CapturedFrame, OsBackendDescriptor, OsKind, PermissionDiagnostic, PermissionState,
    PlatformBackend, WindowInfo,
};
use crate::platform::PlatformError;

#[derive(Default, Debug, Clone, Copy)]
pub struct LinuxPlatformBackend;

impl LinuxPlatformBackend {
    pub fn new() -> Self {
        Self
    }

    fn unavailable_status(backend_name: &str) -> CapabilityStatus {
        CapabilityStatus {
            available: false,
            backend_name: backend_name.to_string(),
            reason: Some("linux_backend_stub".to_string()),
        }
    }
}

impl PlatformBackend for LinuxPlatformBackend {
    fn os(&self) -> OsKind {
        OsKind::Linux
    }

    fn descriptor(&self) -> OsBackendDescriptor {
        OsBackendDescriptor {
            schema_version: "1.0".to_string(),
            os: OsKind::Linux,
            display_name: "Linux".to_string(),
            actuation_stack: vec!["XTest".to_string(), "xdg-desktop-portal".to_string()],
            accessibility_stack: vec!["AT-SPI2".to_string()],
            capture_stack: vec!["X11".to_string(), "PipeWire".to_string()],
            isolation_stack: vec!["X11/Wayland workspaces".to_string()],
            required_permissions: vec!["display_session".to_string()],
            fail_closed: true,
            implemented: false,
            probe: self.probe_capabilities(),
        }
    }

    fn probe_capabilities(&self) -> CapabilityProbe {
        let host_os = OsKind::current();
        let is_native_host = host_os == OsKind::Linux;
        let perm_state = if is_native_host {
            PermissionState::Unknown
        } else {
            PermissionState::UnavailableOnHost
        };

        CapabilityProbe {
            os: OsKind::Linux,
            host_os,
            is_native_host,
            ok: false,
            display_server: if is_native_host {
                "unknown".to_string()
            } else {
                "unavailable".to_string()
            },
            window_enumeration: Self::unavailable_status("EWMH/Wayland"),
            accessibility_tree: Self::unavailable_status("AT-SPI2"),
            frame_capture: Self::unavailable_status("X11/PipeWire"),
            pointer_actuation: Self::unavailable_status("XTest/Portal"),
            keyboard_actuation: Self::unavailable_status("XTest/Portal"),
            permissions: vec![PermissionDiagnostic {
                permission: "display_session".to_string(),
                state: perm_state,
                required_for: vec![
                    "window_enumeration".to_string(),
                    "frame_capture".to_string(),
                    "pointer_actuation".to_string(),
                    "keyboard_actuation".to_string(),
                ],
                remediation: "Ensure an active X11 (DISPLAY) or Wayland (WAYLAND_DISPLAY) session with AT-SPI2 is available.".to_string(),
            }],
            diagnostics: vec!["linux_backend_stub".to_string()],
            verification_note: "fail-closed Linux backend anchor stub".to_string(),
        }
    }

    fn enumerate_windows(&self) -> Result<Vec<WindowInfo>, PlatformError> {
        Err(PlatformError::BackendUnavailable("linux_backend_stub"))
    }

    fn inspect_accessibility_tree(
        &self,
        _window_id: u64,
        _max_depth: usize,
    ) -> Result<AccessibilityNode, PlatformError> {
        Err(PlatformError::BackendUnavailable("linux_backend_stub"))
    }

    fn capture_frame(&self, _window_id: Option<u64>) -> Result<CapturedFrame, PlatformError> {
        Err(PlatformError::BackendUnavailable("linux_backend_stub"))
    }

    fn actuate(&self, _action: &ActuationAction) -> Result<ActuationReceipt, PlatformError> {
        Err(PlatformError::BackendUnavailable("linux_backend_stub"))
    }
}
