//! `ghost-hands-cli` — scoped CLI for Fractalpus CUL perception, topology, capture,
//! semantic probe, kill-switch control, and owned-window operator demo.
//!
//! Pure `std` + `fractalpus_ghost_hands` (no external JSON/CLI crates).

use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

use fractalpus_ghost_hands::perception::dirty_tiles::DirtyTileIndex;
use fractalpus_ghost_hands::perception::semantic_registry::{
    LayoutAnchor, SemanticTargetEntry, SemanticTargetKey, SemanticTargetRegistry,
};
use fractalpus_ghost_hands::perception::snapshot::{Rect, SurfaceSnapshot, Transform2D};
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_ghost_hands::platform::topology::{query_live_topology, DisplayStatus, MonitorInfo};
use fractalpus_ghost_hands::platform::{
    encode_action, interpolate_drag_points, pack_client_coords, parse_vk_name,
    EncodedWindowMessage, MouseButton, UniversalInputAction, WindowMessageAction, MK_LBUTTON,
    MK_MBUTTON, MK_RBUTTON, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP,
    WM_RBUTTONDOWN, WM_RBUTTONUP,
};

const WM_MOUSEMOVE: u32 = 0x0200;

const DEFAULT_KILL_SWITCH_PATH: &str = ".ops/ghost_hands_kill_switch";
const KILL_SWITCH_ENV_VAR: &str = "FRACTALPUS_CUL_KILL_SWITCH";
const TILE_SIZE: u32 = 32;
const DEMO_APP_ID: &str = "fractalpus.cul.cli";
const DEMO_APP_VERSION: u64 = 1;
const DEMO_EPOCH: u64 = 1;
const DEMO_TTL_MS: u64 = 60_000;
#[cfg(all(windows, feature = "windows_live"))]
const MAX_LEASE_TTL_SEC: u64 = 5;
#[cfg(all(windows, feature = "windows_live"))]
const OPERATOR_LEASE_TTL_MS: u64 = MAX_LEASE_TTL_SEC * 1_000;

#[derive(Debug, Clone, PartialEq, Eq)]
enum KillSwitchAction {
    Status,
    Engage,
    Clear,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum HwndArg {
    OwnedDemo,
    Numeric(isize),
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum DesktopMatrixAction {
    Capabilities,
    Proof {
        executable: String,
        args: Vec<String>,
        lease_id: String,
        ttl_ms: u64,
        wait_ms: u64,
        text: String,
    },
    Windows {
        desktop_name: Option<String>,
        title_contains: Option<String>,
        pid: Option<u32>,
    },
    WatchableInspect {
        hwnd: u64,
    },
    WatchableMove {
        hwnd: u64,
        desktop_guid: String,
    },
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct InputCliArgs {
    hwnd: HwndArg,
    action: String,
    mode: String,
    x: Option<i32>,
    y: Option<i32>,
    to_x: Option<i32>,
    to_y: Option<i32>,
    steps: u16,
    delta_x: Option<i32>,
    delta_y: Option<i32>,
    vk: Option<String>,
    modifiers: Vec<String>,
    text: Option<String>,
    button: String,
    arm_foreground_copilot: bool,
    json: bool,
    kill_switch_path: PathBuf,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum Command {
    Status {
        json: bool,
        kill_switch_path: PathBuf,
    },
    Topology {
        json: bool,
        kill_switch_path: PathBuf,
    },
    Capture {
        json: bool,
        hwnd: HwndArg,
        kill_switch_path: PathBuf,
    },
    Probe {
        json: bool,
        text: String,
        hwnd: Option<HwndArg>,
        simulate: bool,
        kill_switch_path: PathBuf,
    },
    Operator {
        json: bool,
        owned_window_demo: bool,
        kill_switch_path: PathBuf,
    },
    KillSwitch {
        json: bool,
        action: KillSwitchAction,
        path: PathBuf,
    },
    DesktopMatrix {
        json: bool,
        action: DesktopMatrixAction,
        kill_switch_path: PathBuf,
    },
    Input(InputCliArgs),
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct CliError {
    message: String,
    json: bool,
}

fn is_version_request(args: &[String]) -> bool {
    match args {
        [a] => a == "--version" || a == "-V",
        [a, b] => {
            let is_ver = |s: &str| s == "--version" || s == "-V";
            (is_ver(a) && b == "--json") || (a == "--json" && is_ver(b))
        }
        _ => false,
    }
}

fn is_help_request(args: &[String]) -> bool {
    matches!(args.first().map(String::as_str), Some("--help" | "-h" | "help"))
}

fn help_text() -> &'static str {
    "ghost-hands-cli 0.1.0 — Fractalpus CUL perception, topology, capture, desktop-matrix, and input CLI

USAGE:
    ghost-hands-cli <SUBCOMMAND> [OPTIONS]

SUBCOMMANDS:
    status          Check CUL runtime and kill-switch status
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

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    if is_help_request(&args) {
        println!("{}", help_text());
        return ExitCode::SUCCESS;
    }
    if is_version_request(&args) {
        let want_json = args.iter().any(|a| a == "--json");
        let windows_live = cfg!(all(windows, feature = "windows_live"));
        if want_json {
            println!(
                "{{\"binary\":\"ghost-hands-cli\",\"version\":\"0.1.0\",\"windows_live\":{windows_live},\"rpc_version\":1}}"
            );
        } else {
            println!("ghost-hands-cli 0.1.0 (windows_live={windows_live}; rpc=v1)");
        }
        return ExitCode::SUCCESS;
    }
    match parse_args(&args) {
        Ok(cmd) => run_command(cmd),
        Err(err) => {
            if err.json {
                println!(
                    "{{\"ok\":false,\"abstained\":true,\"reason\":\"{}\"}}",
                    json_escape(&err.message)
                );
            } else {
                eprintln!("error: {}", err.message);
            }
            ExitCode::from(2)
        }
    }
}

fn parse_args(args: &[String]) -> Result<Command, CliError> {
    let has_json = args.iter().any(|a| a == "--json");
    let make_err = |msg: &str| CliError {
        message: msg.to_string(),
        json: has_json,
    };

    let Some(subcmd) = args.first().map(String::as_str) else {
        return Err(make_err(
            "missing subcommand (expected: status|topology|capture|probe|operator|kill-switch|desktop-matrix|input)",
        ));
    };
    let rest = &args[1..];

    match subcmd {
        "status" => {
            let mut json = false;
            let mut kill_switch_path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);
            let mut i = 0;
            while i < rest.len() {
                match rest[i].as_str() {
                    "--json" => json = true,
                    "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    other => return Err(make_err(&format!("unknown flag for status: {other}"))),
                }
                i += 1;
            }
            Ok(Command::Status {
                json,
                kill_switch_path,
            })
        }
        "topology" => {
            let mut json = false;
            let mut kill_switch_path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);
            let mut i = 0;
            while i < rest.len() {
                match rest[i].as_str() {
                    "--json" => json = true,
                    "--kill-switch" | "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    other => return Err(make_err(&format!("unknown flag for topology: {other}"))),
                }
                i += 1;
            }
            Ok(Command::Topology {
                json,
                kill_switch_path,
            })
        }
        "capture" => {
            let mut json = false;
            let mut hwnd: Option<HwndArg> = None;
            let mut kill_switch_path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);
            let mut i = 0;
            while i < rest.len() {
                match rest[i].as_str() {
                    "--json" => json = true,
                    "--hwnd" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --hwnd"))?;
                        hwnd = Some(parse_hwnd_arg(val).map_err(|e| make_err(&e))?);
                    }
                    "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    other => return Err(make_err(&format!("unknown flag for capture: {other}"))),
                }
                i += 1;
            }
            let hwnd = hwnd.ok_or_else(|| make_err("missing required flag --hwnd"))?;
            Ok(Command::Capture {
                json,
                hwnd,
                kill_switch_path,
            })
        }
        "probe" => {
            let mut json = false;
            let mut text: Option<String> = None;
            let mut hwnd: Option<HwndArg> = None;
            let mut simulate = false;
            let mut kill_switch_path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);
            let mut i = 0;
            while i < rest.len() {
                match rest[i].as_str() {
                    "--json" => json = true,
                    "--simulate" => simulate = true,
                    "--text" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --text"))?;
                        text = Some(val.clone());
                    }
                    "--hwnd" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --hwnd"))?;
                        hwnd = Some(parse_hwnd_arg(val).map_err(|e| make_err(&e))?);
                    }
                    "--kill-switch" | "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    other => return Err(make_err(&format!("unknown flag for probe: {other}"))),
                }
                i += 1;
            }
            let text = text.ok_or_else(|| make_err("missing required flag --text"))?;
            Ok(Command::Probe {
                json,
                text,
                hwnd,
                simulate,
                kill_switch_path,
            })
        }
        "operator" => {
            let mut json = false;
            let mut owned_window_demo = false;
            let mut kill_switch_path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);
            let mut i = 0;
            while i < rest.len() {
                match rest[i].as_str() {
                    "--json" => json = true,
                    "--owned-window-demo" => owned_window_demo = true,
                    "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    other => return Err(make_err(&format!("unknown flag for operator: {other}"))),
                }
                i += 1;
            }
            Ok(Command::Operator {
                json,
                owned_window_demo,
                kill_switch_path,
            })
        }
        "kill-switch" => {
            let mut json = false;
            let mut action: Option<KillSwitchAction> = None;
            let mut path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);
            let mut i = 0;
            while i < rest.len() {
                match rest[i].as_str() {
                    "--json" => json = true,
                    "--path" | "--kill-switch-path" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --path"))?;
                        path = PathBuf::from(val);
                    }
                    "status" if action.is_none() => action = Some(KillSwitchAction::Status),
                    "engage" if action.is_none() => action = Some(KillSwitchAction::Engage),
                    "clear" if action.is_none() => action = Some(KillSwitchAction::Clear),
                    other => {
                        return Err(make_err(&format!(
                            "unknown argument for kill-switch: {other}"
                        )))
                    }
                }
                i += 1;
            }
            let action = action.ok_or_else(|| {
                make_err("missing action for kill-switch (expected: status|engage|clear)")
            })?;
            Ok(Command::KillSwitch { json, action, path })
        }
        "desktop-matrix" => parse_desktop_matrix_args(rest, has_json),
        "input" => parse_input_args(rest, has_json),
        other => Err(make_err(&format!("unknown subcommand: {other}"))),
    }
}

fn parse_u64_hwnd(raw: &str) -> Result<u64, String> {
    let val = if let Some(hex) = raw.strip_prefix("0x").or_else(|| raw.strip_prefix("0X")) {
        u64::from_str_radix(hex, 16).map_err(|_| format!("invalid hex hwnd value: {raw}"))?
    } else {
        raw.parse::<u64>()
            .map_err(|_| format!("invalid hwnd value: {raw} (expected positive integer)"))?
    };
    if val == 0 {
        return Err(format!("hwnd must be positive, got: {raw}"));
    }
    Ok(val)
}

fn parse_desktop_matrix_args(rest: &[String], has_json: bool) -> Result<Command, CliError> {
    let make_err = |msg: &str| CliError {
        message: msg.to_string(),
        json: has_json,
    };
    let Some(action_name) = rest.first().map(String::as_str) else {
        return Err(make_err(
            "missing action for desktop-matrix (expected: capabilities|proof|windows|watchable-inspect|watchable-move)",
        ));
    };
    let tail = &rest[1..];
    let mut json = false;
    let mut kill_switch_path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);

    match action_name {
        "capabilities" => {
            let mut i = 0;
            while i < tail.len() {
                match tail[i].as_str() {
                    "--json" => json = true,
                    "--kill-switch" | "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    other => {
                        return Err(make_err(&format!(
                            "unknown flag for desktop-matrix capabilities: {other}"
                        )))
                    }
                }
                i += 1;
            }
            Ok(Command::DesktopMatrix {
                json,
                action: DesktopMatrixAction::Capabilities,
                kill_switch_path,
            })
        }
        "proof" => {
            let mut executable = "charmap.exe".to_string();
            let mut args = Vec::new();
            let mut lease_id = "e2e".to_string();
            let mut ttl_ms: u64 = 30_000;
            let mut wait_ms: u64 = 5_000;
            let mut text = "GhostHands".to_string();
            let mut i = 0;
            while i < tail.len() {
                match tail[i].as_str() {
                    "--json" => json = true,
                    "--kill-switch" | "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    "--executable" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --executable"))?;
                        if val.trim().is_empty() {
                            return Err(make_err("--executable must not be empty"));
                        }
                        executable = val.clone();
                    }
                    "--arg" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --arg"))?;
                        args.push(val.clone());
                    }
                    "--lease-id" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --lease-id"))?;
                        if val.trim().is_empty() {
                            return Err(make_err("--lease-id must not be empty"));
                        }
                        lease_id = val.clone();
                    }
                    "--ttl-ms" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --ttl-ms"))?;
                        ttl_ms = val
                            .parse::<u64>()
                            .map_err(|_| make_err(&format!("invalid --ttl-ms: {val}")))?;
                        if ttl_ms == 0 {
                            return Err(make_err("--ttl-ms must be greater than zero"));
                        }
                    }
                    "--wait-ms" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --wait-ms"))?;
                        wait_ms = val
                            .parse::<u64>()
                            .map_err(|_| make_err(&format!("invalid --wait-ms: {val}")))?;
                    }
                    "--text" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --text"))?;
                        text = val.clone();
                    }
                    other => {
                        return Err(make_err(&format!(
                            "unknown flag for desktop-matrix proof: {other}"
                        )))
                    }
                }
                i += 1;
            }
            Ok(Command::DesktopMatrix {
                json,
                action: DesktopMatrixAction::Proof {
                    executable,
                    args,
                    lease_id,
                    ttl_ms,
                    wait_ms,
                    text,
                },
                kill_switch_path,
            })
        }
        "windows" => {
            let mut desktop_name: Option<String> = None;
            let mut title_contains: Option<String> = None;
            let mut pid: Option<u32> = None;
            let mut i = 0;
            while i < tail.len() {
                match tail[i].as_str() {
                    "--json" => json = true,
                    "--kill-switch" | "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    "--desktop-name" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --desktop-name"))?;
                        desktop_name = Some(val.clone());
                    }
                    "--title-contains" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --title-contains"))?;
                        title_contains = Some(val.clone());
                    }
                    "--pid" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --pid"))?;
                        pid = Some(
                            val.parse::<u32>()
                                .map_err(|_| make_err(&format!("invalid --pid: {val}")))?,
                        );
                    }
                    other => {
                        return Err(make_err(&format!(
                            "unknown flag for desktop-matrix windows: {other}"
                        )))
                    }
                }
                i += 1;
            }
            Ok(Command::DesktopMatrix {
                json,
                action: DesktopMatrixAction::Windows {
                    desktop_name,
                    title_contains,
                    pid,
                },
                kill_switch_path,
            })
        }
        "watchable-inspect" => {
            let mut hwnd: Option<u64> = None;
            let mut i = 0;
            while i < tail.len() {
                match tail[i].as_str() {
                    "--json" => json = true,
                    "--kill-switch" | "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    "--hwnd" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --hwnd"))?;
                        hwnd = Some(parse_u64_hwnd(val).map_err(|e| make_err(&e))?);
                    }
                    other => {
                        return Err(make_err(&format!(
                            "unknown flag for desktop-matrix watchable-inspect: {other}"
                        )))
                    }
                }
                i += 1;
            }
            let hwnd = hwnd.ok_or_else(|| make_err("missing required flag --hwnd"))?;
            Ok(Command::DesktopMatrix {
                json,
                action: DesktopMatrixAction::WatchableInspect { hwnd },
                kill_switch_path,
            })
        }
        "watchable-move" => {
            let mut hwnd: Option<u64> = None;
            let mut desktop_guid: Option<String> = None;
            let mut i = 0;
            while i < tail.len() {
                match tail[i].as_str() {
                    "--json" => json = true,
                    "--kill-switch" | "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    "--hwnd" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --hwnd"))?;
                        hwnd = Some(parse_u64_hwnd(val).map_err(|e| make_err(&e))?);
                    }
                    "--desktop-guid" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --desktop-guid"))?;
                        if val.trim().is_empty() {
                            return Err(make_err("--desktop-guid must not be empty"));
                        }
                        desktop_guid = Some(val.clone());
                    }
                    other => {
                        return Err(make_err(&format!(
                            "unknown flag for desktop-matrix watchable-move: {other}"
                        )))
                    }
                }
                i += 1;
            }
            let hwnd = hwnd.ok_or_else(|| make_err("missing required flag --hwnd"))?;
            let desktop_guid =
                desktop_guid.ok_or_else(|| make_err("missing required flag --desktop-guid"))?;
            Ok(Command::DesktopMatrix {
                json,
                action: DesktopMatrixAction::WatchableMove { hwnd, desktop_guid },
                kill_switch_path,
            })
        }
        other => Err(make_err(&format!(
            "unknown action for desktop-matrix: {other}"
        ))),
    }
}

