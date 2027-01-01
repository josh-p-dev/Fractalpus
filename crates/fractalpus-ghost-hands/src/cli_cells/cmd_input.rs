use std::process::ExitCode;

use fractalpus_ghost_hands::platform::{parse_vk_name, UniversalInputAction};
use serde_json::json;

use super::help::input_help_text;
use super::input_codec::build_universal_input_action;
#[cfg(not(all(windows, feature = "windows_live")))]
use super::input_codec::encode_universal_for_window_message;
use super::kill_switch::is_kill_switch_engaged;
use super::types::{emit_json_or_text, hwnd_arg_json, InputCliArgs};

#[allow(dead_code)]
pub(crate) fn build_text_receipt(
    args: &InputCliArgs,
    text: &str,
    dispatched: bool,
    encoded_messages: Option<usize>,
) -> serde_json::Value {
    let char_count = text.chars().count();
    let transport = if args.mode == "window_message" {
        "wm_char"
    } else {
        "send_input_unicode"
    };
    json!({
        "command": "input",
        "action": "text",
        "mode": args.mode,
        "hwnd": hwnd_arg_json(&args.hwnd),
        "transport": transport,
        "char_count": char_count,
        "chars_sent": if dispatched { char_count } else { 0 },
        "utf16_units": text.encode_utf16().count(),
        "encoded_messages": encoded_messages,
        "dispatched": dispatched,
    })
}

fn resolve_input_action(args: &InputCliArgs) -> Result<UniversalInputAction, String> {
    if args.action == "text" {
        let text = args
            .text
            .clone()
            .ok_or_else(|| "text requires --text".to_string())?;
        if text.is_empty() {
            return Err("text requires non-empty --text".to_string());
        }
        return Ok(UniversalInputAction::TypeUnicode { text });
    }
    if args.action == "key_press" && !args.modifiers.is_empty() {
        let raw_vk = args
            .vk
            .as_deref()
            .ok_or_else(|| "key_press requires --vk".to_string())?;
        let vk = parse_vk_name(raw_vk)
            .ok_or_else(|| format!("invalid virtual key for --vk: {raw_vk}"))?;
        let mut parsed_mods = Vec::with_capacity(args.modifiers.len());
        for m in &args.modifiers {
            let code = parse_vk_name(m)
                .ok_or_else(|| format!("invalid modifier key in --modifiers: {m}"))?;
            parsed_mods.push(code);
        }
        return Ok(UniversalInputAction::KeyChord {
            modifiers: parsed_mods,
            vk,
        });
    }
    build_universal_input_action(args)
}

pub(crate) fn cmd_input(args: InputCliArgs) -> ExitCode {
    if args.action == "help" {
        let help = input_help_text();
        let payload = json!({
            "command": "input",
            "ok": true,
            "help": help,
        });
        emit_json_or_text(args.json, &payload, help, false);
        return ExitCode::SUCCESS;
    }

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

    let universal = match resolve_input_action(&args) {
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
        super::win_live_input::run_input(&args, universal)
    }
    #[cfg(not(all(windows, feature = "windows_live")))]
    {
        let encoded_count = if args.mode == "window_message" {
            Some(encode_universal_for_window_message(&universal).len())
        } else {
            None
        };
        let payload = if args.action == "text" {
            let text = args.text.as_deref().unwrap_or_default();
            let mut receipt = build_text_receipt(&args, text, false, encoded_count);
            if let Some(obj) = receipt.as_object_mut() {
                obj.insert("ok".to_string(), json!(false));
                obj.insert("preempted".to_string(), json!(false));
                obj.insert("abstained".to_string(), json!(true));
                obj.insert("dry_run".to_string(), json!(false));
                obj.insert(
                    "reason".to_string(),
                    json!("windows_live feature not compiled"),
                );
            }
            receipt
        } else {
            json!({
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
            })
        };
        emit_json_or_text(
            args.json,
            &payload,
            "input: abstained (windows_live feature not compiled)",
            true,
        );
        ExitCode::from(2)
    }
}
