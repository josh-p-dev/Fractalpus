//! Integration tests for Frozen `O v1` trace emitter, verifier, and interop generators.
//!
//! Pure `std` Rust 2021 with zero external crates and zero hardcoded local paths.

use std::fs;
use std::path::PathBuf;

use fractalpus_cul::trace::{
    encode_ndjson, generate_rust_rejection_trace, generate_rust_stale_approval_invalid_trace,
    generate_rust_stale_block_recover_trace, generate_rust_success_predict,
    generate_rust_success_trace, is_valid_slug, validate_predict, validate_stream,
    write_interop_bundle, PredictChoice, PredictSidecar, TraceEvent, TraceKind, TraceSource,
    MAX_SAFE_UINT, TRACE_SCHEMA_VERSION,
};

const EXPECTED_KEYS: [&str; 16] = [
    "v", "run", "seq", "t_us", "source", "agent", "task", "seat", "epoch", "scene", "target",
    "branch", "approval", "kind", "ref", "reason",
];

fn base_event(seq: u64, t_us: u64, kind: TraceKind) -> TraceEvent {
    TraceEvent {
        v: TRACE_SCHEMA_VERSION,
        run: "run_test_01".to_string(),
        seq,
        t_us,
        source: TraceSource::Sim,
        agent: "agent_a".to_string(),
        task: "task_1".to_string(),
        seat: 0,
        epoch: 0,
        scene: 1,
        target: "b901".to_string(),
        branch: "main".to_string(),
        approval: None,
        kind,
        reference: None,
        reason: None,
    }
}

fn extract_top_level_keys(line: &str) -> Vec<String> {
    let trimmed = line.trim();
    assert!(trimmed.starts_with('{') && trimmed.ends_with('}'));
    let inner = &trimmed[1..trimmed.len() - 1];
    let mut keys = Vec::new();
    let mut chars = inner.chars().peekable();
    let mut depth = 0usize;
    let mut expecting_key = true;

    while let Some(ch) = chars.next() {
        match ch {
            '"' => {
                let mut s = String::new();
                while let Some(c) = chars.next() {
                    if c == '\\' {
                        if let Some(esc) = chars.next() {
                            s.push(esc);
                        }
                    } else if c == '"' {
                        break;
                    } else {
                        s.push(c);
                    }
                }
                if expecting_key && depth == 0 {
                    keys.push(s);
                    expecting_key = false;
                }
            }
            '{' | '[' => depth += 1,
            '}' | ']' => depth = depth.saturating_sub(1),
            ',' if depth == 0 => expecting_key = true,
            _ => {}
        }
    }
    keys
}

fn assert_clean_utf8_no_bom(path: &PathBuf) -> String {
    let bytes = fs::read(path).unwrap_or_else(|e| panic!("failed to read {}: {e}", path.display()));
    assert!(
        !bytes.starts_with(&[0xEF, 0xBB, 0xBF]),
        "unexpected UTF-8 BOM in {}",
        path.display()
    );
    String::from_utf8(bytes).unwrap_or_else(|e| panic!("invalid UTF-8 in {}: {e}", path.display()))
}

#[test]
fn strict_16_key_ndjson_serialization() {
    let mut ev = base_event(0, 100, TraceKind::Observe);
    ev.reference = Some(0);
    ev.approval = None;
    ev.reason = None;

    let ndjson = encode_ndjson(&[ev]).expect("encode should succeed");
    assert!(!ndjson.as_bytes().starts_with(&[0xEF, 0xBB, 0xBF]));
    assert!(ndjson.ends_with('\n'));
    assert_eq!(ndjson.lines().count(), 1);

    let line = ndjson.lines().next().expect("one line");
    let keys = extract_top_level_keys(line);
    let expected: Vec<String> = EXPECTED_KEYS.iter().map(|k| (*k).to_string()).collect();
    assert_eq!(keys, expected);

    assert!(line.contains("\"seat\":0"));
    assert!(line.contains("\"epoch\":0"));
    assert!(line.contains("\"ref\":0"));
    assert!(line.contains("\"approval\":null"));
    assert!(line.contains("\"reason\":null"));
}

#[test]
fn positive_success_trace_passes_verifier() {
    let events = generate_rust_success_trace();
    assert_eq!(events.len(), 4);
    assert_eq!(events[0].kind, TraceKind::Observe);
    assert_eq!(events[1].kind, TraceKind::Approve);
    assert_eq!(events[2].kind, TraceKind::Dispatch);
    assert_eq!(events[3].kind, TraceKind::Verify);
    assert_eq!(events[0].target, "b901");

    let summary = validate_stream(&events).expect("success trace must validate");
    assert_eq!(summary.verified_effects, 1);
    assert_eq!(summary.wrong_effects, 0);
    assert_eq!(summary.unresolved_dispatches, 0);
    assert!(summary.gate_passed);
}

