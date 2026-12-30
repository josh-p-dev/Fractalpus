use std::path::PathBuf;

use super::args_core::parse_u64_hwnd;
use super::types::{CliError, Command, DesktopMatrixAction, DEFAULT_KILL_SWITCH_PATH};

pub(crate) fn parse_desktop_matrix_args(rest: &[String], has_json: bool) -> Result<Command, CliError> {
    let make_err = |msg: &str| CliError {
        message: msg.to_string(),
        json: has_json,
    };
    let Some(action_name) = rest.first().map(String::as_str) else {
        return Err(make_err(
            "missing action for desktop-matrix (expected: capabilities|proof|windows|watchable-inspect|watchable-move)",
        ));
    };
    let tail = &rest[1..];
    let mut json = false;
    let mut kill_switch_path = PathBuf::from(DEFAULT_KILL_SWITCH_PATH);

    match action_name {
        "capabilities" => {
            let mut i = 0;
            while i < tail.len() {
                match tail[i].as_str() {
                    "--json" => json = true,
                    "--kill-switch" | "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    other => {
                        return Err(make_err(&format!(
                            "unknown flag for desktop-matrix capabilities: {other}"
                        )))
                    }
                }
                i += 1;
            }
            Ok(Command::DesktopMatrix {
                json,
                action: DesktopMatrixAction::Capabilities,
                kill_switch_path,
            })
        }
        "proof" => {
            let mut executable = "charmap.exe".to_string();
            let mut args = Vec::new();
            let mut lease_id = "e2e".to_string();
            let mut ttl_ms: u64 = 30_000;
            let mut wait_ms: u64 = 5_000;
            let mut text = "GhostHands".to_string();
            let mut i = 0;
            while i < tail.len() {
                match tail[i].as_str() {
                    "--json" => json = true,
                    "--kill-switch" | "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    "--executable" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --executable"))?;
                        if val.trim().is_empty() {
                            return Err(make_err("--executable must not be empty"));
                        }
                        executable = val.clone();
                    }
                    "--arg" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --arg"))?;
                        args.push(val.clone());
                    }
                    "--lease-id" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --lease-id"))?;
                        if val.trim().is_empty() {
                            return Err(make_err("--lease-id must not be empty"));
                        }
                        lease_id = val.clone();
                    }
                    "--ttl-ms" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --ttl-ms"))?;
                        ttl_ms = val
                            .parse::<u64>()
                            .map_err(|_| make_err(&format!("invalid --ttl-ms: {val}")))?;
                        if ttl_ms == 0 {
                            return Err(make_err("--ttl-ms must be greater than zero"));
                        }
                    }
                    "--wait-ms" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --wait-ms"))?;
                        wait_ms = val
                            .parse::<u64>()
                            .map_err(|_| make_err(&format!("invalid --wait-ms: {val}")))?;
                    }
                    "--text" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --text"))?;
                        text = val.clone();
                    }
                    other => {
                        return Err(make_err(&format!(
                            "unknown flag for desktop-matrix proof: {other}"
                        )))
                    }
                }
                i += 1;
            }
            Ok(Command::DesktopMatrix {
                json,
                action: DesktopMatrixAction::Proof {
                    executable,
                    args,
                    lease_id,
                    ttl_ms,
                    wait_ms,
                    text,
                },
                kill_switch_path,
            })
        }
        "windows" => {
            let mut desktop_name: Option<String> = None;
            let mut title_contains: Option<String> = None;
            let mut pid: Option<u32> = None;
            let mut i = 0;
            while i < tail.len() {
                match tail[i].as_str() {
                    "--json" => json = true,
                    "--kill-switch" | "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    "--desktop-name" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --desktop-name"))?;
                        desktop_name = Some(val.clone());
                    }
                    "--title-contains" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --title-contains"))?;
                        title_contains = Some(val.clone());
                    }
                    "--pid" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --pid"))?;
                        pid = Some(
                            val.parse::<u32>()
                                .map_err(|_| make_err(&format!("invalid --pid: {val}")))?,
                        );
                    }
                    other => {
                        return Err(make_err(&format!(
                            "unknown flag for desktop-matrix windows: {other}"
                        )))
                    }
                }
                i += 1;
            }
            Ok(Command::DesktopMatrix {
                json,
                action: DesktopMatrixAction::Windows {
                    desktop_name,
                    title_contains,
                    pid,
                },
                kill_switch_path,
            })
        }
        "watchable-inspect" => {
            let mut hwnd: Option<u64> = None;
            let mut i = 0;
            while i < tail.len() {
                match tail[i].as_str() {
                    "--json" => json = true,
                    "--kill-switch" | "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    "--hwnd" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --hwnd"))?;
                        hwnd = Some(parse_u64_hwnd(val).map_err(|e| make_err(&e))?);
                    }
                    other => {
                        return Err(make_err(&format!(
                            "unknown flag for desktop-matrix watchable-inspect: {other}"
                        )))
                    }
                }
                i += 1;
            }
            let hwnd = hwnd.ok_or_else(|| make_err("missing required flag --hwnd"))?;
            Ok(Command::DesktopMatrix {
                json,
                action: DesktopMatrixAction::WatchableInspect { hwnd },
                kill_switch_path,
            })
        }
        "watchable-move" => {
            let mut hwnd: Option<u64> = None;
            let mut desktop_guid: Option<String> = None;
            let mut i = 0;
            while i < tail.len() {
                match tail[i].as_str() {
                    "--json" => json = true,
                    "--kill-switch" | "--kill-switch-path" | "--path" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --kill-switch-path"))?;
                        kill_switch_path = PathBuf::from(val);
                    }
                    "--hwnd" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --hwnd"))?;
                        hwnd = Some(parse_u64_hwnd(val).map_err(|e| make_err(&e))?);
                    }
                    "--desktop-guid" => {
                        i += 1;
                        let val = tail
                            .get(i)
                            .ok_or_else(|| make_err("missing value for --desktop-guid"))?;
                        if val.trim().is_empty() {
                            return Err(make_err("--desktop-guid must not be empty"));
                        }
                        desktop_guid = Some(val.clone());
                    }
                    other => {
                        return Err(make_err(&format!(
                            "unknown flag for desktop-matrix watchable-move: {other}"
                        )))
                    }
                }
                i += 1;
            }
            let hwnd = hwnd.ok_or_else(|| make_err("missing required flag --hwnd"))?;
            let desktop_guid =
                desktop_guid.ok_or_else(|| make_err("missing required flag --desktop-guid"))?;
            Ok(Command::DesktopMatrix {
                json,
                action: DesktopMatrixAction::WatchableMove { hwnd, desktop_guid },
                kill_switch_path,
            })
        }
        other => Err(make_err(&format!(
            "unknown action for desktop-matrix: {other}"
        ))),
    }
}
