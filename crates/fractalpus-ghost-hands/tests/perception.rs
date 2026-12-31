//! Integration tests for `fractalpus_ghost_hands::perception`.
//!
//! Pure `std` Rust 2021 tests covering versioned snapshot leases, non-pixel
//! invalidation matrix, asymmetric orientation and enabled-state feature cues,
//! shared-vs-private feature bank benchmark, authorized visit reuse with
//! single-use private approvals, and budgeted `TileSubscriptionBatcher`.

use std::sync::Arc;

use fractalpus_ghost_hands::perception::{
    benchmark_shared_vs_private, coalesce_dirty_tiles, compute_dhash_rgba8,
    dispatch_dirty_tile_batch, hamming_distance, is_perceptually_unchanged,
    verify_hypothesis_for_action, AuthorizedVisit, BindingExpectation, BudgetLimits,
    DirtyTileIndex, FeatureBank, InvalidationCause, JevBridgeVisionClient, LayoutAnchor,
    LocalMockVisionClient, PerceptionError, QueryKind, QueryStatus, Rect, RemoteHypothesis,
    SemanticTargetEntry, SemanticTargetKey, SemanticTargetRegistry, SharedSnapshotStore,
    SnapshotStore, SpeculativeActionBatcher, SpeculativeStep, SpeculativeStepObservation,
    SpeculativeStepStatus, SubscriptionRequest, SurfaceSnapshot, TileCoord, TileCrop,
    TileDiffDecision, TileDiffGate, TileSubscriptionBatcher, Transform2D, VisionBridgeTransport,
    VisionClient, VisionQuery, VisionQueryStatus, VisionResult, VisionTaskKind,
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

// ---------------------------------------------------------------------------
// 8. Concurrent SharedSnapshotStore + DirtyTileIndex zero-clone sharing
// ---------------------------------------------------------------------------

#[test]
fn shared_snapshot_store_and_dirty_tiles_scale_across_threads() {
    let store = SharedSnapshotStore::new(8);
    let mut dirty = DirtyTileIndex::new(8).unwrap();

    // 16x16 frame = 2x2 = 4 tiles of 8x8.
    let mut pixels_v1 = vec![50u8; 16 * 16 * 4];
    let snap_v1 = make_snapshot("app:shared", 1, 10, 16, 16, pixels_v1.clone());
    let (arc_v1, epoch1) = store.publish(snap_v1);
    let sum1 = dirty.index_snapshot(&arc_v1).unwrap();
    assert_eq!(sum1.total_tiles, 4);
    assert_eq!(sum1.dirty_tiles.len(), 4);
    assert_eq!(sum1.skipped_tiles, 0);

    // Mutate only a single pixel in tile (col=1, row=1).
    set_pixel(&mut pixels_v1, 16, 12, 12, 250, 10, 10);
    let snap_v2 = make_snapshot("app:shared", 2, 10, 16, 16, pixels_v1);
    let (arc_v2, epoch2) = store.publish(snap_v2);
    assert!(epoch2 > epoch1);
    let sum2 = dirty.index_snapshot(&arc_v2).unwrap();
    assert_eq!(sum2.total_tiles, 4);
    assert_eq!(sum2.dirty_tiles, vec![TileCoord { col: 1, row: 1 }]);
    assert_eq!(sum2.skipped_tiles, 3);
    store.record_tile_skip(sum2.skipped_tiles as u64);

    // Spawn 4 concurrent reader threads sharing the same Arc with zero full-frame clones.
    let mut handles = Vec::new();
    let expected_ptr = Arc::as_ptr(&arc_v2) as usize;
    for _ in 0..4 {
        let store_clone = store.clone();
        handles.push(std::thread::spawn(move || {
            let lease = store_clone.acquire_if_fresh("app:shared", epoch2).unwrap();
            assert_eq!(lease.epoch(), epoch2);
            assert!(store_clone.validate_lease(&lease));
            assert_eq!(Arc::as_ptr(lease.snapshot()) as usize, expected_ptr);
            lease.surface_revision
        }));
    }
    for h in handles {
        assert_eq!(h.join().unwrap(), 2);
    }

    let metrics = store.metrics();
    assert_eq!(metrics.hits, 4);
    assert_eq!(metrics.skips, 3);
    assert_eq!(metrics.publishes, 2);
    assert_eq!(store.active_readers(), 0);
}

// ---------------------------------------------------------------------------
// 9. SemanticTargetRegistry lookup, TTL expiry, and epoch/version invalidation
// ---------------------------------------------------------------------------

#[test]
fn semantic_target_registry_handles_identity_ttl_and_invalidation() {
    let registry = SemanticTargetRegistry::new();
    let snap = Arc::new(make_snapshot(
        "app:editor",
        1,
        1,
        8,
        8,
        vec![128u8; 8 * 8 * 4],
    ));
    let crop = Rect {
        x: 0,
        y: 0,
        width: 4,
        height: 4,
    };
    let bank = FeatureBank::build(&snap, &[crop]).unwrap();
    let fp = bank.query(crop).unwrap().visual_fingerprint();

    let key = SemanticTargetKey {
        app_id: "app:editor".to_string(),
        role: "button".to_string(),
        name_hash: SemanticTargetKey::hash_name("Save"),
        layout_anchor: LayoutAnchor {
            x_milli: 100,
            y_milli: 200,
            width_milli: 80,
            height_milli: 30,
        },
        visual_fingerprint: fp,
    };

    registry.upsert(SemanticTargetEntry {
        key: key.clone(),
        rect: crop,
        confidence_milli: 910,
        app_version: 3,
        snapshot_epoch: 10,
        inserted_at_ms: 1_000,
        ttl_ms: 500,
        label: Some("Save".to_string()),
    });

    // Fresh hit.
    assert!(registry.lookup(&key, 1_200, 10, 3).is_some());
    // Expired miss.
    assert!(registry.lookup(&key, 1_500, 10, 3).is_none());
    // Epoch mismatch miss.
    assert!(registry.lookup(&key, 1_200, 11, 3).is_none());
    // App version mismatch miss.
    assert!(registry.lookup(&key, 1_200, 10, 4).is_none());

    // Bulk epoch invalidation removes stale entries.
    assert_eq!(registry.invalidate_epoch(11), 1);
    assert!(registry.is_empty());
}

// ---------------------------------------------------------------------------
// 10. VisionClient dirty-tile resolution & confidence-gated abstention
// ---------------------------------------------------------------------------

#[test]
fn vision_adapter_resolves_high_confidence_and_abstains_low_confidence() {
    let snap = make_snapshot("app:vision", 7, 55, 16, 16, vec![200u8; 16 * 16 * 4]);
    let rect = Rect {
        x: 0,
        y: 0,
        width: 8,
        height: 8,
    };
    let crop = TileCrop::from_snapshot(&snap, rect).unwrap();
    let query = VisionQuery {
        query_id: 1,
        task: VisionTaskKind::Localize,
        prompt: "submit button".to_string(),
        crop,
        confidence_threshold_milli: 800,
        snapshot_revision: 7,
        binding_id: 55,
    };

    let mut batcher = TileSubscriptionBatcher::new(BudgetLimits {
        max_requests: 10,
        max_units: 1_000,
        max_bytes: 100_000,
        max_in_flight: 10,
    });

    // High confidence resolves cleanly.
    let high_client = LocalMockVisionClient::new("submit_btn", 920);
    let resolved = dispatch_dirty_tile_batch(
        &high_client,
        &mut batcher,
        &[query.clone()],
        7,
        "app:vision",
        5_000,
        1_500,
    )
    .unwrap();
    assert_eq!(resolved.len(), 1);
    assert_eq!(resolved[0].status, VisionQueryStatus::Resolved);
    assert_eq!(resolved[0].label.as_deref(), Some("submit_btn"));
    assert!(resolved[0].abstention_reason.is_none());

    // Low confidence MUST abstain with a non-empty reason (never silently guess).
    let low_client = LocalMockVisionClient::new("maybe_btn", 450);
    let abstained = dispatch_dirty_tile_batch(
        &low_client,
        &mut batcher,
        &[query],
        7,
        "app:vision",
        5_000,
        1_500,
    )
    .unwrap();
    assert_eq!(abstained.len(), 1);
    assert_eq!(abstained[0].status, VisionQueryStatus::Abstained);
    assert!(abstained[0].label.is_none());
    assert!(abstained[0]
        .abstention_reason
        .as_deref()
        .is_some_and(|r| !r.is_empty()));
}

// ---------------------------------------------------------------------------
// 11. Astra Pass-1 P1/P2 regression tests
// ---------------------------------------------------------------------------

#[test]
fn shared_snapshot_store_concurrent_invalidation_and_store_id_isolation() {
    let store_a = SharedSnapshotStore::new(4);
    let store_b = SharedSnapshotStore::new(4);
    assert_ne!(store_a.store_id(), store_b.store_id());

    let snap_a = make_snapshot("app:iso", 1, 1, 4, 4, vec![1u8; 4 * 4 * 4]);
    let snap_b = make_snapshot("app:iso", 1, 1, 4, 4, vec![1u8; 4 * 4 * 4]);
    store_a.publish(snap_a);
    store_b.publish(snap_b);

    let lease_b = store_b.acquire_reader("app:iso").unwrap();
    assert!(store_b.validate_lease(&lease_b));
    assert_eq!(lease_b.epoch(), store_a.epoch());
    // Lease from store_b must NOT validate against store_a even at the same epoch.
    assert!(!store_a.validate_lease(&lease_b));

    let threads: Vec<_> = (0..8)
        .map(|i| {
            let s = store_a.clone();
            std::thread::spawn(move || {
                let cause = if i % 2 == 0 {
                    InvalidationCause::FocusChanged
                } else {
                    InvalidationCause::ModalOpened
                };
                s.invalidate_latest(cause).unwrap();
            })
        })
        .collect();
    for t in threads {
        t.join().unwrap();
    }

    let final_lease = store_a.acquire_reader("app:iso").unwrap();
    assert_eq!(final_lease.invalidation_causes.len(), 8);
    assert_eq!(final_lease.surface_revision, 9);
}

struct UnfilteredReversingClient;

impl VisionClient for UnfilteredReversingClient {
    fn evaluate(&self, query: &VisionQuery) -> VisionResult {
        // Deliberately returns Resolved with low confidence (bypassing apply_confidence_gate).
        VisionResult {
            query_id: query.query_id,
            status: VisionQueryStatus::Resolved,
            label: Some("raw_guess".into()),
            localized_rect: Some(query.crop.rect),
            confidence_milli: 100,
            abstention_reason: None,
        }
    }

    fn evaluate_batch(&self, queries: &[VisionQuery]) -> Vec<VisionResult> {
        // Return in reversed order to verify query_id correlation (not positional zip).
        queries
            .iter()
            .rev()
            .map(|q| VisionResult {
                query_id: q.query_id,
                status: VisionQueryStatus::Resolved,
                label: Some(format!("label_{}", q.query_id)),
                localized_rect: Some(q.crop.rect),
                confidence_milli: if q.query_id == 10 { 950 } else { 200 },
                abstention_reason: None,
            })
            .collect()
    }
}

#[test]
fn vision_adapter_rejects_stale_and_duplicate_enforces_gate_and_preserves_outcomes() {
    let snap = make_snapshot("app:vision", 7, 55, 16, 16, vec![200u8; 16 * 16 * 4]);
    let rect = Rect {
        x: 0,
        y: 0,
        width: 8,
        height: 8,
    };
    let crop = TileCrop::from_snapshot(&snap, rect).unwrap();
    let client = UnfilteredReversingClient;

    let mut batcher = TileSubscriptionBatcher::new(BudgetLimits {
        max_requests: 10,
        max_units: 100,
        max_bytes: 100_000,
        max_in_flight: 10,
    });

    // Reject stale snapshot_revision.
    let stale_q = VisionQuery {
        query_id: 1,
        task: VisionTaskKind::Localize,
        prompt: "stale".into(),
        crop: crop.clone(),
        confidence_threshold_milli: 500,
        snapshot_revision: 6,
        binding_id: 55,
    };
    assert_eq!(
        dispatch_dirty_tile_batch(&client, &mut batcher, &[stale_q], 7, "app:vision", 5_000, 1_500),
        Err(PerceptionError::BindingMismatch("snapshot_revision"))
    );

    // Reject duplicate query_id.
    let dup_q = VisionQuery {
        query_id: 10,
        task: VisionTaskKind::Localize,
        prompt: "a".into(),
        crop: crop.clone(),
        confidence_threshold_milli: 500,
        snapshot_revision: 7,
        binding_id: 55,
    };
    assert_eq!(
        dispatch_dirty_tile_batch(
            &client,
            &mut batcher,
            &[dup_q.clone(), dup_q],
            7,
            "app:vision",
            5_000,
            1_500,
        ),
        Err(PerceptionError::BindingMismatch("duplicate_query_id"))
    );

    // Pre-queue an unrelated subscription to verify isolation.
    batcher
        .enqueue(make_request(
            999,
            999,
            QueryKind::Box,
            7,
            "app:other",
            rect,
            "other_model",
            "v0",
            5_000,
            1,
            16,
        ))
        .unwrap();

    // Enforce confidence gate on raw client results & correlate out-of-order responses by query_id.
    let q10 = VisionQuery {
        query_id: 10,
        task: VisionTaskKind::Localize,
        prompt: "hi".into(),
        crop: crop.clone(),
        confidence_threshold_milli: 800,
        snapshot_revision: 7,
        binding_id: 55,
    };
    let q20 = VisionQuery {
        query_id: 20,
        task: VisionTaskKind::Localize,
        prompt: "lo".into(),
        crop: crop.clone(),
        confidence_threshold_milli: 800,
        snapshot_revision: 7,
        binding_id: 55,
    };
    let results = dispatch_dirty_tile_batch(
        &client,
        &mut batcher,
        &[q10.clone(), q20],
        7,
        "app:vision",
        5_000,
        1_500,
    )
    .unwrap();
    assert_eq!(results.len(), 2);
    let r10 = results.iter().find(|r| r.query_id == 10).unwrap();
    let r20 = results.iter().find(|r| r.query_id == 20).unwrap();
    assert_eq!(r10.status, VisionQueryStatus::Resolved);
    assert_eq!(r10.label.as_deref(), Some("label_10"));
    assert_eq!(r20.status, VisionQueryStatus::Abstained);
    assert!(r20.label.is_none());

    // Late result (now_us > deadline_us) becomes Abstained with deadline_exceeded.
    let mut fresh_batcher = TileSubscriptionBatcher::new(BudgetLimits {
        max_requests: 10,
        max_units: 100,
        max_bytes: 100_000,
        max_in_flight: 10,
    });
    let late = dispatch_dirty_tile_batch(
        &client,
        &mut fresh_batcher,
        &[q10.clone()],
        7,
        "app:vision",
        1_000,
        1_001,
    )
    .unwrap();
    assert_eq!(late.len(), 1);
    assert_eq!(late[0].status, VisionQueryStatus::Abstained);
    assert_eq!(late[0].abstention_reason.as_deref(), Some("deadline_exceeded"));

    // Budget exhaustion becomes Unavailable with budget_exhausted.
    let mut tight_batcher = TileSubscriptionBatcher::new(BudgetLimits {
        max_requests: 0,
        max_units: 0,
        max_bytes: 0,
        max_in_flight: 0,
    });
    let exhausted = dispatch_dirty_tile_batch(
        &client,
        &mut tight_batcher,
        &[q10],
        7,
        "app:vision",
        5_000,
        1_500,
    )
    .unwrap();
    assert_eq!(exhausted.len(), 1);
    assert_eq!(exhausted[0].status, VisionQueryStatus::Unavailable);
    assert_eq!(
        exhausted[0].abstention_reason.as_deref(),
        Some("budget_exhausted")
    );
}

// ---------------------------------------------------------------------------
// 8. dHash, Hamming short-circuit, TileDiffGate & adjacent tile coalescing
// ---------------------------------------------------------------------------

#[test]
fn dhash_exact_aa_noise_short_circuit_and_tile_diff_gate() {
    let w = 18u32;
    let h = 16u32;
    let mut base = vec![0u8; (w * h * 4) as usize];
    for y in 0..h {
        for x in 0..w {
            let v = if x < w / 2 { 220u8 } else { 30u8 };
            set_pixel(&mut base, w, x, y, v, v, v);
        }
    }
    let h_base = compute_dhash_rgba8(w, h, &base).unwrap();
    assert_eq!(hamming_distance(h_base, h_base), 0);
    assert!(is_perceptually_unchanged(h_base, h_base, 0));

    // Apply subtle AA-like luma perturbation that keeps relative gradients intact.
    let mut aa_noise = base.clone();
    for y in 0..h {
        for x in 0..w {
            let idx = ((y * w + x) * 4) as usize;
            aa_noise[idx] = aa_noise[idx].saturating_add(3);
            aa_noise[idx + 1] = aa_noise[idx + 1].saturating_add(2);
            aa_noise[idx + 2] = aa_noise[idx + 2].saturating_add(1);
        }
    }
    let h_aa = compute_dhash_rgba8(w, h, &aa_noise).unwrap();
    assert!(is_perceptually_unchanged(h_base, h_aa, 2));

    // Invert image => strong gradient flip => large Hamming distance.
    let mut inverted = vec![0u8; (w * h * 4) as usize];
    for y in 0..h {
        for x in 0..w {
            let v = if x < w / 2 { 30u8 } else { 220u8 };
            set_pixel(&mut inverted, w, x, y, v, v, v);
        }
    }
    let h_inv = compute_dhash_rgba8(w, h, &inverted).unwrap();
    assert!(!is_perceptually_unchanged(h_base, h_inv, 2));
    assert!(hamming_distance(h_base, h_inv) > 2);

    // TileDiffGate combines exact FNV-1a fast path and dHash threshold.
    let mut gate = TileDiffGate::new(2);
    let coord = TileCoord { col: 0, row: 0 };
    assert!(matches!(
        gate.evaluate_tile(coord, w, h, &base).unwrap(),
        TileDiffDecision::Changed { prev_dhash: None, .. }
    ));
    assert!(matches!(
        gate.evaluate_tile(coord, w, h, &base).unwrap(),
        TileDiffDecision::ExactMatch { .. }
    ));
    assert!(matches!(
        gate.evaluate_tile(coord, w, h, &aa_noise).unwrap(),
        TileDiffDecision::PerceptuallyUnchanged { .. }
    ));
    assert!(matches!(
        gate.evaluate_tile(coord, w, h, &inverted).unwrap(),
        TileDiffDecision::Changed { prev_dhash: Some(_), .. }
    ));

    gate.clear();
    assert!(matches!(
        gate.evaluate_tile(coord, w, h, &base).unwrap(),
        TileDiffDecision::Changed { prev_dhash: None, .. }
    ));
}

#[test]
fn coalesce_dirty_tiles_merges_adjacent_and_reports_padding() {
    // 20x12 frame with 8x8 tiles => cols 0..=2 (last col width 4), rows 0..=1 (last row height 4).
    let tiles = vec![
        TileCoord { col: 0, row: 0 },
        TileCoord { col: 1, row: 0 },
        TileCoord { col: 2, row: 1 },
    ];
    let regions = coalesce_dirty_tiles(&tiles, 8, 20, 12).unwrap();
    assert_eq!(regions.len(), 2);

    // Component 1: (0,0) + (1,0) => exact 16x8, no padding.
    assert_eq!(regions[0].tile_count, 2);
    assert_eq!(
        regions[0].bbox_px,
        Rect {
            x: 0,
            y: 0,
            width: 16,
            height: 8
        }
    );
    assert_eq!(regions[0].padded_from_px, None);

    // Component 2: edge tile (2,1) => clamped to 4x4, raw tile size 8x8.
    assert_eq!(regions[1].tile_count, 1);
    assert_eq!(
        regions[1].bbox_px,
        Rect {
            x: 16,
            y: 8,
            width: 4,
            height: 4
        }
    );
    assert_eq!(regions[1].padded_from_px, Some((8, 8)));

    // DirtyTileIndex::coalesce_last_dirty integrates cleanly.
    let mut idx = DirtyTileIndex::new(8).unwrap();
    let snap = make_snapshot("app:coal", 1, 1, 20, 12, vec![10u8; 20 * 12 * 4]);
    let _ = idx.index_snapshot(&snap).unwrap();
    let all = idx.coalesce_last_dirty().unwrap();
    assert_eq!(all.len(), 1);
    assert_eq!(all[0].tile_count, 6);
    assert_eq!(all[0].padded_from_px, Some((24, 16)));
}

// ---------------------------------------------------------------------------
// 9. UFO2-style SpeculativeActionBatcher
// ---------------------------------------------------------------------------

#[test]
fn speculative_action_batcher_happy_path_abort_and_epoch_drift() {
    let batcher = SpeculativeActionBatcher::default();
    assert_eq!(batcher.max_batch_len(), 5);
    assert!(SpeculativeActionBatcher::new(0).is_err());
    assert!(SpeculativeActionBatcher::new(6).is_err());

    let steps = vec![
        SpeculativeStep {
            step_index: 0,
            action: "focus".into(),
            expected_seat_epoch: 10,
            expected_dhash: Some(0xAA),
            max_hamming: 1,
            expected_uia_hash: Some(100),
        },
        SpeculativeStep {
            step_index: 1,
            action: "click_ok".into(),
            expected_seat_epoch: 10,
            expected_dhash: Some(0xBB),
            max_hamming: 0,
            expected_uia_hash: Some(200),
        },
        SpeculativeStep {
            step_index: 2,
            action: "confirm".into(),
            expected_seat_epoch: 10,
            expected_dhash: Some(0xCC),
            max_hamming: 2,
            expected_uia_hash: None,
        },
    ];

    // Happy path: all 3 steps verified.
    let ok_report = batcher
        .execute_batch(10, &steps, |idx, _s| match idx {
            0 => SpeculativeStepObservation {
                actual_seat_epoch: 10,
                actual_dhash: 0xAA ^ 1, // hamming 1 <= 1
                actual_uia_hash: Some(100),
                detail: "focused".into(),
            },
            1 => SpeculativeStepObservation {
                actual_seat_epoch: 10,
                actual_dhash: 0xBB,
                actual_uia_hash: Some(200),
                detail: "clicked".into(),
            },
            _ => SpeculativeStepObservation {
                actual_seat_epoch: 10,
                actual_dhash: 0xCC,
                actual_uia_hash: None,
                detail: "confirmed".into(),
            },
        })
        .unwrap();
    assert_eq!(ok_report.completed_steps, 3);
    assert_eq!(ok_report.aborted_at_step, None);
    assert!(!ok_report.escalated_to_tier3);

    // Abort on first failed post-condition (step 1 dHash mismatch): step 2 must NOT run.
    let mut called = Vec::new();
    let fail_report = batcher
        .execute_batch(10, &steps, |idx, _s| {
            called.push(idx);
            match idx {
                0 => SpeculativeStepObservation {
                    actual_seat_epoch: 10,
                    actual_dhash: 0xAA,
                    actual_uia_hash: Some(100),
                    detail: "focused".into(),
                },
                _ => SpeculativeStepObservation {
                    actual_seat_epoch: 10,
                    actual_dhash: 0xFF, // mismatch!
                    actual_uia_hash: Some(200),
                    detail: "wrong_screen".into(),
                },
            }
        })
        .unwrap();
    assert_eq!(called, vec![0, 1]);
    assert_eq!(fail_report.completed_steps, 1);
    assert_eq!(fail_report.aborted_at_step, Some(1));
    assert!(fail_report.escalated_to_tier3);
    assert_eq!(
        fail_report.steps[1].status,
        SpeculativeStepStatus::PostConditionFailed
    );

    // Seat epoch drift before step 0: executor must NOT run at all.
    let mut drift_called = false;
    let drift_report = batcher
        .execute_batch(11, &steps, |_idx, _s| {
            drift_called = true;
            SpeculativeStepObservation {
                actual_seat_epoch: 11,
                actual_dhash: 0,
                actual_uia_hash: None,
                detail: String::new(),
            }
        })
        .unwrap();
    assert!(!drift_called);
    assert_eq!(drift_report.completed_steps, 0);
    assert_eq!(drift_report.aborted_at_step, Some(0));
    assert!(drift_report.escalated_to_tier3);
    assert_eq!(
        drift_report.steps[0].status,
        SpeculativeStepStatus::EpochDriftBeforeStep
    );
}

// ---------------------------------------------------------------------------
// 10. JevBridgeVisionClient timeout, in_flight RAII, stderr, loopback IPC
// ---------------------------------------------------------------------------

static ENV_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

/// Serializes env-sensitive integration tests and clears `FRACTALPUS_GHOST_HANDS_KILL_SWITCH`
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

fn accept_with_timeout(
    listener: &std::net::TcpListener,
    timeout: std::time::Duration,
) -> Option<std::net::TcpStream> {
    listener.set_nonblocking(true).ok()?;
    let deadline = std::time::Instant::now() + timeout;
    loop {
        match listener.accept() {
            Ok((stream, _)) => {
                let _ = stream.set_nonblocking(false);
                return Some(stream);
            }
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                if std::time::Instant::now() >= deadline {
                    return None;
                }
                std::thread::sleep(std::time::Duration::from_millis(5));
            }
            Err(_) => return None,
        }
    }
}

