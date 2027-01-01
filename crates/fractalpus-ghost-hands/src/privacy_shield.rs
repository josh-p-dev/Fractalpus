//! Pixel-level privacy capture shield for Ghost Hands.
//!
//! Applies fail-closed solid `#000000FF` blackout over sensitive windows
//! (password managers, 2FA authenticators, banking/auth origins, OS credential
//! prompts, and enterprise deny patterns) and recursively scrubs password field
//! values in accessibility trees before anything reaches a vision model.

use serde::{Deserialize, Serialize};
use serde_json::Value;

/// Replacement token for scrubbed password/secret accessibility values.
pub const REDACTED_PASSWORD_PLACEHOLDER: &str = "[REDACTED_PASSWORD]";

/// Solid opaque black RGBA pixel (`#000000FF`). Never use Gaussian blur.
pub const BLACKOUT_RGBA: [u8; 4] = [0x00, 0x00, 0x00, 0xFF];

/// Screen-space rectangle using signed `i32` coordinates so off-screen and
/// negative-origin windows can be represented directly without underflow.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScreenRect {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}

impl ScreenRect {
    pub const fn new(x: i32, y: i32, width: i32, height: i32) -> Self {
        Self {
            x,
            y,
            width,
            height,
        }
    }
}

/// Metadata describing an observed window prior to vision capture.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct WindowMeta {
    pub process: String,
    pub window_class: String,
    pub title: String,
    #[serde(default)]
    pub url_origin: Option<String>,
    pub bounds: ScreenRect,
}

impl WindowMeta {
    fn is_effectively_empty(&self) -> bool {
        self.process.trim().is_empty()
            && self.window_class.trim().is_empty()
            && self.title.trim().is_empty()
            && self
                .url_origin
                .as_deref()
                .map(str::trim)
                .unwrap_or("")
                .is_empty()
    }
}

/// Classification outcome for a single window.
///
/// `reason` is always a static/redacted category tag and never contains raw
/// window title text or secret values.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SensitivityMatch {
    pub reason: String,
}

/// Configurable privacy shield policy.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PrivacyPolicy {
    #[serde(default)]
    pub enterprise_deny_patterns: Vec<String>,
}

impl Default for PrivacyPolicy {
    fn default() -> Self {
        Self {
            enterprise_deny_patterns: Vec::new(),
        }
    }
}

const PASSWORD_MANAGER_PATTERNS: &[&str] = &[
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "dashlane",
    "keychain",
    "nordpass",
    "enpass",
    "proton pass",
];

const TWO_FA_PATTERNS: &[&str] = &[
    "authy",
    "yubikey",
    "yubico authenticator",
    "google authenticator",
    "duo mobile",
    "duo security",
    "totp",
    "2fa",
    "one-time password",
];

const OS_CREDENTIAL_PROMPT_PATTERNS: &[&str] = &[
    "credentialuibroker",
    "winlogon",
    "uac",
    "user account control",
    "securityagent",
    "polkit",
    "gnome-keyring",
    "kwallet",
    "consent.exe",
];

const BANKING_AUTH_ORIGIN_PATTERNS: &[&str] = &[
    "bank",
    "chase.com",
    "wellsfargo.com",
    "bankofamerica.com",
    "citi.com",
    "capitalone.com",
    "paypal.com",
    "stripe.com/login",
    "login.",
    "signin.",
    "auth.",
    "sso.",
    "accounts.google.com",
    "login.microsoftonline.com",
    "auth0.com",
    "okta.com",
];

impl PrivacyPolicy {
    pub fn with_enterprise_deny_patterns(patterns: Vec<String>) -> Self {
        Self {
            enterprise_deny_patterns: patterns,
        }
    }

