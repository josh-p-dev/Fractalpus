use std::sync::atomic::{AtomicU32, AtomicU64, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::Duration;

use windows::core::PCWSTR;
use windows::Win32::Foundation::{COLORREF, HWND, LPARAM, LRESULT, RECT, WPARAM};
use windows::Win32::Graphics::Gdi::{
    BeginPaint, CreateSolidBrush, DeleteObject, EndPaint, FillRect, InvalidateRect, UpdateWindow,
    HBRUSH, HDC, PAINTSTRUCT,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GetClientRect,
    GetWindowLongPtrW, PeekMessageW, PostMessageW, RegisterClassW, SetWindowLongPtrW, ShowWindow,
    TranslateMessage, UnregisterClassW, CW_USEDEFAULT, GWLP_USERDATA, MSG, PM_REMOVE,
    SW_SHOWNOACTIVATE, WM_CHAR, WM_ERASEBKGND, WM_KEYDOWN, WM_KEYUP, WM_LBUTTONDOWN, WM_LBUTTONUP,
    WM_PAINT, WNDCLASSW, WS_OVERLAPPEDWINDOW,
};

use fractalpus_ghost_hands::perception::dirty_tiles::DirtyTileIndex;
use fractalpus_ghost_hands::platform::dxgi_win::{CaptureBackendKind, WinDxgiDuplicationSource};
use fractalpus_ghost_hands::platform::interrupt_win::WinHumanInterruptSource;
use fractalpus_ghost_hands::platform::HumanInterruptSource;
use fractalpus_ghost_hands::seat::arbiter::SeatArbiter;
use fractalpus_ghost_hands::seat::types::InterruptEvent;

use super::semantic::make_snapshot;
use super::types::{bgra_to_rgba, now_epoch_ms};

static CLASS_COUNTER: AtomicU64 = AtomicU64::new(1);

pub(crate) const COLOR_BLUE: u32 = rgb_to_colorref(32, 96, 180);
pub(crate) const COLOR_ORANGE: u32 = rgb_to_colorref(220, 80, 40);
const COLOR_GREEN: u32 = rgb_to_colorref(40, 180, 96);
const COLOR_PURPLE: u32 = rgb_to_colorref(150, 60, 200);
const COLOR_TEAL: u32 = rgb_to_colorref(30, 165, 175);

const fn rgb_to_colorref(r: u8, g: u8, b: u8) -> u32 {
    (r as u32) | ((g as u32) << 8) | ((b as u32) << 16)
}

struct WindowState {
    colorref: AtomicU32,
    clicks: AtomicU32,
    keys: AtomicU32,
}

pub(crate) struct OwnedDemoWindow {
    hwnd: HWND,
    class_name_w: Vec<u16>,
    state: Arc<WindowState>,
}

impl OwnedDemoWindow {
    pub(crate) fn create(initial_color: u32, title: &str) -> Result<Self, String> {
        let seq = CLASS_COUNTER.fetch_add(1, Ordering::Relaxed);
        let class_name = format!("FractalpusGhostHandsDemo_{}_{}", std::process::id(), seq);
        let class_name_w: Vec<u16> = class_name.encode_utf16().chain(Some(0)).collect();
        let title_w: Vec<u16> = title.encode_utf16().chain(Some(0)).collect();

        let hinstance = unsafe { GetModuleHandleW(None) }
            .map_err(|e| format!("GetModuleHandleW failed: {e}"))?;

        let wc = WNDCLASSW {
            lpfnWndProc: Some(demo_wnd_proc),
            hInstance: hinstance.into(),
            lpszClassName: PCWSTR(class_name_w.as_ptr()),
            ..Default::default()
        };

        let atom = unsafe { RegisterClassW(&wc) };
        if atom == 0 {
            return Err("RegisterClassW failed".to_string());
        }

        let hwnd = unsafe {
            CreateWindowExW(
                Default::default(),
                PCWSTR(class_name_w.as_ptr()),
                PCWSTR(title_w.as_ptr()),
                WS_OVERLAPPEDWINDOW,
                CW_USEDEFAULT,
                CW_USEDEFAULT,
                320,
                240,
                None,
                None,
                hinstance,
                None,
            )
        }
        .map_err(|e| {
            unsafe {
                let _ = UnregisterClassW(PCWSTR(class_name_w.as_ptr()), hinstance);
            }
            format!("CreateWindowExW failed: {e}")
        })?;

        let state = Arc::new(WindowState {
            colorref: AtomicU32::new(initial_color),
            clicks: AtomicU32::new(0),
            keys: AtomicU32::new(0),
        });

        let state_ptr = Arc::into_raw(Arc::clone(&state)) as isize;
        unsafe {
            SetWindowLongPtrW(hwnd, GWLP_USERDATA, state_ptr);
            let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
            let _ = UpdateWindow(hwnd);
        }
        pump_messages();

        Ok(Self {
            hwnd,
            class_name_w,
            state,
        })
    }

    pub(crate) fn hwnd_isize(&self) -> isize {
        self.hwnd.0 as isize
    }

    pub(crate) fn set_color_and_repaint(&self, colorref: u32) {
        self.state.colorref.store(colorref, Ordering::SeqCst);
        unsafe {
            let _ = InvalidateRect(self.hwnd, None, true);
            let _ = UpdateWindow(self.hwnd);
        }
        pump_messages();
    }

    fn client_center(&self) -> (i32, i32) {
        let mut rect = RECT::default();
        if unsafe { GetClientRect(self.hwnd, &mut rect).is_ok() } {
            let w = (rect.right - rect.left).max(1);
            let h = (rect.bottom - rect.top).max(1);
            (w / 2, h / 2)
        } else {
            (80, 60)
        }
    }

    pub(crate) fn check_preemption_and_lease(
        interrupt: &mut WinHumanInterruptSource,
        arbiter: &mut SeatArbiter,
        lease_expires_us: u64,
    ) -> Result<(), (bool, &'static str)> {
        let now_us = now_epoch_ms().saturating_mul(1000);
        if now_us >= lease_expires_us {
            arbiter.interrupt(InterruptEvent::Cancel);
            return Err((false, "lease_expired"));
        }
        if let Some(sample) = interrupt.poll_interrupt() {
            if interrupt.should_revoke_generation(&sample) {
                let event = if sample.takeover_detected {
                    InterruptEvent::HumanTakeover
                } else {
                    InterruptEvent::Cancel
                };
                arbiter.interrupt(event);
                let reason = if sample.takeover_detected {
                    "human_takeover_detected"
                } else {
                    "interrupt_revoked_generation"
                };
                return Err((true, reason));
            }
        }
        Ok(())
    }

    pub(crate) fn post_click_and_key(
        &self,
        interrupt: &mut WinHumanInterruptSource,
        arbiter: &mut SeatArbiter,
        lease_expires_us: u64,
    ) -> Result<(), (bool, String)> {
        Self::check_preemption_and_lease(interrupt, arbiter, lease_expires_us)
            .map_err(|(p, r)| (p, r.to_string()))?;
        let (cx, cy) = self.client_center();
        let lparam = LPARAM((((cy as u16) as isize) << 16) | ((cx as u16) as isize));
        unsafe {
            PostMessageW(self.hwnd, WM_LBUTTONDOWN, WPARAM(1), lparam)
                .map_err(|e| (false, format!("PostMessageW WM_LBUTTONDOWN failed: {e}")))?;
            PostMessageW(self.hwnd, WM_LBUTTONUP, WPARAM(0), lparam)
                .map_err(|e| (false, format!("PostMessageW WM_LBUTTONUP failed: {e}")))?;
        }
        Self::check_preemption_and_lease(interrupt, arbiter, lease_expires_us)
            .map_err(|(p, r)| (p, r.to_string()))?;
        unsafe {
            PostMessageW(self.hwnd, WM_KEYDOWN, WPARAM(0x41), LPARAM(0))
                .map_err(|e| (false, format!("PostMessageW WM_KEYDOWN failed: {e}")))?;
            PostMessageW(self.hwnd, WM_CHAR, WPARAM('A' as usize), LPARAM(0))
                .map_err(|e| (false, format!("PostMessageW WM_CHAR failed: {e}")))?;
            PostMessageW(self.hwnd, WM_KEYUP, WPARAM(0x41), LPARAM(0))
                .map_err(|e| (false, format!("PostMessageW WM_KEYUP failed: {e}")))?;
        }
        pump_messages();
        thread::sleep(Duration::from_millis(20));
        pump_messages();
        unsafe {
            let _ = InvalidateRect(self.hwnd, None, true);
            let _ = UpdateWindow(self.hwnd);
        }
        pump_messages();
        Ok(())
    }

    pub(crate) fn clicks(&self) -> u32 {
        self.state.clicks.load(Ordering::SeqCst)
    }

    pub(crate) fn keys(&self) -> u32 {
        self.state.keys.load(Ordering::SeqCst)
    }
}

impl Drop for OwnedDemoWindow {
    fn drop(&mut self) {
        unsafe {
            let ptr = SetWindowLongPtrW(self.hwnd, GWLP_USERDATA, 0);
            let _ = DestroyWindow(self.hwnd);
            if ptr != 0 {
                let _ = Arc::from_raw(ptr as *const WindowState);
            }
            if let Ok(hinstance) = GetModuleHandleW(None) {
                let _ = UnregisterClassW(PCWSTR(self.class_name_w.as_ptr()), hinstance);
            }
        }
    }
}

fn cycle_color(clicks: u32, keys: u32) -> u32 {
    match (clicks.wrapping_add(keys)) % 4 {
        0 => COLOR_ORANGE,
        1 => COLOR_GREEN,
        2 => COLOR_PURPLE,
        _ => COLOR_TEAL,
    }
}

unsafe extern "system" fn demo_wnd_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    let state_ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *const WindowState;
    match msg {
        WM_ERASEBKGND => LRESULT(1),
        WM_PAINT => {
            let mut ps = PAINTSTRUCT::default();
            let hdc: HDC = BeginPaint(hwnd, &mut ps);
            if !hdc.0.is_null() {
                let mut rect = RECT::default();
                if GetClientRect(hwnd, &mut rect).is_err() {
                    rect = ps.rcPaint;
                }
                let color = if !state_ptr.is_null() {
                    (*state_ptr).colorref.load(Ordering::SeqCst)
                } else {
                    COLOR_BLUE
                };
                let brush: HBRUSH = CreateSolidBrush(COLORREF(color));
                if !brush.0.is_null() {
                    FillRect(hdc, &rect, brush);
                    let _ = DeleteObject(brush);
                }
            }
            let _ = EndPaint(hwnd, &ps);
            LRESULT(0)
        }
        WM_LBUTTONDOWN => {
            if !state_ptr.is_null() {
                let state = &*state_ptr;
                let c = state.clicks.fetch_add(1, Ordering::SeqCst) + 1;
                let k = state.keys.load(Ordering::SeqCst);
                state.colorref.store(cycle_color(c, k), Ordering::SeqCst);
                let _ = InvalidateRect(hwnd, None, true);
            }
            LRESULT(0)
        }
        WM_LBUTTONUP | WM_CHAR | WM_KEYUP => LRESULT(0),
        WM_KEYDOWN => {
            if !state_ptr.is_null() {
                let state = &*state_ptr;
                let k = state.keys.fetch_add(1, Ordering::SeqCst) + 1;
                let c = state.clicks.load(Ordering::SeqCst);
                state.colorref.store(cycle_color(c, k), Ordering::SeqCst);
                let _ = InvalidateRect(hwnd, None, true);
            }
            LRESULT(0)
        }
        _ => DefWindowProcW(hwnd, msg, wparam, lparam),
    }
}

pub(crate) fn pump_messages() {
    let mut msg = MSG::default();
    while unsafe { PeekMessageW(&mut msg, None, 0, 0, PM_REMOVE).as_bool() } {
        unsafe {
            let _ = TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    }
}

pub(crate) fn backend_kind_str(kind: CaptureBackendKind) -> &'static str {
    kind.as_str()
}

pub(crate) fn capture_owned_demo_once(tile_index: &mut DirtyTileIndex) -> Result<(bool, usize), String> {
    let win = OwnedDemoWindow::create(COLOR_BLUE, "Fractalpus Ghost Hands Probe Demo")?;
    let mut source = WinDxgiDuplicationSource::new_for_hwnd("owned-demo", win.hwnd_isize(), 1)
        .map_err(|e| e.to_string())?;
    let frame = source.capture_pixels().map_err(|e| e.to_string())?;
    let rgba = bgra_to_rgba(&frame.bgra_pixels);
    let snap = make_snapshot(frame.frame.width, frame.frame.height, rgba, "owned-demo", 1);
    let summary = tile_index.index_snapshot(&snap).map_err(|e| e.to_string())?;
    Ok((!summary.dirty_tiles.is_empty(), summary.dirty_tiles.len()))
}
