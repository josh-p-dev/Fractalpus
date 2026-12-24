//! Deterministic vision adapter interface for dirty-tile perception queries.
//!
//! Uses `std` + `serde_json` to wrap [`SurfaceSnapshot`] sub-rect extraction,
//! confidence-gated abstention, local/mock and persistent-IPC/subprocess
//! [`VisionClient`] implementations, and [`TileSubscriptionBatcher`] dispatch.

use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use super::batcher::{
    QueryKind, QueryStatus, RemoteHypothesis, SubscriptionRequest, TileSubscriptionBatcher,
};
use super::snapshot::{PerceptionError, Rect, SurfaceSnapshot};

/// Bounded RGBA sub-rectangle extracted from a [`SurfaceSnapshot`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TileCrop {
    pub rect: Rect,
    pub width: u32,
    pub height: u32,
    pub pixels_rgba: Vec<u8>,
}

impl TileCrop {
    /// Extracts a bounded RGBA sub-rectangle from `snapshot`.
    pub fn from_snapshot(snapshot: &SurfaceSnapshot, rect: Rect) -> Result<Self, PerceptionError> {
        if rect.width == 0 || rect.height == 0 {
            return Err(PerceptionError::EmptyCrop);
        }
        let end_x = rect
            .x
            .checked_add(rect.width)
            .ok_or(PerceptionError::OutOfBounds)?;
        let end_y = rect
            .y
            .checked_add(rect.height)
            .ok_or(PerceptionError::OutOfBounds)?;
        if end_x > snapshot.width || end_y > snapshot.height {
            return Err(PerceptionError::OutOfBounds);
        }

        let snap_stride = (snapshot.width as usize)
            .checked_mul(4)
            .ok_or(PerceptionError::OutOfBounds)?;
        let row_bytes = (rect.width as usize)
            .checked_mul(4)
            .ok_or(PerceptionError::OutOfBounds)?;
        let total_bytes = row_bytes
            .checked_mul(rect.height as usize)
            .ok_or(PerceptionError::OutOfBounds)?;

        let mut pixels_rgba = Vec::with_capacity(total_bytes);
        for row in rect.y..end_y {
            let start = (row as usize)
                .checked_mul(snap_stride)
                .and_then(|base| (rect.x as usize).checked_mul(4).and_then(|ox| base.checked_add(ox)))
                .ok_or(PerceptionError::OutOfBounds)?;
            let end = start
                .checked_add(row_bytes)
                .ok_or(PerceptionError::OutOfBounds)?;
            let slice = snapshot
                .pixels_rgba
                .get(start..end)
                .ok_or(PerceptionError::OutOfBounds)?;
            pixels_rgba.extend_from_slice(slice);
        }

        Ok(Self {
            rect,
            width: rect.width,
            height: rect.height,
            pixels_rgba,
        })
    }
}

/// Kind of vision task requested for a dirty tile crop.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum VisionTaskKind {
    Search,
    Localize,
    Classify,
}

/// Vision query targeting a single tile crop and snapshot revision.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VisionQuery {
    pub query_id: u64,
    pub task: VisionTaskKind,
    pub prompt: String,
    pub crop: TileCrop,
    pub confidence_threshold_milli: u32,
    pub snapshot_revision: u64,
    pub binding_id: u64,
}

/// Resolution status of a [`VisionResult`].
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum VisionQueryStatus {
    Resolved,
    Abstained,
    Unavailable,
}

/// Result returned by a [`VisionClient`] evaluation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VisionResult {
    pub query_id: u64,
    pub status: VisionQueryStatus,
    pub label: Option<String>,
    pub localized_rect: Option<Rect>,
    pub confidence_milli: u32,
    pub abstention_reason: Option<String>,
}

impl VisionResult {
    /// Converts a resolved result into a [`RemoteHypothesis`].
    /// Returns `None` for [`VisionQueryStatus::Abstained`] or [`VisionQueryStatus::Unavailable`].
    pub fn into_remote_hypothesis(
        &self,
        subscription_id: u64,
        kind: QueryKind,
        binding_id: u64,
        revision: u64,
        observed_at_us: u64,
    ) -> Option<RemoteHypothesis> {
        if self.status != VisionQueryStatus::Resolved {
            return None;
        }
        Some(RemoteHypothesis {
            subscription_id,
            question_id: self.query_id,
            kind,
            proposed_binding_id: binding_id,
            proposed_revision: revision,
            proposed_rect: self.localized_rect,
            label: self.label.clone(),
            confidence_milli: self.confidence_milli,
            observed_at_us,
        })
    }
}

/// Interface for evaluating single or batched [`VisionQuery`] items.
pub trait VisionClient {
    fn evaluate(&self, query: &VisionQuery) -> VisionResult;

    fn evaluate_batch(&self, queries: &[VisionQuery]) -> Vec<VisionResult> {
        queries.iter().map(|q| self.evaluate(q)).collect()
    }
}

