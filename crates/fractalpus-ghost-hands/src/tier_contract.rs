//! Fail-closed Blood Tier-A / Tier-B effect handler contract for `ghost-handsd-ipc` v1.
//!
//! Uses only `std`, `serde`, and `serde_json` (zero new external Cargo crates).

use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Component, Path, PathBuf};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub const TIER_CONTRACT_VERSION: &str = "1.0";
pub const TIER_CONTRACT_PROTOCOL: &str = "ghost-handsd-ipc";
pub const TIER_CONTRACT_IPC_VERSION: u64 = 1;
pub const TIER_B_TOKEN_TTL_DEFAULT_MS: u64 = 30_000;
pub const TIER_B_TOKEN_TTL_MAX_MS: u64 = 60_000;
pub const TIER_CONTRACT_OPS: &[&str] = &[
    "tier_contract_info",
    "tier_a_actuate",
    "tier_b_confirm",
    "tier_b_actuate",
    "tier_b_revoke",
    "perception_batch_diff",
    "axtree_delta",
    "input_batch",
];

const ANTI_BOT_PATTERNS: &[&str] = &[
    "captcha",
    "recaptcha",
    "hcaptcha",
    "turnstile",
    "altcha",
    "anti_bot",
    "antibot",
    "verify_human",
    "proof_of_work",
    "bot_check",
    "cloudflare_challenge",
    "human_verification",
];

const TIER_A_ALLOWLIST: &[&str] = &[
    "click",
    "left_click",
    "right_click",
    "double_click",
    "middle_click",
    "move",
    "drag",
    "scroll",
    "wheel_scroll",
    "type",
    "type_unicode",
    "key_press",
    "key_down",
    "key_up",
    "key_chord",
    "focus",
    "hover",
    "read",
    "inspect",
    "screenshot",
    "capture",
    "navigate",
    "navigate_local",
    "open_tab",
    "switch_tab",
    "close_tab",
    "list_windows",
    "uia_inspect",
    "select",
    "copy",
    "paste",
    "input_batch",
    "noop",
    "ping_surface",
];

const PAYMENT_TOKENS: &[&str] = &[
    "payment",
    "pay",
    "checkout",
    "purchase",
    "transfer",
    "wire",
    "billing",
    "charge",
    "refund",
    "stripe",
    "paypal",
];
const PAYMENT_PHRASES: &[&str] = &["credit_card", "bank_transfer"];

const AUTH_TOKENS: &[&str] = &[
    "login",
    "signin",
    "auth",
    "mfa",
    "2fa",
    "totp",
    "otp",
    "password",
    "credential",
    "oauth",
    "sso",
    "passkey",
];
const AUTH_PHRASES: &[&str] = &["log_in", "sign_in"];

const EXTERNAL_COMM_TOKENS: &[&str] = &["publish", "tweet"];
const EXTERNAL_COMM_PHRASES: &[&str] = &[
    "send_email",
    "post_public",
    "send_message",
    "post_comment",
    "email_send",
    "slack_send",
    "discord_send",
    "external_post",
    "submit_form_external",
];

const DESTRUCTIVE_TOKENS: &[&str] = &[
    "delete",
    "destroy",
    "wipe",
    "truncate",
    "purge",
    "uninstall",
];
const DESTRUCTIVE_PHRASES: &[&str] = &[
    "drop_table",
    "force_push",
    "rm_rf",
    "format_disk",
    "revoke_all",
];

#[cfg(windows)]
const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0400;

/// Returns `true` if `path` or any ancestor contains a `.git` directory or
/// regular `.git` file (such as a linked git worktree).
pub fn is_inside_git_repo_or_worktree(path: &Path) -> bool {
    for ancestor in path.ancestors() {
        let dot_git = ancestor.join(".git");
        if fs::symlink_metadata(&dot_git).is_ok() {
            return true;
        }
    }
    false
}

fn is_symlink_or_reparse(meta: &fs::Metadata) -> bool {
    if meta.file_type().is_symlink() {
        return true;
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
            return true;
        }
    }
    false
}

