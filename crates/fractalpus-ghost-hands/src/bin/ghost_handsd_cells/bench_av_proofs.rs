//! Live WASAPI per-process isolation proof (P2), tone emitter helper, and
//! independent ffmpeg/ffprobe A/V sync proof (P5) for `ghost-handsd`.

use std::path::Path;
use std::process::Command;

use serde_json::{json, Value};

use fractalpus_ghost_hands::platform::audio_dsp::{detect_onsets, OnsetConfig};
use fractalpus_ghost_hands::platform::mp4_ring_muxer::{
    AudioChunkEntry, TemporalAvRingBuffer, TemporalAvRingConfig, VideoFrameEntry,
};

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

fn apply_no_window(cmd: &mut Command) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    #[cfg(not(windows))]
    {
        let _ = cmd;
    }
}

/// Renders a continuous sine wave at `hz` Hz (amplitude 0.25) to the default
/// Windows audio render endpoint for `duration_ms` milliseconds.
#[cfg(all(windows, feature = "windows_live"))]
pub fn run_emit_tone(hz: f64, duration_ms: u64) -> Result<(), String> {
    use std::f64::consts::PI;
    use std::slice;
    use std::thread;
    use std::time::Duration;

    use windows::core::GUID;
    use windows::Win32::Foundation::{RPC_E_CHANGED_MODE, S_FALSE, S_OK};
    use windows::Win32::Media::Audio::{
        eConsole, eRender, IAudioClient, IAudioRenderClient, IMMDeviceEnumerator,
        MMDeviceEnumerator, AUDCLNT_SHAREMODE_SHARED, WAVEFORMATEX,
    };
    use windows::Win32::System::Com::{
        CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize, CLSCTX_ALL,
        COINIT_MULTITHREADED,
    };

    const WAVE_FORMAT_PCM: u16 = 0x0001;
    const WAVE_FORMAT_IEEE_FLOAT: u16 = 0x0003;
    const WAVE_FORMAT_EXTENSIBLE: u16 = 0xFFFE;

    const KSDATAFORMAT_SUBTYPE_PCM: GUID = GUID::from_values(
        0x0000_0001,
        0x0000,
        0x0010,
        [0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71],
    );
    const KSDATAFORMAT_SUBTYPE_IEEE_FLOAT: GUID = GUID::from_values(
        0x0000_0003,
        0x0000,
        0x0010,
        [0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71],
    );

    #[repr(C, packed)]
    struct RawWaveFormatExtensible {
        format: WAVEFORMATEX,
        valid_bits_per_sample: u16,
        channel_mask: u32,
        sub_format: GUID,
    }

    struct ComGuard(bool);
    impl Drop for ComGuard {
        fn drop(&mut self) {
            if self.0 {
                unsafe { CoUninitialize() };
            }
        }
    }

    struct CoTaskMemGuard(*mut WAVEFORMATEX);
    impl Drop for CoTaskMemGuard {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe { CoTaskMemFree(Some(self.0.cast())) };
            }
        }
    }

    enum SampleEncoding {
        F32,
        I16,
    }

    if !(hz.is_finite() && hz > 0.0) {
        return Err(format!("invalid tone frequency: {hz}"));
    }

    let com_hr = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
    let com_initialized = if com_hr == S_OK || com_hr == S_FALSE {
        true
    } else if com_hr == RPC_E_CHANGED_MODE {
        false
    } else {
        return Err(format!(
            "CoInitializeEx failed: HRESULT 0x{:08x}",
            com_hr.0 as u32
        ));
    };
    let _com_guard = ComGuard(com_initialized);

    let enumerator: IMMDeviceEnumerator =
        unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) }.map_err(|e| {
            format!(
                "CoCreateInstance(MMDeviceEnumerator) failed: HRESULT 0x{:08x}",
                e.code().0 as u32
            )
        })?;

    let device = unsafe { enumerator.GetDefaultAudioEndpoint(eRender, eConsole) }.map_err(|e| {
        format!(
            "GetDefaultAudioEndpoint failed: HRESULT 0x{:08x}",
            e.code().0 as u32
        )
    })?;

    let audio_client: IAudioClient =
        unsafe { device.Activate(CLSCTX_ALL, None) }.map_err(|e| {
            format!(
                "IMMDevice::Activate(IAudioClient) failed: HRESULT 0x{:08x}",
                e.code().0 as u32
            )
        })?;

    let mix_fmt_ptr = unsafe { audio_client.GetMixFormat() }.map_err(|e| {
        format!(
            "IAudioClient::GetMixFormat failed: HRESULT 0x{:08x}",
            e.code().0 as u32
        )
    })?;
    let _fmt_guard = CoTaskMemGuard(mix_fmt_ptr);

    let (format_tag, channels, sample_rate, bits_per_sample, cb_size) = unsafe {
        let f = &*mix_fmt_ptr;
        (
            f.wFormatTag,
            f.nChannels,
            f.nSamplesPerSec,
            f.wBitsPerSample,
            f.cbSize,
        )
    };

    if channels == 0 || sample_rate == 0 {
        return Err(format!(
            "invalid mix format: channels={channels}, sample_rate={sample_rate}"
        ));
    }

    let encoding = match format_tag {
        WAVE_FORMAT_IEEE_FLOAT if bits_per_sample == 32 => SampleEncoding::F32,
        WAVE_FORMAT_PCM if bits_per_sample == 16 => SampleEncoding::I16,
        WAVE_FORMAT_EXTENSIBLE if cb_size >= 22 => {
            let sub_format = unsafe {
                let ext = &*(mix_fmt_ptr as *const RawWaveFormatExtensible);
                ext.sub_format
            };
            if sub_format == KSDATAFORMAT_SUBTYPE_IEEE_FLOAT && bits_per_sample == 32 {
                SampleEncoding::F32
            } else if sub_format == KSDATAFORMAT_SUBTYPE_PCM && bits_per_sample == 16 {
                SampleEncoding::I16
            } else {
                return Err(format!(
                    "unsupported WAVE_FORMAT_EXTENSIBLE subformat ({:?}, bits={})",
                    sub_format, bits_per_sample
                ));
            }
        }
        other => {
            return Err(format!(
                "unsupported mix format tag=0x{:04x} bits={}",
                other, bits_per_sample
            ));
        }
    };

    // 100 ms shared-mode buffer in 100-ns units.
    let buffer_duration_hns: i64 = 1_000_000;
    unsafe {
        audio_client.Initialize(
            AUDCLNT_SHAREMODE_SHARED,
            0,
            buffer_duration_hns,
            0,
            mix_fmt_ptr,
            None,
        )
    }
    .map_err(|e| {
        format!(
            "IAudioClient::Initialize failed: HRESULT 0x{:08x}",
            e.code().0 as u32
        )
    })?;

    let buffer_frame_count = unsafe { audio_client.GetBufferSize() }.map_err(|e| {
        format!(
            "IAudioClient::GetBufferSize failed: HRESULT 0x{:08x}",
            e.code().0 as u32
        )
    })?;

    let render_client: IAudioRenderClient =
        unsafe { audio_client.GetService() }.map_err(|e| {
            format!(
                "IAudioClient::GetService(IAudioRenderClient) failed: HRESULT 0x{:08x}",
                e.code().0 as u32
            )
        })?;

    unsafe { audio_client.Start() }.map_err(|e| {
        format!(
            "IAudioClient::Start failed: HRESULT 0x{:08x}",
            e.code().0 as u32
        )
    })?;

    let total_frames = ((sample_rate as f64) * (duration_ms as f64) / 1000.0).ceil() as u64;
    let phase_step = 2.0 * PI * hz / (sample_rate as f64);
    let ch_usize = channels as usize;
    let mut frame_index: u64 = 0;

    while frame_index < total_frames {
        let padding = unsafe { audio_client.GetCurrentPadding() }.map_err(|e| {
            let _ = unsafe { audio_client.Stop() };
            format!(
                "IAudioClient::GetCurrentPadding failed: HRESULT 0x{:08x}",
                e.code().0 as u32
            )
        })?;

        let available = buffer_frame_count.saturating_sub(padding);
        if available == 0 {
            thread::sleep(Duration::from_millis(5));
            continue;
        }

        let frames_to_write = (available as u64).min(total_frames - frame_index) as u32;
        let data_ptr = unsafe { render_client.GetBuffer(frames_to_write) }.map_err(|e| {
            let _ = unsafe { audio_client.Stop() };
            format!(
                "IAudioRenderClient::GetBuffer failed: HRESULT 0x{:08x}",
                e.code().0 as u32
            )
        })?;

        let sample_count = (frames_to_write as usize) * ch_usize;
        match encoding {
            SampleEncoding::F32 => {
                let out = unsafe { slice::from_raw_parts_mut(data_ptr.cast::<f32>(), sample_count) };
                for f in 0..(frames_to_write as usize) {
                    let val = (0.25 * ((frame_index + f as u64) as f64 * phase_step).sin()) as f32;
                    let base = f * ch_usize;
                    for c in 0..ch_usize {
                        out[base + c] = val;
                    }
                }
            }
            SampleEncoding::I16 => {
                let out = unsafe { slice::from_raw_parts_mut(data_ptr.cast::<i16>(), sample_count) };
                for f in 0..(frames_to_write as usize) {
                    let val = (0.25 * ((frame_index + f as u64) as f64 * phase_step).sin() * 32767.0)
                        .round()
                        .clamp(-32768.0, 32767.0) as i16;
                    let base = f * ch_usize;
                    for c in 0..ch_usize {
                        out[base + c] = val;
                    }
                }
            }
        }

        unsafe { render_client.ReleaseBuffer(frames_to_write, 0) }.map_err(|e| {
            let _ = unsafe { audio_client.Stop() };
            format!(
                "IAudioRenderClient::ReleaseBuffer failed: HRESULT 0x{:08x}",
                e.code().0 as u32
            )
        })?;

        frame_index += frames_to_write as u64;
    }

    // Allow queued audio to finish playing before stopping.
    thread::sleep(Duration::from_millis(50));
    unsafe { audio_client.Stop() }.map_err(|e| {
        format!(
            "IAudioClient::Stop failed: HRESULT 0x{:08x}",
            e.code().0 as u32
        )
    })?;

    Ok(())
}

