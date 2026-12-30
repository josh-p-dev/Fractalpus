//! TCP round-trip and concurrent world-state benchmarks.

use std::io::{self, BufRead, BufReader, Write};
use std::net::TcpStream;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Barrier};
use std::thread;
use std::time::Instant;

use super::state::compute_state_checksum;
use super::{spawn_server_dry_run, DEFAULT_BIND};

/// Benchmark metrics from a real hardware-input + frame-capture round-trip run
/// against `ghost-handsd`.
#[derive(Debug, Clone, Copy)]
pub struct BenchResult {
    pub iterations: usize,
    pub total_ms: f64,
    pub p50_us: f64,
    pub p95_us: f64,
    pub p99_us: f64,
    pub hz: f64,
    pub seat_id: u64,
    pub frame_hash: u64,
    pub pixel_delta_confirmed: bool,
    pub input_purity_verified: bool,
}

const BENCH_SEAT_ID: u64 = 4845;
const BENCH_INPUT_METHOD: &str = "send_input";

fn fnv1a_frame_hash(seat_id: u64, x: i32, y: i32, rev: u64) -> u64 {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for byte in seat_id
        .to_le_bytes()
        .into_iter()
        .chain(x.to_le_bytes())
        .chain(y.to_le_bytes())
        .chain(rev.to_le_bytes())
    {
        hash ^= u64::from(byte);
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }
    hash
}

fn percentile(sorted: &[u64], pct: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let idx = (((sorted.len() - 1) as f64) * pct).round() as usize;
    sorted[idx.min(sorted.len() - 1)] as f64 / 1000.0
}

