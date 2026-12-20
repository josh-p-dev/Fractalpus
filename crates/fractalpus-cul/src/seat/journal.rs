use std::collections::{HashMap, HashSet};
use std::error::Error;
use std::fmt;
use std::fs::{File, OpenOptions};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};

use super::types::*;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum JournalWalError {
    Io(String),
    CorruptLine { line_number: usize, reason: String },
    TruncatedTail { line_number: usize },
    MissingField { line_number: usize, field: &'static str },
    AlreadyOpen { path: PathBuf },
}

impl fmt::Display for JournalWalError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            JournalWalError::Io(msg) => write!(f, "journal WAL I/O error: {msg}"),
            JournalWalError::CorruptLine { line_number, reason } => {
                write!(f, "journal WAL corrupt line {line_number}: {reason}")
            }
            JournalWalError::TruncatedTail { line_number } => {
                write!(f, "journal WAL truncated trailing line {line_number}")
            }
            JournalWalError::MissingField { line_number, field } => {
                write!(
                    f,
                    "journal WAL line {line_number} missing required field '{field}'"
                )
            }
            JournalWalError::AlreadyOpen { path } => {
                write!(f, "journal WAL already open at '{}'", path.display())
            }
        }
    }
}

impl Error for JournalWalError {}

fn active_wal_registry() -> &'static Mutex<HashSet<PathBuf>> {
    static ACTIVE_WALS: OnceLock<Mutex<HashSet<PathBuf>>> = OnceLock::new();
    ACTIVE_WALS.get_or_init(|| Mutex::new(HashSet::new()))
}

fn normalize_wal_path(path: &Path) -> Result<PathBuf, JournalWalError> {
    if path.exists() {
        return std::fs::canonicalize(path).map_err(|e| JournalWalError::Io(e.to_string()));
    }
    if let Some(parent) = path.parent() {
        let parent_dir = if parent.as_os_str().is_empty() {
            Path::new(".")
        } else {
            parent
        };
        let canon_parent =
            std::fs::canonicalize(parent_dir).map_err(|e| JournalWalError::Io(e.to_string()))?;
        if let Some(file_name) = path.file_name() {
            return Ok(canon_parent.join(file_name));
        }
    }
    std::env::current_dir()
        .map(|cwd| cwd.join(path))
        .map_err(|e| JournalWalError::Io(e.to_string()))
}

#[derive(Debug)]
struct WalWriter {
    path: PathBuf,
    file: Mutex<File>,
}

impl WalWriter {
    fn append_record(&self, record: &EffectRecord) -> Result<(), JournalWalError> {
        let mut line = serialize_record_ndjson(record);
        line.push('\n');
        let mut guard = self
            .file
            .lock()
            .map_err(|_| JournalWalError::Io("WAL mutex poisoned".to_string()))?;
        guard
            .write_all(line.as_bytes())
            .map_err(|e| JournalWalError::Io(e.to_string()))?;
        guard
            .flush()
            .map_err(|e| JournalWalError::Io(e.to_string()))?;
        guard
            .sync_data()
            .map_err(|e| JournalWalError::Io(e.to_string()))?;
        Ok(())
    }
}

impl Drop for WalWriter {
    fn drop(&mut self) {
        if let Ok(mut reg) = active_wal_registry().lock() {
            reg.remove(&self.path);
        }
    }
}

#[derive(Clone, Debug)]
pub struct EffectJournal {
    records: Arc<Mutex<HashMap<String, EffectRecord>>>,
    wal: Option<Arc<WalWriter>>,
}

impl Default for EffectJournal {
    fn default() -> Self {
        Self::new()
    }
}

impl EffectJournal {
    pub fn new() -> Self {
        Self {
            records: Arc::new(Mutex::new(HashMap::new())),
            wal: None,
        }
    }

