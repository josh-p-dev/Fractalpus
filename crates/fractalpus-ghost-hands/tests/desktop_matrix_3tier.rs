use std::str::FromStr;

use fractalpus_ghost_hands::world_state::virtual_desktop::{
    format_isolated_desktop_name, DesktopCaptureSummary, DesktopLeasePolicy,
    DesktopMatrixCapabilities, DesktopTier, DesktopWindowInfo, ScreenBounds, SpawnAppSpec,
    SurfaceError, UiaElementSummary, WatchableDesktopInfo, DEFAULT_WAIT_FOR_WINDOW_MS,
};

#[test]
fn format_isolated_desktop_name_happy_paths() {
    assert_eq!(
        format_isolated_desktop_name("lease-1").unwrap(),
        "fractalpus_hd_lease-1"
    );
    assert_eq!(
        format_isolated_desktop_name("abc_123").unwrap(),
        "fractalpus_hd_abc_123"
    );
    assert_eq!(
        format_isolated_desktop_name("Agent01-Run_9").unwrap(),
        "fractalpus_hd_Agent01-Run_9"
    );
}

#[test]
fn format_isolated_desktop_name_sanitizes_and_truncates() {
    // Replaces slashes, backslashes, spaces, and punctuation with `_`, collapsing consecutive `_`.
    assert_eq!(
        format_isolated_desktop_name(r"foo\bar/baz qux!@#end").unwrap(),
        "fractalpus_hd_foo_bar_baz_qux_end"
    );
    assert_eq!(
        format_isolated_desktop_name("a___b   c:::d").unwrap(),
        "fractalpus_hd_a_b_c_d"
    );
    // Trims leading/trailing `_` and `-`.
    assert_eq!(
        format_isolated_desktop_name("__--hello--__").unwrap(),
        "fractalpus_hd_hello"
    );
    assert_eq!(
        format_isolated_desktop_name("  /\\-valid_id-/\\  ").unwrap(),
        "fractalpus_hd_valid_id"
    );
    // Truncates sanitized suffix to <= 48 chars after `fractalpus_hd_`.
    let long_input = "a".repeat(80);
    let formatted = format_isolated_desktop_name(&long_input).unwrap();
    let suffix = formatted
        .strip_prefix("fractalpus_hd_")
        .expect("must have fractalpus_hd_ prefix");
    assert_eq!(suffix.len(), 48);
    assert!(suffix.chars().all(|c| c == 'a'));

    let mixed_long = format!("{}___tail", "x".repeat(47));
    let formatted_mixed = format_isolated_desktop_name(&mixed_long).unwrap();
    let mixed_suffix = formatted_mixed
        .strip_prefix("fractalpus_hd_")
        .expect("must have fractalpus_hd_ prefix");
    assert!(mixed_suffix.len() <= 48);
    assert!(!mixed_suffix.ends_with('_'));
    assert!(!mixed_suffix.ends_with('-'));
}

#[test]
fn format_isolated_desktop_name_rejects_empty_and_punctuation_only() {
    for invalid in [
        "",
        "   ",
        "\t\n\r",
        "___",
        "---",
        "__--__",
        "!!!@@@###",
        r"\\//",
        "...",
    ] {
        assert_eq!(
            format_isolated_desktop_name(invalid),
            Err(SurfaceError::EmptyIdentifier("lease_id")),
            "expected EmptyIdentifier for {invalid:?}"
        );
    }
}

