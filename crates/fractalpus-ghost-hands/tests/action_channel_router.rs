#[path = "../src/router.rs"]
mod router;

use std::sync::Mutex;

use router::{
    ActionChannelBackend, ActionChannelKind, ActionChannelRouter, ForegroundStealPolicy,
    RouteError, RouteRequest,
};

struct MockBackend {
    post_result: Result<String, String>,
    uia_result: Result<String, String>,
    calls: Mutex<Vec<ActionChannelKind>>,
}

impl MockBackend {
    fn new(post_result: Result<&str, &str>, uia_result: Result<&str, &str>) -> Self {
        Self {
            post_result: post_result.map(str::to_string).map_err(str::to_string),
            uia_result: uia_result.map(str::to_string).map_err(str::to_string),
            calls: Mutex::new(Vec::new()),
        }
    }

    fn recorded_calls(&self) -> Vec<ActionChannelKind> {
        self.calls.lock().expect("calls lock").clone()
    }
}

impl ActionChannelBackend for &MockBackend {
    fn post_message(&self, _req: &RouteRequest) -> Result<String, String> {
        self.calls
            .lock()
            .expect("calls lock")
            .push(ActionChannelKind::PostMessageW);
        self.post_result.clone()
    }

    fn uia_invoke(&self, _req: &RouteRequest) -> Result<String, String> {
        self.calls
            .lock()
            .expect("calls lock")
            .push(ActionChannelKind::UiaInvokePattern);
        self.uia_result.clone()
    }
}

#[test]
fn post_message_preferred_over_uia() {
    let backend = MockBackend::new(Ok("posted"), Ok("invoked"));
    let router = ActionChannelRouter::new(&backend, ForegroundStealPolicy::AllowExplicitOptIn);
    let req = RouteRequest::new(0x1001, "click:10,20").with_foreground_steal_opt_in();

    let outcome = router.route(&req).expect("PostMessageW should succeed");
    assert_eq!(outcome.channel, ActionChannelKind::PostMessageW);
    assert_eq!(outcome.detail, "posted");
    assert!(!outcome.fallback_used);
    assert_eq!(outcome.post_message_error, None);
    assert_eq!(backend.recorded_calls(), vec![ActionChannelKind::PostMessageW]);
}

#[test]
fn fallback_denied_by_default_policy() {
    let backend = MockBackend::new(Err("hwnd_rejected"), Ok("invoked"));
    let router = ActionChannelRouter::with_default_policy(&backend);
    assert_eq!(router.policy(), ForegroundStealPolicy::Deny);

    let req = RouteRequest::new(0x1002, "invoke:42").with_foreground_steal_opt_in();
    let err = router
        .route(&req)
        .expect_err("default Deny policy must reject UIA fallback");

    assert_eq!(
        err,
        RouteError::PostMessageFailedAndUiaDenied {
            post_message_error: "hwnd_rejected".to_string(),
            policy: ForegroundStealPolicy::Deny,
            request_opt_in: true,
        }
    );
    assert_eq!(backend.recorded_calls(), vec![ActionChannelKind::PostMessageW]);
}

#[test]
fn fallback_denied_without_request_opt_in() {
    let backend = MockBackend::new(Err("queue_full"), Ok("invoked"));
    let router = ActionChannelRouter::new(&backend, ForegroundStealPolicy::AllowExplicitOptIn);
    let req = RouteRequest::new(0x1003, "invoke:7");

    let err = router
        .route(&req)
        .expect_err("missing request opt-in must reject UIA fallback");

    assert_eq!(
        err,
        RouteError::PostMessageFailedAndUiaDenied {
            post_message_error: "queue_full".to_string(),
            policy: ForegroundStealPolicy::AllowExplicitOptIn,
            request_opt_in: false,
        }
    );
    assert_eq!(backend.recorded_calls(), vec![ActionChannelKind::PostMessageW]);
}

#[test]
fn fallback_allowed_with_explicit_opt_in() {
    let backend = MockBackend::new(Err("pm_unavailable"), Ok("uia_invoked"));
    let router = ActionChannelRouter::new(&backend, ForegroundStealPolicy::AllowExplicitOptIn);
    let req = RouteRequest::new(0x1004, "invoke:99").with_foreground_steal_opt_in();

    let outcome = router
        .route(&req)
        .expect("explicit policy + request opt-in should allow UIA fallback");

    assert_eq!(outcome.channel, ActionChannelKind::UiaInvokePattern);
    assert_eq!(outcome.detail, "uia_invoked");
    assert!(outcome.fallback_used);
    assert_eq!(
        outcome.post_message_error,
        Some("pm_unavailable".to_string())
    );
    assert_eq!(
        backend.recorded_calls(),
        vec![
            ActionChannelKind::PostMessageW,
            ActionChannelKind::UiaInvokePattern
        ]
    );
}

#[test]
fn both_channels_failed_reports_both_errors() {
    let backend = MockBackend::new(Err("pm_err"), Err("uia_err"));
    let router = ActionChannelRouter::new(&backend, ForegroundStealPolicy::AllowExplicitOptIn);
    let req = RouteRequest::new(0x1005, "invoke:123").with_foreground_steal_opt_in();

    let err = router
        .route(&req)
        .expect_err("both channels failing must return BothChannelsFailed");

    assert_eq!(
        err,
        RouteError::BothChannelsFailed {
            post_message_error: "pm_err".to_string(),
            uia_error: "uia_err".to_string(),
        }
    );
    assert_eq!(
        backend.recorded_calls(),
        vec![
            ActionChannelKind::PostMessageW,
            ActionChannelKind::UiaInvokePattern
        ]
    );
}

#[test]
fn empty_action_rejected() {
    let backend = MockBackend::new(Ok("posted"), Ok("invoked"));
    let router = ActionChannelRouter::new(&backend, ForegroundStealPolicy::AllowExplicitOptIn);
    let req = RouteRequest::new(0x1006, "   ").with_foreground_steal_opt_in();

    let err = router
        .route(&req)
        .expect_err("empty action must fail validation");

    assert_eq!(err, RouteError::InvalidRequest("empty_action"));
    assert!(backend.recorded_calls().is_empty());
}
