use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Barrier, Mutex};
use std::thread;
use std::time::Instant;

use fractalpus_ghost_hands::seat::{MultiSurfaceArbiter, ObjectKey, SurfaceId as SeatSurfaceId};
use fractalpus_ghost_hands::world_state::{
    ActionChannel, ActionChannelKind, ActionOutcome, ActionRequest, AtomicKillSwitch,
    ChannelRouter, DispatchError, ElementId, Rect, StaticAllowlist,
    SurfaceId as WorldSurfaceId, WorldState,
};

struct CursorFreeStubChannel {
    kind: ActionChannelKind,
    dispatch_count: Arc<AtomicUsize>,
}

impl ActionChannel for CursorFreeStubChannel {
    fn kind(&self) -> ActionChannelKind {
        self.kind
    }

    fn is_available(&self) -> bool {
        true
    }

    fn execute(
        &self,
        req: &ActionRequest,
        world: &WorldState,
    ) -> Result<ActionOutcome, DispatchError> {
        self.dispatch_count.fetch_add(1, Ordering::Relaxed);
        Ok(ActionOutcome {
            channel: self.kind,
            revision: world.revision(),
            detail: format!("cursor-free {} on {:?}", req.kind, req.surface_id),
        })
    }
}

fn make_router(
    allowed_surfaces: impl IntoIterator<Item = WorldSurfaceId>,
    dispatch_count: Arc<AtomicUsize>,
) -> Arc<ChannelRouter> {
    let ks = Arc::new(AtomicKillSwitch::new());
    ks.disarm();
    let allow = Arc::new(StaticAllowlist::from_iter(allowed_surfaces));
    let mut router = ChannelRouter::new(ks, allow);
    router.register(Box::new(CursorFreeStubChannel {
        kind: ActionChannelKind::SemanticUia,
        dispatch_count: Arc::clone(&dispatch_count),
    }));
    router.register(Box::new(CursorFreeStubChannel {
        kind: ActionChannelKind::WindowMessage,
        dispatch_count,
    }));
    Arc::new(router)
}

#[test]
fn disjoint_surfaces_advance_in_parallel_without_cursor_fighting() {
    const SURFACES: usize = 4;
    const ACTIONS_PER_SURFACE: usize = 50;

    let arbiter = Arc::new(MultiSurfaceArbiter::new());
    let dispatch_count = Arc::new(AtomicUsize::new(0));
    let allowed: Vec<WorldSurfaceId> = (1..=SURFACES).map(|i| WorldSurfaceId(i as u64)).collect();
    let router = make_router(allowed, Arc::clone(&dispatch_count));

    let barrier = Arc::new(Barrier::new(SURFACES));
    let in_flight = Arc::new(AtomicUsize::new(0));
    let max_in_flight = Arc::new(AtomicUsize::new(0));

    let handles: Vec<_> = (0..SURFACES)
        .map(|i| {
            let arbiter = Arc::clone(&arbiter);
            let router = Arc::clone(&router);
            let barrier = Arc::clone(&barrier);
            let in_flight = Arc::clone(&in_flight);
            let max_in_flight = Arc::clone(&max_in_flight);

            thread::spawn(move || {
                let seat_surface = SeatSurfaceId::new(i as u32, 0x1000 + i as u64);
                let world_surface = WorldSurfaceId((i + 1) as u64);
                let element_id = ElementId((i + 1) as u64 * 100);
                let channel = if i % 2 == 0 {
                    ActionChannelKind::WindowMessage
                } else {
                    ActionChannelKind::SemanticUia
                };

                arbiter.with_surface(seat_surface, |seat| {
                    let _seat_id = seat.seat_id();
                    let cur = in_flight.fetch_add(1, Ordering::SeqCst) + 1;
                    max_in_flight.fetch_max(cur, Ordering::SeqCst);

                    // All SURFACES must reach this barrier simultaneously; if disjoint
                    // surfaces serialized on a shared cursor lock, this would deadlock.
                    barrier.wait();

                    let mut local_world = WorldState::new(64);
                    let s_gen = local_world.upsert_surface(
                        world_surface,
                        Rect {
                            x: (i as i32) * 128,
                            y: 0,
                            width: 128,
                            height: 128,
                        },
                        format!("window-{i}"),
                        true,
                    );
                    assert_eq!(s_gen, 1);

                    let mut last_rev = s_gen;
                    for step in 0..ACTIONS_PER_SURFACE {
                        let rev = local_world.upsert_element(
                            element_id,
                            world_surface,
                            Rect {
                                x: (i as i32) * 128 + (step as i32 % 16),
                                y: 8,
                                width: 24,
                                height: 24,
                            },
                            "Button",
                            format!("step-{step}"),
                            true,
                        );
                        assert_eq!(rev, last_rev + 1);
                        last_rev = rev;

                        let req = ActionRequest {
                            surface_id: world_surface,
                            element_id: Some(element_id),
                            expected_revision: rev,
                            channel,
                            kind: format!("invoke-{step}"),
                        };
                        let outcome = router
                            .dispatch(&req, &local_world)
                            .expect("cursor-free dispatch on allowed surface must succeed");
                        assert_eq!(outcome.revision, rev);
                        assert_eq!(outcome.channel, channel);
                    }

                    assert_eq!(local_world.revision(), 1 + ACTIONS_PER_SURFACE as u64);
                    assert_eq!(
                        local_world.element(element_id).unwrap().generation,
                        1 + ACTIONS_PER_SURFACE as u64
                    );

                    in_flight.fetch_sub(1, Ordering::SeqCst);
                });
            })
        })
        .collect();

    for h in handles {
        h.join().expect("disjoint surface worker panicked");
    }

    assert_eq!(arbiter.active_surface_count(), SURFACES);
    assert_eq!(arbiter.disjoint_ops(), SURFACES as u64);
    assert_eq!(
        dispatch_count.load(Ordering::Relaxed),
        SURFACES * ACTIONS_PER_SURFACE
    );
    assert!(
        max_in_flight.load(Ordering::SeqCst) >= 2,
        "expected concurrent overlap across disjoint surfaces, got max_in_flight={}",
        max_in_flight.load(Ordering::SeqCst)
    );
}

