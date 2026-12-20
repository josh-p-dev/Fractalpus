//! `cul_cli` — scoped CLI for Fractalpus CUL perception, topology, capture,
//! semantic probe, kill-switch control, and owned-window operator demo.
//!
//! Pure `std` + `fractalpus_cul` (no external JSON/CLI crates).

use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use fractalpus_cul::perception::dirty_tiles::DirtyTileIndex;
use fractalpus_cul::perception::semantic_registry::{
    LayoutAnchor, SemanticTargetEntry, SemanticTargetKey, SemanticTargetRegistry,
};
use fractalpus_cul::perception::snapshot::{Rect, SurfaceSnapshot, Transform2D};
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_cul::platform::topology::{query_live_topology, DisplayStatus, MonitorInfo};

const DEFAULT_KILL_SWITCH_PATH: &str = ".ops/cul_kill_switch";
const KILL_SWITCH_ENV_VAR: &str = "FRACTALPUS_CUL_KILL_SWITCH";
const TILE_SIZE: u32 = 32;
const DEMO_APP_ID: &str = "fractalpus.cul.cli";
const DEMO_APP_VERSION: u64 = 1;
const DEMO_EPOCH: u64 = 1;
const DEMO_TTL_MS: u64 = 60_000;
#[cfg(all(windows, feature = "windows_live"))]
const MAX_LEASE_TTL_SEC: u64 = 5;
#[cfg(all(windows, feature = "windows_live"))]
const OPERATOR_LEASE_TTL_MS: u64 = MAX_LEASE_TTL_SEC * 1_000;

#[derive(Debug, Clone, PartialEq, Eq)]
enum KillSwitchAction {
    Status,
    Engage,
    Clear,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum HwndArg {
    OwnedDemo,
    Numeric(isize),
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum Command {
    Status {
        json: bool,
        kill_switch_path: PathBuf,
    },
    Topology {
        json: bool,
        kill_switch_path: PathBuf,
    },
    Capture {
        json: bool,
        hwnd: HwndArg,
        kill_switch_path: PathBuf,
    },
    Probe {
        json: bool,
        text: String,
        hwnd: Option<HwndArg>,
        simulate: bool,
        kill_switch_path: PathBuf,
    },
    Operator {
        json: bool,
        owned_window_demo: bool,
        kill_switch_path: PathBuf,
    },
    KillSwitch {
        json: bool,
        action: KillSwitchAction,
        path: PathBuf,
    },
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct CliError {
    message: String,
    json: bool,
}

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    match parse_args(&args) {
        Ok(cmd) => run_command(cmd),
        Err(err) => {
            if err.json {
                println!(
                    "{{\"ok\":false,\"abstained\":true,\"reason\":\"{}\"}}",
                    json_escape(&err.message)
                );
            } else {
                eprintln!("error: {}", err.message);
            }
            ExitCode::from(2)
        }
    }
}

fn parse_args(args: &[String]) -> Result<Command, CliError> {
    let has_json = args.iter().any(|a| a == "--json");
    let make_err = |msg: &str| CliError {
        message: msg.to_string(),
        json: has_json,
    };

    let Some(subcmd) = args.first().map(String::as_str) else {
        return Err(make_err(
            "missing subcommand (expected: status|topology|capture|probe|operator|kill-switch)",
        ));
    };
    let rest = &args[1..];

    match subcmd {
        "status" => {
            let mut json = false;
            let mut kill_switch_path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);
            let mut i = 0;
            while i < rest.len() {
                match rest[i].as_str() {
                    "--json" => json = true,
                    "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    other => return Err(make_err(&format!("unknown flag for status: {other}"))),
                }
                i += 1;
            }
            Ok(Command::Status {
                json,
                kill_switch_path,
            })
        }
        "topology" => {
            let mut json = false;
            let mut kill_switch_path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);
            let mut i = 0;
            while i < rest.len() {
                match rest[i].as_str() {
                    "--json" => json = true,
                    "--kill-switch" | "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    other => return Err(make_err(&format!("unknown flag for topology: {other}"))),
                }
                i += 1;
            }
            Ok(Command::Topology {
                json,
                kill_switch_path,
            })
        }
        "capture" => {
            let mut json = false;
            let mut hwnd: Option<HwndArg> = None;
            let mut kill_switch_path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);
            let mut i = 0;
            while i < rest.len() {
                match rest[i].as_str() {
                    "--json" => json = true,
                    "--hwnd" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --hwnd"))?;
                        hwnd = Some(parse_hwnd_arg(val).map_err(|e| make_err(&e))?);
                    }
                    "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    other => return Err(make_err(&format!("unknown flag for capture: {other}"))),
                }
                i += 1;
            }
            let hwnd = hwnd.ok_or_else(|| make_err("missing required flag --hwnd"))?;
            Ok(Command::Capture {
                json,
                hwnd,
                kill_switch_path,
            })
        }
        "probe" => {
            let mut json = false;
            let mut text: Option<String> = None;
            let mut hwnd: Option<HwndArg> = None;
            let mut simulate = false;
            let mut kill_switch_path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);
            let mut i = 0;
            while i < rest.len() {
                match rest[i].as_str() {
                    "--json" => json = true,
                    "--simulate" => simulate = true,
                    "--text" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --text"))?;
                        text = Some(val.clone());
                    }
                    "--hwnd" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --hwnd"))?;
                        hwnd = Some(parse_hwnd_arg(val).map_err(|e| make_err(&e))?);
                    }
                    "--kill-switch" | "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    other => return Err(make_err(&format!("unknown flag for probe: {other}"))),
                }
                i += 1;
            }
            let text = text.ok_or_else(|| make_err("missing required flag --text"))?;
            Ok(Command::Probe {
                json,
                text,
                hwnd,
                simulate,
                kill_switch_path,
            })
        }
        "operator" => {
            let mut json = false;
            let mut owned_window_demo = false;
            let mut kill_switch_path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);
            let mut i = 0;
            while i < rest.len() {
                match rest[i].as_str() {
                    "--json" => json = true,
                    "--owned-window-demo" => owned_window_demo = true,
                    "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    other => return Err(make_err(&format!("unknown flag for operator: {other}"))),
                }
                i += 1;
            }
            Ok(Command::Operator {
                json,
                owned_window_demo,
                kill_switch_path,
            })
        }
        "kill-switch" => {
            let mut json = false;
            let mut action: Option<KillSwitchAction> = None;
            let mut path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);
            let mut i = 0;
            while i < rest.len() {
                match rest[i].as_str() {
                    "--json" => json = true,
                    "--path" | "--kill-switch-path" => {
                        i += 1;
                        let val = rest
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --path"))?;
                        path = PathBuf::from(val);
                    }
                    "status" if action.is_none() => action = Some(KillSwitchAction::Status),
                    "engage" if action.is_none() => action = Some(KillSwitchAction::Engage),
                    "clear" if action.is_none() => action = Some(KillSwitchAction::Clear),
                    other => {
                        return Err(make_err(&format!(
                            "unknown argument for kill-switch: {other}"
                        )))
                    }
                }
                i += 1;
            }
            let action = action.ok_or_else(|| {
                make_err("missing action for kill-switch (expected: status|engage|clear)")
            })?;
            Ok(Command::KillSwitch { json, action, path })
        }
        other => Err(make_err(&format!("unknown subcommand: {other}"))),
    }
}

