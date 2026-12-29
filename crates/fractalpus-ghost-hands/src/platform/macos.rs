//! Cross-OS [`PlatformBackend`] adapter for macOS.
//!
//! Uses direct macOS framework links (`CoreFoundation`, `CoreGraphics`, and
//! `ApplicationServices`) when compiled on macOS, with honest TCC preflight
//! checks (`AXIsProcessTrusted`, `CGPreflightScreenCaptureAccess`), Retina
//! backing-scale normalization, and fail-closed errors on non-macOS hosts.

use crate::platform::backend::{
    AccessibilityNode, ActuationAction, ActuationReceipt, CapabilityProbe, CapabilityStatus,
    CapturedFrame, OsBackendDescriptor, OsKind, PermissionDiagnostic, PermissionState,
    PlatformBackend, WindowInfo,
};
use crate::platform::PlatformError;

pub const ACCESSIBILITY_REMEDIATION: &str =
    "System Settings -> Privacy & Security -> Accessibility -> enable your terminal / ghost-handsd binary";

pub const SCREEN_RECORDING_REMEDIATION: &str =
    "System Settings -> Privacy & Security -> Screen & System Audio Recording -> enable your terminal / ghost-handsd binary";

#[cfg(not(target_os = "macos"))]
const NON_MACOS_REASON: &str = "macOS host required for native macOS backend";

/// Snapshot of macOS TCC permission and Quartz display availability.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MacOsTccSnapshot {
    pub accessibility: PermissionState,
    pub screen_recording: PermissionState,
    pub display_server_available: bool,
}

fn capability_status(
    available: bool,
    backend_name: &str,
    reason: Option<String>,
) -> CapabilityStatus {
    CapabilityStatus {
        available,
        backend_name: backend_name.to_string(),
        reason,
    }
}

fn permission_reason(label: &str, state: PermissionState, remediation: &str) -> String {
    format!("{label} permission is {state:?}; remediate via: {remediation}")
}

/// Evaluates an honest [`CapabilityProbe`] for the macOS backend from a TCC snapshot.
pub fn evaluate_macos_probe(tcc: MacOsTccSnapshot, is_native_host: bool) -> CapabilityProbe {
    let host_os = OsKind::current();

    if !is_native_host {
        let reason = Some("macOS host required".to_string());
        return CapabilityProbe {
            os: OsKind::MacOs,
            host_os,
            is_native_host: false,
            ok: false,
            display_server: "unavailable_on_host".to_string(),
            window_enumeration: capability_status(
                false,
                "CGWindowListCopyWindowInfo",
                reason.clone(),
            ),
            accessibility_tree: capability_status(false, "AXUIElement", reason.clone()),
            frame_capture: capability_status(
                false,
                "ScreenCaptureKit/CGDisplayCreateImage",
                reason.clone(),
            ),
            pointer_actuation: capability_status(false, "CGEventPost", reason.clone()),
            keyboard_actuation: capability_status(
                false,
                "CGEventKeyboardSetUnicodeString",
                reason,
            ),
            permissions: vec![
                PermissionDiagnostic {
                    permission: "accessibility".to_string(),
                    state: PermissionState::UnavailableOnHost,
                    required_for: vec![
                        "accessibility_tree".to_string(),
                        "pointer_actuation".to_string(),
                        "keyboard_actuation".to_string(),
                    ],
                    remediation: ACCESSIBILITY_REMEDIATION.to_string(),
                },
                PermissionDiagnostic {
                    permission: "screen_recording".to_string(),
                    state: PermissionState::UnavailableOnHost,
                    required_for: vec![
                        "window_enumeration".to_string(),
                        "frame_capture".to_string(),
                    ],
                    remediation: SCREEN_RECORDING_REMEDIATION.to_string(),
                },
            ],
            diagnostics: vec!["macOS host required for native TCC and Quartz probes".to_string()],
            verification_note: "unit_verified: non-macOS host reports unavailable_on_host"
                .to_string(),
        };
    }

    let display_server = if tcc.display_server_available {
        "quartz_cg".to_string()
    } else {
        "unavailable".to_string()
    };

    let accessibility_granted = tcc.accessibility == PermissionState::Granted;
    let screen_recording_granted = tcc.screen_recording == PermissionState::Granted;

    let mut diagnostics = Vec::new();
    if !tcc.display_server_available {
        diagnostics.push(
            "Quartz display server unavailable (CGMainDisplayID returned 0 or no active display)"
                .to_string(),
        );
    }
    if !accessibility_granted {
        diagnostics.push(permission_reason(
            "accessibility",
            tcc.accessibility,
            ACCESSIBILITY_REMEDIATION,
        ));
    }
    if !screen_recording_granted {
        diagnostics.push(permission_reason(
            "screen_recording",
            tcc.screen_recording,
            SCREEN_RECORDING_REMEDIATION,
        ));
    }

    let screen_cap_reason = if !tcc.display_server_available {
        Some("Quartz display server unavailable".to_string())
    } else if !screen_recording_granted {
        Some(permission_reason(
            "screen_recording",
            tcc.screen_recording,
            SCREEN_RECORDING_REMEDIATION,
        ))
    } else {
        None
    };

    let ax_cap_reason = if !tcc.display_server_available {
        Some("Quartz display server unavailable".to_string())
    } else if !accessibility_granted {
        Some(permission_reason(
            "accessibility",
            tcc.accessibility,
            ACCESSIBILITY_REMEDIATION,
        ))
    } else {
        None
    };

    let window_enumeration = capability_status(
        tcc.display_server_available && screen_recording_granted,
        "CGWindowListCopyWindowInfo",
        screen_cap_reason.clone(),
    );
    let accessibility_tree = capability_status(
        tcc.display_server_available && accessibility_granted,
        "AXUIElement",
        ax_cap_reason.clone(),
    );
    let frame_capture = capability_status(
        tcc.display_server_available && screen_recording_granted,
        "ScreenCaptureKit/CGDisplayCreateImage",
        screen_cap_reason,
    );
    let pointer_actuation = capability_status(
        tcc.display_server_available && accessibility_granted,
        "CGEventPost",
        ax_cap_reason.clone(),
    );
    let keyboard_actuation = capability_status(
        tcc.display_server_available && accessibility_granted,
        "CGEventKeyboardSetUnicodeString",
        ax_cap_reason,
    );

    let all_caps = window_enumeration.available
        && accessibility_tree.available
        && frame_capture.available
        && pointer_actuation.available
        && keyboard_actuation.available;
    let ok =
        is_native_host && tcc.display_server_available && accessibility_granted && screen_recording_granted && all_caps;

    let verification_note = if ok {
        "live_probe: macOS Quartz display and TCC permissions granted".to_string()
    } else {
        "live_probe: macOS backend failing closed due to missing display server or TCC permission"
            .to_string()
    };

    CapabilityProbe {
        os: OsKind::MacOs,
        host_os,
        is_native_host: true,
        ok,
        display_server,
        window_enumeration,
        accessibility_tree,
        frame_capture,
        pointer_actuation,
        keyboard_actuation,
        permissions: vec![
            PermissionDiagnostic {
                permission: "accessibility".to_string(),
                state: tcc.accessibility,
                required_for: vec![
                    "accessibility_tree".to_string(),
                    "pointer_actuation".to_string(),
                    "keyboard_actuation".to_string(),
                ],
                remediation: ACCESSIBILITY_REMEDIATION.to_string(),
            },
            PermissionDiagnostic {
                permission: "screen_recording".to_string(),
                state: tcc.screen_recording,
                required_for: vec![
                    "window_enumeration".to_string(),
                    "frame_capture".to_string(),
                ],
                remediation: SCREEN_RECORDING_REMEDIATION.to_string(),
            },
        ],
        diagnostics,
        verification_note,
    }
}