    /// Opens or creates an append-only NDJSON WAL file, replays all existing records
    /// into memory, and fails closed on any corrupt, truncated, or incomplete entry.
    /// Rejects opening a path that is already open in this process.
    pub fn open_wal(path: impl AsRef<Path>) -> Result<Self, JournalWalError> {
        let path_buf = path.as_ref().to_path_buf();
        if let Some(parent) = path_buf.parent() {
            if !parent.as_os_str().is_empty() {
                std::fs::create_dir_all(parent)
                    .map_err(|e| JournalWalError::Io(e.to_string()))?;
            }
        }

        let canonical_path = normalize_wal_path(&path_buf)?;
        {
            let mut reg = active_wal_registry()
                .lock()
                .map_err(|_| JournalWalError::Io("active WAL registry poisoned".to_string()))?;
            if !reg.insert(canonical_path.clone()) {
                return Err(JournalWalError::AlreadyOpen {
                    path: canonical_path,
                });
            }
        }

        let result = (|| {
            let mut records = HashMap::new();
            if canonical_path.exists() {
                let mut reader = File::open(&canonical_path)
                    .map_err(|e| JournalWalError::Io(e.to_string()))?;
                let mut raw = String::new();
                reader
                    .read_to_string(&mut raw)
                    .map_err(|e| JournalWalError::Io(e.to_string()))?;

                if !raw.is_empty() {
                    if !raw.ends_with('\n') {
                        let line_number = raw.split('\n').count();
                        return Err(JournalWalError::TruncatedTail { line_number });
                    }
                    for (idx, line) in raw.split('\n').enumerate() {
                        if line.is_empty() {
                            continue;
                        }
                        let line_number = idx + 1;
                        let mut rec = parse_record_ndjson(line, line_number)?;
                        if rec.state == EffectState::Dispatched {
                            // Unresolved crash before confirmation: require explicit reconciliation.
                            rec.state = EffectState::Unknown;
                        }
                        records.insert(rec.effect_id.clone(), rec);
                    }
                }
            }

            let file = OpenOptions::new()
                .create(true)
                .append(true)
                .open(&canonical_path)
                .map_err(|e| JournalWalError::Io(e.to_string()))?;

            Ok(Self {
                records: Arc::new(Mutex::new(records)),
                wal: Some(Arc::new(WalWriter {
                    path: canonical_path.clone(),
                    file: Mutex::new(file),
                })),
            })
        })();

        if result.is_err() {
            if let Ok(mut reg) = active_wal_registry().lock() {
                reg.remove(&canonical_path);
            }
        }

        result
    }

    pub fn wal_path(&self) -> Option<&Path> {
        self.wal.as_ref().map(|w| w.path.as_path())
    }

    pub fn len(&self) -> usize {
        self.records
            .lock()
            .expect("EffectJournal records mutex poisoned")
            .len()
    }

    pub fn is_empty(&self) -> bool {
        self.records
            .lock()
            .expect("EffectJournal records mutex poisoned")
            .is_empty()
    }

    fn persist_if_wal(&self, record: &EffectRecord) {
        if let Some(ref wal) = self.wal {
            if let Err(err) = wal.append_record(record) {
                panic!("failed to persist EffectJournal WAL record: {err}");
            }
        }
    }

    pub fn prepare(&mut self, req: &ApplyRequest) -> Result<(), RejectReason> {
        let mut records = self
            .records
            .lock()
            .map_err(|_| RejectReason::BlockedUnknownEffect)?;
        if let Some(existing) = records.get(&req.effect_id) {
            match existing.state {
                EffectState::Confirmed => return Err(RejectReason::DuplicateConfirmedEffect),
                EffectState::Unknown => return Err(RejectReason::BlockedUnknownEffect),
                EffectState::Prepared | EffectState::Dispatched | EffectState::Rejected => {}
            }
        }

        let record = EffectRecord {
            effect_id: req.effect_id.clone(),
            state: EffectState::Prepared,
            seat_generation: req.seat_generation,
            scene_id: req.scene_id.clone(),
            record_id: req.record_id.clone(),
            revision: req.expected_revision,
            grant_id: req.grant_id.clone(),
            agent_id: req.agent_id.clone(),
            reject_reason: None,
        };
        if let Some(ref wal) = self.wal {
            if wal.append_record(&record).is_err() {
                return Err(RejectReason::BlockedUnknownEffect);
            }
        }
        records.insert(req.effect_id.clone(), record);
        Ok(())
    }

    pub fn mark_dispatched(&mut self, effect_id: &str) {
        let mut records = self
            .records
            .lock()
            .expect("EffectJournal records mutex poisoned");
        if let Some(rec) = records.get_mut(effect_id) {
            rec.state = EffectState::Dispatched;
            let snapshot = rec.clone();
            self.persist_if_wal(&snapshot);
        }
    }