#[test]
fn same_surface_conflicting_writes_serialize_with_monotonic_generation() {
    const WORKERS: usize = 6;
    const WRITES_PER_WORKER: usize = 100;
    const TOTAL_WRITES: usize = WORKERS * WRITES_PER_WORKER;

    let seat_surface = SeatSurfaceId::new(0, 0xCAFE);
    let world_surface = WorldSurfaceId(42);
    let shared_key = ObjectKey {
        scene_id: "dogfood-scene".to_string(),
        record_id: "shared-editor".to_string(),
    };

    let arbiter = Arc::new(MultiSurfaceArbiter::new());
    let dispatch_count = Arc::new(AtomicUsize::new(0));
    let router = make_router([world_surface], Arc::clone(&dispatch_count));

    let mut initial_world = WorldState::new(64);
    let init_gen = initial_world.upsert_surface(
        world_surface,
        Rect {
            x: 0,
            y: 0,
            width: 800,
            height: 600,
        },
        "Shared Surface",
        true,
    );
    assert_eq!(init_gen, 1);

    let world = Arc::new(Mutex::new(initial_world));
    let observed_generations = Arc::new(Mutex::new(Vec::with_capacity(TOTAL_WRITES)));
    let in_critical = Arc::new(AtomicUsize::new(0));
    let max_in_critical = Arc::new(AtomicUsize::new(0));
    let barrier = Arc::new(Barrier::new(WORKERS));

    let handles: Vec<_> = (0..WORKERS)
        .map(|w| {
            let arbiter = Arc::clone(&arbiter);
            let router = Arc::clone(&router);
            let world = Arc::clone(&world);
            let observed_generations = Arc::clone(&observed_generations);
            let shared_key = shared_key.clone();
            let in_critical = Arc::clone(&in_critical);
            let max_in_critical = Arc::clone(&max_in_critical);
            let barrier = Arc::clone(&barrier);

            thread::spawn(move || {
                barrier.wait();
                for iter in 0..WRITES_PER_WORKER {
                    arbiter.execute_on_object(seat_surface, &shared_key, || {
                        let cur = in_critical.fetch_add(1, Ordering::SeqCst) + 1;
                        max_in_critical.fetch_max(cur, Ordering::SeqCst);

                        let mut guard = world.lock().expect("world mutex poisoned");
                        let prev_rev = guard.revision();
                        let new_gen = guard.upsert_surface(
                            world_surface,
                            Rect {
                                x: 0,
                                y: 0,
                                width: 800,
                                height: 600,
                            },
                            format!("worker-{w}-iter-{iter}"),
                            true,
                        );
                        assert_eq!(new_gen, prev_rev + 1);
                        assert_eq!(guard.surface(world_surface).unwrap().generation, new_gen);

                        // Stale generation must be rejected deterministically.
                        let stale_req = ActionRequest {
                            surface_id: world_surface,
                            element_id: None,
                            expected_revision: prev_rev,
                            channel: ActionChannelKind::WindowMessage,
                            kind: "stale-write".to_string(),
                        };
                        assert_eq!(
                            router.dispatch(&stale_req, &guard),
                            Err(DispatchError::StaleRevision {
                                expected: prev_rev,
                                actual: new_gen,
                            })
                        );

                        // Fresh generation must succeed.
                        let fresh_req = ActionRequest {
                            expected_revision: new_gen,
                            kind: format!("write-{w}-{iter}"),
                            ..stale_req
                        };
                        let outcome = router
                            .dispatch(&fresh_req, &guard)
                            .expect("fresh generation dispatch must succeed");
                        assert_eq!(outcome.revision, new_gen);

                        observed_generations.lock().unwrap().push(new_gen);
                        in_critical.fetch_sub(1, Ordering::SeqCst);
                    });
                }
            })
        })
        .collect();

    for h in handles {
        h.join().expect("contending surface worker panicked");
    }

    assert_eq!(max_in_critical.load(Ordering::SeqCst), 1);
    assert_eq!(arbiter.object_ops(), TOTAL_WRITES as u64);
    assert_eq!(dispatch_count.load(Ordering::Relaxed), TOTAL_WRITES);

    let final_world = world.lock().unwrap();
    assert_eq!(final_world.revision(), 1 + TOTAL_WRITES as u64);

    let gens = observed_generations.lock().unwrap();
    assert_eq!(gens.len(), TOTAL_WRITES);
    let expected: Vec<u64> = (2..=(1 + TOTAL_WRITES as u64)).collect();
    assert_eq!(
        *gens, expected,
        "generations must advance strictly monotonically with zero gaps or duplicates"
    );
}

