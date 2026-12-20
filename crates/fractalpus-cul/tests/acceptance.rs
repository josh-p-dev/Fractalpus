use std::collections::{BTreeMap, BTreeSet};
use std::process::Command;

use fractalpus_cul::trace::{
    validate_stream, TraceEvent, TraceKind, TraceSource, TRACE_SCHEMA_VERSION,
};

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

#[derive(Debug, Clone, PartialEq, Eq)]
enum JsonValue {
    Null,
    Bool(bool),
    Number(String),
    String(String),
    Array(Vec<JsonValue>),
    Object(BTreeMap<String, JsonValue>),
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

    fn parse(mut self) -> Result<JsonValue, String> {
        self.skip_ws();
        let value = self.parse_value()?;
        self.skip_ws();
        if self.pos != self.bytes.len() {
            return Err(format!(
                "trailing non-whitespace byte 0x{:02x} at offset {}",
                self.bytes[self.pos], self.pos
            ));
        }
        Ok(value)
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn next_byte(&mut self) -> Option<u8> {
        let b = self.peek()?;
        self.pos += 1;
        Some(b)
    }

    fn skip_ws(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            self.pos += 1;
        }
    }

    fn expect_bytes(&mut self, expected: &[u8]) -> Result<(), String> {
        let end = self.pos + expected.len();
        if end <= self.bytes.len() && &self.bytes[self.pos..end] == expected {
            self.pos = end;
            Ok(())
        } else {
            Err(format!(
                "expected '{}' at offset {}",
                String::from_utf8_lossy(expected),
                self.pos
            ))
        }
    }

    fn parse_value(&mut self) -> Result<JsonValue, String> {
        self.skip_ws();
        match self.peek() {
            Some(b'n') => {
                self.expect_bytes(b"null")?;
                Ok(JsonValue::Null)
            }
            Some(b't') => {
                self.expect_bytes(b"true")?;
                Ok(JsonValue::Bool(true))
            }
            Some(b'f') => {
                self.expect_bytes(b"false")?;
                Ok(JsonValue::Bool(false))
            }
            Some(b'"') => Ok(JsonValue::String(self.parse_string()?)),
            Some(b'[') => self.parse_array(),
            Some(b'{') => self.parse_object(),
            Some(b'-' | b'0'..=b'9') => Ok(JsonValue::Number(self.parse_number()?)),
            Some(b) => Err(format!(
                "unexpected byte 0x{b:02x} at offset {}",
                self.pos
            )),
            None => Err(format!("unexpected end of input at offset {}", self.pos)),
        }
    }

    fn parse_hex4(&mut self) -> Result<u16, String> {
        let start = self.pos;
        if start + 4 > self.bytes.len() {
            return Err(format!("incomplete \\u escape at offset {start}"));
        }
        let mut val: u16 = 0;
        for i in 0..4 {
            let b = self.bytes[start + i];
            let digit = match b {
                b'0'..=b'9' => (b - b'0') as u16,
                b'a'..=b'f' => (b - b'a' + 10) as u16,
                b'A'..=b'F' => (b - b'A' + 10) as u16,
                _ => {
                    return Err(format!(
                        "invalid hex digit 0x{b:02x} in \\u escape at offset {}",
                        start + i
                    ));
                }
            };
            val = (val << 4) | digit;
        }
        self.pos += 4;
        Ok(val)
    }

