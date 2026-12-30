use std::io::{BufRead, BufReader, Write};
use std::net::TcpStream;

use fractalpus_ghost_hands::platform::input_boundary::UniversalInputAction;
use fractalpus_ghost_hands::platform::window_message::{
    MK_LBUTTON, WM_KEYDOWN, WM_KEYUP, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_SYSKEYDOWN, WM_SYSKEYUP,
};
use serde_json::{json, Value};

use super::bench::parse_kv_u64;
use super::capture::{validate_capture_output_png_path, write_bgra_png, CAPTURE_TEST_ROOT_ENV};
use super::input::{encode_universal_to_window_messages, WM_MOUSEMOVE};
use super::{
    run_bench, spawn_server, spawn_server_dry_run, DaemonState, DEFAULT_TILE_SIZE,
    DEFAULT_UIA_TIMEOUT_MS, WM_CHAR,
};

fn send_cmd(writer: &mut TcpStream, reader: &mut BufReader<TcpStream>, cmd: &str) -> String {
    writeln!(writer, "{cmd}").expect("write cmd");
    writer.flush().expect("flush cmd");
    let mut line = String::new();
    let n = reader.read_line(&mut line).expect("read reply");
    assert!(n > 0, "expected non-empty reply for {cmd}");
    line.trim().to_string()
}

#[test]
fn ping_status_snapshot_shutdown_round_trip() {
    let (addr, _state, handle) = spawn_server("127.0.0.1:0").expect("spawn server");
    let stream = TcpStream::connect(addr).expect("connect");
    stream.set_nodelay(true).expect("nodelay");
    let mut writer = stream.try_clone().expect("clone");
    let mut reader = BufReader::new(stream);

    assert_eq!(send_cmd(&mut writer, &mut reader, "PING"), "PONG");

    let status = send_cmd(&mut writer, &mut reader, "STATUS");
    assert!(status.starts_with("OK rev=0 surfaces=0"), "got: {status}");

    let snap = send_cmd(&mut writer, &mut reader, "SNAPSHOT");
    assert!(
        snap.starts_with("OK rev=0 tile_size=64 dirty=0 surfaces=0"),
        "got: {snap}"
    );

    let unknown = send_cmd(&mut writer, &mut reader, "NOPE");
    assert_eq!(unknown, "ERR UNKNOWN_CMD");

    let bye = send_cmd(&mut writer, &mut reader, "SHUTDOWN");
    assert_eq!(bye, "OK BYE");

    drop(writer);
    drop(reader);
    handle.join().expect("server thread join");
}

#[test]
fn upsert_surface_reflected_in_status_and_snapshot() {
    let (addr, _state, handle) = spawn_server_dry_run("127.0.0.1:0").expect("spawn server");
    let stream = TcpStream::connect(addr).expect("connect");
    stream.set_nodelay(true).expect("nodelay");
    let mut writer = stream.try_clone().expect("clone");
    let mut reader = BufReader::new(stream);

    let up = send_cmd(
        &mut writer,
        &mut reader,
        "UPSERT_SURFACE 7 10 20 128 64 true",
    );
    assert!(up.starts_with("OK rev=1 gen=1 checksum="), "got: {up}");

    let status = send_cmd(&mut writer, &mut reader, "STATUS");
    assert!(status.starts_with("OK rev=1 surfaces=1"), "got: {status}");

    let snap = send_cmd(&mut writer, &mut reader, "SNAPSHOT");
    assert!(snap.starts_with("OK rev=1 tile_size=64 "), "got: {snap}");
    assert!(snap.contains("surfaces=1"), "got: {snap}");
    assert!(
        parse_kv_u64(&snap, "dirty").unwrap_or(0) > 0,
        "expected dirty tiles > 0 after UPSERT_SURFACE, got: {snap}"
    );

    assert_eq!(send_cmd(&mut writer, &mut reader, "SHUTDOWN"), "OK BYE");
    drop(writer);
    drop(reader);
    handle.join().expect("server thread join");
}