#[test]
fn multi_surface_cursor_free_throughput_measurement() {
    const SURFACES: usize = 4;
    const WORKERS: usize = 4;
    const ACTIONS_PER_WORKER: usize = 500;
    const TOTAL_ACTIONS: usize = WORKERS * ACTIONS_PER_WORKER;

    let arbiter = Arc::new(MultiSurfaceArbiter::new());
    let dispatch_count = Arc::new(AtomicUsize::new(0));
    let allowed: Vec<WorldSurfaceId> = (1..=SURFACES).map(|i| WorldSurfaceId(i as u64)).collect();
    let router = make_router(allowed, Arc::clone(&dispatch_count));

    let barrier = Arc::new(Barrier::new(WORKERS));
    let start_instant = Arc::new(Mutex::new(None::<Instant>));

    let handles: Vec<_> = (0..WORKERS)
        .map(|w| {
            let arbiter = Arc::clone(&arbiter);
            let router = Arc::clone(&router);
            let barrier = Arc::clone(&barrier);
            let start_instant = Arc::clone(&start_instant);

            thread::spawn(move || {
                let seat_surface = SeatSurfaceId::new(w as u32, 0x2000 + w as u64);
                let world_surface = WorldSurfaceId((w % SURFACES + 1) as u64);
                let element_id = ElementId((w + 1) as u64 * 1000);
                let mut local_world = WorldState::new(64);
                local_world.upsert_surface(
                    world_surface,
                    Rect {
                        x: (w as i32) * 200,
                        y: 0,
                        width: 200,
                        height: 200,
                    },
                    format!("bench-{w}"),
                    true,
                );

                barrier.wait();
                if w == 0 {
                    *start_instant.lock().unwrap() = Some(Instant::now());
                }
                barrier.wait();

                for i in 0..ACTIONS_PER_WORKER {
                    arbiter.with_surface(seat_surface, |_seat| {
                        let rev = local_world.upsert_element(
                            element_id,
                            world_surface,
                            Rect {
                                x: (w as i32) * 200 + (i as i32 % 32),
                                y: 16,
                                width: 32,
                                height: 32,
                            },
                            "Control",
                            format!("op-{i}"),
                            true,
                        );
                        let req = ActionRequest {
                            surface_id: world_surface,
                            element_id: Some(element_id),
                            expected_revision: rev,
                            channel: ActionChannelKind::WindowMessage,
                            kind: "post-msg".to_string(),
                        };
                        let outcome = router
                            .dispatch(&req, &local_world)
                            .expect("throughput dispatch must succeed");
                        assert_eq!(outcome.revision, rev);
                    });
                }
            })
        })
        .collect();

    for h in handles {
        h.join().expect("throughput worker panicked");
    }

    let elapsed = start_instant
        .lock()
        .unwrap()
        .expect("start instant must be recorded")
        .elapsed();
    let elapsed_secs = elapsed.as_secs_f64();
    let hz = TOTAL_ACTIONS as f64 / elapsed_secs;

    println!(
        "multi_window_dogfood_throughput: surfaces={} workers={} total_actions={} elapsed={:?} throughput={:.2} Hz",
        SURFACES, WORKERS, TOTAL_ACTIONS, elapsed, hz
    );

    assert_eq!(dispatch_count.load(Ordering::Relaxed), TOTAL_ACTIONS);
    assert_eq!(arbiter.disjoint_ops(), TOTAL_ACTIONS as u64);
    assert!(hz > 0.0, "expected positive measured throughput");
}
