//! RAM-only temporal A/V ring buffer and fail-closed H.264/AAC MP4 clip muxer.

use std::collections::VecDeque;
use std::fs;
use std::io::Write;
use std::path::{Component, Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};

use crate::platform::audio_dsp::{detect_onsets, OnsetConfig};
use crate::platform::PlatformError;

static TEMP_SEQ: AtomicU64 = AtomicU64::new(0);

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct TemporalAvRingConfig {
    pub window_seconds: f64,
    pub max_ram_bytes: usize,
    pub sample_rate_hz: u32,
    pub channels: u16,
}

impl Default for TemporalAvRingConfig {
    fn default() -> Self {
        Self {
            window_seconds: 30.0,
            max_ram_bytes: 512 * 1024 * 1024,
            sample_rate_hz: 48_000,
            channels: 2,
        }
    }
}

#[derive(Clone, Debug)]
pub struct VideoFrameEntry {
    pub timestamp_us: u64,
    pub width: u32,
    pub height: u32,
    pub is_keyframe: bool,
    pub bgra: Vec<u8>,
}

#[derive(Clone, Debug)]
pub struct AudioChunkEntry {
    pub timestamp_us: u64,
    pub sample_rate_hz: u32,
    pub channels: u16,
    pub samples: Vec<f32>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct TemporalAvRingStats {
    pub video_frames: usize,
    pub audio_chunks: usize,
    pub ram_bytes: usize,
    pub max_ram_bytes: usize,
    pub window_seconds: f64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ClipExportReceipt {
    pub clip_path: String,
    pub clip_sha256: String,
    pub size_bytes: u64,
    pub duration_s: f64,
    pub fps: f64,
    pub sample_rate_hz: u32,
    pub channels: u16,
    pub include_audio: bool,
    pub pid: Option<u32>,
    pub t_onset_ms: Vec<f64>,
    pub rms_dbfs: f64,
    pub peak_dbfs: f64,
    pub lufs_approx: f64,
    pub clipping_detected: bool,
    pub codec_video: String,
    pub codec_audio: Option<String>,
    pub ram_bytes_used: usize,
}

struct TempFileGuard {
    paths: Vec<PathBuf>,
}

impl TempFileGuard {
    fn new() -> Self {
        Self { paths: Vec::new() }
    }

    fn track(&mut self, path: PathBuf) {
        self.paths.push(path);
    }
}

impl Drop for TempFileGuard {
    fn drop(&mut self) {
        for path in &self.paths {
            let _ = fs::remove_file(path);
        }
    }
}

pub struct TemporalAvRingBuffer {
    config: TemporalAvRingConfig,
    video_frames: VecDeque<VideoFrameEntry>,
    audio_chunks: VecDeque<AudioChunkEntry>,
    ram_bytes: usize,
}

impl TemporalAvRingBuffer {
    pub fn new(config: TemporalAvRingConfig) -> Self {
        Self {
            config,
            video_frames: VecDeque::new(),
            audio_chunks: VecDeque::new(),
            ram_bytes: 0,
        }
    }

    pub fn push_video_frame(&mut self, frame: VideoFrameEntry) {
        self.ram_bytes = self.ram_bytes.saturating_add(frame.bgra.len());
        self.video_frames.push_back(frame);
        self.evict();
    }

    pub fn push_audio_chunk(&mut self, chunk: AudioChunkEntry) {
        let bytes = chunk.samples.len().saturating_mul(std::mem::size_of::<f32>());
        self.ram_bytes = self.ram_bytes.saturating_add(bytes);
        self.audio_chunks.push_back(chunk);
        self.evict();
    }

    pub fn snapshot_trailing(&self, seconds: f64) -> (Vec<VideoFrameEntry>, Vec<AudioChunkEntry>) {
        if seconds <= 0.0 {
            return (Vec::new(), Vec::new());
        }
        let window_us = (seconds * 1_000_000.0) as u64;
        let latest_video = self.video_frames.back().map(|f| f.timestamp_us).unwrap_or(0);
        let latest_audio = self.audio_chunks.back().map(|c| c.timestamp_us).unwrap_or(0);
        let latest_ts = latest_video.max(latest_audio);
        let cutoff_us = latest_ts.saturating_sub(window_us);

        let frames = self
            .video_frames
            .iter()
            .filter(|f| f.timestamp_us >= cutoff_us)
            .cloned()
            .collect();
        let chunks = self
            .audio_chunks
            .iter()
            .filter(|c| c.timestamp_us >= cutoff_us)
            .cloned()
            .collect();
        (frames, chunks)
    }

    pub fn stats(&self) -> TemporalAvRingStats {
        TemporalAvRingStats {
            video_frames: self.video_frames.len(),
            audio_chunks: self.audio_chunks.len(),
            ram_bytes: self.ram_bytes,
            max_ram_bytes: self.config.max_ram_bytes,
            window_seconds: self.config.window_seconds,
        }
    }

    pub fn clear(&mut self) {
        self.video_frames.clear();
        self.audio_chunks.clear();
        self.ram_bytes = 0;
    }

    fn evict(&mut self) {
        let window_us = (self.config.window_seconds.max(0.0) * 1_000_000.0) as u64;
        if let Some(latest_v) = self.video_frames.back().map(|f| f.timestamp_us) {
            while let Some(front) = self.video_frames.front() {
                if latest_v.saturating_sub(front.timestamp_us) > window_us {
                    if let Some(removed) = self.video_frames.pop_front() {
                        self.ram_bytes = self.ram_bytes.saturating_sub(removed.bgra.len());
                    }
                } else {
                    break;
                }
            }
        }
        if let Some(latest_a) = self.audio_chunks.back().map(|c| c.timestamp_us) {
            while let Some(front) = self.audio_chunks.front() {
                if latest_a.saturating_sub(front.timestamp_us) > window_us {
                    if let Some(removed) = self.audio_chunks.pop_front() {
                        let bytes = removed.samples.len().saturating_mul(std::mem::size_of::<f32>());
                        self.ram_bytes = self.ram_bytes.saturating_sub(bytes);
                    }
                } else {
                    break;
                }
            }
        }

        while self.ram_bytes > self.config.max_ram_bytes {
            let pop_video = match (self.video_frames.front(), self.audio_chunks.front()) {
                (Some(v), Some(a)) => v.timestamp_us <= a.timestamp_us,
                (Some(_), None) => true,
                (None, Some(_)) => false,
                (None, None) => break,
            };
            if pop_video {
                if let Some(removed) = self.video_frames.pop_front() {
                    self.ram_bytes = self.ram_bytes.saturating_sub(removed.bgra.len());
                }
            } else if let Some(removed) = self.audio_chunks.pop_front() {
                let bytes = removed.samples.len().saturating_mul(std::mem::size_of::<f32>());
                self.ram_bytes = self.ram_bytes.saturating_sub(bytes);
            }
        }
    }

    pub fn export_clip_mp4(
        &self,
        seconds: f64,
        output_path: &Path,
        repo_root: &Path,
        include_audio: bool,
        pid: Option<u32>,
    ) -> Result<ClipExportReceipt, PlatformError> {
        let validated_out = validate_ops_captures_path(output_path, repo_root)?;

        let (video_frames, audio_chunks) = self.snapshot_trailing(seconds);
        if video_frames.is_empty() {
            return Err(PlatformError::OsBackendError(
                "no video frames in ring".into(),
            ));
        }

        let width = video_frames[0].width;
        let height = video_frames[0].height;
        if width == 0 || height == 0 {
            return Err(PlatformError::OsBackendError(
                "invalid video frame dimensions".into(),
            ));
        }
        let expected_frame_bytes = (width as usize)
            .saturating_mul(height as usize)
            .saturating_mul(4);

        let fps = if video_frames.len() >= 2 {
            let first_ts = video_frames.first().unwrap().timestamp_us;
            let last_ts = video_frames.last().unwrap().timestamp_us;
            let span_us = last_ts.saturating_sub(first_ts);
            if span_us > 0 {
                ((video_frames.len() - 1) as f64) / (span_us as f64 / 1_000_000.0)
            } else {
                30.0
            }
        } else {
            30.0
        };
        let fps = if fps.is_finite() && fps > 0.0 { fps } else { 30.0 };
        let duration_s = (video_frames.len() as f64) / fps;
        let fps_int = fps.round().max(1.0) as u32;

        let sr = audio_chunks
            .first()
            .map(|c| c.sample_rate_hz)
            .unwrap_or(self.config.sample_rate_hz);
        let ch = audio_chunks
            .first()
            .map(|c| c.channels)
            .unwrap_or(self.config.channels);

        let mut interleaved: Vec<f32> = Vec::new();
        if include_audio {
            let total_samples: usize = audio_chunks.iter().map(|c| c.samples.len()).sum();
            interleaved.reserve(total_samples);
            for chunk in &audio_chunks {
                interleaved.extend_from_slice(&chunk.samples);
            }
        }
        let has_audio = include_audio && !interleaved.is_empty();

        let captures_dir = fs::canonicalize(repo_root.join(".ops").join("captures"))
            .map_err(|e| PlatformError::OsBackendError(format!("captures dir error: {}", e)))?;

        let unique_id = format!(
            "{}_{}_{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0),
            TEMP_SEQ.fetch_add(1, Ordering::Relaxed)
        );
        let mut guard = TempFileGuard::new();

        let vid_raw_path = captures_dir.join(format!(".tmp_ring_vid_{}.raw", unique_id));
        guard.track(vid_raw_path.clone());
        {
            let mut vf = fs::File::create(&vid_raw_path)
                .map_err(|e| PlatformError::OsBackendError(format!("create vid raw: {}", e)))?;
            for frame in &video_frames {
                if frame.bgra.len() == expected_frame_bytes {
                    vf.write_all(&frame.bgra)
                        .map_err(|e| PlatformError::OsBackendError(format!("write vid raw: {}", e)))?;
                } else {
                    let mut padded = vec![0u8; expected_frame_bytes];
                    let n = frame.bgra.len().min(expected_frame_bytes);
                    padded[..n].copy_from_slice(&frame.bgra[..n]);
                    vf.write_all(&padded)
                        .map_err(|e| PlatformError::OsBackendError(format!("write vid raw: {}", e)))?;
                }
            }
        }

        let aud_raw_path = if has_audio {
            let p = captures_dir.join(format!(".tmp_ring_aud_{}.raw", unique_id));
            guard.track(p.clone());
            let mut af = fs::File::create(&p)
                .map_err(|e| PlatformError::OsBackendError(format!("create aud raw: {}", e)))?;
            let mut buf = Vec::with_capacity(interleaved.len() * 4);
            for &s in &interleaved {
                buf.extend_from_slice(&s.to_le_bytes());
            }
            af.write_all(&buf)
                .map_err(|e| PlatformError::OsBackendError(format!("write aud raw: {}", e)))?;
            Some(p)
        } else {
            None
        };

        let mut cmd = Command::new("ffmpeg");
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x0800_0000);
        }
        cmd.arg("-v")
            .arg("error")
            .arg("-f")
            .arg("rawvideo")
            .arg("-pix_fmt")
            .arg("bgra")
            .arg("-s")
            .arg(format!("{}x{}", width, height))
            .arg("-r")
            .arg(format!("{:.6}", fps))
            .arg("-i")
            .arg(&vid_raw_path);

        if let Some(ref aud_path) = aud_raw_path {
            cmd.arg("-f")
                .arg("f32le")
                .arg("-ar")
                .arg(sr.to_string())
                .arg("-ac")
                .arg(ch.to_string())
                .arg("-i")
                .arg(aud_path);
        }

        cmd.arg("-c:v")
            .arg("libx264")
            .arg("-preset")
            .arg("ultrafast")
            .arg("-pix_fmt")
            .arg("yuv420p")
            .arg("-g")
            .arg(fps_int.to_string());

        if has_audio {
            cmd.arg("-c:a").arg("aac").arg("-b:a").arg("192k");
        }

        cmd.arg("-movflags")
            .arg("+faststart")
            .arg("-shortest")
            .arg("-y")
            .arg(&validated_out);

        let output = cmd.output().map_err(|e| {
            PlatformError::OsBackendError(format!("failed to spawn ffmpeg: {}", e))
        })?;

        if !output.status.success() {
            let stderr = String::from_utf8_lossy(&output.stderr);
            return Err(PlatformError::OsBackendError(format!(
                "ffmpeg exited with {}: {}",
                output.status,
                stderr.trim()
            )));
        }

        let mp4_bytes = fs::read(&validated_out).map_err(|e| {
            PlatformError::OsBackendError(format!("failed to read exported mp4: {}", e))
        })?;
        let clip_sha256 = sha256_bytes(&mp4_bytes);
        let size_bytes = mp4_bytes.len() as u64;

        let (t_onset_ms, rms_dbfs, peak_dbfs, lufs_approx, clipping_detected) = if has_audio {
            let analysis = detect_onsets(&interleaved, sr, ch, &OnsetConfig::default());
            (
                analysis.t_onset_ms,
                analysis.rms_dbfs,
                analysis.peak_dbfs,
                analysis.lufs_approx,
                analysis.clipping_detected,
            )
        } else {
            (Vec::new(), -120.0, -120.0, -120.0, false)
        };

        Ok(ClipExportReceipt {
            clip_path: validated_out.to_string_lossy().into_owned(),
            clip_sha256,
            size_bytes,
            duration_s,
            fps,
            sample_rate_hz: sr,
            channels: ch,
            include_audio: has_audio,
            pid,
            t_onset_ms,
            rms_dbfs,
            peak_dbfs,
            lufs_approx,
            clipping_detected,
            codec_video: "h264".to_string(),
            codec_audio: if has_audio {
                Some("aac".to_string())
            } else {
                None
            },
            ram_bytes_used: self.ram_bytes,
        })
    }
}