/// Converts backing-pixel coordinates `(x, y)` into logical Quartz points using `backing_scale`.
pub fn normalize_retina_point(x: i32, y: i32, backing_scale: f64) -> Result<(f64, f64), PlatformError> {
    if !backing_scale.is_finite() || backing_scale <= 0.0 {
        return Err(PlatformError::OsBackendError(format!(
            "invalid Retina backing_scale {backing_scale}: expected finite value > 0.0"
        )));
    }
    Ok(((x as f64) / backing_scale, (y as f64) / backing_scale))
}

/// Maps a human-readable key name to a standard US ANSI macOS virtual keycode.
pub fn macos_virtual_keycode(key: &str) -> Option<u16> {
    let lower = key.trim().to_ascii_lowercase();
    let code = match lower.as_str() {
        // Letters (US ANSI)
        "a" => 0x00,
        "s" => 0x01,
        "d" => 0x02,
        "f" => 0x03,
        "h" => 0x04,
        "g" => 0x05,
        "z" => 0x06,
        "x" => 0x07,
        "c" => 0x08,
        "v" => 0x09,
        "b" => 0x0B,
        "q" => 0x0C,
        "w" => 0x0D,
        "e" => 0x0E,
        "r" => 0x0F,
        "y" => 0x10,
        "t" => 0x11,
        "o" => 0x1F,
        "u" => 0x20,
        "i" => 0x22,
        "p" => 0x23,
        "l" => 0x25,
        "j" => 0x26,
        "k" => 0x28,
        "n" => 0x2D,
        "m" => 0x2E,
        // Digits
        "1" => 0x12,
        "2" => 0x13,
        "3" => 0x14,
        "4" => 0x15,
        "6" => 0x16,
        "5" => 0x17,
        "9" => 0x19,
        "7" => 0x1A,
        "8" => 0x1C,
        "0" => 0x1D,
        // Navigation and control
        "return" | "enter" => 0x24,
        "tab" => 0x30,
        "space" => 0x31,
        "delete" | "backspace" => 0x33,
        "escape" | "esc" => 0x35,
        "forwarddelete" => 0x75,
        "left" => 0x7B,
        "right" => 0x7C,
        "down" => 0x7D,
        "up" => 0x7E,
        "home" => 0x73,
        "end" => 0x77,
        "pageup" => 0x74,
        "pagedown" => 0x79,
        // Function keys
        "f1" => 0x7A,
        "f2" => 0x78,
        "f3" => 0x63,
        "f4" => 0x76,
        "f5" => 0x60,
        "f6" => 0x61,
        "f7" => 0x62,
        "f8" => 0x64,
        "f9" => 0x65,
        "f10" => 0x6D,
        "f11" => 0x67,
        "f12" => 0x6F,
        // Common punctuation
        "-" | "minus" => 0x1B,
        "=" | "equal" => 0x18,
        "[" => 0x21,
        "]" => 0x1E,
        "\\" => 0x2A,
        ";" => 0x29,
        "'" => 0x27,
        "," => 0x2B,
        "." => 0x2F,
        "/" => 0x2C,
        "`" => 0x32,
        _ => return None,
    };
    Some(code)
}

/// Converts modifier names to `CGEventFlags` bitmasks, failing closed on unknown modifiers.
pub fn macos_modifier_flags(modifiers: &[String]) -> Result<u64, PlatformError> {
    const K_CG_EVENT_FLAG_MASK_SHIFT: u64 = 0x0002_0000;
    const K_CG_EVENT_FLAG_MASK_CONTROL: u64 = 0x0004_0000;
    const K_CG_EVENT_FLAG_MASK_ALTERNATE: u64 = 0x0008_0000;
    const K_CG_EVENT_FLAG_MASK_COMMAND: u64 = 0x0010_0000;
    const K_CG_EVENT_FLAG_MASK_SECONDARY_FN: u64 = 0x0080_0000;

    let mut flags = 0u64;
    for raw in modifiers {
        let lower = raw.trim().to_ascii_lowercase();
        let bit = match lower.as_str() {
            "cmd" | "command" | "meta" | "super" => K_CG_EVENT_FLAG_MASK_COMMAND,
            "shift" => K_CG_EVENT_FLAG_MASK_SHIFT,
            "alt" | "option" | "opt" => K_CG_EVENT_FLAG_MASK_ALTERNATE,
            "ctrl" | "control" => K_CG_EVENT_FLAG_MASK_CONTROL,
            "fn" | "function" => K_CG_EVENT_FLAG_MASK_SECONDARY_FN,
            _ => {
                return Err(PlatformError::OsBackendError(format!(
                    "unknown macOS modifier: {raw}"
                )));
            }
        };
        flags |= bit;
    }
    Ok(flags)
}

/// Parses `(width, height)` from a PNG IHDR header, validating PNG signature and chunk structure.
pub fn parse_png_dimensions(bytes: &[u8]) -> Option<(u32, u32)> {
    const PNG_SIGNATURE: &[u8; 8] = b"\x89PNG\r\n\x1a\n";
    if bytes.len() < 24 {
        return None;
    }
    if &bytes[0..8] != PNG_SIGNATURE {
        return None;
    }
    let ihdr_len = u32::from_be_bytes([bytes[8], bytes[9], bytes[10], bytes[11]]);
    if ihdr_len != 13 || &bytes[12..16] != b"IHDR" {
        return None;
    }
    let width = u32::from_be_bytes([bytes[16], bytes[17], bytes[18], bytes[19]]);
    let height = u32::from_be_bytes([bytes[20], bytes[21], bytes[22], bytes[23]]);
    if width == 0 || height == 0 {
        return None;
    }
    Some((width, height))
}

#[derive(Default, Debug, Clone, Copy)]
pub struct MacOsPlatformBackend;

impl MacOsPlatformBackend {
    pub fn new() -> Self {
        Self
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
            display_name: "macOS (CGEvent / AXUIElement / ScreenCaptureKit)".to_string(),
            actuation_stack: vec![
                "CGEventPost".to_string(),
                "CGEventKeyboardSetUnicodeString".to_string(),
            ],
            accessibility_stack: vec![
                "AXUIElement".to_string(),
                "AXIsProcessTrusted".to_string(),
            ],
            capture_stack: vec![
                "ScreenCaptureKit".to_string(),
                "CGDisplayCreateImage".to_string(),
            ],
            isolation_stack: vec!["macOS Spaces".to_string()],
            required_permissions: vec![
                "accessibility".to_string(),
                "screen_recording".to_string(),
            ],
            fail_closed: true,
            implemented: true,
            probe: self.probe_capabilities(),
        }
    }

    fn probe_capabilities(&self) -> CapabilityProbe {
        #[cfg(target_os = "macos")]
        {
            let snapshot = native::probe_macos_tcc();
            evaluate_macos_probe(snapshot, true)
        }

        #[cfg(not(target_os = "macos"))]
        {
            evaluate_macos_probe(
                MacOsTccSnapshot {
                    accessibility: PermissionState::UnavailableOnHost,
                    screen_recording: PermissionState::UnavailableOnHost,
                    display_server_available: false,
                },
                false,
            )
        }
    }

    fn enumerate_windows(&self) -> Result<Vec<WindowInfo>, PlatformError> {
        #[cfg(target_os = "macos")]
        {
            native::enumerate_windows()
        }

        #[cfg(not(target_os = "macos"))]
        {
            Err(PlatformError::BackendUnavailable(NON_MACOS_REASON))
        }
    }

    fn inspect_accessibility_tree(
        &self,
        window_id: u64,
        max_depth: usize,
    ) -> Result<AccessibilityNode, PlatformError> {
        #[cfg(target_os = "macos")]
        {
            native::inspect_accessibility_tree(window_id, max_depth)
        }

        #[cfg(not(target_os = "macos"))]
        {
            let _ = (window_id, max_depth);
            Err(PlatformError::BackendUnavailable(NON_MACOS_REASON))
        }
    }

    fn capture_frame(&self, window_id: Option<u64>) -> Result<CapturedFrame, PlatformError> {
        #[cfg(target_os = "macos")]
        {
            native::capture_frame(window_id)
        }

        #[cfg(not(target_os = "macos"))]
        {
            let _ = window_id;
            Err(PlatformError::BackendUnavailable(NON_MACOS_REASON))
        }
    }

    fn actuate(&self, action: &ActuationAction) -> Result<ActuationReceipt, PlatformError> {
        #[cfg(target_os = "macos")]
        {
            native::actuate(action)
        }

        #[cfg(not(target_os = "macos"))]
        {
            let _ = action;
            Err(PlatformError::BackendUnavailable(NON_MACOS_REASON))
        }
    }
}