fn parse_hwnd_arg(raw: &str) -> Result<HwndArg, String> {
    if raw == "owned-demo" {
        return Ok(HwndArg::OwnedDemo);
    }
    if let Some(hex) = raw.strip_prefix("0x").or_else(|| raw.strip_prefix("0X")) {
        let val = isize::from_str_radix(hex, 16)
            .map_err(|_| format!("invalid hex hwnd value: {raw}"))?;
        return Ok(HwndArg::Numeric(val));
    }
    let val = raw
        .parse::<isize>()
        .map_err(|_| format!("invalid hwnd value: {raw} (expected owned-demo or integer)"))?;
    Ok(HwndArg::Numeric(val))
}

fn run_command(cmd: Command) -> ExitCode {
    match cmd {
        Command::Status {
            json,
            kill_switch_path,
        } => cmd_status(json, &kill_switch_path),
        Command::Topology {
            json,
            kill_switch_path,
        } => cmd_topology(json, &kill_switch_path),
        Command::Capture {
            json,
            hwnd,
            kill_switch_path,
        } => cmd_capture(json, hwnd, &kill_switch_path),
        Command::Probe {
            json,
            text,
            hwnd,
            simulate,
            kill_switch_path,
        } => cmd_probe(json, &text, hwnd, simulate, &kill_switch_path),
        Command::Operator {
            json,
            owned_window_demo,
            kill_switch_path,
        } => cmd_operator(json, owned_window_demo, &kill_switch_path),
        Command::KillSwitch { json, action, path } => cmd_kill_switch(json, action, &path),
    }
}