    pub fn mark_confirmed(&mut self, effect_id: &str, new_revision: u64) {
        let mut records = self
            .records
            .lock()
            .expect("EffectJournal records mutex poisoned");
        if let Some(rec) = records.get_mut(effect_id) {
            rec.state = EffectState::Confirmed;
            rec.revision = new_revision;
            rec.reject_reason = None;
            let snapshot = rec.clone();
            self.persist_if_wal(&snapshot);
        }
    }

    pub fn mark_rejected(&mut self, effect_id: &str, reason: RejectReason) {
        let mut records = self
            .records
            .lock()
            .expect("EffectJournal records mutex poisoned");
        if let Some(rec) = records.get_mut(effect_id) {
            rec.state = EffectState::Rejected;
            rec.reject_reason = Some(reason);
            let snapshot = rec.clone();
            self.persist_if_wal(&snapshot);
        }
    }

    pub fn mark_unknown(&mut self, effect_id: &str) {
        let mut records = self
            .records
            .lock()
            .expect("EffectJournal records mutex poisoned");
        if let Some(rec) = records.get_mut(effect_id) {
            rec.state = EffectState::Unknown;
            let snapshot = rec.clone();
            self.persist_if_wal(&snapshot);
        }
    }

    pub fn get(&self, effect_id: &str) -> Option<EffectRecord> {
        self.records
            .lock()
            .expect("EffectJournal records mutex poisoned")
            .get(effect_id)
            .cloned()
    }

    pub fn reconcile_with_fixture(
        &mut self,
        effect_id: &str,
        fixture: &dyn OwnedFixture,
    ) -> ReconcileOutcome {
        let mut records = self
            .records
            .lock()
            .expect("EffectJournal records mutex poisoned");
        match fixture.read_effect(effect_id) {
            Ok(rec) => {
                let outcome = match rec.state {
                    EffectState::Confirmed => ReconcileOutcome::AlreadyConfirmed,
                    EffectState::Unknown | EffectState::Dispatched | EffectState::Prepared => {
                        ReconcileOutcome::BlockedUnknown
                    }
                    EffectState::Rejected => ReconcileOutcome::PreviouslyRejected,
                };
                self.persist_if_wal(&rec);
                records.insert(effect_id.to_string(), rec);
                outcome
            }
            Err(_) => match records.get(effect_id).map(|r| r.state) {
                Some(EffectState::Confirmed) => ReconcileOutcome::AlreadyConfirmed,
                Some(EffectState::Rejected) => ReconcileOutcome::PreviouslyRejected,
                Some(EffectState::Unknown) => ReconcileOutcome::BlockedUnknown,
                _ => ReconcileOutcome::SafeToDispatch,
            },
        }
    }
}

fn effect_state_to_str(state: EffectState) -> &'static str {
    match state {
        EffectState::Prepared => "Prepared",
        EffectState::Dispatched => "Dispatched",
        EffectState::Confirmed => "Confirmed",
        EffectState::Rejected => "Rejected",
        EffectState::Unknown => "Unknown",
    }
}

fn parse_effect_state(s: &str, line_number: usize) -> Result<EffectState, JournalWalError> {
    match s {
        "Prepared" => Ok(EffectState::Prepared),
        "Dispatched" => Ok(EffectState::Dispatched),
        "Confirmed" => Ok(EffectState::Confirmed),
        "Rejected" => Ok(EffectState::Rejected),
        "Unknown" => Ok(EffectState::Unknown),
        other => Err(JournalWalError::CorruptLine {
            line_number,
            reason: format!("unknown EffectState '{other}'"),
        }),
    }
}

fn reject_reason_to_str(reason: RejectReason) -> &'static str {
    match reason {
        RejectReason::Stopped => "Stopped",
        RejectReason::PausedAwaitingResume => "PausedAwaitingResume",
        RejectReason::NeedsFreshObserve => "NeedsFreshObserve",
        RejectReason::ForeignWindow => "ForeignWindow",
        RejectReason::UntrustedBinding => "UntrustedBinding",
        RejectReason::OutOfScope => "OutOfScope",
        RejectReason::Expired => "Expired",
        RejectReason::DeadlineExceeded => "DeadlineExceeded",
        RejectReason::StaleGeneration => "StaleGeneration",
        RejectReason::StaleRevision => "StaleRevision",
        RejectReason::SeatBusy => "SeatBusy",
        RejectReason::ObjectReserved => "ObjectReserved",
        RejectReason::DragLocked => "DragLocked",
        RejectReason::DuplicateConfirmedEffect => "DuplicateConfirmedEffect",
        RejectReason::BlockedUnknownEffect => "BlockedUnknownEffect",
        RejectReason::SupersededTick => "SupersededTick",
    }
}

