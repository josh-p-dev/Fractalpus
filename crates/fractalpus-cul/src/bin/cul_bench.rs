//! `cul_bench` — honest latency and throughput benchmark for `fractalpus-cul`.
//!
//! Pure `std` + `fractalpus_cul` (no external crates).
//! Measures:
//! 1. Subprocess `cul_cli status --json` latency (ms) and implied Hz.
//! 2. In-process `Seat::choose(&fixture(), now_us)` loop ops/sec (Hz) and latency.
//! 3. Concurrent multi-surface dispatch across N threads targeting disjoint surfaces.

use std::env;
use std::hint::black_box;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode, Stdio};
use std::sync::{Arc, Barrier};
use std::thread;
use std::time::Instant;

use fractalpus_cul::{fixture, Seat};

#[derive(Debug, Clone)]
struct Config {
    json_only: bool,
    subprocess_iters: usize,
    inproc_iters: usize,
    concurrent_threads: usize,
    concurrent_iters: usize,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            json_only: false,
            subprocess_iters: 30,
            inproc_iters: 100_000,
            concurrent_threads: 4,
            concurrent_iters: 50_000,
        }
    }
}

#[derive(Debug, Clone)]
struct BenchStats {
    label: String,
    kind: &'static str, // "measured"
    skipped_reason: Option<String>,
    iterations: usize,
    threads: usize,
    ok_count: usize,
    total_ms: f64,
    min_ms: f64,
    mean_ms: f64,
    p50_ms: f64,
    p95_ms: f64,
    p99_ms: f64,
    max_ms: f64,
    hz: f64,
}

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    let cfg = match parse_args(&args) {
        Ok(c) => c,
        Err(msg) => {
            eprintln!("cul_bench error: {msg}");
            return ExitCode::from(2);
        }
    };

    let subprocess = bench_subprocess_cul_cli(cfg.subprocess_iters);
    let inproc = bench_inproc_seat_choose(cfg.inproc_iters);
    let concurrent = bench_concurrent_disjoint_surfaces(cfg.concurrent_threads, cfg.concurrent_iters);
    let results = vec![subprocess, inproc, concurrent];

    if cfg.json_only {
        println!("{}", format_json(&results));
    } else {
        println!("{}", format_markdown(&results));
    }
    ExitCode::SUCCESS
}

fn parse_args(args: &[String]) -> Result<Config, String> {
    let mut cfg = Config::default();
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--json" => cfg.json_only = true,
            "--subprocess-iters" => {
                i += 1;
                cfg.subprocess_iters = parse_usize_arg(args.get(i), "--subprocess-iters")?;
            }
            "--inproc-iters" => {
                i += 1;
                cfg.inproc_iters = parse_usize_arg(args.get(i), "--inproc-iters")?;
            }
            "--concurrent-threads" => {
                i += 1;
                cfg.concurrent_threads = parse_usize_arg(args.get(i), "--concurrent-threads")?;
                if cfg.concurrent_threads == 0 {
                    return Err("--concurrent-threads must be >= 1".to_string());
                }
            }
            "--concurrent-iters" => {
                i += 1;
                cfg.concurrent_iters = parse_usize_arg(args.get(i), "--concurrent-iters")?;
            }
            "--help" | "-h" => {
                println!(
                    "usage: cul_bench [--json] [--subprocess-iters N] [--inproc-iters N] [--concurrent-threads N] [--concurrent-iters N]"
                );
                std::process::exit(0);
            }
            other => return Err(format!("unknown flag: {other}")),
        }
        i += 1;
    }
    Ok(cfg)
}

fn parse_usize_arg(val: Option<&String>, flag: &str) -> Result<usize, String> {
    let raw = val.ok_or_else(|| format!("missing value for {flag}"))?;
    raw.parse::<usize>()
        .map_err(|_| format!("invalid integer for {flag}: {raw}"))
}