/// Applies confidence-gated abstention to a raw vision prediction.
///
/// If `confidence_milli < query.confidence_threshold_milli`, always returns
/// [`VisionQueryStatus::Abstained`] with a non-empty `abstention_reason`,
/// `label: None`, and `localized_rect: None`.
pub fn apply_confidence_gate(
    query: &VisionQuery,
    raw_label: Option<String>,
    raw_rect: Option<Rect>,
    confidence_milli: u32,
) -> VisionResult {
    if confidence_milli < query.confidence_threshold_milli {
        return VisionResult {
            query_id: query.query_id,
            status: VisionQueryStatus::Abstained,
            label: None,
            localized_rect: None,
            confidence_milli,
            abstention_reason: Some(format!(
                "confidence {} below threshold {}",
                confidence_milli, query.confidence_threshold_milli
            )),
        };
    }

    VisionResult {
        query_id: query.query_id,
        status: VisionQueryStatus::Resolved,
        label: raw_label,
        localized_rect: raw_rect,
        confidence_milli,
        abstention_reason: None,
    }
}

/// Deterministic local/mock [`VisionClient`] for offline testing and verification.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LocalMockVisionClient {
    default_label: String,
    default_confidence_milli: u32,
    unavailable: bool,
}

impl LocalMockVisionClient {
    pub fn new(default_label: impl Into<String>, default_confidence_milli: u32) -> Self {
        Self {
            default_label: default_label.into(),
            default_confidence_milli,
            unavailable: false,
        }
    }

    pub fn unavailable() -> Self {
        Self {
            default_label: String::new(),
            default_confidence_milli: 0,
            unavailable: true,
        }
    }
}

impl VisionClient for LocalMockVisionClient {
    fn evaluate(&self, query: &VisionQuery) -> VisionResult {
        if self.unavailable {
            return VisionResult {
                query_id: query.query_id,
                status: VisionQueryStatus::Unavailable,
                label: None,
                localized_rect: None,
                confidence_milli: 0,
                abstention_reason: Some("vision_client_unavailable".into()),
            };
        }

        let raw_rect = match query.task {
            VisionTaskKind::Localize | VisionTaskKind::Search => Some(query.crop.rect),
            VisionTaskKind::Classify => None,
        };
        apply_confidence_gate(
            query,
            Some(self.default_label.clone()),
            raw_rect,
            self.default_confidence_milli,
        )
    }
}

/// Transport used by [`JevBridgeVisionClient`] to reach the vision bridge.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VisionBridgeTransport {
    /// Spawn a Python subprocess per query with bounded timeout and stderr capture.
    Subprocess,
    /// Persistent `culd-ipc` JSON-lines over loopback TCP (`host:port`).
    IpcLoopback { addr: String },
    /// Persistent `culd-ipc` JSON-lines over a Named Pipe / pipe file path.
    IpcNamedPipe { pipe_path: String },
}

impl Default for VisionBridgeTransport {
    fn default() -> Self {
        Self::Subprocess
    }
}

/// Production [`VisionClient`] backed by the Python `jev_vision_pyramid` bridge
/// or a persistent `culd-ipc` JSON-lines endpoint.
#[derive(Debug, Clone)]
pub struct JevBridgeVisionClient {
    pub python_bin: String,
    pub bridge_module: String,
    pub kill_switch_file: Option<std::path::PathBuf>,
    pub timeout_ms: u64,
    pub transport: VisionBridgeTransport,
    in_flight: Arc<AtomicUsize>,
}

impl Default for JevBridgeVisionClient {
    fn default() -> Self {
        Self {
            python_bin: "python".to_string(),
            bridge_module: "fractalpus.cul.jev_vision_pyramid".to_string(),
            kill_switch_file: None,
            timeout_ms: 30_000,
            transport: VisionBridgeTransport::default(),
            in_flight: Arc::new(AtomicUsize::new(0)),
        }
    }
}

impl JevBridgeVisionClient {
    pub fn new() -> Self {
        Self::default()
    }

    /// Current number of active in-flight bridge queries for this client instance.
    pub fn in_flight(&self) -> usize {
        self.in_flight.load(Ordering::Acquire)
    }

    fn is_kill_switch_active(&self) -> bool {
        if let Ok(val) = std::env::var("FRACTALPUS_CUL_KILL_SWITCH") {
            let norm = val.trim().to_ascii_lowercase();
            if matches!(norm.as_str(), "1" | "true" | "yes" | "on") {
                return true;
            }
        }
        if let Some(ref path) = self.kill_switch_file {
            if path.exists() {
                return true;
            }
        }
        false
    }

    fn unavailable(query_id: u64, reason: impl Into<String>) -> VisionResult {
        VisionResult {
            query_id,
            status: VisionQueryStatus::Unavailable,
            label: None,
            localized_rect: None,
            confidence_milli: 0,
            abstention_reason: Some(reason.into()),
        }
    }

    fn build_ipc_request_line(&self, query: &VisionQuery) -> String {
        let task = match query.task {
            VisionTaskKind::Search => "search",
            VisionTaskKind::Localize => "localize",
            VisionTaskKind::Classify => "classify",
        };
        let payload = json!({
            "query_id": query.query_id,
            "task": task,
            "prompt": query.prompt,
            "crop_width": query.crop.width,
            "crop_height": query.crop.height,
            "snapshot_revision": query.snapshot_revision,
            "binding_id": query.binding_id,
            "confidence_threshold_milli": query.confidence_threshold_milli,
        });
        format!("{payload}\n")
    }

