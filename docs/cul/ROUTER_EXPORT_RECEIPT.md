# CUL P-11a Router Export Receipt (`#1169` / Epic `#1093`)

- **Branch:** `feat/cul-p11a-router-wire`
- **Base:** `origin/main` (`59aad89`)
- **Honesty Ladder Tier:** `unit_verified`

## Scope
1. Exported `pub mod router;` and re-exported `ActionChannelBackend`, `ActionChannelKind`, `ActionChannelRouter`, `ForegroundStealPolicy`, `RouteError`, `RouteOutcome`, and `RouteRequest` from `crates/fractalpus-cul/src/lib.rs`.
2. Added integration tests in `crates/fractalpus-cul/tests/router_export.rs` exercising the public crate API (`fractalpus_cul::router::*` and `fractalpus_cul::ActionChannelRouter`):
   - `public_reexports_match_router_module_types`
   - `post_message_preferred_skips_uia_invoke`
   - `post_message_failure_with_default_deny_blocks_uia_even_with_opt_in`
   - `post_message_failure_with_allow_policy_denies_uia_without_opt_in`
   - `post_message_failure_with_allow_policy_and_opt_in_falls_back_to_uia`
   - `empty_or_whitespace_action_rejected_before_backend_calls`

## Command Receipt
```text
Command: cargo test --manifest-path D:\Fractalpus-ops\worktrees\cul_p11a_router_wire\crates\fractalpus-cul\Cargo.toml
Exit Code: 0
Duration: 43s
```
All unit, binary, integration (including `tests/router_export.rs`), and doc-tests in `fractalpus-cul` passed with 0 failures.
