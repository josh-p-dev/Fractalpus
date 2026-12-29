//! TCP round-trip and concurrent world-state benchmarks.

use std::io::{self, BufRead, BufReader, Write};
use std::net::TcpStream;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Barrier};
use std::thread;
use std::time::Instant;

use super::state::compute_state_checksum;
use super::{spawn_server_dry_run, DEFAULT_BIND};

/// Benchmark metrics from a real OS TCP loopback round-trip run.
#[derive(Debug, Clone, Copy)]
pub struct BenchResult {
    pub iterations: usize,
    pub total_ms: f64,
    pub p50_us: f64,
    pub p95_us: f64,
    pub p99_us: f64,
    pub hz: f64,
}

fn percentile(sorted: &[u64], pct: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let idx = (((sorted.len() - 1) as f64) * pct).round() as usize;
    sorted[idx.min(sorted.len() - 1)] as f64 / 1000.0
}

/// Execute `iterations` real OS TCP loopback `PING` round-trips against an
/// in-process `ghost-handsd` server bound to `127.0.0.1:0`, then cleanly shut it down.
pub fn run_bench(iterations: usize) -> io::Result<BenchResult> {
    let (addr, _state, handle) = spawn_server_dry_run(DEFAULT_BIND)?;
    let stream = TcpStream::connect(addr)?;
    stream.set_nodelay(true)?;
    let mut writer = stream.try_clone()?;
    let mut reader = BufReader::new(stream);
    let mut reply = String::with_capacity(64);

    // Warm-up to stabilize OS loopback buffers.
    for _ in 0..64 {
        writer.write_all(b"PING\n")?;
        writer.flush()?;
        reply.clear();
        reader.read_line(&mut reply)?;
        if reply.trim() != "PONG" {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("unexpected warmup reply: {reply:?}"),
            ));
        }
    }

    let mut samples_ns = Vec::with_capacity(iterations);
    let total_start = Instant::now();
    for _ in 0..iterations {
        let t0 = Instant::now();
        writer.write_all(b"PING\n")?;
        writer.flush()?;
        reply.clear();
        reader.read_line(&mut reply)?;
        let elapsed_ns = t0.elapsed().as_nanos() as u64;
        if reply.trim() != "PONG" {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("unexpected reply: {reply:?}"),
            ));
        }
        samples_ns.push(elapsed_ns);
    }
    let total_elapsed = total_start.elapsed();

    // Cleanly shut down the server.
    let _ = writer.write_all(b"SHUTDOWN\n");
    let _ = writer.flush();
    reply.clear();
    let _ = reader.read_line(&mut reply);
    drop(writer);
    drop(reader);
    let _ = handle.join();

    samples_ns.sort_unstable();
    let total_secs = total_elapsed.as_secs_f64();
    let hz = if total_secs > 0.0 {
        iterations as f64 / total_secs
    } else {
        0.0
    };

    Ok(BenchResult {
        iterations,
        total_ms: total_secs * 1000.0,
        p50_us: percentile(&samples_ns, 0.50),
        p95_us: percentile(&samples_ns, 0.95),
        p99_us: percentile(&samples_ns, 0.99),
        hz,
    })
}

/// Metrics from a concurrent shared world-state delta/subscription benchmark over `ghost-handsd`.
#[derive(Debug, Clone, Copy)]
pub struct WsBenchResult {
    pub writers: usize,
    pub readers: usize,
    pub writes_total: usize,
    pub reads_total: usize,
    pub updates_observed: usize,
    pub torn_reads: u64,
    pub final_rev: u64,
    pub total_ms: f64,
    pub p50_us: f64,
    pub p95_us: f64,
    pub p99_us: f64,
    pub hz: f64,
}

pub(super) fn parse_kv_u64(reply: &str, key: &str) -> Option<u64> {
    let prefix = format!("{key}=");
    reply
        .split_whitespace()
        .find_map(|tok| tok.strip_prefix(&prefix))
        .and_then(|v| v.parse::<u64>().ok())
}

fn parse_kv_i32(reply: &str, key: &str) -> Option<i32> {
    let prefix = format!("{key}=");
    reply
        .split_whitespace()
        .find_map(|tok| tok.strip_prefix(&prefix))
        .and_then(|v| v.parse::<i32>().ok())
}

