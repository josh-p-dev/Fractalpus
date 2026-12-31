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
    matches!(args.first().map(String::as_str), Some("--help" | "-h" | "help"))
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
    input           Send input action (--hwnd <id> --action <action> [options])
    help            Print this help message

OPTIONS:
    -h, --help      Print help information and exit 0
    -V, --version   Print version information (supports --json)
    --json          Emit machine-readable JSON output"
}
