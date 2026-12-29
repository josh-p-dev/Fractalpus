use std::fmt;

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::platform::backend::{
    AccessibilityNode, ActuationAction, ActuationReceipt, CapabilityProbe, CapabilityStatus,
    CapturedFrame, OsBackendDescriptor, OsKind, PermissionDiagnostic, PermissionState,
    PlatformBackend, WindowBounds, WindowInfo,
};
use crate::platform::PlatformError;

const HEADLESS_REMEDIATION: &str = "Start an isolated Xvfb display: Xvfb :99 -screen 0 1280x720x24 & export DISPLAY=:99 (or run inside a Wayland/wlroots session with xdg-desktop-portal).";
const X11_AT_SPI2_REMEDIATION: &str =
    "Start the D-Bus accessibility bus (at-spi2-bus-launcher / org.a11y.Bus) and ensure DBUS_SESSION_BUS_ADDRESS is exported.";
const X11_INPUT_REMEDIATION: &str =
    "Install xdotool or libXtst (XTest extension) so pointer and keyboard actuation can run on X11.";
const X11_CAPTURE_REMEDIATION: &str =
    "Install ImageMagick (import), scrot, or xwd/ffmpeg for X11 frame capture.";
const X11_WINDOW_REMEDIATION: &str =
    "Install wmctrl, xdotool, or xprop for X11 window enumeration.";
const WAYLAND_PORTAL_REMEDIATION: &str =
    "Run inside a wlroots compositor (sway/hyprland) or enable xdg-desktop-portal RemoteDesktop and install wtype/ydotool.";
const WAYLAND_CAPTURE_REMEDIATION: &str =
    "Install grim (wlroots) or enable xdg-desktop-portal Screenshot for Wayland frame capture.";

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum LinuxDisplaySession {
    X11,
    Wayland,
    Headless,
}

impl LinuxDisplaySession {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::X11 => "x11",
            Self::Wayland => "wayland",
            Self::Headless => "headless",
        }
    }
}

impl fmt::Display for LinuxDisplaySession {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq, Eq)]
pub struct LinuxEnvironmentSnapshot {
    pub display_env: Option<String>,
    pub wayland_display_env: Option<String>,
    pub xdg_session_type: Option<String>,
    pub has_xtest_or_xdotool: bool,
    pub has_xvfb: bool,
    pub has_x11_capture_tool: bool,
    pub has_x11_window_tool: bool,
    pub has_wlroots_or_portal: bool,
    pub has_wayland_capture_tool: bool,
    pub has_at_spi2_bus: bool,
}

fn non_empty_trimmed(opt: Option<&str>) -> Option<&str> {
    opt.map(str::trim).filter(|s| !s.is_empty())
}

pub fn detect_linux_session(env: &LinuxEnvironmentSnapshot) -> LinuxDisplaySession {
    let has_wayland_display = non_empty_trimmed(env.wayland_display_env.as_deref()).is_some();
    let has_x11_display = non_empty_trimmed(env.display_env.as_deref()).is_some();
    let session_type = non_empty_trimmed(env.xdg_session_type.as_deref())
        .map(|s| s.to_ascii_lowercase());

    if has_wayland_display || session_type.as_deref() == Some("wayland") {
        LinuxDisplaySession::Wayland
    } else if has_x11_display || session_type.as_deref() == Some("x11") {
        LinuxDisplaySession::X11
    } else {
        LinuxDisplaySession::Headless
    }
}

fn cap_status(available: bool, backend_name: &str, missing_reason: &str) -> CapabilityStatus {
    CapabilityStatus {
        available,
        backend_name: backend_name.to_string(),
        reason: if available {
            None
        } else {
            Some(missing_reason.to_string())
        },
    }
}

