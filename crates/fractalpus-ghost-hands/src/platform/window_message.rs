use std::sync::{Arc, Mutex};

use crate::platform::PlatformError;
use crate::world_state::{
    ActionChannel, ActionChannelKind, ActionOutcome, ActionRequest, DispatchError, KillSwitch,
    SurfaceAllowlist, SurfaceId, WorldState,
};

pub const WM_KEYDOWN: u32 = 0x0100;
pub const WM_KEYUP: u32 = 0x0101;
pub const WM_CHAR: u32 = 0x0102;
pub const WM_SYSKEYDOWN: u32 = 0x0104;
pub const WM_SYSKEYUP: u32 = 0x0105;
pub const WM_LBUTTONDOWN: u32 = 0x0201;
pub const WM_LBUTTONUP: u32 = 0x0202;
pub const WM_LBUTTONDBLCLK: u32 = 0x0203;
pub const WM_RBUTTONDOWN: u32 = 0x0204;
pub const WM_RBUTTONUP: u32 = 0x0205;
pub const WM_MBUTTONDOWN: u32 = 0x0207;
pub const WM_MBUTTONUP: u32 = 0x0208;
pub const WM_MOUSEWHEEL: u32 = 0x020A;
pub const WM_MOUSEHWHEEL: u32 = 0x020E;
pub const MK_LBUTTON: usize = 0x0001;
pub const MK_RBUTTON: usize = 0x0002;
pub const MK_MBUTTON: usize = 0x0010;
pub const WHEEL_DELTA: i16 = 120;
pub const SEND_MESSAGE_TIMEOUT_MS: u32 = 1_000;

/// Format a bounded `SendMessageTimeoutW` failure/timeout error.
pub fn format_timeout_error(msg: u32, timeout_ms: u32) -> DispatchError {
    DispatchError::ExecutionFailed(format!(
        "SendMessageTimeoutW failed/timed out after {}ms (msg={:#x})",
        timeout_ms, msg
    ))
}

/// Pack client coordinates `(x, y)` into a Win32 `LPARAM` (`MAKELPARAM(x, y)`).
pub fn pack_client_coords(x: i32, y: i32) -> isize {
    let lo = (x as i16) as u16 as usize;
    let hi = (y as i16) as u16 as usize;
    ((hi << 16) | lo) as isize
}

/// Pack Win32 `WM_KEYDOWN` / `WM_KEYUP` / `WM_SYSKEYDOWN` / `WM_SYSKEYUP` flags into an `LPARAM`.
pub fn pack_key_lparam_with_context(
    repeat_count: u16,
    scan_code: u8,
    extended: bool,
    alt_down: bool,
    prev_down: bool,
    transition_up: bool,
) -> isize {
    let mut val = repeat_count as u32;
    val |= (scan_code as u32) << 16;
    if extended {
        val |= 1 << 24;
    }
    if alt_down {
        val |= 1 << 29;
    }
    if prev_down {
        val |= 1 << 30;
    }
    if transition_up {
        val |= 1 << 31;
    }
    val as isize
}

/// Pack Win32 `WM_KEYDOWN` / `WM_KEYUP` flags into an `LPARAM`.
pub fn pack_key_lparam(
    repeat_count: u16,
    scan_code: u8,
    extended: bool,
    prev_down: bool,
    transition_up: bool,
) -> isize {
    pack_key_lparam_with_context(repeat_count, scan_code, extended, false, prev_down, transition_up)
}

