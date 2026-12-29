use crate::platform::backend::{
    AccessibilityNode, ActuationAction, ActuationReceipt, CapabilityProbe, CapabilityStatus,
    CapturedFrame, OsBackendDescriptor, OsKind, PermissionDiagnostic, PermissionState,
    PlatformBackend, WindowInfo,
};
use crate::platform::PlatformError;

#[derive(Default, Debug, Clone, Copy)]
pub struct MacOsPlatformBackend;

impl MacOsPlatformBackend {
    pub fn new() -> Self {
        Self
    }

    fn unavailable_status(backend_name: &str) -> CapabilityStatus {
        CapabilityStatus {
            available: false,
            backend_name: backend_name.to_string(),
            reason: Some("macos_backend_stub".to_string()),
        }
    }
}

impl PlatformBackend for MacOsPlatformBackend {
    fn os(&self) -> OsKind {
        OsKind::MacOs
    }

    fn descriptor(&self) -> OsBackendDescriptor {
        OsBackendDescriptor {
            schema_version: "1.0".to_string(),
            os: OsKind::MacOs,
            display_name: "macOS".to_string(),
            actuation_stack: vec!["CGEvent".to_string()],
            accessibility_stack: vec!["AXUIElement".to_string()],
            capture_stack: vec!["ScreenCaptureKit".to_string()],
            isolation_stack: vec!["macOS Spaces".to_string()],
            required_permissions: vec![
                "accessibility".to_string(),
                "screen_recording".to_string(),
            ],
            fail_closed: true,
            implemented: false,
            probe: self.probe_capabilities(),
        }
    }

    fn probe_capabilities(&self) -> CapabilityProbe {
        let host_os = OsKind::current();
        let is_native_host = host_os == OsKind::MacOs;
        let perm_state = if is_native_host {
            PermissionState::Unknown
        } else {
            PermissionState::UnavailableOnHost
        };

        CapabilityProbe {
            os: OsKind::MacOs,
            host_os,
            is_native_host,
            ok: false,
            display_server: if is_native_host {
                "unknown".to_string()
            } else {
                "unavailable".to_string()
            },
            window_enumeration: Self::unavailable_status("CGWindowList"),
            accessibility_tree: Self::unavailable_status("AXUIElement"),
            frame_capture: Self::unavailable_status("ScreenCaptureKit"),
            pointer_actuation: Self::unavailable_status("CGEvent"),
            keyboard_actuation: Self::unavailable_status("CGEvent"),
            permissions: vec![
                PermissionDiagnostic {
                    permission: "accessibility".to_string(),
                    state: perm_state,
                    required_for: vec![
                        "accessibility_tree".to_string(),
                        "pointer_actuation".to_string(),
                        "keyboard_actuation".to_string(),
                    ],
                    remediation: "Grant Accessibility permission in System Settings > Privacy & Security > Accessibility.".to_string(),
                },
                PermissionDiagnostic {
                    permission: "screen_recording".to_string(),
                    state: perm_state,
                    required_for: vec!["frame_capture".to_string()],
                    remediation: "Grant Screen Recording permission in System Settings > Privacy & Security > Screen Recording.".to_string(),
                },
            ],
            diagnostics: vec!["macos_backend_stub".to_string()],
            verification_note: "fail-closed macOS backend anchor stub".to_string(),
        }
    }

    fn enumerate_windows(&self) -> Result<Vec<WindowInfo>, PlatformError> {
        Err(PlatformError::BackendUnavailable("macos_backend_stub"))
    }

    fn inspect_accessibility_tree(
        &self,
        _window_id: u64,
        _max_depth: usize,
    ) -> Result<AccessibilityNode, PlatformError> {
        Err(PlatformError::BackendUnavailable("macos_backend_stub"))
    }

    fn capture_frame(&self, _window_id: Option<u64>) -> Result<CapturedFrame, PlatformError> {
        Err(PlatformError::BackendUnavailable("macos_backend_stub"))
    }

    fn actuate(&self, _action: &ActuationAction) -> Result<ActuationReceipt, PlatformError> {
        Err(PlatformError::BackendUnavailable("macos_backend_stub"))
    }
}
