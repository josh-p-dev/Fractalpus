use std::{env, fs, path::PathBuf, process::ExitCode};
use fractalpus_ghost_hands::platform::{
    EncodedWindowMessage, MouseButton, UniversalInputAction, WM_CHAR, WM_KEYDOWN, WM_KEYUP,
};
use fractalpus_ghost_hands::platform::window_message::{
    ModifierReleaseGuard, WM_SYSKEYDOWN, WM_SYSKEYUP,
};
use super::args_core::parse_args;
use super::cmd_input::{build_text_receipt, cmd_input};
use super::help::{help_text, input_help_text, is_help_request};
use super::input_codec::{build_universal_input_action, encode_universal_for_window_message};
use super::kill_switch::engage_kill_switch;
use super::types::{Command, DesktopMatrixAction, DEFAULT_KILL_SWITCH_PATH, now_epoch_ms};

fn s(items: &[&str]) -> Vec<String> {
    items.iter().map(|v| (*v).to_string()).collect()
}

#[test]
fn parses_desktop_matrix_subcommands_and_flags() {
    let caps = parse_args(&s(&["desktop-matrix", "capabilities", "--json", "--kill-switch", "ks.flag"])).unwrap();
    assert_eq!(
        caps,
        Command::DesktopMatrix {
            json: true,
            action: DesktopMatrixAction::Capabilities,
            kill_switch_path: PathBuf::from("ks.flag"),
        }
    );

    let proof = parse_args(&s(&[
        "desktop-matrix", "proof", "--executable", "notepad.exe", "--arg", "/a", "--arg", "b.txt",
        "--lease-id", "test-lease", "--ttl-ms", "15000", "--wait-ms", "3000", "--text", "Hello", "--json",
    ])).unwrap();
    assert_eq!(
        proof,
        Command::DesktopMatrix {
            json: true,
            action: DesktopMatrixAction::Proof {
                executable: "notepad.exe".to_string(),
                args: vec!["/a".to_string(), "b.txt".to_string()],
                lease_id: "test-lease".to_string(),
                ttl_ms: 15_000,
                wait_ms: 3_000,
                text: "Hello".to_string(),
            },
            kill_switch_path: PathBuf::from(DEFAULT_KILL_SWITCH_PATH),
        }
    );

    let wins = parse_args(&s(&[
        "desktop-matrix", "windows", "--desktop-name", "fractalpus_hd_demo",
        "--title-contains", "calc", "--pid", "1234", "--json",
    ])).unwrap();
    assert_eq!(
        wins,
        Command::DesktopMatrix {
            json: true,
            action: DesktopMatrixAction::Windows {
                desktop_name: Some("fractalpus_hd_demo".to_string()),
                title_contains: Some("calc".to_string()),
                pid: Some(1234),
            },
            kill_switch_path: PathBuf::from(DEFAULT_KILL_SWITCH_PATH),
        }
    );

    let insp = parse_args(&s(&["desktop-matrix", "watchable-inspect", "--hwnd", "0x1234", "--json"])).unwrap();
    assert_eq!(
        insp,
        Command::DesktopMatrix {
            json: true,
            action: DesktopMatrixAction::WatchableInspect { hwnd: 0x1234 },
            kill_switch_path: PathBuf::from(DEFAULT_KILL_SWITCH_PATH),
        }
    );

    let mv = parse_args(&s(&[
        "desktop-matrix", "watchable-move", "--hwnd", "5678",
        "--desktop-guid", "{00000000-0000-0000-0000-000000000001}", "--path", "custom.ks", "--json",
    ])).unwrap();
    assert_eq!(
        mv,
        Command::DesktopMatrix {
            json: true,
            action: DesktopMatrixAction::WatchableMove {
                hwnd: 5678,
                desktop_guid: "{00000000-0000-0000-0000-000000000001}".to_string(),
            },
            kill_switch_path: PathBuf::from("custom.ks"),
        }
    );

    assert!(parse_args(&s(&["desktop-matrix", "proof", "--ttl-ms", "0"])).is_err());
    assert!(parse_args(&s(&["desktop-matrix", "watchable-inspect", "--hwnd", "0"])).is_err());
}

