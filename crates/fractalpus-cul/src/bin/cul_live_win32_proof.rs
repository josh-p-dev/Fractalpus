#[cfg(not(all(windows, feature = "windows_live")))]
fn main() {
    println!(
        "{{\"verification_status\":\"skipped\",\"reason\":\"requires windows and --features windows_live\"}}"
    );
}

#[cfg(all(windows, feature = "windows_live"))]
fn main() {
    use std::ffi::c_void;
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::sync::{mpsc, Arc};
    use std::thread;
    use std::time::{Duration, Instant};

    use windows::core::w;
    use windows::Win32::Foundation::{HWND, LPARAM, LRESULT, POINT, WPARAM};
    use windows::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, DispatchMessageW, GetCursorPos, GetForegroundWindow,
        GetMessageW, GetWindowLongPtrW, PostMessageW, PostQuitMessage, RegisterClassW,
        SetWindowLongPtrW, TranslateMessage, CW_USEDEFAULT, GWLP_USERDATA, MSG, WM_CHAR,
        WM_CLOSE, WM_DESTROY, WM_LBUTTONDOWN, WM_LBUTTONUP, WNDCLASSW, WS_OVERLAPPEDWINDOW,
    };

    const NUM_WINDOWS: usize = 2;
    const ITERS_PER_WINDOW: u64 = 1000;
    const MK_LBUTTON: usize = 0x0001;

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

    let mut initial_cursor = POINT::default();
    let _ = unsafe { GetCursorPos(&mut initial_cursor) };
    let initial_fg = unsafe { GetForegroundWindow() };

    let hinstance = unsafe { GetModuleHandleW(None).expect("GetModuleHandleW failed") };
    let hinstance_raw = hinstance.0 as usize;
    let class_name = w!("FractalpusCulLiveWin32Proof");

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
            let thread_hinstance = windows::Win32::Foundation::HINSTANCE(hinstance_raw as *mut c_void);
            let hwnd = unsafe {
                CreateWindowExW(
                    Default::default(),
                    w!("FractalpusCulLiveWin32Proof"),
                    w!("Fractalpus CUL Live Proof"),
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

    let cursor_stolen = initial_cursor.x != final_cursor.x || initial_cursor.y != final_cursor.y;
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
