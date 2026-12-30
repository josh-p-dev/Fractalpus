use fractalpus_ghost_hands::platform::{
    encode_action, interpolate_drag_points, pack_client_coords, parse_vk_name,
    EncodedWindowMessage, MouseButton, UniversalInputAction, WindowMessageAction, MK_LBUTTON,
    MK_MBUTTON, MK_RBUTTON, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP,
    WM_RBUTTONDOWN, WM_RBUTTONUP,
};

use super::types::InputCliArgs;

const WM_MOUSEMOVE: u32 = 0x0200;

pub(crate) fn parse_mouse_button(raw: &str) -> Result<MouseButton, String> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "left" => Ok(MouseButton::Left),
        "right" => Ok(MouseButton::Right),
        "middle" => Ok(MouseButton::Middle),
        other => Err(format!(
            "invalid --button: {other} (expected: left|right|middle)"
        )),
    }
}

pub(crate) fn build_universal_input_action(
    args: &InputCliArgs,
) -> Result<UniversalInputAction, String> {
    let req_xy = |name: &str| -> Result<(i32, i32), String> {
        let x = args
            .x
            .ok_or_else(|| format!("{name} requires --x and --y"))?;
        let y = args
            .y
            .ok_or_else(|| format!("{name} requires --x and --y"))?;
        Ok((x, y))
    };
    let req_vk = |name: &str| -> Result<u16, String> {
        let raw = args
            .vk
            .as_deref()
            .ok_or_else(|| format!("{name} requires --vk"))?;
        parse_vk_name(raw).ok_or_else(|| format!("invalid virtual key for --vk: {raw}"))
    };

    match args.action.as_str() {
        "move" => {
            let (client_x, client_y) = req_xy("move")?;
            Ok(UniversalInputAction::Move { client_x, client_y })
        }
        "left_click" => {
            let (client_x, client_y) = req_xy("left_click")?;
            Ok(UniversalInputAction::LeftClick { client_x, client_y })
        }
        "right_click" => {
            let (client_x, client_y) = req_xy("right_click")?;
            Ok(UniversalInputAction::RightClick { client_x, client_y })
        }
        "middle_click" => {
            let (client_x, client_y) = req_xy("middle_click")?;
            Ok(UniversalInputAction::MiddleClick { client_x, client_y })
        }
        "double_click" => {
            let (client_x, client_y) = req_xy("double_click")?;
            Ok(UniversalInputAction::DoubleClick { client_x, client_y })
        }
        "mouse_down" => {
            let (client_x, client_y) = req_xy("mouse_down")?;
            let button = parse_mouse_button(&args.button)?;
            Ok(UniversalInputAction::MouseDown {
                button,
                client_x,
                client_y,
            })
        }
        "mouse_up" => {
            let (client_x, client_y) = req_xy("mouse_up")?;
            let button = parse_mouse_button(&args.button)?;
            Ok(UniversalInputAction::MouseUp {
                button,
                client_x,
                client_y,
            })
        }
        "drag" => {
            let (from_x, from_y) = req_xy("drag")?;
            let to_x = args
                .to_x
                .ok_or_else(|| "drag requires --to-x and --to-y".to_string())?;
            let to_y = args
                .to_y
                .ok_or_else(|| "drag requires --to-x and --to-y".to_string())?;
            Ok(UniversalInputAction::Drag {
                from_x,
                from_y,
                to_x,
                to_y,
                steps: args.steps.max(1),
            })
        }
        "scroll" | "wheel_scroll" => {
            if args.delta_x.is_none() && args.delta_y.is_none() {
                return Err("scroll requires --delta-x or --delta-y".to_string());
            }
            Ok(UniversalInputAction::WheelScroll {
                client_x: args.x.unwrap_or(0),
                client_y: args.y.unwrap_or(0),
                delta_x: args.delta_x.unwrap_or(0),
                delta_y: args.delta_y.unwrap_or(0),
            })
        }
        "key_press" => Ok(UniversalInputAction::KeyPress {
            vk: req_vk("key_press")?,
        }),
        "key_down" => Ok(UniversalInputAction::KeyDown {
            vk: req_vk("key_down")?,
        }),
        "key_up" => Ok(UniversalInputAction::KeyUp {
            vk: req_vk("key_up")?,
        }),
        "key_chord" => {
            let vk = req_vk("key_chord")?;
            if args.modifiers.is_empty() {
                return Err("key_chord requires non-empty --modifiers".to_string());
            }
            let mut parsed_mods = Vec::with_capacity(args.modifiers.len());
            for m in &args.modifiers {
                let code = parse_vk_name(m)
                    .ok_or_else(|| format!("invalid modifier key in --modifiers: {m}"))?;
                parsed_mods.push(code);
            }
            Ok(UniversalInputAction::KeyChord {
                modifiers: parsed_mods,
                vk,
            })
        }
        "type_unicode" => {
            let text = args
                .text
                .clone()
                .ok_or_else(|| "type_unicode requires --text".to_string())?;
            if text.is_empty() {
                return Err("type_unicode requires non-empty --text".to_string());
            }
            Ok(UniversalInputAction::TypeUnicode { text })
        }
        other => Err(format!("unknown input action: {other}")),
    }
}

pub(crate) fn encode_universal_for_window_message(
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
        UniversalInputAction::Drag {
            from_x,
            from_y,
            to_x,
            to_y,
            steps,
        } => {
            let points = interpolate_drag_points(*from_x, *from_y, *to_x, *to_y, *steps);
            let mut out = Vec::with_capacity(points.len() + 1);
            out.push(EncodedWindowMessage {
                msg: WM_LBUTTONDOWN,
                wparam: MK_LBUTTON,
                lparam: pack_client_coords(*from_x, *from_y),
            });
            for &(px, py) in points.iter().skip(1) {
                out.push(EncodedWindowMessage {
                    msg: WM_MOUSEMOVE,
                    wparam: MK_LBUTTON,
                    lparam: pack_client_coords(px, py),
                });
            }
            out.push(EncodedWindowMessage {
                msg: WM_LBUTTONUP,
                wparam: 0,
                lparam: pack_client_coords(*to_x, *to_y),
            });
            out
        }
        UniversalInputAction::WheelScroll {
            client_x,
            client_y,
            delta_x,
            delta_y,
        } => {
            let mut out = Vec::with_capacity(2);
            if *delta_y != 0 {
                let d = (*delta_y).clamp(i16::MIN as i32, i16::MAX as i32) as i16;
                out.extend(encode_action(&WindowMessageAction::WheelScroll {
                    x: *client_x,
                    y: *client_y,
                    delta: d,
                    horizontal: false,
                }));
            }
            if *delta_x != 0 {
                let d = (*delta_x).clamp(i16::MIN as i32, i16::MAX as i32) as i16;
                out.extend(encode_action(&WindowMessageAction::WheelScroll {
                    x: *client_x,
                    y: *client_y,
                    delta: d,
                    horizontal: true,
                }));
            }
            out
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
        UniversalInputAction::KeyChord { modifiers, vk } => {
            encode_action(&WindowMessageAction::KeyChord {
                modifiers: modifiers.clone(),
                vk: *vk,
            })
        }
        UniversalInputAction::TypeUnicode { text } => {
            encode_action(&WindowMessageAction::TextBurst { text: text.clone() })
        }
    }
}
