#[cfg(not(all(windows, feature = "windows_live")))]
use std::env;
use std::path::Path;
use std::process::ExitCode;

use serde_json::json;

use super::kill_switch::is_kill_switch_engaged;
use super::types::{emit_json_or_text, DesktopMatrixAction};

pub(crate) fn cmd_desktop_matrix(
    json: bool,
    action: DesktopMatrixAction,
    kill_switch_path: &Path,
) -> ExitCode {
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
                super::win_live_desktop_matrix::run_desktop_matrix_proof(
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
                super::win_live_desktop_matrix::run_desktop_matrix_windows(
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
