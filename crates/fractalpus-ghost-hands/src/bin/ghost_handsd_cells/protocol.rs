//! JSON-lines v1 RPCs and the plain-text command protocol.

use std::sync::atomic::Ordering;

use fractalpus_ghost_hands::world_state::virtual_desktop::DEFAULT_WAIT_FOR_WINDOW_MS;
use fractalpus_ghost_hands::{ActionChannelKind, RouteRequest};
use serde_json::{json, Value};

use super::{DaemonState, BM_CLICK, DEFAULT_UIA_TIMEOUT_MS, IPC_VERSION, WM_CHAR};

impl DaemonState {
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
                            ActionChannelKind::SendInputLease => "send_input_lease",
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
                            ActionChannelKind::SendInputLease => "send_input_lease",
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
                            Some(Value::Number(n)) => {
                                match n.as_u64().and_then(|v| u32::try_from(v).ok()) {
                                    Some(c) => c,
                                    None => return Self::json_err(&id, "bad_args"),
                                }
                            }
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
                            ActionChannelKind::SendInputLease => "send_input_lease",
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
                let title_contains = params.get("title_contains").and_then(|v| v.as_str());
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
                let output_png_path = params.get("output_png_path").and_then(|v| v.as_str());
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
            "input_batch" => match self.input_batch_inner(params) {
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

                let (width, height, pixels): (u32, u32, Vec<u8>) = if let Some(b64) =
                    params.get("pixels_rgba_b64").and_then(|v| v.as_str())
                {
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
                    let px = match fractalpus_ghost_hands::perception::fast_path::decode_base64(b64) {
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
                    let px = match fractalpus_ghost_hands::perception::fast_path::decode_hex(hex) {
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
                        use fractalpus_ghost_hands::platform::WinDxgiDuplicationSource;
                        let mut dxgi = self.dxgi_sources.lock().unwrap_or_else(|p| p.into_inner());
                        if !dxgi.contains_key(&_hwnd) {
                            let source = match WinDxgiDuplicationSource::new_for_hwnd(
                                format!("hwnd:{_hwnd}"),
                                _hwnd as isize,
                                1,
                            ) {
                                Ok(s) => s,
                                Err(_) => return Self::json_err(&id, "invalid_hwnd"),
                            };
                            dxgi.insert(_hwnd, super::state::SendDxgiSource(source));
                        }
                        let capture_res = dxgi.get_mut(&_hwnd).unwrap().0.capture_pixels();
                        let pf = match capture_res {
                            Ok(pf) => pf,
                            Err(_) => {
                                dxgi.remove(&_hwnd);
                                let mut source = match WinDxgiDuplicationSource::new_for_hwnd(
                                    format!("hwnd:{_hwnd}"),
                                    _hwnd as isize,
                                    1,
                                ) {
                                    Ok(s) => s,
                                    Err(_) => return Self::json_err(&id, "invalid_hwnd"),
                                };
                                let retry = source.capture_pixels();
                                dxgi.insert(_hwnd, super::state::SendDxgiSource(source));
                                match retry {
                                    Ok(pf) => pf,
                                    Err(e) => {
                                        return Self::json_err(&id, &format!("capture_failed:{e}"))
                                    }
                                }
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
                let nodes = match fractalpus_ghost_hands::perception::fast_path::parse_ax_nodes(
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
            "temporal_ring_start"
            | "temporal_ring_stop"
            | "temporal_ring_status"
            | "temporal_ring_push_frame"
            | "temporal_ring_push_audio"
            | "capture_clip" => {
                match super::temporal_ring_rpc::handle_temporal_ring_op(op, params) {
                    Some(Ok(val)) => Self::json_ok(&id, val),
                    Some(Err(err)) => Self::json_err(&id, &err),
                    None => Self::json_err(&id, "unknown_op"),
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
                    format!("OK rev={rev} tile_size={tile_size} dirty={dirty} surfaces={surfaces}"),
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
                        let (rev, gen, checksum) =
                            self.upsert_surface_inner(id, x, y, w, h, visible);
                        (format!("OK rev={rev} gen={gen} checksum={checksum}"), false)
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
                            ActionChannelKind::SendInputLease => "send_input_lease",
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
                                            ActionChannelKind::SendInputLease => {
                                                "send_input_lease"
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
                                            ActionChannelKind::SendInputLease => {
                                                "send_input_lease"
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
