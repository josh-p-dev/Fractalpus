#![cfg(all(windows, feature = "windows_live"))]

use windows::Win32::Foundation::{GetLastError, HWND, POINT, RECT};
use windows::Win32::Graphics::Gdi::ClientToScreen;
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetAsyncKeyState, SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBDINPUT,
    KEYEVENTF_KEYUP, MOUSEEVENTF_ABSOLUTE, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_MOVE, MOUSEEVENTF_VIRTUALDESK, MOUSEINPUT, VIRTUAL_KEY, VK_CONTROL, VK_LWIN,
    VK_MENU, VK_RWIN, VK_SHIFT,
};
use windows::Win32::UI::WindowsAndMessaging::{
    GetAncestor, GetClientRect, GetForegroundWindow, GetSystemMetrics, GetWindowRect, IsWindow,
    WindowFromPoint, GA_ROOT, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN,
    SM_YVIRTUALSCREEN,
};

use crate::platform::human_interrupt::HumanInterruptSource;
use crate::platform::input_boundary::{InputBoundary, InputCommand, ModifierState};
use crate::platform::interrupt_win::WinHumanInterruptSource;
use crate::platform::PlatformError;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum WinInputAction {
    LeftClick { client_x: i32, client_y: i32 },
    KeyPress { vk: u16 },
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

    pub fn dispatch_action(
        &mut self,
        action: WinInputAction,
        actual_incarnation: u64,
        expected_modifiers: ModifierState,
    ) -> Result<(), PlatformError> {
        // 1. Kill-switch check
        if self.interrupt_source.is_kill_switch_active() {
            self.disarm();
            return Err(PlatformError::KillSwitchActive);
        }
        // 2. Human preemption check
        if let Some(sample) = self.interrupt_source.poll_interrupt() {
            if self.interrupt_source.should_revoke_generation(&sample) {
                self.disarm();
                return Err(PlatformError::HumanPreempted);
            }
        }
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
        // 6. Foreground window focus check
        if unsafe { GetForegroundWindow() } != hwnd {
            return Err(PlatformError::StaleFocus);
        }
        // 7. Live modifier state check
        let live_mods = Self::current_modifier_state();
        if live_mods != expected_modifiers {
            return Err(PlatformError::UnexpectedModifiers);
        }

        // 8 & 9. Execute scoped Win32 SendInput
        match action {
            WinInputAction::LeftClick { client_x, client_y } => {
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

                // Verify live click recipient is our leased hwnd (or a descendant of it)
                let hit = unsafe { WindowFromPoint(pt) };
                if hit != hwnd && unsafe { GetAncestor(hit, GA_ROOT) } != hwnd {
                    return Err(PlatformError::ObscuredTarget);
                }

                let vx = unsafe { GetSystemMetrics(SM_XVIRTUALSCREEN) };
                let vy = unsafe { GetSystemMetrics(SM_YVIRTUALSCREEN) };
                let vw = unsafe { GetSystemMetrics(SM_CXVIRTUALSCREEN) }.max(1);
                let vh = unsafe { GetSystemMetrics(SM_CYVIRTUALSCREEN) }.max(1);

                let norm_x = normalize_virtual_screen_coord(pt.x, vx, vw);
                let norm_y = normalize_virtual_screen_coord(pt.y, vy, vh);

                let inputs = [
                    INPUT {
                        r#type: INPUT_MOUSE,
                        Anonymous: INPUT_0 {
                            mi: MOUSEINPUT {
                                dx: norm_x,
                                dy: norm_y,
                                mouseData: 0,
                                dwFlags: MOUSEEVENTF_MOVE
                                    | MOUSEEVENTF_ABSOLUTE
                                    | MOUSEEVENTF_VIRTUALDESK,
                                time: 0,
                                dwExtraInfo: 0,
                            },
                        },
                    },
                    INPUT {
                        r#type: INPUT_MOUSE,
                        Anonymous: INPUT_0 {
                            mi: MOUSEINPUT {
                                dx: norm_x,
                                dy: norm_y,
                                mouseData: 0,
                                dwFlags: MOUSEEVENTF_LEFTDOWN
                                    | MOUSEEVENTF_ABSOLUTE
                                    | MOUSEEVENTF_VIRTUALDESK,
                                time: 0,
                                dwExtraInfo: 0,
                            },
                        },
                    },
                    INPUT {
                        r#type: INPUT_MOUSE,
                        Anonymous: INPUT_0 {
                            mi: MOUSEINPUT {
                                dx: norm_x,
                                dy: norm_y,
                                mouseData: 0,
                                dwFlags: MOUSEEVENTF_LEFTUP
                                    | MOUSEEVENTF_ABSOLUTE
                                    | MOUSEEVENTF_VIRTUALDESK,
                                time: 0,
                                dwExtraInfo: 0,
                            },
                        },
                    },
                ];

                let sent = unsafe { SendInput(&inputs, std::mem::size_of::<INPUT>() as i32) };
                if sent != inputs.len() as u32 {
                    let err = unsafe { GetLastError().0 };
                    return Err(PlatformError::SendInputFailed(err));
                }
            }
            WinInputAction::KeyPress { vk } => {
                let inputs = [
                    INPUT {
                        r#type: INPUT_KEYBOARD,
                        Anonymous: INPUT_0 {
                            ki: KEYBDINPUT {
                                wVk: VIRTUAL_KEY(vk),
                                wScan: 0,
                                dwFlags: Default::default(),
                                time: 0,
                                dwExtraInfo: 0,
                            },
                        },
                    },
                    INPUT {
                        r#type: INPUT_KEYBOARD,
                        Anonymous: INPUT_0 {
                            ki: KEYBDINPUT {
                                wVk: VIRTUAL_KEY(vk),
                                wScan: 0,
                                dwFlags: KEYEVENTF_KEYUP,
                                time: 0,
                                dwExtraInfo: 0,
                            },
                        },
                    },
                ];

                let sent = unsafe { SendInput(&inputs, std::mem::size_of::<INPUT>() as i32) };
                if sent != inputs.len() as u32 {
                    let err = unsafe { GetLastError().0 };
                    return Err(PlatformError::SendInputFailed(err));
                }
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
}
