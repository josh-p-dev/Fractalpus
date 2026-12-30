#![cfg(all(windows, feature = "windows_live"))]

use windows::Win32::Foundation::{GetLastError, HWND, POINT, RECT};
use windows::Win32::Graphics::Gdi::ClientToScreen;
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetAsyncKeyState, SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBDINPUT,
    KEYBD_EVENT_FLAGS, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_HWHEEL, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEEVENTF_MIDDLEDOWN,
    MOUSEEVENTF_MIDDLEUP, MOUSEEVENTF_MOVE, MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_VIRTUALDESK, MOUSEEVENTF_WHEEL, MOUSEINPUT, MOUSE_EVENT_FLAGS, VIRTUAL_KEY,
    VK_CONTROL, VK_LWIN, VK_MENU, VK_RWIN, VK_SHIFT,
};
use windows::Win32::UI::WindowsAndMessaging::{
    GetAncestor, GetClientRect, GetForegroundWindow, GetSystemMetrics, GetWindowRect, IsWindow,
    WindowFromPoint, GA_ROOT, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN,
    SM_YVIRTUALSCREEN,
};

use crate::platform::human_interrupt::{HumanInterruptSource, GHOST_HANDS_AGENT_EXTRA_INFO};
use crate::platform::input_boundary::{
    encode_utf16_units, interpolate_drag_points, InputBoundary, InputCommand, ModifierState,
    MouseButton, UniversalInputAction,
};
use crate::platform::interrupt_win::WinHumanInterruptSource;
use crate::platform::PlatformError;

const ABS_VIRTUAL_MOVE: MOUSE_EVENT_FLAGS =
    MOUSE_EVENT_FLAGS(MOUSEEVENTF_MOVE.0 | MOUSEEVENTF_ABSOLUTE.0 | MOUSEEVENTF_VIRTUALDESK.0);
const ABS_VIRTUAL_LEFTDOWN: MOUSE_EVENT_FLAGS = MOUSE_EVENT_FLAGS(
    MOUSEEVENTF_LEFTDOWN.0 | MOUSEEVENTF_ABSOLUTE.0 | MOUSEEVENTF_VIRTUALDESK.0,
);
const ABS_VIRTUAL_LEFTUP: MOUSE_EVENT_FLAGS =
    MOUSE_EVENT_FLAGS(MOUSEEVENTF_LEFTUP.0 | MOUSEEVENTF_ABSOLUTE.0 | MOUSEEVENTF_VIRTUALDESK.0);
const ABS_VIRTUAL_RIGHTDOWN: MOUSE_EVENT_FLAGS = MOUSE_EVENT_FLAGS(
    MOUSEEVENTF_RIGHTDOWN.0 | MOUSEEVENTF_ABSOLUTE.0 | MOUSEEVENTF_VIRTUALDESK.0,
);
const ABS_VIRTUAL_RIGHTUP: MOUSE_EVENT_FLAGS =
    MOUSE_EVENT_FLAGS(MOUSEEVENTF_RIGHTUP.0 | MOUSEEVENTF_ABSOLUTE.0 | MOUSEEVENTF_VIRTUALDESK.0);
const ABS_VIRTUAL_MIDDLEDOWN: MOUSE_EVENT_FLAGS = MOUSE_EVENT_FLAGS(
    MOUSEEVENTF_MIDDLEDOWN.0 | MOUSEEVENTF_ABSOLUTE.0 | MOUSEEVENTF_VIRTUALDESK.0,
);
const ABS_VIRTUAL_MIDDLEUP: MOUSE_EVENT_FLAGS = MOUSE_EVENT_FLAGS(
    MOUSEEVENTF_MIDDLEUP.0 | MOUSEEVENTF_ABSOLUTE.0 | MOUSEEVENTF_VIRTUALDESK.0,
);
const UNICODE_CHUNK_UNITS: usize = 64;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum WinInputAction {
    Move {
        client_x: i32,
        client_y: i32,
    },
    LeftClick {
        client_x: i32,
        client_y: i32,
    },
    RightClick {
        client_x: i32,
        client_y: i32,
    },
    MiddleClick {
        client_x: i32,
        client_y: i32,
    },
    DoubleClick {
        client_x: i32,
        client_y: i32,
    },
    Drag {
        from_x: i32,
        from_y: i32,
        to_x: i32,
        to_y: i32,
        steps: u16,
    },
    WheelScroll {
        client_x: i32,
        client_y: i32,
        delta_x: i32,
        delta_y: i32,
    },
    KeyPress {
        vk: u16,
    },
    KeyDown {
        vk: u16,
    },
    KeyUp {
        vk: u16,
    },
    MouseDown {
        button: MouseButton,
        client_x: i32,
        client_y: i32,
    },
    MouseUp {
        button: MouseButton,
        client_x: i32,
        client_y: i32,
    },
    KeyChord {
        modifiers: Vec<u16>,
        vk: u16,
    },
    TypeUnicode {
        text: String,
    },
}

