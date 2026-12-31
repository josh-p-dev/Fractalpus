//! Adapter tests and shared environment guards.

use std::io::BufReader;
use std::sync::atomic::Ordering;
use std::sync::Mutex;

use super::bridge::{normalize_hosted_endpoint, read_bounded_line};
use super::hosted::{
    encode_rgba_png, estimate_uncompressed_png_base64_len, read_bounded_body_exact,
};
use super::queries::{make_sample_query, make_snapshot};
use super::responses::{
    parse_bridge_json_result, parse_bridge_json_result_with_secrets, parse_hosted_jev_json_result,
};
use super::*;
use crate::perception::batcher::{BudgetLimits, QueryKind, TileSubscriptionBatcher};
use crate::perception::snapshot::{PerceptionError, Rect};

static ENV_LOCK: Mutex<()> = Mutex::new(());

/// Serializes env-sensitive tests and clears `FRACTALPUS_GHOST_HANDS_KILL_SWITCH`
/// for the duration of the guard, restoring the previous value on drop.
struct KillSwitchEnvGuard {
    _lock: std::sync::MutexGuard<'static, ()>,
    prev_kill_switch: Option<String>,
}

impl KillSwitchEnvGuard {
    fn clear() -> Self {
        let lock = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let prev_kill_switch = std::env::var("FRACTALPUS_GHOST_HANDS_KILL_SWITCH").ok();
        std::env::remove_var("FRACTALPUS_GHOST_HANDS_KILL_SWITCH");
        Self {
            _lock: lock,
            prev_kill_switch,
        }
    }
}

impl Drop for KillSwitchEnvGuard {
    fn drop(&mut self) {
        match &self.prev_kill_switch {
            Some(v) => std::env::set_var("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", v),
            None => std::env::remove_var("FRACTALPUS_GHOST_HANDS_KILL_SWITCH"),
        }
    }
}

struct TestTempFileGuard(std::path::PathBuf);