#[test]
fn parses_input_flags_including_sustained_actions() {
    let cmd_kd = match parse_args(&s(&["input", "--hwnd", "owned-demo", "--action", "key_down", "--vk", "shift", "--json"])).unwrap() {
        Command::Input(a) => a,
        other => panic!("unexpected command: {other:?}"),
    };
    assert_eq!(build_universal_input_action(&cmd_kd).unwrap(), UniversalInputAction::KeyDown { vk: 0x10 });

    let cmd_ku = match parse_args(&s(&["input", "--hwnd", "42", "--action", "key_up", "--vk", "A"])).unwrap() {
        Command::Input(a) => a,
        other => panic!("unexpected command: {other:?}"),
    };
    assert_eq!(build_universal_input_action(&cmd_ku).unwrap(), UniversalInputAction::KeyUp { vk: 0x41 });

    let cmd_md = match parse_args(&s(&["input", "--hwnd", "42", "--action", "mouse_down", "--button", "right", "--x", "15", "--y", "25"])).unwrap() {
        Command::Input(a) => a,
        other => panic!("unexpected command: {other:?}"),
    };
    assert_eq!(
        build_universal_input_action(&cmd_md).unwrap(),
        UniversalInputAction::MouseDown { button: MouseButton::Right, client_x: 15, client_y: 25 }
    );

    let cmd_mu = match parse_args(&s(&["input", "--hwnd", "42", "--action", "mouse_up", "--button", "middle", "--x", "15", "--y", "25"])).unwrap() {
        Command::Input(a) => a,
        other => panic!("unexpected command: {other:?}"),
    };
    assert_eq!(
        build_universal_input_action(&cmd_mu).unwrap(),
        UniversalInputAction::MouseUp { button: MouseButton::Middle, client_x: 15, client_y: 25 }
    );

    let cmd_chord = match parse_args(&s(&["input", "--hwnd", "42", "--action", "key_chord", "--modifiers", "ctrl,shift", "--vk", "s"])).unwrap() {
        Command::Input(a) => a,
        other => panic!("unexpected command: {other:?}"),
    };
    assert_eq!(
        build_universal_input_action(&cmd_chord).unwrap(),
        UniversalInputAction::KeyChord { modifiers: vec![0x11, 0x10], vk: 0x53 }
    );

    assert!(parse_args(&s(&["input", "--hwnd", "42", "--action", "mouse_down", "--button", "invalid", "--x", "1", "--y", "2"])).is_err());
    assert!(parse_args(&s(&["input", "--hwnd", "0", "--action", "key_press", "--vk", "a"])).is_err());
}

#[test]
fn encodes_all_14_universal_input_actions_for_window_message() {
    let actions = vec![
        (UniversalInputAction::Move { client_x: 10, client_y: 20 }, 1usize),
        (UniversalInputAction::LeftClick { client_x: 10, client_y: 20 }, 2),
        (UniversalInputAction::RightClick { client_x: 10, client_y: 20 }, 2),
        (UniversalInputAction::MiddleClick { client_x: 10, client_y: 20 }, 2),
        (UniversalInputAction::DoubleClick { client_x: 10, client_y: 20 }, 4),
        (UniversalInputAction::MouseDown { button: MouseButton::Right, client_x: 5, client_y: 6 }, 1),
        (UniversalInputAction::MouseUp { button: MouseButton::Middle, client_x: 5, client_y: 6 }, 1),
        (UniversalInputAction::Drag { from_x: 0, from_y: 0, to_x: 10, to_y: 10, steps: 3 }, 5),
        (UniversalInputAction::WheelScroll { client_x: 1, client_y: 2, delta_x: 120, delta_y: -120 }, 2),
        (UniversalInputAction::KeyPress { vk: 0x41 }, 2),
        (UniversalInputAction::KeyDown { vk: 0x10 }, 1),
        (UniversalInputAction::KeyUp { vk: 0x10 }, 1),
        (UniversalInputAction::KeyChord { modifiers: vec![0x11, 0x10, 0x11, 0x53], vk: 0x53 }, 6),
        (UniversalInputAction::TypeUnicode { text: "Hi".to_string() }, 2),
    ];
    assert_eq!(actions.len(), 14);
    for (act, expected_len) in actions {
        let encoded = encode_universal_for_window_message(&act);
        assert_eq!(encoded.len(), expected_len, "mismatch for {act:?}");
    }
}