/// Run concurrent writer/reader agents mutating and observing shared `WorldState`
/// over live `ghost-handsd` TCP loopback IPC, asserting zero torn reads.
pub fn run_ws_bench(
    writers: usize,
    readers: usize,
    iters_per_agent: usize,
) -> io::Result<WsBenchResult> {
    let (addr, _state, handle) = spawn_server_dry_run(DEFAULT_BIND)?;
    let total_agents = writers + readers;
    let barrier = Arc::new(Barrier::new(total_agents));
    let writers_done = Arc::new(AtomicU64::new(0));
    let torn_reads = Arc::new(AtomicU64::new(0));
    let total_start = Instant::now();

    let (write_stats, read_stats) = thread::scope(|s| {
        let mut w_handles = Vec::with_capacity(writers);
        for wid in 0..writers {
            let b = Arc::clone(&barrier);
            let done = Arc::clone(&writers_done);
            w_handles.push(s.spawn(move || -> io::Result<(usize, Vec<u64>)> {
                let stream = TcpStream::connect(addr)?;
                stream.set_nodelay(true)?;
                let mut writer = stream.try_clone()?;
                let mut reader = BufReader::new(stream);
                let mut reply = String::with_capacity(128);
                let mut samples_ns = Vec::with_capacity(iters_per_agent);

                b.wait();
                for i in 0..iters_per_agent {
                    let x = ((wid * 1000 + i) % 1920) as i32;
                    let y = ((wid * 500 + i) % 1080) as i32;
                    let t0 = Instant::now();
                    writeln!(writer, "UPSERT_SURFACE {} {} {} 64 64 true", wid + 1, x, y)?;
                    writer.flush()?;
                    reply.clear();
                    reader.read_line(&mut reply)?;
                    let elapsed_ns = t0.elapsed().as_nanos() as u64;
                    if !reply.starts_with("OK rev=") {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidData,
                            format!("unexpected UPSERT_SURFACE reply: {reply:?}"),
                        ));
                    }
                    samples_ns.push(elapsed_ns);
                }
                done.fetch_add(1, Ordering::Release);
                Ok((iters_per_agent, samples_ns))
            }));
        }

        let mut r_handles = Vec::with_capacity(readers);
        for _rid in 0..readers {
            let b = Arc::clone(&barrier);
            let torn = Arc::clone(&torn_reads);
            r_handles.push(
                s.spawn(move || -> io::Result<(usize, usize, u64, Vec<u64>)> {
                    let stream = TcpStream::connect(addr)?;
                    stream.set_nodelay(true)?;
                    let mut writer = stream.try_clone()?;
                    let mut reader = BufReader::new(stream);
                    let mut reply = String::with_capacity(160);
                    let mut samples_ns = Vec::with_capacity(iters_per_agent);
                    let mut last_rev = 0u64;
                    let mut updates_observed = 0usize;

                    b.wait();
                    for _ in 0..iters_per_agent {
                        let t0 = Instant::now();
                        writeln!(writer, "DELTA {last_rev}")?;
                        writer.flush()?;
                        reply.clear();
                        reader.read_line(&mut reply)?;
                        let elapsed_ns = t0.elapsed().as_nanos() as u64;
                        if !reply.starts_with("OK rev=") {
                            return Err(io::Error::new(
                                io::ErrorKind::InvalidData,
                                format!("unexpected DELTA reply: {reply:?}"),
                            ));
                        }
                        let rev = parse_kv_u64(&reply, "rev").unwrap_or(0);
                        let dirty = parse_kv_u64(&reply, "dirty").unwrap_or(0) as usize;
                        let surfaces = parse_kv_u64(&reply, "surfaces").unwrap_or(0) as usize;
                        let last_id = parse_kv_u64(&reply, "last_id").unwrap_or(0);
                        let last_x = parse_kv_i32(&reply, "last_x").unwrap_or(0);
                        let last_y = parse_kv_i32(&reply, "last_y").unwrap_or(0);
                        let checksum = parse_kv_u64(&reply, "checksum").unwrap_or(0);
                        let updated = parse_kv_u64(&reply, "updated").unwrap_or(0);

                        let expected =
                            compute_state_checksum(rev, dirty, surfaces, last_id, last_x, last_y);
                        if rev < last_rev || checksum != expected {
                            torn.fetch_add(1, Ordering::Relaxed);
                        }
                        if updated == 1 || rev > last_rev {
                            updates_observed += 1;
                        }
                        last_rev = last_rev.max(rev);
                        samples_ns.push(elapsed_ns);
                    }
                    Ok((iters_per_agent, updates_observed, last_rev, samples_ns))
                }),
            );
        }

        let mut ws_res = Vec::with_capacity(writers);
        for h in w_handles {
            ws_res.push(h.join().expect("writer thread panicked"));
        }
        let mut rs_res = Vec::with_capacity(readers);
        for h in r_handles {
            rs_res.push(h.join().expect("reader thread panicked"));
        }
        (ws_res, rs_res)
    });

    let total_elapsed = total_start.elapsed();

    // Fetch final rev and cleanly shut down the server.
    let mut final_rev = 0u64;
    if let Ok(stream) = TcpStream::connect(addr) {
        let _ = stream.set_nodelay(true);
        if let Ok(mut w) = stream.try_clone() {
            let mut r = BufReader::new(stream);
            let mut line = String::new();
            let _ = w.write_all(b"DELTA 0\n");
            let _ = w.flush();
            if r.read_line(&mut line).is_ok() {
                final_rev = parse_kv_u64(&line, "rev").unwrap_or(0);
            }
            let _ = w.write_all(b"SHUTDOWN\n");
            let _ = w.flush();
            line.clear();
            let _ = r.read_line(&mut line);
        }
    }
    let _ = handle.join();

    let mut writes_total = 0usize;
    let mut reads_total = 0usize;
    let mut updates_observed = 0usize;
    let mut all_samples_ns = Vec::with_capacity((writers + readers) * iters_per_agent);

    for res in write_stats {
        let (cnt, mut samples) = res?;
        writes_total += cnt;
        all_samples_ns.append(&mut samples);
    }
    for res in read_stats {
        let (cnt, upd, rev, mut samples) = res?;
        reads_total += cnt;
        updates_observed += upd;
        final_rev = final_rev.max(rev);
        all_samples_ns.append(&mut samples);
    }

    all_samples_ns.sort_unstable();
    let total_secs = total_elapsed.as_secs_f64();
    let total_ops = writes_total + reads_total;
    let hz = if total_secs > 0.0 {
        total_ops as f64 / total_secs
    } else {
        0.0
    };

    Ok(WsBenchResult {
        writers,
        readers,
        writes_total,
        reads_total,
        updates_observed,
        torn_reads: torn_reads.load(Ordering::Acquire),
        final_rev,
        total_ms: total_secs * 1000.0,
        p50_us: percentile(&all_samples_ns, 0.50),
        p95_us: percentile(&all_samples_ns, 0.95),
        p99_us: percentile(&all_samples_ns, 0.99),
        hz,
    })
}