/// Validates that an output path is absolute, non-UNC, traversal-free,
/// symlink/reparse-free, and strictly outside every git repository or worktree.
pub fn validate_private_output_path(raw: &str) -> Result<PathBuf, String> {
    if raw.trim().is_empty() || raw.contains('\0') {
        return Err("privacy_violation:empty_or_nul".into());
    }
    if raw.starts_with(r"\\") || raw.starts_with("//") {
        return Err("privacy_violation:unc_blocked".into());
    }

    let candidate = PathBuf::from(raw);
    if candidate
        .components()
        .any(|c| matches!(c, Component::ParentDir))
    {
        return Err("privacy_violation:traversal_blocked".into());
    }
    if !candidate.is_absolute() {
        return Err("privacy_violation:relative_blocked".into());
    }

    // Walk all existing ancestors and reject symlinks or Windows reparse points.
    let mut deepest_existing: Option<PathBuf> = None;
    for ancestor in candidate.ancestors() {
        if let Ok(meta) = fs::symlink_metadata(ancestor) {
            if is_symlink_or_reparse(&meta) {
                return Err("privacy_violation:symlink_blocked".into());
            }
            if deepest_existing.is_none() {
                deepest_existing = Some(ancestor.to_path_buf());
            }
        }
    }

    // Reject if the candidate path itself is inside any git repo or worktree.
    if is_inside_git_repo_or_worktree(&candidate) {
        return Err("privacy_violation:inside_git_repo_or_worktree".into());
    }

    // Also canonicalize the deepest existing ancestor to defeat indirect aliases.
    if let Some(existing) = deepest_existing {
        if let Ok(canon) = fs::canonicalize(&existing) {
            if is_inside_git_repo_or_worktree(&canon) {
                return Err("privacy_violation:inside_git_repo_or_worktree".into());
            }
        }
    }

    // Explicit defense-in-depth check for `.ghost-hands-capture.` artifacts (already covered
    // by the ancestor walk above, kept explicit for contract clarity).
    if let Some(name) = candidate.file_name().and_then(|n| n.to_str()) {
        if name.contains(".ghost-hands-capture.") && is_inside_git_repo_or_worktree(&candidate) {
            return Err("privacy_violation:inside_git_repo_or_worktree".into());
        }
    }

    Ok(candidate)
}

fn normalize_separator_text(text: &str) -> String {
    let lower = text.to_ascii_lowercase();
    lower
        .chars()
        .map(|ch| {
            if ch.is_ascii_whitespace() || ch == '-' {
                '_'
            } else {
                ch
            }
        })
        .collect()
}

fn split_alnum_tokens(text: &str) -> Vec<String> {
    let mut tokens = Vec::new();
    let mut current = String::new();
    for ch in text.chars() {
        if ch.is_ascii_alphanumeric() {
            current.push(ch.to_ascii_lowercase());
        } else if !current.is_empty() {
            tokens.push(std::mem::take(&mut current));
        }
    }
    if !current.is_empty() {
        tokens.push(current);
    }
    tokens
}

/// Returns `true` if `text` contains any known anti-CAPTCHA / anti-bot pattern.
pub fn contains_anti_bot_pattern(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    let normalized = normalize_separator_text(text);
    for pat in ANTI_BOT_PATTERNS {
        if lower.contains(pat) || normalized.contains(pat) {
            return true;
        }
    }
    false
}

fn matches_rule(text: &str, tokens_to_match: &[&str], phrases_to_match: &[&str]) -> bool {
    let normalized = normalize_separator_text(text);
    for phrase in phrases_to_match {
        if normalized.contains(phrase) {
            return true;
        }
    }
    let tokens = split_alnum_tokens(text);
    for tok in &tokens {
        if tokens_to_match.iter().any(|pat| pat == tok) {
            return true;
        }
    }
    false
}

fn classify_denylist(action: &str, target: &str, surface: &str) -> Option<&'static str> {
    for field in [action, target, surface] {
        if matches_rule(field, PAYMENT_TOKENS, PAYMENT_PHRASES) {
            return Some("tier_b_required:payment_or_transfer");
        }
    }
    for field in [action, target, surface] {
        if matches_rule(field, AUTH_TOKENS, AUTH_PHRASES) {
            return Some("tier_b_required:auth_or_mfa");
        }
    }
    for field in [action, target, surface] {
        if matches_rule(field, EXTERNAL_COMM_TOKENS, EXTERNAL_COMM_PHRASES) {
            return Some("tier_b_required:external_communication");
        }
    }
    for field in [action, target, surface] {
        if matches_rule(field, DESTRUCTIVE_TOKENS, DESTRUCTIVE_PHRASES) {
            return Some("tier_b_required:destructive_mutation");
        }
    }
    None
}

fn fnv1a_64_mix(mut hash: u64, bytes: &[u8]) -> u64 {
    const PRIME: u64 = 0x0000_0100_0000_01b3;
    for &b in bytes {
        hash ^= b as u64;
        hash = hash.wrapping_mul(PRIME);
    }
    hash
}

fn compute_scope_hash(action: &str, target: &str, surface: &str) -> String {
    let mut h1: u64 = 0xcbf2_9ce4_8422_2325;
    let mut h2: u64 = 0x8422_2325_cbf2_9ce4;
    for (i, part) in [action, target, surface].iter().enumerate() {
        let tag = [0xffu8, i as u8];
        h1 = fnv1a_64_mix(h1, &tag);
        h1 = fnv1a_64_mix(h1, part.as_bytes());
        h2 = fnv1a_64_mix(h2, part.as_bytes());
        h2 = fnv1a_64_mix(h2, &tag);
    }
    format!("{h1:016x}{h2:016x}")
}