#[test]
fn desktop_tier_strings_aliases_and_serde() {
    let cases = [
        (DesktopTier::IsolatedHdesk, "isolated_hdesk"),
        (DesktopTier::WatchableOsDesktop, "watchable_os_desktop"),
        (DesktopTier::ForegroundCopilot, "foreground_copilot"),
    ];

    for (tier, expected) in cases {
        assert_eq!(tier.as_str(), expected);
        assert_eq!(tier.to_string(), expected);
        assert_eq!(DesktopTier::from_str(expected).unwrap(), tier);

        let json = serde_json::to_string(&tier).unwrap();
        assert_eq!(json, format!("\"{expected}\""));
        let decoded: DesktopTier = serde_json::from_str(&json).unwrap();
        assert_eq!(decoded, tier);
    }

    let aliases = [
        ("isolated", DesktopTier::IsolatedHdesk),
        ("hdesk", DesktopTier::IsolatedHdesk),
        ("tier1", DesktopTier::IsolatedHdesk),
        ("  ISOLATED_HDESK ", DesktopTier::IsolatedHdesk),
        ("TIER1", DesktopTier::IsolatedHdesk),
        ("watchable", DesktopTier::WatchableOsDesktop),
        ("tier2", DesktopTier::WatchableOsDesktop),
        ("Watchable_Os_Desktop", DesktopTier::WatchableOsDesktop),
        ("foreground", DesktopTier::ForegroundCopilot),
        ("copilot", DesktopTier::ForegroundCopilot),
        ("tier3", DesktopTier::ForegroundCopilot),
        ("  COPILOT  ", DesktopTier::ForegroundCopilot),
    ];
    for (input, expected) in aliases {
        assert_eq!(
            DesktopTier::from_str(input).unwrap(),
            expected,
            "alias {input:?} failed"
        );
    }

    for invalid in ["", "   ", "tier0", "tier4", "unknown", "shadow_desktop"] {
        assert!(
            DesktopTier::from_str(invalid).is_err(),
            "expected Err for invalid tier {invalid:?}"
        );
    }
}

