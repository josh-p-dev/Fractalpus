//! Live Windows DXGI Desktop Duplication + PrintWindow/BitBlt fallback capture.
//!
//! Strictly HWND-scoped and fail-closed: window capture grants can never broaden
//! into full-display capture grants.

#![cfg(all(windows, feature = "windows_live"))]

use std::ffi::c_void;
use std::mem::size_of;
use std::sync::Arc;

use std::time::Duration;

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
    DXGI_OUTDUPL_FRAME_INFO, DXGI_OUTDUPL_MOVE_RECT,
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
const DEFAULT_HASH_TILE_SIZE: u32 = 64;
const DXGI_NONBLOCKING_TIMEOUT_MS: u32 = 0;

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

/// Zero-copy RAM-only dirty-tile observation result.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DxgiDirtyTileObservation {
    pub width: u32,
    pub height: u32,
    pub seq: u64,
    pub total_tiles: usize,
    pub dirty_tile_count: usize,
    pub dirty_rects: Vec<DirtyRect>,
    pub move_rect_count: usize,
    pub changed: bool,
    pub backend: CaptureBackendKind,
}

struct DxgiSession {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    duplication: IDXGIOutputDuplication,
    output_rect: RECT,
    staging_cache: Option<(StagingKey, ID3D11Texture2D)>,
    meta_buf: Vec<u8>,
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
    prev_tile_hashes: Vec<u64>,
    prev_tile_cols: usize,
    prev_tile_rows: usize,
    prev_tile_size: u32,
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
            prev_tile_hashes: Vec::new(),
            prev_tile_cols: 0,
            prev_tile_rows: 0,
            prev_tile_size: DEFAULT_HASH_TILE_SIZE,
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

    /// Attempt Windows.Graphics.Capture (WGC) HWND capture via `wgc_win`.
    pub fn try_capture_wgc(&self) -> Result<PixelCaptureFrame, PlatformError> {
        let wgc_frame = crate::platform::wgc_win::capture_hwnd_wgc_bgra(
            self.hwnd.0 as isize,
            Duration::from_millis(500),
        )?;
        let frame = DxgiFrame {
            surface_id: self.surface_id.clone(),
            width: wgc_frame.width,
            height: wgc_frame.height,
            seq: self.seq.saturating_add(1),
            window_incarnation: self.window_incarnation,
        };
        Ok(PixelCaptureFrame {
            frame,
            bgra_pixels: wgc_frame.bgra_pixels,
            pixel_hash: wgc_frame.pixel_hash,
            dirty_rects: vec![DirtyRect {
                x: 0,
                y: 0,
                width: wgc_frame.width,
                height: wgc_frame.height,
            }],
            backend: CaptureBackendKind::RustWgcHwnd,
        })
    }

    /// Reject any attempt to broaden a window grant into a full-display grant.
    pub fn try_grant_display(&self) -> Result<(), PlatformError> {
        Err(PlatformError::DisplayGrantForbidden)
    }

    /// Return the currently selected capture backend.
    pub fn backend_kind(&self) -> CaptureBackendKind {
        self.backend
    }

