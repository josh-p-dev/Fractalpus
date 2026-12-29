use std::collections::{BTreeSet, HashMap};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

use super::state::{ElementId, SurfaceId, SurfaceRef, WorldState};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum ActionChannelKind {
    SemanticUia,
    WindowMessage,
    VirtualDesktop,
    SendInputFallback,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ActionRequest {
    pub surface_id: SurfaceId,
    pub element_id: Option<ElementId>,
    pub expected_revision: u64,
    pub channel: ActionChannelKind,
    pub kind: String,
}

impl ActionRequest {
    pub fn surface_ref(&self) -> SurfaceRef {
        SurfaceRef::from(self.surface_id)
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ActionOutcome {
    pub channel: ActionChannelKind,
    pub revision: u64,
    pub detail: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum DispatchError {
    KillSwitchEngaged,
    SurfaceNotAllowed(SurfaceId),
    StaleRevision { expected: u64, actual: u64 },
    ChannelUnavailable(ActionChannelKind),
    ExecutionFailed(String),
}

pub trait KillSwitch: Send + Sync {
    fn is_engaged(&self) -> bool;
}

/// Fail-closed atomic kill-switch: defaults to engaged (`true`).
pub struct AtomicKillSwitch {
    engaged: AtomicBool,
}

impl AtomicKillSwitch {
    pub fn new() -> Self {
        Self {
            engaged: AtomicBool::new(true),
        }
    }

    pub fn engage(&self) {
        self.engaged.store(true, Ordering::SeqCst);
    }

    pub fn disarm(&self) {
        self.engaged.store(false, Ordering::SeqCst);
    }
}

impl Default for AtomicKillSwitch {
    fn default() -> Self {
        Self::new()
    }
}

impl KillSwitch for AtomicKillSwitch {
    fn is_engaged(&self) -> bool {
        self.engaged.load(Ordering::SeqCst)
    }
}

pub trait SurfaceAllowlist: Send + Sync {
    fn is_allowed(&self, surface_id: SurfaceId) -> bool;
}

/// Deny-all static allowlist: defaults to empty.
#[derive(Clone, Debug, Default)]
pub struct StaticAllowlist {
    allowed: BTreeSet<SurfaceId>,
}

impl StaticAllowlist {
    pub fn new() -> Self {
        Self {
            allowed: BTreeSet::new(),
        }
    }

    pub fn allow(&mut self, id: SurfaceId) {
        self.allowed.insert(id);
    }

    pub fn revoke(&mut self, id: SurfaceId) {
        self.allowed.remove(&id);
    }
}

impl FromIterator<SurfaceId> for StaticAllowlist {
    fn from_iter<I: IntoIterator<Item = SurfaceId>>(iter: I) -> Self {
        Self {
            allowed: iter.into_iter().collect(),
        }
    }
}

impl SurfaceAllowlist for StaticAllowlist {
    fn is_allowed(&self, surface_id: SurfaceId) -> bool {
        self.allowed.contains(&surface_id)
    }
}

pub trait ActionChannel: Send + Sync {
    fn kind(&self) -> ActionChannelKind;
    fn is_available(&self) -> bool;
    fn execute(&self, req: &ActionRequest, world: &WorldState) -> Result<ActionOutcome, DispatchError>;
}

pub struct ChannelRouter {
    kill_switch: Arc<dyn KillSwitch>,
    allowlist: Arc<dyn SurfaceAllowlist>,
    channels: HashMap<ActionChannelKind, Box<dyn ActionChannel>>,
}

impl ChannelRouter {
    pub fn new(kill_switch: Arc<dyn KillSwitch>, allowlist: Arc<dyn SurfaceAllowlist>) -> Self {
        Self {
            kill_switch,
            allowlist,
            channels: HashMap::new(),
        }
    }

    pub fn register(&mut self, channel: Box<dyn ActionChannel>) {
        self.channels.insert(channel.kind(), channel);
    }

    /// Strictly enforces:
    /// 1. kill-switch
    /// 2. surface allowlist
    /// 3. stale revision
    /// 4. channel availability
    /// 5. execute
    pub fn dispatch(
        &self,
        req: &ActionRequest,
        world: &WorldState,
    ) -> Result<ActionOutcome, DispatchError> {
        if self.kill_switch.is_engaged() {
            return Err(DispatchError::KillSwitchEngaged);
        }
        if !self.allowlist.is_allowed(req.surface_id) {
            return Err(DispatchError::SurfaceNotAllowed(req.surface_id));
        }
        if world.is_stale(req.expected_revision) {
            return Err(DispatchError::StaleRevision {
                expected: req.expected_revision,
                actual: world.revision(),
            });
        }
        let Some(channel) = self.channels.get(&req.channel) else {
            return Err(DispatchError::ChannelUnavailable(req.channel));
        };
        if !channel.is_available() {
            return Err(DispatchError::ChannelUnavailable(req.channel));
        }
        channel.execute(req, world)
    }
}
