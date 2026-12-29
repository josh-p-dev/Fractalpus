use crate::platform::PlatformError;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ModifierState {
    pub shift: bool,
    pub ctrl: bool,
    pub alt: bool,
    pub meta: bool,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct InputCommand {
    pub surface_id: String,
    pub expected_incarnation: u64,
    pub actual_incarnation: u64,
    pub focused: bool,
    pub pointer_owned: bool,
    pub obscured: bool,
    pub expected_modifiers: ModifierState,
    pub actual_modifiers: ModifierState,
    pub x: i32,
    pub y: i32,
}

pub trait InputBoundary {
    fn dispatch(&mut self, cmd: &InputCommand) -> Result<(), PlatformError>;
    fn is_armed(&self) -> bool;
}

#[derive(Clone, Debug)]
pub struct OwnedWindowInputAdapter {
    armed: bool,
    backend_present: bool,
    dispatched: Vec<InputCommand>,
}

impl OwnedWindowInputAdapter {
    pub fn new_disabled() -> Self {
        Self {
            armed: false,
            backend_present: true,
            dispatched: Vec::new(),
        }
    }

    pub fn new_unavailable() -> Self {
        Self {
            armed: false,
            backend_present: false,
            dispatched: Vec::new(),
        }
    }

    /// Local recording adapter for owned-window testing only.
    /// Performs zero global desktop input, zero global hooks, and zero OS actuation.
    pub fn new_test_owned(armed: bool) -> Self {
        Self {
            armed,
            backend_present: true,
            dispatched: Vec::new(),
        }
    }

    pub fn dispatched_count(&self) -> usize {
        self.dispatched.len()
    }
}

impl InputBoundary for OwnedWindowInputAdapter {
    fn dispatch(&mut self, cmd: &InputCommand) -> Result<(), PlatformError> {
        if !self.backend_present {
            return Err(PlatformError::BackendUnavailable("input_backend_absent"));
        }
        if !self.armed {
            return Err(PlatformError::PermissionDenied("input_adapter_disarmed"));
        }
        if cmd.expected_incarnation != cmd.actual_incarnation {
            return Err(PlatformError::RecycledHandle {
                expected: cmd.expected_incarnation,
                actual: cmd.actual_incarnation,
            });
        }
        if !cmd.focused {
            return Err(PlatformError::StaleFocus);
        }
        if !cmd.pointer_owned {
            return Err(PlatformError::PermissionDenied("pointer_not_owned"));
        }
        if cmd.obscured {
            return Err(PlatformError::ObscuredTarget);
        }
        if cmd.expected_modifiers != cmd.actual_modifiers {
            return Err(PlatformError::UnexpectedModifiers);
        }
        self.dispatched.push(cmd.clone());
        Ok(())
    }

    fn is_armed(&self) -> bool {
        self.armed
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub enum InputScopeMode {
    IsolatedDesktop,
    ForegroundCopilot,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub enum MouseButton {
    Left,
    Right,
    Middle,
}

#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub enum UniversalInputAction {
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
    KeyChord {
        modifiers: Vec<u16>,
        vk: u16,
    },
    TypeUnicode {
        text: String,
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
}

/// Linearly interpolate drag coordinates from `(from_x, from_y)` to `(to_x, to_y)`.
///
/// Treats `steps == 0` as `1`, always returning `n + 1` points with the exact
/// start point at index `0` and exact end point at index `n`. Uses `i64`
/// arithmetic to avoid `i32` overflow on wide coordinate spans.
pub fn interpolate_drag_points(
    from_x: i32,
    from_y: i32,
    to_x: i32,
    to_y: i32,
    steps: u16,
) -> Vec<(i32, i32)> {
    let n = steps.max(1) as i64;
    let fx = from_x as i64;
    let fy = from_y as i64;
    let dx = (to_x as i64) - fx;
    let dy = (to_y as i64) - fy;
    let mut points = Vec::with_capacity((n as usize) + 1);
    for i in 0..=n {
        if i == 0 {
            points.push((from_x, from_y));
        } else if i == n {
            points.push((to_x, to_y));
        } else {
            let x = (fx + dx * i / n) as i32;
            let y = (fy + dy * i / n) as i32;
            points.push((x, y));
        }
    }
    points
}

/// Encode UTF-8 text into UTF-16 code units, preserving surrogate pairs.
pub fn encode_utf16_units(text: &str) -> Vec<u16> {
    text.encode_utf16().collect()
}

/// Parse a virtual-key name, single alphanumeric character, hex literal, or
/// multi-digit decimal code into its Win32 virtual-key (`VK_*`) value.
pub fn parse_vk_name(name: &str) -> Option<u16> {
    let lower = name.trim().to_ascii_lowercase();
    if lower.is_empty() {
        return None;
    }

    match lower.as_str() {
        // Modifiers
        "ctrl" | "control" => return Some(0x11),
        "lctrl" => return Some(0xA2),
        "rctrl" => return Some(0xA3),
        "shift" => return Some(0x10),
        "lshift" => return Some(0xA0),
        "rshift" => return Some(0xA1),
        "alt" | "menu" => return Some(0x12),
        "lalt" => return Some(0xA4),
        "ralt" => return Some(0xA5),
        "win" | "meta" | "super" | "lwin" => return Some(0x5B),
        "rwin" => return Some(0x5C),
        // Navigation / control
        "enter" | "return" => return Some(0x0D),
        "tab" => return Some(0x09),
        "esc" | "escape" => return Some(0x1B),
        "backspace" | "bs" => return Some(0x08),
        "delete" | "del" => return Some(0x2E),
        "insert" | "ins" => return Some(0x2D),
        "space" => return Some(0x20),
        "up" => return Some(0x26),
        "down" => return Some(0x28),
        "left" => return Some(0x25),
        "right" => return Some(0x27),
        "home" => return Some(0x24),
        "end" => return Some(0x23),
        "pgup" | "pageup" | "page_up" => return Some(0x21),
        "pgdn" | "pagedown" | "page_down" => return Some(0x22),
        _ => {}
    }

    // Single ASCII letter or digit MUST be handled before general decimal parsing.
    let bytes = lower.as_bytes();
    if bytes.len() == 1 {
        let b = bytes[0];
        if b.is_ascii_lowercase() {
            return Some(b.to_ascii_uppercase() as u16);
        }
        if b.is_ascii_digit() {
            return Some(b as u16);
        }
        return None;
    }

    // Function keys F1..F24 (0x70..=0x87)
    if let Some(num_str) = lower.strip_prefix('f') {
        if !num_str.is_empty() && num_str.bytes().all(|b| b.is_ascii_digit()) {
            if let Ok(n) = num_str.parse::<u16>() {
                if (1..=24).contains(&n) {
                    return Some(0x6F + n);
                }
            }
        }
    }

    // Hex literal "0x.." (non-zero valid u16)
    if let Some(hex) = lower.strip_prefix("0x") {
        if hex.is_empty() || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
            return None;
        }
        return u16::from_str_radix(hex, 16).ok().filter(|&v| v != 0);
    }

    // Multi-digit decimal u16 (reject 0)
    if lower.bytes().all(|b| b.is_ascii_digit()) {
        return lower.parse::<u16>().ok().filter(|&v| v != 0);
    }

    None
}