fn parse_input_args(rest: &[String], has_json: bool) -> Result<Command, CliError> {
    let make_err = |msg: &str| CliError {
        message: msg.to_string(),
        json: has_json,
    };
    let mut hwnd: Option<HwndArg> = None;
    let mut action: Option<String> = None;
    let mut mode = "window_message".to_string();
    let mut x: Option<i32> = None;
    let mut y: Option<i32> = None;
    let mut to_x: Option<i32> = None;
    let mut to_y: Option<i32> = None;
    let mut steps: u16 = 10;
    let mut delta_x: Option<i32> = None;
    let mut delta_y: Option<i32> = None;
    let mut vk: Option<String> = None;
    let mut modifiers: Vec<String> = Vec::new();
    let mut text: Option<String> = None;
    let mut button = "left".to_string();
    let mut arm_foreground_copilot = false;
    let mut json = false;
    let mut kill_switch_path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);

    let parse_i32_flag = |flag: &str, idx: &mut usize| -> Result<i32, CliError> {
        *idx += 1;
        let val = rest
            .get(*idx)
            .ok_or_else(|| make_err(&format!("missing value for {flag}")))?;
        val.parse::<i32>()
            .map_err(|_| make_err(&format!("invalid integer for {flag}: {val}")))
    };

    let mut i = 0;
    while i < rest.len() {
        match rest[i].as_str() {
            "--json" => json = true,
            "--arm-foreground-copilot" => arm_foreground_copilot = true,
            "--kill-switch" | "--kill-switch-path" | "--path" => {
                i += 1;
                let val = rest
                    .get(i)
                    .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                kill_switch_path = PathBuf::from(val);
            }
            "--hwnd" => {
                i += 1;
                let val = rest
                    .get(i)
                    .ok_or_else(|| make_err("missing value for --hwnd"))?;
                let parsed = parse_hwnd_arg(val).map_err(|e| make_err(&e))?;
                if let HwndArg::Numeric(v) = parsed {
                    if v <= 0 {
                        return Err(make_err(&format!("hwnd must be positive, got: {val}")));
                    }
                }
                hwnd = Some(parsed);
            }
            "--action" => {
                i += 1;
                let val = rest
                    .get(i)
                    .ok_or_else(|| make_err("missing value for --action"))?;
                action = Some(val.to_ascii_lowercase());
            }
            "--mode" => {
                i += 1;
                let val = rest
                    .get(i)
                    .ok_or_else(|| make_err("missing value for --mode"))?;
                let m = val.to_ascii_lowercase();
                if m != "window_message" && m != "foreground_copilot" {
                    return Err(make_err(&format!(
                        "invalid --mode: {val} (expected: window_message|foreground_copilot)"
                    )));
                }
                mode = m;
            }
            "--x" => x = Some(parse_i32_flag("--x", &mut i)?),
            "--y" => y = Some(parse_i32_flag("--y", &mut i)?),
            "--to-x" => to_x = Some(parse_i32_flag("--to-x", &mut i)?),
            "--to-y" => to_y = Some(parse_i32_flag("--to-y", &mut i)?),
            "--steps" => {
                i += 1;
                let val = rest
                    .get(i)
                    .ok_or_else(|| make_err("missing value for --steps"))?;
                steps = val
                    .parse::<u16>()
                    .map_err(|_| make_err(&format!("invalid --steps: {val}")))?;
                if steps == 0 {
                    return Err(make_err("--steps must be >= 1"));
                }
            }
            "--delta-x" => delta_x = Some(parse_i32_flag("--delta-x", &mut i)?),
            "--delta-y" => delta_y = Some(parse_i32_flag("--delta-y", &mut i)?),
            "--vk" => {
                i += 1;
                let val = rest
                    .get(i)
                    .ok_or_else(|| make_err("missing value for --vk"))?;
                vk = Some(val.clone());
            }
            "--modifiers" => {
                i += 1;
                let val = rest
                    .get(i)
                    .ok_or_else(|| make_err("missing value for --modifiers"))?;
                modifiers = val
                    .split(',')
                    .map(|part| part.trim().to_string())
                    .filter(|part| !part.is_empty())
                    .collect();
            }
            "--text" => {
                i += 1;
                let val = rest
                    .get(i)
                    .ok_or_else(|| make_err("missing value for --text"))?;
                text = Some(val.clone());
            }
            "--button" => {
                i += 1;
                let val = rest
                    .get(i)
                    .ok_or_else(|| make_err("missing value for --button"))?;
                let b = val.to_ascii_lowercase();
                if b != "left" && b != "right" && b != "middle" {
                    return Err(make_err(&format!(
                        "invalid --button: {val} (expected: left|right|middle)"
                    )));
                }
                button = b;
            }
            other => return Err(make_err(&format!("unknown flag for input: {other}"))),
        }
        i += 1;
    }

    let hwnd = hwnd.ok_or_else(|| make_err("missing required flag --hwnd"))?;
    let action = action.ok_or_else(|| make_err("missing required flag --action"))?;

    Ok(Command::Input(InputCliArgs {
        hwnd,
        action,
        mode,
        x,
        y,
        to_x,
        to_y,
        steps,
        delta_x,
        delta_y,
        vk,
        modifiers,
        text,
        button,
        arm_foreground_copilot,
        json,
        kill_switch_path,
    }))
}

fn parse_hwnd_arg(raw: &str) -> Result<HwndArg, String> {
    if raw == "owned-demo" {
        return Ok(HwndArg::OwnedDemo);
    }
    if let Some(hex) = raw.strip_prefix("0x").or_else(|| raw.strip_prefix("0X")) {
        let val = isize::from_str_radix(hex, 16)
            .map_err(|_| format!("invalid hex hwnd value: {raw}"))?;
        return Ok(HwndArg::Numeric(val));
    }
    let val = raw
        .parse::<isize>()
        .map_err(|_| format!("invalid hwnd value: {raw} (expected owned-demo or integer)"))?;
    Ok(HwndArg::Numeric(val))
}

fn run_command(cmd: Command) -> ExitCode {
    match cmd {
        Command::Status {
            json,
            kill_switch_path,
        } => cmd_status(json, &kill_switch_path),
        Command::Topology {
            json,
            kill_switch_path,
        } => cmd_topology(json, &kill_switch_path),
        Command::Capture {
            json,
            hwnd,
            kill_switch_path,
        } => cmd_capture(json, hwnd, &kill_switch_path),
        Command::Probe {
            json,
            text,
            hwnd,
            simulate,
            kill_switch_path,
        } => cmd_probe(json, &text, hwnd, simulate, &kill_switch_path),
        Command::Operator {
            json,
            owned_window_demo,
            kill_switch_path,
        } => cmd_operator(json, owned_window_demo, &kill_switch_path),
        Command::KillSwitch { json, action, path } => cmd_kill_switch(json, action, &path),
        Command::DesktopMatrix {
            json,
            action,
            kill_switch_path,
        } => cmd_desktop_matrix(json, action, &kill_switch_path),
        Command::Input(args) => cmd_input(args),
    }
}

fn parse_mouse_button(raw: &str) -> Result<MouseButton, String> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "left" => Ok(MouseButton::Left),
        "right" => Ok(MouseButton::Right),
        "middle" => Ok(MouseButton::Middle),
        other => Err(format!(
            "invalid --button: {other} (expected: left|right|middle)"
        )),
    }
}

fn build_universal_input_action(args: &InputCliArgs) -> Result<UniversalInputAction, String> {
    let req_xy = |name: &str| -> Result<(i32, i32), String> {
        let x = args
            .x
            .ok_or_else(|| format!("{name} requires --x and --y"))?;
        let y = args
            .y
            .ok_or_else(|| format!("{name} requires --x and --y"))?;
        Ok((x, y))
    };
    let req_vk = |name: &str| -> Result<u16, String> {
        let raw = args
            .vk
            .as_deref()
            .ok_or_else(|| format!("{name} requires --vk"))?;
        parse_vk_name(raw).ok_or_else(|| format!("invalid virtual key for --vk: {raw}"))
    };

    match args.action.as_str() {
        "move" => {
            let (client_x, client_y) = req_xy("move")?;
            Ok(UniversalInputAction::Move { client_x, client_y })
        }
        "left_click" => {
            let (client_x, client_y) = req_xy("left_click")?;
            Ok(UniversalInputAction::LeftClick { client_x, client_y })
        }
        "right_click" => {
            let (client_x, client_y) = req_xy("right_click")?;
            Ok(UniversalInputAction::RightClick { client_x, client_y })
        }
        "middle_click" => {
            let (client_x, client_y) = req_xy("middle_click")?;
            Ok(UniversalInputAction::MiddleClick { client_x, client_y })
        }
        "double_click" => {
            let (client_x, client_y) = req_xy("double_click")?;
            Ok(UniversalInputAction::DoubleClick { client_x, client_y })
        }
        "mouse_down" => {
            let (client_x, client_y) = req_xy("mouse_down")?;
            let button = parse_mouse_button(&args.button)?;
            Ok(UniversalInputAction::MouseDown {
                button,
                client_x,
                client_y,
            })
        }
        "mouse_up" => {
            let (client_x, client_y) = req_xy("mouse_up")?;
            let button = parse_mouse_button(&args.button)?;
            Ok(UniversalInputAction::MouseUp {
                button,
                client_x,
                client_y,
            })
        }
        "drag" => {
            let (from_x, from_y) = req_xy("drag")?;
            let to_x = args
                .to_x
                .ok_or_else(|| "drag requires --to-x and --to-y".to_string())?;
            let to_y = args
                .to_y
                .ok_or_else(|| "drag requires --to-x and --to-y".to_string())?;
            Ok(UniversalInputAction::Drag {
                from_x,
                from_y,
                to_x,
                to_y,
                steps: args.steps.max(1),
            })
        }
        "scroll" | "wheel_scroll" => {
            if args.delta_x.is_none() && args.delta_y.is_none() {
                return Err("scroll requires --delta-x or --delta-y".to_string());
            }
            Ok(UniversalInputAction::WheelScroll {
                client_x: args.x.unwrap_or(0),
                client_y: args.y.unwrap_or(0),
                delta_x: args.delta_x.unwrap_or(0),
                delta_y: args.delta_y.unwrap_or(0),
            })
        }
        "key_press" => Ok(UniversalInputAction::KeyPress {
            vk: req_vk("key_press")?,
        }),
        "key_down" => Ok(UniversalInputAction::KeyDown {
            vk: req_vk("key_down")?,
        }),
        "key_up" => Ok(UniversalInputAction::KeyUp {
            vk: req_vk("key_up")?,
        }),
        "key_chord" => {
            let vk = req_vk("key_chord")?;
            if args.modifiers.is_empty() {
                return Err("key_chord requires non-empty --modifiers".to_string());
            }
            let mut parsed_mods = Vec::with_capacity(args.modifiers.len());
            for m in &args.modifiers {
                let code = parse_vk_name(m)
                    .ok_or_else(|| format!("invalid modifier key in --modifiers: {m}"))?;
                parsed_mods.push(code);
            }
            Ok(UniversalInputAction::KeyChord {
                modifiers: parsed_mods,
                vk,
            })
        }
        "type_unicode" => {
            let text = args
                .text
                .clone()
                .ok_or_else(|| "type_unicode requires --text".to_string())?;
            if text.is_empty() {
                return Err("type_unicode requires non-empty --text".to_string());
            }
            Ok(UniversalInputAction::TypeUnicode { text })
        }
        other => Err(format!("unknown input action: {other}")),
    }
}

fn encode_universal_for_window_message(
    action: &UniversalInputAction,
) -> Vec<EncodedWindowMessage> {
    match action {
        UniversalInputAction::Move { client_x, client_y } => vec![EncodedWindowMessage {
            msg: WM_MOUSEMOVE,
            wparam: 0,
            lparam: pack_client_coords(*client_x, *client_y),
        }],
        UniversalInputAction::LeftClick { client_x, client_y } => {
            encode_action(&WindowMessageAction::Click {
                x: *client_x,
                y: *client_y,
            })
        }
        UniversalInputAction::RightClick { client_x, client_y } => {
            encode_action(&WindowMessageAction::RightClick {
                x: *client_x,
                y: *client_y,
            })
        }
        UniversalInputAction::MiddleClick { client_x, client_y } => {
            encode_action(&WindowMessageAction::MiddleClick {
                x: *client_x,
                y: *client_y,
            })
        }
        UniversalInputAction::DoubleClick { client_x, client_y } => {
            encode_action(&WindowMessageAction::DoubleClick {
                x: *client_x,
                y: *client_y,
            })
        }
        UniversalInputAction::MouseDown {
            button,
            client_x,
            client_y,
        } => {
            let (msg, wparam) = match button {
                MouseButton::Left => (WM_LBUTTONDOWN, MK_LBUTTON),
                MouseButton::Right => (WM_RBUTTONDOWN, MK_RBUTTON),
                MouseButton::Middle => (WM_MBUTTONDOWN, MK_MBUTTON),
            };
            vec![EncodedWindowMessage {
                msg,
                wparam,
                lparam: pack_client_coords(*client_x, *client_y),
            }]
        }
        UniversalInputAction::MouseUp {
            button,
            client_x,
            client_y,
        } => {
            let msg = match button {
                MouseButton::Left => WM_LBUTTONUP,
                MouseButton::Right => WM_RBUTTONUP,
                MouseButton::Middle => WM_MBUTTONUP,
            };
            vec![EncodedWindowMessage {
                msg,
                wparam: 0,
                lparam: pack_client_coords(*client_x, *client_y),
            }]
        }
        UniversalInputAction::Drag {
            from_x,
            from_y,
            to_x,
            to_y,
            steps,
        } => {
            let points = interpolate_drag_points(*from_x, *from_y, *to_x, *to_y, *steps);
            let mut out = Vec::with_capacity(points.len() + 1);
            out.push(EncodedWindowMessage {
                msg: WM_LBUTTONDOWN,
                wparam: MK_LBUTTON,
                lparam: pack_client_coords(*from_x, *from_y),
            });
            for &(px, py) in points.iter().skip(1) {
                out.push(EncodedWindowMessage {
                    msg: WM_MOUSEMOVE,
                    wparam: MK_LBUTTON,
                    lparam: pack_client_coords(px, py),
                });
            }
            out.push(EncodedWindowMessage {
                msg: WM_LBUTTONUP,
                wparam: 0,
                lparam: pack_client_coords(*to_x, *to_y),
            });
            out
        }
        UniversalInputAction::WheelScroll {
            client_x,
            client_y,
            delta_x,
            delta_y,
        } => {
            let mut out = Vec::with_capacity(2);
            if *delta_y != 0 {
                let d = (*delta_y).clamp(i16::MIN as i32, i16::MAX as i32) as i16;
                out.extend(encode_action(&WindowMessageAction::WheelScroll {
                    x: *client_x,
                    y: *client_y,
                    delta: d,
                    horizontal: false,
                }));
            }
            if *delta_x != 0 {
                let d = (*delta_x).clamp(i16::MIN as i32, i16::MAX as i32) as i16;
                out.extend(encode_action(&WindowMessageAction::WheelScroll {
                    x: *client_x,
                    y: *client_y,
                    delta: d,
                    horizontal: true,
                }));
            }
            out
        }
        UniversalInputAction::KeyPress { vk } => encode_action(&WindowMessageAction::Key {
            vk: *vk,
            scan_code: 0,
            extended: false,
        }),
        UniversalInputAction::KeyDown { vk } => encode_action(&WindowMessageAction::KeyDown {
            vk: *vk,
            scan_code: 0,
            extended: false,
        }),
        UniversalInputAction::KeyUp { vk } => encode_action(&WindowMessageAction::KeyUp {
            vk: *vk,
            scan_code: 0,
            extended: false,
        }),
        UniversalInputAction::KeyChord { modifiers, vk } => {
            encode_action(&WindowMessageAction::KeyChord {
                modifiers: modifiers.clone(),
                vk: *vk,
            })
        }
        UniversalInputAction::TypeUnicode { text } => {
            encode_action(&WindowMessageAction::TextBurst { text: text.clone() })
        }
    }
}