impl WinInputAction {
    pub fn from_universal(action: UniversalInputAction) -> Self {
        match action {
            UniversalInputAction::Move { client_x, client_y } => {
                Self::Move { client_x, client_y }
            }
            UniversalInputAction::LeftClick { client_x, client_y } => {
                Self::LeftClick { client_x, client_y }
            }
            UniversalInputAction::RightClick { client_x, client_y } => {
                Self::RightClick { client_x, client_y }
            }
            UniversalInputAction::MiddleClick { client_x, client_y } => {
                Self::MiddleClick { client_x, client_y }
            }
            UniversalInputAction::DoubleClick { client_x, client_y } => {
                Self::DoubleClick { client_x, client_y }
            }
            UniversalInputAction::Drag {
                from_x,
                from_y,
                to_x,
                to_y,
                steps,
            } => Self::Drag {
                from_x,
                from_y,
                to_x,
                to_y,
                steps,
            },
            UniversalInputAction::WheelScroll {
                client_x,
                client_y,
                delta_x,
                delta_y,
            } => Self::WheelScroll {
                client_x,
                client_y,
                delta_x,
                delta_y,
            },
            UniversalInputAction::KeyPress { vk } => Self::KeyPress { vk },
            UniversalInputAction::KeyDown { vk } => Self::KeyDown { vk },
            UniversalInputAction::KeyUp { vk } => Self::KeyUp { vk },
            UniversalInputAction::MouseDown {
                button,
                client_x,
                client_y,
            } => Self::MouseDown {
                button,
                client_x,
                client_y,
            },
            UniversalInputAction::MouseUp {
                button,
                client_x,
                client_y,
            } => Self::MouseUp {
                button,
                client_x,
                client_y,
            },
            UniversalInputAction::KeyChord { modifiers, vk } => Self::KeyChord { modifiers, vk },
            UniversalInputAction::TypeUnicode { text } => Self::TypeUnicode { text },
        }
    }
}

