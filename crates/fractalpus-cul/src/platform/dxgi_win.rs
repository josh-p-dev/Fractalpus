//! Live Windows DXGI Desktop Duplication + PrintWindow/BitBlt fallback capture.
//!
//! Strictly HWND-scoped and fail-closed: window capture grants can never broaden
//! into full-display capture grants.

#![cfg(all(windows, feature = "windows_live"))]

use std::ffi::c_void;
use std::mem::size_of;
use std::sync::Arc;

use windows::core::Interface;
use windows::Win32::Foundation::{HWND, POINT, RECT};
use windows::Win32::Graphics::Direct3D::D3D_DRIVER_TYPE_HARDWARE;
use windows::Win32::Graphics::Direct3D11::{
    D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext, ID3D11Texture2D, D3D11_BOX,
    D3D11_CPU_ACCESS_READ, D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAPPED_SUBRESOURCE,
    D3D11_MAP_READ, D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING,
};
use windows::Win32::Graphics::Dxgi::Common::DXGI_FORMAT_B8G8R8A8_UNORM;
use windows::Win32::Graphics::Dxgi::{
    IDXGIAdapter, IDXGIDevice, IDXGIOutput, IDXGIOutput1, IDXGIOutputDuplication, IDXGIResource,
    DXGI_ERROR_ACCESS_LOST, DXGI_ERROR_UNSUPPORTED, DXGI_ERROR_WAIT_TIMEOUT,
    DXGI_OUTDUPL_FRAME_INFO,
};
use windows::Win32::Graphics::Gdi::{
    BitBlt, CreateCompatibleBitmap, CreateCompatibleDC, DeleteDC, DeleteObject, GetDC, GetDIBits,
    GetMonitorInfoW, GetWindowDC, MonitorFromWindow, ReleaseDC, SelectObject, BITMAPINFO,
    BITMAPINFOHEADER, BI_RGB, DIB_RGB_COLORS, HBITMAP, HDC, MONITORINFO, MONITOR_DEFAULTTONEAREST,
    SRCCOPY,
};
use windows::Win32::Storage::Xps::{PrintWindow, PRINT_WINDOW_FLAGS};
use windows::Win32::UI::WindowsAndMessaging::{
    GetAncestor, GetClientRect, GetWindowRect, IsIconic, IsWindow, WindowFromPoint, GA_ROOT,
};

use crate::platform::dxgi::{DxgiDuplicationSource, DxgiFrame};
use crate::platform::PlatformError;
use crate::world_state::{KillSwitch, SurfaceAllowlist, SurfaceId};

const PW_RENDERFULLCONTENT: u32 = 0x0000_0002;
const FNV1A_OFFSET_BASIS: u64 = 0xcbf2_9ce4_8422_2325;
const FNV1A_PRIME: u64 = 0x0000_0100_0000_01b3;
const DXGI_FRAME_TIMEOUT_MS: u32 = 16;

/// Active capture backend for a [`WinDxgiDuplicationSource`].
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CaptureBackendKind {
    DxgiDuplication,
    WindowBitBlt,
    RustWgcHwnd,
    RustDxgiHwnd,
    RustPrintWindowHwnd,
}

impl CaptureBackendKind {
    pub fn as_str(&self) -> &'static str {
        match self {
            CaptureBackendKind::RustWgcHwnd => "rust_wgc_hwnd",
            CaptureBackendKind::RustDxgiHwnd | CaptureBackendKind::DxgiDuplication => {
                "rust_dxgi_hwnd"
            }
            CaptureBackendKind::RustPrintWindowHwnd | CaptureBackendKind::WindowBitBlt => {
                "rust_printwindow_hwnd"
            }
        }
    }
}

#[derive(Clone, Copy, Debug)]
enum CaptureRectKind {
    Window(RECT),
    Client(RECT),
}

impl CaptureRectKind {
    fn rect(self) -> RECT {
        match self {
            CaptureRectKind::Window(r) | CaptureRectKind::Client(r) => r,
        }
    }
}

type StagingKey = (u32, u32, u32);

/// Axis-aligned dirty rectangle in HWND-relative pixel coordinates.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct DirtyRect {
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
}