#[test]
fn router_and_post_message_round_trip() {
    let (addr, _state, handle) = spawn_server("127.0.0.1:0").expect("spawn server");
    let stream = TcpStream::connect(addr).expect("connect");
    stream.set_nodelay(true).expect("nodelay");
    let mut writer = stream.try_clone().expect("clone");
    let mut reader = BufReader::new(stream);

    let bm = send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 BM_CLICK");
    assert_eq!(
        bm,
        "OK channel=post_message_w surface=42 msg=BM_CLICK code=245 fallback=0"
    );

    let wc_a = send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 WM_CHAR A");
    assert_eq!(
        wc_a,
        "OK channel=post_message_w surface=42 msg=WM_CHAR code=258 char_code=65 fallback=0"
    );

    let wc_66 = send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 WM_CHAR 66");
    assert_eq!(
        wc_66,
        "OK channel=post_message_w surface=42 msg=WM_CHAR code=258 char_code=66 fallback=0"
    );

    let routed = send_cmd(&mut writer, &mut reader, "ROUTE_ACTION 99 custom_op false");
    assert_eq!(
        routed,
        "OK channel=post_message_w surface=99 action=custom_op fallback=0"
    );

    let status = send_cmd(&mut writer, &mut reader, "ROUTER_STATUS");
    assert_eq!(
        status,
        "OK policy=deny post_message_ops=4 uia_invoke_ops=0 bm_click_ops=1 wm_char_ops=2 last_surface=99"
    );

    assert_eq!(
        send_cmd(&mut writer, &mut reader, "POST_MESSAGE bad BM_CLICK"),
        "ERR BAD_ARGS"
    );
    assert_eq!(
        send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 WM_CHAR"),
        "ERR BAD_ARGS"
    );
    assert_eq!(
        send_cmd(&mut writer, &mut reader, "POST_MESSAGE 42 WM_UNKNOWN"),
        "ERR UNSUPPORTED_MSG"
    );
    assert_eq!(
        send_cmd(&mut writer, &mut reader, "ROUTE_ACTION 99"),
        "ERR BAD_ARGS"
    );

    assert_eq!(send_cmd(&mut writer, &mut reader, "SHUTDOWN"), "OK BYE");
    drop(writer);
    drop(reader);
    handle.join().expect("server thread join");
}

#[test]
fn json_ipc_v1_round_trip() {
    let (addr, _state, handle) = spawn_server_dry_run("127.0.0.1:0").expect("spawn server");
    let stream = TcpStream::connect(addr).expect("connect");
    stream.set_nodelay(true).expect("nodelay");
    let mut writer = stream.try_clone().expect("clone");
    let mut reader = BufReader::new(stream);

    let send_json = |w: &mut TcpStream, r: &mut BufReader<TcpStream>, req: Value| -> Value {
        let raw = send_cmd(w, r, &req.to_string());
        serde_json::from_str(&raw).expect("valid json reply")
    };

    let ping = send_json(
        &mut writer,
        &mut reader,
        json!({"v": 1, "id": "p1", "op": "ping"}),
    );
    assert_eq!(ping["ok"], true);
    assert_eq!(ping["id"], "p1");
    assert_eq!(ping["result"]["pong"], true);

    let bad_ver = send_json(
        &mut writer,
        &mut reader,
        json!({"v": 2, "id": "v2", "op": "ping"}),
    );
    assert_eq!(bad_ver["ok"], false);
    assert_eq!(bad_ver["error"], "unsupported_version");

    let bad_json_raw = send_cmd(&mut writer, &mut reader, "{not valid json");
    let bad_json: Value = serde_json::from_str(&bad_json_raw).expect("valid error json");
    assert_eq!(bad_json["ok"], false);
    assert_eq!(bad_json["error"], "invalid_json");

    let up = send_json(
        &mut writer,
        &mut reader,
        json!({"v": 1, "id": "u1", "op": "upsert_surface", "params": {"id": 11, "x": 5, "y": 10, "w": 64, "h": 64, "visible": true}}),
    );
    assert_eq!(up["ok"], true);
    assert_eq!(up["result"]["rev"], 1);

    let status = send_json(
        &mut writer,
        &mut reader,
        json!({"v": 1, "id": "s1", "op": "status"}),
    );
    assert_eq!(status["ok"], true);
    assert_eq!(status["result"]["rev"], 1);
    assert_eq!(status["result"]["surfaces"], 1);
    assert_eq!(status["result"]["dry_run"], true);

    let snap = send_json(
        &mut writer,
        &mut reader,
        json!({"v": 1, "id": "sn1", "op": "snapshot"}),
    );
    assert_eq!(snap["ok"], true);
    assert_eq!(snap["result"]["rev"], 1);
    assert_eq!(snap["result"]["surfaces"], 1);
    assert_eq!(snap["result"]["tile_size"], 64);

    let delta = send_json(
        &mut writer,
        &mut reader,
        json!({"v": 1, "id": "d1", "op": "delta", "params": {"since_rev": 0}}),
    );
    assert_eq!(delta["ok"], true);
    assert_eq!(delta["result"]["rev"], 1);
    assert_eq!(delta["result"]["updated"], 1);

    let ra = send_json(
        &mut writer,
        &mut reader,
        json!({"v": 1, "id": "r1", "op": "route_action", "params": {"surface_id": 11, "action": "click_btn", "opt_in": false}}),
    );
    assert_eq!(ra["ok"], true);
    assert_eq!(ra["result"]["channel"], "post_message_w");

    let pm = send_json(
        &mut writer,
        &mut reader,
        json!({"v": 1, "id": "m1", "op": "post_message", "params": {"surface_id": 11, "msg": "WM_CHAR", "arg": "Z"}}),
    );
    assert_eq!(pm["ok"], true);
    assert_eq!(pm["result"]["char_code"], 90);

    let rs = send_json(
        &mut writer,
        &mut reader,
        json!({"v": 1, "id": "rs1", "op": "router_status"}),
    );
    assert_eq!(rs["ok"], true);
    assert_eq!(rs["result"]["post_message_ops"], 2);
    assert_eq!(rs["result"]["wm_char_ops"], 1);

    let bye = send_json(
        &mut writer,
        &mut reader,
        json!({"v": 1, "id": "q1", "op": "shutdown"}),
    );
    assert_eq!(bye["ok"], true);
    assert_eq!(bye["result"]["bye"], true);

    drop(writer);
    drop(reader);
    handle.join().expect("server thread join");
}