    /// Zero-copy RAM-only dirty-tile observation over mapped D3D11 staging memory.
    ///
    /// Never allocates a 33 MB frame buffer, never swaps BGRA->RGBA, and never writes PNGs.
    pub fn observe_dirty_tiles_in_ram(
        &mut self,
        tile_size: u32,
    ) -> Result<DxgiDirtyTileObservation, PlatformError> {
        let tile_size = tile_size.max(8);
        self.check_guards()?;

        let rect_kind = read_window_rect(self.hwnd)?;
        let win_rect = rect_kind.rect();
        let width = (win_rect.right - win_rect.left) as u32;
        let height = (win_rect.bottom - win_rect.top) as u32;
        if width == 0 || height == 0 {
            return Err(PlatformError::CaptureLost);
        }

        let cols = (width as usize).div_ceil(tile_size as usize);
        let rows = (height as usize).div_ceil(tile_size as usize);
        let total_tiles = cols * rows;

        if let CaptureRectKind::Window(screen_rect) = rect_kind {
            let outcome = match self.observe_via_dxgi_mapped(screen_rect, width, height, tile_size)
            {
                Ok(out) => Ok(out),
                Err(PlatformError::AccessLost) => {
                    // Auto-recreate persistent DXGI session once on DXGI_ERROR_ACCESS_LOST.
                    self.dxgi = try_init_dxgi(self.hwnd).ok();
                    if self.dxgi.is_some() {
                        self.backend = CaptureBackendKind::RustDxgiHwnd;
                        self.observe_via_dxgi_mapped(screen_rect, width, height, tile_size)
                    } else {
                        self.backend = CaptureBackendKind::RustPrintWindowHwnd;
                        Ok(DxgiObserveOutcome::UsePrintWindow)
                    }
                }
                Err(e) => Err(e),
            }?;

            match outcome {
                DxgiObserveOutcome::UnchangedTimeout => {
                    self.seq = self.seq.saturating_add(1);
                    return Ok(DxgiDirtyTileObservation {
                        width,
                        height,
                        seq: self.seq,
                        total_tiles,
                        dirty_tile_count: 0,
                        dirty_rects: Vec::new(),
                        move_rect_count: 0,
                        changed: false,
                        backend: CaptureBackendKind::RustDxgiHwnd,
                    });
                }
                DxgiObserveOutcome::Observed {
                    dirty_tile_count,
                    dirty_rects,
                    move_rect_count,
                } => {
                    self.seq = self.seq.saturating_add(1);
                    return Ok(DxgiDirtyTileObservation {
                        width,
                        height,
                        seq: self.seq,
                        total_tiles,
                        dirty_tile_count,
                        dirty_rects,
                        move_rect_count,
                        changed: dirty_tile_count > 0 || move_rect_count > 0,
                        backend: CaptureBackendKind::RustDxgiHwnd,
                    });
                }
                DxgiObserveOutcome::UsePrintWindow => {}
            }
        }

        // Fallback: PrintWindow/BitBlt into temporary buffer, hash tiles without retaining prev_pixels.
        let use_window_dc = matches!(rect_kind, CaptureRectKind::Window(_));
        let pixels = capture_via_print_window_or_bitblt(self.hwnd, width, height, use_window_dc)?;
        let (dirty_tile_count, dirty_rects) =
            self.diff_and_update_tile_hashes_slice(&pixels, width, height, (width as usize) * 4, tile_size);
        self.seq = self.seq.saturating_add(1);
        Ok(DxgiDirtyTileObservation {
            width,
            height,
            seq: self.seq,
            total_tiles,
            dirty_tile_count,
            dirty_rects,
            move_rect_count: 0,
            changed: dirty_tile_count > 0,
            backend: CaptureBackendKind::RustPrintWindowHwnd,
        })
    }

    fn check_guards(&self) -> Result<(), PlatformError> {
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
        Ok(())
    }

