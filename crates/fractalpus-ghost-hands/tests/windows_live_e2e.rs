//! Controlled Owned-Window E2E Production Test for `fractalpus-ghost-hands`.
//!
//! Offline contract tests always compile and run under default `cargo test`.
//! Live Windows OS tests run under `#[cfg(all(windows, feature = "windows_live"))]`:
//!
//! ```sh
//! cargo test --features windows_live -- --nocapture
//! ```

use fractalpus_ghost_hands::platform::{
    DxgiDuplicationSource, HumanInterruptSource, InputBoundary, InputCommand,
    MockInterruptSource, ModifierState, OwnedWindowInputAdapter, PlatformError,
    RawInterruptSample, StubDxgiSource, TakeoverCertainty,
};

#[test]
fn offline_stub_dxgi_forbids_display_grant_and_is_unavailable() {
    let mut source = StubDxgiSource::new_unavailable();
    assert!(!source.is_available());
    assert_eq!(
        source.try_grant_display(),
        Err(PlatformError::DisplayGrantForbidden)
    );
    assert_eq!(
        source.acquire_frame("owned_e2e"),
        Err(PlatformError::BackendUnavailable("dxgi_backend_absent"))
    );
}

#[test]
fn offline_input_adapter_rejects_invalid_states() {
    let base_cmd = InputCommand {
        surface_id: "owned_e2e".to_string(),
        expected_incarnation: 1,
        actual_incarnation: 1,
        focused: true,
        pointer_owned: true,
        obscured: false,
        expected_modifiers: ModifierState::default(),
        actual_modifiers: ModifierState::default(),
        x: 80,
        y: 80,
    };

    // Disarmed adapter
    let mut disarmed = OwnedWindowInputAdapter::new_test_owned(false);
    assert!(!disarmed.is_armed());
    assert_eq!(
        disarmed.dispatch(&base_cmd),
        Err(PlatformError::PermissionDenied("input_adapter_disarmed"))
    );
    assert_eq!(disarmed.dispatched_count(), 0);

    let mut armed = OwnedWindowInputAdapter::new_test_owned(true);
    assert!(armed.is_armed());

    // Recycled handle (stale incarnation)
    let mut recycled = base_cmd.clone();
    recycled.actual_incarnation = 999;
    assert_eq!(
        armed.dispatch(&recycled),
        Err(PlatformError::RecycledHandle {
            expected: 1,
            actual: 999,
        })
    );

    // Unfocused target
    let mut unfocused = base_cmd.clone();
    unfocused.focused = false;
    assert_eq!(armed.dispatch(&unfocused), Err(PlatformError::StaleFocus));

    // Obscured target
    let mut obscured = base_cmd.clone();
    obscured.obscured = true;
    assert_eq!(armed.dispatch(&obscured), Err(PlatformError::ObscuredTarget));

    // Modifier mismatch
    let mut bad_mods = base_cmd.clone();
    bad_mods.actual_modifiers.shift = true;
    assert_eq!(
        armed.dispatch(&bad_mods),
        Err(PlatformError::UnexpectedModifiers)
    );

    assert_eq!(armed.dispatched_count(), 0);

    // Happy path
    assert_eq!(armed.dispatch(&base_cmd), Ok(()));
    assert_eq!(armed.dispatched_count(), 1);
}

#[test]
fn offline_mock_interrupt_source_revokes_on_all_certainties() {
    let mut src = MockInterruptSource::new();
    for (idx, certainty) in [
        TakeoverCertainty::Confirmed,
        TakeoverCertainty::Uncertain,
        TakeoverCertainty::Missed,
    ]
    .into_iter()
    .enumerate()
    {
        let sample = RawInterruptSample {
            device_tag_present: true,
            verified_hardware_path: matches!(certainty, TakeoverCertainty::Confirmed),
            takeover_detected: true,
            certainty,
            timestamp_us: (idx as u64 + 1) * 1_000,
        };
        assert!(
            src.should_revoke_generation(&sample),
            "expected generation revocation for {certainty:?}"
        );
        src.push_sample(sample);
    }

    assert_eq!(src.uncertain_count(), 1);
    assert_eq!(src.missed_count(), 1);
    assert!(src.poll_interrupt().is_some());
    assert!(src.poll_interrupt().is_some());
    assert!(src.poll_interrupt().is_some());
    assert!(src.poll_interrupt().is_none());
}

