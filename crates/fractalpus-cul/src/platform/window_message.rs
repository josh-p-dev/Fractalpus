use std::sync::{Arc, Mutex};

use crate::platform::PlatformError;
use crate::world_state::{
    ActionChannel, ActionChannelKind, ActionOutcome, ActionRequest, DispatchError, KillSwitch,
    SurfaceAllowlist, SurfaceId, WorldState,
};

pub const WM_KEYDOWN: u32 = 0x0100;
pub const WM_KEYUP: u32 = 0x0101;
pub const WM_CHAR: u32 = 0x0102;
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

/// Pack Win32 `WM_KEYDOWN` / `WM_KEYUP` flags into an `LPARAM`.
pub fn pack_key_lparam(
    repeat_count: u16,
    scan_code: u8,
    extended: bool,
    prev_down: bool,
    transition_up: bool,
) -> isize {
    let mut val = repeat_count as u32;
    val |= (scan_code as u32) << 16;
    if extended {
        val |= 1 << 24;
    }
    if prev_down {
        val |= 1 << 30;
    }
    if transition_up {
        val |= 1 << 31;
    }
    val as isize
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct EncodedWindowMessage {
    pub msg: u32,
    pub wparam: usize,
    pub lparam: isize,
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