#[cfg(not(all(windows, feature = "windows_live")))]
pub fn run_emit_tone(_hz: f64, _duration_ms: u64) -> Result<(), String> {
    Err("emit-tone requires Windows with --features windows_live".to_string())
}

/// P2: Live per-process WASAPI loopback isolation proof.
///
/// Spawns two isolated child tone emitters (440 Hz and 1000 Hz), captures only
/// Process A via `WasapiProcessLoopbackSession`, and verifies >= 40 dB target
/// SNR and >= 30 dB interferer attenuation.
#[cfg(all(windows, feature = "windows_live"))]
pub fn run_wasapi_proof_p2() -> (Value, bool) {
    use std::process::Child;
    use std::thread;
    use std::time::{Duration, Instant};

    use fractalpus_ghost_hands::platform::audio_dsp::measure_tone_isolation_db;
    use fractalpus_ghost_hands::platform::wasapi_loopback_win::{
        ProcessLoopbackConfig, WasapiAudioRingBuffer, WasapiProcessLoopbackSession,
    };

    struct ChildReaper {
        children: Vec<Child>,
    }

    impl ChildReaper {
        fn new() -> Self {
            Self {
                children: Vec::new(),
            }
        }

        fn push(&mut self, child: Child) {
            self.children.push(child);
        }
    }

    impl Drop for ChildReaper {
        fn drop(&mut self) {
            for child in &mut self.children {
                let _ = child.kill();
                let _ = child.wait();
            }
        }
    }

    let exe = match std::env::current_exe() {
        Ok(p) => p,
        Err(e) => {
            return (
                json!({
                    "proof": "P2",
                    "live_verified": false,
                    "passed": false,
                    "error": format!("current_exe failed: {e}"),
                }),
                false,
            );
        }
    };

    let mut reaper = ChildReaper::new();

    let mut cmd_a = Command::new(&exe);
    cmd_a.args(["--emit-tone-hz", "440", "--duration-ms", "4500"]);
    apply_no_window(&mut cmd_a);
    let child_a = match cmd_a.spawn() {
        Ok(c) => c,
        Err(e) => {
            return (
                json!({
                    "proof": "P2",
                    "live_verified": false,
                    "passed": false,
                    "error": format!("failed to spawn process A: {e}"),
                }),
                false,
            );
        }
    };
    let pid_a = child_a.id();
    reaper.push(child_a);

    let mut cmd_b = Command::new(&exe);
    cmd_b.args(["--emit-tone-hz", "1000", "--duration-ms", "4500"]);
    apply_no_window(&mut cmd_b);
    let child_b = match cmd_b.spawn() {
        Ok(c) => c,
        Err(e) => {
            return (
                json!({
                    "proof": "P2",
                    "live_verified": false,
                    "passed": false,
                    "error": format!("failed to spawn process B: {e}"),
                }),
                false,
            );
        }
    };
    let pid_b = child_b.id();
    reaper.push(child_b);

    // Warm up both audio render sessions.
    thread::sleep(Duration::from_millis(450));

    let mut cfg = ProcessLoopbackConfig::for_pid(pid_a);
    cfg.include_process_tree = true;

    let mut session = match WasapiProcessLoopbackSession::open(cfg) {
        Ok(s) => s,
        Err(e) => {
            return (
                json!({
                    "proof": "P2",
                    "live_verified": false,
                    "pid_a": pid_a,
                    "pid_b": pid_b,
                    "passed": false,
                    "error": format!("WasapiProcessLoopbackSession::open failed: {e}"),
                }),
                false,
            );
        }
    };

    let ring = WasapiAudioRingBuffer::new(32 * 1024 * 1024, 5.0, 48_000, 2);
    let capture_start = Instant::now();
    let capture_duration = Duration::from_millis(1_800);

    while capture_start.elapsed() < capture_duration {
        match session.read_pcm_f32(4_800) {
            Ok(chunk) if !chunk.is_empty() => {
                let ts_us = capture_start.elapsed().as_micros() as u64;
                ring.push_samples(ts_us, chunk);
            }
            Ok(_) => {
                thread::sleep(Duration::from_millis(10));
            }
            Err(e) => {
                session.stop();
                return (
                    json!({
                        "proof": "P2",
                        "live_verified": false,
                        "pid_a": pid_a,
                        "pid_b": pid_b,
                        "passed": false,
                        "error": format!("read_pcm_f32 failed: {e}"),
                    }),
                    false,
                );
            }
        }
    }

    session.stop();

    let samples = ring.drain_all_interleaved();
    let captured_frames = samples.len() / 2;
    let metrics = measure_tone_isolation_db(&samples, 48_000, 2, 440.0, 1000.0);

    let passed = metrics.target_snr_db > 40.0
        && metrics.interferer_attenuation_db > 30.0
        && captured_frames > 24_000;

    let receipt = json!({
        "proof": "P2",
        "live_verified": passed,
        "pid_a": pid_a,
        "pid_b": pid_b,
        "captured_frames": captured_frames,
        "target_snr_db": metrics.target_snr_db,
        "interferer_attenuation_db": metrics.interferer_attenuation_db,
        "target_db": metrics.target_db,
        "interferer_db": metrics.interferer_db,
        "noise_floor_db": metrics.noise_floor_db,
        "passed": passed,
    });

    (receipt, passed)
}

