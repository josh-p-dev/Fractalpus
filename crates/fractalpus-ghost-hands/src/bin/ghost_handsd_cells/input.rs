//! Parse universal input, encode window messages, and dispatch to the selected desktop.

#[cfg(all(windows, feature = "windows_live"))]
use std::sync::Arc;

use fractalpus_ghost_hands::platform::input_boundary::{
    encode_utf16_units, interpolate_drag_points, parse_vk_name, MouseButton, UniversalInputAction,
};
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_ghost_hands::platform::input_win::{WinInputAction, WinInputLease, WinSendInputAdapter};
#[cfg(all(windows, feature = "windows_live"))]
use fractalpus_ghost_hands::platform::virtual_desktop_win::{
    deliver_key_chord_to_hwnd, ForegroundCopilotController,
};
use fractalpus_ghost_hands::platform::window_message::{
    encode_action, pack_client_coords, pack_key_lparam, EncodedWindowMessage, WindowMessageAction,
    MK_LBUTTON, MK_MBUTTON, MK_RBUTTON, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP,
    WM_MOUSEHWHEEL, WM_MOUSEWHEEL, WM_RBUTTONDOWN, WM_RBUTTONUP,
};
use fractalpus_ghost_hands::tier_contract::contains_anti_bot_pattern;
use serde_json::{json, Value};

use super::desktops::now_ms;
use super::shm_ipc::{decode_input_batch, InputBatchRecord};
use super::{DaemonState, WM_CHAR};

pub(super) const WM_MOUSEMOVE: u32 = 0x0200;
const DEFAULT_DRAG_STEPS: u16 = 10;

