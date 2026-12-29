use std::sync::{Arc, Barrier};
use std::thread;

use fractalpus_ghost_hands::world_state::{
    DesktopId, IsolatedSurface, MultiSurfaceRegistry, PlacementPolicy, ScreenBounds, SurfaceError,
    VirtualDesktopProbe, WS_EX_NOACTIVATE,
};

#[test]
fn descriptor_validation_bounds_and_isolation() {
    let d1 = DesktopId::new("desktop-1");
    let d2 = DesktopId::new("desktop-2");
    let b1 = ScreenBounds::new(0, 0, 1280, 720);
    let b2 = ScreenBounds::new(640, 360, 1280, 720);
    let b3 = ScreenBounds::new(1280, 0, 640, 720);

    assert!(b1.is_valid());
    assert_eq!(b1.area(), 1280 * 720);
    assert!(b1.contains_point(0, 0));
    assert!(b1.contains_point(1279, 719));
    assert!(!b1.contains_point(1280, 720));
    assert!(b1.overlaps(&b2));
    assert!(!b1.overlaps(&b3));

    assert_eq!(
        IsolatedSurface::new(d1.clone(), "win-a", ScreenBounds::new(0, 0, 0, 100)),
        Err(SurfaceError::InvalidBounds(ScreenBounds::new(0, 0, 0, 100)))
    );
    assert_eq!(
        IsolatedSurface::new(DesktopId::new("   "), "win-a", b1),
        Err(SurfaceError::EmptyIdentifier("desktop_id"))
    );
    assert_eq!(
        IsolatedSurface::new(d1.clone(), "", b1),
        Err(SurfaceError::EmptyIdentifier("surface_id"))
    );

    let s1 = IsolatedSurface::new(d1.clone(), "win-a", b1)
        .unwrap()
        .with_owner("agent-1")
        .unwrap();
    let s2 = IsolatedSurface::new(d1.clone(), "win-b", b2).unwrap();
    let s3 = IsolatedSurface::new(d2, "win-a", b1).unwrap();

    assert!(s1.overlaps_on_same_desktop(&s2));
    assert!(!s1.overlaps_on_same_desktop(&s3));
    assert_eq!(s1.owner.as_deref(), Some("agent-1"));
}

#[test]
fn register_lookup_conflict_and_cross_desktop_isolation() {
    let registry = MultiSurfaceRegistry::new();
    let d1 = DesktopId::from("desktop-1");
    let d2 = DesktopId::from("desktop-2");

    assert!(registry.is_empty().unwrap());
    registry.register(d1.clone(), "surf-1", "agent-a").unwrap();
    // Idempotent re-register by same owner.
    registry.register(d1.clone(), "surf-1", "agent-a").unwrap();
    // Same surface_id on a different desktop is isolated.
    registry.register(d2.clone(), "surf-1", "agent-b").unwrap();

    assert_eq!(registry.len().unwrap(), 2);
    assert_eq!(
        registry.lookup(&d1, "surf-1").unwrap().as_deref(),
        Some("agent-a")
    );
    assert_eq!(
        registry.lookup(&d2, "surf-1").unwrap().as_deref(),
        Some("agent-b")
    );
    assert_eq!(
        registry.conflict(&d1, "surf-1", "agent-a").unwrap(),
        None
    );
    assert_eq!(
        registry.conflict(&d1, "surf-1", "agent-b").unwrap().as_deref(),
        Some("agent-a")
    );
    assert_eq!(
        registry.register(d1.clone(), "surf-1", "agent-b"),
        Err(SurfaceError::Conflict {
            desktop_id: d1.clone(),
            surface_id: "surf-1".to_string(),
            existing_owner: "agent-a".to_string(),
            requested_owner: "agent-b".to_string(),
        })
    );
    assert_eq!(
        registry.list_by_desktop(&d1).unwrap(),
        vec![("surf-1".to_string(), "agent-a".to_string())]
    );
}

#[test]
fn release_and_reregister_flow() {
    let registry = MultiSurfaceRegistry::new();
    let d1 = DesktopId::from("desktop-1");

    assert_eq!(
        registry.release(&d1, "missing", "agent-a"),
        Err(SurfaceError::NotFound {
            desktop_id: d1.clone(),
            surface_id: "missing".to_string(),
        })
    );

    registry.register(d1.clone(), "surf-1", "agent-a").unwrap();
    assert_eq!(
        registry.release(&d1, "surf-1", "agent-b"),
        Err(SurfaceError::NotOwner {
            desktop_id: d1.clone(),
            surface_id: "surf-1".to_string(),
            existing_owner: "agent-a".to_string(),
            requested_owner: "agent-b".to_string(),
        })
    );

    registry.release(&d1, "surf-1", "agent-a").unwrap();
    assert_eq!(registry.lookup(&d1, "surf-1").unwrap(), None);
    assert!(registry.is_empty().unwrap());

    registry.register(d1.clone(), "surf-1", "agent-b").unwrap();
    assert_eq!(
        registry.lookup(&d1, "surf-1").unwrap().as_deref(),
        Some("agent-b")
    );
}

