//! Input Fidelity Integration Tests for `fractalpus-ghost-hands`.
//!
//! Offline cross-platform tests always compile and run under default `cargo test`.
//! Live Win32 tests run under `#[cfg(all(windows, feature = "windows_live"))]`:
//!
//! ```sh
//! cargo test --test input_fidelity --features windows_live -- --nocapture
//! ```

use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;

use fractalpus_ghost_hands::platform::input_boundary::{
    encode_utf16_units, interpolate_drag_points, parse_vk_name, InputScopeMode, MouseButton,
    UniversalInputAction,
};
use fractalpus_ghost_hands::platform::window_message::{
    encode_action, pack_client_coords, pack_key_lparam, parse_action_kind, EncodedWindowMessage,
    WindowMessageAction, WindowMessageAdapter, MK_LBUTTON, MK_MBUTTON, MK_RBUTTON, WHEEL_DELTA,
    WM_CHAR, WM_KEYDOWN, WM_KEYUP, WM_LBUTTONDBLCLK, WM_LBUTTONDOWN, WM_LBUTTONUP,
    WM_MBUTTONDOWN, WM_MBUTTONUP, WM_MOUSEHWHEEL, WM_MOUSEWHEEL, WM_RBUTTONDOWN, WM_RBUTTONUP,
    WM_SYSKEYDOWN, WM_SYSKEYUP,
};
use fractalpus_ghost_hands::world_state::{
    ActionChannel, ActionChannelKind, ActionRequest, DispatchError, KillSwitch, StaticAllowlist,
    SurfaceId, WorldState,
};

struct ToggleKillSwitch {
    engaged: AtomicBool,
}

impl ToggleKillSwitch {
    fn new(engaged: bool) -> Self {
        Self {
            engaged: AtomicBool::new(engaged),
        }
    }
}

impl KillSwitch for ToggleKillSwitch {
    fn is_engaged(&self) -> bool {
        self.engaged.load(Ordering::SeqCst)
    }
}

/// Kill-switch that returns `false` for `trip_after` checks, then latches `true`.
struct CountdownKillSwitch {
    remaining_before_trip: AtomicUsize,
    calls: AtomicUsize,
}

impl CountdownKillSwitch {
    fn new(trip_after: usize) -> Self {
        Self {
            remaining_before_trip: AtomicUsize::new(trip_after),
            calls: AtomicUsize::new(0),
        }
    }

    fn calls(&self) -> usize {
        self.calls.load(Ordering::SeqCst)
    }
}

impl KillSwitch for CountdownKillSwitch {
    fn is_engaged(&self) -> bool {
        self.calls.fetch_add(1, Ordering::SeqCst);
        let prev = self.remaining_before_trip.load(Ordering::SeqCst);
        if prev == 0 {
            return true;
        }
        let _ = self.remaining_before_trip.compare_exchange(
            prev,
            prev - 1,
            Ordering::SeqCst,
            Ordering::SeqCst,
        );
        false
    }
}

// ============================================================================
// 1. Offline cross-platform tests (always compiled)
// ============================================================================

#[test]
fn offline_interpolate_drag_points_edge_and_large_coords() {
    // steps == 0 must not divide by zero and must return exact start & end.
    let zero = interpolate_drag_points(10, 20, 110, 220, 0);
    assert_eq!(zero, vec![(10, 20), (110, 220)]);

    // steps == 1 returns exact start & end.
    let one = interpolate_drag_points(10, 20, 110, 220, 1);
    assert_eq!(one, vec![(10, 20), (110, 220)]);

    // Multi-step diagonal.
    let diag = interpolate_drag_points(0, 0, 100, 200, 4);
    assert_eq!(diag.len(), 5);
    assert_eq!(diag[0], (0, 0));
    assert_eq!(diag[1], (25, 50));
    assert_eq!(diag[2], (50, 100));
    assert_eq!(diag[3], (75, 150));
    assert_eq!(diag[4], (100, 200));

    // Negative coordinates.
    let neg = interpolate_drag_points(-400, 200, 400, -200, 4);
    assert_eq!(neg.len(), 5);
    assert_eq!(neg.first().copied(), Some((-400, 200)));
    assert_eq!(neg[2], (0, 0));
    assert_eq!(neg.last().copied(), Some((400, -200)));

    // Large coordinates across nearly the full i32 range must not overflow.
    let from_x = i32::MIN + 100;
    let from_y = i32::MAX - 100;
    let to_x = i32::MAX - 100;
    let to_y = i32::MIN + 100;
    let large = interpolate_drag_points(from_x, from_y, to_x, to_y, 4);
    assert_eq!(large.len(), 5);
    assert_eq!(large.first().copied(), Some((from_x, from_y)));
    assert_eq!(large.last().copied(), Some((to_x, to_y)));
    // Midpoint should be near (0, 0).
    assert!(large[2].0.abs() <= 1);
    assert!(large[2].1.abs() <= 1);
}

#[test]
fn offline_encode_utf16_units_ascii_bmp_and_astral() {
    assert_eq!(encode_utf16_units(""), Vec::<u16>::new());

    let ascii = "Hello, World! 123";
    assert_eq!(
        encode_utf16_units(ascii),
        ascii.encode_utf16().collect::<Vec<u16>>()
    );

    let bmp = "héllo 世界";
    assert_eq!(
        encode_utf16_units(bmp),
        bmp.encode_utf16().collect::<Vec<u16>>()
    );
    assert_eq!(encode_utf16_units(bmp).len(), 8);

    // Astral emoji must encode as UTF-16 surrogate pairs (2 u16 units each -> 4 total).
    let astral = "🚀🦀";
    let units = encode_utf16_units(astral);
    assert_eq!(units.len(), 4);
    assert_eq!(units, astral.encode_utf16().collect::<Vec<u16>>());
    assert_eq!(String::from_utf16(&units).unwrap(), astral);
}

#[test]
fn offline_parse_vk_name_all_categories_and_invalid() {
    // Modifiers
    let modifiers = [
        ("ctrl", 0x11),
        ("control", 0x11),
        (" CTRL ", 0x11),
        ("lctrl", 0xA2),
        ("rctrl", 0xA3),
        ("shift", 0x10),
        ("lshift", 0xA0),
        ("rshift", 0xA1),
        ("alt", 0x12),
        ("menu", 0x12),
        ("lalt", 0xA4),
        ("ralt", 0xA5),
        ("win", 0x5B),
        ("meta", 0x5B),
        ("super", 0x5B),
        ("lwin", 0x5B),
        ("rwin", 0x5C),
    ];
    for (name, expected) in modifiers {
        assert_eq!(parse_vk_name(name), Some(expected), "modifier {name:?}");
    }

    // Navigation / control keys
    let nav = [
        ("enter", 0x0D),
        ("return", 0x0D),
        ("tab", 0x09),
        ("esc", 0x1B),
        ("escape", 0x1B),
        ("backspace", 0x08),
        ("bs", 0x08),
        ("delete", 0x2E),
        ("del", 0x2E),
        ("insert", 0x2D),
        ("ins", 0x2D),
        ("space", 0x20),
        ("up", 0x26),
        ("down", 0x28),
        ("left", 0x25),
        ("right", 0x27),
        ("home", 0x24),
        ("end", 0x23),
        ("pgup", 0x21),
        ("pageup", 0x21),
        ("page_up", 0x21),
        ("pgdn", 0x22),
        ("pagedown", 0x22),
        ("page_down", 0x22),
    ];
    for (name, expected) in nav {
        assert_eq!(parse_vk_name(name), Some(expected), "nav key {name:?}");
    }

    // Function keys F1..F24
    for n in 1u16..=24 {
        let lower = format!("f{n}");
        let upper = format!(" F{n} ");
        let expected = 0x70 + (n - 1);
        assert_eq!(parse_vk_name(&lower), Some(expected), "key {lower:?}");
        assert_eq!(parse_vk_name(&upper), Some(expected), "key {upper:?}");
    }

    // Single ASCII letters a..z (case-insensitive + trimmed)
    for b in b'a'..=b'z' {
        let ch = b as char;
        let expected = (b.to_ascii_uppercase()) as u16;
        assert_eq!(parse_vk_name(&ch.to_string()), Some(expected));
        assert_eq!(
            parse_vk_name(&format!(" {} ", ch.to_ascii_uppercase())),
            Some(expected)
        );
    }

    // CRITICAL: Single ASCII digits 0..9 map to VK '0'..'9' (0x30..=0x39), NOT decimal 0..9.
    for d in 0u16..=9 {
        let s = d.to_string();
        assert_eq!(
            parse_vk_name(&s),
            Some(0x30 + d),
            "digit {s:?} must map to VK 0x{:02X}",
            0x30 + d
        );
        assert_eq!(parse_vk_name(&format!("  {s}\t")), Some(0x30 + d));
    }

    // Hex 0x.. / 0X..
    assert_eq!(parse_vk_name("0x41"), Some(0x41));
    assert_eq!(parse_vk_name("0X0D"), Some(0x0D));
    assert_eq!(parse_vk_name("  0x7a  "), Some(0x7A));

    // Multi-digit decimal u16
    assert_eq!(parse_vk_name("65"), Some(65));
    assert_eq!(parse_vk_name("13"), Some(13));
    assert_eq!(parse_vk_name(" 112 "), Some(112));

    // Invalid inputs
    for bad in [
        "",
        "   ",
        "0x0",
        "0xZZZZ",
        "not_a_key",
        "99999",
        "f0",
        "f25",
        "0x10000",
        "-1",
        "00",
    ] {
        assert_eq!(parse_vk_name(bad), None, "expected None for {bad:?}");
    }
}

