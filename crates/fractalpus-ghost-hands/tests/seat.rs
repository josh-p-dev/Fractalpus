use fractalpus_ghost_hands::platform::dxgi::{DxgiDuplicationSource, StubDxgiSource};
use fractalpus_ghost_hands::platform::human_interrupt::{
    HumanInterruptSource, MockInterruptSource, RawInterruptSample, TakeoverCertainty,
};
use fractalpus_ghost_hands::platform::input_boundary::{
    InputBoundary, InputCommand, ModifierState, OwnedWindowInputAdapter,
};
use fractalpus_ghost_hands::platform::topology::{
    query_live_topology, AllowedSurface, DisplayStatus, DisplayTopology, MonitorInfo, MonitorRect,
    ScreenPoint, SurfaceId, SurfacePoint,
};
use fractalpus_ghost_hands::platform::PlatformError;
use fractalpus_ghost_hands::seat::*;

fn base_scope(run_id: &str, window_incarnation: u64, expires_at_us: u64) -> FixtureScope {
    FixtureScope {
        run_id: run_id.to_string(),
        process_id: 1001,
        window_incarnation,
        permitted_regions: vec![
            ("view-0".to_string(), 0, 0, 3840, 2160),
            ("view-1".to_string(), 0, 0, 3840, 2160),
            ("view-2".to_string(), 0, 0, 3840, 2160),
            ("view-3".to_string(), 0, 0, 3840, 2160),
        ],
        permitted_operations: vec![
            GestureKind::Click,
            GestureKind::DoubleClick,
            GestureKind::DragStart,
            GestureKind::DragMove,
            GestureKind::DragRelease,
        ],
        expires_at_us,
        opted_in: true,
    }
}

#[allow(clippy::too_many_arguments)]
fn make_proposal(
    generation: u64,
    agent_id: &str,
    surface_id: &str,
    scene_id: &str,
    record_id: &str,
    revision: u64,
    effect_id: &str,
    gesture_kind: GestureKind,
    window_incarnation: u64,
    deadline_us: u64,
) -> Proposal {
    Proposal {
        deadline_us,
        seat_generation: generation,
        grant_id: format!("grant-{effect_id}"),
        scene_id: scene_id.to_string(),
        record_id: record_id.to_string(),
        revision,
        effect_id: effect_id.to_string(),
        agent_id: agent_id.to_string(),
        task_id: "task-1".to_string(),
        surface_id: surface_id.to_string(),
        gesture_kind,
        release_during_wait: false,
        window_incarnation,
    }
}

fn setup_running(seat_id: usize, run_id: &str, inc: u64) -> (SeatArbiter, InMemoryFixture) {
    let mut arbiter = SeatArbiter::new(seat_id);
    let fixture = InMemoryFixture::with_four_4k_views(run_id, inc);
    arbiter
        .opt_in(base_scope(run_id, inc, 10_000_000), 1_000)
        .unwrap();
    let obs = fixture.observe("view-0").unwrap();
    arbiter.record_observation(&obs);
    (arbiter, fixture)
}

fn make_monitor(
    id: &str,
    left: i32,
    top: i32,
    right: i32,
    bottom: i32,
    dpi: u32,
    status: DisplayStatus,
) -> MonitorInfo {
    MonitorInfo {
        id: id.to_string(),
        label: format!("Monitor {id}"),
        is_internal: false,
        rect: MonitorRect {
            left,
            top,
            right,
            bottom,
        },
        dpi,
        status,
    }
}

#[allow(clippy::too_many_arguments)]
fn make_surface(
    id: &str,
    monitor_id: &str,
    origin_screen: (i32, i32),
    width_px: u32,
    height_px: u32,
    dpi: u32,
    window_incarnation: u64,
    obscured: bool,
) -> AllowedSurface {
    AllowedSurface {
        id: SurfaceId(id.to_string()),
        monitor_id: monitor_id.to_string(),
        origin_screen,
        width_px,
        height_px,
        dpi,
        window_incarnation,
        obscured,
    }
}

fn make_input_cmd() -> InputCommand {
    InputCommand {
        surface_id: "win-1".to_string(),
        expected_incarnation: 7,
        actual_incarnation: 7,
        focused: true,
        pointer_owned: true,
        obscured: false,
        expected_modifiers: ModifierState::default(),
        actual_modifiers: ModifierState::default(),
        x: 100,
        y: 200,
    }
}

// --- 1-7: Seat arbiter, effect journal, revocation, lost-ACK reconciliation & 4x4K ---

#[test]
fn seat_and_object_atomic_co_acquisition() {
    let (mut arbiter, fixture) = setup_running(0, "run-coacq", 1);
    let gen = arbiter.generation();
    let obs0 = fixture.observe("view-0").unwrap();
    let obs1 = fixture.observe("view-1").unwrap();

    let key0 = ObjectKey {
        scene_id: obs0.scene_id.clone(),
        record_id: obs0.record_id.clone(),
    };
    let key1 = ObjectKey {
        scene_id: obs1.scene_id.clone(),
        record_id: obs1.record_id.clone(),
    };

    let p_a = make_proposal(
        gen,
        "agent-a",
        "view-0",
        &obs0.scene_id,
        &obs0.record_id,
        obs0.revision,
        "eff-a",
        GestureKind::Click,
        1,
        5_000_000,
    );
    assert_eq!(arbiter.try_acquire(&p_a, 1_100, 1), Ok(()));
    assert!(arbiter.is_seat_held());
    assert!(arbiter.is_object_reserved(&key0));

    // Holding seat blocks second requester; failed co-acquisition leaves key1 unreserved.
    let p_b = make_proposal(
        gen,
        "agent-b",
        "view-1",
        &obs1.scene_id,
        &obs1.record_id,
        obs1.revision,
        "eff-b",
        GestureKind::Click,
        1,
        5_000_000,
    );
    let err = arbiter.try_acquire(&p_b, 1_200, 2).unwrap_err();
    assert_eq!(err, RejectReason::SeatBusy);
    assert!(!arbiter.is_object_reserved(&key1));

    // Release seat while keeping key0 reserved: seat is free, but key0 still blocks agent-b.
    assert!(arbiter.release_seat_for_wait("agent-a", &key0));
    assert!(!arbiter.is_seat_held());
    assert!(arbiter.is_object_reserved(&key0));

    let p_b_same_obj = make_proposal(
        gen,
        "agent-b",
        "view-0",
        &obs0.scene_id,
        &obs0.record_id,
        obs0.revision,
        "eff-b2",
        GestureKind::Click,
        1,
        5_000_000,
    );
    let err2 = arbiter.try_acquire(&p_b_same_obj, 1_300, 3).unwrap_err();
    assert_eq!(err2, RejectReason::ObjectReserved);
    assert!(!arbiter.is_seat_held());

    arbiter.release_all("agent-a", &key0);
    assert!(!arbiter.is_object_reserved(&key0));
}