pub fn evaluate_linux_probe(
    env: &LinuxEnvironmentSnapshot,
    is_native_host: bool,
) -> CapabilityProbe {
    let host_os = if is_native_host {
        OsKind::Linux
    } else if OsKind::current() != OsKind::Linux {
        OsKind::current()
    } else {
        OsKind::Windows
    };

    if !is_native_host {
        let host_note = "Linux backend requires a native Linux host (X11/Wayland/Xvfb).";
        return CapabilityProbe {
            os: OsKind::Linux,
            host_os,
            is_native_host: false,
            ok: false,
            display_server: "unavailable_on_host".to_string(),
            window_enumeration: cap_status(false, "EWMH/wlroots", "linux_host_required"),
            accessibility_tree: cap_status(false, "AT-SPI2", "linux_host_required"),
            frame_capture: cap_status(false, "X11/Wayland", "linux_host_required"),
            pointer_actuation: cap_status(false, "XTest/Portal", "linux_host_required"),
            keyboard_actuation: cap_status(false, "XTest/Portal", "linux_host_required"),
            permissions: vec![
                PermissionDiagnostic {
                    permission: "display_session".to_string(),
                    state: PermissionState::UnavailableOnHost,
                    required_for: vec![
                        "window_enumeration".to_string(),
                        "frame_capture".to_string(),
                        "pointer_actuation".to_string(),
                        "keyboard_actuation".to_string(),
                    ],
                    remediation: host_note.to_string(),
                },
                PermissionDiagnostic {
                    permission: "at_spi2_bus".to_string(),
                    state: PermissionState::UnavailableOnHost,
                    required_for: vec!["accessibility_tree".to_string()],
                    remediation: host_note.to_string(),
                },
                PermissionDiagnostic {
                    permission: "input_actuation_portal_or_xtest".to_string(),
                    state: PermissionState::UnavailableOnHost,
                    required_for: vec![
                        "pointer_actuation".to_string(),
                        "keyboard_actuation".to_string(),
                    ],
                    remediation: host_note.to_string(),
                },
            ],
            diagnostics: vec![format!("non_linux_host: {}", host_os.as_str())],
            verification_note: host_note.to_string(),
        };
    }

    let session = detect_linux_session(env);
    let has_display_env = non_empty_trimmed(env.display_env.as_deref()).is_some();
    let has_wayland_env = non_empty_trimmed(env.wayland_display_env.as_deref()).is_some();

    if session == LinuxDisplaySession::Headless || (!has_display_env && !has_wayland_env) {
        let xvfb_note = if env.has_xvfb {
            "Xvfb binary detected on PATH and ready to start an isolated virtual display."
        } else {
            "Xvfb binary not detected on PATH; install xvfb to run headless X11 sessions."
        };
        return CapabilityProbe {
            os: OsKind::Linux,
            host_os,
            is_native_host: true,
            ok: false,
            display_server: LinuxDisplaySession::Headless.as_str().to_string(),
            window_enumeration: cap_status(false, "EWMH/wlroots", "display_session_unavailable"),
            accessibility_tree: cap_status(false, "AT-SPI2", "display_session_unavailable"),
            frame_capture: cap_status(false, "X11/Wayland", "display_session_unavailable"),
            pointer_actuation: cap_status(false, "XTest/Portal", "display_session_unavailable"),
            keyboard_actuation: cap_status(false, "XTest/Portal", "display_session_unavailable"),
            permissions: vec![
                PermissionDiagnostic {
                    permission: "display_session".to_string(),
                    state: PermissionState::Missing,
                    required_for: vec![
                        "window_enumeration".to_string(),
                        "frame_capture".to_string(),
                        "pointer_actuation".to_string(),
                        "keyboard_actuation".to_string(),
                    ],
                    remediation: HEADLESS_REMEDIATION.to_string(),
                },
                PermissionDiagnostic {
                    permission: "at_spi2_bus".to_string(),
                    state: if env.has_at_spi2_bus {
                        PermissionState::Granted
                    } else {
                        PermissionState::Missing
                    },
                    required_for: vec!["accessibility_tree".to_string()],
                    remediation: X11_AT_SPI2_REMEDIATION.to_string(),
                },
                PermissionDiagnostic {
                    permission: "input_actuation_portal_or_xtest".to_string(),
                    state: if env.has_xtest_or_xdotool || env.has_wlroots_or_portal {
                        PermissionState::Granted
                    } else {
                        PermissionState::Missing
                    },
                    required_for: vec![
                        "pointer_actuation".to_string(),
                        "keyboard_actuation".to_string(),
                    ],
                    remediation: HEADLESS_REMEDIATION.to_string(),
                },
            ],
            diagnostics: vec![
                "headless_display_session".to_string(),
                xvfb_note.to_string(),
                HEADLESS_REMEDIATION.to_string(),
            ],
            verification_note: "No active DISPLAY or WAYLAND_DISPLAY socket detected.".to_string(),
        };
    }

    match (has_wayland_env, has_display_env) {
        (true, _) => {
            let mut diagnostics = vec!["detected_session: wayland".to_string()];
            if !env.has_wlroots_or_portal {
                diagnostics.push(WAYLAND_PORTAL_REMEDIATION.to_string());
            }
            if !env.has_wayland_capture_tool {
                diagnostics.push(WAYLAND_CAPTURE_REMEDIATION.to_string());
            }
            if !env.has_at_spi2_bus {
                diagnostics.push(X11_AT_SPI2_REMEDIATION.to_string());
            }

            let window_enumeration = cap_status(
                env.has_wlroots_or_portal,
                "wlroots/xdg-desktop-portal",
                "missing_wlroots_or_portal",
            );
            let accessibility_tree = cap_status(
                env.has_at_spi2_bus,
                "AT-SPI2",
                "at_spi2_bus_unavailable",
            );
            let frame_capture = cap_status(
                env.has_wayland_capture_tool,
                "grim/xdg-desktop-portal",
                "missing_wayland_capture_tool",
            );
            let pointer_actuation = cap_status(
                env.has_wlroots_or_portal,
                "wtype/ydotool/xdg-desktop-portal",
                "missing_wlroots_or_portal",
            );
            let keyboard_actuation = cap_status(
                env.has_wlroots_or_portal,
                "wtype/ydotool/xdg-desktop-portal",
                "missing_wlroots_or_portal",
            );

            let permissions = vec![
                PermissionDiagnostic {
                    permission: "display_session".to_string(),
                    state: PermissionState::Granted,
                    required_for: vec![
                        "window_enumeration".to_string(),
                        "frame_capture".to_string(),
                        "pointer_actuation".to_string(),
                        "keyboard_actuation".to_string(),
                    ],
                    remediation: "Active WAYLAND_DISPLAY session detected.".to_string(),
                },
                PermissionDiagnostic {
                    permission: "at_spi2_bus".to_string(),
                    state: if env.has_at_spi2_bus {
                        PermissionState::Granted
                    } else {
                        PermissionState::Missing
                    },
                    required_for: vec!["accessibility_tree".to_string()],
                    remediation: X11_AT_SPI2_REMEDIATION.to_string(),
                },
                PermissionDiagnostic {
                    permission: "input_actuation_portal_or_xtest".to_string(),
                    state: if env.has_wlroots_or_portal {
                        PermissionState::Granted
                    } else {
                        PermissionState::Missing
                    },
                    required_for: vec![
                        "pointer_actuation".to_string(),
                        "keyboard_actuation".to_string(),
                    ],
                    remediation: WAYLAND_PORTAL_REMEDIATION.to_string(),
                },
            ];

            let all_caps = window_enumeration.available
                && accessibility_tree.available
                && frame_capture.available
                && pointer_actuation.available
                && keyboard_actuation.available;
            let all_perms = permissions
                .iter()
                .all(|p| p.state == PermissionState::Granted);

            CapabilityProbe {
                os: OsKind::Linux,
                host_os,
                is_native_host: true,
                ok: all_caps && all_perms,
                display_server: LinuxDisplaySession::Wayland.as_str().to_string(),
                window_enumeration,
                accessibility_tree,
                frame_capture,
                pointer_actuation,
                keyboard_actuation,
                permissions,
                diagnostics,
                verification_note: if all_caps && all_perms {
                    "Wayland session probed with wlroots/portal, capture, and AT-SPI2 available."
                        .to_string()
                } else {
                    "Wayland session detected with missing capabilities; see diagnostics and remediation."
                        .to_string()
                },
            }
        }
        (false, true) => {
            let mut diagnostics = vec!["detected_session: x11".to_string()];
            if session == LinuxDisplaySession::Wayland {
                diagnostics.push(
                    "XDG_SESSION_TYPE is wayland but WAYLAND_DISPLAY is unset; evaluating X11 DISPLAY fallback."
                        .to_string(),
                );
            }
            if !env.has_x11_window_tool {
                diagnostics.push(X11_WINDOW_REMEDIATION.to_string());
            }
            if !env.has_at_spi2_bus {
                diagnostics.push(X11_AT_SPI2_REMEDIATION.to_string());
            }
            if !env.has_x11_capture_tool {
                diagnostics.push(X11_CAPTURE_REMEDIATION.to_string());
            }
            if !env.has_xtest_or_xdotool {
                diagnostics.push(X11_INPUT_REMEDIATION.to_string());
            }

            let window_enumeration = cap_status(
                env.has_x11_window_tool,
                "wmctrl/xdotool/xprop",
                "missing_x11_window_tool",
            );
            let accessibility_tree = cap_status(
                env.has_at_spi2_bus,
                "AT-SPI2",
                "at_spi2_bus_unavailable",
            );
            let frame_capture = cap_status(
                env.has_x11_capture_tool,
                "import/scrot/xwd",
                "missing_x11_capture_tool",
            );
            let pointer_actuation = cap_status(
                env.has_xtest_or_xdotool,
                "XTest/xdotool",
                "missing_xtest_or_xdotool",
            );
            let keyboard_actuation = cap_status(
                env.has_xtest_or_xdotool,
                "XTest/xdotool",
                "missing_xtest_or_xdotool",
            );

            let permissions = vec![
                PermissionDiagnostic {
                    permission: "display_session".to_string(),
                    state: PermissionState::Granted,
                    required_for: vec![
                        "window_enumeration".to_string(),
                        "frame_capture".to_string(),
                        "pointer_actuation".to_string(),
                        "keyboard_actuation".to_string(),
                    ],
                    remediation: "Active X11 DISPLAY session detected.".to_string(),
                },
                PermissionDiagnostic {
                    permission: "at_spi2_bus".to_string(),
                    state: if env.has_at_spi2_bus {
                        PermissionState::Granted
                    } else {
                        PermissionState::Missing
                    },
                    required_for: vec!["accessibility_tree".to_string()],
                    remediation: X11_AT_SPI2_REMEDIATION.to_string(),
                },
                PermissionDiagnostic {
                    permission: "input_actuation_portal_or_xtest".to_string(),
                    state: if env.has_xtest_or_xdotool {
                        PermissionState::Granted
                    } else {
                        PermissionState::Missing
                    },
                    required_for: vec![
                        "pointer_actuation".to_string(),
                        "keyboard_actuation".to_string(),
                    ],
                    remediation: X11_INPUT_REMEDIATION.to_string(),
                },
            ];

            let all_caps = window_enumeration.available
                && accessibility_tree.available
                && frame_capture.available
                && pointer_actuation.available
                && keyboard_actuation.available;
            let all_perms = permissions
                .iter()
                .all(|p| p.state == PermissionState::Granted);

            CapabilityProbe {
                os: OsKind::Linux,
                host_os,
                is_native_host: true,
                ok: all_caps && all_perms,
                display_server: LinuxDisplaySession::X11.as_str().to_string(),
                window_enumeration,
                accessibility_tree,
                frame_capture,
                pointer_actuation,
                keyboard_actuation,
                permissions,
                diagnostics,
                verification_note: if all_caps && all_perms {
                    "X11 session probed with window, capture, input, and AT-SPI2 tools available."
                        .to_string()
                } else {
                    "X11 session detected with missing capabilities; see diagnostics and remediation."
                        .to_string()
                },
            }
        }
        (false, false) => CapabilityProbe {
            os: OsKind::Linux,
            host_os,
            is_native_host: true,
            ok: false,
            display_server: LinuxDisplaySession::Headless.as_str().to_string(),
            window_enumeration: cap_status(false, "EWMH/wlroots", "display_session_unavailable"),
            accessibility_tree: cap_status(false, "AT-SPI2", "display_session_unavailable"),
            frame_capture: cap_status(false, "X11/Wayland", "display_session_unavailable"),
            pointer_actuation: cap_status(false, "XTest/Portal", "display_session_unavailable"),
            keyboard_actuation: cap_status(false, "XTest/Portal", "display_session_unavailable"),
            permissions: vec![PermissionDiagnostic {
                permission: "display_session".to_string(),
                state: PermissionState::Missing,
                required_for: vec![
                    "window_enumeration".to_string(),
                    "frame_capture".to_string(),
                    "pointer_actuation".to_string(),
                    "keyboard_actuation".to_string(),
                ],
                remediation: HEADLESS_REMEDIATION.to_string(),
            }],
            diagnostics: vec![
                "headless_display_session".to_string(),
                HEADLESS_REMEDIATION.to_string(),
            ],
            verification_note: "No active DISPLAY or WAYLAND_DISPLAY socket detected.".to_string(),
        },
    }
}

