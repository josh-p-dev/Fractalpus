//! Credential scanners for JSON fields, inline headers, tokens, and assignments.

pub(super) fn is_word_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

fn skip_unicode_whitespace(input: &str, mut i: usize) -> usize {
    while let Some(ch) = input[i..].chars().next() {
        if ch.is_whitespace() {
            i += ch.len_utf8();
        } else {
            break;
        }
    }
    i
}

fn is_token_value_stop_char(ch: char) -> bool {
    // Matches Python `fractalpus/jev_cells/cache_keys.py` (`[^\s"'&;,\])]+`) so
    // `password=>secret` and similar operators are fully redacted.
    ch.is_whitespace() || matches!(ch, '"' | '\'' | '&' | ';' | ',' | ']' | ')')
}

/// Returns the byte length of a known redaction marker at the start of `slice`,
/// so secret-value scanners step cleanly over exact markers produced by earlier
/// passes without crossing whitespace, quotes, or assignment boundaries on an
/// unclosed `[REDACTED` literal.
fn match_redaction_marker_len(slice: &str) -> Option<usize> {
    const MARKERS: &[&str] = &[
        "[REDACTED]",
        "[REDACTED_JWT]",
        "[REDACTED_COOKIE]",
        "[REDACTED_EMAIL]",
        "[REDACTED AUTH HEADER]",
    ];
    MARKERS
        .iter()
        .find(|&&m| slice.starts_with(m))
        .map(|m| m.len())
}

/// Scans to the end of an unquoted secret value starting at `start`, stepping
/// cleanly over exact embedded redaction markers produced by earlier passes
/// (such as `extra_secrets` literal replacement) without stopping on the
/// marker's own closing `]`.
fn scan_secret_value_end(input: &str, start: usize) -> usize {
    let mut j = start;
    while j < input.len() {
        if let Some(marker_len) = match_redaction_marker_len(&input[j..]) {
            j += marker_len;
            continue;
        }
        let ch = input[j..].chars().next().unwrap();
        if is_token_value_stop_char(ch) {
            break;
        }
        j += ch.len_utf8();
    }
    j
}

fn is_sensitive_key_name(key: &str) -> bool {
    let lower = key.trim().to_ascii_lowercase();
    if matches!(
        lower.as_str(),
        "cookie"
            | "cookies"
            | "set-cookie"
            | "set_cookie"
            | "authorization"
            | "auth"
            | "api_key"
            | "apikey"
            | "api-key"
            | "x-api-key"
            | "secret"
            | "password"
            | "passwd"
            | "pass"
            | "token"
            | "access_token"
            | "refresh_token"
            | "id_token"
            | "auth_token"
            | "jwt"
            | "bearer"
    ) {
        return true;
    }
    lower.contains("token")
        || lower.contains("secret")
        || lower.contains("password")
        || lower.contains("passwd")
        || lower.contains("apikey")
        || lower.contains("api_key")
        || lower.contains("api-key")
        || lower.contains("authkey")
        || lower.contains("accesskey")
        || lower.contains("privatekey")
        || lower.contains("credential")
        || lower.contains("signature")
        || lower.contains("authpass")
        || lower.contains("authpwd")
        || lower.contains("authcode")
        || lower.contains("authheader")
        || lower.contains("authcookie")
        || lower.contains("authjwt")
        || lower.contains("authbearer")
        || lower.contains("authsession")
        || lower.contains("authsid")
        || lower.contains("authsig")
        || lower.contains("authorization")
        || lower.starts_with("auth_")
        || lower.starts_with("auth-")
        || lower.ends_with("_auth")
        || lower.ends_with("-auth")
        || lower.ends_with("_key")
        || lower.ends_with("-key")
        || lower.ends_with("_pass")
        || lower.ends_with("-pass")
        || lower.starts_with("pass_")
        || lower.starts_with("pass-")
}

