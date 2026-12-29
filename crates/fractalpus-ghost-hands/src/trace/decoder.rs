//! Pure `std` Rust 2021 strict UTF-8 JSON/NDJSON decoder and live emitter for Frozen `O v1` traces.

use std::fmt;
use std::fs::File;
use std::io::{BufRead, BufWriter, Write};
use std::path::Path;

use crate::trace::model::{
    is_valid_slug, TraceEvent, TraceKind, TraceSource, MAX_SAFE_UINT, TRACE_SCHEMA_VERSION,
};
use crate::trace::verifier::{validate_stream, TraceError};

/// Execution mode governing producer-source enforcement during decoding and live emission.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TraceMode {
    /// Allows `TraceSource::Sim`, `TraceSource::Qt`, and `TraceSource::WinFixture`.
    Sim,
    /// Fail-closed live mode: rejects `TraceSource::Sim` with `sim_source_in_live_mode`.
    Live,
}

/// Structured error returned when decoding a `trace-v1` JSON line or NDJSON stream.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TraceDecodeError {
    pub line: Option<usize>,
    pub seq: Option<u64>,
    pub code: &'static str,
    pub message: String,
}

impl TraceDecodeError {
    pub fn new(
        line: Option<usize>,
        seq: Option<u64>,
        code: &'static str,
        message: impl Into<String>,
    ) -> Self {
        Self {
            line,
            seq,
            code,
            message: message.into(),
        }
    }

    fn from_trace_error(line: Option<usize>, err: TraceError) -> Self {
        Self {
            line,
            seq: err.seq,
            code: err.code,
            message: err.message,
        }
    }

    fn with_line(mut self, line: usize) -> Self {
        self.line = Some(line);
        self
    }
}

impl fmt::Display for TraceDecodeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match (self.line, self.seq) {
            (Some(line), Some(seq)) => {
                write!(f, "[{}:line={line},seq={seq}] {}", self.code, self.message)
            }
            (Some(line), None) => write!(f, "[{}:line={line}] {}", self.code, self.message),
            (None, Some(seq)) => write!(f, "[{}:seq={seq}] {}", self.code, self.message),
            (None, None) => write!(f, "[{}] {}", self.code, self.message),
        }
    }
}

impl std::error::Error for TraceDecodeError {}

fn check_safe_uint(seq: Option<u64>, field: &str, value: u64) -> Result<(), TraceError> {
    if value > MAX_SAFE_UINT {
        return Err(TraceError::new(
            seq,
            "unsafe_uint",
            format!("field `{field}` value {value} exceeds MAX_SAFE_UINT ({MAX_SAFE_UINT})"),
        ));
    }
    Ok(())
}

fn check_slug(seq: Option<u64>, field: &str, value: &str) -> Result<(), TraceError> {
    if !is_valid_slug(value) {
        return Err(TraceError::new(
            seq,
            "invalid_slug",
            format!("field `{field}` must match [a-z0-9_-]{{1,64}}, got `{value}`"),
        ));
    }
    Ok(())
}

fn parse_source(s: &str, seq: Option<u64>) -> Result<TraceSource, TraceDecodeError> {
    match s {
        "sim" => Ok(TraceSource::Sim),
        "qt" => Ok(TraceSource::Qt),
        "win_fixture" => Ok(TraceSource::WinFixture),
        other => Err(TraceDecodeError::new(
            None,
            seq,
            "invalid_source",
            format!("unknown trace source `{other}`"),
        )),
    }
}

fn parse_kind(s: &str, seq: Option<u64>) -> Result<TraceKind, TraceDecodeError> {
    match s {
        "observe" => Ok(TraceKind::Observe),
        "approve" => Ok(TraceKind::Approve),
        "dispatch" => Ok(TraceKind::Dispatch),
        "verify" => Ok(TraceKind::Verify),
        "block" => Ok(TraceKind::Block),
        "yield" => Ok(TraceKind::Yield),
        "transfer" => Ok(TraceKind::Transfer),
        other => Err(TraceDecodeError::new(
            None,
            seq,
            "invalid_kind",
            format!("unknown trace kind `{other}`"),
        )),
    }
}

