use std::process::ExitCode;
use std::thread;
use std::time::{Duration, Instant};

use fractalpus_ghost_hands::perception::dirty_tiles::DirtyTileIndex;
use fractalpus_ghost_hands::platform::dxgi_win::WinDxgiDuplicationSource;

use super::semantic::make_snapshot;
use super::types::{bgra_to_rgba, json_escape, HwndArg, TILE_SIZE};
use super::win_live_window::{
    backend_kind_str, pump_messages, OwnedDemoWindow, COLOR_BLUE, COLOR_ORANGE,
};

pub(crate) fn run_capture(json: bool, hwnd: HwndArg) -> ExitCode {
    let start = Instant::now();
    match hwnd {
        HwndArg::OwnedDemo => {
            let win = match OwnedDemoWindow::create(COLOR_BLUE, "Fractalpus Ghost Hands Capture Demo") {
                Ok(w) => w,
                Err(err) => {
                    return emit_capture_error(json, "owned-demo", &err);
                }
            };
            let mut source = match WinDxgiDuplicationSource::new_for_hwnd(
                "owned-demo",
                win.hwnd_isize(),
                1,
            ) {
                Ok(s) => s,
                Err(err) => {
                    return emit_capture_error(json, "owned-demo", &err.to_string());
                }
            };
            let mut tile_index = match DirtyTileIndex::new(TILE_SIZE) {
                Ok(t) => t,
                Err(err) => {
                    return emit_capture_error(json, "owned-demo", &err.to_string());
                }
            };

            let before = match source.capture_pixels() {
                Ok(f) => f,
                Err(err) => {
                    return emit_capture_error(json, "owned-demo", &err.to_string());
                }
            };
            let before_rgba = bgra_to_rgba(&before.bgra_pixels);
            let before_snap = make_snapshot(
                before.frame.width,
                before.frame.height,
                before_rgba,
                "owned-demo",
                1,
            );
            if let Err(err) = tile_index.index_snapshot(&before_snap) {
                return emit_capture_error(json, "owned-demo", &err.to_string());
            }

            win.set_color_and_repaint(COLOR_ORANGE);
            thread::sleep(Duration::from_millis(20));
            pump_messages();

            let after = match source.capture_pixels() {
                Ok(f) => f,
                Err(err) => {
                    return emit_capture_error(json, "owned-demo", &err.to_string());
                }
            };
            let after_rgba = bgra_to_rgba(&after.bgra_pixels);
            let after_snap = make_snapshot(
                after.frame.width,
                after.frame.height,
                after_rgba,
                "owned-demo",
                2,
            );
            let after_summary = match tile_index.index_snapshot(&after_snap) {
                Ok(s) => s,
                Err(err) => {
                    return emit_capture_error(json, "owned-demo", &err.to_string());
                }
            };

            let dirty_tiles_count = after_summary.dirty_tiles.len();
            let total_tiles = after_summary.total_tiles;
            let dirty_rect_hit = dirty_tiles_count > 0;
            let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
            let backend = backend_kind_str(after.backend);
            let ok = dirty_rect_hit;
            let abstained = !dirty_rect_hit;

            if json {
                println!(
                    "{{\"command\":\"capture\",\"mode\":\"owned-demo\",\"ok\":{ok},\"backend\":\"{backend}\",\"width\":{},\"height\":{},\"pixel_hash_before\":\"0x{:016x}\",\"pixel_hash_after\":\"0x{:016x}\",\"dirty_tiles_count\":{dirty_tiles_count},\"total_tiles\":{total_tiles},\"dirty_rect_hit\":{dirty_rect_hit},\"action_latency_ms\":{elapsed_ms:.3},\"task_success\":{ok},\"preempted\":false,\"abstained\":{abstained}}}",
                    after.frame.width,
                    after.frame.height,
                    before.pixel_hash,
                    after.pixel_hash,
                );
            } else {
                println!(
                    "capture owned-demo: ok={ok} backend={backend} {}x{} dirty={dirty_tiles_count}/{total_tiles} latency_ms={elapsed_ms:.3}",
                    after.frame.width, after.frame.height
                );
            }
            if ok {
                ExitCode::SUCCESS
            } else {
                ExitCode::from(1)
            }
        }
        HwndArg::Numeric(hwnd_val) => {
            let mut source = match WinDxgiDuplicationSource::new_for_hwnd(
                format!("hwnd:{hwnd_val}"),
                hwnd_val,
                1,
            ) {
                Ok(s) => s,
                Err(err) => {
                    return emit_capture_error(json, "hwnd", &err.to_string());
                }
            };
            let frame = match source.capture_pixels() {
                Ok(f) => f,
                Err(err) => {
                    return emit_capture_error(json, "hwnd", &err.to_string());
                }
            };
            let mut tile_index = match DirtyTileIndex::new(TILE_SIZE) {
                Ok(t) => t,
                Err(err) => {
                    return emit_capture_error(json, "hwnd", &err.to_string());
                }
            };
            let rgba = bgra_to_rgba(&frame.bgra_pixels);
            let snap = make_snapshot(
                frame.frame.width,
                frame.frame.height,
                rgba,
                &format!("hwnd:{hwnd_val}"),
                1,
            );
            let summary = match tile_index.index_snapshot(&snap) {
                Ok(s) => s,
                Err(err) => {
                    return emit_capture_error(json, "hwnd", &err.to_string());
                }
            };
            let dirty_tiles_count = summary.dirty_tiles.len();
            let dirty_rect_hit = dirty_tiles_count > 0;
            let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
            let backend = backend_kind_str(frame.backend);

            if json {
                println!(
                    "{{\"command\":\"capture\",\"mode\":\"hwnd\",\"hwnd\":{hwnd_val},\"ok\":true,\"backend\":\"{backend}\",\"width\":{},\"height\":{},\"pixel_hash\":\"0x{:016x}\",\"dirty_tiles_count\":{dirty_tiles_count},\"total_tiles\":{},\"dirty_rect_hit\":{dirty_rect_hit},\"action_latency_ms\":{elapsed_ms:.3},\"task_success\":true,\"preempted\":false,\"abstained\":false}}",
                    frame.frame.width,
                    frame.frame.height,
                    frame.pixel_hash,
                    summary.total_tiles,
                );
            } else {
                println!(
                    "capture hwnd={hwnd_val}: ok backend={backend} {}x{} hash=0x{:016x} dirty={dirty_tiles_count}/{} latency_ms={elapsed_ms:.3}",
                    frame.frame.width, frame.frame.height, frame.pixel_hash, summary.total_tiles
                );
            }
            ExitCode::SUCCESS
        }
    }
}

fn emit_capture_error(json: bool, mode: &str, reason: &str) -> ExitCode {
    if json {
        println!(
            "{{\"command\":\"capture\",\"mode\":\"{mode}\",\"ok\":false,\"task_success\":false,\"dirty_rect_hit\":false,\"preempted\":false,\"abstained\":true,\"reason\":\"{}\"}}",
            json_escape(reason)
        );
    } else {
        eprintln!("capture {mode}: failed: {reason}");
    }
    ExitCode::from(2)
}
