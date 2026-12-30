use std::path::PathBuf;

use super::args_core::parse_hwnd_arg;
use super::types::{CliError, Command, HwndArg, InputCliArgs, DEFAULT_KILL_SWITCH_PATH};

pub(crate) fn parse_input_args(rest: &[String], has_json: bool) -> Result<Command, CliError> {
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
