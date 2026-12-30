use std::process::ExitCode;
use std::time::Instant;

use super::types::{emit_json_or_text, now_epoch_ms};

pub(crate) fn run_desktop_matrix_proof(
    json: bool,
    executable: &str,
    args: &[String],
    lease_id: &str,
    ttl_ms: u64,
    wait_ms: u64,
    text: &str,
) -> ExitCode {
    use fractalpus_ghost_hands::platform::{
        encode_action, unavailable_watchable_info, WatchableVirtualDesktopManager,
        WinVirtualDesktop, WindowMessageAction,
    };
    use fractalpus_ghost_hands::world_state::virtual_desktop::{
        format_isolated_desktop_name, DesktopLeasePolicy, SpawnAppSpec,
    };
    use windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow;

    let start = Instant::now();
    let emit_err = |reason: String| -> ExitCode {
        let payload = serde_json::json!({
            "command": "desktop-matrix",
            "action": "proof",
            "ok": false,
            "abstained": true,
            "reason": reason,
        });
        emit_json_or_text(
            json,
            &payload,
            &format!("desktop-matrix proof: failed ({reason})"),
            true,
        );
        ExitCode::from(2)
    };

    let fg_before = unsafe { GetForegroundWindow() }.0 as usize as u64;
    let desktop_name = match format_isolated_desktop_name(lease_id) {
        Ok(n) => n,
        Err(e) => return emit_err(e.to_string()),
    };
    let policy = match DesktopLeasePolicy::new(
        "ghost-hands-cli desktop-matrix proof",
        now_epoch_ms(),
        ttl_ms,
    ) {
        Ok(p) => p,
        Err(e) => return emit_err(e.to_string()),
    };
    let desktop = match WinVirtualDesktop::create_isolated(&desktop_name, policy) {
        Ok(d) => d,
        Err(e) => return emit_err(e.to_string()),
    };
    let spec = SpawnAppSpec {
        executable: executable.to_string(),
        args: args.to_vec(),
        working_dir: None,
        wait_for_window_ms: wait_ms,
    };
    let mut proc = match desktop.spawn_process(&spec) {
        Ok(p) => p,
        Err(e) => return emit_err(e.to_string()),
    };
    let pid = proc.pid();
    let win = match desktop.wait_for_desktop_window(pid, wait_ms) {
        Ok(w) => w,
        Err(e) => {
            let _ = proc.terminate();
            return emit_err(e.to_string());
        }
    };
    let windows = match desktop.enum_windows() {
        Ok(ws) => ws,
        Err(e) => {
            let _ = proc.terminate();
            return emit_err(e.to_string());
        }
    };
    let capture = match desktop.capture_window(win.hwnd) {
        Ok(c) => c,
        Err(e) => {
            let _ = proc.terminate();
            return emit_err(e.to_string());
        }
    };
    let uia_elements_count = match desktop.probe_uia(win.hwnd, 64) {
        Ok(elems) => elems.len(),
        Err(e) => {
            let _ = proc.terminate();
            return emit_err(e.to_string());
        }
    };

    let cx = (win.bounds.width as i32 / 2).max(1);
    let cy = (win.bounds.height as i32 / 2).max(1);
    let actions = [
        (
            "text_burst",
            WindowMessageAction::TextBurst {
                text: text.to_string(),
            },
        ),
        (
            "wheel_scroll",
            WindowMessageAction::WheelScroll {
                x: cx,
                y: cy,
                delta: 120,
                horizontal: false,
            },
        ),
        (
            "right_click",
            WindowMessageAction::RightClick { x: cx, y: cy },
        ),
    ];
    let mut input_dispatched = Vec::with_capacity(actions.len());
    for (label, act) in &actions {
        for msg in encode_action(act) {
            if let Err(e) = desktop.post_window_message(win.hwnd, msg.msg, msg.wparam, msg.lparam) {
                let _ = proc.terminate();
                return emit_err(e.to_string());
            }
        }
        input_dispatched.push(*label);
    }

    let watchable_desktop = WatchableVirtualDesktopManager::new()
        .map(|m| m.inspect_window(win.hwnd))
        .unwrap_or_else(|e| unavailable_watchable_info(e.to_string()));

    let cleanup_ok = proc.terminate().is_ok();
    drop(proc);
    drop(desktop);

    let fg_after = unsafe { GetForegroundWindow() }.0 as usize as u64;
    let foreground_stolen = fg_before != fg_after;
    let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
    let non_black_rgb_pixels = capture.non_zero_pixels;
    let ok = !foreground_stolen && cleanup_ok && non_black_rgb_pixels > 0;

    let payload = serde_json::json!({
        "command": "desktop-matrix",
        "action": "proof",
        "ok": ok,
        "tier": "isolated_hdesk",
        "desktop_name": desktop_name,
        "executable": executable,
        "pid": pid,
        "hwnd": win.hwnd,
        "window_title": win.title,
        "window_class": win.class_name,
        "window_count": windows.len(),
        "capture": {
            "hwnd": capture.hwnd,
            "width": capture.width,
            "height": capture.height,
            "pixel_hash": capture.pixel_hash,
            "byte_len": capture.byte_len,
            "non_zero_pixels": capture.non_zero_pixels,
            "non_black_rgb_pixels": non_black_rgb_pixels,
            "backend": capture.backend,
        },
        "uia_elements_count": uia_elements_count,
        "input_dispatched": input_dispatched,
        "foreground_before_hwnd": format!("{fg_before:#x}"),
        "foreground_after_hwnd": format!("{fg_after:#x}"),
        "foreground_stolen": foreground_stolen,
        "watchable_desktop": watchable_desktop,
        "cleanup_ok": cleanup_ok,
        "elapsed_ms": elapsed_ms,
    });
    let text_out = format!(
        "desktop-matrix proof: ok={ok} desktop={desktop_name} pid={pid} hwnd={:#x} {}x{} non_zero={} non_black_rgb={non_black_rgb_pixels} uia={} fg_stolen={foreground_stolen} cleanup_ok={cleanup_ok} elapsed_ms={elapsed_ms:.1}",
        win.hwnd, capture.width, capture.height, capture.non_zero_pixels, uia_elements_count
    );
    emit_json_or_text(json, &payload, &text_out, !ok);
    if ok {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}

pub(crate) fn run_desktop_matrix_windows(
    json: bool,
    desktop_name: Option<&str>,
    title_contains: Option<&str>,
    pid: Option<u32>,
) -> ExitCode {
    use fractalpus_ghost_hands::platform::{enum_active_desktop_windows, WinVirtualDesktop};
    use fractalpus_ghost_hands::world_state::virtual_desktop::DesktopLeasePolicy;

    let windows_res = match desktop_name {
        None => enum_active_desktop_windows(title_contains, pid),
        Some(name) => DesktopLeasePolicy::new("ghost-hands-cli windows", now_epoch_ms(), 5_000)
            .map_err(|_e| {
                fractalpus_ghost_hands::platform::PlatformError::PermissionDenied(
                    "desktop_lease_invalid",
                )
            })
            .and_then(|policy| WinVirtualDesktop::open_existing(name, policy))
            .and_then(|desktop| desktop.enum_windows())
            .map(|ws| {
                let needle = title_contains
                    .filter(|s| !s.trim().is_empty())
                    .map(|s| s.to_lowercase());
                ws.into_iter()
                    .filter(|w| pid.map_or(true, |p| w.pid == p))
                    .filter(|w| {
                        needle
                            .as_ref()
                            .map_or(true, |n| w.title.to_lowercase().contains(n))
                    })
                    .collect::<Vec<_>>()
            }),
    };

    match windows_res {
        Ok(windows) => {
            let count = windows.len();
            let payload = serde_json::json!({
                "command": "desktop-matrix",
                "action": "windows",
                "ok": true,
                "desktop_name": desktop_name,
                "windows": windows,
                "window_count": count,
            });
            let text = format!(
                "desktop-matrix windows: ok desktop={:?} count={count}",
                desktop_name
            );
            emit_json_or_text(json, &payload, &text, false);
            ExitCode::SUCCESS
        }
        Err(err) => {
            let reason = err.to_string();
            let payload = serde_json::json!({
                "command": "desktop-matrix",
                "action": "windows",
                "ok": false,
                "desktop_name": desktop_name,
                "abstained": true,
                "reason": reason,
                "windows": [],
                "window_count": 0,
            });
            emit_json_or_text(
                json,
                &payload,
                &format!("desktop-matrix windows: failed ({reason})"),
                true,
            );
            ExitCode::from(2)
        }
    }
}
