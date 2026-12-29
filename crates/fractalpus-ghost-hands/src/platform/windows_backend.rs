//! Cross-OS [`PlatformBackend`] adapter for Windows.
//!
//! Wraps the existing Win32 / UIAutomation / DXGI / PrintWindow modules when built on
//! Windows with `--features windows_live`, and fails closed otherwise.

use crate::platform::backend::{
    AccessibilityNode, ActuationAction, ActuationReceipt, CapabilityProbe, CapabilityStatus,
    CapturedFrame, OsBackendDescriptor, OsKind, PermissionDiagnostic, PermissionState,
    PlatformBackend, WindowInfo,
};
use crate::platform::PlatformError;

#[cfg(all(windows, feature = "windows_live"))]
use crate::platform::backend::{PixelFormat, WindowBounds};

#[derive(Default, Debug, Clone, Copy)]
pub struct WindowsPlatformBackend;

impl WindowsPlatformBackend {
    pub fn new() -> Self {
        Self
    }
}

impl PlatformBackend for WindowsPlatformBackend {
    fn os(&self) -> OsKind {
        OsKind::Windows
    }

    fn descriptor(&self) -> OsBackendDescriptor {
        OsBackendDescriptor {
            schema_version: "1.0".to_string(),
            os: OsKind::Windows,
            display_name: "Windows (Win32 / UIA / DXGI / SendInput)".to_string(),
            actuation_stack: vec!["SendInput".into(), "WM_*/PostMessage".into()],
            accessibility_stack: vec!["UIAutomation (IUIAutomation COM)".into()],
            capture_stack: vec!["DXGI Desktop Duplication".into(), "PrintWindow/BitBlt".into()],
            isolation_stack: vec![
                "CreateDesktopW (Hidden Virtual Desktop)".into(),
                "Job Objects".into(),
            ],
            required_permissions: vec!["interactive_desktop_session".into()],
            fail_closed: true,
            implemented: true,
            probe: self.probe_capabilities(),
        }
    }

