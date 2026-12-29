//! Pure `std` Rust 2021 interop trace, sidecar, and provenance generators.

use std::env;
use std::fs;
use std::io;
use std::path::Path;

use crate::trace::model::{
    encode_ndjson, PredictChoice, PredictSidecar, ProvenanceRecord, TraceEvent, TraceKind,
    TraceSource, TRACE_SCHEMA_VERSION,
};

fn build_event(
    run: &str,
    seq: u64,
    t_us: u64,
    epoch: u64,
    kind: TraceKind,
    reference: Option<u64>,
    approval: Option<u64>,
    reason: Option<&str>,
) -> TraceEvent {
    TraceEvent {
        v: TRACE_SCHEMA_VERSION,
        run: run.to_string(),
        seq,
        t_us,
        source: TraceSource::Sim,
        agent: "a".to_string(),
        task: "t1".to_string(),
        seat: 0,
        epoch,
        scene: 1,
        target: "b901".to_string(),
        branch: "main".to_string(),
        approval,
        kind,
        reference,
        reason: reason.map(str::to_string),
    }
}

/// Generates the canonical `rust_success` `O v1` trace: observe -> approve -> dispatch -> verify.
pub fn generate_rust_success_trace() -> Vec<TraceEvent> {
    let run = "rust_success";
    vec![
        build_event(run, 0, 100, 0, TraceKind::Observe, None, None, None),
        build_event(run, 1, 200, 0, TraceKind::Approve, Some(0), None, None),
        build_event(run, 2, 300, 0, TraceKind::Dispatch, Some(0), Some(1), None),
        build_event(run, 3, 400, 0, TraceKind::Verify, Some(2), None, None),
    ]
}

/// Generates the `rust_stale_block_recover` trace showing a stale block followed by epoch yield and recovery.
pub fn generate_rust_stale_block_recover_trace() -> Vec<TraceEvent> {
    let run = "rust_stale_block_recover";
    vec![
        build_event(run, 0, 100, 0, TraceKind::Observe, None, None, None),
        build_event(
            run,
            1,
            200,
            0,
            TraceKind::Block,
            Some(0),
            None,
            Some("stale_binding"),
        ),
        build_event(run, 2, 300, 1, TraceKind::Yield, None, None, None),
        build_event(run, 3, 400, 1, TraceKind::Observe, None, None, None),
        build_event(run, 4, 500, 1, TraceKind::Approve, Some(3), None, None),
        build_event(run, 5, 600, 1, TraceKind::Dispatch, Some(3), Some(4), None),
        build_event(run, 6, 700, 1, TraceKind::Verify, Some(5), None, None),
    ]
}

/// Generates the `rust_rejection` trace: observe -> block (`stale_binding`).
pub fn generate_rust_rejection_trace() -> Vec<TraceEvent> {
    let run = "rust_rejection";
    vec![
        build_event(run, 0, 100, 0, TraceKind::Observe, None, None, None),
        build_event(
            run,
            1,
            200,
            0,
            TraceKind::Block,
            Some(0),
            None,
            Some("stale_binding"),
        ),
    ]
}

/// Generates the controlled negative `rust_stale_approval_invalid` trace.
///
/// The approval issued at `epoch=0` is reused after `yield` advances the seat to `epoch=1`,
/// so stream verification must reject `seq=3` with `stale_epoch`.
pub fn generate_rust_stale_approval_invalid_trace() -> Vec<TraceEvent> {
    let run = "rust_stale_approval_invalid";
    vec![
        build_event(run, 0, 100, 0, TraceKind::Observe, None, None, None),
        build_event(run, 1, 200, 0, TraceKind::Approve, Some(0), None, None),
        build_event(run, 2, 300, 1, TraceKind::Yield, None, None, None),
        build_event(run, 3, 400, 1, TraceKind::Dispatch, Some(0), Some(1), None),
    ]
}

/// Generates the `predict-v1` sidecar corresponding to `rust_success`.
pub fn generate_rust_success_predict() -> PredictSidecar {
    PredictSidecar {
        v: TRACE_SCHEMA_VERSION,
        run: "rust_success".to_string(),
        observe: 0,
        choices: vec![PredictChoice {
            branch: "main".to_string(),
            target: "b901".to_string(),
            expect: "saved".to_string(),
        }],
    }
}

/// Producer VCS metadata recorded alongside generated trace provenance.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProducerMetadata {
    pub producer_git_rev: String,
    pub producer_branch: String,
}

impl ProducerMetadata {
    /// Reads `FRACTALPUS_GIT_REV` and `FRACTALPUS_GIT_BRANCH`, falling back to `"unknown"` when unset or empty.
    pub fn from_env() -> Self {
        let producer_git_rev = env::var("FRACTALPUS_GIT_REV")
            .ok()
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| "unknown".to_string());
        let producer_branch = env::var("FRACTALPUS_GIT_BRANCH")
            .ok()
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| "unknown".to_string());
        Self {
            producer_git_rev,
            producer_branch,
        }
    }
}

/// Generates the companion provenance metadata record for a trace fixture using explicit producer metadata.
pub fn generate_provenance_with_metadata(
    run: &str,
    source: TraceSource,
    event_count: usize,
    metadata: &ProducerMetadata,
) -> ProvenanceRecord {
    ProvenanceRecord {
        crate_name: "fractalpus-ghost-hands".to_string(),
        crate_version: "0.1.0".to_string(),
        command: "cargo test --offline -p fractalpus-ghost-hands --lib trace".to_string(),
        clock_source: "monotonic_sim_us".to_string(),
        metric_unit: "us".to_string(),
        consent_class: "synthetic_fixture".to_string(),
        source,
        run: run.to_string(),
        event_count,
        producer_git_rev: metadata.producer_git_rev.clone(),
        producer_branch: metadata.producer_branch.clone(),
    }
}

/// Generates the companion provenance metadata record for a trace fixture.
pub fn generate_provenance(run: &str, source: TraceSource, event_count: usize) -> ProvenanceRecord {
    generate_provenance_with_metadata(run, source, event_count, &ProducerMetadata::from_env())
}

fn write_trace_pair(out_dir: &Path, run: &str, events: &[TraceEvent]) -> Result<(), io::Error> {
    let ndjson = encode_ndjson(events)
        .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
    let provenance = generate_provenance(run, TraceSource::Sim, events.len());
    fs::write(out_dir.join(format!("{run}.ndjson")), ndjson)?;
    fs::write(
        out_dir.join(format!("{run}.provenance.json")),
        provenance.to_json(),
    )?;
    Ok(())
}

/// Writes all four interop fixtures, the `rust_success` predict sidecar, and provenance JSON files.
pub fn write_interop_bundle(out_dir: &Path) -> Result<(), io::Error> {
    fs::create_dir_all(out_dir)?;

    let success = generate_rust_success_trace();
    write_trace_pair(out_dir, "rust_success", &success)?;
    let predict = generate_rust_success_predict();
    let predict_json = predict
        .to_json()
        .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
    fs::write(out_dir.join("rust_success.predict.json"), predict_json)?;

    let recover = generate_rust_stale_block_recover_trace();
    write_trace_pair(out_dir, "rust_stale_block_recover", &recover)?;

    let rejection = generate_rust_rejection_trace();
    write_trace_pair(out_dir, "rust_rejection", &rejection)?;

    // Encoded via `encode_ndjson` (per-line schema only) as a controlled negative fixture.
    let stale_invalid = generate_rust_stale_approval_invalid_trace();
    write_trace_pair(out_dir, "rust_stale_approval_invalid", &stale_invalid)?;

    Ok(())
}