impl From<UniversalInputAction> for WinInputAction {
    fn from(action: UniversalInputAction) -> Self {
        Self::from_universal(action)
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct WinInputLease {
    pub surface_id: String,
    pub hwnd: isize,
    pub expected_incarnation: u64,
    pub armed: bool,
}

/// Normalize a virtual-screen coordinate into Win32 `SendInput` absolute space `[0, 65535]`.
pub fn normalize_virtual_screen_coord(coord: i32, origin: i32, span: i32) -> i32 {
    let denom = (span - 1).max(1) as i64;
    (((coord - origin) as i64 * 65535) / denom).clamp(0, 65535) as i32
}

fn mouse_input(dx: i32, dy: i32, mouse_data: u32, dw_flags: MOUSE_EVENT_FLAGS) -> INPUT {
    INPUT {
        r#type: INPUT_MOUSE,
        Anonymous: INPUT_0 {
            mi: MOUSEINPUT {
                dx,
                dy,
                mouseData: mouse_data,
                dwFlags: dw_flags,
                time: 0,
                dwExtraInfo: GHOST_HANDS_AGENT_EXTRA_INFO,
            },
        },
    }
}

fn key_input(vk: u16, scan: u16, dw_flags: KEYBD_EVENT_FLAGS) -> INPUT {
    INPUT {
        r#type: INPUT_KEYBOARD,
        Anonymous: INPUT_0 {
            ki: KEYBDINPUT {
                wVk: VIRTUAL_KEY(vk),
                wScan: scan,
                dwFlags: dw_flags,
                time: 0,
                dwExtraInfo: GHOST_HANDS_AGENT_EXTRA_INFO,
            },
        },
    }
}

fn send_inputs(inputs: &[INPUT]) -> Result<(), PlatformError> {
    if inputs.is_empty() {
        return Ok(());
    }
    let sent = unsafe { SendInput(inputs, std::mem::size_of::<INPUT>() as i32) };
    if sent != inputs.len() as u32 {
        let err = unsafe { GetLastError().0 };
        return Err(PlatformError::SendInputFailed(err));
    }
    Ok(())
}

fn send_left_up_guard(norm_x: i32, norm_y: i32) {
    let release = [mouse_input(norm_x, norm_y, 0, ABS_VIRTUAL_LEFTUP)];
    let _ = unsafe { SendInput(&release, std::mem::size_of::<INPUT>() as i32) };
}

fn dedup_chord_modifiers(modifiers: &[u16], vk: u16) -> Vec<u16> {
    let mut out = Vec::with_capacity(modifiers.len());
    for &m in modifiers {
        if m != 0 && m != vk && !out.contains(&m) {
            out.push(m);
        }
    }
    out
}

fn resolve_normalized_point(
    hwnd: HWND,
    client_x: i32,
    client_y: i32,
    check_obscurity: bool,
) -> Result<(i32, i32), PlatformError> {
    let mut client_rect = RECT::default();
    if unsafe { GetClientRect(hwnd, &mut client_rect) }.is_err() {
        return Err(PlatformError::OutOfBounds);
    }
    let width = client_rect.right - client_rect.left;
    let height = client_rect.bottom - client_rect.top;
    if client_x < 0 || client_y < 0 || client_x >= width || client_y >= height {
        return Err(PlatformError::OutOfBounds);
    }

    let mut pt = POINT {
        x: client_x,
        y: client_y,
    };
    if !unsafe { ClientToScreen(hwnd, &mut pt) }.as_bool() {
        return Err(PlatformError::OutOfBounds);
    }

    let mut win_rect = RECT::default();
    if unsafe { GetWindowRect(hwnd, &mut win_rect) }.is_err() {
        return Err(PlatformError::OutOfBounds);
    }
    if pt.x < win_rect.left
        || pt.x >= win_rect.right
        || pt.y < win_rect.top
        || pt.y >= win_rect.bottom
    {
        return Err(PlatformError::OutOfBounds);
    }

    if check_obscurity {
        // Verify live click recipient is our leased hwnd (or a descendant of it)
        let hit = unsafe { WindowFromPoint(pt) };
        if hit != hwnd && unsafe { GetAncestor(hit, GA_ROOT) } != hwnd {
            return Err(PlatformError::ObscuredTarget);
        }
    }

    let vx = unsafe { GetSystemMetrics(SM_XVIRTUALSCREEN) };
    let vy = unsafe { GetSystemMetrics(SM_YVIRTUALSCREEN) };
    let vw = unsafe { GetSystemMetrics(SM_CXVIRTUALSCREEN) }.max(1);
    let vh = unsafe { GetSystemMetrics(SM_CYVIRTUALSCREEN) }.max(1);

    Ok((
        normalize_virtual_screen_coord(pt.x, vx, vw),
        normalize_virtual_screen_coord(pt.y, vy, vh),
    ))
}

pub struct WinSendInputAdapter {
    lease: WinInputLease,
    interrupt_source: WinHumanInterruptSource,
}

impl WinSendInputAdapter {
    pub fn new(lease: WinInputLease, interrupt_source: WinHumanInterruptSource) -> Self {
        Self {
            lease,
            interrupt_source,
        }
    }

    pub fn disarm(&mut self) {
        self.lease.armed = false;
    }

    pub fn is_armed(&self) -> bool {
        self.lease.armed
    }

    pub fn interrupt_source(&self) -> &WinHumanInterruptSource {
        &self.interrupt_source
    }

    pub fn interrupt_source_mut(&mut self) -> &mut WinHumanInterruptSource {
        &mut self.interrupt_source
    }

    pub fn current_modifier_state() -> ModifierState {
        let down = |vk: VIRTUAL_KEY| unsafe { (GetAsyncKeyState(vk.0 as i32) as u16 & 0x8000) != 0 };
        ModifierState {
            shift: down(VK_SHIFT),
            ctrl: down(VK_CONTROL),
            alt: down(VK_MENU),
            meta: down(VK_LWIN) || down(VK_RWIN),
        }
    }

    fn check_kill_and_preempt(&mut self, check_preemption: bool) -> Result<(), PlatformError> {
        if self.interrupt_source.is_kill_switch_active() {
            self.disarm();
            return Err(PlatformError::KillSwitchActive);
        }
        if check_preemption {
            if let Some(sample) = self.interrupt_source.poll_interrupt() {
                if self.interrupt_source.should_revoke_generation(&sample) {
                    self.disarm();
                    return Err(PlatformError::HumanPreempted);
                }
            }
        }
        Ok(())
    }

    pub fn dispatch_action(
        &mut self,
        action: WinInputAction,
        actual_incarnation: u64,
        expected_modifiers: ModifierState,
    ) -> Result<(), PlatformError> {
        self.dispatch_action_inner(action, actual_incarnation, Some(expected_modifiers), false)
    }

    fn is_current_thread_on_input_desktop() -> bool {
        use windows::Win32::Foundation::HANDLE;
        use windows::Win32::System::StationsAndDesktops::{
            CloseDesktop, GetThreadDesktop, GetUserObjectInformationW, OpenInputDesktop,
            DESKTOP_ACCESS_FLAGS, DESKTOP_CONTROL_FLAGS, UOI_NAME,
        };
        use windows::Win32::System::Threading::GetCurrentThreadId;

        unsafe fn desktop_name(
            hdesk: windows::Win32::System::StationsAndDesktops::HDESK,
        ) -> Option<String> {
            let mut needed: u32 = 0;
            let _ = GetUserObjectInformationW(
                HANDLE(hdesk.0),
                UOI_NAME,
                None,
                0,
                Some(&mut needed),
            );
            if needed == 0 {
                return None;
            }
            let mut buf = vec![0u16; (needed as usize).div_ceil(2)];
            if GetUserObjectInformationW(
                HANDLE(hdesk.0),
                UOI_NAME,
                Some(buf.as_mut_ptr() as *mut core::ffi::c_void),
                needed,
                Some(&mut needed),
            )
            .is_err()
            {
                return None;
            }
            let len = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
            Some(String::from_utf16_lossy(&buf[..len]))
        }

        unsafe {
            let input_desk = match OpenInputDesktop(
                DESKTOP_CONTROL_FLAGS(0),
                false,
                DESKTOP_ACCESS_FLAGS(0x0001),
            ) {
                Ok(d) => d,
                Err(_) => return true,
            };
            let thread_desk = match GetThreadDesktop(GetCurrentThreadId()) {
                Ok(d) => d,
                Err(_) => {
                    let _ = CloseDesktop(input_desk);
                    return true;
                }
            };
            let input_name = desktop_name(input_desk);
            let thread_name = desktop_name(thread_desk);
            let _ = CloseDesktop(input_desk);
            match (input_name, thread_name) {
                (Some(a), Some(b)) => a.eq_ignore_ascii_case(&b),
                _ => true,
            }
        }
    }

    /// Dispatch a `WinInputAction` when the current thread is on the active interactive input desktop.
    ///
    /// NOTE: Win32 `SendInput` always targets the active interactive input desktop and cannot
    /// actuate an off-screen `HDESK` without `SwitchDesktop`. This path is therefore reserved for
    /// armed Watchable OS Virtual Desktop / Foreground Co-Pilot workflows; off-screen `HDESK`
    /// surfaces must use `PostMessageW` / `KeyChord` / UIA instead.
    pub fn dispatch_action_in_isolated_desktop(
        &mut self,
        action: WinInputAction,
        actual_incarnation: u64,
    ) -> Result<(), PlatformError> {
        if !Self::is_current_thread_on_input_desktop() {
            return Err(PlatformError::PermissionDenied(
                "sendinput_offscreen_hdesk_unsupported",
            ));
        }
        self.dispatch_action_inner(action, actual_incarnation, None, true)
    }

    /// Build a single contiguous `Vec<INPUT>` for a batch of actions and dispatch
    /// them through a single Win32 `SendInput` syscall.
    ///
    /// Kill-switch and human preemption checks run before any input is dispatched.
    /// Returns the total number of `INPUT` structs submitted.
    pub fn execute_batch(
        &mut self,
        lease: &WinInputLease,
        actions: &[WinInputAction],
    ) -> Result<usize, PlatformError> {
        self.check_kill_and_preempt(true)?;

        if !self.lease.armed || !lease.armed {
            return Err(PlatformError::PermissionDenied("input_adapter_disarmed"));
        }
        if lease.surface_id != self.lease.surface_id || lease.hwnd != self.lease.hwnd {
            return Err(PlatformError::UnknownSurface(lease.surface_id.clone()));
        }
        if self.lease.expected_incarnation != lease.expected_incarnation {
            return Err(PlatformError::RecycledHandle {
                expected: self.lease.expected_incarnation,
                actual: lease.expected_incarnation,
            });
        }
        let hwnd = HWND(lease.hwnd as _);
        if !unsafe { IsWindow(hwnd) }.as_bool() {
            return Err(PlatformError::UnknownSurface(lease.surface_id.clone()));
        }
        if actions.is_empty() {
            return Ok(0);
        }

        let mut inputs = Vec::with_capacity(actions.len() * 3);
        for action in actions {
            match action {
                WinInputAction::Move { client_x, client_y } => {
                    let (nx, ny) = resolve_normalized_point(hwnd, *client_x, *client_y, false)?;
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE));
                }
                WinInputAction::LeftClick { client_x, client_y } => {
                    let (nx, ny) = resolve_normalized_point(hwnd, *client_x, *client_y, false)?;
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE));
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_LEFTDOWN));
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_LEFTUP));
                }
                WinInputAction::RightClick { client_x, client_y } => {
                    let (nx, ny) = resolve_normalized_point(hwnd, *client_x, *client_y, false)?;
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE));
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_RIGHTDOWN));
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_RIGHTUP));
                }
                WinInputAction::MiddleClick { client_x, client_y } => {
                    let (nx, ny) = resolve_normalized_point(hwnd, *client_x, *client_y, false)?;
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE));
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_MIDDLEDOWN));
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_MIDDLEUP));
                }
                WinInputAction::DoubleClick { client_x, client_y } => {
                    let (nx, ny) = resolve_normalized_point(hwnd, *client_x, *client_y, false)?;
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE));
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_LEFTDOWN));
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_LEFTUP));
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_LEFTDOWN));
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_LEFTUP));
                }
                WinInputAction::Drag {
                    from_x,
                    from_y,
                    to_x,
                    to_y,
                    steps,
                } => {
                    let start_norm = resolve_normalized_point(hwnd, *from_x, *from_y, false)?;
                    let _end_norm = resolve_normalized_point(hwnd, *to_x, *to_y, false)?;
                    let points = interpolate_drag_points(*from_x, *from_y, *to_x, *to_y, *steps);
                    inputs.push(mouse_input(start_norm.0, start_norm.1, 0, ABS_VIRTUAL_MOVE));
                    inputs.push(mouse_input(
                        start_norm.0,
                        start_norm.1,
                        0,
                        ABS_VIRTUAL_LEFTDOWN,
                    ));
                    let mut last_norm = start_norm;
                    for &(px, py) in points.iter().skip(1) {
                        let next_norm = resolve_normalized_point(hwnd, px, py, false)?;
                        inputs.push(mouse_input(next_norm.0, next_norm.1, 0, ABS_VIRTUAL_MOVE));
                        last_norm = next_norm;
                    }
                    inputs.push(mouse_input(
                        last_norm.0,
                        last_norm.1,
                        0,
                        ABS_VIRTUAL_LEFTUP,
                    ));
                }
                WinInputAction::WheelScroll {
                    client_x,
                    client_y,
                    delta_x,
                    delta_y,
                } => {
                    let (nx, ny) = resolve_normalized_point(hwnd, *client_x, *client_y, false)?;
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE));
                    if *delta_y != 0 {
                        inputs.push(mouse_input(nx, ny, *delta_y as u32, MOUSEEVENTF_WHEEL));
                    }
                    if *delta_x != 0 {
                        inputs.push(mouse_input(nx, ny, *delta_x as u32, MOUSEEVENTF_HWHEEL));
                    }
                }
                WinInputAction::KeyPress { vk } => {
                    if *vk == 0 {
                        return Err(PlatformError::PermissionDenied("invalid_virtual_key"));
                    }
                    inputs.push(key_input(*vk, 0, Default::default()));
                    inputs.push(key_input(*vk, 0, KEYEVENTF_KEYUP));
                }
                WinInputAction::KeyDown { vk } => {
                    if *vk == 0 {
                        return Err(PlatformError::PermissionDenied("invalid_virtual_key"));
                    }
                    inputs.push(key_input(*vk, 0, Default::default()));
                }
                WinInputAction::KeyUp { vk } => {
                    if *vk == 0 {
                        return Err(PlatformError::PermissionDenied("invalid_virtual_key"));
                    }
                    inputs.push(key_input(*vk, 0, KEYEVENTF_KEYUP));
                }
                WinInputAction::MouseDown {
                    button,
                    client_x,
                    client_y,
                } => {
                    let (nx, ny) = resolve_normalized_point(hwnd, *client_x, *client_y, false)?;
                    let button_flag = match button {
                        MouseButton::Left => ABS_VIRTUAL_LEFTDOWN,
                        MouseButton::Right => ABS_VIRTUAL_RIGHTDOWN,
                        MouseButton::Middle => ABS_VIRTUAL_MIDDLEDOWN,
                    };
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE));
                    inputs.push(mouse_input(nx, ny, 0, button_flag));
                }
                WinInputAction::MouseUp {
                    button,
                    client_x,
                    client_y,
                } => {
                    let (nx, ny) = resolve_normalized_point(hwnd, *client_x, *client_y, false)?;
                    let button_flag = match button {
                        MouseButton::Left => ABS_VIRTUAL_LEFTUP,
                        MouseButton::Right => ABS_VIRTUAL_RIGHTUP,
                        MouseButton::Middle => ABS_VIRTUAL_MIDDLEUP,
                    };
                    inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE));
                    inputs.push(mouse_input(nx, ny, 0, button_flag));
                }
                WinInputAction::KeyChord { modifiers, vk } => {
                    if *vk == 0 {
                        return Err(PlatformError::PermissionDenied("invalid_virtual_key"));
                    }
                    let dedup_mods = dedup_chord_modifiers(modifiers, *vk);
                    for &m in &dedup_mods {
                        inputs.push(key_input(m, 0, Default::default()));
                    }
                    inputs.push(key_input(*vk, 0, Default::default()));
                    inputs.push(key_input(*vk, 0, KEYEVENTF_KEYUP));
                    for &m in dedup_mods.iter().rev() {
                        inputs.push(key_input(m, 0, KEYEVENTF_KEYUP));
                    }
                }
                WinInputAction::TypeUnicode { text } => {
                    for unit in encode_utf16_units(text) {
                        inputs.push(key_input(0, unit, KEYEVENTF_UNICODE));
                        inputs.push(key_input(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP));
                    }
                }
            }
        }

        let count = inputs.len();
        send_inputs(&inputs)?;
        self.interrupt_source.record_agent_input_tick();
        Ok(count)
    }

    fn dispatch_action_inner(
        &mut self,
        action: WinInputAction,
        actual_incarnation: u64,
        expected_modifiers: Option<ModifierState>,
        isolated_desktop: bool,
    ) -> Result<(), PlatformError> {
        let check_foreground = !isolated_desktop;

        // 1 & 2. Kill-switch and (in foreground mode) human preemption checks
        self.check_kill_and_preempt(check_foreground)?;

        // 3. Armed check
        if !self.lease.armed {
            return Err(PlatformError::PermissionDenied("input_adapter_disarmed"));
        }
        // 4. Valid window handle check
        let hwnd = HWND(self.lease.hwnd as _);
        if !unsafe { IsWindow(hwnd) }.as_bool() {
            return Err(PlatformError::UnknownSurface(self.lease.surface_id.clone()));
        }
        // 5. Incarnation match check
        if self.lease.expected_incarnation != actual_incarnation {
            return Err(PlatformError::RecycledHandle {
                expected: self.lease.expected_incarnation,
                actual: actual_incarnation,
            });
        }
        if check_foreground {
            // 6. Foreground window focus check
            if unsafe { GetForegroundWindow() } != hwnd {
                return Err(PlatformError::StaleFocus);
            }
            // 7. Live modifier state check
            if let Some(expected) = expected_modifiers {
                let live_mods = Self::current_modifier_state();
                if live_mods != expected {
                    return Err(PlatformError::UnexpectedModifiers);
                }
            }
        }

        // 8 & 9. Execute scoped Win32 SendInput
        match action {
            WinInputAction::Move { client_x, client_y } => {
                let (nx, ny) =
                    resolve_normalized_point(hwnd, client_x, client_y, check_foreground)?;
                send_inputs(&[mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE)])?;
            }
            WinInputAction::LeftClick { client_x, client_y } => {
                let (nx, ny) =
                    resolve_normalized_point(hwnd, client_x, client_y, check_foreground)?;
                send_inputs(&[
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE),
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_LEFTDOWN),
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_LEFTUP),
                ])?;
            }
            WinInputAction::RightClick { client_x, client_y } => {
                let (nx, ny) =
                    resolve_normalized_point(hwnd, client_x, client_y, check_foreground)?;
                send_inputs(&[
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE),
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_RIGHTDOWN),
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_RIGHTUP),
                ])?;
            }
            WinInputAction::MiddleClick { client_x, client_y } => {
                let (nx, ny) =
                    resolve_normalized_point(hwnd, client_x, client_y, check_foreground)?;
                send_inputs(&[
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE),
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_MIDDLEDOWN),
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_MIDDLEUP),
                ])?;
            }
            WinInputAction::DoubleClick { client_x, client_y } => {
                let (nx, ny) =
                    resolve_normalized_point(hwnd, client_x, client_y, check_foreground)?;
                send_inputs(&[
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE),
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_LEFTDOWN),
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_LEFTUP),
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_LEFTDOWN),
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_LEFTUP),
                ])?;
            }
            WinInputAction::Drag {
                from_x,
                from_y,
                to_x,
                to_y,
                steps,
            } => {
                // Validate BOTH endpoints (bounds + obscurity in foreground mode) BEFORE LEFTDOWN
                let start_norm = resolve_normalized_point(hwnd, from_x, from_y, check_foreground)?;
                let _end_norm = resolve_normalized_point(hwnd, to_x, to_y, check_foreground)?;
                let points = interpolate_drag_points(from_x, from_y, to_x, to_y, steps);

                send_inputs(&[
                    mouse_input(start_norm.0, start_norm.1, 0, ABS_VIRTUAL_MOVE),
                    mouse_input(start_norm.0, start_norm.1, 0, ABS_VIRTUAL_LEFTDOWN),
                ])?;
                self.interrupt_source.record_agent_input_tick();

                let mut last_norm = start_norm;
                for &(px, py) in points.iter().skip(1) {
                    if let Err(err) = self.check_kill_and_preempt(check_foreground) {
                        send_left_up_guard(last_norm.0, last_norm.1);
                        return Err(err);
                    }
                    let next_norm = match resolve_normalized_point(hwnd, px, py, false) {
                        Ok(pt) => pt,
                        Err(err) => {
                            send_left_up_guard(last_norm.0, last_norm.1);
                            return Err(err);
                        }
                    };
                    if let Err(err) =
                        send_inputs(&[mouse_input(next_norm.0, next_norm.1, 0, ABS_VIRTUAL_MOVE)])
                    {
                        send_left_up_guard(last_norm.0, last_norm.1);
                        return Err(err);
                    }
                    last_norm = next_norm;
                    self.interrupt_source.record_agent_input_tick();
                }

                send_inputs(&[mouse_input(last_norm.0, last_norm.1, 0, ABS_VIRTUAL_LEFTUP)])?;
            }
            WinInputAction::WheelScroll {
                client_x,
                client_y,
                delta_x,
                delta_y,
            } => {
                let (nx, ny) =
                    resolve_normalized_point(hwnd, client_x, client_y, check_foreground)?;
                let mut inputs = Vec::with_capacity(3);
                inputs.push(mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE));
                if delta_y != 0 {
                    inputs.push(mouse_input(nx, ny, delta_y as u32, MOUSEEVENTF_WHEEL));
                }
                if delta_x != 0 {
                    inputs.push(mouse_input(nx, ny, delta_x as u32, MOUSEEVENTF_HWHEEL));
                }
                send_inputs(&inputs)?;
            }
            WinInputAction::KeyPress { vk } => {
                if vk == 0 {
                    return Err(PlatformError::PermissionDenied("invalid_virtual_key"));
                }
                send_inputs(&[
                    key_input(vk, 0, Default::default()),
                    key_input(vk, 0, KEYEVENTF_KEYUP),
                ])?;
            }
            WinInputAction::KeyDown { vk } => {
                if vk == 0 {
                    return Err(PlatformError::PermissionDenied("invalid_virtual_key"));
                }
                send_inputs(&[key_input(vk, 0, Default::default())])?;
            }
            WinInputAction::KeyUp { vk } => {
                if vk == 0 {
                    return Err(PlatformError::PermissionDenied("invalid_virtual_key"));
                }
                send_inputs(&[key_input(vk, 0, KEYEVENTF_KEYUP)])?;
            }
            WinInputAction::MouseDown {
                button,
                client_x,
                client_y,
            } => {
                let (nx, ny) =
                    resolve_normalized_point(hwnd, client_x, client_y, check_foreground)?;
                let button_flag = match button {
                    MouseButton::Left => ABS_VIRTUAL_LEFTDOWN,
                    MouseButton::Right => ABS_VIRTUAL_RIGHTDOWN,
                    MouseButton::Middle => ABS_VIRTUAL_MIDDLEDOWN,
                };
                send_inputs(&[
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE),
                    mouse_input(nx, ny, 0, button_flag),
                ])?;
            }
            WinInputAction::MouseUp {
                button,
                client_x,
                client_y,
            } => {
                let (nx, ny) =
                    resolve_normalized_point(hwnd, client_x, client_y, check_foreground)?;
                let button_flag = match button {
                    MouseButton::Left => ABS_VIRTUAL_LEFTUP,
                    MouseButton::Right => ABS_VIRTUAL_RIGHTUP,
                    MouseButton::Middle => ABS_VIRTUAL_MIDDLEUP,
                };
                send_inputs(&[
                    mouse_input(nx, ny, 0, ABS_VIRTUAL_MOVE),
                    mouse_input(nx, ny, 0, button_flag),
                ])?;
            }
            WinInputAction::KeyChord { modifiers, vk } => {
                if vk == 0 {
                    return Err(PlatformError::PermissionDenied("invalid_virtual_key"));
                }
                let dedup_mods = dedup_chord_modifiers(&modifiers, vk);
                let mut inputs = Vec::with_capacity(dedup_mods.len() * 2 + 2);
                for &m in &dedup_mods {
                    inputs.push(key_input(m, 0, Default::default()));
                }
                inputs.push(key_input(vk, 0, Default::default()));
                inputs.push(key_input(vk, 0, KEYEVENTF_KEYUP));
                for &m in dedup_mods.iter().rev() {
                    inputs.push(key_input(m, 0, KEYEVENTF_KEYUP));
                }
                send_inputs(&inputs)?;
            }
            WinInputAction::TypeUnicode { text } => {
                let units = encode_utf16_units(&text);
                if units.is_empty() {
                    self.interrupt_source.record_agent_input_tick();
                    return Ok(());
                }
                for (chunk_idx, chunk) in units.chunks(UNICODE_CHUNK_UNITS).enumerate() {
                    if chunk_idx > 0 {
                        self.check_kill_and_preempt(check_foreground)?;
                    }
                    let mut inputs = Vec::with_capacity(chunk.len() * 2);
                    for &unit in chunk {
                        inputs.push(key_input(0, unit, KEYEVENTF_UNICODE));
                        inputs.push(key_input(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP));
                    }
                    send_inputs(&inputs)?;
                    self.interrupt_source.record_agent_input_tick();
                }
                return Ok(());
            }
        }

        // 10. Record agent input tick so authorized actuation does not false-trigger preemption
        self.interrupt_source.record_agent_input_tick();
        Ok(())
    }
}

