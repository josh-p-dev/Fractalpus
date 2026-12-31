//! `ghost-hands-cli` — scoped CLI for Fractalpus Ghost Hands perception, topology, capture,
//! semantic probe, kill-switch control, and owned-window operator demo.
//!
//! Pure `std` + `fractalpus_ghost_hands` (no external JSON/CLI crates).

use std::env;
use std::process::ExitCode;

#[path = "../cli_cells/mod.rs"]
mod cli_cells;

use cli_cells::args_core::parse_args;
use cli_cells::dispatch::run_command;
use cli_cells::help::{help_text, is_help_request, is_version_request};
use cli_cells::types::json_escape;

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    if is_help_request(&args) {
        println!("{}", help_text());
        return ExitCode::SUCCESS;
    }
    if is_version_request(&args) {
        let want_json = args.iter().any(|a| a == "--json");
        let windows_live = cfg!(all(windows, feature = "windows_live"));
        if want_json {
            println!(
                "{{\"binary\":\"ghost-hands-cli\",\"version\":\"0.1.0\",\"windows_live\":{windows_live},\"rpc_version\":1}}"
            );
        } else {
            println!("ghost-hands-cli 0.1.0 (windows_live={windows_live}; rpc=v1)");
        }
        return ExitCode::SUCCESS;
    }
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