    fn evaluate_ipc_loopback(&self, query: &VisionQuery, addr: &str) -> VisionResult {
        let timeout = Duration::from_millis(self.timeout_ms.max(1));
        let sock_addr = match addr.to_socket_addrs().ok().and_then(|mut it| it.next()) {
            Some(a) => a,
            None => return Self::unavailable(query.query_id, format!("ipc_invalid_addr: {addr}")),
        };
        let mut stream = match TcpStream::connect_timeout(&sock_addr, timeout) {
            Ok(s) => s,
            Err(e) => return Self::unavailable(query.query_id, format!("ipc_connect_failed: {e}")),
        };
        if let Err(e) = stream.set_read_timeout(Some(timeout)) {
            return Self::unavailable(query.query_id, format!("ipc_timeout_config_failed: {e}"));
        }
        if let Err(e) = stream.set_write_timeout(Some(timeout)) {
            return Self::unavailable(query.query_id, format!("ipc_timeout_config_failed: {e}"));
        }
        let req_line = self.build_ipc_request_line(query);
        if let Err(e) = stream.write_all(req_line.as_bytes()).and_then(|_| stream.flush()) {
            return Self::unavailable(query.query_id, format!("ipc_write_failed: {e}"));
        }
        let mut reader = BufReader::new(stream);
        let mut resp_line = String::new();
        match reader.read_line(&mut resp_line) {
            Ok(0) => Self::unavailable(query.query_id, "ipc_empty_response"),
            Ok(_) => parse_bridge_json_result(query, resp_line.trim()),
            Err(e) if e.kind() == std::io::ErrorKind::TimedOut || e.kind() == std::io::ErrorKind::WouldBlock => {
                Self::unavailable(query.query_id, "ipc_timeout")
            }
            Err(e) => Self::unavailable(query.query_id, format!("ipc_read_failed: {e}")),
        }
    }

    fn evaluate_ipc_named_pipe(&self, query: &VisionQuery, pipe_path: &str) -> VisionResult {
        let mut pipe = match std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(pipe_path)
        {
            Ok(f) => f,
            Err(e) => return Self::unavailable(query.query_id, format!("ipc_pipe_failed: {e}")),
        };
        let req_line = self.build_ipc_request_line(query);
        if let Err(e) = pipe.write_all(req_line.as_bytes()).and_then(|_| pipe.flush()) {
            return Self::unavailable(query.query_id, format!("ipc_pipe_write_failed: {e}"));
        }
        let mut reader = BufReader::new(pipe);
        let mut resp_line = String::new();
        match reader.read_line(&mut resp_line) {
            Ok(0) => Self::unavailable(query.query_id, "ipc_pipe_empty_response"),
            Ok(_) => parse_bridge_json_result(query, resp_line.trim()),
            Err(e) => Self::unavailable(query.query_id, format!("ipc_pipe_read_failed: {e}")),
        }
    }

    fn evaluate_subprocess(&self, query: &VisionQuery) -> VisionResult {
        let png_bytes = match encode_rgba_png(
            query.crop.width,
            query.crop.height,
            &query.crop.pixels_rgba,
        ) {
            Ok(bytes) => bytes,
            Err(reason) => return Self::unavailable(query.query_id, reason),
        };

        let temp_path = unique_temp_png_path(query.query_id);
        if let Err(e) = std::fs::write(&temp_path, &png_bytes) {
            return Self::unavailable(query.query_id, format!("temp_png_write_failed: {e}"));
        }
        let _guard = TempFileGuard(temp_path.clone());

        let mut child = match Command::new(&self.python_bin)
            .arg("-m")
            .arg(&self.bridge_module)
            .arg("find")
            .arg("--image")
            .arg(&temp_path)
            .arg("--query")
            .arg(&query.prompt)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
        {
            Ok(c) => c,
            Err(e) => return Self::unavailable(query.query_id, format!("bridge_spawn_failed: {e}")),
        };

        let stdout_handle = child.stdout.take().map(|mut pipe| {
            thread::spawn(move || {
                let mut buf = Vec::new();
                let _ = pipe.read_to_end(&mut buf);
                buf
            })
        });
        let stderr_handle = child.stderr.take().map(|mut pipe| {
            thread::spawn(move || {
                let mut buf = Vec::new();
                let _ = pipe.read_to_end(&mut buf);
                buf
            })
        });

        let deadline = Instant::now() + Duration::from_millis(self.timeout_ms);
        let status = loop {
            match child.try_wait() {
                Ok(Some(exit_status)) => break Ok(exit_status),
                Ok(None) => {
                    let now = Instant::now();
                    if now >= deadline {
                        let _ = child.kill();
                        let _ = child.wait();
                        break Err("bridge_timeout".to_string());
                    }
                    let remaining = deadline.saturating_duration_since(now);
                    thread::sleep(remaining.min(Duration::from_millis(5)));
                }
                Err(e) => {
                    let _ = child.kill();
                    let _ = child.wait();
                    break Err(format!("bridge_wait_failed: {e}"));
                }
            }
        };

        let stdout_bytes = stdout_handle
            .and_then(|h| h.join().ok())
            .unwrap_or_default();
        let stderr_bytes = stderr_handle
            .and_then(|h| h.join().ok())
            .unwrap_or_default();
        let stderr_snippet = redact_and_truncate_stderr(&stderr_bytes);

        let exit_status = match status {
            Ok(s) => s,
            Err(reason) => return Self::unavailable(query.query_id, reason),
        };

        if !exit_status.success() {
            let reason = if stderr_snippet.is_empty() {
                format!("bridge_exit_nonzero: {exit_status}")
            } else {
                format!("bridge_exit_nonzero: {exit_status} | stderr: {stderr_snippet}")
            };
            return Self::unavailable(query.query_id, reason);
        }

        let stdout = match std::str::from_utf8(&stdout_bytes) {
            Ok(s) if !s.trim().is_empty() => s.trim(),
            _ => {
                let reason = if stderr_snippet.is_empty() {
                    "bridge_empty_or_invalid_stdout".to_string()
                } else {
                    format!("bridge_empty_or_invalid_stdout | stderr: {stderr_snippet}")
                };
                return Self::unavailable(query.query_id, reason);
            }
        };

        let mut res = parse_bridge_json_result(query, stdout);
        if res.status == VisionQueryStatus::Unavailable && !stderr_snippet.is_empty() {
            if let Some(ref mut reason) = res.abstention_reason {
                if !reason.contains("stderr:") {
                    reason.push_str(" | stderr: ");
                    reason.push_str(&stderr_snippet);
                }
            }
        }
        res
    }
}

