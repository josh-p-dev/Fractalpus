//! Pure `std` Rust 2021 data model and canonical JSON/NDJSON encoders for Frozen `O v1` traces.

use std::fmt::Write as _;

use crate::trace::verifier::{validate_stream, TraceError};

/// Frozen `O v1` trace and predict-sidecar schema version.
pub const TRACE_SCHEMA_VERSION: u64 = 1;

/// Maximum unsigned integer representable without loss in IEEE-754 double precision (`2^53 - 1`).
pub const MAX_SAFE_UINT: u64 = 9_007_199_254_740_991;

/// Returns `true` when `s` is 1..=64 bytes long and contains only ASCII `[a-z0-9_-]`.
pub fn is_valid_slug(s: &str) -> bool {
    let bytes = s.as_bytes();
    if bytes.is_empty() || bytes.len() > 64 {
        return false;
    }
    bytes
        .iter()
        .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || *b == b'_' || *b == b'-')
}

/// Deterministic JSON string escaping, returning a double-quoted JSON string literal.
pub(crate) fn escape_json_str(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0C}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn push_opt_u64(out: &mut String, value: Option<u64>) {
    match value {
        Some(n) => {
            let _ = write!(out, "{n}");
        }
        None => out.push_str("null"),
    }
}

fn push_opt_str(out: &mut String, value: Option<&str>) {
    match value {
        Some(s) => out.push_str(&escape_json_str(s)),
        None => out.push_str("null"),
    }
}

pub(crate) fn check_safe_uint(seq: Option<u64>, field: &str, value: u64) -> Result<(), TraceError> {
    if value > MAX_SAFE_UINT {
        return Err(TraceError::new(
            seq,
            "unsafe_uint",
            format!("field `{field}` value {value} exceeds MAX_SAFE_UINT ({MAX_SAFE_UINT})"),
        ));
    }
    Ok(())
}

pub(crate) fn check_slug(seq: Option<u64>, field: &str, value: &str) -> Result<(), TraceError> {
    if !is_valid_slug(value) {
        return Err(TraceError::new(
            seq,
            "invalid_slug",
            format!("field `{field}` must match [a-z0-9_-]{{1,64}}, got `{value}`"),
        ));
    }
    Ok(())
}

/// Producer source identifier for a `trace-v1` stream.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum TraceSource {
    Sim,
    Qt,
    WinFixture,
}

impl TraceSource {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Sim => "sim",
            Self::Qt => "qt",
            Self::WinFixture => "win_fixture",
        }
    }
}

/// Lifecycle event kind for a `trace-v1` record.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum TraceKind {
    Observe,
    Approve,
    Dispatch,
    Verify,
    Block,
    Yield,
    Transfer,
}

impl TraceKind {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Observe => "observe",
            Self::Approve => "approve",
            Self::Dispatch => "dispatch",
            Self::Verify => "verify",
            Self::Block => "block",
            Self::Yield => "yield",
            Self::Transfer => "transfer",
        }
    }
}

/// Single `trace-v1` NDJSON event record.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TraceEvent {
    pub v: u64,
    pub run: String,
    pub seq: u64,
    pub t_us: u64,
    pub source: TraceSource,
    pub agent: String,
    pub task: String,
    pub seat: u64,
    pub epoch: u64,
    pub scene: u64,
    pub target: String,
    pub branch: String,
    pub approval: Option<u64>,
    pub kind: TraceKind,
    pub reference: Option<u64>,
    pub reason: Option<String>,
}