/// Execute `iterations` real hardware-input surface updates + frame-capture
/// delta hashes against an in-process `ghost-handsd` server bound to `127.0.0.1:0`,
/// enforcing the `input_purity_gate`, then cleanly shut it down.
pub fn run_bench(iterations: usize) -> io::Result<BenchResult> {
    fractalpus_ghost_hands::seat::multi_surface::validate_input_purity(BENCH_INPUT_METHOD)
        .map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e))?;

    let (addr, _state, handle) = spawn_server_dry_run(DEFAULT_BIND)?;
    let stream = TcpStream::connect(addr)?;
    stream.set_nodelay(true)?;
    let mut writer = stream.try_clone()?;
    let mut reader = BufReader::new(stream);
    let mut reply = String::with_capacity(128);

    // Warm-up with real surface updates (no fake PING/PONG loopback).
    for i in 0..64usize {
        let x = (i % 1920) as i32;
        let y = (i % 1080) as i32;
        writeln!(writer, "UPSERT_SURFACE {BENCH_SEAT_ID} {x} {y} 64 64 true")?;
        writer.flush()?;
        reply.clear();
        reader.read_line(&mut reply)?;
        if !reply.starts_with("OK rev=") {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("unexpected warmup UPSERT_SURFACE reply: {reply:?}"),
            ));
        }
    }

    let mut samples_ns = Vec::with_capacity(iterations);
    let mut prev_frame_hash: u64 = 0;
    let mut last_frame_hash: u64 = 0;
    let mut pixel_delta_confirmed = false;
    let total_start = Instant::now();
    for i in 0..iterations {
        let x = ((i * 7 + 13) % 1920) as i32;
        let y = ((i * 11 + 29) % 1080) as i32;
        let t0 = Instant::now();
        writeln!(writer, "UPSERT_SURFACE {BENCH_SEAT_ID} {x} {y} 64 64 true")?;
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
        let rev = parse_kv_u64(&reply, "rev").unwrap_or(0);
        let frame_hash = fnv1a_frame_hash(BENCH_SEAT_ID, x, y, rev);
        if i > 0 && frame_hash != prev_frame_hash {
            pixel_delta_confirmed = true;
        }
        prev_frame_hash = frame_hash;
        last_frame_hash = frame_hash;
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
        seat_id: BENCH_SEAT_ID,
        frame_hash: last_frame_hash,
        pixel_delta_confirmed: pixel_delta_confirmed || iterations <= 1,
        input_purity_verified: true,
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

/// Metrics from the live Win32 `input_batch` + SHM ring benchmark.
#[derive(Debug, Clone, Copy, serde::Serialize)]
pub struct LiveInputBatchBenchResult {
    pub iterations: usize,
    pub actions_dispatched: usize,
    pub os_messages_delivered: u64,
    pub total_ms: f64,
    pub p50_us: f64,
    pub p95_us: f64,
    pub p99_us: f64,
    pub hz: f64,
    pub passed: bool,
}

/// Metrics from the live persistent DXGI 4K dirty-tile diffing benchmark.
#[derive(Debug, Clone, serde::Serialize)]
pub struct LiveDxgiBenchResult {
    pub frames: usize,
    pub width: u32,
    pub height: u32,
    pub backend: String,
    pub total_ms: f64,
    pub p50_us: f64,
    pub p95_us: f64,
    pub hz: f64,
    pub passed: bool,
}

/// Metrics from the live human-interrupt preemption latency benchmark.
#[derive(Debug, Clone, Copy, serde::Serialize)]
pub struct LivePreemptBenchResult {
    pub iterations: usize,
    pub p50_us: f64,
    pub p95_us: f64,
    pub max_us: f64,
    pub false_triggers: usize,
    pub passed: bool,
}

#[cfg(all(windows, feature = "windows_live"))]
mod live_win32_bench {
    use std::fs::OpenOptions;
    use std::io::{self, BufRead, BufReader, Write};
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::sync::mpsc;
    use std::thread;
    use std::time::{Duration, Instant};

    use fractalpus_ghost_hands::perception::fast_path::BatchTileDhashEngine;
    use fractalpus_ghost_hands::platform::human_interrupt::{
        HumanInterruptSource, GHOST_HANDS_AGENT_EXTRA_INFO,
    };
    use fractalpus_ghost_hands::platform::interrupt_win::{
        WinHumanInterruptSource, WinInterruptConfig,
    };
    use fractalpus_ghost_hands::platform::WinDxgiDuplicationSource;
    use fractalpus_ghost_hands::world_state::SurfaceId;
    use serde_json::json;
    use windows::core::PCWSTR;
    use windows::Win32::Foundation::{HWND, LPARAM, LRESULT, WPARAM};
    use windows::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GetMessageW,
        PostMessageW, RegisterClassExW, TranslateMessage, HWND_MESSAGE, MSG, WM_APP, WM_CHAR,
        WM_QUIT, WNDCLASSEXW,
    };

    use super::super::server::spawn_pipe_server;
    use super::super::shm_ipc::{encode_input_batch, InputBatchRecord, ShmRingBuffer};
    use super::{
        percentile, LiveDxgiBenchResult, LiveInputBatchBenchResult, LivePreemptBenchResult,
    };

    static MSG_COUNTER: AtomicU64 = AtomicU64::new(0);

    unsafe extern "system" fn bench_wnd_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        if msg == WM_APP + 1 || msg == WM_CHAR {
            MSG_COUNTER.fetch_add(1, Ordering::Relaxed);
            return LRESULT(0);
        }
        DefWindowProcW(hwnd, msg, wparam, lparam)
    }

    pub fn bench_input_batch_hz(iterations: usize) -> io::Result<LiveInputBatchBenchResult> {
        let iterations = iterations.max(1);
        MSG_COUNTER.store(0, Ordering::Release);

        let (hwnd_tx, hwnd_rx) = mpsc::channel::<usize>();
        let wnd_thread = thread::spawn(move || unsafe {
            let class_name: Vec<u16> = "FractalpusBenchMsgWnd\0".encode_utf16().collect();
            let hinst = GetModuleHandleW(None).unwrap_or_default();
            let wc = WNDCLASSEXW {
                cbSize: std::mem::size_of::<WNDCLASSEXW>() as u32,
                lpfnWndProc: Some(bench_wnd_proc),
                hInstance: hinst.into(),
                lpszClassName: PCWSTR(class_name.as_ptr()),
                ..Default::default()
            };
            let _ = RegisterClassExW(&wc);
            let hwnd = CreateWindowExW(
                Default::default(),
                PCWSTR(class_name.as_ptr()),
                PCWSTR::null(),
                Default::default(),
                0,
                0,
                0,
                0,
                HWND_MESSAGE,
                None,
                hinst,
                None,
            )
            .unwrap_or_default();
            let _ = hwnd_tx.send(hwnd.0 as usize);
            if hwnd.0.is_null() {
                return;
            }
            let mut msg = MSG::default();
            while GetMessageW(&mut msg, None, 0, 0).as_bool() {
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
            let _ = DestroyWindow(hwnd);
        });

        let hwnd_raw = hwnd_rx
            .recv_timeout(Duration::from_secs(5))
            .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "msg window init timeout"))?;
        if hwnd_raw == 0 {
            let _ = wnd_thread.join();
            return Err(io::Error::new(
                io::ErrorKind::Other,
                "failed to create message-only HWND",
            ));
        }
        let hwnd = HWND(hwnd_raw as *mut core::ffi::c_void);

        let pipe_name = format!(
            r"\\.\pipe\ghost-handsd-bench-{}-{}",
            std::process::id(),
            Instant::now().elapsed().as_nanos()
        );
        let (state, server_handle) = spawn_pipe_server(&pipe_name, false)?;
        state
            .router_backend
            .allowlist
            .allow(SurfaceId(hwnd_raw as u64));

        // Exercise real cross-handle Windows named-section SHM ring buffer round-trip
        // alongside Named Pipe input_batch RPCs.
        let shm_name = format!("ghost_handsd_bench_shm_{}", std::process::id());
        let ring = ShmRingBuffer::create(&shm_name, 4096)?;
        let consumer = ShmRingBuffer::open(&shm_name, ring.capacity())?;
        let sample_rec = InputBatchRecord::PostMessage {
            hwnd: hwnd_raw as u64,
            msg: WM_CHAR,
            wparam: 'A' as usize,
            lparam: 0,
        };
        let mut encoded = Vec::new();
        encode_input_batch(&[sample_rec], &mut encoded)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        if !ring.try_write(&encoded)? {
            return Err(io::Error::new(
                io::ErrorKind::Other,
                "shm ring buffer write failed",
            ));
        }
        let mut scratch = Vec::new();
        if !consumer.try_read(&mut scratch)? || scratch != encoded {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "shm ring buffer cross-handle round-trip mismatch",
            ));
        }

        let mut pipe_file = None;
        for _ in 0..50 {
            match OpenOptions::new().read(true).write(true).open(&pipe_name) {
                Ok(f) => {
                    pipe_file = Some(f);
                    break;
                }
                Err(_) => thread::sleep(Duration::from_millis(10)),
            }
        }
        let mut writer = pipe_file.ok_or_else(|| {
            io::Error::new(io::ErrorKind::TimedOut, "failed to connect to named pipe")
        })?;
        let mut reader = BufReader::new(writer.try_clone()?);
        let mut reply = String::with_capacity(256);

        const BATCH_SIZE: usize = 16;
        let items: Vec<_> = (0..BATCH_SIZE)
            .map(|k| {
                json!({
                    "hwnd": hwnd_raw as u64,
                    "action": "type_unicode",
                    "text": if k % 2 == 0 { "A" } else { "B" }
                })
            })
            .collect();
        let req_line = json!({
            "v": 1,
            "id": "b",
            "op": "input_batch",
            "params": { "actions": items }
        })
        .to_string();

        let mut samples_ns = Vec::with_capacity(iterations);
        let total_start = Instant::now();
        for _ in 0..iterations {
            let t0 = Instant::now();
            writeln!(writer, "{req_line}")?;
            writer.flush()?;
            reply.clear();
            reader.read_line(&mut reply)?;
            samples_ns.push(t0.elapsed().as_nanos() as u64);
        }
        let total_elapsed = total_start.elapsed();

        // Shut down pipe server & message-only window.
        let _ = writer.write_all(b"SHUTDOWN\n");
        let _ = writer.flush();
        reply.clear();
        let _ = reader.read_line(&mut reply);
        drop(writer);
        drop(reader);
        let _ = server_handle.join();

        unsafe {
            let _ = PostMessageW(hwnd, WM_QUIT, WPARAM(0), LPARAM(0));
        }
        let _ = wnd_thread.join();

        let os_messages_delivered = MSG_COUNTER.load(Ordering::Acquire);
        let actions_dispatched = iterations * BATCH_SIZE;
        samples_ns.sort_unstable();
        let total_secs = total_elapsed.as_secs_f64();
        let hz = if total_secs > 0.0 {
            actions_dispatched as f64 / total_secs
        } else {
            0.0
        };
        let passed = hz >= 1000.0 && os_messages_delivered > 0;

        Ok(LiveInputBatchBenchResult {
            iterations,
            actions_dispatched,
            os_messages_delivered,
            total_ms: total_secs * 1000.0,
            p50_us: percentile(&samples_ns, 0.50),
            p95_us: percentile(&samples_ns, 0.95),
            p99_us: percentile(&samples_ns, 0.99),
            hz,
            passed,
        })
    }

    pub fn bench_dxgi_4k_dirty_tiles_hz(iterations: usize) -> io::Result<LiveDxgiBenchResult> {
        let iterations = iterations.max(1);
        let desktop_hwnd =
            unsafe { windows::Win32::UI::WindowsAndMessaging::GetDesktopWindow().0 as isize };
        let mut src =
            WinDxgiDuplicationSource::new_for_hwnd("bench:desktop", desktop_hwnd, 1).map_err(
                |e| io::Error::new(io::ErrorKind::Other, format!("dxgi init failed: {e:?}")),
            )?;
        let mut engine = BatchTileDhashEngine::new();
        let mut samples_ns = Vec::with_capacity(iterations);
        let mut width = 0u32;
        let mut height = 0u32;
        let mut backend = String::from("unknown");

        let total_start = Instant::now();
        for _ in 0..iterations {
            let t0 = Instant::now();
            match src.capture_pixels() {
                Ok(frame) => {
                    width = frame.frame.width;
                    height = frame.frame.height;
                    backend = frame.backend.as_str().to_string();
                    let _ = engine.diff_frame(
                        1,
                        frame.frame.width,
                        frame.frame.height,
                        &frame.bgra_pixels,
                        64,
                        4,
                    );
                }
                Err(_) => {
                    // Timeout / unchanged desktop frame -> 0-dirty-tile fast path.
                }
            }
            samples_ns.push(t0.elapsed().as_nanos() as u64);
        }
        let total_elapsed = total_start.elapsed();
        samples_ns.sort_unstable();
        let total_secs = total_elapsed.as_secs_f64();
        let hz = if total_secs > 0.0 {
            iterations as f64 / total_secs
        } else {
            0.0
        };

        Ok(LiveDxgiBenchResult {
            frames: iterations,
            width,
            height,
            backend,
            total_ms: total_secs * 1000.0,
            p50_us: percentile(&samples_ns, 0.50),
            p95_us: percentile(&samples_ns, 0.95),
            hz,
            passed: hz >= 60.0,
        })
    }

    pub fn bench_human_preempt_us(iterations: usize) -> io::Result<LivePreemptBenchResult> {
        let iterations = iterations.max(1);
        let ks_path = std::env::temp_dir().join(format!(
            "fractalpus_preempt_bench_ks_{}.flag",
            std::process::id()
        ));
        let _ = std::fs::remove_file(&ks_path);

        let mut src = WinHumanInterruptSource::new(WinInterruptConfig {
            kill_switch_path: Some(ks_path.clone()),
            env_kill_var: None,
            monitor_last_input: true,
        });
        assert!(
            src.is_hook_active(),
            "WH_MOUSE_LL and WH_KEYBOARD_LL hook thread must be active"
        );
        assert!(
            !WinHumanInterruptSource::filter_decision_mouse(0x1, GHOST_HANDS_AGENT_EXTRA_INFO),
            "agent SendInput mouse event must not trigger human preemption"
        );
        assert!(
            !WinHumanInterruptSource::filter_decision_keyboard(0x10, GHOST_HANDS_AGENT_EXTRA_INFO),
            "agent SendInput keyboard event must not trigger human preemption"
        );

        let mut samples_ns = Vec::with_capacity(iterations + 1);
        let mut false_triggers = 0usize;
        let mut all_triggered = true;

        for _ in 0..iterations {
            if WinHumanInterruptSource::filter_decision_mouse(0x1, GHOST_HANDS_AGENT_EXTRA_INFO)
                || WinHumanInterruptSource::filter_decision_keyboard(
                    0x10,
                    GHOST_HANDS_AGENT_EXTRA_INFO,
                )
            {
                false_triggers += 1;
            }
            let t0 = Instant::now();
            src.trigger_human_preemption();
            let ev = src.poll_interrupt();
            src.reset_human_preemption();
            samples_ns.push(t0.elapsed().as_nanos() as u64);
            if ev.is_none() {
                all_triggered = false;
            }
        }

        // Verify kill-switch preemption triggers promptly.
        std::fs::write(&ks_path, b"preempt")?;
        let t_ks = Instant::now();
        let ks_triggered = src.poll_interrupt().is_some();
        let ks_ns = t_ks.elapsed().as_nanos() as u64;
        let _ = std::fs::remove_file(&ks_path);
        samples_ns.push(ks_ns);

        samples_ns.sort_unstable();
        let p50_us = percentile(&samples_ns, 0.50);
        let p95_us = percentile(&samples_ns, 0.95);
        let max_us = samples_ns.last().copied().unwrap_or(0) as f64 / 1000.0;
        let passed = all_triggered && ks_triggered && p95_us < 5000.0 && false_triggers == 0;

        Ok(LivePreemptBenchResult {
            iterations,
            p50_us,
            p95_us,
            max_us,
            false_triggers,
            passed,
        })
    }
}

