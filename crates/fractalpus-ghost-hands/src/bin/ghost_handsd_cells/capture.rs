//! Capture paths and PNG output, desktop frames, and per-window dirty-tile tracking.

use std::io;
use std::path::{Component, Path, PathBuf};
#[cfg(all(windows, feature = "windows_live"))]
use std::sync::Arc;
#[cfg(all(windows, feature = "windows_live"))]
use std::time::{Duration, Instant};

#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_ghost_hands::perception::dirty_tiles::DirtyTileIndex;
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_ghost_hands::platform::dxgi_win::count_non_black_rgb_pixels;
use fractalpus_ghost_hands::world_state::virtual_desktop::DesktopCaptureSummary;
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_ghost_hands::world_state::Rect;
use serde_json::{json, Value};

use super::desktops::now_ms;
use super::DaemonState;

pub(super) const CAPTURE_ROOT_ENV: &str = "FRACTALPUS_CAPTURE_ROOT";
pub(super) const CAPTURE_TEST_ROOT_ENV: &str = "FRACTALPUS_GHOST_HANDS_TEST_CAPTURE_ROOT";
#[cfg(all(windows, feature = "windows_live"))]
const LIVE_CAPTURE_IDLE_TTL: Duration = Duration::from_secs(60);

pub(super) fn default_capture_root() -> PathBuf {
    if let Ok(val) = std::env::var(CAPTURE_ROOT_ENV) {
        if !val.trim().is_empty() {
            return PathBuf::from(val);
        }
    }
    if let Ok(val) = std::env::var(CAPTURE_TEST_ROOT_ENV) {
        if !val.trim().is_empty() {
            return PathBuf::from(val);
        }
    }
    std::env::current_dir()
        .unwrap_or_else(|_| PathBuf::from("."))
        .join(".ops")
        .join("captures")
}

#[cfg(any(test, all(windows, feature = "windows_live")))]
fn crc32_ieee(data: &[u8]) -> u32 {
    let mut crc: u32 = 0xFFFF_FFFF;
    for &b in data {
        crc ^= u32::from(b);
        for _ in 0..8 {
            if (crc & 1) != 0 {
                crc = (crc >> 1) ^ 0xEDB8_8320;
            } else {
                crc >>= 1;
            }
        }
    }
    !crc
}

#[cfg(any(test, all(windows, feature = "windows_live")))]
fn adler32(data: &[u8]) -> u32 {
    let mut s1: u32 = 1;
    let mut s2: u32 = 0;
    for &b in data {
        s1 = (s1 + u32::from(b)) % 65521;
        s2 = (s2 + s1) % 65521;
    }
    (s2 << 16) | s1
}

#[cfg(any(test, all(windows, feature = "windows_live")))]
fn write_png_chunk(out: &mut Vec<u8>, chunk_type: &[u8; 4], data: &[u8]) {
    out.extend_from_slice(&(data.len() as u32).to_be_bytes());
    out.extend_from_slice(chunk_type);
    out.extend_from_slice(data);
    let mut crc_input = Vec::with_capacity(4 + data.len());
    crc_input.extend_from_slice(chunk_type);
    crc_input.extend_from_slice(data);
    out.extend_from_slice(&crc32_ieee(&crc_input).to_be_bytes());
}