#[cfg(not(all(windows, feature = "windows_live")))]
pub fn run_wasapi_proof_p2() -> (Value, bool) {
    (
        json!({
            "proof": "P2",
            "live_verified": false,
            "passed": false,
            "error": "requires windows_live",
        }),
        false,
    )
}

/// P5: End-to-end Temporal A/V Ring Buffer H.264/AAC export + independent
/// `ffprobe`/`ffmpeg` decode and A/V sync delta proof (<= 17.0 ms).
pub fn run_av_sync_proof_p5(repo_root: &Path) -> (Value, bool) {
    use std::f64::consts::PI;

    let width: u32 = 320;
    let height: u32 = 180;
    let fps: u64 = 60;
    let total_video_frames: usize = 180; // 3.0 s @ 60 fps
    let sample_rate: u32 = 48_000;
    let channels: u16 = 2;
    let total_audio_frames: usize = 144_000; // 3.0 s @ 48 kHz

    let mut ring = TemporalAvRingBuffer::new(TemporalAvRingConfig::default());

    let black_frame = {
        let mut buf = vec![0u8; (width * height * 4) as usize];
        for px in buf.chunks_exact_mut(4) {
            px[3] = 255;
        }
        buf
    };
    let white_frame = vec![255u8; (width * height * 4) as usize];

    for idx in 0..total_video_frames {
        let is_flash = matches!(idx, 30 | 31 | 90 | 91 | 150 | 151);
        let timestamp_us = (idx as u64) * 1_000_000 / fps;
        ring.push_video_frame(VideoFrameEntry {
            timestamp_us,
            width,
            height,
            is_keyframe: idx % 60 == 0,
            bgra: if is_flash {
                white_frame.clone()
            } else {
                black_frame.clone()
            },
        });
    }

    // Generate 3.0 s of 48 kHz stereo PCM with crisp 40 ms exponentially-decaying
    // 880 Hz tone bursts at 500 ms (24_000), 1500 ms (72_000), 2500 ms (120_000).
    let mut pcm = vec![0.0f32; total_audio_frames * (channels as usize)];
    let burst_starts = [24_000usize, 72_000usize, 120_000usize];
    let burst_len_frames = ((sample_rate as f64) * 0.040).round() as usize; // 1920 frames = 40 ms
    for &start_frame in &burst_starts {
        for offset in 0..burst_len_frames {
            let f = start_frame + offset;
            if f >= total_audio_frames {
                break;
            }
            let t = (offset as f64) / (sample_rate as f64);
            let sample = (0.8 * (-t / 0.012).exp() * (2.0 * PI * 880.0 * t).sin()) as f32;
            pcm[f * 2] = sample;
            pcm[f * 2 + 1] = sample;
        }
    }

    // Push audio in 100 ms chunks (4800 frames = 9600 f32 samples each).
    let chunk_frames = 4_800usize;
    let chunk_samples = chunk_frames * (channels as usize);
    for (chunk_idx, slice) in pcm.chunks(chunk_samples).enumerate() {
        ring.push_audio_chunk(AudioChunkEntry {
            timestamp_us: (chunk_idx as u64) * 100_000,
            sample_rate_hz: sample_rate,
            channels,
            samples: slice.to_vec(),
        });
    }

    // Fail-closed containment checks outside `.ops/captures/`.
    let escape_1 = repo_root.join("escape_sync_proof.mp4");
    let escape_2 = repo_root.join("..").join("escape_sync_proof.mp4");
    let outside_ops_captures_rejected = ring
        .export_clip_mp4(3.0, &escape_1, repo_root, true, None)
        .is_err()
        && ring
            .export_clip_mp4(3.0, &escape_2, repo_root, true, None)
            .is_err();

    let clip_path = repo_root
        .join(".ops")
        .join("captures")
        .join("sync_proof.mp4");

    let export_receipt = match ring.export_clip_mp4(3.0, &clip_path, repo_root, true, None) {
        Ok(r) => r,
        Err(e) => {
            return (
                json!({
                    "proof": "P5",
                    "live_verified": false,
                    "clip_path": clip_path.to_string_lossy(),
                    "outside_ops_captures_rejected": outside_ops_captures_rejected,
                    "passed": false,
                    "error": format!("export_clip_mp4 failed: {e}"),
                }),
                false,
            );
        }
    };

    // Independent probe via ffprobe.
    let mut ffprobe_cmd = Command::new("ffprobe");
    ffprobe_cmd.args([
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,codec_name",
        "-of",
        "default=noprint_wrappers=1",
    ]);
    ffprobe_cmd.arg(&clip_path);
    apply_no_window(&mut ffprobe_cmd);

    let (codec_video, codec_audio) = match ffprobe_cmd.output() {
        Ok(out) if out.status.success() => {
            let stdout = String::from_utf8_lossy(&out.stdout);
            let mut v_codec = String::new();
            let mut a_codec = String::new();
            let mut pending_codec_name: Option<String> = None;
            let mut pending_codec_type: Option<String> = None;
            for line in stdout.lines() {
                let line = line.trim();
                if let Some(val) = line.strip_prefix("codec_name=") {
                    pending_codec_name = Some(val.to_string());
                } else if let Some(val) = line.strip_prefix("codec_type=") {
                    pending_codec_type = Some(val.to_string());
                }
                if let (Some(name), Some(kind)) =
                    (pending_codec_name.as_ref(), pending_codec_type.as_ref())
                {
                    if kind == "video" {
                        v_codec = name.clone();
                    } else if kind == "audio" {
                        a_codec = name.clone();
                    }
                    pending_codec_name = None;
                    pending_codec_type = None;
                }
            }
            (v_codec, a_codec)
        }
        Ok(out) => {
            let stderr = String::from_utf8_lossy(&out.stderr);
            return (
                json!({
                    "proof": "P5",
                    "live_verified": false,
                    "clip_path": export_receipt.clip_path,
                    "clip_sha256": export_receipt.clip_sha256,
                    "outside_ops_captures_rejected": outside_ops_captures_rejected,
                    "passed": false,
                    "error": format!("ffprobe failed: {stderr}"),
                }),
                false,
            );
        }
        Err(e) => {
            return (
                json!({
                    "proof": "P5",
                    "live_verified": false,
                    "clip_path": export_receipt.clip_path,
                    "clip_sha256": export_receipt.clip_sha256,
                    "outside_ops_captures_rejected": outside_ops_captures_rejected,
                    "passed": false,
                    "error": format!("ffprobe spawn failed: {e}"),
                }),
                false,
            );
        }
    };

    // Independent video decode via ffmpeg (grayscale rawvideo).
    let mut vid_cmd = Command::new("ffmpeg");
    vid_cmd.args(["-v", "error", "-i"]);
    vid_cmd.arg(&clip_path);
    vid_cmd.args(["-f", "rawvideo", "-pix_fmt", "gray", "-"]);
    apply_no_window(&mut vid_cmd);

    let t_flash_ms: Vec<f64> = match vid_cmd.output() {
        Ok(out) if out.status.success() => {
            let frame_bytes = (width * height) as usize;
            let mut flashes = Vec::new();
            let mut prev_mean = 0.0f64;
            for (frame_idx, frame) in out.stdout.chunks_exact(frame_bytes).enumerate() {
                let sum: u64 = frame.iter().map(|&b| b as u64).sum();
                let mean = (sum as f64) / (frame_bytes as f64);
                if mean > 128.0 && prev_mean <= 128.0 {
                    flashes.push((frame_idx as f64) * 1000.0 / 60.0);
                }
                prev_mean = mean;
            }
            flashes
        }
        Ok(out) => {
            let stderr = String::from_utf8_lossy(&out.stderr);
            return (
                json!({
                    "proof": "P5",
                    "live_verified": false,
                    "clip_path": export_receipt.clip_path,
                    "clip_sha256": export_receipt.clip_sha256,
                    "codec_video": codec_video,
                    "codec_audio": codec_audio,
                    "outside_ops_captures_rejected": outside_ops_captures_rejected,
                    "passed": false,
                    "error": format!("ffmpeg video decode failed: {stderr}"),
                }),
                false,
            );
        }
        Err(e) => {
            return (
                json!({
                    "proof": "P5",
                    "live_verified": false,
                    "clip_path": export_receipt.clip_path,
                    "clip_sha256": export_receipt.clip_sha256,
                    "codec_video": codec_video,
                    "codec_audio": codec_audio,
                    "outside_ops_captures_rejected": outside_ops_captures_rejected,
                    "passed": false,
                    "error": format!("ffmpeg video decode spawn failed: {e}"),
                }),
                false,
            );
        }
    };

    // Independent audio decode via ffmpeg (48 kHz stereo f32le).
    let mut aud_cmd = Command::new("ffmpeg");
    aud_cmd.args(["-v", "error", "-i"]);
    aud_cmd.arg(&clip_path);
    aud_cmd.args(["-f", "f32le", "-ar", "48000", "-ac", "2", "-"]);
    apply_no_window(&mut aud_cmd);

    let t_onset_ms: Vec<f64> = match aud_cmd.output() {
        Ok(out) if out.status.success() => {
            let decoded_pcm: Vec<f32> = out
                .stdout
                .chunks_exact(4)
                .map(|c| f32::from_le_bytes([c[0], c[1], c[2], c[3]]))
                .collect();
            let analysis = detect_onsets(&decoded_pcm, 48_000, 2, &OnsetConfig::default());
            analysis.t_onset_ms
        }
        Ok(out) => {
            let stderr = String::from_utf8_lossy(&out.stderr);
            return (
                json!({
                    "proof": "P5",
                    "live_verified": false,
                    "clip_path": export_receipt.clip_path,
                    "clip_sha256": export_receipt.clip_sha256,
                    "codec_video": codec_video,
                    "codec_audio": codec_audio,
                    "t_flash_ms": t_flash_ms,
                    "outside_ops_captures_rejected": outside_ops_captures_rejected,
                    "passed": false,
                    "error": format!("ffmpeg audio decode failed: {stderr}"),
                }),
                false,
            );
        }
        Err(e) => {
            return (
                json!({
                    "proof": "P5",
                    "live_verified": false,
                    "clip_path": export_receipt.clip_path,
                    "clip_sha256": export_receipt.clip_sha256,
                    "codec_video": codec_video,
                    "codec_audio": codec_audio,
                    "t_flash_ms": t_flash_ms,
                    "outside_ops_captures_rejected": outside_ops_captures_rejected,
                    "passed": false,
                    "error": format!("ffmpeg audio decode spawn failed: {e}"),
                }),
                false,
            );
        }
    };

    let deltas_ms: Vec<f64> = t_flash_ms
        .iter()
        .zip(t_onset_ms.iter())
        .map(|(tf, to)| to - tf)
        .collect();

    let max_abs_delta_ms = deltas_ms
        .iter()
        .map(|d| d.abs())
        .fold(0.0f64, f64::max);

    let passed = codec_video == "h264"
        && codec_audio == "aac"
        && outside_ops_captures_rejected
        && t_flash_ms.len() == 3
        && t_onset_ms.len() == 3
        && max_abs_delta_ms <= 17.0;

    let receipt = json!({
        "proof": "P5",
        "live_verified": passed,
        "clip_path": export_receipt.clip_path,
        "clip_sha256": export_receipt.clip_sha256,
        "codec_video": codec_video,
        "codec_audio": codec_audio,
        "t_flash_ms": t_flash_ms,
        "t_onset_ms": t_onset_ms,
        "deltas_ms": deltas_ms,
        "max_abs_delta_ms": max_abs_delta_ms,
        "outside_ops_captures_rejected": outside_ops_captures_rejected,
        "passed": passed,
    });

    (receipt, passed)
}
