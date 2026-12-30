use std::path::PathBuf;

use super::args_desktop_matrix::parse_desktop_matrix_args;
use super::args_input::parse_input_args;
use super::types::{CliError, Command, HwndArg, KillSwitchAction, DEFAULT_KILL_SWITCH_PATH};

pub(crate) fn parse_args(args: &[String]) -> Result<Command, CliError> {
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

pub(crate) fn parse_u64_hwnd(raw: &str) -> Result<u64, String> {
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

pub(crate) fn parse_hwnd_arg(raw: &str) -> Result<HwndArg, String> {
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
