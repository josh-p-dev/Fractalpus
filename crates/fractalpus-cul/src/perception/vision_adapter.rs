//! Deterministic vision adapter interface for dirty-tile perception queries.
//!
//! Uses pure Rust (`std` + `serde_json` + `ureq`) to wrap [`SurfaceSnapshot`]
//! sub-rect extraction, confidence-gated abstention, local/simulated mock and
//! native hosted-Jev HTTP/HTTPS or persistent-IPC [`VisionClient`]
//! implementations, and [`TileSubscriptionBatcher`] dispatch.

use std::collections::HashMap;
use std::fmt;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{IpAddr, TcpStream, ToSocketAddrs};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use super::batcher::{
    QueryKind, QueryStatus, RemoteHypothesis, SubscriptionRequest, TileSubscriptionBatcher,
};
use super::snapshot::{PerceptionError, Rect, SurfaceSnapshot};

/// Canonical default hosted Jev API base URL.
pub const HOSTED_JEV_DEFAULT_BASE_URL: &str = "https://api.typesafe.ai";

/// Canonical default hosted Jev model slug.
pub const HOSTED_JEV_DEFAULT_MODEL: &str = "jev-1.16.0";

const MAX_REQUEST_BODY_BYTES: usize = 32 * 1024 * 1024;
const MAX_RESPONSE_BODY_BYTES: usize = 16 * 1024 * 1024;
const MAX_ERROR_BODY_BYTES: usize = 4096;
const MAX_IPC_RESPONSE_BYTES: usize = 64 * 1024;
const MAX_DIAGNOSTIC_LEN: usize = 240;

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

/// Verifiable execution receipt for a vision evaluation.
///
/// Hosted Jev calls always set `hosted = true, simulated = false` and carry
/// transport metadata (`model_id`, `endpoint_url`, `http_status`, `latency_ms`,
/// `attempts`, and token usage when returned). Offline/mock test hooks must set
/// `hosted = false, simulated = true` and never masquerade as hosted Jev.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VisionReceipt {
    pub hosted: bool,
    pub simulated: bool,
    pub model_id: Option<String>,
    pub endpoint_url: Option<String>,
    pub http_status: Option<u16>,
    pub latency_ms: u64,
    pub attempts: u32,
    pub input_tokens: Option<u64>,
    pub output_tokens: Option<u64>,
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

/// Deterministic local/simulated [`VisionClient`] for offline testing and verification.
///
/// Always emits an explicit `simulated: true, hosted: false` [`VisionReceipt`].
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

    /// Evaluates `query` and returns an explicit `simulated: true, hosted: false` receipt.
    pub fn evaluate_with_receipt(&self, query: &VisionQuery) -> (VisionResult, VisionReceipt) {
        let receipt = VisionReceipt {
            hosted: false,
            simulated: true,
            model_id: Some("local_mock".into()),
            endpoint_url: None,
            http_status: None,
            latency_ms: 0,
            attempts: 1,
            input_tokens: None,
            output_tokens: None,
        };
        (self.evaluate(query), receipt)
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

/// Transport used by [`JevBridgeVisionClient`] to reach hosted Jev or a local IPC daemon.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VisionBridgeTransport {
    /// Direct native Rust HTTP/HTTPS POST to the hosted Jev `/v1/systemone` API.
    HostedHttp,
    /// Persistent `culd-ipc` JSON-lines over loopback TCP (`host:port`).
    IpcLoopback { addr: String },
    /// Persistent `culd-ipc` JSON-lines over a Named Pipe / pipe file path.
    IpcNamedPipe { pipe_path: String },
}

impl Default for VisionBridgeTransport {
    fn default() -> Self {
        Self::HostedHttp
    }
}