#[test]
fn drag_lock_and_release_during_wait() {
    let (mut arbiter, mut fixture) = setup_running(0, "run-drag", 1);
    let gen = arbiter.generation();
    let obs = fixture.observe("view-0").unwrap();
    let key = ObjectKey {
        scene_id: obs.scene_id.clone(),
        record_id: obs.record_id.clone(),
    };

    let drag_start = make_proposal(
        gen,
        "agent-a",
        "view-0",
        &obs.scene_id,
        &obs.record_id,
        obs.revision,
        "eff-ds",
        GestureKind::DragStart,
        1,
        5_000_000,
    );
    let receipt = arbiter
        .execute_proposal(&drag_start, &mut fixture, 1_100, 1)
        .unwrap();
    assert!(receipt.applied);
    assert_eq!(arbiter.active_drag_owner(), Some("agent-a"));

    // Other agent is excluded while drag lock is held.
    let other = make_proposal(
        gen,
        "agent-b",
        "view-0",
        &obs.scene_id,
        &obs.record_id,
        receipt.new_revision,
        "eff-other",
        GestureKind::Click,
        1,
        5_000_000,
    );
    assert_eq!(
        arbiter.try_acquire(&other, 1_200, 2),
        Err(RejectReason::DragLocked)
    );

    // release_during_wait frees seat while retaining object reservation.
    let mut wait_prop = make_proposal(
        gen,
        "agent-a",
        "view-0",
        &obs.scene_id,
        &obs.record_id,
        receipt.new_revision,
        "eff-wait",
        GestureKind::DragMove,
        1,
        5_000_000,
    );
    wait_prop.release_during_wait = true;
    assert!(arbiter.release_seat_for_wait("agent-a", &key));
    assert!(!arbiter.is_seat_held());
    assert!(arbiter.is_object_reserved(&key));

    // DragRelease clears drag lock.
    let drag_release = make_proposal(
        gen,
        "agent-a",
        "view-0",
        &obs.scene_id,
        &obs.record_id,
        receipt.new_revision,
        "eff-dr",
        GestureKind::DragRelease,
        1,
        5_000_000,
    );
    let r2 = arbiter
        .execute_proposal(&drag_release, &mut fixture, 1_300, 3)
        .unwrap();
    assert!(r2.applied);
    assert_eq!(arbiter.active_drag_owner(), None);
}

#[test]
fn skipped_tick_accounting_without_catchup() {
    let (mut arbiter, fixture) = setup_running(0, "run-tick", 1);
    let gen = arbiter.generation();
    let obs = fixture.observe("view-0").unwrap();
    let key = ObjectKey {
        scene_id: obs.scene_id.clone(),
        record_id: obs.record_id.clone(),
    };

    let p1 = make_proposal(
        gen,
        "agent-a",
        "view-0",
        &obs.scene_id,
        &obs.record_id,
        obs.revision,
        "eff-t1",
        GestureKind::Click,
        1,
        5_000_000,
    );
    assert_eq!(arbiter.try_acquire(&p1, 1_100, 10), Ok(()));
    arbiter.release_all("agent-a", &key);

    let before = arbiter.skipped_ticks();
    let p_stale_tick = make_proposal(
        gen,
        "agent-a",
        "view-0",
        &obs.scene_id,
        &obs.record_id,
        obs.revision,
        "eff-t0",
        GestureKind::Click,
        1,
        5_000_000,
    );
    assert_eq!(
        arbiter.try_acquire(&p_stale_tick, 1_200, 9),
        Err(RejectReason::SupersededTick)
    );
    assert!(arbiter.skipped_ticks() > before);
}

#[test]
fn default_stopped_and_explicit_opt_in_checks() {
    let fixture = InMemoryFixture::with_four_4k_views("run-optin", 7);
    let obs = fixture.observe("view-0").unwrap();

    // Fresh SeatArbiter starts Stopped.
    let mut arbiter = SeatArbiter::new(0);
    assert_eq!(arbiter.state(), RuntimeState::Stopped);
    let p = make_proposal(
        arbiter.generation(),
        "agent-a",
        "view-0",
        &obs.scene_id,
        &obs.record_id,
        obs.revision,
        "eff-s",
        GestureKind::Click,
        7,
        5_000_000,
    );
    assert_eq!(arbiter.try_acquire(&p, 1_000, 1), Err(RejectReason::Stopped));

    // Expired scope.
    let mut expired_scope = base_scope("run-optin", 7, 500);
    expired_scope.expires_at_us = 500;
    assert_eq!(arbiter.opt_in(expired_scope, 1_000), Err(RejectReason::Expired));

    // Valid opt-in, then foreign window incarnation.
    arbiter
        .opt_in(base_scope("run-optin", 7, 10_000_000), 1_000)
        .unwrap();
    arbiter.record_observation(&obs);
    let p_foreign = make_proposal(
        arbiter.generation(),
        "agent-a",
        "view-0",
        &obs.scene_id,
        &obs.record_id,
        obs.revision,
        "eff-fw",
        GestureKind::Click,
        99,
        5_000_000,
    );
    assert_eq!(
        arbiter.try_acquire(&p_foreign, 1_100, 2),
        Err(RejectReason::ForeignWindow)
    );

    // Out-of-scope region/operation.
    let p_oos_region = make_proposal(
        arbiter.generation(),
        "agent-a",
        "view-unpermitted",
        &obs.scene_id,
        &obs.record_id,
        obs.revision,
        "eff-or",
        GestureKind::Click,
        7,
        5_000_000,
    );
    assert_eq!(
        arbiter.try_acquire(&p_oos_region, 1_200, 3),
        Err(RejectReason::OutOfScope)
    );

    let mut narrow_scope = base_scope("run-optin", 7, 10_000_000);
    narrow_scope.permitted_operations = vec![GestureKind::Click];
    let mut arbiter2 = SeatArbiter::new(1);
    arbiter2.opt_in(narrow_scope, 1_000).unwrap();
    arbiter2.record_observation(&obs);
    let p_oos_op = make_proposal(
        arbiter2.generation(),
        "agent-a",
        "view-0",
        &obs.scene_id,
        &obs.record_id,
        obs.revision,
        "eff-oo",
        GestureKind::DragStart,
        7,
        5_000_000,
    );
    assert_eq!(
        arbiter2.try_acquire(&p_oos_op, 1_100, 1),
        Err(RejectReason::OutOfScope)
    );
}

