//! Visible Win32 `SW_SHOWNOACTIVATE` comparison probe:
//! `PostMessageW` (`BM_CLICK` on `BUTTON`, `WM_CHAR` on `EDIT`) vs
//! UI Automation `InvokePattern` on `BUTTON`.
//!
//! Run without `windows_live` (`PostMessageW` only, UIA skipped):
//! ```sh
//! cargo test --manifest-path crates/fractalpus-ghost-hands/Cargo.toml --test visible_hwnd_probe -- --nocapture
//! ```
//!
//! Run with `windows_live` (includes live UIA `InvokePattern` comparison):
//! ```sh
//! cargo test --manifest-path crates/fractalpus-ghost-hands/Cargo.toml --features windows_live --test visible_hwnd_probe -- --nocapture
//! ```

#[test]
fn visible_hwnd_probe_compiles_offline() {
    // Ensures the integration test target compiles and passes on non-Windows hosts.
    assert!(true);
}

#[cfg(windows)]
mod probe {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::ptr;
    use std::sync::atomic::{AtomicBool, AtomicIsize, AtomicU32, AtomicU64, Ordering};
    use std::sync::Arc;
    use std::thread;
    use std::time::{Duration, Instant};

    type Hwnd = isize;
    type Hinstance = isize;
    type Hmenu = isize;
    type Hbrush = isize;
    type Hcursor = isize;
    type Hicon = isize;
    type Wparam = usize;
    type Lparam = isize;
    type Lresult = isize;

    const WS_OVERLAPPEDWINDOW: u32 = 0x00CF_0000;
    const WS_VISIBLE: u32 = 0x1000_0000;
    const WS_CHILD: u32 = 0x4000_0000;
    const WS_BORDER: u32 = 0x0080_0000;
    const BS_PUSHBUTTON: u32 = 0x0000_0000;
    const ES_AUTOHSCROLL: u32 = 0x0080;
    const SW_SHOWNOACTIVATE: i32 = 4;
    const PM_REMOVE: u32 = 0x0001;
    const WM_COMMAND: u32 = 0x0111;
    const WM_DESTROY: u32 = 0x0002;
    const WM_CHAR: u32 = 0x0102;
    const BM_CLICK: u32 = 0x00F5;
    const BN_CLICKED: u32 = 0;
    const GWLP_USERDATA: i32 = -21;

    const ID_BUTTON: isize = 1001;
    const ID_EDIT: isize = 1002;

    #[repr(C)]
    #[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
    struct Point {
        x: i32,
        y: i32,
    }

    #[repr(C)]
    struct Msg {
        hwnd: Hwnd,
        message: u32,
        wparam: Wparam,
        lparam: Lparam,
        time: u32,
        pt: Point,
    }

    type WndProcFn = unsafe extern "system" fn(Hwnd, u32, Wparam, Lparam) -> Lresult;

    #[repr(C)]
    struct WndClassW {
        style: u32,
        lpfn_wnd_proc: WndProcFn,
        cb_cls_extra: i32,
        cb_wnd_extra: i32,
        h_instance: Hinstance,
        h_icon: Hicon,
        h_cursor: Hcursor,
        hbr_background: Hbrush,
        lpsz_menu_name: *const u16,
        lpsz_class_name: *const u16,
    }

