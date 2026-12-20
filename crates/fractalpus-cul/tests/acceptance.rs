use std::process::Command;

fn run_bin(bin_path: &str, args: &[&str]) -> std::process::Output {
    Command::new(bin_path)
        .args(args)
        .output()
        .unwrap_or_else(|err| panic!("failed to execute {bin_path} with args {args:?}: {err}"))
}

#[test]
fn cul_identity_default_verifies_interventions_and_holdouts() {
    let out = run_bin(env!("CARGO_BIN_EXE_cul_identity"), &[]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        out.status.success(),
        "cul_identity exited with {:?}\nstdout:\n{stdout}\nstderr:\n{stderr}",
        out.status
    );

    let combined = format!("{stdout}\n{stderr}");
    for case_name in [
        "unchanged",
        "move_both_rows",
        "recycled_widgets",
        "repaint_only",
        "rebind_after_validation",
        "revision_only",
        "unseen_layout",
    ] {
        assert!(
            combined.contains(case_name),
            "expected case '{case_name}' in cul_identity output:\n{combined}"
        );
    }
}

#[test]
fn cul_identity_mutate_widget_only_fails_with_expected_message() {
    let out = run_bin(
        env!("CARGO_BIN_EXE_cul_identity"),
        &["--mutate-widget-only"],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        !out.status.success(),
        "expected non-zero exit for --mutate-widget-only\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stderr.contains("case recycled_widgets changed the wrong record"),
        "expected exact failure substring in stderr, got:\n{stderr}"
    );
}

#[test]
fn cul_identity_sweep_covers_all_modes_and_requester_counts() {
    let out = run_bin(env!("CARGO_BIN_EXE_cul_identity"), &["--sweep"]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        out.status.success(),
        "cul_identity --sweep exited with {:?}\nstdout:\n{stdout}\nstderr:\n{stderr}",
        out.status
    );

    for req in [1, 2, 4, 8, 16, 40] {
        let needle_spaced = format!("\"requesters\": {req}");
        let needle_compact = format!("\"requesters\":{req}");
        assert!(
            stdout.contains(&needle_spaced) || stdout.contains(&needle_compact),
            "expected requesters={req} in sweep JSON:\n{stdout}"
        );
    }

    for mode in ["shared_views", "unrelated_views"] {
        assert!(
            stdout.contains(mode),
            "expected mode '{mode}' in sweep JSON:\n{stdout}"
        );
    }

    let wrong_zero_spaced = "\"wrong_effects\": 0";
    let wrong_zero_compact = "\"wrong_effects\":0";
    assert!(
        stdout.contains(wrong_zero_spaced) || stdout.contains(wrong_zero_compact),
        "expected zero wrong_effects in sweep JSON:\n{stdout}"
    );

    let dup_zero_spaced = "\"duplicate_effects\": 0";
    let dup_zero_compact = "\"duplicate_effects\":0";
    assert!(
        stdout.contains(dup_zero_spaced) || stdout.contains(dup_zero_compact),
        "expected zero duplicate_effects in sweep JSON:\n{stdout}"
    );
}

#[test]
fn schedule_self_test_exits_zero_and_reports_replay_waits() {
    let out = run_bin(env!("CARGO_BIN_EXE_schedule"), &["--self-test"]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        out.status.success(),
        "schedule --self-test exited with {:?}\nstdout:\n{stdout}\nstderr:\n{stderr}",
        out.status
    );
    let pass_lines = stdout.lines().filter(|l| l.starts_with("PASS ")).count();
    assert_eq!(
        pass_lines, 16,
        "expected 16 PASS lines from schedule --self-test, got {pass_lines}:\n{stdout}"
    );

    for pct in ["0", "100", "250"] {
        let rep = run_bin(
            env!("CARGO_BIN_EXE_schedule"),
            &["--wait-pct", pct, "--json"],
        );
        let r_out = String::from_utf8_lossy(&rep.stdout);
        let r_err = String::from_utf8_lossy(&rep.stderr);
        assert!(
            rep.status.success(),
            "schedule --wait-pct {pct} --json exited with {:?}\nstdout:\n{r_out}\nstderr:\n{r_err}",
            rep.status
        );
        let trimmed = r_out.trim();
        assert!(
            trimmed.starts_with('{') && trimmed.ends_with('}'),
            "expected JSON object for --wait-pct {pct}:\n{r_out}"
        );
        assert!(
            trimmed.contains(&format!("\"wait_pct\":{pct}"))
                || trimmed.contains(&format!("\"wait_pct\": {pct}")),
            "expected wait_pct {pct} in replay JSON:\n{r_out}"
        );
        assert!(
            trimmed.contains("\"checks\":"),
            "expected checks object in replay JSON for --wait-pct {pct}:\n{r_out}"
        );
        if pct == "0" {
            // Zero-wait one-seat policies tie invariant: serial, pipelined, and yielded all take 4040ms at tick=1
            assert!(
                trimmed.contains("4040"),
                "expected zero-wait one-seat tie elapsed=4040 in replay JSON:\n{r_out}"
            );
        }
    }
}

#[test]
fn vision_exits_zero() {
    let out = run_bin(env!("CARGO_BIN_EXE_vision"), &[]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        out.status.success(),
        "vision exited with {:?}\nstdout:\n{stdout}\nstderr:\n{stderr}",
        out.status
    );
}

#[test]
fn cadence_smoke_exits_zero() {
    let out = run_bin(env!("CARGO_BIN_EXE_cadence"), &["3", "2000", "0"]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        out.status.success(),
        "cadence 3 2000 0 exited with {:?}\nstdout:\n{stdout}\nstderr:\n{stderr}",
        out.status
    );
}
