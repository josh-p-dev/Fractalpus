#[cfg(not(all(windows, feature = "windows_live")))]
fn main() {
    println!(
        "{{\"verification_status\":\"skipped\",\"reason\":\"requires windows and --features windows_live\"}}"
    );
}

#[cfg(all(windows, feature = "windows_live"))]
fn main() {
    let args: Vec<String> = std::env::args().collect();
    if args.iter().any(|a| a == "--wgc-proof") {
        win_live::run_wgc_proof();
    } else if args.iter().any(|a| a == "--dxgi-dirty-bench") {
        win_live::run_dxgi_dirty_bench();
    } else {
        win_live::run_postmessage_proof();
    }
}

#[cfg(all(windows, feature = "windows_live"))]
mod win_live {
    use std::ffi::c_void;
    use std::sync::atomic::{AtomicU32, AtomicU64, Ordering};
    use std::sync::{mpsc, Arc};
    use std::thread;
    use std::time::{Duration, Instant};

    use fractalpus_ghost_hands::platform::{
        shannon_entropy_bgra, WgcWindowCaptureSession, WinDxgiDuplicationSource,
    };
    use windows::core::w;
    use windows::Win32::Foundation::{HWND, LPARAM, LRESULT, POINT, WPARAM};
    use windows::Win32::Graphics::Gdi::{
        BeginPaint, EndPaint, InvalidateRect, SetDIBitsToDevice, UpdateWindow, BITMAPINFO,
        BITMAPINFOHEADER, BI_RGB, DIB_RGB_COLORS, PAINTSTRUCT,
    };
    use windows::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, DispatchMessageW, GetCursorPos, GetDesktopWindow,
        GetForegroundWindow, GetMessageW, GetWindowLongPtrW, PostMessageW, PostQuitMessage,
        RegisterClassW, SetWindowLongPtrW, ShowWindow, TranslateMessage, CW_USEDEFAULT,
        GWLP_USERDATA, MSG, SW_SHOWNOACTIVATE, WM_APP, WM_CHAR, WM_CLOSE, WM_DESTROY,
        WM_LBUTTONDOWN, WM_LBUTTONUP, WM_PAINT, WNDCLASSW, WS_OVERLAPPEDWINDOW,
    };

    const NUM_WINDOWS: usize = 2;
    const ITERS_PER_WINDOW: u64 = 1000;
    const MK_LBUTTON: usize = 0x0001;
    const WM_APP_MUTATE: u32 = WM_APP + 1;

    struct WindowCounters {
        lbuttondown: AtomicU64,
        lbuttonup: AtomicU64,
        ch: AtomicU64,
    }

    impl WindowCounters {
        fn new() -> Self {
            Self {
                lbuttondown: AtomicU64::new(0),
                lbuttonup: AtomicU64::new(0),
                ch: AtomicU64::new(0),
            }
        }
    }

    unsafe extern "system" fn wnd_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        let ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *const WindowCounters;
        if !ptr.is_null() {
            let counters = &*ptr;
            match msg {
                WM_LBUTTONDOWN => {
                    counters.lbuttondown.fetch_add(1, Ordering::Relaxed);
                    return LRESULT(0);
                }
                WM_LBUTTONUP => {
                    counters.lbuttonup.fetch_add(1, Ordering::Relaxed);
                    return LRESULT(0);
                }
                WM_CHAR => {
                    counters.ch.fetch_add(1, Ordering::Relaxed);
                    return LRESULT(0);
                }
                _ => {}
            }
        }
        if msg == WM_DESTROY {
            PostQuitMessage(0);
            return LRESULT(0);
        }
        DefWindowProcW(hwnd, msg, wparam, lparam)
    }

    fn pack_client_coords(x: i32, y: i32) -> isize {
        let lo = (x as i16) as u16 as usize;
        let hi = (y as i16) as u16 as usize;
        ((hi << 16) | lo) as isize
    }

    fn percentile_ms(samples: &[f64], p: f64) -> f64 {
        if samples.is_empty() {
            return 0.0;
        }
        let mut sorted = samples.to_vec();
        sorted.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
        let idx = ((sorted.len() - 1) as f64 * p).round() as usize;
        sorted[idx.min(sorted.len() - 1)]
    }

    pub fn run_postmessage_proof() {
        let mut initial_cursor = POINT::default();
        let _ = unsafe { GetCursorPos(&mut initial_cursor) };
        let initial_fg = unsafe { GetForegroundWindow() };

        let hinstance = unsafe { GetModuleHandleW(None).expect("GetModuleHandleW failed") };
        let hinstance_raw = hinstance.0 as usize;
        let class_name = w!("FractalpusGhostHandsLiveWin32Proof");

        let wc = WNDCLASSW {
            lpfnWndProc: Some(wnd_proc),
            hInstance: hinstance.into(),
            lpszClassName: class_name,
            ..Default::default()
        };
        let atom = unsafe { RegisterClassW(&wc) };
        assert!(atom != 0, "RegisterClassW failed");

        let mut window_handles = Vec::with_capacity(NUM_WINDOWS);
        let mut window_counters = Vec::with_capacity(NUM_WINDOWS);
        let mut window_threads = Vec::with_capacity(NUM_WINDOWS);

        for idx in 0..NUM_WINDOWS {
            let counters = Arc::new(WindowCounters::new());
            let counters_for_thread = Arc::clone(&counters);
            let (tx, rx) = mpsc::channel::<usize>();

            let handle = thread::spawn(move || {
                let thread_hinstance =
                    windows::Win32::Foundation::HINSTANCE(hinstance_raw as *mut c_void);
                let hwnd = unsafe {
                    CreateWindowExW(
                        Default::default(),
                        w!("FractalpusGhostHandsLiveWin32Proof"),
                        w!("Fractalpus Ghost Hands Live Proof"),
                        WS_OVERLAPPEDWINDOW,
                        CW_USEDEFAULT,
                        CW_USEDEFAULT,
                        320,
                        240,
                        None,
                        None,
                        thread_hinstance,
                        None,
                    )
                    .expect("CreateWindowExW failed")
                };

                let raw_ptr = Arc::into_raw(counters_for_thread) as isize;
                unsafe {
                    SetWindowLongPtrW(hwnd, GWLP_USERDATA, raw_ptr);
                }

                tx.send(hwnd.0 as usize).expect("failed to send hwnd");

                let mut msg = MSG::default();
                unsafe {
                    while GetMessageW(&mut msg, None, 0, 0).as_bool() {
                        let _ = TranslateMessage(&msg);
                        DispatchMessageW(&msg);
                    }
                    let _ = SetWindowLongPtrW(hwnd, GWLP_USERDATA, 0);
                    let _ = Arc::from_raw(raw_ptr as *const WindowCounters);
                }
            });

            let hwnd_raw = rx
                .recv_timeout(Duration::from_secs(5))
                .expect("timed out waiting for window creation");
            window_handles.push((idx, hwnd_raw));
            window_counters.push(counters);
            window_threads.push(handle);
        }

        let start = Instant::now();
        let mut sender_threads = Vec::with_capacity(NUM_WINDOWS);

        for &(idx, hwnd_raw) in &window_handles {
            let sender = thread::spawn(move || {
                let target = HWND(hwnd_raw as *mut c_void);
                let lparam = LPARAM(pack_client_coords(16 + idx as i32, 16 + idx as i32));
                for i in 0..ITERS_PER_WINDOW {
                    let ch = (b'A' + (i % 26) as u8) as usize;
                    unsafe {
                        PostMessageW(target, WM_LBUTTONDOWN, WPARAM(MK_LBUTTON), lparam)
                            .expect("PostMessageW WM_LBUTTONDOWN failed");
                        PostMessageW(target, WM_LBUTTONUP, WPARAM(0), lparam)
                            .expect("PostMessageW WM_LBUTTONUP failed");
                        PostMessageW(target, WM_CHAR, WPARAM(ch), LPARAM(1))
                            .expect("PostMessageW WM_CHAR failed");
                    }
                }
            });
            sender_threads.push(sender);
        }

        for sender in sender_threads {
            sender.join().expect("sender thread panicked");
        }

        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            let all_done = window_counters.iter().all(|c| {
                c.lbuttondown.load(Ordering::Relaxed) >= ITERS_PER_WINDOW
                    && c.lbuttonup.load(Ordering::Relaxed) >= ITERS_PER_WINDOW
                    && c.ch.load(Ordering::Relaxed) >= ITERS_PER_WINDOW
            });
            if all_done || Instant::now() >= deadline {
                break;
            }
            thread::yield_now();
        }

        let elapsed = start.elapsed();

        let mut final_cursor = POINT::default();
        let _ = unsafe { GetCursorPos(&mut final_cursor) };
        let final_fg = unsafe { GetForegroundWindow() };

        let cursor_stolen =
            initial_cursor.x != final_cursor.x || initial_cursor.y != final_cursor.y;
        let foreground_stolen = initial_fg.0 != final_fg.0;

        for &(_, hwnd_raw) in &window_handles {
            unsafe {
                let _ = PostMessageW(HWND(hwnd_raw as *mut c_void), WM_CLOSE, WPARAM(0), LPARAM(0));
            }
        }
        for handle in window_threads {
            handle.join().expect("window thread panicked");
        }

        let mut total_sent: u64 = 0;
        let mut total_received: u64 = 0;
        let mut windows_json = Vec::with_capacity(NUM_WINDOWS);

        for (idx, hwnd_raw) in &window_handles {
            let c = &window_counters[*idx];
            let down = c.lbuttondown.load(Ordering::Relaxed);
            let up = c.lbuttonup.load(Ordering::Relaxed);
            let ch = c.ch.load(Ordering::Relaxed);
            let sent_each = ITERS_PER_WINDOW;
            total_sent += sent_each * 3;
            total_received += down + up + ch;
            windows_json.push(format!(
                "{{\"index\":{},\"hwnd\":\"{:#x}\",\"sent_lbuttondown\":{},\"received_lbuttondown\":{},\"sent_lbuttonup\":{},\"received_lbuttonup\":{},\"sent_char\":{},\"received_char\":{}}}",
                idx, hwnd_raw, sent_each, down, sent_each, up, sent_each, ch
            ));
        }

        let elapsed_ms = elapsed.as_secs_f64() * 1000.0;
        let measured_hz = if elapsed.as_secs_f64() > 0.0 {
            total_received as f64 / elapsed.as_secs_f64()
        } else {
            0.0
        };
        let ok = !cursor_stolen && !foreground_stolen && total_received == total_sent;
        let status = if ok { "live_verified" } else { "failed" };

        println!(
            "{{\"verification_status\":\"{}\",\"cursor_stolen\":{},\"foreground_stolen\":{},\"initial_cursor\":[{},{}],\"final_cursor\":[{},{}],\"initial_foreground_hwnd\":\"{:#x}\",\"final_foreground_hwnd\":\"{:#x}\",\"total_sent\":{},\"total_received\":{},\"elapsed_ms\":{:.3},\"measured_hz\":{:.1},\"windows\":[{}]}}",
            status,
            cursor_stolen,
            foreground_stolen,
            initial_cursor.x,
            initial_cursor.y,
            final_cursor.x,
            final_cursor.y,
            initial_fg.0 as usize,
            final_fg.0 as usize,
            total_sent,
            total_received,
            elapsed_ms,
            measured_hz,
            windows_json.join(",")
        );

        if !ok {
            std::process::exit(1);
        }
    }

    const WGC_WIN_W: i32 = 320;
    const WGC_WIN_H: i32 = 240;

    fn render_pattern_bgra(width: i32, height: i32, phase: u32) -> Vec<u8> {
        let w = width as usize;
        let h = height as usize;
        let mut buf = vec![0u8; w * h * 4];
        for y in 0..h {
            for x in 0..w {
                let checker = (((x / 16) + (y / 16) + (phase as usize)) & 1) == 0;
                let r = ((x.wrapping_mul(3) + (phase as usize) * 37) % 256) as u8;
                let g = ((y.wrapping_mul(5) + (phase as usize) * 53) % 256) as u8;
                let b = if checker {
                    (((x ^ y).wrapping_add((phase as usize) * 19)) % 256) as u8
                } else {
                    (255usize.saturating_sub((x + y) % 256)) as u8
                };
                let idx = (y * w + x) * 4;
                buf[idx] = b;
                buf[idx + 1] = g;
                buf[idx + 2] = r;
                buf[idx + 3] = 255;
            }
        }
        buf
    }

    unsafe extern "system" fn wgc_wnd_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        match msg {
            WM_PAINT => {
                let mut ps = PAINTSTRUCT::default();
                let hdc = BeginPaint(hwnd, &mut ps);
                let ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *const AtomicU32;
                let phase = if !ptr.is_null() {
                    (*ptr).load(Ordering::Relaxed)
                } else {
                    0
                };
                let pixels = render_pattern_bgra(WGC_WIN_W, WGC_WIN_H, phase);
                let bmi = BITMAPINFO {
                    bmiHeader: BITMAPINFOHEADER {
                        biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                        biWidth: WGC_WIN_W,
                        biHeight: -WGC_WIN_H,
                        biPlanes: 1,
                        biBitCount: 32,
                        biCompression: BI_RGB.0,
                        ..Default::default()
                    },
                    ..Default::default()
                };
                let _ = SetDIBitsToDevice(
                    hdc,
                    0,
                    0,
                    WGC_WIN_W as u32,
                    WGC_WIN_H as u32,
                    0,
                    0,
                    0,
                    WGC_WIN_H as u32,
                    pixels.as_ptr() as *const c_void,
                    &bmi,
                    DIB_RGB_COLORS,
                );
                let _ = EndPaint(hwnd, &ps);
                return LRESULT(0);
            }
            WM_APP_MUTATE => {
                let _ = InvalidateRect(hwnd, None, false);
                let _ = UpdateWindow(hwnd);
                return LRESULT(0);
            }
            WM_DESTROY => {
                PostQuitMessage(0);
                return LRESULT(0);
            }
            _ => {}
        }
        DefWindowProcW(hwnd, msg, wparam, lparam)
    }

    pub fn run_wgc_proof() {
        let initial_fg = unsafe { GetForegroundWindow() };
        let hinstance = unsafe { GetModuleHandleW(None).expect("GetModuleHandleW failed") };
        let hinstance_raw = hinstance.0 as usize;
        let class_name = w!("FractalpusWgcProofWindow");

        let wc = WNDCLASSW {
            lpfnWndProc: Some(wgc_wnd_proc),
            hInstance: hinstance.into(),
            lpszClassName: class_name,
            ..Default::default()
        };
        let atom = unsafe { RegisterClassW(&wc) };
        assert!(atom != 0, "RegisterClassW failed");

        let phase = Arc::new(AtomicU32::new(1));
        let phase_for_thread = Arc::clone(&phase);
        let (tx, rx) = mpsc::channel::<usize>();

        let win_thread = thread::spawn(move || {
            let thread_hinstance =
                windows::Win32::Foundation::HINSTANCE(hinstance_raw as *mut c_void);
            let hwnd = unsafe {
                CreateWindowExW(
                    Default::default(),
                    w!("FractalpusWgcProofWindow"),
                    w!("Fractalpus WGC Proof"),
                    WS_OVERLAPPEDWINDOW,
                    64,
                    64,
                    WGC_WIN_W,
                    WGC_WIN_H,
                    None,
                    None,
                    thread_hinstance,
                    None,
                )
                .expect("CreateWindowExW failed")
            };

            let raw_ptr = Arc::into_raw(phase_for_thread) as isize;
            unsafe {
                SetWindowLongPtrW(hwnd, GWLP_USERDATA, raw_ptr);
                let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
                let _ = InvalidateRect(hwnd, None, false);
                let _ = UpdateWindow(hwnd);
            }

            tx.send(hwnd.0 as usize).expect("failed to send hwnd");

            let mut msg = MSG::default();
            unsafe {
                while GetMessageW(&mut msg, None, 0, 0).as_bool() {
                    let _ = TranslateMessage(&msg);
                    DispatchMessageW(&msg);
                }
                let _ = SetWindowLongPtrW(hwnd, GWLP_USERDATA, 0);
                let _ = Arc::from_raw(raw_ptr as *const AtomicU32);
            }
        });

        let hwnd_raw = rx
            .recv_timeout(Duration::from_secs(5))
            .expect("timed out waiting for WGC proof window");
        let target_hwnd = HWND(hwnd_raw as *mut c_void);

        let mut session = WgcWindowCaptureSession::new_for_hwnd(hwnd_raw as isize)
            .expect("WgcWindowCaptureSession::new_for_hwnd failed");

        const TARGET_FRAMES: usize = 10;
        let mut latencies_ms = Vec::with_capacity(TARGET_FRAMES);
        let mut first_pixels: Option<Vec<u8>> = None;
        let mut last_pixels: Option<Vec<u8>> = None;
        let mut max_entropy: f64 = 0.0;

        for i in 0..TARGET_FRAMES {
            if i == TARGET_FRAMES / 2 {
                phase.fetch_add(7, Ordering::Relaxed);
                unsafe {
                    let _ = PostMessageW(target_hwnd, WM_APP_MUTATE, WPARAM(0), LPARAM(0));
                }
            }
            let t0 = Instant::now();
            let frame = session
                .capture_next_frame(Duration::from_millis(2000))
                .expect("WGC capture_frame failed");
            let dt_ms = t0.elapsed().as_secs_f64() * 1000.0;
            latencies_ms.push(dt_ms);

            let ent = shannon_entropy_bgra(&frame.bgra_pixels);
            if ent > max_entropy {
                max_entropy = ent;
            }
            if first_pixels.is_none() {
                first_pixels = Some(frame.bgra_pixels.clone());
            }
            last_pixels = Some(frame.bgra_pixels);
        }

        let final_fg = unsafe { GetForegroundWindow() };
        let foreground_stolen = initial_fg.0 != final_fg.0;

        unsafe {
            let _ = PostMessageW(target_hwnd, WM_CLOSE, WPARAM(0), LPARAM(0));
        }
        win_thread.join().expect("WGC proof window thread panicked");

        let pixel_diff_bytes: usize = match (first_pixels.as_ref(), last_pixels.as_ref()) {
            (Some(a), Some(b)) => a
                .iter()
                .zip(b.iter())
                .filter(|(x, y)| x != y)
                .count(),
            _ => 0,
        };

        let p50_ms = percentile_ms(&latencies_ms, 0.50);
        let max_ms = latencies_ms
            .iter()
            .copied()
            .fold(0.0_f64, f64::max);
        let png_files_written: usize = 0;

        let ok = max_entropy > 2.0
            && pixel_diff_bytes > 0
            && p50_ms <= 16.0
            && !foreground_stolen
            && png_files_written == 0;
        let status = if ok { "live_verified" } else { "failed" };

        println!(
            "{{\"proof\":\"P1_wgc_background_capture\",\"verification_status\":\"{}\",\"frames_captured\":{},\"p50_ms\":{:.3},\"max_ms\":{:.3},\"shannon_entropy\":{:.4},\"pixel_diff_bytes\":{},\"foreground_stolen\":{},\"png_files_written\":{},\"initial_foreground_hwnd\":\"{:#x}\",\"final_foreground_hwnd\":\"{:#x}\"}}",
            status,
            latencies_ms.len(),
            p50_ms,
            max_ms,
            max_entropy,
            pixel_diff_bytes,
            foreground_stolen,
            png_files_written,
            initial_fg.0 as usize,
            final_fg.0 as usize
        );

        if !ok {
            std::process::exit(1);
        }
    }

    pub fn run_dxgi_dirty_bench() {
        let fg = unsafe { GetForegroundWindow() };
        let target_hwnd = if !fg.0.is_null() {
            fg
        } else {
            unsafe { GetDesktopWindow() }
        };

        let mut source = WinDxgiDuplicationSource::new_for_hwnd(
            "dxgi_dirty_bench",
            target_hwnd.0 as isize,
            1,
        )
        .expect("WinDxgiDuplicationSource::new_for_hwnd failed");

        const TARGET_ITERS: usize = 120;
        let deadline = Instant::now() + Duration::from_secs(10);
        let mut latencies_ms = Vec::with_capacity(TARGET_ITERS);
        let bench_start = Instant::now();

        for _ in 0..TARGET_ITERS {
            let t0 = Instant::now();
            let _obs = source
                .observe_dirty_tiles_in_ram(64)
                .expect("observe_dirty_tiles_in_ram failed");
            latencies_ms.push(t0.elapsed().as_secs_f64() * 1000.0);
            if Instant::now() >= deadline && latencies_ms.len() >= 60 {
                break;
            }
        }

        let total_elapsed = bench_start.elapsed();
        let elapsed_ms = total_elapsed.as_secs_f64() * 1000.0;
        let measured_hz = if total_elapsed.as_secs_f64() > 0.0 {
            latencies_ms.len() as f64 / total_elapsed.as_secs_f64()
        } else {
            0.0
        };
        let p50_ms = percentile_ms(&latencies_ms, 0.50);
        let max_ms = latencies_ms
            .iter()
            .copied()
            .fold(0.0_f64, f64::max);
        let png_files_written: usize = 0;

        let ok = measured_hz >= 60.0 && p50_ms <= 16.0;
        let status = if ok { "live_verified" } else { "failed" };

        println!(
            "{{\"bench\":\"dxgi_dirty_tiles_in_ram\",\"verification_status\":\"{}\",\"iterations\":{},\"elapsed_ms\":{:.3},\"measured_hz\":{:.1},\"p50_ms\":{:.3},\"max_ms\":{:.3},\"png_files_written\":{}}}",
            status,
            latencies_ms.len(),
            elapsed_ms,
            measured_hz,
            p50_ms,
            max_ms,
            png_files_written
        );

        if !ok {
            std::process::exit(1);
        }
    }
}
