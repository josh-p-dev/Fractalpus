use std::sync::Arc;

use fractalpus_ghost_hands::platform::window_message::{
    encode_action, pack_client_coords, pack_key_lparam, parse_action_kind, WindowMessageAction,
    WindowMessageAdapter, MK_LBUTTON, WM_KEYDOWN, WM_KEYUP, WM_LBUTTONDOWN, WM_LBUTTONUP,
};
use fractalpus_ghost_hands::world_state::{
    ActionChannel, ActionChannelKind, ActionRequest, AtomicKillSwitch, ChannelRouter,
    DispatchError, StaticAllowlist, SurfaceId, WorldState,
};

#[test]
fn test_kill_switch_denies_fail_closed() {
    let ks = Arc::new(AtomicKillSwitch::new()); // defaults to engaged
    let mut allow = StaticAllowlist::new();
    let hwnd = SurfaceId(0x1001);
    allow.allow(hwnd);

    let adapter = WindowMessageAdapter::new_dry_run(ks, Arc::new(allow));
    let err = adapter
        .dispatch_raw(hwnd, &WindowMessageAction::Click { x: 10, y: 20 })
        .unwrap_err();
    assert_eq!(err, DispatchError::KillSwitchEngaged);
    assert!(adapter.recorded_messages().is_empty());
}

#[test]
fn test_allowlist_rejects_non_allowlisted_hwnd() {
    let ks = Arc::new(AtomicKillSwitch::new());
    ks.disarm();
    let mut allow = StaticAllowlist::new();
    let allowed = SurfaceId(0x2001);
    let denied = SurfaceId(0x2002);
    allow.allow(allowed);

    let adapter = WindowMessageAdapter::new_dry_run(ks, Arc::new(allow));
    let err = adapter
        .dispatch_raw(denied, &WindowMessageAction::Click { x: 5, y: 5 })
        .unwrap_err();
    assert_eq!(err, DispatchError::SurfaceNotAllowed(denied));
    assert!(adapter.recorded_messages().is_empty());
}

#[test]
fn test_message_encoding_click_and_key() {
    let lp = pack_client_coords(120, 45);
    assert_eq!(lp, ((45isize) << 16) | 120);

    let click_msgs = encode_action(&WindowMessageAction::Click { x: 120, y: 45 });
    assert_eq!(click_msgs.len(), 2);
    assert_eq!(click_msgs[0].msg, WM_LBUTTONDOWN);
    assert_eq!(click_msgs[0].wparam, MK_LBUTTON);
    assert_eq!(click_msgs[0].lparam, lp);
    assert_eq!(click_msgs[1].msg, WM_LBUTTONUP);
    assert_eq!(click_msgs[1].wparam, 0);
    assert_eq!(click_msgs[1].lparam, lp);

    let key_msgs = encode_action(&WindowMessageAction::Key {
        vk: 0x41,
        scan_code: 0x1E,
        extended: false,
    });
    assert_eq!(key_msgs.len(), 2);
    assert_eq!(key_msgs[0].msg, WM_KEYDOWN);
    assert_eq!(key_msgs[0].wparam, 0x41);
    assert_eq!(
        key_msgs[0].lparam,
        pack_key_lparam(1, 0x1E, false, false, false)
    );
    assert_eq!(key_msgs[1].msg, WM_KEYUP);
    assert_eq!(key_msgs[1].wparam, 0x41);
    assert_eq!(
        key_msgs[1].lparam,
        pack_key_lparam(1, 0x1E, false, true, true)
    );
}

#[test]
fn test_parse_action_kind() {
    assert_eq!(
        parse_action_kind("click:120,45").unwrap(),
        WindowMessageAction::Click { x: 120, y: 45 }
    );
    assert_eq!(
        parse_action_kind("key:65:30").unwrap(),
        WindowMessageAction::Key {
            vk: 65,
            scan_code: 30,
            extended: false,
        }
    );
    assert!(parse_action_kind("unknown:1").is_err());
}

#[test]
fn test_dry_run_dispatch_via_channel_router() {
    let ks = Arc::new(AtomicKillSwitch::new());
    ks.disarm();
    let mut allow = StaticAllowlist::new();
    let hwnd = SurfaceId(0x3001);
    allow.allow(hwnd);
    let allow = Arc::new(allow);

    let adapter = WindowMessageAdapter::new_dry_run(Arc::clone(&ks) as _, Arc::clone(&allow) as _);
    assert_eq!(adapter.kind(), ActionChannelKind::WindowMessage);
    assert!(adapter.is_available());

    let world = WorldState::new(64);
    let req = ActionRequest {
        surface_id: hwnd,
        element_id: None,
        expected_revision: world.revision(),
        channel: ActionChannelKind::WindowMessage,
        kind: "click:32,64".to_string(),
    };

    let mut router = ChannelRouter::new(ks, allow);
    router.register(Box::new(adapter));

    let outcome = router.dispatch(&req, &world).unwrap();
    assert_eq!(outcome.channel, ActionChannelKind::WindowMessage);
    assert_eq!(outcome.revision, world.revision());
    assert!(outcome.detail.contains("dispatched 2 window messages"));
}
