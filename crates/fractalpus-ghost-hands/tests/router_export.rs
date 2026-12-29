use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;

use fractalpus_ghost_hands::router::{
    ActionChannelBackend as RouterBackend, ActionChannelKind as RouterKind,
    ActionChannelRouter as RouterType, ForegroundStealPolicy as RouterPolicy,
    RouteError as RouterError, RouteOutcome as RouterOutcome, RouteRequest as RouterRequest,
};
use fractalpus_ghost_hands::{
    ActionChannelBackend, ActionChannelKind, ActionChannelRouter, ForegroundStealPolicy,
    RouteError, RouteOutcome, RouteRequest,
};

struct MockBackend {
    post_result: Result<String, String>,
    uia_result: Result<String, String>,
    post_calls: Arc<AtomicUsize>,
    uia_calls: Arc<AtomicUsize>,
}

impl MockBackend {
    fn new(
        post_result: Result<&str, &str>,
        uia_result: Result<&str, &str>,
    ) -> (Self, Arc<AtomicUsize>, Arc<AtomicUsize>) {
        let post_calls = Arc::new(AtomicUsize::new(0));
        let uia_calls = Arc::new(AtomicUsize::new(0));
        (
            Self {
                post_result: post_result.map(str::to_owned).map_err(str::to_owned),
                uia_result: uia_result.map(str::to_owned).map_err(str::to_owned),
                post_calls: Arc::clone(&post_calls),
                uia_calls: Arc::clone(&uia_calls),
            },
            post_calls,
            uia_calls,
        )
    }
}

impl ActionChannelBackend for MockBackend {
    fn post_message(&self, _req: &RouteRequest) -> Result<String, String> {
        self.post_calls.fetch_add(1, Ordering::SeqCst);
        self.post_result.clone()
    }

    fn uia_invoke(&self, _req: &RouteRequest) -> Result<String, String> {
        self.uia_calls.fetch_add(1, Ordering::SeqCst);
        self.uia_result.clone()
    }
}

#[test]
fn public_reexports_match_router_module_types() {
    let _req: RouteRequest = RouterRequest::new(1, "click");
    let _policy: ForegroundStealPolicy = RouterPolicy::default();
    let _kind: ActionChannelKind = RouterKind::PostMessageW;
    let _check_outcome = |o: RouterOutcome| -> RouteOutcome { o };
    let _check_err = |e: RouterError| -> RouteError { e };
    let (backend, _, _) = MockBackend::new(Ok("ok"), Ok("uia"));
    let _router: ActionChannelRouter<MockBackend> = RouterType::with_default_policy(backend);
    fn assert_backend<T: RouterBackend + ActionChannelBackend>() {}
    assert_backend::<MockBackend>();
}

#[test]
fn post_message_preferred_skips_uia_invoke() {
    let (backend, post_calls, uia_calls) = MockBackend::new(Ok("posted"), Ok("invoked"));
    let router = ActionChannelRouter::with_default_policy(backend);
    let req = RouteRequest::new(42, "activate").with_foreground_steal_opt_in();

    let outcome = router.route(&req).expect("expected PostMessageW success");
    assert_eq!(
        outcome,
        RouteOutcome {
            channel: ActionChannelKind::PostMessageW,
            detail: "posted".to_owned(),
            fallback_used: false,
            post_message_error: None,
        }
    );
    assert_eq!(post_calls.load(Ordering::SeqCst), 1);
    assert_eq!(uia_calls.load(Ordering::SeqCst), 0);
}

#[test]
fn post_message_failure_with_default_deny_blocks_uia_even_with_opt_in() {
    let (backend, post_calls, uia_calls) = MockBackend::new(Err("hwnd_busy"), Ok("invoked"));
    let router = ActionChannelRouter::with_default_policy(backend);
    assert_eq!(router.policy(), ForegroundStealPolicy::Deny);

    let req = RouteRequest::new(7, "press").with_foreground_steal_opt_in();
    let err = router.route(&req).expect_err("expected fallback denial");
    assert_eq!(
        err,
        RouteError::PostMessageFailedAndUiaDenied {
            post_message_error: "hwnd_busy".to_owned(),
            policy: ForegroundStealPolicy::Deny,
            request_opt_in: true,
        }
    );
    assert_eq!(post_calls.load(Ordering::SeqCst), 1);
    assert_eq!(uia_calls.load(Ordering::SeqCst), 0);
}

#[test]
fn post_message_failure_with_allow_policy_denies_uia_without_opt_in() {
    let (backend, post_calls, uia_calls) = MockBackend::new(Err("not_supported"), Ok("invoked"));
    let router = ActionChannelRouter::new(backend, ForegroundStealPolicy::AllowExplicitOptIn);

    let req = RouteRequest::new(9, "submit");
    let err = router.route(&req).expect_err("expected fallback denial");
    assert_eq!(
        err,
        RouteError::PostMessageFailedAndUiaDenied {
            post_message_error: "not_supported".to_owned(),
            policy: ForegroundStealPolicy::AllowExplicitOptIn,
            request_opt_in: false,
        }
    );
    assert_eq!(post_calls.load(Ordering::SeqCst), 1);
    assert_eq!(uia_calls.load(Ordering::SeqCst), 0);
}

#[test]
fn post_message_failure_with_allow_policy_and_opt_in_falls_back_to_uia() {
    let (backend, post_calls, uia_calls) = MockBackend::new(Err("access_denied"), Ok("uia_ok"));
    let router = ActionChannelRouter::new(backend, ForegroundStealPolicy::AllowExplicitOptIn);

    let req = RouteRequest::new(11, "confirm").with_foreground_steal_opt_in();
    let outcome = router.route(&req).expect("expected UIA fallback success");
    assert_eq!(
        outcome,
        RouteOutcome {
            channel: ActionChannelKind::UiaInvokePattern,
            detail: "uia_ok".to_owned(),
            fallback_used: true,
            post_message_error: Some("access_denied".to_owned()),
        }
    );
    assert_eq!(post_calls.load(Ordering::SeqCst), 1);
    assert_eq!(uia_calls.load(Ordering::SeqCst), 1);
}

#[test]
fn empty_or_whitespace_action_rejected_before_backend_calls() {
    for bad_action in ["", "   ", "\t\n"] {
        let (backend, post_calls, uia_calls) = MockBackend::new(Ok("posted"), Ok("invoked"));
        let router = ActionChannelRouter::new(backend, ForegroundStealPolicy::AllowExplicitOptIn);
        let req = RouteRequest::new(3, bad_action).with_foreground_steal_opt_in();

        let err = router.route(&req).expect_err("expected InvalidRequest");
        assert_eq!(err, RouteError::InvalidRequest("empty_action"));
        assert_eq!(post_calls.load(Ordering::SeqCst), 0);
        assert_eq!(uia_calls.load(Ordering::SeqCst), 0);
    }
}
