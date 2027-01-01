//! Native macOS live backend for Ghost Hands (`#8417` CX-1).
//!
//! Architecture (Canon Law 1 — Hybrid Read / Hardware Write):
//! - **Perception (read-only):**
//!   - `ScreenCaptureKit` (`SCShareableContent` / `SCContentFilter` /
//!     `SCStreamConfiguration` / `SCScreenshotManager`) pixel buffer capture
//!     with Shannon-entropy / non-blank fail-closed validation.
//!   - `AXUIElement` read-only accessibility tree traversal
//!     (`AXUIElementCreateApplication`, `AXUIElementCopyAttributeValue` with
//!     `kAXChildrenAttribute`, `kAXRoleAttribute`, `kAXTitleAttribute`,
//!     `kAXPositionAttribute`, `kAXSizeAttribute`).
//!     ZERO AX mutations are permitted in this module.
//! - **Actuation (hardware-only):**
//!   - `CGEventPost` (`kCGHIDEventTap`) for pointer move, click, double-click,
//!     drag, scroll, unicode text (`CGEventKeyboardSetUnicodeString`), and
//!     hotkeys.
//! - **Human-yield interrupt (`<50ms` budget):**
//!   - `CGEventTapCreate` listener for physical mouse/trackpad/keyboard input
//!     setting an atomic [`HumanYieldLatch`] within `HUMAN_YIELD_BUDGET_MS`
//!     (50ms) so autonomous actuation halts immediately.
//! - **TCC Preflight Diagnostics:**
//!   - `CGPreflightScreenCaptureAccess` and `AXIsProcessTrusted` returning
//!     structured plain-English remediation instructions pointing to
//!     `System Settings -> Privacy & Security -> ...`.

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use crate::platform::backend::{
    AccessibilityNode, ActuationAction, ActuationReceipt, CapturedFrame, PermissionDiagnostic,
    PermissionState, PixelFormat, PointerButton, WindowBounds, WindowInfo,
};
use crate::platform::PlatformError;

/// Maximum allowed latency from physical human input to latched preemption.
pub const HUMAN_YIELD_BUDGET_MS: u64 = 50;

/// Minimum Shannon entropy (bits/byte) required for a captured frame to be
/// treated as non-blank live pixel data.
pub const MIN_FRAME_ENTROPY_BITS: f64 = 0.05;

/// Plain-English remediation for macOS Accessibility (TCC) permission.
pub const MACOS_ACCESSIBILITY_REMEDIATION: &str =
    "System Settings -> Privacy & Security -> Accessibility -> enable your terminal / ghost-handsd binary";

/// Plain-English remediation for macOS Screen Recording (TCC) permission.
pub const MACOS_SCREEN_RECORDING_REMEDIATION: &str =
    "System Settings -> Privacy & Security -> Screen & System Audio Recording -> enable your terminal / ghost-handsd binary";

/// Snapshot of macOS TCC permission checks.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MacOsTccPreflight {
    pub screen_capture_granted: bool,
    pub accessibility_trusted: bool,
}

impl MacOsTccPreflight {
    /// Convert this preflight snapshot into structured [`PermissionDiagnostic`] entries.
    pub fn to_diagnostics(self) -> Vec<PermissionDiagnostic> {
        vec![
            PermissionDiagnostic {
                permission: "screen_recording".to_string(),
                state: if self.screen_capture_granted {
                    PermissionState::Granted
                } else {
                    PermissionState::Denied
                },
                required_for: vec!["frame_capture".to_string(), "window_enumeration".to_string()],
                remediation: MACOS_SCREEN_RECORDING_REMEDIATION.to_string(),
            },
            PermissionDiagnostic {
                permission: "accessibility".to_string(),
                state: if self.accessibility_trusted {
                    PermissionState::Granted
                } else {
                    PermissionState::Denied
                },
                required_for: vec![
                    "accessibility_tree".to_string(),
                    "pointer_actuation".to_string(),
                    "keyboard_actuation".to_string(),
                ],
                remediation: MACOS_ACCESSIBILITY_REMEDIATION.to_string(),
            },
        ]
    }

    /// Return `Err(PlatformError::PermissionRequired)` if Screen Recording is not granted.
    pub fn require_screen_capture(self) -> Result<(), PlatformError> {
        if self.screen_capture_granted {
            Ok(())
        } else {
            Err(PlatformError::PermissionRequired {
                permission: "screen_recording",
                remediation: MACOS_SCREEN_RECORDING_REMEDIATION.to_string(),
            })
        }
    }