#[cfg(any(test, all(windows, feature = "windows_live")))]
pub(super) fn write_bgra_png(
    path: &Path,
    width: u32,
    height: u32,
    bgra: &[u8],
) -> Result<(), String> {
    let row_bytes = (width as usize)
        .checked_mul(4)
        .ok_or_else(|| "capture_png_overflow".to_string())?;
    let expected = row_bytes
        .checked_mul(height as usize)
        .ok_or_else(|| "capture_png_overflow".to_string())?;
    if bgra.len() < expected || width == 0 || height == 0 {
        return Err("capture_png_invalid_buffer".to_string());
    }
    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            std::fs::create_dir_all(parent).map_err(|e| format!("capture_png_mkdir_failed:{e}"))?;
        }
    }

    // Raw PNG scanlines: 1 filter byte (0) + width * 4 RGBA bytes per row.
    let stride = 1 + row_bytes;
    let mut raw = Vec::with_capacity(stride * (height as usize));
    for y in 0..(height as usize) {
        raw.push(0u8); // Filter type: None
        let row_start = y * row_bytes;
        for x in 0..(width as usize) {
            let idx = row_start + x * 4;
            let b = bgra[idx];
            let g = bgra[idx + 1];
            let r = bgra[idx + 2];
            let a = bgra[idx + 3];
            raw.push(r);
            raw.push(g);
            raw.push(b);
            raw.push(a);
        }
    }

    // Valid zlib stream using uncompressed (stored) DEFLATE blocks.
    let mut zlib = Vec::with_capacity(raw.len() + 6 + (raw.len() / 65535 + 1) * 5);
    zlib.push(0x78); // CMF: deflate, 32K window
    zlib.push(0x01); // FLG: no preset dict, fastest
    let mut offset = 0usize;
    let max_block = 65535usize;
    while offset < raw.len() {
        let end = (offset + max_block).min(raw.len());
        let is_last = end == raw.len();
        let len = (end - offset) as u16;
        let nlen = !len;
        zlib.push(u8::from(is_last));
        zlib.extend_from_slice(&len.to_le_bytes());
        zlib.extend_from_slice(&nlen.to_le_bytes());
        zlib.extend_from_slice(&raw[offset..end]);
        offset = end;
    }
    zlib.extend_from_slice(&adler32(&raw).to_be_bytes());

    let mut png = Vec::with_capacity(zlib.len() + 64);
    png.extend_from_slice(&[0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A]);
    let mut ihdr = Vec::with_capacity(13);
    ihdr.extend_from_slice(&width.to_be_bytes());
    ihdr.extend_from_slice(&height.to_be_bytes());
    ihdr.push(8); // bit depth
    ihdr.push(6); // color type: RGBA
    ihdr.push(0); // compression
    ihdr.push(0); // filter
    ihdr.push(0); // interlace
    write_png_chunk(&mut png, b"IHDR", &ihdr);
    write_png_chunk(&mut png, b"IDAT", &zlib);
    write_png_chunk(&mut png, b"IEND", &[]);

    std::fs::write(path, &png).map_err(|e| format!("capture_png_write_failed:{e}"))
}

fn is_reparse_or_symlink(path: &Path) -> Result<bool, String> {
    let meta = match std::fs::symlink_metadata(path) {
        Ok(m) => m,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(e) => return Err(format!("capture_path_metadata_failed:{e}")),
    };
    if meta.file_type().is_symlink() {
        return Ok(true);
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0400;
        if (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
            return Ok(true);
        }
    }
    Ok(false)
}

fn normalize_path_for_prefix(path: &Path) -> String {
    let s = path.to_string_lossy().replace('\\', "/");
    let stripped = s.strip_prefix("//?/").unwrap_or(&s);
    if cfg!(windows) {
        stripped.to_ascii_lowercase()
    } else {
        stripped.to_string()
    }
}

fn path_is_within_root(candidate: &Path, root: &Path) -> bool {
    let cand = normalize_path_for_prefix(candidate);
    let root_s = normalize_path_for_prefix(root);
    let root_trimmed = root_s.trim_end_matches('/');
    if cand == root_trimmed {
        return true;
    }
    let prefix = format!("{root_trimmed}/");
    cand.starts_with(&prefix)
}

pub(super) fn validate_capture_output_png_path(raw: &str) -> Result<PathBuf, String> {
    if raw.trim().is_empty() || raw.contains('\0') {
        return Err("capture_path_outside_allowed_root:empty_or_nul".to_string());
    }
    if raw.starts_with(r"\\") || raw.starts_with("//") {
        return Err("capture_path_outside_allowed_root:unc_blocked".to_string());
    }
    let candidate = Path::new(raw);
    for comp in candidate.components() {
        if matches!(comp, Component::ParentDir) {
            return Err("capture_path_traversal_blocked".to_string());
        }
    }

    let allowed_root_path = default_capture_root();
    let canonical_root = std::fs::canonicalize(&allowed_root_path).unwrap_or(allowed_root_path);

    let full_candidate = if candidate.is_absolute() {
        candidate.to_path_buf()
    } else {
        return Err("capture_path_outside_allowed_root:relative_blocked".to_string());
    };

    if fractalpus_ghost_hands::tier_contract::is_inside_git_repo_or_worktree(&full_candidate) {
        return Err("privacy_violation:inside_git_repo_or_worktree".to_string());
    }

    // Walk existing ancestors up to (and checking) the target for symlinks/reparse points.
    let mut existing_ancestor = full_candidate.clone();
    let mut missing_suffix: Vec<std::ffi::OsString> = Vec::new();
    while !existing_ancestor.exists() && !is_reparse_or_symlink(&existing_ancestor)? {
        if let Some(name) = existing_ancestor.file_name() {
            missing_suffix.push(name.to_os_string());
        }
        if !existing_ancestor.pop() {
            return Err("capture_path_outside_allowed_root:no_existing_ancestor".to_string());
        }
    }

    let mut check = existing_ancestor.clone();
    loop {
        if is_reparse_or_symlink(&check)? {
            return Err("capture_path_symlink_blocked".to_string());
        }
        if !path_is_within_root(&check, &canonical_root) {
            break;
        }
        if !check.pop() {
            break;
        }
    }

    let canonical_ancestor = std::fs::canonicalize(&existing_ancestor)
        .map_err(|e| format!("capture_path_outside_allowed_root:{e}"))?;
    let mut resolved = canonical_ancestor;
    for part in missing_suffix.into_iter().rev() {
        resolved.push(part);
    }

    if fractalpus_ghost_hands::tier_contract::is_inside_git_repo_or_worktree(&resolved) {
        return Err("privacy_violation:inside_git_repo_or_worktree".to_string());
    }
    if !path_is_within_root(&resolved, &canonical_root) {
        return Err("capture_path_outside_allowed_root".to_string());
    }
    Ok(resolved)
}