    fn parse_string(&mut self) -> Result<String, String> {
        if self.next_byte() != Some(b'"') {
            return Err(format!("expected '\"' at offset {}", self.pos));
        }
        let mut out = String::new();
        loop {
            let start = self.pos;
            match self.next_byte() {
                Some(b'"') => return Ok(out),
                Some(b'\\') => match self.next_byte() {
                    Some(b'"') => out.push('"'),
                    Some(b'\\') => out.push('\\'),
                    Some(b'/') => out.push('/'),
                    Some(b'b') => out.push('\u{0008}'),
                    Some(b'f') => out.push('\u{000C}'),
                    Some(b'n') => out.push('\n'),
                    Some(b'r') => out.push('\r'),
                    Some(b't') => out.push('\t'),
                    Some(b'u') => {
                        let code = self.parse_hex4()?;
                        if (0xD800..=0xDBFF).contains(&code) {
                            if self.next_byte() != Some(b'\\') || self.next_byte() != Some(b'u') {
                                return Err(format!(
                                    "missing low surrogate after high surrogate 0x{code:04X} at offset {}",
                                    self.pos
                                ));
                            }
                            let low = self.parse_hex4()?;
                            if !(0xDC00..=0xDFFF).contains(&low) {
                                return Err(format!(
                                    "invalid low surrogate 0x{low:04X} at offset {}",
                                    self.pos
                                ));
                            }
                            let scalar = 0x10000
                                + (((code - 0xD800) as u32) << 10)
                                + ((low - 0xDC00) as u32);
                            let ch = char::from_u32(scalar).ok_or_else(|| {
                                format!("invalid unicode scalar 0x{scalar:X}")
                            })?;
                            out.push(ch);
                        } else if (0xDC00..=0xDFFF).contains(&code) {
                            return Err(format!(
                                "unexpected low surrogate 0x{code:04X} at offset {start}"
                            ));
                        } else {
                            let ch = char::from_u32(code as u32).ok_or_else(|| {
                                format!("invalid unicode scalar 0x{code:04X}")
                            })?;
                            out.push(ch);
                        }
                    }
                    Some(b) => {
                        return Err(format!("invalid escape '\\{}' at offset {start}", b as char));
                    }
                    None => return Err("unterminated escape sequence in string".to_string()),
                },
                Some(b) if b < 0x20 => {
                    return Err(format!(
                        "unescaped control character 0x{b:02x} in string at offset {start}"
                    ));
                }
                Some(_) => {
                    // Advance through a full valid UTF-8 character starting at `start`.
                    let rest = std::str::from_utf8(&self.bytes[start..]).map_err(|_| {
                        format!("invalid UTF-8 in JSON string at offset {start}")
                    })?;
                    let ch = rest
                        .chars()
                        .next()
                        .ok_or_else(|| format!("unexpected end of UTF-8 at offset {start}"))?;
                    out.push(ch);
                    self.pos = start + ch.len_utf8();
                }
                None => return Err("unterminated JSON string".to_string()),
            }
        }
    }

    fn parse_number(&mut self) -> Result<String, String> {
        let start = self.pos;
        if self.peek() == Some(b'-') {
            self.pos += 1;
        }
        match self.peek() {
            Some(b'0') => {
                self.pos += 1;
            }
            Some(b'1'..=b'9') => {
                self.pos += 1;
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }
            _ => {
                return Err(format!("invalid JSON number at offset {start}"));
            }
        }
        if self.peek() == Some(b'.') {
            self.pos += 1;
            let frac_start = self.pos;
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
            if self.pos == frac_start {
                return Err(format!(
                    "expected digit after decimal point at offset {frac_start}"
                ));
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            self.pos += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.pos += 1;
            }
            let exp_start = self.pos;
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
            if self.pos == exp_start {
                return Err(format!(
                    "expected digit in exponent at offset {exp_start}"
                ));
            }
        }
        let s = std::str::from_utf8(&self.bytes[start..self.pos])
            .map_err(|_| format!("invalid UTF-8 in number at offset {start}"))?;
        Ok(s.to_string())
    }

    fn parse_array(&mut self) -> Result<JsonValue, String> {
        self.pos += 1; // consume '['
        let mut items = Vec::new();
        self.skip_ws();
        if self.peek() == Some(b']') {
            self.pos += 1;
            return Ok(JsonValue::Array(items));
        }
        loop {
            let item = self.parse_value()?;
            items.push(item);
            self.skip_ws();
            match self.next_byte() {
                Some(b',') => {
                    self.skip_ws();
                    if self.peek() == Some(b']') {
                        return Err(format!("trailing comma in array at offset {}", self.pos));
                    }
                }
                Some(b']') => return Ok(JsonValue::Array(items)),
                Some(b) => {
                    return Err(format!(
                        "expected ',' or ']' in array, found 0x{b:02x} at offset {}",
                        self.pos - 1
                    ));
                }
                None => return Err("unterminated JSON array".to_string()),
            }
        }
    }