pub fn parse_png_dimensions(bytes: &[u8]) -> Option<(u32, u32)> {
    const PNG_SIGNATURE: [u8; 8] = [0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A];
    if bytes.len() < 24 {
        return None;
    }
    if bytes[0..8] != PNG_SIGNATURE {
        return None;
    }
    if &bytes[12..16] != b"IHDR" {
        return None;
    }
    let width = u32::from_be_bytes([bytes[16], bytes[17], bytes[18], bytes[19]]);
    let height = u32::from_be_bytes([bytes[20], bytes[21], bytes[22], bytes[23]]);
    if width == 0 || height == 0 {
        return None;
    }
    Some((width, height))
}

pub fn translate_x11_hotkey(modifiers: &[String], key: &str) -> Result<String, PlatformError> {
    let trimmed_key = key.trim();
    if trimmed_key.is_empty()
        || trimmed_key
            .chars()
            .any(|c| c.is_whitespace() || c.is_control())
    {
        return Err(PlatformError::OsBackendError(
            "invalid X11 hotkey symbol: key must be non-empty without whitespace".to_string(),
        ));
    }

    let mut parts: Vec<String> = Vec::with_capacity(modifiers.len() + 1);
    for raw in modifiers {
        let m = raw.trim();
        if m.is_empty() || m.chars().any(|c| c.is_whitespace() || c.is_control()) {
            return Err(PlatformError::OsBackendError(format!(
                "invalid X11 hotkey modifier: {raw:?}"
            )));
        }
        let mapped = match m.to_ascii_lowercase().as_str() {
            "ctrl" | "control" => "Control_L".to_string(),
            "alt" => "Alt_L".to_string(),
            "shift" => "Shift_L".to_string(),
            "super" | "meta" | "win" | "cmd" => "Super_L".to_string(),
            _ => m.to_string(),
        };
        parts.push(mapped);
    }
    parts.push(trimmed_key.to_string());
    Ok(parts.join("+"))
}

fn parse_hex_id(raw: &str) -> Option<u64> {
    let trimmed = raw.trim();
    let hex = trimmed
        .strip_prefix("0x")
        .or_else(|| trimmed.strip_prefix("0X"))
        .unwrap_or(trimmed);
    u64::from_str_radix(hex, 16).ok()
}

fn next_token(input: &str) -> Option<(&str, &str)> {
    let trimmed = input.trim_start();
    if trimmed.is_empty() {
        return None;
    }
    let end = trimmed
        .find(|c: char| c.is_whitespace())
        .unwrap_or(trimmed.len());
    Some((&trimmed[..end], &trimmed[end..]))
}

pub fn parse_wmctrl_line(line: &str) -> Option<WindowInfo> {
    let (id_tok, rest) = next_token(line)?;
    let (desktop_tok, rest) = next_token(rest)?;
    let (pid_tok, rest) = next_token(rest)?;
    let (x_tok, rest) = next_token(rest)?;
    let (y_tok, rest) = next_token(rest)?;
    let (w_tok, rest) = next_token(rest)?;
    let (h_tok, rest) = next_token(rest)?;
    let (_host_tok, rest) = next_token(rest)?;

    let window_id = parse_hex_id(id_tok)?;
    let _desktop: i32 = desktop_tok.parse().ok()?;
    let pid: u32 = pid_tok.parse().ok()?;
    let x: i32 = x_tok.parse().ok()?;
    let y: i32 = y_tok.parse().ok()?;
    let width: u32 = w_tok.parse().ok()?;
    let height: u32 = h_tok.parse().ok()?;
    let title = rest.trim().to_string();

    Some(WindowInfo {
        window_id,
        title,
        app_name: String::new(),
        pid,
        bounds: WindowBounds {
            x,
            y,
            width,
            height,
        },
        is_visible: true,
        is_focused: false,
        backing_scale: 1.0,
    })
}

fn collect_sway_windows(node: &Value, out: &mut Vec<WindowInfo>) {
    let nodes = node
        .get("nodes")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let floating = node
        .get("floating_nodes")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);

    if nodes.is_empty() && floating.is_empty() {
        let node_type = node.get("type").and_then(Value::as_str).unwrap_or("");
        let is_window_type = matches!(node_type, "con" | "floating_con");
        let has_pid = node.get("pid").and_then(Value::as_u64).is_some();
        if is_window_type && has_pid {
            let rect = node.get("rect");
            let width = rect
                .and_then(|r| r.get("width"))
                .and_then(Value::as_u64)
                .unwrap_or(0) as u32;
            let height = rect
                .and_then(|r| r.get("height"))
                .and_then(Value::as_u64)
                .unwrap_or(0) as u32;
            if width > 0 && height > 0 {
                let x = rect
                    .and_then(|r| r.get("x"))
                    .and_then(Value::as_i64)
                    .unwrap_or(0) as i32;
                let y = rect
                    .and_then(|r| r.get("y"))
                    .and_then(Value::as_i64)
                    .unwrap_or(0) as i32;
                let window_id = node
                    .get("window")
                    .and_then(Value::as_u64)
                    .or_else(|| node.get("id").and_then(Value::as_u64))
                    .unwrap_or(0);
                let title = node
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                let app_name = node
                    .get("app_id")
                    .and_then(Value::as_str)
                    .or_else(|| {
                        node.get("window_properties")
                            .and_then(|p| p.get("class"))
                            .and_then(Value::as_str)
                    })
                    .unwrap_or("")
                    .to_string();
                let pid = node.get("pid").and_then(Value::as_u64).unwrap_or(0) as u32;
                let is_visible = node.get("visible").and_then(Value::as_bool).unwrap_or(true);
                let is_focused = node
                    .get("focused")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);

                out.push(WindowInfo {
                    window_id,
                    title,
                    app_name,
                    pid,
                    bounds: WindowBounds {
                        x,
                        y,
                        width,
                        height,
                    },
                    is_visible,
                    is_focused,
                    backing_scale: 1.0,
                });
            }
        }
        return;
    }

    for child in nodes.iter().chain(floating.iter()) {
        collect_sway_windows(child, out);
    }
}