impl InputBoundary for WinSendInputAdapter {
    fn dispatch(&mut self, cmd: &InputCommand) -> Result<(), PlatformError> {
        if self.interrupt_source.is_kill_switch_active() {
            self.disarm();
            return Err(PlatformError::KillSwitchActive);
        }
        if let Some(sample) = self.interrupt_source.poll_interrupt() {
            if self.interrupt_source.should_revoke_generation(&sample) {
                self.disarm();
                return Err(PlatformError::HumanPreempted);
            }
        }
        if !self.lease.armed {
            return Err(PlatformError::PermissionDenied("input_adapter_disarmed"));
        }
        let hwnd = HWND(self.lease.hwnd as _);
        if !unsafe { IsWindow(hwnd) }.as_bool() {
            return Err(PlatformError::UnknownSurface(self.lease.surface_id.clone()));
        }
        if cmd.surface_id != self.lease.surface_id {
            return Err(PlatformError::UnknownSurface(cmd.surface_id.clone()));
        }
        if cmd.expected_incarnation != self.lease.expected_incarnation {
            return Err(PlatformError::RecycledHandle {
                expected: self.lease.expected_incarnation,
                actual: cmd.expected_incarnation,
            });
        }
        if cmd.expected_incarnation != cmd.actual_incarnation {
            return Err(PlatformError::RecycledHandle {
                expected: cmd.expected_incarnation,
                actual: cmd.actual_incarnation,
            });
        }
        if !cmd.focused || unsafe { GetForegroundWindow() } != hwnd {
            return Err(PlatformError::StaleFocus);
        }
        if !cmd.pointer_owned {
            return Err(PlatformError::PermissionDenied("pointer_not_owned"));
        }
        if cmd.obscured {
            return Err(PlatformError::ObscuredTarget);
        }
        let live_mods = Self::current_modifier_state();
        if cmd.expected_modifiers != cmd.actual_modifiers || live_mods != cmd.expected_modifiers {
            return Err(PlatformError::UnexpectedModifiers);
        }

        let mut client_rect = RECT::default();
        if unsafe { GetClientRect(hwnd, &mut client_rect) }.is_err() {
            return Err(PlatformError::OutOfBounds);
        }
        let width = client_rect.right - client_rect.left;
        let height = client_rect.bottom - client_rect.top;
        if cmd.x < 0 || cmd.y < 0 || cmd.x >= width || cmd.y >= height {
            return Err(PlatformError::OutOfBounds);
        }

        self.dispatch_action(
            WinInputAction::LeftClick {
                client_x: cmd.x,
                client_y: cmd.y,
            },
            cmd.actual_incarnation,
            cmd.expected_modifiers,
        )
    }