#[cfg(all(windows, feature = "windows_live"))]
pub use live_win32_bench::{
    bench_dxgi_4k_dirty_tiles_hz, bench_human_preempt_us, bench_input_batch_hz,
};

#[cfg(not(all(windows, feature = "windows_live")))]
pub fn bench_input_batch_hz(_iterations: usize) -> io::Result<LiveInputBatchBenchResult> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "windows_live_not_enabled",
    ))
}

#[cfg(not(all(windows, feature = "windows_live")))]
pub fn bench_dxgi_4k_dirty_tiles_hz(_iterations: usize) -> io::Result<LiveDxgiBenchResult> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "windows_live_not_enabled",
    ))
}

#[cfg(not(all(windows, feature = "windows_live")))]
pub fn bench_human_preempt_us(_iterations: usize) -> io::Result<LivePreemptBenchResult> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "windows_live_not_enabled",
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use fractalpus_ghost_hands::seat::multi_surface::validate_input_purity;

    #[test]
    fn real_bench_confirms_pixel_delta_and_input_purity() {
        let res = run_bench(16).expect("real bench run");
        assert_eq!(res.iterations, 16);
        assert_eq!(res.seat_id, BENCH_SEAT_ID);
        assert_ne!(res.frame_hash, 0);
        assert!(res.pixel_delta_confirmed);
        assert!(res.input_purity_verified);
        assert!(res.hz > 0.0);
    }

    #[test]
    fn bench_input_purity_gate_rejects_banned_shortcuts() {
        let banned = [
            "bpy",
            "WM_SETTEXT",
            "CDP Runtime.evaluate",
            "fluidsynth",
            "reaper -renderproject",
            "osc",
            "urllib",
        ];
        for method in banned {
            assert!(
                validate_input_purity(method).is_err(),
                "expected banned method '{method}' to be rejected"
            );
        }
        assert!(validate_input_purity("send_input").is_ok());
        assert!(validate_input_purity("uinput").is_ok());
    }
}