#[test]
fn interruptions_advance_generation_and_require_fresh_observe() {
    let events = [
        InterruptEvent::Cancel,
        InterruptEvent::HumanTakeover,
        InterruptEvent::ScopeLoss,
        InterruptEvent::ShiftHandoff,
    ];

    for (idx, event) in events.iter().enumerate() {
        let (mut arbiter, mut fixture) = setup_running(idx, "run-int", 1);
        let prev_gen = arbiter.generation();
        let obs = fixture.observe("view-0").unwrap();

        // Hold a drag before interrupting.
        let ds = make_proposal(
            prev_gen,
            "agent-a",
            "view-0",
            &obs.scene_id,
            &obs.record_id,
            obs.revision,
            "eff-ds",
            GestureKind::DragStart,
            1,
            5_000_000,
        );
        arbiter
            .execute_proposal(&ds, &mut fixture, 1_100, 1)
            .unwrap();
        assert_eq!(arbiter.active_drag_owner(), Some("agent-a"));

        let receipt = arbiter.interrupt(*event);
        let _ = fixture.interrupt(*event).unwrap();
        assert_eq!(receipt.previous_generation, prev_gen);
        assert!(receipt.new_generation > prev_gen);
        assert!(receipt.cleared_held_drag);
        assert_eq!(receipt.state, RuntimeState::PausedInterrupted);
        assert_eq!(receipt.event, *event);
        assert_eq!(arbiter.active_drag_owner(), None);

        arbiter.resume(1_200).unwrap();
        // Fresh observe required before dispatch.
        let after_gen = arbiter.generation();
        let p_no_obs = make_proposal(
            after_gen,
            "agent-a",
            "view-0",
            &obs.scene_id,
            &obs.record_id,
            obs.revision + 1,
            "eff-noobs",
            GestureKind::Click,
            1,
            5_000_000,
        );
        assert_eq!(
            arbiter.try_acquire(&p_no_obs, 1_250, 2),
            Err(RejectReason::NeedsFreshObserve)
        );

        // Record fresh observation, then previous-generation proposal is rejected.
        let fresh_obs = fixture.observe("view-0").unwrap();
        arbiter.record_observation(&fresh_obs);
        let p_stale_gen = make_proposal(
            prev_gen,
            "agent-a",
            "view-0",
            &fresh_obs.scene_id,
            &fresh_obs.record_id,
            fresh_obs.revision,
            "eff-stale",
            GestureKind::Click,
            1,
            5_000_000,
        );
        assert_eq!(
            arbiter.try_acquire(&p_stale_gen, 1_300, 3),
            Err(RejectReason::StaleGeneration)
        );
    }
}