#[test]
fn concurrent_registration_allows_exactly_one_owner() {
    let registry = MultiSurfaceRegistry::new();
    let desktop = DesktopId::from("desktop-shared");
    let threads = 8;
    let barrier = Arc::new(Barrier::new(threads));

    let mut handles = Vec::with_capacity(threads);
    for idx in 0..threads {
        let reg = registry.clone();
        let d = desktop.clone();
        let b = Arc::clone(&barrier);
        let owner = format!("agent-{idx}");
        handles.push(thread::spawn(move || {
            b.wait();
            (owner.clone(), reg.register(d, "contested", owner))
        }));
    }

    let mut winners = Vec::new();
    let mut conflicts = 0;
    for handle in handles {
        let (owner, result) = handle.join().unwrap();
        match result {
            Ok(()) => winners.push(owner),
            Err(SurfaceError::Conflict { .. }) => conflicts += 1,
            Err(other) => panic!("unexpected error: {other}"),
        }
    }

    assert_eq!(winners.len(), 1);
    assert_eq!(conflicts, threads - 1);
    assert_eq!(
        registry.lookup(&desktop, "contested").unwrap(),
        Some(winners[0].clone())
    );
}

#[test]
fn no_activate_placement_preserves_active_desktop_and_policy() {
    let active = DesktopId::from("user-desktop");
    let worker_desktop = DesktopId::from("agent-desktop-1");
    let registry = MultiSurfaceRegistry::new();
    let probe = VirtualDesktopProbe::new(active.clone(), registry.clone());

    let surface =
        IsolatedSurface::new(worker_desktop.clone(), "win-1", ScreenBounds::new(0, 0, 800, 600))
            .unwrap();
    let result = probe.place_no_activate(surface, "agent-a").unwrap();

    assert_eq!(probe.active_desktop(), &active);
    assert!(result.active_desktop_unchanged);
    assert!(!result.focus_stolen);
    assert_eq!(result.policy, PlacementPolicy::no_activate());
    assert_eq!(result.policy.ex_style_flags, WS_EX_NOACTIVATE);
    assert!(result.policy.is_non_disruptive());
    assert_eq!(result.surface.owner.as_deref(), Some("agent-a"));
    assert_eq!(
        registry.lookup(&worker_desktop, "win-1").unwrap().as_deref(),
        Some("agent-a")
    );
}

#[test]
fn multi_agent_placement_isolation_and_conflict_rejection() {
    let active = DesktopId::from("user-desktop");
    let d1 = DesktopId::from("agent-desktop-1");
    let d2 = DesktopId::from("agent-desktop-2");
    let probe = VirtualDesktopProbe::new(active.clone(), MultiSurfaceRegistry::new());
    let bounds = ScreenBounds::new(0, 0, 1024, 768);

    let s1 = IsolatedSurface::new(d1.clone(), "surf-1", bounds).unwrap();
    let s2 = IsolatedSurface::new(d2.clone(), "surf-1", bounds).unwrap();
    let s1_conflict = IsolatedSurface::new(d1.clone(), "surf-1", bounds).unwrap();

    probe.place_no_activate(s1, "agent-a").unwrap();
    // Same surface_id on a different virtual desktop succeeds cleanly.
    probe.place_no_activate(s2, "agent-b").unwrap();

    // Second agent targeting an occupied (desktop_id, surface_id) is rejected.
    assert_eq!(
        probe.place_no_activate(s1_conflict, "agent-b"),
        Err(SurfaceError::Conflict {
            desktop_id: d1.clone(),
            surface_id: "surf-1".to_string(),
            existing_owner: "agent-a".to_string(),
            requested_owner: "agent-b".to_string(),
        })
    );
    assert_eq!(probe.active_desktop(), &active);
    assert_eq!(probe.registry().len().unwrap(), 2);
}

#[test]
fn teardown_owner_and_guard_release_without_cross_agent_interference() {
    let active = DesktopId::from("user-desktop");
    let d1 = DesktopId::from("agent-desktop-1");
    let d2 = DesktopId::from("agent-desktop-2");
    let probe = VirtualDesktopProbe::new(active, MultiSurfaceRegistry::new());
    let bounds = ScreenBounds::new(0, 0, 640, 480);

    probe
        .place_no_activate(
            IsolatedSurface::new(d1.clone(), "a-1", bounds).unwrap(),
            "agent-a",
        )
        .unwrap();
    probe
        .place_no_activate(
            IsolatedSurface::new(d1.clone(), "a-2", bounds).unwrap(),
            "agent-a",
        )
        .unwrap();
    probe
        .place_no_activate(
            IsolatedSurface::new(d1.clone(), "b-1", bounds).unwrap(),
            "agent-b",
        )
        .unwrap();
    probe
        .place_no_activate(
            IsolatedSurface::new(d2.clone(), "a-other", bounds).unwrap(),
            "agent-a",
        )
        .unwrap();

    let released = probe.teardown_owner(&d1, "agent-a").unwrap();
    assert_eq!(released, vec!["a-1".to_string(), "a-2".to_string()]);
    assert_eq!(probe.registry().lookup(&d1, "a-1").unwrap(), None);
    assert_eq!(probe.registry().lookup(&d1, "a-2").unwrap(), None);
    assert_eq!(
        probe.registry().lookup(&d1, "b-1").unwrap().as_deref(),
        Some("agent-b")
    );
    assert_eq!(
        probe.registry().lookup(&d2, "a-other").unwrap().as_deref(),
        Some("agent-a")
    );

    // RAII guard releases automatically on drop.
    {
        let (_res, _guard) = probe
            .place_no_activate_guard(
                IsolatedSurface::new(d1.clone(), "guarded", bounds).unwrap(),
                "agent-c",
            )
            .unwrap();
        assert_eq!(
            probe.registry().lookup(&d1, "guarded").unwrap().as_deref(),
            Some("agent-c")
        );
    }
    assert_eq!(probe.registry().lookup(&d1, "guarded").unwrap(), None);
}