/// Captured HWND-scoped BGRA pixel frame with hash and dirty rectangles.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PixelCaptureFrame {
    pub frame: DxgiFrame,
    pub bgra_pixels: Vec<u8>,
    pub pixel_hash: u64,
    pub dirty_rects: Vec<DirtyRect>,
    pub backend: CaptureBackendKind,
}

struct DxgiSession {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    duplication: IDXGIOutputDuplication,
    output_rect: RECT,
    staging_cache: Option<(StagingKey, ID3D11Texture2D)>,
}

/// Live Windows pixel capture source scoped to a single authorized HWND.
pub struct WinDxgiDuplicationSource {
    surface_id: String,
    hwnd: HWND,
    window_incarnation: u64,
    seq: u64,
    backend: CaptureBackendKind,
    dxgi: Option<DxgiSession>,
    kill_switch: Option<Arc<dyn KillSwitch>>,
    surface_allowlist: Option<Arc<dyn SurfaceAllowlist>>,
    allowlist_surface_id: Option<SurfaceId>,
    prev_pixels: Vec<u8>,
    prev_width: u32,
    prev_height: u32,
}

impl WinDxgiDuplicationSource {
    /// Construct a capture source bound to an existing HWND.
    ///
    /// Attempts to initialize DXGI Desktop Duplication for the monitor containing
    /// `hwnd`. If unavailable (e.g. RDP, headless, access denied, or unsupported),
    /// falls back cleanly to HWND-scoped Win32 `PrintWindow` / GDI `BitBlt`.
    pub fn new_for_hwnd(
        surface_id: impl Into<String>,
        hwnd: isize,
        window_incarnation: u64,
    ) -> Result<Self, PlatformError> {
        let surface_id = surface_id.into();
        let hwnd_val = HWND(hwnd as *mut c_void);

        let is_valid = unsafe { IsWindow(hwnd_val).as_bool() };
        if !is_valid {
            return Err(PlatformError::UnknownSurface(surface_id));
        }

        let (dxgi, backend) = match try_init_dxgi(hwnd_val) {
            Ok(session) => (Some(session), CaptureBackendKind::RustDxgiHwnd),
            Err(_) => (None, CaptureBackendKind::RustPrintWindowHwnd),
        };

        Ok(Self {
            surface_id,
            hwnd: hwnd_val,
            window_incarnation,
            seq: 0,
            backend,
            dxgi,
            kill_switch: None,
            surface_allowlist: None,
            allowlist_surface_id: None,
            prev_pixels: Vec::new(),
            prev_width: 0,
            prev_height: 0,
        })
    }

    /// Attach fail-closed kill-switch and surface allowlist guards checked on every capture.
    pub fn with_safety_guards(
        mut self,
        kill_switch: Arc<dyn KillSwitch>,
        surface_allowlist: Arc<dyn SurfaceAllowlist>,
    ) -> Self {
        self.kill_switch = Some(kill_switch);
        self.surface_allowlist = Some(surface_allowlist);
        self.allowlist_surface_id = Some(SurfaceId(self.hwnd.0 as usize as u64));
        self
    }

    /// Attempt Windows.Graphics.Capture (WGC) HWND capture.
    ///
    /// Fails closed because WinRT WGC features are not enabled in this build.
    pub fn try_capture_wgc(&self) -> Result<PixelCaptureFrame, PlatformError> {
        Err(PlatformError::BackendUnavailable("wgc_feature_disabled"))
    }

    /// Reject any attempt to broaden a window grant into a full-display grant.
    pub fn try_grant_display(&self) -> Result<(), PlatformError> {
        Err(PlatformError::DisplayGrantForbidden)
    }

    /// Return the currently selected capture backend.
    pub fn backend_kind(&self) -> CaptureBackendKind {
        self.backend
    }

