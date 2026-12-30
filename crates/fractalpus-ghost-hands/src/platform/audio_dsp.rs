//! Pure-Rust audio DSP utilities for temporal AV ring verification:
//! - Short-time energy + transient-flux onset detection with leading-edge localization (`±2 ms`)
//! - Hann-windowed Goertzel tone power estimation (>60 dB sidelobe rejection)
//! - Tone isolation & SNR measurement against off-bin non-harmonic reference frequencies

use std::f64::consts::PI;
use std::time::Instant;

/// Configuration for [`detect_onsets`].
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct OnsetConfig {
    pub hop_ms: f64,
    pub window_ms: f64,
    pub threshold_ratio: f64,
    pub min_gap_ms: f64,
    pub energy_floor_dbfs: f64,
}

impl Default for OnsetConfig {
    fn default() -> Self {
        Self {
            hop_ms: 1.0,
            window_ms: 4.0,
            threshold_ratio: 2.5,
            min_gap_ms: 60.0,
            energy_floor_dbfs: -45.0,
        }
    }
}

/// Output of [`detect_onsets`].
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct OnsetAnalysis {
    pub t_onset_ms: Vec<f64>,
    pub rms_dbfs: f64,
    pub peak_dbfs: f64,
    pub lufs_approx: f64,
    pub clipping_detected: bool,
    pub clipped_samples: usize,
    pub duration_ms: f64,
    pub compute_ms: f64,
}

/// Output of [`measure_tone_isolation_db`].
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct ToneIsolationMetrics {
    pub target_hz: f64,
    pub interferer_hz: f64,
    pub target_db: f64,
    pub interferer_db: f64,
    pub noise_floor_db: f64,
    pub target_snr_db: f64,
    pub interferer_attenuation_db: f64,
    pub rms_dbfs: f64,
    pub sample_count: usize,
}

#[inline]
fn power_to_db(power: f64) -> f64 {
    10.0 * power.max(1e-18).log10()
}

#[inline]
fn amp_to_dbfs(amp: f64) -> f64 {
    20.0 * amp.max(1e-9).log10()
}

/// Downmix interleaved multi-channel PCM to mono while collecting peak, RMS, and clipping stats.
fn downmix_interleaved_to_mono(samples: &[f32], channels: u16) -> (Vec<f32>, f64, f64, usize) {
    let ch = (channels.max(1)) as usize;
    let num_frames = samples.len() / ch;
    let mut mono = Vec::with_capacity(num_frames);
    let mut peak = 0.0_f64;
    let mut sum_sq_mono = 0.0_f64;
    let mut clipped_samples = 0_usize;
    let inv_ch = 1.0_f32 / (ch as f32);

    if ch == 1 {
        for &s in &samples[..num_frames] {
            let a = (s as f64).abs();
            if a >= 0.999 {
                clipped_samples += 1;
            }
            if a > peak {
                peak = a;
            }
            sum_sq_mono += (s as f64) * (s as f64);
            mono.push(s);
        }
    } else {
        for frame in samples[..num_frames * ch].chunks_exact(ch) {
            let mut acc = 0.0_f32;
            for &s in frame {
                let a = (s as f64).abs();
                if a >= 0.999 {
                    clipped_samples += 1;
                }
                if a > peak {
                    peak = a;
                }
                acc += s;
            }
            let m = acc * inv_ch;
            sum_sq_mono += (m as f64) * (m as f64);
            mono.push(m);
        }
    }

    let mean_sq = if num_frames > 0 {
        sum_sq_mono / (num_frames as f64)
    } else {
        0.0
    };
    (mono, mean_sq, peak, clipped_samples)
}

