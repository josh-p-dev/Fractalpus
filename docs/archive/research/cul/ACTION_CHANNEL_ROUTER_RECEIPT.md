# ActionChannelRouter Receipt (`#1158`)

- **Ticket:** `#1158` — `[P-10a] Smart ActionChannelRouter (PostMessageW preferred, UIA InvokePattern foreground-steal gated)`
- **Epic:** `#1093`
- **Branch:** `feat/cul-p10a-router`
- **Verification Tier:** `unit_verified`

## Summary

Implemented `ActionChannelRouter` in `crates/fractalpus-cul/src/router.rs` as a self-contained module:

- `ActionChannelKind`: `PostMessageW` (non-activating, zero foreground steal) and `UiaInvokePattern` (foreground-steal gated fallback).
- `ForegroundStealPolicy`: `Deny` (default) and `AllowExplicitOptIn`.
- `RouteRequest`: carries `surface_id`, `action`, and `allow_foreground_steal` (default `false`).
- `RouteOutcome`: records selected channel, detail, `fallback_used`, and optional `post_message_error`.
- `RouteError`: `PostMessageFailedAndUiaDenied`, `BothChannelsFailed`, and `InvalidRequest`.
- `ActionChannelBackend`: mockable `Send + Sync` dispatch trait.
- `ActionChannelRouter`: always tries `PostMessageW` first; only falls back to `UiaInvokePattern` when both `ForegroundStealPolicy::AllowExplicitOptIn` and `req.allow_foreground_steal == true` hold.

> **Integration Note:** `crates/fractalpus-cul/src/lib.rs` was intentionally left untouched to preserve strict disjoint file ownership. Tests load the module via `#[path = "../src/router.rs"] mod router;`. Exporting `pub mod router;` from `lib.rs` is deferred to integration.

## Verification Command & Receipt

```text
cargo test --manifest-path "D:\Fractalpus-wt-p10a-router\crates\fractalpus-cul\Cargo.toml" --test action_channel_router
```

- **Exit code:** `0`
- **Result:** `test result: ok. 6 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out`
- **Tests covered:**
  - `post_message_preferred_over_uia`
  - `fallback_denied_by_default_policy`
  - `fallback_denied_without_request_opt_in`
  - `fallback_allowed_with_explicit_opt_in`
  - `both_channels_failed_reports_both_errors`
  - `empty_action_rejected`