impl TraceEvent {
    /// Validates field constraints and encodes this event as a compact single-line JSON object
    /// with the exact 16 canonical keys and no trailing newline.
    pub fn to_json_line(&self) -> Result<String, TraceError> {
        let seq = Some(self.seq);
        if self.v != TRACE_SCHEMA_VERSION {
            return Err(TraceError::new(
                seq,
                "invalid_version",
                format!("expected schema version {TRACE_SCHEMA_VERSION}, got {}", self.v),
            ));
        }

        check_safe_uint(seq, "v", self.v)?;
        check_safe_uint(seq, "seq", self.seq)?;
        check_safe_uint(seq, "t_us", self.t_us)?;
        check_safe_uint(seq, "seat", self.seat)?;
        check_safe_uint(seq, "epoch", self.epoch)?;
        check_safe_uint(seq, "scene", self.scene)?;
        if let Some(a) = self.approval {
            check_safe_uint(seq, "approval", a)?;
        }
        if let Some(r) = self.reference {
            check_safe_uint(seq, "ref", r)?;
        }

        check_slug(seq, "run", &self.run)?;
        check_slug(seq, "agent", &self.agent)?;
        check_slug(seq, "task", &self.task)?;
        check_slug(seq, "target", &self.target)?;
        check_slug(seq, "branch", &self.branch)?;
        if let Some(reason) = self.reason.as_deref() {
            check_slug(seq, "reason", reason)?;
        }

        let mut out = String::with_capacity(256);
        out.push_str("{\"v\":");
        let _ = write!(out, "{}", self.v);
        out.push_str(",\"run\":");
        out.push_str(&escape_json_str(&self.run));
        out.push_str(",\"seq\":");
        let _ = write!(out, "{}", self.seq);
        out.push_str(",\"t_us\":");
        let _ = write!(out, "{}", self.t_us);
        out.push_str(",\"source\":");
        out.push_str(&escape_json_str(self.source.as_str()));
        out.push_str(",\"agent\":");
        out.push_str(&escape_json_str(&self.agent));
        out.push_str(",\"task\":");
        out.push_str(&escape_json_str(&self.task));
        out.push_str(",\"seat\":");
        let _ = write!(out, "{}", self.seat);
        out.push_str(",\"epoch\":");
        let _ = write!(out, "{}", self.epoch);
        out.push_str(",\"scene\":");
        let _ = write!(out, "{}", self.scene);
        out.push_str(",\"target\":");
        out.push_str(&escape_json_str(&self.target));
        out.push_str(",\"branch\":");
        out.push_str(&escape_json_str(&self.branch));
        out.push_str(",\"approval\":");
        push_opt_u64(&mut out, self.approval);
        out.push_str(",\"kind\":");
        out.push_str(&escape_json_str(self.kind.as_str()));
        out.push_str(",\"ref\":");
        push_opt_u64(&mut out, self.reference);
        out.push_str(",\"reason\":");
        push_opt_str(&mut out, self.reason.as_deref());
        out.push('}');
        Ok(out)
    }
}

/// Encodes a non-empty slice of `TraceEvent` records as strict UTF-8 NDJSON with trailing `\n`.
pub fn encode_ndjson(events: &[TraceEvent]) -> Result<String, TraceError> {
    if events.is_empty() {
        return Err(TraceError::new(
            None,
            "empty_stream",
            "cannot encode an empty trace stream",
        ));
    }
    let mut out = String::with_capacity(events.len() * 256);
    for event in events {
        out.push_str(&event.to_json_line()?);
        out.push('\n');
    }
    Ok(out)
}

/// One candidate branch entry inside a `predict-v1` sidecar.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PredictChoice {
    pub branch: String,
    pub target: String,
    pub expect: String,
}

/// Companion `predict-v1` sidecar describing predicted outcomes for an `observe` event.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PredictSidecar {
    pub v: u64,
    pub run: String,
    pub observe: u64,
    pub choices: Vec<PredictChoice>,
}