struct InFlightGuard(Arc<AtomicUsize>);

impl InFlightGuard {
    fn enter(counter: &Arc<AtomicUsize>) -> Self {
        counter.fetch_add(1, Ordering::AcqRel);
        Self(Arc::clone(counter))
    }
}

impl Drop for InFlightGuard {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::AcqRel);
    }
}

impl VisionClient for JevBridgeVisionClient {
    fn evaluate(&self, query: &VisionQuery) -> VisionResult {
        let _in_flight_guard = InFlightGuard::enter(&self.in_flight);

        if self.is_kill_switch_active() {
            return Self::unavailable(query.query_id, "kill_switch_active");
        }

        match &self.transport {
            VisionBridgeTransport::Subprocess => self.evaluate_subprocess(query),
            VisionBridgeTransport::IpcLoopback { addr } => self.evaluate_ipc_loopback(query, addr),
            VisionBridgeTransport::IpcNamedPipe { pipe_path } => {
                self.evaluate_ipc_named_pipe(query, pipe_path)
            }
        }
    }
}

struct TempFileGuard(std::path::PathBuf);

impl Drop for TempFileGuard {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

fn unique_temp_png_path(query_id: u64) -> std::path::PathBuf {
    static NEXT_ID: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let seq = NEXT_ID.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    std::env::temp_dir().join(format!(
        "fractalpus_vision_{}_{}_{}_{}.png",
        std::process::id(),
        query_id,
        seq,
        nanos
    ))
}

fn encode_rgba_png(width: u32, height: u32, pixels_rgba: &[u8]) -> Result<Vec<u8>, &'static str> {
    if width == 0 || height == 0 {
        return Err("invalid_crop_dimensions");
    }
    let row_bytes = (width as usize)
        .checked_mul(4)
        .ok_or("invalid_crop_dimensions")?;
    let expected = row_bytes
        .checked_mul(height as usize)
        .ok_or("invalid_crop_dimensions")?;
    if pixels_rgba.len() != expected {
        return Err("invalid_crop_pixel_length");
    }

    let mut raw = Vec::with_capacity(expected + height as usize);
    for row in 0..height as usize {
        raw.push(0u8); // filter type: None
        let start = row * row_bytes;
        raw.extend_from_slice(&pixels_rgba[start..start + row_bytes]);
    }

    let mut zlib = Vec::with_capacity(raw.len() + 64);
    zlib.extend_from_slice(&[0x78, 0x01]);
    let mut offset = 0usize;
    while offset < raw.len() {
        let end = (offset + 65535).min(raw.len());
        let is_last = end == raw.len();
        zlib.push(if is_last { 0x01 } else { 0x00 });
        let len = (end - offset) as u16;
        let nlen = !len;
        zlib.extend_from_slice(&len.to_le_bytes());
        zlib.extend_from_slice(&nlen.to_le_bytes());
        zlib.extend_from_slice(&raw[offset..end]);
        offset = end;
    }
    zlib.extend_from_slice(&adler32(&raw).to_be_bytes());

    let mut out = Vec::with_capacity(zlib.len() + 64);
    out.extend_from_slice(&[137, 80, 78, 71, 13, 10, 26, 10]);

    let mut ihdr = [0u8; 13];
    ihdr[0..4].copy_from_slice(&width.to_be_bytes());
    ihdr[4..8].copy_from_slice(&height.to_be_bytes());
    ihdr[8] = 8; // bit depth
    ihdr[9] = 6; // RGBA
    write_png_chunk(&mut out, *b"IHDR", &ihdr);
    write_png_chunk(&mut out, *b"IDAT", &zlib);
    write_png_chunk(&mut out, *b"IEND", &[]);
    Ok(out)
}

