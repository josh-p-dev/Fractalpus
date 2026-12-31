//! Jev client configuration, request lifecycle, endpoint validation, and IPC transports.

use std::fmt;
use std::io::{BufRead, BufReader, Write};
use std::net::{IpAddr, TcpStream, ToSocketAddrs};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::json;

use super::redaction::redact_diagnostic;
use super::responses::parse_bridge_json_result_with_secrets;
use super::{
    VisionClient, VisionQuery, VisionQueryStatus, VisionReceipt, VisionResult, VisionTaskKind,
};

/// Canonical default hosted Jev API base URL.
pub const HOSTED_JEV_DEFAULT_BASE_URL: &str = "https://api.typesafe.ai";

/// Canonical default hosted Jev model slug.
pub const HOSTED_JEV_DEFAULT_MODEL: &str = "jev-1.16.0";

const MAX_IPC_RESPONSE_BYTES: usize = 64 * 1024;

/// Transport used by [`JevBridgeVisionClient`] to reach hosted Jev or a local IPC daemon.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VisionBridgeTransport {
    /// Direct native Rust HTTP/HTTPS POST to the hosted Jev `/v1/systemone` API.
    HostedHttp,
    /// Persistent `ghost-handsd-ipc` JSON-lines over loopback TCP (`host:port`).
    IpcLoopback { addr: String },
    /// Persistent `ghost-handsd-ipc` JSON-lines over a Named Pipe / pipe file path.
    IpcNamedPipe { pipe_path: String },
}

impl Default for VisionBridgeTransport {
    fn default() -> Self {
        Self::HostedHttp
    }
}

/// Production [`VisionClient`] backed by direct native Rust HTTP/HTTPS calls to
/// the hosted Jev (`jev-1.16.0`) API or a persistent `ghost-handsd-ipc` endpoint.
#[derive(Clone)]
pub struct JevBridgeVisionClient {
    /// Optional explicit base URL. Falls back to `JEV_BASE_URL` environment
    /// variable, then [`HOSTED_JEV_DEFAULT_BASE_URL`]. Raw URLs are never
    /// emitted in `Debug` output; only sanitized endpoint metadata is shown.
    pub base_url: Option<String>,
    /// Hosted Jev model slug (defaults to [`HOSTED_JEV_DEFAULT_MODEL`]).
    pub model: String,
    /// Optional explicit API key override. Falls back to `JEV_API_KEY` and
    /// `JEV_API_KEY_FILE`. Always redacted in `Debug` output and error messages.
    pub api_key: Option<String>,
    /// Legacy compatibility field (subprocess transport removed; setting non-empty fails closed).
    pub python_bin: String,
    /// Legacy compatibility field (subprocess transport removed).
    pub bridge_module: String,
    pub kill_switch_file: Option<std::path::PathBuf>,
    pub timeout_ms: u64,
    pub max_retries: u32,
    pub transport: VisionBridgeTransport,
    pub(super) in_flight: Arc<AtomicUsize>,
    pub(super) last_receipt: Arc<Mutex<Option<VisionReceipt>>>,
}

impl fmt::Debug for JevBridgeVisionClient {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let sanitized_endpoint = self.base_url.as_deref().map(|raw| {
            normalize_hosted_endpoint(raw).unwrap_or_else(|_| "[INVALID_ENDPOINT]".to_string())
        });
        f.debug_struct("JevBridgeVisionClient")
            .field("endpoint_url", &sanitized_endpoint)
            .field("model", &self.model)
            .field("api_key", &self.api_key.as_ref().map(|_| "[REDACTED]"))
            .field("kill_switch_file", &self.kill_switch_file)
            .field("timeout_ms", &self.timeout_ms)
            .field("max_retries", &self.max_retries)
            .field("transport", &self.transport)
            .field("in_flight", &self.in_flight())
            .finish()
    }
}