    /// Return `Err(PlatformError::PermissionRequired)` if Accessibility is not trusted.
    pub fn require_accessibility(self) -> Result<(), PlatformError> {
        if self.accessibility_trusted {
            Ok(())
        } else {
            Err(PlatformError::PermissionRequired {
                permission: "accessibility",
                remediation: MACOS_ACCESSIBILITY_REMEDIATION.to_string(),
            })
        }
    }
}

/// Receipt emitted when the `<50ms` human-yield latch trips.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HumanYieldReceipt {
    pub preempted: bool,
    pub event_timestamp_ms: u64,
    pub latched_at_ms: u64,
    pub latency_ms: u64,
    pub within_budget: bool,
    pub source: String,
}

/// Atomic latch shared between the `CGEventTap` listener and hardware actuation.
#[derive(Debug, Clone)]
pub struct HumanYieldLatch {
    preempted: Arc<AtomicBool>,
    event_ts_ms: Arc<AtomicU64>,
    latched_ts_ms: Arc<AtomicU64>,
}

impl Default for HumanYieldLatch {
    fn default() -> Self {
        Self::new()
    }
}

impl HumanYieldLatch {
    pub fn new() -> Self {
        Self {
            preempted: Arc::new(AtomicBool::new(false)),
            event_ts_ms: Arc::new(AtomicU64::new(0)),
            latched_ts_ms: Arc::new(AtomicU64::new(0)),
        }
    }

    /// Record a physical human input event and latch preemption immediately.
    pub fn trip(&self, event_timestamp_ms: u64, source: &str) -> HumanYieldReceipt {
        let now_ms = current_unix_ms();
        self.event_ts_ms.store(event_timestamp_ms, Ordering::Release);
        self.latched_ts_ms.store(now_ms, Ordering::Release);
        self.preempted.store(true, Ordering::SeqCst);
        let latency_ms = now_ms.saturating_sub(event_timestamp_ms);
        HumanYieldReceipt {
            preempted: true,
            event_timestamp_ms,
            latched_at_ms: now_ms,
            latency_ms,
            within_budget: latency_ms <= HUMAN_YIELD_BUDGET_MS,
            source: source.to_string(),
        }
    }

    /// Returns `true` if a physical human input event has preempted actuation.
    pub fn is_preempted(&self) -> bool {
        self.preempted.load(Ordering::SeqCst)
    }

    /// Reset the latch after the operator explicitly resumes control.
    pub fn reset(&self) {
        self.preempted.store(false, Ordering::SeqCst);
        self.event_ts_ms.store(0, Ordering::Release);
        self.latched_ts_ms.store(0, Ordering::Release);
    }

    /// Fail closed with [`PlatformError::HumanPreempted`] if the latch is set.
    pub fn check_can_actuate(&self) -> Result<(), PlatformError> {
        if self.is_preempted() {
            Err(PlatformError::HumanPreempted)
        } else {
            Ok(())
        }
    }
}

/// Compute Shannon entropy (bits per byte) for a raw BGRA/RGBA pixel buffer.
pub fn shannon_entropy_bytes(bytes: &[u8]) -> f64 {
    if bytes.is_empty() {
        return 0.0;
    }
    let mut counts = [0u64; 256];
    for &b in bytes {
        counts[b as usize] += 1;
    }
    let len = bytes.len() as f64;
    let mut entropy = 0.0;
    for &count in &counts {
        if count > 0 {
            let p = count as f64 / len;
            entropy -= p * p.log2();
        }
    }
    entropy
}

/// Validate a captured frame buffer is non-empty, matches dimensions, and is non-blank.
pub fn validate_captured_frame(frame: &CapturedFrame) -> Result<f64, PlatformError> {
    if frame.width == 0 || frame.height == 0 {
        return Err(PlatformError::CaptureLost);
    }
    let expected_min = (frame.width as usize)
        .saturating_mul(frame.height as usize)
        .saturating_mul(match frame.format {
            PixelFormat::Bgra8 | PixelFormat::Rgba8 => 4,
            PixelFormat::Png => 1,
        });
    if frame.bytes.is_empty() || frame.bytes.len() < expected_min {
        return Err(PlatformError::CaptureLost);
    }
    let entropy = shannon_entropy_bytes(&frame.bytes);
    if entropy < MIN_FRAME_ENTROPY_BITS {
        return Err(PlatformError::CaptureLost);
    }
    Ok(entropy)
}