    fn parse_object(&mut self) -> Result<JsonValue, String> {
        self.pos += 1; // consume '{'
        let mut map = BTreeMap::new();
        self.skip_ws();
        if self.peek() == Some(b'}') {
            self.pos += 1;
            return Ok(JsonValue::Object(map));
        }
        loop {
            self.skip_ws();
            if self.peek() != Some(b'"') {
                return Err(format!(
                    "expected quoted object key at offset {}",
                    self.pos
                ));
            }
            let key = self.parse_string()?;
            self.skip_ws();
            match self.next_byte() {
                Some(b':') => {}
                Some(b) => {
                    return Err(format!(
                        "expected ':' after key '{key}', found 0x{b:02x} at offset {}",
                        self.pos - 1
                    ));
                }
                None => return Err(format!("expected ':' after key '{key}'")),
            }
            let value = self.parse_value()?;
            if map.insert(key.clone(), value).is_some() {
                return Err(format!("duplicate key '{key}' in JSON object"));
            }
            self.skip_ws();
            match self.next_byte() {
                Some(b',') => {
                    self.skip_ws();
                    if self.peek() == Some(b'}') {
                        return Err(format!("trailing comma in object at offset {}", self.pos));
                    }
                }
                Some(b'}') => return Ok(JsonValue::Object(map)),
                Some(b) => {
                    return Err(format!(
                        "expected ',' or '}}' in object, found 0x{b:02x} at offset {}",
                        self.pos - 1
                    ));
                }
                None => return Err("unterminated JSON object".to_string()),
            }
        }
    }
}

fn parse_json(raw: &str) -> Result<JsonValue, String> {
    JsonParser::new(raw).parse()
}

fn parse_sweep_json(raw: &str) -> Vec<BTreeMap<String, JsonValue>> {
    let root = parse_json(raw)
        .unwrap_or_else(|err| panic!("invalid JSON in sweep stdout: {err}\nraw:\n{raw}"));
    let JsonValue::Array(items) = root else {
        panic!("expected top-level JSON array in sweep stdout, got: {root:?}");
    };
    items
        .into_iter()
        .enumerate()
        .map(|(i, item)| match item {
            JsonValue::Object(map) => map,
            other => panic!("expected JSON object at sweep index {i}, got: {other:?}"),
        })
        .collect()
}

fn get_u64(row: &BTreeMap<String, JsonValue>, key: &str) -> u64 {
    match row.get(key) {
        Some(JsonValue::Number(raw)) => raw.parse::<u64>().unwrap_or_else(|err| {
            panic!("field '{key}' is not a valid non-negative integer ({raw:?}) in {row:?}: {err}")
        }),
        Some(other) => panic!("expected JSON number for field '{key}', got {other:?} in {row:?}"),
        None => panic!("missing integer field '{key}' in sweep row: {row:?}"),
    }
}

fn get_str<'a>(row: &'a BTreeMap<String, JsonValue>, key: &str) -> &'a str {
    match row.get(key) {
        Some(JsonValue::String(s)) => s.as_str(),
        Some(other) => panic!("expected JSON string for field '{key}', got {other:?} in {row:?}"),
        None => panic!("missing string field '{key}' in sweep row: {row:?}"),
    }
}

fn is_null(row: &BTreeMap<String, JsonValue>, key: &str) -> bool {
    match row.get(key) {
        Some(val) => matches!(val, JsonValue::Null),
        None => panic!("missing field '{key}' in sweep row: {row:?}"),
    }
}