#[test]
fn effect_journal_interruptions_lost_ack_and_unknown_reconciliation() {
    // (a) Interruption before dispatch -> zero fixture effects.
    let (mut arbiter, mut fixture) = setup_running(0, "run-journal", 1);
    let gen = arbiter.generation();
    let obs = fixture.observe("view-0").unwrap();
    let _ = arbiter.interrupt(InterruptEvent::Cancel);
    let p_a = make_proposal(
        gen,
        "agent-a",
        "view-0",
        &obs.scene_id,
        &obs.record_id,
        obs.revision,
        "eff-before",
        GestureKind::Click,
        1,
        5_000_000,
    );
    assert!(arbiter
        .execute_proposal(&p_a, &mut fixture, 1_100, 1)
        .is_err());
    assert_eq!(fixture.effect_count("eff-before"), 0);

    // (b) Interruption mid-drag -> drag lock cleared, stale drag move rejected.
    let (mut arbiter_b, mut fixture_b) = setup_running(1, "run-journal-b", 1);
    let gen_b = arbiter_b.generation();
    let obs_b = fixture_b.observe("view-0").unwrap();
    let ds = make_proposal(
        gen_b,
        "agent-a",
        "view-0",
        &obs_b.scene_id,
        &obs_b.record_id,
        obs_b.revision,
        "eff-b-ds",
        GestureKind::DragStart,
        1,
        5_000_000,
    );
    let ds_r = arbiter_b
        .execute_proposal(&ds, &mut fixture_b, 1_100, 1)
        .unwrap();
    assert_eq!(arbiter_b.active_drag_owner(), Some("agent-a"));
    let ir = arbiter_b.interrupt(InterruptEvent::HumanTakeover);
    assert!(ir.cleared_held_drag);
    assert_eq!(arbiter_b.active_drag_owner(), None);
    let stale_move = make_proposal(
        gen_b,
        "agent-a",
        "view-0",
        &obs_b.scene_id,
        &obs_b.record_id,
        ds_r.new_revision,
        "eff-b-dm",
        GestureKind::DragMove,
        1,
        5_000_000,
    );
    assert!(arbiter_b
        .execute_proposal(&stale_move, &mut fixture_b, 1_200, 2)
        .is_err());
    assert_eq!(fixture_b.effect_count("eff-b-dm"), 0);

    // (c) Lost ACK after application -> read_effect is Confirmed, reconcile is AlreadyConfirmed, duplicate suppressed.
    let (mut arbiter_c, mut fixture_c) = setup_running(2, "run-journal-c", 1);
    let gen_c = arbiter_c.generation();
    let obs_c = fixture_c.observe("view-0").unwrap();
    fixture_c.inject_lost_ack_next();
    let p_c = make_proposal(
        gen_c,
        "agent-a",
        "view-0",
        &obs_c.scene_id,
        &obs_c.record_id,
        obs_c.revision,
        "eff-lost-ack",
        GestureKind::Click,
        1,
        5_000_000,
    );
    let _ = arbiter_c.execute_proposal(&p_c, &mut fixture_c, 1_100, 1);
    let indep = fixture_c.read_effect("eff-lost-ack").unwrap();
    assert_eq!(indep.state, EffectState::Confirmed);
    assert_eq!(
        arbiter_c
            .journal_mut()
            .reconcile_with_fixture("eff-lost-ack", &fixture_c),
        ReconcileOutcome::AlreadyConfirmed
    );
    assert_eq!(fixture_c.effect_count("eff-lost-ack"), 1);

    // Duplicate attempt is rejected with DuplicateConfirmedEffect and effect_count remains 1.
    let dup_res = arbiter_c.execute_proposal(&p_c, &mut fixture_c, 1_200, 2);
    assert_eq!(dup_res, Err(RejectReason::DuplicateConfirmedEffect));
    assert_eq!(fixture_c.effect_count("eff-lost-ack"), 1);

    // Unknown effect -> reconcile returns BlockedUnknown, repeat rejected with BlockedUnknownEffect.
    fixture_c.inject_unknown_effect(
        "eff-unk",
        &obs_c.scene_id,
        &obs_c.record_id,
        obs_c.revision,
        gen_c,
    );
    assert_eq!(
        arbiter_c
            .journal_mut()
            .reconcile_with_fixture("eff-unk", &fixture_c),
        ReconcileOutcome::BlockedUnknown
    );
    let p_unk = make_proposal(
        gen_c,
        "agent-a",
        "view-0",
        &obs_c.scene_id,
        &obs_c.record_id,
        obs_c.revision,
        "eff-unk",
        GestureKind::Click,
        1,
        5_000_000,
    );
    assert_eq!(
        arbiter_c.execute_proposal(&p_unk, &mut fixture_c, 1_300, 3),
        Err(RejectReason::BlockedUnknownEffect)
    );
}

#[test]
fn four_4k_views_single_seat_serializes_and_four_seats_are_independent() {
    // 1 SeatArbiter with 4x 3840x2160 views serializes seat access across all 4 surfaces.
    let (mut single_arbiter, single_fixture) = setup_running(0, "run-4k-1seat", 1);
    let gen = single_arbiter.generation();
    let obs0 = single_fixture.observe("view-0").unwrap();
    assert_eq!(obs0.view_size, (3840, 2160));
    let p0 = make_proposal(
        gen,
        "agent-0",
        "view-0",
        &obs0.scene_id,
        &obs0.record_id,
        obs0.revision,
        "eff-v0",
        GestureKind::Click,
        1,
        5_000_000,
    );
    assert_eq!(single_arbiter.try_acquire(&p0, 1_100, 1), Ok(()));

    for idx in 1..4 {
        let sid = format!("view-{idx}");
        let obs = single_fixture.observe(&sid).unwrap();
        assert_eq!(obs.view_size, (3840, 2160));
        let p = make_proposal(
            gen,
            &format!("agent-{idx}"),
            &sid,
            &obs.scene_id,
            &obs.record_id,
            obs.revision,
            &format!("eff-v{idx}"),
            GestureKind::Click,
            1,
            5_000_000,
        );
        assert_eq!(
            single_arbiter.try_acquire(&p, 1_100 + idx as u64, 1 + idx as u64),
            Err(RejectReason::SeatBusy)
        );
    }

    // 4 separate InMemoryFixture + SeatArbiter sessions proceed independently without cross-seat blocking.
    let mut sessions: Vec<(SeatArbiter, InMemoryFixture)> = (0..4)
        .map(|i| setup_running(i, &format!("run-4k-seat-{i}"), 10 + i as u64))
        .collect();

    for (i, (arb, fix)) in sessions.iter_mut().enumerate() {
        let obs = fix.observe("view-0").unwrap();
        assert_eq!(obs.view_size, (3840, 2160));
        let p = make_proposal(
            arb.generation(),
            &format!("agent-{i}"),
            "view-0",
            &obs.scene_id,
            &obs.record_id,
            obs.revision,
            &format!("eff-ind-{i}"),
            GestureKind::Click,
            10 + i as u64,
            5_000_000,
        );
        assert_eq!(arb.try_acquire(&p, 1_100, 1), Ok(()));
        assert!(arb.is_seat_held());
    }
}

// --- 8-9: Platform topology, allowlist, input boundary, human interrupt & DXGI stub ---

#[test]
fn platform_topology_negative_origin_and_mixed_dpi_round_trip() {
    let monitors = vec![
        make_monitor("m_neg", -1920, 0, 0, 1080, 96, DisplayStatus::Active),
        make_monitor("m_125", 0, 0, 1920, 1080, 120, DisplayStatus::Active),
        make_monitor("m_150", 1920, 0, 3840, 1080, 144, DisplayStatus::Active),
        make_monitor("m_200", 3840, 0, 5760, 1080, 192, DisplayStatus::Active),
    ];
    let mut topo = DisplayTopology::new(monitors);

    let cases = [
        ("s_96", "m_neg", (-1920, 0), 96u32, (200, 150)),
        ("s_120", "m_125", (100, 50), 120u32, (200, 150)),
        ("s_144", "m_150", (2020, 80), 144u32, (200, 150)),
        ("s_192", "m_200", (3940, 100), 192u32, (200, 150)),
    ];

    for (sid, mid, origin, dpi, (px, py)) in cases {
        let id = SurfaceId(sid.to_string());
        topo.register_surface(make_surface(sid, mid, origin, 800, 600, dpi, 1, false));
        let pt = SurfacePoint {
            surface_id: id.clone(),
            x: px,
            y: py,
        };
        let screen = topo
            .surface_to_screen(&id, 1, pt)
            .expect("valid surface point should map to screen");
        let round_trip = topo
            .screen_to_surface(&id, 1, screen)
            .expect("mapped screen point should round-trip to surface");
        assert_eq!(round_trip.surface_id, id);
        assert_eq!(round_trip.x, px);
        assert_eq!(round_trip.y, py);
    }
}