    /// Capture real 32-bpp BGRA pixels strictly cropped to the authorized HWND.
    pub fn capture_pixels(&mut self) -> Result<PixelCaptureFrame, PlatformError> {
        self.check_guards()?;

        let rect_kind = read_window_rect(self.hwnd)?;
        let win_rect = rect_kind.rect();
        let width = (win_rect.right - win_rect.left) as u32;
        let height = (win_rect.bottom - win_rect.top) as u32;
        if width == 0 || height == 0 {
            return Err(PlatformError::CaptureLost);
        }

        let (bgra_pixels, used_backend, dxgi_dirty_rects) = match rect_kind {
            CaptureRectKind::Client(_) => {
                // GetClientRect is client-relative, not screen coordinates; use client DC fallback.
                let pixels = capture_via_print_window_or_bitblt(self.hwnd, width, height, false)?;
                (pixels, CaptureBackendKind::RustPrintWindowHwnd, None)
            }
            CaptureRectKind::Window(screen_rect) => {
                let dxgi_res = match self.capture_via_dxgi(screen_rect, width, height) {
                    Err(PlatformError::AccessLost) => {
                        // Auto-recreate persistent DXGI session once on DXGI_ERROR_ACCESS_LOST.
                        self.dxgi = try_init_dxgi(self.hwnd).ok();
                        if self.dxgi.is_some() {
                            self.backend = CaptureBackendKind::RustDxgiHwnd;
                            self.capture_via_dxgi(screen_rect, width, height)
                        } else {
                            self.backend = CaptureBackendKind::RustPrintWindowHwnd;
                            Ok(DxgiCaptureOutcome::UsePrintWindow)
                        }
                    }
                    other => other,
                };
                match dxgi_res {
                    Ok(DxgiCaptureOutcome::Pixels {
                        pixels,
                        dirty_rects,
                    }) => (pixels, CaptureBackendKind::RustDxgiHwnd, dirty_rects),
                    Ok(DxgiCaptureOutcome::UnchangedTimeout) => {
                        // Keep DXGI session alive across DXGI_ERROR_WAIT_TIMEOUT.
                        let pixels =
                            capture_via_print_window_or_bitblt(self.hwnd, width, height, true)?;
                        (pixels, CaptureBackendKind::RustPrintWindowHwnd, None)
                    }
                    Ok(DxgiCaptureOutcome::UsePrintWindow) => {
                        // Keep DXGI session alive; this frame requires HWND-isolated PrintWindow.
                        let pixels =
                            capture_via_print_window_or_bitblt(self.hwnd, width, height, true)?;
                        (pixels, CaptureBackendKind::RustPrintWindowHwnd, None)
                    }
                    Err(PlatformError::AccessLost) => {
                        self.dxgi = None;
                        self.backend = CaptureBackendKind::RustPrintWindowHwnd;
                        let pixels =
                            capture_via_print_window_or_bitblt(self.hwnd, width, height, true)?;
                        (pixels, CaptureBackendKind::RustPrintWindowHwnd, None)
                    }
                    Err(err) => return Err(err),
                }
            }
        };

        let pixel_hash = fast_hash_bytes(&bgra_pixels);
        let (_, tile_dirty_rects) = self.diff_and_update_tile_hashes_slice(
            &bgra_pixels,
            width,
            height,
            (width as usize) * 4,
            DEFAULT_HASH_TILE_SIZE,
        );
        let dirty_rects = match dxgi_dirty_rects {
            Some(rects) if !rects.is_empty() => rects,
            _ => tile_dirty_rects,
        };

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

    fn diff_and_update_tile_hashes_slice(
        &mut self,
        pixels: &[u8],
        width: u32,
        height: u32,
        row_pitch: usize,
        tile_size: u32,
    ) -> (usize, Vec<DirtyRect>) {
        // SAFETY: `pixels` has at least `height * row_pitch` valid bytes when called from our buffers.
        unsafe {
            self.diff_and_update_tile_hashes_raw(pixels.as_ptr(), width, height, row_pitch, tile_size)
        }
    }

    unsafe fn diff_and_update_tile_hashes_raw(
        &mut self,
        base_ptr: *const u8,
        width: u32,
        height: u32,
        row_pitch: usize,
        tile_size: u32,
    ) -> (usize, Vec<DirtyRect>) {
        if width == 0 || height == 0 {
            return (0, Vec::new());
        }
        let ts = tile_size.max(8) as usize;
        let cols = (width as usize).div_ceil(ts);
        let rows = (height as usize).div_ceil(ts);
        let total = cols * rows;

        let geometry_changed = self.prev_width != width
            || self.prev_height != height
            || self.prev_tile_cols != cols
            || self.prev_tile_rows != rows
            || self.prev_tile_size != tile_size
            || self.prev_tile_hashes.len() != total;

        if geometry_changed {
            self.prev_tile_hashes.clear();
            self.prev_tile_hashes.resize(total, 0);
        }

        let mut dirty_count = 0usize;
        let mut dirty_rects = Vec::new();

        for ty in 0..rows {
            let y0 = ty * ts;
            let y1 = (y0 + ts).min(height as usize);
            for tx in 0..cols {
                let x0 = tx * ts;
                let x1 = (x0 + ts).min(width as usize);
                let byte_w = (x1 - x0) * 4;
                let mut h = 0xa076_1d64_78bd_642fu64;
                for y in y0..y1 {
                    let row_ptr = base_ptr.add(y * row_pitch + x0 * 4);
                    let slice = std::slice::from_raw_parts(row_ptr, byte_w);
                    h = wyhash_mix(h, fast_hash_bytes(slice));
                }
                let idx = ty * cols + tx;
                if geometry_changed || self.prev_tile_hashes[idx] != h {
                    self.prev_tile_hashes[idx] = h;
                    dirty_count += 1;
                    dirty_rects.push(DirtyRect {
                        x: x0 as i32,
                        y: y0 as i32,
                        width: (x1 - x0) as u32,
                        height: (y1 - y0) as u32,
                    });
                }
            }
        }

        self.prev_width = width;
        self.prev_height = height;
        self.prev_tile_cols = cols;
        self.prev_tile_rows = rows;
        self.prev_tile_size = tile_size;

        (dirty_count, dirty_rects)
    }

    fn observe_via_dxgi_mapped(
        &mut self,
        win_rect: RECT,
        _width: u32,
        _height: u32,
        tile_size: u32,
    ) -> Result<DxgiObserveOutcome, PlatformError> {
        let session = match self.dxgi.as_mut() {
            Some(s) => s,
            None => return Ok(DxgiObserveOutcome::UsePrintWindow),
        };

        // Clamp win_rect to the duplicated output rect (handles maximized windows whose
        // Win10/11 invisible resize borders extend ~8px outside the monitor bounds).
        let clamped_rect = RECT {
            left: win_rect.left.max(session.output_rect.left),
            top: win_rect.top.max(session.output_rect.top),
            right: win_rect.right.min(session.output_rect.right),
            bottom: win_rect.bottom.min(session.output_rect.bottom),
        };
        let clamped_w = (clamped_rect.right - clamped_rect.left).max(0) as u32;
        let clamped_h = (clamped_rect.bottom - clamped_rect.top).max(0) as u32;
        if clamped_w == 0 || clamped_h == 0 || !is_hwnd_unobstructed(self.hwnd, clamped_rect) {
            return Ok(DxgiObserveOutcome::UsePrintWindow);
        }

        let mut frame_info = DXGI_OUTDUPL_FRAME_INFO::default();
        let mut resource: Option<IDXGIResource> = None;
        let acquire_res = unsafe {
            session.duplication.AcquireNextFrame(
                DXGI_NONBLOCKING_TIMEOUT_MS,
                &mut frame_info,
                &mut resource,
            )
        };

        if let Err(err) = acquire_res {
            let code = err.code();
            if code == DXGI_ERROR_WAIT_TIMEOUT {
                return Ok(DxgiObserveOutcome::UnchangedTimeout);
            }
            if code == DXGI_ERROR_ACCESS_LOST {
                return Err(PlatformError::AccessLost);
            }
            return Ok(DxgiObserveOutcome::UsePrintWindow);
        }

        // Extract DXGI metadata (dirty rects + move rects) before releasing frame.
        let (dxgi_dirty_rects, move_rect_count) =
            extract_dxgi_metadata(session, &frame_info, clamped_rect);

        let mapped_staging: Result<(ID3D11Texture2D, D3D11_MAPPED_SUBRESOURCE), PlatformError> =
            (|| {
                let res = resource.ok_or(PlatformError::CaptureLost)?;
                let desktop_tex: ID3D11Texture2D =
                    res.cast().map_err(|_| PlatformError::CaptureLost)?;

                let box_left = (clamped_rect.left - session.output_rect.left) as u32;
                let box_top = (clamped_rect.top - session.output_rect.top) as u32;
                let staging_tex = get_or_create_staging(session, clamped_w, clamped_h)?;

                let src_box = D3D11_BOX {
                    left: box_left,
                    top: box_top,
                    front: 0,
                    right: box_left + clamped_w,
                    bottom: box_top + clamped_h,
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
                Ok((staging_tex, mapped))
            })();

        let _ = unsafe { session.duplication.ReleaseFrame() };

        let (staging_tex, mapped) = match mapped_staging {
            Ok(pair) => pair,
            Err(_) => return Ok(DxgiObserveOutcome::UsePrintWindow),
        };

        let (dirty_tile_count, tile_dirty_rects) = unsafe {
            self.diff_and_update_tile_hashes_raw(
                mapped.pData as *const u8,
                clamped_w,
                clamped_h,
                mapped.RowPitch as usize,
                tile_size,
            )
        };

        if let Some(s) = self.dxgi.as_ref() {
            unsafe {
                s.context.Unmap(&staging_tex, 0);
            }
        }

        let dirty_rects = if !dxgi_dirty_rects.is_empty() {
            dxgi_dirty_rects
        } else {
            tile_dirty_rects
        };

        Ok(DxgiObserveOutcome::Observed {
            dirty_tile_count,
            dirty_rects,
            move_rect_count,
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
            session.duplication.AcquireNextFrame(
                DXGI_NONBLOCKING_TIMEOUT_MS,
                &mut frame_info,
                &mut resource,
            )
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

        let (dxgi_dirty_rects, _move_count) =
            extract_dxgi_metadata(session, &frame_info, win_rect);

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

            let staging_tex = get_or_create_staging(session, crop_w, crop_h)?;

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

            Ok(DxgiCaptureOutcome::Pixels {
                pixels,
                dirty_rects: if dxgi_dirty_rects.is_empty() {
                    None
                } else {
                    Some(dxgi_dirty_rects)
                },
            })
        })();

        let _ = unsafe { session.duplication.ReleaseFrame() };
        result
    }
}

enum DxgiCaptureOutcome {
    Pixels {
        pixels: Vec<u8>,
        dirty_rects: Option<Vec<DirtyRect>>,
    },
    UnchangedTimeout,
    UsePrintWindow,
}

enum DxgiObserveOutcome {
    Observed {
        dirty_tile_count: usize,
        dirty_rects: Vec<DirtyRect>,
        move_rect_count: usize,
    },
    UnchangedTimeout,
    UsePrintWindow,
}

fn get_or_create_staging(
    session: &mut DxgiSession,
    width: u32,
    height: u32,
) -> Result<ID3D11Texture2D, PlatformError> {
    let staging_key: StagingKey = (width, height, DXGI_FORMAT_B8G8R8A8_UNORM.0 as u32);
    if let Some((key, tex)) = session.staging_cache.as_ref() {
        if *key == staging_key {
            return Ok(tex.clone());
        }
    }
    let staging_desc = D3D11_TEXTURE2D_DESC {
        Width: width,
        Height: height,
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
    Ok(tex)
}

fn extract_dxgi_metadata(
    session: &mut DxgiSession,
    frame_info: &DXGI_OUTDUPL_FRAME_INFO,
    win_rect: RECT,
) -> (Vec<DirtyRect>, usize) {
    let meta_size = frame_info.TotalMetadataBufferSize as usize;
    if meta_size == 0 {
        return (Vec::new(), 0);
    }
    if session.meta_buf.len() < meta_size {
        session.meta_buf.resize(meta_size, 0);
    }

    let mut move_count = 0usize;
    let mut move_buf_size: u32 = 0;
    let move_ptr = session.meta_buf.as_mut_ptr() as *mut DXGI_OUTDUPL_MOVE_RECT;
    let move_res = unsafe {
        session.duplication.GetFrameMoveRects(
            session.meta_buf.len() as u32,
            move_ptr,
            &mut move_buf_size,
        )
    };
    if move_res.is_ok() && move_buf_size > 0 {
        move_count = (move_buf_size as usize) / size_of::<DXGI_OUTDUPL_MOVE_RECT>();
    }

    let mut dirty_rects = Vec::new();
    let mut dirty_buf_size: u32 = 0;
    let dirty_ptr = session.meta_buf.as_mut_ptr() as *mut RECT;
    let dirty_res = unsafe {
        session.duplication.GetFrameDirtyRects(
            session.meta_buf.len() as u32,
            dirty_ptr,
            &mut dirty_buf_size,
        )
    };
    if dirty_res.is_ok() && dirty_buf_size > 0 {
        let count = (dirty_buf_size as usize) / size_of::<RECT>();
        let rects = unsafe { std::slice::from_raw_parts(dirty_ptr as *const RECT, count) };
        let out_left = session.output_rect.left;
        let out_top = session.output_rect.top;
        for r in rects {
            // Translate monitor-relative rect to screen coords, then clip to win_rect.
            let sl = out_left + r.left;
            let st = out_top + r.top;
            let sr = out_left + r.right;
            let sb = out_top + r.bottom;
            let cl = sl.max(win_rect.left);
            let ct = st.max(win_rect.top);
            let cr = sr.min(win_rect.right);
            let cb = sb.min(win_rect.bottom);
            if cr > cl && cb > ct {
                dirty_rects.push(DirtyRect {
                    x: cl - win_rect.left,
                    y: ct - win_rect.top,
                    width: (cr - cl) as u32,
                    height: (cb - ct) as u32,
                });
            }
        }
    }

    (dirty_rects, move_count)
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
        meta_buf: Vec::new(),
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

    let hash = fast_hash_bytes(&pixels);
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

#[inline]
fn wyhash_mix(a: u64, b: u64) -> u64 {
    let prod = (a as u128).wrapping_mul(b as u128);
    (prod as u64) ^ ((prod >> 64) as u64)
}

/// Fast 64-bit chunked hash (WYHASH-style 8-byte unrolled loop).
fn fast_hash_bytes(bytes: &[u8]) -> u64 {
    const P0: u64 = 0xa076_1d64_78bd_642f;
    const P1: u64 = 0xe703_7ed1_a0b4_28db;
    const P2: u64 = 0x8ebc_6af0_9c88_c6e3;

    let mut seed = P0 ^ (bytes.len() as u64);
    let mut chunks = bytes.chunks_exact(8);
    for chunk in &mut chunks {
        let word = u64::from_le_bytes([
            chunk[0], chunk[1], chunk[2], chunk[3], chunk[4], chunk[5], chunk[6], chunk[7],
        ]);
        seed = wyhash_mix(seed ^ word, P1);
    }
    let rem = chunks.remainder();
    if !rem.is_empty() {
        let mut tail = 0u64;
        for (i, &b) in rem.iter().enumerate() {
            tail |= (b as u64) << (i * 8);
        }
        seed = wyhash_mix(seed ^ tail, P2);
    }
    wyhash_mix(seed, P0)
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