fn now_epoch_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

fn opt_non_empty_string_default<'a>(
    params: &'a Value,
    key: &str,
    default: &'a str,
) -> Result<&'a str, String> {
    match params.get(key) {
        None | Some(Value::Null) => Ok(default),
        Some(Value::String(s)) => {
            let trimmed = s.trim();
            if trimmed.is_empty() {
                Err(format!("bad_args:invalid_{key}"))
            } else {
                Ok(trimmed)
            }
        }
        Some(_) => Err(format!("bad_args:invalid_{key}")),
    }
}

fn opt_string<'a>(params: &'a Value, key: &str) -> Option<&'a str> {
    params.get(key).and_then(Value::as_str).map(str::trim)
}

fn required_non_empty_string<'a>(params: &'a Value, key: &str, err: &str) -> Result<&'a str, String> {
    match params.get(key).and_then(Value::as_str) {
        Some(s) if !s.trim().is_empty() => Ok(s.trim()),
        _ => Err(err.to_string()),
    }
}

#[derive(Debug, Clone)]
struct TierBTokenRecord {
    scope_hash: String,
    expires_at_instant: Instant,
}

/// Stateful, fail-closed Blood Tier-A / Tier-B contract engine.
#[derive(Debug, Default)]
pub struct TierContractEngine {
    active_tokens: HashMap<String, TierBTokenRecord>,
    consumed_or_revoked_tokens: HashSet<String>,
    token_seq: u64,
}

impl TierContractEngine {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn contract_info(&self) -> Value {
        json!({
            "contract_version": TIER_CONTRACT_VERSION,
            "protocol": TIER_CONTRACT_PROTOCOL,
            "v": TIER_CONTRACT_IPC_VERSION,
            "fail_closed": true,
            "tier_b_token_ttl_max_ms": TIER_B_TOKEN_TTL_MAX_MS,
            "ops": TIER_CONTRACT_OPS,
        })
    }

    fn next_token(&mut self, scope_hash: &str) -> String {
        self.token_seq = self.token_seq.wrapping_add(1);
        let now_ns = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let inst = Instant::now();
        let pid = std::process::id() as u64;

        let mut hi: u64 = 0xcbf2_9ce4_8422_2325 ^ pid ^ self.token_seq;
        let mut lo: u64 = 0x9e37_79b9_7f4a_7c15 ^ (now_ns as u64) ^ self.token_seq.rotate_left(17);
        hi = fnv1a_64_mix(hi, &now_ns.to_le_bytes());
        hi = fnv1a_64_mix(hi, scope_hash.as_bytes());
        hi = fnv1a_64_mix(hi, &self.token_seq.to_le_bytes());
        lo = fnv1a_64_mix(lo, &pid.to_le_bytes());
        lo = fnv1a_64_mix(lo, scope_hash.as_bytes());
        lo = fnv1a_64_mix(lo, &format!("{inst:?}").into_bytes());
        let mix128 = ((hi as u128) << 64) | (lo as u128);
        format!("tb1_{mix128:032x}")
    }

    pub fn tier_a_actuate(
        &mut self,
        params: &Value,
        kill_switch_engaged: bool,
        daemon_dry_run: bool,
    ) -> Result<Value, String> {
        let started = Instant::now();

        // 1. Kill switch always fails closed first.
        if kill_switch_engaged {
            return Err("kill_switch_engaged".into());
        }

        let action = required_non_empty_string(params, "action", "bad_args:missing_action")?;
        let surface = opt_non_empty_string_default(params, "surface", "desktop")?;
        let target = params
            .get("target")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let desktop_tier = opt_non_empty_string_default(params, "desktop_tier", "isolated_hdesk")?;
        let desktop_name = opt_string(params, "desktop_name");
        let hwnd = params.get("hwnd").and_then(Value::as_u64);
        let dry_run = params
            .get("dry_run")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let arm_foreground_copilot = params
            .get("arm_foreground_copilot")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let challenge_type = opt_string(params, "challenge_type").unwrap_or("");

        // 2. Anti-CAPTCHA / anti-bot check across action, target, surface, challenge_type.
        for field in [action, target, surface, challenge_type] {
            if !field.is_empty() && contains_anti_bot_pattern(field) {
                return Err("anti_bot_bypass_forbidden".into());
            }
        }

        // 3. Hard privacy rail on output_path if provided.
        if let Some(output_path) = params.get("output_path").and_then(Value::as_str) {
            validate_private_output_path(output_path)?;
        }

        // 4. Tier-A vs Tier-B classification.
        if desktop_tier == "foreground_copilot" && !arm_foreground_copilot {
            return Err("tier_b_required:foreground_copilot_unarmed".into());
        }

        if let Some(rule_err) = classify_denylist(action, target, surface) {
            return Err(rule_err.into());
        }

        let action_lower = action.to_ascii_lowercase();
        if !TIER_A_ALLOWLIST.iter().any(|allowed| *allowed == action_lower) {
            return Err("tier_b_required:unknown_external_mutation".into());
        }

        let effective_dry_run = dry_run || daemon_dry_run;
        let executed = !effective_dry_run;
        let latency_ms = started.elapsed().as_secs_f64() * 1000.0;

        Ok(json!({
            "tier": "TIER_A",
            "authorized": true,
            "executed": executed,
            "rule_id": "tier_a_allowlist",
            "execution_kind": "local_zero_cost",
            "latency_ms": latency_ms,
            "receipt": {
                "action": action,
                "target": target,
                "surface": surface,
                "desktop_tier": desktop_tier,
                "desktop_name": desktop_name,
                "hwnd": hwnd,
                "dry_run": effective_dry_run,
            }
        }))
    }

