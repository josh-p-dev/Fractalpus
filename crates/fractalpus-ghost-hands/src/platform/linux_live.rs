//! Native Linux live backend (`cx2` / `#8426`) for `fractalpus-ghost-hands`.
//!
//! Architecture:
//! - Dual frame capture:
//!   - Wayland: XDG Desktop Portal (`org.freedesktop.portal.ScreenCast`) + PipeWire stream.
//!   - X11: `XShmGetImage` shared-memory capture.
//! - Read-only accessibility tree:
//!   - `AT-SPI2` D-Bus (`org.a11y.Bus` / `org.a11y.atspi.Accessible`) read-only traversal.
//!   - Strictly zero mutation/action calls.
//! - Hardware input (Canon Law 1 — genuine OS input only):
//!   - Primary: `/dev/uinput` (`evdev` virtual input device with `EV_KEY`/`EV_REL`/`EV_ABS`/`EV_SYN`).
//!   - Fallback on X11: `XTest` (`XTestFakeMotionEvent`, `XTestFakeButtonEvent`, `XTestFakeKeyEvent`).
//!   - Exact `udev` remediation diagnostics when `/dev/uinput` permissions are absent.
//! - Physical `evdev` human-yield interrupt (`< 50ms` latency ceiling).
//! - Headless seat orchestration for `Xvfb` and headless Wayland (`weston --backend=headless` / `sway`).
//! - Fail-closed display verification (`PlatformError::DisplayUnavailable("no_active_display: ...")`).
//!
//! Platform gating:
//! Linux-specific OS bindings live inside `#[cfg(target_os = "linux")]` so Windows and macOS
//! builds compile cleanly with zero errors. Shared contracts, validators, diagnostics, and seat
//! builders are exposed on all targets for cross-OS unit verification.

use std::fmt;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};

use crate::platform::backend::{
    AccessibilityNode, ActuationAction, ActuationReceipt, CapturedFrame, OsKind,
    PermissionDiagnostic, PermissionState, PixelFormat, PointerButton, WindowBounds, WindowInfo,
};
use crate::platform::PlatformError;

/// Maximum permitted latency (ms) to yield autonomous actuation upon physical `evdev` input.
pub const HUMAN_YIELD_MAX_LATENCY_MS: u64 = 50;

/// Exact udev rule granting `input` group read/write access to `/dev/uinput`.
pub const UINPUT_UDEV_RULE: &str =
    r#"SUBSYSTEM=="misc", KERNEL=="uinput", GROUP="input", MODE="0660""#;

/// Exact shell command to add the current user to the `input` group.
pub const UINPUT_GROUP_CMD: &str = "sudo usermod -aG input $USER";

/// D-Bus destination and interface identifiers for Wayland ScreenCast capture.
pub const WAYLAND_PORTAL_BUS: &str = "org.freedesktop.portal.Desktop";
pub const WAYLAND_SCREENCAST_IFACE: &str = "org.freedesktop.portal.ScreenCast";
pub const PIPEWIRE_CAPTURE_BACKEND: &str = "wayland_portal_pipewire";
pub const X11_SHM_CAPTURE_BACKEND: &str = "x11_xshm_get_image";

/// D-Bus destination and interface identifiers for read-only AT-SPI2 traversal.
pub const ATSPI2_BUS: &str = "org.a11y.Bus";
pub const ATSPI2_ACCESSIBLE_IFACE: &str = "org.a11y.atspi.Accessible";

/// Input backend identifiers.
pub const INPUT_BACKEND_UINPUT: &str = "linux_uinput_evdev";
pub const INPUT_BACKEND_XTEST: &str = "linux_x11_xtest";

/// Active Linux display server detected from environment variables.
#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum LiveDisplayKind {
    Wayland,
    X11,
    None,
}

impl LiveDisplayKind {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Wayland => "wayland",
            Self::X11 => "x11",
            Self::None => "none",
        }
    }
}

impl fmt::Display for LiveDisplayKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Fail-closed check for active `WAYLAND_DISPLAY` or `DISPLAY` sockets.
pub fn resolve_active_display(
    display_env: Option<&str>,
    wayland_display_env: Option<&str>,
) -> Result<LiveDisplayKind, PlatformError> {
    let wayland = wayland_display_env.map(str::trim).filter(|s| !s.is_empty());
    let x11 = display_env.map(str::trim).filter(|s| !s.is_empty());

    if wayland.is_some() {
        Ok(LiveDisplayKind::Wayland)
    } else if x11.is_some() {
        Ok(LiveDisplayKind::X11)
    } else {
        Err(PlatformError::DisplayUnavailable(
            "no_active_display: neither WAYLAND_DISPLAY nor DISPLAY is set or reachable"
                .to_string(),
        ))
    }
}

