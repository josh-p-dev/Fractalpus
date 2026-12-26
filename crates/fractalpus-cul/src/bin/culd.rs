//! Persistent resident daemon (`culd`) wrapping `WorldState` and
//! `MultiSurfaceArbiter` over low-latency TCP loopback IPC (`127.0.0.1:<port>`)
//! and optional Windows Named Pipe JSON-lines IPC (`\\.\pipe\<name>`).
//!
//! Supports both the lightweight plain-text wire protocol:
//! - `PING`     -> `PONG`
//! - `STATUS`   -> `OK rev=<u64> surfaces=<usize> disjoint_ops=<u64> object_ops=<u64> requests=<u64>`
//! - `SNAPSHOT` -> `OK rev=<u64> tile_size=<u32> dirty=<usize> surfaces=<usize>`
//! - `UPSERT_SURFACE <id> <x> <y> <w> <h> <visible>` -> `OK rev=<u64> gen=<u64> checksum=<u64>`
//! - `DELTA <since_rev>` -> `OK rev=<u64> base=<u64> dirty=<usize> surfaces=<usize> last_id=<u64> last_x=<i32> last_y=<i32> checksum=<u64> updated=<u64>`
//! - `ROUTER_STATUS` -> `OK policy=deny post_message_ops=<u64> uia_invoke_ops=<u64> bm_click_ops=<u64> wm_char_ops=<u64> last_surface=<u64>`
//! - `ROUTE_ACTION <surface_id> <action> [opt_in]` -> `OK channel=<post_message_w|uia_invoke_pattern> surface=<u64> action=<action> fallback=<0|1>`
//! - `POST_MESSAGE <surface_id> <BM_CLICK|WM_CHAR> [arg]` -> `OK channel=post_message_w surface=<u64> msg=<msg> code=<code> [char_code=<u32>] fallback=0`
//! - `SHUTDOWN` -> `OK BYE` (triggers clean server loop exit)
//!
//! And the versioned JSON-lines protocol (`culd-ipc` v1), auto-detected per line
//! whenever the trimmed line starts with `{`:
//! - Request:  `{"v":1,"id":"...","op":"...","params":{...}}`
//! - Response: `{"v":1,"id":"...","ok":true,"result":{...}}`
//!   or        `{"v":1,"id":"...","ok":false,"error":"..."}`

use std::collections::HashMap;
use std::io::{self, BufRead, BufReader, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Barrier, Condvar, Mutex, RwLock};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

use fractalpus_cul::perception::dirty_tiles::DirtyTileIndex;
use fractalpus_cul::platform::input_boundary::{
    encode_utf16_units, interpolate_drag_points, parse_vk_name, MouseButton, UniversalInputAction,
};
use fractalpus_cul::platform::window_message::{
    encode_action, pack_client_coords, pack_key_lparam, EncodedWindowMessage, WindowMessageAction,
    MK_LBUTTON, MK_MBUTTON, MK_RBUTTON, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP,
    WM_MOUSEHWHEEL, WM_MOUSEWHEEL, WM_RBUTTONDOWN, WM_RBUTTONUP,
};
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_cul::platform::dxgi_win::count_non_black_rgb_pixels;
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_cul::platform::input_win::{WinInputAction, WinInputLease, WinSendInputAdapter};
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_cul::platform::interrupt_win::{WinHumanInterruptSource, WinInterruptConfig};
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_cul::platform::uia_win::{run_uia_op_bounded, WinUiaBackend};
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_cul::platform::virtual_desktop_win::{
    deliver_key_chord_to_hwnd, enum_active_desktop_windows_with_allowed_pids,
    probe_desktop_matrix_capabilities, unavailable_watchable_info, ForegroundCopilotController,
    SpawnedDesktopProcess, WatchableVirtualDesktopManager, WinVirtualDesktop,
};
use fractalpus_cul::seat::multi_surface::MultiSurfaceArbiter;
use fractalpus_cul::world_state::virtual_desktop::{
    format_isolated_desktop_name, DesktopCaptureSummary, DesktopLeasePolicy,
    DesktopMatrixCapabilities, DesktopTier, DesktopWindowInfo, ScreenBounds,
    UiaElementSummary, WatchableDesktopInfo, DEFAULT_WAIT_FOR_WINDOW_MS,
};
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_cul::world_state::virtual_desktop::SpawnAppSpec;
use fractalpus_cul::world_state::{
    AtomicKillSwitch, KillSwitch, Rect, StaticAllowlist, SurfaceAllowlist, SurfaceId, WorldState,
};
use fractalpus_cul::{
    ActionChannelBackend, ActionChannelKind, ActionChannelRouter, ForegroundStealPolicy,
    RouteRequest,
};

const IPC_VERSION: u64 = 1;
const DEFAULT_BIND: &str = "127.0.0.1:0";
const DEFAULT_BENCH_ITERS: usize = 10_000;
const DEFAULT_TILE_SIZE: u32 = 64;
const BM_CLICK: u32 = 0x00F5;
const WM_CHAR: u32 = 0x0102;
const WM_MOUSEMOVE: u32 = 0x0200;
const WATCH_SHORTCUT_FORWARD: &str = "Win+Ctrl+Right";
const WATCH_SHORTCUT_BACK: &str = "Win+Ctrl+Left";
const DEFAULT_DRAG_STEPS: u16 = 10;
const DEFAULT_UIA_TIMEOUT_MS: u64 = 1_500;
const DEFAULT_CAPTURE_ROOT: &str = "D:/Fractalpus-ops";
const CAPTURE_TEST_ROOT_ENV: &str = "FRACTALPUS_CUL_TEST_CAPTURE_ROOT";
#[cfg(all(windows, feature = "windows_live"))]
const LIVE_CAPTURE_IDLE_TTL: Duration = Duration::from_secs(60);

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
fn write_bgra_png(path: &Path, width: u32, height: u32, bgra: &[u8]) -> Result<(), String> {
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
            std::fs::create_dir_all(parent)
                .map_err(|e| format!("capture_png_mkdir_failed:{e}"))?;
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

fn validate_capture_output_png_path(raw: &str) -> Result<PathBuf, String> {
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

    let allowed_root_raw = std::env::var(CAPTURE_TEST_ROOT_ENV)
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| DEFAULT_CAPTURE_ROOT.to_string());
    let allowed_root_path = PathBuf::from(&allowed_root_raw);
    let canonical_root = std::fs::canonicalize(&allowed_root_path).unwrap_or(allowed_root_path);

    let full_candidate = if candidate.is_absolute() {
        candidate.to_path_buf()
    } else {
        return Err("capture_path_outside_allowed_root:relative_blocked".to_string());
    };

    if fractalpus_cul::tier_contract::is_inside_git_repo_or_worktree(&full_candidate) {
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

    if fractalpus_cul::tier_contract::is_inside_git_repo_or_worktree(&resolved) {
        return Err("privacy_violation:inside_git_repo_or_worktree".to_string());
    }
    if !path_is_within_root(&resolved, &canonical_root) {
        return Err("capture_path_outside_allowed_root".to_string());
    }
    Ok(resolved)
}

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

#[cfg(all(windows, feature = "windows_live"))]
struct LiveDesktopInner {
    desktop: WinVirtualDesktop,
    processes: Mutex<Vec<SpawnedDesktopProcess>>,
}

// SAFETY: `LiveDesktopInner` is shared via `Arc<LiveDesktopInner>` so callers can drop the
// global `managed_desktops` mutex before running blocking Win32/COM/UIA operations.
// `processes` is guarded by its own `Mutex`, and `HDESK`, process, and Job Object handles are
// process-global Win32 kernel objects safe to access across threads when synchronized.
#[cfg(all(windows, feature = "windows_live"))]
unsafe impl Send for LiveDesktopInner {}
#[cfg(all(windows, feature = "windows_live"))]
unsafe impl Sync for LiveDesktopInner {}

struct DryRunDesktopState {
    next_pid: u32,
    next_hwnd: u64,
    pids: Vec<u32>,
    windows: Vec<DesktopWindowInfo>,
}

struct ManagedDesktopEntry {
    #[allow(dead_code)]
    desktop_name: String,
    #[allow(dead_code)]
    lease_id: String,
    #[allow(dead_code)]
    reason: String,
    #[allow(dead_code)]
    ttl_ms: u64,
    expires_at_ms: u64,
    dry_run: bool,
    #[cfg(all(windows, feature = "windows_live"))]
    live: Option<Arc<LiveDesktopInner>>,
    dry_state: Option<DryRunDesktopState>,
}

impl ManagedDesktopEntry {
    fn is_expired(&self, now: u64) -> bool {
        now >= self.expires_at_ms
    }

    fn terminate_all_processes(&mut self) -> Vec<u32> {
        let mut terminated = Vec::new();
        #[cfg(all(windows, feature = "windows_live"))]
        if let Some(ref live) = self.live {
            let mut procs = live.processes.lock().unwrap_or_else(|p| p.into_inner());
            for mut proc in procs.drain(..) {
                let pid = proc.pid();
                let _ = proc.terminate();
                terminated.push(pid);
            }
        }
        if let Some(ref mut dry) = self.dry_state {
            terminated.extend(dry.pids.drain(..));
            dry.windows.clear();
        }
        terminated
    }
}

impl Drop for ManagedDesktopEntry {
    fn drop(&mut self) {
        let _ = self.terminate_all_processes();
    }
}

fn encode_universal_to_window_messages(action: &UniversalInputAction) -> Vec<EncodedWindowMessage> {
    match action {
        UniversalInputAction::Move { client_x, client_y } => vec![EncodedWindowMessage {
            msg: WM_MOUSEMOVE,
            wparam: 0,
            lparam: pack_client_coords(*client_x, *client_y),
        }],
        UniversalInputAction::LeftClick { client_x, client_y } => {
            encode_action(&WindowMessageAction::Click {
                x: *client_x,
                y: *client_y,
            })
        }
        UniversalInputAction::RightClick { client_x, client_y } => {
            encode_action(&WindowMessageAction::RightClick {
                x: *client_x,
                y: *client_y,
            })
        }
        UniversalInputAction::MiddleClick { client_x, client_y } => {
            encode_action(&WindowMessageAction::MiddleClick {
                x: *client_x,
                y: *client_y,
            })
        }
        UniversalInputAction::DoubleClick { client_x, client_y } => {
            encode_action(&WindowMessageAction::DoubleClick {
                x: *client_x,
                y: *client_y,
            })
        }
        UniversalInputAction::Drag {
            from_x,
            from_y,
            to_x,
            to_y,
            steps,
        } => {
            let points = interpolate_drag_points(*from_x, *from_y, *to_x, *to_y, *steps);
            let mut msgs = Vec::with_capacity(points.len() + 2);
            msgs.push(EncodedWindowMessage {
                msg: WM_MOUSEMOVE,
                wparam: 0,
                lparam: pack_client_coords(*from_x, *from_y),
            });
            msgs.push(EncodedWindowMessage {
                msg: WM_LBUTTONDOWN,
                wparam: MK_LBUTTON,
                lparam: pack_client_coords(*from_x, *from_y),
            });
            for &(px, py) in points.iter().skip(1) {
                msgs.push(EncodedWindowMessage {
                    msg: WM_MOUSEMOVE,
                    wparam: MK_LBUTTON,
                    lparam: pack_client_coords(px, py),
                });
            }
            msgs.push(EncodedWindowMessage {
                msg: WM_LBUTTONUP,
                wparam: 0,
                lparam: pack_client_coords(*to_x, *to_y),
            });
            msgs
        }
        UniversalInputAction::WheelScroll {
            client_x,
            client_y,
            delta_x,
            delta_y,
        } => {
            let mut msgs = Vec::with_capacity(2);
            let lparam = pack_client_coords(*client_x, *client_y);
            if *delta_y != 0 {
                let d = (*delta_y).clamp(i16::MIN as i32, i16::MAX as i32) as i16;
                msgs.push(EncodedWindowMessage {
                    msg: WM_MOUSEWHEEL,
                    wparam: (d as u16 as usize) << 16,
                    lparam,
                });
            }
            if *delta_x != 0 {
                let d = (*delta_x).clamp(i16::MIN as i32, i16::MAX as i32) as i16;
                msgs.push(EncodedWindowMessage {
                    msg: WM_MOUSEHWHEEL,
                    wparam: (d as u16 as usize) << 16,
                    lparam,
                });
            }
            msgs
        }
        UniversalInputAction::KeyPress { vk } => encode_action(&WindowMessageAction::Key {
            vk: *vk,
            scan_code: 0,
            extended: false,
        }),
        UniversalInputAction::KeyDown { vk } => encode_action(&WindowMessageAction::KeyDown {
            vk: *vk,
            scan_code: 0,
            extended: false,
        }),
        UniversalInputAction::KeyUp { vk } => encode_action(&WindowMessageAction::KeyUp {
            vk: *vk,
            scan_code: 0,
            extended: false,
        }),
        UniversalInputAction::MouseDown {
            button,
            client_x,
            client_y,
        } => {
            let (msg, wparam) = match button {
                MouseButton::Left => (WM_LBUTTONDOWN, MK_LBUTTON),
                MouseButton::Right => (WM_RBUTTONDOWN, MK_RBUTTON),
                MouseButton::Middle => (WM_MBUTTONDOWN, MK_MBUTTON),
            };
            vec![EncodedWindowMessage {
                msg,
                wparam,
                lparam: pack_client_coords(*client_x, *client_y),
            }]
        }
        UniversalInputAction::MouseUp {
            button,
            client_x,
            client_y,
        } => {
            let msg = match button {
                MouseButton::Left => WM_LBUTTONUP,
                MouseButton::Right => WM_RBUTTONUP,
                MouseButton::Middle => WM_MBUTTONUP,
            };
            vec![EncodedWindowMessage {
                msg,
                wparam: 0,
                lparam: pack_client_coords(*client_x, *client_y),
            }]
        }
        UniversalInputAction::KeyChord { modifiers, vk } => {
            encode_action(&WindowMessageAction::KeyChord {
                modifiers: modifiers.clone(),
                vk: *vk,
            })
        }
        UniversalInputAction::TypeUnicode { text } => {
            let lparam = pack_key_lparam(1, 0, false, false, false);
            encode_utf16_units(text)
                .into_iter()
                .map(|unit| EncodedWindowMessage {
                    msg: WM_CHAR,
                    wparam: unit as usize,
                    lparam,
                })
                .collect()
        }
    }
}

fn parse_i32_param(params: &Value, key: &str) -> Result<i32, &'static str> {
    params
        .get(key)
        .and_then(|v| v.as_i64())
        .and_then(|n| i32::try_from(n).ok())
        .ok_or("bad_args")
}

fn parse_opt_i32_param(params: &Value, key: &str) -> Option<i32> {
    params
        .get(key)
        .and_then(|v| v.as_i64())
        .and_then(|n| i32::try_from(n).ok())
}

fn parse_vk_value(val: &Value) -> Option<u16> {
    match val {
        Value::Number(n) => n.as_u64().and_then(|v| u16::try_from(v).ok()).filter(|&v| v != 0),
        Value::String(s) => parse_vk_name(s),
        _ => None,
    }
}

fn parse_mouse_button(params: &Value) -> Result<MouseButton, &'static str> {
    match params.get("button").and_then(|v| v.as_str()) {
        None | Some("left") => Ok(MouseButton::Left),
        Some("right") => Ok(MouseButton::Right),
        Some("middle") => Ok(MouseButton::Middle),
        Some(_) => Err("invalid_button"),
    }
}

fn parse_universal_input_action(
    action_str: &str,
    params: &Value,
) -> Result<UniversalInputAction, &'static str> {
    match action_str {
        "move" => Ok(UniversalInputAction::Move {
            client_x: parse_i32_param(params, "x")?,
            client_y: parse_i32_param(params, "y")?,
        }),
        "left_click" => Ok(UniversalInputAction::LeftClick {
            client_x: parse_i32_param(params, "x")?,
            client_y: parse_i32_param(params, "y")?,
        }),
        "right_click" => Ok(UniversalInputAction::RightClick {
            client_x: parse_i32_param(params, "x")?,
            client_y: parse_i32_param(params, "y")?,
        }),
        "middle_click" => Ok(UniversalInputAction::MiddleClick {
            client_x: parse_i32_param(params, "x")?,
            client_y: parse_i32_param(params, "y")?,
        }),
        "double_click" => Ok(UniversalInputAction::DoubleClick {
            client_x: parse_i32_param(params, "x")?,
            client_y: parse_i32_param(params, "y")?,
        }),
        "drag" => {
            let from_x = parse_i32_param(params, "x")?;
            let from_y = parse_i32_param(params, "y")?;
            let to_x = parse_i32_param(params, "to_x")?;
            let to_y = parse_i32_param(params, "to_y")?;
            let steps = match params.get("steps") {
                None | Some(Value::Null) => DEFAULT_DRAG_STEPS,
                Some(v) => v
                    .as_u64()
                    .and_then(|n| u16::try_from(n).ok())
                    .ok_or("bad_args")?
                    .max(1),
            };
            Ok(UniversalInputAction::Drag {
                from_x,
                from_y,
                to_x,
                to_y,
                steps,
            })
        }
        "scroll" | "wheel_scroll" => {
            let client_x = parse_opt_i32_param(params, "x").unwrap_or(0);
            let client_y = parse_opt_i32_param(params, "y").unwrap_or(0);
            let has_dx = params.get("delta_x").is_some_and(|v| !v.is_null());
            let has_dy = params.get("delta_y").is_some_and(|v| !v.is_null());
            if !has_dx && !has_dy {
                return Err("bad_args");
            }
            let delta_x = if has_dx {
                parse_i32_param(params, "delta_x")?
            } else {
                0
            };
            let delta_y = if has_dy {
                parse_i32_param(params, "delta_y")?
            } else {
                0
            };
            Ok(UniversalInputAction::WheelScroll {
                client_x,
                client_y,
                delta_x,
                delta_y,
            })
        }
        "key_press" => {
            let vk = params
                .get("vk")
                .and_then(parse_vk_value)
                .ok_or("invalid_vk")?;
            Ok(UniversalInputAction::KeyPress { vk })
        }
        "key_down" => {
            let vk = params
                .get("vk")
                .and_then(parse_vk_value)
                .ok_or("invalid_vk")?;
            Ok(UniversalInputAction::KeyDown { vk })
        }
        "key_up" => {
            let vk = params
                .get("vk")
                .and_then(parse_vk_value)
                .ok_or("invalid_vk")?;
            Ok(UniversalInputAction::KeyUp { vk })
        }
        "mouse_down" => Ok(UniversalInputAction::MouseDown {
            button: parse_mouse_button(params)?,
            client_x: parse_i32_param(params, "x")?,
            client_y: parse_i32_param(params, "y")?,
        }),
        "mouse_up" => Ok(UniversalInputAction::MouseUp {
            button: parse_mouse_button(params)?,
            client_x: parse_i32_param(params, "x")?,
            client_y: parse_i32_param(params, "y")?,
        }),
        "key_chord" => {
            let vk = params
                .get("vk")
                .and_then(parse_vk_value)
                .ok_or("invalid_vk")?;
            let raw_mods = params
                .get("modifiers")
                .and_then(|v| v.as_array())
                .ok_or("bad_args")?;
            if raw_mods.is_empty() {
                return Err("bad_args");
            }
            let mut modifiers = Vec::with_capacity(raw_mods.len());
            for item in raw_mods {
                let m = parse_vk_value(item).ok_or("invalid_modifier")?;
                modifiers.push(m);
            }
            Ok(UniversalInputAction::KeyChord { modifiers, vk })
        }
        "type_unicode" => {
            let text = params
                .get("text")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .ok_or("bad_args")?;
            Ok(UniversalInputAction::TypeUnicode {
                text: text.to_string(),
            })
        }
        _ => Err("unsupported_action"),
    }
}