/// Per-HWND live capture and dirty-tile diffing cache (windows_live only).
#[cfg(all(windows, feature = "windows_live"))]
pub(super) struct LiveCaptureEntry {
    source: fractalpus_ghost_hands::platform::WinDxgiDuplicationSource,
    tile_index: DirtyTileIndex,
    last_used: Instant,
}

// SAFETY: `LiveCaptureEntry` is stored strictly inside `Mutex<HashMap<u64, LiveCaptureEntry>>`
// so all access is serialized. `HWND` is process-global and D3D11/DXGI interfaces used here
// are free-threaded when externally synchronized.
#[cfg(all(windows, feature = "windows_live"))]
unsafe impl Send for LiveCaptureEntry {}

/// Captured frame summary returned by `capture_frame`.
pub(super) struct CaptureFrameSummary {
    pub(super) hwnd: u64,
    pub(super) width: u32,
    pub(super) height: u32,
    pub(super) seq: u64,
    pub(super) pixel_hash: u64,
    pub(super) backend: &'static str,
    pub(super) dirty_rect_count: usize,
}

/// Dirty-tile summary returned by `dirty_tiles`.
pub(super) struct DirtyTilesSummary {
    pub(super) hwnd: u64,
    pub(super) generation: u64,
    pub(super) total_tiles: usize,
    pub(super) dirty_tiles: Vec<[u32; 2]>,
    pub(super) skipped_tiles: usize,
}

impl DaemonState {
    #[cfg(all(windows, feature = "windows_live"))]
    pub(super) fn evict_stale_live_captures(&self) {
        use windows::Win32::Foundation::HWND;
        use windows::Win32::UI::WindowsAndMessaging::IsWindow;
        let mut captures = self.live_captures.lock().unwrap_or_else(|p| p.into_inner());
        captures.retain(|&hwnd_u64, entry| {
            let hwnd = HWND(hwnd_u64 as usize as *mut core::ffi::c_void);
            let alive = unsafe { IsWindow(hwnd).as_bool() };
            alive && entry.last_used.elapsed() <= LIVE_CAPTURE_IDLE_TTL
        });
    }

    #[cfg(all(windows, feature = "windows_live"))]
    pub(super) fn clear_live_captures(&self) {
        let mut captures = self.live_captures.lock().unwrap_or_else(|p| p.into_inner());
        captures.clear();
    }