    fn probe_capabilities(&self) -> CapabilityProbe {
        #[cfg(not(windows))]
        {
            let reason = "Windows backend is unavailable on this host OS".to_string();
            CapabilityProbe {
                os: OsKind::Windows,
                host_os: OsKind::current(),
                is_native_host: false,
                ok: false,
                display_server: "unavailable".into(),
                window_enumeration: CapabilityStatus {
                    available: false,
                    backend_name: "win32_enum_windows".into(),
                    reason: Some(reason.clone()),
                },
                accessibility_tree: CapabilityStatus {
                    available: false,
                    backend_name: "uia_com".into(),
                    reason: Some(reason.clone()),
                },
                frame_capture: CapabilityStatus {
                    available: false,
                    backend_name: "dxgi_printwindow".into(),
                    reason: Some(reason.clone()),
                },
                pointer_actuation: CapabilityStatus {
                    available: false,
                    backend_name: "send_input".into(),
                    reason: Some(reason.clone()),
                },
                keyboard_actuation: CapabilityStatus {
                    available: false,
                    backend_name: "send_input".into(),
                    reason: Some(reason),
                },
                permissions: vec![PermissionDiagnostic {
                    permission: "interactive_desktop_session".into(),
                    state: PermissionState::UnavailableOnHost,
                    required_for: vec![
                        "window_enumeration".into(),
                        "accessibility_tree".into(),
                        "frame_capture".into(),
                        "pointer_actuation".into(),
                        "keyboard_actuation".into(),
                    ],
                    remediation: "Run on a Windows host with an interactive desktop session."
                        .into(),
                }],
                diagnostics: vec!["non-windows host".into()],
                verification_note: "unit_verified: non-windows host reports unavailable".into(),
            }
        }

        #[cfg(all(windows, not(feature = "windows_live")))]
        {
            let reason =
                "windows_live feature is disabled; rebuild with --features windows_live".to_string();
            CapabilityProbe {
                os: OsKind::Windows,
                host_os: OsKind::current(),
                is_native_host: true,
                ok: false,
                display_server: "win32_desktop".into(),
                window_enumeration: CapabilityStatus {
                    available: false,
                    backend_name: "win32_enum_windows".into(),
                    reason: Some(reason.clone()),
                },
                accessibility_tree: CapabilityStatus {
                    available: false,
                    backend_name: "uia_com".into(),
                    reason: Some(reason.clone()),
                },
                frame_capture: CapabilityStatus {
                    available: false,
                    backend_name: "dxgi_printwindow".into(),
                    reason: Some(reason.clone()),
                },
                pointer_actuation: CapabilityStatus {
                    available: false,
                    backend_name: "send_input".into(),
                    reason: Some(reason.clone()),
                },
                keyboard_actuation: CapabilityStatus {
                    available: false,
                    backend_name: "send_input".into(),
                    reason: Some(reason),
                },
                permissions: vec![PermissionDiagnostic {
                    permission: "interactive_desktop_session".into(),
                    state: PermissionState::Missing,
                    required_for: vec![
                        "window_enumeration".into(),
                        "accessibility_tree".into(),
                        "frame_capture".into(),
                        "pointer_actuation".into(),
                        "keyboard_actuation".into(),
                    ],
                    remediation: "Rebuild with --features windows_live to enable live Win32 probes and backends.".into(),
                }],
                diagnostics: vec!["windows_live feature disabled".into()],
                verification_note:
                    "unit_verified: windows_live disabled; capabilities fail closed".into(),
            }
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            let matrix = crate::platform::virtual_desktop_win::probe_desktop_matrix_capabilities();
            let win_enum_res =
                crate::platform::virtual_desktop_win::enum_active_desktop_windows(None, None);
            let win_enum_ok = win_enum_res.is_ok();
            let win_enum_reason = win_enum_res.err().map(|e| e.to_string());

            let uia_ok = matrix.uia_available;
            let uia_reason = if uia_ok {
                None
            } else {
                Some("COM IUIAutomation could not be instantiated".into())
            };

            let capture_ok = win_enum_ok;
            let capture_reason = if capture_ok {
                None
            } else {
                Some("Active desktop session unavailable for HWND capture".into())
            };

            // Global SendInput actuation without an authorized leased HWND and kill-switch is
            // intentionally refused (fail-closed).
            let actuate_reason =
                "actuate() fails closed until dispatched through a leased HWND adapter with kill-switch".to_string();

            let perm_state = if win_enum_ok {
                PermissionState::Granted
            } else {
                PermissionState::Missing
            };

            let mut diagnostics = matrix.notes;
            if let Some(ref err) = win_enum_reason {
                diagnostics.push(format!("enum_active_desktop_windows: {err}"));
            }

            let window_enumeration = CapabilityStatus {
                available: win_enum_ok,
                backend_name: "win32_enum_windows".into(),
                reason: win_enum_reason,
            };
            let accessibility_tree = CapabilityStatus {
                available: uia_ok,
                backend_name: "uia_com".into(),
                reason: uia_reason,
            };
            let frame_capture = CapabilityStatus {
                available: capture_ok,
                backend_name: "dxgi_printwindow".into(),
                reason: capture_reason,
            };
            let pointer_actuation = CapabilityStatus {
                available: false,
                backend_name: "send_input".into(),
                reason: Some(actuate_reason.clone()),
            };
            let keyboard_actuation = CapabilityStatus {
                available: false,
                backend_name: "send_input".into(),
                reason: Some(actuate_reason),
            };
            let permissions = vec![PermissionDiagnostic {
                permission: "interactive_desktop_session".into(),
                state: perm_state,
                required_for: vec![
                    "window_enumeration".into(),
                    "accessibility_tree".into(),
                    "frame_capture".into(),
                    "pointer_actuation".into(),
                    "keyboard_actuation".into(),
                ],
                remediation: "Ensure process runs inside an interactive Win32 desktop session."
                    .into(),
            }];

            let all_caps = window_enumeration.available
                && accessibility_tree.available
                && frame_capture.available
                && pointer_actuation.available
                && keyboard_actuation.available;
            let all_perms_granted = permissions
                .iter()
                .all(|p| p.state == PermissionState::Granted);

            CapabilityProbe {
                os: OsKind::Windows,
                host_os: OsKind::current(),
                is_native_host: true,
                ok: all_caps && all_perms_granted,
                display_server: "win32_desktop".into(),
                window_enumeration,
                accessibility_tree,
                frame_capture,
                pointer_actuation,
                keyboard_actuation,
                permissions,
                diagnostics,
                verification_note:
                    "live_probe: read-only desktop/UIA probe executed; unguarded actuate() fails closed"
                        .into(),
            }
        }
    }