struct JsonParser<'a> {
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> JsonParser<'a> {
    fn new(input: &'a str) -> Self {
        Self {
            bytes: input.as_bytes(),
            pos: 0,
        }
    }

    fn skip_ws(&mut self) {
        while self.pos < self.bytes.len() {
            match self.bytes[self.pos] {
                b' ' | b'\t' | b'\r' | b'\n' => self.pos += 1,
                _ => break,
            }
        }
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn next_byte(&mut self) -> Option<u8> {
        let b = self.bytes.get(self.pos).copied()?;
        self.pos += 1;
        Some(b)
    }

    fn expect_byte(&mut self, expected: u8, code: &'static str) -> Result<(), TraceDecodeError> {
        match self.next_byte() {
            Some(b) if b == expected => Ok(()),
            Some(b) => Err(TraceDecodeError::new(
                None,
                None,
                code,
                format!(
                    "expected '{}' at byte offset {}, found '{}'",
                    expected as char,
                    self.pos - 1,
                    b as char
                ),
            )),
            None => Err(TraceDecodeError::new(
                None,
                None,
                "truncated_json",
                format!("unexpected end of input while expecting '{}'", expected as char),
            )),
        }
    }

    fn parse_hex4(&mut self) -> Result<u16, TraceDecodeError> {
        let mut val: u16 = 0;
        for _ in 0..4 {
            let b = self.next_byte().ok_or_else(|| {
                TraceDecodeError::new(None, None, "truncated_json", "truncated \\uXXXX escape")
            })?;
            let digit = match b {
                b'0'..=b'9' => (b - b'0') as u16,
                b'a'..=b'f' => (b - b'a' + 10) as u16,
                b'A'..=b'F' => (b - b'A' + 10) as u16,
                _ => {
                    return Err(TraceDecodeError::new(
                        None,
                        None,
                        "invalid_escape",
                        format!("invalid hex digit '{}' in \\uXXXX escape", b as char),
                    ));
                }
            };
            val = (val << 4) | digit;
        }
        Ok(val)
    }

    fn parse_string(&mut self) -> Result<String, TraceDecodeError> {
        self.skip_ws();
        self.expect_byte(b'"', "invalid_type")?;
        let mut out = String::new();
        loop {
            let b = self.next_byte().ok_or_else(|| {
                TraceDecodeError::new(None, None, "truncated_json", "unterminated JSON string")
            })?;
            match b {
                b'"' => return Ok(out),
                b'\\' => {
                    let esc = self.next_byte().ok_or_else(|| {
                        TraceDecodeError::new(
                            None,
                            None,
                            "truncated_json",
                            "unterminated escape sequence",
                        )
                    })?;
                    match esc {
                        b'"' => out.push('"'),
                        b'\\' => out.push('\\'),
                        b'/' => out.push('/'),
                        b'b' => out.push('\u{08}'),
                        b'f' => out.push('\u{0C}'),
                        b'n' => out.push('\n'),
                        b'r' => out.push('\r'),
                        b't' => out.push('\t'),
                        b'u' => {
                            let code_unit = self.parse_hex4()?;
                            if (0xD800..=0xDBFF).contains(&code_unit) {
                                // High surrogate: must be followed by \uXXXX low surrogate.
                                if self.next_byte() != Some(b'\\') || self.next_byte() != Some(b'u')
                                {
                                    return Err(TraceDecodeError::new(
                                        None,
                                        None,
                                        "invalid_escape",
                                        "lone high surrogate in JSON string",
                                    ));
                                }
                                let low = self.parse_hex4()?;
                                if !(0xDC00..=0xDFFF).contains(&low) {
                                    return Err(TraceDecodeError::new(
                                        None,
                                        None,
                                        "invalid_escape",
                                        "invalid low surrogate in JSON string",
                                    ));
                                }
                                let scalar = 0x10000
                                    + (((code_unit as u32 - 0xD800) << 10) | (low as u32 - 0xDC00));
                                let ch = char::from_u32(scalar).ok_or_else(|| {
                                    TraceDecodeError::new(
                                        None,
                                        None,
                                        "invalid_escape",
                                        "invalid unicode scalar value",
                                    )
                                })?;
                                out.push(ch);
                            } else if (0xDC00..=0xDFFF).contains(&code_unit) {
                                return Err(TraceDecodeError::new(
                                    None,
                                    None,
                                    "invalid_escape",
                                    "lone low surrogate in JSON string",
                                ));
                            } else {
                                let ch = char::from_u32(code_unit as u32).ok_or_else(|| {
                                    TraceDecodeError::new(
                                        None,
                                        None,
                                        "invalid_escape",
                                        "invalid unicode scalar value",
                                    )
                                })?;
                                out.push(ch);
                            }
                        }
                        other => {
                            return Err(TraceDecodeError::new(
                                None,
                                None,
                                "invalid_escape",
                                format!("unsupported escape sequence '\\{}'", other as char),
                            ));
                        }
                    }
                }
                c if c < 0x20 => {
                    return Err(TraceDecodeError::new(
                        None,
                        None,
                        "invalid_json",
                        format!("unescaped control character 0x{c:02x} in JSON string"),
                    ));
                }
                c if c < 0x80 => out.push(c as char),
                _ => {
                    // Multi-byte UTF-8 sequence: step back 1 and decode the full char safely.
                    let start = self.pos - 1;
                    let rest = std::str::from_utf8(&self.bytes[start..]).map_err(|_| {
                        TraceDecodeError::new(
                            None,
                            None,
                            "invalid_utf8",
                            "invalid UTF-8 sequence in JSON string",
                        )
                    })?;
                    let ch = rest.chars().next().ok_or_else(|| {
                        TraceDecodeError::new(
                            None,
                            None,
                            "truncated_json",
                            "unexpected end of UTF-8 string",
                        )
                    })?;
                    out.push(ch);
                    self.pos = start + ch.len_utf8();
                }
            }
        }
    }

    fn parse_u64(&mut self, field: &str) -> Result<u64, TraceDecodeError> {
        self.skip_ws();
        let start = self.pos;
        match self.peek() {
            Some(b'0'..=b'9') => {}
            Some(b'-') => {
                return Err(TraceDecodeError::new(
                    None,
                    None,
                    "invalid_type",
                    format!("field `{field}` must be an unsigned integer, found negative number"),
                ));
            }
            Some(_) => {
                return Err(TraceDecodeError::new(
                    None,
                    None,
                    "invalid_type",
                    format!("field `{field}` must be an unsigned integer"),
                ));
            }
            None => {
                return Err(TraceDecodeError::new(
                    None,
                    None,
                    "truncated_json",
                    format!("unexpected end of input while parsing field `{field}`"),
                ));
            }
        }

        let mut value: u64 = 0;
        let mut digits = 0usize;
        while let Some(b) = self.peek() {
            if b.is_ascii_digit() {
                digits += 1;
                if digits == 2 && self.bytes[start] == b'0' {
                    return Err(TraceDecodeError::new(
                        None,
                        None,
                        "invalid_json",
                        format!("field `{field}` contains leading zero"),
                    ));
                }
                value = value
                    .checked_mul(10)
                    .and_then(|v| v.checked_add((b - b'0') as u64))
                    .ok_or_else(|| {
                        TraceDecodeError::new(
                            None,
                            None,
                            "unsafe_uint",
                            format!("field `{field}` overflows u64"),
                        )
                    })?;
                self.pos += 1;
            } else {
                break;
            }
        }

        // Reject floats or exponents.
        if matches!(self.peek(), Some(b'.' | b'e' | b'E')) {
            return Err(TraceDecodeError::new(
                None,
                None,
                "invalid_type",
                format!("field `{field}` must be an integer, not a floating-point number"),
            ));
        }

        Ok(value)
    }

    fn parse_null(&mut self) -> bool {
        self.skip_ws();
        if self.bytes[self.pos..].starts_with(b"null") {
            self.pos += 4;
            true
        } else {
            false
        }
    }

    fn parse_opt_u64(&mut self, field: &str) -> Result<Option<u64>, TraceDecodeError> {
        self.skip_ws();
        if self.peek() == Some(b'n') {
            if self.parse_null() {
                return Ok(None);
            }
            return Err(TraceDecodeError::new(
                None,
                None,
                "invalid_json",
                format!("invalid literal while parsing field `{field}`"),
            ));
        }
        self.parse_u64(field).map(Some)
    }

    fn parse_opt_string(&mut self, field: &str) -> Result<Option<String>, TraceDecodeError> {
        self.skip_ws();
        if self.peek() == Some(b'n') {
            if self.parse_null() {
                return Ok(None);
            }
            return Err(TraceDecodeError::new(
                None,
                None,
                "invalid_json",
                format!("invalid literal while parsing field `{field}`"),
            ));
        }
        self.parse_string().map(Some)
    }
}