#[test]
fn strict_json_parser_accepts_valid_and_rejects_malformed() {
    let valid = r#"{"a": null, "b": true, "c": false, "d": -12.34e+2, "e": "hi\n\"\\\u0041", "f": [1, {"nested": 0}]}"#;
    let parsed = parse_json(valid).expect("expected valid JSON to parse");
    let JsonValue::Object(obj) = parsed else {
        panic!("expected object");
    };
    assert!(is_null(&obj, "a"));
    assert_eq!(obj.get("b"), Some(&JsonValue::Bool(true)));
    assert_eq!(obj.get("c"), Some(&JsonValue::Bool(false)));
    assert_eq!(obj.get("d"), Some(&JsonValue::Number("-12.34e+2".to_string())));
    assert_eq!(get_str(&obj, "e"), "hi\n\"\\A");
    match obj.get("f") {
        Some(JsonValue::Array(arr)) => assert_eq!(arr.len(), 2),
        other => panic!("expected array for 'f', got {other:?}"),
    }

    let invalid_cases = [
        ("missing comma between objects", r#"[{"a":1}{"b":2}]"#),
        ("trailing comma in object", r#"{"a":1,}"#),
        ("trailing comma in array", r#"[1,2,]"#),
        ("unquoted key", r#"{a:1}"#),
        ("trailing garbage", r#"{"a":1} extra"#),
        ("duplicate key", r#"{"a":1,"a":2}"#),
        ("unescaped control char", "{\"a\":\"bad\nline\"}"),
        ("leading zero number", r#"{"a":01}"#),
    ];
    for (name, input) in invalid_cases {
        assert!(
            parse_json(input).is_err(),
            "expected strict JSON parser to reject {name}: {input:?}"
        );
    }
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

    let rows = parse_sweep_json(&stdout);
    assert_eq!(
        rows.len(),
        12,
        "expected exactly 12 sweep entries, got {}:\n{stdout}",
        rows.len()
    );

    let mut seen_pairs = BTreeSet::new();
    for row in &rows {
        let mode = get_str(row, "mode");
        let requesters = get_u64(row, "requesters");
        assert!(
            seen_pairs.insert((mode.to_string(), requesters)),
            "duplicate (mode, requesters) pair ({mode}, {requesters}) in sweep JSON"
        );

        let wrong_effects = get_u64(row, "wrong_effects");
        let duplicate_effects = get_u64(row, "duplicate_effects");
        let correct_completions = get_u64(row, "correct_completions");
        let abstentions = get_u64(row, "abstentions");
        assert_eq!(wrong_effects, 0, "expected wrong_effects=0 in {row:?}");
        assert_eq!(
            duplicate_effects, 0,
            "expected duplicate_effects=0 in {row:?}"
        );
        assert_eq!(
            correct_completions + abstentions,
            40,
            "expected correct_completions + abstentions == 40 in {row:?}"
        );

        assert_eq!(
            get_str(row, "latency_model"),
            "deterministic_single_seat_queue",
            "unexpected latency_model in {row:?}"
        );
        if requesters == 1 {
            assert_eq!(
                get_str(row, "takeover_delay_source"),
                "unavailable_single_requester",
                "unexpected takeover_delay_source for single requester in {row:?}"
            );
            assert_eq!(
                get_u64(row, "takeover_delay_samples"),
                0,
                "expected takeover_delay_samples=0 for single requester in {row:?}"
            );
            assert!(
                is_null(row, "takeover_delay_us"),
                "expected takeover_delay_us=null for single requester in {row:?}"
            );
        } else {
            assert_eq!(
                get_str(row, "takeover_delay_source"),
                "measured_arbiter_handoff_wall_clock",
                "unexpected takeover_delay_source for multi-requester in {row:?}"
            );
            assert_eq!(
                get_u64(row, "takeover_delay_samples"),
                39,
                "expected takeover_delay_samples=39 for multi-requester in {row:?}"
            );
            let _ = get_u64(row, "takeover_delay_us");
        }

        assert_eq!(
            get_u64(row, "slot_budget_us"),
            1000,
            "expected slot_budget_us=1000 in {row:?}"
        );
        assert_eq!(
            get_str(row, "missed_slots_source"),
            "measured_wall_clock_vs_slot_budget",
            "unexpected missed_slots_source in {row:?}"
        );
        let missed_slots = get_u64(row, "missed_slots");
        assert!(
            missed_slots <= 40,
            "expected missed_slots <= 40, got {missed_slots} in {row:?}"
        );
        assert_eq!(
            get_str(row, "evidence_age_source"),
            "measured_wall_clock",
            "unexpected evidence_age_source in {row:?}"
        );
        let _ = get_u64(row, "evidence_age_us");
    }

    let mut expected_pairs = BTreeSet::new();
    for mode in ["shared_views", "unrelated_views"] {
        for req in [1_u64, 2, 4, 8, 16, 40] {
            expected_pairs.insert((mode.to_string(), req));
        }
    }
    assert_eq!(seen_pairs, expected_pairs);
}

#[test]
fn cul_identity_sweep_inject_wrong_effect_fails_nonzero() {
    let baseline_out = run_bin(env!("CARGO_BIN_EXE_cul_identity"), &["--sweep"]);
    assert!(baseline_out.status.success());
    let baseline_rows = parse_sweep_json(&String::from_utf8_lossy(&baseline_out.stdout));
    let baseline_total_abstentions: u64 =
        baseline_rows.iter().map(|r| get_u64(r, "abstentions")).sum();

    let out = run_bin(
        env!("CARGO_BIN_EXE_cul_identity"),
        &["--sweep", "--sweep-inject-wrong-effect"],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        !out.status.success(),
        "expected non-zero exit for --sweep-inject-wrong-effect\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );

    let rows = parse_sweep_json(&stdout);
    assert_eq!(rows.len(), 12);
    let total_wrong: u64 = rows.iter().map(|r| get_u64(r, "wrong_effects")).sum();
    let total_abstentions: u64 = rows.iter().map(|r| get_u64(r, "abstentions")).sum();
    assert!(total_wrong > 0, "expected wrong_effects > 0 in {rows:?}");
    assert!(
        total_abstentions <= baseline_total_abstentions,
        "injected wrong effect inflated abstentions ({total_abstentions} > {baseline_total_abstentions})"
    );
    for row in rows.iter().filter(|r| get_u64(r, "wrong_effects") > 0) {
        let sum = get_u64(row, "correct_completions")
            + get_u64(row, "abstentions")
            + get_u64(row, "wrong_effects");
        assert!(sum >= 40, "expected completions+abstentions+wrong >= 40 in {row:?}");
    }
}

#[test]
fn cul_identity_sweep_inject_duplicate_effect_fails_nonzero() {
    let baseline_out = run_bin(env!("CARGO_BIN_EXE_cul_identity"), &["--sweep"]);
    assert!(baseline_out.status.success());
    let baseline_rows = parse_sweep_json(&String::from_utf8_lossy(&baseline_out.stdout));
    let baseline_total_abstentions: u64 =
        baseline_rows.iter().map(|r| get_u64(r, "abstentions")).sum();

    let out = run_bin(
        env!("CARGO_BIN_EXE_cul_identity"),
        &["--sweep", "--sweep-inject-duplicate-effect"],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        !out.status.success(),
        "expected non-zero exit for --sweep-inject-duplicate-effect\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );

    let rows = parse_sweep_json(&stdout);
    assert_eq!(rows.len(), 12);
    let total_dup: u64 = rows.iter().map(|r| get_u64(r, "duplicate_effects")).sum();
    let total_abstentions: u64 = rows.iter().map(|r| get_u64(r, "abstentions")).sum();
    assert!(total_dup > 0, "expected duplicate_effects > 0 in {rows:?}");
    assert!(
        total_abstentions <= baseline_total_abstentions,
        "injected duplicate effect inflated abstentions ({total_abstentions} > {baseline_total_abstentions})"
    );
}

#[test]
fn cul_identity_rejects_sweep_inject_flags_without_sweep() {
    for flag in [
        "--sweep-inject-wrong-effect",
        "--sweep-inject-duplicate-effect",
    ] {
        let out = run_bin(env!("CARGO_BIN_EXE_cul_identity"), &[flag]);
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(
            !out.status.success(),
            "expected non-zero exit for {flag} without --sweep\nstdout:\n{stdout}\nstderr:\n{stderr}"
        );
        assert!(
            stderr.contains("--sweep"),
            "expected stderr for {flag} without --sweep to mention --sweep, got:\n{stderr}"
        );
    }
}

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
