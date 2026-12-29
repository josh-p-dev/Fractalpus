//! Parse hosted and IPC responses, project boxes into snapshot coordinates, and gate results.

use serde_json::Value;

use super::redaction::redact_diagnostic;
use super::{
    apply_confidence_gate, VisionQuery, VisionQueryStatus, VisionReceipt, VisionResult,
    VisionTaskKind,
};
use crate::perception::snapshot::Rect;

fn extract_usage_tokens(value: &Value) -> (Option<u64>, Option<u64>) {
    let Some(usage) = value.get("usage").and_then(Value::as_object) else {
        return (None, None);
    };
    let input = usage
        .get("input_tokens")
        .or_else(|| usage.get("prompt_tokens"))
        .and_then(Value::as_u64);
    let output = usage
        .get("output_tokens")
        .or_else(|| usage.get("completion_tokens"))
        .and_then(Value::as_u64);
    (input, output)
}

fn extract_noul_value(val: &Value) -> Option<f64> {
    if let Some(f) = val.as_f64() {
        return (f.is_finite() && (0.0..=1.0).contains(&f)).then_some(f);
    }
    if let Some(obj) = val.as_object() {
        // Validate every supplied recognized probability field before selecting preferred value
        // so shadowed invalid fields (e.g. `{"noul":1,"probability":1.7}`) fail closed.
        let mut preferred: Option<f64> = None;
        for key in ["noul", "score", "probability"] {
            if let Some(v) = obj.get(key) {
                let f = v.as_f64()?;
                if !f.is_finite() || !(0.0..=1.0).contains(&f) {
                    return None;
                }
                if preferred.is_none() {
                    preferred = Some(f);
                }
            }
        }
        return preferred;
    }
    None
}

fn parse_optional_strict_confidence_field(
    obj: &serde_json::Map<String, Value>,
) -> Result<Option<f64>, &'static str> {
    match obj.get("confidence") {
        None => Ok(None),
        Some(v) => match v.as_f64() {
            Some(c) if c.is_finite() && (0.0..=1.0).contains(&c) => Ok(Some(c)),
            _ => Err("hosted_jev_invalid_box_confidence"),
        },
    }
}

fn project_normalized_box_to_rect(
    box_obj: &serde_json::Map<String, Value>,
    crop_rect: Rect,
) -> Option<Rect> {
    if crop_rect.width == 0 || crop_rect.height == 0 {
        return None;
    }
    let top = box_obj.get("top")?.as_f64()?;
    let bottom = box_obj.get("bottom")?.as_f64()?;
    let left = box_obj.get("left")?.as_f64()?;
    let right = box_obj.get("right")?.as_f64()?;
    if ![top, bottom, left, right]
        .iter()
        .all(|v| v.is_finite() && (0.0..=1.0).contains(v))
    {
        return None;
    }
    // Reject zero-area or inverted normalized bounds before projection.
    if top >= bottom || left >= right {
        return None;
    }

    let tile_x0 = crop_rect.x;
    let tile_y0 = crop_rect.y;
    let tile_x1 = crop_rect.x.checked_add(crop_rect.width)?;
    let tile_y1 = crop_rect.y.checked_add(crop_rect.height)?;
    let cw = crop_rect.width as f64;
    let ch = crop_rect.height as f64;
    // Round absolute coordinates ties-to-even for parity with Python `jev_vision_pyramid.py:1751-1765`.
    let rx0 = ((tile_x0 as f64) + left * cw).round_ties_even() as u32;
    let ry0 = ((tile_y0 as f64) + top * ch).round_ties_even() as u32;
    let rx1 = ((tile_x0 as f64) + right * cw).round_ties_even() as u32;
    let ry1 = ((tile_y0 as f64) + bottom * ch).round_ties_even() as u32;
    let cx0 = rx0.clamp(tile_x0, tile_x1);
    let cy0 = ry0.clamp(tile_y0, tile_y1);
    let cx1 = rx1.clamp(tile_x0, tile_x1);
    let cy1 = ry1.clamp(tile_y0, tile_y1);
    // Reject collapsed zero-area projected rectangles without minimum-size fabrication.
    if cx1 <= cx0 || cy1 <= cy0 {
        return None;
    }

    Some(Rect {
        x: cx0,
        y: cy0,
        width: cx1 - cx0,
        height: cy1 - cy0,
    })
}

