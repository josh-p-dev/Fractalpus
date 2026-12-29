//! Display topology, DPI-aware coordinate conversion, and surface allowlist enforcement.

use std::collections::BTreeMap;

use crate::platform::PlatformError;

/// Operational state of a physical or virtual display.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DisplayStatus {
    Active,
    Unconfirmed,
    Dead,
}

/// Half-open monitor rectangle `[left, right) x [top, bottom)`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct MonitorRect {
    pub left: i32,
    pub top: i32,
    pub right: i32,
    pub bottom: i32,
}

impl MonitorRect {
    /// Return `true` iff `(x, y)` lies strictly inside `[left, right) x [top, bottom)`.
    pub fn contains(&self, x: i32, y: i32) -> bool {
        x >= self.left && x < self.right && y >= self.top && y < self.bottom
    }
}

/// Metadata describing a single display output.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MonitorInfo {
    pub id: String,
    pub label: String,
    pub is_internal: bool,
    pub rect: MonitorRect,
    pub dpi: u32,
    pub status: DisplayStatus,
}

/// Identifier for an allowlisted target surface.
#[derive(Clone, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct SurfaceId(pub String);

/// Allowlisted surface entry with incarnation tracking and DPI metadata.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AllowedSurface {
    pub id: SurfaceId,
    pub monitor_id: String,
    pub origin_screen: (i32, i32),
    pub width_px: u32,
    pub height_px: u32,
    pub dpi: u32,
    pub window_incarnation: u64,
    pub obscured: bool,
}

/// Coordinates in virtual screen space.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ScreenPoint {
    pub x: i32,
    pub y: i32,
}

/// Coordinates relative to a specific surface origin.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SurfacePoint {
    pub surface_id: SurfaceId,
    pub x: i32,
    pub y: i32,
}

/// Snapshot of known displays and allowlisted surfaces.
#[derive(Clone, Debug, Default)]
pub struct DisplayTopology {
    monitors: BTreeMap<String, MonitorInfo>,
    surfaces: BTreeMap<SurfaceId, AllowedSurface>,
}

impl DisplayTopology {
    /// Construct a topology snapshot from a list of monitor descriptors.
    pub fn new(monitors: Vec<MonitorInfo>) -> Self {
        let mut map = BTreeMap::new();
        for m in monitors {
            map.insert(m.id.clone(), m);
        }
        Self {
            monitors: map,
            surfaces: BTreeMap::new(),
        }
    }

    /// Return all monitors whose status is `Active`.
    pub fn active_monitors(&self) -> Vec<&MonitorInfo> {
        self.monitors
            .values()
            .filter(|m| m.status == DisplayStatus::Active)
            .collect()
    }

    /// Register or replace an allowlisted surface.
    pub fn register_surface(&mut self, surface: AllowedSurface) {
        self.surfaces.insert(surface.id.clone(), surface);
    }

    /// Update the pixel dimensions of a registered surface.
    pub fn update_surface_size(
        &mut self,
        id: &SurfaceId,
        width_px: u32,
        height_px: u32,
    ) -> Result<(), PlatformError> {
        let surface = self
            .surfaces
            .get_mut(id)
            .ok_or_else(|| PlatformError::UnknownSurface(id.0.clone()))?;
        surface.width_px = width_px;
        surface.height_px = height_px;
        Ok(())
    }

    /// Update whether a registered surface is obscured.
    pub fn set_surface_obscured(
        &mut self,
        id: &SurfaceId,
        obscured: bool,
    ) -> Result<(), PlatformError> {
        let surface = self
            .surfaces
            .get_mut(id)
            .ok_or_else(|| PlatformError::UnknownSurface(id.0.clone()))?;
        surface.obscured = obscured;
        Ok(())
    }

    /// Resolve a virtual-screen point to its owning active monitor without clamping.
    pub fn resolve_screen_point(&self, pt: ScreenPoint) -> Result<&MonitorInfo, PlatformError> {
        for monitor in self.monitors.values() {
            if monitor.rect.contains(pt.x, pt.y) {
                if monitor.status != DisplayStatus::Active {
                    return Err(PlatformError::MonitorNotActive {
                        monitor_id: monitor.id.clone(),
                    });
                }
                return Ok(monitor);
            }
        }
        Err(PlatformError::InterMonitorGap { x: pt.x, y: pt.y })
    }

