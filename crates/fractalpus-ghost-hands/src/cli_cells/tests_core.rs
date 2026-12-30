use std::{env, fs, path::PathBuf};

use fractalpus_ghost_hands::perception::dirty_tiles::DirtyTileIndex;

use super::args_core::parse_args;
use super::cmd_probe::decide_probe_mode;
use super::help::{help_text, is_help_request};
use super::kill_switch::{clear_kill_switch, engage_kill_switch};
use super::semantic::{build_semantic_registry, index_fixture_frame, probe_semantic_matches};
use super::types::{
    Command, HwndArg, ProbeMode, DEFAULT_KILL_SWITCH_PATH, DEMO_APP_VERSION, DEMO_EPOCH, TILE_SIZE,
    bgra_to_rgba, json_escape, now_epoch_ms,
};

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
        "fractalpus_ghost_hands_cli_test_{}_{}",
        std::process::id(),
        now_epoch_ms()
    ));
    let path = dir.join("nested").join("ghost_hands_kill_switch");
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

#[test]
fn recognizes_help_flags_and_subcommand() {
    assert!(is_help_request(&s(&["--help"])));
    assert!(is_help_request(&s(&["-h"])));
    assert!(is_help_request(&s(&["help"])));
    assert!(!is_help_request(&s(&["status"])));
    assert!(!is_help_request(&s(&[])));
    let text = help_text();
    for sub in [
        "status",
        "topology",
        "capture",
        "probe",
        "operator",
        "kill-switch",
        "desktop-matrix",
        "input",
        "--help",
        "--version",
    ] {
        assert!(text.contains(sub), "help text missing {sub}");
    }
}
