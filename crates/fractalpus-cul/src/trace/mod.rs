//! Frozen `O v1` strict UTF-8 NDJSON trace emitter, verifier, and interop generators.
//!
//! Pure `std` Rust 2021 implementation with zero external crates.

pub mod decoder;
pub mod interop;
pub mod model;
pub mod verifier;

pub use decoder::{
    decode_line, decode_line_with_mode, decode_ndjson, decode_ndjson_with_mode, decode_reader,
    decode_reader_with_mode, LiveTraceEmitter, TraceDecodeError, TraceMode,
};
pub use interop::{
    generate_provenance, generate_rust_rejection_trace,
    generate_rust_stale_approval_invalid_trace, generate_rust_stale_block_recover_trace,
    generate_rust_success_predict, generate_rust_success_trace, write_interop_bundle,
};
pub use model::{
    encode_ndjson, is_valid_slug, PredictChoice, PredictSidecar, ProvenanceRecord, TraceEmitter,
    TraceEvent, TraceKind, TraceSource, MAX_SAFE_UINT, TRACE_SCHEMA_VERSION,
};
pub use verifier::{validate_predict, validate_stream, TraceError, TraceSummary};