#[test]
fn platform_topology_excludes_unconfirmed_and_dead_monitors() {
    let monitors = vec![
        make_monitor("m_active", 0, 0, 1920, 1080, 96, DisplayStatus::Active),
        make_monitor(
            "m_unconfirmed",
            1920,
            0,
            3840,
            1080,
            96,
            DisplayStatus::Unconfirmed,
        ),
        make_monitor("m_dead", 3840, 0, 5760, 1080, 96, DisplayStatus::Dead),
    ];
    let topo = DisplayTopology::new(monitors);

    let active = topo.active_monitors();
    assert_eq!(active.len(), 1);
    assert_eq!(active[0].id, "m_active");

    assert_eq!(
        topo.resolve_screen_point(ScreenPoint { x: 2000, y: 100 }),
        Err(PlatformError::MonitorNotActive {
            monitor_id: "m_unconfirmed".to_string(),
        })
    );
    assert_eq!(
        topo.resolve_screen_point(ScreenPoint { x: 4000, y: 100 }),
        Err(PlatformError::MonitorNotActive {
            monitor_id: "m_dead".to_string(),
        })
    );
}

#[test]
fn platform_topology_rejects_inter_monitor_gap_and_out_of_bounds_without_clamping() {
    let monitors = vec![
        make_monitor("m_left", 0, 0, 1920, 1080, 96, DisplayStatus::Active),
        make_monitor("m_right", 2020, 0, 3940, 1080, 96, DisplayStatus::Active),
    ];
    let mut topo = DisplayTopology::new(monitors);
    let sid = SurfaceId("s1".to_string());
    topo.register_surface(make_surface("s1", "m_left", (100, 100), 400, 300, 96, 3, false));

    // Gap at x=1950 must return InterMonitorGap, never clamped to m_left or m_right.
    assert_eq!(
        topo.resolve_screen_point(ScreenPoint { x: 1950, y: 500 }),
        Err(PlatformError::InterMonitorGap { x: 1950, y: 500 })
    );

    // Out-of-bounds surface coordinates must return OutOfSurfaceBounds.
    assert_eq!(
        topo.surface_to_screen(
            &sid,
            3,
            SurfacePoint {
                surface_id: sid.clone(),
                x: 400,
                y: 10,
            },
        ),
        Err(PlatformError::OutOfSurfaceBounds { x: 400, y: 10 })
    );
    assert_eq!(
        topo.surface_to_screen(
            &sid,
            3,
            SurfacePoint {
                surface_id: sid.clone(),
                x: -1,
                y: 10,
            },
        ),
        Err(PlatformError::OutOfSurfaceBounds { x: -1, y: 10 })
    );
}

#[test]
fn platform_topology_resize_obscured_and_recycled_handle() {
    let monitors = vec![make_monitor(
        "m0",
        0,
        0,
        1920,
        1080,
        96,
        DisplayStatus::Active,
    )];
    let mut topo = DisplayTopology::new(monitors);
    let sid = SurfaceId("s_dyn".to_string());
    topo.register_surface(make_surface(
        "s_dyn", "m0", (50, 50), 200, 200, 96, 10, false,
    ));

    // Resize expands valid bounds.
    topo.update_surface_size(&sid, 500, 400).unwrap();
    assert!(topo
        .surface_to_screen(
            &sid,
            10,
            SurfacePoint {
                surface_id: sid.clone(),
                x: 450,
                y: 350,
            },
        )
        .is_ok());

    // Recycled handle mismatch rejected.
    assert_eq!(
        topo.surface_to_screen(
            &sid,
            11,
            SurfacePoint {
                surface_id: sid.clone(),
                x: 10,
                y: 10,
            },
        ),
        Err(PlatformError::RecycledHandle {
            expected: 11,
            actual: 10,
        })
    );

    // Obscured target rejected.
    topo.set_surface_obscured(&sid, true).unwrap();
    assert_eq!(
        topo.surface_to_screen(
            &sid,
            10,
            SurfacePoint {
                surface_id: sid.clone(),
                x: 10,
                y: 10,
            },
        ),
        Err(PlatformError::ObscuredTarget)
    );
}

#[test]
fn input_boundary_fails_closed_for_disabled_unavailable_and_invalid_state() {
    let cmd = make_input_cmd();

    let mut disabled = OwnedWindowInputAdapter::new_disabled();
    assert!(!disabled.is_armed());
    assert!(matches!(
        disabled.dispatch(&cmd),
        Err(PlatformError::PermissionDenied(_))
    ));

    let mut unavailable = OwnedWindowInputAdapter::new_unavailable();
    assert!(!unavailable.is_armed());
    assert!(matches!(
        unavailable.dispatch(&cmd),
        Err(PlatformError::BackendUnavailable(_))
    ));

    let mut test_adapter = OwnedWindowInputAdapter::new_test_owned(true);
    assert!(test_adapter.is_armed());

    let mut stale_focus = cmd.clone();
    stale_focus.focused = false;
    assert_eq!(
        test_adapter.dispatch(&stale_focus),
        Err(PlatformError::StaleFocus)
    );

    let mut bad_mods = cmd.clone();
    bad_mods.actual_modifiers.ctrl = true;
    assert_eq!(
        test_adapter.dispatch(&bad_mods),
        Err(PlatformError::UnexpectedModifiers)
    );

    let mut recycled = cmd.clone();
    recycled.actual_incarnation = 99;
    assert_eq!(
        test_adapter.dispatch(&recycled),
        Err(PlatformError::RecycledHandle {
            expected: 7,
            actual: 99,
        })
    );

    let mut obscured = cmd.clone();
    obscured.obscured = true;
    assert_eq!(
        test_adapter.dispatch(&obscured),
        Err(PlatformError::ObscuredTarget)
    );

    assert_eq!(test_adapter.dispatched_count(), 0);
}

