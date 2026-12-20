//! Integration tests for `fractalpus_cul::perception`.
//!
//! Pure `std` Rust 2021 tests covering versioned snapshot leases, non-pixel
//! invalidation matrix, asymmetric orientation and enabled-state feature cues,
//! shared-vs-private feature bank benchmark, authorized visit reuse with
//! single-use private approvals, and budgeted `TileSubscriptionBatcher`.

use std::sync::Arc;

use fractalpus_cul::perception::{
    benchmark_shared_vs_private, verify_hypothesis_for_action, AuthorizedVisit,
    BindingExpectation, BudgetLimits, FeatureBank, InvalidationCause, PerceptionError, QueryKind,
    QueryStatus, Rect, RemoteHypothesis, SnapshotStore, SubscriptionRequest, SurfaceSnapshot,
    TileSubscriptionBatcher, Transform2D,
};

fn base_transform() -> Transform2D {
    Transform2D {
        origin_x: 0,
        origin_y: 0,
        scale_dpi: 1000,
        rotation_quarter_turns: 0,
    }
}

fn make_snapshot(
    scope: &str,
    surface_revision: u64,
    binding_id: u64,
    width: u32,
    height: u32,
    pixels_rgba: Vec<u8>,
) -> SurfaceSnapshot {
    SurfaceSnapshot {
        session_id: 1,
        permitted_scope: scope.to_string(),
        display_topology_gen: 1,
        window_lifetime_id: 10,
        surface_revision,
        transform: base_transform(),
        binding_id,
        record_revision: 1,
        captured_at_us: 1_000,
        freshness_ttl_us: 10_000,
        move_rects: Vec::new(),
        dirty_rects: Vec::new(),
        width,
        height,
        pixels_rgba,
        invalidation_causes: Vec::new(),
    }
}

fn matching_expectation(snap: &SurfaceSnapshot) -> BindingExpectation {
    BindingExpectation {
        session_id: snap.session_id,
        permitted_scope: snap.permitted_scope.clone(),
        display_topology_gen: snap.display_topology_gen,
        window_lifetime_id: snap.window_lifetime_id,
        surface_revision: snap.surface_revision,
        binding_id: snap.binding_id,
        record_revision: snap.record_revision,
        transform: snap.transform,
    }
}

fn set_pixel(pixels: &mut [u8], width: u32, x: u32, y: u32, r: u8, g: u8, b: u8) {
    let idx = ((y * width + x) * 4) as usize;
    pixels[idx] = r;
    pixels[idx + 1] = g;
    pixels[idx + 2] = b;
    pixels[idx + 3] = 255;
}

fn rotate_90_cw(src: &[u8], size: u32) -> Vec<u8> {
    let mut dst = vec![0u8; src.len()];
    for y in 0..size {
        for x in 0..size {
            let src_idx = ((y * size + x) * 4) as usize;
            let nx = size - 1 - y;
            let ny = x;
            let dst_idx = ((ny * size + nx) * 4) as usize;
            dst[dst_idx..dst_idx + 4].copy_from_slice(&src[src_idx..src_idx + 4]);
        }
    }
    dst
}

fn make_request(
    subscription_id: u64,
    question_id: u64,
    kind: QueryKind,
    surface_revision: u64,
    scope: &str,
    crop_rect: Rect,
    model: &str,
    rubric_version: &str,
    deadline_us: u64,
    estimated_units: u64,
    estimated_bytes: u64,
) -> SubscriptionRequest {
    SubscriptionRequest {
        subscription_id,
        question_id,
        kind,
        surface_revision,
        permitted_scope: scope.to_string(),
        crop_rect,
        model: model.to_string(),
        rubric_version: rubric_version.to_string(),
        deadline_us,
        estimated_units,
        estimated_bytes,
        prompt_tag: "tile_query".to_string(),
    }
}

fn make_hypothesis(
    subscription_id: u64,
    question_id: u64,
    kind: QueryKind,
    proposed_binding_id: u64,
    proposed_revision: u64,
    proposed_rect: Option<Rect>,
) -> RemoteHypothesis {
    RemoteHypothesis {
        subscription_id,
        question_id,
        kind,
        proposed_binding_id,
        proposed_revision,
        proposed_rect,
        label: Some("target".to_string()),
        confidence_milli: 920,
        observed_at_us: 1_500,
    }
}

