//! Daemon-global JSON-RPC handlers for the temporal A/V ring buffer and clip export.

use std::path::PathBuf;
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

use fractalpus_ghost_hands::perception::fast_path::decode_base64;
use fractalpus_ghost_hands::platform::{
    AudioChunkEntry, TemporalAvRingBuffer, TemporalAvRingConfig, VideoFrameEntry,
};
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_ghost_hands::platform::{
    ProcessLoopbackConfig, WasapiAudioRingBuffer, WasapiProcessLoopbackRecorder,
};
use serde_json::{json, Value};

#[cfg(all(windows, feature = "windows_live"))]
use std::sync::Arc;

struct TemporalRingRpcManager {
    ring: TemporalAvRingBuffer,
    sample_rate_hz: u32,
    channels: u16,
    active_pid: Option<u32>,
    #[cfg(all(windows, feature = "windows_live"))]
    audio_ring: Option<Arc<WasapiAudioRingBuffer>>,
    #[cfg(all(windows, feature = "windows_live"))]
    recorder: Option<WasapiProcessLoopbackRecorder>,
}

impl TemporalRingRpcManager {
    fn new() -> Self {
        let cfg = TemporalAvRingConfig::default();
        let sample_rate_hz = cfg.sample_rate_hz;
        let channels = cfg.channels;
        Self {
            ring: TemporalAvRingBuffer::new(cfg),
            sample_rate_hz,
            channels,
            active_pid: None,
            #[cfg(all(windows, feature = "windows_live"))]
            audio_ring: None,
            #[cfg(all(windows, feature = "windows_live"))]
            recorder: None,
        }
    }

    fn recorder_running(&self) -> bool {
        #[cfg(all(windows, feature = "windows_live"))]
        {
            self.recorder.is_some()
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            false
        }
    }

    fn stop_recorder(&mut self) {
        #[cfg(all(windows, feature = "windows_live"))]
        {
            if let Some(mut rec) = self.recorder.take() {
                rec.stop();
            }
        }
        self.active_pid = None;
    }

    fn status_json(&self) -> Value {
        let stats = self.ring.stats();
        json!({
            "video_frames": stats.video_frames,
            "audio_chunks": stats.audio_chunks,
            "ram_bytes": stats.ram_bytes,
            "max_ram_bytes": stats.max_ram_bytes,
            "window_seconds": stats.window_seconds,
            "active_pid": self.active_pid,
            "recorder_running": self.recorder_running(),
        })
    }

    #[cfg(all(windows, feature = "windows_live"))]
    fn drain_recorder_audio_into_ring(&mut self) {
        if let Some(audio_ring) = &self.audio_ring {
            let samples = audio_ring.drain_all_interleaved();
            if !samples.is_empty() {
                let now_us = SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .map(|d| d.as_micros() as u64)
                    .unwrap_or(0);
                self.ring.push_audio_chunk(AudioChunkEntry {
                    timestamp_us: now_us,
                    sample_rate_hz: self.sample_rate_hz,
                    channels: self.channels,
                    samples,
                });
            }
        }
    }

    #[cfg(not(all(windows, feature = "windows_live")))]
    fn drain_recorder_audio_into_ring(&mut self) {}
}

static TEMPORAL_RING_MANAGER: OnceLock<Mutex<TemporalRingRpcManager>> = OnceLock::new();

fn manager() -> &'static Mutex<TemporalRingRpcManager> {
    TEMPORAL_RING_MANAGER.get_or_init(|| Mutex::new(TemporalRingRpcManager::new()))
}

pub fn handle_temporal_ring_op(op: &str, params: &Value) -> Option<Result<Value, String>> {
    match op {
        "temporal_ring_start" => Some(handle_start(params)),
        "temporal_ring_stop" => Some(handle_stop(params)),
        "temporal_ring_status" => Some(handle_status()),
        "temporal_ring_push_frame" => Some(handle_push_frame(params)),
        "temporal_ring_push_audio" => Some(handle_push_audio(params)),
        "capture_clip" => Some(handle_capture_clip(params)),
        _ => None,
    }
}