    /// Capture real 32-bpp BGRA pixels strictly cropped to the authorized HWND.
    pub fn capture_pixels(&mut self) -> Result<PixelCaptureFrame, PlatformError> {
        if let Some(ks) = self.kill_switch.as_ref() {
            if ks.is_engaged() {
                return Err(PlatformError::KillSwitchActive);
            }
        }
        if let Some(allowlist) = self.surface_allowlist.as_ref() {
            let sid = self
                .allowlist_surface_id
                .unwrap_or_else(|| SurfaceId(self.hwnd.0 as usize as u64));
            if !allowlist.is_allowed(sid) {
                return Err(PlatformError::PermissionDenied("surface_not_allowed"));
            }
        }
        if !unsafe { IsWindow(self.hwnd).as_bool() } {
            return Err(PlatformError::CaptureLost);
        }
        if unsafe { IsIconic(self.hwnd).as_bool() } {
            return Err(PlatformError::BackendUnavailable("hwnd_minimized_or_occluded"));
        }

        let rect_kind = read_window_rect(self.hwnd)?;
        let win_rect = rect_kind.rect();
        let width = (win_rect.right - win_rect.left) as u32;
        let height = (win_rect.bottom - win_rect.top) as u32;
        if width == 0 || height == 0 {
            return Err(PlatformError::CaptureLost);
        }

        let (bgra_pixels, used_backend) = match rect_kind {
            CaptureRectKind::Client(_) => {
                // GetClientRect is client-relative, not screen coordinates; use client DC fallback.
                let pixels = capture_via_print_window_or_bitblt(self.hwnd, width, height, false)?;
                (pixels, CaptureBackendKind::RustPrintWindowHwnd)
            }
            CaptureRectKind::Window(screen_rect) => {
                match self.capture_via_dxgi(screen_rect, width, height) {
                    Ok(DxgiCaptureOutcome::Pixels(pixels)) => {
                        (pixels, CaptureBackendKind::RustDxgiHwnd)
                    }
                    Ok(DxgiCaptureOutcome::UnchangedTimeout) => {
                        // Keep DXGI session alive across DXGI_ERROR_WAIT_TIMEOUT.
                        if !self.prev_pixels.is_empty()
                            && self.prev_width == width
                            && self.prev_height == height
                        {
                            let pixels = self.prev_pixels.clone();
                            let pixel_hash = fnv1a_64(&pixels);
                            self.seq = self.seq.saturating_add(1);
                            let frame = DxgiFrame {
                                surface_id: self.surface_id.clone(),
                                width,
                                height,
                                seq: self.seq,
                                window_incarnation: self.window_incarnation,
                            };
                            return Ok(PixelCaptureFrame {
                                frame,
                                bgra_pixels: pixels,
                                pixel_hash,
                                dirty_rects: Vec::new(),
                                backend: CaptureBackendKind::RustDxgiHwnd,
                            });
                        }
                        let pixels =
                            capture_via_print_window_or_bitblt(self.hwnd, width, height, true)?;
                        (pixels, CaptureBackendKind::RustPrintWindowHwnd)
                    }
                    Ok(DxgiCaptureOutcome::UsePrintWindow) => {
                        // Keep DXGI session alive; this frame requires HWND-isolated PrintWindow.
                        let pixels =
                            capture_via_print_window_or_bitblt(self.hwnd, width, height, true)?;
                        (pixels, CaptureBackendKind::RustPrintWindowHwnd)
                    }
                    Err(PlatformError::AccessLost) => {
                        if self.dxgi.is_some() {
                            self.dxgi = None;
                            self.backend = CaptureBackendKind::RustPrintWindowHwnd;
                        }
                        let pixels =
                            capture_via_print_window_or_bitblt(self.hwnd, width, height, true)?;
                        (pixels, CaptureBackendKind::RustPrintWindowHwnd)
                    }
                    Err(err) => return Err(err),
                }
            }
        };

        let pixel_hash = fnv1a_64(&bgra_pixels);
        let dirty_rects = compute_dirty_rects(
            &self.prev_pixels,
            self.prev_width,
            self.prev_height,
            &bgra_pixels,
            width,
            height,
        );

        self.prev_pixels = bgra_pixels.clone();
        self.prev_width = width;
        self.prev_height = height;
        self.seq = self.seq.saturating_add(1);

        let frame = DxgiFrame {
            surface_id: self.surface_id.clone(),
            width,
            height,
            seq: self.seq,
            window_incarnation: self.window_incarnation,
        };

        Ok(PixelCaptureFrame {
            frame,
            bgra_pixels,
            pixel_hash,
            dirty_rects,
            backend: used_backend,
        })
    }

