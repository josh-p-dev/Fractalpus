use std::path::Path;
use std::process::ExitCode;

use super::kill_switch::is_kill_switch_engaged;
use super::types::{json_escape, HwndArg};

pub(crate) fn cmd_capture(json: bool, hwnd: HwndArg, kill_switch_path: &Path) -> ExitCode {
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
        super::win_live_capture::run_capture(json, hwnd)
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

pub(crate) fn cmd_operator(json: bool, owned_window_demo: bool, kill_switch_path: &Path) -> ExitCode {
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
        super::win_live_operator::run_operator_demo(json, kill_switch_path)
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