impl Drop for TestTempFileGuard {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

fn unique_test_file(tag: &str) -> std::path::PathBuf {
    static SEQ: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let n = SEQ.fetch_add(1, Ordering::Relaxed);
    std::env::temp_dir().join(format!(
        "fractalpus_vision_test_{}_{}_{}.tmp",
        tag,
        std::process::id(),
        n
    ))
}

#[test]
fn tile_crop_extracts_bounded_rgba_subrect_and_rejects_invalid() {
    let snap = make_snapshot(4, 4);
    let crop = TileCrop::from_snapshot(
        &snap,
        Rect {
            x: 1,
            y: 2,
            width: 2,
            height: 2,
        },
    )
    .unwrap();
    assert_eq!(crop.width, 2);
    assert_eq!(crop.height, 2);
    assert_eq!(crop.pixels_rgba.len(), 2 * 2 * 4);
    assert_eq!(&crop.pixels_rgba[0..4], &[1, 2, 0xAA, 0xFF]);
    assert_eq!(&crop.pixels_rgba[12..16], &[2, 3, 0xAA, 0xFF]);

    assert_eq!(
        TileCrop::from_snapshot(
            &snap,
            Rect {
                x: 0,
                y: 0,
                width: 0,
                height: 1,
            },
        ),
        Err(PerceptionError::EmptyCrop)
    );
    assert_eq!(
        TileCrop::from_snapshot(
            &snap,
            Rect {
                x: 3,
                y: 0,
                width: 2,
                height: 1,
            },
        ),
        Err(PerceptionError::OutOfBounds)
    );
}

#[test]
fn confidence_gate_abstains_below_threshold_and_resolves_at_or_above() {
    let snap = make_snapshot(4, 4);
    let rect = Rect {
        x: 0,
        y: 0,
        width: 2,
        height: 2,
    };
    let crop = TileCrop::from_snapshot(&snap, rect).unwrap();
    let query = VisionQuery {
        query_id: 7,
        task: VisionTaskKind::Localize,
        prompt: "find submit".into(),
        crop,
        confidence_threshold_milli: 800,
        snapshot_revision: 3,
        binding_id: 42,
    };

    let low = apply_confidence_gate(&query, Some("btn".into()), Some(rect), 799);
    assert_eq!(low.status, VisionQueryStatus::Abstained);
    assert!(low.label.is_none());
    assert!(low.localized_rect.is_none());
    assert!(low
        .abstention_reason
        .as_deref()
        .is_some_and(|r| !r.is_empty()));
    assert!(low
        .into_remote_hypothesis(1, QueryKind::Box, 42, 3, 200)
        .is_none());

    let high = apply_confidence_gate(&query, Some("btn".into()), Some(rect), 800);
    assert_eq!(high.status, VisionQueryStatus::Resolved);
    assert_eq!(high.label.as_deref(), Some("btn"));
    assert_eq!(high.localized_rect, Some(rect));
    assert!(high.abstention_reason.is_none());
    let hyp = high
        .into_remote_hypothesis(1, QueryKind::Box, 42, 3, 200)
        .expect("resolved result should convert");
    assert_eq!(hyp.question_id, 7);
    assert_eq!(hyp.proposed_binding_id, 42);
    assert_eq!(hyp.proposed_revision, 3);
}

#[test]
fn mock_client_marks_simulated_receipt_and_dispatch_dirty_tile_batch() {
    let snap = make_snapshot(4, 4);
    let rect = Rect {
        x: 0,
        y: 0,
        width: 2,
        height: 2,
    };
    let crop = TileCrop::from_snapshot(&snap, rect).unwrap();
    let queries = vec![
        VisionQuery {
            query_id: 1,
            task: VisionTaskKind::Localize,
            prompt: "button".into(),
            crop: crop.clone(),
            confidence_threshold_milli: 700,
            snapshot_revision: 3,
            binding_id: 42,
        },
        VisionQuery {
            query_id: 2,
            task: VisionTaskKind::Classify,
            prompt: "state".into(),
            crop,
            confidence_threshold_milli: 900,
            snapshot_revision: 3,
            binding_id: 42,
        },
    ];

    let client = LocalMockVisionClient::new("ok", 800);
    let (_, sim_receipt) = client.evaluate_with_receipt(&queries[0]);
    assert!(!sim_receipt.hosted);
    assert!(sim_receipt.simulated);

    let mut batcher = TileSubscriptionBatcher::new(BudgetLimits {
        max_requests: 10,
        max_units: 100,
        max_bytes: 10_000,
        max_in_flight: 4,
    });

    let results =
        dispatch_dirty_tile_batch(&client, &mut batcher, &queries, 3, "app", 500, 200).unwrap();
    assert_eq!(results.len(), 2);
    assert_eq!(results[0].status, VisionQueryStatus::Resolved);
    assert_eq!(results[1].status, VisionQueryStatus::Abstained);
    assert_eq!(batcher.usage().in_flight, 0);

    let unavail_client = LocalMockVisionClient::unavailable();
    let (unavail, unavail_receipt) = unavail_client.evaluate_with_receipt(&queries[0]);
    assert_eq!(unavail.status, VisionQueryStatus::Unavailable);
    assert!(unavail
        .abstention_reason
        .as_deref()
        .is_some_and(|r| !r.is_empty()));
    assert!(!unavail_receipt.hosted);
    assert!(unavail_receipt.simulated);
}

#[test]
fn jev_bridge_kill_switch_file_fails_closed() {
    let _env = KillSwitchEnvGuard::clear();
    let kill_path = unique_test_file("kill_flag");
    let _guard = TestTempFileGuard(kill_path.clone());

    let client = JevBridgeVisionClient {
        kill_switch_file: Some(kill_path.clone()),
        ..JevBridgeVisionClient::default()
    };
    // Verify env kill switch is not masking file-switch behavior.
    assert!(!client.is_kill_switch_active());

    std::fs::write(&kill_path, b"1").unwrap();
    assert!(client.is_kill_switch_active());
    let query = make_sample_query(99, VisionTaskKind::Search);
    let res = client.evaluate(&query);
    assert_eq!(res.status, VisionQueryStatus::Unavailable);
    assert_eq!(res.abstention_reason.as_deref(), Some("kill_switch_active"));
}

#[test]
fn hosted_http_rejects_response_bypass_invalid_confidence_and_supports_box_list() {
    let mut query = make_sample_query(21, VisionTaskKind::Localize);
    query.confidence_threshold_milli = 800;

    // P1 #1: Flat bridge payload `{"confidence":1}` without model/answers must fail closed.
    let (bypass_res, bypass_rcpt) = parse_hosted_jev_json_result(
        &query,
        r#"{"confidence": 1}"#,
        "https://api.typesafe.ai/v1/systemone",
        200,
        5,
        1,
    );
    assert_eq!(bypass_res.status, VisionQueryStatus::Unavailable);
    assert_eq!(
        bypass_res.abstention_reason.as_deref(),
        Some("hosted_jev_missing_model")
    );
    assert_eq!(bypass_rcpt.model_id, None);

    // P1 #1: Missing answers object must fail closed.
    let (no_ans_res, _) = parse_hosted_jev_json_result(
        &query,
        r#"{"model":"jev-1.16.0","confidence":0.99}"#,
        "https://api.typesafe.ai/v1/systemone",
        200,
        5,
        1,
    );
    assert_eq!(no_ans_res.status, VisionQueryStatus::Unavailable);
    assert_eq!(
        no_ans_res.abstention_reason.as_deref(),
        Some("hosted_jev_missing_answers")
    );

    // P1 #2 & Pass-3 P2 #4: Missing target_present or shadowed invalid probability
    // (e.g. `{"noul":1,"probability":1.7}`) fails closed even when target_box is valid.
    for bad_presence in [
        r#"{"model":"jev-1.16.0","answers":{"target_box":{"top":0.1,"bottom":0.5,"left":0.1,"right":0.5,"confidence":0.95}}}"#,
        r#"{"model":"jev-1.16.0","answers":{"target_present":{"noul":1,"probability":1.7},"target_box":{"top":0.1,"bottom":0.5,"left":0.1,"right":0.5,"confidence":0.95}}}"#,
        r#"{"model":"jev-1.16.0","answers":{"target_present":{"noul":1,"score":"bad"},"target_box":{"top":0.1,"bottom":0.5,"left":0.1,"right":0.5,"confidence":0.95}}}"#,
    ] {
        let (no_pres_res, _) = parse_hosted_jev_json_result(
            &query,
            bad_presence,
            "https://api.typesafe.ai/v1/systemone",
            200,
            5,
            1,
        );
        assert_eq!(no_pres_res.status, VisionQueryStatus::Unavailable);
        assert_eq!(
            no_pres_res.abstention_reason.as_deref(),
            Some("hosted_jev_invalid_or_missing_presence")
        );
    }

    // P1 #2: Out-of-range box confidence fails closed (never falls back to target_present).
    let (bad_conf_res, _) = parse_hosted_jev_json_result(
        &query,
        r#"{"model":"jev-1.16.0","answers":{"target_present":{"noul":0.95},"target_box":{"top":0.1,"bottom":0.5,"left":0.1,"right":0.5,"confidence":1.7}}}"#,
        "https://api.typesafe.ai/v1/systemone",
        200,
        5,
        1,
    );
    assert_eq!(bad_conf_res.status, VisionQueryStatus::Unavailable);
    assert_eq!(
        bad_conf_res.abstention_reason.as_deref(),
        Some("hosted_jev_invalid_box_confidence")
    );

    // P2 #11: `boxes` array selects highest-confidence valid candidate.
    let (boxes_res, _) = parse_hosted_jev_json_result(
        &query,
        r#"{"model":"jev-1.16.0","answers":{"target_present":{"noul":0.95},"target_box":{"boxes":[{"top":0.0,"bottom":0.2,"left":0.0,"right":0.2,"confidence":0.72,"label":"weak"},{"top":0.2,"bottom":0.6,"left":0.1,"right":0.5,"confidence":0.91,"label":"best"}]}}}"#,
        "https://api.typesafe.ai/v1/systemone",
        200,
        5,
        1,
    );
    assert_eq!(boxes_res.status, VisionQueryStatus::Resolved);
    assert_eq!(boxes_res.label.as_deref(), Some("best"));
    assert_eq!(boxes_res.confidence_milli, 910);

    // P1 #4: `boxes` array inherits wrapper confidence when candidate lacks its own
    // (presence=1.0, wrapper confidence=0.1, threshold=800 -> must abstain at 100, NOT resolve at 1000).
    let (wrapper_abstain, _) = parse_hosted_jev_json_result(
        &query,
        r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"confidence":0.1,"boxes":[{"top":0.2,"bottom":0.6,"left":0.1,"right":0.5}]}}}"#,
        "https://api.typesafe.ai/v1/systemone",
        200,
        5,
        1,
    );
    assert_eq!(wrapper_abstain.status, VisionQueryStatus::Abstained);
    assert_eq!(wrapper_abstain.confidence_milli, 100);
    assert!(wrapper_abstain.localized_rect.is_none());

    // P1 #4: Invalid wrapper confidence in `boxes` array or nested `box` must fail closed.
    for bad_wrapper in [
        r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"confidence":1.7,"boxes":[{"top":0.2,"bottom":0.6,"left":0.1,"right":0.5}]}}}"#,
        r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"confidence":"bad","boxes":[{"top":0.2,"bottom":0.6,"left":0.1,"right":0.5,"confidence":0.95}]}}}"#,
        r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"confidence":-0.1,"box":{"top":0.2,"bottom":0.6,"left":0.1,"right":0.5,"confidence":0.95}}}}"#,
    ] {
        let (res, _) = parse_hosted_jev_json_result(
            &query,
            bad_wrapper,
            "https://api.typesafe.ai/v1/systemone",
            200,
            5,
            1,
        );
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert_eq!(
            res.abstention_reason.as_deref(),
            Some("hosted_jev_invalid_box_confidence")
        );
    }

    // P1 #5: Zero-area normalized box (all 1s), collapsed projected box, and ties-to-even
    // collapsed edge (`origin_x=10, width=100, left=0.0, right=0.005` -> 10.5 rounds to 10)
    // must all be rejected rather than fabricating a 1x1 hit.
    for collapsed in [
        r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"top":1,"bottom":1,"left":1,"right":1,"confidence":0.99}}}"#,
        r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"boxes":[{"top":1,"bottom":1,"left":1,"right":1,"confidence":0.99}]}}}"#,
        r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"top":0.999,"bottom":1.0,"left":0.999,"right":1.0,"confidence":0.99}}}"#,
        r#"{"model":"jev-1.16.0","answers":{"target_present":1,"target_box":{"top":0.2,"bottom":0.6,"left":0.0,"right":0.005,"confidence":0.99}}}"#,
    ] {
        let (res, _) = parse_hosted_jev_json_result(
            &query,
            collapsed,
            "https://api.typesafe.ai/v1/systemone",
            200,
            5,
            1,
        );
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert_eq!(
            res.abstention_reason.as_deref(),
            Some("hosted_jev_invalid_box_coords")
        );
        assert!(res.localized_rect.is_none());
    }
}