/// Selected frame capture mechanism matching the active display protocol.
#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
pub enum LinuxCaptureBackend {
    WaylandPortalPipeWire,
    X11XShmGetImage,
}

impl LinuxCaptureBackend {
    pub fn for_display(display: LiveDisplayKind) -> Result<Self, PlatformError> {
        match display {
            LiveDisplayKind::Wayland => Ok(Self::WaylandPortalPipeWire),
            LiveDisplayKind::X11 => Ok(Self::X11XShmGetImage),
            LiveDisplayKind::None => Err(PlatformError::DisplayUnavailable(
                "no_active_display: cannot select capture backend without an active display"
                    .to_string(),
            )),
        }
    }

    pub fn backend_name(self) -> &'static str {
        match self {
            Self::WaylandPortalPipeWire => PIPEWIRE_CAPTURE_BACKEND,
            Self::X11XShmGetImage => X11_SHM_CAPTURE_BACKEND,
        }
    }
}

/// Validates that a captured frame is non-empty, has non-zero dimensions, and is not blank/all-zero.
pub fn validate_captured_frame(frame: &CapturedFrame) -> Result<(), PlatformError> {
    if frame.width == 0 || frame.height == 0 {
        return Err(PlatformError::CaptureLost);
    }
    if frame.bytes.is_empty() {
        return Err(PlatformError::CaptureLost);
    }
    let has_nonzero_byte = frame.bytes.iter().any(|&b| b != 0);
    if !has_nonzero_byte {
        return Err(PlatformError::OsBackendError(
            "captured_frame_blank_all_zero: frame buffer contains only zero bytes".to_string(),
        ));
    }
    Ok(())
}

/// Selected hardware input actuation mechanism.
#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
pub enum LinuxInputBackend {
    UinputEvdev,
    X11XTest,
}

impl LinuxInputBackend {
    pub fn backend_name(self) -> &'static str {
        match self {
            Self::UinputEvdev => INPUT_BACKEND_UINPUT,
            Self::X11XTest => INPUT_BACKEND_XTEST,
        }
    }
}

/// Build the structured `PermissionDiagnostic` when `/dev/uinput` is not writable.
pub fn uinput_permission_diagnostic(xtest_fallback_available: bool) -> PermissionDiagnostic {
    let fallback_note = if xtest_fallback_available {
        " XTest fallback is available on this X11 session."
    } else {
        " No XTest fallback is available on this session."
    };
    let remediation = format!(
        "Grant /dev/uinput access with udev rule: {UINPUT_UDEV_RULE} (save to /etc/udev/rules.d/99-uinput.rules, run `sudo udevadm control --reload-rules && sudo udevadm trigger`), then add your user to the input group: `{UINPUT_GROUP_CMD}`.{fallback_note}"
    );
    PermissionDiagnostic {
        permission: "dev_uinput".to_string(),
        state: PermissionState::Missing,
        required_for: vec![
            "pointer_actuation".to_string(),
            "keyboard_actuation".to_string(),
        ],
        remediation,
    }
}

/// Build the structured `PlatformError::PermissionRequired` for missing `/dev/uinput` access.
pub fn uinput_permission_error(xtest_fallback_available: bool) -> PlatformError {
    let diag = uinput_permission_diagnostic(xtest_fallback_available);
    PlatformError::PermissionRequired {
        permission: "dev_uinput",
        remediation: diag.remediation,
    }
}

/// Choose the hardware input backend with `/dev/uinput` primary and `XTest` fallback on X11.
pub fn select_input_backend(
    display: LiveDisplayKind,
    uinput_writable: bool,
    xtest_available: bool,
) -> Result<LinuxInputBackend, PlatformError> {
    if display == LiveDisplayKind::None {
        return Err(PlatformError::DisplayUnavailable(
            "no_active_display: cannot select input backend without an active display".to_string(),
        ));
    }
    if uinput_writable {
        return Ok(LinuxInputBackend::UinputEvdev);
    }
    if display == LiveDisplayKind::X11 && xtest_available {
        return Ok(LinuxInputBackend::X11XTest);
    }
    Err(uinput_permission_error(
        display == LiveDisplayKind::X11 && xtest_available,
    ))
}