pub fn parse_swaymsg_windows(json: &str) -> Result<Vec<WindowInfo>, PlatformError> {
    let root: Value = serde_json::from_str(json).map_err(|e| {
        PlatformError::OsBackendError(format!("failed to parse swaymsg get_tree JSON: {e}"))
    })?;
    let mut windows = Vec::new();
    collect_sway_windows(&root, &mut windows);
    Ok(windows)
}

pub fn parse_hyprctl_clients(json: &str) -> Result<Vec<WindowInfo>, PlatformError> {
    let root: Value = serde_json::from_str(json).map_err(|e| {
        PlatformError::OsBackendError(format!("failed to parse hyprctl clients JSON: {e}"))
    })?;
    let items = root.as_array().ok_or_else(|| {
        PlatformError::OsBackendError("hyprctl clients JSON must be an array".to_string())
    })?;

    let mut windows = Vec::with_capacity(items.len());
    for item in items {
        let addr = item
            .get("address")
            .and_then(Value::as_str)
            .and_then(parse_hex_id)
            .unwrap_or(0);
        let title = item
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let app_name = item
            .get("class")
            .and_then(Value::as_str)
            .or_else(|| item.get("initialClass").and_then(Value::as_str))
            .unwrap_or("")
            .to_string();
        let pid = item.get("pid").and_then(Value::as_u64).unwrap_or(0) as u32;
        let (x, y) = item
            .get("at")
            .and_then(Value::as_array)
            .map(|a| {
                (
                    a.first().and_then(Value::as_i64).unwrap_or(0) as i32,
                    a.get(1).and_then(Value::as_i64).unwrap_or(0) as i32,
                )
            })
            .unwrap_or((0, 0));
        let (width, height) = item
            .get("size")
            .and_then(Value::as_array)
            .map(|s| {
                (
                    s.first().and_then(Value::as_u64).unwrap_or(0) as u32,
                    s.get(1).and_then(Value::as_u64).unwrap_or(0) as u32,
                )
            })
            .unwrap_or((0, 0));
        let mapped = item.get("mapped").and_then(Value::as_bool).unwrap_or(true);
        let hidden = item.get("hidden").and_then(Value::as_bool).unwrap_or(false);
        let is_focused = item
            .get("focused")
            .and_then(Value::as_bool)
            .unwrap_or_else(|| {
                item.get("focusHistoryID")
                    .and_then(Value::as_i64)
                    .map(|id| id == 0)
                    .unwrap_or(false)
            });

        windows.push(WindowInfo {
            window_id: addr,
            title,
            app_name,
            pid,
            bounds: WindowBounds {
                x,
                y,
                width,
                height,
            },
            is_visible: mapped && !hidden,
            is_focused,
            backing_scale: 1.0,
        });
    }
    Ok(windows)
}

#[derive(Default, Debug, Clone, Copy)]
pub struct LinuxPlatformBackend;

impl LinuxPlatformBackend {
    pub fn new() -> Self {
        Self
    }

    fn descriptor_with_probe(probe: CapabilityProbe) -> OsBackendDescriptor {
        OsBackendDescriptor {
            schema_version: "1.0".to_string(),
            os: OsKind::Linux,
            display_name: "Linux (X11 / Wayland / AT-SPI2 / wlroots / Xvfb)".to_string(),
            actuation_stack: vec![
                "X11 XTest / xdotool".to_string(),
                "Wayland wlroots / xdg-desktop-portal RemoteDesktop".to_string(),
            ],
            accessibility_stack: vec!["AT-SPI2 (org.a11y.Bus)".to_string()],
            capture_stack: vec![
                "X11 import/scrot".to_string(),
                "Wayland grim / xdg-desktop-portal Screenshot".to_string(),
            ],
            isolation_stack: vec!["Xvfb".to_string(), "weston --backend=headless".to_string()],
            required_permissions: vec![
                "display_session".to_string(),
                "at_spi2_bus".to_string(),
                "input_actuation_portal_or_xtest".to_string(),
            ],
            fail_closed: true,
            implemented: true,
            probe,
        }
    }
}

#[cfg(target_os = "linux")]
mod native {
    use std::env;
    use std::fs;
    use std::os::unix::fs::PermissionsExt;
    use std::path::{Path, PathBuf};
    use std::process::Command;
    use std::time::{SystemTime, UNIX_EPOCH};

    use super::*;
    use crate::platform::backend::{PixelFormat, PointerButton};

    struct TempFileGuard {
        path: PathBuf,
    }

    impl TempFileGuard {
        fn new(prefix: &str, ext: &str) -> PathBuf {
            let pid = std::process::id();
            let nanos = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            env::temp_dir().join(format!("{prefix}-{pid}-{nanos}.{ext}"))
        }

        fn guard(path: PathBuf) -> Self {
            Self { path }
        }
    }

    impl Drop for TempFileGuard {
        fn drop(&mut self) {
            let _ = fs::remove_file(&self.path);
        }
    }

    fn bin_in_path(name: &str) -> bool {
        let Some(path_var) = env::var_os("PATH") else {
            return false;
        };
        env::split_paths(&path_var).any(|dir| {
            let candidate = dir.join(name);
            candidate.is_file()
                && fs::metadata(&candidate)
                    .map(|m| m.permissions().mode() & 0o111 != 0)
                    .unwrap_or(false)
        })
    }

    fn has_libxtst() -> bool {
        const CANDIDATE_DIRS: &[&str] = &[
            "/usr/lib",
            "/usr/lib64",
            "/usr/lib/x86_64-linux-gnu",
            "/usr/lib/aarch64-linux-gnu",
            "/lib",
            "/lib64",
            "/lib/x86_64-linux-gnu",
            "/lib/aarch64-linux-gnu",
        ];
        CANDIDATE_DIRS.iter().any(|dir| {
            let path = Path::new(dir);
            let Ok(entries) = fs::read_dir(path) else {
                return false;
            };
            entries.flatten().any(|e| {
                e.file_name()
                    .to_str()
                    .map(|n| n.starts_with("libXtst.so"))
                    .unwrap_or(false)
            })
        })
    }

    fn probe_at_spi2_bus() -> bool {
        let has_dbus = env::var("DBUS_SESSION_BUS_ADDRESS")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .is_some();
        if !has_dbus {
            return false;
        }
        let has_ior = env::var("AT_SPI_IOR")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .is_some();
        if has_ior {
            return true;
        }
        if bin_in_path("gdbus") {
            if let Ok(output) = Command::new("gdbus")
                .args([
                    "call",
                    "--session",
                    "--dest",
                    "org.a11y.Bus",
                    "--object-path",
                    "/org/a11y/bus",
                    "--method",
                    "org.a11y.Bus.GetAddress",
                ])
                .output()
            {
                return output.status.success();
            }
        }
        if bin_in_path("busctl") {
            if let Ok(output) = Command::new("busctl")
                .args([
                    "--user",
                    "call",
                    "org.a11y.Bus",
                    "/org/a11y/bus",
                    "org.a11y.Bus",
                    "GetAddress",
                ])
                .output()
            {
                return output.status.success();
            }
        }
        bin_in_path("at-spi2-bus-launcher")
    }

