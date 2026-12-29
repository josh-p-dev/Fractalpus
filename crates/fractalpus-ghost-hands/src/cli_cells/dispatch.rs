use std::process::ExitCode;

use super::types::Command;
use super::{
    cmd_capture_operator, cmd_desktop_matrix, cmd_input, cmd_probe, cmd_status, kill_switch,
};

pub(crate) fn run_command(cmd: Command) -> ExitCode {
    match cmd {
        Command::Status {
            json,
            kill_switch_path,
        } => cmd_status::cmd_status(json, &kill_switch_path),
        Command::Topology {
            json,
            kill_switch_path,
        } => cmd_status::cmd_topology(json, &kill_switch_path),
        Command::Capture {
            json,
            hwnd,
            kill_switch_path,
        } => cmd_capture_operator::cmd_capture(json, hwnd, &kill_switch_path),
        Command::Probe {
            json,
            text,
            hwnd,
            simulate,
            kill_switch_path,
        } => cmd_probe::cmd_probe(json, &text, hwnd, simulate, &kill_switch_path),
        Command::Operator {
            json,
            owned_window_demo,
            kill_switch_path,
        } => cmd_capture_operator::cmd_operator(json, owned_window_demo, &kill_switch_path),
        Command::KillSwitch { json, action, path } => {
            kill_switch::cmd_kill_switch(json, action, &path)
        }
        Command::DesktopMatrix {
            json,
            action,
            kill_switch_path,
        } => cmd_desktop_matrix::cmd_desktop_matrix(json, action, &kill_switch_path),
        Command::Input(args) => cmd_input::cmd_input(args),
    }
}
