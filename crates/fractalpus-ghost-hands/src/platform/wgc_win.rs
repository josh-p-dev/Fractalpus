#![cfg(all(windows, feature = "windows_live"))]

use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

use windows::core::{IInspectable, Interface};
use windows::Foundation::{EventRegistrationToken, TypedEventHandler};
use windows::Graphics::Capture::{
    Direct3D11CaptureFramePool, GraphicsCaptureItem, GraphicsCaptureSession,
};
use windows::Graphics::DirectX::Direct3D11::IDirect3DDevice;
use windows::Graphics::DirectX::DirectXPixelFormat;
use windows::Graphics::SizeInt32;
use windows::Win32::Foundation::{HWND, RPC_E_CHANGED_MODE, S_FALSE};
use windows::Win32::Graphics::Direct3D::{D3D_DRIVER_TYPE_HARDWARE, D3D_DRIVER_TYPE_WARP};
use windows::Win32::Graphics::Direct3D11::{
    D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext, ID3D11Texture2D, D3D11_CPU_ACCESS_READ,
    D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAPPED_SUBRESOURCE, D3D11_MAP_READ, D3D11_SDK_VERSION,
    D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING,
};
use windows::Win32::Graphics::Dxgi::Common::DXGI_SAMPLE_DESC;
use windows::Win32::Graphics::Dxgi::IDXGIDevice;
use windows::Win32::System::WinRT::Direct3D11::{
    CreateDirect3D11DeviceFromDXGIDevice, IDirect3DDxgiInterfaceAccess,
};
use windows::Win32::System::WinRT::Graphics::Capture::IGraphicsCaptureItemInterop;
use windows::Win32::System::WinRT::{RoInitialize, RO_INIT_MULTITHREADED};
use windows::Win32::UI::WindowsAndMessaging::IsWindow;

use crate::platform::PlatformError;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct WgcFrame {
    pub width: u32,
    pub height: u32,
    pub bgra_pixels: Vec<u8>,
    pub pixel_hash: u64,
    pub capture_us: u64,
}

pub struct WgcWindowCaptureSession {
    d3d_device: ID3D11Device,
    d3d_context: ID3D11DeviceContext,
    winrt_device: IDirect3DDevice,
    frame_pool: Direct3D11CaptureFramePool,
    session: GraphicsCaptureSession,
    frame_arrived_token: EventRegistrationToken,
    frame_signal: Arc<(Mutex<bool>, Condvar)>,
    staging_texture: Option<ID3D11Texture2D>,
    staging_size: (u32, u32),
    last_content_size: SizeInt32,
    closed: bool,
}

fn ensure_winrt_initialized() -> Result<(), PlatformError> {
    let hr = unsafe { RoInitialize(RO_INIT_MULTITHREADED) };
    match hr {
        Ok(()) => Ok(()),
        Err(err) if err.code() == RPC_E_CHANGED_MODE || err.code() == S_FALSE => Ok(()),
        Err(err) => Err(PlatformError::OsBackendError(format!(
            "RoInitialize(RO_INIT_MULTITHREADED) failed: {}",
            err
        ))),
    }
}

fn create_d3d11_and_winrt_device(
) -> Result<(ID3D11Device, ID3D11DeviceContext, IDirect3DDevice), PlatformError> {
    let mut device: Option<ID3D11Device> = None;
    let mut context: Option<ID3D11DeviceContext> = None;

    let hw_result = unsafe {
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
    };

    if hw_result.is_err() {
        device = None;
        context = None;
        unsafe {
            D3D11CreateDevice(
                None,
                D3D_DRIVER_TYPE_WARP,
                None,
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                None,
                D3D11_SDK_VERSION,
                Some(&mut device),
                None,
                Some(&mut context),
            )
        }
        .map_err(|err| {
            PlatformError::OsBackendError(format!(
                "D3D11CreateDevice failed for both HARDWARE and WARP: {}",
                err
            ))
        })?;
    }

    let d3d_device = device.ok_or_else(|| {
        PlatformError::OsBackendError("D3D11CreateDevice returned null device".to_string())
    })?;
    let d3d_context = context.ok_or_else(|| {
        PlatformError::OsBackendError("D3D11CreateDevice returned null context".to_string())
    })?;

    let dxgi_device: IDXGIDevice = d3d_device.cast().map_err(|err| {
        PlatformError::OsBackendError(format!("ID3D11Device::cast::<IDXGIDevice> failed: {}", err))
    })?;

    let inspectable = unsafe { CreateDirect3D11DeviceFromDXGIDevice(&dxgi_device) }.map_err(
        |err| {
            PlatformError::OsBackendError(format!(
                "CreateDirect3D11DeviceFromDXGIDevice failed: {}",
                err
            ))
        },
    )?;

    let winrt_device: IDirect3DDevice = inspectable.cast().map_err(|err| {
        PlatformError::OsBackendError(format!(
            "CreateDirect3D11DeviceFromDXGIDevice cast to IDirect3DDevice failed: {}",
            err
        ))
    })?;

    Ok((d3d_device, d3d_context, winrt_device))
}

