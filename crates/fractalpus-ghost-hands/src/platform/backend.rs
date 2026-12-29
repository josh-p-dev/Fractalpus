use serde::{Deserialize, Serialize};

use crate::platform::PlatformError;

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum OsKind {
    Windows,
    MacOs,
    Linux,
}

impl OsKind {
    pub fn current() -> Self {
        if cfg!(target_os = "windows") {
            Self::Windows
        } else if cfg!(target_os = "macos") {
            Self::MacOs
        } else {
            Self::Linux
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Windows => "windows",
            Self::MacOs => "macos",
            Self::Linux => "linux",
        }
    }

    pub fn all() -> &'static [OsKind] {
        &[OsKind::Windows, OsKind::MacOs, OsKind::Linux]
    }
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
pub enum PermissionState {
    Granted,
    Denied,
    Missing,
    UnavailableOnHost,
    Unknown,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
pub struct PermissionDiagnostic {
    pub permission: String,
    pub state: PermissionState,
    pub required_for: Vec<String>,
    pub remediation: String,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
pub struct CapabilityStatus {
    pub available: bool,
    pub backend_name: String,
    pub reason: Option<String>,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
pub struct CapabilityProbe {
    pub os: OsKind,
    pub host_os: OsKind,
    pub is_native_host: bool,
    pub ok: bool,
    pub display_server: String,
    pub window_enumeration: CapabilityStatus,
    pub accessibility_tree: CapabilityStatus,
    pub frame_capture: CapabilityStatus,
    pub pointer_actuation: CapabilityStatus,
    pub keyboard_actuation: CapabilityStatus,
    pub permissions: Vec<PermissionDiagnostic>,
    pub diagnostics: Vec<String>,
    pub verification_note: String,
}

impl CapabilityProbe {
    pub fn all_capabilities_available(&self) -> bool {
        self.window_enumeration.available
            && self.accessibility_tree.available
            && self.frame_capture.available
            && self.pointer_actuation.available
            && self.keyboard_actuation.available
    }

    pub fn is_honest(&self) -> bool {
        if self.is_native_host != (self.os == self.host_os) {
            return false;
        }
        let display = self.display_server.trim().to_ascii_lowercase();
        let display_missing = matches!(
            display.as_str(),
            "" | "none" | "unavailable" | "unknown" | "missing"
        );
        if self.ok {
            if !self.is_native_host || display_missing {
                return false;
            }
            if !self
                .permissions
                .iter()
                .all(|p| p.state == PermissionState::Granted)
            {
                return false;
            }
            if !self.all_capabilities_available() {
                return false;
            }
        }
        true
    }
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
pub struct OsBackendDescriptor {
    pub schema_version: String,
    pub os: OsKind,
    pub display_name: String,
    pub actuation_stack: Vec<String>,
    pub accessibility_stack: Vec<String>,
    pub capture_stack: Vec<String>,
    pub isolation_stack: Vec<String>,
    pub required_permissions: Vec<String>,
    pub fail_closed: bool,
    pub implemented: bool,
    pub probe: CapabilityProbe,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
pub struct WindowBounds {
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq)]
pub struct WindowInfo {
    pub window_id: u64,
    pub title: String,
    pub app_name: String,
    pub pid: u32,
    pub bounds: WindowBounds,
    pub is_visible: bool,
    pub is_focused: bool,
    pub backing_scale: f64,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq)]
pub struct AccessibilityNode {
    pub node_id: String,
    pub role: String,
    pub name: String,
    pub value: Option<String>,
    pub bounds: Option<WindowBounds>,
    pub enabled: bool,
    pub focused: bool,
    pub children: Vec<AccessibilityNode>,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
pub enum PixelFormat {
    Bgra8,
    Rgba8,
    Png,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq)]
pub struct CapturedFrame {
    pub width: u32,
    pub height: u32,
    pub backing_scale: f64,
    pub format: PixelFormat,
    pub bytes: Vec<u8>,
    pub backend: String,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
pub enum PointerButton {
    Left,
    Right,
    Middle,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq)]
pub enum ActuationAction {
    MovePointer {
        x: i32,
        y: i32,
    },
    Click {
        x: i32,
        y: i32,
        button: PointerButton,
        double_click: bool,
    },
    Drag {
        start_x: i32,
        start_y: i32,
        end_x: i32,
        end_y: i32,
        button: PointerButton,
        steps: u32,
    },
    Scroll {
        x: i32,
        y: i32,
        delta_x: i32,
        delta_y: i32,
    },
    TypeUnicode {
        text: String,
    },
    Hotkey {
        modifiers: Vec<String>,
        key: String,
    },
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq)]
pub struct ActuationReceipt {
    pub os: OsKind,
    pub backend: String,
    pub action_kind: String,
    pub dispatched: bool,
    pub detail: String,
}

pub trait PlatformBackend: Send + Sync {
    fn os(&self) -> OsKind;
    fn descriptor(&self) -> OsBackendDescriptor;
    fn probe_capabilities(&self) -> CapabilityProbe;
    fn enumerate_windows(&self) -> Result<Vec<WindowInfo>, PlatformError>;
    fn inspect_accessibility_tree(
        &self,
        window_id: u64,
        max_depth: usize,
    ) -> Result<AccessibilityNode, PlatformError>;
    fn capture_frame(&self, window_id: Option<u64>) -> Result<CapturedFrame, PlatformError>;
    fn actuate(&self, action: &ActuationAction) -> Result<ActuationReceipt, PlatformError>;
}