#[test]
fn stale_block_yield_recover_trace_passes_verifier() {
    let events = generate_rust_stale_block_recover_trace();
    let summary = validate_stream(&events).expect("stale block recover trace must validate");
    assert_eq!(summary.blocked_events, 1);
    assert_eq!(summary.yield_events, 1);
    assert_eq!(summary.verified_effects, 1);
    assert_eq!(summary.wrong_effects, 0);
    assert_eq!(summary.unresolved_dispatches, 0);
    assert!(summary.gate_passed);
}

#[test]
fn negative_pre_yield_approval_spent_after_yield() {
    let obs = base_event(0, 10, TraceKind::Observe);
    let mut app = base_event(1, 20, TraceKind::Approve);
    app.reference = Some(0);
    let mut yld = base_event(2, 30, TraceKind::Yield);
    yld.epoch = 1;
    yld.reference = None;
    yld.approval = None;
    yld.reason = None;
    let mut disp = base_event(3, 40, TraceKind::Dispatch);
    disp.epoch = 1;
    disp.approval = Some(1);
    disp.reference = Some(0);

    let err = validate_stream(&[obs, app, yld, disp]).expect_err("must reject stale approval");
    assert_eq!(err.seq, Some(3), "unexpected error: {:?}", err);
}

#[test]
fn negative_reused_approval_rejected() {
    let obs = base_event(0, 10, TraceKind::Observe);
    let mut app = base_event(1, 20, TraceKind::Approve);
    app.reference = Some(0);
    let mut disp1 = base_event(2, 30, TraceKind::Dispatch);
    disp1.approval = Some(1);
    disp1.reference = Some(0);
    let mut ver1 = base_event(3, 40, TraceKind::Verify);
    ver1.reference = Some(2);
    let mut disp2 = base_event(4, 50, TraceKind::Dispatch);
    disp2.approval = Some(1);
    disp2.reference = Some(0);

    let err = validate_stream(&[obs, app, disp1, ver1, disp2])
        .expect_err("must reject reused approval");
    assert_eq!(err.seq, Some(4));
}

#[test]
fn negative_transfer_recipient_cannot_spend_sender_approval() {
    let obs = base_event(0, 10, TraceKind::Observe);
    let mut app = base_event(1, 20, TraceKind::Approve);
    app.reference = Some(0);
    let mut xfer = base_event(2, 30, TraceKind::Transfer);
    xfer.agent = "agent_b".to_string();
    xfer.reference = Some(0);
    let mut disp = base_event(3, 40, TraceKind::Dispatch);
    disp.agent = "agent_b".to_string();
    disp.approval = Some(2);
    disp.reference = Some(1);

    let err = validate_stream(&[obs, app, xfer, disp])
        .expect_err("recipient must not spend sender approval");
    assert_eq!(err.seq, Some(3));
}

#[test]
fn negative_branch_substitution_between_approve_and_dispatch() {
    let mut obs = base_event(0, 10, TraceKind::Observe);
    obs.branch = "branch_a".to_string();
    let mut app = base_event(1, 20, TraceKind::Approve);
    app.branch = "branch_a".to_string();
    app.reference = Some(0);
    let mut disp = base_event(2, 30, TraceKind::Dispatch);
    disp.branch = "branch_b".to_string();
    disp.approval = Some(1);
    disp.reference = Some(0);

    let err = validate_stream(&[obs, app, disp]).expect_err("branch substitution must fail");
    assert_eq!(err.seq, Some(2));
}

#[test]
fn negative_dangling_ref_rejected() {
    let obs = base_event(0, 10, TraceKind::Observe);
    let mut app = base_event(1, 20, TraceKind::Approve);
    app.approval = Some(4);
    app.reference = Some(99);

    let err = validate_stream(&[obs, app]).expect_err("dangling ref must fail");
    assert_eq!(err.seq, Some(1));
}

#[test]
fn negative_seq_gap_rejected() {
    let obs = base_event(0, 10, TraceKind::Observe);
    let mut app = base_event(2, 20, TraceKind::Approve);
    app.approval = Some(5);
    app.reference = Some(0);

    let err = validate_stream(&[obs, app]).expect_err("seq gap must fail");
    assert_eq!(err.seq, Some(2));
}

#[test]
fn negative_non_monotonic_t_us_rejected() {
    let obs = base_event(0, 100, TraceKind::Observe);
    let mut app = base_event(1, 99, TraceKind::Approve);
    app.approval = Some(6);
    app.reference = Some(0);

    let err = validate_stream(&[obs, app]).expect_err("non-monotonic t_us must fail");
    assert_eq!(err.seq, Some(1));
}

#[test]
fn negative_invalid_schema_version_rejected() {
    let mut ev = base_event(0, 10, TraceKind::Observe);
    ev.v = 2;

    let err = ev.to_json_line().expect_err("v != 1 must fail");
    assert_eq!(err.seq, Some(0));
}

#[test]
fn negative_invalid_slugs_rejected() {
    assert!(!is_valid_slug(""));
    assert!(!is_valid_slug("Upper"));
    assert!(!is_valid_slug("has space"));

    for bad in ["", "Upper", "has space"] {
        let mut ev = base_event(0, 10, TraceKind::Observe);
        ev.target = bad.to_string();
        let err = ev.to_json_line().expect_err("invalid slug must fail");
        assert_eq!(err.seq, Some(0));
    }
}

