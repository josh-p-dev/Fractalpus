use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Barrier};
use std::thread;
use std::time::Instant;

use fractalpus_ghost_hands::seat::{MultiSurfaceArbiter, SurfaceId as SeatSurfaceId};
use fractalpus_ghost_hands::world_state::{
    ActionChannel, ActionChannelKind, ActionOutcome, ActionRequest, AtomicKillSwitch,
    ChannelRouter, DispatchError, ElementId, Rect, StaticAllowlist,
    SurfaceId as WorldSurfaceId, WorldState,
};

struct WindowMessageStubChannel {
    dispatches: Arc<AtomicUsize>,
}

impl ActionChannel for WindowMessageStubChannel {
    fn kind(&self) -> ActionChannelKind {
        ActionChannelKind::WindowMessage
    }

    fn is_available(&self) -> bool {
        true
    }

    fn execute(
        &self,
        req: &ActionRequest,
        world: &WorldState,
    ) -> Result<ActionOutcome, DispatchError> {
        self.dispatches.fetch_add(1, Ordering::Relaxed);
        Ok(ActionOutcome {
            channel: ActionChannelKind::WindowMessage,
            revision: world.revision(),
            detail: format!("window-msg {:?} {}", req.surface_id, req.kind),
        })
    }
}

fn run_surface_scale_round(surfaces: usize, ops_per_surface: usize) -> (usize, f64, f64) {
    let arbiter = Arc::new(MultiSurfaceArbiter::new());
    let dispatches = Arc::new(AtomicUsize::new(0));
    let ks = Arc::new(AtomicKillSwitch::new());
    ks.disarm();
    let allowed: Vec<WorldSurfaceId> = (1..=surfaces).map(|i| WorldSurfaceId(i as u64)).collect();
    let mut router = ChannelRouter::new(ks, Arc::new(StaticAllowlist::from_iter(allowed)));
    router.register(Box::new(WindowMessageStubChannel {
        dispatches: Arc::clone(&dispatches),
    }));
    let router = Arc::new(router);

    let barrier = Arc::new(Barrier::new(surfaces));
    let start = Instant::now();

    let handles: Vec<_> = (0..surfaces)
        .map(|i| {
            let arbiter = Arc::clone(&arbiter);
            let router = Arc::clone(&router);
            let barrier = Arc::clone(&barrier);

            thread::spawn(move || {
                let seat_surface = SeatSurfaceId::new(i as u32, 0x3000 + i as u64);
                let world_surface = WorldSurfaceId((i + 1) as u64);
                let element_id = ElementId((i + 1) as u64 * 1000);
                let mut local_world = WorldState::new(64);
                let mut last_rev = local_world.upsert_surface(
                    world_surface,
                    Rect {
                        x: (i as i32) * 160,
                        y: 0,
                        width: 160,
                        height: 160,
                    },
                    format!("e2e-surface-{i}"),
                    true,
                );

                barrier.wait();
                for step in 0..ops_per_surface {
                    arbiter.with_surface(seat_surface, |_seat| {
                        let rev = local_world.upsert_element(
                            element_id,
                            world_surface,
                            Rect {
                                x: (i as i32) * 160 + (step as i32 % 32),
                                y: 8,
                                width: 24,
                                height: 24,
                            },
                            "Control",
                            format!("op-{step}"),
                            true,
                        );
                        assert_eq!(rev, last_rev + 1);
                        last_rev = rev;

                        let req = ActionRequest {
                            surface_id: world_surface,
                            element_id: Some(element_id),
                            expected_revision: rev,
                            channel: ActionChannelKind::WindowMessage,
                            kind: "post-msg".to_string(),
                        };
                        let outcome = router
                            .dispatch(&req, &local_world)
                            .expect("disjoint multi-surface dispatch must succeed");
                        assert_eq!(outcome.revision, rev);
                    });
                }
            })
        })
        .collect();

    for h in handles {
        h.join().expect("surface worker panicked");
    }

    let total_ops = surfaces * ops_per_surface;
    let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
    let hz = total_ops as f64 / (elapsed_ms / 1000.0);

    assert_eq!(dispatches.load(Ordering::Relaxed), total_ops);
    assert_eq!(arbiter.disjoint_ops(), total_ops as u64);
    assert!(hz > 0.0);

    (total_ops, elapsed_ms, hz)
}

#[test]
fn e2e_multi_hwnd_surface_scaling() {
    const OPS_PER_SURFACE: usize = 250;
    for surfaces in [1usize, 2, 4, 8] {
        let (total_ops, elapsed_ms, hz) = run_surface_scale_round(surfaces, OPS_PER_SURFACE);
        println!(
            "rust_e2e_multi_hwnd surfaces={} ops={} elapsed_ms={:.2} hz={:.0} drops=0",
            surfaces, total_ops, elapsed_ms, hz
        );
    }
}
