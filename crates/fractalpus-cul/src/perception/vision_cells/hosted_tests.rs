// Hosted HTTP tests using a local TCP listener.

use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::atomic::AtomicU32;
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

fn accept_with_timeout(listener: &TcpListener, timeout: Duration) -> Option<TcpStream> {
    listener.set_nonblocking(true).ok()?;
    let deadline = Instant::now() + timeout;
    loop {
        match listener.accept() {
            Ok((stream, _)) => {
                let _ = stream.set_nonblocking(false);
                return Some(stream);
            }
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                if Instant::now() >= deadline {
                    return None;
                }
                thread::sleep(Duration::from_millis(5));
            }
            Err(_) => return None,
        }
    }
}

fn read_http_request(stream: &mut TcpStream) -> (String, Vec<(String, String)>, Vec<u8>) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let mut buf = Vec::new();
    let mut tmp = [0u8; 4096];
    let header_end = loop {
        let n = stream.read(&mut tmp).unwrap_or(0);
        if n == 0 {
            break buf.len();
        }
        buf.extend_from_slice(&tmp[..n]);
        if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break pos + 4;
        }
    };

    let header_text = String::from_utf8_lossy(&buf[..header_end]);
    let mut lines = header_text.split("\r\n");
    let request_line = lines.next().unwrap_or("").to_string();
    let mut headers = Vec::new();
    let mut content_len: usize = 0;
    for line in lines {
        if let Some((k, v)) = line.split_once(':') {
            let key = k.trim().to_ascii_lowercase();
            let val = v.trim().to_string();
            if key == "content-length" {
                content_len = val.parse().unwrap_or(0);
            }
            headers.push((key, val));
        }
    }

    let mut body = buf[header_end..].to_vec();
    while body.len() < content_len {
        let n = stream.read(&mut tmp).unwrap_or(0);
        if n == 0 {
            break;
        }
        body.extend_from_slice(&tmp[..n]);
    }
    body.truncate(content_len);
    (request_line, headers, body)
}