#[test]
fn jev_bridge_subprocess_timeout_stderr_and_in_flight_raii() {
    let _env = KillSwitchEnvGuard::clear();
    let query = VisionQuery {
        query_id: 404,
        task: VisionTaskKind::Localize,
        prompt: "save".into(),
        crop: TileCrop {
            rect: Rect {
                x: 0,
                y: 0,
                width: 2,
                height: 2,
            },
            width: 2,
            height: 2,
            pixels_rgba: vec![128; 16],
        },
        confidence_threshold_milli: 700,
        snapshot_revision: 1,
        binding_id: 1,
    };

    // Legacy subprocess transport was removed in favor of native hosted HTTP; configuring
    // `python_bin` must fail closed immediately with zero attempts and clean `in_flight` state.
    let mut legacy_client = JevBridgeVisionClient::default();
    legacy_client.python_bin = "python3".into();
    legacy_client.bridge_module = "unused".into();
    legacy_client.timeout_ms = 50;
    let (res, receipt) = legacy_client.evaluate_with_receipt(&query);
    assert_eq!(res.status, VisionQueryStatus::Unavailable);
    assert_eq!(
        res.abstention_reason.as_deref(),
        Some("bridge_spawn_failed: subprocess_transport_removed_use_hosted_http")
    );
    assert_eq!(receipt.attempts, 0);
    assert_eq!(legacy_client.in_flight(), 0);
}