fn cmd_status(json: bool, kill_switch_path: &Path) -> ExitCode {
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

fn cmd_topology(json: bool, kill_switch_path: &Path) -> ExitCode {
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

fn cmd_capture(json: bool, hwnd: HwndArg, kill_switch_path: &Path) -> ExitCode {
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
        win_live::run_capture(json, hwnd)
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

#[derive(Debug, Clone, PartialEq, Eq)]
enum ProbeMode {
    LiveOwnedDemo,
    SimulatedFixture,
}

fn decide_probe_mode(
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

fn emit_probe_abstain(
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

fn cmd_probe(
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
                match win_live::capture_owned_demo_once(&mut tile_index) {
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

fn cmd_operator(json: bool, owned_window_demo: bool, kill_switch_path: &Path) -> ExitCode {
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
        win_live::run_operator_demo(json, kill_switch_path)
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

fn cmd_kill_switch(json: bool, action: KillSwitchAction, path: &Path) -> ExitCode {
    let action_name = match action {
        KillSwitchAction::Status => "status",
        KillSwitchAction::Engage => "engage",
        KillSwitchAction::Clear => "clear",
    };

    let result = match action {
        KillSwitchAction::Status => Ok(path.exists()),
        KillSwitchAction::Engage => engage_kill_switch(path).map(|()| true),
        KillSwitchAction::Clear => clear_kill_switch(path).map(|()| false),
    };

    let path_str = path.to_string_lossy();
    match result {
        Ok(engaged) => {
            if json {
                println!(
                    "{{\"command\":\"kill-switch\",\"action\":\"{action_name}\",\"path\":\"{}\",\"engaged\":{engaged},\"ok\":true}}",
                    json_escape(&path_str)
                );
            } else {
                println!("kill-switch {action_name}: path={path_str} engaged={engaged}");
            }
            ExitCode::SUCCESS
        }
        Err(err) => {
            let reason = err.to_string();
            if json {
                println!(
                    "{{\"command\":\"kill-switch\",\"action\":\"{action_name}\",\"path\":\"{}\",\"engaged\":{},\"ok\":false,\"reason\":\"{}\"}}",
                    json_escape(&path_str),
                    path.exists(),
                    json_escape(&reason)
                );
            } else {
                eprintln!("kill-switch {action_name} failed: {reason}");
            }
            ExitCode::from(2)
        }
    }
}

fn env_kill_switch_active() -> bool {
    match env::var(KILL_SWITCH_ENV_VAR) {
        Ok(val) => matches!(val.as_str(), "1" | "true" | "TRUE"),
        Err(_) => false,
    }
}

fn is_kill_switch_engaged(path: &Path) -> bool {
    path.exists() || env_kill_switch_active()
}

fn engage_kill_switch(path: &Path) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent)?;
        }
    }
    let tmp_name = format!(
        ".{}.tmp.{}",
        path.file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("cul_kill_switch"),
        std::process::id()
    );
    let tmp_path = match path.parent() {
        Some(parent) if !parent.as_os_str().is_empty() => parent.join(tmp_name),
        _ => PathBuf::from(tmp_name),
    };
    fs::write(&tmp_path, b"engaged\n")?;
    if let Err(err) = fs::rename(&tmp_path, path) {
        let _ = fs::remove_file(&tmp_path);
        return Err(err);
    }
    Ok(())
}

fn clear_kill_switch(path: &Path) -> std::io::Result<()> {
    match fs::remove_file(path) {
        Ok(()) => Ok(()),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(err) => Err(err),
    }
}

#[cfg(any(test, all(windows, feature = "windows_live")))]
fn bgra_to_rgba(bgra: &[u8]) -> Vec<u8> {
    let mut rgba = Vec::with_capacity(bgra.len());
    for px in bgra.chunks_exact(4) {
        rgba.push(px[2]); // R
        rgba.push(px[1]); // G
        rgba.push(px[0]); // B
        rgba.push(px[3]); // A
    }
    rgba
}

fn make_snapshot(
    width: u32,
    height: u32,
    pixels_rgba: Vec<u8>,
    scope: &str,
    surface_revision: u64,
) -> SurfaceSnapshot {
    SurfaceSnapshot {
        session_id: 1,
        permitted_scope: scope.to_string(),
        display_topology_gen: 1,
        window_lifetime_id: 1,
        surface_revision,
        transform: Transform2D {
            origin_x: 0,
            origin_y: 0,
            scale_dpi: 1000,
            rotation_quarter_turns: 0,
        },
        binding_id: 1,
        record_revision: surface_revision,
        captured_at_us: now_epoch_ms().saturating_mul(1000),
        freshness_ttl_us: 60_000_000,
        move_rects: Vec::new(),
        dirty_rects: Vec::new(),
        width,
        height,
        pixels_rgba,
        invalidation_causes: Vec::new(),
    }
}

fn index_fixture_frame(tile_index: &mut DirtyTileIndex) -> (&'static str, bool, usize) {
    let width = 128u32;
    let height = 96u32;
    let mut pixels = vec![0u8; (width as usize) * (height as usize) * 4];
    for chunk in pixels.chunks_exact_mut(4) {
        chunk[0] = 32;
        chunk[1] = 96;
        chunk[2] = 180;
        chunk[3] = 255;
    }
    let snap = make_snapshot(width, height, pixels, "fixture:probe", 1);
    match tile_index.index_snapshot(&snap) {
        Ok(summary) => (
            "perception_fixture",
            !summary.dirty_tiles.is_empty(),
            summary.dirty_tiles.len(),
        ),
        Err(_) => ("perception_fixture", false, 0),
    }
}

const KNOWN_TARGETS: &[(&str, &str, Rect, LayoutAnchor, u64)] = &[
    (
        "Submit",
        "button",
        Rect {
            x: 16,
            y: 16,
            width: 88,
            height: 32,
        },
        LayoutAnchor {
            x_milli: 50,
            y_milli: 67,
            width_milli: 275,
            height_milli: 133,
        },
        0x1001,
    ),
    (
        "Cancel",
        "button",
        Rect {
            x: 112,
            y: 16,
            width: 88,
            height: 32,
        },
        LayoutAnchor {
            x_milli: 350,
            y_milli: 67,
            width_milli: 275,
            height_milli: 133,
        },
        0x1002,
    ),
    (
        "OK",
        "button",
        Rect {
            x: 208,
            y: 16,
            width: 64,
            height: 32,
        },
        LayoutAnchor {
            x_milli: 650,
            y_milli: 67,
            width_milli: 200,
            height_milli: 133,
        },
        0x1003,
    ),
    (
        "Apply",
        "button",
        Rect {
            x: 16,
            y: 64,
            width: 88,
            height: 32,
        },
        LayoutAnchor {
            x_milli: 50,
            y_milli: 267,
            width_milli: 275,
            height_milli: 133,
        },
        0x1004,
    ),
    (
        "Owned Demo Canvas",
        "canvas",
        Rect {
            x: 0,
            y: 0,
            width: 320,
            height: 240,
        },
        LayoutAnchor {
            x_milli: 0,
            y_milli: 0,
            width_milli: 1000,
            height_milli: 1000,
        },
        0x2001,
    ),
    (
        "Owned Demo Button",
        "button",
        Rect {
            x: 100,
            y: 96,
            width: 120,
            height: 48,
        },
        LayoutAnchor {
            x_milli: 312,
            y_milli: 400,
            width_milli: 375,
            height_milli: 200,
        },
        0x2002,
    ),
];

fn build_semantic_registry(now_ms: u64) -> SemanticTargetRegistry {
    let registry = SemanticTargetRegistry::new();
    for &(label, role, rect, anchor, fp) in KNOWN_TARGETS {
        let key = SemanticTargetKey {
            app_id: DEMO_APP_ID.to_string(),
            role: role.to_string(),
            name_hash: SemanticTargetKey::hash_name(label),
            layout_anchor: anchor,
            visual_fingerprint: fp,
        };
        registry.upsert(SemanticTargetEntry {
            key,
            rect,
            confidence_milli: 950,
            app_version: DEMO_APP_VERSION,
            snapshot_epoch: DEMO_EPOCH,
            inserted_at_ms: now_ms,
            ttl_ms: DEMO_TTL_MS,
            label: Some(label.to_string()),
        });
    }
    registry
}

fn probe_semantic_matches(
    registry: &SemanticTargetRegistry,
    query: &str,
    now_ms: u64,
    epoch: u64,
    app_version: u64,
) -> Vec<SemanticTargetEntry> {
    let query_lower = query.to_ascii_lowercase();
    let query_hash = SemanticTargetKey::hash_name(query);
    let mut matches = Vec::new();
    for &(label, role, _rect, anchor, fp) in KNOWN_TARGETS {
        let key = SemanticTargetKey {
            app_id: DEMO_APP_ID.to_string(),
            role: role.to_string(),
            name_hash: SemanticTargetKey::hash_name(label),
            layout_anchor: anchor,
            visual_fingerprint: fp,
        };
        let is_exact = key.name_hash == query_hash;
        let is_substr = !query_lower.is_empty() && label.to_ascii_lowercase().contains(&query_lower);
        if is_exact || is_substr {
            if let Some(entry) = registry.lookup(&key, now_ms, epoch, app_version) {
                matches.push(entry);
            }
        }
    }
    matches
}

fn format_match_json(entry: &SemanticTargetEntry) -> String {
    let label = entry.label.as_deref().unwrap_or("");
    format!(
        "{{\"label\":\"{}\",\"role\":\"{}\",\"name_hash\":\"0x{:016x}\",\"rect\":{{\"x\":{},\"y\":{},\"width\":{},\"height\":{}}},\"confidence_milli\":{}}}",
        json_escape(label),
        json_escape(&entry.key.role),
        entry.key.name_hash,
        entry.rect.x,
        entry.rect.y,
        entry.rect.width,
        entry.rect.height,
        entry.confidence_milli,
    )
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

fn now_epoch_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

/// RFC-8259 JSON string escaper (output has no surrounding quotes and no raw newlines).
fn json_escape(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for ch in input.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out
}

#[cfg(all(windows, feature = "windows_live"))]
mod win_live {
    use std::path::Path;
    use std::process::ExitCode;
    use std::sync::atomic::{AtomicU32, AtomicU64, Ordering};
    use std::sync::Arc;
    use std::thread;
    use std::time::{Duration, Instant};

    use windows::core::PCWSTR;
    use windows::Win32::Foundation::{COLORREF, HWND, LPARAM, LRESULT, RECT, WPARAM};
    use windows::Win32::Graphics::Gdi::{
        BeginPaint, CreateSolidBrush, DeleteObject, EndPaint, FillRect, InvalidateRect,
        UpdateWindow, HBRUSH, HDC, PAINTSTRUCT,
    };
    use windows::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GetClientRect,
        GetWindowLongPtrW, PeekMessageW, PostMessageW, RegisterClassW, SetWindowLongPtrW,
        ShowWindow, TranslateMessage, UnregisterClassW, CW_USEDEFAULT, GWLP_USERDATA, MSG,
        PM_REMOVE, SW_SHOWNOACTIVATE, WM_CHAR, WM_ERASEBKGND, WM_KEYDOWN, WM_KEYUP,
        WM_LBUTTONDOWN, WM_LBUTTONUP, WM_PAINT, WNDCLASSW, WS_OVERLAPPEDWINDOW,
    };

    use fractalpus_cul::perception::dirty_tiles::DirtyTileIndex;
    use fractalpus_cul::platform::dxgi_win::{CaptureBackendKind, WinDxgiDuplicationSource};
    use fractalpus_cul::platform::interrupt_win::{WinHumanInterruptSource, WinInterruptConfig};
    use fractalpus_cul::platform::HumanInterruptSource;
    use fractalpus_cul::seat::arbiter::SeatArbiter;
    use fractalpus_cul::seat::types::{
        FixtureScope, GestureKind, InterruptEvent, Observation, Proposal,
    };

    use super::{
        bgra_to_rgba, build_semantic_registry, json_escape, make_snapshot, now_epoch_ms,
        probe_semantic_matches, HwndArg, DEMO_APP_VERSION, DEMO_EPOCH, OPERATOR_LEASE_TTL_MS,
        TILE_SIZE,
    };

    static CLASS_COUNTER: AtomicU64 = AtomicU64::new(1);

    const COLOR_BLUE: u32 = rgb_to_colorref(32, 96, 180);
    const COLOR_ORANGE: u32 = rgb_to_colorref(220, 80, 40);
    const COLOR_GREEN: u32 = rgb_to_colorref(40, 180, 96);
    const COLOR_PURPLE: u32 = rgb_to_colorref(150, 60, 200);
    const COLOR_TEAL: u32 = rgb_to_colorref(30, 165, 175);

    const fn rgb_to_colorref(r: u8, g: u8, b: u8) -> u32 {
        (r as u32) | ((g as u32) << 8) | ((b as u32) << 16)
    }

    struct WindowState {
        colorref: AtomicU32,
        clicks: AtomicU32,
        keys: AtomicU32,
    }

    struct OwnedDemoWindow {
        hwnd: HWND,
        class_name_w: Vec<u16>,
        state: Arc<WindowState>,
    }

    impl OwnedDemoWindow {
        fn create(initial_color: u32, title: &str) -> Result<Self, String> {
            let seq = CLASS_COUNTER.fetch_add(1, Ordering::Relaxed);
            let class_name = format!("FractalpusCulDemo_{}_{}", std::process::id(), seq);
            let class_name_w: Vec<u16> = class_name.encode_utf16().chain(Some(0)).collect();
            let title_w: Vec<u16> = title.encode_utf16().chain(Some(0)).collect();

            let hinstance = unsafe { GetModuleHandleW(None) }
                .map_err(|e| format!("GetModuleHandleW failed: {e}"))?;

            let wc = WNDCLASSW {
                lpfnWndProc: Some(demo_wnd_proc),
                hInstance: hinstance.into(),
                lpszClassName: PCWSTR(class_name_w.as_ptr()),
                ..Default::default()
            };

            let atom = unsafe { RegisterClassW(&wc) };
            if atom == 0 {
                return Err("RegisterClassW failed".to_string());
            }

            let hwnd = unsafe {
                CreateWindowExW(
                    Default::default(),
                    PCWSTR(class_name_w.as_ptr()),
                    PCWSTR(title_w.as_ptr()),
                    WS_OVERLAPPEDWINDOW,
                    CW_USEDEFAULT,
                    CW_USEDEFAULT,
                    320,
                    240,
                    None,
                    None,
                    hinstance,
                    None,
                )
            }
            .map_err(|e| {
                unsafe {
                    let _ = UnregisterClassW(PCWSTR(class_name_w.as_ptr()), hinstance);
                }
                format!("CreateWindowExW failed: {e}")
            })?;

            let state = Arc::new(WindowState {
                colorref: AtomicU32::new(initial_color),
                clicks: AtomicU32::new(0),
                keys: AtomicU32::new(0),
            });

            let state_ptr = Arc::into_raw(Arc::clone(&state)) as isize;
            unsafe {
                SetWindowLongPtrW(hwnd, GWLP_USERDATA, state_ptr);
                let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
                let _ = UpdateWindow(hwnd);
            }
            pump_messages();

            Ok(Self {
                hwnd,
                class_name_w,
                state,
            })
        }

        fn hwnd_isize(&self) -> isize {
            self.hwnd.0 as isize
        }

        fn set_color_and_repaint(&self, colorref: u32) {
            self.state.colorref.store(colorref, Ordering::SeqCst);
            unsafe {
                let _ = InvalidateRect(self.hwnd, None, true);
                let _ = UpdateWindow(self.hwnd);
            }
            pump_messages();
        }

        fn client_center(&self) -> (i32, i32) {
            let mut rect = RECT::default();
            if unsafe { GetClientRect(self.hwnd, &mut rect).is_ok() } {
                let w = (rect.right - rect.left).max(1);
                let h = (rect.bottom - rect.top).max(1);
                (w / 2, h / 2)
            } else {
                (80, 60)
            }
        }

        fn check_preemption_and_lease(
            interrupt: &mut WinHumanInterruptSource,
            arbiter: &mut SeatArbiter,
            lease_expires_us: u64,
        ) -> Result<(), (bool, &'static str)> {
            let now_us = now_epoch_ms().saturating_mul(1000);
            if now_us >= lease_expires_us {
                arbiter.interrupt(InterruptEvent::Cancel);
                return Err((false, "lease_expired"));
            }
            if let Some(sample) = interrupt.poll_interrupt() {
                if interrupt.should_revoke_generation(&sample) {
                    let event = if sample.takeover_detected {
                        InterruptEvent::HumanTakeover
                    } else {
                        InterruptEvent::Cancel
                    };
                    arbiter.interrupt(event);
                    let reason = if sample.takeover_detected {
                        "human_takeover_detected"
                    } else {
                        "interrupt_revoked_generation"
                    };
                    return Err((true, reason));
                }
            }
            Ok(())
        }

        fn post_click_and_key(
            &self,
            interrupt: &mut WinHumanInterruptSource,
            arbiter: &mut SeatArbiter,
            lease_expires_us: u64,
        ) -> Result<(), (bool, String)> {
            Self::check_preemption_and_lease(interrupt, arbiter, lease_expires_us)
                .map_err(|(p, r)| (p, r.to_string()))?;
            let (cx, cy) = self.client_center();
            let lparam = LPARAM((((cy as u16) as isize) << 16) | ((cx as u16) as isize));
            unsafe {
                PostMessageW(self.hwnd, WM_LBUTTONDOWN, WPARAM(1), lparam)
                    .map_err(|e| (false, format!("PostMessageW WM_LBUTTONDOWN failed: {e}")))?;
                PostMessageW(self.hwnd, WM_LBUTTONUP, WPARAM(0), lparam)
                    .map_err(|e| (false, format!("PostMessageW WM_LBUTTONUP failed: {e}")))?;
            }
            Self::check_preemption_and_lease(interrupt, arbiter, lease_expires_us)
                .map_err(|(p, r)| (p, r.to_string()))?;
            unsafe {
                PostMessageW(self.hwnd, WM_KEYDOWN, WPARAM(0x41), LPARAM(0))
                    .map_err(|e| (false, format!("PostMessageW WM_KEYDOWN failed: {e}")))?;
                PostMessageW(self.hwnd, WM_CHAR, WPARAM('A' as usize), LPARAM(0))
                    .map_err(|e| (false, format!("PostMessageW WM_CHAR failed: {e}")))?;
                PostMessageW(self.hwnd, WM_KEYUP, WPARAM(0x41), LPARAM(0))
                    .map_err(|e| (false, format!("PostMessageW WM_KEYUP failed: {e}")))?;
            }
            pump_messages();
            thread::sleep(Duration::from_millis(20));
            pump_messages();
            unsafe {
                let _ = InvalidateRect(self.hwnd, None, true);
                let _ = UpdateWindow(self.hwnd);
            }
            pump_messages();
            Ok(())
        }

        fn clicks(&self) -> u32 {
            self.state.clicks.load(Ordering::SeqCst)
        }

        fn keys(&self) -> u32 {
            self.state.keys.load(Ordering::SeqCst)
        }
    }

    impl Drop for OwnedDemoWindow {
        fn drop(&mut self) {
            unsafe {
                let ptr = SetWindowLongPtrW(self.hwnd, GWLP_USERDATA, 0);
                let _ = DestroyWindow(self.hwnd);
                if ptr != 0 {
                    let _ = Arc::from_raw(ptr as *const WindowState);
                }
                if let Ok(hinstance) = GetModuleHandleW(None) {
                    let _ = UnregisterClassW(PCWSTR(self.class_name_w.as_ptr()), hinstance);
                }
            }
        }
    }

    fn cycle_color(clicks: u32, keys: u32) -> u32 {
        match (clicks.wrapping_add(keys)) % 4 {
            0 => COLOR_ORANGE,
            1 => COLOR_GREEN,
            2 => COLOR_PURPLE,
            _ => COLOR_TEAL,
        }
    }

    unsafe extern "system" fn demo_wnd_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        let state_ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *const WindowState;
        match msg {
            WM_ERASEBKGND => LRESULT(1),
            WM_PAINT => {
                let mut ps = PAINTSTRUCT::default();
                let hdc: HDC = BeginPaint(hwnd, &mut ps);
                if !hdc.0.is_null() {
                    let mut rect = RECT::default();
                    if GetClientRect(hwnd, &mut rect).is_err() {
                        rect = ps.rcPaint;
                    }
                    let color = if !state_ptr.is_null() {
                        (*state_ptr).colorref.load(Ordering::SeqCst)
                    } else {
                        COLOR_BLUE
                    };
                    let brush: HBRUSH = CreateSolidBrush(COLORREF(color));
                    if !brush.0.is_null() {
                        FillRect(hdc, &rect, brush);
                        let _ = DeleteObject(brush);
                    }
                }
                let _ = EndPaint(hwnd, &ps);
                LRESULT(0)
            }
            WM_LBUTTONDOWN => {
                if !state_ptr.is_null() {
                    let state = &*state_ptr;
                    let c = state.clicks.fetch_add(1, Ordering::SeqCst) + 1;
                    let k = state.keys.load(Ordering::SeqCst);
                    state.colorref.store(cycle_color(c, k), Ordering::SeqCst);
                    let _ = InvalidateRect(hwnd, None, true);
                }
                LRESULT(0)
            }
            WM_LBUTTONUP | WM_CHAR | WM_KEYUP => LRESULT(0),
            WM_KEYDOWN => {
                if !state_ptr.is_null() {
                    let state = &*state_ptr;
                    let k = state.keys.fetch_add(1, Ordering::SeqCst) + 1;
                    let c = state.clicks.load(Ordering::SeqCst);
                    state.colorref.store(cycle_color(c, k), Ordering::SeqCst);
                    let _ = InvalidateRect(hwnd, None, true);
                }
                LRESULT(0)
            }
            _ => DefWindowProcW(hwnd, msg, wparam, lparam),
        }
    }

    fn pump_messages() {
        let mut msg = MSG::default();
        while unsafe { PeekMessageW(&mut msg, None, 0, 0, PM_REMOVE).as_bool() } {
            unsafe {
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }
    }

    fn backend_kind_str(kind: CaptureBackendKind) -> &'static str {
        match kind {
            CaptureBackendKind::DxgiDuplication => "dxgi_duplication",
            CaptureBackendKind::WindowBitBlt => "window_bitblt",
        }
    }

    pub fn capture_owned_demo_once(tile_index: &mut DirtyTileIndex) -> Result<(bool, usize), String> {
        let win = OwnedDemoWindow::create(COLOR_BLUE, "Fractalpus CUL Probe Demo")?;
        let mut source = WinDxgiDuplicationSource::new_for_hwnd("owned-demo", win.hwnd_isize(), 1)
            .map_err(|e| e.to_string())?;
        let frame = source.capture_pixels().map_err(|e| e.to_string())?;
        let rgba = bgra_to_rgba(&frame.bgra_pixels);
        let snap = make_snapshot(frame.frame.width, frame.frame.height, rgba, "owned-demo", 1);
        let summary = tile_index.index_snapshot(&snap).map_err(|e| e.to_string())?;
        Ok((!summary.dirty_tiles.is_empty(), summary.dirty_tiles.len()))
    }

    pub fn run_capture(json: bool, hwnd: HwndArg) -> ExitCode {
        let start = Instant::now();
        match hwnd {
            HwndArg::OwnedDemo => {
                let win = match OwnedDemoWindow::create(COLOR_BLUE, "Fractalpus CUL Capture Demo") {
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

    pub fn run_operator_demo(json: bool, kill_switch_path: &Path) -> ExitCode {
        let start = Instant::now();
        let mut interrupt = WinHumanInterruptSource::new(WinInterruptConfig {
            kill_switch_path: Some(kill_switch_path.to_path_buf()),
            env_kill_var: Some(super::KILL_SWITCH_ENV_VAR.to_string()),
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

        let win = match OwnedDemoWindow::create(COLOR_BLUE, "Fractalpus CUL Operator Demo") {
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
            run_id: format!("cul_cli_demo_{}", std::process::id()),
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
            agent_id: "cul_cli".to_string(),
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
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(items: &[&str]) -> Vec<String> {
        items.iter().map(|v| (*v).to_string()).collect()
    }

    #[test]
    fn parses_status_and_json_flag_order() {
        let cmd1 = parse_args(&s(&["status", "--json", "--kill-switch-path", "a/b"])).unwrap();
        assert_eq!(
            cmd1,
            Command::Status {
                json: true,
                kill_switch_path: PathBuf::from("a/b"),
            }
        );

        let cmd2 = parse_args(&s(&["status", "--kill-switch-path", "x/y", "--json"])).unwrap();
        assert_eq!(
            cmd2,
            Command::Status {
                json: true,
                kill_switch_path: PathBuf::from("x/y"),
            }
        );
    }

    #[test]
    fn parses_capture_and_rejects_unknown_subcommand() {
        let cmd = parse_args(&s(&["capture", "--hwnd", "owned-demo", "--json"])).unwrap();
        assert_eq!(
            cmd,
            Command::Capture {
                json: true,
                hwnd: HwndArg::OwnedDemo,
                kill_switch_path: PathBuf::from(DEFAULT_KILL_SWITCH_PATH),
            }
        );

        let hex = parse_args(&s(&["capture", "--hwnd", "0x1A"])).unwrap();
        assert_eq!(
            hex,
            Command::Capture {
                json: false,
                hwnd: HwndArg::Numeric(0x1A),
                kill_switch_path: PathBuf::from(DEFAULT_KILL_SWITCH_PATH),
            }
        );

        let err = parse_args(&s(&["bogus", "--json"])).unwrap_err();
        assert!(err.json);
        assert!(err.message.contains("unknown subcommand"));
    }

    #[test]
    fn json_escape_handles_rfc8259_characters() {
        let raw = "a\"b\\c\nd\re\tf\u{08}\u{0c}\u{01}";
        let escaped = json_escape(raw);
        assert_eq!(escaped, "a\\\"b\\\\c\\nd\\re\\tf\\b\\f\\u0001");
        assert!(!escaped.contains('\n'));
        assert!(!escaped.contains('\r'));
    }

    #[test]
    fn kill_switch_lifecycle_in_temp_dir() {
        let dir = env::temp_dir().join(format!(
            "fractalpus_cul_cli_test_{}_{}",
            std::process::id(),
            now_epoch_ms()
        ));
        let path = dir.join("nested").join("cul_kill_switch");
        assert!(!path.exists());

        engage_kill_switch(&path).unwrap();
        assert!(path.exists());
        assert_eq!(fs::read_to_string(&path).unwrap(), "engaged\n");

        clear_kill_switch(&path).unwrap();
        assert!(!path.exists());
        // Idempotent clear.
        clear_kill_switch(&path).unwrap();

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn probe_semantic_matching_and_dirty_tile_indexing() {
        let mut idx = DirtyTileIndex::new(TILE_SIZE).unwrap();
        let (backend, dirty_hit, dirty_count) = index_fixture_frame(&mut idx);
        assert_eq!(backend, "perception_fixture");
        assert!(dirty_hit);
        assert!(dirty_count > 0);

        let now_ms = now_epoch_ms();
        let reg = build_semantic_registry(now_ms);
        let hits = probe_semantic_matches(&reg, "submit", now_ms, DEMO_EPOCH, DEMO_APP_VERSION);
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].label.as_deref(), Some("Submit"));

        let btn_hits =
            probe_semantic_matches(&reg, "Owned Demo Button", now_ms, DEMO_EPOCH, DEMO_APP_VERSION);
        assert_eq!(btn_hits.len(), 1);
    }

    #[test]
    fn bgra_to_rgba_swaps_red_and_blue() {
        let bgra = [10u8, 20u8, 30u8, 255u8, 1u8, 2u8, 3u8, 128u8];
        let rgba = bgra_to_rgba(&bgra);
        assert_eq!(rgba, vec![30u8, 20u8, 10u8, 255u8, 3u8, 2u8, 1u8, 128u8]);
    }

    #[test]
    fn probe_numeric_hwnd_without_simulate_abstains() {
        let hwnd = HwndArg::Numeric(0);
        // Without --simulate, live probe on numeric hwnd must abstain (never return fixture targets).
        assert_eq!(
            decide_probe_mode(Some(&hwnd), false, false, true),
            Err(("windows_live", "live_hwnd_semantic_probe_unsupported"))
        );
        assert_eq!(
            decide_probe_mode(Some(&hwnd), false, false, false),
            Err(("none", "windows_live_unavailable_without_simulate"))
        );
        assert_eq!(
            decide_probe_mode(None, false, false, true),
            Err(("windows_live", "no_live_window_target_specified"))
        );
        // Explicit --simulate permits fixture mode.
        assert_eq!(
            decide_probe_mode(Some(&hwnd), true, false, true),
            Ok(ProbeMode::SimulatedFixture)
        );
        assert_eq!(
            decide_probe_mode(Some(&hwnd), true, true, true),
            Ok(ProbeMode::SimulatedFixture)
        );
        // Live OwnedDemo is permitted only when windows_live is compiled and kill-switch is clear.
        assert_eq!(
            decide_probe_mode(Some(&HwndArg::OwnedDemo), false, false, true),
            Ok(ProbeMode::LiveOwnedDemo)
        );
        // Kill-switch blocks non-simulated probe.
        assert_eq!(
            decide_probe_mode(Some(&HwndArg::OwnedDemo), false, true, true),
            Err(("none", "kill_switch_engaged"))
        );
    }

    #[test]
    fn parses_probe_simulate_and_kill_switch_flags() {
        let cmd = parse_args(&s(&[
            "probe",
            "--text",
            "Submit",
            "--hwnd",
            "0",
            "--simulate",
            "--kill-switch",
            "ks.flag",
            "--json",
        ]))
        .unwrap();
        assert_eq!(
            cmd,
            Command::Probe {
                json: true,
                text: "Submit".to_string(),
                hwnd: Some(HwndArg::Numeric(0)),
                simulate: true,
                kill_switch_path: PathBuf::from("ks.flag"),
            }
        );

        let topo = parse_args(&s(&["topology", "--kill-switch", "ks.flag", "--json"])).unwrap();
        assert_eq!(
            topo,
            Command::Topology {
                json: true,
                kill_switch_path: PathBuf::from("ks.flag"),
            }
        );
    }
}
