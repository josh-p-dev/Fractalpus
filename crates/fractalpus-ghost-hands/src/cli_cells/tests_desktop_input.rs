use std::{env, fs, path::PathBuf, process::ExitCode};
use fractalpus_ghost_hands::platform::{MouseButton, UniversalInputAction};
use super::args_core::parse_args;
use super::cmd_input::cmd_input;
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
