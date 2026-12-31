//! Integration tests for Frozen `O v1` trace emitter, verifier, and interop generators.
//!
//! Pure `std` Rust 2021 with zero external crates and zero hardcoded local paths.

use std::fs;
use std::io::Cursor;
use std::path::PathBuf;

use fractalpus_ghost_hands::trace::interop::{
    generate_provenance, generate_provenance_with_metadata, ProducerMetadata,
};
use fractalpus_ghost_hands::trace::{
    decode_line, decode_line_with_mode, decode_ndjson, decode_ndjson_with_mode, decode_reader,
    encode_ndjson, generate_rust_rejection_trace, generate_rust_stale_approval_invalid_trace,
    generate_rust_stale_block_recover_trace, generate_rust_success_predict,
    generate_rust_success_trace, is_valid_slug, validate_predict, validate_stream,
    write_interop_bundle, LiveTraceEmitter, PredictChoice, PredictSidecar, TraceEvent, TraceKind,
    TraceMode, TraceSource, MAX_SAFE_UINT, TRACE_SCHEMA_VERSION,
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
    let out_dir = std::env::var_os("GHOST_HANDS_INTEROP_OUT_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| std::env::temp_dir().join("fractalpus-ghost-hands-interop"));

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

fn all_variants_trace(source: TraceSource) -> Vec<TraceEvent> {
    let mut observe = base_event(0, 100, TraceKind::Observe);
    observe.source = source;

    let mut approve = base_event(1, 200, TraceKind::Approve);
    approve.source = source;
    approve.reference = Some(0);

    let mut dispatch = base_event(2, 300, TraceKind::Dispatch);
    dispatch.source = source;
    dispatch.approval = Some(1);
    dispatch.reference = Some(0);

    let mut verify = base_event(3, 400, TraceKind::Verify);
    verify.source = source;
    verify.reference = Some(2);

    let mut block = base_event(4, 500, TraceKind::Block);
    block.source = source;
    block.reference = Some(0);
    block.reason = Some("stale_binding".to_string());

    let mut yld = base_event(5, 600, TraceKind::Yield);
    yld.source = source;
    yld.epoch = 1;

    let mut transfer = base_event(6, 700, TraceKind::Transfer);
    transfer.source = source;
    transfer.epoch = 1;
    transfer.agent = "agent_b".to_string();
    transfer.reference = Some(0);

    vec![observe, approve, dispatch, verify, block, yld, transfer]
}

#[test]
fn round_trip_all_variants_ndjson_line_reader() {
    let events = all_variants_trace(TraceSource::Sim);
    let ndjson = encode_ndjson(&events).expect("encode should succeed");

    let decoded_ndjson = decode_ndjson(&ndjson).expect("decode_ndjson should succeed");
    assert_eq!(decoded_ndjson, events);

    let decoded_reader =
        decode_reader(Cursor::new(ndjson.as_bytes())).expect("decode_reader should succeed");
    assert_eq!(decoded_reader, events);

    for (expected, line) in events.iter().zip(ndjson.lines()) {
        let decoded_line = decode_line(line).expect("decode_line should succeed");
        assert_eq!(&decoded_line, expected);
    }
}

#[test]
fn round_trip_live_trace_emitter_all_variants_qt() {
    let events = all_variants_trace(TraceSource::Qt);
    let mut emitter = LiveTraceEmitter::with_mode(Vec::<u8>::new(), TraceMode::Live);

    for ev in &events {
        let seq = emitter.push(ev.clone()).expect("live Qt push should succeed");
        assert_eq!(seq, ev.seq);
    }
    emitter.flush().expect("flush should succeed");

    assert_eq!(emitter.events(), events.as_slice());

    let bytes = emitter.into_inner();
    let text = String::from_utf8(bytes).expect("emitted bytes must be valid UTF-8");
    let decoded = decode_ndjson_with_mode(&text, TraceMode::Live)
        .expect("decode_ndjson_with_mode(Live) should succeed for Qt source");
    assert_eq!(decoded, events);

    let decoded_reader =
        decode_reader(Cursor::new(text.as_bytes())).expect("decode_reader should succeed");
    assert_eq!(decoded_reader, events);
}

#[test]
fn negative_decode_corrupt_and_truncated_json() {
    let err = decode_line("{not json").expect_err("corrupt JSON must fail");
    assert!(!err.code.is_empty());

    let valid = base_event(0, 10, TraceKind::Observe)
        .to_json_line()
        .expect("valid line");
    let trailing = format!("{valid} garbage");
    assert!(decode_line(&trailing).is_err(), "trailing garbage must fail");

    let truncated = &valid[..valid.len() / 2];
    assert!(
        decode_line(truncated).is_err(),
        "truncated JSON line must fail"
    );

    let truncated_ndjson = format!("{valid}\n{truncated}\n");
    assert!(
        decode_ndjson(&truncated_ndjson).is_err(),
        "truncated NDJSON line must fail"
    );
}

#[test]
fn negative_decode_missing_invalid_duplicate_and_unknown_fields() {
    let valid = base_event(0, 10, TraceKind::Observe)
        .to_json_line()
        .expect("valid line");

    // Missing required field ("target")
    let missing_target = valid.replace("\"target\":\"b901\",", "");
    assert!(
        decode_line(&missing_target).is_err(),
        "missing required field must fail"
    );

    // String where u64 expected
    let string_seq = valid.replace("\"seq\":0", "\"seq\":\"0\"");
    assert!(
        decode_line(&string_seq).is_err(),
        "string where u64 expected must fail"
    );

    // Negative number where u64 expected
    let negative_t_us = valid.replace("\"t_us\":10", "\"t_us\":-1");
    assert!(
        decode_line(&negative_t_us).is_err(),
        "negative number where u64 expected must fail"
    );

    // Float number where u64 expected
    let float_scene = valid.replace("\"scene\":1", "\"scene\":1.5");
    assert!(
        decode_line(&float_scene).is_err(),
        "float number where u64 expected must fail"
    );

    // Unknown source
    let unknown_source = valid.replace("\"source\":\"sim\"", "\"source\":\"bogus\"");
    assert!(
        decode_line(&unknown_source).is_err(),
        "unknown source must fail"
    );

    // Unknown kind
    let unknown_kind = valid.replace("\"kind\":\"observe\"", "\"kind\":\"telepathy\"");
    assert!(
        decode_line(&unknown_kind).is_err(),
        "unknown kind must fail"
    );

    // Duplicate field
    let duplicate_field = valid.replace("\"v\":1,", "\"v\":1,\"v\":1,");
    assert!(
        decode_line(&duplicate_field).is_err(),
        "duplicate field must fail"
    );

    // Unknown field
    let unknown_field = valid.replace("\"reason\":null}", "\"reason\":null,\"extra\":1}");
    assert!(
        decode_line(&unknown_field).is_err(),
        "unknown field must fail"
    );
}

#[test]
fn negative_sim_source_rejected_in_live_mode() {
    let sim_ev = base_event(0, 10, TraceKind::Observe);
    let line = sim_ev.to_json_line().expect("encode sim event");

    let err_line = decode_line_with_mode(&line, TraceMode::Live)
        .expect_err("sim source must be rejected in Live mode");
    assert_eq!(err_line.code, "sim_source_in_live_mode");

    let err_ndjson = decode_ndjson_with_mode(&format!("{line}\n"), TraceMode::Live)
        .expect_err("sim source in NDJSON must be rejected in Live mode");
    assert_eq!(err_ndjson.code, "sim_source_in_live_mode");

    let mut emitter = LiveTraceEmitter::with_mode(Vec::<u8>::new(), TraceMode::Live);
    let err_emit = emitter
        .push(sim_ev)
        .expect_err("LiveTraceEmitter must reject sim source in Live mode");
    assert_eq!(err_emit.code, "sim_source_in_live_mode");
}

#[test]
fn interop_provenance_runtime_metadata_injection() {
    let custom = ProducerMetadata {
        producer_git_rev: "abc1234deadbeef".to_string(),
        producer_branch: "feat/runtime-meta-test".to_string(),
    };
    let prov = generate_provenance_with_metadata("custom_run", TraceSource::Qt, 7, &custom);
    assert_eq!(prov.producer_git_rev, "abc1234deadbeef");
    assert_eq!(prov.producer_branch, "feat/runtime-meta-test");
    assert_eq!(prov.run, "custom_run");
    assert_eq!(prov.source, TraceSource::Qt);
    assert_eq!(prov.event_count, 7);

    let expected_git_rev = std::env::var("FRACTALPUS_GIT_REV")
        .ok()
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| "unknown".to_string());
    let expected_branch = std::env::var("FRACTALPUS_BRANCH")
        .ok()
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| "unknown".to_string());

    let default_prov = generate_provenance("default_run", TraceSource::Sim, 4);
    assert_eq!(default_prov.producer_git_rev, expected_git_rev);
    assert_eq!(default_prov.producer_branch, expected_branch);
    let json = default_prov.to_json();
    assert!(json.contains(&format!("\"producer_git_rev\":\"{expected_git_rev}\"")));
    assert!(json.contains(&format!("\"producer_branch\":\"{expected_branch}\"")));
}

#[test]
fn live_trace_emitter_poisons_after_sink_write_error() {
    use std::io::{Error, ErrorKind, Write};

    struct FailOnceWriter {
        failed: bool,
        writes: usize,
    }

    impl Write for FailOnceWriter {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            self.writes += 1;
            if !self.failed {
                self.failed = true;
                return Err(Error::new(ErrorKind::BrokenPipe, "simulated partial write"));
            }
            Ok(buf.len())
        }

        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    let writer = FailOnceWriter {
        failed: false,
        writes: 0,
    };
    let mut emitter = LiveTraceEmitter::with_mode(writer, TraceMode::Live);

    let mut ev0 = base_event(0, 10, TraceKind::Observe);
    ev0.source = TraceSource::Qt;
    let err1 = emitter
        .push(ev0.clone())
        .expect_err("first push should fail on sink write error");
    assert_eq!(err1.code, "io_error");
    assert!(emitter.events().is_empty());

    let err2 = emitter
        .push(ev0)
        .expect_err("subsequent push must fail closed after emitter is poisoned");
    assert_eq!(err2.code, "emitter_poisoned");
    assert!(emitter.events().is_empty());
}