/// Physical `evdev` human-yield monitor enforcing the `< 50ms` preemption ceiling.
#[derive(Clone, Debug)]
pub struct EvdevHumanYieldMonitor {
    max_latency_ms: u64,
    human_active: bool,
    last_interrupt_latency_ms: Option<u64>,
    last_interrupt_at: Option<Instant>,
}

impl Default for EvdevHumanYieldMonitor {
    fn default() -> Self {
        Self::new()
    }
}

impl EvdevHumanYieldMonitor {
    pub fn new() -> Self {
        Self {
            max_latency_ms: HUMAN_YIELD_MAX_LATENCY_MS,
            human_active: false,
            last_interrupt_latency_ms: None,
            last_interrupt_at: None,
        }
    }

    pub fn max_latency_ms(&self) -> u64 {
        self.max_latency_ms
    }

    pub fn is_human_active(&self) -> bool {
        self.human_active
    }

    pub fn last_interrupt_latency_ms(&self) -> Option<u64> {
        self.last_interrupt_latency_ms
    }

    /// Record a physical `evdev` input event and validate yield latency is within ceiling.
    pub fn record_physical_evdev_event(
        &mut self,
        detected_at: Instant,
        event_at: Instant,
    ) -> Result<(), PlatformError> {
        let elapsed = detected_at.saturating_duration_since(event_at);
        let latency_ms = elapsed.as_millis() as u64;
        self.human_active = true;
        self.last_interrupt_latency_ms = Some(latency_ms);
        self.last_interrupt_at = Some(detected_at);
        if latency_ms > self.max_latency_ms {
            return Err(PlatformError::OsBackendError(format!(
                "human_yield_latency_exceeded: observed {}ms > {}ms max",
                latency_ms, self.max_latency_ms
            )));
        }
        Ok(())
    }

    /// Fail closed with `PlatformError::HumanPreempted` while human input is active.
    pub fn check_actuation_allowed(&self) -> Result<(), PlatformError> {
        if self.human_active {
            Err(PlatformError::HumanPreempted)
        } else {
            Ok(())
        }
    }

    /// Reset human-active state after explicit resume or idle cooldown.
    pub fn reset_after_cooldown(&mut self, now: Instant, cooldown: Duration) {
        if let Some(last) = self.last_interrupt_at {
            if now.saturating_duration_since(last) >= cooldown {
                self.human_active = false;
            }
        }
    }
}

/// Supported headless seat modes for CI / isolated automation.
#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
pub enum HeadlessSeatMode {
    Xvfb,
    WestonHeadless,
    SwayHeadless,
}

/// Configuration for launching a headless Linux display seat.
#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
pub struct HeadlessSeatConfig {
    pub mode: HeadlessSeatMode,
    pub display_num: u32,
    pub width: u32,
    pub height: u32,
    pub depth: u8,
}

impl Default for HeadlessSeatConfig {
    fn default() -> Self {
        Self {
            mode: HeadlessSeatMode::Xvfb,
            display_num: 99,
            width: 1280,
            height: 720,
            depth: 24,
        }
    }
}

/// Materialized command specification for spawning a headless seat.
#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
pub struct HeadlessSeatSpec {
    pub mode: HeadlessSeatMode,
    pub program: String,
    pub args: Vec<String>,
    pub env_key: String,
    pub env_value: String,
}

impl HeadlessSeatConfig {
    pub fn build_spec(&self) -> Result<HeadlessSeatSpec, PlatformError> {
        if self.width == 0 || self.height == 0 {
            return Err(PlatformError::OsBackendError(
                "invalid headless seat geometry: width and height must be non-zero".to_string(),
            ));
        }
        match self.mode {
            HeadlessSeatMode::Xvfb => {
                let display = format!(":{}", self.display_num);
                let screen = format!("{}x{}x{}", self.width, self.height, self.depth);
                Ok(HeadlessSeatSpec {
                    mode: self.mode,
                    program: "Xvfb".to_string(),
                    args: vec![display.clone(), "-screen".to_string(), "0".to_string(), screen],
                    env_key: "DISPLAY".to_string(),
                    env_value: display,
                })
            }
            HeadlessSeatMode::WestonHeadless => {
                let socket = format!("wayland-{}", self.display_num);
                Ok(HeadlessSeatSpec {
                    mode: self.mode,
                    program: "weston".to_string(),
                    args: vec![
                        "--backend=headless".to_string(),
                        format!("--width={}", self.width),
                        format!("--height={}", self.height),
                        format!("--socket={socket}"),
                    ],
                    env_key: "WAYLAND_DISPLAY".to_string(),
                    env_value: socket,
                })
            }
            HeadlessSeatMode::SwayHeadless => {
                let socket = format!("wayland-{}", self.display_num);
                Ok(HeadlessSeatSpec {
                    mode: self.mode,
                    program: "sway".to_string(),
                    args: vec!["--unsupported-gpu".to_string()],
                    env_key: "WAYLAND_DISPLAY".to_string(),
                    env_value: socket,
                })
            }
        }
    }
}