    pub(super) fn desktop_capture_inner(
        &self,
        desktop_name: &str,
        hwnd: u64,
        output_png_path: Option<&str>,
    ) -> Result<Value, String> {
        if desktop_name.trim().is_empty() || hwnd == 0 {
            return Err("bad_args".to_string());
        }
        let validated_png_path = match output_png_path {
            Some(raw) => Some(validate_capture_output_png_path(raw)?),
            None => None,
        };

        #[cfg(all(windows, feature = "windows_live"))]
        let live_arc = {
            let guard = self
                .managed_desktops
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            let entry = guard
                .get(desktop_name)
                .ok_or_else(|| "desktop_not_found".to_string())?;
            if entry.is_expired(now_ms()) {
                return Err("desktop_lease_expired".to_string());
            }
            if entry.dry_run {
                let summary = DesktopCaptureSummary {
                    hwnd,
                    width: 0,
                    height: 0,
                    pixel_hash: "0x0000000000000000".to_string(),
                    byte_len: 0,
                    backend: "dry_run".to_string(),
                    non_zero_pixels: 0,
                };
                let mut val =
                    serde_json::to_value(&summary).map_err(|e| format!("serialize_failed:{e}"))?;
                if let Some(obj) = val.as_object_mut() {
                    obj.insert("non_black_rgb_pixels".to_string(), json!(0));
                    if let Some(ref p) = validated_png_path {
                        obj.insert(
                            "output_png_path".to_string(),
                            json!(p.to_string_lossy().into_owned()),
                        );
                    }
                }
                return Ok(val);
            }
            let live = entry
                .live
                .as_ref()
                .ok_or_else(|| "desktop_state_corrupt".to_string())?;
            Arc::clone(live)
        };

        #[cfg(all(windows, feature = "windows_live"))]
        {
            let (summary, bgra) = live_arc
                .desktop
                .capture_window_bgra(hwnd)
                .map_err(|e| format!("desktop_capture_failed:{e}"))?;
            let non_black_rgb = count_non_black_rgb_pixels(&bgra);
            if non_black_rgb == 0 {
                return Err("opaque_black_capture_frame".to_string());
            }
            let mut val =
                serde_json::to_value(&summary).map_err(|e| format!("serialize_failed:{e}"))?;
            if let Some(obj) = val.as_object_mut() {
                obj.insert("non_black_rgb_pixels".to_string(), json!(non_black_rgb));
                if let Some(ref p) = validated_png_path {
                    write_bgra_png(p, summary.width, summary.height, &bgra)?;
                    obj.insert(
                        "output_png_path".to_string(),
                        json!(p.to_string_lossy().into_owned()),
                    );
                }
            }
            Ok(val)
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            let guard = self
                .managed_desktops
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            let entry = guard
                .get(desktop_name)
                .ok_or_else(|| "desktop_not_found".to_string())?;
            if entry.is_expired(now_ms()) {
                return Err("desktop_lease_expired".to_string());
            }
            if entry.dry_run {
                let summary = DesktopCaptureSummary {
                    hwnd,
                    width: 0,
                    height: 0,
                    pixel_hash: "0x0000000000000000".to_string(),
                    byte_len: 0,
                    backend: "dry_run".to_string(),
                    non_zero_pixels: 0,
                };
                let mut val =
                    serde_json::to_value(&summary).map_err(|e| format!("serialize_failed:{e}"))?;
                if let Some(obj) = val.as_object_mut() {
                    obj.insert("non_black_rgb_pixels".to_string(), json!(0));
                    if let Some(ref p) = validated_png_path {
                        obj.insert(
                            "output_png_path".to_string(),
                            json!(p.to_string_lossy().into_owned()),
                        );
                    }
                }
                return Ok(val);
            }
            Err("windows_live_not_enabled".to_string())
        }
    }