fn filter_windows_in_memory(
    windows: Vec<DesktopWindowInfo>,
    title_contains: Option<&str>,
    pid: Option<u32>,
) -> Vec<DesktopWindowInfo> {
    let needle = title_contains
        .filter(|s| !s.trim().is_empty())
        .map(|s| s.to_lowercase());
    windows
        .into_iter()
        .filter(|w| pid.is_none_or(|p| w.pid == p))
        .filter(|w| {
            needle
                .as_ref()
                .is_none_or(|n| w.title.to_lowercase().contains(n))
        })
        .collect()
}

/// Thread-safe dynamic surface allowlist defaulting to deny-all.
#[derive(Default)]
pub struct DynamicSurfaceAllowlist {
    inner: RwLock<StaticAllowlist>,
}

impl DynamicSurfaceAllowlist {
    pub fn new() -> Self {
        Self {
            inner: RwLock::new(StaticAllowlist::new()),
        }
    }

    pub fn allow(&self, id: SurfaceId) {
        if let Ok(mut guard) = self.inner.write() {
            guard.allow(id);
        }
    }

    pub fn revoke(&self, id: SurfaceId) {
        if let Ok(mut guard) = self.inner.write() {
            guard.revoke(id);
        }
    }
}

impl SurfaceAllowlist for DynamicSurfaceAllowlist {
    fn is_allowed(&self, surface_id: SurfaceId) -> bool {
        self.inner
            .read()
            .map(|guard| guard.is_allowed(surface_id))
            .unwrap_or(false)
    }
}

/// Non-activating action backend backing `ActionChannelRouter` inside `culd`.
///
/// In `dry_run` mode (default on non-`windows_live` builds or when `--dry-run`
/// is supplied), operations are recorded deterministically without OS dispatch.
/// On `#[cfg(all(windows, feature = "windows_live"))]` with `dry_run == false`,
/// dispatches fail closed on `KillSwitch`, `SurfaceAllowlist`, and invalid HWND
/// before invoking non-activating Win32 `PostMessageW`.
pub struct CuldActionBackend {
    pub dry_run: bool,
    pub kill_switch: Arc<AtomicKillSwitch>,
    pub allowlist: Arc<DynamicSurfaceAllowlist>,
    pub post_message_ops: AtomicU64,
    pub uia_invoke_ops: AtomicU64,
    pub bm_click_ops: AtomicU64,
    pub wm_char_ops: AtomicU64,
    pub last_surface_id: AtomicU64,
}

impl Default for CuldActionBackend {
    fn default() -> Self {
        Self::new_dry_run()
    }
}

impl CuldActionBackend {
    pub fn new_dry_run() -> Self {
        Self {
            dry_run: true,
            kill_switch: Arc::new(AtomicKillSwitch::new()),
            allowlist: Arc::new(DynamicSurfaceAllowlist::new()),
            post_message_ops: AtomicU64::new(0),
            uia_invoke_ops: AtomicU64::new(0),
            bm_click_ops: AtomicU64::new(0),
            wm_char_ops: AtomicU64::new(0),
            last_surface_id: AtomicU64::new(0),
        }
    }

    pub fn new_with_mode(dry_run: bool) -> Self {
        Self {
            dry_run,
            kill_switch: Arc::new(AtomicKillSwitch::new()),
            allowlist: Arc::new(DynamicSurfaceAllowlist::new()),
            post_message_ops: AtomicU64::new(0),
            uia_invoke_ops: AtomicU64::new(0),
            bm_click_ops: AtomicU64::new(0),
            wm_char_ops: AtomicU64::new(0),
            last_surface_id: AtomicU64::new(0),
        }
    }

    fn record_post_message(&self, req: &RouteRequest) {
        self.post_message_ops.fetch_add(1, Ordering::Relaxed);
        self.last_surface_id.store(req.surface_id, Ordering::Relaxed);
        let lower = req.action.to_ascii_lowercase();
        if lower.starts_with("bm_click") {
            self.bm_click_ops.fetch_add(1, Ordering::Relaxed);
        } else if lower.starts_with("wm_char:") {
            self.wm_char_ops.fetch_add(1, Ordering::Relaxed);
        }
    }
}

#[cfg(all(windows, feature = "windows_live"))]
fn dispatch_live_post_message(
    backend: &CuldActionBackend,
    req: &RouteRequest,
) -> Result<String, String> {
    use fractalpus_cul::platform::{parse_action_kind, WindowMessageAdapter};
    use fractalpus_cul::world_state::KillSwitch;
    use windows::Win32::Foundation::{HWND, LPARAM, WPARAM};
    use windows::Win32::UI::WindowsAndMessaging::{IsWindow, PostMessageW};

    if backend.kill_switch.is_engaged() {
        return Err("kill_switch_engaged".to_string());
    }
    let sid = SurfaceId(req.surface_id);
    if !backend.allowlist.is_allowed(sid) {
        return Err(format!("surface_not_allowed:{}", req.surface_id));
    }
    if req.surface_id == 0 {
        return Err("invalid_hwnd".to_string());
    }
    let hwnd = HWND(req.surface_id as *mut core::ffi::c_void);
    if !unsafe { IsWindow(hwnd).as_bool() } {
        return Err("invalid_hwnd".to_string());
    }

    let lower = req.action.to_ascii_lowercase();
    if lower == "bm_click" {
        unsafe {
            PostMessageW(hwnd, BM_CLICK, WPARAM(0), LPARAM(0))
                .map_err(|e| format!("post_message_failed:{e}"))?;
        }
        return Ok("dispatched bm_click via PostMessageW".to_string());
    }
    if let Some(code_str) = lower.strip_prefix("wm_char:") {
        let code = code_str
            .parse::<usize>()
            .map_err(|_| "invalid_wm_char_code".to_string())?;
        unsafe {
            PostMessageW(hwnd, WM_CHAR, WPARAM(code), LPARAM(0))
                .map_err(|e| format!("post_message_failed:{e}"))?;
        }
        return Ok(format!("dispatched wm_char:{code} via PostMessageW"));
    }
    if let Ok(wm_action) = parse_action_kind(&req.action) {
        let adapter = WindowMessageAdapter::new_live(
            Arc::clone(&backend.kill_switch) as Arc<dyn fractalpus_cul::world_state::KillSwitch>,
            Arc::clone(&backend.allowlist) as Arc<dyn fractalpus_cul::world_state::SurfaceAllowlist>,
            false,
        );
        adapter
            .dispatch_raw(sid, &wm_action)
            .map_err(|e| format!("post_message_failed:{e:?}"))?;
        return Ok(format!("dispatched {} via PostMessageW", req.action));
    }
    Err(format!("unsupported_live_action:{}", req.action))
}

impl ActionChannelBackend for CuldActionBackend {
    fn post_message(&self, req: &RouteRequest) -> Result<String, String> {
        if self.dry_run {
            self.record_post_message(req);
            return Ok(format!("dispatched {} via PostMessageW (dry-run)", req.action));
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            let msg = dispatch_live_post_message(self, req)?;
            self.record_post_message(req);
            Ok(msg)
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }

    fn uia_invoke(&self, req: &RouteRequest) -> Result<String, String> {
        if self.dry_run {
            self.uia_invoke_ops.fetch_add(1, Ordering::Relaxed);
            self.last_surface_id.store(req.surface_id, Ordering::Relaxed);
            return Ok(format!(
                "dispatched {} via UiaInvokePattern (dry-run)",
                req.action
            ));
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            use fractalpus_cul::world_state::KillSwitch;

            if self.kill_switch.is_engaged() {
                return Err("kill_switch_engaged".to_string());
            }
            let sid = SurfaceId(req.surface_id);
            if !self.allowlist.is_allowed(sid) {
                return Err(format!("surface_not_allowed:{}", req.surface_id));
            }
            if req.surface_id == 0 {
                return Err("invalid_hwnd".to_string());
            }
            let hwnd = req.surface_id as isize;
            let action = req.action.clone();
            let lower = action.to_ascii_lowercase();
            let result_msg = run_uia_op_bounded(DEFAULT_UIA_TIMEOUT_MS, move || {
                let backend = WinUiaBackend::new()?;
                if let Some(val) = lower
                    .strip_prefix("set_value:")
                    .or_else(|| lower.strip_prefix("value:"))
                {
                    let orig_val = action
                        .split_once(':')
                        .map(|(_, v)| v)
                        .unwrap_or(val);
                    backend.set_value_target(hwnd, orig_val, None, None)?;
                    Ok(format!("dispatched {action} via UiaValuePattern"))
                } else if lower == "toggle" {
                    backend.toggle_target(hwnd, None, None)?;
                    Ok("dispatched toggle via UiaTogglePattern".to_string())
                } else {
                    backend.invoke_target(hwnd, None, None)?;
                    Ok(format!("dispatched {action} via UiaInvokePattern"))
                }
            })
            .map_err(|e| format!("uia_invoke_failed:{e}"))?;
            self.uia_invoke_ops.fetch_add(1, Ordering::Relaxed);
            self.last_surface_id.store(req.surface_id, Ordering::Relaxed);
            Ok(result_msg)
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }
}

struct SharedActionBackend(Arc<CuldActionBackend>);

impl ActionChannelBackend for SharedActionBackend {
    fn post_message(&self, req: &RouteRequest) -> Result<String, String> {
        self.0.post_message(req)
    }

    fn uia_invoke(&self, req: &RouteRequest) -> Result<String, String> {
        self.0.uia_invoke(req)
    }
}

/// Deterministic 64-bit checksum for atomic world-state snapshot verification.
fn compute_state_checksum(
    rev: u64,
    dirty: usize,
    surface_count: usize,
    last_surface_id: u64,
    last_x: i32,
    last_y: i32,
) -> u64 {
    let mut h: u64 = 0xcbf29ce484222325;
    for b in rev
        .to_le_bytes()
        .into_iter()
        .chain((dirty as u64).to_le_bytes())
        .chain((surface_count as u64).to_le_bytes())
        .chain(last_surface_id.to_le_bytes())
        .chain(last_x.to_le_bytes())
        .chain(last_y.to_le_bytes())
    {
        h ^= u64::from(b);
        h = h.wrapping_mul(0x100000001b3);
    }
    h
}

/// Atomic world-state metadata protected alongside `WorldState` inside a single mutex.
struct LockedWorldState {
    world: WorldState,
    last_surface_id: u64,
    last_x: i32,
    last_y: i32,
    surface_count: usize,
    checksum: u64,
}

impl LockedWorldState {
    fn new(tile_size: u32) -> Self {
        let checksum = compute_state_checksum(0, 0, 0, 0, 0, 0);
        Self {
            world: WorldState::new(tile_size),
            last_surface_id: 0,
            last_x: 0,
            last_y: 0,
            surface_count: 0,
            checksum,
        }
    }

    fn refresh_checksum(&mut self) -> u64 {
        let rev = self.world.revision();
        let dirty = self.world.dirty_tiles().len();
        self.checksum = compute_state_checksum(
            rev,
            dirty,
            self.surface_count,
            self.last_surface_id,
            self.last_x,
            self.last_y,
        );
        self.checksum
    }
}

/// Per-HWND live capture and dirty-tile diffing cache (windows_live only).
#[cfg(all(windows, feature = "windows_live"))]
struct LiveCaptureEntry {
    source: fractalpus_cul::platform::WinDxgiDuplicationSource,
    tile_index: DirtyTileIndex,
    last_used: Instant,
}

// SAFETY: `LiveCaptureEntry` is stored strictly inside `Mutex<HashMap<u64, LiveCaptureEntry>>`
// so all access is serialized. `HWND` is process-global and D3D11/DXGI interfaces used here
// are free-threaded when externally synchronized.
#[cfg(all(windows, feature = "windows_live"))]
unsafe impl Send for LiveCaptureEntry {}

/// Captured frame summary returned by `capture_frame`.
struct CaptureFrameSummary {
    hwnd: u64,
    width: u32,
    height: u32,
    seq: u64,
    pixel_hash: u64,
    backend: &'static str,
    dirty_rect_count: usize,
}

/// Dirty-tile summary returned by `dirty_tiles`.
struct DirtyTilesSummary {
    hwnd: u64,
    generation: u64,
    total_tiles: usize,
    dirty_tiles: Vec<[u32; 2]>,
    skipped_tiles: usize,
}

/// Shared resident state served by `culd`.
///
/// All world-state reads and writes are unified onto `locked_ws` so `STATUS`,
/// `SNAPSHOT`, `UPSERT_SURFACE`, and `DELTA` never observe split state.
pub struct DaemonState {
    pub dry_run: bool,
    locked_ws: Mutex<LockedWorldState>,
    ws_cv: Condvar,
    pub arbiter: MultiSurfaceArbiter,
    pub router_backend: Arc<CuldActionBackend>,
    router: ActionChannelRouter<SharedActionBackend>,
    kill_switch_path: RwLock<Option<PathBuf>>,
    #[cfg(all(windows, feature = "windows_live"))]
    session_interrupt_source: Mutex<WinHumanInterruptSource>,
    managed_desktops: Mutex<HashMap<String, ManagedDesktopEntry>>,
    #[cfg(all(windows, feature = "windows_live"))]
    live_captures: Mutex<HashMap<u64, LiveCaptureEntry>>,
    #[cfg(not(all(windows, feature = "windows_live")))]
    _tile_indexes: Mutex<HashMap<u64, DirtyTileIndex>>,
    tier_contract: Mutex<fractalpus_cul::tier_contract::TierContractEngine>,
    batch_dhash: Mutex<fractalpus_cul::perception::fast_path::BatchTileDhashEngine>,
    axtree_delta: Mutex<fractalpus_cul::perception::fast_path::AxTreeDeltaEngine>,
    pub requests_served: AtomicU64,
    pub shutdown: AtomicBool,
}

impl Drop for DaemonState {
    fn drop(&mut self) {
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let mut captures = self
                .live_captures
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            captures.clear();
        }
        let _ = self.cleanup_managed_desktops();
    }
}

impl Default for DaemonState {
    fn default() -> Self {
        Self::new_dry_run(DEFAULT_TILE_SIZE)
    }
}

impl DaemonState {
    /// Construct a `DaemonState` with the default dry-run mode (safe for loopback tests).
    pub fn new(tile_size: u32) -> Self {
        Self::new_dry_run(tile_size)
    }

    /// Construct a `DaemonState` explicitly in dry-run mode (no live Win32 dispatch or capture).
    pub fn new_dry_run(tile_size: u32) -> Self {
        Self::new_with_mode(tile_size, true)
    }

    /// Construct a `DaemonState` with explicit `dry_run` mode.
    pub fn new_with_mode(tile_size: u32, dry_run: bool) -> Self {
        let router_backend = Arc::new(CuldActionBackend::new_with_mode(dry_run));
        // `AtomicKillSwitch::new()` defaults to engaged (fail-closed) for standalone adapters.
        // Inside `DaemonState`, disarm the in-memory switch at startup so daemon RPCs are usable
        // when no filesystem kill switch (`--kill-switch-path` / `FRACTALPUS_CUL_KILL_SWITCH`) is
        // present, while still honoring `router_backend.kill_switch.engage()` immediately and
        // preserving deny-all `allowlist` on legacy `POST_MESSAGE`/`ROUTE_ACTION` live paths.
        router_backend.kill_switch.disarm();
        let router = ActionChannelRouter::new(
            SharedActionBackend(Arc::clone(&router_backend)),
            ForegroundStealPolicy::Deny,
        );
        Self {
            dry_run,
            locked_ws: Mutex::new(LockedWorldState::new(tile_size)),
            ws_cv: Condvar::new(),
            arbiter: MultiSurfaceArbiter::new(),
            router_backend,
            router,
            kill_switch_path: RwLock::new(None),
            #[cfg(all(windows, feature = "windows_live"))]
            session_interrupt_source: Mutex::new(WinHumanInterruptSource::new(WinInterruptConfig {
                kill_switch_path: None,
                env_kill_var: None,
                monitor_last_input: true,
            })),
            managed_desktops: Mutex::new(HashMap::new()),
            #[cfg(all(windows, feature = "windows_live"))]
            live_captures: Mutex::new(HashMap::new()),
            #[cfg(not(all(windows, feature = "windows_live")))]
            _tile_indexes: Mutex::new(HashMap::new()),
            tier_contract: Mutex::new(fractalpus_cul::tier_contract::TierContractEngine::new()),
            batch_dhash: Mutex::new(
                fractalpus_cul::perception::fast_path::BatchTileDhashEngine::new(),
            ),
            axtree_delta: Mutex::new(
                fractalpus_cul::perception::fast_path::AxTreeDeltaEngine::new(),
            ),
            requests_served: AtomicU64::new(0),
            shutdown: AtomicBool::new(false),
        }
    }

    /// Configure an explicit filesystem kill-switch path checked before mutating desktop/input ops.
    pub fn set_kill_switch_path(&self, path: Option<PathBuf>) {
        if let Ok(mut guard) = self.kill_switch_path.write() {
            *guard = path.clone();
        }
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let mut src = self
                .session_interrupt_source
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            *src = WinHumanInterruptSource::new(WinInterruptConfig {
                kill_switch_path: path,
                env_kill_var: None,
                monitor_last_input: true,
            });
        }
    }

    #[cfg(all(windows, feature = "windows_live"))]
    fn evict_stale_live_captures(&self) {
        use windows::Win32::Foundation::HWND;
        use windows::Win32::UI::WindowsAndMessaging::IsWindow;
        let mut captures = self
            .live_captures
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        captures.retain(|&hwnd_u64, entry| {
            let hwnd = HWND(hwnd_u64 as usize as *mut core::ffi::c_void);
            let alive = unsafe { IsWindow(hwnd).as_bool() };
            alive && entry.last_used.elapsed() <= LIVE_CAPTURE_IDLE_TTL
        });
    }

    #[cfg(all(windows, feature = "windows_live"))]
    fn clear_live_captures(&self) {
        let mut captures = self
            .live_captures
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        captures.clear();
    }

    fn resolve_kill_switch_path(&self) -> Option<PathBuf> {
        if let Ok(guard) = self.kill_switch_path.read() {
            if let Some(ref p) = *guard {
                return Some(p.clone());
            }
        }
        std::env::var_os("FRACTALPUS_CUL_KILL_SWITCH")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
    }

    fn is_kill_switch_engaged(&self) -> bool {
        if self.router_backend.kill_switch.is_engaged() {
            return true;
        }
        if let Some(path) = self.resolve_kill_switch_path() {
            if path.exists() {
                return true;
            }
        }
        false
    }

    /// Terminate all managed desktop child processes and close all owned `HDESK` handles.
    pub fn cleanup_managed_desktops(&self) -> Vec<(String, Vec<u32>)> {
        #[cfg(all(windows, feature = "windows_live"))]
        self.clear_live_captures();
        let entries: Vec<(String, ManagedDesktopEntry)> = {
            let mut guard = self
                .managed_desktops
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            guard.drain().collect()
        };
        let mut cleaned = Vec::with_capacity(entries.len());
        for (name, mut entry) in entries {
            let pids = entry.terminate_all_processes();
            drop(entry);
            cleaned.push((name, pids));
        }
        cleaned
    }

