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

const MAX_RESPONSE_BODY_BYTES: usize = 16 * 1024 * 1024;
const MAX_ERROR_BODY_BYTES: usize = 4096;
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
                            match parse_retry_after_header(Some(raw_ra)) {
                                Some(delay) if delay <= timeout => delay,
                                Some(_) => {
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
                                None => Duration::from_millis(
                                    (250u64 << (attempts - 1).min(4)).min(4_000),
                                ),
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
                            thread::sleep(backoff);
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
                            thread::sleep(backoff);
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
            Err(e)
                if e.kind() == std::io::ErrorKind::TimedOut
                    || e.kind() == std::io::ErrorKind::WouldBlock =>
            {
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

fn extract_host_from_host_port(host_port: &str) -> Option<&str> {
    if host_port.starts_with('[') {
        let end = host_port.find(']')?;
        Some(&host_port[..=end])
    } else {
        match host_port.rsplit_once(':') {
            Some((h, port)) if !port.is_empty() && port.chars().all(|c| c.is_ascii_digit()) => {
                Some(h)
            }
            _ => Some(host_port),
        }
    }
}

/// Normalizes a base URL to `scheme://host[:port]/v1/systemone`, stripping any
/// userinfo, query string, fragment, and arbitrary path segments. Plaintext
/// `http://` is permitted ONLY for loopback hosts.
fn normalize_hosted_endpoint(base_url: &str) -> Result<String, String> {
    let trimmed = base_url.trim();
    if trimmed.is_empty() {
        return Err("empty_base_url".into());
    }
    let (scheme, rest) = if let Some((s, r)) = trimmed.split_once("://") {
        let lower = s.to_ascii_lowercase();
        if lower != "http" && lower != "https" {
            return Err(format!("unsupported_scheme:{lower}"));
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
    if host_port.is_empty() {
        return Err("missing_host".into());
    }

    let host = extract_host_from_host_port(host_port).ok_or_else(|| "invalid_host".to_string())?;
    if host.is_empty() {
        return Err("missing_host".into());
    }
    if scheme == "http" && !is_loopback_host(host) {
        return Err("plaintext_http_non_loopback_forbidden".into());
    }

    Ok(format!("{scheme}://{host_port}/v1/systemone"))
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

fn parse_retry_after_header(raw: Option<&str>) -> Option<Duration> {
    let s = raw?.trim();
    let secs: f64 = s.parse().ok()?;
    if secs.is_finite() && secs >= 0.0 {
        Some(Duration::from_secs_f64(secs.min(86_400.0)))
    } else {
        None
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

fn is_safe_error_code_ident(s: &str) -> bool {
    if s.is_empty() || s.len() > 48 {
        return false;
    }
    let lower = s.to_ascii_lowercase();
    if lower.starts_with("sk-")
        || lower.starts_with("jev_")
        || lower.starts_with("ts_")
        || lower.starts_with("ghp_")
        || lower.starts_with("gho_")
        || lower.starts_with("eyj")
        || lower.contains("bearer")
        || lower.contains("secret")
        || lower.contains("token")
    {
        return false;
    }
    s.bytes()
        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
}

/// Extracts ONLY an allowlisted short error code identifier from a JSON error
/// response body; suppresses arbitrary/free-form error text so structured
/// secrets (e.g. `{"authorization":"Bearer ...","api_key":"..."}`) can never escape.
fn extract_allowlisted_error_code(err_body: &[u8]) -> Option<String> {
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
    let trimmed = candidate.trim();
    is_safe_error_code_ident(trimmed).then(|| trimmed.to_string())
}

/// Scrubs PII, secrets, cookies, JWTs, API keys, emails, and local user paths
/// from outbound text before sending to hosted Jev (matching
/// `fractalpus/jev_cells/cache_keys.py:scrub_egress_text`).
fn scrub_egress_text(raw: &str, extra_secrets: &[&str]) -> String {
    if raw.is_empty() {
        return String::new();
    }
    let mut text = raw.to_string();
    for secret in extra_secrets {
        let s = secret.trim();
        if !s.is_empty() {
            text = text.replace(s, "[REDACTED]");
        }
    }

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

    // Line-level Authorization / Cookie header scrubbing.
    let mut line_scrubbed = Vec::new();
    for line in text.split('\n') {
        let lower = line.to_ascii_lowercase();
        if lower.trim_start().starts_with("authorization:") {
            line_scrubbed.push("[REDACTED AUTH HEADER]".to_string());
        } else if lower.trim_start().starts_with("cookie:")
            || lower.trim_start().starts_with("set-cookie:")
        {
            line_scrubbed.push("[REDACTED_COOKIE]".to_string());
        } else {
            line_scrubbed.push(scrub_egress_line_tokens(line));
        }
    }
    line_scrubbed.join("\n")
}

fn scrub_egress_line_tokens(line: &str) -> String {
    let mut out = String::with_capacity(line.len());
    let mut skip_next_bearer = false;
    let mut i = 0usize;
    let bytes = line.as_bytes();
    while i < bytes.len() {
        if bytes[i].is_ascii_whitespace() {
            let start = i;
            while i < bytes.len() && bytes[i].is_ascii_whitespace() {
                i += 1;
            }
            out.push_str(&line[start..i]);
            continue;
        }
        let start = i;
        while i < bytes.len() && !bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        let token = &line[start..i];
        if skip_next_bearer {
            out.push_str("[REDACTED]");
            skip_next_bearer = false;
            continue;
        }
        let trimmed = token.trim_matches(|c: char| matches!(c, '"' | '\'' | ',' | ';' | '(' | ')' | '[' | ']'));
        if trimmed.eq_ignore_ascii_case("bearer") {
            out.push_str("Bearer");
            skip_next_bearer = true;
            continue;
        }
        if is_jwt_token(trimmed) {
            out.push_str("[REDACTED_JWT]");
            continue;
        }
        if is_api_key_token(trimmed) {
            out.push_str("[REDACTED]");
            continue;
        }
        if looks_like_email(trimmed) {
            out.push_str("[REDACTED_EMAIL]");
            continue;
        }
        if let Some(eq_pos) = token.find('=') {
            let key = &token[..eq_pos];
            let upper = key.to_ascii_uppercase();
            if upper.contains("KEY")
                || upper.contains("TOKEN")
                || upper.contains("SECRET")
                || upper.contains("PASS")
                || upper.contains("AUTH")
            {
                out.push_str(key);
                out.push_str("=[REDACTED]");
                continue;
            }
        }
        if let Some(scrubbed_path) = scrub_user_path_token(token) {
            out.push_str(&scrubbed_path);
            continue;
        }
        out.push_str(token);
    }
    out
}

fn is_jwt_token(tok: &str) -> bool {
    let mut parts = tok.split('.');
    let (Some(p1), Some(p2), Some(p3), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return false;
    };
    p1.starts_with("eyJ") && p2.starts_with("eyJ") && p1.len() >= 8 && p2.len() >= 8 && p3.len() >= 8
}

fn is_api_key_token(tok: &str) -> bool {
    tok.starts_with("sk-")
        || tok.starts_with("jev_")
        || tok.starts_with("ts_")
        || tok.starts_with("ghp_")
        || tok.starts_with("gho_")
        || tok.starts_with("github_pat_")
        || tok.starts_with("AIza")
        || tok.starts_with("AKIA")
        || tok.starts_with("xoxb-")
        || tok.starts_with("xoxp-")
        || tok.starts_with("xoxa-")
        || tok.starts_with("xoxr-")
        || tok.starts_with("xoxs-")
}

fn looks_like_email(tok: &str) -> bool {
    let Some((local, domain)) = tok.split_once('@') else {
        return false;
    };
    !local.is_empty()
        && !domain.is_empty()
        && domain.contains('.')
        && !domain.starts_with('.')
        && !domain.ends_with('.')
        && !tok.contains("://")
}

fn scrub_user_path_token(tok: &str) -> Option<String> {
    let lower = tok.to_ascii_lowercase();
    for marker in ["\\users\\", "/users/", "/home/"] {
        if let Some(pos) = lower.find(marker) {
            let after_marker = pos + marker.len();
            let rest = &tok[after_marker..];
            let end_rel = rest
                .find(['\\', '/'])
                .unwrap_or(rest.len());
            if end_rel > 0 {
                let mut rebuilt = String::with_capacity(tok.len());
                rebuilt.push_str(&tok[..after_marker]);
                rebuilt.push_str("<user>");
                rebuilt.push_str(&rest[end_rel..]);
                return Some(rebuilt);
            }
        }
    }
    None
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
        for key in ["noul", "score", "probability"] {
            if let Some(v) = obj.get(key) {
                let f = v.as_f64()?;
                return (f.is_finite() && (0.0..=1.0).contains(&f)).then_some(f);
            }
        }
    }
    None
}

fn parse_optional_strict_confidence(
    box_obj: &serde_json::Map<String, Value>,
    parent_node: Option<&Value>,
) -> Result<Option<f64>, &'static str> {
    let raw = box_obj
        .get("confidence")
        .or_else(|| parent_node.and_then(|n| n.get("confidence")));
    match raw {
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
    if top > bottom || left > right {
        return None;
    }

    let cw = crop_rect.width as f64;
    let ch = crop_rect.height as f64;
    let x0 = (left * cw).round() as u32;
    let y0 = (top * ch).round() as u32;
    let x1 = ((right * cw).round() as u32)
        .max(x0.saturating_add(1))
        .min(crop_rect.width);
    let y1 = ((bottom * ch).round() as u32)
        .max(y0.saturating_add(1))
        .min(crop_rect.height);

    Some(Rect {
        x: crop_rect
            .x
            .saturating_add(x0.min(crop_rect.width.saturating_sub(1))),
        y: crop_rect
            .y
            .saturating_add(y0.min(crop_rect.height.saturating_sub(1))),
        width: x1.saturating_sub(x0).max(1),
        height: y1.saturating_sub(y0).max(1),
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
        let conf = parse_optional_strict_confidence(node_obj, None)?;
        let label = node_obj
            .get("label")
            .and_then(Value::as_str)
            .map(str::to_string);
        return Ok(Some((rect, conf, label)));
    }

    // Case 2: nested `{ "box": { ... }, "confidence"?: ..., "label"?: ... }`
    if let Some(inner) = node_obj.get("box") {
        if inner.is_null() {
            return Ok(None);
        }
        let inner_map = inner.as_object().ok_or("hosted_jev_invalid_box_answer")?;
        let rect = project_normalized_box_to_rect(inner_map, crop_rect)
            .ok_or("hosted_jev_invalid_box_coords")?;
        let conf = parse_optional_strict_confidence(inner_map, Some(raw_box_node))?;
        let label = inner_map
            .get("label")
            .and_then(Value::as_str)
            .or_else(|| node_obj.get("label").and_then(Value::as_str))
            .map(str::to_string);
        return Ok(Some((rect, conf, label)));
    }

    // Case 3: array `{ "boxes": [ { ... }, ... ] }` — validate all candidates and pick highest confidence.
    if let Some(boxes_val) = node_obj.get("boxes") {
        let boxes = boxes_val
            .as_array()
            .ok_or("hosted_jev_invalid_box_answer")?;
        if boxes.is_empty() {
            return Ok(None);
        }
        let mut best: Option<(Rect, Option<f64>, Option<String>)> = None;
        for item in boxes {
            let item_map = item.as_object().ok_or("hosted_jev_invalid_box_answer")?;
            let box_map = if let Some(nested) = item_map.get("box") {
                nested.as_object().ok_or("hosted_jev_invalid_box_answer")?
            } else {
                item_map
            };
            let rect = project_normalized_box_to_rect(box_map, crop_rect)
                .ok_or("hosted_jev_invalid_box_coords")?;
            let conf = parse_optional_strict_confidence(box_map, Some(item))
                .or_else(|e| Err(e))?;
            let label = box_map
                .get("label")
                .and_then(Value::as_str)
                .or_else(|| item_map.get("label").and_then(Value::as_str))
                .or_else(|| node_obj.get("label").and_then(Value::as_str))
                .map(str::to_string);

            let replace = match &best {
                None => true,
                Some((_, best_conf, _)) => conf.unwrap_or(-1.0) > best_conf.unwrap_or(-1.0),
            };
            if replace {
                best = Some((rect, conf, label));
            }
        }
        return Ok(best);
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
        .map(|s| redact_diagnostic(s, &[]))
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
        let _env = ENV_LOCK.lock().unwrap();
        let kill_path = unique_test_file("kill_flag");
        std::fs::write(&kill_path, b"1").unwrap();
        let _guard = TestTempFileGuard(kill_path.clone());

        let client = JevBridgeVisionClient {
            kill_switch_file: Some(kill_path),
            ..JevBridgeVisionClient::default()
        };
        let query = make_sample_query(99, VisionTaskKind::Search);
        let res = client.evaluate(&query);
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert_eq!(res.abstention_reason.as_deref(), Some("kill_switch_active"));
    }

    #[test]
    fn hosted_http_request_framing_auth_scrubbing_response_parsing_and_receipt() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let captured = Arc::new(Mutex::new(None::<(String, Vec<(String, String)>, Value)>));
        let captured_srv = Arc::clone(&captured);

        let server = thread::spawn(move || {
            let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) else {
                return;
            };
            let (req_line, headers, body) = read_http_request(&mut stream);
            let parsed_body: Value = serde_json::from_slice(&body).unwrap();
            *captured_srv.lock().unwrap() = Some((req_line, headers, parsed_body));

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

        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            model: "jev-1.16.0".into(),
            api_key: Some("jev_test_secret_token_999".into()),
            timeout_ms: 5_000,
            max_retries: 0,
            transport: VisionBridgeTransport::HostedHttp,
            ..JevBridgeVisionClient::default()
        };

        let mut query = make_sample_query(7, VisionTaskKind::Localize);
        // P1 #5: Verify PII/secrets in prompt are scrubbed before outbound egress.
        let synthetic_win_path = format!("{drive}:\\{dir}\\{name}\\docs", drive = "C", dir = "Users", name = "alice");
        query.prompt = format!("click button for alice@example.com with Bearer secretTok123 and {synthetic_win_path}");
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

        let (req_line, headers, body_json) = captured.lock().unwrap().take().unwrap();
        assert_eq!(req_line, "POST /v1/systemone HTTP/1.1");
        assert!(headers
            .iter()
            .any(|(k, v)| k == "authorization" && v == "Bearer jev_test_secret_token_999"));
        assert!(headers
            .iter()
            .any(|(k, v)| k == "content-type" && v == "application/json"));
        assert_eq!(body_json["model"], "jev-1.16.0");
        let sent_prompt = body_json["state"]["prompt"].as_str().unwrap();
        assert!(!sent_prompt.contains("alice@example.com"));
        assert!(!sent_prompt.contains("secretTok123"));
        assert!(!sent_prompt.contains("\\alice\\"));
        assert!(sent_prompt.contains("[REDACTED_EMAIL]"));
        assert!(sent_prompt.contains("Bearer [REDACTED]"));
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
    fn hosted_http_rejects_response_bypass_invalid_confidence_and_supports_box_list() {
        let query = make_sample_query(21, VisionTaskKind::Localize);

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

        // P1 #2: Missing target_present fails closed even when target_box is valid.
        let (no_pres_res, _) = parse_hosted_jev_json_result(
            &query,
            r#"{"model":"jev-1.16.0","answers":{"target_box":{"top":0.1,"bottom":0.5,"left":0.1,"right":0.5,"confidence":0.95}}}"#,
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
    }

    #[test]
    fn debug_and_endpoint_normalization_strip_creds_paths_and_block_remote_http() {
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
    }

    #[test]
    fn hosted_http_blocks_redirects_suppresses_structured_error_secrets_and_enforces_retry_after() {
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

        // P1 #4: Structured JSON error with arbitrary secrets suppresses body completely.
        {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let addr = listener.local_addr().unwrap();
            let srv = thread::spawn(move || {
                if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                    let _ = read_http_request(&mut stream);
                    let body = r#"{"authorization":"Bearer opaqueOtherToken","api_key":"otherSecretVal","message":"leaked"}"#;
                    let resp = format!(
                        "HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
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
                client.evaluate_with_receipt(&make_sample_query(32, VisionTaskKind::Search));
            srv.join().unwrap();
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            let reason = res.abstention_reason.unwrap();
            assert_eq!(reason, "hosted_jev_auth_failed: http_401");
            assert!(!reason.contains("opaqueOtherToken"));
            assert!(!reason.contains("otherSecretVal"));
            assert_eq!(rcpt.http_status, Some(401));
        }

        // P2 #8: Retry-After exceeding timeout fails closed instead of retrying prematurely.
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
                }
            });
            let client = JevBridgeVisionClient {
                base_url: Some(format!("http://{addr}")),
                api_key: Some(secret.into()),
                timeout_ms: 1_000,
                max_retries: 2,
                ..JevBridgeVisionClient::default()
            };
            let (res, rcpt) =
                client.evaluate_with_receipt(&make_sample_query(33, VisionTaskKind::Search));
            srv.join().unwrap();
            assert_eq!(res.status, VisionQueryStatus::Unavailable);
            assert!(res
                .abstention_reason
                .as_deref()
                .is_some_and(|r| r.contains("hosted_jev_retry_after_exceeds_timeout")));
            assert_eq!(rcpt.attempts, 1);
            assert_eq!(hits.load(Ordering::SeqCst), 1);
        }
    }

    #[test]
    fn kill_switch_activated_during_retry_backoff_prevents_second_send() {
        let _env = ENV_LOCK.lock().unwrap();
        let kill_path = unique_test_file("retry_kill");
        let _guard = TestTempFileGuard(kill_path.clone());
        let kill_path_srv = kill_path.clone();

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let hits = Arc::new(AtomicU32::new(0));
        let hits_srv = Arc::clone(&hits);

        let srv = thread::spawn(move || {
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(3)) {
                hits_srv.fetch_add(1, Ordering::SeqCst);
                let _ = read_http_request(&mut stream);
                // Activate kill switch before client wakes up from Retry-After backoff.
                let _ = std::fs::write(&kill_path_srv, b"1");
                let body = r#"{"code":"rate_limited"}"#;
                let resp = format!(
                    "HTTP/1.1 429 Too Many Requests\r\nRetry-After: 0.1\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
            }
            if accept_with_timeout(&listener, Duration::from_millis(300)).is_some() {
                hits_srv.fetch_add(1, Ordering::SeqCst);
            }
        });

        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            api_key: Some("jev_kill_test_123".into()),
            kill_switch_file: Some(kill_path),
            timeout_ms: 2_000,
            max_retries: 2,
            ..JevBridgeVisionClient::default()
        };
        let (res, rcpt) =
            client.evaluate_with_receipt(&make_sample_query(41, VisionTaskKind::Search));
        srv.join().unwrap();

        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert_eq!(res.abstention_reason.as_deref(), Some("kill_switch_active"));
        assert_eq!(rcpt.attempts, 1);
        assert_eq!(hits.load(Ordering::SeqCst), 1);
    }

    #[test]
    fn empty_env_var_falls_through_to_key_file_and_oversized_body_rejected() {
        // P2 #9: Empty JEV_API_KEY falls through to JEV_API_KEY_FILE.
        {
            let _env = ENV_LOCK.lock().unwrap();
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

        // P2 #10: read_bounded_body_exact rejects limit+1 byte overflow.
        let payload = b"0123456789X";
        let err = read_bounded_body_exact(&payload[..], 10).unwrap_err();
        assert_eq!(err.kind(), std::io::ErrorKind::InvalidData);
        assert_eq!(read_bounded_body_exact(&payload[..10], 10).unwrap().len(), 10);
    }

    #[test]
    fn hosted_http_fails_closed_on_5xx_malformed_bom_timeout_and_missing_key() {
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
            r#"{"found":false,"abstention_reason":"not_visible Bearer bridgeSecretTok"}"#,
        );
        assert_eq!(abstained.status, VisionQueryStatus::Abstained);
        let reason = abstained.abstention_reason.unwrap();
        assert!(!reason.contains("bridgeSecretTok"));
        assert!(reason.contains("Bearer [REDACTED]"));

        let invalid = parse_bridge_json_result(&query, "not json");
        assert_eq!(invalid.status, VisionQueryStatus::Unavailable);
    }
}
