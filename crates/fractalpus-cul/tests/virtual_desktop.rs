use std::sync::{Arc, Barrier};
use std::thread;

use fractalpus_cul::world_state::{
    DesktopId, IsolatedSurface, MultiSurfaceRegistry, ScreenBounds, SurfaceError,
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