    fn is_armed(&self) -> bool {
        self.lease.armed
    }
}

#[cfg(test)]
mod tests {
    use super::normalize_virtual_screen_coord;

    #[test]
    fn normalizes_standard_1080p_bounds() {
        assert_eq!(normalize_virtual_screen_coord(0, 0, 1920), 0);
        assert_eq!(normalize_virtual_screen_coord(1919, 0, 1920), 65535);
    }

    #[test]
    fn normalizes_negative_virtual_screen_origin() {
        assert_eq!(normalize_virtual_screen_coord(-1920, -1920, 3840), 0);
        assert_eq!(normalize_virtual_screen_coord(1919, -1920, 3840), 65535);
    }

    #[test]
    fn handles_degenerate_span_safely() {
        assert_eq!(normalize_virtual_screen_coord(0, 0, 1), 0);
        assert_eq!(normalize_virtual_screen_coord(0, 0, 0), 0);
        assert_eq!(normalize_virtual_screen_coord(10, 0, 1), 65535);
        assert_eq!(normalize_virtual_screen_coord(-5, 0, -10), 0);
    }

    #[test]
    fn stamps_agent_extra_info_on_mouse_and_key_inputs() {
        use super::{key_input, mouse_input, ABS_VIRTUAL_MOVE, KEYEVENTF_KEYUP};
        use crate::platform::human_interrupt::GHOST_HANDS_AGENT_EXTRA_INFO;

        let mi = mouse_input(100, 200, 0, ABS_VIRTUAL_MOVE);
        let ki = key_input(0x41, 0, KEYEVENTF_KEYUP);
        unsafe {
            assert_eq!(mi.Anonymous.mi.dwExtraInfo, GHOST_HANDS_AGENT_EXTRA_INFO);
            assert_eq!(ki.Anonymous.ki.dwExtraInfo, GHOST_HANDS_AGENT_EXTRA_INFO);
        }
    }
}