#[test]
fn capture_frame_and_dirty_tiles_fail_closed() {
    let dry_state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);
    let (cap_dry_raw, _) =
        dry_state.handle_command(r#"{"v":1,"id":"c1","op":"capture_frame","params":{"hwnd":123}}"#);
    let cap_dry: Value = serde_json::from_str(&cap_dry_raw).expect("valid json");
    assert_eq!(cap_dry["ok"], false);
    assert_eq!(cap_dry["error"], "capture_unavailable_dry_run");

    let (dt_dry_raw, _) =
        dry_state.handle_command(r#"{"v":1,"id":"d1","op":"dirty_tiles","params":{"hwnd":123}}"#);
    let dt_dry: Value = serde_json::from_str(&dt_dry_raw).expect("valid json");
    assert_eq!(dt_dry["ok"], false);
    assert_eq!(dt_dry["error"], "dirty_tiles_unavailable_dry_run");

    let live_state = DaemonState::new_with_mode(DEFAULT_TILE_SIZE, false);
    let (cap_zero_raw, _) =
        live_state.handle_command(r#"{"v":1,"id":"c2","op":"capture_frame","params":{"hwnd":0}}"#);
    let cap_zero: Value = serde_json::from_str(&cap_zero_raw).expect("valid json");
    assert_eq!(cap_zero["ok"], false);
    assert_eq!(cap_zero["error"], "invalid_hwnd");

    let (dt_zero_raw, _) =
        live_state.handle_command(r#"{"v":1,"id":"d2","op":"dirty_tiles","params":{"hwnd":0}}"#);
    let dt_zero: Value = serde_json::from_str(&dt_zero_raw).expect("valid json");
    assert_eq!(dt_zero["ok"], false);
    assert_eq!(dt_zero["error"], "invalid_hwnd");
}

#[test]
fn ipc_round_trip_hz_exceeds_1000() {
    let res = run_bench(2_000).expect("bench run");
    assert_eq!(res.iterations, 2_000);
    assert!(
        res.hz > 1_000.0,
        "expected >> 1,000 Hz over TCP loopback, got {:.0} Hz",
        res.hz
    );
}

fn call_json_state(state: &DaemonState, req: Value) -> Value {
    let (raw, _) = state.handle_command(&req.to_string());
    serde_json::from_str(&raw).expect("valid json reply")
}

#[test]
fn desktop_matrix_dry_run_full_lifecycle_all_11_ops() {
    let state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);

    // 1. desktop_capabilities
    let caps = call_json_state(
        &state,
        json!({"v": 1, "id": "m1", "op": "desktop_capabilities", "params": {}}),
    );
    assert_eq!(caps["ok"], true);
    assert_eq!(caps["result"]["os"], std::env::consts::OS);
    assert_eq!(caps["result"]["tier1_isolated_hdesk"], false);
    assert_eq!(caps["result"]["tier2_watchable_os_desktop"], false);
    assert_eq!(caps["result"]["tier3_foreground_copilot"], false);
    assert_eq!(caps["result"]["uia_available"], false);
    assert!(caps["result"]["notes"].is_array());

    // 2. desktop_create
    let created = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "m2",
            "op": "desktop_create",
            "params": {"lease_id": "test lease/01", "reason": "unit_test", "ttl_ms": 60000}
        }),
    );
    assert_eq!(created["ok"], true);
    let dname = created["result"]["desktop_name"]
        .as_str()
        .expect("desktop_name")
        .to_string();
    assert!(dname.starts_with("fractalpus_hd_"), "got: {dname}");
    assert_eq!(created["result"]["tier"], "isolated_hdesk");
    assert_eq!(created["result"]["lease_id"], "test lease/01");
    assert_eq!(created["result"]["reason"], "unit_test");
    assert_eq!(created["result"]["ttl_ms"], 60000);
    assert!(created["result"]["expires_at_ms"].as_u64().unwrap() > 0);
    assert_eq!(created["result"]["dry_run"], true);

    // Duplicate create fails closed
    let dup = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "m2b",
            "op": "desktop_create",
            "params": {"lease_id": "test lease/01", "reason": "unit_test", "ttl_ms": 60000}
        }),
    );
    assert_eq!(dup["ok"], false);
    assert_eq!(dup["error"], "desktop_already_exists");

    // 3. desktop_spawn
    let spawned = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "m3",
            "op": "desktop_spawn",
            "params": {
                "desktop_name": dname,
                "executable": "notepad.exe",
                "args": ["--demo"],
                "wait_for_window_ms": 500
            }
        }),
    );
    assert_eq!(spawned["ok"], true);
    let pid = spawned["result"]["pid"].as_u64().expect("pid");
    let hwnd = spawned["result"]["hwnd"].as_u64().expect("hwnd");
    assert!(pid > 0 && hwnd > 0);
    assert_eq!(spawned["result"]["window_count"], 1);
    assert_eq!(spawned["result"]["dry_run"], true);

    // 4. desktop_windows
    let wins = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "m4",
            "op": "desktop_windows",
            "params": {"desktop_name": dname}
        }),
    );
    assert_eq!(wins["ok"], true);
    assert_eq!(wins["result"]["desktop_name"], dname);
    assert_eq!(wins["result"]["windows"].as_array().unwrap().len(), 1);
    assert_eq!(wins["result"]["windows"][0]["hwnd"], hwnd);

    // 5. active_windows (dry-run returns empty list)
    let active = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "m5",
            "op": "active_windows",
            "params": {"title_contains": "notepad", "pid": pid}
        }),
    );
    assert_eq!(active["ok"], true);
    assert_eq!(active["result"]["windows"].as_array().unwrap().len(), 0);

    // 6. desktop_capture
    let cap = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "m6",
            "op": "desktop_capture",
            "params": {"desktop_name": dname, "hwnd": hwnd}
        }),
    );
    assert_eq!(cap["ok"], true);
    assert_eq!(cap["result"]["hwnd"], hwnd);
    assert!(cap["result"]["pixel_hash"]
        .as_str()
        .unwrap()
        .starts_with("0x"));
    assert_eq!(cap["result"]["backend"], "dry_run");

    // 7. desktop_uia_probe
    let uia = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "m7",
            "op": "desktop_uia_probe",
            "params": {"desktop_name": dname, "hwnd": hwnd, "max_elements": 16}
        }),
    );
    assert_eq!(uia["ok"], true);
    assert_eq!(uia["result"]["desktop_name"], dname);
    assert_eq!(uia["result"]["hwnd"], hwnd);
    assert!(uia["result"]["elements"].is_array());

    // 9. watchable_inspect
    let w_insp = call_json_state(
        &state,
        json!({"v": 1, "id": "m9", "op": "watchable_inspect", "params": {"hwnd": hwnd}}),
    );
    assert_eq!(w_insp["ok"], true);
    assert_eq!(w_insp["result"]["supported"], false);
    assert_eq!(w_insp["result"]["available_via"], "dry_run");
    assert_eq!(w_insp["result"]["watch_shortcut_forward"], "Win+Ctrl+Right");
    assert_eq!(w_insp["result"]["watch_shortcut_back"], "Win+Ctrl+Left");

    // 10. watchable_move
    let w_move = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "m10",
            "op": "watchable_move",
            "params": {"hwnd": hwnd, "desktop_guid": "{11111111-2222-3333-4444-555555555555}"}
        }),
    );
    assert_eq!(w_move["ok"], true);
    assert_eq!(w_move["result"]["moved"], true);
    assert_eq!(w_move["result"]["hwnd"], hwnd);

    // 11. input_dispatch (isolated_desktop + window_message + armed foreground_copilot)
    let inp = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "m11",
            "op": "input_dispatch",
            "params": {
                "hwnd": hwnd,
                "action": "type_unicode",
                "mode": "isolated_desktop",
                "desktop_name": dname,
                "text": "Hi!"
            }
        }),
    );
    assert_eq!(inp["ok"], true);
    assert_eq!(inp["result"]["dispatched"], true);
    assert_eq!(inp["result"]["preempted"], false);
    assert_eq!(inp["result"]["abstained"], false);
    assert_eq!(inp["result"]["encoded_messages"], 3);
    assert_eq!(inp["result"]["dry_run"], true);

    // 8. desktop_close
    let closed = call_json_state(
        &state,
        json!({"v": 1, "id": "m8", "op": "desktop_close", "params": {"desktop_name": dname}}),
    );
    assert_eq!(closed["ok"], true);
    assert_eq!(closed["result"]["closed"], true);
    assert_eq!(closed["result"]["terminated_pids"], json!([pid]));

    // Closing again returns desktop_not_found
    let closed_again = call_json_state(
        &state,
        json!({"v": 1, "id": "m8b", "op": "desktop_close", "params": {"desktop_name": dname}}),
    );
    assert_eq!(closed_again["ok"], false);
    assert_eq!(closed_again["error"], "desktop_not_found");
}