/// Scrubs JSON/dict-style quoted sensitive key-value pairs such as
/// `"api_key":"..."`, `"authorization": "..."`, `"token":"..."`.
pub(super) fn scrub_json_sensitive_kv(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    while i < bytes.len() {
        let q = bytes[i];
        if q == b'"' || q == b'\'' {
            let key_start = i + 1;
            let mut j = key_start;
            while j < bytes.len() && bytes[j] != q && bytes[j] != b'\n' && bytes[j] != b'\r' {
                if bytes[j] == b'\\' && j + 1 < bytes.len() {
                    j += 2;
                } else {
                    j += 1;
                }
            }
            if j < bytes.len() && bytes[j] == q {
                let key = &input[key_start..j];
                if is_sensitive_key_name(key) {
                    let mut k = skip_unicode_whitespace(input, j + 1);
                    if k < bytes.len() && bytes[k] == b':' {
                        k = skip_unicode_whitespace(input, k + 1);
                        if k < bytes.len() && (bytes[k] == b'"' || bytes[k] == b'\'') {
                            let vq = bytes[k];
                            let mut v_end = k + 1;
                            while v_end < bytes.len()
                                && bytes[v_end] != vq
                                && bytes[v_end] != b'\n'
                                && bytes[v_end] != b'\r'
                            {
                                if bytes[v_end] == b'\\' && v_end + 1 < bytes.len() {
                                    v_end += 2;
                                } else {
                                    v_end += 1;
                                }
                            }
                            if v_end < bytes.len() && bytes[v_end] == vq {
                                out.push_str(&input[i..=k]);
                                out.push_str("[REDACTED]");
                                out.push(vq as char);
                                i = v_end + 1;
                                continue;
                            }
                        } else if k < bytes.len()
                            && (!matches!(bytes[k], b'{' | b'[' | b'\n' | b'\r')
                                || match_redaction_marker_len(&input[k..]).is_some())
                        {
                            let mut v_end = k;
                            while v_end < input.len() {
                                if let Some(marker_len) =
                                    match_redaction_marker_len(&input[v_end..])
                                {
                                    v_end += marker_len;
                                    continue;
                                }
                                let ch = input[v_end..].chars().next().unwrap();
                                if ch.is_whitespace() || matches!(ch, ',' | '}' | ']' | ';') {
                                    break;
                                }
                                v_end += ch.len_utf8();
                            }
                            if v_end > k {
                                out.push_str(&input[i..k]);
                                out.push_str("\"[REDACTED]\"");
                                i = v_end;
                                continue;
                            }
                        }
                    }
                }
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Returns `true` if byte offset `pos` sits inside an open unescaped quote `q`
/// opened earlier on the same line (ignoring ASCII apostrophes inside words such
/// as `don't` when `q == b'\''`).
fn is_in_open_quote_on_line(input: &str, pos: usize, q: u8) -> bool {
    let bytes = input.as_bytes();
    let mut line_start = pos;
    while line_start > 0 && bytes[line_start - 1] != b'\n' && bytes[line_start - 1] != b'\r' {
        line_start -= 1;
    }
    let mut open = false;
    let mut k = line_start;
    while k < pos {
        if bytes[k] == b'\\' && k + 1 < pos {
            k += 2;
            continue;
        }
        if bytes[k] == q {
            if q == b'\''
                && k > line_start
                && k + 1 < bytes.len()
                && bytes[k - 1].is_ascii_alphanumeric()
                && bytes[k + 1].is_ascii_alphanumeric()
            {
                k += 1;
                continue;
            }
            if q == b'"' && !open && k > line_start && bytes[k - 1].is_ascii_digit() {
                let mut d = k;
                while d > line_start && bytes[d - 1].is_ascii_digit() {
                    d -= 1;
                }
                if d == line_start || (!bytes[d - 1].is_ascii_alphabetic() && bytes[d - 1] != b'_')
                {
                    k += 1;
                    continue;
                }
            }
            open = !open;
        }
        k += 1;
    }
    open
}

/// Returns `true` only when `prefix` is a genuine inline credential assignment
/// delimiter (e.g. `token=`, `key=`, `password=>`, `api_key:`) and NOT Base64
/// padding (`dXNlcjpwYXNz=`, `sk-123==`).
fn is_attached_assignment_prefix(prefix: &str) -> bool {
    if prefix.ends_with("==") {
        return false;
    }
    let lhs = if let Some(stripped) = prefix.strip_suffix("=>") {
        stripped
    } else if let Some(stripped) = prefix.strip_suffix('=') {
        stripped
    } else if let Some(stripped) = prefix.strip_suffix(':') {
        stripped
    } else {
        return false;
    };
    !lhs.is_empty()
        && lhs
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        && (is_sensitive_key_name(lhs) || lhs.eq_ignore_ascii_case("key"))
}

/// Scans a single inline header value starting at `start` (for a header starting
/// at `header_start`), handling:
/// - bare quoted values (`"..."` / `'...'`) when not closing an outer quote on the line,
/// - unquoted composed values (stepping cleanly over exact redaction markers via
///   [`scan_secret_value_end`]),
/// - attached quoted assignments such as `token="sk-...tail"` without misclassifying
///   Base64 `=`/`==` padding before an outer closing quote (`"X-API-Key: abc=", "author": "Alice"`),
/// - unclosed quotes (redacting at least the immediate token without crossing whitespace).
fn scan_header_value_end(input: &str, header_start: usize, start: usize) -> usize {
    let bytes = input.as_bytes();
    let mut j = start;
    while j < bytes.len() {
        if bytes[j] == b'"' || bytes[j] == b'\'' {
            let q = bytes[j];
            if !is_in_open_quote_on_line(input, header_start, q) {
                let attached_prefix = j > start && is_attached_assignment_prefix(&input[start..j]);
                if j == start || attached_prefix {
                    let mut v_end = j + 1;
                    while v_end < bytes.len()
                        && bytes[v_end] != q
                        && bytes[v_end] != b'\n'
                        && bytes[v_end] != b'\r'
                    {
                        if bytes[v_end] == b'\\'
                            && v_end + 1 < bytes.len()
                            && bytes[v_end + 1] != b'\n'
                            && bytes[v_end + 1] != b'\r'
                        {
                            v_end += 2;
                        } else {
                            v_end += 1;
                        }
                    }
                    if v_end < bytes.len() && bytes[v_end] == q {
                        j = v_end + 1;
                        continue;
                    }
                    // Unclosed quote: consume at least the token immediately following the quote
                    // without crossing whitespace into adjacent benign fields.
                    let fallback_end = scan_secret_value_end(input, j + 1);
                    if fallback_end > j + 1 {
                        j = fallback_end;
                    }
                    break;
                }
            }
            break;
        }
        let next = scan_secret_value_end(input, j);
        if next == j {
            break;
        }
        j = next;
    }
    j
}

/// Scans to the end of the current line (`\r`/`\n`), stopping early at a closing
/// outer double-quote when `header_start` sits inside an open `"` on the line.
fn scan_fail_closed_header_end(input: &str, header_start: usize, start: usize) -> usize {
    let bytes = input.as_bytes();
    let in_outer_dquote = is_in_open_quote_on_line(input, header_start, b'"');
    let mut k = start;
    while k < bytes.len() && bytes[k] != b'\n' && bytes[k] != b'\r' {
        if in_outer_dquote {
            if bytes[k] == b'\\'
                && k + 1 < bytes.len()
                && bytes[k + 1] != b'\n'
                && bytes[k + 1] != b'\r'
            {
                k += 2;
                continue;
            }
            if bytes[k] == b'"' {
                break;
            }
        }
        k += 1;
    }
    k
}

/// Scrubs inline credential headers:
/// - Line-scoped headers: `Authorization:` / `Authorization%3A` (without word-start
///   restriction, matching `HTTP_AUTHORIZATION:` and `cache_keys.py:24`) and
///   `Set-Cookie:` / `Cookie:` up to `\r`/`\n`.
/// - Token-value headers: `Proxy-Authorization:`, `X-API-Key:`, `API-Key:`,
///   `X-Auth-Token:`, `X-API-Token:`, and `X-Auth-Key:` (plus underscore and `%3A`
///   variants), consuming the full (possibly composed, quoted, or `Bearer`/`Basic`
///   scheme-prefixed) credential value via [`scan_header_value_end`] so adjacent benign
///   fields on the same line remain intact.
pub(super) fn scrub_inline_headers(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    while i < bytes.len() {
        let at_word_start = i == 0 || !is_word_byte(bytes[i - 1]);
        let at_alnum_start = i == 0 || !bytes[i - 1].is_ascii_alphanumeric();
        let line_candidates: &[(&[u8], &str, bool)] = &[
            (b"authorization", "[REDACTED AUTH HEADER]", false),
            (b"set-cookie", "[REDACTED_COOKIE]", true),
            (b"cookie", "[REDACTED_COOKIE]", true),
        ];
        let mut matched = false;
        for &(prefix, replacement, require_word_start) in line_candidates {
            if require_word_start && !at_word_start {
                continue;
            }
            if bytes.len() >= i + prefix.len()
                && bytes[i..i + prefix.len()].eq_ignore_ascii_case(prefix)
            {
                let j = skip_unicode_whitespace(input, i + prefix.len());
                let has_colon = j < bytes.len() && bytes[j] == b':';
                let has_pct_colon =
                    j + 3 <= bytes.len() && bytes[j..j + 3].eq_ignore_ascii_case(b"%3a");
                if has_colon || has_pct_colon {
                    let mut k = if has_colon { j + 1 } else { j + 3 };
                    while k < bytes.len() && bytes[k] != b'\n' && bytes[k] != b'\r' {
                        k += 1;
                    }
                    out.push_str(replacement);
                    i = k;
                    matched = true;
                    break;
                }
            }
        }
        if matched {
            continue;
        }

        if at_alnum_start {
            let token_header_prefixes: &[&[u8]] = &[
                b"proxy-authorization",
                b"proxy_authorization",
                b"x-api-key",
                b"x_api_key",
                b"x-auth-token",
                b"x_auth_token",
                b"x-api-token",
                b"x_api_token",
                b"x-auth-key",
                b"x_auth_key",
                b"api-key",
                b"api_key",
            ];
            for &prefix in token_header_prefixes {
                if bytes.len() >= i + prefix.len()
                    && bytes[i..i + prefix.len()].eq_ignore_ascii_case(prefix)
                {
                    let j = skip_unicode_whitespace(input, i + prefix.len());
                    let has_colon = j < bytes.len() && bytes[j] == b':';
                    let has_pct_colon =
                        j + 3 <= bytes.len() && bytes[j..j + 3].eq_ignore_ascii_case(b"%3a");
                    if has_colon || has_pct_colon {
                        let mut k = if has_colon { j + 1 } else { j + 3 };
                        while let Some(ch) = input[k..].chars().next() {
                            if ch.is_whitespace() && ch != '\n' && ch != '\r' {
                                k += ch.len_utf8();
                            } else if has_pct_colon
                                && k + 3 <= bytes.len()
                                && bytes[k..k + 3].eq_ignore_ascii_case(b"%20")
                            {
                                k += 3;
                            } else if has_pct_colon && bytes[k] == b'+' {
                                k += 1;
                            } else {
                                break;
                            }
                        }
                        if k < bytes.len() {
                            let is_proxy_auth = prefix.eq_ignore_ascii_case(b"proxy-authorization")
                                || prefix.eq_ignore_ascii_case(b"proxy_authorization");
                            let mut val_end = scan_header_value_end(input, i, k);
                            if val_end > k {
                                let first_tok = &input[k..val_end];
                                if first_tok.eq_ignore_ascii_case("bearer")
                                    || first_tok.eq_ignore_ascii_case("basic")
                                {
                                    let mut ws_end = val_end;
                                    while let Some(ch) = input[ws_end..].chars().next() {
                                        if ch.is_whitespace() && ch != '\n' && ch != '\r' {
                                            ws_end += ch.len_utf8();
                                        } else {
                                            break;
                                        }
                                    }
                                    if ws_end > val_end && ws_end < bytes.len() {
                                        let second_end = scan_header_value_end(input, i, ws_end);
                                        if second_end > ws_end {
                                            val_end = second_end;
                                        } else if is_proxy_auth
                                            && bytes[ws_end] != b'\n'
                                            && bytes[ws_end] != b'\r'
                                            && !(bytes[ws_end] == b'"'
                                                && is_in_open_quote_on_line(input, i, b'"'))
                                        {
                                            val_end = scan_fail_closed_header_end(input, i, ws_end);
                                        }
                                    }
                                } else if is_proxy_auth {
                                    // Fail closed for unsupported Proxy-Authorization schemes
                                    // (e.g. `Digest`, `Negotiate`, `NTLM`, custom schemes).
                                    val_end = scan_fail_closed_header_end(input, i, k);
                                }
                                out.push_str(&input[i..i + prefix.len()]);
                                out.push_str(": [REDACTED]");
                                i = val_end;
                                matched = true;
                                break;
                            } else if is_proxy_auth
                                && bytes[k] != b'\n'
                                && bytes[k] != b'\r'
                                && !(bytes[k] == b'"' && is_in_open_quote_on_line(input, i, b'"'))
                            {
                                let fail_end = scan_fail_closed_header_end(input, i, k);
                                if fail_end > k {
                                    out.push_str(&input[i..i + prefix.len()]);
                                    out.push_str(": [REDACTED]");
                                    i = fail_end;
                                    matched = true;
                                    break;
                                }
                            }
                        }
                    }
                }
            }
        }
        if matched {
            continue;
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Scrubs `Bearer <tok>`, `Bearer%20<tok>`, and `Bearer+<tok>` (case-insensitive,
/// word-bounded).
pub(super) fn scrub_bearer_tokens(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    while i < bytes.len() {
        let at_word_start = i == 0 || !is_word_byte(bytes[i - 1]);
        if at_word_start && bytes.len() >= i + 6 && bytes[i..i + 6].eq_ignore_ascii_case(b"bearer")
        {
            let mut j = i + 6;
            let ws_end = skip_unicode_whitespace(input, j);
            let has_sep = if ws_end > j {
                j = ws_end;
                true
            } else if j + 3 <= bytes.len() && bytes[j..j + 3].eq_ignore_ascii_case(b"%20") {
                j += 3;
                true
            } else if j < bytes.len() && bytes[j] == b'+' {
                j += 1;
                true
            } else {
                false
            };

            if has_sep && j < bytes.len() {
                let tok_start = j;
                let tok_end = scan_secret_value_end(input, tok_start);
                if tok_end > tok_start {
                    out.push_str("Bearer [REDACTED]");
                    i = tok_end;
                    continue;
                }
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Scrubs JWTs (`eyJ...eyJ...sig`) and known API key prefixes (`sk-`, `jev_`,
/// `ts_`, `ghp_`, `gho_`, `github_pat_`, `AIza`, `AKIA`, `xox[baprs]-`).
pub(super) fn scrub_jwts_and_api_keys(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    while i < bytes.len() {
        let at_word_start = i == 0 || !is_word_byte(bytes[i - 1]);
        if at_word_start {
            // JWT check: eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}
            if input[i..].starts_with("eyJ") {
                let is_b64 = |b: u8| b.is_ascii_alphanumeric() || b == b'_' || b == b'-';
                let mut p1_end = i;
                while p1_end < bytes.len() && is_b64(bytes[p1_end]) {
                    p1_end += 1;
                }
                if p1_end - i >= 11
                    && p1_end < bytes.len()
                    && bytes[p1_end] == b'.'
                    && input[p1_end + 1..].starts_with("eyJ")
                {
                    let mut p2_end = p1_end + 1;
                    while p2_end < bytes.len() && is_b64(bytes[p2_end]) {
                        p2_end += 1;
                    }
                    if p2_end - (p1_end + 1) >= 11 && p2_end < bytes.len() && bytes[p2_end] == b'.'
                    {
                        let mut p3_end = p2_end + 1;
                        while p3_end < bytes.len() && is_b64(bytes[p3_end]) {
                            p3_end += 1;
                        }
                        if p3_end - (p2_end + 1) >= 8
                            && (p3_end == bytes.len() || !is_word_byte(bytes[p3_end]))
                        {
                            out.push_str("[REDACTED_JWT]");
                            i = p3_end;
                            continue;
                        }
                    }
                }
            }

            // API key prefix checks.
            let prefixes: &[(&str, usize)] = &[
                ("github_pat_", 8),
                ("sk-", 6),
                ("jev_", 4),
                ("ts_", 4),
                ("ghp_", 8),
                ("gho_", 8),
                ("AIza", 16),
                ("AKIA", 12),
                ("xoxb-", 8),
                ("xoxp-", 8),
                ("xoxa-", 8),
                ("xoxr-", 8),
                ("xoxs-", 8),
            ];
            let mut matched = false;
            for &(prefix, min_tail) in prefixes {
                if input[i..].starts_with(prefix) {
                    let mut end = i + prefix.len();
                    while end < bytes.len()
                        && (bytes[end].is_ascii_alphanumeric()
                            || bytes[end] == b'_'
                            || bytes[end] == b'-')
                    {
                        end += 1;
                    }
                    if end - (i + prefix.len()) >= min_tail {
                        out.push_str("[REDACTED]");
                        i = end;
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

/// Scrubs `key=val` and `key = val` assignments for sensitive key names
/// (with optional whitespace around `=`).
pub(super) fn scrub_kv_secrets(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    while i < bytes.len() {
        let at_word_start = i == 0 || !is_word_byte(bytes[i - 1]);
        if at_word_start && (bytes[i].is_ascii_alphabetic() || bytes[i] == b'_') {
            let mut key_end = i;
            while key_end < bytes.len()
                && (bytes[key_end].is_ascii_alphanumeric()
                    || bytes[key_end] == b'_'
                    || bytes[key_end] == b'-')
            {
                key_end += 1;
            }
            let key = &input[i..key_end];
            if is_sensitive_key_name(key) {
                let j = skip_unicode_whitespace(input, key_end);
                if j < bytes.len() && bytes[j] == b'=' {
                    let after_eq = if j + 1 < bytes.len() && bytes[j + 1] == b'>' {
                        j + 2
                    } else {
                        j + 1
                    };
                    let j = skip_unicode_whitespace(input, after_eq);
                    if j < bytes.len() && (bytes[j] == b'"' || bytes[j] == b'\'') {
                        let q = bytes[j];
                        let mut v_end = j + 1;
                        while v_end < bytes.len()
                            && bytes[v_end] != q
                            && bytes[v_end] != b'\n'
                            && bytes[v_end] != b'\r'
                        {
                            if bytes[v_end] == b'\\' && v_end + 1 < bytes.len() {
                                v_end += 2;
                            } else {
                                v_end += 1;
                            }
                        }
                        if v_end < bytes.len() && bytes[v_end] == q {
                            out.push_str(key);
                            out.push('=');
                            out.push(q as char);
                            out.push_str("[REDACTED]");
                            out.push(q as char);
                            i = v_end + 1;
                            continue;
                        }
                    } else if j < bytes.len() {
                        let val_start = j;
                        let val_end = scan_secret_value_end(input, val_start);
                        if val_end > val_start {
                            out.push_str(key);
                            out.push_str("=[REDACTED]");
                            i = val_end;
                            continue;
                        }
                    }
                }
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}