#[test]
fn offline_serde_roundtrip_universal_types() {
    for mode in [
        InputScopeMode::IsolatedDesktop,
        InputScopeMode::ForegroundCopilot,
    ] {
        let json = serde_json::to_string(&mode).unwrap();
        let decoded: InputScopeMode = serde_json::from_str(&json).unwrap();
        assert_eq!(decoded, mode);
    }

    for btn in [MouseButton::Left, MouseButton::Right, MouseButton::Middle] {
        let json = serde_json::to_string(&btn).unwrap();
        let decoded: MouseButton = serde_json::from_str(&json).unwrap();
        assert_eq!(decoded, btn);
    }

    let actions = vec![
        UniversalInputAction::Move {
            client_x: 12,
            client_y: 34,
        },
        UniversalInputAction::LeftClick {
            client_x: 5,
            client_y: 6,
        },
        UniversalInputAction::RightClick {
            client_x: 7,
            client_y: 8,
        },
        UniversalInputAction::MiddleClick {
            client_x: 9,
            client_y: 10,
        },
        UniversalInputAction::DoubleClick {
            client_x: 11,
            client_y: 12,
        },
        UniversalInputAction::Drag {
            from_x: 1,
            from_y: 2,
            to_x: 100,
            to_y: 200,
            steps: 8,
        },
        UniversalInputAction::WheelScroll {
            client_x: 50,
            client_y: 60,
            delta_x: -120,
            delta_y: 240,
        },
        UniversalInputAction::KeyPress { vk: 0x41 },
        UniversalInputAction::KeyDown { vk: 0x41 },
        UniversalInputAction::KeyUp { vk: 0x41 },
        UniversalInputAction::MouseDown {
            button: MouseButton::Left,
            client_x: 13,
            client_y: 14,
        },
        UniversalInputAction::MouseDown {
            button: MouseButton::Right,
            client_x: 15,
            client_y: 16,
        },
        UniversalInputAction::MouseDown {
            button: MouseButton::Middle,
            client_x: 17,
            client_y: 18,
        },
        UniversalInputAction::MouseUp {
            button: MouseButton::Left,
            client_x: 19,
            client_y: 20,
        },
        UniversalInputAction::MouseUp {
            button: MouseButton::Right,
            client_x: 21,
            client_y: 22,
        },
        UniversalInputAction::MouseUp {
            button: MouseButton::Middle,
            client_x: 23,
            client_y: 24,
        },
        UniversalInputAction::KeyChord {
            modifiers: vec![0x11, 0x10],
            vk: 0x42,
        },
        UniversalInputAction::TypeUnicode {
            text: "héllo 世界 🚀🦀".to_string(),
        },
    ];

    for action in actions {
        let json = serde_json::to_string(&action).unwrap();
        let decoded: UniversalInputAction = serde_json::from_str(&json).unwrap();
        assert_eq!(decoded, action);
    }
}