#[test]
fn input_dispatch_all_14_actions_and_owned_demo() {
    let state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);

    let cases = vec![
        (json!({"hwnd": 42, "action": "move", "x": 10, "y": 20}), 1),
        (
            json!({"hwnd": 42, "action": "left_click", "x": 10, "y": 20}),
            2,
        ),
        (
            json!({"hwnd": 42, "action": "right_click", "x": 10, "y": 20}),
            2,
        ),
        (
            json!({"hwnd": 42, "action": "middle_click", "x": 10, "y": 20}),
            2,
        ),
        (
            json!({"hwnd": 42, "action": "double_click", "x": 10, "y": 20}),
            4,
        ),
        (
            json!({"hwnd": 42, "action": "drag", "x": 0, "y": 0, "to_x": 100, "to_y": 50, "steps": 4}),
            7,
        ),
        (json!({"hwnd": 42, "action": "scroll", "delta_y": -120}), 1),
        (
            json!({"hwnd": 42, "action": "wheel_scroll", "x": 5, "y": 5, "delta_x": 120, "delta_y": 120}),
            2,
        ),
        (json!({"hwnd": 42, "action": "key_press", "vk": "enter"}), 2),
        (json!({"hwnd": 42, "action": "key_down", "vk": "shift"}), 1),
        (json!({"hwnd": 42, "action": "key_up", "vk": 0x10}), 1),
        (
            json!({"hwnd": 42, "action": "mouse_down", "x": 15, "y": 25, "button": "right"}),
            1,
        ),
        (
            json!({"hwnd": 42, "action": "mouse_up", "x": 15, "y": 25, "button": "middle"}),
            1,
        ),
        (
            json!({"hwnd": 42, "action": "key_chord", "modifiers": ["ctrl", "shift"], "vk": "s"}),
            6,
        ),
        (
            json!({"hwnd": "owned-demo", "action": "type_unicode", "text": "AB"}),
            2,
        ),
        (
            json!({"hwnd": 42, "action": "left_click", "mode": "foreground_copilot", "arm_foreground_copilot": true, "x": 5, "y": 5}),
            2,
        ),
    ];

    for (idx, (params, expected_msgs)) in cases.into_iter().enumerate() {
        let reply = call_json_state(
            &state,
            json!({"v": 1, "id": idx, "op": "input_dispatch", "params": params}),
        );
        assert_eq!(reply["ok"], true, "case {idx} failed: {reply}");
        assert_eq!(reply["result"]["dispatched"], true);
        assert_eq!(
            reply["result"]["encoded_messages"], expected_msgs,
            "case {idx}: {reply}"
        );
    }
}