pub(super) fn encode_universal_to_window_messages(
    action: &UniversalInputAction,
) -> Vec<EncodedWindowMessage> {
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
        Value::Number(n) => n
            .as_u64()
            .and_then(|v| u16::try_from(v).ok())
            .filter(|&v| v != 0),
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

impl DaemonState {
    pub(super) fn input_dispatch_inner(&self, params: &Value) -> Result<Value, String> {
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
                let h = n
                    .as_u64()
                    .filter(|&v| v > 0)
                    .ok_or_else(|| "invalid_hwnd".to_string())?;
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
                    {
                        let mut controllers = self
                            .copilot_controllers
                            .lock()
                            .unwrap_or_else(|p| p.into_inner());
                        let copilot = controllers.entry(hwnd_u64).or_insert_with(|| {
                            ForegroundCopilotController::new(hwnd_u64, true, interrupt_src.clone())
                        });
                        copilot
                            .check_ready()
                            .map_err(|e| format!("copilot_blocked:{e}"))?;
                    }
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

    pub(super) fn input_batch_inner(&self, params: &Value) -> Result<Value, String> {
        if self.is_kill_switch_engaged() {
            return Err("kill_switch_engaged".to_string());
        }
        let channel = params
            .get("channel")
            .and_then(|v| v.as_str())
            .unwrap_or("post_message");
        if !matches!(channel, "post_message" | "uia" | "send_input") {
            return Err("invalid_channel".to_string());
        }

        let check_action_tier = |item: &Value| -> Result<(), String> {
            for key in ["target_url", "target_title"] {
                if let Some(s) = item.get(key).and_then(|v| v.as_str()) {
                    if !s.is_empty() && contains_anti_bot_pattern(s) {
                        return Err("anti_bot_bypass_forbidden".to_string());
                    }
                }
            }
            if item
                .get("tier")
                .and_then(|v| v.as_str())
                .is_some_and(|t| t.eq_ignore_ascii_case("tier_b"))
            {
                let mut engine = self.tier_contract.lock().unwrap_or_else(|p| p.into_inner());
                let ks = self.is_kill_switch_engaged();
                engine.tier_b_actuate(item, ks, self.dry_run)?;
            }
            Ok(())
        };

        let mut raw_messages: Vec<(u64, u32, usize, isize)> = Vec::new();
        let count: usize;

        if let Some(b64) = params.get("binary_b64").and_then(|v| v.as_str()) {
            let bytes = fractalpus_ghost_hands::perception::fast_path::decode_base64(b64)
                .map_err(|e| format!("bad_args:{e}"))?;
            let mut records = Vec::new();
            decode_input_batch(&bytes, &mut records)?;
            count = records.len();
            for rec in records {
                match rec {
                    InputBatchRecord::PostMessage {
                        hwnd,
                        msg,
                        wparam,
                        lparam,
                    } => {
                        raw_messages.push((hwnd, msg, wparam, lparam));
                    }
                    InputBatchRecord::Move { hwnd, x, y } => {
                        for m in encode_universal_to_window_messages(&UniversalInputAction::Move {
                            client_x: x,
                            client_y: y,
                        }) {
                            raw_messages.push((hwnd, m.msg, m.wparam, m.lparam));
                        }
                    }
                    InputBatchRecord::Click {
                        hwnd,
                        x,
                        y,
                        button,
                    } => {
                        let ua = match button {
                            1 => UniversalInputAction::RightClick {
                                client_x: x,
                                client_y: y,
                            },
                            2 => UniversalInputAction::MiddleClick {
                                client_x: x,
                                client_y: y,
                            },
                            _ => UniversalInputAction::LeftClick {
                                client_x: x,
                                client_y: y,
                            },
                        };
                        for m in encode_universal_to_window_messages(&ua) {
                            raw_messages.push((hwnd, m.msg, m.wparam, m.lparam));
                        }
                    }
                    InputBatchRecord::Key { hwnd, vk, flags } => {
                        let ua = if (flags & 1) != 0 {
                            UniversalInputAction::KeyUp { vk }
                        } else if (flags & 2) != 0 {
                            UniversalInputAction::KeyDown { vk }
                        } else {
                            UniversalInputAction::KeyPress { vk }
                        };
                        for m in encode_universal_to_window_messages(&ua) {
                            raw_messages.push((hwnd, m.msg, m.wparam, m.lparam));
                        }
                    }
                    InputBatchRecord::Scroll {
                        hwnd,
                        x,
                        y,
                        delta_x,
                        delta_y,
                    } => {
                        for m in encode_universal_to_window_messages(
                            &UniversalInputAction::WheelScroll {
                                client_x: x,
                                client_y: y,
                                delta_x,
                                delta_y,
                            },
                        ) {
                            raw_messages.push((hwnd, m.msg, m.wparam, m.lparam));
                        }
                    }
                    InputBatchRecord::UiaInvoke { hwnd, .. } => {
                        raw_messages.push((hwnd, 0, 0, 0));
                    }
                }
            }
        } else if let Some(actions) = params.get("actions").and_then(|v| v.as_array()) {
            count = actions.len();
            for item in actions {
                check_action_tier(item)?;
                let hwnd = item
                    .get("hwnd")
                    .and_then(|v| v.as_u64())
                    .ok_or_else(|| "bad_args:missing_hwnd".to_string())?;
                if let (Some(msg), Some(wparam), Some(lparam)) = (
                    item.get("msg").and_then(|v| v.as_u64()),
                    item.get("wparam").and_then(|v| v.as_u64()),
                    item.get("lparam").and_then(|v| v.as_i64()),
                ) {
                    raw_messages.push((hwnd, msg as u32, wparam as usize, lparam as isize));
                } else {
                    let action_str = item
                        .get("action")
                        .and_then(|v| v.as_str())
                        .filter(|s| !s.is_empty())
                        .ok_or_else(|| "bad_args:missing_action".to_string())?;
                    let ua = parse_universal_input_action(action_str, item)
                        .map_err(|e| e.to_string())?;
                    for m in encode_universal_to_window_messages(&ua) {
                        raw_messages.push((hwnd, m.msg, m.wparam, m.lparam));
                    }
                }
            }
        } else {
            return Err("bad_args:missing_actions_or_binary_b64".to_string());
        }

        let total_msgs = raw_messages.len();

        if self.dry_run {
            return Ok(json!({
                "ok": true,
                "channel": channel,
                "dispatched": count,
                "encoded_messages": total_msgs,
                "dry_run": true,
            }));
        }

        #[cfg(all(windows, feature = "windows_live"))]
        {
            match channel {
                "post_message" => {
                    use windows::Win32::Foundation::{HWND, LPARAM, WPARAM};
                    use windows::Win32::UI::WindowsAndMessaging::{IsWindow, PostMessageW};
                    for &(hwnd_u64, msg, wparam, lparam) in &raw_messages {
                        if self.is_kill_switch_engaged() {
                            return Err("kill_switch_engaged".to_string());
                        }
                        if hwnd_u64 == 0 {
                            return Err("invalid_hwnd".to_string());
                        }
                        let target = HWND(hwnd_u64 as usize as *mut core::ffi::c_void);
                        if !unsafe { IsWindow(target).as_bool() } {
                            return Err("invalid_hwnd".to_string());
                        }
                        unsafe { PostMessageW(target, msg, WPARAM(wparam), LPARAM(lparam)) }
                            .map_err(|e| format!("post_message_failed:{e}"))?;
                    }
                }
                "uia" => {
                    use fractalpus_ghost_hands::ActionChannelBackend;
                    for &(hwnd_u64, _, _, _) in &raw_messages {
                        if self.is_kill_switch_engaged() {
                            return Err("kill_switch_engaged".to_string());
                        }
                        let req = fractalpus_ghost_hands::RouteRequest::new(hwnd_u64, "invoke");
                        self.router_backend.uia_invoke(&req)?;
                    }
                }
                "send_input" => {
                    let interrupt_src = self
                        .session_interrupt_source
                        .lock()
                        .unwrap_or_else(|p| p.into_inner())
                        .clone();
                    for &(hwnd_u64, _, _, _) in &raw_messages {
                        if self.is_kill_switch_engaged() {
                            return Err("kill_switch_engaged".to_string());
                        }
                        let mut controllers = self
                            .copilot_controllers
                            .lock()
                            .unwrap_or_else(|p| p.into_inner());
                        let copilot = controllers.entry(hwnd_u64).or_insert_with(|| {
                            ForegroundCopilotController::new(hwnd_u64, true, interrupt_src.clone())
                        });
                        copilot
                            .check_ready()
                            .map_err(|e| format!("copilot_blocked:{e}"))?;
                    }
                }
                _ => return Err("invalid_channel".to_string()),
            }

            Ok(json!({
                "ok": true,
                "channel": channel,
                "dispatched": count,
                "encoded_messages": total_msgs,
                "dry_run": false,
            }))
        }

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            Err("windows_live_not_enabled".to_string())
        }
    }
}