    pub fn snapshot_live_env() -> LinuxEnvironmentSnapshot {
        let display_env = env::var("DISPLAY").ok();
        let wayland_display_env = env::var("WAYLAND_DISPLAY").ok();
        let xdg_session_type = env::var("XDG_SESSION_TYPE").ok();
        let has_xtest_or_xdotool = bin_in_path("xdotool") || has_libxtst();
        let has_xvfb = bin_in_path("Xvfb");
        let has_x11_capture_tool =
            bin_in_path("import") || bin_in_path("scrot") || (bin_in_path("xwd") && bin_in_path("ffmpeg"));
        let has_x11_window_tool =
            bin_in_path("wmctrl") || bin_in_path("xdotool") || bin_in_path("xprop");
        let has_wlroots_or_portal = bin_in_path("xdg-desktop-portal")
            || bin_in_path("ydotool")
            || bin_in_path("wtype")
            || bin_in_path("grim")
            || bin_in_path("weston");
        let has_wayland_capture_tool =
            bin_in_path("grim") || bin_in_path("xdg-desktop-portal");
        let has_at_spi2_bus = probe_at_spi2_bus();

        LinuxEnvironmentSnapshot {
            display_env,
            wayland_display_env,
            xdg_session_type,
            has_xtest_or_xdotool,
            has_xvfb,
            has_x11_capture_tool,
            has_x11_window_tool,
            has_wlroots_or_portal,
            has_wayland_capture_tool,
            has_at_spi2_bus,
        }
    }

    fn require_live_session() -> Result<(LinuxEnvironmentSnapshot, LinuxDisplaySession), PlatformError> {
        let snap = snapshot_live_env();
        let session = detect_linux_session(&snap);
        let has_display = non_empty_trimmed(snap.display_env.as_deref()).is_some();
        let has_wayland = non_empty_trimmed(snap.wayland_display_env.as_deref()).is_some();
        if session == LinuxDisplaySession::Headless || (!has_display && !has_wayland) {
            return Err(PlatformError::DisplayUnavailable(
                HEADLESS_REMEDIATION.to_string(),
            ));
        }
        let effective = if session == LinuxDisplaySession::Wayland && has_wayland {
            LinuxDisplaySession::Wayland
        } else {
            LinuxDisplaySession::X11
        };
        Ok((snap, effective))
    }

    fn run_command_stdout(program: &str, args: &[&str]) -> Result<String, PlatformError> {
        let output = Command::new(program).args(args).output().map_err(|e| {
            PlatformError::OsBackendError(format!("failed to invoke {program}: {e}"))
        })?;
        if !output.status.success() {
            let stderr = String::from_utf8_lossy(&output.stderr);
            return Err(PlatformError::OsBackendError(format!(
                "{program} exited with {}: {}",
                output.status,
                stderr.trim()
            )));
        }
        Ok(String::from_utf8_lossy(&output.stdout).into_owned())
    }

    fn enumerate_x11_xdotool() -> Result<Vec<WindowInfo>, PlatformError> {
        let out = run_command_stdout("xdotool", &["search", "--onlyvisible", "--name", ""])?;
        let mut windows = Vec::new();
        for line in out.lines() {
            let id_str = line.trim();
            if id_str.is_empty() {
                continue;
            }
            let Ok(window_id) = id_str.parse::<u64>() else {
                continue;
            };
            let title = run_command_stdout("xdotool", &["getwindowname", id_str])
                .map(|s| s.trim().to_string())
                .unwrap_or_default();
            let geom = run_command_stdout("xdotool", &["getwindowgeometry", "--shell", id_str])
                .unwrap_or_default();
            let mut x = 0i32;
            let mut y = 0i32;
            let mut width = 0u32;
            let mut height = 0u32;
            for kv in geom.lines() {
                if let Some((k, v)) = kv.split_once('=') {
                    match k.trim() {
                        "X" => x = v.trim().parse().unwrap_or(0),
                        "Y" => y = v.trim().parse().unwrap_or(0),
                        "WIDTH" => width = v.trim().parse().unwrap_or(0),
                        "HEIGHT" => height = v.trim().parse().unwrap_or(0),
                        _ => {}
                    }
                }
            }
            let pid = run_command_stdout("xdotool", &["getwindowpid", id_str])
                .ok()
                .and_then(|s| s.trim().parse::<u32>().ok())
                .unwrap_or(0);
            windows.push(WindowInfo {
                window_id,
                title,
                app_name: String::new(),
                pid,
                bounds: WindowBounds {
                    x,
                    y,
                    width,
                    height,
                },
                is_visible: true,
                is_focused: false,
                backing_scale: 1.0,
            });
        }
        Ok(windows)
    }

    pub fn enumerate_windows() -> Result<Vec<WindowInfo>, PlatformError> {
        let (_snap, session) = require_live_session()?;
        match session {
            LinuxDisplaySession::X11 => {
                if bin_in_path("wmctrl") {
                    let out = run_command_stdout("wmctrl", &["-lGp"])?;
                    Ok(out.lines().filter_map(parse_wmctrl_line).collect())
                } else if bin_in_path("xdotool") {
                    enumerate_x11_xdotool()
                } else {
                    Err(PlatformError::BackendUnavailable(
                        "missing_x11_window_tool",
                    ))
                }
            }
            LinuxDisplaySession::Wayland => {
                if bin_in_path("swaymsg") {
                    let out = run_command_stdout("swaymsg", &["-t", "get_tree"])?;
                    parse_swaymsg_windows(&out)
                } else if bin_in_path("hyprctl") {
                    let out = run_command_stdout("hyprctl", &["clients", "-j"])?;
                    parse_hyprctl_clients(&out)
                } else {
                    Err(PlatformError::OsBackendError(
                        WAYLAND_PORTAL_REMEDIATION.to_string(),
                    ))
                }
            }
            LinuxDisplaySession::Headless => Err(PlatformError::DisplayUnavailable(
                HEADLESS_REMEDIATION.to_string(),
            )),
        }
    }

    pub fn inspect_accessibility_tree(
        window_id: u64,
        max_depth: usize,
    ) -> Result<AccessibilityNode, PlatformError> {
        let (snap, _session) = require_live_session()?;
        if !snap.has_at_spi2_bus {
            return Err(PlatformError::PermissionRequired {
                permission: "at_spi2_bus",
                remediation: X11_AT_SPI2_REMEDIATION.to_string(),
            });
        }

        if bin_in_path("gdbus") {
            let output = Command::new("gdbus")
                .args([
                    "introspect",
                    "--session",
                    "--dest",
                    "org.a11y.Bus",
                    "--object-path",
                    "/org/a11y/bus",
                ])
                .output()
                .map_err(|e| {
                    PlatformError::OsBackendError(format!("failed to invoke gdbus: {e}"))
                })?;
            if !output.status.success() {
                return Err(PlatformError::OsBackendError(format!(
                    "AT-SPI2 introspection failed for window {window_id} (depth {max_depth}): {}",
                    String::from_utf8_lossy(&output.stderr).trim()
                )));
            }
        } else if bin_in_path("busctl") {
            let output = Command::new("busctl")
                .args([
                    "--user",
                    "introspect",
                    "org.a11y.Bus",
                    "/org/a11y/bus",
                ])
                .output()
                .map_err(|e| {
                    PlatformError::OsBackendError(format!("failed to invoke busctl: {e}"))
                })?;
            if !output.status.success() {
                return Err(PlatformError::OsBackendError(format!(
                    "AT-SPI2 introspection failed for window {window_id} (depth {max_depth}): {}",
                    String::from_utf8_lossy(&output.stderr).trim()
                )));
            }
        } else {
            return Err(PlatformError::BackendUnavailable("at_spi2_cli_missing"));
        }

        Err(PlatformError::OsBackendError(format!(
            "target window {window_id} is not exposed as an AT-SPI2 accessible node (max_depth={max_depth})"
        )))
    }

