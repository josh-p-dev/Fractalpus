//! Ordered egress scrubbing and bounded diagnostics shared by both transports.

use super::credentials::{
    is_word_byte, scrub_bearer_tokens, scrub_inline_headers, scrub_json_sensitive_kv,
    scrub_jwts_and_api_keys, scrub_kv_secrets,
};

const MAX_DIAGNOSTIC_LEN: usize = 240;

fn percent_encode_secret(input: &str, space_as_plus: bool, lowercase_hex: bool) -> String {
    const UPPER: &[u8; 16] = b"0123456789ABCDEF";
    const LOWER: &[u8; 16] = b"0123456789abcdef";
    let hex = if lowercase_hex { LOWER } else { UPPER };
    let mut out = String::with_capacity(input.len() * 3);
    for b in input.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else if space_as_plus && b == b' ' {
            out.push('+');
        } else {
            out.push('%');
            out.push(hex[(b >> 4) as usize] as char);
            out.push(hex[(b & 0x0F) as usize] as char);
        }
    }
    out
}

/// Scrubs email addresses in linear O(n) time with boundary awareness so
/// trailing punctuation (e.g. `alice@example.com.`) is preserved (`[REDACTED_EMAIL].`).
fn scrub_emails(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    let is_local =
        |b: u8| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'%' | b'+' | b'-');
    let is_domain = |b: u8| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-');

    while i < bytes.len() {
        if bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_' {
            let mut at = i;
            while at < bytes.len() && is_local(bytes[at]) {
                at += 1;
            }
            if at > i && at < bytes.len() && bytes[at] == b'@' {
                let mut dom_end = at + 1;
                while dom_end < bytes.len() && is_domain(bytes[dom_end]) {
                    dom_end += 1;
                }
                // Trim trailing punctuation (`.`, `-`) so `alice@example.com.` -> `[REDACTED_EMAIL].`.
                let mut trimmed_end = dom_end;
                while trimmed_end > at + 1 && matches!(bytes[trimmed_end - 1], b'.' | b'-') {
                    trimmed_end -= 1;
                }
                let domain = &input[at + 1..trimmed_end];
                let valid_domain = !domain.is_empty()
                    && !domain.starts_with('.')
                    && !domain.contains("..")
                    && domain.rsplit_once('.').is_some_and(|(_, tld)| {
                        tld.len() >= 2 && tld.bytes().all(|b| b.is_ascii_alphabetic())
                    });
                let at_word_start = i == 0 || !is_word_byte(bytes[i - 1]);
                let at_word_end = trimmed_end == bytes.len() || !is_word_byte(bytes[trimmed_end]);
                if at_word_start && at_word_end && valid_domain {
                    out.push_str("[REDACTED_EMAIL]");
                    i = trimmed_end;
                    continue;
                }
                // Non-email `@` sequence: advance past the entire scanned prefix + `@` once.
                out.push_str(&input[i..=at]);
                i = at + 1;
                continue;
            }
            // No `@` immediately after contiguous local run: emit whole run in O(1) amortized.
            out.push_str(&input[i..at]);
            i = at;
            continue;
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Scrubs Windows (`<drive>:\Users\<name>`) and POSIX (`/Users/<name>`, `/home/<name>`)
/// user directory names anywhere in text.
fn scrub_user_paths(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    let is_delim = |ch: char| {
        ch.is_whitespace()
            || matches!(
                ch,
                '\\' | '/' | '"' | '\'' | '&' | ';' | ',' | ']' | ')' | '}'
            )
    };

    while i < bytes.len() {
        // Windows: `[A-Za-z]:[\\/]+Users[\\/]+<name>`
        if (i == 0 || !is_word_byte(bytes[i - 1]))
            && i + 2 < bytes.len()
            && bytes[i].is_ascii_alphabetic()
            && bytes[i + 1] == b':'
            && matches!(bytes[i + 2], b'\\' | b'/')
        {
            let mut j = i + 2;
            while j < bytes.len() && matches!(bytes[j], b'\\' | b'/') {
                j += 1;
            }
            if j + 5 < bytes.len() && bytes[j..j + 5].eq_ignore_ascii_case(b"users") {
                let mut k = j + 5;
                let slash_start = k;
                while k < bytes.len() && matches!(bytes[k], b'\\' | b'/') {
                    k += 1;
                }
                if k > slash_start {
                    let mut name_end = k;
                    while let Some(ch) = input[name_end..].chars().next() {
                        if is_delim(ch) {
                            break;
                        }
                        name_end += ch.len_utf8();
                    }
                    if name_end > k {
                        out.push_str(&input[i..k]);
                        out.push_str("<user>");
                        i = name_end;
                        continue;
                    }
                }
            }
        }

        // POSIX: `/Users/<name>` or `/home/<name>`
        if bytes[i] == b'/' && (i == 0 || !is_word_byte(bytes[i - 1])) {
            let posix_prefixes: &[&[u8]] = &[b"/Users/", b"/home/"];
            let mut matched = false;
            for &prefix in posix_prefixes {
                if bytes.len() > i + prefix.len() && &bytes[i..i + prefix.len()] == prefix {
                    let k = i + prefix.len();
                    let mut name_end = k;
                    while let Some(ch) = input[name_end..].chars().next() {
                        if is_delim(ch) {
                            break;
                        }
                        name_end += ch.len_utf8();
                    }
                    if name_end > k {
                        out.push_str(&input[i..k]);
                        out.push_str("<user>");
                        i = name_end;
                        matched = true;
                        break;
                    }
                }
            }
            if matched {
                continue;
            }
        }

        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Scrubs PII, secrets (raw and percent-encoded), cookies, JWTs, API keys,
/// JSON/KV secrets, Bearer tokens (raw and URL-encoded), emails, and local user
/// paths from outbound text and IPC diagnostics (matching
/// `fractalpus/jev_cells/cache_keys.py:scrub_egress_text`).
pub(super) fn scrub_egress_text(raw: &str, extra_secrets: &[&str]) -> String {
    if raw.is_empty() {
        return String::new();
    }
    let mut text = raw.to_string();

    // 1. Redact explicit secrets and their URL-encoded (`%XX` and `+`) variants, longest first.
    let mut variants: Vec<String> = Vec::new();
    for secret in extra_secrets {
        let candidates = [*secret, secret.trim()];
        for s in candidates {
            if s.is_empty() {
                continue;
            }
            for v in [
                s.to_string(),
                percent_encode_secret(s, false, false),
                percent_encode_secret(s, false, true),
                percent_encode_secret(s, true, false),
                percent_encode_secret(s, true, true),
            ] {
                if !v.is_empty() && !variants.contains(&v) {
                    variants.push(v);
                }
            }
        }
    }
    variants.sort_by(|a, b| b.len().cmp(&a.len()));
    for variant in variants {
        text = text.replace(&variant, "[REDACTED]");
    }

    // 2. Replace current environment USERPROFILE / HOME paths.
    if let Ok(userprofile) = std::env::var("USERPROFILE") {
        let up = userprofile.trim();
        if !up.is_empty() {
            text = text.replace(up, "<USERPROFILE>");
            text = text.replace(&up.replace('\\', "/"), "<USERPROFILE>");
        }
    }
    if let Ok(home) = std::env::var("HOME") {
        let h = home.trim();
        if !h.is_empty() {
            text = text.replace(h, "<USERPROFILE>");
            text = text.replace(&h.replace('\\', "/"), "<USERPROFILE>");
        }
    }

    // 3. Structured JSON/dict sensitive fields, inline headers, Bearer tokens, KV secrets
    //    (before standalone JWT/API-key scrubbing so intact composed values are consumed in full),
    //    JWTs/API keys, emails, and user paths.
    text = scrub_json_sensitive_kv(&text);
    text = scrub_inline_headers(&text);
    text = scrub_bearer_tokens(&text);
    text = scrub_kv_secrets(&text);
    text = scrub_jwts_and_api_keys(&text);
    text = scrub_emails(&text);
    text = scrub_user_paths(&text);
    text
}

pub(super) fn redact_diagnostic(raw: &str, extra_secrets: &[&str]) -> String {
    let scrubbed = scrub_egress_text(raw, extra_secrets);
    let collapsed = scrubbed.split_whitespace().collect::<Vec<_>>().join(" ");
    if collapsed.chars().count() > MAX_DIAGNOSTIC_LEN {
        let mut truncated: String = collapsed.chars().take(MAX_DIAGNOSTIC_LEN - 3).collect();
        truncated.push_str("...");
        truncated
    } else {
        collapsed
    }
}
