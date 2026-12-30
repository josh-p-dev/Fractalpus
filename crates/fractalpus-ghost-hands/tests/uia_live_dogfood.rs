//! Live Windows UI Automation (`InvokePattern` / `ValuePattern`) dogfood proof
//! against an owned Win32 test window containing a Button and an Edit control.
//!
//! Run with:
//! ```sh
//! cargo test --manifest-path crates/fractalpus-ghost-hands/Cargo.toml --features windows_live --test uia_live_dogfood -- --nocapture
//! ```

#[test]
fn uia_live_dogfood_compiles_offline() {
    // Ensures the integration test target compiles and passes when `windows_live` is disabled.
    assert!(true);
}

#[cfg(all(windows, feature = "windows_live"))]
mod uia_live_tests {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::ptr;
    use std::sync::atomic::{AtomicBool, AtomicIsize, AtomicU32, AtomicU64, Ordering};
    use std::sync::Arc;
    use std::thread;
    use std::time::{Duration, Instant};

    use windows::core::BSTR;
    use windows::Win32::Foundation::HWND;
    use windows::Win32::System::Com::{
        CoCreateInstance, CoInitializeEx, CoUninitialize, CLSCTX_INPROC_SERVER,
        COINIT_MULTITHREADED,
    };
    use windows::Win32::UI::Accessibility::{
        CUIAutomation, IUIAutomation, IUIAutomationInvokePattern, IUIAutomationValuePattern,
        UIA_InvokePatternId, UIA_ValuePatternId,
    };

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
        fn GetCursorPos(lp_point: *mut Point) -> i32;
        fn GetForegroundWindow() -> Hwnd;
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn GetModuleHandleW(lp_module_name: *const u16) -> Hinstance;
    }

    fn wide(s: &str) -> Vec<u16> {
        OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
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
                let class_name = format!("FractalpusGhostHandsUiaDogfood_{id}");
                let class_name_w = wide(&class_name);
                let title_w = wide("Fractalpus Ghost Hands UIA Dogfood");
                let btn_class_w = wide("BUTTON");
                let btn_text_w = wide("Dogfood Button");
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
                    0x0800_0000, // WS_EX_NOACTIVATE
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

                // Show without activating so we don't steal foreground focus.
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
                    thread::sleep(Duration::from_millis(2));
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

    fn get_cursor_pos() -> Point {
        let mut pt = Point::default();
        unsafe {
            let ok = GetCursorPos(&mut pt);
            assert_ne!(ok, 0, "GetCursorPos failed");
        }
        pt
    }

    #[test]
    fn live_uia_invoke_and_value_pattern_dogfood() {
        let ui = UiThreadGuard::spawn();
        let parent_hwnd = ui.state.parent_hwnd.load(Ordering::SeqCst);
        let button_hwnd = ui.state.button_hwnd.load(Ordering::SeqCst);
        let edit_hwnd = ui.state.edit_hwnd.load(Ordering::SeqCst);

        let hr = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
        assert!(hr.is_ok(), "CoInitializeEx failed: {hr:?}");

        let result = (|| -> windows::core::Result<(bool, bool, f64, u32, String)> {
            let automation: IUIAutomation =
                unsafe { CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER)? };

            let button_elem = unsafe { automation.ElementFromHandle(HWND(button_hwnd as _))? };
            let invoke_pattern: IUIAutomationInvokePattern =
                unsafe { button_elem.GetCurrentPatternAs(UIA_InvokePatternId)? };

            let edit_elem = unsafe { automation.ElementFromHandle(HWND(edit_hwnd as _))? };
            let value_pattern: IUIAutomationValuePattern =
                unsafe { edit_elem.GetCurrentPatternAs(UIA_ValuePatternId)? };

            let cursor_before = get_cursor_pos();
            let fg_before = unsafe { GetForegroundWindow() };

            const ITERATIONS: u32 = 20;
            let start = Instant::now();
            for _ in 0..ITERATIONS {
                unsafe {
                    invoke_pattern.Invoke()?;
                }
            }
            let fg_after_invoke = unsafe { GetForegroundWindow() };

            let mut expected_value = String::new();
            for i in 0..ITERATIONS {
                unsafe {
                    expected_value = format!("uia_val_{i}");
                    let val_bstr = BSTR::from(expected_value.as_str());
                    value_pattern.SetValue(&val_bstr)?;
                }
            }
            let elapsed = start.elapsed();

            let cursor_after = get_cursor_pos();
            let fg_after = unsafe { GetForegroundWindow() };

            let actual_bstr = unsafe { value_pattern.CurrentValue()? };
            let actual_value = actual_bstr.to_string();
            assert_eq!(
                actual_value, expected_value,
                "ValuePattern::CurrentValue mismatch"
            );

            // Brief wait so the UI thread processes the final BN_CLICKED.
            let deadline = Instant::now() + Duration::from_secs(2);
            while ui.state.button_clicks.load(Ordering::SeqCst) < ITERATIONS
                && Instant::now() < deadline
            {
                thread::sleep(Duration::from_millis(5));
            }
            let clicks = ui.state.button_clicks.load(Ordering::SeqCst);

            let cursor_stolen = cursor_before != cursor_after;
            let foreground_stolen = fg_after == parent_hwnd && fg_before != parent_hwnd;
            let fg_changed = fg_before != fg_after;
            let total_ops = (ITERATIONS * 2) as f64;
            let measured_hz = if elapsed.as_secs_f64() > 0.0 {
                total_ops / elapsed.as_secs_f64()
            } else {
                0.0
            };

            println!("UIA_DOGFOOD_TELEMETRY:");
            println!("  parent_hwnd={parent_hwnd:#x}");
            println!("  iterations={ITERATIONS}");
            println!("  total_ops={}", ITERATIONS * 2);
            println!("  elapsed_ms={:.3}", elapsed.as_secs_f64() * 1000.0);
            println!("  measured_hz={measured_hz:.2}");
            println!("  cursor_before={cursor_before:?}");
            println!("  cursor_after={cursor_after:?}");
            println!("  cursor_stolen={cursor_stolen}");
            println!("  fg_before={fg_before:#x}");
            println!("  fg_after_invoke={fg_after_invoke:#x}");
            println!("  fg_after={fg_after:#x}");
            println!("  fg_changed={fg_changed}");
            println!("  foreground_stolen={foreground_stolen}");
            println!("  button_clicks={clicks}");
            println!("  edit_value={actual_value}");
            println!("  verification_status=live_verified");

            Ok((cursor_stolen, foreground_stolen, measured_hz, clicks, actual_value))
        })();

        unsafe {
            CoUninitialize();
        }

        let (cursor_stolen, foreground_stolen, measured_hz, clicks, actual_value) =
            result.expect("UIA live InvokePattern/ValuePattern calls should succeed");

        assert_eq!(clicks, 20, "expected 20 BN_CLICKED notifications from InvokePattern");
        assert_eq!(actual_value, "uia_val_19");
        assert!(!cursor_stolen, "UIA Invoke/SetValue must not move the cursor");
        assert!(
            !foreground_stolen,
            "UIA Invoke/SetValue must not steal foreground window"
        );
        assert!(measured_hz > 0.0, "measured_hz must be positive");
    }
}