fn handle_start(params: &Value) -> Result<Value, String> {
    let window_seconds = params
        .get("window_seconds")
        .and_then(|v| v.as_f64())
        .unwrap_or(30.0);
    if !window_seconds.is_finite() || window_seconds <= 0.0 {
        return Err("bad_args:invalid_window_seconds".to_string());
    }

    let max_ram_bytes = match params.get("max_ram_bytes") {
        None | Some(Value::Null) => 512 * 1024 * 1024usize,
        Some(v) => v
            .as_u64()
            .and_then(|n| usize::try_from(n).ok())
            .filter(|&n| n > 0)
            .ok_or_else(|| "bad_args:invalid_max_ram_bytes".to_string())?,
    };

    let sample_rate_hz = match params.get("sample_rate_hz") {
        None | Some(Value::Null) => 48_000u32,
        Some(v) => v
            .as_u64()
            .and_then(|n| u32::try_from(n).ok())
            .filter(|&n| n > 0)
            .ok_or_else(|| "bad_args:invalid_sample_rate_hz".to_string())?,
    };

    let channels = match params.get("channels") {
        None | Some(Value::Null) => 2u16,
        Some(v) => v
            .as_u64()
            .and_then(|n| u16::try_from(n).ok())
            .filter(|&n| n > 0 && n <= 8)
            .ok_or_else(|| "bad_args:invalid_channels".to_string())?,
    };

    let pid = match params.get("pid") {
        None | Some(Value::Null) => None,
        Some(v) => Some(
            v.as_u64()
                .and_then(|n| u32::try_from(n).ok())
                .filter(|&n| n > 0)
                .ok_or_else(|| "bad_args:invalid_pid".to_string())?,
        ),
    };

    let mut mgr = manager().lock().unwrap_or_else(|p| p.into_inner());
    mgr.stop_recorder();
    mgr.ring = TemporalAvRingBuffer::new(TemporalAvRingConfig {
        window_seconds,
        max_ram_bytes,
        sample_rate_hz,
        channels,
    });
    mgr.sample_rate_hz = sample_rate_hz;
    mgr.channels = channels;

    if let Some(target_pid) = pid {
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let audio_ring = Arc::new(WasapiAudioRingBuffer::new(
                max_ram_bytes.min(32 * 1024 * 1024),
                window_seconds,
                sample_rate_hz,
                channels,
            ));
            let mut loopback_cfg = ProcessLoopbackConfig::for_pid(target_pid);
            loopback_cfg.sample_rate_hz = sample_rate_hz;
            loopback_cfg.channels = channels;
            let recorder =
                WasapiProcessLoopbackRecorder::start(loopback_cfg, Arc::clone(&audio_ring))
                    .map_err(|e| format!("wasapi_start_failed:{e}"))?;
            mgr.audio_ring = Some(audio_ring);
            mgr.recorder = Some(recorder);
            mgr.active_pid = Some(target_pid);
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            mgr.active_pid = Some(target_pid);
        }
    } else {
        #[cfg(all(windows, feature = "windows_live"))]
        {
            mgr.audio_ring = None;
        }
        mgr.active_pid = None;
    }

    Ok(mgr.status_json())
}

fn handle_stop(params: &Value) -> Result<Value, String> {
    let clear = params
        .get("clear")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);

    let mut mgr = manager().lock().unwrap_or_else(|p| p.into_inner());
    mgr.stop_recorder();
    if clear {
        mgr.ring.clear();
        #[cfg(all(windows, feature = "windows_live"))]
        {
            mgr.audio_ring = None;
        }
    }
    Ok(mgr.status_json())
}

fn handle_status() -> Result<Value, String> {
    let mgr = manager().lock().unwrap_or_else(|p| p.into_inner());
    Ok(mgr.status_json())
}

fn handle_push_frame(params: &Value) -> Result<Value, String> {
    let timestamp_us = params
        .get("timestamp_us")
        .and_then(|v| v.as_u64())
        .ok_or_else(|| "bad_args:missing_timestamp_us".to_string())?;
    let width = params
        .get("width")
        .and_then(|v| v.as_u64())
        .and_then(|n| u32::try_from(n).ok())
        .filter(|&w| w > 0)
        .ok_or_else(|| "bad_args:missing_or_invalid_width".to_string())?;
    let height = params
        .get("height")
        .and_then(|v| v.as_u64())
        .and_then(|n| u32::try_from(n).ok())
        .filter(|&h| h > 0)
        .ok_or_else(|| "bad_args:missing_or_invalid_height".to_string())?;
    let is_keyframe = params
        .get("is_keyframe")
        .and_then(|v| v.as_bool())
        .unwrap_or(true);

    let expected_len = (width as usize)
        .checked_mul(height as usize)
        .and_then(|px| px.checked_mul(4))
        .ok_or_else(|| "bad_args:dimensions_overflow".to_string())?;

    let bgra = if let Some(b64) = params.get("bgra_b64").and_then(|v| v.as_str()) {
        let bytes = decode_base64(b64).map_err(|e| format!("bad_args:{e}"))?;
        if bytes.len() != expected_len {
            return Err(format!(
                "bad_args:bgra_len_mismatch:expected_{expected_len}_got_{}",
                bytes.len()
            ));
        }
        bytes
    } else if let Some(arr) = params.get("fill_rgb").and_then(|v| v.as_array()) {
        if arr.len() != 3 {
            return Err("bad_args:fill_rgb_requires_3_elements".to_string());
        }
        let r = arr[0]
            .as_u64()
            .and_then(|n| u8::try_from(n).ok())
            .ok_or_else(|| "bad_args:invalid_fill_rgb".to_string())?;
        let g = arr[1]
            .as_u64()
            .and_then(|n| u8::try_from(n).ok())
            .ok_or_else(|| "bad_args:invalid_fill_rgb".to_string())?;
        let b = arr[2]
            .as_u64()
            .and_then(|n| u8::try_from(n).ok())
            .ok_or_else(|| "bad_args:invalid_fill_rgb".to_string())?;
        let mut buf = Vec::with_capacity(expected_len);
        for _ in 0..(width as usize * height as usize) {
            buf.extend_from_slice(&[b, g, r, 255]);
        }
        buf
    } else {
        return Err("bad_args:missing_bgra_b64_or_fill_rgb".to_string());
    };

    let mut mgr = manager().lock().unwrap_or_else(|p| p.into_inner());
    mgr.ring.push_video_frame(VideoFrameEntry {
        timestamp_us,
        width,
        height,
        is_keyframe,
        bgra,
    });
    let stats = mgr.ring.stats();
    Ok(json!({
        "pushed": true,
        "video_frames": stats.video_frames,
        "ram_bytes": stats.ram_bytes,
    }))
}