#[test]
fn offline_window_message_encode_and_parse_all_variants() {
    // Existing variants remain intact.
    assert_eq!(
        parse_action_kind("click:10,20").unwrap(),
        WindowMessageAction::Click { x: 10, y: 20 }
    );
    assert_eq!(
        parse_action_kind("key:65:30").unwrap(),
        WindowMessageAction::Key {
            vk: 65,
            scan_code: 30,
            extended: false,
        }
    );

    // KeyDown (default scan_code and explicit scan_code)
    let kd_default = parse_action_kind("key_down:65").unwrap();
    assert_eq!(
        kd_default,
        WindowMessageAction::KeyDown {
            vk: 65,
            scan_code: 0,
            extended: false,
        }
    );
    assert_eq!(
        encode_action(&kd_default),
        vec![EncodedWindowMessage {
            msg: WM_KEYDOWN,
            wparam: 65,
            lparam: pack_key_lparam(1, 0, false, false, false),
        }]
    );

    let kd_scan = parse_action_kind("key_down:65:30").unwrap();
    assert_eq!(
        kd_scan,
        WindowMessageAction::KeyDown {
            vk: 65,
            scan_code: 30,
            extended: false,
        }
    );
    assert_eq!(
        encode_action(&kd_scan),
        vec![EncodedWindowMessage {
            msg: WM_KEYDOWN,
            wparam: 65,
            lparam: pack_key_lparam(1, 30, false, false, false),
        }]
    );

    // KeyUp (default scan_code and explicit scan_code)
    let ku_default = parse_action_kind("key_up:65").unwrap();
    assert_eq!(
        ku_default,
        WindowMessageAction::KeyUp {
            vk: 65,
            scan_code: 0,
            extended: false,
        }
    );
    assert_eq!(
        encode_action(&ku_default),
        vec![EncodedWindowMessage {
            msg: WM_KEYUP,
            wparam: 65,
            lparam: pack_key_lparam(1, 0, false, true, true),
        }]
    );

    let ku_scan = parse_action_kind("key_up:65:30").unwrap();
    assert_eq!(
        ku_scan,
        WindowMessageAction::KeyUp {
            vk: 65,
            scan_code: 30,
            extended: false,
        }
    );
    assert_eq!(
        encode_action(&ku_scan),
        vec![EncodedWindowMessage {
            msg: WM_KEYUP,
            wparam: 65,
            lparam: pack_key_lparam(1, 30, false, true, true),
        }]
    );

    // RightClick
    let rc = parse_action_kind("right_click:12,34").unwrap();
    assert_eq!(rc, WindowMessageAction::RightClick { x: 12, y: 34 });
    let rc_lp = pack_client_coords(12, 34);
    assert_eq!(
        encode_action(&rc),
        vec![
            EncodedWindowMessage {
                msg: WM_RBUTTONDOWN,
                wparam: MK_RBUTTON,
                lparam: rc_lp,
            },
            EncodedWindowMessage {
                msg: WM_RBUTTONUP,
                wparam: 0,
                lparam: rc_lp,
            },
        ]
    );

    // MiddleClick
    let mc = parse_action_kind("middle_click:56,78").unwrap();
    assert_eq!(mc, WindowMessageAction::MiddleClick { x: 56, y: 78 });
    let mc_lp = pack_client_coords(56, 78);
    assert_eq!(
        encode_action(&mc),
        vec![
            EncodedWindowMessage {
                msg: WM_MBUTTONDOWN,
                wparam: MK_MBUTTON,
                lparam: mc_lp,
            },
            EncodedWindowMessage {
                msg: WM_MBUTTONUP,
                wparam: 0,
                lparam: mc_lp,
            },
        ]
    );

    // DoubleClick
    let dc = parse_action_kind("double_click:90,100").unwrap();
    assert_eq!(dc, WindowMessageAction::DoubleClick { x: 90, y: 100 });
    let dc_lp = pack_client_coords(90, 100);
    assert_eq!(
        encode_action(&dc),
        vec![
            EncodedWindowMessage {
                msg: WM_LBUTTONDOWN,
                wparam: MK_LBUTTON,
                lparam: dc_lp,
            },
            EncodedWindowMessage {
                msg: WM_LBUTTONUP,
                wparam: 0,
                lparam: dc_lp,
            },
            EncodedWindowMessage {
                msg: WM_LBUTTONDBLCLK,
                wparam: MK_LBUTTON,
                lparam: dc_lp,
            },
            EncodedWindowMessage {
                msg: WM_LBUTTONUP,
                wparam: 0,
                lparam: dc_lp,
            },
        ]
    );

    // Vertical WheelScroll (positive and negative)
    let vw = parse_action_kind(&format!("wheel:15,25,{}", -WHEEL_DELTA)).unwrap();
    assert_eq!(
        vw,
        WindowMessageAction::WheelScroll {
            x: 15,
            y: 25,
            delta: -WHEEL_DELTA,
            horizontal: false,
        }
    );
    assert_eq!(
        encode_action(&vw),
        vec![EncodedWindowMessage {
            msg: WM_MOUSEWHEEL,
            wparam: ((-WHEEL_DELTA as u16) as usize) << 16,
            lparam: pack_client_coords(15, 25),
        }]
    );

    // Horizontal WheelScroll
    let hw = parse_action_kind(&format!("hwheel:30,40,{WHEEL_DELTA}")).unwrap();
    assert_eq!(
        hw,
        WindowMessageAction::WheelScroll {
            x: 30,
            y: 40,
            delta: WHEEL_DELTA,
            horizontal: true,
        }
    );
    assert_eq!(
        encode_action(&hw),
        vec![EncodedWindowMessage {
            msg: WM_MOUSEHWHEEL,
            wparam: ((WHEEL_DELTA as u16) as usize) << 16,
            lparam: pack_client_coords(30, 40),
        }]
    );

    // TextBurst preserving leading/trailing spaces, punctuation, colons, commas, emoji
    let payload = "  hi: a,b! (ok) 🚀🦀  ";
    let tb = parse_action_kind(&format!("text:{payload}")).unwrap();
    assert_eq!(
        tb,
        WindowMessageAction::TextBurst {
            text: payload.to_string(),
        }
    );
    let expected_chars: Vec<EncodedWindowMessage> = payload
        .encode_utf16()
        .map(|u| EncodedWindowMessage {
            msg: WM_CHAR,
            wparam: u as usize,
            lparam: pack_key_lparam(1, 0, false, false, false),
        })
        .collect();
    assert_eq!(encode_action(&tb), expected_chars);

    // Malformed inputs rejected
    for bad in [
        "right_click:10",
        "right_click:abc,20",
        "middle_click:10,xyz",
        "double_click:",
        "wheel:10,20",
        "wheel:10,20,99999",
        "hwheel:10,20,bad",
        "hwheel:10",
        "unknown:1,2",
        "wheel:1,2,3,4",
        "key_down:abc",
        "key_up:65:1:extra",
    ] {
        assert!(
            parse_action_kind(bad).is_err(),
            "expected parse error for {bad:?}"
        );
    }
}

#[test]
fn offline_window_message_key_chord_encode_and_parse() {
    let ctrl_c = parse_action_kind("key_chord:ctrl+c").unwrap();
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
    assert_eq!(enc_ctrl_c[1].msg, WM_KEYDOWN);
    assert_eq!(enc_ctrl_c[1].wparam, 0x43);
    assert_ne!((enc_ctrl_c[1].lparam >> 16) & 0xFF, 0);
    assert_eq!(enc_ctrl_c[2].msg, WM_KEYUP);
    assert_eq!(enc_ctrl_c[2].wparam, 0x43);
    assert_eq!(enc_ctrl_c[3].msg, WM_KEYUP);
    assert_eq!(enc_ctrl_c[3].wparam, 0x11);

    let alt_f4 = parse_action_kind("key_chord:alt+f4").unwrap();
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
    ] {
        assert!(parse_action_kind(bad).is_err(), "expected error for {bad:?}");
    }
}

#[test]
fn offline_window_message_adapter_fail_closed_new_actions() {
    let allowed_id = SurfaceId(0x1234);
    let denied_id = SurfaceId(0x9999);
    let mut allowlist = StaticAllowlist::new();
    allowlist.allow(allowed_id);
    let allowlist = Arc::new(allowlist);

    let actions = vec![
        WindowMessageAction::RightClick { x: 10, y: 20 },
        WindowMessageAction::MiddleClick { x: 10, y: 20 },
        WindowMessageAction::DoubleClick { x: 10, y: 20 },
        WindowMessageAction::WheelScroll {
            x: 10,
            y: 20,
            delta: WHEEL_DELTA,
            horizontal: false,
        },
        WindowMessageAction::WheelScroll {
            x: 10,
            y: 20,
            delta: -WHEEL_DELTA,
            horizontal: true,
        },
        WindowMessageAction::TextBurst {
            text: "hello 🚀".to_string(),
        },
    ];

    // 1. Kill-switch engaged before dispatch.
    let engaged = Arc::new(ToggleKillSwitch::new(true));
    let adapter = WindowMessageAdapter::new_dry_run(engaged, Arc::clone(&allowlist) as _);
    for action in &actions {
        assert_eq!(
            adapter.dispatch_raw(allowed_id, action),
            Err(DispatchError::KillSwitchEngaged)
        );
    }
    assert!(adapter.recorded_messages().is_empty());

    // 2. Kill-switch toggled mid-TextBurst stops immediately.
    let burst = WindowMessageAction::TextBurst {
        text: "0123456789abcdefghij".to_string(), // 20 UTF-16 units
    };
    let countdown = Arc::new(CountdownKillSwitch::new(3));
    let mid_adapter = WindowMessageAdapter::new_dry_run(
        Arc::clone(&countdown) as _,
        Arc::clone(&allowlist) as _,
    );
    assert_eq!(
        mid_adapter.dispatch_raw(allowed_id, &burst),
        Err(DispatchError::KillSwitchEngaged)
    );
    assert!(
        countdown.calls() < 10,
        "expected mid-TextBurst kill-switch to abort early, got {} polls",
        countdown.calls()
    );
    assert!(mid_adapter.recorded_messages().is_empty());

    // 3. Allowlist rejection.
    let disarmed = Arc::new(ToggleKillSwitch::new(false));
    let allow_adapter = WindowMessageAdapter::new_dry_run(
        Arc::clone(&disarmed) as _,
        Arc::clone(&allowlist) as _,
    );
    for action in &actions {
        assert_eq!(
            allow_adapter.dispatch_raw(denied_id, action),
            Err(DispatchError::SurfaceNotAllowed(denied_id))
        );
    }
    assert!(allow_adapter.recorded_messages().is_empty());

    // 4. Stale revision rejection.
    let world = WorldState::new(64);
    for kind in [
        "right_click:10,20",
        "middle_click:10,20",
        "double_click:10,20",
        "wheel:10,20,120",
        "hwheel:10,20,-120",
        "text:hello",
    ] {
        let req = ActionRequest {
            surface_id: allowed_id,
            element_id: None,
            expected_revision: 42,
            channel: ActionChannelKind::WindowMessage,
            kind: kind.to_string(),
        };
        assert_eq!(
            allow_adapter.execute(&req, &world),
            Err(DispatchError::StaleRevision {
                expected: 42,
                actual: 0,
            })
        );
    }
    assert!(allow_adapter.recorded_messages().is_empty());
}