/// Resolve a hardware scan code for a virtual key.
///
/// Under `windows_live`, queries `MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)` first and
/// falls back to a deterministic US-QWERTY table on zero/failure or non-Windows builds.
pub fn default_scan_code_for_vk(vk: u16) -> u8 {
    #[cfg(all(windows, feature = "windows_live"))]
    {
        use windows::Win32::UI::Input::KeyboardAndMouse::{MapVirtualKeyW, MAPVK_VK_TO_VSC};
        let mapped = unsafe { MapVirtualKeyW(vk as u32, MAPVK_VK_TO_VSC) };
        if mapped != 0 {
            return mapped as u8;
        }
    }
    match vk {
        // Letters A-Z (US-QWERTY Set 1)
        0x41 => 0x1E, // A
        0x42 => 0x30, // B
        0x43 => 0x2E, // C
        0x44 => 0x20, // D
        0x45 => 0x12, // E
        0x46 => 0x21, // F
        0x47 => 0x22, // G
        0x48 => 0x23, // H
        0x49 => 0x17, // I
        0x4A => 0x24, // J
        0x4B => 0x25, // K
        0x4C => 0x26, // L
        0x4D => 0x32, // M
        0x4E => 0x31, // N
        0x4F => 0x18, // O
        0x50 => 0x19, // P
        0x51 => 0x10, // Q
        0x52 => 0x13, // R
        0x53 => 0x1F, // S
        0x54 => 0x14, // T
        0x55 => 0x16, // U
        0x56 => 0x2F, // V
        0x57 => 0x11, // W
        0x58 => 0x2D, // X
        0x59 => 0x15, // Y
        0x5A => 0x2C, // Z
        // Digits 0-9
        0x31 => 0x02, // 1
        0x32 => 0x03, // 2
        0x33 => 0x04, // 3
        0x34 => 0x05, // 4
        0x35 => 0x06, // 5
        0x36 => 0x07, // 6
        0x37 => 0x08, // 7
        0x38 => 0x09, // 8
        0x39 => 0x0A, // 9
        0x30 => 0x0B, // 0
        // Modifiers
        0x11 | 0xA2 | 0xA3 => 0x1D, // Ctrl / LCtrl / RCtrl
        0x10 | 0xA0 => 0x2A,        // Shift / LShift
        0xA1 => 0x36,               // RShift
        0x12 | 0xA4 | 0xA5 => 0x38, // Alt / LAlt / RAlt
        0x5B => 0x5B,               // LWin
        0x5C => 0x5C,               // RWin
        // Common control keys
        0x0D => 0x1C, // Enter
        0x09 => 0x0F, // Tab
        0x1B => 0x01, // Esc
        0x20 => 0x39, // Space
        0x08 => 0x0E, // Backspace
        // Function keys F1-F12
        0x70 => 0x3B, // F1
        0x71 => 0x3C, // F2
        0x72 => 0x3D, // F3
        0x73 => 0x3E, // F4
        0x74 => 0x3F, // F5
        0x75 => 0x40, // F6
        0x76 => 0x41, // F7
        0x77 => 0x42, // F8
        0x78 => 0x43, // F9
        0x79 => 0x44, // F10
        0x7A => 0x57, // F11
        0x7B => 0x58, // F12
        // Arrows
        0x25 => 0x4B, // Left
        0x26 => 0x48, // Up
        0x27 => 0x4D, // Right
        0x28 => 0x50, // Down
        _ => 0,
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct EncodedWindowMessage {
    pub msg: u32,
    pub wparam: usize,
    pub lparam: isize,
}

/// Cross-platform RAII guard that guarantees paired key-up (`WM_KEYUP` / `WM_SYSKEYUP`)
/// release in reverse order for all pressed modifiers when dropped — even on early return
/// or mid-sequence error.
pub struct ModifierReleaseGuard<F: FnMut(EncodedWindowMessage)> {
    pressed: Vec<(u16, bool)>,
    emit: F,
}

impl<F: FnMut(EncodedWindowMessage)> ModifierReleaseGuard<F> {
    pub fn new(emit: F) -> Self {
        Self {
            pressed: Vec::new(),
            emit,
        }
    }

    /// Emit the key-down message for modifier `vk` and record it for guaranteed
    /// reverse-order key-up release on drop.
    pub fn press_modifier(&mut self, vk: u16, has_alt: bool) {
        let is_alt = matches!(vk, 0x12 | 0xA4 | 0xA5);
        let down = EncodedWindowMessage {
            msg: if has_alt && is_alt {
                WM_SYSKEYDOWN
            } else {
                WM_KEYDOWN
            },
            wparam: vk as usize,
            lparam: pack_key_lparam_with_context(
                1,
                default_scan_code_for_vk(vk),
                false,
                has_alt && !is_alt,
                false,
                false,
            ),
        };
        (self.emit)(down);
        self.pressed.push((vk, has_alt));
    }

    /// Number of modifiers currently held by this guard.
    pub fn held_count(&self) -> usize {
        self.pressed.len()
    }
}

impl<F: FnMut(EncodedWindowMessage)> Drop for ModifierReleaseGuard<F> {
    fn drop(&mut self) {
        while let Some((vk, has_alt)) = self.pressed.pop() {
            let is_alt = matches!(vk, 0x12 | 0xA4 | 0xA5);
            let up = EncodedWindowMessage {
                msg: if has_alt && is_alt {
                    WM_SYSKEYUP
                } else {
                    WM_KEYUP
                },
                wparam: vk as usize,
                lparam: pack_key_lparam_with_context(
                    1,
                    default_scan_code_for_vk(vk),
                    false,
                    has_alt && !is_alt,
                    true,
                    true,
                ),
            };
            (self.emit)(up);
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum WindowMessageAction {
    Click {
        x: i32,
        y: i32,
    },
    RightClick {
        x: i32,
        y: i32,
    },
    MiddleClick {
        x: i32,
        y: i32,
    },
    DoubleClick {
        x: i32,
        y: i32,
    },
    WheelScroll {
        x: i32,
        y: i32,
        delta: i16,
        horizontal: bool,
    },
    Key {
        vk: u16,
        scan_code: u8,
        extended: bool,
    },
    KeyDown {
        vk: u16,
        scan_code: u8,
        extended: bool,
    },
    KeyUp {
        vk: u16,
        scan_code: u8,
        extended: bool,
    },
    KeyChord {
        modifiers: Vec<u16>,
        vk: u16,
    },
    TextBurst {
        text: String,
    },
}

/// Encode a cursor-free window-message action into its Win32 message sequence.
pub fn encode_action(action: &WindowMessageAction) -> Vec<EncodedWindowMessage> {
    match action {
        WindowMessageAction::Click { x, y } => {
            let lparam = pack_client_coords(*x, *y);
            vec![
                EncodedWindowMessage {
                    msg: WM_LBUTTONDOWN,
                    wparam: MK_LBUTTON,
                    lparam,
                },
                EncodedWindowMessage {
                    msg: WM_LBUTTONUP,
                    wparam: 0,
                    lparam,
                },
            ]
        }
        WindowMessageAction::RightClick { x, y } => {
            let lparam = pack_client_coords(*x, *y);
            vec![
                EncodedWindowMessage {
                    msg: WM_RBUTTONDOWN,
                    wparam: MK_RBUTTON,
                    lparam,
                },
                EncodedWindowMessage {
                    msg: WM_RBUTTONUP,
                    wparam: 0,
                    lparam,
                },
            ]
        }
        WindowMessageAction::MiddleClick { x, y } => {
            let lparam = pack_client_coords(*x, *y);
            vec![
                EncodedWindowMessage {
                    msg: WM_MBUTTONDOWN,
                    wparam: MK_MBUTTON,
                    lparam,
                },
                EncodedWindowMessage {
                    msg: WM_MBUTTONUP,
                    wparam: 0,
                    lparam,
                },
            ]
        }
        WindowMessageAction::DoubleClick { x, y } => {
            let lparam = pack_client_coords(*x, *y);
            vec![
                EncodedWindowMessage {
                    msg: WM_LBUTTONDOWN,
                    wparam: MK_LBUTTON,
                    lparam,
                },
                EncodedWindowMessage {
                    msg: WM_LBUTTONUP,
                    wparam: 0,
                    lparam,
                },
                EncodedWindowMessage {
                    msg: WM_LBUTTONDBLCLK,
                    wparam: MK_LBUTTON,
                    lparam,
                },
                EncodedWindowMessage {
                    msg: WM_LBUTTONUP,
                    wparam: 0,
                    lparam,
                },
            ]
        }
        WindowMessageAction::WheelScroll {
            x,
            y,
            delta,
            horizontal,
        } => {
            let msg = if *horizontal {
                WM_MOUSEHWHEEL
            } else {
                WM_MOUSEWHEEL
            };
            vec![EncodedWindowMessage {
                msg,
                wparam: ((*delta as u16 as usize) << 16),
                lparam: pack_client_coords(*x, *y),
            }]
        }
        WindowMessageAction::Key {
            vk,
            scan_code,
            extended,
        } => {
            let wparam = *vk as usize;
            vec![
                EncodedWindowMessage {
                    msg: WM_KEYDOWN,
                    wparam,
                    lparam: pack_key_lparam(1, *scan_code, *extended, false, false),
                },
                EncodedWindowMessage {
                    msg: WM_KEYUP,
                    wparam,
                    lparam: pack_key_lparam(1, *scan_code, *extended, true, true),
                },
            ]
        }
        WindowMessageAction::KeyDown {
            vk,
            scan_code,
            extended,
        } => vec![EncodedWindowMessage {
            msg: WM_KEYDOWN,
            wparam: *vk as usize,
            lparam: pack_key_lparam(1, *scan_code, *extended, false, false),
        }],
        WindowMessageAction::KeyUp {
            vk,
            scan_code,
            extended,
        } => vec![EncodedWindowMessage {
            msg: WM_KEYUP,
            wparam: *vk as usize,
            lparam: pack_key_lparam(1, *scan_code, *extended, true, true),
        }],
        WindowMessageAction::KeyChord { modifiers, vk } => {
            let is_alt = |m: u16| matches!(m, 0x12 | 0xA4 | 0xA5);
            let mut dedup_mods = Vec::with_capacity(modifiers.len());
            for &m in modifiers {
                if m != 0 && m != *vk && !dedup_mods.contains(&m) {
                    dedup_mods.push(m);
                }
            }
            let has_alt = dedup_mods.iter().copied().any(is_alt);
            let mut msgs = Vec::with_capacity(dedup_mods.len() * 2 + 2);
            for &m in &dedup_mods {
                let alt_mod = is_alt(m);
                msgs.push(EncodedWindowMessage {
                    msg: if has_alt && alt_mod {
                        WM_SYSKEYDOWN
                    } else {
                        WM_KEYDOWN
                    },
                    wparam: m as usize,
                    lparam: pack_key_lparam_with_context(
                        1,
                        default_scan_code_for_vk(m),
                        false,
                        has_alt && !alt_mod,
                        false,
                        false,
                    ),
                });
            }
            let primary_sc = default_scan_code_for_vk(*vk);
            msgs.push(EncodedWindowMessage {
                msg: if has_alt { WM_SYSKEYDOWN } else { WM_KEYDOWN },
                wparam: *vk as usize,
                lparam: pack_key_lparam_with_context(1, primary_sc, false, has_alt, false, false),
            });
            msgs.push(EncodedWindowMessage {
                msg: if has_alt { WM_SYSKEYUP } else { WM_KEYUP },
                wparam: *vk as usize,
                lparam: pack_key_lparam_with_context(1, primary_sc, false, has_alt, true, true),
            });
            for &m in dedup_mods.iter().rev() {
                let alt_mod = is_alt(m);
                msgs.push(EncodedWindowMessage {
                    msg: if has_alt && alt_mod {
                        WM_SYSKEYUP
                    } else {
                        WM_KEYUP
                    },
                    wparam: m as usize,
                    lparam: pack_key_lparam_with_context(
                        1,
                        default_scan_code_for_vk(m),
                        false,
                        has_alt && !alt_mod,
                        true,
                        true,
                    ),
                });
            }
            msgs
        }
        WindowMessageAction::TextBurst { text } => {
            let lparam = pack_key_lparam(1, 0, false, false, false);
            text.encode_utf16()
                .map(|unit| EncodedWindowMessage {
                    msg: WM_CHAR,
                    wparam: unit as usize,
                    lparam,
                })
                .collect()
        }
    }
}

fn parse_xy(
    rest: &str,
    err_pair: &'static str,
    err_x: &'static str,
    err_y: &'static str,
) -> Result<(i32, i32), PlatformError> {
    let (x_str, y_str) = rest
        .split_once(',')
        .ok_or(PlatformError::PermissionDenied(err_pair))?;
    let x = x_str
        .trim()
        .parse::<i32>()
        .map_err(|_| PlatformError::PermissionDenied(err_x))?;
    let y = y_str
        .trim()
        .parse::<i32>()
        .map_err(|_| PlatformError::PermissionDenied(err_y))?;
    Ok((x, y))
}

fn parse_wheel(
    rest: &str,
    horizontal: bool,
) -> Result<WindowMessageAction, PlatformError> {
    let mut parts = rest.split(',');
    let x_str = parts
        .next()
        .ok_or(PlatformError::PermissionDenied("invalid_window_message_wheel"))?;
    let y_str = parts
        .next()
        .ok_or(PlatformError::PermissionDenied("invalid_window_message_wheel"))?;
    let delta_str = parts
        .next()
        .ok_or(PlatformError::PermissionDenied("invalid_window_message_wheel"))?;
    if parts.next().is_some() {
        return Err(PlatformError::PermissionDenied(
            "invalid_window_message_wheel_extra",
        ));
    }
    let x = x_str
        .trim()
        .parse::<i32>()
        .map_err(|_| PlatformError::PermissionDenied("invalid_window_message_wheel_x"))?;
    let y = y_str
        .trim()
        .parse::<i32>()
        .map_err(|_| PlatformError::PermissionDenied("invalid_window_message_wheel_y"))?;
    let delta = delta_str
        .trim()
        .parse::<i16>()
        .map_err(|_| PlatformError::PermissionDenied("invalid_window_message_wheel_delta"))?;
    Ok(WindowMessageAction::WheelScroll {
        x,
        y,
        delta,
        horizontal,
    })
}

fn parse_key_spec(rest: &str) -> Result<(u16, u8), PlatformError> {
    let mut parts = rest.split(':');
    let vk = parts
        .next()
        .ok_or(PlatformError::PermissionDenied("invalid_window_message_key"))?
        .trim()
        .parse::<u16>()
        .map_err(|_| PlatformError::PermissionDenied("invalid_window_message_vk"))?;
    let scan_code = match parts.next() {
        Some(s) => s
            .trim()
            .parse::<u8>()
            .map_err(|_| PlatformError::PermissionDenied("invalid_window_message_scan_code"))?,
        None => 0,
    };
    if parts.next().is_some() {
        return Err(PlatformError::PermissionDenied(
            "invalid_window_message_key_extra",
        ));
    }
    Ok((vk, scan_code))
}

/// Parse an `ActionRequest::kind` string into a `WindowMessageAction`.
///
/// Supported formats:
/// - `"click:<x>,<y>"`
/// - `"right_click:<x>,<y>"`
/// - `"middle_click:<x>,<y>"`
/// - `"double_click:<x>,<y>"`
/// - `"wheel:<x>,<y>,<delta>"`
/// - `"hwheel:<x>,<y>,<delta>"`
/// - `"key:<vk>"` or `"key:<vk>:<scan_code>"`
/// - `"key_down:<vk>"` or `"key_down:<vk>:<scan_code>"`
/// - `"key_up:<vk>"` or `"key_up:<vk>:<scan_code>"`
/// - `"text:<utf8>"` (verbatim, untrimmed)
pub fn parse_action_kind(kind: &str) -> Result<WindowMessageAction, PlatformError> {
    if let Some(rest) = kind.strip_prefix("click:") {
        let (x, y) = parse_xy(
            rest,
            "invalid_window_message_click",
            "invalid_window_message_click_x",
            "invalid_window_message_click_y",
        )?;
        return Ok(WindowMessageAction::Click { x, y });
    }
    if let Some(rest) = kind.strip_prefix("right_click:") {
        let (x, y) = parse_xy(
            rest,
            "invalid_window_message_right_click",
            "invalid_window_message_right_click_x",
            "invalid_window_message_right_click_y",
        )?;
        return Ok(WindowMessageAction::RightClick { x, y });
    }
    if let Some(rest) = kind.strip_prefix("middle_click:") {
        let (x, y) = parse_xy(
            rest,
            "invalid_window_message_middle_click",
            "invalid_window_message_middle_click_x",
            "invalid_window_message_middle_click_y",
        )?;
        return Ok(WindowMessageAction::MiddleClick { x, y });
    }
    if let Some(rest) = kind.strip_prefix("double_click:") {
        let (x, y) = parse_xy(
            rest,
            "invalid_window_message_double_click",
            "invalid_window_message_double_click_x",
            "invalid_window_message_double_click_y",
        )?;
        return Ok(WindowMessageAction::DoubleClick { x, y });
    }
    if let Some(rest) = kind.strip_prefix("wheel:") {
        return parse_wheel(rest, false);
    }
    if let Some(rest) = kind.strip_prefix("hwheel:") {
        return parse_wheel(rest, true);
    }
    if let Some(rest) = kind.strip_prefix("text:") {
        return Ok(WindowMessageAction::TextBurst {
            text: rest.to_string(),
        });
    }
    if let Some(rest) = kind.strip_prefix("key:") {
        let (vk, scan_code) = parse_key_spec(rest)?;
        return Ok(WindowMessageAction::Key {
            vk,
            scan_code,
            extended: false,
        });
    }
    if let Some(rest) = kind.strip_prefix("key_down:") {
        let (vk, scan_code) = parse_key_spec(rest)?;
        return Ok(WindowMessageAction::KeyDown {
            vk,
            scan_code,
            extended: false,
        });
    }
    if let Some(rest) = kind.strip_prefix("key_up:") {
        let (vk, scan_code) = parse_key_spec(rest)?;
        return Ok(WindowMessageAction::KeyUp {
            vk,
            scan_code,
            extended: false,
        });
    }
    if let Some(rest) = kind.strip_prefix("key_chord:") {
        let mut tokens = Vec::new();
        for raw in rest.split('+') {
            let tok = raw.trim();
            if tok.is_empty() {
                return Err(PlatformError::PermissionDenied(
                    "invalid_window_message_key_chord",
                ));
            }
            let vk = tok
                .parse::<u16>()
                .ok()
                .or_else(|| crate::platform::input_boundary::parse_vk_name(tok))
                .ok_or(PlatformError::PermissionDenied(
                    "invalid_window_message_key_chord",
                ))?;
            if vk == 0 {
                return Err(PlatformError::PermissionDenied(
                    "invalid_window_message_key_chord",
                ));
            }
            tokens.push(vk);
        }
        if tokens.len() < 2 {
            return Err(PlatformError::PermissionDenied(
                "invalid_window_message_key_chord",
            ));
        }
        let vk = tokens.pop().unwrap();
        return Ok(WindowMessageAction::KeyChord {
            modifiers: tokens,
            vk,
        });
    }
    Err(PlatformError::PermissionDenied(
        "invalid_window_message_action",
    ))
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DispatchedMessage {
    pub hwnd: u64,
    pub msg: u32,
    pub wparam: usize,
    pub lparam: isize,
    pub synchronous: bool,
}

/// Cursor-free `WindowMessage` adapter compatible with `world_state::ActionChannel`.
///
/// Strictly enforces:
/// 1. Fail-closed `KillSwitch` on all platforms.
/// 2. `SurfaceAllowlist` (HWND allowlist) on all platforms.
/// 3. Optional real Win32 `PostMessageW`/`SendMessageW` dispatch behind
///    `#[cfg(all(windows, feature = "windows_live"))]`.
pub struct WindowMessageAdapter {
    kill_switch: Arc<dyn KillSwitch>,
    allowlist: Arc<dyn SurfaceAllowlist>,
    dry_run: bool,
    synchronous: bool,
    recorded: Mutex<Vec<DispatchedMessage>>,
}

impl WindowMessageAdapter {
    /// Construct a dry-run / stub adapter that records encoded messages without OS dispatch.
    pub fn new_dry_run(
        kill_switch: Arc<dyn KillSwitch>,
        allowlist: Arc<dyn SurfaceAllowlist>,
    ) -> Self {
        Self {
            kill_switch,
            allowlist,
            dry_run: true,
            synchronous: false,
            recorded: Mutex::new(Vec::new()),
        }
    }

    /// Construct a live adapter targeting Win32 `PostMessageW` (`synchronous = false`)
    /// or `SendMessageW` (`synchronous = true`) when `windows_live` is enabled.
    pub fn new_live(
        kill_switch: Arc<dyn KillSwitch>,
        allowlist: Arc<dyn SurfaceAllowlist>,
        synchronous: bool,
    ) -> Self {
        Self {
            kill_switch,
            allowlist,
            dry_run: false,
            synchronous,
            recorded: Mutex::new(Vec::new()),
        }
    }

    pub fn recorded_messages(&self) -> Vec<DispatchedMessage> {
        self.recorded
            .lock()
            .map(|guard| guard.clone())
            .unwrap_or_default()
    }

    pub fn dispatch_raw(
        &self,
        surface_id: SurfaceId,
        action: &WindowMessageAction,
    ) -> Result<Vec<DispatchedMessage>, DispatchError> {
        if self.kill_switch.is_engaged() {
            return Err(DispatchError::KillSwitchEngaged);
        }
        if !self.allowlist.is_allowed(surface_id) {
            return Err(DispatchError::SurfaceNotAllowed(surface_id));
        }

        if let WindowMessageAction::KeyChord { modifiers, vk } = action {
            #[cfg(all(windows, feature = "windows_live"))]
            let _chord_guard = if !self.dry_run {
                Some(ThreadKeyboardChordGuard::attach(
                    surface_id.0,
                    modifiers,
                    *vk,
                ))
            } else {
                None
            };

            let is_alt = |m: u16| matches!(m, 0x12 | 0xA4 | 0xA5);
            let mut dedup_mods = Vec::with_capacity(modifiers.len());
            for &m in modifiers {
                if m != 0 && m != *vk && !dedup_mods.contains(&m) {
                    dedup_mods.push(m);
                }
            }
            let has_alt = dedup_mods.iter().copied().any(is_alt);
            let dispatched = std::cell::RefCell::new(Vec::with_capacity(dedup_mods.len() * 2 + 2));
            let first_err = std::cell::RefCell::new(None::<DispatchError>);

            let dispatch_one = |item: EncodedWindowMessage| -> Result<(), DispatchError> {
                if !self.dry_run {
                    send_win32_message(
                        surface_id.0,
                        item.msg,
                        item.wparam,
                        item.lparam,
                        self.synchronous,
                    )?;
                }
                dispatched.borrow_mut().push(DispatchedMessage {
                    hwnd: surface_id.0,
                    msg: item.msg,
                    wparam: item.wparam,
                    lparam: item.lparam,
                    synchronous: self.synchronous,
                });
                Ok(())
            };

            let mut early_err: Option<DispatchError> = None;
            {
                let mut mod_guard = ModifierReleaseGuard::new(|item| {
                    if let Err(err) = dispatch_one(item) {
                        let mut slot = first_err.borrow_mut();
                        if slot.is_none() {
                            *slot = Some(err);
                        }
                    }
                });

                for &m in &dedup_mods {
                    if self.kill_switch.is_engaged() {
                        early_err = Some(DispatchError::KillSwitchEngaged);
                        break;
                    }
                    mod_guard.press_modifier(m, has_alt);
                    if let Some(err) = first_err.borrow_mut().take() {
                        early_err = Some(err);
                        break;
                    }
                }

                if early_err.is_none() {
                    let primary_sc = default_scan_code_for_vk(*vk);
                    let primary_msgs = [
                        EncodedWindowMessage {
                            msg: if has_alt { WM_SYSKEYDOWN } else { WM_KEYDOWN },
                            wparam: *vk as usize,
                            lparam: pack_key_lparam_with_context(
                                1, primary_sc, false, has_alt, false, false,
                            ),
                        },
                        EncodedWindowMessage {
                            msg: if has_alt { WM_SYSKEYUP } else { WM_KEYUP },
                            wparam: *vk as usize,
                            lparam: pack_key_lparam_with_context(
                                1, primary_sc, false, has_alt, true, true,
                            ),
                        },
                    ];
                    for item in primary_msgs {
                        if self.kill_switch.is_engaged() {
                            early_err = Some(DispatchError::KillSwitchEngaged);
                            break;
                        }
                        if let Err(err) = dispatch_one(item) {
                            early_err = Some(err);
                            break;
                        }
                    }
                }
                // `mod_guard` drops here, guaranteeing reverse-order key-up release
                // even if `early_err` is `Some(...)`.
            }

            let recorded_msgs = dispatched.into_inner();
            if let Ok(mut guard) = self.recorded.lock() {
                guard.extend(recorded_msgs.iter().cloned());
            }
            if let Some(err) = early_err.or_else(|| first_err.into_inner()) {
                return Err(err);
            }
            return Ok(recorded_msgs);
        }

        let encoded = encode_action(action);
        let mut dispatched = Vec::with_capacity(encoded.len());

        for item in encoded {
            if self.kill_switch.is_engaged() {
                return Err(DispatchError::KillSwitchEngaged);
            }
            if !self.dry_run {
                send_win32_message(
                    surface_id.0,
                    item.msg,
                    item.wparam,
                    item.lparam,
                    self.synchronous,
                )?;
            }
            dispatched.push(DispatchedMessage {
                hwnd: surface_id.0,
                msg: item.msg,
                wparam: item.wparam,
                lparam: item.lparam,
                synchronous: self.synchronous,
            });
        }

        if let Ok(mut guard) = self.recorded.lock() {
            guard.extend(dispatched.iter().cloned());
        }
        Ok(dispatched)
    }
}

impl ActionChannel for WindowMessageAdapter {
    fn kind(&self) -> ActionChannelKind {
        ActionChannelKind::WindowMessage
    }

    fn is_available(&self) -> bool {
        self.dry_run || cfg!(all(windows, feature = "windows_live"))
    }

    fn execute(
        &self,
        req: &ActionRequest,
        world: &WorldState,
    ) -> Result<ActionOutcome, DispatchError> {
        if world.is_stale(req.expected_revision) {
            return Err(DispatchError::StaleRevision {
                expected: req.expected_revision,
                actual: world.revision(),
            });
        }
        let action =
            parse_action_kind(&req.kind).map_err(|e| DispatchError::ExecutionFailed(e.to_string()))?;
        let msgs = self.dispatch_raw(req.surface_id, &action)?;
        Ok(ActionOutcome {
            channel: ActionChannelKind::WindowMessage,
            revision: world.revision(),
            detail: format!(
                "dispatched {} window messages to hwnd {:#x}",
                msgs.len(),
                req.surface_id.0
            ),
        })
    }
}

#[cfg(all(windows, feature = "windows_live"))]
struct ThreadKeyboardChordGuard {
    current_tid: u32,
    target_tid: u32,
    attached: bool,
    original_state: Option<[u8; 256]>,
}

#[cfg(all(windows, feature = "windows_live"))]
impl ThreadKeyboardChordGuard {
    fn attach(hwnd: u64, modifiers: &[u16], vk: u16) -> Self {
        use windows::Win32::Foundation::HWND;
        use windows::Win32::System::Threading::{AttachThreadInput, GetCurrentThreadId};
        use windows::Win32::UI::Input::KeyboardAndMouse::{GetKeyboardState, SetKeyboardState};
        use windows::Win32::UI::WindowsAndMessaging::GetWindowThreadProcessId;

        let target = HWND(hwnd as *mut core::ffi::c_void);
        let current_tid = unsafe { GetCurrentThreadId() };
        let target_tid = unsafe { GetWindowThreadProcessId(target, None) };
        let attached = if target_tid != 0 && target_tid != current_tid {
            unsafe { AttachThreadInput(current_tid, target_tid, true).as_bool() }
        } else {
            false
        };

        let mut original_state = None;
        if attached || (target_tid != 0 && target_tid == current_tid) {
            let mut state = [0u8; 256];
            if unsafe { GetKeyboardState(&mut state) }.is_ok() {
                let mut next = state;
                for &m in modifiers {
                    if m != 0 && m != vk && (m as usize) < 256 {
                        next[m as usize] |= 0x80;
                    }
                }
                let _ = unsafe { SetKeyboardState(&next) };
                original_state = Some(state);
            }
        }

        Self {
            current_tid,
            target_tid,
            attached,
            original_state,
        }
    }
}

#[cfg(all(windows, feature = "windows_live"))]
impl Drop for ThreadKeyboardChordGuard {
    fn drop(&mut self) {
        use windows::Win32::System::Threading::AttachThreadInput;
        use windows::Win32::UI::Input::KeyboardAndMouse::SetKeyboardState;

        if let Some(ref original) = self.original_state {
            let _ = unsafe { SetKeyboardState(original) };
        }
        if self.attached && self.target_tid != 0 && self.target_tid != self.current_tid {
            let _ = unsafe { AttachThreadInput(self.current_tid, self.target_tid, false) };
        }
    }
}

#[cfg(all(windows, feature = "windows_live"))]
fn send_win32_message(
    hwnd: u64,
    msg: u32,
    wparam: usize,
    lparam: isize,
    synchronous: bool,
) -> Result<(), DispatchError> {
    use windows::Win32::Foundation::{HWND, LPARAM, WPARAM};
    use windows::Win32::UI::WindowsAndMessaging::{
        PostMessageW, SendMessageTimeoutW, SMTO_ABORTIFHUNG,
    };

    let target = HWND(hwnd as *mut core::ffi::c_void);
    let wp = WPARAM(wparam);
    let lp = LPARAM(lparam);

    if synchronous {
        let mut result: usize = 0;
        let ok = unsafe {
            SendMessageTimeoutW(
                target,
                msg,
                wp,
                lp,
                SMTO_ABORTIFHUNG,
                SEND_MESSAGE_TIMEOUT_MS,
                Some(&mut result),
            )
        };
        if ok.0 == 0 {
            return Err(format_timeout_error(msg, SEND_MESSAGE_TIMEOUT_MS));
        }
        Ok(())
    } else {
        unsafe {
            PostMessageW(target, msg, wp, lp).map_err(|e| {
                DispatchError::ExecutionFailed(format!("PostMessageW failed: {}", e))
            })
        }
    }
}

#[cfg(not(all(windows, feature = "windows_live")))]
fn send_win32_message(
    _hwnd: u64,
    _msg: u32,
    _wparam: usize,
    _lparam: isize,
    _synchronous: bool,
) -> Result<(), DispatchError> {
    Err(DispatchError::ChannelUnavailable(
        ActionChannelKind::WindowMessage,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(not(all(windows, feature = "windows_live")))]
    struct TestKillSwitch(bool);
    #[cfg(not(all(windows, feature = "windows_live")))]
    impl KillSwitch for TestKillSwitch {
        fn is_engaged(&self) -> bool {
            self.0
        }
    }

    #[cfg(not(all(windows, feature = "windows_live")))]
    struct TestAllowlist;
    #[cfg(not(all(windows, feature = "windows_live")))]
    impl SurfaceAllowlist for TestAllowlist {
        fn is_allowed(&self, _surface_id: SurfaceId) -> bool {
            true
        }
    }

    #[test]
    fn timeout_error_formatting_and_bound() {
        assert!(SEND_MESSAGE_TIMEOUT_MS > 0 && SEND_MESSAGE_TIMEOUT_MS <= 5_000);
        let err = format_timeout_error(WM_KEYDOWN, SEND_MESSAGE_TIMEOUT_MS);
        match err {
            DispatchError::ExecutionFailed(msg) => {
                assert!(msg.contains("SendMessageTimeoutW"));
                assert!(msg.contains("1000ms"));
                assert!(msg.contains("0x100"));
            }
            other => panic!("unexpected error variant: {other:?}"),
        }
    }

    #[test]
    fn key_chord_parse_and_encode_ctrl_c_and_alt_f4() {
        let ctrl_c = parse_action_kind("key_chord:ctrl+c").expect("parse ctrl+c");
        assert_eq!(
            ctrl_c,
            WindowMessageAction::KeyChord {
                modifiers: vec![0x11],
                vk: 0x43,
            }
        );
        let enc_ctrl_c = encode_action(&ctrl_c);
        assert_eq!(enc_ctrl_c.len(), 4);
        assert_eq!(enc_ctrl_c[0].msg, WM_KEYDOWN);
        assert_eq!(enc_ctrl_c[0].wparam, 0x11);
        assert_ne!((enc_ctrl_c[0].lparam >> 16) & 0xFF, 0);
        assert_eq!(enc_ctrl_c[0].lparam & (1 << 29), 0);
        assert_eq!(enc_ctrl_c[1].msg, WM_KEYDOWN);
        assert_eq!(enc_ctrl_c[1].wparam, 0x43);
        assert_ne!((enc_ctrl_c[1].lparam >> 16) & 0xFF, 0);
        assert_eq!(enc_ctrl_c[2].msg, WM_KEYUP);
        assert_eq!(enc_ctrl_c[2].wparam, 0x43);
        assert_eq!(enc_ctrl_c[3].msg, WM_KEYUP);
        assert_eq!(enc_ctrl_c[3].wparam, 0x11);

        let alt_f4 = parse_action_kind("key_chord:alt+f4").expect("parse alt+f4");
        assert_eq!(
            alt_f4,
            WindowMessageAction::KeyChord {
                modifiers: vec![0x12],
                vk: 0x73,
            }
        );
        let enc_alt_f4 = encode_action(&alt_f4);
        assert_eq!(enc_alt_f4.len(), 4);
        assert_eq!(enc_alt_f4[0].msg, WM_SYSKEYDOWN);
        assert_eq!(enc_alt_f4[0].wparam, 0x12);
        assert_ne!((enc_alt_f4[0].lparam >> 16) & 0xFF, 0);
        assert_eq!(enc_alt_f4[0].lparam & (1 << 29), 0);
        assert_eq!(enc_alt_f4[1].msg, WM_SYSKEYDOWN);
        assert_eq!(enc_alt_f4[1].wparam, 0x73);
        assert_ne!((enc_alt_f4[1].lparam >> 16) & 0xFF, 0);
        assert_ne!(enc_alt_f4[1].lparam & (1 << 29), 0);
        assert_eq!(enc_alt_f4[2].msg, WM_SYSKEYUP);
        assert_eq!(enc_alt_f4[2].wparam, 0x73);
        assert_ne!(enc_alt_f4[2].lparam & (1 << 29), 0);
        assert_eq!(enc_alt_f4[3].msg, WM_SYSKEYUP);
        assert_eq!(enc_alt_f4[3].wparam, 0x12);
        assert_eq!(enc_alt_f4[3].lparam & (1 << 29), 0);

        for bad in [
            "key_chord:",
            "key_chord:ctrl",
            "key_chord:+c",
            "key_chord:0+c",
            "key_chord:ctrl+0",
            "key_chord:ctrl+not_a_key",
        ] {
            assert_eq!(
                parse_action_kind(bad),
                Err(PlatformError::PermissionDenied(
                    "invalid_window_message_key_chord"
                )),
                "expected error for {bad:?}"
            );
        }
    }

    #[cfg(not(all(windows, feature = "windows_live")))]
    #[test]
    fn live_dispatch_without_feature_returns_channel_unavailable() {
        let adapter = WindowMessageAdapter::new_live(
            Arc::new(TestKillSwitch(false)),
            Arc::new(TestAllowlist),
            true,
        );
        let res = adapter.dispatch_raw(
            SurfaceId(1),
            &WindowMessageAction::Key {
                vk: 0x41,
                scan_code: 0,
                extended: false,
            },
        );
        assert_eq!(
            res,
            Err(DispatchError::ChannelUnavailable(
                ActionChannelKind::WindowMessage
            ))
        );
    }
}

#[cfg(test)]
mod ay3_tests {
    use super::{
        encode_action, EncodedWindowMessage, ModifierReleaseGuard, WindowMessageAction,
        WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP,
    };

    #[test]
    fn modifiers_chord_ordering_and_raii_drop_release() {
        // Chord ordering: press modifiers -> primary down/up -> release modifiers in reverse order.
        let chord = WindowMessageAction::KeyChord {
            modifiers: vec![0x11, 0x10, 0x12], // ctrl, shift, alt
            vk: 0x53,                          // S
        };
        let encoded = encode_action(&chord);
        assert_eq!(encoded.len(), 8);
        let seq: Vec<(u32, usize)> = encoded.iter().map(|m| (m.msg, m.wparam)).collect();
        assert_eq!(
            seq,
            vec![
                (WM_KEYDOWN, 0x11),
                (WM_KEYDOWN, 0x10),
                (WM_SYSKEYDOWN, 0x12),
                (WM_SYSKEYDOWN, 0x53),
                (WM_SYSKEYUP, 0x53),
                (WM_SYSKEYUP, 0x12),
                (WM_KEYUP, 0x10),
                (WM_KEYUP, 0x11),
            ]
        );

        // RAII Drop guarantee: simulated mid-sequence error / early return still releases
        // all already-pressed modifiers in exact reverse order.
        let mut emitted: Vec<EncodedWindowMessage> = Vec::new();
        let simulated_result: Result<(), &'static str> = (|| {
            let mut guard = ModifierReleaseGuard::new(|msg| emitted.push(msg));
            guard.press_modifier(0x11, true); // ctrl
            guard.press_modifier(0x10, true); // shift
            guard.press_modifier(0x12, true); // alt
            assert_eq!(guard.held_count(), 3);
            Err("simulated_mid_sequence_failure")
        })();
        assert_eq!(simulated_result, Err("simulated_mid_sequence_failure"));

        let emitted_seq: Vec<(u32, usize)> = emitted.iter().map(|m| (m.msg, m.wparam)).collect();
        assert_eq!(
            emitted_seq,
            vec![
                (WM_KEYDOWN, 0x11),
                (WM_KEYDOWN, 0x10),
                (WM_SYSKEYDOWN, 0x12),
                (WM_SYSKEYUP, 0x12),
                (WM_KEYUP, 0x10),
                (WM_KEYUP, 0x11),
            ]
        );
    }
}