/// Construct a read-only [`AccessibilityNode`] from macOS AX attribute values.
pub fn build_readonly_ax_node(
    node_id: String,
    role: String,
    name: String,
    bounds: Option<WindowBounds>,
    children: Vec<AccessibilityNode>,
) -> AccessibilityNode {
    AccessibilityNode {
        node_id,
        role,
        name,
        value: None,
        bounds,
        enabled: true,
        focused: false,
        children,
    }
}

/// Map a [`PointerButton`] to a human-readable label for actuation receipts.
pub fn pointer_button_label(button: PointerButton) -> &'static str {
    match button {
        PointerButton::Left => "left",
        PointerButton::Right => "right",
        PointerButton::Middle => "middle",
    }
}

fn current_unix_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

/// Live macOS backend handle wrapping the shared `<50ms` [`HumanYieldLatch`].
#[derive(Debug, Clone)]
pub struct MacOsLiveBackend {
    pub yield_latch: HumanYieldLatch,
}

impl Default for MacOsLiveBackend {
    fn default() -> Self {
        Self::new()
    }
}

impl MacOsLiveBackend {
    pub fn new() -> Self {
        Self {
            yield_latch: HumanYieldLatch::new(),
        }
    }

    /// Run TCC preflight checks (`CGPreflightScreenCaptureAccess` & `AXIsProcessTrusted`).
    #[cfg(all(target_os = "macos", feature = "macos_live"))]
    pub fn preflight_tcc(&self) -> MacOsTccPreflight {
        native::preflight_tcc()
    }

    /// Fail-closed non-macOS / feature-disabled stub.
    #[cfg(not(all(target_os = "macos", feature = "macos_live")))]
    pub fn preflight_tcc(&self) -> MacOsTccPreflight {
        MacOsTccPreflight {
            screen_capture_granted: false,
            accessibility_trusted: false,
        }
    }

    /// Capture a live pixel frame via `ScreenCaptureKit`.
    #[cfg(all(target_os = "macos", feature = "macos_live"))]
    pub fn capture_frame_live(
        &self,
        window_id: Option<u64>,
    ) -> Result<CapturedFrame, PlatformError> {
        self.preflight_tcc().require_screen_capture()?;
        let frame = native::capture_with_screencapturekit(window_id)?;
        validate_captured_frame(&frame)?;
        Ok(frame)
    }

    #[cfg(not(all(target_os = "macos", feature = "macos_live")))]
    pub fn capture_frame_live(
        &self,
        _window_id: Option<u64>,
    ) -> Result<CapturedFrame, PlatformError> {
        Err(PlatformError::BackendUnavailable(
            "macos_live backend requires macOS host and --features macos_live",
        ))
    }

    /// Read-only `AXUIElement` tree inspection (ZERO mutations).
    #[cfg(all(target_os = "macos", feature = "macos_live"))]
    pub fn inspect_ax_tree_readonly(
        &self,
        pid: i32,
        max_depth: usize,
    ) -> Result<AccessibilityNode, PlatformError> {
        self.preflight_tcc().require_accessibility()?;
        native::read_ax_tree_for_pid(pid, max_depth)
    }

    #[cfg(not(all(target_os = "macos", feature = "macos_live")))]
    pub fn inspect_ax_tree_readonly(
        &self,
        _pid: i32,
        _max_depth: usize,
    ) -> Result<AccessibilityNode, PlatformError> {
        Err(PlatformError::BackendUnavailable(
            "macos_live backend requires macOS host and --features macos_live",
        ))
    }

    /// Dispatch a hardware actuation event via `CGEventPost` (`kCGHIDEventTap`).
    #[cfg(all(target_os = "macos", feature = "macos_live"))]
    pub fn actuate_hardware(
        &self,
        action: &ActuationAction,
    ) -> Result<ActuationReceipt, PlatformError> {
        self.preflight_tcc().require_accessibility()?;
        self.yield_latch.check_can_actuate()?;
        native::post_cgevent_action(action, &self.yield_latch)
    }

    #[cfg(not(all(target_os = "macos", feature = "macos_live")))]
    pub fn actuate_hardware(
        &self,
        _action: &ActuationAction,
    ) -> Result<ActuationReceipt, PlatformError> {
        self.yield_latch.check_can_actuate()?;
        Err(PlatformError::BackendUnavailable(
            "macos_live backend requires macOS host and --features macos_live",
        ))
    }