#[test]
fn desktop_matrix_models_serde_round_trip() {
    // SpawnAppSpec: default wait_for_window_ms when omitted in JSON.
    let minimal_spec: SpawnAppSpec =
        serde_json::from_str(r#"{"executable":"notepad.exe"}"#).unwrap();
    assert_eq!(minimal_spec.executable, "notepad.exe");
    assert!(minimal_spec.args.is_empty());
    assert!(minimal_spec.working_dir.is_none());
    assert_eq!(minimal_spec.wait_for_window_ms, DEFAULT_WAIT_FOR_WINDOW_MS);

    let full_spec = SpawnAppSpec::new(r"C:\Windows\System32\charmap.exe")
        .with_args(vec!["/test".to_string()])
        .with_working_dir(r"C:\Windows\System32")
        .with_wait_for_window_ms(12_345);
    let roundtrip_spec: SpawnAppSpec =
        serde_json::from_str(&serde_json::to_string(&full_spec).unwrap()).unwrap();
    assert_eq!(roundtrip_spec, full_spec);

    // DesktopLeasePolicy round-trip.
    let lease = DesktopLeasePolicy::new("serde round trip", 1_000, 60_000).unwrap();
    let roundtrip_lease: DesktopLeasePolicy =
        serde_json::from_str(&serde_json::to_string(&lease).unwrap()).unwrap();
    assert_eq!(roundtrip_lease, lease);

    // DesktopWindowInfo round-trip.
    let win = DesktopWindowInfo {
        hwnd: 0x0001_2345,
        pid: 4242,
        title: "Character Map".to_string(),
        class_name: "#32770".to_string(),
        visible: true,
        bounds: ScreenBounds::new(100, 200, 640, 480),
    };
    let roundtrip_win: DesktopWindowInfo =
        serde_json::from_str(&serde_json::to_string(&win).unwrap()).unwrap();
    assert_eq!(roundtrip_win, win);

    // WatchableDesktopInfo round-trip (populated and minimal).
    let watchable = WatchableDesktopInfo {
        supported: true,
        available_via: "IVirtualDesktopManager".to_string(),
        window_desktop_guid: Some("{12345678-1234-1234-1234-123456789abc}".to_string()),
        on_current_desktop: true,
        watch_shortcut_forward: "Win+Ctrl+Right".to_string(),
        watch_shortcut_back: "Win+Ctrl+Left".to_string(),
        note: Some("ok".to_string()),
    };
    let roundtrip_watchable: WatchableDesktopInfo =
        serde_json::from_str(&serde_json::to_string(&watchable).unwrap()).unwrap();
    assert_eq!(roundtrip_watchable, watchable);

    let watchable_none = WatchableDesktopInfo {
        supported: false,
        available_via: "IVirtualDesktopManager".to_string(),
        window_desktop_guid: None,
        on_current_desktop: false,
        watch_shortcut_forward: "Win+Ctrl+Right".to_string(),
        watch_shortcut_back: "Win+Ctrl+Left".to_string(),
        note: None,
    };
    let roundtrip_watchable_none: WatchableDesktopInfo =
        serde_json::from_str(&serde_json::to_string(&watchable_none).unwrap()).unwrap();
    assert_eq!(roundtrip_watchable_none, watchable_none);

    // DesktopCaptureSummary round-trip.
    let capture = DesktopCaptureSummary {
        hwnd: 0x0001_2345,
        width: 800,
        height: 600,
        pixel_hash: "0x0123456789abcdef".to_string(),
        byte_len: 800 * 600 * 4,
        backend: "hdesk_printwindow_gdi".to_string(),
        non_zero_pixels: 450_000,
    };
    let roundtrip_capture: DesktopCaptureSummary =
        serde_json::from_str(&serde_json::to_string(&capture).unwrap()).unwrap();
    assert_eq!(roundtrip_capture, capture);

    // UiaElementSummary round-trip.
    let uia = UiaElementSummary {
        name: "Copy".to_string(),
        automation_id: "btnCopy".to_string(),
        control_type: "Button".to_string(),
        hwnd: 0x0001_2346,
    };
    let roundtrip_uia: UiaElementSummary =
        serde_json::from_str(&serde_json::to_string(&uia).unwrap()).unwrap();
    assert_eq!(roundtrip_uia, uia);

    // DesktopMatrixCapabilities round-trip.
    let caps = DesktopMatrixCapabilities {
        os: "windows".to_string(),
        windows_live: true,
        tier1_isolated_hdesk: true,
        tier2_watchable_os_desktop: true,
        tier3_foreground_copilot: true,
        uia_available: true,
        notes: vec!["tier1 ready".to_string()],
    };
    let roundtrip_caps: DesktopMatrixCapabilities =
        serde_json::from_str(&serde_json::to_string(&caps).unwrap()).unwrap();
    assert_eq!(roundtrip_caps, caps);
}

#[cfg(all(windows, feature = "windows_live"))]
mod windows_live {
    use std::path::Path;
    use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
    use std::sync::{mpsc, Arc};
    use std::thread;
    use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

    use fractalpus_ghost_hands::platform::interrupt_win::{WinHumanInterruptSource, WinInterruptConfig};
    use fractalpus_ghost_hands::platform::virtual_desktop_win::{
        enum_active_desktop_windows, find_active_desktop_window, probe_desktop_matrix_capabilities,
        unavailable_watchable_info, ForegroundCopilotController, WatchableVirtualDesktopManager,
        WinVirtualDesktop,
    };
    use fractalpus_ghost_hands::platform::PlatformError;
    use fractalpus_ghost_hands::world_state::virtual_desktop::{
        format_isolated_desktop_name, DesktopLeasePolicy, SpawnAppSpec,
    };
    use windows::core::PCWSTR;
    use windows::Win32::Foundation::{COLORREF, HMODULE, HWND, LPARAM, LRESULT, WPARAM};
    use windows::Win32::Graphics::Gdi::{
        BeginPaint, CreateSolidBrush, DeleteObject, EndPaint, FillRect, PAINTSTRUCT,
    };
    use windows::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GetForegroundWindow,
        GetMessageW, GetWindowLongPtrW, PostQuitMessage, RegisterClassW, SetWindowLongPtrW,
        ShowWindow, TranslateMessage, UnregisterClassW, GWLP_USERDATA, MSG, SW_SHOW,
        SW_SHOWNOACTIVATE, WM_CLOSE, WM_DESTROY, WM_PAINT, WNDCLASSW, WS_EX_NOACTIVATE,
        WS_EX_TOOLWINDOW, WS_OVERLAPPEDWINDOW, WS_POPUP,
    };

    const WM_TEST_PING: u32 = 0x0401; // WM_USER + 1

    static CLASS_SEQ: AtomicU64 = AtomicU64::new(1);

    fn now_ms() -> u64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as u64)
            .unwrap_or(0)
    }

    fn to_wide_null(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    unsafe extern "system" fn noop_wnd_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        DefWindowProcW(hwnd, msg, wparam, lparam)
    }

    unsafe extern "system" fn bare_gdi_wnd_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        match msg {
            WM_PAINT => {
                let mut ps = PAINTSTRUCT::default();
                let hdc = BeginPaint(hwnd, &mut ps);
                let brush = CreateSolidBrush(COLORREF(0x0044_88CC));
                let _ = FillRect(hdc, &ps.rcPaint, brush);
                let _ = DeleteObject(brush);
                let _ = EndPaint(hwnd, &ps);
                LRESULT(0)
            }
            WM_TEST_PING => {
                let ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *const AtomicBool;
                if !ptr.is_null() {
                    (*ptr).store(true, Ordering::SeqCst);
                }
                LRESULT(0)
            }
            WM_CLOSE => {
                let _ = DestroyWindow(hwnd);
                LRESULT(0)
            }
            WM_DESTROY => {
                PostQuitMessage(0);
                LRESULT(0)
            }
            _ => DefWindowProcW(hwnd, msg, wparam, lparam),
        }
    }

    struct OwnedTestWindow {
        hwnd: HWND,
        title: String,
        class_name_wide: Vec<u16>,
        hmodule: HMODULE,
    }

    impl OwnedTestWindow {
        fn create_no_activate() -> Self {
            let seq = CLASS_SEQ.fetch_add(1, Ordering::Relaxed);
            let class_name_str =
                format!("fractalpus_matrix_t2_{}_{}", std::process::id(), seq);
            let class_name_wide = to_wide_null(&class_name_str);
            let title = format!("fractalpus_tier2_probe_{}_{}", std::process::id(), seq);
            let title_wide = to_wide_null(&title);
            let hmodule = unsafe { GetModuleHandleW(None).expect("GetModuleHandleW failed") };
            let wc = WNDCLASSW {
                lpfnWndProc: Some(noop_wnd_proc),
                hInstance: hmodule.into(),
                lpszClassName: PCWSTR(class_name_wide.as_ptr()),
                ..Default::default()
            };
            let atom = unsafe { RegisterClassW(&wc) };
            assert_ne!(atom, 0, "RegisterClassW failed");

            let hwnd = unsafe {
                CreateWindowExW(
                    WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
                    PCWSTR(class_name_wide.as_ptr()),
                    PCWSTR(title_wide.as_ptr()),
                    WS_POPUP,
                    -32000,
                    -32000,
                    64,
                    64,
                    None,
                    None,
                    hmodule,
                    None,
                )
            }
            .expect("CreateWindowExW failed");

            unsafe {
                let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
            }

            Self {
                hwnd,
                title,
                class_name_wide,
                hmodule,
            }
        }

        fn hwnd_u64(&self) -> u64 {
            self.hwnd.0 as usize as u64
        }

        fn title(&self) -> &str {
            &self.title
        }
    }

    impl Drop for OwnedTestWindow {
        fn drop(&mut self) {
            unsafe {
                let _ = DestroyWindow(self.hwnd);
                let _ = UnregisterClassW(PCWSTR(self.class_name_wide.as_ptr()), self.hmodule);
            }
        }
    }

    struct BareGdiWindowGuard {
        desktop: Arc<WinVirtualDesktop>,
        hwnd: u64,
        thread: Option<thread::JoinHandle<()>>,
    }

    impl BareGdiWindowGuard {
        fn close(mut self) {
            let _ = self.desktop.post_window_message(self.hwnd, WM_CLOSE, 0, 0);
            if let Some(handle) = self.thread.take() {
                handle.join().expect("bare GDI window thread panicked");
            }
        }
    }

    impl Drop for BareGdiWindowGuard {
        fn drop(&mut self) {
            if let Some(handle) = self.thread.take() {
                let _ = self.desktop.post_window_message(self.hwnd, WM_CLOSE, 0, 0);
                let _ = handle.join();
            }
        }
    }

    #[test]
    fn tier1_isolated_hdesk_e2e_proof() {
        let before_fg = unsafe { GetForegroundWindow() };

        let seq = CLASS_SEQ.fetch_add(1, Ordering::Relaxed);
        let lease_id = format!("matrix_t1_{}_{}", std::process::id(), seq);
        let desktop_name =
            format_isolated_desktop_name(&lease_id).expect("format_isolated_desktop_name failed");
        let lease =
            DesktopLeasePolicy::new("tier1 isolated hdesk e2e proof", now_ms(), 60_000)
                .expect("DesktopLeasePolicy failed");

        let desktop = WinVirtualDesktop::create_isolated(&desktop_name, lease)
            .expect("create_isolated failed");

        let charmap = r"C:\Windows\System32\charmap.exe";
        let notepad = r"C:\Windows\System32\notepad.exe";
        let app_path = if Path::new(charmap).exists() {
            charmap
        } else {
            notepad
        };

        let spec = SpawnAppSpec::new(app_path).with_wait_for_window_ms(10_000);
        let mut proc = desktop.spawn_process(&spec).expect("spawn_process failed");

        let win = desktop
            .wait_for_desktop_window(proc.pid(), 10_000)
            .expect("wait_for_desktop_window failed");
        assert_ne!(win.hwnd, 0);
        assert!(win.visible);
        assert!(win.bounds.is_valid());

        let windows = desktop.enum_windows().expect("enum_windows failed");
        assert!(
            windows.iter().any(|w| w.hwnd == win.hwnd),
            "expected hwnd {:#x} in enum_windows()",
            win.hwnd
        );

        let by_pid = desktop
            .find_window_by_title_or_pid(None, Some(proc.pid()))
            .expect("find_window_by_title_or_pid(pid) failed")
            .expect("expected spawned window found by pid");
        assert_eq!(by_pid.hwnd, win.hwnd);

        if !win.title.is_empty() {
            let title_piece: String = win.title.chars().take(4).collect();
            let by_title = desktop
                .find_window_by_title_or_pid(Some(&title_piece), None)
                .expect("find_window_by_title_or_pid(title) failed")
                .expect("expected spawned window found by title substring");
            assert_eq!(by_title.hwnd, win.hwnd);
        }

        let cap = desktop
            .capture_window(win.hwnd)
            .expect("capture_window failed");
        assert!(cap.width > 0);
        assert!(cap.height > 0);
        assert!(cap.non_zero_pixels > 0);
        let expected_len = (cap.width as usize) * (cap.height as usize) * 4;
        assert_eq!(cap.byte_len, expected_len);
        assert_eq!(cap.backend, "hdesk_printwindow_gdi");
        assert!(
            cap.pixel_hash.starts_with("0x"),
            "pixel_hash missing 0x prefix: {}",
            cap.pixel_hash
        );
        assert_eq!(cap.pixel_hash.len(), 18);

        let elements = desktop
            .probe_uia(win.hwnd, 32)
            .expect("probe_uia failed");
        assert!(!elements.is_empty(), "expected non-empty UIA/Win32 elements");

        assert_eq!(desktop.post_window_message(win.hwnd, 0x0000, 0, 0), Ok(()));
        assert_eq!(
            desktop.post_window_message(win.hwnd, 0x0102, 'a' as usize, 0),
            Ok(())
        );

        let after_fg = unsafe { GetForegroundWindow() };
        assert_eq!(
            after_fg, before_fg,
            "isolated HDESK test must not steal foreground focus"
        );

        proc.terminate().unwrap();
        assert!(!proc.is_running());
    }

    #[test]
    fn tier1_expired_lease_fails_closed() {
        let lease_id = format!("matrix_expired_{}", std::process::id());
        let desktop_name =
            format_isolated_desktop_name(&lease_id).expect("format_isolated_desktop_name failed");
        let expired_lease =
            DesktopLeasePolicy::new("expired lease check", 1_000, 1).expect("valid policy");
        let err = WinVirtualDesktop::create_isolated(&desktop_name, expired_lease)
            .expect_err("expected expired lease rejection");
        assert_eq!(err, PlatformError::PermissionDenied("desktop_lease_expired"));
    }

    #[test]
    fn tier2_watchable_os_virtual_desktop() {
        let unavail = unavailable_watchable_info("test_reason");
        assert!(!unavail.supported);
        assert_eq!(unavail.available_via, "IVirtualDesktopManager");
        assert_eq!(unavail.window_desktop_guid, None);
        assert!(!unavail.on_current_desktop);
        assert_eq!(unavail.watch_shortcut_forward, "Win+Ctrl+Right");
        assert_eq!(unavail.watch_shortcut_back, "Win+Ctrl+Left");
        assert_eq!(unavail.note, Some("test_reason".to_string()));

        if let Ok(mgr) = WatchableVirtualDesktopManager::new() {
            let before_fg = unsafe { GetForegroundWindow() };
            let win = OwnedTestWindow::create_no_activate();
            let hwnd_u64 = win.hwnd_u64();

            let info = mgr.inspect_window(hwnd_u64);
            assert_eq!(info.watch_shortcut_forward, "Win+Ctrl+Right");
            assert_eq!(info.watch_shortcut_back, "Win+Ctrl+Left");
            assert_eq!(info.available_via, "IVirtualDesktopManager");

            let after_fg = unsafe { GetForegroundWindow() };
            assert_eq!(
                after_fg, before_fg,
                "Tier 2 watchable probe must not steal foreground focus"
            );

            let active_list =
                enum_active_desktop_windows(Some(win.title()), Some(std::process::id()))
                    .expect("enum_active_desktop_windows failed");
            assert!(
                active_list.iter().any(|w| w.hwnd == hwnd_u64),
                "expected hwnd {hwnd_u64:#x} in enum_active_desktop_windows for title {:?}",
                win.title()
            );
            let active_found =
                find_active_desktop_window(Some(win.title()), Some(std::process::id()))
                    .expect("find_active_desktop_window failed")
                    .expect("expected active desktop window match");
            assert_eq!(active_found.hwnd, hwnd_u64);
            assert_eq!(
                unsafe { GetForegroundWindow() },
                before_fg,
                "active desktop discovery must not steal foreground focus"
            );

            assert_eq!(
                mgr.move_window_to_desktop(hwnd_u64, "not-a-valid-guid"),
                Err(PlatformError::PermissionDenied("invalid_desktop_guid"))
            );
            assert_eq!(
                mgr.move_window_to_desktop(hwnd_u64, "00000000-0000-0000-aéa-000000000000"),
                Err(PlatformError::PermissionDenied("invalid_desktop_guid"))
            );
        }
    }

    #[test]
    fn tier1_zero_uia_bare_gdi_window_resilience() {
        let before_fg = unsafe { GetForegroundWindow() };

        let seq = CLASS_SEQ.fetch_add(1, Ordering::Relaxed);
        let lease_id = format!("matrix_bare_gdi_{}_{}", std::process::id(), seq);
        let desktop_name =
            format_isolated_desktop_name(&lease_id).expect("format_isolated_desktop_name failed");
        let lease =
            DesktopLeasePolicy::new("tier1 zero uia bare gdi resilience", now_ms(), 60_000)
                .expect("DesktopLeasePolicy failed");
        let desktop = Arc::new(
            WinVirtualDesktop::create_isolated(&desktop_name, lease)
                .expect("create_isolated failed"),
        );

        let got_ping = Arc::new(AtomicBool::new(false));
        let got_ping_thread = Arc::clone(&got_ping);
        let desktop_thread = Arc::clone(&desktop);
        let (tx, rx) = mpsc::channel::<u64>();

        let thread_handle = thread::spawn(move || {
            let _desk_guard = desktop_thread
                .attach_current_thread()
                .expect("attach_current_thread failed");

            let class_name_str =
                format!("fractalpus_bare_gdi_{}_{}", std::process::id(), seq);
            let class_name_wide = to_wide_null(&class_name_str);
            let title_wide = to_wide_null("fractalpus_bare_gdi_window");
            let hmodule = unsafe { GetModuleHandleW(None).expect("GetModuleHandleW failed") };
            let wc = WNDCLASSW {
                lpfnWndProc: Some(bare_gdi_wnd_proc),
                hInstance: hmodule.into(),
                lpszClassName: PCWSTR(class_name_wide.as_ptr()),
                ..Default::default()
            };
            let atom = unsafe { RegisterClassW(&wc) };
            assert_ne!(atom, 0, "RegisterClassW failed");

            let hwnd = unsafe {
                CreateWindowExW(
                    Default::default(),
                    PCWSTR(class_name_wide.as_ptr()),
                    PCWSTR(title_wide.as_ptr()),
                    WS_OVERLAPPEDWINDOW,
                    0,
                    0,
                    240,
                    180,
                    None,
                    None,
                    hmodule,
                    None,
                )
            }
            .expect("CreateWindowExW failed");

            unsafe {
                SetWindowLongPtrW(
                    hwnd,
                    GWLP_USERDATA,
                    Arc::as_ptr(&got_ping_thread) as isize,
                );
                let _ = ShowWindow(hwnd, SW_SHOW);
            }

            tx.send(hwnd.0 as usize as u64)
                .expect("failed to send bare GDI hwnd");

            let mut msg = MSG::default();
            loop {
                let res = unsafe { GetMessageW(&mut msg, None, 0, 0) };
                if res.0 <= 0 {
                    break;
                }
                unsafe {
                    let _ = TranslateMessage(&msg);
                    DispatchMessageW(&msg);
                }
            }

            unsafe {
                let _ = UnregisterClassW(PCWSTR(class_name_wide.as_ptr()), hmodule);
            }
        });

        let hwnd_u64 = rx
            .recv_timeout(Duration::from_secs(5))
            .expect("timed out waiting for bare GDI hwnd");
        let guard = BareGdiWindowGuard {
            desktop: Arc::clone(&desktop),
            hwnd: hwnd_u64,
            thread: Some(thread_handle),
        };

        // Zero-UIA bare GDI window: probe_uia must degrade gracefully (never Err).
        let uia_res = desktop.probe_uia(hwnd_u64, 16);
        assert!(
            uia_res.is_ok(),
            "probe_uia must gracefully degrade on bare GDI window, got: {uia_res:?}"
        );

        let cap = desktop
            .capture_window(hwnd_u64)
            .expect("capture_window failed on bare GDI window");
        assert!(cap.width > 0);
        assert!(cap.height > 0);
        assert!(cap.non_zero_pixels > 0);
        assert_eq!(cap.backend, "hdesk_printwindow_gdi");

        assert_eq!(
            desktop.post_window_message(hwnd_u64, WM_TEST_PING, 42, 0),
            Ok(())
        );
        let deadline = Instant::now() + Duration::from_secs(2);
        while !got_ping.load(Ordering::SeqCst) && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(10));
        }
        assert!(
            got_ping.load(Ordering::SeqCst),
            "bare GDI window did not receive WM_USER+1 ping"
        );

        guard.close();

        let after_fg = unsafe { GetForegroundWindow() };
        assert_eq!(
            after_fg, before_fg,
            "bare GDI HDESK test must not steal foreground focus"
        );
    }

    #[test]
    fn tier3_foreground_copilot_gates() {
        let mut preempt_ctrl = ForegroundCopilotController::new(
            0,
            true,
            WinHumanInterruptSource::new(WinInterruptConfig::default()),
        );
        preempt_ctrl.trigger_human_preemption();
        assert_eq!(
            preempt_ctrl.check_ready(),
            Err(PlatformError::HumanPreempted)
        );
        assert!(!preempt_ctrl.is_armed());

        let mut kill_ctrl = ForegroundCopilotController::new(
            0,
            true,
            WinHumanInterruptSource::new(WinInterruptConfig::default()),
        );
        kill_ctrl.trigger_kill_switch();
        assert_eq!(
            kill_ctrl.check_ready(),
            Err(PlatformError::KillSwitchActive)
        );
        assert!(!kill_ctrl.is_armed());

        let mut disarmed_ctrl = ForegroundCopilotController::new(
            0,
            false,
            WinHumanInterruptSource::new(WinInterruptConfig::default()),
        );
        assert_eq!(
            disarmed_ctrl.check_ready(),
            Err(PlatformError::PermissionDenied("foreground_copilot_disarmed"))
        );
    }

    #[test]
    fn probe_desktop_matrix_capabilities_smoke() {
        let caps = probe_desktop_matrix_capabilities();
        assert!(caps.windows_live);
        assert_eq!(caps.os, "windows");
        assert!(caps.tier1_isolated_hdesk);
        assert!(caps.tier3_foreground_copilot);
    }

    #[test]
    fn msix_windowsapps_path_guard() {
        use fractalpus_ghost_hands::platform::virtual_desktop_win::is_msix_windowsapps_path;

        assert!(is_msix_windowsapps_path(
            r"C:\Program Files\WindowsApps\Microsoft.WindowsNotepad_1.0\Notepad\Notepad.exe"
        ));
        assert!(is_msix_windowsapps_path(
            "C:/Program Files/windowsapps/pkg/app.exe"
        ));
        assert!(!is_msix_windowsapps_path(r"C:\Windows\System32\notepad.exe"));
        assert!(!is_msix_windowsapps_path(r"C:\Windows\System32\charmap.exe"));

        let seq = CLASS_SEQ.fetch_add(1, Ordering::Relaxed);
        let lease_id = format!("matrix_msix_{}_{}", std::process::id(), seq);
        let desktop_name =
            format_isolated_desktop_name(&lease_id).expect("format_isolated_desktop_name failed");
        let lease =
            DesktopLeasePolicy::new("msix windowsapps guard", now_ms(), 60_000)
                .expect("DesktopLeasePolicy failed");
        let desktop = WinVirtualDesktop::create_isolated(&desktop_name, lease)
            .expect("create_isolated failed");

        let spec = SpawnAppSpec::new(
            r"C:\Program Files\WindowsApps\Fake.App_1.0\app.exe",
        );
        let err = desktop
            .spawn_process(&spec)
            .expect_err("expected WindowsApps path to be rejected");
        let msg = format!("{err:?}");
        assert!(
            msg.contains("msix_windowsapps_escape_blocked"),
            "expected msix_windowsapps_escape_blocked error, got: {msg}"
        );
    }

    #[test]
    fn opaque_black_rgb_pixel_check() {
        use fractalpus_ghost_hands::platform::dxgi_win::count_non_black_rgb_pixels;

        assert_eq!(count_non_black_rgb_pixels(&[0, 0, 0, 255]), 0);
        assert_eq!(count_non_black_rgb_pixels(&[0, 0, 0, 255, 0, 0, 0, 255]), 0);
        assert_eq!(count_non_black_rgb_pixels(&[10, 0, 0, 255]), 1);
    }

    #[test]
    fn desktop1_title_redaction_preserves_allowed_pids() {
        use fractalpus_ghost_hands::platform::virtual_desktop_win::{
            redact_external_window_titles, REDACTED_EXTERNAL_WINDOW_TITLE,
        };
        use fractalpus_ghost_hands::world_state::virtual_desktop::{DesktopWindowInfo, ScreenBounds};

        let self_pid = std::process::id();
        let allowed_pid = self_pid.wrapping_add(101);
        let external_pid = self_pid.wrapping_add(202);

        let sample = vec![
            DesktopWindowInfo {
                hwnd: 1,
                pid: self_pid,
                title: "self title".to_string(),
                class_name: "cls".to_string(),
                visible: true,
                bounds: ScreenBounds::new(0, 0, 100, 100),
            },
            DesktopWindowInfo {
                hwnd: 2,
                pid: allowed_pid,
                title: "allowed title".to_string(),
                class_name: "cls".to_string(),
                visible: true,
                bounds: ScreenBounds::new(0, 0, 100, 100),
            },
            DesktopWindowInfo {
                hwnd: 3,
                pid: external_pid,
                title: "secret external title".to_string(),
                class_name: "cls".to_string(),
                visible: true,
                bounds: ScreenBounds::new(0, 0, 100, 100),
            },
        ];

        let out = redact_external_window_titles(sample, &[allowed_pid]);
        assert_eq!(out[0].title, "self title");
        assert_eq!(out[1].title, "allowed title");
        assert_eq!(out[2].title, REDACTED_EXTERNAL_WINDOW_TITLE);
    }

    #[test]
    fn uia_probe_with_metadata_smoke() {
        use fractalpus_ghost_hands::platform::virtual_desktop_win::{
            UiaProbeOutcome, UIA_PROBE_TIMEOUT_MS,
        };

        let seq = CLASS_SEQ.fetch_add(1, Ordering::Relaxed);
        let lease_id = format!("matrix_uia_meta_{}_{}", std::process::id(), seq);
        let desktop_name =
            format_isolated_desktop_name(&lease_id).expect("format_isolated_desktop_name failed");
        let lease =
            DesktopLeasePolicy::new("uia probe with metadata smoke", now_ms(), 60_000)
                .expect("DesktopLeasePolicy failed");
        let desktop = WinVirtualDesktop::create_isolated(&desktop_name, lease)
            .expect("create_isolated failed");

        let charmap = r"C:\Windows\System32\charmap.exe";
        let notepad = r"C:\Windows\System32\notepad.exe";
        let app_path = if Path::new(charmap).exists() {
            charmap
        } else {
            notepad
        };

        let spec = SpawnAppSpec::new(app_path).with_wait_for_window_ms(10_000);
        let mut proc = desktop.spawn_process(&spec).expect("spawn_process failed");
        let win = desktop
            .wait_for_desktop_window(proc.pid(), 10_000)
            .expect("wait_for_desktop_window failed");

        let outcome: UiaProbeOutcome = desktop
            .probe_uia_with_metadata(win.hwnd, 32, UIA_PROBE_TIMEOUT_MS)
            .expect("probe_uia_with_metadata failed");
        let _ = &outcome;

        proc.terminate().unwrap();
    }
}