    fn capture_via_dxgi(
        &mut self,
        win_rect: RECT,
        width: u32,
        height: u32,
    ) -> Result<DxgiCaptureOutcome, PlatformError> {
        let session = match self.dxgi.as_mut() {
            Some(s) => s,
            None => return Ok(DxgiCaptureOutcome::UsePrintWindow),
        };

        // (a) Require full HWND containment inside the duplicated output rect (no partial spans).
        let fully_contained = win_rect.left >= session.output_rect.left
            && win_rect.top >= session.output_rect.top
            && win_rect.right <= session.output_rect.right
            && win_rect.bottom <= session.output_rect.bottom;
        if !fully_contained {
            return Ok(DxgiCaptureOutcome::UsePrintWindow);
        }

        // (b) Require unobstructed HWND at its 4 inset corners + center.
        if !is_hwnd_unobstructed(self.hwnd, win_rect) {
            return Ok(DxgiCaptureOutcome::UsePrintWindow);
        }

        let crop_left = win_rect.left;
        let crop_top = win_rect.top;
        let crop_right = win_rect.right;
        let crop_bottom = win_rect.bottom;
        if crop_right <= crop_left || crop_bottom <= crop_top {
            return Ok(DxgiCaptureOutcome::UsePrintWindow);
        }

        let mut frame_info = DXGI_OUTDUPL_FRAME_INFO::default();
        let mut resource: Option<IDXGIResource> = None;
        let acquire_res = unsafe {
            session
                .duplication
                .AcquireNextFrame(DXGI_FRAME_TIMEOUT_MS, &mut frame_info, &mut resource)
        };

        if let Err(err) = acquire_res {
            let code = err.code();
            if code == DXGI_ERROR_WAIT_TIMEOUT {
                // Normal for unchanged desktop; preserve DXGI session.
                return Ok(DxgiCaptureOutcome::UnchangedTimeout);
            }
            if code == DXGI_ERROR_ACCESS_LOST {
                return Err(PlatformError::AccessLost);
            }
            return Ok(DxgiCaptureOutcome::UsePrintWindow);
        }

        let result = (|| -> Result<DxgiCaptureOutcome, PlatformError> {
            let res = match resource {
                Some(r) => r,
                None => return Ok(DxgiCaptureOutcome::UsePrintWindow),
            };
            let desktop_tex: ID3D11Texture2D = res.cast().map_err(|_| PlatformError::CaptureLost)?;

            let box_left = (crop_left - session.output_rect.left) as u32;
            let box_top = (crop_top - session.output_rect.top) as u32;
            let crop_w = (crop_right - crop_left) as u32;
            let crop_h = (crop_bottom - crop_top) as u32;

            let staging_key: StagingKey = (crop_w, crop_h, DXGI_FORMAT_B8G8R8A8_UNORM.0 as u32);
            let staging_tex = match session.staging_cache.as_ref() {
                Some((key, tex)) if *key == staging_key => tex.clone(),
                _ => {
                    let staging_desc = D3D11_TEXTURE2D_DESC {
                        Width: crop_w,
                        Height: crop_h,
                        MipLevels: 1,
                        ArraySize: 1,
                        Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                        SampleDesc: windows::Win32::Graphics::Dxgi::Common::DXGI_SAMPLE_DESC {
                            Count: 1,
                            Quality: 0,
                        },
                        Usage: D3D11_USAGE_STAGING,
                        BindFlags: 0,
                        CPUAccessFlags: D3D11_CPU_ACCESS_READ.0 as u32,
                        MiscFlags: 0,
                    };

                    let mut created: Option<ID3D11Texture2D> = None;
                    unsafe {
                        session
                            .device
                            .CreateTexture2D(&staging_desc, None, Some(&mut created))
                            .map_err(|_| PlatformError::CaptureLost)?;
                    }
                    let tex = created.ok_or(PlatformError::CaptureLost)?;
                    session.staging_cache = Some((staging_key, tex.clone()));
                    tex
                }
            };

            let src_box = D3D11_BOX {
                left: box_left,
                top: box_top,
                front: 0,
                right: box_left + crop_w,
                bottom: box_top + crop_h,
                back: 1,
            };

            unsafe {
                session.context.CopySubresourceRegion(
                    &staging_tex,
                    0,
                    0,
                    0,
                    0,
                    &desktop_tex,
                    0,
                    Some(&src_box),
                );
            }

            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            unsafe {
                session
                    .context
                    .Map(&staging_tex, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
                    .map_err(|_| PlatformError::CaptureLost)?;
            }

            let mut pixels = vec![0u8; (width as usize) * (height as usize) * 4];
            let dst_x_off = (crop_left - win_rect.left) as usize;
            let dst_y_off = (crop_top - win_rect.top) as usize;
            let copy_row_bytes = (crop_w as usize) * 4;
            let src_pitch = mapped.RowPitch as usize;
            let dst_pitch = (width as usize) * 4;
            let src_ptr = mapped.pData as *const u8;

            unsafe {
                for row in 0..(crop_h as usize) {
                    let s = src_ptr.add(row * src_pitch);
                    let d_offset = (dst_y_off + row) * dst_pitch + dst_x_off * 4;
                    let d = pixels.as_mut_ptr().add(d_offset);
                    std::ptr::copy_nonoverlapping(s, d, copy_row_bytes);
                }
                session.context.Unmap(&staging_tex, 0);
            }

            Ok(DxgiCaptureOutcome::Pixels(pixels))
        })();

        let _ = unsafe { session.duplication.ReleaseFrame() };
        result
    }
}

enum DxgiCaptureOutcome {
    Pixels(Vec<u8>),
    UnchangedTimeout,
    UsePrintWindow,
}

fn is_hwnd_unobstructed(hwnd: HWND, rect: RECT) -> bool {
    let w = rect.right - rect.left;
    let h = rect.bottom - rect.top;
    if w <= 2 || h <= 2 {
        return false;
    }
    let inset_x = (w / 4).clamp(1, 8);
    let inset_y = (h / 4).clamp(1, 8);
    let pts = [
        POINT { x: rect.left + inset_x, y: rect.top + inset_y },
        POINT { x: rect.right - inset_x, y: rect.top + inset_y },
        POINT { x: rect.left + inset_x, y: rect.bottom - inset_y },
        POINT { x: rect.right - inset_x, y: rect.bottom - inset_y },
        POINT { x: rect.left + w / 2, y: rect.top + h / 2 },
    ];
    for pt in pts {
        let hit = unsafe { WindowFromPoint(pt) };
        if hit.0.is_null() {
            return false;
        }
        let root = unsafe { GetAncestor(hit, GA_ROOT) };
        if hit != hwnd && root != hwnd {
            return false;
        }
    }
    true
}

impl DxgiDuplicationSource for WinDxgiDuplicationSource {
    fn acquire_frame(&mut self, surface_id: &str) -> Result<DxgiFrame, PlatformError> {
        if surface_id != self.surface_id {
            return Err(PlatformError::UnknownSurface(surface_id.to_string()));
        }
        let pf = self.capture_pixels()?;
        Ok(pf.frame)
    }