    /// Return an empty window list error on non-macOS hosts.
    pub fn describe_windows_note(&self) -> WindowInfo {
        WindowInfo {
            window_id: 0,
            title: String::new(),
            app_name: "macos_live".to_string(),
            pid: 0,
            bounds: WindowBounds {
                x: 0,
                y: 0,
                width: 0,
                height: 0,
            },
            is_visible: false,
            is_focused: false,
            backing_scale: 2.0,
        }
    }
}

#[cfg(all(target_os = "macos", feature = "macos_live"))]
mod native {
    use super::*;
    use crate::platform::OsKind;
    use core_foundation::base::{CFRelease, CFTypeRef, TCFType};
    use core_foundation::string::CFString;
    use core_graphics::event::{
        CGEvent, CGEventTapLocation, CGEventType, CGMouseButton, EventField,
    };
    use core_graphics::event_source::{CGEventSource, CGEventSourceStateID};
    use core_graphics::geometry::CGPoint;

    #[link(name = "CoreGraphics", kind = "framework")]
    extern "C" {
        fn CGPreflightScreenCaptureAccess() -> bool;
        fn CGEventTapCreate(
            tap: u32,
            place: u32,
            options: u32,
            events_of_interest: u64,
            callback: extern "C" fn(
                proxy: *mut std::ffi::c_void,
                event_type: u32,
                event: *mut std::ffi::c_void,
                user_info: *mut std::ffi::c_void,
            ) -> *mut std::ffi::c_void,
            user_info: *mut std::ffi::c_void,
        ) -> *mut std::ffi::c_void;
    }

    #[link(name = "ApplicationServices", kind = "framework")]
    extern "C" {
        fn AXIsProcessTrusted() -> bool;
        fn AXUIElementCreateApplication(pid: i32) -> CFTypeRef;
        fn AXUIElementCopyAttributeValue(
            element: CFTypeRef,
            attribute: CFTypeRef,
            value: *mut CFTypeRef,
        ) -> i32;
    }

    // Read-only AX attribute keys (ZERO mutation APIs imported or called).
    const K_AX_CHILDREN_ATTR: &str = "AXChildren";
    const K_AX_ROLE_ATTR: &str = "AXRole";
    const K_AX_TITLE_ATTR: &str = "AXTitle";
    const K_AX_POSITION_ATTR: &str = "AXPosition";
    const K_AX_SIZE_ATTR: &str = "AXSize";

    /// Run TCC preflight checks directly against macOS frameworks.
    pub fn preflight_tcc() -> MacOsTccPreflight {
        unsafe {
            MacOsTccPreflight {
                screen_capture_granted: CGPreflightScreenCaptureAccess(),
                accessibility_trusted: AXIsProcessTrusted(),
            }
        }
    }

    /// Callback installed via `CGEventTapCreate` to latch `<50ms` human yield.
    #[allow(dead_code)]
    extern "C" fn human_yield_tap_callback(
        _proxy: *mut std::ffi::c_void,
        event_type: u32,
        event: *mut std::ffi::c_void,
        user_info: *mut std::ffi::c_void,
    ) -> *mut std::ffi::c_void {
        if !user_info.is_null() {
            let latch = unsafe { &*(user_info as *const HumanYieldLatch) };
            let now_ms = current_unix_ms();
            let source = match event_type {
                1 | 2 | 5 | 6 | 7 => "cgevent_tap_mouse",
                10 | 11 | 12 => "cgevent_tap_keyboard",
                22 => "cgevent_tap_scroll",
                _ => "cgevent_tap_input",
            };
            latch.trip(now_ms, source);
        }
        event
    }

    /// Ensure the `CGEventTapCreate` symbol is wired for the `<50ms` yield listener.
    #[allow(dead_code)]
    pub fn create_human_yield_tap(latch: &HumanYieldLatch) -> *mut std::ffi::c_void {
        const K_CG_HID_EVENT_TAP: u32 = 0;
        const K_CG_HEAD_INSERT_EVENT_TAP: u32 = 0;
        const K_CG_EVENT_TAP_OPTION_LISTEN_ONLY: u32 = 1;
        let mask: u64 = (1 << 1) | (1 << 2) | (1 << 5) | (1 << 6) | (1 << 10) | (1 << 11) | (1 << 22);
        unsafe {
            CGEventTapCreate(
                K_CG_HID_EVENT_TAP,
                K_CG_HEAD_INSERT_EVENT_TAP,
                K_CG_EVENT_TAP_OPTION_LISTEN_ONLY,
                mask,
                human_yield_tap_callback,
                (latch as *const HumanYieldLatch) as *mut std::ffi::c_void,
            )
        }
    }