#[test]
fn human_interrupt_provenance_and_generation_revocation() {
    assert_eq!(
        MockInterruptSource::classify_provenance(true, false, true),
        TakeoverCertainty::Uncertain
    );
    assert_eq!(
        MockInterruptSource::classify_provenance(true, true, true),
        TakeoverCertainty::Confirmed
    );
    assert_eq!(
        MockInterruptSource::classify_provenance(false, false, false),
        TakeoverCertainty::Missed
    );

    let source = MockInterruptSource::new();
    for certainty in [
        TakeoverCertainty::Confirmed,
        TakeoverCertainty::Uncertain,
        TakeoverCertainty::Missed,
    ] {
        let sample = RawInterruptSample {
            device_tag_present: true,
            verified_hardware_path: matches!(certainty, TakeoverCertainty::Confirmed),
            takeover_detected: !matches!(certainty, TakeoverCertainty::Missed),
            certainty,
            timestamp_us: 123_456,
        };
        assert!(source.should_revoke_generation(&sample));
    }
}

#[test]
fn stub_dxgi_source_fails_closed_and_forbids_display_grant() {
    let mut dxgi = StubDxgiSource::new_unavailable();
    assert!(!dxgi.is_available());
    assert!(matches!(
        dxgi.acquire_frame("win-1"),
        Err(PlatformError::BackendUnavailable(_))
    ));
    assert_eq!(
        dxgi.try_grant_display(),
        Err(PlatformError::DisplayGrantForbidden)
    );
}

#[test]
#[cfg(not(all(windows, feature = "win_fixture")))]
fn query_live_topology_unavailable_without_win_fixture() {
    assert!(matches!(
        query_live_topology(),
        Err(PlatformError::BackendUnavailable(_))
    ));
}

#[test]
#[cfg(all(windows, feature = "win_fixture"))]
fn query_live_topology_runs_read_only_with_win_fixture() {
    let res = query_live_topology();
    assert!(res.is_ok());
}

// --- Concurrent SeatActor, region bounds enforcement & durable NDJSON WAL ---

#[test]
fn seat_actor_serializes_concurrent_planners_and_tracks_queued() {
    use std::sync::{Arc, Barrier};
    use std::thread;

    let fixture = InMemoryFixture::with_four_4k_views("run-actor", 42);
    let obs = fixture.observe("view-0").unwrap();
    let actor = SeatActor::new(7);
    let handle = actor.handle();

    assert_eq!(handle.status().unwrap().seat_id, 7);
    handle
        .opt_in(base_scope("run-actor", 42, 10_000_000), 1_000)
        .unwrap();
    handle.record_observation(obs.clone()).unwrap();

    // 8 concurrent planners race to acquire the same seat on generation 0.
    // Exactly 1 must succeed and 7 must be rejected with SeatBusy.
    let n = 8usize;
    let barrier = Arc::new(Barrier::new(n));
    let mut threads = Vec::with_capacity(n);
    for i in 0..n {
        let h = handle.clone();
        let b = Arc::clone(&barrier);
        let obs_c = obs.clone();
        threads.push(thread::spawn(move || {
            let p = make_proposal(
                0,
                &format!("planner-{i}"),
                "view-0",
                &obs_c.scene_id,
                &obs_c.record_id,
                obs_c.revision,
                &format!("eff-actor-{i}"),
                GestureKind::Click,
                42,
                5_000_000,
            );
            b.wait();
            h.try_acquire(p, 1_100, 1)
        }));
    }

    let mut winners = 0usize;
    let mut busy = 0usize;
    for t in threads {
        match t.join().unwrap() {
            Ok(()) => winners += 1,
            Err(RejectReason::SeatBusy) => busy += 1,
            Err(other) => panic!("unexpected reject reason: {other:?}"),
        }
    }
    assert_eq!(winners, 1);
    assert_eq!(busy, n - 1);

    // Track queued planners accurately and confirm interrupt reports suppressed_queued.
    assert_eq!(handle.note_queued().unwrap(), 1);
    assert_eq!(handle.note_queued().unwrap(), 2);
    assert_eq!(handle.note_queued().unwrap(), 3);
    assert_eq!(handle.note_dequeued().unwrap(), 2);
    assert_eq!(handle.status().unwrap().queued_count, 2);

    let receipt = handle.interrupt(InterruptEvent::HumanTakeover).unwrap();
    assert_eq!(receipt.suppressed_queued, 2);
    assert_eq!(handle.status().unwrap().queued_count, 0);

    actor.shutdown();
}

#[test]
fn permitted_regions_bounds_enforced() {
    let fixture = InMemoryFixture::with_four_4k_views("run-bounds", 9);
    let obs = fixture.observe("view-0").unwrap();
    let mut arbiter = SeatArbiter::new(3);
    let mut scope = base_scope("run-bounds", 9, 10_000_000);
    scope.permitted_regions = vec![("view-0".to_string(), 100, 200, 300, 400)];
    arbiter.opt_in(scope, 1_000).unwrap();
    arbiter.record_observation(&obs);

    let p = make_proposal(
        arbiter.generation(),
        "agent-a",
        "view-0",
        &obs.scene_id,
        &obs.record_id,
        obs.revision,
        "eff-b1",
        GestureKind::Click,
        9,
        5_000_000,
    );

    // Out-of-bounds: left, top, right edge (exclusive), bottom edge (exclusive).
    assert_eq!(
        arbiter.try_acquire_in_region(&p, (99, 200), 1_100, 1),
        Err(RejectReason::OutOfScope)
    );
    assert_eq!(
        arbiter.try_acquire_in_region(&p, (100, 199), 1_100, 1),
        Err(RejectReason::OutOfScope)
    );
    assert_eq!(
        arbiter.try_acquire_in_region(&p, (400, 200), 1_100, 1),
        Err(RejectReason::OutOfScope)
    );
    assert_eq!(
        arbiter.try_acquire_in_region(&p, (100, 600), 1_100, 1),
        Err(RejectReason::OutOfScope)
    );

    // In-bounds: inclusive min corner and last valid pixel.
    assert_eq!(arbiter.try_acquire_in_region(&p, (100, 200), 1_100, 1), Ok(()));
    let key = ObjectKey {
        scene_id: obs.scene_id.clone(),
        record_id: obs.record_id.clone(),
    };
    arbiter.release_all("agent-a", &key);
    assert_eq!(arbiter.try_acquire_in_region(&p, (399, 599), 1_200, 2), Ok(()));

    // Zero-area permitted region is rejected even by try_acquire.
    let mut zero_arb = SeatArbiter::new(4);
    let mut zero_scope = base_scope("run-bounds", 9, 10_000_000);
    zero_scope.permitted_regions = vec![("view-0".to_string(), 0, 0, 0, 400)];
    zero_arb.opt_in(zero_scope, 1_000).unwrap();
    zero_arb.record_observation(&obs);
    assert_eq!(
        zero_arb.try_acquire(&p, 1_100, 1),
        Err(RejectReason::OutOfScope)
    );
}