/// Detect sharp audio onsets in interleaved multi-channel `f32` PCM.
///
/// Uses O(N) prefix-sum short-time energy + first-difference high-frequency transient flux
/// with leading-edge backtracking so beat impulses are localized within `±2 ms`.
pub fn detect_onsets(
    samples: &[f32],
    sample_rate_hz: u32,
    channels: u16,
    config: &OnsetConfig,
) -> OnsetAnalysis {
    let t0 = Instant::now();

    if samples.is_empty() || sample_rate_hz == 0 || channels == 0 {
        return OnsetAnalysis {
            t_onset_ms: Vec::new(),
            rms_dbfs: -180.0,
            peak_dbfs: -180.0,
            lufs_approx: -180.691,
            clipping_detected: false,
            clipped_samples: 0,
            duration_ms: 0.0,
            compute_ms: t0.elapsed().as_secs_f64() * 1000.0,
        };
    }

    let (mono, mean_sq, peak, clipped_samples) = downmix_interleaved_to_mono(samples, channels);
    let n = mono.len();
    let sr = sample_rate_hz as f64;
    let duration_ms = (n as f64) * 1000.0 / sr;
    let rms_dbfs = power_to_db(mean_sq);
    let peak_dbfs = amp_to_dbfs(peak);
    // RMS-based ITU-R BS.1770 LUFS approximation (-0.691 dB offset).
    let lufs_approx = rms_dbfs - 0.691;
    let clipping_detected = clipped_samples > 0;

    let hop_ms = config.hop_ms.max(0.1);
    let window_ms = config.window_ms.max(hop_ms);
    let hop_samples = ((hop_ms * sr / 1000.0).round() as usize).max(1);
    let win_samples = ((window_ms * sr / 1000.0).round() as usize).max(hop_samples);

    if n < win_samples {
        return OnsetAnalysis {
            t_onset_ms: Vec::new(),
            rms_dbfs,
            peak_dbfs,
            lufs_approx,
            clipping_detected,
            clipped_samples,
            duration_ms,
            compute_ms: t0.elapsed().as_secs_f64() * 1000.0,
        };
    }

    // Prefix sums of mono^2 and first-difference^2 for O(1) windowed energy per hop.
    let mut prefix_sq = Vec::with_capacity(n + 1);
    let mut prefix_diff_sq = Vec::with_capacity(n + 1);
    prefix_sq.push(0.0_f64);
    prefix_diff_sq.push(0.0_f64);
    let mut acc_sq = 0.0_f64;
    let mut acc_diff_sq = 0.0_f64;
    let mut prev = 0.0_f64;
    for &s in &mono {
        let x = s as f64;
        let d = x - prev;
        prev = x;
        acc_sq += x * x;
        acc_diff_sq += d * d;
        prefix_sq.push(acc_sq);
        prefix_diff_sq.push(acc_diff_sq);
    }

    let num_hops = (n - win_samples) / hop_samples + 1;
    let inv_win = 1.0 / (win_samples as f64);
    let mut energy = Vec::with_capacity(num_hops);
    let mut flux = Vec::with_capacity(num_hops);
    let mut prev_combined = 0.0_f64;

    for h in 0..num_hops {
        let start = h * hop_samples;
        let end = start + win_samples;
        let e = (prefix_sq[end] - prefix_sq[start]) * inv_win;
        let hf = (prefix_diff_sq[end] - prefix_diff_sq[start]) * inv_win;
        let combined = e + 0.5 * hf;
        let f = (combined - prev_combined).max(0.0);
        prev_combined = combined;
        energy.push(e);
        flux.push(f);
    }

    // Prefix sum of flux for O(1) causal local background estimation (~80 ms window).
    let mut prefix_flux = Vec::with_capacity(num_hops + 1);
    prefix_flux.push(0.0_f64);
    let mut acc_f = 0.0_f64;
    for &f in &flux {
        acc_f += f;
        prefix_flux.push(acc_f);
    }

    let energy_floor_lin = 10.0_f64.powf(config.energy_floor_dbfs / 10.0);
    let amp_floor_lin = energy_floor_lin.sqrt();
    let bg_hops = ((80.0 / hop_ms).round() as usize).max(4);
    let lookahead_hops = ((window_ms / hop_ms).ceil() as usize).max(1);
    let max_backtrack_hops = lookahead_hops + 2;

    let mut t_onset_ms = Vec::new();
    let mut last_onset_ms = f64::NEG_INFINITY;

    let mut h = 0;
    while h < num_hops {
        // Causal background mean over preceding hops (excluding current hop).
        let bg_start = h.saturating_sub(bg_hops);
        let bg_count = h - bg_start;
        let bg_mean = if bg_count > 0 {
            (prefix_flux[h] - prefix_flux[bg_start]) / (bg_count as f64)
        } else {
            0.0
        };
        let threshold = (bg_mean * config.threshold_ratio).max(energy_floor_lin * 0.25);

        if energy[h] >= energy_floor_lin && flux[h] > threshold {
            // Advance to local flux peak within a short lookahead window.
            let peak_end = (h + lookahead_hops).min(num_hops - 1);
            let mut p = h;
            for k in (h + 1)..=peak_end {
                if flux[k] > flux[p] {
                    p = k;
                }
            }

            // Backtrack along the rising edge to the first hop crossing 10% of local peak energy.
            let local_peak_e = energy[p].max(energy[h]);
            let hop_floor = (local_peak_e * 0.10).max(energy_floor_lin * 0.5);
            let min_hop = p.saturating_sub(max_backtrack_hops);
            let mut edge_hop = p;
            while edge_hop > min_hop && energy[edge_hop - 1] >= hop_floor {
                edge_hop -= 1;
            }

            // Sample-level leading-edge refinement around `edge_hop..=p`.
            let search_start = edge_hop.saturating_sub(1) * hop_samples;
            let search_end = ((p + 1) * hop_samples + win_samples).min(n);
            let mut local_peak_amp = 0.0_f64;
            for &s in &mono[search_start..search_end] {
                let a = (s as f64).abs();
                if a > local_peak_amp {
                    local_peak_amp = a;
                }
            }
            let sample_thresh = (local_peak_amp * 0.10).max(amp_floor_lin * 0.5);
            let mut onset_sample = edge_hop * hop_samples;
            for (offset, &s) in mono[search_start..search_end].iter().enumerate() {
                if (s as f64).abs() >= sample_thresh {
                    onset_sample = search_start + offset;
                    break;
                }
            }

            let t_ms = (onset_sample as f64) * 1000.0 / sr;
            if t_ms - last_onset_ms >= config.min_gap_ms {
                t_onset_ms.push(t_ms);
                last_onset_ms = t_ms;
                let skip_hops = ((config.min_gap_ms / hop_ms).floor() as usize).max(1);
                h = p + skip_hops;
                continue;
            }
        }
        h += 1;
    }

    OnsetAnalysis {
        t_onset_ms,
        rms_dbfs,
        peak_dbfs,
        lufs_approx,
        clipping_detected,
        clipped_samples,
        duration_ms,
        compute_ms: t0.elapsed().as_secs_f64() * 1000.0,
    }
}