fn extract_best_box_candidate<'a>(
    raw_box_node: &'a Value,
    crop_rect: Rect,
) -> Result<Option<(Rect, Option<f64>, Option<String>)>, &'static str> {
    if raw_box_node.is_null() {
        return Ok(None);
    }
    let Some(node_obj) = raw_box_node.as_object() else {
        return Err("hosted_jev_invalid_box_answer");
    };

    // Case 1: direct `{ "top", "bottom", "left", "right", ... }`
    if node_obj.contains_key("top")
        || node_obj.contains_key("bottom")
        || node_obj.contains_key("left")
        || node_obj.contains_key("right")
    {
        let rect = project_normalized_box_to_rect(node_obj, crop_rect)
            .ok_or("hosted_jev_invalid_box_coords")?;
        let conf = parse_optional_strict_confidence_field(node_obj)?;
        let label = node_obj
            .get("label")
            .and_then(Value::as_str)
            .map(str::to_string);
        return Ok(Some((rect, conf, label)));
    }

    // Case 2: nested `{ "box": { ... }, "confidence"?: ..., "label"?: ... }`
    if let Some(inner) = node_obj.get("box") {
        let wrapper_conf = parse_optional_strict_confidence_field(node_obj)?;
        if inner.is_null() {
            return Ok(None);
        }
        let inner_map = inner.as_object().ok_or("hosted_jev_invalid_box_answer")?;
        let rect = project_normalized_box_to_rect(inner_map, crop_rect)
            .ok_or("hosted_jev_invalid_box_coords")?;
        let inner_conf = parse_optional_strict_confidence_field(inner_map)?;
        let conf = inner_conf.or(wrapper_conf);
        let label = inner_map
            .get("label")
            .and_then(Value::as_str)
            .or_else(|| node_obj.get("label").and_then(Value::as_str))
            .map(str::to_string);
        return Ok(Some((rect, conf, label)));
    }

    // Case 3: array `{ "boxes": [ { ... }, ... ], "confidence"?: ... }`
    // Strictly validate wrapper confidence first and inherit when a candidate lacks its own.
    if let Some(boxes_val) = node_obj.get("boxes") {
        let wrapper_conf = parse_optional_strict_confidence_field(node_obj)?;
        let boxes = boxes_val
            .as_array()
            .ok_or("hosted_jev_invalid_box_answer")?;
        if boxes.is_empty() {
            return Ok(None);
        }
        let mut best: Option<(Rect, Option<f64>, Option<String>)> = None;
        for item in boxes {
            let item_map = item.as_object().ok_or("hosted_jev_invalid_box_answer")?;
            let (box_map, item_conf) = if let Some(nested) = item_map.get("box") {
                let item_wrapper_conf = parse_optional_strict_confidence_field(item_map)?;
                let inner_map = nested.as_object().ok_or("hosted_jev_invalid_box_answer")?;
                let inner_conf = parse_optional_strict_confidence_field(inner_map)?;
                (inner_map, inner_conf.or(item_wrapper_conf))
            } else {
                (item_map, parse_optional_strict_confidence_field(item_map)?)
            };
            let rect = project_normalized_box_to_rect(box_map, crop_rect)
                .ok_or("hosted_jev_invalid_box_coords")?;
            let label = box_map
                .get("label")
                .and_then(Value::as_str)
                .or_else(|| item_map.get("label").and_then(Value::as_str))
                .or_else(|| node_obj.get("label").and_then(Value::as_str))
                .map(str::to_string);

            let replace = match &best {
                None => true,
                Some((_, best_conf, _)) => item_conf.unwrap_or(-1.0) > best_conf.unwrap_or(-1.0),
            };
            if replace {
                best = Some((rect, item_conf, label));
            }
        }
        return Ok(best.map(|(rect, item_conf, label)| (rect, item_conf.or(wrapper_conf), label)));
    }

    Ok(None)
}

