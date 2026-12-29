use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use super::types::{json_escape, KillSwitchAction, KILL_SWITCH_ENV_VAR};

pub(crate) fn cmd_kill_switch(json: bool, action: KillSwitchAction, path: &Path) -> ExitCode {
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

pub(crate) fn is_kill_switch_engaged(path: &Path) -> bool {
    path.exists() || env_kill_switch_active()
}

pub(crate) fn engage_kill_switch(path: &Path) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent)?;
        }
    }
    let tmp_name = format!(
        ".{}.tmp.{}",
        path.file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("ghost_hands_kill_switch"),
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

pub(crate) fn clear_kill_switch(path: &Path) -> std::io::Result<()> {
    match fs::remove_file(path) {
        Ok(()) => Ok(()),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(err) => Err(err),
    }
}