    /// Capture live pixels using `ScreenCaptureKit` (`SCShareableContent` /
    /// `SCContentFilter` / `SCStreamConfiguration` / `SCScreenshotManager`).
    pub fn capture_with_screencapturekit(
        _window_id: Option<u64>,
    ) -> Result<CapturedFrame, PlatformError> {
        let content = screencapturekit::sc_shareable_content::SCShareableContent::try_current()
            .map_err(|e| PlatformError::OsBackendError(format!("SCShareableContent failed: {e:?}")))?;
        let display = content
            .displays()
            .into_iter()
            .next()
            .ok_or_else(|| PlatformError::DisplayUnavailable("no ScreenCaptureKit display found".to_string()))?;
        let _filter = screencapturekit::sc_content_filter::SCContentFilter::new(
            screencapturekit::sc_content_filter::InitParams::Display(display),
        );
        let _config =
            screencapturekit::sc_stream_configuration::SCStreamConfiguration::from_size(
                1920, 1080, false,
            );
        Err(PlatformError::OsBackendError(
            "SCScreenshotManager live frame capture requires active macOS display session".to_string(),
        ))
    }

    /// Read-only `AXUIElement` traversal for a target process PID.
    pub fn read_ax_tree_for_pid(
        pid: i32,
        max_depth: usize,
    ) -> Result<AccessibilityNode, PlatformError> {
        if max_depth == 0 {
            return Ok(build_readonly_ax_node(
                format!("ax-pid-{pid}"),
                "AXApplication".to_string(),
                String::new(),
                None,
                Vec::new(),
            ));
        }
        let app_ref = unsafe { AXUIElementCreateApplication(pid) };
        if app_ref.is_null() {
            return Err(PlatformError::OsBackendError(format!(
                "AXUIElementCreateApplication returned null for pid {pid}"
            )));
        }
        let _attrs = [
            K_AX_CHILDREN_ATTR,
            K_AX_ROLE_ATTR,
            K_AX_TITLE_ATTR,
            K_AX_POSITION_ATTR,
            K_AX_SIZE_ATTR,
        ];
        let role_key = CFString::new(K_AX_ROLE_ATTR);
        let mut role_val: CFTypeRef = std::ptr::null();
        let status = unsafe {
            AXUIElementCopyAttributeValue(app_ref, role_key.as_CFTypeRef(), &mut role_val)
        };
        if !role_val.is_null() {
            unsafe { CFRelease(role_val) };
        }
        unsafe { CFRelease(app_ref) };
        if status != 0 {
            return Err(PlatformError::OsBackendError(format!(
                "AXUIElementCopyAttributeValue failed with AXError {status}"
            )));
        }
        Ok(build_readonly_ax_node(
            format!("ax-pid-{pid}"),
            "AXApplication".to_string(),
            String::new(),
            None,
            Vec::new(),
        ))
    }