/// Hann-windowed Goertzel power estimate at `target_hz`, normalized by the window's
/// coherent gain squared so power is comparable across buffer lengths.
pub fn goertzel_power(samples_mono: &[f32], sample_rate_hz: u32, target_hz: f64) -> f64 {
    let n = samples_mono.len();
    if n < 2 || sample_rate_hz == 0 || target_hz <= 0.0 || target_hz >= (sample_rate_hz as f64) * 0.5
    {
        return 0.0;
    }

    let omega = 2.0 * PI * target_hz / (sample_rate_hz as f64);
    let coeff = 2.0 * omega.cos();
    let inv_nm1 = 1.0 / ((n - 1) as f64);

    let mut s_prev = 0.0_f64;
    let mut s_prev2 = 0.0_f64;
    let mut win_sum = 0.0_f64;

    for (i, &sample) in samples_mono.iter().enumerate() {
        let w = 0.5 * (1.0 - (2.0 * PI * (i as f64) * inv_nm1).cos());
        win_sum += w;
        let s = (sample as f64) * w + coeff * s_prev - s_prev2;
        s_prev2 = s_prev;
        s_prev = s;
    }

    let power_raw = (s_prev * s_prev + s_prev2 * s_prev2 - coeff * s_prev * s_prev2).max(0.0);
    let norm = (win_sum * 0.5).max(1e-12);
    power_raw / (norm * norm)
}

