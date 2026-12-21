use std::collections::BTreeSet;
use std::sync::{Arc, Mutex};

use crate::platform::PlatformError;
use crate::world_state::{
    ActionChannel, ActionChannelKind, ActionOutcome, ActionRequest, DispatchError, ElementId,
    KillSwitch, SurfaceAllowlist, SurfaceId, WorldState,
};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum UiaPatternKind {
    Invoke,
    Value,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum UiaPatternAction {
    Invoke { element_id: u64 },
    SetValue { element_id: u64, value: String },
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct EncodedUiaCommand {
    pub pattern: UiaPatternKind,
    pub surface_id: u64,
    pub element_id: u64,
    pub value: Option<String>,
}

/// Encode a cursor-free UI Automation pattern action into its command descriptor.
pub fn encode_uia_action(surface_id: SurfaceId, action: &UiaPatternAction) -> EncodedUiaCommand {
    match action {
        UiaPatternAction::Invoke { element_id } => EncodedUiaCommand {
            pattern: UiaPatternKind::Invoke,
            surface_id: surface_id.0,
            element_id: *element_id,
            value: None,
        },
        UiaPatternAction::SetValue { element_id, value } => EncodedUiaCommand {
            pattern: UiaPatternKind::Value,
            surface_id: surface_id.0,
            element_id: *element_id,
            value: Some(value.clone()),
        },
    }
}

/// Parse an `ActionRequest::kind` string (with optional `element_id`) into a `UiaPatternAction`.
///
/// Supported formats:
/// - `"invoke"` or `"uia:invoke"` (requires `element_id`)
/// - `"invoke:<id>"` or `"uia:invoke:<id>"`
/// - `"set_value:<value>"` or `"uia:value:<value>"` (requires `element_id`)
pub fn parse_uia_action_kind(
    kind: &str,
    element_id: Option<ElementId>,
) -> Result<UiaPatternAction, PlatformError> {
    if kind == "invoke" || kind == "uia:invoke" {
        let id = element_id
            .map(|e| e.0)
            .ok_or(PlatformError::PermissionDenied("uia_missing_element_id"))?;
        return Ok(UiaPatternAction::Invoke { element_id: id });
    }
    if let Some(rest) = kind
        .strip_prefix("uia:invoke:")
        .or_else(|| kind.strip_prefix("invoke:"))
    {
        let id = rest
            .trim()
            .parse::<u64>()
            .map_err(|_| PlatformError::PermissionDenied("invalid_uia_element_id"))?;
        return Ok(UiaPatternAction::Invoke { element_id: id });
    }
    if let Some(value) = kind
        .strip_prefix("uia:value:")
        .or_else(|| kind.strip_prefix("set_value:"))
    {
        let id = element_id
            .map(|e| e.0)
            .ok_or(PlatformError::PermissionDenied("uia_missing_element_id"))?;
        return Ok(UiaPatternAction::SetValue {
            element_id: id,
            value: value.to_string(),
        });
    }
    Err(PlatformError::PermissionDenied("invalid_uia_action"))
}

pub trait ElementAllowlist: Send + Sync {
    fn is_element_allowed(&self, surface_id: SurfaceId, element_id: ElementId) -> bool;
}

/// Deny-all static element allowlist keyed by `(surface_id, element_id)`.
#[derive(Clone, Debug, Default)]
pub struct StaticElementAllowlist {
    allowed: BTreeSet<(SurfaceId, ElementId)>,
}

impl StaticElementAllowlist {
    pub fn new() -> Self {
        Self {
            allowed: BTreeSet::new(),
        }
    }

    pub fn allow(&mut self, surface_id: SurfaceId, element_id: ElementId) {
        self.allowed.insert((surface_id, element_id));
    }

    pub fn revoke(&mut self, surface_id: SurfaceId, element_id: ElementId) {
        self.allowed.remove(&(surface_id, element_id));
    }
}

impl ElementAllowlist for StaticElementAllowlist {
    fn is_element_allowed(&self, surface_id: SurfaceId, element_id: ElementId) -> bool {
        self.allowed.contains(&(surface_id, element_id))
    }
}

/// Cursor-free UIA `InvokePattern`/`ValuePattern` adapter compatible with
/// `world_state::ActionChannel`.
///
/// Strictly enforces:
/// 1. Fail-closed `KillSwitch` on all platforms.
/// 2. `SurfaceAllowlist` (window allowlist) on all platforms.
/// 3. `ElementAllowlist` (per-surface UIA element allowlist) on all platforms.
/// 4. Safe dry-run / stub dispatch (cursor-free, no OS dispatch without `windows_live`).
pub struct UiaChannelAdapter {
    kill_switch: Arc<dyn KillSwitch>,
    surface_allowlist: Arc<dyn SurfaceAllowlist>,
    element_allowlist: Arc<dyn ElementAllowlist>,
    dry_run: bool,
    recorded: Mutex<Vec<EncodedUiaCommand>>,
}

impl UiaChannelAdapter {
    /// Construct a dry-run / stub adapter that records encoded UIA commands without OS dispatch.
    pub fn new_dry_run(
        kill_switch: Arc<dyn KillSwitch>,
        surface_allowlist: Arc<dyn SurfaceAllowlist>,
        element_allowlist: Arc<dyn ElementAllowlist>,
    ) -> Self {
        Self {
            kill_switch,
            surface_allowlist,
            element_allowlist,
            dry_run: true,
            recorded: Mutex::new(Vec::new()),
        }
    }

    /// Construct a live adapter targeting UIA when `windows_live` is enabled.
    pub fn new_live(
        kill_switch: Arc<dyn KillSwitch>,
        surface_allowlist: Arc<dyn SurfaceAllowlist>,
        element_allowlist: Arc<dyn ElementAllowlist>,
    ) -> Self {
        Self {
            kill_switch,
            surface_allowlist,
            element_allowlist,
            dry_run: false,
            recorded: Mutex::new(Vec::new()),
        }
    }

    pub fn recorded_commands(&self) -> Vec<EncodedUiaCommand> {
        self.recorded
            .lock()
            .map(|guard| guard.clone())
            .unwrap_or_default()
    }

    pub fn dispatch_raw(
        &self,
        surface_id: SurfaceId,
        action: &UiaPatternAction,
    ) -> Result<EncodedUiaCommand, DispatchError> {
        if self.kill_switch.is_engaged() {
            return Err(DispatchError::KillSwitchEngaged);
        }
        if !self.surface_allowlist.is_allowed(surface_id) {
            return Err(DispatchError::SurfaceNotAllowed(surface_id));
        }
        let cmd = encode_uia_action(surface_id, action);
        if !self
            .element_allowlist
            .is_element_allowed(surface_id, ElementId(cmd.element_id))
        {
            return Err(DispatchError::ExecutionFailed(format!(
                "uia element {} not allowed on surface {:#x}",
                cmd.element_id, surface_id.0
            )));
        }

        if !self.dry_run {
            dispatch_uia_command(&cmd)?;
        }

        if let Ok(mut guard) = self.recorded.lock() {
            guard.push(cmd.clone());
        }
        Ok(cmd)
    }
}

impl ActionChannel for UiaChannelAdapter {
    fn kind(&self) -> ActionChannelKind {
        ActionChannelKind::SemanticUia
    }

    fn is_available(&self) -> bool {
        self.dry_run || cfg!(all(windows, feature = "windows_live"))
    }

    fn execute(
        &self,
        req: &ActionRequest,
        world: &WorldState,
    ) -> Result<ActionOutcome, DispatchError> {
        if world.is_stale(req.expected_revision) {
            return Err(DispatchError::StaleRevision {
                expected: req.expected_revision,
                actual: world.revision(),
            });
        }
        let action = parse_uia_action_kind(&req.kind, req.element_id)
            .map_err(|e| DispatchError::ExecutionFailed(e.to_string()))?;
        let cmd = self.dispatch_raw(req.surface_id, &action)?;
        Ok(ActionOutcome {
            channel: ActionChannelKind::SemanticUia,
            revision: world.revision(),
            detail: format!(
                "dispatched uia {:?} to element {} on surface {:#x}",
                cmd.pattern, cmd.element_id, cmd.surface_id
            ),
        })
    }
}

fn dispatch_uia_command(_cmd: &EncodedUiaCommand) -> Result<(), DispatchError> {
    // Cursor-free live UIA InvokePattern/ValuePattern COM dispatch is gated behind
    // explicit opt-in; return ChannelUnavailable until the live COM backend is wired.
    Err(DispatchError::ChannelUnavailable(
        ActionChannelKind::SemanticUia,
    ))
}
