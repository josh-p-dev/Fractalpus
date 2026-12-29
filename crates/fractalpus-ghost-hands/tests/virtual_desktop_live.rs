#![cfg(all(target_os = "windows", feature = "windows_live"))]

use fractalpus_ghost_hands::world_state::virtual_desktop::{
    DesktopId, IsolatedSurface, MultiSurfaceRegistry, ScreenBounds, VirtualDesktopProbe,
    WS_EX_NOACTIVATE,
};
use windows::core::PCWSTR;
use windows::Win32::Foundation::{HWND, LPARAM, LRESULT, WPARAM};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DestroyWindow, GetForegroundWindow, GetWindowLongW, IsWindow,
    RegisterClassW, SetWindowPos, UnregisterClassW, GWL_EXSTYLE, SWP_NOACTIVATE, SWP_NOZORDER,
    WNDCLASSW, WS_EX_NOACTIVATE as WIN32_WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_POPUP,
};

unsafe extern "system" fn wnd_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    DefWindowProcW(hwnd, msg, wparam, lparam)
}

fn to_wide_null(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

#[test]
fn virtual_desktop_live_no_activate_probe() {
    let fg_before = unsafe { GetForegroundWindow() };

    let class_name_str = format!("fractalpus_ghost_hands_vdesk_live_{}", std::process::id());
    let class_name_wide = to_wide_null(&class_name_str);
    let class_name = PCWSTR(class_name_wide.as_ptr());

    let hmodule = unsafe { GetModuleHandleW(None).expect("GetModuleHandleW failed") };
    let wnd_class = WNDCLASSW {
        lpfnWndProc: Some(wnd_proc),
        hInstance: hmodule.into(),
        lpszClassName: class_name,
        ..Default::default()
    };

    let atom = unsafe { RegisterClassW(&wnd_class) };
    assert_ne!(atom, 0, "RegisterClassW failed");

    let window_title_wide = to_wide_null("fractalpus_ghost_hands_vdesk_live_probe");
    let window_title = PCWSTR(window_title_wide.as_ptr());

    let hwnd = unsafe {
        CreateWindowExW(
            WIN32_WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
            class_name,
            window_title,
            WS_POPUP,
            -32000,
            -32000,
            1,
            1,
            None,
            None,
            hmodule,
            None,
        )
    }
    .expect("CreateWindowExW failed");

    // Place off-screen without activating or changing z-order.
    unsafe {
        SetWindowPos(hwnd, None, -32000, -32000, 2, 2, SWP_NOACTIVATE | SWP_NOZORDER)
            .expect("SetWindowPos failed");
    }

    let desktop_id = DesktopId::new("win32-active");
    let registry = MultiSurfaceRegistry::new();
    let probe = VirtualDesktopProbe::new(desktop_id.clone(), registry);
    let bounds = ScreenBounds::new(-32000, -32000, 2, 2);
    let surface =
        IsolatedSurface::new(desktop_id.clone(), "vdesk-live-probe", bounds).expect("surface");

    let (placement, guard) = probe
        .place_no_activate_guard(surface, "cul_p15a_vdesk_live_l3")
        .expect("place_no_activate_guard failed");

    let ex_style = unsafe { GetWindowLongW(hwnd, GWL_EXSTYLE) } as u32;
    let has_no_activate = (ex_style & WIN32_WS_EX_NOACTIVATE.0) != 0
        && (ex_style & WS_EX_NOACTIVATE) != 0
        && placement.policy.is_non_disruptive();

    let fg_after = unsafe { GetForegroundWindow() };
    let foreground_stolen = fg_after != fg_before;
    let desktop_switched =
        !placement.active_desktop_unchanged || probe.active_desktop() != &desktop_id;

    // Deterministic teardown: release guard, destroy HWND, confirm !IsWindow, unregister class.
    let guard_release_ok = guard.release().is_ok();
    let registry_empty = probe.registry().is_empty().unwrap_or(false);
    let destroy_ok = unsafe { DestroyWindow(hwnd) }.is_ok();
    let is_window_after = unsafe { IsWindow(hwnd) }.as_bool();
    let unregister_ok = unsafe { UnregisterClassW(class_name, hmodule) }.is_ok();
    let teardown_ok =
        guard_release_ok && registry_empty && destroy_ok && !is_window_after && unregister_ok;

    println!(
        "RECEIPT foreground_stolen={} desktop_switched={} teardown_ok={} has_no_activate={}",
        foreground_stolen, desktop_switched, teardown_ok, has_no_activate
    );

    assert!(has_no_activate, "expected WS_EX_NOACTIVATE on test HWND");
    assert!(!foreground_stolen, "test HWND must not steal foreground focus");
    assert!(!desktop_switched, "test must not switch active virtual desktop");
    assert!(teardown_ok, "expected deterministic teardown of guard, HWND, and class");
}
