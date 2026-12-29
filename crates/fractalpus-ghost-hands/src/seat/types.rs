use std::error::Error;
use std::fmt;

#[derive(Clone, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct ObjectKey {
    pub scene_id: String,
    pub record_id: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum GestureKind {
    Click,
    DoubleClick,
    DragStart,
    DragMove,
    DragRelease,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Proposal {
    pub deadline_us: u64,
    pub seat_generation: u64,
    pub grant_id: String,
    pub scene_id: String,
    pub record_id: String,
    pub revision: u64,
    pub effect_id: String,
    pub agent_id: String,
    pub task_id: String,
    pub surface_id: String,
    pub gesture_kind: GestureKind,
    pub release_during_wait: bool,
    pub window_incarnation: u64,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct FixtureScope {
    pub run_id: String,
    pub process_id: u32,
    pub window_incarnation: u64,
    pub permitted_regions: Vec<(String, i32, i32, u32, u32)>,
    pub permitted_operations: Vec<GestureKind>,
    pub expires_at_us: u64,
    pub opted_in: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum RuntimeState {
    Stopped,
    Running,
    PausedInterrupted,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum InterruptEvent {
    Cancel,
    HumanTakeover,
    ScopeLoss,
    ShiftHandoff,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct InterruptReceipt {
    pub previous_generation: u64,
    pub new_generation: u64,
    pub suppressed_queued: usize,
    pub cleared_held_drag: bool,
    pub state: RuntimeState,
    pub event: InterruptEvent,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum RejectReason {
    Stopped,
    PausedAwaitingResume,
    NeedsFreshObserve,
    ForeignWindow,
    UntrustedBinding,
    OutOfScope,
    Expired,
    DeadlineExceeded,
    StaleGeneration,
    StaleRevision,
    SeatBusy,
    ObjectReserved,
    DragLocked,
    DuplicateConfirmedEffect,
    BlockedUnknownEffect,
    SupersededTick,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Observation {
    pub surface_id: String,
    pub scene_id: String,
    pub record_id: String,
    pub revision: u64,
    pub window_incarnation: u64,
    pub observed_at_us: u64,
    pub seat_generation: u64,
    pub view_size: (u32, u32),
    pub obscured: bool,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ProbeHit {
    pub surface_id: String,
    pub x: i32,
    pub y: i32,
    pub scene_id: Option<String>,
    pub record_id: Option<String>,
    pub revision: u64,
    pub window_incarnation: u64,
    pub obscured: bool,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ApplyRequest {
    pub effect_id: String,
    pub grant_id: String,
    pub seat_generation: u64,
    pub scene_id: String,
    pub record_id: String,
    pub expected_revision: u64,
    pub window_incarnation: u64,
    pub surface_id: String,
    pub agent_id: String,
    pub gesture_kind: GestureKind,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ApplyReceipt {
    pub effect_id: String,
    pub applied: bool,
    pub new_revision: u64,
    pub affected_record_id: String,
    pub ack_lost: bool,
    pub reject_reason: Option<RejectReason>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum EffectState {
    Prepared,
    Dispatched,
    Confirmed,
    Rejected,
    Unknown,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct EffectRecord {
    pub effect_id: String,
    pub state: EffectState,
    pub seat_generation: u64,
    pub scene_id: String,
    pub record_id: String,
    pub revision: u64,
    pub grant_id: String,
    pub agent_id: String,
    pub reject_reason: Option<RejectReason>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum ReconcileOutcome {
    AlreadyConfirmed,
    BlockedUnknown,
    SafeToDispatch,
    PreviouslyRejected,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct FixtureError {
    pub code: RejectReason,
    pub message: String,
}

impl fmt::Display for FixtureError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{:?}: {}", self.code, self.message)
    }
}

impl Error for FixtureError {}

pub trait OwnedFixture {
    fn observe(&self, surface_id: &str) -> Result<Observation, FixtureError>;
    fn probe(&self, surface_id: &str, x: i32, y: i32) -> Result<ProbeHit, FixtureError>;
    fn apply_if_current(&mut self, req: &ApplyRequest) -> Result<ApplyReceipt, FixtureError>;
    fn read_effect(&self, effect_id: &str) -> Result<EffectRecord, FixtureError>;
    fn interrupt(&mut self, event: InterruptEvent) -> Result<InterruptReceipt, FixtureError>;
}