// ---------------------------------------------------------------------------
// 1. Versioned Arc<SurfaceSnapshot> single-writer / bounded-reader behavior
// ---------------------------------------------------------------------------

#[test]
fn snapshot_store_enforces_bounds_immutability_and_scope() {
    let mut store = SnapshotStore::new(2);
    assert_eq!(store.max_readers(), 2);
    assert_eq!(store.active_readers(), 0);
    assert_eq!(store.latest_revision(), None);

    let snap_v1 = make_snapshot("window:editor", 1, 101, 4, 4, vec![10u8; 4 * 4 * 4]);
    store.publish(snap_v1);
    assert_eq!(store.latest_revision(), Some(1));

    // Cross-scope acquire must be denied.
    assert_eq!(
        store.acquire_reader("window:other").unwrap_err(),
        PerceptionError::ScopeDenied
    );
    assert_eq!(store.active_readers(), 0);

    // Acquire up to max_readers.
    let lease1 = store.acquire_reader("window:editor").unwrap();
    let lease2 = store.acquire_reader("window:editor").unwrap();
    assert_eq!(store.active_readers(), 2);
    assert_eq!(
        store.acquire_reader("window:editor").unwrap_err(),
        PerceptionError::ReaderCapacityExhausted
    );

    // Publish a newer snapshot while older reader leases are active.
    let snap_v2 = make_snapshot("window:editor", 2, 101, 4, 4, vec![200u8; 4 * 4 * 4]);
    store.publish(snap_v2);
    assert_eq!(store.latest_revision(), Some(2));

    // Older lease keeps its immutable v1 snapshot.
    assert_eq!(lease1.snapshot().surface_revision, 1);
    assert_eq!(lease1.snapshot().pixels_rgba[0], 10);

    // Dropping one lease releases its slot and allows reading v2.
    drop(lease1);
    assert_eq!(store.active_readers(), 1);

    let lease3 = store.acquire_reader("window:editor").unwrap();
    assert_eq!(store.active_readers(), 2);
    assert_eq!(lease3.snapshot().surface_revision, 2);
    assert_eq!(lease3.snapshot().pixels_rgba[0], 200);

    drop(lease2);
    drop(lease3);
    assert_eq!(store.active_readers(), 0);
}

// ---------------------------------------------------------------------------
// 2. Full non-pixel invalidation matrix
// ---------------------------------------------------------------------------

#[test]
fn non_pixel_invalidation_matrix_rejects_identical_pixels() {
    let base = make_snapshot("window:editor", 5, 200, 4, 4, vec![42u8; 4 * 4 * 4]);
    let expected = matching_expectation(&base);

    // Pixel-scoped causes alone do not trigger non-pixel invalidation.
    let mut pixel_only = base.clone();
    pixel_only.invalidation_causes = vec![
        InvalidationCause::DirtyRegion,
        InvalidationCause::MoveRegion,
    ];
    assert_eq!(pixel_only.pixels_rgba, base.pixels_rgba);
    assert!(pixel_only.validate_binding(&expected, 2_000).is_ok());

    let non_pixel_causes = [
        InvalidationCause::FocusChanged,
        InvalidationCause::OcclusionChanged,
        InvalidationCause::ModalOpened,
        InvalidationCause::ScrollUncertain,
        InvalidationCause::LayoutChanged,
        InvalidationCause::ModelBindingChanged,
        InvalidationCause::Expired,
        InvalidationCause::CaptureLoss,
        InvalidationCause::TopologyChanged,
    ];

    for cause in non_pixel_causes {
        let mut invalidated = base.clone();
        invalidated.invalidation_causes.push(cause);
        assert_eq!(
            invalidated.pixels_rgba, base.pixels_rgba,
            "pixel bytes must remain identical for {cause:?}"
        );
        assert!(cause.is_non_pixel(), "{cause:?} must be non-pixel");
        assert_eq!(
            invalidated.validate_binding(&expected, 2_000),
            Err(PerceptionError::Invalidated(cause)),
            "validate_binding must reject {cause:?}"
        );
    }
}