#[test]
fn jev_bridge_ipc_loopback_roundtrip_and_serde_json() {
    use std::io::{BufRead, BufReader, Write};
    use std::net::TcpListener;
    use std::time::Duration;

    let _env = KillSwitchEnvGuard::clear();
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap().to_string();

    let server = std::thread::spawn(move || -> Result<(), String> {
        let mut stream = accept_with_timeout(&listener, Duration::from_secs(5))
            .ok_or_else(|| "ipc_accept_timeout".to_string())?;
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .map_err(|e| format!("set_read_timeout: {e}"))?;
        stream
            .set_write_timeout(Some(Duration::from_secs(5)))
            .map_err(|e| format!("set_write_timeout: {e}"))?;
        let mut reader = BufReader::new(
            stream
                .try_clone()
                .map_err(|e| format!("try_clone: {e}"))?,
        );
        let mut line = String::new();
        reader
            .read_line(&mut line)
            .map_err(|e| format!("read_line: {e}"))?;
        let req: serde_json::Value =
            serde_json::from_str(line.trim()).map_err(|e| format!("invalid_req_json: {e}"))?;
        if req["query_id"] != 55 || req["prompt"] != "submit" {
            return Err(format!("unexpected_req: {req}"));
        }
        let resp = r#"{"label":"submit_btn","confidence":0.91,"rect":{"x":4,"y":8,"width":40,"height":16}}"#;
        stream
            .write_all(resp.as_bytes())
            .and_then(|_| stream.write_all(b"\n"))
            .and_then(|_| stream.flush())
            .map_err(|e| format!("write_resp: {e}"))?;
        Ok(())
    });

    let mut client = JevBridgeVisionClient::default();
    client.transport = VisionBridgeTransport::IpcLoopback { addr };
    client.timeout_ms = 2_000;
    let query = VisionQuery {
        query_id: 55,
        task: VisionTaskKind::Localize,
        prompt: "submit".into(),
        crop: TileCrop {
            rect: Rect {
                x: 0,
                y: 0,
                width: 2,
                height: 2,
            },
            width: 2,
            height: 2,
            pixels_rgba: vec![200; 16],
        },
        confidence_threshold_milli: 800,
        snapshot_revision: 3,
        binding_id: 9,
    };

    let res = client.evaluate(&query);
    let srv_res = server.join().unwrap();
    assert!(srv_res.is_ok(), "IPC server failed: {srv_res:?}");

    assert_eq!(res.status, VisionQueryStatus::Resolved);
    assert_eq!(res.label.as_deref(), Some("submit_btn"));
    assert_eq!(res.confidence_milli, 910);
    assert_eq!(
        res.localized_rect,
        Some(Rect {
            x: 4,
            y: 8,
            width: 40,
            height: 16
        })
    );
    assert_eq!(client.in_flight(), 0);
}