#[cfg(target_os = "macos")]
mod native {
    use super::*;
    use crate::platform::backend::{PixelFormat, PointerButton, WindowBounds};
    use std::ffi::{c_char, c_void, CString};
    use std::path::PathBuf;
    use std::process::Command;
    use std::ptr;
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::time::{SystemTime, UNIX_EPOCH};

    type CFTypeRef = *const c_void;
    type CFIndex = isize;
    type CGDirectDisplayID = u32;
    type CGWindowID = u32;
    type CGWindowListOption = u32;
    type CGEventRef = *const c_void;
    type CGEventSourceRef = *const c_void;
    type CGEventType = u32;
    type CGMouseButton = u32;
    type CGEventTapLocation = u32;
    type CGScrollEventUnit = u32;
    type CGEventField = u32;
    type AXUIElementRef = *const c_void;
    type AXError = i32;

    const K_CF_STRING_ENCODING_UTF8: u32 = 0x0800_0100;
    const K_CF_NUMBER_SINT32_TYPE: i32 = 3;
    const K_CF_NUMBER_SINT64_TYPE: i32 = 4;

    const K_CG_WINDOW_LIST_OPTION_ON_SCREEN_ONLY: CGWindowListOption = 1 << 0;
    const K_CG_WINDOW_LIST_OPTION_INCLUDING_WINDOW: CGWindowListOption = 1 << 3;
    const K_CG_WINDOW_LIST_EXCLUDE_DESKTOP_ELEMENTS: CGWindowListOption = 1 << 4;
    const K_CG_NULL_WINDOW_ID: CGWindowID = 0;

    const K_CG_HID_EVENT_TAP: CGEventTapLocation = 0;
    const K_CG_SCROLL_EVENT_UNIT_PIXEL: CGScrollEventUnit = 0;
    const K_CG_MOUSE_EVENT_CLICK_STATE: CGEventField = 1;

    const K_CG_EVENT_LEFT_MOUSE_DOWN: CGEventType = 1;
    const K_CG_EVENT_LEFT_MOUSE_UP: CGEventType = 2;
    const K_CG_EVENT_RIGHT_MOUSE_DOWN: CGEventType = 3;
    const K_CG_EVENT_RIGHT_MOUSE_UP: CGEventType = 4;
    const K_CG_EVENT_MOUSE_MOVED: CGEventType = 5;
    const K_CG_EVENT_LEFT_MOUSE_DRAGGED: CGEventType = 6;
    const K_CG_EVENT_RIGHT_MOUSE_DRAGGED: CGEventType = 7;
    const K_CG_EVENT_OTHER_MOUSE_DOWN: CGEventType = 25;
    const K_CG_EVENT_OTHER_MOUSE_UP: CGEventType = 26;
    const K_CG_EVENT_OTHER_MOUSE_DRAGGED: CGEventType = 27;

    const K_CG_MOUSE_BUTTON_LEFT: CGMouseButton = 0;
    const K_CG_MOUSE_BUTTON_RIGHT: CGMouseButton = 1;
    const K_CG_MOUSE_BUTTON_CENTER: CGMouseButton = 2;

    const K_AX_ERROR_SUCCESS: AXError = 0;

    static TEMP_COUNTER: AtomicU64 = AtomicU64::new(0);

    #[repr(C)]
    #[derive(Clone, Copy, Debug, Default)]
    struct CGPoint {
        x: f64,
        y: f64,
    }

    #[repr(C)]
    #[derive(Clone, Copy, Debug, Default)]
    struct CGSize {
        width: f64,
        height: f64,
    }

    #[repr(C)]
    #[derive(Clone, Copy, Debug, Default)]
    struct CGRect {
        origin: CGPoint,
        size: CGSize,
    }

    /// RAII wrapper that releases a retained CoreFoundation object on drop.
    struct CfRef(CFTypeRef);

    impl CfRef {
        fn new(ptr: CFTypeRef) -> Option<Self> {
            if ptr.is_null() {
                None
            } else {
                Some(Self(ptr))
            }
        }

        fn as_ptr(&self) -> CFTypeRef {
            self.0
        }
    }