fn emit_json_or_text(json: bool, payload: &Value, text: &str, err: bool) {
    if json {
        println!("{payload}");
    } else if err {
        eprintln!("{text}");
    } else {
        println!("{text}");
    }
}

fn cmd_desktop_matrix(json: bool, action: DesktopMatrixAction, kill_switch_path: &Path) -> ExitCode {
    match action {
        DesktopMatrixAction::Capabilities => {
            #[cfg(all(windows, feature = "windows_live"))]
            {
                let caps = fractalpus_ghost_hands::platform::probe_desktop_matrix_capabilities();
                let payload = json!({
                    "command": "desktop-matrix",
                    "action": "capabilities",
                    "ok": true,
                    "os": caps.os,
                    "windows_live": caps.windows_live,
                    "tier1_isolated_hdesk": caps.tier1_isolated_hdesk,
                    "tier2_watchable_os_desktop": caps.tier2_watchable_os_desktop,
                    "tier3_foreground_copilot": caps.tier3_foreground_copilot,
                    "uia_available": caps.uia_available,
                    "notes": caps.notes,
                });
                let text = format!(
                    "desktop-matrix capabilities: os={} windows_live={} t1={} t2={} t3={} uia={}",
                    caps.os,
                    caps.windows_live,
                    caps.tier1_isolated_hdesk,
                    caps.tier2_watchable_os_desktop,
                    caps.tier3_foreground_copilot,
                    caps.uia_available
                );
                emit_json_or_text(json, &payload, &text, false);
                ExitCode::SUCCESS
            }
            #[cfg(not(all(windows, feature = "windows_live")))]
            {
                let _ = kill_switch_path;
                let payload = json!({
                    "command": "desktop-matrix",
                    "action": "capabilities",
                    "ok": true,
                    "os": env::consts::OS,
                    "windows_live": false,
                    "tier1_isolated_hdesk": false,
                    "tier2_watchable_os_desktop": false,
                    "tier3_foreground_copilot": false,
                    "uia_available": false,
                    "notes": ["windows_live feature not compiled"],
                });
                emit_json_or_text(
                    json,
                    &payload,
                    &format!(
                        "desktop-matrix capabilities: os={} windows_live=false (degraded)",
                        env::consts::OS
                    ),
                    false,
                );
                ExitCode::SUCCESS
            }
        }
        DesktopMatrixAction::Proof {
            executable,
            args,
            lease_id,
            ttl_ms,
            wait_ms,
            text,
        } => {
            if is_kill_switch_engaged(kill_switch_path) {
                let path_str = kill_switch_path.to_string_lossy().into_owned();
                let payload = json!({
                    "command": "desktop-matrix",
                    "action": "proof",
                    "ok": false,
                    "abstained": true,
                    "reason": "kill_switch_engaged",
                    "kill_switch_path": path_str,
                });
                emit_json_or_text(
                    json,
                    &payload,
                    &format!("desktop-matrix proof: abstained (kill_switch_engaged at {path_str})"),
                    true,
                );
                return ExitCode::from(2);
            }

            #[cfg(all(windows, feature = "windows_live"))]
            {
                win_live::run_desktop_matrix_proof(
                    json,
                    &executable,
                    &args,
                    &lease_id,
                    ttl_ms,
                    wait_ms,
                    &text,
                )
            }
            #[cfg(not(all(windows, feature = "windows_live")))]
            {
                let _ = (executable, args, lease_id, ttl_ms, wait_ms, text);
                let payload = json!({
                    "command": "desktop-matrix",
                    "action": "proof",
                    "ok": false,
                    "abstained": true,
                    "reason": "windows_live feature not compiled",
                });
                emit_json_or_text(
                    json,
                    &payload,
                    "desktop-matrix proof: abstained (windows_live feature not compiled)",
                    true,
                );
                ExitCode::from(2)
            }
        }
        DesktopMatrixAction::Windows {
            desktop_name,
            title_contains,
            pid,
        } => {
            #[cfg(all(windows, feature = "windows_live"))]
            {
                win_live::run_desktop_matrix_windows(
                    json,
                    desktop_name.as_deref(),
                    title_contains.as_deref(),
                    pid,
                )
            }
            #[cfg(not(all(windows, feature = "windows_live")))]
            {
                let _ = (desktop_name, title_contains, pid, kill_switch_path);
                let payload = json!({
                    "command": "desktop-matrix",
                    "action": "windows",
                    "ok": false,
                    "abstained": true,
                    "reason": "windows_live feature not compiled",
                    "windows": [],
                });
                emit_json_or_text(
                    json,
                    &payload,
                    "desktop-matrix windows: abstained (windows_live feature not compiled)",
                    true,
                );
                ExitCode::from(2)
            }
        }
        DesktopMatrixAction::WatchableInspect { hwnd } => {
            #[cfg(all(windows, feature = "windows_live"))]
            {
                let _ = kill_switch_path;
                let info = fractalpus_ghost_hands::platform::WatchableVirtualDesktopManager::new()
                    .map(|m| m.inspect_window(hwnd))
                    .unwrap_or_else(|e| {
                        fractalpus_ghost_hands::platform::unavailable_watchable_info(e.to_string())
                    });
                let payload = json!({
                    "command": "desktop-matrix",
                    "action": "watchable-inspect",
                    "ok": true,
                    "hwnd": hwnd,
                    "watchable_desktop": info,
                });
                let text = format!(
                    "desktop-matrix watchable-inspect: hwnd={hwnd:#x} supported={} on_current={}",
                    info.supported, info.on_current_desktop
                );
                emit_json_or_text(json, &payload, &text, false);
                ExitCode::SUCCESS
            }
            #[cfg(not(all(windows, feature = "windows_live")))]
            {
                let _ = (hwnd, kill_switch_path);
                let payload = json!({
                    "command": "desktop-matrix",
                    "action": "watchable-inspect",
                    "ok": false,
                    "abstained": true,
                    "reason": "windows_live feature not compiled",
                });
                emit_json_or_text(
                    json,
                    &payload,
                    "desktop-matrix watchable-inspect: abstained (windows_live feature not compiled)",
                    true,
                );
                ExitCode::from(2)
            }
        }
        DesktopMatrixAction::WatchableMove { hwnd, desktop_guid } => {
            if is_kill_switch_engaged(kill_switch_path) {
                let path_str = kill_switch_path.to_string_lossy().into_owned();
                let payload = json!({
                    "command": "desktop-matrix",
                    "action": "watchable-move",
                    "ok": false,
                    "abstained": true,
                    "reason": "kill_switch_engaged",
                    "kill_switch_path": path_str,
                });
                emit_json_or_text(
                    json,
                    &payload,
                    &format!(
                        "desktop-matrix watchable-move: abstained (kill_switch_engaged at {path_str})"
                    ),
                    true,
                );
                return ExitCode::from(2);
            }

            #[cfg(all(windows, feature = "windows_live"))]
            {
                let res = fractalpus_ghost_hands::platform::WatchableVirtualDesktopManager::new()
                    .and_then(|mgr| mgr.move_window_to_desktop(hwnd, &desktop_guid));
                match res {
                    Ok(()) => {
                        let payload = json!({
                            "command": "desktop-matrix",
                            "action": "watchable-move",
                            "ok": true,
                            "hwnd": hwnd,
                            "desktop_guid": desktop_guid,
                            "moved": true,
                        });
                        emit_json_or_text(
                            json,
                            &payload,
                            &format!(
                                "desktop-matrix watchable-move: ok hwnd={hwnd:#x} desktop_guid={desktop_guid}"
                            ),
                            false,
                        );
                        ExitCode::SUCCESS
                    }
                    Err(err) => {
                        let reason = err.to_string();
                        let payload = json!({
                            "command": "desktop-matrix",
                            "action": "watchable-move",
                            "ok": false,
                            "hwnd": hwnd,
                            "desktop_guid": desktop_guid,
                            "moved": false,
                            "abstained": true,
                            "reason": reason,
                        });
                        emit_json_or_text(
                            json,
                            &payload,
                            &format!("desktop-matrix watchable-move: failed ({reason})"),
                            true,
                        );
                        ExitCode::from(2)
                    }
                }
            }
            #[cfg(not(all(windows, feature = "windows_live")))]
            {
                let _ = (hwnd, desktop_guid);
                let payload = json!({
                    "command": "desktop-matrix",
                    "action": "watchable-move",
                    "ok": false,
                    "abstained": true,
                    "reason": "windows_live feature not compiled",
                });
                emit_json_or_text(
                    json,
                    &payload,
                    "desktop-matrix watchable-move: abstained (windows_live feature not compiled)",
                    true,
                );
                ExitCode::from(2)
            }
        }
    }
}

fn hwnd_arg_json(hwnd: &HwndArg) -> Value {
    match hwnd {
        HwndArg::OwnedDemo => json!("owned-demo"),
        HwndArg::Numeric(v) => json!(*v as u64),
    }
}

fn cmd_input(args: InputCliArgs) -> ExitCode {
    if is_kill_switch_engaged(&args.kill_switch_path) {
        let path_str = args.kill_switch_path.to_string_lossy().into_owned();
        let payload = json!({
            "command": "input",
            "ok": false,
            "mode": args.mode,
            "action": args.action,
            "hwnd": hwnd_arg_json(&args.hwnd),
            "dispatched": false,
            "abstained": true,
            "preempted": false,
            "reason": "kill_switch_engaged",
            "kill_switch_path": path_str,
        });
        emit_json_or_text(
            args.json,
            &payload,
            &format!("input: abstained (kill_switch_engaged at {path_str})"),
            true,
        );
        return ExitCode::from(2);
    }

    if args.mode == "foreground_copilot" && !args.arm_foreground_copilot {
        let payload = json!({
            "command": "input",
            "ok": false,
            "mode": args.mode,
            "action": args.action,
            "hwnd": hwnd_arg_json(&args.hwnd),
            "dispatched": false,
            "abstained": true,
            "preempted": false,
            "reason": "foreground_copilot_not_armed",
        });
        emit_json_or_text(
            args.json,
            &payload,
            "input: abstained (foreground_copilot_not_armed)",
            true,
        );
        return ExitCode::from(2);
    }

    let universal = match build_universal_input_action(&args) {
        Ok(a) => a,
        Err(reason) => {
            let payload = json!({
                "command": "input",
                "ok": false,
                "mode": args.mode,
                "action": args.action,
                "hwnd": hwnd_arg_json(&args.hwnd),
                "dispatched": false,
                "abstained": true,
                "preempted": false,
                "reason": reason,
            });
            emit_json_or_text(args.json, &payload, &format!("input: error: {reason}"), true);
            return ExitCode::from(2);
        }
    };

    #[cfg(all(windows, feature = "windows_live"))]
    {
        win_live::run_input(&args, universal)
    }
    #[cfg(not(all(windows, feature = "windows_live")))]
    {
        let encoded_count = if args.mode == "window_message" {
            Some(encode_universal_for_window_message(&universal).len())
        } else {
            None
        };
        let payload = json!({
            "command": "input",
            "ok": false,
            "mode": args.mode,
            "action": args.action,
            "hwnd": hwnd_arg_json(&args.hwnd),
            "dispatched": false,
            "preempted": false,
            "abstained": true,
            "encoded_messages": encoded_count,
            "dry_run": false,
            "reason": "windows_live feature not compiled",
        });
        emit_json_or_text(
            args.json,
            &payload,
            "input: abstained (windows_live feature not compiled)",
            true,
        );
        ExitCode::from(2)
    }
}

fn cmd_status(json: bool, kill_switch_path: &Path) -> ExitCode {
    let windows_live = cfg!(all(windows, feature = "windows_live"));
    let engaged = is_kill_switch_engaged(kill_switch_path);
    let mut backends = vec!["dirty_tiles", "semantic_registry", "topology_mock"];
    if windows_live {
        backends.extend_from_slice(&[
            "windows_live",
            "dxgi_or_printwindow",
            "win32_topology",
            "win_interrupt",
            "owned_window_postmessage",
        ]);
    }
    let path_str = kill_switch_path.to_string_lossy();
    if json {
        let backends_json = backends
            .iter()
            .map(|b| format!("\"{}\"", json_escape(b)))
            .collect::<Vec<_>>()
            .join(",");
        println!(
            "{{\"command\":\"status\",\"ok\":true,\"windows_live\":{windows_live},\"platform\":\"{}\",\"kill_switch_path\":\"{}\",\"kill_switch_engaged\":{engaged},\"backends\":[{backends_json}],\"abstained\":false}}",
            json_escape(env::consts::OS),
            json_escape(&path_str),
        );
    } else {
        println!(
            "status: ok windows_live={windows_live} platform={} kill_switch_engaged={engaged} path={path_str} backends={}",
            env::consts::OS,
            backends.join(",")
        );
    }
    ExitCode::SUCCESS
}