fn fnv1a_64(bytes: &[u8]) -> u64 {
    let mut hash: u64 = 0xcbf29ce484222325;
    for &b in bytes {
        hash ^= b as u64;
        hash = hash.wrapping_mul(0x100000001b3);
    }
    hash
}

impl WgcWindowCaptureSession {
    pub fn new_for_hwnd(hwnd: isize) -> Result<Self, PlatformError> {
        if hwnd == 0 {
            return Err(PlatformError::UnknownSurface(
                "cannot create WGC capture session for null HWND (0)".to_string(),
            ));
        }

        let win_hwnd = HWND(hwnd as *mut core::ffi::c_void);
        if !unsafe { IsWindow(win_hwnd).as_bool() } {
            return Err(PlatformError::UnknownSurface(format!(
                "HWND 0x{:x} is not a valid window",
                hwnd
            )));
        }

        ensure_winrt_initialized()?;
        let (d3d_device, d3d_context, winrt_device) = create_d3d11_and_winrt_device()?;

        let interop: IGraphicsCaptureItemInterop =
            windows::core::factory::<GraphicsCaptureItem, IGraphicsCaptureItemInterop>().map_err(
                |_| {
                    PlatformError::BackendUnavailable(
                        "Windows.Graphics.Capture IGraphicsCaptureItemInterop unavailable",
                    )
                },
            )?;

        let item: GraphicsCaptureItem = unsafe { interop.CreateForWindow(win_hwnd) }.map_err(
            |err| {
                PlatformError::OsBackendError(format!(
                    "IGraphicsCaptureItemInterop::CreateForWindow(0x{:x}) failed: {}",
                    hwnd, err
                ))
            },
        )?;

        let item_size = item.Size().map_err(|err| {
            PlatformError::OsBackendError(format!("GraphicsCaptureItem::Size failed: {}", err))
        })?;
        if item_size.Width <= 0 || item_size.Height <= 0 {
            return Err(PlatformError::UnknownSurface(format!(
                "window 0x{:x} has non-positive WGC size {}x{}",
                hwnd, item_size.Width, item_size.Height
            )));
        }

        let frame_pool = Direct3D11CaptureFramePool::CreateFreeThreaded(
            &winrt_device,
            DirectXPixelFormat::B8G8R8A8UIntNormalized,
            2,
            item_size,
        )
        .map_err(|err| {
            PlatformError::OsBackendError(format!(
                "Direct3D11CaptureFramePool::CreateFreeThreaded failed: {}",
                err
            ))
        })?;

        let session = frame_pool.CreateCaptureSession(&item).map_err(|err| {
            PlatformError::OsBackendError(format!(
                "Direct3D11CaptureFramePool::CreateCaptureSession failed: {}",
                err
            ))
        })?;

        // Best-effort disable yellow capture border (unsupported on older Windows 10 builds).
        let _ = session.SetIsBorderRequired(false);

        let frame_signal = Arc::new((Mutex::new(false), Condvar::new()));
        let signal_for_cb = Arc::clone(&frame_signal);
        let handler =
            TypedEventHandler::<Direct3D11CaptureFramePool, IInspectable>::new(move |_, _| {
                let (lock, cvar) = &*signal_for_cb;
                if let Ok(mut ready) = lock.lock() {
                    *ready = true;
                    cvar.notify_all();
                }
                Ok(())
            });

        let frame_arrived_token = frame_pool.FrameArrived(&handler).map_err(|err| {
            PlatformError::OsBackendError(format!(
                "Direct3D11CaptureFramePool::FrameArrived registration failed: {}",
                err
            ))
        })?;

        session.StartCapture().map_err(|err| {
            let _ = frame_pool.RemoveFrameArrived(frame_arrived_token);
            let _ = session.Close();
            let _ = frame_pool.Close();
            PlatformError::OsBackendError(format!(
                "GraphicsCaptureSession::StartCapture failed: {}",
                err
            ))
        })?;

        Ok(Self {
            d3d_device,
            d3d_context,
            winrt_device,
            frame_pool,
            session,
            frame_arrived_token,
            frame_signal,
            staging_texture: None,
            staging_size: (0, 0),
            last_content_size: item_size,
            closed: false,
        })
    }