    #[link(name = "user32")]
    extern "system" {
        fn RegisterClassW(lp_wnd_class: *const WndClassW) -> u16;
        fn UnregisterClassW(lp_class_name: *const u16, h_instance: Hinstance) -> i32;
        fn CreateWindowExW(
            dw_ex_style: u32,
            lp_class_name: *const u16,
            lp_window_name: *const u16,
            dw_style: u32,
            x: i32,
            y: i32,
            n_width: i32,
            n_height: i32,
            hwnd_parent: Hwnd,
            h_menu: Hmenu,
            h_instance: Hinstance,
            lp_param: *mut std::ffi::c_void,
        ) -> Hwnd;
        fn DestroyWindow(hwnd: Hwnd) -> i32;
        fn DefWindowProcW(hwnd: Hwnd, msg: u32, wparam: Wparam, lparam: Lparam) -> Lresult;
        fn ShowWindow(hwnd: Hwnd, n_cmd_show: i32) -> i32;
        fn PeekMessageW(
            lp_msg: *mut Msg,
            hwnd: Hwnd,
            w_msg_filter_min: u32,
            w_msg_filter_max: u32,
            w_remove_msg: u32,
        ) -> i32;
        fn TranslateMessage(lp_msg: *const Msg) -> i32;
        fn DispatchMessageW(lp_msg: *const Msg) -> Lresult;
        fn SetWindowLongPtrW(hwnd: Hwnd, n_index: i32, dw_new_long: isize) -> isize;
        fn GetWindowLongPtrW(hwnd: Hwnd, n_index: i32) -> isize;
        fn PostQuitMessage(n_exit_code: i32);
        fn PostMessageW(hwnd: Hwnd, msg: u32, wparam: Wparam, lparam: Lparam) -> i32;
        fn GetWindowTextLengthW(hwnd: Hwnd) -> i32;
        fn GetCursorPos(lp_point: *mut Point) -> i32;
        fn GetForegroundWindow() -> Hwnd;
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn GetModuleHandleW(lp_module_name: *const u16) -> Hinstance;
    }

    fn wide(s: &str) -> Vec<u16> {
        OsStr::new(s)
            .encode_wide()
            .chain(std::iter::once(0))
            .collect()
    }

    static CLASS_COUNTER: AtomicU64 = AtomicU64::new(1);

    struct SharedState {
        button_clicks: AtomicU32,
        parent_hwnd: AtomicIsize,
        button_hwnd: AtomicIsize,
        edit_hwnd: AtomicIsize,
        ready: AtomicBool,
        stop: AtomicBool,
    }

    unsafe extern "system" fn wnd_proc(
        hwnd: Hwnd,
        msg: u32,
        wparam: Wparam,
        lparam: Lparam,
    ) -> Lresult {
        let state_ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *const SharedState;
        match msg {
            WM_COMMAND => {
                let ctrl_id = (wparam & 0xFFFF) as isize;
                let notify_code = ((wparam >> 16) & 0xFFFF) as u32;
                if ctrl_id == ID_BUTTON && notify_code == BN_CLICKED && !state_ptr.is_null() {
                    (*state_ptr).button_clicks.fetch_add(1, Ordering::SeqCst);
                }
                0
            }
            WM_DESTROY => {
                PostQuitMessage(0);
                0
            }
            _ => DefWindowProcW(hwnd, msg, wparam, lparam),
        }
    }

    struct UiThreadGuard {
        state: Arc<SharedState>,
        handle: Option<thread::JoinHandle<()>>,
    }