    /// Convert a surface-relative point to virtual screen coordinates with strict checks.
    pub fn surface_to_screen(
        &self,
        surface_id: &SurfaceId,
        expected_incarnation: u64,
        pt: SurfacePoint,
    ) -> Result<ScreenPoint, PlatformError> {
        if &pt.surface_id != surface_id {
            return Err(PlatformError::UnknownSurface(pt.surface_id.0));
        }
        let surface = self.validated_surface(surface_id, expected_incarnation)?;
        let monitor = self.active_monitor_for(surface)?;

        if surface.dpi == 0 {
            return Err(PlatformError::InvalidDpi(surface.dpi));
        }
        if monitor.dpi == 0 {
            return Err(PlatformError::InvalidDpi(monitor.dpi));
        }

        if pt.x < 0
            || pt.y < 0
            || (pt.x as u64) >= (surface.width_px as u64)
            || (pt.y as u64) >= (surface.height_px as u64)
        {
            return Err(PlatformError::OutOfSurfaceBounds { x: pt.x, y: pt.y });
        }

        let dx = scale_coord(pt.x, monitor.dpi, surface.dpi);
        let dy = scale_coord(pt.y, monitor.dpi, surface.dpi);
        let screen_pt = ScreenPoint {
            x: surface.origin_screen.0.saturating_add(dx),
            y: surface.origin_screen.1.saturating_add(dy),
        };

        let resolved = self.resolve_screen_point(screen_pt)?;
        if resolved.id != monitor.id {
            return Err(PlatformError::OutOfSurfaceBounds { x: pt.x, y: pt.y });
        }

        Ok(screen_pt)
    }

    /// Convert a virtual screen point to surface-relative coordinates with strict checks.
    pub fn screen_to_surface(
        &self,
        surface_id: &SurfaceId,
        expected_incarnation: u64,
        pt: ScreenPoint,
    ) -> Result<SurfacePoint, PlatformError> {
        let surface = self.validated_surface(surface_id, expected_incarnation)?;
        let monitor = self.active_monitor_for(surface)?;

        if surface.dpi == 0 {
            return Err(PlatformError::InvalidDpi(surface.dpi));
        }
        if monitor.dpi == 0 {
            return Err(PlatformError::InvalidDpi(monitor.dpi));
        }

        let resolved = self.resolve_screen_point(pt)?;
        if resolved.id != monitor.id {
            return Err(PlatformError::OutOfSurfaceBounds { x: pt.x, y: pt.y });
        }

        let rel_x = pt.x.saturating_sub(surface.origin_screen.0);
        let rel_y = pt.y.saturating_sub(surface.origin_screen.1);
        let sx = scale_coord(rel_x, surface.dpi, monitor.dpi);
        let sy = scale_coord(rel_y, surface.dpi, monitor.dpi);

        if sx < 0
            || sy < 0
            || (sx as u64) >= (surface.width_px as u64)
            || (sy as u64) >= (surface.height_px as u64)
        {
            return Err(PlatformError::OutOfSurfaceBounds { x: sx, y: sy });
        }

        Ok(SurfacePoint {
            surface_id: surface_id.clone(),
            x: sx,
            y: sy,
        })
    }

    fn validated_surface(
        &self,
        surface_id: &SurfaceId,
        expected_incarnation: u64,
    ) -> Result<&AllowedSurface, PlatformError> {
        let surface = self
            .surfaces
            .get(surface_id)
            .ok_or_else(|| PlatformError::UnknownSurface(surface_id.0.clone()))?;
        if surface.window_incarnation != expected_incarnation {
            return Err(PlatformError::RecycledHandle {
                expected: expected_incarnation,
                actual: surface.window_incarnation,
            });
        }
        if surface.obscured {
            return Err(PlatformError::ObscuredTarget);
        }
        Ok(surface)
    }

    fn active_monitor_for(&self, surface: &AllowedSurface) -> Result<&MonitorInfo, PlatformError> {
        let monitor = self.monitors.get(&surface.monitor_id).ok_or_else(|| {
            PlatformError::MonitorNotActive {
                monitor_id: surface.monitor_id.clone(),
            }
        })?;
        if monitor.status != DisplayStatus::Active {
            return Err(PlatformError::MonitorNotActive {
                monitor_id: monitor.id.clone(),
            });
        }
        Ok(monitor)
    }
}

fn scale_coord(value: i32, num_dpi: u32, den_dpi: u32) -> i32 {
    let scaled = (value as i64) * (num_dpi as i64) / (den_dpi as i64);
    scaled.clamp(i32::MIN as i64, i32::MAX as i64) as i32
}

/// Source of display topology snapshots.
pub trait TopologyResolver {
    fn resolve(&self) -> Result<Vec<MonitorInfo>, PlatformError>;
}

/// Deterministic in-memory topology resolver for tests.
#[derive(Clone, Debug, Default)]
pub struct MockTopologyResolver {
    monitors: Vec<MonitorInfo>,
}

impl MockTopologyResolver {
    pub fn new(monitors: Vec<MonitorInfo>) -> Self {
        Self { monitors }
    }
}

impl TopologyResolver for MockTopologyResolver {
    fn resolve(&self) -> Result<Vec<MonitorInfo>, PlatformError> {
        Ok(self.monitors.clone())
    }
}

/// Explicit opt-in to Per-Monitor DPI Awareness V2 for the current process.
#[cfg(all(windows, feature = "windows_live"))]
pub fn enable_per_monitor_dpi_v2() -> Result<(), PlatformError> {
    use windows::Win32::UI::HiDpi::{
        SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
    };
    unsafe {
        SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
            .map_err(|_| PlatformError::BackendUnavailable("set_dpi_awareness_failed"))
    }
}