pub(super) fn parse_hosted_jev_json_result(
    query: &VisionQuery,
    json_body: &str,
    endpoint_url: &str,
    http_status: u16,
    latency_ms: u64,
    attempts: u32,
) -> (VisionResult, VisionReceipt) {
    let base_receipt = |model_id: Option<String>,
                        input_tokens: Option<u64>,
                        output_tokens: Option<u64>| VisionReceipt {
        hosted: true,
        simulated: false,
        model_id,
        endpoint_url: Some(endpoint_url.to_string()),
        http_status: Some(http_status),
        latency_ms,
        attempts,
        input_tokens,
        output_tokens,
    };

    let value: Value = match serde_json::from_str::<Value>(json_body.trim()) {
        Ok(v) if v.is_object() => v,
        _ => {
            return (
                VisionResult {
                    query_id: query.query_id,
                    status: VisionQueryStatus::Unavailable,
                    label: None,
                    localized_rect: None,
                    confidence_milli: 0,
                    abstention_reason: Some("hosted_jev_invalid_json".into()),
                },
                base_receipt(None, None, None),
            );
        }
    };

    let answered_model = value
        .get("model")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string);
    let (input_tokens, output_tokens) = extract_usage_tokens(&value);

    let Some(model_id) = answered_model else {
        return (
            VisionResult {
                query_id: query.query_id,
                status: VisionQueryStatus::Unavailable,
                label: None,
                localized_rect: None,
                confidence_milli: 0,
                abstention_reason: Some("hosted_jev_missing_model".into()),
            },
            base_receipt(None, input_tokens, output_tokens),
        );
    };

    let receipt = base_receipt(Some(model_id), input_tokens, output_tokens);

    let Some(answers) = value.get("answers").and_then(Value::as_object) else {
        return (
            VisionResult {
                query_id: query.query_id,
                status: VisionQueryStatus::Unavailable,
                label: None,
                localized_rect: None,
                confidence_milli: 0,
                abstention_reason: Some("hosted_jev_missing_answers".into()),
            },
            receipt,
        );
    };

    let Some(present_noul) = answers.get("target_present").and_then(extract_noul_value) else {
        return (
            VisionResult {
                query_id: query.query_id,
                status: VisionQueryStatus::Unavailable,
                label: None,
                localized_rect: None,
                confidence_milli: 0,
                abstention_reason: Some("hosted_jev_invalid_or_missing_presence".into()),
            },
            receipt,
        );
    };

    match query.task {
        VisionTaskKind::Classify => {
            let confidence_milli = (present_noul.clamp(0.0, 1.0) * 1000.0).round() as u32;
            let label = answers
                .get("target_present")
                .and_then(|v| v.get("label"))
                .and_then(Value::as_str)
                .map(str::to_string)
                .or_else(|| Some(query.prompt.clone()));
            (
                apply_confidence_gate(query, label, None, confidence_milli),
                receipt,
            )
        }
        VisionTaskKind::Search | VisionTaskKind::Localize => {
            let Some(raw_box_node) = answers.get("target_box") else {
                let conf = (present_noul.clamp(0.0, 1.0) * 1000.0).round() as u32;
                return (
                    VisionResult {
                        query_id: query.query_id,
                        status: VisionQueryStatus::Abstained,
                        label: None,
                        localized_rect: None,
                        confidence_milli: conf,
                        abstention_reason: Some("hosted_jev_target_not_found".into()),
                    },
                    receipt,
                );
            };

            let candidate = match extract_best_box_candidate(raw_box_node, query.crop.rect) {
                Ok(Some(c)) => c,
                Ok(None) => {
                    let conf = (present_noul.clamp(0.0, 1.0) * 1000.0).round() as u32;
                    return (
                        VisionResult {
                            query_id: query.query_id,
                            status: VisionQueryStatus::Abstained,
                            label: None,
                            localized_rect: None,
                            confidence_milli: conf,
                            abstention_reason: Some("hosted_jev_target_not_found".into()),
                        },
                        receipt,
                    );
                }
                Err(reason) => {
                    return (
                        VisionResult {
                            query_id: query.query_id,
                            status: VisionQueryStatus::Unavailable,
                            label: None,
                            localized_rect: None,
                            confidence_milli: 0,
                            abstention_reason: Some(reason.into()),
                        },
                        receipt,
                    );
                }
            };

            let (projected_rect, box_conf, box_label) = candidate;
            let combined_conf = match box_conf {
                Some(b) => b.min(present_noul),
                None => present_noul,
            };
            let confidence_milli = (combined_conf.clamp(0.0, 1.0) * 1000.0).round() as u32;
            let label = box_label.or_else(|| Some(query.prompt.clone()));

            (
                apply_confidence_gate(query, label, Some(projected_rect), confidence_milli),
                receipt,
            )
        }
    }
}