impl Default for JevBridgeVisionClient {
    fn default() -> Self {
        let model = std::env::var("JEV_MODEL")
            .ok()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| HOSTED_JEV_DEFAULT_MODEL.to_string());
        Self {
            base_url: None,
            model,
            api_key: None,
            python_bin: String::new(),
            bridge_module: String::new(),
            kill_switch_file: None,
            timeout_ms: 30_000,
            max_retries: 1,
            transport: VisionBridgeTransport::default(),
            in_flight: Arc::new(AtomicUsize::new(0)),
            last_receipt: Arc::new(Mutex::new(None)),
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

    /// Returns the most recent verifiable [`VisionReceipt`] produced by this client.
    pub fn last_receipt(&self) -> Option<VisionReceipt> {
        self.last_receipt
            .lock()
            .ok()
            .and_then(|guard| guard.clone())
    }

    fn record_receipt(&self, receipt: &VisionReceipt) {
        if let Ok(mut guard) = self.last_receipt.lock() {
            *guard = Some(receipt.clone());
        }
    }

    /// Evaluates `query` and returns both the [`VisionResult`] and its verifiable [`VisionReceipt`].
    pub fn evaluate_with_receipt(&self, query: &VisionQuery) -> (VisionResult, VisionReceipt) {
        let _in_flight_guard = InFlightGuard::enter(&self.in_flight);

        if self.is_kill_switch_active() {
            let receipt = VisionReceipt {
                hosted: matches!(self.transport, VisionBridgeTransport::HostedHttp),
                simulated: false,
                model_id: Some(self.model.clone()),
                endpoint_url: self.resolve_endpoint_url().ok(),
                http_status: None,
                latency_ms: 0,
                attempts: 0,
                input_tokens: None,
                output_tokens: None,
            };
            self.record_receipt(&receipt);
            return (
                Self::unavailable(query.query_id, "kill_switch_active"),
                receipt,
            );
        }

        let (result, receipt) = match &self.transport {
            VisionBridgeTransport::HostedHttp => self.evaluate_hosted_http(query),
            VisionBridgeTransport::IpcLoopback { addr } => {
                let started = Instant::now();
                let res = self.evaluate_ipc_loopback(query, addr);
                let receipt = VisionReceipt {
                    hosted: false,
                    simulated: false,
                    model_id: Some(self.model.clone()),
                    endpoint_url: Some(format!("ipc://{addr}")),
                    http_status: None,
                    latency_ms: started.elapsed().as_millis() as u64,
                    attempts: 1,
                    input_tokens: None,
                    output_tokens: None,
                };
                (res, receipt)
            }
            VisionBridgeTransport::IpcNamedPipe { pipe_path } => {
                let started = Instant::now();
                let res = self.evaluate_ipc_named_pipe(query, pipe_path);
                let receipt = VisionReceipt {
                    hosted: false,
                    simulated: false,
                    model_id: Some(self.model.clone()),
                    endpoint_url: Some(format!("pipe://{pipe_path}")),
                    http_status: None,
                    latency_ms: started.elapsed().as_millis() as u64,
                    attempts: 1,
                    input_tokens: None,
                    output_tokens: None,
                };
                (res, receipt)
            }
        };
        self.record_receipt(&receipt);
        (result, receipt)
    }

    pub(super) fn is_kill_switch_active(&self) -> bool {
        if let Ok(val) = std::env::var("FRACTALPUS_GHOST_HANDS_KILL_SWITCH") {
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

    pub(super) fn unavailable(query_id: u64, reason: impl Into<String>) -> VisionResult {
        VisionResult {
            query_id,
            status: VisionQueryStatus::Unavailable,
            label: None,
            localized_rect: None,
            confidence_milli: 0,
            abstention_reason: Some(reason.into()),
        }
    }

    pub(super) fn resolve_endpoint_url(&self) -> Result<String, String> {
        let raw = self
            .base_url
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .or_else(|| {
                std::env::var("JEV_BASE_URL")
                    .ok()
                    .map(|s| s.trim().to_string())
                    .filter(|s| !s.is_empty())
            })
            .unwrap_or_else(|| HOSTED_JEV_DEFAULT_BASE_URL.to_string());
        normalize_hosted_endpoint(&raw)
    }

    pub(super) fn resolve_api_key(&self) -> Option<String> {
        if let Some(ref explicit) = self.api_key {
            let cleaned = strip_key_value(explicit);
            return if cleaned.is_empty() {
                None
            } else {
                Some(cleaned)
            };
        }
        if let Ok(raw_env) = std::env::var("JEV_API_KEY") {
            let cleaned = strip_key_value(&raw_env);
            if !cleaned.is_empty() {
                return Some(cleaned);
            }
        }
        if let Ok(key_file) = std::env::var("JEV_API_KEY_FILE") {
            let path = strip_key_value(&key_file);
            if !path.is_empty() {
                if let Ok(contents) = std::fs::read_to_string(&path) {
                    let cleaned = strip_key_value(&contents);
                    if !cleaned.is_empty() {
                        return Some(cleaned);
                    }
                }
            }
        }
        None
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
        let api_key = self.resolve_api_key();
        let extra_secrets: Vec<&str> = api_key.as_deref().into_iter().collect();
        let timeout = Duration::from_millis(self.timeout_ms.max(1));
        let sock_addr = match addr.to_socket_addrs().ok().and_then(|mut it| it.next()) {
            Some(a) => a,
            None => {
                return Self::unavailable(
                    query.query_id,
                    redact_diagnostic(&format!("ipc_invalid_addr: {addr}"), &extra_secrets),
                );
            }
        };
        let mut stream = match TcpStream::connect_timeout(&sock_addr, timeout) {
            Ok(s) => s,
            Err(e) => {
                return Self::unavailable(
                    query.query_id,
                    redact_diagnostic(&format!("ipc_connect_failed: {e}"), &extra_secrets),
                );
            }
        };
        if let Err(e) = stream.set_read_timeout(Some(timeout)) {
            return Self::unavailable(
                query.query_id,
                redact_diagnostic(&format!("ipc_timeout_config_failed: {e}"), &extra_secrets),
            );
        }
        if let Err(e) = stream.set_write_timeout(Some(timeout)) {
            return Self::unavailable(
                query.query_id,
                redact_diagnostic(&format!("ipc_timeout_config_failed: {e}"), &extra_secrets),
            );
        }
        let req_line = self.build_ipc_request_line(query);
        if let Err(e) = stream
            .write_all(req_line.as_bytes())
            .and_then(|_| stream.flush())
        {
            return Self::unavailable(
                query.query_id,
                redact_diagnostic(&format!("ipc_write_failed: {e}"), &extra_secrets),
            );
        }
        let reader = BufReader::new(stream);
        match read_bounded_line(reader, MAX_IPC_RESPONSE_BYTES) {
            Ok(resp_line) if resp_line.is_empty() => {
                Self::unavailable(query.query_id, "ipc_empty_response")
            }
            Ok(resp_line) => {
                parse_bridge_json_result_with_secrets(query, resp_line.trim(), &extra_secrets)
            }
            Err(e) if e.kind() == std::io::ErrorKind::InvalidData => {
                Self::unavailable(query.query_id, "ipc_response_too_large")
            }
            Err(e)
                if e.kind() == std::io::ErrorKind::TimedOut
                    || e.kind() == std::io::ErrorKind::WouldBlock =>
            {
                Self::unavailable(query.query_id, "ipc_timeout")
            }
            Err(e) => Self::unavailable(
                query.query_id,
                redact_diagnostic(&format!("ipc_read_failed: {e}"), &extra_secrets),
            ),
        }
    }

    fn evaluate_ipc_named_pipe(&self, query: &VisionQuery, pipe_path: &str) -> VisionResult {
        let api_key = self.resolve_api_key();
        let extra_secrets: Vec<&str> = api_key.as_deref().into_iter().collect();
        let mut pipe = match std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(pipe_path)
        {
            Ok(f) => f,
            Err(e) => {
                return Self::unavailable(
                    query.query_id,
                    redact_diagnostic(&format!("ipc_pipe_failed: {e}"), &extra_secrets),
                );
            }
        };
        let req_line = self.build_ipc_request_line(query);
        if let Err(e) = pipe
            .write_all(req_line.as_bytes())
            .and_then(|_| pipe.flush())
        {
            return Self::unavailable(
                query.query_id,
                redact_diagnostic(&format!("ipc_pipe_write_failed: {e}"), &extra_secrets),
            );
        }
        let reader = BufReader::new(pipe);
        match read_bounded_line(reader, MAX_IPC_RESPONSE_BYTES) {
            Ok(resp_line) if resp_line.is_empty() => {
                Self::unavailable(query.query_id, "ipc_pipe_empty_response")
            }
            Ok(resp_line) => {
                parse_bridge_json_result_with_secrets(query, resp_line.trim(), &extra_secrets)
            }
            Err(e) if e.kind() == std::io::ErrorKind::InvalidData => {
                Self::unavailable(query.query_id, "ipc_pipe_response_too_large")
            }
            Err(e) => Self::unavailable(
                query.query_id,
                redact_diagnostic(&format!("ipc_pipe_read_failed: {e}"), &extra_secrets),
            ),
        }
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
        self.evaluate_with_receipt(query).0
    }
}

fn strip_key_value(raw: &str) -> String {
    raw.trim_start_matches('\u{feff}').trim().to_string()
}

fn is_loopback_host(host: &str) -> bool {
    let stripped = host
        .trim()
        .trim_start_matches('[')
        .trim_end_matches(']')
        .to_ascii_lowercase();
    if stripped == "localhost" {
        return true;
    }
    if let Ok(ip) = stripped.parse::<IpAddr>() {
        return ip.is_loopback();
    }
    false
}

fn parse_and_validate_host_port(host_port: &str) -> Result<(String, Option<u16>), String> {
    if host_port.is_empty() {
        return Err("missing_host".into());
    }

    // Bracketed IPv6 literal: `[addr]` or `[addr]:port`.
    if host_port.starts_with('[') {
        let end = host_port
            .find(']')
            .ok_or_else(|| "invalid_host".to_string())?;
        let ipv6_raw = &host_port[1..end];
        let ipv6: std::net::Ipv6Addr = ipv6_raw.parse().map_err(|_| "invalid_host".to_string())?;
        let remainder = &host_port[end + 1..];
        let port = if remainder.is_empty() {
            None
        } else if let Some(port_str) = remainder.strip_prefix(':') {
            Some(parse_strict_port(port_str)?)
        } else {
            return Err("invalid_host".into());
        };
        return Ok((format!("[{ipv6}]"), port));
    }

    // IPv4 or DNS host with optional `:port` (at most one `:`).
    let (host_raw, port) = if let Some((h, p)) = host_port.split_once(':') {
        if p.contains(':') {
            return Err("invalid_host".into());
        }
        (h, Some(parse_strict_port(p)?))
    } else {
        (host_port, None)
    };

    if host_raw.is_empty() || host_raw.len() > 253 {
        return Err("missing_host".into());
    }

    if let Ok(ipv4) = host_raw.parse::<std::net::Ipv4Addr>() {
        return Ok((ipv4.to_string(), port));
    }

    // Strict RFC-1123 DNS hostname validation (no `%`, `\`, `@`, control chars, or WHATWG numeric/hex IP tricks).
    if host_raw.starts_with('.') || host_raw.ends_with('.') {
        return Err("invalid_host".into());
    }
    let mut last_label = "";
    for label in host_raw.split('.') {
        if label.is_empty() || label.len() > 63 {
            return Err("invalid_host".into());
        }
        if label.starts_with('-') || label.ends_with('-') {
            return Err("invalid_host".into());
        }
        if !label
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-')
        {
            return Err("invalid_host".into());
        }
        last_label = label;
    }
    if is_whatwg_numeric_label(last_label) {
        return Err("invalid_host".into());
    }

    Ok((host_raw.to_ascii_lowercase(), port))
}

fn is_whatwg_numeric_label(label: &str) -> bool {
    if label.is_empty() {
        return false;
    }
    if label.bytes().all(|b| b.is_ascii_digit()) {
        return true;
    }
    if let Some(hex) = label
        .strip_prefix("0x")
        .or_else(|| label.strip_prefix("0X"))
    {
        return hex.bytes().all(|b| b.is_ascii_hexdigit());
    }
    false
}

fn parse_strict_port(port_str: &str) -> Result<u16, String> {
    if port_str.is_empty() || !port_str.bytes().all(|b| b.is_ascii_digit()) {
        return Err("invalid_port".into());
    }
    let port: u16 = port_str.parse().map_err(|_| "invalid_port".to_string())?;
    if port == 0 {
        return Err("invalid_port".into());
    }
    Ok(port)
}

/// Normalizes a base URL to a single canonical `scheme://host[:port]/v1/systemone`
/// origin, rejecting backslashes, control/whitespace characters, and invalid
/// hosts/ports, stripping ordinary userinfo/query/fragment/path segments, and
/// permitting plaintext `http://` ONLY for loopback hosts.
pub(super) fn normalize_hosted_endpoint(base_url: &str) -> Result<String, String> {
    let trimmed = base_url.trim();
    if trimmed.is_empty() {
        return Err("empty_base_url".into());
    }
    if trimmed
        .chars()
        .any(|c| c == '\\' || c.is_control() || c.is_whitespace())
    {
        return Err("invalid_endpoint_char".into());
    }

    let (scheme, rest) = if let Some((s, r)) = trimmed.split_once("://") {
        let lower = s.to_ascii_lowercase();
        if lower != "http" && lower != "https" {
            // Never echo raw unsupported scheme text into diagnostics.
            return Err("unsupported_scheme".into());
        }
        (lower, r)
    } else {
        ("https".to_string(), trimmed)
    };

    let without_query = rest.split(['?', '#']).next().unwrap_or("");
    let authority_raw = match without_query.find('/') {
        Some(idx) => &without_query[..idx],
        None => without_query,
    };
    let host_port = match authority_raw.rsplit_once('@') {
        Some((_, hp)) => hp,
        None => authority_raw,
    };

    let (canonical_host, port) = parse_and_validate_host_port(host_port)?;
    if scheme == "http" && !is_loopback_host(&canonical_host) {
        return Err("plaintext_http_non_loopback_forbidden".into());
    }

    match port {
        Some(p) => Ok(format!("{scheme}://{canonical_host}:{p}/v1/systemone")),
        None => Ok(format!("{scheme}://{canonical_host}/v1/systemone")),
    }
}

pub(super) fn read_bounded_line(reader: impl BufRead, max_bytes: usize) -> std::io::Result<String> {
    let mut limited = reader.take((max_bytes as u64).saturating_add(1));
    let mut line = String::new();
    limited.read_line(&mut line)?;
    if line.len() > max_bytes {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            "ipc_response_too_large",
        ));
    }
    Ok(line)
}