/// Decodes a single `trace-v1` JSON line in `TraceMode::Sim` (default).
pub fn decode_line(line: &str) -> Result<TraceEvent, TraceDecodeError> {
    decode_line_with_mode(line, TraceMode::Sim)
}

/// Decodes a single `trace-v1` JSON line under the specified [`TraceMode`].
pub fn decode_line_with_mode(line: &str, mode: TraceMode) -> Result<TraceEvent, TraceDecodeError> {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return Err(TraceDecodeError::new(
            None,
            None,
            "empty_line",
            "trace line is empty or whitespace-only",
        ));
    }

    let mut parser = JsonParser::new(trimmed);
    parser.skip_ws();
    parser.expect_byte(b'{', "invalid_json")?;
    parser.skip_ws();

    if parser.peek() == Some(b'}') {
        return Err(TraceDecodeError::new(
            None,
            None,
            "missing_field",
            "empty JSON object is missing all required trace-v1 fields",
        ));
    }

    let mut v: Option<u64> = None;
    let mut run: Option<String> = None;
    let mut seq: Option<u64> = None;
    let mut t_us: Option<u64> = None;
    let mut source: Option<String> = None;
    let mut agent: Option<String> = None;
    let mut task: Option<String> = None;
    let mut seat: Option<u64> = None;
    let mut epoch: Option<u64> = None;
    let mut scene: Option<u64> = None;
    let mut target: Option<String> = None;
    let mut branch: Option<String> = None;
    let mut approval: Option<Option<u64>> = None;
    let mut kind: Option<String> = None;
    let mut reference: Option<Option<u64>> = None;
    let mut reason: Option<Option<String>> = None;

    loop {
        parser.skip_ws();
        let key = parser.parse_string()?;
        parser.skip_ws();
        parser.expect_byte(b':', "invalid_json")?;
        parser.skip_ws();

        match key.as_str() {
            "v" => {
                if v.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `v`",
                    ));
                }
                v = Some(parser.parse_u64("v")?);
            }
            "run" => {
                if run.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `run`",
                    ));
                }
                run = Some(parser.parse_string()?);
            }
            "seq" => {
                if seq.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `seq`",
                    ));
                }
                seq = Some(parser.parse_u64("seq")?);
            }
            "t_us" => {
                if t_us.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `t_us`",
                    ));
                }
                t_us = Some(parser.parse_u64("t_us")?);
            }
            "source" => {
                if source.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `source`",
                    ));
                }
                source = Some(parser.parse_string()?);
            }
            "agent" => {
                if agent.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `agent`",
                    ));
                }
                agent = Some(parser.parse_string()?);
            }
            "task" => {
                if task.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `task`",
                    ));
                }
                task = Some(parser.parse_string()?);
            }
            "seat" => {
                if seat.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `seat`",
                    ));
                }
                seat = Some(parser.parse_u64("seat")?);
            }
            "epoch" => {
                if epoch.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `epoch`",
                    ));
                }
                epoch = Some(parser.parse_u64("epoch")?);
            }
            "scene" => {
                if scene.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `scene`",
                    ));
                }
                scene = Some(parser.parse_u64("scene")?);
            }
            "target" => {
                if target.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `target`",
                    ));
                }
                target = Some(parser.parse_string()?);
            }
            "branch" => {
                if branch.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `branch`",
                    ));
                }
                branch = Some(parser.parse_string()?);
            }
            "approval" => {
                if approval.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `approval`",
                    ));
                }
                approval = Some(parser.parse_opt_u64("approval")?);
            }
            "kind" => {
                if kind.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `kind`",
                    ));
                }
                kind = Some(parser.parse_string()?);
            }
            "ref" => {
                if reference.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `ref`",
                    ));
                }
                reference = Some(parser.parse_opt_u64("ref")?);
            }
            "reason" => {
                if reason.is_some() {
                    return Err(TraceDecodeError::new(
                        None,
                        seq,
                        "duplicate_field",
                        "duplicate field `reason`",
                    ));
                }
                reason = Some(parser.parse_opt_string("reason")?);
            }
            other => {
                return Err(TraceDecodeError::new(
                    None,
                    seq,
                    "unknown_field",
                    format!("unknown field `{other}` in trace-v1 object"),
                ));
            }
        }

        parser.skip_ws();
        match parser.next_byte() {
            Some(b',') => continue,
            Some(b'}') => break,
            Some(b) => {
                return Err(TraceDecodeError::new(
                    None,
                    seq,
                    "invalid_json",
                    format!(
                        "expected ',' or '}}' after field `{key}`, found '{}'",
                        b as char
                    ),
                ));
            }
            None => {
                return Err(TraceDecodeError::new(
                    None,
                    seq,
                    "truncated_json",
                    "unexpected end of input inside JSON object",
                ));
            }
        }
    }

    parser.skip_ws();
    if parser.pos != parser.bytes.len() {
        return Err(TraceDecodeError::new(
            None,
            seq,
            "trailing_garbage",
            format!("unexpected trailing bytes starting at offset {}", parser.pos),
        ));
    }

    let missing = |name: &str| {
        TraceDecodeError::new(
            None,
            seq,
            "missing_field",
            format!("missing required field `{name}`"),
        )
    };

    let v = v.ok_or_else(|| missing("v"))?;
    let run = run.ok_or_else(|| missing("run"))?;
    let seq = seq.ok_or_else(|| missing("seq"))?;
    let t_us = t_us.ok_or_else(|| missing("t_us"))?;
    let source = source.ok_or_else(|| missing("source"))?;
    let agent = agent.ok_or_else(|| missing("agent"))?;
    let task = task.ok_or_else(|| missing("task"))?;
    let seat = seat.ok_or_else(|| missing("seat"))?;
    let epoch = epoch.ok_or_else(|| missing("epoch"))?;
    let scene = scene.ok_or_else(|| missing("scene"))?;
    let target = target.ok_or_else(|| missing("target"))?;
    let branch = branch.ok_or_else(|| missing("branch"))?;
    let approval = approval.ok_or_else(|| missing("approval"))?;
    let kind = kind.ok_or_else(|| missing("kind"))?;
    let reference = reference.ok_or_else(|| missing("ref"))?;
    let reason = reason.ok_or_else(|| missing("reason"))?;

    if v != TRACE_SCHEMA_VERSION {
        return Err(TraceDecodeError::new(
            None,
            Some(seq),
            "invalid_version",
            format!("expected schema version {TRACE_SCHEMA_VERSION}, got {v}"),
        ));
    }

    let seq_opt = Some(seq);
    check_safe_uint(seq_opt, "v", v).map_err(|e| TraceDecodeError::from_trace_error(None, e))?;
    check_safe_uint(seq_opt, "seq", seq)
        .map_err(|e| TraceDecodeError::from_trace_error(None, e))?;
    check_safe_uint(seq_opt, "t_us", t_us)
        .map_err(|e| TraceDecodeError::from_trace_error(None, e))?;
    check_safe_uint(seq_opt, "seat", seat)
        .map_err(|e| TraceDecodeError::from_trace_error(None, e))?;
    check_safe_uint(seq_opt, "epoch", epoch)
        .map_err(|e| TraceDecodeError::from_trace_error(None, e))?;
    check_safe_uint(seq_opt, "scene", scene)
        .map_err(|e| TraceDecodeError::from_trace_error(None, e))?;
    if let Some(a) = approval {
        check_safe_uint(seq_opt, "approval", a)
            .map_err(|e| TraceDecodeError::from_trace_error(None, e))?;
    }
    if let Some(r) = reference {
        check_safe_uint(seq_opt, "ref", r)
            .map_err(|e| TraceDecodeError::from_trace_error(None, e))?;
    }

    check_slug(seq_opt, "run", &run).map_err(|e| TraceDecodeError::from_trace_error(None, e))?;
    check_slug(seq_opt, "agent", &agent)
        .map_err(|e| TraceDecodeError::from_trace_error(None, e))?;
    check_slug(seq_opt, "task", &task).map_err(|e| TraceDecodeError::from_trace_error(None, e))?;
    check_slug(seq_opt, "target", &target)
        .map_err(|e| TraceDecodeError::from_trace_error(None, e))?;
    check_slug(seq_opt, "branch", &branch)
        .map_err(|e| TraceDecodeError::from_trace_error(None, e))?;
    if let Some(ref r) = reason {
        check_slug(seq_opt, "reason", r)
            .map_err(|e| TraceDecodeError::from_trace_error(None, e))?;
    }

    let source = parse_source(&source, seq_opt)?;
    if mode == TraceMode::Live && source == TraceSource::Sim {
        return Err(TraceDecodeError::new(
            None,
            seq_opt,
            "sim_source_in_live_mode",
            "source `sim` is forbidden in live mode",
        ));
    }
    let kind = parse_kind(&kind, seq_opt)?;

    Ok(TraceEvent {
        v,
        run,
        seq,
        t_us,
        source,
        agent,
        task,
        seat,
        epoch,
        scene,
        target,
        branch,
        approval,
        kind,
        reference,
        reason,
    })
}