fn cmd_topology(json: bool, kill_switch_path: &Path) -> ExitCode {
    if is_kill_switch_engaged(kill_switch_path) {
        let path_str = kill_switch_path.to_string_lossy();
        if json {
            println!(
                "{{\"command\":\"topology\",\"ok\":false,\"backend\":\"none\",\"monitor_count\":0,\"monitors\":[],\"task_success\":false,\"dirty_rect_hit\":false,\"preempted\":false,\"abstained\":true,\"reason\":\"kill_switch_engaged\",\"kill_switch_path\":\"{}\"}}",
                json_escape(&path_str)
            );
        } else {
            eprintln!("topology: abstained (kill_switch_engaged at {path_str})");
        }
        return ExitCode::from(2);
    }

    #[cfg(all(windows, feature = "windows_live"))]
    {
        let start = Instant::now();
        match query_live_topology() {
            Ok(monitors) => {
                let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
                if json {
                    let monitors_json = monitors
                        .iter()
                        .map(format_monitor_json)
                        .collect::<Vec<_>>()
                        .join(",");
                    println!(
                        "{{\"command\":\"topology\",\"ok\":true,\"backend\":\"windows_live\",\"monitor_count\":{},\"monitors\":[{monitors_json}],\"action_latency_ms\":{elapsed_ms:.3},\"task_success\":true,\"dirty_rect_hit\":false,\"preempted\":false,\"abstained\":false}}",
                        monitors.len(),
                    );
                } else {
                    println!(
                        "topology: ok backend=windows_live monitor_count={} latency_ms={elapsed_ms:.3}",
                        monitors.len()
                    );
                    for m in &monitors {
                        println!(
                            "  {} ({}) {}x{}@{},{} dpi={} status={}",
                            m.id,
                            m.label,
                            m.rect.right - m.rect.left,
                            m.rect.bottom - m.rect.top,
                            m.rect.left,
                            m.rect.top,
                            m.dpi,
                            display_status_str(m.status)
                        );
                    }
                }
                ExitCode::SUCCESS
            }
            Err(err) => {
                let reason = err.to_string();
                if json {
                    println!(
                        "{{\"command\":\"topology\",\"ok\":false,\"backend\":\"windows_live\",\"monitor_count\":0,\"monitors\":[],\"task_success\":false,\"dirty_rect_hit\":false,\"preempted\":false,\"abstained\":true,\"reason\":\"{}\"}}",
                        json_escape(&reason)
                    );
                } else {
                    eprintln!("topology: failed: {reason}");
                }
                ExitCode::from(2)
            }
        }
    }
    #[cfg(not(all(windows, feature = "windows_live")))]
    {
        if json {
            println!(
                "{{\"command\":\"topology\",\"ok\":false,\"backend\":\"none\",\"monitor_count\":0,\"monitors\":[],\"task_success\":false,\"dirty_rect_hit\":false,\"preempted\":false,\"abstained\":true,\"reason\":\"windows_live feature not compiled\"}}"
            );
        } else {
            eprintln!("topology: windows_live feature not compiled");
        }
        ExitCode::from(2)
    }
}

fn cmd_capture(json: bool, hwnd: HwndArg, kill_switch_path: &Path) -> ExitCode {
    if is_kill_switch_engaged(kill_switch_path) {
        let path_str = kill_switch_path.to_string_lossy();
        if json {
            println!(
                "{{\"command\":\"capture\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"kill_switch_engaged\",\"kill_switch_path\":\"{}\"}}",
                json_escape(&path_str)
            );
        } else {
            eprintln!("capture: abstained (kill_switch_engaged at {path_str})");
        }
        return ExitCode::from(2);
    }

    #[cfg(all(windows, feature = "windows_live"))]
    {
        win_live::run_capture(json, hwnd)
    }
    #[cfg(not(all(windows, feature = "windows_live")))]
    {
        let _ = hwnd;
        if json {
            println!(
                "{{\"command\":\"capture\",\"ok\":false,\"task_success\":false,\"dirty_rect_hit\":false,\"preempted\":false,\"abstained\":true,\"reason\":\"windows_live feature not compiled\"}}"
            );
        } else {
            eprintln!("capture: windows_live feature not compiled");
        }
        ExitCode::from(2)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum ProbeMode {
    LiveOwnedDemo,
    SimulatedFixture,
}

fn decide_probe_mode(
    hwnd: Option<&HwndArg>,
    simulate: bool,
    kill_switch_engaged: bool,
    windows_live_compiled: bool,
) -> Result<ProbeMode, (&'static str, &'static str)> {
    if !simulate && kill_switch_engaged {
        return Err(("none", "kill_switch_engaged"));
    }
    if simulate {
        return Ok(ProbeMode::SimulatedFixture);
    }
    if !windows_live_compiled {
        return Err(("none", "windows_live_unavailable_without_simulate"));
    }
    match hwnd {
        Some(HwndArg::OwnedDemo) => Ok(ProbeMode::LiveOwnedDemo),
        Some(HwndArg::Numeric(_)) => Err(("windows_live", "live_hwnd_semantic_probe_unsupported")),
        None => Err(("windows_live", "no_live_window_target_specified")),
    }
}

fn emit_probe_abstain(
    json: bool,
    query: &str,
    backend: &str,
    reason: &str,
    kill_switch_path: Option<&Path>,
) -> ExitCode {
    if json {
        let ks_field = match kill_switch_path {
            Some(p) => format!(",\"kill_switch_path\":\"{}\"", json_escape(&p.to_string_lossy())),
            None => String::new(),
        };
        println!(
            "{{\"command\":\"probe\",\"ok\":false,\"query\":\"{}\",\"backend\":\"{}\",\"matches\":[],\"match_count\":0,\"task_success\":false,\"dirty_rect_hit\":false,\"preempted\":false,\"abstained\":true,\"simulated\":false,\"reason\":\"{}\"{ks_field}}}",
            json_escape(query),
            json_escape(backend),
            json_escape(reason),
        );
    } else {
        match kill_switch_path {
            Some(p) => eprintln!(
                "probe: abstained ({reason} at {})",
                p.to_string_lossy()
            ),
            None => eprintln!("probe: abstained ({reason})"),
        }
    }
    ExitCode::from(2)
}

fn cmd_probe(
    json: bool,
    query: &str,
    hwnd: Option<HwndArg>,
    simulate: bool,
    kill_switch_path: &Path,
) -> ExitCode {
    let start = Instant::now();
    let now_ms = now_epoch_ms();
    let kill_switch_engaged = is_kill_switch_engaged(kill_switch_path);
    let windows_live_compiled = cfg!(all(windows, feature = "windows_live"));

    let mode = match decide_probe_mode(
        hwnd.as_ref(),
        simulate,
        kill_switch_engaged,
        windows_live_compiled,
    ) {
        Ok(m) => m,
        Err((backend, reason)) => {
            let ks_path = (reason == "kill_switch_engaged").then_some(kill_switch_path);
            return emit_probe_abstain(json, query, backend, reason, ks_path);
        }
    };

    let mut tile_index = match DirtyTileIndex::new(TILE_SIZE) {
        Ok(idx) => idx,
        Err(err) => {
            let reason = err.to_string();
            return emit_probe_abstain(json, query, "none", &reason, None);
        }
    };

    let (backend, dirty_rect_hit, dirty_tiles_count, simulated) = match mode {
        ProbeMode::SimulatedFixture => {
            let (backend, hit, count) = index_fixture_frame(&mut tile_index);
            (backend, hit, count, true)
        }
        ProbeMode::LiveOwnedDemo => {
            #[cfg(all(windows, feature = "windows_live"))]
            {
                match win_live::capture_owned_demo_once(&mut tile_index) {
                    Ok((hit, count)) => ("windows_live", hit, count, false),
                    Err(err) => {
                        return emit_probe_abstain(json, query, "windows_live", &err, None);
                    }
                }
            }
            #[cfg(not(all(windows, feature = "windows_live")))]
            {
                return emit_probe_abstain(
                    json,
                    query,
                    "none",
                    "windows_live_unavailable_without_simulate",
                    None,
                );
            }
        }
    };

    let registry = build_semantic_registry(now_ms);
    let matches = probe_semantic_matches(&registry, query, now_ms, DEMO_EPOCH, DEMO_APP_VERSION);
    let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;

    if json {
        let matches_json = matches
            .iter()
            .map(format_match_json)
            .collect::<Vec<_>>()
            .join(",");
        println!(
            "{{\"command\":\"probe\",\"ok\":true,\"query\":\"{}\",\"matches\":[{matches_json}],\"match_count\":{},\"backend\":\"{backend}\",\"task_success\":true,\"action_latency_ms\":{elapsed_ms:.3},\"dirty_rect_hit\":{dirty_rect_hit},\"dirty_tiles_count\":{dirty_tiles_count},\"preempted\":false,\"abstained\":false,\"simulated\":{simulated}}}",
            json_escape(query),
            matches.len(),
        );
    } else {
        println!(
            "probe: ok backend={backend} simulated={simulated} query={query:?} match_count={} dirty_rect_hit={dirty_rect_hit} dirty_tiles_count={dirty_tiles_count} latency_ms={elapsed_ms:.3}",
            matches.len()
        );
    }
    ExitCode::SUCCESS
}

fn cmd_operator(json: bool, owned_window_demo: bool, kill_switch_path: &Path) -> ExitCode {
    if !owned_window_demo {
        if json {
            println!(
                "{{\"command\":\"operator\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"missing --owned-window-demo\"}}"
            );
        } else {
            eprintln!("operator: missing --owned-window-demo");
        }
        return ExitCode::from(2);
    }

    if is_kill_switch_engaged(kill_switch_path) {
        let path_str = kill_switch_path.to_string_lossy();
        if json {
            println!(
                "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"kill_switch_engaged\",\"kill_switch_path\":\"{}\"}}",
                json_escape(&path_str)
            );
        } else {
            eprintln!("operator: abstained (kill_switch_engaged at {path_str})");
        }
        return ExitCode::from(2);
    }

    #[cfg(all(windows, feature = "windows_live"))]
    {
        win_live::run_operator_demo(json, kill_switch_path)
    }
    #[cfg(not(all(windows, feature = "windows_live")))]
    {
        if json {
            println!(
                "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"dirty_rect_hit\":false,\"preempted\":false,\"abstained\":true,\"reason\":\"windows_live feature not compiled\"}}"
            );
        } else {
            eprintln!("operator: windows_live feature not compiled");
        }
        ExitCode::from(2)
    }
}

fn cmd_kill_switch(json: bool, action: KillSwitchAction, path: &Path) -> ExitCode {
    let action_name = match action {
        KillSwitchAction::Status => "status",
        KillSwitchAction::Engage => "engage",
        KillSwitchAction::Clear => "clear",
    };

    let result = match action {
        KillSwitchAction::Status => Ok(path.exists()),
        KillSwitchAction::Engage => engage_kill_switch(path).map(|()| true),
        KillSwitchAction::Clear => clear_kill_switch(path).map(|()| false),
    };

    let path_str = path.to_string_lossy();
    match result {
        Ok(engaged) => {
            if json {
                println!(
                    "{{\"command\":\"kill-switch\",\"action\":\"{action_name}\",\"path\":\"{}\",\"engaged\":{engaged},\"ok\":true}}",
                    json_escape(&path_str)
                );
            } else {
                println!("kill-switch {action_name}: path={path_str} engaged={engaged}");
            }
            ExitCode::SUCCESS
        }
        Err(err) => {
            let reason = err.to_string();
            if json {
                println!(
                    "{{\"command\":\"kill-switch\",\"action\":\"{action_name}\",\"path\":\"{}\",\"engaged\":{},\"ok\":false,\"reason\":\"{}\"}}",
                    json_escape(&path_str),
                    path.exists(),
                    json_escape(&reason)
                );
            } else {
                eprintln!("kill-switch {action_name} failed: {reason}");
            }
            ExitCode::from(2)
        }
    }
}

fn env_kill_switch_active() -> bool {
    match env::var(KILL_SWITCH_ENV_VAR) {
        Ok(val) => matches!(val.as_str(), "1" | "true" | "TRUE"),
        Err(_) => false,
    }
}

fn is_kill_switch_engaged(path: &Path) -> bool {
    path.exists() || env_kill_switch_active()
}

fn engage_kill_switch(path: &Path) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent)?;
        }
    }
    let tmp_name = format!(
        ".{}.tmp.{}",
        path.file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("ghost_hands_kill_switch"),
        std::process::id()
    );
    let tmp_path = match path.parent() {
        Some(parent) if !parent.as_os_str().is_empty() => parent.join(tmp_name),
        _ => PathBuf::from(tmp_name),
    };
    fs::write(&tmp_path, b"engaged\n")?;
    if let Err(err) = fs::rename(&tmp_path, path) {
        let _ = fs::remove_file(&tmp_path);
        return Err(err);
    }
    Ok(())
}

fn clear_kill_switch(path: &Path) -> std::io::Result<()> {
    match fs::remove_file(path) {
        Ok(()) => Ok(()),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(err) => Err(err),
    }
}

#[cfg(any(test, all(windows, feature = "windows_live")))]
fn bgra_to_rgba(bgra: &[u8]) -> Vec<u8> {
    let mut rgba = Vec::with_capacity(bgra.len());
    for px in bgra.chunks_exact(4) {
        rgba.push(px[2]); // R
        rgba.push(px[1]); // G
        rgba.push(px[0]); // B
        rgba.push(px[3]); // A
    }
    rgba
}

fn make_snapshot(
    width: u32,
    height: u32,
    pixels_rgba: Vec<u8>,
    scope: &str,
    surface_revision: u64,
) -> SurfaceSnapshot {
    SurfaceSnapshot {
        session_id: 1,
        permitted_scope: scope.to_string(),
        display_topology_gen: 1,
        window_lifetime_id: 1,
        surface_revision,
        transform: Transform2D {
            origin_x: 0,
            origin_y: 0,
            scale_dpi: 1000,
            rotation_quarter_turns: 0,
        },
        binding_id: 1,
        record_revision: surface_revision,
        captured_at_us: now_epoch_ms().saturating_mul(1000),
        freshness_ttl_us: 60_000_000,
        move_rects: Vec::new(),
        dirty_rects: Vec::new(),
        width,
        height,
        pixels_rgba,
        invalidation_causes: Vec::new(),
    }
}

fn index_fixture_frame(tile_index: &mut DirtyTileIndex) -> (&'static str, bool, usize) {
    let width = 128u32;
    let height = 96u32;
    let mut pixels = vec![0u8; (width as usize) * (height as usize) * 4];
    for chunk in pixels.chunks_exact_mut(4) {
        chunk[0] = 32;
        chunk[1] = 96;
        chunk[2] = 180;
        chunk[3] = 255;
    }
    let snap = make_snapshot(width, height, pixels, "fixture:probe", 1);
    match tile_index.index_snapshot(&snap) {
        Ok(summary) => (
            "perception_fixture",
            !summary.dirty_tiles.is_empty(),
            summary.dirty_tiles.len(),
        ),
        Err(_) => ("perception_fixture", false, 0),
    }
}