/// IPC-only flat bridge JSON parser (`IpcLoopback` / `IpcNamedPipe`).
#[cfg(test)]
pub(super) fn parse_bridge_json_result(query: &VisionQuery, json: &str) -> VisionResult {
    parse_bridge_json_result_with_secrets(query, json, &[])
}

pub(super) fn parse_bridge_json_result_with_secrets(
    query: &VisionQuery,
    json: &str,
    extra_secrets: &[&str],
) -> VisionResult {
    let value: Value = match serde_json::from_str::<Value>(json.trim()) {
        Ok(v) if v.is_object() => v,
        _ => {
            return VisionResult {
                query_id: query.query_id,
                status: VisionQueryStatus::Unavailable,
                label: None,
                localized_rect: None,
                confidence_milli: 0,
                abstention_reason: Some("bridge_invalid_json".into()),
            };
        }
    };

    let status_str = value
        .get("status")
        .and_then(Value::as_str)
        .map(|s| s.to_ascii_lowercase());
    let reason = value
        .get("abstention_reason")
        .and_then(Value::as_str)
        .or_else(|| value.get("reason").and_then(Value::as_str))
        .map(|s| redact_diagnostic(s, extra_secrets))
        .filter(|s| !s.is_empty());

    if status_str.as_deref() == Some("unavailable") {
        return VisionResult {
            query_id: query.query_id,
            status: VisionQueryStatus::Unavailable,
            label: None,
            localized_rect: None,
            confidence_milli: 0,
            abstention_reason: Some(reason.unwrap_or_else(|| "bridge_unavailable".into())),
        };
    }

    let abstained = value.get("abstained").and_then(Value::as_bool) == Some(true)
        || value.get("found").and_then(Value::as_bool) == Some(false)
        || status_str.as_deref() == Some("abstained");
    if abstained {
        return VisionResult {
            query_id: query.query_id,
            status: VisionQueryStatus::Abstained,
            label: None,
            localized_rect: None,
            confidence_milli: 0,
            abstention_reason: Some(reason.unwrap_or_else(|| "bridge_abstained".into())),
        };
    }

    let confidence_milli = if let Some(milli) = value
        .get("confidence_milli")
        .and_then(Value::as_u64)
        .and_then(|v| u32::try_from(v).ok())
    {
        milli
    } else if let Some(conf) = value.get("confidence").and_then(Value::as_f64) {
        (conf.clamp(0.0, 1.0) * 1000.0).round() as u32
    } else {
        return VisionResult {
            query_id: query.query_id,
            status: VisionQueryStatus::Unavailable,
            label: None,
            localized_rect: None,
            confidence_milli: 0,
            abstention_reason: Some("bridge_invalid_json_missing_confidence".into()),
        };
    };

    let label = value
        .get("label")
        .and_then(Value::as_str)
        .map(str::to_string);
    let rect = value
        .get("rect")
        .or_else(|| value.get("localized_rect"))
        .and_then(Value::as_object)
        .and_then(|obj| {
            let x = u32::try_from(obj.get("x")?.as_u64()?).ok()?;
            let y = u32::try_from(obj.get("y")?.as_u64()?).ok()?;
            let width = u32::try_from(obj.get("width")?.as_u64()?).ok()?;
            let height = u32::try_from(obj.get("height")?.as_u64()?).ok()?;
            Some(Rect {
                x,
                y,
                width,
                height,
            })
        });

    apply_confidence_gate(query, label, rect, confidence_milli)
}
