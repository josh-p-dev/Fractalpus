use std::path::PathBuf;

use super::args_core::parse_hwnd_arg;
use super::types::{CliError, Command, HwndArg, InputCliArgs, DEFAULT_KILL_SWITCH_PATH};

fn normalize_modifier(raw: &str) -> Result<String, String> {
    let lower = raw.trim().to_ascii_lowercase();
    match lower.as_str() {
        "ctrl" | "control" => Ok("ctrl".to_string()),
        "shift" => Ok("shift".to_string()),
        "alt" | "menu" => Ok("alt".to_string()),
        "win" | "meta" | "super" | "lwin" => Ok("lwin".to_string()),
        "rwin" => Ok("rwin".to_string()),
        "lctrl" | "rctrl" | "lshift" | "rshift" | "lalt" | "ralt" => Ok(lower),
        _ => Err(format!(
            "unknown modifier in --modifiers: {raw} (expected: ctrl|shift|alt|win|lwin|rwin|lctrl|rctrl|lshift|rshift|lalt|ralt)"
        )),
    }
}

pub(crate) fn parse_input_args(rest: &[String], has_json: bool) -> Result<Command, CliError> {
    let make_err = |msg: &str| CliError {
        message: msg.to_string(),
        json: has_json,
    };
    if rest.iter().any(|arg| arg == "-h" || arg == "--help") {
        let json = has_json || rest.iter().any(|arg| arg == "--json");
        return Ok(Command::Input(InputCliArgs {
            hwnd: HwndArg::OwnedDemo,
            action: "help".to_string(),
            mode: "window_message".to_string(),
            x: None,
            y: None,
            to_x: None,
            to_y: None,
            steps: 10,
            delta_x: None,
            delta_y: None,
            vk: None,
            modifiers: Vec::new(),
            text: None,
            button: "left".to_string(),
            arm_foreground_copilot: false,
            json,
            kill_switch_path: PathBuf::from(DEFAULT_KILL_SWITCH_PATH),
        }));
    }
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
                let mut parsed = Vec::new();
                for part in val.split(',') {
                    let trimmed = part.trim();
                    if trimmed.is_empty() {
                        continue;
                    }
                    let norm = normalize_modifier(trimmed).map_err(|e| make_err(&e))?;
                    parsed.push(norm);
                }
                modifiers = parsed;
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

    if action == "text" && text.as_deref().is_none_or(str::is_empty) {
        return Err(make_err("text action requires non-empty --text"));
    }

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

#[cfg(test)]
mod ay3_tests {
    use super::super::args_core::parse_args;
    use super::super::types::Command;

    fn s(items: &[&str]) -> Vec<String> {
        items.iter().map(|x| (*x).to_string()).collect()
    }

    #[test]
    fn modifiers_normalization_and_unknown_rejection() {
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
    }
}