const KNOWN_TARGETS: &[(&str, &str, Rect, LayoutAnchor, u64)] = &[
    (
        "Submit",
        "button",
        Rect {
            x: 16,
            y: 16,
            width: 88,
            height: 32,
        },
        LayoutAnchor {
            x_milli: 50,
            y_milli: 67,
            width_milli: 275,
            height_milli: 133,
        },
        0x1001,
    ),
    (
        "Cancel",
        "button",
        Rect {
            x: 112,
            y: 16,
            width: 88,
            height: 32,
        },
        LayoutAnchor {
            x_milli: 350,
            y_milli: 67,
            width_milli: 275,
            height_milli: 133,
        },
        0x1002,
    ),
    (
        "OK",
        "button",
        Rect {
            x: 208,
            y: 16,
            width: 64,
            height: 32,
        },
        LayoutAnchor {
            x_milli: 650,
            y_milli: 67,
            width_milli: 200,
            height_milli: 133,
        },
        0x1003,
    ),
    (
        "Apply",
        "button",
        Rect {
            x: 16,
            y: 64,
            width: 88,
            height: 32,
        },
        LayoutAnchor {
            x_milli: 50,
            y_milli: 267,
            width_milli: 275,
            height_milli: 133,
        },
        0x1004,
    ),
    (
        "Owned Demo Canvas",
        "canvas",
        Rect {
            x: 0,
            y: 0,
            width: 320,
            height: 240,
        },
        LayoutAnchor {
            x_milli: 0,
            y_milli: 0,
            width_milli: 1000,
            height_milli: 1000,
        },
        0x2001,
    ),
    (
        "Owned Demo Button",
        "button",
        Rect {
            x: 100,
            y: 96,
            width: 120,
            height: 48,
        },
        LayoutAnchor {
            x_milli: 312,
            y_milli: 400,
            width_milli: 375,
            height_milli: 200,
        },
        0x2002,
    ),
];

fn build_semantic_registry(now_ms: u64) -> SemanticTargetRegistry {
    let registry = SemanticTargetRegistry::new();
    for &(label, role, rect, anchor, fp) in KNOWN_TARGETS {
        let key = SemanticTargetKey {
            app_id: DEMO_APP_ID.to_string(),
            role: role.to_string(),
            name_hash: SemanticTargetKey::hash_name(label),
            layout_anchor: anchor,
            visual_fingerprint: fp,
        };
        registry.upsert(SemanticTargetEntry {
            key,
            rect,
            confidence_milli: 950,
            app_version: DEMO_APP_VERSION,
            snapshot_epoch: DEMO_EPOCH,
            inserted_at_ms: now_ms,
            ttl_ms: DEMO_TTL_MS,
            label: Some(label.to_string()),
        });
    }
    registry
}

fn probe_semantic_matches(
    registry: &SemanticTargetRegistry,
    query: &str,
    now_ms: u64,
    epoch: u64,
    app_version: u64,
) -> Vec<SemanticTargetEntry> {
    let query_lower = query.to_ascii_lowercase();
    let query_hash = SemanticTargetKey::hash_name(query);
    let mut matches = Vec::new();
    for &(label, role, _rect, anchor, fp) in KNOWN_TARGETS {
        let key = SemanticTargetKey {
            app_id: DEMO_APP_ID.to_string(),
            role: role.to_string(),
            name_hash: SemanticTargetKey::hash_name(label),
            layout_anchor: anchor,
            visual_fingerprint: fp,
        };
        let is_exact = key.name_hash == query_hash;
        let is_substr = !query_lower.is_empty() && label.to_ascii_lowercase().contains(&query_lower);
        if is_exact || is_substr {
            if let Some(entry) = registry.lookup(&key, now_ms, epoch, app_version) {
                matches.push(entry);
            }
        }
    }
    matches
}

fn format_match_json(entry: &SemanticTargetEntry) -> String {
    let label = entry.label.as_deref().unwrap_or("");
    format!(
        "{{\"label\":\"{}\",\"role\":\"{}\",\"name_hash\":\"0x{:016x}\",\"rect\":{{\"x\":{},\"y\":{},\"width\":{},\"height\":{}}},\"confidence_milli\":{}}}",
        json_escape(label),
        json_escape(&entry.key.role),
        entry.key.name_hash,
        entry.rect.x,
        entry.rect.y,
        entry.rect.width,
        entry.rect.height,
        entry.confidence_milli,
    )
}

#[cfg(all(windows, feature = "windows_live"))]
fn display_status_str(status: DisplayStatus) -> &'static str {
    match status {
        DisplayStatus::Active => "active",
        DisplayStatus::Unconfirmed => "unconfirmed",
        DisplayStatus::Dead => "dead",
    }
}

#[cfg(all(windows, feature = "windows_live"))]
fn format_monitor_json(m: &MonitorInfo) -> String {
    format!(
        "{{\"id\":\"{}\",\"label\":\"{}\",\"is_internal\":{},\"rect\":{{\"left\":{},\"top\":{},\"right\":{},\"bottom\":{}}},\"dpi\":{},\"status\":\"{}\"}}",
        json_escape(&m.id),
        json_escape(&m.label),
        m.is_internal,
        m.rect.left,
        m.rect.top,
        m.rect.right,
        m.rect.bottom,
        m.dpi,
        display_status_str(m.status),
    )
}

fn now_epoch_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

/// RFC-8259 JSON string escaper (output has no surrounding quotes and no raw newlines).
fn json_escape(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for ch in input.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out
}

#[cfg(all(windows, feature = "windows_live"))]
mod win_live {
    use std::path::Path;
    use std::process::ExitCode;
    use std::sync::atomic::{AtomicU32, AtomicU64, Ordering};
    use std::sync::Arc;
    use std::thread;
    use std::time::{Duration, Instant};

