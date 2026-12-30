use std::process::ExitCode;

use windows::Win32::Foundation::{HWND, LPARAM, WPARAM};
use windows::Win32::UI::WindowsAndMessaging::{IsWindow, PostMessageW};

use fractalpus_ghost_hands::platform::interrupt_win::{WinHumanInterruptSource, WinInterruptConfig};
use fractalpus_ghost_hands::platform::{
    ForegroundCopilotController, ModifierState, PlatformError, UniversalInputAction,
    WinInputAction, WinInputLease, WinSendInputAdapter,
};

use super::input_codec::encode_universal_for_window_message;
use super::kill_switch::is_kill_switch_engaged;
use super::types::{emit_json_or_text, HwndArg, InputCliArgs, KILL_SWITCH_ENV_VAR};
use super::win_live_window::{pump_messages, OwnedDemoWindow, COLOR_BLUE};

pub(crate) fn run_input(args: &InputCliArgs, universal: UniversalInputAction) -> ExitCode {
    let _owned_guard: Option<OwnedDemoWindow>;
    let target_hwnd_isize: isize;
    match args.hwnd {
        HwndArg::OwnedDemo => match OwnedDemoWindow::create(COLOR_BLUE, "Fractalpus Ghost Hands Input Demo")
        {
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
                emit_json_or_text(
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
            emit_json_or_text(
                args.json,
                &payload,
                &format!("input: abstained (invalid hwnd {hwnd_u64:#x})"),
                true,
            );
            return ExitCode::from(2);
        }
        let msgs = encode_universal_for_window_message(&universal);
        for m in &msgs {
            if is_kill_switch_engaged(&args.kill_switch_path) {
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
                emit_json_or_text(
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
                emit_json_or_text(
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
        emit_json_or_text(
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
        env_kill_var: Some(KILL_SWITCH_ENV_VAR.to_string()),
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
            emit_json_or_text(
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
            emit_json_or_text(
                args.json,
                &payload,
                &format!("input: abstained ({reason}) preempted={preempted}"),
                true,
            );
            ExitCode::from(2)
        }
    }
}