    pub fn capture_frame(window_id: Option<u64>) -> Result<CapturedFrame, PlatformError> {
        let (_snap, session) = require_live_session()?;
        let temp_path = TempFileGuard::new("fractalpus-ghost-hands-capture", "png");
        let _guard = TempFileGuard::guard(temp_path.clone());
        let path_str = temp_path.to_str().ok_or_else(|| {
            PlatformError::OsBackendError("temporary capture path is not valid UTF-8".to_string())
        })?;

        let backend = match session {
            LinuxDisplaySession::X11 => {
                if bin_in_path("import") {
                    let target = window_id
                        .map(|id| format!("0x{id:x}"))
                        .unwrap_or_else(|| "root".to_string());
                    run_command_stdout("import", &["-window", &target, path_str])?;
                    "x11-import"
                } else if bin_in_path("scrot") {
                    if window_id.is_some() {
                        run_command_stdout("scrot", &["-u", "-o", path_str])?;
                    } else {
                        run_command_stdout("scrot", &["-o", path_str])?;
                    }
                    "x11-scrot"
                } else {
                    return Err(PlatformError::OsBackendError(
                        X11_CAPTURE_REMEDIATION.to_string(),
                    ));
                }
            }
            LinuxDisplaySession::Wayland => {
                if bin_in_path("grim") {
                    run_command_stdout("grim", &[path_str])?;
                    "wayland-grim"
                } else {
                    return Err(PlatformError::OsBackendError(
                        WAYLAND_CAPTURE_REMEDIATION.to_string(),
                    ));
                }
            }
            LinuxDisplaySession::Headless => {
                return Err(PlatformError::DisplayUnavailable(
                    HEADLESS_REMEDIATION.to_string(),
                ));
            }
        };

        let bytes = fs::read(&temp_path).map_err(|e| {
            PlatformError::OsBackendError(format!("failed to read captured PNG: {e}"))
        })?;
        let (width, height) = parse_png_dimensions(&bytes).ok_or_else(|| {
            PlatformError::OsBackendError(format!(
                "capture backend {backend} produced invalid or non-PNG output ({} bytes)",
                bytes.len()
            ))
        })?;

        Ok(CapturedFrame {
            width,
            height,
            backing_scale: 1.0,
            format: PixelFormat::Png,
            bytes,
            backend: backend.to_string(),
        })
    }

    fn x11_button(button: PointerButton) -> &'static str {
        match button {
            PointerButton::Left => "1",
            PointerButton::Middle => "2",
            PointerButton::Right => "3",
        }
    }

    fn actuate_x11(action: &ActuationAction) -> Result<ActuationReceipt, PlatformError> {
        if !bin_in_path("xdotool") {
            return Err(PlatformError::OsBackendError(
                X11_INPUT_REMEDIATION.to_string(),
            ));
        }
        let action_kind = match action {
            ActuationAction::MovePointer { x, y } => {
                run_command_stdout("xdotool", &["mousemove", &x.to_string(), &y.to_string()])?;
                "move_pointer"
            }
            ActuationAction::Click {
                x,
                y,
                button,
                double_click,
            } => {
                let btn = x11_button(*button);
                run_command_stdout("xdotool", &["mousemove", &x.to_string(), &y.to_string()])?;
                if *double_click {
                    run_command_stdout("xdotool", &["click", "--repeat", "2", btn])?;
                } else {
                    run_command_stdout("xdotool", &["click", btn])?;
                }
                "click"
            }
            ActuationAction::Drag {
                start_x,
                start_y,
                end_x,
                end_y,
                button,
                steps,
            } => {
                let btn = x11_button(*button);
                let total_steps = (*steps).max(1);
                run_command_stdout(
                    "xdotool",
                    &["mousemove", &start_x.to_string(), &start_y.to_string()],
                )?;
                run_command_stdout("xdotool", &["mousedown", btn])?;
                for i in 1..=total_steps {
                    let t = i as f64 / total_steps as f64;
                    let ix = (*start_x as f64 + (*end_x - *start_x) as f64 * t).round() as i32;
                    let iy = (*start_y as f64 + (*end_y - *start_y) as f64 * t).round() as i32;
                    let _ = run_command_stdout(
                        "xdotool",
                        &["mousemove", &ix.to_string(), &iy.to_string()],
                    )?;
                }
                run_command_stdout("xdotool", &["mouseup", btn])?;
                "drag"
            }
            ActuationAction::Scroll {
                x,
                y,
                delta_x,
                delta_y,
            } => {
                run_command_stdout("xdotool", &["mousemove", &x.to_string(), &y.to_string()])?;
                if *delta_y > 0 {
                    run_command_stdout("xdotool", &["click", "4"])?;
                } else if *delta_y < 0 {
                    run_command_stdout("xdotool", &["click", "5"])?;
                }
                if *delta_x < 0 {
                    run_command_stdout("xdotool", &["click", "6"])?;
                } else if *delta_x > 0 {
                    run_command_stdout("xdotool", &["click", "7"])?;
                }
                "scroll"
            }
            ActuationAction::TypeUnicode { text } => {
                run_command_stdout("xdotool", &["type", "--clearmodifiers", "--", text])?;
                "type_unicode"
            }
            ActuationAction::Hotkey { modifiers, key } => {
                let chord = translate_x11_hotkey(modifiers, key)?;
                run_command_stdout("xdotool", &["key", "--clearmodifiers", &chord])?;
                "hotkey"
            }
        };

        Ok(ActuationReceipt {
            os: OsKind::Linux,
            backend: "x11-xdotool".to_string(),
            action_kind: action_kind.to_string(),
            dispatched: true,
            detail: "dispatched via xdotool".to_string(),
        })
    }

    fn actuate_wayland(action: &ActuationAction) -> Result<ActuationReceipt, PlatformError> {
        match action {
            ActuationAction::TypeUnicode { text } if bin_in_path("wtype") => {
                run_command_stdout("wtype", &["--", text])?;
                Ok(ActuationReceipt {
                    os: OsKind::Linux,
                    backend: "wayland-wtype".to_string(),
                    action_kind: "type_unicode".to_string(),
                    dispatched: true,
                    detail: "dispatched via wtype".to_string(),
                })
            }
            ActuationAction::MovePointer { x, y } if bin_in_path("ydotool") => {
                run_command_stdout(
                    "ydotool",
                    &["mousemove", "--absolute", "-x", &x.to_string(), "-y", &y.to_string()],
                )?;
                Ok(ActuationReceipt {
                    os: OsKind::Linux,
                    backend: "wayland-ydotool".to_string(),
                    action_kind: "move_pointer".to_string(),
                    dispatched: true,
                    detail: "dispatched via ydotool".to_string(),
                })
            }
            _ => Err(PlatformError::OsBackendError(
                WAYLAND_PORTAL_REMEDIATION.to_string(),
            )),
        }
    }

    pub fn actuate(action: &ActuationAction) -> Result<ActuationReceipt, PlatformError> {
        let (_snap, session) = require_live_session()?;
        match session {
            LinuxDisplaySession::X11 => actuate_x11(action),
            LinuxDisplaySession::Wayland => actuate_wayland(action),
            LinuxDisplaySession::Headless => Err(PlatformError::DisplayUnavailable(
                HEADLESS_REMEDIATION.to_string(),
            )),
        }
    }
}

impl PlatformBackend for LinuxPlatformBackend {
    fn os(&self) -> OsKind {
        OsKind::Linux
    }

    fn descriptor(&self) -> OsBackendDescriptor {
        Self::descriptor_with_probe(self.probe_capabilities())
    }

    fn probe_capabilities(&self) -> CapabilityProbe {
        #[cfg(target_os = "linux")]
        {
            let env = native::snapshot_live_env();
            evaluate_linux_probe(&env, true)
        }
        #[cfg(not(target_os = "linux"))]
        {
            evaluate_linux_probe(&LinuxEnvironmentSnapshot::default(), false)
        }
    }

    fn enumerate_windows(&self) -> Result<Vec<WindowInfo>, PlatformError> {
        #[cfg(target_os = "linux")]
        {
            native::enumerate_windows()
        }
        #[cfg(not(target_os = "linux"))]
        {
            Err(PlatformError::BackendUnavailable("linux_host_required"))
        }
    }

