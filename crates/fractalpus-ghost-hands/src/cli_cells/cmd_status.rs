use std::env;
use std::path::Path;
use std::process::ExitCode;
#[cfg(all(windows, feature = "windows_live"))]
use std::time::Instant;

#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_ghost_hands::platform::topology::{
    query_live_topology, DisplayStatus, MonitorInfo,
};

use super::kill_switch::is_kill_switch_engaged;
use super::types::json_escape;

pub(crate) fn cmd_status(json: bool, kill_switch_path: &Path) -> ExitCode {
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

pub(crate) fn cmd_topology(json: bool, kill_switch_path: &Path) -> ExitCode {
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