/// Decodes a multi-line `trace-v1` NDJSON string in `TraceMode::Sim` (default).
pub fn decode_ndjson(input: &str) -> Result<Vec<TraceEvent>, TraceDecodeError> {
    decode_ndjson_with_mode(input, TraceMode::Sim)
}

/// Decodes a multi-line `trace-v1` NDJSON string under the specified [`TraceMode`].
pub fn decode_ndjson_with_mode(
    input: &str,
    mode: TraceMode,
) -> Result<Vec<TraceEvent>, TraceDecodeError> {
    if input.is_empty() {
        return Err(TraceDecodeError::new(
            None,
            None,
            "empty_stream",
            "NDJSON trace input is empty",
        ));
    }
    let mut events = Vec::new();
    for (idx, line) in input.lines().enumerate() {
        let line_no = idx + 1;
        let event = decode_line_with_mode(line, mode).map_err(|e| e.with_line(line_no))?;
        events.push(event);
    }
    if events.is_empty() {
        return Err(TraceDecodeError::new(
            None,
            None,
            "empty_stream",
            "NDJSON trace input contains no events",
        ));
    }
    Ok(events)
}

/// Decodes a `trace-v1` NDJSON stream from a [`BufRead`] source in `TraceMode::Sim` (default).
pub fn decode_reader<R: BufRead>(reader: R) -> Result<Vec<TraceEvent>, TraceDecodeError> {
    decode_reader_with_mode(reader, TraceMode::Sim)
}

