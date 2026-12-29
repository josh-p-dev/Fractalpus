use std::sync::Arc;

use fractalpus_ghost_hands::platform::{
    encode_uia_action, parse_uia_action_kind, StaticElementAllowlist, UiaChannelAdapter,
    UiaPatternAction, UiaPatternKind,
};
use fractalpus_ghost_hands::world_state::{
    ActionChannel, ActionChannelKind, ActionRequest, AtomicKillSwitch, ChannelRouter,
    DispatchError, ElementId, StaticAllowlist, SurfaceId, WorldState,
};

#[test]
fn uia_kill_switch_fails_closed() {
    let kill = Arc::new(AtomicKillSwitch::new());
    let mut surfaces = StaticAllowlist::new();
    surfaces.allow(SurfaceId(0x100));
    let mut elements = StaticElementAllowlist::new();
    elements.allow(SurfaceId(0x100), ElementId(42));

    let adapter = UiaChannelAdapter::new_dry_run(kill, Arc::new(surfaces), Arc::new(elements));
    let res = adapter.dispatch_raw(SurfaceId(0x100), &UiaPatternAction::Invoke { element_id: 42 });
    assert_eq!(res, Err(DispatchError::KillSwitchEngaged));
    assert!(adapter.recorded_commands().is_empty());
}

#[test]
fn uia_surface_and_element_allowlists_enforced() {
    let kill = Arc::new(AtomicKillSwitch::new());
    kill.disarm();

    let mut surfaces = StaticAllowlist::new();
    surfaces.allow(SurfaceId(0x100));
    let mut elements = StaticElementAllowlist::new();
    elements.allow(SurfaceId(0x100), ElementId(7));

    let adapter = UiaChannelAdapter::new_dry_run(kill, Arc::new(surfaces), Arc::new(elements));

    let denied_surface =
        adapter.dispatch_raw(SurfaceId(0x200), &UiaPatternAction::Invoke { element_id: 7 });
    assert_eq!(
        denied_surface,
        Err(DispatchError::SurfaceNotAllowed(SurfaceId(0x200)))
    );

    let denied_element =
        adapter.dispatch_raw(SurfaceId(0x100), &UiaPatternAction::Invoke { element_id: 99 });
    assert!(matches!(denied_element, Err(DispatchError::ExecutionFailed(_))));
    assert!(adapter.recorded_commands().is_empty());
}

#[test]
fn uia_invoke_and_value_command_encoding() {
    let invoke = encode_uia_action(SurfaceId(0x55), &UiaPatternAction::Invoke { element_id: 11 });
    assert_eq!(invoke.pattern, UiaPatternKind::Invoke);
    assert_eq!(invoke.surface_id, 0x55);
    assert_eq!(invoke.element_id, 11);
    assert_eq!(invoke.value, None);

    let set_value = encode_uia_action(
        SurfaceId(0x55),
        &UiaPatternAction::SetValue {
            element_id: 12,
            value: "hello".to_string(),
        },
    );
    assert_eq!(set_value.pattern, UiaPatternKind::Value);
    assert_eq!(set_value.surface_id, 0x55);
    assert_eq!(set_value.element_id, 12);
    assert_eq!(set_value.value.as_deref(), Some("hello"));

    assert_eq!(
        parse_uia_action_kind("uia:invoke", Some(ElementId(11))),
        Ok(UiaPatternAction::Invoke { element_id: 11 })
    );
    assert_eq!(
        parse_uia_action_kind("invoke:15", None),
        Ok(UiaPatternAction::Invoke { element_id: 15 })
    );
    assert_eq!(
        parse_uia_action_kind("uia:value:world", Some(ElementId(12))),
        Ok(UiaPatternAction::SetValue {
            element_id: 12,
            value: "world".to_string(),
        })
    );
}

#[test]
fn uia_dry_run_dispatch_via_router() {
    let kill = Arc::new(AtomicKillSwitch::new());
    kill.disarm();

    let mut surfaces = StaticAllowlist::new();
    surfaces.allow(SurfaceId(0x42));
    let mut elements = StaticElementAllowlist::new();
    elements.allow(SurfaceId(0x42), ElementId(1));

    let adapter = UiaChannelAdapter::new_dry_run(
        kill.clone(),
        Arc::new(surfaces.clone()),
        Arc::new(elements),
    );
    assert_eq!(adapter.kind(), ActionChannelKind::SemanticUia);
    assert!(adapter.is_available());

    let mut router = ChannelRouter::new(kill, Arc::new(surfaces));
    router.register(Box::new(adapter));

    let world = WorldState::new(64);
    let req = ActionRequest {
        surface_id: SurfaceId(0x42),
        element_id: Some(ElementId(1)),
        expected_revision: world.revision(),
        channel: ActionChannelKind::SemanticUia,
        kind: "set_value:ok".to_string(),
    };
    let outcome = router.dispatch(&req, &world).expect("dry-run dispatch should succeed");
    assert_eq!(outcome.channel, ActionChannelKind::SemanticUia);
    assert_eq!(outcome.revision, world.revision());
    assert!(outcome.detail.contains("Value"));
}