#[test]
fn input_fail_closed_for_unarmed_copilot_and_kill_switch() {
    let unarmed = match parse_args(&s(&[
        "input", "--hwnd", "owned-demo", "--action", "left_click", "--x", "10", "--y", "10",
        "--mode", "foreground_copilot", "--json",
    ])).unwrap() {
        Command::Input(a) => a,
        other => panic!("unexpected command: {other:?}"),
    };
    assert_eq!(cmd_input(unarmed), ExitCode::from(2));

    let dir = env::temp_dir().join(format!(
        "fractalpus_ghost_hands_input_ks_{}_{}",
        std::process::id(),
        now_epoch_ms()
    ));
    let ks_path = dir.join("kill_switch");
    engage_kill_switch(&ks_path).unwrap();
    let ks_cmd = match parse_args(&s(&[
        "input", "--hwnd", "owned-demo", "--action", "key_press", "--vk", "a",
        "--kill-switch-path", &ks_path.to_string_lossy(), "--json",
    ])).unwrap() {
        Command::Input(a) => a,
        other => panic!("unexpected command: {other:?}"),
    };
    assert_eq!(cmd_input(ks_cmd), ExitCode::from(2));
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn subcommand_help_routing_and_input_help_exit_zero() {
    // Top-level and non-input subcommand help requests return true.
    assert!(is_help_request(&s(&["--help"])));
    assert!(is_help_request(&s(&["-h"])));
    assert!(is_help_request(&s(&["help"])));
    assert!(is_help_request(&s(&["status", "--help"])));
    assert!(is_help_request(&s(&["capture", "-h"])));
    assert!(is_help_request(&s(&["desktop-matrix", "--help"])));

    // `input -h` / `input --help` routes through parse_input_args -> cmd_input.
    assert!(!is_help_request(&s(&["input", "--help"])));
    assert!(!is_help_request(&s(&["input", "-h"])));

    let help_cmd = match parse_args(&s(&["input", "--help"])).unwrap() {
        Command::Input(a) => a,
        other => panic!("unexpected command: {other:?}"),
    };
    assert_eq!(help_cmd.action, "help");
    assert!(!help_cmd.json);
    assert_eq!(cmd_input(help_cmd), ExitCode::SUCCESS);

    let help_json_cmd = match parse_args(&s(&["input", "-h", "--json"])).unwrap() {
        Command::Input(a) => a,
        other => panic!("unexpected command: {other:?}"),
    };
    assert_eq!(help_json_cmd.action, "help");
    assert!(help_json_cmd.json);
    assert_eq!(cmd_input(help_json_cmd), ExitCode::SUCCESS);

    let ih = input_help_text();
    assert!(ih.contains("--action"));
    assert!(ih.contains("--text"));
    assert!(ih.contains("--modifiers"));
    assert!(ih.contains("--arm-foreground-copilot"));
    assert!(ih.contains("--json"));

    let gh = help_text();
    assert!(gh.contains("--action text"));
    assert!(gh.contains("--modifiers"));
}

#[test]
fn action_text_parses_unicode_encodes_wm_char_and_builds_receipt() {
    let sample = "Hi, ! 🚀";
    let cmd = match parse_args(&s(&[
        "input", "--hwnd", "owned-demo", "--action", "text", "--text", sample, "--json",
    ]))
    .unwrap()
    {
        Command::Input(a) => a,
        other => panic!("unexpected command: {other:?}"),
    };
    assert_eq!(cmd.action, "text");
    assert_eq!(cmd.text.as_deref(), Some(sample));

    // Missing or empty --text is rejected for --action text.
    assert!(parse_args(&s(&["input", "--hwnd", "owned-demo", "--action", "text"])).is_err());
    assert!(parse_args(&s(&[
        "input", "--hwnd", "owned-demo", "--action", "text", "--text", ""
    ]))
    .is_err());

    // UTF-16 surrogate pair for 🚀 produces 2 WM_CHAR units (total 8 UTF-16 units for 7 chars).
    let encoded = encode_universal_for_window_message(&UniversalInputAction::TypeUnicode {
        text: sample.to_string(),
    });
    assert_eq!(sample.chars().count(), 7);
    assert_eq!(sample.encode_utf16().count(), 8);
    assert_eq!(encoded.len(), 8);
    assert!(encoded.iter().all(|m| m.msg == WM_CHAR));
    let expected_units: Vec<usize> = sample.encode_utf16().map(|u| u as usize).collect();
    let actual_units: Vec<usize> = encoded.iter().map(|m| m.wparam).collect();
    assert_eq!(actual_units, expected_units);

    // Receipt check for window_message and foreground_copilot modes.
    let receipt_wm = build_text_receipt(&cmd, sample, true, Some(encoded.len()));
    assert_eq!(receipt_wm["command"], "input");
    assert_eq!(receipt_wm["action"], "text");
    assert_eq!(receipt_wm["transport"], "wm_char");
    assert_eq!(receipt_wm["char_count"], 7);
    assert_eq!(receipt_wm["chars_sent"], 7);
    assert_eq!(receipt_wm["utf16_units"], 8);
    assert_eq!(receipt_wm["encoded_messages"], 8);
    assert_eq!(receipt_wm["dispatched"], true);

    let mut copilot_cmd = cmd.clone();
    copilot_cmd.mode = "foreground_copilot".to_string();
    let receipt_fc = build_text_receipt(&copilot_cmd, sample, false, None);
    assert_eq!(receipt_fc["transport"], "send_input_unicode");
    assert_eq!(receipt_fc["chars_sent"], 0);
    assert_eq!(receipt_fc["dispatched"], false);
}

#[test]
fn modifiers_normalization_chord_ordering_and_raii_drop_release() {
    // Case-insensitive alias normalization.
    let cmd = match parse_args(&s(&[
        "input", "--hwnd", "42", "--action", "key_press",
        "--modifiers", "Control,SHIFT,Menu,Meta,rctrl", "--vk", "s",
    ]))
    .unwrap()
    {
        Command::Input(a) => a,
        other => panic!("unexpected command: {other:?}"),
    };
    assert_eq!(
        cmd.modifiers,
        vec!["ctrl", "shift", "alt", "lwin", "rctrl"]
    );

    // Unknown modifier is rejected.
    assert!(parse_args(&s(&[
        "input", "--hwnd", "42", "--action", "key_chord",
        "--modifiers", "ctrl,bogusmod", "--vk", "s",
    ]))
    .is_err());

    // Chord ordering: press modifiers -> primary down/up -> release modifiers in reverse order.
    let chord = UniversalInputAction::KeyChord {
        modifiers: vec![0x11, 0x10, 0x12], // ctrl, shift, alt
        vk: 0x53,                          // S
    };
    let encoded = encode_universal_for_window_message(&chord);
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