/// Decodes a `trace-v1` NDJSON stream from a [`BufRead`] source under the specified [`TraceMode`].
pub fn decode_reader_with_mode<R: BufRead>(
    mut reader: R,
    mode: TraceMode,
) -> Result<Vec<TraceEvent>, TraceDecodeError> {
    let mut events = Vec::new();
    let mut line = String::new();
    let mut line_no: usize = 0;

    loop {
        line.clear();
        let bytes = reader.read_line(&mut line).map_err(|err| {
            TraceDecodeError::new(
                Some(line_no + 1),
                None,
                "io_error",
                format!("failed to read trace line: {err}"),
            )
        })?;
        if bytes == 0 {
            break;
        }
        line_no += 1;
        let trimmed_line = line.trim_end_matches(['\r', '\n']);
        let event = decode_line_with_mode(trimmed_line, mode).map_err(|e| e.with_line(line_no))?;
        events.push(event);
    }

    if events.is_empty() {
        return Err(TraceDecodeError::new(
            None,
            None,
            "empty_stream",
            "NDJSON trace reader yielded no events",
        ));
    }
    Ok(events)
}

/// Streaming emitter that validates each `TraceEvent` and immediately writes canonical NDJSON
/// lines to a sink writer.
pub struct LiveTraceEmitter<W: Write> {
    writer: W,
    mode: TraceMode,
    events: Vec<TraceEvent>,
    poisoned: bool,
}