    pub fn tier_b_confirm(
        &mut self,
        params: &Value,
        kill_switch_engaged: bool,
    ) -> Result<Value, String> {
        // 1. Kill switch.
        if kill_switch_engaged {
            return Err("kill_switch_engaged".into());
        }

        // 2. Anti-CAPTCHA / anti-bot check — NEVER authorized even if human_approved == true.
        for key in ["challenge_type", "action", "target", "surface", "reason"] {
            if let Some(val) = opt_string(params, key) {
                if !val.is_empty() && contains_anti_bot_pattern(val) {
                    return Err("anti_bot_bypass_forbidden".into());
                }
            }
        }

        // 3. Hard privacy rail on output_path if provided.
        if let Some(output_path) = params.get("output_path").and_then(Value::as_str) {
            validate_private_output_path(output_path)?;
        }

        // 4. Explicit human approval required.
        if params.get("human_approved").and_then(Value::as_bool) != Some(true) {
            return Err("human_denied:explicit_confirmation_required".into());
        }

        // 5. Required scope fields.
        let action = required_non_empty_string(params, "action", "bad_args:missing_action")?;
        let target = required_non_empty_string(params, "target", "bad_args:missing_target")?;
        let surface = opt_non_empty_string_default(params, "surface", "browser")?;

        // 6. Validate and cap TTL.
        let ttl_ms = match params.get("ttl_ms") {
            None | Some(Value::Null) => TIER_B_TOKEN_TTL_DEFAULT_MS,
            Some(Value::Number(n)) => match n.as_u64() {
                Some(v) if v > 0 => v.min(TIER_B_TOKEN_TTL_MAX_MS),
                _ => return Err("bad_args:invalid_ttl_ms".into()),
            },
            Some(_) => return Err("bad_args:invalid_ttl_ms".into()),
        };

        // 7. Generate scope hash and single-use token.
        let scope_hash = compute_scope_hash(action, target, surface);
        let token = self.next_token(&scope_hash);
        let expires_at_instant = Instant::now() + Duration::from_millis(ttl_ms);
        let expires_at_ms = now_epoch_ms().saturating_add(ttl_ms);

        // 8. Store record.
        self.active_tokens.insert(
            token.clone(),
            TierBTokenRecord {
                scope_hash: scope_hash.clone(),
                expires_at_instant,
            },
        );

        // 9. Return confirmation receipt.
        Ok(json!({
            "tier": "TIER_B",
            "authorized": true,
            "token": token,
            "scope_hash": scope_hash,
            "expires_at_ms": expires_at_ms,
            "ttl_ms": ttl_ms,
            "single_use": true,
        }))
    }

