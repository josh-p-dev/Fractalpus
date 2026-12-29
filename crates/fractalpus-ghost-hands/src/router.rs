use std::fmt;

use fractalpus_ghost_hands::world_state::SurfaceRef;

/// Dispatch channel used to deliver a window action.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum ActionChannelKind {
    /// Non-activating Win32 `PostMessageW` (zero foreground steal).
    PostMessageW,
    /// UI Automation `InvokePattern` fallback (may steal foreground focus).
    UiaInvokePattern,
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

/// Backend abstraction for dispatching actions via `PostMessageW` or `UIA InvokePattern`.
pub trait ActionChannelBackend: Send + Sync {
    fn post_message(&self, req: &RouteRequest) -> Result<String, String>;
    fn uia_invoke(&self, req: &RouteRequest) -> Result<String, String>;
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
                    Err(uia_error) => Err(RouteError::BothChannelsFailed {
                        post_message_error,
                        uia_error,
                    }),
                }
            }
        }
    }
}