fn find_cul_cli_binary() -> Option<PathBuf> {
    let bin_name = if cfg!(windows) {
        "cul_cli.exe"
    } else {
        "cul_cli"
    };
    if let Ok(exe) = env::current_exe() {
        if let Some(dir) = exe.parent() {
            let candidate = dir.join(bin_name);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    if let Some(paths) = env::var_os("PATH") {
        for dir in env::split_paths(&paths) {
            let candidate = dir.join(bin_name);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

fn bench_subprocess_cul_cli(iters: usize) -> BenchStats {
    let Some(bin_path) = find_cul_cli_binary() else {
        return BenchStats {
            label: "subprocess_cul_cli_status".to_string(),
            kind: "measured",
            skipped_reason: Some("cul_cli binary not found next to cul_bench or in PATH".to_string()),
            iterations: 0,
            threads: 1,
            ok_count: 0,
            total_ms: 0.0,
            min_ms: 0.0,
            mean_ms: 0.0,
            p50_ms: 0.0,
            p95_ms: 0.0,
            p99_ms: 0.0,
            max_ms: 0.0,
            hz: 0.0,
        };
    };

    // Warmup run (not recorded)
    let _ = run_cul_cli_once(&bin_path);

    let mut samples_ms = Vec::with_capacity(iters);
    let mut ok_count = 0usize;
    let wall_start = Instant::now();
    for _ in 0..iters {
        let t0 = Instant::now();
        let ok = run_cul_cli_once(&bin_path);
        let dt_ms = t0.elapsed().as_secs_f64() * 1000.0;
        if ok {
            ok_count += 1;
        }
        samples_ms.push(dt_ms);
    }
    let total_ms = wall_start.elapsed().as_secs_f64() * 1000.0;

    let label = format!(
        "subprocess_cul_cli_status ({})",
        bin_path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("cul_cli")
    );
    compute_stats(label, iters, 1, ok_count, total_ms, &mut samples_ms)
}

fn run_cul_cli_once(bin_path: &Path) -> bool {
    Command::new(bin_path)
        .args(["status", "--json"])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

fn bench_inproc_seat_choose(iters: usize) -> BenchStats {
    let seat = Seat::default();
    let work = fixture();

    // Warmup
    for i in 0..1_000u64 {
        black_box(seat.choose(black_box(&work), black_box(i)));
    }

    // Record per-iteration samples in ms (capped sample vector to keep overhead low)
    let sample_every = (iters / 2_000).max(1);
    let mut samples_ms = Vec::with_capacity((iters / sample_every) + 1);
    let mut ok_count = 0usize;

    let wall_start = Instant::now();
    for i in 0..iters {
        let record = i % sample_every == 0;
        let t0 = if record { Some(Instant::now()) } else { None };
        let res = seat.choose(black_box(&work), black_box((i as u64) % 10_000));
        if black_box(res).is_some() {
            ok_count += 1;
        }
        if let Some(start) = t0 {
            samples_ms.push(start.elapsed().as_secs_f64() * 1000.0);
        }
    }
    let total_ms = wall_start.elapsed().as_secs_f64() * 1000.0;

    compute_stats(
        "inproc_seat_choose".to_string(),
        iters,
        1,
        ok_count,
        total_ms,
        &mut samples_ms,
    )
}

fn bench_concurrent_disjoint_surfaces(threads: usize, iters_per_thread: usize) -> BenchStats {
    let total_iters = threads.saturating_mul(iters_per_thread);
    let barrier = Arc::new(Barrier::new(threads));
    let sample_every = (iters_per_thread / 1_000).max(1);

    let wall_start = Instant::now();
    let thread_outputs: Vec<(usize, Vec<f64>)> = thread::scope(|s| {
        let mut handles = Vec::with_capacity(threads);
        for tid in 0..threads {
            let b = Arc::clone(&barrier);
            handles.push(s.spawn(move || {
                // Each thread owns a disjoint Seat + fixture surface.
                let seat = Seat {
                    epoch: tid as u64,
                    paused: false,
                    held: None,
                };
                let mut work = fixture();
                for (intent, _) in &mut work {
                    intent.epoch = tid as u64;
                }
                let mut local_samples = Vec::with_capacity((iters_per_thread / sample_every) + 1);
                let mut local_ok = 0usize;

                b.wait();
                for i in 0..iters_per_thread {
                    let record = i % sample_every == 0;
                    let t0 = if record { Some(Instant::now()) } else { None };
                    let res = seat.choose(black_box(&work), black_box((i as u64) % 10_000));
                    if black_box(res).is_some() {
                        local_ok += 1;
                    }
                    if let Some(start) = t0 {
                        local_samples.push(start.elapsed().as_secs_f64() * 1000.0);
                    }
                }
                (local_ok, local_samples)
            }));
        }
        handles
            .into_iter()
            .map(|h| h.join().expect("benchmark thread panicked"))
            .collect()
    });
    let total_ms = wall_start.elapsed().as_secs_f64() * 1000.0;

    let mut ok_count = 0usize;
    let mut pooled_samples = Vec::new();
    for (ok, mut samples) in thread_outputs {
        ok_count += ok;
        pooled_samples.append(&mut samples);
    }

    compute_stats(
        format!("concurrent_disjoint_surfaces ({threads}T)"),
        total_iters,
        threads,
        ok_count,
        total_ms,
        &mut pooled_samples,
    )
}

fn compute_stats(
    label: String,
    iterations: usize,
    threads: usize,
    ok_count: usize,
    total_ms: f64,
    samples_ms: &mut [f64],
) -> BenchStats {
    if samples_ms.is_empty() {
        return BenchStats {
            label,
            kind: "measured",
            skipped_reason: Some("no samples collected".to_string()),
            iterations,
            threads,
            ok_count,
            total_ms,
            min_ms: 0.0,
            mean_ms: 0.0,
            p50_ms: 0.0,
            p95_ms: 0.0,
            p99_ms: 0.0,
            max_ms: 0.0,
            hz: 0.0,
        };
    }

    samples_ms.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let sum: f64 = samples_ms.iter().sum();
    let mean_ms = sum / samples_ms.len() as f64;
    let hz = if total_ms > 0.0 {
        iterations as f64 / (total_ms / 1000.0)
    } else {
        0.0
    };

    BenchStats {
        label,
        kind: "measured",
        skipped_reason: None,
        iterations,
        threads,
        ok_count,
        total_ms,
        min_ms: samples_ms[0],
        mean_ms,
        p50_ms: percentile(samples_ms, 0.50),
        p95_ms: percentile(samples_ms, 0.95),
        p99_ms: percentile(samples_ms, 0.99),
        max_ms: *samples_ms.last().unwrap(),
        hz,
    }
}

fn percentile(sorted: &[f64], p: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let idx = ((sorted.len() as f64 - 1.0) * p).round() as usize;
    sorted[idx.min(sorted.len() - 1)]
}

fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '"' => out.push_str("\\\""),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c => out.push(c),
        }
    }
    out
}

fn format_json(results: &[BenchStats]) -> String {
    let items: Vec<String> = results
        .iter()
        .map(|r| {
            let skipped = match &r.skipped_reason {
                Some(reason) => format!("\"{}\"", json_escape(reason)),
                None => "null".to_string(),
            };
            format!(
                "{{\"label\":\"{}\",\"kind\":\"{}\",\"skipped_reason\":{skipped},\"iterations\":{},\"threads\":{},\"ok_count\":{},\"total_ms\":{:.3},\"min_ms\":{:.6},\"mean_ms\":{:.6},\"p50_ms\":{:.6},\"p95_ms\":{:.6},\"p99_ms\":{:.6},\"max_ms\":{:.6},\"hz\":{:.2}}}",
                json_escape(&r.label),
                r.kind,
                r.iterations,
                r.threads,
                r.ok_count,
                r.total_ms,
                r.min_ms,
                r.mean_ms,
                r.p50_ms,
                r.p95_ms,
                r.p99_ms,
                r.max_ms,
                r.hz,
            )
        })
        .collect();
    format!(
        "{{\"os\":\"{}\",\"arch\":\"{}\",\"benchmarks\":[{}]}}",
        env::consts::OS,
        env::consts::ARCH,
        items.join(",")
    )
}

fn format_markdown(results: &[BenchStats]) -> String {
    let mut out = String::new();
    out.push_str("# `cul_bench` Receipt\n\n");
    out.push_str(&format!(
        "- Platform: `{}/{}`\n",
        env::consts::OS,
        env::consts::ARCH
    ));
    out.push_str("- Kind: `measured` (no synthetic numbers)\n\n");
    out.push_str("| Benchmark | Threads | Iters | OK | p50 (ms) | p95 (ms) | p99 (ms) | Measured Hz | Status |\n");
    out.push_str("|---|---:|---:|---:|---:|---:|---:|---:|---|\n");
    for r in results {
        let status = match &r.skipped_reason {
            Some(reason) => format!("SKIPPED: {reason}"),
            None => "ok".to_string(),
        };
        out.push_str(&format!(
            "| `{}` | {} | {} | {} | {:.6} | {:.6} | {:.6} | {:.2} | {} |\n",
            r.label, r.threads, r.iterations, r.ok_count, r.p50_ms, r.p95_ms, r.p99_ms, r.hz, status
        ));
    }
    out.push_str("\n```json\n");
    out.push_str(&format_json(results));
    out.push_str("\n```\n");
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn percentile_nearest_rank() {
        let vals = [1.0, 2.0, 3.0, 4.0, 5.0];
        assert_eq!(percentile(&vals, 0.0), 1.0);
        assert_eq!(percentile(&vals, 0.50), 3.0);
        assert_eq!(percentile(&vals, 0.95), 5.0);
        assert_eq!(percentile(&vals, 1.0), 5.0);
        assert_eq!(percentile(&[], 0.50), 0.0);
    }

    #[test]
    fn parse_args_custom_flags() {
        let args: Vec<String> = [
            "--json",
            "--subprocess-iters",
            "5",
            "--inproc-iters",
            "1000",
            "--concurrent-threads",
            "2",
            "--concurrent-iters",
            "500",
        ]
        .iter()
        .map(|s| s.to_string())
        .collect();
        let cfg = parse_args(&args).unwrap();
        assert!(cfg.json_only);
        assert_eq!(cfg.subprocess_iters, 5);
        assert_eq!(cfg.inproc_iters, 1000);
        assert_eq!(cfg.concurrent_threads, 2);
        assert_eq!(cfg.concurrent_iters, 500);
    }
}