// ---------------------------------------------------------------------------
// 3. Shared feature bank preserves asymmetric icon orientation
// ---------------------------------------------------------------------------

#[test]
fn feature_bank_preserves_asymmetric_icon_orientation() {
    let size = 4u32;
    let crop = Rect {
        x: 0,
        y: 0,
        width: size,
        height: size,
    };

    // Draw an L-shaped corner-weighted icon.
    let mut orig_pixels = vec![0u8; (size * size * 4) as usize];
    for y in 0..size {
        for x in 0..size {
            let is_l = x == 0 || y == size - 1;
            let v = if is_l { 240 } else { 15 };
            set_pixel(&mut orig_pixels, size, x, y, v, v, v);
        }
    }
    let rot_pixels = rotate_90_cw(&orig_pixels, size);

    let orig_snap = Arc::new(make_snapshot("app:icons", 1, 1, size, size, orig_pixels));
    let rot_snap = Arc::new(make_snapshot("app:icons", 1, 1, size, size, rot_pixels));

    let orig_bank = FeatureBank::build(&orig_snap, &[crop]).unwrap();
    let rot_bank = FeatureBank::build(&rot_snap, &[crop]).unwrap();

    let orig_desc = orig_bank.query(crop).unwrap();
    let rot_desc = rot_bank.query(crop).unwrap();

    assert_ne!(orig_desc, rot_desc);
    assert!(orig_desc.l1_distance(rot_desc) > 0);
}

// ---------------------------------------------------------------------------
// 4. Shared feature bank preserves enabled-state cues
// ---------------------------------------------------------------------------

#[test]
fn feature_bank_preserves_enabled_vs_disabled_cues() {
    let size = 4u32;
    let crop = Rect {
        x: 0,
        y: 0,
        width: size,
        height: size,
    };

    let mut enabled_pixels = vec![0u8; (size * size * 4) as usize];
    let mut disabled_pixels = vec![0u8; (size * size * 4) as usize];

    for y in 0..size {
        for x in 0..size {
            if x < 2 {
                set_pixel(&mut enabled_pixels, size, x, y, 10, 140, 250);
            } else {
                set_pixel(&mut enabled_pixels, size, x, y, 250, 250, 250);
            }
            set_pixel(&mut disabled_pixels, size, x, y, 128, 128, 128);
        }
    }

    let enabled_snap = Arc::new(make_snapshot("app:ui", 1, 1, size, size, enabled_pixels));
    let disabled_snap = Arc::new(make_snapshot("app:ui", 1, 1, size, size, disabled_pixels));

    let enabled_bank = FeatureBank::build(&enabled_snap, &[crop]).unwrap();
    let disabled_bank = FeatureBank::build(&disabled_snap, &[crop]).unwrap();

    let enabled = enabled_bank.query(crop).unwrap();
    let disabled = disabled_bank.query(crop).unwrap();

    let threshold = 1_000;
    assert!(enabled.is_probably_enabled(threshold));
    assert!(!disabled.is_probably_enabled(threshold));
    assert!(enabled.enabled_contrast > disabled.enabled_contrast);
}

// ---------------------------------------------------------------------------
// 5. Deterministic benchmark: shared vs private feature bank rebuilds
// ---------------------------------------------------------------------------

#[test]
fn benchmark_shared_vs_private_forty_queries() {
    let size = 16u32;
    let pixels = vec![120u8; (size * size * 4) as usize];
    let snap = Arc::new(make_snapshot("app:bench", 1, 1, size, size, pixels));
    let crops = [
        Rect {
            x: 0,
            y: 0,
            width: 8,
            height: 8,
        },
        Rect {
            x: 8,
            y: 0,
            width: 8,
            height: 8,
        },
        Rect {
            x: 0,
            y: 8,
            width: 8,
            height: 8,
        },
        Rect {
            x: 8,
            y: 8,
            width: 8,
            height: 8,
        },
    ];

    let bench = benchmark_shared_vs_private(&snap, &crops, 40).unwrap();
    assert_eq!(bench.shared_builds, 1);
    assert_eq!(bench.private_builds, 40);
    assert_eq!(bench.queries, 40);
    assert!(bench.reuse_ratio >= 1.0);
    println!(
        "shared_build_ns={} private_rebuilds_ns={} reuse_ratio={:.2}",
        bench.shared_build_ns, bench.private_rebuilds_ns, bench.reuse_ratio
    );
}