impl PredictSidecar {
    /// Validates basic field constraints and emits compact single-line JSON for this sidecar.
    pub fn to_json(&self) -> Result<String, TraceError> {
        if self.v != TRACE_SCHEMA_VERSION {
            return Err(TraceError::new(
                None,
                "invalid_version",
                format!(
                    "expected predict schema version {TRACE_SCHEMA_VERSION}, got {}",
                    self.v
                ),
            ));
        }
        check_safe_uint(None, "v", self.v)?;
        check_safe_uint(None, "observe", self.observe)?;
        check_slug(None, "run", &self.run)?;
        for choice in &self.choices {
            check_slug(None, "branch", &choice.branch)?;
            check_slug(None, "target", &choice.target)?;
            check_slug(None, "expect", &choice.expect)?;
        }

        let mut out = String::with_capacity(128 + self.choices.len() * 96);
        out.push_str("{\"v\":");
        let _ = write!(out, "{}", self.v);
        out.push_str(",\"run\":");
        out.push_str(&escape_json_str(&self.run));
        out.push_str(",\"observe\":");
        let _ = write!(out, "{}", self.observe);
        out.push_str(",\"choices\":[");
        for (idx, choice) in self.choices.iter().enumerate() {
            if idx > 0 {
                out.push(',');
            }
            out.push_str("{\"branch\":");
            out.push_str(&escape_json_str(&choice.branch));
            out.push_str(",\"target\":");
            out.push_str(&escape_json_str(&choice.target));
            out.push_str(",\"expect\":");
            out.push_str(&escape_json_str(&choice.expect));
            out.push('}');
        }
        out.push_str("]}");
        Ok(out)
    }
}

/// Separate companion provenance metadata record. Never injected into `trace-v1` NDJSON lines.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProvenanceRecord {
    pub crate_name: String,
    pub crate_version: String,
    pub command: String,
    pub clock_source: String,
    pub metric_unit: String,
    pub consent_class: String,
    pub source: TraceSource,
    pub run: String,
    pub event_count: usize,
    pub producer_git_rev: String,
    pub producer_branch: String,
}

impl ProvenanceRecord {
    /// Serializes this provenance record as compact single-line JSON.
    pub fn to_json(&self) -> String {
        let mut out = String::with_capacity(256);
        out.push_str("{\"crate_name\":");
        out.push_str(&escape_json_str(&self.crate_name));
        out.push_str(",\"crate_version\":");
        out.push_str(&escape_json_str(&self.crate_version));
        out.push_str(",\"command\":");
        out.push_str(&escape_json_str(&self.command));
        out.push_str(",\"clock_source\":");
        out.push_str(&escape_json_str(&self.clock_source));
        out.push_str(",\"metric_unit\":");
        out.push_str(&escape_json_str(&self.metric_unit));
        out.push_str(",\"consent_class\":");
        out.push_str(&escape_json_str(&self.consent_class));
        out.push_str(",\"source\":");
        out.push_str(&escape_json_str(self.source.as_str()));
        out.push_str(",\"run\":");
        out.push_str(&escape_json_str(&self.run));
        out.push_str(",\"event_count\":");
        let _ = write!(out, "{}", self.event_count);
        out.push_str(",\"producer_git_rev\":");
        out.push_str(&escape_json_str(&self.producer_git_rev));
        out.push_str(",\"producer_branch\":");
        out.push_str(&escape_json_str(&self.producer_branch));
        out.push('}');
        out
    }
}

/// Stateful emitter that appends events with contiguous zero-based `seq` and validates each push.
#[derive(Debug, Clone, Default)]
pub struct TraceEmitter {
    events: Vec<TraceEvent>,
}

impl TraceEmitter {
    pub fn new() -> Self {
        Self { events: Vec::new() }
    }

    /// Assigns the next contiguous `seq`, checks monotonic `t_us`, validates the resulting stream,
    /// and returns the assigned `seq` on success. On error, the emitter state is unchanged.
    pub fn push(&mut self, mut event: TraceEvent) -> Result<u64, TraceError> {
        let next_seq = self.events.len() as u64;
        event.seq = next_seq;
        if let Some(prev) = self.events.last() {
            if event.t_us < prev.t_us {
                return Err(TraceError::new(
                    Some(next_seq),
                    "clock_regression",
                    format!(
                        "t_us {} regressed below previous t_us {}",
                        event.t_us, prev.t_us
                    ),
                ));
            }
        }
        self.events.push(event);
        if let Err(err) = validate_stream(&self.events) {
            self.events.pop();
            return Err(err);
        }
        Ok(next_seq)
    }

    pub fn events(&self) -> &[TraceEvent] {
        &self.events
    }

    pub fn to_ndjson(&self) -> Result<String, TraceError> {
        encode_ndjson(&self.events)
    }
}