    /// Fail-closed sensitive-window matcher.
    ///
    /// Returns `Some(SensitivityMatch)` if metadata is missing/empty or matches
    /// any built-in or enterprise deny rule. The returned `reason` tag never
    /// echoes raw window titles or secret text.
    pub fn classify_window(&self, meta: &WindowMeta) -> Option<SensitivityMatch> {
        if meta.is_effectively_empty() {
            return Some(SensitivityMatch {
                reason: "missing_window_metadata_fail_closed".to_string(),
            });
        }

        let proc_lc = meta.process.to_ascii_lowercase();
        let class_lc = meta.window_class.to_ascii_lowercase();
        let title_lc = meta.title.to_ascii_lowercase();
        let origin_lc = meta
            .url_origin
            .as_deref()
            .unwrap_or("")
            .to_ascii_lowercase();

        for pat in PASSWORD_MANAGER_PATTERNS {
            if proc_lc.contains(pat) || class_lc.contains(pat) || title_lc.contains(pat) {
                return Some(SensitivityMatch {
                    reason: format!("password_manager:{pat}"),
                });
            }
        }

        for pat in TWO_FA_PATTERNS {
            if proc_lc.contains(pat) || class_lc.contains(pat) || title_lc.contains(pat) {
                return Some(SensitivityMatch {
                    reason: format!("two_factor_auth:{pat}"),
                });
            }
        }

        for pat in OS_CREDENTIAL_PROMPT_PATTERNS {
            if proc_lc.contains(pat) || class_lc.contains(pat) || title_lc.contains(pat) {
                return Some(SensitivityMatch {
                    reason: format!("os_credential_prompt:{pat}"),
                });
            }
        }

        if !origin_lc.is_empty() {
            for pat in BANKING_AUTH_ORIGIN_PATTERNS {
                if origin_lc.contains(pat) {
                    return Some(SensitivityMatch {
                        reason: format!("banking_or_auth_origin:{pat}"),
                    });
                }
            }
        }

        for (idx, raw_pat) in self.enterprise_deny_patterns.iter().enumerate() {
            let pat = raw_pat.trim().to_ascii_lowercase();
            if pat.is_empty() {
                continue;
            }
            if proc_lc.contains(&pat)
                || class_lc.contains(&pat)
                || title_lc.contains(&pat)
                || origin_lc.contains(&pat)
            {
                return Some(SensitivityMatch {
                    reason: format!("enterprise_deny_rule:{idx}"),
                });
            }
        }

        None
    }
}

/// Structured, secret-free audit receipt produced after applying the shield.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PrivacyMaskReceipt {
    pub masked_region_count: usize,
    pub blacked_out_pixels: u64,
    pub redacted_ax_nodes: usize,
    pub matched_reasons: Vec<String>,
    pub solid_blackout_only: bool,
}

impl Default for PrivacyMaskReceipt {
    fn default() -> Self {
        Self {
            masked_region_count: 0,
            blacked_out_pixels: 0,
            redacted_ax_nodes: 0,
            matched_reasons: Vec::new(),
            solid_blackout_only: true,
        }
    }
}

/// Mutable view over a tightly packed RGBA8 framebuffer (`4` bytes per pixel).
pub struct RgbaFrame<'a> {
    pub origin_x: i32,
    pub origin_y: i32,
    pub width: u32,
    pub height: u32,
    pub pixels: &'a mut [u8],
}

impl<'a> RgbaFrame<'a> {
    pub fn new(
        origin_x: i32,
        origin_y: i32,
        width: u32,
        height: u32,
        pixels: &'a mut [u8],
    ) -> Self {
        Self {
            origin_x,
            origin_y,
            width,
            height,
            pixels,
        }
    }

    /// Blacks out `rect` in-place using solid `#000000FF`.
    ///
    /// Returns the number of pixels actually blacked out. All coordinate math is
    /// performed in `i64` to guarantee overflow-safe clamping with zero panics
    /// for negative origins, partial overlaps, zero/negative dimensions, or
    /// `i32::MIN`/`i32::MAX` bounds. Surrounding pixels are untouched.
    pub fn blackout_rect(&mut self, rect: ScreenRect) -> u64 {
        if rect.width <= 0 || rect.height <= 0 || self.width == 0 || self.height == 0 {
            return 0;
        }

        let expected_len = (self.width as usize)
            .saturating_mul(self.height as usize)
            .saturating_mul(4);
        if self.pixels.len() < expected_len {
            return 0;
        }

        let fx0 = self.origin_x as i64;
        let fy0 = self.origin_y as i64;
        let fx1 = fx0 + self.width as i64;
        let fy1 = fy0 + self.height as i64;

        let rx0 = rect.x as i64;
        let ry0 = rect.y as i64;
        let rx1 = rx0 + rect.width as i64;
        let ry1 = ry0 + rect.height as i64;

        let cx0 = rx0.max(fx0);
        let cy0 = ry0.max(fy0);
        let cx1 = rx1.min(fx1);
        let cy1 = ry1.min(fy1);

        if cx0 >= cx1 || cy0 >= cy1 {
            return 0;
        }

        let local_x0 = (cx0 - fx0) as usize;
        let local_y0 = (cy0 - fy0) as usize;
        let local_x1 = (cx1 - fx0) as usize;
        let local_y1 = (cy1 - fy0) as usize;

        let stride = (self.width as usize) * 4;
        let mut count: u64 = 0;

        for y in local_y0..local_y1 {
            let row_start = y * stride;
            for x in local_x0..local_x1 {
                let idx = row_start + x * 4;
                self.pixels[idx..idx + 4].copy_from_slice(&BLACKOUT_RGBA);
                count += 1;
            }
        }

        count
    }
}