// ---------------------------------------------------------------------------
// 6. Authorized visit reuse with non-Clone private approvals
// ---------------------------------------------------------------------------

#[test]
fn authorized_visit_reuses_bank_and_isolates_private_approvals() {
    let size = 4u32;
    let crop = Rect {
        x: 0,
        y: 0,
        width: size,
        height: size,
    };
    let snap = Arc::new(make_snapshot(
        "app:owner",
        3,
        77,
        size,
        size,
        vec![180u8; (size * size * 4) as usize],
    ));
    let bank = Arc::new(FeatureBank::build(&snap, &[crop]).unwrap());
    let mut visit = AuthorizedVisit::new(snap, bank);

    // Two matching-scope subscribers read from ONE AuthorizedVisit.
    let sub1_desc = visit.read_feature("app:owner", crop).unwrap();
    let sub2_desc = visit.read_feature("app:owner", crop).unwrap();
    assert_eq!(sub1_desc, sub2_desc);

    // Cross-scope subscriber is rejected.
    assert_eq!(
        visit.read_feature("app:intruder", crop),
        Err(PerceptionError::ScopeDenied)
    );
    assert_eq!(
        visit.issue_private_approval(3, "app:intruder", 77),
        Err(PerceptionError::ScopeDenied)
    );

    // Subscriber 1's private approval cannot be consumed by subscriber 2.
    let approval_for_sub1 = visit.issue_private_approval(1, "app:owner", 77).unwrap();
    assert_eq!(
        visit.consume_private_approval(2, "app:owner", approval_for_sub1),
        Err(PerceptionError::IdentityCheckFailed("subscriber_mismatch"))
    );

    // Valid consumption succeeds once (PrivateApproval is non-Clone and moved).
    let approval_once = visit.issue_private_approval(1, "app:owner", 77).unwrap();
    assert_eq!(
        visit.consume_private_approval(1, "app:owner", approval_once),
        Ok(())
    );
}

// ---------------------------------------------------------------------------
// 7. TileSubscriptionBatcher & epistemic hypothesis verification
// ---------------------------------------------------------------------------

#[test]
fn batcher_combines_compatible_and_separates_incompatible_requests() {
    let crop_a = Rect {
        x: 0,
        y: 0,
        width: 16,
        height: 16,
    };
    let crop_b = Rect {
        x: 16,
        y: 0,
        width: 16,
        height: 16,
    };

    let mut batcher = TileSubscriptionBatcher::new(BudgetLimits {
        max_requests: 20,
        max_units: 1_000,
        max_bytes: 10_000,
        max_in_flight: 20,
    });

    // Compatible Box, Noul, and Choice combine into a single batch.
    batcher
        .enqueue(make_request(
            1,
            10,
            QueryKind::Box,
            1,
            "app:s",
            crop_a,
            "m1",
            "r1",
            5_000,
            5,
            50,
        ))
        .unwrap();
    batcher
        .enqueue(make_request(
            2,
            11,
            QueryKind::Noul,
            1,
            "app:s",
            crop_a,
            "m1",
            "r1",
            5_000,
            5,
            50,
        ))
        .unwrap();
    batcher
        .enqueue(make_request(
            3,
            12,
            QueryKind::Choice,
            1,
            "app:s",
            crop_a,
            "m1",
            "r1",
            5_000,
            5,
            50,
        ))
        .unwrap();

    // Incompatible on each key dimension.
    batcher
        .enqueue(make_request(
            4,
            13,
            QueryKind::Box,
            2,
            "app:s",
            crop_a,
            "m1",
            "r1",
            5_000,
            5,
            50,
        ))
        .unwrap(); // surface_revision
    batcher
        .enqueue(make_request(
            5,
            14,
            QueryKind::Box,
            1,
            "app:other",
            crop_a,
            "m1",
            "r1",
            5_000,
            5,
            50,
        ))
        .unwrap(); // permitted_scope
    batcher
        .enqueue(make_request(
            6,
            15,
            QueryKind::Box,
            1,
            "app:s",
            crop_b,
            "m1",
            "r1",
            5_000,
            5,
            50,
        ))
        .unwrap(); // crop_rect
    batcher
        .enqueue(make_request(
            7,
            16,
            QueryKind::Box,
            1,
            "app:s",
            crop_a,
            "m2",
            "r1",
            5_000,
            5,
            50,
        ))
        .unwrap(); // model
    batcher
        .enqueue(make_request(
            8,
            17,
            QueryKind::Box,
            1,
            "app:s",
            crop_a,
            "m1",
            "r2",
            5_000,
            5,
            50,
        ))
        .unwrap(); // rubric_version
    batcher
        .enqueue(make_request(
            9,
            18,
            QueryKind::Box,
            1,
            "app:s",
            crop_a,
            "m1",
            "r1",
            9_000,
            5,
            50,
        ))
        .unwrap(); // deadline_us

    let batches = batcher.flush_batches().unwrap();
    assert_eq!(batches.len(), 7);
    assert_eq!(batches[0].items.len(), 3);
    assert_eq!(batches[0].estimated_units, 15);
    assert_eq!(batches[0].estimated_bytes, 150);
    for b in &batches[1..] {
        assert_eq!(b.items.len(), 1);
    }
}