    use windows::core::PCWSTR;
    use windows::Win32::Foundation::{COLORREF, HWND, LPARAM, LRESULT, RECT, WPARAM};
    use windows::Win32::Graphics::Gdi::{
        BeginPaint, CreateSolidBrush, DeleteObject, EndPaint, FillRect, InvalidateRect,
        UpdateWindow, HBRUSH, HDC, PAINTSTRUCT,
    };
    use windows::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GetClientRect,
        GetWindowLongPtrW, PeekMessageW, PostMessageW, RegisterClassW, SetWindowLongPtrW,
        ShowWindow, TranslateMessage, UnregisterClassW, CW_USEDEFAULT, GWLP_USERDATA, MSG,
        PM_REMOVE, SW_SHOWNOACTIVATE, WM_CHAR, WM_ERASEBKGND, WM_KEYDOWN, WM_KEYUP,
        WM_LBUTTONDOWN, WM_LBUTTONUP, WM_PAINT, WNDCLASSW, WS_OVERLAPPEDWINDOW,
    };

    use fractalpus_ghost_hands::perception::dirty_tiles::DirtyTileIndex;
    use fractalpus_ghost_hands::platform::dxgi_win::{CaptureBackendKind, WinDxgiDuplicationSource};
    use fractalpus_ghost_hands::platform::interrupt_win::{WinHumanInterruptSource, WinInterruptConfig};
    use fractalpus_ghost_hands::platform::HumanInterruptSource;
    use fractalpus_ghost_hands::seat::arbiter::SeatArbiter;
    use fractalpus_ghost_hands::seat::types::{
        FixtureScope, GestureKind, InterruptEvent, Observation, Proposal,
    };

    use super::{
        bgra_to_rgba, build_semantic_registry, json_escape, make_snapshot, now_epoch_ms,
        probe_semantic_matches, HwndArg, DEMO_APP_VERSION, DEMO_EPOCH, OPERATOR_LEASE_TTL_MS,
        TILE_SIZE,
    };

    static CLASS_COUNTER: AtomicU64 = AtomicU64::new(1);

    const COLOR_BLUE: u32 = rgb_to_colorref(32, 96, 180);
    const COLOR_ORANGE: u32 = rgb_to_colorref(220, 80, 40);
    const COLOR_GREEN: u32 = rgb_to_colorref(40, 180, 96);
    const COLOR_PURPLE: u32 = rgb_to_colorref(150, 60, 200);
    const COLOR_TEAL: u32 = rgb_to_colorref(30, 165, 175);

    const fn rgb_to_colorref(r: u8, g: u8, b: u8) -> u32 {
        (r as u32) | ((g as u32) << 8) | ((b as u32) << 16)
    }

    struct WindowState {
        colorref: AtomicU32,
        clicks: AtomicU32,
        keys: AtomicU32,
    }

    struct OwnedDemoWindow {
        hwnd: HWND,
        class_name_w: Vec<u16>,
        state: Arc<WindowState>,
    }

    impl OwnedDemoWindow {
        fn create(initial_color: u32, title: &str) -> Result<Self, String> {
            let seq = CLASS_COUNTER.fetch_add(1, Ordering::Relaxed);
            let class_name = format!("FractalpusCulDemo_{}_{}", std::process::id(), seq);
            let class_name_w: Vec<u16> = class_name.encode_utf16().chain(Some(0)).collect();
            let title_w: Vec<u16> = title.encode_utf16().chain(Some(0)).collect();

            let hinstance = unsafe { GetModuleHandleW(None) }
                .map_err(|e| format!("GetModuleHandleW failed: {e}"))?;

            let wc = WNDCLASSW {
                lpfnWndProc: Some(demo_wnd_proc),
                hInstance: hinstance.into(),
                lpszClassName: PCWSTR(class_name_w.as_ptr()),
                ..Default::default()
            };

            let atom = unsafe { RegisterClassW(&wc) };
            if atom == 0 {
                return Err("RegisterClassW failed".to_string());
            }

            let hwnd = unsafe {
                CreateWindowExW(
                    Default::default(),
                    PCWSTR(class_name_w.as_ptr()),
                    PCWSTR(title_w.as_ptr()),
                    WS_OVERLAPPEDWINDOW,
                    CW_USEDEFAULT,
                    CW_USEDEFAULT,
                    320,
                    240,
                    None,
                    None,
                    hinstance,
                    None,
                )
            }
            .map_err(|e| {
                unsafe {
                    let _ = UnregisterClassW(PCWSTR(class_name_w.as_ptr()), hinstance);
                }
                format!("CreateWindowExW failed: {e}")
            })?;

            let state = Arc::new(WindowState {
                colorref: AtomicU32::new(initial_color),
                clicks: AtomicU32::new(0),
                keys: AtomicU32::new(0),
            });

            let state_ptr = Arc::into_raw(Arc::clone(&state)) as isize;
            unsafe {
                SetWindowLongPtrW(hwnd, GWLP_USERDATA, state_ptr);
                let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
                let _ = UpdateWindow(hwnd);
            }
            pump_messages();

            Ok(Self {
                hwnd,
                class_name_w,
                state,
            })
        }

        fn hwnd_isize(&self) -> isize {
            self.hwnd.0 as isize
        }

        fn set_color_and_repaint(&self, colorref: u32) {
            self.state.colorref.store(colorref, Ordering::SeqCst);
            unsafe {
                let _ = InvalidateRect(self.hwnd, None, true);
                let _ = UpdateWindow(self.hwnd);
            }
            pump_messages();
        }

        fn client_center(&self) -> (i32, i32) {
            let mut rect = RECT::default();
            if unsafe { GetClientRect(self.hwnd, &mut rect).is_ok() } {
                let w = (rect.right - rect.left).max(1);
                let h = (rect.bottom - rect.top).max(1);
                (w / 2, h / 2)
            } else {
                (80, 60)
            }
        }

        fn check_preemption_and_lease(
            interrupt: &mut WinHumanInterruptSource,
            arbiter: &mut SeatArbiter,
            lease_expires_us: u64,
        ) -> Result<(), (bool, &'static str)> {
            let now_us = now_epoch_ms().saturating_mul(1000);
            if now_us >= lease_expires_us {
                arbiter.interrupt(InterruptEvent::Cancel);
                return Err((false, "lease_expired"));
            }
            if let Some(sample) = interrupt.poll_interrupt() {
                if interrupt.should_revoke_generation(&sample) {
                    let event = if sample.takeover_detected {
                        InterruptEvent::HumanTakeover
                    } else {
                        InterruptEvent::Cancel
                    };
                    arbiter.interrupt(event);
                    let reason = if sample.takeover_detected {
                        "human_takeover_detected"
                    } else {
                        "interrupt_revoked_generation"
                    };
                    return Err((true, reason));
                }
            }
            Ok(())
        }

        fn post_click_and_key(
            &self,
            interrupt: &mut WinHumanInterruptSource,
            arbiter: &mut SeatArbiter,
            lease_expires_us: u64,
        ) -> Result<(), (bool, String)> {
            Self::check_preemption_and_lease(interrupt, arbiter, lease_expires_us)
                .map_err(|(p, r)| (p, r.to_string()))?;
            let (cx, cy) = self.client_center();
            let lparam = LPARAM((((cy as u16) as isize) << 16) | ((cx as u16) as isize));
            unsafe {
                PostMessageW(self.hwnd, WM_LBUTTONDOWN, WPARAM(1), lparam)
                    .map_err(|e| (false, format!("PostMessageW WM_LBUTTONDOWN failed: {e}")))?;
                PostMessageW(self.hwnd, WM_LBUTTONUP, WPARAM(0), lparam)
                    .map_err(|e| (false, format!("PostMessageW WM_LBUTTONUP failed: {e}")))?;
            }
            Self::check_preemption_and_lease(interrupt, arbiter, lease_expires_us)
                .map_err(|(p, r)| (p, r.to_string()))?;
            unsafe {
                PostMessageW(self.hwnd, WM_KEYDOWN, WPARAM(0x41), LPARAM(0))
                    .map_err(|e| (false, format!("PostMessageW WM_KEYDOWN failed: {e}")))?;
                PostMessageW(self.hwnd, WM_CHAR, WPARAM('A' as usize), LPARAM(0))
                    .map_err(|e| (false, format!("PostMessageW WM_CHAR failed: {e}")))?;
                PostMessageW(self.hwnd, WM_KEYUP, WPARAM(0x41), LPARAM(0))
                    .map_err(|e| (false, format!("PostMessageW WM_KEYUP failed: {e}")))?;
            }
            pump_messages();
            thread::sleep(Duration::from_millis(20));
            pump_messages();
            unsafe {
                let _ = InvalidateRect(self.hwnd, None, true);
                let _ = UpdateWindow(self.hwnd);
            }
            pump_messages();
            Ok(())
        }

        fn clicks(&self) -> u32 {
            self.state.clicks.load(Ordering::SeqCst)
        }

        fn keys(&self) -> u32 {
            self.state.keys.load(Ordering::SeqCst)
        }
    }

    impl Drop for OwnedDemoWindow {
        fn drop(&mut self) {
            unsafe {
                let ptr = SetWindowLongPtrW(self.hwnd, GWLP_USERDATA, 0);
                let _ = DestroyWindow(self.hwnd);
                if ptr != 0 {
                    let _ = Arc::from_raw(ptr as *const WindowState);
                }
                if let Ok(hinstance) = GetModuleHandleW(None) {
                    let _ = UnregisterClassW(PCWSTR(self.class_name_w.as_ptr()), hinstance);
                }
            }
        }
    }

    fn cycle_color(clicks: u32, keys: u32) -> u32 {
        match (clicks.wrapping_add(keys)) % 4 {
            0 => COLOR_ORANGE,
            1 => COLOR_GREEN,
            2 => COLOR_PURPLE,
            _ => COLOR_TEAL,
        }
    }

    unsafe extern "system" fn demo_wnd_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        let state_ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *const WindowState;
        match msg {
            WM_ERASEBKGND => LRESULT(1),
            WM_PAINT => {
                let mut ps = PAINTSTRUCT::default();
                let hdc: HDC = BeginPaint(hwnd, &mut ps);
                if !hdc.0.is_null() {
                    let mut rect = RECT::default();
                    if GetClientRect(hwnd, &mut rect).is_err() {
                        rect = ps.rcPaint;
                    }
                    let color = if !state_ptr.is_null() {
                        (*state_ptr).colorref.load(Ordering::SeqCst)
                    } else {
                        COLOR_BLUE
                    };
                    let brush: HBRUSH = CreateSolidBrush(COLORREF(color));
                    if !brush.0.is_null() {
                        FillRect(hdc, &rect, brush);
                        let _ = DeleteObject(brush);
                    }
                }
                let _ = EndPaint(hwnd, &ps);
                LRESULT(0)
            }
            WM_LBUTTONDOWN => {
                if !state_ptr.is_null() {
                    let state = &*state_ptr;
                    let c = state.clicks.fetch_add(1, Ordering::SeqCst) + 1;
                    let k = state.keys.load(Ordering::SeqCst);
                    state.colorref.store(cycle_color(c, k), Ordering::SeqCst);
                    let _ = InvalidateRect(hwnd, None, true);
                }
                LRESULT(0)
            }
            WM_LBUTTONUP | WM_CHAR | WM_KEYUP => LRESULT(0),
            WM_KEYDOWN => {
                if !state_ptr.is_null() {
                    let state = &*state_ptr;
                    let k = state.keys.fetch_add(1, Ordering::SeqCst) + 1;
                    let c = state.clicks.load(Ordering::SeqCst);
                    state.colorref.store(cycle_color(c, k), Ordering::SeqCst);
                    let _ = InvalidateRect(hwnd, None, true);
                }
                LRESULT(0)
            }
            _ => DefWindowProcW(hwnd, msg, wparam, lparam),
        }
    }

    fn pump_messages() {
        let mut msg = MSG::default();
        while unsafe { PeekMessageW(&mut msg, None, 0, 0, PM_REMOVE).as_bool() } {
            unsafe {
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }
    }

    fn backend_kind_str(kind: CaptureBackendKind) -> &'static str {
        kind.as_str()
    }

    pub fn capture_owned_demo_once(tile_index: &mut DirtyTileIndex) -> Result<(bool, usize), String> {
        let win = OwnedDemoWindow::create(COLOR_BLUE, "Fractalpus CUL Probe Demo")?;
        let mut source = WinDxgiDuplicationSource::new_for_hwnd("owned-demo", win.hwnd_isize(), 1)
            .map_err(|e| e.to_string())?;
        let frame = source.capture_pixels().map_err(|e| e.to_string())?;
        let rgba = bgra_to_rgba(&frame.bgra_pixels);
        let snap = make_snapshot(frame.frame.width, frame.frame.height, rgba, "owned-demo", 1);
        let summary = tile_index.index_snapshot(&snap).map_err(|e| e.to_string())?;
        Ok((!summary.dirty_tiles.is_empty(), summary.dirty_tiles.len()))
    }

    pub fn run_capture(json: bool, hwnd: HwndArg) -> ExitCode {
        let start = Instant::now();
        match hwnd {
            HwndArg::OwnedDemo => {
                let win = match OwnedDemoWindow::create(COLOR_BLUE, "Fractalpus CUL Capture Demo") {
                    Ok(w) => w,
                    Err(err) => {
                        return emit_capture_error(json, "owned-demo", &err);
                    }
                };
                let mut source = match WinDxgiDuplicationSource::new_for_hwnd(
                    "owned-demo",
                    win.hwnd_isize(),
                    1,
                ) {
                    Ok(s) => s,
                    Err(err) => {
                        return emit_capture_error(json, "owned-demo", &err.to_string());
                    }
                };
                let mut tile_index = match DirtyTileIndex::new(TILE_SIZE) {
                    Ok(t) => t,
                    Err(err) => {
                        return emit_capture_error(json, "owned-demo", &err.to_string());
                    }
                };

                let before = match source.capture_pixels() {
                    Ok(f) => f,
                    Err(err) => {
                        return emit_capture_error(json, "owned-demo", &err.to_string());
                    }
                };
                let before_rgba = bgra_to_rgba(&before.bgra_pixels);
                let before_snap = make_snapshot(
                    before.frame.width,
                    before.frame.height,
                    before_rgba,
                    "owned-demo",
                    1,
                );
                if let Err(err) = tile_index.index_snapshot(&before_snap) {
                    return emit_capture_error(json, "owned-demo", &err.to_string());
                }

                win.set_color_and_repaint(COLOR_ORANGE);
                thread::sleep(Duration::from_millis(20));
                pump_messages();

                let after = match source.capture_pixels() {
                    Ok(f) => f,
                    Err(err) => {
                        return emit_capture_error(json, "owned-demo", &err.to_string());
                    }
                };
                let after_rgba = bgra_to_rgba(&after.bgra_pixels);
                let after_snap = make_snapshot(
                    after.frame.width,
                    after.frame.height,
                    after_rgba,
                    "owned-demo",
                    2,
                );
                let after_summary = match tile_index.index_snapshot(&after_snap) {
                    Ok(s) => s,
                    Err(err) => {
                        return emit_capture_error(json, "owned-demo", &err.to_string());
                    }
                };

                let dirty_tiles_count = after_summary.dirty_tiles.len();
                let total_tiles = after_summary.total_tiles;
                let dirty_rect_hit = dirty_tiles_count > 0;
                let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
                let backend = backend_kind_str(after.backend);
                let ok = dirty_rect_hit;
                let abstained = !dirty_rect_hit;

                if json {
                    println!(
                        "{{\"command\":\"capture\",\"mode\":\"owned-demo\",\"ok\":{ok},\"backend\":\"{backend}\",\"width\":{},\"height\":{},\"pixel_hash_before\":\"0x{:016x}\",\"pixel_hash_after\":\"0x{:016x}\",\"dirty_tiles_count\":{dirty_tiles_count},\"total_tiles\":{total_tiles},\"dirty_rect_hit\":{dirty_rect_hit},\"action_latency_ms\":{elapsed_ms:.3},\"task_success\":{ok},\"preempted\":false,\"abstained\":{abstained}}}",
                        after.frame.width,
                        after.frame.height,
                        before.pixel_hash,
                        after.pixel_hash,
                    );
                } else {
                    println!(
                        "capture owned-demo: ok={ok} backend={backend} {}x{} dirty={dirty_tiles_count}/{total_tiles} latency_ms={elapsed_ms:.3}",
                        after.frame.width, after.frame.height
                    );
                }
                if ok {
                    ExitCode::SUCCESS
                } else {
                    ExitCode::from(1)
                }
            }
            HwndArg::Numeric(hwnd_val) => {
                let mut source = match WinDxgiDuplicationSource::new_for_hwnd(
                    format!("hwnd:{hwnd_val}"),
                    hwnd_val,
                    1,
                ) {
                    Ok(s) => s,
                    Err(err) => {
                        return emit_capture_error(json, "hwnd", &err.to_string());
                    }
                };
                let frame = match source.capture_pixels() {
                    Ok(f) => f,
                    Err(err) => {
                        return emit_capture_error(json, "hwnd", &err.to_string());
                    }
                };
                let mut tile_index = match DirtyTileIndex::new(TILE_SIZE) {
                    Ok(t) => t,
                    Err(err) => {
                        return emit_capture_error(json, "hwnd", &err.to_string());
                    }
                };
                let rgba = bgra_to_rgba(&frame.bgra_pixels);
                let snap = make_snapshot(
                    frame.frame.width,
                    frame.frame.height,
                    rgba,
                    &format!("hwnd:{hwnd_val}"),
                    1,
                );
                let summary = match tile_index.index_snapshot(&snap) {
                    Ok(s) => s,
                    Err(err) => {
                        return emit_capture_error(json, "hwnd", &err.to_string());
                    }
                };
                let dirty_tiles_count = summary.dirty_tiles.len();
                let dirty_rect_hit = dirty_tiles_count > 0;
                let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
                let backend = backend_kind_str(frame.backend);

                if json {
                    println!(
                        "{{\"command\":\"capture\",\"mode\":\"hwnd\",\"hwnd\":{hwnd_val},\"ok\":true,\"backend\":\"{backend}\",\"width\":{},\"height\":{},\"pixel_hash\":\"0x{:016x}\",\"dirty_tiles_count\":{dirty_tiles_count},\"total_tiles\":{},\"dirty_rect_hit\":{dirty_rect_hit},\"action_latency_ms\":{elapsed_ms:.3},\"task_success\":true,\"preempted\":false,\"abstained\":false}}",
                        frame.frame.width,
                        frame.frame.height,
                        frame.pixel_hash,
                        summary.total_tiles,
                    );
                } else {
                    println!(
                        "capture hwnd={hwnd_val}: ok backend={backend} {}x{} hash=0x{:016x} dirty={dirty_tiles_count}/{} latency_ms={elapsed_ms:.3}",
                        frame.frame.width, frame.frame.height, frame.pixel_hash, summary.total_tiles
                    );
                }
                ExitCode::SUCCESS
            }
        }
    }

    fn emit_capture_error(json: bool, mode: &str, reason: &str) -> ExitCode {
        if json {
            println!(
                "{{\"command\":\"capture\",\"mode\":\"{mode}\",\"ok\":false,\"task_success\":false,\"dirty_rect_hit\":false,\"preempted\":false,\"abstained\":true,\"reason\":\"{}\"}}",
                json_escape(reason)
            );
        } else {
            eprintln!("capture {mode}: failed: {reason}");
        }
        ExitCode::from(2)
    }

    pub fn run_operator_demo(json: bool, kill_switch_path: &Path) -> ExitCode {
        let start = Instant::now();
        let mut interrupt = WinHumanInterruptSource::new(WinInterruptConfig {
            kill_switch_path: Some(kill_switch_path.to_path_buf()),
            env_kill_var: Some(super::KILL_SWITCH_ENV_VAR.to_string()),
            monitor_last_input: true,
        });
        if interrupt.is_kill_switch_active() {
            let path_str = kill_switch_path.to_string_lossy();
            if json {
                println!(
                    "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"kill_switch_engaged\",\"kill_switch_path\":\"{}\"}}",
                    json_escape(&path_str)
                );
            } else {
                eprintln!("operator: kill_switch_engaged at {path_str}");
            }
            return ExitCode::from(2);
        }

        let win = match OwnedDemoWindow::create(COLOR_BLUE, "Fractalpus CUL Operator Demo") {
            Ok(w) => w,
            Err(err) => {
                if json {
                    println!(
                        "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"{}\"}}",
                        json_escape(&err)
                    );
                } else {
                    eprintln!("operator: create window failed: {err}");
                }
                return ExitCode::from(2);
            }
        };

        let mut source = match WinDxgiDuplicationSource::new_for_hwnd(
            "owned-window-demo",
            win.hwnd_isize(),
            1,
        ) {
            Ok(s) => s,
            Err(err) => {
                if json {
                    println!(
                        "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"{}\"}}",
                        json_escape(&err.to_string())
                    );
                } else {
                    eprintln!("operator: capture init failed: {err}");
                }
                return ExitCode::from(2);
            }
        };

        let mut tile_index = match DirtyTileIndex::new(TILE_SIZE) {
            Ok(t) => t,
            Err(err) => {
                if json {
                    println!(
                        "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"{}\"}}",
                        json_escape(&err.to_string())
                    );
                } else {
                    eprintln!("operator: tile index init failed: {err}");
                }
                return ExitCode::from(2);
            }
        };

        let before = match source.capture_pixels() {
            Ok(f) => f,
            Err(err) => {
                if json {
                    println!(
                        "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"{}\"}}",
                        json_escape(&err.to_string())
                    );
                } else {
                    eprintln!("operator: before capture failed: {err}");
                }
                return ExitCode::from(2);
            }
        };
        let before_snap = make_snapshot(
            before.frame.width,
            before.frame.height,
            bgra_to_rgba(&before.bgra_pixels),
            "owned-window-demo",
            1,
        );
        if let Err(err) = tile_index.index_snapshot(&before_snap) {
            if json {
                println!(
                    "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"{}\"}}",
                    json_escape(&err.to_string())
                );
            } else {
                eprintln!("operator: before tile index failed: {err}");
            }
            return ExitCode::from(2);
        }

        // Semantic probe check before dispatching scoped PostMessageW input.
        let now_ms = now_epoch_ms();
        let registry = build_semantic_registry(now_ms);
        let probe_hits = probe_semantic_matches(
            &registry,
            "Owned Demo Button",
            now_ms,
            DEMO_EPOCH,
            DEMO_APP_VERSION,
        );
        if probe_hits.is_empty() {
            if json {
                println!(
                    "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"semantic_target_missing\"}}"
                );
            } else {
                eprintln!("operator: semantic target missing");
            }
            return ExitCode::from(2);
        }

        // Acquire a bounded lease and verify human-takeover / preemption checks before dispatch.
        let lease_start_us = now_epoch_ms().saturating_mul(1000);
        let lease_expires_us = lease_start_us.saturating_add(OPERATOR_LEASE_TTL_MS.saturating_mul(1000));
        let mut arbiter = SeatArbiter::new(0);
        let scope = FixtureScope {
            run_id: format!("ghost-hands-cli_demo_{}", std::process::id()),
            process_id: std::process::id(),
            window_incarnation: 1,
            permitted_regions: vec![(
                "owned-window-demo".to_string(),
                0,
                0,
                before.frame.width,
                before.frame.height,
            )],
            permitted_operations: vec![GestureKind::Click],
            expires_at_us: lease_expires_us,
            opted_in: true,
        };
        if let Err(reason) = arbiter.opt_in(scope, lease_start_us) {
            if json {
                println!(
                    "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"lease_opt_in_failed:{reason:?}\"}}"
                );
            } else {
                eprintln!("operator: lease opt-in failed: {reason:?}");
            }
            return ExitCode::from(2);
        }
        arbiter.record_observation(&Observation {
            surface_id: "owned-window-demo".to_string(),
            scene_id: "owned-window-demo".to_string(),
            record_id: "owned-demo-button".to_string(),
            revision: 1,
            window_incarnation: 1,
            observed_at_us: lease_start_us,
            seat_generation: arbiter.generation(),
            view_size: (before.frame.width, before.frame.height),
            obscured: false,
        });
        let proposal = Proposal {
            deadline_us: lease_expires_us,
            seat_generation: arbiter.generation(),
            grant_id: format!("grant_{}", std::process::id()),
            scene_id: "owned-window-demo".to_string(),
            record_id: "owned-demo-button".to_string(),
            revision: 1,
            effect_id: "owned-demo-click-key".to_string(),
            agent_id: "ghost-hands-cli".to_string(),
            task_id: "owned-window-demo".to_string(),
            surface_id: "owned-window-demo".to_string(),
            gesture_kind: GestureKind::Click,
            release_during_wait: false,
            window_incarnation: 1,
        };
        if let Err(reason) = arbiter.try_acquire(&proposal, lease_start_us, 1) {
            if json {
                println!(
                    "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"lease_acquire_failed:{reason:?}\"}}"
                );
            } else {
                eprintln!("operator: lease acquire failed: {reason:?}");
            }
            return ExitCode::from(2);
        }

        // Re-check lease TTL, kill-switch, and human takeover right before dispatch.
        if let Err((preempted, reason)) =
            OwnedDemoWindow::check_preemption_and_lease(&mut interrupt, &mut arbiter, lease_expires_us)
        {
            if json {
                println!(
                    "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":{preempted},\"reason\":\"{}\"}}",
                    json_escape(reason)
                );
            } else {
                eprintln!("operator: aborted before dispatch ({reason})");
            }
            return ExitCode::from(2);
        }

        if let Err((preempted, err)) =
            win.post_click_and_key(&mut interrupt, &mut arbiter, lease_expires_us)
        {
            if json {
                println!(
                    "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":{preempted},\"reason\":\"{}\"}}",
                    json_escape(&err)
                );
            } else {
                eprintln!("operator: post_click_and_key failed: {err}");
            }
            return ExitCode::from(2);
        }

        let after = match source.capture_pixels() {
            Ok(f) => f,
            Err(err) => {
                if json {
                    println!(
                        "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"{}\"}}",
                        json_escape(&err.to_string())
                    );
                } else {
                    eprintln!("operator: after capture failed: {err}");
                }
                return ExitCode::from(2);
            }
        };
        let after_snap = make_snapshot(
            after.frame.width,
            after.frame.height,
            bgra_to_rgba(&after.bgra_pixels),
            "owned-window-demo",
            2,
        );
        let after_summary = match tile_index.index_snapshot(&after_snap) {
            Ok(s) => s,
            Err(err) => {
                if json {
                    println!(
                        "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"{}\"}}",
                        json_escape(&err.to_string())
                    );
                } else {
                    eprintln!("operator: after tile index failed: {err}");
                }
                return ExitCode::from(2);
            }
        };

        let wndproc_clicks = win.clicks();
        let wndproc_keys = win.keys();
        let dirty_tiles_count = after_summary.dirty_tiles.len();
        let total_tiles = after_summary.total_tiles;
        let dirty_rect_hit = dirty_tiles_count > 0;
        let task_success = wndproc_clicks >= 1 && wndproc_keys >= 1 && dirty_rect_hit;
        let abstained = !task_success;
        let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
        let capture_backend = backend_kind_str(after.backend);

        if json {
            println!(
                "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":{task_success},\"backend\":\"windows_live\",\"capture_backend\":\"{capture_backend}\",\"task_success\":{task_success},\"action_latency_ms\":{elapsed_ms:.3},\"dirty_rect_hit\":{dirty_rect_hit},\"preempted\":false,\"abstained\":{abstained},\"wndproc_clicks\":{wndproc_clicks},\"wndproc_keys\":{wndproc_keys},\"dirty_tiles_count\":{dirty_tiles_count},\"total_tiles\":{total_tiles},\"pixel_hash_before\":\"0x{:016x}\",\"pixel_hash_after\":\"0x{:016x}\"}}",
                before.pixel_hash, after.pixel_hash,
            );
        } else {
            println!(
                "operator owned-window-demo: ok={task_success} backend={capture_backend} clicks={wndproc_clicks} keys={wndproc_keys} dirty={dirty_tiles_count}/{total_tiles} latency_ms={elapsed_ms:.3}"
            );
        }

        if task_success {
            ExitCode::SUCCESS
        } else {
            ExitCode::from(1)
        }
    }

    pub fn run_desktop_matrix_proof(
        json: bool,
        executable: &str,
        args: &[String],
        lease_id: &str,
        ttl_ms: u64,
        wait_ms: u64,
        text: &str,
    ) -> ExitCode {
        use fractalpus_ghost_hands::platform::{
            encode_action, unavailable_watchable_info, WatchableVirtualDesktopManager,
            WinVirtualDesktop, WindowMessageAction,
        };
        use fractalpus_ghost_hands::world_state::virtual_desktop::{
            format_isolated_desktop_name, DesktopLeasePolicy, SpawnAppSpec,
        };
        use windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow;

        let start = Instant::now();
        let emit_err = |reason: String| -> ExitCode {
            let payload = serde_json::json!({
                "command": "desktop-matrix",
                "action": "proof",
                "ok": false,
                "abstained": true,
                "reason": reason,
            });
            super::emit_json_or_text(
                json,
                &payload,
                &format!("desktop-matrix proof: failed ({reason})"),
                true,
            );
            ExitCode::from(2)
        };

        let fg_before = unsafe { GetForegroundWindow() }.0 as usize as u64;
        let desktop_name = match format_isolated_desktop_name(lease_id) {
            Ok(n) => n,
            Err(e) => return emit_err(e.to_string()),
        };
        let policy = match DesktopLeasePolicy::new(
            "ghost-hands-cli desktop-matrix proof",
            now_epoch_ms(),
            ttl_ms,
        ) {
            Ok(p) => p,
            Err(e) => return emit_err(e.to_string()),
        };
        let desktop = match WinVirtualDesktop::create_isolated(&desktop_name, policy) {
            Ok(d) => d,
            Err(e) => return emit_err(e.to_string()),
        };
        let spec = SpawnAppSpec {
            executable: executable.to_string(),
            args: args.to_vec(),
            working_dir: None,
            wait_for_window_ms: wait_ms,
        };
        let mut proc = match desktop.spawn_process(&spec) {
            Ok(p) => p,
            Err(e) => return emit_err(e.to_string()),
        };
        let pid = proc.pid();
        let win = match desktop.wait_for_desktop_window(pid, wait_ms) {
            Ok(w) => w,
            Err(e) => {
                let _ = proc.terminate();
                return emit_err(e.to_string());
            }
        };
        let windows = match desktop.enum_windows() {
            Ok(ws) => ws,
            Err(e) => {
                let _ = proc.terminate();
                return emit_err(e.to_string());
            }
        };
        let capture = match desktop.capture_window(win.hwnd) {
            Ok(c) => c,
            Err(e) => {
                let _ = proc.terminate();
                return emit_err(e.to_string());
            }
        };
        let uia_elements_count = match desktop.probe_uia(win.hwnd, 64) {
            Ok(elems) => elems.len(),
            Err(e) => {
                let _ = proc.terminate();
                return emit_err(e.to_string());
            }
        };

        let cx = (win.bounds.width as i32 / 2).max(1);
        let cy = (win.bounds.height as i32 / 2).max(1);
        let actions = [
            (
                "text_burst",
                WindowMessageAction::TextBurst {
                    text: text.to_string(),
                },
            ),
            (
                "wheel_scroll",
                WindowMessageAction::WheelScroll {
                    x: cx,
                    y: cy,
                    delta: 120,
                    horizontal: false,
                },
            ),
            (
                "right_click",
                WindowMessageAction::RightClick { x: cx, y: cy },
            ),
        ];
        let mut input_dispatched = Vec::with_capacity(actions.len());
        for (label, act) in &actions {
            for msg in encode_action(act) {
                if let Err(e) = desktop.post_window_message(win.hwnd, msg.msg, msg.wparam, msg.lparam)
                {
                    let _ = proc.terminate();
                    return emit_err(e.to_string());
                }
            }
            input_dispatched.push(*label);
        }

        let watchable_desktop = WatchableVirtualDesktopManager::new()
            .map(|m| m.inspect_window(win.hwnd))
            .unwrap_or_else(|e| unavailable_watchable_info(e.to_string()));

        let cleanup_ok = proc.terminate().is_ok();
        drop(proc);
        drop(desktop);

        let fg_after = unsafe { GetForegroundWindow() }.0 as usize as u64;
        let foreground_stolen = fg_before != fg_after;
        let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
        let non_black_rgb_pixels = capture.non_zero_pixels;
        let ok = !foreground_stolen && cleanup_ok && non_black_rgb_pixels > 0;

        let payload = serde_json::json!({
            "command": "desktop-matrix",
            "action": "proof",
            "ok": ok,
            "tier": "isolated_hdesk",
            "desktop_name": desktop_name,
            "executable": executable,
            "pid": pid,
            "hwnd": win.hwnd,
            "window_title": win.title,
            "window_class": win.class_name,
            "window_count": windows.len(),
            "capture": {
                "hwnd": capture.hwnd,
                "width": capture.width,
                "height": capture.height,
                "pixel_hash": capture.pixel_hash,
                "byte_len": capture.byte_len,
                "non_zero_pixels": capture.non_zero_pixels,
                "non_black_rgb_pixels": non_black_rgb_pixels,
                "backend": capture.backend,
            },
            "uia_elements_count": uia_elements_count,
            "input_dispatched": input_dispatched,
            "foreground_before_hwnd": format!("{fg_before:#x}"),
            "foreground_after_hwnd": format!("{fg_after:#x}"),
            "foreground_stolen": foreground_stolen,
            "watchable_desktop": watchable_desktop,
            "cleanup_ok": cleanup_ok,
            "elapsed_ms": elapsed_ms,
        });
        let text_out = format!(
            "desktop-matrix proof: ok={ok} desktop={desktop_name} pid={pid} hwnd={:#x} {}x{} non_zero={} non_black_rgb={non_black_rgb_pixels} uia={} fg_stolen={foreground_stolen} cleanup_ok={cleanup_ok} elapsed_ms={elapsed_ms:.1}",
            win.hwnd, capture.width, capture.height, capture.non_zero_pixels, uia_elements_count
        );
        super::emit_json_or_text(json, &payload, &text_out, !ok);
        if ok {
            ExitCode::SUCCESS
        } else {
            ExitCode::from(1)
        }
    }

    pub fn run_desktop_matrix_windows(
        json: bool,
        desktop_name: Option<&str>,
        title_contains: Option<&str>,
        pid: Option<u32>,
    ) -> ExitCode {
        use fractalpus_ghost_hands::platform::{enum_active_desktop_windows, WinVirtualDesktop};
        use fractalpus_ghost_hands::world_state::virtual_desktop::DesktopLeasePolicy;

        let windows_res = match desktop_name {
            None => enum_active_desktop_windows(title_contains, pid),
            Some(name) => DesktopLeasePolicy::new("ghost-hands-cli windows", now_epoch_ms(), 5_000)
                .map_err(|_e| fractalpus_ghost_hands::platform::PlatformError::PermissionDenied("desktop_lease_invalid"))
                .and_then(|policy| WinVirtualDesktop::open_existing(name, policy))
                .and_then(|desktop| desktop.enum_windows())
                .map(|ws| {
                    let needle = title_contains
                        .filter(|s| !s.trim().is_empty())
                        .map(|s| s.to_lowercase());
                    ws.into_iter()
                        .filter(|w| pid.map_or(true, |p| w.pid == p))
                        .filter(|w| {
                            needle
                                .as_ref()
                                .map_or(true, |n| w.title.to_lowercase().contains(n))
                        })
                        .collect::<Vec<_>>()
                }),
        };

        match windows_res {
            Ok(windows) => {
                let count = windows.len();
                let payload = serde_json::json!({
                    "command": "desktop-matrix",
                    "action": "windows",
                    "ok": true,
                    "desktop_name": desktop_name,
                    "windows": windows,
                    "window_count": count,
                });
                let text = format!(
                    "desktop-matrix windows: ok desktop={:?} count={count}",
                    desktop_name
                );
                super::emit_json_or_text(json, &payload, &text, false);
                ExitCode::SUCCESS
            }
            Err(err) => {
                let reason = err.to_string();
                let payload = serde_json::json!({
                    "command": "desktop-matrix",
                    "action": "windows",
                    "ok": false,
                    "desktop_name": desktop_name,
                    "abstained": true,
                    "reason": reason,
                    "windows": [],
                    "window_count": 0,
                });
                super::emit_json_or_text(
                    json,
                    &payload,
                    &format!("desktop-matrix windows: failed ({reason})"),
                    true,
                );
                ExitCode::from(2)
            }
        }
    }

    pub fn run_input(
        args: &super::InputCliArgs,
        universal: fractalpus_ghost_hands::platform::UniversalInputAction,
    ) -> ExitCode {
        use fractalpus_ghost_hands::platform::{
            ForegroundCopilotController, ModifierState, PlatformError, WinInputAction,
            WinInputLease, WinSendInputAdapter,
        };
        use windows::Win32::UI::WindowsAndMessaging::IsWindow;

        let _owned_guard: Option<OwnedDemoWindow>;
        let target_hwnd_isize: isize;
        match args.hwnd {
            HwndArg::OwnedDemo => match OwnedDemoWindow::create(COLOR_BLUE, "Fractalpus CUL Input Demo") {
                Ok(w) => {
                    target_hwnd_isize = w.hwnd_isize();
                    _owned_guard = Some(w);
                }
                Err(reason) => {
                    let payload = serde_json::json!({
                        "command": "input",
                        "ok": false,
                        "mode": args.mode,
                        "action": args.action,
                        "hwnd": "owned-demo",
                        "dispatched": false,
                        "preempted": false,
                        "abstained": true,
                        "reason": reason,
                    });
                    super::emit_json_or_text(
                        args.json,
                        &payload,
                        &format!("input: failed ({reason})"),
                        true,
                    );
                    return ExitCode::from(2);
                }
            },
            HwndArg::Numeric(v) => {
                _owned_guard = None;
                target_hwnd_isize = v;
            }
        }
        let hwnd_u64 = target_hwnd_isize as usize as u64;
        let target = HWND(target_hwnd_isize as *mut core::ffi::c_void);

        if args.mode == "window_message" {
            if !unsafe { IsWindow(target).as_bool() } {
                let payload = serde_json::json!({
                    "command": "input",
                    "ok": false,
                    "mode": args.mode,
                    "action": args.action,
                    "hwnd": hwnd_u64,
                    "dispatched": false,
                    "preempted": false,
                    "abstained": true,
                    "reason": "unknown_surface",
                });
                super::emit_json_or_text(
                    args.json,
                    &payload,
                    &format!("input: abstained (invalid hwnd {hwnd_u64:#x})"),
                    true,
                );
                return ExitCode::from(2);
            }
            let msgs = super::encode_universal_for_window_message(&universal);
            for m in &msgs {
                if super::is_kill_switch_engaged(&args.kill_switch_path) {
                    let payload = serde_json::json!({
                        "command": "input",
                        "ok": false,
                        "mode": args.mode,
                        "action": args.action,
                        "hwnd": hwnd_u64,
                        "dispatched": false,
                        "preempted": false,
                        "abstained": true,
                        "reason": "kill_switch_engaged",
                    });
                    super::emit_json_or_text(
                        args.json,
                        &payload,
                        "input: abstained (kill_switch_engaged)",
                        true,
                    );
                    return ExitCode::from(2);
                }
                if let Err(err) =
                    unsafe { PostMessageW(target, m.msg, WPARAM(m.wparam), LPARAM(m.lparam)) }
                {
                    let reason = format!("PostMessageW failed: {err}");
                    let payload = serde_json::json!({
                        "command": "input",
                        "ok": false,
                        "mode": args.mode,
                        "action": args.action,
                        "hwnd": hwnd_u64,
                        "dispatched": false,
                        "preempted": false,
                        "abstained": true,
                        "reason": reason,
                    });
                    super::emit_json_or_text(
                        args.json,
                        &payload,
                        &format!("input: failed ({reason})"),
                        true,
                    );
                    return ExitCode::from(2);
                }
            }
            if _owned_guard.is_some() {
                pump_messages();
            }
            let payload = serde_json::json!({
                "command": "input",
                "ok": true,
                "mode": "window_message",
                "action": args.action,
                "hwnd": hwnd_u64,
                "dispatched": true,
                "preempted": false,
                "abstained": false,
                "encoded_messages": msgs.len(),
                "dry_run": false,
            });
            super::emit_json_or_text(
                args.json,
                &payload,
                &format!(
                    "input: ok mode=window_message action={} hwnd={hwnd_u64:#x} msgs={}",
                    args.action,
                    msgs.len()
                ),
                false,
            );
            return ExitCode::SUCCESS;
        }

        // foreground_copilot mode (only reachable when --arm-foreground-copilot was passed)
        let interrupt = WinHumanInterruptSource::new(WinInterruptConfig {
            kill_switch_path: Some(args.kill_switch_path.clone()),
            env_kill_var: Some(super::KILL_SWITCH_ENV_VAR.to_string()),
            monitor_last_input: true,
        });
        let mut controller = ForegroundCopilotController::new(hwnd_u64, true, interrupt.clone());
        let res = controller.check_ready().and_then(|()| {
            let mut adapter = WinSendInputAdapter::new(
                WinInputLease {
                    surface_id: format!("hwnd:{hwnd_u64}"),
                    hwnd: target_hwnd_isize,
                    expected_incarnation: 1,
                    armed: true,
                },
                interrupt,
            );
            adapter.dispatch_action(
                WinInputAction::from_universal(universal),
                1,
                ModifierState::default(),
            )
        });
        match res {
            Ok(()) => {
                let payload = serde_json::json!({
                    "command": "input",
                    "ok": true,
                    "mode": "foreground_copilot",
                    "action": args.action,
                    "hwnd": hwnd_u64,
                    "dispatched": true,
                    "preempted": false,
                    "abstained": false,
                    "encoded_messages": serde_json::Value::Null,
                    "dry_run": false,
                });
                super::emit_json_or_text(
                    args.json,
                    &payload,
                    &format!(
                        "input: ok mode=foreground_copilot action={} hwnd={hwnd_u64:#x}",
                        args.action
                    ),
                    false,
                );
                ExitCode::SUCCESS
            }
            Err(err) => {
                let (preempted, reason) = match err {
                    PlatformError::HumanPreempted => (true, "human_preempted".to_string()),
                    PlatformError::KillSwitchActive => (false, "kill_switch_engaged".to_string()),
                    other => (false, other.to_string()),
                };
                let payload = serde_json::json!({
                    "command": "input",
                    "ok": false,
                    "mode": "foreground_copilot",
                    "action": args.action,
                    "hwnd": hwnd_u64,
                    "dispatched": false,
                    "preempted": preempted,
                    "abstained": true,
                    "encoded_messages": serde_json::Value::Null,
                    "dry_run": false,
                    "reason": reason,
                });
                super::emit_json_or_text(
                    args.json,
                    &payload,
                    &format!("input: abstained ({reason}) preempted={preempted}"),
                    true,
                );
                ExitCode::from(2)
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(items: &[&str]) -> Vec<String> {
        items.iter().map(|v| (*v).to_string()).collect()
    }

    #[test]
    fn parses_status_and_json_flag_order() {
        let cmd1 = parse_args(&s(&["status", "--json", "--kill-switch-path", "a/b"])).unwrap();
        assert_eq!(
            cmd1,
            Command::Status {
                json: true,
                kill_switch_path: PathBuf::from("a/b"),
            }
        );

        let cmd2 = parse_args(&s(&["status", "--kill-switch-path", "x/y", "--json"])).unwrap();
        assert_eq!(
            cmd2,
            Command::Status {
                json: true,
                kill_switch_path: PathBuf::from("x/y"),
            }
        );
    }

    #[test]
    fn parses_capture_and_rejects_unknown_subcommand() {
        let cmd = parse_args(&s(&["capture", "--hwnd", "owned-demo", "--json"])).unwrap();
        assert_eq!(
            cmd,
            Command::Capture {
                json: true,
                hwnd: HwndArg::OwnedDemo,
                kill_switch_path: PathBuf::from(DEFAULT_KILL_SWITCH_PATH),
            }
        );

        let hex = parse_args(&s(&["capture", "--hwnd", "0x1A"])).unwrap();
        assert_eq!(
            hex,
            Command::Capture {
                json: false,
                hwnd: HwndArg::Numeric(0x1A),
                kill_switch_path: PathBuf::from(DEFAULT_KILL_SWITCH_PATH),
            }
        );

        let err = parse_args(&s(&["bogus", "--json"])).unwrap_err();
        assert!(err.json);
        assert!(err.message.contains("unknown subcommand"));
    }

    #[test]
    fn json_escape_handles_rfc8259_characters() {
        let raw = "a\"b\\c\nd\re\tf\u{08}\u{0c}\u{01}";
        let escaped = json_escape(raw);
        assert_eq!(escaped, "a\\\"b\\\\c\\nd\\re\\tf\\b\\f\\u0001");
        assert!(!escaped.contains('\n'));
        assert!(!escaped.contains('\r'));
    }

    #[test]
    fn kill_switch_lifecycle_in_temp_dir() {
        let dir = env::temp_dir().join(format!(
            "fractalpus_ghost_hands_cli_test_{}_{}",
            std::process::id(),
            now_epoch_ms()
        ));
        let path = dir.join("nested").join("ghost_hands_kill_switch");
        assert!(!path.exists());

        engage_kill_switch(&path).unwrap();
        assert!(path.exists());
        assert_eq!(fs::read_to_string(&path).unwrap(), "engaged\n");

        clear_kill_switch(&path).unwrap();
        assert!(!path.exists());
        // Idempotent clear.
        clear_kill_switch(&path).unwrap();

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn probe_semantic_matching_and_dirty_tile_indexing() {
        let mut idx = DirtyTileIndex::new(TILE_SIZE).unwrap();
        let (backend, dirty_hit, dirty_count) = index_fixture_frame(&mut idx);
        assert_eq!(backend, "perception_fixture");
        assert!(dirty_hit);
        assert!(dirty_count > 0);

        let now_ms = now_epoch_ms();
        let reg = build_semantic_registry(now_ms);
        let hits = probe_semantic_matches(&reg, "submit", now_ms, DEMO_EPOCH, DEMO_APP_VERSION);
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].label.as_deref(), Some("Submit"));

        let btn_hits =
            probe_semantic_matches(&reg, "Owned Demo Button", now_ms, DEMO_EPOCH, DEMO_APP_VERSION);
        assert_eq!(btn_hits.len(), 1);
    }

    #[test]
    fn bgra_to_rgba_swaps_red_and_blue() {
        let bgra = [10u8, 20u8, 30u8, 255u8, 1u8, 2u8, 3u8, 128u8];
        let rgba = bgra_to_rgba(&bgra);
        assert_eq!(rgba, vec![30u8, 20u8, 10u8, 255u8, 3u8, 2u8, 1u8, 128u8]);
    }

    #[test]
    fn probe_numeric_hwnd_without_simulate_abstains() {
        let hwnd = HwndArg::Numeric(0);
        // Without --simulate, live probe on numeric hwnd must abstain (never return fixture targets).
        assert_eq!(
            decide_probe_mode(Some(&hwnd), false, false, true),
            Err(("windows_live", "live_hwnd_semantic_probe_unsupported"))
        );
        assert_eq!(
            decide_probe_mode(Some(&hwnd), false, false, false),
            Err(("none", "windows_live_unavailable_without_simulate"))
        );
        assert_eq!(
            decide_probe_mode(None, false, false, true),
            Err(("windows_live", "no_live_window_target_specified"))
        );
        // Explicit --simulate permits fixture mode.
        assert_eq!(
            decide_probe_mode(Some(&hwnd), true, false, true),
            Ok(ProbeMode::SimulatedFixture)
        );
        assert_eq!(
            decide_probe_mode(Some(&hwnd), true, true, true),
            Ok(ProbeMode::SimulatedFixture)
        );
        // Live OwnedDemo is permitted only when windows_live is compiled and kill-switch is clear.
        assert_eq!(
            decide_probe_mode(Some(&HwndArg::OwnedDemo), false, false, true),
            Ok(ProbeMode::LiveOwnedDemo)
        );
        // Kill-switch blocks non-simulated probe.
        assert_eq!(
            decide_probe_mode(Some(&HwndArg::OwnedDemo), false, true, true),
            Err(("none", "kill_switch_engaged"))
        );
    }

    #[test]
    fn parses_probe_simulate_and_kill_switch_flags() {
        let cmd = parse_args(&s(&[
            "probe",
            "--text",
            "Submit",
            "--hwnd",
            "0",
            "--simulate",
            "--kill-switch",
            "ks.flag",
            "--json",
        ]))
        .unwrap();
        assert_eq!(
            cmd,
            Command::Probe {
                json: true,
                text: "Submit".to_string(),
                hwnd: Some(HwndArg::Numeric(0)),
                simulate: true,
                kill_switch_path: PathBuf::from("ks.flag"),
            }
        );

        let topo = parse_args(&s(&["topology", "--kill-switch", "ks.flag", "--json"])).unwrap();
        assert_eq!(
            topo,
            Command::Topology {
                json: true,
                kill_switch_path: PathBuf::from("ks.flag"),
            }
        );
    }

    #[test]
    fn parses_desktop_matrix_subcommands_and_flags() {
        let caps = parse_args(&s(&[
            "desktop-matrix",
            "capabilities",
            "--json",
            "--kill-switch",
            "ks.flag",
        ]))
        .unwrap();
        assert_eq!(
            caps,
            Command::DesktopMatrix {
                json: true,
                action: DesktopMatrixAction::Capabilities,
                kill_switch_path: PathBuf::from("ks.flag"),
            }
        );

        let proof = parse_args(&s(&[
            "desktop-matrix",
            "proof",
            "--executable",
            "notepad.exe",
            "--arg",
            "/a",
            "--arg",
            "b.txt",
            "--lease-id",
            "test-lease",
            "--ttl-ms",
            "15000",
            "--wait-ms",
            "3000",
            "--text",
            "Hello",
            "--json",
        ]))
        .unwrap();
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
            "desktop-matrix",
            "windows",
            "--desktop-name",
            "fractalpus_hd_demo",
            "--title-contains",
            "calc",
            "--pid",
            "1234",
            "--json",
        ]))
        .unwrap();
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

        let insp = parse_args(&s(&[
            "desktop-matrix",
            "watchable-inspect",
            "--hwnd",
            "0x1234",
            "--json",
        ]))
        .unwrap();
        assert_eq!(
            insp,
            Command::DesktopMatrix {
                json: true,
                action: DesktopMatrixAction::WatchableInspect { hwnd: 0x1234 },
                kill_switch_path: PathBuf::from(DEFAULT_KILL_SWITCH_PATH),
            }
        );

        let mv = parse_args(&s(&[
            "desktop-matrix",
            "watchable-move",
            "--hwnd",
            "5678",
            "--desktop-guid",
            "{00000000-0000-0000-0000-000000000001}",
            "--path",
            "custom.ks",
            "--json",
        ]))
        .unwrap();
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
        let cmd_kd = match parse_args(&s(&[
            "input",
            "--hwnd",
            "owned-demo",
            "--action",
            "key_down",
            "--vk",
            "shift",
            "--json",
        ]))
        .unwrap()
        {
            Command::Input(a) => a,
            other => panic!("unexpected command: {other:?}"),
        };
        assert_eq!(
            build_universal_input_action(&cmd_kd).unwrap(),
            UniversalInputAction::KeyDown { vk: 0x10 }
        );

        let cmd_ku = match parse_args(&s(&[
            "input",
            "--hwnd",
            "42",
            "--action",
            "key_up",
            "--vk",
            "A",
        ]))
        .unwrap()
        {
            Command::Input(a) => a,
            other => panic!("unexpected command: {other:?}"),
        };
        assert_eq!(
            build_universal_input_action(&cmd_ku).unwrap(),
            UniversalInputAction::KeyUp { vk: 0x41 }
        );

        let cmd_md = match parse_args(&s(&[
            "input",
            "--hwnd",
            "42",
            "--action",
            "mouse_down",
            "--button",
            "right",
            "--x",
            "15",
            "--y",
            "25",
        ]))
        .unwrap()
        {
            Command::Input(a) => a,
            other => panic!("unexpected command: {other:?}"),
        };
        assert_eq!(
            build_universal_input_action(&cmd_md).unwrap(),
            UniversalInputAction::MouseDown {
                button: MouseButton::Right,
                client_x: 15,
                client_y: 25,
            }
        );

        let cmd_mu = match parse_args(&s(&[
            "input",
            "--hwnd",
            "42",
            "--action",
            "mouse_up",
            "--button",
            "middle",
            "--x",
            "15",
            "--y",
            "25",
        ]))
        .unwrap()
        {
            Command::Input(a) => a,
            other => panic!("unexpected command: {other:?}"),
        };
        assert_eq!(
            build_universal_input_action(&cmd_mu).unwrap(),
            UniversalInputAction::MouseUp {
                button: MouseButton::Middle,
                client_x: 15,
                client_y: 25,
            }
        );

        let cmd_chord = match parse_args(&s(&[
            "input",
            "--hwnd",
            "42",
            "--action",
            "key_chord",
            "--modifiers",
            "ctrl,shift",
            "--vk",
            "s",
        ]))
        .unwrap()
        {
            Command::Input(a) => a,
            other => panic!("unexpected command: {other:?}"),
        };
        assert_eq!(
            build_universal_input_action(&cmd_chord).unwrap(),
            UniversalInputAction::KeyChord {
                modifiers: vec![0x11, 0x10],
                vk: 0x53,
            }
        );

        assert!(parse_args(&s(&[
            "input",
            "--hwnd",
            "42",
            "--action",
            "mouse_down",
            "--button",
            "invalid",
            "--x",
            "1",
            "--y",
            "2",
        ]))
        .is_err());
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
            (
                UniversalInputAction::MouseDown {
                    button: MouseButton::Right,
                    client_x: 5,
                    client_y: 6,
                },
                1,
            ),
            (
                UniversalInputAction::MouseUp {
                    button: MouseButton::Middle,
                    client_x: 5,
                    client_y: 6,
                },
                1,
            ),
            (
                UniversalInputAction::Drag {
                    from_x: 0,
                    from_y: 0,
                    to_x: 10,
                    to_y: 10,
                    steps: 3,
                },
                5,
            ),
            (
                UniversalInputAction::WheelScroll {
                    client_x: 1,
                    client_y: 2,
                    delta_x: 120,
                    delta_y: -120,
                },
                2,
            ),
            (UniversalInputAction::KeyPress { vk: 0x41 }, 2),
            (UniversalInputAction::KeyDown { vk: 0x10 }, 1),
            (UniversalInputAction::KeyUp { vk: 0x10 }, 1),
            (
                UniversalInputAction::KeyChord {
                    modifiers: vec![0x11, 0x10, 0x11, 0x53],
                    vk: 0x53,
                },
                6,
            ),
            (
                UniversalInputAction::TypeUnicode {
                    text: "Hi".to_string(),
                },
                2,
            ),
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
            "input",
            "--hwnd",
            "owned-demo",
            "--action",
            "left_click",
            "--x",
            "10",
            "--y",
            "10",
            "--mode",
            "foreground_copilot",
            "--json",
        ]))
        .unwrap()
        {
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
            "input",
            "--hwnd",
            "owned-demo",
            "--action",
            "key_press",
            "--vk",
            "a",
            "--kill-switch-path",
            &ks_path.to_string_lossy(),
            "--json",
        ]))
        .unwrap()
        {
            Command::Input(a) => a,
            other => panic!("unexpected command: {other:?}"),
        };
        assert_eq!(cmd_input(ks_cmd), ExitCode::from(2));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn recognizes_help_flags_and_subcommand() {
        assert!(is_help_request(&s(&["--help"])));
        assert!(is_help_request(&s(&["-h"])));
        assert!(is_help_request(&s(&["help"])));
        assert!(!is_help_request(&s(&["status"])));
        assert!(!is_help_request(&s(&[])));
        let text = help_text();
        for sub in [
            "status",
            "topology",
            "capture",
            "probe",
            "operator",
            "kill-switch",
            "desktop-matrix",
            "input",
            "--help",
            "--version",
        ] {
            assert!(text.contains(sub), "help text missing {sub}");
        }
    }
}