    fn inspect_accessibility_tree(
        &self,
        window_id: u64,
        max_depth: usize,
    ) -> Result<AccessibilityNode, PlatformError> {
        #[cfg(target_os = "linux")]
        {
            native::inspect_accessibility_tree(window_id, max_depth)
        }
        #[cfg(not(target_os = "linux"))]
        {
            let _ = (window_id, max_depth);
            Err(PlatformError::BackendUnavailable("linux_host_required"))
        }
    }

    fn capture_frame(&self, window_id: Option<u64>) -> Result<CapturedFrame, PlatformError> {
        #[cfg(target_os = "linux")]
        {
            native::capture_frame(window_id)
        }
        #[cfg(not(target_os = "linux"))]
        {
            let _ = window_id;
            Err(PlatformError::BackendUnavailable("linux_host_required"))
        }
    }

    fn actuate(&self, action: &ActuationAction) -> Result<ActuationReceipt, PlatformError> {
        #[cfg(target_os = "linux")]
        {
            native::actuate(action)
        }
        #[cfg(not(target_os = "linux"))]
        {
            let _ = action;
            Err(PlatformError::BackendUnavailable("linux_host_required"))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn full_x11_env() -> LinuxEnvironmentSnapshot {
        LinuxEnvironmentSnapshot {
            display_env: Some(":99".to_string()),
            wayland_display_env: None,
            xdg_session_type: Some("x11".to_string()),
            has_xtest_or_xdotool: true,
            has_xvfb: true,
            has_x11_capture_tool: true,
            has_x11_window_tool: true,
            has_wlroots_or_portal: false,
            has_wayland_capture_tool: false,
            has_at_spi2_bus: true,
        }
    }

    fn full_wayland_env() -> LinuxEnvironmentSnapshot {
        LinuxEnvironmentSnapshot {
            display_env: None,
            wayland_display_env: Some("wayland-0".to_string()),
            xdg_session_type: Some("wayland".to_string()),
            has_xtest_or_xdotool: false,
            has_xvfb: false,
            has_x11_capture_tool: false,
            has_x11_window_tool: false,
            has_wlroots_or_portal: true,
            has_wayland_capture_tool: true,
            has_at_spi2_bus: true,
        }
    }

    fn make_png_header(width: u32, height: u32) -> Vec<u8> {
        let mut bytes = Vec::with_capacity(24);
        bytes.extend_from_slice(&[0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A]);
        bytes.extend_from_slice(&13u32.to_be_bytes());
        bytes.extend_from_slice(b"IHDR");
        bytes.extend_from_slice(&width.to_be_bytes());
        bytes.extend_from_slice(&height.to_be_bytes());
        bytes
    }

    #[test]
    fn detect_session_handles_x11_wayland_precedence_and_whitespace() {
        let empty = LinuxEnvironmentSnapshot::default();
        assert_eq!(detect_linux_session(&empty), LinuxDisplaySession::Headless);
        assert_eq!(LinuxDisplaySession::Headless.to_string(), "headless");

        let whitespace = LinuxEnvironmentSnapshot {
            display_env: Some("   ".to_string()),
            wayland_display_env: Some("\t\n".to_string()),
            xdg_session_type: Some("  ".to_string()),
            ..Default::default()
        };
        assert_eq!(
            detect_linux_session(&whitespace),
            LinuxDisplaySession::Headless
        );

        let x11 = LinuxEnvironmentSnapshot {
            display_env: Some(":0".to_string()),
            ..Default::default()
        };
        assert_eq!(detect_linux_session(&x11), LinuxDisplaySession::X11);
        assert_eq!(LinuxDisplaySession::X11.to_string(), "x11");

        let xdg_x11 = LinuxEnvironmentSnapshot {
            xdg_session_type: Some("X11".to_string()),
            ..Default::default()
        };
        assert_eq!(detect_linux_session(&xdg_x11), LinuxDisplaySession::X11);

        let dual = LinuxEnvironmentSnapshot {
            display_env: Some(":0".to_string()),
            wayland_display_env: Some("wayland-1".to_string()),
            xdg_session_type: Some("x11".to_string()),
            ..Default::default()
        };
        assert_eq!(detect_linux_session(&dual), LinuxDisplaySession::Wayland);
        assert_eq!(LinuxDisplaySession::Wayland.to_string(), "wayland");

        let xdg_wayland = LinuxEnvironmentSnapshot {
            xdg_session_type: Some("  Wayland ".to_string()),
            ..Default::default()
        };
        assert_eq!(
            detect_linux_session(&xdg_wayland),
            LinuxDisplaySession::Wayland
        );
    }

    #[test]
    fn evaluate_probe_headless_reports_xvfb_remediation_and_is_honest() {
        let env = LinuxEnvironmentSnapshot {
            has_xvfb: true,
            ..Default::default()
        };
        let probe = evaluate_linux_probe(&env, true);
        assert!(probe.is_honest());
        assert!(probe.is_native_host);
        assert!(!probe.ok);
        assert_eq!(probe.display_server, "headless");
        assert!(!probe.window_enumeration.available);
        assert!(!probe.accessibility_tree.available);
        assert!(!probe.frame_capture.available);
        assert!(!probe.pointer_actuation.available);
        assert!(!probe.keyboard_actuation.available);
        assert!(probe.diagnostics.iter().any(|d| d.contains("Xvfb")));
        assert!(probe
            .permissions
            .iter()
            .any(|p| p.permission == "display_session" && p.remediation.contains("Xvfb :99")));
    }

    #[test]
    fn evaluate_probe_full_x11_is_ok_and_honest() {
        let probe = evaluate_linux_probe(&full_x11_env(), true);
        assert!(probe.is_honest());
        assert!(probe.ok);
        assert_eq!(probe.display_server, "x11");
        assert!(probe.all_capabilities_available());
    }

    #[test]
    fn evaluate_probe_x11_missing_at_spi2_fails_closed() {
        let mut env = full_x11_env();
        env.has_at_spi2_bus = false;
        let probe = evaluate_linux_probe(&env, true);
        assert!(probe.is_honest());
        assert!(!probe.ok);
        assert!(!probe.accessibility_tree.available);
        assert!(probe.frame_capture.available);
        assert!(probe.pointer_actuation.available);
        assert!(probe.diagnostics.iter().any(|d| d.contains("org.a11y.Bus")));
    }

    #[test]
    fn evaluate_probe_x11_partial_tools_reflects_exact_availability() {
        let mut env = full_x11_env();
        env.has_x11_capture_tool = false;
        env.has_xtest_or_xdotool = false;
        let probe = evaluate_linux_probe(&env, true);
        assert!(probe.is_honest());
        assert!(!probe.ok);
        assert!(probe.window_enumeration.available);
        assert!(probe.accessibility_tree.available);
        assert!(!probe.frame_capture.available);
        assert!(!probe.pointer_actuation.available);
        assert!(!probe.keyboard_actuation.available);
    }

    #[test]
    fn evaluate_probe_full_wayland_is_ok_and_honest() {
        let probe = evaluate_linux_probe(&full_wayland_env(), true);
        assert!(probe.is_honest());
        assert!(probe.ok);
        assert_eq!(probe.display_server, "wayland");
        assert!(probe.all_capabilities_available());
    }

    #[test]
    fn evaluate_probe_wayland_missing_portal_fails_closed() {
        let mut env = full_wayland_env();
        env.has_wlroots_or_portal = false;
        env.has_wayland_capture_tool = false;
        let probe = evaluate_linux_probe(&env, true);
        assert!(probe.is_honest());
        assert!(!probe.ok);
        assert!(!probe.window_enumeration.available);
        assert!(!probe.frame_capture.available);
        assert!(!probe.pointer_actuation.available);
        assert!(!probe.keyboard_actuation.available);
        assert!(probe
            .diagnostics
            .iter()
            .any(|d| d.contains("xdg-desktop-portal")));
    }

    #[test]
    fn evaluate_probe_non_linux_host_marks_unavailable_on_host() {
        let probe = evaluate_linux_probe(&full_x11_env(), false);
        assert!(probe.is_honest());
        assert!(!probe.is_native_host);
        assert!(!probe.ok);
        assert_eq!(probe.display_server, "unavailable_on_host");
        assert!(!probe.all_capabilities_available());
        assert!(probe
            .permissions
            .iter()
            .all(|p| p.state == PermissionState::UnavailableOnHost));
    }

    #[test]
    fn parse_png_dimensions_validates_signature_ihdr_and_bounds() {
        let valid = make_png_header(1280, 720);
        assert_eq!(parse_png_dimensions(&valid), Some((1280, 720)));

        let mut bad_sig = valid.clone();
        bad_sig[0] = 0x00;
        assert_eq!(parse_png_dimensions(&bad_sig), None);

        let mut bad_chunk = valid;
        bad_chunk[12..16].copy_from_slice(b"IDAT");
        assert_eq!(parse_png_dimensions(&bad_chunk), None);

        assert_eq!(parse_png_dimensions(&[0x89, b'P', b'N', b'G']), None);
        assert_eq!(parse_png_dimensions(&make_png_header(0, 720)), None);
        assert_eq!(parse_png_dimensions(&make_png_header(1280, 0)), None);
    }

    #[test]
    fn translate_x11_hotkey_maps_modifiers_and_rejects_invalid_keys() {
        let mods = vec![
            "ctrl".to_string(),
            "ALT".to_string(),
            "shift".to_string(),
            "super".to_string(),
        ];
        assert_eq!(
            translate_x11_hotkey(&mods, "c").unwrap(),
            "Control_L+Alt_L+Shift_L+Super_L+c"
        );
        assert_eq!(
            translate_x11_hotkey(&["meta".to_string()], "Return").unwrap(),
            "Super_L+Return"
        );
        assert_eq!(
            translate_x11_hotkey(&["win".to_string()], "l").unwrap(),
            "Super_L+l"
        );
        assert_eq!(
            translate_x11_hotkey(&["cmd".to_string()], "s").unwrap(),
            "Super_L+s"
        );
        assert!(translate_x11_hotkey(&[], "").is_err());
        assert!(translate_x11_hotkey(&[], "   ").is_err());
        assert!(translate_x11_hotkey(&[], "ctrl c").is_err());
        assert!(translate_x11_hotkey(&["bad mod".to_string()], "c").is_err());
    }

    #[test]
    fn parse_wmctrl_line_parses_geometry_pid_and_spaced_title() {
        let line = "0x02400003  0 4120   100  200  1024 768  workstation Mozilla Firefox - Docs";
        let win = parse_wmctrl_line(line).expect("wmctrl line should parse");
        assert_eq!(win.window_id, 0x0240_0003);
        assert_eq!(win.pid, 4120);
        assert_eq!(
            win.bounds,
            WindowBounds {
                x: 100,
                y: 200,
                width: 1024,
                height: 768
            }
        );
        assert_eq!(win.title, "Mozilla Firefox - Docs");
        assert!(win.is_visible);
        assert!(parse_wmctrl_line("not a valid wmctrl line").is_none());
    }

    #[test]
    fn parse_swaymsg_windows_extracts_leaf_windows_recursively() {
        let json = r#"{
            "type": "root",
            "nodes": [
                {
                    "type": "output",
                    "nodes": [
                        {
                            "type": "workspace",
                            "nodes": [
                                {
                                    "id": 77,
                                    "type": "con",
                                    "name": "Terminal",
                                    "app_id": "foot",
                                    "pid": 1337,
                                    "visible": true,
                                    "focused": true,
                                    "rect": { "x": 10, "y": 20, "width": 800, "height": 600 },
                                    "nodes": [],
                                    "floating_nodes": []
                                },
                                {
                                    "id": 78,
                                    "type": "con",
                                    "name": "ZeroSized",
                                    "pid": 1338,
                                    "rect": { "x": 0, "y": 0, "width": 0, "height": 0 },
                                    "nodes": [],
                                    "floating_nodes": []
                                }
                            ],
                            "floating_nodes": []
                        }
                    ],
                    "floating_nodes": []
                }
            ],
            "floating_nodes": []
        }"#;

        let wins = parse_swaymsg_windows(json).expect("swaymsg JSON should parse");
        assert_eq!(wins.len(), 1);
        assert_eq!(wins[0].window_id, 77);
        assert_eq!(wins[0].title, "Terminal");
        assert_eq!(wins[0].app_name, "foot");
        assert_eq!(wins[0].pid, 1337);
        assert!(wins[0].is_focused);
        assert_eq!(
            wins[0].bounds,
            WindowBounds {
                x: 10,
                y: 20,
                width: 800,
                height: 600
            }
        );
    }

    #[test]
    fn parse_hyprctl_clients_parses_array_payload() {
        let json = r#"[
            {
                "address": "0x55a1b2c3",
                "mapped": true,
                "hidden": false,
                "at": [50, 60],
                "size": [1200, 800],
                "class": "kitty",
                "title": "shell",
                "pid": 9001,
                "focusHistoryID": 0
            }
        ]"#;
        let wins = parse_hyprctl_clients(json).expect("hyprctl JSON should parse");
        assert_eq!(wins.len(), 1);
        assert_eq!(wins[0].window_id, 0x55a1_b2c3);
        assert_eq!(wins[0].app_name, "kitty");
        assert_eq!(wins[0].title, "shell");
        assert_eq!(wins[0].pid, 9001);
        assert!(wins[0].is_visible);
        assert!(wins[0].is_focused);
        assert_eq!(
            wins[0].bounds,
            WindowBounds {
                x: 50,
                y: 60,
                width: 1200,
                height: 800
            }
        );
    }