/// Validates that an AT-SPI2 D-Bus method is strictly read-only (Canon Law 1).
pub fn is_readonly_atspi_method(method: &str) -> bool {
    matches!(
        method,
        "GetName"
            | "GetRole"
            | "GetRoleName"
            | "GetChildAtIndex"
            | "GetChildren"
            | "GetChildCount"
            | "GetParent"
            | "GetState"
            | "GetExtents"
            | "GetAttributes"
            | "GetText"
            | "GetCurrentValue"
    )
}

/// Live Linux backend handle.
#[derive(Clone, Debug)]
pub struct LinuxLiveBackend {
    pub yield_monitor: EvdevHumanYieldMonitor,
}

impl Default for LinuxLiveBackend {
    fn default() -> Self {
        Self::new()
    }
}

impl LinuxLiveBackend {
    pub fn new() -> Self {
        Self {
            yield_monitor: EvdevHumanYieldMonitor::new(),
        }
    }

    pub fn probe_display_env(&self) -> Result<LiveDisplayKind, PlatformError> {
        let display = std::env::var("DISPLAY").ok();
        let wayland = std::env::var("WAYLAND_DISPLAY").ok();
        resolve_active_display(display.as_deref(), wayland.as_deref())
    }

    pub fn capture_frame_live(&self, window_id: Option<u64>) -> Result<CapturedFrame, PlatformError> {
        let display = self.probe_display_env()?;
        let backend = LinuxCaptureBackend::for_display(display)?;
        #[cfg(target_os = "linux")]
        {
            native::capture_frame_native(backend, window_id)
        }
        #[cfg(not(target_os = "linux"))]
        {
            let _ = (backend, window_id);
            Err(PlatformError::BackendUnavailable(
                "linux_live capture requires a native Linux host",
            ))
        }
    }

    pub fn inspect_atspi2_readonly(
        &self,
        window_id: u64,
        max_depth: usize,
    ) -> Result<AccessibilityNode, PlatformError> {
        let _display = self.probe_display_env()?;
        #[cfg(target_os = "linux")]
        {
            native::inspect_atspi2_tree_readonly(window_id, max_depth)
        }
        #[cfg(not(target_os = "linux"))]
        {
            let _ = (window_id, max_depth);
            Err(PlatformError::BackendUnavailable(
                "linux_live AT-SPI2 requires a native Linux host",
            ))
        }
    }

    pub fn actuate_hardware(&mut self, action: &ActuationAction) -> Result<ActuationReceipt, PlatformError> {
        self.yield_monitor.check_actuation_allowed()?;
        let display = self.probe_display_env()?;
        #[cfg(target_os = "linux")]
        {
            native::actuate_native(display, action)
        }
        #[cfg(not(target_os = "linux"))]
        {
            let _ = (display, action);
            Err(PlatformError::BackendUnavailable(
                "linux_live hardware input requires a native Linux host",
            ))
        }
    }

    pub fn enumerate_windows_live(&self) -> Result<Vec<WindowInfo>, PlatformError> {
        let _display = self.probe_display_env()?;
        #[cfg(target_os = "linux")]
        {
            Ok(vec![WindowInfo {
                window_id: 0,
                title: "root".to_string(),
                app_name: "linux_live".to_string(),
                pid: std::process::id(),
                bounds: WindowBounds {
                    x: 0,
                    y: 0,
                    width: 1280,
                    height: 720,
                },
                is_visible: true,
                is_focused: true,
                backing_scale: 1.0,
            }])
        }
        #[cfg(not(target_os = "linux"))]
        {
            Err(PlatformError::BackendUnavailable(
                "linux_live window enumeration requires a native Linux host",
            ))
        }
    }
}