#[test]
fn debug_and_endpoint_normalization_strip_creds_paths_and_block_remote_http() {
    let _env = KillSwitchEnvGuard::clear();
    let secret = "jev_super_secret_do_not_leak_987654";

    // P1 #3: Debug never leaks api_key, userinfo, query params, or sensitive path segments.
    let debug_client = JevBridgeVisionClient {
        base_url: Some(
            "https://user:passSecret@api.typesafe.ai/secret-tenant?token=qSecret".into(),
        ),
        api_key: Some(secret.into()),
        ..JevBridgeVisionClient::default()
    };
    let debug_str = format!("{debug_client:?}");
    assert!(!debug_str.contains(secret));
    assert!(!debug_str.contains("passSecret"));
    assert!(!debug_str.contains("qSecret"));
    assert!(!debug_str.contains("secret-tenant"));
    assert!(debug_str.contains("https://api.typesafe.ai/v1/systemone"));

    // P1 #1: Reject backslashes, control/whitespace, invalid hosts/ports, and never leak
    // sensitive paths or unsupported schemes in Debug, receipts, or error reasons.
    let backslash_client = JevBridgeVisionClient {
        base_url: Some("https://api.example\\tenantSecret".into()),
        api_key: Some(secret.into()),
        ..JevBridgeVisionClient::default()
    };
    let bs_debug = format!("{backslash_client:?}");
    assert!(!bs_debug.contains("tenantSecret"));
    assert!(bs_debug.contains("[INVALID_ENDPOINT]"));
    let (bs_res, bs_rcpt) =
        backslash_client.evaluate_with_receipt(&make_sample_query(71, VisionTaskKind::Search));
    assert_eq!(bs_res.status, VisionQueryStatus::Unavailable);
    assert!(bs_rcpt.endpoint_url.is_none());
    assert!(!bs_res
        .abstention_reason
        .as_deref()
        .unwrap_or("")
        .contains("tenantSecret"));

    assert!(normalize_hosted_endpoint("https://api.example\\tenant@other.example").is_err());
    assert!(normalize_hosted_endpoint("https://0x7f000001").is_err());
    assert!(normalize_hosted_endpoint("http://0x7f000001").is_err());
    assert!(normalize_hosted_endpoint("https://0177.0.0.1").is_err());
    assert!(normalize_hosted_endpoint("https://api.typesafe.ai\r\nX-Inject: 1").is_err());
    assert!(normalize_hosted_endpoint("https://api.typesafe.ai bad").is_err());
    assert!(normalize_hosted_endpoint("https://api.typesafe.ai:0").is_err());
    assert!(normalize_hosted_endpoint("https://api.typesafe.ai:99999").is_err());
    assert!(normalize_hosted_endpoint("https://api.typesafe.ai:abc").is_err());

    let scheme_err = normalize_hosted_endpoint("secretScheme://api.typesafe.ai").unwrap_err();
    assert_eq!(scheme_err, "unsupported_scheme");
    assert!(!scheme_err.to_ascii_lowercase().contains("secretscheme"));

    // P1 #6: Remote plaintext HTTP forbidden; loopback HTTP allowed.
    assert_eq!(
        normalize_hosted_endpoint("http://api.typesafe.ai"),
        Err("plaintext_http_non_loopback_forbidden".into())
    );
    assert_eq!(
        normalize_hosted_endpoint("http://127.0.0.1:8080/ignored?x=1"),
        Ok("http://127.0.0.1:8080/v1/systemone".into())
    );
    assert_eq!(
        normalize_hosted_endpoint("http://localhost:9000"),
        Ok("http://localhost:9000/v1/systemone".into())
    );
    assert_eq!(
        normalize_hosted_endpoint("http://[::1]:9000/foo"),
        Ok("http://[::1]:9000/v1/systemone".into())
    );
}