#[test]
fn batcher_enforces_all_budget_limits() {
    let crop = Rect {
        x: 0,
        y: 0,
        width: 8,
        height: 8,
    };

    let cases = [
        BudgetLimits {
            max_requests: 0,
            max_units: 100,
            max_bytes: 100,
            max_in_flight: 10,
        },
        BudgetLimits {
            max_requests: 10,
            max_units: 4,
            max_bytes: 100,
            max_in_flight: 10,
        },
        BudgetLimits {
            max_requests: 10,
            max_units: 100,
            max_bytes: 49,
            max_in_flight: 10,
        },
        BudgetLimits {
            max_requests: 10,
            max_units: 100,
            max_bytes: 100,
            max_in_flight: 0,
        },
    ];

    for limits in cases {
        let mut batcher = TileSubscriptionBatcher::new(limits);
        batcher
            .enqueue(make_request(
                1,
                1,
                QueryKind::Box,
                1,
                "app:s",
                crop,
                "m1",
                "r1",
                5_000,
                5,
                50,
            ))
            .unwrap();
        let batches = batcher.flush_batches().unwrap();
        assert!(batches.is_empty());

        let exhausted = batcher.drain_exhausted();
        assert_eq!(exhausted.len(), 1);
        assert_eq!(exhausted[0].status, QueryStatus::BudgetExhausted);
        assert!(exhausted[0].unavailable_reason.is_some());
    }
}