#[test]
fn input_dispatch_fail_closed_unarmed_copilot_and_kill_switch() {
    let state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);

    // Unarmed foreground_copilot must fail closed
    let unarmed = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "u1",
            "op": "input_dispatch",
            "params": {"hwnd": 42, "action": "left_click", "mode": "foreground_copilot", "x": 1, "y": 1}
        }),
    );
    assert_eq!(unarmed["ok"], false);
    assert_eq!(unarmed["error"], "foreground_copilot_not_armed");

    // Invalid button rejected
    let bad_btn = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "b1",
            "op": "input_dispatch",
            "params": {"hwnd": 42, "action": "mouse_down", "x": 1, "y": 1, "button": "side"}
        }),
    );
    assert_eq!(bad_btn["ok"], false);
    assert_eq!(bad_btn["error"], "invalid_button");

    // Engage atomic kill switch -> all mutating ops fail closed
    state.router_backend.kill_switch.engage();

    for (op, params) in [
        (
            "desktop_create",
            json!({"lease_id": "ks1", "reason": "test", "ttl_ms": 5000}),
        ),
        (
            "desktop_spawn",
            json!({"desktop_name": "fractalpus_hd_x", "executable": "notepad.exe"}),
        ),
        (
            "watchable_move",
            json!({"hwnd": 42, "desktop_guid": "{11111111-2222-3333-4444-555555555555}"}),
        ),
        (
            "input_dispatch",
            json!({"hwnd": 42, "action": "left_click", "x": 1, "y": 1}),
        ),
    ] {
        let reply = call_json_state(
            &state,
            json!({"v": 1, "id": op, "op": op, "params": params}),
        );
        assert_eq!(reply["ok"], false, "{op} should fail under kill switch");
        assert_eq!(reply["error"], "kill_switch_engaged", "{op}: {reply}");
    }

    // Filesystem kill switch path also fails closed
    let state2 = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);
    let ks_file = std::env::temp_dir().join(format!(
        "fractalpus_ghost_handsd_ks_test_{}.flag",
        std::process::id()
    ));
    std::fs::write(&ks_file, b"stop").expect("create temp kill switch file");
    state2.set_kill_switch_path(Some(ks_file.clone()));
    let blocked = call_json_state(
        &state2,
        json!({
            "v": 1,
            "id": "fs1",
            "op": "input_dispatch",
            "params": {"hwnd": 42, "action": "key_press", "vk": "a"}
        }),
    );
    let _ = std::fs::remove_file(&ks_file);
    assert_eq!(blocked["ok"], false);
    assert_eq!(blocked["error"], "kill_switch_engaged");
}