#[test]
fn empty_env_var_falls_through_to_key_file_and_oversized_body_rejected() {
    // P2 #9: Empty JEV_API_KEY falls through to JEV_API_KEY_FILE.
    {
        let _env = KillSwitchEnvGuard::clear();
        let key_file = unique_test_file("jev_key_file");
        std::fs::write(&key_file, "\u{feff}  jev_from_file_456 \n").unwrap();
        let _guard = TestTempFileGuard(key_file.clone());

        let prev_key = std::env::var("JEV_API_KEY").ok();
        let prev_file = std::env::var("JEV_API_KEY_FILE").ok();
        std::env::set_var("JEV_API_KEY", "   ");
        std::env::set_var("JEV_API_KEY_FILE", &key_file);

        let client = JevBridgeVisionClient::default();
        let resolved = client.resolve_api_key();

        match prev_key {
            Some(v) => std::env::set_var("JEV_API_KEY", v),
            None => std::env::remove_var("JEV_API_KEY"),
        }
        match prev_file {
            Some(v) => std::env::set_var("JEV_API_KEY_FILE", v),
            None => std::env::remove_var("JEV_API_KEY_FILE"),
        }

        assert_eq!(resolved.as_deref(), Some("jev_from_file_456"));
    }

    // P2 #10: read_bounded_body_exact and read_bounded_line reject limit+1 byte overflow.
    let payload = b"0123456789X";
    let err = read_bounded_body_exact(&payload[..], 10).unwrap_err();
    assert_eq!(err.kind(), std::io::ErrorKind::InvalidData);
    assert_eq!(
        read_bounded_body_exact(&payload[..10], 10).unwrap().len(),
        10
    );

    let ipc_err = read_bounded_line(BufReader::new(&payload[..]), 10).unwrap_err();
    assert_eq!(ipc_err.kind(), std::io::ErrorKind::InvalidData);
    assert_eq!(
        read_bounded_line(BufReader::new(&payload[..10]), 10)
            .unwrap()
            .len(),
        10
    );

    // Pass-3 P2 #5: Oversized outbound request (> 32 MiB, e.g. 3840x2160 crop) fails closed
    // before PNG/base64 allocation with zero network attempts.
    assert_eq!(
        estimate_uncompressed_png_base64_len(3840, 2160),
        Some(44_243_144)
    );
    {
        let _env = KillSwitchEnvGuard::clear();
        let oversized_client = JevBridgeVisionClient {
            base_url: Some("http://127.0.0.1:9".into()),
            api_key: Some("jev_oversized_test_123".into()),
            timeout_ms: 1_000,
            max_retries: 0,
            ..JevBridgeVisionClient::default()
        };
        let mut big_query = make_sample_query(98, VisionTaskKind::Localize);
        big_query.crop.width = 3840;
        big_query.crop.height = 2160;
        big_query.crop.pixels_rgba = Vec::new();
        let (res, rcpt) = oversized_client.evaluate_with_receipt(&big_query);
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert_eq!(
            res.abstention_reason.as_deref(),
            Some("hosted_jev_request_too_large")
        );
        assert_eq!(rcpt.attempts, 0);
        assert_eq!(oversized_client.in_flight(), 0);
    }
}