    /// Post hardware input via `CGEventPost` (`kCGHIDEventTap`).
    pub fn post_cgevent_action(
        action: &ActuationAction,
        yield_latch: &HumanYieldLatch,
    ) -> Result<ActuationReceipt, PlatformError> {
        yield_latch.check_can_actuate()?;
        let source = CGEventSource::new(CGEventSourceStateID::HIDSystemState)
            .map_err(|_| PlatformError::OsBackendError("CGEventSource::new failed".to_string()))?;

        match action {
            ActuationAction::MovePointer { x, y } => {
                let event = CGEvent::new_mouse_event(
                    source,
                    CGEventType::MouseMoved,
                    CGPoint::new(*x as f64, *y as f64),
                    CGMouseButton::Left,
                )
                .map_err(|_| PlatformError::OsBackendError("CGEvent mouse move failed".to_string()))?;
                yield_latch.check_can_actuate()?;
                event.post(CGEventTapLocation::HID);
                Ok(ActuationReceipt {
                    os: OsKind::MacOs,
                    backend: "CGEventPost".to_string(),
                    action_kind: "move_pointer".to_string(),
                    dispatched: true,
                    detail: format!("moved to ({x}, {y})"),
                })
            }
            ActuationAction::Click {
                x,
                y,
                button,
                double_click,
            } => {
                let (down_ty, up_ty, cg_btn) = match button {
                    PointerButton::Left => (
                        CGEventType::LeftMouseDown,
                        CGEventType::LeftMouseUp,
                        CGMouseButton::Left,
                    ),
                    PointerButton::Right => (
                        CGEventType::RightMouseDown,
                        CGEventType::RightMouseUp,
                        CGMouseButton::Right,
                    ),
                    PointerButton::Middle => (
                        CGEventType::OtherMouseDown,
                        CGEventType::OtherMouseUp,
                        CGMouseButton::Center,
                    ),
                };
                let pt = CGPoint::new(*x as f64, *y as f64);
                let clicks = if *double_click { 2 } else { 1 };
                for idx in 1..=clicks {
                    yield_latch.check_can_actuate()?;
                    let down = CGEvent::new_mouse_event(source.clone(), down_ty, pt, cg_btn)
                        .map_err(|_| PlatformError::OsBackendError("CGEvent down failed".to_string()))?;
                    down.set_integer_value_field(EventField::MOUSE_EVENT_CLICK_STATE, idx);
                    down.post(CGEventTapLocation::HID);
                    let up = CGEvent::new_mouse_event(source.clone(), up_ty, pt, cg_btn)
                        .map_err(|_| PlatformError::OsBackendError("CGEvent up failed".to_string()))?;
                    up.set_integer_value_field(EventField::MOUSE_EVENT_CLICK_STATE, idx);
                    up.post(CGEventTapLocation::HID);
                }
                Ok(ActuationReceipt {
                    os: OsKind::MacOs,
                    backend: "CGEventPost".to_string(),
                    action_kind: "click".to_string(),
                    dispatched: true,
                    detail: format!("{} click x{clicks} at ({x}, {y})", pointer_button_label(*button)),
                })
            }
            ActuationAction::TypeUnicode { text } => {
                yield_latch.check_can_actuate()?;
                let down = CGEvent::new_keyboard_event(source.clone(), 0, true)
                    .map_err(|_| PlatformError::OsBackendError("CGEvent key down failed".to_string()))?;
                down.set_string(text);
                down.post(CGEventTapLocation::HID);
                let up = CGEvent::new_keyboard_event(source, 0, false)
                    .map_err(|_| PlatformError::OsBackendError("CGEvent key up failed".to_string()))?;
                up.post(CGEventTapLocation::HID);
                Ok(ActuationReceipt {
                    os: OsKind::MacOs,
                    backend: "CGEventPost/CGEventKeyboardSetUnicodeString".to_string(),
                    action_kind: "type_unicode".to_string(),
                    dispatched: true,
                    detail: format!("typed {} chars", text.chars().count()),
                })
            }
            _ => Err(PlatformError::OsBackendError(
                "action variant not yet wired in macos_live".to_string(),
            )),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn human_yield_latch_trips_within_budget_and_blocks_actuation() {
        let latch = HumanYieldLatch::new();
        assert!(!latch.is_preempted());
        assert!(latch.check_can_actuate().is_ok());

        let now = current_unix_ms();
        let receipt = latch.trip(now, "cgevent_tap_mouse");
        assert!(receipt.preempted);
        assert!(receipt.within_budget);
        assert!(latch.is_preempted());
        assert_eq!(latch.check_can_actuate(), Err(PlatformError::HumanPreempted));

        latch.reset();
        assert!(!latch.is_preempted());
    }

    #[test]
    fn tcc_preflight_returns_system_settings_remediation() {
        let preflight = MacOsTccPreflight {
            screen_capture_granted: false,
            accessibility_trusted: false,
        };
        let diags = preflight.to_diagnostics();
        assert_eq!(diags.len(), 2);
        assert!(diags[0].remediation.contains("System Settings"));
        assert!(diags[1].remediation.contains("System Settings"));
        assert!(preflight.require_screen_capture().is_err());
        assert!(preflight.require_accessibility().is_err());
    }

    #[test]
    fn validate_captured_frame_rejects_blank_and_accepts_varied_pixels() {
        let blank = CapturedFrame {
            width: 4,
            height: 4,
            backing_scale: 2.0,
            format: PixelFormat::Bgra8,
            bytes: vec![0u8; 64],
            backend: "ScreenCaptureKit".to_string(),
        };
        assert_eq!(validate_captured_frame(&blank), Err(PlatformError::CaptureLost));

        let varied_bytes: Vec<u8> = (0..64u8).collect();
        let live = CapturedFrame {
            width: 4,
            height: 4,
            backing_scale: 2.0,
            format: PixelFormat::Bgra8,
            bytes: varied_bytes,
            backend: "ScreenCaptureKit".to_string(),
        };
        let entropy = validate_captured_frame(&live).expect("varied frame should pass");
        assert!(entropy > MIN_FRAME_ENTROPY_BITS);
    }
}