#[test]
fn effect_journal_wal_replay_and_fail_closed() {
    use std::fs;
    use std::time::{SystemTime, UNIX_EPOCH};

    let nonce = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let base = std::env::temp_dir().join(format!("fractalpus_ghost_hands_wal_{nonce}"));
    let wal_path = base.join("effects.ndjson");

    // 1. Write records, drop journal, reopen WAL, verify full state replay.
    {
        let mut j = EffectJournal::open_wal(&wal_path).unwrap();
        let req1 = ApplyRequest {
            effect_id: "eff-wal-1".to_string(),
            grant_id: "grant-1".to_string(),
            seat_generation: 2,
            scene_id: "scene-1".to_string(),
            record_id: "rec-1".to_string(),
            expected_revision: 5,
            window_incarnation: 11,
            surface_id: "view-0".to_string(),
            agent_id: "agent-a".to_string(),
            gesture_kind: GestureKind::Click,
        };
        j.prepare(&req1).unwrap();
        j.mark_dispatched("eff-wal-1");
        j.mark_confirmed("eff-wal-1", 6);

        let req2 = ApplyRequest {
            effect_id: "eff-wal-2".to_string(),
            grant_id: "grant-2".to_string(),
            seat_generation: 2,
            scene_id: "scene-1".to_string(),
            record_id: "rec-2".to_string(),
            expected_revision: 7,
            window_incarnation: 11,
            surface_id: "view-0".to_string(),
            agent_id: "agent-b".to_string(),
            gesture_kind: GestureKind::DragStart,
        };
        j.prepare(&req2).unwrap();
        j.mark_rejected("eff-wal-2", RejectReason::StaleRevision);
    }

    let replayed = EffectJournal::open_wal(&wal_path).unwrap();
    let r1 = replayed.get("eff-wal-1").unwrap();
    assert_eq!(r1.state, EffectState::Confirmed);
    assert_eq!(r1.revision, 6);
    assert_eq!(r1.reject_reason, None);
    let r2 = replayed.get("eff-wal-2").unwrap();
    assert_eq!(r2.state, EffectState::Rejected);
    assert_eq!(r2.reject_reason, Some(RejectReason::StaleRevision));

    // 2. Truncated trailing line (no newline) -> TruncatedTail.
    let trunc_path = base.join("truncated.ndjson");
    fs::write(&trunc_path, "{\"effect_id\":\"eff-cut\"").unwrap();
    assert!(matches!(
        EffectJournal::open_wal(&trunc_path),
        Err(JournalWalError::TruncatedTail { line_number: 1 })
    ));

    // 3. Corrupt JSON line -> CorruptLine.
    let corrupt_path = base.join("corrupt.ndjson");
    fs::write(&corrupt_path, "not-json\n").unwrap();
    assert!(matches!(
        EffectJournal::open_wal(&corrupt_path),
        Err(JournalWalError::CorruptLine { line_number: 1, .. })
    ));

    // 4. Missing required field -> MissingField.
    let missing_path = base.join("missing.ndjson");
    fs::write(
        &missing_path,
        "{\"effect_id\":\"eff-m\",\"state\":\"Prepared\"}\n",
    )
    .unwrap();
    assert!(matches!(
        EffectJournal::open_wal(&missing_path),
        Err(JournalWalError::MissingField { line_number: 1, .. })
    ));

    let _ = fs::remove_dir_all(&base);
}

#[test]
fn wal_replay_dispatched_becomes_unknown_and_rejects_prepare() {
    use std::fs;
    use std::time::{SystemTime, UNIX_EPOCH};

    let nonce = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let base = std::env::temp_dir().join(format!("fractalpus_ghost_hands_wal_disp_{nonce}"));
    let wal_path = base.join("dispatched.ndjson");

    let req = ApplyRequest {
        effect_id: "eff-crash".to_string(),
        grant_id: "grant-crash".to_string(),
        seat_generation: 1,
        scene_id: "scene-1".to_string(),
        record_id: "rec-1".to_string(),
        expected_revision: 3,
        window_incarnation: 11,
        surface_id: "view-0".to_string(),
        agent_id: "agent-a".to_string(),
        gesture_kind: GestureKind::Click,
    };

    {
        let mut j = EffectJournal::open_wal(&wal_path).unwrap();
        j.prepare(&req).unwrap();
        j.mark_dispatched("eff-crash");
        // Drop without confirming or rejecting (simulates crash mid-dispatch).
    }

    let mut replayed = EffectJournal::open_wal(&wal_path).unwrap();
    let rec = replayed.get("eff-crash").unwrap();
    assert_eq!(rec.state, EffectState::Unknown);
    assert_eq!(
        replayed.prepare(&req),
        Err(RejectReason::BlockedUnknownEffect)
    );

    drop(replayed);
    let _ = fs::remove_dir_all(&base);
}