/// Fail-closed path containment: ensures `output_path` resolves strictly inside
/// `<repo_root>/.ops/captures/` with no traversal, UNC/device prefix, or symlink escape.
pub fn validate_ops_captures_path(
    output_path: &Path,
    repo_root: &Path,
) -> Result<PathBuf, PlatformError> {
    if output_path.as_os_str().is_empty() {
        return Err(PlatformError::PermissionDenied(
            "output_path must not be empty",
        ));
    }

    let raw = output_path.to_string_lossy();
    if raw.contains('\0') {
        return Err(PlatformError::PermissionDenied(
            "output_path contains NUL byte",
        ));
    }
    if raw.starts_with(r"\\?\")
        || raw.starts_with(r"\\.\")
        || raw.starts_with(r"\\")
        || raw.starts_with("//")
    {
        return Err(PlatformError::PermissionDenied(
            "UNC or device paths are forbidden",
        ));
    }

    for comp in output_path.components() {
        if matches!(comp, Component::ParentDir) {
            return Err(PlatformError::PermissionDenied(
                "parent directory traversal (..) is forbidden",
            ));
        }
    }

    let captures_dir = repo_root.join(".ops").join("captures");
    fs::create_dir_all(&captures_dir).map_err(|e| {
        PlatformError::OsBackendError(format!("failed to create .ops/captures: {}", e))
    })?;
    let canon_captures = fs::canonicalize(&captures_dir).map_err(|e| {
        PlatformError::OsBackendError(format!("failed to canonicalize .ops/captures: {}", e))
    })?;

    let candidate = if output_path.is_absolute() {
        output_path.to_path_buf()
    } else {
        repo_root.join(output_path)
    };

    let file_name = candidate
        .file_name()
        .ok_or(PlatformError::PermissionDenied(
            "output_path must include a filename",
        ))?;
    let parent = candidate
        .parent()
        .ok_or(PlatformError::PermissionDenied(
            "output_path must have a parent directory",
        ))?;

    if !parent.exists() {
        return Err(PlatformError::PermissionDenied(
            "output_path parent directory does not exist inside .ops/captures",
        ));
    }

    let canon_parent = fs::canonicalize(parent).map_err(|e| {
        PlatformError::OsBackendError(format!("failed to canonicalize output parent: {}", e))
    })?;
    if !canon_parent.starts_with(&canon_captures) {
        return Err(PlatformError::PermissionDenied(
            "output_path escapes .ops/captures",
        ));
    }

    if candidate.exists() {
        let meta = fs::symlink_metadata(&candidate).map_err(|e| {
            PlatformError::OsBackendError(format!("failed to stat output_path: {}", e))
        })?;
        if meta.file_type().is_symlink() {
            return Err(PlatformError::PermissionDenied(
                "output_path must not be a symlink",
            ));
        }
        let canon_target = fs::canonicalize(&candidate).map_err(|e| {
            PlatformError::OsBackendError(format!("failed to canonicalize output_path: {}", e))
        })?;
        if !canon_target.starts_with(&canon_captures) {
            return Err(PlatformError::PermissionDenied(
                "output_path escapes .ops/captures",
            ));
        }
        return Ok(canon_target);
    }

    let resolved = canon_parent.join(file_name);
    if !resolved.starts_with(&canon_captures) {
        return Err(PlatformError::PermissionDenied(
            "output_path escapes .ops/captures",
        ));
    }
    Ok(resolved)
}

/// Pure-Rust FIPS 180-4 SHA-256 returning a lowercase 64-character hex string.
pub fn sha256_bytes(data: &[u8]) -> String {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];

    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];

    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut padded = Vec::with_capacity(((data.len() + 9 + 63) / 64) * 64);
    padded.extend_from_slice(data);
    padded.push(0x80);
    while (padded.len() % 64) != 56 {
        padded.push(0);
    }
    padded.extend_from_slice(&bit_len.to_be_bytes());

    let mut w = [0u32; 64];
    for chunk in padded.chunks_exact(64) {
        for i in 0..16 {
            let b = i * 4;
            w[i] = u32::from_be_bytes([chunk[b], chunk[b + 1], chunk[b + 2], chunk[b + 3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }

        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);

            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }

        h[0] = h[0].wrapping_add(a);
        h[1] = h[1].wrapping_add(b);
        h[2] = h[2].wrapping_add(c);
        h[3] = h[3].wrapping_add(d);
        h[4] = h[4].wrapping_add(e);
        h[5] = h[5].wrapping_add(f);
        h[6] = h[6].wrapping_add(g);
        h[7] = h[7].wrapping_add(hh);
    }

    let mut out = String::with_capacity(64);
    for word in &h {
        out.push_str(&format!("{:08x}", word));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sha256_nist_abc_vector() {
        assert_eq!(
            sha256_bytes(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn ring_buffer_evicts_by_ram_and_window() {
        let mut ring = TemporalAvRingBuffer::new(TemporalAvRingConfig {
            window_seconds: 1.0,
            max_ram_bytes: 64,
            sample_rate_hz: 48_000,
            channels: 2,
        });

        for i in 0..5u64 {
            ring.push_video_frame(VideoFrameEntry {
                timestamp_us: i * 100_000,
                width: 2,
                height: 2,
                is_keyframe: true,
                bgra: vec![0u8; 16],
            });
        }
        let stats = ring.stats();
        assert!(stats.ram_bytes <= 64);
        assert_eq!(stats.video_frames, 4);

        // Push a frame 2 seconds later -> evicts older frames outside 1.0s window
        ring.push_video_frame(VideoFrameEntry {
            timestamp_us: 2_500_000,
            width: 2,
            height: 2,
            is_keyframe: true,
            bgra: vec![1u8; 16],
        });
        let stats2 = ring.stats();
        assert_eq!(stats2.video_frames, 1);
        assert_eq!(stats2.ram_bytes, 16);
    }

    #[test]
    fn validate_ops_captures_path_rejects_escapes_and_accepts_inside() {
        let tmp_root = std::env::temp_dir().join(format!(
            "fractalpus_mp4_ring_test_{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&tmp_root);
        fs::create_dir_all(&tmp_root).unwrap();

        // Reject empty
        assert!(validate_ops_captures_path(Path::new(""), &tmp_root).is_err());
        // Reject parent traversal
        assert!(validate_ops_captures_path(Path::new("../escape.mp4"), &tmp_root).is_err());
        assert!(
            validate_ops_captures_path(Path::new(".ops/captures/../escape.mp4"), &tmp_root)
                .is_err()
        );
        // Reject outside .ops/captures
        assert!(validate_ops_captures_path(&tmp_root.join("escape.mp4"), &tmp_root).is_err());
        // Reject UNC / device prefixes
        assert!(validate_ops_captures_path(Path::new(r"\\server\share\x.mp4"), &tmp_root).is_err());
        assert!(validate_ops_captures_path(Path::new(r"\\?\C:\x.mp4"), &tmp_root).is_err());

        // Accept valid path inside .ops/captures
        let valid = tmp_root.join(".ops").join("captures").join("ok.mp4");
        let resolved = validate_ops_captures_path(&valid, &tmp_root).expect("should accept");
        assert!(resolved.ends_with("ok.mp4"));

        let _ = fs::remove_dir_all(&tmp_root);
    }
}