/// Measure target tone SNR and interferer attenuation using Hann-windowed Goertzel power
/// against 8+ off-bin non-harmonic reference frequencies.
pub fn measure_tone_isolation_db(
    samples: &[f32],
    sample_rate_hz: u32,
    channels: u16,
    target_hz: f64,
    interferer_hz: f64,
) -> ToneIsolationMetrics {
    if samples.is_empty() || sample_rate_hz == 0 || channels == 0 {
        return ToneIsolationMetrics {
            target_hz,
            interferer_hz,
            target_db: -180.0,
            interferer_db: -180.0,
            noise_floor_db: -180.0,
            target_snr_db: 0.0,
            interferer_attenuation_db: 0.0,
            rms_dbfs: -180.0,
            sample_count: 0,
        };
    }

    let (mono, mean_sq, _peak, _clipped) = downmix_interleaved_to_mono(samples, channels);
    let rms_dbfs = power_to_db(mean_sq);
    let nyquist = (sample_rate_hz as f64) * 0.5;

    let target_p = goertzel_power(&mono, sample_rate_hz, target_hz);
    let interferer_p = goertzel_power(&mono, sample_rate_hz, interferer_hz);

    // Off-bin non-harmonic reference candidates (prime-spaced), filtered >= 40 Hz away
    // from target, interferer, and their first 3 harmonics.
    const REF_CANDIDATES: [f64; 12] = [
        317.0, 577.0, 733.0, 863.0, 1181.0, 1429.0, 1697.0, 1931.0, 2267.0, 2633.0, 2971.0, 3323.0,
    ];

    let mut ref_powers = Vec::with_capacity(REF_CANDIDATES.len());
    for &f in &REF_CANDIDATES {
        if f <= 40.0 || f >= nyquist - 40.0 {
            continue;
        }
        let mut too_close = false;
        for h in 1..=3 {
            let hf = h as f64;
            if (f - target_hz * hf).abs() < 40.0 || (f - interferer_hz * hf).abs() < 40.0 {
                too_close = true;
                break;
            }
        }
        if !too_close {
            ref_powers.push(goertzel_power(&mono, sample_rate_hz, f));
        }
    }

    ref_powers.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let median_ref_p = if ref_powers.is_empty() {
        1e-18
    } else if ref_powers.len() % 2 == 1 {
        ref_powers[ref_powers.len() / 2]
    } else {
        let mid = ref_powers.len() / 2;
        0.5 * (ref_powers[mid - 1] + ref_powers[mid])
    };

    let target_db = power_to_db(target_p);
    let interferer_db = power_to_db(interferer_p);
    let noise_floor_db = power_to_db(median_ref_p);
    let target_snr_db = target_db - noise_floor_db;
    let interferer_attenuation_db = target_db - interferer_db;

    ToneIsolationMetrics {
        target_hz,
        interferer_hz,
        target_db,
        interferer_db,
        noise_floor_db,
        target_snr_db,
        interferer_attenuation_db,
        rms_dbfs,
        sample_count: mono.len(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn synth_beat_impulses_stereo(
        sample_rate_hz: u32,
        duration_s: f64,
        beat_times_ms: &[f64],
    ) -> Vec<f32> {
        let num_frames = (sample_rate_hz as f64 * duration_s).round() as usize;
        let mut stereo = vec![0.0_f32; num_frames * 2];
        let burst_len = ((sample_rate_hz as f64) * 0.025).round() as usize; // 25 ms decaying burst

        for &t_ms in beat_times_ms {
            let start_frame = ((t_ms / 1000.0) * (sample_rate_hz as f64)).round() as usize;
            for i in 0..burst_len {
                let idx = start_frame + i;
                if idx >= num_frames {
                    break;
                }
                let t = (i as f64) / (sample_rate_hz as f64);
                let env = (-t / 0.006).exp();
                // Sharp transient click + 1.2 kHz body
                let val = (0.85 * env * (2.0 * PI * 1200.0 * t + 0.5).sin()) as f32;
                stereo[idx * 2] += val;
                stereo[idx * 2 + 1] += val;
            }
        }
        stereo
    }

    #[test]
    fn test_onset_accuracy_within_2ms_on_3s_48khz_stereo() {
        let sr = 48_000;
        let expected = [500.0_f64, 1500.0_f64, 2500.0_f64];
        let pcm = synth_beat_impulses_stereo(sr, 3.0, &expected);

        let cfg = OnsetConfig::default();
        let res = detect_onsets(&pcm, sr, 2, &cfg);

        assert_eq!(
            res.t_onset_ms.len(),
            expected.len(),
            "expected {} onsets, got {:?}",
            expected.len(),
            res.t_onset_ms
        );
        for (&got, &exp) in res.t_onset_ms.iter().zip(expected.iter()) {
            let err = (got - exp).abs();
            assert!(
                err <= 2.0,
                "onset error {err:.3} ms exceeds ±2 ms (got {got:.3} ms, expected {exp:.3} ms)"
            );
        }
        assert!((res.duration_ms - 3000.0).abs() < 0.1);
        assert!(!res.clipping_detected);
    }

    #[test]
    fn test_onset_compute_time_under_50ms() {
        let sr = 48_000;
        let expected = [500.0_f64, 1500.0_f64, 2500.0_f64];
        let pcm = synth_beat_impulses_stereo(sr, 3.0, &expected);

        let cfg = OnsetConfig::default();
        let res = detect_onsets(&pcm, sr, 2, &cfg);

        assert!(
            res.compute_ms < 50.0,
            "compute_ms {:.2} ms exceeded 50 ms budget on 3s 48kHz stereo",
            res.compute_ms
        );
    }

    #[test]
    fn test_clipping_and_level_metrics_accuracy() {
        let sr = 48_000;
        let num_frames = sr as usize; // 1 second
        let amp = 0.5_f64; // -6.02 dBFS peak, -9.03 dBFS RMS for sine
        let mut stereo = Vec::with_capacity(num_frames * 2);
        for i in 0..num_frames {
            let s = (amp * (2.0 * PI * 440.0 * (i as f64) / (sr as f64)).sin()) as f32;
            stereo.push(s);
            stereo.push(s);
        }

        let res_clean = detect_onsets(&stereo, sr, 2, &OnsetConfig::default());
        assert!(!res_clean.clipping_detected);
        assert_eq!(res_clean.clipped_samples, 0);
        assert!(
            (res_clean.peak_dbfs - (-6.0206)).abs() < 0.05,
            "peak_dbfs = {}",
            res_clean.peak_dbfs
        );
        assert!(
            (res_clean.rms_dbfs - (-9.0309)).abs() < 0.05,
            "rms_dbfs = {}",
            res_clean.rms_dbfs
        );
        assert!(
            (res_clean.lufs_approx - (res_clean.rms_dbfs - 0.691)).abs() < 1e-6,
            "lufs_approx = {}",
            res_clean.lufs_approx
        );

        // Inject 4 clipped samples
        stereo[100] = 0.9995;
        stereo[101] = -1.0;
        stereo[200] = 1.0;
        stereo[201] = -0.9991;

        let res_clip = detect_onsets(&stereo, sr, 2, &OnsetConfig::default());
        assert!(res_clip.clipping_detected);
        assert_eq!(res_clip.clipped_samples, 4);
        assert!(res_clip.peak_dbfs >= -0.01);
    }

    #[test]
    fn test_goertzel_tone_isolation_440hz_vs_suppressed_1000hz() {
        let sr = 48_000;
        let num_frames = sr as usize; // 1.0 s
        let mut stereo = Vec::with_capacity(num_frames * 2);
        // Clean 440 Hz tone at 0.5 amplitude + heavily suppressed 1000 Hz interferer (-60 dB below target)
        let target_amp = 0.5_f64;
        let interferer_amp = target_amp * 1e-3; // -60 dB
        for i in 0..num_frames {
            let t = (i as f64) / (sr as f64);
            let s = (target_amp * (2.0 * PI * 440.0 * t).sin()
                + interferer_amp * (2.0 * PI * 1000.0 * t).sin()) as f32;
            stereo.push(s);
            stereo.push(s);
        }

        let metrics = measure_tone_isolation_db(&stereo, sr, 2, 440.0, 1000.0);
        assert_eq!(metrics.sample_count, num_frames);
        assert!(
            metrics.target_snr_db > 50.0,
            "expected target_snr_db > 50.0, got {:.2} dB",
            metrics.target_snr_db
        );
        assert!(
            metrics.interferer_attenuation_db > 40.0,
            "expected interferer_attenuation_db > 40.0, got {:.2} dB",
            metrics.interferer_attenuation_db
        );
    }
}