#[test]
fn batcher_reconciles_usage_handles_zero_ids_cancel_late_and_unavailable() {
    let crop = Rect {
        x: 0,
        y: 0,
        width: 8,
        height: 8,
    };
    let mut batcher = TileSubscriptionBatcher::new(BudgetLimits {
        max_requests: 5,
        max_units: 100,
        max_bytes: 1_000,
        max_in_flight: 2,
    });

    // Zero IDs + sibling cancel + complete_batch reconciliation.
    batcher
        .enqueue(make_request(
            0,
            0,
            QueryKind::Box,
            1,
            "app:s",
            crop,
            "m1",
            "r1",
            5_000,
            10,
            100,
        ))
        .unwrap();
    batcher
        .enqueue(make_request(
            1,
            1,
            QueryKind::Noul,
            1,
            "app:s",
            crop,
            "m1",
            "r1",
            5_000,
            10,
            100,
        ))
        .unwrap();
    let batches = batcher.flush_batches().unwrap();
    assert_eq!(batches.len(), 1);
    assert_eq!(batcher.usage().units_reserved, 20);
    assert_eq!(batcher.usage().bytes_reserved, 200);
    assert_eq!(batcher.usage().in_flight, 1);

    assert!(batcher.cancel(0));
    let outcomes = batcher.complete_batch(
        batches[0].batch_id,
        14,
        150,
        vec![
            make_hypothesis(0, 0, QueryKind::Box, 7, 1, Some(crop)),
            make_hypothesis(1, 1, QueryKind::Noul, 7, 1, None),
        ],
        3_000,
    );
    assert_eq!(outcomes.len(), 2);
    assert_eq!(outcomes[0].subscription_id, 0);
    assert_eq!(outcomes[0].question_id, 0);
    assert_eq!(outcomes[0].status, QueryStatus::Cancelled);
    assert_eq!(outcomes[1].status, QueryStatus::Completed);
    assert_eq!(batcher.usage().units_reserved, 0);
    assert_eq!(batcher.usage().bytes_reserved, 0);
    assert_eq!(batcher.usage().units_used, 14);
    assert_eq!(batcher.usage().bytes_used, 150);
    assert_eq!(batcher.usage().in_flight, 0);

    // Late result after deadline_us.
    batcher
        .enqueue(make_request(
            2,
            2,
            QueryKind::Choice,
            1,
            "app:s",
            crop,
            "m1",
            "r1",
            2_000,
            10,
            100,
        ))
        .unwrap();
    let late_batches = batcher.flush_batches().unwrap();
    let late_outcomes = batcher.complete_batch(
        late_batches[0].batch_id,
        10,
        100,
        vec![make_hypothesis(2, 2, QueryKind::Choice, 7, 1, None)],
        2_001,
    );
    assert_eq!(late_outcomes[0].status, QueryStatus::LateResult);
    assert_eq!(batcher.usage().in_flight, 0);

    // mark_batch_unavailable releases in-flight slot and yields Unavailable.
    batcher
        .enqueue(make_request(
            3,
            3,
            QueryKind::Box,
            1,
            "app:s",
            crop,
            "m1",
            "r1",
            9_000,
            10,
            100,
        ))
        .unwrap();
    let unavail_batches = batcher.flush_batches().unwrap();
    assert_eq!(batcher.usage().in_flight, 1);
    let unavail_outcomes =
        batcher.mark_batch_unavailable(unavail_batches[0].batch_id, "upstream_unavailable");
    assert_eq!(unavail_outcomes[0].status, QueryStatus::Unavailable);
    assert_eq!(
        unavail_outcomes[0].unavailable_reason.as_deref(),
        Some("upstream_unavailable")
    );
    assert_eq!(batcher.usage().in_flight, 0);
    assert_eq!(batcher.usage().units_reserved, 0);
}

#[test]
fn verify_hypothesis_for_action_enforces_grant_binding_revision_and_invalidation() {
    let crop = Rect {
        x: 2,
        y: 2,
        width: 8,
        height: 8,
    };
    let snap = Arc::new(make_snapshot(
        "app:s",
        5,
        42,
        32,
        32,
        vec![0u8; 32 * 32 * 4],
    ));
    let valid_hyp = make_hypothesis(1, 1, QueryKind::Box, 42, 5, Some(crop));

    assert!(verify_hypothesis_for_action(&snap, &valid_hyp, 42, true, 2_000).is_ok());

    // Rejected when has_private_grant == false.
    assert_eq!(
        verify_hypothesis_for_action(&snap, &valid_hyp, 42, false, 2_000),
        Err(PerceptionError::ScopeDenied)
    );

    // Rejected on mismatched proposed_binding_id.
    let bad_binding = make_hypothesis(1, 1, QueryKind::Box, 99, 5, Some(crop));
    assert_eq!(
        verify_hypothesis_for_action(&snap, &bad_binding, 42, true, 2_000),
        Err(PerceptionError::BindingMismatch("binding_id"))
    );

    // Rejected on mismatched proposed_revision.
    let bad_rev = make_hypothesis(1, 1, QueryKind::Box, 42, 4, Some(crop));
    assert_eq!(
        verify_hypothesis_for_action(&snap, &bad_rev, 42, true, 2_000),
        Err(PerceptionError::BindingMismatch("surface_revision"))
    );

    // Rejected on invalidated snapshot.
    let mut inv = (*snap).clone();
    inv.invalidation_causes.push(InvalidationCause::ModalOpened);
    let inv_snap = Arc::new(inv);
    assert_eq!(
        verify_hypothesis_for_action(&inv_snap, &valid_hyp, 42, true, 2_000),
        Err(PerceptionError::Invalidated(InvalidationCause::ModalOpened))
    );
}