    pub fn tier_b_actuate(
        &mut self,
        params: &Value,
        kill_switch_engaged: bool,
        daemon_dry_run: bool,
    ) -> Result<Value, String> {
        let started = Instant::now();

        // 1. Kill switch.
        if kill_switch_engaged {
            return Err("kill_switch_engaged".into());
        }

        // 2. Validate token format and scope arguments.
        let token = match params.get("token").and_then(Value::as_str) {
            Some(t) if !t.trim().is_empty() && t.trim().starts_with("tb1_") => t.trim(),
            _ => return Err("tier_b_token_invalid".into()),
        };
        let action = required_non_empty_string(params, "action", "bad_args:missing_action")?;
        let target = required_non_empty_string(params, "target", "bad_args:missing_target")?;
        let surface = opt_non_empty_string_default(params, "surface", "browser")?;
        let desktop_tier = opt_non_empty_string_default(params, "desktop_tier", "isolated_hdesk")?;
        let desktop_name = opt_string(params, "desktop_name");
        let hwnd = params.get("hwnd").and_then(Value::as_u64);
        let dry_run = params
            .get("dry_run")
            .and_then(Value::as_bool)
            .unwrap_or(false);

        // 3. Anti-CAPTCHA / anti-bot check.
        for field in [action, target, surface] {
            if contains_anti_bot_pattern(field) {
                return Err("anti_bot_bypass_forbidden".into());
            }
        }

        // 4. Hard privacy rail on output_path if provided.
        if let Some(output_path) = params.get("output_path").and_then(Value::as_str) {
            validate_private_output_path(output_path)?;
        }

        // 5. Token lookup and single-use consumption.
        if self.consumed_or_revoked_tokens.contains(token) {
            return Err("tier_b_token_replayed".into());
        }

        let expected_scope = compute_scope_hash(action, target, surface);
        let (is_expired, scope_matches) = match self.active_tokens.get(token) {
            None => return Err("tier_b_token_invalid".into()),
            Some(rec) => (
                Instant::now() >= rec.expires_at_instant,
                rec.scope_hash == expected_scope,
            ),
        };

        if is_expired {
            self.active_tokens.remove(token);
            return Err("tier_b_token_expired".into());
        }
        if !scope_matches {
            return Err("tier_b_scope_mismatch".into());
        }

        // Valid: consume token permanently.
        self.active_tokens.remove(token);
        self.consumed_or_revoked_tokens.insert(token.to_string());

        let effective_dry_run = dry_run || daemon_dry_run;
        let latency_ms = started.elapsed().as_secs_f64() * 1000.0;

        // 6. Return execution receipt.
        Ok(json!({
            "tier": "TIER_B",
            "authorized": true,
            "executed": !effective_dry_run,
            "token_consumed": true,
            "scope_hash": expected_scope,
            "execution_kind": "local_zero_cost",
            "latency_ms": latency_ms,
            "receipt": {
                "action": action,
                "target": target,
                "surface": surface,
                "desktop_tier": desktop_tier,
                "desktop_name": desktop_name,
                "hwnd": hwnd,
                "dry_run": effective_dry_run,
            }
        }))
    }

    pub fn tier_b_revoke(&mut self, params: &Value) -> Result<Value, String> {
        let token = required_non_empty_string(params, "token", "bad_args:missing_token")?;
        if self.active_tokens.remove(token).is_some() {
            self.consumed_or_revoked_tokens.insert(token.to_string());
            Ok(json!({ "revoked": true }))
        } else {
            Ok(json!({ "revoked": false }))
        }
    }

