use std::sync::Arc;

use fractalpus_ghost_hands::world_state::{
    ActionChannel, ActionChannelKind, ActionOutcome, ActionRequest, AtomicKillSwitch,
    ChannelRouter, DispatchError, ElementId, KillSwitch, Rect, StaticAllowlist, SurfaceId,
    TileCoord, WorldState,
};

struct StubChannel {
    kind: ActionChannelKind,
    available: bool,
}

impl ActionChannel for StubChannel {
    fn kind(&self) -> ActionChannelKind {
        self.kind
    }

    fn is_available(&self) -> bool {
        self.available
    }

    fn execute(
        &self,
        req: &ActionRequest,
        world: &WorldState,
    ) -> Result<ActionOutcome, DispatchError> {
        Ok(ActionOutcome {
            channel: self.kind,
            revision: world.revision(),
            detail: format!("executed {} on {:?}", req.kind, req.surface_id),
        })
    }
}

#[test]
fn monotonic_revision_and_generation_stamping() {
    let mut world = WorldState::new(64);
    assert_eq!(world.revision(), 0);
    assert!(!world.is_stale(0));
    assert!(world.is_stale(1));

    let s1 = SurfaceId(1);
    let e1 = ElementId(10);
    let g1 = world.upsert_surface(
        s1,
        Rect {
            x: 0,
            y: 0,
            width: 64,
            height: 64,
        },
        "Main",
        true,
    );
    assert_eq!(g1, 1);
    assert_eq!(world.revision(), 1);
    assert_eq!(world.surface(s1).unwrap().generation, 1);

    let g2 = world.upsert_element(
        e1,
        s1,
        Rect {
            x: 10,
            y: 10,
            width: 20,
            height: 20,
        },
        "Button",
        "OK",
        true,
    );
    assert_eq!(g2, 2);
    assert_eq!(world.revision(), 2);
    assert_eq!(world.element(e1).unwrap().generation, 2);

    let g3 = world.upsert_surface(
        s1,
        Rect {
            x: 128,
            y: 0,
            width: 64,
            height: 64,
        },
        "Main Moved",
        true,
    );
    assert_eq!(g3, 3);
    assert_eq!(world.revision(), 3);
    assert_eq!(world.surface(s1).unwrap().generation, 3);

    assert!(world.remove_surface(s1).is_some());
    assert_eq!(world.revision(), 4);
    assert!(world.surface(s1).is_none());
    assert!(world.element(e1).is_none());
}

#[test]
fn dirty_tiles_on_insert_move_remove_and_drain() {
    let mut world = WorldState::new(64);
    let s1 = SurfaceId(1);

    world.upsert_surface(
        s1,
        Rect {
            x: 0,
            y: 0,
            width: 64,
            height: 64,
        },
        "Win",
        true,
    );
    assert!(world.dirty_tiles().contains(&TileCoord { tx: 0, ty: 0 }));
    assert_eq!(world.dirty_tiles().len(), 1);
    let drained = world.drain_dirty_tiles();
    assert_eq!(drained.len(), 1);
    assert!(world.dirty_tiles().is_empty());

    // Move: both old (0,0) and new (2,1) bounds must be dirty.
    world.upsert_surface(
        s1,
        Rect {
            x: 128,
            y: 64,
            width: 64,
            height: 64,
        },
        "Win",
        true,
    );
    let dirty = world.drain_dirty_tiles();
    assert!(dirty.contains(&TileCoord { tx: 0, ty: 0 }));
    assert!(dirty.contains(&TileCoord { tx: 2, ty: 1 }));
    assert_eq!(dirty.len(), 2);

    // Negative coordinates use Euclidean division.
    world.mark_dirty_rect(Rect {
        x: -1,
        y: -1,
        width: 1,
        height: 1,
    });
    assert!(world.dirty_tiles().contains(&TileCoord { tx: -1, ty: -1 }));
    world.drain_dirty_tiles();

    // Remove marks old bounds dirty.
    world.remove_surface(s1);
    assert!(world.dirty_tiles().contains(&TileCoord { tx: 2, ty: 1 }));
}

#[test]
fn kill_switch_is_fail_closed() {
    let mut world = WorldState::new(64);
    let s1 = SurfaceId(7);
    world.upsert_surface(
        s1,
        Rect {
            x: 0,
            y: 0,
            width: 32,
            height: 32,
        },
        "App",
        true,
    );

    let ks = Arc::new(AtomicKillSwitch::default());
    assert!(ks.is_engaged());

    let allow = Arc::new(StaticAllowlist::from_iter([s1]));
    let mut router = ChannelRouter::new(ks.clone(), allow);
    router.register(Box::new(StubChannel {
        kind: ActionChannelKind::SemanticUia,
        available: true,
    }));

    let req = ActionRequest {
        surface_id: s1,
        element_id: None,
        expected_revision: world.revision(),
        channel: ActionChannelKind::SemanticUia,
        kind: "invoke".to_string(),
    };

    // Engaged by default.
    assert_eq!(router.dispatch(&req, &world), Err(DispatchError::KillSwitchEngaged));

    // Works when disarmed.
    ks.disarm();
    assert!(router.dispatch(&req, &world).is_ok());

    // Rejects again when re-engaged.
    ks.engage();
    assert_eq!(router.dispatch(&req, &world), Err(DispatchError::KillSwitchEngaged));
}