fn write_png_chunk(out: &mut Vec<u8>, chunk_type: [u8; 4], data: &[u8]) {
    out.extend_from_slice(&(data.len() as u32).to_be_bytes());
    out.extend_from_slice(&chunk_type);
    out.extend_from_slice(data);
    let crc = crc32(&chunk_type, data);
    out.extend_from_slice(&crc.to_be_bytes());
}

fn crc32(chunk_type: &[u8; 4], data: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFFu32;
    for &b in chunk_type.iter().chain(data.iter()) {
        crc ^= b as u32;
        for _ in 0..8 {
            let mask = (crc & 1).wrapping_neg();
            crc = (crc >> 1) ^ (0xEDB8_8320 & mask);
        }
    }
    !crc
}

fn adler32(data: &[u8]) -> u32 {
    const MOD_ADLER: u32 = 65521;
    let mut a: u32 = 1;
    let mut b: u32 = 0;
    for &byte in data {
        a = (a + byte as u32) % MOD_ADLER;
        b = (b + a) % MOD_ADLER;
    }
    (b << 16) | a
}

fn redact_and_truncate_stderr(bytes: &[u8]) -> String {
    const MAX_LEN: usize = 240;
    let raw = String::from_utf8_lossy(bytes);
    let collapsed: Vec<&str> = raw.split_whitespace().collect();
    if collapsed.is_empty() {
        return String::new();
    }

    let mut out = String::new();
    let mut skip_next_bearer = false;
    for (idx, token) in collapsed.iter().enumerate() {
        if idx > 0 {
            out.push(' ');
        }
        if skip_next_bearer {
            out.push_str("[REDACTED]");
            skip_next_bearer = false;
            continue;
        }
        if token.eq_ignore_ascii_case("bearer") {
            out.push_str("Bearer");
            skip_next_bearer = true;
            continue;
        }
        if let Some(eq_pos) = token.find('=') {
            let key = &token[..eq_pos];
            let upper = key.to_ascii_uppercase();
            if upper.contains("KEY")
                || upper.contains("TOKEN")
                || upper.contains("SECRET")
                || upper.contains("PASS")
            {
                out.push_str(key);
                out.push_str("=[REDACTED]");
                continue;
            }
        }
        out.push_str(token);
    }

    if out.chars().count() > MAX_LEN {
        let mut truncated: String = out.chars().take(MAX_LEN - 3).collect();
        truncated.push_str("...");
        truncated
    } else {
        out
    }
}

fn parse_bridge_json_result(query: &VisionQuery, json: &str) -> VisionResult {
    let value: Value = match serde_json::from_str::<Value>(json.trim()) {
        Ok(v) if v.is_object() => v,
        _ => {
            return VisionResult {
                query_id: query.query_id,
                status: VisionQueryStatus::Unavailable,
                label: None,
                localized_rect: None,
                confidence_milli: 0,
                abstention_reason: Some("bridge_invalid_json".into()),
            };
        }
    };

    let status_str = value
        .get("status")
        .and_then(Value::as_str)
        .map(|s| s.to_ascii_lowercase());
    let reason = value
        .get("abstention_reason")
        .and_then(Value::as_str)
        .or_else(|| value.get("reason").and_then(Value::as_str))
        .map(str::to_string);

    if status_str.as_deref() == Some("unavailable") {
        return VisionResult {
            query_id: query.query_id,
            status: VisionQueryStatus::Unavailable,
            label: None,
            localized_rect: None,
            confidence_milli: 0,
            abstention_reason: Some(reason.unwrap_or_else(|| "bridge_unavailable".into())),
        };
    }

    let abstained = value.get("abstained").and_then(Value::as_bool) == Some(true)
        || value.get("found").and_then(Value::as_bool) == Some(false)
        || status_str.as_deref() == Some("abstained");
    if abstained {
        return VisionResult {
            query_id: query.query_id,
            status: VisionQueryStatus::Abstained,
            label: None,
            localized_rect: None,
            confidence_milli: 0,
            abstention_reason: Some(reason.unwrap_or_else(|| "bridge_abstained".into())),
        };
    }

    let confidence_milli = if let Some(milli) = value
        .get("confidence_milli")
        .and_then(Value::as_u64)
        .and_then(|v| u32::try_from(v).ok())
    {
        milli
    } else if let Some(conf) = value.get("confidence").and_then(Value::as_f64) {
        (conf.clamp(0.0, 1.0) * 1000.0).round() as u32
    } else {
        return VisionResult {
            query_id: query.query_id,
            status: VisionQueryStatus::Unavailable,
            label: None,
            localized_rect: None,
            confidence_milli: 0,
            abstention_reason: Some("bridge_invalid_json_missing_confidence".into()),
        };
    };

    let label = value
        .get("label")
        .and_then(Value::as_str)
        .map(str::to_string);
    let rect = value
        .get("rect")
        .or_else(|| value.get("localized_rect"))
        .and_then(Value::as_object)
        .and_then(|obj| {
            let x = u32::try_from(obj.get("x")?.as_u64()?).ok()?;
            let y = u32::try_from(obj.get("y")?.as_u64()?).ok()?;
            let width = u32::try_from(obj.get("width")?.as_u64()?).ok()?;
            let height = u32::try_from(obj.get("height")?.as_u64()?).ok()?;
            Some(Rect {
                x,
                y,
                width,
                height,
            })
        });

    apply_confidence_gate(query, label, rect, confidence_milli)
}