    pub fn capture_next_frame(&mut self, timeout: Duration) -> Result<WgcFrame, PlatformError> {
        if self.closed {
            return Err(PlatformError::CaptureLost);
        }

        let start = Instant::now();
        let deadline = start + timeout;

        let frame = loop {
            match self.frame_pool.TryGetNextFrame() {
                Ok(frame) => break frame,
                Err(_) => {
                    let now = Instant::now();
                    if now >= deadline {
                        return Err(PlatformError::CaptureLost);
                    }
                    let remaining = deadline.saturating_duration_since(now);
                    let (lock, cvar) = &*self.frame_signal;
                    let mut ready = lock.lock().map_err(|_| {
                        PlatformError::OsBackendError("WGC frame signal mutex poisoned".to_string())
                    })?;
                    if !*ready {
                        let (guard, wait_res) =
                            cvar.wait_timeout(ready, remaining).map_err(|_| {
                                PlatformError::OsBackendError(
                                    "WGC frame signal condvar poisoned".to_string(),
                                )
                            })?;
                        ready = guard;
                        if wait_res.timed_out() && !*ready {
                            drop(ready);
                            if let Ok(frame) = self.frame_pool.TryGetNextFrame() {
                                break frame;
                            }
                            return Err(PlatformError::CaptureLost);
                        }
                    }
                    *ready = false;
                }
            }
        };

        let content_size = frame.ContentSize().unwrap_or(self.last_content_size);
        let surface = frame.Surface().map_err(|err| {
            let _ = frame.Close();
            PlatformError::OsBackendError(format!(
                "Direct3D11CaptureFrame::Surface failed: {}",
                err
            ))
        })?;

        let access: IDirect3DDxgiInterfaceAccess = surface.cast().map_err(|err| {
            let _ = frame.Close();
            PlatformError::OsBackendError(format!(
                "IDirect3DSurface::cast::<IDirect3DDxgiInterfaceAccess> failed: {}",
                err
            ))
        })?;

        let src_texture: ID3D11Texture2D = unsafe { access.GetInterface() }.map_err(|err| {
            let _ = frame.Close();
            PlatformError::OsBackendError(format!(
                "IDirect3DDxgiInterfaceAccess::GetInterface::<ID3D11Texture2D> failed: {}",
                err
            ))
        })?;

        let mut src_desc = D3D11_TEXTURE2D_DESC::default();
        unsafe { src_texture.GetDesc(&mut src_desc) };

        let width = src_desc.Width;
        let height = src_desc.Height;
        if width == 0 || height == 0 {
            let _ = frame.Close();
            return Err(PlatformError::CaptureLost);
        }

        if self.staging_texture.is_none() || self.staging_size != (width, height) {
            let staging_desc = D3D11_TEXTURE2D_DESC {
                Width: width,
                Height: height,
                MipLevels: 1,
                ArraySize: 1,
                Format: src_desc.Format,
                SampleDesc: DXGI_SAMPLE_DESC {
                    Count: 1,
                    Quality: 0,
                },
                Usage: D3D11_USAGE_STAGING,
                BindFlags: 0,
                CPUAccessFlags: D3D11_CPU_ACCESS_READ.0 as u32,
                MiscFlags: 0,
            };

            let mut staging: Option<ID3D11Texture2D> = None;
            unsafe {
                self.d3d_device
                    .CreateTexture2D(&staging_desc, None, Some(&mut staging))
            }
            .map_err(|err| {
                let _ = frame.Close();
                PlatformError::OsBackendError(format!(
                    "CreateTexture2D(STAGING) failed for {}x{}: {}",
                    width, height, err
                ))
            })?;

            self.staging_texture = staging;
            self.staging_size = (width, height);
        }

        let staging = self.staging_texture.as_ref().ok_or_else(|| {
            let _ = frame.Close();
            PlatformError::OsBackendError("missing cached WGC staging texture".to_string())
        })?;

        unsafe {
            self.d3d_context.CopyResource(staging, &src_texture);
        }

        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        unsafe {
            self.d3d_context
                .Map(staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
        }
        .map_err(|err| {
            let _ = frame.Close();
            PlatformError::OsBackendError(format!("ID3D11DeviceContext::Map failed: {}", err))
        })?;

        let row_bytes = (width as usize) * 4;
        let row_pitch = mapped.RowPitch as usize;
        let mut bgra_pixels = vec![0u8; row_bytes * (height as usize)];

        unsafe {
            let src_base = mapped.pData as *const u8;
            for y in 0..(height as usize) {
                let src_row = src_base.add(y * row_pitch);
                let dst_row = bgra_pixels.as_mut_ptr().add(y * row_bytes);
                std::ptr::copy_nonoverlapping(src_row, dst_row, row_bytes);
            }
            self.d3d_context.Unmap(staging, 0);
        }

        let _ = frame.Close();

        if content_size.Width > 0
            && content_size.Height > 0
            && (content_size.Width != self.last_content_size.Width
                || content_size.Height != self.last_content_size.Height)
        {
            let _ = self.frame_pool.Recreate(
                &self.winrt_device,
                DirectXPixelFormat::B8G8R8A8UIntNormalized,
                2,
                content_size,
            );
            self.last_content_size = content_size;
        }

        let pixel_hash = fnv1a_64(&bgra_pixels);
        let capture_us = start.elapsed().as_micros() as u64;

        Ok(WgcFrame {
            width,
            height,
            bgra_pixels,
            pixel_hash,
            capture_us,
        })
    }

    pub fn close(&mut self) {
        if self.closed {
            return;
        }
        self.closed = true;
        let _ = self.frame_pool.RemoveFrameArrived(self.frame_arrived_token);
        let _ = self.session.Close();
        let _ = self.frame_pool.Close();
        self.staging_texture = None;
        self.staging_size = (0, 0);
    }
}

impl Drop for WgcWindowCaptureSession {
    fn drop(&mut self) {
        self.close();
    }
}

pub fn capture_hwnd_wgc_bgra(hwnd: isize, timeout: Duration) -> Result<WgcFrame, PlatformError> {
    let mut session = WgcWindowCaptureSession::new_for_hwnd(hwnd)?;
    let result = session.capture_next_frame(timeout);
    session.close();
    result
}

/// Computes Shannon entropy in bits `[0.0, 8.0]` over per-pixel luma derived from BGRA bytes.
/// Returns `0.0` for empty or uniform frames, and `> 2.0` for structured multi-color frames.
pub fn shannon_entropy_bgra(bgra: &[u8]) -> f64 {
    let pixel_count = bgra.len() / 4;
    if pixel_count == 0 {
        return 0.0;
    }

    let mut counts = [0u64; 256];
    for px in bgra.chunks_exact(4) {
        let b = px[0] as u32;
        let g = px[1] as u32;
        let r = px[2] as u32;
        let luma = ((29 * b + 150 * g + 77 * r) >> 8) as usize;
        counts[luma] += 1;
    }

    let total = pixel_count as f64;
    let mut entropy = 0.0f64;
    for &c in &counts {
        if c > 0 {
            let p = (c as f64) / total;
            entropy -= p * p.log2();
        }
    }

    if entropy <= 0.0 {
        0.0
    } else {
        entropy.min(8.0)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shannon_entropy_empty_and_uniform_black_is_zero() {
        assert_eq!(shannon_entropy_bgra(&[]), 0.0);

        let black = vec![0u8; 64 * 64 * 4];
        assert_eq!(shannon_entropy_bgra(&black), 0.0);

        let mut opaque_black = Vec::with_capacity(64 * 64 * 4);
        for _ in 0..(64 * 64) {
            opaque_black.extend_from_slice(&[0, 0, 0, 255]);
        }
        assert_eq!(shannon_entropy_bgra(&opaque_black), 0.0);
    }

    #[test]
    fn shannon_entropy_structured_multicolor_gradient_exceeds_two_bits() {
        let width = 64u32;
        let height = 64u32;
        let mut bgra = Vec::with_capacity((width * height * 4) as usize);
        for y in 0..height {
            for x in 0..width {
                let r = ((x * 4) & 0xFF) as u8;
                let g = ((y * 4) & 0xFF) as u8;
                let b = (((x + y) * 2) & 0xFF) as u8;
                bgra.extend_from_slice(&[b, g, r, 255]);
            }
        }
        let entropy = shannon_entropy_bgra(&bgra);
        assert!(
            entropy > 2.0 && entropy <= 8.0,
            "expected multi-color gradient entropy in (2.0, 8.0], got {}",
            entropy
        );
    }

    #[test]
    fn invalid_zero_hwnd_returns_unknown_surface() {
        let res = WgcWindowCaptureSession::new_for_hwnd(0);
        assert!(
            matches!(res, Err(PlatformError::UnknownSurface(_))),
            "expected Err(PlatformError::UnknownSurface(_)), got {:?}",
            res.err()
        );
    }
}