/// Applies the privacy policy to all observed windows in `frame` and returns a
/// secret-free `PrivacyMaskReceipt`.
pub fn apply_window_blackouts(
    frame: &mut RgbaFrame<'_>,
    windows: &[WindowMeta],
    policy: &PrivacyPolicy,
) -> PrivacyMaskReceipt {
    let mut receipt = PrivacyMaskReceipt::default();

    for win in windows {
        if let Some(hit) = policy.classify_window(win) {
            let blacked = frame.blackout_rect(win.bounds);
            receipt.masked_region_count += 1;
            receipt.blacked_out_pixels = receipt.blacked_out_pixels.saturating_add(blacked);
            receipt.matched_reasons.push(hit.reason);
        }
    }

    receipt
}

/// Recursively scrubs password/secret values in a serialized accessibility tree
/// (`serde_json::Value`).
///
/// Detects:
/// - `is_password == true`
/// - `IsPassword == true`
/// - `role == "AXSecureTextField"` (or `Role == "AXSecureTextField"`)
///
/// Replaces `value`, `text`, and `secret_value` (when present) with
/// `"[REDACTED_PASSWORD]"`. Returns the count of redacted nodes.
pub fn scrub_ax_value_tree(node: &mut Value) -> usize {
    let mut redacted = 0usize;

    match node {
        Value::Object(map) => {
            let is_password = map
                .get("is_password")
                .and_then(Value::as_bool)
                .unwrap_or(false)
                || map
                    .get("IsPassword")
                    .and_then(Value::as_bool)
                    .unwrap_or(false)
                || map
                    .get("role")
                    .and_then(Value::as_str)
                    .map(|r| r == "AXSecureTextField")
                    .unwrap_or(false)
                || map
                    .get("Role")
                    .and_then(Value::as_str)
                    .map(|r| r == "AXSecureTextField")
                    .unwrap_or(false);

            if is_password {
                let mut touched = false;
                for key in ["value", "text", "secret_value"] {
                    if map.contains_key(key) {
                        map.insert(
                            key.to_string(),
                            Value::String(REDACTED_PASSWORD_PLACEHOLDER.to_string()),
                        );
                        touched = true;
                    }
                }
                if touched {
                    redacted += 1;
                }
            }

            for val in map.values_mut() {
                redacted += scrub_ax_value_tree(val);
            }
        }
        Value::Array(items) => {
            for item in items {
                redacted += scrub_ax_value_tree(item);
            }
        }
        _ => {}
    }

    redacted
}

/// Typed accessibility node helper for callers that construct trees in Rust.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AxNode {
    pub role: String,
    #[serde(default)]
    pub is_password: bool,
    #[serde(default)]
    pub value: Option<String>,
    #[serde(default)]
    pub text: Option<String>,
    #[serde(default)]
    pub children: Vec<AxNode>,
}

