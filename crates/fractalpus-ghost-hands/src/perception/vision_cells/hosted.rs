//! Hosted Jev request encoding, bounded HTTP exchange, and retry policy.

use std::io::Read;
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use super::redaction::{redact_diagnostic, scrub_egress_text};
use super::responses::parse_hosted_jev_json_result;
use super::{JevBridgeVisionClient, VisionQuery, VisionReceipt, VisionResult, VisionTaskKind};

const MAX_REQUEST_BODY_BYTES: usize = 32 * 1024 * 1024;
const MAX_RESPONSE_BODY_BYTES: usize = 16 * 1024 * 1024;
const MAX_ERROR_BODY_BYTES: usize = 4096;

impl JevBridgeVisionClient {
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

    pub(super) fn evaluate_hosted_http(
        &self,
        query: &VisionQuery,
    ) -> (VisionResult, VisionReceipt) {
        self.evaluate_hosted_http_with_sleeper(query, thread::sleep)
    }

    pub(super) fn evaluate_hosted_http_with_sleeper(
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

        let png_bytes =
            match encode_rgba_png(query.crop.width, query.crop.height, &query.crop.pixels_rgba) {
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

                    let raw_body = match read_bounded_body_exact(
                        resp.into_reader(),
                        MAX_RESPONSE_BODY_BYTES,
                    ) {
                        Ok(bytes) => bytes,
                        Err(e) if e.kind() == std::io::ErrorKind::InvalidData => {
                            return (
                                Self::unavailable(query.query_id, "hosted_jev_response_too_large"),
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
}

pub(super) fn read_bounded_body_exact(
    mut reader: impl Read,
    max_bytes: usize,
) -> std::io::Result<Vec<u8>> {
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

pub(super) fn estimate_uncompressed_png_base64_len(width: u32, height: u32) -> Option<usize> {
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

pub(super) fn encode_rgba_png(
    width: u32,
    height: u32,
    pixels_rgba: &[u8],
) -> Result<Vec<u8>, &'static str> {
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