fn parse_reject_reason(s: &str, line_number: usize) -> Result<RejectReason, JournalWalError> {
    match s {
        "Stopped" => Ok(RejectReason::Stopped),
        "PausedAwaitingResume" => Ok(RejectReason::PausedAwaitingResume),
        "NeedsFreshObserve" => Ok(RejectReason::NeedsFreshObserve),
        "ForeignWindow" => Ok(RejectReason::ForeignWindow),
        "UntrustedBinding" => Ok(RejectReason::UntrustedBinding),
        "OutOfScope" => Ok(RejectReason::OutOfScope),
        "Expired" => Ok(RejectReason::Expired),
        "DeadlineExceeded" => Ok(RejectReason::DeadlineExceeded),
        "StaleGeneration" => Ok(RejectReason::StaleGeneration),
        "StaleRevision" => Ok(RejectReason::StaleRevision),
        "SeatBusy" => Ok(RejectReason::SeatBusy),
        "ObjectReserved" => Ok(RejectReason::ObjectReserved),
        "DragLocked" => Ok(RejectReason::DragLocked),
        "DuplicateConfirmedEffect" => Ok(RejectReason::DuplicateConfirmedEffect),
        "BlockedUnknownEffect" => Ok(RejectReason::BlockedUnknownEffect),
        "SupersededTick" => Ok(RejectReason::SupersededTick),
        other => Err(JournalWalError::CorruptLine {
            line_number,
            reason: format!("unknown RejectReason '{other}'"),
        }),
    }
}

fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn serialize_record_ndjson(rec: &EffectRecord) -> String {
    let reason = match rec.reject_reason {
        Some(r) => json_escape(reject_reason_to_str(r)),
        None => "null".to_string(),
    };
    format!(
        "{{\"effect_id\":{},\"state\":{},\"seat_generation\":{},\"scene_id\":{},\"record_id\":{},\"revision\":{},\"grant_id\":{},\"agent_id\":{},\"reject_reason\":{}}}",
        json_escape(&rec.effect_id),
        json_escape(effect_state_to_str(rec.state)),
        rec.seat_generation,
        json_escape(&rec.scene_id),
        json_escape(&rec.record_id),
        rec.revision,
        json_escape(&rec.grant_id),
        json_escape(&rec.agent_id),
        reason
    )
}

#[derive(Debug)]
enum JsonVal {
    Str(String),
    Num(u64),
    Null,
}

fn parse_json_string(chars: &[char], pos: &mut usize, line_number: usize) -> Result<String, JournalWalError> {
    if chars.get(*pos) != Some(&'"') {
        return Err(JournalWalError::CorruptLine {
            line_number,
            reason: "expected '\"'".to_string(),
        });
    }
    *pos += 1;
    let mut out = String::new();
    while let Some(&ch) = chars.get(*pos) {
        *pos += 1;
        if ch == '"' {
            return Ok(out);
        }
        if ch == '\\' {
            let esc = chars.get(*pos).copied().ok_or_else(|| JournalWalError::CorruptLine {
                line_number,
                reason: "unterminated escape sequence".to_string(),
            })?;
            *pos += 1;
            match esc {
                '"' => out.push('"'),
                '\\' => out.push('\\'),
                'n' => out.push('\n'),
                'r' => out.push('\r'),
                't' => out.push('\t'),
                other => {
                    return Err(JournalWalError::CorruptLine {
                        line_number,
                        reason: format!("unsupported escape '\\{other}'"),
                    });
                }
            }
        } else {
            out.push(ch);
        }
    }
    Err(JournalWalError::CorruptLine {
        line_number,
        reason: "unterminated string literal".to_string(),
    })
}

fn skip_ws(chars: &[char], pos: &mut usize) {
    while let Some(&ch) = chars.get(*pos) {
        if ch == ' ' || ch == '\t' || ch == '\r' {
            *pos += 1;
        } else {
            break;
        }
    }
}