// ============================================================================
// 2. Live Win32 tests (#[cfg(all(windows, feature = "windows_live"))])
// ============================================================================

#[cfg(all(windows, feature = "windows_live"))]
mod windows_live_tests {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::ptr;
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::sync::{Arc, Mutex, OnceLock};
    use std::time::{Duration, Instant};

    use fractalpus_ghost_hands::platform::input_boundary::{MouseButton, UniversalInputAction};
    use fractalpus_ghost_hands::platform::input_win::{WinInputAction, WinInputLease, WinSendInputAdapter};
    use fractalpus_ghost_hands::platform::window_message::{
        pack_key_lparam, parse_action_kind, WindowMessageAction, WindowMessageAdapter,
        WHEEL_DELTA, WM_CHAR, WM_KEYDOWN, WM_KEYUP, WM_LBUTTONDBLCLK, WM_LBUTTONDOWN,
        WM_LBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP, WM_MOUSEHWHEEL, WM_MOUSEWHEEL, WM_RBUTTONDOWN,
        WM_RBUTTONUP,
    };
    use fractalpus_ghost_hands::platform::{PlatformError, WinHumanInterruptSource, WinInterruptConfig};
    use fractalpus_ghost_hands::world_state::{StaticAllowlist, SurfaceId};

    use super::ToggleKillSwitch;

    type Hwnd = isize;
    type Hinstance = isize;
    type Hbrush = isize;
    type Hcursor = isize;
    type Hicon = isize;
    type Hmenu = isize;
    type Wparam = usize;
    type Lparam = isize;
    type Lresult = isize;

    const WS_OVERLAPPEDWINDOW: u32 = 0x00CF_0000;
    const WS_VISIBLE: u32 = 0x1000_0000;
    const WS_EX_TOPMOST: u32 = 0x0000_0008;
    const SW_SHOW: i32 = 5;
    const SW_SHOWNORMAL: i32 = 1;
    const PM_REMOVE: u32 = 0x0001;
    const CS_HREDRAW: u32 = 0x0002;
    const CS_VREDRAW: u32 = 0x0001;
    const CS_DBLCLKS: u32 = 0x0008;

    const WM_DESTROY: u32 = 0x0002;
    const WM_MOUSEMOVE: u32 = 0x0200;
    const GWLP_USERDATA: i32 = -21;

    const VK_LBUTTON: i32 = 0x01;
    const VK_RBUTTON: i32 = 0x02;
    const VK_MBUTTON: i32 = 0x04;
    const VK_SHIFT: u16 = 0x10;
    const VK_CONTROL: u16 = 0x11;
    const VK_MENU: u16 = 0x12;

    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    struct Point {
        x: i32,
        y: i32,
    }

    #[repr(C)]
    struct Msg {
        hwnd: Hwnd,
        message: u32,
        wparam: Wparam,
        lparam: Lparam,
        time: u32,
        pt: Point,
    }

    type WndProcFn = unsafe extern "system" fn(Hwnd, u32, Wparam, Lparam) -> Lresult;

    #[repr(C)]
    struct WndClassW {
        style: u32,
        lpfn_wnd_proc: WndProcFn,
        cb_cls_extra: i32,
        cb_wnd_extra: i32,
        h_instance: Hinstance,
        h_icon: Hicon,
        h_cursor: Hcursor,
        hbr_background: Hbrush,
        lpsz_menu_name: *const u16,
        lpsz_class_name: *const u16,
    }

    #[link(name = "user32")]
    extern "system" {
        fn RegisterClassW(lp_wnd_class: *const WndClassW) -> u16;
        fn UnregisterClassW(lp_class_name: *const u16, h_instance: Hinstance) -> i32;
        fn CreateWindowExW(
            dw_ex_style: u32,
            lp_class_name: *const u16,
            lp_window_name: *const u16,
            dw_style: u32,
            x: i32,
            y: i32,
            n_width: i32,
            n_height: i32,
            hwnd_parent: Hwnd,
            h_menu: Hmenu,
            h_instance: Hinstance,
            lp_param: *mut std::ffi::c_void,
        ) -> Hwnd;
        fn DestroyWindow(hwnd: Hwnd) -> i32;
        fn DefWindowProcW(hwnd: Hwnd, msg: u32, wparam: Wparam, lparam: Lparam) -> Lresult;
        fn ShowWindow(hwnd: Hwnd, n_cmd_show: i32) -> i32;
        fn UpdateWindow(hwnd: Hwnd) -> i32;
        fn BringWindowToTop(hwnd: Hwnd) -> i32;
        fn GetForegroundWindow() -> Hwnd;
        fn GetWindowThreadProcessId(hwnd: Hwnd, lpdw_process_id: *mut u32) -> u32;
        fn AttachThreadInput(id_attach: u32, id_attach_to: u32, f_attach: i32) -> i32;
        fn SetForegroundWindow(hwnd: Hwnd) -> i32;
        fn SetFocus(hwnd: Hwnd) -> Hwnd;
        fn PeekMessageW(
            lp_msg: *mut Msg,
            hwnd: Hwnd,
            w_msg_filter_min: u32,
            w_msg_filter_max: u32,
            w_remove_msg: u32,
        ) -> i32;
        fn TranslateMessage(lp_msg: *const Msg) -> i32;
        fn DispatchMessageW(lp_msg: *const Msg) -> Lresult;
        fn SetWindowLongPtrW(hwnd: Hwnd, n_index: i32, dw_new_long: isize) -> isize;
        fn GetWindowLongPtrW(hwnd: Hwnd, n_index: i32) -> isize;
        fn PostQuitMessage(n_exit_code: i32);
        fn GetAsyncKeyState(vkey: i32) -> i16;
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn GetModuleHandleW(lp_module_name: *const u16) -> Hinstance;
    }

    fn wide(s: &str) -> Vec<u16> {
        OsStr::new(s)
            .encode_wide()
            .chain(std::iter::once(0))
            .collect()
    }