    impl Drop for CfRef {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe {
                    CFRelease(self.0);
                }
            }
        }
    }

    /// RAII guard that removes a temporary capture file on drop.
    struct TempFileGuard(PathBuf);

    impl Drop for TempFileGuard {
        fn drop(&mut self) {
            let _ = std::fs::remove_file(&self.0);
        }
    }

    #[link(name = "CoreFoundation", kind = "framework")]
    extern "C" {
        fn CFRelease(cf: CFTypeRef);
        fn CFArrayGetCount(the_array: CFTypeRef) -> CFIndex;
        fn CFArrayGetValueAtIndex(the_array: CFTypeRef, idx: CFIndex) -> CFTypeRef;
        fn CFDictionaryGetValue(the_dict: CFTypeRef, key: CFTypeRef) -> CFTypeRef;
        fn CFNumberGetValue(number: CFTypeRef, the_type: i32, value_ptr: *mut c_void) -> bool;
        fn CFBooleanGetValue(boolean: CFTypeRef) -> bool;
        fn CFStringCreateWithCString(
            alloc: CFTypeRef,
            c_str: *const c_char,
            encoding: u32,
        ) -> CFTypeRef;
        fn CFStringGetLength(the_string: CFTypeRef) -> CFIndex;
        fn CFStringGetMaximumSizeForEncoding(length: CFIndex, encoding: u32) -> CFIndex;
        fn CFStringGetCString(
            the_string: CFTypeRef,
            buffer: *mut c_char,
            buffer_size: CFIndex,
            encoding: u32,
        ) -> bool;
        fn CFDataGetLength(the_data: CFTypeRef) -> CFIndex;
        fn CFDataGetBytePtr(the_data: CFTypeRef) -> *const u8;
        fn CFGetTypeID(cf: CFTypeRef) -> usize;
        fn CFStringGetTypeID() -> usize;
        fn CFBooleanGetTypeID() -> usize;
        fn CFArrayGetTypeID() -> usize;
    }

    #[link(name = "CoreGraphics", kind = "framework")]
    extern "C" {
        fn CGMainDisplayID() -> CGDirectDisplayID;
        fn CGPreflightScreenCaptureAccess() -> bool;
        fn CGDisplayCopyDisplayMode(display: CGDirectDisplayID) -> CFTypeRef;
        fn CGDisplayModeGetPixelWidth(mode: CFTypeRef) -> usize;
        fn CGDisplayModeGetWidth(mode: CFTypeRef) -> usize;
        fn CGDisplayModeRelease(mode: CFTypeRef);
        fn CGDisplayPixelsWide(display: CGDirectDisplayID) -> usize;
        fn CGWindowListCopyWindowInfo(
            option: CGWindowListOption,
            relative_to_window: CGWindowID,
        ) -> CFTypeRef;
        fn CGRectMakeWithDictionaryRepresentation(dict: CFTypeRef, rect: *mut CGRect) -> bool;
        fn CGDisplayCreateImage(display_id: CGDirectDisplayID) -> CFTypeRef;
        fn CGImageGetWidth(image: CFTypeRef) -> usize;
        fn CGImageGetHeight(image: CFTypeRef) -> usize;
        fn CGImageGetBytesPerRow(image: CFTypeRef) -> usize;
        fn CGImageGetDataProvider(image: CFTypeRef) -> CFTypeRef;
        fn CGDataProviderCopyData(provider: CFTypeRef) -> CFTypeRef;
        fn CGEventCreateMouseEvent(
            source: CGEventSourceRef,
            mouse_type: CGEventType,
            mouse_cursor_position: CGPoint,
            mouse_button: CGMouseButton,
        ) -> CGEventRef;
        fn CGEventCreateKeyboardEvent(
            source: CGEventSourceRef,
            virtual_key: u16,
            key_down: bool,
        ) -> CGEventRef;
        fn CGEventKeyboardSetUnicodeString(
            event: CGEventRef,
            string_length: usize,
            unicode_string: *const u16,
        );
        fn CGEventCreateScrollWheelEvent(
            source: CGEventSourceRef,
            units: CGScrollEventUnit,
            wheel_count: u32,
            wheel1: i32,
            ...
        ) -> CGEventRef;
        fn CGEventSetFlags(event: CGEventRef, flags: u64);
        fn CGEventSetIntegerValueField(event: CGEventRef, field: CGEventField, value: i64);
        fn CGEventPost(tap: CGEventTapLocation, event: CGEventRef);
    }

    #[link(name = "ApplicationServices", kind = "framework")]
    extern "C" {
        fn AXIsProcessTrusted() -> bool;
        fn AXUIElementCreateApplication(pid: i32) -> AXUIElementRef;
        fn AXUIElementCopyAttributeValue(
            element: AXUIElementRef,
            attribute: CFTypeRef,
            value: *mut CFTypeRef,
        ) -> AXError;
    }

    fn cf_string(value: &str) -> Option<CfRef> {
        let cstr = CString::new(value).ok()?;
        let raw = unsafe {
            CFStringCreateWithCString(ptr::null(), cstr.as_ptr(), K_CF_STRING_ENCODING_UTF8)
        };
        CfRef::new(raw)
    }

    fn cf_string_to_rust(cf: CFTypeRef) -> Option<String> {
        if cf.is_null() {
            return None;
        }
        unsafe {
            if CFGetTypeID(cf) != CFStringGetTypeID() {
                return None;
            }
            let len = CFStringGetLength(cf);
            let max_size = CFStringGetMaximumSizeForEncoding(len, K_CF_STRING_ENCODING_UTF8) + 1;
            if max_size <= 0 {
                return Some(String::new());
            }
            let mut buf = vec![0u8; max_size as usize];
            if CFStringGetCString(
                cf,
                buf.as_mut_ptr() as *mut c_char,
                max_size,
                K_CF_STRING_ENCODING_UTF8,
            ) {
                let nul_pos = buf.iter().position(|&b| b == 0).unwrap_or(buf.len());
                Some(String::from_utf8_lossy(&buf[..nul_pos]).into_owned())
            } else {
                None
            }
        }
    }

    fn dict_get(dict: CFTypeRef, key: &str) -> CFTypeRef {
        let Some(cf_key) = cf_string(key) else {
            return ptr::null();
        };
        unsafe { CFDictionaryGetValue(dict, cf_key.as_ptr()) }
    }

    fn dict_get_i64(dict: CFTypeRef, key: &str) -> Option<i64> {
        let val = dict_get(dict, key);
        if val.is_null() {
            return None;
        }
        let mut out: i64 = 0;
        let ok = unsafe {
            CFNumberGetValue(
                val,
                K_CF_NUMBER_SINT64_TYPE,
                (&mut out as *mut i64).cast::<c_void>(),
            )
        };
        if ok {
            Some(out)
        } else {
            None
        }
    }

    fn dict_get_i32(dict: CFTypeRef, key: &str) -> Option<i32> {
        let val = dict_get(dict, key);
        if val.is_null() {
            return None;
        }
        let mut out: i32 = 0;
        let ok = unsafe {
            CFNumberGetValue(
                val,
                K_CF_NUMBER_SINT32_TYPE,
                (&mut out as *mut i32).cast::<c_void>(),
            )
        };
        if ok {
            Some(out)
        } else {
            None
        }
    }

    fn dict_get_bool(dict: CFTypeRef, key: &str) -> Option<bool> {
        let val = dict_get(dict, key);
        if val.is_null() {
            return None;
        }
        unsafe {
            if CFGetTypeID(val) == CFBooleanGetTypeID() {
                Some(CFBooleanGetValue(val))
            } else {
                None
            }
        }
    }

    fn dict_get_string(dict: CFTypeRef, key: &str) -> Option<String> {
        cf_string_to_rust(dict_get(dict, key))
    }

    fn dict_get_bounds(dict: CFTypeRef, key: &str) -> WindowBounds {
        let val = dict_get(dict, key);
        let mut rect = CGRect::default();
        if !val.is_null() && unsafe { CGRectMakeWithDictionaryRepresentation(val, &mut rect) } {
            WindowBounds {
                x: rect.origin.x.round() as i32,
                y: rect.origin.y.round() as i32,
                width: rect.size.width.max(0.0).round() as u32,
                height: rect.size.height.max(0.0).round() as u32,
            }
        } else {
            WindowBounds {
                x: 0,
                y: 0,
                width: 0,
                height: 0,
            }
        }
    }

    pub fn probe_macos_tcc() -> MacOsTccSnapshot {
        let accessibility = if unsafe { AXIsProcessTrusted() } {
            PermissionState::Granted
        } else {
            PermissionState::Denied
        };
        let screen_recording = if unsafe { CGPreflightScreenCaptureAccess() } {
            PermissionState::Granted
        } else {
            PermissionState::Denied
        };
        let display_server_available = unsafe { CGMainDisplayID() != 0 };

        MacOsTccSnapshot {
            accessibility,
            screen_recording,
            display_server_available,
        }
    }

    pub fn query_display_backing_scale(display_id: CGDirectDisplayID) -> f64 {
        if display_id == 0 {
            return 1.0;
        }
        let mode = unsafe { CGDisplayCopyDisplayMode(display_id) };
        if !mode.is_null() {
            let pixel_w = unsafe { CGDisplayModeGetPixelWidth(mode) } as f64;
            let logical_w = unsafe { CGDisplayModeGetWidth(mode) } as f64;
            unsafe { CGDisplayModeRelease(mode) };
            if logical_w > 0.0 && pixel_w > 0.0 {
                let scale = pixel_w / logical_w;
                if scale.is_finite() && scale > 0.0 {
                    return scale;
                }
            }
        }
        let fallback_px = unsafe { CGDisplayPixelsWide(display_id) };
        if fallback_px == 0 {
            1.0
        } else {
            1.0
        }
    }

    fn require_accessibility() -> Result<(), PlatformError> {
        if unsafe { AXIsProcessTrusted() } {
            Ok(())
        } else {
            Err(PlatformError::PermissionRequired {
                permission: "accessibility",
                remediation: ACCESSIBILITY_REMEDIATION.to_string(),
            })
        }
    }

    fn require_screen_recording() -> Result<(), PlatformError> {
        if unsafe { CGPreflightScreenCaptureAccess() } {
            Ok(())
        } else {
            Err(PlatformError::PermissionRequired {
                permission: "screen_recording",
                remediation: SCREEN_RECORDING_REMEDIATION.to_string(),
            })
        }
    }

    fn ensure_main_display() -> Result<CGDirectDisplayID, PlatformError> {
        let display_id = unsafe { CGMainDisplayID() };
        if display_id == 0 {
            Err(PlatformError::DisplayUnavailable(
                "CGMainDisplayID returned 0 (no active Quartz display)".to_string(),
            ))
        } else {
            Ok(display_id)
        }
    }

    pub fn enumerate_windows() -> Result<Vec<WindowInfo>, PlatformError> {
        require_screen_recording()?;
        let display_id = ensure_main_display()?;
        let backing_scale = query_display_backing_scale(display_id);

        let options =
            K_CG_WINDOW_LIST_OPTION_ON_SCREEN_ONLY | K_CG_WINDOW_LIST_EXCLUDE_DESKTOP_ELEMENTS;
        let raw_list = unsafe { CGWindowListCopyWindowInfo(options, K_CG_NULL_WINDOW_ID) };
        let list = CfRef::new(raw_list).ok_or_else(|| {
            PlatformError::OsBackendError("CGWindowListCopyWindowInfo returned null".to_string())
        })?;

        let count = unsafe { CFArrayGetCount(list.as_ptr()) };
        let mut windows = Vec::with_capacity(count.max(0) as usize);

        for idx in 0..count {
            let entry = unsafe { CFArrayGetValueAtIndex(list.as_ptr(), idx) };
            if entry.is_null() {
                continue;
            }
            let window_id = dict_get_i64(entry, "kCGWindowNumber").unwrap_or(0) as u64;
            let title = dict_get_string(entry, "kCGWindowName").unwrap_or_default();
            let app_name = dict_get_string(entry, "kCGWindowOwnerName").unwrap_or_default();
            let pid = dict_get_i32(entry, "kCGWindowOwnerPID").unwrap_or(0) as u32;
            let bounds = dict_get_bounds(entry, "kCGWindowBounds");
            let is_visible = dict_get_bool(entry, "kCGWindowIsOnscreen").unwrap_or(true);

            windows.push(WindowInfo {
                window_id,
                title,
                app_name,
                pid,
                bounds,
                is_visible,
                is_focused: false,
                backing_scale,
            });
        }

        Ok(windows)
    }

    fn lookup_window_pid(window_id: u64) -> Result<i32, PlatformError> {
        let raw_list = unsafe {
            CGWindowListCopyWindowInfo(K_CG_WINDOW_LIST_OPTION_INCLUDING_WINDOW, window_id as u32)
        };
        let list = CfRef::new(raw_list).ok_or_else(|| {
            PlatformError::OsBackendError(format!(
                "CGWindowListCopyWindowInfo returned null for window_id {window_id}"
            ))
        })?;

        let count = unsafe { CFArrayGetCount(list.as_ptr()) };
        for idx in 0..count {
            let entry = unsafe { CFArrayGetValueAtIndex(list.as_ptr(), idx) };
            if entry.is_null() {
                continue;
            }
            if let Some(pid) = dict_get_i32(entry, "kCGWindowOwnerPID") {
                if pid > 0 {
                    return Ok(pid);
                }
            }
        }

        Err(PlatformError::OsBackendError(format!(
            "owning PID not found for window_id {window_id}"
        )))
    }

    fn ax_copy_attr(element: AXUIElementRef, attr: &str) -> Option<CfRef> {
        let attr_name = cf_string(attr)?;
        let mut out: CFTypeRef = ptr::null();
        let err = unsafe { AXUIElementCopyAttributeValue(element, attr_name.as_ptr(), &mut out) };
        if err == K_AX_ERROR_SUCCESS {
            CfRef::new(out)
        } else {
            None
        }
    }

    fn ax_attr_string(element: AXUIElementRef, attr: &str) -> Option<String> {
        let val = ax_copy_attr(element, attr)?;
        cf_string_to_rust(val.as_ptr())
    }

    fn ax_attr_bool(element: AXUIElementRef, attr: &str) -> Option<bool> {
        let val = ax_copy_attr(element, attr)?;
        unsafe {
            if CFGetTypeID(val.as_ptr()) == CFBooleanGetTypeID() {
                Some(CFBooleanGetValue(val.as_ptr()))
            } else {
                None
            }
        }
    }

    fn build_ax_node(
        element: AXUIElementRef,
        path: &str,
        depth: usize,
        max_depth: usize,
    ) -> AccessibilityNode {
        let role = ax_attr_string(element, "AXRole").unwrap_or_else(|| "AXUnknown".to_string());
        let name = ax_attr_string(element, "AXTitle")
            .or_else(|| ax_attr_string(element, "AXDescription"))
            .unwrap_or_default();
        let value = ax_attr_string(element, "AXValue");
        let enabled = ax_attr_bool(element, "AXEnabled").unwrap_or(true);
        let focused = ax_attr_bool(element, "AXFocused").unwrap_or(false);

        let mut children = Vec::new();
        if depth < max_depth {
            if let Some(children_ref) = ax_copy_attr(element, "AXChildren") {
                let is_array =
                    unsafe { CFGetTypeID(children_ref.as_ptr()) == CFArrayGetTypeID() };
                if is_array {
                    let count = unsafe { CFArrayGetCount(children_ref.as_ptr()) };
                    for idx in 0..count {
                        let child = unsafe { CFArrayGetValueAtIndex(children_ref.as_ptr(), idx) };
                        if !child.is_null() {
                            let child_path = format!("{path}.{idx}");
                            children.push(build_ax_node(child, &child_path, depth + 1, max_depth));
                        }
                    }
                }
            }
        }

        AccessibilityNode {
            node_id: path.to_string(),
            role,
            name,
            value,
            bounds: None,
            enabled,
            focused,
            children,
        }
    }

    pub fn inspect_accessibility_tree(
        window_id: u64,
        max_depth: usize,
    ) -> Result<AccessibilityNode, PlatformError> {
        require_accessibility()?;
        let pid = lookup_window_pid(window_id)?;
        let app_ref = CfRef::new(unsafe { AXUIElementCreateApplication(pid) }).ok_or_else(|| {
            PlatformError::OsBackendError(format!(
                "AXUIElementCreateApplication returned null for pid {pid}"
            ))
        })?;
        let root_path = format!("macos:win:{window_id}:pid:{pid}");
        Ok(build_ax_node(app_ref.as_ptr(), &root_path, 0, max_depth))
    }

    fn capture_via_screencapture(
        window_id: Option<u64>,
        backing_scale: f64,
    ) -> Result<CapturedFrame, PlatformError> {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let seq = TEMP_COUNTER.fetch_add(1, Ordering::Relaxed);
        let temp_path = std::env::temp_dir().join(format!(
            "fractalpus-ghost-hands-cap-{}-{nanos}-{seq}.png",
            std::process::id()
        ));
        let _guard = TempFileGuard(temp_path.clone());

        let mut cmd = Command::new("screencapture");
        cmd.arg("-x").arg("-t").arg("png").arg("-o");
        if let Some(wid) = window_id {
            cmd.arg("-l").arg(wid.to_string());
        }
        cmd.arg(&temp_path);

        let output = cmd.output().map_err(|e| {
            PlatformError::OsBackendError(format!("failed to execute screencapture: {e}"))
        })?;
        if !output.status.success() {
            let stderr = String::from_utf8_lossy(&output.stderr);
            return Err(PlatformError::OsBackendError(format!(
                "screencapture failed (status {}): {}",
                output.status,
                stderr.trim()
            )));
        }

        let bytes = std::fs::read(&temp_path).map_err(|e| {
            PlatformError::OsBackendError(format!("failed to read captured PNG: {e}"))
        })?;
        if bytes.is_empty() {
            return Err(PlatformError::OsBackendError(
                "screencapture produced empty PNG payload".to_string(),
            ));
        }
        let (width, height) = parse_png_dimensions(&bytes).ok_or_else(|| {
            PlatformError::OsBackendError(
                "screencapture output is not a valid PNG with non-zero IHDR dimensions".to_string(),
            )
        })?;

        Ok(CapturedFrame {
            width,
            height,
            backing_scale,
            format: PixelFormat::Png,
            bytes,
            backend: "screencapture_png".to_string(),
        })
    }

    fn capture_via_cg_display_image(
        display_id: CGDirectDisplayID,
        backing_scale: f64,
    ) -> Result<CapturedFrame, PlatformError> {
        let image = CfRef::new(unsafe { CGDisplayCreateImage(display_id) }).ok_or_else(|| {
            PlatformError::OsBackendError("CGDisplayCreateImage returned null".to_string())
        })?;

        let width = unsafe { CGImageGetWidth(image.as_ptr()) } as u32;
        let height = unsafe { CGImageGetHeight(image.as_ptr()) } as u32;
        let _bytes_per_row = unsafe { CGImageGetBytesPerRow(image.as_ptr()) };
        if width == 0 || height == 0 {
            return Err(PlatformError::OsBackendError(
                "CGDisplayCreateImage returned zero-dimension image".to_string(),
            ));
        }

        let provider = unsafe { CGImageGetDataProvider(image.as_ptr()) };
        if provider.is_null() {
            return Err(PlatformError::OsBackendError(
                "CGImageGetDataProvider returned null".to_string(),
            ));
        }
        let data = CfRef::new(unsafe { CGDataProviderCopyData(provider) }).ok_or_else(|| {
            PlatformError::OsBackendError("CGDataProviderCopyData returned null".to_string())
        })?;

        let len = unsafe { CFDataGetLength(data.as_ptr()) };
        let ptr = unsafe { CFDataGetBytePtr(data.as_ptr()) };
        if ptr.is_null() || len <= 0 {
            return Err(PlatformError::OsBackendError(
                "CGDataProviderCopyData produced empty pixel buffer".to_string(),
            ));
        }
        let bytes = unsafe { std::slice::from_raw_parts(ptr, len as usize) }.to_vec();

        Ok(CapturedFrame {
            width,
            height,
            backing_scale,
            format: PixelFormat::Bgra8,
            bytes,
            backend: "CGDisplayCreateImage".to_string(),
        })
    }

    pub fn capture_frame(window_id: Option<u64>) -> Result<CapturedFrame, PlatformError> {
        require_screen_recording()?;
        let display_id = ensure_main_display()?;
        let backing_scale = query_display_backing_scale(display_id);

        match capture_via_screencapture(window_id, backing_scale) {
            Ok(frame) => Ok(frame),
            Err(sc_err) if window_id.is_none() => capture_via_cg_display_image(display_id, backing_scale)
                .map_err(|cg_err| {
                    PlatformError::OsBackendError(format!(
                        "both screencapture and CGDisplayCreateImage failed: ({sc_err}); ({cg_err})"
                    ))
                }),
            Err(sc_err) => Err(sc_err),
        }
    }

    fn mouse_event_types(button: PointerButton) -> (CGEventType, CGEventType, CGEventType, CGMouseButton) {
        match button {
            PointerButton::Left => (
                K_CG_EVENT_LEFT_MOUSE_DOWN,
                K_CG_EVENT_LEFT_MOUSE_UP,
                K_CG_EVENT_LEFT_MOUSE_DRAGGED,
                K_CG_MOUSE_BUTTON_LEFT,
            ),
            PointerButton::Right => (
                K_CG_EVENT_RIGHT_MOUSE_DOWN,
                K_CG_EVENT_RIGHT_MOUSE_UP,
                K_CG_EVENT_RIGHT_MOUSE_DRAGGED,
                K_CG_MOUSE_BUTTON_RIGHT,
            ),
            PointerButton::Middle => (
                K_CG_EVENT_OTHER_MOUSE_DOWN,
                K_CG_EVENT_OTHER_MOUSE_UP,
                K_CG_EVENT_OTHER_MOUSE_DRAGGED,
                K_CG_MOUSE_BUTTON_CENTER,
            ),
        }
    }

    fn post_mouse_event(
        event_type: CGEventType,
        point: CGPoint,
        button: CGMouseButton,
        click_state: Option<i64>,
    ) -> Result<(), PlatformError> {
        let ev = CfRef::new(unsafe { CGEventCreateMouseEvent(ptr::null(), event_type, point, button) })
            .ok_or_else(|| {
                PlatformError::OsBackendError(format!(
                    "CGEventCreateMouseEvent returned null for event_type {event_type}"
                ))
            })?;
        if let Some(state) = click_state {
            unsafe { CGEventSetIntegerValueField(ev.as_ptr(), K_CG_MOUSE_EVENT_CLICK_STATE, state) };
        }
        unsafe { CGEventPost(K_CG_HID_EVENT_TAP, ev.as_ptr()) };
        Ok(())
    }

    pub fn actuate(action: &ActuationAction) -> Result<ActuationReceipt, PlatformError> {
        require_accessibility()?;
        let display_id = ensure_main_display()?;
        let backing_scale = query_display_backing_scale(display_id);

        match action {
            ActuationAction::MovePointer { x, y } => {
                let (lx, ly) = normalize_retina_point(*x, *y, backing_scale)?;
                post_mouse_event(
                    K_CG_EVENT_MOUSE_MOVED,
                    CGPoint { x: lx, y: ly },
                    K_CG_MOUSE_BUTTON_LEFT,
                    None,
                )?;
                Ok(ActuationReceipt {
                    os: OsKind::MacOs,
                    backend: "CGEventPost".to_string(),
                    action_kind: "move_pointer".to_string(),
                    dispatched: true,
                    detail: format!("moved pointer to ({lx:.1}, {ly:.1}) @ scale {backing_scale}"),
                })
            }
            ActuationAction::Click {
                x,
                y,
                button,
                double_click,
            } => {
                let (lx, ly) = normalize_retina_point(*x, *y, backing_scale)?;
                let (down_type, up_type, _drag_type, cg_btn) = mouse_event_types(*button);
                let point = CGPoint { x: lx, y: ly };
                let clicks = if *double_click { 2 } else { 1 };
                for click_state in 1..=clicks {
                    post_mouse_event(down_type, point, cg_btn, Some(click_state))?;
                    post_mouse_event(up_type, point, cg_btn, Some(click_state))?;
                }
                Ok(ActuationReceipt {
                    os: OsKind::MacOs,
                    backend: "CGEventPost".to_string(),
                    action_kind: "click".to_string(),
                    dispatched: true,
                    detail: format!(
                        "clicked {button:?} x{clicks} at ({lx:.1}, {ly:.1}) @ scale {backing_scale}"
                    ),
                })
            }
            ActuationAction::Drag {
                start_x,
                start_y,
                end_x,
                end_y,
                button,
                steps,
            } => {
                let (sx, sy) = normalize_retina_point(*start_x, *start_y, backing_scale)?;
                let (ex, ey) = normalize_retina_point(*end_x, *end_y, backing_scale)?;
                let (down_type, up_type, drag_type, cg_btn) = mouse_event_types(*button);
                let step_count = (*steps).max(1);

                post_mouse_event(down_type, CGPoint { x: sx, y: sy }, cg_btn, Some(1))?;
                for i in 1..=step_count {
                    let t = (i as f64) / (step_count as f64);
                    let px = sx + (ex - sx) * t;
                    let py = sy + (ey - sy) * t;
                    post_mouse_event(drag_type, CGPoint { x: px, y: py }, cg_btn, None)?;
                }
                post_mouse_event(up_type, CGPoint { x: ex, y: ey }, cg_btn, Some(1))?;

                Ok(ActuationReceipt {
                    os: OsKind::MacOs,
                    backend: "CGEventPost".to_string(),
                    action_kind: "drag".to_string(),
                    dispatched: true,
                    detail: format!(
                        "dragged {button:?} ({sx:.1}, {sy:.1}) -> ({ex:.1}, {ey:.1}) in {step_count} steps"
                    ),
                })
            }
            ActuationAction::Scroll {
                x,
                y,
                delta_x,
                delta_y,
            } => {
                let (lx, ly) = normalize_retina_point(*x, *y, backing_scale)?;
                post_mouse_event(
                    K_CG_EVENT_MOUSE_MOVED,
                    CGPoint { x: lx, y: ly },
                    K_CG_MOUSE_BUTTON_LEFT,
                    None,
                )?;
                let ev = CfRef::new(unsafe {
                    CGEventCreateScrollWheelEvent(
                        ptr::null(),
                        K_CG_SCROLL_EVENT_UNIT_PIXEL,
                        2,
                        *delta_y,
                        *delta_x,
                    )
                })
                .ok_or_else(|| {
                    PlatformError::OsBackendError(
                        "CGEventCreateScrollWheelEvent returned null".to_string(),
                    )
                })?;
                unsafe { CGEventPost(K_CG_HID_EVENT_TAP, ev.as_ptr()) };
                Ok(ActuationReceipt {
                    os: OsKind::MacOs,
                    backend: "CGEventPost".to_string(),
                    action_kind: "scroll".to_string(),
                    dispatched: true,
                    detail: format!(
                        "scrolled ({delta_x}, {delta_y}) at ({lx:.1}, {ly:.1}) @ scale {backing_scale}"
                    ),
                })
            }
            ActuationAction::TypeUnicode { text } => {
                let utf16: Vec<u16> = text.encode_utf16().collect();
                let down = CfRef::new(unsafe { CGEventCreateKeyboardEvent(ptr::null(), 0, true) })
                    .ok_or_else(|| {
                        PlatformError::OsBackendError(
                            "CGEventCreateKeyboardEvent (down) returned null".to_string(),
                        )
                    })?;
                let up = CfRef::new(unsafe { CGEventCreateKeyboardEvent(ptr::null(), 0, false) })
                    .ok_or_else(|| {
                        PlatformError::OsBackendError(
                            "CGEventCreateKeyboardEvent (up) returned null".to_string(),
                        )
                    })?;
                unsafe {
                    CGEventKeyboardSetUnicodeString(down.as_ptr(), utf16.len(), utf16.as_ptr());
                    CGEventPost(K_CG_HID_EVENT_TAP, down.as_ptr());
                    CGEventKeyboardSetUnicodeString(up.as_ptr(), utf16.len(), utf16.as_ptr());
                    CGEventPost(K_CG_HID_EVENT_TAP, up.as_ptr());
                }
                Ok(ActuationReceipt {
                    os: OsKind::MacOs,
                    backend: "CGEventPost".to_string(),
                    action_kind: "type_unicode".to_string(),
                    dispatched: true,
                    detail: format!("typed {} UTF-16 code units", utf16.len()),
                })
            }
            ActuationAction::Hotkey { modifiers, key } => {
                let flags = macos_modifier_flags(modifiers)?;
                let keycode = macos_virtual_keycode(key).ok_or_else(|| {
                    PlatformError::OsBackendError(format!("unknown macOS virtual key: {key}"))
                })?;
                let down = CfRef::new(unsafe {
                    CGEventCreateKeyboardEvent(ptr::null(), keycode, true)
                })
                .ok_or_else(|| {
                    PlatformError::OsBackendError(
                        "CGEventCreateKeyboardEvent (hotkey down) returned null".to_string(),
                    )
                })?;
                let up = CfRef::new(unsafe {
                    CGEventCreateKeyboardEvent(ptr::null(), keycode, false)
                })
                .ok_or_else(|| {
                    PlatformError::OsBackendError(
                        "CGEventCreateKeyboardEvent (hotkey up) returned null".to_string(),
                    )
                })?;
                unsafe {
                    CGEventSetFlags(down.as_ptr(), flags);
                    CGEventPost(K_CG_HID_EVENT_TAP, down.as_ptr());
                    CGEventSetFlags(up.as_ptr(), flags);
                    CGEventPost(K_CG_HID_EVENT_TAP, up.as_ptr());
                }
                Ok(ActuationReceipt {
                    os: OsKind::MacOs,
                    backend: "CGEventPost".to_string(),
                    action_kind: "hotkey".to_string(),
                    dispatched: true,
                    detail: format!("hotkey flags=0x{flags:x} keycode=0x{keycode:x} ({key})"),
                })
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn find_perm<'a>(probe: &'a CapabilityProbe, name: &str) -> &'a PermissionDiagnostic {
        probe
            .permissions
            .iter()
            .find(|p| p.permission == name)
            .expect("permission diagnostic present")
    }

    #[test]
    fn probe_all_granted_native_host_ok() {
        let probe = evaluate_macos_probe(
            MacOsTccSnapshot {
                accessibility: PermissionState::Granted,
                screen_recording: PermissionState::Granted,
                display_server_available: true,
            },
            true,
        );
        assert!(probe.is_native_host);
        assert!(probe.ok);
        assert_eq!(probe.display_server, "quartz_cg");
        assert!(probe.all_capabilities_available());
        assert_eq!(find_perm(&probe, "accessibility").state, PermissionState::Granted);
        assert_eq!(find_perm(&probe, "screen_recording").state, PermissionState::Granted);
        assert!(probe.diagnostics.is_empty());
    }

    #[test]
    fn probe_missing_accessibility_blocks_ax_and_actuation_only() {
        let probe = evaluate_macos_probe(
            MacOsTccSnapshot {
                accessibility: PermissionState::Denied,
                screen_recording: PermissionState::Granted,
                display_server_available: true,
            },
            true,
        );
        assert!(!probe.ok);
        assert!(!probe.accessibility_tree.available);
        assert!(!probe.pointer_actuation.available);
        assert!(!probe.keyboard_actuation.available);
        assert!(probe.window_enumeration.available);
        assert!(probe.frame_capture.available);
        let ax = find_perm(&probe, "accessibility");
        assert_eq!(ax.state, PermissionState::Denied);
        assert!(ax
            .remediation
            .contains("System Settings -> Privacy & Security -> Accessibility"));
    }

    #[test]
    fn probe_missing_screen_recording_blocks_windows_and_capture_only() {
        let probe = evaluate_macos_probe(
            MacOsTccSnapshot {
                accessibility: PermissionState::Granted,
                screen_recording: PermissionState::Denied,
                display_server_available: true,
            },
            true,
        );
        assert!(!probe.ok);
        assert!(!probe.window_enumeration.available);
        assert!(!probe.frame_capture.available);
        assert!(probe.accessibility_tree.available);
        assert!(probe.pointer_actuation.available);
        assert!(probe.keyboard_actuation.available);
        let sr = find_perm(&probe, "screen_recording");
        assert_eq!(sr.state, PermissionState::Denied);
        assert!(sr.remediation.contains("Screen & System Audio Recording"));
    }

    #[test]
    fn probe_both_permissions_missing_disables_all_capabilities() {
        let probe = evaluate_macos_probe(
            MacOsTccSnapshot {
                accessibility: PermissionState::Missing,
                screen_recording: PermissionState::Denied,
                display_server_available: true,
            },
            true,
        );
        assert!(!probe.ok);
        assert!(!probe.window_enumeration.available);
        assert!(!probe.accessibility_tree.available);
        assert!(!probe.frame_capture.available);
        assert!(!probe.pointer_actuation.available);
        assert!(!probe.keyboard_actuation.available);
        assert!(probe.diagnostics.len() >= 2);
    }

    #[test]
    fn probe_display_server_unavailable_fails_closed_even_when_granted() {
        let probe = evaluate_macos_probe(
            MacOsTccSnapshot {
                accessibility: PermissionState::Granted,
                screen_recording: PermissionState::Granted,
                display_server_available: false,
            },
            true,
        );
        assert!(!probe.ok);
        assert_eq!(probe.display_server, "unavailable");
        assert!(!probe.window_enumeration.available);
        assert!(!probe.accessibility_tree.available);
        assert!(!probe.frame_capture.available);
        assert!(!probe.pointer_actuation.available);
        assert!(!probe.keyboard_actuation.available);
        assert!(!probe.diagnostics.is_empty());
    }

    #[test]
    fn probe_non_macos_host_forces_unavailable_even_if_snapshot_granted() {
        let probe = evaluate_macos_probe(
            MacOsTccSnapshot {
                accessibility: PermissionState::Granted,
                screen_recording: PermissionState::Granted,
                display_server_available: true,
            },
            false,
        );
        assert!(!probe.is_native_host);
        assert!(!probe.ok);
        assert_eq!(probe.display_server, "unavailable_on_host");
        assert_eq!(
            find_perm(&probe, "accessibility").state,
            PermissionState::UnavailableOnHost
        );
        assert_eq!(
            find_perm(&probe, "screen_recording").state,
            PermissionState::UnavailableOnHost
        );
        assert!(!probe.window_enumeration.available);
        assert!(!probe.accessibility_tree.available);
        assert!(!probe.frame_capture.available);
        assert!(!probe.pointer_actuation.available);
        assert!(!probe.keyboard_actuation.available);
        if cfg!(not(target_os = "macos")) {
            assert!(probe.is_honest());
        }
    }

    #[test]
    fn normalize_retina_point_valid_and_invalid_scales() {
        assert_eq!(normalize_retina_point(100, 200, 1.0).unwrap(), (100.0, 200.0));
        assert_eq!(normalize_retina_point(100, 200, 2.0).unwrap(), (50.0, 100.0));
        assert_eq!(normalize_retina_point(300, 150, 3.0).unwrap(), (100.0, 50.0));

        for bad in [0.0, -1.0, -2.5, f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            assert!(normalize_retina_point(10, 20, bad).is_err(), "scale {bad} should fail");
        }
    }

    #[test]
    fn keycode_and_modifier_mapping_cover_expected_keys_and_reject_unknown() {
        assert_eq!(macos_virtual_keycode("a"), Some(0x00));
        assert_eq!(macos_virtual_keycode("Z"), Some(0x06));
        assert_eq!(macos_virtual_keycode("0"), Some(0x1D));
        assert_eq!(macos_virtual_keycode("9"), Some(0x19));
        assert_eq!(macos_virtual_keycode("enter"), Some(0x24));
        assert_eq!(macos_virtual_keycode("Return"), Some(0x24));
        assert_eq!(macos_virtual_keycode("escape"), Some(0x35));
        assert_eq!(macos_virtual_keycode("tab"), Some(0x30));
        assert_eq!(macos_virtual_keycode("space"), Some(0x31));
        assert_eq!(macos_virtual_keycode("f1"), Some(0x7A));
        assert_eq!(macos_virtual_keycode("f12"), Some(0x6F));
        assert_eq!(macos_virtual_keycode("left"), Some(0x7B));
        assert_eq!(macos_virtual_keycode("right"), Some(0x7C));
        assert_eq!(macos_virtual_keycode("up"), Some(0x7E));
        assert_eq!(macos_virtual_keycode("down"), Some(0x7D));
        assert_eq!(macos_virtual_keycode("nonexistent_key"), None);

        let flags = macos_modifier_flags(&[
            "cmd".into(),
            "ctrl".into(),
            "alt".into(),
            "shift".into(),
            "fn".into(),
        ])
        .unwrap();
        assert_eq!(
            flags,
            0x0010_0000 | 0x0004_0000 | 0x0008_0000 | 0x0002_0000 | 0x0080_0000
        );
        assert_eq!(macos_modifier_flags(&["meta".into()]).unwrap(), 0x0010_0000);
        assert_eq!(macos_modifier_flags(&["super".into()]).unwrap(), 0x0010_0000);
        assert!(macos_modifier_flags(&["hyper_unknown".into()]).is_err());
    }

    #[test]
    fn parse_png_dimensions_validates_signature_and_ihdr() {
        let mut png = Vec::new();
        png.extend_from_slice(b"\x89PNG\r\n\x1a\n");
        png.extend_from_slice(&13u32.to_be_bytes());
        png.extend_from_slice(b"IHDR");
        png.extend_from_slice(&1920u32.to_be_bytes());
        png.extend_from_slice(&1080u32.to_be_bytes());
        assert_eq!(parse_png_dimensions(&png), Some((1920, 1080)));

        // Truncated
        assert_eq!(parse_png_dimensions(&png[..16]), None);

        // Bad magic
        let mut bad_magic = png.clone();
        bad_magic[0] = b'X';
        assert_eq!(parse_png_dimensions(&bad_magic), None);

        // Zero dimension
        let mut zero_dim = png;
        zero_dim[16..20].copy_from_slice(&0u32.to_be_bytes());
        assert_eq!(parse_png_dimensions(&zero_dim), None);
    }

    #[test]
    fn descriptor_contract_honest_and_clean() {
        let backend = MacOsPlatformBackend::new();
        let desc = backend.descriptor();
        assert_eq!(desc.schema_version, "1.0");
        assert_eq!(desc.os, OsKind::MacOs);
        assert!(desc.fail_closed);
        assert!(desc.implemented);
        assert!(desc.probe.is_honest());

        let json = serde_json::to_string(&desc).expect("serialize descriptor");
        assert!(!json.contains("NOT_IMPLEMENTED_ON_OS"));
        let upper = json.to_ascii_uppercase();
        assert!(
            !upper.split(|c: char| !c.is_ascii_alphanumeric()).any(|tok| tok == "CUL"),
            "descriptor must not contain legacy acronym"
        );

        let roundtrip: OsBackendDescriptor =
            serde_json::from_str(&json).expect("deserialize descriptor");
        assert_eq!(desc, roundtrip);
    }

    #[cfg(not(target_os = "macos"))]
    #[test]
    fn non_macos_live_methods_fail_closed() {
        let backend = MacOsPlatformBackend::new();
        for res_msg in [
            backend.enumerate_windows().unwrap_err(),
            backend.inspect_accessibility_tree(1, 2).unwrap_err(),
            backend.capture_frame(None).unwrap_err(),
            backend
                .actuate(&ActuationAction::TypeUnicode {
                    text: "hello".into(),
                })
                .unwrap_err(),
        ] {
            match res_msg {
                PlatformError::BackendUnavailable(msg) => {
                    assert!(msg.contains("macOS"), "expected macOS in error: {msg}");
                }
                other => panic!("expected BackendUnavailable, got {other:?}"),
            }
        }
    }
}
