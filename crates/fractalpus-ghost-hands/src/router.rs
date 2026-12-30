use std::fmt;

use fractalpus_ghost_hands::world_state::SurfaceRef;

/// Dispatch channel used to deliver a window action.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum ActionChannelKind {
    /// Non-activating Win32 `PostMessageW` (zero foreground steal).
    PostMessageW,
    /// UI Automation `InvokePattern` fallback (may steal foreground focus).
    UiaInvokePattern,
    /// Active-desktop foreground `SendInput` lease fallback (strictly gated).
    SendInputLease,
}

/// Policy controlling whether `ActionChannelRouter` may fall back to
/// `UiaInvokePattern` when `PostMessageW` fails.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ForegroundStealPolicy {
    /// Never allow foreground-stealing fallback regardless of request flags.
    Deny,
    /// Allow `UiaInvokePattern` fallback only when the request explicitly opts in.
    AllowExplicitOptIn,
}

impl Default for ForegroundStealPolicy {
    fn default() -> Self {
        Self::Deny
    }
}

/// Routing request targeting a window surface.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RouteRequest {
    pub surface_id: u64,
    pub action: String,
    pub allow_foreground_steal: bool,
}

impl RouteRequest {
    /// Construct a new request with foreground-steal fallback disabled by default.
    pub fn new(surface_id: u64, action: impl Into<String>) -> Self {
        Self {
            surface_id,
            action: action.into(),
            allow_foreground_steal: false,
        }
    }

    /// Explicitly opt this request into foreground-stealing fallback if permitted by policy.
    pub fn with_foreground_steal_opt_in(mut self) -> Self {
        self.allow_foreground_steal = true;
        self
    }

    /// Construct a new request from a canonical [`SurfaceRef`].
    pub fn from_surface_ref(surface_ref: &SurfaceRef, action: impl Into<String>) -> Self {
        Self::new(surface_ref.hwnd, action)
    }

    /// View this request's target as a canonical [`SurfaceRef`].
    pub fn surface_ref(&self) -> SurfaceRef {
        SurfaceRef::from_hwnd(self.surface_id)
    }
}

/// Successful routing outcome with channel attribution and fallback metadata.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RouteOutcome {
    pub channel: ActionChannelKind,
    pub detail: String,
    pub fallback_used: bool,
    pub post_message_error: Option<String>,
}

/// Errors returned when routing fails or is blocked by foreground-steal policy.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RouteError {
    /// `PostMessageW` failed and `UiaInvokePattern` fallback was denied by policy or missing opt-in.
    PostMessageFailedAndUiaDenied {
        post_message_error: String,
        policy: ForegroundStealPolicy,
        request_opt_in: bool,
    },
    /// Both `PostMessageW` and explicitly opted-in `UiaInvokePattern` fallback failed.
    BothChannelsFailed {
        post_message_error: String,
        uia_error: String,
    },
    /// The request failed basic validation before any backend call was attempted.
    InvalidRequest(&'static str),
}

impl fmt::Display for RouteError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::PostMessageFailedAndUiaDenied {
                post_message_error,
                policy,
                request_opt_in,
            } => write!(
                f,
                "PostMessageW failed ({post_message_error}); UIA InvokePattern fallback denied (policy={policy:?}, request_opt_in={request_opt_in})"
            ),
            Self::BothChannelsFailed {
                post_message_error,
                uia_error,
            } => write!(
                f,
                "PostMessageW failed ({post_message_error}) and UIA InvokePattern fallback failed ({uia_error})"
            ),
            Self::InvalidRequest(reason) => write!(f, "invalid route request: {reason}"),
        }
    }
}

impl std::error::Error for RouteError {}

/// Backend abstraction for dispatching actions via `PostMessageW`,
/// `UIA InvokePattern`, or a gated active-desktop `SendInputLease`.
pub trait ActionChannelBackend: Send + Sync {
    fn post_message(&self, req: &RouteRequest) -> Result<String, String>;
    fn uia_invoke(&self, req: &RouteRequest) -> Result<String, String>;
    fn send_input_lease(&self, _req: &RouteRequest) -> Result<String, String> {
        Err("send_input_lease_not_configured".to_string())
    }
}