impl AxNode {
    /// Recursively scrubs password values in-place and returns the number of
    /// redacted nodes.
    pub fn scrub_passwords(&mut self) -> usize {
        let mut redacted = 0usize;
        if self.is_password || self.role == "AXSecureTextField" {
            let mut touched = false;
            if self.value.is_some() {
                self.value = Some(REDACTED_PASSWORD_PLACEHOLDER.to_string());
                touched = true;
            }
            if self.text.is_some() {
                self.text = Some(REDACTED_PASSWORD_PLACEHOLDER.to_string());
                touched = true;
            }
            if touched {
                redacted += 1;
            }
        }
        for child in &mut self.children {
            redacted += child.scrub_passwords();
        }
        redacted
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn make_filled_frame_buf(w: u32, h: u32, fill: [u8; 4]) -> Vec<u8> {
        let mut buf = Vec::with_capacity((w as usize) * (h as usize) * 4);
        for _ in 0..(w * h) {
            buf.extend_from_slice(&fill);
        }
        buf
    }

    fn get_pixel(buf: &[u8], w: u32, x: u32, y: u32) -> [u8; 4] {
        let idx = ((y * w + x) * 4) as usize;
        [buf[idx], buf[idx + 1], buf[idx + 2], buf[idx + 3]]
    }

    #[test]
    fn blackout_rect_zeroes_rgb_keeps_alpha_ff_and_preserves_surroundings() {
        let bg = [0x11, 0x22, 0x33, 0xEE];
        let mut buf = make_filled_frame_buf(10, 10, bg);
        let mut frame = RgbaFrame::new(0, 0, 10, 10, &mut buf);

        let blacked = frame.blackout_rect(ScreenRect::new(2, 3, 4, 2));
        assert_eq!(blacked, 8);

        for y in 0..10 {
            for x in 0..10 {
                let px = get_pixel(frame.pixels, 10, x, y);
                if (2..6).contains(&x) && (3..5).contains(&y) {
                    assert_eq!(px, [0x00, 0x00, 0x00, 0xFF]);
                } else {
                    assert_eq!(px, bg);
                }
            }
        }
    }

    #[test]
    fn blackout_rect_handles_adversarial_coordinates_without_panic() {
        let bg = [0xAA, 0xBB, 0xCC, 0xDD];
        let mut buf = make_filled_frame_buf(10, 10, bg);
        let mut frame = RgbaFrame::new(0, 0, 10, 10, &mut buf);

        // Negative origin partially overlapping top-left 2x2.
        assert_eq!(frame.blackout_rect(ScreenRect::new(-50, -20, 52, 22)), 4);
        assert_eq!(get_pixel(frame.pixels, 10, 0, 0), BLACKOUT_RGBA);
        assert_eq!(get_pixel(frame.pixels, 10, 1, 1), BLACKOUT_RGBA);
        assert_eq!(get_pixel(frame.pixels, 10, 2, 0), bg);

        // Partially off-screen right/bottom edge.
        assert_eq!(frame.blackout_rect(ScreenRect::new(8, 8, 50, 50)), 4);
        assert_eq!(get_pixel(frame.pixels, 10, 9, 9), BLACKOUT_RGBA);
        assert_eq!(get_pixel(frame.pixels, 10, 7, 9), bg);

        // Completely off-screen.
        assert_eq!(frame.blackout_rect(ScreenRect::new(100, 100, 20, 20)), 0);
        assert_eq!(frame.blackout_rect(ScreenRect::new(-100, -100, 20, 20)), 0);

        // Zero and negative dimensions.
        assert_eq!(frame.blackout_rect(ScreenRect::new(3, 3, 0, 5)), 0);
        assert_eq!(frame.blackout_rect(ScreenRect::new(3, 3, 5, 0)), 0);
        assert_eq!(frame.blackout_rect(ScreenRect::new(3, 3, -5, 5)), 0);
        assert_eq!(frame.blackout_rect(ScreenRect::new(3, 3, 5, -5)), 0);

        // Integer overflow extremes.
        assert_eq!(
            frame.blackout_rect(ScreenRect::new(i32::MIN, i32::MIN, i32::MAX, i32::MAX)),
            0
        );
        assert_eq!(
            frame.blackout_rect(ScreenRect::new(i32::MAX, i32::MAX, i32::MAX, i32::MAX)),
            0
        );
    }

    #[test]
    fn sensitive_window_matcher_classifies_all_categories_and_fails_closed() {
        let policy = PrivacyPolicy::with_enterprise_deny_patterns(vec!["AcmeVault".to_string()]);
        let rect = ScreenRect::new(0, 0, 100, 100);

        let cases = [
            (
                WindowMeta {
                    process: "1Password.exe".into(),
                    window_class: "Chrome_WidgetWin_1".into(),
                    title: "My Secret Vault Password".into(),
                    url_origin: None,
                    bounds: rect,
                },
                true,
                "password_manager:1password",
            ),
            (
                WindowMeta {
                    process: "Authy Desktop".into(),
                    window_class: "Electron".into(),
                    title: "6-digit code 123456".into(),
                    url_origin: None,
                    bounds: rect,
                },
                true,
                "two_factor_auth:authy",
            ),
            (
                WindowMeta {
                    process: "chrome.exe".into(),
                    window_class: "Chrome_WidgetWin_1".into(),
                    title: "Account Summary".into(),
                    url_origin: Some("https://online.chase.com".into()),
                    bounds: rect,
                },
                true,
                "banking_or_auth_origin:chase.com",
            ),
            (
                WindowMeta {
                    process: "CredentialUIBroker.exe".into(),
                    window_class: "Credential Dialog Xaml Host".into(),
                    title: "Windows Security".into(),
                    url_origin: None,
                    bounds: rect,
                },
                true,
                "os_credential_prompt:credentialuibroker",
            ),
            (
                WindowMeta {
                    process: "acme.exe".into(),
                    window_class: "MainWindow".into(),
                    title: "AcmeVault Production Secret".into(),
                    url_origin: None,
                    bounds: rect,
                },
                true,
                "enterprise_deny_rule:0",
            ),
            (
                WindowMeta {
                    process: " ".into(),
                    window_class: "".into(),
                    title: "".into(),
                    url_origin: None,
                    bounds: rect,
                },
                true,
                "missing_window_metadata_fail_closed",
            ),
            (
                WindowMeta {
                    process: "notepad.exe".into(),
                    window_class: "Notepad".into(),
                    title: "README.md - Notepad".into(),
                    url_origin: None,
                    bounds: rect,
                },
                false,
                "",
            ),
        ];

        for (meta, expected_sensitive, expected_reason) in cases {
            let hit = policy.classify_window(&meta);
            assert_eq!(hit.is_some(), expected_sensitive);
            if let Some(m) = hit {
                assert_eq!(m.reason, expected_reason);
                assert!(!m.reason.contains("My Secret Vault Password"));
                assert!(!m.reason.contains("123456"));
                assert!(!m.reason.contains("AcmeVault Production Secret"));
            }
        }
    }

    #[test]
    fn receipt_records_counts_and_reasons_without_raw_secrets() {
        let mut buf = make_filled_frame_buf(8, 8, [0x40, 0x50, 0x60, 0xFF]);
        let mut frame = RgbaFrame::new(0, 0, 8, 8, &mut buf);
        let secret_title = "SUPER_SECRET_RAW_TITLE_XYZ";
        let windows = vec![
            WindowMeta {
                process: "Bitwarden".into(),
                window_class: "App".into(),
                title: secret_title.into(),
                url_origin: None,
                bounds: ScreenRect::new(0, 0, 4, 4),
            },
            WindowMeta {
                process: "code.exe".into(),
                window_class: "Code".into(),
                title: "lib.rs".into(),
                url_origin: None,
                bounds: ScreenRect::new(4, 4, 4, 4),
            },
        ];

        let receipt = apply_window_blackouts(&mut frame, &windows, &PrivacyPolicy::default());
        assert_eq!(receipt.masked_region_count, 1);
        assert_eq!(receipt.blacked_out_pixels, 16);
        assert_eq!(receipt.redacted_ax_nodes, 0);
        assert!(receipt.solid_blackout_only);
        assert_eq!(receipt.matched_reasons, vec!["password_manager:bitwarden"]);

        let serialized = serde_json::to_string(&receipt).unwrap();
        assert!(!serialized.contains(secret_title));
    }

    #[test]
    fn scrub_ax_value_tree_redacts_password_fields_recursively() {
        let mut tree = json!({
            "role": "Window",
            "value": "keep-me",
            "children": [
                {
                    "role": "Edit",
                    "is_password": true,
                    "value": "hunter2",
                    "text": "hunter2"
                },
                {
                    "role": "Edit",
                    "IsPassword": true,
                    "secret_value": "topsecret"
                },
                {
                    "role": "AXSecureTextField",
                    "value": "macos-pass"
                },
                {
                    "role": "Text",
                    "value": "public-label"
                }
            ]
        });

        let redacted = scrub_ax_value_tree(&mut tree);
        assert_eq!(redacted, 3);
        assert_eq!(tree["value"], "keep-me");
        assert_eq!(tree["children"][0]["value"], REDACTED_PASSWORD_PLACEHOLDER);
        assert_eq!(tree["children"][0]["text"], REDACTED_PASSWORD_PLACEHOLDER);
        assert_eq!(
            tree["children"][1]["secret_value"],
            REDACTED_PASSWORD_PLACEHOLDER
        );
        assert_eq!(tree["children"][2]["value"], REDACTED_PASSWORD_PLACEHOLDER);
        assert_eq!(tree["children"][3]["value"], "public-label");
    }

    #[test]
    fn typed_ax_node_scrub_passwords_redacts_recursively() {
        let mut root = AxNode {
            role: "Window".into(),
            is_password: false,
            value: Some("visible".into()),
            text: None,
            children: vec![AxNode {
                role: "AXSecureTextField".into(),
                is_password: false,
                value: Some("s3cr3t".into()),
                text: Some("s3cr3t".into()),
                children: vec![],
            }],
        };

        let count = root.scrub_passwords();
        assert_eq!(count, 1);
        assert_eq!(root.value.as_deref(), Some("visible"));
        assert_eq!(
            root.children[0].value.as_deref(),
            Some(REDACTED_PASSWORD_PLACEHOLDER)
        );
        assert_eq!(
            root.children[0].text.as_deref(),
            Some(REDACTED_PASSWORD_PLACEHOLDER)
        );
    }
}