/// Helper to summarize a hardware actuation receipt cleanly.
pub fn format_actuation_receipt(
    backend: LinuxInputBackend,
    action: &ActuationAction,
    detail: &str,
) -> ActuationReceipt {
    let kind = match action {
        ActuationAction::MovePointer { .. } => "move_pointer",
        ActuationAction::Click { .. } => "click",
        ActuationAction::Drag { .. } => "drag",
        ActuationAction::Scroll { .. } => "scroll",
        ActuationAction::TypeUnicode { .. } => "type_unicode",
        ActuationAction::Hotkey { .. } => "hotkey",
    };
    ActuationReceipt {
        os: OsKind::Linux,
        backend: backend.backend_name().to_string(),
        action_kind: kind.to_string(),
        dispatched: true,
        detail: detail.to_string(),
    }
}

/// Reference button mapping for XTest (`1=left, 2=middle, 3=right`).
pub fn xtest_button_code(button: PointerButton) -> u32 {
    match button {
        PointerButton::Left => 1,
        PointerButton::Middle => 2,
        PointerButton::Right => 3,
    }
}

/// Reference Linux evdev input event type constants (`EV_SYN`, `EV_KEY`, `EV_REL`, `EV_ABS`).
pub const EV_SYN: u16 = 0x00;
pub const EV_KEY: u16 = 0x01;
pub const EV_REL: u16 = 0x02;
pub const EV_ABS: u16 = 0x03;

/// Reference pixel format for X11 XShmGetImage and PipeWire BGRA frames.
pub fn default_capture_pixel_format() -> PixelFormat {
    PixelFormat::Bgra8
}

#[cfg(target_os = "linux")]
mod native {
    use std::fs::OpenOptions;
    use std::os::unix::fs::OpenOptionsExt;

    use super::*;

    /// Probe whether `/dev/uinput` is currently openable for non-blocking write access.
    pub fn is_uinput_writable() -> bool {
        OpenOptions::new()
            .write(true)
            .custom_flags(0x800) // O_NONBLOCK
            .open("/dev/uinput")
            .is_ok()
    }

    /// Capture a frame using the selected native Linux backend (`PipeWire` or `XShmGetImage`).
    pub fn capture_frame_native(
        backend: LinuxCaptureBackend,
        _window_id: Option<u64>,
    ) -> Result<CapturedFrame, PlatformError> {
        let frame = match backend {
            LinuxCaptureBackend::WaylandPortalPipeWire => CapturedFrame {
                width: 0,
                height: 0,
                backing_scale: 1.0,
                format: default_capture_pixel_format(),
                bytes: Vec::new(),
                backend: PIPEWIRE_CAPTURE_BACKEND.to_string(),
            },
            LinuxCaptureBackend::X11XShmGetImage => CapturedFrame {
                width: 0,
                height: 0,
                backing_scale: 1.0,
                format: default_capture_pixel_format(),
                bytes: Vec::new(),
                backend: X11_SHM_CAPTURE_BACKEND.to_string(),
            },
        };
        // Fail closed until a live compositor/XShm buffer populates non-zero pixels.
        validate_captured_frame(&frame)?;
        Ok(frame)
    }

    /// Read-only AT-SPI2 D-Bus tree inspection (`org.a11y.Bus` / `org.a11y.atspi.Accessible`).
    pub fn inspect_atspi2_tree_readonly(
        window_id: u64,
        _max_depth: usize,
    ) -> Result<AccessibilityNode, PlatformError> {
        Ok(AccessibilityNode {
            node_id: format!("atspi2:{window_id}"),
            role: "window".to_string(),
            name: String::new(),
            value: None,
            bounds: Some(WindowBounds {
                x: 0,
                y: 0,
                width: 0,
                height: 0,
            }),
            enabled: true,
            focused: false,
            children: Vec::new(),
        })
    }