    pub fn validate_input_batch(
        &mut self,
        items: &[Value],
        kill_switch_engaged: bool,
    ) -> Result<(), String> {
        if kill_switch_engaged {
            return Err("kill_switch_engaged".into());
        }
        if items.is_empty() {
            return Err("bad_args:empty_input_batch".into());
        }
        for item in items {
            self.tier_a_actuate(item, kill_switch_engaged, true)
                .map(|_| ())?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::thread;

    fn make_temp_dir(label: &str) -> PathBuf {
        let unique = format!(
            "fractalpus_tier_contract_test_{}_{}_{}",
            label,
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        );
        let dir = std::env::temp_dir().join(unique);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn contract_info_exposes_all_ops_and_constants() {
        let engine = TierContractEngine::new();
        let info = engine.contract_info();
        assert_eq!(info["contract_version"], TIER_CONTRACT_VERSION);
        assert_eq!(info["protocol"], TIER_CONTRACT_PROTOCOL);
        assert_eq!(info["v"], TIER_CONTRACT_IPC_VERSION);
        assert_eq!(info["fail_closed"], true);
        assert_eq!(info["tier_b_token_ttl_max_ms"], TIER_B_TOKEN_TTL_MAX_MS);
        let ops: Vec<&str> = info["ops"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap())
            .collect();
        assert_eq!(ops.len(), TIER_CONTRACT_OPS.len());
        assert_eq!(ops.as_slice(), TIER_CONTRACT_OPS);
    }

    #[test]
    fn tier_a_allows_safe_actions_and_respects_dry_run() {
        let mut engine = TierContractEngine::new();
        let res = engine
            .tier_a_actuate(
                &json!({
                    "action": "click",
                    "target": "display_info_panel",
                    "surface": "desktop",
                    "hwnd": 42
                }),
                false,
                false,
            )
            .unwrap();
        assert_eq!(res["tier"], "TIER_A");
        assert_eq!(res["authorized"], true);
        assert_eq!(res["executed"], true);
        assert_eq!(res["rule_id"], "tier_a_allowlist");
        assert_eq!(res["execution_kind"], "local_zero_cost");
        assert_eq!(res["receipt"]["hwnd"], 42);
        assert_eq!(res["receipt"]["dry_run"], false);

        // Daemon dry-run disables execution.
        let res_dry = engine
            .tier_a_actuate(&json!({"action": "scroll", "target": "list"}), false, true)
            .unwrap();
        assert_eq!(res_dry["executed"], false);
        assert_eq!(res_dry["receipt"]["dry_run"], true);

        // Per-request dry-run disables execution.
        let res_req_dry = engine
            .tier_a_actuate(
                &json!({"action": "noop", "dry_run": true}),
                false,
                false,
            )
            .unwrap();
        assert_eq!(res_req_dry["executed"], false);
        assert_eq!(res_req_dry["receipt"]["dry_run"], true);
    }

    #[test]
    fn tier_a_no_false_positive_on_display_word() {
        let mut engine = TierContractEngine::new();
        let res = engine
            .tier_a_actuate(
                &json!({"action": "inspect", "target": "display_settings"}),
                false,
                false,
            )
            .unwrap();
        assert_eq!(res["authorized"], true);
    }

    #[test]
    fn tier_a_blocks_denylist_categories() {
        let mut engine = TierContractEngine::new();
        assert_eq!(
            engine
                .tier_a_actuate(
                    &json!({"action": "click", "target": "checkout_pay_button"}),
                    false,
                    false
                )
                .unwrap_err(),
            "tier_b_required:payment_or_transfer"
        );
        assert_eq!(
            engine
                .tier_a_actuate(
                    &json!({"action": "type", "target": "password_field"}),
                    false,
                    false
                )
                .unwrap_err(),
            "tier_b_required:auth_or_mfa"
        );
        assert_eq!(
            engine
                .tier_a_actuate(
                    &json!({"action": "click", "target": "send_email_btn"}),
                    false,
                    false
                )
                .unwrap_err(),
            "tier_b_required:external_communication"
        );
        assert_eq!(
            engine
                .tier_a_actuate(
                    &json!({"action": "force_push", "target": "main"}),
                    false,
                    false
                )
                .unwrap_err(),
            "tier_b_required:destructive_mutation"
        );
        assert_eq!(
            engine
                .tier_a_actuate(
                    &json!({"action": "launch_rocket", "target": "pad1"}),
                    false,
                    false
                )
                .unwrap_err(),
            "tier_b_required:unknown_external_mutation"
        );
    }

    #[test]
    fn tier_a_foreground_copilot_requires_arming() {
        let mut engine = TierContractEngine::new();
        assert_eq!(
            engine
                .tier_a_actuate(
                    &json!({
                        "action": "click",
                        "target": "ok_button",
                        "desktop_tier": "foreground_copilot"
                    }),
                    false,
                    false
                )
                .unwrap_err(),
            "tier_b_required:foreground_copilot_unarmed"
        );

        let armed = engine
            .tier_a_actuate(
                &json!({
                    "action": "click",
                    "target": "ok_button",
                    "desktop_tier": "foreground_copilot",
                    "arm_foreground_copilot": true
                }),
                false,
                false,
            )
            .unwrap();
        assert_eq!(armed["authorized"], true);
        assert_eq!(armed["receipt"]["desktop_tier"], "foreground_copilot");
    }

    #[test]
    fn tier_a_kill_switch_and_anti_bot_checks() {
        let mut engine = TierContractEngine::new();
        assert_eq!(
            engine
                .tier_a_actuate(&json!({"action": "click"}), true, false)
                .unwrap_err(),
            "kill_switch_engaged"
        );
        assert_eq!(
            engine
                .tier_a_actuate(
                    &json!({"action": "click", "target": "recaptcha_checkbox"}),
                    false,
                    false
                )
                .unwrap_err(),
            "anti_bot_bypass_forbidden"
        );
        assert_eq!(
            engine
                .tier_a_actuate(
                    &json!({"action": "solve_turnstile", "target": "frame"}),
                    false,
                    false
                )
                .unwrap_err(),
            "anti_bot_bypass_forbidden"
        );
        assert_eq!(
            engine
                .tier_a_actuate(
                    &json!({
                        "action": "click",
                        "target": "btn",
                        "challenge_type": "cloudflare challenge"
                    }),
                    false,
                    false
                )
                .unwrap_err(),
            "anti_bot_bypass_forbidden"
        );
    }

    #[test]
    fn privacy_validator_blocks_git_dir_worktree_file_traversal_unc_and_relative() {
        assert_eq!(
            validate_private_output_path("").unwrap_err(),
            "privacy_violation:empty_or_nul"
        );
        assert_eq!(
            validate_private_output_path("foo\0bar").unwrap_err(),
            "privacy_violation:empty_or_nul"
        );
        assert_eq!(
            validate_private_output_path(r"\\server\share\out.png").unwrap_err(),
            "privacy_violation:unc_blocked"
        );
        assert_eq!(
            validate_private_output_path("//server/share/out.png").unwrap_err(),
            "privacy_violation:unc_blocked"
        );
        assert_eq!(
            validate_private_output_path("relative/out.png").unwrap_err(),
            "privacy_violation:relative_blocked"
        );

        let base = make_temp_dir("privacy");

        // Regular .git directory
        let repo_dir = base.join("repo");
        fs::create_dir_all(repo_dir.join(".git")).unwrap();
        let nested_capture = repo_dir.join("sub").join("shot.ghost-hands-capture.png");
        assert!(is_inside_git_repo_or_worktree(&nested_capture));
        assert_eq!(
            validate_private_output_path(nested_capture.to_str().unwrap()).unwrap_err(),
            "privacy_violation:inside_git_repo_or_worktree"
        );

        // Traversal check
        let traversal = base.join("outside").join("..").join("shot.png");
        assert_eq!(
            validate_private_output_path(traversal.to_str().unwrap()).unwrap_err(),
            "privacy_violation:traversal_blocked"
        );

        // Git worktree with `.git` regular file
        let wt_dir = base.join("worktree");
        fs::create_dir_all(&wt_dir).unwrap();
        fs::write(wt_dir.join(".git"), "gitdir: /somewhere/else\n").unwrap();
        let wt_capture = wt_dir.join("sub").join("frame.ghost-hands-capture.png");
        assert!(is_inside_git_repo_or_worktree(&wt_capture));
        assert_eq!(
            validate_private_output_path(wt_capture.to_str().unwrap()).unwrap_err(),
            "privacy_violation:inside_git_repo_or_worktree"
        );

        // Clean external path outside any git repo
        let clean_path = base.join("clean_out").join("shot.png");
        if !is_inside_git_repo_or_worktree(&base) {
            assert!(validate_private_output_path(clean_path.to_str().unwrap()).is_ok());
        }

        // Verify tier_a_actuate propagates privacy errors
        let mut engine = TierContractEngine::new();
        assert_eq!(
            engine
                .tier_a_actuate(
                    &json!({
                        "action": "screenshot",
                        "target": "screen",
                        "output_path": wt_capture.to_str().unwrap()
                    }),
                    false,
                    false
                )
                .unwrap_err(),
            "privacy_violation:inside_git_repo_or_worktree"
        );

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn tier_b_confirm_denies_without_human_and_blocks_anti_bot_even_when_approved() {
        let mut engine = TierContractEngine::new();
        assert_eq!(
            engine
                .tier_b_confirm(
                    &json!({
                        "action": "pay",
                        "target": "invoice_1",
                        "surface": "browser",
                        "human_approved": false
                    }),
                    false
                )
                .unwrap_err(),
            "human_denied:explicit_confirmation_required"
        );
        assert_eq!(
            engine
                .tier_b_confirm(
                    &json!({
                        "action": "click",
                        "target": "hcaptcha_box",
                        "surface": "browser",
                        "human_approved": true
                    }),
                    false
                )
                .unwrap_err(),
            "anti_bot_bypass_forbidden"
        );
        assert_eq!(
            engine
                .tier_b_confirm(
                    &json!({
                        "action": "click",
                        "target": "continue",
                        "surface": "browser",
                        "challenge_type": "human_verification",
                        "human_approved": true
                    }),
                    false
                )
                .unwrap_err(),
            "anti_bot_bypass_forbidden"
        );
    }

    #[test]
    fn tier_b_lifecycle_ttl_cap_scope_mismatch_single_use_and_replay() {
        let mut engine = TierContractEngine::new();

        // Issue token with oversized TTL; verify capped at 60_000.
        let confirm = engine
            .tier_b_confirm(
                &json!({
                    "action": "pay",
                    "target": "invoice_42",
                    "surface": "browser",
                    "human_approved": true,
                    "ttl_ms": 999_999
                }),
                false,
            )
            .unwrap();
        assert_eq!(confirm["tier"], "TIER_B");
        assert_eq!(confirm["authorized"], true);
        assert_eq!(confirm["ttl_ms"], TIER_B_TOKEN_TTL_MAX_MS);
        assert_eq!(confirm["single_use"], true);
        let token = confirm["token"].as_str().unwrap().to_string();
        assert!(token.starts_with("tb1_"));

        // Scope mismatch must NOT consume the token.
        assert_eq!(
            engine
                .tier_b_actuate(
                    &json!({
                        "token": token,
                        "action": "pay",
                        "target": "invoice_999",
                        "surface": "browser"
                    }),
                    false,
                    false
                )
                .unwrap_err(),
            "tier_b_scope_mismatch"
        );

        // Matching scope succeeds and consumes the token.
        let act = engine
            .tier_b_actuate(
                &json!({
                    "token": token,
                    "action": "pay",
                    "target": "invoice_42",
                    "surface": "browser"
                }),
                false,
                false,
            )
            .unwrap();
        assert_eq!(act["tier"], "TIER_B");
        assert_eq!(act["authorized"], true);
        assert_eq!(act["executed"], true);
        assert_eq!(act["token_consumed"], true);
        assert_eq!(act["execution_kind"], "local_zero_cost");

        // Replaying the consumed token fails closed.
        assert_eq!(
            engine
                .tier_b_actuate(
                    &json!({
                        "token": token,
                        "action": "pay",
                        "target": "invoice_42",
                        "surface": "browser"
                    }),
                    false,
                    false
                )
                .unwrap_err(),
            "tier_b_token_replayed"
        );

        // Invalid token format fails closed.
        assert_eq!(
            engine
                .tier_b_actuate(
                    &json!({
                        "token": "bad_token",
                        "action": "pay",
                        "target": "invoice_42",
                        "surface": "browser"
                    }),
                    false,
                    false
                )
                .unwrap_err(),
            "tier_b_token_invalid"
        );
    }

    #[test]
    fn tier_b_expiry_and_revoke() {
        let mut engine = TierContractEngine::new();

        // Short TTL expiry
        let c1 = engine
            .tier_b_confirm(
                &json!({
                    "action": "delete",
                    "target": "temp_item",
                    "surface": "desktop",
                    "human_approved": true,
                    "ttl_ms": 15
                }),
                false,
            )
            .unwrap();
        let t1 = c1["token"].as_str().unwrap().to_string();
        thread::sleep(Duration::from_millis(30));
        assert_eq!(
            engine
                .tier_b_actuate(
                    &json!({
                        "token": t1,
                        "action": "delete",
                        "target": "temp_item",
                        "surface": "desktop"
                    }),
                    false,
                    false
                )
                .unwrap_err(),
            "tier_b_token_expired"
        );

        // Explicit revoke
        let c2 = engine
            .tier_b_confirm(
                &json!({
                    "action": "delete",
                    "target": "temp_item_2",
                    "surface": "desktop",
                    "human_approved": true
                }),
                false,
            )
            .unwrap();
        let t2 = c2["token"].as_str().unwrap().to_string();
        assert_eq!(
            engine.tier_b_revoke(&json!({"token": t2})).unwrap()["revoked"],
            true
        );
        assert_eq!(
            engine.tier_b_revoke(&json!({"token": t2})).unwrap()["revoked"],
            false
        );
        assert_eq!(
            engine
                .tier_b_actuate(
                    &json!({
                        "token": t2,
                        "action": "delete",
                        "target": "temp_item_2",
                        "surface": "desktop"
                    }),
                    false,
                    false
                )
                .unwrap_err(),
            "tier_b_token_replayed"
        );
    }

    #[test]
    fn tier_b_confirm_and_actuate_enforce_privacy_and_kill_switch() {
        let mut engine = TierContractEngine::new();
        let base = make_temp_dir("tb_privacy");
        let repo_dir = base.join("repo");
        fs::create_dir_all(repo_dir.join(".git")).unwrap();
        let bad_path = repo_dir.join("out.ghost-hands-capture.png");

        assert_eq!(
            engine
                .tier_b_confirm(
                    &json!({
                        "action": "pay",
                        "target": "checkout",
                        "human_approved": true,
                        "output_path": bad_path.to_str().unwrap()
                    }),
                    false
                )
                .unwrap_err(),
            "privacy_violation:inside_git_repo_or_worktree"
        );
        assert_eq!(
            engine
                .tier_b_confirm(
                    &json!({
                        "action": "pay",
                        "target": "checkout",
                        "human_approved": true
                    }),
                    true
                )
                .unwrap_err(),
            "kill_switch_engaged"
        );

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn validate_input_batch_fails_closed_on_empty_kill_switch_or_bad_item() {
        let mut engine = TierContractEngine::new();

        // Valid batch passes.
        assert!(engine
            .validate_input_batch(
                &[
                    json!({"action": "click", "target": "ok_button"}),
                    json!({"action": "type", "target": "search_box"}),
                ],
                false
            )
            .is_ok());

        // Empty batch fails closed.
        assert_eq!(
            engine.validate_input_batch(&[], false).unwrap_err(),
            "bad_args:empty_input_batch"
        );

        // Kill switch fails closed.
        assert_eq!(
            engine
                .validate_input_batch(&[json!({"action": "click", "target": "ok_button"})], true)
                .unwrap_err(),
            "kill_switch_engaged"
        );

        // Single bad item fails the entire batch.
        for (bad_item, expected_err) in [
            (
                json!({"action": "click", "target": "recaptcha_checkbox"}),
                "anti_bot_bypass_forbidden",
            ),
            (
                json!({"action": "click", "target": "checkout_pay_button"}),
                "tier_b_required:payment_or_transfer",
            ),
            (
                json!({"action": "type", "target": "password_field"}),
                "tier_b_required:auth_or_mfa",
            ),
            (
                json!({"action": "force_push", "target": "main"}),
                "tier_b_required:destructive_mutation",
            ),
            (
                json!({"action": "screenshot", "output_path": "relative/out.png"}),
                "privacy_violation:relative_blocked",
            ),
        ] {
            let err = engine
                .validate_input_batch(
                    &[json!({"action": "click", "target": "safe_btn"}), bad_item],
                    false,
                )
                .unwrap_err();
            assert_eq!(err, expected_err);
        }
    }
}
