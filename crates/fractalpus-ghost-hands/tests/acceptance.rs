use fractalpus_ghost_hands::trace::{
    validate_stream, TraceEvent, TraceKind, TraceSource, TRACE_SCHEMA_VERSION,
};

fn make_epoch_trace_event(
    seq: u64,
    t_us: u64,
    epoch: u64,
    kind: TraceKind,
    approval: Option<u64>,
    reference: Option<u64>,
) -> TraceEvent {
    TraceEvent {
        v: TRACE_SCHEMA_VERSION,
        run: "accept_epoch_test".to_string(),
        seq,
        t_us,
        source: TraceSource::Sim,
        agent: "agent_a".to_string(),
        task: "task_1".to_string(),
        seat: 1,
        epoch,
        scene: 1,
        target: "rec_1".to_string(),
        branch: "main".to_string(),
        approval,
        kind,
        reference,
        reason: None,
    }
}

#[test]
fn trace_verifier_accepts_epoch_one_initial_epoch() {
    let events = vec![
        make_epoch_trace_event(0, 10, 1, TraceKind::Observe, None, None),
        make_epoch_trace_event(1, 20, 1, TraceKind::Approve, None, Some(0)),
        make_epoch_trace_event(2, 30, 1, TraceKind::Dispatch, Some(1), Some(0)),
        make_epoch_trace_event(3, 40, 1, TraceKind::Verify, None, Some(2)),
    ];
    let summary = validate_stream(&events).expect("expected epoch-1 stream to validate");
    assert!(summary.gate_passed, "expected gate_passed=true: {summary:?}");
    assert_eq!(summary.verified_effects, 1);
    assert_eq!(summary.wrong_effects, 0);
}

#[test]
fn trace_verifier_rejects_stale_epoch_zero_after_epoch_one() {
    let events = vec![
        make_epoch_trace_event(0, 10, 1, TraceKind::Observe, None, None),
        make_epoch_trace_event(1, 20, 1, TraceKind::Approve, None, Some(0)),
        make_epoch_trace_event(2, 30, 1, TraceKind::Dispatch, Some(1), Some(0)),
        make_epoch_trace_event(3, 40, 1, TraceKind::Verify, None, Some(2)),
        make_epoch_trace_event(4, 50, 0, TraceKind::Observe, None, None),
    ];
    let err = validate_stream(&events).expect_err("expected stale epoch 0 to be rejected");
    assert_eq!(err.code, "stale_epoch", "unexpected error: {err:?}");
}

#[test]
fn trace_verifier_rejects_stale_epoch_dispatch_after_epoch_one_observe() {
    let events = vec![
        make_epoch_trace_event(0, 10, 0, TraceKind::Observe, None, None),
        make_epoch_trace_event(1, 20, 0, TraceKind::Approve, None, Some(0)),
        make_epoch_trace_event(2, 30, 1, TraceKind::Observe, None, None),
        make_epoch_trace_event(3, 40, 0, TraceKind::Dispatch, Some(1), Some(0)),
        make_epoch_trace_event(4, 50, 0, TraceKind::Verify, None, Some(3)),
    ];
    let err = validate_stream(&events).expect_err("expected stale epoch dispatch to be rejected");
    assert_eq!(err.code, "stale_epoch", "unexpected error: {err:?}");
    assert_eq!(err.seq, Some(3), "unexpected error seq: {err:?}");
}