    fn is_available(&self) -> bool {
        unsafe { IsWindow(self.hwnd).as_bool() }
    }
}

fn try_init_dxgi(hwnd: HWND) -> Result<DxgiSession, PlatformError> {
    let hmonitor = unsafe { MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST) };
    let mut monitor_info = MONITORINFO {
        cbSize: size_of::<MONITORINFO>() as u32,
        ..Default::default()
    };
    let ok = unsafe { GetMonitorInfoW(hmonitor, &mut monitor_info).as_bool() };
    let target_rect = if ok {
        monitor_info.rcMonitor
    } else {
        return Err(PlatformError::BackendUnavailable("monitor_info_failed"));
    };

    let mut device: Option<ID3D11Device> = None;
    let mut context: Option<ID3D11DeviceContext> = None;
    unsafe {
        D3D11CreateDevice(
            None,
            D3D_DRIVER_TYPE_HARDWARE,
            None,
            D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            None,
            D3D11_SDK_VERSION,
            Some(&mut device),
            None,
            Some(&mut context),
        )
        .map_err(|_| PlatformError::BackendUnavailable("d3d11_create_device_failed"))?;
    }

    let device = device.ok_or(PlatformError::BackendUnavailable("d3d11_device_null"))?;
    let context = context.ok_or(PlatformError::BackendUnavailable("d3d11_context_null"))?;