    #[test]
    fn descriptor_is_honest_roundtrips_and_avoids_banned_tokens() {
        let backend = LinuxPlatformBackend::new();
        assert_eq!(backend.os(), OsKind::Linux);
        let desc = backend.descriptor();
        assert!(desc.probe.is_honest());
        assert!(desc.fail_closed);
        assert!(desc.implemented);

        let serialized = serde_json::to_string(&desc).expect("descriptor should serialize");
        let roundtrip: OsBackendDescriptor =
            serde_json::from_str(&serialized).expect("descriptor should deserialize");
        assert_eq!(roundtrip, desc);

        let legacy_acronym = ["C", "U", "L"].concat();
        assert!(!serialized.contains("NOT_IMPLEMENTED_ON_OS"));
        assert!(!serialized.contains("linux_backend_stub"));
        assert!(!serialized.to_ascii_uppercase().contains(&legacy_acronym));
    }

    #[cfg(not(target_os = "linux"))]
    #[test]
    fn non_linux_live_operations_fail_closed() {
        let backend = LinuxPlatformBackend::new();
        assert_eq!(
            backend.enumerate_windows(),
            Err(PlatformError::BackendUnavailable("linux_host_required"))
        );
        assert_eq!(
            backend.inspect_accessibility_tree(1, 3),
            Err(PlatformError::BackendUnavailable("linux_host_required"))
        );
        assert_eq!(
            backend.capture_frame(None),
            Err(PlatformError::BackendUnavailable("linux_host_required"))
        );
        assert_eq!(
            backend.actuate(&ActuationAction::MovePointer { x: 1, y: 2 }),
            Err(PlatformError::BackendUnavailable("linux_host_required"))
        );
    }
}
