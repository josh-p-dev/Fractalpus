# `culd` Router & `PostMessageW` Protocol Receipt (`#1179`)

- **Ticket:** `#1179` under Epic `#1093`
- **Branch:** `feat/cul-p12a-culd-router-proto`
- **Honesty Ladder Tier:** `unit_verified` (dry-run non-activating `ActionChannelRouter` + loopback protocol round-trips; **not** `live_verified` against real OS windows)

## Changes
1. **`crates/fractalpus-cul/src/bin/culd.rs`**
   - Wired `ActionChannelRouter<SharedActionBackend>` with `ForegroundStealPolicy::Deny` and atomic counters in `CuldActionBackend`.
   - Added constants `BM_CLICK = 0x00F5` (245) and `WM_CHAR = 0x0102` (258).
   - Added wire commands:
     - `ROUTER_STATUS` -> `OK policy=deny post_message_ops=<u64> uia_invoke_ops=<u64> bm_click_ops=<u64> wm_char_ops=<u64> last_surface=<u64>`
     - `ROUTE_ACTION <surface_id> <action> [opt_in]` -> `OK channel=<post_message_w|uia_invoke_pattern> surface=<u64> action=<action> fallback=<0|1>`
     - `POST_MESSAGE <surface_id> BM_CLICK` -> `OK channel=post_message_w surface=<u64> msg=BM_CLICK code=245 fallback=0`
     - `POST_MESSAGE <surface_id> WM_CHAR <char_or_code>` -> `OK channel=post_message_w surface=<u64> msg=WM_CHAR code=258 char_code=<u32> fallback=0`
   - Added Rust unit test `tests::router_and_post_message_round_trip`.
2. **`fractalpus/cul/culd_client.py`**
   - Added `_parse_ok_kv_str` (leaving existing `_parse_ok_kv` untouched).
   - Added `CuldClient.router_status()`, `CuldClient.route_action(...)`, `CuldClient.post_bm_click(...)`, and `CuldClient.post_wm_char(...)` with client-side validation.
3. **`tests/test_culd_router_proto.py`**
   - Added zero-dependency loopback mock server and pytest coverage for round-trips, client-side validation, and server-side error responses (`ERR BAD_ARGS`, `ERR UNSUPPORTED_MSG`).

## Verification Receipts
```text
$ cargo test --manifest-path crates/fractalpus-cul/Cargo.toml --bin culd
test tests::ping_status_snapshot_shutdown_round_trip ... ok
test tests::router_and_post_message_round_trip ... ok
test tests::ipc_round_trip_hz_exceeds_1000 ... ok
test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.10s

$ pytest tests/test_culd_router_proto.py -q
...                                                                      [100%]
```