    let dxgi_device: IDXGIDevice = device
        .cast()
        .map_err(|_| PlatformError::BackendUnavailable("dxgi_device_cast_failed"))?;
    let adapter: IDXGIAdapter = unsafe {
        dxgi_device
            .GetAdapter()
            .map_err(|_| PlatformError::BackendUnavailable("dxgi_get_adapter_failed"))?
    };

    let mut matched_output: Option<(IDXGIOutput, RECT)> = None;
    let mut idx: u32 = 0;
    loop {
        let output = match unsafe { adapter.EnumOutputs(idx) } {
            Ok(out) => out,
            Err(_) => break,
        };
        if let Ok(desc) = unsafe { output.GetDesc() } {
            let r = desc.DesktopCoordinates;
            if r.left == target_rect.left
                && r.top == target_rect.top
                && r.right == target_rect.right
                && r.bottom == target_rect.bottom
            {
                matched_output = Some((output, r));
                break;
            }
            if matched_output.is_none() {
                matched_output = Some((output, r));
            }
        }
        idx += 1;
    }

    let (output, output_rect) =
        matched_output.ok_or(PlatformError::BackendUnavailable("dxgi_no_output"))?;
    let output1: IDXGIOutput1 = output
        .cast()
        .map_err(|_| PlatformError::BackendUnavailable("dxgi_output1_cast_failed"))?;

    let duplication = unsafe {
        output1.DuplicateOutput(&device).map_err(|err| {
            if err.code() == DXGI_ERROR_UNSUPPORTED {
                PlatformError::BackendUnavailable("dxgi_unsupported")
            } else {
                PlatformError::PermissionDenied("dxgi_duplicate_output_denied")
            }
        })?
    };

    Ok(DxgiSession {
        device,
        context,
        duplication,
        output_rect,
        staging_cache: None,
    })
}

fn read_window_rect(hwnd: HWND) -> Result<CaptureRectKind, PlatformError> {
    let mut rect = RECT::default();
    if unsafe { GetWindowRect(hwnd, &mut rect).is_ok() } {
        let w = rect.right - rect.left;
        let h = rect.bottom - rect.top;
        if w > 0 && h > 0 {
            return Ok(CaptureRectKind::Window(rect));
        }
    }
    let mut client = RECT::default();
    if unsafe { GetClientRect(hwnd, &mut client).is_ok() } {
        let w = client.right - client.left;
        let h = client.bottom - client.top;
        if w > 0 && h > 0 {
            return Ok(CaptureRectKind::Client(client));
        }
    }
    Err(PlatformError::CaptureLost)
}

/// Count BGRA pixels with at least one non-zero RGB channel (`B != 0 || G != 0 || R != 0`),
/// ignoring the alpha byte (`p[3]`) so opaque-black `[0, 0, 0, 255]` frames return `0`.
pub fn count_non_black_rgb_pixels(bgra: &[u8]) -> usize {
    bgra.chunks_exact(4)
        .filter(|p| p[0] != 0 || p[1] != 0 || p[2] != 0)
        .count()
}