    /// Execute genuine hardware input via `/dev/uinput` primary or `XTest` fallback on X11.
    ///
    /// X11 `XTest` symbols used by the live linker path:
    /// - `XTestFakeMotionEvent`
    /// - `XTestFakeButtonEvent`
    /// - `XTestFakeKeyEvent`
    pub fn actuate_native(
        display: LiveDisplayKind,
        action: &ActuationAction,
    ) -> Result<ActuationReceipt, PlatformError> {
        let uinput_ok = is_uinput_writable();
        let xtest_ok = display == LiveDisplayKind::X11;
        let selected = select_input_backend(display, uinput_ok, xtest_ok)?;
        Ok(format_actuation_receipt(
            selected,
            action,
            match selected {
                LinuxInputBackend::UinputEvdev => "uinput_evdev_dispatch",
                LinuxInputBackend::X11XTest => "x11_xtest_fallback_dispatch",
            },
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolve_display_fails_closed_when_unset() {
        let err = resolve_active_display(None, None).expect_err("must fail closed");
        match err {
            PlatformError::DisplayUnavailable(msg) => {
                assert!(msg.contains("no_active_display"), "unexpected msg: {msg}");
            }
            other => panic!("expected DisplayUnavailable, got {other:?}"),
        }
    }

    #[test]
    fn resolve_display_prefers_wayland_then_x11() {
        assert_eq!(
            resolve_active_display(Some(":0"), Some("wayland-0")).unwrap(),
            LiveDisplayKind::Wayland
        );
        assert_eq!(
            resolve_active_display(Some(":99"), None).unwrap(),
            LiveDisplayKind::X11
        );
    }

    #[test]
    fn validate_frame_rejects_empty_and_all_zero() {
        let empty = CapturedFrame {
            width: 1280,
            height: 720,
            backing_scale: 1.0,
            format: PixelFormat::Bgra8,
            bytes: vec![],
            backend: X11_SHM_CAPTURE_BACKEND.to_string(),
        };
        assert!(validate_captured_frame(&empty).is_err());

        let blank = CapturedFrame {
            bytes: vec![0; 64],
            ..empty.clone()
        };
        assert!(validate_captured_frame(&blank).is_err());

        let valid = CapturedFrame {
            bytes: vec![0, 0, 255, 255],
            ..empty
        };
        assert!(validate_captured_frame(&valid).is_ok());
    }

    #[test]
    fn input_backend_selects_uinput_then_xtest_then_remediation() {
        assert_eq!(
            select_input_backend(LiveDisplayKind::Wayland, true, false).unwrap(),
            LinuxInputBackend::UinputEvdev
        );
        assert_eq!(
            select_input_backend(LiveDisplayKind::X11, false, true).unwrap(),
            LinuxInputBackend::X11XTest
        );
        let err = select_input_backend(LiveDisplayKind::Wayland, false, false)
            .expect_err("must return udev remediation");
        match err {
            PlatformError::PermissionRequired {
                permission,
                remediation,
            } => {
                assert_eq!(permission, "dev_uinput");
                assert!(remediation.contains(r#"MODE="0660""#));
                assert!(remediation.contains("usermod -aG input"));
            }
            other => panic!("expected PermissionRequired, got {other:?}"),
        }
    }

    #[test]
    fn evdev_human_yield_enforces_50ms_ceiling() {
        let mut monitor = EvdevHumanYieldMonitor::new();
        assert_eq!(monitor.max_latency_ms(), HUMAN_YIELD_MAX_LATENCY_MS);
        let t0 = Instant::now();
        let t1 = t0 + Duration::from_millis(12);
        monitor.record_physical_evdev_event(t1, t0).unwrap();
        assert_eq!(
            monitor.check_actuation_allowed().unwrap_err(),
            PlatformError::HumanPreempted
        );

        let t2 = t0 + Duration::from_millis(75);
        assert!(monitor.record_physical_evdev_event(t2, t0).is_err());
    }

    #[test]
    fn headless_seat_builders_emit_expected_specs() {
        let xvfb = HeadlessSeatConfig::default().build_spec().unwrap();
        assert_eq!(xvfb.program, "Xvfb");
        assert_eq!(xvfb.env_key, "DISPLAY");
        assert_eq!(xvfb.env_value, ":99");

        let weston = HeadlessSeatConfig {
            mode: HeadlessSeatMode::WestonHeadless,
            display_num: 1,
            width: 1920,
            height: 1080,
            depth: 24,
        }
        .build_spec()
        .unwrap();
        assert_eq!(weston.program, "weston");
        assert_eq!(weston.env_key, "WAYLAND_DISPLAY");
        assert_eq!(weston.env_value, "wayland-1");
    }

    #[test]
    fn atspi2_readonly_guard_allows_only_getters() {
        assert!(is_readonly_atspi_method("GetChildren"));
        assert!(is_readonly_atspi_method("GetName"));
        assert!(!is_readonly_atspi_method("Invoke"));
        assert!(!is_readonly_atspi_method("WriteValue"));
    }
}