/// Smart action channel router preferring non-activating `PostMessageW` and gating
/// `UiaInvokePattern` fallback behind explicit foreground-steal policy + request opt-in.
pub struct ActionChannelRouter<B: ActionChannelBackend> {
    backend: B,
    policy: ForegroundStealPolicy,
}

impl<B: ActionChannelBackend> ActionChannelRouter<B> {
    pub fn new(backend: B, policy: ForegroundStealPolicy) -> Self {
        Self { backend, policy }
    }

    pub fn with_default_policy(backend: B) -> Self {
        Self::new(backend, ForegroundStealPolicy::default())
    }

    pub fn policy(&self) -> ForegroundStealPolicy {
        self.policy
    }

    pub fn route(&self, req: &RouteRequest) -> Result<RouteOutcome, RouteError> {
        if req.action.trim().is_empty() {
            return Err(RouteError::InvalidRequest("empty_action"));
        }

        match self.backend.post_message(req) {
            Ok(detail) => Ok(RouteOutcome {
                channel: ActionChannelKind::PostMessageW,
                detail,
                fallback_used: false,
                post_message_error: None,
            }),
            Err(post_message_error) => {
                let fallback_allowed = self.policy == ForegroundStealPolicy::AllowExplicitOptIn
                    && req.allow_foreground_steal;

                if !fallback_allowed {
                    return Err(RouteError::PostMessageFailedAndUiaDenied {
                        post_message_error,
                        policy: self.policy,
                        request_opt_in: req.allow_foreground_steal,
                    });
                }

                match self.backend.uia_invoke(req) {
                    Ok(detail) => Ok(RouteOutcome {
                        channel: ActionChannelKind::UiaInvokePattern,
                        detail,
                        fallback_used: true,
                        post_message_error: Some(post_message_error),
                    }),
                    Err(uia_error) => match self.backend.send_input_lease(req) {
                        Ok(detail) => Ok(RouteOutcome {
                            channel: ActionChannelKind::SendInputLease,
                            detail,
                            fallback_used: true,
                            post_message_error: Some(post_message_error),
                        }),
                        Err(_) => Err(RouteError::BothChannelsFailed {
                            post_message_error,
                            uia_error,
                        }),
                    },
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    struct MockBackend {
        post_result: Result<&'static str, &'static str>,
        uia_result: Result<&'static str, &'static str>,
        lease_result: Option<Result<&'static str, &'static str>>,
    }

    impl ActionChannelBackend for MockBackend {
        fn post_message(&self, _req: &RouteRequest) -> Result<String, String> {
            self.post_result.map(str::to_string).map_err(str::to_string)
        }

        fn uia_invoke(&self, _req: &RouteRequest) -> Result<String, String> {
            self.uia_result.map(str::to_string).map_err(str::to_string)
        }

        fn send_input_lease(&self, _req: &RouteRequest) -> Result<String, String> {
            match self.lease_result {
                Some(res) => res.map(str::to_string).map_err(str::to_string),
                None => Err("send_input_lease_not_configured".to_string()),
            }
        }
    }

    #[test]
    fn post_message_primary_path_succeeds_without_fallback() {
        let router = ActionChannelRouter::with_default_policy(MockBackend {
            post_result: Ok("posted"),
            uia_result: Err("unused"),
            lease_result: Some(Err("unused")),
        });
        let outcome = router.route(&RouteRequest::new(10, "click")).unwrap();
        assert_eq!(outcome.channel, ActionChannelKind::PostMessageW);
        assert_eq!(outcome.detail, "posted");
        assert!(!outcome.fallback_used);
        assert_eq!(outcome.post_message_error, None);
    }

    #[test]
    fn fallback_denied_when_policy_deny_or_opt_in_false() {
        let deny_router = ActionChannelRouter::new(
            MockBackend {
                post_result: Err("pm_fail"),
                uia_result: Ok("uia_ok"),
                lease_result: Some(Ok("lease_ok")),
            },
            ForegroundStealPolicy::Deny,
        );
        let err = deny_router
            .route(&RouteRequest::new(10, "click").with_foreground_steal_opt_in())
            .unwrap_err();
        assert_eq!(
            err,
            RouteError::PostMessageFailedAndUiaDenied {
                post_message_error: "pm_fail".to_string(),
                policy: ForegroundStealPolicy::Deny,
                request_opt_in: true,
            }
        );

        let allow_router = ActionChannelRouter::new(
            MockBackend {
                post_result: Err("pm_fail"),
                uia_result: Ok("uia_ok"),
                lease_result: Some(Ok("lease_ok")),
            },
            ForegroundStealPolicy::AllowExplicitOptIn,
        );
        let err_no_opt_in = allow_router
            .route(&RouteRequest::new(10, "click"))
            .unwrap_err();
        assert_eq!(
            err_no_opt_in,
            RouteError::PostMessageFailedAndUiaDenied {
                post_message_error: "pm_fail".to_string(),
                policy: ForegroundStealPolicy::AllowExplicitOptIn,
                request_opt_in: false,
            }
        );
    }

    #[test]
    fn uia_fallback_succeeds_when_opted_in_and_post_message_fails() {
        let router = ActionChannelRouter::new(
            MockBackend {
                post_result: Err("pm_fail"),
                uia_result: Ok("uia_ok"),
                lease_result: Some(Ok("lease_ok")),
            },
            ForegroundStealPolicy::AllowExplicitOptIn,
        );
        let outcome = router
            .route(&RouteRequest::new(10, "click").with_foreground_steal_opt_in())
            .unwrap();
        assert_eq!(outcome.channel, ActionChannelKind::UiaInvokePattern);
        assert_eq!(outcome.detail, "uia_ok");
        assert!(outcome.fallback_used);
        assert_eq!(outcome.post_message_error.as_deref(), Some("pm_fail"));
    }

    #[test]
    fn send_input_lease_third_tier_succeeds_when_opted_in() {
        let router = ActionChannelRouter::new(
            MockBackend {
                post_result: Err("pm_fail"),
                uia_result: Err("uia_fail"),
                lease_result: Some(Ok("lease_ok")),
            },
            ForegroundStealPolicy::AllowExplicitOptIn,
        );
        let outcome = router
            .route(&RouteRequest::new(10, "click").with_foreground_steal_opt_in())
            .unwrap();
        assert_eq!(outcome.channel, ActionChannelKind::SendInputLease);
        assert_eq!(outcome.detail, "lease_ok");
        assert!(outcome.fallback_used);
        assert_eq!(outcome.post_message_error.as_deref(), Some("pm_fail"));

        let deny_router = ActionChannelRouter::new(
            MockBackend {
                post_result: Err("pm_fail"),
                uia_result: Err("uia_fail"),
                lease_result: Some(Ok("lease_ok")),
            },
            ForegroundStealPolicy::Deny,
        );
        assert!(matches!(
            deny_router.route(&RouteRequest::new(10, "click").with_foreground_steal_opt_in()),
            Err(RouteError::PostMessageFailedAndUiaDenied { .. })
        ));
    }

    #[test]
    fn both_channels_failed_when_all_three_fail() {
        let router = ActionChannelRouter::new(
            MockBackend {
                post_result: Err("pm_fail"),
                uia_result: Err("uia_fail"),
                lease_result: Some(Err("lease_fail")),
            },
            ForegroundStealPolicy::AllowExplicitOptIn,
        );
        let err = router
            .route(&RouteRequest::new(10, "click").with_foreground_steal_opt_in())
            .unwrap_err();
        assert_eq!(
            err,
            RouteError::BothChannelsFailed {
                post_message_error: "pm_fail".to_string(),
                uia_error: "uia_fail".to_string(),
            }
        );
    }
}