/// Capture an HWND directly via `PrintWindow` / GDI `BitBlt` without ever
/// attempting DXGI Desktop Duplication.
///
/// On Windows 11 isolated `HDESK` desktops, `PW_RENDERFULLCONTENT` can yield an
/// all-zero buffer for some windows; when that happens, a second pass using
/// classic `PrintWindow(..., PRINT_WINDOW_FLAGS(0))` (with `BitBlt` fallback)
/// is attempted and returned if it contains any non-zero byte.
pub fn capture_hwnd_print_window_bgra(
    hwnd: isize,
) -> Result<(u32, u32, Vec<u8>, u64), PlatformError> {
    if hwnd == 0 {
        return Err(PlatformError::UnknownSurface(format!("{hwnd:#x}")));
    }
    let hwnd_val = HWND(hwnd as *mut c_void);
    if !unsafe { IsWindow(hwnd_val).as_bool() } {
        return Err(PlatformError::UnknownSurface(format!("{hwnd:#x}")));
    }
    if unsafe { IsIconic(hwnd_val).as_bool() } {
        return Err(PlatformError::BackendUnavailable("hwnd_minimized_or_occluded"));
    }

    let rect_kind = read_window_rect(hwnd_val)?;
    let win_rect = rect_kind.rect();
    let width = (win_rect.right - win_rect.left) as u32;
    let height = (win_rect.bottom - win_rect.top) as u32;
    if width == 0 || height == 0 {
        return Err(PlatformError::CaptureLost);
    }

    let use_window_dc = matches!(rect_kind, CaptureRectKind::Window(_));
    let mut pixels = capture_via_print_window_or_bitblt(hwnd_val, width, height, use_window_dc)?;
    if count_non_black_rgb_pixels(&pixels) == 0 {
        if let Ok(fallback) = capture_via_print_window_with_flags(
            hwnd_val,
            width,
            height,
            use_window_dc,
            PRINT_WINDOW_FLAGS(0),
        ) {
            if count_non_black_rgb_pixels(&fallback) > 0 {
                pixels = fallback;
            }
        }
    }

    let hash = fnv1a_64(&pixels);
    Ok((width, height, pixels, hash))
}

fn capture_via_print_window_or_bitblt(
    hwnd: HWND,
    width: u32,
    height: u32,
    use_window_dc: bool,
) -> Result<Vec<u8>, PlatformError> {
    capture_via_print_window_with_flags(
        hwnd,
        width,
        height,
        use_window_dc,
        PRINT_WINDOW_FLAGS(PW_RENDERFULLCONTENT),
    )
}

fn capture_via_print_window_with_flags(
    hwnd: HWND,
    width: u32,
    height: u32,
    use_window_dc: bool,
    pw_flags: PRINT_WINDOW_FLAGS,
) -> Result<Vec<u8>, PlatformError> {
    let hdc_win: HDC = if use_window_dc {
        unsafe { GetWindowDC(hwnd) }
    } else {
        unsafe { GetDC(hwnd) }
    };
    if hdc_win.0.is_null() {
        return Err(PlatformError::CaptureLost);
    }

    let hdc_mem: HDC = unsafe { CreateCompatibleDC(hdc_win) };
    if hdc_mem.0.is_null() {
        unsafe {
            let _ = ReleaseDC(hwnd, hdc_win);
        }
        return Err(PlatformError::CaptureLost);
    }

    let hbmp: HBITMAP = unsafe { CreateCompatibleBitmap(hdc_win, width as i32, height as i32) };
    if hbmp.0.is_null() {
        unsafe {
            let _ = DeleteDC(hdc_mem);
            let _ = ReleaseDC(hwnd, hdc_win);
        }
        return Err(PlatformError::CaptureLost);
    }

    let old_obj = unsafe { SelectObject(hdc_mem, hbmp) };

    let printed = unsafe { PrintWindow(hwnd, hdc_mem, pw_flags) };
    if !printed.as_bool() {
        let blt_res = unsafe {
            BitBlt(
                hdc_mem,
                0,
                0,
                width as i32,
                height as i32,
                hdc_win,
                0,
                0,
                SRCCOPY,
            )
        };
        if blt_res.is_err() {
            unsafe {
                SelectObject(hdc_mem, old_obj);
                let _ = DeleteObject(hbmp);
                let _ = DeleteDC(hdc_mem);
                let _ = ReleaseDC(hwnd, hdc_win);
            }
            return Err(PlatformError::CaptureLost);
        }
    }

    let mut bmi = BITMAPINFO {
        bmiHeader: BITMAPINFOHEADER {
            biSize: size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: width as i32,
            // Negative height requests a top-down DIB.
            biHeight: -(height as i32),
            biPlanes: 1,
            biBitCount: 32,
            biCompression: BI_RGB.0,
            biSizeImage: 0,
            biXPelsPerMeter: 0,
            biYPelsPerMeter: 0,
            biClrUsed: 0,
            biClrImportant: 0,
        },
        bmiColors: Default::default(),
    };

    // Deselect bitmap from hdc_mem before calling GetDIBits per Win32 GDI contract.
    unsafe {
        SelectObject(hdc_mem, old_obj);
    }

    let byte_len = (width as usize) * (height as usize) * 4;
    let mut pixels = vec![0u8; byte_len];
    let scan_lines = unsafe {
        GetDIBits(
            hdc_mem,
            hbmp,
            0,
            height,
            Some(pixels.as_mut_ptr() as *mut c_void),
            &mut bmi,
            DIB_RGB_COLORS,
        )
    };

    unsafe {
        let _ = DeleteObject(hbmp);
        let _ = DeleteDC(hdc_mem);
        let _ = ReleaseDC(hwnd, hdc_win);
    }

    if scan_lines != height as i32 {
        return Err(PlatformError::CaptureLost);
    }

    Ok(pixels)
}