    fn desktop_capabilities_inner(&self) -> DesktopMatrixCapabilities {
        if self.dry_run {
            return DesktopMatrixCapabilities {
                os: std::env::consts::OS.to_string(),
                windows_live: cfg!(all(windows, feature = "windows_live")),
                tier1_isolated_hdesk: false,
                tier2_watchable_os_desktop: false,
                tier3_foreground_copilot: false,
                uia_available: false,
                notes: vec!["dry_run mode: in-memory DesktopMatrix simulation".to_string()],
            };
        }
        #[cfg(all(windows, feature = "windows_live"))]
        {
            probe_desktop_matrix_capabilities()
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            DesktopMatrixCapabilities {
                os: std::env::consts::OS.to_string(),
                windows_live: false,
                tier1_isolated_hdesk: false,
                tier2_watchable_os_desktop: false,
                tier3_foreground_copilot: false,
                uia_available: false,
                notes: vec!["windows_live feature not enabled".to_string()],
            }
        }
    }

    fn desktop_create_inner(
        &self,
        lease_id: &str,
        reason: &str,
        ttl_ms: u64,
    ) -> Result<Value, String> {
        if self.is_kill_switch_engaged() {
            return Err("kill_switch_engaged".to_string());
        }
        if lease_id.trim().is_empty() || reason.trim().is_empty() || ttl_ms == 0 {
            return Err("bad_args".to_string());
        }
        let desktop_name =
            format_isolated_desktop_name(lease_id).map_err(|e| format!("invalid_lease:{e}"))?;
        let issued_at = now_ms();
        let policy = DesktopLeasePolicy::new(reason, issued_at, ttl_ms)
            .map_err(|e| format!("invalid_lease:{e}"))?;
        let expires_at_ms = policy.expires_at_ms;

        let mut guard = self
            .managed_desktops
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        if guard.contains_key(&desktop_name) {
            return Err("desktop_already_exists".to_string());
        }

        let entry = if self.dry_run {
            ManagedDesktopEntry {
                desktop_name: desktop_name.clone(),
                lease_id: lease_id.to_string(),
                reason: reason.to_string(),
                ttl_ms,
                expires_at_ms,
                dry_run: true,
                #[cfg(all(windows, feature = "windows_live"))]
                live: None,
                dry_state: Some(DryRunDesktopState {
                    next_pid: 1000,
                    next_hwnd: 0x10_000,
                    pids: Vec::new(),
                    windows: Vec::new(),
                }),
            }
        } else {
            #[cfg(all(windows, feature = "windows_live"))]
            {
                let desktop = WinVirtualDesktop::create_isolated(&desktop_name, policy)
                    .map_err(|e| format!("desktop_create_failed:{e}"))?;
                ManagedDesktopEntry {
                    desktop_name: desktop_name.clone(),
                    lease_id: lease_id.to_string(),
                    reason: reason.to_string(),
                    ttl_ms,
                    expires_at_ms,
                    dry_run: false,
                    live: Some(Arc::new(LiveDesktopInner {
                        desktop,
                        processes: Mutex::new(Vec::new()),
                    })),
                    dry_state: None,
                }
            }
            #[cfg(not(all(windows, feature = "windows_live")))]
            {
                return Err("windows_live_not_enabled".to_string());
            }
        };

        guard.insert(desktop_name.clone(), entry);
        Ok(json!({
            "desktop_name": desktop_name,
            "tier": DesktopTier::IsolatedHdesk.as_str(),
            "lease_id": lease_id,
            "reason": reason,
            "ttl_ms": ttl_ms,
            "expires_at_ms": expires_at_ms,
            "dry_run": self.dry_run,
        }))
    }

    fn desktop_spawn_inner(
        &self,
        desktop_name: &str,
        executable: &str,
        args: Vec<String>,
        working_dir: Option<String>,
        wait_for_window_ms: u64,
    ) -> Result<Value, String> {
        if self.is_kill_switch_engaged() {
            return Err("kill_switch_engaged".to_string());
        }
        if desktop_name.trim().is_empty() || executable.trim().is_empty() {
            return Err("bad_args".to_string());
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        let _ = (&args, &working_dir, wait_for_window_ms);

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
            if !entry.dry_run {
                let live = entry
                    .live
                    .as_ref()
                    .ok_or_else(|| "desktop_state_corrupt".to_string())?;
                Some(Arc::clone(live))
            } else {
                None
            }
        };

        #[cfg(all(windows, feature = "windows_live"))]
        if let Some(live) = live_arc {
            let mut spec = SpawnAppSpec::new(executable)
                .with_args(args)
                .with_wait_for_window_ms(wait_for_window_ms);
            if let Some(dir) = working_dir {
                spec = spec.with_working_dir(dir);
            }
            let proc = live
                .desktop
                .spawn_process(&spec)
                .map_err(|e| format!("desktop_spawn_failed:{e}"))?;
            let pid = proc.pid();
            // Push BEFORE waiting so a window timeout never leaks the spawned child process,
            // without holding the global `managed_desktops` lock.
            {
                let mut procs = live.processes.lock().unwrap_or_else(|p| p.into_inner());
                procs.push(proc);
            }
            let win = live
                .desktop
                .wait_for_desktop_window(pid, spec.wait_for_window_ms)
                .map_err(|e| format!("desktop_window_wait_failed:{e}"))?;
            let window_count = live
                .desktop
                .enum_windows()
                .map(|ws| ws.len())
                .unwrap_or(1);
            return Ok(json!({
                "desktop_name": desktop_name,
                "pid": pid,
                "hwnd": win.hwnd,
                "window_title": win.title,
                "window_class": win.class_name,
                "window_count": window_count,
                "dry_run": false,
            }));
        }

        let mut guard = self
            .managed_desktops
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        let entry = guard
            .get_mut(desktop_name)
            .ok_or_else(|| "desktop_not_found".to_string())?;
        if entry.is_expired(now_ms()) {
            return Err("desktop_lease_expired".to_string());
        }

        if entry.dry_run {
            let dry = entry
                .dry_state
                .as_mut()
                .ok_or_else(|| "desktop_state_corrupt".to_string())?;
            let pid = dry.next_pid;
            dry.next_pid += 1;
            let hwnd = dry.next_hwnd;
            dry.next_hwnd += 1;
            let title = format!("dry-run:{executable}");
            let class_name = "FractalpusDryRunWindow".to_string();
            dry.pids.push(pid);
            dry.windows.push(DesktopWindowInfo {
                hwnd,
                pid,
                title: title.clone(),
                class_name: class_name.clone(),
                visible: true,
                bounds: ScreenBounds::new(0, 0, 800, 600),
            });
            let window_count = dry.windows.len();
            return Ok(json!({
                "desktop_name": desktop_name,
                "pid": pid,
                "hwnd": hwnd,
                "window_title": title,
                "window_class": class_name,
                "window_count": window_count,
                "dry_run": true,
            }));
        }

        Err("windows_live_not_enabled".to_string())
    }