/// Fail-closed stub when `windows_live` is disabled or not running on Windows.
#[cfg(not(all(windows, feature = "windows_live")))]
pub fn enable_per_monitor_dpi_v2() -> Result<(), PlatformError> {
    Err(PlatformError::BackendUnavailable(
        "windows_live_feature_disabled",
    ))
}

/// Query the live OS display topology using read-only Win32 calls when `win_fixture` or `windows_live` is enabled.
#[cfg(all(windows, any(feature = "win_fixture", feature = "windows_live")))]
pub fn query_live_topology() -> Result<Vec<MonitorInfo>, PlatformError> {
    use std::ffi::c_void;

    #[repr(C)]
    #[derive(Clone, Copy)]
    struct Rect {
        left: i32,
        top: i32,
        right: i32,
        bottom: i32,
    }

    #[repr(C)]
    struct MonitorInfoExW {
        cb_size: u32,
        rc_monitor: Rect,
        rc_work: Rect,
        dw_flags: u32,
        sz_device: [u16; 32],
    }

    type MonitorEnumProc =
        unsafe extern "system" fn(hmonitor: *mut c_void, hdc: *mut c_void, lprc: *mut Rect, dw_data: isize) -> i32;

    #[link(name = "user32")]
    extern "system" {
        fn EnumDisplayMonitors(
            hdc: *mut c_void,
            lprc_clip: *const Rect,
            lpfn_enum: MonitorEnumProc,
            dw_data: isize,
        ) -> i32;
        fn GetMonitorInfoW(hmonitor: *mut c_void, lpmi: *mut MonitorInfoExW) -> i32;
    }

    unsafe extern "system" fn enum_proc(
        hmonitor: *mut c_void,
        _hdc: *mut c_void,
        _lprc: *mut Rect,
        dw_data: isize,
    ) -> i32 {
        let out = &mut *(dw_data as *mut Vec<MonitorInfo>);
        let mut info = MonitorInfoExW {
            cb_size: std::mem::size_of::<MonitorInfoExW>() as u32,
            rc_monitor: Rect {
                left: 0,
                top: 0,
                right: 0,
                bottom: 0,
            },
            rc_work: Rect {
                left: 0,
                top: 0,
                right: 0,
                bottom: 0,
            },
            dw_flags: 0,
            sz_device: [0u16; 32],
        };
        if GetMonitorInfoW(hmonitor, &mut info) != 0 {
            let end = info
                .sz_device
                .iter()
                .position(|&c| c == 0)
                .unwrap_or(info.sz_device.len());
            let id = String::from_utf16_lossy(&info.sz_device[..end]);
            let is_primary = (info.dw_flags & 1) != 0;
            let _work = info.rc_work;

            #[cfg(feature = "windows_live")]
            let dpi = {
                use windows::Win32::Graphics::Gdi::HMONITOR;
                use windows::Win32::UI::HiDpi::{GetDpiForMonitor, MDT_EFFECTIVE_DPI};
                let mut dpi_x: u32 = 96;
                let mut dpi_y: u32 = 96;
                if GetDpiForMonitor(
                    HMONITOR(hmonitor),
                    MDT_EFFECTIVE_DPI,
                    &mut dpi_x,
                    &mut dpi_y,
                )
                .is_ok()
                    && dpi_x > 0
                {
                    dpi_x
                } else {
                    96
                }
            };
            #[cfg(not(feature = "windows_live"))]
            let dpi = 96;

            let label = if is_primary {
                format!("{id} (primary)")
            } else {
                id.clone()
            };

            out.push(MonitorInfo {
                label,
                id,
                is_internal: false,
                rect: MonitorRect {
                    left: info.rc_monitor.left,
                    top: info.rc_monitor.top,
                    right: info.rc_monitor.right,
                    bottom: info.rc_monitor.bottom,
                },
                dpi,
                status: DisplayStatus::Active,
            });
        }
        1
    }

    let mut monitors: Vec<MonitorInfo> = Vec::new();
    let ok = unsafe {
        EnumDisplayMonitors(
            std::ptr::null_mut(),
            std::ptr::null(),
            enum_proc,
            (&mut monitors as *mut Vec<MonitorInfo>) as isize,
        )
    };
    if ok == 0 {
        return Err(PlatformError::BackendUnavailable("enum_display_monitors_failed"));
    }
    Ok(monitors)
}

/// Fail-closed stub when neither `win_fixture` nor `windows_live` is enabled or not running on Windows.
#[cfg(not(all(windows, any(feature = "win_fixture", feature = "windows_live"))))]
pub fn query_live_topology() -> Result<Vec<MonitorInfo>, PlatformError> {
    Err(PlatformError::BackendUnavailable(
        "win_fixture_feature_disabled",
    ))
}