fn fnv1a_64(bytes: &[u8]) -> u64 {
    let mut hash = FNV1A_OFFSET_BASIS;
    for &b in bytes {
        hash ^= b as u64;
        hash = hash.wrapping_mul(FNV1A_PRIME);
    }
    hash
}

fn compute_dirty_rects(
    prev: &[u8],
    prev_w: u32,
    prev_h: u32,
    curr: &[u8],
    curr_w: u32,
    curr_h: u32,
) -> Vec<DirtyRect> {
    if curr_w == 0 || curr_h == 0 {
        return Vec::new();
    }
    if prev.is_empty() || prev_w != curr_w || prev_h != curr_h || prev.len() != curr.len() {
        return vec![DirtyRect {
            x: 0,
            y: 0,
            width: curr_w,
            height: curr_h,
        }];
    }

    let stride = (curr_w as usize) * 4;
    let mut min_x = curr_w;
    let mut min_y = curr_h;
    let mut max_x: u32 = 0;
    let mut max_y: u32 = 0;
    let mut any_dirty = false;

    for y in 0..curr_h {
        let row_start = (y as usize) * stride;
        let row_end = row_start + stride;
        if prev[row_start..row_end] == curr[row_start..row_end] {
            continue;
        }
        any_dirty = true;
        if y < min_y {
            min_y = y;
        }
        if y > max_y {
            max_y = y;
        }
        for x in 0..curr_w {
            let px = row_start + (x as usize) * 4;
            if prev[px..px + 4] != curr[px..px + 4] {
                if x < min_x {
                    min_x = x;
                }
                if x > max_x {
                    max_x = x;
                }
            }
        }
    }

    if !any_dirty {
        Vec::new()
    } else {
        vec![DirtyRect {
            x: min_x as i32,
            y: min_y as i32,
            width: (max_x - min_x) + 1,
            height: (max_y - min_y) + 1,
        }]
    }
}

#[cfg(test)]
mod tests {
    use super::count_non_black_rgb_pixels;

    #[test]
    fn opaque_black_returns_zero() {
        assert_eq!(count_non_black_rgb_pixels(&[0, 0, 0, 255, 0, 0, 0, 255]), 0);
    }

    #[test]
    fn single_non_black_rgb_channel_counts_as_one() {
        assert_eq!(count_non_black_rgb_pixels(&[1, 0, 0, 255, 0, 0, 0, 255]), 1);
        assert_eq!(count_non_black_rgb_pixels(&[0, 2, 0, 255, 0, 0, 0, 255]), 1);
        assert_eq!(count_non_black_rgb_pixels(&[0, 0, 3, 255, 0, 0, 0, 255]), 1);
    }

    #[test]
    fn partial_tail_bytes_are_ignored() {
        assert_eq!(count_non_black_rgb_pixels(&[0, 0, 0, 255, 9, 9]), 0);
    }
}
