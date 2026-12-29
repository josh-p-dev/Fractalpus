use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Barrier};
use std::thread;
use std::time::Instant;

use fractalpus_ghost_hands::seat::{MultiSurfaceArbiter, ObjectKey, SurfaceId};

#[test]
fn disjoint_surfaces_execute_in_parallel() {
    const THREADS: usize = 4;
    let arbiter = Arc::new(MultiSurfaceArbiter::new());
    let barrier = Arc::new(Barrier::new(THREADS));
    let in_flight = Arc::new(AtomicUsize::new(0));
    let max_in_flight = Arc::new(AtomicUsize::new(0));

    let handles: Vec<_> = (0..THREADS)
        .map(|i| {
            let arbiter = Arc::clone(&arbiter);
            let barrier = Arc::clone(&barrier);
            let in_flight = Arc::clone(&in_flight);
            let max_in_flight = Arc::clone(&max_in_flight);
            thread::spawn(move || {
                let surface = SurfaceId::new(i as u32, 0x1000 + i as u64);
                arbiter.with_surface(surface, |seat| {
                    assert_eq!(seat.seat_id(), seat.seat_id());
                    let cur = in_flight.fetch_add(1, Ordering::SeqCst) + 1;
                    max_in_flight.fetch_max(cur, Ordering::SeqCst);
                    // All THREADS must reach this barrier simultaneously; if calls
                    // on disjoint surfaces were serialized, this would deadlock.
                    barrier.wait();
                    in_flight.fetch_sub(1, Ordering::SeqCst);
                });
            })
        })
        .collect();

    for h in handles {
        h.join().expect("disjoint surface thread panicked");
    }

    assert_eq!(arbiter.active_surface_count(), THREADS);
    assert_eq!(arbiter.disjoint_ops(), THREADS as u64);
    assert!(
        max_in_flight.load(Ordering::SeqCst) >= 2,
        "expected concurrent overlap on disjoint surfaces"
    );
}

#[test]
fn conflicting_object_writes_serialize_atomically() {
    const THREADS: usize = 8;
    const ITERS_PER_THREAD: usize = 250;

    let arbiter = Arc::new(MultiSurfaceArbiter::new());
    let surface = SurfaceId::new(0, 0xABCD);
    let key = ObjectKey {
        scene_id: "scene-1".to_string(),
        record_id: "btn-submit".to_string(),
    };

    let mut shared_value: usize = 0;
    let shared_ptr = (&mut shared_value as *mut usize) as usize;
    let in_critical = Arc::new(AtomicUsize::new(0));
    let max_in_critical = Arc::new(AtomicUsize::new(0));

    let handles: Vec<_> = (0..THREADS)
        .map(|_| {
            let arbiter = Arc::clone(&arbiter);
            let key = key.clone();
            let in_critical = Arc::clone(&in_critical);
            let max_in_critical = Arc::clone(&max_in_critical);
            thread::spawn(move || {
                for _ in 0..ITERS_PER_THREAD {
                    arbiter.execute_on_object(surface, &key, || {
                        let cur = in_critical.fetch_add(1, Ordering::SeqCst) + 1;
                        max_in_critical.fetch_max(cur, Ordering::SeqCst);
                        // Non-atomic read-modify-write protected strictly by per-object lock.
                        unsafe {
                            let ptr = shared_ptr as *mut usize;
                            let v = ptr.read();
                            ptr.write(v + 1);
                        }
                        in_critical.fetch_sub(1, Ordering::SeqCst);
                    });
                }
            })
        })
        .collect();

    for h in handles {
        h.join().expect("conflicting object thread panicked");
    }

    assert_eq!(max_in_critical.load(Ordering::SeqCst), 1);
    assert_eq!(shared_value, THREADS * ITERS_PER_THREAD);
    assert_eq!(arbiter.object_ops(), (THREADS * ITERS_PER_THREAD) as u64);
}

#[test]
fn multi_surface_stress_exceeds_1000_hz() {
    const THREADS: usize = 4;
    const OPS_PER_THREAD: usize = 2_000;
    const TOTAL_OPS: usize = THREADS * OPS_PER_THREAD;

    let arbiter = Arc::new(MultiSurfaceArbiter::new());
    let barrier = Arc::new(Barrier::new(THREADS));
    let start_instant = Arc::new(std::sync::Mutex::new(None::<Instant>));

    let handles: Vec<_> = (0..THREADS)
        .map(|t| {
            let arbiter = Arc::clone(&arbiter);
            let barrier = Arc::clone(&barrier);
            let start_instant = Arc::clone(&start_instant);
            thread::spawn(move || {
                let surface = SurfaceId::new((t % 2) as u32, 0x2000 + t as u64);
                let shared_key = ObjectKey {
                    scene_id: "stress-scene".to_string(),
                    record_id: format!("key-{}", t % 2),
                };

                barrier.wait();
                if t == 0 {
                    *start_instant.lock().unwrap() = Some(Instant::now());
                }
                barrier.wait();

                for i in 0..OPS_PER_THREAD {
                    if i % 2 == 0 {
                        arbiter.execute_with_arbiter(surface, |_seat| {});
                    } else {
                        arbiter.execute_on_object(surface, &shared_key, || {});
                    }
                }
            })
        })
        .collect();

    for h in handles {
        h.join().expect("stress thread panicked");
    }

    let elapsed = start_instant
        .lock()
        .unwrap()
        .expect("start instant set")
        .elapsed();
    let hz = TOTAL_OPS as f64 / elapsed.as_secs_f64();
    println!(
        "multi_surface_stress: total_ops={} elapsed={:?} throughput={:.2} Hz",
        TOTAL_OPS, elapsed, hz
    );
    assert!(
        hz >= 1000.0,
        "expected >= 1000.0 Hz throughput, got {:.2} Hz",
        hz
    );
    assert_eq!(arbiter.disjoint_ops() + arbiter.object_ops(), TOTAL_OPS as u64);
}