fn task_to_query_kind(task: VisionTaskKind) -> QueryKind {
    match task {
        VisionTaskKind::Search | VisionTaskKind::Localize => QueryKind::Box,
        VisionTaskKind::Classify => QueryKind::Choice,
    }
}

/// Enqueues `queries` into `batcher`, flushes batches, evaluates them via `client`,
/// enforces confidence gating for all clients, and preserves late/budget-exhausted
/// outcomes as explicit non-resolved [`VisionResult`] entries.
pub fn dispatch_dirty_tile_batch(
    client: &dyn VisionClient,
    batcher: &mut TileSubscriptionBatcher,
    queries: &[VisionQuery],
    snapshot_revision: u64,
    scope: &str,
    deadline_us: u64,
    now_us: u64,
) -> Result<Vec<VisionResult>, PerceptionError> {
    let mut query_map: HashMap<u64, &VisionQuery> = HashMap::with_capacity(queries.len());
    for q in queries {
        if q.snapshot_revision != snapshot_revision {
            return Err(PerceptionError::BindingMismatch("snapshot_revision"));
        }
        if query_map.insert(q.query_id, q).is_some() {
            return Err(PerceptionError::BindingMismatch("duplicate_query_id"));
        }
    }

    for q in queries {
        let estimated_bytes = q.crop.pixels_rgba.len() as u64;
        batcher.enqueue(SubscriptionRequest {
            subscription_id: q.query_id,
            question_id: q.query_id,
            kind: task_to_query_kind(q.task),
            surface_revision: snapshot_revision,
            permitted_scope: scope.to_string(),
            crop_rect: q.crop.rect,
            model: "vision_adapter".into(),
            rubric_version: "v1".into(),
            deadline_us,
            estimated_units: 1,
            estimated_bytes,
            prompt_tag: q.prompt.clone(),
        })?;
    }

    let batches = batcher.flush_batches()?;
    let mut results = Vec::with_capacity(queries.len());

    // Preserve budget-exhausted outcomes for queries owned by this dispatch.
    for outcome in batcher.drain_exhausted() {
        if query_map.contains_key(&outcome.question_id) {
            results.push(VisionResult {
                query_id: outcome.question_id,
                status: VisionQueryStatus::Unavailable,
                label: None,
                localized_rect: None,
                confidence_milli: 0,
                abstention_reason: outcome
                    .unavailable_reason
                    .or_else(|| Some("budget_exhausted".into())),
            });
        }
    }

    for batch in batches {
        let is_our_batch = batch.key.surface_revision == snapshot_revision
            && batch.key.permitted_scope == scope
            && batch.key.model == "vision_adapter"
            && batch.key.rubric_version == "v1";

        let batch_queries: Vec<VisionQuery> = if is_our_batch {
            batch
                .items
                .iter()
                .filter_map(|item| query_map.get(&item.question_id).map(|q| (*q).clone()))
                .collect()
        } else {
            Vec::new()
        };

        if batch_queries.is_empty() {
            // Leave unrelated pre-queued batcher subscriptions untouched by not
            // fabricating hypotheses for them; still complete only if owned.
            continue;
        }

        let raw_results = client.evaluate_batch(&batch_queries);
        let mut response_by_id: HashMap<u64, VisionResult> =
            HashMap::with_capacity(raw_results.len());
        for res in raw_results {
            response_by_id.insert(res.query_id, res);
        }

        let mut gated_by_id: HashMap<u64, VisionResult> =
            HashMap::with_capacity(batch_queries.len());
        let mut hypotheses = Vec::with_capacity(batch_queries.len());
        let mut actual_bytes: u64 = 0;

        for q in &batch_queries {
            actual_bytes = actual_bytes.saturating_add(q.crop.pixels_rgba.len() as u64);
            let raw = response_by_id.remove(&q.query_id).unwrap_or(VisionResult {
                query_id: q.query_id,
                status: VisionQueryStatus::Unavailable,
                label: None,
                localized_rect: None,
                confidence_milli: 0,
                abstention_reason: Some("missing_client_response".into()),
            });

            let gated = if raw.status == VisionQueryStatus::Resolved {
                apply_confidence_gate(q, raw.label, raw.localized_rect, raw.confidence_milli)
            } else {
                raw
            };

            if let Some(hyp) = gated.into_remote_hypothesis(
                q.query_id,
                task_to_query_kind(q.task),
                q.binding_id,
                snapshot_revision,
                now_us,
            ) {
                hypotheses.push(hyp);
            }
            gated_by_id.insert(q.query_id, gated);
        }

        let outcomes = batcher.complete_batch(
            batch.batch_id,
            batch_queries.len() as u64,
            actual_bytes,
            hypotheses,
            now_us,
        );

        for outcome in outcomes {
            let Some(gated) = gated_by_id.remove(&outcome.question_id) else {
                continue;
            };
            let final_result = match outcome.status {
                QueryStatus::LateResult => VisionResult {
                    query_id: outcome.question_id,
                    status: VisionQueryStatus::Abstained,
                    label: None,
                    localized_rect: None,
                    confidence_milli: 0,
                    abstention_reason: outcome
                        .degraded_reason
                        .or_else(|| Some("deadline_exceeded".into())),
                },
                QueryStatus::BudgetExhausted => VisionResult {
                    query_id: outcome.question_id,
                    status: VisionQueryStatus::Unavailable,
                    label: None,
                    localized_rect: None,
                    confidence_milli: 0,
                    abstention_reason: outcome
                        .unavailable_reason
                        .or_else(|| Some("budget_exhausted".into())),
                },
                QueryStatus::Cancelled => VisionResult {
                    query_id: outcome.question_id,
                    status: VisionQueryStatus::Abstained,
                    label: None,
                    localized_rect: None,
                    confidence_milli: 0,
                    abstention_reason: Some("cancelled".into()),
                },
                _ => gated,
            };
            results.push(final_result);
        }
    }

    Ok(results)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::perception::batcher::BudgetLimits;
    use crate::perception::snapshot::Transform2D;

    fn make_snapshot(width: u32, height: u32) -> SurfaceSnapshot {
        let mut pixels = vec![0u8; (width * height * 4) as usize];
        for y in 0..height {
            for x in 0..width {
                let idx = ((y * width + x) * 4) as usize;
                pixels[idx] = x as u8;
                pixels[idx + 1] = y as u8;
                pixels[idx + 2] = 0xAA;
                pixels[idx + 3] = 0xFF;
            }
        }
        SurfaceSnapshot {
            session_id: 1,
            permitted_scope: "app".into(),
            display_topology_gen: 1,
            window_lifetime_id: 1,
            surface_revision: 3,
            transform: Transform2D {
                origin_x: 0,
                origin_y: 0,
                scale_dpi: 1000,
                rotation_quarter_turns: 0,
            },
            binding_id: 42,
            record_revision: 1,
            captured_at_us: 100,
            freshness_ttl_us: 1000,
            move_rects: Vec::new(),
            dirty_rects: Vec::new(),
            width,
            height,
            pixels_rgba: pixels,
            invalidation_causes: Vec::new(),
        }
    }

    #[test]
    fn tile_crop_extracts_bounded_rgba_subrect_and_rejects_invalid() {
        let snap = make_snapshot(4, 4);
        let crop = TileCrop::from_snapshot(
            &snap,
            Rect {
                x: 1,
                y: 2,
                width: 2,
                height: 2,
            },
        )
        .unwrap();
        assert_eq!(crop.width, 2);
        assert_eq!(crop.height, 2);
        assert_eq!(crop.pixels_rgba.len(), 2 * 2 * 4);
        assert_eq!(&crop.pixels_rgba[0..4], &[1, 2, 0xAA, 0xFF]);
        assert_eq!(&crop.pixels_rgba[12..16], &[2, 3, 0xAA, 0xFF]);

        assert_eq!(
            TileCrop::from_snapshot(
                &snap,
                Rect {
                    x: 0,
                    y: 0,
                    width: 0,
                    height: 1,
                },
            ),
            Err(PerceptionError::EmptyCrop)
        );
        assert_eq!(
            TileCrop::from_snapshot(
                &snap,
                Rect {
                    x: 3,
                    y: 0,
                    width: 2,
                    height: 1,
                },
            ),
            Err(PerceptionError::OutOfBounds)
        );
    }

    #[test]
    fn confidence_gate_abstains_below_threshold_and_resolves_at_or_above() {
        let snap = make_snapshot(4, 4);
        let rect = Rect {
            x: 0,
            y: 0,
            width: 2,
            height: 2,
        };
        let crop = TileCrop::from_snapshot(&snap, rect).unwrap();
        let query = VisionQuery {
            query_id: 7,
            task: VisionTaskKind::Localize,
            prompt: "find submit".into(),
            crop,
            confidence_threshold_milli: 800,
            snapshot_revision: 3,
            binding_id: 42,
        };

        let low = apply_confidence_gate(&query, Some("btn".into()), Some(rect), 799);
        assert_eq!(low.status, VisionQueryStatus::Abstained);
        assert!(low.label.is_none());
        assert!(low.localized_rect.is_none());
        assert!(low.abstention_reason.as_deref().is_some_and(|r| !r.is_empty()));
        assert!(low
            .into_remote_hypothesis(1, QueryKind::Box, 42, 3, 200)
            .is_none());

        let high = apply_confidence_gate(&query, Some("btn".into()), Some(rect), 800);
        assert_eq!(high.status, VisionQueryStatus::Resolved);
        assert_eq!(high.label.as_deref(), Some("btn"));
        assert_eq!(high.localized_rect, Some(rect));
        assert!(high.abstention_reason.is_none());
        let hyp = high
            .into_remote_hypothesis(1, QueryKind::Box, 42, 3, 200)
            .expect("resolved result should convert");
        assert_eq!(hyp.question_id, 7);
        assert_eq!(hyp.proposed_binding_id, 42);
        assert_eq!(hyp.proposed_revision, 3);
    }

    #[test]
    fn mock_client_and_dispatch_dirty_tile_batch() {
        let snap = make_snapshot(4, 4);
        let rect = Rect {
            x: 0,
            y: 0,
            width: 2,
            height: 2,
        };
        let crop = TileCrop::from_snapshot(&snap, rect).unwrap();
        let queries = vec![
            VisionQuery {
                query_id: 1,
                task: VisionTaskKind::Localize,
                prompt: "button".into(),
                crop: crop.clone(),
                confidence_threshold_milli: 700,
                snapshot_revision: 3,
                binding_id: 42,
            },
            VisionQuery {
                query_id: 2,
                task: VisionTaskKind::Classify,
                prompt: "state".into(),
                crop,
                confidence_threshold_milli: 900,
                snapshot_revision: 3,
                binding_id: 42,
            },
        ];

        let client = LocalMockVisionClient::new("ok", 800);
        let mut batcher = TileSubscriptionBatcher::new(BudgetLimits {
            max_requests: 10,
            max_units: 100,
            max_bytes: 10_000,
            max_in_flight: 4,
        });

        let results =
            dispatch_dirty_tile_batch(&client, &mut batcher, &queries, 3, "app", 500, 200)
                .unwrap();
        assert_eq!(results.len(), 2);
        assert_eq!(results[0].status, VisionQueryStatus::Resolved);
        assert_eq!(results[1].status, VisionQueryStatus::Abstained);
        assert_eq!(batcher.usage().in_flight, 0);

        let unavail_client = LocalMockVisionClient::unavailable();
        let unavail = unavail_client.evaluate(&queries[0]);
        assert_eq!(unavail.status, VisionQueryStatus::Unavailable);
        assert!(unavail
            .abstention_reason
            .as_deref()
            .is_some_and(|r| !r.is_empty()));
    }

    #[test]
    fn jev_bridge_kill_switch_file_fails_closed() {
        let kill_path = std::env::temp_dir().join(format!(
            "fractalpus_vision_kill_{}.flag",
            std::process::id()
        ));
        std::fs::write(&kill_path, b"1").unwrap();
        let _guard = TempFileGuard(kill_path.clone());

        let client = JevBridgeVisionClient {
            kill_switch_file: Some(kill_path),
            ..JevBridgeVisionClient::default()
        };
        let query = VisionQuery {
            query_id: 99,
            task: VisionTaskKind::Search,
            prompt: "submit".into(),
            crop: TileCrop {
                rect: Rect {
                    x: 0,
                    y: 0,
                    width: 2,
                    height: 2,
                },
                width: 2,
                height: 2,
                pixels_rgba: vec![255; 16],
            },
            confidence_threshold_milli: 700,
            snapshot_revision: 1,
            binding_id: 1,
        };
        let res = client.evaluate(&query);
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert_eq!(res.abstention_reason.as_deref(), Some("kill_switch_active"));
    }

    #[test]
    fn encode_rgba_png_produces_valid_png_chunks() {
        let png = encode_rgba_png(2, 2, &[255; 16]).unwrap();
        assert_eq!(&png[0..8], &[137, 80, 78, 71, 13, 10, 26, 10]);
        assert_eq!(&png[12..16], b"IHDR");
        assert!(png.windows(4).any(|w| w == b"IDAT"));
        assert_eq!(&png[png.len() - 8..png.len() - 4], b"IEND");
    }

    #[test]
    fn parse_bridge_json_result_handles_resolved_abstained_and_invalid() {
        let query = VisionQuery {
            query_id: 7,
            task: VisionTaskKind::Localize,
            prompt: "save".into(),
            crop: TileCrop {
                rect: Rect {
                    x: 0,
                    y: 0,
                    width: 1,
                    height: 1,
                },
                width: 1,
                height: 1,
                pixels_rgba: vec![0, 0, 0, 255],
            },
            confidence_threshold_milli: 700,
            snapshot_revision: 1,
            binding_id: 1,
        };

        let resolved = parse_bridge_json_result(
            &query,
            r#"{"label":"save_btn","confidence":0.85,"rect":{"x":10,"y":20,"width":30,"height":40}}"#,
        );
        assert_eq!(resolved.status, VisionQueryStatus::Resolved);
        assert_eq!(resolved.label.as_deref(), Some("save_btn"));
        assert_eq!(resolved.confidence_milli, 850);
        assert_eq!(
            resolved.localized_rect,
            Some(Rect {
                x: 10,
                y: 20,
                width: 30,
                height: 40
            })
        );

        let abstained = parse_bridge_json_result(
            &query,
            r#"{"found":false,"abstention_reason":"not_visible"}"#,
        );
        assert_eq!(abstained.status, VisionQueryStatus::Abstained);
        assert_eq!(abstained.abstention_reason.as_deref(), Some("not_visible"));

        let invalid = parse_bridge_json_result(&query, "not json");
        assert_eq!(invalid.status, VisionQueryStatus::Unavailable);
    }
}