#[test]
fn hosted_http_request_framing_auth_scrubbing_response_parsing_and_receipt() {
    let _env = KillSwitchEnvGuard::clear();
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();
    let captured = Arc::new(Mutex::new(
        None::<(String, Vec<(String, String)>, String, Value)>,
    ));
    let captured_srv = Arc::clone(&captured);

    let server = thread::spawn(move || {
        let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) else {
            return;
        };
        let (req_line, headers, body) = read_http_request(&mut stream);
        let raw_body_text = String::from_utf8(body.clone()).unwrap();
        let parsed_body: Value = serde_json::from_slice(&body).unwrap();
        *captured_srv.lock().unwrap() = Some((req_line, headers, raw_body_text, parsed_body));

        let resp_body = json!({
            "model": "jev-1.16.0",
            "answers": {
                "target_box": {
                    "top": 0.2,
                    "bottom": 0.6,
                    "left": 0.1,
                    "right": 0.5,
                    "confidence": 0.91,
                    "label": "submit_btn"
                },
                "target_present": {
                    "noul": 0.95
                }
            },
            "usage": {
                "input_tokens": 1420,
                "output_tokens": 28
            }
        })
        .to_string();

        let resp = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            resp_body.len(),
            resp_body
        );
        let _ = stream.write_all(resp.as_bytes());
        let _ = stream.flush();
    });

    let api_key_with_specials = "jev_test/secret+val=999";
    let client = JevBridgeVisionClient {
        base_url: Some(format!("http://{addr}")),
        model: "jev-1.16.0".into(),
        api_key: Some(api_key_with_specials.into()),
        timeout_ms: 5_000,
        max_retries: 0,
        transport: VisionBridgeTransport::HostedHttp,
        ..JevBridgeVisionClient::default()
    };

    let mut query = make_sample_query(7, VisionTaskKind::Localize);
    // P1 #3: Verify all secret & PII patterns (including percent-encoded, whitespace around `=`,
    // JSON fields, Authorization headers, and emails with trailing punctuation) are scrubbed
    // across the ENTIRE serialized request payload.
    let synthetic_win_path = format!(
        "{drive}:\\{dir}\\{name}\\docs",
        drive = "C",
        dir = "Users",
        name = "alice"
    );
    query.prompt = format!(
        "author=Alice {{\"author\":\"Alice\"}} click for alice@example.com. with Bearer secretTok123 Bearer%20Q9vd02LpXa Bearer+Q9vd02LpXb \
         Bearer\u{00a0}Q9vd02LpXi token = Q9vd02LpXc token =\nQ9vd02LpXj password=>Q9vd02LpXl auth=Q9vd02LpXm authKey=Q9vd02LpXv {{\"authKey\":\"Q9vd02LpXw\"}} \
         authCredential=Q9vd02LpX4 {{\"authCredential\":\"Q9vd02LpX5\"}} authSignature=Q9vd02LpX6 {{\"authSignature\":\"Q9vd02LpX7\"}} \
         token=sk-1234567890ab.Q9vd02LpXo password=pre:{api_key_with_specials}:Q9vd02LpXp Bearer {api_key_with_specials}.Q9vd02LpXq \
         X-API-Key: sk-1234567890ab.Q9vd02LpXy X-API-Key: pre:{api_key_with_specials}.Q9vd02LpXz API-Key: sk-1234567890ab.Q9vd02LpX1 X-Auth-Token: sk-1234567890ab.Q9vd02LpX2 \
         X-API-Key: token=\"sk-1234567890ab.Q9vd02LpX8\" X-API-Key: Bearer \"sk-1234567890ab.Q9vd02LpX9\" X-API-Key: Basic \"pre:{api_key_with_specials}.Q9vd02LpX0\" \
         \"X-API-Key: dXNlcjpwYXNz.Q9vd02LpXb3=\", \"author\": \"Frank\" author=Grace \"note\" \
         \"Proxy-Authorization: Basic dXNlcjpwYXNz.Q9vd02LpXb4==\", \"author\": \"Heidi\" \
         Proxy-Authorization: Basic sk-1234567890ab.Q9vd02LpX3 author=Dave Proxy-Authorization: Basic pre:{api_key_with_specials}.Q9vd02LpXa1 author=Erin \
         token=pre[REDACTED author=Bob password=\"{api_key_with_specials} Q9vd02LpXr\" \
         {{\"token\": pre:{api_key_with_specials}:Q9vd02LpXs, \"secret\": {api_key_with_specials}.Q9vd02LpXt}} \
         {{\"api_key\":\"Q9vd02LpXd\",\"authorization\":\"Q9vd02LpXe\",\"token\":\"Q9vd02LpXf\"}} \
         jev_test%2Fsecret%2Bval%3D999 {synthetic_win_path}\nAuthorization: Bearer Q9vd02LpXg\nfoo Authorization%3ABearer%20Q9vd02LpXh\nAuthorization\n:Q9vd02LpXk\nHTTP_AUTHORIZATION: Basic Q9vd02LpXn\nProxy-Authorization: Digest username=\"alice\", response=\"Q9vd02LpXb1\"\nauthor=Ivan\nProxy-Authorization: Negotiate Q9vd02LpXb2\n24\" monitor X-API-Key: token=\"sk-1234567890ab.Q9vd02LpXb5\" author=Jack X-API-Key: Bearer \"sk-1234567890ab.Q9vd02LpXb6\" author=Kate f\"{{name}}\" X-API-Key: token=\"sk-1234567890ab.Q9vd02LpXc1\" author=Omar u8\"hello\" X-API-Key: token=\"sk-1234567890ab.Q9vd02LpXc2\" author=Paul\n\"Proxy-Authorization: Negotiate Q9vd02LpXb7\\\nauthor=Liam\n\"Proxy-Authorization: Digest response=Q9vd02LpXb8\\\rauthor=Mona\nX-API-Key: \"sk-1234567890ab.Q9vd02LpXb9\\\nauthor=Noah \"note\"\nEND"
    );
    let (res, receipt) = client.evaluate_with_receipt(&query);
    server.join().unwrap();

    assert_eq!(res.status, VisionQueryStatus::Resolved);
    assert_eq!(res.label.as_deref(), Some("submit_btn"));
    assert_eq!(res.confidence_milli, 910);
    assert_eq!(
        res.localized_rect,
        Some(Rect {
            x: 20,
            y: 30,
            width: 40,
            height: 20,
        })
    );

    assert!(receipt.hosted);
    assert!(!receipt.simulated);
    assert_eq!(receipt.model_id.as_deref(), Some("jev-1.16.0"));
    assert_eq!(
        receipt.endpoint_url.as_deref(),
        Some(format!("http://{addr}/v1/systemone").as_str())
    );
    assert_eq!(receipt.http_status, Some(200));
    assert_eq!(receipt.attempts, 1);
    assert_eq!(receipt.input_tokens, Some(1420));
    assert_eq!(receipt.output_tokens, Some(28));
    assert_eq!(client.last_receipt().as_ref(), Some(&receipt));

    let (req_line, headers, raw_body_text, body_json) = captured.lock().unwrap().take().unwrap();
    assert_eq!(req_line, "POST /v1/systemone HTTP/1.1");
    assert!(headers
        .iter()
        .any(|(k, v)| k == "authorization" && *v == format!("Bearer {api_key_with_specials}")));
    assert!(headers
        .iter()
        .any(|(k, v)| k == "content-type" && v == "application/json"));
    assert_eq!(body_json["model"], "jev-1.16.0");

    // Assert redaction across the ENTIRE serialized request payload (state + questions + all fields).
    for forbidden in [
        "alice@example.com",
        "secretTok123",
        "Q9vd02LpXa",
        "Q9vd02LpXb",
        "Q9vd02LpXc",
        "Q9vd02LpXd",
        "Q9vd02LpXe",
        "Q9vd02LpXf",
        "Q9vd02LpXg",
        "Q9vd02LpXh",
        "Q9vd02LpXi",
        "Q9vd02LpXj",
        "Q9vd02LpXk",
        "Q9vd02LpXl",
        "Q9vd02LpXm",
        "Q9vd02LpXn",
        "Q9vd02LpXo",
        "Q9vd02LpXp",
        "Q9vd02LpXq",
        "Q9vd02LpXr",
        "Q9vd02LpXs",
        "Q9vd02LpXt",
        "Q9vd02LpXv",
        "Q9vd02LpXw",
        "Q9vd02LpXy",
        "Q9vd02LpXz",
        "Q9vd02LpX1",
        "Q9vd02LpX2",
        "Q9vd02LpX3",
        "Q9vd02LpX4",
        "Q9vd02LpX5",
        "Q9vd02LpX6",
        "Q9vd02LpX7",
        "Q9vd02LpX8",
        "Q9vd02LpX9",
        "Q9vd02LpX0",
        "Q9vd02LpXa1",
        "Q9vd02LpXb1",
        "Q9vd02LpXb2",
        "Q9vd02LpXb3",
        "Q9vd02LpXb4",
        "Q9vd02LpXb5",
        "Q9vd02LpXb6",
        "Q9vd02LpXb7",
        "Q9vd02LpXb8",
        "Q9vd02LpXb9",
        "Q9vd02LpXc1",
        "Q9vd02LpXc2",
        "sk-1234567890ab",
        "jev_test%2Fsecret%2Bval%3D999",
        api_key_with_specials,
        "\\alice\\",
    ] {
        assert!(
            !raw_body_text.contains(forbidden),
            "serialized request leaked forbidden token: {forbidden}"
        );
    }
    let sent_prompt = body_json["state"]["prompt"].as_str().unwrap();
    assert!(sent_prompt.contains("author=Alice"));
    assert!(sent_prompt.contains("author=Bob"));
    assert!(sent_prompt.contains("author=Dave"));
    assert!(sent_prompt.contains("author=Erin"));
    assert!(
        sent_prompt.contains(r#""X-API-Key: [REDACTED]", "author": "Frank" author=Grace "note""#)
    );
    assert!(sent_prompt.contains(r#""Proxy-Authorization: [REDACTED]", "author": "Heidi""#));
    assert!(sent_prompt.contains("author=Ivan"));
    assert!(sent_prompt.contains(
        r#"24" monitor X-API-Key: [REDACTED] author=Jack X-API-Key: [REDACTED] author=Kate f"{name}" X-API-Key: [REDACTED] author=Omar u8"hello" X-API-Key: [REDACTED] author=Paul"#
    ));
    assert!(sent_prompt.contains("author=Liam"));
    assert!(sent_prompt.contains("author=Mona"));
    assert!(sent_prompt.contains(r#"author=Noah "note""#));
    assert!(
        sent_prompt.ends_with("END"),
        "HTTP sent_prompt unexpectedly truncated: `{sent_prompt}`"
    );
    assert!(sent_prompt.contains(r#"{"author":"Alice"}"#));
    assert!(sent_prompt.contains("authKey=[REDACTED]"));
    assert!(sent_prompt.contains(r#"{"authKey":"[REDACTED]"}"#));
    assert!(sent_prompt.contains("authCredential=[REDACTED]"));
    assert!(sent_prompt.contains(r#"{"authCredential":"[REDACTED]"}"#));
    assert!(sent_prompt.contains("authSignature=[REDACTED]"));
    assert!(sent_prompt.contains(r#"{"authSignature":"[REDACTED]"}"#));
    assert!(sent_prompt.contains("X-API-Key: [REDACTED]"));
    assert!(sent_prompt.contains("API-Key: [REDACTED]"));
    assert!(sent_prompt.contains("X-Auth-Token: [REDACTED]"));
    assert!(sent_prompt.contains("Proxy-Authorization: [REDACTED]"));
    assert!(sent_prompt.contains(r#"password="[REDACTED]""#));
    assert!(sent_prompt.contains(r#"{"token": "[REDACTED]", "secret": "[REDACTED]"}"#));
    assert!(sent_prompt.contains("[REDACTED_EMAIL]."));
    assert!(sent_prompt.contains("Bearer [REDACTED]"));
    assert!(sent_prompt.contains("token=[REDACTED]"));
    assert!(sent_prompt.contains("[REDACTED AUTH HEADER]"));
    assert!(sent_prompt.contains("<user>"));
    assert_eq!(body_json["questions"]["target_box"]["type"], "box");
    assert_eq!(body_json["questions"]["target_present"]["type"], "noul");
    assert_eq!(body_json["assets"]["tile_crop"]["type"], "image");
    assert_eq!(body_json["assets"]["tile_crop"]["format"], "png");
    assert!(body_json["assets"]["tile_crop"]["data_base64"]
        .as_str()
        .is_some_and(|s| !s.is_empty()));
}

#[test]
fn hosted_http_retries_429_and_succeeds() {
    let _env = KillSwitchEnvGuard::clear();
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();

    let server = thread::spawn(move || {
        if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
            let _ = read_http_request(&mut stream);
            let body = r#"{"error":"rate_limited"}"#;
            let resp = format!(
                "HTTP/1.1 429 Too Many Requests\r\nRetry-After: 0\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                body.len(),
                body
            );
            let _ = stream.write_all(resp.as_bytes());
        }
        if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
            let _ = read_http_request(&mut stream);
            let body = json!({
                "model": "jev-1.16.0",
                "answers": {
                    "target_present": { "noul": 0.88, "label": "visible" }
                },
                "usage": { "prompt_tokens": 500, "completion_tokens": 10 }
            })
            .to_string();
            let resp = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                body.len(),
                body
            );
            let _ = stream.write_all(resp.as_bytes());
        }
    });

    let client = JevBridgeVisionClient {
        base_url: Some(format!("http://{addr}")),
        api_key: Some("jev_retry_secret_123".into()),
        timeout_ms: 5_000,
        max_retries: 1,
        ..JevBridgeVisionClient::default()
    };

    let (res, receipt) =
        client.evaluate_with_receipt(&make_sample_query(11, VisionTaskKind::Classify));
    server.join().unwrap();

    assert_eq!(res.status, VisionQueryStatus::Resolved);
    assert_eq!(res.confidence_milli, 880);
    assert!(receipt.hosted);
    assert!(!receipt.simulated);
    assert_eq!(receipt.attempts, 2);
    assert_eq!(receipt.http_status, Some(200));
    assert_eq!(receipt.input_tokens, Some(500));
    assert_eq!(receipt.output_tokens, Some(10));
}

#[test]
fn hosted_http_retries_529_honors_positive_retry_after_delay() {
    let _env = KillSwitchEnvGuard::clear();
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();
    let gap_ms = Arc::new(Mutex::new(None::<u128>));
    let gap_srv = Arc::clone(&gap_ms);

    let server = thread::spawn(move || {
        let mut sent_at = None;
        if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
            let _ = read_http_request(&mut stream);
            let body = r#"{"error":"overloaded"}"#;
            let resp = format!(
                "HTTP/1.1 529 Overloaded\r\nRetry-After: 0.5\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                body.len(),
                body
            );
            let _ = stream.write_all(resp.as_bytes());
            let _ = stream.flush();
            sent_at = Some(Instant::now());
        }
        if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
            if let Some(t0) = sent_at {
                *gap_srv.lock().unwrap() = Some(t0.elapsed().as_millis());
            }
            let _ = read_http_request(&mut stream);
            let body = json!({
                "model": "jev-1.16.0",
                "answers": {
                    "target_present": { "noul": 0.92, "label": "recovered_529" }
                },
                "usage": { "input_tokens": 310, "output_tokens": 12 }
            })
            .to_string();
            let resp = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                body.len(),
                body
            );
            let _ = stream.write_all(resp.as_bytes());
        }
    });

    let client = JevBridgeVisionClient {
        base_url: Some(format!("http://{addr}")),
        api_key: Some("jev_retry_529_secret".into()),
        timeout_ms: 5_000,
        max_retries: 1,
        ..JevBridgeVisionClient::default()
    };

    let started = Instant::now();
    let (res, receipt) =
        client.evaluate_with_receipt(&make_sample_query(12, VisionTaskKind::Classify));
    let elapsed = started.elapsed();
    server.join().unwrap();

    assert_eq!(res.status, VisionQueryStatus::Resolved);
    assert_eq!(res.label.as_deref(), Some("recovered_529"));
    assert_eq!(res.confidence_milli, 920);
    assert_eq!(receipt.attempts, 2);
    assert_eq!(receipt.http_status, Some(200));
    assert!(
        elapsed >= Duration::from_millis(450),
        "expected >= 450ms backoff delay for Retry-After: 0.5 (distinct from 250ms default), got {elapsed:?}"
    );
    assert!(
        gap_ms.lock().unwrap().is_some_and(|ms| ms >= 450),
        "expected server-observed retry gap >= 450ms, got {:?}",
        *gap_ms.lock().unwrap()
    );
}

#[test]
fn hosted_http_blocks_redirects_suppresses_structured_error_secrets_and_enforces_retry_after() {
    let _env = KillSwitchEnvGuard::clear();
    let secret = "jev_super_secret_do_not_leak_987654";

    // P1 #6: 302 redirect is NOT followed and fails closed.
    {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let srv = thread::spawn(move || {
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                let _ = read_http_request(&mut stream);
                let resp = "HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:1/evil\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
                let _ = stream.write_all(resp.as_bytes());
            }
        });
        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            api_key: Some(secret.into()),
            timeout_ms: 2_000,
            max_retries: 0,
            ..JevBridgeVisionClient::default()
        };
        let (res, rcpt) =
            client.evaluate_with_receipt(&make_sample_query(31, VisionTaskKind::Search));
        srv.join().unwrap();
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert!(res
            .abstention_reason
            .as_deref()
            .is_some_and(|r| r.contains("hosted_jev_redirect_blocked")));
        assert_eq!(rcpt.http_status, Some(302));
    }

    // P1 #2: Structured JSON error with arbitrary secrets or identifier-shaped tokens
    // (including `{"error":"Q9vd02LpXa"}`, even when equal to api_key) suppresses body completely.
    for (test_key, err_body) in [
        (
            secret,
            r#"{"authorization":"Bearer opaqueOtherToken","api_key":"otherSecretVal","message":"leaked"}"#,
        ),
        ("Q9vd02LpXa", r#"{"error":"Q9vd02LpXa"}"#),
        (secret, r#"{"error":"Q9vd02LpXa"}"#),
    ] {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let body_owned = err_body.to_string();
        let srv = thread::spawn(move || {
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                let _ = read_http_request(&mut stream);
                let resp = format!(
                    "HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body_owned.len(),
                    body_owned
                );
                let _ = stream.write_all(resp.as_bytes());
            }
        });
        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            api_key: Some(test_key.into()),
            timeout_ms: 2_000,
            max_retries: 0,
            ..JevBridgeVisionClient::default()
        };
        let (res, rcpt) =
            client.evaluate_with_receipt(&make_sample_query(32, VisionTaskKind::Search));
        srv.join().unwrap();
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        let reason = res.abstention_reason.unwrap();
        assert_eq!(reason, "hosted_jev_auth_failed: http_401");
        assert!(!reason.contains("opaqueOtherToken"));
        assert!(!reason.contains("otherSecretVal"));
        assert!(!reason.contains("Q9vd02LpXa"));
        assert_eq!(rcpt.http_status, Some(401));
    }

    // P1 #2: Allowlisted error code is emitted cleanly.
    {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let srv = thread::spawn(move || {
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                let _ = read_http_request(&mut stream);
                let body = r#"{"error":{"code":"invalid_request"}}"#;
                let resp = format!(
                    "HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
            }
        });
        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            api_key: Some(secret.into()),
            timeout_ms: 2_000,
            max_retries: 0,
            ..JevBridgeVisionClient::default()
        };
        let (res, rcpt) =
            client.evaluate_with_receipt(&make_sample_query(320, VisionTaskKind::Search));
        srv.join().unwrap();
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert_eq!(
            res.abstention_reason.as_deref(),
            Some("hosted_jev_http_error: http_400 | code=invalid_request")
        );
        assert_eq!(rcpt.http_status, Some(400));
    }

    // P2 #6 & #8: Numeric Retry-After (90s > 1s timeout) fails closed with a non-tautological
    // 2nd-accept observation window proving no premature retry occurs.
    {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let hits = Arc::new(AtomicU32::new(0));
        let hits_srv = Arc::clone(&hits);
        let srv = thread::spawn(move || {
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(2)) {
                hits_srv.fetch_add(1, Ordering::SeqCst);
                let _ = read_http_request(&mut stream);
                let body = r#"{"code":"rate_limited"}"#;
                let resp = format!(
                    "HTTP/1.1 429 Too Many Requests\r\nRetry-After: 90\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
                let _ = stream.flush();
            }
            // Observation window: verify no 2nd connection arrives.
            if accept_with_timeout(&listener, Duration::from_millis(350)).is_some() {
                hits_srv.fetch_add(1, Ordering::SeqCst);
            }
        });
        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            api_key: Some(secret.into()),
            timeout_ms: 1_000,
            max_retries: 2,
            ..JevBridgeVisionClient::default()
        };
        let (res, rcpt) = client.evaluate_hosted_http_with_sleeper(
            &make_sample_query(33, VisionTaskKind::Search),
            |delay| panic!("must not sleep on oversized Retry-After 90s: {delay:?}"),
        );
        srv.join().unwrap();
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert!(res
            .abstention_reason
            .as_deref()
            .is_some_and(|r| r.contains("hosted_jev_retry_after_exceeds_timeout")));
        assert_eq!(rcpt.attempts, 1);
        assert_eq!(hits.load(Ordering::SeqCst), 1);
    }

    // P2 #6: Huge numeric Retry-After (> 86_400s) compared BEFORE capping fails closed even
    // when client timeout exceeds 86_400s; panic-on-sleep prevents a 24h stall on regression.
    {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let hits = Arc::new(AtomicU32::new(0));
        let hits_srv = Arc::clone(&hits);
        let srv = thread::spawn(move || {
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(2)) {
                hits_srv.fetch_add(1, Ordering::SeqCst);
                let _ = read_http_request(&mut stream);
                let body = r#"{"code":"rate_limited"}"#;
                let resp = format!(
                    "HTTP/1.1 429 Too Many Requests\r\nRetry-After: 999999\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
                let _ = stream.flush();
            }
            if accept_with_timeout(&listener, Duration::from_millis(250)).is_some() {
                hits_srv.fetch_add(1, Ordering::SeqCst);
            }
        });
        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            api_key: Some(secret.into()),
            timeout_ms: 90_000_000, // 90,000s > 86,400s, < 999,999s
            max_retries: 2,
            ..JevBridgeVisionClient::default()
        };
        let (res, rcpt) = client.evaluate_hosted_http_with_sleeper(
            &make_sample_query(34, VisionTaskKind::Search),
            |delay| panic!("must not sleep on huge Retry-After 999999s: {delay:?}"),
        );
        srv.join().unwrap();
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert!(res
            .abstention_reason
            .as_deref()
            .is_some_and(|r| r.contains("hosted_jev_retry_after_exceeds_timeout")));
        assert_eq!(rcpt.attempts, 1);
        assert_eq!(hits.load(Ordering::SeqCst), 1);
    }

    // P2 #6 & #8: Future HTTP-date Retry-After fails closed with
    // `hosted_jev_unsupported_retry_after` (never falls back to 250ms retry).
    {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let hits = Arc::new(AtomicU32::new(0));
        let hits_srv = Arc::clone(&hits);
        let srv = thread::spawn(move || {
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(2)) {
                hits_srv.fetch_add(1, Ordering::SeqCst);
                let _ = read_http_request(&mut stream);
                let body = r#"{"code":"rate_limited"}"#;
                let resp = format!(
                    "HTTP/1.1 429 Too Many Requests\r\nRetry-After: Wed, 21 Oct 2099 07:28:00 GMT\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
                let _ = stream.flush();
            }
            // Wait > 250ms fallback window to verify no premature retry arrives.
            if accept_with_timeout(&listener, Duration::from_millis(350)).is_some() {
                hits_srv.fetch_add(1, Ordering::SeqCst);
            }
        });
        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            api_key: Some(secret.into()),
            timeout_ms: 2_000,
            max_retries: 2,
            ..JevBridgeVisionClient::default()
        };
        let (res, rcpt) = client.evaluate_hosted_http_with_sleeper(
            &make_sample_query(35, VisionTaskKind::Search),
            |delay| panic!("must not sleep on HTTP-date Retry-After: {delay:?}"),
        );
        srv.join().unwrap();
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert!(res
            .abstention_reason
            .as_deref()
            .is_some_and(|r| r.contains("hosted_jev_unsupported_retry_after")));
        assert_eq!(rcpt.attempts, 1);
        assert_eq!(hits.load(Ordering::SeqCst), 1);
    }
}

#[test]
fn kill_switch_activated_during_retry_backoff_prevents_second_send() {
    let _env = KillSwitchEnvGuard::clear();
    let kill_path = unique_test_file("retry_kill");
    let _guard = TestTempFileGuard(kill_path.clone());

    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();
    let hits = Arc::new(AtomicU32::new(0));
    let hits_srv = Arc::clone(&hits);

    let srv = thread::spawn(move || {
        if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(3)) {
            hits_srv.fetch_add(1, Ordering::SeqCst);
            let _ = read_http_request(&mut stream);
            let body = r#"{"code":"rate_limited"}"#;
            let resp = format!(
                "HTTP/1.1 429 Too Many Requests\r\nRetry-After: 0.25\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                body.len(),
                body
            );
            let _ = stream.write_all(resp.as_bytes());
            let _ = stream.flush();
        }
        if accept_with_timeout(&listener, Duration::from_millis(250)).is_some() {
            hits_srv.fetch_add(1, Ordering::SeqCst);
        }
    });

    let client = JevBridgeVisionClient {
        base_url: Some(format!("http://{addr}")),
        api_key: Some("jev_kill_test_123".into()),
        kill_switch_file: Some(kill_path.clone()),
        timeout_ms: 2_000,
        max_retries: 2,
        ..JevBridgeVisionClient::default()
    };
    let sleep_calls = AtomicU32::new(0);
    let (res, rcpt) = client.evaluate_hosted_http_with_sleeper(
        &make_sample_query(41, VisionTaskKind::Search),
        |delay| {
            // Synchronized mid-backoff activation: runs strictly AFTER 429 was received and
            // BEFORE the pre-retry kill-switch recheck.
            assert_eq!(delay, Duration::from_millis(250));
            sleep_calls.fetch_add(1, Ordering::SeqCst);
            std::fs::write(&kill_path, b"1").unwrap();
        },
    );
    srv.join().unwrap();

    assert_eq!(sleep_calls.load(Ordering::SeqCst), 1);
    assert_eq!(res.status, VisionQueryStatus::Unavailable);
    assert_eq!(res.abstention_reason.as_deref(), Some("kill_switch_active"));
    assert_eq!(rcpt.attempts, 1);
    assert_eq!(hits.load(Ordering::SeqCst), 1);
}

#[test]
fn hosted_http_fails_closed_on_5xx_malformed_bom_timeout_and_missing_key() {
    let _env = KillSwitchEnvGuard::clear();
    let secret = "jev_super_secret_do_not_leak_987654";

    // Missing API key fails closed
    let missing_key_client = JevBridgeVisionClient {
        base_url: Some("http://127.0.0.1:9".into()),
        api_key: Some("   ".into()),
        timeout_ms: 1_000,
        max_retries: 0,
        ..JevBridgeVisionClient::default()
    };
    let (missing_res, missing_rcpt) =
        missing_key_client.evaluate_with_receipt(&make_sample_query(1, VisionTaskKind::Search));
    assert_eq!(missing_res.status, VisionQueryStatus::Unavailable);
    assert_eq!(
        missing_res.abstention_reason.as_deref(),
        Some("missing_jev_api_key")
    );
    assert!(missing_rcpt.hosted && !missing_rcpt.simulated);

    // HTTP 500 fails closed without leaking body
    {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let srv = thread::spawn(move || {
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                let _ = read_http_request(&mut stream);
                let body = "upstream error token=abc123 sk-live-secret-xyz";
                let resp = format!(
                    "HTTP/1.1 500 Internal Server Error\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
            }
        });
        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            api_key: Some(secret.into()),
            timeout_ms: 2_000,
            max_retries: 0,
            ..JevBridgeVisionClient::default()
        };
        let (res, receipt) =
            client.evaluate_with_receipt(&make_sample_query(3, VisionTaskKind::Search));
        srv.join().unwrap();
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        let reason = res.abstention_reason.unwrap();
        assert_eq!(reason, "hosted_jev_http_error: http_500");
        assert_eq!(receipt.http_status, Some(500));
    }

    // Malformed JSON fails closed (restored alongside UTF-8 BOM coverage).
    {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let srv = thread::spawn(move || {
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                let _ = read_http_request(&mut stream);
                let body = "{not valid json";
                let resp = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
            }
        });
        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            api_key: Some(secret.into()),
            timeout_ms: 2_000,
            max_retries: 0,
            ..JevBridgeVisionClient::default()
        };
        let (res, receipt) =
            client.evaluate_with_receipt(&make_sample_query(39, VisionTaskKind::Classify));
        srv.join().unwrap();
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert_eq!(
            res.abstention_reason.as_deref(),
            Some("hosted_jev_invalid_json")
        );
        assert_eq!(receipt.http_status, Some(200));
    }

    // UTF-8 BOM fails closed
    {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let srv = thread::spawn(move || {
            if let Some(mut stream) = accept_with_timeout(&listener, Duration::from_secs(5)) {
                let _ = read_http_request(&mut stream);
                let mut body = vec![0xEF, 0xBB, 0xBF];
                body.extend_from_slice(
                    br#"{"model":"jev-1.16.0","answers":{"target_present":0.9}}"#,
                );
                let header = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    body.len()
                );
                let _ = stream.write_all(header.as_bytes());
                let _ = stream.write_all(&body);
            }
        });
        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            api_key: Some(secret.into()),
            timeout_ms: 2_000,
            max_retries: 0,
            ..JevBridgeVisionClient::default()
        };
        let (res, _) =
            client.evaluate_with_receipt(&make_sample_query(4, VisionTaskKind::Classify));
        srv.join().unwrap();
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert_eq!(
            res.abstention_reason.as_deref(),
            Some("hosted_jev_invalid_json_utf8_bom")
        );
    }

    // Timeout fails closed
    {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let srv = thread::spawn(move || {
            let _stream = accept_with_timeout(&listener, Duration::from_secs(5));
            thread::sleep(Duration::from_millis(500));
        });
        let client = JevBridgeVisionClient {
            base_url: Some(format!("http://{addr}")),
            api_key: Some(secret.into()),
            timeout_ms: 150,
            max_retries: 0,
            ..JevBridgeVisionClient::default()
        };
        let (res, receipt) =
            client.evaluate_with_receipt(&make_sample_query(5, VisionTaskKind::Search));
        srv.join().unwrap();
        assert_eq!(res.status, VisionQueryStatus::Unavailable);
        assert_eq!(res.abstention_reason.as_deref(), Some("hosted_jev_timeout"));
        assert!(receipt.hosted);
        assert_eq!(receipt.attempts, 1);
        assert_eq!(client.in_flight(), 0);
    }
}