#[test]
fn allowlist_stale_revision_and_channel_availability_and_gate_order() {
    let mut world = WorldState::new(64);
    let allowed_surface = SurfaceId(1);
    let denied_surface = SurfaceId(2);
    world.upsert_surface(
        allowed_surface,
        Rect {
            x: 0,
            y: 0,
            width: 64,
            height: 64,
        },
        "Allowed",
        true,
    );

    let ks = Arc::new(AtomicKillSwitch::new());
    let empty_allowlist = Arc::new(StaticAllowlist::new());
    let router_empty = ChannelRouter::new(ks.clone(), empty_allowlist);

    let req_denied = ActionRequest {
        surface_id: denied_surface,
        element_id: None,
        expected_revision: 999,
        channel: ActionChannelKind::SendInputFallback,
        kind: "click".to_string(),
    };

    // Gate 1 before Gate 2/3/4: kill-switch wins.
    assert_eq!(
        router_empty.dispatch(&req_denied, &world),
        Err(DispatchError::KillSwitchEngaged)
    );

    // Gate 2 before Gate 3/4: empty deny-all allowlist rejects.
    ks.disarm();
    assert_eq!(
        router_empty.dispatch(&req_denied, &world),
        Err(DispatchError::SurfaceNotAllowed(denied_surface))
    );

    let allow = Arc::new(StaticAllowlist::from_iter([allowed_surface]));
    let mut router = ChannelRouter::new(ks, allow);
    router.register(Box::new(StubChannel {
        kind: ActionChannelKind::WindowMessage,
        available: false,
    }));

    // Gate 3 before Gate 4: stale revision wins over unavailable channel.
    let req_stale = ActionRequest {
        surface_id: allowed_surface,
        element_id: None,
        expected_revision: 0,
        channel: ActionChannelKind::WindowMessage,
        kind: "post".to_string(),
    };
    assert_eq!(
        router.dispatch(&req_stale, &world),
        Err(DispatchError::StaleRevision {
            expected: 0,
            actual: 1,
        })
    );

    // Gate 4: unavailable registered channel.
    let req_unavail = ActionRequest {
        expected_revision: world.revision(),
        ..req_stale
    };
    assert_eq!(
        router.dispatch(&req_unavail, &world),
        Err(DispatchError::ChannelUnavailable(
            ActionChannelKind::WindowMessage
        ))
    );

    // Gate 4: missing channel.
    let req_missing = ActionRequest {
        channel: ActionChannelKind::VirtualDesktop,
        ..req_unavail
    };
    assert_eq!(
        router.dispatch(&req_missing, &world),
        Err(DispatchError::ChannelUnavailable(
            ActionChannelKind::VirtualDesktop
        ))
    );
}

#[test]
fn surface_ref_unification_conversions_and_reexports() {
    use fractalpus_ghost_hands::{RouteRequest, SurfaceRef as RootSurfaceRef};
    use fractalpus_ghost_hands::world_state::SurfaceRef as WsSurfaceRef;

    let sr = RootSurfaceRef::new("desk-1", 2, 0xABCD, 7);
    let ws_sr: WsSurfaceRef = sr.clone();
    assert_eq!(ws_sr.desktop_id, "desk-1");
    assert_eq!(ws_sr.display_id, 2);
    assert_eq!(ws_sr.hwnd, 0xABCD);
    assert_eq!(ws_sr.incarnation, 7);

    // world_state::SurfaceId <-> SurfaceRef
    let sid = SurfaceId::from(&sr);
    assert_eq!(sid, SurfaceId(0xABCD));
    assert_eq!(WsSurfaceRef::from(sid), WsSurfaceRef::from_hwnd(0xABCD));

    // ActionRequest::surface_ref()
    let areq = ActionRequest {
        surface_id: sid,
        element_id: None,
        expected_revision: 0,
        channel: ActionChannelKind::SemanticUia,
        kind: "invoke".into(),
    };
    assert_eq!(areq.surface_ref(), WsSurfaceRef::from_hwnd(0xABCD));

    // RouteRequest::from_surface_ref / surface_ref()
    let rreq = RouteRequest::from_surface_ref(&sr, "click");
    assert_eq!(rreq.surface_id, 0xABCD);
    assert_eq!(rreq.surface_ref(), WsSurfaceRef::from_hwnd(0xABCD));
}