    impl UiThreadGuard {
        fn spawn() -> Self {
            let state = Arc::new(SharedState {
                button_clicks: AtomicU32::new(0),
                parent_hwnd: AtomicIsize::new(0),
                button_hwnd: AtomicIsize::new(0),
                edit_hwnd: AtomicIsize::new(0),
                ready: AtomicBool::new(false),
                stop: AtomicBool::new(false),
            });
            let thread_state = Arc::clone(&state);
            let handle = thread::spawn(move || unsafe {
                let id = CLASS_COUNTER.fetch_add(1, Ordering::SeqCst);
                let class_name = format!("FractalpusGhostHandsVisibleProbe_{id}");
                let class_name_w = wide(&class_name);
                let title_w = wide("Fractalpus Ghost Hands Visible HWND Probe");
                let btn_class_w = wide("BUTTON");
                let btn_text_w = wide("Probe Button");
                let edit_class_w = wide("EDIT");
                let edit_text_w = wide("");

                let hinstance = GetModuleHandleW(ptr::null());
                let wc = WndClassW {
                    style: 0,
                    lpfn_wnd_proc: wnd_proc,
                    cb_cls_extra: 0,
                    cb_wnd_extra: 0,
                    h_instance: hinstance,
                    h_icon: 0,
                    h_cursor: 0,
                    hbr_background: 0,
                    lpsz_menu_name: ptr::null(),
                    lpsz_class_name: class_name_w.as_ptr(),
                };
                let atom = RegisterClassW(&wc);
                assert_ne!(atom, 0, "RegisterClassW failed for {class_name}");

                let parent = CreateWindowExW(
                    0,
                    class_name_w.as_ptr(),
                    title_w.as_ptr(),
                    WS_OVERLAPPEDWINDOW,
                    120,
                    120,
                    360,
                    200,
                    0,
                    0,
                    hinstance,
                    ptr::null_mut(),
                );
                assert_ne!(parent, 0, "CreateWindowExW parent failed");

                let raw_state = Arc::into_raw(Arc::clone(&thread_state));
                SetWindowLongPtrW(parent, GWLP_USERDATA, raw_state as isize);

                let button = CreateWindowExW(
                    0,
                    btn_class_w.as_ptr(),
                    btn_text_w.as_ptr(),
                    WS_CHILD | WS_VISIBLE | BS_PUSHBUTTON,
                    20,
                    20,
                    140,
                    32,
                    parent,
                    ID_BUTTON,
                    hinstance,
                    ptr::null_mut(),
                );
                assert_ne!(button, 0, "CreateWindowExW BUTTON failed");

                let edit = CreateWindowExW(
                    0,
                    edit_class_w.as_ptr(),
                    edit_text_w.as_ptr(),
                    WS_CHILD | WS_VISIBLE | WS_BORDER | ES_AUTOHSCROLL,
                    20,
                    70,
                    260,
                    28,
                    parent,
                    ID_EDIT,
                    hinstance,
                    ptr::null_mut(),
                );
                assert_ne!(edit, 0, "CreateWindowExW EDIT failed");

                ShowWindow(parent, SW_SHOWNOACTIVATE);

                thread_state.parent_hwnd.store(parent, Ordering::SeqCst);
                thread_state.button_hwnd.store(button, Ordering::SeqCst);
                thread_state.edit_hwnd.store(edit, Ordering::SeqCst);
                thread_state.ready.store(true, Ordering::SeqCst);

                let mut msg = std::mem::zeroed::<Msg>();
                while !thread_state.stop.load(Ordering::SeqCst) {
                    while PeekMessageW(&mut msg, 0, 0, 0, PM_REMOVE) != 0 {
                        TranslateMessage(&msg);
                        DispatchMessageW(&msg);
                    }
                    thread::sleep(Duration::from_millis(1));
                }

                let raw_state = GetWindowLongPtrW(parent, GWLP_USERDATA) as *const SharedState;
                if !raw_state.is_null() {
                    SetWindowLongPtrW(parent, GWLP_USERDATA, 0);
                    drop(Arc::from_raw(raw_state));
                }
                DestroyWindow(parent);
                UnregisterClassW(class_name_w.as_ptr(), hinstance);
            });

            let deadline = Instant::now() + Duration::from_secs(5);
            while !state.ready.load(Ordering::SeqCst) {
                assert!(Instant::now() < deadline, "UI thread failed to initialize");
                thread::sleep(Duration::from_millis(5));
            }

            Self {
                state,
                handle: Some(handle),
            }
        }
    }

    impl Drop for UiThreadGuard {
        fn drop(&mut self) {
            self.state.stop.store(true, Ordering::SeqCst);
            if let Some(h) = self.handle.take() {
                let _ = h.join();
            }
        }
    }

    fn snapshot() -> (Point, Hwnd) {
        let mut pt = Point::default();
        let fg = unsafe {
            let ok = GetCursorPos(&mut pt);
            assert_ne!(ok, 0, "GetCursorPos failed");
            GetForegroundWindow()
        };
        (pt, fg)
    }

    fn percentile_us(sorted_us: &[u64], pct: f64) -> u64 {
        if sorted_us.is_empty() {
            return 0;
        }
        let idx = ((sorted_us.len() as f64 - 1.0) * pct).round() as usize;
        sorted_us[idx.min(sorted_us.len() - 1)]
    }