#[test]
fn shutdown_cleans_up_managed_desktops() {
    let state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);
    let c = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "c1",
            "op": "desktop_create",
            "params": {"lease_id": "cleanup1", "reason": "shutdown_test", "ttl_ms": 60000}
        }),
    );
    assert_eq!(c["ok"], true);
    let dname = c["result"]["desktop_name"].as_str().unwrap().to_string();
    let s = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "s1",
            "op": "desktop_spawn",
            "params": {"desktop_name": dname, "executable": "calc.exe"}
        }),
    );
    assert_eq!(s["ok"], true);
    assert_eq!(state.managed_desktops.lock().unwrap().len(), 1);

    let (bye_raw, should_exit) = state.handle_command(r#"{"v":1,"id":"q1","op":"shutdown"}"#);
    assert!(should_exit);
    let bye: Value = serde_json::from_str(&bye_raw).expect("valid json");
    assert_eq!(bye["ok"], true);
    assert!(state.managed_desktops.lock().unwrap().is_empty());

    // Also test plain-text SHUTDOWN cleanup
    let state2 = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);
    let c2 = call_json_state(
        &state2,
        json!({
            "v": 1,
            "id": "c2",
            "op": "desktop_create",
            "params": {"lease_id": "cleanup2", "reason": "shutdown_text", "ttl_ms": 60000}
        }),
    );
    assert_eq!(c2["ok"], true);
    assert_eq!(state2.managed_desktops.lock().unwrap().len(), 1);
    let (txt, exit2) = state2.handle_command("SHUTDOWN");
    assert_eq!(txt, "OK BYE");
    assert!(exit2);
    assert!(state2.managed_desktops.lock().unwrap().is_empty());
}

#[test]
fn encode_universal_messages_drag_wheel_chord_unicode() {
    let drag = encode_universal_to_window_messages(&UniversalInputAction::Drag {
        from_x: 0,
        from_y: 0,
        to_x: 100,
        to_y: 100,
        steps: 2,
    });
    assert_eq!(drag.len(), 5);
    assert_eq!(drag[0].msg, WM_MOUSEMOVE);
    assert_eq!(drag[1].msg, WM_LBUTTONDOWN);
    assert_eq!(drag[2].msg, WM_MOUSEMOVE);
    assert_eq!(drag[2].wparam, MK_LBUTTON);
    assert_eq!(drag[4].msg, WM_LBUTTONUP);

    let chord = encode_universal_to_window_messages(&UniversalInputAction::KeyChord {
        modifiers: vec![0x11, 0x11, 0x41],
        vk: 0x41,
    });
    // Duplicate modifier & vk-in-modifiers stripped -> Ctrl down, A down, A up, Ctrl up
    assert_eq!(chord.len(), 4);
    assert_eq!((chord[0].msg, chord[0].wparam), (WM_KEYDOWN, 0x11));
    assert_eq!((chord[1].msg, chord[1].wparam), (WM_KEYDOWN, 0x41));
    assert_eq!((chord[2].msg, chord[2].wparam), (WM_KEYUP, 0x41));
    assert_eq!((chord[3].msg, chord[3].wparam), (WM_KEYUP, 0x11));

    let uni = encode_universal_to_window_messages(&UniversalInputAction::TypeUnicode {
        text: "A\u{1F600}".to_string(),
    });
    // 'A' (1 UTF-16 unit) + emoji surrogate pair (2 UTF-16 units) = 3 WM_CHAR messages
    assert_eq!(uni.len(), 3);
    assert!(uni.iter().all(|m| m.msg == WM_CHAR));
    assert_eq!(uni[0].wparam, b'A' as usize);

    // Alt+F4 must use WM_SYSKEYDOWN / WM_SYSKEYUP via WindowMessageAction::KeyChord
    let alt_f4 = encode_universal_to_window_messages(&UniversalInputAction::KeyChord {
        modifiers: vec![0x12], // VK_MENU (Alt)
        vk: 0x73,              // VK_F4
    });
    assert_eq!(alt_f4.len(), 4);
    assert_eq!(alt_f4[0].msg, WM_SYSKEYDOWN);
    assert_eq!(alt_f4[1].msg, WM_SYSKEYDOWN);
    assert_eq!(alt_f4[2].msg, WM_SYSKEYUP);
    assert_eq!(alt_f4[3].msg, WM_SYSKEYUP);
}

#[test]
fn uia_v1_rpcs_and_probe_metadata_dry_run() {
    let state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);
    let created = call_json_state(
        &state,
        json!({"v": 1, "id": "dc", "op": "desktop_create", "params": {"lease_id": "uia1", "reason": "test", "ttl_ms": 60000}}),
    );
    assert_eq!(created["ok"], true);
    let dname = created["result"]["desktop_name"]
        .as_str()
        .unwrap()
        .to_string();

    // desktop_uia_probe returns timeout/fallback metadata
    let probe = call_json_state(
        &state,
        json!({"v": 1, "id": "up", "op": "desktop_uia_probe", "params": {"desktop_name": dname, "hwnd": 101}}),
    );
    assert_eq!(probe["ok"], true);
    assert_eq!(probe["result"]["uia_fallback_used"], false);
    assert!(probe["result"]["uia_fallback_reason"].is_null());
    assert_eq!(probe["result"]["uia_timeout_ms"], DEFAULT_UIA_TIMEOUT_MS);

    // uia_invoke, uia_set_value, uia_toggle dry-run
    let inv = call_json_state(
        &state,
        json!({"v": 1, "id": "ui", "op": "uia_invoke", "params": {"hwnd": 101, "desktop_name": dname, "name": "OK"}}),
    );
    assert_eq!(inv["ok"], true);
    assert_eq!(inv["result"]["op"], "uia_invoke");
    assert_eq!(inv["result"]["dry_run"], true);

    let missing_val = call_json_state(
        &state,
        json!({"v": 1, "id": "usv0", "op": "uia_set_value", "params": {"hwnd": 101}}),
    );
    assert_eq!(missing_val["ok"], false);
    assert_eq!(missing_val["error"], "bad_args");

    let sv = call_json_state(
        &state,
        json!({"v": 1, "id": "usv", "op": "uia_set_value", "params": {"hwnd": 101, "value": "hello", "timeout_ms": 2000}}),
    );
    assert_eq!(sv["ok"], true);
    assert_eq!(sv["result"]["timeout_ms"], 2000);

    let tog = call_json_state(
        &state,
        json!({"v": 1, "id": "ut", "op": "uia_toggle", "params": {"hwnd": 101, "automation_id": "chk1"}}),
    );
    assert_eq!(tog["ok"], true);
    assert_eq!(tog["result"]["op"], "uia_toggle");

    // Kill switch blocks all uia_* ops
    state.router_backend.kill_switch.engage();
    for op in ["uia_invoke", "uia_set_value", "uia_toggle"] {
        let blocked = call_json_state(
            &state,
            json!({"v": 1, "id": op, "op": op, "params": {"hwnd": 101, "value": "x"}}),
        );
        assert_eq!(blocked["ok"], false);
        assert_eq!(blocked["error"], "kill_switch_engaged");
    }
}