#[test]
fn negative_unsafe_uint_rejected() {
    let mut ev = base_event(0, MAX_SAFE_UINT + 1, TraceKind::Observe);
    let err = ev.to_json_line().expect_err("t_us > MAX_SAFE_UINT must fail");
    assert_eq!(err.seq, Some(0));

    ev.t_us = 10;
    ev.scene = MAX_SAFE_UINT + 1;
    let err = ev.to_json_line().expect_err("scene > MAX_SAFE_UINT must fail");
    assert_eq!(err.seq, Some(0));
}

#[test]
fn wrong_effect_verify_fails_gate() {
    let obs = base_event(0, 10, TraceKind::Observe);
    let mut app = base_event(1, 20, TraceKind::Approve);
    app.reference = Some(0);
    let mut disp = base_event(2, 30, TraceKind::Dispatch);
    disp.approval = Some(1);
    disp.reference = Some(0);
    let mut ver = base_event(3, 40, TraceKind::Verify);
    ver.target = "b902".to_string();
    ver.reference = Some(2);

    let summary = validate_stream(&[obs, app, disp, ver])
        .expect("wrong-effect verify should parse as Ok(summary)");
    assert_eq!(summary.wrong_effects, 1);
    assert_eq!(summary.verified_effects, 0);
    assert!(!summary.gate_passed);
    assert_eq!(summary.first_wrong_effect_seq, Some(3));
}

#[test]
fn unresolved_dispatch_fails_gate() {
    let obs = base_event(0, 10, TraceKind::Observe);
    let mut app = base_event(1, 20, TraceKind::Approve);
    app.reference = Some(0);
    let mut disp = base_event(2, 30, TraceKind::Dispatch);
    disp.approval = Some(1);
    disp.reference = Some(0);

    let summary = validate_stream(&[obs, app, disp])
        .expect("unresolved dispatch should parse as Ok(summary)");
    assert_eq!(summary.unresolved_dispatches, 1);
    assert_eq!(summary.verified_effects, 0);
    assert!(!summary.gate_passed);
}

#[test]
fn predict_v1_serialization_and_validation() {
    let events = generate_rust_success_trace();
    let predict = generate_rust_success_predict();
    let json = predict.to_json().expect("predict-v1 should serialize");
    assert!(json.contains("\"v\":1"));
    assert!(json.contains("\"observe\":0"));
    validate_predict(&predict, &events).expect("valid predict sidecar must pass");

    let dup_branch = PredictSidecar {
        v: TRACE_SCHEMA_VERSION,
        run: predict.run.clone(),
        observe: predict.observe,
        choices: vec![
            PredictChoice {
                branch: "main".to_string(),
                target: "b901".to_string(),
                expect: "verified".to_string(),
            },
            PredictChoice {
                branch: "main".to_string(),
                target: "b902".to_string(),
                expect: "blocked".to_string(),
            },
        ],
    };
    assert!(validate_predict(&dup_branch, &events).is_err());

    let missing_observe = PredictSidecar {
        v: TRACE_SCHEMA_VERSION,
        run: predict.run.clone(),
        observe: 99,
        choices: predict.choices.clone(),
    };
    assert!(validate_predict(&missing_observe, &events).is_err());
}

#[test]
fn export_interop_traces_for_w11_o() {
    let out_dir = std::env::var_os("CUL_INTEROP_OUT_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| std::env::temp_dir().join("fractalpus-cul-interop"));

    write_interop_bundle(&out_dir).expect("write_interop_bundle must succeed");

    let required_files = [
        "rust_success.ndjson",
        "rust_success.predict.json",
        "rust_success.provenance.json",
        "rust_stale_block_recover.ndjson",
        "rust_stale_block_recover.provenance.json",
        "rust_rejection.ndjson",
        "rust_rejection.provenance.json",
        "rust_stale_approval_invalid.ndjson",
        "rust_stale_approval_invalid.provenance.json",
    ];
    for name in required_files {
        let path = out_dir.join(name);
        assert!(path.is_file(), "missing interop artifact: {}", path.display());
        let content = assert_clean_utf8_no_bom(&path);
        assert!(!content.is_empty(), "empty interop artifact: {}", path.display());
    }

    let rejection = generate_rust_rejection_trace();
    assert_eq!(rejection.len(), 2);
    assert_eq!(rejection[0].kind, TraceKind::Observe);
    assert_eq!(rejection[1].kind, TraceKind::Block);
    assert_eq!(rejection[1].reason.as_deref(), Some("stale_binding"));
    let rej_summary = validate_stream(&rejection).expect("rejection trace must validate");
    assert_eq!(rej_summary.blocked_events, 1);
    assert_eq!(rej_summary.verified_effects, 0);

    let stale_invalid = generate_rust_stale_approval_invalid_trace();
    let stale_err =
        validate_stream(&stale_invalid).expect_err("stale approval invalid trace must fail");
    assert_eq!(stale_err.seq, Some(3));
}