#[cfg(all(windows, feature = "windows_live"))]
mod windows_live_tests {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::ptr;
    use std::sync::atomic::{AtomicU32, AtomicU64, Ordering};
    use std::sync::{Arc, Mutex, OnceLock};
    use std::time::{Duration, Instant};

    use fractalpus_ghost_hands::platform::{
        query_live_topology, CaptureBackendKind, DirtyRect, DxgiDuplicationSource,
        HumanInterruptSource, ModifierState, PixelCaptureFrame, PlatformError,
        WinDxgiDuplicationSource, WinHumanInterruptSource, WinInputAction, WinInputLease,
        WinInterruptConfig, WinSendInputAdapter,
    };

    // Minimal Win32 FFI bindings for the RAII owned test window (zero extra crate dependencies).
    type Hwnd = isize;
    type Hinstance = isize;
    type Hdc = isize;
    type Hbrush = isize;
    type Hcursor = isize;
    type Hicon = isize;
    type Hmenu = isize;
    type Wparam = usize;
    type Lparam = isize;
    type Lresult = isize;

    const WS_OVERLAPPEDWINDOW: u32 = 0x00CF_0000;
    const WS_VISIBLE: u32 = 0x1000_0000;
    const WS_EX_TOPMOST: u32 = 0x0000_0008;
    const SW_SHOW: i32 = 5;
    const PM_REMOVE: u32 = 0x0001;
    const CS_HREDRAW: u32 = 0x0002;
    const CS_VREDRAW: u32 = 0x0001;

    const WM_PAINT: u32 = 0x000F;
    const WM_LBUTTONDOWN: u32 = 0x0201;
    const WM_KEYDOWN: u32 = 0x0100;
    const WM_DESTROY: u32 = 0x0002;
    const GWLP_USERDATA: i32 = -21;

    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    struct Point {
        x: i32,
        y: i32,
    }

    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    struct Rect {
        left: i32,
        top: i32,
        right: i32,
        bottom: i32,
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

    #[repr(C)]
    struct PaintStruct {
        hdc: Hdc,
        f_erase: i32,
        rc_paint: Rect,
        f_restore: i32,
        f_inc_update: i32,
        rgb_reserved: [u8; 32],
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
        fn UpdateWindow(hwnd: Hwnd) -> i32;
        fn BringWindowToTop(hwnd: Hwnd) -> i32;
        fn GetForegroundWindow() -> Hwnd;
        fn GetWindowThreadProcessId(hwnd: Hwnd, lpdw_process_id: *mut u32) -> u32;
        fn AttachThreadInput(id_attach: u32, id_attach_to: u32, f_attach: i32) -> i32;
        fn SetForegroundWindow(hwnd: Hwnd) -> i32;
        fn SetFocus(hwnd: Hwnd) -> Hwnd;
        fn InvalidateRect(hwnd: Hwnd, lp_rect: *const Rect, b_erase: i32) -> i32;
        fn BeginPaint(hwnd: Hwnd, lp_paint: *mut PaintStruct) -> Hdc;
        fn EndPaint(hwnd: Hwnd, lp_paint: *const PaintStruct) -> i32;
        fn FillRect(hdc: Hdc, lprc: *const Rect, hbr: Hbrush) -> i32;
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
    }

    #[link(name = "gdi32")]
    extern "system" {
        fn CreateSolidBrush(color: u32) -> Hbrush;
        fn DeleteObject(ho: isize) -> i32;
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn GetModuleHandleW(lp_module_name: *const u16) -> Hinstance;
    }

    fn rgb(r: u8, g: u8, b: u8) -> u32 {
        (r as u32) | ((g as u32) << 8) | ((b as u32) << 16)
    }

    fn wide(s: &str) -> Vec<u16> {
        OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
    }

    fn live_window_lock() -> &'static Mutex<()> {
        static LOCK: OnceLock<Mutex<()>> = OnceLock::new();
        LOCK.get_or_init(|| Mutex::new(()))
    }