    fn print_stats(
        label: &str,
        iterations: usize,
        elapsed: Duration,
        latencies_us: &mut [u64],
        cursor_stolen_count: usize,
        foreground_stolen_count: usize,
    ) {
        latencies_us.sort_unstable();
        let p50 = percentile_us(latencies_us, 0.50);
        let p95 = percentile_us(latencies_us, 0.95);
        let p99 = percentile_us(latencies_us, 0.99);
        let hz = if elapsed.as_secs_f64() > 0.0 {
            iterations as f64 / elapsed.as_secs_f64()
        } else {
            0.0
        };
        println!("{label}:");
        println!("  iterations={iterations}");
        println!("  elapsed_ms={:.3}", elapsed.as_secs_f64() * 1000.0);
        println!("  throughput_hz={hz:.2}");
        println!("  p50_us={p50}");
        println!("  p95_us={p95}");
        println!("  p99_us={p99}");
        println!("  cursor_stolen={}", cursor_stolen_count > 0);
        println!("  cursor_stolen_count={cursor_stolen_count}");
        println!("  foreground_stolen={}", foreground_stolen_count > 0);
        println!("  foreground_stolen_count={foreground_stolen_count}");
    }

    #[test]
    fn probe_visible_hwnd_postmessage_vs_uia() {
        const ITERATIONS: usize = 50;

        let ui = UiThreadGuard::spawn();
        let parent_hwnd = ui.state.parent_hwnd.load(Ordering::SeqCst);
        let button_hwnd = ui.state.button_hwnd.load(Ordering::SeqCst);
        let edit_hwnd = ui.state.edit_hwnd.load(Ordering::SeqCst);

        println!("VISIBLE_HWND_PROBE_META:");
        println!("  parent_hwnd={parent_hwnd:#x}");
        println!("  button_hwnd={button_hwnd:#x}");
        println!("  edit_hwnd={edit_hwnd:#x}");
        println!("  show_mode=SW_SHOWNOACTIVATE");

        // 1. PostMessageW(BM_CLICK) on BUTTON
        let mut bm_lat = Vec::with_capacity(ITERATIONS);
        let mut bm_cursor_stolen = 0usize;
        let mut bm_fg_stolen = 0usize;
        let bm_start = Instant::now();
        for _ in 0..ITERATIONS {
            let (c_before, fg_before) = snapshot();
            let t0 = Instant::now();
            let ok = unsafe { PostMessageW(button_hwnd, BM_CLICK, 0, 0) };
            let dt = t0.elapsed();
            let (c_after, fg_after) = snapshot();
            assert_ne!(ok, 0, "PostMessageW(BM_CLICK) failed");
            bm_lat.push(dt.as_micros() as u64);
            if c_before != c_after {
                bm_cursor_stolen += 1;
            }
            if fg_after == parent_hwnd && fg_before != parent_hwnd {
                bm_fg_stolen += 1;
            }
        }
        let bm_elapsed = bm_start.elapsed();
        let deadline = Instant::now() + Duration::from_secs(2);
        while ui.state.button_clicks.load(Ordering::SeqCst) < ITERATIONS as u32
            && Instant::now() < deadline
        {
            thread::sleep(Duration::from_millis(5));
        }
        let bm_clicks = ui.state.button_clicks.load(Ordering::SeqCst);
        print_stats(
            "POSTMESSAGE_BM_CLICK_TELEMETRY",
            ITERATIONS,
            bm_elapsed,
            &mut bm_lat,
            bm_cursor_stolen,
            bm_fg_stolen,
        );
        println!("  button_clicks={bm_clicks}");
        assert!(
            bm_clicks >= ITERATIONS as u32,
            "expected at least {ITERATIONS} BN_CLICKED from PostMessageW(BM_CLICK), got {bm_clicks}"
        );

        // 2. PostMessageW(WM_CHAR) on EDIT
        let mut char_lat = Vec::with_capacity(ITERATIONS);
        let mut char_cursor_stolen = 0usize;
        let mut char_fg_stolen = 0usize;
        let char_start = Instant::now();
        for i in 0..ITERATIONS {
            let ch = (b'a' + (i % 26) as u8) as usize;
            let (c_before, fg_before) = snapshot();
            let t0 = Instant::now();
            let ok = unsafe { PostMessageW(edit_hwnd, WM_CHAR, ch, 0) };
            let dt = t0.elapsed();
            let (c_after, fg_after) = snapshot();
            assert_ne!(ok, 0, "PostMessageW(WM_CHAR) failed");
            char_lat.push(dt.as_micros() as u64);
            if c_before != c_after {
                char_cursor_stolen += 1;
            }
            if fg_after == parent_hwnd && fg_before != parent_hwnd {
                char_fg_stolen += 1;
            }
        }
        let char_elapsed = char_start.elapsed();
        let deadline = Instant::now() + Duration::from_secs(2);
        let mut edit_len = 0i32;
        while Instant::now() < deadline {
            edit_len = unsafe { GetWindowTextLengthW(edit_hwnd) };
            if edit_len >= ITERATIONS as i32 {
                break;
            }
            thread::sleep(Duration::from_millis(5));
        }
        print_stats(
            "POSTMESSAGE_WM_CHAR_TELEMETRY",
            ITERATIONS,
            char_elapsed,
            &mut char_lat,
            char_cursor_stolen,
            char_fg_stolen,
        );
        println!("  edit_len={edit_len}");

        // 3. UIA InvokePattern on BUTTON (when windows_live feature is enabled)
        #[cfg(feature = "windows_live")]
        {
            use windows::Win32::Foundation::HWND;
            use windows::Win32::System::Com::{
                CoCreateInstance, CoInitializeEx, CoUninitialize, CLSCTX_INPROC_SERVER,
                COINIT_MULTITHREADED,
            };
            use windows::Win32::UI::Accessibility::{
                CUIAutomation, IUIAutomation, IUIAutomationInvokePattern, UIA_InvokePatternId,
            };

            let clicks_before_uia = ui.state.button_clicks.load(Ordering::SeqCst);
            let hr = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
            assert!(hr.is_ok(), "CoInitializeEx failed: {hr:?}");

            let uia_res = (|| -> windows::core::Result<(Duration, Vec<u64>, usize, usize)> {
                let automation: IUIAutomation =
                    unsafe { CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER)? };
                let button_elem =
                    unsafe { automation.ElementFromHandle(HWND(button_hwnd as _))? };
                let invoke_pattern: IUIAutomationInvokePattern =
                    unsafe { button_elem.GetCurrentPatternAs(UIA_InvokePatternId)? };

                let mut lat = Vec::with_capacity(ITERATIONS);
                let mut c_stolen = 0usize;
                let mut fg_stolen = 0usize;
                let start = Instant::now();
                for _ in 0..ITERATIONS {
                    let (c_before, fg_before) = snapshot();
                    let t0 = Instant::now();
                    unsafe { invoke_pattern.Invoke()? };
                    let dt = t0.elapsed();
                    let (c_after, fg_after) = snapshot();
                    lat.push(dt.as_micros() as u64);
                    if c_before != c_after {
                        c_stolen += 1;
                    }
                    if fg_after == parent_hwnd && fg_before != parent_hwnd {
                        fg_stolen += 1;
                    }
                }
                Ok((start.elapsed(), lat, c_stolen, fg_stolen))
            })();

            unsafe {
                CoUninitialize();
            }

            let (uia_elapsed, mut uia_lat, uia_cursor_stolen, uia_fg_stolen) =
                uia_res.expect("UIA InvokePattern calls should succeed");
            let deadline = Instant::now() + Duration::from_secs(2);
            while ui.state.button_clicks.load(Ordering::SeqCst)
                < clicks_before_uia + ITERATIONS as u32
                && Instant::now() < deadline
            {
                thread::sleep(Duration::from_millis(5));
            }
            let uia_delta = ui.state.button_clicks.load(Ordering::SeqCst) - clicks_before_uia;
            print_stats(
                "UIA_INVOKE_TELEMETRY",
                ITERATIONS,
                uia_elapsed,
                &mut uia_lat,
                uia_cursor_stolen,
                uia_fg_stolen,
            );
            println!("  button_clicks_delta={uia_delta}");
            assert!(
                uia_delta >= ITERATIONS as u32,
                "expected at least {ITERATIONS} BN_CLICKED from UIA InvokePattern, got {uia_delta}"
            );
        }

        #[cfg(not(feature = "windows_live"))]
        {
            println!("UIA_INVOKE_TELEMETRY: skipped=true reason=\"enable --features windows_live\"");
        }

        println!("  verification_status=live_verified");
    }
}
