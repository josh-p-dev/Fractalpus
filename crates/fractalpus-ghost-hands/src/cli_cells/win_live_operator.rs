use std::path::Path;
use std::process::ExitCode;
use std::time::Instant;

use fractalpus_ghost_hands::perception::dirty_tiles::DirtyTileIndex;
use fractalpus_ghost_hands::platform::dxgi_win::WinDxgiDuplicationSource;
use fractalpus_ghost_hands::platform::interrupt_win::{WinHumanInterruptSource, WinInterruptConfig};
use fractalpus_ghost_hands::seat::arbiter::SeatArbiter;
use fractalpus_ghost_hands::seat::types::{FixtureScope, GestureKind, Observation, Proposal};

use super::semantic::{build_semantic_registry, make_snapshot, probe_semantic_matches};
use super::types::{
    bgra_to_rgba, json_escape, now_epoch_ms, DEMO_APP_VERSION, DEMO_EPOCH, KILL_SWITCH_ENV_VAR,
    OPERATOR_LEASE_TTL_MS, TILE_SIZE,
};
use super::win_live_window::{backend_kind_str, OwnedDemoWindow, COLOR_BLUE};

pub(crate) fn run_operator_demo(json: bool, kill_switch_path: &Path) -> ExitCode {
    let start = Instant::now();
    let mut interrupt = WinHumanInterruptSource::new(WinInterruptConfig {
        kill_switch_path: Some(kill_switch_path.to_path_buf()),
        env_kill_var: Some(KILL_SWITCH_ENV_VAR.to_string()),
        monitor_last_input: true,
    });
    if interrupt.is_kill_switch_active() {
        let path_str = kill_switch_path.to_string_lossy();
        if json {
            println!(
                "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"kill_switch_engaged\",\"kill_switch_path\":\"{}\"}}",
                json_escape(&path_str)
            );
        } else {
            eprintln!("operator: kill_switch_engaged at {path_str}");
        }
        return ExitCode::from(2);
    }

    let win = match OwnedDemoWindow::create(COLOR_BLUE, "Fractalpus Ghost Hands Operator Demo") {
        Ok(w) => w,
        Err(err) => {
            if json {
                println!(
                    "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"{}\"}}",
                    json_escape(&err)
                );
            } else {
                eprintln!("operator: create window failed: {err}");
            }
            return ExitCode::from(2);
        }
    };

    let mut source = match WinDxgiDuplicationSource::new_for_hwnd(
        "owned-window-demo",
        win.hwnd_isize(),
        1,
    ) {
        Ok(s) => s,
        Err(err) => {
            if json {
                println!(
                    "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"{}\"}}",
                    json_escape(&err.to_string())
                );
            } else {
                eprintln!("operator: capture init failed: {err}");
            }
            return ExitCode::from(2);
        }
    };

    let mut tile_index = match DirtyTileIndex::new(TILE_SIZE) {
        Ok(t) => t,
        Err(err) => {
            if json {
                println!(
                    "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"{}\"}}",
                    json_escape(&err.to_string())
                );
            } else {
                eprintln!("operator: tile index init failed: {err}");
            }
            return ExitCode::from(2);
        }
    };

    let before = match source.capture_pixels() {
        Ok(f) => f,
        Err(err) => {
            if json {
                println!(
                    "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"{}\"}}",
                    json_escape(&err.to_string())
                );
            } else {
                eprintln!("operator: before capture failed: {err}");
            }
            return ExitCode::from(2);
        }
    };
    let before_snap = make_snapshot(
        before.frame.width,
        before.frame.height,
        bgra_to_rgba(&before.bgra_pixels),
        "owned-window-demo",
        1,
    );
    if let Err(err) = tile_index.index_snapshot(&before_snap) {
        if json {
            println!(
                "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"{}\"}}",
                json_escape(&err.to_string())
            );
        } else {
            eprintln!("operator: before tile index failed: {err}");
        }
        return ExitCode::from(2);
    }

    // Semantic probe check before dispatching scoped PostMessageW input.
    let now_ms = now_epoch_ms();
    let registry = build_semantic_registry(now_ms);
    let probe_hits = probe_semantic_matches(
        &registry,
        "Owned Demo Button",
        now_ms,
        DEMO_EPOCH,
        DEMO_APP_VERSION,
    );
    if probe_hits.is_empty() {
        if json {
            println!(
                "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"semantic_target_missing\"}}"
            );
        } else {
            eprintln!("operator: semantic target missing");
        }
        return ExitCode::from(2);
    }

    // Acquire a bounded lease and verify human-takeover / preemption checks before dispatch.
    let lease_start_us = now_epoch_ms().saturating_mul(1000);
    let lease_expires_us = lease_start_us.saturating_add(OPERATOR_LEASE_TTL_MS.saturating_mul(1000));
    let mut arbiter = SeatArbiter::new(0);
    let scope = FixtureScope {
        run_id: format!("ghost-hands-cli_demo_{}", std::process::id()),
        process_id: std::process::id(),
        window_incarnation: 1,
        permitted_regions: vec![(
            "owned-window-demo".to_string(),
            0,
            0,
            before.frame.width,
            before.frame.height,
        )],
        permitted_operations: vec![GestureKind::Click],
        expires_at_us: lease_expires_us,
        opted_in: true,
    };
    if let Err(reason) = arbiter.opt_in(scope, lease_start_us) {
        if json {
            println!(
                "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"lease_opt_in_failed:{reason:?}\"}}"
            );
        } else {
            eprintln!("operator: lease opt-in failed: {reason:?}");
        }
        return ExitCode::from(2);
    }
    arbiter.record_observation(&Observation {
        surface_id: "owned-window-demo".to_string(),
        scene_id: "owned-window-demo".to_string(),
        record_id: "owned-demo-button".to_string(),
        revision: 1,
        window_incarnation: 1,
        observed_at_us: lease_start_us,
        seat_generation: arbiter.generation(),
        view_size: (before.frame.width, before.frame.height),
        obscured: false,
    });
    let proposal = Proposal {
        deadline_us: lease_expires_us,
        seat_generation: arbiter.generation(),
        grant_id: format!("grant_{}", std::process::id()),
        scene_id: "owned-window-demo".to_string(),
        record_id: "owned-demo-button".to_string(),
        revision: 1,
        effect_id: "owned-demo-click-key".to_string(),
        agent_id: "ghost-hands-cli".to_string(),
        task_id: "owned-window-demo".to_string(),
        surface_id: "owned-window-demo".to_string(),
        gesture_kind: GestureKind::Click,
        release_during_wait: false,
        window_incarnation: 1,
    };
    if let Err(reason) = arbiter.try_acquire(&proposal, lease_start_us, 1) {
        if json {
            println!(
                "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"lease_acquire_failed:{reason:?}\"}}"
            );
        } else {
            eprintln!("operator: lease acquire failed: {reason:?}");
        }
        return ExitCode::from(2);
    }

    // Re-check lease TTL, kill-switch, and human takeover right before dispatch.
    if let Err((preempted, reason)) =
        OwnedDemoWindow::check_preemption_and_lease(&mut interrupt, &mut arbiter, lease_expires_us)
    {
        if json {
            println!(
                "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":{preempted},\"reason\":\"{}\"}}",
                json_escape(reason)
            );
        } else {
            eprintln!("operator: aborted before dispatch ({reason})");
        }
        return ExitCode::from(2);
    }

    if let Err((preempted, err)) =
        win.post_click_and_key(&mut interrupt, &mut arbiter, lease_expires_us)
    {
        if json {
            println!(
                "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":{preempted},\"reason\":\"{}\"}}",
                json_escape(&err)
            );
        } else {
            eprintln!("operator: post_click_and_key failed: {err}");
        }
        return ExitCode::from(2);
    }

    let after = match source.capture_pixels() {
        Ok(f) => f,
        Err(err) => {
            if json {
                println!(
                    "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"{}\"}}",
                    json_escape(&err.to_string())
                );
            } else {
                eprintln!("operator: after capture failed: {err}");
            }
            return ExitCode::from(2);
        }
    };
    let after_snap = make_snapshot(
        after.frame.width,
        after.frame.height,
        bgra_to_rgba(&after.bgra_pixels),
        "owned-window-demo",
        2,
    );
    let after_summary = match tile_index.index_snapshot(&after_snap) {
        Ok(s) => s,
        Err(err) => {
            if json {
                println!(
                    "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":false,\"task_success\":false,\"abstained\":true,\"preempted\":false,\"reason\":\"{}\"}}",
                    json_escape(&err.to_string())
                );
            } else {
                eprintln!("operator: after tile index failed: {err}");
            }
            return ExitCode::from(2);
        }
    };

    let wndproc_clicks = win.clicks();
    let wndproc_keys = win.keys();
    let dirty_tiles_count = after_summary.dirty_tiles.len();
    let total_tiles = after_summary.total_tiles;
    let dirty_rect_hit = dirty_tiles_count > 0;
    let task_success = wndproc_clicks >= 1 && wndproc_keys >= 1 && dirty_rect_hit;
    let abstained = !task_success;
    let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
    let capture_backend = backend_kind_str(after.backend);

    if json {
        println!(
            "{{\"command\":\"operator\",\"mode\":\"owned-window-demo\",\"ok\":{task_success},\"backend\":\"windows_live\",\"capture_backend\":\"{capture_backend}\",\"task_success\":{task_success},\"action_latency_ms\":{elapsed_ms:.3},\"dirty_rect_hit\":{dirty_rect_hit},\"preempted\":false,\"abstained\":{abstained},\"wndproc_clicks\":{wndproc_clicks},\"wndproc_keys\":{wndproc_keys},\"dirty_tiles_count\":{dirty_tiles_count},\"total_tiles\":{total_tiles},\"pixel_hash_before\":\"0x{:016x}\",\"pixel_hash_after\":\"0x{:016x}\"}}",
            before.pixel_hash, after.pixel_hash,
        );
    } else {
        println!(
            "operator owned-window-demo: ok={task_success} backend={capture_backend} clicks={wndproc_clicks} keys={wndproc_keys} dirty={dirty_tiles_count}/{total_tiles} latency_ms={elapsed_ms:.3}"
        );
    }

    if task_success {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}