impl<W: Write> LiveTraceEmitter<W> {
    /// Creates a new [`LiveTraceEmitter`] defaulting to [`TraceMode::Live`].
    pub fn new(writer: W) -> Self {
        Self::with_mode(writer, TraceMode::Live)
    }

    /// Creates a new [`LiveTraceEmitter`] with an explicit [`TraceMode`].
    pub fn with_mode(writer: W, mode: TraceMode) -> Self {
        Self {
            writer,
            mode,
            events: Vec::new(),
            poisoned: false,
        }
    }

    /// Assigns contiguous zero-based `seq`, enforces mode & monotonicity, validates the stream,
    /// and writes the canonical JSON line plus `'\n'` to the underlying sink.
    ///
    /// On any validation error, the event is reverted and emitter state stays consistent.
    /// On a sink I/O error, the event is reverted and the emitter is poisoned so subsequent
    /// `push` calls fail closed.
    pub fn push(&mut self, mut event: TraceEvent) -> Result<u64, TraceError> {
        if self.poisoned {
            return Err(TraceError::new(
                None,
                "emitter_poisoned",
                "trace emitter is poisoned after a prior sink write error",
            ));
        }

        let next_seq = self.events.len() as u64;
        event.seq = next_seq;

        if self.mode == TraceMode::Live && event.source == TraceSource::Sim {
            return Err(TraceError::new(
                Some(next_seq),
                "sim_source_in_live_mode",
                "source `sim` is forbidden in live mode",
            ));
        }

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

        let line = match self.events.last().unwrap().to_json_line() {
            Ok(line) => line,
            Err(err) => {
                self.events.pop();
                return Err(err);
            }
        };

        if let Err(err) = writeln!(self.writer, "{line}") {
            self.events.pop();
            self.poisoned = true;
            return Err(TraceError::new(
                Some(next_seq),
                "io_error",
                format!("failed to write trace line to sink: {err}"),
            ));
        }

        Ok(next_seq)
    }

    /// Flushes the underlying writer.
    pub fn flush(&mut self) -> std::io::Result<()> {
        self.writer.flush()
    }

    /// Returns all events accepted and written so far.
    pub fn events(&self) -> &[TraceEvent] {
        &self.events
    }

    /// Consumes the emitter and returns the underlying writer.
    pub fn into_inner(self) -> W {
        self.writer
    }
}

impl LiveTraceEmitter<BufWriter<File>> {
    /// Opens/creates a file at `path` wrapped in a [`BufWriter`] in [`TraceMode::Live`].
    pub fn from_file(path: &Path) -> std::io::Result<Self> {
        let file = File::create(path)?;
        Ok(Self::new(BufWriter::new(file)))
    }
}