    fn desktop_windows_inner(&self, desktop_name: &str) -> Result<Value, String> {
        if desktop_name.trim().is_empty() {
            return Err("bad_args".to_string());
        }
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
                let windows = entry
                    .dry_state
                    .as_ref()
                    .map(|d| d.windows.clone())
                    .unwrap_or_default();
                return Ok(json!({
                    "desktop_name": desktop_name,
                    "windows": windows,
                }));
            }
            let live = entry
                .live
                .as_ref()
                .ok_or_else(|| "desktop_state_corrupt".to_string())?;
            Arc::clone(live)
        };
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let windows = live_arc
                .desktop
                .enum_windows()
                .map_err(|e| format!("desktop_windows_failed:{e}"))?;
            Ok(json!({
                "desktop_name": desktop_name,
                "windows": windows,
            }))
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
                let windows = entry
                    .dry_state
                    .as_ref()
                    .map(|d| d.windows.clone())
                    .unwrap_or_default();
                return Ok(json!({
                    "desktop_name": desktop_name,
                    "windows": windows,
                }));
            }
            Err("windows_live_not_enabled".to_string())
        }
    }

    #[cfg(all(windows, feature = "windows_live"))]
    fn collect_allowed_sandbox_pids(&self) -> Vec<u32> {
        let guard = self
            .managed_desktops
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        let mut allowed = Vec::new();
        for entry in guard.values() {
            if let Some(ref dry) = entry.dry_state {
                allowed.extend(dry.pids.iter().copied());
            }
            #[cfg(all(windows, feature = "windows_live"))]
            if let Some(ref live) = entry.live {
                let procs = live.processes.lock().unwrap_or_else(|p| p.into_inner());
                for p in procs.iter() {
                    allowed.push(p.pid());
                }
            }
        }
        allowed
    }

    fn active_windows_inner(
        &self,
        title_contains: Option<&str>,
        pid: Option<u32>,
    ) -> Result<Value, String> {
        if self.dry_run {
            let empty: Vec<DesktopWindowInfo> = Vec::new();
            let filtered = filter_windows_in_memory(empty, title_contains, pid);
            return Ok(json!({ "windows": filtered }));
        }
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let allowed_pids = self.collect_allowed_sandbox_pids();
            let windows =
                enum_active_desktop_windows_with_allowed_pids(title_contains, pid, &allowed_pids)
                    .map_err(|e| format!("active_windows_failed:{e}"))?;
            Ok(json!({ "windows": windows }))
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }

    fn desktop_capture_inner(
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
                let mut val = serde_json::to_value(&summary)
                    .map_err(|e| format!("serialize_failed:{e}"))?;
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
                let mut val = serde_json::to_value(&summary)
                    .map_err(|e| format!("serialize_failed:{e}"))?;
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

    fn desktop_uia_probe_inner(
        &self,
        desktop_name: &str,
        hwnd: u64,
        max_elements: usize,
        timeout_ms: u64,
    ) -> Result<Value, String> {
        if desktop_name.trim().is_empty() || hwnd == 0 {
            return Err("bad_args".to_string());
        }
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
            if max_elements == 0 || entry.dry_run {
                return Ok(json!({
                    "desktop_name": desktop_name,
                    "hwnd": hwnd,
                    "elements": Vec::<UiaElementSummary>::new(),
                    "uia_fallback_used": false,
                    "uia_fallback_reason": Value::Null,
                    "uia_timeout_ms": timeout_ms,
                }));
            }
            let live = entry
                .live
                .as_ref()
                .ok_or_else(|| "desktop_state_corrupt".to_string())?;
            Arc::clone(live)
        };
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let outcome = live_arc
                .desktop
                .probe_uia_with_metadata(hwnd, max_elements, timeout_ms)
                .map_err(|e| format!("desktop_uia_probe_failed:{e}"))?;
            Ok(json!({
                "desktop_name": desktop_name,
                "hwnd": hwnd,
                "elements": outcome.elements,
                "uia_fallback_used": outcome.uia_fallback_used,
                "uia_fallback_reason": outcome.uia_fallback_reason,
                "uia_timeout_ms": outcome.uia_timeout_ms,
            }))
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
            if max_elements == 0 || entry.dry_run {
                return Ok(json!({
                    "desktop_name": desktop_name,
                    "hwnd": hwnd,
                    "elements": Vec::<UiaElementSummary>::new(),
                    "uia_fallback_used": false,
                    "uia_fallback_reason": Value::Null,
                    "uia_timeout_ms": timeout_ms,
                }));
            }
            Err("windows_live_not_enabled".to_string())
        }
    }

    fn desktop_uia_op_inner(&self, op: &str, params: &Value) -> Result<Value, String> {
        if self.is_kill_switch_engaged() {
            return Err("kill_switch_engaged".to_string());
        }
        let hwnd = params
            .get("hwnd")
            .and_then(|v| v.as_u64())
            .filter(|&h| h != 0)
            .ok_or_else(|| "invalid_hwnd".to_string())?;
        let desktop_name = params
            .get("desktop_name")
            .and_then(|v| v.as_str())
            .filter(|s| !s.trim().is_empty())
            .map(ToOwned::to_owned);
        let _name = params
            .get("name")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(ToOwned::to_owned);
        let _automation_id = params
            .get("automation_id")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(ToOwned::to_owned);
        let _value = if op == "uia_set_value" {
            Some(
                params
                    .get("value")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| "bad_args".to_string())?
                    .to_owned(),
            )
        } else {
            None
        };
        let timeout_ms = params
            .get("timeout_ms")
            .and_then(|v| v.as_u64())
            .unwrap_or(DEFAULT_UIA_TIMEOUT_MS);

        if self.dry_run {
            if let Some(ref dname) = desktop_name {
                let guard = self
                    .managed_desktops
                    .lock()
                    .unwrap_or_else(|p| p.into_inner());
                let entry = guard
                    .get(dname)
                    .ok_or_else(|| "desktop_not_found".to_string())?;
                if entry.is_expired(now_ms()) {
                    return Err("desktop_lease_expired".to_string());
                }
            }
            return Ok(json!({
                "ok": true,
                "op": op,
                "hwnd": hwnd,
                "desktop_name": desktop_name,
                "timeout_ms": timeout_ms,
                "dry_run": true,
            }));
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            let live_opt = if let Some(ref dname) = desktop_name {
                let guard = self
                    .managed_desktops
                    .lock()
                    .unwrap_or_else(|p| p.into_inner());
                let entry = guard
                    .get(dname)
                    .ok_or_else(|| "desktop_not_found".to_string())?;
                if entry.is_expired(now_ms()) {
                    return Err("desktop_lease_expired".to_string());
                }
                let live = entry
                    .live
                    .as_ref()
                    .ok_or_else(|| "desktop_state_corrupt".to_string())?;
                Some(Arc::clone(live))
            } else {
                None
            };

            let op_owned = op.to_string();
            let exec = move || {
                let _guard = match live_opt {
                    Some(ref live) => Some(live.desktop.attach_current_thread()?),
                    None => None,
                };
                let backend = WinUiaBackend::new()?;
                let hwnd_isize = hwnd as isize;
                match op_owned.as_str() {
                    "uia_invoke" => backend.invoke_target(
                        hwnd_isize,
                        _automation_id.as_deref(),
                        _name.as_deref(),
                    ),
                    "uia_set_value" => backend.set_value_target(
                        hwnd_isize,
                        _value.as_deref().unwrap_or(""),
                        _automation_id.as_deref(),
                        _name.as_deref(),
                    ),
                    "uia_toggle" => backend.toggle_target(
                        hwnd_isize,
                        _automation_id.as_deref(),
                        _name.as_deref(),
                    ),
                    _ => Err(fractalpus_cul::platform::PlatformError::PermissionDenied(
                        "unsupported_uia_op",
                    )),
                }
            };
            run_uia_op_bounded(timeout_ms, exec)
                .map_err(|e| format!("{op}_failed:{e}"))?;
            self.router_backend
                .uia_invoke_ops
                .fetch_add(1, Ordering::Relaxed);
            self.router_backend
                .last_surface_id
                .store(hwnd, Ordering::Relaxed);
            Ok(json!({
                "ok": true,
                "op": op,
                "hwnd": hwnd,
                "desktop_name": desktop_name,
                "timeout_ms": timeout_ms,
                "dry_run": false,
            }))
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }

    fn desktop_close_inner(&self, desktop_name: &str) -> Result<Value, String> {
        if desktop_name.trim().is_empty() {
            return Err("bad_args".to_string());
        }
        let mut entry = {
            let mut guard = self
                .managed_desktops
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            guard
                .remove(desktop_name)
                .ok_or_else(|| "desktop_not_found".to_string())?
        };
        let terminated_pids = entry.terminate_all_processes();
        drop(entry);
        #[cfg(all(windows, feature = "windows_live"))]
        self.evict_stale_live_captures();
        Ok(json!({
            "desktop_name": desktop_name,
            "closed": true,
            "terminated_pids": terminated_pids,
        }))
    }

    fn watchable_inspect_inner(&self, hwnd: u64) -> Result<WatchableDesktopInfo, String> {
        if hwnd == 0 {
            return Err("invalid_hwnd".to_string());
        }
        if self.dry_run {
            return Ok(WatchableDesktopInfo {
                supported: false,
                available_via: "dry_run".to_string(),
                window_desktop_guid: None,
                on_current_desktop: false,
                watch_shortcut_forward: WATCH_SHORTCUT_FORWARD.to_string(),
                watch_shortcut_back: WATCH_SHORTCUT_BACK.to_string(),
                note: Some("dry_run mode".to_string()),
            });
        }
        #[cfg(all(windows, feature = "windows_live"))]
        {
            Ok(WatchableVirtualDesktopManager::new()
                .map(|m| m.inspect_window(hwnd))
                .unwrap_or_else(|e| unavailable_watchable_info(e.to_string())))
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Ok(WatchableDesktopInfo {
                supported: false,
                available_via: "unavailable".to_string(),
                window_desktop_guid: None,
                on_current_desktop: false,
                watch_shortcut_forward: WATCH_SHORTCUT_FORWARD.to_string(),
                watch_shortcut_back: WATCH_SHORTCUT_BACK.to_string(),
                note: Some("windows_live feature not enabled".to_string()),
            })
        }
    }

    fn watchable_move_inner(&self, hwnd: u64, desktop_guid: &str) -> Result<Value, String> {
        if self.is_kill_switch_engaged() {
            return Err("kill_switch_engaged".to_string());
        }
        if hwnd == 0 {
            return Err("invalid_hwnd".to_string());
        }
        if desktop_guid.trim().is_empty() {
            return Err("bad_args".to_string());
        }
        if self.dry_run {
            return Ok(json!({
                "hwnd": hwnd,
                "desktop_guid": desktop_guid,
                "moved": true,
                "dry_run": true,
            }));
        }
        #[cfg(all(windows, feature = "windows_live"))]
        {
            let mgr = WatchableVirtualDesktopManager::new()
                .map_err(|e| format!("watchable_manager_unavailable:{e}"))?;
            mgr.move_window_to_desktop(hwnd, desktop_guid)
                .map_err(|e| format!("watchable_move_failed:{e}"))?;
            Ok(json!({
                "hwnd": hwnd,
                "desktop_guid": desktop_guid,
                "moved": true,
            }))
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }

    fn input_dispatch_inner(&self, params: &Value) -> Result<Value, String> {
        if self.is_kill_switch_engaged() {
            return Err("kill_switch_engaged".to_string());
        }
        let action_str = params
            .get("action")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .ok_or_else(|| "bad_args".to_string())?;
        let mode = params
            .get("mode")
            .and_then(|v| v.as_str())
            .unwrap_or("window_message");
        if !matches!(
            mode,
            "window_message" | "isolated_desktop" | "foreground_copilot"
        ) {
            return Err("invalid_mode".to_string());
        }
        let arm_foreground_copilot = params
            .get("arm_foreground_copilot")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        if mode == "foreground_copilot" && !arm_foreground_copilot {
            return Err("foreground_copilot_not_armed".to_string());
        }

        let (hwnd_u64, hwnd_json): (u64, Value) = match params.get("hwnd") {
            Some(Value::Number(n)) => {
                let h = n.as_u64().filter(|&v| v > 0).ok_or_else(|| "invalid_hwnd".to_string())?;
                (h, json!(h))
            }
            Some(Value::String(s)) if s == "owned-demo" => {
                if !self.dry_run {
                    return Err("invalid_hwnd".to_string());
                }
                (0, json!("owned-demo"))
            }
            _ => return Err("invalid_hwnd".to_string()),
        };

        let desktop_name = params
            .get("desktop_name")
            .and_then(|v| v.as_str())
            .filter(|s| !s.trim().is_empty());

        let universal_action =
            parse_universal_input_action(action_str, params).map_err(|e| e.to_string())?;
        let encoded = encode_universal_to_window_messages(&universal_action);
        let encoded_count = encoded.len();

        if self.dry_run {
            if mode == "isolated_desktop" {
                let dname = desktop_name.ok_or_else(|| "missing_desktop_name".to_string())?;
                let guard = self
                    .managed_desktops
                    .lock()
                    .unwrap_or_else(|p| p.into_inner());
                let entry = guard
                    .get(dname)
                    .ok_or_else(|| "desktop_not_found".to_string())?;
                if entry.is_expired(now_ms()) {
                    return Err("desktop_lease_expired".to_string());
                }
            }
            return Ok(json!({
                "ok": true,
                "mode": mode,
                "action": action_str,
                "hwnd": hwnd_json,
                "dispatched": true,
                "preempted": false,
                "abstained": false,
                "encoded_messages": encoded_count,
                "dry_run": true,
            }));
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            match mode {
                "isolated_desktop" => {
                    let dname = desktop_name.ok_or_else(|| "missing_desktop_name".to_string())?;
                    let live = {
                        let guard = self
                            .managed_desktops
                            .lock()
                            .unwrap_or_else(|p| p.into_inner());
                        let entry = guard
                            .get(dname)
                            .ok_or_else(|| "desktop_not_found".to_string())?;
                        if entry.is_expired(now_ms()) {
                            return Err("desktop_lease_expired".to_string());
                        }
                        Arc::clone(
                            entry
                                .live
                                .as_ref()
                                .ok_or_else(|| "desktop_state_corrupt".to_string())?,
                        )
                    };
                    if let UniversalInputAction::KeyChord { ref modifiers, vk } = universal_action {
                        if self.is_kill_switch_engaged() {
                            return Err("kill_switch_engaged".to_string());
                        }
                        live.desktop
                            .deliver_key_chord(hwnd_u64, modifiers, vk)
                            .map_err(|e| format!("isolated_key_chord_failed:{e}"))?;
                    } else {
                        for msg in &encoded {
                            if self.is_kill_switch_engaged() {
                                return Err("kill_switch_engaged".to_string());
                            }
                            live.desktop
                                .post_window_message(hwnd_u64, msg.msg, msg.wparam, msg.lparam)
                                .map_err(|e| format!("isolated_post_message_failed:{e}"))?;
                        }
                    }
                }
                "window_message" => {
                    if let Some(dname) = desktop_name {
                        let live = {
                            let guard = self
                                .managed_desktops
                                .lock()
                                .unwrap_or_else(|p| p.into_inner());
                            let entry = guard
                                .get(dname)
                                .ok_or_else(|| "desktop_not_found".to_string())?;
                            if entry.is_expired(now_ms()) {
                                return Err("desktop_lease_expired".to_string());
                            }
                            Arc::clone(
                                entry
                                    .live
                                    .as_ref()
                                    .ok_or_else(|| "desktop_state_corrupt".to_string())?,
                            )
                        };
                        if let UniversalInputAction::KeyChord { ref modifiers, vk } =
                            universal_action
                        {
                            if self.is_kill_switch_engaged() {
                                return Err("kill_switch_engaged".to_string());
                            }
                            live.desktop
                                .deliver_key_chord(hwnd_u64, modifiers, vk)
                                .map_err(|e| format!("window_message_key_chord_failed:{e}"))?;
                        } else {
                            for msg in &encoded {
                                if self.is_kill_switch_engaged() {
                                    return Err("kill_switch_engaged".to_string());
                                }
                                live.desktop
                                    .post_window_message(hwnd_u64, msg.msg, msg.wparam, msg.lparam)
                                    .map_err(|e| format!("window_message_failed:{e}"))?;
                            }
                        }
                    } else if let UniversalInputAction::KeyChord { ref modifiers, vk } =
                        universal_action
                    {
                        if self.is_kill_switch_engaged() {
                            return Err("kill_switch_engaged".to_string());
                        }
                        deliver_key_chord_to_hwnd(hwnd_u64, modifiers, vk)
                            .map_err(|e| format!("window_message_key_chord_failed:{e}"))?;
                    } else {
                        use windows::Win32::Foundation::{HWND, LPARAM, WPARAM};
                        use windows::Win32::UI::WindowsAndMessaging::{IsWindow, PostMessageW};
                        let target = HWND(hwnd_u64 as usize as *mut core::ffi::c_void);
                        if !unsafe { IsWindow(target).as_bool() } {
                            return Err("invalid_hwnd".to_string());
                        }
                        for msg in &encoded {
                            if self.is_kill_switch_engaged() {
                                return Err("kill_switch_engaged".to_string());
                            }
                            unsafe {
                                PostMessageW(
                                    target,
                                    msg.msg,
                                    WPARAM(msg.wparam),
                                    LPARAM(msg.lparam),
                                )
                            }
                            .map_err(|e| format!("post_message_failed:{e}"))?;
                        }
                    }
                }
                "foreground_copilot" => {
                    let interrupt_src = self
                        .session_interrupt_source
                        .lock()
                        .unwrap_or_else(|p| p.into_inner())
                        .clone();
                    let mut copilot =
                        ForegroundCopilotController::new(hwnd_u64, true, interrupt_src.clone());
                    copilot.check_ready().map_err(|e| format!("copilot_blocked:{e}"))?;
                    let lease = WinInputLease {
                        surface_id: format!("hwnd:{hwnd_u64}"),
                        hwnd: hwnd_u64 as isize,
                        expected_incarnation: 1,
                        armed: true,
                    };
                    let mut adapter = WinSendInputAdapter::new(lease, interrupt_src);
                    let expected_mods = WinSendInputAdapter::current_modifier_state();
                    adapter
                        .dispatch_action(
                            WinInputAction::from_universal(universal_action),
                            1,
                            expected_mods,
                        )
                        .map_err(|e| format!("input_dispatch_failed:{e}"))?;
                }
                _ => return Err("invalid_mode".to_string()),
            }

            Ok(json!({
                "ok": true,
                "mode": mode,
                "action": action_str,
                "hwnd": hwnd_json,
                "dispatched": true,
                "preempted": false,
                "abstained": false,
                "encoded_messages": encoded_count,
                "dry_run": false,
            }))
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            let _ = hwnd_u64;
            Err("windows_live_not_enabled".to_string())
        }
    }

    fn status_tuple(&self) -> (u64, usize, u64, u64) {
        let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
        let rev = guard.world.revision();
        let surfaces = guard.surface_count.max(self.arbiter.active_surface_count());
        drop(guard);
        let disjoint_ops = self.arbiter.disjoint_ops();
        let object_ops = self.arbiter.object_ops();
        (rev, surfaces, disjoint_ops, object_ops)
    }

    fn snapshot_tuple(&self) -> (u64, u32, usize, usize, u64) {
        let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
        let rev = guard.world.revision();
        let tile_size = guard.world.tile_size();
        let dirty = guard.world.dirty_tiles().len();
        let surfaces = guard.surface_count.max(self.arbiter.active_surface_count());
        let checksum = guard.checksum;
        (rev, tile_size, dirty, surfaces, checksum)
    }

    fn upsert_surface_inner(
        &self,
        id: u64,
        x: i32,
        y: i32,
        w: u32,
        h: u32,
        visible: bool,
    ) -> (u64, u64, u64) {
        let mut guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
        let sid = SurfaceId(id);
        let is_new = guard.world.surface(sid).is_none();
        let gen = guard.world.upsert_surface(
            sid,
            Rect {
                x,
                y,
                width: w,
                height: h,
            },
            format!("surface-{id}"),
            visible,
        );
        if is_new {
            guard.surface_count += 1;
        }
        guard.last_surface_id = id;
        guard.last_x = x;
        guard.last_y = y;
        let rev = guard.world.revision();
        let checksum = guard.refresh_checksum();
        drop(guard);
        self.ws_cv.notify_all();
        (rev, gen, checksum)
    }

    fn delta_tuple(&self, since_rev: u64) -> (u64, usize, usize, u64, i32, i32, u64, u64) {
        let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
        let rev = guard.world.revision();
        let dirty = guard.world.dirty_tiles().len();
        let surfaces = guard.surface_count;
        let last_id = guard.last_surface_id;
        let last_x = guard.last_x;
        let last_y = guard.last_y;
        let checksum = guard.checksum;
        let updated = u64::from(rev > since_rev);
        (rev, dirty, surfaces, last_id, last_x, last_y, checksum, updated)
    }

    fn router_status_tuple(&self) -> (&'static str, u64, u64, u64, u64, u64) {
        let policy = match self.router.policy() {
            ForegroundStealPolicy::Deny => "deny",
            ForegroundStealPolicy::AllowExplicitOptIn => "allow_explicit_opt_in",
        };
        let pm = self.router_backend.post_message_ops.load(Ordering::Relaxed);
        let uia = self.router_backend.uia_invoke_ops.load(Ordering::Relaxed);
        let bm = self.router_backend.bm_click_ops.load(Ordering::Relaxed);
        let wc = self.router_backend.wm_char_ops.load(Ordering::Relaxed);
        let last_surface = self.router_backend.last_surface_id.load(Ordering::Relaxed);
        (policy, pm, uia, bm, wc, last_surface)
    }

    fn capture_frame_live(&self, hwnd: u64) -> Result<CaptureFrameSummary, String> {
        if self.dry_run {
            return Err("capture_unavailable_dry_run".to_string());
        }
        if hwnd == 0 {
            return Err("invalid_hwnd".to_string());
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            use fractalpus_cul::platform::WinDxgiDuplicationSource;

            self.evict_stale_live_captures();
            let tile_size = {
                let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
                guard.world.tile_size()
            };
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
            let pf = match entry.source.capture_pixels() {
                Ok(pf) => pf,
                Err(e) => {
                    captures.remove(&hwnd);
                    return Err(format!("capture_failed:{e}"));
                }
            };
            let backend = pf.backend.as_str();
            let dirty_rect_count = pf.dirty_rects.len();
            let width = pf.frame.width;
            let height = pf.frame.height;
            let seq = pf.frame.seq;
            let pixel_hash = pf.pixel_hash;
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

    fn dirty_tiles_live(&self, hwnd: u64) -> Result<DirtyTilesSummary, String> {
        if self.dry_run {
            return Err("dirty_tiles_unavailable_dry_run".to_string());
        }
        if hwnd == 0 {
            return Err("invalid_hwnd".to_string());
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            use fractalpus_cul::perception::snapshot::{SurfaceSnapshot, Transform2D};
            use fractalpus_cul::platform::WinDxgiDuplicationSource;

            self.evict_stale_live_captures();
            let tile_size = {
                let guard = self.locked_ws.lock().unwrap_or_else(|p| p.into_inner());
                guard.world.tile_size()
            };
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
            let dirty_tiles = summary
                .dirty_tiles
                .iter()
                .map(|c| [c.col, c.row])
                .collect();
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

    fn json_ok(id: &Value, result: Value) -> (String, bool) {
        let resp = json!({
            "v": IPC_VERSION,
            "id": id,
            "ok": true,
            "result": result,
        });
        (resp.to_string(), false)
    }

    fn json_err(id: &Value, err: &str) -> (String, bool) {
        let resp = json!({
            "v": IPC_VERSION,
            "id": id,
            "ok": false,
            "error": err,
        });
        (resp.to_string(), false)
    }

    fn handle_json_command(&self, raw: &str, req_count: u64) -> (String, bool) {
        let parsed: Value = match serde_json::from_str(raw) {
            Ok(v) => v,
            Err(_) => return Self::json_err(&Value::Null, "invalid_json"),
        };
        let id = parsed.get("id").cloned().unwrap_or(Value::Null);
        let version = parsed.get("v").and_then(|v| v.as_u64());
        if version != Some(IPC_VERSION) {
            return Self::json_err(&id, "unsupported_version");
        }
        let op = match parsed.get("op").and_then(|v| v.as_str()) {
            Some(op) => op,
            None => return Self::json_err(&id, "missing_op"),
        };
        let params = parsed.get("params").unwrap_or(&Value::Null);

        match op {
            "ping" => Self::json_ok(&id, json!({ "pong": true })),
            "status" => {
                let (rev, surfaces, disjoint_ops, object_ops) = self.status_tuple();
                Self::json_ok(
                    &id,
                    json!({
                        "rev": rev,
                        "surfaces": surfaces,
                        "disjoint_ops": disjoint_ops,
                        "object_ops": object_ops,
                        "requests": req_count,
                        "dry_run": self.dry_run,
                    }),
                )
            }
            "snapshot" => {
                let (rev, tile_size, dirty, surfaces, checksum) = self.snapshot_tuple();
                Self::json_ok(
                    &id,
                    json!({
                        "rev": rev,
                        "tile_size": tile_size,
                        "dirty": dirty,
                        "surfaces": surfaces,
                        "checksum": checksum,
                    }),
                )
            }
            "upsert_surface" => {
                let (surf_id, x, y, w, h, visible) = match (
                    params.get("id").and_then(|v| v.as_u64()),
                    params
                        .get("x")
                        .and_then(|v| v.as_i64())
                        .and_then(|n| i32::try_from(n).ok()),
                    params
                        .get("y")
                        .and_then(|v| v.as_i64())
                        .and_then(|n| i32::try_from(n).ok()),
                    params
                        .get("w")
                        .and_then(|v| v.as_u64())
                        .and_then(|n| u32::try_from(n).ok()),
                    params
                        .get("h")
                        .and_then(|v| v.as_u64())
                        .and_then(|n| u32::try_from(n).ok()),
                    params.get("visible").and_then(|v| v.as_bool()),
                ) {
                    (Some(a), Some(b), Some(c), Some(d), Some(e), Some(f)) => (a, b, c, d, e, f),
                    _ => return Self::json_err(&id, "bad_args"),
                };
                let (rev, gen, checksum) = self.upsert_surface_inner(surf_id, x, y, w, h, visible);
                Self::json_ok(
                    &id,
                    json!({
                        "rev": rev,
                        "gen": gen,
                        "checksum": checksum,
                    }),
                )
            }
            "delta" => {
                let since_rev = params
                    .get("since_rev")
                    .and_then(|v| v.as_u64())
                    .unwrap_or(0);
                let (rev, dirty, surfaces, last_id, last_x, last_y, checksum, updated) =
                    self.delta_tuple(since_rev);
                Self::json_ok(
                    &id,
                    json!({
                        "rev": rev,
                        "base": since_rev,
                        "dirty": dirty,
                        "surfaces": surfaces,
                        "last_id": last_id,
                        "last_x": last_x,
                        "last_y": last_y,
                        "checksum": checksum,
                        "updated": updated,
                    }),
                )
            }
            "router_status" => {
                let (policy, pm, uia, bm, wc, last_surface) = self.router_status_tuple();
                Self::json_ok(
                    &id,
                    json!({
                        "policy": policy,
                        "post_message_ops": pm,
                        "uia_invoke_ops": uia,
                        "bm_click_ops": bm,
                        "wm_char_ops": wc,
                        "last_surface": last_surface,
                        "dry_run": self.dry_run,
                    }),
                )
            }
            "route_action" => {
                let surface_id = match params.get("surface_id").and_then(|v| v.as_u64()) {
                    Some(v) => v,
                    None => return Self::json_err(&id, "bad_args"),
                };
                let action = match params.get("action").and_then(|v| v.as_str()) {
                    Some(a) if !a.is_empty() => a,
                    _ => return Self::json_err(&id, "bad_args"),
                };
                let opt_in = params
                    .get("opt_in")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false);
                let mut req = RouteRequest::new(surface_id, action);
                if opt_in {
                    req = req.with_foreground_steal_opt_in();
                }
                match self.router.route(&req) {
                    Ok(outcome) => {
                        let ch = match outcome.channel {
                            ActionChannelKind::PostMessageW => "post_message_w",
                            ActionChannelKind::UiaInvokePattern => "uia_invoke_pattern",
                        };
                        Self::json_ok(
                            &id,
                            json!({
                                "channel": ch,
                                "surface": surface_id,
                                "action": action,
                                "fallback": u8::from(outcome.fallback_used),
                            }),
                        )
                    }
                    Err(err) => Self::json_err(&id, &format!("route_failed:{err}")),
                }
            }
            "post_message" => {
                let surface_id = match params.get("surface_id").and_then(|v| v.as_u64()) {
                    Some(v) => v,
                    None => return Self::json_err(&id, "bad_args"),
                };
                let msg = match params.get("msg").and_then(|v| v.as_str()) {
                    Some(m) => m,
                    None => return Self::json_err(&id, "bad_args"),
                };
                match msg {
                    "BM_CLICK" => {
                        let req = RouteRequest::new(surface_id, "bm_click");
                        match self.router.route(&req) {
                            Ok(outcome) => {
                                let ch = match outcome.channel {
                                    ActionChannelKind::PostMessageW => "post_message_w",
                                    ActionChannelKind::UiaInvokePattern => "uia_invoke_pattern",
                                };
                                Self::json_ok(
                                    &id,
                                    json!({
                                        "channel": ch,
                                        "surface": surface_id,
                                        "msg": "BM_CLICK",
                                        "code": BM_CLICK,
                                        "fallback": u8::from(outcome.fallback_used),
                                    }),
                                )
                            }
                            Err(err) => Self::json_err(&id, &format!("route_failed:{err}")),
                        }
                    }
                    "WM_CHAR" => {
                        let char_code = match params.get("arg") {
                            Some(Value::Number(n)) => match n.as_u64().and_then(|v| u32::try_from(v).ok()) {
                                Some(c) => c,
                                None => return Self::json_err(&id, "bad_args"),
                            },
                            Some(Value::String(s)) => {
                                if let Ok(code) = s.parse::<u32>() {
                                    code
                                } else {
                                    let mut chars = s.chars();
                                    match (chars.next(), chars.next()) {
                                        (Some(c), None) => c as u32,
                                        _ => return Self::json_err(&id, "bad_args"),
                                    }
                                }
                            }
                            _ => return Self::json_err(&id, "bad_args"),
                        };
                        let req = RouteRequest::new(surface_id, format!("wm_char:{char_code}"));
                        match self.router.route(&req) {
                            Ok(outcome) => {
                                let ch = match outcome.channel {
                                    ActionChannelKind::PostMessageW => "post_message_w",
                                    ActionChannelKind::UiaInvokePattern => "uia_invoke_pattern",
                                };
                                Self::json_ok(
                                    &id,
                                    json!({
                                        "channel": ch,
                                        "surface": surface_id,
                                        "msg": "WM_CHAR",
                                        "code": WM_CHAR,
                                        "char_code": char_code,
                                        "fallback": u8::from(outcome.fallback_used),
                                    }),
                                )
                            }
                            Err(err) => Self::json_err(&id, &format!("route_failed:{err}")),
                        }
                    }
                    _ => Self::json_err(&id, "unsupported_msg"),
                }
            }
            "capture_frame" => {
                let hwnd = match params
                    .get("hwnd")
                    .or_else(|| params.get("surface_id"))
                    .and_then(|v| v.as_u64())
                {
                    Some(h) => h,
                    None => return Self::json_err(&id, "bad_args"),
                };
                match self.capture_frame_live(hwnd) {
                    Ok(summary) => Self::json_ok(
                        &id,
                        json!({
                            "hwnd": summary.hwnd,
                            "width": summary.width,
                            "height": summary.height,
                            "seq": summary.seq,
                            "pixel_hash": summary.pixel_hash,
                            "backend": summary.backend,
                            "dirty_rect_count": summary.dirty_rect_count,
                        }),
                    ),
                    Err(err) => Self::json_err(&id, &err),
                }
            }
            "dirty_tiles" => {
                let hwnd = match params
                    .get("hwnd")
                    .or_else(|| params.get("surface_id"))
                    .and_then(|v| v.as_u64())
                {
                    Some(h) => h,
                    None => return Self::json_err(&id, "bad_args"),
                };
                match self.dirty_tiles_live(hwnd) {
                    Ok(summary) => Self::json_ok(
                        &id,
                        json!({
                            "hwnd": summary.hwnd,
                            "generation": summary.generation,
                            "total_tiles": summary.total_tiles,
                            "dirty_count": summary.dirty_tiles.len(),
                            "skipped_tiles": summary.skipped_tiles,
                            "dirty_tiles": summary.dirty_tiles,
                        }),
                    ),
                    Err(err) => Self::json_err(&id, &err),
                }
            }
            "desktop_capabilities" => {
                let caps = self.desktop_capabilities_inner();
                match serde_json::to_value(caps) {
                    Ok(val) => Self::json_ok(&id, val),
                    Err(e) => Self::json_err(&id, &format!("serialize_failed:{e}")),
                }
            }
            "desktop_create" => {
                let (lease_id, reason, ttl_ms) = match (
                    params.get("lease_id").and_then(|v| v.as_str()),
                    params.get("reason").and_then(|v| v.as_str()),
                    params.get("ttl_ms").and_then(|v| v.as_u64()),
                ) {
                    (Some(l), Some(r), Some(t)) => (l, r, t),
                    _ => return Self::json_err(&id, "bad_args"),
                };
                match self.desktop_create_inner(lease_id, reason, ttl_ms) {
                    Ok(val) => Self::json_ok(&id, val),
                    Err(err) => Self::json_err(&id, &err),
                }
            }
            "desktop_spawn" => {
                let desktop_name = match params.get("desktop_name").and_then(|v| v.as_str()) {
                    Some(d) => d,
                    None => return Self::json_err(&id, "bad_args"),
                };
                let executable = match params.get("executable").and_then(|v| v.as_str()) {
                    Some(e) => e,
                    None => return Self::json_err(&id, "bad_args"),
                };
                let args = match params.get("args") {
                    None | Some(Value::Null) => Vec::new(),
                    Some(Value::Array(arr)) => {
                        let mut out = Vec::with_capacity(arr.len());
                        for item in arr {
                            match item.as_str() {
                                Some(s) => out.push(s.to_string()),
                                None => return Self::json_err(&id, "bad_args"),
                            }
                        }
                        out
                    }
                    Some(_) => return Self::json_err(&id, "bad_args"),
                };
                let working_dir = match params.get("working_dir") {
                    None | Some(Value::Null) => None,
                    Some(Value::String(s)) => Some(s.clone()),
                    Some(_) => return Self::json_err(&id, "bad_args"),
                };
                let wait_for_window_ms = params
                    .get("wait_for_window_ms")
                    .and_then(|v| v.as_u64())
                    .unwrap_or(DEFAULT_WAIT_FOR_WINDOW_MS);
                match self.desktop_spawn_inner(
                    desktop_name,
                    executable,
                    args,
                    working_dir,
                    wait_for_window_ms,
                ) {
                    Ok(val) => Self::json_ok(&id, val),
                    Err(err) => Self::json_err(&id, &err),
                }
            }
            "desktop_windows" => {
                let desktop_name = match params.get("desktop_name").and_then(|v| v.as_str()) {
                    Some(d) => d,
                    None => return Self::json_err(&id, "bad_args"),
                };
                match self.desktop_windows_inner(desktop_name) {
                    Ok(val) => Self::json_ok(&id, val),
                    Err(err) => Self::json_err(&id, &err),
                }
            }
            "active_windows" => {
                let title_contains = params
                    .get("title_contains")
                    .and_then(|v| v.as_str());
                let pid = match params.get("pid") {
                    None | Some(Value::Null) => None,
                    Some(v) => match v.as_u64().and_then(|n| u32::try_from(n).ok()) {
                        Some(p) => Some(p),
                        None => return Self::json_err(&id, "bad_args"),
                    },
                };
                match self.active_windows_inner(title_contains, pid) {
                    Ok(val) => Self::json_ok(&id, val),
                    Err(err) => Self::json_err(&id, &err),
                }
            }
            "desktop_capture" => {
                let (desktop_name, hwnd) = match (
                    params.get("desktop_name").and_then(|v| v.as_str()),
                    params.get("hwnd").and_then(|v| v.as_u64()),
                ) {
                    (Some(d), Some(h)) => (d, h),
                    _ => return Self::json_err(&id, "bad_args"),
                };
                let output_png_path = params
                    .get("output_png_path")
                    .and_then(|v| v.as_str());
                match self.desktop_capture_inner(desktop_name, hwnd, output_png_path) {
                    Ok(val) => Self::json_ok(&id, val),
                    Err(err) => Self::json_err(&id, &err),
                }
            }
            "desktop_uia_probe" => {
                let (desktop_name, hwnd) = match (
                    params.get("desktop_name").and_then(|v| v.as_str()),
                    params.get("hwnd").and_then(|v| v.as_u64()),
                ) {
                    (Some(d), Some(h)) => (d, h),
                    _ => return Self::json_err(&id, "bad_args"),
                };
                let max_elements = match params.get("max_elements") {
                    None | Some(Value::Null) => usize::MAX,
                    Some(v) => match v.as_u64().and_then(|n| usize::try_from(n).ok()) {
                        Some(m) => m,
                        None => return Self::json_err(&id, "bad_args"),
                    },
                };
                let timeout_ms = params
                    .get("timeout_ms")
                    .and_then(|v| v.as_u64())
                    .unwrap_or(DEFAULT_UIA_TIMEOUT_MS);
                match self.desktop_uia_probe_inner(desktop_name, hwnd, max_elements, timeout_ms) {
                    Ok(val) => Self::json_ok(&id, val),
                    Err(err) => Self::json_err(&id, &err),
                }
            }
            "uia_invoke" | "uia_set_value" | "uia_toggle" => {
                match self.desktop_uia_op_inner(op, params) {
                    Ok(val) => Self::json_ok(&id, val),
                    Err(err) => Self::json_err(&id, &err),
                }
            }
            "desktop_close" => {
                let desktop_name = match params.get("desktop_name").and_then(|v| v.as_str()) {
                    Some(d) => d,
                    None => return Self::json_err(&id, "bad_args"),
                };
                match self.desktop_close_inner(desktop_name) {
                    Ok(val) => Self::json_ok(&id, val),
                    Err(err) => Self::json_err(&id, &err),
                }
            }
            "watchable_inspect" => {
                let hwnd = match params.get("hwnd").and_then(|v| v.as_u64()) {
                    Some(h) => h,
                    None => return Self::json_err(&id, "bad_args"),
                };
                match self.watchable_inspect_inner(hwnd) {
                    Ok(info) => match serde_json::to_value(info) {
                        Ok(val) => Self::json_ok(&id, val),
                        Err(e) => Self::json_err(&id, &format!("serialize_failed:{e}")),
                    },
                    Err(err) => Self::json_err(&id, &err),
                }
            }
            "watchable_move" => {
                let (hwnd, desktop_guid) = match (
                    params.get("hwnd").and_then(|v| v.as_u64()),
                    params.get("desktop_guid").and_then(|v| v.as_str()),
                ) {
                    (Some(h), Some(g)) => (h, g),
                    _ => return Self::json_err(&id, "bad_args"),
                };
                match self.watchable_move_inner(hwnd, desktop_guid) {
                    Ok(val) => Self::json_ok(&id, val),
                    Err(err) => Self::json_err(&id, &err),
                }
            }
            "input_dispatch" => match self.input_dispatch_inner(params) {
                Ok(val) => Self::json_ok(&id, val),
                Err(err) => Self::json_err(&id, &err),
            },
            "tier_contract_info" => {
                let engine = self.tier_contract.lock().unwrap_or_else(|p| p.into_inner());
                Self::json_ok(&id, engine.contract_info())
            }
            "tier_a_actuate" => {
                let ks = self.is_kill_switch_engaged();
                let mut engine = self.tier_contract.lock().unwrap_or_else(|p| p.into_inner());
                match engine.tier_a_actuate(params, ks, self.dry_run) {
                    Ok(v) => Self::json_ok(&id, v),
                    Err(e) => Self::json_err(&id, &e),
                }
            }
            "tier_b_confirm" => {
                let ks = self.is_kill_switch_engaged();
                let mut engine = self.tier_contract.lock().unwrap_or_else(|p| p.into_inner());
                match engine.tier_b_confirm(params, ks) {
                    Ok(v) => Self::json_ok(&id, v),
                    Err(e) => Self::json_err(&id, &e),
                }
            }
            "tier_b_actuate" => {
                let ks = self.is_kill_switch_engaged();
                let mut engine = self.tier_contract.lock().unwrap_or_else(|p| p.into_inner());
                match engine.tier_b_actuate(params, ks, self.dry_run) {
                    Ok(v) => Self::json_ok(&id, v),
                    Err(e) => Self::json_err(&id, &e),
                }
            }
            "tier_b_revoke" => {
                let mut engine = self.tier_contract.lock().unwrap_or_else(|p| p.into_inner());
                match engine.tier_b_revoke(params) {
                    Ok(v) => Self::json_ok(&id, v),
                    Err(e) => Self::json_err(&id, &e),
                }
            }
            "perception_batch_diff" => {
                let surface_id = match params.get("surface_id").and_then(|v| v.as_u64()) {
                    Some(v) => v,
                    None => return Self::json_err(&id, "bad_args:missing_surface_id"),
                };
                let tile_size = match params.get("tile_size") {
                    None | Some(Value::Null) => 64u32,
                    Some(v) => match v.as_u64().and_then(|n| u32::try_from(n).ok()) {
                        Some(ts) => ts,
                        None => return Self::json_err(&id, "bad_args:invalid_tile_size"),
                    },
                };
                let max_hamming = match params.get("max_hamming") {
                    None | Some(Value::Null) => 4u32,
                    Some(v) => match v.as_u64().and_then(|n| u32::try_from(n).ok()) {
                        Some(mh) => mh,
                        None => return Self::json_err(&id, "bad_args:invalid_max_hamming"),
                    },
                };

                let (width, height, pixels): (u32, u32, Vec<u8>) =
                    if let Some(b64) = params.get("pixels_rgba_b64").and_then(|v| v.as_str()) {
                        let w = match params
                            .get("width")
                            .and_then(|v| v.as_u64())
                            .and_then(|n| u32::try_from(n).ok())
                        {
                            Some(v) => v,
                            None => return Self::json_err(&id, "bad_args:missing_width"),
                        };
                        let h = match params
                            .get("height")
                            .and_then(|v| v.as_u64())
                            .and_then(|n| u32::try_from(n).ok())
                        {
                            Some(v) => v,
                            None => return Self::json_err(&id, "bad_args:missing_height"),
                        };
                        let px = match fractalpus_cul::perception::fast_path::decode_base64(b64) {
                            Ok(bytes) => bytes,
                            Err(e) => return Self::json_err(&id, &format!("bad_args:{e}")),
                        };
                        (w, h, px)
                    } else if let Some(hex) = params.get("pixels_hex").and_then(|v| v.as_str()) {
                        let w = match params
                            .get("width")
                            .and_then(|v| v.as_u64())
                            .and_then(|n| u32::try_from(n).ok())
                        {
                            Some(v) => v,
                            None => return Self::json_err(&id, "bad_args:missing_width"),
                        };
                        let h = match params
                            .get("height")
                            .and_then(|v| v.as_u64())
                            .and_then(|n| u32::try_from(n).ok())
                        {
                            Some(v) => v,
                            None => return Self::json_err(&id, "bad_args:missing_height"),
                        };
                        let px = match fractalpus_cul::perception::fast_path::decode_hex(hex) {
                            Ok(bytes) => bytes,
                            Err(e) => return Self::json_err(&id, &format!("bad_args:{e}")),
                        };
                        (w, h, px)
                    } else if let Some(_hwnd) = params.get("hwnd").and_then(|v| v.as_u64()) {
                        if self.dry_run {
                            return Self::json_err(&id, "dry_run_mode_no_live_capture");
                        }
                        #[cfg(all(windows, feature = "windows_live"))]
                        {
                            if _hwnd == 0 {
                                return Self::json_err(&id, "invalid_hwnd");
                            }
                            use fractalpus_cul::platform::WinDxgiDuplicationSource;
                            let mut source = match WinDxgiDuplicationSource::new_for_hwnd(
                                format!("hwnd:{_hwnd}"),
                                _hwnd as isize,
                                1,
                            ) {
                                Ok(s) => s,
                                Err(_) => return Self::json_err(&id, "invalid_hwnd"),
                            };
                            let pf = match source.capture_pixels() {
                                Ok(pf) => pf,
                                Err(e) => {
                                    return Self::json_err(&id, &format!("capture_failed:{e}"))
                                }
                            };
                            let mut rgba = pf.bgra_pixels;
                            for chunk in rgba.chunks_exact_mut(4) {
                                chunk.swap(0, 2);
                            }
                            (pf.frame.width, pf.frame.height, rgba)
                        }
                        #[cfg(not(all(windows, feature = "windows_live")))]
                        {
                            return Self::json_err(&id, "windows_live_feature_disabled");
                        }
                    } else {
                        return Self::json_err(&id, "bad_args:missing_pixels");
                    };

                let mut engine = self.batch_dhash.lock().unwrap_or_else(|p| p.into_inner());
                match engine.diff_frame(surface_id, width, height, &pixels, tile_size, max_hamming)
                {
                    Ok(res) => match serde_json::to_value(res) {
                        Ok(val) => Self::json_ok(&id, val),
                        Err(e) => Self::json_err(&id, &format!("serialize_failed:{e}")),
                    },
                    Err(e) => Self::json_err(&id, &e),
                }
            }
            "axtree_delta" => {
                let surface_id = match params.get("surface_id").and_then(|v| v.as_u64()) {
                    Some(v) => v,
                    None => return Self::json_err(&id, "bad_args:missing_surface_id"),
                };
                let nodes = match fractalpus_cul::perception::fast_path::parse_ax_nodes(
                    params.get("nodes").unwrap_or(&Value::Null),
                ) {
                    Ok(n) => n,
                    Err(e) => return Self::json_err(&id, &format!("bad_args:{e}")),
                };
                let mut engine = self.axtree_delta.lock().unwrap_or_else(|p| p.into_inner());
                let res = engine.diff_nodes(surface_id, nodes);
                match serde_json::to_value(res) {
                    Ok(val) => Self::json_ok(&id, val),
                    Err(e) => Self::json_err(&id, &format!("serialize_failed:{e}")),
                }
            }
            "shutdown" => {
                self.shutdown.store(true, Ordering::Release);
                let _ = self.cleanup_managed_desktops();
                self.ws_cv.notify_all();
                let (resp, _) = Self::json_ok(&id, json!({ "bye": true }));
                (resp, true)
            }
            _ => Self::json_err(&id, "unknown_op"),
        }
    }

    pub fn handle_command(&self, raw: &str) -> (String, bool) {
        let cmd = raw.trim();
        let req_count = self.requests_served.fetch_add(1, Ordering::Relaxed) + 1;

        if cmd.starts_with('{') {
            return self.handle_json_command(cmd, req_count);
        }

        match cmd {
            "PING" => ("PONG".to_string(), false),
            "STATUS" => {
                let (rev, surfaces, disjoint_ops, object_ops) = self.status_tuple();
                (
                    format!(
                        "OK rev={rev} surfaces={surfaces} disjoint_ops={disjoint_ops} object_ops={object_ops} requests={req_count}"
                    ),
                    false,
                )
            }
            "SNAPSHOT" => {
                let (rev, tile_size, dirty, surfaces, _checksum) = self.snapshot_tuple();
                (
                    format!(
                        "OK rev={rev} tile_size={tile_size} dirty={dirty} surfaces={surfaces}"
                    ),
                    false,
                )
            }
            "ROUTER_STATUS" => {
                let (policy, pm, uia, bm, wc, last_surface) = self.router_status_tuple();
                (
                    format!(
                        "OK policy={policy} post_message_ops={pm} uia_invoke_ops={uia} bm_click_ops={bm} wm_char_ops={wc} last_surface={last_surface}"
                    ),
                    false,
                )
            }
            "SHUTDOWN" => {
                self.shutdown.store(true, Ordering::Release);
                let _ = self.cleanup_managed_desktops();
                self.ws_cv.notify_all();
                ("OK BYE".to_string(), true)
            }
            _ => {
                let mut parts = cmd.split_whitespace();
                match parts.next() {
                    Some("UPSERT_SURFACE") => {
                        let (id, x, y, w, h, visible) = match (
                            parts.next().and_then(|s| s.parse::<u64>().ok()),
                            parts.next().and_then(|s| s.parse::<i32>().ok()),
                            parts.next().and_then(|s| s.parse::<i32>().ok()),
                            parts.next().and_then(|s| s.parse::<u32>().ok()),
                            parts.next().and_then(|s| s.parse::<u32>().ok()),
                            parts.next().and_then(|s| s.parse::<bool>().ok()),
                        ) {
                            (Some(id), Some(x), Some(y), Some(w), Some(h), Some(visible)) => {
                                (id, x, y, w, h, visible)
                            }
                            _ => return ("ERR BAD_ARGS".to_string(), false),
                        };
                        let (rev, gen, checksum) = self.upsert_surface_inner(id, x, y, w, h, visible);
                        (
                            format!("OK rev={rev} gen={gen} checksum={checksum}"),
                            false,
                        )
                    }
                    Some("DELTA") => {
                        let since_rev = match parts.next().and_then(|s| s.parse::<u64>().ok()) {
                            Some(r) => r,
                            None => return ("ERR BAD_ARGS".to_string(), false),
                        };
                        let (rev, dirty, surfaces, last_id, last_x, last_y, checksum, updated) =
                            self.delta_tuple(since_rev);
                        (
                            format!(
                                "OK rev={rev} base={since_rev} dirty={dirty} surfaces={surfaces} last_id={last_id} last_x={last_x} last_y={last_y} checksum={checksum} updated={updated}"
                            ),
                            false,
                        )
                    }
                    Some("ROUTE_ACTION") => {
                        let surface_id = match parts.next().and_then(|s| s.parse::<u64>().ok()) {
                            Some(id) => id,
                            None => return ("ERR BAD_ARGS".to_string(), false),
                        };
                        let action = match parts.next() {
                            Some(a) if !a.is_empty() => a,
                            _ => return ("ERR BAD_ARGS".to_string(), false),
                        };
                        let opt_in = match parts.next() {
                            None => false,
                            Some(s) => match s.parse::<bool>() {
                                Ok(b) => b,
                                Err(_) => return ("ERR BAD_ARGS".to_string(), false),
                            },
                        };
                        if parts.next().is_some() {
                            return ("ERR BAD_ARGS".to_string(), false);
                        }
                        let mut req = RouteRequest::new(surface_id, action);
                        if opt_in {
                            req = req.with_foreground_steal_opt_in();
                        }
                        match self.router.route(&req) {
                            Ok(outcome) => {
                                let ch = match outcome.channel {
                                    ActionChannelKind::PostMessageW => "post_message_w",
                                    ActionChannelKind::UiaInvokePattern => "uia_invoke_pattern",
                                };
                                let fallback = u8::from(outcome.fallback_used);
                                (
                                    format!(
                                        "OK channel={ch} surface={surface_id} action={action} fallback={fallback}"
                                    ),
                                    false,
                                )
                            }
                            Err(err) => (format!("ERR ROUTE_FAILED {err}"), false),
                        }
                    }
                    Some("POST_MESSAGE") => {
                        let surface_id = match parts.next().and_then(|s| s.parse::<u64>().ok()) {
                            Some(id) => id,
                            None => return ("ERR BAD_ARGS".to_string(), false),
                        };
                        let msg = match parts.next() {
                            Some(m) => m,
                            None => return ("ERR BAD_ARGS".to_string(), false),
                        };
                        match msg {
                            "BM_CLICK" => {
                                if parts.next().is_some() {
                                    return ("ERR BAD_ARGS".to_string(), false);
                                }
                                let req = RouteRequest::new(surface_id, "bm_click");
                                match self.router.route(&req) {
                                    Ok(outcome) => {
                                        let ch = match outcome.channel {
                                            ActionChannelKind::PostMessageW => "post_message_w",
                                            ActionChannelKind::UiaInvokePattern => {
                                                "uia_invoke_pattern"
                                            }
                                        };
                                        let fallback = u8::from(outcome.fallback_used);
                                        (
                                            format!(
                                                "OK channel={ch} surface={surface_id} msg=BM_CLICK code={BM_CLICK} fallback={fallback}"
                                            ),
                                            false,
                                        )
                                    }
                                    Err(err) => (format!("ERR ROUTE_FAILED {err}"), false),
                                }
                            }
                            "WM_CHAR" => {
                                let raw_arg = match parts.next() {
                                    Some(a) if !a.is_empty() => a,
                                    _ => return ("ERR BAD_ARGS".to_string(), false),
                                };
                                if parts.next().is_some() {
                                    return ("ERR BAD_ARGS".to_string(), false);
                                }
                                let char_code = if let Ok(code) = raw_arg.parse::<u32>() {
                                    code
                                } else {
                                    let mut chars = raw_arg.chars();
                                    match (chars.next(), chars.next()) {
                                        (Some(c), None) => c as u32,
                                        _ => return ("ERR BAD_ARGS".to_string(), false),
                                    }
                                };
                                let req =
                                    RouteRequest::new(surface_id, format!("wm_char:{char_code}"));
                                match self.router.route(&req) {
                                    Ok(outcome) => {
                                        let ch = match outcome.channel {
                                            ActionChannelKind::PostMessageW => "post_message_w",
                                            ActionChannelKind::UiaInvokePattern => {
                                                "uia_invoke_pattern"
                                            }
                                        };
                                        let fallback = u8::from(outcome.fallback_used);
                                        (
                                            format!(
                                                "OK channel={ch} surface={surface_id} msg=WM_CHAR code={WM_CHAR} char_code={char_code} fallback={fallback}"
                                            ),
                                            false,
                                        )
                                    }
                                    Err(err) => (format!("ERR ROUTE_FAILED {err}"), false),
                                }
                            }
                            _ => ("ERR UNSUPPORTED_MSG".to_string(), false),
                        }
                    }
                    _ => ("ERR UNKNOWN_CMD".to_string(), false),
                }
            }
        }
    }
}

/// Handle a single TCP client connection until EOF or `SHUTDOWN`.
fn handle_client(stream: TcpStream, state: Arc<DaemonState>, local_addr: SocketAddr) {
    let _ = stream.set_nodelay(true);
    let mut writer = match stream.try_clone() {
        Ok(s) => s,
        Err(_) => return,
    };
    let mut reader = BufReader::new(stream);
    let mut line = String::with_capacity(64);

    loop {
        line.clear();
        match reader.read_line(&mut line) {
            Ok(0) | Err(_) => break,
            Ok(_) => {
                let (reply, should_shutdown) = state.handle_command(&line);
                if writeln!(writer, "{reply}").is_err() || writer.flush().is_err() {
                    break;
                }
                if should_shutdown {
                    // Wake the blocking accept() call so the server exits promptly.
                    let _ = TcpStream::connect_timeout(&local_addr, Duration::from_millis(50));
                    break;
                }
            }
        }
    }
}

/// Start a resident TCP loopback server bound to `bind_addr` in dry-run mode.
/// Returns the bound `SocketAddr`, shared `DaemonState`, and server thread handle.
pub fn spawn_server_dry_run(
    bind_addr: &str,
) -> io::Result<(SocketAddr, Arc<DaemonState>, thread::JoinHandle<()>)> {
    let listener = TcpListener::bind(bind_addr)?;
    let local_addr = listener.local_addr()?;
    let state = Arc::new(DaemonState::new_dry_run(DEFAULT_TILE_SIZE));
    let server_state = Arc::clone(&state);

    let handle = thread::spawn(move || {
        for incoming in listener.incoming() {
            if server_state.shutdown.load(Ordering::Acquire) {
                break;
            }
            let stream = match incoming {
                Ok(s) => s,
                Err(_) => continue,
            };
            if server_state.shutdown.load(Ordering::Acquire) {
                break;
            }
            let client_state = Arc::clone(&server_state);
            thread::spawn(move || handle_client(stream, client_state, local_addr));
        }
    });

    Ok((local_addr, state, handle))
}

/// Start a resident TCP loopback server bound to `bind_addr` (safe dry-run default).
pub fn spawn_server(
    bind_addr: &str,
) -> io::Result<(SocketAddr, Arc<DaemonState>, thread::JoinHandle<()>)> {
    spawn_server_dry_run(bind_addr)
}

/// Run a persistent TCP loopback server in the current thread.
fn run_server(bind_addr: &str, dry_run: bool, kill_switch_path: Option<PathBuf>) -> io::Result<()> {
    let listener = TcpListener::bind(bind_addr)?;
    let local_addr = listener.local_addr()?;
    let state = Arc::new(DaemonState::new_with_mode(DEFAULT_TILE_SIZE, dry_run));
    state.set_kill_switch_path(kill_switch_path);
    println!("culd listening on {local_addr}");
    let _ = io::stdout().flush();

    for incoming in listener.incoming() {
        if state.shutdown.load(Ordering::Acquire) {
            break;
        }
        let stream = match incoming {
            Ok(s) => s,
            Err(_) => continue,
        };
        if state.shutdown.load(Ordering::Acquire) {
            break;
        }
        let client_state = Arc::clone(&state);
        thread::spawn(move || handle_client(stream, client_state, local_addr));
    }

    let _ = state.cleanup_managed_desktops();
    Ok(())
}

/// Run a Windows Named Pipe JSON-lines server in the current thread.
#[cfg(all(windows, feature = "windows_live"))]
fn run_pipe_server(
    pipe_name: &str,
    dry_run: bool,
    kill_switch_path: Option<PathBuf>,
) -> io::Result<()> {
    use windows::core::PCWSTR;
    use windows::Win32::Foundation::{
        CloseHandle, ERROR_PIPE_CONNECTED, HANDLE, INVALID_HANDLE_VALUE,
    };
    use windows::Win32::Storage::FileSystem::{ReadFile, WriteFile, PIPE_ACCESS_DUPLEX};
    use windows::Win32::System::Pipes::{
        ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, PIPE_READMODE_BYTE,
        PIPE_TYPE_BYTE, PIPE_UNLIMITED_INSTANCES, PIPE_WAIT,
    };

    let wide_name: Vec<u16> = pipe_name.encode_utf16().chain(std::iter::once(0)).collect();
    let state = Arc::new(DaemonState::new_with_mode(DEFAULT_TILE_SIZE, dry_run));
    state.set_kill_switch_path(kill_switch_path);
    println!("culd listening on {pipe_name}");
    let _ = io::stdout().flush();

    while !state.shutdown.load(Ordering::Acquire) {
        let pipe_handle: HANDLE = unsafe {
            CreateNamedPipeW(
                PCWSTR(wide_name.as_ptr()),
                PIPE_ACCESS_DUPLEX,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
                PIPE_UNLIMITED_INSTANCES,
                65_536,
                65_536,
                0,
                None,
            )
        };
        if pipe_handle == INVALID_HANDLE_VALUE {
            return Err(io::Error::last_os_error());
        }

        let connected = match unsafe { ConnectNamedPipe(pipe_handle, None) } {
            Ok(()) => true,
            Err(err) => err.code() == ERROR_PIPE_CONNECTED.to_hresult(),
        };
        if !connected {
            unsafe {
                let _ = CloseHandle(pipe_handle);
            }
            continue;
        }

        let client_state = Arc::clone(&state);
        let raw_handle = pipe_handle.0 as usize;
        thread::spawn(move || {
            let handle = HANDLE(raw_handle as *mut core::ffi::c_void);
            let mut pending: Vec<u8> = Vec::with_capacity(4096);
            let mut chunk = [0u8; 4096];

            loop {
                let mut bytes_read: u32 = 0;
                let ok = unsafe { ReadFile(handle, Some(&mut chunk), Some(&mut bytes_read), None) };
                if ok.is_err() || bytes_read == 0 {
                    break;
                }
                pending.extend_from_slice(&chunk[..bytes_read as usize]);

                while let Some(pos) = pending.iter().position(|&b| b == b'\n') {
                    let line_bytes: Vec<u8> = pending.drain(..=pos).collect();
                    let line = String::from_utf8_lossy(&line_bytes);
                    let (reply, should_shutdown) = client_state.handle_command(&line);
                    let out = format!("{reply}\n");
                    let mut written: u32 = 0;
                    if unsafe { WriteFile(handle, Some(out.as_bytes()), Some(&mut written), None) }
                        .is_err()
                    {
                        break;
                    }
                    if should_shutdown {
                        unsafe {
                            let _ = DisconnectNamedPipe(handle);
                            let _ = CloseHandle(handle);
                        }
                        return;
                    }
                }
            }

            unsafe {
                let _ = DisconnectNamedPipe(handle);
                let _ = CloseHandle(handle);
            }
        });
    }

    Ok(())
}

/// Benchmark metrics from a real OS TCP loopback round-trip run.
#[derive(Debug, Clone, Copy)]
pub struct BenchResult {
    pub iterations: usize,
    pub total_ms: f64,
    pub p50_us: f64,
    pub p95_us: f64,
    pub p99_us: f64,
    pub hz: f64,
}

fn percentile(sorted: &[u64], pct: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let idx = (((sorted.len() - 1) as f64) * pct).round() as usize;
    sorted[idx.min(sorted.len() - 1)] as f64 / 1000.0
}

/// Execute `iterations` real OS TCP loopback `PING` round-trips against an
/// in-process `culd` server bound to `127.0.0.1:0`, then cleanly shut it down.
pub fn run_bench(iterations: usize) -> io::Result<BenchResult> {
    let (addr, _state, handle) = spawn_server_dry_run(DEFAULT_BIND)?;
    let stream = TcpStream::connect(addr)?;
    stream.set_nodelay(true)?;
    let mut writer = stream.try_clone()?;
    let mut reader = BufReader::new(stream);
    let mut reply = String::with_capacity(64);

    // Warm-up to stabilize OS loopback buffers.
    for _ in 0..64 {
        writer.write_all(b"PING\n")?;
        writer.flush()?;
        reply.clear();
        reader.read_line(&mut reply)?;
        if reply.trim() != "PONG" {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("unexpected warmup reply: {reply:?}"),
            ));
        }
    }

    let mut samples_ns = Vec::with_capacity(iterations);
    let total_start = Instant::now();
    for _ in 0..iterations {
        let t0 = Instant::now();
        writer.write_all(b"PING\n")?;
        writer.flush()?;
        reply.clear();
        reader.read_line(&mut reply)?;
        let elapsed_ns = t0.elapsed().as_nanos() as u64;
        if reply.trim() != "PONG" {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("unexpected reply: {reply:?}"),
            ));
        }
        samples_ns.push(elapsed_ns);
    }
    let total_elapsed = total_start.elapsed();

    // Cleanly shut down the server.
    let _ = writer.write_all(b"SHUTDOWN\n");
    let _ = writer.flush();
    reply.clear();
    let _ = reader.read_line(&mut reply);
    drop(writer);
    drop(reader);
    let _ = handle.join();

    samples_ns.sort_unstable();
    let total_secs = total_elapsed.as_secs_f64();
    let hz = if total_secs > 0.0 {
        iterations as f64 / total_secs
    } else {
        0.0
    };

    Ok(BenchResult {
        iterations,
        total_ms: total_secs * 1000.0,
        p50_us: percentile(&samples_ns, 0.50),
        p95_us: percentile(&samples_ns, 0.95),
        p99_us: percentile(&samples_ns, 0.99),
        hz,
    })
}