#[test]
fn png_writer_and_capture_path_containment() {
    let base = std::env::temp_dir().join(format!("fractalpus_ghost_handsd_png_{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&base);
    std::fs::create_dir_all(&base).expect("create test root");

    // Write a 2x2 BGRA image and verify PNG signature + IHDR + IEND
    let bgra: [u8; 16] = [
        255, 0, 0, 255, // blue
        0, 255, 0, 255, // green
        0, 0, 255, 255, // red
        255, 255, 255, 255, // white
    ];
    let png_path = base.join("sample.png");
    write_bgra_png(&png_path, 2, 2, &bgra).expect("write_bgra_png");
    let bytes = std::fs::read(&png_path).expect("read png");
    assert_eq!(
        &bytes[..8],
        &[0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A]
    );
    assert_eq!(&bytes[12..16], b"IHDR");
    assert!(bytes.windows(4).any(|w| w == b"IDAT"));
    assert_eq!(&bytes[bytes.len() - 8..bytes.len() - 4], b"IEND");

    // Validate containment rejections
    let prev = std::env::var(CAPTURE_TEST_ROOT_ENV).ok();
    std::env::set_var(CAPTURE_TEST_ROOT_ENV, &base);

    let inside = base.join("nested").join("cap.png");
    assert!(validate_capture_output_png_path(&inside.to_string_lossy()).is_ok());

    let trav = format!("{}/../escape.png", base.to_string_lossy());
    assert!(validate_capture_output_png_path(&trav)
        .unwrap_err()
        .contains("capture_path_traversal_blocked"));

    assert!(validate_capture_output_png_path(r"\\server\share\cap.png")
        .unwrap_err()
        .contains("capture_path_outside_allowed_root"));

    let outside = std::env::temp_dir().join("outside_cap.png");
    assert!(validate_capture_output_png_path(&outside.to_string_lossy())
        .unwrap_err()
        .contains("capture_path_outside_allowed_root"));

    // Synthetic `.git/` directory inside allowed root must be rejected
    let repo_dir = base.join("fake_repo");
    std::fs::create_dir_all(repo_dir.join(".git")).expect("create fake .git dir");
    let repo_cap = repo_dir.join("nested").join("cap.png");
    assert_eq!(
        validate_capture_output_png_path(&repo_cap.to_string_lossy()).unwrap_err(),
        "privacy_violation:inside_git_repo_or_worktree"
    );

    // Synthetic `.git` worktree file inside allowed root must be rejected
    let wt_dir = base.join("fake_worktree");
    std::fs::create_dir_all(&wt_dir).expect("create fake worktree dir");
    std::fs::write(
        wt_dir.join(".git"),
        b"gitdir: C:/elsewhere/.git/worktrees/wt\n",
    )
    .expect("create fake .git file");
    let wt_cap = wt_dir.join("sub").join("cap.png");
    assert_eq!(
        validate_capture_output_png_path(&wt_cap.to_string_lossy()).unwrap_err(),
        "privacy_violation:inside_git_repo_or_worktree"
    );

    match prev {
        Some(v) => std::env::set_var(CAPTURE_TEST_ROOT_ENV, v),
        None => std::env::remove_var(CAPTURE_TEST_ROOT_ENV),
    }
    let _ = std::fs::remove_dir_all(&base);
}

#[test]
fn shm_ring_buffer_and_input_batch_binary_round_trip() {
    use super::shm_ipc::{
        decode_input_batch, encode_input_batch, InputBatchRecord, ShmRingBuffer,
        INPUT_BATCH_MAGIC, INPUT_BATCH_VERSION,
    };

    let records = vec![
        InputBatchRecord::Move {
            hwnd: 0x101,
            x: 10,
            y: 20,
        },
        InputBatchRecord::PostMessage {
            hwnd: 0x202,
            msg: WM_CHAR,
            wparam: 65,
            lparam: 0,
        },
    ];
    let mut encoded = Vec::new();
    encode_input_batch(&records, &mut encoded).expect("encode_input_batch");
    assert!(encoded.len() >= 8);
    assert_eq!(&encoded[..4], INPUT_BATCH_MAGIC);
    let mut decoded = Vec::new();
    decode_input_batch(&encoded, &mut decoded).expect("decode_input_batch");
    assert_eq!(decoded.len(), records.len());
    assert_eq!(INPUT_BATCH_VERSION, 1);

    let name = format!("fractalpus_shm_test_{}", std::process::id());
    let writer = ShmRingBuffer::create(&name, 256).expect("create ring");
    let reader = ShmRingBuffer::open(&name, 256).expect("open ring");
    assert!(writer.capacity() >= 256);

    // Exercise wraparound with multiple writes & reads.
    for i in 0..8u8 {
        let payload = [i; 48];
        writer.try_write(&payload).expect("try_write");
        let mut out = Vec::new();
        assert!(reader.try_read(&mut out).expect("try_read"));
        assert_eq!(out.len(), 48);
        assert_eq!(out.as_slice(), &payload);
    }
}

#[test]
fn input_batch_rpc_valid_kill_switch_and_fail_closed() {
    let state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);

    let ok_batch = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "ib1",
            "op": "input_batch",
            "params": {
                "actions": [
                    {"hwnd": 42, "action": "left_click", "x": 1, "y": 2},
                    {"hwnd": 42, "action": "type_unicode", "text": "ok"}
                ]
            }
        }),
    );
    assert_eq!(ok_batch["ok"], true, "got: {ok_batch}");

    // Fail-closed on Tier-B / anti-bot action
    let tier_b = call_json_state(
        &state,
        json!({
            "v": 1,
            "id": "ib_tb",
            "op": "input_batch",
            "params": {
                "actions": [
                    {"hwnd": 42, "action": "left_click", "x": 1, "y": 2, "tier": "tier_b"}
                ]
            }
        }),
    );
    assert_eq!(tier_b["ok"], false, "got: {tier_b}");

    // Fail-closed under kill switch
    let ks_state = DaemonState::new_dry_run(DEFAULT_TILE_SIZE);
    ks_state.router_backend.kill_switch.engage();
    let blocked = call_json_state(
        &ks_state,
        json!({
            "v": 1,
            "id": "ib2",
            "op": "input_batch",
            "params": {
                "actions": [{"hwnd": 42, "action": "left_click", "x": 1, "y": 2}]
            }
        }),
    );
    assert_eq!(blocked["ok"], false, "got: {blocked}");
    assert_eq!(blocked["error"], "kill_switch_engaged");
}