fn handle_push_audio(params: &Value) -> Result<Value, String> {
    let timestamp_us = params
        .get("timestamp_us")
        .and_then(|v| v.as_u64())
        .ok_or_else(|| "bad_args:missing_timestamp_us".to_string())?;
    let sample_rate_hz = match params.get("sample_rate_hz") {
        None | Some(Value::Null) => 48_000u32,
        Some(v) => v
            .as_u64()
            .and_then(|n| u32::try_from(n).ok())
            .filter(|&n| n > 0)
            .ok_or_else(|| "bad_args:invalid_sample_rate_hz".to_string())?,
    };
    let channels = match params.get("channels") {
        None | Some(Value::Null) => 2u16,
        Some(v) => v
            .as_u64()
            .and_then(|n| u16::try_from(n).ok())
            .filter(|&n| n > 0 && n <= 8)
            .ok_or_else(|| "bad_args:invalid_channels".to_string())?,
    };
    let samples_arr = params
        .get("samples")
        .and_then(|v| v.as_array())
        .ok_or_else(|| "bad_args:missing_samples".to_string())?;
    let mut samples = Vec::with_capacity(samples_arr.len());
    for item in samples_arr {
        let s = item
            .as_f64()
            .ok_or_else(|| "bad_args:invalid_sample_value".to_string())?;
        samples.push(s as f32);
    }

    let mut mgr = manager().lock().unwrap_or_else(|p| p.into_inner());
    mgr.ring.push_audio_chunk(AudioChunkEntry {
        timestamp_us,
        sample_rate_hz,
        channels,
        samples,
    });
    let stats = mgr.ring.stats();
    Ok(json!({
        "pushed": true,
        "audio_chunks": stats.audio_chunks,
        "ram_bytes": stats.ram_bytes,
    }))
}

fn handle_capture_clip(params: &Value) -> Result<Value, String> {
    let seconds = params
        .get("seconds")
        .and_then(|v| v.as_f64())
        .unwrap_or(5.0);
    if !seconds.is_finite() || seconds <= 0.0 {
        return Err("bad_args:invalid_seconds".to_string());
    }

    let pid = match params.get("pid") {
        None | Some(Value::Null) => None,
        Some(v) => Some(
            v.as_u64()
                .and_then(|n| u32::try_from(n).ok())
                .ok_or_else(|| "bad_args:invalid_pid".to_string())?,
        ),
    };

    let include_audio = params
        .get("include_audio")
        .and_then(|v| v.as_bool())
        .unwrap_or(true);

    let repo_root = match params.get("repo_root").and_then(|v| v.as_str()) {
        Some(r) if !r.is_empty() => PathBuf::from(r),
        _ => std::env::current_dir().map_err(|e| format!("current_dir_failed:{e}"))?,
    };

    let base_dir = match params.get("output_dir").and_then(|v| v.as_str()) {
        Some(dir) if !dir.is_empty() => PathBuf::from(dir),
        _ => repo_root.join(".ops").join("captures"),
    };

    let filename = match params.get("filename").and_then(|v| v.as_str()) {
        Some(f) if !f.is_empty() => f.to_string(),
        _ => {
            let epoch_ms = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_millis())
                .unwrap_or(0);
            format!("clip_{epoch_ms}.mp4")
        }
    };

    let target_path = base_dir.join(filename);

    let mut mgr = manager().lock().unwrap_or_else(|p| p.into_inner());
    mgr.drain_recorder_audio_into_ring();
    let effective_pid = pid.or(mgr.active_pid);
    let receipt = mgr
        .ring
        .export_clip_mp4(seconds, &target_path, &repo_root, include_audio, effective_pid)
        .map_err(|e| format!("export_clip_failed:{e}"))?;

    serde_json::to_value(receipt).map_err(|e| format!("serialize_failed:{e}"))
}