    pub(super) fn capture_frame_live(&self, hwnd: u64) -> Result<CaptureFrameSummary, String> {
        if self.dry_run {
            return Err("capture_unavailable_dry_run".to_string());
        }
        if hwnd == 0 {
            return Err("invalid_hwnd".to_string());
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            use fractalpus_ghost_hands::platform::WinDxgiDuplicationSource;

            self.evict_stale_live_captures();
            let tile_size = {
                let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
                guard.world.tile_size()
            };
            let mut captures = self.live_captures.lock().unwrap_or_else(|p| p.into_inner());
            let entry = match captures.get_mut(&hwnd) {
                Some(e) => {
                    e.last_used = Instant::now();
                    e
                }
                None => {
                    let source = WinDxgiDuplicationSource::new_for_hwnd(
                        format!("hwnd:{hwnd}"),
                        hwnd as isize,
                        1,
                    )
                    .map_err(|_| "invalid_hwnd".to_string())?;
                    let tile_index = DirtyTileIndex::new(tile_size)
                        .map_err(|e| format!("dirty_tile_init_failed:{e:?}"))?;
                    captures.insert(
                        hwnd,
                        LiveCaptureEntry {
                            source,
                            tile_index,
                            last_used: Instant::now(),
                        },
                    );
                    captures.get_mut(&hwnd).expect("inserted capture entry")
                }
            };
            let obs = match entry.source.observe_dirty_tiles_in_ram(tile_size) {
                Ok(obs) => obs,
                Err(e) => {
                    captures.remove(&hwnd);
                    return Err(format!("capture_failed:{e}"));
                }
            };
            let backend = obs.backend.as_str();
            let dirty_rect_count = obs.dirty_rects.len();
            let width = obs.width;
            let height = obs.height;
            let seq = obs.seq;
            let mut pixel_hash: u64 = 0xcbf29ce484222325;
            for v in [
                width as u64,
                height as u64,
                seq,
                obs.dirty_tile_count as u64,
                obs.move_rect_count as u64,
                u64::from(obs.changed),
            ] {
                pixel_hash ^= v;
                pixel_hash = pixel_hash.wrapping_mul(0x100000001b3);
            }
            drop(captures);

            let mut guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
            if dirty_rect_count > 0 {
                guard.world.mark_dirty_rect(Rect {
                    x: 0,
                    y: 0,
                    width,
                    height,
                });
                guard.refresh_checksum();
            }
            drop(guard);

            Ok(CaptureFrameSummary {
                hwnd,
                width,
                height,
                seq,
                pixel_hash,
                backend,
                dirty_rect_count,
            })
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }

    pub(super) fn dirty_tiles_live(&self, hwnd: u64) -> Result<DirtyTilesSummary, String> {
        if self.dry_run {
            return Err("dirty_tiles_unavailable_dry_run".to_string());
        }
        if hwnd == 0 {
            return Err("invalid_hwnd".to_string());
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            use fractalpus_ghost_hands::perception::snapshot::{SurfaceSnapshot, Transform2D};
            use fractalpus_ghost_hands::platform::WinDxgiDuplicationSource;

            self.evict_stale_live_captures();
            let tile_size = {
                let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
                guard.world.tile_size()
            };
            let mut captures = self.live_captures.lock().unwrap_or_else(|p| p.into_inner());
            let entry = match captures.get_mut(&hwnd) {
                Some(e) => {
                    e.last_used = Instant::now();
                    e
                }
                None => {
                    let source = WinDxgiDuplicationSource::new_for_hwnd(
                        format!("hwnd:{hwnd}"),
                        hwnd as isize,
                        1,
                    )
                    .map_err(|_| "invalid_hwnd".to_string())?;
                    let tile_index = DirtyTileIndex::new(tile_size)
                        .map_err(|e| format!("dirty_tile_init_failed:{e:?}"))?;
                    captures.insert(
                        hwnd,
                        LiveCaptureEntry {
                            source,
                            tile_index,
                            last_used: Instant::now(),
                        },
                    );
                    captures.get_mut(&hwnd).expect("inserted capture entry")
                }
            };
            let pf = match entry.source.capture_pixels() {
                Ok(pf) => pf,
                Err(e) => {
                    captures.remove(&hwnd);
                    return Err(format!("capture_failed:{e}"));
                }
            };
            let snapshot = SurfaceSnapshot {
                session_id: 1,
                permitted_scope: format!("window:{hwnd}"),
                display_topology_gen: 1,
                window_lifetime_id: 1,
                surface_revision: pf.frame.seq,
                transform: Transform2D {
                    origin_x: 0,
                    origin_y: 0,
                    scale_dpi: 1000,
                    rotation_quarter_turns: 0,
                },
                binding_id: hwnd,
                record_revision: pf.frame.seq,
                captured_at_us: 0,
                freshness_ttl_us: u64::MAX,
                move_rects: Vec::new(),
                dirty_rects: Vec::new(),
                width: pf.frame.width,
                height: pf.frame.height,
                pixels_rgba: pf.bgra_pixels,
                invalidation_causes: Vec::new(),
            };
            let summary = entry
                .tile_index
                .index_snapshot(&snapshot)
                .map_err(|e| format!("dirty_tile_index_failed:{e:?}"))?;
            let dirty_tiles = summary.dirty_tiles.iter().map(|c| [c.col, c.row]).collect();
            let generation = summary.generation;
            let total_tiles = summary.total_tiles;
            let skipped_tiles = summary.skipped_tiles;
            drop(captures);

            Ok(DirtyTilesSummary {
                hwnd,
                generation,
                total_tiles,
                dirty_tiles,
                skipped_tiles,
            })
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }

    #[allow(dead_code)]
    pub(super) fn wait_for_visual_change_live(
        &self,
        hwnd: u64,
        timeout_ms: u64,
    ) -> Result<bool, String> {
        if self.dry_run {
            return Err("capture_unavailable_dry_run".to_string());
        }
        if hwnd == 0 {
            return Err("invalid_hwnd".to_string());
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            use fractalpus_ghost_hands::platform::WinDxgiDuplicationSource;

            self.evict_stale_live_captures();
            let tile_size = {
                let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
                guard.world.tile_size()
            };
            let deadline = Instant::now() + Duration::from_millis(timeout_ms);
            loop {
                let obs = {
                    let mut captures = self
                        .live_captures
                        .lock()
                        .unwrap_or_else(|p| p.into_inner());
                    let entry = match captures.get_mut(&hwnd) {
                        Some(e) => {
                            e.last_used = Instant::now();
                            e
                        }
                        None => {
                            let source = WinDxgiDuplicationSource::new_for_hwnd(
                                format!("hwnd:{hwnd}"),
                                hwnd as isize,
                                1,
                            )
                            .map_err(|_| "invalid_hwnd".to_string())?;
                            let tile_index = DirtyTileIndex::new(tile_size)
                                .map_err(|e| format!("dirty_tile_init_failed:{e:?}"))?;
                            captures.insert(
                                hwnd,
                                LiveCaptureEntry {
                                    source,
                                    tile_index,
                                    last_used: Instant::now(),
                                },
                            );
                            captures.get_mut(&hwnd).expect("inserted capture entry")
                        }
                    };
                    match entry.source.observe_dirty_tiles_in_ram(tile_size) {
                        Ok(obs) => obs,
                        Err(e) => {
                            captures.remove(&hwnd);
                            return Err(format!("capture_failed:{e}"));
                        }
                    }
                };
                if obs.changed || obs.dirty_tile_count > 0 || !obs.dirty_rects.is_empty() {
                    return Ok(true);
                }
                if Instant::now() >= deadline {
                    return Ok(false);
                }
                std::thread::yield_now();
            }
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            let _ = timeout_ms;
            Err("windows_live_not_enabled".to_string())
        }
    }

    #[allow(dead_code)]
    pub(super) fn wait_for_region_settle_live(
        &self,
        hwnd: u64,
        quiet_ms: u64,
        timeout_ms: u64,
    ) -> Result<bool, String> {
        if self.dry_run {
            return Err("capture_unavailable_dry_run".to_string());
        }
        if hwnd == 0 {
            return Err("invalid_hwnd".to_string());
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            use fractalpus_ghost_hands::platform::WinDxgiDuplicationSource;

            self.evict_stale_live_captures();
            let tile_size = {
                let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
                guard.world.tile_size()
            };
            let deadline = Instant::now() + Duration::from_millis(timeout_ms);
            let quiet_duration = Duration::from_millis(quiet_ms);
            let mut last_change = Instant::now();
            loop {
                let obs = {
                    let mut captures = self
                        .live_captures
                        .lock()
                        .unwrap_or_else(|p| p.into_inner());
                    let entry = match captures.get_mut(&hwnd) {
                        Some(e) => {
                            e.last_used = Instant::now();
                            e
                        }
                        None => {
                            let source = WinDxgiDuplicationSource::new_for_hwnd(
                                format!("hwnd:{hwnd}"),
                                hwnd as isize,
                                1,
                            )
                            .map_err(|_| "invalid_hwnd".to_string())?;
                            let tile_index = DirtyTileIndex::new(tile_size)
                                .map_err(|e| format!("dirty_tile_init_failed:{e:?}"))?;
                            captures.insert(
                                hwnd,
                                LiveCaptureEntry {
                                    source,
                                    tile_index,
                                    last_used: Instant::now(),
                                },
                            );
                            captures.get_mut(&hwnd).expect("inserted capture entry")
                        }
                    };
                    match entry.source.observe_dirty_tiles_in_ram(tile_size) {
                        Ok(obs) => obs,
                        Err(e) => {
                            captures.remove(&hwnd);
                            return Err(format!("capture_failed:{e}"));
                        }
                    }
                };
                if obs.changed || obs.dirty_tile_count > 0 || !obs.dirty_rects.is_empty() {
                    last_change = Instant::now();
                } else if last_change.elapsed() >= quiet_duration {
                    return Ok(true);
                }
                if Instant::now() >= deadline {
                    return Ok(false);
                }
                std::thread::yield_now();
            }
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            let _ = (quiet_ms, timeout_ms);
            Err("windows_live_not_enabled".to_string())
        }
    }
}
