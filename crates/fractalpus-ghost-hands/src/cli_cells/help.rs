pub(crate) fn is_version_request(args: &[String]) -> bool {
    match args {
        [a] => a == "--version" || a == "-V",
        [a, b] => {
            let is_ver = |s: &str| s == "--version" || s == "-V";
            (is_ver(a) && b == "--json") || (a == "--json" && is_ver(b))
        }
        _ => false,
    }
}

pub(crate) fn is_help_request(args: &[String]) -> bool {
    match args.first().map(String::as_str) {
        Some("--help" | "-h" | "help") => true,
        Some("input") | None => false,
        Some(_) => args.iter().skip(1).any(|a| a == "--help" || a == "-h"),
    }
}

pub(crate) fn input_help_text() -> &'static str {
    "ghost-hands-cli input — Send cursor-free or foreground-copilot OS input actions

USAGE:
    ghost-hands-cli input --hwnd <owned-demo|id> --action <action> [OPTIONS]

ACTIONS:
    text            Type UTF-8 text via WM_CHAR (window_message) or SendInput KEYEVENTF_UNICODE (foreground_copilot)
    type_unicode    Alias for typing UTF-8 text
    key_press       Press and release a virtual key (--vk <key> [--modifiers ctrl,shift,alt])
    key_down        Press a virtual key (--vk <key>)
    key_up          Release a virtual key (--vk <key>)
    key_chord       Press modifier chord + key (--modifiers ctrl,shift,alt --vk <key>)
    move            Move pointer (--x <x> --y <y>)
    left_click      Left click (--x <x> --y <y>)
    right_click     Right click (--x <x> --y <y>)
    middle_click    Middle click (--x <x> --y <y>)
    double_click    Double click (--x <x> --y <y>)
    mouse_down      Mouse button down (--button left|right|middle --x <x> --y <y>)
    mouse_up        Mouse button up (--button left|right|middle --x <x> --y <y>)
    drag            Drag from (--x,--y) to (--to-x,--to-y) [--steps <n>]
    scroll          Wheel scroll (--delta-x <dx> | --delta-y <dy>)

OPTIONS:
    --hwnd <owned-demo|id>         Target window handle or owned-demo
    --action <action>              Input action to execute (e.g. text, key_press, key_chord)
    --text <utf8>                  UTF-8 text payload for --action text / type_unicode
    --modifiers <list>             Comma-separated modifiers (e.g. ctrl,shift,alt,win)
    --vk <key>                     Virtual key name or numeric code
    --mode <mode>                  window_message (default) | foreground_copilot
    --arm-foreground-copilot       Explicitly arm foreground_copilot hardware SendInput mode
    --kill-switch-path <path>      Override kill-switch file path
    --json                         Emit machine-readable JSON output
    -h, --help                     Print this input help message and exit 0"
}

pub(crate) fn help_text() -> &'static str {
    "ghost-hands-cli 0.1.0 — Fractalpus Ghost Hands perception, topology, capture, desktop-matrix, and input CLI

USAGE:
    ghost-hands-cli <SUBCOMMAND> [OPTIONS]

SUBCOMMANDS:
    status          Check Ghost Hands runtime and kill-switch status
    topology        Query display/monitor topology
    capture         Capture a window surface (--hwnd owned-demo|<id>)
    probe           Run semantic probe (--text <text> [--hwnd <id>] [--simulate])
    operator        Run operator actions (--owned-window-demo)
    kill-switch     Manage kill switch (status|engage|clear [--path <path>])
    desktop-matrix  Desktop matrix ops (capabilities|proof|windows|watchable-inspect|watchable-move)
    input           Send input action (--hwnd <id> --action text|key_press|... [--text <utf8>] [--modifiers ctrl,shift,alt] [--json])
    help            Print this help message

OPTIONS:
    -h, --help      Print help information and exit 0
    -V, --version   Print version information (supports --json)
    --json          Emit machine-readable JSON output"
}

#[cfg(test)]
mod ay3_tests {
    use std::process::ExitCode;

    use super::super::args_core::parse_args;
    use super::super::cmd_input::cmd_input;
    use super::super::types::Command;
    use super::{help_text, input_help_text, is_help_request};

    fn s(items: &[&str]) -> Vec<String> {
        items.iter().map(|x| (*x).to_string()).collect()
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
}
