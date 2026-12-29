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
    Toggle,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum UiaPatternAction {
    Invoke { element_id: u64 },
    SetValue { element_id: u64, value: String },
    Toggle { element_id: u64 },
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
        UiaPatternAction::Toggle { element_id } => EncodedUiaCommand {
            pattern: UiaPatternKind::Toggle,
            surface_id: surface_id.0,
            element_id: *element_id,
            value: None,
        },
    }
}

/// Parse an `ActionRequest::kind` string (with optional `element_id`) into a `UiaPatternAction`.
///
/// Supported formats:
/// - `"invoke"` or `"uia:invoke"` (requires `element_id`)
/// - `"invoke:<id>"` or `"uia:invoke:<id>"`
/// - `"set_value:<value>"` or `"uia:value:<value>"` (requires `element_id`)
/// - `"toggle"` or `"uia:toggle"` (requires `element_id`)
/// - `"toggle:<id>"` or `"uia:toggle:<id>"`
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
    if kind == "toggle" || kind == "uia:toggle" {
        let id = element_id
            .map(|e| e.0)
            .ok_or(PlatformError::PermissionDenied("uia_missing_element_id"))?;
        return Ok(UiaPatternAction::Toggle { element_id: id });
    }
    if let Some(rest) = kind
        .strip_prefix("uia:toggle:")
        .or_else(|| kind.strip_prefix("toggle:"))
    {
        let id = rest
            .trim()
            .parse::<u64>()
            .map_err(|_| PlatformError::PermissionDenied("invalid_uia_element_id"))?;
        return Ok(UiaPatternAction::Toggle { element_id: id });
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
        if self.dry_run {
            return true;
        }
        #[cfg(all(windows, feature = "windows_live"))]
        {
            crate::platform::uia_win::is_com_uia_available()
        }
        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            false
        }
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

fn dispatch_uia_command(cmd: &EncodedUiaCommand) -> Result<(), DispatchError> {
    #[cfg(all(windows, feature = "windows_live"))]
    {
        let backend = crate::platform::uia_win::WinUiaBackend::new()
            .map_err(|_| DispatchError::ChannelUnavailable(ActionChannelKind::SemanticUia))?;
        backend.execute_command(cmd)
    }
    #[cfg(not(all(windows, feature = "windows_live")))]
    {
        let _ = cmd;
        Err(DispatchError::ChannelUnavailable(
            ActionChannelKind::SemanticUia,
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::world_state::{AtomicKillSwitch, StaticAllowlist};

    fn make_allowlists(surface: SurfaceId, elem: ElementId) -> (Arc<AtomicKillSwitch>, Arc<StaticAllowlist>, Arc<StaticElementAllowlist>) {
        let ks = Arc::new(AtomicKillSwitch::new());
        ks.disarm();
        let mut s_allow = StaticAllowlist::new();
        s_allow.allow(surface);
        let mut e_allow = StaticElementAllowlist::new();
        e_allow.allow(surface, elem);
        (ks, Arc::new(s_allow), Arc::new(e_allow))
    }

    #[test]
    fn live_adapter_honesty_invariant_when_non_live() {
        let surface = SurfaceId(0x1001);
        let elem = ElementId(0x2002);
        let (ks, s_allow, e_allow) = make_allowlists(surface, elem);
        let _adapter = UiaChannelAdapter::new_live(ks, s_allow, e_allow);

        #[cfg(not(all(windows, feature = "windows_live")))]
        {
            assert!(
                !_adapter.is_available(),
                "is_available() must return false when dispatch_uia_command is unavailable"
            );
            let err = _adapter
                .dispatch_raw(surface, &UiaPatternAction::Invoke { element_id: elem.0 })
                .expect_err("non-live dispatch must fail closed");
            assert_eq!(
                err,
                DispatchError::ChannelUnavailable(ActionChannelKind::SemanticUia)
            );
        }
    }

    #[test]
    fn dry_run_adapter_is_available_and_records_commands() {
        let surface = SurfaceId(0x1001);
        let elem = ElementId(0x2002);
        let (ks, s_allow, e_allow) = make_allowlists(surface, elem);
        let adapter = UiaChannelAdapter::new_dry_run(ks, s_allow, e_allow);

        assert!(adapter.is_available());
        adapter
            .dispatch_raw(surface, &UiaPatternAction::Invoke { element_id: elem.0 })
            .expect("dry-run invoke should succeed");
        adapter
            .dispatch_raw(
                surface,
                &UiaPatternAction::SetValue {
                    element_id: elem.0,
                    value: "hello".to_string(),
                },
            )
            .expect("dry-run set_value should succeed");
        adapter
            .dispatch_raw(surface, &UiaPatternAction::Toggle { element_id: elem.0 })
            .expect("dry-run toggle should succeed");

        let recorded = adapter.recorded_commands();
        assert_eq!(recorded.len(), 3);
        assert_eq!(recorded[0].pattern, UiaPatternKind::Invoke);
        assert_eq!(recorded[1].pattern, UiaPatternKind::Value);
        assert_eq!(recorded[1].value.as_deref(), Some("hello"));
        assert_eq!(recorded[2].pattern, UiaPatternKind::Toggle);
    }

    #[test]
    fn parse_uia_action_kind_supports_invoke_set_value_and_toggle() {
        let elem = Some(ElementId(42));

        assert_eq!(
            parse_uia_action_kind("invoke", elem).unwrap(),
            UiaPatternAction::Invoke { element_id: 42 }
        );
        assert_eq!(
            parse_uia_action_kind("uia:invoke", elem).unwrap(),
            UiaPatternAction::Invoke { element_id: 42 }
        );
        assert_eq!(
            parse_uia_action_kind("invoke:99", None).unwrap(),
            UiaPatternAction::Invoke { element_id: 99 }
        );
        assert_eq!(
            parse_uia_action_kind("uia:invoke:100", None).unwrap(),
            UiaPatternAction::Invoke { element_id: 100 }
        );

        assert_eq!(
            parse_uia_action_kind("set_value:abc", elem).unwrap(),
            UiaPatternAction::SetValue {
                element_id: 42,
                value: "abc".to_string(),
            }
        );
        assert_eq!(
            parse_uia_action_kind("uia:value:xyz", elem).unwrap(),
            UiaPatternAction::SetValue {
                element_id: 42,
                value: "xyz".to_string(),
            }
        );

        assert_eq!(
            parse_uia_action_kind("toggle", elem).unwrap(),
            UiaPatternAction::Toggle { element_id: 42 }
        );
        assert_eq!(
            parse_uia_action_kind("uia:toggle", elem).unwrap(),
            UiaPatternAction::Toggle { element_id: 42 }
        );
        assert_eq!(
            parse_uia_action_kind("toggle:7", None).unwrap(),
            UiaPatternAction::Toggle { element_id: 7 }
        );
        assert_eq!(
            parse_uia_action_kind("uia:toggle:8", None).unwrap(),
            UiaPatternAction::Toggle { element_id: 8 }
        );

        assert!(parse_uia_action_kind("toggle", None).is_err());
        assert!(parse_uia_action_kind("toggle:notanid", None).is_err());
        assert!(parse_uia_action_kind("unknown", elem).is_err());
    }
}