#[test]
fn wal_clones_share_state_and_reject_duplicate_open_wal() {
    use std::fs;
    use std::time::{SystemTime, UNIX_EPOCH};

    let nonce = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let base = std::env::temp_dir().join(format!("fractalpus_ghost_hands_wal_shared_{nonce}"));
    let wal_path = base.join("shared.ndjson");

    let mut j1 = EffectJournal::open_wal(&wal_path).unwrap();
    let mut j2 = j1.clone();

    // Independent open_wal on the same path fails closed while any clone is alive.
    assert!(matches!(
        EffectJournal::open_wal(&wal_path),
        Err(JournalWalError::AlreadyOpen { .. })
    ));

    let req = ApplyRequest {
        effect_id: "eff-shared".to_string(),
        grant_id: "grant-shared".to_string(),
        seat_generation: 0,
        scene_id: "scene-1".to_string(),
        record_id: "rec-1".to_string(),
        expected_revision: 1,
        window_incarnation: 1,
        surface_id: "view-0".to_string(),
        agent_id: "agent-a".to_string(),
        gesture_kind: GestureKind::Click,
    };

    // Transitions via j1 are immediately visible through j2.
    j1.prepare(&req).unwrap();
    assert_eq!(j2.get("eff-shared").unwrap().state, EffectState::Prepared);
    j2.mark_confirmed("eff-shared", 2);
    assert_eq!(j1.get("eff-shared").unwrap().state, EffectState::Confirmed);
    assert_eq!(
        j1.prepare(&req),
        Err(RejectReason::DuplicateConfirmedEffect)
    );

    // Dropping only one clone keeps the WAL registered as open.
    drop(j1);
    assert!(matches!(
        EffectJournal::open_wal(&wal_path),
        Err(JournalWalError::AlreadyOpen { .. })
    ));

    // Dropping the last clone releases the path so it can be reopened.
    drop(j2);
    let reopened = EffectJournal::open_wal(&wal_path).unwrap();
    assert_eq!(
        reopened.get("eff-shared").unwrap().state,
        EffectState::Confirmed
    );

    drop(reopened);
    let _ = fs::remove_dir_all(&base);
}

#[test]
fn wal_rejects_duplicate_json_fields() {
    use std::fs;
    use std::time::{SystemTime, UNIX_EPOCH};

    let nonce = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let base = std::env::temp_dir().join(format!("fractalpus_ghost_hands_wal_dup_{nonce}"));
    fs::create_dir_all(&base).unwrap();
    let dup_path = base.join("dup.ndjson");

    let line = "{\"effect_id\":\"eff-1\",\"state\":\"Confirmed\",\"state\":\"Rejected\",\"seat_generation\":0,\"scene_id\":\"s\",\"record_id\":\"r\",\"revision\":1,\"grant_id\":\"g\",\"agent_id\":\"a\",\"reject_reason\":null}\n";
    fs::write(&dup_path, line).unwrap();

    assert!(matches!(
        EffectJournal::open_wal(&dup_path),
        Err(JournalWalError::CorruptLine { line_number: 1, .. })
    ));

    let _ = fs::remove_dir_all(&base);
}

#[test]
fn seat_actor_epoch_bound_releases_do_not_clear_newer_acquisition() {
    let fixture = InMemoryFixture::with_four_4k_views("run-actor-epoch", 5);
    let obs = fixture.observe("view-0").unwrap();
    let key = ObjectKey {
        scene_id: obs.scene_id.clone(),
        record_id: obs.record_id.clone(),
    };

    let actor = SeatActor::new(9);
    let handle = actor.handle();
    handle
        .opt_in(base_scope("run-actor-epoch", 5, 10_000_000), 1_000)
        .unwrap();
    handle.record_observation(obs.clone()).unwrap();

    let p1 = make_proposal(
        0,
        "agent-a",
        "view-0",
        &obs.scene_id,
        &obs.record_id,
        obs.revision,
        "eff-ep-1",
        GestureKind::Click,
        5,
        5_000_000,
    );
    let epoch1 = handle.try_acquire_with_epoch(p1, 1_100, 1).unwrap();

    let p2 = make_proposal(
        0,
        "agent-a",
        "view-0",
        &obs.scene_id,
        &obs.record_id,
        obs.revision,
        "eff-ep-2",
        GestureKind::DragStart,
        5,
        5_000_000,
    );
    let epoch2 = handle
        .try_acquire_in_region_with_epoch(p2, (10, 10), 1_200, 2)
        .unwrap();
    assert_ne!(epoch1, epoch2);
    assert!(handle.status().unwrap().seat_held);
    assert_eq!(
        handle.status().unwrap().active_drag_owner.as_deref(),
        Some("agent-a")
    );

    // Delayed release using stale epoch1 must NOT clear epoch2's seat or drag.
    assert!(!handle.release_seat_for_wait_for_epoch("agent-a", &key, epoch1));
    handle.release_all_for_epoch("agent-a", &key, epoch1);
    let status = handle.status().unwrap();
    assert!(status.seat_held);
    assert_eq!(status.active_drag_owner.as_deref(), Some("agent-a"));

    // Release using current epoch2 succeeds and clears both seat and drag.
    assert!(handle.release_seat_for_wait_for_epoch("agent-a", &key, epoch2));
    assert!(!handle.status().unwrap().seat_held);
    handle.release_all_for_epoch("agent-a", &key, epoch2);
    let final_status = handle.status().unwrap();
    assert!(!final_status.seat_held);
    assert_eq!(final_status.active_drag_owner, None);

    actor.shutdown();
}

#[test]
fn seat_surface_ref_unification_conversions() {
    use fractalpus_ghost_hands::seat::{SurfaceId as SeatSurfaceId, SurfaceRef as SeatSurfaceRef};

    let sid = SeatSurfaceId::new(3, 0x1234);
    let sref: SeatSurfaceRef = sid.into();
    assert_eq!(sref.display_id, 3);
    assert_eq!(sref.hwnd, 0x1234);
    assert_eq!(sref.desktop_id, "");
    assert_eq!(sref.incarnation, 0);

    let round_trip: SeatSurfaceId = (&sref).into();
    assert_eq!(round_trip, sid);

    let full = fractalpus_ghost_hands::SurfaceRef::new("default", 3, 0x1234, 9);
    assert_eq!(SeatSurfaceId::from(full), sid);
}