    fn enumerate_windows(&self) -> Result<Vec<WindowInfo>, PlatformError> {
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let windows =
                crate::platform::virtual_desktop_win::enum_active_desktop_windows(None, None)?;
            Ok(windows
                .into_iter()
                .map(|w| WindowInfo {
                    window_id: w.hwnd,
                    title: w.title,
                    app_name: w.class_name,
                    pid: w.pid,
                    bounds: WindowBounds {
                        x: w.bounds.x,
                        y: w.bounds.y,
                        width: w.bounds.width,
                        height: w.bounds.height,
                    },
                    is_visible: w.visible,
                    is_focused: false,
                    backing_scale: 1.0,
                })
                .collect())
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err(PlatformError::BackendUnavailable("windows_live_disabled"))
        }
    }

    fn inspect_accessibility_tree(
        &self,
        window_id: u64,
        max_depth: usize,
    ) -> Result<AccessibilityNode, PlatformError> {
        #[cfg(all(windows, feature = "windows_live"))]
        {
            if window_id == 0 {
                return Err(PlatformError::OsBackendError(
                    "window_id must be non-zero for UIA inspection".to_string(),
                ));
            }
            let uia = crate::platform::uia_win::WinUiaBackend::new()
                .map_err(|e| PlatformError::OsBackendError(e.to_string()))?;
            let max_elements = if max_depth == 0 {
                1
            } else {
                max_depth.saturating_mul(16).clamp(1, 256)
            };
            let summaries = uia
                .summarize_window_tree(window_id as isize, max_elements)
                .map_err(|e| PlatformError::OsBackendError(e.to_string()))?;
            let mut iter = summaries.into_iter().enumerate();
            let Some((_, root_summary)) = iter.next() else {
                return Err(PlatformError::OsBackendError(
                    "UIA returned an empty summary for window".to_string(),
                ));
            };
            let children = iter
                .map(|(idx, s)| AccessibilityNode {
                    node_id: if !s.automation_id.is_empty() {
                        s.automation_id
                    } else {
                        format!("hwnd:{:#x}:node:{}", s.hwnd, idx)
                    },
                    role: s.control_type,
                    name: s.name,
                    value: None,
                    bounds: None,
                    enabled: true,
                    focused: false,
                    children: Vec::new(),
                })
                .collect();

            Ok(AccessibilityNode {
                node_id: if !root_summary.automation_id.is_empty() {
                    root_summary.automation_id
                } else {
                    format!("hwnd:{:#x}", root_summary.hwnd)
                },
                role: root_summary.control_type,
                name: root_summary.name,
                value: None,
                bounds: None,
                enabled: true,
                focused: false,
                children,
            })
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            let _ = (window_id, max_depth);
            Err(PlatformError::BackendUnavailable("windows_live_disabled"))
        }
    }

    fn capture_frame(&self, window_id: Option<u64>) -> Result<CapturedFrame, PlatformError> {
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let Some(hwnd_val) = window_id else {
                // HWND-scoped fail-closed invariant: never broaden to full-display capture.
                return Err(PlatformError::DisplayGrantForbidden);
            };
            let (width, height, bytes, _hash) =
                crate::platform::dxgi_win::capture_hwnd_print_window_bgra(hwnd_val as isize)?;
            Ok(CapturedFrame {
                width,
                height,
                backing_scale: 1.0,
                format: PixelFormat::Bgra8,
                bytes,
                backend: "rust_printwindow_hwnd".to_string(),
            })
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            let _ = window_id;
            Err(PlatformError::BackendUnavailable("windows_live_disabled"))
        }
    }

    fn actuate(&self, action: &ActuationAction) -> Result<ActuationReceipt, PlatformError> {
        let _ = action;
        #[cfg(all(windows, feature = "windows_live"))]
        {
            // Intentionally fail closed: global SendInput must never be injected without an
            // explicitly leased HWND, focus verification, and emergency kill-switch guard
            // (see `WinSendInputAdapter` and `WinVirtualDesktop`).
            Err(PlatformError::BackendUnavailable(
                "windows_live_actuate_requires_leased_hwnd",
            ))
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err(PlatformError::BackendUnavailable("windows_live_disabled"))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn windows_descriptor_contract_and_serde_roundtrip() {
        let backend = WindowsPlatformBackend::new();
        let desc = backend.descriptor();
        assert_eq!(desc.schema_version, "1.0");
        assert_eq!(desc.os, OsKind::Windows);
        assert!(desc.fail_closed);
        assert!(desc.implemented);
        assert!(desc.probe.is_honest());

        let json = serde_json::to_string(&desc).expect("serialize descriptor");
        let roundtrip: OsBackendDescriptor =
            serde_json::from_str(&json).expect("deserialize descriptor");
        assert_eq!(desc, roundtrip);
    }

    #[cfg(not(all(windows, feature = "windows_live")))]
    #[test]
    fn windows_backend_fails_closed_without_windows_live() {
        let backend = WindowsPlatformBackend::new();
        let probe = backend.probe_capabilities();
        assert!(probe.is_honest());
        assert!(!probe.ok);
        assert!(backend.enumerate_windows().is_err());
        assert!(backend.inspect_accessibility_tree(1, 2).is_err());
        assert!(backend.capture_frame(Some(1)).is_err());
        assert!(backend.capture_frame(None).is_err());
        assert!(backend
            .actuate(&ActuationAction::TypeUnicode {
                text: "test".into(),
            })
            .is_err());
    }

    #[test]
    fn windows_live_enabled_in_default_features() {
        let cargo_toml = include_str!("../../Cargo.toml");
        assert!(
            cargo_toml.contains("default = [\"windows_live\"]"),
            "Cargo.toml must enable windows_live in default features so plain Windows builds compile live Win32 actuation"
        );
    }

    #[cfg(all(windows, feature = "windows_live"))]
    #[test]
    fn windows_backend_live_enabled_by_default_on_windows() {
        assert!(cfg!(all(windows, feature = "windows_live")));
        let backend = WindowsPlatformBackend::new();
        let desc = backend.descriptor();
        assert!(desc.implemented);
        assert!(desc.probe.is_native_host);
        assert!(desc.probe.is_honest());
        // Full-display capture and unguarded global actuation must remain fail-closed.
        assert!(matches!(
            backend.capture_frame(None),
            Err(PlatformError::DisplayGrantForbidden)
        ));
        assert!(backend
            .actuate(&ActuationAction::TypeUnicode {
                text: "test".into(),
            })
            .is_err());
    }
}
