use std::process::ExitCode;

use serde_json::json;

use super::input_codec::build_universal_input_action;
#[cfg(not(all(windows, feature = "windows_live")))]
use super::input_codec::encode_universal_for_window_message;
use super::kill_switch::is_kill_switch_engaged;
use super::types::{emit_json_or_text, hwnd_arg_json, InputCliArgs};

pub(crate) fn cmd_input(args: InputCliArgs) -> ExitCode {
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
        super::win_live_input::run_input(&args, universal)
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