fn parse_record_ndjson(line: &str, line_number: usize) -> Result<EffectRecord, JournalWalError> {
    let chars: Vec<char> = line.chars().collect();
    let mut pos = 0;
    skip_ws(&chars, &mut pos);
    if chars.get(pos) != Some(&'{') {
        return Err(JournalWalError::CorruptLine {
            line_number,
            reason: "expected '{' at start of JSON object".to_string(),
        });
    }
    pos += 1;

    let mut fields: HashMap<String, JsonVal> = HashMap::new();
    loop {
        skip_ws(&chars, &mut pos);
        if chars.get(pos) == Some(&'}') {
            pos += 1;
            break;
        }
        let key = parse_json_string(&chars, &mut pos, line_number)?;
        skip_ws(&chars, &mut pos);
        if chars.get(pos) != Some(&':') {
            return Err(JournalWalError::CorruptLine {
                line_number,
                reason: "expected ':' after key".to_string(),
            });
        }
        pos += 1;
        skip_ws(&chars, &mut pos);

        let val = match chars.get(pos).copied() {
            Some('"') => JsonVal::Str(parse_json_string(&chars, &mut pos, line_number)?),
            Some('n') => {
                if chars[pos..].starts_with(&['n', 'u', 'l', 'l']) {
                    pos += 4;
                    JsonVal::Null
                } else {
                    return Err(JournalWalError::CorruptLine {
                        line_number,
                        reason: "invalid literal".to_string(),
                    });
                }
            }
            Some(c) if c.is_ascii_digit() => {
                let start = pos;
                while let Some(&d) = chars.get(pos) {
                    if d.is_ascii_digit() {
                        pos += 1;
                    } else {
                        break;
                    }
                }
                let num_str: String = chars[start..pos].iter().collect();
                let num = num_str.parse::<u64>().map_err(|e| JournalWalError::CorruptLine {
                    line_number,
                    reason: format!("invalid u64 '{num_str}': {e}"),
                })?;
                JsonVal::Num(num)
            }
            _ => {
                return Err(JournalWalError::CorruptLine {
                    line_number,
                    reason: "unexpected value token".to_string(),
                });
            }
        };
        if fields.contains_key(&key) {
            return Err(JournalWalError::CorruptLine {
                line_number,
                reason: format!("duplicate field '{key}'"),
            });
        }
        fields.insert(key, val);

        skip_ws(&chars, &mut pos);
        match chars.get(pos).copied() {
            Some(',') => {
                pos += 1;
            }
            Some('}') => {
                pos += 1;
                break;
            }
            _ => {
                return Err(JournalWalError::CorruptLine {
                    line_number,
                    reason: "expected ',' or '}'".to_string(),
                });
            }
        }
    }
    skip_ws(&chars, &mut pos);
    if pos != chars.len() {
        return Err(JournalWalError::CorruptLine {
            line_number,
            reason: "trailing garbage after JSON object".to_string(),
        });
    }

    let get_str = |name: &'static str| -> Result<String, JournalWalError> {
        match fields.get(name) {
            Some(JsonVal::Str(s)) => Ok(s.clone()),
            Some(_) => Err(JournalWalError::CorruptLine {
                line_number,
                reason: format!("field '{name}' must be a string"),
            }),
            None => Err(JournalWalError::MissingField {
                line_number,
                field: name,
            }),
        }
    };
    let get_num = |name: &'static str| -> Result<u64, JournalWalError> {
        match fields.get(name) {
            Some(JsonVal::Num(n)) => Ok(*n),
            Some(_) => Err(JournalWalError::CorruptLine {
                line_number,
                reason: format!("field '{name}' must be a number"),
            }),
            None => Err(JournalWalError::MissingField {
                line_number,
                field: name,
            }),
        }
    };

    let effect_id = get_str("effect_id")?;
    let state = parse_effect_state(&get_str("state")?, line_number)?;
    let seat_generation = get_num("seat_generation")?;
    let scene_id = get_str("scene_id")?;
    let record_id = get_str("record_id")?;
    let revision = get_num("revision")?;
    let grant_id = get_str("grant_id")?;
    let agent_id = get_str("agent_id")?;
    let reject_reason = match fields.get("reject_reason") {
        Some(JsonVal::Str(s)) => Some(parse_reject_reason(s, line_number)?),
        Some(JsonVal::Null) | None => None,
        Some(_) => {
            return Err(JournalWalError::CorruptLine {
                line_number,
                reason: "field 'reject_reason' must be string or null".to_string(),
            });
        }
    };

    Ok(EffectRecord {
        effect_id,
        state,
        seat_generation,
        scene_id,
        record_id,
        revision,
        grant_id,
        agent_id,
        reject_reason,
    })
}