    static CLASS_COUNTER: AtomicU64 = AtomicU64::new(1);

    struct WindowState {
        paint_mode: AtomicU32,
        click_count: AtomicU32,
        last_click_x: AtomicU32,
        last_click_y: AtomicU32,
        key_count: AtomicU32,
        last_vk: AtomicU32,
    }

    unsafe extern "system" fn wnd_proc(
        hwnd: Hwnd,
        msg: u32,
        wparam: Wparam,
        lparam: Lparam,
    ) -> Lresult {
        let state_ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *const WindowState;
        match msg {
            WM_PAINT => {
                let mut ps = std::mem::zeroed::<PaintStruct>();
                let hdc = BeginPaint(hwnd, &mut ps);
                let mode = if !state_ptr.is_null() {
                    (*state_ptr).paint_mode.load(Ordering::SeqCst)
                } else {
                    0
                };
                let bg = CreateSolidBrush(rgb(20, 40, 200));
                if bg != 0 {
                    FillRect(hdc, &ps.rc_paint, bg);
                    DeleteObject(bg);
                }
                if mode != 0 {
                    let target = Rect {
                        left: 40,
                        top: 40,
                        right: 140,
                        bottom: 140,
                    };
                    let red = CreateSolidBrush(rgb(220, 30, 30));
                    if red != 0 {
                        FillRect(hdc, &target, red);
                        DeleteObject(red);
                    }
                }
                EndPaint(hwnd, &ps);
                0
            }
            WM_LBUTTONDOWN => {
                if !state_ptr.is_null() {
                    let x = (lparam as u32) & 0xFFFF;
                    let y = ((lparam as u32) >> 16) & 0xFFFF;
                    (*state_ptr).last_click_x.store(x, Ordering::SeqCst);
                    (*state_ptr).last_click_y.store(y, Ordering::SeqCst);
                    (*state_ptr).click_count.fetch_add(1, Ordering::SeqCst);
                }
                0
            }
            WM_KEYDOWN => {
                if !state_ptr.is_null() {
                    (*state_ptr).last_vk.store(wparam as u32, Ordering::SeqCst);
                    (*state_ptr).key_count.fetch_add(1, Ordering::SeqCst);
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

    /// RAII owned Win32 test window that ALWAYS destroys itself and unregisters its class.
    struct OwnedTestWindow {
        hwnd: Hwnd,
        hinstance: Hinstance,
        class_name_w: Vec<u16>,
        state: Arc<WindowState>,
    }

    impl OwnedTestWindow {
        fn new(title: &str, x: i32, y: i32, width: i32, height: i32) -> Self {
            let id = CLASS_COUNTER.fetch_add(1, Ordering::SeqCst);
            let class_name = format!("FractalpusGhostHandsE2E_{id}");
            let class_name_w = wide(&class_name);
            let title_w = wide(title);
            let state = Arc::new(WindowState {
                paint_mode: AtomicU32::new(0),
                click_count: AtomicU32::new(0),
                last_click_x: AtomicU32::new(0),
                last_click_y: AtomicU32::new(0),
                key_count: AtomicU32::new(0),
                last_vk: AtomicU32::new(0),
            });

            unsafe {
                let hinstance = GetModuleHandleW(ptr::null());
                let wc = WndClassW {
                    style: CS_HREDRAW | CS_VREDRAW,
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

                let hwnd = CreateWindowExW(
                    WS_EX_TOPMOST,
                    class_name_w.as_ptr(),
                    title_w.as_ptr(),
                    WS_OVERLAPPEDWINDOW | WS_VISIBLE,
                    x,
                    y,
                    width,
                    height,
                    0,
                    0,
                    hinstance,
                    ptr::null_mut(),
                );
                assert_ne!(hwnd, 0, "CreateWindowExW failed");

                let raw_state = Arc::into_raw(Arc::clone(&state));
                SetWindowLongPtrW(hwnd, GWLP_USERDATA, raw_state as isize);

                ShowWindow(hwnd, SW_SHOW);
                SetForegroundWindow(hwnd);
                SetFocus(hwnd);
                UpdateWindow(hwnd);

                Self {
                    hwnd,
                    hinstance,
                    class_name_w,
                    state,
                }
            }
        }

        fn hwnd(&self) -> Hwnd {
            self.hwnd
        }

        fn set_paint_mode(&self, mode: u32) {
            self.state.paint_mode.store(mode, Ordering::SeqCst);
            unsafe {
                InvalidateRect(self.hwnd, ptr::null(), 1);
                UpdateWindow(self.hwnd);
            }
            self.pump_messages(40);
        }

        fn click_count(&self) -> u32 {
            self.state.click_count.load(Ordering::SeqCst)
        }

        fn key_count(&self) -> u32 {
            self.state.key_count.load(Ordering::SeqCst)
        }

        fn focus(&self) {
            unsafe {
                let own_tid = GetWindowThreadProcessId(self.hwnd, ptr::null_mut());
                let fg_hwnd = GetForegroundWindow();
                let fg_tid = if fg_hwnd != 0 {
                    GetWindowThreadProcessId(fg_hwnd, ptr::null_mut())
                } else {
                    0
                };
                let attached = fg_tid != 0
                    && fg_tid != own_tid
                    && AttachThreadInput(own_tid, fg_tid, 1) != 0;
                let _ = ShowWindow(self.hwnd, 1 /* SW_SHOWNORMAL */);
                let _ = BringWindowToTop(self.hwnd);
                let _ = SetForegroundWindow(self.hwnd);
                let _ = SetFocus(self.hwnd);
                if attached {
                    let _ = AttachThreadInput(own_tid, fg_tid, 0);
                }
            }
            self.pump_messages(50);
        }

        fn pump_messages(&self, duration_ms: u64) {
            let deadline = Instant::now() + Duration::from_millis(duration_ms);
            unsafe {
                let mut msg = std::mem::zeroed::<Msg>();
                loop {
                    while PeekMessageW(&mut msg, 0, 0, 0, PM_REMOVE) != 0 {
                        TranslateMessage(&msg);
                        DispatchMessageW(&msg);
                    }
                    UpdateWindow(self.hwnd);
                    if Instant::now() >= deadline {
                        break;
                    }
                    std::thread::sleep(Duration::from_millis(5));
                }
            }
        }
    }

    impl Drop for OwnedTestWindow {
        fn drop(&mut self) {
            unsafe {
                let raw_state = GetWindowLongPtrW(self.hwnd, GWLP_USERDATA) as *const WindowState;
                if !raw_state.is_null() {
                    SetWindowLongPtrW(self.hwnd, GWLP_USERDATA, 0);
                    drop(Arc::from_raw(raw_state));
                }
                if self.hwnd != 0 {
                    DestroyWindow(self.hwnd);
                }
                if self.hinstance != 0 && !self.class_name_w.is_empty() {
                    UnregisterClassW(self.class_name_w.as_ptr(), self.hinstance);
                }
            }
        }
    }

    #[test]
    fn live_01_multi_monitor_topology_and_dpi() {
        let _guard = live_window_lock().lock().unwrap_or_else(|e| e.into_inner());
        let monitors = query_live_topology().expect("query_live_topology should succeed");
        assert!(
            !monitors.is_empty(),
            "expected at least one active monitor"
        );
        for m in &monitors {
            assert!(
                m.rect.right > m.rect.left,
                "monitor width must be > 0 (left={}, right={})",
                m.rect.left,
                m.rect.right
            );
            assert!(
                m.rect.bottom > m.rect.top,
                "monitor height must be > 0 (top={}, bottom={})",
                m.rect.top,
                m.rect.bottom
            );
            assert!(
                m.dpi >= 72 && m.dpi <= 480,
                "unexpected monitor DPI: {}",
                m.dpi
            );
        }
    }

    #[test]
    fn live_02_pixel_capture_and_dirty_rects() {
        let _guard = live_window_lock().lock().unwrap_or_else(|e| e.into_inner());
        let win = OwnedTestWindow::new("Fractalpus Ghost Hands Capture E2E", 120, 120, 320, 240);
        win.pump_messages(80);

        let mut src = WinDxgiDuplicationSource::new_for_hwnd("owned_e2e", win.hwnd(), 1)
            .expect("WinDxgiDuplicationSource::new_for_hwnd should succeed");
        assert_eq!(
            src.try_grant_display(),
            Err(PlatformError::DisplayGrantForbidden)
        );
        assert!(src.is_available());

        // Use explicit type bindings so the shared contract is compile-verified.
        let _backend_kind: CaptureBackendKind = src.backend_kind();
        let f1: PixelCaptureFrame = src.capture_pixels().expect("initial capture should succeed");
        assert!(f1.frame.width > 0 && f1.frame.height > 0);
        assert_eq!(
            f1.bgra_pixels.len(),
            (f1.frame.width * f1.frame.height * 4) as usize
        );

        // Toggle paint mode to trigger a deterministic 100x100 red rect repaint.
        win.set_paint_mode(1);
        let f2: PixelCaptureFrame = src.capture_pixels().expect("second capture should succeed");
        assert_ne!(
            f2.pixel_hash, f1.pixel_hash,
            "repainted frame must have a different pixel_hash"
        );
        let dirty: &[DirtyRect] = &f2.dirty_rects;
        assert!(!dirty.is_empty(), "repainted frame must report dirty rects");

        // Re-capture unchanged window.
        let f3: PixelCaptureFrame = src.capture_pixels().expect("third capture should succeed");
        assert_eq!(
            f3.pixel_hash, f2.pixel_hash,
            "unchanged frame must keep pixel_hash"
        );
        assert!(
            f3.dirty_rects.is_empty(),
            "unchanged frame must report zero dirty rects"
        );

        // Exercise trait method.
        let _frame = src.acquire_frame("owned_e2e").expect("acquire_frame");
    }

    #[test]
    fn live_03_scoped_input_actuation_reaches_wndproc() {
        let _guard = live_window_lock().lock().unwrap_or_else(|e| e.into_inner());
        let win = OwnedTestWindow::new("Fractalpus Ghost Hands Input E2E", 120, 120, 320, 240);
        win.focus();

        let interrupt = WinHumanInterruptSource::new(WinInterruptConfig {
            kill_switch_path: None,
            env_kill_var: None,
            monitor_last_input: true,
        });
        let lease = WinInputLease {
            surface_id: "owned_e2e".to_string(),
            hwnd: win.hwnd(),
            expected_incarnation: 1,
            armed: true,
        };
        let mut adapter = WinSendInputAdapter::new(lease, interrupt);
        let live_mods: ModifierState = WinSendInputAdapter::current_modifier_state();

        assert!(adapter.is_armed());
        adapter
            .dispatch_action(
                WinInputAction::LeftClick {
                    client_x: 80,
                    client_y: 80,
                },
                1,
                live_mods,
            )
            .expect("scoped left click should succeed");
        win.pump_messages(80);
        assert!(
            win.click_count() >= 1,
            "expected WM_LBUTTONDOWN on owned window"
        );

        adapter
            .dispatch_action(WinInputAction::KeyPress { vk: 0x41 }, 1, live_mods)
            .expect("scoped key press 'A' should succeed");
        win.pump_messages(80);
        assert!(win.key_count() >= 1, "expected WM_KEYDOWN on owned window");
    }

    #[test]
    fn live_04_negative_safety_gates_zero_actuation() {
        let _guard = live_window_lock().lock().unwrap_or_else(|e| e.into_inner());
        let win = OwnedTestWindow::new("Fractalpus Ghost Hands Safety E2E", 120, 120, 320, 240);
        win.focus();

        let make_adapter = |hwnd: Hwnd| {
            WinSendInputAdapter::new(
                WinInputLease {
                    surface_id: "owned_e2e".to_string(),
                    hwnd,
                    expected_incarnation: 1,
                    armed: true,
                },
                WinHumanInterruptSource::new(WinInterruptConfig {
                    kill_switch_path: None,
                    env_kill_var: None,
                    monitor_last_input: true,
                }),
            )
        };

        let mut adapter = make_adapter(win.hwnd());
        let live_mods = WinSendInputAdapter::current_modifier_state();

        // Out-of-bounds click
        assert_eq!(
            adapter.dispatch_action(
                WinInputAction::LeftClick {
                    client_x: 9999,
                    client_y: 9999,
                },
                1,
                live_mods,
            ),
            Err(PlatformError::OutOfBounds)
        );
        win.pump_messages(30);
        assert_eq!(win.click_count(), 0);

        // Stale incarnation
        assert_eq!(
            adapter.dispatch_action(
                WinInputAction::LeftClick {
                    client_x: 80,
                    client_y: 80,
                },
                999,
                live_mods,
            ),
            Err(PlatformError::RecycledHandle {
                expected: 1,
                actual: 999,
            })
        );
        assert_eq!(win.click_count(), 0);

        // Modifier mismatch
        let bad_mods = ModifierState {
            shift: !live_mods.shift,
            ..live_mods
        };
        assert_eq!(
            adapter.dispatch_action(
                WinInputAction::LeftClick {
                    client_x: 80,
                    client_y: 80,
                },
                1,
                bad_mods,
            ),
            Err(PlatformError::UnexpectedModifiers)
        );
        assert_eq!(win.click_count(), 0);

        // Unfocused / wrong HWND
        let other = OwnedTestWindow::new("Fractalpus Ghost Hands Other", 460, 120, 200, 160);
        other.focus();
        let mut wrong_hwnd_adapter = make_adapter(win.hwnd());
        assert_eq!(
            wrong_hwnd_adapter.dispatch_action(
                WinInputAction::LeftClick {
                    client_x: 80,
                    client_y: 80,
                },
                1,
                live_mods,
            ),
            Err(PlatformError::StaleFocus)
        );
        assert_eq!(win.click_count(), 0);
        drop(other);
    }

    #[test]
    fn live_05_human_preemption_and_kill_switch_abort() {
        let _guard = live_window_lock().lock().unwrap_or_else(|e| e.into_inner());
        let win = OwnedTestWindow::new("Fractalpus Ghost Hands Preempt E2E", 120, 120, 320, 240);
        win.focus();

        assert!(
            WinHumanInterruptSource::current_last_input_tick().is_some(),
            "GetLastInputInfo should return Some(tick) on Windows"
        );

        let make_adapter = || {
            WinSendInputAdapter::new(
                WinInputLease {
                    surface_id: "owned_e2e".to_string(),
                    hwnd: win.hwnd(),
                    expected_incarnation: 1,
                    armed: true,
                },
                WinHumanInterruptSource::new(WinInterruptConfig {
                    kill_switch_path: None,
                    env_kill_var: None,
                    monitor_last_input: true,
                }),
            )
        };

        let live_mods = WinSendInputAdapter::current_modifier_state();

        // Kill-switch abort
        let mut adapter = make_adapter();
        adapter.interrupt_source().trigger_kill_switch();
        assert_eq!(
            adapter.dispatch_action(
                WinInputAction::LeftClick {
                    client_x: 80,
                    client_y: 80,
                },
                1,
                live_mods,
            ),
            Err(PlatformError::KillSwitchActive)
        );
        assert!(!adapter.is_armed());
        assert_eq!(win.click_count(), 0);

        // Human preemption abort
        let mut adapter = make_adapter();
        adapter.interrupt_source().trigger_human_preemption();
        assert_eq!(
            adapter.dispatch_action(
                WinInputAction::LeftClick {
                    client_x: 80,
                    client_y: 80,
                },
                1,
                live_mods,
            ),
            Err(PlatformError::HumanPreempted)
        );
        assert!(!adapter.is_armed());
        assert_eq!(win.click_count(), 0);

        // Verify trait is in scope.
        let _: &dyn HumanInterruptSource = adapter.interrupt_source();
    }
}