#[test]
fn hosted_http_rejects_post_serialization_oversized_body() {
    // Post-serialization 32 MiB body-size guard: small 2x2 crop passes the PNG/base64
    // preflight, while a large prompt (embedded 3x in Localize payload -> >33 MiB JSON)
    // must fail closed before sending with zero network attempts.
    let _env = KillSwitchEnvGuard::clear();
    let client = JevBridgeVisionClient {
        base_url: Some("http://127.0.0.1:9".into()),
        api_key: Some("jev_post_ser_oversized_123".into()),
        timeout_ms: 1_000,
        max_retries: 0,
        ..JevBridgeVisionClient::default()
    };
    let mut query = make_sample_query(99, VisionTaskKind::Localize);
    query.prompt = "a".repeat(11 * 1024 * 1024);
    let (res, rcpt) = client.evaluate_with_receipt(&query);
    assert_eq!(res.status, VisionQueryStatus::Unavailable);
    assert_eq!(
        res.abstention_reason.as_deref(),
        Some("hosted_jev_request_too_large")
    );
    assert_eq!(rcpt.attempts, 0);
    assert_eq!(client.in_flight(), 0);
}

#[test]
fn encode_rgba_png_produces_valid_png_chunks() {
    let png = encode_rgba_png(2, 2, &[255; 16]).unwrap();
    assert_eq!(&png[0..8], &[137, 80, 78, 71, 13, 10, 26, 10]);
    assert_eq!(&png[12..16], b"IHDR");
    assert!(png.windows(4).any(|w| w == b"IDAT"));
    assert_eq!(&png[png.len() - 8..png.len() - 4], b"IEND");
}