/// Metrics from a concurrent shared world-state delta/subscription benchmark over `culd`.
#[derive(Debug, Clone, Copy)]
pub struct WsBenchResult {
    pub writers: usize,
    pub readers: usize,
    pub writes_total: usize,
    pub reads_total: usize,
    pub updates_observed: usize,
    pub torn_reads: u64,
    pub final_rev: u64,
    pub total_ms: f64,
    pub p50_us: f64,
    pub p95_us: f64,
    pub p99_us: f64,
    pub hz: f64,
}

fn parse_kv_u64(reply: &str, key: &str) -> Option<u64> {
    let prefix = format!("{key}=");
    reply
        .split_whitespace()
        .find_map(|tok| tok.strip_prefix(&prefix))
        .and_then(|v| v.parse::<u64>().ok())
}

fn parse_kv_i32(reply: &str, key: &str) -> Option<i32> {
    let prefix = format!("{key}=");
    reply
        .split_whitespace()
        .find_map(|tok| tok.strip_prefix(&prefix))
        .and_then(|v| v.parse::<i32>().ok())
}

/// Run concurrent writer/reader agents mutating and observing shared `WorldState`
/// over live `culd` TCP loopback IPC, asserting zero torn reads.
pub fn run_ws_bench(
    writers: usize,
    readers: usize,
    iters_per_agent: usize,
) -> io::Result<WsBenchResult> {
    let (addr, _state, handle) = spawn_server_dry_run(DEFAULT_BIND)?;
    let total_agents = writers + readers;
    let barrier = Arc::new(Barrier::new(total_agents));
    let writers_done = Arc::new(AtomicU64::new(0));
    let torn_reads = Arc::new(AtomicU64::new(0));
    let total_start = Instant::now();

    let (write_stats, read_stats) = thread::scope(|s| {
        let mut w_handles = Vec::with_capacity(writers);
        for wid in 0..writers {
            let b = Arc::clone(&barrier);
            let done = Arc::clone(&writers_done);
            w_handles.push(s.spawn(move || -> io::Result<(usize, Vec<u64>)> {
                let stream = TcpStream::connect(addr)?;
                stream.set_nodelay(true)?;
                let mut writer = stream.try_clone()?;
                let mut reader = BufReader::new(stream);
                let mut reply = String::with_capacity(128);
                let mut samples_ns = Vec::with_capacity(iters_per_agent);

                b.wait();
                for i in 0..iters_per_agent {
                    let x = ((wid * 1000 + i) % 1920) as i32;
                    let y = ((wid * 500 + i) % 1080) as i32;
                    let t0 = Instant::now();
                    writeln!(writer, "UPSERT_SURFACE {} {} {} 64 64 true", wid + 1, x, y)?;
                    writer.flush()?;
                    reply.clear();
                    reader.read_line(&mut reply)?;
                    let elapsed_ns = t0.elapsed().as_nanos() as u64;
                    if !reply.starts_with("OK rev=") {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidData,
                            format!("unexpected UPSERT_SURFACE reply: {reply:?}"),
                        ));
                    }
                    samples_ns.push(elapsed_ns);
                }
                done.fetch_add(1, Ordering::Release);
                Ok((iters_per_agent, samples_ns))
            }));
        }

        let mut r_handles = Vec::with_capacity(readers);
        for _rid in 0..readers {
            let b = Arc::clone(&barrier);
            let torn = Arc::clone(&torn_reads);
            r_handles.push(s.spawn(move || -> io::Result<(usize, usize, u64, Vec<u64>)> {
                let stream = TcpStream::connect(addr)?;
                stream.set_nodelay(true)?;
                let mut writer = stream.try_clone()?;
                let mut reader = BufReader::new(stream);
                let mut reply = String::with_capacity(160);
                let mut samples_ns = Vec::with_capacity(iters_per_agent);
                let mut last_rev = 0u64;
                let mut updates_observed = 0usize;

                b.wait();
                for _ in 0..iters_per_agent {
                    let t0 = Instant::now();
                    writeln!(writer, "DELTA {last_rev}")?;
                    writer.flush()?;
                    reply.clear();
                    reader.read_line(&mut reply)?;
                    let elapsed_ns = t0.elapsed().as_nanos() as u64;
                    if !reply.starts_with("OK rev=") {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidData,
                            format!("unexpected DELTA reply: {reply:?}"),
                        ));
                    }
                    let rev = parse_kv_u64(&reply, "rev").unwrap_or(0);
                    let dirty = parse_kv_u64(&reply, "dirty").unwrap_or(0) as usize;
                    let surfaces = parse_kv_u64(&reply, "surfaces").unwrap_or(0) as usize;
                    let last_id = parse_kv_u64(&reply, "last_id").unwrap_or(0);
                    let last_x = parse_kv_i32(&reply, "last_x").unwrap_or(0);
                    let last_y = parse_kv_i32(&reply, "last_y").unwrap_or(0);
                    let checksum = parse_kv_u64(&reply, "checksum").unwrap_or(0);
                    let updated = parse_kv_u64(&reply, "updated").unwrap_or(0);

                    let expected =
                        compute_state_checksum(rev, dirty, surfaces, last_id, last_x, last_y);
                    if rev < last_rev || checksum != expected {
                        torn.fetch_add(1, Ordering::Relaxed);
                    }
                    if updated == 1 || rev > last_rev {
                        updates_observed += 1;
                    }
                    last_rev = last_rev.max(rev);
                    samples_ns.push(elapsed_ns);
                }
                Ok((iters_per_agent, updates_observed, last_rev, samples_ns))
            }));
        }

        let mut ws_res = Vec::with_capacity(writers);
        for h in w_handles {
            ws_res.push(h.join().expect("writer thread panicked"));
        }
        let mut rs_res = Vec::with_capacity(readers);
        for h in r_handles {
            rs_res.push(h.join().expect("reader thread panicked"));
        }
        (ws_res, rs_res)
    });

    let total_elapsed = total_start.elapsed();

    // Fetch final rev and cleanly shut down the server.
    let mut final_rev = 0u64;
    if let Ok(stream) = TcpStream::connect(addr) {
        let _ = stream.set_nodelay(true);
        if let Ok(mut w) = stream.try_clone() {
            let mut r = BufReader::new(stream);
            let mut line = String::new();
            let _ = w.write_all(b"DELTA 0\n");
            let _ = w.flush();
            if r.read_line(&mut line).is_ok() {
                final_rev = parse_kv_u64(&line, "rev").unwrap_or(0);
            }
            let _ = w.write_all(b"SHUTDOWN\n");
            let _ = w.flush();
            line.clear();
            let _ = r.read_line(&mut line);
        }
    }
    let _ = handle.join();

    let mut writes_total = 0usize;
    let mut reads_total = 0usize;
    let mut updates_observed = 0usize;
    let mut all_samples_ns = Vec::with_capacity((writers + readers) * iters_per_agent);

    for res in write_stats {
        let (cnt, mut samples) = res?;
        writes_total += cnt;
        all_samples_ns.append(&mut samples);
    }
    for res in read_stats {
        let (cnt, upd, rev, mut samples) = res?;
        reads_total += cnt;
        updates_observed += upd;
        final_rev = final_rev.max(rev);
        all_samples_ns.append(&mut samples);
    }

    all_samples_ns.sort_unstable();
    let total_secs = total_elapsed.as_secs_f64();
    let total_ops = writes_total + reads_total;
    let hz = if total_secs > 0.0 {
        total_ops as f64 / total_secs
    } else {
        0.0
    };

    Ok(WsBenchResult {
        writers,
        readers,
        writes_total,
        reads_total,
        updates_observed,
        torn_reads: torn_reads.load(Ordering::Acquire),
        final_rev,
        total_ms: total_secs * 1000.0,
        p50_us: percentile(&all_samples_ns, 0.50),
        p95_us: percentile(&all_samples_ns, 0.95),
        p99_us: percentile(&all_samples_ns, 0.99),
        hz,
    })
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut bind_addr = DEFAULT_BIND.to_string();
    let mut pipe_name: Option<String> = None;
    let mut kill_switch_path: Option<PathBuf> = None;
    let mut dry_run = !cfg!(all(windows, feature = "windows_live"));
    let mut bench_iters: Option<usize> = None;
    let mut ws_bench = false;
    let mut ws_writers: usize = 2;
    let mut ws_readers: usize = 4;
    let mut ws_iters: usize = 2_000;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--bind" => {
                if let Some(val) = args.get(i + 1) {
                    bind_addr = val.clone();
                    i += 2;
                    continue;
                }
                eprintln!("error: --bind requires an address argument");
                std::process::exit(2);
            }
            "--pipe" => {
                if let Some(val) = args.get(i + 1) {
                    pipe_name = Some(val.clone());
                    i += 2;
                    continue;
                }
                eprintln!("error: --pipe requires a Windows named pipe path (e.g. \\\\.\\pipe\\culd)");
                std::process::exit(2);
            }
            "--kill-switch-path" => {
                if let Some(val) = args.get(i + 1) {
                    kill_switch_path = Some(PathBuf::from(val));
                    i += 2;
                    continue;
                }
                eprintln!("error: --kill-switch-path requires a filesystem path argument");
                std::process::exit(2);
            }
            "--dry-run" => {
                dry_run = true;
                i += 1;
                continue;
            }
            "--bench" => {
                if let Some(next) = args.get(i + 1) {
                    if let Ok(n) = next.parse::<usize>() {
                        bench_iters = Some(n);
                        i += 2;
                        continue;
                    }
                }
                bench_iters = Some(DEFAULT_BENCH_ITERS);
                i += 1;
                continue;
            }
            "--ws-bench" => {
                ws_bench = true;
                i += 1;
                continue;
            }
            "--ws-writers" => {
                if let Some(n) = args.get(i + 1).and_then(|s| s.parse::<usize>().ok()) {
                    ws_writers = n;
                    i += 2;
                    continue;
                }
                eprintln!("error: --ws-writers requires a positive integer");
                std::process::exit(2);
            }
            "--ws-readers" => {
                if let Some(n) = args.get(i + 1).and_then(|s| s.parse::<usize>().ok()) {
                    ws_readers = n;
                    i += 2;
                    continue;
                }
                eprintln!("error: --ws-readers requires a positive integer");
                std::process::exit(2);
            }
            "--ws-iters" => {
                if let Some(n) = args.get(i + 1).and_then(|s| s.parse::<usize>().ok()) {
                    ws_iters = n;
                    i += 2;
                    continue;
                }
                eprintln!("error: --ws-iters requires a positive integer");
                std::process::exit(2);
            }
            "--version" | "-V" => {
                let want_json = args.iter().any(|a| a == "--json");
                let windows_live = cfg!(all(windows, feature = "windows_live"));
                if want_json {
                    println!(
                        "{}",
                        json!({
                            "binary": "culd",
                            "version": "0.1.0",
                            "windows_live": windows_live,
                            "rpc_version": IPC_VERSION,
                        })
                    );
                } else {
                    println!("culd 0.1.0 (windows_live={windows_live}; rpc=v{IPC_VERSION})");
                }
                return;
            }
            "--json" if args.iter().any(|a| a == "--version" || a == "-V") => {
                i += 1;
                continue;
            }
            "--help" | "-h" => {
                println!(
                    "Usage: culd [--version|-V [--json]] [--bind <addr>] [--pipe \\\\.\\pipe\\<name>] [--kill-switch-path <path>] [--dry-run] [--bench [N]] [--ws-bench [--ws-writers N] [--ws-readers N] [--ws-iters N]]"
                );
                return;
            }
            other => {
                eprintln!("error: unknown argument '{other}'");
                std::process::exit(2);
            }
        }
    }

    if ws_bench {
        match run_ws_bench(ws_writers, ws_readers, ws_iters) {
            Ok(res) => {
                println!(
                    "culd ws-bench: writers={} readers={} writes={} reads={} updates_observed={} torn_reads={} final_rev={} total_ms={:.2} p50_us={:.2} p95_us={:.2} p99_us={:.2} hz={:.0}",
                    res.writers,
                    res.readers,
                    res.writes_total,
                    res.reads_total,
                    res.updates_observed,
                    res.torn_reads,
                    res.final_rev,
                    res.total_ms,
                    res.p50_us,
                    res.p95_us,
                    res.p99_us,
                    res.hz
                );
                if res.torn_reads != 0 {
                    std::process::exit(1);
                }
            }
            Err(err) => {
                eprintln!("ws-bench failed: {err}");
                std::process::exit(1);
            }
        }
        return;
    }

    if let Some(iters) = bench_iters {
        match run_bench(iters) {
            Ok(res) => {
                println!(
                    "culd bench: iters={} total_ms={:.2} p50_us={:.2} p95_us={:.2} p99_us={:.2} hz={:.0}",
                    res.iterations, res.total_ms, res.p50_us, res.p95_us, res.p99_us, res.hz
                );
            }
            Err(err) => {
                eprintln!("bench failed: {err}");
                std::process::exit(1);
            }
        }
        return;
    }

    if let Some(pipe) = pipe_name {
        #[cfg(all(windows, feature = "windows_live"))]
        {
            if let Err(err) = run_pipe_server(&pipe, dry_run, kill_switch_path.clone()) {
                eprintln!("pipe server failed: {err}");
                std::process::exit(1);
            }
            return;
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            eprintln!("error: --pipe '{pipe}' requires Windows with --features windows_live");
            std::process::exit(2);
        }
    }

    if let Err(err) = run_server(&bind_addr, dry_run, kill_switch_path) {
        eprintln!("server failed: {err}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use fractalpus_cul::platform::window_message::{
        WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP,
    };

    fn send_cmd(writer: &mut TcpStream, reader: &mut BufReader<TcpStream>, cmd: &str) -> String {
        writeln!(writer, "{cmd}").expect("write cmd");
        writer.flush().expect("flush cmd");
        let mut line = String::new();
        let n = reader.read_line(&mut line).expect("read reply");
        assert!(n > 0, "expected non-empty reply for {cmd}");
        line.trim().to_string()
    }

    #[test]
    fn ping_status_snapshot_shutdown_round_trip() {
        let (addr, _state, handle) = spawn_server("127.0.0.1:0").expect("spawn server");
        let stream = TcpStream::connect(addr).expect("connect");
        stream.set_nodelay(true).expect("nodelay");
        let mut writer = stream.try_clone().expect("clone");
        let mut reader = BufReader::new(stream);

        assert_eq!(send_cmd(&mut writer, &mut reader, "PING"), "PONG");

        let status = send_cmd(&mut writer, &mut reader, "STATUS");
        assert!(status.starts_with("OK rev=0 surfaces=0"), "got: {status}");

        let snap = send_cmd(&mut writer, &mut reader, "SNAPSHOT");
        assert!(
            snap.starts_with("OK rev=0 tile_size=64 dirty=0 surfaces=0"),
            "got: {snap}"
        );

        let unknown = send_cmd(&mut writer, &mut reader, "NOPE");
        assert_eq!(unknown, "ERR UNKNOWN_CMD");

        let bye = send_cmd(&mut writer, &mut reader, "SHUTDOWN");
        assert_eq!(bye, "OK BYE");

        drop(writer);
        drop(reader);
        handle.join().expect("server thread join");
    }

    #[test]
    fn upsert_surface_reflected_in_status_and_snapshot() {
        let (addr, _state, handle) = spawn_server_dry_run("127.0.0.1:0").expect("spawn server");
        let stream = TcpStream::connect(addr).expect("connect");
        stream.set_nodelay(true).expect("nodelay");
        let mut writer = stream.try_clone().expect("clone");
        let mut reader = BufReader::new(stream);

        let up = send_cmd(&mut writer, &mut reader, "UPSERT_SURFACE 7 10 20 128 64 true");
        assert!(up.starts_with("OK rev=1 gen=1 checksum="), "got: {up}");

        let status = send_cmd(&mut writer, &mut reader, "STATUS");
        assert!(status.starts_with("OK rev=1 surfaces=1"), "got: {status}");

        let snap = send_cmd(&mut writer, &mut reader, "SNAPSHOT");
        assert!(snap.starts_with("OK rev=1 tile_size=64 "), "got: {snap}");
        assert!(snap.contains("surfaces=1"), "got: {snap}");
        assert!(
            parse_kv_u64(&snap, "dirty").unwrap_or(0) > 0,
            "expected dirty tiles > 0 after UPSERT_SURFACE, got: {snap}"
        );

        assert_eq!(send_cmd(&mut writer, &mut reader, "SHUTDOWN"), "OK BYE");
        drop(writer);
        drop(reader);
        handle.join().expect("server thread join");
    }

    #[test]
    fn router_and_post_message_round_trip() {
        let (addr, _state, handle) = spawn_server("127.0.0.1:0").expect("spawn server");
        let stream = TcpStream::connect(addr).expect("connect");
        stream.set_nodelay(true).expect("nodelay");
        let mut writer = stream.try_clone().expect("clone");
        let mut reader = BufReader::new(stream);

        let bm = send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 BM_CLICK");
        assert_eq!(
            bm,
            "OK channel=post_message_w surface=42 msg=BM_CLICK code=245 fallback=0"
        );

        let wc_a = send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 WM_CHAR A");
        assert_eq!(
            wc_a,
            "OK channel=post_message_w surface=42 msg=WM_CHAR code=258 char_code=65 fallback=0"
        );

        let wc_66 = send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 WM_CHAR 66");
        assert_eq!(
            wc_66,
            "OK channel=post_message_w surface=42 msg=WM_CHAR code=258 char_code=66 fallback=0"
        );

        let routed = send_cmd(&mut writer, &mut reader, "ROUTE_ACTION 99 custom_op false");
        assert_eq!(
            routed,
            "OK channel=post_message_w surface=99 action=custom_op fallback=0"
        );

        let status = send_cmd(&mut writer, &mut reader, "ROUTER_STATUS");
        assert_eq!(
            status,
            "OK policy=deny post_message_ops=4 uia_invoke_ops=0 bm_click_ops=1 wm_char_ops=2 last_surface=99"
        );

        assert_eq!(
            send_cmd(&mut writer, &mut reader, "POST_MESSAGE bad BM_CLICK"),
            "ERR BAD_ARGS"
        );
        assert_eq!(
            send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 WM_CHAR"),
            "ERR BAD_ARGS"
        );
        assert_eq!(
            send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 WM_UNKNOWN"),
            "ERR UNSUPPORTED_MSG"
        );
        assert_eq!(
            send_cmd(&mut writer, &mut reader, "ROUTE_ACTION 99"),
            "ERR BAD_ARGS"
        );

        assert_eq!(send_cmd(&mut writer, &mut reader, "SHUTDOWN"), "OK BYE");
        drop(writer);
        drop(reader);
        handle.join().expect("server thread join");
    }

    #[test]
    fn json_ipc_v1_round_trip() {
        let (addr, _state, handle) = spawn_server_dry_run("127.0.0.1:0").expect("spawn server");
        let stream = TcpStream::connect(addr).expect("connect");
        stream.set_nodelay(true).expect("nodelay");
        let mut writer = stream.try_clone().expect("clone");
        let mut reader = BufReader::new(stream);

        let send_json =
            |w: &mut TcpStream, r: &mut BufReader<TcpStream>, req: Value| -> Value {
                let raw = send_cmd(w, r, &req.to_string());
                serde_json::from_str(&raw).expect("valid json reply")
            };

        let ping = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "p1", "op": "ping"}),
        );
        assert_eq!(ping["ok"], true);
        assert_eq!(ping["id"], "p1");
        assert_eq!(ping["result"]["pong"], true);

        let bad_ver = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 2, "id": "v2", "op": "ping"}),
        );
        assert_eq!(bad_ver["ok"], false);
        assert_eq!(bad_ver["error"], "unsupported_version");

        let bad_json_raw = send_cmd(&mut writer, &mut reader, "{not valid json");
        let bad_json: Value = serde_json::from_str(&bad_json_raw).expect("valid error json");
        assert_eq!(bad_json["ok"], false);
        assert_eq!(bad_json["error"], "invalid_json");

        let up = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "u1", "op": "upsert_surface", "params": {"id": 11, "x": 5, "y": 10, "w": 64, "h": 64, "visible": true}}),
        );
        assert_eq!(up["ok"], true);
        assert_eq!(up["result"]["rev"], 1);

        let status = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "s1", "op": "status"}),
        );
        assert_eq!(status["ok"], true);
        assert_eq!(status["result"]["rev"], 1);
        assert_eq!(status["result"]["surfaces"], 1);
        assert_eq!(status["result"]["dry_run"], true);

        let snap = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "sn1", "op": "snapshot"}),
        );
        assert_eq!(snap["ok"], true);
        assert_eq!(snap["result"]["rev"], 1);
        assert_eq!(snap["result"]["surfaces"], 1);
        assert_eq!(snap["result"]["tile_size"], 64);

        let delta = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "d1", "op": "delta", "params": {"since_rev": 0}}),
        );
        assert_eq!(delta["ok"], true);
        assert_eq!(delta["result"]["rev"], 1);
        assert_eq!(delta["result"]["updated"], 1);

        let ra = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "r1", "op": "route_action", "params": {"surface_id": 11, "action": "click_btn", "opt_in": false}}),
        );
        assert_eq!(ra["ok"], true);
        assert_eq!(ra["result"]["channel"], "post_message_w");

        let pm = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "m1", "op": "post_message", "params": {"surface_id": 11, "msg": "WM_CHAR", "arg": "Z"}}),
        );
        assert_eq!(pm["ok"], true);
        assert_eq!(pm["result"]["char_code"], 90);

        let rs = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "rs1", "op": "router_status"}),
        );
        assert_eq!(rs["ok"], true);
        assert_eq!(rs["result"]["post_message_ops"], 2);
        assert_eq!(rs["result"]["wm_char_ops"], 1);

        let bye = send_json(
            &mut writer,
            &mut reader,
            json!({"v": 1, "id": "q1", "op": "shutdown"}),
        );
        assert_eq!(bye["ok"], true);
        assert_eq!(bye["result"]["bye"], true);

        drop(writer);
        drop(reader);
        handle.join().expect("server thread join");
    }

    #[test]
    fn capture_frame_and_dirty_tiles_fail_closed() {
        let dry_state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);
        let (cap_dry_raw, _) = dry_state.handle_command(
            r#"{"v":1,"id":"c1","op":"capture_frame","params":{"hwnd":123}}"#,
        );
        let cap_dry: Value = serde_json::from_str(&cap_dry_raw).expect("valid json");
        assert_eq!(cap_dry["ok"], false);
        assert_eq!(cap_dry["error"], "capture_unavailable_dry_run");

        let (dt_dry_raw, _) = dry_state.handle_command(
            r#"{"v":1,"id":"d1","op":"dirty_tiles","params":{"hwnd":123}}"#,
        );
        let dt_dry: Value = serde_json::from_str(&dt_dry_raw).expect("valid json");
        assert_eq!(dt_dry["ok"], false);
        assert_eq!(dt_dry["error"], "dirty_tiles_unavailable_dry_run");

        let live_state = DaemonState::new_with_mode(DEFAULT_TILE_SIZE, false);
        let (cap_zero_raw, _) = live_state.handle_command(
            r#"{"v":1,"id":"c2","op":"capture_frame","params":{"hwnd":0}}"#,
        );
        let cap_zero: Value = serde_json::from_str(&cap_zero_raw).expect("valid json");
        assert_eq!(cap_zero["ok"], false);
        assert_eq!(cap_zero["error"], "invalid_hwnd");

        let (dt_zero_raw, _) = live_state.handle_command(
            r#"{"v":1,"id":"d2","op":"dirty_tiles","params":{"hwnd":0}}"#,
        );
        let dt_zero: Value = serde_json::from_str(&dt_zero_raw).expect("valid json");
        assert_eq!(dt_zero["ok"], false);
        assert_eq!(dt_zero["error"], "invalid_hwnd");
    }

    #[test]
    fn ipc_round_trip_hz_exceeds_1000() {
        let res = run_bench(2_000).expect("bench run");
        assert_eq!(res.iterations, 2_000);
        assert!(
            res.hz > 1_000.0,
            "expected >> 1,000 Hz over TCP loopback, got {:.0} Hz",
            res.hz
        );
    }

    fn call_json_state(state: &DaemonState, req: Value) -> Value {
        let (raw, _) = state.handle_command(&req.to_string());
        serde_json::from_str(&raw).expect("valid json reply")
    }

    #[test]
    fn desktop_matrix_dry_run_full_lifecycle_all_11_ops() {
        let state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);

        // 1. desktop_capabilities
        let caps = call_json_state(
            &state,
            json!({"v": 1, "id": "m1", "op": "desktop_capabilities", "params": {}}),
        );
        assert_eq!(caps["ok"], true);
        assert_eq!(caps["result"]["os"], std::env::consts::OS);
        assert_eq!(caps["result"]["tier1_isolated_hdesk"], false);
        assert_eq!(caps["result"]["tier2_watchable_os_desktop"], false);
        assert_eq!(caps["result"]["tier3_foreground_copilot"], false);
        assert_eq!(caps["result"]["uia_available"], false);
        assert!(caps["result"]["notes"].is_array());

        // 2. desktop_create
        let created = call_json_state(
            &state,
            json!({
                "v": 1,
                "id": "m2",
                "op": "desktop_create",
                "params": {"lease_id": "test lease/01", "reason": "unit_test", "ttl_ms": 60000}
            }),
        );
        assert_eq!(created["ok"], true);
        let dname = created["result"]["desktop_name"]
            .as_str()
            .expect("desktop_name")
            .to_string();
        assert!(dname.starts_with("fractalpus_hd_"), "got: {dname}");
        assert_eq!(created["result"]["tier"], "isolated_hdesk");
        assert_eq!(created["result"]["lease_id"], "test lease/01");
        assert_eq!(created["result"]["reason"], "unit_test");
        assert_eq!(created["result"]["ttl_ms"], 60000);
        assert!(created["result"]["expires_at_ms"].as_u64().unwrap() > 0);
        assert_eq!(created["result"]["dry_run"], true);

        // Duplicate create fails closed
        let dup = call_json_state(
            &state,
            json!({
                "v": 1,
                "id": "m2b",
                "op": "desktop_create",
                "params": {"lease_id": "test lease/01", "reason": "unit_test", "ttl_ms": 60000}
            }),
        );
        assert_eq!(dup["ok"], false);
        assert_eq!(dup["error"], "desktop_already_exists");

        // 3. desktop_spawn
        let spawned = call_json_state(
            &state,
            json!({
                "v": 1,
                "id": "m3",
                "op": "desktop_spawn",
                "params": {
                    "desktop_name": dname,
                    "executable": "notepad.exe",
                    "args": ["--demo"],
                    "wait_for_window_ms": 500
                }
            }),
        );
        assert_eq!(spawned["ok"], true);
        let pid = spawned["result"]["pid"].as_u64().expect("pid");
        let hwnd = spawned["result"]["hwnd"].as_u64().expect("hwnd");
        assert!(pid > 0 && hwnd > 0);
        assert_eq!(spawned["result"]["window_count"], 1);
        assert_eq!(spawned["result"]["dry_run"], true);

        // 4. desktop_windows
        let wins = call_json_state(
            &state,
            json!({
                "v": 1,
                "id": "m4",
                "op": "desktop_windows",
                "params": {"desktop_name": dname}
            }),
        );
        assert_eq!(wins["ok"], true);
        assert_eq!(wins["result"]["desktop_name"], dname);
        assert_eq!(wins["result"]["windows"].as_array().unwrap().len(), 1);
        assert_eq!(wins["result"]["windows"][0]["hwnd"], hwnd);

        // 5. active_windows (dry-run returns empty list)
        let active = call_json_state(
            &state,
            json!({
                "v": 1,
                "id": "m5",
                "op": "active_windows",
                "params": {"title_contains": "notepad", "pid": pid}
            }),
        );
        assert_eq!(active["ok"], true);
        assert_eq!(active["result"]["windows"].as_array().unwrap().len(), 0);

        // 6. desktop_capture
        let cap = call_json_state(
            &state,
            json!({
                "v": 1,
                "id": "m6",
                "op": "desktop_capture",
                "params": {"desktop_name": dname, "hwnd": hwnd}
            }),
        );
        assert_eq!(cap["ok"], true);
        assert_eq!(cap["result"]["hwnd"], hwnd);
        assert!(cap["result"]["pixel_hash"].as_str().unwrap().starts_with("0x"));
        assert_eq!(cap["result"]["backend"], "dry_run");

        // 7. desktop_uia_probe
        let uia = call_json_state(
            &state,
            json!({
                "v": 1,
                "id": "m7",
                "op": "desktop_uia_probe",
                "params": {"desktop_name": dname, "hwnd": hwnd, "max_elements": 16}
            }),
        );
        assert_eq!(uia["ok"], true);
        assert_eq!(uia["result"]["desktop_name"], dname);
        assert_eq!(uia["result"]["hwnd"], hwnd);
        assert!(uia["result"]["elements"].is_array());

        // 9. watchable_inspect
        let w_insp = call_json_state(
            &state,
            json!({"v": 1, "id": "m9", "op": "watchable_inspect", "params": {"hwnd": hwnd}}),
        );
        assert_eq!(w_insp["ok"], true);
        assert_eq!(w_insp["result"]["supported"], false);
        assert_eq!(w_insp["result"]["available_via"], "dry_run");
        assert_eq!(w_insp["result"]["watch_shortcut_forward"], "Win+Ctrl+Right");
        assert_eq!(w_insp["result"]["watch_shortcut_back"], "Win+Ctrl+Left");

        // 10. watchable_move
        let w_move = call_json_state(
            &state,
            json!({
                "v": 1,
                "id": "m10",
                "op": "watchable_move",
                "params": {"hwnd": hwnd, "desktop_guid": "{11111111-2222-3333-4444-555555555555}"}
            }),
        );
        assert_eq!(w_move["ok"], true);
        assert_eq!(w_move["result"]["moved"], true);
        assert_eq!(w_move["result"]["hwnd"], hwnd);

        // 11. input_dispatch (isolated_desktop + window_message + armed foreground_copilot)
        let inp = call_json_state(
            &state,
            json!({
                "v": 1,
                "id": "m11",
                "op": "input_dispatch",
                "params": {
                    "hwnd": hwnd,
                    "action": "type_unicode",
                    "mode": "isolated_desktop",
                    "desktop_name": dname,
                    "text": "Hi!"
                }
            }),
        );
        assert_eq!(inp["ok"], true);
        assert_eq!(inp["result"]["dispatched"], true);
        assert_eq!(inp["result"]["preempted"], false);
        assert_eq!(inp["result"]["abstained"], false);
        assert_eq!(inp["result"]["encoded_messages"], 3);
        assert_eq!(inp["result"]["dry_run"], true);

        // 8. desktop_close
        let closed = call_json_state(
            &state,
            json!({"v": 1, "id": "m8", "op": "desktop_close", "params": {"desktop_name": dname}}),
        );
        assert_eq!(closed["ok"], true);
        assert_eq!(closed["result"]["closed"], true);
        assert_eq!(closed["result"]["terminated_pids"], json!([pid]));

        // Closing again returns desktop_not_found
        let closed_again = call_json_state(
            &state,
            json!({"v": 1, "id": "m8b", "op": "desktop_close", "params": {"desktop_name": dname}}),
        );
        assert_eq!(closed_again["ok"], false);
        assert_eq!(closed_again["error"], "desktop_not_found");
    }

    #[test]
    fn input_dispatch_all_14_actions_and_owned_demo() {
        let state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);

        let cases = vec![
            (json!({"hwnd": 42, "action": "move", "x": 10, "y": 20}), 1),
            (json!({"hwnd": 42, "action": "left_click", "x": 10, "y": 20}), 2),
            (json!({"hwnd": 42, "action": "right_click", "x": 10, "y": 20}), 2),
            (json!({"hwnd": 42, "action": "middle_click", "x": 10, "y": 20}), 2),
            (json!({"hwnd": 42, "action": "double_click", "x": 10, "y": 20}), 4),
            (
                json!({"hwnd": 42, "action": "drag", "x": 0, "y": 0, "to_x": 100, "to_y": 50, "steps": 4}),
                7,
            ),
            (json!({"hwnd": 42, "action": "scroll", "delta_y": -120}), 1),
            (json!({"hwnd": 42, "action": "wheel_scroll", "x": 5, "y": 5, "delta_x": 120, "delta_y": 120}), 2),
            (json!({"hwnd": 42, "action": "key_press", "vk": "enter"}), 2),
            (json!({"hwnd": 42, "action": "key_down", "vk": "shift"}), 1),
            (json!({"hwnd": 42, "action": "key_up", "vk": 0x10}), 1),
            (json!({"hwnd": 42, "action": "mouse_down", "x": 15, "y": 25, "button": "right"}), 1),
            (json!({"hwnd": 42, "action": "mouse_up", "x": 15, "y": 25, "button": "middle"}), 1),
            (json!({"hwnd": 42, "action": "key_chord", "modifiers": ["ctrl", "shift"], "vk": "s"}), 6),
            (json!({"hwnd": "owned-demo", "action": "type_unicode", "text": "AB"}), 2),
            (
                json!({"hwnd": 42, "action": "left_click", "mode": "foreground_copilot", "arm_foreground_copilot": true, "x": 5, "y": 5}),
                2,
            ),
        ];

        for (idx, (params, expected_msgs)) in cases.into_iter().enumerate() {
            let reply = call_json_state(
                &state,
                json!({"v": 1, "id": idx, "op": "input_dispatch", "params": params}),
            );
            assert_eq!(reply["ok"], true, "case {idx} failed: {reply}");
            assert_eq!(reply["result"]["dispatched"], true);
            assert_eq!(reply["result"]["encoded_messages"], expected_msgs, "case {idx}: {reply}");
        }
    }

    #[test]
    fn input_dispatch_fail_closed_unarmed_copilot_and_kill_switch() {
        let state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);

        // Unarmed foreground_copilot must fail closed
        let unarmed = call_json_state(
            &state,
            json!({
                "v": 1,
                "id": "u1",
                "op": "input_dispatch",
                "params": {"hwnd": 42, "action": "left_click", "mode": "foreground_copilot", "x": 1, "y": 1}
            }),
        );
        assert_eq!(unarmed["ok"], false);
        assert_eq!(unarmed["error"], "foreground_copilot_not_armed");

        // Invalid button rejected
        let bad_btn = call_json_state(
            &state,
            json!({
                "v": 1,
                "id": "b1",
                "op": "input_dispatch",
                "params": {"hwnd": 42, "action": "mouse_down", "x": 1, "y": 1, "button": "side"}
            }),
        );
        assert_eq!(bad_btn["ok"], false);
        assert_eq!(bad_btn["error"], "invalid_button");

        // Engage atomic kill switch -> all mutating ops fail closed
        state.router_backend.kill_switch.engage();

        for (op, params) in [
            (
                "desktop_create",
                json!({"lease_id": "ks1", "reason": "test", "ttl_ms": 5000}),
            ),
            (
                "desktop_spawn",
                json!({"desktop_name": "fractalpus_hd_x", "executable": "notepad.exe"}),
            ),
            (
                "watchable_move",
                json!({"hwnd": 42, "desktop_guid": "{11111111-2222-3333-4444-555555555555}"}),
            ),
            (
                "input_dispatch",
                json!({"hwnd": 42, "action": "left_click", "x": 1, "y": 1}),
            ),
        ] {
            let reply = call_json_state(
                &state,
                json!({"v": 1, "id": op, "op": op, "params": params}),
            );
            assert_eq!(reply["ok"], false, "{op} should fail under kill switch");
            assert_eq!(reply["error"], "kill_switch_engaged", "{op}: {reply}");
        }

        // Filesystem kill switch path also fails closed
        let state2 = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);
        let ks_file = std::env::temp_dir().join(format!(
            "fractalpus_culd_ks_test_{}.flag",
            std::process::id()
        ));
        std::fs::write(&ks_file, b"stop").expect("create temp kill switch file");
        state2.set_kill_switch_path(Some(ks_file.clone()));
        let blocked = call_json_state(
            &state2,
            json!({
                "v": 1,
                "id": "fs1",
                "op": "input_dispatch",
                "params": {"hwnd": 42, "action": "key_press", "vk": "a"}
            }),
        );
        let _ = std::fs::remove_file(&ks_file);
        assert_eq!(blocked["ok"], false);
        assert_eq!(blocked["error"], "kill_switch_engaged");
    }

    #[test]
    fn shutdown_cleans_up_managed_desktops() {
        let state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);
        let c = call_json_state(
            &state,
            json!({
                "v": 1,
                "id": "c1",
                "op": "desktop_create",
                "params": {"lease_id": "cleanup1", "reason": "shutdown_test", "ttl_ms": 60000}
            }),
        );
        assert_eq!(c["ok"], true);
        let dname = c["result"]["desktop_name"].as_str().unwrap().to_string();
        let s = call_json_state(
            &state,
            json!({
                "v": 1,
                "id": "s1",
                "op": "desktop_spawn",
                "params": {"desktop_name": dname, "executable": "calc.exe"}
            }),
        );
        assert_eq!(s["ok"], true);
        assert_eq!(state.managed_desktops.lock().unwrap().len(), 1);

        let (bye_raw, should_exit) =
            state.handle_command(r#"{"v":1,"id":"q1","op":"shutdown"}"#);
        assert!(should_exit);
        let bye: Value = serde_json::from_str(&bye_raw).expect("valid json");
        assert_eq!(bye["ok"], true);
        assert!(state.managed_desktops.lock().unwrap().is_empty());

        // Also test plain-text SHUTDOWN cleanup
        let state2 = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);
        let c2 = call_json_state(
            &state2,
            json!({
                "v": 1,
                "id": "c2",
                "op": "desktop_create",
                "params": {"lease_id": "cleanup2", "reason": "shutdown_text", "ttl_ms": 60000}
            }),
        );
        assert_eq!(c2["ok"], true);
        assert_eq!(state2.managed_desktops.lock().unwrap().len(), 1);
        let (txt, exit2) = state2.handle_command("SHUTDOWN");
        assert_eq!(txt, "OK BYE");
        assert!(exit2);
        assert!(state2.managed_desktops.lock().unwrap().is_empty());
    }

    #[test]
    fn encode_universal_messages_drag_wheel_chord_unicode() {
        let drag = encode_universal_to_window_messages(&UniversalInputAction::Drag {
            from_x: 0,
            from_y: 0,
            to_x: 100,
            to_y: 100,
            steps: 2,
        });
        assert_eq!(drag.len(), 5);
        assert_eq!(drag[0].msg, WM_MOUSEMOVE);
        assert_eq!(drag[1].msg, WM_LBUTTONDOWN);
        assert_eq!(drag[2].msg, WM_MOUSEMOVE);
        assert_eq!(drag[2].wparam, MK_LBUTTON);
        assert_eq!(drag[4].msg, WM_LBUTTONUP);

        let chord = encode_universal_to_window_messages(&UniversalInputAction::KeyChord {
            modifiers: vec![0x11, 0x11, 0x41],
            vk: 0x41,
        });
        // Duplicate modifier & vk-in-modifiers stripped -> Ctrl down, A down, A up, Ctrl up
        assert_eq!(chord.len(), 4);
        assert_eq!((chord[0].msg, chord[0].wparam), (WM_KEYDOWN, 0x11));
        assert_eq!((chord[1].msg, chord[1].wparam), (WM_KEYDOWN, 0x41));
        assert_eq!((chord[2].msg, chord[2].wparam), (WM_KEYUP, 0x41));
        assert_eq!((chord[3].msg, chord[3].wparam), (WM_KEYUP, 0x11));

        let uni = encode_universal_to_window_messages(&UniversalInputAction::TypeUnicode {
            text: "A\u{1F600}".to_string(),
        });
        // 'A' (1 UTF-16 unit) + emoji surrogate pair (2 UTF-16 units) = 3 WM_CHAR messages
        assert_eq!(uni.len(), 3);
        assert!(uni.iter().all(|m| m.msg == WM_CHAR));
        assert_eq!(uni[0].wparam, b'A' as usize);

        // Alt+F4 must use WM_SYSKEYDOWN / WM_SYSKEYUP via WindowMessageAction::KeyChord
        let alt_f4 = encode_universal_to_window_messages(&UniversalInputAction::KeyChord {
            modifiers: vec![0x12], // VK_MENU (Alt)
            vk: 0x73,              // VK_F4
        });
        assert_eq!(alt_f4.len(), 4);
        assert_eq!(alt_f4[0].msg, WM_SYSKEYDOWN);
        assert_eq!(alt_f4[1].msg, WM_SYSKEYDOWN);
        assert_eq!(alt_f4[2].msg, WM_SYSKEYUP);
        assert_eq!(alt_f4[3].msg, WM_SYSKEYUP);
    }

    #[test]
    fn uia_v1_rpcs_and_probe_metadata_dry_run() {
        let state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);
        let created = call_json_state(
            &state,
            json!({"v": 1, "id": "dc", "op": "desktop_create", "params": {"lease_id": "uia1", "reason": "test", "ttl_ms": 60000}}),
        );
        assert_eq!(created["ok"], true);
        let dname = created["result"]["desktop_name"].as_str().unwrap().to_string();

        // desktop_uia_probe returns timeout/fallback metadata
        let probe = call_json_state(
            &state,
            json!({"v": 1, "id": "up", "op": "desktop_uia_probe", "params": {"desktop_name": dname, "hwnd": 101}}),
        );
        assert_eq!(probe["ok"], true);
        assert_eq!(probe["result"]["uia_fallback_used"], false);
        assert!(probe["result"]["uia_fallback_reason"].is_null());
        assert_eq!(probe["result"]["uia_timeout_ms"], DEFAULT_UIA_TIMEOUT_MS);

        // uia_invoke, uia_set_value, uia_toggle dry-run
        let inv = call_json_state(
            &state,
            json!({"v": 1, "id": "ui", "op": "uia_invoke", "params": {"hwnd": 101, "desktop_name": dname, "name": "OK"}}),
        );
        assert_eq!(inv["ok"], true);
        assert_eq!(inv["result"]["op"], "uia_invoke");
        assert_eq!(inv["result"]["dry_run"], true);

        let missing_val = call_json_state(
            &state,
            json!({"v": 1, "id": "usv0", "op": "uia_set_value", "params": {"hwnd": 101}}),
        );
        assert_eq!(missing_val["ok"], false);
        assert_eq!(missing_val["error"], "bad_args");

        let sv = call_json_state(
            &state,
            json!({"v": 1, "id": "usv", "op": "uia_set_value", "params": {"hwnd": 101, "value": "hello", "timeout_ms": 2000}}),
        );
        assert_eq!(sv["ok"], true);
        assert_eq!(sv["result"]["timeout_ms"], 2000);

        let tog = call_json_state(
            &state,
            json!({"v": 1, "id": "ut", "op": "uia_toggle", "params": {"hwnd": 101, "automation_id": "chk1"}}),
        );
        assert_eq!(tog["ok"], true);
        assert_eq!(tog["result"]["op"], "uia_toggle");

        // Kill switch blocks all uia_* ops
        state.router_backend.kill_switch.engage();
        for op in ["uia_invoke", "uia_set_value", "uia_toggle"] {
            let blocked = call_json_state(
                &state,
                json!({"v": 1, "id": op, "op": op, "params": {"hwnd": 101, "value": "x"}}),
            );
            assert_eq!(blocked["ok"], false);
            assert_eq!(blocked["error"], "kill_switch_engaged");
        }
    }

    #[test]
    fn png_writer_and_capture_path_containment() {
        let base = std::env::temp_dir().join(format!("fractalpus_culd_png_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).expect("create test root");

        // Write a 2x2 BGRA image and verify PNG signature + IHDR + IEND
        let bgra: [u8; 16] = [
            255, 0, 0, 255, // blue
            0, 255, 0, 255, // green
            0, 0, 255, 255, // red
            255, 255, 255, 255, // white
        ];
        let png_path = base.join("sample.png");
        write_bgra_png(&png_path, 2, 2, &bgra).expect("write_bgra_png");
        let bytes = std::fs::read(&png_path).expect("read png");
        assert_eq!(&bytes[..8], &[0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A]);
        assert_eq!(&bytes[12..16], b"IHDR");
        assert!(bytes.windows(4).any(|w| w == b"IDAT"));
        assert_eq!(&bytes[bytes.len() - 8..bytes.len() - 4], b"IEND");

        // Validate containment rejections
        let prev = std::env::var(CAPTURE_TEST_ROOT_ENV).ok();
        std::env::set_var(CAPTURE_TEST_ROOT_ENV, &base);

        let inside = base.join("nested").join("cap.png");
        assert!(validate_capture_output_png_path(&inside.to_string_lossy()).is_ok());

        let trav = format!("{}/../escape.png", base.to_string_lossy());
        assert!(validate_capture_output_png_path(&trav)
            .unwrap_err()
            .contains("capture_path_traversal_blocked"));

        assert!(validate_capture_output_png_path(r"\\server\share\cap.png")
            .unwrap_err()
            .contains("capture_path_outside_allowed_root"));

        let outside = std::env::temp_dir().join("outside_cap.png");
        assert!(validate_capture_output_png_path(&outside.to_string_lossy())
            .unwrap_err()
            .contains("capture_path_outside_allowed_root"));

        // Synthetic `.git/` directory inside allowed root must be rejected
        let repo_dir = base.join("fake_repo");
        std::fs::create_dir_all(repo_dir.join(".git")).expect("create fake .git dir");
        let repo_cap = repo_dir.join("nested").join("cap.png");
        assert_eq!(
            validate_capture_output_png_path(&repo_cap.to_string_lossy()).unwrap_err(),
            "privacy_violation:inside_git_repo_or_worktree"
        );

        // Synthetic `.git` worktree file inside allowed root must be rejected
        let wt_dir = base.join("fake_worktree");
        std::fs::create_dir_all(&wt_dir).expect("create fake worktree dir");
        std::fs::write(wt_dir.join(".git"), b"gitdir: C:/elsewhere/.git/worktrees/wt\n")
            .expect("create fake .git file");
        let wt_cap = wt_dir.join("sub").join("cap.png");
        assert_eq!(
            validate_capture_output_png_path(&wt_cap.to_string_lossy()).unwrap_err(),
            "privacy_violation:inside_git_repo_or_worktree"
        );

        match prev {
            Some(v) => std::env::set_var(CAPTURE_TEST_ROOT_ENV, v),
            None => std::env::remove_var(CAPTURE_TEST_ROOT_ENV),
        }
        let _ = std::fs::remove_dir_all(&base);
    }
}
