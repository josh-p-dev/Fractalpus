use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

pub(crate) const DEFAULT_KILL_SWITCH_PATH: &str = ".ops/ghost_hands_kill_switch";
pub(crate) const KILL_SWITCH_ENV_VAR: &str = "FRACTALPUS_GHOST_HANDS_KILL_SWITCH";
pub(crate) const TILE_SIZE: u32 = 32;
pub(crate) const DEMO_APP_ID: &str = "fractalpus.ghost_hands.cli";
pub(crate) const DEMO_APP_VERSION: u64 = 1;
pub(crate) const DEMO_EPOCH: u64 = 1;
pub(crate) const DEMO_TTL_MS: u64 = 60_000;
#[cfg(all(windows, feature = "windows_live"))]
pub(crate) const MAX_LEASE_TTL_SEC: u64 = 5;
#[cfg(all(windows, feature = "windows_live"))]
pub(crate) const OPERATOR_LEASE_TTL_MS: u64 = MAX_LEASE_TTL_SEC * 1_000;

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum KillSwitchAction {
    Status,
    Engage,
    Clear,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum HwndArg {
    OwnedDemo,
    Numeric(isize),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum DesktopMatrixAction {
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
pub(crate) struct InputCliArgs {
    pub(crate) hwnd: HwndArg,
    pub(crate) action: String,
    pub(crate) mode: String,
    pub(crate) x: Option<i32>,
    pub(crate) y: Option<i32>,
    pub(crate) to_x: Option<i32>,
    pub(crate) to_y: Option<i32>,
    pub(crate) steps: u16,
    pub(crate) delta_x: Option<i32>,
    pub(crate) delta_y: Option<i32>,
    pub(crate) vk: Option<String>,
    pub(crate) modifiers: Vec<String>,
    pub(crate) text: Option<String>,
    pub(crate) button: String,
    pub(crate) arm_foreground_copilot: bool,
    pub(crate) json: bool,
    pub(crate) kill_switch_path: PathBuf,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum Command {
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
pub(crate) struct CliError {
    pub(crate) message: String,
    pub(crate) json: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum ProbeMode {
    LiveOwnedDemo,
    SimulatedFixture,
}

pub(crate) fn emit_json_or_text(json: bool, payload: &Value, text: &str, err: bool) {
    if json {
        println!("{payload}");
    } else if err {
        eprintln!("{text}");
    } else {
        println!("{text}");
    }
}

pub(crate) fn hwnd_arg_json(hwnd: &HwndArg) -> Value {
    match hwnd {
        HwndArg::OwnedDemo => json!("owned-demo"),
        HwndArg::Numeric(v) => json!(*v as u64),
    }
}

#[cfg(any(test, all(windows, feature = "windows_live")))]
pub(crate) fn bgra_to_rgba(bgra: &[u8]) -> Vec<u8> {
    let mut rgba = Vec::with_capacity(bgra.len());
    for px in bgra.chunks_exact(4) {
        rgba.push(px[2]); // R
        rgba.push(px[1]); // G
        rgba.push(px[0]); // B
        rgba.push(px[3]); // A
    }
    rgba
}

pub(crate) fn now_epoch_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

/// RFC-8259 JSON string escaper (output has no surrounding quotes and no raw newlines).
pub(crate) fn json_escape(input: &str) -> String {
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
