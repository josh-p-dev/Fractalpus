use std::path::Path;
use std::process::ExitCode;
use std::time::Instant;

use fractalpus_ghost_hands::perception::dirty_tiles::DirtyTileIndex;

use super::kill_switch::is_kill_switch_engaged;
use super::semantic::{
    build_semantic_registry, format_match_json, index_fixture_frame, probe_semantic_matches,
};
use super::types::{
    json_escape, now_epoch_ms, HwndArg, ProbeMode, DEMO_APP_VERSION, DEMO_EPOCH, TILE_SIZE,
};

pub(crate) fn decide_probe_mode(
    hwnd: Option<&HwndArg>,
    simulate: bool,
    kill_switch_engaged: bool,
    windows_live_compiled: bool,
) -> Result<ProbeMode, (&'static str, &'static str)> {
    if !simulate && kill_switch_engaged {
        return Err(("none", "kill_switch_engaged"));
    }
    if simulate {
        return Ok(ProbeMode::SimulatedFixture);
    }
    if !windows_live_compiled {
        return Err(("none", "windows_live_unavailable_without_simulate"));
    }
    match hwnd {
        Some(HwndArg::OwnedDemo) => Ok(ProbeMode::LiveOwnedDemo),
        Some(HwndArg::Numeric(_)) => Err(("windows_live", "live_hwnd_semantic_probe_unsupported")),
        None => Err(("windows_live", "no_live_window_target_specified")),
    }
}

pub(crate) fn emit_probe_abstain(
    json: bool,
    query: &str,
    backend: &str,
    reason: &str,
    kill_switch_path: Option<&Path>,
) -> ExitCode {
    if json {
        let ks_field = match kill_switch_path {
            Some(p) => format!(",\"kill_switch_path\":\"{}\"", json_escape(&p.to_string_lossy())),
            None => String::new(),
        };
        println!(
            "{{\"command\":\"probe\",\"ok\":false,\"query\":\"{}\",\"backend\":\"{}\",\"matches\":[],\"match_count\":0,\"task_success\":false,\"dirty_rect_hit\":false,\"preempted\":false,\"abstained\":true,\"simulated\":false,\"reason\":\"{}\"{ks_field}}}",
            json_escape(query),
            json_escape(backend),
            json_escape(reason),
        );
    } else {
        match kill_switch_path {
            Some(p) => eprintln!(
                "probe: abstained ({reason} at {})",
                p.to_string_lossy()
            ),
            None => eprintln!("probe: abstained ({reason})"),
        }
    }
    ExitCode::from(2)
}

pub(crate) fn cmd_probe(
    json: bool,
    query: &str,
    hwnd: Option<HwndArg>,
    simulate: bool,
    kill_switch_path: &Path,
) -> ExitCode {
    let start = Instant::now();
    let now_ms = now_epoch_ms();
    let kill_switch_engaged = is_kill_switch_engaged(kill_switch_path);
    let windows_live_compiled = cfg!(all(windows, feature = "windows_live"));

    let mode = match decide_probe_mode(
        hwnd.as_ref(),
        simulate,
        kill_switch_engaged,
        windows_live_compiled,
    ) {
        Ok(m) => m,
        Err((backend, reason)) => {
            let ks_path = (reason == "kill_switch_engaged").then_some(kill_switch_path);
            return emit_probe_abstain(json, query, backend, reason, ks_path);
        }
    };

    let mut tile_index = match DirtyTileIndex::new(TILE_SIZE) {
        Ok(idx) => idx,
        Err(err) => {
            let reason = err.to_string();
            return emit_probe_abstain(json, query, "none", &reason, None);
        }
    };

    let (backend, dirty_rect_hit, dirty_tiles_count, simulated) = match mode {
        ProbeMode::SimulatedFixture => {
            let (backend, hit, count) = index_fixture_frame(&mut tile_index);
            (backend, hit, count, true)
        }
        ProbeMode::LiveOwnedDemo => {
            #[cfg(all(windows, feature = "windows_live"))]
            {
                match super::win_live_window::capture_owned_demo_once(&mut tile_index) {
                    Ok((hit, count)) => ("windows_live", hit, count, false),
                    Err(err) => {
                        return emit_probe_abstain(json, query, "windows_live", &err, None);
                    }
                }
            }
            #[cfg(not(all(windows, feature = "windows_live")))]
            {
                return emit_probe_abstain(
                    json,
                    query,
                    "none",
                    "windows_live_unavailable_without_simulate",
                    None,
                );
            }
        }
    };

    let registry = build_semantic_registry(now_ms);
    let matches = probe_semantic_matches(&registry, query, now_ms, DEMO_EPOCH, DEMO_APP_VERSION);
    let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;

    if json {
        let matches_json = matches
            .iter()
            .map(format_match_json)
            .collect::<Vec<_>>()
            .join(",");
        println!(
            "{{\"command\":\"probe\",\"ok\":true,\"query\":\"{}\",\"matches\":[{matches_json}],\"match_count\":{},\"backend\":\"{backend}\",\"task_success\":true,\"action_latency_ms\":{elapsed_ms:.3},\"dirty_rect_hit\":{dirty_rect_hit},\"dirty_tiles_count\":{dirty_tiles_count},\"preempted\":false,\"abstained\":false,\"simulated\":{simulated}}}",
            json_escape(query),
            matches.len(),
        );
    } else {
        println!(
            "probe: ok backend={backend} simulated={simulated} query={query:?} match_count={} dirty_rect_hit={dirty_rect_hit} dirty_tiles_count={dirty_tiles_count} latency_ms={elapsed_ms:.3}",
            matches.len()
        );
    }
    ExitCode::SUCCESS
}