#[test]
fn version_json_schema_parity_fields() {
    let exe = std::env::current_exe().expect("current_exe");
    let bin_dir = exe.parent().and_then(|p| p.parent()).expect("target dir");
    let daemon = bin_dir.join(if cfg!(windows) {
        "ghost-handsd.exe"
    } else {
        "ghost-handsd"
    });
    if !daemon.exists() {
        return;
    }
    let out = std::process::Command::new(&daemon)
        .args(["--version", "--json"])
        .output()
        .expect("run --version --json");
    assert!(out.status.success());
    let val: Value = serde_json::from_slice(&out.stdout).expect("valid json");
    assert_eq!(val["binary"], "ghost-handsd");
    assert_eq!(val["rpc_version"], 1);
    assert_eq!(val["ipc_version"], 1);
    assert_eq!(val["pipe_overlapped"], true);
    assert_eq!(val["shm_ring"], true);
}

#[cfg(all(windows, feature = "windows_live"))]
#[test]
fn overlapped_named_pipe_concurrent_round_trip() {
    use std::fs::OpenOptions;
    use std::thread;
    use std::time::Duration;

    let pipe_name = format!(r"\\.\pipe\ghost-handsd-test-{}", std::process::id());
    let (_state, handle) = super::server::spawn_pipe_server(&pipe_name, true).expect("spawn pipe");

    let mut handles = Vec::new();
    for cid in 0..2 {
        let pname = pipe_name.clone();
        handles.push(thread::spawn(move || {
            let mut file = None;
            for _ in 0..50 {
                match OpenOptions::new().read(true).write(true).open(&pname) {
                    Ok(f) => {
                        file = Some(f);
                        break;
                    }
                    Err(_) => thread::sleep(Duration::from_millis(10)),
                }
            }
            let mut w = file.expect("open pipe");
            let mut r = BufReader::new(w.try_clone().expect("clone pipe"));
            writeln!(w, "PING").expect("write ping");
            w.flush().expect("flush ping");
            let mut line = String::new();
            r.read_line(&mut line).expect("read pong");
            assert_eq!(line.trim(), "PONG", "client {cid}");
        }));
    }
    for h in handles {
        h.join().expect("client join");
    }

    if let Ok(mut w) = OpenOptions::new().read(true).write(true).open(&pipe_name) {
        let _ = w.write_all(b"SHUTDOWN\n");
        let _ = w.flush();
    }
    let _ = handle.join();
}