#[test]
fn parse_bridge_json_result_handles_resolved_abstained_redacted_and_invalid() {
    let query = VisionQuery {
        query_id: 7,
        task: VisionTaskKind::Localize,
        prompt: "save".into(),
        crop: TileCrop {
            rect: Rect {
                x: 0,
                y: 0,
                width: 1,
                height: 1,
            },
            width: 1,
            height: 1,
            pixels_rgba: vec![0, 0, 0, 255],
        },
        confidence_threshold_milli: 700,
        snapshot_revision: 1,
        binding_id: 1,
    };

    let resolved = parse_bridge_json_result(
        &query,
        r#"{"label":"save_btn","confidence":0.85,"rect":{"x":10,"y":20,"width":30,"height":40}}"#,
    );
    assert_eq!(resolved.status, VisionQueryStatus::Resolved);
    assert_eq!(resolved.label.as_deref(), Some("save_btn"));
    assert_eq!(resolved.confidence_milli, 850);
    assert_eq!(
        resolved.localized_rect,
        Some(Rect {
            x: 10,
            y: 20,
            width: 30,
            height: 40
        })
    );

    let abstained = parse_bridge_json_result(
        &query,
        "{\"found\":false,\"abstention_reason\":\"contact alice@example.com. token = Q9vd02LpXa token =\\nQ9vd02LpXe password=>Q9vd02LpXh auth=Q9vd02LpXi Bearer%20Q9vd02LpXb Bearer\\u00a0Q9vd02LpXf {\\\"api_key\\\":\\\"Q9vd02LpXc\\\"} Authorization%3ABearer%20Q9vd02LpXd\\nAuthorization\\n:Q9vd02LpXg\\nHTTP_AUTHORIZATION: Basic Q9vd02LpXj\"}",
    );
    assert_eq!(abstained.status, VisionQueryStatus::Abstained);
    let reason = abstained.abstention_reason.unwrap();
    for forbidden in [
        "alice@example.com",
        "Q9vd02LpXa",
        "Q9vd02LpXb",
        "Q9vd02LpXc",
        "Q9vd02LpXd",
        "Q9vd02LpXe",
        "Q9vd02LpXf",
        "Q9vd02LpXg",
        "Q9vd02LpXh",
        "Q9vd02LpXi",
        "Q9vd02LpXj",
    ] {
        assert!(
            !reason.contains(forbidden),
            "IPC abstention_reason leaked forbidden token: {forbidden} in `{reason}`"
        );
    }
    assert!(reason.contains("[REDACTED_EMAIL]."));
    assert!(reason.contains("token=[REDACTED]"));
    assert!(reason.contains("password=[REDACTED]"));
    assert!(reason.contains("auth=[REDACTED]"));
    assert!(reason.contains("Bearer [REDACTED]"));
    assert!(reason.contains("[REDACTED AUTH HEADER]"));

    // Pass-4 P1 + P2 #4: Composed credential values (API key prefix + suffix, extra_secrets
    // embedded inside assignment/Bearer values) are fully redacted on IPC diagnostics while
    // benign `author` fields remain intact and untruncated.
    let ipc_api_key = "jev_ipc_secret_key_777";
    let composed_json = format!(
        "{{\"found\":false,\"abstention_reason\":\"author=Alice {{\\\"author\\\":\\\"Alice\\\"}} token=sk-1234567890ab.Q9vd02LpXo password=pre:{ipc_api_key}:Q9vd02LpXp Bearer {ipc_api_key}.Q9vd02LpXq END\"}}"
    );
    let composed = parse_bridge_json_result_with_secrets(&query, &composed_json, &[ipc_api_key]);
    assert_eq!(composed.status, VisionQueryStatus::Abstained);
    let composed_reason = composed.abstention_reason.unwrap();
    for forbidden in [
        "Q9vd02LpXo",
        "Q9vd02LpXp",
        "Q9vd02LpXq",
        "sk-1234567890ab",
        ipc_api_key,
    ] {
        assert!(
            !composed_reason.contains(forbidden),
            "IPC composed abstention_reason leaked forbidden token: {forbidden} in `{composed_reason}`"
        );
    }
    assert!(composed_reason.contains("author=Alice"));
    assert!(composed_reason.contains(r#"{"author":"Alice"}"#));
    assert!(composed_reason.contains("token=[REDACTED]"));
    assert!(composed_reason.contains("password=[REDACTED]"));
    assert!(composed_reason.contains("Bearer [REDACTED]"));
    assert!(
        composed_reason.ends_with("END"),
        "IPC composed abstention_reason unexpectedly truncated: `{composed_reason}`"
    );

    // Pass-5/Pass-6 P1 #1 & #2: camelCase `authKey` (assignment + JSON) and composed colon
    // headers (`X-API-Key:`, `API-Key:`, `X-Auth-Token:`) are fully redacted without eating
    // adjacent benign `author` fields or truncating the diagnostic.
    let header_and_authkey_json = format!(
        "{{\"found\":false,\"abstention_reason\":\"authKey=Q9vd02LpXv {{\\\"authKey\\\":\\\"Q9vd02LpXw\\\"}} X-API-Key: sk-1234567890ab.Q9vd02LpXy X-API-Key: pre:{ipc_api_key}.Q9vd02LpXz API-Key: sk-1234567890ab.Q9vd02LpX1 X-Auth-Token: sk-1234567890ab.Q9vd02LpX2 author=Carol END\"}}"
    );
    let header_and_authkey =
        parse_bridge_json_result_with_secrets(&query, &header_and_authkey_json, &[ipc_api_key]);
    assert_eq!(header_and_authkey.status, VisionQueryStatus::Abstained);
    let header_reason = header_and_authkey.abstention_reason.unwrap();
    for forbidden in [
        "Q9vd02LpXv",
        "Q9vd02LpXw",
        "Q9vd02LpXy",
        "Q9vd02LpXz",
        "Q9vd02LpX1",
        "Q9vd02LpX2",
        "sk-1234567890ab",
        ipc_api_key,
    ] {
        assert!(
            !header_reason.contains(forbidden),
            "IPC header/authKey abstention_reason leaked forbidden token: {forbidden} in `{header_reason}`"
        );
    }
    assert!(header_reason.contains("authKey=[REDACTED]"));
    assert!(header_reason.contains(r#"{"authKey":"[REDACTED]"}"#));
    assert!(header_reason.contains("X-API-Key: [REDACTED]"));
    assert!(header_reason.contains("API-Key: [REDACTED]"));
    assert!(header_reason.contains("X-Auth-Token: [REDACTED]"));
    assert!(header_reason.contains("author=Carol"));
    assert!(
        header_reason.ends_with("END"),
        "IPC header/authKey abstention_reason unexpectedly truncated: `{header_reason}`"
    );

    // Pass-6 P1 #1: Residual camelCase credential names (`authCredential`, `authSignature`)
    // redacted in assignment and JSON while preserving benign `author`.
    let camel_cred_json = "{\"found\":false,\"abstention_reason\":\"author=Alice authCredential=Q9vd02LpX4 {\\\"authCredential\\\":\\\"Q9vd02LpX5\\\"} authSignature=Q9vd02LpX6 {\\\"authSignature\\\":\\\"Q9vd02LpX7\\\"} END\"}";
    let camel_cred = parse_bridge_json_result_with_secrets(&query, camel_cred_json, &[ipc_api_key]);
    assert_eq!(camel_cred.status, VisionQueryStatus::Abstained);
    let camel_reason = camel_cred.abstention_reason.unwrap();
    for forbidden in ["Q9vd02LpX4", "Q9vd02LpX5", "Q9vd02LpX6", "Q9vd02LpX7"] {
        assert!(
            !camel_reason.contains(forbidden),
            "IPC camelCase credential abstention_reason leaked forbidden token: {forbidden} in `{camel_reason}`"
        );
    }
    assert!(camel_reason.contains("author=Alice"));
    assert!(camel_reason.contains("authCredential=[REDACTED]"));
    assert!(camel_reason.contains(r#"{"authCredential":"[REDACTED]"}"#));
    assert!(camel_reason.contains("authSignature=[REDACTED]"));
    assert!(camel_reason.contains(r#"{"authSignature":"[REDACTED]"}"#));
    assert!(
        camel_reason.ends_with("END"),
        "IPC camelCase credential abstention_reason unexpectedly truncated: `{camel_reason}`"
    );

    // Pass-6 P1 #2 + P2 #3: Quoted credentials inside colon headers (`token="..."`,
    // `Bearer "..."`, `Basic "..."`) and composed `Proxy-Authorization:` values are fully
    // redacted while preserving adjacent same-line benign fields.
    let quoted_and_proxy_json = format!(
        "{{\"found\":false,\"abstention_reason\":\"X-API-Key: token=\\\"sk-1234567890ab.Q9vd02LpX8\\\" X-API-Key: Bearer \\\"sk-1234567890ab.Q9vd02LpX9\\\" X-API-Key: Basic \\\"pre:{ipc_api_key}.Q9vd02LpX0\\\" author=Bob Proxy-Authorization: Basic sk-1234567890ab.Q9vd02LpX3 author=Dave Proxy-Authorization: Basic pre:{ipc_api_key}.Q9vd02LpXa1 author=Erin END\"}}"
    );
    let quoted_and_proxy =
        parse_bridge_json_result_with_secrets(&query, &quoted_and_proxy_json, &[ipc_api_key]);
    assert_eq!(quoted_and_proxy.status, VisionQueryStatus::Abstained);
    let qp_reason = quoted_and_proxy.abstention_reason.unwrap();
    for forbidden in [
        "Q9vd02LpX8",
        "Q9vd02LpX9",
        "Q9vd02LpX0",
        "Q9vd02LpX3",
        "Q9vd02LpXa1",
        "sk-1234567890ab",
        ipc_api_key,
    ] {
        assert!(
            !qp_reason.contains(forbidden),
            "IPC quoted/proxy abstention_reason leaked forbidden token: {forbidden} in `{qp_reason}`"
        );
    }
    assert!(qp_reason.contains("X-API-Key: [REDACTED]"));
    assert!(qp_reason.contains("Proxy-Authorization: [REDACTED]"));
    assert!(qp_reason.contains("author=Bob"));
    assert!(qp_reason.contains("author=Dave"));
    assert!(qp_reason.contains("author=Erin"));
    assert!(
        qp_reason.ends_with("END"),
        "IPC quoted/proxy abstention_reason unexpectedly truncated: `{qp_reason}`"
    );

    // Pass-6 final P1 #1 + P2 #1: Unsupported `Proxy-Authorization` schemes (`Digest`,
    // `Negotiate`) fail closed to EOL while outer-quoted Base64-padded credentials preserve
    // subsequent quoted and unquoted benign fields.
    let padded_and_proxy_schemes_json = "{\"found\":false,\"abstention_reason\":\"\\\"X-API-Key: dXNlcjpwYXNz.Q9vd02LpXb3=\\\", \\\"author\\\": \\\"Frank\\\" author=Grace \\\"note\\\" \\\"Proxy-Authorization: Basic dXNlcjpwYXNz.Q9vd02LpXb4==\\\", \\\"author\\\": \\\"Heidi\\\"\\nProxy-Authorization: Digest username=\\\"alice\\\", response=\\\"Q9vd02LpXb1\\\"\\nauthor=Ivan\\nProxy-Authorization: Negotiate Q9vd02LpXb2\\nEND\"}";
    let padded_and_proxy = parse_bridge_json_result_with_secrets(
        &query,
        padded_and_proxy_schemes_json,
        &[ipc_api_key],
    );
    assert_eq!(padded_and_proxy.status, VisionQueryStatus::Abstained);
    let pps_reason = padded_and_proxy.abstention_reason.unwrap();
    for forbidden in ["Q9vd02LpXb1", "Q9vd02LpXb2", "Q9vd02LpXb3", "Q9vd02LpXb4"] {
        assert!(
            !pps_reason.contains(forbidden),
            "IPC padded/proxy-scheme abstention_reason leaked forbidden token: {forbidden} in `{pps_reason}`"
        );
    }
    assert!(
        pps_reason.contains(r#""X-API-Key: [REDACTED]", "author": "Frank" author=Grace "note""#)
    );
    assert!(pps_reason.contains(r#""Proxy-Authorization: [REDACTED]", "author": "Heidi""#));
    assert!(pps_reason.contains("author=Ivan"));
    assert!(
        pps_reason.ends_with("END"),
        "IPC padded/proxy-scheme abstention_reason unexpectedly truncated: `{pps_reason}`"
    );

    // Pass-6 closure P1 #1: Preceding standalone inch mark (`24"`) must not flip quote
    // parity, while prefixed string literals (`f"{name}"`, `u8"hello"`) still open and close
    // normally so genuine quoted credential assignments inside colon headers are always redacted.
    let inch_mark_json = r#"{"found":false,"abstention_reason":"24\" monitor X-API-Key: token=\"sk-1234567890ab.Q9vd02LpXb5\" author=Jack X-API-Key: Bearer \"sk-1234567890ab.Q9vd02LpXb6\" author=Kate f\"{name}\" X-API-Key: token=\"sk-1234567890ab.Q9vd02LpXc1\" author=Omar u8\"hello\" X-API-Key: token=\"sk-1234567890ab.Q9vd02LpXc2\" author=Paul END"}"#;
    let inch_mark = parse_bridge_json_result_with_secrets(&query, inch_mark_json, &[ipc_api_key]);
    assert_eq!(inch_mark.status, VisionQueryStatus::Abstained);
    let inch_reason = inch_mark.abstention_reason.unwrap();
    for forbidden in [
        "Q9vd02LpXb5",
        "Q9vd02LpXb6",
        "Q9vd02LpXc1",
        "Q9vd02LpXc2",
        "sk-1234567890ab",
    ] {
        assert!(
            !inch_reason.contains(forbidden),
            "IPC inch-mark abstention_reason leaked forbidden token: {forbidden} in `{inch_reason}`"
        );
    }
    assert!(inch_reason.contains(
        r#"24" monitor X-API-Key: [REDACTED] author=Jack X-API-Key: [REDACTED] author=Kate f"{name}" X-API-Key: [REDACTED] author=Omar u8"hello" X-API-Key: [REDACTED] author=Paul"#
    ));
    assert!(
        inch_reason.ends_with("END"),
        "IPC inch-mark abstention_reason unexpectedly truncated: `{inch_reason}`"
    );

    // Pass-6 closure P2 #1: Trailing backslash immediately before LF or standalone CR must
    // not escape the line boundary into adjacent benign fields in either scanner.
    let trailing_bs_json = r#"{"found":false,"abstention_reason":"\"Proxy-Authorization: Negotiate Q9vd02LpXb7\\\nauthor=Liam\n\"Proxy-Authorization: Digest response=Q9vd02LpXb8\\\rauthor=Mona\nX-API-Key: \"sk-1234567890ab.Q9vd02LpXb9\\\nauthor=Noah \"note\"\nEND"}"#;
    let trailing_bs =
        parse_bridge_json_result_with_secrets(&query, trailing_bs_json, &[ipc_api_key]);
    assert_eq!(trailing_bs.status, VisionQueryStatus::Abstained);
    let bs_reason = trailing_bs.abstention_reason.unwrap();
    for forbidden in [
        "Q9vd02LpXb7",
        "Q9vd02LpXb8",
        "Q9vd02LpXb9",
        "sk-1234567890ab",
    ] {
        assert!(
            !bs_reason.contains(forbidden),
            "IPC trailing-backslash abstention_reason leaked forbidden token: {forbidden} in `{bs_reason}`"
        );
    }
    assert!(bs_reason.contains("author=Liam"));
    assert!(bs_reason.contains("author=Mona"));
    assert!(bs_reason.contains(r#"author=Noah "note""#));
    assert!(
        bs_reason.ends_with("END"),
        "IPC trailing-backslash abstention_reason unexpectedly truncated: `{bs_reason}`"
    );

    // Cross-field unclosed `[REDACTED` boundary preservation + unquoted JSON composed canary.
    let boundary_json = format!(
        "{{\"found\":false,\"abstention_reason\":\"token=pre[REDACTED author=Bob password=\\\"{ipc_api_key} Q9vd02LpXr\\\" {{\\\"token\\\": pre:{ipc_api_key}:Q9vd02LpXs, \\\"secret\\\": {ipc_api_key}.Q9vd02LpXt}} END\"}}"
    );
    let boundary = parse_bridge_json_result_with_secrets(&query, &boundary_json, &[ipc_api_key]);
    assert_eq!(boundary.status, VisionQueryStatus::Abstained);
    let boundary_reason = boundary.abstention_reason.unwrap();
    for forbidden in ["Q9vd02LpXr", "Q9vd02LpXs", "Q9vd02LpXt", ipc_api_key] {
        assert!(
            !boundary_reason.contains(forbidden),
            "IPC boundary abstention_reason leaked forbidden token: {forbidden} in `{boundary_reason}`"
        );
    }
    assert!(boundary_reason.contains("token=[REDACTED]"));
    assert!(boundary_reason.contains("author=Bob"));
    assert!(boundary_reason.contains(r#"password="[REDACTED]""#));
    assert!(boundary_reason.contains(r#"{"token": "[REDACTED]", "secret": "[REDACTED]"}"#));
    assert!(
        boundary_reason.ends_with("END"),
        "IPC boundary abstention_reason unexpectedly truncated: `{boundary_reason}`"
    );

    let invalid = parse_bridge_json_result(&query, "not json");
    assert_eq!(invalid.status, VisionQueryStatus::Unavailable);
}

// Keep the original test paths and a single lock for process-wide environment changes.
include!("hosted_tests.rs");