    fn live_window_lock() -> &'static Mutex<()> {
        static LOCK: OnceLock<Mutex<()>> = OnceLock::new();
        LOCK.get_or_init(|| Mutex::new(()))
    }

    static CLASS_COUNTER: AtomicU64 = AtomicU64::new(1);

    #[derive(Clone, Debug, PartialEq, Eq)]
    struct RecordedMsg {
        msg: u32,
        wparam: Wparam,
        lparam: Lparam,
    }

    impl RecordedMsg {
        fn xy(&self) -> (i32, i32) {
            let x = (self.lparam as u32 & 0xFFFF) as i16 as i32;
            let y = ((self.lparam as u32 >> 16) & 0xFFFF) as i16 as i32;
            (x, y)
        }

        fn wheel_delta(&self) -> i16 {
            ((self.wparam >> 16) as u16) as i16
        }

        fn char_unit(&self) -> u16 {
            (self.wparam & 0xFFFF) as u16
        }

        fn vk(&self) -> u16 {
            (self.wparam & 0xFFFF) as u16
        }
    }

    struct WindowState {
        events: Mutex<Vec<RecordedMsg>>,
    }

    unsafe extern "system" fn wnd_proc(
        hwnd: Hwnd,
        msg: u32,
        wparam: Wparam,
        lparam: Lparam,
    ) -> Lresult {
        let state_ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *const WindowState;
        if !state_ptr.is_null() {
            match msg {
                WM_MOUSEMOVE | WM_LBUTTONDOWN | WM_LBUTTONUP | WM_LBUTTONDBLCLK
                | WM_RBUTTONDOWN | WM_RBUTTONUP | WM_MBUTTONDOWN | WM_MBUTTONUP
                | WM_MOUSEWHEEL | WM_MOUSEHWHEEL | WM_KEYDOWN | WM_KEYUP | WM_CHAR => {
                    if let Ok(mut guard) = (*state_ptr).events.lock() {
                        guard.push(RecordedMsg {
                            msg,
                            wparam,
                            lparam,
                        });
                    }
                    return 0;
                }
                _ => {}
            }
        }
        if msg == WM_DESTROY {
            PostQuitMessage(0);
            return 0;
        }
        DefWindowProcW(hwnd, msg, wparam, lparam)
    }

    struct OwnedTestWindow {
        hwnd: Hwnd,
        hinstance: Hinstance,
        class_name_w: Vec<u16>,
        state: Arc<WindowState>,
    }

    impl OwnedTestWindow {
        fn new(title: &str, x: i32, y: i32, width: i32, height: i32) -> Self {
            let id = CLASS_COUNTER.fetch_add(1, Ordering::SeqCst);
            let class_name = format!("FractalpusGhostHandsFidelity_{id}");
            let class_name_w = wide(&class_name);
            let title_w = wide(title);
            let state = Arc::new(WindowState {
                events: Mutex::new(Vec::new()),
            });

            unsafe {
                let hinstance = GetModuleHandleW(ptr::null());
                let wc = WndClassW {
                    style: CS_HREDRAW | CS_VREDRAW | CS_DBLCLKS,
                    lpfn_wnd_proc: wnd_proc,
                    cb_cls_extra: 0,
                    cb_wnd_extra: 0,
                    h_instance: hinstance,
                    h_icon: 0,
                    h_cursor: 0,
                    hbr_background: 0,
                    lpsz_menu_name: ptr::null(),
                    lpsz_class_name: class_name_w.as_ptr(),
                };
                let atom = RegisterClassW(&wc);
                assert_ne!(atom, 0, "RegisterClassW failed for {class_name}");

                let hwnd = CreateWindowExW(
                    WS_EX_TOPMOST,
                    class_name_w.as_ptr(),
                    title_w.as_ptr(),
                    WS_OVERLAPPEDWINDOW | WS_VISIBLE,
                    x,
                    y,
                    width,
                    height,
                    0,
                    0,
                    hinstance,
                    ptr::null_mut(),
                );
                assert_ne!(hwnd, 0, "CreateWindowExW failed");

                let raw_state = Arc::into_raw(Arc::clone(&state));
                SetWindowLongPtrW(hwnd, GWLP_USERDATA, raw_state as isize);

                ShowWindow(hwnd, SW_SHOW);
                UpdateWindow(hwnd);

                Self {
                    hwnd,
                    hinstance,
                    class_name_w,
                    state,
                }
            }
        }

        fn hwnd(&self) -> Hwnd {
            self.hwnd
        }

        fn focus(&self) {
            unsafe {
                let own_tid = GetWindowThreadProcessId(self.hwnd, ptr::null_mut());
                let fg_hwnd = GetForegroundWindow();
                let fg_tid = if fg_hwnd != 0 {
                    GetWindowThreadProcessId(fg_hwnd, ptr::null_mut())
                } else {
                    0
                };
                let attached = fg_tid != 0
                    && fg_tid != own_tid
                    && AttachThreadInput(own_tid, fg_tid, 1) != 0;
                let _ = ShowWindow(self.hwnd, SW_SHOWNORMAL);
                let _ = BringWindowToTop(self.hwnd);
                let _ = SetForegroundWindow(self.hwnd);
                let _ = SetFocus(self.hwnd);
                if attached {
                    let _ = AttachThreadInput(own_tid, fg_tid, 0);
                }
            }
            self.pump_messages(60);
        }

        fn pump_messages(&self, duration_ms: u64) {
            let deadline = Instant::now() + Duration::from_millis(duration_ms);
            unsafe {
                let mut msg = std::mem::zeroed::<Msg>();
                loop {
                    while PeekMessageW(&mut msg, 0, 0, 0, PM_REMOVE) != 0 {
                        TranslateMessage(&msg);
                        DispatchMessageW(&msg);
                    }
                    UpdateWindow(self.hwnd);
                    if Instant::now() >= deadline {
                        break;
                    }
                    std::thread::sleep(Duration::from_millis(5));
                }
            }
        }

        fn clear_events(&self) {
            if let Ok(mut guard) = self.state.events.lock() {
                guard.clear();
            }
        }

        fn events(&self) -> Vec<RecordedMsg> {
            self.state
                .events
                .lock()
                .map(|g| g.clone())
                .unwrap_or_default()
        }
    }

    impl Drop for OwnedTestWindow {
        fn drop(&mut self) {
            unsafe {
                let raw_state = GetWindowLongPtrW(self.hwnd, GWLP_USERDATA) as *const WindowState;
                if !raw_state.is_null() {
                    SetWindowLongPtrW(self.hwnd, GWLP_USERDATA, 0);
                    drop(Arc::from_raw(raw_state));
                }
                if self.hwnd != 0 {
                    DestroyWindow(self.hwnd);
                }
                if self.hinstance != 0 && !self.class_name_w.is_empty() {
                    UnregisterClassW(self.class_name_w.as_ptr(), self.hinstance);
                }
            }
        }
    }

    fn make_adapter(hwnd: Hwnd) -> WinSendInputAdapter {
        WinSendInputAdapter::new(
            WinInputLease {
                surface_id: "fidelity_e2e".to_string(),
                hwnd,
                expected_incarnation: 1,
                armed: true,
            },
            WinHumanInterruptSource::new(WinInterruptConfig {
                kill_switch_path: None,
                env_kill_var: None,
                monitor_last_input: true,
            }),
        )
    }

    fn key_is_down(vk: i32) -> bool {
        unsafe { (GetAsyncKeyState(vk) as u16 & 0x8000) != 0 }
    }

    #[test]
    fn live_win_input_action_from_universal_all_variants() {
        let cases = vec![
            (
                UniversalInputAction::Move {
                    client_x: 1,
                    client_y: 2,
                },
                WinInputAction::Move {
                    client_x: 1,
                    client_y: 2,
                },
            ),
            (
                UniversalInputAction::LeftClick {
                    client_x: 3,
                    client_y: 4,
                },
                WinInputAction::LeftClick {
                    client_x: 3,
                    client_y: 4,
                },
            ),
            (
                UniversalInputAction::RightClick {
                    client_x: 5,
                    client_y: 6,
                },
                WinInputAction::RightClick {
                    client_x: 5,
                    client_y: 6,
                },
            ),
            (
                UniversalInputAction::MiddleClick {
                    client_x: 7,
                    client_y: 8,
                },
                WinInputAction::MiddleClick {
                    client_x: 7,
                    client_y: 8,
                },
            ),
            (
                UniversalInputAction::DoubleClick {
                    client_x: 9,
                    client_y: 10,
                },
                WinInputAction::DoubleClick {
                    client_x: 9,
                    client_y: 10,
                },
            ),
            (
                UniversalInputAction::Drag {
                    from_x: 1,
                    from_y: 2,
                    to_x: 30,
                    to_y: 40,
                    steps: 5,
                },
                WinInputAction::Drag {
                    from_x: 1,
                    from_y: 2,
                    to_x: 30,
                    to_y: 40,
                    steps: 5,
                },
            ),
            (
                UniversalInputAction::WheelScroll {
                    client_x: 11,
                    client_y: 12,
                    delta_x: 120,
                    delta_y: -120,
                },
                WinInputAction::WheelScroll {
                    client_x: 11,
                    client_y: 12,
                    delta_x: 120,
                    delta_y: -120,
                },
            ),
            (
                UniversalInputAction::KeyPress { vk: 0x41 },
                WinInputAction::KeyPress { vk: 0x41 },
            ),
            (
                UniversalInputAction::KeyDown { vk: 0x41 },
                WinInputAction::KeyDown { vk: 0x41 },
            ),
            (
                UniversalInputAction::KeyUp { vk: 0x41 },
                WinInputAction::KeyUp { vk: 0x41 },
            ),
            (
                UniversalInputAction::MouseDown {
                    button: MouseButton::Left,
                    client_x: 13,
                    client_y: 14,
                },
                WinInputAction::MouseDown {
                    button: MouseButton::Left,
                    client_x: 13,
                    client_y: 14,
                },
            ),
            (
                UniversalInputAction::MouseUp {
                    button: MouseButton::Right,
                    client_x: 15,
                    client_y: 16,
                },
                WinInputAction::MouseUp {
                    button: MouseButton::Right,
                    client_x: 15,
                    client_y: 16,
                },
            ),
            (
                UniversalInputAction::KeyChord {
                    modifiers: vec![VK_CONTROL],
                    vk: 0x41,
                },
                WinInputAction::KeyChord {
                    modifiers: vec![VK_CONTROL],
                    vk: 0x41,
                },
            ),
            (
                UniversalInputAction::TypeUnicode {
                    text: "ok 🚀".to_string(),
                },
                WinInputAction::TypeUnicode {
                    text: "ok 🚀".to_string(),
                },
            ),
        ];

        for (universal, expected) in cases {
            assert_eq!(WinInputAction::from_universal(universal.clone()), expected);
            assert_eq!(WinInputAction::from(universal), expected);
        }
    }

    #[test]
    fn live_sendinput_mouse_variants_and_drag() {
        let _guard = live_window_lock().lock().unwrap_or_else(|e| e.into_inner());
        let win = OwnedTestWindow::new("Fractalpus Ghost Hands Fidelity Mouse", 120, 120, 360, 280);
        win.focus();

        let mut adapter = make_adapter(win.hwnd());
        let live_mods = WinSendInputAdapter::current_modifier_state();

        // Move
        win.clear_events();
        adapter
            .dispatch_action(
                WinInputAction::Move {
                    client_x: 90,
                    client_y: 70,
                },
                1,
                live_mods,
            )
            .expect("Move should succeed");
        win.pump_messages(60);
        assert!(
            win.events().iter().any(|e| e.msg == WM_MOUSEMOVE),
            "expected WM_MOUSEMOVE"
        );

        // RightClick
        win.clear_events();
        adapter
            .dispatch_action(
                WinInputAction::RightClick {
                    client_x: 100,
                    client_y: 80,
                },
                1,
                live_mods,
            )
            .expect("RightClick should succeed");
        win.pump_messages(60);
        let evs = win.events();
        assert!(
            evs.iter().any(|e| e.msg == WM_RBUTTONDOWN),
            "expected WM_RBUTTONDOWN"
        );
        assert!(
            evs.iter().any(|e| e.msg == WM_RBUTTONUP),
            "expected WM_RBUTTONUP"
        );

        // MiddleClick
        win.clear_events();
        adapter
            .dispatch_action(
                WinInputAction::MiddleClick {
                    client_x: 110,
                    client_y: 90,
                },
                1,
                live_mods,
            )
            .expect("MiddleClick should succeed");
        win.pump_messages(60);
        let evs = win.events();
        assert!(
            evs.iter().any(|e| e.msg == WM_MBUTTONDOWN),
            "expected WM_MBUTTONDOWN"
        );
        assert!(
            evs.iter().any(|e| e.msg == WM_MBUTTONUP),
            "expected WM_MBUTTONUP"
        );

        // DoubleClick
        win.clear_events();
        adapter
            .dispatch_action(
                WinInputAction::DoubleClick {
                    client_x: 120,
                    client_y: 100,
                },
                1,
                live_mods,
            )
            .expect("DoubleClick should succeed");
        win.pump_messages(80);
        assert!(
            win.events().iter().any(|e| e.msg == WM_LBUTTONDBLCLK),
            "expected WM_LBUTTONDBLCLK, got {:?}",
            win.events()
        );

        // Drag with steps > 1
        win.clear_events();
        adapter
            .dispatch_action(
                WinInputAction::Drag {
                    from_x: 60,
                    from_y: 80,
                    to_x: 180,
                    to_y: 120,
                    steps: 6,
                },
                1,
                live_mods,
            )
            .expect("Drag should succeed");
        win.pump_messages(80);
        let evs = win.events();
        let down_idx = evs
            .iter()
            .position(|e| e.msg == WM_LBUTTONDOWN)
            .expect("expected WM_LBUTTONDOWN during Drag");
        let up_idx = evs
            .iter()
            .rposition(|e| e.msg == WM_LBUTTONUP)
            .expect("expected WM_LBUTTONUP during Drag");
        assert!(up_idx > down_idx, "WM_LBUTTONUP must follow WM_LBUTTONDOWN");
        let mid_moves = evs[down_idx + 1..up_idx]
            .iter()
            .filter(|e| e.msg == WM_MOUSEMOVE)
            .count();
        assert!(
            mid_moves >= 1,
            "expected intermediate WM_MOUSEMOVE events during Drag"
        );
        assert!(
            !key_is_down(VK_LBUTTON),
            "left mouse button must not remain stuck after Drag"
        );

        // WheelScroll vertical + horizontal
        win.clear_events();
        adapter
            .dispatch_action(
                WinInputAction::WheelScroll {
                    client_x: 120,
                    client_y: 100,
                    delta_x: 0,
                    delta_y: WHEEL_DELTA as i32,
                },
                1,
                live_mods,
            )
            .expect("vertical WheelScroll should succeed");
        adapter
            .dispatch_action(
                WinInputAction::WheelScroll {
                    client_x: 120,
                    client_y: 100,
                    delta_x: WHEEL_DELTA as i32,
                    delta_y: 0,
                },
                1,
                live_mods,
            )
            .expect("horizontal WheelScroll should succeed");
        win.pump_messages(80);
        let evs = win.events();
        assert!(
            evs.iter()
                .any(|e| e.msg == WM_MOUSEWHEEL && e.wheel_delta() == WHEEL_DELTA),
            "expected WM_MOUSEWHEEL with delta {WHEEL_DELTA}, got {evs:?}"
        );
        assert!(
            evs.iter()
                .any(|e| e.msg == WM_MOUSEHWHEEL && e.wheel_delta() == WHEEL_DELTA),
            "expected WM_MOUSEHWHEEL with delta {WHEEL_DELTA}, got {evs:?}"
        );
    }

    #[test]
    fn live_sendinput_key_chord_and_type_unicode_throughput() {
        let _guard = live_window_lock().lock().unwrap_or_else(|e| e.into_inner());
        let win = OwnedTestWindow::new("Fractalpus Ghost Hands Fidelity Keys", 120, 120, 360, 280);
        win.focus();

        let mut adapter = make_adapter(win.hwnd());
        let live_mods = WinSendInputAdapter::current_modifier_state();

        // KeyChord (Shift + B)
        win.clear_events();
        adapter
            .dispatch_action(
                WinInputAction::KeyChord {
                    modifiers: vec![VK_SHIFT],
                    vk: 0x42,
                },
                1,
                live_mods,
            )
            .expect("KeyChord should succeed");
        win.pump_messages(80);
        let evs = win.events();
        assert!(
            evs.iter()
                .any(|e| e.msg == WM_KEYDOWN && e.vk() == VK_SHIFT),
            "expected Shift WM_KEYDOWN, got {evs:?}"
        );
        assert!(
            evs.iter().any(|e| e.msg == WM_KEYDOWN && e.vk() == 0x42),
            "expected 'B' WM_KEYDOWN, got {evs:?}"
        );
        assert!(
            evs.iter().any(|e| e.msg == WM_KEYUP && e.vk() == 0x42),
            "expected 'B' WM_KEYUP"
        );
        assert!(
            evs.iter().any(|e| e.msg == WM_KEYUP && e.vk() == VK_SHIFT),
            "expected Shift WM_KEYUP"
        );
        assert!(!key_is_down(VK_SHIFT as i32), "Shift must not be stuck");
        assert!(!key_is_down(VK_CONTROL as i32), "Ctrl must not be stuck");
        assert!(!key_is_down(VK_MENU as i32), "Alt must not be stuck");

        // TypeUnicode: multi-byte BMP + astral emoji surrogate pairs
        let sample = "héllo 世界 🚀🦀";
        let expected_units: Vec<u16> = sample.encode_utf16().collect();
        win.clear_events();
        adapter
            .dispatch_action(
                WinInputAction::TypeUnicode {
                    text: sample.to_string(),
                },
                1,
                live_mods,
            )
            .expect("TypeUnicode should succeed");
        win.pump_messages(100);
        let got_units: Vec<u16> = win
            .events()
            .into_iter()
            .filter(|e| e.msg == WM_CHAR)
            .map(|e| e.char_unit())
            .collect();
        assert_eq!(got_units, expected_units, "WM_CHAR units must match UTF-16");

        // TypeUnicode throughput benchmark (>= 1000 chars/sec)
        let bench_text = "abcdefgh".repeat(32); // 256 chars
        win.clear_events();
        let start = Instant::now();
        adapter
            .dispatch_action(
                WinInputAction::TypeUnicode {
                    text: bench_text.clone(),
                },
                1,
                live_mods,
            )
            .expect("TypeUnicode benchmark dispatch should succeed");
        let elapsed = start.elapsed();
        let chars_per_sec = bench_text.len() as f64 / elapsed.as_secs_f64().max(1e-9);
        win.pump_messages(120);
        let bench_units: Vec<u16> = win
            .events()
            .into_iter()
            .filter(|e| e.msg == WM_CHAR)
            .map(|e| e.char_unit())
            .collect();
        assert_eq!(
            bench_units.len(),
            bench_text.len(),
            "expected all 256 WM_CHAR events"
        );
        eprintln!(
            "TypeUnicode throughput: {} chars in {:?} ({chars_per_sec:.1} chars/sec)",
            bench_text.len(),
            elapsed
        );
        assert!(
            chars_per_sec >= 1_000.0,
            "TypeUnicode throughput too slow: {chars_per_sec:.1} chars/sec (elapsed={elapsed:?})"
        );
    }

    #[test]
    fn live_dispatch_in_isolated_desktop_skips_fg_and_preemption() {
        let _guard = live_window_lock().lock().unwrap_or_else(|e| e.into_inner());
        let target = OwnedTestWindow::new("Fractalpus Ghost Hands Isolated Target", 120, 120, 320, 240);
        let other = OwnedTestWindow::new("Fractalpus Ghost Hands Other FG", 480, 120, 240, 180);
        other.focus();

        let mut adapter = make_adapter(target.hwnd());
        // Simulate human preemption from Desktop-1 and unfocused target.
        adapter.interrupt_source().trigger_human_preemption();
        adapter
            .dispatch_action_in_isolated_desktop(
                WinInputAction::Move {
                    client_x: 50,
                    client_y: 50,
                },
                1,
            )
            .expect("isolated desktop dispatch should not require FG focus or GetLastInputInfo");
        drop(other);
    }

    #[test]
    fn live_window_message_background_delivery_zero_focus_steal() {
        let _guard = live_window_lock().lock().unwrap_or_else(|e| e.into_inner());
        let bg_win = OwnedTestWindow::new("Fractalpus Ghost Hands BG Window", 80, 80, 300, 220);
        let fg_win = OwnedTestWindow::new("Fractalpus Ghost Hands FG Window", 420, 80, 300, 220);
        fg_win.focus();

        let fg_before = unsafe { GetForegroundWindow() };
        assert_eq!(
            fg_before,
            fg_win.hwnd(),
            "fg_win must hold foreground focus before background delivery test"
        );

        let bg_id = SurfaceId(bg_win.hwnd() as u64);
        let mut allowlist = StaticAllowlist::new();
        allowlist.allow(bg_id);
        let adapter = WindowMessageAdapter::new_live(
            Arc::new(ToggleKillSwitch::new(false)),
            Arc::new(allowlist),
            true,
        );

        bg_win.clear_events();
        let text = "bg: hi 🚀";
        let actions = [
            WindowMessageAction::RightClick { x: 40, y: 50 },
            WindowMessageAction::MiddleClick { x: 45, y: 55 },
            WindowMessageAction::DoubleClick { x: 50, y: 60 },
            WindowMessageAction::WheelScroll {
                x: 55,
                y: 65,
                delta: WHEEL_DELTA,
                horizontal: false,
            },
            WindowMessageAction::WheelScroll {
                x: 55,
                y: 65,
                delta: -WHEEL_DELTA,
                horizontal: true,
            },
            WindowMessageAction::TextBurst {
                text: text.to_string(),
            },
        ];

        for action in &actions {
            adapter
                .dispatch_raw(bg_id, action)
                .expect("background WindowMessage dispatch should succeed");
        }
        bg_win.pump_messages(60);
        fg_win.pump_messages(40);

        let evs = bg_win.events();
        assert!(
            evs.iter()
                .any(|e| e.msg == WM_RBUTTONDOWN && e.xy() == (40, 50)),
            "bg_win missing WM_RBUTTONDOWN"
        );
        assert!(
            evs.iter()
                .any(|e| e.msg == WM_RBUTTONUP && e.xy() == (40, 50)),
            "bg_win missing WM_RBUTTONUP"
        );
        assert!(
            evs.iter()
                .any(|e| e.msg == WM_MBUTTONDOWN && e.xy() == (45, 55)),
            "bg_win missing WM_MBUTTONDOWN"
        );
        assert!(
            evs.iter()
                .any(|e| e.msg == WM_MBUTTONUP && e.xy() == (45, 55)),
            "bg_win missing WM_MBUTTONUP"
        );
        assert!(
            evs.iter()
                .any(|e| e.msg == WM_LBUTTONDBLCLK && e.xy() == (50, 60)),
            "bg_win missing WM_LBUTTONDBLCLK"
        );
        assert!(
            evs.iter()
                .any(|e| e.msg == WM_MOUSEWHEEL && e.wheel_delta() == WHEEL_DELTA),
            "bg_win missing WM_MOUSEWHEEL"
        );
        assert!(
            evs.iter()
                .any(|e| e.msg == WM_MOUSEHWHEEL && e.wheel_delta() == -WHEEL_DELTA),
            "bg_win missing WM_MOUSEHWHEEL"
        );
        let got_units: Vec<u16> = evs
            .iter()
            .filter(|e| e.msg == WM_CHAR)
            .map(|e| e.char_unit())
            .collect();
        let expected_units: Vec<u16> = text.encode_utf16().collect();
        assert_eq!(got_units, expected_units, "bg_win TextBurst mismatch");

        let fg_after = unsafe { GetForegroundWindow() };
        assert_eq!(
            fg_after,
            fg_win.hwnd(),
            "background WindowMessage delivery must NEVER steal foreground focus"
        );
    }

    #[test]
    fn live_sendinput_fail_closed_safety_gates() {
        let _guard = live_window_lock().lock().unwrap_or_else(|e| e.into_inner());
        let win = OwnedTestWindow::new("Fractalpus Ghost Hands Fidelity Safety", 120, 120, 320, 240);
        win.focus();

        let live_mods = WinSendInputAdapter::current_modifier_state();

        // Out-of-bounds drag end must fail BEFORE emitting WM_LBUTTONDOWN.
        win.clear_events();
        let mut adapter = make_adapter(win.hwnd());
        assert_eq!(
            adapter.dispatch_action(
                WinInputAction::Drag {
                    from_x: 60,
                    from_y: 60,
                    to_x: 9999,
                    to_y: 9999,
                    steps: 4,
                },
                1,
                live_mods,
            ),
            Err(PlatformError::OutOfBounds)
        );
        win.pump_messages(40);
        assert!(
            !win.events().iter().any(|e| e.msg == WM_LBUTTONDOWN),
            "out-of-bounds drag must emit ZERO WM_LBUTTONDOWN"
        );

        // Kill-switch active returns Err(KillSwitchActive) and disarms adapter.
        win.clear_events();
        let mut ks_adapter = make_adapter(win.hwnd());
        ks_adapter.interrupt_source().trigger_kill_switch();
        assert_eq!(
            ks_adapter.dispatch_action(
                WinInputAction::RightClick {
                    client_x: 60,
                    client_y: 60,
                },
                1,
                live_mods,
            ),
            Err(PlatformError::KillSwitchActive)
        );
        assert!(!ks_adapter.is_armed());
        win.pump_messages(30);
        assert!(
            !win.events().iter().any(|e| e.msg == WM_RBUTTONDOWN),
            "kill-switch abort must emit ZERO WM_RBUTTONDOWN"
        );

        // Human preemption returns Err(HumanPreempted) and disarms adapter.
        win.clear_events();
        let mut hp_adapter = make_adapter(win.hwnd());
        hp_adapter.interrupt_source().trigger_human_preemption();
        assert_eq!(
            hp_adapter.dispatch_action(
                WinInputAction::MiddleClick {
                    client_x: 60,
                    client_y: 60,
                },
                1,
                live_mods,
            ),
            Err(PlatformError::HumanPreempted)
        );
        assert!(!hp_adapter.is_armed());
        win.pump_messages(30);
        assert!(
            !win.events().iter().any(|e| e.msg == WM_MBUTTONDOWN),
            "human preemption abort must emit ZERO WM_MBUTTONDOWN"
        );
    }

    #[test]
    fn live_sendinput_sustained_hold_and_bg_key_edges() {
        let _guard = live_window_lock().lock().unwrap_or_else(|e| e.into_inner());
        let win = OwnedTestWindow::new("Fractalpus Ghost Hands Fidelity Hold", 120, 120, 360, 280);
        win.focus();

        let mut adapter = make_adapter(win.hwnd());
        let live_mods = WinSendInputAdapter::current_modifier_state();

        // 1. KeyDown / KeyUp validation: vk == 0 rejected with PermissionDenied("invalid_virtual_key").
        assert_eq!(
            adapter.dispatch_action(WinInputAction::KeyDown { vk: 0 }, 1, live_mods),
            Err(PlatformError::PermissionDenied("invalid_virtual_key"))
        );
        assert_eq!(
            adapter.dispatch_action(WinInputAction::KeyUp { vk: 0 }, 1, live_mods),
            Err(PlatformError::PermissionDenied("invalid_virtual_key"))
        );

        // 2. KeyDown + KeyUp (always release KeyUp BEFORE asserting).
        win.clear_events();
        let kd_res = adapter.dispatch_action(WinInputAction::KeyDown { vk: 0x41 }, 1, live_mods);
        let ku_res = adapter.dispatch_action(WinInputAction::KeyUp { vk: 0x41 }, 1, live_mods);
        win.pump_messages(80);
        kd_res.expect("KeyDown should succeed");
        ku_res.expect("KeyUp should succeed");
        let evs = win.events();
        assert!(
            evs.iter().any(|e| e.msg == WM_KEYDOWN && e.vk() == 0x41),
            "expected WM_KEYDOWN for 0x41, got {evs:?}"
        );
        assert!(
            evs.iter().any(|e| e.msg == WM_KEYUP && e.vk() == 0x41),
            "expected WM_KEYUP for 0x41, got {evs:?}"
        );
        assert!(!key_is_down(0x41), "key 0x41 must not remain stuck");

        // 3. MouseDown out-of-bounds rejected with OutOfBounds.
        assert_eq!(
            adapter.dispatch_action(
                WinInputAction::MouseDown {
                    button: MouseButton::Left,
                    client_x: 9999,
                    client_y: 9999,
                },
                1,
                live_mods,
            ),
            Err(PlatformError::OutOfBounds)
        );

        // 4. MouseDown + MouseUp for all three buttons (always send MouseUp BEFORE asserting).
        let mouse_cases = [
            (
                MouseButton::Left,
                WM_LBUTTONDOWN,
                WM_LBUTTONUP,
                VK_LBUTTON,
                90,
                70,
            ),
            (
                MouseButton::Right,
                WM_RBUTTONDOWN,
                WM_RBUTTONUP,
                VK_RBUTTON,
                110,
                80,
            ),
            (
                MouseButton::Middle,
                WM_MBUTTONDOWN,
                WM_MBUTTONUP,
                VK_MBUTTON,
                130,
                90,
            ),
        ];
        for (button, down_msg, up_msg, vk_btn, x, y) in mouse_cases {
            win.clear_events();
            let md_res = adapter.dispatch_action(
                WinInputAction::MouseDown {
                    button,
                    client_x: x,
                    client_y: y,
                },
                1,
                live_mods,
            );
            let mu_res = adapter.dispatch_action(
                WinInputAction::MouseUp {
                    button,
                    client_x: x,
                    client_y: y,
                },
                1,
                live_mods,
            );
            win.pump_messages(80);
            md_res.unwrap_or_else(|e| panic!("MouseDown({button:?}) failed: {e:?}"));
            mu_res.unwrap_or_else(|e| panic!("MouseUp({button:?}) failed: {e:?}"));
            let evs = win.events();
            assert!(
                evs.iter().any(|e| e.msg == down_msg),
                "expected down msg {down_msg:#x} for {button:?}, got {evs:?}"
            );
            assert!(
                evs.iter().any(|e| e.msg == up_msg),
                "expected up msg {up_msg:#x} for {button:?}, got {evs:?}"
            );
            assert!(
                !key_is_down(vk_btn),
                "mouse button {button:?} (vk={vk_btn:#x}) must not remain stuck"
            );
        }

        // 5. dispatch_action_in_isolated_desktop with KeyDown + KeyUp (always paired).
        let iso_down = adapter.dispatch_action_in_isolated_desktop(
            WinInputAction::KeyDown { vk: 0x43 },
            1,
        );
        let iso_up = adapter.dispatch_action_in_isolated_desktop(
            WinInputAction::KeyUp { vk: 0x43 },
            1,
        );
        win.pump_messages(60);
        iso_down.expect("isolated desktop KeyDown should succeed");
        iso_up.expect("isolated desktop KeyUp should succeed");
        assert!(!key_is_down(0x43), "key 0x43 must not remain stuck");

        // 6. WindowMessageAdapter::new_live background KeyDown + KeyUp with zero focus steal.
        let bg_win = OwnedTestWindow::new("Fractalpus Ghost Hands BG Key Edges", 480, 120, 300, 220);
        win.focus();
        let fg_before = unsafe { GetForegroundWindow() };
        assert_eq!(fg_before, win.hwnd(), "fg window must hold focus");

        let bg_id = SurfaceId(bg_win.hwnd() as u64);
        let mut allowlist = StaticAllowlist::new();
        allowlist.allow(bg_id);
        let bg_adapter = WindowMessageAdapter::new_live(
            Arc::new(ToggleKillSwitch::new(false)),
            Arc::new(allowlist),
            true,
        );

        let kd_action = parse_action_kind("key_down:66:30").expect("parse key_down:66:30");
        let ku_action = parse_action_kind("key_up:66:30").expect("parse key_up:66:30");

        bg_win.clear_events();
        bg_adapter
            .dispatch_raw(bg_id, &kd_action)
            .expect("background key_down should succeed");
        bg_adapter
            .dispatch_raw(bg_id, &ku_action)
            .expect("background key_up should succeed");
        bg_win.pump_messages(60);
        win.pump_messages(40);

        let bg_evs = bg_win.events();
        assert!(
            bg_evs.iter().any(|e| {
                e.msg == WM_KEYDOWN
                    && e.vk() == 66
                    && e.lparam == pack_key_lparam(1, 30, false, false, false)
            }),
            "bg_win missing WM_KEYDOWN with expected lparam, got {bg_evs:?}"
        );
        assert!(
            bg_evs.iter().any(|e| {
                e.msg == WM_KEYUP
                    && e.vk() == 66
                    && e.lparam == pack_key_lparam(1, 30, false, true, true)
            }),
            "bg_win missing WM_KEYUP with expected lparam, got {bg_evs:?}"
        );

        let fg_after = unsafe { GetForegroundWindow() };
        assert_eq!(
            fg_after,
            win.hwnd(),
            "background key_down/key_up delivery must NEVER steal foreground focus"
        );
    }
}