/// Production [`VisionClient`] backed by direct native Rust HTTP/HTTPS calls to
/// the hosted Jev (`jev-1.16.0`) API or a persistent `culd-ipc` endpoint.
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
    in_flight: Arc<AtomicUsize>,
    last_receipt: Arc<Mutex<Option<VisionReceipt>>>,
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

    fn resolve_endpoint_url(&self) -> Result<String, String> {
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

    fn resolve_api_key(&self) -> Option<String> {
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

    fn build_hosted_jev_payload(
        &self,
        query: &VisionQuery,
        png_b64: &str,
        extra_secrets: &[&str],
    ) -> Value {
        let task = match query.task {
            VisionTaskKind::Search => "search",
            VisionTaskKind::Localize => "localize",
            VisionTaskKind::Classify => "classify",
        };
        let scrubbed_prompt = scrub_egress_text(&query.prompt, extra_secrets);
        let questions = match query.task {
            VisionTaskKind::Search | VisionTaskKind::Localize => json!({
                "target_box": {
                    "type": "box",
                    "instructions": scrubbed_prompt,
                    "asset": "tile_crop",
                },
                "target_present": {
                    "type": "noul",
                    "instructions": format!(
                        "Is the requested target clearly visible in the tile crop: {}?",
                        scrubbed_prompt
                    ),
                    "asset": "tile_crop",
                }
            }),
            VisionTaskKind::Classify => json!({
                "target_present": {
                    "type": "noul",
                    "instructions": scrubbed_prompt,
                    "asset": "tile_crop",
                }
            }),
        };
        json!({
            "model": self.model,
            "state": {
                "query_id": query.query_id,
                "task": task,
                "prompt": scrubbed_prompt,
                "crop_rect": {
                    "x": query.crop.rect.x,
                    "y": query.crop.rect.y,
                    "width": query.crop.rect.width,
                    "height": query.crop.rect.height,
                },
                "crop_width": query.crop.width,
                "crop_height": query.crop.height,
                "snapshot_revision": query.snapshot_revision,
                "binding_id": query.binding_id,
                "confidence_threshold_milli": query.confidence_threshold_milli,
            },
            "questions": questions,
            "assets": {
                "tile_crop": {
                    "type": "image",
                    "format": "png",
                    "data_base64": png_b64,
                }
            }
        })
    }

    fn evaluate_hosted_http(&self, query: &VisionQuery) -> (VisionResult, VisionReceipt) {
        self.evaluate_hosted_http_with_sleeper(query, thread::sleep)
    }

    fn evaluate_hosted_http_with_sleeper(
        &self,
        query: &VisionQuery,
        sleep_fn: impl Fn(Duration),
    ) -> (VisionResult, VisionReceipt) {
        let started = Instant::now();
        let make_receipt = |endpoint: Option<String>,
                            model_id: Option<String>,
                            http_status: Option<u16>,
                            attempts: u32,
                            input_tokens: Option<u64>,
                            output_tokens: Option<u64>| VisionReceipt {
            hosted: true,
            simulated: false,
            model_id,
            endpoint_url: endpoint,
            http_status,
            latency_ms: started.elapsed().as_millis() as u64,
            attempts,
            input_tokens,
            output_tokens,
        };

        // Legacy subprocess transport was removed in Rev-56 Stage-4A; fail closed without spawning.
        if !self.python_bin.trim().is_empty() {
            return (
                Self::unavailable(
                    query.query_id,
                    "bridge_spawn_failed: subprocess_transport_removed_use_hosted_http",
                ),
                make_receipt(None, Some(self.model.clone()), None, 0, None, None),
            );
        }

        let endpoint_url = match self.resolve_endpoint_url() {
            Ok(url) => url,
            Err(reason) => {
                return (
                    Self::unavailable(
                        query.query_id,
                        format!("hosted_jev_invalid_endpoint: {reason}"),
                    ),
                    make_receipt(None, Some(self.model.clone()), None, 0, None, None),
                );
            }
        };

        let api_key = match self.resolve_api_key() {
            Some(key) => key,
            None => {
                return (
                    Self::unavailable(query.query_id, "missing_jev_api_key"),
                    make_receipt(
                        Some(endpoint_url),
                        Some(self.model.clone()),
                        None,
                        0,
                        None,
                        None,
                    ),
                );
            }
        };

        // Fail closed before allocating encoded PNG/base64 buffers if the crop alone
        // would exceed the 32 MiB hosted Jev request body limit.
        if query.crop.width > 0
            && query.crop.height > 0
            && estimate_uncompressed_png_base64_len(query.crop.width, query.crop.height)
                .map_or(true, |b64_len| b64_len >= MAX_REQUEST_BODY_BYTES)
        {
            return (
                Self::unavailable(query.query_id, "hosted_jev_request_too_large"),
                make_receipt(
                    Some(endpoint_url),
                    Some(self.model.clone()),
                    None,
                    0,
                    None,
                    None,
                ),
            );
        }

        let png_bytes = match encode_rgba_png(
            query.crop.width,
            query.crop.height,
            &query.crop.pixels_rgba,
        ) {
            Ok(bytes) => bytes,
            Err(reason) => {
                return (
                    Self::unavailable(query.query_id, reason),
                    make_receipt(
                        Some(endpoint_url),
                        Some(self.model.clone()),
                        None,
                        0,
                        None,
                        None,
                    ),
                );
            }
        };

        let png_b64 = encode_base64(&png_bytes);
        let payload = self.build_hosted_jev_payload(query, &png_b64, &[&api_key]);
        let body_bytes = match serde_json::to_vec(&payload) {
            Ok(bytes) => bytes,
            Err(e) => {
                let msg =
                    redact_diagnostic(&format!("hosted_jev_serialize_failed: {e}"), &[&api_key]);
                return (
                    Self::unavailable(query.query_id, msg),
                    make_receipt(
                        Some(endpoint_url),
                        Some(self.model.clone()),
                        None,
                        0,
                        None,
                        None,
                    ),
                );
            }
        };
        if body_bytes.len() > MAX_REQUEST_BODY_BYTES {
            return (
                Self::unavailable(query.query_id, "hosted_jev_request_too_large"),
                make_receipt(
                    Some(endpoint_url),
                    Some(self.model.clone()),
                    None,
                    0,
                    None,
                    None,
                ),
            );
        }

        let timeout = Duration::from_millis(self.timeout_ms.max(1));
        let agent = ureq::AgentBuilder::new()
            .redirects(0)
            .timeout_connect(timeout)
            .timeout_read(timeout)
            .timeout_write(timeout)
            .timeout(timeout)
            .build();

        let auth_header = format!("Bearer {api_key}");
        let max_attempts = self.max_retries.saturating_add(1);
        let mut attempts: u32 = 0;

        while attempts < max_attempts {
            // Re-check kill switch immediately before every outbound send (including retries).
            if self.is_kill_switch_active() {
                return (
                    Self::unavailable(query.query_id, "kill_switch_active"),
                    make_receipt(
                        Some(endpoint_url),
                        Some(self.model.clone()),
                        None,
                        attempts,
                        None,
                        None,
                    ),
                );
            }

            attempts += 1;
            let resp_result = agent
                .post(&endpoint_url)
                .set("Authorization", &auth_header)
                .set("Content-Type", "application/json")
                .set("Accept", "application/json")
                .send_bytes(&body_bytes);

            match resp_result {
                Ok(resp) => {
                    let status_code = resp.status();
                    if !(200..300).contains(&status_code) {
                        let reason = if (300..400).contains(&status_code) {
                            format!("hosted_jev_redirect_blocked: http_{status_code}")
                        } else {
                            format!("hosted_jev_unexpected_status: http_{status_code}")
                        };
                        return (
                            Self::unavailable(query.query_id, reason),
                            make_receipt(
                                Some(endpoint_url),
                                Some(self.model.clone()),
                                Some(status_code),
                                attempts,
                                None,
                                None,
                            ),
                        );
                    }

                    let raw_body =
                        match read_bounded_body_exact(resp.into_reader(), MAX_RESPONSE_BODY_BYTES) {
                            Ok(bytes) => bytes,
                            Err(e) if e.kind() == std::io::ErrorKind::InvalidData => {
                                return (
                                    Self::unavailable(
                                        query.query_id,
                                        "hosted_jev_response_too_large",
                                    ),
                                    make_receipt(
                                        Some(endpoint_url),
                                        Some(self.model.clone()),
                                        Some(status_code),
                                        attempts,
                                        None,
                                        None,
                                    ),
                                );
                            }
                            Err(e) => {
                                let reason = redact_diagnostic(
                                    &format!("hosted_jev_read_failed: {e}"),
                                    &[&api_key],
                                );
                                return (
                                    Self::unavailable(query.query_id, reason),
                                    make_receipt(
                                        Some(endpoint_url),
                                        Some(self.model.clone()),
                                        Some(status_code),
                                        attempts,
                                        None,
                                        None,
                                    ),
                                );
                            }
                        };

                    if raw_body.starts_with(&[0xEF, 0xBB, 0xBF]) {
                        return (
                            Self::unavailable(query.query_id, "hosted_jev_invalid_json_utf8_bom"),
                            make_receipt(
                                Some(endpoint_url),
                                Some(self.model.clone()),
                                Some(status_code),
                                attempts,
                                None,
                                None,
                            ),
                        );
                    }

                    let body_str = match std::str::from_utf8(&raw_body) {
                        Ok(s) => s,
                        Err(_) => {
                            return (
                                Self::unavailable(query.query_id, "hosted_jev_invalid_utf8"),
                                make_receipt(
                                    Some(endpoint_url),
                                    Some(self.model.clone()),
                                    Some(status_code),
                                    attempts,
                                    None,
                                    None,
                                ),
                            );
                        }
                    };

                    return parse_hosted_jev_json_result(
                        query,
                        body_str,
                        &endpoint_url,
                        status_code,
                        started.elapsed().as_millis() as u64,
                        attempts,
                    );
                }
                Err(ureq::Error::Status(code, resp)) => {
                    let retry_after_raw = resp.header("Retry-After").map(str::to_string);
                    let err_body = read_truncated_body(resp.into_reader(), MAX_ERROR_BODY_BYTES)
                        .unwrap_or_default();
                    let safe_err_code = extract_allowlisted_error_code(&err_body);

                    if matches!(code, 429 | 529) && attempts < max_attempts {
                        let backoff = if let Some(ref raw_ra) = retry_after_raw {
                            match parse_retry_after_header(raw_ra, timeout) {
                                RetryAfterOutcome::Delay(delay) => delay,
                                RetryAfterOutcome::ExceedsTimeout => {
                                    return (
                                        Self::unavailable(
                                            query.query_id,
                                            format!(
                                                "hosted_jev_retry_after_exceeds_timeout: http_{code}"
                                            ),
                                        ),
                                        make_receipt(
                                            Some(endpoint_url),
                                            Some(self.model.clone()),
                                            Some(code),
                                            attempts,
                                            None,
                                            None,
                                        ),
                                    );
                                }
                                RetryAfterOutcome::Unsupported => {
                                    return (
                                        Self::unavailable(
                                            query.query_id,
                                            format!(
                                                "hosted_jev_unsupported_retry_after: http_{code}"
                                            ),
                                        ),
                                        make_receipt(
                                            Some(endpoint_url),
                                            Some(self.model.clone()),
                                            Some(code),
                                            attempts,
                                            None,
                                            None,
                                        ),
                                    );
                                }
                            }
                        } else {
                            Duration::from_millis((250u64 << (attempts - 1).min(4)).min(4_000))
                        };
                        if backoff > timeout {
                            return (
                                Self::unavailable(
                                    query.query_id,
                                    format!("hosted_jev_retry_after_exceeds_timeout: http_{code}"),
                                ),
                                make_receipt(
                                    Some(endpoint_url),
                                    Some(self.model.clone()),
                                    Some(code),
                                    attempts,
                                    None,
                                    None,
                                ),
                            );
                        }
                        if !backoff.is_zero() {
                            sleep_fn(backoff);
                        }
                        continue;
                    }

                    let reason = if code == 401 || code == 403 {
                        match safe_err_code {
                            Some(ec) => format!("hosted_jev_auth_failed: http_{code} | code={ec}"),
                            None => format!("hosted_jev_auth_failed: http_{code}"),
                        }
                    } else {
                        match safe_err_code {
                            Some(ec) => format!("hosted_jev_http_error: http_{code} | code={ec}"),
                            None => format!("hosted_jev_http_error: http_{code}"),
                        }
                    };

                    return (
                        Self::unavailable(query.query_id, reason),
                        make_receipt(
                            Some(endpoint_url),
                            Some(self.model.clone()),
                            Some(code),
                            attempts,
                            None,
                            None,
                        ),
                    );
                }
                Err(ureq::Error::Transport(transport)) => {
                    let is_timeout = is_transport_timeout(&transport);
                    if !is_timeout && attempts < max_attempts {
                        let backoff =
                            Duration::from_millis((250u64 << (attempts - 1).min(4)).min(4_000));
                        if backoff <= timeout {
                            sleep_fn(backoff);
                            continue;
                        }
                    }
                    let reason = if is_timeout {
                        "hosted_jev_timeout".to_string()
                    } else {
                        redact_diagnostic(
                            &format!("hosted_jev_transport_error: {}", transport.kind()),
                            &[&api_key],
                        )
                    };
                    return (
                        Self::unavailable(query.query_id, reason),
                        make_receipt(
                            Some(endpoint_url),
                            Some(self.model.clone()),
                            None,
                            attempts,
                            None,
                            None,
                        ),
                    );
                }
            }
        }

        (
            Self::unavailable(query.query_id, "hosted_jev_retry_exhausted"),
            make_receipt(
                Some(endpoint_url),
                Some(self.model.clone()),
                None,
                attempts,
                None,
                None,
            ),
        )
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
        if let Err(e) = stream.write_all(req_line.as_bytes()).and_then(|_| stream.flush()) {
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
        if let Err(e) = pipe.write_all(req_line.as_bytes()).and_then(|_| pipe.flush()) {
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
        let ipv6: std::net::Ipv6Addr = ipv6_raw
            .parse()
            .map_err(|_| "invalid_host".to_string())?;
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
    if let Some(hex) = label.strip_prefix("0x").or_else(|| label.strip_prefix("0X")) {
        return hex.bytes().all(|b| b.is_ascii_hexdigit());
    }
    false
}

fn parse_strict_port(port_str: &str) -> Result<u16, String> {
    if port_str.is_empty() || !port_str.bytes().all(|b| b.is_ascii_digit()) {
        return Err("invalid_port".into());
    }
    let port: u16 = port_str
        .parse()
        .map_err(|_| "invalid_port".to_string())?;
    if port == 0 {
        return Err("invalid_port".into());
    }
    Ok(port)
}

/// Normalizes a base URL to a single canonical `scheme://host[:port]/v1/systemone`
/// origin, rejecting backslashes, control/whitespace characters, and invalid
/// hosts/ports, stripping ordinary userinfo/query/fragment/path segments, and
/// permitting plaintext `http://` ONLY for loopback hosts.
fn normalize_hosted_endpoint(base_url: &str) -> Result<String, String> {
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

fn read_bounded_body_exact(mut reader: impl Read, max_bytes: usize) -> std::io::Result<Vec<u8>> {
    let limit = (max_bytes as u64).saturating_add(1);
    let mut out = Vec::new();
    let mut limited = (&mut reader).take(limit);
    limited.read_to_end(&mut out)?;
    if out.len() > max_bytes {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            "response_body_too_large",
        ));
    }
    Ok(out)
}

fn read_truncated_body(mut reader: impl Read, max_bytes: usize) -> std::io::Result<Vec<u8>> {
    let mut out = Vec::new();
    let mut limited = (&mut reader).take(max_bytes as u64);
    limited.read_to_end(&mut out)?;
    Ok(out)
}

fn read_bounded_line(reader: impl BufRead, max_bytes: usize) -> std::io::Result<String> {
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

enum RetryAfterOutcome {
    Delay(Duration),
    ExceedsTimeout,
    Unsupported,
}

fn parse_retry_after_header(raw: &str, timeout: Duration) -> RetryAfterOutcome {
    let s = raw.trim();
    if s.is_empty() {
        return RetryAfterOutcome::Unsupported;
    }
    let Ok(secs) = s.parse::<f64>() else {
        return RetryAfterOutcome::Unsupported;
    };
    if !secs.is_finite() || secs < 0.0 {
        return RetryAfterOutcome::Unsupported;
    }
    if secs > timeout.as_secs_f64() {
        return RetryAfterOutcome::ExceedsTimeout;
    }
    match Duration::try_from_secs_f64(secs) {
        Ok(d) if d <= timeout => RetryAfterOutcome::Delay(d),
        _ => RetryAfterOutcome::ExceedsTimeout,
    }
}

fn is_transport_timeout(transport: &ureq::Transport) -> bool {
    if let Some(source) = std::error::Error::source(transport) {
        if let Some(io_err) = source.downcast_ref::<std::io::Error>() {
            if matches!(
                io_err.kind(),
                std::io::ErrorKind::TimedOut | std::io::ErrorKind::WouldBlock
            ) {
                return true;
            }
        }
    }
    let msg = transport.to_string().to_ascii_lowercase();
    msg.contains("timed out") || msg.contains("timeout")
}

const ALLOWLISTED_ERROR_CODES: &[&str] = &[
    "rate_limited",
    "overloaded",
    "invalid_request",
    "unauthorized",
    "forbidden",
    "bad_request",
    "payload_too_large",
    "unsupported_media_type",
    "unprocessable_entity",
    "timeout",
    "internal_error",
    "service_unavailable",
];

/// Extracts ONLY an exact match from [`ALLOWLISTED_ERROR_CODES`] from a JSON
/// error body; returns a static constant so arbitrary/free-form error values
/// (including opaque secrets) can never escape into diagnostics.
fn extract_allowlisted_error_code(err_body: &[u8]) -> Option<&'static str> {
    let val = serde_json::from_slice::<Value>(err_body).ok()?;
    let obj = val.as_object()?;
    let candidate = obj
        .get("code")
        .and_then(Value::as_str)
        .or_else(|| obj.get("error_code").and_then(Value::as_str))
        .or_else(|| {
            obj.get("error").and_then(|e| {
                e.as_str().or_else(|| {
                    e.as_object()
                        .and_then(|eo| eo.get("code").or_else(|| eo.get("type")))
                        .and_then(Value::as_str)
                })
            })
        })?;
    let normalized = candidate.trim().to_ascii_lowercase();
    ALLOWLISTED_ERROR_CODES
        .iter()
        .copied()
        .find(|&allowed| allowed == normalized)
}

fn percent_encode_secret(input: &str, space_as_plus: bool, lowercase_hex: bool) -> String {
    const UPPER: &[u8; 16] = b"0123456789ABCDEF";
    const LOWER: &[u8; 16] = b"0123456789abcdef";
    let hex = if lowercase_hex { LOWER } else { UPPER };
    let mut out = String::with_capacity(input.len() * 3);
    for b in input.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else if space_as_plus && b == b' ' {
            out.push('+');
        } else {
            out.push('%');
            out.push(hex[(b >> 4) as usize] as char);
            out.push(hex[(b & 0x0F) as usize] as char);
        }
    }
    out
}

fn is_word_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

fn skip_unicode_whitespace(input: &str, mut i: usize) -> usize {
    while let Some(ch) = input[i..].chars().next() {
        if ch.is_whitespace() {
            i += ch.len_utf8();
        } else {
            break;
        }
    }
    i
}

fn is_token_value_stop_char(ch: char) -> bool {
    // Matches Python `fractalpus/jev_cells/cache_keys.py` (`[^\s"'&;,\])]+`) so
    // `password=>secret` and similar operators are fully redacted.
    ch.is_whitespace() || matches!(ch, '"' | '\'' | '&' | ';' | ',' | ']' | ')')
}

/// Returns the byte length of a known redaction marker at the start of `slice`,
/// so secret-value scanners step cleanly over exact markers produced by earlier
/// passes without crossing whitespace, quotes, or assignment boundaries on an
/// unclosed `[REDACTED` literal.
fn match_redaction_marker_len(slice: &str) -> Option<usize> {
    const MARKERS: &[&str] = &[
        "[REDACTED]",
        "[REDACTED_JWT]",
        "[REDACTED_COOKIE]",
        "[REDACTED_EMAIL]",
        "[REDACTED AUTH HEADER]",
    ];
    MARKERS
        .iter()
        .find(|&&m| slice.starts_with(m))
        .map(|m| m.len())
}

/// Scans to the end of an unquoted secret value starting at `start`, stepping
/// cleanly over exact embedded redaction markers produced by earlier passes
/// (such as `extra_secrets` literal replacement) without stopping on the
/// marker's own closing `]`.
fn scan_secret_value_end(input: &str, start: usize) -> usize {
    let mut j = start;
    while j < input.len() {
        if let Some(marker_len) = match_redaction_marker_len(&input[j..]) {
            j += marker_len;
            continue;
        }
        let ch = input[j..].chars().next().unwrap();
        if is_token_value_stop_char(ch) {
            break;
        }
        j += ch.len_utf8();
    }
    j
}

fn is_sensitive_key_name(key: &str) -> bool {
    let lower = key.trim().to_ascii_lowercase();
    if matches!(
        lower.as_str(),
        "cookie"
            | "cookies"
            | "set-cookie"
            | "set_cookie"
            | "authorization"
            | "auth"
            | "api_key"
            | "apikey"
            | "api-key"
            | "x-api-key"
            | "secret"
            | "password"
            | "passwd"
            | "pass"
            | "token"
            | "access_token"
            | "refresh_token"
            | "id_token"
            | "auth_token"
            | "jwt"
            | "bearer"
    ) {
        return true;
    }
    lower.contains("token")
        || lower.contains("secret")
        || lower.contains("password")
        || lower.contains("passwd")
        || lower.contains("apikey")
        || lower.contains("api_key")
        || lower.contains("api-key")
        || lower.contains("authkey")
        || lower.contains("accesskey")
        || lower.contains("privatekey")
        || lower.contains("credential")
        || lower.contains("signature")
        || lower.contains("authpass")
        || lower.contains("authpwd")
        || lower.contains("authcode")
        || lower.contains("authheader")
        || lower.contains("authcookie")
        || lower.contains("authjwt")
        || lower.contains("authbearer")
        || lower.contains("authsession")
        || lower.contains("authsid")
        || lower.contains("authsig")
        || lower.contains("authorization")
        || lower.starts_with("auth_")
        || lower.starts_with("auth-")
        || lower.ends_with("_auth")
        || lower.ends_with("-auth")
        || lower.ends_with("_key")
        || lower.ends_with("-key")
        || lower.ends_with("_pass")
        || lower.ends_with("-pass")
        || lower.starts_with("pass_")
        || lower.starts_with("pass-")
}

/// Scrubs JSON/dict-style quoted sensitive key-value pairs such as
/// `"api_key":"..."`, `"authorization": "..."`, `"token":"..."`.
fn scrub_json_sensitive_kv(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    while i < bytes.len() {
        let q = bytes[i];
        if q == b'"' || q == b'\'' {
            let key_start = i + 1;
            let mut j = key_start;
            while j < bytes.len() && bytes[j] != q && bytes[j] != b'\n' && bytes[j] != b'\r' {
                if bytes[j] == b'\\' && j + 1 < bytes.len() {
                    j += 2;
                } else {
                    j += 1;
                }
            }
            if j < bytes.len() && bytes[j] == q {
                let key = &input[key_start..j];
                if is_sensitive_key_name(key) {
                    let mut k = skip_unicode_whitespace(input, j + 1);
                    if k < bytes.len() && bytes[k] == b':' {
                        k = skip_unicode_whitespace(input, k + 1);
                        if k < bytes.len() && (bytes[k] == b'"' || bytes[k] == b'\'') {
                            let vq = bytes[k];
                            let mut v_end = k + 1;
                            while v_end < bytes.len()
                                && bytes[v_end] != vq
                                && bytes[v_end] != b'\n'
                                && bytes[v_end] != b'\r'
                            {
                                if bytes[v_end] == b'\\' && v_end + 1 < bytes.len() {
                                    v_end += 2;
                                } else {
                                    v_end += 1;
                                }
                            }
                            if v_end < bytes.len() && bytes[v_end] == vq {
                                out.push_str(&input[i..=k]);
                                out.push_str("[REDACTED]");
                                out.push(vq as char);
                                i = v_end + 1;
                                continue;
                            }
                        } else if k < bytes.len()
                            && (!matches!(bytes[k], b'{' | b'[' | b'\n' | b'\r')
                                || match_redaction_marker_len(&input[k..]).is_some())
                        {
                            let mut v_end = k;
                            while v_end < input.len() {
                                if let Some(marker_len) =
                                    match_redaction_marker_len(&input[v_end..])
                                {
                                    v_end += marker_len;
                                    continue;
                                }
                                let ch = input[v_end..].chars().next().unwrap();
                                if ch.is_whitespace()
                                    || matches!(ch, ',' | '}' | ']' | ';')
                                {
                                    break;
                                }
                                v_end += ch.len_utf8();
                            }
                            if v_end > k {
                                out.push_str(&input[i..k]);
                                out.push_str("\"[REDACTED]\"");
                                i = v_end;
                                continue;
                            }
                        }
                    }
                }
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Returns `true` if byte offset `pos` sits inside an open unescaped quote `q`
/// opened earlier on the same line (ignoring ASCII apostrophes inside words such
/// as `don't` when `q == b'\''`).
fn is_in_open_quote_on_line(input: &str, pos: usize, q: u8) -> bool {
    let bytes = input.as_bytes();
    let mut line_start = pos;
    while line_start > 0 && bytes[line_start - 1] != b'\n' && bytes[line_start - 1] != b'\r' {
        line_start -= 1;
    }
    let mut open = false;
    let mut k = line_start;
    while k < pos {
        if bytes[k] == b'\\' && k + 1 < pos {
            k += 2;
            continue;
        }
        if bytes[k] == q {
            if q == b'\''
                && k > line_start
                && k + 1 < bytes.len()
                && bytes[k - 1].is_ascii_alphanumeric()
                && bytes[k + 1].is_ascii_alphanumeric()
            {
                k += 1;
                continue;
            }
            if q == b'"' && !open && k > line_start && bytes[k - 1].is_ascii_digit() {
                let mut d = k;
                while d > line_start && bytes[d - 1].is_ascii_digit() {
                    d -= 1;
                }
                if d == line_start
                    || (!bytes[d - 1].is_ascii_alphabetic() && bytes[d - 1] != b'_')
                {
                    k += 1;
                    continue;
                }
            }
            open = !open;
        }
        k += 1;
    }
    open
}

/// Returns `true` only when `prefix` is a genuine inline credential assignment
/// delimiter (e.g. `token=`, `key=`, `password=>`, `api_key:`) and NOT Base64
/// padding (`dXNlcjpwYXNz=`, `sk-123==`).
fn is_attached_assignment_prefix(prefix: &str) -> bool {
    if prefix.ends_with("==") {
        return false;
    }
    let lhs = if let Some(stripped) = prefix.strip_suffix("=>") {
        stripped
    } else if let Some(stripped) = prefix.strip_suffix('=') {
        stripped
    } else if let Some(stripped) = prefix.strip_suffix(':') {
        stripped
    } else {
        return false;
    };
    !lhs.is_empty()
        && lhs
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        && (is_sensitive_key_name(lhs) || lhs.eq_ignore_ascii_case("key"))
}

/// Scans a single inline header value starting at `start` (for a header starting
/// at `header_start`), handling:
/// - bare quoted values (`"..."` / `'...'`) when not closing an outer quote on the line,
/// - unquoted composed values (stepping cleanly over exact redaction markers via
///   [`scan_secret_value_end`]),
/// - attached quoted assignments such as `token="sk-...tail"` without misclassifying
///   Base64 `=`/`==` padding before an outer closing quote (`"X-API-Key: abc=", "author": "Alice"`),
/// - unclosed quotes (redacting at least the immediate token without crossing whitespace).
fn scan_header_value_end(input: &str, header_start: usize, start: usize) -> usize {
    let bytes = input.as_bytes();
    let mut j = start;
    while j < bytes.len() {
        if bytes[j] == b'"' || bytes[j] == b'\'' {
            let q = bytes[j];
            if !is_in_open_quote_on_line(input, header_start, q) {
                let attached_prefix =
                    j > start && is_attached_assignment_prefix(&input[start..j]);
                if j == start || attached_prefix {
                    let mut v_end = j + 1;
                    while v_end < bytes.len()
                        && bytes[v_end] != q
                        && bytes[v_end] != b'\n'
                        && bytes[v_end] != b'\r'
                    {
                        if bytes[v_end] == b'\\'
                            && v_end + 1 < bytes.len()
                            && bytes[v_end + 1] != b'\n'
                            && bytes[v_end + 1] != b'\r'
                        {
                            v_end += 2;
                        } else {
                            v_end += 1;
                        }
                    }
                    if v_end < bytes.len() && bytes[v_end] == q {
                        j = v_end + 1;
                        continue;
                    }
                    // Unclosed quote: consume at least the token immediately following the quote
                    // without crossing whitespace into adjacent benign fields.
                    let fallback_end = scan_secret_value_end(input, j + 1);
                    if fallback_end > j + 1 {
                        j = fallback_end;
                    }
                    break;
                }
            }
            break;
        }
        let next = scan_secret_value_end(input, j);
        if next == j {
            break;
        }
        j = next;
    }
    j
}

/// Scans to the end of the current line (`\r`/`\n`), stopping early at a closing
/// outer double-quote when `header_start` sits inside an open `"` on the line.
fn scan_fail_closed_header_end(input: &str, header_start: usize, start: usize) -> usize {
    let bytes = input.as_bytes();
    let in_outer_dquote = is_in_open_quote_on_line(input, header_start, b'"');
    let mut k = start;
    while k < bytes.len() && bytes[k] != b'\n' && bytes[k] != b'\r' {
        if in_outer_dquote {
            if bytes[k] == b'\\'
                && k + 1 < bytes.len()
                && bytes[k + 1] != b'\n'
                && bytes[k + 1] != b'\r'
            {
                k += 2;
                continue;
            }
            if bytes[k] == b'"' {
                break;
            }
        }
        k += 1;
    }
    k
}

/// Scrubs inline credential headers:
/// - Line-scoped headers: `Authorization:` / `Authorization%3A` (without word-start
///   restriction, matching `HTTP_AUTHORIZATION:` and `cache_keys.py:24`) and
///   `Set-Cookie:` / `Cookie:` up to `\r`/`\n`.
/// - Token-value headers: `Proxy-Authorization:`, `X-API-Key:`, `API-Key:`,
///   `X-Auth-Token:`, `X-API-Token:`, and `X-Auth-Key:` (plus underscore and `%3A`
///   variants), consuming the full (possibly composed, quoted, or `Bearer`/`Basic`
///   scheme-prefixed) credential value via [`scan_header_value_end`] so adjacent benign
///   fields on the same line remain intact.
fn scrub_inline_headers(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    while i < bytes.len() {
        let at_word_start = i == 0 || !is_word_byte(bytes[i - 1]);
        let at_alnum_start = i == 0 || !bytes[i - 1].is_ascii_alphanumeric();
        let line_candidates: &[(&[u8], &str, bool)] = &[
            (b"authorization", "[REDACTED AUTH HEADER]", false),
            (b"set-cookie", "[REDACTED_COOKIE]", true),
            (b"cookie", "[REDACTED_COOKIE]", true),
        ];
        let mut matched = false;
        for &(prefix, replacement, require_word_start) in line_candidates {
            if require_word_start && !at_word_start {
                continue;
            }
            if bytes.len() >= i + prefix.len()
                && bytes[i..i + prefix.len()].eq_ignore_ascii_case(prefix)
            {
                let j = skip_unicode_whitespace(input, i + prefix.len());
                let has_colon = j < bytes.len() && bytes[j] == b':';
                let has_pct_colon = j + 3 <= bytes.len()
                    && bytes[j..j + 3].eq_ignore_ascii_case(b"%3a");
                if has_colon || has_pct_colon {
                    let mut k = if has_colon { j + 1 } else { j + 3 };
                    while k < bytes.len() && bytes[k] != b'\n' && bytes[k] != b'\r' {
                        k += 1;
                    }
                    out.push_str(replacement);
                    i = k;
                    matched = true;
                    break;
                }
            }
        }
        if matched {
            continue;
        }

        if at_alnum_start {
            let token_header_prefixes: &[&[u8]] = &[
                b"proxy-authorization",
                b"proxy_authorization",
                b"x-api-key",
                b"x_api_key",
                b"x-auth-token",
                b"x_auth_token",
                b"x-api-token",
                b"x_api_token",
                b"x-auth-key",
                b"x_auth_key",
                b"api-key",
                b"api_key",
            ];
            for &prefix in token_header_prefixes {
                if bytes.len() >= i + prefix.len()
                    && bytes[i..i + prefix.len()].eq_ignore_ascii_case(prefix)
                {
                    let j = skip_unicode_whitespace(input, i + prefix.len());
                    let has_colon = j < bytes.len() && bytes[j] == b':';
                    let has_pct_colon = j + 3 <= bytes.len()
                        && bytes[j..j + 3].eq_ignore_ascii_case(b"%3a");
                    if has_colon || has_pct_colon {
                        let mut k = if has_colon { j + 1 } else { j + 3 };
                        while let Some(ch) = input[k..].chars().next() {
                            if ch.is_whitespace() && ch != '\n' && ch != '\r' {
                                k += ch.len_utf8();
                            } else if has_pct_colon
                                && k + 3 <= bytes.len()
                                && bytes[k..k + 3].eq_ignore_ascii_case(b"%20")
                            {
                                k += 3;
                            } else if has_pct_colon && bytes[k] == b'+' {
                                k += 1;
                            } else {
                                break;
                            }
                        }
                        if k < bytes.len() {
                            let is_proxy_auth = prefix.eq_ignore_ascii_case(b"proxy-authorization")
                                || prefix.eq_ignore_ascii_case(b"proxy_authorization");
                            let mut val_end = scan_header_value_end(input, i, k);
                            if val_end > k {
                                let first_tok = &input[k..val_end];
                                if first_tok.eq_ignore_ascii_case("bearer")
                                    || first_tok.eq_ignore_ascii_case("basic")
                                {
                                    let mut ws_end = val_end;
                                    while let Some(ch) = input[ws_end..].chars().next() {
                                        if ch.is_whitespace() && ch != '\n' && ch != '\r' {
                                            ws_end += ch.len_utf8();
                                        } else {
                                            break;
                                        }
                                    }
                                    if ws_end > val_end && ws_end < bytes.len() {
                                        let second_end = scan_header_value_end(input, i, ws_end);
                                        if second_end > ws_end {
                                            val_end = second_end;
                                        } else if is_proxy_auth
                                            && bytes[ws_end] != b'\n'
                                            && bytes[ws_end] != b'\r'
                                            && !(bytes[ws_end] == b'"'
                                                && is_in_open_quote_on_line(input, i, b'"'))
                                        {
                                            val_end =
                                                scan_fail_closed_header_end(input, i, ws_end);
                                        }
                                    }
                                } else if is_proxy_auth {
                                    // Fail closed for unsupported Proxy-Authorization schemes
                                    // (e.g. `Digest`, `Negotiate`, `NTLM`, custom schemes).
                                    val_end = scan_fail_closed_header_end(input, i, k);
                                }
                                out.push_str(&input[i..i + prefix.len()]);
                                out.push_str(": [REDACTED]");
                                i = val_end;
                                matched = true;
                                break;
                            } else if is_proxy_auth
                                && bytes[k] != b'\n'
                                && bytes[k] != b'\r'
                                && !(bytes[k] == b'"'
                                    && is_in_open_quote_on_line(input, i, b'"'))
                            {
                                let fail_end = scan_fail_closed_header_end(input, i, k);
                                if fail_end > k {
                                    out.push_str(&input[i..i + prefix.len()]);
                                    out.push_str(": [REDACTED]");
                                    i = fail_end;
                                    matched = true;
                                    break;
                                }
                            }
                        }
                    }
                }
            }
        }
        if matched {
            continue;
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Scrubs `Bearer <tok>`, `Bearer%20<tok>`, and `Bearer+<tok>` (case-insensitive,
/// word-bounded).
fn scrub_bearer_tokens(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    while i < bytes.len() {
        let at_word_start = i == 0 || !is_word_byte(bytes[i - 1]);
        if at_word_start
            && bytes.len() >= i + 6
            && bytes[i..i + 6].eq_ignore_ascii_case(b"bearer")
        {
            let mut j = i + 6;
            let ws_end = skip_unicode_whitespace(input, j);
            let has_sep = if ws_end > j {
                j = ws_end;
                true
            } else if j + 3 <= bytes.len() && bytes[j..j + 3].eq_ignore_ascii_case(b"%20") {
                j += 3;
                true
            } else if j < bytes.len() && bytes[j] == b'+' {
                j += 1;
                true
            } else {
                false
            };

            if has_sep && j < bytes.len() {
                let tok_start = j;
                let tok_end = scan_secret_value_end(input, tok_start);
                if tok_end > tok_start {
                    out.push_str("Bearer [REDACTED]");
                    i = tok_end;
                    continue;
                }
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Scrubs JWTs (`eyJ...eyJ...sig`) and known API key prefixes (`sk-`, `jev_`,
/// `ts_`, `ghp_`, `gho_`, `github_pat_`, `AIza`, `AKIA`, `xox[baprs]-`).
fn scrub_jwts_and_api_keys(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    while i < bytes.len() {
        let at_word_start = i == 0 || !is_word_byte(bytes[i - 1]);
        if at_word_start {
            // JWT check: eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}
            if input[i..].starts_with("eyJ") {
                let is_b64 = |b: u8| b.is_ascii_alphanumeric() || b == b'_' || b == b'-';
                let mut p1_end = i;
                while p1_end < bytes.len() && is_b64(bytes[p1_end]) {
                    p1_end += 1;
                }
                if p1_end - i >= 11
                    && p1_end < bytes.len()
                    && bytes[p1_end] == b'.'
                    && input[p1_end + 1..].starts_with("eyJ")
                {
                    let mut p2_end = p1_end + 1;
                    while p2_end < bytes.len() && is_b64(bytes[p2_end]) {
                        p2_end += 1;
                    }
                    if p2_end - (p1_end + 1) >= 11
                        && p2_end < bytes.len()
                        && bytes[p2_end] == b'.'
                    {
                        let mut p3_end = p2_end + 1;
                        while p3_end < bytes.len() && is_b64(bytes[p3_end]) {
                            p3_end += 1;
                        }
                        if p3_end - (p2_end + 1) >= 8
                            && (p3_end == bytes.len() || !is_word_byte(bytes[p3_end]))
                        {
                            out.push_str("[REDACTED_JWT]");
                            i = p3_end;
                            continue;
                        }
                    }
                }
            }

            // API key prefix checks.
            let prefixes: &[(&str, usize)] = &[
                ("github_pat_", 8),
                ("sk-", 6),
                ("jev_", 4),
                ("ts_", 4),
                ("ghp_", 8),
                ("gho_", 8),
                ("AIza", 16),
                ("AKIA", 12),
                ("xoxb-", 8),
                ("xoxp-", 8),
                ("xoxa-", 8),
                ("xoxr-", 8),
                ("xoxs-", 8),
            ];
            let mut matched = false;
            for &(prefix, min_tail) in prefixes {
                if input[i..].starts_with(prefix) {
                    let mut end = i + prefix.len();
                    while end < bytes.len()
                        && (bytes[end].is_ascii_alphanumeric()
                            || bytes[end] == b'_'
                            || bytes[end] == b'-')
                    {
                        end += 1;
                    }
                    if end - (i + prefix.len()) >= min_tail {
                        out.push_str("[REDACTED]");
                        i = end;
                        matched = true;
                        break;
                    }
                }
            }
            if matched {
                continue;
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Scrubs `key=val` and `key = val` assignments for sensitive key names
/// (with optional whitespace around `=`).
fn scrub_kv_secrets(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    while i < bytes.len() {
        let at_word_start = i == 0 || !is_word_byte(bytes[i - 1]);
        if at_word_start && (bytes[i].is_ascii_alphabetic() || bytes[i] == b'_') {
            let mut key_end = i;
            while key_end < bytes.len()
                && (bytes[key_end].is_ascii_alphanumeric()
                    || bytes[key_end] == b'_'
                    || bytes[key_end] == b'-')
            {
                key_end += 1;
            }
            let key = &input[i..key_end];
            if is_sensitive_key_name(key) {
                let j = skip_unicode_whitespace(input, key_end);
                if j < bytes.len() && bytes[j] == b'=' {
                    let after_eq = if j + 1 < bytes.len() && bytes[j + 1] == b'>' {
                        j + 2
                    } else {
                        j + 1
                    };
                    let j = skip_unicode_whitespace(input, after_eq);
                    if j < bytes.len() && (bytes[j] == b'"' || bytes[j] == b'\'') {
                        let q = bytes[j];
                        let mut v_end = j + 1;
                        while v_end < bytes.len()
                            && bytes[v_end] != q
                            && bytes[v_end] != b'\n'
                            && bytes[v_end] != b'\r'
                        {
                            if bytes[v_end] == b'\\' && v_end + 1 < bytes.len() {
                                v_end += 2;
                            } else {
                                v_end += 1;
                            }
                        }
                        if v_end < bytes.len() && bytes[v_end] == q {
                            out.push_str(key);
                            out.push('=');
                            out.push(q as char);
                            out.push_str("[REDACTED]");
                            out.push(q as char);
                            i = v_end + 1;
                            continue;
                        }
                    } else if j < bytes.len() {
                        let val_start = j;
                        let val_end = scan_secret_value_end(input, val_start);
                        if val_end > val_start {
                            out.push_str(key);
                            out.push_str("=[REDACTED]");
                            i = val_end;
                            continue;
                        }
                    }
                }
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Scrubs email addresses in linear O(n) time with boundary awareness so
/// trailing punctuation (e.g. `alice@example.com.`) is preserved (`[REDACTED_EMAIL].`).
fn scrub_emails(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    let is_local = |b: u8| {
        b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'%' | b'+' | b'-')
    };
    let is_domain = |b: u8| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-');

    while i < bytes.len() {
        if bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_' {
            let mut at = i;
            while at < bytes.len() && is_local(bytes[at]) {
                at += 1;
            }
            if at > i && at < bytes.len() && bytes[at] == b'@' {
                let mut dom_end = at + 1;
                while dom_end < bytes.len() && is_domain(bytes[dom_end]) {
                    dom_end += 1;
                }
                // Trim trailing punctuation (`.`, `-`) so `alice@example.com.` -> `[REDACTED_EMAIL].`.
                let mut trimmed_end = dom_end;
                while trimmed_end > at + 1
                    && matches!(bytes[trimmed_end - 1], b'.' | b'-')
                {
                    trimmed_end -= 1;
                }
                let domain = &input[at + 1..trimmed_end];
                let valid_domain = !domain.is_empty()
                    && !domain.starts_with('.')
                    && !domain.contains("..")
                    && domain
                        .rsplit_once('.')
                        .is_some_and(|(_, tld)| {
                            tld.len() >= 2 && tld.bytes().all(|b| b.is_ascii_alphabetic())
                        });
                let at_word_start = i == 0 || !is_word_byte(bytes[i - 1]);
                let at_word_end = trimmed_end == bytes.len() || !is_word_byte(bytes[trimmed_end]);
                if at_word_start && at_word_end && valid_domain {
                    out.push_str("[REDACTED_EMAIL]");
                    i = trimmed_end;
                    continue;
                }
                // Non-email `@` sequence: advance past the entire scanned prefix + `@` once.
                out.push_str(&input[i..=at]);
                i = at + 1;
                continue;
            }
            // No `@` immediately after contiguous local run: emit whole run in O(1) amortized.
            out.push_str(&input[i..at]);
            i = at;
            continue;
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Scrubs Windows (`<drive>:\Users\<name>`) and POSIX (`/Users/<name>`, `/home/<name>`)
/// user directory names anywhere in text.
fn scrub_user_paths(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    let is_delim = |ch: char| {
        ch.is_whitespace()
            || matches!(
                ch,
                '\\' | '/' | '"' | '\'' | '&' | ';' | ',' | ']' | ')' | '}'
            )
    };

    while i < bytes.len() {
        // Windows: `[A-Za-z]:[\\/]+Users[\\/]+<name>`
        if (i == 0 || !is_word_byte(bytes[i - 1]))
            && i + 2 < bytes.len()
            && bytes[i].is_ascii_alphabetic()
            && bytes[i + 1] == b':'
            && matches!(bytes[i + 2], b'\\' | b'/')
        {
            let mut j = i + 2;
            while j < bytes.len() && matches!(bytes[j], b'\\' | b'/') {
                j += 1;
            }
            if j + 5 < bytes.len() && bytes[j..j + 5].eq_ignore_ascii_case(b"users") {
                let mut k = j + 5;
                let slash_start = k;
                while k < bytes.len() && matches!(bytes[k], b'\\' | b'/') {
                    k += 1;
                }
                if k > slash_start {
                    let mut name_end = k;
                    while let Some(ch) = input[name_end..].chars().next() {
                        if is_delim(ch) {
                            break;
                        }
                        name_end += ch.len_utf8();
                    }
                    if name_end > k {
                        out.push_str(&input[i..k]);
                        out.push_str("<user>");
                        i = name_end;
                        continue;
                    }
                }
            }
        }

        // POSIX: `/Users/<name>` or `/home/<name>`
        if bytes[i] == b'/' && (i == 0 || !is_word_byte(bytes[i - 1])) {
            let posix_prefixes: &[&[u8]] = &[b"/Users/", b"/home/"];
            let mut matched = false;
            for &prefix in posix_prefixes {
                if bytes.len() > i + prefix.len() && &bytes[i..i + prefix.len()] == prefix {
                    let k = i + prefix.len();
                    let mut name_end = k;
                    while let Some(ch) = input[name_end..].chars().next() {
                        if is_delim(ch) {
                            break;
                        }
                        name_end += ch.len_utf8();
                    }
                    if name_end > k {
                        out.push_str(&input[i..k]);
                        out.push_str("<user>");
                        i = name_end;
                        matched = true;
                        break;
                    }
                }
            }
            if matched {
                continue;
            }
        }

        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Scrubs PII, secrets (raw and percent-encoded), cookies, JWTs, API keys,
/// JSON/KV secrets, Bearer tokens (raw and URL-encoded), emails, and local user
/// paths from outbound text and IPC diagnostics (matching
/// `fractalpus/jev_cells/cache_keys.py:scrub_egress_text`).
fn scrub_egress_text(raw: &str, extra_secrets: &[&str]) -> String {
    if raw.is_empty() {
        return String::new();
    }
    let mut text = raw.to_string();

    // 1. Redact explicit secrets and their URL-encoded (`%XX` and `+`) variants, longest first.
    let mut variants: Vec<String> = Vec::new();
    for secret in extra_secrets {
        let candidates = [*secret, secret.trim()];
        for s in candidates {
            if s.is_empty() {
                continue;
            }
            for v in [
                s.to_string(),
                percent_encode_secret(s, false, false),
                percent_encode_secret(s, false, true),
                percent_encode_secret(s, true, false),
                percent_encode_secret(s, true, true),
            ] {
                if !v.is_empty() && !variants.contains(&v) {
                    variants.push(v);
                }
            }
        }
    }
    variants.sort_by(|a, b| b.len().cmp(&a.len()));
    for variant in variants {
        text = text.replace(&variant, "[REDACTED]");
    }

    // 2. Replace current environment USERPROFILE / HOME paths.
    if let Ok(userprofile) = std::env::var("USERPROFILE") {
        let up = userprofile.trim();
        if !up.is_empty() {
            text = text.replace(up, "<USERPROFILE>");
            text = text.replace(&up.replace('\\', "/"), "<USERPROFILE>");
        }
    }
    if let Ok(home) = std::env::var("HOME") {
        let h = home.trim();
        if !h.is_empty() {
            text = text.replace(h, "<USERPROFILE>");
            text = text.replace(&h.replace('\\', "/"), "<USERPROFILE>");
        }
    }

    // 3. Structured JSON/dict sensitive fields, inline headers, Bearer tokens, KV secrets
    //    (before standalone JWT/API-key scrubbing so intact composed values are consumed in full),
    //    JWTs/API keys, emails, and user paths.
    text = scrub_json_sensitive_kv(&text);
    text = scrub_inline_headers(&text);
    text = scrub_bearer_tokens(&text);
    text = scrub_kv_secrets(&text);
    text = scrub_jwts_and_api_keys(&text);
    text = scrub_emails(&text);
    text = scrub_user_paths(&text);
    text
}

fn encode_base64(input: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    let mut chunks = input.chunks_exact(3);
    for chunk in &mut chunks {
        let n = ((chunk[0] as u32) << 16) | ((chunk[1] as u32) << 8) | (chunk[2] as u32);
        out.push(TABLE[((n >> 18) & 0x3F) as usize] as char);
        out.push(TABLE[((n >> 12) & 0x3F) as usize] as char);
        out.push(TABLE[((n >> 6) & 0x3F) as usize] as char);
        out.push(TABLE[(n & 0x3F) as usize] as char);
    }
    let rem = chunks.remainder();
    match rem.len() {
        1 => {
            let n = (rem[0] as u32) << 16;
            out.push(TABLE[((n >> 18) & 0x3F) as usize] as char);
            out.push(TABLE[((n >> 12) & 0x3F) as usize] as char);
            out.push('=');
            out.push('=');
        }
        2 => {
            let n = ((rem[0] as u32) << 16) | ((rem[1] as u32) << 8);
            out.push(TABLE[((n >> 18) & 0x3F) as usize] as char);
            out.push(TABLE[((n >> 12) & 0x3F) as usize] as char);
            out.push(TABLE[((n >> 6) & 0x3F) as usize] as char);
            out.push('=');
        }
        _ => {}
    }
    out
}

fn estimate_uncompressed_png_base64_len(width: u32, height: u32) -> Option<usize> {
    if width == 0 || height == 0 {
        return None;
    }
    let row_bytes = (width as usize).checked_mul(4)?;
    let raw_len = row_bytes.checked_add(1)?.checked_mul(height as usize)?;
    let blocks = raw_len.div_ceil(65_535).max(1);
    let zlib_len = 2usize
        .checked_add(blocks.checked_mul(5)?)?
        .checked_add(raw_len)?
        .checked_add(4)?;
    // 8-byte PNG signature + 25-byte IHDR chunk + 12-byte IDAT overhead + zlib + 12-byte IEND chunk
    let png_len = 8usize
        .checked_add(25)?
        .checked_add(12)?
        .checked_add(zlib_len)?
        .checked_add(12)?;
    png_len.div_ceil(3).checked_mul(4)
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

fn redact_diagnostic(raw: &str, extra_secrets: &[&str]) -> String {
    let scrubbed = scrub_egress_text(raw, extra_secrets);
    let collapsed = scrubbed.split_whitespace().collect::<Vec<_>>().join(" ");
    if collapsed.chars().count() > MAX_DIAGNOSTIC_LEN {
        let mut truncated: String = collapsed.chars().take(MAX_DIAGNOSTIC_LEN - 3).collect();
        truncated.push_str("...");
        truncated
    } else {
        collapsed
    }
}

fn extract_usage_tokens(value: &Value) -> (Option<u64>, Option<u64>) {
    let Some(usage) = value.get("usage").and_then(Value::as_object) else {
        return (None, None);
    };
    let input = usage
        .get("input_tokens")
        .or_else(|| usage.get("prompt_tokens"))
        .and_then(Value::as_u64);
    let output = usage
        .get("output_tokens")
        .or_else(|| usage.get("completion_tokens"))
        .and_then(Value::as_u64);
    (input, output)
}

fn extract_noul_value(val: &Value) -> Option<f64> {
    if let Some(f) = val.as_f64() {
        return (f.is_finite() && (0.0..=1.0).contains(&f)).then_some(f);
    }
    if let Some(obj) = val.as_object() {
        // Validate every supplied recognized probability field before selecting preferred value
        // so shadowed invalid fields (e.g. `{"noul":1,"probability":1.7}`) fail closed.
        let mut preferred: Option<f64> = None;
        for key in ["noul", "score", "probability"] {
            if let Some(v) = obj.get(key) {
                let f = v.as_f64()?;
                if !f.is_finite() || !(0.0..=1.0).contains(&f) {
                    return None;
                }
                if preferred.is_none() {
                    preferred = Some(f);
                }
            }
        }
        return preferred;
    }
    None
}

fn parse_optional_strict_confidence_field(
    obj: &serde_json::Map<String, Value>,
) -> Result<Option<f64>, &'static str> {
    match obj.get("confidence") {
        None => Ok(None),
        Some(v) => match v.as_f64() {
            Some(c) if c.is_finite() && (0.0..=1.0).contains(&c) => Ok(Some(c)),
            _ => Err("hosted_jev_invalid_box_confidence"),
        },
    }
}

fn project_normalized_box_to_rect(
    box_obj: &serde_json::Map<String, Value>,
    crop_rect: Rect,
) -> Option<Rect> {
    if crop_rect.width == 0 || crop_rect.height == 0 {
        return None;
    }
    let top = box_obj.get("top")?.as_f64()?;
    let bottom = box_obj.get("bottom")?.as_f64()?;
    let left = box_obj.get("left")?.as_f64()?;
    let right = box_obj.get("right")?.as_f64()?;
    if ![top, bottom, left, right]
        .iter()
        .all(|v| v.is_finite() && (0.0..=1.0).contains(v))
    {
        return None;
    }
    // Reject zero-area or inverted normalized bounds before projection.
    if top >= bottom || left >= right {
        return None;
    }

    let tile_x0 = crop_rect.x;
    let tile_y0 = crop_rect.y;
    let tile_x1 = crop_rect.x.checked_add(crop_rect.width)?;
    let tile_y1 = crop_rect.y.checked_add(crop_rect.height)?;
    let cw = crop_rect.width as f64;
    let ch = crop_rect.height as f64;
    // Round absolute coordinates ties-to-even for parity with Python `jev_vision_pyramid.py:1751-1765`.
    let rx0 = ((tile_x0 as f64) + left * cw).round_ties_even() as u32;
    let ry0 = ((tile_y0 as f64) + top * ch).round_ties_even() as u32;
    let rx1 = ((tile_x0 as f64) + right * cw).round_ties_even() as u32;
    let ry1 = ((tile_y0 as f64) + bottom * ch).round_ties_even() as u32;
    let cx0 = rx0.clamp(tile_x0, tile_x1);
    let cy0 = ry0.clamp(tile_y0, tile_y1);
    let cx1 = rx1.clamp(tile_x0, tile_x1);
    let cy1 = ry1.clamp(tile_y0, tile_y1);
    // Reject collapsed zero-area projected rectangles without minimum-size fabrication.
    if cx1 <= cx0 || cy1 <= cy0 {
        return None;
    }

    Some(Rect {
        x: cx0,
        y: cy0,
        width: cx1 - cx0,
        height: cy1 - cy0,
    })
}

fn extract_best_box_candidate<'a>(
    raw_box_node: &'a Value,
    crop_rect: Rect,
) -> Result<Option<(Rect, Option<f64>, Option<String>)>, &'static str> {
    if raw_box_node.is_null() {
        return Ok(None);
    }
    let Some(node_obj) = raw_box_node.as_object() else {
        return Err("hosted_jev_invalid_box_answer");
    };

    // Case 1: direct `{ "top", "bottom", "left", "right", ... }`
    if node_obj.contains_key("top")
        || node_obj.contains_key("bottom")
        || node_obj.contains_key("left")
        || node_obj.contains_key("right")
    {
        let rect = project_normalized_box_to_rect(node_obj, crop_rect)
            .ok_or("hosted_jev_invalid_box_coords")?;
        let conf = parse_optional_strict_confidence_field(node_obj)?;
        let label = node_obj
            .get("label")
            .and_then(Value::as_str)
            .map(str::to_string);
        return Ok(Some((rect, conf, label)));
    }

    // Case 2: nested `{ "box": { ... }, "confidence"?: ..., "label"?: ... }`
    if let Some(inner) = node_obj.get("box") {
        let wrapper_conf = parse_optional_strict_confidence_field(node_obj)?;
        if inner.is_null() {
            return Ok(None);
        }
        let inner_map = inner.as_object().ok_or("hosted_jev_invalid_box_answer")?;
        let rect = project_normalized_box_to_rect(inner_map, crop_rect)
            .ok_or("hosted_jev_invalid_box_coords")?;
        let inner_conf = parse_optional_strict_confidence_field(inner_map)?;
        let conf = inner_conf.or(wrapper_conf);
        let label = inner_map
            .get("label")
            .and_then(Value::as_str)
            .or_else(|| node_obj.get("label").and_then(Value::as_str))
            .map(str::to_string);
        return Ok(Some((rect, conf, label)));
    }

    // Case 3: array `{ "boxes": [ { ... }, ... ], "confidence"?: ... }`
    // Strictly validate wrapper confidence first and inherit when a candidate lacks its own.
    if let Some(boxes_val) = node_obj.get("boxes") {
        let wrapper_conf = parse_optional_strict_confidence_field(node_obj)?;
        let boxes = boxes_val
            .as_array()
            .ok_or("hosted_jev_invalid_box_answer")?;
        if boxes.is_empty() {
            return Ok(None);
        }
        let mut best: Option<(Rect, Option<f64>, Option<String>)> = None;
        for item in boxes {
            let item_map = item.as_object().ok_or("hosted_jev_invalid_box_answer")?;
            let (box_map, item_conf) = if let Some(nested) = item_map.get("box") {
                let item_wrapper_conf = parse_optional_strict_confidence_field(item_map)?;
                let inner_map = nested.as_object().ok_or("hosted_jev_invalid_box_answer")?;
                let inner_conf = parse_optional_strict_confidence_field(inner_map)?;
                (inner_map, inner_conf.or(item_wrapper_conf))
            } else {
                (item_map, parse_optional_strict_confidence_field(item_map)?)
            };
            let rect = project_normalized_box_to_rect(box_map, crop_rect)
                .ok_or("hosted_jev_invalid_box_coords")?;
            let label = box_map
                .get("label")
                .and_then(Value::as_str)
                .or_else(|| item_map.get("label").and_then(Value::as_str))
                .or_else(|| node_obj.get("label").and_then(Value::as_str))
                .map(str::to_string);

            let replace = match &best {
                None => true,
                Some((_, best_conf, _)) => item_conf.unwrap_or(-1.0) > best_conf.unwrap_or(-1.0),
            };
            if replace {
                best = Some((rect, item_conf, label));
            }
        }
        return Ok(best.map(|(rect, item_conf, label)| (rect, item_conf.or(wrapper_conf), label)));
    }

    Ok(None)
}

fn parse_hosted_jev_json_result(
    query: &VisionQuery,
    json_body: &str,
    endpoint_url: &str,
    http_status: u16,
    latency_ms: u64,
    attempts: u32,
) -> (VisionResult, VisionReceipt) {
    let base_receipt = |model_id: Option<String>,
                        input_tokens: Option<u64>,
                        output_tokens: Option<u64>| VisionReceipt {
        hosted: true,
        simulated: false,
        model_id,
        endpoint_url: Some(endpoint_url.to_string()),
        http_status: Some(http_status),
        latency_ms,
        attempts,
        input_tokens,
        output_tokens,
    };

    let value: Value = match serde_json::from_str::<Value>(json_body.trim()) {
        Ok(v) if v.is_object() => v,
        _ => {
            return (
                VisionResult {
                    query_id: query.query_id,
                    status: VisionQueryStatus::Unavailable,
                    label: None,
                    localized_rect: None,
                    confidence_milli: 0,
                    abstention_reason: Some("hosted_jev_invalid_json".into()),
                },
                base_receipt(None, None, None),
            );
        }
    };

    let answered_model = value
        .get("model")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string);
    let (input_tokens, output_tokens) = extract_usage_tokens(&value);

    let Some(model_id) = answered_model else {
        return (
            VisionResult {
                query_id: query.query_id,
                status: VisionQueryStatus::Unavailable,
                label: None,
                localized_rect: None,
                confidence_milli: 0,
                abstention_reason: Some("hosted_jev_missing_model".into()),
            },
            base_receipt(None, input_tokens, output_tokens),
        );
    };

    let receipt = base_receipt(Some(model_id), input_tokens, output_tokens);

    let Some(answers) = value.get("answers").and_then(Value::as_object) else {
        return (
            VisionResult {
                query_id: query.query_id,
                status: VisionQueryStatus::Unavailable,
                label: None,
                localized_rect: None,
                confidence_milli: 0,
                abstention_reason: Some("hosted_jev_missing_answers".into()),
            },
            receipt,
        );
    };

    let Some(present_noul) = answers.get("target_present").and_then(extract_noul_value) else {
        return (
            VisionResult {
                query_id: query.query_id,
                status: VisionQueryStatus::Unavailable,
                label: None,
                localized_rect: None,
                confidence_milli: 0,
                abstention_reason: Some("hosted_jev_invalid_or_missing_presence".into()),
            },
            receipt,
        );
    };

    match query.task {
        VisionTaskKind::Classify => {
            let confidence_milli = (present_noul.clamp(0.0, 1.0) * 1000.0).round() as u32;
            let label = answers
                .get("target_present")
                .and_then(|v| v.get("label"))
                .and_then(Value::as_str)
                .map(str::to_string)
                .or_else(|| Some(query.prompt.clone()));
            (
                apply_confidence_gate(query, label, None, confidence_milli),
                receipt,
            )
        }
        VisionTaskKind::Search | VisionTaskKind::Localize => {
            let Some(raw_box_node) = answers.get("target_box") else {
                let conf = (present_noul.clamp(0.0, 1.0) * 1000.0).round() as u32;
                return (
                    VisionResult {
                        query_id: query.query_id,
                        status: VisionQueryStatus::Abstained,
                        label: None,
                        localized_rect: None,
                        confidence_milli: conf,
                        abstention_reason: Some("hosted_jev_target_not_found".into()),
                    },
                    receipt,
                );
            };

            let candidate = match extract_best_box_candidate(raw_box_node, query.crop.rect) {
                Ok(Some(c)) => c,
                Ok(None) => {
                    let conf = (present_noul.clamp(0.0, 1.0) * 1000.0).round() as u32;
                    return (
                        VisionResult {
                            query_id: query.query_id,
                            status: VisionQueryStatus::Abstained,
                            label: None,
                            localized_rect: None,
                            confidence_milli: conf,
                            abstention_reason: Some("hosted_jev_target_not_found".into()),
                        },
                        receipt,
                    );
                }
                Err(reason) => {
                    return (
                        VisionResult {
                            query_id: query.query_id,
                            status: VisionQueryStatus::Unavailable,
                            label: None,
                            localized_rect: None,
                            confidence_milli: 0,
                            abstention_reason: Some(reason.into()),
                        },
                        receipt,
                    );
                }
            };

            let (projected_rect, box_conf, box_label) = candidate;
            let combined_conf = match box_conf {
                Some(b) => b.min(present_noul),
                None => present_noul,
            };
            let confidence_milli = (combined_conf.clamp(0.0, 1.0) * 1000.0).round() as u32;
            let label = box_label.or_else(|| Some(query.prompt.clone()));

            (
                apply_confidence_gate(query, label, Some(projected_rect), confidence_milli),
                receipt,
            )
        }
    }
}

/// IPC-only flat bridge JSON parser (`IpcLoopback` / `IpcNamedPipe`).
#[cfg(test)]
fn parse_bridge_json_result(query: &VisionQuery, json: &str) -> VisionResult {
    parse_bridge_json_result_with_secrets(query, json, &[])
}

fn parse_bridge_json_result_with_secrets(
    query: &VisionQuery,
    json: &str,
    extra_secrets: &[&str],
) -> VisionResult {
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
        .map(|s| redact_diagnostic(s, extra_secrets))
        .filter(|s| !s.is_empty());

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
    use std::net::TcpListener;
    use std::sync::atomic::AtomicU32;

    static ENV_LOCK: Mutex<()> = Mutex::new(());

    /// Serializes env-sensitive tests and clears `FRACTALPUS_CUL_KILL_SWITCH`
    /// for the duration of the guard, restoring the previous value on drop.
    struct KillSwitchEnvGuard {
        _lock: std::sync::MutexGuard<'static, ()>,
        prev_kill_switch: Option<String>,
    }

    impl KillSwitchEnvGuard {
        fn clear() -> Self {
            let lock = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
            let prev_kill_switch = std::env::var("FRACTALPUS_CUL_KILL_SWITCH").ok();
            std::env::remove_var("FRACTALPUS_CUL_KILL_SWITCH");
            Self {
                _lock: lock,
                prev_kill_switch,
            }
        }
    }

    impl Drop for KillSwitchEnvGuard {
        fn drop(&mut self) {
            match &self.prev_kill_switch {
                Some(v) => std::env::set_var("FRACTALPUS_CUL_KILL_SWITCH", v),
                None => std::env::remove_var("FRACTALPUS_CUL_KILL_SWITCH"),
            }
        }
    }

    struct TestTempFileGuard(std::path::PathBuf);

    impl Drop for TestTempFileGuard {
        fn drop(&mut self) {
            let _ = std::fs::remove_file(&self.0);
        }
    }

    fn unique_test_file(tag: &str) -> std::path::PathBuf {
        static SEQ: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let n = SEQ.fetch_add(1, Ordering::Relaxed);
        std::env::temp_dir().join(format!(
            "fractalpus_vision_test_{}_{}_{}.tmp",
            tag,
            std::process::id(),
            n
        ))
    }

    fn accept_with_timeout(listener: &TcpListener, timeout: Duration) -> Option<TcpStream> {
        listener.set_nonblocking(true).ok()?;
        let deadline = Instant::now() + timeout;
        loop {
            match listener.accept() {
                Ok((stream, _)) => {
                    let _ = stream.set_nonblocking(false);
                    return Some(stream);
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    if Instant::now() >= deadline {
                        return None;
                    }
                    thread::sleep(Duration::from_millis(5));
                }
                Err(_) => return None,
            }
        }
    }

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

    fn make_sample_query(query_id: u64, task: VisionTaskKind) -> VisionQuery {
        VisionQuery {
            query_id,
            task,
            prompt: "find submit button".into(),
            crop: TileCrop {
                rect: Rect {
                    x: 10,
                    y: 20,
                    width: 100,
                    height: 50,
                },
                width: 2,
                height: 2,
                pixels_rgba: vec![255; 16],
            },
            confidence_threshold_milli: 700,
            snapshot_revision: 3,
            binding_id: 42,
        }
    }

    fn read_http_request(stream: &mut TcpStream) -> (String, Vec<(String, String)>, Vec<u8>) {
        let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
        let mut buf = Vec::new();
        let mut tmp = [0u8; 4096];
        let header_end = loop {
            let n = stream.read(&mut tmp).unwrap_or(0);
            if n == 0 {
                break buf.len();
            }
            buf.extend_from_slice(&tmp[..n]);
            if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                break pos + 4;
            }
        };

        let header_text = String::from_utf8_lossy(&buf[..header_end]);
        let mut lines = header_text.split("\r\n");
        let request_line = lines.next().unwrap_or("").to_string();
        let mut headers = Vec::new();
        let mut content_len: usize = 0;
        for line in lines {
            if let Some((k, v)) = line.split_once(':') {
                let key = k.trim().to_ascii_lowercase();
                let val = v.trim().to_string();
                if key == "content-length" {
                    content_len = val.parse().unwrap_or(0);
                }
                headers.push((key, val));
            }
        }

        let mut body = buf[header_end..].to_vec();
        while body.len() < content_len {
            let n = stream.read(&mut tmp).unwrap_or(0);
            if n == 0 {
                break;
            }
            body.extend_from_slice(&tmp[..n]);
        }
        body.truncate(content_len);
        (request_line, headers, body)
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
    fn mock_client_marks_simulated_receipt_and_dispatch_dirty_tile_batch() {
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
        let (_, sim_receipt) = client.evaluate_with_receipt(&queries[0]);
        assert!(!sim_receipt.hosted);
        assert!(sim_receipt.simulated);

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
        let (unavail, unavail_receipt) = unavail_client.evaluate_with_receipt(&queries[0]);
        assert_eq!(unavail.status, VisionQueryStatus::Unavailable);
        assert!(unavail
            .abstention_reason
            .as_deref()
            .is_some_and(|r| !r.is_empty()));
        assert!(!unavail_receipt.hosted);
        assert!(unavail_receipt.simulated);
    }

    #[test]
    fn jev_bridge_kill_switch_file_fails_closed() {
        let _env = KillSwitchEnvGuard::clear();
        let kill_path = unique_test_file("kill_flag");
        let _guard = TestTempFileGuard(kill_path.clone());

        let client = JevBridgeVisionClient {
            kill_switch_file: Some(kill_path.clone()),
            ..JevBridgeVisionClient::default()
        };
        // Verify env kill switch is not masking file-switch behavior.
        assert!(!client.is_kill_switch_active());

        std::fs::write(&kill_path, b"1").unwrap();
        assert!(client.is_kill_switch_active());
        let query = make_sample_query(99, VisionTaskKind::Search);
        let res = client.evaluate(&query);
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert_eq!(res.abstention_reason.as_deref(), Some("kill_switch_active"));
    }

    #[test]
    fn hosted_http_request_framing_auth_scrubbing_response_parsing_and_receipt() {
        let _env = KillSwitchEnvGuard::clear();
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let captured = Arc::new(Mutex::new(None::<(String, Vec<(String, String)>, String, Value)>));
        let captured_srv = Arc::clone(&captured);

        let server = thread::spawn(move || {
            let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) else {
                return;
            };
            let (req_line, headers, body) = read_http_request(&mut stream);
            let raw_body_text = String::from_utf8(body.clone()).unwrap();
            let parsed_body: Value = serde_json::from_slice(&body).unwrap();
            *captured_srv.lock().unwrap() = Some((req_line, headers, raw_body_text, parsed_body));

            let resp_body = json!({
                "model": "jev-1.16.0",
                "answers": {
                    "target_box": {
                        "top": 0.2,
                        "bottom": 0.6,
                        "left": 0.1,
                        "right": 0.5,
                        "confidence": 0.91,
                        "label": "submit_btn"
                    },
                    "target_present": {
                        "noul": 0.95
                    }
                },
                "usage": {
                    "input_tokens": 1420,
                    "output_tokens": 28
                }
            })
            .to_string();

            let resp = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                resp_body.len(),
                resp_body
            );
            let _ = stream.write_all(resp.as_bytes());
            let _ = stream.flush();
        });

        let api_key_with_specials = "jev_test/secret+val=999";
        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            model: "jev-1.16.0".into(),
            api_key: Some(api_key_with_specials.into()),
            timeout_ms: 5_000,
            max_retries: 0,
            transport: VisionBridgeTransport::HostedHttp,
            ..JevBridgeVisionClient::default()
        };

        let mut query = make_sample_query(7, VisionTaskKind::Localize);
        // P1 #3: Verify all secret & PII patterns (including percent-encoded, whitespace around `=`,
        // JSON fields, Authorization headers, and emails with trailing punctuation) are scrubbed
        // across the ENTIRE serialized request payload.
        let synthetic_win_path = format!(
            "{drive}:\\{dir}\\{name}\\docs",
            drive = "C",
            dir = "Users",
            name = "alice"
        );
        query.prompt = format!(
            "author=Alice {{\"author\":\"Alice\"}} click for alice@example.com. with Bearer secretTok123 Bearer%20Q9vd02LpXa Bearer+Q9vd02LpXb \
             Bearer\u{00a0}Q9vd02LpXi token = Q9vd02LpXc token =\nQ9vd02LpXj password=>Q9vd02LpXl auth=Q9vd02LpXm authKey=Q9vd02LpXv {{\"authKey\":\"Q9vd02LpXw\"}} \
             authCredential=Q9vd02LpX4 {{\"authCredential\":\"Q9vd02LpX5\"}} authSignature=Q9vd02LpX6 {{\"authSignature\":\"Q9vd02LpX7\"}} \
             token=sk-1234567890ab.Q9vd02LpXo password=pre:{api_key_with_specials}:Q9vd02LpXp Bearer {api_key_with_specials}.Q9vd02LpXq \
             X-API-Key: sk-1234567890ab.Q9vd02LpXy X-API-Key: pre:{api_key_with_specials}.Q9vd02LpXz API-Key: sk-1234567890ab.Q9vd02LpX1 X-Auth-Token: sk-1234567890ab.Q9vd02LpX2 \
             X-API-Key: token=\"sk-1234567890ab.Q9vd02LpX8\" X-API-Key: Bearer \"sk-1234567890ab.Q9vd02LpX9\" X-API-Key: Basic \"pre:{api_key_with_specials}.Q9vd02LpX0\" \
             \"X-API-Key: dXNlcjpwYXNz.Q9vd02LpXb3=\", \"author\": \"Frank\" author=Grace \"note\" \
             \"Proxy-Authorization: Basic dXNlcjpwYXNz.Q9vd02LpXb4==\", \"author\": \"Heidi\" \
             Proxy-Authorization: Basic sk-1234567890ab.Q9vd02LpX3 author=Dave Proxy-Authorization: Basic pre:{api_key_with_specials}.Q9vd02LpXa1 author=Erin \
             token=pre[REDACTED author=Bob password=\"{api_key_with_specials} Q9vd02LpXr\" \
             {{\"token\": pre:{api_key_with_specials}:Q9vd02LpXs, \"secret\": {api_key_with_specials}.Q9vd02LpXt}} \
             {{\"api_key\":\"Q9vd02LpXd\",\"authorization\":\"Q9vd02LpXe\",\"token\":\"Q9vd02LpXf\"}} \
             jev_test%2Fsecret%2Bval%3D999 {synthetic_win_path}\nAuthorization: Bearer Q9vd02LpXg\nfoo Authorization%3ABearer%20Q9vd02LpXh\nAuthorization\n:Q9vd02LpXk\nHTTP_AUTHORIZATION: Basic Q9vd02LpXn\nProxy-Authorization: Digest username=\"alice\", response=\"Q9vd02LpXb1\"\nauthor=Ivan\nProxy-Authorization: Negotiate Q9vd02LpXb2\n24\" monitor X-API-Key: token=\"sk-1234567890ab.Q9vd02LpXb5\" author=Jack X-API-Key: Bearer \"sk-1234567890ab.Q9vd02LpXb6\" author=Kate f\"{{name}}\" X-API-Key: token=\"sk-1234567890ab.Q9vd02LpXc1\" author=Omar u8\"hello\" X-API-Key: token=\"sk-1234567890ab.Q9vd02LpXc2\" author=Paul\n\"Proxy-Authorization: Negotiate Q9vd02LpXb7\\\nauthor=Liam\n\"Proxy-Authorization: Digest response=Q9vd02LpXb8\\\rauthor=Mona\nX-API-Key: \"sk-1234567890ab.Q9vd02LpXb9\\\nauthor=Noah \"note\"\nEND"
        );
        let (res, receipt) = client.evaluate_with_receipt(&query);
        server.join().unwrap();

        assert_eq!(res.status, VisionQueryStatus::Resolved);
        assert_eq!(res.label.as_deref(), Some("submit_btn"));
        assert_eq!(res.confidence_milli, 910);
        assert_eq!(
            res.localized_rect,
            Some(Rect {
                x: 20,
                y: 30,
                width: 40,
                height: 20,
            })
        );

        assert!(receipt.hosted);
        assert!(!receipt.simulated);
        assert_eq!(receipt.model_id.as_deref(), Some("jev-1.16.0"));
        assert_eq!(
            receipt.endpoint_url.as_deref(),
            Some(format!("http://{addr}/v1/systemone").as_str())
        );
        assert_eq!(receipt.http_status, Some(200));
        assert_eq!(receipt.attempts, 1);
        assert_eq!(receipt.input_tokens, Some(1420));
        assert_eq!(receipt.output_tokens, Some(28));
        assert_eq!(client.last_receipt().as_ref(), Some(&receipt));

        let (req_line, headers, raw_body_text, body_json) = captured.lock().unwrap().take().unwrap();
        assert_eq!(req_line, "POST /v1/systemone HTTP/1.1");
        assert!(headers
            .iter()
            .any(|(k, v)| k == "authorization" && *v == format!("Bearer {api_key_with_specials}")));
        assert!(headers
            .iter()
            .any(|(k, v)| k == "content-type" && v == "application/json"));
        assert_eq!(body_json["model"], "jev-1.16.0");

        // Assert redaction across the ENTIRE serialized request payload (state + questions + all fields).
        for forbidden in [
            "alice@example.com",
            "secretTok123",
            "Q9vd02LpXa",
            "Q9vd02LpXb",
            "Q9vd02LpXc",
            "Q9vd02LpXd",
            "Q9vd02LpXe",
            "Q9vd02LpXf",
            "Q9vd02LpXg",
            "Q9vd02LpXh",
            "Q9vd02LpXi",
            "Q9vd02LpXj",
            "Q9vd02LpXk",
            "Q9vd02LpXl",
            "Q9vd02LpXm",
            "Q9vd02LpXn",
            "Q9vd02LpXo",
            "Q9vd02LpXp",
            "Q9vd02LpXq",
            "Q9vd02LpXr",
            "Q9vd02LpXs",
            "Q9vd02LpXt",
            "Q9vd02LpXv",
            "Q9vd02LpXw",
            "Q9vd02LpXy",
            "Q9vd02LpXz",
            "Q9vd02LpX1",
            "Q9vd02LpX2",
            "Q9vd02LpX3",
            "Q9vd02LpX4",
            "Q9vd02LpX5",
            "Q9vd02LpX6",
            "Q9vd02LpX7",
            "Q9vd02LpX8",
            "Q9vd02LpX9",
            "Q9vd02LpX0",
            "Q9vd02LpXa1",
            "Q9vd02LpXb1",
            "Q9vd02LpXb2",
            "Q9vd02LpXb3",
            "Q9vd02LpXb4",
            "Q9vd02LpXb5",
            "Q9vd02LpXb6",
            "Q9vd02LpXb7",
            "Q9vd02LpXb8",
            "Q9vd02LpXb9",
            "Q9vd02LpXc1",
            "Q9vd02LpXc2",
            "sk-1234567890ab",
            "jev_test%2Fsecret%2Bval%3D999",
            api_key_with_specials,
            "\\alice\\",
        ] {
            assert!(
                !raw_body_text.contains(forbidden),
                "serialized request leaked forbidden token: {forbidden}"
            );
        }
        let sent_prompt = body_json["state"]["prompt"].as_str().unwrap();
        assert!(sent_prompt.contains("author=Alice"));
        assert!(sent_prompt.contains("author=Bob"));
        assert!(sent_prompt.contains("author=Dave"));
        assert!(sent_prompt.contains("author=Erin"));
        assert!(sent_prompt.contains(r#""X-API-Key: [REDACTED]", "author": "Frank" author=Grace "note""#));
        assert!(sent_prompt.contains(r#""Proxy-Authorization: [REDACTED]", "author": "Heidi""#));
        assert!(sent_prompt.contains("author=Ivan"));
        assert!(sent_prompt.contains(
            r#"24" monitor X-API-Key: [REDACTED] author=Jack X-API-Key: [REDACTED] author=Kate f"{name}" X-API-Key: [REDACTED] author=Omar u8"hello" X-API-Key: [REDACTED] author=Paul"#
        ));
        assert!(sent_prompt.contains("author=Liam"));
        assert!(sent_prompt.contains("author=Mona"));
        assert!(sent_prompt.contains(r#"author=Noah "note""#));
        assert!(
            sent_prompt.ends_with("END"),
            "HTTP sent_prompt unexpectedly truncated: `{sent_prompt}`"
        );
        assert!(sent_prompt.contains(r#"{"author":"Alice"}"#));
        assert!(sent_prompt.contains("authKey=[REDACTED]"));
        assert!(sent_prompt.contains(r#"{"authKey":"[REDACTED]"}"#));
        assert!(sent_prompt.contains("authCredential=[REDACTED]"));
        assert!(sent_prompt.contains(r#"{"authCredential":"[REDACTED]"}"#));
        assert!(sent_prompt.contains("authSignature=[REDACTED]"));
        assert!(sent_prompt.contains(r#"{"authSignature":"[REDACTED]"}"#));
        assert!(sent_prompt.contains("X-API-Key: [REDACTED]"));
        assert!(sent_prompt.contains("API-Key: [REDACTED]"));
        assert!(sent_prompt.contains("X-Auth-Token: [REDACTED]"));
        assert!(sent_prompt.contains("Proxy-Authorization: [REDACTED]"));
        assert!(sent_prompt.contains(r#"password="[REDACTED]""#));
        assert!(sent_prompt.contains(r#"{"token": "[REDACTED]", "secret": "[REDACTED]"}"#));
        assert!(sent_prompt.contains("[REDACTED_EMAIL]."));
        assert!(sent_prompt.contains("Bearer [REDACTED]"));
        assert!(sent_prompt.contains("token=[REDACTED]"));
        assert!(sent_prompt.contains("[REDACTED AUTH HEADER]"));
        assert!(sent_prompt.contains("<user>"));
        assert_eq!(body_json["questions"]["target_box"]["type"], "box");
        assert_eq!(body_json["questions"]["target_present"]["type"], "noul");
        assert_eq!(body_json["assets"]["tile_crop"]["type"], "image");
        assert_eq!(body_json["assets"]["tile_crop"]["format"], "png");
        assert!(body_json["assets"]["tile_crop"]["data_base64"]
            .as_str()
            .is_some_and(|s| !s.is_empty()));
    }

    #[test]
    fn hosted_http_retries_429_and_succeeds() {
        let _env = KillSwitchEnvGuard::clear();
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();

        let server = thread::spawn(move || {
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                let _ = read_http_request(&mut stream);
                let body = r#"{"error":"rate_limited"}"#;
                let resp = format!(
                    "HTTP/1.1 429 Too Many Requests\r\nRetry-After: 0\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
            }
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                let _ = read_http_request(&mut stream);
                let body = json!({
                    "model": "jev-1.16.0",
                    "answers": {
                        "target_present": { "noul": 0.88, "label": "visible" }
                    },
                    "usage": { "prompt_tokens": 500, "completion_tokens": 10 }
                })
                .to_string();
                let resp = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
            }
        });

        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            api_key: Some("jev_retry_secret_123".into()),
            timeout_ms: 5_000,
            max_retries: 1,
            ..JevBridgeVisionClient::default()
        };

        let (res, receipt) =
            client.evaluate_with_receipt(&make_sample_query(11, VisionTaskKind::Classify));
        server.join().unwrap();

        assert_eq!(res.status, VisionQueryStatus::Resolved);
        assert_eq!(res.confidence_milli, 880);
        assert!(receipt.hosted);
        assert!(!receipt.simulated);
        assert_eq!(receipt.attempts, 2);
        assert_eq!(receipt.http_status, Some(200));
        assert_eq!(receipt.input_tokens, Some(500));
        assert_eq!(receipt.output_tokens, Some(10));
    }

    #[test]
    fn hosted_http_retries_529_honors_positive_retry_after_delay() {
        let _env = KillSwitchEnvGuard::clear();
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let gap_ms = Arc::new(Mutex::new(None::<u128>));
        let gap_srv = Arc::clone(&gap_ms);

        let server = thread::spawn(move || {
            let mut sent_at = None;
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                let _ = read_http_request(&mut stream);
                let body = r#"{"error":"overloaded"}"#;
                let resp = format!(
                    "HTTP/1.1 529 Overloaded\r\nRetry-After: 0.5\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
                let _ = stream.flush();
                sent_at = Some(Instant::now());
            }
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                if let Some(t0) = sent_at {
                    *gap_srv.lock().unwrap() = Some(t0.elapsed().as_millis());
                }
                let _ = read_http_request(&mut stream);
                let body = json!({
                    "model": "jev-1.16.0",
                    "answers": {
                        "target_present": { "noul": 0.92, "label": "recovered_529" }
                    },
                    "usage": { "input_tokens": 310, "output_tokens": 12 }
                })
                .to_string();
                let resp = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
            }
        });

        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            api_key: Some("jev_retry_529_secret".into()),
            timeout_ms: 5_000,
            max_retries: 1,
            ..JevBridgeVisionClient::default()
        };

        let started = Instant::now();
        let (res, receipt) =
            client.evaluate_with_receipt(&make_sample_query(12, VisionTaskKind::Classify));
        let elapsed = started.elapsed();
        server.join().unwrap();

        assert_eq!(res.status, VisionQueryStatus::Resolved);
        assert_eq!(res.label.as_deref(), Some("recovered_529"));
        assert_eq!(res.confidence_milli, 920);
        assert_eq!(receipt.attempts, 2);
        assert_eq!(receipt.http_status, Some(200));
        assert!(
            elapsed >= Duration::from_millis(450),
            "expected >= 450ms backoff delay for Retry-After: 0.5 (distinct from 250ms default), got {elapsed:?}"
        );
        assert!(
            gap_ms.lock().unwrap().is_some_and(|ms| ms >= 450),
            "expected server-observed retry gap >= 450ms, got {:?}",
            *gap_ms.lock().unwrap()
        );
    }

    #[test]
    fn hosted_http_rejects_response_bypass_invalid_confidence_and_supports_box_list() {
        let mut query = make_sample_query(21, VisionTaskKind::Localize);
        query.confidence_threshold_milli = 800;

        // P1 #1: Flat bridge payload `{"confidence":1}` without model/answers must fail closed.
        let (bypass_res, bypass_rcpt) = parse_hosted_jev_json_result(
            &query,
            r#"{"confidence": 1}"#,
            "https://api.typesafe.ai/v1/systemone",
            200,
            5,
            1,
        );
        assert_eq!(bypass_res.status, VisionQueryStatus::Unavailable);
        assert_eq!(
            bypass_res.abstention_reason.as_deref(),
            Some("hosted_jev_missing_model")
        );
        assert_eq!(bypass_rcpt.model_id, None);

        // P1 #1: Missing answers object must fail closed.
        let (no_ans_res, _) = parse_hosted_jev_json_result(
            &query,
            r#"{"model":"jev-1.16.0","confidence":0.99}"#,
            "https://api.typesafe.ai/v1/systemone",
            200,
            5,
            1,
        );
        assert_eq!(no_ans_res.status, VisionQueryStatus::Unavailable);
        assert_eq!(
            no_ans_res.abstention_reason.as_deref(),
            Some("hosted_jev_missing_answers")
        );

        // P1 #2 & Pass-3 P2 #4: Missing target_present or shadowed invalid probability
        // (e.g. `{"noul":1,"probability":1.7}`) fails closed even when target_box is valid.
        for bad_presence in [
            r#"{"model":"jev-1.16.0","answers":{"target_box":{"top":0.1,"bottom":0.5,"left":0.1,"right":0.5,"confidence":0.95}}}"#,
            r#"{"model":"jev-1.16.0","answers":{"target_present":{"noul":1,"probability":1.7},"target_box":{"top":0.1,"bottom":0.5,"left":0.1,"right":0.5,"confidence":0.95}}}"#,
            r#"{"model":"jev-1.16.0","answers":{"target_present":{"noul":1,"score":"bad"},"target_box":{"top":0.1,"bottom":0.5,"left":0.1,"right":0.5,"confidence":0.95}}}"#,
        ] {
            let (no_pres_res, _) = parse_hosted_jev_json_result(
                &query,
                bad_presence,
                "https://api.typesafe.ai/v1/systemone",
                200,
                5,
                1,
            );
            assert_eq!(no_pres_res.status, VisionQueryStatus::Unavailable);
            assert_eq!(
                no_pres_res.abstention_reason.as_deref(),
                Some("hosted_jev_invalid_or_missing_presence")
            );
        }

        // P1 #2: Out-of-range box confidence fails closed (never falls back to target_present).
        let (bad_conf_res, _) = parse_hosted_jev_json_result(
            &query,
            r#"{"model":"jev-1.16.0","answers":{"target_present":{"noul":0.95},"target_box":{"top":0.1,"bottom":0.5,"left":0.1,"right":0.5,"confidence":1.7}}}"#,
            "https://api.typesafe.ai/v1/systemone",
            200,
            5,
            1,
        );
        assert_eq!(bad_conf_res.status, VisionQueryStatus::Unavailable);
        assert_eq!(
            bad_conf_res.abstention_reason.as_deref(),
            Some("hosted_jev_invalid_box_confidence")
        );

        // P2 #11: `boxes` array selects highest-confidence valid candidate.
        let (boxes_res, _) = parse_hosted_jev_json_result(
            &query,
            r#"{"model":"jev-1.16.0","answers":{"target_present":{"noul":0.95},"target_box":{"boxes":[{"top":0.0,"bottom":0.2,"left":0.0,"right":0.2,"confidence":0.72,"label":"weak"},{"top":0.2,"bottom":0.6,"left":0.1,"right":0.5,"confidence":0.91,"label":"best"}]}}}"#,
            "https://api.typesafe.ai/v1/systemone",
            200,
            5,
            1,
        );
        assert_eq!(boxes_res.status, VisionQueryStatus::Resolved);
        assert_eq!(boxes_res.label.as_deref(), Some("best"));
        assert_eq!(boxes_res.confidence_milli, 910);

        // P1 #4: `boxes` array inherits wrapper confidence when candidate lacks its own
        // (presence=1.0, wrapper confidence=0.1, threshold=800 -> must abstain at 100, NOT resolve at 1000).
        let (wrapper_abstain, _) = parse_hosted_jev_json_result(
            &query,
            r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"confidence":0.1,"boxes":[{"top":0.2,"bottom":0.6,"left":0.1,"right":0.5}]}}}"#,
            "https://api.typesafe.ai/v1/systemone",
            200,
            5,
            1,
        );
        assert_eq!(wrapper_abstain.status, VisionQueryStatus::Abstained);
        assert_eq!(wrapper_abstain.confidence_milli, 100);
        assert!(wrapper_abstain.localized_rect.is_none());

        // P1 #4: Invalid wrapper confidence in `boxes` array or nested `box` must fail closed.
        for bad_wrapper in [
            r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"confidence":1.7,"boxes":[{"top":0.2,"bottom":0.6,"left":0.1,"right":0.5}]}}}"#,
            r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"confidence":"bad","boxes":[{"top":0.2,"bottom":0.6,"left":0.1,"right":0.5,"confidence":0.95}]}}}"#,
            r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"confidence":-0.1,"box":{"top":0.2,"bottom":0.6,"left":0.1,"right":0.5,"confidence":0.95}}}}"#,
        ] {
            let (res, _) = parse_hosted_jev_json_result(
                &query,
                bad_wrapper,
                "https://api.typesafe.ai/v1/systemone",
                200,
                5,
                1,
            );
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            assert_eq!(
                res.abstention_reason.as_deref(),
                Some("hosted_jev_invalid_box_confidence")
            );
        }

        // P1 #5: Zero-area normalized box (all 1s), collapsed projected box, and ties-to-even
        // collapsed edge (`origin_x=10, width=100, left=0.0, right=0.005` -> 10.5 rounds to 10)
        // must all be rejected rather than fabricating a 1x1 hit.
        for collapsed in [
            r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"top":1,"bottom":1,"left":1,"right":1,"confidence":0.99}}}"#,
            r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"boxes":[{"top":1,"bottom":1,"left":1,"right":1,"confidence":0.99}]}}}"#,
            r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"top":0.999,"bottom":1.0,"left":0.999,"right":1.0,"confidence":0.99}}}"#,
            r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"top":0.2,"bottom":0.6,"left":0.0,"right":0.005,"confidence":0.99}}}"#,
        ] {
            let (res, _) = parse_hosted_jev_json_result(
                &query,
                collapsed,
                "https://api.typesafe.ai/v1/systemone",
                200,
                5,
                1,
            );
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            assert_eq!(
                res.abstention_reason.as_deref(),
                Some("hosted_jev_invalid_box_coords")
            );
            assert!(res.localized_rect.is_none());
        }
    }

    #[test]
    fn debug_and_endpoint_normalization_strip_creds_paths_and_block_remote_http() {
        let _env = KillSwitchEnvGuard::clear();
        let secret = "jev_super_secret_do_not_leak_987654";

        // P1 #3: Debug never leaks api_key, userinfo, query params, or sensitive path segments.
        let debug_client = JevBridgeVisionClient {
            base_url: Some("https://user:passSecret@api.typesafe.ai/secret-tenant?token=qSecret".into()),
            api_key: Some(secret.into()),
            ..JevBridgeVisionClient::default()
        };
        let debug_str = format!("{debug_client:?}");
        assert!(!debug_str.contains(secret));
        assert!(!debug_str.contains("passSecret"));
        assert!(!debug_str.contains("qSecret"));
        assert!(!debug_str.contains("secret-tenant"));
        assert!(debug_str.contains("https://api.typesafe.ai/v1/systemone"));

        // P1 #1: Reject backslashes, control/whitespace, invalid hosts/ports, and never leak
        // sensitive paths or unsupported schemes in Debug, receipts, or error reasons.
        let backslash_client = JevBridgeVisionClient {
            base_url: Some("https://api.example\\tenantSecret".into()),
            api_key: Some(secret.into()),
            ..JevBridgeVisionClient::default()
        };
        let bs_debug = format!("{backslash_client:?}");
        assert!(!bs_debug.contains("tenantSecret"));
        assert!(bs_debug.contains("[INVALID_ENDPOINT]"));
        let (bs_res, bs_rcpt) =
            backslash_client.evaluate_with_receipt(&make_sample_query(71, VisionTaskKind::Search));
        assert_eq!(bs_res.status, VisionQueryStatus::Unavailable);
        assert!(bs_rcpt.endpoint_url.is_none());
        assert!(!bs_res
            .abstention_reason
            .as_deref()
            .unwrap_or("")
            .contains("tenantSecret"));

        assert!(normalize_hosted_endpoint("https://api.example\\tenant@other.example").is_err());
        assert!(normalize_hosted_endpoint("https://0x7f000001").is_err());
        assert!(normalize_hosted_endpoint("http://0x7f000001").is_err());
        assert!(normalize_hosted_endpoint("https://0177.0.0.1").is_err());
        assert!(normalize_hosted_endpoint("https://api.typesafe.ai\r\nX-Inject: 1").is_err());
        assert!(normalize_hosted_endpoint("https://api.typesafe.ai bad").is_err());
        assert!(normalize_hosted_endpoint("https://api.typesafe.ai:0").is_err());
        assert!(normalize_hosted_endpoint("https://api.typesafe.ai:99999").is_err());
        assert!(normalize_hosted_endpoint("https://api.typesafe.ai:abc").is_err());

        let scheme_err = normalize_hosted_endpoint("secretScheme://api.typesafe.ai").unwrap_err();
        assert_eq!(scheme_err, "unsupported_scheme");
        assert!(!scheme_err.to_ascii_lowercase().contains("secretscheme"));

        // P1 #6: Remote plaintext HTTP forbidden; loopback HTTP allowed.
        assert_eq!(
            normalize_hosted_endpoint("http://api.typesafe.ai"),
            Err("plaintext_http_non_loopback_forbidden".into())
        );
        assert_eq!(
            normalize_hosted_endpoint("http://127.0.0.1:8080/ignored?x=1"),
            Ok("http://127.0.0.1:8080/v1/systemone".into())
        );
        assert_eq!(
            normalize_hosted_endpoint("http://localhost:9000"),
            Ok("http://localhost:9000/v1/systemone".into())
        );
        assert_eq!(
            normalize_hosted_endpoint("http://[::1]:9000/foo"),
            Ok("http://[::1]:9000/v1/systemone".into())
        );
    }

    #[test]
    fn hosted_http_blocks_redirects_suppresses_structured_error_secrets_and_enforces_retry_after() {
        let _env = KillSwitchEnvGuard::clear();
        let secret = "jev_super_secret_do_not_leak_987654";

        // P1 #6: 302 redirect is NOT followed and fails closed.
        {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let addr = listener.local_addr().unwrap();
            let srv = thread::spawn(move || {
                if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                    let _ = read_http_request(&mut stream);
                    let resp = "HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:1/evil\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
                    let _ = stream.write_all(resp.as_bytes());
                }
            });
            let client = JevBridgeVisionClient {
                base_url: Some(format!("http://{addr}")),
                api_key: Some(secret.into()),
                timeout_ms: 2_000,
                max_retries: 0,
                ..JevBridgeVisionClient::default()
            };
            let (res, rcpt) =
                client.evaluate_with_receipt(&make_sample_query(31, VisionTaskKind::Search));
            srv.join().unwrap();
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            assert!(res
                .abstention_reason
                .as_deref()
                .is_some_and(|r| r.contains("hosted_jev_redirect_blocked")));
            assert_eq!(rcpt.http_status, Some(302));
        }

        // P1 #2: Structured JSON error with arbitrary secrets or identifier-shaped tokens
        // (including `{"error":"Q9vd02LpXa"}`, even when equal to api_key) suppresses body completely.
        for (test_key, err_body) in [
            (
                secret,
                r#"{"authorization":"Bearer opaqueOtherToken","api_key":"otherSecretVal","message":"leaked"}"#,
            ),
            ("Q9vd02LpXa", r#"{"error":"Q9vd02LpXa"}"#),
            (secret, r#"{"error":"Q9vd02LpXa"}"#),
        ] {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let addr = listener.local_addr().unwrap();
            let body_owned = err_body.to_string();
            let srv = thread::spawn(move || {
                if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                    let _ = read_http_request(&mut stream);
                    let resp = format!(
                        "HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body_owned.len(),
                        body_owned
                    );
                    let _ = stream.write_all(resp.as_bytes());
                }
            });
            let client = JevBridgeVisionClient {
                base_url: Some(format!("http://{addr}")),
                api_key: Some(test_key.into()),
                timeout_ms: 2_000,
                max_retries: 0,
                ..JevBridgeVisionClient::default()
            };
            let (res, rcpt) =
                client.evaluate_with_receipt(&make_sample_query(32, VisionTaskKind::Search));
            srv.join().unwrap();
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            let reason = res.abstention_reason.unwrap();
            assert_eq!(reason, "hosted_jev_auth_failed: http_401");
            assert!(!reason.contains("opaqueOtherToken"));
            assert!(!reason.contains("otherSecretVal"));
            assert!(!reason.contains("Q9vd02LpXa"));
            assert_eq!(rcpt.http_status, Some(401));
        }

        // P1 #2: Allowlisted error code is emitted cleanly.
        {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let addr = listener.local_addr().unwrap();
            let srv = thread::spawn(move || {
                if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                    let _ = read_http_request(&mut stream);
                    let body = r#"{"error":{"code":"invalid_request"}}"#;
                    let resp = format!(
                        "HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = stream.write_all(resp.as_bytes());
                }
            });
            let client = JevBridgeVisionClient {
                base_url: Some(format!("http://{addr}")),
                api_key: Some(secret.into()),
                timeout_ms: 2_000,
                max_retries: 0,
                ..JevBridgeVisionClient::default()
            };
            let (res, rcpt) =
                client.evaluate_with_receipt(&make_sample_query(320, VisionTaskKind::Search));
            srv.join().unwrap();
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            assert_eq!(
                res.abstention_reason.as_deref(),
                Some("hosted_jev_http_error: http_400 | code=invalid_request")
            );
            assert_eq!(rcpt.http_status, Some(400));
        }

        // P2 #6 & #8: Numeric Retry-After (90s > 1s timeout) fails closed with a non-tautological
        // 2nd-accept observation window proving no premature retry occurs.
        {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let addr = listener.local_addr().unwrap();
            let hits = Arc::new(AtomicU32::new(0));
            let hits_srv = Arc::clone(&hits);
            let srv = thread::spawn(move || {
                if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(2)) {
                    hits_srv.fetch_add(1, Ordering::SeqCst);
                    let _ = read_http_request(&mut stream);
                    let body = r#"{"code":"rate_limited"}"#;
                    let resp = format!(
                        "HTTP/1.1 429 Too Many Requests\r\nRetry-After: 90\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = stream.write_all(resp.as_bytes());
                    let _ = stream.flush();
                }
                // Observation window: verify no 2nd connection arrives.
                if accept_with_timeout(&listener, Duration::from_millis(350)).is_some() {
                    hits_srv.fetch_add(1, Ordering::SeqCst);
                }
            });
            let client = JevBridgeVisionClient {
                base_url: Some(format!("http://{addr}")),
                api_key: Some(secret.into()),
                timeout_ms: 1_000,
                max_retries: 2,
                ..JevBridgeVisionClient::default()
            };
            let (res, rcpt) = client.evaluate_hosted_http_with_sleeper(
                &make_sample_query(33, VisionTaskKind::Search),
                |delay| panic!("must not sleep on oversized Retry-After 90s: {delay:?}"),
            );
            srv.join().unwrap();
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            assert!(res
                .abstention_reason
                .as_deref()
                .is_some_and(|r| r.contains("hosted_jev_retry_after_exceeds_timeout")));
            assert_eq!(rcpt.attempts, 1);
            assert_eq!(hits.load(Ordering::SeqCst), 1);
        }

        // P2 #6: Huge numeric Retry-After (> 86_400s) compared BEFORE capping fails closed even
        // when client timeout exceeds 86_400s; panic-on-sleep prevents a 24h stall on regression.
        {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let addr = listener.local_addr().unwrap();
            let hits = Arc::new(AtomicU32::new(0));
            let hits_srv = Arc::clone(&hits);
            let srv = thread::spawn(move || {
                if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(2)) {
                    hits_srv.fetch_add(1, Ordering::SeqCst);
                    let _ = read_http_request(&mut stream);
                    let body = r#"{"code":"rate_limited"}"#;
                    let resp = format!(
                        "HTTP/1.1 429 Too Many Requests\r\nRetry-After: 999999\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = stream.write_all(resp.as_bytes());
                    let _ = stream.flush();
                }
                if accept_with_timeout(&listener, Duration::from_millis(250)).is_some() {
                    hits_srv.fetch_add(1, Ordering::SeqCst);
                }
            });
            let client = JevBridgeVisionClient {
                base_url: Some(format!("http://{addr}")),
                api_key: Some(secret.into()),
                timeout_ms: 90_000_000, // 90,000s > 86,400s, < 999,999s
                max_retries: 2,
                ..JevBridgeVisionClient::default()
            };
            let (res, rcpt) = client.evaluate_hosted_http_with_sleeper(
                &make_sample_query(34, VisionTaskKind::Search),
                |delay| panic!("must not sleep on huge Retry-After 999999s: {delay:?}"),
            );
            srv.join().unwrap();
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            assert!(res
                .abstention_reason
                .as_deref()
                .is_some_and(|r| r.contains("hosted_jev_retry_after_exceeds_timeout")));
            assert_eq!(rcpt.attempts, 1);
            assert_eq!(hits.load(Ordering::SeqCst), 1);
        }

        // P2 #6 & #8: Future HTTP-date Retry-After fails closed with
        // `hosted_jev_unsupported_retry_after` (never falls back to 250ms retry).
        {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let addr = listener.local_addr().unwrap();
            let hits = Arc::new(AtomicU32::new(0));
            let hits_srv = Arc::clone(&hits);
            let srv = thread::spawn(move || {
                if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(2)) {
                    hits_srv.fetch_add(1, Ordering::SeqCst);
                    let _ = read_http_request(&mut stream);
                    let body = r#"{"code":"rate_limited"}"#;
                    let resp = format!(
                        "HTTP/1.1 429 Too Many Requests\r\nRetry-After: Wed, 21 Oct 2099 07:28:00 GMT\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = stream.write_all(resp.as_bytes());
                    let _ = stream.flush();
                }
                // Wait > 250ms fallback window to verify no premature retry arrives.
                if accept_with_timeout(&listener, Duration::from_millis(350)).is_some() {
                    hits_srv.fetch_add(1, Ordering::SeqCst);
                }
            });
            let client = JevBridgeVisionClient {
                base_url: Some(format!("http://{addr}")),
                api_key: Some(secret.into()),
                timeout_ms: 2_000,
                max_retries: 2,
                ..JevBridgeVisionClient::default()
            };
            let (res, rcpt) = client.evaluate_hosted_http_with_sleeper(
                &make_sample_query(35, VisionTaskKind::Search),
                |delay| panic!("must not sleep on HTTP-date Retry-After: {delay:?}"),
            );
            srv.join().unwrap();
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            assert!(res
                .abstention_reason
                .as_deref()
                .is_some_and(|r| r.contains("hosted_jev_unsupported_retry_after")));
            assert_eq!(rcpt.attempts, 1);
            assert_eq!(hits.load(Ordering::SeqCst), 1);
        }
    }

    #[test]
    fn kill_switch_activated_during_retry_backoff_prevents_second_send() {
        let _env = KillSwitchEnvGuard::clear();
        let kill_path = unique_test_file("retry_kill");
        let _guard = TestTempFileGuard(kill_path.clone());

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let hits = Arc::new(AtomicU32::new(0));
        let hits_srv = Arc::clone(&hits);

        let srv = thread::spawn(move || {
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(3)) {
                hits_srv.fetch_add(1, Ordering::SeqCst);
                let _ = read_http_request(&mut stream);
                let body = r#"{"code":"rate_limited"}"#;
                let resp = format!(
                    "HTTP/1.1 429 Too Many Requests\r\nRetry-After: 0.25\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
                let _ = stream.flush();
            }
            if accept_with_timeout(&listener, Duration::from_millis(250)).is_some() {
                hits_srv.fetch_add(1, Ordering::SeqCst);
            }
        });

        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            api_key: Some("jev_kill_test_123".into()),
            kill_switch_file: Some(kill_path.clone()),
            timeout_ms: 2_000,
            max_retries: 2,
            ..JevBridgeVisionClient::default()
        };
        let sleep_calls = AtomicU32::new(0);
        let (res, rcpt) = client.evaluate_hosted_http_with_sleeper(
            &make_sample_query(41, VisionTaskKind::Search),
            |delay| {
                // Synchronized mid-backoff activation: runs strictly AFTER 429 was received and
                // BEFORE the pre-retry kill-switch recheck.
                assert_eq!(delay, Duration::from_millis(250));
                sleep_calls.fetch_add(1, Ordering::SeqCst);
                std::fs::write(&kill_path, b"1").unwrap();
            },
        );
        srv.join().unwrap();

        assert_eq!(sleep_calls.load(Ordering::SeqCst), 1);
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert_eq!(res.abstention_reason.as_deref(), Some("kill_switch_active"));
        assert_eq!(rcpt.attempts, 1);
        assert_eq!(hits.load(Ordering::SeqCst), 1);
    }

    #[test]
    fn empty_env_var_falls_through_to_key_file_and_oversized_body_rejected() {
        // P2 #9: Empty JEV_API_KEY falls through to JEV_API_KEY_FILE.
        {
            let _env = KillSwitchEnvGuard::clear();
            let key_file = unique_test_file("jev_key_file");
            std::fs::write(&key_file, "\u{feff}  jev_from_file_456 \n").unwrap();
            let _guard = TestTempFileGuard(key_file.clone());

            let prev_key = std::env::var("JEV_API_KEY").ok();
            let prev_file = std::env::var("JEV_API_KEY_FILE").ok();
            std::env::set_var("JEV_API_KEY", "   ");
            std::env::set_var("JEV_API_KEY_FILE", &key_file);

            let client = JevBridgeVisionClient::default();
            let resolved = client.resolve_api_key();

            match prev_key {
                Some(v) => std::env::set_var("JEV_API_KEY", v),
                None => std::env::remove_var("JEV_API_KEY"),
            }
            match prev_file {
                Some(v) => std::env::set_var("JEV_API_KEY_FILE", v),
                None => std::env::remove_var("JEV_API_KEY_FILE"),
            }

            assert_eq!(resolved.as_deref(), Some("jev_from_file_456"));
        }

        // P2 #10: read_bounded_body_exact and read_bounded_line reject limit+1 byte overflow.
        let payload = b"0123456789X";
        let err = read_bounded_body_exact(&payload[..], 10).unwrap_err();
        assert_eq!(err.kind(), std::io::ErrorKind::InvalidData);
        assert_eq!(read_bounded_body_exact(&payload[..10], 10).unwrap().len(), 10);

        let ipc_err = read_bounded_line(BufReader::new(&payload[..]), 10).unwrap_err();
        assert_eq!(ipc_err.kind(), std::io::ErrorKind::InvalidData);
        assert_eq!(
            read_bounded_line(BufReader::new(&payload[..10]), 10)
                .unwrap()
                .len(),
            10
        );

        // Pass-3 P2 #5: Oversized outbound request (> 32 MiB, e.g. 3840x2160 crop) fails closed
        // before PNG/base64 allocation with zero network attempts.
        assert_eq!(
            estimate_uncompressed_png_base64_len(3840, 2160),
            Some(44_243_144)
        );
        {
            let _env = KillSwitchEnvGuard::clear();
            let oversized_client = JevBridgeVisionClient {
                base_url: Some("http://127.0.0.1:9".into()),
                api_key: Some("jev_oversized_test_123".into()),
                timeout_ms: 1_000,
                max_retries: 0,
                ..JevBridgeVisionClient::default()
            };
            let mut big_query = make_sample_query(98, VisionTaskKind::Localize);
            big_query.crop.width = 3840;
            big_query.crop.height = 2160;
            big_query.crop.pixels_rgba = Vec::new();
            let (res, rcpt) = oversized_client.evaluate_with_receipt(&big_query);
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            assert_eq!(
                res.abstention_reason.as_deref(),
                Some("hosted_jev_request_too_large")
            );
            assert_eq!(rcpt.attempts, 0);
            assert_eq!(oversized_client.in_flight(), 0);
        }
    }

    #[test]
    fn hosted_http_rejects_post_serialization_oversized_body() {
        // Post-serialization 32 MiB body-size guard: small 2x2 crop passes the PNG/base64
        // preflight, while a large prompt (embedded 3x in Localize payload -> >33 MiB JSON)
        // must fail closed before sending with zero network attempts.
        let _env = KillSwitchEnvGuard::clear();
        let client = JevBridgeVisionClient {
            base_url: Some("http://127.0.0.1:9".into()),
            api_key: Some("jev_post_ser_oversized_123".into()),
            timeout_ms: 1_000,
            max_retries: 0,
            ..JevBridgeVisionClient::default()
        };
        let mut query = make_sample_query(99, VisionTaskKind::Localize);
        query.prompt = "a".repeat(11 * 1024 * 1024);
        let (res, rcpt) = client.evaluate_with_receipt(&query);
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert_eq!(
            res.abstention_reason.as_deref(),
            Some("hosted_jev_request_too_large")
        );
        assert_eq!(rcpt.attempts, 0);
        assert_eq!(client.in_flight(), 0);
    }

    #[test]
    fn hosted_http_fails_closed_on_5xx_malformed_bom_timeout_and_missing_key() {
        let _env = KillSwitchEnvGuard::clear();
        let secret = "jev_super_secret_do_not_leak_987654";

        // Missing API key fails closed
        let missing_key_client = JevBridgeVisionClient {
            base_url: Some("http://127.0.0.1:9".into()),
            api_key: Some("   ".into()),
            timeout_ms: 1_000,
            max_retries: 0,
            ..JevBridgeVisionClient::default()
        };
        let (missing_res, missing_rcpt) =
            missing_key_client.evaluate_with_receipt(&make_sample_query(1, VisionTaskKind::Search));
        assert_eq!(missing_res.status, VisionQueryStatus::Unavailable);
        assert_eq!(
            missing_res.abstention_reason.as_deref(),
            Some("missing_jev_api_key")
        );
        assert!(missing_rcpt.hosted && !missing_rcpt.simulated);

        // HTTP 500 fails closed without leaking body
        {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let addr = listener.local_addr().unwrap();
            let srv = thread::spawn(move || {
                if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                    let _ = read_http_request(&mut stream);
                    let body = "upstream error token=abc123 sk-live-secret-xyz";
                    let resp = format!(
                        "HTTP/1.1 500 Internal Server Error\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = stream.write_all(resp.as_bytes());
                }
            });
            let client = JevBridgeVisionClient {
                base_url: Some(format!("http://{addr}")),
                api_key: Some(secret.into()),
                timeout_ms: 2_000,
                max_retries: 0,
                ..JevBridgeVisionClient::default()
            };
            let (res, receipt) =
                client.evaluate_with_receipt(&make_sample_query(3, VisionTaskKind::Search));
            srv.join().unwrap();
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            let reason = res.abstention_reason.unwrap();
            assert_eq!(reason, "hosted_jev_http_error: http_500");
            assert_eq!(receipt.http_status, Some(500));
        }

        // Malformed JSON fails closed (restored alongside UTF-8 BOM coverage).
        {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let addr = listener.local_addr().unwrap();
            let srv = thread::spawn(move || {
                if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                    let _ = read_http_request(&mut stream);
                    let body = "{not valid json";
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = stream.write_all(resp.as_bytes());
                }
            });
            let client = JevBridgeVisionClient {
                base_url: Some(format!("http://{addr}")),
                api_key: Some(secret.into()),
                timeout_ms: 2_000,
                max_retries: 0,
                ..JevBridgeVisionClient::default()
            };
            let (res, receipt) =
                client.evaluate_with_receipt(&make_sample_query(39, VisionTaskKind::Classify));
            srv.join().unwrap();
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            assert_eq!(
                res.abstention_reason.as_deref(),
                Some("hosted_jev_invalid_json")
            );
            assert_eq!(receipt.http_status, Some(200));
        }

        // UTF-8 BOM fails closed
        {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let addr = listener.local_addr().unwrap();
            let srv = thread::spawn(move || {
                if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                    let _ = read_http_request(&mut stream);
                    let mut body = vec![0xEF, 0xBB, 0xBF];
                    body.extend_from_slice(br#"{"model":"jev-1.16.0","answers":{"target_present":0.9}}"#);
                    let header = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        body.len()
                    );
                    let _ = stream.write_all(header.as_bytes());
                    let _ = stream.write_all(&body);
                }
            });
            let client = JevBridgeVisionClient {
                base_url: Some(format!("http://{addr}")),
                api_key: Some(secret.into()),
                timeout_ms: 2_000,
                max_retries: 0,
                ..JevBridgeVisionClient::default()
            };
            let (res, _) =
                client.evaluate_with_receipt(&make_sample_query(4, VisionTaskKind::Classify));
            srv.join().unwrap();
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            assert_eq!(
                res.abstention_reason.as_deref(),
                Some("hosted_jev_invalid_json_utf8_bom")
            );
        }

        // Timeout fails closed
        {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let addr = listener.local_addr().unwrap();
            let srv = thread::spawn(move || {
                let _stream = accept_with_timeout(&listener, Duration::from_secs(5));
                thread::sleep(Duration::from_millis(500));
            });
            let client = JevBridgeVisionClient {
                base_url: Some(format!("http://{addr}")),
                api_key: Some(secret.into()),
                timeout_ms: 150,
                max_retries: 0,
                ..JevBridgeVisionClient::default()
            };
            let (res, receipt) =
                client.evaluate_with_receipt(&make_sample_query(5, VisionTaskKind::Search));
            srv.join().unwrap();
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            assert_eq!(res.abstention_reason.as_deref(), Some("hosted_jev_timeout"));
            assert!(receipt.hosted);
            assert_eq!(receipt.attempts, 1);
            assert_eq!(client.in_flight(), 0);
        }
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
    fn parse_bridge_json_result_handles_resolved_abstained_redacted_and_invalid() {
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
            "{\"found\":false,\"abstention_reason\":\"contact alice@example.com. token = Q9vd02LpXa token =\\nQ9vd02LpXe password=>Q9vd02LpXh auth=Q9vd02LpXi Bearer%20Q9vd02LpXb Bearer\\u00a0Q9vd02LpXf {\\\"api_key\\\":\\\"Q9vd02LpXc\\\"} Authorization%3ABearer%20Q9vd02LpXd\\nAuthorization\\n:Q9vd02LpXg\\nHTTP_AUTHORIZATION: Basic Q9vd02LpXj\"}",
        );
        assert_eq!(abstained.status, VisionQueryStatus::Abstained);
        let reason = abstained.abstention_reason.unwrap();
        for forbidden in [
            "alice@example.com",
            "Q9vd02LpXa",
            "Q9vd02LpXb",
            "Q9vd02LpXc",
            "Q9vd02LpXd",
            "Q9vd02LpXe",
            "Q9vd02LpXf",
            "Q9vd02LpXg",
            "Q9vd02LpXh",
            "Q9vd02LpXi",
            "Q9vd02LpXj",
        ] {
            assert!(
                !reason.contains(forbidden),
                "IPC abstention_reason leaked forbidden token: {forbidden} in `{reason}`"
            );
        }
        assert!(reason.contains("[REDACTED_EMAIL]."));
        assert!(reason.contains("token=[REDACTED]"));
        assert!(reason.contains("password=[REDACTED]"));
        assert!(reason.contains("auth=[REDACTED]"));
        assert!(reason.contains("Bearer [REDACTED]"));
        assert!(reason.contains("[REDACTED AUTH HEADER]"));

        // Pass-4 P1 + P2 #4: Composed credential values (API key prefix + suffix, extra_secrets
        // embedded inside assignment/Bearer values) are fully redacted on IPC diagnostics while
        // benign `author` fields remain intact and untruncated.
        let ipc_api_key = "jev_ipc_secret_key_777";
        let composed_json = format!(
            "{{\"found\":false,\"abstention_reason\":\"author=Alice {{\\\"author\\\":\\\"Alice\\\"}} token=sk-1234567890ab.Q9vd02LpXo password=pre:{ipc_api_key}:Q9vd02LpXp Bearer {ipc_api_key}.Q9vd02LpXq END\"}}"
        );
        let composed = parse_bridge_json_result_with_secrets(&query, &composed_json, &[ipc_api_key]);
        assert_eq!(composed.status, VisionQueryStatus::Abstained);
        let composed_reason = composed.abstention_reason.unwrap();
        for forbidden in [
            "Q9vd02LpXo",
            "Q9vd02LpXp",
            "Q9vd02LpXq",
            "sk-1234567890ab",
            ipc_api_key,
        ] {
            assert!(
                !composed_reason.contains(forbidden),
                "IPC composed abstention_reason leaked forbidden token: {forbidden} in `{composed_reason}`"
            );
        }
        assert!(composed_reason.contains("author=Alice"));
        assert!(composed_reason.contains(r#"{"author":"Alice"}"#));
        assert!(composed_reason.contains("token=[REDACTED]"));
        assert!(composed_reason.contains("password=[REDACTED]"));
        assert!(composed_reason.contains("Bearer [REDACTED]"));
        assert!(
            composed_reason.ends_with("END"),
            "IPC composed abstention_reason unexpectedly truncated: `{composed_reason}`"
        );

        // Pass-5/Pass-6 P1 #1 & #2: camelCase `authKey` (assignment + JSON) and composed colon
        // headers (`X-API-Key:`, `API-Key:`, `X-Auth-Token:`) are fully redacted without eating
        // adjacent benign `author` fields or truncating the diagnostic.
        let header_and_authkey_json = format!(
            "{{\"found\":false,\"abstention_reason\":\"authKey=Q9vd02LpXv {{\\\"authKey\\\":\\\"Q9vd02LpXw\\\"}} X-API-Key: sk-1234567890ab.Q9vd02LpXy X-API-Key: pre:{ipc_api_key}.Q9vd02LpXz API-Key: sk-1234567890ab.Q9vd02LpX1 X-Auth-Token: sk-1234567890ab.Q9vd02LpX2 author=Carol END\"}}"
        );
        let header_and_authkey =
            parse_bridge_json_result_with_secrets(&query, &header_and_authkey_json, &[ipc_api_key]);
        assert_eq!(header_and_authkey.status, VisionQueryStatus::Abstained);
        let header_reason = header_and_authkey.abstention_reason.unwrap();
        for forbidden in [
            "Q9vd02LpXv",
            "Q9vd02LpXw",
            "Q9vd02LpXy",
            "Q9vd02LpXz",
            "Q9vd02LpX1",
            "Q9vd02LpX2",
            "sk-1234567890ab",
            ipc_api_key,
        ] {
            assert!(
                !header_reason.contains(forbidden),
                "IPC header/authKey abstention_reason leaked forbidden token: {forbidden} in `{header_reason}`"
            );
        }
        assert!(header_reason.contains("authKey=[REDACTED]"));
        assert!(header_reason.contains(r#"{"authKey":"[REDACTED]"}"#));
        assert!(header_reason.contains("X-API-Key: [REDACTED]"));
        assert!(header_reason.contains("API-Key: [REDACTED]"));
        assert!(header_reason.contains("X-Auth-Token: [REDACTED]"));
        assert!(header_reason.contains("author=Carol"));
        assert!(
            header_reason.ends_with("END"),
            "IPC header/authKey abstention_reason unexpectedly truncated: `{header_reason}`"
        );

        // Pass-6 P1 #1: Residual camelCase credential names (`authCredential`, `authSignature`)
        // redacted in assignment and JSON while preserving benign `author`.
        let camel_cred_json = "{\"found\":false,\"abstention_reason\":\"author=Alice authCredential=Q9vd02LpX4 {\\\"authCredential\\\":\\\"Q9vd02LpX5\\\"} authSignature=Q9vd02LpX6 {\\\"authSignature\\\":\\\"Q9vd02LpX7\\\"} END\"}";
        let camel_cred =
            parse_bridge_json_result_with_secrets(&query, camel_cred_json, &[ipc_api_key]);
        assert_eq!(camel_cred.status, VisionQueryStatus::Abstained);
        let camel_reason = camel_cred.abstention_reason.unwrap();
        for forbidden in ["Q9vd02LpX4", "Q9vd02LpX5", "Q9vd02LpX6", "Q9vd02LpX7"] {
            assert!(
                !camel_reason.contains(forbidden),
                "IPC camelCase credential abstention_reason leaked forbidden token: {forbidden} in `{camel_reason}`"
            );
        }
        assert!(camel_reason.contains("author=Alice"));
        assert!(camel_reason.contains("authCredential=[REDACTED]"));
        assert!(camel_reason.contains(r#"{"authCredential":"[REDACTED]"}"#));
        assert!(camel_reason.contains("authSignature=[REDACTED]"));
        assert!(camel_reason.contains(r#"{"authSignature":"[REDACTED]"}"#));
        assert!(
            camel_reason.ends_with("END"),
            "IPC camelCase credential abstention_reason unexpectedly truncated: `{camel_reason}`"
        );

        // Pass-6 P1 #2 + P2 #3: Quoted credentials inside colon headers (`token="..."`,
        // `Bearer "..."`, `Basic "..."`) and composed `Proxy-Authorization:` values are fully
        // redacted while preserving adjacent same-line benign fields.
        let quoted_and_proxy_json = format!(
            "{{\"found\":false,\"abstention_reason\":\"X-API-Key: token=\\\"sk-1234567890ab.Q9vd02LpX8\\\" X-API-Key: Bearer \\\"sk-1234567890ab.Q9vd02LpX9\\\" X-API-Key: Basic \\\"pre:{ipc_api_key}.Q9vd02LpX0\\\" author=Bob Proxy-Authorization: Basic sk-1234567890ab.Q9vd02LpX3 author=Dave Proxy-Authorization: Basic pre:{ipc_api_key}.Q9vd02LpXa1 author=Erin END\"}}"
        );
        let quoted_and_proxy =
            parse_bridge_json_result_with_secrets(&query, &quoted_and_proxy_json, &[ipc_api_key]);
        assert_eq!(quoted_and_proxy.status, VisionQueryStatus::Abstained);
        let qp_reason = quoted_and_proxy.abstention_reason.unwrap();
        for forbidden in [
            "Q9vd02LpX8",
            "Q9vd02LpX9",
            "Q9vd02LpX0",
            "Q9vd02LpX3",
            "Q9vd02LpXa1",
            "sk-1234567890ab",
            ipc_api_key,
        ] {
            assert!(
                !qp_reason.contains(forbidden),
                "IPC quoted/proxy abstention_reason leaked forbidden token: {forbidden} in `{qp_reason}`"
            );
        }
        assert!(qp_reason.contains("X-API-Key: [REDACTED]"));
        assert!(qp_reason.contains("Proxy-Authorization: [REDACTED]"));
        assert!(qp_reason.contains("author=Bob"));
        assert!(qp_reason.contains("author=Dave"));
        assert!(qp_reason.contains("author=Erin"));
        assert!(
            qp_reason.ends_with("END"),
            "IPC quoted/proxy abstention_reason unexpectedly truncated: `{qp_reason}`"
        );

        // Pass-6 final P1 #1 + P2 #1: Unsupported `Proxy-Authorization` schemes (`Digest`,
        // `Negotiate`) fail closed to EOL while outer-quoted Base64-padded credentials preserve
        // subsequent quoted and unquoted benign fields.
        let padded_and_proxy_schemes_json = "{\"found\":false,\"abstention_reason\":\"\\\"X-API-Key: dXNlcjpwYXNz.Q9vd02LpXb3=\\\", \\\"author\\\": \\\"Frank\\\" author=Grace \\\"note\\\" \\\"Proxy-Authorization: Basic dXNlcjpwYXNz.Q9vd02LpXb4==\\\", \\\"author\\\": \\\"Heidi\\\"\\nProxy-Authorization: Digest username=\\\"alice\\\", response=\\\"Q9vd02LpXb1\\\"\\nauthor=Ivan\\nProxy-Authorization: Negotiate Q9vd02LpXb2\\nEND\"}";
        let padded_and_proxy = parse_bridge_json_result_with_secrets(
            &query,
            padded_and_proxy_schemes_json,
            &[ipc_api_key],
        );
        assert_eq!(padded_and_proxy.status, VisionQueryStatus::Abstained);
        let pps_reason = padded_and_proxy.abstention_reason.unwrap();
        for forbidden in ["Q9vd02LpXb1", "Q9vd02LpXb2", "Q9vd02LpXb3", "Q9vd02LpXb4"] {
            assert!(
                !pps_reason.contains(forbidden),
                "IPC padded/proxy-scheme abstention_reason leaked forbidden token: {forbidden} in `{pps_reason}`"
            );
        }
        assert!(pps_reason
            .contains(r#""X-API-Key: [REDACTED]", "author": "Frank" author=Grace "note""#));
        assert!(pps_reason.contains(r#""Proxy-Authorization: [REDACTED]", "author": "Heidi""#));
        assert!(pps_reason.contains("author=Ivan"));
        assert!(
            pps_reason.ends_with("END"),
            "IPC padded/proxy-scheme abstention_reason unexpectedly truncated: `{pps_reason}`"
        );

        // Pass-6 closure P1 #1: Preceding standalone inch mark (`24"`) must not flip quote
        // parity, while prefixed string literals (`f"{name}"`, `u8"hello"`) still open and close
        // normally so genuine quoted credential assignments inside colon headers are always redacted.
        let inch_mark_json = r#"{"found":false,"abstention_reason":"24\" monitor X-API-Key: token=\"sk-1234567890ab.Q9vd02LpXb5\" author=Jack X-API-Key: Bearer \"sk-1234567890ab.Q9vd02LpXb6\" author=Kate f\"{name}\" X-API-Key: token=\"sk-1234567890ab.Q9vd02LpXc1\" author=Omar u8\"hello\" X-API-Key: token=\"sk-1234567890ab.Q9vd02LpXc2\" author=Paul END"}"#;
        let inch_mark =
            parse_bridge_json_result_with_secrets(&query, inch_mark_json, &[ipc_api_key]);
        assert_eq!(inch_mark.status, VisionQueryStatus::Abstained);
        let inch_reason = inch_mark.abstention_reason.unwrap();
        for forbidden in [
            "Q9vd02LpXb5",
            "Q9vd02LpXb6",
            "Q9vd02LpXc1",
            "Q9vd02LpXc2",
            "sk-1234567890ab",
        ] {
            assert!(
                !inch_reason.contains(forbidden),
                "IPC inch-mark abstention_reason leaked forbidden token: {forbidden} in `{inch_reason}`"
            );
        }
        assert!(inch_reason.contains(
            r#"24" monitor X-API-Key: [REDACTED] author=Jack X-API-Key: [REDACTED] author=Kate f"{name}" X-API-Key: [REDACTED] author=Omar u8"hello" X-API-Key: [REDACTED] author=Paul"#
        ));
        assert!(
            inch_reason.ends_with("END"),
            "IPC inch-mark abstention_reason unexpectedly truncated: `{inch_reason}`"
        );

        // Pass-6 closure P2 #1: Trailing backslash immediately before LF or standalone CR must
        // not escape the line boundary into adjacent benign fields in either scanner.
        let trailing_bs_json = r#"{"found":false,"abstention_reason":"\"Proxy-Authorization: Negotiate Q9vd02LpXb7\\\nauthor=Liam\n\"Proxy-Authorization: Digest response=Q9vd02LpXb8\\\rauthor=Mona\nX-API-Key: \"sk-1234567890ab.Q9vd02LpXb9\\\nauthor=Noah \"note\"\nEND"}"#;
        let trailing_bs =
            parse_bridge_json_result_with_secrets(&query, trailing_bs_json, &[ipc_api_key]);
        assert_eq!(trailing_bs.status, VisionQueryStatus::Abstained);
        let bs_reason = trailing_bs.abstention_reason.unwrap();
        for forbidden in ["Q9vd02LpXb7", "Q9vd02LpXb8", "Q9vd02LpXb9", "sk-1234567890ab"] {
            assert!(
                !bs_reason.contains(forbidden),
                "IPC trailing-backslash abstention_reason leaked forbidden token: {forbidden} in `{bs_reason}`"
            );
        }
        assert!(bs_reason.contains("author=Liam"));
        assert!(bs_reason.contains("author=Mona"));
        assert!(bs_reason.contains(r#"author=Noah "note""#));
        assert!(
            bs_reason.ends_with("END"),
            "IPC trailing-backslash abstention_reason unexpectedly truncated: `{bs_reason}`"
        );

        // Cross-field unclosed `[REDACTED` boundary preservation + unquoted JSON composed canary.
        let boundary_json = format!(
            "{{\"found\":false,\"abstention_reason\":\"token=pre[REDACTED author=Bob password=\\\"{ipc_api_key} Q9vd02LpXr\\\" {{\\\"token\\\": pre:{ipc_api_key}:Q9vd02LpXs, \\\"secret\\\": {ipc_api_key}.Q9vd02LpXt}} END\"}}"
        );
        let boundary =
            parse_bridge_json_result_with_secrets(&query, &boundary_json, &[ipc_api_key]);
        assert_eq!(boundary.status, VisionQueryStatus::Abstained);
        let boundary_reason = boundary.abstention_reason.unwrap();
        for forbidden in ["Q9vd02LpXr", "Q9vd02LpXs", "Q9vd02LpXt", ipc_api_key] {
            assert!(
                !boundary_reason.contains(forbidden),
                "IPC boundary abstention_reason leaked forbidden token: {forbidden} in `{boundary_reason}`"
            );
        }
        assert!(boundary_reason.contains("token=[REDACTED]"));
        assert!(boundary_reason.contains("author=Bob"));
        assert!(boundary_reason.contains(r#"password="[REDACTED]""#));
        assert!(boundary_reason.contains(r#"{"token": "[REDACTED]", "secret": "[REDACTED]"}"#));
        assert!(
            boundary_reason.ends_with("END"),
            "IPC boundary abstention_reason unexpectedly truncated: `{boundary_reason}`"
        );

        let invalid = parse_bridge_json_result(&query, "not json");
        assert_eq!(invalid.status, VisionQueryStatus::Unavailable);
    }
}
